"""Short-term auto-trading paper portfolio engine (virtual ledger only, never real orders).

Strictly isolated from real config.json and from the archived 2026-11-13 contest ledger.
Enforces A-share T+1, realistic commission/stamp/transfer/slippage, limit-up/down blocks,
market-pulse exposure gating, rigid stop-loss, staged take-profit, trailing profit lock,
time-based rotation, and full transparent decision logs.
"""
from __future__ import annotations

from copy import deepcopy
import csv
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import threading
from zoneinfo import ZoneInfo
import requests

from market_pulse import verified_pulse_score
from paper_contest import remaining_book_depth
from paper_entry_confirmation import entry_blockers
from quote_health import parse_provider_time
from strategy_runtime import calendar_dates as verified_calendar_dates

CST = ZoneInfo('Asia/Shanghai')
SUBDIR = 'paper_short_term'
TICK_INTERVAL_SECONDS = 60
BASELINE_FILE = 'risk_comparison_baseline.json'
ENTRY_RISK_EQUITY_FRACTION = 0.0075
ENTRY_MAX_DRAWDOWN_PCT = 2.5
ENTRY_LOSS_WINDOW = 5
ENTRY_LOSS_THRESHOLD = 3
MAX_RET5_PCT = 15.0
MIN_STOCK_AMOUNT_WAN = 10000.0
PREVIOUS_LIMIT_UP_PENALTY = 10
PREVIOUS_LIMIT_UP_SOURCE = '昨涨停接力池'
PREVIOUS_LIMIT_UP_WATCH = '昨涨停接力池仅观察，暂不自动开仓'
OVERNIGHT_HISTORY_DAYS = 21
OVERNIGHT_MIN_SAMPLES = 10
OVERNIGHT_CACHE_VERSION = 3
OVERNIGHT_HISTORY_MISSING = '近端交易日跳空样本待核验，暂停自动开仓'
BUY_WINDOW_LABEL = '10:00–11:15 / 13:15–14:35'
STOP_COOLDOWN_MINUTES = 30
DAY_STOP_LOSS_MIN_YUAN = 400.0
DAY_STOP_LOSS_EQUITY_FRACTION = 0.005
BREAKEVEN_ARM_PCT = 4.5
EXIT_PRICE_BUFFER_FRACTION = 0.002
PULSE_REFRESH_COOLDOWN_SECONDS = 60
_LAST_PULSE_REFRESH_AT: dict[str, datetime] = {}
_HEADERS = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'}
_STOCK_CODE_RE = re.compile(r'^(?:(?:00|30|60)\d{4}|688\d{3})$')
_ETF_CODE_RE = re.compile(r'^(?:15|51|56|58)\d{4}$')

DEFAULT_SETTINGS = {
    'auto_enabled': True,
    'follow_market_pulse': True,
    'overnight_stress_enabled': False,
    'previous_limit_up_observation_only': False,
    'initial_cash': 100000.0,
    'max_positions': 4,
    'max_single_pct': 25.0,
    'max_exposure_pct': 80.0,
    'max_daily_buys': 2,
    'stop_loss_pct': 4.0,
    'tp1_pct': 6.5,
    'tp2_pct': 12.0,
    'trailing_arm_pct': 5.5,
    'trailing_drawdown_pct': 2.2,
    'max_hold_days': 5,
    'min_intraday_pct': 1.5,
    'max_intraday_pct': 5.0,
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


def _trade_risk_ceiling(equity: float, multiplier: float) -> float:
    return math.floor(max(0, equity * ENTRY_RISK_EQUITY_FRACTION * multiplier) * 100) / 100


def _in_buy_window(clock: datetime) -> bool:
    hm = clock.hour * 60 + clock.minute
    return 600 <= hm <= 675 or 795 <= hm <= 875


def _day_stop_loss_limit(equity: float) -> float:
    return _money(max(DAY_STOP_LOSS_MIN_YUAN, equity * DAY_STOP_LOSS_EQUITY_FRACTION))


def _entry_source(trade: dict) -> str:
    if trade.get('entry_source'):
        return trade['entry_source']
    if trade.get('auto') is False:
        return '手动模拟'
    legacy = re.search(r'来源：([^，；）]+)', str(trade.get('reason') or ''))
    return legacy[1].strip() if legacy else '来源未记录'


def _position_cycles(trades: list[dict]) -> list[dict]:
    """Group original cash movements from first buy through the final sell."""
    open_positions = {}
    invalid_codes = set()
    closed = []
    for index, trade in enumerate(trades, start=1):
        code = trade.get('code')
        side = trade.get('side')
        if not isinstance(code, str) or code in invalid_codes or side not in ('buy', 'sell'):
            continue
        quantity = trade.get('quantity')
        cash_delta = _finite(trade.get('net_cash_delta'))
        if type(quantity) is not int or quantity <= 0 or cash_delta is None:
            invalid_codes.add(code)
            continue
        if side == 'buy':
            position = open_positions.setdefault(code, {
                'open_index': index, 'source': _entry_source(trade), 'quantity': 0, 'net_pnl': 0.0,
            })
            position['quantity'] += quantity
            position['net_pnl'] = _money(position['net_pnl'] + cash_delta)
            continue
        position = open_positions.get(code)
        if not position or quantity > position['quantity']:
            invalid_codes.add(code)
            continue
        position['quantity'] -= quantity
        position['net_pnl'] = _money(position['net_pnl'] + cash_delta)
        if not position['quantity']:
            closed.append(open_positions.pop(code))
    return closed


def _cycle_summary(cycles: list[dict]) -> dict:
    count = len(cycles)
    wins = sum(row['net_pnl'] > 0 for row in cycles)
    return {
        'closed_count': count,
        'winning_count': wins,
        'win_rate_pct': round(wins / count * 100, 1) if count else None,
        'net_pnl': _money(sum(row['net_pnl'] for row in cycles)),
    }


def _performance_by_source(cycles: list[dict]) -> list[dict]:
    grouped = {}
    for row in cycles:
        grouped.setdefault(row['source'], []).append(row)
    return [{'source': source, **_cycle_summary(rows)} for source, rows in grouped.items()]


def _upgrade_performance(cycles: list[dict], marker: dict | None) -> dict | None:
    if (not isinstance(marker, dict) or type(marker.get('first_trade_index')) is not int
            or not isinstance(marker.get('since'), str)):
        return None
    boundary = marker['first_trade_index']
    prior = [row for row in cycles if row['open_index'] < boundary]
    current = [row for row in cycles if row['open_index'] >= boundary]
    return {
        'since': marker['since'],
        'before': {**_cycle_summary(prior), 'source_performance': _performance_by_source(prior)},
        'after': {**_cycle_summary(current), 'source_performance': _performance_by_source(current)},
    }


def _entry_risk(state: dict, equity: float, clock: datetime, *, completed: list[dict] | None = None) -> dict:
    today = clock.date().isoformat()
    exits = [t for t in state.get('trades', []) if t.get('side') == 'sell'
             and _finite(t.get('realized_pnl')) is not None]
    today_exits = [t for t in exits if str(t.get('at', ''))[:10] == today]
    losses = [t for t in today_exits if float(t['realized_pnl']) < 0]
    stops = [t for t in today_exits if t.get('trigger') == 'stop_loss']
    loss = _money(-sum(float(t['realized_pnl']) for t in losses))
    last_stop = max((stamp for t in stops if (stamp := parse_provider_time(t['at'])) and stamp <= clock), default=None)
    until = last_stop + timedelta(minutes=STOP_COOLDOWN_MINUTES) if last_stop else None
    cooling = until is not None and clock < until
    day_limit = _day_stop_loss_limit(equity)
    reason = None
    if loss >= day_limit:
        reason = f'今日亏损卖出合计 ¥{loss:,.2f}，达到 ¥{day_limit:g} 上限，暂停自动开仓至下一交易日'
    elif cooling:
        reason = f'止损后冷静期，{until.astimezone(CST):%H:%M} 后再评估自动开仓'
    if completed is None:
        completed = _position_cycles(state.get('trades', []))
    recent_losses = sum(row['net_pnl'] < 0 for row in completed[-ENTRY_LOSS_WINDOW:])
    peak = max(equity, _finite(state.get('high_water')) or 0)
    drawdown = max(0.0, (peak - equity) / peak * 100) if peak else 0.0
    multiplier = 0.5 if recent_losses >= ENTRY_LOSS_THRESHOLD or drawdown + 1e-9 >= ENTRY_MAX_DRAWDOWN_PCT else 1.0
    stopped_today = sorted({str(t.get('code', '')).zfill(6) for t in stops if t.get('code')})
    return {
        'per_trade_yuan': _trade_risk_ceiling(equity, multiplier),
        'position_multiplier': multiplier,
        'recent_loss_count': recent_losses,
        'current_drawdown_pct': round(drawdown, 2),
        'cooldown_minutes': STOP_COOLDOWN_MINUTES,
        'day_stop_loss_limit_yuan': day_limit,
        'day_stop_loss_yuan': loss,
        'cooldown_until': until.isoformat(timespec='seconds') if cooling else None,
        'stopped_today_codes': stopped_today,
        'buy_block_reason': reason,
    }


def _refresh_market_pulse_if_due(output: Path, cfg: dict | None, clock: datetime) -> bool:
    key = str(Path(output).resolve())
    last = _LAST_PULSE_REFRESH_AT.get(key)
    if last is not None and 0 <= (clock - last).total_seconds() < PULSE_REFRESH_COOLDOWN_SECONDS:
        return False
    _LAST_PULSE_REFRESH_AT[key] = clock
    try:
        from market_pulse import build_market_pulse
        build_market_pulse(Path(output), cfg, now=clock, force=True)
        return True
    except Exception:
        logging.exception('短线模拟盘后台刷新大盘情绪失败')
        return False


def _resolve_manual_sector(output: Path, cfg: dict | None, code: str, clock: datetime) -> str | None:
    try:
        from paper_entry_confirmation import INDUSTRY_ALIASES, _board_rows, _industry_maps, _sector_row
        industries, concepts, _ = _board_rows(Path(output), clock)
        indexes = _industry_maps(Path(output), cfg or {}, clock)
        row = _sector_row(code, industries, concepts, indexes)
        if row is not None and isinstance(row.get('name'), str) and row['name']:
            return row['name']
        ths, pool, configured = indexes
        identity = ths.get(code) or pool.get(code) or configured.get(code)
        if isinstance(identity, str) and identity:
            return INDUSTRY_ALIASES.get(identity, identity)
    except Exception:
        pass
    return None


def _planned_trade_loss(asset_type: str, price: float, quantity: int, stop_pct: float,
                        overnight_gap_pct: float | None = None) -> float:
    gross = _money(price * quantity)
    cost = _money(gross + compute_trade_fee(asset_type, 'buy', gross)['total'])
    stop = _tick_round(round(cost / quantity, 4) * (1 - stop_pct / 100), asset_type)
    tick = 0.001 if asset_type == 'etf' else 0.01
    # Stress a T+1 lock where price reaches the stop on entry day and the next
    # open gaps lower. The execution buffer and round-trip fees apply to both.
    exit_reference = stop if overnight_gap_pct is None else stop * (1 - overnight_gap_pct / 100.0)
    exit_price = max(tick, min(_tick_round(exit_reference, asset_type) - tick,
                               _tick_round(exit_reference * (1 - EXIT_PRICE_BUFFER_FRACTION), asset_type)))
    exit_gross = _money(exit_price * quantity)
    exit_fee = compute_trade_fee(asset_type, 'sell', exit_gross)['total']
    return _money(cost - exit_gross + exit_fee)


def _breakeven_sell_price(asset_type: str, cost: float, quantity: int) -> float:
    """Find the first tick whose modeled sell proceeds cover the remaining cost."""
    tick = 0.001 if asset_type == 'etf' else 0.01
    price = _tick_round(cost, asset_type)
    target = _money(cost * quantity)
    while True:
        gross = _money(price * quantity)
        if _money(gross - compute_trade_fee(asset_type, 'sell', gross)['total']) >= target:
            return price
        price = _tick_round(price + tick, asset_type)


def _risk_sized_buy(asset_type: str, price: float, capacity: int, budget: float,
                    stop_pct: float, risk_yuan: float, *,
                    overnight_gap_pct: float | None = None) -> tuple[int, float]:
    low, high = 0, int(min(budget / price, capacity) // 100)
    while low < high:
        lots = (low + high + 1) // 2
        if _planned_trade_loss(asset_type, price, lots * 100, stop_pct, overnight_gap_pct) <= risk_yuan:
            low = lots
        else:
            high = lots - 1
    quantity = low * 100
    return quantity, _planned_trade_loss(asset_type, price, quantity, stop_pct, overnight_gap_pct) if quantity else 0.0


def normalize_settings(raw: dict | None, base: dict | None = None) -> dict:
    out = dict(DEFAULT_SETTINGS)
    if isinstance(base, dict):
        out.update({k: v for k, v in base.items() if k in DEFAULT_SETTINGS})
    if not isinstance(raw, dict):
        return out
    for flag in ('auto_enabled', 'follow_market_pulse', 'overnight_stress_enabled',
                 'previous_limit_up_observation_only'):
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
        **({'upgrade_cohort_start': {'since': clock.isoformat(timespec='seconds'), 'first_trade_index': 1}}
           if cfg['overnight_stress_enabled'] else {}),
        'cash': cash,
        'last_equity': cash,
        'high_water': cash,
        'high_water_date': clock.date().isoformat(),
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


class PaperLedgerError(ValueError):
    """Existing paper records cannot safely be read or replaced."""


def _ledger_error(path, cause):
    backup = path.with_name('state.last-good.json')
    recovery = f'可核验备份 {backup.name} 后恢复' if backup.is_file() else '请从最近一次可核验备份恢复'
    return PaperLedgerError(f'模拟账本读取失败（{cause}），已暂停写入。{recovery}。')


def _record_drawdowns(state, peak, peak_day, equity, day):
    dd = _money(max(0.0, peak - equity))
    dd_pct = dd / peak * 100.0 if peak > 0 else 0.0
    for key, value in (('max_drawdown', dd), ('max_drawdown_pct', dd_pct)):
        current = state.get(key, 0.0)
        known_interval = state.get(f'{key}_trough_date')
        if value > current or (value > 0 and value == current and peak_day and not known_interval):
            state[key] = value
            state[f'{key}_peak_date'] = peak_day
            state[f'{key}_trough_date'] = day


def _restore_drawdown_history(state):
    # Old versions stored the percentage of the worst monetary decline. The available
    # daily marks can establish a higher percentage, but cannot recover lost intraday peaks.
    peak = state['initial_cash']
    created = parse_provider_time(state.get('created_at'))
    peak_day = created.astimezone(CST).date().isoformat() if created else None
    for point in state.get('equity_curve', []):
        equity = _finite(point.get('equity'))
        day = point.get('date')
        if equity is None or not isinstance(day, str):
            continue
        if equity > peak:
            peak, peak_day = equity, day
        _record_drawdowns(state, peak, peak_day, equity, day)
    state['high_water_date'] = peak_day if peak == state['high_water'] else None


def _load_state(path):
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(state, dict) or state.get('mode') != 'paper_short_term':
            raise ValueError('账本格式无效')
        for key, kind in (('positions', dict), ('settings', dict), ('trades', list), ('closed_trades', list)):
            if not isinstance(state.get(key), kind):
                raise ValueError(f'账本字段 {key} 无效')
        for key in ('cash', 'initial_cash', 'high_water', 'last_equity', 'max_drawdown', 'max_drawdown_pct'):
            if _finite(state.get(key)) is None or not isinstance(state[key], (int, float)):
                raise ValueError(f'账本金额 {key} 无效')
        for key in ('trades', 'closed_trades', 'equity_curve', 'decision_log'):
            rows = state.get(key, [])
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError(f'账本字段 {key} 含无效记录')
        for code, pos in state['positions'].items():
            if (not isinstance(pos, dict) or pos.get('code') != code or not pos.get('name')
                    or pos.get('type') not in ('stock', 'etf') or not isinstance(pos.get('quantity'), int)
                    or pos['quantity'] <= 0 or not isinstance(pos.get('avg_cost'), (int, float))
                    or (_finite(pos['avg_cost']) or 0) <= 0):
                raise ValueError(f'持仓 {code} 无效')
            if pos.get('breakeven_raised'):
                minimum = _breakeven_sell_price(pos['type'], pos['avg_cost'], pos['quantity'])
                pos['stop_loss'] = max(_finite(pos.get('stop_loss')) or 0, minimum)
        if 'high_water_date' not in state:
            _restore_drawdown_history(state)
        state['settings'] = normalize_settings(state['settings'])
        return state
    except FileNotFoundError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise _ledger_error(path, exc) from exc


def ensure_state(output: Path, *, now: datetime | None = None) -> dict:
    path = Path(output) / SUBDIR / 'state.json'
    try:
        return _load_state(path)
    except FileNotFoundError:
        if path.with_name('state.last-good.json').exists():
            raise _ledger_error(path, '主账本缺失')
    # Two first-time readers may arrive together. Only publish if the path is still absent.
    initial = path.with_name(f'.initial-{secrets.token_hex(8)}')
    try:
        _atomic_write(initial, default_state(now=now))
        try:
            os.link(initial, path)
        except FileExistsError:
            pass
    finally:
        initial.unlink(missing_ok=True)
    return _load_state(path)


def _save_state(store, state):
    # Callers hold the account lock and have successfully loaded the existing ledger.
    path = store / 'state.json'
    backup = store / 'state.last-good.json'
    staging = store / f'.previous-{secrets.token_hex(8)}'
    try:
        os.link(path, staging)
        os.replace(staging, backup)
    finally:
        staging.unlink(missing_ok=True)
    _atomic_write(path, state)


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


def _overnight_gap_evidence(bars: dict, prior_sessions: list[str]) -> dict:
    """Use the worst verified close-to-next-open decline over consecutive sessions."""
    days = prior_sessions[-OVERNIGHT_HISTORY_DAYS:]
    drops = []
    for previous, session in zip(days, days[1:]):
        close = bars.get(previous, (None, None, None))[0]
        opened = bars.get(session, (None, None, None))[2]
        if close and opened:
            drops.append(max(Decimal(0), (1 - Decimal(str(opened)) / Decimal(str(close))) * 100))
    return {
        'overnight_stress_pct': (float(max(drops).quantize(Decimal('0.01'), rounding=ROUND_CEILING))
                                 if len(drops) >= OVERNIGHT_MIN_SAMPLES else None),
        'overnight_stress_samples': len(drops),
    }


def _overnight_evidence_usable(row: dict | None) -> bool:
    row = row or {}
    gap = _finite(row.get('overnight_stress_pct'))
    samples = row.get('overnight_stress_samples')
    return gap is not None and 0 <= gap < 100 and type(samples) is int and samples >= OVERNIGHT_MIN_SAMPLES


def fetch_ma_snapshot(codes: list[str], store: Path, today_str: str, prior_session: str | None = None,
                      *, prior_sessions: list[str] | None = None) -> dict[str, dict]:
    """Daily-cache Tencent complete daily averages and adverse overnight gaps (fetched concurrently)."""
    from concurrent.futures import ThreadPoolExecutor

    cache_path = Path(store) / 'ma_cache.json'
    cache = _read_json(cache_path, {})
    if cache.get('date') != today_str or cache.get('version') != OVERNIGHT_CACHE_VERSION:
        cache = {'version': OVERNIGHT_CACHE_VERSION, 'date': today_str, 'by_code': {}}
    by_code = cache.setdefault('by_code', {})
    to_fetch = []
    for code in dict.fromkeys(codes):
        c = str(code).zfill(6)
        cached = by_code.get(c) or {}
        if not _valid_code(c) or (prior_session is not None and cached.get('asof') == prior_session):
            continue
        to_fetch.append(c)

    def _load_one(c: str):
        try:
            sym = _tencent_symbol(c)
            url = f'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?param={sym},day,,,25,qfq'
            raw = requests.get(url, headers=_HEADERS, timeout=4).json()
            node = (raw.get('data') or {}).get(sym) or {}
            bars = node.get('qfqday') or node.get('day') or []
            valid_bars = {}
            for bar in bars:
                if not isinstance(bar, list) or len(bar) < 6:
                    continue
                day, opened, close = str(bar[0])[:10], _finite(bar[1]), _finite(bar[2])
                if day < today_str and close is not None and close > 0:
                    valid_bars[day] = (close, _finite(bar[5]), opened if opened and opened > 0 else None)
            days = sorted(valid_bars)
            if len(days) >= 5 and (prior_session is None or days[-1] == prior_session):
                closes = [valid_bars[day][0] for day in days]
                vols = [valid_bars[day][1] for day in days[-5:]]
                return c, {
                    'asof': days[-1],
                    'ma5': round(sum(closes[-5:]) / 5.0, 3),
                    'ma10': round(sum(closes[-10:]) / 10.0, 3) if len(closes) >= 10 else None,
                    'ma20': round(sum(closes[-20:]) / 20.0, 3) if len(closes) >= 20 else None,
                    'prev_close': round(closes[-1], 3),
                    'ret5': (closes[-1] / closes[-6] - 1.0) * 100.0 if len(closes) >= 6 else None,
                    'avg_vol5': round(sum(vols) / 5.0, 1) if all(v is not None and v >= 0 for v in vols) else None,
                    **_overnight_gap_evidence(valid_bars, prior_sessions or []),
                }
        except Exception:
            return c, None
        return c, None

    changed = False
    if to_fetch:
        with ThreadPoolExecutor(max_workers=min(6, len(to_fetch))) as pool:
            for c, row in pool.map(_load_one, to_fetch):
                if row is not None:
                    by_code[c] = row
                    changed = True
    if changed:
        _atomic_write(cache_path, cache)
    return by_code


def collect_candidates(output: Path, cfg: dict | None, state: dict, *, allow_network: bool = True) -> list[tuple[str, str]]:
    """Gather deduplicated short-term candidate codes with source labels."""
    seen = {}

    def add(code, label):
        c = str(code or '').strip().zfill(6)
        is_observation_pool = (state.get('settings', {}).get('previous_limit_up_observation_only') is True
                               and label == PREVIOUS_LIMIT_UP_SOURCE)
        if _valid_code(c) and (c not in seen or is_observation_pool):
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

    # 4. Live intraday active leaders from market_pulse.json (no extra network latency)
    pulse = _read_json(Path(output) / 'market_pulse.json', {})
    pulse_prev_count = 0
    if isinstance(pulse, dict) and pulse.get('valid') is True:
        leader_pools = pulse.get('leader_pools') or {}
        if isinstance(leader_pools, dict):
            for row in (leader_pools.get('broken') or [])[:8]:
                if isinstance(row, dict) and row.get('code'):
                    add(row['code'], '盘中炸板活跃')
            for row in (leader_pools.get('previous') or [])[:12]:
                if isinstance(row, dict) and row.get('code'):
                    add(row['code'], PREVIOUS_LIMIT_UP_SOURCE)
                    pulse_prev_count += 1

    # 5. Recent previous-day limit-up continuation pool fallback (daily cached, no <16 cutoff)
    if allow_network and pulse_prev_count == 0:
        store = Path(output) / SUBDIR
        zt_cache_path = store / 'zt_pool_cache.json'
        now_cn = datetime.now(CST)
        cal_dates = verified_calendar_dates(Path(output))
        in_live, _ = is_trading_session(now_cn, cal_dates)
        day = (now_cn.date().isoformat() if in_live else str((pulse if isinstance(pulse, dict) else {}).get('asof') or now_cn.date().isoformat())).replace('-', '')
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
            add(code, PREVIOUS_LIMIT_UP_SOURCE)

    return list(seen.items())[:36]


def resolve_market_gate(output: Path, settings: dict, *, now: datetime | None = None) -> dict:
    """Read market_pulse.json to dynamically throttle short-term exposure and buy threshold."""
    base_exp = float(settings['max_exposure_pct'])
    base_pos = int(settings['max_positions'])
    base_score = int(settings['min_buy_score'])
    clock = (now or datetime.now(CST)).astimezone(CST)
    pulse = _read_json(Path(output) / 'market_pulse.json', None)
    score = verified_pulse_score(pulse, clock)
    if score is None:
        return {
            'enabled': True, 'pulse_score': None, 'allow_new_buys': False,
            'max_exposure_pct': 0.0, 'max_positions': 0,
            'min_buy_score': base_score + 5,
            'label': '大盘情绪缺失或过期，暂停自动开仓',
        }
    score = int(round(score))
    if not settings.get('follow_market_pulse', True):
        return {
            'enabled': False, 'pulse_score': score, 'allow_new_buys': True,
            'max_exposure_pct': base_exp, 'max_positions': base_pos, 'min_buy_score': base_score,
            'label': '大盘情绪已核验，按固定仓位上限运行',
        }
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


def score_short_term_candidate(quote: dict, ma_info: dict | None, settings: dict, *, min_score: int | None = None,
                               score_penalty: int = 0):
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

    if quote.get('type') == 'stock':
        amt_wan = _finite(quote.get('amount_wan'))
        if amt_wan is not None and amt_wan < MIN_STOCK_AMOUNT_WAN:
            blockers.append(f'当日成交额 {amt_wan / 10000:.2f} 亿偏低（<{MIN_STOCK_AMOUNT_WAN / 10000:g} 亿）')
        if turn is not None:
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

    # Transparent continuous 100-point short-term scoring
    score = 0.0
    # 1. Intraday momentum sweet spot (peaks at +3.5%, /30)
    if pct >= 0:
        score += max(4.0, 30.0 - abs(pct - 3.5) * 4.0)
    else:
        score += max(0.0, 4.0 + pct)

    # 2. Intraday tape quality: VWAP strength + red candle + tight near high (/30)
    if vwap and vwap > 0:
        vwap_spread = (px - vwap) / vwap * 100.0
        if vwap_spread >= -0.4:
            score += min(12.0, max(4.0, 8.0 + vwap_spread * 3.0))
    if op and op > 0 and px >= op:
        score += min(8.0, 5.0 + (px - op) / op * 100.0)
    score += max(0.0, 10.0 - pullback_from_high * 3.5)

    # 3. Active liquidity / turnover sweet spot (peaks at 9%, /20)
    if turn is not None and turn > 0:
        if turn <= 9.0:
            score += max(4.0, 20.0 - (9.0 - turn) * 1.6)
        else:
            score += max(4.0, 20.0 - (turn - 9.0) * 0.8)
    else:
        score += 10.0

    # 4. Daily MA trend alignment (/20)
    ma = ma_info or {}
    ma5, ma10, ma20 = _finite(ma.get('ma5')), _finite(ma.get('ma10')), _finite(ma.get('ma20'))
    ret5 = _finite(ma.get('ret5'))
    if ret5 is None:
        blockers.append('缺少近五个已完成交易日的涨幅')
    elif round(ret5, 10) > MAX_RET5_PCT:
        blockers.append(f'近五日涨幅 {ret5:+.2f}% 超过 {MAX_RET5_PCT:g}%')
    if not ma5 or ma5 <= 0 or not ma20 or ma20 <= 0:
        blockers.append('MA5 或 MA20 数据不完整')
    if ma5 and px > ma5:
        score += min(8.0, 5.0 + (px - ma5) / ma5 * 100.0 * 0.6)
    elif ma5:
        blockers.append(f'现价未站上 MA5({ma5:.2f})')
    if ma10 and px > ma10:
        score += min(6.0, 4.0 + (px - ma10) / ma10 * 100.0 * 0.3)
    if ma20 and px > ma20:
        score += min(6.0, 4.0 + (px - ma20) / ma20 * 100.0 * 0.2)
    elif ma20:
        blockers.append(f'现价未站上 MA20({ma20:.2f})')

    final_score = int(round(max(0.0, min(100.0, score - score_penalty))))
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
    breakeven_armed = bool(pos.get('breakeven_raised')) or (peak_pnl_pct + 1e-9 >= BREAKEVEN_ARM_PCT)
    if breakeven_armed and not pos.get('breakeven_raised'):
        stop_loss = max(stop_loss, _breakeven_sell_price(pos.get('type', 'stock'), cost, int(pos['quantity'])))
    tp1 = _finite(pos.get('tp1')) or _tick_round(cost * (1 + settings['tp1_pct'] / 100.0), pos['type'])
    tp2 = _finite(pos.get('tp2')) or _tick_round(cost * (1 + settings['tp2_pct'] / 100.0), pos['type'])

    # 1. Rigid stop-loss / raised breakeven stop (full sellable exit)
    if pos.get('pending_stop'):
        return True, qty, 'stop_loss', '已触发止损，按最新买一和可卖量继续退出'
    if px <= stop_loss:
        lbl = '保本止损' if breakeven_armed else '刚性止损'
        return True, qty, 'stop_loss', f'触发短线{lbl}（现价 {px:.2f} ≤ 止损位 {stop_loss:.2f}，浮盈 {pnl_pct:+.2f}%）'

    # 2. TP2 target reached (full sellable exit)
    if px >= tp2:
        return True, qty, 'take_profit_2', f'触及第二止盈目标 +{settings["tp2_pct"]:g}%（现价 {px:.2f} ≥ {tp2:.2f}，浮盈 {pnl_pct:+.2f}%），落袋为安'

    # TP1 takes the staged exit when the target is currently reached.
    if not pos.get('tp1_done') and px >= tp1:
        half_lots = (qty // 200) * 100
        sell_qty = half_lots if half_lots >= 100 else qty
        if sell_qty < qty:
            msg = f'触及第一止盈 +{settings["tp1_pct"]:g}%（现价 {px:.2f} ≥ {tp1:.2f}），先兑现 {sell_qty} 股并将残仓止损上移至保本位'
        else:
            msg = f'触及第一止盈 +{settings["tp1_pct"]:g}%（现价 {px:.2f} ≥ {tp1:.2f}），整手 {sell_qty} 股全额落袋'
        return True, sell_qty, 'take_profit_1', msg

    if peak_pnl_pct + 1e-9 >= float(settings['trailing_arm_pct']) and dd_from_peak + 1e-9 >= float(settings['trailing_drawdown_pct']):
        return True, qty, 'trailing_stop', f'触发移动止盈（最高浮盈 +{peak_pnl_pct:.1f}%，从高点 {peak:.2f} 回撤 {dd_from_peak:.1f}%），当前浮盈 {pnl_pct:+.2f}%'

    # 5. Next-day morning weak-stock early exit (after 10:30, down <= -1.5% and below both open & VWAP)
    held_days = trading_days_held(pos.get('buy_date', ''), today_str, calendar_dates)
    clock_t = now.astimezone(CST).time()
    op = _finite(quote.get('open'))
    vwap = _finite(quote.get('vwap'))
    if (held_days >= 1 and clock_t >= time(10, 30)
            and pnl_pct <= -1.5 and op and vwap and px < op and px < vwap):
        return (True, qty, 'weak_rotation',
                f'次日早盘走弱（浮亏 {pnl_pct:+.2f}%，现价 {px:.2f} 低于开盘价 {op:.2f} 且低于均价 {vwap:.2f}），提前止弱换仓')

    # 6. Short-term time stop & tail-session weakness rotation (after 14:40)
    ma5 = _finite((ma_info or {}).get('ma5'))
    if clock_t >= time(14, 40):
        if held_days >= int(settings['max_hold_days']) and pnl_pct < float(settings['tp1_pct']):
            return True, qty, 'time_stop', f'已持有 {held_days} 个交易日达短线周期上限且未走主升（浮盈 {pnl_pct:+.2f}%），尾盘腾仓换血'
        if held_days >= 2 and pnl_pct < 0 and ma5 and px < ma5:
            return True, qty, 'weak_rotation', f'持有 {held_days} 日浮亏（{pnl_pct:+.2f}%）且尾盘跌破 MA5({ma5:.2f})，提前止弱轮换'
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
        if pos.get('breakeven_raised'):
            pos['stop_loss'] = max(float(pos.get('stop_loss') or 0),
                                   _breakeven_sell_price(asset_type, pos['avg_cost'], remaining))
    return trade


def _apply_buy(state: dict, quote: dict, buy_qty: int, fill_px: float, source_stamp: datetime,
               trigger: str, reason: str, now: datetime, *, auto: bool = True) -> dict:
    asset_type = quote.get('type', _asset_type(quote['code']))
    gross = _money(fill_px * buy_qty)
    fee = compute_trade_fee(asset_type, 'buy', gross)
    total_cost = _money(gross + fee['total'])
    if total_cost > state['cash'] + 0.01:
        raise ValueError('模拟可用现金不足')

    if state['positions'].get(quote['code'], {}).get('pending_stop'):
        raise ValueError('该持仓有待完成的止损退出')
    state['cash'] = _money(state['cash'] - total_cost)
    settings = state['settings']
    code = quote['code']
    today_str = now.astimezone(CST).date().isoformat()
    existing = state['positions'].get(code)
    if existing:
        new_qty = existing['quantity'] + buy_qty
        new_cost = round((existing['avg_cost'] * existing['quantity'] + total_cost) / new_qty, 4)
        prev_locked = int(existing.get('bought_today_qty') or 0) if existing.get('bought_today_date') == today_str else 0
        calc_stop = _tick_round(new_cost * (1 - settings['stop_loss_pct'] / 100.0), asset_type)
        prev_stop = float(existing.get('stop_loss') or 0.0)
        stop = max(prev_stop, calc_stop) if prev_stop > 0 else calc_stop
        if existing.get('breakeven_raised'):
            stop = max(stop, _breakeven_sell_price(asset_type, new_cost, new_qty))
        existing.update(
            quantity=new_qty,
            avg_cost=new_cost,
            bought_today_date=today_str,
            bought_today_qty=prev_locked + buy_qty,
            stop_loss=stop,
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
            if not pos.get('breakeven_raised') and pos['avg_cost'] > 0:
                peak_pnl_pct = (pos['peak_price'] - pos['avg_cost']) / pos['avg_cost'] * 100.0
                if peak_pnl_pct + 1e-9 >= BREAKEVEN_ARM_PCT:
                    be_stop = _breakeven_sell_price(pos.get('type', 'stock'), pos['avg_cost'], int(pos['quantity']))
                    pos['stop_loss'] = max(float(pos.get('stop_loss') or 0), be_stop)
                    pos['breakeven_raised'] = True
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
        state['high_water_date'] = today_str
    _record_drawdowns(state, state['high_water'], state.get('high_water_date'), equity, today_str)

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
        prior_sessions = sorted({day for day in cal_dates or [] if day < today_str})
        prior_session = prior_sessions[-1] if prior_sessions else None

        # Collect codes: all current holdings + short-term candidate pool
        cand_pairs = collect_candidates(output, cfg, state, allow_network=(quote_fetcher is None))
        all_codes = list(dict.fromkeys(list(state['positions'].keys()) + [c for c, _ in cand_pairs]))

        ma_map = (ma_fetcher(all_codes, store, today_str) if ma_fetcher
                  else fetch_ma_snapshot(all_codes, store, today_str, prior_session,
                                         prior_sessions=prior_sessions))
        ma_map = {code: row for code, row in ma_map.items() if prior_session and row.get('asof') == prior_session}
        fetcher = quote_fetcher or fetch_batch_quotes
        try:
            quotes = fetcher(all_codes) if all_codes else {}
        except Exception as exc:
            state['last_tick_at'] = clock.isoformat(timespec='seconds')
            state['last_tick_status'] = 'error'
            state['last_tick_summary'] = f'行情拉取失败：{type(exc).__name__}'
            _save_state(store, state)
            return {'ok': False, 'status': 'error', 'message': state['last_tick_summary']}

        if now is None:
            clock = datetime.now(CST)
            today_str = clock.date().isoformat()
        in_session, session_msg = is_trading_session(clock, cal_dates)
        gate = pulse_reader(output, settings) if pulse_reader else resolve_market_gate(output, settings, now=clock)
        if in_session and pulse_reader is None and quote_fetcher is None and gate.get('pulse_score') is None:
            if _refresh_market_pulse_if_due(output, cfg, clock):
                gate = resolve_market_gate(output, settings, now=clock)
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
        confirmation, sectors = {}, {}
        if in_session:
            try:
                confirmation = entry_blockers(output, state, cfg, cand_pairs, fresh_quotes, clock, sectors=sectors)
                for code, pos in state['positions'].items():
                    if code in sectors:
                        pos['entry_sector'] = sectors[code]
            except Exception:
                logging.exception('短线入场确认失败，本轮暂停新买入')
        for code, source_label in cand_pairs:
            q = quotes.get(code)
            if not q:
                continue
            ma_info = ma_map.get(code) or {}
            sc, ok, blockers = score_short_term_candidate(
                q, ma_info, settings, min_score=gate['min_buy_score'],
                score_penalty=PREVIOUS_LIMIT_UP_PENALTY if source_label == PREVIOUS_LIMIT_UP_SOURCE else 0,
            )
            if code in quote_errors:
                blockers.insert(0, quote_errors[code])
            elif in_session and code not in state['positions']:
                blockers.extend(confirmation.get(code, ['缺少板块与分时均价确认']))
                if not gate['allow_new_buys']:
                    blockers.insert(0, gate['label'])
                elif not _in_buy_window(clock):
                    blockers.insert(0, f'自动开仓窗口 {BUY_WINDOW_LABEL}')
                try:
                    entry_books[code] = _execution_book(state, code, 'buy', q, clock)
                except ValueError as error:
                    blockers.insert(0, str(error))
            if settings['previous_limit_up_observation_only'] and source_label == PREVIOUS_LIMIT_UP_SOURCE:
                blockers.insert(0, PREVIOUS_LIMIT_UP_WATCH)
            elif settings['overnight_stress_enabled'] and in_session and code not in state['positions']:
                if not _overnight_evidence_usable(ma_info):
                    blockers.insert(0, OVERNIGHT_HISTORY_MISSING)
            scored_candidates.append({
                'code': code,
                'name': q['name'],
                'source': source_label,
                'sector': sectors.get(code),
                'ret5': ma_info.get('ret5'),
                'price': q['price'],
                'pct': q['pct'],
                'turnover': q['turnover'],
                'vwap': q.get('vwap'),
                'ma5': ma_info.get('ma5'),
                'ma20': ma_info.get('ma20'),
                'overnight_stress_pct': ma_info.get('overnight_stress_pct'),
                'overnight_stress_samples': ma_info.get('overnight_stress_samples'),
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
                stop = _finite(pos.get('stop_loss'))
                locked_stop = (trigger in ('t1_locked', 'limit_down') and stop is not None
                               and float(q['price']) <= stop)
                if trigger == 'stop_loss' or locked_stop:
                    pos['pending_stop'] = True
                if not should_sell and pos.get('pending_stop') and reason:
                    details.append(f"{pos['name']}：止损待完成，{reason}")
                if should_sell and sell_qty > 0:
                    try:
                        fill_px, capacity, stamp = _execution_book(state, code, 'sell', q, clock)
                        if trigger == 'stop_loss':
                            sell_qty = min(sell_qty, capacity // 100 * 100)
                        elif sell_qty > capacity:
                            raise ValueError(f'计划卖出 {sell_qty} 股，盘口剩余可成交量 {capacity} 股')
                    except ValueError as error:
                        details.append(f"{pos['name']}：{error}")
                        continue
                    fill = _apply_sell(state, pos, sell_qty, fill_px, stamp, trigger, reason, clock, auto=True)
                    executed_trades.append(fill)
                    if trigger == 'stop_loss' and code in state['positions']:
                        details.append(f"{pos['name']}：止损已成交 {sell_qty} 股，剩余 {pos['quantity']} 股继续等待可成交盘口")
                    details.append(f"卖出 {fill['name']}({fill['code']}) {fill['quantity']}股 @ {fill['price']}：{reason}")

            # Recompute equity/exposure after exits
            equity, mv_total = _refresh_marks_and_equity(state, fresh_quotes, today_str, cal_dates)

            # --- Phase B: Evaluate buys independently of the protective exits above. ---
            buys_today = sum(
                1 for t in state['trades']
                if t['side'] == 'buy' and str(t['at'])[:10] == today_str
            )
            risk = _entry_risk(state, equity, clock)
            scale = risk['position_multiplier']
            stopped_today = set(risk.get('stopped_today_codes') or ())
            occupied = {sec: pos['name'] for pos in state['positions'].values() if (sec := pos.get('entry_sector'))}
            unverified_sectors = [pos['name'] for pos in state['positions'].values() if not pos.get('entry_sector')]
            if unverified_sectors:
                details.append(f"持仓 {'、'.join(unverified_sectors)} 所属板块待核验，已跳过其同板块比对")

            if risk['buy_block_reason']:
                details.append(risk['buy_block_reason'])
                for candidate in scored_candidates:
                    if candidate['eligible']:
                        candidate['eligible'] = False
                        candidate['blockers'].append(risk['buy_block_reason'])
            elif not gate['allow_new_buys']:
                details.append(gate['label'])
            elif not state['valuation_complete']:
                details.append('已有持仓报价待核验，暂停组合定仓')
            elif not _in_buy_window(clock):
                details.append(f'当前不在自动开仓窗口（{BUY_WINDOW_LABEL}），继续检查持仓退出')
            elif buys_today >= int(settings['max_daily_buys']):
                details.append(f'今日已新开 {buys_today} 笔，达到单日上限')
            elif len(state['positions']) >= gate['max_positions']:
                details.append(f'当前持仓 {len(state["positions"])} 只，已达上限 {gate["max_positions"]} 只')
            else:
                for cand in scored_candidates:
                    if not cand['eligible'] or cand['code'] in state['positions']:
                        continue
                    if cand['code'] in stopped_today:
                        blocker = '今日已触发止损，当日不再买回'
                        cand['eligible'] = False
                        cand['blockers'].append(blocker)
                        details.append(f"{cand['name']}：{blocker}")
                        continue
                    if buys_today >= int(settings['max_daily_buys']):
                        break
                    if len(state['positions']) >= gate['max_positions']:
                        break
                    sector = cand['sector']
                    if not sector or sector in occupied:
                        blocker = f'{sector}板块已有{occupied[sector]}，同板块限一只' if sector else '所属板块待核验'
                        cand['eligible'] = False
                        cand['blockers'].append(blocker)
                        details.append(f"{cand['name']}：{blocker}")
                        continue
                    max_exp_yuan = equity * gate['max_exposure_pct'] / 100.0 * scale
                    single_cap_yuan = equity * float(settings['max_single_pct']) / 100.0 * scale
                    avail_exp = max(0.0, max_exp_yuan - mv_total)
                    budget = min(state['cash'] - 20.0, single_cap_yuan, avail_exp)
                    if budget <= 0:
                        break
                    q = fresh_quotes[cand['code']]
                    fill_px, capacity, stamp = entry_books[cand['code']]
                    gap = cand['overnight_stress_pct'] if settings['overnight_stress_enabled'] else None
                    stop_pct = float(settings['stop_loss_pct'])
                    qty, planned_loss = _risk_sized_buy(
                        q['type'], fill_px, capacity, budget, stop_pct,
                        _trade_risk_ceiling(equity, scale),
                        overnight_gap_pct=gap,
                    )
                    if qty < 100:
                        blocker = '按单笔风险上限或剩余仓位不足一手'
                        cand['eligible'] = False
                        cand['blockers'].append(blocker)
                        details.append(f"{cand['name']}：{blocker}")
                        continue
                    risk_description = (f'含费用隔夜压力 ¥{planned_loss:,.2f}（历史低开 {gap:g}%）'
                                        if gap is not None else f'预计止损亏损 ¥{planned_loss:,.2f}')
                    reason = (
                        f"短线动量入选（评分 {cand['score']}/100，来源：{cand['source']}，"
                        f"日内 {cand['pct']:+.2f}%，{sector}板块同步走强、分时均价回踩连续确认；{risk_description}）；"
                        f"{gate['label']}"
                    )
                    try:
                        fill = _apply_buy(state, q, qty, fill_px, stamp, 'short_momentum_buy', reason, clock, auto=True)
                        fill['entry_source'] = cand['source']
                        fill['planned_stop_loss_yuan'] = _planned_trade_loss(q['type'], fill_px, qty, stop_pct)
                        if gap is not None:
                            fill.update(overnight_stress_pct=gap,
                                        overnight_stress_samples=cand['overnight_stress_samples'],
                                        planned_overnight_loss_yuan=planned_loss)
                        fill['entry_sector'] = sector
                        state['positions'][cand['code']]['entry_sector'] = sector
                        occupied[sector] = cand['name']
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
                if risk['buy_block_reason']:
                    summary += f" {risk['buy_block_reason']}。"
                if not state['valuation_complete']:
                    summary += ' 当前估值含上次已核验价格。'
                _append_log(state, clock, 'intraday', 'wait', summary, details)
                state['last_tick_status'] = 'ok'
            state['last_tick_summary'] = summary

        state['last_tick_at'] = clock.isoformat(timespec='seconds')
        state['updated_at'] = clock.isoformat(timespec='seconds')
        _save_state(store, state)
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
            fill['entry_source'] = '手动模拟'
            manual_sector = _resolve_manual_sector(output, None, code, clock)
            if manual_sector and code in state['positions']:
                state['positions'][code]['entry_sector'] = manual_sector
                fill['entry_sector'] = manual_sector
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
        _save_state(store, state)
        return {'ok': True, 'trade': fill, 'snapshot': build_short_term_view(output, now=clock)}


def update_short_term_settings(output: Path, body: dict, *, now: datetime | None = None) -> dict:
    output = Path(output)
    store = output / SUBDIR
    store.mkdir(parents=True, exist_ok=True)
    clock = (now or datetime.now(CST)).astimezone(CST)
    with (store / 'paper_short_term.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = ensure_state(output, now=clock)
        previous = state['settings']
        s = state['settings'] = normalize_settings(body, previous)
        if s['overnight_stress_enabled'] and not previous['overnight_stress_enabled']:
            state.setdefault('upgrade_cohort_start', {
                'since': clock.isoformat(timespec='seconds'), 'first_trade_index': len(state['trades']) + 1,
            })
        for pos in state['positions'].values():
            cost = float(pos['avg_cost'])
            at = pos.get('type', 'stock')
            new_sl = _tick_round(cost * (1 - s['stop_loss_pct'] / 100.0), at)
            prev_sl = float(pos.get('stop_loss') or 0.0)
            if pos.get('breakeven_raised'):
                pos['stop_loss'] = max(prev_sl, new_sl, _breakeven_sell_price(at, cost, pos['quantity']))
            else:
                pos['stop_loss'] = max(prev_sl, new_sl) if prev_sl > 0 else new_sl
            pos['tp1'] = _tick_round(cost * (1 + s['tp1_pct'] / 100.0), at)
            pos['tp2'] = _tick_round(cost * (1 + s['tp2_pct'] / 100.0), at)
        state['updated_at'] = clock.isoformat(timespec='seconds')
        _append_log(state, clock, 'config', 'settings',
                    f"已更新短线规则：自动交易{'开启' if state['settings']['auto_enabled'] else '关闭'}，止损 -{state['settings']['stop_loss_pct']:g}% / 一盈 +{state['settings']['tp1_pct']:g}% / 二盈 +{state['settings']['tp2_pct']:g}% / 最长 {state['settings']['max_hold_days']} 日。")
        _save_state(store, state)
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
        old = ensure_state(output, now=clock)
        old_settings = old.get('settings') if isinstance(old, dict) else None
        fresh = default_state(initial_cash=cash, now=clock, settings=old_settings)
        _save_state(store, fresh)
        return {'ok': True, 'message': f'短线模拟账户已重置为 ¥{cash:,.2f} 虚拟现金。',
                'snapshot': build_short_term_view(output, now=clock)}


def build_short_term_view(output: Path, *, now: datetime | None = None) -> dict:
    clock = (now or datetime.now(CST)).astimezone(CST)
    state = ensure_state(Path(output), now=clock)
    today_str = clock.date().isoformat()
    cal_dates = verified_calendar_dates(output, clock)
    in_session, session_msg = is_trading_session(clock, cal_dates)
    gate = resolve_market_gate(Path(output), state['settings'], now=clock)
    candidates = []
    settings = state['settings']
    for row in state.get('candidate_snapshot') or []:
        if settings['previous_limit_up_observation_only'] and row.get('source') == PREVIOUS_LIMIT_UP_SOURCE:
            reason = PREVIOUS_LIMIT_UP_WATCH
        elif row.get('eligible') and settings['overnight_stress_enabled'] and not _overnight_evidence_usable(row):
            reason = OVERNIGHT_HISTORY_MISSING
        elif row.get('eligible') and not gate['allow_new_buys']:
            reason = gate['label']
        else:
            candidates.append(row)
            continue
        blockers = [detail for detail in row.get('blockers', []) if detail != reason]
        candidates.append(dict(row, eligible=False, blockers=[reason, *blockers][:3]))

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
    trades = state.get('trades') or []
    cycles = _position_cycles(trades)
    performance = _cycle_summary(cycles)
    realized_total = _money(sum(float(c.get('realized_pnl') or 0) for c in closed))
    fees_total = _money(sum(float((t.get('fee') or {}).get('total') or 0) for t in trades))
    archived = _read_json(Path(output) / SUBDIR / BASELINE_FILE, None)
    baseline = None
    if isinstance(archived, dict) and archived.get('mode') == 'paper_short_term':
        prior_equity, initial = _finite(archived.get('last_equity')), _finite(archived.get('initial_cash'))
        prior_trades = archived.get('trades')
        if prior_equity is not None and initial and isinstance(prior_trades, list):
            same_ledger = (state.get('created_at') == archived.get('created_at')
                           and state['trades'][:len(prior_trades)] == prior_trades)
            baseline = {
                'asof': archived.get('updated_at'), 'equity': prior_equity,
                'net_pnl': _money(prior_equity - initial),
                'return_pct': round((prior_equity / initial - 1) * 100, 2),
                'max_drawdown_pct': archived.get('max_drawdown_pct', 0.0), 'trade_count': len(prior_trades),
                'equity_change': _money(equity - prior_equity) if same_ledger else None,
                'trades_since': len(state['trades']) - len(prior_trades) if same_ledger else None,
            }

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
        'max_drawdown_pct': round(state.get('max_drawdown_pct', 0.0), 2),
        **{k: state.get(k) for k in ('max_drawdown_peak_date', 'max_drawdown_trough_date',
                                     'max_drawdown_pct_peak_date', 'max_drawdown_pct_trough_date')},
        'trade_count': len(trades),
        'sell_fill_count': sum(t.get('side') == 'sell' for t in trades),
        'closed_count': performance['closed_count'],
        'winning_count': performance['winning_count'],
        'win_rate_pct': performance['win_rate_pct'],
        'completed_pnl': performance['net_pnl'],
        'source_performance': _performance_by_source(cycles),
        'upgrade_cohort': _upgrade_performance(cycles, state.get('upgrade_cohort_start')),
        'realized_pnl': realized_total,
        'fees_paid': fees_total,
        'entry_risk': _entry_risk(state, equity, clock, completed=cycles),
        'baseline': baseline,
        'settings': state['settings'],
        'market_gate': gate,
        'positions': positions,
        'candidates': candidates,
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
        except PaperLedgerError:
            logging.exception('短线模拟账本暂停写入')
        except Exception:
            pass
        while not stop.wait(TICK_INTERVAL_SECONDS):
            try:
                now = datetime.now(CST)
                if now.weekday() < 5 and _continuous_session(now.time()):
                    run_short_term_tick(output, cfg_path)
            except Exception:
                logging.exception('Short-term paper worker tick failed')

    thread = threading.Thread(target=loop, name='paper-short-term', daemon=True)
    thread.start()
    return stop
