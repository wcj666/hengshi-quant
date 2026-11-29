from datetime import datetime, timedelta
import unittest
from zoneinfo import ZoneInfo

from maxim_intraday import intraday_hits


CN = ZoneInfo('Asia/Shanghai')


def at(hour, minute):
    return datetime(2026, 11, 24, hour, minute, tzinfo=CN)


def stock(timestamp, **overrides):
    row = dict(timestamp=timestamp, open=100, previous_close=100, price=100,
               high=100, low=100, upper_limit=110, kind='stock')
    return {**row, **overrides}


class IntradayMaximTests(unittest.TestCase):
    def test_opening_gap_with_verified_ceiling(self):
        now = at(9, 36)
        row = stock(now, open=105, price=106)
        self.assertIn(4, {number for number, _, _ in intraday_hits(row, [], now)})
        for values in ({'kind': 'index'}, {'upper_limit': None}, {'price': 110}):
            self.assertNotIn(4, {number for number, _, _ in intraday_hits({**row, **values}, [], now)})

    def test_afternoon_move_uses_lunch_and_tail_uses_1445(self):
        now = at(15, 0)
        row = stock(now, price=111, upper_limit=120)
        minutes = [(at(10, 0), 105), (at(11, 30), 105), (at(13, 1), 106),
                   (at(14, 0), 109), (at(14, 45), 108)]
        hits = intraday_hits(row, minutes, now)
        self.assertIn((2, 'risk', '午后相对午间收盘附近最高达 +5.71%'), hits)
        self.assertEqual(sum(number == 5 for number, _, _ in hits), 2)
        self.assertIn((6, 'watch', '14:45 后上涨 2.78%，次日复核开盘表现'), hits)

    def test_completed_contiguous_minutes_enable_impulse_shape(self):
        start = at(9, 30)
        now = at(9, 51)
        prices = [100 + mark * .6 for mark in range(6)] + [103 - mark * .08 for mark in range(1, 16)]
        minutes = [(start + timedelta(minutes=mark), price) for mark, price in enumerate(prices)]
        row = stock(now, price=101.8)
        self.assertIn(26, {number for number, _, _ in intraday_hits(row, minutes, now)})
        missing = minutes[:10] + minutes[11:]
        self.assertNotIn(26, {number for number, _, _ in intraday_hits(row, missing, now)})


if __name__ == '__main__':
    unittest.main()
