"""Single administrator, persistent opaque sessions, absolute 24-hour expiry."""
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time

TTL = 24 * 60 * 60


class AuthError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def write_credentials(path, password):
    path = Path(path)
    if not isinstance(password, str) or not 8 <= len(password) <= 256:
        raise ValueError('管理员密码长度必须为8至256个字符')
    salt = secrets.token_bytes(32)
    value = {'username': 'admin', 'algorithm': 'scrypt', 'n': 16384, 'r': 8, 'p': 1,
             'salt': salt.hex(), 'digest': hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1).hex()}
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        json.dump(value, stream)


class SessionAuth:
    def __init__(self, data_dir, credential_file, clock=time.time, ttl=TTL):
        if ttl != TTL:
            raise ValueError('登录有效期固定24小时')
        self.clock, self.ttl = clock, ttl
        path = Path(credential_file)
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 4096:
            raise ValueError('管理员凭据文件无效')
        if os.name != 'nt' and path.stat().st_mode & 0o077:
            raise ValueError('管理员凭据文件必须仅所属用户可读写')
        config = json.loads(path.read_text(encoding='utf-8'))
        if config.get('username') != 'admin' or config.get('algorithm') != 'scrypt' or (
                config.get('n'), config.get('r'), config.get('p')) != (16384, 8, 1):
            raise ValueError('管理员凭据配置不受支持')
        self.salt, self.digest = bytes.fromhex(config['salt']), bytes.fromhex(config['digest'])
        if len(self.salt) != 32 or len(self.digest) != 64:
            raise ValueError('管理员凭据摘要无效')
        # Changing the password invalidates every session, including after restart.
        self.generation = hashlib.sha256(self.salt + self.digest).hexdigest()
        root = Path(data_dir)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = root / 'auth.sqlite3'
        self.login_slots = threading.BoundedSemaphore(2)
        self.login_lock = threading.Lock()
        with self.connection() as con:
            con.execute('CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY,csrf TEXT NOT NULL,expires REAL NOT NULL,generation TEXT NOT NULL)')
            con.execute('CREATE TABLE IF NOT EXISTS failures(peer TEXT PRIMARY KEY,count INTEGER NOT NULL,until REAL NOT NULL)')
            con.execute('DELETE FROM sessions WHERE expires<=? OR generation!=?', (self.clock(), self.generation))
        if os.name != 'nt':
            self.db.chmod(0o600)

    @contextmanager
    def connection(self):
        con = sqlite3.connect(self.db, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            with con:
                yield con
        finally:
            con.close()

    @staticmethod
    def _key(token):
        if not isinstance(token, str) or not 32 <= len(token) <= 128:
            return ''
        return hashlib.sha256(token.encode()).hexdigest()

    @staticmethod
    def _public(row):
        return {'authenticated': True, 'username': 'admin', 'expires_at': row['expires'], 'csrf_token': row['csrf']}

    def login(self, username, password, peer):
        if not isinstance(username, str) or not isinstance(password, str) or len(username) > 128 or len(password) > 256:
            raise AuthError(401, '账号或密码错误')
        if not self.login_slots.acquire(blocking=False):
            raise AuthError(429, '登录请求过于频繁，请稍后重试')
        try:
            # Serialize the failure counter with verification: concurrent guesses cannot
            # slip past a read/check/write race. No database transaction spans scrypt.
            with self.login_lock:
                now = self.clock()
                peer_key = hashlib.sha256(str(peer).encode()).hexdigest()
                with self.connection() as con:
                    con.execute('DELETE FROM failures WHERE until<=?', (now,))
                    failed = con.execute('SELECT count,until FROM failures WHERE peer=?', (peer_key,)).fetchone()
                if failed and failed['count'] >= 5:
                    raise AuthError(429, '登录失败次数过多，请5分钟后重试')
                digest = hashlib.scrypt(password.encode(), salt=self.salt, n=16384, r=8, p=1)
                valid = hmac.compare_digest(digest, self.digest) and username == 'admin'
                with self.connection() as con:
                    if not valid:
                        con.execute('INSERT INTO failures VALUES (?,1,?) ON CONFLICT(peer) DO UPDATE SET count=count+1,until=excluded.until', (peer_key, now+300))
                        # A public proxy supplies one trusted peer; also bound cardinality
                        # for direct local clients instead of retaining arbitrary identities.
                        con.execute('DELETE FROM failures WHERE peer IN (SELECT peer FROM failures ORDER BY until DESC LIMIT -1 OFFSET 1024)')
                    else:
                        con.execute('DELETE FROM failures WHERE peer=?', (peer_key,))
                        con.execute('DELETE FROM sessions WHERE expires<=? OR generation!=?', (now, self.generation))
                        if con.execute('SELECT count(*) FROM sessions').fetchone()[0] >= 100:
                            con.execute('DELETE FROM sessions WHERE token=(SELECT token FROM sessions ORDER BY expires LIMIT 1)')
                        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
                        expires = now+self.ttl
                        con.execute('INSERT INTO sessions VALUES (?,?,?,?)', (self._key(token), csrf, expires, self.generation))
                if not valid:
                    raise AuthError(401, '账号或密码错误')
                return token, self._public({'expires': expires, 'csrf': csrf})
        finally:
            self.login_slots.release()

    def session(self, token):
        key = self._key(token)
        if not key:
            return None
        with self.connection() as con:
            row = con.execute('SELECT * FROM sessions WHERE token=? AND expires>? AND generation=?',
                              (key, self.clock(), self.generation)).fetchone()
        return self._public(row) if row else None

    def logout(self, token):
        with self.connection() as con:
            con.execute('DELETE FROM sessions WHERE token=?', (self._key(token),))
