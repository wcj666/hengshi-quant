"""Rank today's in-session A-share quotes without using daily bars."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from math import ceil, isfinite
import re
from threading import Lock, Thread
from time import monotonic
from zoneinfo import ZoneInfo

from portfolio_quotes import tencent_full_snapshot
from quote_health import numeric, parse_provider_time


SHANGHAI = ZoneInfo('Asia/Shanghai')
SOURCE = '腾讯公开行情'
SCOPE = '沪深 A 股（含创业板、科创板，排除 ST 和退市类股票）'
SORT_RULE = '按当日涨幅排序，同涨幅按当日成交额排序'
REFRESH_SECONDS = 60
RETRY_SECONDS = 10
MAX_QUOTE_AGE = timedelta(seconds=90)
STOCK_CODE = re.compile(r'(?:00\d|30[01]|60[0-5]|688)\d{3}')
RISK_NAME = re.compile(r'ST|退', re.IGNORECASE)


def _snapshot(fetch, day):
    frame, _, errors = fetch(deadline_seconds=30, expected_day=day)
    rows = []
    invalid = 0
    for item in frame.to_dict('records'):
        code, name = item['code'], item['name'].strip()
        if not STOCK_CODE.fullmatch(code) or RISK_NAME.search(name):
            continue
        price, amount = numeric(item['price']), numeric(item['amount'])
        stamp = parse_provider_time(item['source_timestamp'])
        pct = item['pct']
        if not name or not price or not amount or not stamp or not isfinite(pct):
            invalid += 1
            continue
        rows.append((stamp, {'code': code, 'name': name, 'price': price, 'pct': float(pct),
                            'amount': amount, 'source_timestamp': stamp.astimezone(SHANGHAI).isoformat()}))
    rows.sort(key=lambda entry: (-entry[1]['pct'], -entry[1]['amount'], entry[1]['code']))
    partial = any('批次超时' in error or '批次失败' in error for error in errors)
    return rows, invalid, partial


def _until(now, boundary):
    return min(REFRESH_SECONDS, ceil((datetime.combine(now.date(), boundary, SHANGHAI) - now).total_seconds()))


class LiveDailyObserve:
    """Share one in-flight snapshot across dashboard tabs."""

    def __init__(self, fetch=tencent_full_snapshot):
        self._fetch = fetch
        self._lock = Lock()
        self._loading = False
        self._next_attempt = 0.0
        self._day = None
        self._snapshot = ([], 0, False)
        self._error = False

    def _refresh(self, day):
        try:
            result = _snapshot(self._fetch, day)
        except Exception:
            with self._lock:
                self._error = True
                self._next_attempt = monotonic() + RETRY_SECONDS
                self._loading = False
        else:
            with self._lock:
                self._snapshot = result
                self._error = False
                self._loading = False

    def read(self, now, trading_dates, cfg):
        now = now.astimezone(SHANGHAI)
        day = now.date().isoformat()
        excluded = {str(code).zfill(6) for code in cfg.get('daily_excludes', [])}
        report = dict(phase='waiting', status='等待开盘，9:30 开始盘中检测', asof=None,
                      shortlist=[], count=0, universe_count=0, invalid_rows=0,
                      source=SOURCE, scope=SCOPE, sort_rule=SORT_RULE, excluded=sorted(excluded),
                      coverage_partial=False, refresh_failed=False, next_refresh_in=REFRESH_SECONDS)
        clock = now.time()
        if not trading_dates:
            return dict(report, phase='unavailable', status='暂时无法核验 A 股交易日历')
        if day not in trading_dates:
            return dict(report, phase='closed', status='今天是非交易日')
        if clock < time(9, 30):
            return dict(report, next_refresh_in=_until(now, time(9, 30)))
        if time(11, 30) <= clock < time(13):
            return dict(report, phase='break', status='午间休市，13:00 恢复盘中检测',
                        next_refresh_in=_until(now, time(13)))
        if clock >= time(15):
            return dict(report, phase='closed', status='今日已收盘，下个交易日开盘后恢复')

        tick = monotonic()
        with self._lock:
            if not self._loading and (day != self._day or tick >= self._next_attempt):
                if day != self._day:
                    self._day = day
                    self._snapshot = ([], 0, False)
                    self._error = False
                self._loading = True
                self._next_attempt = tick + REFRESH_SECONDS
                Thread(target=self._refresh, args=(day,), daemon=True, name='live-daily-observe').start()
            rows, invalid, partial = self._snapshot
            loading, error, next_attempt = self._loading, self._error, self._next_attempt

        morning = clock < time(11, 30)
        session_open = time(9, 30) if morning else time(13)
        earliest = max(datetime.combine(now.date(), session_open, SHANGHAI), now - MAX_QUOTE_AGE)
        fresh = [(stamp, row) for stamp, row in rows if earliest <= stamp <= now]
        retry = 3 if loading else max(1, min(REFRESH_SECONDS, int(next_attempt - tick) + 1))
        retry = min(retry, _until(now, time(11, 30) if morning else time(15)))
        if not fresh:
            if loading:
                return dict(report, status='正在抓取当日盘中行情', next_refresh_in=retry)
            return dict(report, phase='unavailable',
                        status='暂未收到有效的当日盘中行情', next_refresh_in=retry)

        watched = {str(item['code']).zfill(6) for item in cfg.get('watchlist', [])}
        top = [row for _, row in fresh if row['code'] not in excluded][:5]
        shortlist = [dict(row, rank=rank, in_watchlist=row['code'] in watched)
                     for rank, row in enumerate(top, 1)]
        status = '盘中强度排行' if shortlist else '当前没有符合观察范围的股票'
        if error:
            status = '行情刷新失败，显示仍在有效期内的盘中报价'
        return dict(report, phase='live', status=status,
                    asof=max(stamp for stamp, _ in fresh).astimezone(SHANGHAI).isoformat(),
                    shortlist=shortlist, count=len(shortlist), universe_count=len(fresh),
                    invalid_rows=invalid + len(rows) - len(fresh), coverage_partial=partial, refresh_failed=error,
                    next_refresh_in=retry)
