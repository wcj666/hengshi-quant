"""Regression tests for Top 3 architecture upgrades:
1. Multi-source failover & circuit breaker (data_source_failover + asset_history)
2. Full-market breadth & sector RS ranking feeding V2 market_regime (market_breadth)
3. QuantStats / Walk-Forward backtest analytics & /api/backtest/analytics
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd

import asset_history
from backtest_analytics import build_analytics
from data_source_failover import HISTORY_FAILOVER, SourceFailoverRegistry
from market_breadth import breadth_for_regime, compute_market_breadth, enrich_sector_rs, save_breadth
import strategy_runtime
from v1_backtest_report import summarize
import web_dashboard

CST = ZoneInfo('Asia/Shanghai')


def _sample_bars(n=10, base=20.0):
    dates = pd.bdate_range(end='2026-11-30', periods=n)
    return pd.DataFrame({
        'date': dates,
        'open': [base + i * 0.1 for i in range(n)],
        'high': [base + i * 0.1 + 0.3 for i in range(n)],
        'low': [base + i * 0.1 - 0.3 for i in range(n)],
        'close': [base + i * 0.1 + 0.05 for i in range(n)],
        'volume': [100_000] * n,
    })


class Top3UpgradesTests(unittest.TestCase):
    def setUp(self):
        HISTORY_FAILOVER.reset()

    def tearDown(self):
        HISTORY_FAILOVER.reset()

    def test_failover_circuit_breaker_and_four_tier_fallback(self):
        reg = SourceFailoverRegistry(failure_threshold=2, cooldown_seconds=60.0)
        calls = []

        def primary_fail():
            calls.append('p1')
            raise ConnectionError('rate limited')

        def backup_ok():
            calls.append('p2')
            return 'ok_data'

        # Two failures open the circuit breaker on p1
        res1, meta1 = reg.execute([('p1', '主源', primary_fail), ('p2', '备源', backup_ok)], now_mono=100.0)
        self.assertEqual(res1, 'ok_data')
        self.assertTrue(meta1['degraded'])
        res2, _ = reg.execute([('p1', '主源', primary_fail), ('p2', '备源', backup_ok)], now_mono=105.0)
        self.assertEqual(res2, 'ok_data')
        self.assertTrue(reg.is_circuit_open('p1', now_mono=110.0))

        # During cooldown, p1 is skipped completely without wasting a call
        calls.clear()
        res3, meta3 = reg.execute([('p1', '主源', primary_fail), ('p2', '备源', backup_ok)], now_mono=120.0)
        self.assertEqual(res3, 'ok_data')
        self.assertEqual(calls, ['p2'])
        self.assertIn('p1', meta3['skipped'])

        # Health snapshot reports circuit_open and failover trace
        snap = reg.health_snapshot(now_mono=120.0)
        p1_stat = next(p for p in snap['providers'] if p['name'] == 'p1')
        self.assertEqual(p1_stat['status'], 'circuit_open')
        self.assertGreater(p1_stat['cooldown_remaining_seconds'], 0)
        self.assertTrue(snap['recent_failovers'])

        # End-to-end 4th tier fallback to Sina when Tencent + Eastmoney fail
        sina_df = _sample_bars(5, base=35.0)
        with (patch.object(asset_history, 'tencent_history', side_effect=TimeoutError('tx down')),
              patch('app.eastmoney_stock_history', side_effect=RuntimeError('em blocked')),
              patch('akshare.stock_zh_a_daily', return_value=sina_df) as sina_call):
            df = asset_history.history_by_asset('600406', 'stock', '20261101', '20261130')
            self.assertEqual(sina_call.call_args.kwargs['symbol'], 'sh600406')
            self.assertEqual(df.attrs.get('provider'), 'sina_stock')
            self.assertTrue(df.attrs.get('degraded'))
            self.assertEqual(df.attrs.get('source'), '新浪前复权日K')

    def test_market_breadth_sector_rs_and_v2_regime_integration(self):
        # 100 normal stocks: 30 advancing (weak breadth 30% < 45%) + 2 ST excluded + 1 suspended excluded
        rows = []
        for i in range(100):
            code = f'60{i:04d}'
            pct = 4.0 if i < 10 else (1.0 if i < 30 else (-4.0 if i < 55 else -1.0))
            if i == 0:
                pct = 10.0  # limit up
            if i == 99:
                pct = -10.0  # limit down
            rows.append({'code': code, 'name': f'测试股{i}', 'price': 15.0, 'pct': pct, 'amount': 5e7})
        rows.append({'code': '609001', 'name': '*ST退市', 'price': 2.0, 'pct': 5.0, 'amount': 1e7})
        rows.append({'code': '609002', 'name': '停牌股', 'price': 10.0, 'pct': 0.0, 'amount': 0.0})
        universe = pd.DataFrame(rows)

        breadth = compute_market_breadth(universe, asof='2026-11-30', mode='live', benchmark_pct=0.8)
        self.assertTrue(breadth['valid'])
        self.assertEqual(breadth['total_count'], 100)
        self.assertEqual(breadth['advancing_count'], 30)
        self.assertEqual(breadth['advancing_pct'], 30.0)
        self.assertEqual(breadth['limit_up_count'], 1)
        self.assertEqual(breadth['limit_down_count'], 1)
        self.assertEqual(breadth['breadth_tier'], 'weak')

        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            save_breadth(out, breadth)
            # Same day matches; different benchmark date is rejected as stale
            val_ok, meta_ok = breadth_for_regime(out, '2026-11-30')
            self.assertEqual(val_ok, 30.0)
            self.assertFalse(meta_ok['stale_for_benchmark'])
            val_stale, meta_stale = breadth_for_regime(out, '2026-12-01')
            self.assertIsNone(val_stale)
            self.assertTrue(meta_stale['stale_for_benchmark'])

            # Sector RS ranking accumulates across days
            sec1 = pd.DataFrame([
                {'name': '半导体', 'pct': 3.2, 'up': 40, 'down': 10, '上涨占比%': 80.0, '板块强度分': 35.9},
                {'name': '银行', 'pct': -0.2, 'up': 10, 'down': 30, '上涨占比%': 25.0, '板块强度分': -12.6},
            ])
            r1 = enrich_sector_rs(sec1, benchmark_pct=0.8, output=out, asof='2026-11-28', mode='live')
            self.assertEqual(float(r1.iloc[0]['相对沪深300(RS%)']), 2.4)
            r2 = enrich_sector_rs(sec1, benchmark_pct=0.5, output=out, asof='2026-11-30', mode='live')
            self.assertEqual(r2.iloc[0]['name'], '半导体')
            self.assertEqual(float(r2.iloc[0]['近5日RS%']), 5.1)  # 2.4 + 2.7

            (out / 'strategy_calendar.json').write_text(json.dumps({'verified': True, 'dates': ['2026-11-30']}))
            # V2 market_regime detects narrow rally: strong bull index + weak breadth (30%) -> weak_rebound!
            dates = pd.bdate_range(end='2026-11-30', periods=80)
            bench_rows = [
                {'date': d.strftime('%Y-%m-%d'), 'open': 3500 + i * 5.0, 'high': 3510 + i * 5.0,
                 'low': 3490 + i * 5.0, 'close': 3505 + i * 5.0, 'volume': 1e8}
                for i, d in enumerate(dates)
            ]
            ev_dir = out / 'strategy_evidence'
            ev_dir.mkdir(parents=True, exist_ok=True)
            (ev_dir / 'benchmark.json').write_text(json.dumps({'history': bench_rows}), encoding='utf-8')
            cfg = {'positions': [], 'cash': 100000.0, 'strategy_v1': {'enabled': True, 'regime_sizing': True, 'vol_target_pct': 15.0}}
            acct = strategy_runtime.get_account(out, cfg, now=datetime(2026, 11, 30, 15, 30, tzinfo=CST))
            self.assertEqual(acct['market_regime']['regime'], 'weak_rebound')
            self.assertEqual(acct['market_regime']['breadth_pct'], 30.0)
            self.assertEqual(acct['market_regime']['exposure_cap_pct'], 30.0)

    def test_quantstats_analytics_walk_forward_and_api_endpoints(self):
        # 45 trading days spanning 3 calendar months with a clear drawdown & recovery episode
        start = date(2026, 9, 1)
        curve = []
        eq = 100_000.0
        deltas = [0.008, 0.006, 0.005, -0.015, -0.020, -0.010, 0.012, 0.015, 0.018, 0.007] * 5
        d = start
        idx = 0
        while len(curve) < 45:
            if d.weekday() < 5:
                eq = round(eq * (1.0 + deltas[idx]), 2)
                curve.append({'date': d.isoformat(), 'equity': eq, 'cash': round(eq * 0.5, 2),
                              'positions': 1, 'missing_marks': 0})
                idx += 1
            d += timedelta(days=1)

        trades = [{'net_pnl': 500.0, 'gross_pnl': 520.0, 'net_r': 1.5, 'type': 'stock'}] * 7 + \
                 [{'net_pnl': -250.0, 'gross_pnl': -230.0, 'net_r': -0.8, 'type': 'stock'}] * 5
        analytics = build_analytics(100_000.0, curve, trades)
        self.assertEqual(len(analytics['underwater']), 45)
        self.assertTrue(all(pt['drawdown_pct'] <= 0 for pt in analytics['underwater']))
        self.assertGreaterEqual(len(analytics['drawdown_episodes']), 1)
        self.assertTrue(analytics['drawdown_episodes'][0]['recovered'])
        self.assertGreaterEqual(len(analytics['monthly_returns']), 1)
        self.assertIsNotNone(analytics['risk']['sortino_ratio'])
        self.assertIsNotNone(analytics['risk']['var_95_pct'])
        self.assertIsNotNone(analytics['risk']['cvar_95_pct'])
        self.assertLessEqual(analytics['risk']['cvar_95_pct'], analytics['risk']['var_95_pct'])
        self.assertIsNotNone(analytics['risk']['half_kelly_pct'])
        self.assertGreaterEqual(analytics['walk_forward']['window_count'], 3)

        # summarize() integrates new analytics metrics seamlessly
        summary = summarize(100_000.0, curve, [], trades, ['600000'], [])
        self.assertIsNotNone(summary['sortino_ratio'])
        self.assertIsNotNone(summary['var_95_pct'])
        self.assertIsNotNone(summary['analytics'])

        # Web endpoints: /api/data-sources, /api/market-breadth, /api/backtest/analytics?ablation=demo
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cfg = {
                'baseline_equity': 100_000.0, 'baseline_date': '2026-11-01',
                'max_additional_loss': 1000.0, 'cash': 100_000.0,
                'positions': [], 'watchlist': [], 'strategy_v1': {'enabled': True},
            }
            (folder / 'config.json').write_text(json.dumps(cfg), encoding='utf-8')
            app = web_dashboard.create_app(folder)
            client = app.test_client()
            hdr = {'Host': '127.0.0.1:8765'}

            r_ds = client.get('/api/data-sources', headers=hdr)
            self.assertEqual(r_ds.status_code, 200)
            self.assertIn('providers', r_ds.get_json())

            r_mb = client.get('/api/market-breadth', headers=hdr)
            self.assertEqual(r_mb.status_code, 200)
            self.assertFalse(r_mb.get_json()['valid'])

            r_val_page = client.get('/backtest/validation', headers=hdr)
            self.assertEqual(r_val_page.status_code, 200)
            html = r_val_page.get_data(as_text=True)
            self.assertIn('id="analytics-underwater-svg"', html)
            self.assertIn('id="ablation-panel"', html)

            r_ab = client.get('/api/backtest/analytics?ablation=demo', headers=hdr)
            self.assertEqual(r_ab.status_code, 200)
            body = r_ab.get_json()
            self.assertTrue(body['demo'])
            self.assertEqual(len(body['ablation']['variants']), 6)
            keys = [v['key'] for v in body['ablation']['variants']]
            self.assertIn('baseline_v1', keys)
            self.assertIn('modern_v2_dynamic', keys)

    def test_live_v2_breakeven_trailing_ema10_proximity_and_raise_stop_api(self):
        from strategy_setup import exit_review
        from trade_levels import breakeven_stop_estimate
        from trade_signals import build_signals

        # Build completed daily bars where EMA10 is ~22.5
        dates = pd.bdate_range(end='2026-11-30', periods=30)
        hist = pd.DataFrame({
            'date': dates,
            'open': [21.5 + i * 0.05 for i in range(30)],
            'high': [21.8 + i * 0.05 for i in range(30)],
            'low': [21.2 + i * 0.05 for i in range(30)],
            'close': [21.6 + i * 0.05 for i in range(30)],
            'volume': [100_000] * 30,
        })
        cfg = {
            'baseline_equity': 100_000.0, 'baseline_date': '2026-11-01',
            'max_additional_loss': 1000.0, 'cash': 80_000.0,
            'positions': [{'code': '600406', 'name': '国电南瑞', 'type': 'stock', 'quantity': 200,
                           'cost': 20.0, 'baseline_price': 20.0, 'sector': '电力设备'}],
            'watchlist': [],
            'strategy_v1': {'enabled': True, 'exit_mode': 'price_first', 'breakeven_r': 1.2, 'trailing_mode': 'ema10'},
            'trade_plans': {'600406': {
                'strategy_version': '1.0', 'sector': '电力设备', 'entry_price': 20.0, 'actual_entry': 20.0,
                'initial_stop_loss': 19.0, 'stop_loss': 19.0, 'take_profit_1': 22.0, 'take_profit_2': 25.0,
                'initial_quantity': 400, 'tp1_sold_quantity': 200,
            }},
        }
        # 1) Before 14:45: dipping below EMA10 (~22.85) only adds pending hint, does NOT trigger exit
        early = datetime(2026, 12, 1, 14, 30, tzinfo=CST)
        calendar = [*dates.strftime('%Y-%m-%d'), '2026-12-01']
        rev_early = exit_review(cfg, cfg['positions'][0], cfg['trade_plans']['600406'], 22.2,
                                history=hist, trading_dates=calendar, now=early)
        self.assertEqual(rev_early['action'], 'hold')
        self.assertIsNotNone(rev_early['trailing_level'])
        self.assertTrue(any('14:45后' in p for p in rev_early['pending']))

        # 2) At 14:46: below EMA10 triggers trailing_ema10 sell signal
        late = datetime(2026, 12, 1, 14, 46, tzinfo=CST)
        rev_late = exit_review(cfg, cfg['positions'][0], cfg['trade_plans']['600406'], 22.2,
                               history=hist, trading_dates=calendar, now=late)
        self.assertEqual(rev_late['trigger'], 'trailing_ema10')
        self.assertEqual(rev_late['action'], 'exit')
        quotes = {'600406': {'name': '国电南瑞', 'price': 22.2,
                             'source_timestamp': late.isoformat(), 'strategy_exit': rev_late}}
        sigs = build_signals(cfg, quotes, {}, trading_day='2026-12-01', market_session=True, calendar_ok=True, now=late)
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0]['trigger'], 'trailing_ema10')
        self.assertEqual(sigs[0]['priority'], 'high')
        stale = exit_review(cfg, cfg['positions'][0], cfg['trade_plans']['600406'], 22.2,
                            history=hist.iloc[:-1], trading_dates=calendar, now=late)
        self.assertIsNone(stale['trigger'])
        self.assertTrue(any('最近完整交易日' in p for p in stale['pending']))
        plan = cfg['trade_plans']['600406']
        stopped_stale = exit_review(cfg, cfg['positions'][0], plan, 19.9, history=hist.iloc[:-1],
                                    trading_dates=calendar, now=late)
        self.assertEqual(stopped_stale['trigger'], 'stop')
        above_tp2 = exit_review(cfg, cfg['positions'][0], plan, 25.1,
                                history=hist, trading_dates=calendar, now=late)
        self.assertNotIn(above_tp2['action'], {'reduce', 'exit'})
        partially_sold = {**plan, 'tp1_sold_quantity': 100}
        jump = exit_review(cfg, {**cfg['positions'][0], 'quantity': 300}, partially_sold, 25.1,
                           history=hist, trading_dates=calendar, now=late)
        self.assertEqual((jump['trigger'], jump['quantity']), ('take_profit_1', 100))
        fixed = {**cfg, 'strategy_v1': {**cfg['strategy_v1'], 'trailing_mode': 'fixed'}}
        self.assertEqual(exit_review(fixed, cfg['positions'][0], plan, 25.1, now=late)['trigger'],
                         'take_profit_2')

        # 3) Floating profit >= 1.2R (without TP1 sold yet) emits breakeven_raise signal
        cfg_be = json.loads(json.dumps(cfg))
        cfg_be['trade_plans']['600406']['tp1_sold_quantity'] = 0
        now_be = datetime(2026, 12, 1, 10, 30, tzinfo=CST)
        q_be = {'600406': {'name': '国电南瑞', 'price': 21.3, 'source_timestamp': now_be.isoformat()}}
        sigs_be = build_signals(cfg_be, q_be, {}, trading_day='2026-12-01', market_session=True, calendar_ok=True, now=now_be)
        self.assertEqual([s['trigger'] for s in sigs_be], ['breakeven_raise'])
        estimate = breakeven_stop_estimate(cfg_be, cfg_be['positions'][0], cfg_be['trade_plans']['600406'])
        price = estimate['price']
        self.assertGreater(price, 20.04)
        self.assertEqual(sigs_be[0]['raise_stop_to'], price)
        self.assertIn('费用预留估算', sigs_be[0]['reason'])
        after_peak = exit_review(cfg_be, cfg_be['positions'][0], cfg_be['trade_plans']['600406'],
                                 21.19, now=now_be, observed_peak=21.3)
        self.assertEqual(after_peak['raise_stop_to'], price)

        # 4) Near stop (within 0.6%) emits near_stop proactive warning
        q_near = {'600406': {'name': '国电南瑞', 'price': 19.08, 'source_timestamp': now_be.isoformat()}}
        sigs_near = build_signals(cfg_be, q_near, {}, trading_day='2026-12-01', market_session=True, calendar_ok=True, now=now_be)
        self.assertEqual([s['trigger'] for s in sigs_near], ['near_stop'])

        # 5) POST /api/trade-plan/600406/raise-stop safely raises stop and rejects lowering
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'config.json').write_text(json.dumps(cfg_be, ensure_ascii=False), encoding='utf-8')
            app = web_dashboard.create_app(folder)
            client = app.test_client()
            hdr = {'Host': '127.0.0.1:8765', 'X-CSRF-Token': web_dashboard.CSRF}
            r_bad = client.post('/api/trade-plan/600406/raise-stop', json={'stop_loss': 18.5}, headers=hdr)
            self.assertEqual(r_bad.status_code, 400)
            # A pre-TP1 raise cannot turn an arbitrary inverted price ladder valid.
            r_arbitrary = client.post('/api/trade-plan/600406/raise-stop', json={'stop_loss': 21.0}, headers=hdr)
            self.assertEqual(r_arbitrary.status_code, 400)
            r_target = client.post('/api/trade-plan/600406/raise-stop', json={'stop_loss': 22.0}, headers=hdr)
            self.assertEqual(r_target.status_code, 400)
            r_ok = client.post('/api/trade-plan/600406/raise-stop', json={'stop_loss': price}, headers=hdr)
            self.assertEqual(r_ok.status_code, 200)
            saved = json.loads((folder / 'config.json').read_text(encoding='utf-8'))
            plan = saved['trade_plans']['600406']
            self.assertEqual(plan['stop_loss'], price)
            self.assertEqual(plan['initial_stop_loss'], 19.0)
            self.assertEqual(plan['tp1_sold_quantity'], 0)
            self.assertTrue(plan['breakeven_stop_raised'])
            from trade_levels import make_levels
            levels = make_levels(saved, '600406', position=saved['positions'][0], price=21.3)
            self.assertTrue(levels['fixed'])
            self.assertTrue(levels['valid_order'])
            self.assertTrue(levels['raised_stop'])
            from close_review import build_close_review
            snapshot = {'asof': '2026-12-01T15:30:00+08:00', 'available_cash': 80000.0,
                        'positions': [{**saved['positions'][0], 'available_quantity': 200}]}
            quote = {'600406': {'price': 21.3, 'previous_close': 21.0,
                               'source_timestamp': snapshot['asof']}}
            review = build_close_review(saved, snapshot, quote, data_verified=True)
            fixed_exit = review['positions'][0]['fixed_exit']
            self.assertEqual(fixed_exit['status'], '固定退出条件未触发')
            self.assertEqual(fixed_exit['stop_loss'], price)
            quote['600406']['price'] = 20.0
            stopped = build_close_review(saved, snapshot, quote, data_verified=True)
            self.assertEqual(stopped['positions'][0]['fixed_exit']['trigger'], 'stop')
            r_lower = client.post('/api/trade-plan/600406/raise-stop', json={'stop_loss': 20.02}, headers=hdr)
            self.assertEqual(r_lower.status_code, 400)
            self.assertEqual(json.loads((folder / 'config.json').read_text())['trade_plans']['600406']['stop_loss'], price)
            # The explicit adoption flag never accepts a different price, a lost
            # original risk record, or reversed targets.
            for changes in ({'breakeven_stop_raised': False}, {'stop_loss': 21.0},
                            {'initial_stop_loss': 21.0}, {'take_profit_2': 21.0}):
                invalid = json.loads(json.dumps(saved))
                invalid['trade_plans']['600406'].update(changes)
                rejected = make_levels(invalid, '600406', position=invalid['positions'][0], price=21.3)
                self.assertFalse(rejected['valid_order'])

    def test_sector_snapshot_failover_to_ths_and_sina(self):
        import phase2
        ths_df = pd.DataFrame([{'板块': '小金属', '涨跌幅': 2.8, '上涨家数': 21, '下跌家数': 9, '领涨股': '北方稀土', '领涨股-涨跌幅': 10.0}])
        with patch('akshare.stock_board_industry_summary_ths', return_value=ths_df):
            df, desc = phase2.sector_snapshot('live', use_eastmoney=False)
            self.assertIn('同花顺', desc)
            self.assertEqual(df.iloc[0]['name'], '小金属')
            self.assertEqual(float(df.iloc[0]['up']), 21.0)

        sina_df = pd.DataFrame([{'板块': '半导体', '涨跌幅': 3.5, '股票名称': '中芯国际', '个股-涨跌幅': 6.2}])
        with (patch('akshare.stock_board_industry_summary_ths', side_effect=RuntimeError('ths down')),
              patch('akshare.stock_sector_spot', return_value=sina_df)):
            df2, desc2 = phase2.sector_snapshot('live', use_eastmoney=False)
            self.assertIn('新浪', desc2)
            self.assertEqual(df2.iloc[0]['name'], '半导体')

    def test_preopen_gap_closeout_and_wechat_queue_integration(self):
        from action_center import preopen_gap_alerts
        from wechat_queue import dispatch_timed_reminders, dispatch_trade_alert, queue_status

        cfg = {
            'baseline_equity': 100_000.0, 'baseline_date': '2026-11-01',
            'max_additional_loss': 1000.0, 'cash': 80_000.0,
            'positions': [{'code': '600406', 'name': '国电南瑞', 'type': 'stock', 'quantity': 200,
                           'cost': 20.0, 'baseline_price': 20.0, 'sector': '电力设备'}],
            'watchlist': [], 'strategy_v1': {'enabled': True},
            'trade_plans': {'600406': {'stop_loss': 19.5, 'take_profit_1': 22.0, 'take_profit_2': 24.0}},
            'execution_preferences': {'mode': 'normal', 'native_sound': False},
        }
        pre_now = datetime(2026, 12, 1, 9, 26, tzinfo=CST)
        gap_alerts = preopen_gap_alerts(cfg, [{'code': '600406', 'price': 19.2, 'usable': True}], now=pre_now)
        self.assertEqual(len(gap_alerts), 1)
        self.assertEqual(gap_alerts[0]['trigger'], 'preopen_gap_stop')

        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            out = folder / 'output'
            qdir = out / 'wechat_notification_queue'
            qdir.mkdir(parents=True)
            (out / 'market_context.json').write_text(
                json.dumps({'mode': 'live', 'generated_at': pre_now.isoformat(),
                            'auction': {'rows': [{'code': '600406', 'price': 19.2, 'usable': True,
                                                  'source_time': pre_now.isoformat()}]}}),
                encoding='utf-8',
            )
            # 09:26 preopen gap dispatches once and deduplicates on repeat
            live = {'mode': 'live', 'calendar_ok': True}
            c1 = dispatch_timed_reminders(out, cfg, live, {}, now=pre_now)
            c2 = dispatch_timed_reminders(out, cfg, live, {}, now=pre_now)
            self.assertEqual(c1, 1)
            self.assertEqual(c2, 0)
            self.assertEqual(len(list(qdir.glob('*.json'))), 1)

            # Live trade alert queues cleanly with readable WeChat payload
            ok = dispatch_trade_alert(out, {'code': '600406', 'name': '国电南瑞', 'category': 'reduce',
                                            'trigger': 'breakeven_raise', 'price': 21.3, 'level': 20.04,
                                            'reason': '浮盈达 1.2R 建议保本上移'}, now=pre_now)
            self.assertTrue(ok)
            status = queue_status(out)
            self.assertTrue(status['ready'])
            self.assertEqual(status['pending_count'], 2)

            # Web test endpoint delivers to wechat_notification_queue
            (folder / 'config.json').write_text(json.dumps(cfg, ensure_ascii=False), encoding='utf-8')
            app = web_dashboard.create_app(folder)
            client = app.test_client()
            hdr = {'Host': '127.0.0.1:8765', 'X-CSRF-Token': web_dashboard.CSRF}
            r_test = client.post('/api/wechat-queue/test', headers=hdr)
            self.assertEqual(r_test.status_code, 200)
            self.assertEqual(len(list(qdir.glob('*.json'))), 3)

    def test_t_minutes_failover_and_screenshot_inbox_workflow(self):
        import requests
        import screenshot_inbox
        import t_quotes

        # 1) t_quotes falls back to Tencent proxy when primary returns 501
        ok_resp = unittest.mock.Mock()
        ok_resp.raise_for_status.return_value = None
        ok_resp.json.return_value = {'code': 0, 'data': {'sz002080': {'data': {'date': '20261203', 'data': []}, 'qt': {}}}}
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            if 'web.ifzq.gtimg.cn' in url:
                bad = unittest.mock.Mock()
                bad.raise_for_status.side_effect = requests.HTTPError('501')
                return bad
            return ok_resp

        with patch.object(t_quotes.requests, 'get', side_effect=fake_get):
            got = t_quotes._fetch_payload('002080')
        self.assertEqual(got['code'], 0)
        self.assertTrue(any('proxy.finance.qq.com' in u for u in calls))

        # 2) screenshot_inbox scans PNG/JPG, pairs 2 screenshots, OCRs and archives
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / 'output'
            inbox = root / 'inbox'
            inbox.mkdir()
            png_bytes = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
            (inbox / 'ths_1.png').write_bytes(png_bytes)
            (inbox / 'ths_2.png').write_bytes(png_bytes)
            (inbox / 'ignore.txt').write_text('not an image', encoding='utf-8')

            info = screenshot_inbox.scan_inbox(out, inbox_dir=inbox)
            self.assertTrue(info['exists'])
            self.assertTrue(info['has_new'])
            self.assertEqual(len(info['files']), 2)
            self.assertIsNotNone(info['latest_asof'])

            fake_draft = {'total_assets': '50000', 'available_cash': '6000', 'positions': [], 'warnings': []}
            with patch.object(screenshot_inbox, 'recognize_paths', return_value=dict(fake_draft)) as rec:
                draft = screenshot_inbox.recognize_inbox(out, {}, inbox_dir=inbox)
            self.assertEqual(len(rec.call_args.args[0]), 2)
            self.assertEqual(draft['asof'], info['latest_asof'])
            self.assertEqual(draft['inbox_fingerprint'], info['fingerprint'])

            archived = screenshot_inbox.archive_inbox(out, info['fingerprint'], draft['inbox_files'], inbox_dir=inbox)
            self.assertEqual(len(archived['archived']), 2)
            self.assertTrue((inbox / '已同步' / 'ths_1.png').is_file())
            after = screenshot_inbox.scan_inbox(out, inbox_dir=inbox)
            self.assertFalse(after['has_new'])
            self.assertEqual(after['files'], [])


    def test_v2_risk_hardening_fixes(self):
        from portfolio_risk_overlay import combine_risk_scaling
        from strategy_setup import build_setup
        from wechat_queue import dispatch_timed_reminders

        # 1) CPPI and stepped drawdown_scaling are mutually exclusive
        with self.assertRaises(ValueError):
            strategy_runtime.validate_v2_settings({'cppi_drawdown': True, 'drawdown_scaling': True})

        # 2) combine_risk_scaling blocks stale benchmark regime and respects dynamic fee_floor
        base_settings = {'per_trade_risk': 50.0, 'max_exposure_pct': 60.0, 'fee_reserve': 20.0}
        stale_overlay = combine_risk_scaling(
            base_settings,
            regime_info={'regime': 'stale', 'label': '沪深300日线过期', 'risk_multiplier': 0.0, 'exposure_cap_pct': 0.0},
            regime_sizing=True,
        )
        self.assertTrue(stale_overlay['blocked'])
        self.assertEqual(stale_overlay['per_trade_risk'], 0.0)

        dyn_overlay = combine_risk_scaling(
            base_settings,
            cppi_info={'enabled': True, 'risk_multiplier': 0.25, 'exposure_cap_pct': 40.0, 'reason': 'CPPI'},
            fee_floor=10.0,
        )
        self.assertEqual(dyn_overlay['per_trade_risk'], 12.5)
        flat_overlay = combine_risk_scaling(
            base_settings,
            cppi_info={'enabled': True, 'risk_multiplier': 0.25, 'exposure_cap_pct': 40.0, 'reason': 'CPPI'},
        )
        self.assertEqual(flat_overlay['per_trade_risk'], 21.0)

        # 3) _account_view marks stale benchmark and fails closed when calendar is verified
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            dates = pd.bdate_range(end='2026-12-01', periods=82)
            (out / 'strategy_calendar.json').write_text(
                json.dumps({'verified': True, 'dates': [d.strftime('%Y-%m-%d') for d in dates]}),
                encoding='utf-8',
            )
            bench_rows = [
                {'date': d.strftime('%Y-%m-%d'), 'open': 3500 + i * 5.0, 'high': 3510 + i * 5.0,
                 'low': 3490 + i * 5.0, 'close': 3505 + i * 5.0, 'volume': 1e8}
                for i, d in enumerate(dates[:-2])  # ends 2026-11-27 while expected is 2026-11-30
            ]
            ev_dir = out / 'strategy_evidence'
            ev_dir.mkdir(parents=True, exist_ok=True)
            (ev_dir / 'benchmark.json').write_text(json.dumps({'history': bench_rows}), encoding='utf-8')
            cfg = {'positions': [], 'cash': 100000.0,
                   'strategy_v1': {'enabled': True, 'regime_sizing': True, 'vol_target_pct': 15.0}}
            acct = strategy_runtime.get_account(out, cfg, now=datetime(2026, 12, 1, 10, 0, tzinfo=CST))
            self.assertTrue(acct['benchmark_stale'])
            self.assertEqual(acct['market_regime']['regime'], 'stale')
            self.assertTrue(acct['vol_target']['stale'])

        # 4) VCP pullback stop window covers full 5-day pullback (T-5..T-1)
        dates = pd.bdate_range(end='2026-11-30', periods=130)
        closes = [10.0 + i * 0.05 for i in range(130)]
        lows = [c - 0.15 for c in closes]
        highs = [c + 0.15 for c in closes]
        lows[-6] = closes[-6] - 0.45  # T-5 has the lowest pullback low
        hist = pd.DataFrame({
            'date': dates, 'open': closes, 'high': highs, 'low': lows,
            'close': closes, 'volume': [200_000] * 130, 'amount': [2e8] * 130,
        })
        bench = pd.DataFrame({
            'date': dates, 'open': [3000 + i * 2.0 for i in range(130)],
            'high': [3010 + i * 2.0 for i in range(130)], 'low': [2990 + i * 2.0 for i in range(130)],
            'close': [3005 + i * 2.0 for i in range(130)], 'volume': [1e8] * 130,
        })
        setup = build_setup(hist, bench, name='测试股', now=datetime(2026, 11, 30, 15, 30, tzinfo=CST),
                            pullback_mode='vcp')
        self.assertEqual(len(setup['evidence']['pullback_dates']), 5)
        self.assertAlmostEqual(setup['evidence']['pullback_low'], lows[-6], places=6)

        # 5) 14:40 closeout skips build_actions when neither WeChat queue nor desktop notifier is active
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            cfg = {'positions': [], 'cash': 100000.0, 'strategy_v1': {'enabled': True}}
            with patch('action_center.build_actions', side_effect=AssertionError('should not be called')):
                sent = dispatch_timed_reminders(
                    out, cfg, {'mode': 'live', 'calendar_ok': True}, {},
                    now=datetime(2026, 12, 1, 14, 45, tzinfo=CST), send_desktop=None,
                )
            self.assertEqual(sent, 0)

    def test_recommendation_lists_four_strategy_upgrades(self):
        import math
        from daily_observe import select_research
        import stock_recommendations as sr

        now = datetime(2026, 12, 10, 10, 30, tzinfo=CST)
        ts = now.isoformat()
        cfg = {
            'positions': [{'code': '002080', 'name': '中材科技', 'quantity': 400, 'sector': '电子'}],
            'watchlist': [],
            'daily_excludes': [],
        }

        # 1) 短线 (_short): excludes held code, >7.5% mainboard / >12% 20cm high-chase,
        # >2.8% pullback from intraday high, and <1.5亿 illiquid names.
        eligible_rows = [
            {'code': '002080', 'name': '中材科技', 'price': 20.8, 'open': 20.0, 'high': 20.9,
             'pct': 4.0, 'amount': 3e8, 'ask_price': 20.81, 'upper_limit': 22.0, 'source_timestamp': ts},
            {'code': '600001', 'name': '主板追高', 'price': 10.92, 'open': 10.2, 'high': 10.95,
             'pct': 9.2, 'amount': 4e8, 'ask_price': 10.93, 'upper_limit': 11.0, 'source_timestamp': ts},
            {'code': '300001', 'name': '创业板追高', 'price': 22.9, 'open': 21.0, 'high': 23.0,
             'pct': 14.5, 'amount': 4e8, 'ask_price': 22.91, 'upper_limit': 24.0, 'source_timestamp': ts},
            {'code': '600002', 'name': '冲高回撤', 'price': 10.0, 'open': 9.9, 'high': 10.5,
             'pct': 4.0, 'amount': 3e8, 'ask_price': 10.01, 'upper_limit': 10.6, 'source_timestamp': ts},
            {'code': '600003', 'name': '小成交额', 'price': 10.0, 'open': 9.9, 'high': 10.05,
             'pct': 4.0, 'amount': 1e8, 'ask_price': 10.01, 'upper_limit': 10.6, 'source_timestamp': ts},
            {'code': '600004', 'name': '甜点主板', 'price': 10.42, 'open': 10.1, 'high': 10.45,
             'pct': 4.2, 'amount': 3.2e8, 'ask_price': 10.43, 'upper_limit': 11.0, 'source_timestamp': ts},
            {'code': '300002', 'name': '甜点20cm', 'price': 21.16, 'open': 20.2, 'high': 21.25,
             'pct': 5.8, 'amount': 2.6e8, 'ask_price': 21.17, 'upper_limit': 24.0, 'source_timestamp': ts},
        ]
        live_short = {
            'phase': 'live', 'status': '盘中', 'source': '腾讯', 'asof': ts,
            'universe_count': 500, 'eligible_count': len(eligible_rows),
            'eligible_rows': eligible_rows, 'shortlist': eligible_rows[:5],
            'fresh_rows': eligible_rows, 'next_refresh_in': 15,
        }
        short_pass = sr._short(live_short, {'tier': 'warm', 'score': 70}, 'pass', cfg=cfg)
        self.assertEqual([c['code'] for c in short_pass['candidates']], ['600004', '300002'])
        self.assertTrue(all(c['tradeable'] for c in short_pass['candidates']))
        short_weak = sr._short(live_short, {'tier': 'cold', 'score': 35}, 'blocked', cfg=cfg)
        self.assertEqual(short_weak['status'], 'watch')
        self.assertTrue(all(not c['tradeable'] for c in short_weak['candidates']))

        # 2) 中线 (select_research + _current_research + _mid): VCP check + fundamentals + RS
        vcp_setup = {
            'checks': [
                {'name': '趋势', 'passed': True},
                {'name': '信号日重新转强', 'passed': False},
                {'name': 'VCP弹性缩量整理', 'passed': True},
                {'name': '回调缩量', 'passed': True},
            ],
            'evidence': {'amount20': 2.5e8, 'signal_volume_ratio5': 1.2, 'rs_20_excess_pct': 12.0},
        }
        verified_rows = [
            {'股票代码': '600010', '股票名称': '成长龙头', '日期': '2026-12-09', '收盘': 20.0, '涨跌幅%': 1.5,
             'V1形态证据': json.dumps(vcp_setup, ensure_ascii=False)},
            {'股票代码': '600011', '股票名称': '业绩下滑', '日期': '2026-12-09', '收盘': 15.0, '涨跌幅%': 1.5,
             'V1形态证据': json.dumps({**vcp_setup, 'evidence': {'amount20': 3.0e8, 'signal_volume_ratio5': 1.2, 'rs_20_excess_pct': -5.0}}, ensure_ascii=False)},
            {'股票代码': '002080', '股票名称': '中材科技', '日期': '2026-12-09', '收盘': 20.0, '涨跌幅%': 1.5,
             'V1形态证据': json.dumps(vcp_setup, ensure_ascii=False)},
        ]
        selected = select_research(verified_rows, cfg, expected_day='2026-12-09', limit=10, trend_only=True)
        by_code = {r['code']: r for r in selected}
        self.assertEqual(by_code['600010']['total_score'], 6)  # 3(trend) + 2(VCP) + 1(shrink)
        self.assertTrue(any('VCP' in reason for reason in by_code['600010']['reasons']))
        self.assertEqual(by_code['600010']['rs_20_excess_pct'], 12.0)

        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            fdir = out / 'fundamentals_cache'
            fdir.mkdir(parents=True)
            (fdir / '600010.json').write_text(json.dumps({
                'available': True, 'fetched_at': ts, 'report_period': '2026Q3', 'profit_yoy': 35.0, 'pe_ttm': 22.0,
            }), encoding='utf-8')
            (fdir / '600011.json').write_text(json.dumps({
                'available': True, 'fetched_at': ts, 'report_period': '2026Q3', 'profit_yoy': -30.0, 'pe_ttm': -10.0,
            }), encoding='utf-8')
            live_mid = {
                **live_short,
                'fresh_rows': [
                    {'code': '002080', 'name': '中材科技', 'price': 20.5, 'pct': 2.5, 'amount': 3e8, 'source_timestamp': ts},
                    {'code': '600010', 'name': '成长龙头', 'price': 20.4, 'pct': 2.0, 'amount': 2.5e8, 'source_timestamp': ts},
                    {'code': '600011', 'name': '业绩下滑', 'price': 15.3, 'pct': 2.0, 'amount': 4.0e8, 'source_timestamp': ts},
                ],
            }
            ranked_mid = sr._current_research(selected, live_mid, output=out, now=now, cfg=cfg)
            self.assertEqual([r['code'] for r, _ in ranked_mid], ['600010', '600011'])  # held 002080 excluded

            # 3) 打板 (_daban): 4W small-capital rules (5-25 RMB mainboard only, tight tape, strict weak-market gate)
            daban_live = {
                **live_short,
                'eligible_rows': [
                    {'code': '002080', 'name': '中材科技', 'price': 21.6, 'open': 20.5, 'high': 21.65,
                     'pct': 8.0, 'amount': 4e8, 'ask_price': 21.61, 'upper_limit': 22.0, 'source_timestamp': ts},
                    {'code': '600020', 'name': '高开低走', 'price': 10.75, 'open': 10.85, 'high': 10.90,
                     'pct': 7.5, 'amount': 4e8, 'ask_price': 10.76, 'upper_limit': 11.0, 'source_timestamp': ts},
                    {'code': '600021', 'name': '冲板深回撤', 'price': 10.70, 'open': 10.2, 'high': 10.95,
                     'pct': 7.0, 'amount': 4e8, 'ask_price': 10.71, 'upper_limit': 11.0, 'source_timestamp': ts},
                    {'code': '600022', 'name': '小额冲板', 'price': 10.85, 'open': 10.3, 'high': 10.88,
                     'pct': 8.5, 'amount': 1.2e8, 'ask_price': 10.86, 'upper_limit': 11.0, 'source_timestamp': ts},
                    {'code': '600023', 'name': '远离涨停', 'price': 10.50, 'open': 10.1, 'high': 10.52,
                     'pct': 5.0, 'amount': 4e8, 'ask_price': 10.51, 'upper_limit': 11.0, 'source_timestamp': ts},
                    {'code': '600027', 'name': '高价股过滤', 'price': 38.00, 'open': 35.8, 'high': 38.10,
                     'pct': 8.5, 'amount': 5e8, 'ask_price': 38.01, 'upper_limit': 38.5, 'source_timestamp': ts},
                    {'code': '600028', 'name': '低价股过滤', 'price': 4.20, 'open': 4.00, 'high': 4.22,
                     'pct': 8.5, 'amount': 3e8, 'ask_price': 4.21, 'upper_limit': 4.26, 'source_timestamp': ts},
                    {'code': '600024', 'name': '晋级共振板', 'price': 10.88, 'open': 10.4, 'high': 10.90,
                     'pct': 8.8, 'amount': 5e8, 'ask_price': 10.89, 'upper_limit': 11.0, 'source_timestamp': ts},
                    {'code': '600025', 'name': '首板强承接', 'price': 10.82, 'open': 10.2, 'high': 10.85,
                     'pct': 8.2, 'amount': 3.5e8, 'ask_price': 10.83, 'upper_limit': 11.0, 'source_timestamp': ts},
                    {'code': '300026', 'name': '创业板排除', 'price': 23.40, 'open': 21.5, 'high': 23.50,
                     'pct': 17.0, 'amount': 4.5e8, 'ask_price': 23.41, 'upper_limit': 24.0, 'source_timestamp': ts},
                ],
            }
            maps = [('同花顺行业', {'002080': '电子', '600024': '芯片', '600025': '芯片', '300026': '电力设备'})]
            daban_pulse_ok = {
                'score': 70, 'tier': 'warm', 'broken_rate_pct': 15.0, 'limit_up': 45, 'limit_down': 2,
                'leader_pools': {
                    'previous': [{'code': '600024', 'name': '晋级共振板', 'streak': 2, 'sector': '芯片'}],
                    'broken': [],
                },
            }
            daban_snap = {
                'status': 'ready', 'stale': False, 'asof': ts,
                '_all_industries': [
                    {'name': '芯片', 'change_pct': 2.5, 'net_yi': 8.0},
                    {'name': '电力设备', 'change_pct': 1.2, 'net_yi': 3.0},
                ],
            }
            with patch.object(sr, 'load_saved_snapshot', return_value=daban_snap):
                daban_ok = sr._daban(daban_live, daban_pulse_ok, 'pass', set(),
                                     output=out, now=now, maps=maps, cfg=cfg)
                self.assertEqual(daban_ok['label'], '打板')
                self.assertEqual(daban_ok['status'], 'ready')
                self.assertEqual([c['code'] for c in daban_ok['candidates']], ['600024', '600025'])
                self.assertTrue(all(c['tradeable'] for c in daban_ok['candidates']))

                for bad_pulse, bad_gate in (
                    ({**daban_pulse_ok, 'broken_rate_pct': 22.0}, 'pass'),
                    ({**daban_pulse_ok, 'score': 58}, 'pass'),
                    ({**daban_pulse_ok, 'limit_up': 20}, 'pass'),
                    ({**daban_pulse_ok, 'limit_down': 10}, 'pass'),
                    (daban_pulse_ok, 'blocked'),
                ):
                    daban_weak = sr._daban(daban_live, bad_pulse, bad_gate, set(),
                                           output=out, now=now, maps=maps, cfg=cfg)
                    self.assertEqual(daban_weak['status'], 'watch')
                    self.assertEqual(daban_weak['tone'], 'risk')
                    self.assertTrue(all(not c['tradeable'] for c in daban_weak['candidates']))

            # 4) 龙头 (_leader): filters deep broken dumps, rewards sector resonance, disables tradeable in weak market
            leader_live = {
                **live_short,
                'eligible_rows': [
                    {'code': '600030', 'name': '共振前排', 'price': 10.5, 'open': 10.3, 'high': 10.6,
                     'pct': 5.0, 'amount': 4e8, 'ask_price': 10.51, 'upper_limit': 11.0, 'source_timestamp': ts},
                    {'code': '600031', 'name': '弱板块连板', 'price': 10.4, 'open': 10.3, 'high': 10.5,
                     'pct': 4.0, 'amount': 5e8, 'ask_price': 10.41, 'upper_limit': 11.0, 'source_timestamp': ts},
                    {'code': '600032', 'name': '炸板深水', 'price': 10.1, 'open': 10.5, 'high': 11.0,
                     'pct': 1.0, 'amount': 6e8, 'ask_price': 10.11, 'upper_limit': 11.0, 'source_timestamp': ts},
                    {'code': '600033', 'name': '炸板强承接', 'price': 10.85, 'open': 10.0, 'high': 10.95,
                     'pct': 8.5, 'amount': 3.5e8, 'ask_price': 10.86, 'upper_limit': 11.0, 'source_timestamp': ts},
                ],
            }
            pulse_ok = {
                'score': 70, 'broken_rate_pct': 15.0, 'limit_up': 45, 'limit_down': 2,
                'leader_pools': {
                    'sealed': [{'code': '600099', 'name': '最高板', 'streak': 4}],
                    'previous': [
                        {'code': '600030', 'name': '共振前排', 'streak': 2, 'sector': '芯片'},
                        {'code': '600031', 'name': '弱板块连板', 'streak': 2, 'sector': '地产'},
                    ],
                    'broken': [
                        {'code': '600032', 'name': '炸板深水', 'sector': '地产'},
                        {'code': '600033', 'name': '炸板强承接', 'sector': '芯片'},
                    ],
                },
            }
            fake_snap = {
                'status': 'ready', 'stale': False, 'asof': ts,
                '_all_industries': [
                    {'name': '芯片', 'change_pct': 2.5, 'net_yi': 8.0},
                    {'name': '地产', 'change_pct': -1.2, 'net_yi': -3.0},
                ],
            }
            with patch.object(sr, 'load_saved_snapshot', return_value=fake_snap):
                leader_ok = sr._leader(pulse_ok, leader_live, set(), output=out, now=now, maps=maps)
                self.assertEqual([c['code'] for c in leader_ok['candidates']], ['600030', '600033', '600031'])
                self.assertTrue(all(c['tradeable'] for c in leader_ok['candidates']))

                pulse_weak = {**pulse_ok, 'broken_rate_pct': 30.0, 'score': 50}
                leader_weak = sr._leader(pulse_weak, leader_live, set(), output=out, now=now, maps=maps)
                self.assertEqual(leader_weak['status'], 'watch')
                self.assertTrue(all(not c['tradeable'] for c in leader_weak['candidates']))


if __name__ == '__main__':
    unittest.main()
