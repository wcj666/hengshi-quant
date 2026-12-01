"""Paper exit drafts use dated evidence and preserve the execution ledger."""
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd

from paper_exit_plans import CN, adopt_exit_plan, propose_exit_plan
from strategy_runtime import write


class PaperExitPlanTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name)
        self.code = '159929'
        self.now = datetime(2026, 12, 1, 11, tzinfo=CN)
        self.days = [str(day.date()) for day in pd.bdate_range('2026-03-02', '2026-12-11')]
        self.rows = [
            {'date': day, 'open': close, 'close': close, 'high': close + 0.2,
             'low': close - 0.2, 'volume': 10000}
            for day, close in zip([day for day in self.days if day < '2026-12-01'][-100:],
                                  [20 + i / 10 for i in range(100)])
        ]
        self.state = {
            'mode': 'paper_only', 'calendar': self.days, 'cash': 5000.0,
            'positions': {self.code: {'name': '测试ETF', 'code': self.code, 'type': 'etf',
                                       'quantity': 300, 'opening_inventory': True}},
            'plans': {}, 'events': [], 'trades': [{'id': 'original-execution'}],
        }
        write(self.output / 'strategy_calendar.json', {'verified': True, 'dates': self.days})
        self.store_history()
        self.fetch = self.enterContext(patch('paper_exit_plans.tencent_history', side_effect=OSError))

    def store_history(self, now=None):
        write(self.output / 'strategy_evidence' / f'{self.code}.json',
              {'fetched_at': (now or self.now).isoformat(), 'history': self.rows})

    def propose(self, now=None):
        return propose_exit_plan(self.state, self.code, now or self.now, self.output)

    def test_ready_draft_can_only_set_simulated_plan_fields(self):
        before = deepcopy(self.state)
        draft = self.propose()
        self.assertEqual(self.state, before)
        self.assertEqual(draft['asof'], '2026-11-30')
        self.assertTrue(draft['adoptable'], draft)
        self.fetch.assert_not_called()

        saved = adopt_exit_plan(self.state, self.code, draft, self.now)
        self.assertEqual(saved['stop_loss'], draft['plan']['stop_loss'])
        self.assertEqual(saved['initial_stop_loss'], draft['plan']['stop_loss'])
        self.assertTrue(saved['legacy_exit_only'])
        self.assertFalse(saved['setup_verified'])
        self.assertNotIn('sector', saved)
        self.assertNotIn('actual_entry', saved)
        self.assertNotIn('buy_date', saved)
        self.assertEqual(self.state['positions'], before['positions'])
        self.assertEqual(self.state['cash'], before['cash'])
        self.assertEqual(self.state['trades'], before['trades'])
        self.assertEqual(self.state['events'][0]['kind'], 'paper_exit_plan_adopted')

    def test_existing_plan_accepts_only_explicit_source_based_classification(self):
        first = self.propose()
        saved = adopt_exit_plan(self.state, self.code, first, self.now)
        preserved = self.propose()
        self.assertFalse(preserved['adoptable'])
        self.assertTrue(preserved['classification_allowed'])
        self.assertEqual(preserved['plan'], saved)
        with self.assertRaisesRegex(ValueError, '已有退出价位'):
            adopt_exit_plan(self.state, self.code, preserved, self.now)
        with self.assertRaisesRegex(ValueError, 'HTTPS'):
            adopt_exit_plan(self.state, self.code, preserved, self.now,
                            classification={'sector': '医药', 'source': 'https://user@example.org'})
        result = adopt_exit_plan(self.state, self.code, preserved, self.now,
                                 classification={'sector': '医药', 'source': 'https://example.org/etf'})
        self.assertEqual(result, {**saved, 'sector': '医药', 'sector_source': 'https://example.org/etf'})
        self.assertEqual(self.state['events'][-1]['kind'], 'paper_exit_classified')

    def test_quantity_change_or_new_completed_session_invalidates_preview(self):
        draft = self.propose()
        with self.assertRaisesRegex(ValueError, '更新的完整交易日'):
            adopt_exit_plan(self.state, self.code, draft, self.now.replace(hour=15, minute=5))
        self.state['positions'][self.code]['quantity'] = 200
        with self.assertRaisesRegex(ValueError, '持仓或计划已变化'):
            adopt_exit_plan(self.state, self.code, draft, self.now)
        self.assertEqual(self.state['events'], [])

    def test_stale_cache_can_use_one_read_only_provider_fetch(self):
        recent = deepcopy(self.rows)
        self.rows.pop()
        self.store_history()
        self.fetch.side_effect = None
        self.fetch.return_value = pd.DataFrame(recent)
        result = self.propose()
        self.assertTrue(result['adoptable'], result)
        self.assertEqual(result['source'], '腾讯公开历史日线')
        self.assertEqual(self.fetch.call_args.args[3], '20261130')

    def test_no_draft_from_gap_or_unconfirmed_same_day_bar(self):
        prior = deepcopy(self.rows)
        self.rows.pop(-2)
        self.store_history()
        for rows in [self.rows, [*prior, {**prior[-1], 'date': '2026-12-02'}]]:
            self.fetch.side_effect = None
            self.fetch.return_value = pd.DataFrame(rows)
            self.assertFalse(self.propose()['adoptable'])

        after_close = self.now.replace(hour=15, minute=6)
        self.rows = [*prior, {**prior[-1], 'date': '2026-12-01'}]
        self.store_history(after_close)
        self.fetch.return_value = pd.DataFrame(self.rows)
        self.assertFalse(self.propose(after_close)['adoptable'])
        self.state['last_mark_closing'] = True
        self.state['last_position_marks'] = {
            self.code: {'source_timestamp': (after_close - timedelta(minutes=6)).isoformat(),
                        'quantity': 300, 'price': self.rows[-1]['close']},
        }
        self.assertTrue(self.propose(after_close)['adoptable'])

    def test_existing_partial_risk_metadata_cannot_be_replaced(self):
        self.state['plans'][self.code] = {'stop_loss': 27.9, 'sector': '医药'}
        result = self.propose()
        self.assertFalse(result['adoptable'])
        self.assertEqual(result['plan']['stop_loss'], 27.9)
        self.fetch.assert_not_called()
