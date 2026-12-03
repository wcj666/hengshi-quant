"""Tonghuashun quote comparisons, kept outside the time-verified signal feed."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from time import monotonic

import requests

from quote_health import numeric, parse_provider_time


ENDPOINT = 'https://fuyao.aicubes.cn/api/a-share/prices/snapshot'
BOARDS_ENDPOINT = 'https://fuyao.aicubes.cn/api/a-share-index/constituents/ths-index-list-by-stock'
KEY_FILE = Path.home() / '.config' / 'hengshi' / 'tonghuashun.key'
INTERVAL_SECONDS = 20
MAX_AGE_SECONDS = 45
NOTE = '同花顺快照仅作行情核对。时间为本机取数时间，操作提醒使用已核验报价时间的行情。'


class ReferenceError(ValueError):
    """A fixed, user-facing error that contains no response body or credential."""


def _valid_key(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[!-~]{8,1024}', value))


def load_key():
    try:
        fd = os.open(KEY_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise ReferenceError('无法读取本机同花顺 API Key。') from None
    with os.fdopen(fd, 'rb') as handle:
        attributes = os.fstat(handle.fileno())
        if (not stat.S_ISREG(attributes.st_mode) or attributes.st_uid != os.getuid()
                or attributes.st_mode & 0o077):
            raise ReferenceError('同花顺 API Key 文件必须仅允许本用户访问。')
        key = handle.read(1025).decode('ascii', errors='replace').strip()
    if not _valid_key(key):
        raise ReferenceError('本机同花顺 API Key 格式无效。')
    return key


def save_key(key):
    if not _valid_key(key):
        raise ReferenceError('请输入同花顺官网生成的有效 API Key。')
    fetch_quotes(key, ('600519.SH',))
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with NamedTemporaryFile(mode='w', encoding='ascii', dir=KEY_FILE.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(key)
            handle.flush()
            os.fsync(handle.fileno())
            temp.replace(KEY_FILE)
        finally:
            temp.unlink(missing_ok=True)


def remove_key():
    KEY_FILE.unlink(missing_ok=True)


def stock_to_thscode(code):
    text = str(code or '').strip()
    if '.' in text:
        base, suffix = text.split('.', 1)
        if re.fullmatch(r'[0-9]{6}', base) and suffix.upper() in ('SH', 'SZ', 'BJ'):
            return f'{base}.{suffix.upper()}'
        return None
    base = text.zfill(6) if text.isdigit() and len(text) <= 6 else text
    if re.fullmatch(r'(?:60[0135]|68[89])[0-9]{3}', base):
        return base + '.SH'
    if re.fullmatch(r'(?:00[0-3]|30[01])[0-9]{3}', base):
        return base + '.SZ'
    if re.fullmatch(r'(?:43|83|87|88|92)[0-9]{4}', base):
        return base + '.BJ'
    return None


def _held_symbols(cfg):
    symbols = set()
    for position in cfg.get('positions', []):
        if position.get('type') != 'stock' or not position.get('quantity', 0) > 0:
            continue
        symbol = stock_to_thscode(position.get('code', ''))
        if symbol and symbol.endswith(('.SH', '.SZ')):
            symbols.add(symbol)
    return tuple(sorted(symbols))


def fetch_stock_boards(key, codes):
    """Map A-share stock codes to Tonghuashun official industry & concept boards."""
    symbols = []
    seen = set()
    for raw in codes or ():
        symbol = stock_to_thscode(raw)
        if symbol and symbol not in seen:
            seen.add(symbol)
            symbols.append(symbol)
    if not symbols:
        return {}
    boards = {}
    batch_size = 20
    try:
        with requests.Session() as session:
            session.trust_env = False
            for start in range(0, len(symbols), batch_size):
                chunk = symbols[start:start + batch_size]
                response = session.get(
                    BOARDS_ENDPOINT,
                    params={'thscode': ','.join(chunk)},
                    headers={'X-api-key': key},
                    timeout=(6, 8),
                    allow_redirects=False,
                )
                if response.status_code == 401:
                    raise ReferenceError('同花顺 API Key 无效或已过期。')
                if response.status_code == 403:
                    raise ReferenceError('同花顺账号尚未开通板块接口权限。')
                if response.status_code == 429:
                    raise ReferenceError('同花顺板块接口暂时限流。')
                if response.status_code != 200:
                    raise ReferenceError('同花顺板块映射服务暂时不可用。')
                payload = response.json()
                code = str(payload.get('code')) if isinstance(payload, dict) else None
                if code == '2001':
                    raise ReferenceError('同花顺 API Key 无效或已过期。')
                if code == '2003':
                    raise ReferenceError('同花顺账号尚未开通板块接口权限。')
                data = payload.get('data') if code == '0' else None
                rows = data.get('item') if isinstance(data, dict) else None
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    thscode = str(row.get('thscode') or '')
                    if len(thscode) < 6:
                        continue
                    stock_code = thscode[:6]
                    industry = None
                    industry_code = None
                    region = None
                    concepts = []
                    seen_concepts = set()
                    for item in row.get('index_list') or ():
                        if not isinstance(item, dict):
                            continue
                        bname = str(item.get('name') or '').strip()
                        btype = str(item.get('type') or '').strip()
                        bcode = str(item.get('thscode') or '').strip()
                        if not bname:
                            continue
                        if btype == 'industry' and industry is None:
                            industry = bname
                            industry_code = bcode or None
                        elif btype == 'region' and region is None:
                            region = bname
                        elif btype == 'cn_concept' and bname not in seen_concepts:
                            seen_concepts.add(bname)
                            concepts.append(bname)
                    boards[stock_code] = {
                        'thscode': thscode,
                        'industry': industry,
                        'industry_code': industry_code,
                        'region': region,
                        'concepts': concepts,
                    }
    except (requests.RequestException, ValueError) as exc:
        if isinstance(exc, ReferenceError):
            raise
        raise ReferenceError('暂时无法读取同花顺板块映射。') from None
    return boards


def fetch_quotes(key, symbols):
    try:
        with requests.Session() as session:
            # Use the Mac's network route for this HTTPS host. Its optional
            # HTTP proxy can fail CONNECT even when the endpoint is reachable.
            session.trust_env = False
            response = session.get(ENDPOINT, params={'thscodes': ','.join(symbols)},
                                   headers={'X-api-key': key}, timeout=(6, 6),
                                   allow_redirects=False)
        if response.status_code == 401:
            raise ReferenceError('同花顺 API Key 无效或已过期。')
        if response.status_code == 403:
            raise ReferenceError('同花顺账号尚未开通行情接口权限。')
        if response.status_code == 429:
            raise ReferenceError('同花顺行情暂时限流。')
        if response.status_code != 200:
            raise ReferenceError('同花顺行情服务暂时不可用。')
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        if isinstance(exc, ReferenceError):
            raise
        raise ReferenceError('暂时无法读取同花顺行情。') from None
    code = str(payload.get('code')) if isinstance(payload, dict) else None
    if code == '2001':
        raise ReferenceError('同花顺 API Key 无效或已过期。')
    if code == '2003':
        raise ReferenceError('同花顺账号尚未开通行情接口权限。')
    data = payload.get('data') if code == '0' else None
    rows = data.get('item') if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ReferenceError('同花顺暂未返回可用行情。')
    quotes = {}
    for row in rows:
        if not isinstance(row, dict) or row.get('thscode') not in symbols:
            continue
        price = numeric(row.get('last_price'))
        if price is not None:
            quotes[row['thscode'][:6]] = {'price':price, 'prev_close':numeric(row.get('prev_price'))}
    if not quotes:
        raise ReferenceError('同花顺暂未返回可用行情。')
    return quotes


def _result(status, *, asof=None, quotes=None, error=None):
    return {'status':status, 'asof':asof, 'quotes':quotes or {}, 'note':NOTE, 'error':error}


def _fetch_result(key, symbols):
    try:
        quotes = fetch_quotes(key, symbols)
    except ReferenceError as exc:
        return _result('unavailable', error=str(exc))
    return _result('ready', asof=datetime.now(timezone.utc).isoformat(), quotes=quotes)


class ReferenceQuotes:
    def __init__(self):
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ths-reference')
        self._future = None
        self._identity = None
        self._cache = None
        self._next_fetch = 0

    def read(self, cfg, *, active):
        try:
            key = load_key()
        except (OSError, ReferenceError):
            key = None
            key_error = '本机同花顺 API Key 无法读取，请在行情源设置中更新。'
        else:
            key_error = None
        symbols = _held_symbols(cfg) if active and key else ()
        identity = (key, symbols)
        if identity != self._identity:
            self._identity = identity
            self._cache = None
            self._next_fetch = 0
        clock = monotonic()
        if self._future and self._future.done():
            expected, future = self._future_identity, self._future
            self._future = None
            if expected == identity:
                try:
                    self._cache = future.result()
                except Exception:
                    # Optional reference quotes must never interrupt primary monitoring.
                    self._cache = _result('unavailable', error='暂时无法读取同花顺行情。')
                if self._cache['status'] == 'unavailable':
                    self._next_fetch = clock + 60
        if key_error:
            return _result('unavailable', error=key_error)
        if not key:
            return _result('not_configured')
        if not symbols:
            return _result('idle')
        if self._future is None and clock >= self._next_fetch:
            self._future_identity = identity
            self._next_fetch = clock + INTERVAL_SECONDS
            self._future = self._pool.submit(_fetch_result, key, symbols)
        if self._cache:
            asof = parse_provider_time(self._cache['asof'])
            if asof is None or 0 <= (datetime.now(timezone.utc)-asof).total_seconds() <= MAX_AGE_SECONDS:
                return self._cache
        return _result('unavailable', error='正在等待同花顺行情快照。')
