"""Team accounts, expiring server-side sessions and append-only audit events.

The security database is separate from the high-volume announcement database.
No password, session token or request body is written to audit logs.
"""
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

ROLES = ('admin', 'member', 'viewer')
COOKIE = 'bidmonitor_session'
SESSION_SECONDS = 12 * 3600
MAX_PENDING_NOTICE_REQUESTS = 32


class NoticeRequestLimitError(ValueError):
    pass


def password_hash(password):
    if not isinstance(password, str) or not 12 <= len(password) <= 256:
        raise ValueError('密码须为 12–256 个字符')
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=131072, r=8, p=1, maxmem=256*1024*1024).hex()
    return f'scrypt$131072$8$1${salt}${digest}'


def password_matches(password, encoded):
    try:
        parts=encoded.split('$')
        if len(parts)==3:
            _,salt,expected=parts
            n,r,p=131072,8,1
        else:
            algorithm,n,r,p,salt,expected=parts
            if algorithm!='scrypt':return False
            n,r,p=int(n),int(r),int(p)
            if n not in (16384,32768,65536,131072) or r!=8 or not 1<=p<=5:return False
        actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=n, r=r, p=p, maxmem=256*1024*1024).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError, AttributeError):
        return False


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


class SecurityStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS users(
                    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL, role TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions(
                    token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
                    csrf TEXT NOT NULL, expires_at INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires_at);
                CREATE TABLE IF NOT EXISTS account_notice_requests(
                    id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    project_id TEXT NOT NULL, title TEXT NOT NULL, requested_at INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','approved','revoked')),
                    change_id INTEGER NOT NULL, UNIQUE(user_id,project_id));
                CREATE INDEX IF NOT EXISTS account_notice_states ON account_notice_requests(user_id,status);
                CREATE INDEX IF NOT EXISTS account_notice_changes ON account_notice_requests(user_id,change_id);
                CREATE INDEX IF NOT EXISTS notice_request_queue ON account_notice_requests(status,change_id);
                CREATE TABLE IF NOT EXISTS personal_subscriptions(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name TEXT NOT NULL, filters TEXT NOT NULL, read_through INTEGER NOT NULL,
                    UNIQUE(user_id,name));
                CREATE TABLE IF NOT EXISTS personal_favorites(
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    project_id TEXT NOT NULL, PRIMARY KEY(user_id,project_id));
                CREATE TABLE IF NOT EXISTS login_attempts(
                    id INTEGER PRIMARY KEY, subject TEXT NOT NULL, at INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS login_attempts_subject ON login_attempts(subject,at);
                CREATE TABLE IF NOT EXISTS audit_events(
                    id INTEGER PRIMARY KEY, at INTEGER NOT NULL, user_id INTEGER,
                    action TEXT NOT NULL, target TEXT NOT NULL, status INTEGER NOT NULL);
            ''')
        os.chmod(self.path, 0o600)
        self._dummy_hash = password_hash(secrets.token_urlsafe(24))

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    def create_user(self, username, password, role='member'):
        username = str(username).strip()
        if not 2 <= len(username) <= 60 or any(not (c.isalnum() or c in '._-') for c in username):
            raise ValueError('账号须为 2–60 个字母、数字、中文或 ._-')
        if role not in ROLES:
            raise ValueError('未知角色')
        encoded = password_hash(password)
        try:
            with self.connection() as db:
                key = db.execute('INSERT INTO users(username,password_hash,role,created_at) VALUES (?,?,?,?)',
                                 (username, encoded, role, int(time.time()))).lastrowid
        except sqlite3.IntegrityError:
            raise ValueError('账号已存在') from None
        return {'id': key, 'username': username, 'role': role, 'active': True, 'source_access': role == 'admin'}

    def users(self):
        with self.connection() as db:
            return [dict(row, source_access=row['role'] == 'admin')
                    for row in db.execute('SELECT id,username,role,active,created_at FROM users ORDER BY id')]

    def authenticate(self, username, password, peer):
        now = int(time.time())
        subject = hashlib.sha256((peer + ':' + username).encode()).hexdigest()
        peer_subject = hashlib.sha256(('peer:' + peer).encode()).hexdigest()
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM login_attempts WHERE at<?', (now - 900,))
            count = db.execute('SELECT count(*) FROM login_attempts WHERE subject=?', (subject,)).fetchone()[0]
            peer_count = db.execute('SELECT count(*) FROM login_attempts WHERE subject=?', (peer_subject,)).fetchone()[0]
            if count >= 10 or peer_count >= 100:
                return None, 'rate_limited'
            user = db.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
            valid = password_matches(password, user['password_hash'] if user else self._dummy_hash)
            if not valid or not user or not user['active']:
                db.executemany('INSERT INTO login_attempts(subject,at) VALUES (?,?)', [(subject,now),(peer_subject,now)])
                return None, 'invalid'
            if user['password_hash'].count('$')==2:
                db.execute('UPDATE users SET password_hash=? WHERE id=?',(password_hash(password),user['id']))
            db.execute('DELETE FROM login_attempts WHERE subject=?', (subject,))
            db.execute('DELETE FROM sessions WHERE expires_at<=?', (now,))
            token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            db.execute('INSERT INTO sessions VALUES (?,?,?,?)',
                       (token_hash(token), user['id'], csrf, now + SESSION_SECONDS))
        profile = {k: user[k] for k in ('id','username','role')}
        profile['source_access'] = user['role'] == 'admin'
        return {'token': token, 'csrf': csrf, 'user': profile}, None

    def session(self, token):
        if not token or len(token) > 128:
            return None
        with self.connection() as db:
            row = db.execute('''SELECT u.id,u.username,u.role,s.csrf,
                               CAST(COALESCE((SELECT max(change_id) FROM account_notice_requests
                                              WHERE user_id=u.id),0) AS TEXT) AS source_access_revision
                              FROM sessions s JOIN users u ON u.id=s.user_id
                              WHERE s.token_hash=? AND s.expires_at>? AND u.active=1''',
                             (token_hash(token), int(time.time()))).fetchone()
        return dict(row, source_access=row['role'] == 'admin') if row else None

    def request_notice_access(self, user_id, project_id, title):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            account = db.execute('SELECT role FROM users WHERE id=? AND active=1', (user_id,)).fetchone()
            if not account:
                raise PermissionError('账号未启用')
            row = db.execute('SELECT id,project_id,status FROM account_notice_requests WHERE user_id=? AND project_id=?',
                             (user_id, project_id)).fetchone()
            if account['role'] == 'admin':
                return {'id': None, 'project_id': project_id, 'status': 'approved'}
            if row and row['status'] != 'revoked':
                return dict(row)
            pending = db.execute("SELECT count(*) FROM account_notice_requests WHERE user_id=? AND status='pending'",
                                 (user_id,)).fetchone()[0]
            if pending >= MAX_PENDING_NOTICE_REQUESTS:
                raise NoticeRequestLimitError('待确认申请已达上限，请先处理已有申请')
            reference, now = 'BM-' + secrets.token_hex(16).upper(), int(time.time())
            target = f'{reference} user:{user_id} project:{project_id}'
            event = db.execute("INSERT INTO audit_events(at,user_id,action,target,status) VALUES (?,?,'notice_requested',?,200)",
                               (now, user_id, target)).lastrowid
            # Reapplying after a revocation issues a new reference. A stale payment
            # confirmation for the previous reference cannot unlock the new order.
            db.execute('''INSERT INTO account_notice_requests(id,user_id,project_id,title,requested_at,status,change_id)
                          VALUES (?,?,?,?,?,'pending',?)
                          ON CONFLICT(user_id,project_id) DO UPDATE SET id=excluded.id,title=excluded.title,
                              requested_at=excluded.requested_at,status='pending',change_id=excluded.change_id''',
                       (reference, user_id, project_id, title[:500], now, event))
            return {'id': reference, 'project_id': project_id, 'status': 'pending'}

    def notice_receipt(self, user_id, project_id):
        with self.connection() as db:
            row = db.execute('SELECT id,project_id,status FROM account_notice_requests WHERE user_id=? AND project_id=?',
                             (user_id, project_id)).fetchone()
        return dict(row) if row else None

    def review_notice_request(self, actor_id, reference, status):
        if status not in ('approved', 'revoked'):
            raise ValueError('无效的申请状态')
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute("SELECT 1 FROM users WHERE id=? AND active=1 AND role='admin'", (actor_id,)).fetchone():
                raise PermissionError('需要管理员权限')
            row = db.execute('SELECT status,user_id,project_id FROM account_notice_requests WHERE id=?', (reference,)).fetchone()
            if not row:
                raise KeyError(reference)
            if row['status'] == status:
                return
            if row['status'] == 'revoked':
                raise ValueError('原申请已撤回，请使用用户重新申请后生成的编号')
            target = f"{reference} user:{row['user_id']} project:{row['project_id']}"
            event = db.execute('INSERT INTO audit_events(at,user_id,action,target,status) VALUES (?,?,?,?,200)',
                               (int(time.time()), actor_id, 'notice_' + status, target)).lastrowid
            db.execute('UPDATE account_notice_requests SET status=?,change_id=? WHERE id=?', (status, event, reference))

    def notice_requests(self, status, limit, offset):
        with self.connection() as db:
            db.execute('BEGIN')
            total = db.execute('SELECT count(*) FROM account_notice_requests WHERE status=?', (status,)).fetchone()[0]
            rows = db.execute('''SELECT r.id,r.user_id,u.username,r.project_id,r.title,r.status,r.requested_at
                                 FROM account_notice_requests r JOIN users u ON u.id=r.user_id
                                 WHERE r.status=? ORDER BY r.change_id DESC LIMIT ? OFFSET ?''', (status, limit, offset))
            return {'items': [dict(row) for row in rows], 'total': total}

    def notice_access_states(self, user_id):
        with self.connection() as db:
            return dict(db.execute('SELECT project_id,status FROM account_notice_requests WHERE user_id=?', (user_id,)))

    def logout(self, token):
        with self.connection() as db:
            db.execute('DELETE FROM sessions WHERE token_hash=?', (token_hash(token or ''),))

    def change_password(self, user_id, old_password, new_password):
        with self.connection() as db:
            user = db.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
            if not user or not user['active'] or not password_matches(old_password, user['password_hash']):
                raise ValueError('当前密码不正确')
            encoded = password_hash(new_password)
            # A concurrent administrator reset can commit while scrypt is running.
            changed = db.execute('UPDATE users SET password_hash=? WHERE id=? AND active=1 AND password_hash=?',
                                 (encoded, user_id, user['password_hash'])).rowcount
            if changed != 1:
                raise ValueError('账号状态或密码已更新，请重新登录')
            db.execute('DELETE FROM sessions WHERE user_id=?', (user_id,))

    def update_user(self, key, active, role):
        if role not in ROLES:
            raise ValueError('未知角色')
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            user = db.execute('SELECT * FROM users WHERE id=?', (key,)).fetchone()
            if not user:
                raise KeyError(key)
            admins = db.execute("SELECT count(*) FROM users WHERE active=1 AND role='admin'").fetchone()[0]
            if user['active'] and user['role']=='admin' and admins<=1 and (not active or role!='admin'):
                raise ValueError('必须保留至少一个启用的管理员')
            db.execute('UPDATE users SET active=?,role=? WHERE id=?', (int(active),role,key))
            db.execute('DELETE FROM sessions WHERE user_id=?', (key,))

    def reset_password(self, username, password):
        encoded = password_hash(password)
        with self.connection() as db:
            user = db.execute('SELECT id FROM users WHERE username=?', (username,)).fetchone()
            if not user:
                raise ValueError('账号不存在')
            db.execute('UPDATE users SET password_hash=? WHERE id=?', (encoded,user['id']))
            db.execute('DELETE FROM sessions WHERE user_id=?', (user['id'],))

    def audit(self, user_id, action, target, status):
        with self.connection() as db:
            db.execute('INSERT INTO audit_events(at,user_id,action,target,status) VALUES (?,?,?,?,?)',
                       (int(time.time()),user_id,action[:60],target[:200],status))

    def audit_events(self, limit=100):
        with self.connection() as db:
            return [dict(r) for r in db.execute('''SELECT a.id,a.at,u.username,a.action,a.target,a.status
                FROM audit_events a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.id DESC LIMIT ?''',(limit,))]


class RequestBodyLimitMiddleware:
    """Bound chunked bodies as well as requests declaring Content-Length."""
    def __init__(self, app, max_bytes=2_100_000):
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['method'] in ('GET','HEAD','OPTIONS'):
            return await self.app(scope, receive, send)
        from starlette.responses import JSONResponse
        headers = dict(scope.get('headers', []))
        try:
            declared = int(headers.get(b'content-length', b'0'))
        except ValueError:
            return await JSONResponse({'detail':'无效请求长度'},status_code=400)(scope,receive,send)
        if declared > self.max_bytes:
            return await JSONResponse({'detail':'请求超过大小限制'},status_code=413)(scope,receive,send)
        chunks, size = [], 0
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            size += len(message.get('body',b''))
            if size > self.max_bytes:
                return await JSONResponse({'detail':'请求超过大小限制'},status_code=413)(scope,receive,send)
            chunks.append(message)
            if not message.get('more_body',False):
                break
        iterator = iter(chunks)
        async def replay():
            try:
                return next(iterator)
            except StopIteration:
                return await receive()
        await self.app(scope,replay,send)
