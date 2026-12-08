import asyncio
import datetime
import secrets
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
import httpx
from starlette.background import BackgroundTask
import tempfile
import zipfile
import re
from pydantic import BaseModel, Field
from . import store, media, documents, library, backups, metering
from .sources import XSource, Blocked, RequestLimit, ingest_page
from .organize import organize
from .review import retag_weekly, weekly_enabled, review_plan, usage_totals, RetagStopped
from .backfill import backfill, backfill_status, REASON_LABEL
from .xoauth import public_status
from . import xoauth, first_run, topic_model

lock = asyncio.Lock()
tasks = set()


def interval():
    return max(1,float(os.getenv('SYNC_INTERVAL_HOURS','24'))) * 3600


def sync_at_hhmm():
    return os.getenv('SYNC_AT','').strip()


def next_run_at():
    """下一个北京时间 05:00（默认）的 Unix 时间戳。北京固定 UTC+8，无夏令时。"""
    hhmm = sync_at_hhmm() or '05:00'
    try:
        hour, minute = (int(x) for x in hhmm.split(':'))
    except (ValueError, AttributeError):
        hour, minute = 5, 0
    tz = datetime.timezone(datetime.timedelta(hours=int(os.getenv('SYNC_TZ_OFFSET_HOURS','8'))))
    now = datetime.datetime.now(datetime.timezone.utc)
    target = now.astimezone(tz).replace(hour=hour, minute=minute, second=0, microsecond=0).astimezone(datetime.timezone.utc)
    if target <= now:
        target += datetime.timedelta(days=1)
    return target.timestamp()


def next_backup_at():
    tz=datetime.timezone(datetime.timedelta(hours=8))
    now=datetime.datetime.now(tz);target=now.replace(hour=6,minute=0,second=0,microsecond=0)
    if target<=now:target+=datetime.timedelta(days=1)
    return target.timestamp()


def next_review_at():
    """下一个北京时间周一 05:30（默认）的 Unix 时间戳。weekday 0=周一 ... 6=周日。"""
    hhmm = os.getenv('REVIEW_AT', '05:30').strip()
    try:
        hour, minute = (int(x) for x in hhmm.split(':'))
    except (ValueError, AttributeError):
        hour, minute = 5, 30
    weekday = int(os.getenv('REVIEW_WEEKDAY', '0'))
    tz = datetime.timezone(datetime.timedelta(hours=int(os.getenv('SYNC_TZ_OFFSET_HOURS', '8'))))
    now = datetime.datetime.now(datetime.timezone.utc)
    local = now.astimezone(tz)
    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    days_ahead = (weekday - local.weekday()) % 7
    target += datetime.timedelta(days=days_ahead)
    if days_ahead == 0 and target <= local:
        target += datetime.timedelta(days=7)
    return target.astimezone(datetime.timezone.utc).timestamp()


def review_report():
    raw = store.meta('review_report')
    if raw:
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            pass
    return {'generated_at': 0, 'topics': []}


async def run(mode, force=False, sources=None, limits=None, automatic=False):
    async with lock:
        started = time.time()
        with store.db() as c:
            job = c.execute("INSERT INTO jobs(mode,status,detail,started) VALUES (?,'running','任务已开始',?)",(mode,started)).lastrowid
        if mode in ('both','collect','backfill'):
            metering.reset(job);store.setmeta('x_metrics_active',job)
        review_usage = usage_totals() if mode == 'review' else None
        try:
            if mode == 'backup':
                result=await asyncio.to_thread(backups.create)
                status='completed';detail=f'完整备份已保存并验证：{result["posts"]} 条资料，{result["size"]} 字节'
            elif mode == 'backfill':
                result = await backfill(sources=sources, limits=limits)
                if result.get('enabled') is False:
                    status, detail = 'completed', result['detail']
                else:
                    status = 'completed'
                    detail = (f'首次导入：扫描 {result["scanned"]} 条，新入库 {result["new"]} 条，'
                              f'更新 {result["updated"]} 条，重复 {result["unchanged"]} 条，'
                              f'跳过 {result["skipped"]} 条；请求 {result["requests"]} 次；'
                              f'待整理 {result["remaining_to_organize"]} 条')
                    if result.get('stopped_reason'):
                        detail += '。' + REASON_LABEL.get(result['stopped_reason'], result['stopped_reason'])
            elif mode == 'archive':
                result = await media.archive_images(retry=True)
                status = 'paused' if result.get('paused') else 'completed'
                detail = f'图片补存：保存 {result["saved"]} 张，失败 {result["failed"]} 张，剩余 {result["remaining"]} 张'
                if result.get('paused'):detail += '；'+result['paused']
            elif mode == 'review':
                result = await retag_weekly(usage=review_usage)
                status, detail = 'completed', result['detail']
            else:
                collected = organized = failed = remaining = 0
                if mode in ('both','collect'):
                    collected = await XSource().collect()
                if mode != 'collect':
                    org = await organize(force, retry_failed=mode=='retry', vision_only=mode=='vision')
                    organized, failed, remaining = org['organized'], org['failed'], org['remaining']
                status = 'completed'
                detail = f'读取 {collected} 条，整理 {organized} 条'
                if failed:
                    detail += f'，整理失败 {failed} 条（原文保留，可定位）'
                detail += f'，待整理 {remaining} 条；重复内容已去重'
                if mode != 'collect' and org.get('queued'):
                    detail += f'；本次范围尚余 {org["queued"]} 条，请继续同类任务'
                if mode == 'vision':
                    detail += '；图片补做成功的内容已重新列为待整理，点击仅整理可更新摘要'
            if mode in ('both','collect','backfill') and status == 'completed' and not (mode=='backfill' and result.get('enabled') is False):
                images = await media.archive_images()
                detail += f'；图片保存 {images["saved"]} 张，失败 {images["failed"]} 张，待保存 {images["remaining"]} 张'
                if images.get('paused'):detail += '；'+images['paused']
            if store.meta('stop_requested') == '1':
                status = 'stopped'
                detail += '；已停止，原文与进度保留'
        except (RequestLimit, RetagStopped) as e:
            status, detail = 'stopped', str(e)
        except Blocked as e:
            detail = str(e)
            store.setmeta('x_paused',detail)
            status = 'paused'
        except Exception as e:
            # Never expose remote response bodies or credential-bearing exception strings.
            status = 'failed'
            detail = str(e) if isinstance(e,RuntimeError) else f'任务失败（{type(e).__name__}），原文保留'
        with store.db() as c:
            metrics=metering.public() if mode in ('both','collect','backfill') else (review_usage or {})
            c.execute('UPDATE jobs SET status=?,detail=?,finished=?,metrics=? WHERE id=?',(status,detail,time.time(),store.dumps(metrics),job))
        if mode in ('both','collect','backfill'):store.setmeta('x_metrics_active','')


def category_additions(since=None, connection=None):
    if connection is None:
        with store.db() as c:
            return category_additions(since,c)
    c = connection
    if since is None:
        row = c.execute("SELECT value FROM meta WHERE key='visit_seen_seq'").fetchone()
        since = int(row[0]) if row else 0
    counts = {r[0]:r[1] for r in c.execute(
        "SELECT p.category,count(*) FROM classification_events e JOIN posts p ON p.key=e.post_key WHERE e.seq>? AND p.category!='' GROUP BY p.category",(max(0,since),))}
    return {'counts':counts,'since':max(0,since)}


class Visit(BaseModel):
    id: str = Field(pattern=r'^[a-f0-9]{32}$')


def begin_visit(body:Visit):
    # A retried request from this same page must not consume the unread window twice.
    with store.db() as c:
        c.execute('BEGIN IMMEDIATE')
        previous = c.execute('SELECT lower_seq,upper_seq FROM library_visits WHERE id=?',(body.id,)).fetchone()
        if previous:
            lower,upper = previous
        else:
            row = c.execute("SELECT value FROM meta WHERE key='visit_seen_seq'").fetchone()
            lower = int(row[0]) if row else 0
            upper = c.execute('SELECT COALESCE(MAX(seq),0) FROM classification_events').fetchone()[0]
            c.execute('INSERT INTO library_visits VALUES (?,?,?,?)',(body.id,lower,upper,time.time()))
            store.putmeta(c,'visit_seen_seq',upper)
        return {**category_additions(lower,c),'visit':body.id,'opened_through':upper}


def launch(mode, force=False, sources=None, limits=None, automatic=False):
    if lock.locked() or tasks:
        raise HTTPException(409,'已有任务在运行')
    store.setmeta('stop_requested','')
    store.setmeta('organize_progress','{}')
    task = asyncio.create_task(run(mode,force,sources,limits,automatic))
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def scheduler():
    if sync_at_hhmm():
        store.setmeta('next_run', next_run_at())
    elif not store.meta('next_run'):
        store.setmeta('next_run', time.time()+interval())
    if not store.meta('next_review'):
        store.setmeta('next_review', next_review_at())
    if not store.meta('next_backup'):store.setmeta('next_backup',next_backup_at())
    while True:
        if not first_run.configured():
            await asyncio.sleep(10)
            continue
        now = time.time()
        if now >= float(store.meta('next_run')):
            store.setmeta('next_run', next_run_at() if sync_at_hhmm() else time.time()+interval())
            if not store.meta('x_paused'):
                if lock.locked() or tasks:
                    # 定时到点但正有手动任务在跑：记下待补，任务结束后再跑，不打断手动。
                    store.setmeta('pending_sync', '1')
                else:
                    launch('both',automatic=True)
        if now >= float(store.meta('next_review')):
            store.setmeta('next_review', next_review_at())
            if weekly_enabled():
                store.setmeta('pending_review', '1')
        if store.meta('pending_sync') and not lock.locked() and not tasks and not store.meta('x_paused'):
            store.setmeta('pending_sync', '')
            launch('both',automatic=True)
        if weekly_enabled() and store.meta('pending_review') and not lock.locked() and not tasks:
            store.setmeta('pending_review', '')
            launch('review')
        if now>=float(store.meta('next_backup')):
            store.setmeta('next_backup',next_backup_at());store.setmeta('pending_backup','1')
        if store.meta('pending_backup') and not lock.locked() and not tasks:
            store.setmeta('pending_backup','');launch('backup')
        await asyncio.sleep(10)


@asynccontextmanager
async def lifespan(app):
    store.init()
    timer = asyncio.create_task(scheduler())
    yield
    timer.cancel()
    pending = list(tasks)
    for t in pending:
        t.cancel()
    await asyncio.gather(timer,*pending,return_exceptions=True)


app = FastAPI(title='Get_X_Favorites',lifespan=lifespan)
app.post('/api/visit')(begin_visit)


@app.middleware('http')
async def local_only(request: Request, call_next):
    host = request.headers.getlist('host')
    path = request.url.path
    if len(host) != 1 or not re.fullmatch(r'(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?', host[0]):
        return JSONResponse({'detail':'只允许通过本机地址访问'}, status_code=403)
    origin = request.headers.get('origin')
    if path.startswith('/api/') and (request.headers.get('sec-fetch-site') in {'cross-site', 'same-site'}
                                      or (origin is not None and origin != str(request.base_url).rstrip('/'))):
        return JSONResponse({'detail':'不允许跨站访问'}, status_code=403)
    if path.startswith('/api/') and getattr(app.state,'maintenance',False):
        return JSONResponse({'detail':'正在恢复资料，请稍后刷新'}, status_code=503)
    if path.startswith('/api/') and path != '/api/setup' and not first_run.configured():
        return JSONResponse({'detail':'请先完成首次配置'}, status_code=428)
    response = await call_next(request)
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['Referrer-Policy']='no-referrer'
    response.headers['Cache-Control']='no-store'
    response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; frame-ancestors 'none'"
    return response


@app.get('/api/setup')
def setup_status():
    return {'configured': first_run.configured(), 'callback': first_run.CALLBACK,
            'x_connected': public_status()['mode'] == 'oauth'}


@app.post('/api/setup', status_code=201)
async def save_setup(request: Request):
    if request.headers.get('origin') != str(request.base_url).rstrip('/'):
        raise HTTPException(403, '请从本机配置页面操作')
    if request.headers.get('content-type', '').split(';',1)[0].lower() != 'application/json':
        raise HTTPException(415, '配置只接受 JSON')
    try:
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 4096:
                raise HTTPException(413, '配置过长')
            body.extend(chunk)
        first_run.create(json.loads(body))
    except FileExistsError:
        raise HTTPException(409, '配置已保存；请刷新网页') from None
    except (ValueError, UnicodeError):
        raise HTTPException(422, '请填写三个有效字段，不要输入空格或换行') from None
    except OSError:
        raise HTTPException(500, '无法保存配置，请检查数据目录权限') from None
    store.setmeta('x_paused', '首次配置已保存；请连接 X，确认读取费用后再解除暂停。')
    return {'configured': True, 'callback': first_run.CALLBACK, 'x_connected': False}


@app.post('/api/setup/x')
async def begin_x(request: Request):
    if str(request.base_url).rstrip('/') != first_run.ORIGIN or request.headers.get('origin') != first_run.ORIGIN:
        raise HTTPException(403, '请使用 http://127.0.0.1:8088 打开 Get_X_Favorites 后连接 X')
    data = first_run.read()
    flow = xoauth.Authorization(data['x_client_id'], callback=first_run.CALLBACK)
    app.state.pending_x = flow
    return {'url': flow.url}


@app.get(first_run.PATH)
async def finish_x(request: Request):
    if str(request.base_url).rstrip('/') != first_run.ORIGIN:
        raise HTTPException(403, '回调地址不匹配')
    flow = getattr(app.state, 'pending_x', None)
    if flow is None or not first_run.configured():
        return RedirectResponse('/?x=retry', status_code=303)
    try:
        code = flow.consume(str(request.url))
    except xoauth.OAuthError:
        return RedirectResponse('/?x=retry', status_code=303)
    app.state.pending_x = None
    data = first_run.read()
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False,
                                     proxy=os.getenv('X_PROXY_URL') or None) as client:
            credentials = await xoauth.exchange(client, data['x_client_id'], data['x_client_secret'],
                                               code, flow.verifier, callback=first_run.CALLBACK)
        await xoauth.import_bundle(credentials)
    except (xoauth.OAuthError, OSError, ValueError):
        return RedirectResponse('/?x=retry', status_code=303)
    return RedirectResponse('/?x=connected', status_code=303)


@app.get('/')
def home():
    return FileResponse(Path(__file__).with_name('index.html'))


@app.get('/ui.js')
def script():
    return FileResponse(Path(__file__).with_name('ui.js'),media_type='text/javascript')


@app.get('/ui.css')
def style():
    return FileResponse(Path(__file__).with_name('ui.css'),media_type='text/css')


@app.get('/health')
def health():
    return {'status':'ok'}


@app.get('/api/status')
def status(visit_since:int | None=None):
    with store.db() as c:
        jobs = [dict(r) for r in c.execute('SELECT * FROM jobs ORDER BY id DESC LIMIT 15')]
    oauth = public_status()
    return {'running':lock.locked() or bool(tasks),'paused':store.meta('x_paused'),
            'next_run':store.meta('next_run'),'interval_hours':interval()/3600,'sync_at':sync_at_hhmm(),
            'x_configured':oauth['configured'], 'x_authorization':oauth,
            'deepseek_configured':bool(first_run.deepseek_key()),
            'vision_enabled':os.getenv('ENABLE_VISION','false').lower()=='true',
            'zhipu_configured':bool(os.getenv('ZHIPU_API_KEY')),'jobs':jobs,
            'backfill':backfill_status(),
            'review':review_report(), 'next_review':store.meta('next_review'), 'weekly_enabled':weekly_enabled(), 'review_plan':review_plan(),
            'organize_progress':json.loads(store.meta('organize_progress','{}')),
            'processing':processing_status(), 'categories':category_counts(), 'category_additions':category_additions(visit_since), 'media_archive':media.status(),'folders':library.folders(),'backups':backups.listing(),'metering':metering.public()}


@app.get('/api/posts')
def posts(q:str='',kind:Literal['','bookmark','repost','quote']='',limit:int=50,offset:int=0,category:str='',
          author:str='',tag:str='',after:datetime.date|None=None,before:datetime.date|None=None,
          reading:Literal['','unread','read','later']='',image:Literal['','has','saved','missing']='',
          failed:bool=False,pinned:bool=False,folder:int|None=None,new_since:int|None=None,
          sort:Literal['recent','oldest','updated']='recent'):
    return store.search(q[:200],kind,max(1,min(limit,100)),max(0,offset),category[:80],author=author[:100],tag=tag[:100],after=after,before=before,reading=reading,image=image,failed=failed,pinned=pinned,folder=folder,new_since=new_since,sort=sort)


class Preferences(BaseModel):
    note:str|None=Field(default=None,max_length=20000)
    pinned:bool|None=None
    read:bool|None=None
    later:bool|None=None
    folders:list[int]|None=Field(default=None,max_length=100)


@app.patch('/api/posts/{platform}/{id}/preferences')
def update_preferences(platform:str,id:str,body:Preferences):
    if lock.locked() or tasks:raise HTTPException(409,'任务正在运行，请完成后再保存个人记录')
    try:return library.update(platform+':'+id,body.model_dump(exclude_none=True))
    except KeyError:raise HTTPException(404,'帖子不存在') from None
    except ValueError as e:raise HTTPException(422,str(e)) from None


class Folder(BaseModel):
    name:str=Field(min_length=1,max_length=60)


@app.post('/api/folders')
def create_folder(body:Folder):
    name=body.name.strip()
    if not name:raise HTTPException(422,'请填写收藏夹名称')
    if lock.locked() or tasks:raise HTTPException(409,'请等待当前任务完成')
    with store.db() as c:
        c.execute('INSERT OR IGNORE INTO folders(name) VALUES (?)',(name,))
        return dict(c.execute('SELECT * FROM folders WHERE name=?',(name,)).fetchone())


@app.patch('/api/folders/{id}')
def rename_folder(id:int,body:Folder):
    if lock.locked() or tasks:raise HTTPException(409,'请等待当前任务完成')
    name=body.name.strip()
    if not name:raise HTTPException(422,'请填写收藏夹名称')
    try:
        with store.db() as c:
            if not c.execute('SELECT 1 FROM folders WHERE id=?',(id,)).fetchone():raise HTTPException(404,'收藏夹不存在')
            c.execute('UPDATE folders SET name=? WHERE id=?',(name,id))
    except __import__('sqlite3').IntegrityError:raise HTTPException(409,'收藏夹名称已存在') from None
    return {'id':id,'name':name}


@app.get('/api/backups')
def list_backups():return backups.listing()


@app.get('/api/backups/{name}/download')
def download_backup(name:str):
    try:p=backups.path_for(name)
    except backups.BackupError as e:raise HTTPException(404,str(e)) from None
    return FileResponse(p,media_type='application/zip',filename=name)


@app.post('/api/backups/{name}/verify')
async def verify_backup(name:str):
    if lock.locked() or tasks:raise HTTPException(409,'请等待当前任务完成')
    async with lock:
        try:return await asyncio.to_thread(backups.validate,backups.path_for(name))
        except backups.BackupError as e:raise HTTPException(422,str(e)) from None


class Restore(BaseModel):
    confirmation:Literal['RESTORE']


@app.post('/api/backups/{name}/restore')
async def restore_backup(name:str,body:Restore):
    if lock.locked() or tasks:raise HTTPException(409,'请等待当前任务完成')
    async with lock:
        app.state.maintenance=True
        try:
            result=await asyncio.to_thread(backups.restore,backups.path_for(name))
            store.setmeta('next_run',next_run_at());store.setmeta('next_backup',next_backup_at());store.setmeta('pending_backup','')
            return result
        except backups.BackupError as e:raise HTTPException(422,str(e)) from None
        finally:app.state.maintenance=False


@app.post('/api/backups/upload')
async def upload_backup(request:Request):
    if lock.locked() or tasks:raise HTTPException(409,'请等待当前任务完成')
    async with lock:
        name='kb-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'-'+secrets.token_hex(4)+'.zip'
        p=backups.directory()/name;temporary=p.with_suffix('.partial');size=0
        try:
            with temporary.open('wb') as f:
                temporary.chmod(0o600)
                async for chunk in request.stream():
                    size+=len(chunk)
                    if size>int(os.getenv('BACKUP_MAX_BYTES',str(2*1024**3))):raise HTTPException(413,'备份超过大小上限')
                    f.write(chunk)
            report=await asyncio.to_thread(backups.validate,temporary)
            os.replace(temporary,p)
            return {'name':name,**report}
        except backups.BackupError as e:raise HTTPException(422,str(e)) from None
        finally:temporary.unlink(missing_ok=True)


class Price(BaseModel):
    per_post:float|None=Field(default=None,ge=0,le=100)


@app.put('/api/metering/price')
def price(body:Price):
    store.setmeta('x_estimate_per_post','' if body.per_post is None else str(body.per_post))
    return metering.public()


def category_counts():
    with store.db() as c:
        return {r[0]:r[1] for r in c.execute('SELECT category,count(*) FROM posts GROUP BY category ORDER BY category')}


def processing_status():
    with store.db() as c:
        row = c.execute("SELECT sum(organize_error!=''),sum(vision_error!=''),sum(EXISTS (SELECT 1 FROM json_each(posts.media) WHERE json_extract(value,'$.type')='photo') AND vision_hash!=content_hash) FROM posts").fetchone()
    return dict(zip(('text_failed','vision_failed','vision_pending'),[int(v or 0) for v in row]))


class Job(BaseModel):
    mode: Literal['both','collect','organize','backfill','retry','vision','archive','backup','review'] = 'both'
    force: bool = False
    sources: list[Literal['bookmarks','timeline']] | None = Field(default=None,min_length=1,max_length=2)
    max_posts: int | None = Field(default=None,ge=0,le=100000)
    max_requests: int | None = Field(default=None,ge=1,le=1000)


@app.post('/api/jobs',status_code=202)
async def jobs(body:Job):
    launch(body.mode,body.force,body.sources,{'max_posts':body.max_posts,'max_requests':body.max_requests})
    return {'status':'accepted'}


@app.post('/api/stop')
def stop():
    store.setmeta('stop_requested','1')
    return {'detail':'已请求停止；等待当前请求或当前页完成，进度保留'}


@app.post('/api/media/resume')
def resume_media():
    store.setmeta('media_paused','')
    return {'detail':'图片暂停已解除，请点击补存图片验证；不会自动请求 X 数据接口'}


@app.get('/api/media/{id}')
def local_image(id:str):
    if not re.fullmatch(r'[0-9a-f]{64}',id):raise HTTPException(404,'图片不存在')
    with store.db() as c:
        row=c.execute("SELECT * FROM media_assets WHERE id=? AND state='ready'",(id,)).fetchone()
    path=media.safe_blob(row['path']) if row else None
    if path is None:raise HTTPException(404,'本地图片不存在，请补存')
    return FileResponse(path,media_type=row['mime'],headers={'Content-Disposition':'inline'})


@app.get('/api/post-archive/{platform}/{id}')
def download_post_archive(platform:str,id:str):
    key=platform+':'+id
    with store.db() as c:
        row=c.execute('SELECT d.body,p.raw FROM post_documents d JOIN posts p ON p.key=d.post_key WHERE d.post_key=?',(key,)).fetchone()
        if not row:raise HTTPException(404,'原帖不存在')
        document=documents.hydrate(c,json.loads(row['body']))
    files={}
    for b in documents.walk(document['blocks']):
        if b['type']=='image' and b.get('state')=='ready':
            path=media.safe_blob(b['local_path'].split('/')[-1])
            if path:files[path.name]=path;b['bundle_path']='images/'+path.name
    if sum(p.stat().st_size for p in files.values())>200*1024*1024:raise HTTPException(413,'单帖图片超过导出大小限制，请使用 NAS 归档目录')
    folder=Path(os.getenv('DATA_DIR','./data'))/'exports';folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    with tempfile.NamedTemporaryFile(suffix='.zip',dir=folder,delete=False) as f:path=Path(f.name)
    try:
        with zipfile.ZipFile(path,'w',zipfile.ZIP_DEFLATED) as z:
            z.writestr('index.html',documents.render_html(document).replace('../../../media/blobs/','images/'))
            z.writestr('post.json',store.dumps(document));z.writestr('original.json',row['raw'])
            for name,image in files.items():z.write(image,'images/'+name)
    except Exception:
        path.unlink(missing_ok=True);raise
    return FileResponse(path,media_type='application/zip',filename='post-archive.zip',background=BackgroundTask(path.unlink,missing_ok=True))


@app.post('/api/resume')
async def resume():
    store.setmeta('x_paused','')
    return {'status':'ready','detail':'暂停已解除，请手动更新验证权限'}


@app.get('/api/review')
def review():
    return review_report()


class WeeklySettings(BaseModel):
    enabled: bool


@app.patch('/api/review/settings')
async def weekly_settings(body: WeeklySettings):
    with store.db() as c:
        store.putmeta(c,'weekly_tag_enabled','1' if body.enabled else '0')
        if not body.enabled:
            store.putmeta(c,'pending_review','')
    return {'enabled':body.enabled}


@app.get('/api/review/prompts')
def review_prompts():
    return {name:topic_model.prompt(name) for name in ('organize_post','weekly_topics','weekly_tags')}


class Import(BaseModel):
    source: Literal['bookmarks','timeline']
    account: str = Field(min_length=1,max_length=100)
    page: dict


@app.post('/api/import')
async def import_page(request:Request):
    if int(request.headers.get('content-length','0')) > 5_000_000:
        raise HTTPException(413,'文件不超过 5 MB')
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw)>5_000_000:
            raise HTTPException(413,'文件不超过 5 MB')
    if lock.locked() or tasks:
        raise HTTPException(409,'请等待当前任务完成')
    try:
        body = Import.model_validate_json(raw)
        count = ingest_page(body.page,body.source,body.account)
    except (ValueError,KeyError,TypeError,Blocked):
        raise HTTPException(422,'导入格式无效或数据包含错误；请参考 README 的 JSON 结构') from None
    return {'read':count}


@app.get('/api/export')
def export():
    with store.db() as c:
        return {'posts':[dict(r) for r in c.execute('SELECT * FROM posts')],
                'activities':[dict(r) for r in c.execute('SELECT * FROM activities')],
                'originals':[dict(r) for r in c.execute('SELECT * FROM originals')],
                'documents':[dict(r) for r in c.execute('SELECT * FROM post_documents')],
                'media_assets':[dict(r) for r in c.execute('SELECT * FROM media_assets')]}
