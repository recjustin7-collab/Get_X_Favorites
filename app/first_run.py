"""Local onboarding. Secrets are never returned to the browser."""
import json
import os
import re
import stat
import tempfile
from pathlib import Path

FIELDS = ('deepseek_key', 'x_client_id', 'x_client_secret')
ORIGIN = 'http://127.0.0.1:8088'
PATH = '/oauth/x/callback'
CALLBACK = ORIGIN + PATH

def path():
    return Path(os.getenv('DATA_DIR', './data')) / 'setup-private.json'

def valid(data):
    return (isinstance(data, dict) and set(data) == set(FIELDS)
            and all(isinstance(data[k], str) and re.fullmatch(r'[!-~]{1,512}', data[k]) for k in FIELDS))

def read():
    try:
        fd = os.open(path(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 4096:
            raise ValueError('配置文件权限或大小不正确')
        data = json.load(f)
    if not valid(data):
        raise ValueError('配置文件格式不正确')
    return data

def configured():
    try:
        return read() is not None
    except (ValueError, OSError):
        return False

def deepseek_key():
    data = read()
    return data['deepseek_key'] if data else os.getenv('DEEPSEEK_API_KEY', '')

def create(data):
    if not valid(data):
        raise ValueError('请填写三个有效字段，不要输入空格或换行')
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.setup-private-', dir=target.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.link(temp, target)
    finally:
        os.unlink(temp)
