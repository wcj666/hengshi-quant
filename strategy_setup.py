"""Version 1.0's one daily setup and recorded-position exits. No I/O or orders."""
from __future__ import annotations

from datetime import datetime, date, time, timezone
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from zoneinfo import ZoneInfo
import hashlib
import json
import math
import pandas as pd
from portfolio_risk_overlay import market_regime
from quote_health import parse_provider_time
from strategy_defaults import FIXED_STOP_PCT, initial_stop_limits

CN = ZoneInfo('Asia/Shanghai')


def _number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) and n > 0 else None
    except (TypeError, ValueError):
        return None


def _now(value=None):
    value = value or datetime.now(CN)
    return value.replace(tzinfo=CN) if value.tzinfo is None else value.astimezone(CN)


def _day(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _floor(value, tick):
    return float((Decimal(str(value)) / Decimal(str(tick))).to_integral_value(rounding=ROUND_FLOOR) * Decimal(str(tick)))


def completed_history(history, now=None, *, amount=False):
    """Validate bars, excluding today's incomplete bar without filling missing data."""
    clock = _now(now)
    try:
        x = pd.DataFrame(history).copy()
        fields = ['date', 'open', 'high', 'low', 'close', 'volume'] + (['amount'] if amount else [])
        if any(k not in x for k in fields):
            return None, '缺少完整日K或可核验成交额字段'
        x['date'] = pd.to_datetime(x['date'], errors='coerce').dt.date
        if x['date'].isna().any() or x['date'].duplicated().any():
            return None, '日K日期无效或重复'
        x = x.sort_values('date')
        x = x[x.date <= clock.date()]
        if clock.time() < time(15, 5):
            x = x[x.date < clock.date()]
        if 'complete' in x:
            x = x[x['complete'].eq(True)]
        for key in fields[1:]:
            x[key] = pd.to_numeric(x[key], errors='coerce')
            if x[key].isna().any() or not x[key].map(math.isfinite).all() or (x[key] <= 0).any():
                return None, '日K价格、成交量或成交额缺失/无效'
        if ((x.high < x[['open', 'close', 'low']].max(axis=1)) |
                (x.low > x[['open', 'close', 'high']].min(axis=1))).any():
            return None, '日K高低价关系异常'
        return x.reset_index(drop=True), None
    except (TypeError, ValueError, AttributeError):
        return None, '日K格式无效'


def _limit_factor(asset_type, name, price_limit_pct=None):
    pct = _number(price_limit_pct)
    if pct is not None:
        return Decimal('1') + Decimal(str(pct)) / Decimal('100')
    if asset_type == 'etf' and any(keyword in str(name) for keyword in ('科创', '创业', '双创')):
        return Decimal('1.20')
    return Decimal('1.10')


def build_setup(hist, benchmark_hist, asset_type='stock', name='', tick_size=None, *, now=None,
                price_limit_pct=None, min_close_position=None, require_positive_rs=False,
                pullback_mode='fixed_3d', adaptive_stop_cap=False):
    """Fixed T-3..T-1 pullback, complete signal-day bars and fixed Ecap levels.

    Amount must already be in RMB; it is never inferred from volume. Financial,
    announcement and corporate-action reviews remain explicit manual plan fields.
    """
    result = {'version': '1.0', 'valid': False, 'eligible': False, 'signal_date': None,
              'checks': [], 'blockers': [], 'levels': {}, 'evidence': {}}
    def check(name, passed, detail):
        result['checks'].append({'name': name, 'passed': bool(passed), 'detail': detail})
        if not passed:
            result['blockers'].append(detail)
    x, error = completed_history(hist, now, amount=True)
    b, berror = completed_history(benchmark_hist, now)
    if error or berror:
        result['blockers'] = [v for v in (error, berror and '沪深300：' + berror) if v]
        return result
    if len(x) < 120 or len(b) < 120:
        result['blockers'] = ['标的与沪深300均需至少120根完整日K，上市天数不足时只观察']
        return result
    result['signal_date'] = x.date.iloc[-1].isoformat()
    if x.date.iloc[-1] != b.date.iloc[-1] or list(x.date.iloc[-9:]) != list(b.date.iloc[-9:]):
        result['blockers'] = ['标的与沪深300完整交易日不一致，不能拼接不同日期的信号']
        return result
    result['valid'] = True
    tick = _number(tick_size) or (0.001 if asset_type == 'etf' else 0.01)
    check('品种范围', asset_type in ('stock', 'etf') and 'ST' not in name.upper() and '退' not in name,
          '仅普通主板A股、非杠杆股票ETF可进入V1，ST/退市风险品种只观察')
    c, h, low, v = x.close, x.high, x.low, x.volume
    ma5, ma10, ma20, ma60 = [c.rolling(n).mean() for n in (5, 10, 20, 60)]
    bc = b.close
    bm20 = bc.rolling(20).mean()
    check('沪深300市场闸门', bc.iloc[-1] > bm20.iloc[-1] and bm20.iloc[-1] > bm20.iloc[-6],
          '沪深300完整日收盘须高于MA20，MA20须高于5个交易日前')
    check('趋势', ma20.iloc[-1] > ma60.iloc[-1] and ma20.iloc[-1] > ma20.iloc[-6],
          '标的MA20须在MA60之上且高于5个交易日前')
    pull = x.iloc[-6:-1] if pullback_mode == 'vcp' else x.iloc[-4:-1]
    pv3, pv5 = float(v.iloc[-4:-1].mean()), float(v.iloc[-9:-4].mean())
    range_pct = (h - low) / c
    late_range = float(range_pct.iloc[-4:-1].mean())
    early_range = float(range_pct.iloc[-9:-4].mean())
    vcp_range_ratio = round(late_range / early_range, 4) if early_range > 0 else 1.0
    if pullback_mode == 'vcp':
        touches = any(low.iloc[i] <= ma10.iloc[i] * 1.01 and c.iloc[i] > ma20.iloc[i]
                      for i in range(len(x)-6, len(x)-1))
        above = all(c.iloc[i] > ma20.iloc[i] for i in range(len(x)-4, len(x)-1))
        check('VCP弹性缩量整理', touches and above and late_range <= early_range,
              '近5日须回踩MA10附近、近3日收在MA20之上，且后段振幅较前段收敛（VCP波动收缩）')
        check('回调缩量', pv3 < pv5, 'VCP后段3日均量须低于前段5日均量（量能窒息）')
    else:
        touches = any(low.iloc[i] <= ma10.iloc[i] and c.iloc[i] > ma20.iloc[i] for i in range(len(x)-4, len(x)-1))
        above = all(c.iloc[i] > ma20.iloc[i] for i in range(len(x)-4, len(x)-1))
        check('固定3日回调', touches and above,
              'T-3至T-1至少一次最低价触及MA10，且三日收盘均守住MA20')
        check('回调缩量', pv3 < pv5, '固定3日回调均量须小于此前5日均量')
    prev5 = float(v.iloc[-6:-1].mean())
    check('信号日重新转强', c.iloc[-1] > h.iloc[-2] and c.iloc[-1] > ma5.iloc[-1] and v.iloc[-1] >= 1.2 * prev5,
          '信号收盘须突破前一日最高价、站回MA5且成交量至少为前5日均量1.2倍')
    day_span = float(h.iloc[-1]) - float(low.iloc[-1])
    close_pos = (float(c.iloc[-1]) - float(low.iloc[-1])) / day_span if day_span > 0 else 1.0
    sec_ret20 = (float(c.iloc[-1]) / float(c.iloc[-21]) - 1.0) * 100.0 if len(c) >= 21 and float(c.iloc[-21]) > 0 else 0.0
    bench_ret20 = (float(bc.iloc[-1]) / float(bc.iloc[-21]) - 1.0) * 100.0 if len(bc) >= 21 and float(bc.iloc[-21]) > 0 else 0.0
    rs_excess20 = round(sec_ret20 - bench_ret20, 4)
    vol_contraction = round(1.0 - pv3 / pv5, 4) if pv5 > 0 else 0.0
    composite_score = round(rs_excess20 + 10.0 * vol_contraction + 5.0 * close_pos, 4)
    regime_info = market_regime(b)
    if min_close_position is not None:
        check('收盘位置强度', close_pos >= float(min_close_position),
              f'信号日收盘须位于当日振幅上部（≥{float(min_close_position):.0%}），过滤长上影假突破')
    if require_positive_rs:
        check('相对强度RS', rs_excess20 > 0,
              f'标的近20日须跑赢沪深300（当前超额 {rs_excess20:+.2f}%）')
    amount20 = float(x.amount.iloc[-20:].mean())
    minimum = 10_000_000 if asset_type == 'etf' else 100_000_000
    check('20日成交额', amount20 >= minimum, f'可核验20日平均成交额须至少{minimum:,.0f}元')
    # Main-board 10% and STAR/ChiNext-tracking ETF 20% are conservative rejection
    # rules; ex-rights and special limits still require corporate-action review.
    limit_factor = _limit_factor(asset_type, name, price_limit_pct)
    def limit_hit(i):
        target = float((Decimal(str(c.iloc[i-1])) * limit_factor / Decimal(str(tick))).to_integral_value(rounding=ROUND_HALF_UP) * Decimal(str(tick)))
        return c.iloc[i] >= target - tick * 0.1
    hit = limit_hit(len(x)-1)
    consecutive = limit_hit(len(x)-2) and limit_hit(len(x)-3)
    check('不追涨停', not hit and not consecutive, '信号日涨停或连续涨停后直接追入，取消；特殊涨跌幅及除权需人工核验')
    tr = pd.concat([h-low, (h-c.shift()).abs(), (low-c.shift()).abs()], axis=1).max(axis=1)
    atr = float(tr.iloc[-14:].mean())
    stop = _floor(float(pull.low.min()) - 0.2 * atr, tick)
    trigger = float(Decimal(str(h.iloc[-1])) + Decimal(str(tick)))
    ecap = _floor(float(h.iloc[-1]) + 0.25 * atr, tick)
    d_dec = Decimal(str(ecap)) - Decimal(str(stop))
    d = float(d_dec)
    stop_limits = initial_stop_limits(ecap, atr, adaptive=adaptive_stop_cap)
    min_stop, max_stop_pct = stop_limits or (0.0, FIXED_STOP_PCT)
    check('固定价格区间', stop_limits is not None and 0 < stop < trigger <= ecap
          and d / ecap <= max_stop_pct + 1e-9 and d + 1e-8 >= min_stop,
          f'固定触发区间须非空，初始结构止损距离不得超过Ecap的{max_stop_pct*100:.1f}%'
          + ('且不窄于0.8×ATR14' if adaptive_stop_cap else ''))
    result['levels'] = {'trigger_price': trigger, 'entry_price': ecap, 'stop_loss': stop,
                        'take_profit_1': float(Decimal(str(ecap)) + 2 * d_dec),
                        'take_profit_2': float(Decimal(str(ecap)) + 3 * d_dec),
                        'initial_stop': stop, 'initial_risk_per_share': d, 'tick_size': tick}
    result['evidence'] = {'signal_high': float(h.iloc[-1]), 'signal_close': float(c.iloc[-1]),
                          'atr14': atr, 'pullback_low': float(pull.low.min()),
                          'pullback_dates': [d.isoformat() for d in pull.date],
                          'pullback_mode': pullback_mode,
                          'vcp_range_ratio': vcp_range_ratio,
                          'adaptive_stop_cap': adaptive_stop_cap,
                          'max_stop_pct_applied': round(max_stop_pct * 100.0, 2),
                          'pullback_volume3': pv3, 'prior_volume5': pv5,
                          'signal_volume_ratio5': float(v.iloc[-1]) / prev5,
                          'close_position': round(close_pos, 4),
                          'rs_20_excess_pct': rs_excess20,
                          'volume_contraction': vol_contraction,
                          'composite_score': composite_score,
                          'market_regime': regime_info,
                          'amount20': amount20, 'benchmark_date': b.date.iloc[-1].isoformat(),
                          'benchmark_close': float(bc.iloc[-1]), 'benchmark_ma20': float(bm20.iloc[-1]),
                          'completed_bars': len(x), 'price_limit_review_required': True}
    result['eligible'] = not result['blockers']
    return result


def _calendar(value, today):
    verified, through = True, None
    if isinstance(value, dict):
        verified = value.get('verified') is True
        through = _day(value.get('through'))
        value = value.get('dates', [])
    days = sorted(set(d for d in (_day(v) for v in (value or [])) if d))
    if not verified or not days or (through or days[-1]) < today:
        return None
    return days


TRAILING_MODES = ('ema10', 'ema20', 'ma10', 'atr')


def first_target_quantity(initial_quantity):
    return initial_quantity if initial_quantity < 200 else (initial_quantity // 200) * 100


def _latest_completed_session(days, clock):
    return next((day for day in reversed(days or []) if day < clock.date()
                 or (day == clock.date() and clock.time() >= time(15, 5))), None)


def completed_atr14(frame):
    if len(frame) < 15:
        return None
    previous = frame['close'].shift(1)
    true_range = pd.concat([frame['high'] - frame['low'], (frame['high'] - previous).abs(),
                            (frame['low'] - previous).abs()], axis=1).max(axis=1)
    return _number(true_range.tail(14).mean())


def _trailing_reference(history, current, plan, mode, atr_mult, clock, days, observed_peak):
    """Compute completed-bar trailing exit level for post-TP1 runner shares."""
    frame, error = completed_history(history, clock)
    expected = _latest_completed_session(days, clock)
    if error or frame is None or frame.empty or expected is None or frame.date.iloc[-1] != expected:
        return None, None
    close = pd.to_numeric(frame['close'], errors='coerce').dropna()
    if mode in ('ema10', 'ema20'):
        span = 10 if mode == 'ema10' else 20
        if len(close) < span:
            return None, None
        level = float(close.ewm(span=span, adjust=False).mean().iloc[-1])
        return round(level, 4), f'EMA{span}尾盘跟踪'
    if mode == 'ma10':
        if len(close) < 10:
            return None, None
        level = float(close.tail(10).mean())
        return round(level, 4), 'MA10跟踪'
    atr14 = completed_atr14(frame)
    if not atr14:
        return None, None
    candidates = [v for v in (current, _number(observed_peak), _number(plan.get('peak_price')),
                              _number(plan.get('actual_entry'))) if v]
    buy_day = _day(plan.get('buy_date'))
    if buy_day is not None:
        # The entry day's daily high may have happened before the actual fill.
        since = frame[frame['date'] > buy_day]
        if not since.empty:
            hi_since = _number(pd.to_numeric(since['high'], errors='coerce').max())
            if hi_since:
                candidates.append(hi_since)
    if not candidates:
        return None, None
    mult = _number(atr_mult) or 2.0
    level = max(candidates) - mult * atr14
    return (round(level, 4), f'{mult:g}×ATR吊灯跟踪') if level > 0 else (None, None)


def exit_review(cfg, position, plan, price, history=None, trading_dates=None, now=None, *,
                execution_costs=None, observed_peak=None):
    """Review recorded fills. A touched target is never treated as a fill."""
    clock = _now(now)
    plan = plan or {}
    quantity = int(position.get('quantity', 0) or 0)
    current = _number(price)
    stop = _number(plan.get('stop_loss'))
    actual = _number(plan.get('actual_entry'))
    initial_stop = _number(plan.get('initial_stop_loss')) or _number(plan.get('initial_stop')) or stop
    sold = max(0, int(plan.get('tp1_sold_quantity', 0) or 0))
    initial_qty = int(plan.get('initial_quantity', quantity) or quantity)
    effective = max(stop or 0, actual or 0) if sold > 0 else stop
    buy = _day(plan.get('buy_date'))
    raw_v1 = cfg.get('strategy_v1') or {}
    price_first = raw_v1.get('exit_mode') == 'price_first'
    days = _calendar(trading_dates, clock.date())
    age = len([d for d in days if buy <= d <= clock.date()]) if days and buy in days and buy <= clock.date() else None
    raise_to = actual if sold > 0 and actual and (not stop or stop < actual) else None
    breakeven_r = _number(raw_v1.get('breakeven_r'))
    breakeven_armed = False
    breakeven = None
    if breakeven_r and actual and initial_stop and actual > initial_stop:
        peak = max((value for value in (current, _number(plan.get('peak_price')), _number(observed_peak))
                    if value is not None), default=None)
        threshold = Decimal(str(actual)) + Decimal(str(breakeven_r)) * (Decimal(str(actual)) - Decimal(str(initial_stop)))
        if peak is not None and Decimal(str(peak)) >= threshold:
            from trade_levels import breakeven_stop_estimate

            breakeven_armed = True
            breakeven = breakeven_stop_estimate(cfg, position, plan, execution_costs=execution_costs)
            if breakeven and (not stop or stop < breakeven['price']):
                first = _number(plan.get('take_profit_1'))
                if current and breakeven['price'] < current and (not first or breakeven['price'] < first):
                    raise_to = max(raise_to or 0.0, breakeven['price'])
    trailing_mode = raw_v1.get('trailing_mode', 'fixed')
    use_trailing = trailing_mode in TRAILING_MODES
    target_qty = first_target_quantity(initial_qty)
    outstanding = max(0, target_qty - sold)
    runner_active = use_trailing and target_qty > 0 and outstanding == 0
    trailing_atr_mult = _number(raw_v1.get('trailing_atr_mult')) or 2.0
    trailing_level, trailing_label = (None, None)
    if runner_active:
        trailing_level, trailing_label = _trailing_reference(
            history, current, plan, trailing_mode, trailing_atr_mult, clock, days, observed_peak)
    result = {'action': 'hold', 'trigger': None, 'reason': '继续按已记录的固定计划复核。',
              'quantity': 0, 'days_held': age, 'pending': [], 'blockers': [],
              'stop_loss': effective, 'raise_stop_to': raise_to, 'breakeven_armed': breakeven_armed,
              'breakeven_r': breakeven_r, 'breakeven_estimate': breakeven,
              'observed_peak': _number(observed_peak),
              'trailing_mode': trailing_mode, 'trailing_active': runner_active,
              'trailing_level': trailing_level, 'trailing_label': trailing_label,
              'broker_sellable_required': True, 'sellable': None,
              'note': '仅复核提醒；可卖数量、T+1、停牌、跌停及实际成交必须在券商核验。'}
    if breakeven and raise_to == breakeven['price'] and (not stop or stop < raise_to):
        result['pending'].append(f'浮盈曾达 {breakeven_r:g}R，建议上移止损至估算保本价 {raise_to:.3f}'
                                 f'（{breakeven["fee_basis"]}，含模型滑点）')
    elif breakeven and (not stop or stop < breakeven['price']):
        result['pending'].append('已达到保本观察门槛，估算保本价须低于现价和第一目标，暂不提示上移至该价')
    if runner_active and trailing_level is None:
        result['pending'].append('最近完整交易日日线或交易日历待核验，暂不使用跟踪止盈，继续核对固定止损')
    if not quantity:
        return result
    if not stop:
        result['pending'].append('固定风控止损未设置：结构观察仍可用，新增额度仍暂停' if price_first else '未定义固定止损；旧仓不套用成本减百分比止损')
    if not buy and not price_first:
        result['pending'].append('买入日期待补，不推算持有天数')
    elif buy and age is None and not price_first:
        result['pending'].append('可信交易日历不足或买入日期不在日历内，不估算第5/10日')
    if sold > 0 and not (_number(plan.get('initial_stop_loss')) or _number(plan.get('initial_stop'))):
        result['pending'].append('已分批但初始止损未留档，不能用抬升后止损改写初始r')
        initial_stop = None
    # Only confirmed broker remaining quantity can say how much is sellable.
    available = position.get('available_quantity', position.get('available'))
    if available is not None:
        try:
            result['sellable'] = max(0, min(quantity, int(available)))
        except (TypeError, ValueError):
            pass
    t1 = buy == clock.date() and position.get('t0_verified') is not True
    def action(trigger, reason, shares=quantity):
        result.update(action='exit' if shares >= quantity else 'reduce', trigger=trigger,
                      reason=reason, quantity=min(shares, quantity))
        if t1:
            result['blockers'].append('买入当日按T+1处理，次日且券商确认可卖后执行；ETF回转规则须单独核验')
            result['sellable'] = 0
        if result['sellable'] is not None and result['sellable'] < result['quantity']:
            result['blockers'].append('券商已记录可卖数量不足，不能把计划退出记为成交')
        return result
    if current and effective and current <= effective:
        return action('stop', '触及固定止损（分批后剩余止损至少抬至原成交价），优先退出复核。')
    if (runner_active and current and trailing_level is not None
            and (effective is None or trailing_level > effective) and current <= trailing_level):
        if trailing_mode in ('ema10', 'ema20'):
            if clock.time() >= time(14, 45):
                result['level'] = trailing_level
                return action(
                    f'trailing_{trailing_mode}',
                    f'TP1后残仓尾盘（14:45后）跌破{trailing_label}（{trailing_level:.3f}），建议收割剩余仓位复核。',
                )
            result['pending'].append(f'现价低于{trailing_label}（{trailing_level:.3f}），14:45后若仍未收回将触发残仓退出提醒')
        else:
            result['level'] = trailing_level
            return action(
                f'trailing_{trailing_mode}',
                f'TP1后残仓跌破{trailing_label}（{trailing_level:.3f}），建议退出剩余仓位复核。',
            )
    if not use_trailing and current and _number(plan.get('take_profit_2')) and current >= float(plan['take_profit_2']):
        return action('take_profit_2', '触及盘前固定第二目标，退出剩余仓位复核。')
    if current and _number(plan.get('take_profit_1')) and current >= float(plan['take_profit_1']):
        if outstanding:
            return action('take_profit_1', '触及固定第一目标；100股全退，至少200股约半仓向下取整到100股。仅成交记录可标记已完成。', outstanding)
    if price_first:
        from price_review import review_price
        observation=review_price(history,current,now=clock,trading_dates=trading_dates)
        result['price_review']=observation
        result['holding_period_note']='持有天数仅作复盘参考，不触发强制退出。'
        if observation.get('action')=='review':
            result.update(action='review',trigger=observation['trigger'],reason=observation['reason'],quantity=None,level=observation['level'])
        elif not observation['valid']:result['pending'].append('完整日线或交易日历待核验，结构提醒暂不可用')
        if not buy:result['holding_period_note']+=' 买入日期未知，券商可卖数量和T+1需人工确认。'
        return result
    if age is not None and age >= 10:
        return action('time_10', '已到第10个交易日，收盘前结束剩余仓位；无法成交要记录并继续处理。')
    if age is not None and age >= 5:
        if not actual or not initial_stop or actual <= initial_stop:
            result['pending'].append('缺实际成交均价或原始S0，第5日1r条件待补')
        else:
            day5 = days[days.index(buy) + 4]
            frame, error = completed_history(history, clock)
            row = frame[frame.date == day5] if frame is not None else None
            if error or row is None or row.empty:
                result['pending'].append('第5日完整收盘K缺失；不以盘中价或其他日期收盘替代')
            elif float(row.close.iloc[0]) - actual < actual - initial_stop:
                if clock.date() > day5:
                    return action('time_5', '第5日完整收盘浮盈不足初始实际1r，下一交易日起退出剩余仓位复核。')
                result['pending'].append('第5日收盘不足初始实际1r，下一交易日退出复核')
    return result


def evaluate_entry(cfg, code, quote, snapshot, *, setup=None, now=None, portfolio_risk_only=False):
    """Shared fail-closed execution gates for swing UI and monitor alerts."""
    from risk_engine import compute
    clock = _now(now)
    snapshot, quote = snapshot or {}, quote or {}
    blockers = []
    account_blockers = []
    if (cfg.get('execution_preferences') or {}).get('mode') == 'exit_only':
        blockers.append('退出休息模式：暂停新增买入')
    plan = cfg.get('trade_plans', {}).get(code) or {}
    price = _number(quote.get('price'))
    source = parse_provider_time(quote.get('source_timestamp'))
    stamp = parse_provider_time(snapshot.get('fetch_finished_at'))
    digest = hashlib.sha256(json.dumps(cfg, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    strategy = (snapshot.get('risk') or {}).get('strategy') or {}
    result = {'allowed': False, 'blockers': blockers, 'max_buy_shares': None, 'reward_risk': None}
    if any(str(p.get('code')).zfill(6) == code and int(p.get('quantity', 0)) > 0 for p in cfg.get('positions', [])):
        blockers.append('V1不在已有仓位加仓')
    if not price or not source or not 0 <= (clock.astimezone(timezone.utc)-source).total_seconds() <= 90 or source.astimezone(CN).date() != clock.date():
        blockers.append('缺少本证券当日90秒内源报价')
    if (not stamp or not 0 <= (clock.astimezone(timezone.utc)-stamp).total_seconds() <= 45
            or snapshot.get('mode') != 'live' or not snapshot.get('calendar_ok') or not snapshot.get('market_session')
            or snapshot.get('config_hash') != digest or snapshot.get('quote_health', {}).get('block_trade_signals')
            or not (snapshot.get('risk') or {}).get('valid')):
        blockers.append('账户快照、配置、交易日历或行情状态尚未核验')
    if clock.time() < time(9, 45) or not (time(9, 45) <= clock.time() <= time(11, 30) or time(13) <= clock.time() <= time(15)):
        blockers.append('仅交易日9:45以后连续竞价时段复核新增')
    if not strategy or strategy.get('can_open', strategy.get('new_entries_allowed', False)) is not True:
        account_blockers.append('V1账户状态未允许新增')
    account = snapshot.get('strategy_account')
    from strategy_v1 import strategy_prefs
    if (not isinstance(account, dict) or account.get('opens_today', 0) >= strategy_prefs(cfg)['max_daily_opens']
            or account.get('paused') or account.get('needs_reconcile')):
        account_blockers.append('当日新增已用、策略暂停或账户对账待完成')
    if snapshot.get('entry_costs_stale'):
        blockers.append('券商费用参数已更新，等待新一轮开仓测算')
    if plan.get('strategy_version') != '1.0' or plan.get('setup_verified') is not True:
        blockers.append('缺少已核验V1固定计划')
    if not plan.get('sector') or not all((plan.get('review') or {}).get(k) is True for k in ('fundamentals_ok', 'event_clear', 'corporate_action_clear', 'resistance_clear')):
        blockers.append('行业、财报/基金、公告、除权口径或2r可见压力空间待人工核验')
    calendar = _calendar(snapshot.get('trading_dates', snapshot.get('calendar_dates')), clock.date())
    signal = _day(plan.get('signal_date'))
    if not calendar or signal not in calendar or clock.date() not in calendar or calendar.index(clock.date()) != calendar.index(signal)+1:
        blockers.append('计划仅信号日下一交易日有效，交易日历或计划日期不符')
    evidence = setup or quote.get('strategy_setup')
    if not evidence or not evidence.get('eligible') or evidence.get('signal_date') != plan.get('signal_date'):
        blockers.append('完整日K形态证据缺失或与固定计划日期不一致')
    else:
        for k in ('trigger_price', 'entry_price', 'stop_loss', 'take_profit_1', 'take_profit_2'):
            if not _number(plan.get(k)) or abs(float(plan[k])-float((evidence.get('levels') or {}).get(k, math.inf))) > 1e-6:
                blockers.append('固定计划价位与该日形态计算不一致')
                break
    lower, cap = _number(plan.get('trigger_price')), _number(plan.get('entry_price'))
    if not lower or not cap or not price or not lower <= price <= cap:
        blockers.append('当前价不在固定触发下沿至Ecap内')
    opened = _number(quote.get('open', quote.get('open_price')))
    if not opened:
        blockers.append('当日开盘价缺失，不能排除跳空超Ecap')
    elif cap and opened > cap:
        blockers.append('当日高开超过Ecap，全天取消原计划')
    if quote.get('at_limit_up') is True:
        blockers.append('涨停排队不进入新增观察')
    if quote.get('limit_status_verified') is False:
        blockers.append('当日涨停价状态未核验，暂停新增')
    if any(int(p.get('quantity', 0)) > 0 for p in cfg.get('positions', [])) and snapshot.get('quote_health', {}).get('provider_timestamps_verified') is not True:
        blockers.append('已有持仓的源时间戳未全部核验')
    if blockers or not isinstance(account, dict):
        blockers.extend(account_blockers)
        return result
    blockers.extend(account_blockers)
    prices = {str(r.get('code')).zfill(6): r.get('price') for r in snapshot.get('quotes', []) if r.get('held') and _number(r.get('price'))}
    computed = compute(cfg, prices, fresh=True, watch_quotes=[{'code': code, 'name': quote.get('name', code), 'price': price,
                                                             'asset_type': quote.get('asset_type', 'stock')}],
                       strategy_account=account, execution_costs=snapshot.get('entry_execution_costs'),
                       portfolio_risk_only=portfolio_risk_only)
    gate = computed.get('strategy') or {}
    size = next((s for s in computed.get('sizing', []) if str(s.get('code')).zfill(6) == code), {})
    result['entry_economics'] = size
    if (not computed.get('valid') or computed.get('over_budget')
            or gate.get('can_open', gate.get('new_entries_allowed', False)) is not True
            or (size.get('max_buy_shares') or 0) < 100):
        blockers.append(size.get('reason') or '最新账户重算未通过新增约束')
    elif not blockers:
        result.update(allowed=True, max_buy_shares=size['max_buy_shares'], reward_risk=size.get('reward_risk'))
    return result
