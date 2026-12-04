"""Independent local rate-letter ledger and immutable comparison snapshots."""
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import uuid

from .rate_domain import InstitutionIndex, RateConflictError, bank_key, business_warnings, compare_rows, normalize_account, resolve_letters, sent_time, text_key, unresolved_letter_scopes
from . import rate_timeline
from .rate_files import clean_filename, validate_letter

ConflictError = RateConflictError
MISSING = object()
STATUSES = ('queued', 'processing', 'pending', 'approved', 'failed', 'skipped')
MAX_BATCH_BYTES = 32 * 1024 * 1024
MAX_INPUT_BYTES = 16 * 1024 * 1024


def dumps(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def bounded_dump(value, limit):
    chunks, size = [], 0
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    for chunk in encoder.iterencode(value):
        size += len(chunk.encode('utf-8'))
        if size > limit:
            raise ValueError('核对输入或冻结证据超过字节限额，请拆分交易表；未保存批次')
        chunks.append(chunk)
    return ''.join(chunks)


def _values(value):
    if not isinstance(value, dict) or not isinstance(value.get('accounts'), list) or len(value['accounts']) > 500:
        raise ValueError('函件结果必须包含有界accounts数组')
    if len(dumps(value).encode('utf-8')) > 2_000_000:
        raise ValueError('函件结果过大')
    if type(value.get('is_template')) is not bool:
        raise ValueError('模板标识无效')
    for field in ('institution', 'signed_date'):
        if field in value and not isinstance(value[field], str):
            raise ValueError(f'{field}必须为原文字符串')
    if not isinstance(value.get('warnings', []), list):
        raise ValueError('warnings必须为数组')
    for field in ('conditions', 'principals'):
        records = value.get(field, [])
        if not isinstance(records, list) or len(records) > 200 or any(not isinstance(item, dict) for item in records):
            raise ValueError('条件条款格式无效')
    if any(value.get(key) is not None and not isinstance(value[key], dict) for key in ('principal', 'completeness')):
        raise ValueError('本金或完整性证据格式无效')
    unresolved = value.get('unresolved_clauses', [])
    if not isinstance(unresolved, list) or len(unresolved) > 200:
        raise ValueError('unresolved_clauses必须为至多200项的数组')
    clause_ids = set()
    for clause in unresolved:
        if not isinstance(clause, dict) or any(not isinstance(clause.get(field), str) for field in
                ('id', 'raw_text', 'rate_raw', 'rate_unit', 'effective_date', 'reason')):
            raise ValueError('未决条款的id/raw_text/rate_raw/rate_unit/effective_date/reason必须为字符串')
        if not clause['id'].strip() or clause['id'] in clause_ids or clause['rate_unit'] not in ('auto', 'ratio', 'percent'):
            raise ValueError('未决条款id必须非空且唯一，rate_unit必须为auto/ratio/percent')
        clause_ids.add(clause['id'])
    for account in value['accounts']:
        if not isinstance(account, dict) or not isinstance(account.get('segments'), list) or len(account['segments']) > 200:
            raise ValueError('账户必须包含有界segments数组')
        for field in ('holder', 'product_code', 'account', 'opening_bank'):
            if field in account and not isinstance(account[field], str):
                raise ValueError(f'{field}必须按文本保存，不能丢失前导零')
        for segment in account['segments']:
            if not isinstance(segment, dict):
                raise ValueError('利率段必须是对象')
    return json.loads(dumps(value))


class RateStore:
    def __init__(self, root, *, nas=False):
        self.nas = nas
        self.projection_factory = None
        self.queue_posting = None
        self.root = Path(root).resolve() / 'rate_review'
        self.root.mkdir(parents=True, exist_ok=True)
        self.files = self.root / 'files'
        self.files.mkdir(exist_ok=True)
        self.db = self.root / 'rate.sqlite3'
        with self.connection(write=True) as con:
            version = con.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1):
                raise RuntimeError('不支持的利率数据版本，未执行迁移')
            if version == 0:
                con.execute('''CREATE TABLE letters (
                    id TEXT PRIMARY KEY,sha256 TEXT NOT NULL UNIQUE,filename TEXT NOT NULL,extension TEXT NOT NULL,
                    status TEXT NOT NULL,version INTEGER NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
                    sources TEXT NOT NULL,ocr TEXT,original TEXT,values_json TEXT,error TEXT)''')
                con.execute('''CREATE TABLE reviews (id INTEGER PRIMARY KEY,document_id TEXT NOT NULL REFERENCES letters(id),
                    version INTEGER NOT NULL,action TEXT NOT NULL,actor TEXT NOT NULL,note TEXT NOT NULL,at TEXT NOT NULL,
                    before_result TEXT NOT NULL,after_result TEXT NOT NULL)''')
                con.execute('''CREATE TABLE institutions (id TEXT PRIMARY KEY,name TEXT NOT NULL,name_key TEXT NOT NULL,
                    level TEXT NOT NULL,legal_id TEXT,origin TEXT NOT NULL,document_id TEXT,created_at TEXT NOT NULL)''')
                con.execute('CREATE INDEX institutions_name ON institutions(name_key)')
                con.execute('CREATE TABLE aliases (alias TEXT NOT NULL,institution_id TEXT NOT NULL REFERENCES institutions(id),PRIMARY KEY(alias,institution_id))')
                con.execute('CREATE TABLE batches (id TEXT PRIMARY KEY,created_at TEXT NOT NULL,filename TEXT NOT NULL,value TEXT NOT NULL)')
                con.execute('CREATE INDEX letter_queue ON letters(status,created_at,id)')
                self._seed(con)
                con.execute('PRAGMA user_version=1')

    @contextmanager
    def connection(self, write=False):
        con = sqlite3.connect(self.db, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA foreign_keys=ON')
        try:
            con.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield con
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()

    @staticmethod
    def _seed(con):
        root = Path(__file__).resolve().parent / 'refdata'
        stamp = now()
        for filename in ('rate_institution_legal.jsonl', 'rate_institution_branch.jsonl'):
            rows = [json.loads(line) for line in (root / filename).read_text(encoding='utf-8').splitlines()]
            con.executemany('INSERT INTO institutions VALUES (?,?,?,?,?,?,?,?)',
                            [(row[0], row[1], bank_key(row[1]), row[2], row[4], 'seed', None, stamp) for row in rows])
        aliases = [json.loads(line) for line in (root / 'rate_inst_alias.jsonl').read_text(encoding='utf-8').splitlines()]
        con.executemany('INSERT OR IGNORE INTO aliases VALUES (?,?)', [(row[0], row[1]) for row in aliases])

    @staticmethod
    def _matcher(con):
        return InstitutionIndex([dict(row) for row in con.execute('SELECT * FROM institutions')],
                                [(row[0], row[1]) for row in con.execute('SELECT alias,institution_id FROM aliases')])

    @staticmethod
    def _version(doc, version):
        if type(version) is not int or version != doc['version']:
            raise RateConflictError('函件已更新，请刷新后合并当前修改')

    def _get(self, con, ident, evidence=True, include_history=True, display=True, matcher=None):
        columns = '*' if evidence else 'id,sha256,filename,extension,status,version,created_at,updated_at,sources,values_json,error'
        row = con.execute('SELECT ' + columns + ' FROM letters WHERE id=?', (ident,)).fetchone()
        if not row:
            raise KeyError(ident)
        doc = dict(row)
        doc['values'] = doc.pop('values_json')
        for key in ('sources', 'ocr', 'original', 'values'):
            if key in doc:
                doc[key] = json.loads(doc[key]) if doc[key] is not None else None
        if display:
            self._display(con, doc, matcher)
        if not evidence or not include_history:
            return doc
        doc['history'] = []
        for row in con.execute('SELECT * FROM reviews WHERE document_id=? ORDER BY id', (ident,)):
            item = dict(row)
            for key in ('before_result', 'after_result'):
                item[key] = json.loads(item[key])
            doc['history'].append(item)
        return doc

    def _display(self, con, doc, matcher=None):
        values, status = doc.get('values') or {}, doc['status']
        if doc.get('values') is not None:
            values = doc['values'] = dict(values, warnings=business_warnings(values))
        reasons = [item if isinstance(item, str) else dumps(item) for item in values.get('warnings', [])]
        if status in ('failed', 'skipped'):
            reasons.append(doc.get('error') or '非目标函件或无法识别')
        entries = []
        if status in ('pending', 'approved'):
            entries = resolve_letters([doc], matcher or self._matcher(con))
            if self.nas:
                for entry in entries:
                    entry['issues'] = [issue for issue in entry['issues'] if issue != 'SENT_AT_REQUIRED']
            if values.get('is_template') is not True:
                reasons.append('TEMPLATE_REQUIRED')
            if not bank_key(values.get('institution')):
                reasons.append('IDENTITY_REQUIRED')
            if not values.get('accounts'):
                reasons.append('ACCOUNTS_REQUIRED')
            if values.get('unresolved_clauses'):
                reasons.append('OCR_SCOPE_UNRESOLVED')
        common = list(dict.fromkeys(reasons))

        def account_key(raw):
            # Match resolve_letters' product grouping and normalized merge identity.
            identity = normalize_account(raw.get('account'))['value'] or 'invalid:' + str(raw.get('account'))
            return text_key(raw.get('product_code') or raw.get('holder')), identity

        entries_by_account = {account_key(entry['raw']): entry for entry in entries}
        scoped_warning = any(item.get('notice_candidates') for item in [
            *values.get('conditions', []), *(values.get('principals') or [values.get('principal') or {}])])
        accounts = []
        for index, account in enumerate(values.get('accounts', [])):
            entry = entries_by_account.get(account_key(account), {})
            issues = [*common, *entry.get('issues', [])]
            if scoped_warning and entry and not (entry.get('conditions') or entry.get('principal')):
                issues = [issue for issue in issues if not issue.startswith(('condition_scope_unresolved:', 'condition_rate_unresolved:'))]
            issues = list(dict.fromkeys(issues))
            accounts.append({'index': index, 'display_status': 'reviewed' if status == 'approved' else
                             ('needs_review' if issues else 'recognized') if status == 'pending' else
                             None if status in ('queued', 'processing', 'deleted') else 'unrecognized', 'review_reasons': issues})
        reasons.extend(issue for entry in entries for issue in entry['issues'])
        doc['review_reasons'] = list(dict.fromkeys(reasons))
        doc['display_status'] = ('reviewed' if status == 'approved' else
            ('needs_review' if reasons else 'recognized') if status == 'pending' else
            None if status in ('queued', 'processing', 'deleted') else 'unrecognized')
        doc['account_statuses'] = accounts

    def _documents(self, con, *, include_pending_work=False):
        where = "status!='deleted'" if include_pending_work else "status IN ('pending','approved')"
        size = con.execute('SELECT coalesce(sum(coalesce(length(CAST(values_json AS BLOB)),0) + '
                           'length(CAST(sources AS BLOB))),0) FROM letters WHERE ' + where).fetchone()[0]
        if size > 64 * 1024 * 1024:
            raise ValueError('参与版本解析的工作值超过64MiB，未保存核对批次')
        docs = [self._get(con, row[0], evidence=False, display=False)
                for row in con.execute('SELECT id FROM letters WHERE ' + where + ' ORDER BY id')]
        if self.nas:
            # Upload, source merge and restoration are receipt events; OCR and reviews are not.
            receipts = dict(con.execute("""SELECT document_id, max(at) FROM reviews
                WHERE action IN ('source_merge','restore') GROUP BY document_id"""))
            for doc in docs:
                doc['uploaded_at'] = max(doc['created_at'], receipts.get(doc['id'], ''))
        return docs

    @staticmethod
    def _audit(con, doc, action, values, sources, note, stamp, actor='anonymous', after_status=None):
        before = {key: doc[key] for key in ('version', 'status', 'values', 'sources')}
        status = after_status or {'delete': 'deleted', 'save': 'pending', 'approve': 'approved'}.get(action, doc['status'])
        con.execute('INSERT INTO reviews(document_id,version,action,actor,note,at,before_result,after_result) VALUES (?,?,?,?,?,?,?,?)',
                    (doc['id'], doc['version'] + 1, action, actor, note, stamp, dumps(before),
                     dumps({'version': doc['version'] + 1, 'status': status, 'values': values, 'sources': sources})))

    def get(self, ident):
        with self.connection() as con:
            return self._get(con, ident)

    def file_path(self, ident):
        return self.original_file(ident)[0]

    def original_file(self, ident):
        with self.connection() as con:
            row = con.execute('SELECT sha256,extension,filename FROM letters WHERE id=?', (ident,)).fetchone()
        if row is None:
            raise KeyError(ident)
        return self.files / f"{row['sha256']}.{row['extension']}", row['filename'], row['sha256']

    def apply_recognition(self, ident, version, sha256, revision, ocr, result):
        """Publish a verified recognition run. Never replace a human's working values."""
        with self.connection(write=True) as con:
            self._apply_recognition(con, ident, version, sha256, revision, ocr, result)
            return self._get(con, ident)

    def apply_verified_set(self, candidates):
        """One atomic write for a bounded set of independently validated local results."""
        if not 1 <= len(candidates) <= 100 or len({r['ident'] for r in candidates}) != len(candidates):
            raise ValueError('待修复函件集合无效')
        with self.connection(write=True) as con:
            return [self._apply_recognition(con, **r) for r in candidates]

    def _apply_recognition(self, con, ident, version, sha256, revision, ocr, result):
        if not isinstance(revision, str) or not revision.isascii() or not revision.isprintable() or not 1 <= len(revision) <= 128:
            raise ValueError('识别版本无效')
        values = _values(result)
        if values.get('is_template') is not True or not isinstance(ocr, dict) or not isinstance(ocr.get('pages'), list) or not ocr['pages']:
            raise ValueError('缺少完整识别证据')
        raw = bounded_dump(ocr, 8_000_000)
        encoded = dumps(values)
        fingerprint = hashlib.sha256(dumps([ocr, values]).encode()).hexdigest()
        doc = self._get(con, ident, display=False, include_history=False)
        if type(version) is not int or doc['sha256'] != sha256 or doc['status'] != 'pending' or doc['values'] != doc['original']:
            raise RateConflictError('原件、状态或工作值已变化，请保留当前记录')
        source = self.files / f"{doc['sha256']}.{doc['extension']}"
        if not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != sha256:
            raise RateConflictError('留存原件校验失败')
        history = con.execute('SELECT action,actor,after_result FROM reviews WHERE document_id=? ORDER BY id', (ident,))
        prior_version = None
        for record in history:
            if record['actor'] != 'system' or record['action'] not in ('source_merge', 'reprocess_recognition'):
                raise RateConflictError('已有人工修订或删除历史，不能自动覆盖')
            if record['action'] == 'reprocess_recognition':
                previous = json.loads(record['after_result'])
                if previous.get('revision') == revision:
                    if previous.get('fingerprint') != fingerprint:
                        raise RateConflictError('同一识别版本的候选结果不一致')
                    prior_version = previous['version']
        if prior_version is not None:
            if version not in (prior_version - 1, doc['version']) or doc['version'] != prior_version:
                raise RateConflictError('重复请求的版本与已提交修订不一致')
            if doc['original'] != values or doc['ocr'] != ocr:
                raise RateConflictError('已有更新的识别版本')
            return ident
        self._version(doc, version)
        before = {key: doc[key] for key in ('id', 'sha256', 'version', 'status', 'error', 'sources', 'ocr', 'original', 'values')}
        after = dict(status='pending', version=version+1, revision=revision, fingerprint=fingerprint)
        stamp = now()
        con.execute('INSERT INTO reviews(document_id,version,action,actor,note,at,before_result,after_result) VALUES (?,?,?,?,?,?,?,?)',
                    (ident, version+1, 'reprocess_recognition', 'system', '识别修复：旧证据已归档', stamp, dumps(before), dumps(after)))
        con.execute('UPDATE letters SET version=version+1,updated_at=?,ocr=?,original=?,values_json=?,error=NULL WHERE id=?',
                    (stamp, raw, encoded, encoded, ident))
        return ident

    def ingest(self, data, filename, source=None):
        extension = validate_letter(data, filename)
        filename = clean_filename(filename)
        source = source if source is not None else {'type': 'manual_upload', 'sent_at': None}
        if not isinstance(source, dict) or len(dumps(source)) > 100_000:
            raise ValueError('来源必须为有界对象')
        if source.get('sent_at') not in (None, '') and sent_time(source['sent_at']) is None:
            raise ValueError('发信时间须为带时区的时间或Unix秒/毫秒数值；未知时可留空')
        source = json.loads(dumps(source))
        sha = hashlib.sha256(data).hexdigest()
        with self.connection(write=True) as con:
            existing = con.execute('SELECT id FROM letters WHERE sha256=?', (sha,)).fetchone()
            if existing:
                doc = self._get(con, existing[0])
                if doc['status'] == 'deleted':
                    deletion = next((item for item in reversed(doc['history'])
                                     if item['action'] in ('delete', 'delete_result')
                                     and isinstance(item.get('before_result'), dict)
                                     and item['before_result'].get('status') in STATUSES), None)
                    if deletion is None:
                        raise RateConflictError('缺少有效删除历史，不能自动恢复函件')
                    status = 'pending' if deletion['action'] == 'delete_result' else deletion['before_result']['status']
                    edited = any(item['action'] in ('save', 'approve', 'delete_result') for item in doc['history'])
                    if status == 'failed' and doc['original'] is None and doc['values'] is None and not edited:
                        status = 'queued'
                    sources = doc['sources'] if source in doc['sources'] else [*doc['sources'], source]
                    stamp = now()
                    self._audit(con, doc, 'restore', doc['values'], sources, '恢复同原件及既有人工值', stamp, 'system', after_status=status)
                    con.execute('UPDATE letters SET status=?,sources=?,version=version+1,updated_at=? WHERE id=?',
                                (status, dumps(sources), stamp, doc['id']))
                    return self._get(con, doc['id'])
                if self.nas or source not in doc['sources']:
                    sources = doc['sources'] if source in doc['sources'] else [*doc['sources'], source]
                    stamp = now()
                    self._audit(con, doc, 'source_merge', doc['values'], sources, '合并同原件来源', stamp, 'system')
                    con.execute('UPDATE letters SET sources=?,version=version+1,updated_at=? WHERE id=?', (dumps(sources), stamp, doc['id']))
                return self._get(con, doc['id'])
            target = self.files / f'{sha}.{extension}'
            if not target.exists():
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile(dir=self.files, prefix=sha + '-', suffix='.tmp', delete=False) as stream:
                        temporary = Path(stream.name)
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, target)
                finally:
                    if temporary is not None and temporary.exists():
                        temporary.unlink()
            ident, stamp = uuid.uuid4().hex, now()
            con.execute('INSERT INTO letters VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (ident, sha, filename, extension, 'queued', 1, stamp, stamp, dumps([source]), None, None, None, None))
            return self._get(con, ident)

    def claim(self):
        with self.connection(write=True) as con:
            row = con.execute("SELECT id FROM letters WHERE status='queued' ORDER BY created_at,id LIMIT 1").fetchone()
            if not row:
                return None
            con.execute("UPDATE letters SET status='processing',version=version+1,updated_at=? WHERE id=?", (now(), row[0]))
            return self._get(con, row[0])

    def complete(self, ident, ocr, result):
        values = _values(result)
        if len(dumps(ocr).encode('utf-8')) > 8_000_000:
            raise ValueError('OCR证据超过限制')
        with self.connection(write=True) as con:
            doc = self._get(con, ident)
            if doc['status'] != 'processing':
                raise RateConflictError('函件不再处于识别中，不能覆盖结果')
            con.execute('UPDATE letters SET status=?,version=version+1,updated_at=?,ocr=?,original=?,values_json=?,error=NULL WHERE id=?',
                        ('pending' if values['is_template'] else 'skipped', now(), dumps(ocr), dumps(values), dumps(values), ident))
            return self._get(con, ident)

    def fail(self, ident, error):
        with self.connection(write=True) as con:
            doc = self._get(con, ident)
            if doc['status'] != 'processing':
                raise RateConflictError('函件不再处于识别中，不能标记失败')
            con.execute("UPDATE letters SET status='failed',version=version+1,updated_at=?,error=? WHERE id=?", (now(), str(error)[:2000], ident))
            return self._get(con, ident)

    def recover(self):
        with self.connection(write=True) as con:
            return con.execute("UPDATE letters SET status='queued',version=version+1,updated_at=? WHERE status='processing'", (now(),)).rowcount

    def list(self, q='', status='', page=1, page_size=20):
        if type(page) is not int or type(page_size) is not int or page < 1 or not 1 <= page_size <= 100 or status not in ('', *STATUSES) or not isinstance(q, str) or len(q) > 300:
            raise ValueError('分页或查询条件无效')
        with self.connection() as con:
            counts = dict.fromkeys(STATUSES, 0)
            counts.update({row[0]: row[1] for row in con.execute("SELECT status,count(*) FROM letters WHERE status!='deleted' GROUP BY status")})
            where = "status!='deleted' AND (?='' OR status=?) AND (?='' OR instr(filename,?)>0 OR instr(coalesce(values_json,''),?)>0)"
            args = (status, status, q, q, q)
            total = con.execute('SELECT count(*) FROM letters WHERE ' + where, args).fetchone()[0]
            ids = con.execute('SELECT id FROM letters WHERE ' + where + ' ORDER BY created_at DESC,id LIMIT ? OFFSET ?', (*args, page_size, (page - 1) * page_size)).fetchall()
            items = []
            matcher = self._matcher(con)
            for row in ids:
                items.append(self._get(con, row[0], evidence=False, matcher=matcher))
            return {'items': items, 'total': total, 'page': page, 'page_size': page_size, 'counts': counts}

    def delete(self, ident, version):
        with self.connection(write=True) as con:
            doc = self._get(con, ident)
            if doc['status'] == 'deleted':
                raise KeyError(ident)
            self._version(doc, version)
            if doc['status'] in ('queued', 'processing'):
                raise RateConflictError('识别队列中的函件不能删除，请等待识别终结')
            stamp = now()
            self._audit(con, doc, 'delete', doc['values'], doc['sources'], '整函软删除，保留原件及历史', stamp)
            con.execute("UPDATE letters SET status='deleted',version=version+1,updated_at=? WHERE id=?", (stamp, ident))
            return self._get(con, ident)

    def delete_result(self, ident, version, account_index, segment_index):
        with self.connection(write=True) as con:
            doc = self._get(con, ident)
            if doc['status'] == 'deleted':
                raise KeyError(ident)
            self._version(doc, version)
            if doc['status'] not in ('pending', 'approved'):
                raise RateConflictError('当前函件状态不允许删除结果，请等待识别完成')
            values = _values(doc['values'])
            accounts = values['accounts']
            if type(account_index) is not int or not 0 <= account_index < len(accounts):
                raise ValueError('account_index必须是当前原函有效账户下标整数')
            segments = accounts[account_index]['segments']
            if type(segment_index) is not int or not 0 <= segment_index < len(segments):
                raise ValueError('segment_index必须是当前账户有效利率段下标整数')
            del segments[segment_index]
            if not segments:
                del accounts[account_index]
            status = 'deleted' if not accounts and not values.get('unresolved_clauses') else 'pending'
            stamp = now()
            self._audit(con, doc, 'delete_result', values, doc['sources'],
                        f'仅删除当前原函结果 account_index={account_index},segment_index={segment_index}',
                        stamp, actor='human', after_status=status)
            con.execute('UPDATE letters SET values_json=?,status=?,version=version+1,updated_at=? WHERE id=?',
                        (dumps(values), status, stamp, ident))
            return self._get(con, ident)

    def review(self, ident, version, values, action='save', note='', sent_at=MISSING):
        if action not in ('save', 'approve') or not isinstance(note, str) or len(note) > 4000:
            raise ValueError('复核操作或备注无效')
        values = _values(values)
        with self.connection(write=True) as con:
            doc = self._get(con, ident)
            self._version(doc, version)
            if doc['status'] not in ('pending', 'approved'):
                raise ValueError('当前函件不可人工修改')
            for field in ('conditions', 'principal', 'principals'):
                observed = (doc['original'] or {}).get(field)
                if observed:
                    if field in values and values[field] != observed:
                        raise ValueError('本金及支取条件必须保留原文依据')
                    values[field] = observed
            sources = json.loads(dumps(doc['sources']))
            if sent_at is not MISSING:
                if sent_at not in (None, '') and sent_time(sent_at) is None:
                    raise ValueError('补充发信时间须为带时区的时间或Unix秒/毫秒数值')
                if not any(source.get('type') == 'manual_upload' for source in sources) or any(source.get('type') != 'manual_upload' and sent_time(source.get('sent_at')) is not None for source in sources):
                    raise ValueError('只能补充手动上传的发信时间，不能覆盖原消息来源时间')
                for source in sources:
                    if source.get('type') == 'manual_upload':
                        source['sent_at'] = sent_at or None
            proposed = dict(doc, values=values, sources=sources, status='approved' if action == 'approve' else 'pending')
            matcher = self._matcher(con)
            if action == 'approve':
                if values['is_template'] is not True or not values['accounts'] or not bank_key(values.get('institution')):
                    raise ValueError('通过需确认模板、银行机构及非空账户')
                # Validate the proposed letter alone even when a newer version supersedes it.
                documents = [proposed if item['id'] == ident else item for item in self._documents(con)]
                with self.projection() as projection:
                    if projection is not None:
                        documents = projection.map_documents(documents)
                        proposed = next(item for item in documents if item['id'] == ident)
                    entries = resolve_letters([proposed], matcher, separate_branches=self.nas)
                    forbidden = {issue for entry in entries for issue in entry['issues']} - {'SENT_AT_REQUIRED'}
                    if forbidden or not entries:
                        raise ValueError('账户或利率段不完整/有冲突：' + ','.join(sorted(forbidden)))
                    numbers = {item['account'] for item in entries}
                    conflicts = any(entry['account'] in numbers and 'ACCOUNT_IDENTITY_CONFLICT' in entry['issues']
                                    for entry in resolve_letters(documents, matcher, separate_branches=self.nas))
                if conflicts:
                    raise ValueError('账号跨银行或产品户重复，不能通过')
                for name in [values.get('institution'), *[account.get('opening_bank') for account in values['accounts']]]:
                    if name and not matcher.match(name)['matched']:
                        key = bank_key(name)
                        if not con.execute('SELECT 1 FROM institutions WHERE name_key=?', (key,)).fetchone():
                            con.execute('INSERT INTO institutions VALUES (?,?,?,?,?,?,?,?)',
                                        (uuid.uuid4().hex, name, key, 'BRANCH' if any(word in name for word in ('分行', '支行')) else 'HQ', None, 'manual', ident, now()))
            stamp = now()
            self._audit(con, doc, action, values, sources, note, stamp)
            con.execute('UPDATE letters SET values_json=?,sources=?,status=?,version=version+1,updated_at=? WHERE id=?',
                        (dumps(values), dumps(sources), proposed['status'], stamp, ident))
            return self._get(con, ident)

    def institutions(self, q=''):
        if not isinstance(q, str) or len(q) > 300:
            raise ValueError('机构查询无效')
        with self.connection() as con:
            items = [dict(row) for row in con.execute('''SELECT id,name,level,legal_id,origin,document_id FROM institutions
                WHERE ?='' OR instr(name,?)>0 OR id IN (SELECT institution_id FROM aliases WHERE instr(alias,?)>0) ORDER BY name,id''', (q, q, q))]
            return {'items': items, 'total': len(items)}

    def compare(self, rows, filename, unit='auto'):
        uploaded_at = now() if self.nas else None
        filename = clean_filename(filename)
        if not isinstance(rows, list) or not 0 < len(rows) <= 20000 or unit not in ('auto', 'ratio', 'percent') or any(not isinstance(row, dict) for row in rows):
            raise ValueError('核对输入必须为非空有界交易行，且单位有效')
        rows = json.loads(bounded_dump(rows, MAX_INPUT_BYTES))
        with self.connection(write=True) as con:
            batch = self.comparison_snapshot(con, rows, filename, unit, uploaded_at=uploaded_at)
            frozen = bounded_dump(batch, MAX_BATCH_BYTES)
            con.execute('INSERT INTO batches VALUES (?,?,?,?)', (batch['id'], batch['created_at'], filename, frozen))
            if self.nas and self.queue_posting is not None:
                self.queue_posting(con, batch['id'])
            return batch

    def projection(self):
        if self.nas and self.projection_factory is not None:
            return self.projection_factory()
        return nullcontext(None)

    @staticmethod
    def _project_segments(documents, matcher, projection):
        if projection is not None:
            documents = projection.map_documents(documents)
        segments = rate_timeline.effective_segments(documents, matcher)
        return projection.apply_segments(segments) if projection is not None else segments

    def effective_segments(self, *, con=None):
        """Return NAS list rows with zero-based locators into the referenced letter version."""
        if not self.nas:
            raise ValueError('账户有效段接口仅适用于 NAS')
        if con is None:
            with self.connection() as reader:
                return self.effective_segments(con=reader)
        with self.projection() as projection:
            return self._project_segments(self._documents(con, include_pending_work=True), self._matcher(con), projection)

    def comparison_snapshot(self, con, rows, filename, unit='percent', *, uploaded_at=None, source_kind='legacy',
                            projection=MISSING):
        """Build evidence under the caller's read snapshot; do not write old batches."""
        stamp = now()
        documents = self._documents(con)
        matcher = self._matcher(con)
        unresolved = unresolved_letter_scopes(documents, matcher)
        context = {}
        if self.nas:
            uploaded_at = stamp if uploaded_at is None else uploaded_at
            day = rate_timeline.upload_day(uploaded_at)
            context = dict(policy=rate_timeline.POLICY, comparison_revision=rate_timeline.COMPARISON_REVISION,
                           business_day=day, window_start=day,
                           uploaded_at=uploaded_at, source_kind=source_kind)
            with self.projection() if projection is MISSING else nullcontext(projection) as active:
                context['projection_revision'] = active.revision if active is not None else None
                segments = self._project_segments(documents, matcher, active)
            results = rate_timeline.compare_window(rows, segments, unit, day, unresolved)
        else:
            entries = resolve_letters(documents, matcher)
            results = compare_rows(rows, entries, unit, unresolved)
        used = {match['document_id'] for row in results for match in row['matches']}
        if self.nas:
            for row in results:
                for match in row['matches']:
                    used.update(ref['document_id'] for segment in match.get('segments', []) for ref in segment['sources'])
                    used.update(item['document_id'] for item in match.get('review_items', []))
        counts = {'total': len(results), **{status: sum(row['status'] == status for row in results) for status in ('passed', 'different', 'needs_review')}}
        batch = {'id': uuid.uuid4().hex, 'filename': filename, 'created_at': stamp, 'unit': unit, **context,
                 'input_rows': rows, 'rows': results, 'counts': counts,
                 'letters': []}
        # Originals are frozen once per used letter, never recursively with review history.
        budget = 0
        for ident in sorted(used):
            evidence_size = con.execute('''SELECT length(CAST(coalesce(ocr,'') AS BLOB))+
                length(CAST(coalesce(original,'') AS BLOB))+length(CAST(coalesce(values_json,'') AS BLOB))+
                length(CAST(sources AS BLOB)) FROM letters WHERE id=?''', (ident,)).fetchone()[0]
            budget += evidence_size
            if budget > MAX_BATCH_BYTES:
                raise ValueError('引用函件证据超过32MiB，请拆分交易表；未保存批次')
            batch['letters'].append(self._get(con, ident, include_history=False))
        return batch

    def batches(self):
        with self.connection() as con:
            items = []
            for row in con.execute('SELECT value FROM batches ORDER BY created_at DESC,id'):
                batch = json.loads(row[0])
                items.append({key: batch[key] for key in ('id', 'filename', 'created_at', 'counts')})
            return {'items': items, 'total': len(items)}

    def batch(self, ident):
        with self.connection() as con:
            row = con.execute('SELECT value FROM batches WHERE id=?', (ident,)).fetchone()
            if row is None:
                raise KeyError(ident)
            return json.loads(row[0])

    def export_rows(self):
        with self.connection() as con:
            documents = self._documents(con)
            matcher = self._matcher(con)
            if unresolved_letter_scopes(documents, matcher):
                raise ValueError('OCR_SCOPE_UNRESOLVED：尚有未归属账户的条款，不能导出空白结果')
            if self.nas:
                with self.projection() as projection:
                    rows = self._project_segments(documents, matcher, projection)
                for row in rows:
                    if not row['issues'] and row['kind'] == 'segment':
                        row['status'] = 'ready'
                return rows
            entries = resolve_letters(documents, matcher)
            rows = []
            for entry in entries:
                issues = list(entry['issues'])
                if entry.get('conditions') or entry.get('principal') or any(
                    s.get('fallback_basis') == 'unverified' for s in entry['segments']
                ):
                    issues.append('CONDITIONAL_RATE_REVIEW_REQUIRED')
                for segment in entry['segments'] or [None]:
                    rows.append({'holder': entry['raw'].get('holder', ''), 'product_code': entry['raw'].get('product_code', ''),
                                 'account': entry['account'], 'opening_bank': entry['raw'].get('opening_bank', ''),
                                 'rate': segment['rate']['value'] if segment else None,
                                 'effective_date': segment['effective_date'] if segment else None,
                                 'institution': entry['institution'], 'document_id': entry['document_id'], 'version': entry['version'],
                                 'status': 'needs_review' if issues else 'ready', 'issues': issues,
                                 'original': entry['raw'], 'review_issues': entry['issues']})
            return rows
