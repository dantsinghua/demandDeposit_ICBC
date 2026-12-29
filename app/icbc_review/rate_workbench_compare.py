"""The workbench compares current working transactions against dated, per-source agreements."""
from collections import defaultdict, deque
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re
from uuid import uuid4

from .rate_files import clean_filename
from .rate_domain import bank_key, display_product_name, text_key
from .rate_operations import business_day
from .rate_workbench_import import WorkbenchError, parse_file, template_xlsx
from .rate_workbench_store import FORMATS, WorkbenchStore, manual_accounts, manual_evidence
from .rate_workbench_sources import agreement_disposition, recover_source_codes, seal_date_from_draft
from . import rate_workbench_ledger as postings
from . import rate_manual_ledger as manual_ledger
from . import rate_workbench_copies as copies
from . import rate_workbench_draft_rows as draft_rows


def initialize(con):
    con.execute("CREATE INDEX IF NOT EXISTS wb_sources_same_bytes ON sources(workspace_id,sha256 COLLATE NOCASE)")
    con.execute("""CREATE INDEX IF NOT EXISTS wb_admin_letter_history ON wb_audits(workspace_id,
        coalesce(json_extract(after_json,'$.letterId'),json_extract(before_json,'$.letterId')),id) WHERE actor='admin'""")
    con.execute("""CREATE TABLE IF NOT EXISTS wb_transaction_batches(
        workspace_id TEXT NOT NULL, batch_id TEXT NOT NULL, business_day TEXT NOT NULL,
        created_at TEXT NOT NULL, filename TEXT NOT NULL, origin TEXT NOT NULL,
        PRIMARY KEY(workspace_id,batch_id))""")
    con.execute("""CREATE TABLE IF NOT EXISTS wb_import_rows(
        workspace_id TEXT NOT NULL, batch_id TEXT NOT NULL, transaction_id TEXT NOT NULL,
        source_line INTEGER NOT NULL, raw_row TEXT NOT NULL, PRIMARY KEY(workspace_id,transaction_id))""")
    con.execute("""CREATE TABLE IF NOT EXISTS wb_import_files(
        workspace_id TEXT NOT NULL, batch_id TEXT NOT NULL, sha256 TEXT NOT NULL, content BLOB NOT NULL,
        PRIMARY KEY(workspace_id,batch_id))""")
    con.execute("""CREATE TABLE IF NOT EXISTS wb_trade_days(
        workspace_id TEXT NOT NULL, business_day TEXT NOT NULL, saved_at TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(workspace_id,business_day))""")
    con.execute("""CREATE TABLE IF NOT EXISTS wb_import_log(
        workspace_id TEXT NOT NULL, import_id TEXT NOT NULL, at TEXT NOT NULL, actor TEXT NOT NULL,
        filename TEXT NOT NULL, business_day TEXT NOT NULL, read_rows INTEGER NOT NULL,
        applied_rows INTEGER NOT NULL, failed_rows INTEGER NOT NULL,
        match_rows INTEGER NOT NULL DEFAULT 0, missing_letter_rows INTEGER NOT NULL DEFAULT 0,
        mismatch_rows INTEGER NOT NULL DEFAULT 0, gap_rows INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(workspace_id,import_id))""")
    have = {row[1] for row in con.execute('PRAGMA table_info(wb_import_log)')}
    for name in ('match_rows', 'missing_letter_rows', 'mismatch_rows', 'gap_rows'):
        if name not in have:
            con.execute('ALTER TABLE wb_import_log ADD COLUMN %s INTEGER NOT NULL DEFAULT 0' % name)
    postings.initialize(con)
    manual_ledger.initialize(con)


def _notice_key(bank, number, code):
    return bank_key(bank), str(number or '').strip(), text_key(code)


def _read(con, workspace, *, all_revisions=False, file_view=False, account_files=None):
    letters = [dict(r) for r in con.execute("""SELECT l.*,s.filename,s.sha256,s.relative_path,s.rowid AS source_order,e.received_at,coalesce(p.policy,'MANUAL') AS review_policy,
        coalesce(d.pending,0) AS analysis_pending,
        (coalesce(v.eligible,0)=1 AND ((p.policy='NATIVE_TEXT' AND v.basis='NATIVE_TEXT_MATCH')
           OR (coalesce(e.posting_eligible,0)=1 AND l.review_status='VERIFIED'))) AS posting_eligible,
        v.content_sha256 AS attested_content_sha256,v.basis AS attested_basis,v.version AS attested_version
        FROM letters l JOIN sources s ON s.source_id=l.source_id AND s.workspace_id=l.workspace_id
        LEFT JOIN wb_source_evidence e ON e.workspace_id=l.workspace_id AND e.source_id=l.source_id
        LEFT JOIN wb_letter_attestations v ON v.workspace_id=l.workspace_id AND v.letter_id=l.letter_id
        LEFT JOIN wb_review_policy p ON p.workspace_id=l.workspace_id AND p.source_id=l.source_id
        LEFT JOIN wb_drafts d ON d.workspace_id=l.workspace_id AND d.source_id=l.source_id
        WHERE l.workspace_id=? ORDER BY e.received_at DESC,l.rowid DESC""", (workspace,))]
    for letter in letters:
        # 抽出正文的函，确认后才算无需复核。没点确认前保持待确认，不进总览。
        if letter["review_policy"]=="NATIVE_TEXT" and letter["review_status"]=="VERIFIED":
            letter["review_status"]="NOT_REQUIRED"
    accounts = defaultdict(list)
    for r in con.execute("""SELECT a.*,e.opening_bank FROM accounts a LEFT JOIN wb_account_evidence e
            ON e.workspace_id=a.workspace_id AND e.account_id=a.account_id
            WHERE a.workspace_id=? ORDER BY a.letter_id,a.ordinal""", (workspace,)):
        accounts[r['letter_id']].append(dict(r))
    segments = defaultdict(list)
    for r in con.execute("""SELECT s.*,v.condition_kind,v.verified_fallback FROM segments s
            LEFT JOIN wb_segment_rules v ON v.workspace_id=s.workspace_id AND v.segment_id=s.segment_id
            WHERE s.workspace_id=? ORDER BY s.letter_id,s.ordinal""",(workspace,)):
        segments[r['letter_id']].append(dict(r))
    transactions = defaultdict(list)
    for r in con.execute("""SELECT t.*,b.business_day,b.created_at,b.filename,b.origin
            FROM transactions t LEFT JOIN wb_transaction_batches b ON t.workspace_id=b.workspace_id
            AND b.batch_id=t.legacy_document_id WHERE t.workspace_id=?
            ORDER BY t.bank_account,b.created_at,t.legacy_document_id,t.ordinal""",(workspace,)):
        transactions[r['bank_account']].append(dict(r))
    tasks = [dict(r) for r in con.execute("""SELECT s.source_id,s.filename,s.sha256,s.relative_path,e.received_at,d.active,
            json_extract(d.draft,'$.bank') AS signer,
            CASE WHEN ? AND d.active=0 AND d.pending=0 THEN json_extract(d.draft,'$.groups') END AS preview_groups,
            CASE WHEN ? AND d.active=0 AND d.pending=0 THEN json_extract(d.draft,'$.openingBanks') END AS openings,
            CASE WHEN d.active=0 AND d.pending=0 THEN json_extract(d.draft,'$.segmentRules') END AS draft_rules,
            coalesce(p.policy,'MANUAL') AS review_policy,coalesce(d.pending,0) AS analysis_pending,
            EXISTS (SELECT 1 FROM wb_review_tasks t WHERE t.source_id=s.source_id AND t.status='OPEN') AS needs_assignment
            FROM sources s LEFT JOIN wb_drafts d ON s.source_id=d.source_id AND s.workspace_id=d.workspace_id
            LEFT JOIN wb_source_evidence e ON e.source_id=s.source_id AND e.workspace_id=s.workspace_id
            LEFT JOIN wb_review_policy p ON p.source_id=s.source_id AND p.workspace_id=s.workspace_id
            WHERE s.workspace_id=? AND (d.active=0 OR EXISTS (
                SELECT 1 FROM wb_review_tasks t WHERE t.source_id=s.source_id AND t.status='OPEN'))
            AND NOT EXISTS (SELECT 1 FROM wb_discarded_sources x WHERE x.source_id=s.source_id)
            ORDER BY e.received_at DESC,s.rowid DESC""",(file_view,file_view,workspace))]
    if file_view:
        for task in tasks:
            if not task['active'] and not task['analysis_pending'] and task['preview_groups']:
                work,version=draft_rows.project(con,workspace,task['source_id'],json.loads(task['preview_groups']))
                task['preview_groups']=json.dumps(work,ensure_ascii=False)
                task['draft_version']=version
    if not all_revisions:
        _project_letter_terms(con,workspace,letters,accounts,segments)
        if account_files is not None:
            # Distinct originals can be consolidated into one current agreement.
            # Count their working account identities before hiding older versions.
            for letter in letters:
                if letter.get('removed_copy'):
                    continue
                original = _file_key(letter).split('.', 1)[0]
                for account in accounts[letter['letter_id']]:
                    key = _notice_key(letter['bank'],account['bank_account'],account['product_code'])
                    if all(key):
                        account_files[key].add(original)
        registered = {l['source_id'] for l in letters}
        _attach_seal_dates(con, workspace, letters)
        letters = _current_revisions(letters,accounts,segments,con=con,workspace=workspace)
        retired = registered - {l['source_id'] for l in letters}
        tasks = [t for t in tasks if t['source_id'] not in retired]
    else:
        _attach_seal_dates(con, workspace, letters)
    return letters, accounts, segments, transactions, tasks


def _attach_seal_dates(con, workspace, letters):
    """落款时间记在原件上。还没识别到时，用预览正文再取一次。"""
    stored = {}
    for sid, value in con.execute("SELECT source_id, json_extract(draft,'$.signedDate') FROM wb_drafts WHERE workspace_id=?", (workspace,)):
        stored[sid] = value
    missing = sorted({letter['source_id'] for letter in letters if stored.get(letter['source_id']) is None})
    derived = {}
    if missing:
        marks = ','.join('?' * len(missing))
        for sid, raw in con.execute('SELECT source_id, draft FROM wb_drafts WHERE workspace_id=? AND source_id IN (%s)' % marks, (workspace, *missing)):
            try:
                draft = json.loads(raw or '{}')
            except (TypeError, ValueError, json.JSONDecodeError):
                draft = {}
            derived[sid] = seal_date_from_draft(draft)
    for letter in letters:
        value = stored.get(letter['source_id'])
        if value is None:
            value = derived.get(letter['source_id']) or ''
        letter['seal_date'] = value or ''


def _reviewed_groups(con, workspace, letters, as_of):
    pending = {l['letter_id']:l.get('review_policy') for l in letters if not l.get('posting_eligible')}
    if not pending:
        return {}
    invalidated=dict(con.execute("""SELECT entity_id,max(id) FROM wb_audits WHERE workspace_id=?
                     AND action='REVIEW_EVIDENCE_RECLASSIFIED' GROUP BY entity_id""",(workspace,)))
    rows = con.execute("""SELECT id,entity_id,at,after_json,before_json FROM wb_audits
        WHERE workspace_id=? AND action IN ('create','save','addAccount','editAccount','deleteAccount','delete')
        ORDER BY id DESC""",(workspace,))
    groups = {}
    for audit_id,lid,stamp,after,before in rows:
        if lid not in pending or (as_of and _iso_day(business_day(stamp))>as_of):
            continue
        for raw in (after,before):
            doc = json.loads(raw) if raw else {}
            if not isinstance(doc,dict) or doc.get('comparisonBasis')=='MANUAL_SAVE' or doc.get('letterId')!=lid or doc.get('postingStatus') not in ('ELIGIBLE','PARTIAL'):
                continue
            if (doc.get('reviewStatus')=='VERIFIED' or
                    (audit_id>invalidated.get(lid,0) and pending[lid]=='NATIVE_TEXT' and doc.get('reviewPolicy')=='NATIVE_TEXT' and doc.get('reviewStatus')=='NOT_REQUIRED')):
                groups[lid] = doc
                del pending[lid]
                break
        if not pending:
            break
    return groups


def _restored_segments(con, workspace):
    """The recovery audit binds archived original recognition to each account's source locators."""
    links = con.execute("""SELECT a.legacy_id,a.target_id,t.target_id FROM wb_audits log
        JOIN sources src ON src.workspace_id=log.workspace_id AND src.source_id=log.entity_id
        JOIN wb_drafts d ON d.workspace_id=src.workspace_id AND d.source_id=src.source_id
        JOIN migration_map a ON a.workspace_id=src.workspace_id AND a.legacy_id=src.source_id AND a.kind='account'
        JOIN migration_map t ON t.workspace_id=a.workspace_id AND t.legacy_id=a.legacy_id AND t.legacy_version=a.legacy_version
             AND t.kind='segment' AND t.locator LIKE a.locator||'/segments/%'
        WHERE log.workspace_id=? AND log.action='REGISTER_RECOVERED_LEGACY_RECOGNITION_V1' AND log.actor='migration'
        AND json_extract(log.after_json,'$.sourceHash')=src.sha256 AND json_extract(log.after_json,'$.counts.originalScopeTasks')=0
        AND json_extract(d.draft,'$.postingEligible')=1 AND NOT EXISTS (SELECT 1 FROM wb_review_tasks r
             WHERE r.workspace_id=src.workspace_id AND r.source_id=src.source_id AND r.status='OPEN')""",(workspace,))
    recovered = defaultdict(set)
    for source,account,segment in links:
        recovered[source,segment].add(account)
    return recovered


def _open_task_sources(con,workspace,as_of):
    if not as_of:
        return {r[0] for r in con.execute("SELECT DISTINCT source_id FROM wb_review_tasks WHERE workspace_id=? AND status='OPEN'",(workspace,))}
    # Undo task events after the last instant of the selected business day.
    # Old databases already audited resolutions; a legacy task without an open
    # event is conservatively present from receipt of its source.
    pending={(sid,cid) for sid,cid in con.execute(
        "SELECT source_id,clause_id FROM wb_review_tasks WHERE workspace_id=? AND status='OPEN'",(workspace,))}
    events=con.execute("""SELECT t.source_id,t.clause_id,a.action,a.at FROM wb_audits a
        JOIN wb_review_tasks t ON t.workspace_id=a.workspace_id AND t.clause_id=a.entity_id
        WHERE a.workspace_id=? AND a.action IN ('openClause','resolve')
        AND julianday(a.at)>=julianday(?,'+1 day') AND
        ((a.action='openClause' AND json_extract(a.after_json,'$.sourceId')=t.source_id) OR
         (a.action='resolve' AND json_extract(a.after_json,'$.letterId')=json_extract(t.decision,'$.letterId')))
        ORDER BY a.id DESC""",(workspace,as_of+'T00:00:00+08:00'))
    for sid,cid,action,at in events:
        if _iso_day(business_day(at))<=as_of:continue  # SQLite rounds fractional seconds.
        if action=='resolve':pending.add((sid,cid))
        else:pending.discard((sid,cid))
    return {sid for sid,_ in pending}


def _project_letter_terms(con, workspace, letters, accounts, segments, as_of=None):
    """Use saved operator values within their account scope; recover source evidence elsewhere."""
    receipts=manual_evidence(con,workspace,as_of=as_of)
    bindings,states=copies.load(con,workspace,as_of=as_of)
    open_tasks=_open_task_sources(con,workspace,as_of)
    if receipts or states:
        for letter in letters:
            lid=letter['letter_id']
            if lid not in receipts and lid not in bindings:continue
            raw_accounts=accounts[lid]; raw_terms=segments[lid]
            aa=[dict(accountId=a['account_id'],productName=a['product_name'],productCode=a['product_code'],
                     bankAccount=a['bank_account'],paymentAccount=a['payment_account'],openingBank=a.get('opening_bank') or '') for a in raw_accounts]
            tt=[dict(_segment(s),endDateExclusive=s['end_date_exclusive']) for s in raw_terms]
            maintained=manual_accounts(receipts.get(lid,{}),letter['source_id'],letter['bank'],aa,tt)
            if lid in bindings and bindings[lid][0] in states:
                family,akeys,_=bindings[lid]
                state=states[family]
                letter['reupload_group']=family
                bank,merged,tt,other,removed=copies.resolve(bindings,states,lid,letter['bank'],aa,tt)
                letter['bank']=bank
                letter['removed_copy']=removed
                live={a['accountId']:a for a in merged}
                raw_accounts[:]=[a for a in raw_accounts if a['account_id'] in live]
                for a in raw_accounts:
                    effective=live[a['account_id']]
                    a.update(product_name=effective['productName'],product_code=effective['productCode'],
                             bank_account=effective['bankAccount'],payment_account=effective.get('paymentAccount'),
                             opening_bank=effective.get('openingBank') or '')
                letter['original_accounts']={a['accountId']:akeys.get(a['accountId'],a['accountId']) for a in merged}
                letter['placement_carrier']=bool(state['placements'].intersection(letter['original_accounts'].values()))
                if state['terms']:
                    letter['term_carrier']=state['terms'][0]==lid
                    raw_terms[:]=[dict(segment_id=s['segmentId'],effective_date=s['effectiveDate'],annual_rate_pct=s['annualRatePct'],
                                       end_date_exclusive=s.get('endDateExclusive')) for s in tt]
                maintained={aid:p for aid,p in {**maintained,**other}.items() if aid in live}
            if not maintained:continue
            letter['manual_accounts']=maintained
            letter['manual_open_tasks']=letter['source_id'] in open_tasks
            letter['manual_terms']=[dict(s,condition_kind=None,verified_fallback=0,human_reviewed=True) for s in raw_terms]
            for a in raw_accounts:
                proof=maintained.get(a['account_id'])
                if proof and not letter.get('original_accounts') and 'openingBank' in proof['account']:
                    a['opening_bank']=proof['account']['openingBank'] or ''
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_account_maps'").fetchone():
        maps = {row['bank_account']: (row['branch'] or '').strip()
                for row in con.execute("SELECT bank_account, branch FROM wb_account_maps WHERE workspace_id=?", (workspace,))}
        for letter in letters:
            for account in accounts[letter['letter_id']]:
                branch = maps.get((account.get('bank_account') or '').strip()) or ''
                if branch:
                    account['opening_bank'] = branch
    _set_original_receipt_dates(letters)
    _retired_milestones(con,workspace,letters,accounts,segments,bindings,as_of)
    pending_sources = {letter['source_id'] for letter in letters if not letter.get('posting_eligible')}
    if not pending_sources:
        return
    native = {(sid,key) for sid,key in con.execute(
        'SELECT source_id,semantic_hash FROM wb_native_origins WHERE workspace_id=? AND ambiguous=0',(workspace,))}
    origins = defaultdict(list)
    for sid,raw,partial in con.execute("""SELECT g.source_id,g.facts,p.content_sha256 FROM wb_group_origins g
            LEFT JOIN wb_native_partial_groups p USING(workspace_id,source_id,content_sha256)
            WHERE g.workspace_id=?""",(workspace,)):
        if sid not in pending_sources:
            continue
        group = json.loads(raw)
        certified = (sid,WorkbenchStore._semantic(group)) in native
        origins[sid].append((group,certified,partial))
    rules = {(sid,seg):(kind,ok) for sid,seg,kind,ok in con.execute(
        'SELECT source_id,segment_id,condition_kind,verified_fallback FROM wb_trusted_rules WHERE workspace_id=?',(workspace,))}
    openings = {(sid,aid,name,code,number):branch for sid,aid,name,code,number,branch in con.execute(
        'SELECT source_id,account_id,product_name,product_code,bank_account,opening_bank FROM wb_account_origins WHERE workspace_id=?',
        (workspace,))}
    reviewed = _reviewed_groups(con,workspace,letters,as_of)
    restored = _restored_segments(con,workspace)
    for letter in letters:
        if letter.get('posting_eligible') or (letter.get('manual_accounts') and
                len(letter['manual_accounts'])==len(accounts[letter['letter_id']])):
            continue  # This exact working group was compared with native text or explicitly verified.
        lid, sid = letter['letter_id'],letter['source_id']
        identities = {a['account_id']:(a['product_code'],a['bank_account']) for a in accounts[lid]}
        account_values = defaultdict(set)
        by_segment = defaultdict(list)
        current_accounts={a['account_id']:a for a in accounts[lid]}
        groups = [(reviewed[lid],True,None)] if lid in reviewed else origins[sid]
        for group,certified,partial in groups:
            if group['bank'] != letter['bank']:
                continue
            if partial and (sid in open_tasks or letter.get('review_policy')!='NATIVE_TEXT' or letter.get('analysis_pending')):
                partial=None
            certified = (certified or bool(partial)) and (letter.get('review_policy')=='NATIVE_TEXT' or letter.get('review_status')=='VERIFIED'
                                       or lid in reviewed)
            members = set()
            identified = set()
            for a in group['accounts']:
                aid = a['accountId']
                name,code,number,payment = WorkbenchStore._account_identity(a)
                if identities.get(aid)!=(code,number):
                    continue
                if partial:
                    current=current_accounts[aid]
                    if (current['product_name']!=name or (current.get('payment_account') or '')!=(payment or '') or
                            not openings.get((sid,aid,name,code,number))):
                        continue
                    for term in group['segments']:
                        letter.setdefault('native_account_terms',{})[aid,term['segmentId']]=partial
                members.add(aid)
                if code and number and openings.get((sid,aid,name,code,number)):
                    identified.add(aid)
                native_recovery = (letter.get('review_policy')=='NATIVE_TEXT' and aid in identified
                                   and any(aid in restored.get((sid,t['segmentId']),()) for t in group['segments']))
                if certified or native_recovery:
                    branch = a.get('openingBank') or openings.get((sid,aid,name,code,number))
                    account_values[aid].add((name,payment,branch))
            if members:
                for term in group['segments']:
                    key = term['segmentId']
                    restored_members = restored.get((sid,key),set()) & identified
                    numeric = members if certified else restored_members
                    usable = numeric if certified or letter.get('review_policy')=='NATIVE_TEXT' else set()
                    by_segment[key].append((term,members,numeric,usable))
        for a in accounts[lid]:
            values = account_values[a['account_id']]
            if len(values)==1 and a['account_id'] not in letter.get('manual_accounts',{}):
                a['product_name'],a['payment_account'],a['opening_bank'] = next(iter(values))
        working = {s['segment_id']:s for s in segments[lid]}
        # Removing an original native segment in a plain save cannot extend the preceding rate.
        missing = [key for key,entries in by_segment.items() if key not in working and any(r[2] for r in entries)]
        result = []
        for key in [*working,*missing]:
            rows = by_segment[key]
            certified = [row for row in rows if row[2]]
            rows = certified or rows
            terms = {(s['effectiveDate'],s['annualRatePct'],s.get('endDateExclusive')) for s,_,_,_ in rows}
            saved = working.get(key)
            if len(terms)!=1:
                if saved:
                    result.append(dict(saved,working_segment=saved,basis_accounts=set(),origin_accounts=set()))
                continue
            start,rate,end = next(iter(terms))
            kind,ok = rules.get((sid,key),(None,0))
            agreeing=[r for r in by_segment[key] if (r[0]['effectiveDate'],r[0]['annualRatePct'],
                       r[0].get('endDateExclusive'))==(start,rate,end)]
            projected = dict(saved or {},segment_id=key,effective_date=start,annual_rate_pct=rate,end_date_exclusive=end,
                             working_segment=saved,origin_accounts=set().union(*(r[1] for r in agreeing)),
                             numeric_accounts=set().union(*(r[2] for r in rows)),
                             basis_accounts=set().union(*(r[3] for r in rows)),human_reviewed=lid in reviewed)
            if not saved or (saved.get('condition_kind')=='nonrenewal' and kind=='nonrenewal'):
                projected.update(condition_kind=kind,verified_fallback=ok)
            result.append(projected)
        segments[lid] = result


def _iso_day(value):
    if not value:
        return None
    try:
        return date.fromisoformat(value if '-' in value else value[:4]+'-'+value[4:6]+'-'+value[6:]).isoformat()
    except ValueError:
        return None


def _milestones(terms):
    ordered=sorted(terms,key=lambda t:t['effectiveDate'])
    for i,term in enumerate(ordered):
        following=ordered[i+1]['effectiveDate'] if i+1<len(ordered) else None
        ends=[d for d in (term.get('endDateExclusive'),following) if d]
        yield term,min(ends) if ends else None


def _open_schedule_start(terms):
    """Start of the continuous, open-ended tail; independent finite agreements have none."""
    start=end=None
    for term,until in _milestones(terms):
        if term['effectiveDate']!=end:
            start=term['effectiveDate']
        end=until
    return start if end is None else None


def _retired_milestones(con,ws,letters,accounts,segments,bindings,as_of):
    """Recover per-account replacements from actual pre-edit groups, also for pre-upgrade saves."""
    if not any(l.get('manual_accounts') for l in letters):
        return
    sources=defaultdict(set)
    for l in letters:
        for a in accounts[l['letter_id']]:
            sources[a['bank_account']].add(l['source_id'])
    numbers={n for n,v in sources.items() if n and len(v)>1}
    by_id={l['letter_id']:l for l in letters if any(a['bank_account'] in numbers for a in accounts[l['letter_id']])}
    if not any(l.get('manual_accounts') for l in by_id.values()):
        return
    ids=json.dumps(list(by_id))
    where=" AND julianday(at)<julianday(?,'+1 day')" if as_of else ''
    args=[ws,ids,*([as_of+'T00:00:00+08:00'] if as_of else [])]
    # Seek by the existing entity and admin-letter indices before decoding any audit blobs.
    selection="SELECT id,actor,action,entity_id,at,before_json,after_json FROM wb_audits WHERE workspace_id=? AND "
    targets=" IN (SELECT value FROM json_each(?))"
    if not con.execute("SELECT 1 FROM wb_audits WHERE workspace_id=? AND actor='admin' AND action='save' AND entity_id"+
                       targets+where+' LIMIT 1',args).fetchone():
        return
    sql=selection+"action IN ('create','save','delete') AND entity_id"+targets+where+" UNION ALL "+selection+(
        "actor='admin' AND action IN ('addAccount','editAccount','deleteAccount') AND "
        "coalesce(json_extract(after_json,'$.letterId'),json_extract(before_json,'$.letterId'))")+targets+where+" ORDER BY id"
    events=[]
    for _,actor,action,target,stamp,b,a in con.execute(sql,args+args):
        after=json.loads(a) if a else {}
        before=json.loads(b) if b else {}
        doc=after or before
        lid=doc.get('letterId')
        if lid in by_id and doc.get('sourceId')==by_id[lid]['source_id'] and (not as_of or _iso_day(business_day(stamp))<=as_of):
            events.append((lid,actor,action,target,before,after))
    def account_key(lid,aid):
        family,original,_=bindings.get(lid,(lid,{},{}))
        return family,original.get(aid,aid)
    def identity(doc,a):
        return bank_key(doc['bank']),text_key(a.get('productCode')),a.get('bankAccount'),bank_key(a.get('openingBank'))
    # Migrated groups can precede every create audit. Earliest before-image (or unedited
    # migrated working group) is the starting state; native groups enter at their create.
    states={}
    for (lid,) in con.execute("SELECT target_id FROM migration_map WHERE workspace_id=? AND kind='letter' AND target_id"+targets,(ws,ids)):
        states[lid]=dict(sourceId=by_id[lid]['source_id'],bank=by_id[lid]['bank'],
                         accounts=[dict(accountId=a['account_id'],productCode=a['product_code'],bankAccount=a['bank_account'],
                                       openingBank=a.get('opening_bank')) for a in accounts[lid]],
                         segments=[dict(segmentId=s['segment_id'],effectiveDate=s['effective_date'],
                                       endDateExclusive=s['end_date_exclusive']) for s in segments[lid]])
    for lid,_,_,_,before,_ in reversed(events):
        if lid in states and 'accounts' in before and 'segments' in before:
            states[lid]=before
    retired=defaultdict(set)
    for lid,actor,action,target,before,after in events:
        if action=='delete':
            states.pop(lid,None)
            continue
        if actor=='admin' and action=='save' and target==lid and before.get('sourceId')==after.get('sourceId'):
            threshold=_open_schedule_start(before.get('segments',[]))
            # Only a shortened/shifted open tail can uncover an older milestone.
            current=_open_schedule_start(after['segments'])
            if threshold and (not current or current>threshold):
                owners={identity(before,x):account_key(lid,x['accountId']) for x in before['accounts']
                        if x.get('bankAccount') in numbers}
                priority=_stamp(by_id[lid].get('agreement_received_at'))
                for other,old in states.items():
                    old_stamp=_stamp(by_id[other].get('agreement_received_at'))
                    if not (priority and old_stamp and priority>old_stamp) or old['sourceId']==after['sourceId']:
                        continue
                    old_tail=_open_schedule_start(old['segments'])
                    if not old_tail:continue
                    for a in old['accounts']:
                        ident=identity(old,a)
                        winner=owners.get(ident)
                        loser=account_key(other,a['accountId'])
                        if not winner or loser==winner or not all(ident):continue
                        term_ids=bindings.get(other,(None,None,{}))[2]
                        for t in old['segments']:
                            if t['effectiveDate']>=max(old_tail,threshold):
                                retired[loser,term_ids.get(t['segmentId'],t['segmentId']),ident].add(winner)
        if 'accounts' in after and 'segments' in after:
            states[lid]=after
    if retired:
        for lid,l in by_id.items():
            l['merge_accounts']={a['account_id']:account_key(lid,a['account_id']) for a in accounts[lid]}
            l['merge_terms']=bindings.get(lid,(None,None,{}))[2]
            l['retired_terms']=retired


def _stamp(value):
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace('Z','+00:00'))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except ValueError:
        return None


def _revision_scope(letters, accounts, segments):
    """Identify the original agreement start for every documented account."""
    anchors = set()
    for letter in letters:
        lid = letter['letter_id']
        if not segments[lid] or not accounts[lid]:
            return None
        bank = bank_key(letter['bank'])
        for account in accounts[lid]:
            terms=letter['manual_terms'] if account['account_id'] in letter.get('manual_accounts',{}) else segments[lid]
            owned = [s for s in terms
                     if 'origin_accounts' not in s or account['account_id'] in s['origin_accounts']]
            if not owned:
                continue  # An editor-only account has no place in the original agreement scope.
            start = min((s['effective_date'] for s in owned
                         if s.get('condition_kind') != 'nonrenewal'), default=None)
            product = text_key(account['product_code'])
            number = account['bank_account']
            if not (bank and product and number and start):
                return None
            anchors.add((bank, product, number, bank_key(account.get('opening_bank')), start))
    return frozenset(anchors)


def _distinct_verified_terms(terms):
    """One matchable interval for identical verified rows in the same letter."""
    if len(terms)<2:
        return terms
    result=[]
    first_by_value={}
    for term in terms:
        if not _known_rule(term):
            result.append(term)
            continue
        key=(term['effective_date'],Decimal(term['annual_rate_pct']),term['end_date_exclusive'],
             term.get('condition_kind'),bool(term.get('verified_fallback')))
        if key not in first_by_value:
            first_by_value[key]=len(result)
            result.append(term)
            continue
        index=first_by_value[key]
        first=result[index]
        # Old receipts may reference either physical row. The editor and audit
        # still use the original IDs, and this alias is local to the read view.
        result[index]=dict(first,equivalent_ids=(*first.get('equivalent_ids',()),term['segment_id']))
    return result


def _revision_layout(group,accounts,segments):
    """Dates and documented contractual ends per actual account, independent of posted rates."""
    result={}
    for letter in group:
        lid=letter['letter_id']
        for a in accounts[lid]:
            aid=a['account_id']
            terms=letter['manual_terms'] if aid in letter.get('manual_accounts',{}) else segments[lid]
            owned=[s for s in terms if 'origin_accounts' not in s or aid in s['origin_accounts']]
            key=bank_key(letter['bank']),text_key(a['product_code']),a['bank_account'],bank_key(a.get('opening_bank'))
            if key in result or not owned:return {}
            result[key]=sorted({(s['effective_date'],s.get('end_date_exclusive') or '') for s in owned})
    return result


def _compatible_revision(old,new):
    if not old or old.keys()!=new.keys():return False
    for key,prior in old.items():
        terms=new[key]
        if terms==prior:continue
        # An unchanged bounded contractual phase in a shorter reissued schedule
        # identifies the established correction case (a later phase was withdrawn).
        if terms==prior[:len(terms)] and all(end for _,end in terms):continue
        # No part of the earlier schedule is lost when this one covers its full range.
        coverage=[]
        for i,(start,end) in enumerate(terms):
            following=terms[i+1][0] if i+1<len(terms) else ''
            until=min((d for d in (end,following) if d),default='')
            if coverage and coverage[-1][1]==start:coverage[-1]=(coverage[-1][0],until)
            else:coverage.append((start,until))
        for i,(start,end) in enumerate(prior):
            following=prior[i+1][0] if i+1<len(prior) else ''
            until=min((d for d in (end,following) if d),default='')
            if not any(lo<=start and (not hi or (until and until<=hi)) for lo,hi in coverage):return False
    return True


def _source_disposition(con,workspace,sid):
    if con is None:return ''
    flags=set()
    pages=con.execute("""SELECT p.value FROM wb_drafts d,json_each(coalesce(
        json_extract(d.draft,'$.auditRecognition.previewPages'),json_extract(d.draft,'$.previewPages'))) p
        WHERE d.workspace_id=? AND d.source_id=?""",(workspace,sid))
    for (raw,) in pages:
        page=json.loads(raw)
        flag=page.get('agreementDisposition')
        if flag is None:flag=agreement_disposition(page.get('text') or '')
        if flag:flags.add(flag)
    return next(iter(flags)) if len(flags)==1 else 'conflicting' if flags else ''


def _set_original_receipt_dates(letters):
    """A second receipt for the same original changes its display date, not its precedence."""
    first = {}
    for letter in letters:
        received = _stamp(letter.get('received_at'))
        if received is None or letter.get('removed_copy'):
            continue
        key = _file_key(letter)
        rank = (received, letter.get('source_order',0), letter['source_id'])
        if key not in first or rank < first[key][0]:
            first[key] = (rank,letter['received_at'])
    for letter in letters:
        source = first.get(_file_key(letter))
        if source and not letter.get('removed_copy'):
            letter['agreement_received_at'] = source[1]
            letter['agreement_order'] = source[0][1]


def _current_revisions(letters, accounts, segments, *, con=None,workspace=None):
    """Keep independently issued letters even when their names and periods overlap.

    Equal source bytes identify a re-upload. Otherwise match the full account scope
    and original agreement starts. A different upload day also requires the same name.
    Later segment changes or removals do not change the original agreement start.
    """
    sources = defaultdict(list)
    for letter in letters:
        if letter.get('removed_copy'):continue
        if 'manual_terms' in letter:
            letter['manual_terms']=_distinct_verified_terms(letter['manual_terms'])
        if letter.get('posting_eligible'):
            lid=letter['letter_id']
            segments[lid]=_distinct_verified_terms(segments[lid])
        sources[letter['source_id']].append(letter)
    first = datetime.min.replace(tzinfo=timezone.utc)
    def revision_order(sid):
        row = sources[sid][0]
        return (_stamp(row.get('agreement_received_at',row.get('received_at'))) or first,
                row.get('agreement_order',row.get('source_order',0)),
                _stamp(row.get('received_at')) or first,row.get('source_order',0))
    ordered = sorted(sources,key=revision_order)
    aliases = defaultdict(set)
    layouts = {}
    def layout(sid):
        if sid not in layouts:layouts[sid]=_revision_layout(sources[sid],accounts,segments)
        return layouts[sid]
    newest = {}
    superseded = set()
    for sid in ordered:
        head = sources[sid][0]
        if _stamp(head['received_at']) is None:
            continue
        day = business_day(head.get('agreement_received_at',head['received_at']))
        name = text_key(head.get('filename'))
        keys = []
        scope = _revision_scope(sources[sid], accounts, segments)
        if scope:
            keys.append((day,'scope',scope))
            if name:
                keys.append(('same-agreement',name,scope))
        original = _file_key(head)
        predecessors = set().union(*(aliases[k] for k in keys))
        broader=aliases[('full-scope',scope)] if scope else set()
        intent=_source_disposition(con,workspace,sid) if broader else ''
        if intent=='replace':
            predecessors=set(broader)
        elif intent in ('resume','conflicting'):
            predecessors.clear()
            keys=[]
        else:
            compatible={f for f in predecessors if _compatible_revision(layout(newest[f]),layout(sid))}
            if predecessors and not compatible:keys=[]
            predecessors=compatible
        if keys:keys.append(('full-scope',scope))
        if not original.startswith('source:'):
            content=('content',original)
            if aliases[content]:
                predecessors=set(aliases[content])
            keys.append(content)
        family = next(iter(predecessors)) if len(predecessors)==1 else sid
        def source_seal(ident):
            return sources[ident][0].get('seal_date') or ''
        def source_stamp(ident):
            row = sources[ident][0]
            return _stamp(row.get('agreement_received_at', row.get('received_at')))
        def source_released(ident):
            return any(_released_letter(letter) for letter in sources[ident])
        def source_native(ident):
            return any(letter.get('review_policy')=='NATIVE_TEXT' for letter in sources[ident])
        def incoming_wins(ident, current):
            """后函先看盖章时间；没有盖章时间就用上传当天。同一天再比上传时间。不看核对结果。"""
            left_stamp, right_stamp = source_stamp(ident), source_stamp(current)
            left_when = _letter_when(source_seal(ident), left_stamp)
            right_when = _letter_when(source_seal(current), right_stamp)
            if left_when != right_when:
                return left_when > right_when
            if left_stamp and right_stamp and left_stamp != right_stamp:
                return left_stamp > right_stamp
            return revision_order(ident) >= revision_order(current)
        if family in newest:
            current = newest[family]
            # 还有一封没确认：两封都留下。没确认的留在待确认，已确认的才进入总览。
            # 两封抽出正文的函都确认后也不整封替换，账号上的利率段按各封函叠算。
            if (not source_released(sid) or not source_released(current)
                    or (source_native(sid) and source_native(current))):
                pass
            elif incoming_wins(sid, current):
                superseded.add(current)
                newest[family] = sid
            else:
                superseded.add(sid)
        else:
            newest[family] = sid
        for k in keys:
            aliases[k].add(family)
    # Receipt IDs are distinct for intentional reuploads. Identical bytes that
    # already have operator-maintained work keep that work when reprocessed.
    by_file=defaultdict(list)
    for sid,items in sources.items():
        by_file[_file_key(items[0])].append(sid)
    active=set()
    for sid,items in sources.items():
        if sid in superseded:continue
        copies=by_file[_file_key(items[0])]
        only_one=all(len(sources[s])==1 for s in copies)
        def group_key(l):return 'single' if only_one else l.get('reupload_group',l['letter_id'])
        preferred={}
        siblings=defaultdict(list)
        for other in copies:
            for l in sources[other]:
                marks=l.get('manual_accounts',{})
                if marks or l.get('placement_carrier'):
                    key=group_key(l)
                    siblings[key].append(l)
                    own=max((v['audit'] for v in marks.values() if v.get('source')==l['source_id']),default=0)
                    rank=(bool(l.get('term_carrier')),own,l.get('source_order',0),l['letter_id'])
                    preferred[key]=max(preferred.get(key,rank),rank)
        active.update(l['letter_id'] for l in items if group_key(l) not in preferred)
        for key,rank in preferred.items():
            main=rank[-1];active.add(main)
            owner=next(l for l in siblings[key] if l['letter_id']==main)
            represented=set(owner.get('original_accounts',{}).values())
            for sibling in reversed(siblings[key]):
                ids=sibling.get('original_accounts',{})
                if sibling['letter_id']==main or not ids:continue
                missing=[a for a in accounts[sibling['letter_id']] if ids[a['account_id']] not in represented]
                if missing:
                    accounts[sibling['letter_id']]=missing;active.add(sibling['letter_id'])
                    represented.update(ids[a['account_id']] for a in missing)
    return [l for l in letters if l['letter_id'] in active]


def _released_letter(letter):
    """还没确认的函不参与总览叠段，也不参与交易表核对。点确认后才进入。"""
    if not letter:
        return True
    if letter.get('review_status') == 'PENDING':
        return False
    if letter.get('review_policy')=='NATIVE_TEXT' and letter.get('review_status') not in ('VERIFIED','NOT_REQUIRED'):
        return False
    return True


def _slots(letters, accounts, segments, wanted=None, *, include_review=False, include_held=False):
    if not include_held:
        letters = [letter for letter in letters if _released_letter(letter)]
    by_number = defaultdict(list)
    winners=defaultdict(list)
    for l in letters:
        for a in accounts[l['letter_id']]:
            key=l.get('merge_accounts',{}).get(a['account_id'])
            if key is not None:
                ident=bank_key(l['bank']),text_key(a['product_code']),a['bank_account'],bank_key(a.get('opening_bank'))
                terms=l['manual_terms'] if a['account_id'] in l.get('manual_accounts',{}) else segments[l['letter_id']]
                winners[key,ident].extend(s['effective_date'] for s in terms if
                    'origin_accounts' not in s or a['account_id'] in s['origin_accounts'])
    for letter in letters:
        # A dated but unresolved change cannot be used as a rate. It also prevents
        # us from silently extending the preceding rate past the disputed boundary.
        for account in accounts[letter['letter_id']]:
            number = account['bank_account']
            if wanted is not None and number not in wanted:
                continue
            aid = account['account_id']
            proof=letter.get('manual_accounts',{}).get(aid)
            ordered=letter['manual_terms'] if proof else segments[letter['letter_id']]
            muted=set()
            replacing=set()
            owner=letter.get('merge_accounts',{}).get(aid)
            ident=bank_key(letter['bank']),text_key(account['product_code']),number,bank_key(account.get('opening_bank'))
            for s in ordered if owner is not None else ():
                term=letter['merge_terms'].get(s['segment_id'],s['segment_id'])
                for replacement in letter['retired_terms'].get((owner,term,ident),()):
                    dates=winners.get((replacement,ident))
                    if dates:
                        muted.add(s['segment_id'])
                        replacing.add(min(dates))
            chronological = sorted(replacing | {s['effective_date'] for s in ordered if s['segment_id'] not in muted and
                                   ('origin_accounts' not in s or aid in s['origin_accounts'])})
            next_start = dict(zip(chronological, chronological[1:]))
            for seq, segment in enumerate(ordered, 1):
                basis_issue = ''
                has_origin = 'origin_accounts' not in segment or aid in segment['origin_accounts']
                if 'basis_accounts' in segment and aid not in segment['basis_accounts']:
                    basis_issue = '当前账号及利率段缺少可核实的原函依据' if not has_origin else '原函字段或适用条件待核实'
                    if has_origin and letter.get('review_policy')=='MANUAL' and letter.get('review_status')!='VERIFIED':
                        basis_issue = '该函件尚待人工复核'
                    if not has_origin:
                        segment = dict(segment,condition_kind='UNRESOLVED')
                if not include_review and not _known_rule(segment):
                    continue
                start = segment['effective_date']
                ends = [end for end in (segment['end_date_exclusive'],next_start.get(start)) if end]
                if segment['segment_id'] in muted:
                    ends.append(start)
                by_number[number].append(dict(letter=letter, account=account, segment=segment, seq=seq,manual=proof,
                    native_subset=(letter.get('native_account_terms',{}).get((aid,segment['segment_id']))
                                   if not proof and has_origin and not basis_issue and _known_rule(segment) else None),
                    working_segment=segment.get('working_segment',segment),basis_issue=basis_issue,has_origin=has_origin,
                    numeric_proven='numeric_accounts' not in segment or aid in segment['numeric_accounts'],
                    key=(account['account_id'],segment['segment_id']), rate=Decimal(segment['annual_rate_pct']),
                    start=start, end=min(ends) if ends else None, stamp=_stamp(letter.get('agreement_received_at',letter['received_at'])),
                    seal_date=letter.get('seal_date') or ''))
    for number, group in list(by_number.items()):
        by_number[number] = _overlay_account_slots(group)
    for slots in by_number.values():
        _end_renewed_fallbacks(slots)
    return by_number


def _known_rule(segment):
    kind = segment.get('condition_kind')
    return kind in (None,'','base_period','unconditional') or (kind=='nonrenewal' and segment.get('verified_fallback')==1)


def _agreement_identity(slot):
    account = slot['account']
    return bank_key(slot['letter']['bank']), text_key(account['product_code']), bank_key(account['opening_bank'])


def _end_renewed_fallbacks(slots):
    """A renewal permanently ends the previous agreement's nonrenewal fallback."""
    families = defaultdict(list)
    for s in slots:
        if s.get('has_origin',True):
            families[_agreement_identity(s)].append(s)
    for family in families.values():
        starts = {}
        for s in family:
            if s['segment'].get('condition_kind')=='nonrenewal':
                continue
            source = s['letter']['source_id']
            starts[source] = min(s['start'],starts.get(source,s['start']))
        days = sorted(set(starts.values()))
        newest = {}
        for s in family:
            first = starts.get(s['letter']['source_id'])
            if first and s['stamp'] and (first not in newest or s['stamp']>newest[first]):
                newest[first] = s['stamp']
        for s in family:
            if s['segment'].get('condition_kind') != 'nonrenewal':
                continue
            origin = starts.get(s['letter']['source_id'])
            if not origin:
                # A missing base term leaves the fallback condition unresolved.
                s['segment'] = dict(s['segment'],verified_fallback=0)
                s['basis_issue'] = '缺少原函基础期限，未续签条款适用条件待核实'
                continue
            following = bisect_right(days,origin)
            renewal = days[following] if following<len(days) else None
            if s['stamp'] and newest.get(origin,s['stamp'])>s['stamp']:
                renewal = origin
            if renewal:
                s['end'] = min(s['end'] or renewal,renewal)


def _slot_covers(slot, day):
    if not day or not slot.get('start') or day < slot['start']:
        return False
    return not slot.get('end') or day < slot['end']


def _clip_slot_ends(slots):
    """同一账号叠在一起的利率段，后一段的起始日截断前一段。同一天以较新的函为准。"""
    ordered = sorted(slots, key=lambda slot: (slot['start'], slot.get('stamp') or datetime.min.replace(tzinfo=timezone.utc)))
    deduped = []
    for slot in ordered:
        if deduped and deduped[-1]['start'] == slot['start']:
            current = deduped[-1].get('stamp') or datetime.min.replace(tzinfo=timezone.utc)
            incoming = slot.get('stamp') or datetime.min.replace(tzinfo=timezone.utc)
            if incoming >= current:
                deduped[-1] = slot
            continue
        deduped.append(slot)
    result = []
    for index, slot in enumerate(deduped):
        nxt = deduped[index + 1]['start'] if index + 1 < len(deduped) else None
        end = slot.get('end')
        if nxt and (not end or nxt < end):
            end = nxt
        result.append(dict(slot, end=end))
    return result


def _periods_intersect(older, newer):
    for slot in newer:
        if any(_slot_covers(old, slot['start']) for old in older):
            return True
        if any(slot['start'] < old['start'] and (not slot.get('end') or old['start'] < slot['end']) for old in older):
            return True
    return False


def _overlay_pair(older, newer):
    """有交集时，用较新函的起始日切开，只保留切点之前的旧段。没有交集则两封函的段都留下。"""
    if not older:
        return list(newer)
    if not newer:
        return list(older)
    if not _periods_intersect(older, newer):
        return _clip_slot_ends(list(older) + list(newer))
    new_starts = sorted(slot['start'] for slot in newer)
    cut = next((start for start in new_starts if any(_slot_covers(old, start) for old in older)), new_starts[0])
    kept = [slot for slot in older if slot['start'] < cut]
    return _clip_slot_ends(kept + list(newer))


def _letter_when(seal, stamp):
    """落款时间取到用落款日；取不到用这封函上传当天。"""
    if seal:
        return seal
    if not stamp:
        return ''
    text = business_day(stamp.isoformat())
    return text[0:4] + '-' + text[4:6] + '-' + text[6:8]


def _overlay_account_slots(slots):
    """同账号的利率函按段叠加。每封函用落款时间；没有落款时间就用上传当天。时间较新的作为后函。"""
    documented = [slot for slot in slots if slot.get('has_origin')]
    others = [slot for slot in slots if not slot.get('has_origin')]
    letters = []
    for slot in documented:
        lid = slot['letter']['letter_id']
        if lid not in letters:
            letters.append(lid)
    if len(letters) < 2:
        return slots
    def letter_time(lid):
        sample = next(slot for slot in documented if slot['letter']['letter_id'] == lid)
        return sample.get('stamp') or datetime.min.replace(tzinfo=timezone.utc)
    seals = {}
    for lid in letters:
        sample = next(slot for slot in documented if slot['letter']['letter_id'] == lid)
        seals[lid] = sample.get('seal_date') or ''
    order = sorted(letters, key=lambda lid: (_letter_when(seals[lid], letter_time(lid)), letter_time(lid)))
    merged = [slot for slot in documented if slot['letter']['letter_id'] == order[0]]
    for lid in order[1:]:
        merged = _overlay_pair(merged, [slot for slot in documented if slot['letter']['letter_id'] == lid])
    active = {slot['key'] for slot in merged}
    muted = [dict(slot, end=slot['start']) for slot in documented if slot['key'] not in active]
    return merged + muted + others


def _newest_slots(active):
    stamps = [slot['stamp'] for slot in active]
    newest = max(stamps) if all(stamps) else None
    return [slot for slot in active if newest is None or slot['stamp'] == newest]


def _candidates(slots, day):
    """Partition each identity into intervals, preserving an older agreement outside the overlap."""
    families = defaultdict(list)
    for slot in slots:
        families[_agreement_identity(slot)].append(slot)
    candidates = {}
    for family in families.values():
        starts, ends = defaultdict(list), defaultdict(list)
        for slot in family:
            if slot['end'] and slot['end'] <= max(day,slot['start']):
                continue
            starts[max(day,slot['start'])].append(slot)
            if slot['end']:
                ends[slot['end']].append(slot)
        active, previous = {}, set()
        for point in sorted(starts.keys() | ends.keys()):
            for slot in ends[point]:
                active.pop(slot['key'], None)
            active.update((slot['key'],slot) for slot in starts[point])
            if not active:
                previous = set()
                continue
            winners = {s['key'] for s in _newest_slots(active.values())}
            # Tied or undated competing origins have no authoritative version.
            # They remain unallocated even when an input happens to match one of their rates.
            if len(winners) == 1:
                key = next(iter(winners))
                if key not in previous:
                    candidates.setdefault(key, {'slot':active[key], 'dates':[]})['dates'].append(point)
                previous = {key}
            else:
                previous = set()
    return candidates


@dataclass
class _Comparison:
    tx: dict
    result: str
    slot: dict | None = None
    fields: tuple = ()
    dates: tuple = ()
    alternatives: tuple = ()
    segment_starts: tuple = ()
    note: str = ''


def _periods_on(slots, days):
    """Find original terms in force on each requested date, including historical dates."""
    starts, ends = defaultdict(list), defaultdict(list)
    for slot in slots:
        if slot['end'] and slot['end'] <= slot['start']:
            continue
        starts[slot['start']].append(slot)
        if slot['end']:
            ends[slot['end']].append(slot)
    active, previous, result = {}, {}, {}
    choices = ()
    for point in sorted(starts.keys() | ends.keys() | days):
        if point in starts or point in ends:
            for slot in ends.get(point, ()):
                active.pop(slot['key'], None)
            active.update((slot['key'],slot) for slot in starts.get(point, ()))
            families = defaultdict(list)
            for slot in active.values():
                families[_agreement_identity(slot)].append(slot)
            winners = [s for family in families.values() for s in _newest_slots(family)]
            previous = {s['key']:previous.get(s['key'],point) for s in winners}
            choices = tuple((s, previous[s['key']]) for s in winners)
        if point in days:
            result[point] = choices
    return result


def _compare_values(tx, period_start, end, rate):
    """Check numeric values after selecting a particular agreement period."""
    maintenance = _iso_day(tx.get('business_day'))
    expected = {period_start}
    if maintenance and period_start <= maintenance and (not end or maintenance < end):
        expected.add(maintenance)
    fields = []
    # A future change takes effect on its agreement boundary; an earlier transaction
    # is comparable throughout its historical period.
    actual = tx['effective_date']
    if maintenance and actual > maintenance and actual != period_start:
        fields.append('effectiveDate')
    if Decimal(tx['annual_rate_pct']) != rate:
        fields.append('annualRatePct')
    return tuple(fields), tuple(sorted(expected))


def _compare_transactions(slots, transactions):
    origins = [s for s in slots if s.get('has_origin',True) and _released_letter(s.get('letter'))]
    periods = _periods_on(origins, {t['effective_date'] for t in transactions})
    for tx in transactions:
        actual = tx['effective_date']
        choices = periods[actual]
        if not choices:
            maintenance = _iso_day(tx.get('business_day'))
            if origins and maintenance and actual > maintenance:
                yield _Comparison(tx, 'MISSING_LETTER')
            else:
                yield _Comparison(tx, 'DATE_OUTSIDE_PERIOD' if origins else 'SEGMENT_RECOGNITION_ERROR')
            continue
        if len(choices) > 1:
            yield _Comparison(tx, 'REVIEW_REQUIRED', alternatives=tuple(s for s,_ in choices))
            continue
        slot, period_start = choices[0]
        maintenance = _iso_day(tx.get('business_day'))
        if maintenance and actual > maintenance and actual != period_start:
            yield _Comparison(tx, 'MISSING_LETTER', slot)
            continue
        fields, expected = _compare_values(tx,period_start,slot['end'],slot['rate'])
        if not slot['account']['product_code'] or not _known_rule(slot['segment']) or (slot['basis_issue'] and not slot['numeric_proven'] and not fields):
            status = 'REVIEW_REQUIRED'
        else:
            status = 'MISMATCH' if fields else 'MATCH'
        yield _Comparison(tx, status, slot, fields, expected)


def _segment(s):
    return dict(segmentId=s['segment_id'],effectiveDate=s['effective_date'],annualRatePct=s['annual_rate_pct'])


def _account(a):
    return dict(accountId=a['account_id'],productName=display_product_name(a['product_name'],a['product_code']),productCode=a['product_code'],
                bankAccount=a['bank_account'],paymentAccount=a['payment_account'],openingBank=a.get('opening_bank') or '')


def _overview_published(con, workspace, lid):
    """待复核完成前总览沿用的上一版已发布面。"""
    row = con.execute('SELECT bank,payload,version FROM wb_letter_published WHERE workspace_id=? AND letter_id=?',
                      (workspace, lid)).fetchone()
    if not row:
        return None
    try:
        data = json.loads(row['payload'] or '{}')
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    accounts = []
    for item in data.get('accounts') or []:
        if not isinstance(item, dict):
            continue
        accounts.append(dict(account=dict(
            accountId=item.get('accountId'),
            productName=display_product_name(item.get('productName'), item.get('productCode')),
            productCode=item.get('productCode') or '',
            bankAccount=item.get('bankAccount') or '',
            paymentAccount=item.get('paymentAccount'),
            openingBank=item.get('openingBank') or ''), rows=[]))
    segments = []
    for item in data.get('segments') or []:
        if not isinstance(item, dict):
            continue
        segments.append(dict(segmentId=item.get('segmentId'), effectiveDate=item.get('effectiveDate'),
                             annualRatePct=item.get('annualRatePct')))
    return dict(letterId=lid, bank=row['bank'] or data.get('bank') or '', version=int(row['version'] or 0),
                accounts=accounts, segments=segments)


def _value(s):
    return dict(effectiveDate=s['effective_date'],annualRatePct=s['annual_rate_pct'])


def _date_check(slot, tx, expected_dates=()):
    actual = tx['effective_date']
    start, end = slot['start'], slot['end']
    if actual < start or (end and actual >= end):
        period = f'{start} 起至 {end}（不含）' if end else f'{start} 起'
        status, reason = 'OUTSIDE_PERIOD', f'交易生效日 {actual} 不在函段有效期内（{period}）'
    elif expected_dates and actual not in expected_dates:
        dates = '、'.join(sorted(set(expected_dates)))
        status, reason = 'UNEXPECTED_EFFECTIVE_DATE', f'交易生效日 {actual} 在有效期内，本次维护应填 {dates}'
    else:
        return None
    return dict(dateStatus=status, reasons=[reason])


def _unassigned_row(comparison):
    tx = comparison.tx
    row = dict(segmentId=None, sequence=None, letterValue=None, sourceRow=tx['ordinal'],
               transactionId=tx['transaction_id'], transactionValue=_value(tx),
               result=comparison.result, differentFields=[])
    day = tx['effective_date']
    if comparison.result == 'DATE_OUTSIDE_PERIOD':
        row['differentFields'] = ['effectiveDate']
        row['conditionCheck'] = dict(dateStatus='OUTSIDE_PERIOD', reasons=[f'交易生效日 {day} 无适用函段'])
    elif comparison.alternatives:
        row['conditionPending'] = True
        row['basisIssue'] = f'交易生效日 {day} 的原函适用依据待核实'
        row['applicableTerms'] = [dict(letterId=s['letter']['letter_id'], accountId=s['account']['account_id'],
                                       segmentId=s['segment']['segment_id'], letterValue=_value(s['segment']))
                                  for s in comparison.alternatives]
    return row


def _comparison_row(slot, match=None):
    if match:
        status = match.result
    else:
        status = ('REVIEW_REQUIRED' if not slot['account']['product_code'] else
                  'MISSING_TRANSACTION' if slot['has_origin'] else 'SEGMENT_RECOGNITION_ERROR')
    t = match.tx if match else None
    row = dict(segmentId=slot['segment']['segment_id'],sequence=slot['seq'],
               letterValue=_value(slot['segment']) if slot['has_origin'] else None,
               transactionValue=_value(t) if t else None,transactionId=t['transaction_id'] if t else None,
               sourceRow=t['ordinal'] if t else None,result=status,differentFields=list(match.fields) if match else [])
    if not _known_rule(slot['segment']) and slot['has_origin']:
        row['conditionPending'] = True
    if slot['basis_issue']:
        row['basisIssue'] = slot['basis_issue']
    if not slot['account']['product_code']:
        row['missingProductCode']=True
        row['basisIssue']='请补充本户产品代码'
    work = slot.get('working_segment')
    if work and _value(work)!=row['letterValue']:
        row['workingValue'] = _value(work)
    if match and 'effectiveDate' in match.fields:
        row['conditionCheck'] = _date_check(slot,t,match.dates)
    return row


def _file_key(source):
    digest = source.get('sha256') or ''
    ext = (source.get('relative_path') or '').rpartition('.')[2].lower()
    if ext in FORMATS and re.fullmatch(r'[0-9a-fA-F]{64}',digest):
        return digest.lower() + '.' + ext
    return 'source:' + source['source_id']


def _draft_entries(task, file_view):
    sid = task['source_id']
    status = '待确定归属' if task['needs_assignment'] else ('识别中' if task['analysis_pending'] else '待补全')
    base = dict(kind='LETTER',letterId=None,sourceId=sid,pendingAssignment=bool(task['needs_assignment']),
                draftOnly=True,bank=(task['signer'] or status) if file_view else status,
                filename=task['filename'],version=0,reviewPolicy=task['review_policy'],
                reviewRequired=task['review_policy']=='MANUAL',analysisPending=bool(task['analysis_pending']),
                reviewStatus='PENDING' if task['review_policy']=='MANUAL' else 'NOT_REQUIRED',
                accountCount=0,segments=[],accounts=[])
    if file_view:
        base.update(fileKey=_file_key(task),receivedAt=task['received_at'])
    previews = json.loads(task['preview_groups'] or '[]')
    if not previews:
        return [base]
    openings = json.loads(task['openings'] or '{}')
    rules=json.loads(task.get('draft_rules') or '{}')
    result = []
    for index, preview in enumerate(previews):
        recover_source_codes(preview)
        ends = preview.get('segmentEnds') or {}
        terms = [{**seg,'endDateExclusive':ends.get(seg['segmentId'])} for seg in preview.get('segments',[])]
        # Each draft group owns its own accounts and terms. These rows are for reading
        # the source only and never enter matching or successful maintenance postings.
        rows = [dict(sequence=seq,segmentId=seg['segmentId'],letterValue={'effectiveDate':seg.get('effectiveDate'),'annualRatePct':seg.get('annualRatePct')},
                     endDateExclusive=seg['endDateExclusive'],transactionValue=None,transactionId=None,
                     result='REVIEW_REQUIRED',differentFields=[])
                for seq,seg in enumerate(terms,1)]
        actual = []
        for a in preview.get('accounts',[]):
            account = dict(a,productName=display_product_name(a.get('productName'),a.get('productCode')),
                           openingBank=openings.get(a['accountId'],''))
            actual.append(dict(account=account,rows=rows))
        bank = preview.get('bank') or (base['bank'] if len(previews)==1 else status)
        for row in rows:
            rule=(preview.get('segmentRules') or {}).get(row['segmentId']) or rules.get(row['segmentId']) or {}
            kind=rule.get('conditionKind')
            row['conditionPending']=kind not in (None,'','unconditional','base_period') and not (
                kind=='nonrenewal' and rule.get('verifiedFallback'))
        result.append(dict(base,bank=bank,draftGroupIndex=index,draftGroupId=preview.get('groupId'),
                           draftVersion=task.get('draft_version'),draftBankMissing=not (preview.get('bank') or task['signer']),
                           accountCount=len(actual),segments=terms,accounts=actual))
    return result


def _file_account_rows(rows, transactions, ends, *, draft, candidate_segments=None):
    """Read the account's transactions against this file's periods, without changing their binding."""
    if not transactions or (not draft and not candidate_segments):
        return rows
    by_start = defaultdict(dict)
    bound = {r['transactionId'] for r in rows if r.get('segmentId') and r.get('transactionId')}
    for row in rows:
        value = row.get('letterValue') or {}
        start = _iso_day(value.get('effectiveDate'))
        if start and row.get('segmentId'):
            by_start[start][row['segmentId']] = row
    starts = sorted(by_start)
    projected = defaultdict(list)
    displayed = set()
    unallocated = []
    for tx in transactions:
        tx_id = tx['transaction_id']
        if tx_id in bound or (candidate_segments is not None and tx_id not in candidate_segments):
            continue
        day = tx['effective_date']
        pos = bisect_right(starts, day)
        start = starts[pos-1] if pos else None
        candidates = [r for ident,r in by_start.get(start,{}).items() if not ends.get(ident) or day < ends[ident]]
        if candidate_segments is not None:
            candidates = [r for r in candidates if r['segmentId'] in candidate_segments[tx_id]]
        row = candidates[0] if len(candidates)==1 else None
        try:
            rate = Decimal(str(row['letterValue']['annualRatePct'])) if row else None
        except (InvalidOperation, TypeError, KeyError):
            rate = None
        if rate is None or not rate.is_finite():
            if draft:
                if not starts:
                    status='SEGMENT_RECOGNITION_ERROR'
                elif not candidates:
                    status='DATE_OUTSIDE_PERIOD'
                else:
                    status='REVIEW_REQUIRED'
                line=_unassigned_row(_Comparison(tx,status))
                line['comparisonOnly']=True
                if status=='REVIEW_REQUIRED':
                    line['basisIssue']='适用利率段待核'
                unallocated.append(line)
            continue
        end = ends.get(row['segmentId'])
        fields, expected = _compare_values(tx,start,end,rate)
        show = dict(row, result='REVIEW_REQUIRED', numericResult='MISMATCH' if fields else 'MATCH',
                    comparisonOnly=True, differentFields=list(fields), transactionId=tx['transaction_id'],
                    sourceRow=tx['ordinal'], transactionValue=_value(tx))
        if not draft:
            show['basisIssue'] = row.get('basisIssue') or '交易归属待核'
        if 'effectiveDate' in fields:
            show['conditionCheck'] = _date_check(dict(start=start,end=end),tx,expected)
        projected[row['segmentId']].append(show)
        displayed.add(tx['transaction_id'])
    if not projected:
        return rows + unallocated
    result = []
    for row in rows:
        ident = row.get('segmentId')
        if not ident and row.get('transactionId') in displayed:
            continue  # The ambiguous transaction is now visible on its period with its review status.
        if row.get('transactionId') or ident not in projected:
            result.append(row)
        result.extend(projected.pop(ident, ()))
    return result + unallocated


def _report(con, workspace, *, file_view=False):
    account_files = defaultdict(set) if file_view else None
    letters, accounts, segments, transactions, tasks = _read(con,workspace,file_view=file_view,account_files=account_files)
    by_number = _slots(letters,accounts,segments,include_review=True)
    held_letters = [letter for letter in letters if not _released_letter(letter)]
    held_numbers = _slots(held_letters,accounts,segments,include_review=True,include_held=True) if held_letters else {}
    superseded=set()
    for slots in by_number.values():
        documented=[s for s in slots if s['has_origin']]
        if len({s['letter']['source_id'] for s in documented})<2:
            continue
        # Use the same dated winners as transaction matching. A term that
        # never wins on any interval is no longer a missing transaction.
        boundaries={s['start'] for s in documented}|{s['end'] for s in documented if s['end']}
        periods=_periods_on(documented,boundaries)
        applicable={s['key'] for choices in periods.values() for s,_ in choices}
        superseded.update(s['key'] for s in documented if s['key'] not in applicable)
    bindings, extra_rows = defaultdict(list), defaultdict(list)
    # Saved agreements share the date/version decisions used for posting. A
    # superseded version cannot receive an extra comparison on its former day.
    review_candidates = defaultdict(lambda: defaultdict(set))
    by_account = defaultdict(list)
    for letter in letters:
        for a in accounts[letter['letter_id']]:
            by_account[a['bank_account']].append(a)
    taken, missed = set(), []
    for number, rows in transactions.items():
        if number not in by_account:
            missed.extend(dict(transactionId=t['transaction_id'],bankAccount=number,sourceRow=t['ordinal'],
                               transactionValue=_value(t),result='MISSING_LETTER') for t in rows)
            continue
        for comparison in _compare_transactions(by_number[number],rows):
            tx = comparison.tx
            if comparison.result == 'MISSING_LETTER' and comparison.slot:
                extra_rows[comparison.slot['account']['account_id']].append(_unassigned_row(comparison))
                continue
            if comparison.slot:
                bindings[comparison.slot['key']].append(comparison)
                taken.add(tx['transaction_id'])
            else:
                # Uncovered transactions still belong to the real account. Display
                # each source row once, even when this number appears on several letters.
                candidates = comparison.alternatives
                if file_view:
                    for candidate in candidates:
                        account_id, segment_id = candidate['key']
                        review_candidates[account_id][tx['transaction_id']].add(segment_id)
                aid = candidates[0]['account']['account_id'] if candidates else by_account[number][0]['account_id']
                extra_rows[aid].append(_unassigned_row(comparison))
    account_count = 0
    draft_shown = set()
    slots_by_key = {slot['key']:slot for slots in by_number.values() for slot in slots}
    for slots in held_numbers.values():
        for slot in slots:
            slots_by_key.setdefault(slot['key'], slot)
    pending_drops = {row[0] for row in con.execute(
        "SELECT letter_id FROM wb_letter_drops WHERE workspace_id=?", (workspace,))}
    real = []
    for letter in letters:
        ident = letter['letter_id']
        doc = dict(kind='LETTER', letterId=ident, sourceId=letter['source_id'], bank=letter['bank'],
            filename=letter['filename'], version=letter['version'], reviewStatus=letter['review_status'],
            reviewPolicy=letter['review_policy'],reviewRequired=letter['review_policy']=='MANUAL',analysisPending=bool(letter['analysis_pending']),
            accountCount=len(accounts[ident]), segments=[_segment(s) for s in letter.get('manual_terms',segments[ident])
                if 'origin_accounts' not in s or s['origin_accounts']], accounts=[])
        if letter.get('manual_accounts'):
            doc.update(comparisonBasis='MANUAL_SAVE',manualAccountIds=list(letter['manual_accounts']))
        published = _overview_published(con, workspace, ident)
        if published:
            doc['overviewPublished'] = published
        if ident in pending_drops:
            doc['pendingDelete'] = True
        if file_view:
            doc.update(fileKey=_file_key(letter),receivedAt=letter['received_at'])
        review_issues = []
        if any(not a['product_code'] for a in accounts[ident]): review_issues.append('缺少产品代码')
        if any(not _known_rule(s) for s in (letter['manual_terms'] if len(letter.get('manual_accounts',{}))==len(accounts[ident]) and letter.get('manual_terms') else segments[ident])): review_issues.append('利率适用条件待核')
        if letter.get('manual_open_tasks'):review_issues.append('原件仍有未分配的条款')
        if not review_issues and not letter.get('manual_accounts') and not letter['posting_eligible'] and letter['review_policy']=='NATIVE_TEXT':
            review_issues.append('原件字段待核')
        doc['reviewIssues'] = review_issues
        account_count += doc['accountCount']
        for a in accounts[ident]:
            rows = []
            terms=letter['manual_terms'] if a['account_id'] in letter.get('manual_accounts',{}) else segments[ident]
            for seq,s in enumerate(terms,1):
                key = (a['account_id'],s['segment_id'])
                if key in superseded:
                    continue
                slot = slots_by_key[key]
                matches = bindings.get(key)
                if matches:
                    rows.extend(_comparison_row(slot,m) for m in matches)
                else:
                    rows.append(_comparison_row(slot))
            rows.extend(extra_rows[a['account_id']])
            if file_view:
                ends = {s['segment_id']:slots_by_key[(a['account_id'],s['segment_id'])]['end'] for s in terms}
                rows = _file_account_rows(rows,transactions.get(a['bank_account'],()),ends,draft=False,
                                              candidate_segments=review_candidates[a['account_id']])
            doc['accounts'].append(dict(account=_account(a),rows=rows))
        if superseded:
            doc['segments']=[s for s in doc['segments'] if not accounts[ident] or
                             any((a['account_id'],s['segmentId']) not in superseded for a in accounts[ident])]
        real.append((letter['received_at'] or '', doc))
    if file_view:
        registered_files = {g['fileKey'] for _,g in real}
        drafts = defaultdict(list)
        for task in tasks:
            drafts[_file_key(task)].append(task)
        tasks = []
        for key,copies in drafts.items():
            active = [t for t in copies if t['active']]
            if key in registered_files or active:
                # An open ownership task on a materialized source remains actionable.
                tasks.extend(active)
            else:
                # Prefer a settled reading with business fields over newer empty or
                # queued receipts. Ties follow the source receipt order from _read.
                main = max(copies,key=lambda t:(t['preview_groups'] not in (None,'','[]'),
                                                bool(t['signer']),not t['analysis_pending']))
                main['upload_count'] = len(copies)
                main['names'] = list(dict.fromkeys(t['filename'] for t in copies))
                tasks.append(main)
    for task in tasks:
        for entry in _draft_entries(task,file_view):
            if file_view:
                ends = {s['segmentId']:s['endDateExclusive'] for s in entry['segments']}
                for item in entry['accounts']:
                    account = item['account']
                    number = account.get('bankAccount')
                    key = _notice_key(entry['bank'],number,account.get('productCode'))
                    if not entry['draftBankMissing'] and all(key):
                        account_files[key].add(entry['fileKey'].split('.', 1)[0])
                    item['rows'] = _file_account_rows(item['rows'], transactions.get(number,()),ends,draft=True)
                    if number and item['account'].get('accountId'):
                        draft_shown.update(r['transactionId'] for r in item['rows'] if r.get('comparisonOnly'))
            if task.get('upload_count',1)>1:
                entry.update(uploadCount=task['upload_count'],aliasNames=task['names'])
            account_count+=entry['accountCount']
            real.append((task['received_at'] or '',entry))
    first_time = datetime.min.replace(tzinfo=timezone.utc)
    if file_view:
        # Keep the editable working group, but order the file by its latest
        # non-withdrawn receipt, including a duplicate uploaded under a new name.
        latest={}
        for source in con.execute("""SELECT s.source_id,s.filename,s.sha256,s.relative_path,e.received_at
                    FROM sources s JOIN wb_source_evidence e USING(workspace_id,source_id)
                    WHERE s.workspace_id=? AND NOT EXISTS (
                        SELECT 1 FROM wb_discarded_sources x WHERE x.source_id=s.source_id)
                    ORDER BY julianday(e.received_at) DESC,s.rowid DESC""",(workspace,)):
            source=dict(source)
            latest.setdefault(_file_key(source),source)
        for _,g in real:
            receipt=latest.get(g['fileKey'])
            if receipt:
                g.update(lastUploadAt=receipt['received_at'],lastUploadFilename=receipt['filename'])
                g.setdefault('aliasNames',[]).append(receipt['filename'])
    real.sort(key=lambda entry:_stamp(entry[1].get('lastUploadAt') or entry[0]) or first_time, reverse=True)
    missed = [r for r in missed if r['transactionId'] not in draft_shown]
    groups = [_missing(missed)] if missed else []
    groups.extend(g for _,g in real)
    mismatch_count = missing_count = 0
    for _,doc in real:
        for item in doc['accounts']:
            if file_view and not doc.get('draftBankMissing'):
                account = item['account']
                key = _notice_key(doc['bank'],account.get('bankAccount'),account.get('productCode'))
                others = len(account_files.get(key, ())) - 1
                if others > 0:
                    account['otherLetterCount'] = others
            rows = item['rows']
            mismatch_count += len({r['segmentId'] for r in rows if r.get('numericResult',r['result'])=='MISMATCH'})
            missing_count += len({r['segmentId'] for r in rows if r.get('numericResult',r['result'])=='MISSING_TRANSACTION'})
    effective_files=set()
    effective_accounts=set()
    for _,doc in real:
        if doc.get('kind')!='LETTER' or doc.get('draftOnly'):
            continue
        if doc.get('reviewStatus') not in ('VERIFIED','NOT_REQUIRED'):
            continue
        if not doc.get('segments'):
            continue
        effective_files.add(doc.get('fileKey') or doc.get('sourceId') or doc.get('letterId'))
        for item in doc.get('accounts') or []:
            if not item.get('rows'):
                continue
            account=item.get('account') or {}
            key=(account.get('bankAccount') or '').strip() or (account.get('productCode') or '').strip() or account.get('accountId')
            if key:
                effective_accounts.add(key)
    stats = dict(letterCount=len(effective_files),accountCount=len(effective_accounts),
                 mismatchSegmentCount=mismatch_count,missingTransactionCount=missing_count)
    return groups, stats, taken


def _missing(rows):
    return dict(kind='MISSING_LETTER',label='缺失利率函',distinctAccountCount=len({r['bankAccount'] for r in rows}),
                transactionCount=len(rows),rows=rows)


def _arg(query, name, default):
    value = query.get(name, default)
    return value[-1] if isinstance(value,(tuple,list)) and value else value


def list_ledger(store, query):
    view = _arg(query,'view','ALL')
    diff = _arg(query,'difference','ALL')
    q = str(_arg(query,'q','')).strip().casefold()
    hide_pending = _arg(query,'hidePendingDrafts','0')
    file_view = _arg(query,'groupByFile','0')
    if file_view not in ('0','1'):
        raise WorkbenchError(422,'INVALID_QUERY','groupByFile 须为 0 或 1')
    file_view = file_view=='1'
    if hide_pending not in ('0','1'):
        raise WorkbenchError(422,'INVALID_QUERY','hidePendingDrafts 须为 0 或 1')
    try:
        page, size = int(_arg(query,'page',1)), int(_arg(query,'pageSize',6))
    except (TypeError,ValueError):
        raise WorkbenchError(422,'INVALID_QUERY','分页参数无效') from None
    if page < 1 or size not in (6,12,24) or view not in ('ALL','DIFFERENCES','PENDING_REVIEW','OVERVIEW') or diff not in ('ALL','MISMATCH','MATCH','MISSING_TRANSACTION','MISSING_LETTER','MISSING_ACCOUNT'):
        raise WorkbenchError(422,'INVALID_QUERY','筛选或分页参数无效')
    if diff in ('MISSING_ACCOUNT','MISSING_LETTER'):
        view = 'ALL'
    day = str(_arg(query, 'day', '') or '').strip()
    if day and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
        raise WorkbenchError(422, 'INVALID_QUERY', '核对日无效')
    if day and view == 'ALL':
        with store.connection(write=True) as con:
            _ensure_trade_days(con, store.workspace, datetime.now(timezone.utc).isoformat())
            saved = _groups_from_saved(_collapse_saved_segment_rows(
                con, store.workspace, _load_trade_rows(con, store.workspace, day)))
            _, stats, _ = _report(con, store.workspace, file_view=file_view)
            letters, accounts, segments, _, _ = _read(con, store.workspace)
            diff_count, missing_count = _letter_check_metrics(con, store.workspace, letters, accounts, segments, day)
            stats = dict(stats, mismatchSegmentCount=diff_count, missingTransactionCount=missing_count)
            pending = con.execute('SELECT 1 FROM wb_drafts WHERE workspace_id=? AND pending=1 LIMIT 1',
                                  (store.workspace,)).fetchone() is not None
        filtered, seg_count, miss_count = _filter_saved_groups(saved, diff, q)
        page = min(page, max(1, (len(filtered) + size - 1) // size))
        return dict(recognitionPending=pending, page=page, pageSize=size, totalGroups=len(filtered),
                    filteredLetterCount=len({g.get('letterId') or g.get('fileKey') for g in filtered if g.get('kind') == 'LETTER'}),
                    filteredSegmentCount=seg_count, filteredMissingLetterCount=miss_count, statistics=stats,
                    businessDay=day, groups=filtered[(page - 1) * size:page * size])
    with store.connection() as con:
        groups, stats, _ = _report(con,store.workspace,file_view=file_view)
        pending = con.execute('SELECT 1 FROM wb_drafts WHERE workspace_id=? AND pending=1 LIMIT 1',
                              (store.workspace,)).fetchone() is not None
    # 待确认列表按账号部门盖上产品代码、户名和支行。搜索用盖上后、页面上看得到的值。
    store.overlay_pending_ledger({'groups': groups})
    filtered = []
    seg_count, miss_count = 0,0
    for g in groups:
        if (hide_pending=='1' and g.get('draftOnly') and g['analysisPending'] and
                not g['pendingAssignment'] and not g['accountCount'] and not g['segments']):
            continue
        if g['kind']=='MISSING_LETTER':
            if view in ('OVERVIEW','PENDING_REVIEW') or diff not in ('ALL','MISSING_LETTER','MISSING_ACCOUNT'):
                continue
            if diff=='MISSING_ACCOUNT' and g['rows'][0]['result']!='MISSING_LETTER':
                continue
            rows = [r for r in g['rows'] if any(q in (value or '').casefold() for value in
                    (g['label'], r['bankAccount'], r.get('productName'), r.get('productCode'), r.get('openingBank')))]
            if rows:
                filtered.append(_missing(rows))
                miss_count += len(rows)
            continue
        # 待复核：草稿（补全/归属/识别）+ 未确认函；已确认复核的函即使仍有字段提示也不再留在本页
        if diff in ('MISSING_LETTER','MISSING_ACCOUNT') or (view=='PENDING_REVIEW' and not g.get('draftOnly') and g['reviewStatus']!='PENDING'):
            continue
        # 总览只返回已确认的函。还在待确认的函和待补全草稿不进这份结果。
        if view=='OVERVIEW' and (g.get('draftOnly') or g.get('reviewStatus')=='PENDING'):
            continue
        group_match = any(q in value.casefold() for value in (g['bank'],g['filename'],*g.pop('aliasNames',[])))
        hits = []
        for a in g['accounts']:
            acct = a['account']
            if not group_match and not any(q in (acct.get(k) or '').casefold() for k in ('productName','productCode','bankAccount','paymentAccount','openingBank')):
                continue
            rows = [r for r in a['rows'] if (diff=='ALL' or diff==r.get('numericResult',r['result'])) and
                    (view!='DIFFERENCES' or r.get('numericResult',r['result']) not in ('MATCH','REVIEW_REQUIRED')
                    or (r['result']=='REVIEW_REQUIRED' and not r.get('numericResult') and r['transactionId']))]
            # 全部记录只跟已导入交易表走，函上多出来的段不进入这个页签；筛选「缺记录」时列出这些段。
            if view=='ALL' and diff!='MISSING_TRANSACTION':
                rows = [r for r in rows if r.get('transactionId')]
            if rows or (g.get('draftOnly') and diff=='ALL' and view=='PENDING_REVIEW'):
                hits.append(dict(account=acct,rows=rows))
                seg_count += len(rows)
        if hits or (not g['accounts'] and group_match and diff=='ALL' and view=='PENDING_REVIEW'):
            shown = dict(g,accounts=hits)
            if view=='ALL':
                used = {r.get('segmentId') for item in hits for r in item['rows'] if r.get('segmentId')}
                shown['segments'] = [s for s in (g.get('segments') or []) if s.get('segmentId') in used]
            filtered.append(shown)
    if not file_view:
        page = min(page,max(1,(len(filtered)+size-1)//size))
        return dict(recognitionPending=pending,page=page,pageSize=size,totalGroups=len(filtered),
                    filteredLetterCount=len({g['sourceId'] for g in filtered if g['kind']=='LETTER'}),
                    filteredSegmentCount=seg_count,filteredMissingLetterCount=miss_count,statistics=stats,
                    groups=filtered[(page-1)*size:page*size])
    # Match business rows before grouping receipts so search, totals and pagination
    # describe the same files. A virtual missing-letter group has no original file.
    files = {}
    for group in filtered:
        files.setdefault(group.get('fileKey'),[]).append(group)
    page = min(page,max(1,(len(files)+size-1)//size))
    result = []
    for members in list(files.values())[(page-1)*size:page*size]:
        if len(members)==1:
            result.append(members[0])
            continue
        # A newly uploaded empty copy must not replace an existing editable result.
        # Within equal ranks, _report already puts the latest upload first.
        main = max(members,key=lambda g:(not g.get('draftOnly'), bool(g.get('pendingAssignment')),
                                         not g.get('analysisPending')))
        result.append(dict(main,fileMembers=[g for g in members if g is not main]))
    return dict(recognitionPending=pending,page=page,pageSize=size,totalGroups=len(files),filteredLetterCount=len(files)-int(None in files),
                filteredSegmentCount=seg_count,filteredMissingLetterCount=miss_count,statistics=stats,
                groups=result)


def binding_snapshot(con, workspace, numbers=None):
    letters,accounts,segments,transactions,_ = _read(con,workspace)
    by_number = _slots(letters,accounts,segments,set(numbers) if numbers is not None else None,include_review=True)
    snapshot = {}
    for number,slots in by_number.items():
        docs = defaultdict(set)
        for m in _compare_transactions(slots,transactions[number]):
            if m.slot and m.result not in ('REVIEW_REQUIRED','MISSING_LETTER'):
                docs[m.slot['letter']['letter_id']].add((*m.slot['key'],m.tx['transaction_id'],m.fields))
        snapshot[number] = docs
    return snapshot


def rematch(con, workspace, changed_accounts, *, actor, reason, before=None, touched_letter_ids=()):
    if before is not None and changed_accounts:
        after = binding_snapshot(con,workspace,changed_accounts)
        changed = set()
        for number in changed_accounts:
            old,new = before.get(number,{}),after.get(number,{})
            changed.update(ident for ident in old.keys() | new.keys() if old.get(ident)!=new.get(ident))
        for ident in changed.difference(touched_letter_ids):
            row = con.execute('SELECT version,review_status FROM letters WHERE workspace_id=? AND letter_id=?',
                              (workspace,ident)).fetchone()
            if row:
                updated = dict(version=row['version']+1,review_status=row['review_status'])
                con.execute("UPDATE letters SET version=? WHERE workspace_id=? AND letter_id=?",
                            (updated['version'],workspace,ident))
                con.execute("""INSERT INTO wb_audits(workspace_id,actor,action,entity_id,before_json,after_json,at)
                    VALUES (?,?,?,?,?,?,?)""",(workspace,actor,'OTHER_LETTER_REMATCH',ident,json.dumps(dict(row)),
                                               json.dumps(updated),datetime.now(timezone.utc).isoformat()))
    # 函的新建、保存、复核、删除都不登记、不撤销成功台账。下次导入交易表再重判。
        return


# The ten source fields are archived, including for rejected replacements.
# Old archives are arrays; new entries wrap that same array and its binding hint.
_TRANSACTION_FIELDS = ('ordinal','bank_account','related_party_type','source_party_raw','source_party_kind',
                       'effective_date','rate_ratio','annual_rate_pct','source_rate_raw','source_rate_unit')


def _prior_rows(current, proposed):
    """Reserve prior source rows one-to-one, prioritizing unchanged values across the whole upload."""
    by_slot = defaultdict(list)
    for old in current:
        if old.slot and old.result != 'MISSING_LETTER':
            by_slot[old.slot['key']].append(old)
    reserved, used = {}, set()
    for fields in (('effective_date','annual_rate_pct'), ('effective_date',), ()):
        lookup = defaultdict(deque)
        for key, group in by_slot.items():
            for old in group:
                if old.tx['transaction_id'] not in used:
                    lookup[key,tuple(old.tx[f] for f in fields)].append(old)
        for m in proposed:
            ident = m.tx['transaction_id']
            if not m.slot or m.result == 'MISSING_LETTER' or ident in reserved:
                continue
            options = lookup[m.slot['key'],tuple(m.tx[f] for f in fields)]
            if options:
                old = options.popleft()
                reserved[ident] = old
                used.add(old.tx['transaction_id'])
    return reserved, by_slot


def _merge_transactions(con,ws,number,slots,existing,incoming,replace_keys=(),allow_keys=()):
    """Compare every incoming row independently before applying the protected replacements."""
    current = list(_compare_transactions(slots,existing))
    proposed = list(_compare_transactions(slots,incoming))
    reserved, by_slot = _prior_rows(current, proposed)
    differences, applied, archived, replaced = [], [], [], []
    adopted = set()
    discard = {m.tx['transaction_id'] for m in current if not m.slot}
    same = defaultdict(list)
    for old in current:
        same[_identity(old.tx, number)].append(old)
    matched = reviews = 0
    for m in proposed:
        tx, slot = m.tx, m.slot
        key = slot['key'] if slot else None
        values = [tx[k] for k in _TRANSACTION_FIELDS]
        archived.append((ws,tx['legacy_document_id'],tx['transaction_id'],tx['ordinal'],
                         json.dumps({'values':values,'binding':{'slot':list(key) if key else None}},
                                    ensure_ascii=False,separators=(',',':'))))
        matched += m.result in ('MATCH','MISMATCH')
        reviews += m.result=='REVIEW_REQUIRED'
        prior = reserved.get(tx['transaction_id'])
        identity = _identity(tx, number)
        if identity in replace_keys:
            # 确认覆盖只替换原先「一致」的交易；已有「不一致」保持原记录。
            # 同一关联方只换自己的「一致」。留空或换成另一种关联方时，按同一账号、同一生效日找已一致的旧行。
            same_party = same.get(identity, ())
            if identity[0] and any(old.result == 'MATCH' for old in same_party):
                olds = same_party
            else:
                olds = [old for ident, group in same.items() if ident[2] == identity[2] for old in group]
            applied.append(tx)
            for old in olds:
                if old.result != 'MATCH':
                    continue
                discard.add(old.tx['transaction_id'])
                replaced.append(old.tx)
            if slot and m.result in ('MATCH', 'MISMATCH'):
                adopted.add(slot['letter']['letter_id'])
            continue
        if m.fields and by_slot.get(key) and identity not in allow_keys:
            # An extra discrepant row cannot overwrite another incoming row or
            # erase its previous business evidence if all old rows are reserved.
            prior = prior or by_slot[key][0]
            item = dict(sourceRow=tx['ordinal'],bankAccount=number,letterId=slot['letter']['letter_id'],
                        segmentId=slot['segment']['segment_id'],sequence=slot['seq'],differentFields=list(m.fields),
                        transactionValue=_value(tx),previousValue=_value(prior.tx),previousTransactionId=prior.tx['transaction_id'],
                        previousResult=prior.result,letterValue=_value(slot['segment']),expectedEffectiveDates=list(m.dates))
            if 'effectiveDate' in m.fields:
                item['conditionCheck'] = _date_check(slot,tx,m.dates)
            differences.append(item)
            continue
        applied.append(tx)
        # 覆盖只处理同一账号、同一生效日上原来「一致」的记录。别的生效日，以及「不一致」，留在交易表核对结果里。
        same_day = prior and (prior.tx.get('effective_date') or '') == (tx.get('effective_date') or '')
        if same_day and prior.result == 'MATCH' and not (identity in allow_keys and _identity(prior.tx, number) != identity):
            discard.add(prior.tx['transaction_id'])
            replaced.append(prior.tx)
        for old in same.get(identity, ()):
            # A reimport replaces every earlier row of the same party, account and effective
            # date. A future row without a letter never holds a period for other dates.
            # 覆盖确认只撤「一致」；「不一致」不在这里删除。
            if identity in allow_keys or old.result == 'MISSING_LETTER':
                discard.add(old.tx['transaction_id'])
        if slot and m.result in ('MATCH','MISMATCH'):
            adopted.add(slot['letter']['letter_id'])
    con.executemany('INSERT INTO wb_import_rows VALUES (?,?,?,?,?)',archived)
    revoked, seen = [], set()
    for old_tx in replaced:
        if old_tx['transaction_id'] in seen:
            continue
        seen.add(old_tx['transaction_id'])
        revoked.append((old_tx.get('legacy_document_id'), old_tx['transaction_id']))
    if applied:
        con.executemany('DELETE FROM transactions WHERE workspace_id=? AND transaction_id=?',((ws,tid) for tid in discard))
        con.executemany('INSERT INTO transactions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        ((ws,t['transaction_id'],t['legacy_document_id'],1,*[t[k] for k in _TRANSACTION_FIELDS]) for t in applied))
    return matched,reviews,differences,adopted,revoked


def _identity(tx, number):
    return ((tx.get('related_party_type') or '').strip(), number, tx.get('effective_date') or '')


def _future_unconfigured(con, workspace, rows, day):
    """Future effective dates that are not a saved letter period start for that account."""
    if not day:
        return []
    letters, accounts, segments, _, _ = _read(con, workspace)
    numbers = {(row[1] or '').strip() for row in rows}
    slots = _slots(letters, accounts, segments, numbers, include_review=True)
    wanted = defaultdict(set)
    for row in rows:
        wanted[(row[1] or '').strip()].add(row[5] or '')
    configured = {}
    for number, days in wanted.items():
        origins = [s for s in slots.get(number, ()) if s.get('has_origin', True)]
        # Only a period that actually starts in force on that date counts; a start
        # superseded by a newer letter is not a configured change.
        periods = _periods_on(origins, days)
        configured[number] = {d for d in days if any(start == d for _, start in periods.get(d, ()))}
    found, seen = [], set()
    for row in rows:
        ordinal = row[0]
        account, party, start = (row[1] or '').strip(), (row[2] or '').strip(), row[5] or ''
        if not start or start <= day or start in configured.get(account, ()):
            continue
        key = (ordinal, party, account, start)
        if key in seen:
            continue
        seen.add(key)
        found.append({'row': ordinal, 'party': party, 'account': account, 'effectiveDate': start})
    found.sort(key=lambda item: item['row'])
    return found


def _pct(value):
    if isinstance(value, Decimal):
        text = format(value, 'f')
    else:
        text = '' if value is None else str(value)
    text = text.strip()
    if not text:
        return ''
    return text if text.endswith('%') else text + '%'


def _superseded_slot_keys(by_number):
    superseded = set()
    for slots in by_number.values():
        documented = [s for s in slots if s.get('has_origin')]
        if len({s['letter']['source_id'] for s in documented}) < 2:
            continue
        boundaries = {s['start'] for s in documented} | {s['end'] for s in documented if s['end']}
        periods = _periods_on(documented, boundaries)
        applicable = {s['key'] for choices in periods.values() for s, _ in choices}
        superseded.update(s['key'] for s in documented if s['key'] not in applicable)
    return superseded


def _known_accounts(letters, accounts):
    return {a['bank_account'] for letter in letters for a in accounts[letter['letter_id']]}


def _snapshot_account(account):
    return dict(accountId=account.get('account_id') or account.get('accountId') or '',
                productName=account.get('product_name') or account.get('productName') or '',
                productCode=account.get('product_code') or account.get('productCode') or '',
                bankAccount=account.get('bank_account') or account.get('bankAccount') or '',
                paymentAccount=account.get('payment_account') if 'payment_account' in account else account.get('paymentAccount') or '',
                openingBank=account.get('opening_bank') or account.get('openingBank') or '')


def _match_snapshot(match):
    slot, tx = match.slot, match.tx
    return dict(result='MATCH', letterId=slot['letter']['letter_id'], bank=slot['letter'].get('bank') or '',
                filename=slot['letter'].get('filename') or '', account=_snapshot_account(slot['account']),
                effectiveDate=tx.get('effective_date') or '', segmentStart=slot.get('start') or tx.get('effective_date') or '',
                segmentStarts=[start for start in (match.segment_starts or ()) if start],
                annualRatePct=_pct(tx.get('annual_rate_pct')).rstrip('%'),
                transactionId=tx.get('transaction_id') or '', sourceRow=tx.get('ordinal'))


def _mismatch_snapshot(match):
    """导入当时利率对不上。不进当天列表，仍留在有差异。"""
    if not match.slot:
        row = _missing_snapshot(match.tx)
        row['result'] = 'MISMATCH'
        starts = [start for start in (match.segment_starts or ()) if start]
        if starts:
            row['segmentStart'] = starts[0]
            row['segmentStarts'] = starts
        return row
    row = _match_snapshot(match)
    row['result'] = 'MISMATCH'
    row['letterRatePct'] = _pct(match.slot['segment'].get('annual_rate_pct')).rstrip('%')
    return row


def _gap_snapshot(match):
    """交易没有落到导入日及之后仍有效的利率段，记为缺记录。"""
    row = _match_snapshot(match) if match.slot else _missing_snapshot(match.tx)
    row['result'] = 'MISSING_TRANSACTION'
    if match.slot:
        row['letterRatePct'] = _pct(match.slot['segment'].get('annual_rate_pct')).rstrip('%')
    return row


def _missing_snapshot(tx):
    return dict(result='MISSING_LETTER', letterId=None, bank='', filename='',
                account=dict(accountId='', productName='', productCode='', bankAccount=tx.get('bank_account') or '',
                             paymentAccount='', openingBank=''),
                effectiveDate=tx.get('effective_date') or '', annualRatePct=_pct(tx.get('annual_rate_pct')).rstrip('%'),
                transactionId=tx.get('transaction_id') or '', sourceRow=tx.get('ordinal'))


def _current_segment_keys(letters, accounts, segments):
    slots = _slots(letters, accounts, segments, include_review=True)
    superseded = _superseded_slot_keys(slots)
    keys = set()
    for number, group in slots.items():
        for slot in group:
            if not slot.get('has_origin') or slot['key'] in superseded or not slot.get('start'):
                continue
            keys.add((number, slot['start']))
    return keys


def _latest_check_results(con, workspace):
    """同一利率段取最近一个核对日的结果。更早那天的记录不改。"""
    ordered = []
    for raw in con.execute('SELECT business_day, payload FROM wb_trade_days WHERE workspace_id=?', (workspace,)):
        day = raw[0] or ''
        if not day:
            continue
        try:
            rows = json.loads(raw[1] or '[]')
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        ordered.append((day, rows if isinstance(rows, list) else []))
    ordered.sort(key=lambda item: item[0])
    latest = {}
    for day, rows in ordered:
        for row in rows:
            if not isinstance(row, dict) or row.get('result') not in ('MATCH', 'MISMATCH'):
                continue
            account = row.get('account') if isinstance(row.get('account'), dict) else {}
            starts = row.get('segmentStarts') if isinstance(row.get('segmentStarts'), list) else []
            if not starts:
                starts = [row.get('segmentStart') or row.get('effectiveDate') or '']
            for start in starts:
                if start:
                    latest[(account.get('bankAccount') or '', start)] = row.get('result')
    return latest


def _letter_check_metrics(con, workspace, letters, accounts, segments, day=''):
    """有差异、交易表缺失按当前利率函的段，对照每段最新的核对结果。一致的段两边都不计。
    核对日之前已经结束的段不计入交易表缺失。"""
    latest = _latest_check_results(con, workspace)
    slots = _slots(letters, accounts, segments, include_review=True)
    superseded = _superseded_slot_keys(slots)
    diff = missing = 0
    seen = set()
    for number, group in slots.items():
        for slot in group:
            if not slot.get('has_origin') or slot['key'] in superseded or not slot.get('start'):
                continue
            key = (number, slot['start'])
            if key in seen:
                continue
            seen.add(key)
            result = latest.get(key)
            if result == 'MATCH':
                continue
            if result == 'MISMATCH':
                diff += 1
                continue
            if _ended_before(slot, day):
                continue
            missing += 1
    return diff, missing


def _load_trade_rows(con, workspace, day):
    row = con.execute('SELECT payload FROM wb_trade_days WHERE workspace_id=? AND business_day=?',
                      (workspace, day)).fetchone()
    if not row or not row[0]:
        return []
    try:
        data = json.loads(row[0])
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


def _store_trade_rows(con, workspace, day, rows, stamp):
    payload = json.dumps(rows, ensure_ascii=False, separators=(',', ':'))
    con.execute("""INSERT INTO wb_trade_days(workspace_id,business_day,saved_at,payload) VALUES (?,?,?,?)
                   ON CONFLICT(workspace_id,business_day) DO UPDATE SET saved_at=excluded.saved_at, payload=excluded.payload""",
                (workspace, day, stamp, payload))


def _groups_from_saved(rows):
    letters, missing = {}, []
    for row in rows:
        if not isinstance(row, dict):
            continue
        account = row.get('account') if isinstance(row.get('account'), dict) else {}
        value = dict(effectiveDate=row.get('effectiveDate') or '', annualRatePct=row.get('annualRatePct'))
        if row.get('result') == 'MISSING_LETTER':
            missing.append(dict(transactionId=row.get('transactionId'), bankAccount=account.get('bankAccount') or '',
                                productName=account.get('productName') or '', productCode=account.get('productCode') or '',
                                openingBank=account.get('openingBank') or '', paymentAccount=account.get('paymentAccount') or '',
                                transactionValue=value, result='MISSING_LETTER', differentFields=[]))
            continue
        lid = row.get('letterId') or account.get('bankAccount') or ''
        group = letters.get(lid)
        if group is None:
            group = dict(kind='LETTER', letterId=row.get('letterId'), bank=row.get('bank') or '',
                         filename=row.get('filename') or '', fileKey='day:' + str(lid), accounts=[],
                         reviewStatus='VERIFIED', draftOnly=False, segments=[])
            letters[lid] = group
        found = None
        for item in group['accounts']:
            if item['account'].get('bankAccount') == account.get('bankAccount') and item['account'].get('accountId') == account.get('accountId'):
                found = item
                break
        if found is None:
            found = dict(account=dict(account), rows=[])
            group['accounts'].append(found)
        result = row.get('result') if row.get('result') in ('MISMATCH', 'MISSING_TRANSACTION') else 'MATCH'
        letter_value = dict(effectiveDate=row.get('effectiveDate') or '',
                            annualRatePct=row.get('letterRatePct') or '') if result == 'MISMATCH' else dict(value)
        found['rows'].append(dict(result=result, differentFields=['annualRatePct'] if result == 'MISMATCH' else [],
                                   transactionId=row.get('transactionId'), transactionValue=value, letterValue=letter_value,
                                   sourceRow=row.get('sourceRow')))
    groups = list(letters.values())
    if missing:
        groups.append(dict(kind='MISSING_LETTER', label='缺失利率函', fileKey='day:missing', rows=missing,
                           distinctAccountCount=len({r['bankAccount'] for r in missing}), transactionCount=len(missing)))
    return groups


def _filter_saved_groups(groups, diff, q):
    filtered, seg_count, miss_count = [], 0, 0
    for group in groups:
        if group.get('kind') == 'MISSING_LETTER':
            if diff not in ('ALL', 'MISSING_LETTER'):
                continue
            rows = []
            for row in group.get('rows') or []:
                values = (group.get('label') or '', row.get('bankAccount') or '', row.get('productName') or '',
                          row.get('productCode') or '', row.get('openingBank') or '')
                if q and not any(q in (value or '').casefold() for value in values):
                    continue
                rows.append(row)
            if rows:
                filtered.append(dict(group, rows=rows, transactionCount=len(rows)))
                miss_count += len(rows)
            continue
        if diff not in ('ALL', 'MATCH'):
            continue
        hits = []
        for item in group.get('accounts') or []:
            account = item.get('account') or {}
            values = (group.get('bank') or '', group.get('filename') or '', account.get('productName') or '',
                      account.get('productCode') or '', account.get('bankAccount') or '', account.get('openingBank') or '')
            if q and not any(q in (value or '').casefold() for value in values):
                continue
            rows = [row for row in item.get('rows') or [] if row.get('result') == 'MATCH']
            if rows:
                hits.append(dict(item, rows=rows))
                seg_count += len(rows)
        if hits:
            filtered.append(dict(group, accounts=hits))
    return filtered, seg_count, miss_count


def _compact_day(value):
    text = str(value or '').strip()
    if len(text) == 8 and text.isdigit():
        return '%s-%s-%s' % (text[:4], text[4:6], text[6:])
    return text


def _posted_match_rows(con, workspace, day, letters, accounts):
    """登记进成功台账时是一致的，仍留在当时的导入日，不随后来的利率函重算。"""
    by_account = {}
    for letter in letters:
        for account in accounts[letter['letter_id']]:
            by_account.setdefault(account['bank_account'], (letter, account))
    rows = []
    for raw in con.execute('SELECT evidence FROM wb_posting_events WHERE workspace_id=? AND delivered=1', (workspace,)):
        try:
            value = json.loads(raw[0] or '{}')
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(value, dict) or _compact_day(value.get('business_date')) != day:
            continue
        source = value.get('source') if isinstance(value.get('source'), dict) else {}
        number = value.get('account') or ''
        found = by_account.get(number)
        if found:
            letter, account = found
            face = _snapshot_account(account)
            bank, filename, letter_id = letter.get('bank') or '', letter.get('filename') or '', letter['letter_id']
        else:
            face = dict(accountId=source.get('account_id') or '', productName=value.get('holder') or '',
                        productCode=value.get('product_code') or '', bankAccount=number, paymentAccount='',
                        openingBank=value.get('opening_bank') or '')
            bank = value.get('institution') or value.get('bank_id') or ''
            filename = source.get('filename') or ''
            letter_id = source.get('document_id')
        rate = value.get('rate')
        if isinstance(rate, str) and rate.endswith('%'):
            rate = rate[:-1]
        rows.append(dict(result='MATCH', letterId=letter_id, bank=bank, filename=filename, account=face,
                         effectiveDate=_compact_day(value.get('effective_date') or source.get('transaction_effective_date')),
                         annualRatePct='' if rate is None else str(rate),
                         transactionId=source.get('row_key') or '', sourceRow=source.get('source_row')))
    return rows


def _with_posted_matches(saved, posted):
    keys = set()
    for row in saved:
        if isinstance(row, dict) and row.get('result') == 'MATCH':
            keys.add(((row.get('account') or {}).get('bankAccount') or '', row.get('effectiveDate') or ''))
    merged = list(saved)
    for row in posted:
        key = ((row.get('account') or {}).get('bankAccount') or '', row.get('effectiveDate') or '')
        if key in keys:
            continue
        keys.add(key)
        merged.append(row)
    return merged


def _snapshot_rows_for_transactions(letters, accounts, segments, day_transactions):
    numbers = set(day_transactions)
    slots = _slots(letters, accounts, segments, numbers, include_review=True)
    known = _known_accounts(letters, accounts)
    rows = []
    for number, txs in day_transactions.items():
        if number not in known:
            rows.extend(_missing_snapshot(tx) for tx in txs)
            continue
        for match in _compare_transactions(slots.get(number, []), txs):
            if match.result == 'MATCH' and match.slot:
                rows.append(_match_snapshot(match))
            elif match.result == 'MISMATCH' and match.slot:
                rows.append(_mismatch_snapshot(match))
            elif match.result == 'MISSING_LETTER':
                rows.append(_missing_snapshot(match.tx))
    return rows


def _transactions_by_day(transactions):
    by_day = defaultdict(lambda: defaultdict(list))
    for number, txs in transactions.items():
        for tx in txs:
            tx_day = tx.get('business_day') or ''
            if tx_day:
                by_day[tx_day][number].append(tx)
    return by_day


def _ensure_trade_days(con, workspace, stamp):
    have = {row[0] for row in con.execute('SELECT business_day FROM wb_trade_days WHERE workspace_id=?', (workspace,))}
    days = [row[0] for row in con.execute(
        "SELECT DISTINCT business_day FROM wb_transaction_batches WHERE workspace_id=? AND business_day!=''", (workspace,))]
    missing = [day for day in days if day not in have]
    if not missing:
        if not have:
            _store_trade_rows(con, workspace, '', [], stamp)
        return
    letters, accounts, segments, transactions, _ = _read(con, workspace)
    by_day = _transactions_by_day(transactions)
    for day in missing:
        rows = _with_posted_matches(
            _snapshot_rows_for_transactions(letters, accounts, segments, by_day.get(day, {})),
            _posted_match_rows(con, workspace, day, letters, accounts))
        _store_trade_rows(con, workspace, day, rows, stamp)


def _letter_ready_for_import(letter):
    """未确认的函不参与导入。确认后，下一次导入才按这封函核对。"""
    if letter.get('review_status') in ('VERIFIED', 'NOT_REQUIRED'):
        return True
    if letter.get('review_policy') in ('MANUAL', 'NATIVE_TEXT'):
        return False
    return True


def _accounts_with_prior_match(con, workspace, day):
    """这个导入日及更早留下的结果里，账号是否已经有过一致。"""
    found = set()
    for raw in con.execute('SELECT business_day, payload FROM wb_trade_days WHERE workspace_id=?', (workspace,)):
        business_day = raw[0] or ''
        if not business_day or (day and business_day > day):
            continue
        try:
            rows = json.loads(raw[1] or '[]')
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get('result') != 'MATCH':
                continue
            account = row.get('account') if isinstance(row.get('account'), dict) else {}
            number = account.get('bankAccount') or ''
            if number:
                found.add(number)
    return found


def _covering_slot(slots, day):
    found = [slot for slot in slots if _slot_covers(slot, day)]
    if not found:
        return None
    newest = _newest_slots(found)
    return newest[0] if newest else found[0]


def _days_inclusive(start, end):
    cur = date.fromisoformat(start)
    last = date.fromisoformat(end)
    while cur <= last:
        yield cur.isoformat()
        cur = date.fromordinal(cur.toordinal() + 1)


def _same_rate(tx, slot):
    try:
        return Decimal(tx.get('annual_rate_pct')) == slot['rate']
    except (InvalidOperation, TypeError, ValueError):
        return False


def _ended_before(slot, import_day):
    """这段在导入日之前已经结束。仍盖住导入日的段不算结束，即使起始日更早。"""
    end = slot.get('end')
    return bool(import_day and end and end <= import_day)


def _valid_slots(slots, import_day):
    """导入日前已结束的利率段不参与。导入日还落在里面的段要参与。"""
    return [slot for slot in slots
            if slot.get('has_origin') and slot.get('start') and import_day and not _ended_before(slot, import_day)]


def _judge_point(tx, valid):
    """只看这笔生效时间是否落到利率段，并且利率相等。"""
    slot = _covering_slot(valid, tx.get('effective_date') or '')
    if slot is None:
        return 'MISSING_TRANSACTION', None, ()
    if not _same_rate(tx, slot):
        return 'MISMATCH', slot, (slot,)
    return 'MATCH', slot, (slot,)


def _judge_span(tx, slots, import_day, actual):
    """导入日到生效日，每一天的利率都要等于这笔生效时间上的利率。对上的只记生效时间落上的那一段。"""
    covered = []
    for day in _days_inclusive(import_day, actual):
        slot = _covering_slot(slots, day)
        if slot is None:
            return 'MISSING_TRANSACTION', None, ()
        covered.append(slot)
    for slot in covered:
        if not _same_rate(tx, slot):
            return 'MISMATCH', slot, (slot,)
    return 'MATCH', covered[-1], (covered[-1],)


def _ledger_import_action(results):
    """用交易表这次的核对结果决定台账。一致才登记。
    不一致、缺记录、缺失利率函不进成功台账，也不撤掉以前已经登记的台账。
    同一批里的一致仍登记。"""
    results = list(results)
    if any(item == 'MATCH' for item in results):
        return 'post'
    return 'leave'


def _can_post_match(slot, tx):
    if not slot:
        return False
    manual = slot.get('manual')
    if manual and slot['letter'].get('manual_open_tasks'):
        return False
    partial = slot.get('native_subset')
    origin = tx.get('origin') or 'workbench'
    if origin not in ('legacy', 'workbench'):
        return False
    if not (manual or partial or slot['letter'].get('posting_eligible')):
        return False
    if slot['letter'].get('review_policy') == 'MANUAL' and slot['letter'].get('review_status') != 'VERIFIED':
        return False
    return True


def _account_transactions(con, workspace, numbers):
    found = defaultdict(list)
    wanted = [number for number in numbers if number]
    if not wanted:
        return found
    marks = ','.join('?' for _ in wanted)
    for row in con.execute(
            """SELECT t.*,b.business_day,b.created_at,b.filename,b.origin
               FROM transactions t LEFT JOIN wb_transaction_batches b
                 ON t.workspace_id=b.workspace_id AND b.batch_id=t.legacy_document_id
               WHERE t.workspace_id=? AND t.bank_account IN (%s)""" % marks,
            (workspace, *wanted)):
        found[row['bank_account']].append(dict(row))
    return found


def _revoke_account_postings(con, workspace, numbers):
    """这些账号不再出现在成功台账里。同一天、不同天已经登记的都去掉。"""
    wanted = {item.strip() for item in numbers if isinstance(item, str) and item.strip()}
    if not wanted:
        return
    stale = []
    for batch, tid, evidence in con.execute(
            'SELECT batch_id,transaction_id,evidence FROM wb_posting_events WHERE workspace_id=?',
            (workspace,)):
        try:
            value = json.loads(evidence)
        except (TypeError, ValueError):
            continue
        if (value.get('account') or '').strip() in wanted:
            stale.append((batch, tid))
    if stale:
        postings.revoke(con, workspace, stale)


def _sync_import_ledger(con, workspace, actor, matches, mismatches, gaps, missing):
    """按本批次的核对结果登记或撤掉。这次的一致只看本批次是否盖住利率段。
    不同导入日都是一致时，不删更早的记录，导出台账取最新维护日。"""
    checked = defaultdict(dict)
    landed = {}
    for match in matches:
        key = (match.tx.get('bank_account') or '', match.tx.get('effective_date') or '')
        checked[key[0]][key[1]] = 'MATCH'
        landed[key] = match.slot
    for match in mismatches:
        key = (match.tx.get('bank_account') or '', match.tx.get('effective_date') or '')
        checked[key[0]][key[1]] = 'MISMATCH'
    for match in gaps:
        key = (match.tx.get('bank_account') or '', match.tx.get('effective_date') or '')
        checked[key[0]][key[1]] = 'MISSING_TRANSACTION'
    for tx in missing:
        key = (tx.get('bank_account') or '', tx.get('effective_date') or '')
        checked[key[0]][key[1]] = 'MISSING_LETTER'
    stored = _account_transactions(con, workspace, set(checked))
    hide = set()
    posting = []
    for number, results in checked.items():
        if not number:
            continue
        action = _ledger_import_action(results.values())
        if action == 'hide':
            hide.add(number)
            continue
        if action != 'post':
            continue
        rows = []
        for tx in stored.get(number, []):
            effective = tx.get('effective_date') or ''
            if results.get(effective) != 'MATCH':
                continue
            slot = landed.get((number, effective))
            if not _can_post_match(slot, tx):
                rows = None
                break
            rows.append((slot, tx))
        if rows:
            posting.append(rows)
    if hide:
        _revoke_account_postings(con, workspace, hide)
    for rows in posting:
        for slot, tx in rows:
            postings.freeze(con, workspace, slot, tx, actor, 'import')


def _judge_account_rows(txs, slots, import_day, prior_match):
    """本批次的利率段只看这批交易盖没盖住。不拿历史核对结果把这次的一致改成不一致。
    有一笔生效日等于导入日，就各看各的生效日。
    生效日全部晚于导入日时，才看这个账号以前有没有过一致，或是否已有手工台账。都没有就记不一致；有一份，才从导入日对到最早那笔生效日。"""
    dates = [tx.get('effective_date') or '' for tx in txs]
    valid = _valid_slots(slots, import_day)
    if any(day == import_day for day in dates if day and import_day):
        return [_judge_point(tx, valid) for tx in txs]
    if dates and import_day and all(day > import_day for day in dates):
        earliest = min(txs, key=lambda tx: ((tx.get('effective_date') or ''), tx.get('ordinal') or 0))
        judged = []
        for tx in txs:
            if tx is earliest:
                judged.append(_judge_span(tx, valid, import_day, tx.get('effective_date') or ''))
            else:
                judged.append(_judge_point(tx, valid))
        if not prior_match:
            return [('FUTURE_FIRST', slot, used) for _status, slot, used in judged]
        return judged
    documented = [slot for slot in slots if slot.get('has_origin')]
    judged = []
    for tx in txs:
        actual = tx.get('effective_date') or ''
        compared = list(_compare_transactions(documented, [tx]))
        if not compared:
            judged.append(('DATE_OUTSIDE_PERIOD', None, ()))
            continue
        slot = compared[0].slot
        judged.append((compared[0].result, slot, (slot,) if slot else ()))
    return judged


def _classify_import(letters, accounts, segments, incoming, prior_matched=()):
    """本次交易表对照已可使用的利率函。未复核通过的函不参与；已有核对日的结果不在这里改。"""
    ready = [letter for letter in letters if _letter_ready_for_import(letter)]
    numbers = set(incoming)
    slots = _slots(ready, accounts, segments, numbers, include_review=True)
    known = _known_accounts(ready, accounts)
    superseded = _superseded_slot_keys(slots)
    prior_matched = set(prior_matched or ())
    failures, matches, missing, mismatches, gaps, withheld = [], [], [], [], [], []
    for number, txs in incoming.items():
        if number not in known:
            missing.extend(txs)
            continue
        import_day = next((tx.get('business_day') or '' for tx in txs if tx.get('business_day')), '')
        bound = set()
        failed_rows = set()
        judged_rows = _judge_account_rows(txs, slots.get(number, []), import_day, number in prior_matched)
        staged = []
        for tx, (status, slot, used) in zip(txs, judged_rows):
            starts = tuple(item.get('start') or '' for item in used if item and item.get('start'))
            if status in ('MATCH', 'MISMATCH', 'MISSING_TRANSACTION', 'MISSING_LETTER', 'FUTURE_FIRST'):
                staged.append((tx, status, slot, used, starts))
                if status in ('MATCH', 'MISMATCH', 'FUTURE_FIRST') and slot:
                    for item in used:
                        if item:
                            bound.add(item['key'])
                continue
            label = '生效日不在函载范围' if status == 'DATE_OUTSIDE_PERIOD' else '这笔未能核对'
            failed_rows.add(tx.get('ordinal'))
            failures.append(dict(kind=status, account=number, sourceRow=tx.get('ordinal'),
                                  relatedPartyType=(tx.get('related_party_type') or '').strip(),
                                  effectiveDate=tx.get('effective_date') or '',
                                  reason=label, letterRate='', transactionRate=_pct(tx.get('annual_rate_pct')),
                                  note='未进入当天结果',
                                  message='%s：账号 %s，生效日 %s，交易利率 %s，未进入当天结果' % (
                                      label, number, tx.get('effective_date') or '', _pct(tx.get('annual_rate_pct')))))
        missing_slots = []
        for slot in slots.get(number, []):
            if not slot.get('has_origin') or slot['key'] in superseded or slot['key'] in bound:
                continue
            if not slot['account'].get('product_code'):
                continue
            if _ended_before(slot, import_day):
                continue
            missing_slots.append(slot)
        shown = [tx for tx in txs if tx.get('ordinal') not in failed_rows]
        actionable = [item for item in staged if item[0].get('ordinal') not in failed_rows]
        missed_segment = any(item[1] == 'MISSING_TRANSACTION' for item in actionable)
        rate_off = any(item[1] in ('MISMATCH', 'FUTURE_FIRST') for item in actionable)
        together = bool(actionable) and all(item[1] == 'MATCH' for item in actionable) and not missing_slots
        if missed_segment or rate_off:
            for tx, status, slot, used, starts in staged:
                if status == 'MISSING_LETTER':
                    missing.append(tx)
                    continue
                if slot and status in ('MATCH', 'MISMATCH', 'FUTURE_FIRST'):
                    bad = (slot.get('start'),) if slot.get('start') else ()
                    note = _FUTURE_FIRST_NOTE if status == 'FUTURE_FIRST' else ''
                    mismatches.append(_Comparison(tx, 'MISMATCH', slot, segment_starts=bad, note=note))
                    continue
                note = _FUTURE_FIRST_NOTE if status == 'FUTURE_FIRST' else ''
                mismatches.append(_Comparison(tx, 'MISMATCH', None, note=note))
        else:
            for tx, status, slot, used, starts in staged:
                if status == 'MATCH' and not together:
                    gaps.append(_Comparison(tx, 'MISSING_TRANSACTION', None))
                    continue
                if status == 'MATCH' and slot:
                    matches.append(_Comparison(tx, 'MATCH', slot, segment_starts=starts))
                    continue
                if status == 'MISSING_LETTER':
                    missing.append(tx)
        for slot in missing_slots:
            rate = _pct(slot['segment'].get('annual_rate_pct'))
            note = '该账号缺乏利率函%s的利率段对应交易数据' % rate
            rows = shown or [None]
            for tx in rows:
                failures.append(dict(kind='MISSING_SEGMENT', account=number,
                                      sourceRow=None if tx is None else tx.get('ordinal'),
                                      relatedPartyType='' if tx is None else (tx.get('related_party_type') or '').strip(),
                                      effectiveDate='' if tx is None else (tx.get('effective_date') or ''),
                                      reason='缺少利率段', letterRate=rate,
                                      transactionRate='' if tx is None else _pct(tx.get('annual_rate_pct')),
                                      note=note,
                                      message='缺少利率段：账号 %s，%s' % (number, note)))
    failures.sort(key=lambda item: ((item.get('sourceRow') is None), item.get('sourceRow') or 0, item.get('account') or ''))
    return failures, matches, missing, mismatches, gaps, withheld


def _comparison_segments(match):
    starts = [start for start in (match.segment_starts or ()) if start]
    if not starts and match.slot and match.slot.get('start'):
        starts = [match.slot.get('start')]
    return starts


def _row_segment_starts(row):
    starts = row.get('segmentStarts') if isinstance(row.get('segmentStarts'), list) else []
    if not starts:
        start = row.get('segmentStart') or ''
        starts = [start] if start else []
    return [start for start in starts if start]


_FUTURE_FIRST_NOTE = '该账号首次导入，生效时间全部晚于导入日，且此前没有一致核对或手工台账'


def _mismatch_notices(mismatches):
    """利率对不上的交易，导入时和缺少利率段一样弹出提醒。文件仍按不一致保存。"""
    notices = []
    for match in mismatches:
        tx = match.tx
        letter_rate = ''
        if match.slot and match.slot.get('segment'):
            letter_rate = _pct(match.slot['segment'].get('annual_rate_pct'))
        trade_rate = _pct(tx.get('annual_rate_pct'))
        if (match.note or '').strip():
            note = match.note.strip()
        elif letter_rate:
            note = '核对结果不一致：交易利率 %s，利率函 %s' % (trade_rate, letter_rate)
        else:
            note = '核对结果不一致'
        notices.append(dict(kind='MISMATCH', account=tx.get('bank_account') or '', sourceRow=tx.get('ordinal'),
                            relatedPartyType=(tx.get('related_party_type') or '').strip(),
                            effectiveDate=tx.get('effective_date') or '', reason='不一致', letterRate=letter_rate,
                            transactionRate=trade_rate, note=note, message=note))
    return notices


def _merge_failure_notes(failures):
    """同一笔交易上的不一致、缺少利率段并成一行。原因仍用原来的句子。"""
    grouped = {}
    for item in failures:
        row = item.get('sourceRow')
        if item.get('kind') in ('MISMATCH', 'MISSING_SEGMENT') and row is not None:
            grouped.setdefault((item.get('account') or '', row), []).append(item)
    seen = set()
    merged = []
    for item in failures:
        row = item.get('sourceRow')
        if item.get('kind') not in ('MISMATCH', 'MISSING_SEGMENT') or row is None:
            merged.append(item)
            continue
        key = (item.get('account') or '', row)
        if key in seen:
            continue
        seen.add(key)
        items = grouped[key]
        if len(items) == 1:
            merged.append(item)
            continue
        own = [entry for entry in items if entry.get('kind') == 'MISMATCH']
        gaps = [entry for entry in items if entry.get('kind') == 'MISSING_SEGMENT']
        notes = []
        for entry in own + gaps:
            note = (entry.get('note') or '').strip().rstrip('。')
            if note and note not in notes:
                notes.append(note)
        base = dict(own[0] if own else gaps[0])
        text = '。'.join(notes)
        if text:
            text += '。'
        base['note'] = text
        base['message'] = text
        merged.append(base)
    return merged


_REVIEW_LABEL = {
    'MATCH': '一致',
    'MISMATCH': '不一致',
    'MISSING_TRANSACTION': '缺记录',
    'MISSING_LETTER': '缺失利率函',
    'DATE_OUTSIDE_PERIOD': '日期不在函载范围',
    'SEGMENT_RECOGNITION_ERROR': '利率段识别异常',
}


def _review_letter_faces(letters, accounts):
    """账号对应的已确认利率函。同一账号多封函时，保留先读到的那封。"""
    faces = {}
    for letter in letters:
        if not _letter_ready_for_import(letter):
            continue
        for account in accounts[letter['letter_id']]:
            number = (account.get('bank_account') or '').strip()
            if not number or number in faces:
                continue
            faces[number] = ((letter.get('bank') or '').strip(), (account.get('product_code') or '').strip())
    return faces


def _review_letter_face(slot, number, faces):
    if slot:
        account = slot.get('account') or {}
        letter = slot.get('letter') or {}
        return (letter.get('bank') or '').strip(), (account.get('product_code') or '').strip()
    return faces.get(number, ('', ''))


def _review_item(tx, result, note, bank='', product_code=''):
    return dict(sourceRow=tx.get('ordinal'), relatedPartyType=(tx.get('related_party_type') or '').strip(),
                account=tx.get('bank_account') or '', transactionRate=_pct(tx.get('annual_rate_pct')),
                effectiveDate=tx.get('effective_date') or '', bank=bank or '', productCode=product_code or '',
                result=result, resultLabel=_REVIEW_LABEL.get(result, result), note=note or '')


def _review_rows(matches, mismatches, gaps, missing, failures, letters=(), accounts=None):
    """每笔导入明细的检查情况。不一致、缺记录用来决定要不要先确认。"""
    notes = {}
    for item in failures:
        key = (item.get('account') or '', item.get('sourceRow'))
        text = (item.get('note') or '').strip()
        if text and not notes.get(key):
            notes[key] = text
    faces = _review_letter_faces(letters, accounts or {})
    rows, seen = [], set()

    def add(tx, result, slot=None):
        key = (tx.get('bank_account') or '', tx.get('ordinal'))
        if key in seen and key[1] is not None:
            return
        seen.add(key)
        note = notes.get(key, '') if result in ('MISMATCH', 'MISSING_TRANSACTION') else ''
        bank, product_code = ('', '') if result == 'MISSING_LETTER' else _review_letter_face(slot, key[0], faces)
        rows.append(_review_item(tx, result, note, bank, product_code))

    for match in matches:
        add(match.tx, 'MATCH', match.slot)
    for match in mismatches:
        add(match.tx, 'MISMATCH', match.slot)
    for match in gaps:
        add(match.tx, 'MISSING_TRANSACTION', match.slot)
    for tx in missing:
        add(tx, 'MISSING_LETTER')
    for item in failures:
        key = (item.get('account') or '', item.get('sourceRow'))
        if key in seen:
            continue
        seen.add(key)
        kind = item.get('kind') or ''
        bank, product_code = faces.get(item.get('account') or '', ('', ''))
        rows.append(dict(sourceRow=item.get('sourceRow'), relatedPartyType=(item.get('relatedPartyType') or '').strip(),
                         account=item.get('account') or '', transactionRate=item.get('transactionRate') or '',
                         effectiveDate=item.get('effectiveDate') or '', bank=bank, productCode=product_code, result=kind,
                         resultLabel=_REVIEW_LABEL.get(kind, item.get('reason') or '未核对'),
                         note=item.get('note') or ''))
    rows.sort(key=lambda item: ((item.get('sourceRow') is None), item.get('sourceRow') or 0, item.get('account') or ''))
    return rows


def _collapse_same_batch(matches, mismatches, gaps):
    """同一批导入里，一个利率段只留生效时间最晚的一笔。"""
    buckets = defaultdict(list)
    loose = {'MATCH': [], 'MISMATCH': [], 'GAP': []}

    def add(kind, match):
        account = match.tx.get('bank_account') or ''
        starts = _comparison_segments(match)
        if not account or not starts:
            loose[kind].append(match)
            return
        buckets[(account, starts[0])].append((
            match.tx.get('effective_date') or '', match.tx.get('ordinal') or 0, kind, match))

    for match in matches:
        add('MATCH', match)
    for match in mismatches:
        add('MISMATCH', match)
    for match in gaps:
        add('GAP', match)
    chosen = {'MATCH': list(loose['MATCH']), 'MISMATCH': list(loose['MISMATCH']), 'GAP': list(loose['GAP'])}
    for group in buckets.values():
        group.sort(key=lambda item: (item[0], item[1]))
        chosen[group[-1][2]].append(group[-1][3])
    return chosen['MATCH'], chosen['MISMATCH'], chosen['GAP']


def _incoming_segments(matches, mismatches, gaps):
    found = set()
    for match in list(matches) + list(mismatches) + list(gaps):
        account = match.tx.get('bank_account') or ''
        for start in _comparison_segments(match):
            if account and start:
                found.add((account, start))
    return found


def _batch_marks(con, workspace):
    marks = {}
    for tid, batch, at in con.execute(
            '''SELECT t.transaction_id, t.legacy_document_id, b.created_at
               FROM transactions t JOIN wb_transaction_batches b
                 ON b.workspace_id=t.workspace_id AND b.batch_id=t.legacy_document_id
               WHERE t.workspace_id=?''', (workspace,)):
        marks[tid] = (batch or '', at or '')
    return marks


def _collapse_missing_letters(rows, marks):
    """同一账号的缺失利率函只留最新一次导入。这一次里的多笔都保留。"""
    groups = defaultdict(list)
    other = []
    for index, row in enumerate(rows):
        if isinstance(row, dict) and row.get('result') == 'MISSING_LETTER':
            account = ((row.get('account') or {}).get('bankAccount') or '')
            groups[account].append((index, row))
            continue
        other.append((index, row))
    chosen = list(other)
    for group in groups.values():
        by_batch = defaultdict(list)
        for index, row in group:
            batch, at = marks.get(row.get('transactionId') or '', ('', ''))
            by_batch[batch].append((at, index, row))
        latest_at = ''
        latest_batch = ''
        for batch, items in by_batch.items():
            at = max(item[0] for item in items)
            if at >= latest_at:
                latest_at = at
                latest_batch = batch
        for at, index, row in by_batch[latest_batch]:
            chosen.append((index, row))
    chosen.sort(key=lambda item: item[0])
    return [row for _index, row in chosen]


def _collapse_saved_segment_rows(con, workspace, rows):
    """同一天里一个利率段只留一笔。同一批取最晚生效时间，不同批取最后一次导入。"""
    marks = _batch_marks(con, workspace)
    rows = _collapse_missing_letters(rows, marks)
    groups = defaultdict(list)
    loose = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        account = ((row.get('account') or {}).get('bankAccount') or '')
        starts = _row_segment_starts(row)
        if not account or not starts:
            loose.append((index, row))
            continue
        groups[(account, starts[0])].append((index, row))
    chosen = list(loose)
    for group in groups.values():
        if len(group) == 1:
            chosen.append(group[0])
            continue
        by_batch = {}
        for index, row in group:
            batch, at = marks.get(row.get('transactionId') or '', ('', ''))
            effective = row.get('effectiveDate') or ''
            current = by_batch.get(batch)
            if current is None or effective > current[0]:
                by_batch[batch] = (effective, at, index, row)
        winner = None
        for _batch, (effective, at, index, row) in by_batch.items():
            if winner is None or at > winner[0] or (at == winner[0] and effective > winner[1]):
                winner = (at, effective, index, row)
        chosen.append((winner[2], winner[3]))
    chosen.sort(key=lambda item: item[0])
    return [row for _index, row in chosen]


def _merge_saved_rows(existing, matches, missing, mismatches=(), gaps=(), withheld=()):
    match_keys = {(m.tx.get('bank_account') or '', m.tx.get('effective_date') or '') for m in matches}
    mismatch_keys = {(m.tx.get('bank_account') or '', m.tx.get('effective_date') or '') for m in mismatches} - match_keys
    gap_keys = {(m.tx.get('bank_account') or '', m.tx.get('effective_date') or '') for m in gaps}
    withheld_keys = {(tx.get('bank_account') or '', tx.get('effective_date') or '') for tx in withheld}
    replace_keys = match_keys | mismatch_keys | gap_keys | withheld_keys
    incoming_segments = _incoming_segments(matches, mismatches, gaps)
    imported_accounts = {tx.get('bank_account') or '' for tx in missing}
    for match in list(matches) + list(mismatches) + list(gaps):
        number = match.tx.get('bank_account') or ''
        if number:
            imported_accounts.add(number)
    imported_accounts.discard('')
    judged_accounts = imported_accounts - {tx.get('bank_account') or '' for tx in missing}
    missing_only = {tx.get('bank_account') or '' for tx in missing} - judged_accounts
    missing_only.discard('')
    kept = []
    for row in existing:
        if not isinstance(row, dict):
            continue
        account = (row.get('account') or {}).get('bankAccount') or ''
        key = (account, row.get('effectiveDate') or '')
        if account in missing_only:
            continue
        if any((account, start) in incoming_segments for start in _row_segment_starts(row)):
            continue
        if row.get('result') in ('MATCH', 'MISMATCH', 'MISSING_TRANSACTION') and key in replace_keys:
            continue
        if row.get('result') == 'MISSING_LETTER' and account in imported_accounts:
            continue
        kept.append(row)
    kept.extend(_match_snapshot(match) for match in matches)
    kept.extend(_mismatch_snapshot(match) for match in mismatches
                if (match.tx.get('bank_account') or '', match.tx.get('effective_date') or '') in mismatch_keys)
    kept.extend(_gap_snapshot(match) for match in gaps)
    kept.extend(_missing_snapshot(tx) for tx in missing)
    return kept


def _reject_past_effective(parsed, today):
    """生效时间早于当前日期时，整份交易表不导入。"""
    early = [(row[0], row[5]) for row in parsed if row[5] and today and row[5] < today]
    if not early:
        return
    shown = '、'.join('第%s行 %s' % (ordinal, start.replace('-', '')) for ordinal, start in early[:8])
    tail = '' if len(early) <= 8 else '，另有 %s 行' % (len(early) - 8)
    raise WorkbenchError(422, 'EFFECTIVE_BEFORE_TODAY',
                         '生效时间不能早于当前日期 %s。%s%s。' % (today.replace('-', ''), shown, tail))


def import_transactions(store, filename, raw, key, actor, *, now=None, replace_matched=None, ack_future=False, ack_partial=False, operations=None):
    filename = clean_filename(filename)
    stamp = now if isinstance(now,str) else (now or datetime.now(timezone.utc)).isoformat()
    day = _iso_day(business_day(stamp))
    digest = sha256(raw).hexdigest()
    request = {'filename':filename,'sha256':digest,'replaceMatched':replace_matched,'ackPartial':bool(ack_partial)}
    if ack_future:
        request['ackFuture'] = True
    with store.connection(write=True) as con:
        previous = store.replayed(con, 'importTransactions', key, request)
        if previous is not None:
            result = previous
        else:
            parsed = parse_file(raw, filename)
            _reject_past_effective(parsed, day)
        def write():
            # 同一利率段只留一笔交易。后一天导入一致只记后一天，不改前一天。
            letters, accounts, segments, _, _ = _read(con, store.workspace)
            batch = uuid4().hex
            incoming = defaultdict(list)
            for row in parsed:
                tx = dict(zip(_TRANSACTION_FIELDS, row, strict=True), transaction_id=uuid4().hex,
                          legacy_document_id=batch, business_day=day)
                incoming[tx['bank_account']].append(tx)
            prior = _accounts_with_prior_match(con, store.workspace, day)
            prior.update(manual_ledger.accounts_on(con, store.workspace, day))
            failures, matches, missing, mismatches, gaps, withheld = _classify_import(
                letters, accounts, segments, incoming, prior)
            matches, mismatches, gaps = _collapse_same_batch(matches, mismatches, gaps)
            failures.extend(_mismatch_notices(mismatches))
            failures = _merge_failure_notes(failures)
            failures.sort(key=lambda item: ((item.get('sourceRow') is None), item.get('sourceRow') or 0, item.get('account') or ''))
            # 账号里有不一致或缺记录时先给用户看检查情况，确认前不写入。
            if (mismatches or gaps) and not ack_partial:
                checks = _review_rows(matches, mismatches, gaps, missing, failures, letters, accounts)
                return dict(needsPartialConfirm=True, needsConfirm=False, filename=filename, businessDay=day,
                            importedRows=len(parsed), appliedRows=0, matchedRows=len(matches),
                            missingLetterRows=len(missing), mismatchRows=len(mismatches),
                            missingTransactionRows=len(gaps), checks=checks, failures=[], failedRows=0,
                            retainedRows=0, retainedDifferences=[])
            skipped_mismatch, skipped_gap = len(mismatches), len(gaps)
            # 不一致、缺记录只计入导入记录，不写入当天核对结果。
            # 不一致、缺记录、缺失利率函都不进成功台账，也不撤掉以前的台账。
            if ack_partial:
                mismatches, gaps = [], []
                failures = [item for item in failures if item.get('kind') not in ('MISMATCH', 'MISSING_SEGMENT')]
            _ensure_trade_days(con, store.workspace, stamp)
            applied = ([match.tx for match in matches] + [match.tx for match in mismatches]
                       + [match.tx for match in gaps] + list(missing))
            match_keys = {(match.tx.get('bank_account') or '', match.tx.get('effective_date') or '') for match in matches}
            withheld_keys = {(tx.get('bank_account') or '', tx.get('effective_date') or '') for tx in withheld}
            segment_keys = match_keys | withheld_keys | {(match.tx.get('bank_account') or '', match.tx.get('effective_date') or '')
                                          for match in list(mismatches) + list(gaps)}
            missing_keys = {(tx.get('bank_account') or '', tx.get('effective_date') or '') for tx in missing}
            covered = _incoming_segments(matches, mismatches, gaps)
            imported_accounts = {tx.get('bank_account') or '' for tx in missing}
            for match in list(matches) + list(mismatches) + list(gaps):
                number = match.tx.get('bank_account') or ''
                if number:
                    imported_accounts.add(number)
            imported_accounts.discard('')
            same_day_drop = set()
            for row in _load_trade_rows(con, store.workspace, day):
                account = ((row.get('account') or {}).get('bankAccount') or '')
                if row.get('result') == 'MISSING_LETTER' and account in imported_accounts:
                    same_day_drop.add((account, row.get('effectiveDate') or ''))
                for start in _row_segment_starts(row):
                    if (account, start) in covered:
                        same_day_drop.add((account, row.get('effectiveDate') or ''))
            same_day_drop -= segment_keys
            revoked = []
            if segment_keys or missing_keys or same_day_drop:
                old_rows = con.execute("""SELECT t.transaction_id, t.legacy_document_id, t.bank_account, t.effective_date, b.business_day
                        FROM transactions t JOIN wb_transaction_batches b
                        ON b.workspace_id=t.workspace_id AND b.batch_id=t.legacy_document_id
                        WHERE t.workspace_id=?""", (store.workspace,)).fetchall()
                for old in old_rows:
                    key = (old['bank_account'], old['effective_date'])
                    same_day = old['business_day'] == day
                    if key in segment_keys or (same_day and (key in missing_keys or key in same_day_drop)):
                        con.execute('DELETE FROM transactions WHERE workspace_id=? AND transaction_id=?',
                                    (store.workspace, old['transaction_id']))
                        # 同一天被新的一致盖掉，才撤掉这一笔旧台账。只换成缺失利率函时不撤。
                        if same_day and (key in segment_keys or key in same_day_drop):
                            revoked.append((old['legacy_document_id'], old['transaction_id']))
            ids = {match.slot['letter']['letter_id'] for match in matches if match.slot}
            if applied:
                con.execute('INSERT INTO wb_transaction_batches VALUES (?,?,?,?,?,?)',
                            (store.workspace, batch, day, stamp, filename, 'workbench'))
                con.execute('INSERT INTO wb_import_files VALUES (?,?,?,?)', (store.workspace, batch, digest, raw))
                con.executemany('INSERT INTO transactions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                ((store.workspace, tx['transaction_id'], tx['legacy_document_id'], 1,
                                  *[tx[k] for k in _TRANSACTION_FIELDS]) for tx in applied))
                for ident in ids:
                    old = con.execute('SELECT version,review_status FROM letters WHERE workspace_id=? AND letter_id=?',
                                      (store.workspace, ident)).fetchone()
                    if not old:
                        continue
                    con.execute('UPDATE letters SET version=version+1 WHERE workspace_id=? AND letter_id=?',
                                (store.workspace, ident))
                    store.audit(con, actor, 'IMPORT_REMATCH', ident, dict(old),
                                dict(version=old['version']+1, review_status=old['review_status'], batch=batch))
                _sync_import_ledger(con, store.workspace, actor, matches, mismatches, gaps, missing)
            if revoked:
                postings.revoke(con, store.workspace, revoked)
            saved = _merge_saved_rows(_load_trade_rows(con, store.workspace, day), matches, missing, mismatches, gaps, withheld)
            saved = _collapse_saved_segment_rows(con, store.workspace, saved)
            _store_trade_rows(con, store.workspace, day, saved, stamp)
            con.execute("""INSERT INTO wb_import_log(workspace_id,import_id,at,actor,filename,business_day,read_rows,applied_rows,failed_rows,match_rows,missing_letter_rows,mismatch_rows,gap_rows)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (store.workspace, batch, stamp, actor or '', filename, day, len(parsed), len(applied), len(failures),
                         len(matches), len(missing), skipped_mismatch, skipped_gap))
            _, stats, _ = _report(con, store.workspace, file_view=True)
            diff_count, missing_count = _letter_check_metrics(con, store.workspace, letters, accounts, segments, day)
            stats = dict(stats, mismatchSegmentCount=diff_count, missingTransactionCount=missing_count)
            return dict(needsConfirm=False, needsPartialConfirm=False, importId=batch if applied else None, filename=filename, businessDay=day,
                        importedRows=len(parsed), appliedRows=len(applied), matchedRows=len(matches),
                        missingLetterRows=len(missing), mismatchRows=skipped_mismatch, missingTransactionRows=skipped_gap,
                        skippedMismatchRows=skipped_mismatch if ack_partial else 0,
                        skippedGapRows=skipped_gap if ack_partial else 0,
                        reviewRequiredRows=0, missingAccountRows=len(missing), unmatchedRows=0,
                        retainedRows=0, retainedDifferences=[], failures=failures, failedRows=len(failures),
                        statistics=stats)
        result = store.idempotent(con,'importTransactions',key,request,write)
    # 核对结果和撤台账记在同一笔工作台事务里。提交成功后才同步到台账库。
    # 同步失败返回 503，同一幂等键重试只补同步，不会把当天核对结果再写一遍。
    if operations is not None and isinstance(result, dict) and not result.get('needsConfirm') and not result.get('needsFutureConfirm') and not result.get('needsPartialConfirm'):
        postings.deliver(store, operations)
    return result


def _remember_import(con, workspace, import_id, at, actor, filename, business_day, read_rows, applied_rows, failed_rows,
                     match_rows=0, missing_letter_rows=0, mismatch_rows=0, gap_rows=0):
    con.execute("""INSERT INTO wb_import_log(workspace_id,import_id,at,actor,filename,business_day,read_rows,applied_rows,failed_rows,match_rows,missing_letter_rows,mismatch_rows,gap_rows)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(workspace_id,import_id) DO NOTHING""",
                (workspace, import_id, at or '', actor or '', filename or '', business_day or '',
                 int(read_rows or 0), int(applied_rows or 0), int(failed_rows or 0),
                 int(match_rows or 0), int(missing_letter_rows or 0), int(mismatch_rows or 0), int(gap_rows or 0)))


def _backfill_import_log(con, workspace):
    rows = con.execute("""SELECT rowid, response FROM wb_idempotency
                          WHERE workspace_id=? AND action='importTransactions' ORDER BY rowid""",
                       (workspace,)).fetchall()
    for _, raw in rows:
        try:
            receipt = json.loads(raw or '{}')
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(receipt, dict) or receipt.get('needsConfirm') or receipt.get('needsFutureConfirm') or receipt.get('needsPartialConfirm'):
            continue
        import_id = receipt.get('importId')
        if not receipt.get('filename') or not import_id:
            continue
        at, actor = '', ''
        if receipt.get('importId'):
            batch = con.execute('SELECT created_at FROM wb_transaction_batches WHERE workspace_id=? AND batch_id=?',
                                (workspace, receipt['importId'])).fetchone()
            if batch:
                at = batch[0] or ''
            audit = con.execute("""SELECT actor, at FROM wb_audits WHERE workspace_id=? AND action='IMPORT_REMATCH'
                                   AND json_extract(after_json,'$.batch')=? ORDER BY id LIMIT 1""",
                                (workspace, receipt['importId'])).fetchone()
            if audit:
                actor = audit[0] or ''
                if not at:
                    at = audit[1] or ''
        _remember_import(con, workspace, import_id, at, actor, receipt.get('filename'),
                         receipt.get('businessDay') or '', receipt.get('importedRows'),
                         receipt.get('appliedRows'), receipt.get('failedRows') or len(receipt.get('failures') or []),
                         receipt.get('matchedRows'), receipt.get('missingLetterRows') or receipt.get('missingAccountRows'),
                         receipt.get('mismatchRows'), receipt.get('missingTransactionRows'))


def transaction_import_records(store):
    with store.connection(True) as con:
        _backfill_import_log(con, store.workspace)
        rows = con.execute("""SELECT at, actor, filename, business_day, read_rows, applied_rows, failed_rows,
                                     match_rows, missing_letter_rows, mismatch_rows, gap_rows
                              FROM wb_import_log WHERE workspace_id=? ORDER BY at DESC, rowid DESC LIMIT 50""",
                           (store.workspace,)).fetchall()
    return [dict(at=row[0], actor=row[1], filename=row[2], businessDay=row[3],
                 importedRows=row[4], appliedRows=row[5], failedRows=row[6],
                 matchedRows=row[7], missingLetterRows=row[8], mismatchRows=row[9],
                 missingTransactionRows=row[10]) for row in rows]


def latest_transaction_import(store):
    with store.connection() as con:
        row = con.execute("SELECT response FROM wb_idempotency WHERE workspace_id=? AND action='importTransactions' "
                          "AND json_extract(response,'$.importId') IS NOT NULL ORDER BY rowid DESC LIMIT 1",(store.workspace,)).fetchone()
        if not row:
            return None
        receipt = json.loads(row[0])
        if 'retainedRows' not in receipt:
            batch = con.execute('SELECT filename,business_day FROM wb_transaction_batches WHERE workspace_id=? AND batch_id=?',
                                (store.workspace,receipt['importId'])).fetchone()
            receipt.update(filename=batch['filename'] if batch else '',businessDay=_iso_day(batch['business_day']) if batch else None,
                           retainedRows=0,retainedDifferences=[],appliedRows=receipt['importedRows'])
        return receipt


def transaction_template(store):
    with store.connection() as con:
        letters, accounts, segments, transactions, _ = _read(con,store.workspace)
        slots = _slots(letters,accounts,segments,include_review=True)
        rows = []
        for number in sorted(slots.keys() | transactions.keys()):
            tx = transactions[number]
            bound = {m.slot['key'] for m in _compare_transactions(slots[number],tx) if m.slot and m.result != 'MISSING_LETTER'}
            rows.extend((t['related_party_type'],number,t['rate_ratio'],t['effective_date'].replace('-','')) for t in tx)
            rows.extend(('活期投资账户',number,'','') for s in slots[number]
                        if s['has_origin'] and s['key'] not in bound)
    return template_xlsx(rows)


def deliver(store,operations):
    return postings.deliver(store,operations)


def _posting_still_valid(slots_for_account, discrepant_days, day_ymd, bday_ymd, rate):
    """Verify whether a historical posting (e.g. an earlier maintenance date in an open-ended period)
    still reconciles as MATCH against an eligible active letter period."""
    if not slots_for_account or len(day_ymd) != 8 or not day_ymd.isdigit():
        return False
    iso_eff = f"{day_ymd[:4]}-{day_ymd[4:6]}-{day_ymd[6:8]}"
    if iso_eff in discrepant_days:
        return False
    if len(bday_ymd) == 8 and bday_ymd.isdigit():
        iso_bday = f"{bday_ymd[:4]}-{bday_ymd[4:6]}-{bday_ymd[6:8]}"
    else:
        iso_bday = iso_eff
    probe = {
        'effective_date': iso_eff,
        'business_day': iso_bday,
        'annual_rate_pct': str(rate),
    }
    checks = list(_compare_transactions(slots_for_account, [probe]))
    if len(checks) != 1 or checks[0].result != 'MATCH' or not checks[0].slot:
        return False
    slot = checks[0].slot
    manual = slot['manual']
    if manual and slot['letter']['manual_open_tasks']:
        return False
    return bool(manual or slot.get('native_subset') or slot['letter']['posting_eligible'])


def revoke_stale_postings(con, workspace, numbers):
    """去掉这些账号上已不再「一致」的成功台账。未复核前不要调用。"""
    wanted = {item.strip() for item in numbers if isinstance(item, str) and item.strip()}
    if not wanted:
        return
    letters, accounts, segments, transactions, _ = _read(con, workspace)
    slots = _slots(letters, accounts, segments, wanted, include_review=True)
    matched = set()
    discrepant_days = defaultdict(set)
    for number in wanted:
        for item in _compare_transactions(slots[number], transactions[number]):
            if not item.tx:
                continue
            account = (item.tx.get('bank_account') or number or '').strip()
            iso_day = (item.tx.get('effective_date') or '').strip()
            if item.result != 'MATCH':
                if account and iso_day:
                    discrepant_days[account].add(iso_day)
                continue
            day = iso_day.replace('-', '')
            try:
                rate = Decimal(str(item.tx.get('annual_rate_pct')))
            except (InvalidOperation, TypeError, ValueError):
                continue
            if account and day and rate.is_finite():
                matched.add((account, day, rate))
    stale = []
    for batch, tid, evidence in con.execute(
            "SELECT batch_id,transaction_id,evidence FROM wb_posting_events WHERE workspace_id=?",
            (workspace,)):
        base_tid = tid.split(':', 1)[0] if isinstance(tid, str) else tid
        try:
            value = json.loads(evidence)
        except (TypeError, ValueError):
            continue
        account = (value.get('account') or '').strip()
        if account not in wanted:
            continue
        day = (value.get('effective_date') or '').replace('-', '')
        bday = (value.get('business_date') or '').replace('-', '')
        try:
            rate = Decimal(str(value.get('rate')))
        except (InvalidOperation, TypeError, ValueError):
            rate = None
        if not day or rate is None or not rate.is_finite():
            stale.append((batch, base_tid))
            continue
        if (account, day, rate) in matched:
            continue
        if _posting_still_valid(slots[account], discrepant_days[account], day, bday, rate):
            continue
        stale.append((batch, base_tid))
    if stale:
        postings.revoke(con, workspace, stale)


def success_ledger(store,operations,query,*,export=False):
    return postings.success_ledger(store,operations,query,export=export)
