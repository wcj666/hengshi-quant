"""Shared quantity, quote and cost rules for portfolio sell reviews."""
from math import ceil, floor

from quote_health import parse_provider_time
from t_costs import cash_impact, decimal, money


def unsynced_cycle_codes(cycles, positions, day):
    """Same-session T fills whose net share change is absent from the portfolio."""
    holdings = {str(row['code']).zfill(6): int(row['quantity']) for row in positions}
    mismatches = set()
    for cycle in cycles:
        if not isinstance(cycle, dict) or cycle.get('date') != str(day):
            continue
        code = str(cycle.get('code') or '').zfill(6)
        try:
            expected = int(cycle['base_quantity']) - int(cycle['quantity']) + int(cycle.get('buyback_quantity', 0))
        except (KeyError, TypeError, ValueError):
            continue
        if holdings.get(code, 0) != expected:
            mismatches.add(code)
    return mismatches


def sell_lot(kind):
    return 10 if kind == 'convertible' else 100


def sell_quantity(requested, held, available, kind, *, up=False):
    """Round partial sales to a lot while allowing one full odd-lot exit."""
    capacity = min(held, available)
    quantity = min(requested, capacity)
    if quantity >= held:
        return held
    lot = sell_lot(kind)
    rounded = (ceil if up else floor)(quantity / lot) * lot
    permitted = capacity if capacity == held else capacity // lot * lot
    return int(max(0, min(rounded, permitted)))


def sell_quote_blocker(quote):
    if quote.get('at_limit_down') is True:
        return '触及跌停，成交条件待券商核实'
    if quote.get('limit_status_verified') is not True:
        return '涨跌停状态待核验'
    return None


def current_sell_inventory(position, evidence, now, *, last_fill=None):
    stamp = parse_provider_time(evidence.get('confirmed_at'))
    quantity = evidence.get('available_quantity')
    if (stamp is None or stamp > now or stamp.astimezone(now.tzinfo).date() != now.date()
            or evidence.get('date') != now.date().isoformat()
            or evidence.get('base_quantity') != position['quantity']
            or type(quantity) is not int or not 0 <= quantity <= position['quantity']
            or last_fill is not None and stamp < last_fill):
        return None
    return stamp, quantity


def latest_fill_times(trades):
    result = {}
    for fill in trades:
        stamp = parse_provider_time(fill.get('executed_at'))
        code = str(fill.get('code')).zfill(6)
        if stamp is not None and (code not in result or stamp > result[code]):
            result[code] = stamp
    return result


def actionable_sell_quantity(requested, position, available, quote):
    if blocker := sell_quote_blocker(quote):
        return None, blocker
    if available is None:
        return None, '今日券商可卖数量未核对'
    if not available:
        return None, '券商记录可卖数量为 0'
    quantity = sell_quantity(requested, position['quantity'], available, position.get('type'))
    if not quantity:
        return None, '可卖数量不足一手且未覆盖全仓'
    return quantity, None


def review_sell_signals(cfg, signals, quotes, availability, now, *, inventory_blockers=None):
    """Attach executable quantity separately from the original exit target."""
    positions = {str(row['code']).zfill(6): row for row in cfg.get('positions', []) if row['quantity'] > 0}
    last_fills = latest_fill_times(cfg.get('reconciled_trades', []))
    reviewed = []
    for signal in signals:
        code = signal.get('code')
        shares = signal.get('shares')
        sell = signal.get('category') == 'reduce' or signal.get('trigger') == 'sell_ready'
        if not sell or code not in positions or type(shares) is not int or shares <= 0 or signal.get('blockers'):
            reviewed.append(signal)
            continue
        if blocker := (inventory_blockers or {}).get(code):
            reviewed.append({**signal, 'executable_shares': None, 'sell_execution_blocker': blocker})
            continue
        position = positions[code]
        evidence = current_sell_inventory(position, availability.get(code, {}), now, last_fill=last_fills.get(code))
        quantity, blocker = actionable_sell_quantity(shares, position, evidence[1] if evidence else None,
                                                      quotes.get(code, {}))
        reviewed.append({**signal, 'executable_shares': quantity, 'sell_execution_blocker': blocker})
    return reviewed


def estimate_sell(kind, price, quantity, reserve, model=None, samples=()):
    amount = money(decimal(price) * quantity)
    return cash_impact(kind, 'sell', amount, reserve, model, samples)


def apply_sell_costs(equity, estimated_fees, reserved_cost):
    return money(decimal(equity) - decimal(estimated_fees if estimated_fees is not None else reserved_cost))
