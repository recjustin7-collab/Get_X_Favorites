from app import first_run
import asyncio
import json
import time
import httpx
import pytest
from fastapi.testclient import TestClient
from app import store
from app.main import app
from app.sources import XSource, Blocked, ingest_page
from app.organize import organize

TOKEN='local-test-access-token-long-enough'


@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.setenv('DATA_DIR',str(tmp_path))
    monkeypatch.setenv('APP_ACCESS_TOKEN',TOKEN)
    for key in ('X_USER_ACCESS_TOKEN','DEEPSEEK_API_KEY','ZHIPU_API_KEY','ENABLE_VISION'):
        monkeypatch.delenv(key,raising=False)
    store.init()


def page(posts):
    return {'data':posts,'includes':{'users':[{'id':'1','username':'alice'}]}}


def tweet(id='10',text='知识库全文搜索'):
    return {'id':id,'text':text,'author_id':'1'}


def test_relations_duplicates_originals_search():
    p=page([tweet()])
    ingest_page(p,'bookmarks','1')
    ingest_page(p,'bookmarks','1')
    ingest_page(page([{**tweet('11'),'referenced_posts':[{'id':'10','type':'retweeted'}]},
                      {**tweet('12'),'referenced_tweets':[{'id':'10','type':'quoted'}]}]),'timeline','1')
    assert store.search()['total']==3
    assert store.search('全文')['total']==3
    assert store.search(kind='repost')['total']==1
    assert store.search(kind='quote')['items'][0]['quoted'][0]['available'] is False
    with store.db() as c:
        assert c.execute('SELECT count(*) FROM activities').fetchone()[0]==3
        assert c.execute('SELECT count(*) FROM originals').fetchone()[0]==3
    ingest_page(page([tweet(text='更新原文')]),'bookmarks','1')
    with store.db() as c:
        assert c.execute('SELECT count(*) FROM originals').fetchone()[0]==4
    assert store.search('更新原文')['total']==1
    assert store.search('" OR %')['total']==0


def test_import_transaction_rollback():
    with pytest.raises(KeyError):
        ingest_page(page([tweet(),{'text':'invalid'}]),'bookmarks','1')
    assert store.search()['total']==0


def test_long_text_and_quoted_includes():
    body=page([{**tweet(),'note_post':{'text':'长文本 &amp; https://t.co/a','entities':{'urls':[{'url':'https://t.co/a','expanded_url':'https://example.org'}]}},
                'referenced_posts':[{'id':'9','type':'quoted'}]}])
    body['includes']['posts']=[tweet('9','被引用的原文')]
    ingest_page(body,'bookmarks','1')
    assert store.search('被引用')['total']==1
    assert store.search()['items'][0]['text']=='长文本 & https://example.org'


def test_x_pagination_incremental(monkeypatch):
    monkeypatch.setenv('X_USER_ACCESS_TOKEN','mock-only')
    calls=[]
    def handler(r):
        calls.append(r)
        if r.url.path.endswith('/me'): return httpx.Response(200,json={'data':{'id':'1'}})
        if r.url.path.endswith('/bookmarks'): return httpx.Response(200,json=page([tweet('8')]))
        if not r.url.params.get('pagination_token'):
            return httpx.Response(200,json={**page([tweet('20')]),'meta':{'next_token':'second'}})
        return httpx.Response(200,json=page([{**tweet('19'),'referenced_posts':[{'type':'retweeted','id':'8'}]}]))
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),base_url='https://api.x.com') as c:
            await XSource(c).collect()
            await XSource(c).collect()
    asyncio.run(go())
    assert store.meta('x:1:timeline:since')=='20'
    assert any(r.url.params.get('since_id')=='20' for r in calls)
    assert all('since_id' not in r.url.params for r in calls if r.url.path.endswith('/bookmarks'))
    assert store.search()['total']==2  # ordinary own posts excluded


@pytest.mark.parametrize('code',[401,403,429])
def test_restrictions_no_checkpoint_advance(code,monkeypatch):
    monkeypatch.setenv('X_USER_ACCESS_TOKEN','mock-only')
    store.setmeta('x:1:timeline:since','5')
    calls=[]
    def handler(r):
        calls.append(r)
        if r.url.path.endswith('/me'): return httpx.Response(200,json={'data':{'id':'1'}})
        if r.url.path.endswith('/bookmarks'): return httpx.Response(200,json=page([]))
        if not r.url.params.get('pagination_token'):
            return httpx.Response(200,json={**page([tweet('20')]),'meta':{'next_token':'blocked'}})
        return httpx.Response(code,json={'error':'do not expose this body'})
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),base_url='https://api.x.com') as c:
            with pytest.raises(Blocked,match=str(code)):
                await XSource(c).collect()
    asyncio.run(go())
    assert store.meta('x:1:timeline:since')=='5'
    assert len(calls)==4  # no retries


def test_partial_error_no_data_loss_checkpoint():
    with pytest.raises(Blocked):
        ingest_page({'data':[tweet()],'errors':[{'detail':'unavailable'}]},'bookmarks','1')
    assert store.search()['total']==0


def test_no_credentials_and_paused():
    with pytest.raises(Blocked,match='缺少'):
        asyncio.run(XSource().collect())
    store.setmeta('x_paused','人工检查')
    with pytest.raises(Blocked,match='人工检查'):
        asyncio.run(XSource().collect())


def test_ai_idempotent_and_invalid_response(monkeypatch):
    ingest_page(page([tweet()]),'bookmarks','1')
    asyncio.run(organize())
    assert store.search()['items'][0]['organizer']=='local-excerpt'
    monkeypatch.setenv('DEEPSEEK_API_KEY','mock-key-do-not-leak')
    requests=[]
    def handler(r):
        requests.append(json.loads(r.content))
        return httpx.Response(200,json={'choices':[{'message':{'content':'{"summary":"可搜索的摘要","tags":["效率"]}'}}]})
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            assert (await organize(False,c))['organized']==0
            assert (await organize(True,c))['organized']==1
    asyncio.run(go())
    assert len(requests)==1
    assert store.search('效率')['total']==1
    async def bad():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,json={'choices':[{'message':{'content':' '}}]}))) as c:
            # 单条无效响应不再中断整批：记录 organize_error 并继续，不抛出。
            r = await organize(True,c)
            assert r['failed']==1 and r['organized']==0
    asyncio.run(bad())
    assert store.search()['items'][0]['summary']=='可搜索的摘要'
    assert store.search()['items'][0]['organize_error']


def test_ui_api_auth_import_and_background_pause():
    auth={'Authorization':'Bearer '+TOKEN}
    with TestClient(app,base_url='http://127.0.0.1:8088') as client:
        assert client.get('/').status_code==200
        assert client.get('/api/posts').status_code==428
        first_run.create(dict(deepseek_key='fixture-ai',x_client_id='fixture-id',x_client_secret='fixture-secret'))
        assert client.get('/api/posts',headers={**auth,'Sec-Fetch-Site':'cross-site'}).status_code==403
        assert client.post('/api/import',headers=auth,json={'source':'bookmarks','account':'1','page':page([tweet()])}).status_code==200
        assert client.get('/api/posts',headers=auth).json()['total']==1
        assert client.post('/api/import',headers=auth,json={'source':'bookmarks','account':'1','page':page([tweet('12'),{}])}).status_code==422
        assert client.get('/api/posts',headers=auth).json()['total']==1
        assert client.post('/api/jobs',headers=auth,json={'mode':'collect'}).status_code==202
        for _ in range(30):
            state=client.get('/api/status',headers=auth).json()
            if state['jobs'] and not state['running']: break
            time.sleep(.01)
        assert state['jobs'][0]['status']=='paused'
        assert '缺少' in state['paused']
        assert client.post('/api/resume',headers=auth).status_code==200
        assert client.get('/api/status',headers=auth).json()['paused']==''
        assert client.get('/api/status',headers=auth).json()['interval_hours']==24
        assert len(client.get('/api/export',headers=auth).json()['originals'])==1


def test_vision_payload_and_text_pipeline(monkeypatch):
    for key,value in [('DEEPSEEK_API_KEY','mock-text'),('ZHIPU_API_KEY','mock-vision'),('ZHIPU_VISION_MODEL','test-model'),('ENABLE_VISION','true')]:
        monkeypatch.setenv(key,value)
    p=page([{**tweet(),'attachments':{'media_keys':['m','bad']}}])
    p['includes']['media']=[{'media_key':'m','type':'photo','url':'https://pbs.twimg.com/media/sample.jpg'},
                            {'media_key':'bad','type':'photo','url':'http://127.0.0.1/private'}]
    ingest_page(p,'bookmarks','1')
    calls=[]
    def handler(r):
        calls.append(json.loads(r.content))
        result='识别到 Docker 示意图' if 'bigmodel' in r.url.host else '{"summary":"图片与原文摘要","tags":["Docker"]}'
        return httpx.Response(200,json={'choices':[{'message':{'content':result}}]})
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            await organize(client=c)
    asyncio.run(go())
    assert len(calls)==2
    assert len(calls[0]['messages'][0]['content'])==2
    assert '识别到 Docker 示意图' in calls[1]['messages'][1]['content']
    assert store.search('示意图')['total']==1


def test_interrupted_job_and_persistent_next_run():
    store.setmeta('next_run','123456789')
    with store.db() as c:
        c.execute("INSERT INTO jobs(mode,status,started) VALUES ('collect','running',?)",(time.time(),))
    store.init()
    assert store.meta('next_run')=='123456789'
    with store.db() as c:
        assert c.execute('SELECT status FROM jobs').fetchone()[0]=='interrupted'


def test_repeated_cursor(monkeypatch):
    monkeypatch.setenv('X_USER_ACCESS_TOKEN','mock-only')
    def handler(r):
        if r.url.path.endswith('/me'): return httpx.Response(200,json={'data':{'id':'1'}})
        return httpx.Response(200,json={**page([tweet()]),'meta':{'next_token':'same'}})
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),base_url='https://api.x.com') as c:
            with pytest.raises(Blocked,match='重复'):
                await XSource(c).collect()
    asyncio.run(go())
    assert store.meta('x:1:timeline:since')==''


def test_due_schedule_runs_once_then_pauses():
    first_run.create(dict(deepseek_key='fixture-ai',x_client_id='fixture-id',x_client_secret='fixture-secret'))
    store.setmeta('next_run',time.time()-1)
    with TestClient(app,base_url='http://127.0.0.1:8088') as client:
        auth={'Authorization':'Bearer '+TOKEN}
        for _ in range(30):
            s=client.get('/api/status',headers=auth).json()
            if s['paused']: break
            time.sleep(.01)
        assert '缺少' in s['paused']
        assert len(s['jobs'])==1
        assert float(s['next_run'])>time.time()
