"""Personal reading state, annotations, collections and composable local search."""
import datetime
import json
import shlex
import time
from . import store,documents


def preferences(c,key):
    row=c.execute('SELECT note,pinned,read_at,later FROM post_user WHERE post_key=?',(key,)).fetchone()
    p=dict(row) if row else {'note':'','pinned':0,'read_at':None,'later':0}
    p['pinned']=bool(p['pinned']);p['later']=bool(p['later'])
    p['folders']=[dict(r) for r in c.execute('SELECT f.id,f.name FROM folders f JOIN folder_posts fp ON f.id=fp.folder_id WHERE fp.post_key=? ORDER BY f.name',(key,))]
    return p


def update(key,changes):
    with store.db() as c:
        if not c.execute('SELECT 1 FROM posts WHERE key=?',(key,)).fetchone():raise KeyError('帖子不存在')
        folders=changes.pop('folders',None)
        if folders is not None:
            folders=set(folders)
            existing={r[0] for r in c.execute('SELECT id FROM folders')}
            if not folders<=existing:raise ValueError('收藏夹不存在')
        c.execute('INSERT OR IGNORE INTO post_user(post_key) VALUES (?)',(key,))
        for name,value in changes.items():
            if name not in ('note','pinned','read','later'):continue
            column='read_at' if name=='read' else name
            value=(time.time() if value else None) if name=='read' else value
            c.execute(f'UPDATE post_user SET {column}=? WHERE post_key=?',(value,key))
        if folders is not None:
            c.execute('DELETE FROM folder_posts WHERE post_key=?',(key,))
            c.executemany('INSERT INTO folder_posts VALUES (?,?)',[(f,key) for f in folders])
        return preferences(c,key)


def folders():
    with store.db() as c:return [dict(r) for r in c.execute('SELECT f.id,f.name,count(fp.post_key) AS count FROM folders f LEFT JOIN folder_posts fp ON fp.folder_id=f.id GROUP BY f.id ORDER BY f.name')]


def search(q='',kind='',limit=50,offset=0,category='',author='',tag='',after=None,before=None,
           reading='',image='',failed=False,pinned=False,folder=None,new_since=None,sort='recent'):
    terms=[];args=[]
    if q:
        try:tokens=shlex.split(q)
        except ValueError:tokens=q.split()
        for token in tokens[:12]:
            like='%'+token.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
            fields=['p.text','p.summary','p.author','p.quoted','p.tags','p.vision',"COALESCE(u.note,'')"]
            terms.append('('+' OR '.join(f"{f} LIKE ? ESCAPE '\\'" for f in fields)+')');args.extend([like]*len(fields))
    if kind:terms.append('EXISTS (SELECT 1 FROM activities a WHERE a.post_key=p.key AND a.kind=?)');args.append(kind)
    for field,value in [('category',category)]:
        if value:
            terms.append(f'p.{field}=?');args.append(value)
    if author:
        terms.append("p.author LIKE ? ESCAPE '\\'");args.append('%'+author.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%')
    if tag:terms.append("EXISTS (SELECT 1 FROM json_each(p.tags) WHERE lower(value)=lower(?))");args.append(tag.lstrip('#'))
    if after:
        start=datetime.datetime.combine(datetime.date.fromisoformat(str(after)),datetime.time(),datetime.timezone(datetime.timedelta(hours=8)))
        terms.append("julianday(COALESCE(p.created_at,datetime(p.first_seen,'unixepoch')))>=julianday(?)");args.append(start.isoformat())
    if before:
        end=datetime.date.fromisoformat(str(before))+datetime.timedelta(days=1)
        terms.append("julianday(COALESCE(p.created_at,datetime(p.first_seen,'unixepoch')))<julianday(?)");args.append(datetime.datetime.combine(end,datetime.time(),datetime.timezone(datetime.timedelta(hours=8))).isoformat())
    if reading=='unread':terms.append('u.read_at IS NULL')
    elif reading=='read':terms.append('u.read_at IS NOT NULL')
    elif reading=='later':terms.append('u.later=1')
    if pinned:terms.append('u.pinned=1')
    if failed:terms.append("(p.organize_error!='' OR p.vision_error!='' OR EXISTS (SELECT 1 FROM post_media pm JOIN media_assets m ON pm.asset_id=m.id WHERE pm.post_key=p.key AND m.state IN ('failed','blocked')))")
    if image=='has':terms.append("EXISTS (SELECT 1 FROM post_media pm WHERE pm.post_key=p.key)")
    elif image in ('saved','missing'):
        condition="m.state='ready'" if image=='saved' else "m.state!='ready'"
        terms.append('EXISTS (SELECT 1 FROM post_media pm JOIN media_assets m ON m.id=pm.asset_id WHERE pm.post_key=p.key AND '+condition+')')
    if folder is not None:terms.append('EXISTS (SELECT 1 FROM folder_posts fp WHERE fp.post_key=p.key AND fp.folder_id=?)');args.append(folder)
    if new_since is not None:terms.append('EXISTS (SELECT 1 FROM classification_events e WHERE e.post_key=p.key AND e.seq>?)');args.append(max(0,new_since))
    where=' WHERE '+' AND '.join(terms) if terms else ''
    order={'recent':'p.first_seen DESC,p.key DESC','oldest':'p.first_seen,p.key','updated':'p.last_seen DESC,p.key DESC'}.get(sort,'p.first_seen DESC,p.key DESC')
    base=' FROM posts p LEFT JOIN post_user u ON p.key=u.post_key'
    with store.db() as c:
        total=c.execute('SELECT count(*)'+base+where,args).fetchone()[0]
        rows=c.execute('SELECT p.*'+base+where+' ORDER BY COALESCE(u.pinned,0) DESC,'+order+' LIMIT ? OFFSET ?',args+[limit,offset]).fetchall()
        result=[]
        for row in rows:
            p=dict(row)
            p['activities']=[dict(a) for a in c.execute('SELECT * FROM activities WHERE post_key=?',(p['key'],))]
            for k in ('quoted','media','tags','raw'):p[k]=json.loads(p[k])
            document=c.execute('SELECT body FROM post_documents WHERE post_key=?',(p['key'],)).fetchone()
            p['document']=documents.hydrate(c,json.loads(document[0])) if document else documents.build(p)
            p['preferences']=preferences(c,p['key']);result.append(p)
    return {'total':total,'items':result}
