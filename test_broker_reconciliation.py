from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main

from broker_reconciliation import broker_reconcile_status, prepare_snapshot
from broker_snapshot import latest_broker_snapshot
from trade_reconciliation import prepare, prepare_archive
from web_dashboard import CSRF, create_app


NOW = datetime.fromisoformat('2024-06-17T16:00:00+08:00')
ACCOUNT_AT = '2024-06-17T15:00:00'
START = {
    'cash': 1000, 'baseline_equity': 3200, 'max_additional_loss': 500,
    'positions': [
        {'code': '600000', 'name': '合成标的', 'type': 'stock', 'quantity': 200, 'cost': 10,
         'baseline_price': 10, 'theme': '保留主题'},
        {'code': '000002', 'name': '待移除标的', 'type': 'stock', 'quantity': 100, 'cost': 2, 'baseline_price': 2},
    ],
    'watchlist': [{'code': '588170', 'name': '合成基金', 'type': 'etf'}],
    'trade_plans': {'600000': {'original_plan': True}},
}


def snapshot_data():
    return {
        'asof': ACCOUNT_AT, 'available_cash': '800', 'frozen_cash': 100, 'withdrawable_cash': 260,
        'total_assets': 2300, 'total_market_value': 1400, 'complete': True, 'broker_total_pnl': -10,
        'holdings_table': ('代码\t名称\t类型\t持仓\t可卖\t成本\t现价\t市值\n'
                           '600000\t\t股票\t100\t0\t10.5\t11\t1,100.00\n'
                           '588170\t\t\t200\t\t1.40\t1.50\t300.00'),
    }


def fill_data(at='2024-06-17T10:10:00'):
    return {'already_in_ledger': True, 'events': [
        {'executed_at': at, 'fill_id': 'historical-sale', 'code': '000002', 'side': 'sell',
         'quantity': 100, 'price': '2.1', 'fee': 4},
    ]}


class BrokerReconciliationTests(TestCase):
    def test_snapshot_diff_complete_validation_and_preserved_metadata(self):
        cfg = deepcopy(START)
        updated, result = prepare_snapshot(cfg, snapshot_data(), now=NOW)
        self.assertEqual(cfg, START)
        self.assertEqual({row['code']: row['kind'] for row in result['changes']},
                         {'000002': 'removed', '588170': 'added', '600000': 'updated'})
        self.assertEqual((updated['cash'], updated['frozen_cash']), (800, 100))
        self.assertEqual(updated['trade_plans'], START['trade_plans'])
        self.assertEqual(updated['baseline_equity'], START['baseline_equity'])
        self.assertNotIn('trade_reconciliation', updated)
        self.assertEqual(updated['positions'][0]['baseline_price'], 10)
        self.assertEqual(updated['positions'][0]['theme'], '保留主题')
        self.assertNotIn('available_quantity', updated['positions'][0])
        self.assertEqual([row['available_quantity'] for row in result['snapshot']['positions']], [None, 0])
        with TemporaryDirectory() as folder:
            self.assertEqual(latest_broker_snapshot(folder, updated), result['snapshot'])
            view = broker_reconcile_status(updated, folder)
            self.assertEqual((view['withdrawable_cash'], view['cash_source']), (260, 'snapshot'))
            self.assertIsNone(view['last_checked'])
        unchanged, repeated = prepare_snapshot(updated, snapshot_data(), now=NOW)
        self.assertTrue(repeated['duplicate'])
        self.assertEqual(unchanged, updated)

    def test_snapshot_rejects_a_partial_or_inconsistent_set(self):
        data = snapshot_data()
        for change, error in (
            ({'complete': False}, '完整持仓'),
            ({'holdings_table': ''}, '完整持仓为空'),
            ({'total_assets': 2301}, '券商总资产不一致'),
            ({'withdrawable_cash': 900}, '可取资金不能超过'),
            ({'holdings_table': data['holdings_table'].replace('\t0\t10.5', '\t101\t10.5')}, '可卖数量不能超过'),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, error):
                prepare_snapshot(START, {**data, **change}, now=NOW)
        cleared, _ = prepare_snapshot(START, {**data, 'holdings_table': '', 'empty_positions': True,
                                                'total_market_value': 0, 'total_assets': 900}, now=NOW)
        self.assertEqual(cleared['positions'], [])

    def test_historical_archive_does_not_touch_ledger_and_cutoff_survives_edits(self):
        applied, _ = prepare_snapshot(START, snapshot_data(), now=NOW)
        applied['cash'] += 1
        with TemporaryDirectory() as folder:
            self.assertIsNone(latest_broker_snapshot(folder, applied))
        with self.assertRaisesRegex(ValueError, '台账截止时间'):
            prepare(applied, fill_data(), now=NOW)
        archived, result = prepare_archive(applied, fill_data(), now=NOW)
        self.assertEqual(len(result['events']), 1)
        for key in ('cash', 'frozen_cash', 'positions', 'trade_plans', 'baseline_equity'):
            self.assertEqual(archived[key], applied[key])
        self.assertNotIn('reconciled_trades', archived)
        self.assertNotIn('net_pnl_estimate', archived['archived_trades'][0])
        self.assertEqual(prepare_archive(archived, fill_data(), now=NOW)[1]['events'], [])
        with self.assertRaisesRegex(ValueError, '晚于归档截止'):
            prepare_archive(archived, fill_data('2024-06-17T15:01:00'), now=NOW)

    def test_signed_routes_reject_tampering_and_update_account_once(self):
        with TemporaryDirectory() as folder:
            config_file = Path(folder) / 'config.json'
            config_file.write_text(json.dumps(START))
            client = create_app(Path(folder)).test_client()
            headers = {'X-CSRF-Token': CSRF}
            path = '/api/broker-snapshot/'
            data = snapshot_data()
            self.assertEqual(client.post(path + 'preview', json=data).status_code, 403)
            preview = client.post(path + 'preview', json=data, headers=headers)
            self.assertEqual(preview.status_code, 200, preview.json)
            self.assertEqual(json.loads(config_file.read_text()), START)
            confirmation = {'token': preview.json['token'], 'data': data}
            tampered = {'token': preview.json['token'], 'data': {**data, 'withdrawable_cash': 99}}
            self.assertEqual(client.post(path + 'confirm', json=tampered, headers=headers).status_code, 409)
            self.assertEqual(client.post(path + 'confirm', json=confirmation, headers=headers).status_code, 200)
            self.assertEqual(client.post(path + 'confirm', json=confirmation, headers=headers).status_code, 200)
            applied = json.loads(config_file.read_text())
            self.assertEqual(len(applied['broker_snapshot_history']), 1)
            self.assertEqual(client.get('/api/trade-reconcile').json['withdrawable_cash'], 260)

            data = fill_data()
            path = '/api/trade-archive/'
            preview = client.post(path + 'preview', json=data, headers=headers)
            self.assertEqual(preview.status_code, 200, preview.json)
            confirmation = {'token': preview.json['token'], 'data': data}
            self.assertEqual(client.post(path + 'confirm', json=confirmation, headers=headers).status_code, 200)
            self.assertEqual(client.post(path + 'confirm', json=confirmation, headers=headers).status_code, 200)
            archived = json.loads(config_file.read_text())
            self.assertEqual(len(archived['archived_trades']), 1)
            self.assertEqual(archived['positions'], applied['positions'])
            self.assertEqual(archived['cash'], applied['cash'])
            view = client.get('/api/trade-reconcile').json
            self.assertEqual((len(view['archived_trades']), view['trades'], view['flows']), (1, [], []))


if __name__ == '__main__':
    main()
