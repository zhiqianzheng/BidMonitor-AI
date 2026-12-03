"""Conditional GETs and private first-page snapshots for configured pilot columns."""
import json
import os
import sqlite3
import time
import zlib
from contextlib import closing
from pathlib import Path

from .detail import fetch_page, fetch_page_response


class ListingCache:
    def __init__(self, path, *, audit_channels=()):
        self.path = Path(path)
        self.channels = {c['url']: c for c in audit_channels if c.get('audit')}
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS listing_pages(
                url TEXT PRIMARY KEY, final_url TEXT NOT NULL, body BLOB NOT NULL,
                etag TEXT NOT NULL, modified TEXT NOT NULL, checked INTEGER NOT NULL,
                downloaded INTEGER NOT NULL, hits INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS official_samples(
                url TEXT PRIMARY KEY, checked INTEGER NOT NULL, entries TEXT NOT NULL)""")

    def for_listing(self, listing_url):
        def fetch(url):
            if url != listing_url:
                return fetch_page(url)
            with closing(sqlite3.connect(self.path, timeout=10)) as db:
                cached = db.execute('SELECT final_url,body,etag,modified,downloaded FROM listing_pages WHERE url=?',
                                    (url,)).fetchone()
            now = int(time.time())
            conditions = {}
            if cached and 0 <= now - cached[4] < 86400:
                conditions = dict(validator_url=cached[0], etag=cached[2], modified=cached[3])
            html, final, meta = fetch_page_response(url, **conditions)
            reused = html is None
            if reused:
                if not cached or final != cached[0]:
                    raise ValueError('原站未提供与缓存对应的列表')
                html = zlib.decompress(cached[1]).decode('utf-8')

            def validator(key, previous):
                value = meta.get(key) or (previous if reused else '')
                return value if len(value) <= 1024 and value.isascii() and value.isprintable() else ''

            etag = validator('ETag', cached[2] if cached else '')
            modified = validator('Last-Modified', cached[3] if cached else '')
            control = {part.strip().lower() for part in meta.get('Cache-Control', '').split(',')}
            vary = {part.strip().lower() for part in meta.get('Vary', '').split(',') if part.strip()}
            channel = self.channels.get(url)
            if channel:
                from ..priority_audit import list_entries
                # The audit stores only public notice metadata, independently of HTTP caching.
                entries = list(list_entries(html, final, channel))
            with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
                if channel:
                    db.execute("""INSERT INTO official_samples VALUES(?,?,?) ON CONFLICT(url)
                                  DO UPDATE SET checked=excluded.checked,entries=excluded.entries""",
                               (url, now, json.dumps(entries, ensure_ascii=False)))
                if 'no-store' in control or vary - {'accept-encoding', 'user-agent', 'accept'}:
                    db.execute('DELETE FROM listing_pages WHERE url=?', (url,))
                elif reused:
                    db.execute('UPDATE listing_pages SET etag=?,modified=?,checked=?,hits=hits+1 WHERE url=?',
                               (etag, modified, now, url))
                else:
                    db.execute("""INSERT INTO listing_pages(url,final_url,body,etag,modified,checked,downloaded)
                                  VALUES(?,?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET final_url=excluded.final_url,
                                  body=excluded.body,etag=excluded.etag,modified=excluded.modified,
                                  checked=excluded.checked,downloaded=excluded.downloaded""",
                               (url, final, zlib.compress(html.encode('utf-8'), 3), etag, modified, now, now))
            return html, final
        return fetch


def read_snapshot(path, url):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        row = db.execute('SELECT final_url,body,checked FROM listing_pages WHERE url=?', (url,)).fetchone()
    return (row[0], zlib.decompress(row[1]).decode('utf-8'), row[2]) if row else None


def read_official_sample(path, url):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        row = db.execute('SELECT checked,entries FROM official_samples WHERE url=?', (url,)).fetchone()
    return (row[0], json.loads(row[1])) if row else None
