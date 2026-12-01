"""Review a paused simulation against its existing V1 constraints."""
from datetime import time

from paper_contest import CN, _virtual_config, date_allowed, money, number, valuation
from paper_runtime import refresh_phase
from quote_health import parse_provider_time
from strategy_v1 import compute_strategy


def _verified_valuation(state, now):
    if not date_allowed(state, now.date().isoformat()):
        raise ValueError('当前日期不在已核验的模拟交易日历内')
    marks = state.get('last_position_marks', {})
    positions = state['positions']
    if (not isinstance(marks, dict) or marks.keys() != positions.keys()
            or any(not isinstance(marks[code], dict) or marks[code].get('quantity') != row['quantity']
                   for code, row in positions.items())):
        raise ValueError('当前持仓数量尚未逐只完成估值核验')
    observations = state['observations']
    latest = observations[-1] if observations else {}
    source = parse_provider_time(state.get('last_valuation_asof'))
    observed = parse_provider_time(latest.get('at'))
    if (source is None or observed is None or not source <= observed <= now
            or source.astimezone(CN).date() != now.date()
            or parse_provider_time(latest.get('source_asof')) != source):
        raise ValueError('缺少当日完整模拟估值')
    if state['trades']:
        execution = parse_provider_time(state['trades'][-1].get('at'))
        if execution is None or execution > observed:
            raise ValueError('最新模拟成交之后尚无完整估值')
    closing = state.get('last_mark_closing') is True
    if (latest.get('closing') is True) != closing:
        raise ValueError('盘中或收盘估值标记不一致')
    if closing:
        if observed.astimezone(CN).time() < time(15, 5) or source.astimezone(CN).time() < time(15):
            raise ValueError('当日收盘估值尚未完成核验')
    elif refresh_phase(state, now)[0] != 'intraday' or (now - source).total_seconds() > 90:
        raise ValueError('等待盘中90秒内的完整估值或当日核验收盘')
    equity, mark_asof = valuation(state, marks, now, closing=closing)
    if (equity <= 0 or equity != state['last_equity'] or equity != latest.get('equity')
            or latest.get('cash') != state['cash']
            or (positions and parse_provider_time(mark_asof) != source)):
        raise ValueError('模拟净值与当前现金、持仓报价尚未对齐')
    return equity, {code: mark['price'] for code, mark in marks.items()}


def _loss_review_due(state, now):
    recent = state['closed_trades'][-3:]
    if len(recent) < 3 or not all(row['net_pnl'] < 0 for row in recent):
        return False
    last_loss = parse_provider_time(recent[-1].get('closed_at'))
    if last_loss is None:
        return True
    loss_day = last_loss.astimezone(CN).date()
    for record in reversed(state['observations']):
        stamp = parse_provider_time(record.get('source_asof'))
        if stamp is None:
            continue
        stamp = stamp.astimezone(CN)
        if stamp.date() <= loss_day:
            break
        observed = parse_provider_time(record.get('at'))
        if (record.get('closing') is True and date_allowed(state, stamp.date().isoformat())
                and stamp.time() >= time(15) and observed is not None and stamp <= observed <= now
                and observed.astimezone(CN).date() == stamp.date()
                and observed.astimezone(CN).time() >= time(15, 5)):
            return False
    return True


def resume_review(state, now):
    """Return current eligibility without changing the account or fetching quotes."""
    result = {'eligible': False, 'blockers': [], 'asof': state.get('last_valuation_asof'),
              'drawdown': None, 'exposure_pct': None, 'remaining_risk': None}
    if state.get('paused') is not True:
        result['blockers'].append('模拟盘当前已开放，无需恢复')
        return result
    if now.tzinfo is None or now.utcoffset() is None:
        result['blockers'].append('恢复核验缺少时区')
        return result
    now = now.astimezone(CN)
    try:
        equity, prices = _verified_valuation(state, now)
        high_water = number(state['high_water'], equity)
    except (ValueError, KeyError, TypeError, OverflowError) as error:
        result['blockers'].append(str(error) if isinstance(error, ValueError) else '估值记录不完整')
        return result

    drawdown = money(high_water - equity)
    account = {'initialized': True, 'verified': True, 'needs_reconcile': False,
               'paused': False, 'drawdown': drawdown, 'high_water': high_water,
               'net_external_flow': 0., 'adjusted_equity': equity, 'opens_today': 0}
    risk = compute_strategy(_virtual_config(state), prices, fresh=True, strategy_account=account)
    strategy = risk['strategy']
    duplicates = {'已有持仓待补固定止损', '已有持仓待补行业分类'}
    if strategy['position_count'] > risk['settings']['max_positions']:
        duplicates.add('已达同时持仓数量上限')
    if drawdown >= risk['settings']['pause_drawdown']:
        duplicates.add(strategy['drawdown_scale']['reason'])
    blockers = [message for message in strategy['blockers'] if message not in duplicates]
    if _loss_review_due(state, now):
        blockers.append('连续三笔亏损后须等待下一已核验交易日收盘')
    stress = risk['existing_planned_stress']
    remaining = None if stress is None else money(risk['remaining'] - stress)
    result.update(eligible=not blockers, blockers=blockers, drawdown=drawdown,
                  exposure_pct=strategy['exposure_pct'], remaining_risk=remaining)
    return result
