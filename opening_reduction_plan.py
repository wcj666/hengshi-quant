"""Size a two-ETF reduction against a whole-account exposure target."""

from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from itertools import product


LOT = 100
ZERO = Decimal(0)


def _decimal(raw, label):
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f'{label}无效') from None
    if not value.is_finite() or value < ZERO:
        raise ValueError(f'{label}无效')
    return value


def _quantity(raw, label):
    value = _decimal(raw, label)
    if value != value.to_integral_value():
        raise ValueError(f'{label}须为整数')
    return int(value)


def _daily_change_pct(price, raw_previous):
    try:
        previous = _decimal(raw_previous, '昨收价')
    except ValueError:
        return None
    return float((price / previous - 1) * 100) if previous else None


def _code(raw):
    code = str(raw).zfill(6)
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        raise ValueError('证券代码无效')
    return code


def _rounded_quantity(quantity, capacity, *, up=False):
    if quantity >= capacity:
        return capacity
    method = ROUND_CEILING if up else ROUND_FLOOR
    lots = (quantity / LOT).to_integral_value(rounding=method)
    return min(capacity, int(lots) * LOT)


def _ideal_values(rows, needed):
    """Reduce by the same proportion, reallocating if sellable capacity binds."""
    ideal = {row['code']: ZERO for row in rows}
    active = [row for row in rows if row['capacity']]
    while active:
        fraction = needed / sum(row['market_value'] for row in active)
        capped = [row for row in active if row['market_value'] * fraction >= row['capacity_value']]
        if not capped:
            for row in active:
                ideal[row['code']] = row['market_value'] * fraction
            break
        for row in capped:
            ideal[row['code']] = row['capacity_value']
            needed -= row['capacity_value']
            active.remove(row)
    return ideal


def _rounded_plan(rows, needed):
    ideal = _ideal_values(rows, needed)
    options = []
    for row in rows:
        if row['capacity']:
            quantity = ideal[row['code']] / row['price']
            options.append((_rounded_quantity(quantity, row['capacity']),
                            _rounded_quantity(quantity, row['capacity'], up=True)))
        else:
            options.append((0, 0))

    def values(quantities):
        return [quantity * row['price'] for quantity, row in zip(quantities, rows)]

    candidates = set(product(*options))
    base = [lower for lower, _ in options]
    shortfall = max(ZERO, needed - sum(values(base)))
    # Also consider covering the remaining amount in just one smaller lot size.
    for index, row in enumerate(rows):
        if row['capacity']:
            candidate = base.copy()
            candidate[index] = _rounded_quantity(
                base[index] + shortfall / row['price'], row['capacity'], up=True)
            candidates.add(tuple(candidate))

    def score(quantities):
        gross = values(quantities)
        return (sum(gross) - needed,
                sum(abs(value - ideal[row['code']]) for row, value in zip(rows, gross)),
                quantities)

    return min((q for q in candidates if sum(values(q)) >= needed), key=score)


def build_plan(plan, cfg, quotes, sellable, *, fee_model=None):
    """Return a pre-fee plan, with optional post-fee exposure estimate when fee_model is supplied."""
    target_pct = _decimal(plan['target_pct'], '目标仓位')
    if not ZERO < target_pct <= 100:
        raise ValueError('目标仓位须大于0%且不超过100%')
    codes = tuple(_code(code) for code in plan['codes'])
    if len(codes) != 2 or len(set(codes)) != 2:
        raise ValueError('减仓计划须选择两只不同标的')
    holdings = {}
    for position in cfg['positions']:
        code = _code(position['code'])
        quantity = _quantity(position['quantity'], f'{code}持仓量')
        if not quantity:
            continue
        if code in holdings:
            raise ValueError(f'{code}持仓重复')
        price = _decimal(quotes.get(code, {}).get('price'), f'{code}盘中价格')
        if price <= ZERO:
            raise ValueError(f'{code}盘中价格无效')
        holdings[code] = dict(code=code, name=position.get('name') or code, quantity=quantity,
                              price=price, market_value=quantity * price)

    market_value = sum(row['market_value'] for row in holdings.values())
    cash = _decimal(cfg['cash'], '可用资金')
    frozen_cash = _decimal(cfg.get('frozen_cash', 0), '冻结资金')
    equity = market_value + cash + frozen_cash
    if equity <= ZERO:
        raise ValueError('账户估值须大于零')

    rows = []
    for code in codes:
        if code not in holdings:
            rows.append(dict(code=code, name=code, quantity=0, price=ZERO, market_value=ZERO,
                             available=0, capacity=0, capacity_value=ZERO, daily_change_pct=None))
            continue
        row = holdings[code].copy()
        available = _quantity(sellable.get(code), f'{code}券商可卖量')
        if available > row['quantity']:
            raise ValueError(f'{code}可卖量超过持仓量')
        capacity = available if available == row['quantity'] else available // LOT * LOT
        row.update(available=available, capacity=capacity, capacity_value=capacity * row['price'],
                   daily_change_pct=_daily_change_pct(row['price'], quotes[code].get('previous_close')))
        rows.append(row)

    needed = max(ZERO, market_value - equity * target_pct / 100)
    capacity = sum(row['capacity_value'] for row in rows)
    if not needed:
        quantities = (0, 0)
        reason = '总仓位已达到目标，无需按这份计划减仓。'
    elif capacity < needed:
        quantities = tuple(row['capacity'] for row in rows)
        reason = '券商可卖量不足。以下是可减上限，执行后仍高于目标仓位。'
    else:
        quantities = _rounded_plan(rows, needed)
        reason = None

    legs = [dict(code=row['code'], name=row['name'], quantity=quantity, price=float(row['price']),
                 available=row['available'], market_value=float(row['market_value']),
                 proceeds=float(quantity * row['price']), daily_change_pct=row['daily_change_pct'])
            for row, quantity in zip(rows, quantities)]
    legs.sort(key=lambda leg: (not leg['quantity'], -leg['market_value'], leg['daily_change_pct'] is None,
                               leg['daily_change_pct'] or 0, leg['code']))
    first, second = legs
    if reason is None:
        if not second['quantity']:
            reason = f"按可卖量和交易单位测算，本次先减{first['name']}即可接近目标。"
        elif first['market_value'] != second['market_value']:
            reason = f"按两只ETF当前市值比例和可卖量分配，先减市值较高的{first['name']}。"
        elif None not in (first['daily_change_pct'], second['daily_change_pct']) and first['daily_change_pct'] != second['daily_change_pct']:
            reason = f"两只ETF当前市值相同，先减当日走势较弱的{first['name']}。"
        else:
            reason = f"两只ETF当前市值相同，先复核{first['name']}的减仓量。"
    gross = sum(quantity * row['price'] for row, quantity in zip(rows, quantities))
    estimated_fees = None
    after_pct_net = None
    if fee_model:
        from t_costs import estimate_leg
        leg_fees = []
        all_known = True
        for leg in legs:
            if not leg['quantity']:
                continue
            fee, _ = estimate_leg('etf', 'sell', leg['proceeds'], fee_model, ())
            if fee is None:
                all_known = False
                break
            leg_fees.append(Decimal(str(fee)))
        if all_known:
            total_fee = sum(leg_fees, ZERO)
            estimated_fees = float(total_fee)
            net_equity = equity - total_fee
            if net_equity > ZERO:
                after_pct_net = float((market_value - gross) / net_equity * 100)
    return dict(legs=legs, equity=float(equity), target_pct=float(target_pct),
                after_pct=float((market_value - gross) / equity * 100),
                after_pct_net=after_pct_net, estimated_fees=estimated_fees,
                current_pct=float(market_value / equity * 100), target_reached=gross >= needed, reason=reason)
