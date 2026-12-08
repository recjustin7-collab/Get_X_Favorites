from app import first_run
import io
import json
from pathlib import Path
import sqlite3
import zipfile
import pytest
from fastapi.testclient import TestClient
from app import store,backups,library,media
from app.main import app
from test_backfill import isolated
from test_media import insert,archive


def seed():
    insert(1);archive()
    library.update('x:100',{'note':'需要保留的个人笔记','pinned':True,'read':True})
    return backups.create()


def test_full_backup_and_isolated_restore_validation(tmp_path):
    b=seed();path=backups.path_for(b['name'])
    assert b['verified'] and b['posts']==1
    before=store.search()['items'][0]
    report=backups.validate(path)
    assert report['posts']==1 and report['images']==1
    assert store.search()['items'][0]['preferences']==before['preferences']
    with zipfile.ZipFile(path) as z:
        assert 'knowledge.sqlite3' in z.namelist()
        assert any(p.startswith('media/blobs/') for p in z.namelist())
        assert any(p.startswith('posts/x/100/') for p in z.namelist())
        assert not any(p.startswith(('backups/','exports/')) for p in z.namelist())
    assert not list(tmp_path.glob('.restore-check-*'))


def test_real_restore_reverts_edits_and_keeps_undo_copy(tmp_path):
    b=seed();library.update('x:100',{'note':'恢复后应消失'})
    image=next(media.blob_root().glob('*.png'));image.unlink()
    # Restore refuses an invalid pre-restore state rather than create an unverified undo backup.
    with pytest.raises(backups.BackupError):backups.restore(backups.path_for(b['name']))
    assert store.search()['items'][0]['preferences']['note']=='恢复后应消失'
    archive()  # repair missing file, then restore a valid source state
    report=backups.restore(backups.path_for(b['name']))
    assert report['restored'] and backups.path_for(report['undo_backup']).is_file()
    p=store.search()['items'][0]
    assert p['preferences']['note']=='需要保留的个人笔记' and p['preferences']['pinned']
    assert media.safe_blob(p['document']['blocks'][1]['local_path'].split('/')[-1])
    assert store.meta('x_paused')


def test_hash_corruption_and_unsafe_archive_are_rejected(tmp_path):
    b=seed();source=backups.path_for(b['name']);bad=tmp_path/'bad.zip'
    with zipfile.ZipFile(source) as src,zipfile.ZipFile(bad,'w') as dst:
        for name in src.namelist():dst.writestr(name,b'corrupt' if name=='knowledge.sqlite3' else src.read(name))
    with pytest.raises(backups.BackupError):backups.validate(bad)
    with zipfile.ZipFile(bad,'w') as z:
        z.writestr('../escaped',b'no');z.writestr('manifest.json','{}')
    with pytest.raises(backups.BackupError):backups.validate(bad)
    assert not (tmp_path.parent/'escaped').exists()


def test_backup_auth_is_optional_and_retention_bounded(tmp_path,monkeypatch):
    insert(1);archive();(tmp_path/'x-oauth.json').write_text('{"private":"test-only"}')
    noauth=backups.create(include_auth=False)
    assert not noauth['includes_auth']
    monkeypatch.setenv('BACKUP_KEEP','2')
    for _ in range(3):backups.create()
    assert len(backups.listing())==2
    assert all(item['includes_auth'] for item in backups.listing())


def test_backup_api_requires_auth_and_upload_does_not_restore(tmp_path):
    import os
    token=os.environ['APP_ACCESS_TOKEN']
    with TestClient(app,base_url='http://127.0.0.1:8088') as c:
        b=seed();headers={'Authorization':'Bearer '+token};name=b['name']
        assert c.get('/api/backups/'+name+'/download').status_code==428
        first_run.create(dict(deepseek_key='fixture-ai',x_client_id='fixture-id',x_client_secret='fixture-secret'))
        r=c.post('/api/backups/'+name+'/verify',headers=headers);assert r.status_code==200 and r.json()['images']==1
        contents=backups.path_for(name).read_bytes()
        library.update('x:100',{'note':'导入备份不应覆盖这条'})
        r=c.post('/api/backups/upload',content=contents,headers={**headers,'Content-Type':'application/zip'})
        assert r.status_code==200 and r.json()['verified']
        assert store.search()['items'][0]['preferences']['note']=='导入备份不应覆盖这条'
        assert c.post('/api/backups/'+name+'/restore',json={},headers=headers).status_code==422
        r=c.post('/api/backups/'+name+'/restore',json={'confirmation':'RESTORE'},headers=headers)
        assert r.status_code==200 and r.json()['restored']
        assert store.search()['items'][0]['preferences']['note']=='需要保留的个人笔记'


def test_restore_failure_rolls_back_media_database_and_auth(tmp_path,monkeypatch):
    (tmp_path/'x-oauth.json').write_text('{"mock":"private-test-only"}')
    b=seed();(tmp_path/'x-oauth.json').unlink();library.update('x:100',{'note':'当前内容必须回滚保留'})
    real=store.init
    def fail_init():raise RuntimeError('simulated post-restore failure')
    monkeypatch.setattr(store,'init',fail_init)
    with pytest.raises(backups.BackupError):backups.restore(backups.path_for(b['name']))
    monkeypatch.setattr(store,'init',real)
    assert store.search()['items'][0]['preferences']['note']=='当前内容必须回滚保留'
    assert len(list(media.blob_root().glob('*.png')))==1
    assert not (tmp_path/'x-oauth.json').exists()
