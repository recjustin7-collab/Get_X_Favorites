import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import first_run, review, store, topic_model
from app.sources import ingest_page


@pytest.fixture(autouse=True)
def data(tmp_path, monkeypatch):
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('DEEPSEEK_API_KEY','test-only')
    monkeypatch.delenv('WEEKLY_TAG_MAX_POSTS', raising=False)
    store.init()


def seed(words, count=10):
    ingest_page({'data':[{'id':str(i+1),'text':f'{words} {i}'} for i in range(count)]},'bookmarks','test')
    with store.db() as c:
        c.execute("UPDATE posts SET category='旧主题',tags='[\"旧标签\"]',summary='原摘要'")
        for row in c.execute('SELECT key FROM posts').fetchall():
            store.index(c,row['key'])


def fake(monkeypatch, topic, keyword, fail=False):
    calls=[]
    async def simulate(client,base,key,model,messages,structured,max_tokens,usage,nonthinking):
        usage['requests']+=1
        usage['reported_requests']+=1
        usage['prompt_tokens']+=20
        usage['completion_tokens']+=5
        data = json.loads(messages[1]['content'])
        calls.append(data)
        if 'sample' in data:
            assert topic in data['sample'][0]['excerpt']
            assert messages[0]['content'] == topic_model.prompt('weekly_topics')
            return json.dumps({'topics':[topic], 'preferred_tags':[keyword]})
        assert messages[0]['content'] == topic_model.prompt('weekly_tags')
        if fail and len(calls)>=3:
            return '{"items":[]}'
        return json.dumps({'items':[{'id':p['id'],'topic':topic,'tags':[keyword,keyword.upper()]} for p in data['items']]})
    monkeypatch.setattr(review,'chat',simulate)
    return calls


@pytest.mark.parametrize('topic,tag',[('旅行摄影','RAW'),('肉鸡营养','NDF')])
def test_different_libraries_retag_all_and_keep_summary(monkeypatch,topic,tag):
    seed(topic)
    calls=fake(monkeypatch,topic,tag)
    before=store.search()['items'][0]
    from app import library
    library.update(before['key'], {'note':'不应被改', 'pinned':True})
    result=asyncio.run(review.retag_weekly(client=object()))
    assert (result['reviewed'],result['changed'],len(calls))==(10,10,3)
    assert topic_model.taxonomy()['topics']==[topic]
    assert store.search(category=topic,tag=tag)['total']==10
    after=next(x for x in store.search()['items'] if x['key']==before['key'])
    assert after['summary']==before['summary'] and after['text']==before['text']
    assert after['preferences']['note']=='不应被改' and after['preferences']['pinned']
    assert '未调用 AI' in asyncio.run(review.retag_weekly(client=object()))['detail']
    assert len(calls)==3


def test_late_error_never_overwrites_earlier_batches(monkeypatch):
    seed('纪实摄影')
    calls=fake(monkeypatch,'纪实摄影','相机',fail=True)
    with pytest.raises(RuntimeError,match='本轮未写入'):
        asyncio.run(review.retag_weekly(client=object()))
    assert len(calls)==3 and store.search(category='旧主题',tag='旧标签')['total']==10
    assert not store.meta('weekly_taxonomy') and not store.meta('weekly_tag_fingerprint')


def test_batch_limit_processes_part_and_resumes_without_another_survey(monkeypatch):
    seed('四川徒步')
    calls=fake(monkeypatch,'四川徒步','徒步')
    monkeypatch.setenv('WEEKLY_TAG_MAX_POSTS','5')
    first=asyncio.run(review.retag_weekly(client=object()))
    assert first['remaining']==5 and first['reviewed']==5
    assert store.search(category='旧主题',tag='旧标签')['total']==5
    second=asyncio.run(review.retag_weekly(client=object()))
    assert second['remaining']==0 and second['reviewed']==5
    assert sum('sample' in call for call in calls)==1
    assert store.search(category='四川徒步')['total']==10


def test_stop_preserves_old_tags(monkeypatch):
    seed('四川徒步')
    calls=fake(monkeypatch,'四川徒步','徒步')
    store.setmeta('stop_requested','1')
    with pytest.raises(review.RetagStopped):
        asyncio.run(review.retag_weekly(client=object()))
    assert not calls and store.search(category='旧主题',tag='旧标签')['total']==10


def test_weekly_timer_runs_without_x_and_prompts_are_exact(monkeypatch):
    from app.main import app
    seed('水下摄影',2)
    fake(monkeypatch,'水下摄影','防水壳')
    first_run.create(dict(deepseek_key='fixture',x_client_id='fixture',x_client_secret='fixture'))
    store.setmeta('x_paused','测试：X 暂停')
    store.setmeta('next_review',str(time.time()-5))
    with TestClient(app,base_url='http://127.0.0.1:8088') as client:
        for _ in range(50):
            status=client.get('/api/status').json()
            if status['review'].get('reviewed')==2:break
            time.sleep(.01)
        assert status['paused'] and status['review']['topics']==['水下摄影']
        assert float(status['next_review'])>time.time()
        assert status['review']['usage']['prompt_tokens']==40
        assert client.get('/api/review/prompts').json()['weekly_tags']==topic_model.prompt('weekly_tags')
        assert client.get('/api/posts?tag=防水壳').json()['total']==2


def test_daily_summary_does_not_replace_weekly_tags(monkeypatch):
    from app import organize
    seed('英文口播',1)
    fake(monkeypatch,'英文口播','故事开场')
    asyncio.run(review.retag_weekly(client=object()))
    async def summarize(*a,**kw):
        return '{"summary":"更新独立摘要","category":null,"tags":["不应覆盖"]}'
    monkeypatch.setattr(organize,'chat',summarize)
    asyncio.run(organize.organize(client=object(),force=True))
    item=store.search()['items'][0]
    assert item['summary']=='更新独立摘要'
    assert item['category']=='英文口播' and store.search(tag='故事开场')['total']==1


def test_new_post_retags_only_that_post(monkeypatch):
    seed('数码摄影')
    calls=fake(monkeypatch,'数码摄影','光圈')
    asyncio.run(review.retag_weekly(client=object()))
    calls.clear()
    ingest_page({'data':[{'id':'77','text':'数码摄影，新入库'}]},'bookmarks','test')
    result=asyncio.run(review.retag_weekly(client=object()))
    assert result['reviewed']==1
    assert len(calls)==2 and len(calls[1]['items'])==1
    assert '新入库' in calls[1]['items'][0]['excerpt']
    assert store.search(tag='光圈')['total']==11


def test_disable_pending_weekly_does_not_block_manual(monkeypatch):
    from app.main import app
    seed('语音合成',2)
    calls=fake(monkeypatch,'语音合成','合成')
    first_run.create(dict(deepseek_key='fixture',x_client_id='fixture',x_client_secret='fixture'))
    store.setmeta('weekly_tag_enabled','0')
    store.setmeta('next_review',str(time.time()-5))
    with TestClient(app,base_url='http://127.0.0.1:8088') as client:
        assert client.get('/api/status').json()['weekly_enabled'] is False
        assert not calls
        assert client.patch('/api/review/settings',json={'enabled':True},headers={'Origin':'http://evil.example'}).status_code==403
        assert client.post('/api/jobs',json={'mode':'review'}).status_code==202
        for _ in range(50):
            status=client.get('/api/status').json()
            if status['review'].get('reviewed')==2:break
            time.sleep(.01)
        assert status['review']['reviewed']==2 and calls
        assert client.patch('/api/review/settings',json={'enabled':True}).json()=={'enabled':True}


def test_confirmed_topic_merge_moves_old_posts_without_retagging(monkeypatch):
    seed('纪录片摄像',2)
    calls=fake(monkeypatch,'纪录片摄像','机位')
    asyncio.run(review.retag_weekly(client=object()))
    ingest_page({'data':[{'id':'77','text':'纪录片拍摄，新入库'}]},'bookmarks','test')
    stages=[]
    async def merge(client,key,template,payload,usage):
        stages.append((template,payload))
        if template=='weekly_topics':
            return {'topics':['纪录片拍摄'],'preferred_tags':['机位'],'redirects':{'纪录片摄像':'纪录片拍摄'}}
        return {'items':[{'id':i['id'],'topic':'纪录片拍摄','tags':['脚架']} for i in payload['items']]}
    monkeypatch.setattr(review,'ask',merge)
    result=asyncio.run(review.retag_weekly(client=object()))
    assert result['moved']==2 and len(stages[1][1]['items'])==1
    assert store.search(category='纪录片拍摄',tag='机位')['total']==2
    assert store.search(category='纪录片拍摄',tag='脚架')['total']==1


def test_real_response_shape_counts_only_reported_usage():
    import httpx
    from app.organize import chat
    def handler(request):
        payload=json.loads(request.content)
        assert payload['thinking']=={'type':'disabled'}
        response={'choices':[{'message':{'content':'{}'}}]}
        if payload['messages'][0]['content']=='with usage':
            response['usage']={'prompt_tokens':17,'completion_tokens':9}
        return httpx.Response(200,json=response)
    async def run():
        usage=review.usage_totals()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            for marker in ('with usage','missing'):
                await chat(c,'https://api.deepseek.com','fixture','deepseek-flash',[{'role':'system','content':marker}],True,usage=usage,nonthinking=True)
        return usage
    assert asyncio.run(run())==dict(requests=2,reported_requests=1,prompt_tokens=17,completion_tokens=9)
