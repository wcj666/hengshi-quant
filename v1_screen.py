"""Display the verified V1 scan and its independent live-entry status."""
from datetime import datetime, time, timedelta
import json
import math
import re

from quote_health import parse_provider_time
from strategy_setup import evaluate_entry
from strategy_runtime import CST
from strategy_v1 import asset_type_for, enabled


PRICE_FIELDS = ('trigger_price', 'entry_price', 'stop_loss', 'take_profit_1', 'take_profit_2')
EXCLUDED_ETF_TERMS = ('杠杆', '分级', '反向', '债券', '货币', '原油', '黄金ETF')


def _verified_setups(records, asof):
    seen = set()
    for record in records:
        code = str(record.get('股票代码', '')).zfill(6)
        kind = asset_type_for(code, record)
        name = str(record.get('股票名称') or code)
        if record.get('日期') != asof or code in seen or str(record.get('V1形态通过')).lower() != 'true':
            continue
        if kind == 'stock':
            if not re.fullmatch(r'(?:00|60)\d{4}', code):
                continue
        elif kind == 'etf':
            if not re.fullmatch(r'(?:15|51|56|58)\d{4}', code) or any(term in name for term in EXCLUDED_ETF_TERMS):
                continue
        else:
            continue
        try:
            setup = json.loads(record['V1形态证据'])
            if (setup.get('version') != '1.0' or setup.get('valid') is not True or setup.get('eligible') is not True
                    or setup.get('signal_date') != asof or setup.get('blockers')):
                continue
            prices = {key: float(setup['levels'][key]) for key in PRICE_FIELDS}
            close = float(record['收盘'])
            pct = float(record['涨跌幅%'])
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        if not all(map(math.isfinite, (*prices.values(), close, pct))) or close <= 0:
            continue
        if not 0 < prices['stop_loss'] < prices['trigger_price'] <= prices['entry_price'] < prices['take_profit_1'] < prices['take_profit_2']:
            continue
        seen.add(code)
        yield {**prices, 'code': code, 'name': name, 'asset_type': kind, 'asof': asof, 'close': close, 'pct': pct}, setup


def build_screen(cfg, meta, records, snapshot, *, expected_day, now=None, running=False):
    clock = now or datetime.now(CST)
    report = meta.get('v1_screen') or {}
    result = {'status': 'awaiting_scan', 'message': '等待联网筛查最近交易日的完整日线。',
              'asof': None, 'rows': [], 'eligible_count': 0, 'executable_count': 0,
              'scanned_count': 0, 'universe_count': None,
              'coverage_complete': False}
    if running:
        result.update(status='scan_running', message='正在筛查 V1 形态，完成后更新。')
        return result
    if not enabled(cfg):
        result.update(status='disabled', message='V1 策略尚未启用。')
        return result
    if meta.get('scan_ok') is False:
        result.update(status='scan_failed', message=meta.get('failure') or '本次联网筛查失败。')
        return result
    if not expected_day or meta.get('mode') != 'live' or meta.get('scan_ok') is not True:
        return result
    asof = report.get('asof') or meta.get('verified_asof')
    if asof != expected_day:
        return result
    result.update(asof=asof, scanned_count=report.get('scanned_count', meta.get('verified_count', 0)),
                  universe_count=report.get('universe_count'), coverage_complete=report.get('coverage_complete') is True)
    gate = report.get('market_gate')
    if gate == 'blocked':
        result.update(status='market_blocked', message=report.get('market_reason') or '沪深300未过 V1 市场闸门。')
        return result
    if gate == 'unknown':
        result.update(status='benchmark_unverified', message=report.get('market_reason') or '沪深300日线待核验。')
        return result
    if gate != 'pass':
        result.update(message='请联网执行一次新版 V1 筛查。')
        return result

    quotes = {str(row.get('code')): row for row in snapshot.get('quotes', []) if isinstance(row, dict)}
    held = {str(row['code']).zfill(6) for row in cfg.get('positions', []) if int(row.get('quantity', 0)) > 0}
    for item, setup in _verified_setups(records, asof):
        code = item['code']
        plan = (cfg.get('trade_plans') or {}).get(code) or {}
        quote = quotes.get(code) or {}
        one_lot = None
        if code in held:
            status, reasons, size = '已持有', ['V1 不在已有仓位上加仓'], None
        elif plan.get('setup_verified') is not True or plan.get('signal_date') != asof:
            status, reasons, size = '待生成并审核计划', ['请在自选分析核验公告、行业、除权和压力空间并保存计划'], None
        else:
            eval_quote = {'asset_type': item['asset_type'], **quote} if quote else {'asset_type': item['asset_type']}
            check = evaluate_entry(cfg, code, eval_quote, snapshot, setup=setup, now=clock)
            one_lot = (check.get('entry_economics') or {}).get('one_lot')
            size = check.get('max_buy_shares')
            ready = check['allowed'] and type(size) is int and size >= 100
            status = '可入场复核' if ready else '入场待核'
            reasons = check['blockers']
            if not ready:
                size = None
        deadline = None
        if size is not None:
            finished = parse_provider_time(snapshot.get('fetch_finished_at'))
            provider = parse_provider_time(quote.get('source_timestamp'))
            session_end = time(11, 30) if clock.hour < 12 else time(15)
            deadline = min(finished + timedelta(seconds=45), provider + timedelta(seconds=90),
                           datetime.combine(clock.date(),session_end,CST))
            if deadline <= clock:
                status, reasons, size, deadline = '入场待核', ['当前报价或交易时段已结束'], None, None
        item.update(entry_status=status, entry_reason='；'.join(reasons) or '价格和账户约束通过，请核对券商委托信息',
                    can_buy_now=size is not None, max_buy_shares=size, one_lot=one_lot,
                    expires_at=deadline.isoformat() if deadline else None)
        result['rows'].append(item)
    result['rows'].sort(key=lambda row: (not row['can_buy_now'], row['code']))
    result['eligible_count'] = len(result['rows'])
    result['executable_count'] = sum(row['can_buy_now'] for row in result['rows'])
    if result['coverage_complete']:
        result.update(status='ready', message='完整 V1 形态已筛查。' if result['rows'] else '本次范围内暂无通过完整 V1 形态的股票。')
    else:
        result.update(status='scan_incomplete', message='尚有证券日线待核验。同一交易日再次执行可继续筛查。')
    return result
