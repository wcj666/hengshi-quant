"""Build a concrete, read-only after-close portfolio review.

This module turns the fixed V1 limits into a review plan. It does not submit
orders and it does not change the account ledger. A plan is actionable only
when the broker snapshot and every holding quote are complete and current.
"""
from __future__ import annotations

from datetime import datetime
from math import isfinite

from sell_execution import apply_sell_costs, estimate_sell, sell_quantity
from strategy_setup import TRAILING_MODES, exit_review
from strategy_v1 import strategy_prefs
from trade_levels import config_plan, make_levels
from t_costs import money


EXIT_LABELS = {"stop": "固定止损", "trailing_ema10": "EMA10 跟踪止盈",
               "trailing_ema20": "EMA20 跟踪止盈", "trailing_ma10": "MA10 跟踪止盈",
               "trailing_atr": "ATR 跟踪止盈", "take_profit_2": "固定第二止盈", "take_profit_1": "固定第一止盈"}

def _number(value, default=None):
    if isinstance(value, bool):
        return default
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return value if isfinite(value) else default


def _quote_map(quotes):
    result = {}
    for code, quote in (quotes or {}).items():
        code = str(code).zfill(6)
        if isinstance(quote, (list, tuple)):
            quote = {
                "price": quote[0] if len(quote) > 0 else None,
                "name": quote[1] if len(quote) > 1 else "",
                "previous_close": quote[2] if len(quote) > 2 else None,
                "source_timestamp": quote[3] if len(quote) > 3 else None,
            }
        result[code] = quote if isinstance(quote, dict) else {}
    return result


def _label(*values):
    return next((value.strip() for value in values if isinstance(value, str) and value.strip()), None)


def _position_rows(config, snapshot, quotes):
    holdings = {str(position["code"]).zfill(6): position for position in config.get("positions", [])}
    rows = []
    for raw in (snapshot or {}).get("positions", []):
        code = str(raw.get("code", "")).zfill(6)
        quote = quotes.get(code, {})
        price = _number(quote.get("price"))
        previous = _number(quote.get("previous_close"))
        price = price if price is not None and price > 0 else None
        previous = previous if previous is not None and previous > 0 else None
        quantity = int(_number(raw.get("quantity"), 0) or 0)
        available = _number(raw.get("available_quantity"))
        sellable_verified = available is not None and 0 <= available <= quantity and available.is_integer()
        plan = config_plan(config, code)
        holding = holdings.get(code, {})
        value = money(quantity * price) if price is not None else None
        daily_pct = money((price / previous - 1) * 100) if price and previous else None
        rows.append({
            "code": code,
            "name": raw.get("name", quote.get("name", code)),
            "type": raw.get("type", "stock"),
            "quantity": quantity,
            "sellable": int(available) if sellable_verified else 0,
            "sellable_verified": sellable_verified,
            "sector": _label(plan.get("sector"), holding.get("sector")),
            "theme": _label(plan.get("theme"), holding.get("theme")),
            "cost": _number(raw.get("cost")),
            "price": price,
            "previous_close": previous,
            "daily_pct": daily_pct,
            "value": value,
            "source_timestamp": quote.get("source_timestamp"),
        })
    return rows


def _fixed_exit(config, row, can_plan, clock, history=None, trading_dates=None):
    code = row["code"]
    plan = config_plan(config, code)
    levels = make_levels(config, code, price=row["price"], position=row, asset_type=row["type"])
    if not levels or not (levels["fixed"] or levels.get("stop_only")) or not levels["valid_order"]:
        return {"status": "固定退出计划待补"}
    waiting = "固定止损未触发" if levels.get("stop_only") else "固定退出条件未触发"
    result = {"status": waiting if can_plan else "收盘行情待核验",
              "stop_loss": levels["stop_loss"], "take_profit_1": levels["take_profit_1"],
              "take_profit_2": levels["take_profit_2"]}
    if can_plan:
        try:
            review = exit_review(config, row, plan, row["price"], history=history,
                                 trading_dates=trading_dates, now=clock)
        except (ValueError, TypeError, OverflowError):
            return {"status": "固定退出计划需复核"}
        result["stop_loss"] = review["stop_loss"]
        result["trailing_mode"] = review["trailing_mode"]
        result["trailing_level"] = review["trailing_level"]
        if review["trailing_active"] and review["trailing_level"] is None:
            result["status"] = "跟踪止盈依据待核验"
        if review["trailing_mode"] in TRAILING_MODES:
            result["take_profit_2"] = None
        if review["trigger"] in EXIT_LABELS:
            result.update(status=EXIT_LABELS[review["trigger"]] + "已触发", trigger=review["trigger"],
                          quantity=review["quantity"], reason=review["reason"])
    return result


def _sellable(row, requested, *, available=None, up=False):
    return sell_quantity(requested, row["quantity"], row["sellable"] if available is None else available,
                         row.get("type", row.get("kind")), up=up)


def _exposure_summary(rows, equity, planned, group, equity_after):
    totals = {}
    for row in rows:
        name = row[group]
        if not name:
            continue
        item = totals.setdefault(name, {"value": 0, "value_after_all": 0, "codes": []})
        item["codes"].append(row["code"])
        item["value"] += row["value"]
        item["value_after_all"] += (row["quantity"] - planned.get(row["code"], 0)) * row["price"]
    for item in totals.values():
        for key in ("value", "value_after_all"):
            denominator = equity if key == "value" else equity_after
            item[key.replace("value", "pct", 1)] = money(item[key] / denominator * 100) if denominator > 0 else None
            item[key] = money(item[key])
        item.update(value_after_available=item["value_after_all"], pct_after_available=item["pct_after_all"])
    return dict(sorted(totals.items(), key=lambda item: (-item[1]["value"], item[0])))


def reduction_draft(rows, equity, settings):
    """Size a risk-rule draft before imposing the final sellable-quantity cap."""
    max_position_pct = settings["max_position_pct"]
    max_exposure_pct = settings["max_exposure_pct"]
    max_sector_pct = settings["max_sector_pct"]
    max_positions = settings["max_positions"]
    requested_by_code = {}
    reasons_by_code = {}

    def add_sell(row, quantity, reason):
        requested = min(row["quantity"], quantity)
        requested_by_code[row["code"]] = max(requested_by_code.get(row["code"], 0), requested)
        reasons_by_code.setdefault(row["code"], []).append(reason)

    def planned(row):
        return requested_by_code.get(row["code"], 0)

    def remaining_value(row):
        return (row["quantity"] - planned(row)) * row["price"]

    def exposure_rows(members):
        return sum(remaining_value(row) for row in members)

    def relief(row, quantity, needed=None):
        value = quantity * row["price"]
        applied = value if needed is None else min(value, needed)
        totals = [exposure_rows([item for item in rows if item[key] == row[key]])
                  for key in ("sector", "theme") if row[key]]
        # Reduction in squared concentration at the same account valuation.
        # When sector and theme overlap, the larger effect counts once.
        largest = max(totals, default=remaining_value(row))
        return applied * (2 * largest - applied), applied, -value, row["code"]

    def reduce_exposure(members, limit, reason):
        while (excess := exposure_rows(members) - limit) > 1e-8:
            options = []
            for row in members:
                remaining = row["quantity"] - planned(row)
                if remaining <= 0:
                    continue
                total = planned(row) + excess / row["price"]
                desired = _sellable(row, total, available=row["quantity"], up=True) - planned(row)
                available = max(0, _sellable(row, total, up=True) - planned(row))
                options.append((row, available or desired, bool(available)))
            if not options:
                break
            row, quantity, _ = max(options, key=lambda item: (item[2], *relief(item[0], item[1], excess)))
            add_sell(row, planned(row) + quantity, reason)

    triggered = [row for row in rows if row.get("fixed_exit", {}).get("trigger")]
    priority = tuple(EXIT_LABELS)
    for row in sorted(triggered, key=lambda item: priority.index(item["fixed_exit"]["trigger"])):
        fixed = row["fixed_exit"]
        quantity = _sellable(row, fixed["quantity"], available=row["quantity"])
        if quantity:
            add_sell(row, quantity, fixed["reason"])

    active = [row for row in rows if planned(row) < row["quantity"]]
    for _ in range(max(0, len(active) - max_positions)):
        row = max(active, key=lambda item: (
            _sellable(item, item["quantity"]) == item["quantity"],
            *relief(item, item["quantity"] - planned(item)),
        ))
        active.remove(row)
        add_sell(row, row["quantity"], f"持仓数超过{max_positions:g}只，优先减少集中敞口")

    position_cap = equity * max_position_pct / 100
    for row in sorted(rows, key=remaining_value, reverse=True):
        excess = remaining_value(row) - position_cap
        if excess > 1e-8:
            add_sell(row, _sellable(row, planned(row) + excess / row["price"],
                                    available=row["quantity"], up=True),
                     f"单只市值超过{max_position_pct:g}%上限，降至约¥{position_cap:,.2f}以内")

    sectors = sorted({row["sector"] for row in rows if row["sector"]})
    for sector in sectors:
        reduce_exposure([row for row in rows if row["sector"] == sector], equity * max_sector_pct / 100,
                        f"{sector}行业敞口超过{max_sector_pct:g}%上限")
    reduce_exposure(rows, equity * max_exposure_pct / 100,
                    f"组合仓位超过{max_exposure_pct:g}%上限，优先减少集中敞口")

    return requested_by_code, reasons_by_code


def sale_impacts(rows, quantities, reserve, fee_model, fee_samples):
    return {row["code"]: estimate_sell(row.get("type", row.get("kind")), row["price"],
             quantities[row["code"]], reserve, fee_model, fee_samples)
            for row in rows if quantities.get(row["code"])}


def draft_after_costs(rows, equity, settings, fee_model, fee_samples):
    """Use actual draft legs to size the minimum extra lots needed after costs."""
    budget_equity = equity
    draft, reasons = reduction_draft(rows, budget_equity, settings)
    while draft:
        impacts = sale_impacts(rows, draft, settings["fee_reserve"], fee_model, fee_samples)
        fees = [leg["estimated_fee"] for leg in impacts.values()]
        estimated = sum(fees) if all(fee is not None for fee in fees) else None
        adjusted = apply_sell_costs(equity, estimated, sum(leg["reserved_cost"] for leg in impacts.values()))
        # Avoid oscillation if a bigger order stops matching a historical fee sample.
        # Expand the plan only when its own fee basis makes the proposed exposure too high.
        if adjusted >= budget_equity or adjusted <= 0:
            break
        revised, revised_reasons = reduction_draft(rows, adjusted, settings)
        if revised == draft:
            break
        draft, reasons, budget_equity = revised, revised_reasons, adjusted
    return draft, reasons


def build_close_review(config, snapshot, quotes, candidates=None, *, asof=None,
                       data_verified=False, quote_errors=None, fee_model=None, fee_samples=None,
                       histories=None, trading_dates=None, review_clock=None):
    """Plan fixed exits first, then reduce concentrated and excess exposure."""
    settings = strategy_prefs(config)
    max_exposure_pct = settings["max_exposure_pct"]
    max_sector_pct = settings["max_sector_pct"]
    per_trade_risk = settings["per_trade_risk"]
    fee_reserve = settings["fee_reserve"]
    snapshot = snapshot or {}
    quotes = _quote_map(quotes)
    rows = _position_rows(config, snapshot, quotes)
    cash = _number(snapshot.get("available_cash"))
    frozen_cash = _number(snapshot.get('frozen_cash', config.get('frozen_cash', 0)))
    total_cash = money(cash + frozen_cash) if cash is not None and frozen_cash is not None else None
    withdrawable_cash = _number(snapshot.get("withdrawable_cash"))
    if cash is None or withdrawable_cash is None or not 0 <= withdrawable_cash <= cash:
        withdrawable_cash = None
    complete = bool(snapshot and cash is not None and cash >= 0
        and frozen_cash is not None and frozen_cash >= 0 and all(
        row["quantity"] > 0 and row["price"] is not None and row["previous_close"] is not None
        and row["source_timestamp"] for row in rows
    ))
    errors = list(quote_errors or [])
    if not complete:
        errors.append("账户快照或完整持仓行情缺失")

    market_value = money(sum(row["value"] or 0 for row in rows)) if complete else None
    equity = money(total_cash + market_value) if complete else None
    can_plan = bool(complete and data_verified and equity > 0)
    try:
        clock = datetime.fromisoformat((asof or snapshot.get("asof") or "").replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        clock = None
    target_reserve = money(max(equity * (1 - max_exposure_pct / 100.0),
                               fee_reserve + 2 * per_trade_risk)) if can_plan else None
    current_exposure_pct = money(market_value / equity * 100) if equity else None
    sell_plan = []
    positions = {}
    for row in rows:
        row["fixed_exit"] = _fixed_exit(config, row, can_plan, review_clock or clock,
                                       (histories or {}).get(row["code"]), trading_dates)
        row["next_session_sellable"] = row["quantity"] if can_plan else None
        # The closing snapshot's same-day availability is only a historical
        # reference. The next-session plan assumes regular settlement.
        position = {**row, "sellable": row["next_session_sellable"]}
        positions[row["code"]] = position
    requested_by_code, reasons_by_code = (
        draft_after_costs(positions.values(), equity, settings, fee_model, fee_samples) if can_plan else ({}, {})
    )

    planned_quantities = {}
    for code, required in requested_by_code.items():
        row = positions[code]
        quantity = _sellable(row, required)
        if not quantity:
            continue
        planned_quantities[code] = quantity
        reasons = "；".join(dict.fromkeys(reasons_by_code[code]))
        fields = {"code": code, "name": row["name"], "price": row["price"],
                  "sector": row["sector"], "theme": row["theme"],
                  "trigger": row["fixed_exit"].get("trigger"), "source_timestamp": row["source_timestamp"]}
        sell_plan.append({**fields, "quantity": quantity, "value": money(quantity * row["price"]),
                          "exposure_reduction_pct": money(quantity * row["price"] / equity * 100),
                          "reason": reasons})

    def cost_summary(quantities):
        legs = sale_impacts(positions.values(), quantities, fee_reserve, fee_model, fee_samples)
        known = all(leg['estimated_fee'] is not None for leg in legs.values())
        return {'legs': legs,
                'conservative_proceeds': money(sum(leg['conservative_cash_delta'] for leg in legs.values())),
                'estimated_proceeds': money(sum(leg['estimated_cash_delta'] for leg in legs.values())) if known else None,
                'estimated_fees': money(sum(leg['estimated_fee'] for leg in legs.values())) if known else None,
                'safety_reserve': money(sum(leg['safety_reserve'] for leg in legs.values())),
                'reserved_cost': money(sum(leg['reserved_cost'] for leg in legs.values()))}

    costs = cost_summary(planned_quantities) if can_plan else {}
    for plan in sell_plan:
        leg = costs['legs'][plan['code']]
        plan.update(estimated_fee=leg['estimated_fee'], fee_basis=leg['fee_basis'],
                    safety_reserve=leg['safety_reserve'], reserved_cost=leg['reserved_cost'],
                    estimated_net_proceeds=leg['estimated_cash_delta'],
                    conservative_net_proceeds=leg['conservative_cash_delta'])
    proceeds = costs.get('conservative_proceeds')
    cash_after_sales = money(cash + proceeds) if can_plan else None
    excess_after_sales = money(max(0.0, cash_after_sales - target_reserve)) if cash_after_sales is not None else None
    buy_plan = []
    for candidate in candidates or []:
        code = str(candidate.get("code", "")).zfill(6)
        entry = _number(candidate.get("entry_price"))
        stop = _number(candidate.get("stop_loss"))
        if not code or entry is None or stop is None or entry <= stop:
            continue
        risk_per_share = entry - stop
        buy_plan.append({
            "code": code,
            "name": candidate.get("name", code),
            "quantity": 0,
            "trigger_price": _number(candidate.get("trigger_price")),
            "entry_price": entry,
            "stop_loss": stop,
            "take_profit_1": _number(candidate.get("take_profit_1")),
            "take_profit_2": _number(candidate.get("take_profit_2")),
            "risk_per_share": money(risk_per_share),
            "reason": "研究候选，买入股数等待盘中V1核验",
            "approved": False,
        })

    execution_status = "可生成次日计划" if can_plan else "仅供复盘，暂不可执行"
    equity_after = apply_sell_costs(equity, costs['estimated_fees'], costs['reserved_cost']) if can_plan else None
    sectors = _exposure_summary(rows, equity, planned_quantities, "sector", equity_after) if can_plan else {}
    themes = _exposure_summary(rows, equity, planned_quantities, "theme", equity_after) if can_plan else {}
    return {
        "generated_at": asof,
        "source": "腾讯公开行情与最近已核验账户快照",
        "data_verified": can_plan,
        "execution_status": execution_status,
        "errors": errors,
        "account_asof": snapshot.get("asof"),
        "equity": equity,
        "cash": cash,
        "frozen_cash": frozen_cash,
        "total_cash": total_cash,
        "market_value": market_value,
        "current_exposure_pct": current_exposure_pct,
        "position_count": len(rows),
        "sector_exposure": sectors,
        "theme_exposure": themes,
        "unclassified_codes": [row["code"] for row in rows if not row["sector"]],
        "max_sector_pct": max_sector_pct,
        "cash_policy": {
            "broker_available_cash": cash,
            "broker_withdrawable_cash": withdrawable_cash,
            "broker_frozen_cash": frozen_cash,
            "broker_total_cash": total_cash,
            "estimated_proceeds_sellable": proceeds,
            "estimated_proceeds_all": proceeds,
            "net_proceeds_estimate": costs.get('estimated_proceeds'),
            "net_proceeds_all_estimate": costs.get('estimated_proceeds'),
            "estimated_fees": costs.get('estimated_fees'),
            "safety_reserve": costs.get('safety_reserve'),
            "reserved_cost": costs.get('reserved_cost'),
            "all_estimated_fees": costs.get('estimated_fees'),
            "all_safety_reserve": costs.get('safety_reserve'),
            "all_reserved_cost": costs.get('reserved_cost'),
            "cash_after_sales_estimate": money(cash + costs['estimated_proceeds']) if costs.get('estimated_proceeds') is not None else None,
            "minimum_reserve": target_reserve,
            "cash_after_planned_sales": cash_after_sales,
            "available_for_new_buys": 0.0 if can_plan else None,
            "cash_after_all_planned_sales": cash_after_sales,
            "available_after_all_planned_sales": excess_after_sales,
            "formula": f"至少保留总资产的{100 - max_exposure_pct:g}%，并覆盖两笔单笔风险和费用预留",
        },
        "positions": rows,
        "sell_plan": sell_plan,
        "pending_sell_plan": [],
        "buy_plan": buy_plan,
        "notes": [
            "下一交易日预计可卖按收盘持仓数量计算。部分卖出按股票和 ETF 每手 100 股/份、可转债每手 10 张取整，清仓可包含零股。",
            "冻结资金计入总资产和仓位分母，但不计入可买资金或可用现金目标；解冻后须重新核对券商余额。",
            "保守回款以已核验收盘价扣除预计手续费和额外安全预留测算；预留不是实际费用或损失。费率未知时手续费与仅扣费回款保持待补。",
            "全部计划按每只证券一次卖出测算；实际分批成交的费用按券商流水重新对账。实际委托前核对可卖数、停牌和价格限制。",
            "成交后仓位按扣除预计手续费的总资产计算。费用待核时使用费用预留保守测算。",
        ],
    }
