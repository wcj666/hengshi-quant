"""Date, source and strategy guards for the next-session list."""

from datetime import datetime
import json
import unittest

from after_close_picks import build_after_close_picks
from strategy_runtime import CST


SIGNAL = '2026-12-04'
NEXT = '2026-12-07'
CALENDAR = ('2026-12-03', SIGNAL, NEXT, '2026-12-08')


def _record(code, *, amount=150_000_000, strict=True, asof=SIGNAL, name='示例股份'):
    setup = {
        'version': '1.0', 'valid': strict, 'eligible': strict, 'signal_date': asof, 'blockers': [],
        'evidence': {'amount20': amount, 'signal_volume_ratio5': 1.6, 'research_uptrend': True},
        'levels': {'trigger_price': 10.5, 'entry_price': 10.7, 'stop_loss': 10.0,
                   'take_profit_1': 12.0, 'take_profit_2': 13.0},
        'checks': [],
    }
    return {'股票代码': code, '股票名称': name, '日期': asof, 'V1形态通过': strict,
            'V1形态证据': json.dumps(setup), '收盘': '10.4', '涨跌幅%': '3.1'}


def _meta(records, gate='pass'):
    return {'mode': 'live', 'scan_ok': True, 'verified_asof': SIGNAL,
            'generated_at': SIGNAL + 'T15:45:00+08:00',
            'v1_screen': {'asof': SIGNAL, 'market_gate': gate, 'universe_count': 10,
                          'scanned_count': len(records), 'coverage_complete': False,
                          'eligible_codes': [row['股票代码'] for row in records if row['V1形态通过']]}}


class AfterClosePicksTests(unittest.TestCase):
    def build(self, records, *, meta=None, now=None, running=False):
        cfg = {'strategy_v1': {'enabled': True}, 'daily_excludes': ['600008'],
               'positions': [{'code': '600009', 'quantity': 100}]}
        return build_after_close_picks(
            cfg, _meta(records) if meta is None else meta, records, expected_day=SIGNAL,
            calendar=CALENDAR, now=now or datetime(2026, 12, 5, 12, tzinfo=CST), running=running,
        )

    def test_ranks_valid_setups_and_fills_remaining_rows_with_research_only(self):
        records = [
            _record('600007', name='*ST排除'), _record('600008'), _record('600009'),
            _record('600010', asof='2026-12-03'), _record('510050'),
            _record('600005', amount=150_000_000), _record('600004', amount=150_000_000),
            _record('600006', amount=230_000_000),
            *(_record('60000' + str(number), strict=False) for number in (1, 2, 3)),
        ]
        result = self.build(records)
        self.assertEqual(result['next_session'], NEXT)
        self.assertEqual(result['plan_count'], 3)
        self.assertEqual([row['code'] for row in result['rows']],
                         ['600006', '600004', '600005', '600001', '600002'])
        self.assertEqual([row['rank'] for row in result['rows']], list(range(1, 6)))
        self.assertTrue(all(row['can_buy_now'] is False for row in result['rows']))
        self.assertIn('stop_loss', result['rows'][0])
        self.assertNotIn('entry_price', result['rows'][-1])
        self.assertEqual(result['rows'][-1]['kind_label'], '仅观察')

    def test_market_gate_and_missing_approval_keep_reference_prices_out(self):
        records = [_record('600001')]
        result = self.build(records, meta=_meta(records, gate='blocked'))
        self.assertEqual(result['status'], 'market_blocked')
        self.assertEqual(result['plan_count'], 0)
        self.assertEqual(result['rows'][0]['kind'], 'research')
        self.assertNotIn('stop_loss', result['rows'][0])
        meta = _meta(records)
        meta['v1_screen']['eligible_codes'] = []
        self.assertEqual(self.build(records, meta=meta)['status'], 'research_only')

    def test_hides_stale_non_live_or_unfinished_snapshots(self):
        records = [_record('600001')]
        for meta in ({**_meta(records), 'mode': 'demo'},
                     {**_meta(records), 'verified_asof': '2026-12-03'},
                     {**_meta(records), 'generated_at': SIGNAL + 'T11:30:00+08:00'}):
            self.assertEqual(self.build(records, meta=meta)['rows'], [])
        self.assertEqual(self.build(records, running=True)['status'], 'scan_running')
        self.assertEqual(self.build(records, now=datetime(2026, 12, 7, 15, tzinfo=CST))['status'], 'expired')
