"""Draft and lock remaining-position exit prices in the simulated ledger."""
from copy import deepcopy
from datetime import date, time, timedelta
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit

from asset_history import tencent_history
from etf_history_inputs import load_daily
from paper_contest import CN, effective_calendar
from quote_health import parse_provider_time
from strategy_runtime import calendar_dates, evidence, history_frame
from strategy_setup import completed_history
from suggested_exit import build_exit_suggestion
from trade_levels import validate_plan

PRICE_FIELDS = ('entry_price', 'stop_loss', 'take_profit_1', 'take_profit_2')
EXECUTION_FIELDS = ('buy_date', 'actual_entry', 'initial_quantity', 'tp1_sold_quantity', 'initial_stop_loss')


def _holding(state, code):
    if state.get('mode') != 'paper_only':
        raise ValueError('仅支持模拟账户的退出计划')
    if not isinstance(code, str) or not re.fullmatch(r'[0-9]{6}', code):
        raise ValueError('请输入6位模拟持仓代码')
    position = state['positions'].get(code)
    if not position or position.get('quantity', 0) <= 0:
        raise ValueError('仅可复核当前模拟持仓的退出计划')
    return position, state['plans'].get(code, {})


def _fingerprint(position, prior):
    return sha256(json.dumps([position, prior], sort_keys=True, allow_nan=False).encode()).hexdigest()


def _latest_completed(days, clock):
    today = clock.date().isoformat()
    return next((day for day in reversed(days)
                 if day < today or day == today and clock.time() >= time(15, 5)), None)


def _clock(now):
    if now.utcoffset() is None:
        raise ValueError('退出计划需要带时区的核验时间')
    return now.astimezone(CN)


def _matches_closing_mark(state, code, result, clock):
    mark = state.get('last_position_marks', {}).get(code, {})
    source = parse_provider_time(mark.get('source_timestamp'))
    if not state.get('last_mark_closing') or source is None or source > clock:
        return False
    source = source.astimezone(CN)
    return (source.date() == clock.date() and source.time() >= time(15)
            and mark.get('quantity') == result['quantity']
            and mark.get('price') == result.get('technical', {}).get('close'))


def propose_exit_plan(state, code, now, output):
    """Use completed, timestamp-checked daily data to propose an old holding's prices."""
    clock = _clock(now)
    position, prior = _holding(state, code)
    draft = {
        'code': code, 'name': position['name'], 'quantity': position['quantity'],
        'position_revision': _fingerprint(position, prior),
        'draft_day': clock.date().isoformat(), 'asof': None,
        'valid': False, 'adoptable': False, 'classification_allowed': False,
        'plan': {}, 'warnings': [], 'status': 'pending',
    }
    saved = build_exit_suggestion(None, position, trading_dates=[], now=clock, existing_plan=prior)
    if saved['preserved']:
        return {**saved, **draft, 'valid': saved['valid'], 'asof': saved['asof'], 'plan': saved['plan'],
                'warnings': [], 'status': 'preserved', 'classification_allowed': saved['valid'],
                'reason': '已有固定退出价位，可复核行业分类' if saved['valid'] else '已有价位顺序待核对'}
    if position.get('opening_inventory') is not True or any(key in prior for key in (*PRICE_FIELDS, *EXECUTION_FIELDS)):
        return {**draft, 'plan': deepcopy(prior), 'reason': '持仓已有部分价位或成交依据，需核对原始计划'}

    try:
        days = calendar_dates(output, clock)
    except (TypeError, ValueError, AttributeError):
        days = []
    expected = _latest_completed(days, clock)
    if not expected:
        return {**draft, 'reason': '交易日历待核验，暂未生成退出计划'}
    recent_sessions = [day for day in days if day <= expected][-60:]

    def assess(history, source):
        calculated = build_exit_suggestion(history, position, trading_dates=days, now=clock)
        result = {**draft, **calculated, 'source': source}
        if result['valid']:
            finished, _ = completed_history(history, clock)
            all_recent = [day.isoformat() for day in finished['date'].tail(60)]
            if all_recent != recent_sessions:
                return {**draft, 'reason': '最近60个交易日的完整日线待核验'}
            if expected == draft['draft_day'] and not _matches_closing_mark(state, code, result, clock):
                return {**draft, 'reason': '当日日线待与已核验的模拟收盘报价确认'}
            result['classification_allowed'] = result['adoptable']
        return result

    try:
        cached = evidence(output, code)
        fetched_at = parse_provider_time(cached.get('fetched_at'))
        history = history_frame(cached) if fetched_at and fetched_at <= clock else None
    except (ValueError, TypeError, AttributeError):
        history = None
    result = assess(history, '本机日线证据')
    if result['valid']:
        return result

    if position['type'] == 'etf':
        try:
            archived = load_daily(output, [code], days, now=clock).get(code)
        except (TypeError, ValueError):
            archived = None
        result = assess(archived, '腾讯原始日线归档')
        if result['valid']:
            return result

    try:
        beginning = (date.fromisoformat(expected) - timedelta(days=365)).strftime('%Y%m%d')
        history = tencent_history(code, position['type'], beginning, expected.replace('-', ''))
    except (OSError, ValueError, TypeError, OverflowError, RuntimeError):
        return {**draft, 'reason': f'日线证据待更新至 {expected}，本次无法确认退出价位'}
    return assess(history, '腾讯公开历史日线')


def _classification(values):
    if values is None:
        return {}
    if not isinstance(values, dict):
        raise ValueError('行业分类和依据需一起核对')
    sector, source = values.get('sector'), values.get('source')
    if (not isinstance(sector, str) or not 0 < len(sector.strip()) <= 40 or not isinstance(source, str)
            or any(ord(char) < 32 for char in sector.strip())):
        raise ValueError('行业分类需在40字以内，并填写来源链接')
    source = source.strip()
    if not source or len(source) > 2048 or any(char.isspace() or ord(char) < 32 for char in source):
        raise ValueError('请输入可核对的 HTTPS 分类来源链接')
    try:
        link = urlsplit(source)
        if link.scheme != 'https' or not link.hostname or link.username is not None or link.password is not None:
            raise ValueError
    except ValueError:
        raise ValueError('请输入可核对的 HTTPS 分类来源链接') from None
    return {'sector': sector.strip(), 'sector_source': source}


def adopt_exit_plan(state, code, suggestion, now, *, classification=None):
    """Apply a server-verified proposal under the caller's paper-ledger lock."""
    clock = _clock(now)
    position, prior = _holding(state, code)
    if (not isinstance(suggestion, dict) or suggestion.get('code') != code
            or suggestion.get('position_revision') != _fingerprint(position, prior)
            or suggestion.get('draft_day') != clock.date().isoformat()):
        raise ValueError('模拟持仓或计划已变化，请重新预览')
    category = _classification(classification)
    if suggestion.get('status') == 'preserved':
        if not category or suggestion.get('classification_allowed') is not True:
            raise ValueError('已有退出价位，仅可补录有来源的行业分类')
        return _save_plan(state, code, prior, {**prior, **category}, clock, 'paper_exit_classified')
    if suggestion.get('adoptable') is not True or suggestion.get('status') != 'ready':
        raise ValueError('当前草案待核验，暂不可采用')
    if position.get('opening_inventory') is not True or any(key in prior for key in (*PRICE_FIELDS, *EXECUTION_FIELDS)):
        raise ValueError('当前模拟持仓已有原始风险资料，不能覆盖')
    asof = suggestion.get('asof')
    try:
        day = date.fromisoformat(asof)
    except (TypeError, ValueError):
        raise ValueError('退出草案缺少完整日线来源日期') from None
    latest = _latest_completed(effective_calendar(state), clock)
    if day > clock.date() or (latest and latest > asof) or (day == clock.date() and clock.time() < time(15, 5)):
        raise ValueError('已有更新的完整交易日，请重新核验计划')
    draft_plan = suggestion['plan']
    prices = validate_plan(draft_plan)
    plan = {
        **prior, **prices, **category,
        'initial_stop_loss': prices['stop_loss'], 'source_asof': asof,
        'reference_kind': 'remaining_position_snapshot',
        'suggestion_method': draft_plan['suggestion_method'],
        'strategy_version': '1.0', 'legacy_exit_only': True, 'setup_verified': False,
    }
    return _save_plan(state, code, prior, plan, clock, 'paper_exit_plan_adopted')


def _save_plan(state, code, prior, plan, clock, kind):
    if prior != plan:
        state['plans'][code] = plan
        state['events'].append({'kind': kind, 'at': clock.isoformat(), 'code': code,
                                'before': deepcopy(prior), 'after': deepcopy(plan)})
    return deepcopy(plan)
