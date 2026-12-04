"""Build or strictly verify an offline workbench baseline from a quiesced backup.

preview (default) creates no persistent output. apply never overwrites a file.
verify reconstructs the baseline and compares all tables, indexes and rows.
Exit 0: clean baseline. Exit 2: blocked. Exit 3: recorded migration exceptions.
The caller must establish that all source databases and files share one write fence.
"""

import argparse
from collections import defaultdict
from contextlib import ExitStack, closing
from datetime import date
from decimal import Decimal, localcontext
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import uuid


VERSION = "2"
APP_ID = 0x44425742
HEADERS = ("关联方类型", "账号", "利率", "生效时间")
REQUIRED = {
    "rate": {
        "letters": "id sha256 filename extension status version values_json ocr",
        "reviews": "id document_id version action before_result after_result",
        "institutions": "id name name_key", "aliases": "alias institution_id",
        "batches": "id created_at filename value",
    },
    "transactions": {
        "documents": "id filename version created_at deleted columns_json source sha256 batch_id",
        "rows": "id document_id version ordinal deleted value",
        "audits": "id document_id row_id action", "snapshots": "id document_id fingerprint value",
    },
    "operations": {"objects": "kind id value", "balances": "day id",
                   "postings": "source batch row_key slot rate stamp value"},
}
TABLES = ("meta", "sources", "source_pages", "letters", "accounts", "segments", "transactions",
          "exceptions", "migration_map")
SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY NOT NULL,value TEXT NOT NULL);
CREATE TABLE sources(workspace_id TEXT NOT NULL,source_id TEXT PRIMARY KEY NOT NULL,
 legacy_version INTEGER NOT NULL,legacy_status TEXT NOT NULL,filename TEXT NOT NULL,
 sha256 TEXT NOT NULL,relative_path TEXT NOT NULL);
CREATE TABLE source_pages(workspace_id TEXT NOT NULL,source_id TEXT NOT NULL REFERENCES sources,
 legacy_version INTEGER NOT NULL,locator TEXT NOT NULL,page_number INTEGER NOT NULL CHECK(page_number>=1),
 PRIMARY KEY(source_id,locator));
CREATE TABLE letters(workspace_id TEXT NOT NULL,letter_id TEXT PRIMARY KEY NOT NULL,
 source_id TEXT NOT NULL REFERENCES sources,bank TEXT NOT NULL,
 review_status TEXT NOT NULL CHECK(review_status IN ('PENDING','VERIFIED')),version INTEGER NOT NULL);
CREATE TABLE accounts(workspace_id TEXT NOT NULL,account_id TEXT PRIMARY KEY NOT NULL,
 letter_id TEXT NOT NULL REFERENCES letters,ordinal INTEGER NOT NULL,
 product_name TEXT NOT NULL,product_code TEXT NOT NULL,bank_account TEXT NOT NULL,
 payment_account TEXT,UNIQUE(letter_id,ordinal));
CREATE TABLE segments(workspace_id TEXT NOT NULL,segment_id TEXT PRIMARY KEY NOT NULL,
 letter_id TEXT NOT NULL REFERENCES letters,ordinal INTEGER NOT NULL,
 effective_date TEXT NOT NULL,annual_rate_pct TEXT NOT NULL,end_date_exclusive TEXT,
 CHECK(end_date_exclusive IS NULL OR end_date_exclusive>effective_date),UNIQUE(letter_id,ordinal));
CREATE TABLE transactions(workspace_id TEXT NOT NULL,transaction_id TEXT PRIMARY KEY NOT NULL,
 legacy_document_id TEXT NOT NULL,legacy_version INTEGER NOT NULL,ordinal INTEGER NOT NULL,
 bank_account TEXT NOT NULL,related_party_type TEXT NOT NULL,source_party_raw TEXT NOT NULL,
 source_party_kind TEXT NOT NULL,
 effective_date TEXT NOT NULL,rate_ratio TEXT NOT NULL,annual_rate_pct TEXT NOT NULL,
 source_rate_raw TEXT NOT NULL,source_rate_unit TEXT NOT NULL,
 UNIQUE(legacy_document_id,ordinal));
CREATE TABLE exceptions(workspace_id TEXT NOT NULL,kind TEXT NOT NULL,legacy_id TEXT NOT NULL,
 legacy_version INTEGER,locator TEXT NOT NULL,reason TEXT NOT NULL,
 PRIMARY KEY(kind,legacy_id,locator,reason));
CREATE TABLE migration_map(workspace_id TEXT NOT NULL,kind TEXT NOT NULL,legacy_id TEXT NOT NULL,
 legacy_version INTEGER NOT NULL,locator TEXT NOT NULL,target_id TEXT NOT NULL,
 PRIMARY KEY(kind,legacy_id,locator));
CREATE INDEX accounts_number ON accounts(workspace_id,bank_account);
CREATE INDEX transactions_number ON transactions(workspace_id,bank_account,ordinal);
"""


class Blocked(Exception):
    """A file-level error invalidates the entire output."""


class Unmapped(Exception):
    """An expected legacy business-data exception with a non-sensitive reason."""


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def regular(path):
    if path != path.resolve() or not path.is_file():
        raise Blocked("MISSING_OR_UNSAFE_FILE")
    return path


def standalone(path):
    regular(path)
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(str(path) + suffix):
            raise Blocked("SQLITE_SIDECAR_PRESENT")


def read_db(path):
    standalone(path)
    db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA query_only=ON")
    return db


def integrity(db):
    if [tuple(r) for r in db.execute("PRAGMA quick_check")] != [("ok",)]:
        raise Blocked("SQLITE_INTEGRITY")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise Blocked("BROKEN_FOREIGN_KEY")


def check_source(db, kind):
    if db.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise Blocked("UNSUPPORTED_INPUT_VERSION")
    for table, columns in REQUIRED[kind].items():
        entry = db.execute("SELECT type,sql FROM sqlite_schema WHERE name=?", (table,)).fetchone()
        if not entry or entry[0] != "table" or "VIRTUAL TABLE" in entry[1].upper():
            raise Blocked("WRONG_INPUT_SCHEMA")
        actual = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
        if not set(columns.split()) <= actual:
            raise Blocked("WRONG_INPUT_COLUMNS")
    integrity(db)


def cross_references(readers):
    tx = readers["transactions"]
    if tx.execute("SELECT 1 FROM documents d WHERE d.batch_id IS NOT NULL AND NOT EXISTS "
                  "(SELECT 1 FROM snapshots s WHERE s.id=d.batch_id AND s.document_id=d.id) LIMIT 1").fetchone():
        raise Blocked("DANGLING_CURRENT_SNAPSHOT")
    ops = readers["operations"]
    if ops.execute("SELECT 1 FROM balances b WHERE NOT EXISTS (SELECT 1 FROM objects o "
                   "WHERE o.kind='balance-imports' AND o.id=b.id) LIMIT 1").fetchone():
        raise Blocked("DANGLING_BALANCE_REFERENCE")
    batches = {"transaction": (tx, "snapshots"), "legacy": (readers["rate"], "batches")}
    for db, table in batches.values():
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pending_postings'").fetchone():
            if db.execute(f"SELECT 1 FROM pending_postings p WHERE NOT EXISTS "
                          f"(SELECT 1 FROM {table} b WHERE b.id=p.batch_id) LIMIT 1").fetchone():
                raise Blocked("DANGLING_PENDING_BATCH")
    refs = set(map(tuple, ops.execute("SELECT DISTINCT source,batch FROM postings")))
    for (key,) in ops.execute("SELECT id FROM objects WHERE kind='receipt'"):
        if not isinstance(key, str) or ":" not in key:
            raise Blocked("INVALID_RECEIPT_REFERENCE")
        refs.add(tuple(key.split(":", 1)))
    for kind, ident in refs:
        if kind not in batches:
            raise Blocked("UNKNOWN_POSTING_SOURCE")
        db, table = batches[kind]
        if not db.execute(f"SELECT 1 FROM {table} WHERE id=?", (ident,)).fetchone():
            raise Blocked("INCONSISTENT_SOURCE_BACKUPS")


def obj(value):
    if not isinstance(value, dict):
        raise Unmapped("UNSUPPORTED_OBJECT")
    return value


def array(value):
    if not isinstance(value, list):
        raise Unmapped("UNSUPPORTED_ARRAY")
    return value


def required(value, reason="MISSING_FIELD"):
    if not isinstance(value, str) or not value.strip():
        raise Unmapped(reason)
    return value.strip()


def object_id(workspace, parent, lane, index):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, canonical(["deposit-workbench", workspace, parent, lane, index])))


def iso_date(value):
    value = required(value, "INVALID_DATE")
    if not re.fullmatch(r"[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise Unmapped("INVALID_DATE")
    compact = value.replace("-", "")
    try:
        return date(int(compact[:4]), int(compact[4:6]), int(compact[6:])).isoformat()
    except ValueError:
        raise Unmapped("INVALID_DATE") from None


def dec(value):
    if not isinstance(value, str) or len(value) > 160 or not re.fullmatch(
        r"[+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?", value.strip()
    ):
        raise Unmapped("INVALID_RATE")
    n = Decimal(value.strip())
    if not n.is_finite() or abs(n.adjusted()) > 100:
        raise Unmapped("INVALID_RATE")
    return n


def scale(n, shift):
    with localcontext() as ctx:
        ctx.prec = max(160, len(n.as_tuple().digits) + 4)
        value = format(n.scaleb(shift), "f")
    return value.rstrip("0").rstrip(".") if "." in value else value


def segment(raw):
    raw = obj(raw)
    if raw.get("condition_kind") not in (None, "", "base_period") or any(raw.get(k) for k in (
        "requires_review", "adjustment_clause", "condition", "conditions", "end_date"
    )):
        raise Unmapped("CONDITIONAL_SEGMENT")
    start = iso_date(raw.get("effective_date"))
    end = iso_date(raw["end_date_exclusive"]) if raw.get("end_date_exclusive") else None
    if end is not None and end <= start:
        raise Unmapped("INVALID_END_DATE")
    rate = required(raw.get("rate_raw"), "INVALID_RATE")
    unit = raw.get("rate_unit", "auto")
    if rate.endswith("%") or rate.endswith("％"):
        unit, rate = "percent", rate[:-1].strip()
    if unit not in ("ratio", "percent"):
        raise Unmapped("UNKNOWN_RATE_UNIT")
    return start, scale(dec(rate), 2 if unit == "ratio" else 0), end


def unpack_letter(data, status):
    if status not in ("approved", "pending"):
        raise Unmapped("LEGACY_STATUS_NOT_READY")
    data = obj(data)
    if any(data.get(k) for k in ("conditions", "principal", "principals", "unresolved_clauses",
                                 "settlement", "warnings")):
        raise Unmapped("LETTER_REQUIRES_REVIEW")
    completeness = data.get("completeness")
    if completeness and obj(completeness).get("verified") is not True:
        raise Unmapped("LETTER_COVERAGE_UNCONFIRMED")
    bank = required(data.get("institution"))
    groups = defaultdict(list)
    for i, record in enumerate(array(data.get("accounts"))):
        acc = obj(record)
        fields = tuple(required(acc.get(k)) for k in ("holder", "product_code", "account"))
        cnaps = acc.get("cnaps")
        if cnaps is not None:
            if not isinstance(cnaps, str) or (cnaps.strip() and not re.fullmatch("[0-9]+", cnaps.strip())):
                raise Unmapped("AMBIGUOUS_PAYMENT_ACCOUNT")
            cnaps = cnaps.strip() or None
        ordered = [segment(v) for v in array(acc.get("segments"))]
        if not ordered:
            raise Unmapped("NO_SEGMENT")
        by_day = {}
        for start, pct, end in ordered:
            if start in by_day and by_day[start] != (pct, end):
                raise Unmapped("CONFLICTING_EFFECTIVE_DATE")
            by_day[start] = pct, end
        groups[tuple(ordered)].append((i, (*fields, cnaps)))
    if not groups:
        raise Unmapped("NO_ACCOUNTS")
    if len(groups) > 1 and status != "approved":
        raise Unmapped("UNVERIFIED_SEGMENT_OWNERSHIP")
    return bank, groups


def original_page_refs(data, ocr):
    """Only retain a page reference when the actual OCR page index corroborates it."""
    if not isinstance(data, dict) or not ocr:
        return
    try:
        parsed = json.loads(ocr)
    except (ValueError, TypeError):
        return
    if not isinstance(parsed, dict) or not isinstance(parsed.get("pages"), list):
        return
    pages = {p["index"] for p in parsed["pages"] if isinstance(p, dict)
             and type(p.get("index")) is int and p["index"] >= 0}
    def records(values, prefix):
        if isinstance(values, list):
            for i, record in enumerate(values):
                if isinstance(record, dict):
                    yield f"{prefix}/{i}", record
    candidates = list(records(data.get("accounts"), "/accounts"))
    for path, acc in list(candidates):
        candidates.extend(records(acc.get("segments"), path + "/segments"))
    for name in ("unresolved_clauses", "conditions", "principals"):
        candidates.extend(records(data.get(name), "/" + name))
    for name in ("principal", "settlement"):
        if isinstance(data.get(name), dict):
            candidates.append(("/" + name, data[name]))
    for path, record in candidates:
        page = record.get("source_page")
        if type(page) is int and page in pages:
            yield path, page + 1


class Baseline:
    def __init__(self, db, workspace):
        self.db = db
        self.workspace = workspace
        self.history = {"legacy_excel_letters": 0}

    def insert(self, table, *values):
        params = (self.workspace, *values)
        placeholders = ",".join("?" for _ in params)
        self.db.execute(f"INSERT INTO {table} VALUES ({placeholders})", params)

    def letters(self, old, backup, files):
        for r in old.execute("SELECT id,sha256,extension,filename,version,status,values_json,ocr FROM letters ORDER BY id"):
            ident, sha, ext, ver = (r[k] for k in ("id", "sha256", "extension", "version"))
            if not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{64}", sha) or not isinstance(ext, str) or not re.fullmatch("[a-z0-9]{1,8}", ext):
                raise Blocked("UNSAFE_ORIGINAL_REFERENCE")
            rel = f"files/{sha}.{ext}"
            if sha_file(regular(backup / rel)) != sha:
                raise Blocked("ORIGINAL_SHA_MISMATCH")
            files[rel] = sha
            self.insert("sources", ident, ver, r["status"], r["filename"], sha, rel)
            if r["status"] == "deleted":
                continue
            if ext in ("xls", "xlsx"):
                self.history["legacy_excel_letters"] += 1
                self.insert("migration_map", "historical_source", ident, ver, "LEGACY_EXCEL_LETTER", ident)
                continue
            if ext not in ("pdf", "docx", "png", "jpg", "jpeg", "webp", "bmp"):
                self.insert("exceptions", "letter", ident, ver, "", "UNSUPPORTED_SOURCE_FORMAT")
                continue
            try:
                data = json.loads(r["values_json"] or "null")
                for locator, number in original_page_refs(data, r["ocr"]):
                    self.insert("source_pages", ident, ver, locator, number)
                bank, groups = unpack_letter(data, r["status"])
            except (Unmapped, json.JSONDecodeError) as e:
                reason = str(e) if isinstance(e, Unmapped) else "INVALID_LETTER_JSON"
                self.insert("exceptions", "letter", ident, ver, "", reason)
                continue
            for segments, accounts in groups.items():
                first = accounts[0][0]
                lid = object_id(self.workspace, ident, "letter", first) if first else ident
                locator = f"/accounts/{first}" if len(groups) > 1 else ""
                self.insert("letters", lid, ident, bank, "PENDING", 1)
                self.insert("migration_map", "letter", ident, ver, locator, lid)
                for j, (day, rate, end) in enumerate(segments):
                    sid = object_id(self.workspace, lid, "segment", j)
                    self.insert("segments", sid, lid, j + 1, day, rate, end)
                    for i, _ in accounts:
                        self.insert("migration_map", "segment", ident, ver, f"/accounts/{i}/segments/{j}", sid)
                for i, fields in accounts:
                    aid = object_id(self.workspace, ident, "account", i)
                    self.insert("accounts", aid, lid, i + 1, *fields)
                    self.insert("migration_map", "account", ident, ver, f"/accounts/{i}", aid)

    def transactions(self, old):
        doc = old.execute("SELECT id,version,columns_json,sha256 FROM documents WHERE deleted=0 "
                          "ORDER BY created_at DESC,id DESC LIMIT 1").fetchone()
        if not doc:
            return None
        ident = doc["id"]
        raw = old.execute("SELECT source FROM documents WHERE id=?", (ident,)).fetchone()[0]
        if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != doc["sha256"]:
            raise Blocked("TRANSACTION_ORIGINAL_SHA_MISMATCH")
        cols = json.loads(doc["columns_json"])
        if not isinstance(cols, list) or any(not isinstance(c, dict) or not isinstance(c.get("id"), str)
                                             or not isinstance(c.get("original_name"), str) for c in cols):
            raise Blocked("INVALID_COLUMN_METADATA")
        names = {c["id"]: c["original_name"] for c in cols}
        if len(names) != len(cols):
            raise Blocked("DUPLICATE_COLUMN_ID")
        if tuple(n.strip() for n in names.values()) != HEADERS:
            self.insert("exceptions", "transaction_document", ident, doc["version"], "", "INVALID_TRANSACTION_HEADER")
            return ident
        valid = defaultdict(list)
        rejected = set()
        unknown_account = False
        records = old.execute("SELECT id,version,ordinal,value FROM rows WHERE document_id=? AND deleted=0 "
                              "ORDER BY ordinal,id", (ident,))
        for r in records:
            acc = None
            try:
                row = obj(json.loads(r["value"]))
                if placeholder(row):
                    continue
                acc = transaction_account(row)
                fields = transaction_fields(row, names, acc)
                valid[acc].append((r["id"], r["version"], r["ordinal"], fields))
            except (Unmapped, json.JSONDecodeError) as e:
                reason = str(e) if isinstance(e, Unmapped) else "INVALID_TRANSACTION_JSON"
                self.insert("exceptions", "transaction", ident, doc["version"], r["id"], reason)
                if acc is None:
                    unknown_account = True
                else:
                    rejected.add(acc)
        for acc, items in valid.items():
            for rid, ver, ordinal, fields in items:
                if unknown_account or acc in rejected:
                    self.insert("exceptions", "transaction", ident, doc["version"], rid, "ACCOUNT_GROUP_INCOMPLETE")
                else:
                    self.insert("transactions", rid, ident, ver, ordinal, acc, *fields)
                    self.insert("migration_map", "transaction", ident, doc["version"], rid, rid)
        return ident

    def operations(self, old):
        for kind in ("balance-imports", "daily-runs", "quarter-runs"):
            self.history[kind] = old.execute("SELECT count(*) FROM objects WHERE kind=?", (kind,)).fetchone()[0]
        # Working overrides have semantics beyond a letter's own saved recognition values.
        # Keep their exact source references for reconciliation before any cutover.
        rows = old.execute("SELECT kind,id FROM objects WHERE kind IN "
                           "('mapping','account-override','master-bank','master-account') ORDER BY kind,id")
        for kind, ident in rows:
            self.insert("exceptions", "operations", ident, None, kind, "OPERATIONAL_PROJECTION_REVIEW")


def mapped(row, field):
    ids = obj(row.get("_mapping")).get(field)
    if not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str):
        raise Unmapped("AMBIGUOUS_COLUMN")
    return ids[0]


def placeholder(row):
    cells = obj(row.get("cells"))
    vals = [cells.get(mapped(row, k)) for k in ("rate", "effective_date")]
    return all(isinstance(v, str) and not v.strip() for v in vals)


def transaction_account(row):
    key = mapped(row, "account")
    raw = required(obj(row.get("cells")).get(key), "UNKNOWN_ACCOUNT")
    normalized = required(obj(row.get("_normalized")).get("account"), "UNKNOWN_ACCOUNT")
    if raw != normalized:
        cell = obj(obj(row.get("_source_cells")).get(key))
        if cell.get("kind") != "number" or not re.fullmatch(r"[0-9]{1,15}(?:\.0+)?", raw):
            raise Unmapped("ACCOUNT_SOURCE_AMBIGUOUS")
        fmt = cell.get("format", "")
        base = raw.split(".")[0]
        expected = base.zfill(len(fmt)) if isinstance(fmt, str) and re.fullmatch("0{2,}", fmt) else base
        if normalized != expected:
            raise Unmapped("ACCOUNT_SOURCE_AMBIGUOUS")
    return normalized


def transaction_fields(row, names, account):
    norm, cells = obj(row.get("_normalized")), obj(row.get("cells"))
    source_cells = obj(row.get("_source_cells"))
    party_key, *core = names
    keys = [mapped(row, field) for field in ("account", "rate", "effective_date")]
    if set(source_cells) != set(names) or keys != core:
        raise Unmapped("AMBIGUOUS_COLUMN")
    party_kind = required(obj(source_cells[party_key]).get("kind"), "PARTY_EVIDENCE_MISSING")
    # Old readers could put the same informational cell error in warnings or errors.
    # Only the exact column-scoped diagnostic emitted by the old parser can be waived.
    errors = array(row.get("read_errors", []))
    warnings = array(row.get("read_warnings", []))
    informational = f"{party_key}: Excel单元格含错误值或不支持的类型"
    if (any(msg != informational for msg in errors + warnings)
            or ((errors or warnings) and party_kind not in ("e", "error", "invalid"))
            or (row.get("read_status") != "recognized" and not (row.get("read_status") == "unrecognized" and errors))):
        raise Unmapped("LEGACY_ROW_REQUIRES_REVIEW")
    edited_keys = array(row.get("_edited", []))
    if any(obj(source_cells[k]).get("kind") not in ("number", "text", "date") for k in keys if k not in edited_keys):
        raise Unmapped("INVALID_CORE_CELL")
    if keys[1] not in edited_keys and keys[1] in obj(row.get("_rate_errors", {})):
        raise Unmapped("INVALID_CORE_CELL")
    original_cells = obj(row.get("original_cells"))
    party_raw = original_cells.get(party_key)
    working_party = cells.get(party_key)
    if not isinstance(party_raw, str) or not isinstance(working_party, str):
        raise Unmapped("PARTY_EVIDENCE_MISSING")
    party = working_party.strip()
    if norm.get("unit") != "percent" or norm.get("account") != account:
        raise Unmapped("UNKNOWN_RATE_UNIT")
    rate_key = mapped(row, "rate")
    pct = dec(norm.get("rate"))
    working_rate = required(cells.get(rate_key), "INVALID_RATE")
    if dec(working_rate.removesuffix("%").removesuffix("％").strip()) != pct:
        raise Unmapped("RATE_EVIDENCE_MISMATCH")
    # The legacy reader stored a percent-valued working cell and kept the original input separately.
    raw = original_cells.get(rate_key)
    original_text = required(raw, "RATE_EVIDENCE_MISSING")
    original = dec(original_text.removesuffix("%").removesuffix("％").strip())
    edited = rate_key in row.get("_edited", [])
    if original_text.endswith(("%", "％")):
        unit = "percent"
    elif original != 0 and not edited:
        if scale(original, 2) == scale(pct, 0):
            unit = "ratio"
        elif original == pct:
            unit = "percent"
        else:
            raise Unmapped("RATE_EVIDENCE_MISMATCH")
    else:
        source = obj(obj(row.get("_source_cells")).get(rate_key))
        fmt = source.get("format", "")
        if not isinstance(fmt, str):
            raise Unmapped("UNKNOWN_RATE_UNIT")
        if source.get("kind") == "number" and fmt not in ("", "General", "@", "0", "0.00", "0%", "0.00%"):
            raise Unmapped("UNKNOWN_RATE_UNIT")
        percentage_format = source.get("kind") == "number" and ("%" in fmt or source.get("format_id") in (9, 10))
        unit = "ratio" if percentage_format or "%" not in names[rate_key].replace("％", "%") else "percent"
    if not edited and scale(original, 2 if unit == "ratio" else 0) != scale(pct, 0):
        raise Unmapped("RATE_EVIDENCE_MISMATCH")
    return party, party_raw, party_kind, iso_date(norm.get("effective_date")), scale(pct, -2), scale(pct, 0), raw, unit


def content_hash(db):
    digest = hashlib.sha256()
    def append(values):
        digest.update(canonical(list(values)).encode())
        digest.update(b"\n")
    append([db.execute("PRAGMA application_id").fetchone()[0], db.execute("PRAGMA user_version").fetchone()[0]])
    for row in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"):
        append(row)
    for name in TABLES:
        append([name])
        ncols = len(db.execute(f"PRAGMA table_info({name})").fetchall())
        positions = ",".join(str(n) for n in range(1, ncols + 1))
        for row in db.execute(f"SELECT * FROM {name} ORDER BY {positions}"):
            append(row)
    return digest.hexdigest()


def capture(backup):
    stamps = {}
    for kind in REQUIRED:
        path = backup / (kind + ".sqlite3")
        standalone(path)
        stamps[kind] = sha_file(path)
    return stamps


def prepare(db, backup, workspace):
    if not backup.is_dir() or (backup / "files").is_symlink() or not (backup / "files").is_dir():
        raise Blocked("MISSING_BACKUP_DIRECTORY")
    inputs = capture(backup)
    files = {}
    with ExitStack() as stack:
        readers = {}
        for kind in REQUIRED:
            readers[kind] = stack.enter_context(closing(read_db(backup / (kind + ".sqlite3"))))
            check_source(readers[kind], kind)
        cross_references(readers)
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        db.execute(f"PRAGMA application_id={APP_ID}")
        db.execute(f"PRAGMA user_version={int(VERSION)}")
        writer = Baseline(db, workspace)
        writer.letters(readers["rate"], backup, files)
        current = writer.transactions(readers["transactions"])
        writer.operations(readers["operations"])
        metadata = {"format_version": VERSION, "workspace_id": workspace, "input_sha256": canonical(inputs),
                    "originals_sha256": hashlib.sha256(canonical(files).encode()).hexdigest(),
                    "retained_history": canonical(writer.history),
                    "current_transaction_document": current or ""}
        db.executemany("INSERT INTO meta VALUES (?,?)", metadata.items())
    if inputs != capture(backup) or any(sha_file(regular(backup / name)) != sha for name, sha in files.items()):
        raise Blocked("BACKUP_CHANGED")
    db.commit()
    integrity(db)
    counts = {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES if t != "meta"}
    counts["active_originals"] = db.execute("SELECT count(DISTINCT source_id) FROM letters").fetchone()[0]
    reasons = dict(db.execute("SELECT reason,count(*) FROM exceptions GROUP BY reason ORDER BY reason"))
    return {"counts": counts, "exception_reasons": reasons, "retained_history": writer.history,
            "baseline_sha256": content_hash(db)}


def validate_output(output, backup, mode):
    if output is None:
        raise Blocked("OUTPUT_REQUIRED")
    if (not output.parent.is_dir() or output.parent != output.parent.resolve()
            or output.parent.is_relative_to(backup)):
        raise Blocked("OUTPUT_MUST_BE_OUTSIDE_BACKUP")
    if output.is_symlink() or (mode == "apply" and os.path.lexists(output)):
        raise Blocked("OUTPUT_EXISTS_OR_UNSAFE")
    for ext in ("-wal", "-shm", "-journal"):
        if os.path.lexists(str(output) + ext):
            raise Blocked("OUTPUT_SIDECAR_PRESENT")


def run(args):
    backup = args.backup.absolute()
    if backup != backup.resolve():
        raise Blocked("UNSAFE_BACKUP_PATH")
    workspace = args.workspace.strip()
    if not workspace or len(workspace) > 120 or any(ord(c) < 32 for c in workspace):
        raise Blocked("INVALID_WORKSPACE")
    mode = args.action
    output = args.output.absolute() if args.output else None
    if mode != "preview":
        validate_output(output, backup, mode)
    elif output is not None:
        raise Blocked("PREVIEW_TAKES_NO_OUTPUT")
    with ExitStack() as stack:
        if mode == "apply":
            fd, tmp = tempfile.mkstemp(prefix=".workbench-", suffix=".tmp", dir=output.parent)
            os.close(fd)
            candidate = Path(tmp)
            stack.callback(candidate.unlink, missing_ok=True)
            db = stack.enter_context(closing(sqlite3.connect(candidate)))
        else:
            db = stack.enter_context(closing(sqlite3.connect(":memory:")))
        result = prepare(db, backup, workspace)
        if mode == "verify":
            with closing(read_db(output)) as existing:
                if existing.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
                    raise Blocked("NOT_WORKBENCH_BASELINE")
                integrity(existing)
                if content_hash(existing) != result["baseline_sha256"]:
                    raise Blocked("BASELINE_CONTENT_MISMATCH")
        if mode == "apply":
            # link is atomic and fails closed if another writer creates the target.
            os.link(candidate, output)
        result.update(action=mode, status="exceptions" if result["counts"]["exceptions"] else "clean")
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["preview", "apply", "verify"], default="preview", nargs="?")
    parser.add_argument("--backup", required=True, type=Path)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        result = run(args)
    except (Blocked, OSError, sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError, RecursionError) as e:
        reason = str(e) if isinstance(e, Blocked) else type(e).__name__
        result = {"action": args.action, "status": "blocked", "reason": reason}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return {"clean": 0, "blocked": 2, "exceptions": 3}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
