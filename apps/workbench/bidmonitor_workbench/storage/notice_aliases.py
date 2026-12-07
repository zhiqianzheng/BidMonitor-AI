"""Map verified URL variants to an existing project without moving IDs or original links."""
import hashlib

from ..collectors.notice_identity import notice_identity_url


def url_keys(url):
    raw = hashlib.sha256(url.encode()).hexdigest()
    equivalent = notice_identity_url(url)
    stable = raw if equivalent == url else hashlib.sha256(equivalent.encode()).hexdigest()
    return raw, stable


def existing_project_id(db, raw, stable):
    row = db.execute('''SELECT id FROM projects WHERE id IN (?, ?, (
        SELECT project_id FROM project_url_aliases WHERE identity_id=?
    )) ORDER BY rowid LIMIT 1''', (raw, stable, stable)).fetchone()
    return row[0] if row else None


def install_notice_aliases(db):
    version = 'project-url-aliases-v1'
    db.execute('''CREATE TABLE IF NOT EXISTS project_url_aliases (
        identity_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE
    ) WITHOUT ROWID''')
    if db.execute('SELECT 1 FROM schema_migrations WHERE version=?', (version,)).fetchone():
        return
    # One bounded pass over pre-upgrade URLs. Use short write transactions only
    # for positively matched aliases; old bookmarks, requests and rows stay valid.
    end = db.execute('SELECT coalesce(max(rowid),0) FROM projects').fetchone()[0]
    last = 0
    while last < end:
        batch = db.execute('SELECT rowid,id,url FROM projects WHERE rowid>? AND rowid<=? '
                           'ORDER BY rowid LIMIT 2048', (last, end)).fetchall()
        if not batch:
            break
        last = batch[-1][0]
        aliases = []
        for _, key, url in batch:
            equivalent = notice_identity_url(url)
            if equivalent != url:
                stable = hashlib.sha256(equivalent.encode()).hexdigest()
                aliases.append((stable, key))
        if aliases:
            with db:
                db.executemany('''INSERT OR IGNORE INTO project_url_aliases(identity_id,project_id)
                                  SELECT ?,id FROM projects WHERE id=?''', aliases)
    with db:
        db.execute('INSERT OR IGNORE INTO schema_migrations(version) VALUES (?)', (version,))
