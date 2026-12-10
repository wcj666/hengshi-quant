"""Shared initialization parameters for V1 research and simulations."""

import math

V1_VERSION = '1.0'
V1_EXIT_MODE = 'price_first'
MAX_CONFIGURED_EXPOSURE_PCT = 80.0
FIXED_STOP_PCT = 0.06
WEAK_REBOUND_RISK_MULTIPLIER = 0.60
CORRELATED_RISK_MULTIPLIER = 0.60
PAUSE_BUDGET_FRACTION = 0.50
REDUCE_BUDGET_FRACTION = 0.80
V1_DEFAULTS = {
    'per_trade_risk': 150.0,
    'min_fees': 20.0,
    'max_position_pct': 15.0,
    'max_sector_pct': 30.0,
    'max_exposure_pct': 60.0,
    'max_positions': 4,
    'max_daily_opens': 1,
    'loss_budget': 1000.0,
    'pause_drawdown': 500.0,
    'reduce_drawdown': 800.0,
    'min_reward_risk': 1.5,
}

T_DEFAULTS = {
    'enabled': True,
    'mode': 'sell_first',
    'fee_reserve': V1_DEFAULTS['min_fees'],
    'max_fraction': 1 / 3,
    'max_cycles_per_code': 1,
    'last_open_time': '14:45',
    'stock_deviation_pct': .8,
    'etf_deviation_pct': .4,
}

SIMULATED_COSTS = {
    'commission_rate': .0005,
    'minimum_commission': 5.0,
    'stock_sell_stamp_rate': .0005,
    'stock_transfer_rate': .00001,
    'slippage_rate': .0005,
}
# The simulated order book and the minute replay apply this rate to different data.
SIM_PARTICIPATION = .10

BACKTEST_ENGINE_FILES = (
    'v1_backtest.py', 'v1_backtest_data.py', 'v1_backtest_report.py', 'backtest_analytics.py',
    'strategy_setup.py', 'strategy_v1.py', 'strategy_defaults.py', 'risk_engine.py',
    'trade_levels.py', 'quote_health.py', 'pnl_engine.py', 'v1_execution.py', 't_costs.py', 'replay_parameters.py',
    'price_review.py', 'portfolio_risk_overlay.py',
)


def initial_v1_rules():
    """Create a new price-first ruleset without an invented account start time."""
    return {
        'enabled': True,
        'version': V1_VERSION,
        'exit_mode': V1_EXIT_MODE,
        **V1_DEFAULTS,
        'fee_reserve': V1_DEFAULTS['min_fees'],
        'account_risk_budget': V1_DEFAULTS['loss_budget'],
    }


_V2_LOSS_BUDGET_PCT = 5.0
V2_RECOMMENDED = {
    'sizing_mode': 'percent',
    'per_trade_risk_pct': 0.75,
    'loss_budget_pct': _V2_LOSS_BUDGET_PCT,
    'pause_drawdown_pct': _V2_LOSS_BUDGET_PCT * PAUSE_BUDGET_FRACTION,
    'reduce_drawdown_pct': _V2_LOSS_BUDGET_PCT * REDUCE_BUDGET_FRACTION,
    'max_per_trade_risk_yuan': None,
    'vol_target_pct': 15.0,
    'cppi_drawdown': True,
    'drawdown_scaling': False,
    'regime_sizing': True,
    'correlation_guard': True,
    'max_pair_correlation': 0.75,
    'correlation_action': 'halve',  # Legacy setting name, remains a 60% risk multiplier.
    'progressive_exposure': True,
    'dynamic_fee_reserve': True,
    'pullback_mode': 'vcp',
    'adaptive_stop_cap': True,
    'min_close_position': 0.6,
    'require_positive_rs': True,
    'rank_by_strength': True,
    'breakeven_r': 1.2,
    'trailing_mode': 'ema10',
    'trailing_atr_mult': 2.0,
}

T_V2_RECOMMENDED = {
    'adaptive_atr': True,
    'strong_trend_guard': True,
}


def default_risk_percentages(loss_budget_pct=None):
    """Defaults for missing percent settings, with drawdown lines tied to the budget."""
    budget = loss_budget_pct if loss_budget_pct is not None else V2_RECOMMENDED['loss_budget_pct']
    return {
        'per_trade_risk_pct': V2_RECOMMENDED['per_trade_risk_pct'],
        'loss_budget_pct': budget,
        'pause_drawdown_pct': round(budget * PAUSE_BUDGET_FRACTION, 4),
        'reduce_drawdown_pct': round(budget * REDUCE_BUDGET_FRACTION, 4),
    }


def initial_stop_limits(entry, atr14=None, *, adaptive=False):
    """Return the minimum price distance and maximum fraction of Ecap."""
    if not adaptive:
        return 0.0, FIXED_STOP_PCT
    if not entry or not atr14 or not math.isfinite(atr14) or atr14 <= 0:
        return None
    return 0.8 * atr14, min(0.08, max(0.03, 2.5 * atr14 / entry))


def initial_v2_rules():
    """Create the recommended V2 dynamic percent-risk ruleset."""
    return {
        **initial_v1_rules(),
        **V2_RECOMMENDED,
    }


def initial_t_v2_settings():
    """Create the recommended V2 intraday T-trading settings."""
    return {
        **T_DEFAULTS,
        **T_V2_RECOMMENDED,
    }


def v2_setup_kwargs(cfg):
    """Extract optional V2 build_setup keyword arguments from config (defaults preserve V1 behavior)."""
    raw = (cfg or {}).get('strategy_v1')
    if not isinstance(raw, dict):
        return {}
    out = {}
    if raw.get('pullback_mode') in ('fixed_3d', 'vcp'):
        out['pullback_mode'] = raw['pullback_mode']
    if raw.get('adaptive_stop_cap') is True:
        out['adaptive_stop_cap'] = True
    if raw.get('min_close_position') not in (None, ''):
        try:
            out['min_close_position'] = float(raw['min_close_position'])
        except (TypeError, ValueError):
            pass
    if raw.get('require_positive_rs') is True:
        out['require_positive_rs'] = True
    return out
