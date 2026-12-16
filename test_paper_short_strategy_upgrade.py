"""Regression coverage for the revised independent short simulation strategy."""
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import paper_short_term as paper
from test_paper_short_term import _make_quote


def _fill(code, side, qty, delta, *, reason='', source=None):
    return {
        'code': code, 'side': side, 'quantity': qty, 'net_cash_delta': delta,
        'realized_pnl': None, 'reason': reason, 'entry_source': source,
    }


class ShortStrategyUpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name)
        self.store = self.output / paper.SUBDIR
        self.clock = datetime(2026, 12, 11, 10, 30, tzinfo=paper.CST)

    def test_partials_and_reentry_are_grouped_by_completed_position(self):
        state = paper.default_state(now=self.clock)
        state['trades'] = [
            _fill('603009', 'buy', 200, -1000, reason='短线动量入选（来源：昨涨停接力池，日内 +3%）'),
            _fill('603009', 'sell', 100, 550),
            _fill('600001', 'buy', 100, -1000, source='我的自选'),
            _fill('603009', 'sell', 100, 525),
            _fill('600001', 'sell', 100, 880),
            _fill('603009', 'buy', 100, -600, source='盘后优选'),
        ]
        state['closed_trades'] = [{'realized_pnl': 50}, {'realized_pnl': 25}, {'realized_pnl': -120}]
        paper._atomic_write(self.store / 'state.json', state)
        view = paper.build_short_term_view(self.output, now=self.clock)
        self.assertEqual((view['trade_count'], view['sell_fill_count'], view['closed_count'], view['win_rate_pct']),
                         (6, 3, 2, 50.0))
        self.assertEqual(view['entry_risk']['recent_loss_count'], 1)
        self.assertEqual(view['completed_pnl'], -45.0)
        self.assertEqual([(row['source'], row['net_pnl']) for row in view['source_performance']],
                         [('昨涨停接力池', 75.0), ('我的自选', -120.0)])

    def test_comparison_uses_cycle_open_boundary_and_does_not_move_on_updates(self):
        state = paper.default_state(now=self.clock)
        state['trades'] = [_fill('603009', 'buy', 100, -1000, source='我的自选')]
        paper._atomic_write(self.store / 'state.json', state)
        override = {'overnight_stress_enabled': True, 'max_single_pct': 15,
                    'max_exposure_pct': 60, 'max_daily_buys': 1, 'previous_limit_up_observation_only': True}
        paper.update_short_term_settings(self.output, override, now=self.clock)
        state = paper.ensure_state(self.output, now=self.clock)
        state['trades'].extend([
            _fill('603009', 'sell', 100, 940),
            _fill('603009', 'buy', 100, -900, source='我的自选'),
            _fill('603009', 'sell', 100, 980),
        ])
        paper._atomic_write(self.store / 'state.json', state)
        updated = paper.update_short_term_settings(self.output, override, now=self.clock + timedelta(minutes=1))
        cohort = updated['snapshot']['upgrade_cohort']
        self.assertEqual(cohort['since'], self.clock.isoformat())
        self.assertEqual((cohort['before']['closed_count'], cohort['before']['net_pnl']), (1, -60.0))
        self.assertEqual((cohort['after']['closed_count'], cohort['after']['net_pnl']), (1, 80.0))
        self.assertEqual(paper.ensure_state(self.output, now=self.clock)['trades'], state['trades'])

    def test_history_uses_adjacent_prior_sessions_only_and_ignores_incomplete_today(self):
        day = (self.clock - timedelta(days=35)).date()
        prior = []
        while day < self.clock.date():
            if day.weekday() < 5:
                prior.append(day.isoformat())
            day += timedelta(days=1)
        bars = [[session, 100.0, 100.0, 100.0, 100.0, 100] for session in prior]
        bars[-1][1] = 97.5
        bars.append([self.clock.date().isoformat(), 20.0, 100.0, 100.0, 20.0, 100])
        payload = Mock()
        payload.json.return_value = {'data': {'sh603009': {'qfqday': bars}}}
        with patch.object(paper.requests, 'get', return_value=payload):
            history = paper.fetch_ma_snapshot(['603009'], self.store, self.clock.date().isoformat(),
                                              prior[-1], prior_sessions=prior)['603009']
        self.assertEqual(history['asof'], prior[-1])
        self.assertEqual(history['overnight_stress_samples'], 20)
        self.assertEqual(history['overnight_stress_pct'], 2.5)
        # A suspended session can't be bridged to classify a multi-session gap as overnight.
        sparse = {bar[0]: (bar[2], bar[5], bar[1]) for bar in bars[:-1]}
        sparse.pop(prior[-2])
        self.assertEqual(paper._overnight_gap_evidence(sparse, prior)['overnight_stress_pct'], 0.0)

    def test_real_entry_honors_observation_pool_and_fee_inclusive_gap_size(self):
        code, prior_limit_up, unverified = '603009', '600001', '600002'
        watchlist = [code, prior_limit_up, unverified]
        confpath = self.output / 'config.json'
        paper._atomic_write(confpath, {'watchlist': [{'code': symbol} for symbol in watchlist]})
        paper.update_short_term_settings(self.output, {
            'previous_limit_up_observation_only': True, 'overnight_stress_enabled': True,
            'max_single_pct': 15.0, 'max_exposure_pct': 60.0, 'max_daily_buys': 1,
        }, now=self.clock)
        paper._atomic_write(self.output / 'market_pulse.json', {
            'valid': True, 'updated_at': self.clock.isoformat(), 'score': 68,
            'pool_day': '2026-12-11', 'leader_pools': {'previous': [{'code': prior_limit_up}]},
        })
        prior = '2026-12-10'
        history = {symbol: {'asof': prior, 'ma5': 19.2, 'ma20': 18.2, 'ret5': 8}
                   for symbol in watchlist}
        for symbol in (code, prior_limit_up):
            history[symbol].update(overnight_stress_pct=2.5, overnight_stress_samples=20)
        quotes = {symbol: _make_quote(code=symbol, now=self.clock) for symbol in watchlist}

        def confirm(*args, sectors):
            sectors.update({symbol: str(i) for i, symbol in enumerate(watchlist)})
            return {symbol: [] for symbol in sectors}

        with patch.object(paper, 'entry_blockers', side_effect=confirm):
            tick = paper.run_short_term_tick(self.output, confpath, now=self.clock,
                quote_fetcher=lambda _: quotes, ma_fetcher=lambda *_: history,
                calendar_reader=lambda: [prior, '2026-12-11'])
        self.assertEqual(tick['executed_count'], 1)
        trade = tick['snapshot']['trades'][0]
        self.assertEqual((trade['code'], trade['entry_source'], trade['quantity']), (code, '我的自选', 500))
        self.assertGreater(trade['planned_overnight_loss_yuan'], trade['planned_stop_loss_yuan'])
        self.assertLessEqual(trade['planned_overnight_loss_yuan'], 750)
        candidates = {row['code']: row for row in tick['snapshot']['candidates']}
        self.assertIn(paper.PREVIOUS_LIMIT_UP_WATCH, candidates[prior_limit_up]['blockers'])
        self.assertIn(paper.OVERNIGHT_HISTORY_MISSING, candidates[unverified]['blockers'])
        plain_qty, _ = paper._risk_sized_buy('stock', trade['price'], 5000, 15000, 4.0, 750)
        self.assertGreater(plain_qty, trade['quantity'])


if __name__ == '__main__':
    unittest.main()
