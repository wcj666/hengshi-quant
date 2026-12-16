from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from market_pulse import PULSE_FILE
from paper_entry_confirmation import entry_blockers
from sector_fund_flow import SNAPSHOT_FILE
from strategy_runtime import CST, write


class PaperEntryConfirmationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name)
        self.clock = datetime(2026, 12, 10, 10, tzinfo=CST)
        self.state = {}
        self.code = '002456'
        self.cfg = {}

    def publish_market(self, clock, *, change=1.25, flow=0.8, age=10, industry='光学光电'):
        write(self.output / SNAPSHOT_FILE, {
            'status': 'ready', 'stale': False,
            'asof': (clock - timedelta(seconds=age)).isoformat(),
            '_all_industries': [{'name': '光学光电子', 'change_pct': change, 'net_yi': flow}],
        })
        write(self.output / PULSE_FILE, {
            'valid': True, 'updated_at': clock.isoformat(), 'pool_day': clock.date().isoformat(),
            'leader_pools': {'previous': [{'code': self.code, 'sector': industry}]},
        })

    def scan(self, seconds, price, *, vwap=10, high=None, source_seconds=None, change=1.25, flow=0.8,
             sector_age=10, quote_type='stock'):
        clock = self.clock + timedelta(seconds=seconds)
        stamp = self.clock + timedelta(seconds=seconds if source_seconds is None else source_seconds)
        self.publish_market(clock, change=change, flow=flow, age=sector_age)
        quote = {'price': price, 'vwap': vwap, 'source_timestamp': stamp.isoformat(), 'type': quote_type}
        if high is not None:
            quote['high'] = high
        return entry_blockers(self.output, self.state, self.cfg, [(self.code, '昨涨停接力池')],
                              {self.code: quote}, clock)[self.code]

    def test_requires_observed_pullback_then_fresh_reclaim(self):
        self.assertIn('等待回踩', self.scan(0, 10.10)[0])
        self.assertIn('已观察', self.scan(60, 9.99)[0])
        self.assertIn('不同时间', self.scan(61, 10.03, source_seconds=60)[0])
        self.assertEqual(self.scan(120, 10.05), [])

    def test_strong_trend_channel_confirms_and_blocks_upper_shadow(self):
        self.assertIn('等待回踩', self.scan(0, 10.10, high=10.15)[0])
        self.assertEqual(self.scan(60, 10.12, high=10.15), [])
        # Upper shadow > 1.2% pullback from high cannot use the strong-trend shortcut
        self.state = {}
        self.assertIn('等待一次', self.scan(120, 10.10, high=10.30)[0])
        self.assertIn('等待一次', self.scan(180, 10.12, high=10.30)[0])

    def test_cannot_buy_without_fresh_positive_board_even_if_vwap_confirmed(self):
        self.scan(0, 10.10)
        self.scan(60, 10.00)
        self.assertIn('板块承接未确认', self.scan(120, 10.05, change=-0.4)[0])
        self.assertIn('板块承接未确认', self.scan(180, 10.05, flow=-2)[0])
        self.assertIn('板块行情缺失或超过3分钟', self.scan(240, 10.05, sector_age=181)[0])
        self.assertEqual(self.scan(300, 10.05), [])

    def test_missing_vwap_stale_quote_and_new_day_restart(self):
        self.assertIn('缺少有效分时均价', self.scan(0, 10.10, vwap=None)[0])
        self.assertIn('已核验源报价', self.scan(120, 10.10, source_seconds=0)[0])
        self.scan(180, 10.10)
        self.scan(240, 10.00)
        self.assertEqual(self.scan(300, 10.05), [])
        self.assertIn('走强后回踩', self.scan(86400, 10.04)[0])

    def test_disconnected_quote_sequence_cannot_confirm_old_pullback(self):
        self.scan(0, 10.10)
        self.scan(60, 10.00)
        self.assertIn('走强后回踩', self.scan(361, 10.05)[0])

    def test_etf_uses_configured_theme_when_available(self):
        self.code = '159995'
        self.cfg = {'watchlist': [{'code': self.code, 'sector': '芯片'}]}
        clock = self.clock
        write(self.output / SNAPSHOT_FILE, {
            'status': 'ready', 'asof': clock.isoformat(),
            '_all_concepts_slim': [{'name': '芯片', 'change_pct': 2.0, 'net_yi': 3.0}],
        })
        def scan(seconds, price):
            stamp = clock + timedelta(seconds=seconds)
            quote = {'price': price, 'vwap': 10, 'source_timestamp': stamp.isoformat(), 'type': 'etf'}
            return entry_blockers(self.output, self.state, self.cfg, [(self.code, '自定池')],
                                  {self.code: quote}, stamp)[self.code]
        self.assertIn('等待回踩', scan(0, 10.10)[0])
        self.assertIn('已观察', scan(60, 10.00)[0])
        self.assertEqual(scan(120, 10.05), [])
        self.cfg = {}
        self.assertIn('ETF 暂无可核验关联板块', scan(180, 10.06)[0])

    def test_vwap_confirmation_resets_after_failed_reclaim(self):
        self.scan(0, 10.10)
        self.assertIn('跌破', self.scan(50, 9.93)[0])
        self.scan(60, 10.10)
        self.assertIn('已观察', self.scan(120, 10.02)[0])
        self.assertIn('等待站回均价上方 0.5%', self.scan(180, 10.04)[0])
        self.assertEqual(self.scan(240, 10.06), [])


if __name__ == '__main__':
    unittest.main()
