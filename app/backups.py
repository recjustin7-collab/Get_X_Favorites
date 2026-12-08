"""Versioned private data backups and checked, reversible restores. No network access."""
import hashlib
import json
import os
from pathlib import Path,PurePosixPath
import secrets
import shutil
import sqlite3
import stat
import re
import tempfile
import time
import zipfile
from . import store


class BackupError(RuntimeError):pass


def root():return Path(os.getenv('DATA_DIR','./data'))
def directory():
    p=root()/'backups';p.mkdir(parents=True,exist_ok=True,mode=0o700);return p


def path_for(name):
    import re
    if not re.fullmatch(r'kb-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}\.zip',name):raise BackupError('备份名称无效')
    p=directory()/name
    if not p.is_file() or p.is_symlink():raise BackupError('备份不存在')
    return p


def digest_file(p):
    h=hashlib.sha256()
    with p.open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
    return h.hexdigest()


def snapshot_database(target):
    src=sqlite3.connect(root()/'knowledge.sqlite3');dst=sqlite3.connect(target)
    try:src.backup(dst)
    finally:dst.close();src.close()
    target.chmod(0o600)


def create(include_auth=True,keep=True):
    output=directory()/('kb-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'-'+secrets.token_hex(4)+'.zip')
    partial=output.with_suffix('.partial')
    with tempfile.TemporaryDirectory(prefix='.backup-',dir=root()) as temp:
        temp=Path(temp);db=temp/'knowledge.sqlite3';snapshot_database(db)
        files={'knowledge.sqlite3':db}
        for dirname in ('media','posts'):
            for p in (root()/dirname).rglob('*'):
                if p.is_file() and not p.is_symlink() and not p.name.startswith('.'):files[p.relative_to(root()).as_posix()]=p
        if include_auth and (root()/'x-oauth.json').is_file() and not (root()/'x-oauth.json').is_symlink():files['x-oauth.json']=root()/'x-oauth.json'
        limit=int(os.getenv('BACKUP_MAX_BYTES',str(2*1024**3)))
        if sum(p.stat().st_size for p in files.values())>limit:raise BackupError('备份超过当前大小上限，请检查本地设置')
        with sqlite3.connect(db) as c:posts=c.execute('SELECT count(*) FROM posts').fetchone()[0]
        manifest={'version':1,'created_at':time.time(),'posts':posts,'includes_auth':'x-oauth.json' in files,'files':{n:digest_file(p) for n,p in files.items()}}
        try:
            with zipfile.ZipFile(partial,'w',zipfile.ZIP_DEFLATED) as z:
                for name,p in files.items():z.write(p,name)
                z.writestr('manifest.json',json.dumps(manifest,ensure_ascii=False,sort_keys=True))
            partial.chmod(0o600);os.replace(partial,output)
            validate(output)
        except Exception:
            partial.unlink(missing_ok=True);output.unlink(missing_ok=True);raise
    if keep:
        maximum=max(2,int(os.getenv('BACKUP_KEEP','7')))
        for old in sorted(directory().glob('kb-*.zip'),key=lambda p:p.stat().st_mtime,reverse=True)[maximum:]:old.unlink()
    return {'name':output.name,'size':output.stat().st_size,'posts':posts,'verified':True,'includes_auth':manifest['includes_auth']}


def _extract_checked(path,target):
    maximum=int(os.getenv('BACKUP_MAX_BYTES',str(2*1024**3)))
    try:
        with zipfile.ZipFile(path) as z:
            entries=z.infolist();names=[i.filename for i in entries]
            if len(names)!=len(set(names)) or len(names)>100000:raise BackupError('备份含重复或过多文件')
            if sum(i.file_size for i in entries)>maximum:raise BackupError('备份展开大小超限')
            if 'manifest.json' not in names:raise BackupError('备份缺少清单')
            for info in entries:
                name=info.filename;parts=PurePosixPath(name)
                allowed=name in ('manifest.json','knowledge.sqlite3','x-oauth.json') or name.startswith(('media/blobs/','posts/'))
                if str(parts)!=name or not allowed or parts.is_absolute() or '..' in parts.parts or '\\' in name or info.is_dir() or stat.S_ISLNK(info.external_attr>>16):raise BackupError('备份包含不安全路径')
            if z.getinfo('manifest.json').file_size>10*1024*1024:raise BackupError('备份清单过大')
            manifest=json.loads(z.read('manifest.json'))
            if not isinstance(manifest,dict) or not isinstance(manifest.get('files'),dict) or not isinstance(manifest.get('posts'),int):raise BackupError('备份清单格式无效')
            if manifest.get('version')!=1 or set(names)!=(set(manifest.get('files',{}))|{'manifest.json'}):raise BackupError('备份文件与清单不一致')
            for name,expected in manifest['files'].items():
                if not isinstance(expected,str) or not re.fullmatch(r'[0-9a-f]{64}',expected):raise BackupError('备份校验值无效')
                destination=target/name;destination.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
                h=hashlib.sha256()
                with z.open(name) as src,destination.open('wb') as dst:
                    for data in iter(lambda:src.read(1024*1024),b''):h.update(data);dst.write(data)
                destination.chmod(0o600)
                if h.hexdigest()!=expected:raise BackupError('备份文件校验失败')
    except (zipfile.BadZipFile,KeyError,ValueError,TypeError,OSError) as e:
        if isinstance(e,BackupError):raise
        raise BackupError('备份无法读取或已损坏') from None
    db=target/'knowledge.sqlite3'
    if not db.is_file():raise BackupError('备份缺少数据库')
    try:
        with sqlite3.connect('file:'+str(db)+'?mode=ro',uri=True) as c:
            if c.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or c.execute('PRAGMA foreign_key_check').fetchone():raise BackupError('数据库完整性检查失败')
            posts=c.execute('SELECT count(*) FROM posts').fetchone()[0]
            if posts!=manifest['posts']:raise BackupError('帖子数量与清单不一致')
            images=c.execute("SELECT path,sha256 FROM media_assets WHERE state='ready'").fetchall()
            for name,digest in images:
                if not re.fullmatch(r'[0-9a-f]{64}\.(jpg|png|webp|gif)',name or ''):raise BackupError('备份含无效图片路径')
                path=target/'media'/'blobs'/name
                if not path.is_file() or digest_file(path)!=digest:raise BackupError('已归档图片缺失或校验失败')
    except sqlite3.Error:raise BackupError('备份数据库无效') from None
    return {'posts':posts,'images':len(images),'files':len(manifest['files']),'includes_auth':manifest.get('includes_auth',False)}


def validate(path):
    with tempfile.TemporaryDirectory(prefix='.restore-check-',dir=root()) as temp:
        result=_extract_checked(path,Path(temp))
    return {**result,'verified':True}


def listing():
    result=[]
    for p in sorted(directory().glob('kb-*.zip'),key=lambda p:p.stat().st_mtime,reverse=True):
        try:
            with zipfile.ZipFile(p) as z:m=json.loads(z.read('manifest.json'))
            result.append({'name':p.name,'size':p.stat().st_size,'created_at':m['created_at'],'posts':m['posts'],'includes_auth':m.get('includes_auth',False)})
        except (OSError,ValueError,KeyError,TypeError,zipfile.BadZipFile):continue
    return result


def restore(path):
    # Stage and validate everything before touching live data, and keep a full undo snapshot.
    with tempfile.TemporaryDirectory(prefix='.restore-',dir=root()) as temp:
        stage=Path(temp);verified=_extract_checked(path,stage)
        previous=create(include_auth=True,keep=False)
        previous_file=path_for(previous['name'])
        old=stage/'old';old.mkdir()
        moved=[];auth_old=(root()/'x-oauth.json').read_bytes() if (root()/'x-oauth.json').is_file() else None
        try:
            for name in ('media','posts'):
                source=root()/name
                if source.exists():os.replace(source,old/name)
                moved.append(name)
                replacement=stage/name
                if replacement.exists():os.replace(replacement,source)
                else:source.mkdir(mode=0o700)
            with sqlite3.connect(stage/'knowledge.sqlite3') as src,sqlite3.connect(root()/'knowledge.sqlite3') as dst:src.backup(dst)
            if verified['includes_auth']:
                auth=root()/'x-oauth.json';os.replace(stage/'x-oauth.json',auth);auth.chmod(0o600)
            store.init()
            store.setmeta('x_paused','资料已恢复，请核对来源和额度后解除采集暂停')
            for k in ('pending_sync','pending_review'):store.setmeta(k,'')
        except Exception:
            for name in moved:
                current=root()/name
                if current.exists():shutil.rmtree(current)
                if (old/name).exists():os.replace(old/name,current)
            with tempfile.TemporaryDirectory(prefix='.undo-',dir=root()) as undo:
                _extract_checked(previous_file,Path(undo))
                with sqlite3.connect(Path(undo)/'knowledge.sqlite3') as src,sqlite3.connect(root()/'knowledge.sqlite3') as dst:src.backup(dst)
            if auth_old is not None:(root()/'x-oauth.json').write_bytes(auth_old);(root()/'x-oauth.json').chmod(0o600)
            else:(root()/'x-oauth.json').unlink(missing_ok=True)
            raise BackupError('恢复失败，已回滚到恢复前状态') from None
    return {**verified,'restored':True,'undo_backup':previous['name']}
