from app import first_run
"""Temporary SQLite + mocked CDN responses. No paid APIs or real X requests."""
import asyncio
import base64
import io
import json
from pathlib import Path
import zipfile
import httpx
import pytest
from fastapi.testclient import TestClient
from app import store,documents,media
from app.main import app
from app.sources import ingest_page_stats
from test_backfill import isolated

PNG=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a+GQAAAAASUVORK5CYII=')


def insert(photos=3):
    names=['a','b','q'][:photos]
    body={'data':[{'id':'100','author_id':'1','text':'第一段\n\n第二段 <script>alert(1)</script>',
                   'attachments':{'media_keys':[n for n in names if n!='q']},
                   'referenced_posts':[{'id':'9','type':'quoted'}]}],
          'includes':{'users':[{'id':'1','username':'demo'}],
                      'posts':[{'id':'9','text':'引用原文\n第二行','attachments':{'media_keys':['q'] if 'q' in names else []}}],
                      'media':[{'media_key':n,'type':'photo','url':'https://pbs.twimg.com/media/'+n+'.png','alt_text':'图片 '+n} for n in names]}}
    ingest_page_stats(body,'bookmarks','1')
    return body


def archive(handler=None,retry=False):
    def ok(r):
        assert 'authorization' not in r.headers and 'cookie' not in r.headers
        return httpx.Response(200,content=PNG,headers={'content-type':'image/png'})
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler or ok),follow_redirects=True) as c:
            return await media.archive_images(c,retry)
    return asyncio.run(go())


def test_main_and_quoted_images_order_local_files_and_html(tmp_path):
    raw=insert();result=archive()
    assert result['saved']==3 and result['failed']==0
    post=store.search()['items'][0];doc=post['document']
    assert [b['type'] for b in doc['blocks']]==['text','image','image','quote']
    images=[b for b in documents.walk(doc['blocks']) if b['type']=='image']
    assert [b['media_key'] for b in images]==['a','b','q']
    assert all(b['state']=='ready' and b['local_url'].startswith('/api/media/') for b in images)
    blobs=list(media.blob_root().glob('*.png'))
    assert len(blobs)==1 and blobs[0].read_bytes()==PNG  # byte-level dedup across URLs
    folder=tmp_path/'posts'/'x'/'100'
    saved=json.loads((folder/'post.json').read_text());assert saved['blocks'][0]['text']==raw['data'][0]['text']
    html=(folder/'index.html').read_text()
    assert html.count('<img ')==3 and '引用原文' in html
    assert '&lt;script&gt;' in html and '<script>' not in html
    assert (folder/('../../../'+images[0]['local_path'])).resolve().is_file()


def test_repeated_download_is_noop_and_does_not_dirty_ai():
    insert(1)
    with store.db() as c:c.execute("UPDATE posts SET category='AI与开发',organized_hash=content_hash")
    before=store.search()['items'][0]
    assert archive()['saved']==1
    def fail(r):raise AssertionError('must reuse saved image')
    assert archive(fail)['saved']==0
    after=store.search()['items'][0]
    assert before['content_hash']==after['content_hash']==after['organized_hash']
    with store.db() as c:assert c.execute('SELECT count(*) FROM classification_events').fetchone()[0]==1


def test_403_pauses_without_auto_retry_and_explicit_resume_works():
    insert();calls=[]
    def denied(r):calls.append(r);return httpx.Response(403)
    result=archive(denied)
    assert result['paused'] and len(calls)==1
    assert archive(denied,retry=True)['paused'] and len(calls)==1
    store.setmeta('media_paused','')
    assert archive(retry=True)['saved']==3


def test_404_is_recorded_without_losing_order_then_retry():
    insert()
    def missing(r):return httpx.Response(404) if r.url.path.endswith('/a.png') else httpx.Response(200,content=PNG,headers={'content-type':'image/png'})
    result=archive(missing)
    assert result['failed']==1 and result['saved']==2 and not result['paused']
    images=[b for b in documents.walk(store.search()['items'][0]['document']['blocks']) if b['type']=='image']
    assert [b['media_key'] for b in images]==['a','b','q'] and images[0]['state']=='failed'
    assert archive(retry=True)['saved']==1


def test_redirect_is_not_followed_even_if_client_default_allows_it():
    insert(1);calls=[]
    def redirect(r):
        calls.append(str(r.url));return httpx.Response(302,headers={'location':'http://127.0.0.1/private'})
    assert archive(redirect)['paused'] and len(calls)==1


def test_non_image_response_pauses_without_writing_html_as_image():
    insert(1)
    assert archive(lambda r:httpx.Response(200,content=b'<html>verification</html>',headers={'content-type':'text/html'}))['paused']
    assert not list(media.blob_root().glob('*'))


def test_size_limit_cleans_partial_files(monkeypatch):
    insert(1);monkeypatch.setenv('MEDIA_MAX_BYTES','10')
    result=archive()
    assert result['failed']==1 and not result['paused']
    assert not list(media.blob_root().glob('*'))


def test_unapproved_url_is_never_requested():
    body=insert(1)
    body['includes']['media'][0]['url']='https://pbs.twimg.com@127.0.0.1/private'
    ingest_page_stats(body,'bookmarks','1')
    def fail(r):raise AssertionError('unapproved request')
    assert archive(fail)['saved']==0
    assert media.status()['counts']['blocked']==1


def test_missing_local_file_is_redownloaded():
    insert(1);archive()
    list(media.blob_root().glob('*.png'))[0].unlink()
    assert archive()['saved']==1


def test_stop_keeps_pending_work():
    insert(1);store.setmeta('stop_requested','1')
    def fail(r):raise AssertionError('stopped')
    result=archive(fail)
    assert result['saved']==0 and result['remaining']==1


def test_local_image_and_portable_archive_require_auth_and_contain_bytes():
    insert();archive()
    image=next(b for b in documents.walk(store.search()['items'][0]['document']['blocks']) if b['type']=='image')
    with TestClient(app,base_url='http://127.0.0.1:8088') as c:
        assert c.get(image['local_url']).status_code==428
        assert c.get('/api/post-archive/x/100').status_code==428
        first_run.create(dict(deepseek_key='fixture-ai',x_client_id='fixture-id',x_client_secret='fixture-secret'))
        headers={'Authorization':'Bearer '+__import__('os').environ['APP_ACCESS_TOKEN']}
        r=c.get(image['local_url'],headers=headers)
        assert r.status_code==200 and r.content==PNG and r.headers['content-type'].startswith('image/png')
        assert c.get('/api/media/'+'a'*64,headers=headers).status_code==404
        r=c.get('/api/post-archive/x/100',headers=headers)
        assert r.status_code==200
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            names=z.namelist();assert 'index.html' in names and 'post.json' in names and 'original.json' in names
            local=[n for n in names if n.startswith('images/')]
            assert len(local)==1 and z.read(local[0])==PNG
            assert 'src="images/' in z.read('index.html').decode()
        exports=Path(__import__('os').environ['DATA_DIR'])/'exports'
        assert not list(exports.glob('*.zip'))  # response completion removes temporary exports


def test_path_traversal_and_symlink_cannot_be_served(tmp_path):
    assert media.safe_blob('../knowledge.sqlite3') is None
    root=media.blob_root();root.mkdir(parents=True)
    target=tmp_path/'private';target.write_text('private')
    (root/('a'*64+'.png')).symlink_to(target)
    assert media.safe_blob('a'*64+'.png') is None


def test_existing_rows_backfill_documents_without_changing_originals():
    insert(1)
    with store.db() as c:
        c.execute('DELETE FROM post_media');c.execute('DELETE FROM post_documents')
        count=c.execute('SELECT count(*) FROM originals').fetchone()[0]
    store.init()
    p=store.search()['items'][0]
    assert p['document']['blocks'][1]['state']=='pending'
    with store.db() as c:assert c.execute('SELECT count(*) FROM originals').fetchone()[0]==count


def test_paused_archive_job_never_calls_x_or_ai(monkeypatch,tmp_path):
    import app.main as main
    insert(1);store.setmeta('media_paused','图片服务 HTTP 403；等待人工检查')
    async def forbidden(*args,**kwargs):raise AssertionError('must not call X or AI or CDN')
    monkeypatch.setattr(main.XSource,'collect',forbidden)
    monkeypatch.setattr(main,'organize',forbidden)
    monkeypatch.setattr(media,'download',forbidden)
    asyncio.run(main.run('archive'))
    with store.db() as c:assert c.execute('SELECT status FROM jobs ORDER BY id DESC LIMIT 1').fetchone()[0]=='paused'
    assert (tmp_path/'posts/x/100/index.html').is_file()
    assert media.status()['counts']['pending']==1
