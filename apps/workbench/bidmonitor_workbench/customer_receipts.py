"""Per-notice access after an operator confirms an independently verified payment."""
import argparse
import hashlib
import os
import re
import secrets
import sqlite3
import stat
import time
from contextlib import contextmanager
from pathlib import Path


_APPLICATION_ID = int.from_bytes(b'BMCR', 'big')
_PENDING_LIMIT = 32
_CREATION_LIMIT_PER_MINUTE = 100
_BROWSER_TOKEN = re.compile(r'[A-Za-z0-9_-]{43,128}')
_NOTICE_KEY = re.compile(r'[A-Za-z0-9_-]{1,128}')


class AccessRequestLimitError(ValueError):
    """A new application would exceed a customer or service limit."""


def _browser_hash(token):
    if isinstance(token, str) and _BROWSER_TOKEN.fullmatch(token):
        return hashlib.sha256(b'bidmonitor-customer-v1\0' + token.encode('ascii')).hexdigest()
    return None


class CustomerAccess:
    def __init__(self, path):
        self.path = Path(path).absolute()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Set the file permissions before SQLite has a chance to store any access data.
        fd = os.open(self.path, os.O_RDONLY | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError('请使用仅部署账号可读写的专用授权数据库')
        finally:
            os.close(fd)
        with self._connection() as db:
            db.execute('BEGIN IMMEDIATE')
            identity = db.execute('PRAGMA application_id').fetchone()[0]
            if identity == _APPLICATION_ID:
                return
            if identity or db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone():
                raise ValueError('请指定独立的客户授权库，选中的数据库已有其他用途')
            db.execute('''CREATE TABLE notice_requests(
                reference TEXT PRIMARY KEY,
                browser_hash TEXT NOT NULL,
                notice_id TEXT NOT NULL,
                requested_at INTEGER NOT NULL,
                confirmed_at INTEGER,
                UNIQUE(browser_hash,notice_id)
            )''')
            db.execute('CREATE INDEX pending_requests ON notice_requests(browser_hash) WHERE confirmed_at IS NULL')
            db.execute(f'PRAGMA application_id={_APPLICATION_ID}')

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(self.path, timeout=8)
        try:
            with db:
                yield db
        finally:
            db.close()

    def request(self, browser_token, key):
        browser = _browser_hash(browser_token)
        if not browser or not isinstance(key, str) or not _NOTICE_KEY.fullmatch(key):
            raise ValueError('请刷新预览页后重新申请')
        with self._connection() as db:
            # Duplicate clicks and concurrent requests share a single application.
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('''SELECT reference, confirmed_at FROM notice_requests
                                      WHERE browser_hash=? AND notice_id=?''', (browser, key)).fetchone()
            if existing:
                return {'reference': existing[0], 'granted': existing[1] is not None}
            pending = db.execute('''SELECT count(*) FROM notice_requests
                                    WHERE browser_hash=? AND confirmed_at IS NULL''', (browser,)).fetchone()[0]
            if pending >= _PENDING_LIMIT:
                raise AccessRequestLimitError('待确认申请已达上限，请先处理已有申请')
            now = int(time.time())
            # The cap is persisted and serialized by the same write transaction.
            # Scanning only the last 100 rowids keeps the cost bounded over time.
            oldest_of_last = db.execute('''SELECT requested_at FROM notice_requests
                                           ORDER BY rowid DESC LIMIT 1 OFFSET ?''',
                                        (_CREATION_LIMIT_PER_MINUTE - 1,)).fetchone()
            if oldest_of_last and oldest_of_last[0] > now - 60:
                raise AccessRequestLimitError('当前申请较多，请稍后再试')
            reference = 'BM-' + secrets.token_hex(16).upper()
            db.execute('INSERT INTO notice_requests VALUES (?,?,?,?,NULL)',
                       (reference, browser, key, now))
            return {'reference': reference, 'granted': False}

    def authorized(self, browser_token, key):
        browser = _browser_hash(browser_token)
        if not browser or not isinstance(key, str) or not _NOTICE_KEY.fullmatch(key):
            return False
        with self._connection() as db:
            return db.execute('''SELECT 1 FROM notice_requests
                                 WHERE browser_hash=? AND notice_id=? AND confirmed_at IS NOT NULL''',
                              (browser, key)).fetchone() is not None

    def confirmed_ids(self, browser_token):
        browser = _browser_hash(browser_token)
        if not browser:
            return frozenset()
        with self._connection() as db:
            return frozenset(row[0] for row in db.execute(
                'SELECT notice_id FROM notice_requests WHERE browser_hash=? AND confirmed_at IS NOT NULL',
                (browser,)))

    def confirm(self, reference):
        """For the local operator only. A public request or reference never grants access."""
        with self._connection() as db:
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute('''UPDATE notice_requests SET confirmed_at=coalesce(confirmed_at,?)
                                    WHERE reference=?''', (int(time.time()), reference))
            if not changed.rowcount:
                raise KeyError('未找到对应的解锁申请')
        return {'reference': reference, 'granted': True}


def main():
    parser = argparse.ArgumentParser(description='根据真实收款结果确认客户的单条公告解锁申请')
    parser.add_argument('--database', required=True, type=Path, help='当前客户预览服务使用的私有授权库')
    commands = parser.add_subparsers(dest='command', required=True)
    confirm = commands.add_parser('confirm', help='确认已核实的收款并发放对应公告的访问权限')
    confirm.add_argument('reference', help='收款时核对的完整申请号')
    confirm.add_argument('--payment-verified', action='store_true', required=True, help='确认已在收款渠道独立核实本笔支付')
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error('未找到授权库，请核对 --database 路径')
    try:
        CustomerAccess(args.database).confirm(args.reference)
    except (KeyError, ValueError, OSError, sqlite3.Error) as error:
        parser.exit(1, f'无法确认解锁申请：{error}\n')
    print('已确认该申请；原申请浏览器可查看该条公告原文。')


if __name__ == '__main__':
    main()
