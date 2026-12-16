"""Unified WeChat bot file-queue dispatcher for Hengshi trading alerts.

Reuses the existing local `output/wechat_notification_queue/*.json` convention
introduced by `maxim_notifications.queue_desktop_notification`. Delivery needs
an external receiver that supports the emitted categories; queue availability
and enqueue success do not confirm WeChat delivery. No third-party secrets are
stored here.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, time, timedelta
import fcntl
import json
import logging
import os
from pathlib import Path
import secrets
from zoneinfo import ZoneInfo

from maxim_notifications import notification_event_id, queue_desktop_notification
from quote_health import parse_provider_time

CN = ZoneInfo('Asia/Shanghai')
QUEUE_DIRNAME = 'wechat_notification_queue'
SENT_LOG_FILE = 'wechat_queue_sent.json'
HISTORY_LOG_FILE = 'wechat_queue_log.json'
HEALTH_ALERT_FILE = 'wechat_health_alerts.json'
HEALTH_COOLDOWN_SECONDS = 15 * 60
_LOGGER = logging.getLogger(__name__)

# Backward-compatible defaults when `config.json` has no explicit `wechat_preferences`.
DEFAULT_WECHAT_PREFS = {
    'priority_only': False,
    'include_maxims': True,
    'include_hot_sectors': True,
    'include_market_activity': True,
    'health_desktop_alert': False,
    'keepalive_reminders': False,
}

# Recommended low-noise profile for personal WeChat iLink bots.
RECOMMENDED_WECHAT_PREFS = {
    'priority_only': True,
    'include_maxims': False,
    'include_hot_sectors': False,
    'include_market_activity': False,
    'health_desktop_alert': True,
    'keepalive_reminders': True,
}


def normalize_wechat_preferences(raw=None) -> dict:
    src = raw if isinstance(raw, dict) else {}
    def _flag(key):
        val = src.get(key, DEFAULT_WECHAT_PREFS[key])
        if isinstance(val, bool):
            return val
        return str(val).lower() not in ('0', 'false', 'off', 'no')
    priority_only = _flag('priority_only')
    if priority_only and 'include_maxims' not in src and 'include_hot_sectors' not in src and 'include_market_activity' not in src:
        return {
            'priority_only': True,
            'include_maxims': False,
            'include_hot_sectors': False,
            'include_market_activity': False,
            'health_desktop_alert': _flag('health_desktop_alert'),
            'keepalive_reminders': _flag('keepalive_reminders'),
        }
    return {
        'priority_only': priority_only,
        'include_maxims': _flag('include_maxims'),
        'include_hot_sectors': _flag('include_hot_sectors'),
        'include_market_activity': _flag('include_market_activity'),
        'health_desktop_alert': _flag('health_desktop_alert'),
        'keepalive_reminders': _flag('keepalive_reminders'),
    }


def wechat_preferences(cfg=None) -> dict:
    raw = (cfg or {}).get('wechat_preferences') if isinstance(cfg, dict) else None
    return normalize_wechat_preferences(raw)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + secrets.token_hex(4) + '.tmp')
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def queue_ready(output) -> bool:
    return (Path(output) / QUEUE_DIRNAME).is_dir()


@contextmanager
def _notice_lock(output):
    Path(output).mkdir(parents=True, exist_ok=True)
    with (Path(output) / '.wechat-producer.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _sent_days(output):
    state = _read_json(Path(output) / SENT_LOG_FILE, {})
    if not isinstance(state, dict):
        return {}
    stored_days = state.get('days')
    days = {day: keys for day, keys in stored_days.items() if isinstance(keys, list)} if isinstance(stored_days, dict) else {}
    # Import the previous single-day format.
    if isinstance(state.get('date'), str) and isinstance(state.get('keys'), list):
        days.setdefault(state['date'], state['keys'])
    return days


def _already_sent(output, day_str, dedup_key):
    return dedup_key in _sent_days(output).get(day_str, ())


def _mark_sent(output, day_str, dedup_key):
    # All updates, including publication and receipt, are serialized by _notice_lock.
    days = _sent_days(output)
    keys = days.setdefault(day_str, [])
    if dedup_key not in keys:
        keys.append(dedup_key)
    recent = sorted(days)[-2:]
    latest = recent[-1]
    _write_json(Path(output) / SENT_LOG_FILE, {
        'date': latest, 'keys': days[latest], 'days': {day: days[day] for day in recent},
    })


def send_desktop_once(output, day, key, sender, title, subtitle, body, *, sound=False):
    with _notice_lock(output):
        if _already_sent(output, day, key):
            return False
        submitted = sender(title, subtitle, body, sound=sound)
        if submitted is not False:
            _mark_sent(output, day, key)
        return submitted


def _record_log(output, category, title, subtitle, now, event_id):
    path = Path(output) / HISTORY_LOG_FILE
    rows = _read_json(path, [])
    if not isinstance(rows, list):
        rows = []
    rows.append({
        'at': now.isoformat(timespec='seconds'),
        'category': category,
        'title': title,
        'subtitle': subtitle,
        'event_id': event_id,
    })
    _write_json(path, rows[-30:])


def enqueue_wechat_notice(output, category, title, subtitle, body, *, dedup_key=None, event_id=None,
                          expires_at=None, now=None):
    """Push one structured alert into `wechat_notification_queue` with optional daily dedup."""
    out = Path(output)
    if not queue_ready(out):
        return False
    clock = (now or datetime.now(CN)).astimezone(CN)
    day_str = clock.date().isoformat()
    with _notice_lock(out):
        if dedup_key and _already_sent(out, day_str, dedup_key):
            return False
        if event_id is None:
            event_id = (notification_event_id(category, day_str, dedup_key) if dedup_key
                        else f'{category}:{secrets.token_hex(16)}')
        published = queue_desktop_notification(out, category, title, subtitle, body,
                                               event_id=event_id, expires_at=expires_at, now=clock)
        if not published:
            return False
        try:
            if dedup_key:
                _mark_sent(out, day_str, dedup_key)
            _record_log(out, category, title, subtitle, clock, event_id)
        except OSError:
            _LOGGER.exception('WeChat event published but producer receipt could not be saved (%s)', category)
        return True


def format_trade_alert(row):
    """Format a live intraday alert dict into (category, title, subtitle, body) for WeChat."""
    trigger = str(row.get('trigger') or '')
    cat_raw = str(row.get('category') or '')
    code = str(row.get('code') or '')
    name = str(row.get('name') or code or '全账户')
    kind = str(row.get('kind') or row.get('title') or '交易提醒')

    if trigger in ('stop', 'breakdown') or code == 'PORT':
        category = 'trade-stop'
        tag = '【高危止损/风控】'
    elif trigger in ('trailing_ema10', 'trailing_ema20', 'trailing_atr', 'trailing_ma10'):
        category = 'trade-trailing'
        tag = '【V2 残仓跟踪止盈】'
    elif trigger == 'breakeven_raise':
        category = 'trade-breakeven'
        tag = '【V2 浮盈止损上移】'
    elif trigger in ('take_profit_1', 'take_profit_2'):
        category = 'trade-tp'
        tag = '【分批止盈复核】'
    elif trigger in ('near_stop', 'near_tp1'):
        category = 'trade-near'
        tag = '【关键位临近预警】'
    elif cat_raw == 't':
        category = 'trade-t'
        tag = '【做 T 提醒】'
    elif cat_raw == 'add':
        category = 'trade-entry'
        tag = '【买入条件复核】'
    else:
        category = 'trade-alert'
        tag = '【盘中提醒】'

    title = f'衡势 · {tag} {name}'
    subtitle = f'{code} · {kind}' if code and code != 'PORT' else f'全账户 · {kind}'
    lines = []
    px = row.get('price')
    lv = row.get('level')
    if px is not None or lv is not None:
        lines.append(f'现价/回撤：{px if px is not None else "—"} ｜ 阈值参考：{lv if lv is not None else "—"}')
    qty = row.get('executable_shares') or row.get('shares')
    if qty and row.get('side') in ('buy', 'sell') and not row.get('sell_execution_blocker'):
        side_cn = '买入' if row['side'] == 'buy' else '卖出'
        lines.append(f'本轮核验{side_cn}上限：{qty} 股/份')
    if row.get('reason'):
        lines.append(str(row['reason']))
    if row.get('sell_execution_blocker'):
        lines.append(f'执行约束：{row["sell_execution_blocker"]}')
    lines.append('注：仅本机规则提醒，非自动委托，请在券商端核对实时盘口与可卖数量。')
    return category, title, subtitle, '\n'.join(lines)


def dispatch_trade_alert(output, row, *, now=None):
    """Queue a single live trading alert for WeChat bot pickup."""
    if not output or row.get('test'):
        return False
    category, title, subtitle, body = format_trade_alert(row)
    clock = (now or datetime.now(CN)).astimezone(CN)
    ident = row.get('id')
    round_number = row.get('delivery_round')
    if ident and type(round_number) is int and round_number > 0:
        expires = parse_provider_time(row.get('expires_at'))
        if expires is None:
            source = parse_provider_time(row.get('quote_at')) or clock
            session_end = datetime.combine(clock.date(), time(11, 30) if clock.hour < 12 else time(15), CN)
            expires = min(source + timedelta(seconds=90), session_end)
        dedup = f'live-trade:{ident}:{round_number}'
        published = enqueue_wechat_notice(output, category, title, subtitle, body, dedup_key=dedup,
                                          expires_at=expires.isoformat(), now=clock)
        return published or _already_sent(output, clock.date().isoformat(), dedup)
    event_round = parse_provider_time(row.get('at')) or clock
    event_id = notification_event_id(category, ident, event_round.astimezone(CN).isoformat(timespec='seconds')) if ident else None
    return enqueue_wechat_notice(output, category, title, subtitle, body, event_id=event_id,
                                 expires_at=row.get('expires_at'), now=clock)


def _verified_auction_rows(output, clock):
    context = _read_json(Path(output) / 'market_context.json', {})
    if not isinstance(context, dict) or context.get('mode') != 'live':
        return []
    generated = parse_provider_time(context.get('generated_at'))
    if not generated or generated.astimezone(CN).date() != clock.date() or generated > clock:
        return []
    auction = context.get('auction')
    rows = auction.get('rows') if isinstance(auction, dict) else None
    rows = rows if isinstance(rows, list) else []
    verified = []
    for row in rows:
        if not isinstance(row, dict) or row.get('usable') is not True:
            continue
        source = parse_provider_time(row.get('source_time'))
        if source is None:
            continue
        source = source.astimezone(CN)
        if (source.date() == clock.date() and time(9, 15) <= source.time() < time(9, 30)
                and 0 <= (clock - source).total_seconds() <= 300):
            verified.append(row)
    return verified


def _submit_timed_notice(out, category, title, subtitle, body, dedup, expires_at, clock, send_desktop, sound):
    day_str = clock.date().isoformat()
    desktop_key = f'desktop:{dedup}'
    published = enqueue_wechat_notice(out, category, title, subtitle, body, dedup_key=dedup,
                                     expires_at=expires_at.isoformat(), now=clock)
    submitted = False
    if send_desktop:
        submitted = send_desktop_once(out, day_str, desktop_key, send_desktop, title, subtitle, body, sound=sound)
    return published or submitted is True


def dispatch_timed_reminders(output, cfg, state, book, *, now=None, send_desktop=None):
    """Send daily-unique 09:25 pre-open gap alerts and 14:40 closeout decision checklist."""
    from action_center import build_actions, preopen_gap_alerts
    out = Path(output)
    clock = (now or datetime.now(CN)).astimezone(CN)
    if clock.weekday() >= 5 or state.get('mode') != 'live' or state.get('calendar_ok') is not True:
        return 0
    sent = 0
    day_str = clock.date().isoformat()
    sound = (cfg.get('execution_preferences') or {}).get('native_sound') is True

    # 1) 09:25-09:30 pre-open auction gap risk alerts
    if time(9, 25) <= clock.time() < time(9, 30):
        auction_rows = _verified_auction_rows(out, clock)
        expires_at = clock.replace(hour=9, minute=30, second=0, microsecond=0)
        for item in preopen_gap_alerts(cfg, auction_rows, now=clock):
            dedup = f"preopen_gap|{day_str}|{item['code']}|{item['trigger']}"
            title = f"衡势 · 【09:25 竞价预案】{item['name']}"
            subtitle = f"{item['code']} · {item['title']}"
            body = f"竞价参考 {item['price']:.3f} ｜ 固定止损 {item['level']:.3f}\n{item['reason']}"
            sent += _submit_timed_notice(out, 'trade-preopen', title, subtitle, body, dedup,
                                         expires_at, clock, send_desktop, sound)

    # 2) 14:40-14:55 closeout decision checklist summary (once per day)
    if time(14, 40) <= clock.time() < time(14, 55):
        dedup = f'closeout_summary|{day_str}'
        need_wechat = queue_ready(out) and not _already_sent(out, day_str, dedup)
        need_desktop = bool(send_desktop) and not _already_sent(out, day_str, f'desktop:{dedup}')
        if need_wechat or need_desktop:
            actions = build_actions(cfg, state, book or {}, now=clock, output=out)
            items = actions.get('closeout_checklist') or []
            if items:
                title = f'衡势 · 【14:40 尾盘决策清单】（{len(items)}项待核）'
                subtitle = f'{clock:%H:%M} · 收盘前 14:57 集合竞价核对'
                body = '\n'.join(f"• {it.get('name') or it.get('code')}｜{it.get('kind')}：{it.get('detail')}" for it in items[:8])
                body += '\n注：请在 14:57 前于券商确认，尾盘未接回做 T 可留现金不强迫追价。'
                expires_at = clock.replace(hour=14, minute=57, second=0, microsecond=0)
                sent += _submit_timed_notice(out, 'trade-closeout', title, subtitle, body, dedup,
                                             expires_at, clock, send_desktop, sound)
    return sent


def check_wechat_channel_health(output, cfg, *, now=None, cal_ok=True, delivery=None, send_desktop=None):
    """Send Mac desktop alerts when personal WeChat bot fails (ret=-2) or before open for keepalive."""
    from wechat_delivery_status import channel_health, delivery_status

    if send_desktop is None:
        return 0
    out = Path(output)
    clock = (now or datetime.now(CN)).astimezone(CN)
    if clock.weekday() >= 5 or not cal_ok:
        return 0

    prefs = wechat_preferences(cfg)
    sound = ((cfg or {}).get('execution_preferences') or {}).get('native_sound') is True
    day_str = clock.date().isoformat()
    sent = 0

    # 1) Pre-open keepalive reminders: 09:20-09:25 and 12:55-13:00
    if prefs.get('keepalive_reminders'):
        t = clock.time()
        slot = None
        if time(9, 20) <= t < time(9, 25):
            slot = ('am', '09:20 上午开盘前')
        elif time(12, 55) <= t < time(13, 0):
            slot = ('pm', '12:55 下午开盘前')
        if slot is not None:
            key = f'wechat_keepalive|{day_str}|{slot[0]}'
            ok = send_desktop_once(
                out, day_str, key, send_desktop, '衡势 · 【微信机器人开盘前续命】',
                f'{slot[1]} · 刷新会话凭证',
                '请顺手在微信里给机器人发个“1”刷新 context_token，避免盘中止损提醒报 ret=-2 拒收。', sound=sound,
            )
            if ok is not False:
                sent += 1

    # 2) Live session ret=-2 / consecutive failure desktop alert (15-min cooldown)
    if prefs.get('health_desktop_alert'):
        t = clock.time()
        in_watch = (time(9, 20) <= t <= time(11, 35)) or (time(12, 55) <= t <= time(15, 5))
        if in_watch:
            deliv = delivery if delivery is not None else delivery_status(now=clock)
            health = channel_health(deliv)
            if health.get('needs_keepalive'):
                with _notice_lock(out):
                    state_path = out / HEALTH_ALERT_FILE
                    st = _read_json(state_path, {})
                    last_at = None
                    if isinstance(st, dict) and st.get('date') == day_str and st.get('last_alert_at'):
                        try:
                            last_at = datetime.fromisoformat(str(st['last_alert_at'])).astimezone(CN)
                        except ValueError:
                            last_at = None
                    cooldown_ok = last_at is None or (clock - last_at).total_seconds() >= HEALTH_COOLDOWN_SECONDS
                    if cooldown_ok:
                        n = health.get('consecutive_failures', 1)
                        urgent = health.get('failed_urgent_count', 0)
                        sub = f'连续 {n} 条拒收/过期' + (f'（含 {urgent} 条高危止损）' if urgent else '（ret=-2）')
                        ok = send_desktop(
                            '衡势 · 【微信推送失效预警】',
                            sub,
                            '个人微信机器人会话已过期（ret=-2），盘中提醒可能无法送达手机！请立刻在微信里给机器人发个“1”恢复。',
                            sound=True,
                        )
                        if ok is not False:
                            _write_json(state_path, {
                                'date': day_str,
                                'last_alert_at': clock.isoformat(timespec='seconds'),
                                'last_failed_at': health.get('last_failed_at'),
                            })
                            sent += 1
    return sent


def queue_status(output):
    out = Path(output)
    qdir = out / QUEUE_DIRNAME
    ready = qdir.is_dir()
    pending = len([p for p in qdir.glob('*.json') if p.is_file()]) if ready else 0
    recent = _read_json(out / HISTORY_LOG_FILE, [])
    if not isinstance(recent, list):
        recent = []
    today = datetime.now(CN).date().isoformat()
    today_count = sum(1 for r in recent if isinstance(r, dict) and str(r.get('at', ''))[:10] == today)
    return {
        'ready': ready,
        'queue_dir': str(qdir),
        'pending_count': pending,
        'today_enqueued': today_count,
        'recent': recent[-10:][::-1],
        'channels': [
            '固定止损 / 账户回撤高危',
            'V2 1.2R 浮盈保本上移',
            'V2 TP1 残仓 EMA10/EMA20 尾盘跟踪',
            '第一/第二止盈 & 临近止损/止盈预警',
            '做 T 高抛 / 接回 / 尾盘留现金收尾',
            '09:25 竞价跳空止损预案 & 14:40 尾盘清单',
            '热门板块大资金流入 & 持仓板块净流出预警',
            '美股 VIX ≥ 28 / 30 / 35 恐慌脉冲预警',
            '开盘减仓 / 大A祖训 / 两市放量异动',
        ],
    }
