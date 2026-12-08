"""Weekly taxonomy discovery and transactional full-library retagging."""
import hashlib
import json
import os
import time

import httpx

from . import store, topic_model
from .first_run import deepseek_key
from .organize import chat

BATCH = 8
SAMPLE = 48
VERSION = '2'
SKIP_TOPICS = (topic_model.PENDING, '其他', '未分类', '乱七八糟')


class RetagStopped(RuntimeError):
    pass


def weekly_limit():
    try:
        return max(1, min(1200, int(os.getenv('WEEKLY_TAG_MAX_POSTS', '300'))))
    except ValueError:
        return 300


def summary_fingerprint(rows):
    payload = [[r['key'], r['content_hash']] for r in rows]
    return hashlib.sha256(store.dumps(payload).encode()).hexdigest()


def preview(row, identifier):
    tags = json.loads(row['tags'])
    excerpt = (row['text'] or '').strip()[:360]
    if not excerpt:
        excerpt = (row['summary'] or '').strip()[:280]
    context = (row['quoted'] or '')[:260] if len(excerpt) < 120 and row['quoted'] not in ('[]','{}','null') else ''
    return {'id': identifier, 'excerpt': excerpt, 'quoted_excerpt': context, 'old_tags': tags[:6]}


def decode_topics(payload, old):
    topics = topic_model.clean_names(payload['topics'], 12, 36, SKIP_TOPICS)
    tags = topic_model.clean_names(payload['preferred_tags'], 32, 36, SKIP_TOPICS)
    if not topics:
        raise ValueError('no topics')
    redirects = payload.get('redirects', {})
    if not isinstance(redirects,dict) or any(k not in old['topics'] or k in topics or not isinstance(v,str) or v not in topics for k,v in redirects.items()):
        raise ValueError('unrecognized redirect')
    if not set(old['topics']).issubset(set(topics)|set(redirects)):
        raise ValueError('unmapped existing topic')
    return {'topics': topics, 'preferred_tags': tags}, redirects


def decode_batch(payload, ids, taxonomy):
    topics = {name.casefold(): name for name in taxonomy['topics']}
    preferred = {name.casefold(): name for name in taxonomy['preferred_tags']}
    out = {}
    items = payload['items']
    if not isinstance(items, list) or len(items) != len(ids):
        raise ValueError('wrong batch length')
    for item in items:
        identifier, topic = item['id'], item['topic']
        if type(identifier) is not int or identifier not in ids or identifier in out:
            raise ValueError('unexpected or duplicate item')
        if topic is None:
            category = topic_model.PENDING
        else:
            normalized = topic_model.clean_names([topic], 1, 36)
            if not normalized or normalized[0].casefold() not in topics:
                raise ValueError('unexpected topic')
            category = topics[normalized[0].casefold()]
        tags = topic_model.clean_names(item['tags'], 6, 36, SKIP_TOPICS)
        if not tags:
            raise ValueError('no tags')
        out[identifier] = (category, [preferred.get(x.casefold(), x) for x in tags])
    return out


def usage_totals():
    return {'requests':0,'reported_requests':0,'prompt_tokens':0,'completion_tokens':0}


def weekly_enabled():
    return store.meta('weekly_tag_enabled','1') == '1'


def review_plan():
    limit = weekly_limit()
    with store.db() as c:
        row = c.execute("SELECT count(*),sum(topic_hash<>content_hash),sum(category=? AND topic_hash=content_hash) FROM posts",
                        (topic_model.PENDING,)).fetchone()
    total, waiting, pending = (int(v or 0) for v in row)
    return {'total':total, 'waiting':waiting, 'pending':pending,
            'max_this_run':min(limit,waiting+pending), 'limit':limit}


async def ask(client, key, template, payload, usage):
    result = await chat(client, os.getenv('DEEPSEEK_BASE_URL', 'https://api.deepseek.com'), key,
                        os.getenv('DEEPSEEK_MODEL', 'deepseek-flash'),
                        [{'role':'system','content':topic_model.prompt(template)},
                         {'role':'user','content':store.dumps(payload)}], True, max_tokens=2300, usage=usage, nonthinking=True)
    data = json.loads(result)
    if not isinstance(data, dict):
        raise ValueError('invalid response')
    return data


def snapshot(c):
    return c.execute('SELECT key,content_hash,category,topic_hash FROM posts ORDER BY first_seen,key').fetchall()


def evenly(rows,n):
    count=min(n,len(rows))
    return [] if not count else [rows[0]] if count==1 else [rows[i*(len(rows)-1)//(count-1)] for i in range(count)]


def read_excerpt(c,key):
    return c.execute('SELECT text,summary,quoted,tags FROM posts WHERE key=?',(key,)).fetchone()


async def retag_weekly(force=False, client=None, usage=None):
    usage = usage if usage is not None else usage_totals()
    if client is None:
        async with httpx.AsyncClient(timeout=65, follow_redirects=False) as c:
            return await retag_weekly(force, c, usage)
    key = deepseek_key()
    if not key:
        return {'detail':'未配置 DeepSeek，未调整标签'}
    limit = weekly_limit()
    old = topic_model.taxonomy()
    with store.db() as c:
        library = snapshot(c)
        signature = summary_fingerprint(library)
        waiting = [r for r in library if r['topic_hash']!=r['content_hash']]
        previous = store.meta('weekly_tag_fingerprint')
        needs_taxonomy = not old['topics'] or previous != VERSION+':'+signature
        sample = []
        if needs_taxonomy and library:
            selected = list({r['key']:r for r in evenly(library,SAMPLE//2)+evenly(waiting,SAMPLE//2)}.values())
            if not waiting:
                selected = evenly(library,SAMPLE)
            sample = [preview(read_excerpt(c,r['key']),i) for i,r in enumerate(selected,1)]
    if not library:
        return {'detail':'收藏库为空，没有调整标签'}
    if not needs_taxonomy and not waiting:
        return {'detail':'收藏无变化且没有待处理帖子；未调用 AI'}

    def must_continue():
        if store.meta('stop_requested') == '1':
            raise RetagStopped('已停止；本轮主题与标签未写入')

    try:
        must_continue()
        new, redirects = old, {}
        if needs_taxonomy:
            payload = {'total':len(library),'previous_topics':old['topics'],
                       'previous_preferred_tags':old['preferred_tags'],'sample':sample}
            new, redirects = decode_topics(await ask(client,key,'weekly_topics',payload,usage),old)
        added = bool(set(new['topics']) - set(old['topics']) - set(redirects.values()))
        with store.db() as c:
            backlog = list(waiting)
            if added:
                known = {r['key'] for r in backlog}
                backlog += [r for r in library if r['category']==topic_model.PENDING and r['key'] not in known]
            rows = backlog[:limit]
            excerpts = [preview(read_excerpt(c,r['key']),i) for i,r in enumerate(rows,1)]
        plan = {}
        for start in range(0,len(rows),BATCH):
            must_continue()
            batch = excerpts[start:start+BATCH]
            ids = {p['id'] for p in batch}
            result = await ask(client,key,'weekly_tags',{**new,'items':batch},usage)
            plan.update(decode_batch(result,ids,new))
            store.setmeta('organize_progress',store.dumps({'processed':len(plan),'total':len(rows)}))
        must_continue()
    except (ValueError, KeyError, TypeError, IndexError):
        raise RuntimeError('DeepSeek 返回的主题或标签不完整；本轮未写入，原分类保留') from None

    changes = moved = 0
    with store.db() as c:
        c.execute('BEGIN IMMEDIATE')
        if [tuple(r) for r in snapshot(c)] != [tuple(r) for r in library]:
            raise RuntimeError('收藏在整理期间发生变化；本轮未写入，请重试')
        stop = c.execute("SELECT value FROM meta WHERE key='stop_requested'").fetchone()
        if stop and stop[0] == '1':
            raise RetagStopped('已停止；本轮主题与标签未写入')
        selected_keys = {r['key'] for r in rows}
        for r in library:
            if r['key'] not in selected_keys and r['category'] in redirects:
                c.execute('UPDATE posts SET category=? WHERE key=?',(redirects[r['category']],r['key']))
                moved += 1
        # If a new topic made previously unmatched items eligible, retain the tail for the next run.
        if added:
            for r in backlog[limit:]:
                if r['category'] == topic_model.PENDING and r['topic_hash']==r['content_hash']:
                    c.execute("UPDATE posts SET topic_hash='' WHERE key=?",(r['key'],))
        for i,r in enumerate(rows,1):
            category, tags = plan[i]
            current = c.execute('SELECT tags FROM posts WHERE key=?',(r['key'],)).fetchone()
            changed = category != r['category'] or tags != json.loads(current['tags'])
            c.execute('UPDATE posts SET category=?,tags=?,topic_hash=content_hash WHERE key=?',(category,store.dumps(tags),r['key']))
            if changed:
                changes += 1
                store.index(c,r['key'])
        left = max(0,len(backlog)-len(rows))
        report = {'generated_at':time.time(),'reviewed':len(rows),'changed':changes,
                  'moved':moved,'topics':new['topics'],'remaining':left,'calls':usage['requests'],'usage':dict(usage)}
        store.putmeta(c,'weekly_taxonomy',store.dumps(new))
        store.putmeta(c,'weekly_tag_fingerprint',VERSION+':'+signature)
        store.putmeta(c,'review_report',store.dumps(report))
    return {**report,'detail':f'增量复核 {len(rows)} 条，更新 {changes} 条，主题合并或改名影响 {moved} 条，余 {left} 条；DeepSeek 请求 {usage["requests"]} 次'}
