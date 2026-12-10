"""Short-term auto-trading paper portfolio engine (virtual ledger only, never real orders).

Strictly isolated from real config.json and from the archived 2026-11-13 contest ledger.
Enforces A-share T+1, realistic commission/stamp/transfer/slippage, limit-up/down blocks,
market-pulse exposure gating, rigid stop-loss, staged take-profit, trailing profit lock,
time-based rotation, and full transparent decision logs.
"""
from __future__ import annotations

from copy import deepcopy
import csv
from datetime import date, datetime, time
from decimal import Decimal, ROUND_HALF_UP
import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import threading
from zoneinfo import ZoneInfo
import requests

from paper_contest import remaining_book_depth
from quote_health import parse_provider_time
from strategy_runtime import calendar_dates as verified_calendar_dates

CST = ZoneInfo('Asia/Shanghai')
SUBDIR = 'paper_short_term'
TICK_INTERVAL_SECONDS = 60
_HEADERS = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'}
_STOCK_CODE_RE = re.compile(r'^(?:(?:00|30|60)\d{4}|688\d{3})$')
_ETF_CODE_RE = re.compile(r'^(?:15|51|56|58)\d{4}$')

DEFAULT_SETTINGS = {
    'auto_enabled': True,
    'follow_market_pulse': True,
    'initial_cash': 100000.0,
    'max_positions': 4,
    'max_single_pct': 25.0,
    'max_exposure_pct': 80.0,
    'max_daily_buys': 2,
    'stop_loss_pct': 4.5,
    'tp1_pct': 8.0,
    'tp2_pct': 15.0,
    'trailing_arm_pct': 5.0,
    'trailing_drawdown_pct': 3.0,
    'max_hold_days': 5,
    'min_intraday_pct': 1.5,
    'max_intraday_pct': 7.5,
    'min_turnover_pct': 2.5,
    'max_turnover_pct': 28.0,
    'min_buy_score': 65,
    'custom_pool': [],
}


def _money(v) -> float:
    return float(Decimal(str(v)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def _tick_round(v: float, asset_type: str = 'stock') -> float:
    step = Decimal('0.001') if asset_type == 'etf' else Decimal('0.01')
    return float((Decimal(str(v)) / step).to_integral_value(rounding=ROUND_HALF_UP) * step)


def _finite(v):
    if isinstance(v, bool) or v is None:
        return None
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _atomic_write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + secrets.token_hex(4) + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def _asset_type(code: str) -> str:
    return 'etf' if _ETF_CODE_RE.fullmatch(str(code)) else 'stock'


def _valid_code(code: str) -> bool:
    c = str(code or '').strip()
    return bool(_STOCK_CODE_RE.fullmatch(c) or _ETF_CODE_RE.fullmatch(c))


def _tencent_symbol(code: str) -> str:
    c = str(code).zfill(6)
    return ('sh' if c.startswith(('5', '6', '9')) else 'sz') + c


def compute_trade_fee(asset_type: str, side: str, notional: float) -> dict:
    """Realistic A-share simulated transaction costs (commission 0.025% min 5, stamp 0.05% on stock sell)."""
    commission = _money(max(5.0, notional * 0.00025))
    stamp = _money(notional * 0.0005) if (asset_type == 'stock' and side == 'sell') else 0.0
    transfer = _money(notional * 0.00001) if asset_type == 'stock' else 0.0
    return {
        'commission': commission,
        'stamp_tax': stamp,
        'transfer': transfer,
        'total': _money(commission + stamp + transfer),
    }


def normalize_settings(raw: dict | None, base: dict | None = None) -> dict:
    out = dict(DEFAULT_SETTINGS)
    if isinstance(base, dict):
        out.update({k: v for k, v in base.items() if k in DEFAULT_SETTINGS})
    if not isinstance(raw, dict):
        return out
    for flag in ('auto_enabled', 'follow_market_pulse'):
        if flag in raw:
            out[flag] = bool(raw[flag])
    bounds = {
        'initial_cash': (10000.0, 10_000_000.0, False),
        'max_positions': (1, 10, True),
        'max_single_pct': (10.0, 50.0, False),
        'max_exposure_pct': (20.0, 100.0, False),
        'max_daily_buys': (1, 5, True),
        'stop_loss_pct': (1.5, 12.0, False),
        'tp1_pct': (3.0, 30.0, False),
        'tp2_pct': (6.0, 60.0, False),
        'trailing_arm_pct': (2.0, 20.0, False),
        'trailing_drawdown_pct': (1.0, 10.0, False),
        'max_hold_days': (2, 20, True),
        'min_intraday_pct': (-3.0, 8.0, False),
        'max_intraday_pct': (2.0, 9.5, False),
        'min_turnover_pct': (0.5, 15.0, False),
        'max_turnover_pct': (8.0, 60.0, False),
        'min_buy_score': (45, 90, True),
    }
    for key, (lo, hi, is_int) in bounds.items():
        if key not in raw or raw[key] in (None, ''):
            continue
        val = _finite(raw[key])
        if val is None or not (lo <= val <= hi):
            raise ValueError(f'参数 {key} 超出允许范围（{lo} ~ {hi}）')
        out[key] = int(round(val)) if is_int else round(val, 2)
    if out['tp2_pct'] <= out['tp1_pct']:
        raise ValueError('第二止盈百分比必须大于第一止盈百分比')
    if out['max_intraday_pct'] <= out['min_intraday_pct']:
        raise ValueError('盘中最高追涨上限必须大于启动涨幅下限')
    if out['max_turnover_pct'] <= out['min_turnover_pct']:
        raise ValueError('最高换手率必须大于最低换手率')
    if 'custom_pool' in raw:
        pool = raw['custom_pool']
        if isinstance(pool, str):
            pool = [x.strip() for x in re.split(r'[\s,，;；]+', pool) if x.strip()]
        if not isinstance(pool, list):
            raise ValueError('短线自定池格式无效')
        clean = []
        for item in pool:
            code = str(item).strip()
            if _valid_code(code) and code not in clean:
                clean.append(code)
        out['custom_pool'] = clean[:30]
    return out


def default_state(*, initial_cash: float = 100000.0, now: datetime | None = None, settings: dict | None = None) -> dict:
    clock = (now or datetime.now(CST)).astimezone(CST)
    cfg = normalize_settings({**(settings or {}), 'initial_cash': initial_cash})
    cash = _money(cfg['initial_cash'])
    return {
        'version': 1,
        'mode': 'paper_short_term',
        'created_at': clock.isoformat(timespec='seconds'),
        'updated_at': clock.isoformat(timespec='seconds'),
        'last_tick_at': None,
        'last_tick_status': 'initialized',
        'last_tick_summary': '短线自动模拟账户已就绪，交易时段每分钟自动巡检买卖。',
        'initial_cash': cash,
        'cash': cash,
        'last_equity': cash,
        'high_water': cash,
        'max_drawdown': 0.0,
        'max_drawdown_pct': 0.0,
        'settings': cfg,
        'positions': {},
        'trades': [],
        'closed_trades': [],
        'decision_log': [{
            'at': clock.isoformat(timespec='seconds'),
            'phase': 'init',
            'action': 'init',
            'summary': f'初始化短线模拟账户：虚拟本金 ¥{cash:,.2f}，止损 -{cfg["stop_loss_pct"]:g}% / 一盈 +{cfg["tp1_pct"]:g}% / 二盈 +{cfg["tp2_pct"]:g}% / 最长持有 {cfg["max_hold_days"]} 日。',
            'details': [],
        }],
        'candidate_snapshot': [],
        'market_gate': None,
        'equity_curve': [{'date': clock.date().isoformat(), 'equity': cash, 'return_pct': 0.0}],
    }


def ensure_state(output: Path, *, now: datetime | None = None) -> dict:
    store = Path(output) / SUBDIR
    path = store / 'state.json'
    state = _read_json(path, None)
    if isinstance(state, dict) and state.get('mode') == 'paper_short_term':
        state['settings'] = normalize_settings(state.get('settings'))
        return state
    state = default_state(now=now)
    _atomic_write(path, state)
    return state


def _continuous_session(clock: time) -> bool:
    return time(9, 30) <= clock < time(11, 30) or time(13) <= clock < time(14, 57)


def is_trading_session(now: datetime, calendar_dates: list[str] | None = None) -> tuple[bool, str]:
    clock = now.astimezone(CST)
    if clock.weekday() >= 5:
        return False, '周末休市'
    today = clock.date().isoformat()
    if not calendar_dates or not calendar_dates[0] <= today <= calendar_dates[-1]:
        return False, '交易日历未核验，暂停模拟成交'
    if today not in calendar_dates:
        return False, '非交易日，暂停模拟成交'
    if _continuous_session(clock.time()):
        return True, '上午连续交易时段' if clock.hour < 12 else '下午连续交易时段'
    if time(11, 30) <= clock.time() < time(13):
        return False, '午间休市（13:00 恢复自动巡检）'
    return False, '非连续交易时段（09:30–11:30 / 13:00–14:57 开放模拟成交）'


def _quote_stamp(quote: dict) -> datetime | None:
    if quote.get('source_timestamp') is not None:
        return parse_provider_time(quote['source_timestamp'])
    raw = quote.get('source_time')
    if isinstance(raw, str) and re.fullmatch(r'\d{14}', raw):
        try:
            return datetime.strptime(raw, '%Y%m%d%H%M%S').replace(tzinfo=CST)
        except ValueError:
            pass
    return None


def _fresh_quote(quote: dict, clock: datetime) -> datetime:
    stamp = _quote_stamp(quote)
    if not stamp or stamp.astimezone(CST).date() != clock.date() or stamp > clock:
        raise ValueError('缺少当日已核验源报价')
    if (clock - stamp).total_seconds() > 90:
        raise ValueError('源报价超过90秒')
    if (_finite(quote.get('price')) or 0) <= 0:
        raise ValueError('缺少有效的最新成交价')
    return stamp


def _execution_book(state: dict, code: str, side: str, quote: dict, clock: datetime):
    stamp = _fresh_quote(quote, clock)
    if quote.get('code') != code:
        raise ValueError('证券行情代码不匹配')
    last = _finite(quote.get('price'))
    lower = _finite(quote.get('lower_limit'))
    upper = _finite(quote.get('upper_limit'))
    if not lower or not upper or not 0 < lower < upper or not lower <= last <= upper:
        raise ValueError('涨跌停范围未核验')
    if side == 'buy' and (quote.get('at_limit_up') or last >= upper):
        raise ValueError('已触及涨停，暂停模拟买入')
    if side == 'sell' and (quote.get('at_limit_down') or last <= lower):
        raise ValueError('已触及跌停，暂停模拟卖出')
    bid = _finite(quote.get('bid1'))
    ask = _finite(quote.get('ask1'))
    if bid and ask and bid > ask:
        raise ValueError('盘口倒挂')
    key, price = ('ask1', ask) if side == 'buy' else ('bid1', bid)
    if not price or not lower < price < upper:
        raise ValueError('缺少已核验的最优档可成交价')
    depth = _finite(quote.get(key + '_shares'))
    if not depth or depth < 100 or depth != int(depth):
        raise ValueError('最优档可见数量不足一手或未核验')
    capacity = remaining_book_depth(state['trades'], code, side, stamp, int(depth))
    if capacity < 100:
        raise ValueError('同一盘口快照剩余可成交量不足一手')
    return price, capacity, stamp


def trading_days_held(buy_date: str, today_str: str, calendar_dates: list[str] | None = None) -> int:
    if not buy_date or buy_date >= today_str:
        return 0
    if calendar_dates:
        days = [d for d in calendar_dates if buy_date < d <= today_str]
        if days or (calendar_dates[-1] >= today_str):
            return len(days)
    # Fallback to weekday count
    try:
        d0 = date.fromisoformat(buy_date)
        d1 = date.fromisoformat(today_str)
    except ValueError:
        return 0
    cur = d0
    cnt = 0
    while cur < d1:
        cur = date.fromordinal(cur.toordinal() + 1)
        if cur.weekday() < 5:
            cnt += 1
    return cnt


def fetch_batch_quotes(codes: list[str], timeout: float = 6.0) -> dict[str, dict]:
    """Fetch real-time A-share quotes + bid1/ask1/limit/turnover/VWAP estimate via Tencent qt.gtimg.cn."""
    clean = [str(c).zfill(6) for c in dict.fromkeys(codes) if _valid_code(c)]
    if not clean:
        return {}
    out = {}
    for start in range(0, len(clean), 40):
        chunk = clean[start:start + 40]
        syms = ','.join(_tencent_symbol(c) for c in chunk)
        resp = requests.get('https://qt.gtimg.cn/', params={'q': syms}, headers=_HEADERS, timeout=timeout)
        resp.raise_for_status()
        resp.encoding = 'gbk'
        for line in resp.text.splitlines():
            if '=' not in line:
                continue
            _, val = line.split('=', 1)
            parts = val.strip().strip(';').strip('"').split('~')
            if len(parts) < 49:
                continue
            code = str(parts[2]).zfill(6)
            if code not in chunk:
                continue
            name = parts[1].strip()
            px = _finite(parts[3])
            prev = _finite(parts[4])
            op = _finite(parts[5])
            vol_lots = _finite(parts[6]) or 0.0
            bid1 = _finite(parts[9])
            bid1_lots = _finite(parts[10]) or 0.0
            ask1 = _finite(parts[19])
            ask1_lots = _finite(parts[20]) or 0.0
            pct = _finite(parts[32])
            hi = _finite(parts[33])
            lo = _finite(parts[34])
            amt_wan = _finite(parts[37])
            turnover = _finite(parts[38])
            upper = _finite(parts[47])
            lower = _finite(parts[48])
            if px is None or px <= 0:
                continue
            vwap = None
            if amt_wan and amt_wan > 0 and vol_lots > 0:
                cand_vwap = (amt_wan * 10000.0) / (vol_lots * 100.0)
                if lo and hi and lo * 0.97 <= cand_vwap <= hi * 1.03:
                    vwap = round(cand_vwap, 3)
                elif lo and hi and lo * 0.97 <= (amt_wan * 10000.0) / vol_lots <= hi * 1.03:
                    vwap = round((amt_wan * 10000.0) / vol_lots, 3)
                elif px and 0.85 * px <= cand_vwap <= 1.15 * px:
                    vwap = round(cand_vwap, 3)
            at_limit_up = bool(upper and px >= upper - 0.001) or bool(ask1 == 0 and bid1 and bid1 > 0 and pct and pct >= 9.5)
            at_limit_down = bool(lower and px <= lower + 0.001) or bool(bid1 == 0 and ask1 and ask1 > 0 and pct and pct <= -9.5)
            out[code] = {
                'code': code,
                'name': name,
                'type': _asset_type(code),
                'price': round(px, 3),
                'prev_close': round(prev, 3) if prev else None,
                'open': round(op, 3) if op else None,
                'high': round(hi, 3) if hi else None,
                'low': round(lo, 3) if lo else None,
                'pct': round(pct, 2) if pct is not None else None,
                'turnover': round(turnover, 2) if turnover is not None else None,
                'amount_wan': round(amt_wan, 1) if amt_wan is not None else None,
                'vwap': vwap,
                'bid1': round(bid1, 3) if bid1 and bid1 > 0 else None,
                'bid1_shares': int(bid1_lots * 100),
                'ask1': round(ask1, 3) if ask1 and ask1 > 0 else None,
                'ask1_shares': int(ask1_lots * 100),
                'upper_limit': round(upper, 3) if upper else None,
                'lower_limit': round(lower, 3) if lower else None,
                'at_limit_up': at_limit_up,
                'at_limit_down': at_limit_down,
                'source_time': parts[30] if len(parts) > 30 else None,
            }
    return out


def fetch_ma_snapshot(codes: list[str], store: Path, today_str: str, prior_session: str | None = None) -> dict[str, dict]:
    """Fetch & daily-cache MA5/MA10/MA20/20D-return via Tencent daily kline API."""
    cache_path = Path(store) / 'ma_cache.json'
    cache = _read_json(cache_path, {})
    if cache.get('date') != today_str:
        cache = {'date': today_str, 'by_code': {}}
    by_code = cache.setdefault('by_code', {})
    changed = False
    for code in dict.fromkeys(codes):
        c = str(code).zfill(6)
        cached = by_code.get(c) or {}
        if not _valid_code(c) or (prior_session is not None and cached.get('asof') == prior_session):
            continue
        try:
            sym = _tencent_symbol(c)
            url = f'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?param={sym},day,,,25,qfq'
            raw = requests.get(url, headers=_HEADERS, timeout=5).json()
            node = (raw.get('data') or {}).get(sym) or {}
            bars = node.get('qfqday') or node.get('day') or []
            # Exclude today's in-progress bar and tie the cache to valid prices.
            valid_bars = {}
            for bar in bars:
                if not isinstance(bar, list) or len(bar) < 6:
                    continue
                day, close = str(bar[0])[:10], _finite(bar[2])
                if day < today_str and close is not None and close > 0:
                    valid_bars[day] = (close, _finite(bar[5]))
            days = sorted(valid_bars)
            if len(days) >= 5 and (prior_session is None or days[-1] == prior_session):
                closes = [valid_bars[day][0] for day in days]
                vols = [valid_bars[day][1] for day in days[-5:]]
                by_code[c] = {
                    'asof': days[-1],
                    'ma5': round(sum(closes[-5:]) / 5.0, 3),
                    'ma10': round(sum(closes[-10:]) / 10.0, 3) if len(closes) >= 10 else None,
                    'ma20': round(sum(closes[-20:]) / 20.0, 3) if len(closes) >= 20 else None,
                    'prev_close': round(closes[-1], 3),
                    'ret5': round((closes[-1] / closes[-5] - 1.0) * 100.0, 2) if len(closes) >= 5 else None,
                    'avg_vol5': round(sum(vols) / 5.0, 1) if all(v is not None and v >= 0 for v in vols) else None,
                }
                changed = True
        except Exception:
            continue
    if changed:
        _atomic_write(cache_path, cache)
    return by_code


def collect_candidates(output: Path, cfg: dict | None, state: dict, *, allow_network: bool = True) -> list[tuple[str, str]]:
    """Gather deduplicated short-term candidate codes with source labels."""
    seen = {}

    def add(code, label):
        c = str(code or '').strip().zfill(6)
        if _valid_code(c) and c not in seen:
            seen[c] = label

    # 1. Custom pool configured on the short-term paper page
    for c in (state.get('settings') or {}).get('custom_pool') or []:
        add(c, '短线自定池')

    # 2. User's real watchlist (read-only inspiration)
    if isinstance(cfg, dict):
        for item in cfg.get('watchlist') or []:
            if isinstance(item, dict) and item.get('code'):
                add(item['code'], '我的自选')

    # 3. Latest verified_top.csv / market_candidates.csv from after-close scan
    for fname, label, limit in (
        ('verified_top.csv', '盘后优选', 12),
        ('market_candidates.csv', '市场强势候选', 10),
    ):
        fpath = Path(output) / fname
        if not fpath.is_file():
            continue
        try:
            with fpath.open(encoding='utf-8-sig', newline='') as handle:
                for i, row in enumerate(csv.DictReader(handle)):
                    if i >= limit:
                        break
                    code = row.get('股票代码') or row.get('代码') or row.get('code')
                    if code:
                        add(code, label)
        except OSError:
            pass

    # 4. Recent previous-day limit-up continuation pool (daily cached to avoid slow polling)
    if allow_network and len(seen) < 16:
        store = Path(output) / SUBDIR
        zt_cache_path = store / 'zt_pool_cache.json'
        pulse = _read_json(Path(output) / 'market_pulse.json', {})
        day = str(pulse.get('asof') or datetime.now(CST).date().isoformat()).replace('-', '')
        zt_cache = _read_json(zt_cache_path, {})
        now_ts = datetime.now(CST).timestamp()
        codes_zt = None
        if zt_cache.get('day') == day and isinstance(zt_cache.get('codes'), list):
            if zt_cache['codes'] or (now_ts - float(zt_cache.get('fetched_at') or 0) < 900):
                codes_zt = zt_cache['codes']
        if codes_zt is None:
            codes_zt = []
            try:
                import akshare as ak
                df = ak.stock_zt_pool_previous_em(date=day)
                if df is not None and not df.empty and '代码' in df.columns:
                    codes_zt = [str(c).strip().zfill(6) for c in df['代码'].astype(str).head(12)]
            except Exception:
                codes_zt = []
            try:
                _atomic_write(zt_cache_path, {'day': day, 'fetched_at': now_ts, 'codes': codes_zt})
            except OSError:
                pass
        for code in codes_zt:
            add(code, '昨涨停接力池')

    return list(seen.items())[:28]


def resolve_market_gate(output: Path, settings: dict, *, now: datetime | None = None) -> dict:
    """Read market_pulse.json to dynamically throttle short-term exposure and buy threshold."""
    base_exp = float(settings['max_exposure_pct'])
    base_pos = int(settings['max_positions'])
    base_score = int(settings['min_buy_score'])
    if not settings.get('follow_market_pulse', True):
        return {
            'enabled': False, 'pulse_score': None, 'allow_new_buys': True,
            'max_exposure_pct': base_exp, 'max_positions': base_pos, 'min_buy_score': base_score,
            'label': '已关闭大盘情绪控仓（按固定上限运行）',
        }
    clock = (now or datetime.now(CST)).astimezone(CST)
    pulse = _read_json(Path(output) / 'market_pulse.json', None)
    stamp = parse_provider_time(pulse.get('updated_at')) if isinstance(pulse, dict) else None
    if (not stamp or stamp.astimezone(CST).date() != clock.date()
            or not 0 <= (clock - stamp).total_seconds() <= 180
            or pulse.get('pool_day') not in (None, clock.date().isoformat())
            or not pulse.get('valid') or _finite(pulse.get('score')) is None):
        return {
            'enabled': True, 'pulse_score': None, 'allow_new_buys': True,
            'max_exposure_pct': min(base_exp, 50.0), 'max_positions': min(base_pos, 2),
            'min_buy_score': base_score + 5,
            'label': '大盘情绪待刷新，默认保守控仓 ≤50%',
        }
    score = int(round(float(pulse['score'])))
    if score < 30:
        return {
            'enabled': True, 'pulse_score': score, 'allow_new_buys': False,
            'max_exposure_pct': 0.0, 'max_positions': 0, 'min_buy_score': 100,
            'label': f'大盘冰点（情绪 {score}/100）· 暂停新开买入，仅执行止损止盈',
        }
    if score < 45:
        return {
            'enabled': True, 'pulse_score': score, 'allow_new_buys': True,
            'max_exposure_pct': min(base_exp, 35.0), 'max_positions': min(base_pos, 2),
            'min_buy_score': max(base_score, 74),
            'label': f'大盘低迷（情绪 {score}/100）· 轻仓试错 ≤35%，精选高分强势股',
        }
    if score < 60:
        return {
            'enabled': True, 'pulse_score': score, 'allow_new_buys': True,
            'max_exposure_pct': min(base_exp, 60.0), 'max_positions': min(base_pos, 3),
            'min_buy_score': base_score,
            'label': f'大盘震荡（情绪 {score}/100）· 控仓 ≤60%，低吸/转强为主',
        }
    return {
        'enabled': True, 'pulse_score': score, 'allow_new_buys': True,
        'max_exposure_pct': base_exp, 'max_positions': base_pos, 'min_buy_score': base_score,
        'label': f'大盘活跃（情绪 {score}/100）· 正常仓位 ≤{base_exp:g}%，积极轮动',
    }


def score_short_term_candidate(quote: dict, ma_info: dict | None, settings: dict, *, min_score: int | None = None):
    """Score a short-term momentum candidate (0-100) and check strict anti-chase gates."""
    blockers = []
    name = quote.get('name', '')
    if 'ST' in name.upper() or '退' in name:
        blockers.append('ST/退市风险')
    if quote.get('at_limit_up'):
        blockers.append('已涨停封板无法买入')
    if quote.get('at_limit_down'):
        blockers.append('跌停状态')

    px = _finite(quote.get('price'))
    pct = _finite(quote.get('pct'))
    hi = _finite(quote.get('high'))
    op = _finite(quote.get('open'))
    vwap = _finite(quote.get('vwap'))
    turn = _finite(quote.get('turnover'))
    if px is None or pct is None:
        return 0, False, ['缺少有效盘口价格']

    min_pct = float(settings['min_intraday_pct'])
    max_pct = float(settings['max_intraday_pct'])
    if pct < min_pct:
        blockers.append(f'当日涨幅 {pct:+.2f}% 低于启动门槛 {min_pct:g}%')
    elif pct > max_pct:
        blockers.append(f'当日涨幅 {pct:+.2f}% 高于防追高上限 {max_pct:g}%')

    if quote.get('type') == 'stock' and turn is not None:
        if turn < float(settings['min_turnover_pct']):
            blockers.append(f'换手率 {turn:.1f}% 偏低（<{settings["min_turnover_pct"]:g}%）')
        elif turn > float(settings['max_turnover_pct']):
            blockers.append(f'换手率 {turn:.1f}% 过大（防爆量派发）')

    pullback_from_high = ((hi - px) / hi * 100.0) if (hi and hi > 0) else 0.0
    if pullback_from_high > 2.8:
        blockers.append(f'距日内高点回撤 {pullback_from_high:.1f}%（防上影线诱多）')

    vwap_ok = bool(vwap and px >= vwap * 0.996)
    if vwap and px < vwap * 0.992:
        blockers.append(f'现价低于分时均价 VWAP({vwap:.2f})，承接偏弱')

    # Transparent 100-point short-term scoring
    score = 0.0
    # 1. Intraday momentum sweet spot (+2%~+5.5% scores highest, /30)
    if 2.0 <= pct <= 5.5:
        score += 28.0
    elif min_pct <= pct <= max_pct:
        score += 21.0
    elif pct > 0:
        score += 12.0
    else:
        score += 4.0

    # 2. Intraday tape quality: above VWAP + tight near high + red candle (/30)
    if vwap_ok:
        score += 12.0
    if op and px >= op:
        score += 8.0
    if pullback_from_high <= 1.2:
        score += 10.0
    elif pullback_from_high <= 2.5:
        score += 6.0

    # 3. Active liquidity / turnover sweet spot (/20)
    if turn is not None:
        if 4.0 <= turn <= 16.0:
            score += 20.0
        elif 2.5 <= turn <= 24.0:
            score += 14.0
        elif turn > 0:
            score += 7.0
    else:
        score += 10.0

    # 4. Daily MA trend alignment (/20)
    ma = ma_info or {}
    ma5, ma10, ma20 = _finite(ma.get('ma5')), _finite(ma.get('ma10')), _finite(ma.get('ma20'))
    if ma5 and px > ma5:
        score += 8.0
    elif ma5 and px < ma5 * 0.985:
        blockers.append(f'现价仍在 MA5({ma5:.2f}) 下方')
    if ma10 and px > ma10:
        score += 6.0
    if ma20 and px > ma20:
        score += 6.0
    elif ma20 is None and ma5 and px > ma5:
        score += 6.0

    final_score = int(round(max(0.0, min(100.0, score))))
    threshold = int(min_score if min_score is not None else settings['min_buy_score'])
    if final_score < threshold:
        blockers.append(f'短线综合分 {final_score} 低于门槛 {threshold}')
    return final_score, (not blockers), blockers


def sellable_qty(pos: dict, today_str: str) -> int:
    """Compute A-share T+1 sellable quantity for a position on today_str."""
    qty = int(pos.get('quantity') or 0)
    if qty <= 0:
        return 0
    if pos.get('buy_date') == today_str:
        return 0
    if pos.get('bought_today_date') == today_str:
        locked = int(pos.get('bought_today_qty') or 0)
        return max(0, qty - locked)
    return qty


def evaluate_position_exit(pos: dict, quote: dict, ma_info: dict | None, settings: dict,
                           now: datetime, calendar_dates: list[str] | None = None):
    """Evaluate short-term exit triggers for an existing position (respecting A-share T+1)."""
    today_str = now.astimezone(CST).date().isoformat()
    qty = sellable_qty(pos, today_str)
    if int(pos.get('quantity') or 0) <= 0:
        return False, 0, None, None
    # Strictly enforce A-share T+1
    if qty <= 0:
        return False, 0, 't1_locked', '当日新买受 T+1 限制，次日可卖'
    if quote.get('at_limit_down'):
        return False, 0, 'limit_down', '跌停封板暂无法卖出'

    px = _finite(quote.get('price'))
    cost = _finite(pos.get('avg_cost'))
    if not px or not cost:
        return False, 0, None, None

    pnl_pct = (px - cost) / cost * 100.0
    peak = max(float(pos.get('peak_price') or cost), px)
    peak_pnl_pct = (peak - cost) / cost * 100.0
    dd_from_peak = (peak - px) / peak * 100.0 if peak > 0 else 0.0
    stop_loss = _finite(pos.get('stop_loss')) or _tick_round(cost * (1 - settings['stop_loss_pct'] / 100.0), pos['type'])
    tp1 = _finite(pos.get('tp1')) or _tick_round(cost * (1 + settings['tp1_pct'] / 100.0), pos['type'])
    tp2 = _finite(pos.get('tp2')) or _tick_round(cost * (1 + settings['tp2_pct'] / 100.0), pos['type'])

    # 1. Rigid stop-loss / raised breakeven stop (full sellable exit)
    if px <= stop_loss:
        lbl = '保本止损' if pos.get('breakeven_raised') else '刚性止损'
        return True, qty, 'stop_loss', f'触发短线{lbl}（现价 {px:.2f} ≤ 止损位 {stop_loss:.2f}，浮盈 {pnl_pct:+.2f}%）'

    # 2. TP2 target reached (full sellable exit)
    if px >= tp2:
        return True, qty, 'take_profit_2', f'触及第二止盈目标 +{settings["tp2_pct"]:g}%（现价 {px:.2f} ≥ {tp2:.2f}，浮盈 {pnl_pct:+.2f}%），落袋为安'

    # 3. Trailing profit lock (anti-rollercoaster: armed once peak gain >= trailing_arm_pct)
    if peak_pnl_pct >= float(settings['trailing_arm_pct']) and dd_from_peak >= float(settings['trailing_drawdown_pct']):
        return True, qty, 'trailing_stop', f'触发移动止盈（最高浮盈 +{peak_pnl_pct:.1f}%，从高点 {peak:.2f} 回撤 {dd_from_peak:.1f}%），锁定利润 {pnl_pct:+.2f}%'

    # 4. TP1 staged half-exit (if not yet taken and >= 200 shares sellable)
    if not pos.get('tp1_done') and px >= tp1:
        half_lots = (qty // 200) * 100
        sell_qty = half_lots if half_lots >= 100 else qty
        if sell_qty < qty:
            msg = f'触及第一止盈 +{settings["tp1_pct"]:g}%（现价 {px:.2f} ≥ {tp1:.2f}），先兑现 {sell_qty} 股并将残仓止损上移至保本位'
        else:
            msg = f'触及第一止盈 +{settings["tp1_pct"]:g}%（现价 {px:.2f} ≥ {tp1:.2f}），整手 {sell_qty} 股全额落袋'
        return True, sell_qty, 'take_profit_1', msg

    # 5. Short-term time stop & tail-session weakness rotation (after 14:40)
    held_days = trading_days_held(pos.get('buy_date', ''), today_str, calendar_dates)
    clock_t = now.astimezone(CST).time()
    ma5 = _finite((ma_info or {}).get('ma5'))
    if clock_t >= time(14, 40):
        if held_days >= int(settings['max_hold_days']) and pnl_pct < float(settings['tp1_pct']):
            return True, qty, 'time_stop', f'已持有 {held_days} 个交易日达短线周期上限且未走主升（浮盈 {pnl_pct:+.2f}%），尾盘腾仓换血'
        if held_days >= 3 and pnl_pct < 1.5 and ma5 and px < ma5:
            return True, qty, 'weak_rotation', f'持有 {held_days} 日滞涨（{pnl_pct:+.2f}%）且尾盘跌破 MA5({ma5:.2f})，主动轮换'

    return False, 0, None, None


def _apply_sell(state: dict, pos: dict, sell_qty: int, fill_px: float, source_stamp: datetime,
                trigger: str, reason: str, now: datetime, *, auto: bool = True) -> dict:
    asset_type = pos['type']
    gross = _money(fill_px * sell_qty)
    fee = compute_trade_fee(asset_type, 'sell', gross)
    net_cash = _money(gross - fee['total'])
    cost_basis = _money(pos['avg_cost'] * sell_qty)
    realized = _money(net_cash - cost_basis)
    realized_pct = round(realized / cost_basis * 100.0, 2) if cost_basis > 0 else 0.0

    state['cash'] = _money(state['cash'] + net_cash)
    seq = len(state['trades']) + 1
    trade = {
        'seq': seq,
        'at': now.astimezone(CST).isoformat(timespec='seconds'),
        'source_timestamp': source_stamp.isoformat(),
        'code': pos['code'],
        'name': pos['name'],
        'type': asset_type,
        'side': 'sell',
        'quantity': sell_qty,
        'price': fill_px,
        'gross': gross,
        'fee': fee,
        'net_cash_delta': net_cash,
        'realized_pnl': realized,
        'realized_pct': realized_pct,
        'trigger': trigger,
        'reason': reason,
        'auto': auto,
    }
    state['trades'].append(trade)
    state['closed_trades'].append({
        'code': pos['code'],
        'name': pos['name'],
        'buy_date': pos.get('buy_date'),
        'sell_date': now.astimezone(CST).date().isoformat(),
        'hold_days': pos.get('hold_days', 0),
        'avg_cost': pos['avg_cost'],
        'sell_price': fill_px,
        'quantity': sell_qty,
        'realized_pnl': realized,
        'realized_pct': realized_pct,
        'trigger': trigger,
        'reason': reason,
    })

    remaining = int(pos['quantity']) - sell_qty
    if remaining <= 0:
        state['positions'].pop(pos['code'], None)
    else:
        pos['quantity'] = remaining
        if trigger == 'take_profit_1':
            pos['tp1_done'] = True
            pos['breakeven_raised'] = True
            pos['stop_loss'] = _tick_round(pos['avg_cost'] * 1.005, asset_type)
    return trade


def _apply_buy(state: dict, quote: dict, buy_qty: int, fill_px: float, source_stamp: datetime,
               trigger: str, reason: str, now: datetime, *, auto: bool = True) -> dict:
    asset_type = quote.get('type', _asset_type(quote['code']))
    gross = _money(fill_px * buy_qty)
    fee = compute_trade_fee(asset_type, 'buy', gross)
    total_cost = _money(gross + fee['total'])
    if total_cost > state['cash'] + 0.01:
        raise ValueError('模拟可用现金不足')

    state['cash'] = _money(state['cash'] - total_cost)
    settings = state['settings']
    code = quote['code']
    today_str = now.astimezone(CST).date().isoformat()
    existing = state['positions'].get(code)
    if existing:
        new_qty = existing['quantity'] + buy_qty
        new_cost = round((existing['avg_cost'] * existing['quantity'] + total_cost) / new_qty, 4)
        prev_locked = int(existing.get('bought_today_qty') or 0) if existing.get('bought_today_date') == today_str else 0
        existing.update(
            quantity=new_qty,
            avg_cost=new_cost,
            bought_today_date=today_str,
            bought_today_qty=prev_locked + buy_qty,
            stop_loss=_tick_round(new_cost * (1 - settings['stop_loss_pct'] / 100.0), asset_type),
            tp1=_tick_round(new_cost * (1 + settings['tp1_pct'] / 100.0), asset_type),
            tp2=_tick_round(new_cost * (1 + settings['tp2_pct'] / 100.0), asset_type),
            peak_price=max(float(existing.get('peak_price') or fill_px), fill_px),
        )
    else:
        unit_cost = round(total_cost / buy_qty, 4)
        state['positions'][code] = {
            'code': code,
            'name': quote['name'],
            'type': asset_type,
            'quantity': buy_qty,
            'avg_cost': unit_cost,
            'buy_price': fill_px,
            'buy_date': today_str,
            'bought_today_date': today_str,
            'bought_today_qty': buy_qty,
            'hold_days': 0,
            'peak_price': fill_px,
            'stop_loss': _tick_round(unit_cost * (1 - settings['stop_loss_pct'] / 100.0), asset_type),
            'tp1': _tick_round(unit_cost * (1 + settings['tp1_pct'] / 100.0), asset_type),
            'tp2': _tick_round(unit_cost * (1 + settings['tp2_pct'] / 100.0), asset_type),
            'tp1_done': False,
            'breakeven_raised': False,
            'last_price': quote['price'],
            'market_value': _money(quote['price'] * buy_qty),
            'unrealized_pnl': _money(quote['price'] * buy_qty - total_cost),
            'unrealized_pct': round((quote['price'] - unit_cost) / unit_cost * 100.0, 2),
            'buy_reason': reason,
        }

    seq = len(state['trades']) + 1
    trade = {
        'seq': seq,
        'at': now.astimezone(CST).isoformat(timespec='seconds'),
        'source_timestamp': source_stamp.isoformat(),
        'code': code,
        'name': quote['name'],
        'type': asset_type,
        'side': 'buy',
        'quantity': buy_qty,
        'price': fill_px,
        'gross': gross,
        'fee': fee,
        'net_cash_delta': -total_cost,
        'realized_pnl': None,
        'realized_pct': None,
        'trigger': trigger,
        'reason': reason,
        'auto': auto,
    }
    state['trades'].append(trade)
    return trade


def _refresh_marks_and_equity(state: dict, quotes: dict[str, dict], today_str: str, calendar_dates: list[str] | None):
    mv_total = 0.0
    for code, pos in state['positions'].items():
        q = quotes.get(code)
        px = _finite((q or {}).get('price')) or _finite(pos.get('last_price')) or pos['avg_cost']
        pos['last_price'] = round(px, 3)
        if q:
            pos['peak_price'] = round(max(float(pos.get('peak_price') or pos['avg_cost']), px), 3)
            pos['last_quote_asof'] = _quote_stamp(q).isoformat()
        pos['hold_days'] = trading_days_held(pos.get('buy_date', ''), today_str, calendar_dates)
        pos['sellable'] = sellable_qty(pos, today_str)
        mv = _money(px * int(pos['quantity']))
        cost_total = _money(pos['avg_cost'] * int(pos['quantity']))
        pos['market_value'] = mv
        pos['unrealized_pnl'] = _money(mv - cost_total)
        pos['unrealized_pct'] = round((px - pos['avg_cost']) / pos['avg_cost'] * 100.0, 2) if pos['avg_cost'] > 0 else 0.0
        if q and _finite(q.get('pct')) is not None:
            pos['daily_pct'] = q['pct']
        mv_total += mv

    equity = _money(state['cash'] + mv_total)
    state['last_equity'] = equity
    state['valuation_complete'] = state['positions'].keys() <= quotes.keys()
    if not state['valuation_complete']:
        return equity, mv_total
    if equity > state['high_water']:
        state['high_water'] = equity
    dd = _money(max(0.0, state['high_water'] - equity))
    if dd > state.get('max_drawdown', 0.0):
        state['max_drawdown'] = dd
        state['max_drawdown_pct'] = round(dd / state['high_water'] * 100.0, 2) if state['high_water'] > 0 else 0.0

    ret_pct = round((equity - state['initial_cash']) / state['initial_cash'] * 100.0, 2) if state['initial_cash'] > 0 else 0.0
    curve = state.setdefault('equity_curve', [])
    point = {'date': today_str, 'equity': equity, 'return_pct': ret_pct}
    if curve and curve[-1].get('date') == today_str:
        curve[-1] = point
    else:
        curve.append(point)
        if len(curve) > 120:
            del curve[:-120]
    return equity, mv_total


def _append_log(state: dict, now: datetime, phase: str, action: str, summary: str, details: list[str] | None = None):
    logs = state.setdefault('decision_log', [])
    entry = {
        'at': now.astimezone(CST).isoformat(timespec='seconds'),
        'phase': phase,
        'action': action,
        'summary': summary,
        'details': (details or [])[:12],
    }
    # Deduplicate repetitive idle/wait messages with identical summary within 15 minutes
    if action in ('idle', 'wait') and logs and logs[-1].get('action') == action and logs[-1].get('summary') == summary:
        try:
            prev_dt = datetime.fromisoformat(logs[-1]['at']).astimezone(CST)
            if 0 <= (now.astimezone(CST) - prev_dt).total_seconds() < 900:
                logs[-1]['at'] = entry['at']
                logs[-1]['details'] = entry['details']
                return
        except ValueError:
            pass
    logs.append(entry)
    if len(logs) > 120:
        del logs[:-120]


def run_short_term_tick(output: Path, cfg_path: Path | None = None, *, now: datetime | None = None,
                        force: bool = False, quote_fetcher=None, ma_fetcher=None,
                        pulse_reader=None, calendar_reader=None) -> dict:
    """Execute one valuation + short-term strategy decision cycle under file lock."""
    output = Path(output)
    store = output / SUBDIR
    store.mkdir(parents=True, exist_ok=True)
    clock = (now or datetime.now(CST)).astimezone(CST)
    today_str = clock.date().isoformat()

    with (store / 'paper_short_term.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'ok': False, 'status': 'busy', 'message': '短线模拟引擎正在巡检中'}

        state = ensure_state(output, now=clock)
        settings = state['settings']
        cfg = _read_json(Path(cfg_path), {}) if cfg_path else {}
        cal_dates = calendar_reader() if calendar_reader else verified_calendar_dates(output, clock)
        prior_session = max((day for day in cal_dates or [] if day < today_str), default=None)

        # Collect codes: all current holdings + short-term candidate pool
        cand_pairs = collect_candidates(output, cfg, state, allow_network=(quote_fetcher is None))
        all_codes = list(dict.fromkeys(list(state['positions'].keys()) + [c for c, _ in cand_pairs]))

        ma_map = (ma_fetcher(all_codes, store, today_str) if ma_fetcher
                  else fetch_ma_snapshot(all_codes, store, today_str, prior_session))
        ma_map = {code: row for code, row in ma_map.items() if prior_session and row.get('asof') == prior_session}
        fetcher = quote_fetcher or fetch_batch_quotes
        try:
            quotes = fetcher(all_codes) if all_codes else {}
        except Exception as exc:
            state['last_tick_at'] = clock.isoformat(timespec='seconds')
            state['last_tick_status'] = 'error'
            state['last_tick_summary'] = f'行情拉取失败：{type(exc).__name__}'
            _atomic_write(store / 'state.json', state)
            return {'ok': False, 'status': 'error', 'message': state['last_tick_summary']}

        if now is None:
            clock = datetime.now(CST)
            today_str = clock.date().isoformat()
        in_session, session_msg = is_trading_session(clock, cal_dates)
        gate = pulse_reader(output, settings) if pulse_reader else resolve_market_gate(output, settings, now=clock)
        state['market_gate'] = gate
        fresh_quotes, quote_errors = {}, {}
        for code, quote in quotes.items():
            try:
                _fresh_quote(quote, clock)
                if quote.get('code') != code:
                    raise ValueError('证券行情代码不匹配')
                fresh_quotes[code] = quote
            except ValueError as error:
                quote_errors[code] = str(error)

        # 1. Refresh current position marks & equity
        equity, mv_total = _refresh_marks_and_equity(state, fresh_quotes, today_str, cal_dates)

        # 2. Score candidate snapshot (always visible in UI so user sees what engine is watching!)
        scored_candidates, entry_books = [], {}
        for code, source_label in cand_pairs:
            q = quotes.get(code)
            if not q:
                continue
            sc, ok, blockers = score_short_term_candidate(
                q, ma_map.get(code), settings, min_score=gate['min_buy_score']
            )
            if code in quote_errors:
                blockers.insert(0, quote_errors[code])
            elif in_session and code not in state['positions']:
                try:
                    entry_books[code] = _execution_book(state, code, 'buy', q, clock)
                except ValueError as error:
                    blockers.insert(0, str(error))
            scored_candidates.append({
                'code': code,
                'name': q['name'],
                'source': source_label,
                'price': q['price'],
                'pct': q['pct'],
                'turnover': q['turnover'],
                'vwap': q.get('vwap'),
                'ma5': (ma_map.get(code) or {}).get('ma5'),
                'ma20': (ma_map.get(code) or {}).get('ma20'),
                'score': sc,
                'eligible': ok and in_session and not blockers and code not in state['positions'],
                'held': code in state['positions'],
                'blockers': blockers[:3],
            })
        scored_candidates.sort(key=lambda r: (not r['eligible'], -r['score'], -(r['pct'] or -99)))
        state['candidate_snapshot'] = scored_candidates[:20]

        executed_trades = []
        details = []

        if not in_session:
            summary = f'{session_msg}，{len(scored_candidates)} 只短线候选仅供观察。'
            if not state['valuation_complete']:
                summary += ' 当前估值含上次已核验价格。'
            _append_log(state, clock, 'off_session', 'idle', summary)
            state['last_tick_status'] = 'idle'
            state['last_tick_summary'] = summary
        elif not settings.get('auto_enabled', True):
            summary = '自动短线交易已关闭（仅更新估值与候选打分，可随时手工模拟或开启自动交易）。'
            _append_log(state, clock, 'paused', 'wait', summary)
            state['last_tick_status'] = 'paused'
            state['last_tick_summary'] = summary
        else:
            # --- Phase A: Evaluate EXITS first (frees cash & protects downside) ---
            for code in list(state['positions'].keys()):
                pos = state['positions'][code]
                q = fresh_quotes.get(code)
                if not q:
                    details.append(f"{pos['name']}：{quote_errors.get(code, '本轮未收到源报价')}，待核验后复核退出")
                    continue
                should_sell, sell_qty, trigger, reason = evaluate_position_exit(
                    pos, q, ma_map.get(code), settings, clock, cal_dates
                )
                if should_sell and sell_qty > 0:
                    try:
                        fill_px, capacity, stamp = _execution_book(state, code, 'sell', q, clock)
                        if sell_qty > capacity:
                            raise ValueError(f'计划卖出 {sell_qty} 股，盘口剩余可成交量 {capacity} 股')
                    except ValueError as error:
                        details.append(f"{pos['name']}：{error}")
                        continue
                    fill = _apply_sell(state, pos, sell_qty, fill_px, stamp, trigger, reason, clock, auto=True)
                    executed_trades.append(fill)
                    details.append(f"卖出 {fill['name']}({fill['code']}) {fill['quantity']}股 @ {fill['price']}：{reason}")

            # Recompute equity/exposure after exits
            equity, mv_total = _refresh_marks_and_equity(state, fresh_quotes, today_str, cal_dates)

            # --- Phase B: Evaluate SHORT-TERM BUYS (09:40 - 14:45, obeying market gate & caps) ---
            hm = clock.hour * 60 + clock.minute
            in_buy_window = (9 * 60 + 40 <= hm < 11 * 60 + 30) or (13 * 60 <= hm <= 14 * 60 + 45)
            buys_today = sum(
                1 for t in state['trades']
                if t['side'] == 'buy' and str(t['at'])[:10] == today_str
            )
            max_exp_yuan = equity * gate['max_exposure_pct'] / 100.0
            single_cap_yuan = equity * float(settings['max_single_pct']) / 100.0

            if not gate['allow_new_buys']:
                details.append(gate['label'])
            elif not state['valuation_complete']:
                details.append('已有持仓报价待核验，暂停组合定仓')
            elif not in_buy_window:
                details.append('当前不在新开窗口（09:40–14:45），仅盯盘持仓退出')
            elif buys_today >= int(settings['max_daily_buys']):
                details.append(f'今日已新开 {buys_today} 笔，达到单日上限')
            elif len(state['positions']) >= gate['max_positions']:
                details.append(f'当前持仓 {len(state["positions"])} 只，已达上限 {gate["max_positions"]} 只')
            else:
                for cand in scored_candidates:
                    if not cand['eligible'] or cand['code'] in state['positions']:
                        continue
                    if buys_today >= int(settings['max_daily_buys']):
                        break
                    if len(state['positions']) >= gate['max_positions']:
                        break
                    avail_exp = max(0.0, max_exp_yuan - mv_total)
                    budget = min(state['cash'] - 20.0, single_cap_yuan, avail_exp)
                    if budget <= 0:
                        break
                    q = fresh_quotes[cand['code']]
                    fill_px, capacity, stamp = entry_books[cand['code']]
                    qty = math.floor(min(budget / fill_px, capacity) / 100.0) * 100
                    if qty < 100:
                        continue
                    reason = (
                        f"短线动量入选（评分 {cand['score']}/100，来源：{cand['source']}，"
                        f"日内 {cand['pct']:+.2f}%，换手 {cand['turnover'] or '—'}%，站稳均线与分时均价）；"
                        f"{gate['label']}"
                    )
                    try:
                        fill = _apply_buy(state, q, qty, fill_px, stamp, 'short_momentum_buy', reason, clock, auto=True)
                        executed_trades.append(fill)
                        buys_today += 1
                        equity, mv_total = _refresh_marks_and_equity(state, fresh_quotes, today_str, cal_dates)
                        details.append(f"买入 {fill['name']}({fill['code']}) {fill['quantity']}股 @ {fill['price']}：{reason}")
                    except ValueError:
                        continue

            if executed_trades:
                for cand in state['candidate_snapshot']:
                    cand['held'] = cand['code'] in state['positions']
                    if cand['held']:
                        cand['eligible'] = False
                summary = f'本轮自动执行 {len(executed_trades)} 笔短线模拟成交。'
                _append_log(state, clock, 'intraday', 'trade', summary, details)
                state['last_tick_status'] = 'traded'
            else:
                top_note = ''
                if scored_candidates:
                    top = scored_candidates[0]
                    top_note = f" 候选榜首 {top['name']}({top['score']}分)：{'；'.join(top['blockers']) or '等待仓位额度'}。"
                summary = f"盘中巡检完成（{gate['label']}），本轮暂无满足触发条件的买卖。{top_note}"
                if not state['valuation_complete']:
                    summary += ' 当前估值含上次已核验价格。'
                _append_log(state, clock, 'intraday', 'wait', summary, details)
                state['last_tick_status'] = 'ok'
            state['last_tick_summary'] = summary

        state['last_tick_at'] = clock.isoformat(timespec='seconds')
        state['updated_at'] = clock.isoformat(timespec='seconds')
        _atomic_write(store / 'state.json', state)
        return {
            'ok': True,
            'status': state['last_tick_status'],
            'message': state['last_tick_summary'],
            'executed_count': len(executed_trades),
            'snapshot': build_short_term_view(output, now=clock),
        }


def execute_manual_short_trade(output: Path, code: str, side: str, quantity: int, reason: str,
                               *, now: datetime | None = None, quote_fetcher=None) -> dict:
    """Manual virtual buy/sell in the short-term paper ledger (obeys T+1 & realistic fees)."""
    code = str(code or '').strip().zfill(6)
    if not _valid_code(code):
        raise ValueError('请输入合法的 6 位沪深股票或 ETF 代码')
    if side not in ('buy', 'sell'):
        raise ValueError('方向仅支持 buy 或 sell')
    if type(quantity) is not int or quantity < 100 or quantity % 100 != 0:
        raise ValueError('模拟买卖数量须为 100 的正整数倍')
    reason = str(reason or '').strip()[:200] or ('手动短线买入' if side == 'buy' else '手动短线卖出')

    output = Path(output)
    store = output / SUBDIR
    store.mkdir(parents=True, exist_ok=True)
    clock = (now or datetime.now(CST)).astimezone(CST)
    cal_dates = verified_calendar_dates(output, clock)
    in_session, message = is_trading_session(clock, cal_dates)
    if not in_session:
        raise ValueError(message)

    fetcher = quote_fetcher or fetch_batch_quotes
    quotes = fetcher([code])
    q = quotes.get(code)
    if not q:
        raise ValueError(f'暂未获取到 {code} 的有效实时行情')

    with (store / 'paper_short_term.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if now is None:
            clock = datetime.now(CST)
        in_session, message = is_trading_session(clock, cal_dates)
        if not in_session:
            raise ValueError(message)
        today_str = clock.date().isoformat()
        state = ensure_state(output, now=clock)
        fill_px, capacity, stamp = _execution_book(state, code, side, q, clock)
        if quantity > capacity:
            raise ValueError(f'超过同一盘口快照剩余可成交量，本次上限 {capacity:,} 股/份')
        if side == 'buy':
            fill = _apply_buy(state, q, quantity, fill_px, stamp, 'manual_buy', reason, clock, auto=False)
        else:
            pos = state['positions'].get(code)
            if not pos or int(pos['quantity']) < quantity:
                raise ValueError(f'{code} 模拟持仓不足 {quantity} 股')
            avail_sell = sellable_qty(pos, today_str)
            if avail_sell < quantity:
                raise ValueError(f'A 股 T+1 限制：当前仅 {avail_sell} 股可卖（当日新买须次日才可卖出）')
            fill = _apply_sell(state, pos, quantity, fill_px, stamp, 'manual_sell', reason, clock, auto=False)

        _refresh_marks_and_equity(state, {code: q}, today_str, cal_dates)
        _append_log(state, clock, 'manual', 'trade',
                    f"手动模拟{'买入' if side == 'buy' else '卖出'} {fill['name']}({code}) {quantity}股 @ {fill['price']}：{reason}")
        state['updated_at'] = clock.isoformat(timespec='seconds')
        _atomic_write(store / 'state.json', state)
        return {'ok': True, 'trade': fill, 'snapshot': build_short_term_view(output, now=clock)}


def update_short_term_settings(output: Path, body: dict, *, now: datetime | None = None) -> dict:
    output = Path(output)
    store = output / SUBDIR
    store.mkdir(parents=True, exist_ok=True)
    clock = (now or datetime.now(CST)).astimezone(CST)
    with (store / 'paper_short_term.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = ensure_state(output, now=clock)
        state['settings'] = normalize_settings(body, state['settings'])
        s = state['settings']
        for pos in state['positions'].values():
            cost = float(pos['avg_cost'])
            at = pos.get('type', 'stock')
            new_sl = _tick_round(cost * (1 - s['stop_loss_pct'] / 100.0), at)
            if pos.get('breakeven_raised'):
                pos['stop_loss'] = max(float(pos.get('stop_loss') or new_sl), _tick_round(cost * 1.005, at))
            else:
                pos['stop_loss'] = new_sl
            pos['tp1'] = _tick_round(cost * (1 + s['tp1_pct'] / 100.0), at)
            pos['tp2'] = _tick_round(cost * (1 + s['tp2_pct'] / 100.0), at)
        state['updated_at'] = clock.isoformat(timespec='seconds')
        _append_log(state, clock, 'config', 'settings',
                    f"已更新短线规则：自动交易{'开启' if state['settings']['auto_enabled'] else '关闭'}，止损 -{state['settings']['stop_loss_pct']:g}% / 一盈 +{state['settings']['tp1_pct']:g}% / 二盈 +{state['settings']['tp2_pct']:g}% / 最长 {state['settings']['max_hold_days']} 日。")
        _atomic_write(store / 'state.json', state)
        return {'ok': True, 'settings': state['settings'], 'snapshot': build_short_term_view(output, now=clock)}


def reset_short_term_account(output: Path, *, initial_cash: float = 100000.0, now: datetime | None = None) -> dict:
    cash = _finite(initial_cash)
    if cash is None or not (10000.0 <= cash <= 10_000_000.0):
        raise ValueError('重置虚拟资金须在 10,000 ~ 10,000,000 元之间')
    output = Path(output)
    store = output / SUBDIR
    store.mkdir(parents=True, exist_ok=True)
    clock = (now or datetime.now(CST)).astimezone(CST)
    with (store / 'paper_short_term.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = _read_json(store / 'state.json', {})
        old_settings = old.get('settings') if isinstance(old, dict) else None
        fresh = default_state(initial_cash=cash, now=clock, settings=old_settings)
        _atomic_write(store / 'state.json', fresh)
        return {'ok': True, 'message': f'短线模拟账户已重置为 ¥{cash:,.2f} 虚拟现金。',
                'snapshot': build_short_term_view(output, now=clock)}


def build_short_term_view(output: Path, *, now: datetime | None = None) -> dict:
    clock = (now or datetime.now(CST)).astimezone(CST)
    state = ensure_state(Path(output), now=clock)
    today_str = clock.date().isoformat()
    cal_dates = verified_calendar_dates(output, clock)
    in_session, session_msg = is_trading_session(clock, cal_dates)

    positions = []
    mv_total = 0.0
    for code, pos in sorted(state['positions'].items()):
        mv = _finite(pos.get('market_value')) or _money((pos.get('last_price') or pos['avg_cost']) * pos['quantity'])
        mv_total += mv
        positions.append({
            **pos,
            'sellable': sellable_qty(pos, today_str),
            'market_value': mv,
        })

    equity = _money(state['cash'] + mv_total)
    net_pnl = _money(equity - state['initial_cash'])
    return_pct = round(net_pnl / state['initial_cash'] * 100.0, 2) if state['initial_cash'] > 0 else 0.0
    exposure_pct = round(mv_total / equity * 100.0, 2) if equity > 0 else 0.0
    closed = state.get('closed_trades') or []
    wins = sum(1 for c in closed if (c.get('realized_pnl') or 0) > 0)
    win_rate = round(wins / len(closed) * 100.0, 1) if closed else None
    realized_total = _money(sum(float(c.get('realized_pnl') or 0) for c in closed))
    fees_total = _money(sum(float((t.get('fee') or {}).get('total') or 0) for t in state.get('trades') or []))

    return {
        'mode': 'paper_short_term',
        'in_session': in_session,
        'session_message': session_msg,
        'updated_at': state.get('updated_at'),
        'last_tick_at': state.get('last_tick_at'),
        'last_tick_status': state.get('last_tick_status'),
        'last_tick_summary': state.get('last_tick_summary'),
        'initial_cash': state['initial_cash'],
        'cash': state['cash'],
        'market_value': _money(mv_total),
        'valuation_complete': state.get('valuation_complete', not positions),
        'equity': equity,
        'net_pnl': net_pnl,
        'return_pct': return_pct,
        'exposure_pct': exposure_pct,
        'high_water': state['high_water'],
        'max_drawdown': state.get('max_drawdown', 0.0),
        'max_drawdown_pct': state.get('max_drawdown_pct', 0.0),
        'trade_count': len(state.get('trades') or []),
        'closed_count': len(closed),
        'win_rate_pct': win_rate,
        'realized_pnl': realized_total,
        'fees_paid': fees_total,
        'settings': state['settings'],
        'market_gate': state.get('market_gate') or resolve_market_gate(Path(output), state['settings'], now=clock),
        'positions': positions,
        'candidates': state.get('candidate_snapshot') or [],
        'trades': list(reversed((state.get('trades') or [])[-80:])),
        'decision_log': list(reversed((state.get('decision_log') or [])[-40:])),
        'equity_curve': (state.get('equity_curve') or [])[-60:],
    }


def start_short_term_worker(output: Path, cfg_path: Path | None = None):
    """Background worker that runs one short-term paper tick every 60s during market hours."""
    stop = threading.Event()
    output = Path(output)
    cfg_path = Path(cfg_path) if cfg_path else None

    def loop():
        # Warm up initial candidate snapshot shortly after boot
        try:
            run_short_term_tick(output, cfg_path)
        except Exception:
            pass
        while not stop.wait(TICK_INTERVAL_SECONDS):
            try:
                now = datetime.now(CST)
                if now.weekday() < 5 and _continuous_session(now.time()):
                    run_short_term_tick(output, cfg_path)
            except Exception:
                import logging
                logging.exception('Short-term paper worker tick failed')

    thread = threading.Thread(target=loop, name='paper-short-term', daemon=True)
    thread.start()
    return stop
