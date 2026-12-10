"""Tests for portfolio risk overlays, signal quality filters, breakeven/trailing exits, adaptive T and ablation."""
from copy import deepcopy
from datetime import datetime, timedelta
import math
import unittest
import pandas as pd

from portfolio_risk_overlay import (
    combine_risk_scaling, correlation_check, cppi_drawdown_scale, drawdown_scale,
    dynamic_fee_reserve, market_regime, progressive_exposure_scale,
    resolve_dynamic_limits, volatility_target_scale,
)
from strategy_ablation import compare_enhancements, format_markdown
from strategy_defaults import initial_v1_rules
from strategy_setup import CN, build_setup, exit_review
from strategy_v1 import compute_strategy
import t_engine
from v1_backtest import run_backtest
from v1_backtest_data import demo_bundle


def _make_daily(closes, *, start='2026-01-05'):
    dates = pd.bdate_range(start=start, periods=len(closes))
    return pd.DataFrame({
        'date': dates,
        'open': closes,
        'high': [c + 0.08 for c in closes],
        'low': [c - 0.08 for c in closes],
        'close': closes,
        'volume': [1000] * len(closes),
        'amount': [200_000_000] * len(closes),
    })


class ReturnAndDrawdownOverlayTests(unittest.TestCase):
    def test_market_regime_three_tiers(self):
        # Strong bull: steady uptrend => close > MA20 > MA60 and MA20 rising
        bull = _make_daily([100 + i * 0.5 for i in range(80)])
        self.assertEqual(market_regime(bull)['regime'], 'strong_bull')
        self.assertEqual(market_regime(bull, breadth_pct=60.0)['exposure_cap_pct'], 60.0)
        self.assertEqual(market_regime(bull, breadth_pct=60.0, base_exposure_pct=80.0)['exposure_cap_pct'], 80.0)
        # Weak breadth downgrades strong_bull to weak_rebound
        self.assertEqual(market_regime(bull, breadth_pct=35.0)['regime'], 'weak_rebound')
        self.assertEqual(market_regime(bull, breadth_pct=35.0)['exposure_cap_pct'], 30.0)
        self.assertEqual(market_regime(bull, breadth_pct=35.0, base_exposure_pct=80.0)['exposure_cap_pct'], 40.0)
        # Weak rebound: long decline then short rebound (close > MA20 rising, but MA20 <= MA60)
        rebound_prices = [140 - i * 0.6 for i in range(60)] + [104 + i * 0.8 for i in range(20)]
        rebound = _make_daily(rebound_prices)
        self.assertEqual(market_regime(rebound)['regime'], 'weak_rebound')
        self.assertEqual(market_regime(rebound)['risk_multiplier'], 0.6)
        # Bear defensive: steady downtrend
        bear = _make_daily([140 - i * 0.5 for i in range(80)])
        self.assertEqual(market_regime(bear)['regime'], 'bear_defensive')
        self.assertEqual(market_regime(bear)['risk_multiplier'], 0.0)
        self.assertEqual(market_regime(bear, base_exposure_pct=80.0)['exposure_cap_pct'], 0.0)

    def test_drawdown_scale_and_correlation_guard_tighten_sizing(self):
        from v1_execution import normalize_execution_costs
        settings = {'loss_budget': 1000.0, 'pause_drawdown': 500.0, 'max_exposure_pct': 60.0,
                    'per_trade_risk': 150.0, 'fee_reserve': 20.0}
        self.assertEqual(drawdown_scale(320, 0, settings, enabled=False)['risk_multiplier'], 1.0)
        scaled = drawdown_scale(320, 0, settings, enabled=True)
        self.assertEqual(scaled['tier'], 'scaled_down')
        self.assertEqual(scaled['risk_multiplier'], 0.6)
        self.assertEqual(scaled['exposure_cap_pct'], 40.0)
        self.assertEqual(drawdown_scale(100, 2, settings, enabled=True)['tier'], 'scaled_down')

        # Co-moving candidate & held stock have correlation ~1.0
        base = [10 + math.sin(i / 3.0) + i * 0.05 for i in range(70)]
        held_df = _make_daily(base)
        cand_df = _make_daily([x * 2.0 + 1.0 for x in base])
        corr = correlation_check(cand_df, {'600010': held_df}, benchmark_frame=held_df, max_pair_corr=0.75)
        self.assertTrue(corr['checked'])
        self.assertIn('600010', corr['high_corr_codes'])
        self.assertGreaterEqual(corr['max_correlation'], 0.99)

        halved = combine_risk_scaling(settings, corr_info=corr, correlation_action='halve')
        self.assertFalse(halved['blocked'])
        self.assertEqual(halved['per_trade_risk'], 90.0)
        blocked = combine_risk_scaling(settings, corr_info=corr, correlation_action='block')
        self.assertTrue(blocked['blocked'])

        # End-to-end check inside compute_strategy with realistic broker terms
        cfg = {
            'baseline_equity': 100000.0, 'cash': 100000.0, 'positions': [],
            'strategy_v1': {**initial_v1_rules(), 'drawdown_scaling': True, 'correlation_guard': True, 'correlation_action': 'halve'},
            'trade_plans': {'600001': {
                'strategy_version': '1.0', 'sector': '工业', 'setup_verified': True,
                'trigger_price': 10.0, 'entry_price': 10.0, 'stop_loss': 9.4,
                'take_profit_1': 11.2, 'take_profit_2': 11.8,
                'review': {k: True for k in ('fundamentals_ok', 'event_clear', 'corporate_action_clear', 'resistance_clear')},
            }},
        }
        acct = {'initialized': True, 'verified': True, 'needs_reconcile': False, 'paused': False,
                'drawdown': 350.0, 'high_water': 100000.0, 'adjusted_equity': 99650.0,
                'net_external_flow': 0.0, 'opens_today': 0, 'consecutive_losses': 0}
        costs = normalize_execution_costs({'stock': {'commission_per_10k': 2.5, 'minimum_commission': 5.0}})
        res = compute_strategy(cfg, {}, fresh=True, strategy_account=acct, execution_costs=costs,
                               watch_quotes=[{'code': '600001', 'name': '候选', 'price': 10.0, 'correlation': corr}])
        # Effective per-trade risk scaled to 90 -> (90 - 20) / 0.6 = 116 -> 100 shares (instead of 200 at 150 risk)
        self.assertEqual(res['sizing'][0]['effective_per_trade_risk'], 90.0)
        self.assertEqual(res['sizing'][0]['max_buy_shares'], 100)

    def test_signal_quality_filters_close_position_and_relative_strength(self):
        now = datetime(2026, 11, 10, 10, tzinfo=CN)
        dates = pd.bdate_range(end='2026-11-09', periods=140)
        prices = [20 + i * 0.03 for i in range(140)]
        x = pd.DataFrame({'date': dates, 'open': prices, 'close': prices,
                          'high': [v + 0.08 for v in prices], 'low': [v - 0.08 for v in prices],
                          'volume': [100] * 140, 'amount': [200_000_000] * 140})
        x.loc[136:138, 'low'] = x.loc[136:138, 'close'] - 0.35
        x.loc[136:138, 'volume'] = 60
        x.loc[139, 'close'] = x.loc[138, 'high'] + 0.2
        x.loc[139, 'open'] = x.loc[139, 'close']
        x.loc[139, 'high'] = x.loc[139, 'close'] + 0.45  # upper shadow within 6% stop cap, weak close position < 0.2
        x.loc[139, 'low'] = x.loc[139, 'close'] - 0.05
        x.loc[139, 'volume'] = 200
        # Benchmark rallied much faster than stock -> negative RS
        bench = pd.DataFrame({'date': dates, 'open': [100 + i * 0.5 for i in range(140)],
                              'close': [100 + i * 0.5 for i in range(140)],
                              'high': [100.5 + i * 0.5 for i in range(140)],
                              'low': [99.5 + i * 0.5 for i in range(140)], 'volume': [100] * 140})
        base = build_setup(x, bench, now=now)
        self.assertTrue(base['eligible'])
        self.assertLess(base['evidence']['close_position'], 0.2)
        self.assertLess(base['evidence']['rs_20_excess_pct'], 0)

        filtered_close = build_setup(x, bench, now=now, min_close_position=0.6)
        self.assertFalse(filtered_close['eligible'])
        filtered_rs = build_setup(x, bench, now=now, require_positive_rs=True)
        self.assertFalse(filtered_rs['eligible'])

    def test_breakeven_lock_and_atr_trailing_in_backtest_and_live_exit_review(self):
        # Live exit_review suggests breakeven stop once floating profit reaches 1.2R
        cfg = {'strategy_v1': {'enabled': True, 'exit_mode': 'price_first', 'breakeven_r': 1.2}}
        pos = {'code': '600001', 'type': 'stock', 'quantity': 200, 'cost': 20.0}
        plan = {'entry_price': 20.0, 'actual_entry': 20.0, 'stop_loss': 19.0, 'initial_stop_loss': 19.0,
                'take_profit_1': 22.0, 'take_profit_2': 23.0, 'buy_date': '2026-11-10'}
        rev = exit_review(cfg, pos, plan, 21.3, now=datetime(2026, 11, 12, 10, 0, tzinfo=CN))
        self.assertTrue(rev['breakeven_armed'])
        self.assertGreaterEqual(rev['raise_stop_to'], 20.04)

        # Backtest: hit +1.3R (~12.10) on SECOND then fall back to 11.40 (above original S0 ~11.20) -> breakeven stop fires!
        bundle = demo_bundle()
        second = bundle['securities']['600000']['sessions']['2024-06-18']
        for bar in second['minutes']:
            if '09:45' <= bar['time'] <= '10:00':
                bar.update(open=12.15, high=12.20, low=12.10, close=12.15)
            elif bar['time'] > '10:00':
                bar.update(open=11.45, high=11.45, low=11.45, close=11.45)
        rules_be = {**initial_v1_rules(), 'breakeven_r': 1.2}
        res_be = run_backtest(bundle, '2024-06-17', '2024-06-18', rules=rules_be,
                              disabled_profit_targets=('take_profit_1', 'take_profit_2'))
        self.assertEqual([f['reason'] for f in res_be['fills']], ['breakout', 'stop_loss'])
        # Without breakeven_r, 11.45 is still above original stop ~11.19 so position remains open
        res_plain = run_backtest(bundle, '2024-06-17', '2024-06-18',
                                 disabled_profit_targets=('take_profit_1', 'take_profit_2'))
        self.assertEqual([f['reason'] for f in res_plain['fills']], ['breakout'])

        # Backtest ATR trailing stop after TP1: spike to 13.50 on END, then pull back to 12.60 -> exits via trailing stop!
        bundle2 = demo_bundle()
        third = bundle2['securities']['600000']['sessions']['2024-06-19']
        for bar in third['minutes']:
            if '09:45' <= bar['time'] <= '10:00':
                bar.update(open=13.40, high=13.50, low=13.40, close=13.45)
            elif bar['time'] > '10:00':
                bar.update(open=12.60, high=12.60, low=12.60, close=12.60)
        rules_trail = {**initial_v1_rules(), 'trailing_mode': 'atr', 'trailing_atr_mult': 2.0}
        res_trail = run_backtest(bundle2, '2024-06-17', '2024-06-19', rules=rules_trail,
                                 disabled_profit_targets=('take_profit_2',))
        self.assertEqual([f['reason'] for f in res_trail['fills']], ['breakout', 'take_profit_1', 'trailing_atr'])

    def test_t_engine_adaptive_atr_and_strong_trend_guard(self):
        t0 = datetime(2026, 11, 18, 9, 31, tzinfo=CN)
        now = t0 + timedelta(minutes=35)
        # Construct 35 completed 1-minute bars with a 1.5% peak above VWAP and 3-bar pullback
        rows = []
        cum_v, cum_a = 0, 0.0
        for i in range(35):
            ts = (t0 + timedelta(minutes=i)).isoformat()
            px = 10.00
            if i == 30:
                px = 10.12
            elif i == 31:
                px = 10.15
            elif i == 32:
                px = 10.12
            elif i == 33:
                px = 10.10
            elif i == 34:
                px = 10.08
            cum_v += 100
            cum_a += 100 * 100 * px
            rows.append({'timestamp': ts, 'price': px, 'cum_volume': cum_v, 'cum_amount': cum_a})
        minutes = {'600001': {'valid': True, 'source_timestamp': now.isoformat(), 'rows': rows}}
        cfg = {
            'cash': 50000.0, 'baseline_equity': 100000.0, 'max_additional_loss': 1000.0,
            'positions': [{'code': '600001', 'name': '高波股', 'type': 'stock', 'quantity': 3000, 'cost': 9.8}],
            'trade_plans': {'600001': {'entry_price': 9.8, 'stop_loss': 9.3, 'take_profit_1': 11.0, 'take_profit_2': 12.0}},
            't_settings': {'enabled': True, 'adaptive_atr': True, 'strong_trend_guard': True},
            'strategy_v1': {'enabled': True},
        }
        risk = {'valid': True, 'equity': 80000.0, 'cash': 50000.0, 'available_new_risk': 800.0,
                'over_budget': False, 'stop_breaches': [], 'strategy': {'account_verified': True}}
        ledger = {'availability': {'600001': {'date': '2026-11-18', 'available_quantity': 3000, 'base_quantity': 3000}}, 'cycles': []}
        # High ATR% = 5.0% -> adaptive deviation = 1.75%, so 1.5% spike is filtered out (no premature sell)
        quotes_high_atr = {'600001': {'price': 10.07, 'previous_close': 10.00, 'atr_pct': 5.0,
                                      'source_timestamp': now.isoformat(), 'limit_status_verified': True}}
        res = t_engine.build_t_observations(cfg, quotes_high_atr, risk, minutes, ledger, now=now, calendar_ok=True, market_session=True)
        self.assertEqual(res['rows'][0]['effective_deviation_pct'], 1.75)
        self.assertEqual(res['signals'], [])

        # Strong trend guard: +4.5% day gain near intraday high blocks counter-trend sell-first T
        rows_trend = deepcopy(rows)
        rows_trend[-1]['price'] = 10.14
        minutes_trend = {'600001': {'valid': True, 'source_timestamp': now.isoformat(), 'rows': rows_trend}}
        quotes_surge = {'600001': {'price': 10.14, 'previous_close': 9.68, 'atr_pct': 1.0,
                                   'source_timestamp': now.isoformat(), 'limit_status_verified': True}}
        res_surge = t_engine.build_t_observations(cfg, quotes_surge, risk, minutes_trend, ledger, now=now, calendar_ok=True, market_session=True)
        self.assertIn('防卖飞', res_surge['rows'][0]['status'])
        self.assertEqual(res_surge['signals'], [])

    def test_strategy_ablation_runs_all_six_variants_and_formats_markdown(self):
        bundle = demo_bundle()
        comparison = compare_enhancements(bundle, '2024-06-17', '2024-06-19')
        self.assertEqual(len(comparison['variants']), 6)
        self.assertEqual(comparison['variants'][0]['key'], 'baseline_v1')
        self.assertEqual(comparison['variants'][-1]['key'], 'modern_v2_dynamic')
        md = format_markdown(comparison)
        self.assertIn('基准 V1', md)
        self.assertIn('现代 V2 动态版', md)

    def test_v2_dynamic_percent_sizing_cppi_vol_target_progressive_and_dynamic_fee(self):
        base_settings = {'per_trade_risk': 150.0, 'loss_budget': 1000.0, 'account_risk_budget': 1000.0,
                         'pause_drawdown': 500.0, 'reduce_drawdown': 800.0, 'max_exposure_pct': 60.0,
                         'fee_reserve': 20.0}
        # 500k account with 0.5% per-trade risk scales cleanly to 2500 CNY (no longer stuck at 150 CNY!)
        dyn = resolve_dynamic_limits(500_000.0, base_settings, {
            'sizing_mode': 'percent', 'per_trade_risk_pct': 0.5, 'loss_budget_pct': 4.0,
        })
        self.assertEqual(dyn['sizing_mode'], 'percent')
        self.assertEqual(dyn['per_trade_risk'], 2500.0)
        self.assertEqual(dyn['loss_budget'], 20_000.0)
        self.assertEqual(dyn['pause_drawdown'], 10_000.0)
        # Hard safety cap prevents dangerous >1.5% risk_pct or >10% budget_pct
        capped = resolve_dynamic_limits(100_000.0, base_settings, {
            'sizing_mode': 'percent', 'per_trade_risk_pct': 5.0, 'loss_budget_pct': 50.0,
        })
        self.assertEqual(capped['per_trade_risk'], 1500.0)
        self.assertEqual(capped['loss_budget'], 10_000.0)

        # CPPI smooth drawdown scaling: 50% of pause_drawdown => 0.5x risk multiplier
        cppi = cppi_drawdown_scale(5000.0, dyn, enabled=True)
        self.assertEqual(cppi['risk_multiplier'], 0.5)
        self.assertEqual(cppi_drawdown_scale(10_000.0, dyn, enabled=True)['risk_multiplier'], 0.0)

        # Volatility targeting: high realized benchmark vol (>30% annualized) scales down exposure
        wild_closes = [100.0 * (1.03 if i % 2 == 0 else 0.97) for i in range(40)]
        vol_info = volatility_target_scale(_make_daily(wild_closes), target_annual_vol=15.0)
        self.assertTrue(vol_info['enabled'])
        self.assertGreater(vol_info['realized_annual_vol_pct'], 30.0)
        self.assertLess(vol_info['vol_multiplier'], 0.5)

        # Minervini progressive exposure: starter size with no cushion or losses, standard size with positive cushion
        self.assertEqual(progressive_exposure_scale([], enabled=True)['risk_multiplier'], 0.5)
        self.assertEqual(progressive_exposure_scale([-100, -50], enabled=True)['risk_multiplier'], 0.5)
        self.assertEqual(progressive_exposure_scale([300, -50, 200], enabled=True)['risk_multiplier'], 1.0)

        # Dynamic fee reserve scales with notional rather than flat 20 CNY
        self.assertEqual(dynamic_fee_reserve('stock', 2000.0), 10.0)
        self.assertEqual(dynamic_fee_reserve('stock', 100_000.0), 200.0)

        # End-to-end percent sizing inside compute_strategy on a 500k account allows > 150 CNY risk trade
        cfg = {
            'baseline_equity': 500_000.0, 'cash': 500_000.0, 'positions': [],
            'strategy_v1': {
                **initial_v1_rules(), 'sizing_mode': 'percent', 'per_trade_risk_pct': 0.5,
                'loss_budget_pct': 4.0, 'cppi_drawdown': True, 'dynamic_fee_reserve': True,
            },
            'trade_plans': {'600001': {
                'strategy_version': '1.0', 'sector': '工业', 'setup_verified': True,
                'trigger_price': 50.0, 'entry_price': 50.0, 'stop_loss': 48.0,
                'take_profit_1': 54.0, 'take_profit_2': 56.0,
                'review': {k: True for k in ('fundamentals_ok', 'event_clear', 'corporate_action_clear', 'resistance_clear')},
            }},
        }
        acct = {'initialized': True, 'verified': True, 'needs_reconcile': False, 'paused': False,
                'drawdown': 0.0, 'high_water': 500_000.0, 'adjusted_equity': 500_000.0,
                'net_external_flow': 0.0, 'opens_today': 0}
        res = compute_strategy(cfg, {}, fresh=True, strategy_account=acct,
                               watch_quotes=[{'code': '600001', 'name': '高价股', 'price': 50.0}])
        # Previously 50 CNY stock with 2 CNY stop (200 CNY/lot > 150 CNY) got 0 shares; now gets 1100+ shares!
        self.assertEqual(res['strategy']['sizing_mode'], 'percent')
        self.assertGreaterEqual(res['sizing'][0]['max_buy_shares'], 1000)

    def test_vcp_pullback_adaptive_stop_and_ema10_close_trailing(self):
        now = datetime(2026, 11, 10, 10, tzinfo=CN)
        dates = pd.bdate_range(end='2026-11-09', periods=140)
        prices = [20 + i * 0.03 for i in range(140)]
        x = pd.DataFrame({'date': dates, 'open': prices, 'close': prices,
                          'high': [v + 0.18 for v in prices], 'low': [v - 0.18 for v in prices],
                          'volume': [100] * 140, 'amount': [200_000_000] * 140})
        # VCP contraction: T-3..T-1 range tightens (0.08 vs 0.18) and volume dries up while touching MA10 area
        x.loc[136:138, 'high'] = x.loc[136:138, 'close'] + 0.06
        x.loc[136:138, 'low'] = x.loc[136:138, 'close'] - 0.10
        x.loc[136:138, 'volume'] = 55
        x.loc[139, 'close'] = x.loc[138, 'high'] + 0.20
        x.loc[139, 'open'] = x.loc[139, 'close'] - 0.05
        x.loc[139, 'high'] = x.loc[139, 'close'] + 0.05
        x.loc[139, 'low'] = x.loc[139, 'close'] - 0.08
        x.loc[139, 'volume'] = 200
        bench = pd.DataFrame({'date': dates, 'open': prices, 'close': prices,
                              'high': [v + 0.08 for v in prices], 'low': [v - 0.08 for v in prices],
                              'volume': [100] * 140})
        vcp = build_setup(x, bench, now=now, pullback_mode='vcp', adaptive_stop_cap=True)
        self.assertTrue(vcp['eligible'], vcp['blockers'])
        self.assertLess(vcp['evidence']['vcp_range_ratio'], 1.0)

        # Backtest Qullamaggie EMA10 close-confirmed trailing exit (>= 14:45) after TP1
        bundle = demo_bundle()
        # On END (2024-06-19), after TP1 on SECOND (2024-06-18), price dips below prior EMA10 at 14:46
        # Raise SECOND close slightly so prior EMA10 (~11.68) sits strictly above entry (~11.58)
        daily = bundle['securities']['600000']['daily']
        daily[-2]['close'] = 12.85
        daily[-2]['high'] = 12.85
        third = bundle['securities']['600000']['sessions']['2024-06-19']
        third['open'] = 12.10
        for bar in third['minutes']:
            if bar['time'] < '14:45':
                bar.update(open=12.10, high=12.10, low=12.10, close=12.10)
            else:
                # Below EMA10 (~11.68) but still above entry (~11.58) so fixed stop doesn't fire first
                bar.update(open=11.62, high=11.62, low=11.62, close=11.62)
        rules_ema = {**initial_v1_rules(), 'trailing_mode': 'ema10'}
        res_ema = run_backtest(bundle, '2024-06-17', '2024-06-19', rules=rules_ema,
                               disabled_profit_targets=('take_profit_2',))
        self.assertEqual([f['reason'] for f in res_ema['fills']], ['breakout', 'take_profit_1', 'trailing_ema10'])

    def test_strategy_v2_settings_api_validates_and_persists(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import web_dashboard

        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            original_cfg = {
                'baseline_equity': 120_000.0,
                'baseline_date': '2026-11-01',
                'max_additional_loss': 1000.0,
                'cash': 85_000.0,
                'positions': [
                    {'code': '600406', 'name': '国电南瑞', 'type': 'stock',
                     'quantity': 1000, 'cost': 24.5, 'baseline_price': 24.5, 'sector': '电力设备'}
                ],
                'watchlist': [],
                'strategy_v1': {'enabled': True},
            }
            (folder / 'config.json').write_text(json.dumps(original_cfg, ensure_ascii=False), encoding='utf-8')
            app = web_dashboard.create_app(folder)
            client = app.test_client()
            headers = {'Host': '127.0.0.1:8765', 'X-CSRF-Token': web_dashboard.CSRF}

            # HTML contains the V2 settings form
            home = client.get('/', headers={'Host': '127.0.0.1:8765'})
            self.assertEqual(home.status_code, 200)
            self.assertIn('strategy-v2-form', home.get_data(as_text=True))

            # Missing CSRF token is rejected with 403
            r_unauth = client.put('/api/strategy/v2-settings', json={'sizing_mode': 'percent'},
                                  headers={'Host': '127.0.0.1:8765'})
            self.assertEqual(r_unauth.status_code, 403)

            # Out-of-bounds per_trade_risk_pct (>1.5%) and inverted pause/budget thresholds return 400
            r_bad_risk = client.put('/api/strategy/v2-settings',
                                    json={'sizing_mode': 'percent', 'per_trade_risk_pct': 5.0},
                                    headers=headers)
            self.assertEqual(r_bad_risk.status_code, 400)
            r_bad_order = client.put('/api/strategy/v2-settings',
                                     json={'sizing_mode': 'percent', 'loss_budget_pct': 4.0,
                                           'pause_drawdown_pct': 5.0, 'reduce_drawdown_pct': 4.0},
                                     headers=headers)
            self.assertEqual(r_bad_order.status_code, 400)

            # Valid V2 payload persists into strategy_v1 & t_settings without mutating positions/cash/baseline
            payload = {
                'sizing_mode': 'percent',
                'per_trade_risk_pct': 0.5,
                'loss_budget_pct': 4.0,
                'pause_drawdown_pct': 2.0,
                'reduce_drawdown_pct': 3.2,
                'max_per_trade_risk_yuan': None,
                'vol_target_pct': 15.0,
                'breakeven_r': 1.2,
                'min_close_position': 0.6,
                'pullback_mode': 'vcp',
                'trailing_mode': 'ema10',
                'correlation_action': 'halve',
                'cppi_drawdown': True,
                'regime_sizing': True,
                'correlation_guard': True,
                'progressive_exposure': True,
                'dynamic_fee_reserve': True,
                'adaptive_stop_cap': True,
                'require_positive_rs': True,
                'rank_by_strength': True,
                't_adaptive_atr': True,
                't_strong_trend_guard': True,
            }
            r_ok = client.put('/api/strategy/v2-settings', json=payload, headers=headers)
            self.assertEqual(r_ok.status_code, 200, r_ok.get_data(as_text=True))
            body = r_ok.get_json()
            self.assertTrue(body['ok'])
            self.assertEqual(body['v2_settings']['sizing_mode'], 'percent')
            self.assertTrue(body['v2_settings']['cppi_drawdown'])
            self.assertTrue(body['v2_settings']['t_adaptive_atr'])

            saved = json.loads((folder / 'config.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['baseline_equity'], 120_000.0)
            self.assertEqual(saved['cash'], 85_000.0)
            self.assertEqual(saved['positions'], original_cfg['positions'])
            self.assertEqual(saved['strategy_v1']['sizing_mode'], 'percent')
            self.assertEqual(saved['strategy_v1']['trailing_mode'], 'ema10')
            self.assertTrue(saved['t_settings']['adaptive_atr'])
            self.assertTrue(saved['t_settings']['strong_trend_guard'])

            # GET /api/strategy reflects saved v2_settings consistently and exposes v2_recommended
            r_get = client.get('/api/strategy', headers={'Host': '127.0.0.1:8765'})
            self.assertEqual(r_get.status_code, 200)
            data_get = r_get.get_json()
            v2_get = data_get['v2_settings']
            self.assertEqual(v2_get['sizing_mode'], 'percent')
            self.assertEqual(v2_get['per_trade_risk_pct'], 0.5)
            self.assertEqual(v2_get['pullback_mode'], 'vcp')
            self.assertTrue(v2_get['t_strong_trend_guard'])
            rec = data_get['v2_recommended']
            self.assertEqual(rec['sizing_mode'], 'percent')
            self.assertEqual(rec['per_trade_risk_pct'], 0.75)
            self.assertEqual(rec['loss_budget_pct'], 5.0)
            self.assertTrue(rec['cppi_drawdown'])
            self.assertTrue(rec['t_adaptive_atr'])


if __name__ == '__main__':
    unittest.main()
