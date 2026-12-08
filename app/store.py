import hashlib
import json
import os
import sqlite3
import time
from . import documents
from contextlib import contextmanager
from pathlib import Path


def dumps(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True)


@contextmanager
def db():
    path = Path(os.environ.get('DATA_DIR', './data'))
    path.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path / 'knowledge.sqlite3', timeout=30)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    try:
        with c:
            yield c
    finally:
        c.close()


def init():
    with db() as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.executescript('''
        CREATE TABLE IF NOT EXISTS posts (
          key TEXT PRIMARY KEY, platform TEXT NOT NULL, external_id TEXT NOT NULL,
          author TEXT, text TEXT NOT NULL, url TEXT, created_at TEXT,
          quoted TEXT NOT NULL, media TEXT NOT NULL, raw TEXT NOT NULL,
          content_hash TEXT NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
          summary TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '[]',
          vision TEXT NOT NULL DEFAULT '', organized_hash TEXT NOT NULL DEFAULT '',
          organizer TEXT NOT NULL DEFAULT '', organize_error TEXT NOT NULL DEFAULT '',
          UNIQUE(platform,external_id));
        CREATE TABLE IF NOT EXISTS activities (
          platform TEXT, account TEXT, kind TEXT CHECK(kind IN ('bookmark','repost','quote')),
          event_id TEXT, post_key TEXT REFERENCES posts(key), target_id TEXT,
          PRIMARY KEY(platform,account,kind,event_id));
        CREATE TABLE IF NOT EXISTS originals (
          post_key TEXT REFERENCES posts(key), hash TEXT, body TEXT NOT NULL,
          saved_at REAL NOT NULL, PRIMARY KEY(post_key,hash));
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs (
          id INTEGER PRIMARY KEY, mode TEXT, status TEXT, detail TEXT,
          started REAL, finished REAL);
        CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(key UNINDEXED,content);
        ''')
        c.executescript("""
        CREATE TABLE IF NOT EXISTS media_assets (
          id TEXT PRIMARY KEY,url TEXT UNIQUE NOT NULL,state TEXT NOT NULL DEFAULT 'pending',
          path TEXT NOT NULL DEFAULT '',mime TEXT NOT NULL DEFAULT '',size INTEGER NOT NULL DEFAULT 0,
          sha256 TEXT NOT NULL DEFAULT '',error TEXT NOT NULL DEFAULT '',attempts INTEGER NOT NULL DEFAULT 0,
          downloaded_at REAL);
        CREATE TABLE IF NOT EXISTS post_documents (
          post_key TEXT PRIMARY KEY REFERENCES posts(key),content_hash TEXT NOT NULL,body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS document_versions (
          post_key TEXT REFERENCES posts(key),content_hash TEXT,body TEXT NOT NULL,
          PRIMARY KEY(post_key,content_hash));
        CREATE TABLE IF NOT EXISTS post_media (
          post_key TEXT REFERENCES posts(key),asset_id TEXT REFERENCES media_assets(id),
          PRIMARY KEY(post_key,asset_id));
        """)
        c.executescript("""
        CREATE TABLE IF NOT EXISTS post_user (
          post_key TEXT PRIMARY KEY REFERENCES posts(key),note TEXT NOT NULL DEFAULT '',
          pinned INTEGER NOT NULL DEFAULT 0,read_at REAL,later INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS folders (id INTEGER PRIMARY KEY,name TEXT NOT NULL UNIQUE);
        CREATE TABLE IF NOT EXISTS folder_posts (
          folder_id INTEGER REFERENCES folders(id) ON DELETE CASCADE,
          post_key TEXT REFERENCES posts(key),PRIMARY KEY(folder_id,post_key));
        """)
        # Migration: add columns introduced after the first deployment without touching existing rows.
        post_cols = {row[1] for row in c.execute('PRAGMA table_info(posts)')}
        if 'organize_error' not in post_cols:
            c.execute("ALTER TABLE posts ADD COLUMN organize_error TEXT NOT NULL DEFAULT ''")
        if 'category' not in post_cols:
            c.execute("ALTER TABLE posts ADD COLUMN category TEXT NOT NULL DEFAULT ''")
        job_cols={r[1] for r in c.execute('PRAGMA table_info(jobs)')}
        if 'metrics' not in job_cols:c.execute("ALTER TABLE jobs ADD COLUMN metrics TEXT NOT NULL DEFAULT '{}'")
        for name in ('vision_error', 'vision_hash', 'topic_hash'):
            if name not in post_cols:
                c.execute(f"ALTER TABLE posts ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
        # Rebuild the trigger atomically so older databases also receive the fix.
        # The outer post UPSERT can override a trigger's INSERT OR IGNORE.
        c.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS classification_events (
          seq INTEGER PRIMARY KEY AUTOINCREMENT,
          post_key TEXT NOT NULL UNIQUE REFERENCES posts(key),
          created_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS library_visits (
          id TEXT PRIMARY KEY, lower_seq INTEGER NOT NULL, upper_seq INTEGER NOT NULL,
          created_at REAL NOT NULL);
        DROP TRIGGER IF EXISTS record_first_classification;
        CREATE TRIGGER record_first_classification AFTER UPDATE ON posts
        WHEN NEW.category!='' AND NEW.organized_hash=NEW.content_hash AND NEW.organize_error=''
          AND NOT EXISTS (SELECT 1 FROM classification_events WHERE post_key=NEW.key)
        BEGIN
          INSERT INTO classification_events(post_key,created_at)
          VALUES (NEW.key,CAST(strftime('%s','now') AS REAL));
        END;
        INSERT OR IGNORE INTO classification_events(post_key,created_at)
        SELECT key,first_seen FROM posts
        WHERE category!='' AND organized_hash=content_hash AND organize_error='';
        INSERT OR IGNORE INTO meta(key,value)
        SELECT 'visit_seen_seq',CAST(COALESCE(MAX(seq),0) AS TEXT) FROM classification_events;
        COMMIT;
        """)
        for row in c.execute('SELECT p.* FROM posts p LEFT JOIN post_documents d ON d.post_key=p.key WHERE d.post_key IS NULL OR d.content_hash!=p.content_hash').fetchall():
            documents.register(c,row['key'],row['content_hash'],documents.build(row))
        c.execute("UPDATE meta SET value='' WHERE key='x_metrics_active'")
        c.execute("UPDATE jobs SET status='interrupted',detail='服务重启，任务已中断；可手动重试',finished=? WHERE status='running'", (time.time(),))


def meta(key, default=''):
    with db() as c:
        row = c.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return row[0] if row else default


def putmeta(c, key, value):
    c.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, str(value)))

def setmeta(key, value):
    with db() as c:
        putmeta(c, key, value)


def index(c, key):
    p = c.execute('SELECT * FROM posts WHERE key=?', (key,)).fetchone()
    c.execute('DELETE FROM search WHERE key=?', (key,))
    c.execute('INSERT INTO search VALUES (?,?)', (key, '\n'.join(p[k] or '' for k in ('text','author','quoted','summary','tags','vision'))))


def save(c, post, activity):
    key = post['platform'] + ':' + post['id']
    raw = dumps(post['raw'])
    content = dumps({k: post[k] for k in ('text','quoted','media','author')})
    digest = hashlib.sha256(content.encode()).hexdigest()
    now = time.time()
    prev = c.execute('SELECT content_hash FROM posts WHERE key=?', (key,)).fetchone()
    status = 'new' if prev is None else ('unchanged' if prev[0] == digest else 'updated')
    c.execute('''INSERT INTO posts
      (key,platform,external_id,author,text,url,created_at,quoted,media,raw,content_hash,first_seen,last_seen)
      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET
      author=excluded.author,text=excluded.text,url=excluded.url,created_at=excluded.created_at,
      quoted=excluded.quoted,media=excluded.media,raw=excluded.raw,
      content_hash=excluded.content_hash,last_seen=excluded.last_seen''',
      (key,post['platform'],post['id'],post['author'],post['text'],post['url'],post.get('created_at'),
       dumps(post['quoted']),dumps(post['media']),raw,digest,now,now))
    if status == 'updated':
        c.execute("UPDATE posts SET organize_error='',vision_error='' WHERE key=?", (key,))
    c.execute('INSERT OR IGNORE INTO originals VALUES (?,?,?,?)',
              (key,hashlib.sha256(raw.encode()).hexdigest(),raw,now))
    c.execute('INSERT OR IGNORE INTO activities VALUES (?,?,?,?,?,?)',
              (post['platform'],activity['account'],activity['kind'],activity['event_id'],key,activity.get('target_id')))
    documents.register(c,key,digest,documents.build(post))
    index(c, key)
    return status


def search(q='',kind='',limit=50,offset=0,category='',**options):
    from .library import search as query
    return query(q,kind,limit,offset,category,**options)
