"""Pre-market checklist: unchanged sellable confirmation, 9:25 gap filter, corporate events."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from quote_health import parse_provider_time
from sell_execution import current_sell_inventory, latest_fill_times
import strategy_runtime as storage

CN = ZoneInfo('Asia/Shanghai')


def _clock(now=None):
    value = now or datetime.now(CN)
    return value.replace(tzinfo=CN) if value.tzinfo is None else value.astimezone(CN)


def unchanged_holdings_for_sellable(cfg, book, *, now=None):
    """Return held positions eligible for explicit same-day full-sellable confirmation.

    Only positions without same-day buys, without open same-day T cycles, and without
    already-verified same-day sellability are offered. Never auto-confirms without user click.
    """
    clock = _clock(now)
    today = clock.date().isoformat()
    reconciled = cfg.get('reconciled_trades') or []
    last_fills = latest_fill_times(reconciled)
    same_day_buys = {
        str(row.get('code', '')).zfill(6)
        for row in reconciled
        if isinstance(row, dict) and row.get('side') == 'buy' and row.get('date') == today
    }
    same_day_t = {
        str(cycle.get('code', '')).zfill(6)
        for cycle in (book or {}).get('cycles', [])
        if isinstance(cycle, dict) and cycle.get('date') == today
    }
    plans = cfg.get('trade_plans') or {}
    availability = (book or {}).get('availability') or {}
    eligible = []
    for position in cfg.get('positions', []):
        qty = int(position.get('quantity', 0) or 0)
        if qty <= 0 or position.get('type') not in ('stock', 'etf'):
            continue
        code = str(position['code']).zfill(6)
        plan = plans.get(code) or {}
        if code in same_day_buys or code in same_day_t or plan.get('buy_date') == today:
            continue
        if current_sell_inventory(position, availability.get(code, {}), clock, last_fill=last_fills.get(code)):
            continue
        eligible.append({
            'code': code,
            'name': position.get('name', code),
            'type': position.get('type', 'stock'),
            'quantity': qty,
            'proposed_available': qty,
        })
    return eligible


def confirm_unchanged_sellable(output, cfg, codes, *, now=None):
    """Explicitly record user-confirmed full sellability for unchanged legacy holdings."""
    import t_runtime

    clock = _clock(now)
    today = clock.date().isoformat()
    requested = {str(code).zfill(6) for code in (codes or [])}
    if not requested:
        raise ValueError('请选择至少一只待确认的老持仓')
    with storage.locked(output):
        book = t_runtime.ledger(output, cfg, now=clock)
        candidates = {row['code']: row for row in unchanged_holdings_for_sellable(cfg, book, now=clock)}
        invalid = sorted(requested - candidates.keys())
        if invalid:
            raise ValueError('以下标的当日有变动或已确认可卖，需手工核对：' + ','.join(invalid))
        raw = storage.read(Path(output) / 't_ledger.json', {'availability': {}, 'cycles': []})
        availability = raw.setdefault('availability', {})
        confirmed = []
        for code in sorted(requested):
            row = candidates[code]
            availability[code] = {
                'date': today,
                'available_quantity': row['quantity'],
                'base_quantity': row['quantity'],
                'confirmed_at': clock.isoformat(),
                'name': row['name'],
                'source': 'premarket_confirm',
            }
            confirmed.append(row)
        t_runtime._save(output, raw)
    return {
        'ok': True,
        'confirmed': confirmed,
        'message': f'已人工确认 {len(confirmed)} 只昨日无变动老仓今日全部可卖（如遇停牌或质押请以券商为准）。',
    }


def preopen_gap_check(cfg, quotes, *, now=None):
    """Detect V1 plans already invalidated by a 9:25+ open above Ecap."""
    clock = _clock(now)
    today = clock.date().isoformat()
    if clock.time() < time(9, 25):
        return []
    quote_map = {str(q.get('code', '')).zfill(6): q for q in (quotes or []) if isinstance(q, dict)}
    watch_names = {str(w.get('code', '')).zfill(6): w.get('name', '') for w in cfg.get('watchlist', []) if isinstance(w, dict)}
    cancelled = []
    for raw_code, plan in (cfg.get('trade_plans') or {}).items():
        if not isinstance(plan, dict) or plan.get('setup_verified') is not True:
            continue
        valid_on = plan.get('valid_on')
        if valid_on and valid_on != today:
            continue
        code = str(raw_code).zfill(6)
        quote = quote_map.get(code) or {}
        try:
            ecap = float(plan.get('entry_price'))
            opened = float(quote.get('open', quote.get('open_price')))
        except (TypeError, ValueError):
            continue
        if ecap > 0 and opened > ecap:
            cancelled.append({
                'code': code,
                'name': quote.get('name') or watch_names.get(code) or code,
                'open': round(opened, 4),
                'entry_price': round(ecap, 4),
                'gap_pct': round((opened / ecap - 1) * 100, 2),
                'reason': f'开盘价 {opened:.3f} 高于允许最高成交价 {ecap:.3f}，当日原 V1 计划作废',
            })
    return sorted(cancelled, key=lambda item: item['code'])


def _default_event_fetcher(codes, today_str):
    """Best-effort akshare lookup for suspensions and upcoming dividends/ex-rights."""
    import akshare as ak

    events = []
    code_set = {str(c).zfill(6) for c in codes}
    if not code_set:
        return events
    try:
        frame = ak.news_trade_notify_suspend_baidu(date=today_str.replace('-', ''))
        if frame is not None and not frame.empty:
            for _, row in frame.iterrows():
                code = str(row.get('股票代码', '')).zfill(6)
                if code in code_set:
                    events.append({
                        'code': code,
                        'kind': '停复牌提示',
                        'detail': f"{row.get('停牌原因') or '停复牌公告'}（停牌时间：{row.get('停牌时间') or today_str}）",
                    })
    except Exception:
        pass
    try:
        frame = ak.news_trade_notify_dividend_baidu(date=today_str.replace('-', ''))
        if frame is not None and not frame.empty:
            for _, row in frame.iterrows():
                code = str(row.get('股票代码', '')).zfill(6)
                if code in code_set:
                    events.append({
                        'code': code,
                        'kind': '分红除权提示',
                        'detail': f"除权日 {row.get('除权日') or today_str} · {row.get('分红') or '请核对除权除息公告'}",
                    })
    except Exception:
        pass
    return events


def scan_corporate_events(codes, *, now=None, fetcher=None, cache_dir=None):
    """Scan suspension/dividend events with daily local cache and graceful offline fallback."""
    clock = _clock(now)
    today = clock.date().isoformat()
    normalized = sorted({str(c).zfill(6) for c in (codes or []) if str(c).strip()})
    if not normalized:
        return []
    cache_path = Path(cache_dir) / 'premarket_events.json' if cache_dir else None
    if cache_path and fetcher is None:
        cached = storage.read(cache_path, {})
        if cached.get('date') == today and cached.get('codes') == normalized:
            return cached.get('events', [])
    fn = fetcher or _default_event_fetcher
    try:
        events = [row for row in (fn(normalized, today) or []) if isinstance(row, dict)]
    except Exception:
        events = []
    if cache_path and fetcher is None:
        try:
            storage.write(cache_path, {'date': today, 'codes': normalized, 'events': events, 'fetched_at': clock.isoformat()})
        except OSError:
            pass
    return events


def build_premarket_check(output, cfg, state, book, *, now=None, fetcher=None):
    clock = _clock(now)
    unchanged = unchanged_holdings_for_sellable(cfg, book, now=clock)
    gap_cancelled = preopen_gap_check(cfg, (state or {}).get('quotes') or [], now=clock)
    watch_codes = [str(p.get('code', '')).zfill(6) for p in cfg.get('positions', []) if int(p.get('quantity', 0) or 0) > 0]
    watch_codes.extend(str(code).zfill(6) for code, plan in (cfg.get('trade_plans') or {}).items()
                       if isinstance(plan, dict) and plan.get('setup_verified') is True)
    corporate_events = scan_corporate_events(watch_codes, now=clock, fetcher=fetcher, cache_dir=output)
    return {
        'asof': clock.isoformat(),
        'unchanged_holdings': unchanged,
        'gap_cancelled': gap_cancelled,
        'corporate_events': corporate_events,
    }
