from datetime import datetime, timedelta
import unittest
from unittest.mock import patch

from market_maxims import INDICES, MarketMaxims, SHANGHAI, _match, build_state
from maxim_market_data import normalized_quotes
from portfolio_quotes import _parse_tencent_quotes


NOW = datetime(2026, 11, 24, 15, 10, tzinfo=SHANGHAI)
DATES = ['2026-11-23', '2026-11-24', '2026-11-25']


def line(symbol, opening, close, stamp='20261124150000'):
    fields = [''] * 35
    fields[2:6] = [symbol[2:], str(close), '100', str(opening)]
    fields[30] = stamp
    return f'v_{symbol}="{"~".join(fields)}";'


def raw_quotes(stamp='20261124150000'):
    return _parse_tencent_quotes('\n'.join([
        line('sh000001', 101, 100.27, stamp), line('sz000001', 90, 91, stamp),
        line('sz399001', 102, 99.8, stamp), line('sz399006', 103, 100, stamp),
    ]), {('index', code) for code in INDICES} | {('stock', '000001')})[0]


def candles(opening, close, amount):
    return [
        dict(date=DATES[0], open=99, close=100, high=100, low=98, volume=100, amount=100),
        dict(date=DATES[1], open=opening, close=close, high=opening, low=99, volume=110, amount=amount),
    ]


class MarketMaximsTests(unittest.TestCase):
    def setUp(self):
        self.names = {('index', code): name for code, name in INDICES.items()}
        self.quotes = normalized_quotes(raw_quotes(), self.names, NOW, True)
        self.history = {('index', '000001'): candles(101, 100.27, 106),
                        ('index', '399001'): candles(102, 99.8, 107),
                        ('index', '399006'): candles(103, 100, 110)}

    def test_instrument_identity_and_session_priority(self):
        raw = raw_quotes()
        self.assertEqual(raw['stock', '000001'][4]['open'], 90)
        self.assertEqual(raw['index', '000001'][4]['open'], 101)
        data = dict(quotes=self.quotes, minutes={}, daily=self.history)
        opening = build_state({}, {}, data, NOW, '开盘')
        closing = build_state({}, {}, data, NOW, '收盘')
        self.assertEqual(opening['title'], '高开必跑')
        self.assertEqual(closing['title'], '放量滞涨')
        self.assertEqual([rule['id'] for rule in closing['rules']], list(range(31)))
        self.assertIn((0, '开盘'), [(m['id'], m['moment']) for m in closing['matches']])
        self.assertIn('6.50%', closing['detail'])
        self.assertTrue(all(match['action'] for match in closing['matches']))
        self.assertNotEqual(opening['matches'][0]['action'], closing['matches'][0]['action'])

    def test_observation_line_and_fixed_stop_have_distinct_next_steps(self):
        key = ('etf', '588170')
        observed = _match((29, 'risk', '行情价较持仓成本 -6%，已到 4% 风险观察幅度。'),
                          '科创半导', '持仓', key, label='持仓跌幅达观察线')
        stopped = _match((29, 'risk', '行情价 0.65 已触及固定止损 0.66。'),
                         '科创半导', '持仓', key, label='触及固定止损')
        self.assertNotEqual(observed['action'], stopped['action'])
        self.assertIn('可卖', stopped['action'])

    def test_incomplete_quotes_and_mismatched_daily_bars_do_not_confirm(self):
        missing = normalized_quotes(raw_quotes('20261123150000'), self.names, NOW, True)
        self.assertFalse(missing)
        data = dict(quotes=missing, minutes={}, daily=self.history)
        self.assertEqual(build_state({}, {}, data, NOW, '收盘')['status'], 'unavailable')
        self.history[('index', '399001')][-1]['close'] = 101
        result = build_state({}, {}, {**data, 'quotes': self.quotes}, NOW, '收盘')
        self.assertFalse(any(m['id'] == 17 and m['scope'] == '沪深大盘' for m in result['matches']))

    def test_next_session_does_not_reuse_yesterday(self):
        maxims = MarketMaxims()
        empty = dict(quotes={}, minutes={}, daily={})
        with patch('market_maxims.collect', side_effect=[dict(quotes=self.quotes, minutes={}, daily=self.history), empty]) as fetch:
            self.assertEqual(maxims.read(NOW, DATES)['title'], '放量滞涨')
            self.assertEqual(maxims.read(NOW + timedelta(seconds=15), DATES)['title'], '放量滞涨')
            self.assertEqual(maxims.read(NOW + timedelta(hours=17), DATES)['status'], 'before_open')
            self.assertEqual(maxims.read(NOW + timedelta(days=1), DATES)['status'], 'unavailable')
            self.assertEqual(fetch.call_count, 2)
