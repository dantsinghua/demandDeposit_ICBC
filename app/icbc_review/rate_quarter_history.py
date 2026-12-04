"""Attested four-column historical imports; records qualify scope and never post a rate."""
import base64
from collections import defaultdict
import hashlib
import json
import uuid
from .rate_domain import RateConflictError
from .rate_files import clean_filename, read_transaction_table
from .rate_operations import business_day, date_value, fetch, require_version, save, summary

KIND = 'history-imports'
HEADERS = ['关联方类型', '账号', '利率', '生效时间']


def period(year, quarter):
    if type(year) is not int or not 1901 <= year <= 9999 or type(quarter) is not int or not 1 <= quarter <= 4:
        raise ValueError('年或季度无效')
    month = quarter * 3
    return (f'{year-1 if quarter==1 else year:04}{12 if quarter==1 else month-3:02}21',
            f'{year:04}{month:02}20')


def imported_dates(op, con, src, year, quarter):
    first, last = period(year, quarter)
    days = {r[0] for r in con.execute('SELECT day FROM balances WHERE day BETWEEN ? AND ?', (first,last))}
    # Only actual source receipts can anchor the chosen cutoff.
    for row in src.execute('SELECT DISTINCT created_at FROM letters'):
        days.add(business_day(row[0]))
    with op.transactions.connection() as trans:
        for row in trans.execute('SELECT DISTINCT created_at FROM documents WHERE deleted=0'):
            days.add(business_day(row[0]))
    today = business_day(op.clock())
    return sorted(d for d in days if first <= d <= min(last,today))


def account_snapshot(a):
    keys = ('id','account','product_code','bank_id','branch','institution','opening_bank','currency','holder',
            'institution_display','institution_full','department_issue')
    return {k:a.get(k,'') for k in keys}


def indexed_accounts(accounts):
    by_num = defaultdict(list)
    for account in accounts:
        by_num[account['account']].append(account)
    return by_num


def item_key(row):
    return row['scope']['id'], row['effective_date']


def parse_rows(raw, filename, first, cutoff, accounts):
    table = read_transaction_table(raw, filename)
    columns = table['columns']
    if [c['original_name'].strip() for c in columns] != HEADERS:
        raise ValueError('历史文件须为四列：关联方类型、账号、利率、生效时间，各工作表表头须一致')
    items, seen = [], {}
    for r in table['rows']:
        values = r['_normalized']
        party = r['original_cells'][columns[0]['id']].strip()
        issues = list(r['read_errors'])
        matches = accounts.get(values['account'],[])
        if not first <= values['effective_date'] <= cutoff:
            issues.append('生效日期不在所选起止日期内')
        if len(matches) != 1 or not matches[0].get('product_code') or not matches[0].get('branch'):
            issues.append('账号未能唯一定位至产品及具体存款支行')
        item = dict(source_row=r['source_row'],sheet=r['sheet'],party_type=party,
                    original=[r['original_cells'][c['id']] for c in columns],account=values['account'],
                    rate=values['rate'],effective_date=values['effective_date'],issues=issues,
                    scope=account_snapshot(matches[0]) if len(matches)==1 else {}, status='invalid' if issues else 'ready')
        if not issues:
            key = item_key(item)
            previous = seen.setdefault(key,item)
            if previous is not item:
                if previous['rate']==item['rate']:
                    item['status']='duplicate'
                else:
                    item['issues'].append('本文件同账号同生效日存在冲突')
                    item['status']='invalid'
        items.append(item)
    return items


def confirmed_imports(con, year, quarter):
    # Only finalized files for this specific quarter supply scope.
    query = """SELECT value FROM objects WHERE kind=? AND json_extract(value,'$.status')='committed'
               AND json_extract(value,'$.year')=? AND json_extract(value,'$.quarter')=? ORDER BY rowid"""
    return [json.loads(row[0]) for row in con.execute(query,(KIND,year,quarter))]


def preview(op, payload, raw):
    filename = clean_filename(payload.get('filename'))
    year, quarter = payload.get('year'), payload.get('quarter')
    first,end = period(year,quarter)
    cutoff = date_value(payload.get('cutoff_date'))
    digest = hashlib.sha256(raw).hexdigest()
    with op.connection(True) as con, op.store.connection() as src:
        if cutoff not in imported_dates(op,con,src,year,quarter):
            raise ValueError('截止日须为本季窗口内已经导入资料的日期')
        by_number = indexed_accounts(op._accounts(con,src))
        items = parse_rows(raw,filename,first,cutoff,by_number)
        seen = {item_key(row):row['rate'] for prev in confirmed_imports(con,year,quarter)
                for row in prev['items'] if row['status'] in ('ready','duplicate')}
        for row in items:
            if row['status']=='ready' and item_key(row) in seen:
                row['status']='duplicate' if seen[item_key(row)]==row['rate'] else 'conflict'
                if row['status']=='conflict':
                    row['issues'].append('与已确认历史文件的同账号同生效日冲突')
        record = dict(id=uuid.uuid4().hex,filename=filename,sha256=digest,year=year,quarter=quarter,cutoff_date=cutoff,
                      start_date=first,settlement_date=end,status='preview',version=1,created_at=op.clock(),
                      total=len(items),invalid=sum(r['status']=='invalid' for r in items),
                      conflicts=sum(r['status']=='conflict' for r in items),
                      duplicates=sum(r['status']=='duplicate' for r in items),items=items)
        if not con.execute('SELECT 1 FROM objects WHERE kind=? AND id=?',('history-original',digest)).fetchone():
            save(con,'history-original',dict(id=digest,file_base64=base64.b64encode(raw).decode('ascii')))
        save(con,KIND,record)
        return summary(record)


def commit(op, ident, payload, actor):
    if payload.get('confirmed') is not True:
        raise ValueError('请确认文件内记录已经正确维护，仅用于本季度范围')
    require_version(payload.get('expected_version'),1)
    with op.connection(True) as con, op.store.connection() as src:
        record = fetch(con,KIND,ident)
        if record['status']=='committed':
            return summary(record)
        if record['invalid']:
            raise ValueError('存在无效行，请修正文件后重新预览')
        if record['conflicts']:
            raise RateConflictError('与已确认文件冲突，请人工核实依据')
        if record['cutoff_date'] not in imported_dates(op,con,src,record['year'],record['quarter']):
            raise RateConflictError('截止日依据已变化，请重新预览')
        accounts=indexed_accounts(op._accounts(con,src))
        seen={item_key(row):row['rate'] for prev in confirmed_imports(con,record['year'],record['quarter'])
              for row in prev['items']}
        duplicates=0
        for row in record['items']:
            candidates=accounts.get(row['account'],[])
            if len(candidates)!=1 or account_snapshot(candidates[0])!=row['scope']:
                raise RateConflictError('账户归属已变化，请重新预览')
            key=item_key(row)
            signature=row['rate']
            if key in seen:
                if seen[key]!=signature:
                    raise RateConflictError('与已确认文件冲突，请人工核实依据')
                duplicates+=1
                row['status']='duplicate'
            seen[key]=signature
        record.update(status='committed',version=2,committed_at=op.clock(),confirmed_by=actor,duplicates=duplicates)
        save(con,KIND,record)
        return summary(record)
