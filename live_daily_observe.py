"""Rank advancing A-shares with in-session sell orders below the price limit."""
from __future__ import annotations

from datetime import datetime, time, timedelta
import json
from math import ceil, isfinite
import os
from pathlib import Path
import re
from threading import Lock, Thread
from time import monotonic
from zoneinfo import ZoneInfo

from portfolio_quotes import tencent_full_snapshot
from quote_health import numeric, parse_provider_time


SHANGHAI = ZoneInfo('Asia/Shanghai')
SOURCE = '腾讯公开行情'
SCOPE = '沪深 A 股中当日上涨、卖一有挂单且股价和卖一价均低于涨停价的股票（排除 ST 和退市类股票）'
SORT_RULE = '按当日涨幅排序，同涨幅按当日成交额排序'
REFRESH_SECONDS = 30
RETRY_SECONDS = 10
MAX_QUOTE_AGE = timedelta(seconds=90)
CLOSING_AUCTION = time(14, 57)
STOCK_CODE = re.compile(r'(?:00\d|30[01]|60[0-5]|688)\d{3}')
RISK_NAME = re.compile(r'ST|退', re.IGNORECASE)
SNAPSHOT_FILE = 'last_market_snapshot.json'


def _finite_opt(val):
    try:
        v = float(val)
        return v if isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _snapshot(fetch, day):
    frame, _, errors = fetch(deadline_seconds=30, expected_day=day, include_order_book=True)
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
        ask = numeric(item.get('ask_price'))
        ask_size = numeric(item.get('ask_size'))
        upper = numeric(item.get('upper_limit'))
        has_ask = ask_size is not None
        eligible = bool(pct > 0 and has_ask and ask and upper and max(price, ask) < upper)
        rows.append((stamp, {'code': code, 'name': name, 'price': price, 'pct': float(pct),
                            'amount': amount, 'turnover': numeric(item.get('turnover')),
                            'open': numeric(item.get('open')),
                            'high': numeric(item.get('high')),
                            'low': numeric(item.get('low')),
                            'vwap': numeric(item.get('vwap')),
                            'ask_price': ask, 'ask_size': ask_size,
                            'upper_limit': upper,
                            'pe_ttm': _finite_opt(item.get('pe_ttm')),
                            'pb': _finite_opt(item.get('pb')),
                            'float_cap_yi': numeric(item.get('float_cap_yi')),
                            'market_cap_yi': numeric(item.get('market_cap_yi')),
                            'source_timestamp': stamp.astimezone(SHANGHAI).isoformat()}, eligible))
    rows.sort(key=lambda entry: (-entry[1]['pct'], -entry[1]['amount'], entry[1]['code']))
    partial = any('批次超时' in error or '批次失败' in error for error in errors)
    return rows, invalid, partial


def _until(now, boundary):
    return min(REFRESH_SECONDS, ceil((datetime.combine(now.date(), boundary, SHANGHAI) - now).total_seconds()))


class LiveDailyObserve:
    """Share one in-flight snapshot across dashboard tabs."""

    def __init__(self, fetch=tencent_full_snapshot, output=None):
        self._fetch = fetch
        self._output = Path(output) if output is not None else None
        self._lock = Lock()
        self._loading = False
        self._next_attempt = 0.0
        self._day = None
        self._snapshot = ([], 0, False)
        self._error = False

    def _persist_snapshot(self, day, rows):
        if self._output is None or len(rows) < 200:
            return
        try:
            asof = max(stamp for stamp, _, _ in rows).astimezone(SHANGHAI).isoformat()
            # Keep active / liquid rows (<= 1800) so review mode stays compact and fast on disk.
            by_amt = sorted(rows, key=lambda e: -(e[1].get('amount') or 0.0))
            kept = []
            seen = set()
            for _, row, qualifies in rows[:300] + by_amt[:1500]:
                c = row['code']
                if c in seen:
                    continue
                seen.add(c)
                kept.append({**row, '_eligible': bool(qualifies)})
            payload = {'day': day, 'asof': asof, 'universe_count': len(rows), 'rows': kept}
            path = self._output / SNAPSHOT_FILE
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix('.json.tmp')
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            os.replace(tmp, path)
        except OSError:
            pass

    def _load_persisted_review(self, excluded):
        if self._output is None:
            return None
        path = self._output / SNAPSHOT_FILE
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            rows = data.get('rows') if isinstance(data, dict) else None
            if not isinstance(rows, list) or not rows:
                return None
            clean = [r for r in rows if isinstance(r, dict) and r.get('code') not in excluded]
            eligible = [r for r in clean if r.get('_eligible')]
            return {'asof': data.get('asof'), 'day': data.get('day'),
                    'universe_count': data.get('universe_count') or len(clean),
                    'fresh_rows': clean, 'eligible_rows': eligible}
        except (OSError, ValueError, TypeError):
            return None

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
                self._next_attempt = monotonic() + REFRESH_SECONDS
                self._loading = False
            self._persist_snapshot(day, result[0])

    def read(self, now, trading_dates, cfg, *, include_candidates=False):
        now = now.astimezone(SHANGHAI)
        day = now.date().isoformat()
        excluded = {str(code).zfill(6) for code in cfg.get('daily_excludes', [])}
        report = dict(phase='waiting', status='等待开盘，9:30 开始盘中检测', asof=None,
                      shortlist=[], count=0, universe_count=0, eligible_count=0, invalid_rows=0,
                      source=SOURCE, scope=SCOPE, sort_rule=SORT_RULE, excluded=sorted(excluded),
                      coverage_partial=False, refresh_failed=False, next_refresh_in=REFRESH_SECONDS)
        clock = now.time()

        def _with_review(base):
            if include_candidates:
                rev = self._load_persisted_review(excluded)
                if rev:
                    base['review_snapshot'] = rev
            return base

        if not trading_dates:
            return _with_review(dict(report, phase='unavailable', status='暂时无法核验 A 股交易日历'))
        if day not in trading_dates:
            return _with_review(dict(report, phase='closed', status='今天是非交易日'))
        if clock < time(9, 30):
            return _with_review(dict(report, next_refresh_in=_until(now, time(9, 30))))
        if time(11, 30) <= clock < time(13):
            return _with_review(dict(report, phase='break', status='午间休市，13:00 恢复盘中检测',
                                     next_refresh_in=_until(now, time(13))))
        if clock >= time(15):
            return _with_review(dict(report, phase='closed', status='今日已收盘，下个交易日开盘后恢复'))
        if clock >= CLOSING_AUCTION:
            return _with_review(dict(report, phase='auction', status='收盘集合竞价，盘中榜单已暂停',
                                     next_refresh_in=_until(now, time(15))))

        tick = monotonic()
        with self._lock:
            if not self._loading and (day != self._day or tick >= self._next_attempt):
                if day != self._day:
                    self._day = day
                    self._snapshot = ([], 0, False)
                    self._error = False
                self._loading = True
                Thread(target=self._refresh, args=(day,), daemon=True, name='live-daily-observe').start()
            rows, invalid, partial = self._snapshot
            loading, error, next_attempt = self._loading, self._error, self._next_attempt

        morning = clock < time(11, 30)
        session_open = time(9, 30) if morning else time(13)
        earliest = max(datetime.combine(now.date(), session_open, SHANGHAI), now - MAX_QUOTE_AGE)
        fresh = [entry for entry in rows if earliest <= entry[0] <= now]
        retry = 3 if loading else max(1, min(REFRESH_SECONDS, int(next_attempt - tick) + 1))
        retry = min(retry, _until(now, time(11, 30) if morning else CLOSING_AUCTION))
        if not fresh:
            if loading:
                return dict(report, status='正在抓取当日盘中行情', next_refresh_in=retry)
            return dict(report, phase='unavailable',
                        status='暂未收到有效的当日盘中行情', next_refresh_in=retry)

        watched = {str(item['code']).zfill(6) for item in cfg.get('watchlist', [])}
        eligible = [row for _, row, qualifies in fresh if qualifies and row['code'] not in excluded]
        shortlist = [dict(row, rank=rank, in_watchlist=row['code'] in watched)
                     for rank, row in enumerate(eligible[:5], 1)]
        status = '盘中强势股 · 卖一有挂单' if shortlist else '当前没有符合盘口条件的上涨股票'
        if error:
            status = '行情刷新失败，显示仍在有效期内的盘中报价'
        report.update(phase='live', status=status,
                      asof=max(stamp for stamp, _, _ in fresh).astimezone(SHANGHAI).isoformat(),
                      shortlist=shortlist, count=len(shortlist), universe_count=len(fresh), eligible_count=len(eligible),
                      invalid_rows=invalid + len(rows) - len(fresh), coverage_partial=partial, refresh_failed=error,
                      next_refresh_in=retry)
        if include_candidates:
            report['eligible_rows'] = eligible
            report['fresh_rows'] = [row for _, row, _ in fresh if row['code'] not in excluded]
        return report
