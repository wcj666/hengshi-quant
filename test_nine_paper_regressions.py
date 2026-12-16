"""Regressions across paper execution, persistent state and the dashboard API."""
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import paper_short_term as paper
from test_paper_short_term import _make_quote
from web_dashboard import CSRF, create_app


class PaperLedgerRegressions(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.output = self.root / 'output'
        self.output.mkdir()
        self.store = self.output / paper.SUBDIR
        self.state_path = self.store / 'state.json'
        self.backup_path = self.store / 'state.last-good.json'
        self.day1 = datetime(2026, 12, 7, 10, 15, tzinfo=paper.CST)
        self.day2 = self.day1 + timedelta(days=1)
        self.day3 = self.day2 + timedelta(days=1)
        (self.output / 'strategy_calendar.json').write_text(json.dumps({
            'verified': True, 'dates': ['2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09', '2026-12-10'],
        }))
        self.enterContext(patch.object(paper, '_resolve_manual_sector', return_value=None))
        self.enterContext(patch.object(paper, 'entry_blockers', return_value={}))

    def tick(self, quote, now):
        return paper.run_short_term_tick(
            self.output, now=now, quote_fetcher=lambda _: {quote['code']: quote},
            ma_fetcher=lambda *_: {},
        )

    def buy(self, quantity, quote, now):
        return paper.execute_manual_short_trade(
            self.output, quote['code'], 'buy', quantity, '回归测试',
            now=now, quote_fetcher=lambda _: {quote['code']: quote},
        )

    def test_stop_remains_pending_across_trade_lock_limit_down_and_shallow_book(self):
        buy = _make_quote(price=20.0, prev_close=20.0, now=self.day1)
        self.buy(1000, buy, self.day1)
        late1 = self.day1 + timedelta(minutes=1)
        locked = self.tick(_make_quote(price=19.0, prev_close=20.0, now=late1), late1)
        self.assertEqual(locked['executed_count'], 0)
        self.assertEqual(locked['snapshot']['positions'][0]['sellable'], 0)
        self.assertTrue(locked['snapshot']['positions'][0]['pending_stop'])
        limit_down = _make_quote(price=18.0, prev_close=20.0, now=self.day2, at_limit_down=True)
        self.assertEqual(self.tick(limit_down, self.day2)['executed_count'], 0)

        recovered_at = self.day2 + timedelta(minutes=1)
        recovered = _make_quote(price=20.40, prev_close=20.0, now=recovered_at)
        recovered['bid1_shares'] = 250
        partial = self.tick(recovered, recovered_at)
        self.assertEqual(partial['executed_count'], 1)
        self.assertEqual(partial['snapshot']['trades'][0]['quantity'], 200)
        self.assertGreater(partial['snapshot']['trades'][0]['realized_pnl'], 0)
        persisted = paper.build_short_term_view(self.output, now=recovered_at)
        self.assertEqual(persisted['positions'][0]['quantity'], 800)
        self.assertTrue(persisted['positions'][0]['pending_stop'])
        self.assertIn(buy['code'], persisted['entry_risk']['stopped_today_codes'])
        self.assertEqual(self.tick(recovered, recovered_at + timedelta(seconds=30))['executed_count'], 0)

        fresh_at = recovered_at + timedelta(minutes=1)
        fresh = _make_quote(price=20.40, prev_close=20.0, now=fresh_at)
        complete = self.tick(fresh, fresh_at)
        self.assertEqual(complete['executed_count'], 1)
        self.assertEqual(complete['snapshot']['trades'][0]['quantity'], 800)
        self.assertEqual(complete['snapshot']['positions'], [])

    def test_corrupt_ledger_is_unavailable_and_preserved_by_all_api_writers(self):
        client = create_app(self.root).test_client()
        self.assertEqual(client.get('/api/paper-short-term').status_code, 200)
        initial = self.state_path.read_bytes()
        paper.update_short_term_settings(self.output, {'max_positions': 3}, now=self.day1)
        self.assertEqual(self.backup_path.read_bytes(), initial)

        damaged = b'{"mode": "paper_short_term", "trades":'
        self.state_path.write_bytes(damaged)
        headers = {'X-CSRF-Token': CSRF}
        requests = [
            ('GET', '', None),
            ('PUT', '/settings', {'max_positions': 2}),
            ('POST', '/reset', {'initial_cash': 200000}),
            ('POST', '/tick', {}),
            ('POST', '/trade', {'code': '603009', 'side': 'buy', 'quantity': 100, 'reason': '回归测试'}),
        ]
        quote = _make_quote(now=self.day1)
        with patch.object(paper, 'datetime', wraps=datetime) as clock, \
                patch.object(paper, 'fetch_batch_quotes', return_value={quote['code']: quote}):
            clock.now.return_value = self.day1
            for method, suffix, body in requests:
                with self.subTest(method=method, suffix=suffix):
                    response = client.open('/api/paper-short-term' + suffix, method=method, json=body, headers=headers)
                    self.assertEqual(response.status_code, 503, response.json)
                    self.assertEqual(response.json['code'], 'paper_ledger_unavailable')
                    self.assertIn(self.backup_path.name, response.json['error'])
                    self.assertEqual(self.state_path.read_bytes(), damaged)
                    self.assertEqual(self.backup_path.read_bytes(), initial)

        self.state_path.rename(self.store / 'damaged.json')
        self.assertEqual(client.get('/api/paper-short-term').status_code, 503)
        self.assertFalse(self.state_path.exists())
        self.state_path.write_bytes(initial)
        self.assertEqual(client.get('/api/paper-short-term').status_code, 200)

    def test_manual_addition_retains_fee_inclusive_stop_after_tp1(self):
        buy = _make_quote(price=20.0, prev_close=20.0, now=self.day1)
        self.buy(400, buy, self.day1)
        tp1 = _make_quote(price=21.50, prev_close=20.0, now=self.day2)
        exit_result = self.tick(tp1, self.day2)['snapshot']
        self.assertEqual(exit_result['trades'][0]['trigger'], 'take_profit_1')
        prior = exit_result['positions'][0]
        self.assertTrue(prior['tp1_done'])
        self.assertTrue(prior['breakeven_raised'])
        manual_add = _make_quote(price=20.50, prev_close=20.0, now=self.day3)
        current = self.buy(100, manual_add, self.day3)['snapshot']['positions'][0]
        self.assertEqual((current['quantity'], current['sellable']), (300, 200))
        self.assertTrue(current['tp1_done'])
        self.assertGreaterEqual(current['stop_loss'], prior['stop_loss'])
        gross = round(current['stop_loss'] * current['quantity'], 2)
        costs = paper.compute_trade_fee(current['type'], 'sell', gross)['total']
        self.assertGreaterEqual(round(gross - costs, 2), round(current['avg_cost'] * current['quantity'], 2))

        # Older ledgers can contain the TP1 flag with an incorrectly lowered stop.
        legacy = json.loads(self.state_path.read_bytes())
        legacy['positions'][current['code']]['stop_loss'] = 19.22
        self.state_path.write_text(json.dumps(legacy))
        recovered = paper.build_short_term_view(self.output, now=self.day3)['positions'][0]
        self.assertGreaterEqual(recovered['stop_loss'], current['stop_loss'])

    def test_drawdown_units_keep_separate_peak_and_trough_dates_in_api(self):
        state = paper.default_state(now=self.day1)
        days = [(self.day1 + timedelta(days=delta)).date().isoformat() for delta in range(4)]
        for day, equity in zip(days[1:], [90000, 200000, 185000]):
            state['cash'] = equity
            paper._refresh_marks_and_equity(state, {}, day, days)
        paper._atomic_write(self.state_path, state)
        client = create_app(self.root).test_client()

        def assert_drawdowns(data):
            self.assertEqual((data['max_drawdown'], data['max_drawdown_pct']), (15000, 10.0))
            self.assertEqual((data['max_drawdown_peak_date'], data['max_drawdown_trough_date']), tuple(days[2:]))
            self.assertEqual((data['max_drawdown_pct_peak_date'], data['max_drawdown_pct_trough_date']), tuple(days[:2]))

        assert_drawdowns(client.get('/api/paper-short-term').json)
        legacy = {key: value for key, value in state.items() if not key.endswith('_date')}
        legacy['max_drawdown_pct'] = 7.5
        paper._atomic_write(self.state_path, legacy)
        assert_drawdowns(client.get('/api/paper-short-term').json)


if __name__ == '__main__':
    unittest.main()
