"""Desktop notifications driven by the background dashboard service."""
from contextlib import closing
from datetime import datetime, time
from functools import partial
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
from tempfile import NamedTemporaryFile
from threading import Event, Thread
from uuid import uuid4

from app import load_config
from market_maxims import SHANGHAI
from opening_reduction_runtime import check_opening_reduction
from quote_health import parse_provider_time
from strategy_runtime import calendar_dates


INTERVAL = 15
_LOGGER = logging.getLogger(__name__)
_SCRIPT = '''on run argv
    if (item 4 of argv) is "sound" then
        display notification (item 1 of argv) with title (item 2 of argv) subtitle (item 3 of argv) sound name "Glass"
    else
        display notification (item 1 of argv) with title (item 2 of argv) subtitle (item 3 of argv)
    end if
end run'''


def submit_desktop_notification(title, subtitle, body, *, sound=False):
    """True if submitted, False if rejected, None if delivery is uncertain."""
    if platform.system() != 'Darwin':
        return False
    try:
        subprocess.run(['/usr/bin/osascript', '-e', _SCRIPT, body, title, subtitle, 'sound' if sound else 'silent'],
                       check=True, timeout=8, capture_output=True)
        return True
    except subprocess.TimeoutExpired:
        _LOGGER.warning('Desktop notification submission timed out: %s', title)
        return None
    except (OSError, subprocess.CalledProcessError) as exc:
        _LOGGER.warning('Desktop notification submission failed: %s (%s)', title, type(exc).__name__)
        return False


def notification_event_id(category, *identity):
    """Give a logical notice the same identifier across producer retries."""
    fields = json.dumps(identity, ensure_ascii=False, separators=(',', ':'))
    return f'{category}:{sha256(fields.encode()).hexdigest()[:32]}'


def queue_desktop_notification(output, category, title, subtitle, body, *, event_id=None, expires_at=None, now=None):
    """Atomically publish one complete event and acknowledge successful publication."""
    queue = Path(output) / 'wechat_notification_queue'
    if not queue.is_dir():
        return False
    clock = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    event = dict(category=category, title=title, subtitle=subtitle, body=body,
                 submitted_at=clock.isoformat())
    if event_id is not None:
        event['event_id'] = event_id
    if expires_at is not None:
        deadline = parse_provider_time(expires_at)
        if deadline is None or deadline <= clock:
            return False
        event['expires_at'] = deadline.isoformat()
    temporary = None
    try:
        # Publish one complete file at a time. The receiver watches the queue.
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=queue.parent,
                                prefix='.wechat-notice-', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(event, stream, ensure_ascii=False)
        os.replace(temporary, queue / f'{uuid4().hex}.json')
        return True
    except OSError:
        _LOGGER.warning('Could not queue submitted desktop notification (%s)', category)
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                _LOGGER.warning('Could not clean up desktop notification staging file')


def _queue_match(output, category, title, subtitle, body, match):
    clock = datetime.now(SHANGHAI)
    event_id = None
    if match.get('subject') and match.get('id') is not None:
        event_id = notification_event_id(category, clock.date().isoformat(), match['subject'], match['id'])
    return queue_desktop_notification(output, category, title, subtitle, body, event_id=event_id,
                                     expires_at=match.get('expires_at'), now=clock)


def send_desktop(match, *, sound=False, queue_output=None, queue_category='market-maxims'):
    title = f"衡势 · 大A祖训 · {match['label']}"
    subtitle = f"{match['scope']} · {match['moment']}"
    action = match.get('action')
    body = f"怎么办：{action}\n{match['evidence']}" if action else match['evidence']
    submitted = submit_desktop_notification(title, subtitle, body, sound=sound)
    if submitted is True and queue_output is not None:
        _queue_match(queue_output, queue_category, title, subtitle, body, match)
    return submitted


def _send_opening_reduction(match, *, sound=False, queue_output=None):
    from opening_reduction_desktop import send_reduction_notice

    submitted = send_reduction_notice(match, sound=sound)
    if submitted is False:
        return send_desktop({**match, 'label': '开盘减仓 · ' + match['label'],
                             'evidence': match['evidence'] + '\n详情 ' + match['url']},
                            sound=sound, queue_output=queue_output, queue_category='opening-reduction')
    if submitted is True and queue_output is not None:
        title = f"衡势 · 开盘减仓 · {match['label']}"
        subtitle = f"{match['scope']} · {match['moment']}"
        action = match.get('action')
        body = f"怎么办：{action}\n{match['evidence']}" if action else match['evidence']
        _queue_match(queue_output, 'opening-reduction', title, subtitle, body, match)
    return submitted


def notification_phase(now, trading_dates):
    now = now.astimezone(SHANGHAI)
    if now.weekday() >= 5 or now.date().isoformat() not in trading_dates:
        return None
    clock = now.time()
    if time(9, 30) <= clock < time(11, 30) or time(13) <= clock < time(15):
        return 'intraday'
    if time(15, 5) <= clock < time(16):
        return 'closing'
    return None


def notify_matches(path, report, *, sound=False, send=send_desktop):
    """Claim each day/subject/rule before sending, across refreshes and restarts."""
    if report['status'] != 'triggered' or not report['matches']:
        return 0
    matches = report['matches']
    if report['phase'] == '收盘':
        # The final 15:00 print can still complete the tail-rally rule.
        matches = [match for match in matches if match['moment'] in ('收盘', '持仓') or match['id'] == 6]
    if not matches:
        return 0

    submitted = 0
    with closing(sqlite3.connect(path)) as db:
        with db:
            db.execute('''CREATE TABLE IF NOT EXISTS desktop_notifications (
                trading_day TEXT NOT NULL, subject TEXT NOT NULL, rule_id INTEGER NOT NULL,
                PRIMARY KEY (trading_day, subject, rule_id))''')
        for match in matches:
            key = (report['date'], match['subject'], match['id'])
            with db:
                claimed = db.execute('''INSERT INTO desktop_notifications VALUES (?, ?, ?)
                    ON CONFLICT DO NOTHING''', key).rowcount
            if not claimed:
                continue
            result = send(match, sound=sound)
            if result is True:
                submitted += 1
            else:
                if result is False:
                    with db:
                        db.execute('''DELETE FROM desktop_notifications
                            WHERE trading_day = ? AND subject = ? AND rule_id = ?''', key)
                # Retry definite failures on the next poll and avoid repeating
                # an uncertain submission after the OS may have displayed it.
                break
    return submitted


def notification_tick(folder, maxims, now, *, send=None, send_reduction=_send_opening_reduction):
    """Evaluate and submit without a browser session on verified trading days."""
    folder = Path(folder)
    output = folder / 'output'
    now = now.astimezone(SHANGHAI)
    dates = calendar_dates(output, now)
    phase = notification_phase(now, dates)
    if phase is None:
        return 0
    cfg = load_config(folder / 'config.json')
    sound = (cfg.get('execution_preferences') or {}).get('native_sound') is True
    submitted = 0
    if phase == 'intraday':
        try:
            notice = check_opening_reduction(output, cfg, now)
            if notice:
                reduction_report = {'date': now.date().isoformat(), 'phase': '盘中',
                                    'status': 'triggered', 'matches': [notice]}
                reduction_sender = (partial(_send_opening_reduction, queue_output=output)
                                    if send_reduction is _send_opening_reduction else send_reduction)
                submitted = notify_matches(output / 'maxim_notifications.sqlite3', reduction_report,
                                           sound=sound, send=reduction_sender)
        except Exception:
            _LOGGER.exception('Opening reduction notification check failed')
    report = maxims.read(now, dates, cfg)
    if report['date'] != now.date().isoformat() or (report['phase'] == '收盘') != (phase == 'closing'):
        return submitted
    sender = partial(send_desktop, queue_output=output) if send is None else send
    return submitted + notify_matches(output / 'maxim_notifications.sqlite3', report, sound=sound, send=sender)


def start_notification_worker(folder, maxims):
    stop = Event()
    if platform.system() != 'Darwin':
        return stop

    def run():
        print('Hengshi maxim desktop notification worker started', flush=True)
        while not stop.is_set():
            try:
                notification_tick(folder, maxims, datetime.now(SHANGHAI))
            except Exception:
                _LOGGER.exception('Maxim desktop notification check failed')
            stop.wait(INTERVAL)

    Thread(target=run, name='maxim-desktop-notifications', daemon=True).start()
    return stop
