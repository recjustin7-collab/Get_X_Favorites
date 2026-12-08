import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app import first_run, xoauth
from app.main import app

FAKE = dict(deepseek_key='fixture-ai', x_client_id='fixture-id', x_client_secret='fixture-secret')
ORIGIN = {'Origin': first_run.ORIGIN}

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.delenv('X_USER_ACCESS_TOKEN', raising=False)
    with TestClient(app, base_url=first_run.ORIGIN) as c:
        yield c

def test_first_run_persists_without_revealing_secrets(client):
    assert client.get('/api/posts').status_code == 428
    assert client.get('/api/setup').json()['configured'] is False
    bad = client.post('/api/setup', json={'x_client_secret':'never-echo-this'}, headers=ORIGIN)
    assert bad.status_code == 422 and 'never-echo-this' not in bad.text
    assert client.post('/api/setup', json=FAKE).status_code == 403
    r = client.post('/api/setup', json=FAKE, headers=ORIGIN)
    assert r.status_code == 201
    assert not any(v in r.text for v in FAKE.values())
    assert 'set-cookie' not in r.headers
    assert first_run.path().stat().st_mode & 0o777 == 0o600
    assert first_run.read() == FAKE
    assert client.get('/api/status').json()['paused']
    assert client.post('/api/setup', json=FAKE, headers=ORIGIN).status_code == 409
    assert client.get('/api/posts').status_code == 200
    assert client.post('/api/session', json={'token':'ignored'}).status_code == 404

def test_local_host_and_origin_checks(client):
    assert client.get('/', headers={'Host':'example.org'}).status_code == 403
    assert client.post('/api/setup', json=FAKE, headers={'Origin':'https://example.org'}).status_code == 403
    assert client.post('/api/setup', json=FAKE, headers={**ORIGIN,'Sec-Fetch-Site':'cross-site'}).status_code == 403
    assert client.post('/api/setup', content='x'*4097, headers={**ORIGIN,'Content-Type':'application/json'}).status_code == 413
    assert not first_run.path().exists()

def test_oauth_callback_keeps_sync_paused(client, monkeypatch):
    calls = []
    async def exchange(http, client_id, client_secret, code, verifier, callback):
        calls.append((client_id, client_secret, code, bool(verifier), callback))
        return dict(version=1, client_id=client_id, client_secret=client_secret,
                    access_token='fixture-access-token', refresh_token='fixture-refresh-token',
                    scope=' '.join(sorted(xoauth.SCOPES)), expires_at=time.time()+3600)
    monkeypatch.setattr(xoauth, 'exchange', exchange)
    assert client.post('/api/setup', json=FAKE, headers=ORIGIN).status_code == 201
    r = client.post('/api/setup/x', headers=ORIGIN)
    assert r.status_code == 200
    parsed = urlsplit(r.json()['url'])
    params = parse_qs(parsed.query)
    assert parsed.netloc == 'x.com'
    assert params['redirect_uri'] == [first_run.CALLBACK]
    assert params['code_challenge_method'] == ['S256']
    assert FAKE['x_client_secret'] not in r.text
    base = first_run.PATH
    assert client.get(base, params={'state':'wrong','code':'fake'}, follow_redirects=False).headers['location'] == '/?x=retry'
    assert not calls
    r = client.get(base, params={'state':params['state'][0],'code':'fake'}, follow_redirects=False)
    assert r.headers['location'] == '/?x=connected'
    assert calls == [(FAKE['x_client_id'], FAKE['x_client_secret'], 'fake', True, first_run.CALLBACK)]
    assert client.get('/api/setup').json()['x_connected']
    assert client.get('/api/status').json()['paused']
    client.get(base, params={'state':params['state'][0],'code':'fake'}, follow_redirects=False)
    assert len(calls) == 1
