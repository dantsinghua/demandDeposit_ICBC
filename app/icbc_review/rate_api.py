"""Socket-independent rate routes; the host owns JSON/origin enforcement."""
import base64
import binascii
import hashlib
import re
from urllib.parse import quote

from .rate_domain import RateConflictError
from .rate_files import MAX_BYTES, read_transactions, write_xlsx
from .rate_documents import DOCX_MIME
from .rate_store import MISSING, dumps
from .rate_transactions import TransactionStore
from .rate_preview import LetterPreview, PreviewBusy, PreviewUnavailable


class RateApi:
    def __init__(self, store, ocr=None):
        self.store = store
        self.transactions = TransactionStore(store.root.parent, store)
        self.preview = LetterPreview(ocr)

    @staticmethod
    def _response(status, value, mime='application/json; charset=utf-8', extra=None):
        body = value if isinstance(value, bytes) else dumps(value).encode('utf-8')
        headers = {'Content-Type': mime, 'Content-Length': str(len(body)), 'Cache-Control': 'no-store',
                   'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
                   'Content-Security-Policy': "default-src 'none'; frame-ancestors 'none'"}
        headers.update(extra or {})
        return status, headers, body

    @staticmethod
    def _query(query, key, default=''):
        value = query.get(key, default)
        return value[0] if isinstance(value, list) and value else value

    @staticmethod
    def _file(payload):
        encoded = payload.get('file_base64')
        if not isinstance(encoded, str) or len(encoded) > ((MAX_BYTES + 2) // 3) * 4:
            raise ValueError('缺少文件内容或文件超过16MB')
        try:
            return base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError('文件base64无效') from exc

    def handle(self, method, path, query, payload):
        letter = re.fullmatch(r'/api/rate/letters/([a-f0-9]{32})(?:/(file|download|preview|review|delete|delete-result))?', path)
        batch = re.fullmatch(r'/api/rate/batches/([a-f0-9]{32})', path)
        transaction = re.fullmatch(r'/api/rate/transactions/([a-f0-9]{32})/(?:rows/([a-f0-9]{32})/(save|delete)|(compare))', path)
        is_timeline = path == '/api/rate/timeline' and self.store.nas
        if not is_timeline and path not in ('/api/rate/letters', '/api/rate/transactions', '/api/rate/institutions', '/api/rate/batches', '/api/rate/export.xlsx') and not letter and not batch and not transaction:
            raise KeyError(path)
        try:
            if not isinstance(query, dict) or not isinstance(payload, dict):
                raise ValueError('请求参数必须是对象')
            if is_timeline and method == 'GET':
                page = int(self._query(query, 'page', 1))
                size = int(self._query(query, 'page_size', 100))
                if page < 1 or not 1 <= size <= 100:
                    raise ValueError('分页条件无效')
                rows = self.store.effective_segments()
                return self._response(200, {'items': rows[(page-1)*size:page*size], 'total': len(rows),
                                            'page': page, 'page_size': size})
            if path == '/api/rate/transactions':
                if method == 'GET':
                    return self._response(200, self.transactions.list(page=int(self._query(query, 'page', '1')),
                        page_size=int(self._query(query, 'page_size', '100'))))
                if method == 'POST':
                    return self._response(201, self.transactions.ingest(self._file(payload), payload.get('filename')))
            if transaction and method == 'POST':
                ident, row_id, operation, compare = transaction.groups()
                if compare:
                    return self._response(200, self.transactions.compare(ident, payload.get('version', MISSING)))
                if operation == 'save':
                    return self._response(200, self.transactions.save(ident, row_id, payload.get('version'), payload.get('cells')))
                return self._response(200, self.transactions.delete(ident, row_id, payload.get('version')))
            if path == '/api/rate/letters':
                if method == 'GET':
                    result = self.store.list(q=self._query(query, 'q'), status=self._query(query, 'status'),
                        page=int(self._query(query, 'page', '1')), page_size=int(self._query(query, 'page_size', '20')))
                    if self.store.nas:
                        result['effective_timeline'] = True
                    return self._response(200, result)
                if method == 'POST':
                    return self._response(201, self.store.ingest(self._file(payload), payload.get('filename'),
                        {'type': 'manual_upload', 'sent_at': payload.get('sent_at')}))
            if letter:
                ident, operation = letter.groups()
                if method == 'POST' and operation == 'delete-result':
                    return self._response(200, self.store.delete_result(ident, payload.get('version'),
                        payload.get('account_index'), payload.get('segment_index')))
                if method == 'POST' and operation == 'delete':
                    return self._response(200, self.store.delete(ident, payload.get('version')))
                if method == 'GET' and operation is None:
                    return self._response(200, self.store.get(ident))
                if method == 'GET' and operation in ('file','download','preview'):
                    path, filename, digest = self.store.original_file(ident)
                    if operation == 'preview':
                        number = self._query(query, 'page', '1')
                        if not re.fullmatch(r'[1-9][0-9]{0,2}', str(number)):
                            raise ValueError('预览页码无效')
                        count, png = self.preview.page(path, digest, int(number))
                        return self._response(200, png, 'image/png', {'X-Page-Count': str(count), 'X-Page-Number': str(number)})
                    mime = {'.pdf': 'application/pdf', '.png': 'image/png', '.jpg': 'image/jpeg', '.webp': 'image/webp', '.bmp': 'image/bmp', '.docx': DOCX_MIME, '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', '.xls': 'application/vnd.ms-excel'}[path.suffix]
                    if not 0 < path.stat().st_size <= MAX_BYTES:
                        raise ValueError('留存原件大小异常')
                    original = path.read_bytes()
                    if hashlib.sha256(original).hexdigest() != digest:
                        raise RateConflictError('留存原件摘要不一致，不能下载')
                    if operation == 'download':
                        disposition = 'attachment; filename="rate-letter' + path.suffix + '"; filename*=UTF-8\'\'' + quote(filename, safe='')
                        return self._response(200, original, mime, {'Content-Disposition': disposition})
                    disposition = 'attachment' if path.suffix in ('.docx', '.xls', '.xlsx') else 'inline'
                    return self._response(200, original, mime, {'Content-Disposition': disposition + '; filename="rate-letter' + path.suffix + '"'})
                if method == 'POST' and operation == 'review':
                    options = {'sent_at': payload['sent_at']} if 'sent_at' in payload else {}
                    return self._response(200, self.store.review(ident, payload.get('version'), payload.get('values'),
                        action=payload.get('action', 'save'), note=payload.get('note', ''), **options))
            if path == '/api/rate/institutions' and method == 'GET':
                return self._response(200, self.store.institutions(self._query(query, 'q')))
            if path == '/api/rate/batches':
                if method == 'GET':
                    items = self.store.batches()['items'] + self.transactions.batches()['items']
                    items.sort(key=lambda item: (item['created_at'], item['id']), reverse=True)
                    return self._response(200, {'items': items, 'total': len(items)})
                if method == 'POST':
                    rows = read_transactions(self._file(payload), payload.get('filename'))
                    return self._response(201, self.store.compare(rows, payload.get('filename'), payload.get('unit', 'auto')))
            if batch and method == 'GET':
                try:
                    value = self.store.batch(batch[1])
                except KeyError:
                    value = self.transactions.batch(batch[1])
                return self._response(200, value)
            if path == '/api/rate/export.xlsx' and method == 'GET':
                return self._response(200, write_xlsx(self.store.export_rows()),
                    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    {'Content-Disposition': 'attachment; filename="rate-results.xlsx"'})
            return self._response(405, {'error': '不支持该请求方法', 'code': 'METHOD_NOT_ALLOWED'})
        except PreviewBusy as exc:
            return self._response(503, {'error': str(exc), 'code': 'PREVIEW_BUSY'}, extra={'Retry-After': '2'})
        except PreviewUnavailable as exc:
            return self._response(422, {'error': str(exc), 'code': 'PREVIEW_UNAVAILABLE'})
        except RateConflictError as exc:
            return self._response(409, {'error': str(exc), 'code': 'VERSION_CONFLICT'})
        except (KeyError, FileNotFoundError):
            return self._response(404, {'error': '利率记录或原件不存在', 'code': 'NOT_FOUND'})
        except (ValueError, TypeError, UnicodeError) as exc:
            return self._response(400, {'error': str(exc)[:300], 'code': 'INVALID_INPUT'})
