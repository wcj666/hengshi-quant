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


def _reconciled_entry_fee(cfg, position, plan, actual, tick):
    """Allocate fees only when fills identify the complete original opening."""
    from t_costs import nonnegative

    buy_date = plan.get('buy_date')
    initial = num(plan.get('initial_quantity'))
    code = position.get('code')
    if not buy_date or initial is None or not code:
        return None
    fills = [fill for fill in cfg.get('reconciled_trades', [])
             if fill.get('code') == str(code).zfill(6) and fill.get('side') == 'buy'
             and fill.get('date') == buy_date]
    before, notional, total_fee = 0, 0.0, 0.0
    for fill in fills:
        quantity = num(fill.get('quantity'))
        price = num(fill.get('price'))
        fee = nonnegative(fill.get('fee'))
        if quantity is None or price is None or fee is None or fill.get('quantity_before') != before:
            return None
        before += quantity
        notional += price * quantity
        total_fee += fee
    if before != initial or abs(notional / initial - actual) > tick / 2 + 1e-8:
        return None
    return total_fee * min(int(position['quantity']), initial) / initial


def breakeven_stop_estimate(cfg, position, plan, *, execution_costs=None):
    """Estimate V2 cost coverage for the remaining quantity."""
    from portfolio_risk_overlay import dynamic_fee_reserve
    from strategy_defaults import V1_DEFAULTS
    from v1_execution import estimated_breakeven_stop

    v1=cfg.get('strategy_v1',{})
    if not (isinstance(v1,dict) and v1.get('enabled') is True
            and num(v1.get('breakeven_r')) and position is not None
            and num(position.get('quantity'))):
        return None
    actual=num(plan.get('actual_entry'))
    initial_stop=num(plan.get('initial_stop_loss'))
    if actual is None or initial_stop is None or initial_stop>=actual:
        return None
    kind = position.get('type', 'stock')
    quantity = int(position['quantity'])
    tick = num(plan.get('tick_size')) or (0.001 if kind == 'etf' else 0.01)
    reserve = (dynamic_fee_reserve(kind, actual * quantity, execution_costs)
               if v1.get('dynamic_fee_reserve') is True else
               max(V1_DEFAULTS['min_fees'], num(plan.get('fee_reserve')) or 0,
                   num(v1.get('fee_reserve')) or 0, num(v1.get('min_fees')) or 0))
    return estimated_breakeven_stop(kind, actual, quantity, tick_size=tick,
                                    execution_costs=execution_costs, fee_reserve=reserve,
                                    entry_fee=_reconciled_entry_fee(cfg, position, plan, actual, tick))


def _tick_round(value: Decimal, tick: Decimal) -> float:
    return float((value / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick)


def cost_reference_levels(cfg, position):
    """Compute tick-aligned stop-loss / TP1 / TP2 anchored strictly to holding cost.

    These levels are deterministic reference prices derived from `position['cost']`
    and `cfg['risk_settings']` (stock -5% / ETF -4% / convertible -10%; TP1 +10%;
    TP2 +15% by default). They are never order instructions.
    """
    if not isinstance(position, dict):
        return None
    cost = num(position.get('cost'))
    if cost is None:
        return None
    code = str(position.get('code', '')).zfill(6)
    asset_type = position.get('type', 'stock')
    if asset_type not in ('stock', 'etf', 'convertible'):
        asset_type = 'stock'
    defaults = (cfg or {}).get('risk_settings') or {}
    fallback_stops = {'stock': 5.0, 'etf': 4.0, 'convertible': 10.0}
    stop_pct = num(defaults.get('stop_' + asset_type))
    if stop_pct is None or stop_pct >= 90.0:
        stop_pct = fallback_stops[asset_type]
    tp1_pct = num(defaults.get('tp1_pct'))
    if tp1_pct is None or tp1_pct > 500.0:
        tp1_pct = 10.0
    tp2_pct = num(defaults.get('tp2_pct'))
    if tp2_pct is None or tp2_pct <= tp1_pct or tp2_pct > 1000.0:
        tp2_pct = tp1_pct + 5.0
    tick = Decimal('0.001') if asset_type in ('etf', 'convertible') else Decimal('0.01')
    cost_dec = Decimal(str(cost))
    stop = _tick_round(cost_dec * (Decimal('1') - Decimal(str(stop_pct)) / Decimal('100')), tick)
    tp1 = _tick_round(cost_dec * (Decimal('1') + Decimal(str(tp1_pct)) / Decimal('100')), tick)
    tp2 = _tick_round(cost_dec * (Decimal('1') + Decimal(str(tp2_pct)) / Decimal('100')), tick)
    if stop >= cost:
        stop = _tick_round(cost_dec - tick, tick)
    if stop <= 0:
        return None
    if tp1 <= cost:
        tp1 = _tick_round(cost_dec + tick, tick)
    if tp2 <= tp1:
        tp2 = _tick_round(Decimal(str(tp1)) + tick, tick)
    if not (0 < stop < cost < tp1 < tp2):
        return None
    cost_rounded = round(cost, 4)
    return {
        'code': code,
        'cost': cost_rounded,
        'asset_type': asset_type,
        'stop_loss': stop,
        'take_profit_1': tp1,
        'take_profit_2': tp2,
        'stop_pct': round(stop_pct, 2),
        'tp1_pct': round(tp1_pct, 2),
        'tp2_pct': round(tp2_pct, 2),
        'tick_size': float(tick),
        'source': '按买入成本自动测算',
        'basis': f'买入成本 {cost_rounded:g}（止损 -{stop_pct:g}% / 一盈 +{tp1_pct:g}% / 二盈 +{tp2_pct:g}%）',
    }


def build_cost_auto_plan(cfg, position, *, synced_asof=None, prior_plan=None, preserve_stop_floor=False):
    """Build an exit-only trade_plans record derived from holding cost.

    Marked `auto_cost_plan=True` and `setup_verified=False` so future broker syncs
    can keep it aligned with updated cost while never bypassing V1 entry gates or
    preventing manual customization. When `preserve_stop_floor=True` and a prior
    stop exists for an ongoing holding, stop_loss is monotonic (never lowered).
    """
    levels = cost_reference_levels(cfg, position)
    if not levels:
        return None
    prior = prior_plan if isinstance(prior_plan, dict) else {}
    stop_loss = levels['stop_loss']
    tp1 = levels['take_profit_1']
    tp2 = levels['take_profit_2']
    initial_stop = levels['stop_loss']
    prior_stop = num(prior.get('stop_loss'))
    prior_init = num(prior.get('initial_stop_loss')) or prior_stop
    prior_tp1 = num(prior.get('take_profit_1'))
    prior_tp2 = num(prior.get('take_profit_2'))
    breakeven_raised = False
    breakeven_adopted = None
    stop_floor_locked = False
    if preserve_stop_floor and prior_stop is not None:
        if prior_stop > stop_loss:
            stop_loss = round(prior_stop, 4)
            stop_floor_locked = True
            if tp1 <= stop_loss:
                if prior_tp1 is not None and prior_tp1 > stop_loss:
                    tp1 = round(prior_tp1, 4)
                else:
                    tp1 = round(stop_loss * 1.05, 4)
            if tp2 <= tp1:
                if prior_tp2 is not None and prior_tp2 > tp1:
                    tp2 = round(prior_tp2, 4)
                else:
                    tp2 = round(tp1 * 1.05, 4)
        if prior_init is not None and prior_init < levels['cost']:
            initial_stop = round(prior_init, 4)
        if prior.get('breakeven_stop_raised') is True and prior_stop >= levels['cost'] and prior_stop < tp1:
            breakeven_raised = True
            breakeven_adopted = num(prior.get('breakeven_stop_adopted')) or round(prior_stop, 4)
    plan = {
        'entry_price': levels['cost'],
        'actual_entry': levels['cost'],
        'stop_loss': stop_loss,
        'take_profit_1': tp1,
        'take_profit_2': tp2,
        'initial_stop_loss': initial_stop,
        'strategy_version': '1.0',
        'legacy_exit_only': True,
        'setup_verified': False,
        'auto_cost_plan': True,
        'cost_basis': levels['cost'],
        'stop_pct': levels['stop_pct'],
        'tp1_pct': levels['tp1_pct'],
        'tp2_pct': levels['tp2_pct'],
        'tick_size': levels['tick_size'],
        'reference_kind': 'cost_auto_sync',
        'suggestion_method': levels['basis'],
    }
    if stop_floor_locked:
        plan['stop_floor_locked'] = True
    buy_date = prior.get('buy_date') or (str(synced_asof)[:10] if synced_asof else None)
    if buy_date:
        plan['buy_date'] = str(buy_date)
    init_qty = prior.get('initial_quantity') or position.get('quantity')
    if isinstance(init_qty, (int, float)) and int(init_qty) > 0:
        plan['initial_quantity'] = int(init_qty)
    if prior.get('tp1_sold_quantity') is not None:
        plan['tp1_sold_quantity'] = prior['tp1_sold_quantity']
    if breakeven_raised:
        plan['breakeven_stop_raised'] = True
        if breakeven_adopted is not None:
            plan['breakeven_stop_adopted'] = breakeven_adopted
    sector = str(prior.get('sector') or position.get('sector') or '').strip()
    if sector:
        plan['sector'] = sector
    if synced_asof:
        plan['synced_asof'] = str(synced_asof)
    return plan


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
    auto_cost = p.get('auto_cost_plan') is True
    if position is not None and num(position.get('cost')) is not None:
        base=num(position.get('cost'))
        base_label='持仓成本'
    else:
        base=num(price)
        base_label=price_label
    manual_entry=num(p.get('entry_price'))
    if manual_entry is not None:
        base=manual_entry
        base_label='买入成本（自动同步）' if auto_cost else '手工锁定参考价'
    if base is None: return None
    stop=num(p.get('stop_loss')) or (base*(1-stop_pct/100))
    first=num(p.get('take_profit_1')) or (base*(1+tp1/100))
    second=num(p.get('take_profit_2')) or (base*(1+tp2/100))
    initial_stop=num(p.get('initial_stop_loss'))
    breakeven_price = num(p.get('breakeven_stop_adopted'))
    if breakeven_price is None and p.get('breakeven_stop_raised') is True:
        # Preserve versions that recorded approval before storing the approved price.
        actual = num(p.get('actual_entry'))
        if actual is not None:
            tick = Decimal(str(num(p.get('tick_size')) or (0.001 if asset_type == 'etf' else 0.01)))
            breakeven_price = _tick_round(Decimal(str(actual)) * Decimal('1.002'), tick)
    adopted_breakeven = bool(p.get('breakeven_stop_raised') is True and breakeven_price is not None
                            and math.isclose(stop, breakeven_price, rel_tol=0, abs_tol=1e-8))
    raised_stop=bool(isinstance(v1,dict) and v1.get('enabled') and position is not None
                     and (num(p.get('tp1_sold_quantity')) is not None or adopted_breakeven)
                     and initial_stop is not None and initial_stop<base
                     and base<=stop<first<second)
    floor_locked=bool(p.get('stop_floor_locked') is True and auto_cost and position is not None
                      and stop < first < second)
    eff_stop_pct = num(p.get('stop_pct')) or stop_pct
    eff_tp1_pct = num(p.get('tp1_pct')) or tp1
    eff_tp2_pct = num(p.get('tp2_pct')) or tp2
    return {
        'code':code,'reference':round(base,4),'reference_source':base_label,
        'stop_loss':round(stop,4),'take_profit_1':round(first,4),
        'take_profit_2':round(second,4),
        'stop_source':('已锁定原止损（防摊平下移）' if floor_locked else
                       f'按成本 -{eff_stop_pct:g}% 自动测算' if auto_cost else '手动设置') if num(p.get('stop_loss')) else f'{stop_pct:g}%模拟止损',
        'tp1_source':(f'按成本 +{eff_tp1_pct:g}% 自动测算' if auto_cost else '手动设置') if num(p.get('take_profit_1')) else f'{tp1:g}%第一止盈',
        'tp2_source':(f'按成本 +{eff_tp2_pct:g}% 自动测算' if auto_cost else '手动设置') if num(p.get('take_profit_2')) else f'{tp2:g}%第二止盈',
        'manual':bool(p),'auto_cost_plan':auto_cost,
        'fixed':all(num(p.get(k)) is not None for k in ('entry_price','stop_loss','take_profit_1','take_profit_2')),
        'valid_order':bool(stop < base < first < second or raised_stop or floor_locked),
        'initial_stop_loss':round(initial_stop,4) if initial_stop is not None else round(stop,4),
        'raised_stop':raised_stop,
        'stop_floor_locked':floor_locked,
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
