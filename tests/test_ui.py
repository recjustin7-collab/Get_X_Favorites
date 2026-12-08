"""Opt-in UI verification against an isolated local app, without paid calls."""
import os
import sqlite3
import json
import base64
import hashlib
import zipfile
from pathlib import Path
import socket
import subprocess
import sys
import time
import httpx
import pytest


@pytest.mark.skipif(os.getenv('KB_UI_TEST')!='1',reason='Set KB_UI_TEST=1 for local Chrome verification')
def test_browser_flow(tmp_path):
    from playwright.sync_api import sync_playwright, expect
    root=Path(__file__).resolve().parents[1]
    chrome=os.getenv('CHROME_PATH','/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
    if not Path(chrome).is_file():pytest.skip('Local Chrome not installed')
    with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
    env={**os.environ,'DATA_DIR':str(tmp_path),'APP_ACCESS_TOKEN':'local-ui-test-token-32-characters','X_USER_ACCESS_TOKEN':'','DEEPSEEK_API_KEY':'','ZHIPU_API_KEY':''}
    proc=subprocess.Popen([sys.executable,'-m','uvicorn','app.main:app','--host','127.0.0.1','--port',str(port)],cwd=root,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    base=f'http://127.0.0.1:{port}'
    try:
        for _ in range(100):
            try:
                if httpx.get(base+'/health',timeout=1).status_code==200:break
            except httpx.RequestError:pass
            time.sleep(.05)
        else:pytest.fail('Local app did not start')
        with sync_playwright() as p:
            browser=p.chromium.launch(executable_path=chrome,headless=True)
            context=browser.new_context(viewport={'width':1440,'height':1000})
            page=context.new_page();errors=[]
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto(base)
            expect(page.locator('#setup')).to_be_visible()
            page.locator('#save-setup').click()
            expect(page.locator('#setup')).to_be_visible()
            page.locator('#deepseek-key').fill('fixture-deepseek')
            page.locator('#x-client-id').fill('fixture-client')
            page.locator('#x-client-secret').fill('fixture-secret')
            page.locator('#save-setup').click()
            expect(page.locator('#setup')).not_to_be_visible()
            expect(page.locator('#x-connect')).to_be_visible()
            page.reload()
            expect(page.locator('#setup')).not_to_be_visible()
            expect(page.locator('#x-connect')).not_to_be_visible()
            page.locator('#open-settings').click()
            sample={"source":"bookmarks","account":"test","page":{"data":[{"id":"901","text":"Docker 上的知识库测试"}]}}
            page.locator('#file').set_input_files({"name":"test.json","mimeType":"application/json","buffer":json.dumps(sample).encode()})
            page.locator('#import').click()
            expect(page.locator('#error')).to_contain_text('资料已加入图谱')
            expect(page.locator('#force')).not_to_be_checked()
            page.locator('#open-tasks').click()
            page.locator('#review-box summary').click()
            page.locator('#show-ai-prompts').click()
            expect(page.locator('#ai-prompts')).to_contain_text('不预设行业或兴趣')
            expect(page.locator('[data-mode=review]')).to_be_visible()
            page.locator('#weekly-auto').uncheck(); expect(page.locator('#weekly-review-status')).to_contain_text('已关闭自动任务')
            page.locator('#weekly-auto').check(); expect(page.locator('#weekly-review-status')).not_to_contain_text('已关闭自动任务')

            page.locator('#open-search').click()
            page.locator('#query').fill('知识库');page.locator('#search').click()
            expect(page.locator('.result')).to_have_count(1)
            page.locator('.result').click()
            expect(page.locator('#reader-body')).to_contain_text('Docker')
            page.locator('#close-reader').click();page.locator('#open-search').click()
            page.locator('#query').fill('不存在的搜索词');page.locator('#search').click()
            expect(page.locator('.result')).to_have_count(0)
            headers={'Authorization':'Bearer '+env['APP_ACCESS_TOKEN']}
            tail='末尾验证文字不能被截断'
            posts=[{'id':str(1000+i),'text':'分页记录 '+str(i)} for i in range(133)]
            posts.append({'id':'9000','text':'完整性验证 '+('长原文。'*1000)+tail,'referenced_posts':[{'type':'quoted','id':'999'}]})
            payload={'source':'bookmarks','account':'test','page':{'data':posts,'includes':{'posts':[{'id':'999','text':'完整引用内容验证'}]}}}
            assert httpx.post(base+'/api/import',json=payload,headers=headers).status_code==200
            summary_tail='摘要末尾完整显示'
            full_summary='AI摘要完整段落。'*250+summary_tail
            with sqlite3.connect(tmp_path/'knowledge.sqlite3') as db:
                db.execute("UPDATE posts SET category='AI与开发',organized_hash=content_hash,summary=? WHERE key='x:9000'",(full_summary,))
                db.execute("UPDATE posts SET category='AI与开发',organized_hash=content_hash,summary='短摘要' WHERE key='x:1000'")
                db.execute("INSERT OR REPLACE INTO meta VALUES ('category_additions',?)",(json.dumps({'counts':{'AI与开发':2}}),))
            page.reload()
            category=page.locator('[data-node="cat:AI与开发"]')
            expect(category).to_contain_text('新增 2 条')
            category.click()
            long_node=page.locator('[data-node="post:x:9000"]')
            short_node=page.locator('[data-node="post:x:1000"]')
            expect(long_node.locator('.node-title')).to_have_text(full_summary)
            long_h=float(long_node.locator('..').get_attribute('height'))
            short_h=float(short_node.locator('..').get_attribute('height'))
            assert long_h>short_h and long_h>100
            assert long_node.locator('..').get_attribute('width')==short_node.locator('..').get_attribute('width')=='280'
            assert long_node.locator('.node-title').evaluate('(e)=>e.scrollHeight<=e.clientHeight+1')
            rects=page.locator('[data-node^="post:"]').evaluate_all('(els)=>els.map(e=>{const p=e.parentElement;return {x:+p.getAttribute("x"),y:+p.getAttribute("y"),w:+p.getAttribute("width"),h:+p.getAttribute("height")}})')
            assert len(rects)==2
            assert rects[0]['y']+rects[0]['h']<=rects[1]['y'] or rects[1]['y']+rects[1]['h']<=rects[0]['y']
            page.wait_for_timeout(5500)  # an ordinary background status poll must retain this visit's badges
            expect(category).to_contain_text('新增 2 条')
            category.locator('.new-count').click()
            expect(page.locator('#search-panel')).to_be_visible()
            expect(page.locator('.result')).to_have_count(2)
            page.reload()
            expect(page.locator('[data-node="cat:AI与开发"]')).to_be_visible()
            expect(page.locator('[data-node="cat:AI与开发"] .new-count')).to_have_count(0)
            page.locator('#open-search').click()
            page.locator('#clear-search').click()
            expect(page.locator('#count')).to_contain_text('已加载 135 / 共 135')
            expect(page.locator('#more')).to_be_hidden()
            page.locator('#query').fill('完整性验证');page.locator('#search').click()
            expect(page.locator('.result')).to_have_count(1);page.locator('.result').click()
            expect(page.locator('#reader-body')).to_contain_text(tail)
            expect(page.locator('#reader-body')).to_contain_text('完整引用内容验证')
            # Reader scroll is independent; map wheel handling must not intercept it.
            assert page.locator('#reader-body').evaluate('(e)=>e.scrollHeight>e.clientHeight')
            page.locator('#close-reader').click()
            # Seed already-downloaded local media; browser must not contact the CDN.
            photo_page={'source':'bookmarks','account':'test','page':{
                'data':[{'id':'9100','text':'图文结构测试正文\n\n第二段','attachments':{'media_keys':['a','b']},'referenced_posts':[{'type':'quoted','id':'9099'}]}],
                'includes':{'posts':[{'id':'9099','text':'引用帖正文','attachments':{'media_keys':['q']}}],
                            'media':[{'media_key':key,'type':'photo','url':'https://pbs.twimg.com/media/'+key+'.png','alt_text':'图片 '+key} for key in ['a','b','q']]}}}
            assert httpx.post(base+'/api/import',json=photo_page,headers=headers).status_code==200
            png=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a+GQAAAAASUVORK5CYII=')
            name=hashlib.sha256(png).hexdigest()+'.png'
            blobs=tmp_path/'media'/'blobs';blobs.mkdir(parents=True,exist_ok=True);(blobs/name).write_bytes(png)
            with sqlite3.connect(tmp_path/'knowledge.sqlite3') as db:db.execute("UPDATE media_assets SET state='ready',path=?,mime='image/png',size=?,sha256=?",(name,len(png),name.split('.')[0]))
            page.reload();page.locator('#open-search').click();page.locator('#query').fill('图文结构测试正文');page.locator('#search').click()
            expect(page.locator('.result')).to_have_count(1);page.locator('.result').click()
            expect(page.locator('#reader-body > .original-text')).to_contain_text('第二段')
            expect(page.locator('#reader-body > .post-image')).to_have_count(2)
            expect(page.locator('#reader-body .quoted .post-image')).to_have_count(1)
            for img in page.locator('.post-image img').all():
                expect(img).to_have_js_property('complete',True)
                expect(img).to_have_js_property('naturalWidth',1)
                assert img.get_attribute('src').startswith('/api/media/')
            with page.expect_download() as download_info:page.locator('a[href^="/api/post-archive/"]').click()
            downloaded=download_info.value;downloaded.save_as(tmp_path/'post.zip')
            with zipfile.ZipFile(tmp_path/'post.zip') as z:
                assert 'index.html' in z.namelist() and any(n.startswith('images/') for n in z.namelist())
            page.locator('#close-reader').click()
            page.locator('#open-settings').click()
            page.locator('#folder-name').fill('我的实验');page.locator('#create-folder').click()
            expect(page.locator('#folder-manager')).to_contain_text('重命名')
            page.locator('#open-search').click();page.locator('#query').fill('图文结构测试正文');page.locator('#search').click()
            expect(page.locator('.result')).to_have_count(1);page.locator('.result').click()
            page.locator('.personal-notes summary').click();page.locator('#reader-note').fill('我的备注 独立记录')
            page.locator('.folder-choices input').check();page.locator('#save-note').click()
            expect(page.locator('#reader-note')).to_have_value('我的备注 独立记录')
            page.get_by_role('button',name='置顶',exact=True).click();expect(page.get_by_role('button',name='取消置顶',exact=True)).to_be_visible()
            page.get_by_role('button',name='稍后读',exact=True).click();expect(page.get_by_role('button',name='移出稍后读',exact=True)).to_be_visible()
            page.get_by_role('button',name='标为已读',exact=True).click();expect(page.get_by_role('button',name='标为未读',exact=True)).to_be_visible()
            page.locator('#close-reader').click();page.locator('#toggle-view').click()
            expect(page.locator('#list-view')).to_be_visible();expect(page.locator('.library-row')).to_have_count(1)
            page.locator('.library-row').click();expect(page.locator('#reader-body')).to_contain_text('图文结构测试正文')
            page.locator('#close-reader').click();page.locator('#open-search').click()
            page.locator('#query').fill('备注 记录');page.locator('#search').click();expect(page.locator('.result')).to_have_count(1)
            page.locator('#toggle-view').click();expect(page.locator('#map-wrap')).to_be_visible()
            page.locator('#open-settings').click();page.locator('[data-mode=backup]').click()
            expect(page.locator('#backup-list .backup-entry')).to_have_count(1,timeout=20000)
            page.locator('#backup-list').get_by_role('button',name='验证恢复',exact=True).click()
            expect(page.locator('#error')).to_contain_text('验证通过',timeout=15000)
            # Representative preview uses a small local demonstration dataset, not private NAS content.
            page.locator('#open-search').click();page.locator('#clear-search').click()
            page.locator('[data-close=search-panel]').click()
            page.locator('#fit').click()
            rect=page.locator('#map-wrap').bounding_box();assert rect['width']==1440 and rect['height']==1000
            page.screenshot(path=str(tmp_path/'preview-desktop.png'))
            page.set_viewport_size({'width':390,'height':844})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.locator('#open-search').click();expect(page.locator('#search-panel')).to_be_visible()
            rect=page.locator('#search-panel').bounding_box();assert rect['x']>=0 and rect['x']+rect['width']<=390
            page.locator('[data-close=search-panel]').click()
            page.locator('#account').click();expect(page.locator('#x-connect')).to_be_visible()
            page.reload();expect(page.locator('#setup')).not_to_be_visible()
            expect(page.locator('#x-connect')).not_to_be_visible()
            assert errors==[]
            browser.close()
    finally:
        proc.terminate();proc.wait(timeout=10)
