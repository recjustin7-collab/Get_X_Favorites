"""Official X API only. New platform adapters can implement collect()."""
import html
import os
import re
import time
from contextlib import nullcontext
from typing import Protocol
import httpx
from . import store, metering
from .xoauth import access_token, OAuthError


class Blocked(Exception):
    pass


class RequestLimit(Blocked):
    pass


def daily_requests_used():
    day = time.strftime('%Y%m%d', time.gmtime())
    return max(int(store.meta('x:daily:'+day,'0')),int(store.meta('bf:daily:'+day+':requests','0')))


def reserve_request(limit=0):
    limits = [int(os.getenv(n, '100' if n=='X_DAILY_MAX_REQUESTS' else '0') or '0') for n in ('X_DAILY_MAX_REQUESTS', 'BACKFILL_DAILY_MAX_REQUESTS')]
    limits = [v for v in limits + [limit] if v > 0]
    cap = min(limits) if limits else 0
    key = 'x:daily:' + time.strftime('%Y%m%d', time.gmtime())
    with store.db() as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        legacy = c.execute('SELECT value FROM meta WHERE key=?',('bf:daily:'+time.strftime('%Y%m%d',time.gmtime())+':requests',)).fetchone()
        used = max(int(row[0]) if row else 0,int(legacy[0]) if legacy else 0)
        if cap and used >= cap:
            raise RequestLimit('达到当日 X 请求上限；未发出请求，进度保留。')
        store.putmeta(c, key, used + 1)


class Source(Protocol):
    async def collect(self): ...


def refs(p):
    return p.get('referenced_posts',p.get('referenced_tweets',[]))


def normalize(p, includes):
    users = {u['id']:u for u in includes.get('users',[])}
    posts = {t['id']:t for t in includes.get('posts',includes.get('tweets',[]))}
    media = {m['media_key']:m for m in includes.get('media',[])}
    note = p.get('note_post',p.get('note_tweet',{})) or {}
    text = note.get('text',p.get('text',''))
    entities = note.get('entities',p.get('entities',{}))
    for u in entities.get('urls',[]):
        if u.get('url') and u.get('expanded_url'):
            text = text.replace(u['url'],u['expanded_url'])
    quoted = []
    for ref in refs(p):
        if ref['type'] in ('quoted','retweeted'):
            target = posts.get(ref['id'])
            quoted.append({'id':ref['id'],'type':ref['type'],'available':target is not None,
                           'original':target})
    return {'platform':'x','id':str(p['id']),
            'author':users.get(p.get('author_id'),{}).get('username',p.get('username',p.get('author_id',''))),
            'text':html.unescape(text),'url':f"https://x.com/i/status/{p['id']}",
            'created_at':p.get('created_at'),'quoted':quoted,
            'media':[media[k] for k in p.get('attachments',{}).get('media_keys',[]) if k in media],
            'raw':{'post':p,'includes':includes}}


def ingest_page_stats(body, source, account, connection=None):
    if body.get('errors'):
        raise Blocked('X 返回部分错误；已暂停，未推进检查点。请检查账号权限或内容可用性。')
    rows = body.get('data',[])
    stats = {'scanned':0,'new':0,'updated':0,'unchanged':0,'skipped':0}
    with (nullcontext(connection) if connection is not None else store.db()) as c:
        for p in rows:
            stats['scanned'] += 1
            activity = {'account':account,'event_id':str(p['id'])}
            if source == 'bookmarks':
                activity['kind'] = 'bookmark'
            else:
                ref = next((r for r in refs(p) if r['type'] in ('retweeted','quoted')),None)
                if not ref:
                    stats['skipped'] += 1
                    continue
                activity.update(kind='repost' if ref['type']=='retweeted' else 'quote',target_id=ref['id'])
            stats[store.save(c,normalize(p,body.get('includes',{})),activity)] += 1
        metering.ingested(c,stats)
    return stats


def ingest_page(body, source, account):
    return ingest_page_stats(body, source, account)['scanned']


class XSource:
    def __init__(self, client=None):
        self.client = client
        self.requests = 0
        self.request_limit = int(os.getenv("X_MAX_REQUESTS_PER_RUN", "30"))
        self.daily_limit = 0

    async def collect(self):
        if store.meta('x_paused'):
            raise Blocked(store.meta('x_paused'))
        try:
            token = await access_token()
        except OAuthError as e:
            raise Blocked(str(e)) from None
        except OSError:
            raise Blocked('X 授权存储不可用，采集已暂停') from None
        if self.client:
            return await self._collect(self.client)
        async with httpx.AsyncClient(base_url='https://api.x.com',headers={'Authorization':'Bearer '+token},
                                     timeout=30,follow_redirects=False,proxy=os.getenv('X_PROXY_URL') or None) as client:
            return await self._collect(client)

    async def get(self, client, path, params=None):
        if store.meta('stop_requested') == '1':
            raise RequestLimit('任务已停止；进度保留。')
        if self.request_limit and self.requests >= self.request_limit:
            raise RequestLimit('达到单次 X 请求上限；未发出后续请求，进度保留。')
        reserve_request(self.daily_limit)
        self.requests += 1
        metering.add(requests=1)
        try:
            r = await client.get(path,params=params)
        except httpx.RequestError:
            metering.add(errors=1)
            raise Blocked('无法连接 X 官方 API；请检查 NAS 网络，采集已暂停。') from None
        if not r.is_success:metering.add(errors=1)
        if r.status_code in (401,403,429):
            meaning = {401:'授权失效或未登录',403:'权限不足或访问被限制',429:'达到速率或额度限制'}[r.status_code]
            raise Blocked(f'X HTTP {r.status_code}：{meaning}。修复后在界面恢复采集；不会自动重试。')
        if not r.is_success:
            raise Blocked(f'X HTTP {r.status_code}，采集已暂停，请检查 API 配置。')
        try:
            body = r.json()
        except ValueError:
            raise Blocked('X 未返回有效 JSON，可能出现访问验证；采集已暂停。') from None
        includes=body.get('includes',{})
        primary=body.get('data') or []
        metering.add(posts=(len(primary) if isinstance(primary,list) else 0)+len(includes.get('posts',includes.get('tweets',[]))),users=(1 if isinstance(primary,dict) else 0)+len(includes.get('users',[])),media=len(includes.get('media',[])))
        if body.get('errors'):
            raise Blocked('X 返回错误或部分错误；采集已暂停，未推进检查点。')
        return body

    async def _collect(self, client):
        me = await self.get(client,'/2/users/me')
        account = me.get('data',{}).get('id','')
        if not re.fullmatch(r'[0-9]{1,19}',account):
            raise Blocked('无法确认 X 授权账号 ID')
        count = 0
        dialect = os.getenv('X_FIELD_DIALECT','posts')
        if dialect not in ('posts','tweets'):
            raise Blocked('X_FIELD_DIALECT 仅支持 posts 或 tweets')
        reference = 'referenced_posts' if dialect=='posts' else 'referenced_tweets'
        field = 'post.fields' if dialect=='posts' else 'tweet.fields'
        for source, path in [('bookmarks',f'/2/users/{account}/bookmarks'),('timeline',f'/2/users/{account}/tweets')]:
            checkpoint = f'x:{account}:{source}:since'
            params = {'max_results':100,field:'created_at,text,entities,attachments,'+('note_post' if dialect=='posts' else 'note_tweet'),
                      'expansions':'author_id,attachments.media_keys,'+reference,
                      'user.fields':'username,name','media.fields':'url,preview_image_url,type,alt_text'}
            if dialect == 'tweets':
                params[field] += ',author_id,referenced_tweets'
            saved_cursor = store.meta(f'x:{account}:{source}:cursor')
            if saved_cursor:
                params['pagination_token'] = saved_cursor
            if source=='timeline' and store.meta(checkpoint):
                params['since_id'] = store.meta(checkpoint)
            high_key = f'x:{account}:{source}:high'
            high = max(int(store.meta(checkpoint,'0')),int(store.meta(high_key,'0')))
            tokens = set()
            for page in range(int(os.getenv('MAX_PAGES','50'))):
                body = await self.get(client,path,params)
                cursor = body.get('meta',{}).get('next_token','')
                if cursor and (cursor == params.get('pagination_token') or cursor in tokens):
                    raise Blocked('X 返回重复分页游标，检查点保留，采集已暂停。')
                high = max([high]+[int(p['id']) for p in body.get('data',[])])
                with store.db() as c:
                    stats = ingest_page_stats(body,source,account,c)
                    count += stats['scanned']
                    store.putmeta(c,f'x:{account}:{source}:cursor',cursor)
                    store.putmeta(c,high_key,high)
                    if not cursor and source=='timeline' and high:
                        store.putmeta(c,checkpoint,high)
                if not cursor:
                    break
                tokens.add(cursor)
                params['pagination_token'] = cursor
            else:
                raise RequestLimit('达到单次 MAX_PAGES 上限，未完成的检查点保留；请调整上限后恢复。')
        return count
