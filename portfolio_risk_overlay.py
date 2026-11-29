"""Portfolio risk overlays: market regime sizing, drawdown scaling, and return correlation guard.

Pure quantitative calculations with no network, disk I/O, or order execution.
All overlays only tighten risk limits relative to V1 design ceilings; never relax them.
"""
from __future__ import annotations

import math
import pandas as pd


def _finite(value):
    try:
        num = float(value)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def market_regime(benchmark_frame, *, breadth_pct=None):
    """Classify market environment into strong_bull / weak_rebound / bear_defensive.

    Uses completed benchmark daily bars only:
      - bear_defensive: close <= MA20 or MA20 not rising vs 5 sessions ago -> 0x risk / 0% exposure
      - weak_rebound:   close > MA20 & MA20 rising, but MA20 <= MA60 or breadth < 45% -> 0.5x risk / 30% exposure
      - strong_bull:    close > MA20 > MA60 & MA20 rising & healthy breadth -> 1.0x risk / 60% exposure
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
        result.update(regime='bear_defensive', label='空头防守（指数未站稳上升MA20，禁新开）',
                      risk_multiplier=0.0, exposure_cap_pct=0.0)
        return result
    weak_breadth = breadth is not None and breadth < 45.0
    if ma20 <= ma60 or weak_breadth:
        reason = '市场宽度偏弱' if weak_breadth else 'MA20仍在MA60下方'
        result.update(regime='weak_rebound', label=f'弱反弹/震荡（{reason}，仓位上限30%、单笔风险缩至60%）',
                      risk_multiplier=0.6, exposure_cap_pct=30.0)
        return result
    result.update(regime='strong_bull', label='强多头（指数站稳MA20>MA60且上升，按标准上限）',
                  risk_multiplier=1.0, exposure_cap_pct=60.0)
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
        reason = (f'回撤达到 {dd:.0f} 元（≥{threshold:.0f} 元降速线）'
                  if dd >= threshold else f'已连续亏损 {losses} 笔，触发降速保护')
        return {
            'tier': 'scaled_down',
            'risk_multiplier': 0.6,
            'exposure_cap_pct': min(base_exp, 40.0),
            'reason': f'{reason}：单笔风险缩至60%，总仓上限收紧至 {min(base_exp, 40.0):g}%',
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
                      max_pair_corr=0.75, window=60, min_overlap=20):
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
                         regime_sizing=False, correlation_action='halve'):
    """Combine active overlays into tightened per-trade risk and max exposure caps."""
    base_risk = float(settings['per_trade_risk'])
    base_exp = float(settings['max_exposure_pct'])
    fee_floor = float(settings['fee_reserve'])

    risk_mult = 1.0
    exp_cap = base_exp
    reasons = []
    blocked = False

    if regime_sizing and regime_info and regime_info.get('regime') in ('strong_bull', 'weak_rebound', 'bear_defensive'):
        risk_mult = min(risk_mult, float(regime_info['risk_multiplier']))
        exp_cap = min(exp_cap, float(regime_info['exposure_cap_pct']))
        if regime_info['regime'] == 'bear_defensive':
            blocked = True
            reasons.append(regime_info['label'])
        elif regime_info['regime'] == 'weak_rebound':
            reasons.append(regime_info['label'])

    if dd_info:
        risk_mult = min(risk_mult, float(dd_info['risk_multiplier']))
        exp_cap = min(exp_cap, float(dd_info['exposure_cap_pct']))
        if dd_info['tier'] == 'paused':
            blocked = True
            reasons.append(dd_info['reason'])
        elif dd_info['tier'] == 'scaled_down' and dd_info.get('reason'):
            reasons.append(dd_info['reason'])

    if corr_info and corr_info.get('high_corr_codes'):
        if correlation_action == 'block':
            blocked = True
            risk_mult = 0.0
            reasons.append(corr_info['warning'] + '，已阻断新开')
        elif correlation_action == 'halve':
            risk_mult = min(risk_mult, 0.6)
            reasons.append(corr_info['warning'] + '，单笔风险缩至60%')
        elif correlation_action == 'warn':
            reasons.append(corr_info['warning'])

    effective_risk = 0.0 if blocked else max(fee_floor + 1.0, round(base_risk * risk_mult, 2))
    effective_risk = min(base_risk, effective_risk)
    return {
        'blocked': blocked,
        'risk_multiplier': risk_mult,
        'per_trade_risk': effective_risk,
        'max_exposure_pct': round(exp_cap, 2),
        'notes': reasons,
    }
