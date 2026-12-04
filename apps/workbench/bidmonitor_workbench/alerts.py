"""Incremental, contact-specific alert rules and a durable per-channel outbox."""
import json
import logging
import os
import sqlite3
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from uuid import UUID

from .alerts_providers import AlertDeliveryUncertain, AlertProviderError, validate_target
from .storage.source_visibility import SourceAccess, alert_evidence_record, public_text, source_labels, visible_record
from .storage.workbench import ConflictError, _SOURCE_LABELS

_CHANNELS = ('email', 'wechat', 'sms', 'voice')
_LOCKED = SourceAccess()
_NOTICE_SQL = f"""SELECT p.rowid AS sequence, p.id, p.title, p.content, p.source, p.url,
    p.purchaser, p.agency, p.project_no, p.category, p.notice_type,
    p.published_at, {_SOURCE_LABELS} AS _source_labels FROM projects p"""
_BATCH = 100
_MAX_ATTEMPTS = 4
_LOG = logging.getLogger(__name__)


def _stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _normalize(text):
    return unicodedata.normalize('NFKC', text).casefold()


def _words(values):
    if not isinstance(values, list) or len(values) > 40:
        raise ValueError('每组最多可填写 40 个词')
    unique = {}
    for word in values:
        if not isinstance(word, str) or len(word.strip()) > 80:
            raise ValueError('每个词最多 80 个字')
        if word.strip():
            unique.setdefault(_normalize(word.strip()), word.strip())
    return list(unique.values())


def _keyword_match(text, include_words, exclude_words):
    if any(_normalize(word) in text for word in exclude_words):
        return [], '命中排除词'
    hits = [word for word in include_words if _normalize(word) in text]
    return hits, '已命中关注词' if hits else '未命中关注词'


def _match_text(title, content):
    # Preserve word boundaries on both sides of a redacted link or source.
    text = (title + '\n' + content).replace('〔来源已隐藏〕', '\n').replace('〔链接已隐藏〕', '\n')
    return _normalize(text)


def _config(row):
    return dict(id=row['id'], revision=row['revision'], **json.loads(row['config']), enabled=bool(row['enabled']))


def _cancel_pending(db, where='', args=()):
    db.execute("""UPDATE alert_events SET status='cancelled', reason='规则已更改或停用', updated_at=?
                  WHERE status IN ('pending','retrying')""" + where, (_stamp(), *args))


def pause_restored_alerts(db):
    """A restored point-in-time snapshot cannot know what was sent after it."""
    db.execute('UPDATE alert_contacts SET enabled=0, revision=revision+1')
    _cancel_pending(db)
    db.execute("""UPDATE alert_events SET status=CASE channel WHEN 'ai' THEN 'cancelled' ELSE 'uncertain' END,
                  reason='快照恢复，先前处理结果待核实', updated_at=? WHERE status='processing'""", (_stamp(),))


class AlertService:
    def __init__(self, library_store, state_path, provider):
        self.library = library_store
        self.path = Path(state_path)
        self.provider = provider
        self._stopping = threading.Event()
        self._wake = threading.Event()
        self._lifecycle = threading.Lock()
        self._thread = None
        if self.path.exists() and self.path.samefile(self.library.db_path):
            raise ValueError('预警库与业务库必须是不同文件')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        with self._state() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS alert_contacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, config TEXT NOT NULL, enabled INTEGER NOT NULL,
                    revision INTEGER NOT NULL, cursor INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS alert_creations (
                    request_key TEXT PRIMARY KEY, contact_id INTEGER NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS alert_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, contact_id INTEGER NOT NULL REFERENCES alert_contacts(id),
                    revision INTEGER NOT NULL, project_id TEXT NOT NULL, title TEXT NOT NULL,
                    channel TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE(contact_id,project_id,channel)
                );
                CREATE INDEX IF NOT EXISTS alert_due ON alert_events(status,next_at,id);
                CREATE INDEX IF NOT EXISTS alert_active ON alert_events(contact_id,channel) WHERE status='processing';
                CREATE INDEX IF NOT EXISTS alert_recent ON alert_events(updated_at DESC,id DESC);
            """)

    @contextmanager
    def _state(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            with db:
                yield db

    def list_contacts(self):
        with self._state() as db:
            return [_config(r) for r in db.execute('SELECT * FROM alert_contacts ORDER BY id')]

    def _tail(self):
        with self.library.connection() as db:
            return db.execute('SELECT COALESCE(MAX(rowid),0) FROM projects').fetchone()[0]

    def save_contact(self, contact_id, values):
        name = values.get('name', '').strip()
        if not name or len(name) > 80:
            raise ValueError('联系人名称应为 1 至 80 个字')
        words = _words(values.get('include_words', []))
        exclude = _words(values.get('exclude_words', []))
        prompt = values.get('ai_prompt', '').strip()
        if len(prompt) > 1000:
            raise ValueError('AI 筛选标准最多 1000 个字')
        targets = values.get('channels', {})
        if not isinstance(targets, dict) or set(targets).difference(_CHANNELS):
            raise ValueError('请选择支持的预警渠道')
        channels = {k: validate_target(k, v) for k, v in targets.items() if v}
        enabled = values.get('enabled', False)
        if enabled and not (words and channels):
            raise ValueError('启用预警需要关注词和接收渠道')
        create_key = values.get('create_key')
        if create_key is not None:
            try:
                request_id = UUID(str(create_key))
            except ValueError:
                raise ValueError('创建请求编号格式错误') from None
            if contact_id is not None or request_id.version != 4:
                raise ValueError('创建请求编号格式错误')
            create_key = str(request_id)
        config = json.dumps(dict(name=name, include_words=words, exclude_words=exclude,
                                 ai_prompt=prompt, channels=channels), sort_keys=True, ensure_ascii=False)
        with self._state() as db:
            db.execute('BEGIN IMMEDIATE')
            if create_key:
                # Keep the key after deletion. A lost HTTP receipt must never recreate a subscription.
                prior = db.execute("""SELECT c.* FROM alert_creations k LEFT JOIN alert_contacts c ON c.id=k.contact_id
                                      WHERE k.request_key=?""", (create_key,)).fetchone()
                if prior is not None:
                    if prior['revision'] == 1 and prior['config'] == config and bool(prior['enabled']) == enabled:
                        return _config(prior)
                    raise ConflictError('这次创建请求已处理，请返回联系人列表核对')
            if contact_id is not None:
                row = db.execute('SELECT * FROM alert_contacts WHERE id=?', (contact_id,)).fetchone()
                if row is None:
                    raise KeyError(contact_id)
                if row['revision'] != values.get('revision'):
                    raise ConflictError('此联系人配置已更新，请刷新后重新操作')
                if row['config'] == config and bool(row['enabled']) == enabled:
                    return _config(row)
            if enabled and (any(not self.provider.ready(k) for k in channels) or (prompt and not self.provider.ready('ai'))):
                raise ValueError('请先在服务器配置并启用所选渠道和 AI 服务')
            if contact_id is None:
                contact_id = db.execute('INSERT INTO alert_contacts(config,enabled,revision,cursor) VALUES(?,?,1,?)',
                                        (config, int(enabled), self._tail())).lastrowid
                if create_key:
                    db.execute('INSERT INTO alert_creations VALUES(?,?)', (create_key, contact_id))
            else:
                db.execute('UPDATE alert_contacts SET config=?, enabled=?, cursor=?, revision=revision+1 WHERE id=?',
                           (config, int(enabled), self._tail(), contact_id))
                _cancel_pending(db, ' AND contact_id=?', (contact_id,))
            saved = _config(db.execute('SELECT * FROM alert_contacts WHERE id=?', (contact_id,)).fetchone())
        self._wake.set()
        return saved

    def events(self, limit=50):
        with self._state() as db:
            query = """SELECT e.id,e.contact_id,c.config,e.project_id,e.title,e.channel,e.status,e.reason,
                       e.attempts,e.updated_at FROM alert_events e JOIN alert_contacts c ON c.id=e.contact_id
                       ORDER BY e.updated_at DESC,e.id DESC LIMIT ?"""
            result = []
            for row in db.execute(query, (max(1, min(limit, 250)),)):
                item = dict(row)
                item['contact_name'] = json.loads(item.pop('config'))['name']
                result.append(item)
            return result

    def delete_contact(self, contact_id, expected_revision):
        with self._state() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT revision FROM alert_contacts WHERE id=?', (contact_id,)).fetchone()
            if not row:
                raise KeyError(contact_id)
            if row['revision'] != expected_revision:
                raise ConflictError('此联系人配置已更新，请刷新后重新操作')
            db.execute('DELETE FROM alert_events WHERE contact_id=?', (contact_id,))
            db.execute('DELETE FROM alert_contacts WHERE id=?', (contact_id,))
        self._wake.set()

    def preview(self, values, limit=10):
        include = _words(values.get('include_words', []))
        exclude = _words(values.get('exclude_words', []))
        if not include:
            raise ValueError('请先填写至少一个关注词')
        scanned = matched = 0
        items = []
        with self.library.connection() as db:
            for row in db.execute(_NOTICE_SQL + ' NOT INDEXED WHERE p.search_visible=1 ORDER BY p.rowid DESC LIMIT 200'):
                scanned += 1
                notice = alert_evidence_record(dict(row))
                hits, _ = _keyword_match(_match_text(notice['title'], notice['content']), include, exclude)
                if hits:
                    matched += 1
                    if len(items) < limit:
                        items.append(dict(project_id=notice['id'], title=notice['title'],
                                          published_at=notice['published_at'], matched_words=hits))
        return dict(scanned=scanned, matched=matched, items=items, ai_requested=bool(values.get('ai_prompt', '').strip()))

    def _notice(self, project_id):
        with self.library.connection() as db:
            row = db.execute(_NOTICE_SQL + ' WHERE p.id=? AND p.search_visible=1', (project_id,)).fetchone()
        return dict(row) if row else None

    def review_sample(self, project_id, values):
        include = _words(values.get('include_words', []))
        exclude = _words(values.get('exclude_words', []))
        prompt = values.get('ai_prompt', '')
        if not include:
            raise ValueError('请先填写至少一个关注词')
        if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 1000:
            raise ValueError('请填写 1 至 1000 个字的 AI 筛选标准')
        raw = self._notice(project_id)
        if raw is None:
            raise KeyError(project_id)
        if not self.provider.ready('ai'):
            raise AlertProviderError('AI 复核尚未配置或外发已关闭')
        rule = dict(include_words=include, exclude_words=exclude, ai_prompt=prompt.strip())
        status, reason, stage = self._evaluate(rule, raw, use_ai=True)
        return dict(matched=status == 'matched', reason=reason, stage=stage)

    @staticmethod
    def _queue(db, contact_id, revision, notice, channels, reason):
        db.executemany("""INSERT INTO alert_events(contact_id,revision,project_id,title,channel,status,reason,next_at,updated_at)
                       VALUES(?,?,?,?,?,'pending',?,?,?) ON CONFLICT(contact_id,project_id,channel) DO NOTHING""",
                       [(contact_id, revision, notice['id'], notice['title'][:500], k, reason, time.time(), _stamp())
                        for k in channels])

    def _scan(self):
        with self._state() as db:
            if not db.execute('SELECT 1 FROM alert_contacts WHERE enabled=1 LIMIT 1').fetchone():
                return False
        tail = self._tail()
        with self._state() as db:
            contacts = db.execute("""SELECT * FROM alert_contacts WHERE enabled=1 AND cursor<?
                                     ORDER BY cursor,id LIMIT 32""", (tail,)).fetchall()
        # Contacts at the same watermark share the keyword evidence and recipient title.
        for cursor, group in groupby(contacts, key=lambda r: r['cursor']):
            group = list(group)
            with self.library.connection() as db:
                db.execute('BEGIN')
                last = db.execute("""SELECT rowid FROM projects WHERE rowid>? AND rowid<=?
                                     ORDER BY rowid LIMIT 1 OFFSET ?""", (cursor, tail, _BATCH - 1)).fetchone()
                end = last[0] if last else tail
                notices = []
                for row in db.execute(_NOTICE_SQL + ' NOT INDEXED WHERE p.rowid>? AND p.rowid<=? AND p.search_visible=1',
                                      (cursor, end)):
                    raw = dict(row)
                    evidence = alert_evidence_record(raw)
                    text = _match_text(evidence['title'], evidence['content'])
                    public = visible_record(raw, _LOCKED)
                    notices.append(({'id': public['id'], 'title': public['title']}, text))
            for row in group:
                contact = _config(row)
                matches = []
                for notice, text in notices:
                    hits, _ = _keyword_match(text, contact['include_words'], contact['exclude_words'])
                    if hits:
                        matches.append(notice)
                with self._state() as db:
                    # Saving a changed contact while the library was read invalidates this batch.
                    moved = db.execute("""UPDATE alert_contacts SET cursor=? WHERE id=? AND revision=?
                                          AND cursor=? AND enabled=1""", (end, row['id'], row['revision'], cursor))
                    if moved.rowcount:
                        for notice in matches:
                            self._queue(db, row['id'], row['revision'], notice,
                                        ['ai'] if contact['ai_prompt'] else contact['channels'], '已命中关注词')
        return bool(contacts)

    def _claim(self):
        with self._state() as db:
            db.execute('BEGIN IMMEDIATE')
            event = db.execute("""SELECT e.*,c.config FROM alert_events e JOIN alert_contacts c ON c.id=e.contact_id
                                  WHERE e.status IN ('pending','retrying') AND e.next_at<=? AND c.enabled=1
                                  AND c.revision=e.revision AND NOT EXISTS (
                                      SELECT 1 FROM alert_events busy WHERE busy.contact_id=e.contact_id
                                      AND busy.channel=e.channel AND busy.status='processing')
                                  ORDER BY e.next_at,e.id LIMIT 1""", (time.time(),)).fetchone()
            if event is None:
                return None
            db.execute("""UPDATE alert_events SET status='processing',attempts=attempts+1,updated_at=?
                          WHERE id=?""", (_stamp(), event['id']))
            return dict(event) | {'attempts': event['attempts'] + 1}

    def _finish(self, event, status, reason, *, notice=None, channels=()):
        with self._state() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT enabled,revision FROM alert_contacts WHERE id=?', (event['contact_id'],)).fetchone()
            if not current:
                return
            if (not current['enabled'] or current['revision'] != event['revision']) and status in ('retrying', 'matched'):
                status, reason = 'cancelled', '规则已更改或停用'
            retry = time.time() + 30 * 2 ** (event['attempts'] - 1) if status == 'retrying' else 0
            saved = db.execute("""UPDATE alert_events SET status=?,reason=?,next_at=?,updated_at=?
                                  WHERE id=? AND status='processing'""", (status, reason, retry, _stamp(), event['id']))
            if saved.rowcount and status == 'matched':
                self._queue(db, event['contact_id'], event['revision'], notice, channels, 'AI 复核通过')
        self._wake.set()

    def _process(self, event):
        contact = json.loads(event['config'])
        try:
            raw = self._notice(event['project_id'])
            if raw is None:
                return self._finish(event, 'cancelled', '公告已移出可检索范围')
            if not self._current(event):
                return self._finish(event, 'cancelled', '规则已更改或停用')
            notice = visible_record(raw, _LOCKED)
            use_ai = event['channel'] == 'ai'
            status, reason, _ = self._evaluate(contact, raw, use_ai=use_ai, event=event)
            if status == 'matched' and not use_ai:
                if not self._current(event):
                    return self._finish(event, 'cancelled', '规则已更改或停用')
                status, reason = self._deliver(event['channel'], contact, notice)
        except sqlite3.OperationalError:
            return self._retry(event, '读取公告或预警规则失败，请检查工作台数据库')
        except AlertProviderError:
            return self._retry(event, '服务调用失败，请核对服务端配置及服务商记录')
        except Exception:
            return self._finish(event, 'failed', '处理公告失败，请检查服务端记录')
        self._finish(event, status, reason, notice=notice, channels=contact['channels'])

    def _retry(self, event, reason):
        status = 'retrying' if event['attempts'] < _MAX_ATTEMPTS else 'failed'
        self._finish(event, status, reason)

    def _evaluate(self, rule, raw, *, use_ai, event=None):
        notice = alert_evidence_record(raw)
        hits, reason = _keyword_match(_match_text(notice['title'], notice['content']),
                                      rule['include_words'], rule['exclude_words'])
        if not hits:
            return 'filtered', reason, 'keywords'
        if not use_ai:
            return 'matched', reason, 'keywords'
        if not self.provider.ready('ai'):
            raise AlertProviderError('AI 复核尚未配置或外发已关闭')
        content = notice['content']
        if not content.strip():
            from .alert_evidence import additional_ai_content
            content = additional_ai_content(self.library, raw, self.provider)
            if content:
                hits, reason = _keyword_match(_match_text(notice['title'], content),
                                              rule['include_words'], rule['exclude_words'])
                if not hits:
                    return 'filtered', '原文摘要' + reason, 'keywords'
        if event is not None and not self._current(event):
            return 'cancelled', '规则已更改或停用', 'ai'
        match, reason = self.provider.analyze(title=notice['title'][:500], content=content[:8000],
                                              criteria=rule['ai_prompt'])
        return ('matched' if match else 'filtered'), public_text(reason, source_labels(raw))[:240], 'ai'

    def _deliver(self, channel, contact, notice):
        if not self.provider.ready(channel):
            raise AlertProviderError('服务端未启用预警渠道')
        # Only the workspace notice ID, public title and publication date go to recipients.
        message = '符合你设置的招标预警规则。'
        if notice['published_at']:
            message += ' 公告发布时间 ' + notice['published_at'][:40]
        try:
            self.provider.deliver(channel=channel, target=contact['channels'][channel], title=notice['title'][:500],
                                  message=message, project_id=notice['id'])
        except AlertDeliveryUncertain:
            return 'uncertain', '服务商受理结果待核实，已暂停重发'
        except AlertProviderError:
            raise
        except Exception:
            # An unclassified send error might occur after provider acceptance.
            return 'uncertain', '调用结果待核实，请检查服务端记录'
        return 'sent', '服务商已受理'

    def _current(self, event):
        with self._state() as db:
            return db.execute('SELECT 1 FROM alert_contacts WHERE id=? AND revision=? AND enabled=1',
                              (event['contact_id'], event['revision'])).fetchone() is not None

    def _recover_claims(self):
        with self._state() as db:
            db.execute("""UPDATE alert_events AS e SET status=CASE
                            WHEN channel<>'ai' THEN 'uncertain'
                            WHEN NOT EXISTS (SELECT 1 FROM alert_contacts c WHERE c.id=e.contact_id
                                 AND c.enabled=1 AND c.revision=e.revision) THEN 'cancelled'
                            WHEN attempts>=? THEN 'failed' ELSE 'retrying' END,
                          reason='上次处理被中断，外部投递结果须核实', next_at=0, updated_at=?
                          WHERE status='processing'""", (_MAX_ATTEMPTS, _stamp()))

    def _run_owned(self):
        self._recover_claims()
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix='bid-alert-delivery') as pool:
            futures = set()
            while not self._stopping.is_set():
                self._wake.clear()
                for future in list(futures):
                    if future.done():
                        futures.remove(future)
                        future.result()
                backlog = self._scan()
                while len(futures) < 4 and not self._stopping.is_set():
                    event = self._claim()
                    if event is None:
                        break
                    future = pool.submit(self._process, event)
                    future.add_done_callback(lambda unused: self._wake.set())
                    futures.add(future)
                if not backlog:
                    self._wake.wait(3)

    def _run(self):
        # A held SQLite writer lock is released on process exit and works on Windows and Linux.
        # It lives separately from the state DB so web requests can still save rules.
        while not self._stopping.is_set():
            try:
                with closing(sqlite3.connect(str(self.path) + '.worker', timeout=0)) as lock:
                    lock.execute('BEGIN EXCLUSIVE')
                    self._run_owned()
            except sqlite3.OperationalError as exc:
                if getattr(exc, 'sqlite_errorcode', None) != sqlite3.SQLITE_BUSY:
                    _LOG.error('预警库暂不可用，将重新连接')
            except Exception:
                _LOG.error('预警工作线程中断，将从已保存的进度恢复')
            self._stopping.wait(3)

    def start(self):
        with self._lifecycle:
            if (self._thread and self._thread.is_alive()) or not any(self.provider.ready(k) for k in _CHANNELS):
                return
            self._stopping.clear()
            self._thread = threading.Thread(target=self._run, name='bid-alert-monitor', daemon=True)
            self._thread.start()

    def stop(self):
        with self._lifecycle:
            self._stopping.set()
            self._wake.set()
            if self._thread:
                self._thread.join()
                self._thread = None
