import asyncio
import json
import time

import httpx
import pytest

from app import store, xoauth
from app.backfill import backfill, backfill_status, REASON_LABEL
from app.organize import organize
from app.sources import ingest_page_stats


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('APP_ACCESS_TOKEN', 'a-local-test-access-token-at-least-24')
    for key in ('X_USER_ACCESS_TOKEN', 'DEEPSEEK_API_KEY', 'ZHIPU_API_KEY', 'ENABLE_VISION',
                'BACKFILL_ENABLED', 'BACKFILL_MAX_PAGES', 'BACKFILL_MAX_REQUESTS',
                'BACKFILL_DAILY_MAX_REQUESTS', 'BACKFILL_MAX_POSTS', 'BACKFILL_TIMELINE_LIMIT',
                'BACKFILL_SOURCES', 'ORGANIZE_MAX_PER_RUN', 'X_FIELD_DIALECT'):
        monkeypatch.delenv(key, raising=False)
    store.init()


def bundle():
    return {'version': 1, 'client_id': 'test-client', 'client_secret': 'test-secret-private',
            'access_token': 'old-access-private', 'refresh_token': 'old-refresh-private',
            'scope': ' '.join(sorted(xoauth.SCOPES)), 'expires_at': time.time() + 7200,
            'updated_at': time.time()}


def tweet(id='10', text='正文', **kw):
    d = {'id': id, 'text': text, 'author_id': '1'}
    d.update(kw)
    return d


def page(posts, next_token=None):
    body = {'data': posts, 'includes': {'users': [{'id': '1', 'username': 'alice'}]}}
    if next_token is not None:
        body['meta'] = {'next_token': next_token}
    return body


def client_of(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url='https://api.x.com')


def test_ingest_page_stats_counters():
    body = page([tweet('10'), tweet('11')])
    s = ingest_page_stats(body, 'bookmarks', '1')
    assert s == {'scanned': 2, 'new': 2, 'updated': 0, 'unchanged': 0, 'skipped': 0}
    s = ingest_page_stats(body, 'bookmarks', '1')
    assert s == {'scanned': 2, 'new': 0, 'updated': 0, 'unchanged': 2, 'skipped': 0}
    s = ingest_page_stats(page([tweet('12'),
                                {'id': '13', 'text': 'rt', 'author_id': '1',
                                 'referenced_posts': [{'id': '10', 'type': 'retweeted'}]}]), 'timeline', '1')
    assert s['scanned'] == 2 and s['skipped'] == 1 and s['new'] == 1


def test_backfill_disabled_gate():
    result = asyncio.run(backfill())
    assert result['enabled'] is False
    assert '未启用' in result['detail']


def test_backfill_default_is_bookmarks_only(monkeypatch):
    monkeypatch.setenv('BACKFILL_ENABLED', 'true')
    xoauth.write_state(bundle())
    paths = []

    def handler(r):
        paths.append(r.url.path)
        if r.url.path.endswith('/me'):
            return httpx.Response(200, json={'data': {'id': '1'}})
        if r.url.path.endswith('/bookmarks'):
            return httpx.Response(200, json=page([tweet('10')]))
        return httpx.Response(200, json=page([]))

    async def go():
        async with client_of(handler) as c:
            return await backfill(c)

    r = asyncio.run(go())
    assert '/2/users/1/tweets' not in paths
    assert 'bookmarks' in r['sources']
    assert 'timeline' not in r['sources']


def test_backfill_bookmarks_end_and_resume(monkeypatch):
    monkeypatch.setenv('BACKFILL_ENABLED', 'true')
    xoauth.write_state(bundle())

    def handler(r):
        if r.url.path.endswith('/me'):
            return httpx.Response(200, json={'data': {'id': '1'}})
        if r.url.path.endswith('/bookmarks'):
            return httpx.Response(200, json=page([tweet('10'), tweet('11')]))
        if r.url.path.endswith('/tweets'):
            return httpx.Response(200, json=page([]))

    async def go():
        async with client_of(handler) as c:
            return await backfill(c)

    result = asyncio.run(go())
    assert result['sources']['bookmarks']['done'] is True
    assert result['sources']['bookmarks']['reason'] == 'end'
    assert result['new'] == 2
    assert store.meta('bf:1:bookmarks:done') == '1'
    # 再次运行：bookmarks 已 done，跳过，不重复入库
    result2 = asyncio.run(go())
    assert result2['new'] == 0
    assert store.search()['total'] == 2


def test_backfill_timeline_history_limit_sets_since(monkeypatch):
    monkeypatch.setenv('BACKFILL_ENABLED', 'true')
    monkeypatch.setenv('BACKFILL_TIMELINE_LIMIT', '2')
    monkeypatch.setenv('BACKFILL_SOURCES', 'bookmarks,timeline')
    xoauth.write_state(bundle())

    def handler(r):
        if r.url.path.endswith('/me'):
            return httpx.Response(200, json={'data': {'id': '1'}})
        if r.url.path.endswith('/bookmarks'):
            return httpx.Response(200, json=page([]))
        return httpx.Response(200, json=page([
            {**tweet('20', 'a'), 'referenced_posts': [{'id': '10', 'type': 'retweeted'}]},
            {**tweet('19', 'b'), 'referenced_posts': [{'id': '11', 'type': 'retweeted'}]},
        ]))

    async def go():
        async with client_of(handler) as c:
            return await backfill(c)

    result = asyncio.run(go())
    assert result['sources']['timeline']['reason'] == 'history_limit'
    assert store.meta('bf:1:timeline:done') == '1'
    # 完成后推进 since_id，避免日常同步重读历史
    assert store.meta('x:1:timeline:since') == '20'


def test_backfill_max_pages_resume(monkeypatch):
    monkeypatch.setenv('BACKFILL_ENABLED', 'true')
    monkeypatch.setenv('BACKFILL_MAX_PAGES', '1')
    xoauth.write_state(bundle())
    seen = {'pages': 0}

    def handler(r):
        if r.url.path.endswith('/me'):
            return httpx.Response(200, json={'data': {'id': '1'}})
        if r.url.path.endswith('/bookmarks'):
            seen['pages'] += 1
            if seen['pages'] == 1:
                return httpx.Response(200, json=page([tweet('10')], next_token='tok2'))
            return httpx.Response(200, json=page([tweet('11')]))
        if r.url.path.endswith('/tweets'):
            return httpx.Response(200, json=page([]))

    async def go():
        async with client_of(handler) as c:
            return await backfill(c)

    r1 = asyncio.run(go())
    assert r1['sources']['bookmarks']['reason'] == 'max_pages'
    assert r1['sources']['bookmarks']['done'] is False
    assert store.meta('bf:1:bookmarks:done') == ''
    assert store.meta('bf:1:bookmarks:cursor') == 'tok2'
    assert store.search()['total'] == 1
    # 续传：从 tok2 继续到结束
    r2 = asyncio.run(go())
    assert r2['sources']['bookmarks']['reason'] == 'end'
    assert store.meta('bf:1:bookmarks:done') == '1'
    assert store.search()['total'] == 2


def test_backfill_request_cap(monkeypatch):
    monkeypatch.setenv('BACKFILL_ENABLED', 'true')
    monkeypatch.setenv('BACKFILL_MAX_REQUESTS', '2')
    xoauth.write_state(bundle())
    paths = []

    def handler(r):
        paths.append(r.url.path)
        if r.url.path.endswith('/me'):
            return httpx.Response(200, json={'data': {'id': '1'}})
        if r.url.path.endswith('/bookmarks'):
            return httpx.Response(200, json=page([tweet('10')], next_token='tok2'))
        if r.url.path.endswith('/tweets'):
            return httpx.Response(200, json=page([]))

    async def go():
        async with client_of(handler) as c:
            return await backfill(c)

    r = asyncio.run(go())
    assert r['stopped_reason'] == 'request_cap'
    assert store.meta('bf:1:bookmarks:cursor') == 'tok2'
    # /me(1) + bookmarks 第 1 页(1) = 2 次，命中上限，未再翻页
    assert paths.count('/2/users/1/bookmarks') == 1


def test_backfill_daily_cap(monkeypatch):
    monkeypatch.setenv('BACKFILL_ENABLED', 'true')
    monkeypatch.setenv('BACKFILL_DAILY_MAX_REQUESTS', '1')
    xoauth.write_state(bundle())

    def handler(r):
        if r.url.path.endswith('/me'):
            return httpx.Response(200, json={'data': {'id': '1'}})
        if r.url.path.endswith('/bookmarks'):
            return httpx.Response(200, json=page([tweet('10')]))
        if r.url.path.endswith('/tweets'):
            return httpx.Response(200, json=page([]))

    async def go():
        async with client_of(handler) as c:
            return await backfill(c)

    r = asyncio.run(go())
    assert r['stopped_reason'] == 'daily_cap'
    assert store.search()['total'] == 0


def test_backfill_leaves_pause_untouched(monkeypatch):
    monkeypatch.setenv('BACKFILL_ENABLED', 'true')
    xoauth.write_state(bundle())
    store.setmeta('x_paused', '人工检查中')

    def handler(r):
        if r.url.path.endswith('/me'):
            return httpx.Response(200, json={'data': {'id': '1'}})
        if r.url.path.endswith('/bookmarks'):
            return httpx.Response(200, json=page([]))
        if r.url.path.endswith('/tweets'):
            return httpx.Response(200, json=page([]))

    async def go():
        async with client_of(handler) as c:
            return await backfill(c)

    asyncio.run(go())
    assert store.meta('x_paused') == '人工检查中'


def test_backfill_status_reflects_state(monkeypatch):
    monkeypatch.setenv('BACKFILL_ENABLED', 'true')
    xoauth.write_state(bundle())
    store.setmeta('bf:account', '1')
    store.setmeta('bf:1:bookmarks:done', '1')
    store.setmeta('bf:1:bookmarks:reason', 'end')
    s = backfill_status()
    assert s['enabled'] is True
    assert s['account'] == '1'
    assert s['sources']['bookmarks']['done'] is True
    assert s['sources']['bookmarks']['reason_label'] == REASON_LABEL['end']


def test_organize_failure_isolation_and_remaining(monkeypatch):
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'mock')
    from app.sources import ingest_page
    ingest_page(page([tweet('10', '好的内容'), tweet('11', '坏的内容'), tweet('12', '另一条')]), 'bookmarks', '1')

    def handler(r):
        payload = json.loads(r.content)
        text = json.loads(payload['messages'][-1]['content'])['text']
        if '坏的内容' in text:
            return httpx.Response(200, json={'choices': [{'message': {'content': ' '}}]})  # 无效
        return httpx.Response(200, json={'choices': [{'message': {'content': '{"summary":"摘要","tags":["主题"]}'}}]})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await organize(False, c)

    r = asyncio.run(go())
    assert r['organized'] == 2 and r['failed'] == 1 and r['remaining'] == 0

    items = {i['text']: i for i in store.search()['items']}
    assert items['好的内容']['summary'] == '摘要'
    assert items['另一条']['summary'] == '摘要'
    assert items['坏的内容']['organize_error']
    assert items['坏的内容']['summary'] == ''

    # 非强制再跑：坏条目不再重试，其余已整理，不再调用 AI
    calls = []

    def handler2(r):
        calls.append(r)
        return httpx.Response(200, json={'choices': [{'message': {'content': '{"summary":"x","tags":["y"]}'}}]})

    async def go2():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler2)) as c:
            return await organize(False, c)

    r2 = asyncio.run(go2())
    assert r2['organized'] == 0 and len(calls) == 0
