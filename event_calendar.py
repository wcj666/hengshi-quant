"""Monthly macro & derivatives expiration event calendar with post-event SH index tracker.

Generates deterministic recurring A-share & global risk events (FOMC decisions,
US Non-Farm Payrolls, CSI index futures delivery, US Triple/Quadruple Witching,
China LPR, A-share ETF option expiry, China PMI, China CPI/PPI window) and
backfills the next A-share trading session's Shanghai Composite change.
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import secrets
from zoneinfo import ZoneInfo

from market_pulse import fetch_tencent_index_daily

CST = ZoneInfo('Asia/Shanghai')
SH_CACHE_FILE = 'sh_index_daily_cache.json'

# Official Federal Reserve FOMC rate-decision announcement timestamps (Beijing Time, UTC+8).
# Daylight saving (Mar–Nov): 02:00 CST next day; standard time (Dec–Feb): 03:00 CST next day.
FOMC_DATES_CST = {
    # 2025
    '2025-01-30': ('03:00', '美联储 1 月联邦基金利率决议'),
    '2025-03-20': ('02:00', '美联储 3 月联邦基金利率决议（含点阵图）'),
    '2025-05-08': ('02:00', '美联储 5 月联邦基金利率决议'),
    '2025-06-19': ('02:00', '美联储 6 月联邦基金利率决议（含点阵图）'),
    '2025-07-31': ('02:00', '美联储 7 月联邦基金利率决议'),
    '2025-09-18': ('02:00', '美联储 9 月联邦基金利率决议（含点阵图）'),
    '2025-10-30': ('02:00', '美联储 10 月联邦基金利率决议'),
    '2025-12-11': ('03:00', '美联储 12 月联邦基金利率决议（含点阵图）'),
    # 2026
    '2026-01-29': ('03:00', '美联储 1 月联邦基金利率决议'),
    '2026-03-19': ('02:00', '美联储 3 月联邦基金利率决议（含点阵图）'),
    '2026-04-30': ('02:00', '美联储 4 月联邦基金利率决议'),
    '2026-06-18': ('02:00', '美联储 6 月联邦基金利率决议（含点阵图）'),
    '2026-07-30': ('02:00', '美联储 7 月联邦基金利率决议'),
    '2026-09-17': ('02:00', '美联储 9 月联邦基金利率决议（含点阵图）'),
    '2026-10-29': ('02:00', '美联储 10 月联邦基金利率决议'),
    '2026-12-10': ('03:00', '美联储 12 月联邦基金利率决议（含点阵图）'),
    # 2027
    '2027-01-28': ('03:00', '美联储 1 月联邦基金利率决议'),
    '2027-03-18': ('02:00', '美联储 3 月联邦基金利率决议（含点阵图）'),
    '2027-04-29': ('02:00', '美联储 4 月联邦基金利率决议'),
    '2027-06-17': ('02:00', '美联储 6 月联邦基金利率决议（含点阵图）'),
    '2027-07-29': ('02:00', '美联储 7 月联邦基金利率决议'),
    '2027-09-16': ('02:00', '美联储 9 月联邦基金利率决议（含点阵图）'),
    '2027-10-28': ('02:00', '美联储 10 月联邦基金利率决议'),
    '2027-12-16': ('03:00', '美联储 12 月联邦基金利率决议（含点阵图）'),
}

WEEKDAY_CN = ('周一', '周二', '周三', '周四', '周五', '周六', '周日')


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """Return the n-th occurrence (1-indexed) of weekday (0=Mon..6=Sun) in year/month."""
    first_wd, _ = calendar.monthrange(year, month)
    day = 1 + (weekday - first_wd) % 7 + (n - 1) * 7
    return date(year, month, day)


def _next_business_day(d: date) -> date:
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _atomic_write_json(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + secrets.token_hex(4) + '.tmp')
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def _load_sh_bars(output, *, now: datetime, fetch: bool = True) -> list[dict]:
    cache_path = Path(output) / SH_CACHE_FILE
    cached = None
    try:
        cached = json.loads(cache_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        cached = None
    if isinstance(cached, dict) and cached.get('bars') and cached.get('updated_at'):
        try:
            ts = datetime.fromisoformat(cached['updated_at']).astimezone(CST)
            # Event post-market tracking only uses completed daily closes; 3h cache avoids blocking page loads.
            if 0 <= (now - ts).total_seconds() < 10800 and ts.date() == now.date():
                return cached['bars']
        except ValueError:
            pass
    if not fetch:
        return (cached or {}).get('bars', []) if isinstance(cached, dict) else []
    try:
        bars = fetch_tencent_index_daily('sh000001', count=120)
        if bars:
            _atomic_write_json(cache_path, {'updated_at': now.isoformat(timespec='seconds'), 'bars': bars})
            return bars
    except Exception:
        pass
    return (cached or {}).get('bars', []) if isinstance(cached, dict) else []


def monthly_events(year: int, month: int) -> list[dict]:
    """Generate deterministic core macro & derivatives events for YYYY-MM."""
    events = []

    # 1. US Non-Farm Payrolls: first Friday of the month (20:30 or 21:30 CST)
    nfp_day = _nth_weekday(year, month, 4, 1)
    nfp_time = '20:30' if 4 <= month <= 10 else '21:30'
    events.append({
        'id': f'nfp-{year:04d}-{month:02d}',
        'date': nfp_day.isoformat(),
        'time': nfp_time,
        'title': '美国非农就业数据公布',
        'risk': 'high',
        'risk_label': '高风险',
        'category': '海外宏观',
        'impact': '晚间公布，直接影响美联储降息预期、美债收益率及次交易日 A 股开盘情绪。',
        'after_close': True,
    })

    # 2. FOMC Interest Rate Decision (if scheduled in this month)
    prefix = f'{year:04d}-{month:02d}-'
    for day_str, (hhmm, title) in sorted(FOMC_DATES_CST.items()):
        if day_str.startswith(prefix):
            events.append({
                'id': f'fomc-{day_str}',
                'date': day_str,
                'time': hhmm,
                'title': f'[美国] {title}',
                'risk': 'high',
                'risk_label': '高风险',
                'category': '海外宏观',
                'impact': '美联储利率决议与会后声明影响全球无风险利率、汇率及北向/外资风险偏好。',
                'after_close': False,
            })

    # 3. China CPI/PPI release window (typically 9th or 10th, business day)
    cpi_day = _next_business_day(date(year, month, 9))
    events.append({
        'id': f'cn-cpi-{year:04d}-{month:02d}',
        'date': cpi_day.isoformat(),
        'time': '09:30',
        'title': f'[中国] {month}月 CPI / PPI 物价数据窗口',
        'risk': 'medium',
        'risk_label': '中风险',
        'category': '国内宏观',
        'impact': '反映内需通胀与工业品价格冷暖，影响消费、周期及顺周期板块预期（具体日以统计局公告为准）。',
        'after_close': False,
    })

    # 4. A-share CSI index futures delivery (3rd Friday) + US Quadruple Witching (Mar/Jun/Sep/Dec 3rd Friday)
    fut_day = _nth_weekday(year, month, 4, 3)
    quad_witch = month in (3, 6, 9, 12)
    events.append({
        'id': f'futures-{year:04d}-{month:02d}',
        'date': fut_day.isoformat(),
        'time': '15:00',
        'title': 'A股股指期货交割日 + 美股四巫日' if quad_witch else 'A股股指期货交割日（IF/IH/IC/IM）',
        'risk': 'high',
        'risk_label': '高风险',
        'category': '衍生品交割',
        'impact': ('期指移仓换月与海外四巫共振，谨防盘中及尾盘剧烈波动与资金调仓。'
                   if quad_witch else '中金所股指期货合约到期交割，关注权重股午后异动与尾盘放量波动。'),
        'after_close': False,
    })

    # 5. China LPR (20th, deferred to Monday if weekend)
    lpr_day = _next_business_day(date(year, month, 20))
    events.append({
        'id': f'lpr-{year:04d}-{month:02d}',
        'date': lpr_day.isoformat(),
        'time': '09:00',
        'title': f'[中国] {month}月 LPR 贷款市场报价利率',
        'risk': 'medium',
        'risk_label': '中风险',
        'category': '国内宏观',
        'impact': '关注 1 年期 / 5 年期 LPR 是否调整，直接影响金融、地产及货币宽松预期。',
        'after_close': False,
    })

    # 6. A-share ETF Option expiry (4th Wednesday)
    opt_day = _nth_weekday(year, month, 2, 4)
    events.append({
        'id': f'etf-opt-{year:04d}-{month:02d}',
        'date': opt_day.isoformat(),
        'time': '15:00',
        'title': 'A股 50ETF / 300ETF / 500ETF 期权行权日',
        'risk': 'medium',
        'risk_label': '中风险',
        'category': '衍生品交割',
        'impact': '期权末日轮行权交割日，权重指数易出现钉盘或尾盘情绪放大。',
        'after_close': False,
    })

    # 7. China Official Manufacturing PMI (last day of month, 09:30)
    last_dom = calendar.monthrange(year, month)[1]
    pmi_day = date(year, month, last_dom)
    events.append({
        'id': f'pmi-{year:04d}-{month:02d}',
        'date': pmi_day.isoformat(),
        'time': '09:30',
        'title': f'[中国] {month}月官方制造业 / 非制造业 PMI',
        'risk': 'medium',
        'risk_label': '中风险',
        'category': '国内宏观',
        'impact': '月末经济景气先行指标（50 为荣枯线），影响顺周期及大盘中线预期。',
        'after_close': False,
    })

    events.sort(key=lambda e: (e['date'], e['time']))
    return events


def _post_event_sh_return(event: dict, bars: list[dict], today: date):
    """Find the first A-share trading day reacting to the event and compute SH index pct change."""
    ev_day = date.fromisoformat(event['date'])
    if ev_day > today:
        return None, '未发生'
    # After-close / evening events (e.g. US NFP 20:30/21:30) impact the NEXT A-share trading day strictly > ev_day.
    # Pre-open / intraday events (e.g. FOMC 03:00, LPR 09:00, Futures delivery) impact the first trading day >= ev_day.
    strict_after = bool(event.get('after_close'))
    for i, bar in enumerate(bars):
        b_day = date.fromisoformat(bar['date'])
        matched = (b_day > ev_day) if strict_after else (b_day >= ev_day)
        if not matched:
            continue
        if i == 0 or bars[i - 1]['close'] <= 0:
            return None, '待核验'
        pct = round((bar['close'] - bars[i - 1]['close']) / bars[i - 1]['close'] * 100.0, 2)
        return {'trade_date': bar['date'], 'sh_close': round(bar['close'], 2), 'sh_pct': pct}, '已追踪'
    return None, '待开盘'


def build_event_calendar(output, *, month: str | None = None, now: datetime | None = None, fetch_sh: bool = True):
    """Build monthly macro & derivatives event calendar with countdowns and post-event SH tracking."""
    clock = (now or datetime.now(CST)).astimezone(CST)
    today = clock.date()
    if month is not None:
        if not isinstance(month, str) or len(month) != 7 or month[4] != '-':
            raise ValueError('月份格式须为 YYYY-MM')
        try:
            year, mon = int(month[:4]), int(month[5:7])
            if not (2020 <= year <= 2035 and 1 <= mon <= 12):
                raise ValueError('月份超出范围')
        except ValueError as exc:
            raise ValueError('月份格式须为 YYYY-MM') from exc
    else:
        year, mon = today.year, today.month

    raw_events = monthly_events(year, mon)
    sh_bars = _load_sh_bars(output, now=clock, fetch=fetch_sh)

    enriched = []
    high_risk_count = 0
    upcoming_count = 0
    passed_count = 0
    near_alerts = []

    for ev in raw_events:
        ev_day = date.fromisoformat(ev['date'])
        hh, mm = map(int, ev['time'].split(':'))
        ev_dt = datetime(ev_day.year, ev_day.month, ev_day.day, hh, mm, tzinfo=CST)
        delta_days = (ev_day - today).days
        is_passed = ev_dt < clock
        if is_passed:
            passed_count += 1
            countdown = '已过'
        else:
            upcoming_count += 1
            if delta_days == 0:
                countdown = '今天'
            elif delta_days == 1:
                countdown = '明天'
            else:
                countdown = f'{delta_days}天后'
        if ev['risk'] == 'high':
            high_risk_count += 1

        impact_track, impact_status = _post_event_sh_return(ev, sh_bars, today)
        item = {
            **ev,
            'weekday': WEEKDAY_CN[ev_day.weekday()],
            'delta_days': delta_days,
            'passed': is_passed,
            'countdown': countdown,
            'post_market': impact_track,
            'post_market_status': impact_status,
        }
        enriched.append(item)
        if not is_passed and ev['risk'] == 'high' and 0 <= delta_days <= 4:
            near_alerts.append(item)

    # Also check next month's first 4 days if near end of current month
    if (year, mon) == (today.year, today.month) and today.day >= 26:
        ny, nm = (year + 1, 1) if mon == 12 else (year, mon + 1)
        for ev in monthly_events(ny, nm):
            ev_day = date.fromisoformat(ev['date'])
            delta_days = (ev_day - today).days
            if ev['risk'] == 'high' and 0 <= delta_days <= 4:
                near_alerts.append({
                    **ev,
                    'weekday': WEEKDAY_CN[ev_day.weekday()],
                    'delta_days': delta_days,
                    'passed': False,
                    'countdown': '明天' if delta_days == 1 else f'{delta_days}天后',
                })

    prev_y, prev_m = (year - 1, 12) if mon == 1 else (year, mon - 1)
    next_y, next_m = (year + 1, 1) if mon == 12 else (year, mon + 1)

    return {
        'month': f'{year:04d}-{mon:02d}',
        'prev_month': f'{prev_y:04d}-{prev_m:02d}',
        'next_month': f'{next_y:04d}-{next_m:02d}',
        'asof': clock.isoformat(timespec='seconds'),
        'total_count': len(enriched),
        'high_risk_count': high_risk_count,
        'upcoming_count': upcoming_count,
        'passed_count': passed_count,
        'near_high_risk': near_alerts,
        'events': enriched,
        'note': '自动追踪事件后首个 A 股交易日上证指数涨跌幅（红涨绿跌）；具体宏观公布时刻以官方最新公告为准。',
    }
