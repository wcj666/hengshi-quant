"""Transparent, non-executable take-profit/stop-loss reference levels.

Manual plans have absolute fixed prices. Defaults are *illustrative* levels
anchored to holding cost or a chosen reference price, NOT stop orders.
"""
from __future__ import annotations
from decimal import Decimal, ROUND_HALF_UP
import math


def num(v):
    if v is None: return None
    try:
        x=float(v)
        return x if math.isfinite(x) and x>0 else None
    except (TypeError, ValueError): return None


def config_plan(cfg, code):
    plans=cfg.get('trade_plans', {})
    p=plans.get(str(code).zfill(6)) if isinstance(plans,dict) else None
    return p if isinstance(p,dict) else {}


def breakeven_stop_price(cfg, position, plan):
    """Return only the configured, tick-rounded V2 cost-plus-fee reference."""
    v1=cfg.get('strategy_v1',{})
    if not (isinstance(v1,dict) and v1.get('enabled') is True
            and num(v1.get('breakeven_r')) and position is not None
            and num(position.get('quantity'))):
        return None
    actual=num(plan.get('actual_entry'))
    initial_stop=num(plan.get('initial_stop_loss'))
    if actual is None or initial_stop is None or initial_stop>=actual:
        return None
    tick=num(plan.get('tick_size')) or (0.001 if position.get('type')=='etf' else 0.01)
    return float(((Decimal(str(actual))*Decimal('1.002'))/Decimal(str(tick)))
                 .to_integral_value(rounding=ROUND_HALF_UP)*Decimal(str(tick)))


def make_levels(cfg, code, *, price=None, position=None, asset_type='stock', price_label='最近历史收盘价'):
    """Generate levels with explicit basis/source. Don't silently shift manual values.

    For held positions, auto levels use cost (NOT today's market price).
    For unheld stocks, auto levels use latest daily close; move on next refresh.
    """
    code=str(code).zfill(6)
    p=config_plan(cfg, code)
    if p.get('stop_only') is True:
        stop=num(p.get('stop_loss'))
        if not position or not num(position.get('quantity')) or stop is None:
            return None
        initial_stop=num(p.get('initial_stop_loss')) or stop
        return {
            'code':code,'reference':None,'reference_source':'无建仓参考',
            'stop_loss':stop,'take_profit_1':None,'take_profit_2':None,
            'stop_source':'手动设置','tp1_source':'未设置','tp2_source':'未设置',
            'manual':True,'fixed':False,'valid_order':True,'stop_only':True,
            'initial_stop_loss':initial_stop,'raised_stop':stop>initial_stop,
            'current_price':num(price),
            'disclaimer':'仅为提醒价位；跳空、停牌和涨跌停可能无法按价成交。',
        }
    # V1 only budgets against a complete, explicitly fixed plan. In particular,
    # a legacy holding's cost less a percentage is not its structural stop.
    v1=cfg.get('strategy_v1',{})
    if isinstance(v1,dict) and v1.get('enabled'):
        fixed={k:num(p.get(k)) for k in ('entry_price','stop_loss','take_profit_1','take_profit_2')}
        if any(value is None for value in fixed.values()):return None
    defaults=cfg.get('risk_settings',{})
    stop_pct=float(defaults.get('stop_'+asset_type,5.0))
    tp1=float(defaults.get('tp1_pct',10.0))
    tp2=float(defaults.get('tp2_pct',15.0))
    if position is not None and num(position.get('cost')) is not None:
        base=num(position.get('cost'))
        base_label='持仓成本'
    else:
        base=num(price)
        base_label=price_label
    manual_entry=num(p.get('entry_price'))
    if manual_entry is not None:
        base=manual_entry
        base_label='手工锁定参考价'
    if base is None: return None
    stop=num(p.get('stop_loss')) or (base*(1-stop_pct/100))
    first=num(p.get('take_profit_1')) or (base*(1+tp1/100))
    second=num(p.get('take_profit_2')) or (base*(1+tp2/100))
    initial_stop=num(p.get('initial_stop_loss'))
    breakeven_price=breakeven_stop_price(cfg,position,p)
    adopted_breakeven=bool(p.get('breakeven_stop_raised') is True and breakeven_price is not None
                          and math.isclose(stop,breakeven_price,rel_tol=0,abs_tol=1e-8))
    raised_stop=bool(isinstance(v1,dict) and v1.get('enabled') and position is not None
                     and (num(p.get('tp1_sold_quantity')) is not None or adopted_breakeven)
                     and initial_stop is not None and initial_stop<base
                     and base<=stop<first<second)
    return {
        'code':code,'reference':round(base,4),'reference_source':base_label,
        'stop_loss':round(stop,4),'take_profit_1':round(first,4),
        'take_profit_2':round(second,4),
        'stop_source':'手动设置' if num(p.get('stop_loss')) else f'{stop_pct:g}%模拟止损',
        'tp1_source':'手动设置' if num(p.get('take_profit_1')) else f'{tp1:g}%第一止盈',
        'tp2_source':'手动设置' if num(p.get('take_profit_2')) else f'{tp2:g}%第二止盈',
        'manual':bool(p),'fixed':all(num(p.get(k)) is not None for k in ('entry_price','stop_loss','take_profit_1','take_profit_2')),
        'valid_order':bool(stop < base < first < second or raised_stop),
        'initial_stop_loss':round(initial_stop,4) if initial_stop is not None else round(stop,4),
        'raised_stop':raised_stop,
        'current_price':round(float(price),4) if num(price) else None,
        'disclaimer':'仅为参考价位，不是委托单；跳空、停牌和涨跌停可能无法按价成交。',
    }


def validate_plan(values,allow_raised_stop=False):
    """Validate a complete fixed plan. Partial values intentionally disallowed."""
    keys=('entry_price','stop_loss','take_profit_1','take_profit_2')
    parsed={k:num(values.get(k)) for k in keys}
    if any(v is None or v>1000000 for v in parsed.values()):
        raise ValueError('参考价、止损价、两级止盈价都要填写大于0且有效的数字')
    x=parsed
    ordered=x['stop_loss'] < x['entry_price'] < x['take_profit_1'] < x['take_profit_2']
    raised=bool(allow_raised_stop and x['entry_price']<=x['stop_loss']<x['take_profit_1']<x['take_profit_2'])
    if not (ordered or raised):
        raise ValueError('价格顺序必须为：止损 < 建仓参考 < 止盈一 < 止盈二')
    return {k:round(v,4) for k,v in parsed.items()}
