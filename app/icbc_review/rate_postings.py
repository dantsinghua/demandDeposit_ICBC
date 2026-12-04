"""Deliver newly uploaded successful comparisons to the NAS ledger after source commit."""
import logging
import sqlite3
import threading

LOG = logging.getLogger('icbc_deposit')


def queue_posting(con, batch_id):
    # The upload, immutable comparison and receipt request commit together.
    con.execute('CREATE TABLE IF NOT EXISTS pending_postings (batch_id TEXT PRIMARY KEY)')
    con.execute('INSERT OR IGNORE INTO pending_postings VALUES (?)', (batch_id,))


class PostingDelivery:
    def __init__(self, operations, transactions, letters):
        self.operations = operations
        self.sources = (('transaction', transactions), ('legacy', letters))
        self.lock = threading.Lock()
        for _, source in self.sources:
            source.queue_posting = queue_posting

    def deliver(self):
        if not self.lock.acquire(blocking=False):
            return
        try:
            for kind, source in self.sources:
                with source.connection() as con:
                    exists = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_postings'").fetchone()
                    pending = con.execute('SELECT batch_id FROM pending_postings ORDER BY rowid LIMIT 32').fetchall() if exists else []
                for row in pending:
                    # confirm is idempotent by source+batch, including after a crash before ACK.
                    self.operations.confirm(row[0], kind)
                    with source.connection(write=True) as con:
                        con.execute('DELETE FROM pending_postings WHERE batch_id=?', row)
        except (sqlite3.Error, ValueError, KeyError, RuntimeError) as exc:
            LOG.error('posting_delivery_pending type=%s', type(exc).__name__)
        finally:
            self.lock.release()
