"""Operations sidecar. Source letters and transaction snapshots are read-only here."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
import hashlib
import json
import sqlite3
import uuid

from .rate_domain import RateConflictError, bank_key, normalize_account, normalize_date
from .rate_files import clean_filename
from .rate_operations_files import BranchNames, FIELDS, QUARTER_FIELDS, balance_rows, percent
from . import rate_operations_master as master_data
from .rate_bank_display import presentation
from . import rate_timeline
from .rate_store import MAX_BATCH_BYTES, bounded_dump, dumps, now
from .rate_transactions import TransactionStore

LOCAL = timezone(timedelta(hours=8))


def fingerprint(value):
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def business_day(stamp):
    parsed = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('上传时间缺少时区')
    return parsed.astimezone(LOCAL).strftime('%Y%m%d')


def date_value(value):
    day = normalize_date(value)
    if not day:
        raise ValueError('自然日无效')
    return day


def applies(row, day):
    end = row.get('end_date_exclusive')
    return bool(row.get('effective_date') and row['effective_date'] <= day and (not end or day < end))


def required_text(value, label):
    if not isinstance(value, str) or not value.strip() or len(value) > 500:
        raise ValueError(f'{label}须为非空文本且不超过500字')
    return value.strip()


def summary(record):
    return {k:v for k,v in record.items() if k != 'items'}


def fetch(con, kind, ident):
    row = con.execute('SELECT value FROM objects WHERE kind=? AND id=?', (kind,ident)).fetchone()
    if row is None:
        raise KeyError(ident)
    return json.loads(row[0])


def save(con, kind, obj):
    con.execute('INSERT INTO objects(kind,id,value) VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET value=excluded.value',
                (kind, obj['id'], bounded_dump(obj, MAX_BATCH_BYTES)))


def objects(con, kind):
    return [json.loads(r[0]) for r in con.execute('SELECT value FROM objects WHERE kind=? ORDER BY rowid', (kind,))]


def require_version(expected, current):
    if type(expected) is not int or expected != current:
        raise RateConflictError('版本已变化，请刷新')


def segments_input(values):
    if not isinstance(values,list) or not 1 <= len(values) <= 200:
        raise ValueError('须指定1到200个利率段')
    result = []
    for s in values:
        if not isinstance(s,dict):
            raise ValueError('无效利率段')
        start = date_value(s.get('effective_date'))
        end = date_value(s['end_date_exclusive']) if s.get('end_date_exclusive') else None
        if end and end <= start:
            raise ValueError('段末必须晚于段首')
        result.append(dict(effective_date=start,end_date_exclusive=end,rate=percent(s.get('rate'))))
    result.sort(key=lambda s:s['effective_date'])
    for prev, nxt in zip(result, result[1:]):
        if prev['effective_date'] == nxt['effective_date'] or (prev['end_date_exclusive'] or '') > nxt['effective_date']:
            raise ValueError('利率段重复或重叠')
        prev['end_date_exclusive'] = prev['end_date_exclusive'] or nxt['effective_date']
    return result


def bank_identity(row):
    return row.get('institution_id') or bank_key(row['institution'])


def group_accounts(rows):
    grouped = defaultdict(list)
    for row in rows:
        if row['account']:
            ident = row.get('work_account_id') or fingerprint([bank_identity(row),row['product_code'] or row['holder'],row['account'],
                                 bank_key(row['opening_bank'])])
            grouped[ident].append(row)
    return grouped


class Projection:
    """A single operations read snapshot for fingerprints, account mapping and comparison."""
    def __init__(self,con):
        self.mapping = RateOperations._mapping(con)
        self.overrides = {r['id']:r for r in objects(con,'account-override')}
        banks, accounts = objects(con, 'master-bank'), objects(con, 'master-account')
        legacy_jobs = objects(con, 'master-jobs') if any('field_cutoffs' not in a for a in accounts) else ()
        self.master = master_data.MasterData(banks, accounts, legacy_jobs)
        revisions = [list(self.mapping.values()), list(self.overrides.values())]
        if banks or accounts:
            revisions.extend((banks, accounts))
        self.revision = fingerprint(revisions)
        self.mapping_sources = {}

    def map_documents(self,documents):
        result = []
        for doc in documents:
            vals = doc.get('values')
            if not vals or not vals.get('accounts') or not self.mapping:
                result.append(doc)
                continue
            accounts = []
            for index,raw in enumerate(vals['accounts']):
                code,mapping = RateOperations._mapped(self.mapping,raw,normalize_account(raw.get('account'))['value'])
                if mapping:
                    self.mapping_sources[(doc['id'],index)] = mapping
                    raw = dict(raw,product_code=code)
                accounts.append(raw)
            result.append(dict(doc,values=dict(vals,accounts=accounts)))
        return result

    def apply_segments(self,segments, *, include_retired=False):
        results = [r for r in segments if not r['account']]
        groups = group_accounts(segments)
        locators = Counter(self.master.source_locator(rows[0]) for rows in groups.values())
        for ident,account in groups.items():
            ident = self.master.source_id(ident, account[0], locators)
            revision = fingerprint(account)
            rows = []
            for r in account:
                sources = []
                for source in r['sources']:
                    mapping = self.mapping_sources.get((source['document_id'],source['account_index']))
                    sources.append(dict(source,product_mapping=mapping) if mapping else source)
                rows.append(dict(r,work_account_id=ident,source_revision=revision,sources=sources))
            override = self.overrides.get(ident)
            if not override:
                results.extend(rows)
                continue
            results.extend(r for r in rows if r['kind']=='review_item')
            bases = [r for r in rows if r['kind']=='segment']
            manual = override['segments']
            if override['source_revision'] != revision:
                # A partial renewal supersedes only its own effective interval.
                # Preserve manual periods where the selected source revision still exists.
                known = {tuple(ref) for ref in override['source_refs']}
                remaining = []
                pieces = []
                for base in bases:
                    if any(source_ref(ref) not in known for ref in base['sources']):
                        results.append(base)
                        continue
                    remaining.append(base)
                    for seg in manual:
                        start = max(base['effective_date'],seg['effective_date'])
                        ends = [d for d in (base['end_date_exclusive'],seg['end_date_exclusive']) if d]
                        end = min(ends,default=None)
                        if not end or start<end:
                            pieces.append(dict(seg,effective_date=start,end_date_exclusive=end))
                bases,manual = remaining,pieces
            for seg in manual:
                # Attach the original intervals and retain source-specific restrictions.
                affected = [r for r in bases if (not seg['end_date_exclusive'] or r['effective_date']<seg['end_date_exclusive'])
                            and (not r['end_date_exclusive'] or seg['effective_date']<r['end_date_exclusive'])]
                anchors = affected or bases
                if not anchors:
                    continue
                base = anchors[0]
                original = dict(seg,rate_raw=seg['rate'],rate_unit='percent',operations_job_id=override['job_id'])
                issues = sorted({issue for r in anchors for issue in r['issues']})
                sources = [dict(source,operations_job_id=override['job_id'],adjusted_segment=original)
                           for r in anchors for source in r['sources']]
                results.append(dict(base,**seg,job_id=override['job_id'],original=original,issues=issues,
                                    status='needs_review' if issues else 'ready',sources=sources))
        results = self.master.project(results, include_retired)
        return sorted(results,key=lambda r:(r['institution'],r['product_code'],r['account'] or '',
                                           r['effective_date'] or '',r['document_id']))


def source_ref(ref):
    return ref['document_id'],ref['version'],ref['uploaded_at']


class RateOperations:
    def __init__(self, store, transactions=None, *, clock=None):
        self.store = store
        self.transactions = transactions or TransactionStore(store.root.parent,store)
        self.clock = clock or (lambda: now())
        self.db = store.root / 'operations.sqlite3'
        with self.connection(True) as con:
            version = con.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0,1):
                raise RuntimeError('不支持的运营库版本')
            if version == 0:
                con.execute('CREATE TABLE objects(kind TEXT NOT NULL,id TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(kind,id))')
                con.execute('CREATE TABLE balances(day TEXT PRIMARY KEY,id TEXT NOT NULL)')
                con.execute('CREATE TABLE postings(source TEXT,batch TEXT,row_key TEXT,slot TEXT,rate TEXT,stamp TEXT,value TEXT NOT NULL,PRIMARY KEY(source,batch,row_key))')
                con.execute('CREATE INDEX ledger_slot ON postings(slot,rate)')
                con.execute('PRAGMA user_version=1')
            con.execute('CREATE TABLE IF NOT EXISTS quarter_balances(day TEXT PRIMARY KEY,id TEXT NOT NULL)')

    @contextmanager
    def connection(self, write=False):
        con = sqlite3.connect(self.db, timeout=15)
        con.row_factory = sqlite3.Row
        try:
            con.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield con
            con.commit()
        finally:
            con.close()

    def record(self,kind,ident):
        with self.connection() as con:
            return fetch(con,kind,ident)

    def listing(self,kind):
        with self.connection() as con:
            return objects(con,kind)

    def _balance_preview(self, data, filename):
        stamp = self.clock()
        day = business_day(stamp)
        with self.store.connection() as src:
            rows,counts = balance_rows(data,filename,BranchNames(self.store._matcher(src)))
        return dict(id=uuid.uuid4().hex, filename=clean_filename(filename), sha256=hashlib.sha256(data).hexdigest(),
                    created_at=stamp, business_date=day, status='preview', version=1, counts=counts, items=rows)

    def preview_balance(self, data, filename):
        obj = self._balance_preview(data, filename)
        with self.connection(True) as con:
            obj['previous_id'] = self._balance_id(con, obj['business_date'])
            save(con, 'balance-imports', obj)
            return summary(obj)

    @staticmethod
    def _balance_id(con,day,latest=False):
        condition = 'day<=? ORDER BY day DESC LIMIT 1' if latest else 'day=?'
        row = con.execute('SELECT id FROM balances WHERE '+condition,(day,)).fetchone()
        return row[0] if row else None

    def commit_balance(self,ident,version):
        with self.connection(True) as con:
            obj = fetch(con,'balance-imports',ident)
            require_version(version,1)
            return self._adopt_balance(con, obj)

    def _adopt_balance(self, con, obj):
        if obj['status'] != 'committed':
            day = obj['business_date']
            if self._balance_id(con,day) != obj['previous_id']:
                raise RateConflictError('同日已提交其他快照，请重新预览')
            con.execute('INSERT INTO balances VALUES (?,?) ON CONFLICT(day) DO UPDATE SET id=excluded.id',(day,obj['id']))
            obj.update(status='committed',version=2,committed_at=self.clock())
            save(con,'balance-imports',obj)
        return summary(obj)

    @staticmethod
    def _mapping_rows(items,source):
        source = required_text(source,'对照来源')
        if not isinstance(items,list) or not 1 <= len(items) <= 20000:
            raise ValueError('映射须为非空有界列表')
        records = {}
        for index,row in enumerate(items,1):
            if not isinstance(row,dict):
                raise ValueError('映射行必须为对象')
            holder = required_text(row.get('holder'),'户名')
            account = row.get('account','')
            if account:
                account = normalize_account(account)['value']
                if not account:
                    raise ValueError('映射账号无效')
            elif account != '':
                raise ValueError('映射账号须为文本')
            code = required_text(row.get('product_code'),'产品代码')
            key = fingerprint([holder,account])
            if key in records and records[key]['product_code'] != code:
                raise ValueError('同一户名和账号出现多个产品码')
            records[key] = dict(id=key,holder=holder,account=account,product_code=code,source=source,
                                sheet=row.get('sheet',''),source_row=row.get('source_row',index))
        return list(records.values())

    def preview_mapping(self, items, source):
        records = self._mapping_rows(items, source)
        with self.connection(True) as con:
            obj = dict(id=uuid.uuid4().hex,items=records,source=source,version=1,status='preview',
                       baseline=fingerprint(objects(con,'mapping')),created_at=self.clock())
            save(con,'mapping-preview',obj)
            return obj

    def publish_mapping(self,ident,version):
        with self.connection(True) as con:
            obj = fetch(con,'mapping-preview',ident)
            require_version(version,1)
            if obj['status'] != 'published':
                if obj['baseline'] != fingerprint(objects(con,'mapping')):
                    raise RateConflictError('对照已变化，请重新预览')
                for row in obj['items']:
                    save(con,'mapping',dict(row,publication_id=ident))
                obj.update(status='published',version=2)
                save(con,'mapping-preview',obj)
            return summary(obj)

    def preview_reference_batch(self, balance_file, mapping_files):
        from .rate_operations_files import mapping_rows
        if not isinstance(mapping_files, list) or len(mapping_files) > 20 or not (balance_file or mapping_files):
            raise ValueError('请选择一份完整余额表或不超过20份特殊产品对照')
        files, gathered = [], {}
        balance = self._balance_preview(*balance_file) if balance_file else None
        if balance:
            files.append(dict(kind='balance', filename=balance['filename'], sha256=balance['sha256'],
                              rows=len(balance['items']), counts=balance['counts']))
        for data, name in mapping_files:
            name = clean_filename(name)
            records = self._mapping_rows(mapping_rows(data, name), name)
            for row in records:
                old = gathered.setdefault(row['id'], row)
                if old['product_code'] != row['product_code']:
                    raise ValueError(f'{name} 与其他对照文件给同一户名和账号指定了不同产品代码')
            files.append(dict(kind='mapping', filename=name, sha256=hashlib.sha256(data).hexdigest(), rows=len(records)))
        if len(gathered) > 20000:
            raise ValueError('整批对照超过20000行')
        with self.connection(True) as con:
            if balance:
                balance['previous_id'] = self._balance_id(con, balance['business_date'])
            obj = dict(id=uuid.uuid4().hex, status='preview', version=1, created_at=self.clock(), files=files,
                       balance=balance, mappings=list(gathered.values()), baseline=fingerprint(objects(con,'mapping')))
            save(con, 'reference-batches', obj)
            return self._reference_summary(obj)

    @staticmethod
    def _reference_summary(obj):
        balance = obj['balance'] or {}
        return {'id':obj['id'], 'status':obj['status'], 'version':obj['version'], 'files':obj['files'], 'business_date':balance.get('business_date'),
                'replaces_balance':bool(balance.get('previous_id')), 'mapping_count':len(obj['mappings']),
                'mapping_sample':obj['mappings'][:10], 'balance_sample':balance.get('items',[])[:10]}

    def commit_reference_batch(self, ident, version):
        with self.connection(True) as con:
            obj = fetch(con, 'reference-batches', ident)
            require_version(version, 1)
            if obj['status'] != 'committed':
                if obj['mappings'] and obj['baseline'] != fingerprint(objects(con,'mapping')):
                    raise RateConflictError('特殊产品对照已变化，请重新预览')
                if obj['balance']:
                    self._adopt_balance(con, obj['balance'])
                for row in obj['mappings']:
                    save(con, 'mapping', dict(row, publication_id=ident))
                obj.update(status='committed', version=2, committed_at=self.clock())
                save(con, 'reference-batches', obj)
            return self._reference_summary(obj)

    @staticmethod
    def _mapped(mapping,raw,account):
        holder = raw.get('holder','')
        if raw.get('product_code'):
            return raw['product_code'], None
        item = mapping.get((holder,account)) or mapping.get((holder,''))
        return (item['product_code'],item) if item else ('',None)

    @staticmethod
    def _mapping(con):
        return {(r['holder'],r['account']):r for r in objects(con,'mapping')}

    @contextmanager
    def projection(self):
        with self.connection() as con:
            projection = Projection(con)
        yield projection

    def _inventory(self, con, src):
        projection = Projection(con)
        master = projection.master
        matcher = self.store._matcher(src)
        branches = BranchNames(matcher)
        docs = projection.map_documents(self.store._documents(src, include_pending_work=True))
        source_rows = rate_timeline.effective_segments(docs, matcher)
        rows = projection.apply_segments(source_rows, include_retired=True)
        accounts = {}
        for ident, group in group_accounts(rows).items():
            first = max(group, key=lambda r: (r['uploaded_at'], r['effective_date'] or ''))
            segments = [s for s in group if s['kind'] == 'segment']
            issues = sorted({reason for r in group if r['kind'] == 'review_item' for reason in r['issues']})
            item = {k:first.get(k,'') for k in ('institution','product_code','account','holder','opening_bank',
                                                 'currency','document_id','version','source_revision','job_id')}
            item.update(id=ident, bank_id=first['master_bank_id'], status=first['master_status'],
                        issues=issues, segments=segments,
                        has_letter_evidence=True, latest_source_at=first['uploaded_at'],
                        revision=fingerprint(group), anchor=first['master_anchor'],
                        source_locator=first['master_source_locator'])
            accounts[ident] = item
        for ident, record in master.accounts.items():
            if ident in accounts:
                continue
            item = dict(record['last_known'])
            bank = master.banks.get(item['bank_id'])
            item.update(id=ident, status='retired' if bank and bank['status']=='retired' else record['status'],
                        institution=bank['institution'] if bank else record['institution'], segments=[],
                        issues=['LETTER_NOT_FOUND'], has_letter_evidence=False,
                        anchor=record.get('anchor'), source_locator=record.get('source_locator'))
            item['revision'] = fingerprint([record, item['status'], item['institution']])
            accounts[ident] = item
        banks = {}
        for row in source_rows:
            if row['account']:
                ident = master.bank_names.get(bank_key(row['institution']), bank_identity(row))
                banks[ident] = dict(id=ident, institution=row['institution'], status='active')
        for ident, record in master.banks.items():
            banks[ident] = {k:record[k] for k in ('id','institution','status')}
        for bank in banks.values():
            config = master.banks.get(bank['id'], {}).get('short_parts')
            bank.update(presentation(bank['institution'], config))
            bank.update(short_parts=config, account_ids=[], combinations={}, selectable_account_ids=[])
        for account in accounts.values():
            # The balance's investment name identifies the deposit bank, which
            # can differ from the account's opening bank.
            account['branch'] = branches.resolve(account['institution'])
            config = master.banks.get(account['bank_id'], {}).get('short_parts')
            full = next((seg['institution_full'] for seg in reversed(account['segments']) if seg.get('institution_full')),account['institution'])
            account.update(presentation(full, config))
            account['can_bulk'] = bool(account['status'] == 'active' and account['segments'])
            if account['status'] != 'active':
                continue
            bank = banks.setdefault(account['bank_id'], dict(id=account['bank_id'], institution=account['institution'],
                                                             status='active', account_ids=[], combinations={}, short_parts=config,
                                                             selectable_account_ids=[], **presentation(account['institution'], config)))
            bank['account_ids'].append(account['id'])
            if account['can_bulk']:
                bank['selectable_account_ids'].append(account['id'])
            segments = [{k:s[k] for k in ('effective_date','end_date_exclusive','rate')} for s in account['segments']]
            if segments:
                key = fingerprint(segments)
                bank['combinations'].setdefault(key, dict(segments=segments,account_ids=[]))['account_ids'].append(account['id'])
        for bank in banks.values():
            bank['account_ids'].sort()
            bank['selectable_account_ids'].sort()
            bank['account_count'] = len(bank['account_ids'])
            bank['combinations'] = list(bank['combinations'].values())
            stored = master.banks.get(bank['id'], {})
            bank['revision'] = fingerprint([bank, stored.get('job_id')])
        return banks, accounts, master, matcher

    def _accounts(self, con, src):
        _, accounts, _, _ = self._inventory(con, src)
        return [a for a in accounts.values() if a['status']=='active' and a['has_letter_evidence']]

    def accounts(self, status='active'):
        with self.connection() as con, self.store.connection() as src:
            _, accounts, _, _ = self._inventory(con, src)
            return [a for a in accounts.values() if a['status']==status]

    def banks(self, status='active'):
        with self.connection() as con, self.store.connection() as src:
            banks, _, _, _ = self._inventory(con, src)
            return [b for b in banks.values() if b['status']==status]

    def preview_master(self, resource, payload):
        req = master_data.validate_request(resource, payload)
        ident = uuid.uuid4().hex
        with self.store.connection() as src, self.connection(True) as con:
            banks, accounts, master, matcher = self._inventory(con, src)
            plan = master_data.plan_change(resource, req, req.get('id', ident), banks, accounts, master, matcher)
            job = dict(plan, id=ident, status='preview', digest=fingerprint(plan), request=req, created_at=self.clock())
            save(con, 'master-jobs', job)
            return job

    def apply_master(self, ident, digest):
        with self.store.connection() as src, self.connection(True) as con:
            job = fetch(con, 'master-jobs', ident)
            if job['digest'] != digest:
                raise RateConflictError('确认摘要与主档预览不符')
            if job['status'] == 'applied':
                return summary(job)
            banks, accounts, master, matcher = self._inventory(con, src)
            target = job['target_id']
            req = job['request']
            try:
                plan = master_data.plan_change(job['resource'], req, target, banks, accounts, master, matcher)
            except KeyError as exc:
                raise RateConflictError('预览目标已变化，请重新预览') from exc
            if fingerprint(plan) != digest:
                raise RateConflictError('预览目标或影响范围已变化，请重新预览')
            after = plan['after']
            if job['resource'] == 'bank':
                prior = master.banks.get(target, {})
                names = set(prior.get('names', ()))
                if plan['before']:
                    names.add(bank_key(plan['before']['institution']))
                names.add(bank_key(after['institution']))
                save(con, 'master-bank', dict(id=target, institution=after['institution'], names=sorted(names),
                                              legal_id=matcher.match(after['institution']).get('legal_id'),
                                              status=after['status'], short_parts=after.get('short_parts'), job_id=ident))
            else:
                prior = master.accounts.get(target, {})
                fields = dict(prior.get('fields', {}))
                cutoffs = dict(master.field_cutoffs.get(target, {}))
                for field, value in req.get('fields', {}).items():
                    if job['before'] is None or value != job['before'].get(field):
                        fields[field] = value
                        cutoffs[field] = accounts.get(target, {}).get('latest_source_at', '')

                origin = prior.get('origin', 'manual' if req['action']=='create' else 'letter')
                last_known = {k:after[k] for k in master_data.ACCOUNT_FIELDS}
                anchor = prior.get('anchor') or (accounts[target]['anchor'] if target in accounts else None)
                locator = prior.get('source_locator') or (accounts[target]['source_locator'] if target in accounts else None)
                save(con, 'master-account', dict(id=target, fields=fields, field_cutoffs=cutoffs, last_known=last_known, origin=origin, source_locator=locator,
                        anchor=anchor, institution=after['institution'], legal_id=matcher.match(after['institution']).get('legal_id'),
                        status=after['status'], job_id=ident))
            job.update(status='applied', applied_at=self.clock())
            save(con, 'master-jobs', job)
            return summary(job)

    def preview_bulk(self,ids,segments,mode='replace'):
        if mode != 'replace' or not isinstance(ids,list) or not 1 <= len(ids) <= 20000 or not all(isinstance(x,str) for x in ids) or len(set(ids)) != len(ids):
            raise ValueError('须明确选择唯一账号和替换模式')
        after = segments_input(segments)
        with self.connection(True) as con, self.store.connection() as src:
            wanted = set(ids)
            selected = [a for a in self._accounts(con,src) if a['id'] in wanted and a['can_bulk']]
            if len(selected) != len(wanted) or {a['id'] for a in selected} != wanted:
                raise RateConflictError('所选账号已变化、已停用或缺少可维护的函件利率段，请重新选择')
            items = [dict(id=a['id'],account=a['account'],bank_id=a['bank_id'],institution=a['institution'],
                          revision=a['revision'],source_revision=a['source_revision'],before=a['segments'],after=after) for a in selected]
            touched = [s for i in items for s in [*i['before'],*i['after']]]
            ends = [s.get('end_date_exclusive') for s in touched]
            obj = dict(id=uuid.uuid4().hex,created_at=self.clock(),status='preview',mode=mode,items=items,digest=fingerprint(items),
                       account_count=len(items),banks=sorted({a['institution'] for a in selected}),
                       effective_range=dict(start=min(s['effective_date'] for s in touched),end_date_exclusive=max(ends) if all(ends) else None))
            save(con,'bulk-jobs',obj)
            return obj

    def apply_bulk(self,ident,digest):
        with self.connection(True) as con, self.store.connection() as src:
            job = fetch(con,'bulk-jobs',ident)
            if digest != job['digest']:
                raise RateConflictError('确认摘要与预览不符')
            if job['status'] != 'applied':
                current = {a['id']:a['revision'] for a in self._accounts(con,src)}
                for item in job['items']:
                    if current.get(item['id']) != item['revision']:
                        raise RateConflictError('所选账号在预览后发生变化')
                for item in job['items']:
                    refs = sorted({source_ref(ref) for seg in item['before'] for ref in seg['sources']})
                    save(con,'account-override',dict(id=item['id'],source_revision=item['source_revision'],source_refs=refs,
                                                    job_id=ident,segments=item['after']))
                job.update(status='applied',applied_at=self.clock())
                save(con,'bulk-jobs',job)
            return summary(job)

    def letter_results(self):
        with self.connection() as con, self.store.connection() as src:
            day = business_day(self.clock())
            snap = self._balance_id(con,day,latest=True)
            balances = fetch(con,'balance-imports',snap)['items'] if snap else []
            depts = departments(balances)
            results = []
            for a in self._accounts(con,src):
                for s in a['segments'] or [{}]:
                    results.append({**{k:v for k,v in a.items() if k != 'segments'},**s,
                                    **department_for(depts,a['product_code'],bool(snap))})
            return results

    def confirm(self,ident,kind,*,current_only=False):
        if kind not in ('transaction','legacy'):
            raise ValueError('source_kind 必须为 transaction 或 legacy')
        reader = self.transactions if kind == 'transaction' else self.store
        batch = reader.batch(ident)
        if batch.get('policy') != rate_timeline.POLICY or batch.get('source_kind') != kind:
            raise ValueError('此批次缺少本期上传日核对依据，须重新正式比较')
        day = date_value(batch.get('business_day'))
        if day != business_day(batch['uploaded_at']):
            raise ValueError('冻结批次的业务日与上传时间不一致')
        with self.connection(True) as con:
            receipt_key = kind + ':' + ident
            prior = con.execute("SELECT value FROM objects WHERE kind='receipt' AND id=?",(receipt_key,)).fetchone()
            if prior:
                return json.loads(prior[0])
            if batch.get('comparison_revision') != rate_timeline.COMPARISON_REVISION:
                # A durable upload can still be pending when the rules change. A receipt
                # records that it needs a new comparison without posting its old result.
                receipt = dict(id=receipt_key,batch_id=ident,business_date=day,status='requires_recompare',
                               registered=0,duplicates=0,skipped=len(batch['rows']),items=[
                                   dict(row_key=row.get('transaction_row_id') or str(index+1),status='skipped',
                                        reason='COMPARISON_RULES_UPDATED') for index,row in enumerate(batch['rows'])
                               ])
                save(con,'receipt',receipt)
                return receipt
            if current_only and kind == 'transaction':
                current = reader.list(page_size=1)
                if current['batch_id'] != ident or current['comparison_stale']:
                    raise RateConflictError('交易表或函件已更新，请重新核对当前交易表再登记')
            inputs = {str(v['row_key']):v for v in rate_timeline.ledger_inputs(batch)}
            # The department must come from a snapshot available at comparison time,
            # including when the posting is delivered after another same-day import.
            known = con.execute("""
                SELECT id FROM objects WHERE kind='balance-imports'
                  AND json_extract(value,'$.business_date')=?
                  AND julianday(json_extract(value,'$.committed_at'))<=julianday(?)
                ORDER BY json_extract(value,'$.committed_at') DESC,rowid DESC LIMIT 1
                """,(day,batch['created_at'])).fetchone()
            snap = known[0] if known else None
            depts = departments(fetch(con,'balance-imports',snap)['items']) if snap else {}
            receipt = dict(id=receipt_key,batch_id=ident,business_date=day,registered=0,duplicates=0,skipped=0,items=[])
            for index,row in enumerate(batch['rows']):
                row_key = row.get('transaction_row_id') or str(index+1)
                v = inputs.get(row_key)
                value = None
                if v and v['product_code'] and v['account'] and v['institution']:
                    match = row['matches'][0]['institution_match']
                    display = {k:match[k] for k in ('institution_full','institution_display','institution_short_parts','institution_short_source') if k in match}
                    value = {k:v[k] for k in ('holder','account','product_code','opening_bank','institution','rate',
                                              'effective_date','end_date_exclusive','coverage_start')}
                    value.update(bank_id=v['institution_id'] or bank_key(v['institution']),business_date=day,
                                 letter_segments=v['sources'], **display,
                                 **department_for(depts, v['product_code'], bool(snap)))
                if not value:
                    receipt['skipped'] += 1
                    receipt['items'].append(dict(row_key=row_key,status='skipped',reason=row['status'] if row['status'] != 'passed' else 'IDENTITY_REQUIRED'))
                    continue
                slot = fingerprint([value[k] for k in ('business_date','bank_id','product_code','account','effective_date')])
                ledger_id = fingerprint([slot,value['rate']])
                source = dict(source_kind=kind,batch_id=ident,row_key=row_key,filename=batch['filename'],
                              created_at=batch['created_at'],balance_snapshot_id=snap,original=row.get('original'),
                              letter_segments=value.pop('letter_segments'))
                existing = con.execute('SELECT 1 FROM postings WHERE slot=? AND rate=? LIMIT 1',(slot,value['rate'])).fetchone()
                value.update(id=ledger_id,source=source)
                con.execute('INSERT INTO postings VALUES (?,?,?,?,?,?,?)',(kind,ident,row_key,slot,value['rate'],batch['created_at'],dumps(value)))
                receipt['duplicates' if existing else 'registered'] += 1
                receipt['items'].append(dict(row_key=row_key,status='registered',ledger_id=ledger_id))
            save(con,'receipt',receipt)
            return receipt

    @staticmethod
    def _ledger(con,history=False):
        grouped = defaultdict(dict)
        chains = defaultdict(list)
        for r in con.execute('SELECT slot,value FROM postings ORDER BY stamp,rowid'):
            v = json.loads(r['value'])
            slot = r['slot']
            source = v.pop('source')
            previous = grouped[slot].get(v['id'])
            if previous is None:
                v['sources'] = [source]
                grouped[slot][v['id']] = v
            else:
                # A repeated success adds provenance. Its later balance/alias cannot rewrite frozen fields.
                previous['sources'].append(source)
            if not chains[slot] or chains[slot][-1] != v['id']:
                chains[slot].append(v['id'])
        identities = defaultdict(list)
        for slot, versions in grouped.items():
            for ident, v in versions.items():
                key = (v.get('bank_id') or '', v.get('product_code') or '', v.get('account') or '',
                       (v.get('effective_date') or '').replace('-', ''))
                identities[key].append((slot, ident, v))
        result = []
        for items in identities.values():
            def posted_at(row):
                stamps = [source.get('created_at') or '' for source in row.get('sources') or [] if isinstance(source, dict)]
                return min(stamps) if stamps else ''
            ordered = sorted(items, key=lambda item: (
                (item[2].get('business_date') or '').replace('-', ''),
                posted_at(item[2]),
                chains[item[0]].index(item[1]) if item[1] in chains[item[0]] else 0))
            chain_ids = [ident for _, ident, _ in ordered]
            active_id = chain_ids[-1]
            for _, ident, v in ordered:
                active = ident == active_id
                if active or history:
                    result.append(dict(v, active=active, correction_chain=chain_ids))
        return sorted(result,key=lambda r:(r['business_date'],r['effective_date'],r['id']),reverse=True)

    def ledger(self,history=False):
        with self.connection() as con:
            return self._ledger(con,history)

    def run(self,kind,day,start=None):
        day = date_value(day)
        with self.connection(True) as con, self.store.connection() as src:
            ident = self._balance_id(con,day,latest=kind=='quarter-runs')
            snapshot = fetch(con,'balance-imports',ident) if ident else None
            rows = snapshot['items'] if snapshot else []
            accounts = self._accounts(con,src)
            imports = []
            if start:
                from .rate_quarter_history import confirmed_imports
                imports = confirmed_imports(con, int(day[:4]), int(day[4:6])//3)
            items = reconcile(rows,accounts,self._ledger(con),day,start,imports,has_snapshot=snapshot is not None)
            counts = dict(Counter(x['status'] for x in items),total=len(items))
            status = 'missing_snapshot' if not snapshot else 'empty_snapshot' if not rows else 'complete'
            # Content-addressed frozen result. Re-generation with identical inputs reuses notes.
            obj = dict(snapshot_id=ident,business_date=day,status=status,counts=counts,items=items)
            if start:
                obj.update(start_date=start,settlement_date=day)
            run_id = fingerprint([kind,obj])
            if con.execute('SELECT 1 FROM objects WHERE kind=? AND id=?',(kind,run_id)).fetchone():
                return summary(fetch(con,kind,run_id))
            obj.update(id=run_id,created_at=self.clock())
            if start:
                for i in items:
                    note = con.execute("SELECT value FROM objects WHERE kind='quarter-note' AND id=?",(day+':'+i['id'],)).fetchone()
                    if note:
                        i.update(json.loads(note[0])['fields'])
                        i['annotation'] = json.loads(note[0])
            save(con,kind,obj)
            return summary(obj)

    def daily(self,day):
        return self.run('daily-runs',day)

    def quarter(self,year,quarter):
        from .rate_quarter_history import period
        start,day = period(year,quarter)
        return self.run('quarter-runs',day,start)

    def annotate(self,ident,item_id,version,fields,reason):
        reason = required_text(reason,'标注依据')
        if not isinstance(fields,dict) or not fields or not set(fields) <= set(QUARTER_FIELDS[:-1]):
            raise ValueError('只能维护表9的七个业务字段')
        if not all(isinstance(v,str) and len(v)<=500 for v in fields.values()):
            raise ValueError('标注值须为有界文本')
        fields = dict(fields)
        if fields.get('rate'):
            fields['rate'] = percent(fields['rate'])
        if fields.get('effective_date'):
            fields['effective_date'] = date_value(fields['effective_date'])
        with self.connection(True) as con:
            run = fetch(con,'quarter-runs',ident)
            row = next((i for i in run['items'] if i['id']==item_id),None)
            if not row:
                raise KeyError(item_id)
            require_version(version,row['version'])
            key = run['settlement_date']+':'+item_id
            current = con.execute("SELECT value FROM objects WHERE kind='quarter-note' AND id=?",(key,)).fetchone()
            if current and json.loads(current[0])['revision'] != row.get('annotation',{}).get('revision'):
                raise RateConflictError('同一账户标注已更新，请刷新当期清单')
            values = dict(row.get('annotation',{}).get('fields',{}),**fields)
            note = dict(id=key,fields=values,reason=reason,revision=uuid.uuid4().hex,created_at=self.clock())
            save(con,'quarter-note',note)
            save(con,'annotation-history',dict(note,id=note['revision'],run_id=ident,item_id=item_id))
            row.update(fields,annotation=note,version=version+1)
            save(con,'quarter-runs',run)
            return row


def departments(rows):
    values = defaultdict(set)
    for r in rows:
        if r.get('product_code'):
            offices = values[r['product_code']]
            value = (r.get('department') or '').strip()
            if value:
                offices.add(value)
    return values


def department_for(index, product, has_snapshot):
    options = index.get(product, set())
    if len(options) == 1:
        return {'department': next(iter(options)), 'department_issue': ''}
    if len(options) > 1:
        issue = '同一产品代码对应多个部门，待核实'
    elif has_snapshot and product in index:
        issue = '余额表中该产品的处室为空'
    elif has_snapshot:
        issue = '已采用余额表未提供此产品的部门'
    else:
        issue = '核对时尚无对应的已采用余额表'
    return {'department': '', 'department_issue': issue}


def reconcile(rows,accounts,ledger,day,quarter_start,history_imports=(),*,has_snapshot=None):
    from .rate_quarter_scope import fill_account, merge_quarter
    grouped = defaultdict(list)
    currency_sets = defaultdict(set)
    by_scope = defaultdict(list)
    by_account = defaultdict(list)
    for row in rows:
        if row['status'] not in ('positive','error'):
            continue
        scope = (row['product_code'],row['branch'])
        key = (*scope,row['currency'],row['rate'])
        if row['status'] == 'error':
            key += (row['sheet'],row['source_row'])
        else:
            currency_sets[scope].add(row['currency'])
        grouped[key].append(row)
    for a in accounts:
        by_scope[a['product_code'],a['branch']].append(a)
    for l in ledger:
        if l['business_date'] <= day:
            by_account[l['product_code'],l['bank_id'],l['account']].append(l)

    results = []
    rate_counts = Counter(k[:3] for k in grouped if len(k)==4)
    for key, members in grouped.items():
        first = members[0]
        product,branch,currency,rate = key[:4]
        with localcontext() as context:
            context.prec = 64
            amount = sum((Decimal(m['amount']) for m in members),Decimal(0)) if first['amount'] is not None else None
        item = dict(id=fingerprint(key),product_code=product,branch=branch,institution=branch,opening_bank='',account='',
                    balance_rate=rate,rate=rate,effective_date='',holder='',currency=currency,
                    amount=format(amount,'f') if amount is not None else None,
                    balance_sources=[dict(sheet=m['sheet'],source_row=m['source_row']) for m in members],
                    status='needs_review',issues=list(first['issues']),version=1,covered=False,updated=False,
                    range_sources=['balance'],history_refs=[],scope_ledger_ids=[],
                    updated_label='待核',today_action=False,ledger_ids=[],candidates=[])
        if first['status'] == 'error':
            item['status'] = 'recognition_error'
        else:
            candidates = []
            for a in by_scope[product,branch]:
                if a['currency'] and a['currency'] != currency:
                    continue
                segments = [s for s in a['segments'] if applies(s,day)]
                candidates.append((a,segments))
            item['candidates'] = [a['account'] for a,_ in candidates]
            if not candidates:
                item.update(status='unmatched',issues=['BALANCE_WITHOUT_MATCHING_LETTER'],updated_label='否')
            elif len(candidates)>1:
                item['issues'] = ['MULTIPLE_ACCOUNTS']
            else:
                a,segs = candidates[0]
                # Allocate identity independently of the rate being audited.
                item['id'] = fingerprint([a['id'],currency,rate if rate_counts[key[:3]]>1 else ''])
                fill_account(item,a,segs,by_account[product,a['bank_id'],a['account']],day,quarter_start,
                             currency_ambiguous=not a['currency'] and len(currency_sets[product,branch])>1)
        results.append(item)
    if quarter_start:
        merge_quarter(results,accounts,ledger,history_imports,day,quarter_start)
    department_index = departments(rows)
    for result in results:
        result.update(department_for(department_index,result['product_code'],bool(rows) if has_snapshot is None else has_snapshot))
        result['computed'] = {f:result.get(f,'') for f in QUARTER_FIELDS}
    return results

