"""Unified WeChat bot file-queue dispatcher for Hengshi trading alerts.

Reuses the existing local `output/wechat_notification_queue/*.json` convention
introduced by `maxim_notifications.queue_desktop_notification`. Delivery needs
an external receiver that supports the emitted categories; queue availability
and enqueue success do not confirm WeChat delivery. No third-party secrets are
stored here.
"""
from __future__ import annotations

from datetime import datetime, time
import json
import os
from pathlib import Path
import secrets
from zoneinfo import ZoneInfo

from maxim_notifications import queue_desktop_notification

CN = ZoneInfo('Asia/Shanghai')
QUEUE_DIRNAME = 'wechat_notification_queue'
SENT_LOG_FILE = 'wechat_queue_sent.json'
HISTORY_LOG_FILE = 'wechat_queue_log.json'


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


def _already_sent(output, day_str, dedup_key) -> bool:
    state = _read_json(Path(output) / SENT_LOG_FILE, {'date': day_str, 'keys': []})
    if not isinstance(state, dict) or state.get('date') != day_str:
        return False
    return dedup_key in (state.get('keys') or [])


def _mark_sent(output, day_str, dedup_key):
    path = Path(output) / SENT_LOG_FILE
    state = _read_json(path, {'date': day_str, 'keys': []})
    keys = list(state.get('keys') or []) if isinstance(state, dict) and state.get('date') == day_str else []
    if dedup_key not in keys:
        keys.append(dedup_key)
    _write_json(path, {'date': day_str, 'keys': keys[-200:]})


def _record_log(output, category, title, subtitle, now):
    path = Path(output) / HISTORY_LOG_FILE
    rows = _read_json(path, [])
    if not isinstance(rows, list):
        rows = []
    rows.append({
        'at': now.isoformat(timespec='seconds'),
        'category': category,
        'title': title,
        'subtitle': subtitle,
    })
    _write_json(path, rows[-30:])


def enqueue_wechat_notice(output, category, title, subtitle, body, *, dedup_key=None, now=None):
    """Push one structured alert into `wechat_notification_queue` with optional daily dedup."""
    out = Path(output)
    if not queue_ready(out):
        return False
    clock = (now or datetime.now(CN)).astimezone(CN)
    day_str = clock.date().isoformat()
    if dedup_key and _already_sent(out, day_str, dedup_key):
        return False
    queue_desktop_notification(out, category, title, subtitle, body)
    if dedup_key:
        _mark_sent(out, day_str, dedup_key)
    _record_log(out, category, title, subtitle, clock)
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
        tag = '【V2 浮盈保本上移】'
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
    return enqueue_wechat_notice(output, category, title, subtitle, body, now=now)


def dispatch_timed_reminders(output, cfg, state, book, *, now=None, send_desktop=None):
    """Send daily-unique 09:25 pre-open gap alerts and 14:40 closeout decision checklist."""
    from action_center import build_actions, preopen_gap_alerts
    out = Path(output)
    clock = (now or datetime.now(CN)).astimezone(CN)
    if clock.weekday() >= 5:
        return 0
    sent = 0
    day_str = clock.date().isoformat()
    sound = (cfg.get('execution_preferences') or {}).get('native_sound') is True

    # 1) 09:25-09:30 pre-open auction gap risk alerts
    if time(9, 25) <= clock.time() < time(9, 30):
        mc = _read_json(out / 'market_context.json', {})
        auction_rows = ((mc.get('auction') or {}).get('rows') or []) if isinstance(mc, dict) else []
        for item in preopen_gap_alerts(cfg, auction_rows, now=clock):
            dedup = f"preopen_gap|{day_str}|{item['code']}|{item['trigger']}"
            if _already_sent(out, day_str, dedup):
                continue
            title = f"衡势 · 【09:25 竞价预案】{item['name']}"
            subtitle = f"{item['code']} · {item['title']}"
            body = f"竞价参考 {item['price']:.3f} ｜ 固定止损 {item['level']:.3f}\n{item['reason']}"
            if send_desktop:
                send_desktop(title, subtitle, body, sound=sound)
            enqueue_wechat_notice(out, 'trade-preopen', title, subtitle, body, dedup_key=dedup, now=clock)
            if not queue_ready(out):
                _mark_sent(out, day_str, dedup)
            sent += 1

    # 2) 14:40-14:55 closeout decision checklist summary (once per day)
    if (time(14, 40) <= clock.time() < time(14, 55)
            and state.get('mode') == 'live' and state.get('calendar_ok') is True):
        dedup = f'closeout_summary|{day_str}'
        if not _already_sent(out, day_str, dedup):
            actions = build_actions(cfg, state, book or {}, now=clock, output=out)
            items = actions.get('closeout_checklist') or []
            if items:
                title = f'衡势 · 【14:40 尾盘决策清单】（{len(items)}项待核）'
                subtitle = f'{clock:%H:%M} · 收盘前 14:57 集合竞价核对'
                body = '\n'.join(f"• {it.get('name') or it.get('code')}｜{it.get('kind')}：{it.get('detail')}" for it in items[:8])
                body += '\n注：请在 14:57 前于券商确认，尾盘未接回做 T 可留现金不强迫追价。'
                if send_desktop:
                    send_desktop(title, subtitle, body, sound=sound)
                enqueue_wechat_notice(out, 'trade-closeout', title, subtitle, body, dedup_key=dedup, now=clock)
                if not queue_ready(out):
                    _mark_sent(out, day_str, dedup)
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
            '开盘减仓 / 大A祖训 / 两市放量异动',
        ],
    }
