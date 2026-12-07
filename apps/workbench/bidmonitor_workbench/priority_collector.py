"""Run verified high-priority notice columns alongside the continuous collector."""
import argparse
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import threading
import time
from urllib.parse import urldefrag, urlsplit

from bs4 import BeautifulSoup

from .collectors.collection import source_host
from .collectors.detail import fetch_page_response
from .collectors.feeds import collect_source, FeedUnavailable
from .collectors.listing_cache import ListingCache
from .collectors.registry import redact_url_secrets, source_identity
from .collectors.sources import catalogue
from .source_policy import excluded_aggregator_source, excluded_aggregator_url
from .storage.availability import CHINA_TIME
from .storage.notice_aliases import existing_project_id, url_keys
from .storage.taxonomy import is_result_notice
from .storage.workbench import WorkbenchStore


APP_ID = int.from_bytes(b'BMPC', 'big')
DEFAULT_CONFIG = Path(__file__).parent / 'collectors' / 'priority_channels.json'


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec='seconds')


def timestamp(value, local=False):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=CHINA_TIME if local else timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def publication_clock(html, selector, day):
    """Read the publisher's labeled clock only within verified article metadata."""
    values = set()
    for field in BeautifulSoup(html, 'lxml').select(selector):
        value = field.get_text(' ', strip=True)
        match = re.fullmatch(r'(?:发布时间|发布日期)\s*[:：]\s*'
                             r'(\d{4}-\d{2}-\d{2})\s+((?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?)', value)
        if match:
            values.add(' '.join(match.groups()))
    if len(values) == 1:
        published = values.pop()
        if published[:10] == day:
            return published
    return ''


class ExistingProjects(WorkbenchStore):
    """Use the workbench upsert, triggers and locks without running its startup migrations."""
    def __init__(self, database):
        self.db_path = Path(database).resolve(strict=True)
        with self.connection() as db:
            db.execute('SELECT id,search_visible FROM projects LIMIT 0')
            db.execute('SELECT id,stored_count FROM workbench_sources LIMIT 0')

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.db_path.as_uri() + '?mode=rw', uri=True, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.create_function('is_result_notice', 2, is_result_notice, deterministic=True)
            db.create_function('excluded_aggregator_url', 1, excluded_aggregator_url, deterministic=True)
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA synchronous=FULL')
            with db:
                yield db


def directory(store):
    sources = {s['id']: s for s in catalogue()}
    for s in store.setting('custom_sources', []):
        sources[s['id']] = sources.get(s['id'], {}) | s
    return {k: s for k, s in sources.items() if not excluded_aggregator_source(s)}


def configure_channels(config, sources):
    entries = config['channels']
    if not isinstance(entries, list) or not 1 <= len(entries) <= 20:
        raise ValueError('试点须配置 1 至 20 个已核对的栏目')
    channels, seen = [], set()
    for entry in entries:
        key, url, name = entry['source_id'], entry['url'], entry['name']
        source = sources.get(key)
        parsed = urlsplit(url)
        if (not source or source['adapter'] != 'generic' or not name.strip() or
                parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None or
                parsed.password is not None or parsed.fragment or excluded_aggregator_url(url) or
                redact_url_secrets(url) != url or ';jsessionid=' in url.lower()):
            raise ValueError(f'试点栏目或来源无效：{key}')
        if entry.get('detail_publication_clock') and not entry.get('detail_publication_selector'):
            raise ValueError(f'缺少公告发布时间的已核对元数据选择器：{key}')
        target = source | {'list_url': url}
        host = source_host(target)
        if host != source_host(source):
            raise ValueError(f'栏目与登记来源不属于同一站点：{key}')
        identity = source_identity({'url': url})
        if identity in seen:
            raise ValueError(f'栏目网址重复：{key}')
        seen.add(identity)
        channels.append((url, key, name, host))
    return channels


def open_state(path):
    path = Path(path).resolve()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            ident = db.execute('PRAGMA application_id').fetchone()[0]
            if ident == APP_ID:
                return db
            if ident or db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone():
                raise ValueError('试点状态库须独立于其他数据库')
            for statement in (
                '''CREATE TABLE channels (
                    url TEXT PRIMARY KEY, source_id TEXT NOT NULL, name TEXT NOT NULL, host TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1, due REAL NOT NULL, interval INTEGER NOT NULL DEFAULT 10,
                    quiet INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0, baseline REAL,
                    checkpoint TEXT NOT NULL DEFAULT '{}', pending TEXT, status TEXT NOT NULL DEFAULT 'pending',
                    last_check REAL, message TEXT NOT NULL DEFAULT '')''',
                'CREATE TABLE hosts (host TEXT PRIMARY KEY, until_time REAL NOT NULL)',
                'CREATE TABLE business_identity (path TEXT NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL)',
                'CREATE TABLE first_additions (project TEXT PRIMARY KEY, observed REAL NOT NULL)',
                '''CREATE TABLE checks (url TEXT NOT NULL, began REAL NOT NULL, ended REAL NOT NULL,
                   status TEXT NOT NULL, pages INTEGER NOT NULL, rows_seen INTEGER NOT NULL, db_new INTEGER NOT NULL)''',
                '''CREATE TABLE observations (url TEXT NOT NULL, project TEXT NOT NULL, observed REAL NOT NULL,
                   db_first TEXT NOT NULL, published TEXT NOT NULL, kind TEXT NOT NULL, delay REAL,
                   PRIMARY KEY(url,project))''',
                f'PRAGMA application_id={APP_ID}',
            ):
                db.execute(statement)
    except BaseException:
        db.close()
        raise
    return db


class DeferCheck(RuntimeError):
    def __init__(self, reason, seconds):
        super().__init__(reason)
        self.seconds = seconds


class PriorityCollector:
    def __init__(self, database, state, config, *, sources=None, runner=collect_source, cache=None, clock=time.time):
        self.store = ExistingProjects(database)
        state = Path(state).resolve()
        if state == self.store.db_path:
            raise ValueError('业务库与试点状态库必须分开')
        self.sources = directory(self.store) if sources is None else sources
        channels = configure_channels(config, self.sources)
        self.pagination_hints = {entry['url']: entry.get('pagination_hint') for entry in config['channels']}
        self.clock_selectors = {entry['url']:entry['detail_publication_selector'] for entry in config['channels']
                                if entry.get('detail_publication_clock') is True}
        self.siblings = defaultdict(list)
        for key, source in self.sources.items():
            self.siblings[source_host(source)].append(key)
        self.runner, self.clock = runner, clock
        self.cache = cache if cache is not None else ListingCache(state.with_name(state.name + '.pages'),
                                                                  audit_channels=config['channels'])
        self.db = open_state(state)
        with self.db:
            inode = self.store.db_path.stat()
            identity = (str(self.store.db_path), inode.st_dev, inode.st_ino)
            previous = self.db.execute('SELECT * FROM business_identity LIMIT 1').fetchone()
            if previous is None:
                self.db.execute('INSERT INTO business_identity VALUES(?,?,?)', identity)
            elif tuple(previous) != identity:
                raise ValueError('试点状态与业务库身份不符，请核对业务库并使用匹配的试点状态')
            self.db.execute('UPDATE channels SET active=0')
            for i, (url, key, name, host) in enumerate(channels):
                old = self.db.execute('SELECT source_id FROM channels WHERE url=?', (url,)).fetchone()
                if old and old[0] != key:
                    raise ValueError(f'已有栏目变更归属，须先核对：{url}')
                self.db.execute('''INSERT INTO channels(url,source_id,name,host,due) VALUES(?,?,?,?,?)
                    ON CONFLICT(url) DO UPDATE SET active=1,name=excluded.name''',
                    (url, key, name, host, self.clock() + i*3))

    def _permit(self, channel):
        """The older main scheduler cannot take our lock; check its in-flight work before each page."""
        now = self.clock()
        with self.store.connection() as db:
            schedule = self.store.setting('collection_schedule', {}, db=db)
            if not schedule.get('enabled') or not schedule.get('continuous'):
                raise DeferCheck('持续采集已暂停', 30)
            if shutil.disk_usage(self.store.db_path.parent).free < 1024**3:
                raise DeferCheck('业务库磁盘空间不足', 300)
            blocks = self.store.setting('source_host_blocks', {}, db=db)
            host = channel['host']
            if len(blocks.get(host, [])) >= 3:
                raise DeferCheck('主采集器已限制此站', 900)
            health = db.execute('SELECT enabled,status,retry_at FROM workbench_sources WHERE id=?',
                                (channel['source_id'],)).fetchone()
            if not health or not health['enabled'] or health['status'] in ('blocked','needs_adapter'):
                raise DeferCheck('来源已停用、受限或待适配', 900)
            retry = timestamp(health['retry_at'])
            if retry and retry > now:
                raise DeferCheck('主采集器来源冷却中', max(15, retry-now))
            siblings = self.siblings[host]
            for start in range(0, len(siblings), 400):
                keys = siblings[start:start+400]
                placeholders = ','.join('?' for _ in keys)
                for status, attempt, retry, error in db.execute(f'''SELECT status,last_attempt,retry_at,last_error
                        FROM workbench_sources WHERE id IN ({placeholders})''', keys):
                    if status == 'running' or (timestamp(attempt) or 0) > now-60:
                        raise DeferCheck('避让主采集器的同站访问', 60)
                    until = timestamp(retry) or 0
                    if until > now and ('429' in error or '限流' in error):
                        raise DeferCheck('同站来源限流冷却中', until-now)

    def _host_wait(self, host):
        row = self.db.execute('SELECT until_time FROM hosts WHERE host=?', (host,)).fetchone()
        return max(0, row[0] - self.clock()) if row else 0

    def _cool(self, host, until):
        self.db.execute('''INSERT INTO hosts VALUES(?,?) ON CONFLICT(host) DO UPDATE
            SET until_time=max(until_time,excluded.until_time)''', (host, until))

    def _detail_candidate(self, channel, rows, first_page, seen, project_ids):
        if not channel['baseline'] or channel['url'] not in self.clock_selectors:
            return None
        today = datetime.fromtimestamp(seen, CHINA_TIME).date().isoformat()
        allowed = urlsplit(channel['url'])
        for row in rows:
            url = row['url']
            if row.get('published_at') != today or url not in first_page:
                continue
            target = urlsplit(url)
            if (target.scheme, target.netloc.lower()) != (allowed.scheme, allowed.netloc.lower()):
                continue
            if not self.db.execute('SELECT 1 FROM observations WHERE url=? AND project=?',
                                   (channel['url'], project_ids[url])).fetchone():
                return row
        return None

    def _sample_clock(self, channel, row, batch, stop):
        if stop.is_set():
            return
        try:
            self._permit(channel)
        except DeferCheck:
            return
        url = row['url']
        batch['pages'] += 1
        try:
            html, _, _ = fetch_page_response(url, reject_redirect=True)
            stamp = publication_clock(html, self.clock_selectors[channel['url']], row['published_at'])
            if stamp:
                batch['detail_times'] = {url:stamp}
        except (ValueError, OSError) as error:
            batch['warnings'] = [*batch['warnings'], f'详情发布时间核对跳过：{error}']
            if isinstance(error, FeedUnavailable) and (error.status == 'blocked' or error.retry_after):
                batch['detail_cooldown'] = max(3600, error.retry_after)
        with self.db:
            if batch.get('detail_cooldown'):
                self._cool(channel['host'], self.clock() + batch['detail_cooldown'])
            self.db.execute('UPDATE channels SET pending=? WHERE url=?',(json.dumps(batch), channel['url']))

    def step(self, stop):
        channel = self.db.execute('SELECT * FROM channels WHERE active=1 AND due<=? ORDER BY due,url LIMIT 1',
                                  (self.clock(),)).fetchone()
        if channel is None or stop.is_set():
            return False
        start = self.clock()
        pages = 0
        url, host = channel['url'], channel['host']
        def fetch(address):
            nonlocal pages
            self._permit(channel)
            if stop.is_set():
                raise DeferCheck('试点暂停', 0)
            if source_host({'adapter':'generic', 'url':address}) != host:
                raise ValueError('待采分页不属于试点站点')
            pages += 1
            return fetch_listing(address)
        try:
            self._permit(channel)
            if channel['pending']:
                self._commit(channel, json.loads(channel['pending']))
                return True
            wait = self._host_wait(host)
            if wait:
                raise DeferCheck('同站访问间隔或冷却', max(1, wait))
            fetch_listing = self.cache.for_listing(url)
            source = self.sources[channel['source_id']] | dict(url=url,list_url=url,adapter='generic',
                incremental_listing=True, pagination_hint=self.pagination_hints[url],
                checkpoint=json.loads(channel['checkpoint']))
            with self.db:
                self._cool(host, start + 60)
            result = self.runner(source, stop, 3, html_fetch=fetch)
            if stop.is_set():
                raise DeferCheck('试点暂停', 0)
            rows = [row for row in result['rows'] if not excluded_aggregator_url(row['url'])
                    and not is_result_notice(row['title'], row.get('notice_type', ''))]
            if not rows and not result.get('empty_ok') and not result.get('warnings'):
                raise FeedUnavailable('未匹配到公开公告，需复核适配', 'needs_adapter')
            project_ids, existing = {}, set()
            with self.store.connection() as db:
                for row in rows:
                    notice_url = row['url']
                    original = notice_url if urlsplit(notice_url).fragment.startswith(('/', '!/')) else urldefrag(notice_url)[0]
                    raw, stable = url_keys(original)
                    previous = existing_project_id(db, raw, stable)
                    project_ids[notice_url] = previous or raw
                    if previous:
                        existing.add(previous)
            status = 'blocked' if result.get('blocked') else 'partial' if result.get('warnings') else 'success'
            payload = dict(rows=rows, existing=list(existing), head=result.get('head_urls', []), status=status,
                           cursor=result.get('checkpoint'), warnings=result.get('warnings', []),
                           began=start, seen=self.clock(), pages=pages, retry_after=result.get('retry_after', 0))
            # This durable outbox precedes every business write. Replaying uses the same keys,
            # original observation time and pre-write membership even if the process died mid-batch.
            with self.db:
                self.db.execute('UPDATE channels SET pending=? WHERE url=?',(json.dumps(payload), url))
            if status == 'success':
                candidate = self._detail_candidate(channel, rows, set(result.get('first_page_urls', [])), payload['seen'], project_ids)
                if candidate:
                    self._sample_clock(channel, candidate, payload, stop)
            self._permit(channel)
            self._commit(channel, payload)
        except DeferCheck as e:
            with self.db:
                self.db.execute('UPDATE channels SET due=?,status=?,message=? WHERE url=?',
                                (self.clock()+e.seconds, 'deferred', str(e), url))
        except (ValueError, TypeError, KeyError, sqlite3.Error) as e:
            pending = self.db.execute('SELECT pending IS NOT NULL FROM channels WHERE url=?', (url,)).fetchone()[0]
            if pending or isinstance(e, sqlite3.Error):
                # Preserve the durable batch and allow unrelated channels to keep progressing.
                # A state DB failure that also prevents this update propagates to the supervisor.
                failures = channel['failures'] + 1
                with self.db:
                    self.db.execute("""UPDATE channels SET due=?,failures=?,status='write_retry',
                                    message=? WHERE url=?""",
                                    (self.clock()+min(900,15*2**min(6,failures-1)), failures,
                                     f'待重新提交或核对存储：{type(e).__name__}', url))
            else:
                status = getattr(e, 'status', 'error')
                self._complete(channel, status, start, pages, 0, 0, False, None, str(e), getattr(e,'retry_after',0))
        return True

    def _commit(self, channel, batch):
        heads, existing = set(batch['head']), set(batch['existing'])
        observed = []
        for row in batch['rows']:
            project, _ = self.store.upsert_project(row, preserve_source=True, source_id=channel['source_id'])
            observed.append((project, row))
        added, changed = set(), False
        with self.store.connection() as business, self.db:
            for project, row in observed:
                record = business.execute('SELECT created_at,search_visible FROM projects WHERE id=?', (project,)).fetchone()
                if not record['search_visible']:
                    continue
                if project not in existing:
                    added.add(project)
                    self.db.execute('INSERT OR IGNORE INTO first_additions VALUES(?,?)', (project, batch['seen']))
                published = batch.get('detail_times', {}).get(row['url']) or row.get('published_at', '')
                epoch = timestamp(published, local=True)
                first = timestamp(record['created_at'])
                delay = None
                if not channel['baseline']:
                    kind = 'baseline'
                elif row['url'] not in heads:
                    kind = 'backfill'
                elif len(published) <= 10:
                    kind = 'date_only'
                elif epoch is None or first is None or first < epoch:
                    kind = 'unknown_time'
                elif epoch < channel['baseline']:
                    kind = 'backfill'
                else:
                    kind, delay = 'live', first-epoch
                cur = self.db.execute('''INSERT OR IGNORE INTO observations
                    (url,project,observed,db_first,published,kind,delay) VALUES(?,?,?,?,?,?,?)''',
                    (channel['url'],project,batch['seen'],record['created_at'],published,kind,delay))
                if cur.rowcount and row['url'] in heads and kind in ('live','date_only','unknown_time'):
                    if epoch is not None and epoch >= batch['seen']-2*86400:
                        changed = True
            self._complete(channel, batch['status'], batch['began'], batch['pages'],len(observed),len(added),
                           changed, batch['cursor'], '；'.join(batch['warnings'])[:500], batch['retry_after'],
                           batch.get('detail_cooldown', 0))

    def _complete(self, c, status, start, pages, count, added, changed, cursor, message, retry_after,
                  detail_cooldown=0):
        end = self.clock()
        ok = status == 'success'
        failures = 0 if ok else c['failures'] + 1
        quiet = 0 if changed else c['quiet'] + int(ok and c['baseline'] is not None)
        interval = 5 if changed else min(15, max(c['interval'], 5 + 5*(quiet//2)))
        wait = interval*60 if ok else max(15*60 * 2**min(failures-1,6), retry_after or 0)
        if status == 'blocked':
            wait = max(3600, wait)
        if status == 'needs_adapter':
            wait = max(86400, wait)
        wait = max(wait, detail_cooldown)
        with self.db:
            self._cool(c['host'], end + (wait if status == 'blocked' or retry_after or detail_cooldown else 60))
            self.db.execute('INSERT INTO checks VALUES(?,?,?,?,?,?,?)',
                            (c['url'],start,end,status,pages,count,added))
            self.db.execute('''UPDATE channels SET last_check=?,interval=?,due=?,quiet=?,failures=?,
                status=?,message=?,checkpoint=coalesce(?,checkpoint),baseline=coalesce(baseline,?),pending=NULL WHERE url=?''',
                (end,interval,end+wait,quiet,failures,status,message,
                 json.dumps(cursor) if ok and cursor is not None else None, start if ok else None, c['url']))


def report(state):
    with closing(sqlite3.connect(Path(state).resolve().as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        def observed_metrics(where, values):
            delays = [row[0]/60 for row in db.execute(f'''SELECT MIN(delay) AS d FROM observations
                         WHERE delay IS NOT NULL AND {where} GROUP BY project ORDER BY d''',values)]
            kinds = dict(db.execute(f'SELECT kind,count(*) FROM observations WHERE {where} GROUP BY kind',values))
            def percentile(fraction):
                return round(delays[math.ceil(len(delays)*fraction)-1], 1) if delays else None
            return dict(delay_samples=len(delays), p50_delay_minutes=percentile(.5), p90_delay_minutes=percentile(.9),
                        observation_kinds=kinds, observed_channel_projects=sum(kinds.values()))
        items = [dict(row) for row in db.execute('''SELECT c.name,c.url,c.source_id,c.interval AS interval_minutes,
           c.status,c.message,c.last_check,c.due,c.checkpoint,COUNT(s.url) AS checks,COALESCE(SUM(s.db_new),0) AS new_announcements
           FROM channels c LEFT JOIN checks s ON s.url=c.url WHERE c.active GROUP BY c.url ORDER BY c.name,c.url''')]
        for item in items:
            last = item.pop('last_check')
            listing = json.loads(item.pop('checkpoint')).get('listing_v1', {})
            item['pagination_scope'] = listing.get('pagination_scope', 'unknown')
            item.update(last_checked=iso(last) if last else None, next_due=iso(item.pop('due')))
            check = db.execute('''SELECT began,ended,status,pages,rows_seen,db_new FROM checks
                                  WHERE url=? ORDER BY ended DESC,rowid DESC LIMIT 1''',(item['url'],)).fetchone()
            item['last_check_metrics'] = None
            if check:
                summary = observed_metrics('url=? AND observed BETWEEN ? AND ?',
                                           (item['url'],check['began'],check['ended']))
                item['last_check_metrics'] = dict(summary, status=check['status'], pages=check['pages'],
                                                  rows_seen=check['rows_seen'], new_announcements=check['db_new'])
        as_of = time.time()
        def metrics(since):
            checks, good, partial = db.execute('''SELECT COUNT(*),COUNT(CASE WHEN status='success' THEN 1 END),
                COUNT(CASE WHEN status='partial' THEN 1 END) FROM checks WHERE ended>=?''',(since,)).fetchone()
            new = db.execute('SELECT count(*) FROM first_additions WHERE observed>=?',(since,)).fetchone()[0]
            return dict(checks=checks, successful_checks=good, partial=partial, new_announcements=new,
                        **observed_metrics('observed>=?',(since,)))
        return dict(as_of=iso(as_of), channels=len(items), items=items,
                    last_24h=metrics(as_of-86400), **metrics(0))


def main():
    parser = argparse.ArgumentParser(description='重点栏目复查')
    parser.add_argument('--state', required=True, type=Path)
    parser.add_argument('--database', type=Path)
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--once', action='store_true')
    mode.add_argument('--report', action='store_true')
    args = parser.parse_args()
    if args.report:
        print(json.dumps(report(args.state),ensure_ascii=False,indent=2))
        return
    if not args.database:
        parser.error('须指定现有业务库 --database')
    import fcntl
    os.umask(0o077)
    args.state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = args.state.with_name(args.state.name + '.lock')
    with lock_path.open('a') as lock, args.database.open('rb') as business_lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            # On Linux flock is independent of the SQLite POSIX byte-range locks.
            # This prevents a second pilot pointed at the same business DB with another state path.
            fcntl.flock(business_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1,'已有试点进程使用此业务库或状态库\n')
        worker = PriorityCollector(args.database,args.state,json.loads(args.config.read_text(encoding='utf-8')))
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig,lambda *_:stop.set())
        try:
            while not stop.is_set():
                if not worker.step(stop):
                    if args.once:
                        break
                    stop.wait(2)
        finally:
            worker.db.close()


if __name__ == '__main__':
    main()
