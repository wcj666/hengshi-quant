"""Completed index turnover windows from Tencent's minute series."""
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, time, timedelta
import math

import requests

from maxim_market_data import CN, _json


INDEX_SYMBOLS = {'sh000001': '上证指数', 'sz399001': '深证成指'}
_BASE = 'https://web.ifzq.gtimg.cn/appstock/app'
_SESSIONS = ((time(9, 30), time(11, 30)), (time(13), time(15)))
_WINDOW = timedelta(minutes=5)
_MIN_HISTORY = 3
_POOL = ThreadPoolExecutor(max_workers=len(INDEX_SYMBOLS), thread_name_prefix='market-activity-feed')


def _points(series, *, completed_day=False):
    raw = series['data']
    if not isinstance(raw, list) or not 0 < len(raw) <= 242:
        return {}
    # The last live record accumulates the current minute and can have the
    # following minute's label. Historical sessions include the final print.
    if not completed_day:
        raw = raw[:-1]
    points = {}
    previous_clock = None
    previous_amount = 0
    for line in raw:
        try:
            mark, price, _, amount = line.split()
            clock = datetime.strptime(mark, '%H%M').time()
            price, amount = float(price), float(amount)
        except (AttributeError, ValueError, OverflowError):
            return {}
        if (len(mark) != 4 or not any(start <= clock <= end for start, end in _SESSIONS)
                or (previous_clock is not None and clock <= previous_clock)
                or not math.isfinite(price) or price <= 0
                or not math.isfinite(amount) or amount < previous_amount):
            return {}
        points[clock] = price, amount
        previous_clock, previous_amount = clock, amount
    if completed_day and any(clock not in points for session in _SESSIONS for clock in session):
        return {}
    return points


def _fetch(symbol, now, previous_days, cached_history):
    endpoint = 'minute/query' if cached_history is not None else 'day/query'
    payload = _json(f'{_BASE}/{endpoint}', {'code': symbol})
    if payload.get('code') != 0:
        return None
    entry = payload['data'][symbol]
    quote = entry['qt'][symbol]
    stamp = datetime.strptime(quote[30], '%Y%m%d%H%M%S').replace(tzinfo=CN)
    if (quote[2] != symbol[2:] or stamp.date() != now.date()
            or not -timedelta(seconds=5) <= now - stamp <= timedelta(seconds=90)):
        return None
    reported = entry['data']
    today = now.strftime('%Y%m%d')
    if cached_history is None:
        by_date = {row['date']: row for row in reported}
        reported = by_date.get(today)
        cached_history = {}
        for day in previous_days:
            past = by_date.get(day.replace('-', ''))
            if past is not None:
                points = _points(past, completed_day=True)
                if points:
                    cached_history[day] = points
    if reported is None or reported['date'] != today:
        return None
    cutoff = min(stamp.time(), now.time()).replace(second=0, microsecond=0)
    live = {clock: value for clock, value in _points(reported).items() if clock <= cutoff}
    return live, cached_history


def _window(points, end, session_start):
    begin = end - _WINDOW
    if begin.time() < session_start:
        return None
    clocks = [(begin + timedelta(minutes=minute)).time() for minute in range(6)]
    if any(clock not in points for clock in clocks):
        return None
    previous, previous_amount = points[clocks[0]]
    current, current_amount = points[clocks[-1]]
    amount = current_amount - previous_amount
    return (amount, (current / previous - 1) * 100) if amount > 0 else None


def collect_index_windows(now, trading_dates, history_cache):
    """Return aligned, fresh five-minute samples and same-time history on the verified calendar."""
    now = now.astimezone(CN)
    day = now.date().isoformat()
    session_start = next((start for start, end in _SESSIONS if start <= now.time() < end), None)
    previous_days = tuple(sorted({date for date in trading_dates if date < day}, reverse=True)[:5])
    if (day not in trading_dates or session_start is None or len(previous_days) < _MIN_HISTORY
            or now < datetime.combine(now.date(), session_start, CN) + _WINDOW):
        return {}
    key = (day, previous_days)
    tasks = {}
    for symbol in INDEX_SYMBOLS:
        cached_key, history = history_cache.get(symbol, (None, None))
        task = _POOL.submit(_fetch, symbol, now, previous_days, history if cached_key == key else None)
        tasks[task] = symbol
    done, pending = wait(tasks, timeout=6)
    for task in pending:
        task.cancel()
    samples = {}
    for task in done:
        symbol = tasks[task]
        try:
            result = task.result()
        except (requests.RequestException, AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError):
            continue
        if result is not None:
            live, history = result
            if len(history) >= _MIN_HISTORY:
                history_cache[symbol] = (key, history)
                if live:
                    samples[symbol] = (live, history)
    if not samples:
        return {}
    latest = min(max(live) for live, _ in samples.values())
    end = datetime.combine(now.date(), latest, CN)
    if now - end > timedelta(minutes=2):
        return {}
    windows = {}
    for symbol, (live, history) in samples.items():
        window = _window(live, end, session_start)
        if window is None:
            continue
        dates, amounts = [], []
        for date in previous_days:
            historical = _window(history.get(date, {}), end, session_start)
            if historical is not None:
                dates.append(date)
                amounts.append(historical[0])
        if len(amounts) >= _MIN_HISTORY:
            windows[symbol] = dict(end=end, amount=window[0], change_pct=window[1],
                                   historical_dates=dates, historical_amounts=amounts)
    return windows
