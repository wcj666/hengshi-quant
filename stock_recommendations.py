"""Rank research candidates without treating a score as permission to trade."""
from datetime import datetime
from math import isfinite
from pathlib import Path
from threading import Lock, Thread
from time import monotonic

from daily_observe import select_research
from live_daily_observe import RISK_NAME, STOCK_CODE
from quote_health import parse_provider_time
from strategy_runtime import CST, read, write


PULSE_MAX_AGE = 180
BOARD_RETRY_SECONDS = 600
PORTFOLIO_LIMIT = 4
LEADER_BROKEN_CAP = 25
LEADER_SENTIMENT_FLOOR = 60
BOARD_CACHE = 'recommendation_industries.json'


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


def _live_candidate(row, reason, details=()):
    fields = ('code', 'name', 'price', 'pct', 'amount', 'ask_price', 'upper_limit', 'source_timestamp')
    return {key: row.get(key) for key in fields} | {
        'price_kind': 'live', 'tradeable': True, 'reason': reason, 'details': list(details),
    }


def _short(live, pulse, gate):
    candidates = [_live_candidate(row, '当日涨幅靠前，卖一有挂单，最新价与卖一价均低于涨停价')
                  for row in live['shortlist']]
    active = live['phase'] == 'live'
    weak = gate == 'blocked' or pulse.get('tier') in ('cold', 'freeze')
    status = ('watch' if weak or not candidates else 'ready') if active else 'closed'
    if live['phase'] in ('waiting', 'unavailable'):
        status = 'unavailable'
    market_note = '市场偏弱 · 盘中强势仅供观察' if weak and active else live['status']
    if active and live.get('coverage_partial'):
        market_note += ' · 部分行情批次缺失'
    action = ('等待下一个可核验的连续竞价时段。' if not active else
              '先看板块是否同步走强，等回踩后仍有承接，再核对盘口与原交易计划。')
    return _card('短线', '短线看资金是否持续承接，先核对成交条件，再看涨幅。',
                 status, 'risk' if weak and active else ('good' if status == 'ready' else 'muted'),
                 market_note, action, live['source'], live.get('asof'),
                 [_metric('近期有效报价', live.get('universe_count') if active else None, '只'),
                  _metric('符合盘口条件', live.get('eligible_count') if active else None, '只')],
                 ['沪深 A 股当日上涨，剔除 ST、退市和手工排除股票。',
                  '最新价与卖一价低于涨停价，卖一须有挂单。',
                  '按涨幅、成交额排序，保留最多 5 只。'], candidates)


def _fundamental_notes(output, code, now):
    item = read(Path(output) / 'fundamentals_cache' / f'{code}.json')
    checked_at = parse_provider_time(item.get('fetched_at'))
    if not item.get('available') or not checked_at or not 0 <= (now - checked_at).total_seconds() < 21600:
        return ['财报和估值待核验。']
    period = item.get('report_period')
    growth = _number(item.get('profit_yoy')) if period else None
    pe = _number(item.get('pe_ttm'))
    return [f'财报期 {period} 净利同比 {growth:+.2f}%' if growth is not None else '盈利增速待核验。',
            f'缓存 PE（TTM）{pe:.2f} 倍' if pe is not None and pe > 0 else 'PE 估值待核验。']


def _current_research(rows, live):
    quotes = {row['code']: row for row in live.get('fresh_rows', [])}
    matched = [(row, quotes[row['code']]) for row in rows if row['code'] in quotes
               and -4 <= quotes[row['code']]['pct'] <= 8]
    matched.sort(key=lambda pair: (-pair[0]['total_score'], -pair[1]['amount'],
                                   -pair[1]['pct'], pair[0]['code']))
    return matched[:40]


def _research_row(row, quote, output, now, sector=None):
    return {'code': row['code'], 'name': quote['name'], 'sector': sector, 'price': quote['price'],
            'pct': quote['pct'], 'amount': quote['amount'], 'score': row['total_score'],
            'reason': f'日线趋势基准 {row["asof"]} · {row["reasons"][0]}',
            'details': row['reasons'][1:] + _fundamental_notes(output, row['code'], now),
            'tradeable': False, 'price_kind': 'live', 'source_timestamp': quote['source_timestamp']}


def _research_status(live, baseline):
    if live['phase'] in ('break', 'closed', 'auction'):
        return 'closed', live['status']
    if live['phase'] != 'live':
        return 'unavailable', live['status']
    if not baseline:
        return 'unavailable', '等待最近完整日线的趋势扫描'
    return 'watch', None


def _mid(research, output, now, live, baseline):
    status, waiting = _research_status(live, baseline)
    candidates = [_research_row(row, quote, output, now) for row, quote in research[:5]]
    headline = waiting or ('完整日线趋势通过 · 按盘中行情重新入选'
                           if candidates else '当前暂无同时满足日线与盘中条件的标的')
    return _card('中线', '价格可拆成每股盈利 × 市盈率，中线要核对盈利质量和估值，并用趋势确认。',
                 status, 'watch' if status == 'watch' else 'muted', headline,
                 '打开个股诊断核对盈利变化、现金流和估值，回调后再评估趋势是否维持。' if not waiting else None,
                 '衡势完整日线 · 腾讯当前盘口', live.get('asof') if not waiting else None,
                 [_metric('通过盘中复筛', len(research) if not waiting else None, '只')],
                 ['20 日均线向上并且高于 60 日均线。',
                  '20 日平均成交额至少 1 亿元，当前涨跌幅须在 −4% 至 +8%。',
                  '按趋势分排序，同分按今日成交额、涨跌幅排序。'], candidates)


def _portfolio(research, output, now, live, baseline, gate, maps, pulse):
    status, waiting = _research_status(live, baseline)
    basket = {}
    source = '衡势完整日线 · 腾讯当前盘口'
    for industry_source, industries in maps:
        diversified = {}
        for row, quote in research:
            sector = industries.get(row['code'])
            if sector and sector not in diversified:
                diversified[sector] = (row, quote)
                if len(diversified) == PORTFOLIO_LIMIT:
                    break
        if len(diversified) > len(basket):
            basket, source = diversified, f'衡势完整日线 · 腾讯当前盘口 · {industry_source}'
    candidates = [_research_row(row, quote, output, now, sector)
                  for sector, (row, quote) in basket.items()] if len(basket) >= 2 else []
    weak = gate == 'blocked' and not waiting
    if waiting:
        headline = waiting
    elif weak:
        headline = ('大盘条件受阻 · 当前组合仅供研究' if candidates else
                    '大盘条件受阻 · 当前暂无可组组合')
    elif candidates:
        headline = '按当前入选股和行业分散生成组合'
    else:
        headline = '等待至少两个行业的有效候选'
    trend_cap = _number(pulse.get('trend_position_pct'))
    tier_cap = {'freeze': 20, 'cold': 30, 'neutral': 45, 'warm': 65, 'hot': 75}.get(pulse.get('tier'))
    reference_cap = min(trend_cap, tier_cap) if None not in (trend_cap, tier_cap) else None
    return _card('组合', '先控制同一行业集中度，再评估组合整体风险和现金余量。',
                 status, 'risk' if weak else ('watch' if status == 'watch' else 'muted'),
                 headline, '先复核实际持仓、现金和风控上限，再评估组合。大盘条件受阻时等待。' if not waiting else None,
                 source, live.get('asof') if not waiting else None,
                 [_metric('已核验行业', len(basket) if not waiting else None, '个'),
                  {'label': '沪深300市场条件', 'value': {'pass': '通过', 'blocked': '受阻'}.get(gate)},
                  _metric('市场参考总仓位上限', 0 if weak else reference_cap, '%')],
                 ['只从通过当前行情复筛的中线趋势候选里组建。',
                  '同一行业只取一只，至少两个行业，最多四只。',
                  '组合为研究样本，行业之间仍需复核相关性。'], candidates)


def _leader_candidates(pulse, live, excluded):
    pools = pulse.get('leader_pools') or {}
    yesterday = {row['code']: row.get('streak') for row in pools.get('previous') or []}
    groups = ((pools.get('broken'), '盘中炸板后符合当前盘口条件'),
              (pools.get('previous'), '上日涨停，符合当前盘口条件'))
    local = {row['code']: row for row in live.get('eligible_rows', [])}

    ranked = {}
    for group, evidence in groups:
        for row in group or []:
            code, name = row['code'], row['name']
            if code not in local or code in excluded or not STOCK_CODE.fullmatch(code) or RISK_NAME.search(name):
                continue
            streak = yesterday.get(code)
            details = [f'昨日 {streak} 连板'] if streak else []
            details.append('卖一有挂单，仍须确认承接')
            candidate = _live_candidate(local[code], evidence, details)
            candidate['sector'] = row.get('sector') or None
            rank = (streak or 0, candidate.get('amount') or 0, candidate['pct'])
            ranked.setdefault(code, (rank, candidate))
    ordered = sorted(ranked.values(), key=lambda entry: entry[0], reverse=True)
    return [item for _, item in ordered[:5]]


def _leader(pulse, live, excluded):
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
    candidates = _leader_candidates(pulse, live, excluded) if verified else []
    status = ('ready' if supportive and candidates else 'watch') if verified else 'unavailable'
    headline = ('接力环境偏弱 · 以观察为主' if weak else '接力环境可跟踪' if supportive else
                '接力环境待核验')
    if live['phase'] != 'live':
        status, headline = _research_status(live, None)
    action = (f'当前观望。等炸板率回到 {LEADER_BROKEN_CAP}% 以内、跌停少于涨停且情绪达到 {LEADER_SENTIMENT_FLOOR} 分，再看前排能否回踩转强。'
              if not supportive else '等待前排回踩时仍有承接，结合板块跟涨和卖一盘口再评估。')
    return _card('龙头', '龙头的溢价来自题材带动和资金承接，接力情绪转弱时优先控制风险。',
                 status, 'risk' if weak else ('good' if status == 'ready' else 'muted'), headline,
                 action if live['phase'] == 'live' else None, '东方财富涨停／炸板池 · 衡势市场情绪 · 腾讯盘口',
                 live.get('asof'),
                 [{'label': '涨停 / 跌停', 'value': f'{up:g} / {down:g}' if up is not None and down is not None else None},
                  _metric('炸板率', broken_rate, '%'),
                  {**_metric('最高连板', maximum, '板'), 'note': f'2板及以上 {multi} 只' if multi is not None else None},
                  _metric('大盘情绪', sentiment, '分')],
                 ['用当日炸板及上日涨停作线索，所有入选股须通过当前盘口复筛。',
                  '同方向优先核对连板高度与成交额。盘中还须符合实时卖一条件。'], candidates)


def _industry_maps(output, pulse, asof, now):
    board_cache = read(Path(output) / BOARD_CACHE)
    at = parse_provider_time(board_cache.get('asof'))
    ths = board_cache.get('industries', {}) if at and 0 <= (now - at).total_seconds() < 7 * 86400 else {}
    if not isinstance(ths, dict):
        ths = {}
    em = {}
    if pulse.get('pool_day') == asof:
        for group in (pulse.get('leader_pools') or {}).values():
            for row in group or []:
                if row.get('sector'):
                    em[row['code']] = row['sector']
    return [('同花顺行业', ths), ('东方财富股池行业', em)]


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
        timestamp = parse_provider_time(cached.get('updated_at'))
        current = (cached.get('valid') is True and cached.get('pool_day') == target_day and timestamp
                   and 0 <= (now - timestamp).total_seconds() <= PULSE_MAX_AGE)
        if not current:
            self._schedule('pulse', 45, lambda: build_market_pulse(self.output, cfg, force=True))
        return cached if current else {}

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
            write(self.output / BOARD_CACHE, {'day': asof, 'asof': datetime.now(CST).isoformat(),
                                              'industries': industries | mapped, 'checked': sorted(checked | set(boards))})
        self._schedule('industry', BOARD_RETRY_SECONDS, fetch)


def build_recommendations(cfg, meta, rows, live, context, *, now, completed_day):
    eligible_report = bool(
        completed_day and meta.get('mode') == 'live' and meta.get('scan_ok') is True
        and meta.get('verified_asof') == completed_day
    )
    report_asof = completed_day if eligible_report else None
    gate = (meta.get('v1_screen') or {}).get('market_gate') if eligible_report else None
    intraday = live['phase'] == 'live'
    pulse = context.market(now, now.date().isoformat(), cfg) if intraday else {}
    research = []
    if intraday and report_asof:
        trend_pool = select_research(rows, cfg, expected_day=report_asof, limit=len(rows), trend_only=True)
        research = _current_research(trend_pool, live)
        context.warm_industries([row['code'] for row, _ in research], report_asof)
    excluded = {str(code).zfill(6) for code in cfg.get('daily_excludes', [])}
    maps = _industry_maps(context.output, pulse, now.date().isoformat(), now) if research else []
    poll_seconds = live['next_refresh_in']
    if intraday and (not pulse or (research and not maps[0][1])):
        poll_seconds = min(poll_seconds, 10)
    return {
        'generated_at': now.isoformat(timespec='seconds'),
        'poll_seconds': poll_seconds,
        'excluded': sorted(excluded),
        'strategies': {
            'short': _short(live, pulse, gate),
            'mid': _mid(research, context.output, now, live, report_asof),
            'portfolio': _portfolio(research, context.output, now, live, report_asof, gate, maps, pulse),
            'leader': _leader(pulse, live, excluded),
        },
    }
