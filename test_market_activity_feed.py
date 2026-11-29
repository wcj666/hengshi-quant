from datetime import datetime, time, timedelta
from unittest import TestCase
from unittest.mock import patch

from market_activity_feed import CN, INDEX_SYMBOLS, collect_index_windows


DAY = '2026-11-26'
PAST = ['2026-11-25', '2026-11-24', '2026-11-23', '2026-11-20']
CALENDAR = [*PAST, DAY]


def series(day, end, *, partial=False, scale=1):
    day_start = datetime.fromisoformat(day)
    minutes = [
        (day_start.replace(hour=hour, minute=minute) + timedelta(minutes=i)).time()
        for hour, minute in [(9, 30), (13, 0)]
        for i in range(121)
    ]
    rows = [f'{clock:%H%M} {100 + i} 99 {scale * (i + 1) * 100}'
            for i, clock in enumerate(minutes) if clock <= end]
    if partial:
        mark = (datetime.combine(day_start.date(), end) + timedelta(minutes=1)).time()
        rows.append(f'{mark:%H%M} 999 999 99999999999')
    return {'date': day.replace('-', ''), 'data': rows}


def feed(symbol, now, *, history=False, mark=None, stale=False):
    quote = [''] * 31
    quote[2] = symbol[2:]
    stamp = now - timedelta(minutes=5) if stale else now
    quote[30] = stamp.strftime('%Y%m%d%H%M%S')
    reported = series(DAY, mark or now.time(), partial=True)
    if history:
        reported = [reported, *(series(day, time(15), scale=i + 2) for i, day in enumerate(PAST))]
    return {'code': 0, 'data': {symbol: {'qt': {symbol: quote}, 'data': reported}}}


class MarketActivityFeedTests(TestCase):
    def test_completed_windows_use_matched_times_and_cache_history(self):
        now = datetime(2026, 11, 26, 10, 7, 23, tzinfo=CN)
        cache = {}

        def provider(url, params):
            symbol = params['code']
            # Shanghai is a minute ahead. Use the last shared completed minute.
            mark = time(10, 7 if symbol == 'sh000001' else 6)
            return feed(symbol, now, history='day/query' in url, mark=mark)

        with patch('market_activity_feed._json', side_effect=provider) as transport:
            cold = collect_index_windows(now, CALENDAR, cache)
            warm = collect_index_windows(now, CALENDAR, cache)
        self.assertEqual(cold, warm)
        self.assertEqual(set(cold), set(INDEX_SYMBOLS))
        for window in warm.values():
            self.assertEqual(window['end'], now.replace(minute=6, second=0))
            self.assertEqual(window['amount'], 500)
            self.assertAlmostEqual(window['change_pct'], 100 * 5 / 131)
            self.assertEqual(window['historical_dates'], PAST)
            self.assertEqual(window['historical_amounts'], [1000, 1500, 2000, 2500])
        paths = [call.args[0].split('/')[-2] for call in transport.call_args_list]
        self.assertEqual(paths, ['day', 'day', 'minute', 'minute'])

    def test_only_uses_current_trading_day_and_same_session_windows(self):
        for hour, minute in [(9, 34), (11, 30), (12, 59), (13, 4), (15, 0)]:
            now = datetime(2026, 11, 26, hour, minute, tzinfo=CN)
            with self.subTest(clock=now.time()), patch('market_activity_feed._json') as transport:
                self.assertEqual(collect_index_windows(now, CALENDAR, {}), {})
                transport.assert_not_called()
        now = datetime(2026, 11, 26, 13, 5, tzinfo=CN)
        with patch('market_activity_feed._json',
                   side_effect=lambda url, params: feed(params['code'], now, history=True)):
            self.assertEqual(collect_index_windows(now, PAST, {}), {})
            windows = collect_index_windows(now, CALENDAR, {})
        self.assertEqual(len(windows), 2)
        self.assertTrue(all(window['amount'] == 500 for window in windows.values()))

    def test_excludes_stale_quotes_and_unverified_history(self):
        now = datetime(2026, 11, 26, 10, 7, 23, tzinfo=CN)

        def provider(url, params):
            symbol = params['code']
            return feed(symbol, now, history=True, stale=symbol == 'sz399001')

        with patch('market_activity_feed._json', side_effect=provider):
            self.assertEqual(list(collect_index_windows(now, CALENDAR, {})), ['sh000001'])
            self.assertEqual(collect_index_windows(now, [DAY, *PAST[:2], '2026-11-19'], {}), {})
