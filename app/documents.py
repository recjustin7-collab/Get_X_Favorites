"""Ordered, portable post documents built only from already-authorized API data."""
import hashlib
import html
import json
import re
from urllib.parse import urlparse


def unpack(value, default):
    if isinstance(value,str):
        try:return json.loads(value)
        except (ValueError,TypeError):return default
    return value if value is not None else default


def asset_id(url):
    return hashlib.sha256(url.encode()).hexdigest()


def valid_image_url(url):
    try:
        u=urlparse(url)
        return u.scheme=='https' and u.netloc=='pbs.twimg.com' and not u.username and u.path.startswith('/media/') and not u.fragment
    except (ValueError,TypeError):return False


def original_text(post):
    note=post.get('note_post',post.get('note_tweet',{})) or {}
    text=note.get('text',post.get('text',''))
    for link in note.get('entities',post.get('entities',{})).get('urls',[]):
        if link.get('url') and link.get('expanded_url'):text=text.replace(link['url'],link['expanded_url'])
    return html.unescape(text)


def build(post):
    post=dict(post)
    raw=unpack(post.get('raw'),{})
    includes=raw.get('includes',{})
    media={m['media_key']:m for m in includes.get('media',[]) if m.get('media_key')}
    targets={str(p['id']):p for p in includes.get('posts',includes.get('tweets',[])) if p.get('id')}
    quoted=unpack(post.get('quoted'),[])
    for q in quoted:
        if q.get('original'):targets[str(q['id'])]=q['original']
    def photos(items):
        out=[]
        for position,m in enumerate(items):
            if m.get('type')=='photo':
                url=m.get('url') or ''
                out.append({'type':'image','asset_id':asset_id(url) if url else None,'source_url':url,
                            'media_key':m.get('media_key',''),'position':position,'alt':m.get('alt_text') or '',
                            'width':m.get('width'),'height':m.get('height')})
            elif m.get('type')=='unknown':
                out.append({'type':'media_note','text':'接口未提供此附件的媒体详情，无法确认或下载。'})
            elif m.get('type') in ('video','animated_gif'):
                out.append({'type':'media_note','text':'原帖含视频 / 动图，本轮仅归档静态图片。'})
        return out
    def nested(p, visited, depth=0):
        blocks=[{'type':'text','text':original_text(p)}]
        items=[media.get(k,{'media_key':k,'type':'unknown'}) for k in p.get('attachments',{}).get('media_keys',[])]
        blocks+=photos(items)
        if depth<3:
            for ref in p.get('referenced_posts',p.get('referenced_tweets',[])):
                if ref.get('type') not in ('quoted','retweeted'):continue
                id=str(ref['id']);target=targets.get(id)
                available=target is not None and id not in visited
                blocks.append({'type':'quote','post_id':id,'relation':ref['type'],'available':available,
                               'blocks':nested(target,visited|{id},depth+1) if available else []})
        return blocks
    main=raw.get('post',{})
    main_media=unpack(post.get('media'),[])
    known={m.get('media_key'):m for m in main_media}
    keys=main.get('attachments',{}).get('media_keys',[])
    ordered=[media.get(k,known.get(k,{'media_key':k,'type':'unknown'})) for k in keys] if keys else main_media
    blocks=[{'type':'text','text':post.get('text','')}]+photos(ordered)
    for q in quoted:
        id=str(q['id']);target=q.get('original')
        blocks.append({'type':'quote','post_id':id,'relation':q.get('type','quoted'),'available':target is not None,
                       'blocks':nested(target,{str(main.get('id','')),id}) if target else []})
    return {'version':1,'layout':'text-attachments-quoted-post','author':post.get('author',''),
            'created_at':post.get('created_at'),'url':post.get('url',''),'blocks':blocks}


def walk(blocks):
    for block in blocks:
        yield block
        yield from walk(block.get('blocks',[]))


def register(c, key, digest, document):
    body=json.dumps(document,ensure_ascii=False,sort_keys=True)
    c.execute('INSERT OR REPLACE INTO post_documents VALUES (?,?,?)',(key,digest,body))
    c.execute('INSERT OR IGNORE INTO document_versions VALUES (?,?,?)',(key,digest,body))
    c.execute('DELETE FROM post_media WHERE post_key=?',(key,))
    for block in walk(document['blocks']):
        if block['type']!='image' or not block.get('asset_id'):continue
        allowed=valid_image_url(block['source_url'])
        c.execute('INSERT OR IGNORE INTO media_assets(id,url,state,error) VALUES (?,?,?,?)',
                  (block['asset_id'],block['source_url'],'pending' if allowed else 'blocked','' if allowed else '图片地址不在获准的 X 图床范围'))
        c.execute('INSERT OR IGNORE INTO post_media VALUES (?,?)',(key,block['asset_id']))


def hydrate(c,document):
    document=json.loads(json.dumps(document,ensure_ascii=False))
    for block in walk(document.get('blocks',[])):
        if block['type']!='image':continue
        row=c.execute('SELECT id,state,path,error,mime,size FROM media_assets WHERE id=?',(block.get('asset_id'),)).fetchone()
        if row:
            block.update({'state':row['state'],'error':row['error'],'size':row['size']})
            if row['state']=='ready':block['local_url']='/api/media/'+row['id'];block['local_path']='media/blobs/'+row['path']
        else:block.update({'state':'unavailable','error':'接口未提供可下载的图片地址'})
    return document


def render_html(document):
    def blocks_html(blocks):
        out=[]
        for b in blocks:
            if b['type']=='text':out.append('<div class="text">'+html.escape(b.get('text',''))+'</div>')
            elif b['type']=='image':
                if b.get('state')=='ready' and re.fullmatch(r'media/blobs/[0-9a-f]{64}\.(jpg|png|webp|gif)',b.get('local_path','')):
                    out.append('<figure><img loading="lazy" src="../../../'+b['local_path']+'" alt="'+html.escape(b.get('alt',''),quote=True)+'">'+('<figcaption>'+html.escape(b['alt'])+'</figcaption>' if b.get('alt') else '')+'</figure>')
                else:out.append('<p class="note">图片未保存：'+html.escape(b.get('error') or '等待下载')+'</p>')
            elif b['type']=='quote':out.append('<blockquote><small>'+('转发原文' if b.get('relation')=='retweeted' else '引用原文')+'</small>'+ (blocks_html(b.get('blocks',[])) if b.get('available') else '<p>接口未提供引用原文</p>')+'</blockquote>')
            elif b['type']=='media_note':out.append('<p class="note">'+html.escape(b['text'])+'</p>')
        return ''.join(out)
    return '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src \'self\' file:; style-src \'unsafe-inline\'"><title>原帖图文归档</title><style>body{max-width:760px;margin:40px auto;padding:20px;font:16px/1.9 system-ui;color:#24382f;background:#fffefa}.text{white-space:pre-wrap;overflow-wrap:anywhere}img{max-width:100%;height:auto;border-radius:10px}figure{margin:20px 0}figcaption,small,.note{font-size:12px;color:#7a8872}blockquote{border-left:2px solid #c7d6bc;padding:16px;margin:24px 0;background:#f5f8f0}</style><header>@'+html.escape(document.get('author') or '')+' · '+html.escape(document.get('created_at') or '')+'</header><main>'+blocks_html(document['blocks'])+'</main></html>'
