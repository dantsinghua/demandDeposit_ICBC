"""Authenticated, upload-only rate-letter service. No Windows collector imports."""
import argparse
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
from pathlib import Path
import signal
import threading
import time
from urllib.parse import urlsplit, parse_qs

from .deposit_auth import SessionAuth, AuthError
from .ocr import OfflineOcr
from .rate_store import RateStore
from .rate_api import RateApi
from .rate_operations_api import OperationsApi
from .rate_postings import PostingDelivery

MAX_BODY = 24 * 1024 * 1024
WEB_ROOT = Path(__file__).resolve().parent.parent / 'web'
LOG = logging.getLogger('icbc_deposit')
COOKIE = 'icbc_deposit_session'


class DepositApp:
    def __init__(self, root, auth_file, public_url='http://127.0.0.1:18767/deposit', ocr=None, clock=time.time, *, workbench=False, workspace="icbc", initialize_workbench=False, baseline_dir=None):
        url = urlsplit(public_url)
        if url.scheme not in ('https', 'http') or not url.netloc or url.username or url.password or url.query or url.fragment or url.path.rstrip('/') != '/deposit':
            raise ValueError('公开地址必须为http(s)://主机/deposit')
        if url.scheme == 'http' and url.hostname not in ('127.0.0.1', 'localhost', '::1'):
            raise ValueError('非本机部署必须使用HTTPS')
        self.origin, self.base = f'{url.scheme}://{url.netloc}', '/deposit'
        self.clock = clock
        self.secure = url.scheme == 'https'
        if workbench and not initialize_workbench:
            bundle = Path(root) / 'rate_review'
            for name in ('workbench.sqlite3','rate.sqlite3','transactions.sqlite3','operations.sqlite3'):
                if not (bundle/name).is_file() or (bundle/name).is_symlink():
                    raise RuntimeError('工作台正式启动需要已验证的迁移库及已有三个业务库')
        self.auth = SessionAuth(Path(root) / 'auth', auth_file, clock=clock)
        self.store = RateStore(root, nas=True)
        self.ocr = ocr or OfflineOcr()
        self.api = RateApi(self.store, self.ocr)
        self.operations_api = OperationsApi(self.store, self.api.transactions)
        self.store.projection_factory = self.operations_api.operations.projection
        self.workbench = None
        if workbench:
            from .rate_workbench_http import WorkbenchHttp
            self.workbench = WorkbenchHttp(self, root, workspace, initialize_workbench, baseline_dir)
        self.delivery = PostingDelivery(self.operations_api.operations, self.api.transactions, self.store)

    @staticmethod
    def response(status, value, mime='application/json; charset=utf-8', extra=None):
        body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        headers = {'Content-Type': mime, 'Content-Length': str(len(body)), 'Cache-Control': 'no-store',
                   'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
                   'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"}
        headers.update(extra or {})
        return status, headers, body

    def _cookie(self, token, expire=False):
        value = f'{COOKIE}={token}; Path=/deposit/; Max-Age={0 if expire else 86400}; HttpOnly; SameSite=Strict'
        return value + ('; Secure' if self.secure else '')

    @staticmethod
    def _token(headers):
        raw = headers.get('cookie', '')
        if len(raw) > 8192:
            return ''
        cookies = SimpleCookie()
        try:
            cookies.load(raw)
            return cookies[COOKIE].value if COOKIE in cookies else ''
        except CookieError:
            return ''

    def handle(self, method, target, headers, body, peer='local'):
        try:
            return self._handle(method, target, {k.lower(): v for k, v in headers.items()}, body, peer)
        except AuthError as exc:
            return self.response(exc.status, {'error': str(exc), 'code': 'AUTH_REQUIRED' if exc.status == 401 else 'LOGIN_LIMIT'})
        except KeyError:
            return self.response(404, {'error': '资源不存在'})
        except (ValueError, TypeError, UnicodeError):
            return self.response(400, {'error': '请求格式无效'})
        except Exception as exc:
            LOG.error('request_failed stage=http code=REQUEST_FAILED type=%s', type(exc).__name__)
            return self.response(500, {'error': '服务处理失败，请稍后重试'})

    def _handle(self, method, target, headers, body, peer):
        if not isinstance(body, bytes) or len(body) > MAX_BODY:
            return self.response(413, {'error': '请求超过24MB'})
        parsed = urlsplit(target)
        if parsed.netloc or parsed.scheme or '%' in parsed.path or '//' in parsed.path:
            raise KeyError(target)
        if parsed.path == self.base and method == 'GET':
            return self.response(308, b'', extra={'Location': self.base+'/'})
        if not parsed.path.startswith(self.base+'/'):
            raise KeyError(target)
        route = parsed.path[len(self.base):]
        query = parse_qs(parsed.query, max_num_fields=20)
        if self.workbench and method == 'GET' and route == '/balance':
            return self.response(308, b'', extra={'Location': self.base + '/balance/'})
        workbench_route = self.workbench and (
            route.startswith('/api/v1/') or route in ('/api/rate/ops/ledger/export.xlsx','/api/rate/ops/ledger'))
        if method not in (('GET','POST','PUT','DELETE') if workbench_route else ('GET','POST')):
            return self.response(405, {'error': '不支持该方法'}, extra={'Allow': 'GET, POST'})
        public = {'/login': ('deposit/login.html', 'text/html; charset=utf-8'),
                  '/login.js': ('deposit/login.js', 'text/javascript; charset=utf-8'),
                  '/style.css': ('style.css', 'text/css; charset=utf-8'),
                  '/deposit.css': ('deposit/style.css', 'text/css; charset=utf-8')}
        if self.workbench and route.startswith('/workbench/'):
            from .rate_workbench_http import ASSETS, PUBLIC
            filename = route.removeprefix('/workbench/')
            if method == 'GET' and filename in ASSETS and filename in PUBLIC:
                return self.response(200,(WEB_ROOT/'workbench'/filename).read_bytes(),ASSETS[filename])
        if method == 'GET' and route in public:
            name, mime = public[route]
            return self.response(200, (WEB_ROOT/name).read_bytes(), mime)
        token = self._token(headers)
        session = self.auth.session(token)
        if method == 'GET' and route == '/api/session':
            return self.response(200, session or {'authenticated': False})
        if workbench_route:
            if not session:
                return self.response(401, {'code':'AUTH_REQUIRED','message':'请先登录','details':[]})
            if method != 'GET':
                if headers.get('origin') != self.origin:
                    return self.response(403, {'code':'ORIGIN_REJECTED','message':'来源校验失败','details':[]})
                if not hmac.compare_digest(headers.get('x-csrf-token',''),session['csrf_token']):
                    return self.response(403, {'code':'CSRF_REJECTED','message':'会话校验失败','details':[]})
            return self.workbench.serve(method,route,headers,body,query,session)
        if method == 'POST':
            if headers.get('origin') != self.origin:
                return self.response(403, {'error': '请求来源不匹配', 'code': 'ORIGIN_REJECTED'})
            if headers.get('content-type', '').split(';')[0].strip().lower() != 'application/json':
                return self.response(415, {'error': '请求必须使用JSON'})
        if method == 'POST' and route == '/api/login':
            if len(body) > 4096:
                return self.response(413, {'error': '登录请求过大'})
            value = json.loads(body or b'{}')
            if not isinstance(value, dict):
                raise ValueError('login')
            new_token, value = self.auth.login(value.get('username'), value.get('password'), peer)
            if token:
                self.auth.logout(token)
            return self.response(200, value, extra={'Set-Cookie': self._cookie(new_token)})
        if not session:
            if method == 'GET' and (route == '/' or (self.workbench and route == '/balance/')):
                login = self.base + '/login' + ('?next=balance' if route == '/balance/' else '')
                return self.response(303, b'', extra={'Location': login})
            return self.response(401, {'error': '请登录，登录有效期24小时', 'code': 'AUTH_REQUIRED'})
        if self.workbench and method == 'GET':
            if route in ('/', '/balance/'):
                page = 'balance.html' if route == '/balance/' else 'index.html'
                return self.response(200, (WEB_ROOT/'workbench'/page).read_bytes(), 'text/html; charset=utf-8')
            if route.startswith('/workbench/') and filename in ASSETS:
                return self.response(200,(WEB_ROOT/'workbench'/filename).read_bytes(),ASSETS[filename])
        if self.workbench and method != 'GET' and route.startswith('/api/rate/'):
            return self.response(409, {'code':'LEGACY_WRITE_DISABLED','error':'请使用当前工作台提交操作'})
        payload = {}
        if method == 'POST':
            csrf = headers.get('x-csrf-token', '')
            if not isinstance(csrf, str) or not hmac.compare_digest(csrf, session['csrf_token']):
                return self.response(403, {'error': '会话校验失败，请刷新页面', 'code': 'CSRF_REJECTED'})
            payload = json.loads(body or b'{}')
            if not isinstance(payload, dict):
                raise ValueError('payload')
        if method == 'POST' and route == '/api/logout':
            self.auth.logout(token)
            return self.response(200, {'authenticated': False}, extra={'Set-Cookie': self._cookie('', True)})
        assets = {'/': ('deposit/index.html', 'text/html; charset=utf-8'),
                  '/app.js': ('deposit/app.js', 'text/javascript; charset=utf-8'),
                  '/quarter-history.js': ('deposit/quarter-history.js', 'text/javascript; charset=utf-8'),
                  '/operations.js': ('deposit/operations.js', 'text/javascript; charset=utf-8'),
                  '/rate.js': ('rate.js', 'text/javascript; charset=utf-8')}
        if method == 'GET' and route in assets:
            name, mime = assets[route]
            return self.response(200, (WEB_ROOT/name).read_bytes(), mime)
        if method == 'GET' and route == '/api/status':
            counts = self.store.list(page_size=1)['counts']
            return self.response(200, {'application_id': 'icbc_deposit', 'ocr': self.ocr.status(), 'queue': counts,
                                       'authentication_required': True})
        if route.startswith('/api/rate/ops/'):
            return self.operations_api.handle(method, route, query, payload, actor=session['username'])
        if route.startswith('/api/rate/'):
            response = self.api.handle(method, route, query, payload)
            if method == 'POST' and response[0] == 201 and route in ('/api/rate/transactions', '/api/rate/batches'):
                self.delivery.deliver()
            return response
        raise KeyError(route)


class RateWorker:
    def __init__(self, app):
        self.app = app
        self.delivery = getattr(app, 'delivery', None)
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, name='deposit-ocr', daemon=True)

    def run_once(self):
        doc = self.app.store.claim()
        if not doc:
            return False
        try:
            from .rate_ocr import recognize
            ocr, result = recognize(self.app.store.file_path(doc['id']), self.app.ocr)
            self.app.store.complete(doc['id'], ocr, result)
        except Exception as exc:
            from .rate_errors import diagnostic
            failure = diagnostic(exc)
            self.app.store.fail(doc['id'], f'[{failure.stage}:{failure.code}] {failure.safe_message}')
            LOG.error('ocr_failed id=%s stage=%s code=%s', doc['id'], failure.stage, failure.code)
        return True

    def run(self):
        next_delivery = 0.0
        while not self.stop_event.is_set():
            try:
                if self.delivery is not None and time.monotonic() >= next_delivery:
                    self.delivery.deliver()
                    if getattr(self.app,'workbench',None):
                        self.app.workbench.deliver()
                    next_delivery = time.monotonic() + 15
                if getattr(self.app,'workbench',None):
                    worked = self.app.workbench.run_once()
                else:
                    worked = self.run_once()
                if not worked:
                    self.stop_event.wait(1)
            except Exception as exc:
                LOG.error('worker_failed stage=storage code=WORKER_STORAGE_FAILED type=%s', type(exc).__name__)
                self.stop_event.wait(3)


def make_server(app, host, port):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'IcbcDeposit'
        sys_version = ''

        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def dispatch(self):
            try:
                if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) > 1:
                    self.send_error(400)
                    return
                length = int(self.headers.get('Content-Length', 0))
                if not 0 <= length <= MAX_BODY:
                    self.send_error(413)
                    return
                body = self.rfile.read(length)
                if len(body) != length:
                    self.send_error(400)
                    return
                status, headers, payload = self.server.app.handle(self.command, self.path, dict(self.headers), body, self.client_address[0])
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(payload)
            except (ValueError, TimeoutError, ConnectionError):
                self.close_connection = True

        do_GET = dispatch
        do_POST = dispatch
        do_PUT = dispatch
        do_DELETE = dispatch

        def log_message(self, *_args):
            pass

    class Server(ThreadingHTTPServer):
        allow_reuse_address = False
        daemon_threads = True

        def __init__(self):
            self.app, self.slots = app, threading.BoundedSemaphore(16)
            super().__init__((host, port), Handler)

        def process_request(self, request, client_address):
            if not self.slots.acquire(blocking=False):
                self.shutdown_request(request)
                return
            try:
                super().process_request(request, client_address)
            except BaseException:
                self.slots.release()
                raise

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                self.slots.release()

    return Server()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', required=True, type=Path)
    parser.add_argument('--auth-file', required=True, type=Path)
    parser.add_argument('--node', required=True)
    parser.add_argument('--ocr-module', required=True, type=Path)
    parser.add_argument('--public-url', default='http://127.0.0.1:18767/deposit')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=18767)
    parser.add_argument('--workbench', action='store_true', help='Serve the phase-one workbench')
    parser.add_argument('--workspace', default='icbc')
    parser.add_argument('--initialize-workbench', action='store_true', help='Initialize a new empty workbench')
    parser.add_argument('--workbench-baseline-dir', type=Path, help='Frozen read-only rate_review backup used by the migration')
    args = parser.parse_args()
    import fcntl
    args.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (args.data_dir/'.deposit.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        httpd = make_server(None, args.host, args.port)
        try:
            app = DepositApp(args.data_dir, args.auth_file, args.public_url,
                             OfflineOcr('ppocr', args.node, args.ocr_module),workbench=args.workbench,
                             workspace=args.workspace,initialize_workbench=args.initialize_workbench,baseline_dir=args.workbench_baseline_dir)
            httpd.app = app
            if not app.workbench:
                app.store.recover()
            stop = threading.Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: stop.set())
            worker = RateWorker(app)
            worker.thread.start()
            serving = threading.Thread(target=httpd.serve_forever, daemon=True)
            serving.start()
            stop.wait()
            httpd.shutdown()
            worker.stop_event.set()
            worker.thread.join(275)
        finally:
            httpd.server_close()


if __name__ == '__main__':
    main()
