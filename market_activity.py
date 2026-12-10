"""Market-wide turnover alerts from aligned Shanghai and Shenzhen index windows."""
from contextlib import closing
from datetime import datetime, timedelta
import logging
from pathlib import Path
import sqlite3
from statistics import median
from threading import Event, Thread

from market_activity_feed import collect_index_windows
from maxim_notifications import notification_phase, queue_desktop_notification, submit_desktop_notification
from strategy_runtime import CST, calendar_dates, read


_YI = 100_000_000
_FRESHNESS = timedelta(seconds=90)
_EVENT_TTL = timedelta(minutes=2)
_COOLDOWN_SECONDS = 20 * 60
_MIN_RATIO = 1.6
_MIN_EXTRA_YI = 100
_MIN_EACH_MOVE = 0.15
_MIN_MEAN_MOVE = 0.30
_EMPTY = dict(observed_at=None, amount_yi=None, baseline_yi=None, ratio=None, sh_pct=None, sz_pct=None)
_LOGGER = logging.getLogger(__name__)


def market_observation(windows, now):
    """Return a readout and its direction when both markets confirm a surge."""
    sh = windows.get('sh000001')
    sz = windows.get('sz399001')
    if not sh or not sz or sh['end'] != sz['end'] or not timedelta(0) <= now - sh['end'] <= _FRESHNESS:
        return None, None

    sh_history = dict(zip(sh['historical_dates'], sh['historical_amounts']))
    sz_history = dict(zip(sz['historical_dates'], sz['historical_amounts']))
    matched = [sh_history[day] + sz_history[day] for day in sh_history.keys() & sz_history.keys()]
    if len(matched) < 3:
        return None, None

    amount = (sh['amount'] + sz['amount']) / _YI
    baseline = median(matched) / _YI
    if baseline <= 0:
        return None, None
    ratio = amount / baseline
    sh_move, sz_move = sh['change_pct'], sz['change_pct']
    observation = dict(observed_at=sh['end'].isoformat(), amount_yi=round(amount, 1),
                       baseline_yi=round(baseline, 1), ratio=round(ratio, 2),
                       sh_pct=round(sh_move, 2), sz_pct=round(sz_move, 2))
    if ratio < _MIN_RATIO or amount - baseline < _MIN_EXTRA_YI:
        return observation, None

    average = (sh_move + sz_move) / 2
    if min(sh_move, sz_move) >= _MIN_EACH_MOVE and average >= _MIN_MEAN_MOVE:
        return observation, 'up'
    if max(sh_move, sz_move) <= -_MIN_EACH_MOVE and average <= -_MIN_MEAN_MOVE:
        return observation, 'down'
    return observation, None


def _claim(path, direction, stamp):
    """Atomically reserve one alert per direction in a rolling cooldown."""
    path.parent.mkdir(parents=True, exist_ok=True)
    minute = int(stamp.timestamp())
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('''CREATE TABLE IF NOT EXISTS market_activity_alerts (
            direction TEXT NOT NULL, market_at INTEGER NOT NULL,
            PRIMARY KEY (direction, market_at))''')
        db.execute('BEGIN IMMEDIATE')
        return bool(db.execute('''INSERT INTO market_activity_alerts (direction, market_at)
            SELECT ?, ? WHERE NOT EXISTS (SELECT 1 FROM market_activity_alerts
                WHERE direction = ? AND market_at > ?)''',
            (direction, minute, direction, minute - _COOLDOWN_SECONDS)).rowcount)


class MarketActivity:
    def __init__(self, output, *, feed=collect_index_windows, send=submit_desktop_notification):
        self.output = Path(output)
        self._feed = feed
        self._send = send
        self._history = {}
        self._snapshot = (None, None)

    def read(self, now):
        now = now.astimezone(CST)
        dates = calendar_dates(self.output, now)
        if not dates or notification_phase(now, dates) != 'intraday':
            return dict(status='closed' if dates else 'waiting', last_event=None, **_EMPTY)

        observation, event = self._snapshot
        if observation is None or datetime.fromisoformat(observation['observed_at']).date() != now.date():
            return dict(status='waiting', last_event=None, **_EMPTY)
        age = now - datetime.fromisoformat(observation['observed_at'])
        fresh = timedelta(0) <= age <= _FRESHNESS
        if event and not timedelta(0) <= now - datetime.fromisoformat(event['market_at']) <= _EVENT_TTL:
            event = None
        return dict(status='watching' if fresh else 'stale', last_event=event if fresh else None, **observation)

    def tick(self, now, *, sound=False, queue_wechat=True):
        now = now.astimezone(CST)
        dates = calendar_dates(self.output, now)
        if notification_phase(now, dates) != 'intraday':
            return
        observation, direction = market_observation(self._feed(now, dates, self._history), now)
        if observation is None:
            return

        _, event = self._snapshot
        stamp = datetime.fromisoformat(observation['observed_at'])
        if direction is None or not _claim(self.output / 'market_activity_alerts.sqlite3', direction, stamp):
            self._snapshot = (observation, event)
            return

        title = '大盘放量上冲' if direction == 'up' else '大盘放量急跌'
        body = (f"近5分钟沪深成交 {observation['amount_yi']:,.0f} 亿，为近几日同时段的 {observation['ratio']:.2f} 倍。"
                f"上证 {observation['sh_pct']:+.2f}%，深成指 {observation['sz_pct']:+.2f}%。")
        event = dict(id=f'{direction}-{int(stamp.timestamp())}', direction=direction,
                     market_at=stamp.isoformat(), title=title, body=body)
        self._snapshot = (observation, event)
        heading, subtitle = f'衡势 · {title}', f'{stamp:%H:%M} · 沪深指数'
        if self._send(heading, subtitle, body, sound=sound) is True and queue_wechat:
            queue_desktop_notification(self.output, 'market-activity', heading, subtitle, body)


def start_market_activity_worker(activity, config_path):
    from wechat_queue import wechat_preferences
    stop = Event()

    def run():
        print('Hengshi market activity worker started', flush=True)
        while not stop.is_set():
            try:
                config = read(config_path)
                preferences = config.get('execution_preferences') if isinstance(config, dict) else None
                sound = isinstance(preferences, dict) and preferences.get('native_sound') is True
                allow_wx = wechat_preferences(config if isinstance(config, dict) else None)['include_market_activity']
                activity.tick(datetime.now(CST), sound=sound, queue_wechat=allow_wx)
            except Exception:
                _LOGGER.exception('Market activity check failed')
            stop.wait(15)

    Thread(target=run, name='market-activity', daemon=True).start()
    return stop
