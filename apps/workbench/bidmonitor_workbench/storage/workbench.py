"""Persistent announcement search and team lead tracking."""
import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urldefrag, urlsplit
from .taxonomy import NOTICE_TYPES, INDUSTRIES, CATEGORIES, classify_notice, suggest_category, suggest_industry
from .taxonomy import is_result_notice, DISCOVERY_TYPES
from .availability import CHINA_TIME, availability_state, availability_fields
from .notice_title import locked_search_anchor
from .notice_groups import notice_group_page
from .source_visibility import FULL_ACCESS, SourceAccess, locked_date, locked_label, locked_record_title, visible_record
from .notice_aliases import existing_project_id, install_notice_aliases, url_keys
from ..source_policy import excluded_aggregator_url


STAGES = ("待评估", "已认领", "已联系", "准备投标", "已投标", "成交", "失标", "放弃")
EDITABLE_PROJECT_FIELDS = ("title", "source", "region", "notice_type", "published_at", "deadline",
                           "budget", "purchaser", "agency", "project_no", "content", "industry", "category")


def project_revision(row):
    values = [row[field] for field in EDITABLE_PROJECT_FIELDS]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@lru_cache(maxsize=4096)
def _publication_day(value):
    try:
        timestamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if timestamp.tzinfo is not None:
            timestamp = timestamp.astimezone(CHINA_TIME)
        return timestamp.date().isoformat()
    except (ValueError, AttributeError, OverflowError):
        return ''


def classify(title):
    return classify_notice(title)


def is_notice(title):
    if re.search("平台上线|平台荣获|采购总量|采购累计|网站维护|停用通知|停机通知", title):
        return False
    return len(title.strip()) >= 12 and bool(re.search(
        "公告|招标|采购|中标|询价|询比|磋商|谈判|征集|公示|成交", title))


class ConflictError(Exception):
    pass


# Source aliases are local to a notice. The indexed membership lookup also covers
# announcements collected through a channel with a different display name.
_SOURCE_LABELS = """(SELECT group_concat(ws.search_name, char(31)) FROM project_sources ps
    JOIN workbench_sources ws ON ws.id=ps.source_id WHERE ps.project_id=p.id)"""
_TITLE_COLUMNS = f"p.title,p.purchaser,p.agency,p.project_no,p.category,p.notice_type,p.source,{_SOURCE_LABELS},p.url"
_PUBLIC_TITLE = f"public_title({_TITLE_COLUMNS})"


def _title_row(title, purchaser, agency, project_no, category, notice_type, source, aliases, url):
    return dict(title=title, purchaser=purchaser, agency=agency, project_no=project_no, category=category,
                notice_type=notice_type, source=source, _source_labels=aliases, url=url)


def _title_candidates(terms):
    clauses, args = [], []
    for term in dict.fromkeys(terms):
        if len(term) >= 3:
            clauses.append('p.rowid IN (SELECT rowid FROM projects_fts WHERE projects_fts MATCH ?)')
            args.append('"' + term.replace('"', '""') + '"')
        else:
            clauses.append("p.title LIKE ? ESCAPE '\\'")
            args.append('%' + term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%')
    return clauses, args


def _keyword_filter(terms, access, indexed):
    if access.all_sources:
        return _title_candidates(terms)
    # A synthetic title can contain words absent or noncontiguous in the
    # original. Use only necessary raw fragments, then match the displayed text.
    branches, args = [], []
    anchors = [locked_search_anchor(term) for term in terms]
    has_approvals = 'approved' in access.states.values()
    if None not in anchors:
        raw, values = _title_candidates(filter(None, anchors))
        raw.append(f'title_matches({_PUBLIC_TITLE})')
        if indexed:
            # A small sequential scan of compact public titles also handles one-
            # and two-character Chinese queries. Only dirty rows need projection.
            cached = ' AND '.join('instr(title,?)>0' for _ in terms)
            dirty = ('SELECT p.rowid FROM locked_notice_titles d INDEXED BY locked_titles_pending '
                     'CROSS JOIN projects p ON p.rowid=d.project_rowid WHERE d.title IS NULL AND ' + ' AND '.join(raw))
            clauses = [f'p.rowid IN (SELECT project_rowid FROM locked_notice_titles WHERE {cached} UNION ALL {dirty})']
            args.extend([*terms, *values])
        else:
            clauses = raw
            args.extend(values)
        if has_approvals:
            clauses.append('NOT source_allowed(p.id)')
        branches.append('(' + ' AND '.join(clauses) + ')')
    if has_approvals:
        raw, values = _title_candidates(terms)
        branches.append('(' + ' AND '.join([*raw, 'source_allowed(p.id)']) + ')')
        args.extend(values)
    return ['(' + ' OR '.join(branches) + ')' if branches else '0'], args


def exclusion_terms(value):
    words = list(dict.fromkeys(w for w in re.split(r'[\s,，、]+', value.strip()) if w))
    if len(words) > 12:
        raise ValueError("排除词最多 12 个")
    return words


def _exclude_titles(terms, access, indexed):
    """Exclude any matching term, using only the title this account may see."""
    raw, raw_args = _title_candidates(terms)
    raw_match = '(' + ' OR '.join(raw) + ')'
    if access.all_sources:
        return 'NOT ' + raw_match, raw_args

    public_terms = [word for word in terms if locked_search_anchor(word) is not None]
    public_match, args = '0', []
    if public_terms:
        if indexed:
            cached = ' OR '.join('instr(title,?)>0' for _ in public_terms)
            public_match = (
                f'p.rowid IN (SELECT project_rowid FROM locked_notice_titles WHERE {cached} '
                'UNION ALL SELECT p.rowid FROM locked_notice_titles d INDEXED BY locked_titles_pending '
                'CROSS JOIN projects p ON p.rowid=d.project_rowid '
                f'WHERE d.title IS NULL AND excluded_title_matches({_PUBLIC_TITLE}))'
            )
            args = public_terms
        else:
            public_match = f'excluded_title_matches({_PUBLIC_TITLE})'
    if 'approved' in access.states.values():
        return f'NOT (CASE WHEN source_allowed(p.id) THEN {raw_match} ELSE {public_match} END)', raw_args + args
    return 'NOT (' + public_match + ')', args


def _install_title_index(db):
    """Legacy writers can invalidate a preview using plain SQL without Python functions."""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS locked_notice_titles(project_rowid INTEGER PRIMARY KEY, title TEXT);
        CREATE INDEX IF NOT EXISTS locked_titles_pending ON locked_notice_titles(project_rowid) WHERE title IS NULL;
        CREATE TRIGGER IF NOT EXISTS locked_titles_insert AFTER INSERT ON projects WHEN NEW.search_visible=1 BEGIN
            INSERT OR REPLACE INTO locked_notice_titles(project_rowid) VALUES (NEW.rowid);
        END;
        CREATE TRIGGER IF NOT EXISTS locked_titles_delete AFTER DELETE ON projects BEGIN
            DELETE FROM locked_notice_titles WHERE project_rowid=OLD.rowid;
        END;
        CREATE TRIGGER IF NOT EXISTS locked_titles_visibility AFTER UPDATE OF search_visible ON projects
        WHEN OLD.search_visible<>NEW.search_visible BEGIN
            DELETE FROM locked_notice_titles WHERE project_rowid=NEW.rowid;
            INSERT INTO locked_notice_titles(project_rowid) SELECT NEW.rowid WHERE NEW.search_visible=1;
        END;
        CREATE TRIGGER IF NOT EXISTS locked_titles_update
        AFTER UPDATE OF title,purchaser,agency,project_no,category,notice_type,source,url ON projects BEGIN
            UPDATE locked_notice_titles SET title=NULL WHERE project_rowid=NEW.rowid AND title IS NOT NULL;
        END;
        CREATE TRIGGER IF NOT EXISTS locked_titles_source_add AFTER INSERT ON project_sources BEGIN
            UPDATE locked_notice_titles SET title=NULL
            WHERE project_rowid=(SELECT rowid FROM projects WHERE id=NEW.project_id) AND title IS NOT NULL;
        END;
        CREATE TRIGGER IF NOT EXISTS locked_titles_source_remove AFTER DELETE ON project_sources BEGIN
            UPDATE locked_notice_titles SET title=NULL
            WHERE project_rowid=(SELECT rowid FROM projects WHERE id=OLD.project_id) AND title IS NOT NULL;
        END;
        CREATE TRIGGER IF NOT EXISTS locked_titles_source_move AFTER UPDATE OF source_id,project_id ON project_sources BEGIN
            UPDATE locked_notice_titles SET title=NULL WHERE title IS NOT NULL AND project_rowid IN
            (SELECT rowid FROM projects WHERE id IN (OLD.project_id, NEW.project_id));
        END;
        CREATE TRIGGER IF NOT EXISTS locked_titles_source_rename AFTER UPDATE OF search_name ON workbench_sources
        WHEN OLD.search_name<>NEW.search_name BEGIN
            UPDATE locked_notice_titles SET title=NULL WHERE title IS NOT NULL AND project_rowid IN
            (SELECT p.rowid FROM project_sources ps JOIN projects p ON p.id=ps.project_id WHERE ps.source_id=NEW.id);
        END;
    """)
    # Bump the policy version when the published title vocabulary or masking changes.
    if not db.execute("SELECT 1 FROM schema_migrations WHERE version='locked-notice-titles-v1'").fetchone():
        db.execute('INSERT OR REPLACE INTO locked_notice_titles(project_rowid) SELECT rowid FROM projects WHERE search_visible=1')
        db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES ('locked-notice-titles-v1')")


def _fill_title_index(db, *, one_batch=False):
    """Each batch sees and publishes one consistent snapshot under a short write lock."""
    last = 0
    end = db.execute('SELECT max(project_rowid) FROM locked_notice_titles WHERE title IS NULL').fetchone()[0]
    while end and last < end:
        db.execute('BEGIN IMMEDIATE')
        try:
            rows = db.execute(f'''SELECT d.project_rowid,{_PUBLIC_TITLE} AS title
                FROM locked_notice_titles d INDEXED BY locked_titles_pending CROSS JOIN projects p ON p.rowid=d.project_rowid
                WHERE d.title IS NULL AND d.project_rowid>? AND d.project_rowid<=? ORDER BY d.project_rowid LIMIT 256''',
                (last, end)).fetchall()
            db.executemany('UPDATE locked_notice_titles SET title=? WHERE project_rowid=?',
                           ((row['title'], row['project_rowid']) for row in rows))
            db.commit()
        except BaseException:
            db.rollback()
            raise
        if one_batch or not rows:
            break
        last = rows[-1]['project_rowid']


class WorkbenchStore:
    def __init__(self, db_path, *, read_only=False):
        self.db_path = str(db_path)
        self.read_only = read_only
        if read_only:
            self._uri = Path(db_path).resolve(strict=True).as_uri() + "?mode=ro"
            return
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT '', region TEXT NOT NULL DEFAULT '',
                    notice_type TEXT NOT NULL DEFAULT '其他', published_at TEXT NOT NULL DEFAULT '',
                    deadline TEXT NOT NULL DEFAULT '', budget TEXT NOT NULL DEFAULT '',
                    purchaser TEXT NOT NULL DEFAULT '', agency TEXT NOT NULL DEFAULT '',
                    project_no TEXT NOT NULL DEFAULT '', content TEXT NOT NULL DEFAULT '',
                    attachments TEXT NOT NULL DEFAULT '[]', detail_status TEXT NOT NULL DEFAULT 'pending',
                    detail_error TEXT NOT NULL DEFAULT '', detail_fetched_at TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS projects_date ON projects(published_at DESC, created_at DESC);
                CREATE INDEX IF NOT EXISTS projects_region ON projects(region);
                CREATE TABLE IF NOT EXISTS members (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL
                );
                CREATE TABLE IF NOT EXISTS leads (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL UNIQUE REFERENCES projects(id),
                    owner TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL DEFAULT '待评估',
                    priority TEXT NOT NULL DEFAULT '普通', next_followup TEXT NOT NULL DEFAULT '',
                    contact_name TEXT NOT NULL DEFAULT '', contact_info TEXT NOT NULL DEFAULT '',
                    version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS lead_notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, lead_id TEXT NOT NULL REFERENCES leads(id),
                    body TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'note', created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS workbench_settings (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS collection_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL,
                    status TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS collection_queue (
                    round_id TEXT NOT NULL, source_id TEXT NOT NULL, wave INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT '', added INTEGER NOT NULL DEFAULT 0,
                    candidates TEXT NOT NULL DEFAULT '[]', PRIMARY KEY(round_id,source_id)
                );
                CREATE TABLE IF NOT EXISTS workbench_sources (
                    id TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1,
                    search_name TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending', last_attempt TEXT,
                    last_success TEXT, last_error TEXT NOT NULL DEFAULT '',
                    failures INTEGER NOT NULL DEFAULT 0, retry_at TEXT,
                    last_count INTEGER NOT NULL DEFAULT 0, message TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS project_sources (
                    source_id TEXT NOT NULL REFERENCES workbench_sources(id),
                    project_id TEXT NOT NULL REFERENCES projects(id),
                    PRIMARY KEY(source_id, project_id)
                );
                CREATE INDEX IF NOT EXISTS idx_project_sources_project ON project_sources(project_id);
            """)
            source_columns = {r[1] for r in db.execute('PRAGMA table_info(workbench_sources)')}
            if 'search_name' not in source_columns:
                db.execute("ALTER TABLE workbench_sources ADD COLUMN search_name TEXT NOT NULL DEFAULT ''")
            columns = {r[1] for r in db.execute('PRAGMA table_info(projects)')}
            for column in ('industry', 'category'):
                if column not in columns:
                    db.execute(f"ALTER TABLE projects ADD COLUMN {column} TEXT NOT NULL DEFAULT '待分类'")
                    classify_field = suggest_industry if column == 'industry' else suggest_category
                    for row in db.execute('SELECT id,title FROM projects').fetchall():
                        db.execute(f'UPDATE projects SET {column}=? WHERE id=?', (classify_field(row['title']),row['id']))

            from .migrations import migrate_search, migrate_fulltext, migrate_source_counts
            migrate_search(db)
            migrate_fulltext(db)
            migrate_source_counts(db)
            _install_title_index(db)
            db.commit()
            install_notice_aliases(db)
            _fill_title_index(db)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self._uri if self.read_only else self.db_path, uri=self.read_only, timeout=30)
        db.row_factory = sqlite3.Row
        db.create_function("public_title", 9, lambda *values: locked_record_title(_title_row(*values)), deterministic=True)
        db.create_function("is_result_notice", 2, is_result_notice, deterministic=True)
        db.create_function("excluded_aggregator_url", 1, excluded_aggregator_url, deterministic=True)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        try:
            with db:
                yield db
        finally:
            db.close()

    def upsert_project(self, data, preserve_source=False, *, source_id=None, round_id=None, source_access=FULL_ACCESS):
        url = data.get("url", "").strip()
        # Hash routers encode the actual announcement identity in the fragment.
        if not urlsplit(url).fragment.startswith(('/', '!/')):
            url = urldefrag(url)[0]
        key, stable = url_keys(url) if url else (uuid.uuid4().hex, None)
        fields = ("title", "source", "region", "published_at", "deadline", "budget",
                  "purchaser", "agency", "project_no", "content")
        values = {k: str(data.get(k) or "").strip() for k in fields}
        values.update(id=key, url=url, notice_type=data.get("notice_type") or classify(values["title"]),
                      detail_status="ready" if values["content"] else "pending",
                      created_at=now(), updated_at=now())
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = existing_project_id(db, key, stable) if url else None
            old = db.execute("SELECT * FROM projects WHERE id=?", (existing,)).fetchone() if existing else None
            if old:
                key = old['id']
                if not source_access.allows(key):
                    return key, False
                # A list refresh must not erase a previously fetched detail page.
                if values['title'].endswith(('..', '…')) and old['title'].startswith(values['title'].rstrip('.…')):
                    values['title'] = old['title']
                if values['published_at'] and old['published_at'].startswith(values['published_at']):
                    values['published_at'] = old['published_at']
                updates = {k: v for k, v in values.items()
                           if k not in ("id", "url", "created_at", "detail_status", "updated_at") and v and v != old[k]}
                if preserve_source and old['source']:
                    updates.pop('source', None)
                if values["content"]:
                    updates["detail_status"] = "ready"
                if updates:
                    updates["updated_at"] = now()
                    db.execute("UPDATE projects SET " + ",".join(k + "=?" for k in updates) +
                               " WHERE id=?", (*updates.values(), key))
            else:
                values['industry'] = data.get('industry') or suggest_industry(values['title'])
                values['category'] = data.get('category') or suggest_category(values['title'])
                db.execute("INSERT INTO projects (" + ",".join(values) + ") VALUES (" +
                           ",".join("?" for _ in values) + ")", tuple(values.values()))
            if stable is not None and stable != key:
                db.execute('INSERT OR IGNORE INTO project_url_aliases(identity_id,project_id) VALUES (?,?)',
                           (stable, key))
            if source_id is not None:
                db.execute('INSERT OR IGNORE INTO project_sources VALUES (?,?)', (source_id, key))
                if round_id is not None and old is None:
                    db.execute('UPDATE collection_queue SET added=added+1 WHERE round_id=? AND source_id=?',
                               (round_id, source_id))
        return key, old is None

    def archive_bid(self, bid):
        return self.upsert_project(dict(title=bid.title, url=bid.url, source=bid.source,
                                       published_at=bid.publish_date, purchaser=bid.purchaser,
                                       content=bid.content))

    def import_legacy(self):
        with self.connection() as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='bids'").fetchone()
            rows = db.execute("SELECT * FROM bids").fetchall() if exists else []
        for row in rows:
            self.upsert_project(dict(row) | {"published_at": row["publish_date"]})

    def latest_project_rowid(self):
        with self.connection() as db:
            return db.execute("SELECT coalesce(max(rowid),0) FROM projects").fetchone()[0]

    def search(self, q="", region="", notice_type="", source="", date_from="", date_to="",
               scope="all", limit=20, offset=0, tracked=False, industry="", category="", availability="all", refine="", source_ids=None, source_names=(), source_access=FULL_ACCESS,
               *, exclude="", recent_days=0, after_rowid=None, through_rowid=None, project_ids=None,
               group_titles=False, group_member_of=""):
        if availability not in ("active", "open", "unknown", "closed", "all"):
            raise ValueError("未知截止状态筛选")
        if group_member_of and not group_titles:
            raise ValueError("查看同名记录须开启同名分组")
        checked_at = datetime.now(timezone.utc)
        clauses, args = ["p.search_visible=1"], []
        terms = [*q.strip().split()[:12], *refine.strip().split()]
        excluded = exclusion_terms(exclude)
        if recent_days not in (0, 1, 7, 30):
            raise ValueError("快捷日期可选今天、近 7 天或近 30 天")
        if recent_days:
            if date_from or date_to:
                raise ValueError("快捷日期与自定义日期只能选一种")
            today = checked_at.astimezone(CHINA_TIME).date()
            first = today - timedelta(days=recent_days - 1)
            # Index the nearby ISO dates before converting timestamps across midnight.
            clauses.extend(["p.published_at>=?", "p.published_at<?",
                            "publication_day(p.published_at) BETWEEN ? AND ?"])
            args.extend([(first - timedelta(days=1)).isoformat(), (today + timedelta(days=2)).isoformat(),
                         first.isoformat(), today.isoformat()])
        if after_rowid is not None:
            clauses.append("p.rowid>?")
            args.append(after_rowid)
        if through_rowid is not None:
            clauses.append("p.rowid<=?")
            args.append(through_rowid)
        if project_ids is not None:
            clauses.append("p.id IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(list(project_ids)))
        types = [notice_type] if isinstance(notice_type, str) else (notice_type or [])
        types = list(dict.fromkeys(t for t in types if t))
        if types:
            clauses.append("p.notice_type IN (" + ",".join("?" for _ in types) + ")")
            args.extend(types)
            if not source_access.all_sources and any(not locked_label('notice_type', t) for t in types):
                clauses.append("(source_allowed(p.id) OR locked_label('notice_type',p.notice_type)<>'')")
        for col, value in (("region", region),
                           ("industry", industry if source_ids is None else ""), ("category", category)):
            if value:
                clauses.append("p." + col + "=?")
                args.append(value)
                if not source_access.all_sources and not locked_label(col, value):
                    clauses.append("source_allowed(p.id)")
        if source:
            if not source_access.all_sources:
                clauses.append("source_allowed(p.id)")
            clauses.append('''(p.source=? OR EXISTS (
                SELECT 1 FROM project_sources ps JOIN workbench_sources ws ON ws.id=ps.source_id
                WHERE ps.project_id=p.id AND ws.search_name=?))''')
            args.extend([source, source])
        if date_from:
            clauses.append("p.published_at>=?")
            args.append(date_from)
        if date_to:
            clauses.append("p.published_at<>'' AND substr(p.published_at,1,10)<=?")
            args.append(date_to)
        if (date_from or date_to or recent_days) and not source_access.all_sources:
            clauses.append("(source_allowed(p.id) OR locked_date(p.published_at)<>'')")
        if tracked:
            clauses.append("l.id IS NOT NULL")
        states = {"active": ("open", "unknown"), "open": ("open",),
                  "unknown": ("unknown",), "closed": ("expired", "ended")}.get(availability)
        if states:
            clauses.append("announcement_state(p.deadline,p.notice_type,p.title) IN (" + ",".join("?" for _ in states) + ")")
            args.extend(states)
        if source_ids is not None:
            manual = ""
            if industry:
                manual = " OR (p.source IN ('手动录入','') AND p.industry=?"
                if not source_access.all_sources and not locked_label('industry', industry):
                    manual += " AND source_allowed(p.id)"
                manual += ")"
                args.append(industry)
            clauses.append("(p.id IN (SELECT ps.project_id FROM project_sources ps "
                           "JOIN scoped_source_ids si ON si.id=ps.source_id) "
                           "OR (NOT EXISTS (SELECT 1 FROM project_sources known WHERE known.project_id=p.id) AND "
                           "((p.source IN (SELECT name FROM scoped_source_names) AND p.source NOT IN ('手动录入',''))"
                           + manual + ")))")

        base = " FROM projects p LEFT JOIN leads l ON l.project_id=p.id"
        with self.connection() as db:
            if recent_days or group_titles:
                db.create_function("publication_day", 1, _publication_day, deterministic=True)
            if not source_access.all_sources:
                db.create_function("source_allowed", 1, source_access.allows, deterministic=True)
                db.create_function("locked_label", 2, locked_label, deterministic=True)
                db.create_function("locked_date", 1, locked_date, deterministic=True)
                words = tuple(term.casefold() for term in terms)
                db.create_function("title_matches", 1, lambda title: all(word in title for word in words), deterministic=True)
                if excluded:
                    omitted = tuple(word.casefold() for word in excluded)
                    db.create_function("excluded_title_matches", 1, lambda title: any(word in title.casefold() for word in omitted), deterministic=True)
            db.create_function("announcement_state", 3,
                               lambda deadline, kind, title: availability_state(deadline, kind, title, checked_at),
                               deterministic=True)
            if (terms or excluded) and not self.read_only and not source_access.all_sources:
                _fill_title_index(db, one_batch=True)
            db.execute("BEGIN")
            if group_titles:
                latest = db.execute("SELECT coalesce(max(rowid),0) FROM projects").fetchone()[0]
                group_snapshot = latest if through_rowid is None else min(through_rowid, latest)
                if through_rowid is None:
                    clauses.append("p.rowid<=?")
                    args.append(group_snapshot)
            if terms or excluded:
                indexed = not source_access.all_sources and db.execute(
                    "SELECT 1 FROM schema_migrations WHERE version='locked-notice-titles-v1'").fetchone() is not None
            if terms:
                matches, values = _keyword_filter(terms, source_access, indexed)
                clauses.extend(matches)
                args.extend(values)
            if excluded:
                predicate, values = _exclude_titles(excluded, source_access, indexed)
                clauses.append(predicate)
                args.extend(values)
            where = " WHERE " + " AND ".join(clauses)
            if source_ids is not None:
                # Temporary tables avoid SQLite parameter limits with thousands
                # of sources and constrain counting/export before pagination.
                db.execute("CREATE TEMP TABLE scoped_source_ids(id TEXT PRIMARY KEY)")
                db.execute("CREATE TEMP TABLE scoped_source_names(name TEXT PRIMARY KEY)")
                db.executemany("INSERT OR IGNORE INTO scoped_source_ids VALUES (?)", ((key,) for key in source_ids))
                db.executemany("INSERT OR IGNORE INTO scoped_source_names VALUES (?)", ((name,) for name in source_names))
            group_counts = {}
            if group_titles:
                group_counts, total, has_more = notice_group_page(
                    db, base, where, args, member_of=group_member_of, limit=limit, offset=offset,
                    split_access=not source_access.all_sources and 'approved' in source_access.states.values())
                # The IDs were authorized in this transaction. Fetch the full
                # projection only for the selected page, including per-ID locks.
                page_where = " WHERE p.id IN (SELECT value FROM json_each(?))"
                page_args = (json.dumps(list(group_counts)), limit, 0)
            else:
                total = db.execute("SELECT COUNT(*)" + base + where, args).fetchone()[0]
                page_where, page_args = where, (*args, limit, offset)
            labels = "" if source_access.all_sources else f",p.agency,p.project_no,{_SOURCE_LABELS} AS _source_labels"
            rows = db.execute(f"""
                SELECT p.id,p.title,p.url,p.source,p.region,p.industry,p.category,p.notice_type,p.published_at,p.deadline,
                       p.budget,p.purchaser,p.detail_status,p.created_at,substr(p.content,1,160) AS excerpt,
                       l.id AS lead_id,l.owner,l.stage{labels}
                """ + base + page_where + " ORDER BY p.published_at DESC,p.created_at DESC,p.id LIMIT ? OFFSET ?",
                page_args).fetchall()
        items = [visible_record(dict(r) | availability_fields(dict(r), checked_at), source_access) for r in rows]
        if group_titles:
            for item in items:
                item["record_count"] = group_counts[item["id"]]
        return {"total": total, "items": items, **({"has_more": has_more, "group_snapshot": group_snapshot} if group_titles else {}),
                "limit": limit, "offset": offset, "availability": availability,
                "checked_at": checked_at.isoformat(), "deadline_timezone": "Asia/Shanghai"}

    def project(self, key, *, source_access=FULL_ACCESS):
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM projects WHERE id=?", (key,)).fetchone()
            if not row:
                return None
            result = dict(row)
            result["edit_revision"] = project_revision(row)
            result.update(availability_fields(result, datetime.now(timezone.utc)))
            result['collected_sources'] = [r[0] for r in db.execute('''
                SELECT s.search_name FROM project_sources ps JOIN workbench_sources s ON s.id=ps.source_id
                WHERE ps.project_id=? AND s.search_name<>'' ORDER BY s.search_name''', (key,))]
            result["attachments"] = json.loads(result["attachments"])
            lead = db.execute("SELECT * FROM leads WHERE project_id=?", (key,)).fetchone()
            result["lead"] = dict(lead) if lead else None
            result["notes"] = [dict(r) for r in db.execute(
                "SELECT * FROM lead_notes WHERE lead_id=? ORDER BY id DESC", (lead["id"],))] if lead else []
            related = []
            if row['project_no']:
                fields = ('id', 'title', 'notice_type', 'published_at')
                columns = ','.join('p.' + field for field in fields)
                if not source_access.all_sources:
                    columns += f',p.purchaser,p.agency,p.project_no,p.category,p.source,p.url,{_SOURCE_LABELS} AS _source_labels'
                for item in db.execute(f"SELECT {columns} FROM projects p WHERE p.project_no=? AND p.id<>? "
                                       "ORDER BY p.published_at DESC LIMIT 20", (row['project_no'], key)):
                    preview = visible_record(dict(item), source_access)
                    related.append({field: preview[field] for field in fields})
            return visible_record(result, source_access) | {"related": related}

    def set_detail(self, key, data=None, error=""):
        with self.connection() as db:
            if error:
                db.execute("UPDATE projects SET detail_status=CASE WHEN content<>'' THEN 'ready' ELSE 'error' END,"
                           " detail_error=? WHERE id=?", (error[:500], key))
            else:
                data = dict(data or {})
                data["attachments"] = json.dumps(data.get("attachments", []), ensure_ascii=False)
                allowed = {"title", "content", "attachments", "published_at", "deadline", "budget", "purchaser",
                           "agency", "project_no", "region", "category"}
                updates = {k: v for k, v in data.items() if k in allowed and v}
                updates.update(detail_status="ready", detail_error="", detail_fetched_at=now(), updated_at=now())
                db.execute("UPDATE projects SET " + ",".join(k + "=?" for k in updates) +
                           " WHERE id=?", (*updates.values(), key))

    def create_lead(self, project_id, owner=""):
        key, timestamp = uuid.uuid4().hex, now()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise KeyError(project_id)
            if owner and not db.execute("SELECT 1 FROM members WHERE name=?", (owner,)).fetchone():
                raise ValueError("请选择已添加的团队成员")
            existing = db.execute("SELECT id FROM leads WHERE project_id=?", (project_id,)).fetchone()
            if existing:
                return existing["id"], False
            db.execute("INSERT INTO leads(id,project_id,owner,created_at,updated_at) VALUES (?,?,?,?,?)",
                       (key, project_id, owner, timestamp, timestamp))
            db.execute("INSERT INTO lead_notes(lead_id,body,kind,created_at) VALUES (?,?,?,?)",
                       (key, "加入线索池" + ("，负责人：" + owner if owner else "，待分配"), "system", timestamp))
        return key, True

    def edit_project(self, key, data, expected_revision=None, *, source_access=FULL_ACCESS):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM projects WHERE id=?", (key,)).fetchone()
            if not old:
                raise KeyError(key)
            if expected_revision is not None and project_revision(old) != expected_revision:
                raise ConflictError("此项目已被更新，请重新打开后再保存")
            if "url" in data and data["url"] != old["url"]:
                raise ValueError("已录入项目的原文链接不可修改")
            updates = {field: data[field] for field in EDITABLE_PROJECT_FIELDS
                       if field in data and old[field] != data[field]}
            if updates:
                if "content" in updates:
                    updates["detail_status"] = "ready" if updates["content"] else "pending"
                updates["updated_at"] = now()
                db.execute("UPDATE projects SET " + ",".join(k + "=?" for k in updates) + " WHERE id=?",
                           (*updates.values(), key))
        return self.project(key, source_access=source_access)

    def update_lead(self, key, data, version, *, source_access=FULL_ACCESS):
        allowed = {"owner", "stage", "priority", "next_followup", "contact_name", "contact_info"}
        updates = {k: v for k, v in data.items() if k in allowed}
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM leads WHERE id=?", (key,)).fetchone()
            if not old:
                raise KeyError(key)
            if old["version"] != version:
                raise ConflictError("此线索已被更新，请重新打开后再保存")
            owner = updates.get("owner")
            if owner and not db.execute("SELECT 1 FROM members WHERE name=?", (owner,)).fetchone():
                raise ValueError("请选择已添加的团队成员")
            changes = {k: v for k, v in updates.items() if old[k] != v}
            if changes:
                changes.update(version=version + 1, updated_at=now())
                db.execute("UPDATE leads SET " + ",".join(k + "=?" for k in changes) +
                           " WHERE id=?", (*changes.values(), key))
                labels = {"owner": "负责人", "stage": "阶段", "priority": "优先级",
                          "next_followup": "下次跟进", "contact_name": "联系人", "contact_info": "联系方式"}
                description = "；".join(labels[k] + "：" + str(old[k] or "未设置") + " → " +
                                        str(v or "未设置") for k, v in changes.items() if k in labels)
                db.execute("INSERT INTO lead_notes(lead_id,body,kind,created_at) VALUES (?,?,?,?)",
                           (key, description, "system", now()))
        return self.project(old["project_id"], source_access=source_access)

    def add_note(self, key, body):
        with self.connection() as db:
            if not db.execute("SELECT 1 FROM leads WHERE id=?", (key,)).fetchone():
                raise KeyError(key)
            db.execute("INSERT INTO lead_notes(lead_id,body,created_at) VALUES (?,?,?)", (key, body, now()))

    def leads(self, owner="", stage="", q="", due=False, *, source_access=FULL_ACCESS):
        clauses, args = [], []
        if owner:
            displayed = 'l.owner'
            if not source_access.all_sources and owner != '__unassigned':
                displayed = f'CASE WHEN source_allowed(p.id) THEN l.owner ELSE locked_owner(l.owner,{_TITLE_COLUMNS}) END'
            clauses.append(displayed + "=?")
            args.append("" if owner == "__unassigned" else owner)
        if stage:
            clauses.append("l.stage=?")
            args.append(stage)
        if q:
            if source_access.all_sources:
                clauses.append('p.title LIKE ?')
                args.append('%' + q + '%')
            else:
                clauses.append(f"CASE WHEN source_allowed(p.id) THEN p.title LIKE ? ELSE instr({_PUBLIC_TITLE}, ?) > 0 END")
                args.extend(('%' + q + '%', q.casefold()))
        if due:
            clauses.append("l.next_followup<>'' AND l.next_followup<=? AND l.stage NOT IN ('成交','失标','放弃')")
            args.append(datetime.now().strftime("%Y-%m-%dT%H:%M"))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.connection() as db:
            if not source_access.all_sources:
                db.create_function("source_allowed", 1, source_access.allows, deterministic=True)
                if owner and owner != '__unassigned':
                    locked = SourceAccess()
                    def locked_owner(name, *columns):
                        row = _title_row(*columns) | {'id': '', 'owner': name}
                        return visible_record(row, locked)['owner']
                    db.create_function("locked_owner", 10, locked_owner, deterministic=True)
            labels = "" if source_access.all_sources else f",p.agency,p.project_no,p.category,p.notice_type,{_SOURCE_LABELS} AS _source_labels"
            return [visible_record(dict(r), source_access) for r in db.execute(f"""
                SELECT l.*,p.title,p.url,p.source,p.region,p.budget,p.deadline,p.purchaser{labels}
                FROM leads l JOIN projects p ON p.id=l.project_id
            """ + where + " ORDER BY l.updated_at DESC,l.id", args)]

    def meta(self):
        with self.connection() as db:
            total = db.execute("SELECT count(*) FROM projects WHERE search_visible=1").fetchone()[0]
            ready = db.execute("SELECT count(*) FROM projects WHERE detail_status='ready'").fetchone()[0]
            stages = {r[0]: r[1] for r in db.execute("SELECT stage,count(*) FROM leads GROUP BY stage")}
            return {
                "projects": total, "details_ready": ready, "leads": sum(stages.values()),
                "stages": stages, "due": len(self.leads(due=True)),
                "members": [r[0] for r in db.execute("SELECT name FROM members ORDER BY id")],
                "regions": [r[0] for r in db.execute("SELECT DISTINCT region FROM projects WHERE region<>'' ORDER BY region")],
                "sources": [r[0] for r in db.execute('''SELECT source FROM projects WHERE source<>'' AND search_visible=1
                    UNION SELECT s.search_name FROM workbench_sources s WHERE s.search_name<>'' AND s.status<>'excluded' AND s.stored_count>0 ORDER BY 1''')],
                "notice_types": DISCOVERY_TYPES, "stage_options": STAGES,
                "industries": sorted(set(INDUSTRIES) | {r[0] for r in db.execute('SELECT DISTINCT industry FROM projects')}),
                "categories": CATEGORIES,
                "runs": [dict(r) for r in db.execute("SELECT * FROM collection_runs ORDER BY id DESC LIMIT 50")],
            }

    def add_member(self, name):
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO members(name) VALUES (?)", (name,))

    def setting(self, key, default=None, *, db=None):
        with (self.connection() if db is None else nullcontext(db)) as db:
            row = db.execute("SELECT value FROM workbench_settings WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set_setting(self, key, value, *, db=None):
        with (self.connection() if db is None else nullcontext(db)) as db:
            db.execute("INSERT INTO workbench_settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, json.dumps(value)))

    def record_run(self, source, status, count, message, *, db=None):
        with (self.connection() if db is None else nullcontext(db)) as db:
            db.execute("INSERT INTO collection_runs(source,status,count,message,created_at) VALUES (?,?,?,?,?)",
                       (source, status, count, message[:500], now()))
