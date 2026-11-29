"""Show the market and holding maxims that match the available evidence."""
from datetime import time, timedelta
import math
from threading import Lock
from zoneinfo import ZoneInfo

from maxim_actions import action_for
from maxim_catalog import catalog
from maxim_daily import daily_hits, market_stall
from maxim_intraday import intraday_hits
from maxim_market_data import collect
from trade_levels import config_plan, num


SHANGHAI = ZoneInfo('Asia/Shanghai')
REGULAR_OPEN = time(9, 30)
INDICES = {'000001': '上证指数', '399001': '深证成指', '399006': '创业板指'}
SOURCE = '腾讯公开行情 · 指数与持仓'


def _result(now, status, title, detail, indices=()):
    return dict(date=now.date().isoformat(), status=status, title=title,
                detail=detail, indices=list(indices), source=SOURCE)


_RULES = catalog()
_INDEX_KEYS = {('index', code): name for code, name in INDICES.items()}
_CLOSE_CHECK = time(15, 5)
_INTRADAY_LABELS = {
    3: '早盘急拉未封板', 4: '高开五点未封板', 5: '拉高时点复核',
    6: '尾盘急拉', 24: '冲高或跳水复核', 26: '急涨慢跌或急跌慢涨',
}
_DAILY_LABELS = {
    9: '连续上涨', 10: '连续五日下跌', 11: '三日未创新高',
    12: '三日连涨或连跌', 13: '小阳后出现大阳', 14: '大涨或大跌后的观察',
    15: '均线趋势观察', 23: '横盘或快速上涨', 25: '大阳或连续大阴',
    30: '指数强弱观察',
}


def _scope(cfg):
    holdings = {}
    for p in cfg.get('positions', []):
        code, kind = str(p.get('code', '')), p.get('type')
        if len(code) == 6 and code.isascii() and code.isdigit() and kind in ('stock', 'etf') and num(p.get('quantity')):
            holdings[kind, code] = p
    return holdings


def _match(hit, scope, moment, subject, *, label=None):
    rule, severity, evidence = hit
    if label is None:
        if '：' in evidence:
            label = evidence.split('：', 1)[0]
        elif rule in (1, 2):
            label = ('早盘' if rule == 1 else '午后') + ('大涨' if severity == 'risk' else '大跌')
        else:
            label = (_INTRADAY_LABELS if moment == '盘中' else _DAILY_LABELS).get(rule, _RULES[rule]['text'].split('，', 1)[0].strip('。'))
    return dict(id=rule, label=label, scope=scope, subject=':'.join(subject), evidence=evidence,
                severity=severity, moment=moment, text=_RULES[rule]['text'],
                action=action_for(rule, label, evidence, severity))


def _position_matches(cfg, holdings, quotes):
    v1, risk = cfg.get('strategy_v1') or {}, cfg.get('risk_settings') or {}
    cap = num((v1 if v1.get('enabled') else risk).get('max_position_pct'))
    balances = [cfg.get('cash', 0), cfg.get('frozen_cash', 0)]
    equity = None
    active_count = sum(bool(num(row.get('quantity'))) for row in cfg.get('positions', []))
    if (holdings and len(holdings) == active_count and holdings.keys() <= quotes.keys()
            and all(isinstance(x, (int, float)) and math.isfinite(x) and x >= 0 for x in balances)):
        equity = sum(balances) + sum(quotes[key]['price'] * float(p['quantity']) for key, p in holdings.items())
    for key, position in holdings.items():
        quote = quotes.get(key)
        if not quote:
            continue
        price, name = quote['price'], quote['name']
        cost = num(position.get('cost'))
        pnl_pct = (price / cost - 1) * 100 if cost else None
        if cost and equity and cap:
            weight = float(position['quantity']) * price / equity * 100
            if weight > cap and pnl_pct:
                label = '盈利持仓超限' if pnl_pct > 0 else '浮亏持仓超限'
                evidence = f'较成本 {pnl_pct:+.2f}%，估算仓位 {weight:.1f}%，超过单票上限 {cap:g}%。'
                yield _match((28, 'watch', evidence), name, '持仓', key, label=label)
        stop = num(config_plan(cfg, quote['code']).get('stop_loss'))
        threshold = num(risk.get('stop_' + quote['kind']))
        if stop and price <= stop:
            hit = 29, 'risk', f'行情价 {price:g} 已触及固定止损 {stop:g}。'
        elif not stop and threshold and pnl_pct is not None and pnl_pct <= -threshold:
            hit = 29, 'risk', f'行情价较持仓成本 {pnl_pct:+.2f}%，已到 {threshold:g}% 风险观察幅度。'
        else:
            continue
        yield _match(hit, name, '持仓', key, label='触及固定止损' if stop else '持仓跌幅达观察线')


def _completed_bars(data, key, quote, now):
    bars = data['daily'].get(key, [])
    if (len(bars) < 2 or bars[-1]['date'] != now.date().isoformat()
            or not math.isclose(bars[-1]['close'], quote['price'], abs_tol=.000001)
            or not math.isclose(bars[-1]['open'], quote['open'], abs_tol=.000001)):
        return []
    # A mismatch with the published previous close may indicate an ex-rights gap.
    if not math.isclose(bars[-2]['close'], quote['previous_close'], abs_tol=.000001):
        return []
    return bars


def _market_stall(bars):
    sh, sz = (bars.get(('index', code), []) for code in ('000001', '399001'))
    if not sh or not sz or sh[-2]['date'] != sz[-2]['date']:
        return None
    try:
        amount, previous = (sum(rows[offset]['amount'] for rows in (sh, sz)) for offset in (-1, -2))
    except (KeyError, TypeError):
        return None
    change = (sh[-1]['close'] / sh[-2]['close'] - 1) * 100
    return market_stall(amount, previous, change)


def _rank(item, phase):
    if item['severity'] == 'watch':
        return 9
    if item['scope'] == '沪深大盘' and item['id'] == 17:
        return 0
    if phase == '开盘' and item['id'] == 0:
        return 0
    if item['id'] == 29 and item['label'] == '触及固定止损':
        return 1
    return {'收盘': 2, '持仓': 3, '盘中': 4, '开盘': 5}[item['moment']]


def _report(now, phase, status, title, detail, indices=(), matches=(), coverage=''):
    result = _result(now, status, title, detail, indices)
    result.update(phase=phase, rules=_RULES, matches=list(matches), coverage=coverage)
    return result


def build_state(cfg, holdings, data, now, phase):
    quotes = data['quotes']
    indices = []
    for key in _INDEX_KEYS:
        if key in quotes:
            q = quotes[key]
            gap = round((q['open'] / q['previous_close'] - 1) * 100, 3)
            indices.append(dict(code=q['code'], name=q['name'], open=q['open'],
                                previous_close=q['previous_close'], gap_pct=gap))
    matches = []
    if len(indices) == len(INDICES) and all(x['open'] > x['previous_close'] for x in indices):
        evidence = '实际开盘较昨收：' + '，'.join(f"{x['name']} {x['gap_pct']:+.2f}%" for x in indices) + '。'
        matches.append(_match((0, 'risk', evidence), '沪深大盘', '开盘', ('market', 'cn'), label='高开必跑'))

    completed = {}
    for key, q in quotes.items():
        minute_rows = data['minutes'].get(key, [])
        if phase == '收盘' and minute_rows and not math.isclose(minute_rows[-1][1], q['price'], abs_tol=.000001):
            minute_rows = []
        hits = intraday_hits(q, minute_rows, now)
        matches.extend(_match(hit, q['name'], '盘中', key) for hit in hits)
        if phase == '收盘':
            bars = _completed_bars(data, key, q, now)
            if bars:
                completed[key] = bars
                matches.extend(_match(hit, q['name'], '收盘', key) for hit in daily_hits(bars, kind=q['kind']))
    if phase == '收盘':
        stall = _market_stall(completed)
        if stall:
            matches.append(_match(stall, '沪深大盘', '收盘', ('market', 'cn'), label='放量滞涨'))
    matches.extend(_position_matches(cfg, holdings, quotes))
    matches.sort(key=lambda item: (_rank(item, phase), item['id']))

    expected = len(_INDEX_KEYS) + len(holdings)
    coverage = f'行情 {len(quotes)}/{expected} 个标的'
    if phase == '收盘':
        coverage += f' · 完整日线 {len(completed)}/{expected}'
    if matches:
        lead = matches[0]
        return _report(now, phase, 'triggered', lead['label'], lead['evidence'], indices, matches, coverage)
    if len(quotes) < expected or (phase == '收盘' and len(completed) < expected):
        return _report(now, phase, 'unavailable', '行情待核验', '已取得的数据暂无规则命中，部分行情仍待确认。', indices, coverage=coverage)
    return _report(now, phase, 'clear', '当前暂无祖训命中', '继续观察下一轮行情。', indices, coverage=coverage)


class MarketMaxims:
    def __init__(self):
        self._lock = Lock()
        self._cached = None
        self._key = None
        self._expires = None

    def read(self, now, trading_dates, cfg=None):
        now = now.astimezone(SHANGHAI)
        day = now.date().isoformat()
        if now.weekday() >= 5 or (trading_dates and day not in trading_dates):
            return _report(now, '休市', 'closed', '今日休市', '下一交易日开盘后更新。')
        if now.time() < REGULAR_OPEN:
            return _report(now, '盘前', 'before_open', '等开盘确认', '开盘后核对实际行情。')

        if now.time() >= _CLOSE_CHECK:
            phase = '收盘'
        elif now.time() < time(9, 45):
            phase = '开盘'
        else:
            phase = '盘中'
        cfg = cfg or {}
        holdings = _scope(cfg)
        risk_params = {k: cfg.get(k) for k in ('cash', 'frozen_cash', 'trade_plans', 'risk_settings', 'strategy_v1')}
        key = (day, phase, repr((holdings, risk_params)))
        with self._lock:
            if key == self._key and now < self._expires:
                return self._cached
            names = {**_INDEX_KEYS, **{key: p.get('name') or key[1] for key, p in holdings.items()}}
            data = collect(names, now, phase == '收盘', trading_dates)
            self._cached = build_state(cfg, holdings, data, now, phase)
            self._key = key
            complete = all(key in data['quotes'] and _completed_bars(data, key, data['quotes'][key], now) for key in names)
            ttl = 300 if phase == '收盘' and complete else 25
            self._expires = now + timedelta(seconds=ttl)
            return self._cached
