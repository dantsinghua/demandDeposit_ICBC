"""Bank and account master changes, expressed as overlays on actual letter evidence."""
from collections import defaultdict

from .rate_domain import RateConflictError, bank_key, normalize_account, sent_time
from .rate_bank_display import presentation, validate_parts

ACCOUNT_FIELDS = ('bank_id', 'account', 'product_code', 'holder', 'opening_bank', 'currency')


def signature(bank_id, row):
    return bank_id, row['account'], row['product_code'], bank_key(row['opening_bank'])


def account_info(row):
    return {key: row[key] for key in ('id', *ACCOUNT_FIELDS, 'institution', 'status',
                                      'revision', 'has_letter_evidence')}


def bank_info(row):
    return {key: row[key] for key in ('id', 'institution', 'status', 'revision', 'account_ids', 'short_parts')}


class MasterData:
    def __init__(self, banks, accounts, legacy_jobs=()):
        self.banks = {r['id']: r for r in banks}
        self.accounts = {r['id']: r for r in accounts}
        self.bank_names = {key: b['id'] for b in banks for key in b['names']}
        # Old clients posted all form fields. Recover genuine edits from retained before/after jobs.
        self.field_cutoffs = {a['id']: dict(a.get('field_cutoffs', {})) for a in accounts}
        legacy = {a['id'] for a in accounts if 'field_cutoffs' not in a}
        for job in sorted(legacy_jobs, key=lambda j: (j.get('applied_at', ''), j['id'])):
            if job.get('status') != 'applied' or job.get('resource') != 'account' or job['target_id'] not in legacy:
                continue
            before, after = job.get('before') or {}, job.get('after') or {}
            for field in job['request'].get('fields', {}):
                if after.get(field) != before.get(field):
                    self.field_cutoffs[job['target_id']][field] = sent_time(job['applied_at']) or ''

        self.manual_by_identity = {}
        self.by_original = {}
        self.by_number_and_branch = defaultdict(set)
        for a in accounts:
            if a.get('anchor'):
                self.by_original[tuple(a['anchor'])] = a['id']
                if a.get('source_locator'):
                    self.by_number_and_branch[tuple(a['source_locator'])].add(a['id'])
            elif a['origin'] == 'manual':
                self.manual_by_identity[signature(a['fields']['bank_id'], a['fields'])] = a['id']

    @staticmethod
    def source_locator(row):
        return bank_key(row['institution']), row['account'], bank_key(row['opening_bank'])

    def source_id(self, source_id, row, locator_counts):
        bank_id = self.bank_names.get(bank_key(row['institution']), row.get('institution_id') or bank_key(row['institution']))
        key = signature(bank_id, row)
        if source_id in self.accounts or key in self.by_original:
            return self.by_original.get(key, source_id)
        locator = self.source_locator(row)
        known = self.by_number_and_branch.get(locator, ())
        if len(known) == 1 and locator_counts[locator] == 1:
            # Approval can assign an institution ID; a product publication can fill its code.
            # Preserve the original account only with a unique, fully scoped source.
            return next(iter(known))
        return self.manual_by_identity.get(key, source_id)

    def project(self, rows, include_retired):
        """Only source-derived rows enter this method. Manual records never synthesize periods."""
        output = []
        owners = defaultdict(set)
        for row in rows:
            raw_bank = row.get('institution_id') or bank_key(row['institution'])
            source_bank = self.bank_names.get(bank_key(row['institution']), raw_bank)
            ident = row.get('work_account_id')
            account = self.accounts.get(ident)
            fields = {}
            if account:
                cutoffs = self.field_cutoffs[ident]
                for field, cutoff in cutoffs.items():
                    source_value = source_bank if field == 'bank_id' else row.get(field)
                    if field in account['fields'] and (not source_value or row['uploaded_at'] <= cutoff):
                        fields[field] = account['fields'][field]
            bank_id = fields.get('bank_id', source_bank)
            bank = self.banks.get(bank_id)
            retired = (account and account['status'] == 'retired') or (bank and bank['status'] == 'retired')
            if retired and not include_retired:
                continue
            new = dict(row, master_bank_id=bank_id, master_status='retired' if retired else 'active',
                       master_anchor=signature(source_bank, row) if ident else None,
                       master_source_locator=self.source_locator(row) if ident else None)
            if bank or account:
                institution = bank['institution'] if bank else (account['institution'] if bank_id != source_bank else row['institution'])
                new.update({k:v for k,v in fields.items() if k != 'bank_id'})
                new.update(institution=institution, opening_bank_key=bank_key(new['opening_bank']))
                if bank_id != raw_bank or bank_key(institution) != bank_key(row['institution']):
                    new['institution_id'] = bank_id
                    match = dict(row['institution_match'], name=institution, key=bank_key(institution), id=bank_id)
                    if bank_id != source_bank:
                        match['legal_id'] = bank.get('legal_id') if bank else account.get('legal_id')
                        new['legal_id'] = match['legal_id']
                    new['institution_match'] = match
                jobs = [item['job_id'] for item in (bank, account) if item]
                new['sources'] = [dict(source, master_job_ids=jobs) for source in row['sources']]
            raw_full = row['institution_match'].get('raw') or row['institution']
            display = presentation(raw_full, bank.get('short_parts') if bank else None)
            new.update(display)
            new['institution_match'] = dict(new['institution_match'], **display)
            output.append(new)
            if ident and not retired:
                owners[new['account']].add(ident)
        # A later letter can introduce a number already reserved by a different manual account.
        for a in self.accounts.values():
            if a['origin'] == 'manual' and a['status'] == 'active':
                bank = self.banks.get(a['fields']['bank_id'])
                if not bank or bank['status'] == 'active':
                    owners[a['fields']['account']].add(a['id'])
        for r in output:
            if len(owners.get(r['account'], ())) > 1:
                r['issues'] = sorted({*r['issues'], 'ACCOUNT_IDENTITY_CONFLICT'})
                r['status'] = 'needs_review'
        return output


def text(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 500:
        raise ValueError(f'{field} 须为非空文本，最长500字')
    return value.strip()


def validate_request(resource, payload):
    action = payload.get('action')
    if action not in ('create', 'update', 'retire'):
        raise ValueError('action须为create、update或retire')
    reason = text(payload.get('reason'), 'reason')
    keys = {'action', 'reason'}
    if action != 'create':
        keys.update(('id', 'expected_revision'))
        text(payload.get('id'), 'id')
        text(payload.get('expected_revision'), 'expected_revision')
    if action != 'retire':
        keys.add('fields')
    if resource == 'bank' and action == 'retire':
        keys.add('account_ids')
        ids = payload.get('account_ids')
        if not isinstance(ids, list) or not all(isinstance(i,str) and i for i in ids) or len(ids) != len(set(ids)):
            raise ValueError('银行停用须显式列出全部在用账户ID，空银行传空数组')
    if set(payload) - keys:
        raise ValueError('请求含不支持的字段')
    fields = payload.get('fields', {})
    allowed = {'institution', 'short_parts'} if resource == 'bank' else set(ACCOUNT_FIELDS)
    if not isinstance(fields, dict) or set(fields) - allowed or (action != 'retire' and not fields):
        raise ValueError('主档修改字段无效')
    if action == 'create' and not (allowed - {'currency', 'short_parts'}).issubset(fields):
        raise ValueError('建档缺少必填字段')
    fields = {k: (validate_parts(v) if k == 'short_parts' else '' if k == 'currency' and v == '' else text(v,k)) for k,v in fields.items()}
    if 'account' in fields:
        number = normalize_account(fields['account'])['value']
        if not number:
            raise ValueError('账号无效')
        fields['account'] = number
    return dict(payload, reason=reason, **({'fields': fields} if action != 'retire' else {}))


def get_current(rows, key, request):
    if key not in rows:
        raise KeyError(key)
    current = rows[key]
    if current['status'] != 'active':
        raise RateConflictError('主档已停用')
    if 'expected_revision' in request and request['expected_revision'] != current['revision']:
        raise RateConflictError('主档已变化，请刷新')
    return current


def plan_change(resource, req, target_id, banks, accounts, master, matcher):
    action = req['action']
    fields = req.get('fields', {})
    before = None
    if resource == 'bank':
        if action != 'create':
            before = bank_info(get_current(banks, target_id, req))
        name = fields.get('institution') or before['institution']
        match = matcher.match(name)
        if action == 'create':
            target_id = match.get('id') or bank_key(name)
            if target_id in banks:
                raise RateConflictError('银行已存在')
        names = {bank_key(name), bank_key(match['name'])}
        occupied = {b['id'] for b in banks.values() if bank_key(b['institution']) in names}
        occupied.update(master.bank_names[k] for k in names if k in master.bank_names)
        if match.get('id') in banks:
            occupied.add(match['id'])
        if (action == 'update' and match.get('id') and match['id'] != target_id and
                not names.intersection(master.banks.get(target_id, {}).get('names', ())) and
                bank_key(before['institution']) not in names):
            raise RateConflictError('新名称已对应其他机构身份')
        if occupied - {target_id}:
            raise RateConflictError('银行名称已被其他主档使用')
        ids = sorted(before['account_ids']) if before else []
        if action == 'retire' and set(ids) != set(req['account_ids']):
            raise RateConflictError('停用范围与银行的在用账户不一致')
        status = 'retired' if action == 'retire' else 'active'
        after = dict(id=target_id, institution=name, status=status, account_ids=ids,
                     short_parts=fields.get('short_parts', before.get('short_parts') if before else None))
        if 'short_parts' in fields and fields['short_parts']:
            label = presentation(name, fields['short_parts'])['institution_display']
            if any(b['id'] != target_id and b['status'] == 'active' and b.get('institution_display') == label
                   for b in banks.values()):
                raise RateConflictError('该三级简称已用于其他在用银行，请核对具体支行')
        items = []
        for ident in ids:
            a = account_info(accounts[ident])
            items.append(dict(id=ident, account=a['account'], before=a,
                              after=dict(a, institution=name, status=status)))
    else:
        if action != 'create':
            current = get_current(accounts, target_id, req)
            before = account_info(current)
        after = dict(before or {'currency':'', 'id':target_id, 'has_letter_evidence':False}, **fields)
        bank = get_current(banks, after['bank_id'], {})
        if action != 'retire' and any(a['account'] == after['account'] and a['id'] != target_id
                                      for a in accounts.values()):
            raise RateConflictError('银行账号已存在')
        after.update(status='retired' if action == 'retire' else 'active', institution=bank['institution'])
        # The destination bank must still be the same when the preview is applied.
        after['bank_revision'] = bank['revision']
        items = [dict(id=target_id, account=after['account'], before=before, after=after)]
    return dict(resource=resource, action=action, target_id=target_id, reason=req['reason'],
                before=before, after=after, items=items, account_count=len(items))
