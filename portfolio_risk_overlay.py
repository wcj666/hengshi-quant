"""Portfolio risk overlays: market regime sizing, drawdown scaling, and return correlation guard.

Pure quantitative calculations with no network, disk I/O, or order execution.
All overlays only tighten risk limits relative to V1 design ceilings; never relax them.
"""
from __future__ import annotations

import math
import pandas as pd
from strategy_defaults import (
    CORRELATED_RISK_MULTIPLIER, V1_DEFAULTS, V2_RECOMMENDED,
    WEAK_REBOUND_RISK_MULTIPLIER, default_risk_percentages,
)


def _finite(value):
    try:
        num = float(value)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def market_regime(benchmark_frame, *, breadth_pct=None, base_exposure_pct=V1_DEFAULTS['max_exposure_pct'],
                  pulse_doc=None):
    """Classify market environment into strong_bull / weak_rebound / oscillation_trial / bear_defensive.

    Uses completed benchmark daily bars (and optional verified live market_pulse for the 3-tier gate):
      - bear_defensive:    close <= MA20 or MA20 not rising, and tiered gate is blocked -> 0x risk / 0% exposure
      - oscillation_trial: CSI300 below rising MA20, but tiered gate is cautious (non-panic oscillation) -> 0.5x risk / <=35% exposure
      - weak_rebound:      close > MA20 & MA20 rising, but MA20 <= MA60 or breadth < 45% -> 0.6x risk / half exposure
      - strong_bull:       close > MA20 > MA60 & MA20 rising & healthy breadth -> 1.0x risk / configured exposure
    """
    result = {
        'regime': 'unknown',
        'label': '基准数据不足，暂无法分档',
        'risk_multiplier': 0.0,
        'exposure_cap_pct': 0.0,
        'ma20': None,
        'ma60': None,
        'breadth_pct': _finite(breadth_pct),
    }
    if benchmark_frame is None or len(benchmark_frame) < 60:
        return result
    close = pd.to_numeric(benchmark_frame['close'], errors='coerce')
    if close.isna().any():
        return result
    ma20_series = close.rolling(20).mean()
    ma60_series = close.rolling(60).mean()
    last_close = float(close.iloc[-1])
    ma20 = float(ma20_series.iloc[-1])
    ma20_prev5 = float(ma20_series.iloc[-6])
    ma60 = float(ma60_series.iloc[-1])
    breadth = _finite(breadth_pct)
    result.update(ma20=round(ma20, 4), ma60=round(ma60, 4))

    if not (last_close > ma20 and ma20 > ma20_prev5):
        if isinstance(pulse_doc, dict) and pulse_doc.get('valid'):
            from market_pulse import resolve_tiered_market_gate
            tg = resolve_tiered_market_gate(pulse_doc, v1_gate='blocked')
            if tg.get('tier') == 'cautious':
                base_exp = _finite(base_exposure_pct)
                cap = min(base_exp if (base_exp is not None and base_exp > 0) else 80.0, 35.0)
                result.update(
                    regime='oscillation_trial',
                    label=f'震荡轻仓低吸（总仓 ≤{cap:g}% · 单笔风险 0.5×）',
                    risk_multiplier=0.5,
                    exposure_cap_pct=round(cap, 2),
                    tiered_gate=tg,
                )
                return result
        result.update(regime='bear_defensive', label='空头防守（指数未站稳上升MA20，禁新开）',
                      risk_multiplier=0.0, exposure_cap_pct=0.0)
        return result
    weak_breadth = breadth is not None and breadth < 45.0
    base_exp = _finite(base_exposure_pct)
    base_exp = V1_DEFAULTS['max_exposure_pct'] if base_exp is None or base_exp <= 0 else round(base_exp, 2)
    if ma20 <= ma60 or weak_breadth:
        weak_cap = round(base_exp * 0.5, 2)
        reason = '市场宽度偏弱' if weak_breadth else 'MA20仍在MA60下方'
        result.update(regime='weak_rebound',
                      label=f'弱反弹/震荡（{reason}，仓位上限{weak_cap:g}%、单笔风险缩至{WEAK_REBOUND_RISK_MULTIPLIER:.0%}）',
                      risk_multiplier=WEAK_REBOUND_RISK_MULTIPLIER, exposure_cap_pct=weak_cap)
        return result
    result.update(regime='strong_bull', label='强多头（指数站稳MA20>MA60且上升，按标准上限）',
                  risk_multiplier=1.0, exposure_cap_pct=base_exp)
    return result


def drawdown_scale(drawdown, consecutive_losses, settings, *, enabled=False,
                   scale_start_ratio=0.30, loss_streak_trigger=2):
    """Smoothly throttle risk before hitting the hard pause drawdown wall.

    Only reduces risk; never expands V1 design caps.
    """
    dd = max(0.0, _finite(drawdown) or 0.0)
    losses = max(0, int(consecutive_losses or 0))
    budget = _finite((settings or {}).get('loss_budget', 1000.0)) or 1000.0
    pause_dd = _finite((settings or {}).get('pause_drawdown', 500.0)) or 500.0
    base_exp = _finite((settings or {}).get('max_exposure_pct', 60.0)) or 60.0
    if dd >= pause_dd:
        return {
            'tier': 'paused',
            'risk_multiplier': 0.0,
            'exposure_cap_pct': 0.0,
            'reason': f'回撤已达暂停线 {pause_dd:g} 元，暂停新开',
        }
    if not enabled:
        return {'tier': 'normal', 'risk_multiplier': 1.0, 'exposure_cap_pct': base_exp, 'reason': None}
    threshold = min(pause_dd, budget * scale_start_ratio)
    if dd >= threshold or losses >= loss_streak_trigger:
        scaled_cap = round(base_exp * (2.0 / 3.0), 2)
        reason = (f'回撤达到 {dd:.0f} 元（≥{threshold:.0f} 元降速线）'
                  if dd >= threshold else f'已连续亏损 {losses} 笔，触发降速保护')
        return {
            'tier': 'scaled_down',
            'risk_multiplier': 0.6,
            'exposure_cap_pct': scaled_cap,
            'reason': f'{reason}：单笔风险缩至60%，总仓上限收紧至 {scaled_cap:g}%',
        }
    return {'tier': 'normal', 'risk_multiplier': 1.0, 'exposure_cap_pct': base_exp, 'reason': None}


def _close_series(frame):
    if frame is None or len(frame) < 2:
        return None
    df = frame[['date', 'close']].copy()
    df['date'] = df['date'].astype(str).str.slice(0, 10)
    df['close'] = pd.to_numeric(df['close'], errors='coerce')
    df = df.dropna().drop_duplicates('date').sort_values('date')
    return df.set_index('date')['close']


def correlation_check(candidate_frame, held_frames, *, benchmark_frame=None,
                      max_pair_corr=V2_RECOMMENDED['max_pair_correlation'], window=60, min_overlap=20):
    """Check 60-day daily return correlation between a candidate and existing holdings."""
    cand = _close_series(candidate_frame)
    result = {
        'checked': False,
        'max_correlation': None,
        'most_correlated_code': None,
        'high_corr_codes': [],
        'pairs': {},
        'candidate_beta': None,
        'warning': None,
    }
    if cand is None or len(cand) < min_overlap + 1:
        return result
    cand_ret = cand.pct_change().dropna().tail(window)
    if len(cand_ret) < min_overlap or float(cand_ret.std()) == 0:
        return result

    pairs = {}
    for code, frame in (held_frames or {}).items():
        held = _close_series(frame)
        if held is None or len(held) < min_overlap + 1:
            continue
        held_ret = held.pct_change().dropna().tail(window)
        aligned = pd.concat([cand_ret, held_ret], axis=1, join='inner').dropna()
        if len(aligned) < min_overlap:
            continue
        if float(aligned.iloc[:, 0].std()) == 0 or float(aligned.iloc[:, 1].std()) == 0:
            continue
        corr = float(aligned.iloc[:, 0].corr(aligned.iloc[:, 1]))
        if math.isfinite(corr):
            pairs[str(code).zfill(6)] = round(corr, 4)

    if benchmark_frame is not None:
        bench = _close_series(benchmark_frame)
        if bench is not None and len(bench) >= min_overlap + 1:
            bench_ret = bench.pct_change().dropna().tail(window)
            aligned = pd.concat([cand_ret, bench_ret], axis=1, join='inner').dropna()
            if len(aligned) >= min_overlap:
                var_b = float(aligned.iloc[:, 1].var())
                if var_b > 0:
                    cov = float(aligned.iloc[:, 0].cov(aligned.iloc[:, 1]))
                    beta = cov / var_b
                    if math.isfinite(beta):
                        result['candidate_beta'] = round(beta, 3)

    result['checked'] = bool(pairs) or result['candidate_beta'] is not None
    result['pairs'] = pairs
    if pairs:
        top_code, top_corr = max(pairs.items(), key=lambda kv: kv[1])
        high = sorted(code for code, value in pairs.items() if value >= max_pair_corr)
        result.update(max_correlation=top_corr, most_correlated_code=top_code, high_corr_codes=high)
        if high:
            result['warning'] = (
                f"与已有持仓 {','.join(high)} 近{window}日收益率相关性达 {top_corr:.2f}"
                f"（≥{max_pair_corr:.2f}），存在同涨同跌共振回撤风险"
            )
    return result


def combine_risk_scaling(settings, *, regime_info=None, dd_info=None, corr_info=None,
                         vol_info=None, progressive_info=None, cppi_info=None,
                         pulse_info=None,
                         regime_sizing=False, correlation_action=V2_RECOMMENDED['correlation_action'],
                         fee_floor=None):
    """Combine active overlays into tightened per-trade risk and max exposure caps."""
    base_risk = float(settings['per_trade_risk'])
    base_exp = float(settings['max_exposure_pct'])
    floor = float(settings['fee_reserve']) if fee_floor is None else max(0.0, float(fee_floor))

    risk_mult = 1.0
    exp_cap = base_exp
    reasons = []
    blocked = False

    if regime_sizing:
        if not regime_info or regime_info.get('regime') not in ('strong_bull', 'weak_rebound', 'oscillation_trial', 'bear_defensive', 'stale'):
            regime_info = {'regime': 'stale', 'label': '大盘待核验，暂停新增',
                           'risk_multiplier': 0.0, 'exposure_cap_pct': 0.0}
        risk_mult = min(risk_mult, float(regime_info['risk_multiplier']))
        exp_cap = min(exp_cap, float(regime_info['exposure_cap_pct']))
        if regime_info['regime'] in ('bear_defensive', 'stale'):
            blocked = True
            reasons.append(regime_info['label'])
        elif regime_info['regime'] in ('weak_rebound', 'oscillation_trial'):
            reasons.append(regime_info['label'])

    if pulse_info and isinstance(pulse_info, dict) and pulse_info.get('score') is not None:
        pscore = float(pulse_info['score'])
        ptier = str(pulse_info.get('tier') or '')
        if pscore < 30.0 or ptier == 'freeze':
            blocked = True
            risk_mult = 0.0
            exp_cap = 0.0
            reasons.append(f'大盘情绪冰点（{pscore:.0f}分），暂停新增')
        elif pscore < 45.0 or ptier == 'cold':
            risk_mult = min(risk_mult, 0.5)
            exp_cap = min(exp_cap, 35.0)
            reasons.append(f'大盘情绪低迷（{pscore:.0f}分），风险缩至50%/总仓上限35%')

    if vol_info and vol_info.get('enabled'):
        if vol_info.get('stale') and vol_info.get('reason'):
            reasons.append(vol_info['reason'])
        elif vol_info.get('vol_multiplier') is not None:
            vm = float(vol_info['vol_multiplier'])
            if vm < 1.0:
                risk_mult = min(risk_mult, vm)
                exp_cap = min(exp_cap, round(base_exp * vm, 2))
                if vol_info.get('reason'):
                    reasons.append(vol_info['reason'])

    if cppi_info and cppi_info.get('enabled'):
        cm = float(cppi_info['risk_multiplier'])
        risk_mult = min(risk_mult, cm)
        if cppi_info.get('exposure_cap_pct') is not None:
            exp_cap = min(exp_cap, float(cppi_info['exposure_cap_pct']))
        if cm <= 0.0:
            blocked = True
        if cppi_info.get('reason'):
            reasons.append(cppi_info['reason'])
    elif dd_info:
        risk_mult = min(risk_mult, float(dd_info['risk_multiplier']))
        exp_cap = min(exp_cap, float(dd_info['exposure_cap_pct']))
        if dd_info['tier'] == 'paused':
            blocked = True
            reasons.append(dd_info['reason'])
        elif dd_info['tier'] == 'scaled_down' and dd_info.get('reason'):
            reasons.append(dd_info['reason'])

    if progressive_info and progressive_info.get('enabled'):
        pm = float(progressive_info['risk_multiplier'])
        if pm < 1.0:
            risk_mult = min(risk_mult, pm)
            if progressive_info.get('reason'):
                reasons.append(progressive_info['reason'])

    if corr_info and corr_info.get('high_corr_codes'):
        if correlation_action == 'block':
            blocked = True
            risk_mult = 0.0
            reasons.append(corr_info['warning'] + '，已阻断新开')
        elif correlation_action == 'halve':
            risk_mult = min(risk_mult, CORRELATED_RISK_MULTIPLIER)
            reasons.append(corr_info['warning'] + f'，单笔风险缩至{CORRELATED_RISK_MULTIPLIER:.0%}')
        elif correlation_action == 'warn':
            reasons.append(corr_info['warning'])

    if corr_info and corr_info.get('missing_codes'):
        missing = '相关性日线待核验：' + '、'.join(corr_info['missing_codes'])
        if correlation_action == 'block':
            blocked = True
            risk_mult = 0.0
            missing += '，暂停新增'
        reasons.append(missing)

    effective_risk = 0.0 if blocked else max(floor + 1.0, round(base_risk * risk_mult, 2))
    effective_risk = min(base_risk, effective_risk)
    return {
        'blocked': blocked,
        'risk_multiplier': round(risk_mult, 4),
        'per_trade_risk': effective_risk,
        'max_exposure_pct': round(exp_cap, 2),
        'notes': reasons,
    }


def resolve_dynamic_limits(equity, settings, raw_v1=None):
    """Replace hardcoded absolute-RMB ceilings with equity-proportional Percent-Risk limits.

    When sizing_mode == 'percent' (or per_trade_risk_pct / loss_budget_pct is configured),
    computes dynamic RMB budgets from current equity with hard safety percentage ceilings:
      - per_trade_risk_pct capped at 1.5% NAV
      - loss_budget_pct capped at 10.0% NAV
      - drawdown thresholds ordered within the budget, defaulting to half and 80% of it
    Falls back transparently to legacy V1 fixed-RMB limits when percent mode is not enabled.
    """
    raw = raw_v1 if isinstance(raw_v1, dict) else {}
    mode = raw.get('sizing_mode')
    has_pct = any(raw.get(k) not in (None, '') for k in ('per_trade_risk_pct', 'loss_budget_pct'))
    percent_mode = (mode == 'percent') or (mode != 'fixed_yuan' and has_pct)
    eq = _finite(equity)
    if not percent_mode or eq is None or eq <= 0:
        return {
            **settings,
            'sizing_mode': 'fixed_yuan',
            'per_trade_risk_pct': round(settings['per_trade_risk'] / eq * 100.0, 4) if eq and eq > 0 else None,
            'loss_budget_pct': round(settings['loss_budget'] / eq * 100.0, 4) if eq and eq > 0 else None,
        }

    def _clamped_pct(key, default, hard_cap):
        val = _finite(raw.get(key))
        if val is None or val <= 0:
            return default
        return min(val, hard_cap)

    budget_pct = _clamped_pct('loss_budget_pct', V2_RECOMMENDED['loss_budget_pct'], 10.0)
    defaults = default_risk_percentages(budget_pct)
    risk_pct = _clamped_pct('per_trade_risk_pct', defaults['per_trade_risk_pct'], 1.5)
    pause_pct = _clamped_pct('pause_drawdown_pct', defaults['pause_drawdown_pct'], budget_pct)
    reduce_pct = max(pause_pct, _clamped_pct('reduce_drawdown_pct', defaults['reduce_drawdown_pct'], budget_pct))

    per_trade_risk = round(eq * risk_pct / 100.0, 2)
    cap_yuan = _finite(raw.get('max_per_trade_risk_yuan'))
    if cap_yuan is not None and cap_yuan > 0:
        per_trade_risk = min(per_trade_risk, round(cap_yuan, 2))
    loss_budget = round(eq * budget_pct / 100.0, 2)
    pause_dd = round(eq * pause_pct / 100.0, 2)
    reduce_dd = round(eq * reduce_pct / 100.0, 2)
    return {
        **settings,
        'sizing_mode': 'percent',
        'per_trade_risk': per_trade_risk,
        'loss_budget': loss_budget,
        'account_risk_budget': loss_budget,
        'pause_drawdown': pause_dd,
        'reduce_drawdown': reduce_dd,
        'per_trade_risk_pct': round(risk_pct, 4),
        'loss_budget_pct': round(budget_pct, 4),
        'pause_drawdown_pct': round(pause_pct, 4),
        'reduce_drawdown_pct': round(reduce_pct, 4),
    }


def volatility_target_scale(benchmark_frame, *, target_annual_vol=15.0, window=20, min_multiplier=0.25):
    """Moreira & Muir / Carver volatility targeting: scale down risk when realized market vol spikes."""
    target = _finite(target_annual_vol)
    if target is None or target <= 0:
        return {'enabled': False, 'realized_annual_vol_pct': None, 'vol_multiplier': 1.0, 'reason': None}
    close = _close_series(benchmark_frame)
    if close is None or len(close) < window + 1:
        return {'enabled': True, 'realized_annual_vol_pct': None, 'vol_multiplier': 1.0, 'reason': None}
    returns = close.pct_change().dropna().tail(window)
    if len(returns) < window:
        return {'enabled': True, 'realized_annual_vol_pct': None, 'vol_multiplier': 1.0, 'reason': None}
    daily_std = float(returns.std())
    if not math.isfinite(daily_std) or daily_std <= 0:
        return {'enabled': True, 'realized_annual_vol_pct': 0.0, 'vol_multiplier': 1.0, 'reason': None}
    annual_vol = daily_std * math.sqrt(252.0) * 100.0
    mult = min(1.0, max(min_multiplier, target / annual_vol))
    reason = (f'基准近{window}日年化波动率 {annual_vol:.1f}% 高于目标 {target:g}%，按波动率目标缩放至 {mult:.0%}'
              if mult < 0.999 else None)
    return {
        'enabled': True,
        'target_annual_vol_pct': round(target, 2),
        'realized_annual_vol_pct': round(annual_vol, 2),
        'vol_multiplier': round(mult, 4),
        'reason': reason,
    }


def cppi_drawdown_scale(drawdown, settings, *, enabled=False, min_multiplier=0.25):
    """Continuous CPPI drawdown control: linearly reduce risk as drawdown approaches pause ceiling."""
    if not enabled:
        return {'enabled': False, 'risk_multiplier': 1.0, 'exposure_cap_pct': None, 'reason': None}
    dd = max(0.0, _finite(drawdown) or 0.0)
    pause_dd = _finite((settings or {}).get('pause_drawdown', 500.0)) or 500.0
    base_exp = _finite((settings or {}).get('max_exposure_pct', 60.0)) or 60.0
    if pause_dd <= 0 or dd >= pause_dd:
        return {
            'enabled': True,
            'risk_multiplier': 0.0,
            'exposure_cap_pct': 0.0,
            'reason': f'调流回撤 {dd:.2f} 元已达暂停上限 {pause_dd:.2f} 元，暂停新开',
        }
    if dd <= 0:
        return {'enabled': True, 'risk_multiplier': 1.0, 'exposure_cap_pct': base_exp, 'reason': None}
    ratio = dd / pause_dd
    mult = round(max(min_multiplier, 1.0 - ratio), 4)
    exp_cap = round(max(base_exp * 0.4, base_exp * (1.0 - 0.5 * ratio)), 2)
    return {
        'enabled': True,
        'drawdown_ratio': round(ratio, 4),
        'risk_multiplier': mult,
        'exposure_cap_pct': exp_cap,
        'reason': f'CPPI平滑控回撤（已用暂停线 {ratio:.0%}）：单笔风险自动缩放至 {mult:.0%}，总仓上限 {exp_cap:g}%',
    }


def progressive_exposure_scale(recent_pnls, *, enabled=False, starter_multiplier=0.5, window=5):
    """Minervini Progressive Exposure: trade smaller until recent closed trades establish a profit cushion."""
    if not enabled:
        return {'enabled': False, 'tier': 'standard', 'risk_multiplier': 1.0, 'reason': None}
    sample = [float(x) for x in (recent_pnls or [])[-window:] if _finite(x) is not None]
    if not sample:
        return {
            'enabled': True,
            'tier': 'starter',
            'risk_multiplier': starter_multiplier,
            'reason': f'渐进式敞口（尚无已实现利润垫）：起步风险缩放至 {starter_multiplier:.0%}',
        }
    net_recent = sum(sample)
    trailing_losses = 0
    for pnl in reversed(sample):
        if pnl < 0:
            trailing_losses += 1
        else:
            break
    if trailing_losses >= 2 or net_recent <= 0:
        return {
            'enabled': True,
            'tier': 'defensive_starter',
            'risk_multiplier': starter_multiplier,
            'reason': f'渐进式敞口（近{len(sample)}笔净盈亏 {net_recent:+.2f} 元，连亏{trailing_losses}笔）：回撤试错档 {starter_multiplier:.0%}',
        }
    return {'enabled': True, 'tier': 'standard', 'risk_multiplier': 1.0, 'reason': None}


def dynamic_fee_reserve(kind, notional, execution_costs=None, *, fallback_rate=0.002, min_floor=10.0):
    """Compute realistic round-trip fee + slippage reserve instead of a flat 20 CNY ceiling."""
    amount = _finite(notional)
    if amount is None or amount <= 0:
        return round(min_floor, 2)
    if execution_costs:
        from v1_execution import execution_fee
        buy_fee = execution_fee(kind, 'buy', amount, execution_costs)
        sell_fee = execution_fee(kind, 'sell', amount, execution_costs)
        if buy_fee is not None and sell_fee is not None:
            slip = amount * float(execution_costs.get('slippage_rate', 0.0005)) * 2.0
            return round(max(min_floor, buy_fee + sell_fee + slip), 2)
    return round(max(min_floor, amount * fallback_rate), 2)
