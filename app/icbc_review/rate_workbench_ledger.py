"""Durable workbench posting evidence and idempotent delivery to the existing success ledger."""
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import sqlite3

from .rate_domain import bank_key, display_product_name
from .rate_operations import fingerprint, save
from .rate_operations_api import select
from .rate_operations_files import FIELDS, FORMAL_HEADERS
from .rate_workbench_import import WorkbenchError, tabular_xlsx
from . import rate_manual_ledger as manual_ledger


def initialize(con):
    con.execute("""CREATE TABLE IF NOT EXISTS wb_posting_events(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL, batch_id TEXT NOT NULL,
        transaction_id TEXT NOT NULL, stamp TEXT NOT NULL, evidence TEXT NOT NULL,
        delivered INTEGER NOT NULL DEFAULT 0 CHECK(delivered IN (0,1)),
        UNIQUE(workspace_id,batch_id,transaction_id))""")
    con.execute('CREATE INDEX IF NOT EXISTS wb_pending_postings ON wb_posting_events(workspace_id,delivered,seq)')
    con.execute("""CREATE TABLE IF NOT EXISTS wb_posting_revocations(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL, batch_id TEXT NOT NULL,
        transaction_id TEXT NOT NULL, stamp TEXT NOT NULL,
        delivered INTEGER NOT NULL DEFAULT 0 CHECK(delivered IN (0,1)),
        UNIQUE(workspace_id,batch_id,transaction_id))""")


def freeze(con, workspace, slot, tx, actor, reason):
    a, s, letter = slot['account'], slot['segment'], slot['letter']
    manual=slot.get('manual')
    if not all((a['product_name'], a['product_code'], a['bank_account'], letter['bank'])) or (not manual and not a['opening_bank']):
        return
    if con.execute('SELECT 1 FROM wb_projection_holds WHERE workspace_id=? AND account_id=? LIMIT 1',
                   (workspace,a['account_id'])).fetchone():
        return
    baseline = con.execute("SELECT value FROM meta WHERE key='input_sha256'").fetchone()
    input_hash = con.execute('SELECT sha256 FROM wb_import_files WHERE workspace_id=? AND batch_id=?',
                             (workspace,tx['legacy_document_id'])).fetchone()
    fingerprints = json.loads(baseline[0]) if baseline else {}
    if tx['origin']=='legacy' and not fingerprints.get('transactions'):
        return
    source = dict(source_kind='workbench', workspace_id=workspace, batch_id=tx['legacy_document_id'],
        row_key=tx['transaction_id'], source_row=tx['ordinal'], filename=tx['filename'],
        uploaded_at=tx['created_at'], source_id=letter['source_id'], document_id=letter['letter_id'],
        version=letter['version'], received_at=letter['received_at'], account_id=a['account_id'],
        segment_id=s['segment_id'], letter_start=s['effective_date'], letter_end_exclusive=slot['end'],
        transaction_effective_date=tx['effective_date'], source_rate_raw=tx['source_rate_raw'],
        review_status=letter['review_status'], source_eligible=bool(letter['posting_eligible']),
        attested_content_sha256=letter['attested_content_sha256'],attested_version=letter['attested_version'],
        attested_basis=letter['attested_basis'],condition_kind=s.get('condition_kind') or 'base_period',
        verified_fallback=bool(s.get('verified_fallback')),
        original_sha256=input_hash[0] if input_hash else None, original_batch_kind=tx['origin'],
        transaction_baseline_sha256=fingerprints.get('transactions') if tx['origin']=='legacy' else None,
        operations_baseline_sha256=fingerprints.get('operations'),
        rule='workbench-maintenance-day-v1', actor=actor, action=reason)
    if slot.get('native_subset'):
        source.update(source_eligible=True,attested_basis='NATIVE_ACCOUNT_MATCH',
                      attested_version=letter['version'],attested_content_sha256=slot['native_subset'])
    if manual:
        # A single working row can combine an account edit on one receipt and
        # later shared terms on another. Freeze the exact values used to match.
        account=dict(accountId=a['account_id'],productName=a['product_name'],productCode=a['product_code'],
                     bankAccount=a['bank_account'],paymentAccount=a['payment_account'],openingBank=a['opening_bank'] or '')
        terms=sorted((t['segment_id'],t['effective_date'],t['annual_rate_pct'],t.get('end_date_exclusive'))
                     for t in letter['manual_terms'])
        primary=manual.get('primary_audit',manual)
        source.update(source_eligible=True,attested_basis='MANUAL_SAVE',attested_version=primary['version'],
                      manual_audit_id=primary['audit'],manual_saved_at=primary['stamp'],
                      attested_content_sha256=fingerprint([letter['bank'],account,terms]))
        if manual.get('contributing_audits'):
            source.update(manual_source_id=primary['source'],manual_document_id=primary['document'],
                          manual_audit_ids=manual['contributing_audits'],manual_field_audits=manual['field_audits'])
    # The legacy projection uses YYYYMMDD including for its deduplication key.
    day = tx['business_day'].replace('-','')
    value = dict(business_date=day, department='', holder=a['product_name'], product_code=a['product_code'],
        account=a['bank_account'], opening_bank=a['opening_bank'], institution=letter['bank'],
        rate=tx['annual_rate_pct'], effective_date=tx['effective_date'].replace('-',''),
        coverage_start=max(day,s['effective_date'].replace('-','')),
        end_date_exclusive=slot['end'].replace('-','') if slot['end'] else None,
        letter_segments=[dict(document_id=letter['letter_id'],source_id=letter['source_id'],
            version=letter['version'],account_id=a['account_id'],segment_id=s['segment_id'])],source=source)
    line = tx['transaction_id']
    prior = con.execute('SELECT evidence FROM wb_posting_events WHERE workspace_id=? AND batch_id=? AND transaction_id=?',
                        (workspace,tx['legacy_document_id'],line)).fetchone()
    if prior:
        # A replacement letter can independently establish the same success. Keep the original
        # receipt and row ID, and let the success ledger deduplicate the business result.
        def binding(v):
            proof = v['source']
            return [proof['document_id'],proof['account_id'],proof['segment_id'],proof['letter_start'],
                    v['end_date_exclusive'], v['opening_bank'], v['institution'], v['product_code'], v['holder']]
        current = binding(value)
        if current == binding(json.loads(prior[0])):
            return
        line = line+':'+fingerprint(current)
    con.execute("""INSERT INTO wb_posting_events(workspace_id,batch_id,transaction_id,stamp,evidence)
        VALUES(?,?,?,?,?) ON CONFLICT(workspace_id,batch_id,transaction_id) DO NOTHING""",
        (workspace,tx['legacy_document_id'],line,datetime.now(timezone.utc).isoformat(),
         json.dumps(value,ensure_ascii=False,separators=(',',':'))))


def _send(operations, events):
    with operations.store.connection() as src, operations.connection(True) as con:
        matcher = operations.store._matcher(src)
        for event in events:
            value = json.loads(event['evidence'])
            source = value['source']
            batch, line = event['batch_id'],event['transaction_id']
            # All frozen workbench IDs are globally generated. A repeated event sees
            # the transaction committed on a previous delivery before touching the ledger.
            if con.execute("SELECT 1 FROM postings WHERE source='workbench' AND batch=? AND row_key=?",(batch,line)).fetchone():
                continue
            match = matcher.match(value['institution'])
            value['bank_id'] = match.get('id') or bank_key(value['institution'])
            slot = fingerprint([value[k] for k in ('business_date','bank_id','product_code','account','effective_date')])
            value['id'] = fingerprint([slot,value['rate']])
            source['created_at'] = event['stamp']
            source['bank_id'] = value['bank_id']
            con.execute('INSERT INTO postings VALUES (?,?,?,?,?,?,?)',('workbench',batch,line,slot,value['rate'],
                event['stamp'],json.dumps(value,ensure_ascii=False,separators=(',',':'))))
            # Keep one receipt per immutable source row: a second row can qualify
            # later when its own letter is reviewed.
            receipt_id = 'workbench:'+batch+':'+line
            save(con,'receipt',dict(id=receipt_id,batch_id=batch,row_key=line,workspace_id=event['workspace_id'],
                status='registered',business_date=value['business_date'],ledger_id=value['id'],
                source_kind='workbench',registered=1))


def _through(store, operations, ceiling):
    while True:
        with store.connection() as con:
            events = list(con.execute("""SELECT * FROM wb_posting_events WHERE workspace_id=? AND delivered=0
                AND seq<=? ORDER BY seq LIMIT 128""",(store.workspace,ceiling)))
        if not events:
            return
        _send(operations,events)
        with store.connection(write=True) as con:
            con.executemany('UPDATE wb_posting_events SET delivered=1 WHERE workspace_id=? AND seq=?',
                            ((store.workspace,event['seq']) for event in events))


_ROW_ID = frozenset('0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-')


def revoke(con, workspace, rows):
    """Withdraw success-ledger rows in the caller's transaction; delivery removes the delivered copies."""
    stamp = datetime.now(timezone.utc).isoformat()
    for batch, tid in rows:
        if not isinstance(batch, str) or not isinstance(tid, str) or not batch or not tid or len(batch) > 80 or len(tid) > 80:
            continue
        if not set(batch + tid) <= _ROW_ID:
            continue
        con.execute("""DELETE FROM wb_posting_events WHERE workspace_id=? AND batch_id=?
                       AND (transaction_id=? OR transaction_id LIKE ?)""", (workspace, batch, tid, tid + ':%'))
        con.execute("""INSERT INTO wb_posting_revocations(workspace_id,batch_id,transaction_id,stamp) VALUES (?,?,?,?)
                       ON CONFLICT(workspace_id,batch_id,transaction_id) DO UPDATE SET delivered=0,stamp=excluded.stamp""",
                    (workspace, batch, tid, stamp))


def _withdraw(store, operations):
    while True:
        with store.connection() as con:
            pending = list(con.execute("""SELECT seq,batch_id,transaction_id FROM wb_posting_revocations
                WHERE workspace_id=? AND delivered=0 ORDER BY seq LIMIT 256""", (store.workspace,)))
        if not pending:
            return
        with operations.connection(True) as ops:
            for row in pending:
                batch, tid = row['batch_id'], row['transaction_id']
                ops.execute("""DELETE FROM postings WHERE source='workbench' AND batch=?
                               AND (row_key=? OR row_key LIKE ?)""", (batch, tid, tid + ':%'))
                receipt = 'workbench:' + batch + ':' + tid
                ops.execute("DELETE FROM objects WHERE kind='receipt' AND (id=? OR id LIKE ?)", (receipt, receipt + ':%'))
        with store.connection(write=True) as con:
            con.executemany('UPDATE wb_posting_revocations SET delivered=1 WHERE workspace_id=? AND seq=?',
                            ((store.workspace, row['seq']) for row in pending))


def deliver(store,operations):
    with store.connection() as con:
        ceiling = con.execute('SELECT coalesce(max(seq),0) FROM wb_posting_events WHERE workspace_id=? AND delivered=0',
                              (store.workspace,)).fetchone()[0]
    try:
        _withdraw(store,operations)
        if ceiling:
            _through(store,operations,ceiling)
    except (sqlite3.Error,ValueError,RuntimeError) as exc:
        raise WorkbenchError(503,'POSTING_PENDING','成功台账正在同步，请稍后重试') from exc


def _ledger_rate(value):
    try:
        rate = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return rate if rate.is_finite() else None


def _ledger_still_consistent(row, consistent):
    sources = row.get('sources') or []
    if not any(isinstance(item, dict) and item.get('source_kind') == 'workbench' for item in sources):
        return True
    account = (row.get('account') or '').strip()
    day = (row.get('effective_date') or '').replace('-', '')
    rate = _ledger_rate(row.get('rate'))
    return bool(account and day and rate is not None and (account, day, rate) in consistent)


def _row_import(row):
    sources = [item for item in (row.get('sources') or []) if isinstance(item, dict)]
    if not sources:
        return '', ''
    source = max(sources, key=lambda item: item.get('created_at') or '')
    return source.get('batch_id') or source.get('filename') or '', source.get('created_at') or ''


def _segment_import(row):
    batch, stamp = _row_import(row)
    sources = [item for item in (row.get('sources') or []) if isinstance(item, dict)]
    source = max(sources, key=lambda item: item.get('created_at') or '') if sources else {}
    start = (source.get('letter_start') or '').replace('-', '')
    effective = (row.get('effective_date') or '').replace('-', '')
    return batch, stamp, start, effective


def _latest_maintenance_rows(rows):
    """同一账号的台账只留最新利率维护日。同一利率段只留一笔：同一批取最晚生效时间，不同批取最后一次导入。"""
    latest_day = {}
    loose = []
    for row in rows:
        account = (row.get('account') or '').strip()
        if not account:
            loose.append(row)
            continue
        day = (row.get('business_date') or '').replace('-', '')
        if account not in latest_day or day > latest_day[account]:
            latest_day[account] = day
    groups = defaultdict(list)
    for row in rows:
        account = (row.get('account') or '').strip()
        if not account:
            continue
        day = (row.get('business_date') or '').replace('-', '')
        if day != latest_day.get(account):
            continue
        batch, stamp, start, effective = _segment_import(row)
        key = (account, start) if start else (account, 'effective:' + effective)
        groups[key].append((stamp, effective, batch, row))
    kept = list(loose)
    for group in groups.values():
        lead = max(group, key=lambda item: (item[0], item[1]))
        same_batch = [item for item in group if item[2] == lead[2]]
        kept.append(max(same_batch, key=lambda item: item[1])[3])
    return kept


def _row_import_mark(row):
    if row.get('data_source') == manual_ledger.SOURCE_MANUAL:
        return row.get('imported_at') or '', row.get('batch_id') or ''
    batch, stamp = _row_import(row)
    return stamp, batch


def _latest_maintenance_day_rows(rows):
    """同一账号只留最新利率维护日。维护日相同，只留最后一次导入。"""
    latest_day = {}
    for row in rows:
        account = (row.get('account') or '').strip()
        day = (row.get('business_date') or '').replace('-', '')
        if account and (account not in latest_day or day > latest_day[account]):
            latest_day[account] = day
    latest_import = {}
    for row in rows:
        account = (row.get('account') or '').strip()
        day = (row.get('business_date') or '').replace('-', '')
        if not account or day != latest_day.get(account):
            continue
        mark = _row_import_mark(row)
        if account not in latest_import or mark > latest_import[account]:
            latest_import[account] = mark
    kept = []
    for row in rows:
        account = (row.get('account') or '').strip()
        day = (row.get('business_date') or '').replace('-', '')
        if not account:
            kept.append(row)
            continue
        if day == latest_day.get(account) and _row_import_mark(row) == latest_import.get(account):
            kept.append(row)
    return kept


def latest_success_rows(store, operations, *, history=False, consistent=None):
    """成功台账每个账号的最新数据。系统台账和手工台账合在一起，和导出是同一批。"""
    deliver(store, operations)
    rows = operations.ledger(history=history)
    if consistent is not None:
        rows = [row for row in rows if _ledger_still_consistent(row, consistent)]
    rows = _latest_maintenance_rows(rows)
    # The original rows stay frozen. Emit the agreed nine columns from a
    # separate read projection, overlaying the current account-department map.
    maps = {item['bankAccount']: item for item in store.account_maps()['items']}
    values = []
    for row in rows:
        mapped = maps.get((row.get('account') or '').strip()) or {}
        code = (mapped.get('productCode') or '').strip() or row.get('product_code')
        name = (mapped.get('productName') or '').strip() or row.get('holder')
        branch = (mapped.get('branch') or '').strip()
        department = (mapped.get('department') or '').strip()
        values.append(dict(row,
                           department=department,
                           product_code=code,
                           holder=display_product_name(name, code),
                           opening_bank=branch or row.get('opening_bank'),
                           institution=branch or row.get('institution'),
                           institution_display=branch or row.get('institution_display') or row.get('institution'),
                           data_source=manual_ledger.SOURCE_SYSTEM))
    values.extend(manual_ledger.projected_rows(store, maps))
    return _latest_maintenance_day_rows(values)


def success_ledger(store,operations,query,*,export=False,consistent=None):
    history = query.get('history','')
    values = latest_success_rows(store, operations, history=history=='1' or history==['1'], consistent=consistent)
    filtered = select(values,query,export=export)
    if not export:
        return filtered
    headers = ('利率维护日', '部门', *FORMAL_HEADERS, '数据来源')
    fields = ('business_date', *FIELDS, 'data_source')
    return tabular_xlsx(headers,(tuple(row.get(k) for k in fields) for row in filtered))
