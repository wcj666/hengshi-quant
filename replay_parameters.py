"""Normalize the live account rules and confirmed fee terms for replay."""
from pathlib import Path
import json

from strategy_defaults import V2_RECOMMENDED, initial_v1_rules
from strategy_v1 import enabled, strategy_prefs
from t_costs import nonnegative
from t_engine import _settings as t_parameters


ASSET_KINDS = ('stock', 'etf')


def _opt_float(raw, key, low, high, default=None):
    value = raw.get(key) if isinstance(raw, dict) else None
    if value in (None, '') or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if low <= num <= high else default


def strategy_rules(cfg):
    raw = cfg.get('strategy_v1')
    raw_dict = raw if isinstance(raw, dict) else {}
    execution = cfg.get('execution_preferences')
    trailing_mode = raw_dict.get('trailing_mode')
    if trailing_mode not in ('fixed', 'atr', 'ma10', 'ema10', 'ema20'):
        trailing_mode = 'fixed'
    corr_action = raw_dict.get('correlation_action')
    if corr_action not in ('halve', 'block', 'warn'):
        corr_action = V2_RECOMMENDED['correlation_action']
    sizing_mode = raw_dict.get('sizing_mode')
    has_pct_keys = any(raw_dict.get(k) not in (None, '') for k in ('per_trade_risk_pct', 'loss_budget_pct'))
    sizing_mode = 'percent' if (sizing_mode == 'percent' or (sizing_mode != 'fixed_yuan' and has_pct_keys)) else 'fixed_yuan'
    pullback_mode = 'vcp' if raw_dict.get('pullback_mode') == 'vcp' else 'fixed_3d'
    return {
        **strategy_prefs(cfg),
        'enabled': enabled(cfg),
        'exit_mode': 'price_first' if raw_dict.get('exit_mode') == 'price_first'
                     else 'time_first',
        'execution_mode': 'exit_only' if isinstance(execution, dict) and execution.get('mode') == 'exit_only'
                          else 'normal',
        'sizing_mode': sizing_mode,
        'per_trade_risk_pct': _opt_float(raw_dict, 'per_trade_risk_pct', 0.05, 1.5, None),
        'loss_budget_pct': _opt_float(raw_dict, 'loss_budget_pct', 0.5, 10.0, None),
        'pause_drawdown_pct': _opt_float(raw_dict, 'pause_drawdown_pct', 0.25, 10.0, None),
        'reduce_drawdown_pct': _opt_float(raw_dict, 'reduce_drawdown_pct', 0.25, 10.0, None),
        'max_per_trade_risk_yuan': _opt_float(raw_dict, 'max_per_trade_risk_yuan', 50.0, 1e8, None),
        'cppi_drawdown': raw_dict.get('cppi_drawdown') is True,
        'vol_target_pct': _opt_float(raw_dict, 'vol_target_pct', 5.0, 40.0, None),
        'progressive_exposure': raw_dict.get('progressive_exposure') is True,
        'dynamic_fee_reserve': raw_dict.get('dynamic_fee_reserve') is True,
        'pullback_mode': pullback_mode,
        'adaptive_stop_cap': raw_dict.get('adaptive_stop_cap') is True,
        'drawdown_scaling': raw_dict.get('drawdown_scaling') is True,
        'regime_sizing': raw_dict.get('regime_sizing') is True,
        'correlation_guard': raw_dict.get('correlation_guard') is True,
        'max_pair_correlation': _opt_float(raw_dict, 'max_pair_correlation', 0.5, 0.95, V2_RECOMMENDED['max_pair_correlation']),
        'correlation_action': corr_action,
        'min_close_position': _opt_float(raw_dict, 'min_close_position', 0.0, 1.0, None),
        'require_positive_rs': raw_dict.get('require_positive_rs') is True,
        'rank_by_strength': raw_dict.get('rank_by_strength') is True,
        'breakeven_r': _opt_float(raw_dict, 'breakeven_r', 0.5, 5.0, None),
        'trailing_mode': trailing_mode,
        'trailing_atr_mult': _opt_float(raw_dict, 'trailing_atr_mult', 1.0, 5.0, 2.0),
    }


def t_rules(cfg):
    raw = cfg.get('t_settings')
    return {**t_parameters(cfg), 'enabled': isinstance(raw, dict) and raw.get('enabled') is True}


def broker_terms(raw):
    cleaned = {}
    for kind in ASSET_KINDS:
        fields = raw.get(kind) if isinstance(raw, dict) else None
        if not isinstance(fields, dict):
            continue
        rate = nonnegative(fields.get('commission_per_10k'))
        minimum = nonnegative(fields.get('minimum_commission'))
        if rate is not None and rate <= 30 and minimum is not None and minimum <= 100_000:
            cleaned[kind] = {'commission_per_10k': rate, 'minimum_commission': minimum}
    return cleaned


def read_broker_terms(output):
    try:
        return broker_terms(json.loads((Path(output) / 't_ledger.json').read_text()).get('fee_model'))
    except (OSError, ValueError, AttributeError):
        return {}


def load_account_profile(output, cfg=None):
    output = Path(output)
    if cfg is None:
        try:
            cfg = json.loads((output.parent / 'config.json').read_text())
        except FileNotFoundError:
            return None
    if not isinstance(cfg, dict):
        raise ValueError('本机实盘参数文件结构无效')
    if cfg.get('account_profile') == 'example':
        try:
            account = json.loads((output / 'strategy_account.json').read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(account, dict) or account.get('initialized') is not True:
            return None
    return {
        'rules': strategy_rules(cfg),
        't_settings': t_rules(cfg),
        'costs': {'broker_terms': read_broker_terms(output)},
    }


def normalize_rules(rules):
    raw = initial_v1_rules() if rules is None else rules
    if not isinstance(raw, dict):
        raise ValueError('V1 回放规则必须是键值对象')
    return strategy_rules({'strategy_v1': raw, 'execution_preferences': {'mode': raw.get('execution_mode')}})
