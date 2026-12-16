"""Rank research candidates without treating a score as permission to trade."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from math import isfinite, log1p
from pathlib import Path
from threading import Lock, Thread
from time import monotonic

from daily_observe import select_research
from live_daily_observe import RISK_NAME, STOCK_CODE
from market_pulse import _intraday_volume_fraction, resolve_tiered_market_gate, verified_pulse_score
from quote_health import parse_provider_time
from sector_fund_flow import (
    BOARD_CACHE_TTL_SECONDS,
    BOARDS_CACHE_FILE,
    canonical_industry_name,
    load_saved_snapshot,
    sector_snapshot_fresh,
)
from strategy_runtime import CST, read, write


BOARD_RETRY_SECONDS = 600
DABAN_MIN_AMOUNT = 200_000_000.0
DABAN_MIN_PRICE = 5.0
DABAN_MAX_PRICE = 25.0
DABAN_BROKEN_CAP = 20
DABAN_SENTIMENT_FLOOR = 60
DABAN_MIN_LIMIT_UP = 25
DABAN_MAX_LIMIT_DOWN = 10
LEADER_BROKEN_CAP = 25
LEADER_SENTIMENT_FLOOR = 60
BOARD_CACHE = 'recommendation_industries.json'
PATTERN_CACHE = 'recommendation_patterns.json'
PATTERN_RETRY_SECONDS = 300
PATTERN_SCAN_LIMIT = 180
PATTERN_MIN_CACHE_COUNT = 50
PATTERN_MIN_LIVE_UNIVERSE = 20
PATTERN_MIN_AMOUNT = 100_000_000.0
SHORT_MIN_AMOUNT = 150_000_000.0
PATTERN_ANCHOR_CODES = (
    '002422', '600276', '601888', '600887', '600930', '300124', '600031', '000858',
    '002475', '601138', '000063', '000977', '600584', '002156', '002371', '603501',
    '002463', '300308', '300502', '002050', '601689', '002028', '600406', '300750',
    '300274', '000338', '002594', '601899', '603993', '600362', '600309', '600426',
    '600893', '600760', '600036', '601318', '300059', '300760', '603259', '002230',
)


def _number(value):
    try:
        result = float(value)
        return result if isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _metric(label, value, unit=''):
    return {'label': label, 'value': f'{value:g}{unit}' if value is not None else None}


def _card(label, principle, status, tone, headline, action, source, asof, metrics, criteria, candidates):
    return dict(label=label, principle=principle, status=status, tone=tone, headline=headline, action=action,
                source=source, asof=asof, metrics=metrics, criteria=criteria, candidates=candidates)


def _live_candidate(row, reason, details=(), *, tradeable=True, price_kind='live'):
    fields = ('code', 'name', 'price', 'pct', 'amount', 'ask_price', 'upper_limit', 'source_timestamp')
    price = _number(row.get('price'))
    cand = {key: row.get(key) for key in fields} | {
        'price_kind': price_kind,
        'tradeable': bool(tradeable and price_kind == 'live'),
        'reason': reason,
        'details': list(details),
    }
    if price_kind == 'review':
        cand['review_only'] = True
    if price is not None and price > 0:
        cand['one_lot_cost'] = round(price * 100.0, 2)
    if _number(row.get('pe_ttm')) is not None:
        cand['pe_ttm'] = round(float(row['pe_ttm']), 2)
    if _number(row.get('float_cap_yi')) is not None:
        cand['float_cap_yi'] = round(float(row['float_cap_yi']), 1)
    return cand


def _held_codes(cfg):
    return {str(p.get('code', '')).zfill(6) for p in (cfg or {}).get('positions') or []
            if int(p.get('quantity', 0) or 0) > 0}


def _account_equity_estimate(cfg):
    if not isinstance(cfg, dict):
        return None
    snap = cfg.get('broker_snapshot') or {}
    for raw in (snap.get('total_assets'), cfg.get('baseline_equity')):
        val = _number(raw)
        if val is not None and val > 0:
            return val
    return None


def _vol_frac(now):
    if now is None:
        return 1.0
    vf = _intraday_volume_fraction(now)
    return max(0.25, min(1.0, vf)) if vf else 1.0


def _lookup_sector_row(sector_stats, sector):
    if not sector or not sector_stats:
        return None
    if sector in sector_stats:
        return sector_stats[sector]
    canon = canonical_industry_name(sector)
    return sector_stats.get(canon) if canon else None


def _is_20cm(code):
    return str(code).startswith(('30', '688'))


def _turnover_score(turnover, *, peak_lo=5.0, peak_hi=15.0, max_pts=20.0):
    if turnover is None or turnover <= 0:
        return 0.0
    if peak_lo <= turnover <= peak_hi:
        return max_pts
    if turnover < peak_lo:
        return max_pts * (turnover / peak_lo)
    return max(max_pts * 0.35, max_pts - (turnover - peak_hi) * (max_pts * 0.04))


def _short_score_and_filter(rows, held, *, output=None, now=None, maps=()):
    """Filter out high-chase / fading-spike / below-VWAP / illiquid names and rank with sector resonance."""
    has_real_amount = any((_number(r.get('amount')) or 0) >= 1_000_000 for r in rows)
    vf = _vol_frac(now)
    min_amount = SHORT_MIN_AMOUNT * (0.6 if (now is not None and (now.hour * 60 + now.minute) < 600) else 1.0)
    sector_stats, sector_note = (_sector_snapshot_map(output, now)
                                 if output is not None and now is not None else ({}, ''))
    ranked = []
    for row in rows:
        code = str(row.get('code', '')).zfill(6)
        if code in held:
            continue
        pct = _number(row.get('pct'))
        price = _number(row.get('price'))
        amount = _number(row.get('amount')) or 0.0
        turnover = _number(row.get('turnover'))
        if pct is None or price is None or price <= 0:
            continue
        max_pct = 12.0 if _is_20cm(code) else 7.5
        min_pct = 2.0 if _is_20cm(code) else 1.5
        if not (min_pct <= pct <= max_pct):
            continue
        if has_real_amount and amount < min_amount:
            continue
        opened = _number(row.get('open'))
        high = _number(row.get('high'))
        vwap = _number(row.get('vwap'))
        if opened and price < opened * 0.995:
            continue
        if vwap and price < vwap * 0.992:
            continue
        pullback = ((high - price) / high * 100.0) if (high and high > price) else 0.0
        if high and pullback > 2.8:
            continue
        est_amount = amount / vf if vf < 0.98 else amount
        est_turn = (turnover / vf) if (turnover is not None and vf < 0.98) else turnover
        center = 5.75 if _is_20cm(code) else 3.75
        pct_score = max(12.0, 28.0 - abs(pct - center) * 3.0)
        tape_score = max(0.0, 28.0 - pullback * 11.0)
        if opened and price >= opened:
            tape_score += 6.0
        if vwap and price >= vwap:
            tape_score += 5.0
        turn_score = _turnover_score(est_turn, peak_lo=5.0, peak_hi=15.0, max_pts=18.0)
        liq_score = min(11.0, log1p(est_amount / 100_000_000.0) * 4.5) if has_real_amount else 6.0
        sector = next((m.get(code) for _, m in maps if m.get(code)), None)
        srow = _lookup_sector_row(sector_stats, sector)
        sec_score = 0.0
        sector_net_yi = None
        is_mainline = False
        details = [f'甜点涨幅 {pct:+.2f}%']
        if high:
            details.append(f'距日高回撤 {pullback:.1f}%')
        if vwap:
            details.append(f'均价线 {vwap:.2f}（{"水上" if price >= vwap else "贴近"}）')
        if turnover is not None and turnover > 0:
            details.append(f'换手率 {turnover:.1f}%')
        if srow:
            chg = _number(srow.get('change_pct'))
            flow = _number(srow.get('net_yi'))
            sector_net_yi = flow
            if chg is not None and flow is not None:
                if chg > 0 and flow > 0:
                    sec_score = 14.0
                    is_mainline = True
                    details.append(f'{sector}主线净流入（{chg:+.2f}% / {flow:+.1f}亿）')
                elif chg < -0.5 or flow < -5.0:
                    sec_score = -10.0
                    details.append(f'{sector}资金偏弱（{flow:+.1f}亿）')
        if has_real_amount:
            details.append(f'1手约 {price * 100:.0f}元 · 成交额 {amount / 1e8:.2f} 亿')
        score = round(pct_score + tape_score + turn_score + liq_score + sec_score, 2)
        extra = {'sector': sector or None, 'sector_net_yi': sector_net_yi, 'is_mainline': is_mainline}
        ranked.append((score, turnover or 0.0, -pullback, pct, amount, code, row, details, extra))
    ranked.sort(key=lambda item: (-item[0], -item[1], -item[2], -item[3], -item[4], item[5]))
    return [(item[6], item[7], item[0], item[8]) for item in ranked[:5]]


def _short(live, pulse, gate, cfg=None, *, output=None, now=None, maps=(), review_mode=False, tiered_gate=None):
    held = _held_codes(cfg)
    eligible_rows = live.get('eligible_rows')
    pk = 'review' if review_mode else 'live'
    if eligible_rows:
        selected = _short_score_and_filter(eligible_rows, held, output=output, now=now, maps=maps)
        candidates = [{**_live_candidate(row, '甜点涨幅且站稳均价线，卖一有挂单且未封板', details,
                                         tradeable=not review_mode, price_kind=pk),
                       'score': score, **extra}
                      for row, details, score, extra in selected]
    else:
        candidates = [_live_candidate(row, '当日涨幅靠前，卖一有挂单，最新价与卖一价均低于涨停价',
                                      tradeable=not review_mode, price_kind=pk)
                      for row in live['shortlist'] if str(row.get('code', '')).zfill(6) not in held]
    active = live['phase'] == 'live'
    tg_tier = (tiered_gate or {}).get('tier')
    cautious = tg_tier == 'cautious'
    pending = (tg_tier == 'unknown') if tg_tier else (gate not in ('pass', 'blocked') or _number(pulse.get('score')) is None)
    weak = (tg_tier == 'blocked') if tg_tier else (gate == 'blocked' or pulse.get('tier') in ('cold', 'freeze'))
    if (pending or weak or cautious or review_mode) and (active or review_mode):
        for cand in candidates:
            cand['tradeable'] = False
    if review_mode:
        status = 'review'
        market_note = f'休市复盘参考（基于最近盘口快照，不可直接下单）· {live["status"]}'
        action = '当前为非交易时段，以下为最近一次完整盘口快照复盘标的，请纳入自选并在次日开盘后重新核验盘口。'
        tone = 'watch'
    else:
        status = ('watch' if pending or weak or cautious or not candidates else 'ready') if active else 'closed'
        if live['phase'] in ('waiting', 'unavailable'):
            status = 'unavailable'
        market_note = ('熊市/高风险硬锁 · 盘中强势仅供观察' if weak and active else
                       '震荡轻仓低吸档（≤35%）· 短线追高暂停，优先看底分型/回调再涨' if cautious and active else live['status'])
        if active and pending:
            market_note = '大盘待核验 · 个股盘口仅供观察'
        if active and live.get('coverage_partial'):
            market_note += ' · 部分行情批次缺失'
        action = ('等待下一个可核验的连续竞价时段。' if not active else
                  '暂停新增，等大盘情绪和趋势扫描核验后再评估。' if pending else
                  '触发熊市/高风险硬锁（0新增），暂停追涨，仅观察前排承接。' if weak else
                  '当前为震荡轻仓低吸档（总仓 ≤35%），禁用短线追高，请切至「底分型 / 回调再涨」低吸。' if cautious else
                  '顺风全开 · 优先看板块主线净流入且回踩不破均价线的甜点票，再核对盘口与交易计划。')
        tone = 'risk' if weak and active else ('watch' if cautious and active else ('good' if status == 'ready' else 'muted'))
    return _card('短线', '短线看资金是否持续承接，先控制追高与回撤幅度，再叠加均价线支撑与板块资金共振。',
                 status, tone,
                 market_note, action, live['source'], live.get('asof'),
                 [_metric('近期有效报价', live.get('universe_count') if (active or review_mode) else None, '只'),
                  _metric('符合盘口条件', live.get('eligible_count') if (active or review_mode) else None, '只')],
                 ['剔除已持仓、ST/退市及临近涨停追高标的（主板 +1.5%~+7.5%，20cm +2%~+12%）。',
                  '过滤跌破分时均价线（VWAP）、跌破开盘价或冲高回撤 >2.8% 的诱多票，成交额按时段动态归一。',
                  '叠加同花顺板块资金流主线共振加分，卖一须有挂单且低于涨停价。'], candidates)


def _fundamental_profile(output, code, now):
    item = read(Path(output) / 'fundamentals_cache' / f'{code}.json')
    checked_at = parse_provider_time(item.get('fetched_at'))
    ttl = 7 * 86400 if item.get('has_financials', True) else 21600
    if not item.get('available') or not checked_at or not 0 <= (now - checked_at).total_seconds() < ttl:
        return None, None, ['财报和估值待核验。']
    period = item.get('report_period')
    growth = _number(item.get('profit_yoy')) if period else None
    pe = _number(item.get('pe_ttm'))
    notes = [f'财报期 {period} 净利同比 {growth:+.2f}%' if growth is not None else '盈利增速待核验。',
             f'缓存 PE（TTM）{pe:.2f} 倍' if pe is not None and pe > 0 else 'PE 估值待核验。']
    return growth, pe, notes


def _current_research(rows, live, *, output=None, now=None, cfg=None):
    held = _held_codes(cfg)
    quotes = {row['code']: row for row in live.get('fresh_rows', [])}
    matched = []
    for row in rows:
        code = row['code']
        if code in held or code not in quotes:
            continue
        q = quotes[code]
        if not -4 <= q['pct'] <= 8:
            continue
        fund_adj = 0.0
        q_pe = _number(q.get('pe_ttm'))
        if output is not None and now is not None:
            growth, pe, _ = _fundamental_profile(output, code, now)
            eff_pe = q_pe if q_pe is not None else pe
            if growth is not None:
                if growth >= 15.0:
                    fund_adj += 1.5
                elif growth > 0:
                    fund_adj += 0.8
                elif growth <= -25.0:
                    fund_adj -= 2.0
            if eff_pe is not None:
                if eff_pe <= 0:
                    fund_adj -= 2.0
                elif 0 < eff_pe <= 45.0:
                    fund_adj += 0.5
        elif q_pe is not None:
            if q_pe <= 0:
                fund_adj -= 2.0
            elif 0 < q_pe <= 45.0:
                fund_adj += 0.5
        rs_bonus = 0.0
        rs_val = _number(row.get('rs_20_excess_pct'))
        if rs_val is not None:
            rs_bonus = max(-1.5, min(2.0, rs_val / 10.0))
        intraday_adj = 0.0
        q_pct = _number(q.get('pct'))
        if q_pct is not None:
            if -2.5 <= q_pct <= 2.5:
                intraday_adj += 0.6
            elif 2.5 < q_pct <= 4.5:
                intraday_adj += 0.3
            elif q_pct > 5.0 or q_pct < -3.0:
                intraday_adj -= 0.8
        q_price = _number(q.get('price'))
        q_open = _number(q.get('open'))
        q_high = _number(q.get('high'))
        if q_price and q_open and q_high and q_high > 0:
            pb = max(0.0, (q_high - q_price) / q_high * 100.0)
            if q_price >= q_open and pb <= 1.2:
                intraday_adj += 0.5
            elif pb > 3.0:
                intraday_adj -= 0.6
        q_turn = _number(q.get('turnover'))
        if q_turn is not None and 1.5 <= q_turn <= 10.0:
            intraday_adj += 0.4
        rank_score = round(float(row['total_score']) + fund_adj + rs_bonus + intraday_adj, 2)
        matched.append((rank_score, row, q))
    matched.sort(key=lambda pair: (-pair[0], -pair[1]['total_score'], -pair[2]['amount'],
                                   -pair[2]['pct'], pair[1]['code']))
    return [({**row, '_rank_score': rank_score}, q) for rank_score, row, q in matched[:40]]


def _research_row(row, quote, output, now, sector=None, extra_details=(), *, price_kind='live', sector_net_yi=None, is_mainline=False):
    _, _, fund_notes = _fundamental_profile(output, row['code'], now)
    details = list(row['reasons'][1:])
    rs_val = _number(row.get('rs_20_excess_pct'))
    if rs_val is not None:
        details.append(f'20日相对沪深300：{rs_val:+.2f}%')
    details.extend(fund_notes)
    details.extend(extra_details)
    px = _number(quote.get('price'))
    display_score = row.get('_rank_score', row['total_score'])
    cand = {'code': row['code'], 'name': quote['name'], 'sector': sector, 'price': quote['price'],
            'pct': quote['pct'], 'amount': quote['amount'], 'score': display_score,
            'reason': f'日线趋势基准 {row["asof"]} · {row["reasons"][0]}',
            'details': details,
            'tradeable': False, 'price_kind': price_kind, 'source_timestamp': quote['source_timestamp'],
            'sector_net_yi': sector_net_yi, 'is_mainline': bool(is_mainline)}
    if price_kind == 'review':
        cand['review_only'] = True
    if px is not None and px > 0:
        cand['one_lot_cost'] = round(px * 100.0, 2)
    return cand


def _research_status(live, baseline):
    if live['phase'] in ('break', 'closed', 'auction'):
        return 'closed', live['status']
    if live['phase'] != 'live':
        return 'unavailable', live['status']
    if not baseline:
        return 'unavailable', '等待最近完整日线的趋势扫描'
    return 'watch', None


def _mid(research, output, now, live, baseline, *, maps=(), pulse=None, review_mode=False, tiered_gate=None):
    sector_stats, _ = _sector_snapshot_map(output, now) if output is not None and now is not None else ({}, '')
    pk = 'review' if review_mode else 'live'
    candidates = []
    for row, quote in research[:5]:
        code = row['code']
        sector = next((m.get(code) for _, m in maps if m.get(code)), None)
        srow = _lookup_sector_row(sector_stats, sector)
        sec_net = _number(srow.get('net_yi')) if srow else None
        sec_chg = _number(srow.get('change_pct')) if srow else None
        is_mainline = bool(sec_net is not None and sec_net > 0 and sec_chg is not None and sec_chg > 0)
        extra = ([f'{sector}主线净流入 {sec_net:+.1f}亿'] if is_mainline else [])
        candidates.append(_research_row(row, quote, output, now, sector=sector, extra_details=extra,
                                        price_kind=pk, sector_net_yi=sec_net, is_mainline=is_mainline))
    tg_tier = (tiered_gate or {}).get('tier')
    cautious = tg_tier == 'cautious'
    weak = (tg_tier == 'blocked') if tg_tier else ((pulse or {}).get('tier') in ('cold', 'freeze'))
    if review_mode and baseline:
        status = 'review'
        headline = f'休市复盘参考（基于日线基准 {baseline} 与最近盘口快照）'
        action = '非交易时段仅作中线复盘，打开个股诊断核对盈利质量、现金流与估值。'
        asof = live.get('asof')
        tone = 'watch'
    else:
        status, waiting = _research_status(live, baseline)
        if waiting:
            headline = waiting
        elif weak:
            headline = '熊市/高风险硬锁 · 中线趋势标的先观察等待企稳'
        elif cautious:
            headline = '震荡轻仓低吸档（总仓 ≤35% · 单笔 0.5×）· 精选高 RS 与盈利质量回调低吸'
        elif candidates:
            headline = '完整日线趋势通过 · 按盘中行情、RS与基本面质量复筛'
        else:
            headline = '当前暂无同时满足日线与盘中条件的标的'
        action = ('触发熊市/高风险硬锁（0新增），先核对盈利质量与估值等大盘企稳。' if weak and not waiting else
                  '当前处于震荡试错档，总仓严控 ≤35%、单笔风险减半，回调企稳再分批介入。' if cautious and not waiting else
                  '打开个股诊断核对盈利变化、现金流和估值，回调后再评估趋势是否维持。' if not waiting else None)
        asof = live.get('asof') if not waiting else None
        tone = 'risk' if weak and status == 'watch' else ('watch' if status == 'watch' else 'muted')
    return _card('中线', '价格可拆成每股盈利 × 市盈率，中线要核对盈利质量、估值和 20 日相对强弱，并用趋势确认。',
                 status, tone, headline, action,
                 '衡势完整日线 · 腾讯当前盘口', asof,
                 [_metric('通过盘中复筛', len(research) if (asof is not None) else None, '只')],
                 ['20 日均线向上且高于 60 日均线，兼容 VCP/3日缩量回调与强 RS 加分。',
                  '20 日平均成交额至少 1 亿元，当前涨跌幅须在 −4% 至 +8% 且剔除已持仓。',
                  '盈利正增长与合理估值加分，亏损或大幅下滑标的降权排序，展示与排序一致的综合分。'], candidates)


def _daban_score_and_filter(rows, held, excluded, pulse, *, output=None, now=None, maps=(), supportive=True, price_kind='live'):
    """Select 5-25 RMB mainboard near-limit-up stocks with tight tape, float cap, liquidity, and sector resonance."""
    has_real_amount = any((_number(r.get('amount')) or 0) >= 1_000_000 for r in rows)
    vf = _vol_frac(now)
    min_amount = DABAN_MIN_AMOUNT * (0.65 if (now is not None and (now.hour * 60 + now.minute) < 600) else 1.0)
    pools = (pulse or {}).get('leader_pools') or {}
    prev_map = {str(r.get('code', '')).zfill(6): r for r in pools.get('previous') or [] if isinstance(r, dict)}
    broken_map = {str(r.get('code', '')).zfill(6): r for r in pools.get('broken') or [] if isinstance(r, dict)}
    sector_stats, sector_note = _sector_snapshot_map(output, now) if output is not None and now is not None else ({}, "板块资金待核验")

    ranked = []
    for row in rows:
        code = str(row.get('code', '')).zfill(6)
        name = str(row.get('name', ''))
        if (code in held or code in excluded or not code.startswith(('60', '00'))
                or not STOCK_CODE.fullmatch(code) or RISK_NAME.search(name)):
            continue
        pct = _number(row.get('pct'))
        price = _number(row.get('price'))
        upper = _number(row.get('upper_limit'))
        amount = _number(row.get('amount')) or 0.0
        if (pct is None or price is None or not (DABAN_MIN_PRICE <= price <= DABAN_MAX_PRICE)
                or upper is None or upper <= 0 or price >= upper):
            continue
        dist_pct = (upper - price) / upper * 100.0
        if pct < 6.5 or dist_pct > 3.5:
            continue
        if has_real_amount and amount < min_amount:
            continue
        opened = _number(row.get('open'))
        high = _number(row.get('high'))
        if opened and price < opened:
            continue
        pullback = ((high - price) / high * 100.0) if (high and high > price) else 0.0
        if high and pullback > 1.8:
            continue

        turnover = _number(row.get('turnover'))
        if code in prev_map:
            streak = prev_map[code].get('streak')
            kind_tag = f'昨{streak}板晋级冲板' if streak else '昨涨停晋级冲板'
            type_score = 10.0 + min(8.0, max(0, (streak or 1) - 1) * 3.0)
            reason = f'{kind_tag}，逼近涨停且承接紧密，卖一仍有挂单'
        elif code in broken_map:
            kind_tag = '炸板强回封'
            type_score = 9.0
            reason = '盘中炸板后紧贴日高承接，具备二次回封动能'
        else:
            kind_tag = '首板冲击'
            type_score = 5.0
            reason = '强势逼近涨停且回撤极小，卖一有挂单未封死'

        sector = ((prev_map.get(code) or {}).get('sector')
                  or (broken_map.get(code) or {}).get('sector')
                  or next((m.get(code) for _, m in maps if m.get(code)), None))
        sec_score = 0.0
        sec_net = None
        is_mainline = False
        details = [kind_tag, f'现价 {price:.2f}元（1手约 {price * 100:.0f}元）', sector_note, f'距涨停 {dist_pct:.2f}%（涨停价 {upper:.2f}）']
        if high:
            details.append(f'距日高回撤 {pullback:.2f}%')
        if turnover is not None and turnover > 0:
            details.append(f'换手率 {turnover:.1f}%')
        float_cap = _number(row.get('float_cap_yi'))
        cap_score = 0.0
        if float_cap is not None:
            if 20.0 <= float_cap <= 180.0:
                cap_score = 8.0
                details.append(f'流通市值 {float_cap:.0f}亿（中盘易封）')
            elif float_cap > 400.0:
                cap_score = -10.0
                details.append(f'流通市值 {float_cap:.0f}亿（大盘股偏沉）')
        srow = _lookup_sector_row(sector_stats, sector)
        if srow:
            chg = _number(srow.get('change_pct'))
            flow = _number(srow.get('net_yi'))
            sec_net = flow
            if chg is not None and flow is not None:
                if chg > 0 and flow > 0:
                    sec_score = 20.0
                    is_mainline = True
                    details.append(f'{sector}资金共振（{chg:+.2f}% / {flow:+.1f}亿）')
                elif chg < -0.5:
                    sec_score = -15.0
                    details.append(f'{sector}偏弱（{chg:+.2f}%），孤军冲板慎追')
        if has_real_amount:
            details.append(f'成交额 {amount / 1e8:.2f} 亿')
        details.append('卖一有挂单，封板确认前严控仓位' if supportive and price_kind == 'live' else '仅供观察，等待打板条件确认')

        prox_score = max(0.0, 34.0 - dist_pct * 9.5)
        tape_score = max(0.0, 24.0 - pullback * 12.0)
        turn_score = _turnover_score(turnover, peak_lo=5.0, peak_hi=20.0, max_pts=16.0)
        liq_score = min(10.0, log1p(amount / 100_000_000.0) * 3.5) if has_real_amount else 5.0
        score = round(type_score + sec_score + cap_score + prox_score + tape_score + turn_score + liq_score, 1)
        cand = _live_candidate(row, reason, details, tradeable=supportive, price_kind=price_kind)
        cand['sector'] = sector or None
        cand['sector_net_yi'] = sec_net
        cand['is_mainline'] = is_mainline
        cand['score'] = score
        ranked.append((score, -dist_pct, -pullback, turnover or 0.0, code, cand))
    ranked.sort(key=lambda item: (-item[0], -item[1], -item[2], -item[3], item[4]))
    return [item[5] for item in ranked[:5]], len(ranked)


def _daban(live, pulse, gate, excluded, *, output=None, now=None, maps=(), cfg=None, review_mode=False):
    active = live['phase'] == 'live'
    held = _held_codes(cfg)
    sentiment, broken_rate = _number(pulse.get('score')), _number(pulse.get('broken_rate_pct'))
    up, down = _number(pulse.get('limit_up')), _number(pulse.get('limit_down'))
    # Time-scaled minimum limit-up threshold during opening 30 min (<10:00) only.
    min_limit_up = DABAN_MIN_LIMIT_UP
    if now is not None and (now.hour * 60 + now.minute) < 600:
        min_limit_up = 15
    weak = bool(
        gate == 'blocked'
        or (broken_rate is not None and broken_rate > DABAN_BROKEN_CAP)
        or (sentiment is not None and sentiment < DABAN_SENTIMENT_FLOOR)
        or (up is not None and up < min_limit_up)
        or (down is not None and down >= DABAN_MAX_LIMIT_DOWN)
        or (up is not None and down is not None and down >= up)
        or pulse.get('tier') in ('cold', 'freeze')
    )
    pending = gate not in ('pass', 'blocked') or None in (sentiment, broken_rate, up, down)
    supportive = active and not weak and not pending
    eligible_rows = live.get('eligible_rows') or []
    pk = 'review' if review_mode else 'live'
    candidates, matched_count = (_daban_score_and_filter(
        eligible_rows, held, excluded, pulse, output=output, now=now, maps=maps,
        supportive=supportive, price_kind=pk,
    ) if (active or review_mode) and eligible_rows else ([], 0))
    equity = _account_equity_estimate(cfg)
    cap_hint = (f'单笔严控 ≤¥{min(10000, max(2500, int(equity * 0.25 / 500) * 500)):,}（≤25%仓）'
                if equity and equity < 80000 else '单笔严控 ≤20% 仓位')
    if review_mode:
        status = 'review'
        headline = f'休市复盘参考（基于最近冲板快照，不可直接下单）'
        action = f'非交易时段仅复盘冲板结构；次日开盘核验炸板率 ≤{DABAN_BROKEN_CAP}% 与主线共振后再评估，{cap_hint}。'
        tone = 'watch'
    else:
        status = ('watch' if pending or weak or not candidates else 'ready') if active else 'closed'
        if live['phase'] in ('waiting', 'unavailable'):
            status = 'unavailable'
        if not active:
            headline = live['status']
        elif pending:
            headline = '大盘待核验 · 冲板候选仅供观察'
        elif weak:
            headline = '打板环境偏弱 · 暂停追板'
        elif candidates:
            headline = '盘中冲板活跃 · 优先看板块共振前排'
        else:
            headline = '当前暂无同时满足冲板距离与承接条件的标的'
        if active and live.get('coverage_partial'):
            headline += ' · 部分行情批次缺失'
        action = ('等待下一个可核验的连续竞价时段。' if not active else
                  '暂停新增，等情绪、涨跌停统计和大盘趋势核验后再评估。' if pending else
                  f'弱市门控触发（炸板率 >{DABAN_BROKEN_CAP}% / 情绪 <{DABAN_SENTIMENT_FLOOR}分 / 涨停 <{min_limit_up}只 / 跌停 ≥{DABAN_MAX_LIMIT_DOWN}只或大盘拦截），暂停追板仅观察。' if weak else
                  f'优先选同板块资金共振、流通市值 20–180亿、距涨停 ≤2% 的主板前排；10:00 后再出手，{cap_hint}，次日不及预期 10:00 前离场。')
        tone = 'risk' if weak and active else ('good' if status == 'ready' else 'muted')
    return _card('打板', '小资金只做 5–25 元主板换手板，赚封板溢价与板块共振，叠加流通市值与分时段涨停门控，弱市坚决空仓停手。',
                 status, tone,
                 headline, action, '腾讯实时盘口 · 东方财富涨停／炸板池 · 板块资金流',
                 live.get('asof') if (active or review_mode) else None,
                 [_metric('冲板候选', matched_count if (active or review_mode) else None, '只'),
                  {'label': '涨停 / 跌停', 'value': f'{up:g} / {down:g}' if up is not None and down is not None else None},
                  _metric('炸板率', broken_rate, '%'),
                  _metric('大盘情绪', sentiment, '分')],
                 [f'仅限 5–25 元主板（60/00 开头），涨幅 ≥6.5% 且距涨停 ≤3.5%，优先流通市值 20–180 亿、卖一有挂单未封死。',
                  '剔除高开低走（现价低于开盘）、冲高回撤 >1.8%、时段归一后低成交额及已持仓/ST 标的。',
                  f'严控弱市门控：炸板率 >{DABAN_BROKEN_CAP}%、情绪 <{DABAN_SENTIMENT_FLOOR}分、分时段涨停 <{min_limit_up}只、跌停 ≥{DABAN_MAX_LIMIT_DOWN}只或大盘拦截时自动停板。'],
                 candidates)


def _sector_snapshot_map(output, now):
    snapshot = load_saved_snapshot(output)
    stamp = parse_provider_time(snapshot.get('asof')) if snapshot else None
    board_time = stamp.astimezone(CST).strftime('%m-%d %H:%M:%S') if stamp and stamp <= now else None
    if not sector_snapshot_fresh(snapshot, now):
        return {}, '板块资金待更新' + (f'（上次快照 {board_time}）' if board_time else '')
    rows = {}
    for row in snapshot.get('_all_industries') or []:
        if isinstance(row, dict) and row.get('name'):
            rows[row['name']] = row
            canon = canonical_industry_name(row['name'])
            if canon and canon not in rows:
                rows[canon] = row
    return rows, f'板块资金 {board_time}'


def _leader_candidates(pulse, live, excluded, *, supportive=True, output=None, now=None, maps=(), held=None, price_kind='live'):
    held = held or set()
    pools = pulse.get('leader_pools') or {}
    yesterday = {row['code']: row.get('streak') for row in pools.get('previous') or []}
    sealed_sector_counts = {}
    for srow in pools.get('sealed') or []:
        sec = canonical_industry_name(srow.get('sector'))
        if sec:
            sealed_sector_counts[sec] = sealed_sector_counts.get(sec, 0) + 1
    groups = ((pools.get('previous'), '上日涨停，符合当前盘口承接', 'previous'),
              (pools.get('broken'), '盘中炸板后承接未坏，接近回封观察', 'broken'))
    local_eligible = {row['code']: row for row in live.get('eligible_rows', [])}
    local_fresh = {row['code']: row for row in live.get('fresh_rows', [])}
    sector_stats, sector_note = _sector_snapshot_map(output, now) if output is not None and now is not None else ({}, "板块资金待核验")

    ranked = {}
    for group, evidence_text, kind in groups:
        for row in group or []:
            code, name = row['code'], row['name']
            if code in held or code in excluded or not STOCK_CODE.fullmatch(code) or RISK_NAME.search(name):
                continue
            q = local_eligible.get(code)
            divergence_low_buy = False
            if q is None and kind == 'previous' and code in local_fresh:
                cand_q = local_fresh[code]
                q_pct_raw = _number(cand_q.get('pct'))
                px_raw = _number(cand_q.get('price'))
                upper_raw = _number(cand_q.get('upper_limit'))
                opened_raw = _number(cand_q.get('open'))
                vwap_raw = _number(cand_q.get('vwap'))
                if (q_pct_raw is not None and -3.5 <= q_pct_raw <= 0.0
                        and px_raw and (not upper_raw or px_raw < upper_raw)
                        and (not opened_raw or px_raw >= opened_raw * 0.985)
                        and (not vwap_raw or px_raw >= vwap_raw * 0.99)):
                    q = cand_q
                    divergence_low_buy = True
            if q is None:
                continue
            px = _number(q.get('price'))
            opened = _number(q.get('open'))
            high = _number(q.get('high'))
            upper = _number(q.get('upper_limit'))
            if kind == 'broken':
                # Reject deep-fading broken-board dumps; keep only tight near-limit attempts.
                if opened and px and px < opened:
                    continue
                if upper and px and (upper - px) / upper * 100.0 > 3.0:
                    continue
                if high and px and (high - px) / high * 100.0 > 2.5:
                    continue
            elif not divergence_low_buy:
                if opened and px and px < opened * 0.99:
                    continue
                if high and px and (high - px) / high * 100.0 > 3.5:
                    continue

            sector = row.get('sector') or next((m.get(code) for _, m in maps if m.get(code)), None)
            canon_sec = canonical_industry_name(sector)
            sec_assists = sealed_sector_counts.get(canon_sec, 0) if canon_sec else 0
            sec_score = 0.0
            sec_net = None
            is_mainline = False
            streak = yesterday.get(code)
            q_pct = _number(q.get('pct')) or 0.0
            q_turn = _number(q.get('turnover'))
            pullback = ((high - px) / high * 100.0) if (high and px and high > px) else 0.0
            details = [sector_note] + ([f'昨日 {streak} 连板'] if streak else [])
            if divergence_low_buy:
                details.append('分歧低吸观察（水上/贴均承接未坏）')
            if sec_assists >= 2:
                sec_score += min(16.0, 6.0 + sec_assists * 2.5)
                details.append(f'同板块 {sec_assists} 只涨停助攻')
            if q_turn is not None and q_turn > 0:
                details.append(f'换手率 {q_turn:.1f}%')
            srow = _lookup_sector_row(sector_stats, sector)
            if srow:
                chg = _number(srow.get('change_pct'))
                flow = _number(srow.get('net_yi'))
                sec_net = flow
                if chg is not None and flow is not None:
                    if chg > 0 and flow > 0:
                        sec_score += 20.0
                        is_mainline = True
                        details.append(f'{sector}同步走强（{chg:+.2f}% / {flow:+.1f}亿）')
                    elif chg < -0.5:
                        sec_score -= 15.0
                        details.append(f'{sector}偏弱（{chg:+.2f}%），谨慎接力')
            details.append('卖一有挂单，仍须确认承接' if supportive and price_kind == 'live' else '接力环境偏弱或休市，仅供观察不追单')
            base_score = (18.0 + min(12.0, (streak or 1) * 3.0)) if kind == 'previous' else 10.0
            if divergence_low_buy:
                intraday_score = 12.0 + max(0.0, 12.0 - pullback * 4.0)
            else:
                intraday_score = (min(18.0, max(0.0, q_pct * 1.5))
                                  + max(0.0, 16.0 - pullback * 4.5)
                                  + (6.0 if opened and px and px >= opened else 0.0))
            turn_score = _turnover_score(q_turn, peak_lo=5.0, peak_hi=20.0, max_pts=12.0)
            liq_score = min(8.0, log1p((_number(q.get('amount')) or 0.0) / 100_000_000.0) * 3.0)
            total_score = round(sec_score + base_score + intraday_score + turn_score + liq_score, 1)
            eff_reason = '昨日涨停今日分歧回踩低吸观察，承接未破关键位' if divergence_low_buy else evidence_text
            candidate = _live_candidate(q, eff_reason, details, tradeable=supportive and not divergence_low_buy, price_kind=price_kind)
            candidate['sector'] = sector or None
            candidate['sector_net_yi'] = sec_net
            candidate['is_mainline'] = is_mainline
            candidate['sector_sealed_count'] = sec_assists
            candidate['score'] = total_score
            rank = (total_score, q_pct, -pullback, q_turn or 0.0)
            ranked.setdefault(code, (rank, candidate))
    ordered = sorted(ranked.values(), key=lambda entry: entry[0], reverse=True)
    return [item for _, item in ordered[:5]]


def _leader(pulse, live, excluded, *, output=None, now=None, maps=(), cfg=None, review_mode=False):
    held = _held_codes(cfg)
    pools = pulse.get('leader_pools') or {}
    sealed = pools.get('sealed')
    streaks = [row['streak'] for row in sealed or [] if row.get('streak') is not None]
    maximum = max(streaks, default=None)
    multi = sum(number >= 2 for number in streaks) if streaks else None
    sentiment, broken_rate = _number(pulse.get('score')), _number(pulse.get('broken_rate_pct'))
    up, down = _number(pulse.get('limit_up')), _number(pulse.get('limit_down'))
    verified = bool(pulse and any(isinstance(rows, list) for rows in pools.values()))
    weak = bool((broken_rate is not None and broken_rate > LEADER_BROKEN_CAP) or
                (sentiment is not None and sentiment < LEADER_SENTIMENT_FLOOR) or
                (up is not None and down is not None and down >= up))
    supportive = bool(verified and None not in (broken_rate, sentiment, up, down) and not weak)
    pk = 'review' if review_mode else 'live'
    candidates = (_leader_candidates(pulse, live, excluded, supportive=supportive and not review_mode,
                                     output=output, now=now, maps=maps, held=held, price_kind=pk)
                  if verified else [])
    if review_mode and verified:
        status = 'review'
        headline = '休市复盘参考（基于最近连板/涨停池与盘口快照）'
        action = '非交易时段仅复盘连板梯队与板块助攻，次日早盘竞价确认承接再决定是否关注。'
        tone = 'watch'
    else:
        status = ('ready' if supportive and candidates else 'watch') if verified else 'unavailable'
        headline = ('接力环境偏弱 · 以观察为主' if weak else '接力环境可跟踪' if supportive else
                    '接力环境待核验')
        if live['phase'] != 'live':
            status, headline = _research_status(live, None)
        action = (f'当前观望（已禁用可交易标记）。等炸板率回到 {LEADER_BROKEN_CAP}% 以内、跌停少于涨停且情绪达到 {LEADER_SENTIMENT_FLOOR} 分，再看前排能否回踩转强。'
                  if not supportive else '优先选择同板块涨停助攻多、资金同步净流入的前排标的，回踩承接确认后再评估。')
        tone = 'risk' if weak else ('good' if status == 'ready' else 'muted')
    return _card('龙头', '龙头的溢价来自板块助攻与资金承接，兼容昨日涨停分歧低吸，剔除已持仓、炸板深砸与高开低走，弱市控风险。',
                 status, tone, headline,
                 action if (live['phase'] == 'live' or review_mode) else None, '东方财富涨停／炸板池 · 衡势市场情绪 · 腾讯盘口',
                 live.get('asof'),
                 [{'label': '涨停 / 跌停', 'value': f'{up:g} / {down:g}' if up is not None and down is not None else None},
                  _metric('炸板率', broken_rate, '%'),
                  {**_metric('最高连板', maximum, '板'), 'note': f'2板及以上 {multi} 只' if multi is not None else None},
                  _metric('大盘情绪', sentiment, '分')],
                 ['剔除已持仓与弱势炸板，覆盖昨日涨停承接股与 -3.5%~0% 强势分歧低吸观察。',
                  '叠加同板块今日涨停助攻数、板块资金共振与连板高度排序；弱市自动关闭可交易标记。'], candidates)


def _industry_maps(output, pulse, asof, now, cfg=None):
    board_cache = read(Path(output) / BOARD_CACHE)
    at = parse_provider_time(board_cache.get('asof'))
    ths = board_cache.get('industries', {}) if at and 0 <= (now - at).total_seconds() < 7 * 86400 else {}
    if not isinstance(ths, dict):
        ths = {}
    boards_store = read(Path(output) / BOARDS_CACHE_FILE)
    boards_map = {}
    for code, row in (boards_store.get('boards') or {}).items() if isinstance(boards_store, dict) else ():
        if isinstance(row, dict) and row.get('industry'):
            ts = parse_provider_time(row.get('updated_at'))
            if ts and 0 <= (now - ts).total_seconds() <= BOARD_CACHE_TTL_SECONDS:
                boards_map[str(code).zfill(6)] = row['industry']
    em = {}
    if pulse.get('pool_day') == asof:
        for group in (pulse.get('leader_pools') or {}).values():
            for row in group or []:
                if row.get('sector'):
                    em[row['code']] = row['sector']
    configured = {}
    for row in ((cfg or {}).get('positions') or []) + ((cfg or {}).get('watchlist') or []):
        if isinstance(row, dict) and row.get('sector') and row.get('code') is not None:
            configured[str(row['code']).zfill(6)] = str(row['sector']).strip()
    return [('同花顺行业', ths), ('同花顺缓存/股池行业', boards_map | em | configured)]


def _pattern_universe(live, research, cfg, *, maps=(), output=None, now=None):
    """Build a stratified (~180), liquid A-share universe covering mainline sectors, mid-caps & anchors."""
    held = _held_codes(cfg)
    excluded = {str(c).zfill(6) for c in (cfg or {}).get('daily_excludes') or []}
    fresh_rows = live.get('fresh_rows') or []
    fresh_map = {str(r.get('code', '')).zfill(6): r for r in fresh_rows if isinstance(r, dict)}
    sector_stats, _ = _sector_snapshot_map(output, now) if output is not None and now is not None else ({}, '')
    hot_sectors = {canonical_industry_name(k) for k, v in sector_stats.items()
                   if (_number(v.get('net_yi')) or 0) > 0 and (_number(v.get('change_pct')) or 0) > 0}

    def _ok(code):
        if code in held or code in excluded:
            return False
        if not code.startswith(('00', '60', '30')) or not STOCK_CODE.fullmatch(code):
            return False
        q = fresh_map.get(code)
        if not q or RISK_NAME.search(str(q.get('name', ''))):
            return False
        pe_live = _number(q.get('pe_ttm'))
        if pe_live is not None and pe_live <= 0:
            return False
        px = _number(q.get('price'))
        return px is not None and 2.5 <= px <= 180.0

    ordered = []
    seen = set()

    def _add(code):
        code = str(code).zfill(6)
        if code not in seen and _ok(code):
            seen.add(code)
            ordered.append(code)

    for row, _ in research or []:
        _add(row['code'])
    for item in (cfg or {}).get('watchlist') or []:
        if isinstance(item, dict) and item.get('code'):
            _add(item['code'])
    # Priority tier 2: stocks belonging to today's net-inflow mainline sectors
    if hot_sectors and maps:
        mainline_pool = []
        for code, q in fresh_map.items():
            if code in seen or not _ok(code):
                continue
            sec = next((m.get(code) for _, m in maps if m.get(code)), None)
            if sec and canonical_industry_name(sec) in hot_sectors:
                pct = _number(q.get('pct'))
                amt = _number(q.get('amount')) or 0.0
                if pct is not None and -4.5 <= pct <= 7.0 and amt >= 50_000_000.0:
                    mainline_pool.append((amt, code))
        mainline_pool.sort(key=lambda x: (-x[0], x[1]))
        for _, code in mainline_pool[:55]:
            _add(code)
    # Priority tier 3: moderate mid-cap pullback/reversal pool (1.2-15亿, <=300亿 float cap or <=60元)
    midcap_pool = []
    for code, q in fresh_map.items():
        if code in seen or not _ok(code):
            continue
        pct = _number(q.get('pct'))
        amt = _number(q.get('amount')) or 0.0
        px = _number(q.get('price')) or 999.0
        fcap = _number(q.get('float_cap_yi'))
        if pct is None or not (-4.5 <= pct <= 6.5):
            continue
        if 80_000_000.0 <= amt <= 1_500_000_000.0 and (px <= 60.0 or (fcap is not None and fcap <= 300.0)):
            midcap_pool.append((amt, code))
    midcap_pool.sort(key=lambda x: (-x[0], x[1]))
    for _, code in midcap_pool[:60]:
        _add(code)

    for code in PATTERN_ANCHOR_CODES:
        _add(code)

    liquid = []
    for code, q in fresh_map.items():
        if code in seen or not _ok(code):
            continue
        pct = _number(q.get('pct'))
        amt = _number(q.get('amount')) or 0.0
        if pct is None or not (-4.5 <= pct <= 7.5) or amt < 30_000_000.0:
            continue
        liquid.append((amt, code))
    liquid.sort(key=lambda item: (-item[0], item[1]))
    for _, code in liquid:
        if len(ordered) >= PATTERN_SCAN_LIMIT:
            break
        _add(code)
    return ordered[:PATTERN_SCAN_LIMIT]


def extract_daily_pattern_features(code, df):
    """Extract no-lookahead completed-daily Chan & pullback features from an OHLCV DataFrame."""
    from chan_history_engine import analyze_chan_history
    from technical_engine import analyze_technical

    if df is None or len(df) < 60:
        return None
    tech = analyze_technical(df)
    if not tech.get('valid'):
        return None
    frame = df.sort_values('date').reset_index(drop=True)
    closes = [float(v) for v in frame['close'].tolist()]
    highs = [float(v) for v in frame['high'].tolist()]
    lows = [float(v) for v in frame['low'].tolist()]
    vols = [float(v) for v in frame['volume'].tolist()]
    n = len(closes)
    ma = tech.get('ma') or {}
    ma5, ma10, ma20, ma60 = _number(ma.get('5')), _number(ma.get('10')), _number(ma.get('20')), _number(ma.get('60'))
    if None in (ma5, ma10, ma20, ma60) or ma20 <= 0 or ma60 <= 0:
        return None
    ma20_prev5 = round(sum(closes[-25:-5]) / 20.0, 3) if n >= 25 else ma20
    ma60_prev10 = round(sum(closes[-70:-10]) / 60.0, 3) if n >= 70 else ma60

    recent20_highs = highs[-20:]
    recent20_lows = lows[-20:]
    h20 = max(recent20_highs)
    h20_idx = max(i for i, v in enumerate(recent20_highs) if v == h20)
    days_since_high20 = 19 - h20_idx
    if days_since_high20 >= 2:
        pullback_low = min(recent20_lows[h20_idx + 1:])
    else:
        pullback_low = min(recent20_lows[-5:])
    pullback_dd_pct = round((h20 - pullback_low) / h20 * 100.0, 2) if h20 > 0 else 0.0

    avg_vol20 = sum(vols[-20:]) / 20.0 if n >= 20 else 0.0
    avg_vol5 = sum(vols[-5:]) / 5.0 if n >= 5 else 0.0
    vol_ratio5_20 = round(avg_vol5 / avg_vol20, 2) if avg_vol20 > 0 else None

    avg_amount20 = None
    if 'amount' in frame.columns:
        amts = [_number(v) for v in frame['amount'].tail(20).tolist()]
        valid_amts = [v for v in amts if v is not None and v > 0]
        if len(valid_amts) >= 15:
            avg_amount20 = round(sum(valid_amts) / len(valid_amts), 2)

    chan = analyze_chan_history(frame)
    chan_valid = bool(chan.get('valid'))
    interp = (chan.get('interpretation') or {}) if chan_valid else {}
    pivot = (chan.get('pivot') or {}) if chan_valid else {}
    recent_pts = (chan.get('recent_points') or []) if chan_valid else []
    buy_pt = next((p.get('kind') for p in reversed(recent_pts) if str(p.get('kind', '')).endswith('买候选')), None)
    sell_pt = next((p.get('kind') for p in reversed(recent_pts) if str(p.get('kind', '')).endswith('卖候选')), None)
    macd = tech.get('macd') or {}
    return {
        'code': str(code).zfill(6),
        'asof': tech.get('asof'),
        'close': _number(tech.get('close')),
        'ma5': ma5, 'ma10': ma10, 'ma20': ma20, 'ma60': ma60,
        'ma20_prev5': ma20_prev5, 'ma60_prev10': ma60_prev10,
        'high20': round(h20, 3), 'days_since_high20': int(days_since_high20),
        'pullback_low': round(pullback_low, 3), 'pullback_dd_pct': pullback_dd_pct,
        'vol_ratio5_20': vol_ratio5_20, 'avg_amount20': avg_amount20,
        'rsi14': _number(tech.get('rsi14')),
        'macd_status': macd.get('status'),
        'macd_bar': _number(macd.get('bar')),
        'macd_dif': _number(macd.get('dif')),
        'macd_dea': _number(macd.get('dea')),
        'macd_golden': bool(macd.get('golden_cross')),
        'chan_valid': chan_valid,
        'chan_phase': interp.get('phase'),
        'chan_action': interp.get('action'),
        'last_fractal': interp.get('last_fractal'),
        'pivot_lower': _number(pivot.get('lower')),
        'pivot_upper': _number(pivot.get('upper')),
        'recent_buy_point': buy_pt,
        'recent_sell_point': sell_pt,
    }


def _bottom_fractal_score_and_filter(pattern_stocks, quotes, held, excluded, *, output=None, now=None, maps=(), price_kind='live'):
    """Rank live/review stocks with confirmed recent Chan daily bottom fractals above/near key support."""
    vf = _vol_frac(now)
    sector_stats, _ = _sector_snapshot_map(output, now) if output is not None and now is not None else ({}, '')
    ranked = []
    for code, feat in (pattern_stocks or {}).items():
        code = str(code).zfill(6)
        if code in held or code in excluded or not isinstance(feat, dict) or not feat.get('chan_valid'):
            continue
        q = quotes.get(code)
        if not q or RISK_NAME.search(str(q.get('name', ''))):
            continue
        lf = feat.get('last_fractal')
        if not isinstance(lf, dict) or lf.get('kind') != '底分型':
            continue
        bars_ago = lf.get('bars_ago')
        f_price = _number(lf.get('price'))
        if bars_ago is None or bars_ago > 6 or f_price is None or f_price <= 0:
            continue
        phase = str(feat.get('chan_phase') or '')
        if '中枢下方' in phase or feat.get('chan_action') == '偏卖出/减仓观察':
            continue

        price = _number(q.get('price'))
        pct = _number(q.get('pct'))
        amount = _number(q.get('amount')) or 0.0
        ma5 = _number(feat.get('ma5'))
        ma20 = _number(feat.get('ma20'))
        ma60 = _number(feat.get('ma60'))
        if None in (price, pct, ma5, ma20, ma60) or price <= 0:
            continue
        # Reject if today's intraday low has already breached the bottom-fractal low.
        low_px = _number(q.get('low'))
        if low_px is not None and low_px < f_price * 0.995:
            continue
        avg_amt20 = _number(feat.get('avg_amount20'))
        if (avg_amt20 is not None and avg_amt20 < PATTERN_MIN_AMOUNT) and amount < PATTERN_MIN_AMOUNT:
            continue
        if avg_amt20 is None and amount > 0 and amount < PATTERN_MIN_AMOUNT * 0.5:
            continue
        if not (-1.5 <= pct <= 6.0):
            continue
        upper = _number(q.get('upper_limit'))
        if upper and price >= upper * 0.995:
            continue
        if price <= f_price * 1.005:
            continue
        stop_dist_pct = (price - f_price) / price * 100.0
        if stop_dist_pct > 13.0:
            continue
        if price < ma20 * 0.99 or ma20 < ma60 * 0.985:
            continue
        high = _number(q.get('high'))
        opened = _number(q.get('open'))
        intraday_pb = ((high - price) / high * 100.0) if (high and high > price) else 0.0
        if high and intraday_pb > 3.0:
            continue

        q_pe = _number(q.get('pe_ttm'))
        if q_pe is not None and q_pe <= 0:
            continue
        growth, pe, fund_notes = (_fundamental_profile(output, code, now)
                                  if output is not None and now is not None else (None, None, []))
        eff_pe = q_pe if q_pe is not None else pe
        if eff_pe is not None and eff_pe <= 0:
            continue
        if growth is not None and growth <= -50.0:
            continue

        # Score breakdown (max ~100)
        chan_pts = 22.0 if '中枢上方' in phase else 12.0
        if feat.get('recent_buy_point'):
            chan_pts += 10.0
        if bars_ago <= 3:
            chan_pts += 6.0

        ma_pts = 0.0
        if ma5 >= ma20 >= ma60 and price >= ma5 * 0.995:
            ma_pts += 14.0
        elif price >= ma20:
            ma_pts += 8.0
        macd_bar = _number(feat.get('macd_bar'))
        if feat.get('macd_golden'):
            ma_pts += 10.0
        elif macd_bar is not None and macd_bar > 0:
            ma_pts += 7.0
        rsi = _number(feat.get('rsi14'))
        if rsi is not None:
            if 45.0 <= rsi <= 68.0:
                ma_pts += 6.0
            elif rsi > 74.0:
                ma_pts -= 5.0

        tape_pts = 12.0 if 2.0 <= stop_dist_pct <= 7.5 else (7.0 if stop_dist_pct < 2.0 else 5.0)
        if opened and price >= opened * 0.998 and intraday_pb <= 1.5:
            tape_pts += 6.0
        elif intraday_pb <= 2.2:
            tape_pts += 3.0
        if price <= 60.0:
            tape_pts += 4.0
        # Today's projected volume expansion on rebound day
        est_vr = ((amount / vf) / avg_amt20) if (avg_amt20 and avg_amt20 > 0 and amount > 0) else None
        if est_vr is not None and pct > 0.5 and 1.05 <= est_vr <= 2.6:
            tape_pts += 4.0

        fund_pts = 0.0
        if growth is not None:
            if growth >= 15.0:
                fund_pts += 10.0
            elif growth > 0:
                fund_pts += 6.0
            elif growth <= -20.0:
                fund_pts -= 5.0
        if eff_pe is not None and 0 < eff_pe <= 45.0:
            fund_pts += 4.0

        sector = next((m.get(code) for _, m in maps if m.get(code)), None)
        srow = _lookup_sector_row(sector_stats, sector)
        sec_pts = 0.0
        sec_net = None
        is_mainline = False
        if srow:
            chg = _number(srow.get('change_pct'))
            flow = _number(srow.get('net_yi'))
            sec_net = flow
            if chg is not None and flow is not None:
                if chg > 0 and flow > 0:
                    sec_pts = 8.0
                    is_mainline = True
                elif flow < -5.0 or chg < -1.0:
                    sec_pts = -6.0

        liq_pts = min(4.0, log1p(max(amount, avg_amt20 or 0.0) / 100_000_000.0) * 1.6)
        score = round(min(99.5, max(10.0, chan_pts + ma_pts + tape_pts + fund_pts + sec_pts + liq_pts)), 1)

        buy_tag = f'（{feat["recent_buy_point"]}）' if feat.get('recent_buy_point') else ''
        phase_short = '笔级中枢上方' if '中枢上方' in phase else ('笔级中枢震荡' if '中枢震荡' in phase else '已确认上行结构')
        f_date = str(lf.get('date') or '')
        f_conf = str(lf.get('confirmed_on') or '')
        reason = f'{f_date[5:] or f_date} 日线底分型（低 {f_price:.2f}）· {phase_short}{buy_tag}'
        macd_short = 'MACD金叉' if feat.get('macd_golden') else ('MACD多头' if (macd_bar or 0) > 0 else 'MACD修复')
        details = [
            f'底分型 {f_date}（低 {f_price:.2f}，{f_conf[5:] or f_conf} 确认）· 跌破 {f_price:.2f} 失效',
            f'MA5 {ma5:.2f} / MA20 {ma20:.2f} / MA60 {ma60:.2f}'
            + (f' · RSI {rsi:.1f}' if rsi is not None else '') + f' · {macd_short}',
            f'1手约 {price * 100:.0f}元 · 距止损 -{stop_dist_pct:.1f}%'
            + (f' · 预估量比 {est_vr:.2f}' if est_vr is not None else '')
            + (f' · 额 {amount / 1e8:.2f}亿' if amount >= 1e7 else ''),
        ]
        extra_tail = []
        if is_mainline and sec_net is not None:
            extra_tail.append(f'{sector}主线净流入 {sec_net:+.1f}亿')
        if fund_notes and not fund_notes[0].startswith('财报和估值待核验'):
            extra_tail.append(' · '.join(fund_notes[:2]))
        elif eff_pe is not None and eff_pe > 0:
            extra_tail.append(f'实时 PE(TTM) {eff_pe:.1f}倍')
        elif feat.get('pivot_lower') and feat.get('pivot_upper'):
            extra_tail.append(f'笔级中枢 {feat["pivot_lower"]:.2f}—{feat["pivot_upper"]:.2f} 元')
        if extra_tail:
            details.append(' · '.join(extra_tail[:2]))
        cand = {
            **_live_candidate(q, reason, details[:4], tradeable=False, price_kind=price_kind),
            'sector': sector or None,
            'sector_net_yi': sec_net,
            'is_mainline': is_mainline,
            'stop_loss': round(f_price, 2),
            'stop_dist_pct': round(stop_dist_pct, 2),
            'score': score,
        }
        ranked.append((score, -stop_dist_pct, amount, code, cand))
    ranked.sort(key=lambda item: (-item[0], -item[1], -item[2], item[3]))
    return [item[4] for item in ranked[:5]], len(ranked)


def _uptrend_pullback_score_and_filter(pattern_stocks, quotes, held, excluded, *, output=None, now=None, maps=(), price_kind='live'):
    """Rank live/review stocks in a confirmed uptrend that pulled back on shrinking volume and are turning up."""
    vf = _vol_frac(now)
    sector_stats, _ = _sector_snapshot_map(output, now) if output is not None and now is not None else ({}, '')
    ranked = []
    for code, feat in (pattern_stocks or {}).items():
        code = str(code).zfill(6)
        if code in held or code in excluded or not isinstance(feat, dict):
            continue
        q = quotes.get(code)
        if not q or RISK_NAME.search(str(q.get('name', ''))):
            continue
        price = _number(q.get('price'))
        pct = _number(q.get('pct'))
        amount = _number(q.get('amount')) or 0.0
        ma5 = _number(feat.get('ma5'))
        ma10 = _number(feat.get('ma10'))
        ma20 = _number(feat.get('ma20'))
        ma60 = _number(feat.get('ma60'))
        ma20_prev5 = _number(feat.get('ma20_prev5'))
        ma60_prev10 = _number(feat.get('ma60_prev10'))
        h20 = _number(feat.get('high20'))
        pb_low = _number(feat.get('pullback_low'))
        dd_pct = _number(feat.get('pullback_dd_pct'))
        days_hi = feat.get('days_since_high20')
        vol_ratio = _number(feat.get('vol_ratio5_20'))
        if None in (price, pct, ma5, ma10, ma20, ma60, ma20_prev5, h20, pb_low, dd_pct) or price <= 0 or h20 <= 0:
            continue
        avg_amt20 = _number(feat.get('avg_amount20'))
        if (avg_amt20 is not None and avg_amt20 < PATTERN_MIN_AMOUNT) and amount < PATTERN_MIN_AMOUNT:
            continue
        if avg_amt20 is None and amount > 0 and amount < PATTERN_MIN_AMOUNT * 0.5:
            continue

        # 1) Uptrend gate: MA20 rising & >= MA60, price holding MA20
        if ma20 <= ma20_prev5 or ma20 < ma60 * 0.995 or price < ma20 * 0.985:
            continue
        # 2) Pullback quality: peak 2~16 days ago, healthy 3.8%~18% pullback, no heavy volume distribution
        if days_hi is None or not (2 <= int(days_hi) <= 16):
            continue
        if not (3.8 <= dd_pct <= 18.0):
            continue
        if vol_ratio is not None and vol_ratio > 1.15:
            continue
        # 3) Ready to resume without chasing
        if not (-0.8 <= pct <= 5.0):
            continue
        upper = _number(q.get('upper_limit'))
        if upper and price >= upper * 0.995:
            continue
        opened = _number(q.get('open'))
        high = _number(q.get('high'))
        if price < ma5 * 0.992 and (not opened or price < opened):
            continue
        intraday_pb = ((high - price) / high * 100.0) if (high and high > price) else 0.0
        if high and intraday_pb > 2.6:
            continue
        if price > h20 * 1.035:
            continue
        rsi = _number(feat.get('rsi14'))
        if rsi is not None and rsi > 72.0:
            continue

        q_pe = _number(q.get('pe_ttm'))
        if q_pe is not None and q_pe <= 0:
            continue
        growth, pe, fund_notes = (_fundamental_profile(output, code, now)
                                  if output is not None and now is not None else (None, None, []))
        eff_pe = q_pe if q_pe is not None else pe
        if eff_pe is not None and eff_pe <= 0:
            continue
        if growth is not None and growth <= -50.0:
            continue

        # Score breakdown (max ~100)
        trend_pts = 16.0 if (ma5 >= ma10 >= ma20 >= ma60) else 10.0
        if ma60_prev10 is not None and ma60 >= ma60_prev10 * 0.998:
            trend_pts += 6.0
        macd_bar = _number(feat.get('macd_bar'))
        if feat.get('macd_golden'):
            trend_pts += 6.0
        elif macd_bar is not None and macd_bar > 0:
            trend_pts += 4.0

        pb_pts = 0.0
        if vol_ratio is not None:
            if vol_ratio <= 0.85:
                pb_pts += 14.0
            elif vol_ratio <= 0.95:
                pb_pts += 10.0
            elif vol_ratio <= 1.05:
                pb_pts += 5.0
        if 4.5 <= dd_pct <= 12.5:
            pb_pts += 10.0
        else:
            pb_pts += 5.0
        near_ma = (abs(pb_low - ma20) / ma20 <= 0.035 or abs(pb_low - ma10) / ma10 <= 0.025
                   or abs(pb_low - ma60) / ma60 <= 0.025)
        if near_ma:
            pb_pts += 6.0

        turn_pts = 0.0
        if price >= ma5 and (not opened or price >= opened * 0.998):
            turn_pts += 10.0
        elif price >= ma5 * 0.995:
            turn_pts += 6.0
        if 0.2 <= pct <= 3.5:
            turn_pts += 8.0
        elif -0.8 <= pct < 0.2:
            turn_pts += 5.0
        else:
            turn_pts += 3.0
        dist_hi_pct = (h20 - price) / h20 * 100.0
        if -1.5 <= dist_hi_pct <= 6.0:
            turn_pts += 6.0
        est_vr = ((amount / vf) / avg_amt20) if (avg_amt20 and avg_amt20 > 0 and amount > 0) else None
        if est_vr is not None and pct > 0.3 and 1.05 <= est_vr <= 2.4:
            turn_pts += 4.0

        bonus_pts = 0.0
        phase = str(feat.get('chan_phase') or '')
        lf = feat.get('last_fractal') if isinstance(feat.get('last_fractal'), dict) else {}
        if '中枢上方' in phase:
            bonus_pts += 4.0
        if lf.get('kind') == '底分型' and (lf.get('bars_ago') or 99) <= 6:
            bonus_pts += 4.0
        if growth is not None:
            if growth >= 15.0:
                bonus_pts += 8.0
            elif growth > 0:
                bonus_pts += 5.0
            elif growth <= -20.0:
                bonus_pts -= 4.0
        if eff_pe is not None and 0 < eff_pe <= 45.0:
            bonus_pts += 4.0

        sector = next((m.get(code) for _, m in maps if m.get(code)), None)
        srow = _lookup_sector_row(sector_stats, sector)
        sec_net = None
        is_mainline = False
        if srow:
            chg = _number(srow.get('change_pct'))
            flow = _number(srow.get('net_yi'))
            sec_net = flow
            if chg is not None and flow is not None:
                if chg > 0 and flow > 0:
                    bonus_pts += 7.0
                    is_mainline = True
                elif flow < -5.0 or chg < -1.0:
                    bonus_pts -= 5.0

        score = round(min(99.5, max(10.0, trend_pts + pb_pts + turn_pts + bonus_pts)), 1)
        stop_ref = round(min(pb_low, ma20), 2)
        stop_dist_pct = max(0.0, (price - stop_ref) / price * 100.0)
        support_tag = 'MA60' if abs(pb_low - ma60) / ma60 <= 0.02 else ('MA20' if abs(pb_low - ma20) / ma20 <= 0.035 else 'MA10')
        vr_text = f'缩量比 {vol_ratio:.2f}' if vol_ratio is not None else '回调量能平稳'
        reason = f'上升多头 · 前高 {h20:.2f} 回调 -{dd_pct:.1f}% 踩稳 {support_tag}，企稳准备再涨'
        details = [
            f'前高 {h20:.2f}（前{int(days_hi)}日）→ 回踩低 {pb_low:.2f}（-{dd_pct:.1f}%）· {vr_text}',
            f'MA5 {ma5:.2f} / MA20 {ma20:.2f} / MA60 {ma60:.2f}'
            + (f' · RSI {rsi:.1f}' if rsi is not None else ''),
            f'防守位 {stop_ref:.2f}（距现价 -{stop_dist_pct:.1f}%）· 1手约 {price * 100:.0f}元'
            + (f' · 预估量比 {est_vr:.2f}' if est_vr is not None else '')
            + (f' · 额 {amount / 1e8:.2f}亿' if amount >= 1e7 else ''),
        ]
        extra = []
        if is_mainline and sec_net is not None:
            extra.append(f'{sector}主线净流入 {sec_net:+.1f}亿')
        if fund_notes and not fund_notes[0].startswith('财报和估值待核验'):
            extra.append(fund_notes[0])
        elif eff_pe is not None and eff_pe > 0:
            extra.append(f'PE {eff_pe:.1f}倍')
        if '中枢上方' in phase:
            extra.append('缠论中枢上方')
        if lf.get('kind') == '底分型' and (lf.get('bars_ago') or 99) <= 6:
            extra.append('叠加日线底分型')
        if extra:
            details.append(' · '.join(extra[:2]))
        cand = {
            **_live_candidate(q, reason, details[:4], tradeable=False, price_kind=price_kind),
            'sector': sector or None,
            'sector_net_yi': sec_net,
            'is_mainline': is_mainline,
            'stop_loss': stop_ref,
            'stop_dist_pct': round(stop_dist_pct, 2),
            'score': score,
        }
        ranked.append((score, -(vol_ratio if vol_ratio is not None else 1.0), amount, code, cand))
    ranked.sort(key=lambda item: (-item[0], -item[1], -item[2], item[3]))
    return [item[4] for item in ranked[:5]], len(ranked)


def _bottom_fractal(live, pulse, gate, pattern_snapshot, excluded, *, output=None, now=None, maps=(), cfg=None, review_mode=False, tiered_gate=None):
    active = live['phase'] == 'live'
    held = _held_codes(cfg)
    sentiment = _number(pulse.get('score'))
    tg_tier = (tiered_gate or {}).get('tier')
    cautious = tg_tier == 'cautious'
    weak = (tg_tier == 'blocked') if tg_tier else (gate == 'blocked' or pulse.get('tier') in ('cold', 'freeze'))
    pending = (tg_tier == 'unknown') if tg_tier else (gate not in ('pass', 'blocked') or sentiment is None)
    stocks = (pattern_snapshot or {}).get('stocks') if isinstance(pattern_snapshot, dict) else None
    scanned_count = (pattern_snapshot or {}).get('scanned_count') if isinstance(pattern_snapshot, dict) else None
    warming = bool((pattern_snapshot or {}).get('warming')) if isinstance(pattern_snapshot, dict) else False

    if not active and not review_mode:
        status, headline = _research_status(live, None)
        candidates, matched = [], 0
    elif not stocks:
        status = 'unavailable' if active else 'closed'
        headline = ('正在后台扫描日线缠论底分型，几秒后自动刷新' if warming
                    else '等待最近完整日线的缠论底分型扫描' if active else live['status'])
        candidates, matched = [], 0
    else:
        quotes = {row['code']: row for row in live.get('fresh_rows', [])}
        pk = 'review' if review_mode else 'live'
        candidates, matched = _bottom_fractal_score_and_filter(
            stocks, quotes, held, excluded, output=output, now=now, maps=maps, price_kind=pk,
        )
        if review_mode:
            status = 'review'
            headline = f'休市复盘参考 · 识别 {matched} 只日线底分型（不可直接下单）'
        else:
            status = 'ready' if (candidates and not weak and not pending) else 'watch'
            if weak:
                headline = '熊市/高风险硬锁（0新增）· 底分型仅作观察，防下跌中继'
            elif pending:
                headline = '大盘待核验 · 日线底分型仅供观察'
            elif cautious and candidates:
                headline = f'震荡轻仓低吸（≤35%）· 识别 {matched} 只中枢上方底分型，单笔风险减半'
            elif candidates:
                headline = f'顺风全开 · 已识别 {matched} 只中枢上方/多头底分型，严守底分型低点止损'
            else:
                headline = '当前暂无同时满足底分型、均线承接与盘口条件的标的'
    if active and live.get('coverage_partial') and stocks:
        headline += ' · 部分行情批次缺失'

    tone = ('watch' if (review_mode or cautious) and stocks else
            'muted' if not active or not stocks else ('risk' if weak else ('good' if status == 'ready' else 'watch')))
    action = ('非交易时段复盘候选，请将优质底分型标的加入自选并在次日开盘后核验未破分型低点再评估。' if review_mode and stocks else
              None if not active else
              '正在拉取最近完整日线并计算缠论分型，稍候自动更新。' if not stocks else
              '触发熊市/高风险硬锁（0新增），暂停抄底，仅观察底分型低点能否经受二次回踩考验。' if weak else
              '等大盘情绪与趋势门控核验后再考虑低吸，当前先加入自选跟踪。' if pending else
              '当前处于震荡试错档：总仓严控 ≤35%、单笔风险减半（0.5×），仅选笔级中枢上方+主线流入的底分型低吸，破底分型低点即止损。' if cautious else
              '顺风全开 · 优先选笔级中枢上方、主线资金流入且有盈利正增长的底分型标的，跌破底分型低点果断止损。')
    return _card(
        '底分型',
        '底分型是止跌的必要非充分条件，优先选笔级中枢上方、均线多头、主线流入且无业绩硬伤的已确认日线底分型，破低点即失效。',
        status, tone, headline, action,
        '衡势缠论日线引擎 · 腾讯实时盘口 · 同花顺财报/资金',
        live.get('asof') if (active or review_mode) and stocks else None,
        [_metric('日线扫描样本', scanned_count if (active or review_mode) and stocks else None, '只'),
         _metric('底分型候选', matched if (active or review_mode) and stocks else None, '只'),
         _metric('大盘情绪', sentiment if (active or review_mode) else None, '分')],
        ['使用缠论固定旧笔引擎在已完成日K上确认近期底分型（≤6个交易日），分层覆盖主线板块与中盘股（约180只样本）。',
         '现价与当日最低价均须站稳底分型低点之上，MA20 以上、距止损位 ≤13%、当日涨跌幅 -1.5%~+6% 且回撤 ≤3%。',
         '用腾讯实时 PE(TTM) 与财报缓存 100% 剔除亏损股，叠加预估量比与板块资金共振排序。'],
        candidates,
    )


def _uptrend_pullback(live, pulse, gate, pattern_snapshot, excluded, *, output=None, now=None, maps=(), cfg=None, review_mode=False, tiered_gate=None):
    active = live['phase'] == 'live'
    held = _held_codes(cfg)
    sentiment = _number(pulse.get('score'))
    tg_tier = (tiered_gate or {}).get('tier')
    cautious = tg_tier == 'cautious'
    weak = (tg_tier == 'blocked') if tg_tier else (gate == 'blocked' or pulse.get('tier') in ('cold', 'freeze'))
    pending = (tg_tier == 'unknown') if tg_tier else (gate not in ('pass', 'blocked') or sentiment is None)
    stocks = (pattern_snapshot or {}).get('stocks') if isinstance(pattern_snapshot, dict) else None
    scanned_count = (pattern_snapshot or {}).get('scanned_count') if isinstance(pattern_snapshot, dict) else None
    warming = bool((pattern_snapshot or {}).get('warming')) if isinstance(pattern_snapshot, dict) else False

    if not active and not review_mode:
        status, headline = _research_status(live, None)
        candidates, matched = [], 0
    elif not stocks:
        status = 'unavailable' if active else 'closed'
        headline = ('正在后台扫描上升趋势缩量回调结构，几秒后自动刷新' if warming
                    else '等待最近完整日线的上升回调扫描' if active else live['status'])
        candidates, matched = [], 0
    else:
        quotes = {row['code']: row for row in live.get('fresh_rows', [])}
        pk = 'review' if review_mode else 'live'
        candidates, matched = _uptrend_pullback_score_and_filter(
            stocks, quotes, held, excluded, output=output, now=now, maps=maps, price_kind=pk,
        )
        if review_mode:
            status = 'review'
            headline = f'休市复盘参考 · 识别 {matched} 只上升回调转强标的（不可直接下单）'
        else:
            status = 'ready' if (candidates and not weak and not pending) else 'watch'
            if weak:
                headline = '熊市/高风险硬锁（0新增）· 上升回调标的仅作观察'
            elif pending:
                headline = '大盘待核验 · 上升回调标的仅供观察'
            elif cautious and candidates:
                headline = f'震荡轻仓低吸（≤35%）· 识别 {matched} 只上升回调转强标的，单笔风险减半'
            elif candidates:
                headline = f'顺风全开 · 已识别 {matched} 只上升趋势缩量回踩转强标的，宁低吸不追高'
            else:
                headline = '当前暂无同时满足上升趋势、缩量回踩与当日转强的标的'
    if active and live.get('coverage_partial') and stocks:
        headline += ' · 部分行情批次缺失'

    tone = ('watch' if (review_mode or cautious) and stocks else
            'muted' if not active or not stocks else ('risk' if weak else ('good' if status == 'ready' else 'watch')))
    action = ('非交易时段复盘候选，请核对回踩支撑位与业绩基本面，次日开盘确认未破防守位再择机低吸。' if review_mode and stocks else
              None if not active else
              '正在拉取最近完整日线并计算均线与缩量回调特征，稍候自动更新。' if not stocks else
              '触发熊市/高风险硬锁（0新增），先观察均线支撑，等大盘转暖再考虑。' if weak else
              '等大盘情绪核验后再行动，当前先核对回踩低点与业绩基本面。' if pending else
              '当前处于震荡试错档：总仓严控 ≤35%、单笔风险减半（0.5×），仅选缩量比 <0.9 且主线流入标的回踩均价线低吸，破 MA20 止损。' if cautious else
              '顺风全开 · 优先选缩量比 <0.9、主线资金流入且当日站回 MA5 的标的；分时回踩均价线低吸，跌破回踩低点/MA20 止损。')
    return _card(
        '回调再涨',
        '顺大势逆小势：先确认中期上升趋势，再等缩量回踩不破关键均线、当日企稳放量转强时低吸，坚决不追高。',
        status, tone, headline, action,
        '衡势日线趋势与量能引擎 · 腾讯实时盘口 · 同花顺财报/资金',
        live.get('asof') if (active or review_mode) and stocks else None,
        [_metric('日线扫描样本', scanned_count if (active or review_mode) and stocks else None, '只'),
         _metric('回调再涨候选', matched if (active or review_mode) and stocks else None, '只'),
         _metric('大盘情绪', sentiment if (active or review_mode) else None, '分')],
        ['MA20 明确向上且 ≥ MA60，现价守住 MA20 上方，分层覆盖主线板块与中盘温和成交池（约180只样本）。',
         '近 20 日高点发生在 2~16 个交易日前，回调幅度 3.8%~18% 且近 5/20 日均量比 ≤1.15（缩量洗盘加分）。',
         '当日企稳转强（涨跌幅 -0.8%~+5%、站稳 MA5/开盘价、回撤 ≤2.6%、RSI ≤72），实时 PE 100% 剔除亏损股。'],
        candidates,
    )


class RecommendationContext:
    """Warm shared provider caches off the request path."""

    def __init__(self, output):
        self.output = Path(output)
        self._lock = Lock()
        self._running = set()
        self._retry = {}

    def _schedule(self, task, delay, fetch):
        def run():
            try:
                fetch()
            except Exception:
                # Provider failures leave the cache absent and the page in a waiting state.
                pass
            finally:
                with self._lock:
                    self._running.remove(task)
        with self._lock:
            tick = monotonic()
            if task in self._running or tick < self._retry.get(task, 0):
                return
            self._running.add(task)
            self._retry[task] = tick + delay
        Thread(target=run, name=f'recommendation-{task}', daemon=True).start()

    def market(self, now, target_day, cfg):
        from market_pulse import PULSE_FILE, build_market_pulse
        cached = read(self.output / PULSE_FILE)
        current = (verified_pulse_score(cached, now) is not None
                   and cached.get('pool_day') in (None, target_day))
        if not current or not cached.get('pool_day'):
            self._schedule('pulse', 45, lambda: build_market_pulse(self.output, cfg, force=True))
        if not current:
            return {}
        if not cached.get('pool_day'):
            # Legacy snapshots can verify the score with updated_at, but not the origin of the pools.
            return cached | {'leader_pools': {}}
        return cached

    def warm_industries(self, codes, asof):
        if not codes or not asof:
            return
        cached = read(self.output / BOARD_CACHE)
        same_day = cached.get('day') == asof
        industries = (cached.get('industries') or {}) if same_day else {}
        checked = set(cached.get('checked') or industries) if same_day else set()
        needed = [code for code in codes if code not in checked]
        if not needed:
            return

        def fetch():
            from ths_reference import fetch_stock_boards, load_key
            key = load_key()
            if not key:
                return
            boards = fetch_stock_boards(key, needed)
            if not boards:
                return
            mapped = {code: row['industry'] for code, row in boards.items() if row.get('industry')}
            if not self.output.is_dir():
                return
            write(self.output / BOARD_CACHE, {'day': asof, 'asof': datetime.now(CST).isoformat(),
                                              'industries': industries | mapped, 'checked': sorted(checked | set(boards))})
        self._schedule('industry', BOARD_RETRY_SECONDS, fetch)

    def warm_sector_flow(self, now, cfg):
        snapshot = load_saved_snapshot(self.output)
        if sector_snapshot_fresh(snapshot, now):
            return
        from sector_fund_flow import refresh_sector_fund_flow
        self._schedule('sector_flow', 90, lambda: refresh_sector_fund_flow(self.output, cfg, now=now))

    def pattern_scan(self, now, completed_day, live, research, cfg, *, maps=(), review_mode=False):
        """Return same-day cached Chan/pullback daily features; warm off the request path if stale."""
        if not completed_day:
            return {}
        cached = read(self.output / PATTERN_CACHE)
        if (isinstance(cached, dict) and cached.get('completed_day') == completed_day
                and isinstance(cached.get('stocks'), dict)
                and len(cached['stocks']) >= 1):
            # In production live sessions, re-warm if previous partial cache had <50 stocks while live universe is full.
            fresh_rows = live.get('fresh_rows') or []
            if review_mode or len(cached['stocks']) >= PATTERN_MIN_CACHE_COUNT or len(fresh_rows) < 100:
                return cached
        if review_mode:
            # In review mode, fall back to the most recent persisted pattern cache if completed_day differs by 1 day.
            if isinstance(cached, dict) and isinstance(cached.get('stocks'), dict) and cached['stocks']:
                return cached
            return {}
        fresh_rows = live.get('fresh_rows') or []
        if len(fresh_rows) < PATTERN_MIN_LIVE_UNIVERSE:
            return {}
        codes = _pattern_universe(live, research, cfg, maps=maps, output=self.output, now=now)
        if not codes:
            return {}

        def fetch():
            from asset_history import _TX_LEGACY_URL, tencent_history
            end_date = date.fromisoformat(completed_day)
            begin_str = (end_date - timedelta(days=365)).strftime('%Y%m%d')
            end_str = end_date.strftime('%Y%m%d')

            def _scan_one(code):
                df = None
                for url in (None, _TX_LEGACY_URL):
                    try:
                        df = (tencent_history(code, 'stock', begin_str, end_str) if url is None
                              else tencent_history(code, 'stock', begin_str, end_str, url=url))
                        break
                    except Exception:
                        continue
                if df is None or len(df) < 60:
                    return code, None
                try:
                    return code, extract_daily_pattern_features(code, df)
                except Exception:
                    return code, None

            stocks = {}
            with ThreadPoolExecutor(max_workers=10) as pool:
                futs = [pool.submit(_scan_one, code) for code in codes]
                for fut in as_completed(futs):
                    try:
                        code, feat = fut.result()
                        if feat:
                            stocks[code] = feat
                    except Exception:
                        continue
            min_save = min(PATTERN_MIN_CACHE_COUNT, max(10, len(codes) // 2))
            if len(stocks) < min_save or not self.output.is_dir():
                return
            write(self.output / PATTERN_CACHE, {
                'completed_day': completed_day,
                'scanned_at': datetime.now(CST).isoformat(timespec='seconds'),
                'scanned_count': len(stocks),
                'stocks': stocks,
            })
            # Warm cached fundamentals for top preliminary finalists so PE/profit_yoy filters work immediately.
            try:
                from stock_diagnosis import fetch_stock_fundamentals
                quotes = {str(r.get('code', '')).zfill(6): r for r in fresh_rows if isinstance(r, dict)}
                held = _held_codes(cfg)
                excluded = {str(c).zfill(6) for c in (cfg or {}).get('daily_excludes') or []}
                bf_cands, _ = _bottom_fractal_score_and_filter(stocks, quotes, held, excluded)
                up_cands, _ = _uptrend_pullback_score_and_filter(stocks, quotes, held, excluded)
                warm_codes = list(dict.fromkeys([c['code'] for c in bf_cands + up_cands]))[:12]
                stale_codes = []
                check_now = datetime.now(CST)
                for code in warm_codes:
                    g, p, _ = _fundamental_profile(self.output, code, check_now)
                    if g is None and p is None:
                        stale_codes.append(code)
                if stale_codes and self.output.is_dir():
                    with ThreadPoolExecutor(max_workers=4) as fpool:
                        list(fpool.map(lambda c: fetch_stock_fundamentals(c, output=self.output), stale_codes))
            except Exception:
                pass

        self._schedule('patterns', PATTERN_RETRY_SECONDS, fetch)
        with self._lock:
            warming = 'patterns' in self._running
        return {'warming': warming}


def _derive_gate_from_pulse(pulse):
    """Fallback market gate from live 4-index trend moat when daily V1 scan hasn't been run."""
    indices = [r for r in (pulse or {}).get('indices') or [] if isinstance(r, dict) and r.get('valid')]
    if len(indices) < 3:
        return None
    bull = sum(1 for r in indices if r.get('is_bull'))
    above20 = sum(1 for r in indices if r.get('above_ma20'))
    if bull >= 2 or above20 >= 3:
        return 'pass'
    if bull == 0 and above20 <= 1:
        return 'blocked'
    return None


def build_recommendations(cfg, meta, rows, live, context, *, now, completed_day):
    eligible_report = bool(
        completed_day and meta.get('mode') == 'live' and meta.get('scan_ok') is True
        and meta.get('verified_asof') == completed_day
    )
    report_asof = completed_day if eligible_report else None
    gate = (meta.get('v1_screen') or {}).get('market_gate') if eligible_report else None
    intraday = live['phase'] == 'live'
    review_snap = None if intraday else live.get('review_snapshot')
    review_mode = bool(not intraday and isinstance(review_snap, dict) and review_snap.get('fresh_rows'))
    effective_live = live
    if review_mode:
        effective_live = {
            **live,
            'asof': review_snap.get('asof'),
            'universe_count': review_snap.get('universe_count') or len(review_snap.get('fresh_rows') or []),
            'eligible_count': len(review_snap.get('eligible_rows') or []),
            'fresh_rows': review_snap.get('fresh_rows') or [],
            'eligible_rows': review_snap.get('eligible_rows') or [],
        }

    if intraday:
        pulse = context.market(now, now.date().isoformat(), cfg)
        if pulse and context.output.is_dir():
            context.warm_sector_flow(now, cfg)
    elif review_mode:
        from market_pulse import PULSE_FILE
        cached_pulse = read(context.output / PULSE_FILE)
        pulse = cached_pulse if isinstance(cached_pulse, dict) and cached_pulse.get('valid') else {}
    else:
        pulse = {}

    if gate not in ('pass', 'blocked') and pulse:
        gate = _derive_gate_from_pulse(pulse)
    tiered_gate = resolve_tiered_market_gate(pulse, v1_gate=gate)

    research = []
    if (intraday or review_mode) and report_asof:
        trend_pool = select_research(rows, cfg, expected_day=report_asof, limit=len(rows), trend_only=True)
        research = _current_research(trend_pool, effective_live, output=context.output, now=now, cfg=cfg)
    maps = _industry_maps(context.output, pulse, now.date().isoformat(), now, cfg=cfg)
    pattern_day = completed_day or ((now.date() - timedelta(days=1)).isoformat() if (intraday or review_mode) else None)
    pattern_snapshot = (context.pattern_scan(now, pattern_day, effective_live, research, cfg,
                                             maps=maps, review_mode=review_mode)
                        if (intraday or review_mode) and pattern_day else {})
    excluded = {str(code).zfill(6) for code in cfg.get('daily_excludes', [])}
    # For aggressive chasing strategies (_daban), only 'pass' allows tradeable; cautious/blocked stays strict.
    daban_gate = 'pass' if tiered_gate.get('tier') == 'pass' else ('blocked' if tiered_gate.get('tier') in ('cautious', 'blocked') else gate)
    short_card = _short(effective_live, pulse, gate, cfg=cfg, output=context.output, now=now,
                        maps=maps, review_mode=review_mode, tiered_gate=tiered_gate)
    mid_card = _mid(research, context.output, now, effective_live, report_asof,
                    maps=maps, pulse=pulse, review_mode=review_mode, tiered_gate=tiered_gate)
    daban_card = _daban(effective_live, pulse, daban_gate, excluded, output=context.output, now=now,
                        maps=maps, cfg=cfg, review_mode=review_mode)
    leader_card = _leader(pulse, effective_live, excluded, output=context.output, now=now,
                          maps=maps, cfg=cfg, review_mode=review_mode)
    bottom_card = _bottom_fractal(effective_live, pulse, gate, pattern_snapshot, excluded,
                                  output=context.output, now=now, maps=maps, cfg=cfg, review_mode=review_mode,
                                  tiered_gate=tiered_gate)
    pullback_card = _uptrend_pullback(effective_live, pulse, gate, pattern_snapshot, excluded,
                                      output=context.output, now=now, maps=maps, cfg=cfg, review_mode=review_mode,
                                      tiered_gate=tiered_gate)
    if intraday:
        warm_day = report_asof or pattern_day
        all_need_codes = list(dict.fromkeys(
            [row['code'] for row, _ in research]
            + [c['code'] for card in (short_card, daban_card, leader_card, bottom_card, pullback_card)
               for c in card['candidates']]
        ))
        if warm_day and all_need_codes:
            context.warm_industries(all_need_codes, warm_day)
    poll_seconds = live['next_refresh_in']
    if intraday and (not pulse or (research and not maps[0][1])):
        poll_seconds = min(poll_seconds, 10)
    if intraday and pattern_snapshot.get('warming'):
        poll_seconds = min(poll_seconds, 6)
    return {
        'generated_at': now.isoformat(timespec='seconds'),
        'poll_seconds': poll_seconds,
        'excluded': sorted(excluded),
        'market_gate': tiered_gate,
        'strategies': {
            'short': short_card,
            'mid': mid_card,
            'portfolio': daban_card,
            'leader': leader_card,
            'bottom_fractal': bottom_card,
            'uptrend_pullback': pullback_card,
        },
    }
