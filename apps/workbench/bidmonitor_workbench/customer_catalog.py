"""Read-only notice previews for people outside the collection workbench."""
import json
import re
import sqlite3
import threading
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from .collectors.sources import catalogue
from .original_url import public_original_host
from .source_policy import excluded_aggregator_source
from .storage.source_visibility import public_text
from .storage.public_region import common_platform_location, source_platform_location


# The source association is also required on detail and original-link reads.
_PUBLISHED = """p.search_visible=1 AND valid_original(p.url)
    AND EXISTS (SELECT 1 FROM project_sources ps
                WHERE ps.project_id=p.id AND known_source(ps.source_id))"""
_PLATFORM_NAME = re.compile(r'(?:采购网|交易网|招标网|交易平台|采购平台|交易中心|采购中心|有限公司|交易系统)$')


class CustomerCatalog:
    def __init__(self, path):
        self._uri = Path(path).resolve().as_uri() + '?mode=ro'
        self._lock = threading.Lock()
        self._registry = None
        self._refresh_at = 0

    def _connect(self):
        db = sqlite3.connect(self._uri, uri=True, timeout=4)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        return db

    def _sources(self, db):
        # Collection stores discovered source definitions as a single JSON value.
        # Refresh occasionally, keeping an immutable directory for each request.
        with self._lock:
            if self._registry is None or time.monotonic() >= self._refresh_at:
                fixed = {s['id']: s for s in catalogue()}
                merged = dict(fixed)
                stored = db.execute("SELECT value FROM workbench_settings WHERE key='custom_sources'").fetchone()
                for source in json.loads(stored[0]) if stored else ():
                    if not excluded_aggregator_source(source):
                        key = source['id']
                        merged[key] = merged.get(key, {}) | source
                directory = {}
                for key, source in merged.items():
                    if excluded_aggregator_source(source):
                        continue
                    candidates = (source.get('url'), source.get('list_url'))
                    hosts = frozenset(filter(None, map(public_original_host, candidates))) if source.get('adapter') != 'national' else frozenset()
                    location = source_platform_location(source, fixed.get(key)) if hosts else ''
                    directory[key] = (source['name'], location, hosts)
                self._registry = directory
                self._refresh_at = time.monotonic() + 300
            return self._registry

    def _prepare(self, db):
        registry = self._sources(db)
        db.create_function('known_source', 1, registry.__contains__, deterministic=True)
        db.create_function('valid_original', 1, lambda url: bool(public_original_host(url)), deterministic=True)
        return registry

    def _previews(self, db, rows, registry):
        if not rows:
            return []
        ids = [row['id'] for row in rows]
        placeholders = ','.join('?' for _ in ids)
        matches = defaultdict(list)
        for row in db.execute(f'SELECT project_id,source_id FROM project_sources WHERE project_id IN ({placeholders})', ids):
            source = registry.get(row['source_id'])
            if source:
                matches[row['project_id']].append(source)
        previews = []
        for row in rows:
            origin = public_original_host(row['url'])
            sources = matches[row['id']]
            locations = [location for _, location, hosts in sources if origin in hosts]
            names = {name for name, _, _ in sources if len(name) >= 6 and _PLATFORM_NAME.search(name)}
            names.add(origin)
            title = public_text(row['title'], sorted(names, key=len, reverse=True))
            previews.append({'id': row['id'], 'title': title, 'platform_location': common_platform_location(locations)})
        return previews

    def list_notices(self, q='', offset=0, limit=20):
        if not isinstance(q, str) or len(q) > 300 or not 0 <= offset or not 1 <= limit <= 100:
            raise ValueError('查询参数无效')
        words = q.split()
        if len(words) > 12:
            raise ValueError('关键词最多 12 个')
        clauses = [_PUBLISHED]
        args = []
        for word in words:
            if len(word) >= 3:
                clauses.append('p.rowid IN (SELECT rowid FROM projects_fts WHERE projects_fts MATCH ?)')
                args.append('"' + word.replace('"', '""') + '"')
            else:
                clauses.append("p.title LIKE ? ESCAPE '\\'")
                escaped = word.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                args.append('%' + escaped + '%')
        sql = ('SELECT p.id,p.title,p.url FROM projects p WHERE ' + ' AND '.join(clauses)
               + ' ORDER BY p.published_at DESC,p.created_at DESC,p.id')
        with closing(self._connect()) as db:
            registry = self._prepare(db)
            if not words:
                rows = db.execute(sql + ' LIMIT ? OFFSET ?', (*args, limit + 1, offset)).fetchall()
                return {'items': self._previews(db, rows[:limit], registry), 'has_more': len(rows) > limit}
            # The title index narrows the candidates. Count/paginate only matches in
            # the public title so masked URLs and platform labels cannot be queried.
            items = []
            remaining = offset
            lowered = [word.casefold() for word in words]
            cursor = db.execute(sql, args)
            while batch := cursor.fetchmany(64):
                for item in self._previews(db, batch, registry):
                    title = item['title'].casefold()
                    if not all(word in title for word in lowered):
                        continue
                    if remaining:
                        remaining -= 1
                    elif len(items) == limit:
                        return {'items': items, 'has_more': True}
                    else:
                        items.append(item)
            return {'items': items, 'has_more': False}

    def get_notice(self, key):
        with closing(self._connect()) as db:
            registry = self._prepare(db)
            rows = db.execute('SELECT p.id,p.title,p.url FROM projects p WHERE p.id=? AND ' + _PUBLISHED, (key,)).fetchall()
            return self._previews(db, rows, registry)[0] if rows else None

    def original(self, key):
        """Called only after the customer's entitlement is verified by the server."""
        with closing(self._connect()) as db:
            self._prepare(db)
            row = db.execute('SELECT p.url FROM projects p WHERE p.id=? AND ' + _PUBLISHED, (key,)).fetchone()
            return row['url'] if row else None
