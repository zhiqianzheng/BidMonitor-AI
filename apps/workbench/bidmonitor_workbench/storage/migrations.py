"""Additive, transactionally versioned migrations; never delete customer records."""
import hashlib
from ..source_policy import EXCLUDED_AGGREGATOR_DOMAINS


def migrate_search(db):
    db.execute('CREATE TABLE IF NOT EXISTS schema_migrations(version TEXT PRIMARY KEY,applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
    columns = {r[1] for r in db.execute('PRAGMA table_info(projects)')}
    if 'search_visible' not in columns:
        db.execute('ALTER TABLE projects ADD COLUMN search_visible INTEGER NOT NULL DEFAULT 0')
    version = 'search-visible-v1-' + hashlib.sha256('|'.join(sorted(EXCLUDED_AGGREGATOR_DOMAINS)).encode()).hexdigest()[:12]
    if not db.execute('SELECT 1 FROM schema_migrations WHERE version=?',(version,)).fetchone():
        db.execute('UPDATE projects SET search_visible=(is_result_notice(title,notice_type)=0 AND excluded_aggregator_url(url)=0)')
        db.execute('INSERT INTO schema_migrations(version) VALUES (?)',(version,))
    db.executescript('''
        CREATE INDEX IF NOT EXISTS projects_visible_date ON projects(search_visible,published_at DESC,created_at DESC,id);
        CREATE INDEX IF NOT EXISTS projects_visible_source ON projects(search_visible,source);
        CREATE INDEX IF NOT EXISTS projects_visible_region ON projects(search_visible,region);
        CREATE TRIGGER IF NOT EXISTS projects_visible_insert AFTER INSERT ON projects BEGIN
            UPDATE projects SET search_visible=(is_result_notice(NEW.title,NEW.notice_type)=0 AND excluded_aggregator_url(NEW.url)=0) WHERE id=NEW.id;
        END;
        CREATE TRIGGER IF NOT EXISTS projects_visible_update AFTER UPDATE OF title,notice_type,url ON projects BEGIN
            UPDATE projects SET search_visible=(is_result_notice(NEW.title,NEW.notice_type)=0 AND excluded_aggregator_url(NEW.url)=0) WHERE id=NEW.id;
        END;
    ''')


def migrate_fulltext(db):
    """Use SQLite's Unicode trigram index for contains searches of >=3 chars."""
    db.executescript('''
        CREATE INDEX IF NOT EXISTS projects_industry ON projects(industry);
        CREATE INDEX IF NOT EXISTS projects_detail_status ON projects(detail_status);
        CREATE INDEX IF NOT EXISTS projects_visible_title ON projects(search_visible,title,id);
        CREATE VIRTUAL TABLE IF NOT EXISTS projects_fts USING fts5(title,content='projects',content_rowid='rowid',tokenize='trigram');
    ''')
    if not db.execute("SELECT 1 FROM schema_migrations WHERE version='fulltext-v1'").fetchone():
        db.execute("INSERT INTO projects_fts(projects_fts) VALUES ('rebuild')")
        db.execute("INSERT INTO schema_migrations(version) VALUES ('fulltext-v1')")
    db.executescript('''
        CREATE TRIGGER IF NOT EXISTS projects_fts_insert AFTER INSERT ON projects BEGIN
            INSERT INTO projects_fts(rowid,title) VALUES (NEW.rowid,NEW.title);
        END;
        CREATE TRIGGER IF NOT EXISTS projects_fts_delete AFTER DELETE ON projects BEGIN
            INSERT INTO projects_fts(projects_fts,rowid,title) VALUES ('delete',OLD.rowid,OLD.title);
        END;
        CREATE TRIGGER IF NOT EXISTS projects_fts_update AFTER UPDATE OF title ON projects BEGIN
            INSERT INTO projects_fts(projects_fts,rowid,title) VALUES ('delete',OLD.rowid,OLD.title);
            INSERT INTO projects_fts(rowid,title) VALUES (NEW.rowid,NEW.title);
        END;
    ''')


def migrate_source_counts(db):
    columns={r[1] for r in db.execute('PRAGMA table_info(workbench_sources)')}
    if 'stored_count' not in columns:
        db.execute('ALTER TABLE workbench_sources ADD COLUMN stored_count INTEGER NOT NULL DEFAULT 0')
    if not db.execute("SELECT 1 FROM schema_migrations WHERE version='source-visible-counts-v1'").fetchone():
        db.execute('CREATE INDEX IF NOT EXISTS idx_project_sources_project_source ON project_sources(project_id,source_id)')
        counts=db.execute('''SELECT ps.source_id,count(*) FROM projects p INDEXED BY projects_visible_title
            CROSS JOIN project_sources ps INDEXED BY idx_project_sources_project_source ON ps.project_id=p.id
            WHERE p.search_visible=1 GROUP BY ps.source_id''').fetchall()
        db.execute('UPDATE workbench_sources SET stored_count=0')
        db.executemany('UPDATE workbench_sources SET stored_count=? WHERE id=?',[(row[1],row[0]) for row in counts])
        db.execute("INSERT INTO schema_migrations(version) VALUES ('source-visible-counts-v1')")
    db.executescript('''
        CREATE TRIGGER IF NOT EXISTS source_count_insert AFTER INSERT ON project_sources
        WHEN (SELECT search_visible FROM projects WHERE id=NEW.project_id)=1 BEGIN
            UPDATE workbench_sources SET stored_count=stored_count+1 WHERE id=NEW.source_id;
        END;
        CREATE TRIGGER IF NOT EXISTS source_count_delete AFTER DELETE ON project_sources
        WHEN (SELECT search_visible FROM projects WHERE id=OLD.project_id)=1 BEGIN
            UPDATE workbench_sources SET stored_count=stored_count-1 WHERE id=OLD.source_id;
        END;
        CREATE TRIGGER IF NOT EXISTS source_count_visibility AFTER UPDATE OF search_visible ON projects
        WHEN NEW.search_visible<>OLD.search_visible BEGIN
            UPDATE workbench_sources SET stored_count=stored_count+NEW.search_visible-OLD.search_visible
            WHERE id IN (SELECT source_id FROM project_sources WHERE project_id=NEW.id);
        END;
    ''')
