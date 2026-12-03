"""Next-session candidates from completed, date-verified daily scans."""

from datetime import date, datetime, time
import math
import re

from account_snapshot import holding_codes
from daily_observe import select_research
from quote_health import parse_provider_time
from strategy_runtime import CST
from strategy_v1 import asset_type_for, enabled
from v1_screen import _verified_setups


MAX_PICKS = 5


def _average_turnover(setup):
    try:
        amount = float((setup.get('evidence') or {}).get('amount20', 0))
    except (AttributeError, TypeError, ValueError):
        return 0
    return amount if math.isfinite(amount) and amount > 0 else 0


def _eligible_records(records, cfg, expected_day):
    excluded = holding_codes(cfg) | {str(code).zfill(6) for code in cfg.get('daily_excludes', [])}
    for row in records:
        if not isinstance(row, dict) or row.get('日期') != expected_day:
            continue
        code = str(row.get('股票代码', '')).zfill(6)
        name = str(row.get('股票名称') or '').strip()
        if (code not in excluded and re.fullmatch(r'(?:00|60)\d{4}', code)
                and asset_type_for(code, row) == 'stock' and name and not re.search(r'ST|退', name, re.IGNORECASE)):
            yield row


def build_after_close_picks(cfg, meta, records, *, expected_day, calendar, now, running=False):
    """Rank completed stock setups without conferring a live entry permission."""
    result = {
        'status': 'awaiting_scan', 'message': '等待最近交易日的已核验盘后扫描。',
        'asof': None, 'next_session': None, 'generated_at': None, 'coverage_complete': False,
        'scanned_count': 0, 'universe_count': None, 'market_gate': None, 'market_reason': None,
        'plan_count': 0, 'rows': [],
    }
    if running:
        return {**result, 'status': 'scan_running', 'message': '正在复核完整日线，扫描完成后更新。'}
    if not enabled(cfg):
        return {**result, 'status': 'disabled', 'message': '请启用波段策略后生成次日候选。'}
    if not expected_day or expected_day not in calendar:
        return {**result, 'status': 'calendar_unverified', 'message': '最近完整交易日尚未核验。'}
    next_session = min((day for day in calendar if day > expected_day), default=None)
    if not next_session:
        return {**result, 'status': 'calendar_unverified', 'message': '下一交易日尚未核验。'}
    result.update(next_session=next_session)
    if now >= datetime.combine(date.fromisoformat(next_session), time(15), CST):
        return {**result, 'status': 'expired', 'message': '上期候选已到期，等待新一轮盘后扫描。'}
    if meta.get('mode') == 'live' and meta.get('scan_ok') is False:
        return {**result, 'status': 'scan_failed', 'message': '最近一次联网扫描失败，可重新执行扫描。'}
    report = meta.get('v1_screen')
    stamp = parse_provider_time(meta.get('generated_at'))
    earliest = datetime.combine(date.fromisoformat(expected_day), time(15, 5), CST)
    if (meta.get('mode') != 'live' or meta.get('scan_ok') is not True or not isinstance(report, dict)
            or report.get('asof') != expected_day or meta.get('verified_asof') != expected_day
            or stamp is None or not earliest <= stamp <= now):
        return result

    scanned = report.get('scanned_count', 0)
    universe = report.get('universe_count')
    complete = (report.get('coverage_complete') is True and type(scanned) is int
                and type(universe) is int and 0 < universe <= scanned)
    gate = report.get('market_gate')
    result.update(asof=expected_day, generated_at=meta['generated_at'], scanned_count=scanned,
                  universe_count=universe, coverage_complete=complete, market_gate=gate,
                  market_reason=report.get('market_reason'))

    valid_rows = list(_eligible_records(records, cfg, expected_day))
    ranked = []
    if gate == 'pass':
        approved = {str(code).zfill(6) for code in report.get('eligible_codes') or []}
        ranked = [(item, setup) for item, setup in _verified_setups(valid_rows, expected_day)
                  if item['code'] in approved]
        ranked.sort(key=lambda pair: (-_average_turnover(pair[1]), pair[0]['code']))
    primary = [
        {**item, 'kind': 'setup', 'kind_label': '次日待核', 'can_buy_now': False,
         'reasons': ['完整日线形态和价格区间已通过核验', '次日仍须审核计划并核对实时价格和账户风控']}
        for item, _ in ranked[:MAX_PICKS]
    ]
    primary_codes = {row['code'] for row in primary}
    remaining = MAX_PICKS - len(primary)
    reserves = select_research(
        (row for row in valid_rows if str(row['股票代码']).zfill(6) not in primary_codes),
        cfg, expected_day=expected_day,
    )[:remaining] if remaining else []
    rows = primary + [{**row, 'kind': 'research', 'kind_label': '仅观察'} for row in reserves]
    result.update(plan_count=len(primary), rows=[{**row, 'rank': rank} for rank, row in enumerate(rows, 1)])

    if gate == 'blocked':
        return {**result, 'status': 'market_blocked', 'message': '市场条件未通过。榜单只展示研究观察。'}
    if gate != 'pass':
        return {**result, 'status': 'benchmark_unverified', 'message': '市场条件待核验。榜单只展示研究观察。'}
    if primary:
        result.update(status='ready', message='次日按触发区间复核形态候选。')
    elif reserves:
        result.update(status='research_only', message='已复核样本中暂无通过完整形态的候选。')
    else:
        result.update(status='no_candidates', message='本次已复核样本中没有符合条件的标的。')
    return result
