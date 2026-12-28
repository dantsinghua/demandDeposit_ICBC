"""Import business-kept ledger rows and project them onto the success-ledger export."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

from .rate_domain import display_product_name
from .rate_files import clean_filename
from .rate_operations import business_day
from .rate_workbench_import import WorkbenchError, parse_file

SOURCE_MANUAL = '手工记录'
SOURCE_SYSTEM = '系统生成'


def initialize(con):
    con.execute("""CREATE TABLE IF NOT EXISTS wb_manual_ledger(
        workspace_id TEXT NOT NULL, row_id TEXT NOT NULL, batch_id TEXT NOT NULL,
        filename TEXT NOT NULL, actor TEXT NOT NULL, imported_at TEXT NOT NULL,
        business_date TEXT NOT NULL, related_party_type TEXT NOT NULL,
        account TEXT NOT NULL, rate TEXT NOT NULL, effective_date TEXT NOT NULL,
        sha256 TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(workspace_id, row_id))""")
    have = {row[1] for row in con.execute('PRAGMA table_info(wb_manual_ledger)')}
    if 'sha256' not in have:
        con.execute("ALTER TABLE wb_manual_ledger ADD COLUMN sha256 TEXT NOT NULL DEFAULT ''")
    con.execute('DROP INDEX IF EXISTS wb_manual_ledger_identity')
    con.execute("""CREATE INDEX IF NOT EXISTS wb_manual_ledger_same_file
        ON wb_manual_ledger(workspace_id, business_date, filename, sha256)""")


def _manual_error(exc):
    message = str(exc).replace('交易表', '手工记录')
    details = []
    for item in exc.details or []:
        details.append(dict(item, reason=str(item.get('reason') or '').replace('交易表', '手工记录')))
    raise WorkbenchError(exc.status, exc.code, message, details) from exc


def _filled(mapped):
    code = (mapped.get('productCode') or '').strip()
    name = (mapped.get('productName') or '').strip()
    branch = (mapped.get('branch') or '').strip()
    department = (mapped.get('department') or '').strip()
    return dict(department=department, holder=display_product_name(name, code), product_code=code,
                opening_bank=branch, institution=branch, institution_display=branch)


def _maintenance_day(import_day):
    """手工导入的利率维护日是导入当天的前一天。"""
    return (datetime.strptime(import_day, '%Y%m%d') - timedelta(days=1)).strftime('%Y%m%d')


_MAP_FIELDS = (
    ('department', '部门'),
    ('productName', '户名'),
    ('productCode', '产品代码'),
    ('branch', '开户行'),
)


def _account_maps(con, workspace):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_account_maps'").fetchone():
        return {}
    maps = {}
    for row in con.execute("""SELECT bank_account, product_code, product_name, branch, department
            FROM wb_account_maps WHERE workspace_id=?""", (workspace,)):
        number = (row['bank_account'] or '').strip()
        if number:
            maps[number] = dict(productCode=(row['product_code'] or '').strip(),
                                productName=(row['product_name'] or '').strip(),
                                branch=(row['branch'] or '').strip(),
                                department=(row['department'] or '').strip())
    return maps


def _map_link(account, maps):
    mapped = maps.get(account) or {}
    missing = [label for key, label in _MAP_FIELDS if not (mapped.get(key) or '').strip()]
    if not mapped:
        return mapped, '缺失产品户'
    if missing:
        return mapped, '缺失账户部门要素：' + '、'.join(missing)
    return mapped, '预检查通过'


def _preview_checks(parsed, maps):
    checks = []
    failed = 0
    for row in parsed:
        account = (row[1] or '').strip()
        mapped, note = _map_link(account, maps)
        ok = note == '预检查通过'
        if not ok:
            failed += 1
        rate = (row[7] or '').strip()
        checks.append(dict(sourceRow=row[0], relatedPartyType=(row[2] or '').strip(),
                           account=account, transactionRate=(rate + '%' if rate else ''),
                           effectiveDate=(row[5] or '').replace('-', ''),
                           department=mapped.get('department') or '',
                           productName=mapped.get('productName') or '',
                           productCode=mapped.get('productCode') or '',
                           bank=mapped.get('branch') or '',
                           result='MATCH' if ok else 'UNLINKED',
                           resultLabel='可导入' if ok else '不可导入',
                           note=note))
    return checks, failed


def _parse_manual(filename, raw):
    filename = clean_filename(filename)
    try:
        parsed = parse_file(raw, filename)
    except WorkbenchError as exc:
        _manual_error(exc)
    return filename, parsed


def preview_manual(store, filename, raw):
    filename, parsed = _parse_manual(filename, raw)
    with store.connection() as con:
        checks, failed = _preview_checks(parsed, _account_maps(con, store.workspace))
    return dict(filename=filename, importedRows=len(parsed), failedRows=failed,
                canImport=failed < len(parsed), checks=checks)


def import_manual(store, filename, raw, key, actor, *, now=None):
    filename, parsed = _parse_manual(filename, raw)
    stamp = now if isinstance(now, str) else (now or datetime.now(timezone.utc)).isoformat()
    day = _maintenance_day(business_day(stamp))
    digest = sha256(raw).hexdigest()
    request = {'filename': filename, 'sha256': digest}
    with store.connection(write=True) as con:
        initialize(con)

        def write():
            checks, failed = _preview_checks(parsed, _account_maps(con, store.workspace))
            allowed = {item['sourceRow'] for item in checks if item['result'] == 'MATCH'}
            batch = uuid4().hex
            # 同一天再次导入同一份文件时保留上一次记录。成功台账按账号取最新维护日，同日取最后一次导入。
            imported = 0
            for row in parsed:
                if row[0] not in allowed:
                    continue
                account = (row[1] or '').strip()
                rate = row[7]
                effective = (row[5] or '').replace('-', '')
                con.execute("""INSERT INTO wb_manual_ledger(workspace_id,row_id,batch_id,filename,actor,imported_at,
                    business_date,related_party_type,account,rate,effective_date,sha256)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (store.workspace, uuid4().hex, batch, filename, actor, stamp, day,
                             row[2], account, rate, effective, digest))
                imported += 1
            return dict(importedRows=imported, unmatchedRows=failed, businessDay=day, filename=filename)

        return store.idempotent(con, 'manual-ledger-import', key, request, write)


def accounts_on(con, workspace, day):
    """Accounts that already have a manual ledger row on or before this import day."""
    found = set()
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_manual_ledger'").fetchone():
        return found
    compact = (day or '').replace('-', '')
    for account, business_date in con.execute(
            'SELECT account, business_date FROM wb_manual_ledger WHERE workspace_id=?', (workspace,)):
        number = (account or '').strip()
        stamp = (business_date or '').replace('-', '')
        if number and (not compact or not stamp or stamp <= compact):
            found.add(number)
    return found


def projected_rows(store, maps):
    with store.connection() as con:
        initialize_needed = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_manual_ledger'").fetchone()
        if not initialize_needed:
            return []
        rows = [dict(row) for row in con.execute("""SELECT * FROM wb_manual_ledger WHERE workspace_id=?
            ORDER BY business_date DESC, account, effective_date, rate""", (store.workspace,))]
        values = []
        for row in rows:
            account = (row.get('account') or '').strip()
            filled = _filled(maps.get(account) or {})
            values.append(dict(business_date=row.get('business_date') or '',
                               account=account, rate=row.get('rate') or '',
                               effective_date=row.get('effective_date') or '',
                               data_source=SOURCE_MANUAL, batch_id=row.get('batch_id') or '',
                               imported_at=row.get('imported_at') or '', **filled))
        return values
