"""Read-only notice previews for people outside the collection workbench."""
import json
import sqlite3
import threading
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from .collectors.sources import catalogue
from .original_url import public_original_host
from .source_policy import excluded_aggregator_source
from .storage.notice_title import locked_search_anchor, summarize_locked_title
from .storage.public_region import common_platform_location, source_platform_location


# The source association is also required on detail and original-link reads.
_PUBLISHED = """p.search_visible=1 AND valid_original(p.url)
    AND EXISTS (SELECT 1 FROM project_sources ps
                WHERE ps.project_id=p.id AND known_source(ps.source_id))"""
_NOTICE_FIELDS = 'p.id,p.title,p.url,p.source,p.purchaser,p.agency,p.project_no,p.category,p.notice_type'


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

    def _previews(self, db, rows, registry, authorized_ids):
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
            title = row['title']
            if row['id'] not in authorized_ids:
                names = {name for name, _, _ in sources}
                names.update((row['source'], row['project_no'], origin))
                title = summarize_locked_title(title, purchaser=row['purchaser'], agency=row['agency'],
                                               category=row['category'], notice_type=row['notice_type'], names=names)
            previews.append({'id': row['id'], 'title': title, 'platform_location': common_platform_location(locations)})
        return previews

    def list_notices(self, q='', offset=0, limit=20, *, authorized_ids=frozenset()):
        if not isinstance(q, str) or len(q) > 300 or not 0 <= offset or not 1 <= limit <= 100:
            raise ValueError('查询参数无效')
        words = q.split()
        if len(words) > 12:
            raise ValueError('关键词最多 12 个')
        clauses = [_PUBLISHED]
        args = []
        tables = 'projects p'
        candidates = [locked_search_anchor(word) for word in words]
        if None in candidates:
            # A private-only word can match only titles this browser has unlocked.
            if not authorized_ids:
                return {'items': [], 'has_more': False}
            tables = 'json_each(?) grants CROSS JOIN projects p ON p.id=grants.value'
            args.append(json.dumps(tuple(authorized_ids)))
            candidates = ()
        for word in dict.fromkeys(filter(None, candidates)):
            if len(word) >= 3:
                clauses.append('p.rowid IN (SELECT rowid FROM projects_fts WHERE projects_fts MATCH ?)')
                args.append('"' + word.replace('"', '""') + '"')
            else:
                clauses.append("p.title LIKE ? ESCAPE '\\'")
                escaped = word.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                args.append('%' + escaped + '%')
        sql = (f'SELECT {_NOTICE_FIELDS} FROM {tables} WHERE ' + ' AND '.join(clauses)
               + ' ORDER BY p.published_at DESC,p.created_at DESC,p.id')
        with closing(self._connect()) as db:
            registry = self._prepare(db)
            if not words:
                rows = db.execute(sql + ' LIMIT ? OFFSET ?', (*args, limit + 1, offset)).fetchall()
                return {'items': self._previews(db, rows[:limit], registry, authorized_ids), 'has_more': len(rows) > limit}
            # Count and paginate only matches in the title shown to this browser.
            items = []
            remaining = offset
            lowered = [word.casefold() for word in words]
            cursor = db.execute(sql, args)
            while batch := cursor.fetchmany(64):
                for item in self._previews(db, batch, registry, authorized_ids):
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

    def get_notice(self, key, *, authorized=False):
        with closing(self._connect()) as db:
            registry = self._prepare(db)
            rows = db.execute(f'SELECT {_NOTICE_FIELDS} FROM projects p WHERE p.id=? AND ' + _PUBLISHED, (key,)).fetchall()
            return self._previews(db, rows, registry, (key,) if authorized else ())[0] if rows else None

    def original(self, key):
        """Called only after the customer's entitlement is verified by the server."""
        with closing(self._connect()) as db:
            self._prepare(db)
            row = db.execute('SELECT p.url FROM projects p WHERE p.id=? AND ' + _PUBLISHED, (key,)).fetchone()
            return row['url'] if row else None
