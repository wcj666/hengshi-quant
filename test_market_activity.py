from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from market_activity import MarketActivity, market_observation
from strategy_runtime import CST


DAYS = ['2026-11-20', '2026-11-23', '2026-11-24', '2026-11-25']
NOW = datetime(2026, 11, 26, 10, 15, tzinfo=CST)
YI = 100_000_000


def windows(now=NOW, *, sh_pct=0.25, sz_pct=0.40, amount=260):
    common = dict(end=now, amount=amount * YI, historical_dates=DAYS,
                  historical_amounts=[150 * YI] * len(DAYS))
    return {'sh000001': dict(common, change_pct=sh_pct), 'sz399001': dict(common, change_pct=sz_pct)}


class MarketActivityTests(TestCase):
    def test_turnover_requires_a_same_direction_fast_move(self):
        for moves, expected in [((0.25, 0.40), 'up'), ((-0.25, -0.40), 'down'),
                                ((0.25, -0.40), None), ((0.05, 0.60), None),
                                ((-0.20, -0.20), None)]:
            with self.subTest(moves=moves):
                readout, direction = market_observation(windows(sh_pct=moves[0], sz_pct=moves[1]), NOW)
                self.assertEqual(direction, expected)
                self.assertEqual((readout['amount_yi'], readout['baseline_yi']), (520, 300))
        self.assertIsNone(market_observation(windows(amount=230), NOW)[1])

        small = windows(amount=100)
        for row in small.values():
            row['historical_amounts'] = [60 * YI] * len(DAYS)
        self.assertIsNone(market_observation(small, NOW)[1])

    def test_requires_fresh_aligned_minutes_and_at_least_three_shared_dates(self):
        stale = NOW - timedelta(minutes=2)
        self.assertEqual(market_observation(windows(stale), NOW), (None, None))
        absent = windows()
        absent.pop('sz399001')
        self.assertEqual(market_observation(absent, NOW), (None, None))
        misaligned = windows()
        misaligned['sz399001']['end'] -= timedelta(minutes=1)
        self.assertEqual(market_observation(misaligned, NOW), (None, None))
        misaligned = windows()
        misaligned['sz399001']['historical_dates'] = ['2026-11-18', '2026-11-19', *DAYS[-2:]]
        self.assertEqual(market_observation(misaligned, NOW), (None, None))

    def test_worker_dedupers_same_direction_across_restart_and_allows_reversal(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / 'strategy_calendar.json').write_text(json.dumps(dict(
                verified=True, dates=[*DAYS, NOW.date().isoformat()],
            )))
            send = Mock(return_value=True)
            feed = Mock(side_effect=lambda now, *_: windows(now))
            activity = MarketActivity(output, feed=feed, send=send)
            self.assertEqual(activity.read(NOW)['status'], 'waiting')
            activity.tick(NOW, sound=True)
            activity.tick(NOW + timedelta(minutes=1))
            send.assert_called_once()
            self.assertIs(send.call_args.kwargs['sound'], True)
            self.assertEqual(activity.read(NOW + timedelta(minutes=1))['last_event']['direction'], 'up')
            self.assertEqual(activity.read(NOW + timedelta(minutes=3))['status'], 'stale')
            self.assertIsNone(activity.read(NOW + timedelta(minutes=3))['last_event'])

            restarted = MarketActivity(output, feed=feed, send=send)
            restarted.tick(NOW + timedelta(minutes=5))
            self.assertEqual(send.call_count, 1)
            feed.side_effect = lambda now, *_: windows(now, sh_pct=-0.30, sz_pct=-0.40)
            reversal = NOW + timedelta(minutes=6)
            restarted.tick(reversal)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(restarted.read(reversal)['last_event']['direction'], 'down')

            feed.side_effect = lambda now, *_: windows(now)
            restarted.tick(NOW + timedelta(minutes=20))
            self.assertEqual(send.call_count, 3)
            lunch = NOW.replace(hour=12)
            restarted.tick(lunch)
            self.assertEqual(send.call_count, 3)
            self.assertEqual(restarted.read(lunch)['status'], 'closed')
