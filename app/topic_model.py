"""Shared vocabulary and the exact application-owned prompts used by DeepSeek."""
import json
import unicodedata
from pathlib import Path

from . import store

PENDING = '待归类'

def prompt(name):
    return (Path(__file__).with_name('prompts') / (name + '.txt')).read_text(encoding='utf-8')

def taxonomy():
    raw = store.meta('weekly_taxonomy')
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get('topics'), list) and isinstance(data.get('preferred_tags'), list):
                return data
        except ValueError:
            pass
    return {'topics': [], 'preferred_tags': []}

def clean_names(values, cap, width, exclude=()):
    if not isinstance(values, list):
        raise ValueError('not a list')
    names, seen = [], {x.casefold() for x in exclude}
    for value in values:
        if not isinstance(value, str):
            raise ValueError('not a name')
        value = ' '.join(unicodedata.normalize('NFKC', value).split())
        if not value or len(value) > width or any(unicodedata.category(ch).startswith('C') for ch in value):
            continue
        key = value.casefold()
        if key not in seen:
            seen.add(key)
            names.append(value)
    if len(names) > cap:
        raise ValueError('too many names')
    return names
