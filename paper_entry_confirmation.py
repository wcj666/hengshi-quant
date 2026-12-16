"""Sector and VWAP confirmation for the short-term paper buy path."""
from datetime import datetime
from math import isfinite
from pathlib import Path

from market_pulse import PULSE_FILE
from quote_health import numeric, parse_provider_time
from sector_fund_flow import BOARD_CACHE_TTL_SECONDS, BOARDS_CACHE_FILE, load_saved_snapshot, sector_snapshot_fresh
from stock_recommendations import BOARD_CACHE
from strategy_runtime import CST, read


QUOTE_MAX_AGE_SECONDS = 90
OBSERVATION_GAP_SECONDS = 300
RECLAIM_WINDOW_SECONDS = 900
PULLBACK_BAND = 0.006
RECLAIM_FLOOR = 0.005
RECLAIM_ROUNDS = 1
STRONG_HOLD_FLOOR = 0.003
STRONG_HIGH_MAX_PULLBACK = 0.012
STRONG_HOLD_ROUNDS = 2
INDUSTRY_ALIASES = {'一般零售': '零售'}


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _recent(stamp, clock, seconds):
    return bool(stamp and 0 <= (clock - stamp).total_seconds() <= seconds)


def _quote_time(quote):
    if quote.get('source_timestamp') is not None:
        return parse_provider_time(quote['source_timestamp'])
    source_time = quote.get('source_time')
    if isinstance(source_time, str) and len(source_time) == 14 and source_time.isascii() and source_time.isdigit():
        try:
            return datetime.strptime(source_time, '%Y%m%d%H%M%S').replace(tzinfo=CST)
        except ValueError:
            pass
    return None


def _board_rows(output, clock):
    snapshot = _mapping(load_saved_snapshot(output))
    fresh = sector_snapshot_fresh(snapshot, clock)
    industries = {row['name']: row for row in snapshot.get('_all_industries') or ()
                  if isinstance(row, dict) and isinstance(row.get('name'), str)}
    concepts = {row['name']: row for row in snapshot.get('_all_concepts_slim') or ()
                if isinstance(row, dict) and isinstance(row.get('name'), str)}
    return industries, concepts, fresh


def _industry_maps(output, cfg, clock):
    holdings = _mapping(read(output / BOARDS_CACHE_FILE))
    ths = {code: row['industry'] for code, row in _mapping(holdings.get('boards')).items()
           if isinstance(row, dict) and row.get('industry')
           and _recent(parse_provider_time(row.get('updated_at')), clock, BOARD_CACHE_TTL_SECONDS)}
    recommendations = _mapping(read(output / BOARD_CACHE))
    if _recent(parse_provider_time(recommendations.get('asof')), clock, 7 * 86400):
        ths = _mapping(recommendations.get('industries')) | ths

    pulse = _mapping(read(output / PULSE_FILE))
    pool = {}
    # Industry identity can outlive a quote; strength is always checked against a fresh board snapshot.
    if pulse.get('valid') is True and _recent(parse_provider_time(pulse.get('updated_at')), clock, 7 * 86400):
        leader_pools = _mapping(pulse.get('leader_pools'))
        for group in ('sealed', 'broken', 'previous'):
            for row in leader_pools.get(group) or ():
                row = _mapping(row)
                if isinstance(row.get('code'), str) and row.get('sector'):
                    pool.setdefault(row['code'], row['sector'])

    configured = {}
    for row in (cfg.get('positions') or []) + (cfg.get('watchlist') or []):
        row = _mapping(row)
        if row.get('sector') and row.get('code') is not None:
            configured[str(row['code']).zfill(6)] = row['sector']
    return ths, pool, configured


def _sector_row(code, industries, concepts, indexes, fallback=None):
    ths, pool, configured = indexes
    for name in (ths.get(code), pool.get(code), configured.get(code), fallback):
        if not isinstance(name, str):
            continue
        row = industries.get(name) or industries.get(INDUSTRY_ALIASES.get(name)) or concepts.get(name)
        if row is not None:
            return row
        if name == pool.get(code) and len(name) == 4:
            matches = [item for key, item in industries.items() if key.startswith(name)]
            if len(matches) == 1:
                return matches[0]
    return None


def _sector_blocker(row, quote, fresh):
    if not fresh:
        return '板块行情缺失或超过3分钟，等待更新'
    if row is None:
        if quote.get('type') == 'etf':
            return 'ETF 暂无可核验关联板块，等待行业或主题映射'
        return '所属板块或实时板块数据待核验'
    name = row['name']
    try:
        change, flow = float(row['change_pct']), float(row['net_yi'])
    except (KeyError, ValueError, TypeError):
        return f'{name}板块涨幅或资金数据待核验'
    if not (isfinite(change) and isfinite(flow)):
        return f'{name}板块涨幅或资金数据待核验'
    if change <= 0 or flow <= 0:
        return f'{name}板块承接未确认（{change:+.2f}%，净流入{flow:+.2f}亿）'
    return None


def _vwap_blocker(book, code, quote, clock):
    stamp = _quote_time(quote)
    if (not _recent(stamp, clock, QUOTE_MAX_AGE_SECONDS)
            or stamp.astimezone(CST).date() != clock.date()):
        return '等待当日已核验源报价'
    price, vwap = numeric(quote.get('price')), numeric(quote.get('vwap'))
    if price is None or vwap is None:
        book.pop(code, None)
        return '缺少有效分时均价，暂不确认回踩'

    previous = _mapping(book.get(code))
    last_stamp = parse_provider_time(previous.get('quote_at'))
    if last_stamp and stamp <= last_stamp:
        return '等待不同时间的新报价确认均价承接'
    if not _recent(last_stamp, stamp, OBSERVATION_GAP_SECONDS):
        previous = {}

    deviation = round(price / vwap - 1, 10)
    stage = previous.get('stage')
    current = {'quote_at': stamp.isoformat(), 'price': price, 'stage': 'watch'}
    book[code] = current
    if deviation < -PULLBACK_BAND:
        return '跌破分时均价承接区间，等待重新走强'

    touch_stamp = parse_provider_time(previous.get('touch_at'))
    touch_price = numeric(previous.get('touch_price'))
    if touch_price is not None and _recent(touch_stamp, stamp, RECLAIM_WINDOW_SECONDS):
        if deviation >= RECLAIM_FLOOR and price > touch_price:
            rounds = min(RECLAIM_ROUNDS, previous.get('reclaim_rounds', 0) + 1)
            current.update(stage='reclaim', touch_at=previous['touch_at'], touch_price=touch_price, reclaim_rounds=rounds)
            return None if rounds >= RECLAIM_ROUNDS else '站回分时均价上方 0.5%，等待下一轮确认'
        if stage in ('pullback', 'reclaim'):
            current.update(stage='pullback', touch_at=previous['touch_at'], touch_price=min(price, touch_price))
            return '已观察到均价回踩，等待站回均价上方 0.5%'

    previous_price = numeric(previous.get('price'))
    if (deviation <= PULLBACK_BAND and stage in ('above', 'strong')
            and previous_price is not None and price < previous_price):
        current.update(stage='pullback', touch_at=stamp.isoformat(), touch_price=price)
        return '已观察到均价回踩，等待新报价站回均价上方'

    high = numeric(quote.get('high'))
    tight_to_high = (high is None or high <= 0 or (high - price) / high <= STRONG_HIGH_MAX_PULLBACK)
    if deviation > PULLBACK_BAND or (deviation >= STRONG_HOLD_FLOOR and previous_price is not None and price >= previous_price):
        if deviation >= STRONG_HOLD_FLOOR and tight_to_high:
            strong_rounds = min(STRONG_HOLD_ROUNDS, previous.get('strong_rounds', 0) + 1)
            current.update(stage='strong', strong_rounds=strong_rounds)
            if strong_rounds >= STRONG_HOLD_ROUNDS:
                return None
            return '已在均价上方走强，等待回踩或下一轮持续站稳确认'
        current['stage'] = 'above'
        return '已在均价上方，等待一次可核验的回踩'
    return '等待分时均价上方走强后回踩'


def entry_blockers(output: Path, state: dict, cfg: dict, candidates: list[tuple[str, str]],
                   quotes: dict, clock: datetime, *, sectors: dict | None = None) -> dict[str, list[str]]:
    """Track distinct quotes and return live entry blockers without fetching market data."""
    output = Path(output)
    clock = clock.astimezone(CST)
    day = clock.date().isoformat()
    industries, concepts, fresh = _board_rows(output, clock)
    indexes = _industry_maps(output, cfg, clock)
    older = _mapping(state.get('entry_confirmation'))
    old_book = _mapping(older.get('quotes')) if older.get('day') == day else {}
    book = {code: old_book[code] for code, _ in candidates if code in old_book}
    state['entry_confirmation'] = {'day': day, 'quotes': book}
    results = {}
    if sectors is not None:
        ths, pool, configured = indexes
        for code, position in state.get('positions', {}).items():
            prior_sector = position.get('entry_sector')
            row = _sector_row(code, industries, concepts, indexes, prior_sector)
            identity = row['name'] if row is not None else ths.get(code) or pool.get(code) or prior_sector or configured.get(code)
            if isinstance(identity, str) and identity:
                sectors[code] = INDUSTRY_ALIASES.get(identity, identity)
    for code, _ in candidates:
        quote = _mapping(quotes.get(code))
        vwap_problem = _vwap_blocker(book, code, quote, clock)
        row = _sector_row(code, industries, concepts, indexes)
        if sectors is not None and row is not None:
            sectors[code] = row['name']
        sector_problem = _sector_blocker(row, quote, fresh)
        results[code] = [problem for problem in (sector_problem, vwap_problem) if problem]
    return results
