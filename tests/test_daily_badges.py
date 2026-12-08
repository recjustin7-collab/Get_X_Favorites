from app import first_run
import json
from app import store
from app.main import category_additions, begin_visit, Visit
from app.sources import ingest_page_stats
from test_backfill import isolated, tweet, page


def add(id,category='AI与开发'):
    ingest_page_stats(page([tweet(str(id))]),'bookmarks','1')
    with store.db() as c:
        c.execute("UPDATE posts SET category=?,organized_hash=content_hash WHERE key=?",(category,'x:'+str(id)))


def visit(number):return begin_visit(Visit(id=f'{number:032x}'))


def test_accumulates_between_visits_and_keeps_current_view():
    add(1);visit(1)
    add(2);add(3)  # first update
    add(4);add(5,'学习与职场')  # second update; must not replace earlier additions
    assert category_additions()['counts']=={'AI与开发':3,'学习与职场':1}
    current=visit(2)
    assert current['counts']=={'AI与开发':3,'学习与职场':1}
    assert category_additions()['counts']=={}  # next visit starts after this page opened
    assert category_additions(current['since'])['counts']==current['counts']
    assert visit(2)==current  # retried same-page request is idempotent
    add(6)
    assert category_additions()['counts']=={'AI与开发':1}
    assert category_additions(current['since'])['counts']=={'AI与开发':4,'学习与职场':1}
    assert visit(3)['counts']=={'AI与开发':1}
    assert visit(4)['counts']=={}


def test_polling_does_not_consume_and_reclassification_is_not_new():
    add(1);visit(1);add(2)
    for _ in range(3):assert category_additions()['counts']=={'AI与开发':1}
    with store.db() as c:c.execute("UPDATE posts SET category='学习与职场' WHERE key='x:2'")
    assert category_additions()['counts']=={'学习与职场':1}
    visit(2)
    with store.db() as c:c.execute("UPDATE posts SET category='AI与开发' WHERE key='x:2'")
    assert category_additions()['counts']=={}


def test_classification_must_succeed_and_restart_does_not_clear_unread():
    visit(1)
    ingest_page_stats(page([tweet('1')]),'bookmarks','1')
    with store.db() as c:c.execute("UPDATE posts SET category='AI与开发'")
    assert category_additions()['counts']=={}
    with store.db() as c:c.execute("UPDATE posts SET organized_hash=content_hash,organize_error='failed'")
    assert category_additions()['counts']=={}
    with store.db() as c:c.execute("UPDATE posts SET organize_error=''")
    assert category_additions()['counts']=={'AI与开发':1}
    store.init()
    assert category_additions()['counts']=={'AI与开发':1}


def test_upgrade_does_not_mark_existing_library_as_new():
    for n in range(49):add(n)
    with store.db() as c:c.execute("DELETE FROM meta WHERE key='visit_seen_seq'")
    store.init()
    assert category_additions()['counts']=={}
    add(50)
    assert category_additions()['counts']=={'AI与开发':1}


def test_visit_api_requires_auth_and_status_does_not_ack(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    token='visit-test-access-token-long-enough'
    monkeypatch.setenv('APP_ACCESS_TOKEN',token)
    with TestClient(app,base_url='http://127.0.0.1:8088') as c:
        visit(1);add(1)
        assert c.post('/api/visit',json={'id':'a'*32}).status_code==428
        first_run.create(dict(deepseek_key='fixture-ai',x_client_id='fixture-id',x_client_secret='fixture-secret'))
        headers={'Authorization':'Bearer '+token}
        for _ in range(2):assert c.get('/api/status',headers=headers).json()['category_additions']['counts']=={'AI与开发':1}
        r=c.post('/api/visit',json={'id':'a'*32},headers=headers)
        assert r.status_code==200 and r.json()['counts']=={'AI与开发':1}
        assert c.get('/api/status',headers=headers).json()['category_additions']['counts']=={}
        assert c.get('/api/status?visit_since=0',headers=headers).json()['category_additions']['counts']=={'AI与开发':1}


def test_daily_time_is_0530_beijing(monkeypatch):
    import datetime,time
    import app.main as main
    monkeypatch.setenv('SYNC_AT','05:30')
    target=datetime.datetime.fromtimestamp(main.next_run_at(),datetime.timezone(datetime.timedelta(hours=8)))
    assert (target.hour,target.minute)==(5,30) and target.timestamp()>time.time()


def test_mixed_bookmark_page_keeps_new_post_and_first_classification():
    add(1)
    visit(1)
    mixed = page([tweet('2'), tweet('1')])
    result = ingest_page_stats(mixed, 'bookmarks', '1')
    assert (result['new'], result['unchanged']) == (1, 1)
    assert store.search()['total'] == 2
    assert ingest_page_stats(mixed, 'bookmarks', '1')['unchanged'] == 2
    assert category_additions()['counts'] == {}
    with store.db() as c:
        c.execute("UPDATE posts SET category='AI与开发',organized_hash=content_hash WHERE key='x:2'")
        c.execute("UPDATE posts SET category='学习与职场' WHERE key='x:1'")
        assert [r[0] for r in c.execute('SELECT post_key FROM classification_events ORDER BY seq')] == ['x:1','x:2']
    assert category_additions()['counts'] == {'AI与开发': 1}


def test_legacy_classification_trigger_migration_preserves_events_and_visit():
    import sqlite3
    import pytest

    add(1)
    visit(1)
    with store.db() as c:
        old_events = [tuple(r) for r in c.execute('SELECT * FROM classification_events')]
        c.executescript('''
        DROP TRIGGER record_first_classification;
        CREATE TRIGGER record_first_classification AFTER UPDATE ON posts
        WHEN NEW.category!='' AND NEW.organized_hash=NEW.content_hash AND NEW.organize_error=''
        BEGIN
          INSERT OR IGNORE INTO classification_events(post_key,created_at) VALUES (NEW.key,1);
        END;
        ''')
    mixed = page([tweet('2'), tweet('1')])
    with pytest.raises(sqlite3.IntegrityError, match='classification_events.post_key'):
        ingest_page_stats(mixed, 'bookmarks', '1')
    assert store.search()['total'] == 1
    for _ in range(2):
        store.init()
    assert ingest_page_stats(mixed, 'bookmarks', '1')['new'] == 1
    ingest_page_stats(page([tweet('1', text='更新原文')]), 'bookmarks', '1')
    with store.db() as c:
        c.execute("UPDATE posts SET category='学习与职场',organized_hash=content_hash WHERE key='x:1'")
        assert [tuple(r) for r in c.execute('SELECT * FROM classification_events')] == old_events
    assert category_additions()['counts'] == {}
