"""Regression tests for all trading-assistant UX, OCR, CSV, premarket, discipline and TDX upgrades."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import action_center
from alert_journal import capture_rows, discipline_report, persist_cycle
from broker_screenshot_ocr import parse_screenshots
import intraday_monitor
from premarket_check import (
    build_premarket_check, confirm_unchanged_sellable, preopen_gap_check,
    scan_corporate_events, unchanged_holdings_for_sellable,
)
from strategy_runtime import CST, write
from tdx_bundle_builder import build_bundle_from_tdx, parse_tdx_day, parse_tdx_lc1
import trade_reconciliation as reconcile
from v1_backtest import run_backtest
from v1_backtest_data import MINUTE_ENDS
from web_dashboard import CSRF, create_app


NOW = datetime(2026, 11, 18, 10, 30, tzinfo=CST)


class TradingAssistantUpgradeTests(unittest.TestCase):
    def test_action_center_proximity_safety_distances_context_checklist_and_closeout(self):
        cfg = {
            'cash': 20000.0, 'frozen_cash': 0.0, 'baseline_equity': 50000.0, 'max_additional_loss': 1000.0,
            'positions': [
                {'code': '600001', 'name': '近止损股', 'type': 'stock', 'quantity': 200, 'cost': 10.0, 'sector': '电力'},
                {'code': '600002', 'name': '安全股', 'type': 'stock', 'quantity': 200, 'cost': 20.0, 'sector': '银行'},
            ],
            'trade_plans': {
                '600001': {'entry_price': 10.2, 'stop_loss': 9.96, 'take_profit_1': 11.0, 'take_profit_2': 11.5, 'sector': '电力'},
                '600002': {'entry_price': 20.2, 'stop_loss': 18.0, 'take_profit_1': 24.0, 'take_profit_2': 26.0, 'sector': '银行'},
            },
            'strategy_v1': {'enabled': True, 'exit_mode': 'price_first'},
        }
        near_time = datetime(2026, 11, 18, 14, 48, tzinfo=CST)
        state = {
            'mode': 'live', 'calendar_ok': True, 'market_session': True,
            'fetch_finished_at': near_time.isoformat(),
            'quote_health': {'all_held_usable': True, 'block_trade_signals': False, 'provider_timestamps_verified': True},
            'risk': {'valid': True, 'equity': 26000.0},
            'market_context': {'indices': [{'name': '沪深300', 'pct': -0.85}]},
            'sectors': [{'name': '电力设备', 'pct': -1.42}],
            'quotes': [
                {'code': '600001', 'price': 10.00, 'source_timestamp': near_time.isoformat(), 'limit_status_verified': True},
                {'code': '600002', 'price': 21.00, 'source_timestamp': near_time.isoformat(), 'limit_status_verified': True},
            ],
            'trade_signals': [
                {'id': 'a' * 20, 'code': '600002', 'name': '安全股', 'category': 'reduce', 'trigger': 'stop',
                 'level': 21.0, 'price': 21.0, 'shares': 200, 'reason': '测试触发止损'},
            ],
        }
        book = {
            'revision': 'r1',
            'availability': {
                '600001': {'date': '2026-11-18', 'available_quantity': 200, 'base_quantity': 200, 'confirmed_at': near_time.isoformat()},
                '600002': {'date': '2026-11-18', 'available_quantity': 200, 'base_quantity': 200, 'confirmed_at': near_time.isoformat()},
            },
            'cycles': [],
        }
        result = action_center.build_actions(cfg, state, book, now=near_time)
        cards = {c['code']: c for c in result['cards']}
        # 600001 is 0.40% above stop (<= 0.5%) -> near warning
        self.assertIn('固定止损', cards['600001']['near_triggers'])
        self.assertEqual(cards['600001']['label'], '临近预警')
        self.assertEqual(cards['600001']['sector_context']['index_pct'], -0.85)
        self.assertEqual(cards['600001']['sector_context']['sector_pct'], -1.42)
        # 600002 triggered stop -> copyable order checklist & 14:45 closeout item
        self.assertIn('卖出 600002 安全股', cards['600002']['order_checklist'])
        self.assertIn('200 股/份', cards['600002']['order_checklist'])
        self.assertEqual(result['safety_distances'][0]['code'], '600002')
        self.assertTrue(result['safety_distances'][1]['near_stop'])
        self.assertTrue(any(item['code'] == '600002' for item in result['closeout_checklist']))

    def test_voice_notice_only_speaks_for_urgent_alerts_with_sound(self):
        with patch('intraday_monitor.platform.system', return_value='Darwin'), \
                patch('intraday_monitor.subprocess.Popen') as popen:
            self.assertTrue(intraday_monitor.voice_notice(
                {'code': '600001', 'name': '测试股', 'kind': '固定止损', 'trigger': 'stop', 'sound': True}
            ))
            self.assertEqual(popen.call_count, 1)
            self.assertEqual(popen.call_args[0][0][0], 'say')
            # Sound disabled or non-urgent or test popup should not speak
            self.assertFalse(intraday_monitor.voice_notice(
                {'code': '600001', 'name': '测试股', 'kind': '固定止损', 'trigger': 'stop', 'sound': False}
            ))
            self.assertFalse(intraday_monitor.voice_notice(
                {'code': '600001', 'name': '测试股', 'kind': '买入观察', 'trigger': 'v1_entry', 'sound': True}
            ))
            self.assertFalse(intraday_monitor.voice_notice(
                {'code': 'PORT', 'name': '全账户', 'kind': '测试', 'test': True, 'sound': True}
            ))
            self.assertEqual(popen.call_count, 1)

    def test_ocr_dynamic_header_alignment_handles_shifted_columns(self):
        # Shift columns significantly from legacy (.42/.68/.93) to (.35/.58/.82)
        boxes = [
            {'text': '总资产', 'x': 0.14, 'y': 0.10}, {'text': '50000.00', 'x': 0.14, 'y': 0.128},
            {'text': '总市值', 'x': 0.14, 'y': 0.17}, {'text': '10000.00', 'x': 0.14, 'y': 0.198},
            {'text': '可用', 'x': 0.45, 'y': 0.17}, {'text': '40000.00', 'x': 0.45, 'y': 0.198},
            # Shifted table headers
            {'text': '名称/市值', 'x': 0.12, 'y': 0.30},
            {'text': '浮动盈亏', 'x': 0.35, 'y': 0.30},
            {'text': '持仓/可用', 'x': 0.58, 'y': 0.30},
            {'text': '成本/现价', 'x': 0.82, 'y': 0.30},
            # Row aligned to shifted headers
            {'text': '国电南瑞', 'x': 0.12, 'y': 0.36},
            {'text': '10000.00', 'x': 0.12, 'y': 0.382},
            {'text': '+500.00', 'x': 0.35, 'y': 0.36},
            {'text': '500', 'x': 0.58, 'y': 0.36},
            {'text': '400', 'x': 0.58, 'y': 0.382},
            {'text': '19.000', 'x': 0.82, 'y': 0.36},
            {'text': '20.000', 'x': 0.82, 'y': 0.382},
        ]
        parsed = parse_screenshots([boxes], {'国电南瑞': ('600406', 'stock')})
        self.assertEqual(parsed['total_assets'], '50000.00')
        self.assertEqual(parsed['available_cash'], '40000.00')
        self.assertEqual(len(parsed['positions']), 1)
        pos = parsed['positions'][0]
        self.assertEqual((pos['code'], pos['quantity'], pos['available_quantity']), ('600406', '500', '400'))
        self.assertEqual((pos['cost'], pos['screenshot_price'], pos['broker_floating_pnl']), ('19.000', '20.000', '+500.00'))

    def test_broker_csv_supports_split_date_time_aliases_and_fee_components(self):
        csv_text = (
            '合同编号,成交日期,成交时间,股票代码,股票名称,业务名称,成交数量,成交均价,净佣金,印花税,过户费\n'
            'HT001,20261118,09:46:12,SH600406,国电南瑞,证券买入,100,20.00,5.00,0,0.02\n'
            'HT002,2026/11/18,14:10:05,sz000001,平安银行,证券卖出,200,10.00,5.00,1.00,0.02\n'
            'CF001,2026-11-18,09:05:00,,,银证转入,,,,,\n'
        )
        rows = reconcile.csv_events(csv_text)
        self.assertEqual(len(rows), 3)
        ev0 = reconcile.normalize(rows[0], datetime(2026, 11, 18, 15, 0, tzinfo=CST), imported=True)
        self.assertEqual((ev0['code'], ev0['side'], ev0['fee']), ('600406', 'buy', 5.02))
        self.assertEqual(ev0['date'], '2026-11-18')
        ev1 = reconcile.normalize(rows[1], datetime(2026, 11, 18, 15, 0, tzinfo=CST), imported=True)
        self.assertEqual((ev1['code'], ev1['side'], ev1['fee']), ('000001', 'sell', 6.02))
        self.assertEqual(rows[2]['side'], '银证转入')

    def test_premarket_check_unchanged_sellable_gap_cancel_and_events(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            out = root / 'output'
            out.mkdir()
            cfg = {
                'cash': 50000.0, 'baseline_equity': 80000.0, 'max_additional_loss': 1000.0,
                'positions': [
                    {'code': '600001', 'name': '老仓股', 'type': 'stock', 'quantity': 300, 'cost': 10.0, 'baseline_price': 10.0},
                    {'code': '600002', 'name': '今买股', 'type': 'stock', 'quantity': 100, 'cost': 20.0, 'baseline_price': 20.0},
                ],
                'watchlist': [{'code': '600003', 'name': '高开股', 'type': 'stock'}],
                'trade_plans': {
                    '600002': {'buy_date': '2026-11-18'},
                    '600003': {'setup_verified': True, 'valid_on': '2026-11-18', 'entry_price': 15.00},
                },
                'reconciled_trades': [],
            }
            (root / 'config.json').write_text(json.dumps(cfg), encoding='utf-8')
            at_926 = datetime(2026, 11, 18, 9, 26, tzinfo=CST)
            eligible = unchanged_holdings_for_sellable(cfg, {'availability': {}, 'cycles': []}, now=at_926)
            self.assertEqual([r['code'] for r in eligible], ['600001'])
            res = confirm_unchanged_sellable(out, cfg, ['600001'], now=at_926)
            self.assertTrue(res['ok'])
            # Already confirmed -> no longer offered
            t_book = json.loads((out / 't_ledger.json').read_text(encoding='utf-8'))
            self.assertEqual(unchanged_holdings_for_sellable(cfg, t_book, now=at_926), [])
            # 9:25 gap filter
            quotes = [{'code': '600003', 'open': 15.30, 'name': '高开股'}]
            self.assertEqual(preopen_gap_check(cfg, quotes, now=datetime(2026, 11, 18, 9, 24, tzinfo=CST)), [])
            gaps = preopen_gap_check(cfg, quotes, now=at_926)
            self.assertEqual(len(gaps), 1)
            self.assertEqual(gaps[0]['code'], '600003')
            # Corporate events fetcher & graceful fallback
            events = scan_corporate_events(['600001'], now=at_926,
                                           fetcher=lambda codes, d: [{'code': '600001', 'kind': '分红除权提示', 'detail': '今日除权'}])
            self.assertEqual(len(events), 1)
            self.assertEqual(scan_corporate_events(['600001'], now=at_926, fetcher=lambda c, d: (_ for _ in ()).throw(RuntimeError('offline'))), [])
            # Web API CSRF protection
            client = create_app(root).test_client()
            self.assertEqual(client.get('/api/premarket-check').status_code, 200)
            self.assertEqual(client.post('/api/premarket-check/confirm-sellable', json={'codes': ['600001']}).status_code, 403)

    def test_discipline_report_measures_execution_rate_and_behavioral_slippage(self):
        with TemporaryDirectory() as folder:
            out = Path(folder)
            at = datetime(2026, 11, 18, 10, 0, tzinfo=CST)
            sig_sell = {'id': 'd' * 20, 'code': '600001', 'name': '止损测试', 'title': '固定止损',
                        'kind': '固定止损', 'trigger': 'stop', 'reason': '跌破止损',
                        'price': 10.00, 'level': 10.00, 'category': 'reduce', 'shares': 200, 'side': 'sell'}
            sig_buy = {'id': 'e' * 20, 'code': '600002', 'name': '买入测试', 'title': 'V1买入',
                       'kind': 'V1买入', 'trigger': 'v1_entry', 'reason': '突破区间',
                       'price': 20.00, 'level': 19.95, 'category': 'add', 'shares': 100, 'side': 'buy'}
            rows = capture_rows([], [sig_sell, sig_buy], {
                '600001': {'source_timestamp': at.isoformat()},
                '600002': {'source_timestamp': at.isoformat()},
            }, {}, now=at, source='测试', config_hash='h1')
            persist_cycle(out, rows, now=at)
            # Sold 0.10 lower than trigger -> +20.0 adverse behavioral slippage; buy was missed
            trades = [{'id': 't1', 'code': '600001', 'side': 'sell', 'date': '2026-11-18',
                       'executed_at': (at + timedelta(minutes=5)).isoformat(),
                       'quantity': 200, 'price': 9.90, 'fee': 5.0, 'alert_id': 'd' * 20}]
            write(out / 'strategy_reviews.json', [
                {'code': '600001', 'opened_on': '2026-11-10', 'closed_on': '2026-11-18', 'net_pnl': 300.0, 'violation': False},
                {'code': '600002', 'opened_on': '2026-11-11', 'closed_on': '2026-11-18', 'net_pnl': -180.0, 'violation': True},
            ])
            report = discipline_report(out, trades, days=30, now=datetime(2026, 11, 18, 16, 0, tzinfo=CST))
            self.assertEqual(report['actionable_alerts'], 2)
            self.assertEqual(report['executed_alerts'], 1)
            self.assertEqual(report['execution_rate_pct'], 50.0)
            self.assertEqual(report['behavioral_slippage_amount'], 20.0)
            self.assertAlmostEqual(report['avg_behavioral_slippage_pct'], 1.0, places=3)
            self.assertEqual(report['rule_adherence']['compliant']['net_pnl'], 300.0)
            self.assertEqual(report['rule_adherence']['violated']['net_pnl'], -180.0)

    def test_tdx_bundle_builder_parses_binary_day_and_lc1_and_runs_backtest(self):
        with TemporaryDirectory() as folder:
            tdx = Path(folder)
            lday = tdx / 'vipdoc' / 'sh' / 'lday'
            minline = tdx / 'vipdoc' / 'sh' / 'minline'
            lday.mkdir(parents=True)
            minline.mkdir(parents=True)

            # Build 142 weekdays ending 2024-06-18
            days = []
            cur = datetime(2024, 6, 18).date()
            while len(days) < 142:
                if cur.weekday() < 5:
                    days.append(cur)
                cur -= timedelta(days=1)
            days.reverse()

            bench_bytes = bytearray()
            stock_bytes = bytearray()
            for idx, d in enumerate(days):
                day_int = d.year * 10000 + d.month * 100 + d.day
                bp = (3500 + 3 * idx) * 100
                bench_bytes += struct.pack('<IIIIIfII', day_int, bp, bp + 1100, bp - 1100, bp, 1e9, 3000000, 0)
                base = 1000 + idx
                pullback = 136 <= idx <= 138
                o = base
                h = base + 5
                l = base - (13 if pullback else 5)
                c = base
                vol = 12000000 if pullback else 20000000
                if idx == 139:
                    c, h, vol = 1151, 1156, 40000000
                elif idx == 140:
                    o, h, l, c = 1153, 1157, 1153, 1157
                elif idx == 141:
                    o, h, l, c = 1157, 1240, 1157, 1240
                stock_bytes += struct.pack('<IIIIIfII', day_int, o, h, l, c, 2e8, vol, 0)

            (lday / 'sh000300.day').write_bytes(bench_bytes)
            (lday / 'sh600000.day').write_bytes(stock_bytes)

            # Write .lc1 for last 2 sessions
            lc1_bytes = bytearray()
            for d, opening, target_px in ((days[140], 11.53, 11.57), (days[141], 11.57, 12.40)):
                raw_date = (d.year - 2004) * 2048 + d.month * 100 + d.day
                px = opening
                for label in MINUTE_ENDS:
                    hh, mm = map(int, label.split(':'))
                    o = px
                    if label == '09:45':
                        px = target_px
                    lc1_bytes += struct.pack('<HHfffffII', raw_date, hh * 60 + mm,
                                             o, max(o, px), min(o, px), px, 150000.0 * px, 150000, 0)
            (minline / 'sh600000.lc1').write_bytes(lc1_bytes)

            self.assertEqual(len(parse_tdx_day(lday / 'sh600000.day')), 142)
            lc1_parsed = parse_tdx_lc1(minline / 'sh600000.lc1')
            self.assertEqual(len(lc1_parsed[days[140].isoformat()]), len(MINUTE_ENDS))

            signal_day = days[139].isoformat()
            reviews = {'600000': {signal_day: {
                'name': '通达信样本', 'sector': '银行', 'recorded_at': f'{signal_day}T15:04:00+08:00',
                'sources': ['本地归档'], 'fundamentals_ok': True, 'event_clear': True,
                'corporate_action_clear': True, 'resistance_clear': True,
            }}}
            bundle = build_bundle_from_tdx(tdx, ['600000'], reviews=reviews, assume_corporate_action_clear=True)
            self.assertFalse(bundle['demo'])
            self.assertEqual(bundle['price_basis'], 'raw')
            self.assertEqual(len(bundle['input_digests']), 3)
            result = run_backtest(bundle, days[140].isoformat(), days[141].isoformat())
            self.assertEqual([f['reason'] for f in result['fills']], ['breakout', 'take_profit_1'])
            self.assertTrue(result['summary']['execution_coverage_complete'])


if __name__ == '__main__':
    unittest.main()
