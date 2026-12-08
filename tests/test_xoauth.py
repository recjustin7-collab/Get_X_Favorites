from app import first_run
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from app import store, xoauth
from app.main import app
from app.sources import XSource, Blocked



@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('APP_ACCESS_TOKEN', 'a-local-test-access-token-at-least-24')
    monkeypatch.delenv('X_USER_ACCESS_TOKEN', raising=False)
    store.init()


def bundle(expired=False):
    return {'version': 1, 'client_id': 'test-client', 'client_secret': 'test-secret-private',
            'access_token': 'old-access-private', 'refresh_token': 'old-refresh-private',
            'scope': ' '.join(sorted(xoauth.SCOPES)), 'expires_at': time.time() + (-100 if expired else 7200),
            'updated_at': time.time()}


def response(**kwargs):
    return dict(access_token='new-access-private', refresh_token='new-refresh-private',
                token_type='bearer', expires_in=7200, **kwargs)


def test_pkce_and_single_use():
    auth = xoauth.Authorization('client')
    params = parse_qs(urlsplit(auth.url).query)
    assert params['redirect_uri'] == [xoauth.CALLBACK]
    assert params['code_challenge_method'] == ['S256']
    assert set(params['scope'][0].split()) == xoauth.SCOPES
    expected = base64.urlsafe_b64encode(hashlib.sha256(auth.verifier.encode()).digest()).rstrip(b'=').decode()
    assert params['code_challenge'] == [expected]
    with pytest.raises(xoauth.OAuthError): auth.consume('/oauth/x/callback?state=wrong&code=secret')
    assert not auth.consumed
    path = '/oauth/x/callback?' + urlencode({'state': auth.state, 'code': 'one-use-code'})
    assert auth.consume(path) == 'one-use-code'
    with pytest.raises(xoauth.OAuthError): auth.consume(path)


def test_reject_and_expiry():
    now = [100]
    auth = xoauth.Authorization('client', clock=lambda: now[0])
    now[0] += 601
    with pytest.raises(xoauth.OAuthError, match='超时'): auth.consume('/oauth/x/callback?state=' + auth.state)
    auth = xoauth.Authorization('client')
    with pytest.raises(xoauth.OAuthError, match='拒绝'):
        auth.consume('/oauth/x/callback?' + urlencode({'state': auth.state, 'error': 'access_denied'}))
    assert auth.consumed


def test_exchange_confidential_and_no_secret_url():
    seen = []
    def handler(r):
        seen.append(r)
        assert str(r.url) == xoauth.TOKEN_URL
        assert r.headers['authorization'] == 'Basic ' + base64.b64encode(b'client:secret-private').decode()
        fields = parse_qs(r.content.decode())
        assert fields['grant_type'] == ['authorization_code']
        assert fields['redirect_uri'] == [xoauth.CALLBACK]
        assert fields['code_verifier'] == ['verifier']
        return httpx.Response(200, json=response())
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            result = await xoauth.exchange(c, 'client', 'secret-private', 'code-private', 'verifier')
            assert result['refresh_token'] == 'new-refresh-private'
    asyncio.run(run())
    assert len(seen) == 1
    assert 'secret-private' not in xoauth.Authorization('client').url


def test_atomic_private_save_and_bad_import_preserves():
    original = bundle()
    xoauth.write_state(original)
    assert xoauth.state_path().stat().st_mode & 0o777 == 0o600
    bad = dict(original, scope='tweet.read tweet.write')
    with pytest.raises(xoauth.OAuthError): xoauth.write_state(bad)
    assert xoauth.read_state() == original
    assert not list(xoauth.state_path().parent.glob('.x-oauth-*'))


def test_unsafe_files_rejected(tmp_path):
    xoauth.write_state(bundle())
    xoauth.state_path().chmod(0o644)
    with pytest.raises(xoauth.OAuthError): xoauth.read_state()
    xoauth.state_path().unlink()
    real = tmp_path / 'real.json'
    real.write_text(json.dumps(bundle())); real.chmod(0o600)
    xoauth.state_path().symlink_to(real)
    with pytest.raises(xoauth.OAuthError): xoauth.read_state()


def test_rotation_and_concurrent_single_refresh():
    xoauth.write_state(bundle(expired=True))
    calls = []
    async def handler(r):
        calls.append(r)
        await asyncio.sleep(.1)
        assert parse_qs(r.content.decode())['refresh_token'] == ['old-refresh-private']
        return httpx.Response(200, json=response())
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            tokens = await asyncio.gather(*[xoauth.access_token(c) for _ in range(5)])
            assert tokens == ['new-access-private'] * 5
    asyncio.run(run())
    assert len(calls) == 1
    assert xoauth.read_state()['refresh_token'] == 'new-refresh-private'
    # A fresh event loop models restarting the consumer.
    assert asyncio.run(xoauth.access_token()) == 'new-access-private'


@pytest.mark.parametrize('status', [400, 401, 403, 429])
def test_refresh_failure_no_retry_or_overwrite(status):
    original = bundle(expired=True)
    xoauth.write_state(original)
    calls = []
    def handler(r):
        calls.append(r)
        return httpx.Response(status, json={'error': 'contains-secret-never-print'})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            with pytest.raises(xoauth.OAuthError, match=str(status)) as error:
                await xoauth.access_token(c)
            assert 'contains-secret' not in str(error.value)
    asyncio.run(run())
    assert len(calls) == 1
    assert xoauth.read_state() == original


def test_invalid_refresh_payload_preserves():
    original = bundle(expired=True); xoauth.write_state(original)
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={'access_token': 'incomplete'}))) as c:
            with pytest.raises(xoauth.OAuthError): await xoauth.access_token(c)
    asyncio.run(run())
    assert xoauth.read_state() == original


def test_status_redaction_and_import_stays_paused():
    data = bundle()
    asyncio.run(xoauth.import_bundle(data))
    first_run.create(dict(deepseek_key='fixture-ai',x_client_id='fixture-id',x_client_secret='fixture-secret'))
    with TestClient(app,base_url='http://127.0.0.1:8088') as c:
        result = c.get('/api/status', headers={'Authorization': 'Bearer ' + os.environ['APP_ACCESS_TOKEN']}).json()
    assert result['x_configured']
    assert result['x_authorization']['refresh_available']
    assert '先确认' in result['paused']
    serialized = json.dumps(result)
    for key in ('access_token', 'refresh_token', 'client_secret', 'client_id'):
        assert data[key] not in serialized


def test_collector_uses_saved_oauth_token_without_static_env():
    xoauth.write_state(bundle())
    seen = []
    def handler(r):
        seen.append(r)
        if r.url.path.endswith('/me'): return httpx.Response(200, json={'data': {'id': '1'}})
        return httpx.Response(200, json={'data': []})
    # Inject the normal outbound client so production header construction is tested.
    original = httpx.AsyncClient
    class Client(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, transport=httpx.MockTransport(handler), **kwargs)
    from unittest.mock import patch
    with patch('app.sources.httpx.AsyncClient', Client):
        asyncio.run(XSource().collect())
    assert len(seen) == 3
    assert all(r.headers['authorization'] == 'Bearer old-access-private' for r in seen)


def test_cross_process_rotation(tmp_path):
    import subprocess
    import sys
    xoauth.write_state(bundle(expired=True))
    script = '''import asyncio,os
from pathlib import Path
from app import xoauth
async def fake(client,client_id,client_secret,data,previous=None):
 with (Path(os.environ['DATA_DIR'])/'refresh-count').open('a') as f: f.write('refresh\\n')
 await asyncio.sleep(.25)
 return xoauth.normalized(dict(access_token='rotated',refresh_token='rotated-refresh',token_type='bearer',expires_in=7200),client_id,client_secret,previous)
xoauth.request_token=fake
print(asyncio.run(xoauth.access_token()))
'''
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    children = [subprocess.Popen([sys.executable, '-c', script], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
    for child in children:
        out, err = child.communicate(timeout=15)
        assert child.returncode == 0 and out.strip() == 'rotated'
    assert (tmp_path / 'refresh-count').read_text().splitlines() == ['refresh']


def test_import_rejects_running_job_without_overwrite():
    original = bundle(); xoauth.write_state(original)
    with store.db() as c:
        c.execute("INSERT INTO jobs(mode,status,started) VALUES ('collect','running',?)", (time.time(),))
    with pytest.raises(xoauth.OAuthError):
        asyncio.run(xoauth.import_bundle(dict(original, access_token='replacement')))
    assert xoauth.read_state() == original
    assert store.meta('x_paused')
