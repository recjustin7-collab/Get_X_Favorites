"""Local photo archiving; no X API reads, browser scraping, cookies or bearer forwarding."""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
import httpx
from . import store, documents


class MediaFailure(RuntimeError):
    def __init__(self,message,pause=False):super().__init__(message);self.pause=pause


def blob_root():
    return Path(os.getenv('DATA_DIR','./data'))/'media'/'blobs'


def safe_blob(name):
    if not re.fullmatch(r'[0-9a-f]{64}\.(jpg|png|webp|gif)',name or ''):return None
    path=blob_root()/name
    return path if path.is_file() and not path.is_symlink() else None


def image_kind(head):
    if head.startswith(b'\xff\xd8\xff'):return 'image/jpeg','jpg'
    if head.startswith(b'\x89PNG\r\n\x1a\n'):return 'image/png','png'
    if head[:6] in (b'GIF87a',b'GIF89a'):return 'image/gif','gif'
    if head.startswith(b'RIFF') and head[8:12]==b'WEBP':return 'image/webp','webp'
    return None


async def download(client,row):
    if not documents.valid_image_url(row['url']):raise MediaFailure('图片地址不在获准的 X 图床范围')
    maximum=max(1,int(os.getenv('MEDIA_MAX_BYTES','20971520')))
    root=blob_root();root.mkdir(parents=True,exist_ok=True,mode=0o700)
    temp=None
    try:
        async with client.stream('GET',row['url'],headers={'Accept':'image/jpeg,image/png,image/webp,image/gif'},follow_redirects=False) as response:
            code=response.status_code
            if code in (401,403,429):raise MediaFailure(f'图片服务 HTTP {code}；图片下载已暂停，请人工检查后恢复',True)
            if 300<=code<400:raise MediaFailure('图片服务要求重定向；未跟随，图片下载已暂停',True)
            if code!=200:raise MediaFailure(f'图片下载 HTTP {code}；原文和图片顺序保留')
            mime=response.headers.get('content-type','').split(';')[0].lower().strip()
            if mime not in ('image/jpeg','image/png','image/webp','image/gif'):raise MediaFailure('图床返回非图片内容；已暂停，不处理访问验证',True)
            try:length=int(response.headers.get('content-length','0'))
            except ValueError:length=0
            if length>maximum:raise MediaFailure('图片超过单文件大小上限，未下载')
            digest=hashlib.sha256();size=0;head=b''
            with tempfile.NamedTemporaryFile(prefix='.download-',dir=root,delete=False) as f:
                temp=Path(f.name)
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    size+=len(chunk)
                    if size>maximum:raise MediaFailure('图片超过单文件大小上限，未保存')
                    if len(head)<16:head=(head+chunk)[:16]
                    digest.update(chunk);f.write(chunk)
            kind=image_kind(head)
            if not kind or kind[0]!=mime:raise MediaFailure('图片内容与格式不符；已暂停，原文保留',True)
            if length and length!=size and not response.headers.get('content-encoding'):raise MediaFailure('图片传输不完整，未保存')
            name=digest.hexdigest()+'.'+kind[1]
            target=root/name
            if target.exists():temp.unlink();temp=None
            else:os.replace(temp,target);temp=None;target.chmod(0o600)
            return name,kind[0],size,digest.hexdigest()
    except httpx.RequestError:
        raise MediaFailure('图片网络连接失败；请检查 NAS 代理后重试') from None
    finally:
        if temp is not None:temp.unlink(missing_ok=True)


def status():
    with store.db() as c:
        rows=c.execute('SELECT a.state,count(*) FROM media_assets a WHERE EXISTS (SELECT 1 FROM post_media pm JOIN activities ac ON ac.post_key=pm.post_key WHERE pm.asset_id=a.id AND ac.kind=\'bookmark\') GROUP BY a.state').fetchall()
        counts={r[0]:r[1] for r in rows}
        size=c.execute("SELECT COALESCE(sum(size),0) FROM media_assets WHERE state='ready'").fetchone()[0]
    return {'counts':counts,'saved_bytes':size,'paused':store.meta('media_paused')}


def write_post_archives():
    with store.db() as c:
        rows=c.execute("SELECT d.post_key,d.body FROM post_documents d WHERE EXISTS (SELECT 1 FROM activities a WHERE a.post_key=d.post_key AND a.kind='bookmark')").fetchall()
        docs=[(r['post_key'],documents.hydrate(c,json.loads(r['body']))) for r in rows]
    written=0
    for key,doc in docs:
        if not re.fullmatch(r'[a-z][a-z0-9_-]{0,30}:[A-Za-z0-9_-]{1,80}',key):continue
        platform,id=key.split(':',1)
        folder=Path(os.getenv('DATA_DIR','./data'))/'posts'/platform/id
        folder.mkdir(parents=True,exist_ok=True,mode=0o700)
        serialized=store.dumps(doc)
        path=folder/'post.json'
        if path.exists() and path.read_text()==serialized and (folder/'index.html').is_file():continue
        for name,text in [('post.json',serialized),('index.html',documents.render_html(doc))]:
            with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',prefix='.write-',dir=folder,delete=False) as f:
                f.write(text);temporary=Path(f.name)
            os.replace(temporary,folder/name);(folder/name).chmod(0o600)
        written+=1
    return written


async def archive_images(client=None,retry=False):
    if os.getenv('ARCHIVE_IMAGES','true').lower()!='true':return {'saved':0,'failed':0,'remaining':0,'disabled':True}
    if client is None:
        async with httpx.AsyncClient(timeout=30,follow_redirects=False,trust_env=False,
                                     proxy=os.getenv('MEDIA_PROXY_URL') or os.getenv('X_PROXY_URL') or None) as c:
            return await archive_images(c,retry)
    if store.meta('media_paused'):
        write_post_archives()
        return {'saved':0,'failed':0,'remaining':status()['counts'].get('pending',0),'paused':store.meta('media_paused')}
    with store.db() as c:
        if retry:c.execute("UPDATE media_assets SET state='pending',error='' WHERE state='failed'")
        # Detect deleted local files and safely redownload from the recorded authorized URL.
        for row in c.execute("SELECT id,path FROM media_assets WHERE state='ready'").fetchall():
            if safe_blob(row['path']) is None:c.execute("UPDATE media_assets SET state='pending',path='',error='本地文件缺失，等待补存' WHERE id=?",(row['id'],))
        rows=c.execute("SELECT a.* FROM media_assets a WHERE a.state='pending' AND EXISTS (SELECT 1 FROM post_media pm JOIN activities ac ON ac.post_key=pm.post_key WHERE pm.asset_id=a.id AND ac.kind='bookmark') ORDER BY a.id LIMIT ?",(max(1,int(os.getenv('MEDIA_MAX_PER_RUN','200'))),)).fetchall()
    saved=failed=0
    for row in rows:
        if store.meta('stop_requested')=='1':break
        try:
            name,mime,size,digest=await download(client,row)
            with store.db() as c:c.execute("UPDATE media_assets SET state='ready',path=?,mime=?,size=?,sha256=?,error='',downloaded_at=?,attempts=attempts+1 WHERE id=?",(name,mime,size,digest,time.time(),row['id']))
            saved+=1
        except MediaFailure as e:
            failed+=1
            with store.db() as c:
                c.execute("UPDATE media_assets SET state='failed',error=?,attempts=attempts+1 WHERE id=?",(str(e),row['id']))
                if e.pause:store.putmeta(c,'media_paused',str(e))
            if e.pause:break
    written=write_post_archives()
    current=status()
    return {'saved':saved,'failed':failed,'remaining':current['counts'].get('pending',0),'paused':current['paused'],'documents_written':written}
