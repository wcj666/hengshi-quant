"""Evaluate observable intraday conditions in the A-share maxims.

Time windows are in Asia/Shanghai. The caller verifies the quote and supplies
completed minute prices for the same trading date. Percentage thresholds are
the dashboard's operational definitions, rather than properties of the maxims.
"""
from datetime import datetime
import math


OPEN = 9 * 60 + 30
MORNING_CHECK = 10 * 60
MORNING_END = 11 * 60 + 30
AFTERNOON_OPEN = 13 * 60
AFTERNOON_CHECK = 14 * 60
TAIL_START = 14 * 60 + 45
CLOSE = 15 * 60


def _minute(stamp):
    return stamp.hour * 60 + stamp.minute


def _valid_price(price):
    return isinstance(price, (int, float)) and not isinstance(price, bool) and math.isfinite(price) and price > 0


def _change(current, previous):
    return (current - previous) / previous * 100


def _clock(mark):
    return f'{mark // 60:02d}:{mark % 60:02d}'


def _session(mark):
    if OPEN <= mark <= MORNING_END:
        return '早盘'
    if AFTERNOON_OPEN <= mark <= CLOSE:
        return '午后'
    return None


def _moves(prices, interval):
    """Measure within one uninterrupted session, with every minute present."""
    for end, price in prices.items():
        start = end - interval
        if _session(start) == _session(end) and all(mark in prices for mark in range(start, end + 1)):
            yield end, _change(price, prices[start])


def _range_hits(rule, observations, base, threshold, label):
    if not observations or not _valid_price(base):
        return []
    high = _change(max(observations), base)
    low = _change(min(observations), base)
    hits = []
    if high >= threshold:
        hits.append((rule, 'risk', f'{label}最高达 {high:+.2f}%'))
    if low <= -threshold:
        hits.append((rule, 'watch', f'{label}最低达 {low:+.2f}%'))
    return hits


def _shape_hit(prices, threshold):
    for end, impulse in _moves(prices, 5):
        finish = end + 15
        if abs(impulse) < threshold or _session(end) != _session(finish):
            continue
        if not all(mark in prices for mark in range(end, finish + 1)):
            continue
        retrace = _change(prices[finish], prices[end])
        directional_minutes = sum((prices[m] - prices[m - 1]) * impulse < 0 for m in range(end + 1, finish + 1))
        if impulse * retrace >= 0 or not 0.25 <= abs(retrace / impulse) <= 0.85 or directional_minutes < 8:
            continue
        label = '急涨慢跌形态' if impulse > 0 else '急跌慢涨形态'
        severity = 'risk' if impulse > 0 else 'watch'
        return 26, severity, f'{_clock(end)} 前5分钟 {impulse:+.2f}%，随后15分钟 {retrace:+.2f}%，出现{label}'
    return None


def intraday_hits(quote, minutes, now):
    """Return (number, 'risk' or 'watch', evidence) tuples through ``now``."""
    stamp = quote.get('timestamp')
    opened, base, latest = (quote.get(key) for key in ('open', 'previous_close', 'price'))
    if (not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.date() != now.date()
            or not all(_valid_price(p) for p in (opened, base, latest))):
        return []
    end = min(_minute(now), _minute(stamp), CLOSE)
    if end < OPEN:
        return []

    prices = {OPEN: opened}
    for at, price in minutes:
        mark = _minute(at)
        if at.date() == now.date() and mark <= end and _session(mark) and _valid_price(price):
            prices.setdefault(mark, price)
    prices = dict(sorted(prices.items()))

    hits = []
    large = 1.0 if quote.get('kind') == 'index' else 3.0
    sharp = 0.8 if quote.get('kind') == 'index' else 2.0
    morning = [price for mark, price in prices.items() if mark <= MORNING_END]
    afternoon = [price for mark, price in prices.items() if mark >= AFTERNOON_OPEN]
    if end <= MORNING_END:
        morning.extend(price for price in (latest, quote.get('high'), quote.get('low')) if _valid_price(price))
    if end >= AFTERNOON_OPEN:
        afternoon.append(latest)
    hits.extend(_range_hits(1, morning, base, large, '早盘相对昨收'))
    lunch = prices.get(MORNING_END, prices.get(MORNING_END - 1))
    hits.extend(_range_hits(2, afternoon, lunch, large, '午后相对午间收盘附近'))

    upper = quote.get('upper_limit')
    if quote.get('kind') == 'stock' and _valid_price(upper) and upper > base:
        early_moves = [(mark, gain) for mark, gain in _moves(prices, 10)
                       if mark <= 10 * 60 + 30 and gain >= 2 and _change(prices[mark], base) >= 3
                       and prices[mark] < upper]
        if early_moves:
            mark, gain = max(early_moves, key=lambda move: move[1])
            hits.append((3, 'risk', f'{_clock(mark)} 前10分钟上涨 {gain:.2f}%，当时价低于涨停价 {upper:g}'))
        gap = _change(opened, base)
        if gap >= 5 and end >= OPEN + 5 and latest < upper:
            hits.append((4, 'risk', f'今开 {gap:+.2f}%，核验价 {latest:g} 低于涨停价 {upper:g}'))

    for start, check, reference in ((OPEN, MORNING_CHECK, base), (AFTERNOON_OPEN, AFTERNOON_CHECK, lunch)):
        if check not in prices or not _valid_price(reference):
            continue
        peak = max(prices[m] for m in prices if start <= m <= check)
        runup = _change(peak, reference)
        if runup >= large / 2:
            move = _change(prices[check], reference)
            hits.append((5, 'watch', f'{_clock(check)} 较参考价 {move:+.2f}%，该时段最高 {runup:+.2f}%'))

    tail_reference = prices.get(TAIL_START)
    if end >= CLOSE - 5 and tail_reference is not None:
        tail = _change(latest, tail_reference)
        if tail >= sharp:
            hits.append((6, 'watch', f'14:45 后上涨 {tail:.2f}%，次日复核开盘表现'))

    moves = list(_moves(prices, 10))
    if moves:
        mark, move = max(moves, key=lambda item: abs(item[1]))
        if abs(move) >= sharp:
            label = '冲高后复核' if move > 0 else '跳水后复核'
            hits.append((24, 'watch', f'{_clock(mark)} 前10分钟 {move:+.2f}%，{label}'))

    shape = _shape_hit(prices, sharp)
    if shape:
        hits.append(shape)
    return hits
