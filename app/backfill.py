"""首次历史导入（backfill）：有边界、可断点续传、带进度与完成原因。

与日常同步（sources.XSource.collect）相互独立：本任务只在用户点击「首次历史导入」
时手动触发，遵守 x_paused，不自动运行。仅使用官方 X API；不自动重试、不承诺无限
历史。硬上限基于请求数/页数/入库条数（确定可控）；金额只能估算，不构成账单保证。
"""
import os
import json
import re
import time

import httpx

from . import store
from .sources import XSource, Blocked, RequestLimit, ingest_page_stats, daily_requests_used
from .xoauth import access_token, OAuthError

REASON_LABEL = {
    'user_stop': '已在当前页结束后停止，进度保留',
    'end': '接口已返回全部可用页',
    'history_limit': '达到时间线 API 历史覆盖上限（约 3200 条动态）',
    'max_pages': '达到单次翻页上限，进度已保存，可继续',
    'request_cap': '达到单次请求数上限，进度已保存，可继续',
    'daily_cap': '达到当日请求数上限，进度已保存，明日可继续',
    'post_cap': '达到单次入库上限，进度已保存，可继续',
}


def _env_int(name, default):
    try:
        return max(0, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def _key(account, source, field):
    return f'bf:{account}:{source}:{field}'


def _today():
    return time.strftime('%Y%m%d', time.gmtime())


SOURCE_PATHS = {
    'bookmarks': '/2/users/{account}/bookmarks',
    'timeline': '/2/users/{account}/tweets',
}


def enabled_sources():
    """本次要抓取的源列表（有序）。默认只抓收藏；时间线需在 .env 显式开启。

    时间线端点没有独立的「转发列表」，要拿转发只能读时间线（含大量普通发帖，读而不存），
    成本远高于收藏，因此默认关闭，避免误触付费读取。
    """
    names = [s.strip() for s in os.getenv('BACKFILL_SOURCES', 'bookmarks').split(',') if s.strip()]
    return [s for s in names if s in SOURCE_PATHS]


class Budget:
    def __init__(self, limits=None):
        self.max_pages = _env_int('BACKFILL_MAX_PAGES', _env_int('MAX_PAGES', 50))
        self.max_requests = _env_int('BACKFILL_MAX_REQUESTS', 30)     # 0 = 不限制
        self.daily_requests = _env_int('BACKFILL_DAILY_MAX_REQUESTS', 0)
        self.max_posts = _env_int('BACKFILL_MAX_POSTS', 100)           # 0 = 不限制
        for name, value in (limits or {}).items():
            if name in ('max_posts','max_requests') and value is not None:
                setattr(self,name,value)
        self.timeline_limit = _env_int('BACKFILL_TIMELINE_LIMIT', 3200)


def timeline_params(dialect):
    """与日常同步完全一致的参数，保证字段与去重口径一致。"""
    reference = 'referenced_posts' if dialect == 'posts' else 'referenced_tweets'
    field = 'post.fields' if dialect == 'posts' else 'tweet.fields'
    params = {'max_results': 100,
              field: 'created_at,text,entities,attachments,' + ('note_post' if dialect == 'posts' else 'note_tweet'),
              'expansions': 'author_id,attachments.media_keys,' + reference,
              'user.fields': 'username,name',
              'media.fields': 'url,preview_image_url,type,alt_text'}
    if dialect == 'tweets':
        params[field] += ',author_id,referenced_tweets'
    return params


async def backfill(client=None, sources=None, limits=None):
    if os.getenv('BACKFILL_ENABLED', '').lower() not in ('1', 'true', 'yes', 'on'):
        return {'enabled': False,
                'detail': '首次历史导入未启用；确认范围与预算后，在 .env 设置 BACKFILL_ENABLED=true 再运行。未读取任何内容。'}
    if store.meta('x_paused'):
        return {'enabled':False,'detail':'采集已暂停：'+store.meta('x_paused')+'。请人工检查后解除暂停；未请求 X。'}
    try:
        token = await access_token()
    except OAuthError as e:
        raise Blocked(str(e)) from None
    except OSError:
        raise Blocked('X 授权存储不可用，首次导入已暂停') from None
    if client is not None:
        return await _backfill(client, sources, limits)
    async with httpx.AsyncClient(base_url='https://api.x.com', headers={'Authorization': 'Bearer ' + token},
                                 timeout=30, follow_redirects=False,
                                 proxy=os.getenv('X_PROXY_URL') or None) as c:
        return await _backfill(c, sources, limits)


async def _backfill(client, sources=None, limits=None):
    budget = Budget(limits)
    x = XSource(client)
    x.request_limit = budget.max_requests
    x.daily_limit = budget.daily_requests
    result = {'account':'','requests':0,'estimated_reads':0,'scanned':0,'new':0,
              'updated':0,'unchanged':0,'skipped':0,'sources':{},'stopped_reason':'','remaining_to_organize':0}
    try:
        me = await x.get(client, '/2/users/me')
    except RequestLimit:
        result['stopped_reason'] = 'daily_cap'
        return result
    account = str(me.get('data', {}).get('id', ''))
    if not re.fullmatch(r'[0-9]{1,19}', account):
        raise Blocked('无法确认 X 授权账号 ID')
    result['account'], result['requests'] = account, x.requests
    store.setmeta('bf:account', account)
    dialect = os.getenv('X_FIELD_DIALECT', 'posts')
    if dialect not in ('posts', 'tweets'):
        raise Blocked('X_FIELD_DIALECT 仅支持 posts 或 tweets')
    for source in (sources if sources is not None else enabled_sources()):
        path = SOURCE_PATHS[source].format(account=account)
        if store.meta(_key(account, source, 'done')) == '1':
            result['sources'][source] = {'done':True,'stopped':False,'reason':store.meta(_key(account,source,'reason'))}
            continue
        src = await _backfill_source(x, client, account, source, path, dialect, budget, result)
        result['sources'][source] = src
        if src['stopped']:
            result['stopped_reason'] = src['reason']
            break
    with store.db() as c:
        result['remaining_to_organize'] = c.execute("SELECT count(*) FROM posts WHERE organized_hash != content_hash AND organize_error=''").fetchone()[0]
    return result


async def _backfill_source(x, client, account, source, path, dialect, budget, result):
    state = {'done':False,'stopped':False,'reason':'',
             'cursor':store.meta(_key(account,source,'cursor')),
             'seen':int(store.meta(_key(account,source,'seen'),'0')),
             'high':int(store.meta(_key(account,source,'high'),'0')),
             'pages':0,'scanned':0,'new':0,'updated':0,'unchanged':0,'skipped':0,'tokens':set()}
    while True:
        if store.meta('stop_requested') == '1':
            state['reason'],state['stopped'] = 'user_stop',True
            break
        if budget.max_posts and result['new'] >= budget.max_posts:
            state['reason'],state['stopped'] = 'post_cap',True
            break
        # The durable page buffer is consumed before spending any further page request.
        pending = store.meta(_key(account,source,'pending'))
        if pending:
            body = json.loads(pending)
        else:
            if budget.max_requests and x.requests >= budget.max_requests:
                state['reason'],state['stopped'] = 'request_cap',True
                break
            if state['pages'] >= budget.max_pages:
                state['reason'],state['stopped'] = 'max_pages',True
                break
            params = timeline_params(dialect)
            if state['cursor']:
                params['pagination_token'] = state['cursor']
            if budget.max_posts:
                params['max_results'] = max(5, min(100, budget.max_posts-result['new']))
            try:
                body = await x.get(client,path,params)
            except RequestLimit:
                state['reason'],state['stopped'] = 'daily_cap',True
                break
            result['requests'] = x.requests
            state['pages'] += 1
            inc = body.get('includes',{})
            result['estimated_reads'] += len(body.get('data',[])) + sum(len(inc.get(k,[])) for k in ('users','media','posts','tweets'))
            # A crash before this commit may require rereading; after it, resume is local.
            store.setmeta(_key(account,source,'pending'),store.dumps(body))
        cursor = body.get('meta',{}).get('next_token','')
        if cursor and (cursor == state['cursor'] or cursor in state['tokens']):
            raise Blocked('X 返回重复分页游标，进度保留，首次导入已暂停。')
        rows = body.get('data',[])
        consumed = 0
        with store.db() as c:
            for post in rows:
                if budget.max_posts and result['new'] >= budget.max_posts:
                    break
                stats = ingest_page_stats({'data':[post],'includes':body.get('includes',{})},source,account,c)
                for k in ('scanned','new','updated','unchanged','skipped'):
                    state[k] += stats[k]
                    result[k] += stats[k]
                state['seen'] += 1
                state['high'] = max(state['high'], int(post['id']))
                consumed += 1
            remaining = rows[consumed:]
            if remaining:
                store.putmeta(c,_key(account,source,'pending'),store.dumps({**body,'data':remaining}))
            else:
                store.putmeta(c,_key(account,source,'pending'),'')
                store.putmeta(c,_key(account,source,'cursor'),cursor)
                state['cursor'] = cursor
                if not cursor:
                    state['reason'] = 'history_limit' if source=='timeline' and state['seen']>=budget.timeline_limit else 'end'
                    state['done'] = True
                    store.putmeta(c,_key(account,source,'done'),'1')
                    store.putmeta(c,_key(account,source,'reason'),state['reason'])
                    if source=='timeline' and state['high']:
                        store.putmeta(c,f'x:{account}:timeline:since',state['high'])
            store.putmeta(c,_key(account,source,'seen'),state['seen'])
            store.putmeta(c,_key(account,source,'high'),state['high'])
        if state['done']:
            break
        if not remaining and cursor:
            state['tokens'].add(cursor)
    if not state['done']:
        store.setmeta(_key(account,source,'reason'),state['reason'])
    state.pop('tokens')
    state['reason_label'] = REASON_LABEL.get(state['reason'],state['reason'])
    return state


def backfill_status():
    enabled = os.getenv('BACKFILL_ENABLED', '').lower() in ('1', 'true', 'yes', 'on')
    account = store.meta('bf:account')
    sources = {}
    if account:
        for source in SOURCE_PATHS:
            reason = store.meta(_key(account, source, 'reason'))
            sources[source] = {
                'done': store.meta(_key(account, source, 'done')) == '1',
                'reason': reason,
                'reason_label': REASON_LABEL.get(reason, reason) if reason else '',
                'seen': int(store.meta(_key(account, source, 'seen'), '0')),
                'has_cursor': bool(store.meta(_key(account, source, 'cursor')) or store.meta(_key(account,source,'pending'))),
            }
    return {
        'enabled': enabled,
        'account': account,
        'daily_requests': daily_requests_used(),
        'daily_max': _env_int('BACKFILL_DAILY_MAX_REQUESTS', 0),
        'run_max_requests': _env_int('BACKFILL_MAX_REQUESTS', 30),
        'run_max_posts': _env_int('BACKFILL_MAX_POSTS', 100),
        'configured_sources': enabled_sources(),
        'max_pages': _env_int('BACKFILL_MAX_PAGES', _env_int('MAX_PAGES', 50)),
        'timeline_limit': _env_int('BACKFILL_TIMELINE_LIMIT', 3200),
        'sources': sources,
    }
