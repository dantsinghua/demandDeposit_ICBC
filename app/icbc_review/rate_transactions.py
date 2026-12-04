"""Editable transaction sheets and immutable snapshots in a separate schema-1 DB."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import uuid

from .rate_timeline import COMPARISON_REVISION, POLICY, upload_day
from .rate_domain import RateConflictError
from .rate_files import _header, clean_filename, read_transaction_table, transaction_values
from .rate_store import MAX_BATCH_BYTES, MAX_INPUT_BYTES, MISSING, bounded_dump, dumps, now


class TransactionStore:
    def __init__(self, root, rate_store):
        self.rates = rate_store
        self.queue_posting = None
        self.root = Path(root).resolve() / 'rate_review'
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / 'transactions.sqlite3'
        with self.connection(write=True) as con:
            version = con.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1):
                raise RuntimeError('不支持的交易工作表版本，未执行迁移')
            if version == 0:
                con.execute('''CREATE TABLE documents (
                    id TEXT PRIMARY KEY,filename TEXT NOT NULL,version INTEGER NOT NULL,
                    created_at TEXT NOT NULL,updated_at TEXT NOT NULL,deleted INTEGER NOT NULL DEFAULT 0,
                    columns_json TEXT NOT NULL,source BLOB NOT NULL,sha256 TEXT NOT NULL,batch_id TEXT)''')
                con.execute('''CREATE TABLE rows (
                    id TEXT PRIMARY KEY,document_id TEXT NOT NULL REFERENCES documents(id),
                    version INTEGER NOT NULL,ordinal INTEGER NOT NULL,deleted INTEGER NOT NULL DEFAULT 0,
                    value TEXT NOT NULL)''')
                con.execute('CREATE INDEX row_document ON rows(document_id,deleted,ordinal)')
                con.execute('''CREATE TABLE audits (
                    id INTEGER PRIMARY KEY,document_id TEXT NOT NULL REFERENCES documents(id),
                    row_id TEXT,action TEXT NOT NULL,at TEXT NOT NULL,before_value TEXT,after_value TEXT NOT NULL)''')
                con.execute('''CREATE TABLE snapshots (
                    id TEXT PRIMARY KEY,document_id TEXT NOT NULL REFERENCES documents(id),
                    fingerprint TEXT NOT NULL,value TEXT NOT NULL,UNIQUE(document_id,fingerprint))''')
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
    def _version(value, version):
        if type(version) is not int or version != value['version']:
            raise RateConflictError('交易工作表或行已更新，请刷新后合并修改')

    @staticmethod
    def _document(con, ident):
        row = con.execute('SELECT id,filename,version,created_at,columns_json,batch_id FROM documents WHERE id=? AND deleted=0', (ident,)).fetchone()
        if row is None:
            raise KeyError(ident)
        return dict(row)

    @staticmethod
    def _public_document(doc):
        return {key: doc[key] for key in ('id', 'filename', 'version')}

    @staticmethod
    def _public_row(row):
        return {key: value for key, value in row.items() if not key.startswith('_')}

    @staticmethod
    def _row(record, columns):
        row = json.loads(record['value'])
        if '_informational' not in row and '_source_cells' in row:
            row['_informational'] = [c['id'] for c in columns if _header(c['original_name']) == '关联方类型']
            transaction_values(row)
        row.update(id=record['id'], version=record['version'])
        return row

    @staticmethod
    def _letters_fingerprint(con):
        digest = hashlib.sha256()
        # Include terminal/queue transitions, deletions, and matcher changes, not just used letters.
        for query in ('SELECT id,version,status FROM letters ORDER BY id',
                      'SELECT * FROM institutions ORDER BY id',
                      'SELECT alias,institution_id FROM aliases ORDER BY alias,institution_id'):
            digest.update(query.encode())
            for row in con.execute(query):
                digest.update(dumps(list(row)).encode())
                digest.update(b'\n')
        return digest.hexdigest()

    def _fingerprint(self, doc, letters, projection):
        inputs = [doc['id'], doc['version'], letters]
        if self.rates.nas:
            inputs.extend([POLICY, COMPARISON_REVISION, upload_day(doc['created_at']), projection.revision if projection is not None else None])
        return hashlib.sha256(dumps(inputs).encode()).hexdigest()

    def _compare(self, con, doc):
        with self.rates.connection() as letters_con, self.rates.projection() as projection:
            letters = self._letters_fingerprint(letters_con)
            fingerprint = self._fingerprint(doc, letters, projection)
            existing = con.execute('SELECT id FROM snapshots WHERE document_id=? AND fingerprint=?', (doc['id'], fingerprint)).fetchone()
            if existing:
                batch_id = existing[0]
            else:
                records = con.execute('SELECT * FROM rows WHERE document_id=? AND deleted=0 ORDER BY ordinal', (doc['id'],)).fetchall()
                columns = json.loads(doc['columns_json'])
                rows = [self._row(record, columns) for record in records]
                inputs = [dict(row['_normalized'], transaction_row_id=row['id']) for row in rows]
                batch = self.rates.comparison_snapshot(letters_con, inputs, doc['filename'], 'percent',
                                                       uploaded_at=doc['created_at'], source_kind='transaction', projection=projection)
                for row, result in zip(rows, batch['rows']):
                    result['transaction_row_id'] = row['id']
                    if row['read_status'] == 'unrecognized':
                        result['status'] = 'needs_review'
                        result['reasons'] = sorted(set([*result['reasons'], 'TRANSACTION_READ_ERROR']))
                        result['read_errors'] = row['read_errors']
                batch['counts'] = {'total': len(rows), **{status: sum(result['status'] == status for result in batch['rows'])
                                                        for status in ('passed', 'different', 'needs_review')}}
                batch.update(fingerprint=fingerprint, letters_fingerprint=letters,
                             transaction_document=self._public_document(doc), columns=json.loads(doc['columns_json']),
                             working_rows=[self._public_row(row) for row in rows])
                frozen = bounded_dump(batch, MAX_BATCH_BYTES)
                batch_id = batch['id']
                con.execute('INSERT INTO snapshots VALUES (?,?,?,?)', (batch_id, doc['id'], fingerprint, frozen))
            con.execute('UPDATE documents SET batch_id=? WHERE id=?', (batch_id, doc['id']))
            doc['batch_id'] = batch_id

    def _view(self, con, doc, page=1, page_size=100):
        batch = None
        if doc['batch_id']:
            batch = json.loads(con.execute('SELECT value FROM snapshots WHERE id=?', (doc['batch_id'],)).fetchone()[0])
        with self.rates.connection() as letters_con, self.rates.projection() as projection:
            fingerprint = self._fingerprint(doc, self._letters_fingerprint(letters_con), projection)
        stale = batch is None or batch['fingerprint'] != fingerprint
        comparisons = {} if stale else {result['transaction_row_id']: result for result in batch['rows']}
        records = con.execute('SELECT * FROM rows WHERE document_id=? AND deleted=0 ORDER BY ordinal LIMIT ? OFFSET ?',
                              (doc['id'], page_size, (page - 1) * page_size)).fetchall()
        rows = []
        comparison_keys = ('status', 'reasons', 'matches')
        if self.rates.nas:
            comparison_keys += ('date_errors', 'rate_errors', 'differences')
        columns = json.loads(doc['columns_json'])
        for record in records:
            row = self._public_row(self._row(record, columns))
            result = comparisons.get(row['id'], {'status': 'not_compared', 'reasons': [], 'matches': []})
            row['comparison'] = {key: result[key] for key in comparison_keys if key in result}
            rows.append(row)
        total = con.execute('SELECT count(*) FROM rows WHERE document_id=? AND deleted=0', (doc['id'],)).fetchone()[0]
        return {'document': self._public_document(doc), 'columns': json.loads(doc['columns_json']), 'rows': rows,
                'total': total, 'page': page, 'page_size': page_size, 'batch_id': doc['batch_id'], 'comparison_stale': stale}

    def list(self, page=1, page_size=100):
        if type(page) is not int or type(page_size) is not int or page < 1 or not 1 <= page_size <= 100:
            raise ValueError('分页条件无效')
        with self.connection() as con:
            latest = con.execute('SELECT id FROM documents WHERE deleted=0 ORDER BY created_at DESC,id DESC LIMIT 1').fetchone()
            if not latest:
                return {'document': None, 'columns': [], 'rows': [], 'total': 0, 'page': page, 'page_size': page_size,
                        'batch_id': None, 'comparison_stale': False}
            return self._view(con, self._document(con, latest[0]), page, page_size)

    def ingest(self, data, filename):
        stamp = now()
        filename = clean_filename(filename)
        table = read_transaction_table(data, filename)
        bounded_dump(table, MAX_INPUT_BYTES)
        ident = uuid.uuid4().hex
        with self.connection(write=True) as con:
            con.execute('''INSERT INTO documents(id,filename,version,created_at,updated_at,columns_json,source,sha256)
                           VALUES (?,?,1,?,?,?,?,?)''',
                        (ident, filename, stamp, stamp, dumps(table['columns']), data, hashlib.sha256(data).hexdigest()))
            for ordinal, row in enumerate(table['rows']):
                con.execute('INSERT INTO rows(id,document_id,version,ordinal,value) VALUES (?,?,1,?,?)',
                            (uuid.uuid4().hex, ident, ordinal, dumps(row)))
            con.execute('INSERT INTO audits(document_id,action,at,after_value) VALUES (?,?,?,?)',
                        (ident, 'upload', stamp, dumps({'filename': filename, 'sha256': hashlib.sha256(data).hexdigest(), 'version': 1})))
            doc = self._document(con, ident)
            self._compare(con, doc)
            if self.rates.nas and self.queue_posting is not None:
                self.queue_posting(con, doc['batch_id'])
            return self._view(con, doc)

    def save(self, document_id, row_id, version, cells):
        if not isinstance(cells, dict) or not cells or any(not isinstance(key, str) or not isinstance(value, str)
                or len(value) > 32767 or any(ord(char) < 32 and char not in '\t\n\r' for char in value) for key, value in cells.items()):
            raise ValueError('cells必须为非空列id到有界字符串的对象')
        return self._edit(document_id, row_id, version, cells)

    def delete(self, document_id, row_id, version):
        return self._edit(document_id, row_id, version, None)

    def _edit(self, document_id, row_id, version, cells):
        with self.connection(write=True) as con:
            doc = self._document(con, document_id)
            record = con.execute('SELECT * FROM rows WHERE document_id=? AND id=? AND deleted=0', (document_id, row_id)).fetchone()
            if record is None:
                raise KeyError(row_id)
            row = self._row(record, json.loads(doc['columns_json']))
            self._version(row, version)
            before = dumps(row)
            if cells is not None:
                if not set(cells) <= set(row['cells']):
                    raise ValueError('cells包含未知列id')
                row['cells'].update(cells)
                row['_edited'] = sorted(set(row['_edited']) | set(cells))
                transaction_values(row)
            row['version'] += 1
            deleted = int(cells is None)
            updated = bounded_dump(row, MAX_INPUT_BYTES)
            total_bytes = con.execute('SELECT coalesce(sum(length(CAST(value AS BLOB))),0) FROM rows WHERE document_id=? AND deleted=0 AND id!=?',
                                      (document_id, row_id)).fetchone()[0]
            if not deleted and total_bytes + len(updated.encode()) > MAX_INPUT_BYTES:
                raise ValueError('交易工作表超过字节限额')
            con.execute('UPDATE rows SET version=?,deleted=?,value=? WHERE id=?', (row['version'], deleted, updated, row_id))
            stamp = now()
            con.execute('UPDATE documents SET version=version+1,updated_at=? WHERE id=?', (stamp, document_id))
            con.execute('INSERT INTO audits(document_id,row_id,action,at,before_value,after_value) VALUES (?,?,?,?,?,?)',
                        (document_id, row_id, 'delete' if deleted else 'save', stamp, before,
                         dumps({'row': row, 'deleted': bool(deleted), 'document_version': doc['version'] + 1})))
            doc['version'] += 1
            if deleted:
                return self._view(con, doc)
            public = self._public_row(row)
            public['comparison'] = {'status': 'not_compared', 'reasons': [], 'matches': []}
            return {'document': self._public_document(doc), 'row': public, 'batch_id': doc['batch_id'], 'comparison_stale': True}

    def compare(self, ident, version=MISSING):
        with self.connection(write=True) as con:
            doc = self._document(con, ident)
            if version is not MISSING:
                self._version(doc, version)
            self._compare(con, doc)
            return self._view(con, doc)

    def batch(self, ident):
        with self.connection() as con:
            row = con.execute('SELECT value FROM snapshots WHERE id=?', (ident,)).fetchone()
            if row is None:
                raise KeyError(ident)
            return json.loads(row[0])

    def batches(self):
        with self.connection() as con:
            items = []
            for record in con.execute('SELECT value FROM snapshots'):
                batch = json.loads(record[0])
                items.append({key: batch[key] for key in ('id', 'filename', 'created_at', 'counts')})
            return {'items': items, 'total': len(items)}
