"""Transactional repository for one explicitly selected deposit workbench."""
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from . import rate_workbench_baseline as baseline
from . import rate_workbench_letters as val
from . import rate_workbench_draft_rows as draft_rows
from .rate_workbench_import import WorkbenchError
from .rate_workbench_sources import recover_source_codes
from .rate_domain import bank_key, business_warnings, display_product_name, is_obsolete_stamp_warning, text_key


RUNTIME_TABLES = (
    """CREATE TABLE IF NOT EXISTS wb_review_policy(workspace_id TEXT NOT NULL,source_id TEXT PRIMARY KEY REFERENCES sources,
       sha256 TEXT NOT NULL,policy TEXT NOT NULL CHECK(policy IN ('NATIVE_TEXT','MANUAL')),rule_version INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS wb_recognition_versions(workspace_id TEXT NOT NULL,source_id TEXT NOT NULL REFERENCES sources,
       rule_version INTEGER NOT NULL,sha256 TEXT NOT NULL,policy TEXT NOT NULL,draft TEXT NOT NULL,active INTEGER NOT NULL,
       pending INTEGER NOT NULL,PRIMARY KEY(source_id,rule_version))""",
    """CREATE TABLE IF NOT EXISTS wb_native_origins(workspace_id TEXT NOT NULL,source_id TEXT NOT NULL REFERENCES sources,
       semantic_hash TEXT NOT NULL,group_id TEXT NOT NULL,opening_banks TEXT NOT NULL,ambiguous INTEGER NOT NULL DEFAULT 0,
       PRIMARY KEY(source_id,semantic_hash))""",
    """CREATE TABLE IF NOT EXISTS wb_native_partial_groups(workspace_id TEXT NOT NULL,source_id TEXT NOT NULL REFERENCES sources,
       content_sha256 TEXT NOT NULL,PRIMARY KEY(source_id,content_sha256))""",
    """CREATE TABLE IF NOT EXISTS wb_drafts(workspace_id TEXT NOT NULL,source_id TEXT PRIMARY KEY REFERENCES sources,
       draft TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 0,pending INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS wb_source_evidence(workspace_id TEXT NOT NULL,source_id TEXT PRIMARY KEY REFERENCES sources,
       received_at TEXT,posting_eligible INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS wb_account_evidence(workspace_id TEXT NOT NULL,account_id TEXT PRIMARY KEY,opening_bank TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS wb_account_origins(workspace_id TEXT NOT NULL,source_id TEXT NOT NULL REFERENCES sources,
       account_id TEXT NOT NULL,product_name TEXT NOT NULL,product_code TEXT NOT NULL,bank_account TEXT NOT NULL,
       opening_bank TEXT NOT NULL,PRIMARY KEY(source_id,account_id))""",
    """CREATE TABLE IF NOT EXISTS wb_group_origins(workspace_id TEXT NOT NULL,source_id TEXT NOT NULL REFERENCES sources,
       content_sha256 TEXT NOT NULL,facts TEXT NOT NULL,PRIMARY KEY(source_id,content_sha256))""",
    """CREATE TABLE IF NOT EXISTS wb_letter_attestations(workspace_id TEXT NOT NULL,letter_id TEXT PRIMARY KEY,
       content_sha256 TEXT NOT NULL,eligible INTEGER NOT NULL,basis TEXT NOT NULL,actor TEXT NOT NULL,
       version INTEGER NOT NULL,at TEXT NOT NULL,issues TEXT NOT NULL DEFAULT '[]')""",
    """CREATE TABLE IF NOT EXISTS wb_letter_published(workspace_id TEXT NOT NULL,letter_id TEXT PRIMARY KEY,
       bank TEXT NOT NULL,payload TEXT NOT NULL,version INTEGER NOT NULL,at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS wb_letter_drops(workspace_id TEXT NOT NULL,letter_id TEXT NOT NULL,
       at TEXT NOT NULL,PRIMARY KEY(workspace_id,letter_id))""",
    """CREATE TABLE IF NOT EXISTS wb_ledger_holds(workspace_id TEXT NOT NULL,letter_id TEXT NOT NULL,
       account TEXT NOT NULL,PRIMARY KEY(workspace_id,letter_id,account))""",
    """CREATE TABLE IF NOT EXISTS wb_trusted_rules(workspace_id TEXT NOT NULL,source_id TEXT NOT NULL,segment_id TEXT NOT NULL,
       condition_kind TEXT NOT NULL,verified_fallback INTEGER NOT NULL,PRIMARY KEY(source_id,segment_id))""",
    """CREATE TABLE IF NOT EXISTS wb_segment_rules(workspace_id TEXT NOT NULL,segment_id TEXT PRIMARY KEY,
       condition_kind TEXT NOT NULL,verified_fallback INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS wb_scope_credits(workspace_id TEXT NOT NULL,source_id TEXT NOT NULL,
       letter_id TEXT NOT NULL,segment_id TEXT NOT NULL,clause_id TEXT NOT NULL,accounts TEXT NOT NULL,
       segment TEXT NOT NULL,condition_kind TEXT NOT NULL,verified_fallback INTEGER NOT NULL,
       PRIMARY KEY(source_id,clause_id))""",
    """CREATE TABLE IF NOT EXISTS wb_discarded_sources(workspace_id TEXT NOT NULL,source_id TEXT PRIMARY KEY,
       actor TEXT NOT NULL,at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS wb_projection_holds(workspace_id TEXT NOT NULL,account_id TEXT NOT NULL,
       reason TEXT NOT NULL,reference TEXT NOT NULL,PRIMARY KEY(workspace_id,account_id,reason,reference))""",
    """CREATE TABLE IF NOT EXISTS wb_anchors(workspace_id TEXT NOT NULL,letter_id TEXT NOT NULL REFERENCES letters,
       field_key TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(letter_id,field_key))""",
    """CREATE TABLE IF NOT EXISTS wb_review_tasks(workspace_id TEXT NOT NULL,source_id TEXT NOT NULL REFERENCES sources,
       clause_id TEXT NOT NULL,reason TEXT NOT NULL,clause_json TEXT NOT NULL,status TEXT NOT NULL,
       decision TEXT,PRIMARY KEY(source_id,clause_id))""",
    """CREATE TABLE IF NOT EXISTS wb_audits(id INTEGER PRIMARY KEY,workspace_id TEXT NOT NULL,actor TEXT NOT NULL,
       action TEXT NOT NULL,entity_id TEXT NOT NULL,before_json TEXT,after_json TEXT,at TEXT NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS wb_draft_row_actions ON wb_audits(workspace_id,entity_id,action,id)""",
    """CREATE TABLE IF NOT EXISTS wb_tombstones(workspace_id TEXT NOT NULL,kind TEXT NOT NULL,id TEXT NOT NULL,
       owner TEXT NOT NULL,value TEXT NOT NULL,at TEXT NOT NULL,PRIMARY KEY(kind,id))""",
    """CREATE TABLE IF NOT EXISTS wb_idempotency(workspace_id TEXT NOT NULL,action TEXT NOT NULL,key TEXT NOT NULL,
       request_hash TEXT NOT NULL,response TEXT NOT NULL,PRIMARY KEY(workspace_id,action,key))""",
    """CREATE TABLE IF NOT EXISTS wb_account_maps(workspace_id TEXT NOT NULL,bank_account TEXT NOT NULL,
       product_code TEXT NOT NULL,product_name TEXT NOT NULL,branch TEXT NOT NULL,department TEXT NOT NULL,
       version INTEGER NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(workspace_id,bank_account))""",
)
FORMATS = {"pdf":"PDF","doc":"DOC","docx":"DOCX","bmp":"IMAGE","jpg":"IMAGE","jpeg":"IMAGE","png":"IMAGE","webp":"IMAGE"}
REVIEW_RULE_VERSION = 5
INTERNAL = {"pendingSignerRevision","signerEvidence","auditRecognition","reviewGenerationRefresh","registeredGroups","openingBanks","segmentEnds","segmentRules","clauseRules","nativePostingGroupIds","nativePartialAccounts","nativeGroupsAfterOwnership","postingEligible","postingEligibleAfterOwnership","previewPages","receivedAt","received_at","overwriteConfirm","overwriteKept","overwriteDecision"}


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _term_signature(segments):
    return tuple(sorted((s['segmentId'],s['effectiveDate'],s['annualRatePct'],s.get('endDateExclusive'))
                        for s in segments))


def _rate_text(value):
    if isinstance(value,str) and '.' in value:
        return value.rstrip('0').rstrip('.')
    return value


def _business_terms(group):
    # Compare business values. Regenerated row IDs, order, or decimal trailing
    # zeroes do not turn an unedited recognition into operator maintenance.
    rows=[(s.get('effectiveDate'),_rate_text(s.get('annualRatePct')),
           s.get('endDateExclusive',(group.get('segmentEnds') or {}).get(s.get('segmentId'))))
          for s in group.get('segments',[])]
    return sorted(rows,key=val.json_text)


def _manual_changes(before,after,*,confirmed=False,opening_ids=None):
    accounts=after.get('accounts',[])
    if confirmed or not before or before.get('bank')!=after.get('bank') or _business_terms(before)!=_business_terms(after):
        return {a['accountId'] for a in accounts}
    fields=('productName','productCode','bankAccount','paymentAccount')
    def identity(a):return tuple(a.get(k) or '' for k in fields)
    prior={a.get('accountId'):a for a in before.get('accounts',[])}
    previous_values={identity(a) for a in prior.values()}
    changed=set()
    for a in accounts:
        aid=a['accountId']; old=prior.get(aid)
        if old is None:
            if identity(a) not in previous_values:changed.add(aid)
        elif identity(a)!=identity(old) or ((opening_ids is None or aid in opening_ids) and 'openingBank' in a and 'openingBank' in old and
                                             (a['openingBank'] or '')!=(old['openingBank'] or '')):
            changed.add(aid)
    return changed


def _recognition_before_create(raw,after,*,visible_codes=False):
    # Existing audit records retain their original baseline. A new save uses
    # the machine projection the operator actually saw in the draft editor.
    if not visible_codes:raw=raw.get("auditRecognition") or raw
    candidates=raw.get('groups') or [raw]
    # One group may have been partly readable and still required typed data.
    expected=dict(raw.get('segmentEnds') or {})
    openings=raw.get('openingBanks') or {}
    def with_evidence(g):
        group_opening={**openings,**(g.get('openingBanks') or {})}
        group=dict(g,segmentEnds={**expected,**(g.get('segmentEnds') or {})},
                    accounts=[dict(a,openingBank=group_opening.get(a.get('accountId'),a.get('openingBank','')))
                              for a in g.get('accounts',[])])
        if visible_codes:recover_source_codes(group)
        return group
    candidates=[with_evidence(g) for g in candidates]
    for g in candidates:
        if g.get('groupId')==after['letterId'] or not _manual_changes(g,after,opening_ids=()):return g
    if len(candidates)==1:return candidates[0]
    ids={a.get('accountId') for a in after.get('accounts',[])}
    hits=[g for g in candidates if any(a.get('accountId') in ids for a in g.get('accounts',[]))]
    return hits[0] if len(hits)==1 else None


def manual_evidence(con,workspace,*,lid=None,as_of=None):
    """Read authenticated business writes, including receipts created by earlier releases.

    Deposit authentication accepts exactly the principal 'admin'. Uploads and
    system/migration/recognition events never establish a manual work value.
    A file save covers its submitted accounts, an account edit covers just that account.
    """
    where=["workspace_id=?","actor='admin'","action IN ('create','save','addAccount','editAccount','deleteAccount')"]
    args=[workspace]
    if lid is not None:
        where.append("coalesce(json_extract(after_json,'$.letterId'),json_extract(before_json,'$.letterId'))=?"); args.append(lid)
    if as_of:
        where.append("julianday(at)<julianday(?,'+1 day')")
        args.append(as_of+'T00:00:00+08:00')
    evidence={}
    for row in con.execute("SELECT id,entity_id,action,at,before_json,after_json FROM wb_audits WHERE "+
                           " AND ".join(where)+" ORDER BY id",args):
        doc=json.loads(row['after_json'] or 'null')
        if not isinstance(doc,dict) or not all(doc.get(k) for k in ('letterId','sourceId','bank','segments','version')):
            continue
        ident=doc['letterId']; action=row['action']; target=row['entity_id']
        if action in ('create','save') and ident!=target:continue
        scopes=evidence.setdefault(ident,{})
        if action=='deleteAccount':
            scopes.pop(target,None); continue
        declared=doc.get('operatorChangedAccounts')
        if not isinstance(declared,list):
            # Earlier receipts stored the actor and both validated states, but
            # used the same 'save' audit action for edits and unchanged clicks.
            before=json.loads(row['before_json'] or 'null')
            if action=='create' and before is None:
                original=con.execute("SELECT draft FROM wb_drafts WHERE workspace_id=? AND source_id=?",
                                     (workspace,doc['sourceId'])).fetchone()
                if original:
                    before=_recognition_before_create(json.loads(original[0]),doc)
            confirmed=(doc.get('reviewStatus')=='VERIFIED' and
                       (action=='create' or (before and before.get('reviewStatus')=='PENDING')))
            declared=_manual_changes(before,doc,confirmed=confirmed,opening_ids=() if action=='create' else None)
        receipt=dict(source=doc['sourceId'],bank=doc['bank'],terms=_term_signature(doc['segments']),
                     audit=row['id'],stamp=row['at'],version=doc['version'])
        for a in doc.get('accounts',[]):
            if a['accountId'] in declared and (action in ('create','save') or a['accountId']==target):
                scopes[a['accountId']]=dict(receipt,account=a)
    return evidence


def manual_accounts(history,sid,bank,accounts,segments):
    signature=_term_signature(segments)
    matches={}
    for a in accounts:
        aid=a['accountId']; proof=history.get(aid)
        if (proof and proof['source']==sid and proof['bank']==bank and proof['terms']==signature and
            all(proof['account'].get(k)==a.get(k) for k in ('productCode','bankAccount','productName','paymentAccount'))):
            matches[aid]=proof
    return matches


def cleaned(value):
    if isinstance(value, list):
        return [cleaned(v) for v in value]
    if isinstance(value, dict):
        return {k:cleaned(v) for k,v in value.items() if k not in INTERNAL}
    return value


def not_found():
    raise WorkbenchError(404, "NOT_FOUND", "资源不存在或对当前工作区不可见")


def conflict(message):
    raise WorkbenchError(409, "CONFLICT", message)


def old_ro(path):
    return sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)


def old_nonempty(root):
    files = root/"files"
    if files.is_symlink() or (files.exists() and (not files.is_dir() or next(files.iterdir(),None) is not None)):
        return True
    for db, tables in (("rate", ("letters","batches")), ("transactions",("documents",)), ("operations",("objects","balances","postings"))):
        path = root / (db + ".sqlite3")
        if path.is_symlink():
            raise RuntimeError("旧库路径无效")
        if path.exists():
            with closing(old_ro(path)) as old:
                if any(old.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() for t in tables):
                    return True
    return False


def new_db(path, workspace):
    fd,name = tempfile.mkstemp(prefix=".wb-init-", dir=path.parent)
    os.close(fd)
    tmp = Path(name)
    try:
        with closing(sqlite3.connect(tmp)) as con:
            con.executescript(baseline.SCHEMA)
            con.execute(f"PRAGMA application_id={baseline.APP_ID}")
            con.execute(f"PRAGMA user_version={int(baseline.VERSION)}")
            con.executemany("INSERT INTO meta VALUES (?,?)",
                            [("workspace_id",workspace),("format_version",baseline.VERSION),("input_sha256","{}")])
            con.commit()
        try:
            os.link(tmp,path)
        except FileExistsError:
            pass
    finally:
        tmp.unlink(missing_ok=True)


class WorkbenchStore:
    def __init__(self, data_dir, workspace="icbc", *, allow_empty=False, rematch=None, baseline_dir=None):
        self.workspace = val.text(workspace,"workspace",120)
        self.root = Path(data_dir).resolve() / "rate_review"
        if self.root.is_symlink():
            raise RuntimeError("工作台目录无效")
        self.db = self.root / "workbench.sqlite3"
        if self.db.is_symlink():
            raise RuntimeError("工作台数据库路径无效")
        if not self.db.exists():
            if not allow_empty or old_nonempty(self.root):
                raise RuntimeError("需要先准备并验证工作台迁移基线")
            self.root.mkdir(parents=True,exist_ok=True)
            new_db(self.db,self.workspace)
        from . import rate_workbench_compare as compare
        self.rematch = rematch or compare.rematch
        self._binding_snapshot = None if rematch is not None else compare.binding_snapshot
        with self.connection(True) as con:
            if (con.execute("PRAGMA application_id").fetchone()[0] != baseline.APP_ID
                    or con.execute("PRAGMA user_version").fetchone()[0] != int(baseline.VERSION)):
                raise RuntimeError("工作台数据库格式不匹配")
            meta = dict(con.execute("SELECT key,value FROM meta"))
            if meta.get("workspace_id") != self.workspace or meta.get("format_version") != baseline.VERSION:
                raise RuntimeError("工作区或基线版本不匹配")
            missing = set(baseline.TABLES) - {row[0] for row in con.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            if missing:
                raise RuntimeError("工作台基线缺少表")
            frozen = Path(baseline_dir).absolute() if baseline_dir is not None else self.root
            if "workbench_runtime" not in meta:
                inputs = json.loads(meta.get("input_sha256","{}"))
                if inputs:
                    self._validate_frozen(con,frozen)
                elif (old_nonempty(self.root) or any(con.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone()
                                                    for t in baseline.TABLES if t!="meta")):
                    raise RuntimeError("存在业务资料但无法验证迁移来源")
            for sql in RUNTIME_TABLES:
                con.execute(sql)
            if not any(r["name"]=="issues" for r in con.execute("PRAGMA table_info(wb_letter_attestations)")):
                con.execute("ALTER TABLE wb_letter_attestations ADD COLUMN issues TEXT NOT NULL DEFAULT '[]'")
            if "rule_version" not in {r["name"] for r in con.execute("PRAGMA table_info(wb_review_policy)")}:
                con.execute("ALTER TABLE wb_review_policy ADD COLUMN rule_version INTEGER NOT NULL DEFAULT 0")
            compare.initialize(con)
            if "workbench_runtime" not in meta:
                self._seed_runtime(con,meta,frozen)
                con.execute("INSERT INTO meta VALUES ('workbench_runtime','1')")
            elif meta["workbench_runtime"] != "1":
                raise RuntimeError("工作台运行版本不匹配")
            if "workbench_runtime" in meta and ("account_origin_revision" not in meta or "letter_attestation_revision" not in meta):
                self._restore_origin_index(con,frozen,meta)
            if "account_origin_revision" not in meta:
                con.execute("INSERT INTO meta VALUES ('account_origin_revision','1')")
            if "letter_attestation_revision" not in meta:
                for (lid,) in con.execute("SELECT letter_id FROM letters WHERE workspace_id=?",(self.workspace,)):
                    letter = self._letter(con,lid)
                    self._apply_rules(con,letter)
                    self._attest(con,letter,None,"SAVE","initialization")
                con.execute("INSERT INTO meta VALUES ('letter_attestation_revision','1')")
            if "letter_overview_revision" not in meta:
                for row in con.execute("SELECT letter_id,review_status FROM letters WHERE workspace_id=?",(self.workspace,)):
                    letter = self._letter(con,row["letter_id"],local_values=True)
                    if row["review_status"] == "VERIFIED" or letter.get("reviewPolicy") == "NATIVE_TEXT":
                        self._publish_overview(con, letter)
                con.execute("INSERT INTO meta VALUES ('letter_overview_revision','1')")
            if "letter_overview_pending_seed" not in meta:
                for (lid,) in con.execute("SELECT letter_id FROM letters WHERE workspace_id=? AND review_status='PENDING'",
                                          (self.workspace,)):
                    if con.execute("SELECT 1 FROM wb_letter_published WHERE workspace_id=? AND letter_id=?",
                                   (self.workspace, lid)).fetchone():
                        continue
                    for blob, in con.execute("""SELECT before_json FROM wb_audits
                            WHERE workspace_id=? AND entity_id=? AND before_json IS NOT NULL
                            ORDER BY id DESC LIMIT 40""", (self.workspace, lid)):
                        try:
                            prior = json.loads(blob)
                        except (TypeError, ValueError, json.JSONDecodeError):
                            continue
                        if isinstance(prior, dict) and prior.get("reviewStatus") == "VERIFIED" and prior.get("accounts"):
                            self._publish_overview(con, dict(prior, letterId=lid))
                            break
                con.execute("INSERT INTO meta VALUES ('letter_overview_pending_seed','1')")
            if "document_review_policy_revision" not in meta:
                self._upgrade_review_policies(con,frozen,meta)
                con.execute("INSERT INTO meta VALUES ('document_review_policy_revision','1')")
            if "optional_stamp_revision" not in meta:
                # For old scanner output, only the original can distinguish a stamp-only
                # block from unresolved economic terms. Refresh its evidence normally.
                rows=con.execute("""SELECT d.source_id,d.draft FROM wb_drafts d JOIN sources s USING(workspace_id,source_id)
                    JOIN wb_source_evidence e USING(workspace_id,source_id) JOIN wb_review_policy p USING(workspace_id,source_id)
                    WHERE d.workspace_id=? AND s.legacy_status='draft' AND d.pending=0 AND p.policy='MANUAL'
                    AND e.posting_eligible=0 AND NOT EXISTS (SELECT 1 FROM wb_discarded_sources x WHERE x.source_id=d.source_id)
                    AND NOT EXISTS (SELECT 1 FROM wb_letter_attestations a JOIN letters l USING(letter_id)
                                    WHERE l.source_id=d.source_id AND a.eligible=1)""",(self.workspace,)).fetchall()
                for sid,raw in rows:
                    warnings=self._safe_object(raw).get('warnings',[])
                    if any(is_obsolete_stamp_warning(w) for w in warnings):
                        con.execute("UPDATE wb_drafts SET pending=1 WHERE workspace_id=? AND source_id=?",(self.workspace,sid))
                con.execute("INSERT INTO meta VALUES ('optional_stamp_revision','1')")
            if "native_restriction_revision" not in meta:
                self._refresh_native_restrictions(con)
                con.execute("INSERT INTO meta VALUES ('native_restriction_revision','1')")

            self._refresh_review_generation(con)
            if "native_kept_before_confirm_gate" not in meta:
                self._keep_historical_native_letters(con)
                con.execute("INSERT INTO meta VALUES ('native_kept_before_confirm_gate','1')")
            self._seed_account_maps(con)

    def _account_map(self, con, number):
        number = number.strip() if isinstance(number, str) else ""
        if not number:
            return None
        return con.execute(
            "SELECT * FROM wb_account_maps WHERE workspace_id=? AND bank_account=?",
            (self.workspace, number)).fetchone()

    def _apply_account_maps(self, con, payload):
        """已维护的银行账号，确认时带入产品代码、产品名称和支行。"""
        if not isinstance(payload, dict):
            return
        accounts = payload.get("accounts")
        if not isinstance(accounts, list):
            return
        branches = []
        for account in accounts:
            if not isinstance(account, dict):
                continue
            row = self._account_map(con, account.get("bankAccount"))
            if not row:
                continue
            if row["product_code"]:
                account["productCode"] = row["product_code"]
            if row["product_name"]:
                account["productName"] = row["product_name"]
            if row["branch"]:
                account["openingBank"] = row["branch"]
                branches.append(row["branch"])
        if branches and len(set(branches)) == 1:
            payload["bank"] = branches[0]

    def _remember_account_maps(self, con, letter):
        """确认后按银行账号留下维护关系。已有部门不因这次确认被清空。"""
        bank = (letter.get("bank") or "").strip()
        for account in letter.get("accounts") or []:
            number = (account.get("bankAccount") or "").strip()
            if not number:
                continue
            code = (account.get("productCode") or "").strip()
            name = (account.get("productName") or "").strip()
            row = self._account_map(con, number)
            opening = (account.get("openingBank") or "").strip()
            if row:
                # 账号部门已维护的支行按账号保留，不因整封函的出函机构被改回。
                next_code, next_name = code or row["product_code"], name or row["product_name"]
                next_branch = (row["branch"] or "").strip() or opening or bank
                if (next_code, next_name, next_branch) == (row["product_code"], row["product_name"], row["branch"]):
                    continue
                con.execute("""UPDATE wb_account_maps SET product_code=?,product_name=?,branch=?,version=version+1,updated_at=?
                               WHERE workspace_id=? AND bank_account=?""",
                            (next_code, next_name, next_branch, utcnow(), self.workspace, number))
            else:
                con.execute("""INSERT INTO wb_account_maps(workspace_id,bank_account,product_code,product_name,branch,department,version,updated_at)
                               VALUES (?,?,?,?,?,'',1,?)""",
                            (self.workspace, number, code, name, opening or bank, utcnow()))

    def _seed_account_maps(self, con):
        rows = con.execute("""SELECT l.bank,a.bank_account,a.product_code,a.product_name
                              FROM letters l JOIN accounts a ON a.letter_id=l.letter_id
                              WHERE l.workspace_id=? AND l.review_status='VERIFIED'
                              ORDER BY l.rowid""", (self.workspace,)).fetchall()
        for row in rows:
            number = (row["bank_account"] or "").strip()
            if not number or self._account_map(con, number):
                continue
            con.execute("""INSERT INTO wb_account_maps(workspace_id,bank_account,product_code,product_name,branch,department,version,updated_at)
                           VALUES (?,?,?,?,?,'',1,?)""",
                        (self.workspace, number, (row["product_code"] or "").strip(), (row["product_name"] or "").strip(),
                         (row["bank"] or "").strip(), utcnow()))

    def _linked_map_accounts(self, con):
        """已确认利率函上仍在的产品户。按产品户判断，不按整封利率函是否还在。"""
        rows = con.execute("""SELECT DISTINCT a.bank_account FROM accounts a
                              JOIN letters l ON l.letter_id=a.letter_id
                              WHERE a.workspace_id=? AND l.workspace_id=? AND l.review_status='VERIFIED'""",
                           (self.workspace, self.workspace)).fetchall()
        return {(row["bank_account"] or "").strip() for row in rows if (row["bank_account"] or "").strip()}

    def _account_map_item(self, row, linked):
        return dict(bankAccount=row["bank_account"], productCode=row["product_code"], productName=row["product_name"],
                    branch=row["branch"], department=row["department"], version=row["version"],
                    linked=linked, unlinked=not linked)

    def account_maps(self):
        with self.connection() as con:
            rows = con.execute("""SELECT bank_account,product_code,product_name,branch,department,version
                                  FROM wb_account_maps WHERE workspace_id=?""",
                               (self.workspace,)).fetchall()
            linked = self._linked_map_accounts(con)
            items = [self._account_map_item(r, r["bank_account"] in linked) for r in rows]
            items.sort(key=lambda item: (0 if item["unlinked"] else 1, item["bankAccount"]))
            return {"items": items}

    def export_account_maps(self):
        from .rate_workbench_import import tabular_xlsx
        headers = ("序号", "银行账号", "产品代码", "产品名称", "支行", "部门", "关联利率函产品户")
        rows = []
        for index, item in enumerate(self.account_maps()["items"], 1):
            rows.append((index, item["bankAccount"], item["productCode"], item["productName"],
                         item["branch"], item["department"], "未关联" if item["unlinked"] else "已关联"))
        return tabular_xlsx(headers, rows)

    def preview_account_map_import(self, filename, data):
        from .rate_account_map_import import parse_account_map_file
        parsed = parse_account_map_file(data, filename)
        current = {item["bankAccount"]: item for item in self.account_maps()["items"]}
        changes = []
        unknown = []
        for row in parsed:
            item = current.get(row["bankAccount"])
            if not item:
                unknown.append(dict(row=row["sourceRow"], field="银行账号", reason="银行账号不在当前账号部门中"))
                continue
            fields = []
            for key, label in (("productCode", "产品代码"), ("productName", "产品名称"), ("department", "部门")):
                before = (item.get(key) or "").strip()
                after = row[key]
                if before != after:
                    fields.append(dict(field=key, label=label, before=before, after=after))
            if fields:
                changes.append(dict(bankAccount=row["bankAccount"], version=item["version"],
                                    productCode=row["productCode"], productName=row["productName"],
                                    department=row["department"], fields=fields))
        if unknown:
            raise WorkbenchError(422, "UNKNOWN_ACCOUNT", "明细中有当前账号部门没有的银行账号", unknown)
        return dict(changes=changes, changeCount=len(changes))

    def import_account_map_changes(self, payload, *, actor):
        if not isinstance(payload, dict) or not isinstance(payload.get("changes"), list) or not payload["changes"]:
            val.invalid("没有需要更新的变动", "changes")
        updated = []
        with self.connection(True) as con:
            for item in payload["changes"]:
                if not isinstance(item, dict):
                    val.invalid("变动记录必须为对象", "changes")
                number = val.text(item.get("bankAccount"), "bankAccount")
                code = val.text(item.get("productCode"), "productCode") if item.get("productCode") else ""
                name = val.text(item.get("productName"), "productName") if item.get("productName") else ""
                department = val.text(item.get("department"), "department") if item.get("department") else ""
                missing = [label for value, label in ((code, "产品代码"), (name, "产品名称"), (department, "部门")) if not value]
                if missing:
                    val.invalid("、".join(missing) + "不能为空", "accountMap")
                before = self._account_map(con, number)
                if not before:
                    not_found()
                version = item.get("version")
                if version != before["version"]:
                    conflict("维护关系已变更，请重新导入")
                branch = (before["branch"] or "").strip()
                if not branch:
                    val.invalid("支行不能为空", "accountMap")
                if ((before["product_code"] or "").strip() == code
                        and (before["product_name"] or "").strip() == name
                        and (before["department"] or "").strip() == department):
                    continue
                con.execute("""UPDATE wb_account_maps SET product_code=?,product_name=?,branch=?,department=?,version=version+1,updated_at=?
                               WHERE workspace_id=? AND bank_account=?""",
                            (code, name, branch, department, utcnow(), self.workspace, number))
                self._sync_account_map(con, number, code, name, branch, actor)
                after = self._account_map(con, number)
                self.audit(con, actor, "saveAccountMap", number, dict(before), dict(after))
                updated.append(number)
        return dict(updated=len(updated), bankAccounts=updated)

    def save_account_map(self, payload, *, actor):
        if not isinstance(payload, dict):
            val.invalid("维护关系必须为对象", "accountMap")
        number = val.text(payload.get("bankAccount"), "bankAccount")
        code = val.text(payload.get("productCode"), "productCode") if payload.get("productCode") else ""
        name = val.text(payload.get("productName"), "productName") if payload.get("productName") else ""
        branch = val.text(payload.get("branch"), "branch") if payload.get("branch") else ""
        department = val.text(payload.get("department"), "department") if payload.get("department") else ""
        missing = [label for value, label in ((code, "产品代码"), (name, "产品名称"), (branch, "支行"), (department, "部门")) if not value]
        if missing:
            val.invalid("、".join(missing) + "不能为空", "accountMap")
        with self.connection(True) as con:
            before = self._account_map(con, number)
            version = payload.get("version")
            if before and version is not None and version != before["version"]:
                conflict("维护关系已变更，请刷新后重试")
            if before:
                con.execute("""UPDATE wb_account_maps SET product_code=?,product_name=?,branch=?,department=?,version=version+1,updated_at=?
                               WHERE workspace_id=? AND bank_account=?""",
                            (code, name, branch, department, utcnow(), self.workspace, number))
            else:
                con.execute("""INSERT INTO wb_account_maps(workspace_id,bank_account,product_code,product_name,branch,department,version,updated_at)
                               VALUES (?,?,?,?,?,?,1,?)""",
                            (self.workspace, number, code, name, branch, department, utcnow()))
            self._sync_account_map(con, number, code, name, branch, actor)
            after = self._account_map(con, number)
            self.audit(con, actor, "saveAccountMap", number, dict(before) if before else None, dict(after))
            linked = number in self._linked_map_accounts(con)
            return self._account_map_item(after, linked)

    def delete_account_map(self, number, version, *, actor):
        number = val.text(number, "bankAccount")
        with self.connection(True) as con:
            before = self._account_map(con, number)
            if not before:
                not_found()
            if version != before["version"]:
                conflict("维护关系已变更，请刷新后重试")
            if number in self._linked_map_accounts(con):
                conflict("该产品户仍在已确认利率函上，不能删除")
            con.execute("DELETE FROM wb_account_maps WHERE workspace_id=? AND bank_account=?",
                        (self.workspace, number))
            self.audit(con, actor, "deleteAccountMap", number, dict(before), None)
            return {"bankAccount": number, "removed": True}

    def department_for_account(self, number):
        with self.connection() as con:
            row = self._account_map(con, number)
            return (row["department"] or "").strip() if row else ""

    def _map_changed_accounts(self, before, after, number):
        """账号部门改了已确认函上的产品户时，记下这次动到的账户。"""
        if (before.get("bank") or "") != (after.get("bank") or ""):
            return [account["accountId"] for account in after.get("accounts") or [] if account.get("accountId")]
        prior = {account.get("accountId"): account for account in before.get("accounts") or []}
        changed = []
        for account in after.get("accounts") or []:
            if (account.get("bankAccount") or "") != number:
                continue
            old = prior.get(account.get("accountId")) or {}
            if any((account.get(key) or "") != (old.get(key) or "")
                   for key in ("productName", "productCode", "openingBank")):
                changed.append(account["accountId"])
        return changed

    def _record_map_letter_save(self, con, before, after, changed, actor):
        """配置表改动已经写到已确认函上后，按改完后的函再记一笔保存。"""
        if not changed or after.get("reviewStatus") not in ("VERIFIED", "NOT_REQUIRED"):
            return after
        self.audit(con, actor, "save", after["letterId"], before,
                   dict(after, operatorChangedAccounts=sorted(changed)))
        return self._letter(con, after["letterId"], local_values=True)

    def repair_map_letter_saves(self, *, actor):
        """已经按账号部门改过、但还没补记保存的已确认函，按现在的函内容补记一笔。"""
        repaired = []
        with self.connection(True) as con:
            rows = con.execute("""SELECT letter_id, review_status FROM letters WHERE workspace_id=?""",
                               (self.workspace,)).fetchall()
            for row in rows:
                if row["review_status"] not in ("VERIFIED", "NOT_REQUIRED"):
                    continue
                letter = self._letter(con, row["letter_id"], local_values=True)
                receipts = manual_evidence(con, self.workspace, lid=row["letter_id"])
                history = receipts.get(row["letter_id"], {})
                saved = manual_accounts(history, letter["sourceId"],
                                        letter["bank"], letter.get("accounts") or [], letter.get("segments") or [])
                changed = []
                for account in letter.get("accounts") or []:
                    if account.get("accountId") in saved or account.get("accountId") not in history:
                        continue
                    mapped = self._account_map(con, account.get("bankAccount"))
                    if not mapped:
                        continue
                    if ((mapped["product_name"] or "") == (account.get("productName") or "")
                            and (mapped["product_code"] or "") == (account.get("productCode") or "")
                            and (not mapped["branch"] or (mapped["branch"] or "") == (letter.get("bank") or ""))):
                        changed.append(account["accountId"])
                if not changed:
                    continue
                letter = self._record_map_letter_save(con, letter, letter, changed, actor)
                self._publish_overview(con, letter)
                repaired.append(letter["letterId"])
        return repaired

    def _sync_account_map(self, con, number, code, name, branch, actor):
        letters = con.execute("""SELECT DISTINCT l.letter_id FROM letters l JOIN accounts a ON a.letter_id=l.letter_id
                                 WHERE l.workspace_id=? AND a.bank_account=?""",
                              (self.workspace, number)).fetchall()
        for item in letters:
            lid = item["letter_id"]
            before = self._letter(con, lid, local_values=True)
            if code:
                con.execute("UPDATE accounts SET product_code=? WHERE letter_id=? AND bank_account=?", (code, lid, number))
            if name:
                con.execute("UPDATE accounts SET product_name=? WHERE letter_id=? AND bank_account=?", (name, lid, number))
            if branch:
                for account in con.execute("SELECT account_id FROM accounts WHERE letter_id=? AND bank_account=?",
                                           (lid, number)).fetchall():
                    con.execute("INSERT OR REPLACE INTO wb_account_evidence(workspace_id,account_id,opening_bank) VALUES (?,?,?)",
                                (self.workspace, account["account_id"], branch))
                accounts = con.execute("SELECT bank_account FROM accounts WHERE letter_id=?", (lid,)).fetchall()
                branches = []
                for account in accounts:
                    mapped = self._account_map(con, account["bank_account"])
                    if mapped and mapped["branch"]:
                        branches.append(mapped["branch"])
                if branches and len(set(branches)) == 1:
                    con.execute("UPDATE letters SET bank=? WHERE letter_id=?", (branches[0], lid))
            con.execute("UPDATE letters SET version=version+1 WHERE letter_id=?", (lid,))
            letter = self._letter(con, lid, local_values=True)
            if letter.get("reviewStatus") in ("VERIFIED", "NOT_REQUIRED"):
                letter = self._record_map_letter_save(
                    con, before, letter, self._map_changed_accounts(before, letter, number), actor)
                self._publish_overview(con, letter)

    def _keep_historical_native_letters(self, con):
        """12月17日确认门槛之前已经在用、且没有待核问题的正文函，仍算无需复核，留在总览。

        待复核、利率条件待核、字段待核、产品代码待补、条款还没归户的函保持待确认。
        """
        cutoff = "2026-12-17T02:38:19+00:00"
        rows = con.execute("""SELECT l.letter_id,l.version FROM letters l
            JOIN wb_review_policy p ON p.workspace_id=l.workspace_id AND p.source_id=l.source_id AND p.policy='NATIVE_TEXT'
            JOIN wb_source_evidence e ON e.workspace_id=l.workspace_id AND e.source_id=l.source_id
            WHERE l.workspace_id=? AND l.review_status='PENDING' AND e.received_at < ? AND e.posting_eligible=1
            AND NOT EXISTS (SELECT 1 FROM accounts a WHERE a.workspace_id=l.workspace_id AND a.letter_id=l.letter_id
                AND (a.product_code IS NULL OR a.product_code=''))
            AND NOT EXISTS (SELECT 1 FROM wb_review_tasks t WHERE t.workspace_id=l.workspace_id
                AND t.source_id=l.source_id AND t.status='OPEN')
            AND NOT EXISTS (SELECT 1 FROM segments s
                LEFT JOIN wb_segment_rules r ON r.workspace_id=s.workspace_id AND r.segment_id=s.segment_id
                WHERE s.workspace_id=l.workspace_id AND s.letter_id=l.letter_id
                AND NOT (r.condition_kind IS NULL OR r.condition_kind IN ('','base_period','unconditional')
                    OR (r.condition_kind='nonrenewal' AND r.verified_fallback=1)))""",
            (self.workspace, cutoff)).fetchall()
        for lid, version in rows:
            con.execute("UPDATE letters SET review_status='VERIFIED',version=version+1 WHERE workspace_id=? AND letter_id=?",
                        (self.workspace, lid))
            self.audit(con, "migration", "KEEP_HISTORICAL_NATIVE", lid,
                       {"version": version, "reviewStatus": "PENDING"},
                       {"version": version + 1, "reviewStatus": "VERIFIED"})

    def _partial_origins(self,con,sid,draft):
        con.execute("DELETE FROM wb_native_partial_groups WHERE workspace_id=? AND source_id=?",(self.workspace,sid))
        partial=draft.get("nativePartialAccounts") or {}
        for g in draft.get("groups") or []:
            ids=partial.get(g.get("groupId"))
            if not ids:continue
            ends={**(draft.get("segmentEnds") or {}),**(g.get("segmentEnds") or {})}
            terms=[val.segment(s,ends.get(s["segmentId"])) for s in g["segments"]]
            # Record the shared schedule for display for every original account.
            # Only the independently verified subset below can authorize a posting.
            self._group_origin(con,sid,dict(bank=g["bank"],accounts=g["accounts"],segments=terms))
            facts=self._facts(dict(bank=g["bank"],accounts=[a for a in g["accounts"] if a["accountId"] in ids],
                                   segments=terms))
            self._group_origin(con,sid,facts)
            con.execute("INSERT OR IGNORE INTO wb_native_partial_groups VALUES (?,?,?)",
                        (self.workspace,sid,self._fingerprint(facts)))

    def _issuer_draft_idle(self,con,sid,raw,*,pending=False):
        groups=raw.get('groups') or []
        if (not groups or any(not isinstance(g,dict) for g in groups)
                or all(g.get('bank') for g in groups) or raw.get('analysisPending')
                or raw.get('registeredGroups') or raw.get('unassigned')):
            return False
        return bool(con.execute("""SELECT 1 FROM wb_drafts d WHERE d.workspace_id=? AND d.source_id=?
            AND d.active=0 AND d.pending=?
            AND NOT EXISTS(SELECT 1 FROM letters WHERE source_id=d.source_id)
            AND NOT EXISTS(SELECT 1 FROM wb_review_tasks WHERE source_id=d.source_id)
            AND NOT EXISTS(SELECT 1 FROM wb_tombstones WHERE kind='letter' AND owner=d.source_id)""",
            (self.workspace,sid,int(pending))).fetchone())

    def _recover_draft_issuer(self,con,sid,path,raw):
        """Recover a verified signer without submitting the customer's existing draft."""
        if not self._issuer_draft_idle(con,sid,raw):return None
        groups=raw['groups']
        from .rate_workbench_sources import native_evidence
        fresh=native_evidence(path,sid)
        recognised=fresh.get('groups') or []
        if not fresh.get('postingEligible'):
            return self._bilateral_issuer_patch(raw,fresh)
        if (fresh.get('unassigned') or len(recognised)!=len(groups)
                or set(fresh.get('nativePostingGroupIds',()))!={g['groupId'] for g in recognised}
                or (raw.get('bank') and raw['bank']!=fresh.get('bank'))):
            return None
        for before,after in [(raw,fresh),*zip(groups,recognised)]:
            if any(a.get('origin')=='MANUAL' for a in before.get('anchors') or []):
                return None
            if any((before.get(k) or {})!=(after.get(k) or {})
                   for k in ('openingBanks','segmentEnds','segmentRules','clauseRules')):
                return None
        for old,new in zip(groups,recognised):
            if (old.get('groupId')!=new['groupId'] or not new.get('bank')
                    or (old.get('bank') and old['bank']!=new['bank'])):
                return None
            if (not old.get('accounts') or not old.get('segments')
                    or any(not isinstance(a,dict) or not isinstance(a.get('accountId'),str) for a in old['accounts'])
                    or any(not isinstance(s,dict) for s in old['segments'])):
                return None
            facts=self._facts(dict(old,bank=new['bank']))
            recover_source_codes(facts)
            if facts!=self._facts(new):return None
        return fresh

    @staticmethod
    def _bilateral_issuer_patch(raw,fresh):
        """Project only a proven signature onto the old groups; OCR output is not an approval."""
        proof=fresh.get('signerEvidence') or {}
        bank=proof.get('bank')
        if (proof.get('method')!='two_party_signature_v1' or proof.get('status')!='unique'
                or not bank or fresh.get('bank')!=bank or fresh.get('unassigned')):
            return None
        old_groups=raw.get('groups') or []
        new_groups=fresh.get('groups') or []
        if not old_groups or len(old_groups)!=len(new_groups):return None
        def members(group):
            return [(a.get('accountId'),a.get('bankAccount')) for a in group.get('accounts',[])]
        for old,new in zip(old_groups,new_groups):
            if (old.get('groupId')!=new.get('groupId') or not members(old) or members(old)!=members(new)
                    or new.get('bank')!=bank):
                return None
        targets=[raw,*old_groups]
        if any((g.get('bank') and g['bank']!=bank) or
               any(a.get('fieldKey')=='bank' and a.get('origin')=='MANUAL' for a in g.get('anchors',[])) for g in targets):
            return None
        raw=deepcopy(raw)
        targets=[raw,*raw['groups']]
        loc=next((a for a in fresh.get('anchors',[]) if a.get('fieldKey')=='bank' and
                  isinstance(proof.get('page'),int) and a.get('page')==proof['page'] and
                  (a.get('box') or a.get('textRange')) and all(a.get(k)==proof.get(k) for k in ('box','textRange'))),None)
        if loc and loc.get('textRange'):
            page=loc['page']-1
            old_pages=raw.get('previewPages') or []
            new_pages=fresh.get('previewPages') or []
            if not (0<=page<min(len(old_pages),len(new_pages)) and old_pages[page].get('text')==new_pages[page].get('text')):
                loc=None
        for group in targets:
            group['bank']=bank
            group['anchors']=[a for a in group.get('anchors',[]) if a.get('fieldKey')!='bank']
            if loc:group['anchors'].append(dict(loc))
        raw['signerEvidence']=proof
        raw['warnings']=[w for w in raw.get('warnings',[]) if w!='落款机构未能与独立签署字段核实，请核对原件']
        return raw

    def _archive_recognition(self,con,sid,digest,policy,version):
        con.execute("""INSERT INTO wb_recognition_versions(workspace_id,source_id,rule_version,sha256,policy,draft,active,pending)
                    SELECT workspace_id,source_id,?,?,?,draft,active,pending FROM wb_drafts WHERE workspace_id=? AND source_id=?""",
                    (version,digest,policy,self.workspace,sid))

    def _refresh_review_generation(self,con):
        from .rate_workbench_sources import native_evidence
        sources=con.execute("""SELECT p.source_id,p.sha256,p.policy,s.relative_path,p.rule_version
            FROM wb_review_policy p JOIN sources s USING(workspace_id,source_id)
            WHERE p.workspace_id=? AND p.rule_version<? ORDER BY s.rowid""",
            (self.workspace,REVIEW_RULE_VERSION)).fetchall()
        checked_paths=set()
        for sid,sha,old_policy,rel,old_version in sources:
            path=self._blob(rel,sha)
            if path not in checked_paths:
                if not path.is_file() or baseline.sha_file(path)!=sha:
                    raise RuntimeError("原件缺失或摘要不符，无法复核识别依据")
                checked_paths.add(path)
            policy=self._classify(con,sid,sha,path)
            if con.execute(
                    "SELECT 1 FROM wb_discarded_sources WHERE source_id=?",(sid,)).fetchone():
                continue
            raw=self._raw(con,sid)
            if old_policy==policy=='MANUAL':
                if self._issuer_draft_idle(con,sid,raw):
                    self._archive_recognition(con,sid,sha,old_policy,old_version)
                    con.execute("""UPDATE wb_drafts SET pending=1,
                        draft=json_set(draft,'$.pendingSignerRevision',?,'$.analysisPending',json('true'))
                        WHERE workspace_id=? AND source_id=?""",(old_version,self.workspace,sid))
                continue
            recovered=None
            if old_policy==policy:
                fresh=None
                if any(not a.get('productCode') for g in raw.get('groups',[]) for a in g.get('accounts',[])):
                    fresh=native_evidence(path,sid)
                partial=bool(fresh and fresh.get('nativePartialAccounts'))
                if partial:
                    self._partial_origins(con,sid,fresh)
                trusted=con.execute("SELECT 1 FROM wb_native_origins WHERE source_id=? LIMIT 1",(sid,)).fetchone()
                if not trusted and not raw.get("nativePostingGroupIds"):
                    if partial:
                        idle=con.execute("""SELECT 1 FROM wb_drafts d WHERE d.source_id=? AND d.active=0 AND d.pending=0
                            AND NOT EXISTS (SELECT 1 FROM letters l WHERE l.source_id=d.source_id)
                            AND NOT EXISTS (SELECT 1 FROM wb_review_tasks t WHERE t.source_id=d.source_id)
                            AND NOT EXISTS (SELECT 1 FROM wb_tombstones t WHERE t.kind='letter' AND t.owner=d.source_id)""",(sid,)).fetchone()
                        if not idle:continue
                    else:
                        recovered=self._recover_draft_issuer(con,sid,path,raw)
                        if recovered is None:continue
                fresh=recovered or fresh or native_evidence(path,sid)
                # Compare source facts, including conditions and ownership, without
                # treating regenerated preview coordinates as a business change.
                def evidence(draft):
                    groups=[{k:g.get(k) for k in ("groupId","bank","accounts","segments","segmentEnds")}
                            for g in draft.get("groups",[])]
                    return [groups,*[draft.get(k) for k in ("openingBanks","segmentRules","unassigned",
                              "nativePostingGroupIds","nativePartialAccounts","nativeGroupsAfterOwnership","postingEligibleAfterOwnership")]]
                if evidence(raw)==evidence(fresh):continue
            self._archive_recognition(con,sid,sha,old_policy,old_version)
            if recovered is not None:
                recovered.update(filename=self._source(con,sid)['filename'],analysisPending=False)
                self._draft_origins(con,sid,recovered)
                self._native_origins(con,sid,recovered)
                con.execute("UPDATE wb_drafts SET draft=? WHERE workspace_id=? AND source_id=?",
                            (val.json_text(recovered),self.workspace,sid))
                con.execute("UPDATE wb_source_evidence SET posting_eligible=? WHERE workspace_id=? AND source_id=?",
                            (int(recovered.get('postingEligible') is True),self.workspace,sid))
                continue
            active=list(con.execute("SELECT letter_id,version FROM letters WHERE workspace_id=? AND source_id=?",
                                    (self.workspace,sid)))
            if not raw.get("analysisPending"):
                raw["reviewGenerationRefresh"]=True
            if active and not raw.get("auditRecognition"):
                # Old audits can infer actual user edits from the original draft.
                # A later recognition must not convert an unchanged old save into consent.
                raw["auditRecognition"]={k:raw[k] for k in ("bank","groups","accounts","segments","segmentEnds","openingBanks") if k in raw}
            raw.update(reviewPolicy=policy,reviewRequired=policy=="MANUAL",analysisPending=True,
                       nativePostingGroupIds=[],nativeGroupsAfterOwnership=[],postingEligible=False,postingEligibleAfterOwnership=False)
            con.execute("""INSERT INTO wb_drafts VALUES (?,?,?, ?,1) ON CONFLICT(source_id) DO UPDATE SET
                        draft=excluded.draft,pending=1""",(self.workspace,sid,val.json_text(raw),int(bool(active))))
            con.execute("DELETE FROM wb_native_origins WHERE workspace_id=? AND source_id=?",(self.workspace,sid))
            con.execute("DELETE FROM wb_group_origins WHERE workspace_id=? AND source_id=?",(self.workspace,sid))
            con.execute("DELETE FROM wb_trusted_rules WHERE workspace_id=? AND source_id=?",(self.workspace,sid))
            for lid,version in active:
                con.execute("""UPDATE wb_letter_attestations SET eligible=0,basis='UNVERIFIED',issues=?
                               WHERE workspace_id=? AND letter_id=? AND basis='NATIVE_TEXT_MATCH'""",
                            (val.json_text(["原件识别依据已更新，请核对当前工作值"]),self.workspace,lid))
                con.execute("UPDATE letters SET version=version+1 WHERE workspace_id=? AND letter_id=?",(self.workspace,lid))
                self.audit(con,"migration","REVIEW_EVIDENCE_RECLASSIFIED",lid,{"version":version,"policy":old_policy},
                           {"version":version+1,"policy":policy})
            # A previously confirmed human group retains its own approval. Machine
            # sources regain eligibility only from current evidence when the job ends.
            human=con.execute("""SELECT 1 FROM wb_letter_attestations a JOIN letters l USING(letter_id)
                WHERE l.source_id=? AND l.review_status='VERIFIED' AND a.eligible=1 AND
                a.basis IN ('HUMAN_CONFIRMED','HISTORICAL_HUMAN_REVIEW','SOURCE_MATCH') LIMIT 1""",(sid,)).fetchone()
            if not human:
                con.execute("UPDATE wb_source_evidence SET posting_eligible=0 WHERE workspace_id=? AND source_id=?",(self.workspace,sid))

    def _refresh_native_restrictions(self,con):
        from .rate_workbench_sources import native_evidence
        # Only the old all-group text guard could have excluded an entire
        # native source. Re-attest matching current fields without replaying
        # transactions or altering any frozen receipt.
        sources = con.execute("""SELECT s.source_id,s.relative_path,s.sha256 FROM sources s
            JOIN wb_review_policy p USING(workspace_id,source_id)
            WHERE s.workspace_id=? AND p.policy='NATIVE_TEXT'
            AND NOT EXISTS (SELECT 1 FROM wb_native_origins n WHERE n.source_id=s.source_id)
            AND NOT EXISTS (SELECT 1 FROM wb_discarded_sources d WHERE d.source_id=s.source_id)
            AND NOT EXISTS (SELECT 1 FROM wb_drafts d WHERE d.source_id=s.source_id AND d.pending=1)""",(self.workspace,)).fetchall()
        for sid,rel,sha in sources:
            path = self._blob(rel,sha)
            if not path.is_file() or baseline.sha_file(path)!=sha:
                continue
            draft = native_evidence(path,sid,changed_guard_only=True)
            if not draft or not draft.get("nativePostingGroupIds"):
                continue
            self._native_origins(con,sid,draft)
            old = self._raw(con,sid)
            old.update(nativePostingGroupIds=draft["nativePostingGroupIds"],postingEligible=True)
            con.execute("UPDATE wb_drafts SET draft=? WHERE workspace_id=? AND source_id=?",
                        (val.json_text(old),self.workspace,sid))
            for (lid,) in con.execute("SELECT letter_id FROM letters WHERE workspace_id=? AND source_id=?",(self.workspace,sid)):
                letter = self._letter(con,lid)
                matched = con.execute("SELECT 1 FROM wb_native_origins WHERE workspace_id=? AND source_id=? "
                                      "AND semantic_hash=? AND ambiguous=0",(self.workspace,sid,self._semantic(letter))).fetchone()
                if matched:
                    self._attest(con,letter,None,"SAVE","migration")

    def _policy(self,con,sid):
        row = con.execute("SELECT policy FROM wb_review_policy WHERE workspace_id=? AND source_id=?",(self.workspace,sid)).fetchone()
        return row[0] if row else "MANUAL"

    def _classify(self,con,sid,sha,path):
        cached = con.execute("""SELECT p.policy FROM wb_review_policy p JOIN sources s USING(workspace_id,source_id)
            WHERE p.workspace_id=? AND p.sha256=? AND p.rule_version=? AND s.relative_path=? LIMIT 1""",
            (self.workspace,sha,REVIEW_RULE_VERSION,"files/"+path.name)).fetchone()
        if cached:
            policy = cached[0]
        elif path.suffix.lower() in (".doc",".docx",".pdf"):
            from .rate_workbench_native import review_policy
            policy = review_policy(path)
        else:
            policy = "MANUAL"
        if policy not in ("NATIVE_TEXT","MANUAL"):
            raise RuntimeError("原件复核策略无效")
        con.execute("""INSERT INTO wb_review_policy(workspace_id,source_id,sha256,policy,rule_version) VALUES (?,?,?,?,?)
            ON CONFLICT(source_id) DO UPDATE SET sha256=excluded.sha256,policy=excluded.policy,rule_version=excluded.rule_version""",
            (self.workspace,sid,sha,policy,REVIEW_RULE_VERSION))
        return policy

    def _decorate_policy(self,con,packet):
        if not isinstance(packet,dict):
            return packet
        if isinstance(packet.get("warnings"),list):
            packet["warnings"]=business_warnings(packet)
        sid=packet.get("sourceId")
        if sid:
            policy=self._policy(con,sid)
            packet.update(reviewPolicy=policy,reviewRequired=policy=="MANUAL")
            if policy=="NATIVE_TEXT" and packet.get("reviewStatus")=="VERIFIED":
                packet["reviewStatus"]="NOT_REQUIRED"
            elif policy!="NATIVE_TEXT" and packet.get("reviewStatus") in (None,"NOT_REQUIRED"):
                packet["reviewStatus"]="PENDING"
            for sub in (packet.get("groups") or []) + (packet.get("savedGroups") or []):
                if isinstance(sub,dict) and sub.get("letterId"):
                    self._decorate_policy(con,sub)
        return packet

    @staticmethod
    def _account_identity(account):
        return tuple(account.get(k) for k in ("productName","productCode","bankAccount","paymentAccount"))

    @classmethod
    def _semantic(cls,group):
        accounts=sorted([cls._account_identity(a) for a in group["accounts"]],key=val.json_text)
        segments=[(s["effectiveDate"],s["annualRatePct"],s.get("endDateExclusive")) for s in group["segments"]]
        return cls._fingerprint([group["bank"],accounts,segments])

    def _native_origins(self,con,sid,draft):
        self._partial_origins(con,sid,draft)
        if self._policy(con,sid)!="NATIVE_TEXT" or draft.get("reviewPolicy")!="NATIVE_TEXT" or draft.get("analysisPending"):
            return
        permitted=set(draft.get("nativePostingGroupIds") or [])
        for group in draft.get("groups") or []:
            if not isinstance(group,dict) or group.get("groupId") not in permitted:
                continue
            gids=group["groupId"]
            ends={**(draft.get("segmentEnds") or {}),**(group.get("segmentEnds") or {})}
            opening={**(draft.get("openingBanks") or {}),**(group.get("openingBanks") or {})}
            try:
                accounts=[val.account(a) for a in group.get("accounts") or []]
                segments=[val.segment(s,ends.get(s.get("segmentId"))) for s in group.get("segments") or []]
                bank=val.text(group.get("bank"),"bank")
            except WorkbenchError:
                continue
            if not accounts or not segments:
                continue
            key=self._semantic(dict(bank=bank,accounts=accounts,segments=segments))
            self._group_origin(con,sid,dict(bank=bank,accounts=accounts,segments=segments))
            evidence={}
            for a in accounts:
                ident=val.json_text(self._account_identity(a))
                branch=opening.get(a["accountId"]) or ""
                if ident in evidence and evidence[ident]!=branch:
                    evidence[ident]=None
                elif ident not in evidence:
                    evidence[ident]=branch
            payload=val.json_text(evidence)
            con.execute("""INSERT INTO wb_native_origins VALUES (?,?,?,?,?,0)
                ON CONFLICT(source_id,semantic_hash) DO UPDATE SET ambiguous=CASE WHEN
                group_id!=excluded.group_id OR opening_banks!=excluded.opening_banks THEN 1 ELSE ambiguous END""",
                (self.workspace,sid,key,gids,payload))

    def _upgrade_review_policies(self,con,frozen,meta):
        approvals={}
        edited=set()
        for row in con.execute("SELECT actor,action,before_json,after_json FROM wb_audits WHERE workspace_id=? AND after_json IS NOT NULL ORDER BY id",
                               (self.workspace,)):
            obj=self._safe_object(row["after_json"])
            lid=obj.get("letterId")
            if not lid or not all(k in obj for k in ("bank","segments","accounts")):
                continue
            digest=self._fingerprint(self._facts(obj))
            before=self._safe_object(row["before_json"])
            if before.get("letterId")==lid and all(k in before for k in ("bank","segments","accounts")) and self._facts(before)!=self._facts(obj):
                edited.add(lid)
            if row["action"] in ("save","create") and obj.get("reviewStatus")=="VERIFIED":
                approvals[lid]=(digest,row["actor"])
            elif lid in approvals and approvals[lid][0]!=digest:
                approvals.pop(lid)
        legacy_approved=set()
        legacy=frozen/"rate.sqlite3"
        expected=json.loads(meta.get("input_sha256","{}")).get("rate")
        if expected and legacy.is_file() and not legacy.is_symlink() and not any(os.path.lexists(str(legacy)+s) for s in ("-wal","-journal","-shm")) and baseline.sha_file(legacy)==expected:
            with closing(baseline.read_db(legacy)) as old:
                for r in old.execute("""SELECT l.id,l.values_json,v.after_result FROM letters l JOIN reviews v ON l.id=v.document_id
                     WHERE l.status='approved' AND v.action='approve' AND v.version<=l.version"""):
                    proof=self._safe_object(r["after_result"])
                    if proof.get("status")=="approved" and proof.get("values") and proof["values"]==self._safe_object(r["values_json"]):
                        legacy_approved.add(r["id"])
        for source in con.execute("SELECT * FROM sources WHERE workspace_id=? ORDER BY rowid",(self.workspace,)):
            sid,sha=source["source_id"],source["sha256"]
            path=self._blob(source["relative_path"],sha)
            if not path.is_file() or baseline.sha_file(path)!=sha:
                raise RuntimeError("原件缺失或摘要不符，无法回填复核策略")
            previous_policy=con.execute("SELECT policy,sha256 FROM wb_review_policy WHERE source_id=?",(sid,)).fetchone()
            policy=self._classify(con,sid,sha,path)
            if policy=="NATIVE_TEXT":
                from .rate_workbench_sources import native_evidence
                self._native_origins(con,sid,native_evidence(path,sid))
            letters=list(con.execute("SELECT letter_id,version,review_status FROM letters WHERE source_id=?",(sid,)))
            for lid,version,stored in letters:
                doc=self._letter(con,lid)
                digest=self._fingerprint(self._facts(doc))
                proven=(lid in approvals and approvals[lid][0]==digest)
                if not proven and sid in legacy_approved and lid not in edited:
                    proven=bool(con.execute("SELECT 1 FROM wb_group_origins WHERE source_id=? AND content_sha256=?",(sid,digest)).fetchone())
                effective="VERIFIED" if proven else stored
                newly_native=policy=="NATIVE_TEXT" and (not previous_policy or tuple(previous_policy)!=(policy,sha))
                if newly_native or effective!=stored:
                    con.execute("UPDATE letters SET version=version+1,review_status=? WHERE letter_id=?",(effective,lid))
                    self.audit(con,"migration","DOCUMENT_REVIEW_POLICY",lid,dict(version=version,reviewStatus=stored),
                               dict(version=version+1,reviewStatus="NOT_REQUIRED" if policy=="NATIVE_TEXT" else effective,reviewPolicy=policy))
                if policy=="NATIVE_TEXT" or proven:
                    current=self._letter(con,lid)
                    if policy=="NATIVE_TEXT" and effective=="VERIFIED" and (proven or stored=="VERIFIED"):
                        # Preserve an existing human-backed provenance record for these exact values.
                        con.execute("UPDATE wb_letter_attestations SET basis='HISTORICAL_HUMAN_REVIEW' WHERE letter_id=? "
                                    "AND content_sha256=? AND eligible=1 AND basis IN ('HUMAN_CONFIRMED','SOURCE_MATCH')",
                                    (lid,digest))
                    self._attest(con,current,None,"SAVE","migration")

    def _restore_origin_index(self,con,frozen,meta):
        inputs = json.loads(meta.get("input_sha256","{}"))
        if inputs:
            path = frozen/"rate.sqlite3"
            baseline.standalone(path)
            if baseline.sha_file(path)!=inputs.get("rate"):
                raise RuntimeError("升级开户行证据索引需要经验证的原始基线")
            with closing(baseline.read_db(path)) as old:
                for sid,raw in old.execute("SELECT id,values_json FROM letters"):
                    self._legacy_origins(con,sid,self._safe_object(raw))
        for sid,raw in con.execute("SELECT source_id,draft FROM wb_drafts WHERE pending=0"):
            self._draft_origins(con,sid,json.loads(raw))
        con.execute("DELETE FROM wb_account_evidence WHERE workspace_id=?",(self.workspace,))
        for r in con.execute("SELECT l.source_id,a.* FROM accounts a JOIN letters l ON l.letter_id=a.letter_id "
                             "WHERE a.workspace_id=?",(self.workspace,)):
            self._sync_origin(con,r["source_id"],r["account_id"],r["product_name"],r["product_code"],r["bank_account"])

    def _origin(self,con,sid,aid,name,code,number,opening):
        if all(isinstance(v,str) and v.strip() for v in (aid,name,code,number,opening)):
            con.execute("INSERT OR IGNORE INTO wb_account_origins VALUES (?,?,?,?,?,?,?)",
                        (self.workspace,sid,aid,name.strip(),code.strip(),number.strip(),opening.strip()))

    def _legacy_origins(self,con,sid,data):
        accounts = data.get("accounts")
        if not isinstance(accounts,list):
            return
        for i,a in enumerate(accounts):
            if isinstance(a,dict):
                aid = baseline.object_id(self.workspace,sid,"account",i)
                self._origin(con,sid,aid,a.get("holder"),a.get("product_code"),a.get("account"),a.get("opening_bank"))
        original = con.execute("SELECT legacy_status FROM sources WHERE source_id=?",(sid,)).fetchone()
        if not original:
            return
        try:
            bank,groups = baseline.unpack_letter(dict(data,warnings=business_warnings(data)),original[0])
        except baseline.Unmapped:
            return
        for spans,entries in groups.items():
            first = entries[0][0]
            lid = baseline.object_id(self.workspace,sid,"letter",first) if first else sid
            rows = [dict(accountId=baseline.object_id(self.workspace,sid,"account",i),productName=v[0],
                         productCode=v[1],bankAccount=v[2],paymentAccount=v[3]) for i,v in entries]
            segments = [dict(segmentId=baseline.object_id(self.workspace,lid,"segment",j),effectiveDate=d,
                             annualRatePct=r,endDateExclusive=e) for j,(d,r,e) in enumerate(spans)]
            for j,s in enumerate(segments):
                rules = {(a.get("condition_kind"),a.get("verified_fallback") is True)
                         for i,_ in entries if isinstance(a:=accounts[i]["segments"][j],dict) and a.get("condition_kind")}
                if rules:
                    kind,ok = next(iter(rules)) if len(rules)==1 else ("UNRESOLVED",False)
                    self._trusted_rule(con,sid,s["segmentId"],kind,ok)
            self._group_origin(con,sid,dict(bank=bank,accounts=rows,segments=segments))

    def _draft_origins(self,con,sid,draft):
        if draft.get("analysisPending"):
            return
        origins = {}
        for group in [draft,*(draft.get("groups") or [])]:
            if not isinstance(group,dict):
                continue
            opening = {**(draft.get("openingBanks") or {}),**(group.get("openingBanks") or {})}
            ends = {**(draft.get("segmentEnds") or {}),**(group.get("segmentEnds") or {})}
            rules = {**(draft.get("segmentRules") or {}),**(group.get("segmentRules") or {})}
            for ident,rule in rules.items():
                if isinstance(ident,str) and isinstance(rule,dict) and rule.get("conditionKind"):
                    self._trusted_rule(con,sid,ident,rule["conditionKind"],rule.get("verifiedFallback") is True)
            try:
                segs = [val.segment(seg, ends.get(seg.get("segmentId"))) for seg in group.get("segments",[]) if isinstance(seg,dict)]
                acs = [val.account(a) for a in group.get("accounts",[])]
                if acs and segs:
                    self._group_origin(con,sid,dict(bank=val.text(group.get("bank"),"bank"),accounts=acs,segments=segs))
            except WorkbenchError:
                pass  # Incomplete machine fields belong to the draft, never an attestation.
            for a in group.get("accounts",[]):
                if not isinstance(a,dict) or not isinstance(a.get("accountId"),str):
                    continue
                aid = a["accountId"]
                entry = (a.get("productName"),a.get("productCode"),a.get("bankAccount"),opening.get(aid))
                if aid in origins and origins[aid]!=entry:
                    origins[aid] = None
                else:
                    origins[aid] = entry
        for aid,entry in origins.items():
            if entry:
                self._origin(con,sid,aid,*entry)

    def _sync_origin(self,con,sid,aid,name,code,number):
        con.execute("DELETE FROM wb_account_evidence WHERE workspace_id=? AND account_id=?",(self.workspace,aid))
        con.execute("INSERT INTO wb_account_evidence(workspace_id,account_id,opening_bank) SELECT workspace_id,account_id,opening_bank "
                    "FROM wb_account_origins WHERE workspace_id=? AND source_id=? AND account_id=? AND product_name=? "
                    "AND (product_code=? OR product_code='') AND bank_account=?",(self.workspace,sid,aid,name,code,number))

    @staticmethod
    def _facts(group):
        return dict(bank=group["bank"],segments=[{k:s.get(k) for k in ("segmentId","effectiveDate","annualRatePct","endDateExclusive")}
                    for s in group["segments"]],accounts=sorted(({k:a.get(k) for k in
                    ("accountId","productName","productCode","bankAccount","paymentAccount")} for a in group["accounts"]),key=lambda a:a["accountId"]))

    @staticmethod
    def _fingerprint(facts):
        return hashlib.sha256(val.json_text(facts).encode()).hexdigest()

    def _group_origin(self,con,sid,group):
        facts = self._facts(group)
        con.execute("INSERT OR IGNORE INTO wb_group_origins VALUES (?,?,?,?)",
                    (self.workspace,sid,self._fingerprint(facts),val.json_text(facts)))

    def _trusted_rule(self,con,sid,ident,kind,verified):
        kind = kind if isinstance(kind,str) and kind else "UNRESOLVED"
        existing = con.execute("SELECT condition_kind,verified_fallback FROM wb_trusted_rules WHERE source_id=? AND segment_id=?",
                               (sid,ident)).fetchone()
        if existing and tuple(existing)!=(kind,int(verified)):
            kind,verified = "UNRESOLVED",False
        con.execute("INSERT OR REPLACE INTO wb_trusted_rules VALUES (?,?,?,?,?)",(self.workspace,sid,ident,kind,int(verified)))

    def _apply_rules(self,con,letter):
        sid = letter["sourceId"]
        trusted = {r["segment_id"]:r for r in con.execute("SELECT * FROM wb_trusted_rules WHERE workspace_id=? AND source_id=?",
                                                           (self.workspace,sid))}
        grants = self._scope_credits(con,letter)
        origins = [s for r in con.execute("SELECT facts FROM wb_group_origins WHERE source_id=?",(sid,))
                   for s in json.loads(r[0])["segments"]]
        for s in letter["segments"]:
            ident = s["segmentId"]
            rule = trusted.get(ident)
            originals = [v for v in origins if v["segmentId"]==ident]
            if ident in grants:
                grant = grants[ident]
                kind,verified = grant["condition_kind"],grant["verified_fallback"]
                if kind=="unconditional":
                    con.execute("DELETE FROM wb_segment_rules WHERE segment_id=?",(ident,))
                    continue
            elif con.execute("SELECT 1 FROM wb_scope_credits WHERE letter_id=? AND segment_id=?",(letter["letterId"],ident)).fetchone():
                kind,verified = "UNRESOLVED",0
            elif rule:
                kind = rule["condition_kind"]
                verified = int(bool(rule["verified_fallback"]) and s in originals)
            elif originals or not trusted:
                continue
            else:
                kind,verified = "UNRESOLVED",0
            con.execute("INSERT OR REPLACE INTO wb_segment_rules VALUES (?,?,?,?)",(self.workspace,ident,kind,verified))

    def _scope_credits(self,con,letter):
        grants = {}
        ids = sorted(a["accountId"] for a in letter["accounts"])
        segments = {s["segmentId"]:s for s in letter["segments"]}
        for grant in con.execute("SELECT * FROM wb_scope_credits WHERE workspace_id=? AND source_id=? AND letter_id=?",
                                 (self.workspace,letter["sourceId"],letter["letterId"])):
            ident=grant["segment_id"]
            if ids==json.loads(grant["accounts"]) and segments.get(ident)==json.loads(grant["segment"]):
                grants[ident]=grant
        return grants

    @staticmethod
    def _field_values(group):
        values = {"bank":group["bank"]}
        for lane,id_key in (("accounts","accountId"),("segments","segmentId")):
            for item in group[lane]:
                for k,v in item.items():
                    if k!=id_key and (v is not None or k not in ("endDateExclusive","paymentAccount")):
                        values[item[id_key]+"."+k]=v
        return values

    @staticmethod
    def _field_label(field):
        key=field.rsplit(".",1)[-1]
        return {"bank":"落款银行","effectiveDate":"生效日期","annualRatePct":"年利率","endDateExclusive":"到期日",
                "productName":"产品名称","productCode":"产品代码","bankAccount":"银行账号","paymentAccount":"大额支付账号"}.get(key,key)

    def _attest(self,con,letter,previous,action,actor):
        sid,lid = letter["sourceId"],letter["letterId"]
        facts = self._facts(letter)
        digest = self._fingerprint(facts)
        policy=self._policy(con,sid)
        native=con.execute("SELECT opening_banks FROM wb_native_origins WHERE workspace_id=? AND source_id=? "
                           "AND semantic_hash=? AND ambiguous=0",(self.workspace,sid,self._semantic(facts))).fetchone() if policy=="NATIVE_TEXT" else None
        if native:
            opening=json.loads(native[0])
            for a in letter["accounts"]:
                name,code,number,_=self._account_identity(a)
                authority=opening.get(val.json_text(self._account_identity(a)))
                if authority:
                    aid=a["accountId"]
                    self._origin(con,sid,aid,name,code,number,authority)
                    self._sync_origin(con,sid,aid,name,code,number)
                    conflict=con.execute("SELECT opening_bank FROM wb_account_evidence WHERE account_id=?",(aid,)).fetchone()
                    if conflict and conflict[0]!=authority:
                        con.execute("DELETE FROM wb_account_evidence WHERE account_id=?",(aid,))
        prior = con.execute("SELECT * FROM wb_letter_attestations WHERE letter_id=?",(lid,)).fetchone()
        src = con.execute("SELECT e.posting_eligible,s.legacy_status FROM wb_source_evidence e JOIN sources s USING(source_id) "
                          "WHERE e.workspace_id=? AND e.source_id=?",(self.workspace,sid)).fetchone()
        origins = list(con.execute("SELECT content_sha256,facts FROM wb_group_origins WHERE source_id=?",(sid,)))
        current = self._field_values(facts)
        candidates = [self._field_values(json.loads(r["facts"])) for r in origins]
        # Identifiers, not equal-looking account/rate strings, establish the group under review.
        matching = sorted(((len((set(row)&set(current))-{"bank"}),i) for i,row in enumerate(candidates)),reverse=True)
        source_values = {}
        source_group = None
        if matching and matching[0][0] and (len(matching)==1 or matching[0][0]>matching[1][0]):
            source_values=candidates[matching[0][1]]
            source_group=json.loads(origins[matching[0][1]]["facts"])
        raw = self._raw(con,sid)
        grants = self._scope_credits(con,letter)
        needs_grant = not native and raw.get("postingEligibleAfterOwnership") is True and raw.get("postingEligible") is not True
        if grants:
            if isinstance(raw.get("bank"),str) and raw["bank"].strip():
                source_values.setdefault("bank",raw["bank"].strip())
            for part in [raw,*(raw.get("groups") or [])]:
                for a in part.get("accounts",[]) if isinstance(part,dict) else ():
                    try:
                        entry = val.account(a)
                    except WorkbenchError:
                        continue
                    source_values.update(self._field_values(dict(bank=source_values.get("bank"),accounts=[entry],segments=[])))
            for grant in grants.values():
                entry = json.loads(grant["segment"])
                source_values.update({entry["segmentId"]+"."+k:v for k,v in entry.items() if k!="segmentId" and v is not None})
        changed = [key for key,value in current.items() if source_values.get(key)!=value]
        eligible,basis,issues = False,"UNVERIFIED",[]
        names = "、".join(dict.fromkeys(self._field_label(k) for k in changed))
        rules = list(con.execute("SELECT r.condition_kind,r.verified_fallback FROM wb_segment_rules r JOIN segments s "
                                 "ON s.segment_id=r.segment_id WHERE s.letter_id=?",(lid,)))
        missing_segments = ({s["segmentId"] for s in source_group["segments"]} - {s["segmentId"] for s in facts["segments"]}) if source_group else set()
        historical=bool(prior and prior["eligible"] and prior["content_sha256"]==digest and prior["basis"]=="HISTORICAL_HUMAN_REVIEW")
        if policy=="NATIVE_TEXT" and not native and not historical:
            labels="、".join(dict.fromkeys(self._field_label(k) for k in changed))
            issues.append((labels+"与可信电子原文字段不符") if labels else "当前适用组缺少完整、明确的电子原文字段依据")
        elif not native and (not src or not src["posting_eligible"]):
            if policy=="NATIVE_TEXT":
                issues.append("当前组字段与完整、明确的电子原文字段未能一致对应")
            else:
                issues.append("原件中的适用条件或账户归属尚未核实")
        elif needs_grant and (not grants or any(s["segmentId"] not in grants and s["segmentId"]+".annualRatePct" not in source_values
                                               for s in facts["segments"])):
            issues.append("当前逻辑函的利率条款与产品户尚无已核归属凭据")
        elif any(con.execute("SELECT 1 FROM wb_trusted_rules WHERE source_id=? AND segment_id=?",(sid,seg)).fetchone() for seg in missing_segments):
            issues.append("原件所含的附条件利率段尚未完整保留")
        elif any(k!="base_period" and not (k=="nonrenewal" and ok) for k,ok in rules):
            issues.append("存在尚未核实适用条件的利率段")
        elif not letter["accounts"]:
            issues.append("尚无可登记的产品户")
        elif native:
            if prior and prior["basis"]=="NATIVE_TEXT_MATCH" and prior["content_sha256"]==digest:
                return
            eligible,basis = True,"NATIVE_TEXT_MATCH"
        elif prior and prior["eligible"] and prior["content_sha256"]==digest and prior["basis"]!="NATIVE_TEXT_MATCH":
            return  # The original approving actor, version and timestamp are part of the evidence.
        elif letter.get("reviewStatus") in ("VERIFIED", "NOT_REQUIRED") and action=="SAVE":
            # 维护已生效的函：改动直接沿用已确认资格，不再要求再复核一次
            eligible,basis = True,"HUMAN_CONFIRMED"
        elif action=="CONFIRM_REVIEW":
            trusted = [a for g in [raw,*(raw.get("groups") or [])] if isinstance(g,dict)
                       for a in (g.get("anchors") or []) if isinstance(a,dict)]
            evidence = {a["fieldKey"] for a in letter["anchors"] if a["origin"]=="MANUAL" or a in trusted}
            evidence.update(a["fieldKey"] for a in letter.get("pageHints",[]))
            missing = [k for k in changed if k not in evidence]
            if missing:
                labels = "、".join(dict.fromkeys(self._field_label(k) for k in missing))
                issues.append(f"{labels}偏离原件识别值，请定位对应字段后确认")
            elif not source_values and not changed:
                issues.append("缺少当前逻辑函的原件依据")
            else:
                eligible,basis = True,"HUMAN_CONFIRMED"
        elif (previous is None and not needs_grant and any(r["content_sha256"]==digest for r in origins)
              and src["legacy_status"]!="pending" and (policy=="MANUAL" or letter["reviewStatus"]=="VERIFIED")):
            eligible,basis = True,"SOURCE_MATCH"
        else:
            issues.append((names+"已改动，请核实原件后明确确认") if names else "适用范围或工作值已变，请核实原件后明确确认")
        con.execute("INSERT OR REPLACE INTO wb_letter_attestations(workspace_id,letter_id,content_sha256,eligible,basis,actor,version,at,issues) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",(self.workspace,lid,digest,int(eligible),basis,actor,letter["version"],utcnow(),val.json_text(issues)))

    def _posting_status(self,con,lid,accounts):
        row=con.execute("SELECT a.eligible,a.issues,a.basis,e.posting_eligible,l.review_status,p.policy FROM wb_letter_attestations a JOIN letters l USING(letter_id) "
                        "JOIN wb_source_evidence e ON e.source_id=l.source_id LEFT JOIN wb_review_policy p ON p.source_id=l.source_id "
                        "WHERE a.workspace_id=? AND a.letter_id=?",
                        (self.workspace,lid)).fetchone()
        issues = json.loads(row["issues"]) if row else ["当前工作值尚无入账凭据"]
        issues=["原件中的适用条件或账户归属尚未核实" if issue=="缺少已核公章、适用条件或归属的原件凭据" else issue for issue in issues if not is_obsolete_stamp_warning(issue)]
        native=bool(row and row["policy"]=="NATIVE_TEXT" and row["basis"]=="NATIVE_TEXT_MATCH")
        eligible = bool(row and row["eligible"] and (native or (row["posting_eligible"] and row["review_status"]=="VERIFIED")))
        if row and row["eligible"] and not native and not row["posting_eligible"]:
            issues.append("原件票据条件待重新核实")
        if row and not native and row["review_status"]!="VERIFIED" and row["policy"]!="NATIVE_TEXT":
            issues.append("图片或扫描原件的当前字段有待人工复核")
        qualified = 0
        for pos,a in enumerate(accounts,1):
            aid = a["accountId"]
            if not a.get("productCode"):
                issues.append(f"第{pos}户缺少产品代码")
            elif not con.execute("SELECT 1 FROM wb_account_evidence WHERE workspace_id=? AND account_id=?",(self.workspace,aid)).fetchone():
                issues.append(f"第{pos}户缺少与当前账号、产品身份一致的开户行依据")
            elif con.execute("SELECT 1 FROM wb_projection_holds WHERE workspace_id=? AND account_id=?",(self.workspace,aid)).fetchone():
                issues.append(f"第{pos}户的运营主档覆盖尚未核定")
            else:
                qualified += 1
        if eligible and accounts and qualified==len(accounts):
            return "ELIGIBLE",issues
        return ("PARTIAL" if eligible and qualified else "NEEDS_REVIEW"),issues

    @contextmanager
    def connection(self, write=False):
        with closing(sqlite3.connect(self.db, timeout=20)) as con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("PRAGMA trusted_schema=OFF")
            if not write:
                con.execute("PRAGMA query_only=ON")
            con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield con
                con.commit()
            except BaseException:
                con.rollback()
                raise

    def _validate_frozen(self,con,frozen):
        if frozen != frozen.resolve():
            raise RuntimeError("基线备份路径无效")
        with closing(sqlite3.connect(":memory:")) as rebuilt:
            result = baseline.prepare(rebuilt,frozen,self.workspace)
            if baseline.content_hash(con) != result["baseline_sha256"]:
                raise RuntimeError("待启用扩展库与指定备份重建结果不一致")
        for rel,sha in con.execute("SELECT relative_path,sha256 FROM sources"):
            path = self._blob(rel,sha)
            if not path.is_file() or baseline.sha_file(path) != sha:
                raise RuntimeError("当前工作区原件与冻结来源不一致")

    def _seed_runtime(self, con, meta, frozen):
        ws = self.workspace
        con.execute("INSERT INTO wb_source_evidence(workspace_id,source_id,posting_eligible) "
                    "SELECT workspace_id,source_id,0 FROM sources WHERE workspace_id=?", (ws,))
        for source, reason, locator in con.execute("SELECT legacy_id,reason,locator FROM exceptions WHERE workspace_id=? "
                                                 "AND kind='letter' ORDER BY legacy_id,reason,locator",(ws,)):
            pages = list(con.execute("SELECT locator,page_number FROM source_pages WHERE source_id=? ORDER BY locator",(source,)))
            refs = [{"locator":p[0],"page":p[1]} for p in pages]
            cid = baseline.object_id(ws,source,"review",reason+":"+locator)
            self._task(con,source,dict(clauseId=cid,reason=reason,page=refs[0]["page"] if len(refs)==1 else None,
                                        sourceRefs=refs,box=None,textRange=None))
        inputs = json.loads(meta.get("input_sha256","{}"))
        for name in ("rate","transactions","operations"):
            if not inputs:
                continue
            path = frozen / (name+".sqlite3")
            # Access legacy inputs only when their frozen database image is identified.
            if any(os.path.lexists(str(path)+ext) for ext in ("-wal","-shm","-journal")) or baseline.sha_file(path) != inputs[name]:
                raise RuntimeError("冻结源数据库在准备后有变化")
            with closing(baseline.read_db(path)) as old:
                if name == "rate":
                    for r in old.execute("SELECT id,created_at,status,values_json FROM letters"):
                        data = self._safe_object(r["values_json"])
                        if con.execute("SELECT 1 FROM letters WHERE source_id=? LIMIT 1",(r["id"],)).fetchone():
                            try:
                                instant = datetime.fromisoformat(r["created_at"].replace("Z","+00:00"))
                                if instant.tzinfo is None:
                                    raise ValueError("missing timezone")
                            except (AttributeError,TypeError,ValueError):
                                raise RuntimeError("原函收件时间缺失或无效") from None
                        eligible = (r["status"] == "approved" and data.get("is_template") is True
                                    and not business_warnings(data) and not any(data.get(k) for k in
                                      ("conditions","unresolved_clauses","principal","principals","settlement"))
                                    and (data.get("completeness") or {}).get("verified") is not False)
                        con.execute("UPDATE wb_source_evidence SET received_at=?,posting_eligible=? WHERE workspace_id=? AND source_id=?",
                                    (r["created_at"],int(eligible),ws,r["id"]))
                        accounts = data.get("accounts")
                        if not isinstance(accounts,list):
                            continue
                        self._legacy_origins(con,r["id"],data)
                        for i,acc in enumerate(accounts):
                            if isinstance(acc,dict) and isinstance(acc.get("opening_bank"),str) and acc["opening_bank"].strip():
                                ident = baseline.object_id(ws,r["id"],"account",i)
                                current = con.execute("SELECT product_name,product_code,bank_account FROM accounts WHERE account_id=?",(ident,)).fetchone()
                                if current:
                                    self._sync_origin(con,r["id"],ident,*current)
                elif name=="transactions":
                    for (ident,) in con.execute("SELECT DISTINCT legacy_document_id FROM transactions WHERE workspace_id=?",(ws,)):
                        r = old.execute("SELECT created_at,filename FROM documents WHERE id=?",(ident,)).fetchone()
                        if r:
                            try:
                                date = datetime.fromisoformat(r[0].replace("Z","+00:00"))
                                if date.tzinfo is None:
                                    raise ValueError("missing timezone")
                                day = date.astimezone(timezone(timedelta(hours=8))).date().isoformat()
                            except (TypeError,ValueError):
                                raise RuntimeError("原交易维护时间缺失或无效") from None
                            con.execute("INSERT OR IGNORE INTO wb_transaction_batches(workspace_id,batch_id,business_day,created_at,filename,origin) "
                                        "VALUES (?,?,?,?,?,?)",(ws,ident,day,r[0],r[1],"legacy"))
                        else:
                            raise RuntimeError("当前交易原始批次缺失")
                else:
                    self._projection_holds(con,old)

    def _projection_holds(self,con,old):
        by_ref = {}
        for sid,aid,number,holder,bank in con.execute(
                "SELECT l.source_id,a.account_id,a.bank_account,a.product_name,l.bank FROM accounts a "
                "JOIN letters l ON a.letter_id=l.letter_id WHERE l.workspace_id=?", (self.workspace,)):
            by_ref[aid] = (sid,number,holder,bank)
        for kind,ref,raw in old.execute("SELECT kind,id,value FROM objects WHERE kind IN "
                                        "('mapping','account-override','master-account','master-bank')"):
            obj = self._safe_object(raw)
            if kind=="account-override":
                sids = {r[0] for r in obj.get("source_refs",[]) if isinstance(r,list) and r}
                job = old.execute("SELECT value FROM objects WHERE kind='bulk-jobs' AND id=?",(obj.get("job_id"),)).fetchone()
                selected = [it for it in self._safe_object(job[0]).get("items",[]) if isinstance(it,dict) and it.get("id")==ref] if job else []
                numbers = {it["account"] for it in selected if isinstance(it.get("account"),str) and it["account"]}
                targeted = [aid for aid,row in by_ref.items() if (not sids or row[0] in sids) and (not numbers or row[1] in numbers)]
            elif kind=="mapping":
                if not obj.get("holder"):
                    targeted = list(by_ref)
                else:
                    targeted = [aid for aid,(_,num,holder,_) in by_ref.items() if holder==obj["holder"]
                                and (not obj.get("account") or obj["account"]==num)]
            elif kind=="master-bank":
                names = set(obj.get("names") or [])
                if obj.get("institution"):
                    names.add(obj["institution"])
                targeted = [aid for aid,row in by_ref.items() if row[3] in names] if names else list(by_ref)
            else:
                numbers = {v.get("account") for v in (obj.get("fields"),obj.get("last_known")) if isinstance(v,dict) and v.get("account")}
                locator = obj.get("source_locator")
                if isinstance(locator,list) and len(locator)>1 and isinstance(locator[1],str):
                    numbers.add(locator[1])
                targeted = [aid for aid,row in by_ref.items() if row[1] in numbers] if numbers else list(by_ref)
            con.executemany("INSERT OR IGNORE INTO wb_projection_holds VALUES (?,?,?,?)",
                            [(self.workspace,aid,kind,ref) for aid in targeted])

    @staticmethod
    def _safe_object(raw):
        try:
            obj = json.loads(raw or "null")
        except (ValueError,TypeError):
            return {}
        return obj if isinstance(obj,dict) else {}

    def audit(self, con, actor, action, entity_id, before, after):
        con.execute("INSERT INTO wb_audits(workspace_id,actor,action,entity_id,before_json,after_json,at) VALUES (?,?,?,?,?,?,?)",
                    (self.workspace,val.text(actor,"actor",255),action,entity_id,
                     val.json_text(before) if before is not None else None,
                     val.json_text(after) if after is not None else None,utcnow()))

    def replayed(self, con, action, key, request):
        """The stored response for a repeated request, or None when this key is new."""
        key = val.text(key,"Idempotency-Key",250)
        digest = hashlib.sha256(val.json_text(request).encode()).hexdigest()
        row = con.execute("SELECT request_hash,response FROM wb_idempotency WHERE workspace_id=? AND action=? AND key=?",
                          (self.workspace,action,key)).fetchone()
        if not row:
            return None
        if row[0] != digest:
            conflict("相同幂等键已用于不同内容")
        return json.loads(row[1])

    def idempotent(self, con, action, key, request, fn):
        key = val.text(key,"Idempotency-Key",250)
        digest = hashlib.sha256(val.json_text(request).encode()).hexdigest()
        previous = self.replayed(con, action, key, request)
        if previous is not None:
            return previous
        result = fn()
        con.execute("INSERT INTO wb_idempotency VALUES (?,?,?,?,?)",(self.workspace,action,key,digest,val.json_text(result)))
        return result

    def _source(self, con, sid):
        row = con.execute("SELECT * FROM sources WHERE workspace_id=? AND source_id=? AND NOT EXISTS "
                          "(SELECT 1 FROM wb_discarded_sources WHERE source_id=sources.source_id)",(self.workspace,sid)).fetchone()
        if row is None:
            not_found()
        return row

    def _blob(self, rel, digest):
        match = re.fullmatch(r"files/([0-9a-f]{64})\.([a-z0-9]{1,8})",rel)
        if not match or match[1] != digest or self.root.is_symlink() or (self.root/"files").is_symlink():
            raise WorkbenchError(409,"SOURCE_INTEGRITY","原件路径不可用")
        path = self.root/rel
        if path.is_symlink():
            raise WorkbenchError(409,"SOURCE_INTEGRITY","原件引用无效")
        return path

    def _write_blob(self,data,ext,digest):
        rel = "files/"+digest+"."+ext
        path = self._blob(rel,digest)
        path.parent.mkdir(exist_ok=True)
        if not path.exists():
            fd,name = tempfile.mkstemp(dir=path.parent,prefix=".upload-")
            try:
                with os.fdopen(fd,"wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(name,path)
                except FileExistsError:
                    pass
            finally:
                os.unlink(name)
        if not path.is_file() or path.is_symlink() or baseline.sha_file(path) != digest:
            raise WorkbenchError(409,"SOURCE_INTEGRITY","原件摘要不一致")
        return rel,path

    def source_file(self,source_id):
        with self.connection() as con:
            r = self._source(con,source_id)
            path = self._blob(r["relative_path"],r["sha256"])
            if not path.is_file() or baseline.sha_file(path) != r["sha256"]:
                raise WorkbenchError(409,"SOURCE_INTEGRITY","原件缺失或摘要不一致")
            return path,r["filename"],r["sha256"]

    def _seal_date(self, con, sid):
        raw = self._raw(con, sid)
        if 'signedDate' in raw:
            return raw.get('signedDate') or ''
        from .rate_workbench_sources import seal_date_from_draft
        return seal_date_from_draft(raw)

    def _store_seal_date(self, con, sid, payload):
        if not isinstance(payload, dict) or 'signedDate' not in payload:
            return
        value = payload.get('signedDate')
        if value in (None, ''):
            text = ''
        elif isinstance(value, str):
            text = value.strip()
            try:
                datetime.strptime(text, '%Y-%m-%d')
            except ValueError:
                val.invalid('落款时间无效', 'signedDate')
        else:
            val.invalid('落款时间无效', 'signedDate')
        draft = self._raw(con, sid)
        if draft.get('signedDate') == text and 'signedDate' in draft:
            return
        draft['signedDate'] = text
        con.execute("UPDATE wb_drafts SET draft=? WHERE workspace_id=? AND source_id=?",
                    (val.json_text(draft), self.workspace, sid))

    def _raw(self,con,sid):
        source = self._source(con,sid)
        row = con.execute("SELECT draft FROM wb_drafts WHERE workspace_id=? AND source_id=?",(self.workspace,sid)).fetchone()
        if row:
            return json.loads(row[0])
        ext = source["relative_path"].rsplit(".",1)[-1]
        return dict(sourceId=sid,filename=source["filename"],kind=FORMATS.get(ext),recognition="PARTIAL",
                    bank="",segments=[],accounts=[],anchors=[],groups=[],warnings=[])

    def recognition_evidence(self,source_id):
        with self.connection() as con:
            raw=self._raw(con,source_id)
            policy=self._policy(con,source_id)
            return dict(raw,reviewPolicy=policy,reviewRequired=policy=="MANUAL")

    def discard_source(self,source_id,version,*,actor):
        with self.connection(True) as con:
            if con.execute("SELECT 1 FROM wb_discarded_sources WHERE workspace_id=? AND source_id=?",(self.workspace,source_id)).fetchone():
                return
            current=self._draft_view(con,source_id)
            self._check_draft_version(version,current['draftVersion'])
            row=con.execute("SELECT active FROM wb_drafts WHERE workspace_id=? AND source_id=?",(self.workspace,source_id)).fetchone()
            if not row or row[0] or con.execute("SELECT 1 FROM letters WHERE source_id=?",(source_id,)).fetchone():
                conflict("来源已保存或已进入待复核，不能当作上传草稿撤销")
            con.execute("INSERT INTO wb_discarded_sources VALUES (?,?,?,?)",(self.workspace,source_id,actor,utcnow()))
            con.execute("UPDATE wb_drafts SET pending=0 WHERE source_id=?",(source_id,))
            self.audit(con,actor,"discardDraft",source_id,None,{"discarded":True})

    def _unassigned(self,con,sid):
        return [json.loads(r[0]) for r in con.execute("SELECT clause_json FROM wb_review_tasks WHERE workspace_id=? "
                "AND source_id=? AND status='OPEN' ORDER BY rowid",(self.workspace,sid))]

    def draft(self,source_id):
        with self.connection() as con:
            return self._draft_view(con,source_id)

    def _draft_view(self,con,source_id):
        original=self._raw(con,source_id)
        raw = cleaned(original)
        for visible,source in [(raw,original),*zip(raw.get('groups') or [],original.get('groups') or [])]:
            ends={**(original.get('segmentEnds') or {}),**(source.get('segmentEnds') or {})}
            for seg in visible.get('segments') or []:
                if seg.get('segmentId') in ends:seg['endDateExclusive']=ends[seg['segmentId']]
        active = con.execute("SELECT active,pending FROM wb_drafts WHERE workspace_id=? AND source_id=?",(self.workspace,source_id)).fetchone()
        if active is not None and not active['active'] and not active['pending']:
            for group in [raw,*(raw.get('groups') or [])]:
                recover_source_codes(group,original.get('previewPages') or [])
        raw['groups'],raw['draftVersion']=draft_rows.project(con,self.workspace,source_id,raw.get('groups',[]))
        if raw['groups'] and active is not None and not active['active']:
            raw.update({k:raw['groups'][0][k] for k in ('accounts','segments','anchors') if k in raw['groups'][0]})
        if active is None or active[0]:
            raw["unassigned"] = self._unassigned(con,source_id)
        raw["savedGroups"] = [self._letter(con,r[0]) for r in con.execute(
            "SELECT letter_id FROM letters WHERE source_id=? AND workspace_id=? ORDER BY rowid",(source_id,self.workspace))]
        return self._decorate_policy(con,raw)

    @staticmethod
    def _check_draft_version(given,current):
        if type(given) is not int or given!=current:
            raise WorkbenchError(412,"STALE_VERSION","草稿已更新，请重新打开")

    def change_draft_account(self,sid,gid,aid,version,payload,*,actor):
        with self.connection(True) as con:
            original=self._raw(con,sid)
            d=con.execute("SELECT active,pending FROM wb_drafts WHERE workspace_id=? AND source_id=?",(self.workspace,sid)).fetchone()
            before=self._draft_view(con,sid)
            self._check_draft_version(version,before['draftVersion'])
            if not d or d['active'] or d['pending'] or before['savedGroups']:
                raise WorkbenchError(412,"STALE_VERSION","该草稿已变化，请重新打开")
            # The file view prefers a saved human copy. An old editor must not turn
            # its unsubmitted sibling into a competing working group.
            duplicates=con.execute("""SELECT l.letter_id FROM sources selected JOIN sources other
                    ON other.workspace_id=selected.workspace_id AND other.relative_path=selected.relative_path
                    JOIN letters l ON l.source_id=other.source_id WHERE selected.workspace_id=? AND selected.source_id=?
                    AND other.source_id<>selected.source_id""",(self.workspace,sid)).fetchall()
            if any(not self._letter(con,r[0]).get('removedDuplicate') for r in duplicates):
                raise WorkbenchError(412,"STALE_VERSION","同一原件已有保存的账户，请刷新后修改")
            gi=next((i for i,g in enumerate(original.get('groups') or []) if g.get('groupId')==gid),None)
            if gi is None:not_found()
            old=original['groups'][gi]
            pos=next((i for i,a in enumerate(old['accounts']) if a['accountId']==aid),None)
            group=next((g for g in before['groups'] if g.get('groupId')==gid),None)
            current=next((a for a in (group or {}).get('accounts',[]) if a['accountId']==aid),None)
            if pos is None or current is None:not_found()
            update=dict(sourceId=sid,locator=draft_rows.locators(original['groups'])[aid],deleted=payload is None)
            if payload is not None:
                if not isinstance(payload,dict):val.invalid("产品户必须为对象","account")
                if payload.get("accountId",aid)!=aid:val.invalid("账户标识与目标不一致","accountId")
                fields={}
                for k in draft_rows.FIELDS:
                    if k not in payload:continue
                    value=payload[k]
                    if (value or '')==(current.get(k) or '') and (value is None or isinstance(value,str)):continue
                    if k=='paymentAccount' and (value is None or isinstance(value,str) and not value.strip()):
                        value=None
                    else:value=val.text(value,k)
                    if value!=current.get(k):fields[k]=value
                allowed=val.field_keys([current],[])-{'bank'}
                given=val.anchors(payload.get('anchors',[]),allowed,self._pages(original))
                prior={v['fieldKey']:v for v in group.get('anchors',[])}
                anchors={k[len(aid)+1:]:{f:v for f,v in val.items() if f!='fieldKey'} for k,val in given.items() if val!=prior.get(k)}
                if not fields and not anchors:
                    return dict(sourceId=sid,draftVersion=version,letterId=None,savedGroups=[])
                update.update(fields=fields,anchors=anchors)
            self.audit(con,actor,'deleteDraftAccount' if payload is None else 'editDraftAccount',sid,None,update)
            after=self._draft_view(con,sid)
            if not after.get('unassigned') and not self._unassigned(con,sid):
                con.execute("SAVEPOINT materialize_draft_rows")
                try:
                    packet=dict(sourceId=sid,groups=after['groups'],draftVersion=after['draftVersion'])
                    created=self._create_letter(con,sid,packet,actor,row_only=True)
                except WorkbenchError as exc:
                    if exc.status not in (409,422):raise
                    # Other fields may still lack a signer, an account or a usable
                    # term. Keep just the authorized row change until the file is ready.
                    con.execute("ROLLBACK TO materialize_draft_rows")
                else:
                    latest=self._draft_view(con,sid)
                    return dict(sourceId=sid,draftVersion=latest['draftVersion'],letterId=gid,savedGroups=created['groups'])
                finally:
                    con.execute("RELEASE materialize_draft_rows")
            return dict(sourceId=sid,draftVersion=after['draftVersion'],letterId=None,savedGroups=[])

    def _task(self,con,sid,clause):
        if not isinstance(clause,dict):
            val.invalid("未定归属条款格式无效","unassigned")
        cid = val.identifier(clause.get("clauseId"),"clauseId")
        reason = val.text(clause.get("reason") or "待人工确认适用范围","reason",1000)
        inserted=con.execute("INSERT INTO wb_review_tasks(workspace_id,source_id,clause_id,reason,clause_json,status) "
                             "VALUES (?,?,?,?,?,'OPEN') ON CONFLICT(source_id,clause_id) DO NOTHING",
                             (self.workspace,sid,cid,reason,val.json_text(clause))).rowcount
        if inserted:
            self.audit(con,"workbench","openClause",cid,None,{"sourceId":sid})

    def upload_source(self,filename,data,extension,recognize,*,key,actor):
        filename = val.text(filename,"filename",240)
        if "/" in filename or "\\" in filename or filename in (".",".."):
            val.invalid("原件文件名无效","filename")
        ext = extension.lower().lstrip(".") if isinstance(extension,str) else ""
        if ext not in FORMATS or not isinstance(data,bytes) or not 0 < len(data) <= 16*1024*1024:
            val.invalid("原件格式或大小无效","source")
        digest = hashlib.sha256(data).hexdigest()
        with self.connection(True) as con:
            def create():
                sid = val.uuid_id()
                relative,path = self._write_blob(data,ext,digest)
                draft = dict(recognize(path,sid))
                draft.update(sourceId=sid,filename=filename,kind=FORMATS[ext])
                con.execute("INSERT INTO sources VALUES (?,?,?,?,?,?,?)",(self.workspace,sid,0,"draft",filename,digest,relative))
                self._classify(con,sid,digest,path)
                self._native_origins(con,sid,draft)
                self._draft_origins(con,sid,draft)
                con.execute("INSERT INTO wb_drafts VALUES (?,?,?,0,?)",
                            (self.workspace,sid,val.json_text(draft),int(draft.get("analysisPending") is True)))
                con.execute("INSERT INTO wb_source_evidence VALUES (?,?,?,?)",
                            (self.workspace,sid,utcnow(),int(draft.get("postingEligible") is True and not draft.get("analysisPending"))))
                self.audit(con,actor,"upload",sid,None,{"sha256":digest,"filename":filename})
                return self._decorate_policy(con,cleaned(draft))
            return self._decorate_policy(con,self.idempotent(con,"uploadSource",key,[filename,ext,digest],create))

    def pending_recognitions(self,limit=20):
        with self.connection() as con:
            return [r[0] for r in con.execute("SELECT source_id FROM wb_drafts WHERE workspace_id=? AND pending=1 ORDER BY rowid LIMIT ?",
                                              (self.workspace,max(1,min(100,int(limit)))))]

    def recognition_statuses(self, ids, active):
        placeholders = ','.join('?' for _ in ids)
        with self.connection() as con:
            rows = con.execute(f"""
                SELECT d.source_id, d.pending, json_extract(d.draft,'$.recognition') AS recognition, p.policy
                FROM wb_drafts d
                LEFT JOIN wb_review_policy p ON p.workspace_id=d.workspace_id AND p.source_id=d.source_id
                WHERE d.workspace_id=? AND d.source_id IN ({placeholders})
                  AND NOT EXISTS (SELECT 1 FROM wb_discarded_sources x
                                  WHERE x.workspace_id=d.workspace_id AND x.source_id=d.source_id)
                """,(self.workspace,*ids))
            statuses = {}
            for row in rows:
                if row['pending']:
                    state = 'PROCESSING' if row['source_id'] == active else 'QUEUED'
                elif row['recognition'] not in ('EXTRACTED','PARTIAL'):
                    state = 'UNRECOGNIZED'
                elif row['recognition'] == 'EXTRACTED' and row['policy'] == 'NATIVE_TEXT':
                    state = 'COMPLETED'
                else:
                    state = 'NEEDS_REVIEW'
                statuses[row['source_id']] = state
        result = []
        for sid in ids:
            item = {'sourceId':sid, 'status':statuses.get(sid,'UNAVAILABLE')}
            result.append(item)
        return result

    def set_recognition(self,source_id,draft):
        with self.connection(True) as con:
            if con.execute("SELECT 1 FROM wb_discarded_sources WHERE workspace_id=? AND source_id=?",(self.workspace,source_id)).fetchone():
                return None
            source = self._source(con,source_id)
            row = con.execute("SELECT draft,pending,active FROM wb_drafts WHERE workspace_id=? AND source_id=?",(self.workspace,source_id)).fetchone()
            if row is None:
                not_found()
            if not row["pending"]:
                return self._decorate_policy(con,cleaned(json.loads(row["draft"])))
            result = dict(draft)
            previous=json.loads(row["draft"])
            if 'pendingSignerRevision' in previous:
                saved=con.execute("""SELECT draft FROM wb_recognition_versions
                    WHERE workspace_id=? AND source_id=? AND rule_version=?""",
                    (self.workspace,source_id,previous.pop('pendingSignerRevision'))).fetchone()
                if not saved:raise RuntimeError("缺少重新核验前的识别记录")
                original=json.loads(saved[0])
                # A save made while the job was running must win. For an idle
                # unsubmitted scan only the signer is in scope, never the
                # newly OCR'd rates, accounts, posting eligibility or review.
                previous['analysisPending']=original.get('analysisPending',False)
                unchanged=previous==dict(original,analysisPending=original.get('analysisPending',False))
                repaired=None
                if unchanged and self._issuer_draft_idle(con,source_id,original,pending=True):
                    repaired=self._bilateral_issuer_patch(original,result)
                stored=val.json_text(repaired) if repaired else (saved[0] if unchanged else val.json_text(previous))
                con.execute("UPDATE wb_drafts SET draft=?,pending=0 WHERE workspace_id=? AND source_id=?",
                            (stored,self.workspace,source_id))
                return self._decorate_policy(con,cleaned(repaired or (original if unchanged else previous)))
            refreshing=bool(previous.get("reviewGenerationRefresh"))
            versions=None
            if refreshing and row["active"]:
                versions=self._release_auto_groups(con,source_id,previous)
            if previous.get("auditRecognition") and not versions:
                result["auditRecognition"]=previous["auditRecognition"]
            result.update(sourceId=source_id,filename=source["filename"],kind=FORMATS[source["relative_path"].rsplit(".",1)[-1]],analysisPending=False)
            self._draft_origins(con,source_id,result)
            self._native_origins(con,source_id,result)
            con.execute("UPDATE wb_drafts SET draft=?,pending=0 WHERE source_id=?",(val.json_text(result),source_id))
            if not row["active"] or versions:
                con.execute("UPDATE wb_source_evidence SET posting_eligible=? WHERE source_id=?",
                            (int(result.get("postingEligible") is True),source_id))
                self._register_recognized_groups(con,source_id,result,prior_versions=(versions or {}) if refreshing else None)
            else:
                # Late OCR is evidence for the next human review, never an automatic confirmation.
                con.execute("UPDATE wb_source_evidence SET posting_eligible=0 WHERE source_id=?",(source_id,))
                for item in result.get("unassigned",[]):
                    self._task(con,source_id,item)
                native=self._policy(con,source_id)=="NATIVE_TEXT"
                active=list(con.execute("SELECT letter_id,version,review_status FROM letters WHERE source_id=?",(source_id,)))
                if result.get("postingEligible") is True and any(r["review_status"]=="VERIFIED" for r in active):
                    con.execute("UPDATE wb_source_evidence SET posting_eligible=1 WHERE source_id=?",(source_id,))
                for lid,v,stored in active:
                    con.execute("UPDATE letters SET version=version+1 WHERE letter_id=?",(lid,))
                    letter=self._letter(con,lid)
                    self._attest(con,letter,None,"SAVE","recognition")
                    self.audit(con,"recognition","SOURCE_EVIDENCE_READY",lid,dict(version=v),dict(version=v+1))
                    if not refreshing and (native or stored=="VERIFIED"):
                        self._rematch(con,self._numbers(letter),"recognition","source_ready",[lid])
            return self._decorate_policy(con,cleaned(result))

    def _release_auto_groups(self,con,sid,old):
        # A classification upgrade may replace groups originally registered by
        # the worker. Protect manual work anywhere in the same source family.
        lids=set(old.get("registeredGroups") or [])
        if not lids:return None
        versions=dict(con.execute("SELECT letter_id,version FROM letters WHERE workspace_id=? AND source_id=?",(self.workspace,sid)))
        if lids!=set(versions):return None
        modified=con.execute("""SELECT 1 FROM wb_audits a JOIN sources other ON
            coalesce(json_extract(a.after_json,'$.sourceId'),json_extract(a.before_json,'$.sourceId'),a.entity_id)=other.source_id
            JOIN sources original ON original.workspace_id=other.workspace_id AND original.relative_path=other.relative_path
            WHERE original.workspace_id=? AND original.source_id=? AND a.workspace_id=original.workspace_id AND a.actor='admin'
            AND a.action IN ('create','save','editAccount','addAccount','deleteAccount','delete','resolve','keepForReview') LIMIT 1""",
            (self.workspace,sid)).fetchone()
        if modified:return None
        for lid in lids:
            generated=con.execute("""SELECT 1 FROM wb_audits WHERE workspace_id=? AND action='create'
                                    AND actor='recognition' AND entity_id=?""",(self.workspace,lid)).fetchone()
            if not generated:return None
        for lid in lids:
            original=self._letter(con,lid,local_values=True)
            self.audit(con,"migration","REPLACE_AUTOMATIC_RECOGNITION",lid,original,None)
            con.execute("DELETE FROM wb_account_evidence WHERE account_id IN (SELECT account_id FROM accounts WHERE letter_id=?)",(lid,))
            con.execute("DELETE FROM wb_segment_rules WHERE segment_id IN (SELECT segment_id FROM segments WHERE letter_id=?)",(lid,))
            for table in ("wb_anchors","wb_letter_attestations","accounts","segments","letters"):
                con.execute(f"DELETE FROM {table} WHERE letter_id=?",(lid,))
        con.execute("DELETE FROM wb_account_origins WHERE workspace_id=? AND source_id=?",(self.workspace,sid))
        con.execute("UPDATE wb_drafts SET active=0 WHERE workspace_id=? AND source_id=?",(self.workspace,sid))
        return versions

    def _overlap_conflicts(self, con, sid, draft):
        matched = self._matched_periods(con)
        blocked = self._mismatch_periods(con)
        return [item for item in self._overlap_rows(con, sid, draft, include_equal=False)
                if (item["account"], item["period"]) in matched and (item["letterId"], item["period"]) not in blocked]

    @staticmethod
    def _dec_rate(value):
        try:
            d = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return None
        return d if d.is_finite() else None

    def _overlap_rows(self, con, sid, draft, *, include_equal=False):
        top_openings = draft.get("openingBanks") if isinstance(draft.get("openingBanks"), dict) else {}
        wanted = []
        seen = set()
        for group in draft.get("groups") or []:
            if not isinstance(group, dict):
                continue
            grp_openings = group.get("openingBanks") if isinstance(group.get("openingBanks"), dict) else {}
            opening = {**top_openings, **grp_openings}
            bank = group.get("bank") if isinstance(group.get("bank"), str) else ""
            for account in group.get("accounts") or []:
                if not isinstance(account, dict):
                    continue
                aid = account.get("accountId") if isinstance(account.get("accountId"), str) else ""
                named = opening.get(aid) if isinstance(opening.get(aid), str) else ""
                own = account.get("openingBank") if isinstance(account.get("openingBank"), str) else ""
                branch = (named or own or bank).strip() or "未标明支行"
                product = account.get("productName") if isinstance(account.get("productName"), str) else ""
                code = account.get("productCode") if isinstance(account.get("productCode"), str) else ""
                number = account.get("bankAccount") if isinstance(account.get("bankAccount"), str) else ""
                product, code, number = product.strip(), code.strip(), number.strip()
                if not product or not number:
                    continue
                norm_product = display_product_name(product, code).strip() or product
                for seg in group.get("segments") or []:
                    if not isinstance(seg, dict):
                        continue
                    start = seg.get("effectiveDate") if isinstance(seg.get("effectiveDate"), str) else ""
                    rate = seg.get("annualRatePct")
                    dec = self._dec_rate(rate)
                    if not start or dec is None:
                        continue
                    key = (bank_key(branch) or branch, text_key(code), norm_product, number, start)
                    if key in seen:
                        continue
                    seen.add(key)
                    wanted.append((key, branch, norm_product, dec))
        if not wanted:
            return []
        from . import rate_workbench_compare as compare
        letters, accounts_by_lid, segments_by_lid, _, _ = compare._read(con, self.workspace)
        existing = []
        for letter in letters:
            if letter["source_id"] == sid or letter.get("removed_copy"):
                continue
            lid = letter["letter_id"]
            lbank = letter.get("bank") or ""
            for acct in accounts_by_lid.get(lid, ()):
                branch = (acct.get("opening_bank") or lbank or "").strip() or "未标明支行"
                product = (acct.get("product_name") or "").strip()
                code = (acct.get("product_code") or "").strip()
                number = (acct.get("bank_account") or "").strip()
                norm_product = display_product_name(product, code).strip() or product
                for seg in segments_by_lid.get(lid, ()):
                    start = seg.get("effective_date") or ""
                    old_rate = seg.get("annual_rate_pct")
                    old_dec = self._dec_rate(old_rate)
                    if not start or old_dec is None:
                        continue
                    existing.append({
                        "bkey": bank_key(branch) or branch,
                        "branch": branch,
                        "ckey": text_key(code),
                        "norm_product": norm_product,
                        "number": number,
                        "start": start,
                        "old_dec": old_dec,
                        "old_rate": old_rate,
                        "letter_id": lid,
                        "account_id": acct["account_id"],
                    })
        conflicts = []
        noted = set()
        for (bkey, ckey, norm_product, number, start), disp_branch, disp_prod, new_dec in wanted:
            for row in existing:
                if row["number"] != number or row["start"] != start or row["bkey"] != bkey:
                    continue
                same_prod = (ckey and row["ckey"] and ckey == row["ckey"]) or (row["norm_product"] == norm_product)
                if not same_prod:
                    continue
                # Same rate is a confirmation re-upload, not an overwrite conflict.
                if not include_equal and row["old_dec"] == new_dec:
                    continue
                mark = (row["letter_id"], row["account_id"], start)
                if mark in noted:
                    continue
                noted.add(mark)
                conflicts.append({
                    "branch": row["branch"] or disp_branch,
                    "product": row["norm_product"] or disp_prod,
                    "account": number,
                    "period": start,
                    "rate": row["old_rate"],
                    "letterId": row["letter_id"],
                    "accountId": row["account_id"],
                })
        return conflicts

    def _matched_periods(self, con):
        """Account and letter period already reconciled against an imported transaction."""
        from . import rate_workbench_compare as compare
        letters, accounts, segments, transactions, _ = compare._read(con, self.workspace)
        slots = compare._slots(letters, accounts, segments, include_review=True)
        found = set()
        for number, txs in transactions.items():
            for item in compare._compare_transactions(slots.get(number, []), txs):
                if item.result != "MATCH" or not item.slot:
                    continue
                account = (item.tx.get("bank_account") or number or "").strip()
                start = item.slot.get("start") or ""
                if account and start:
                    found.add((account, start))
        return found

    def _mismatch_periods(self, con):
        """Shared periods that already disagree with an imported transaction."""
        from . import rate_workbench_compare as compare
        letters, accounts, segments, transactions, _ = compare._read(con, self.workspace)
        slots = compare._slots(letters, accounts, segments, include_review=True)
        blocked = set()
        for number, txs in transactions.items():
            for item in compare._compare_transactions(slots.get(number, []), txs):
                if item.result in ("MATCH", "MISSING_LETTER") or not item.slot:
                    continue
                start = item.slot.get("start") or ""
                letter_id = item.slot["letter"]["letter_id"]
                if letter_id and start:
                    blocked.add((letter_id, start))
        return blocked

    def _apply_confirmed_rates(self, con, source_id, draft, conflicts, actor):
        """Replace one confirmed account period without touching its other periods or other accounts."""
        rates = {}
        for group in draft.get("groups") or []:
            if not isinstance(group, dict):
                continue
            segments = [seg for seg in group.get("segments") or [] if isinstance(seg, dict)]
            for account in group.get("accounts") or []:
                if not isinstance(account, dict):
                    continue
                number = account.get("bankAccount") if isinstance(account.get("bankAccount"), str) else ""
                number = number.strip()
                for seg in segments:
                    start = seg.get("effectiveDate") if isinstance(seg.get("effectiveDate"), str) else ""
                    rate = seg.get("annualRatePct")
                    if number and start and rate not in (None, ""):
                        rates[(number, start)] = str(rate)
        chosen = {}
        seen_account_days = set()
        applied = []
        for item in conflicts:
            if not isinstance(item, dict):
                continue
            lid, aid, day = item.get("letterId"), item.get("accountId"), item.get("period")
            number = item.get("account") if isinstance(item.get("account"), str) else ""
            norm_num = number.strip()
            rate = rates.get((norm_num, day))
            if isinstance(lid, str) and isinstance(aid, str) and isinstance(day, str) and rate:
                if (norm_num, day) not in seen_account_days:
                    seen_account_days.add((norm_num, day))
                    chosen.setdefault((lid, aid), {})[day] = rate
                applied.append(item)
        if not chosen:
            return []
        # A scan is still a scan after the cover decision: only a trusted
        # electronic original may stand as maintained evidence.
        manual = self._policy(con, source_id) == "NATIVE_TEXT"
        for (lid, aid), days in chosen.items():
            try:
                letter = self._letter(con, lid, local_values=True)
            except WorkbenchError as exc:
                if exc.status != 404:
                    raise
                conflict("原利率函已删除或变更，请刷新后重新上传")
            self._private_rates(con, source_id, letter, aid, days, actor, manual=manual)
        return applied

    def _private_rates(self, con, source_id, letter, aid, days, actor, *, manual):
        """Give one account its own newer letter for the given periods; its other periods and siblings stay."""
        account = next((a for a in letter["accounts"] if a["accountId"] == aid), None)
        if account is None:
            conflict("原利率函已删除或变更，请刷新后重新上传")
        opening = account.get("openingBank") or letter.get("bank") or ""
        new_id = val.uuid_id()
        ordered = sorted(letter["segments"], key=lambda s: s.get("effectiveDate") or "")
        segments = []
        for day, rate in sorted(days.items()):
            current = next((s for s in ordered if s.get("effectiveDate") == day), None)
            if current is None:
                conflict("原利率函已删除或变更，请刷新后重新上传")
            end = current.get("endDateExclusive")
            if not end:
                # On its own the copied period would run open-ended over the
                # account's later periods; it ends where the original next period starts.
                end = next((s["effectiveDate"] for s in ordered if (s.get("effectiveDate") or "") > day), None)
            segments.append(dict(current, segmentId=val.uuid_id(), annualRatePct=rate, endDateExclusive=end))
        after = self._write_group(con, source_id, val.uuid_id(), {
            "bank": letter["bank"], "accounts": [dict(account, accountId=new_id, openingBank=opening)],
            "segments": segments, "anchors": [], "action": "SAVE"}, None)
        if opening:
            con.execute("INSERT OR REPLACE INTO wb_account_evidence VALUES (?,?,?)",
                        (self.workspace, new_id, opening))
        for item in after.get("accounts") or []:
            item["openingBank"] = opening
        if manual:
            self.audit(con, actor, "save", after["letterId"], None, dict(after, operatorChangedAccounts=[new_id]))
        else:
            self._group_origin(con, source_id, after)
            self._attest(con, after, None, "SAVE", "recognition")
            self.audit(con, "recognition", "create", after["letterId"], None, after)
        self._rematch(con, {account["bankAccount"]}, actor, "save", {after["letterId"]})
        return after["letterId"]

    def _retain_overwrite_groups(self, con, sid, draft, allowed):
        """Keep a new rate only when that account and period is confirmed consistent, or is new."""
        blocked = {(item["account"], item["period"]) for item in self._overlap_rows(con, sid, draft, include_equal=True)}
        allowed = set(allowed)
        ends = dict(draft.get("segmentEnds") or {})
        for group in draft.get("groups") or []:
            if isinstance(group, dict):
                ends.update(group.get("segmentEnds") or {})
        kept_groups, used_segments = [], set()
        for group in draft.get("groups") or []:
            if not isinstance(group, dict):
                continue
            segments = [seg for seg in group.get("segments") or [] if isinstance(seg, dict)]
            starts = sorted({seg.get("effectiveDate") for seg in segments if isinstance(seg.get("effectiveDate"), str)})
            buckets = {}
            for account in group.get("accounts") or []:
                if not isinstance(account, dict):
                    continue
                number = account.get("bankAccount") if isinstance(account.get("bankAccount"), str) else ""
                number = number.strip()
                chosen = []
                for seg in segments:
                    start = seg.get("effectiveDate") if isinstance(seg.get("effectiveDate"), str) else ""
                    key = (number, start)
                    if key in blocked and key not in allowed:
                        continue
                    kept = dict(seg)
                    following = next((day for day in starts if day > start), None)
                    if (following and (number, following) in blocked and (number, following) not in allowed
                            and not kept.get("endDateExclusive") and not ends.get(kept.get("segmentId"))):
                        # The letter's next period stays with the old rate, so this one stops there.
                        kept["endDateExclusive"] = following
                    chosen.append(kept)
                if not chosen:
                    continue
                identity = tuple((seg.get("segmentId"), seg.get("endDateExclusive")) for seg in chosen)
                buckets.setdefault(identity, {"accounts": [], "segments": chosen})
                buckets[identity]["accounts"].append(dict(account))
            original_id = group.get("groupId") if isinstance(group.get("groupId"), str) else ""
            for index, bucket in enumerate(buckets.values()):
                item = dict(group)
                item["accounts"] = bucket["accounts"]
                # Each saved letter needs its own segment identifiers once a
                # group is split, otherwise the second letter cannot be registered.
                renamed = {}
                segments = []
                for seg in bucket["segments"]:
                    ident = seg.get("segmentId")
                    if ident in used_segments:
                        fresh_id = val.uuid_id()
                        renamed[ident] = fresh_id
                        seg = dict(seg, segmentId=fresh_id,
                                   endDateExclusive=seg.get("endDateExclusive") or ends.get(ident))
                    used_segments.add(seg.get("segmentId"))
                    segments.append(seg)
                item["segments"] = segments
                if index == 0 and original_id:
                    item["groupId"] = original_id
                else:
                    item["groupId"] = val.uuid_id()
                if isinstance(group.get("anchors"), list):
                    anchors = []
                    for anchor in group["anchors"]:
                        if not isinstance(anchor, dict) or not isinstance(anchor.get("fieldKey"), str):
                            continue
                        owner, _, field = anchor["fieldKey"].partition(".")
                        if owner in renamed:
                            anchor = dict(anchor, fieldKey=renamed[owner] + "." + field)
                        anchors.append(anchor)
                    keys = val.field_keys(item["accounts"], segments)
                    item["anchors"] = [a for a in anchors if a["fieldKey"] in keys]
                kept_groups.append(item)
        draft["groups"] = kept_groups

    def _register_recognized_groups(self,con,sid,draft,*,prior_versions=None,hold_on_overlap=True):
        if draft.get("unassigned"):
            for clause in draft["unassigned"]:
                self._task(con,sid,clause)
            return
        groups=draft.get("groups") or []
        if not groups:
            return
        # 同一段起始日也按落款或上传时间留下。不看旧段是否已经一致，也不改已有核对结果。
        # A partially recognized group remains editable and cannot partially commit its siblings.
        con.execute("SAVEPOINT recognized_groups")
        try:
            payload={"groups":[dict(g,action="SAVE") for g in groups]}
            result=self._create_letter(con,sid,payload,"recognition",prior_versions=prior_versions)
            draft["registeredGroups"]=[g["letterId"] for g in result["groups"]]
            con.execute("UPDATE wb_drafts SET draft=? WHERE source_id=?",(val.json_text(draft),sid))
        except WorkbenchError as exc:
            if exc.status not in (409,422):
                raise
            con.execute("ROLLBACK TO recognized_groups")
        finally:
            con.execute("RELEASE recognized_groups")

    def _letter(self,con,lid,*,declared=(),stored_openings=False,local_values=False):
        row = con.execute("SELECT l.*,s.filename,coalesce(d.pending,0) AS analysis_pending FROM letters l JOIN sources s ON l.source_id=s.source_id "
                          "LEFT JOIN wb_drafts d ON d.source_id=l.source_id "
                          "WHERE l.workspace_id=? AND l.letter_id=?",(self.workspace,lid)).fetchone()
        if not row:
            not_found()
        accounts = [dict(accountId=r["account_id"],productName=r["product_name"],productCode=r["product_code"],
                         bankAccount=r["bank_account"],paymentAccount=r["payment_account"],
                         openingBank=r["opening_bank"] or "")
                    for r in con.execute("SELECT a.*, e.opening_bank FROM accounts a LEFT JOIN wb_account_evidence e "
                                         "ON e.workspace_id=a.workspace_id AND e.account_id=a.account_id "
                                         "WHERE a.letter_id=? ORDER BY a.ordinal",(lid,))]
        segments = [dict(segmentId=r["segment_id"],effectiveDate=r["effective_date"],annualRatePct=r["annual_rate_pct"],
                         endDateExclusive=r["end_date_exclusive"])
                    for r in con.execute("SELECT * FROM segments WHERE letter_id=? ORDER BY ordinal",(lid,))]
        anchors = [json.loads(r[0]) for r in con.execute("SELECT value FROM wb_anchors WHERE letter_id=? ORDER BY field_key",(lid,))]
        receipts=manual_evidence(con,self.workspace,lid=lid)
        saved=manual_accounts(receipts.get(lid,{}),row['source_id'],row['bank'],accounts,segments)
        for a in accounts:
            proof=saved.get(a['accountId'])
            if proof and not stored_openings and a['accountId'] not in declared and 'openingBank' in proof['account']:
                a['openingBank']=proof['account']['openingBank'] or ''
        bank=row['bank'];removed=False
        if not local_values and not declared:
            from . import rate_workbench_copies as copies
            bindings,states=copies.load(con,self.workspace,lid=lid)
            bank,accounts,segments,shared,removed=copies.resolve(bindings,states,lid,bank,accounts,segments)
            saved.update(shared)
            # A sibling deletion or move can hide a field without creating a new
            # manual proof. Return only anchors that can be saved on this detail.
            visible=val.field_keys(accounts,segments)
            anchors=[a for a in anchors if a['fieldKey'] in visible]
        maintained=(set(saved)|set(declared)) & {a['accountId'] for a in accounts}
        if maintained:
            remaining=[a for a in accounts if a['accountId'] not in maintained]
            status,issues=self._posting_status(con,lid,remaining) if remaining else ('',[])
            if remaining and status not in ('ELIGIBLE','PARTIAL'):issues=['其余未维护账户的登记依据仍待核实']
            open_tasks=bool(self._unassigned(con,row['source_id']))
            if open_tasks:issues.append('原件仍有未分配的条款')
            eligible=int(bool(remaining and status in ('ELIGIBLE','PARTIAL')))
            for a in accounts:
                if a['accountId'] not in maintained:continue
                if not a['productCode']:issues.append('已维护的账户缺少产品代码')
                elif con.execute('SELECT 1 FROM wb_projection_holds WHERE workspace_id=? AND account_id=? LIMIT 1',
                                 (self.workspace,a['accountId'])).fetchone():issues.append('账户主档覆盖尚待核实')
                elif not open_tasks:eligible+=1
            posting_status='ELIGIBLE' if not issues and eligible else ('PARTIAL' if eligible else 'NEEDS_REVIEW')
            posting_issues=list(dict.fromkeys(issues))
        else:
            posting_status,posting_issues = self._posting_status(con,lid,accounts)
        detail=dict(letterId=lid,sourceId=row["source_id"],filename=row["filename"],version=row["version"],analysisPending=bool(row["analysis_pending"]),
                    bank=bank,reviewStatus=row["review_status"],accounts=accounts,segments=segments,anchors=anchors,
                    signedDate=self._seal_date(con,row["source_id"]),
                    pageHints=self._page_hints(con,row["source_id"],lid),postingStatus=posting_status,postingIssues=posting_issues)
        if maintained:detail.update(comparisonBasis='MANUAL_SAVE',manualAccountIds=sorted(maintained))
        if removed:detail['removedDuplicate']=True
        for account in accounts:
            mapped = self._account_map(con, account.get("bankAccount"))
            branch = (mapped["branch"] or "").strip() if mapped else ""
            if branch:
                account["openingBank"] = branch
        return self._decorate_policy(con,detail)

    def _page_hints(self,con,sid,lid):
        rows = con.execute("""SELECT m.kind,m.target_id,p.page_number,coalesce(a.letter_id,s.letter_id) AS lid
            FROM migration_map m JOIN source_pages p ON p.source_id=m.legacy_id AND p.locator=m.locator
            LEFT JOIN accounts a ON m.kind='account' AND a.account_id=m.target_id
            LEFT JOIN segments s ON m.kind='segment' AND s.segment_id=m.target_id
            WHERE m.workspace_id=? AND m.legacy_id=? AND coalesce(a.letter_id,s.letter_id) IS NOT NULL
              AND (? IS NULL OR coalesce(a.letter_id,s.letter_id)=?)""",(self.workspace,sid,lid,lid))
        candidates = {}
        for kind,obj,page,owner in rows:
            candidates.setdefault((kind,obj,owner),set()).add(page)
        hints = []
        for (kind,obj,owner), pages in candidates.items():
            if len(pages)!=1:
                continue
            fields = ("productName","productCode","bankAccount","paymentAccount") if kind=="account" else (
                       "effectiveDate","annualRatePct","endDateExclusive")
            hints.extend(dict(fieldKey=obj+"."+field,page=next(iter(pages)),sourceId=sid,letterId=owner) for field in fields)
        return hints

    def page_hints(self,source_id,letter_id=None):
        with self.connection() as con:
            self._source(con,source_id)
            return self._page_hints(con,source_id,letter_id)

    def _overview_payload(self, letter):
        return dict(
            bank=letter.get("bank") or "",
            accounts=[dict(accountId=a.get("accountId"), productName=a.get("productName") or "",
                           productCode=a.get("productCode") or "", bankAccount=a.get("bankAccount") or "",
                           paymentAccount=a.get("paymentAccount"), openingBank=a.get("openingBank") or "")
                      for a in letter.get("accounts") or []],
            segments=[dict(segmentId=s.get("segmentId"), effectiveDate=s.get("effectiveDate"),
                           annualRatePct=s.get("annualRatePct"),
                           endDateExclusive=s.get("endDateExclusive"))
                      for s in letter.get("segments") or []])

    def _publish_overview(self, con, letter):
        lid = letter.get("letterId")
        if not lid:
            return
        payload = self._overview_payload(letter)
        con.execute("""INSERT INTO wb_letter_published(workspace_id,letter_id,bank,payload,version,at)
                       VALUES (?,?,?,?,?,?)
                       ON CONFLICT(letter_id) DO UPDATE SET bank=excluded.bank,payload=excluded.payload,
                         version=excluded.version,at=excluded.at""",
                    (self.workspace, lid, payload["bank"], json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                     int(letter.get("version") or 1), utcnow()))

    def _seed_overview_if_needed(self, con, before):
        """离开总览可见态前固化改前面。还没确认的函不打底，总览先不出现。"""
        if not before or not before.get("letterId"):
            return
        status = before.get("reviewStatus")
        policy = before.get("reviewPolicy")
        visible = status == "VERIFIED" or (policy == "NATIVE_TEXT" and status != "PENDING")
        if visible:
            self._publish_overview(con, before)
            return
        # 待确认、待复核：没有发布过就不打底，总览先不出现这封函。
        if status == "PENDING":
            return
        if con.execute("SELECT 1 FROM wb_letter_published WHERE workspace_id=? AND letter_id=?",
                       (self.workspace, before["letterId"])).fetchone():
            return
        if before.get("accounts") and before.get("segments"):
            self._publish_overview(con, before)

    def _maybe_publish_overview(self, con, letter):
        if not letter:
            return
        status = letter.get("reviewStatus")
        if status == "PENDING":
            return
        if status == "VERIFIED" or letter.get("reviewPolicy") == "NATIVE_TEXT":
            self._publish_overview(con, letter)

    def _overlay_pending_maps(self, con, letter):
        """待确认函按账号部门带出已维护的产品代码、产品名称和支行。"""
        if not isinstance(letter, dict) or letter.get("reviewStatus") != "PENDING":
            return letter
        self._apply_account_maps(con, letter)
        return letter

    def overlay_pending_ledger(self, data):
        if not isinstance(data, dict):
            return data
        maps = {item["bankAccount"]: item for item in self.account_maps()["items"]}

        def overlay_group(group):
            if not isinstance(group, dict):
                return
            branches = []
            pending = group.get("reviewStatus") == "PENDING"
            for item in group.get("accounts") or []:
                account = item.get("account") if isinstance(item, dict) and "account" in item else item
                if not isinstance(account, dict):
                    continue
                mapped = maps.get((account.get("bankAccount") or "").strip()) or {}
                if pending:
                    if mapped.get("productCode"):
                        account["productCode"] = mapped["productCode"]
                    if mapped.get("productName"):
                        account["productName"] = mapped["productName"]
                if mapped.get("branch"):
                    account["openingBank"] = mapped["branch"]
                    branches.append(mapped["branch"])
            if pending and branches and len(set(branches)) == 1:
                group["bank"] = branches[0]
            for member in group.get("fileMembers") or []:
                overlay_group(member)

        for group in data.get("groups") or []:
            overlay_group(group)
        return data

    def get_letter(self,letter_id):
        with self.connection() as con:
            return self._overlay_pending_maps(con, self._letter(con,letter_id))

    def _checked(self,con,lid,version):
        letter = self._letter(con,lid)
        if letter.get('removedDuplicate'):conflict("同一原件的这组账户已删除，请刷新")
        if type(version) is not int or letter["version"] != version:
            raise WorkbenchError(412,"STALE_VERSION","文件已由其他操作更新，请重新读取")
        return letter

    def _free(self,con,kind,ident):
        table,column = {"account":("accounts","account_id"),"segment":("segments","segment_id"),"letter":("letters","letter_id")}[kind]
        if (con.execute(f"SELECT 1 FROM {table} WHERE {column}=?",(ident,)).fetchone()
                or con.execute("SELECT 1 FROM wb_tombstones WHERE kind=? AND id=?",(kind,ident)).fetchone()):
            conflict("对象标识已被使用")

    def _tomb(self,con,kind,ident,owner,snapshot):
        con.execute("INSERT INTO wb_tombstones VALUES (?,?,?,?,?,?)",
                    (self.workspace,kind,ident,owner,val.json_text(snapshot),utcnow()))

    def _pages(self,raw):
        pages = raw.get("previewPages") or []
        known = {p["page"]:p.get("text") for p in pages if isinstance(p,dict) and type(p.get("page")) is int} if isinstance(pages,list) else {}
        n = raw.get("pageCount")
        if not known and type(n) is int and 0 < n <= 4096:
            known = dict.fromkeys(range(1,n+1))
        return known

    def _write_group(self,con,sid,lid,payload,old=None,*,allow_remove=False,restore_empty_codes=(),operator=False,allow_empty_group=False):
        if not isinstance(payload,dict):
            val.invalid("文件必须为对象","letter")
        raw = self._raw(con,sid)
        action = payload.get("action","SAVE")
        if action not in ("CONFIRM_REVIEW","SAVE"):
            val.invalid("未知复核动作","action")
        if old is None:
            # 新导入的利率函识别到已维护账号时，先带入产品代码、产品名称和支行
            self._apply_account_maps(con, payload)
        bank = val.text(payload.get("bank"),"bank")
        # A recovered blank product code is a real incomplete field. Other rows in the
        # same group remain editable, but a new account may not introduce another blank.
        empty_codes = set(restore_empty_codes)
        if old:
            empty_codes.update(a["accountId"] for a in old["accounts"] if not a["productCode"])
        accounts = [val.account(a,keep_missing_code=isinstance(a,dict) and isinstance(a.get("accountId"),str)
                                and a["accountId"] in empty_codes)
                    for a in val.sequence(payload.get("accounts"),"accounts")]
        if not accounts and old is None and not allow_empty_group:
            val.invalid("首次保存至少需要一个产品户","accounts")
        evidence = dict(raw.get("segmentEnds") or {})
        for group in [raw,*(raw.get("groups") or [])]:
            if not isinstance(group,dict):
                continue
            evidence.update(group.get("segmentEnds") or {})
        previous_accounts = {a["accountId"]:a for a in old["accounts"]} if old else {}
        previous_segments = {s["segmentId"]:s for s in old["segments"]} if old else {}
        segments = []
        for item in val.sequence(payload.get("segments"),"segments",limit=200):
            if not isinstance(item,dict):
                val.invalid("利率段格式无效","segments")
            key = val.identifier(item.get("segmentId"),"segmentId")
            if operator:
                # Manual schedules have exactly two business fields. The next
                # start determines the end, including when an old client sends
                # an obsolete third field with the form. A rate-only change keeps
                # the interval already stored on this segment.
                previous = previous_segments.get(key) if old else None
                same_start = previous and (previous.get("effectiveDate") or "") == (item.get("effectiveDate") or "")
                item=dict(item,endDateExclusive=previous.get("endDateExclusive") if same_start else None)
            elif evidence.get(key) and item.get("endDateExclusive") is None:
                item=dict(item,endDateExclusive=evidence[key])
            segments.append(val.segment(item))
        if not segments:
            val.invalid("至少需要一段利率","segments")
        if operator:
            original=old or next((g for g in raw.get("groups",[]) if g.get("groupId")==lid),None)
            if not original and not old and len(raw.get("groups",[]))==1:
                original=raw["groups"][0]
            def starts(rows):
                return sorted((s.get("effectiveDate") or "") for s in rows)
            if original and starts(original.get("segments",[]))==starts(segments):
                # Saving only an account, changing only a rate, or reopening and saving
                # unchanged must not change an explicit limit that came from the letter.
                originals={s['segmentId']:s for s in original.get('segments',[])}
                for s in segments:
                    key=s['segmentId']
                    if key in originals:
                        s['endDateExclusive']=(originals[key].get('endDateExclusive') if old
                                               else originals[key].get('endDateExclusive') or evidence.get(key))
        account_ids = {a["accountId"] for a in accounts}
        segment_ids = {s["segmentId"] for s in segments}
        if len(account_ids) != len(accounts) or len(segment_ids) != len(segments):
            conflict("文件内存在重复的对象标识")
        by_day = {}
        # Previously saved duplicate rows can be retained while editing an account,
        # or removed in the editor. Do not allow a new duplicate on a manual save.
        unchanged = set(_term_signature(previous_segments.values())) & set(_term_signature(segments))
        unchanged_ids = {term[0] for term in unchanged}
        for index, segment in enumerate(segments, 1):
            day = segment["effectiveDate"]
            prior = by_day.setdefault(day, (index, segment))
            first_index, first = prior
            if first_index == index:
                continue
            if (segment["annualRatePct"], segment["endDateExclusive"]) != (first["annualRatePct"], first["endDateExclusive"]):
                val.invalid("同组同一生效日存在冲突的利率或期限","segments")
            if operator and not {first["segmentId"],segment["segmentId"]} <= unchanged_ids:
                val.invalid(f"第 {index} 段与第 {first_index} 段重复，请保留一段","segments")
        if old and not allow_remove and not previous_accounts.keys() <= account_ids:
            val.invalid("一级批改不能遗漏已有账户，请使用删除户操作","accounts")
        for aid in account_ids - previous_accounts.keys():
            self._free(con,"account",aid)
        for seg in segment_ids - previous_segments.keys():
            self._free(con,"segment",seg)
        keys = val.field_keys(accounts,segments)
        anchor_map = val.anchors(payload.get("anchors",[]),keys,self._pages(raw))
        if old:
            # Preserve manual bindings when an edit reloads only automated evidence.
            for prior in old["anchors"]:
                field = prior["fieldKey"]
                if field in keys and prior["origin"] == "MANUAL" and (field not in anchor_map or anchor_map[field]["origin"]=="AUTO"):
                    anchor_map[field] = prior
        status = "VERIFIED" if action=="CONFIRM_REVIEW" else "PENDING"
        if old is None and operator and action=="SAVE":
            # 人工补全后直接生效，不再留在待复核
            status = "VERIFIED"
        if old and action=="SAVE":
            prior=con.execute("SELECT review_status FROM letters WHERE letter_id=?",(lid,)).fetchone()[0]
            same=self._facts(old)==self._facts(dict(bank=bank,segments=segments,accounts=accounts))
            if same and {a["fieldKey"]:a for a in old["anchors"]}==anchor_map:
                status=prior
            elif self._policy(con, sid)=="NATIVE_TEXT":
                # NOT_REQUIRED 只由 _decorate_policy 按文字层策略派生；库内仅允许 PENDING/VERIFIED。
                status=prior
            elif prior=="VERIFIED":
                # 已确认过的函，改利率、改户不再退回上传时的待复核
                status="VERIFIED"
        if status=="VERIFIED":
            self._apply_account_maps(con, payload)
            bank = val.text(payload.get("bank"),"bank")
            accounts = [val.account(a,keep_missing_code=isinstance(a,dict) and isinstance(a.get("accountId"),str)
                                    and a["accountId"] in empty_codes)
                        for a in val.sequence(payload.get("accounts"),"accounts")]
        if status=="VERIFIED" and not raw.get("analysisPending") and not self._unassigned(con,sid) and (
                raw.get("postingEligible") is True or (old is None and operator)):
            con.execute("UPDATE wb_source_evidence SET posting_eligible=1 WHERE workspace_id=? AND source_id=?",(self.workspace,sid))
        if old is None:
            self._free(con,"letter",lid)
            con.execute("INSERT INTO letters VALUES (?,?,?,?,?,1)",(self.workspace,lid,sid,bank,status))
        else:
            con.execute("UPDATE letters SET bank=?,review_status=?,version=version+1 WHERE letter_id=?",(bank,status,lid))
            for aid in previous_accounts.keys()-account_ids:
                self._tomb(con,"account",aid,lid,previous_accounts[aid])
                con.execute("DELETE FROM wb_account_evidence WHERE account_id=?",(aid,))
            for seg in previous_segments.keys()-segment_ids:
                self._tomb(con,"segment",seg,lid,previous_segments[seg])
            con.execute("DELETE FROM wb_anchors WHERE letter_id=?",(lid,))
            con.execute("DELETE FROM accounts WHERE letter_id=?",(lid,))
            con.execute("DELETE FROM segments WHERE letter_id=?",(lid,))
        for i,a in enumerate(accounts,1):
            aid = a["accountId"]
            con.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
                        (self.workspace,aid,lid,i,a["productName"],a["productCode"],a["bankAccount"],a["paymentAccount"]))
            self._sync_origin(con,sid,aid,a["productName"],a["productCode"],a["bankAccount"])
            if operator:
                submitted=payload["accounts"][i-1]
                previous=previous_accounts.get(aid) or {}
                opening=submitted.get('openingBank') if 'openingBank' in submitted else (
                    previous.get('openingBank') if previous.get('bankAccount')==a['bankAccount'] else None)
                if opening is None and 'openingBank' not in submitted:
                    known=con.execute('SELECT opening_bank FROM wb_account_origins WHERE workspace_id=? AND source_id=? AND account_id=? AND bank_account=?',
                                      (self.workspace,sid,aid,a['bankAccount'])).fetchone()
                    if known:opening=known[0]
                if opening is not None:
                    if not isinstance(opening,str):val.invalid('开户行须为文本','openingBank')
                    opening=opening.strip()
                    if opening:
                        con.execute('INSERT OR REPLACE INTO wb_account_evidence VALUES (?,?,?)',(self.workspace,aid,val.text(opening,'openingBank')))
                    else:con.execute('DELETE FROM wb_account_evidence WHERE workspace_id=? AND account_id=?',(self.workspace,aid))
        for i,s in enumerate(segments,1):
            con.execute("INSERT INTO segments VALUES (?,?,?,?,?,?,?)",(self.workspace,s["segmentId"],lid,i,s["effectiveDate"],
                                                                       s["annualRatePct"],s["endDateExclusive"]))
        con.executemany("INSERT INTO wb_anchors VALUES (?,?,?,?)",[(self.workspace,lid,k,val.json_text(a)) for k,a in anchor_map.items()])
        self._store_seal_date(con, sid, payload)
        result = self._letter(con,lid,stored_openings=operator,local_values=True)
        self._apply_rules(con,result)
        if status=="VERIFIED":
            self._remember_account_maps(con, result)
        return result

    def _resolve(self,con,sid,groups,decisions,actor):
        for decision in val.sequence(decisions,"resolutions"):
            if not isinstance(decision,dict):
                val.invalid("待归属决定必须为对象","resolutions")
            cid = val.identifier(decision.get("clauseId"),"clauseId")
            seg = val.identifier(decision.get("segmentId"),"segmentId")
            matches = [g for g in groups if any(s["segmentId"]==seg for s in g["segments"])]
            if len(matches)!=1 or not matches[0]["accounts"]:
                val.invalid("须明确本次所选组、产品户和利率段","segmentId")
            group = matches[0]
            fields = {seg+"."+k for k in ("effectiveDate","annualRatePct","endDateExclusive")}
            binding = [a for a in group["anchors"] if a["fieldKey"] in fields and a["origin"]=="MANUAL"]
            if not binding:
                val.invalid("请先在原件上为所选段标注位置","anchors")
            old = con.execute("SELECT clause_json,status FROM wb_review_tasks WHERE workspace_id=? AND source_id=? AND clause_id=?",
                              (self.workspace,sid,cid)).fetchone()
            if old is None or old["status"]!="OPEN":
                conflict("条款已处理或不属于该来源")
            clause=json.loads(old["clause_json"])
            if type(clause.get("page")) is int:
                binding=[a for a in binding if a["page"]==clause["page"]]
            if not binding:
                val.invalid("手工定位页与所选条款的来源页不一致","anchors")
            self._grant_scope(con,sid,group,seg,cid,clause,binding)
            after = dict(letterId=group["letterId"],segmentId=seg,accountIds=[a["accountId"] for a in group["accounts"]],
                         anchors=binding,version=group["version"],actor=actor)
            con.execute("UPDATE wb_review_tasks SET status='RESOLVED',decision=? WHERE source_id=? AND clause_id=?",
                        (val.json_text(after),sid,cid))
            self.audit(con,actor,"resolve",cid,json.loads(old["clause_json"]),after)
        if decisions and not self._unassigned(con,sid):
            self._release_owned_native_groups(con,sid,groups)

    def _release_owned_native_groups(self,con,sid,submitted):
        raw=self._raw(con,sid)
        if not raw.get('postingEligibleAfterOwnership'):
            return
        scope_ids={c['clauseId'] for c in raw.get('unassigned',[])}
        credited={r[0] for r in con.execute('SELECT clause_id FROM wb_scope_credits WHERE workspace_id=? AND source_id=?',(self.workspace,sid))}
        if not scope_ids or not scope_ids <= credited:
            return
        con.execute("UPDATE wb_source_evidence SET posting_eligible=1 WHERE source_id=? AND workspace_id=?",(sid,self.workspace))
        if self._policy(con,sid)!='NATIVE_TEXT':
            return
        if 'nativeGroupsAfterOwnership' not in raw:
            # Compatibility with a pending draft recognized before this field existed.
            # Never take the client's submitted account list as native evidence.
            from .rate_workbench_sources import native_evidence
            source=self._source(con,sid)
            path=self._blob(source['relative_path'],source['sha256'])
            if not path.is_file() or baseline.sha_file(path)!=source['sha256']:
                return
            raw=native_evidence(path,sid)
        permitted=raw.get('nativeGroupsAfterOwnership') or []
        if not permitted:
            return
        self._native_origins(con,sid,dict(raw,nativePostingGroupIds=permitted))
        # The caller attests and rematches submitted groups in this transaction.
        # A sibling saved earlier must see the resolved source as well.
        submitted_ids={g['letterId'] for g in submitted}
        for row in con.execute("SELECT letter_id FROM letters WHERE workspace_id=? AND source_id=?",(self.workspace,sid)):
            lid=row[0]
            if lid not in submitted_ids:
                letter=self._letter(con,lid)
                self._attest(con,letter,letter,'SAVE','scope_resolution')
                self._rematch(con,self._numbers(letter),'scope_resolution','save',[lid])

    def _grant_scope(self,con,sid,group,ident,cid,clause,binding):
        raw = self._raw(con,sid)
        rule=(raw.get("clauseRules") or {}).get(cid)
        if not isinstance(rule,dict) or rule.get("scopeOnly") is not True:
            return  # Human scope was recorded, but the original does not establish the economic terms.
        kind=rule.get("conditionKind")
        if kind not in ("unconditional","base_period","nonrenewal") or (kind=="nonrenewal" and rule.get("verifiedFallback") is not True):
            return
        fixed=val.segment(dict(segmentId=ident,effectiveDate=rule.get("effectiveDate"),annualRatePct=rule.get("annualRatePct"),
                               endDateExclusive=rule.get("endDateExclusive")))
        actual=next(s for s in group["segments"] if s["segmentId"]==ident)
        if actual!=fixed:
            val.invalid("所选段的日期、利率或期限与该待归属原文不一致","resolutions")
        prior=con.execute("SELECT condition_kind,verified_fallback FROM wb_trusted_rules WHERE source_id=? AND segment_id=?",(sid,ident)).fetchone()
        if prior and (prior[0]!=kind or (kind=="nonrenewal" and not prior[1])):
            val.invalid("所选段已有不同的原件条件依据","resolutions")
        def overlaps(a):
            origin,chosen = clause.get("box"),a.get("box")
            if isinstance(origin,dict) and chosen is not None and all(k in origin for k in ("x","y","width","height")):
                return (max(origin["x"],chosen["x"]) < min(origin["x"]+origin["width"],chosen["x"]+chosen["width"])
                        and max(origin["y"],chosen["y"]) < min(origin["y"]+origin["height"],chosen["y"]+chosen["height"]))
            origin,chosen = clause.get("textRange"),a.get("textRange")
            if isinstance(origin,dict) and chosen is not None and "start" in origin and "end" in origin:
                return max(origin["start"],chosen["start"]) < min(origin["end"],chosen["end"])
            return True
        if not any(overlaps(a) for a in binding):
            val.invalid("手工位置没有覆盖所选条款的原文区域","anchors")
        con.execute("INSERT INTO wb_scope_credits VALUES (?,?,?,?,?,?,?,?,?)",
                    (self.workspace,sid,group["letterId"],ident,cid,val.json_text(sorted(a["accountId"] for a in group["accounts"])),
                     val.json_text(fixed),kind,int(rule.get("verifiedFallback") is True)))
        self._apply_rules(con,group)

    def _check_ownership(self,con,sid,groups,decisions,previous=()):
        if not self._unassigned(con,sid):
            return
        raw = self._raw(con,sid)
        allowed = {}
        for candidate in [*(raw.get("groups") or []),*previous]:
            if not isinstance(candidate,dict):
                continue
            owned = {a["accountId"] for a in candidate.get("accounts",[]) if isinstance(a,dict) and "accountId" in a}
            for segment in candidate.get("segments",[]):
                if isinstance(segment,dict) and "segmentId" in segment:
                    allowed.setdefault(segment["segmentId"],set()).update(owned)
        resolved = {d.get("segmentId") for d in val.sequence(decisions,"resolutions")
                    if isinstance(d,dict) and isinstance(d.get("segmentId"),str)}
        for group in groups:
            ids = {a["accountId"] for a in group["accounts"]}
            for segment in group["segments"]:
                ident = segment["segmentId"]
                if ids and ident not in resolved and not ids <= allowed.get(ident,set()):
                    val.invalid("请明确适用户并在原件上标注此段","resolutions")

    @staticmethod
    def _numbers(*letters):
        return {a["bankAccount"] for letter in letters if letter for a in letter["accounts"]}

    def _copy_numbers(self,con,sid):
        # Independently received copies can carry additional operator-created accounts.
        # Include their physical working keys before and after a logical file mutation;
        # rematch still checks the winning group and its evidence before posting.
        return {r[0] for r in con.execute("""SELECT DISTINCT a.bank_account FROM sources original
            JOIN sources copy ON copy.workspace_id=original.workspace_id AND copy.sha256=original.sha256
                AND copy.relative_path=original.relative_path AND copy.source_id<>original.source_id
            JOIN letters l ON l.workspace_id=copy.workspace_id AND l.source_id=copy.source_id
            JOIN accounts a ON a.workspace_id=l.workspace_id AND a.letter_id=l.letter_id
            WHERE original.workspace_id=? AND original.source_id=?""",(self.workspace,sid))}

    def _bindings(self,con,numbers):
        return self._binding_snapshot(con,self.workspace,numbers) if self._binding_snapshot is not None and numbers else None

    @staticmethod
    def _proposed_numbers(payload):
        if not isinstance(payload,dict) or not isinstance(payload.get("accounts"),list):
            return set()
        return {a["bankAccount"].strip() for a in payload["accounts"] if isinstance(a,dict) and isinstance(a.get("bankAccount"),str)}

    def _rematch(self,con,numbers,actor,reason,touched=(),before=None):
        if numbers:
            if self._binding_snapshot is None:
                self.rematch(con,self.workspace,numbers,actor=actor,reason=reason)
            else:
                self.rematch(con,self.workspace,numbers,actor=actor,reason=reason,touched_letter_ids=touched,before=before)

    def _same_recognized_group(self,item,letter,raw):
        if not isinstance(item,dict) or item.get("action","SAVE")!="SAVE" or item.get("groupId",letter["letterId"])!=letter["letterId"]:
            return False
        accounts=[val.account(a) for a in val.sequence(item.get("accounts"),"accounts")]
        by_account={a['accountId']:a for a in letter['accounts']}
        if any('openingBank' in a and a.get('openingBank')!=by_account.get(a.get('accountId'),{}).get('openingBank')
               for a in item['accounts']):
            return False
        ends=raw.get("segmentEnds") or {}
        segments=[]
        for s in val.sequence(item.get("segments"),"segments"):
            if isinstance(s,dict) and 'endDateExclusive' not in s:
                s=dict(s,endDateExclusive=ends.get(s.get("segmentId")))
            segments.append(val.segment(s))
        given=val.anchors(item.get("anchors",[]),val.field_keys(accounts,segments),self._pages(raw))
        if given and given!={a["fieldKey"]:a for a in letter["anchors"]}:
            return False
        return self._facts(dict(bank=val.text(item.get("bank"),"bank"),accounts=accounts,segments=segments))==self._facts(letter)

    def _create_letter(self,con,sid,payload,actor,*,prior_versions=None,row_only=False):
        raw = self._raw(con,sid)
        if raw.get("kind") not in ("PDF","DOCX","DOC","IMAGE"):
            val.invalid("此原件格式不支持工作台复核","source")
        visible_codes=actor=='admin' and bool(con.execute(
            "SELECT 1 FROM wb_drafts WHERE workspace_id=? AND source_id=? AND active=0 AND pending=0",(self.workspace,sid)).fetchone())
        _,revision,edits=draft_rows.state(con,self.workspace,sid,raw.get('groups') or [])
        if (actor=='admin' and not raw.get('unassigned') and con.execute(
                "SELECT 1 FROM wb_audits WHERE workspace_id=? AND action='commitDraftRows' AND json_extract(after_json,'$.savedOn')=? LIMIT 1",
                (self.workspace,sid)).fetchone()):
            raise WorkbenchError(412,"STALE_VERSION","该草稿已保存，请重新打开文件")
        if actor=='admin' and (edits or 'draftVersion' in payload):
            self._check_draft_version(payload.get('draftVersion'),revision)
        if edits and actor!='admin':
            # A repeated upload must not auto-register fields a person is still completing.
            conflict("该原件有人工工作草稿，请在当前草稿保存")
        multi = "groups" in payload
        items = val.sequence(payload.get("groups"),"groups") if multi else [payload]
        if not items and not (payload.get("keepForReview") is True and raw.get("unassigned")):
            val.invalid("需要可保存的组或待归属条款","groups")
        if raw.get("registeredGroups"):
            # Older clients may submit the recognized values after the worker already saved them.
            # Replay only matching facts; editing an existing letter requires its current version.
            existing=[self._letter(con,lid) for lid in raw["registeredGroups"]]
            if len(existing)!=len(items) or payload.get("resolutions") or any(
                    not self._same_recognized_group(item,letter,raw) for item,letter in zip(items,existing)):
                conflict("利率函已自动登记，修改请使用已保存文件及其当前版本")
            return dict(sourceId=sid,groups=existing,unassigned=self._unassigned(con,sid)) if multi else existing[0]
        numbers = self._copy_numbers(con,sid).union(*(self._proposed_numbers(item) for item in items))
        bindings = self._bindings(con,numbers)
        for item in raw.get("unassigned",[]):
            self._task(con,sid,item)
        con.execute("UPDATE wb_drafts SET active=1 WHERE workspace_id=? AND source_id=?",(self.workspace,sid))
        saved = []
        for group in items:
            if not isinstance(group,dict):
                val.invalid("组格式无效","groups")
            lid = val.identifier(group.get("groupId") or val.uuid_id(),"groupId")
            originals={a['accountId']:a for g in raw.get('groups',[]) for a in g.get('accounts',[])}
            blank_codes={aid for aid,a in originals.items() if not a.get('productCode')}
            submitted_ids={a.get('accountId') for a in group.get('accounts',[]) if isinstance(a,dict)}
            if any(edits[aid]['deleted'] for aid in submitted_ids if aid in edits):
                conflict("草稿中已删除的账户不能重新保存")
            empty=any(e['deleted'] and e['groupId']==lid for e in edits.values())
            if actor=='admin' and group.get("action","SAVE") in ("SAVE","CONFIRM_REVIEW"):
                self._apply_account_maps(con, group)
            letter = self._write_group(con,sid,lid,group,operator=actor=='admin',
                restore_empty_codes=blank_codes if (row_only or edits or
                    (actor=='recognition' and (raw.get('nativePartialAccounts') or {}).get(lid))) else (),
                allow_empty_group=empty)
            if prior_versions and lid in prior_versions:
                con.execute("UPDATE letters SET version=? WHERE workspace_id=? AND letter_id=?",(prior_versions[lid]+1,self.workspace,lid))
                letter=self._letter(con,lid,local_values=True)
            saved.append(letter)
        decisions = payload.get("resolutions",[])
        self._check_ownership(con,sid,saved,decisions)
        self._resolve(con,sid,saved,decisions,actor)
        resolved={r.get('segmentId') for r in decisions}
        related=set()
        original_group={a['accountId']:g.get('groupId') for g in raw.get('groups',[]) for a in g.get('accounts',[])}
        original_groups=set(original_group.values())-{None}
        saved_groups={g['letterId'] for g in saved}
        for i,letter in enumerate(saved):
            action=items[i].get("action","SAVE")
            explicit=action=='CONFIRM_REVIEW' or any(s['segmentId'] in resolved for s in letter['segments'])
            opening_ids={a['accountId'] for a in items[i]['accounts'] if 'openingBank' in a}
            declared=_manual_changes(_recognition_before_create(raw,letter,visible_codes=visible_codes),letter,confirmed=explicit,opening_ids=opening_ids) if actor=='admin' else set()
            if row_only:
                declared={a['accountId'] for a in letter['accounts'] if a['accountId'] in edits and edits[a['accountId']]['fields']}
            elif actor=='admin':
                declared.update(a['accountId'] for a in letter['accounts'] if a['accountId'] in edits and edits[a['accountId']]['fields'])
            # Moving into another identified group (or splitting an identified
            # group) is an actual business edit, even if both rates are equal.
            if actor=='admin':
                for a in letter['accounts']:
                    origin=original_group.get(a['accountId'])
                    if origin and origin!=letter['letterId'] and (origin in saved_groups or letter['letterId'] in original_groups):
                        declared.add(a['accountId'])
            if not declared or (actor=='admin' and action=='SAVE'):
                self._attest(con,letter,None,action,actor)
            saved[i] = self._letter(con,letter["letterId"],declared=declared)
            self._maybe_publish_overview(con, saved[i])
            audit_after=dict(saved[i],operatorChangedAccounts=sorted(declared)) if actor=='admin' else saved[i]
            self.audit(con,actor,"create",letter["letterId"],None,audit_after)
            if declared:related.update(self._invalidate_copies(con,letter['letterId']))
        if edits and saved:
            groups_by_id={g['letterId']:g for g in saved}
            owners=set()
            for aid,edit in edits.items():
                owners.update(edit['sources'])
                if not edit['deleted']:continue
                group=groups_by_id.get(edit['groupId'])
                if not group and len(saved)==1:group=saved[0]
                if group:
                    self._tomb(con,"account",aid,group['letterId'],edit['account'])
                    self.audit(con,actor,"deleteAccount",aid,group,group)
                    related.update(self._invalidate_copies(con,group['letterId']))
            for source in owners:self.audit(con,actor,"commitDraftRows",source,None,{"savedOn":sid})
        if not saved:
            self.audit(con,actor,"keepForReview",sid,None,{"openTasks":len(self._unassigned(con,sid))})
        touched = {g["letterId"] for g in saved}|related
        if prior_versions is None:
            self._rematch(con,numbers | self._numbers(*saved),actor,"create",touched,bindings)
            self._rematch(con,self._numbers(*(g for g in saved if g["reviewStatus"]=="VERIFIED")),actor,"confirm",touched)
        return dict(sourceId=sid,groups=saved,unassigned=self._unassigned(con,sid)) if multi else saved[0]

    def create_letter(self,payload,*,key,actor):
        if not isinstance(payload,dict):
            val.invalid("文件必须为对象","letter")
        sid = val.identifier(payload.get("sourceId"),"sourceId")
        with self.connection(True) as con:
            return self._decorate_policy(con,self.idempotent(con,"createLetter",key,payload,
                    lambda: self._create_letter(con,sid,payload,actor)))

    def save_letter(self,letter_id,version,payload,*,actor):
        with self.connection(True) as con:
            return self._save_letter(con,self._checked(con,letter_id,version),payload,actor)

    def _pending_drop(self, con, letter_id):
        return con.execute("SELECT 1 FROM wb_letter_drops WHERE workspace_id=? AND letter_id=?",
                           (self.workspace, letter_id)).fetchone() is not None

    def _clear_drop(self, con, letter_id):
        con.execute("DELETE FROM wb_letter_drops WHERE workspace_id=? AND letter_id=?",
                    (self.workspace, letter_id))

    def _held_accounts(self, con, letter_id):
        return {row[0] for row in con.execute(
            "SELECT account FROM wb_ledger_holds WHERE workspace_id=? AND letter_id=?",
            (self.workspace, letter_id)) if row[0]}

    def _hold_account(self, con, letter_id, account):
        number = account.strip() if isinstance(account, str) else ""
        if not number:
            return
        con.execute("""INSERT INTO wb_ledger_holds(workspace_id,letter_id,account) VALUES (?,?,?)
                       ON CONFLICT(workspace_id,letter_id,account) DO NOTHING""",
                    (self.workspace, letter_id, number))

    def _clear_holds(self, con, letter_id):
        con.execute("DELETE FROM wb_ledger_holds WHERE workspace_id=? AND letter_id=?",
                    (self.workspace, letter_id))

    def _release_ledger(self, con, numbers):
        from . import rate_workbench_compare as compare
        compare.revoke_stale_postings(con, self.workspace, numbers)

    def _release_after_review(self, con, before, after, action):
        """确认复核，以及已生效函的再次保存，都不改成功台账。下次导入交易表再重判。"""
        if action == "CONFIRM_REVIEW":
            return
        kept = before.get("reviewStatus") in ("VERIFIED", "NOT_REQUIRED") and (after or {}).get("reviewStatus") in ("VERIFIED", "NOT_REQUIRED")
        if self._policy(con, before["sourceId"]) != "NATIVE_TEXT" and not kept:
            return
        self._clear_holds(con, before["letterId"])

    def _defer_letter_drop(self, con, before, actor):
        """整份函先进入待复核，确认复核后再删除。成功台账不在这里改。"""
        self._seed_overview_if_needed(con, before)
        letter_id = before["letterId"]
        for account in self._numbers(before):
            self._hold_account(con, letter_id, account)
        con.execute("UPDATE letters SET review_status='PENDING',version=version+1 WHERE workspace_id=? AND letter_id=?",
                    (self.workspace, letter_id))
        con.execute("""INSERT INTO wb_letter_drops(workspace_id,letter_id,at) VALUES (?,?,?)
                       ON CONFLICT(workspace_id,letter_id) DO UPDATE SET at=excluded.at""",
                    (self.workspace, letter_id, utcnow()))
        self.audit(con, actor, "pendingDelete", letter_id, before, {"reviewStatus": "PENDING", "pendingDelete": True})

    def _save_letter(self,con,before,payload,actor):
        letter_id = before["letterId"]
        action=payload.get("action","SAVE")
        if action == "CONFIRM_REVIEW" and self._pending_drop(con, letter_id):
            self._remove_letter(con, before, actor)
            self._clear_holds(con, letter_id)
            self._clear_drop(con, letter_id)
            return {"letterId": letter_id, "removed": True, "reviewStatus": "VERIFIED"}
        numbers = self._copy_numbers(con,before["sourceId"]) | self._numbers(before) | self._proposed_numbers(payload)
        bindings = self._bindings(con,numbers)
        if action != "CONFIRM_REVIEW":
            self._seed_overview_if_needed(con, before)
        if action != "CONFIRM_REVIEW" and before.get("reviewStatus") in ("VERIFIED", "NOT_REQUIRED"):
            # 已确认函的文件设置不再改支行、产品名称、产品代码和银行账号
            payload = dict(payload, bank=before.get("bank"))
            prior = {a["accountId"]: a for a in before.get("accounts") or []}
            kept = []
            for account in payload.get("accounts") or []:
                if isinstance(account, dict) and account.get("accountId") in prior:
                    old = prior[account["accountId"]]
                    account = dict(account, productName=old.get("productName"), productCode=old.get("productCode"),
                                   bankAccount=old.get("bankAccount"))
                kept.append(account)
            payload["accounts"] = kept
        if action != "CONFIRM_REVIEW" and before.get("reviewStatus") == "PENDING":
            # 账号部门已有该账号时，银行账号保持原值；产品代码、产品名称和支行随后按账号部门带入。
            payload = dict(payload)
            prior = {a["accountId"]: a for a in before.get("accounts") or []}
            kept = []
            for account in payload.get("accounts") or []:
                if isinstance(account, dict) and account.get("accountId") in prior:
                    old = prior[account["accountId"]]
                    mapped = self._account_map(con, old.get("bankAccount"))
                    if mapped:
                        account = dict(account, bankAccount=old.get("bankAccount"))
                kept.append(account)
            payload["accounts"] = kept
        if action == "CONFIRM_REVIEW" or before.get("reviewStatus") in ("VERIFIED", "NOT_REQUIRED", "PENDING"):
            self._apply_account_maps(con, payload)
        after = self._write_group(con,before["sourceId"],letter_id,payload,before,operator=actor=='admin')
        decisions = payload.get("resolutions",[])
        self._check_ownership(con,before["sourceId"],[after],decisions,[before])
        self._resolve(con,before["sourceId"],[after],decisions,actor)
        opening_ids={a['accountId'] for a in payload['accounts'] if 'openingBank' in a}
        declared=_manual_changes(before,after,confirmed=action=='CONFIRM_REVIEW' or bool(decisions),opening_ids=opening_ids) if actor=='admin' else set()
        if not declared and not before.get('manualAccountIds'):self._attest(con,after,before,action,actor)
        after=self._letter(con,letter_id,declared=declared)
        self._maybe_publish_overview(con, after)
        audit_after=dict(after,operatorChangedAccounts=sorted(declared)) if actor=='admin' else after
        self.audit(con,actor,"save",letter_id,before,audit_after)
        related=self._invalidate_copies(con,letter_id) if declared else set()
        self._rematch(con,numbers | self._numbers(after),actor,"confirm" if payload.get("action")=="CONFIRM_REVIEW" else "save",
                      {letter_id}|related,bindings)
        self._release_after_review(con, before, after, action)
        return self._letter(con,letter_id) if related else after

    def _same_as_published(self, con, letter):
        row = con.execute("SELECT payload FROM wb_letter_published WHERE workspace_id=? AND letter_id=?",
                          (self.workspace, letter["letterId"])).fetchone()
        if not row:
            return False
        try:
            published = json.loads(row[0])
        except (TypeError, ValueError):
            return False
        return isinstance(published, dict) and self._facts(letter) == self._facts(published)

    def _cancel_letter_drop(self, con, before, actor):
        """待复核里再次删除，取消这次整份函删除。利率函保留；没有其他改动时回到已复核。"""
        letter_id = before["letterId"]
        self._clear_drop(con, letter_id)
        unchanged = self._same_as_published(con, before)
        if unchanged:
            con.execute("UPDATE letters SET review_status='VERIFIED',version=version+1 WHERE workspace_id=? AND letter_id=?",
                        (self.workspace, letter_id))
            self._clear_holds(con, letter_id)
            status = "VERIFIED"
        else:
            con.execute("UPDATE letters SET version=version+1 WHERE workspace_id=? AND letter_id=?",
                        (self.workspace, letter_id))
            status = before.get("reviewStatus") or "PENDING"
        self.audit(con, actor, "cancelDelete", letter_id, before, {"pendingDelete": False, "reviewStatus": status})

    def delete_letter(self,letter_id,version,*,actor):
        """整份函直接删除，不再进入待复核。页面上会先做两次确认。"""
        with self.connection(True) as con:
            before = self._checked(con,letter_id,version)
            self._remove_letter(con, before, actor)
            self._clear_holds(con, before["letterId"])

    def _remove_letter(self, con, before, actor):
        letter_id = before["letterId"]
        numbers = self._copy_numbers(con,before["sourceId"]) | self._numbers(before)
        bindings = self._bindings(con,numbers)
        for a in before["accounts"]:
            self._tomb(con,"account",a["accountId"],letter_id,a)
            con.execute("DELETE FROM wb_account_evidence WHERE account_id=?",(a["accountId"],))
        for s in before["segments"]:
            self._tomb(con,"segment",s["segmentId"],letter_id,s)
        self._tomb(con,"letter",letter_id,before["sourceId"],before)
        con.execute("DELETE FROM wb_letter_attestations WHERE letter_id=?",(letter_id,))
        con.execute("DELETE FROM wb_letter_published WHERE letter_id=?",(letter_id,))
        for table in ("wb_anchors","accounts","segments","letters"):
            con.execute(f"DELETE FROM {table} WHERE letter_id=?",(letter_id,))
        self.audit(con,actor,"delete",letter_id,before,None)
        self._clear_holds(con, letter_id)
        self._clear_drop(con, letter_id)
        related=self._invalidate_copies(con,letter_id) if actor=='admin' else set()
        self._rematch(con,numbers,actor,"delete",{letter_id}|related,bindings)

    def _supersede_rates(self, con, conflicts, actor):
        grouped = {}
        for item in conflicts:
            if not isinstance(item, dict):
                continue
            lid, aid, day = item.get("letterId"), item.get("accountId"), item.get("period")
            if not isinstance(lid, str) or not isinstance(aid, str) or not isinstance(day, str):
                continue
            grouped.setdefault(lid, {}).setdefault(aid, set()).add(day)
        for lid, by_account in grouped.items():
            try:
                letter = self._letter(con, lid, local_values=True)
            except WorkbenchError:
                continue
            if letter.get("removedDuplicate"):
                continue
            account_ids = [a["accountId"] for a in letter["accounts"]]
            days = set()
            for values in by_account.values():
                days |= values
            drop_days = {day for day in days if account_ids and all(day in by_account.get(aid, ()) for aid in account_ids)}
            detach = {aid for aid, values in by_account.items() if any(day not in drop_days for day in values)}
            ordered_orig = sorted(letter["segments"], key=lambda s: s.get("effectiveDate") or "")

            def _capped_segments(excluded_days, *, fresh_ids=False):
                out, id_pairs = [], []
                for s in ordered_orig:
                    s_day = s["effectiveDate"]
                    if s_day in excluded_days:
                        continue
                    seg_copy = dict(s)
                    next_orig = next((x["effectiveDate"] for x in ordered_orig if (x.get("effectiveDate") or "") > s_day), None)
                    if next_orig and next_orig in excluded_days:
                        cur_end = seg_copy.get("endDateExclusive")
                        if not cur_end or cur_end > next_orig:
                            seg_copy["endDateExclusive"] = next_orig
                    if fresh_ids:
                        new_seg_id = val.uuid_id()
                        id_pairs.append((s["segmentId"], new_seg_id))
                        seg_copy["segmentId"] = new_seg_id
                    out.append(seg_copy)
                return out, id_pairs

            # Preserve un-superseded periods for any detached account on a multi-period shared letter.
            status_row = con.execute(
                "SELECT review_status FROM letters WHERE workspace_id=? AND letter_id=?",
                (self.workspace, lid),
            ).fetchone()
            stored_status = status_row[0] if status_row else None
            for aid in sorted(detach):
                acct_obj = next((a for a in letter["accounts"] if a["accountId"] == aid), None)
                if acct_obj is None:
                    continue
                acct_dropped = by_account.get(aid, set())
                kept_segs, seg_id_pairs = _capped_segments(acct_dropped, fresh_ids=True)
                if not kept_segs:
                    continue
                opening = acct_obj.get("openingBank") or letter.get("bank") or ""
                new_aid = val.uuid_id()
                split_doc = self._write_group(con, letter["sourceId"], val.uuid_id(), {
                    "bank": letter["bank"],
                    "accounts": [dict(acct_obj, accountId=new_aid, openingBank=opening)],
                    "segments": kept_segs,
                    "anchors": [],
                    "action": "SAVE",
                }, None)
                for old_sid, new_sid in seg_id_pairs:
                    con.execute(
                        """INSERT OR REPLACE INTO wb_segment_rules(workspace_id,segment_id,condition_kind,verified_fallback)
                           SELECT workspace_id, ?, condition_kind, verified_fallback FROM wb_segment_rules
                           WHERE workspace_id=? AND segment_id=?""",
                        (new_sid, self.workspace, old_sid),
                    )
                if opening:
                    con.execute("INSERT OR REPLACE INTO wb_account_evidence VALUES (?,?,?)", (self.workspace, new_aid, opening))
                for item in split_doc.get("accounts") or []:
                    item["openingBank"] = opening
                if stored_status in ("PENDING", "VERIFIED"):
                    con.execute("UPDATE letters SET review_status=? WHERE workspace_id=? AND letter_id=?",
                                (stored_status, self.workspace, split_doc["letterId"]))
                self.audit(con, actor, "save", split_doc["letterId"], None,
                           dict(split_doc, operatorChangedAccounts=[new_aid]))
                split_full = self._letter(con, split_doc["letterId"], local_values=True)
                self._publish_overview(con, split_full)
                self._rematch(con, {acct_obj["bankAccount"]}, actor, "save", {split_doc["letterId"]})

            remaining_segments, _ = _capped_segments(drop_days, fresh_ids=False)
            remaining_accounts = [a for a in letter["accounts"] if a["accountId"] not in detach]
            if not remaining_accounts or not remaining_segments:
                self._remove_letter(con, letter, actor)
                continue
            if not drop_days and not detach:
                continue
            before_numbers = self._numbers(letter)
            valid_keys = val.field_keys(remaining_accounts, remaining_segments)
            filtered_anchors = [
                a for a in (letter.get("anchors") or [])
                if isinstance(a, dict) and a.get("fieldKey") in valid_keys
            ]
            after = self._write_group(con, letter["sourceId"], lid, {
                "bank": letter["bank"], "accounts": remaining_accounts, "segments": remaining_segments,
                "anchors": filtered_anchors, "action": "SAVE"}, letter, allow_remove=True)
            rem_openings = {a["accountId"]: (a.get("openingBank") or "") for a in remaining_accounts}
            for rem_aid, rem_op in rem_openings.items():
                if rem_op:
                    con.execute("INSERT OR REPLACE INTO wb_account_evidence VALUES (?,?,?)",
                                (self.workspace, rem_aid, rem_op))
            if stored_status in ("PENDING", "VERIFIED"):
                con.execute("UPDATE letters SET review_status=? WHERE workspace_id=? AND letter_id=?",
                            (stored_status, self.workspace, lid))
            after = self._letter(con, lid, local_values=True)
            for item in after.get("accounts") or []:
                if not item.get("openingBank") and rem_openings.get(item["accountId"]):
                    item["openingBank"] = rem_openings[item["accountId"]]
            self._publish_overview(con, after)
            self.audit(con, actor, "save", lid, letter,
                       dict(after, operatorChangedAccounts=[a["accountId"] for a in after.get("accounts") or []]))
            self._rematch(con, before_numbers | self._numbers(after), actor, "save", {lid})

    def resolve_overwrite(self, source_id, accept, *, actor, key):
        sid = val.identifier(source_id, "sourceId")
        if accept is not True and accept is not False:
            val.invalid("请确认是否覆盖", "accept")
        with self.connection(True) as con:
            return self.idempotent(con, "resolveOverwrite", key, [sid, accept],
                                   lambda: self._resolve_overwrite(con, sid, accept, actor))

    def _resolve_overwrite(self, con, sid, accept, actor):
        if con.execute("SELECT 1 FROM wb_discarded_sources WHERE workspace_id=? AND source_id=?",
                       (self.workspace, sid)).fetchone():
            if accept:
                conflict("这次上传已选择不覆盖，请重新上传利率函")
            return {"accepted": False, "resolved": True}
        raw = self._raw(con, sid)
        conflicts = raw.get("overwriteConfirm") or []
        if not isinstance(conflicts, list) or not conflicts:
            decided = raw.get("overwriteDecision")
            if decided is not None and decided is not accept:
                conflict("这次上传已选择覆盖，请刷新查看")
            saved = con.execute("SELECT 1 FROM letters WHERE workspace_id=? AND source_id=?",
                                (self.workspace, sid)).fetchone()
            return {"accepted": bool(saved), "resolved": True}
        raw.pop("overwriteConfirm", None)
        con.execute("UPDATE wb_drafts SET draft=?,pending=0 WHERE workspace_id=? AND source_id=?",
                    (val.json_text(raw), self.workspace, sid))
        if not accept:
            if con.execute("SELECT 1 FROM letters WHERE workspace_id=? AND source_id=?",
                           (self.workspace, sid)).fetchone():
                conflict("利率函已登记，不能撤回这次上传")
            con.execute("INSERT INTO wb_discarded_sources VALUES (?,?,?,?)",
                        (self.workspace, sid, actor, utcnow()))
            self.audit(con, actor, "discardDraft", sid, None, {"discarded": True, "overwrite": False})
            return {"accepted": False, "resolved": True}
        fresh = self._raw(con, sid)
        # 客户口径：覆盖只落地弹窗里「已与交易一致」的时段；未确认重叠继续拦截。
        confirmed = set()
        for item in conflicts:
            if not isinstance(item, dict):
                continue
            number = item.get("account") if isinstance(item.get("account"), str) else ""
            day = item.get("period") if isinstance(item.get("period"), str) else ""
            number, day = number.strip(), day.strip()
            if number and day:
                confirmed.add((number, day))
        applied = self._apply_confirmed_rates(con, sid, fresh, conflicts, actor)
        # 一致段已由 _apply_confirmed_rates 落库时不再放入 allowed，避免同一上传再登记一份；
        # 若拆函写入未成功，则仅放行弹窗确认集合，其余重叠仍拦截。
        self._retain_overwrite_groups(con, sid, fresh, () if applied else confirmed)
        fresh["overwriteDecision"] = True
        con.execute("UPDATE wb_drafts SET draft=?,pending=0 WHERE workspace_id=? AND source_id=?",
                    (val.json_text(fresh), self.workspace, sid))
        self._register_recognized_groups(con, sid, fresh, hold_on_overlap=False)
        if applied:
            self._supersede_rates(con, applied, actor)
        if not applied and not fresh.get("registeredGroups") and not con.execute(
                "SELECT 1 FROM letters WHERE workspace_id=? AND source_id=?", (self.workspace, sid)).fetchone():
            conflict("新的利率函还不能登记，请先补全后再覆盖")
        return {"accepted": True, "resolved": True}

    def _account_change(self,con,lid,aid,version,payload,action,actor,*,adjust_ledger=True):
        before = self._checked(con,lid,version)
        numbers = self._copy_numbers(con,before["sourceId"]) | self._numbers(before)
        if isinstance(payload,dict) and isinstance(payload.get("bankAccount"),str):
            numbers.add(payload["bankAccount"].strip())
        bindings = self._bindings(con,numbers)
        existing = {a["accountId"]:a for a in before["accounts"]}
        if action != "add" and aid not in existing:
            not_found()
        if action == "add" and aid in existing:
            conflict("产品户标识已存在")
        self._seed_overview_if_needed(con, before)
        body = dict(before,action="SAVE")
        removed_account = ""
        if action == "delete":
            removed_account = existing[aid].get("bankAccount") or ""
            del existing[aid]
            keys = val.field_keys(list(existing.values()),before["segments"])
            body["anchors"] = [a for a in before["anchors"] if a["fieldKey"] in keys]
        else:
            if action == "edit" and before.get("reviewStatus") in ("VERIFIED", "NOT_REQUIRED"):
                # 已确认函的产品户不再改产品名称、产品代码和银行账号
                old = existing[aid]
                payload = dict(payload, productName=old.get("productName"), productCode=old.get("productCode"),
                               bankAccount=old.get("bankAccount"))
            if action == "edit" and before.get("reviewStatus") == "PENDING":
                # 账号部门已有该账号时，银行账号保持原值；产品代码和产品名称随后按账号部门带入。
                old = existing[aid]
                if self._account_map(con, old.get("bankAccount")):
                    payload = dict(payload, bankAccount=old.get("bankAccount"))
            item = val.account(payload,aid,keep_missing_code=action=="edit" and not existing[aid]["productCode"])
            if 'openingBank' in payload:item['openingBank']=payload['openingBank']
            existing[aid] = item
            allowed = val.field_keys([item],[]) - {"bank"}
            changed = val.anchors(payload.get("anchors",[]),allowed,self._pages(self._raw(con,before["sourceId"])))
            prior = {a["fieldKey"]:a for a in before["anchors"]}
            prior.update(changed)
            body["anchors"] = list(prior.values())
        body["accounts"] = list(existing.values())
        if before.get("reviewStatus") == "PENDING":
            self._apply_account_maps(con, body)
        after = self._write_group(con,before["sourceId"],lid,body,before,allow_remove=(action=="delete"),operator=actor=='admin')
        changed=actor=='admin' and (action=='add' or (action=='edit' and aid in _manual_changes(before,after,opening_ids=[aid] if 'openingBank' in payload else [])))
        declared=[aid] if changed else []
        if not declared and not before.get('manualAccountIds'):self._attest(con,after,before,"SAVE",actor)
        after=self._letter(con,lid,declared=declared)
        self._maybe_publish_overview(con, after)
        audit_after=dict(after,operatorChangedAccounts=declared) if actor=='admin' else after
        self.audit(con,actor,action+"Account",aid,before,audit_after)
        related=self._invalidate_copies(con,lid) if changed or (actor=='admin' and action=='delete') else set()
        self._rematch(con,numbers | self._numbers(after),actor,"account",{lid}|related,bindings)
        if action == "delete" and removed_account and adjust_ledger:
            if self._policy(con, before["sourceId"]) != "NATIVE_TEXT" and before.get("reviewStatus") != "VERIFIED":
                self._hold_account(con, lid, removed_account)
        return self._letter(con,lid) if related else after

    def _invalidate_copies(self,con,lid):
        from . import rate_workbench_copies as copies
        return copies.invalidate_peers(self,con,lid)

    def add_account(self,letter_id,version,payload,*,key,actor):
        if not isinstance(payload,dict):
            val.invalid("产品户必须为对象","account")
        with self.connection(True) as con:
            def add():
                aid = val.identifier(payload.get("accountId") or val.uuid_id(),"accountId")
                return self._account_change(con,letter_id,aid,version,payload,"add",actor)
            return self._decorate_policy(con,self.idempotent(con,"addAccount",key,[letter_id,version,payload],add))

    def edit_account(self,letter_id,account_id,version,payload,*,actor):
        with self.connection(True) as con:
            return self._account_change(con,letter_id,account_id,version,payload,"edit",actor)

    def edit_account_rates(self, letter_id, account_id, version, payload, *, actor):
        """Change rates for one account; on a shared letter its siblings keep the letter's rates."""
        if not isinstance(payload, dict):
            val.invalid("利率段必须为对象", "segments")
        with self.connection(True) as con:
            before = self._checked(con, letter_id, version)
            if not any(a["accountId"] == account_id for a in before["accounts"]):
                not_found()
            current = {s["segmentId"]: s for s in before["segments"]}
            changed = {}
            for item in val.sequence(payload.get("segments"), "segments", limit=200):
                if not isinstance(item, dict) or item.get("segmentId") not in current:
                    conflict("利率函已变更，请刷新后重试")
                seg = current[item["segmentId"]]
                if (item.get("effectiveDate") or seg["effectiveDate"]) != seg["effectiveDate"]:
                    val.invalid("该利率函还有其他账号，生效日期请整份利率函修改", "segments")
                rate = val.segment(dict(seg, annualRatePct=item.get("annualRatePct")))["annualRatePct"]
                if _rate_text(rate) != _rate_text(seg["annualRatePct"]):
                    changed[seg["effectiveDate"]] = rate
            if not changed:
                return before
            if len(before["accounts"]) > 1:
                return self._split_account(con, before, account_id, changed, version, actor)
            segments = [dict(s, annualRatePct=changed.get(s["effectiveDate"], s["annualRatePct"])) for s in before["segments"]]
            body = {"bank": before["bank"], "accounts": before["accounts"], "segments": segments,
                    "anchors": before["anchors"], "action": "SAVE"}
            return self._save_letter(con, before, body, actor)

    def _split_account(self, con, before, account_id, changed, version, actor):
        """Move one account of a shared letter to its own letter carrying the changed rates."""
        self._seed_overview_if_needed(con, before)
        letter = self._letter(con, before["letterId"], local_values=True)
        account = next(a for a in letter["accounts"] if a["accountId"] == account_id)
        opening = account.get("openingBank") or ""
        new_id = val.uuid_id()
        seg_id_pairs = []
        segments = []
        for s in letter["segments"]:
            new_seg_id = val.uuid_id()
            seg_id_pairs.append((s["segmentId"], new_seg_id))
            segments.append(dict(
                s,
                segmentId=new_seg_id,
                annualRatePct=changed.get(s["effectiveDate"], s["annualRatePct"]),
                endDateExclusive=s.get("endDateExclusive"),
            ))
        after = self._write_group(con, before["sourceId"], val.uuid_id(), {
            "bank": letter["bank"], "accounts": [dict(account, accountId=new_id, openingBank=opening)],
            "segments": segments, "anchors": [], "action": "SAVE"}, None)
        for old_sid, new_sid in seg_id_pairs:
            con.execute(
                """INSERT OR REPLACE INTO wb_segment_rules(workspace_id,segment_id,condition_kind,verified_fallback)
                   SELECT workspace_id, ?, condition_kind, verified_fallback FROM wb_segment_rules
                   WHERE workspace_id=? AND segment_id=?""",
                (new_sid, self.workspace, old_sid),
            )
        if opening:
            con.execute("INSERT OR REPLACE INTO wb_account_evidence VALUES (?,?,?)", (self.workspace, new_id, opening))
        if before.get("reviewStatus") == "VERIFIED" or self._policy(con, before["sourceId"]) == "NATIVE_TEXT":
            # NOT_REQUIRED 为展示派生值，不写库；文字层原件沿用原函存储状态。
            stored = con.execute("SELECT review_status FROM letters WHERE workspace_id=? AND letter_id=?",
                                 (self.workspace, before["letterId"])).fetchone()
            live = "VERIFIED" if before.get("reviewStatus") == "VERIFIED" or (stored and stored[0] == "VERIFIED") else "PENDING"
            con.execute("UPDATE letters SET review_status=? WHERE workspace_id=? AND letter_id=?",
                        (live, self.workspace, after["letterId"]))
            after = self._letter(con, after["letterId"], local_values=True)
            self._attest(con, after, None, "SAVE", actor)
            self._maybe_publish_overview(con, after)
        self.audit(con, actor, "save", after["letterId"], None, dict(after, operatorChangedAccounts=[new_id]))
        self._account_change(con, before["letterId"], account_id, version, None, "delete", actor, adjust_ledger=False)
        self._rematch(con, {account["bankAccount"]}, actor, "save", {after["letterId"]})
        return self._letter(con, after["letterId"])

    def delete_account(self,letter_id,account_id,version,*,actor):
        with self.connection(True) as con:
            return self._account_change(con,letter_id,account_id,version,None,"delete",actor)
