"""Local request/returned-object counters. These are not the provider's billing ledger."""
import json
from . import store


def reset(job):store.setmeta('x_metrics',store.dumps({'job':job,'requests':0,'posts':0,'users':0,'media':0,'errors':0,'new':0,'updated':0,'unchanged':0,'skipped':0}))

def add(**counts):
    with store.db() as c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute("SELECT value FROM meta WHERE key='x_metrics'").fetchone()
        data=json.loads(row[0]) if row else {}
        for k,v in counts.items():data[k]=data.get(k,0)+v
        store.putmeta(c,'x_metrics',store.dumps(data))


def ingested(c,stats):
    active=c.execute("SELECT value FROM meta WHERE key='x_metrics_active'").fetchone()
    if not active or not active[0]:return
    row=c.execute("SELECT value FROM meta WHERE key='x_metrics'").fetchone()
    data=json.loads(row[0]) if row else {}
    for k in ('new','updated','unchanged','skipped'):data[k]=data.get(k,0)+stats[k]
    store.putmeta(c,'x_metrics',store.dumps(data))


def public():
    try:data=json.loads(store.meta('x_metrics','{}'))
    except (ValueError,TypeError):data={}
    price=store.meta('x_estimate_per_post')
    data['unit_price_usd']=price
    data['estimated_usd']=round(float(price)*data.get('posts',0),6) if price else None
    data['billing_note']='返回帖子数乘以自设单价，仅作参考；不含其他资源、去重优惠，实际以 X 账单为准'
    return data
