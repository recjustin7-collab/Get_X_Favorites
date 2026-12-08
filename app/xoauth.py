"""Official X OAuth primitives, private token storage and rotation. Never log payloads."""
import asyncio
import base64
from contextlib import asynccontextmanager
import fcntl
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import secrets
import stat
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

CALLBACK = 'http://127.0.0.1:18765/oauth/x/callback'
SCOPES = frozenset(('bookmark.read', 'tweet.read', 'users.read', 'offline.access'))
TOKEN_URL = 'https://api.x.com/2/oauth2/token'


class OAuthError(Exception):
    pass


class Authorization:
    def __init__(self, client_id, clock=time.time, callback=CALLBACK):
        self.callback = callback
        self.clock = clock
        self.deadline = clock() + 600
        self.state = secrets.token_urlsafe(32)
        self.verifier = secrets.token_urlsafe(64)
        self.consumed = False
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b'=').decode()
        self.url = 'https://x.com/i/oauth2/authorize?' + urlencode({
            'response_type': 'code', 'client_id': client_id, 'redirect_uri': self.callback,
            'scope': ' '.join(sorted(SCOPES)), 'state': self.state,
            'code_challenge': challenge, 'code_challenge_method': 'S256'})

    def consume(self, path):
        url = urlsplit(path)
        if url.path != urlsplit(self.callback).path:
            raise OAuthError('回调路径不匹配')
        if self.consumed or self.clock() >= self.deadline:
            raise OAuthError('授权请求已使用或已超时，请重新开始')
        query = parse_qs(url.query, keep_blank_values=True)
        states = query.get('state', [])
        if len(states) != 1 or not hmac.compare_digest(states[0].encode(), self.state.encode()):
            raise OAuthError('授权状态校验失败，请使用刚刚打开的官方授权页面')
        self.consumed = True
        if query.get('error'):
            raise OAuthError('X 授权被拒绝或失败；未保存凭据')
        codes = query.get('code', [])
        if len(codes) != 1 or not codes[0] or len(codes[0]) > 8192:
            raise OAuthError('X 没有返回有效授权码')
        return codes[0]


def credential(value):
    return isinstance(value, str) and 0 < len(value) <= 8192 and not any(c in value for c in '\r\n\x00')


def normalized(body, client_id, client_secret, previous=None):
    previous = previous or {}
    try:
        lifetime = float(body['expires_in'])
        scopes = body.get('scope', previous.get('scope', ' '.join(sorted(SCOPES)))).split()
        refresh = body.get('refresh_token', previous.get('refresh_token'))
        if (not math.isfinite(lifetime) or not 0 < lifetime <= 31536000
                or set(scopes) != SCOPES or body.get('token_type', '').lower() != 'bearer'
                or not all(credential(x) for x in (body.get('access_token'), refresh, client_id, client_secret))):
            raise ValueError()
        return {'version': 1, 'client_id': client_id, 'client_secret': client_secret,
                'access_token': body['access_token'], 'refresh_token': refresh,
                'scope': ' '.join(sorted(scopes)), 'expires_at': time.time() + lifetime,
                'updated_at': time.time()}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise OAuthError('X 令牌响应不完整或权限不符；未覆盖原授权') from None


async def request_token(client, client_id, client_secret, data, previous=None):
    try:
        response = await client.post(TOKEN_URL, data=data, auth=httpx.BasicAuth(client_id, client_secret))
    except httpx.RequestError:
        raise OAuthError('X 授权服务连接失败；未重试，请检查代理网络') from None
    if not response.is_success:
        raise OAuthError(f'X 授权服务 HTTP {response.status_code}，操作已停止；请检查应用设置、授权或额度')
    try:
        body = response.json()
    except ValueError:
        raise OAuthError('X 授权服务返回无效数据；未保存凭据') from None
    return normalized(body, client_id, client_secret, previous)


async def exchange(client, client_id, client_secret, code, verifier, callback=CALLBACK):
    return await request_token(client, client_id, client_secret, {
        'grant_type': 'authorization_code', 'client_id': client_id,
        'redirect_uri': callback, 'code': code, 'code_verifier': verifier})


def state_path():
    return Path(os.environ.get('DATA_DIR', './data')) / 'x-oauth.json'


def read_state():
    path = state_path()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError:
        raise OAuthError('X 授权文件无法安全读取') from None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 65536):
            raise OAuthError('X 授权文件权限或大小异常，已停止读取')
        with os.fdopen(fd) as f:
            fd = None
            data = json.load(f)
        validate_state(data)
        return data
    except (ValueError, TypeError):
        raise OAuthError('X 授权文件无效，需重新授权') from None
    finally:
        if fd is not None:
            os.close(fd)


def validate_state(data):
    try:
        if (data['version'] != 1 or set(data['scope'].split()) != SCOPES
                or not all(credential(data.get(k)) for k in ('client_id', 'client_secret', 'access_token', 'refresh_token'))
                or not math.isfinite(float(data['expires_at']))):
            raise ValueError()
    except (ValueError, TypeError, KeyError, AttributeError):
        raise OAuthError('X 授权数据无效或权限不符') from None


def write_state(data):
    validate_state(data)
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.x-oauth-')
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


@asynccontextmanager
async def locked():
    path = state_path().with_suffix('.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    acquired = False
    deadline = time.monotonic() + 65
    try:
        while not acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise OAuthError('X 授权正在更新，请稍后再试') from None
                await asyncio.sleep(.05)
        yield
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


async def access_token(client=None):
    async with locked():
        data = read_state()
        if data is None:
            legacy = os.getenv('X_USER_ACCESS_TOKEN', '')
            if not legacy:
                raise OAuthError('缺少 X 用户授权，请先运行本地连接 X 助手')
            return legacy
        if float(data['expires_at']) > time.time() + 120:
            return data['access_token']
        async def refresh(c):
            result = await request_token(c, data['client_id'], data['client_secret'], {
                'grant_type': 'refresh_token', 'refresh_token': data['refresh_token'],
                'client_id': data['client_id']}, data)
            try:
                write_state(result)
            except OSError:
                raise OAuthError('刷新令牌已返回，但安全保存失败；请重新授权，采集已停止') from None
            return result['access_token']
        if client is not None:
            return await refresh(client)
        async with httpx.AsyncClient(timeout=30, follow_redirects=False, proxy=os.getenv('X_PROXY_URL') or None) as c:
            return await refresh(c)


def public_status():
    try:
        data = read_state()
    except OAuthError:
        return {'configured': False, 'mode': 'invalid', 'expires_at': None, 'refresh_available': False}
    return {'configured': bool(data or os.getenv('X_USER_ACCESS_TOKEN')),
            'mode': 'oauth' if data else ('static' if os.getenv('X_USER_ACCESS_TOKEN') else 'none'),
            'expires_at': data.get('expires_at') if data else None,
            'refresh_available': bool(data and data.get('refresh_token'))}


async def import_bundle(data):
    validate_state(data)
    from . import store
    async with locked():
        store.setmeta('x_paused', 'X 授权正在安装；采集保持暂停。')
        with store.db() as c:
            running = c.execute("SELECT count(*) FROM jobs WHERE status='running'").fetchone()[0]
        if running:
            raise OAuthError('请等待当前任务完成后再导入授权；采集保持暂停。')
        write_state(data)
        store.setmeta('x_paused', 'X 授权已保存；请先确认读取费用并进行小批量权限验证，再手动恢复采集。')


async def probe():
    token = await access_token()
    async with httpx.AsyncClient(base_url='https://api.x.com', timeout=30, follow_redirects=False,
                                 proxy=os.getenv('X_PROXY_URL') or None,
                                 headers={'Authorization': 'Bearer ' + token}) as c:
        from .sources import XSource
        source = XSource(c)
        me = await source.get(c, '/2/users/me')
        account = me.get('data', {}).get('id', '')
        import re
        if not re.fullmatch(r'[0-9]{1,19}', account):
            raise OAuthError('无法确认授权账号')
        result = {}
        for name, path, limit in [('bookmarks', 'bookmarks', 1), ('timeline', 'tweets', 5)]:
            body = await source.get(c, f'/2/users/{account}/{path}', {'max_results': limit})
            result[name] = {'read': len(body.get('data', [])), 'more_available': bool(body.get('meta', {}).get('next_token'))}
        return result


def main():
    import sys
    try:
        if sys.argv[1:] == ['import']:
            raw = sys.stdin.buffer.read(65537)
            if len(raw) > 65536:
                raise OAuthError('授权导入超过大小限制')
            asyncio.run(import_bundle(json.loads(raw)))
            print('X 授权已安全保存；采集仍暂停，未读取帖子。')
        elif sys.argv[1:] == ['status']:
            print(json.dumps(public_status(), ensure_ascii=False))
        elif sys.argv[1:] == ['probe']:
            try:
                print(json.dumps(asyncio.run(probe()), ensure_ascii=False))
            except Exception as e:
                from .sources import Blocked
                if isinstance(e, (OAuthError, Blocked)):
                    from . import store
                    store.setmeta('x_paused', str(e))
                    raise OAuthError(str(e)) from None
                raise
        else:
            raise OAuthError('支持 import / status / probe；probe 会读取少量资料，可能计费')
    except OAuthError as e:
        print(str(e), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception:
        # No traceback or request bodies: input contains secrets.
        print('X 授权操作未完成；请检查授权状态、权限或网络，不会自动重试。', file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
