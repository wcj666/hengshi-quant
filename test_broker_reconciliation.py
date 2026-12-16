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

    def test_snapshot_auto_cost_plans_creates_updates_preserves_manual_and_rebuilds_rebuy(self):
        cfg = deepcopy(START)
        cfg['risk_settings'] = {'stop_stock': 5.0, 'stop_etf': 4.0, 'stop_convertible': 10.0, 'tp1_pct': 10.0, 'tp2_pct': 15.0}
        cfg['strategy_v1'] = {'enabled': True, 'exit_mode': 'price_first'}
        # Stale stop_only plan left over from a previously closed position (not in START['positions'])
        cfg['trade_plans']['002080'] = {
            'stop_loss': 35.6, 'initial_stop_loss': 35.6, 'stop_only': True,
            'legacy_exit_only': True, 'setup_verified': False, 'strategy_version': '1.0',
        }
        data = {
            'asof': ACCOUNT_AT, 'available_cash': '800', 'frozen_cash': 100, 'withdrawable_cash': 260,
            'total_assets': 5700, 'total_market_value': 4800, 'complete': True, 'auto_cost_plans': True,
            'holdings_table': (
                '代码\t名称\t类型\t持仓\t可卖\t成本\t现价\t市值\n'
                '600000\t\t股票\t100\t0\t10.5\t11\t1,100.00\n'
                '588170\t\t\t200\t\t1.40\t1.50\t300.00\n'
                '002080\t中材科技\t股票\t100\t0\t34.00\t34.00\t3,400.00'
            ),
        }
        updated, preview = prepare_snapshot(cfg, data, now=NOW)
        self.assertTrue(preview['auto_cost_plans_enabled'])
        # Manual plan on existing holding 600000 is preserved untouched
        self.assertEqual(updated['trade_plans']['600000'], START['trade_plans']['600000'])
        self.assertEqual(preview['cost_levels']['600000']['action'], 'preserved_manual')
        # Newly added ETF 588170 gets tick-aligned 0.001 auto cost plan (-4% / +10% / +15%)
        etf_plan = updated['trade_plans']['588170']
        self.assertTrue(etf_plan['auto_cost_plan'])
        self.assertFalse(etf_plan['setup_verified'])
        self.assertTrue(etf_plan['legacy_exit_only'])
        self.assertEqual((etf_plan['entry_price'], etf_plan['stop_loss'], etf_plan['take_profit_1'], etf_plan['take_profit_2']),
                         (1.4, 1.344, 1.54, 1.61))
        # Re-bought stock 002080 replaces stale 35.6 stop_only plan with new cost-based stop/TP
        rebuy_plan = updated['trade_plans']['002080']
        self.assertTrue(rebuy_plan['auto_cost_plan'])
        self.assertEqual(preview['cost_levels']['002080']['action'], 'rebuilt_rebuy')
        self.assertEqual((rebuy_plan['entry_price'], rebuy_plan['stop_loss'], rebuy_plan['take_profit_1'], rebuy_plan['take_profit_2']),
                         (34.0, 32.3, 37.4, 39.1))
        # Idempotent on repeat
        again, repeated = prepare_snapshot(updated, data, now=NOW)
        self.assertTrue(repeated['duplicate'])
        self.assertEqual(repeated['cost_plan_changes'], [])
        self.assertEqual(again, updated)

        # Next sync via config preference (without explicit body flag): cost changes on 002080 & 588170 is sold out
        updated['broker_sync_preferences'] = {'auto_cost_plans': True}
        later = datetime.fromisoformat('2024-06-18T15:00:00+08:00')
        data2 = {
            'asof': '2024-06-18T14:55:00', 'available_cash': '1100', 'frozen_cash': 100, 'withdrawable_cash': 260,
            'total_assets': 8500, 'total_market_value': 7300, 'complete': True,
            'holdings_table': (
                '代码\t名称\t类型\t持仓\t可卖\t成本\t现价\t市值\n'
                '600000\t\t股票\t100\t100\t10.5\t11\t1,100.00\n'
                '002080\t中材科技\t股票\t200\t100\t31.00\t31.00\t6,200.00'
            ),
        }
        updated2, preview2 = prepare_snapshot(updated, data2, now=later)
        self.assertNotIn('588170', updated2['trade_plans'])
        self.assertEqual(preview2['cost_levels']['002080']['action'], 'updated')
        # Anti-averaging-down discipline: stop_loss stays locked at 32.3 (never lowered to 29.45)
        self.assertEqual(updated2['trade_plans']['002080']['stop_loss'], 32.3)
        self.assertTrue(updated2['trade_plans']['002080'].get('stop_floor_locked'))
        self.assertIn('破位补仓', updated2['trade_plans']['002080'].get('add_on_warning', ''))
        self.assertEqual(updated2['trade_plans']['002080']['take_profit_1'], 34.1)
        self.assertEqual(updated2['trade_plans']['002080']['take_profit_2'], 35.65)
        # Verify stop DOES ratchet upward when cost increases on an existing holding
        even_later = datetime.fromisoformat('2024-06-18T15:05:00+08:00')
        data3 = {
            **data2,
            'asof': '2024-06-18T15:02:00',
            'total_assets': 9500, 'total_market_value': 8300,
            'holdings_table': (
                '代码\t名称\t类型\t持仓\t可卖\t成本\t现价\t市值\n'
                '600000\t\t股票\t100\t100\t10.5\t11\t1,100.00\n'
                '002080\t中材科技\t股票\t200\t100\t36.00\t36.00\t7,200.00'
            ),
        }
        updated3, preview3 = prepare_snapshot(updated2, data3, now=even_later)
        self.assertEqual(updated3['trade_plans']['002080']['stop_loss'], 34.2)
        self.assertFalse(updated3['trade_plans']['002080'].get('stop_floor_locked', False))

        # Confirm route + manual override of auto_cost_plan via PUT /api/trade-plan
        with TemporaryDirectory() as folder:
            config_file = Path(folder) / 'config.json'
            config_file.write_text(json.dumps(cfg))
            client = create_app(Path(folder)).test_client()
            headers = {'X-CSRF-Token': CSRF}
            prev = client.post('/api/broker-snapshot/preview', json=data, headers=headers)
            self.assertEqual(prev.status_code, 200, prev.json)
            conf = client.post('/api/broker-snapshot/confirm', json={'token': prev.json['token'], 'data': data}, headers=headers)
            self.assertEqual(conf.status_code, 200, conf.json)
            self.assertIn('按买入成本自动更新止损/止盈位置', conf.json['message'])
            # User can manually override auto_cost_plan in PUT /api/trade-plan
            manual = client.put('/api/trade-plan', headers=headers, json={
                'code': '002080', 'entry_price': 34.0, 'stop_loss': 31.8, 'take_profit_1': 38.0,
                'take_profit_2': 40.0, 'legacy_exit_only': True, 'sector': '玻璃玻纤',
            })
            self.assertEqual(manual.status_code, 200, manual.json)
            saved = json.loads(config_file.read_text())
            self.assertNotIn('auto_cost_plan', saved['trade_plans']['002080'])
            self.assertEqual(saved['trade_plans']['002080']['stop_loss'], 31.8)


if __name__ == '__main__':
    main()
