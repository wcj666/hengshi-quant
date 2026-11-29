"""Bounded Tencent quote, minute and daily inputs for maxim observations."""
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, time, timedelta
import math
from zoneinfo import ZoneInfo

import requests

from asset_history import _TX_URL, _tx_frame
from portfolio_quotes import _tencent_batch, _tencent_target_symbol


CN = ZoneInfo('Asia/Shanghai')
OPEN = time(9, 30)
CLOSE = time(15, 0)
_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix='maxim-feed')


def _json(url, params):
    response = requests.get(url, params=params, timeout=(2, 3))
    response.raise_for_status()
    if len(response.content) > 400_000:
        raise ValueError('行情响应过大')
    return response.json()


def _daily(symbol, day, dates):
    payload = _json(_TX_URL, {'param': f'{symbol},day,,,32,'})
    frame = _tx_frame(payload, symbol, adjust='', begin=day - timedelta(days=75), end=day, today=day)
    if 'amount' not in frame:
        # Amount can be absent on older bars; do not synthesize it for newer ones.
        for row in payload['data'][symbol]['day']:
            if len(row) > 8 and row[8] not in (None, ''):
                frame.loc[frame['date'].dt.date.eq(datetime.fromisoformat(row[0]).date()), 'amount'] = float(row[8]) * 10000
    rows = frame.to_dict('records')
    for row in rows:
        row['date'] = row['date'].date().isoformat()
    if dates and rows:
        expected = [value for value in dates if rows[0]['date'] <= value <= day.isoformat()]
        if expected:
            count = 0
            for row, value in zip(reversed(rows), reversed(expected)):
                if row['date'] != value:
                    break
                count += 1
            rows = rows[-count:] if count else []
    return rows


def _minutes(symbol, now, closing):
    payload = _json('https://web.ifzq.gtimg.cn/appstock/app/minute/query', {'code': symbol})
    if payload.get('code') != 0:
        return []
    entry = payload['data'][symbol]
    series, quote = entry['data'], entry['qt'][symbol]
    day = now.date().isoformat().replace('-', '')
    stamp = datetime.strptime(quote[30], '%Y%m%d%H%M%S').replace(tzinfo=CN)
    if (quote[2] != symbol[2:] or series['date'] != day or stamp.date() != now.date()
            or stamp > now + timedelta(seconds=5)
            or (closing and stamp.time() < CLOSE)
            or (not closing and not _fresh(stamp, now))):
        return []
    raw = series['data']
    if not isinstance(raw, list) or not 0 < len(raw) <= 300:
        return []
    rows = []
    cutoff = now.replace(second=0, microsecond=0)
    for line in raw:
        fields = line.split()
        if len(fields) < 2:
            return []
        mark = datetime.strptime(day + fields[0], '%Y%m%d%H%M').replace(tzinfo=CN)
        if not (OPEN <= mark.time() <= time(11, 30) or time(13, 0) <= mark.time() <= CLOSE):
            continue
        if not closing and mark >= cutoff:
            continue
        price = float(fields[1])
        if not math.isfinite(price) or price <= 0 or (rows and mark <= rows[-1][0]):
            return []
        rows.append((mark, price))
    if closing and (not rows or rows[-1][0].time() != CLOSE):
        return []
    return rows


def _fresh(stamp, now):
    anchor = now
    if time(11, 30) <= now.time() < time(13, 0):
        anchor = now.replace(hour=11, minute=30, second=0, microsecond=0)
    return stamp >= anchor - timedelta(seconds=90)


def normalized_quotes(feed, names, now, closing):
    rows = {}
    for key, (price, _name, previous, source, meta) in feed.items():
        try:
            stamp = datetime.fromisoformat(source)
            if stamp.tzinfo is None:
                continue
            stamp = stamp.astimezone(CN)
            opening = meta['open']
            if (key not in names or stamp.date() != now.date() or stamp.time() < OPEN
                    or stamp > now + timedelta(seconds=5) or (closing and stamp.time() < CLOSE)
                    or (not closing and not _fresh(stamp, now))):
                continue
            if not all(math.isfinite(n) and n > 0 for n in (price, previous, opening)):
                continue
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        kind, code = key
        rows[key] = dict(code=code, kind=kind, name=names[key], price=price, open=opening,
                         previous_close=previous, high=meta.get('high'), low=meta.get('low'),
                         upper_limit=meta.get('upper_limit') if meta.get('limit_status_verified') else None,
                         timestamp=stamp)
    return rows


def _quote_batch(targets):
    return _tencent_batch(None, targets, attempts=1)[0]


def collect(names, now, closing, dates, history_cache=None):
    history_cache = history_cache if history_cache is not None else {}
    tasks = {_POOL.submit(_quote_batch, set(names)): ('quotes', None)}
    for key in names:
        symbol = _tencent_target_symbol(*key)
        if closing or not (time(11, 30) <= now.time() < time(13, 0)):
            tasks[_POOL.submit(_minutes, symbol, now, closing)] = ('minutes', key)
        if closing and key not in history_cache:
            tasks[_POOL.submit(_daily, symbol, now.date(), dates)] = ('daily', key)
    done, pending = wait(tasks, timeout=6)
    for job in pending:
        job.cancel()
    data = {'quotes': {}, 'minutes': {}, 'daily': dict(history_cache)}
    for job in done:
        category, key = tasks[job]
        try:
            result = job.result()
        except (requests.RequestException, TypeError, AttributeError, KeyError, IndexError, ValueError, OverflowError):
            continue
        if category == 'quotes':
            data[category] = normalized_quotes(result, names, now, closing)
        elif result:
            data[category][key] = result
    return data
