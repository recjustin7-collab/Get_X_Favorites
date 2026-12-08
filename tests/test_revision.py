"""Regression tests use temporary SQLite and mock transports; no paid services."""
import asyncio
import json
from collections import Counter
import httpx
import pytest
from app import store, xoauth
from app.sources import XSource, Blocked, RequestLimit, daily_requests_used, ingest_page_stats
from app.backfill import backfill
from app.organize import organize
from test_backfill import isolated, bundle, tweet, page, client_of


def test_force_snapshot_crosses_batches_once(monkeypatch):
    import app.organize as module
    ingest_page_stats(page([tweet(str(i)) for i in range(125)]),'bookmarks','1')
    calls = []
    async def fake(client, text, vision, post): calls.append(post['key'])
    monkeypatch.setattr(module, '_organize_one', fake)
    monkeypatch.setenv('ORGANIZE_MAX_PER_RUN','0')
    result = asyncio.run(organize(True, object()))
    assert result['organized']==125
    assert len(calls)==len(set(calls))==125


def test_force_cap_and_cooperative_stop(monkeypatch):
    import app.organize as module
    ingest_page_stats(page([tweet(str(i)) for i in range(70)]),'bookmarks','1')
    async def fake(*args): pass
    monkeypatch.setattr(module,'_organize_one',fake)
    monkeypatch.setenv('ORGANIZE_MAX_PER_RUN','55')
    assert asyncio.run(organize(True,object()))['organized']==55
    async def stopping(*args): store.setmeta('stop_requested','1')
    monkeypatch.setattr(module,'_organize_one',stopping)
    result=asyncio.run(organize(True,object()))
    assert result['organized']==1 and result['stopped']


def test_retry_failed_does_not_repeat_success(monkeypatch):
    ingest_page_stats(page([tweet('1'),tweet('2')]),'bookmarks','1')
    with store.db() as c:
        c.execute("UPDATE posts SET organize_error='bad' WHERE key='x:1'")
        c.execute("UPDATE posts SET organized_hash=content_hash WHERE key='x:2'")
    r=asyncio.run(organize(client=object(),retry_failed=True))
    assert r['organized']==1
    assert all(not p['organize_error'] for p in store.search()['items'])


def test_new_content_clears_previous_failure():
    ingest_page_stats(page([tweet('1')]),'bookmarks','1')
    with store.db() as c:c.execute("UPDATE posts SET organize_error='old',vision_error='old'")
    ingest_page_stats(page([tweet('1',text='changed')]),'bookmarks','1')
    p=store.search()['items'][0]
    assert p['organize_error']==p['vision_error']==''


def test_partial_page_cap_resume_without_rebuy(monkeypatch):
    monkeypatch.setenv('BACKFILL_ENABLED','true')
    xoauth.write_state(bundle()); paths=[]
    def handler(r):
        paths.append(r.url.path)
        return httpx.Response(200,json={'data':{'id':'1'}} if r.url.path.endswith('/me') else page([tweet(str(i)) for i in range(15)]))
    async def go():
        async with client_of(handler) as c:return await backfill(c,limits={'max_posts':10})
    first=asyncio.run(go())
    assert first['new']==10 and first['stopped_reason']=='post_cap'
    assert store.meta('bf:1:bookmarks:pending')
    second=asyncio.run(go())
    assert second['new']==5 and second['sources']['bookmarks']['done']
    assert paths.count('/2/users/1/bookmarks')==1
    assert store.search()['total']==15


def test_buffer_and_checkpoint_rollback_together(monkeypatch):
    monkeypatch.setenv('BACKFILL_ENABLED','true');xoauth.write_state(bundle())
    calls=[]
    def handler(r):
        calls.append(r.url.path)
        return httpx.Response(200,json={'data':{'id':'1'}} if r.url.path.endswith('/me') else page([tweet('1'),tweet('2')], 'next'))
    real=store.save
    def broken(c,p,a):
        if p['id']=='2': raise RuntimeError('simulated interruption')
        return real(c,p,a)
    monkeypatch.setattr(store,'save',broken)
    async def go():
        async with client_of(handler) as c:return await backfill(c,limits={'max_requests':2})
    with pytest.raises(RuntimeError):asyncio.run(go())
    assert store.search()['total']==0
    assert store.meta('bf:1:bookmarks:cursor')==''
    assert len(json.loads(store.meta('bf:1:bookmarks:pending'))['data'])==2
    monkeypatch.setattr(store,'save',real)
    # Request cap is reached by /me plus buffered processing? Explicit page cap stops further requests.
    monkeypatch.setenv('BACKFILL_MAX_PAGES','0')
    result=asyncio.run(go())
    assert result['new']==2 and store.meta('bf:1:bookmarks:cursor')=='next'
    assert calls.count('/2/users/1/bookmarks')==1


def test_daily_exhausted_does_not_even_call_me(monkeypatch):
    monkeypatch.setenv('BACKFILL_ENABLED','true');monkeypatch.setenv('BACKFILL_DAILY_MAX_REQUESTS','1')
    xoauth.write_state(bundle());calls=[]
    def handler(r):
        calls.append(r.url.path);return httpx.Response(200,json={'data':{'id':'1'}})
    async def go():
        async with client_of(handler) as c:return await backfill(c)
    asyncio.run(go());result=asyncio.run(go())
    assert len(calls)==1 and result['requests']==0


def test_failed_x_attempt_counts_and_shared_daily_cap(monkeypatch):
    monkeypatch.setenv('X_DAILY_MAX_REQUESTS','1')
    async def go():
        async with client_of(lambda r:httpx.Response(429)) as c:
            with pytest.raises(Blocked):await XSource().get(c,'/2/users/me')
            with pytest.raises(RequestLimit):await XSource().get(c,'/2/users/me')
    asyncio.run(go());assert daily_requests_used()==1


def test_visual_failure_visible_and_visual_only_retry(monkeypatch):
    import app.organize as module
    monkeypatch.setenv('DEEPSEEK_API_KEY','mock');monkeypatch.setenv('ZHIPU_API_KEY','mock')
    monkeypatch.setenv('ENABLE_VISION','true');monkeypatch.setenv('ZHIPU_VISION_MODEL','mock')
    body=page([tweet('1',attachments={'media_keys':['m']})])
    body['includes']['media']=[{'media_key':'m','type':'photo','url':'https://pbs.twimg.com/a.jpg'}]
    ingest_page_stats(body,'bookmarks','1');calls=[]
    async def fake(client,base,key,model,messages,structured=False):
        calls.append(model)
        if model=='mock': raise RuntimeError('AI 服务 HTTP 403')
        return '{"summary":"文字摘要","tags":[]}'
    monkeypatch.setattr(module,'chat',fake)
    asyncio.run(organize(client=object()))
    p=store.search()['items'][0]
    assert p['summary']=='文字摘要' and p['vision_error'] and p['organized_hash']==p['content_hash']
    calls.clear()
    async def success(*args,**kw): calls.append(args[3]);return '图片文字'
    monkeypatch.setattr(module,'chat',success)
    result=asyncio.run(organize(client=object(),vision_only=True))
    p=store.search()['items'][0]
    assert result['organized']==1 and calls==['mock']
    assert p['vision']=='图片文字' and p['vision_error']=='' and p['organized_hash']==''


def test_confirmed_category_in_prompt(monkeypatch):
    monkeypatch.setenv('DEEPSEEK_API_KEY','mock');store.setmeta('weekly_taxonomy','{"topics":["摄影"],"preferred_tags":[]}')
    ingest_page_stats(page([tweet()]),'bookmarks','1')
    def handler(r):
        assert '摄影' in json.loads(r.content)['messages'][1]['content']
        return httpx.Response(200,json={'choices':[{'message':{'content':'{"summary":"s","category":"摄影","tags":[]}'}}]})
    async def go():
        async with client_of(handler) as c:return await organize(client=c)
    asyncio.run(go());assert store.search()['items'][0]['category']=='摄影'


def test_pagination_and_category_over_100():
    ingest_page_stats(page([tweet(str(i)) for i in range(135)]),'bookmarks','1')
    a=store.search(limit=100)['items'];b=store.search(limit=100,offset=100)['items']
    assert len(a)==100 and len(b)==35
    assert len({p['key'] for p in a+b})==135
    with store.db() as c:c.execute("UPDATE posts SET category='摄影' WHERE key='x:0'")
    assert store.search(category='摄影')['total']==1


def test_force_continues_saved_scope_next_job(monkeypatch):
    import app.organize as module
    ingest_page_stats(page([tweet(str(i)) for i in range(72)]),'bookmarks','1')
    monkeypatch.setenv('ORGANIZE_MAX_PER_RUN','55');calls=[]
    async def fake(client,text,vision,post):calls.append(post['key'])
    monkeypatch.setattr(module,'_organize_one',fake)
    first=asyncio.run(organize(True,object()))
    second=asyncio.run(organize(True,object()))
    assert first['organized']==55 and first['queued']==17
    assert second['organized']==17 and second['queued']==0
    assert len(calls)==len(set(calls))==72


def test_transient_visual_retry_is_bounded(monkeypatch):
    import app.organize as module
    attempts=[]
    async def fail(*args,**kwargs):
        attempts.append(1);raise RuntimeError('AI 服务 HTTP 429')
    async def no_wait(*args):pass
    monkeypatch.setattr(module,'chat',fail);monkeypatch.setattr(module.asyncio,'sleep',no_wait)
    with pytest.raises(RuntimeError):asyncio.run(module.vision_chat())
    assert len(attempts)==3


def test_selected_timeline_import_has_both_relation_types(monkeypatch):
    monkeypatch.setenv('BACKFILL_ENABLED','true');xoauth.write_state(bundle());paths=[]
    def handler(r):
        paths.append(r.url.path)
        if r.url.path.endswith('/me'):return httpx.Response(200,json={'data':{'id':'1'}})
        return httpx.Response(200,json=page([
            tweet('1',referenced_posts=[{'type':'retweeted','id':'9'}]),
            tweet('2',referenced_posts=[{'type':'quoted','id':'8'}]),tweet('3')]))
    async def go():
        async with client_of(handler) as c:return await backfill(c,sources=['timeline'])
    result=asyncio.run(go())
    assert result['new']==2 and result['skipped']==1
    assert not any(p.endswith('/bookmarks') for p in paths)
    assert store.search(kind='repost')['total']==store.search(kind='quote')['total']==1


def test_history_import_obeys_access_pause_without_network(monkeypatch):
    monkeypatch.setenv('BACKFILL_ENABLED','true')
    store.setmeta('x_paused','X HTTP 429')
    def fail(r):raise AssertionError('must not access X while paused')
    async def go():
        async with client_of(fail) as c:return await backfill(c)
    result=asyncio.run(go())
    assert result['enabled'] is False and '暂停' in result['detail']
    assert store.meta('x_paused')=='X HTTP 429'
