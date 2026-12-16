"""Build action cards from verified live data and the existing trading rules."""
from datetime import datetime, time, timedelta
from math import isfinite
from zoneinfo import ZoneInfo

from quote_health import parse_provider_time
from sell_execution import actionable_sell_quantity, current_sell_inventory, estimate_sell, latest_fill_times
from strategy_v1 import strategy_prefs
from t_engine import T_CUTOFF
from t_costs import cash_impact
from trade_levels import cost_reference_levels

CN = ZoneInfo('Asia/Shanghai')
EXIT_LEVELS = {
    'stop': ('固定止损', 'at_or_below'),
    'take_profit_1': ('第一止盈', 'at_or_above'),
    'take_profit_2': ('第二止盈', 'at_or_above'),
    'breakdown': ('跌破观察位', 'at_or_below'),
    'trailing_ema10': ('EMA10尾盘跟踪', 'at_or_below'),
    'trailing_ema20': ('EMA20尾盘跟踪', 'at_or_below'),
    'trailing_atr': ('ATR吊灯跟踪', 'at_or_below'),
    'trailing_ma10': ('MA10跟踪', 'at_or_below'),
}


def exit_only(cfg):
    return (cfg.get('execution_preferences') or {}).get('mode') == 'exit_only'


def allowed_signals(cfg, signals):
    return [s for s in signals if not exit_only(cfg) or s.get('category') == 'reduce' or s.get('ledger_notice') is True]


def holding_reminders(codes, rows):
    """Limit security-specific rows to the current holdings."""
    if not codes:
        return []
    switch_triggers = {f'compare_{code}' for code in codes}
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = row.get('code', '')
        if code != 'PORT' and str(code).zfill(6) not in codes:
            continue
        if row.get('category') == 'switch' and row.get('trigger') not in switch_triggers:
            continue
        result.append(row)
    return result


def number(value):
    return value if type(value) in (int, float) and isfinite(value) else None


def positive(value):
    value = number(value)
    return value if value is not None and value > 0 else None


def fresh(value, now, seconds=90):
    stamp = parse_provider_time(value)
    return bool(stamp and stamp.astimezone(CN).date() == now.date()
                and 0 <= (now - stamp).total_seconds() < seconds)


def market_status(state, now, *, require_portfolio=True):
    clock = now.time()
    in_session = now.weekday() < 5 and (time(9, 30) <= clock < time(11, 30) or time(13) <= clock < time(15))
    health = state.get('quote_health') or {}
    if not in_session:
        return '非交易时段，暂停实时提醒'
    if not state.get('mode'):
        return '未收到后台监控数据，请检查监控进程'
    if state.get('config_mismatch'):
        return '持仓或设置已变化，等待行情按新台账重算'
    if state['mode'] != 'live':
        return '当前行情仅供参考，暂停实时提醒'
    if state.get('stale') or not fresh(state.get('fetch_finished_at'), now, 45):
        return '行情更新超时，请检查后台监控与网络'
    if not state.get('calendar_ok'):
        return '交易日历尚未核验，暂停提醒'
    if not state.get('market_session'):
        return '尚未收到连续交易时段的行情'
    if not require_portfolio:
        return None
    if health.get('all_held_usable') is not True or health.get('block_trade_signals'):
        return '持仓报价或源时间未通过校验，暂停提醒'
    if not (state.get('risk') or {}).get('valid'):
        return '账户风险数据未核验，暂停提醒'
    return None


NEAR_THRESHOLD_PCT = 0.5


def threshold(label, direction, level, price, cap=None, *, atr=None, basis=None, auto_cost=False, unconfirmed=False):
    """Positive distance is the move still needed to reach the threshold."""
    level = positive(level)
    if level is None:
        return None
    distance = None if price is None else round(
        level - price if direction == 'at_or_above' else price - level, 8)
    distance_pct = round(distance / price * 100, 2) if distance is not None and price else None
    atr_value = positive(atr)
    near = bool(distance is not None and distance > 0 and (
        (distance_pct is not None and distance_pct <= NEAR_THRESHOLD_PCT)
        or (atr_value is not None and distance <= 0.25 * atr_value)
    ))
    row = {'label': label, 'direction': direction, 'price': level, 'distance': distance,
           'distance_pct': distance_pct, 'near': near, 'max_price': positive(cap)}
    if basis:
        row['basis'] = basis
    if auto_cost:
        row['auto_cost'] = True
    if unconfirmed:
        row['unconfirmed'] = True
    return row


def card_thresholds(plan, quote, signal, price, *, cost_levels=None, trailing_mode=None):
    review = quote.get('strategy_exit') or {}
    plan = plan if isinstance(plan, dict) else {}
    auto_cost_plan = bool(plan.get('auto_cost_plan') is True)
    atr = (plan.get('setup_evidence') or {}).get('atr14')
    rows = []
    trigger = (signal or {}).get('trigger')

    def pct_tag(key, sign, fallback=None):
        val = positive(plan.get(key)) or positive(fallback)
        return f'按买入成本 {sign}{val:g}%' if val is not None else '按买入成本自动测算'

    stop_lv = (signal.get('level') if trigger == 'stop' else None) or review.get('stop_loss') or plan.get('stop_loss')
    if positive(stop_lv) is not None:
        basis = pct_tag('stop_pct', '-', (cost_levels or {}).get('stop_pct')) if auto_cost_plan else None
        rows.append(threshold(*EXIT_LEVELS['stop'], stop_lv, price, atr=atr,
                              basis=basis, auto_cost=auto_cost_plan))
    elif cost_levels and positive(cost_levels.get('stop_loss')) is not None:
        rows.append(threshold('成本参考止损', 'at_or_below', cost_levels['stop_loss'], price, atr=atr,
                              basis=f"买入成本 -{cost_levels['stop_pct']:g}%（待锁定）",
                              auto_cost=True, unconfirmed=True))

    tp1_lv = (signal.get('level') if trigger == 'take_profit_1' else None) or plan.get('take_profit_1')
    if positive(tp1_lv) is not None:
        basis = pct_tag('tp1_pct', '+', (cost_levels or {}).get('tp1_pct')) if auto_cost_plan else None
        rows.append(threshold(*EXIT_LEVELS['take_profit_1'], tp1_lv, price, atr=atr,
                              basis=basis, auto_cost=auto_cost_plan))
    elif cost_levels and positive(cost_levels.get('take_profit_1')) is not None:
        rows.append(threshold('成本参考一盈', 'at_or_above', cost_levels['take_profit_1'], price, atr=atr,
                              basis=f"买入成本 +{cost_levels['tp1_pct']:g}%（待锁定）",
                              auto_cost=True, unconfirmed=True))

    t_mode = review.get('trailing_mode') or trailing_mode
    if t_mode not in ('ema10', 'ema20', 'ma10', 'atr'):
        tp2_lv = (signal.get('level') if trigger == 'take_profit_2' else None) or plan.get('take_profit_2')
        if positive(tp2_lv) is not None:
            basis = pct_tag('tp2_pct', '+', (cost_levels or {}).get('tp2_pct')) if auto_cost_plan else None
            rows.append(threshold(*EXIT_LEVELS['take_profit_2'], tp2_lv, price, atr=atr,
                                  basis=basis, auto_cost=auto_cost_plan))
        elif cost_levels and positive(cost_levels.get('take_profit_2')) is not None:
            rows.append(threshold('成本参考二盈', 'at_or_above', cost_levels['take_profit_2'], price, atr=atr,
                                  basis=f"买入成本 +{cost_levels['tp2_pct']:g}%（待锁定）",
                                  auto_cost=True, unconfirmed=True))

    extra = {}
    t_lv = positive(review.get('trailing_level'))
    if t_lv is not None and f'trailing_{t_mode}' in EXIT_LEVELS:
        extra[f'trailing_{t_mode}'] = t_lv
    if trigger in EXIT_LEVELS and trigger not in ('stop', 'take_profit_1', 'take_profit_2'):
        extra[trigger] = signal.get('level')
    for kind, level in extra.items():
        item = threshold(*EXIT_LEVELS[kind], level, price, atr=atr)
        if item:
            rows.append(item)
    return [row for row in rows if row]


def _market_context_brief(state, sector):
    context = state.get('market_context') or {}
    indices = context.get('indices') or state.get('indices') or []
    index_row = None
    if isinstance(indices, list):
        index_row = next((row for row in indices if isinstance(row, dict)
                          and any(k in str(row.get('name', '')) for k in ('沪深300', 'HS300', '上证'))), None)
    elif isinstance(indices, dict):
        index_row = indices.get('000300') or indices.get('hs300') or indices.get('sh')
    index_pct = number(index_row.get('pct', index_row.get('change_pct'))) if isinstance(index_row, dict) else None
    index_name = index_row.get('name', '沪深300') if isinstance(index_row, dict) else None
    sector_pct = None
    sectors = state.get('sectors') or context.get('sectors') or []
    if sector and isinstance(sectors, list):
        matched = next((row for row in sectors if isinstance(row, dict)
                        and sector in str(row.get('name', row.get('板块', '')))), None)
        if matched:
            sector_pct = number(matched.get('pct', matched.get('change_pct', matched.get('涨跌幅'))))
    if index_pct is None and sector_pct is None:
        return None
    return {'index_name': index_name, 'index_pct': round(index_pct, 2) if index_pct is not None else None,
            'sector': sector, 'sector_pct': round(sector_pct, 2) if sector_pct is not None else None}


def _order_checklist(card):
    side = card.get('side')
    qty = card.get('quantity')
    px = card.get('price')
    if side not in ('buy', 'sell') or type(qty) is not int or qty <= 0 or not positive(px):
        return None
    verb = '买入' if side == 'buy' else '卖出'
    plan = card.get('plan') or {}
    parts = [f"{verb} {card['code']} {card['name']}", f"参考价 {px:.3f}", f"核验数量 {qty} 股/份"]
    if side == 'buy' and positive(plan.get('entry_price')):
        parts.append(f"限价上限 {float(plan['entry_price']):.3f}")
    if positive(plan.get('stop_loss')):
        parts.append(f"固定止损 {float(plan['stop_loss']):.3f}")
    parts.append(f"触发：{card.get('label', '复核')}（非委托单，请在券商确认）")
    return ' | '.join(parts)


def _safety_distance_row(card):
    price = positive(card.get('price'))
    thresholds = {row['label']: row for row in (card.get('thresholds') or [])}
    stop_row = thresholds.get('固定止损') or thresholds.get('成本参考止损')
    tp1_row = thresholds.get('第一止盈') or thresholds.get('成本参考一盈')
    tp2_row = thresholds.get('第二止盈') or thresholds.get('成本参考二盈')
    stop_pct = stop_row.get('distance_pct') if stop_row else None
    tp1_pct = tp1_row.get('distance_pct') if tp1_row else None
    tp2_pct = tp2_row.get('distance_pct') if tp2_row else None
    return {
        'code': card['code'], 'name': card['name'], 'cost': positive(card.get('cost')), 'price': price,
        'stop_loss': stop_row['price'] if stop_row else None,
        'stop_distance_pct': stop_pct,
        'stop_is_auto': bool(stop_row and stop_row.get('auto_cost')),
        'stop_unconfirmed': bool(stop_row and stop_row.get('unconfirmed')),
        'near_stop': bool(stop_row and (stop_row.get('near') or (stop_pct is not None and stop_pct <= 0))),
        'take_profit_1': tp1_row['price'] if tp1_row else None,
        'tp1_distance_pct': tp1_pct,
        'tp1_is_auto': bool(tp1_row and tp1_row.get('auto_cost')),
        'near_tp1': bool(tp1_row and (tp1_row.get('near') or (tp1_pct is not None and tp1_pct <= 0))),
        'take_profit_2': tp2_row['price'] if tp2_row else None,
        'tp2_distance_pct': tp2_pct,
        'tp2_is_auto': bool(tp2_row and tp2_row.get('auto_cost')),
        'plan_source': card.get('plan_source'),
        'state': card['state'], 'label': card['label'],
    }


def preopen_gap_alerts(cfg, auction_rows, now=None):
    """09:20-09:30 pre-open auction gap risk alerts for held positions approaching or below fixed stop."""
    clock = (now or datetime.now(CN)).astimezone(CN)
    if clock.weekday() >= 5 or not (time(9, 20) <= clock.time() < time(9, 30)):
        return []
    held = {str(p['code']).zfill(6): p for p in cfg.get('positions', []) if int(p.get('quantity', 0)) > 0}
    plans = cfg.get('trade_plans') or {}
    rows_by_code = {str(r.get('code', '')).zfill(6): r for r in (auction_rows or []) if isinstance(r, dict)}
    alerts = []
    for code, pos in held.items():
        plan = plans.get(code) or {}
        stop = positive(plan.get('stop_loss'))
        row = rows_by_code.get(code)
        if not stop or not row or row.get('usable') is False:
            continue
        px = positive(row.get('price'))
        if px is None:
            continue
        gap_pct = round((px - stop) / stop * 100.0, 2)
        if px <= stop:
            alerts.append({
                'code': code, 'name': pos.get('name', code), 'trigger': 'preopen_gap_stop',
                'priority': 'high', 'price': px, 'level': stop, 'gap_pct': gap_pct,
                'title': '竞价跳空跌破固定止损预案',
                'reason': f'盘前竞价参考 {px:.3f} 已低于固定止损 {stop:.3f}（偏离 {gap_pct:+.2f}%）；请以 9:25 券商最终撮合为准，提前拟定开盘反抽或果断退出预案。',
            })
        elif gap_pct <= 1.0:
            alerts.append({
                'code': code, 'name': pos.get('name', code), 'trigger': 'preopen_gap_near_stop',
                'priority': 'normal', 'price': px, 'level': stop, 'gap_pct': gap_pct,
                'title': '竞价低开逼近固定止损',
                'reason': f'盘前竞价参考 {px:.3f} 距固定止损 {stop:.3f} 仅余 {gap_pct:.2f}%；请盯紧 9:25 最终撮合与开盘前 5 分钟承接。',
            })
    return alerts


def _closeout_checklist(now, cards, ledger_signals):
    if not (time(14, 40) <= now.time() < time(15, 0)):
        return []
    items = []
    for sig in ledger_signals:
        items.append({'code': sig.get('code'), 'name': sig.get('name'), 'kind': '做 T 尾盘收尾',
                      'detail': sig.get('reason') or '当日做 T 仍有未接回仓位，14:57 集合竞价前请确认处理。'})
    for card in cards:
        if card.get('followup') and card.get('remaining_target'):
            items.append({'code': card['code'], 'name': card['name'], 'kind': '部分成交待收尾',
                          'detail': f"原目标仍有剩余 {card['remaining_target']} 股/份未成交，收盘前核对是否继续处理。"})
        elif card.get('state') == 'reduce' and card.get('side') == 'sell' and card.get('quantity'):
            items.append({'code': card['code'], 'name': card['name'], 'kind': card.get('label', '退出复核'),
                          'detail': f"已触发退出条件，建议在 14:57 前于券商核对卖出（上限 {card['quantity']} 股/份）。"})
        else:
            t_lv = positive(card.get('trailing_level'))
            px = positive(card.get('price'))
            if t_lv and px:
                dist = round((px - t_lv) / px * 100.0, 2)
                t_lbl = card.get('trailing_label') or '残仓跟踪线'
                items.append({
                    'code': card['code'], 'name': card['name'], 'kind': f'{t_lbl}尾盘确认',
                    'detail': f'现价 {px:.3f} vs {t_lbl} {t_lv:.3f}（安全垫 {dist:+.2f}%）；14:45后若跌破建议收割残仓。',
                })
            stop_row = next((r for r in (card.get('thresholds') or []) if r.get('label') == '固定止损'), None)
            if stop_row and stop_row.get('distance_pct') is not None:
                if stop_row['distance_pct'] <= 0:
                    seal_note = (f"（跌停卖一封单约 {card['limit_down_seal_yi']:.2f} 亿元）"
                                 if card.get('limit_down_seal_yi') else '')
                    items.append({
                        'code': card['code'], 'name': card['name'], 'kind': '已破固定止损待处理',
                        'detail': f"已跌破固定止损 {stop_row['price']:.3f}（偏离 {stop_row['distance_pct']:+.2f}%）{seal_note}，请立刻在券商核对可卖/跌停排队退出。",
                    })
                elif stop_row['distance_pct'] <= 1.5:
                    items.append({
                        'code': card['code'], 'name': card['name'], 'kind': '尾盘临近止损观察',
                        'detail': f"现价距固定止损 {stop_row['price']:.3f} 仅剩 {stop_row['distance_pct']:.2f}%，收盘前评估是否控制隔夜跳空风险。",
                    })
    return items


def signal_applicable(signal, quote, plans, now):
    """Discard signals whose price boundary or data has ceased to apply."""
    code = signal['code']
    if code == 'PORT':
        return True
    price = positive(quote.get('price'))
    if price is None or not fresh(quote.get('source_timestamp'), now):
        return False
    trigger = signal.get('trigger')
    level = positive(signal.get('level'))
    if trigger in EXIT_LEVELS:
        direction = EXIT_LEVELS[trigger][1]
        return level is not None and (price <= level if direction == 'at_or_below' else price >= level)
    if trigger == 'v1_entry':
        plan = plans.get(code) or {}
        cap = positive(plan.get('entry_price'))
        opened = positive(quote.get('open', quote.get('open_price')))
        valid_on = plan.get('valid_on')
        return ((not valid_on or valid_on == str(now.date())) and opened is not None and cap is not None
                and opened <= cap and time(9, 45) <= now.time() and level is not None
                and level <= price <= cap and quote.get('at_limit_up') is not True
                and quote.get('limit_status_verified') is not False)
    if trigger in ('sell_ready', 'buyback_ready'):
        if ((signal.get('tradable') is not True and signal.get('validation_status') not in ('pending', 'excluded'))
                or now.time() >= T_CUTOFF):
            return False
        if trigger == 'buyback_ready':
            return level is not None and price <= level
    return True


def t_card(row, cycle, price, mode):
    if not row and not cycle:
        return None
    row = row or {}
    remaining = cycle.get('unbought_quantity') if cycle else row.get('remaining_quantity')
    result = {'status': row.get('status') or '等待最新分时及台账核验',
              'reason': row.get('reason'), 'cycle': bool(cycle or row.get('cycle_id')),
              'remaining_quantity': remaining,
              'sell_price': cycle.get('sell_price') if cycle else row.get('sell_price'),
              'blockers': row.get('blockers') or [],
              'checks': [c for c in row.get('checks', []) if c.get('passed') is not True
                         and (not (cycle or row.get('cycle_id')) or c.get('label') != '当日可卖底仓')]}
    if mode == 'exit_only':
        result.update(status='退出休息，暂停做 T', reason=None, checks=[], blockers=[])
        return result
    if price is None or not row:
        return result
    result.update({k: row.get(k) for k in ('break_even_quantity', 'break_even_gap', 'break_even_buy_price',
                  'minimum_spread', 'estimated_roundtrip_fee', 'fee_basis', 'minimum_gross',
                  'fee_coverage_assumption', 'fee_reserve', 'vwap', 'opening_price_floor',
                  'available_quantity', 't_capacity', 'cost_buyback_cap')})
    cap = positive(row.get('target_buy')) if result['cycle'] else None
    if cap is not None:
        result.update(buyback_cap=cap, distance_to_cap=round(max(0, price - cap), 8))
    return result


def build_actions(cfg, state, book, *, now=None, output=None):
    now = (now or datetime.now(CN)).astimezone(CN)
    pause = market_status(state, now)
    valid = pause is None
    can_show_individual = market_status(state, now, require_portfolio=False) is None
    mode = 'exit_only' if exit_only(cfg) else 'normal'
    quotes = {str(q['code']): q for q in state.get('quotes', [])}
    plans = cfg.get('trade_plans') or {}
    holdings = {str(p['code']).zfill(6): p for p in cfg.get('positions', []) if p.get('quantity', 0) > 0}
    observation = state.get('t_observe') or {}
    t_current = (valid and book.get('revision') is not None
                 and observation.get('ledger_revision') == book['revision']
                 and fresh(observation.get('asof'), now, 45))
    t_rows = {str(row['code']): row for row in observation.get('rows', [])} if t_current else {}
    t_deadlines = {}
    for code, row in t_rows.items():
        if fresh(row.get('minute_source_at'), now) and fresh(row.get('minute_asof'), now, 150):
            t_deadlines[code] = min(parse_provider_time(observation['asof']) + timedelta(seconds=45),
                                    parse_provider_time(row['minute_source_at']) + timedelta(seconds=90),
                                    parse_provider_time(row['minute_asof']) + timedelta(seconds=150))
    cycles_by_code = {}
    for cycle in book.get('cycles', []):
        if cycle.get('status') == 'open' and cycle.get('unbought_quantity', 0) > 0:
            cycles_by_code.setdefault(str(cycle['code']), []).append(cycle)
    current_signals = holding_reminders(holdings, state.get('trade_signals') or [])
    if valid:
        signals = allowed_signals(cfg, [s for s in current_signals if not s.get('ledger_notice')])
    elif can_show_individual:
        signals = [s for s in current_signals if s.get('portfolio_quote_limited') is True and s.get('trigger') == 'stop']
    else:
        signals = []
    signals = [s for s in signals if (s.get('category') != 't' or s['code'] in t_deadlines)
               and signal_applicable(s, quotes.get(s['code'], {}), plans, now)]
    if output is not None:
        from alert_journal import followup_signals
        from reminder_policy import apply_policy
        signals = apply_policy(output, cfg, signals, now=now)
        signals = followup_signals(output, signals, cfg.get('positions', []), book.get('availability') or {},
                                   cfg.get('reconciled_trades', []), now=now)
    from t_engine import closeout_signals
    ledger_signals = holding_reminders(holdings, closeout_signals(cfg, book, now=now,
        calendar_ok=state.get('calendar_ok') is True,
        market_session=(state.get('mode') == 'live' and state.get('market_session') is True
                        and fresh(state.get('fetch_finished_at'), now, 45))))
    cycle_selection = {code: rows[0] for code, rows in cycles_by_code.items() if len(rows) == 1}
    cycle_end = now.replace(hour=11, minute=30, second=0, microsecond=0) if now.hour < 12 else now.replace(hour=15, minute=0, second=0, microsecond=0)
    expires = min(parse_provider_time(state['fetch_finished_at']) + timedelta(seconds=45), cycle_end) if can_show_individual else None
    partial_stops = {s['code'] for s in signals if s.get('portfolio_quote_limited')}
    cards = []
    rank = {'reduce': 0, 't': 1, 'add': 2}
    last_fills = latest_fill_times(cfg.get('reconciled_trades', []))
    for code, p in holdings.items():
        q = quotes.get(code, {})
        usable = (valid or code in partial_stops) and fresh(q.get('source_timestamp'), now) and positive(q.get('price')) is not None
        price = q['price'] if usable else None
        deadline = min(expires, parse_provider_time(q['source_timestamp']) + timedelta(seconds=90)) if usable else None
        options = sorted((s for s in signals if s['code'] == code and s.get('category') in rank
                          and s.get('trigger') != 'carry_cash'), key=lambda s: rank[s['category']]) if usable else []
        selected = options[0] if options else None
        plan = plans.get(code) or {}
        inventory = (book.get('availability') or {}).get(code, {})
        inventory_blocker = (book.get('sell_inventory_blockers') or {}).get(code)
        checked = (current_sell_inventory(p, inventory, now, last_fill=last_fills.get(code))
                   if valid and not inventory_blocker else None)
        available = checked[1] if checked else None
        reasons = list((q.get('strategy_exit') or {}).get('pending', [])) if usable else []
        if usable and not (q.get('strategy_exit') or {}).get('stop_loss') and not plan.get('stop_loss'):
            reasons.append('固定止损待补')
        guidance = '等待价格触发固定计划或出现已核验的结构条件。'
        if usable and not checked:
            reasons.append(inventory_blocker or '当日券商可卖数量未核验')
        elif usable and available == 0:
            reasons.append('券商记录当日可卖数量为 0')
        t_row = t_rows.get(code)
        t_expiry = min(deadline, t_deadlines[code]) if deadline and code in t_deadlines else None
        if t_row and t_row.get('minute_asof') and t_expiry is None:
            t_row = {'status': '分时或报价已过期，等待重新核验'}
        t = t_card(t_row, cycle_selection.get(code), price if t_expiry else None, mode)
        if t and t_expiry:
            t['expires_at'] = t_expiry.isoformat()
        if t is None and (cfg.get('t_settings') or {}).get('enabled') is True:
            t = t_card({'status': '等待分时与做 T 台账重新核验'}, None, None, mode)
        t_cutoff = datetime.combine(now.date(), T_CUTOFF, CN)
        if t and t.get('buyback_cap') and t_expiry:
            t['expires_at'] = min(t_expiry, t_cutoff).isoformat()
        cost_levels = cost_reference_levels(cfg, p)
        cost_price = positive(p.get('cost'))
        cost_pnl_pct = round((price - cost_price) / cost_price * 100.0, 2) if (price is not None and cost_price) else None
        plan_source = (
            'auto_cost' if plan.get('auto_cost_plan') is True
            else 'stop_only' if plan.get('stop_only') is True
            else 'manual' if (positive(plan.get('stop_loss')) and positive(plan.get('take_profit_1')) and positive(plan.get('take_profit_2')))
            else 'cost_preview' if cost_levels else 'none'
        )
        cost_plan_stale = bool(
            plan.get('auto_cost_plan') is True and cost_levels and not plan.get('breakeven_stop_raised')
            and (
                abs(float(plan.get('stop_loss') or 0) - cost_levels['stop_loss']) > 1e-6
                or abs(float(plan.get('take_profit_1') or 0) - cost_levels['take_profit_1']) > 1e-6
                or abs(float(plan.get('take_profit_2') or 0) - cost_levels['take_profit_2']) > 1e-6
            )
        )
        settings = cfg.get('strategy_v1') or {}
        thresholds = card_thresholds(plan, q if usable else {}, selected, price, cost_levels=cost_levels,
                                     trailing_mode=settings.get('trailing_mode') if settings.get('enabled') is True else None)
        near_triggers = [row['label'] for row in thresholds if row.get('near') and not row.get('unconfirmed')]
        sector_name = plan.get('sector') or p.get('sector')
        card = {'code': code, 'name': p.get('name', code),
                'state': 'wait' if usable else 'paused',
                'label': ('待核条件' if reasons else '临近预警' if near_triggers else '条件未触发') if usable else '暂停实时判断',
                'price': price, 'cost': cost_price, 'cost_pnl_pct': cost_pnl_pct,
                'cost_levels': cost_levels, 'plan_source': plan_source, 'cost_plan_stale': cost_plan_stale,
                'quote_at': q.get('source_timestamp'), 'quantity': None,
                'cash_after': None, 'fee': None, 'alert_id': None,
                'available_quantity': available if checked else None,
                'inventory_at': inventory.get('confirmed_at') if checked else None,
                'reason': guidance if usable else pause or '个股报价缺失、过期或源时间未核验',
                'plan': {k: plan.get(k) for k in ('trigger_price', 'entry_price', 'stop_loss',
                                                 'take_profit_1', 'take_profit_2', 'signal_date', 'valid_on',
                                                 'auto_cost_plan', 'stop_only', 'stop_pct', 'tp1_pct', 'tp2_pct')},
                'thresholds': thresholds, 'near_triggers': near_triggers,
                'raise_stop_to': positive((q.get('strategy_exit') or {}).get('raise_stop_to')) if usable else None,
                'trailing_level': positive((q.get('strategy_exit') or {}).get('trailing_level')) if usable else None,
                'trailing_label': (q.get('strategy_exit') or {}).get('trailing_label') if usable else None,
                'sector_context': _market_context_brief(state, sector_name),
                'blockers': list(dict.fromkeys(reasons)), 't': t,
                'expires_at': deadline.isoformat() if deadline else None,
                'cancel': ['行情过期或台账变化，重新核验后才显示数量'],
                'validation': '规则条件提示，尚不能据此认定策略具有盈利优势'}
        if mode == 'exit_only' and usable and not selected:
            card['reason'] = '退出休息模式，仅复核已有仓位的退出条件。'
        if selected:
            category = selected['category']
            trigger = selected.get('trigger')
            buy = category == 'add' or trigger == 'buyback_ready'
            shares = selected.get('shares')
            observation_only = category == 't' and trigger not in ('sell_ready', 'buyback_ready')
            observation_only |= category == 'reduce' and trigger in (
                'structure_support', 'structure_weakness', 'resistance_test', 'exit_review',
                'breakeven_raise', 'near_stop', 'near_tp1',
            )
            observation_only |= (selected.get('validation_status') in ('pending', 'excluded')
                                 or selected.get('followup_status') == 'waiting_inventory'
                                 or selected.get('portfolio_quote_limited') is True)
            label = ('买入复核' if category == 'add' else '做 T 接回复核' if buy else
                     '建议复核并上移止损' if trigger == 'breakeven_raise' else
                     '临近止损预警' if trigger == 'near_stop' else
                     '临近第一止盈' if trigger == 'near_tp1' else
                     '结构观察' if observation_only and category == 'reduce' else
                     '做 T 条件观察' if observation_only else '做 T 高抛复核' if category == 't' else '卖出复核')
            if selected.get('followup'):
                label = '剩余数量待核' if observation_only else '剩余减仓复核'
            elif selected.get('portfolio_quote_limited'):
                label = '触及固定止损 · 个股复核'
            elif selected.get('validation_status') in ('pending', 'excluded'):
                label = '待验证观察' if selected['validation_status'] == 'pending' else '已停用强提醒'
            card.update(state='wait' if observation_only else 'buy' if buy else 'reduce',
                        label=label, alert_id=selected.get('id'), reason=selected.get('reason'),
                        side=None if observation_only else 'buy' if buy else 'sell')
            card.update({key: selected.get(key) for key in ('validation_status', 'validation_reason',
                        'followup', 'original_target', 'filled_before', 'remaining_target')})
            card['blockers'] = list(dict.fromkeys(card['blockers'] + (selected.get('blockers') or [])))
            if not observation_only and type(shares) is int and shares > 0 and not selected.get('blockers'):
                if buy:
                    card['quantity'] = shares
                else:
                    card['quantity'], blocker = (None, inventory_blocker) if inventory_blocker else actionable_sell_quantity(shares, p, available, q)
                    if blocker:
                        card['blockers'] = list(dict.fromkeys([*card['blockers'], blocker]))
            if q.get('at_limit_down') and positive(q.get('ask1_shares')) and positive(price):
                card['limit_down_seal_yi'] = round(float(q['ask1_shares']) * float(price) / 1e8, 2)
            if not observation_only and not buy and card['quantity'] is None:
                card.update(state='wait', side=None)
                if trigger == 'stop':
                    card['urgent_stop_blocked'] = True
                    card['label'] = '已破止损 · 跌停受阻待排单' if q.get('at_limit_down') else '已破止损 · 卖出条件待核验'
            if category == 't' and t_expiry:
                card['expires_at'] = min(t_expiry, t_cutoff).isoformat()
            if buy:
                card['cancel'].append('价格超出计划区间、资金不足或风控受阻即取消')
            else:
                card['cancel'].append('退出触发价用于判断条件，实际成交价取决于券商盘口')
            qty = card['quantity']
            cash = number(cfg.get('cash'))
            if qty and cash is not None:
                side = card['side']
                import t_runtime
                kind = p.get('type', 'stock')
                fee_model, fee_samples = book.get('fee_model'), book.get('fee_samples') or []
                reserve = (t_runtime.settings(cfg, book)['fee_reserve'] if category == 't'
                           else strategy_prefs(cfg)['fee_reserve'])
                impact = (cash_impact(kind, side, price * qty, reserve, fee_model, fee_samples) if buy
                          else estimate_sell(kind, price, qty, reserve, fee_model, fee_samples))
                card.update(fee=impact['estimated_fee'], estimated_fee=impact['estimated_fee'],
                            safety_reserve=impact['safety_reserve'], reserved_cost=impact['reserved_cost'],
                            fee_note='预计手续费与额外安全预留分别列示；预留仍属于账户资产',
                            cash_after=round(cash + impact['conservative_cash_delta'], 2),
                            estimated_cash_after=round(cash + impact['estimated_cash_delta'], 2)
                                if impact['estimated_cash_delta'] is not None else None)
                if buy and card['cash_after'] < 0:
                    card.update(quantity=None, cash_after=None, state='paused', label='含费用后现金不足')
                    card['blockers'].append('含费用预留后现金不足')
        card['order_checklist'] = _order_checklist(card)
        cards.append(card)
    equity = positive((state.get('risk') or {}).get('equity'))
    limits = strategy_prefs(cfg)
    reserve = max(equity * (1 - limits['max_exposure_pct'] / 100),
                  limits['fee_reserve'] + 2 * limits['per_trade_risk']) if valid and equity else None
    signal_expiries = {}
    for signal in signals:
        code = signal['code']
        deadline = expires if code == 'PORT' else min(
            expires, parse_provider_time(quotes[code]['source_timestamp']) + timedelta(seconds=90))
        if signal.get('category') == 't':
            deadline = min(deadline, t_deadlines[code], datetime.combine(now.date(), T_CUTOFF, CN))
        signal_expiries[signal['id']] = deadline.astimezone(CN).isoformat()
    for signal in ledger_signals:
        signal_expiries[signal['id']] = min(parse_provider_time(signal['expires_at']),
            parse_provider_time(state['fetch_finished_at']) + timedelta(seconds=45)).astimezone(CN).isoformat()
    safety_distances = sorted(
        (_safety_distance_row(card) for card in cards),
        key=lambda row: (row['stop_distance_pct'] is None, row['stop_distance_pct'] if row['stop_distance_pct'] is not None else 9999.0, row['code']),
    )
    closeout_checklist = _closeout_checklist(now, cards, ledger_signals)
    auction_rows = ((state.get('market_context') or {}).get('auction') or {}).get('rows') or []
    preopen_alerts = preopen_gap_alerts(cfg, auction_rows, now=now)
    return {'valid': valid, 'asof': now.isoformat(), 'mode': mode, 'pause_reason': pause,
            'expires_at': expires.isoformat() if valid and expires else None,
            'cards': cards, 'signals': signals + ledger_signals, 'closeouts': ledger_signals,
            'signal_expires_at': signal_expiries,
            'safety_distances': safety_distances,
            'closeout_checklist': closeout_checklist,
            'preopen_alerts': preopen_alerts,
            'cash_floor': round(reserve, 2) if reserve is not None else None,
            'note': '各卡现金为单笔估算，不能相加作为组合计划。'}
