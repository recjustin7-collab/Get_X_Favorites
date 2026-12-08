from app import first_run
import asyncio
import datetime
import httpx
import pytest
from fastapi.testclient import TestClient
from app import store,library,metering
from app.main import app
from app.sources import ingest_page_stats,XSource
from test_backfill import isolated,tweet,page


def seed():
    data=page([tweet('1','Docker 学习笔记'),tweet('2','Docker 投资资料'),tweet('3','学习英语')])
    data['data'][0]['created_at']='2026-12-01T15:00:00Z'
    data['data'][1]['created_at']='2026-12-05T15:00:00Z'
    ingest_page_stats(data,'bookmarks','1')
    with store.db() as c:
        c.execute("UPDATE posts SET tags='[\"Docker\"]',category='AI与开发',organized_hash=content_hash WHERE key='x:1'")
        c.execute("UPDATE posts SET category='投资与理财',organized_hash=content_hash,organize_error='bad' WHERE key='x:2'")
        c.execute("INSERT INTO folders(name) VALUES ('待读')")
    return library.folders()[0]['id']


def test_personal_state_multi_filters_and_ai_does_not_overwrite():
    folder=seed()
    pref=library.update('x:1',{'note':'准备制作自己的家庭书架','pinned':True,'read':True,'later':True,'folders':[folder]})
    assert pref['note'] and pref['pinned'] and pref['read_at'] and pref['folders'][0]['name']=='待读'
    assert store.search('Docker 学习')['total']==1
    assert store.search('家庭 书架')['items'][0]['key']=='x:1'
    assert store.search(tag='docker',reading='read',folder=folder,pinned=True)['total']==1
    assert store.search(reading='unread')['total']==2
    assert store.search(reading='later')['total']==1
    assert store.search(failed=True)['items'][0]['key']=='x:2'
    assert store.search(after='2026-12-03',before='2026-12-05')['total']==1
    # Updating a source post leaves every personal preference intact.
    ingest_page_stats(page([tweet('1','Docker 更新内容')]),'bookmarks','1')
    p=store.search(folder=folder)['items'][0]
    assert p['preferences']['note']=='准备制作自己的家庭书架' and p['preferences']['pinned']
    library.update('x:1',{'read':False,'folders':[]})
    assert store.search(reading='read')['total']==0 and library.folders()[0]['count']==0


def test_new_window_filters_exact_items_without_marking_read():
    seed()
    with store.db() as c:seq=c.execute('SELECT max(seq) FROM classification_events').fetchone()[0]
    ingest_page_stats(page([tweet('4')]),'bookmarks','1')
    with store.db() as c:c.execute("UPDATE posts SET category='AI与开发',organized_hash=content_hash WHERE key='x:4'")
    result=store.search(category='AI与开发',new_since=seq)
    assert result['total']==1 and result['items'][0]['key']=='x:4'
    assert result['items'][0]['preferences']['read_at'] is None


def test_invalid_preferences_are_transactional():
    seed()
    with pytest.raises(ValueError):library.update('x:1',{'note':'must not save','folders':[999]})
    assert store.search('must not save')['total']==0
    with pytest.raises(KeyError):library.update('x:999',{'note':'missing'})


def test_preference_and_folder_api_auth_validation(monkeypatch):
    import os
    token=os.environ['APP_ACCESS_TOKEN']
    with TestClient(app,base_url='http://127.0.0.1:8088') as c:
        seed();headers={'Authorization':'Bearer '+token}
        path='/api/posts/x/1/preferences'
        assert c.patch(path,json={'note':'secret'}).status_code==428
        first_run.create(dict(deepseek_key='fixture-ai',x_client_id='fixture-id',x_client_secret='fixture-secret'))
        assert c.patch(path,json={'note':'个人想法','pinned':True},headers=headers).status_code==200
        assert c.get('/api/posts?q=个人想法',headers=headers).json()['total']==1
        assert c.get('/api/posts?after=invalid-date',headers=headers).status_code==422
        r=c.post('/api/folders',json={'name':' 新夹 '},headers=headers);assert r.status_code==200
        id=r.json()['id'];assert c.patch('/api/folders/'+str(id),json={'name':'重命名'},headers=headers).status_code==200
        assert c.patch('/api/folders/'+str(id),json={'name':'待读'},headers=headers).status_code==409


def test_request_resource_and_ingest_metrics_are_not_billing():
    metering.reset(1);store.setmeta('x_metrics_active','1')
    def handler(r):
        return httpx.Response(200,json=page([tweet('10'),tweet('11')]))
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),base_url='https://api.x.com') as c:
            body=await XSource().get(c,'/2/users/1/bookmarks')
            ingest_page_stats(body,'bookmarks','1');ingest_page_stats(body,'bookmarks','1')
    asyncio.run(go());m=metering.public()
    assert m['requests']==1 and m['posts']==2 and m['users']==1 and m['new']==2 and m['unchanged']==2
    assert m['estimated_usd'] is None
    store.setmeta('x_estimate_per_post','0.01')
    assert metering.public()['estimated_usd']==0.02


def test_dates_use_beijing_calendar_day():
    seed()
    with store.db() as c:c.execute("UPDATE posts SET created_at='2026-12-05T17:00:00Z' WHERE key='x:1'")
    assert store.search(after='2026-12-06',before='2026-12-06',tag='Docker')['total']==1
    assert store.search(before='2026-12-05',tag='Docker')['total']==0
