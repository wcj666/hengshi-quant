"""Tests for portfolio risk overlays, signal quality filters, breakeven/trailing exits, adaptive T and ablation."""
from copy import deepcopy
from datetime import datetime, timedelta
import math
import unittest
import pandas as pd

from portfolio_risk_overlay import (
    combine_risk_scaling, correlation_check, drawdown_scale, market_regime,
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
        # Weak breadth downgrades strong_bull to weak_rebound
        self.assertEqual(market_regime(bull, breadth_pct=35.0)['regime'], 'weak_rebound')
        self.assertEqual(market_regime(bull, breadth_pct=35.0)['exposure_cap_pct'], 30.0)
        # Weak rebound: long decline then short rebound (close > MA20 rising, but MA20 <= MA60)
        rebound_prices = [140 - i * 0.6 for i in range(60)] + [104 + i * 0.8 for i in range(20)]
        rebound = _make_daily(rebound_prices)
        self.assertEqual(market_regime(rebound)['regime'], 'weak_rebound')
        self.assertEqual(market_regime(rebound)['risk_multiplier'], 0.6)
        # Bear defensive: steady downtrend
        bear = _make_daily([140 - i * 0.5 for i in range(80)])
        self.assertEqual(market_regime(bear)['regime'], 'bear_defensive')
        self.assertEqual(market_regime(bear)['risk_multiplier'], 0.0)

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
        self.assertEqual([f['reason'] for f in res_trail['fills']], ['breakout', 'take_profit_1', 'stop_loss'])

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

    def test_strategy_ablation_runs_all_five_variants_and_formats_markdown(self):
        bundle = demo_bundle()
        comparison = compare_enhancements(bundle, '2024-06-17', '2024-06-19')
        self.assertEqual(len(comparison['variants']), 5)
        self.assertEqual(comparison['variants'][0]['key'], 'baseline_v1')
        md = format_markdown(comparison)
        self.assertIn('基准 V1', md)
        self.assertIn('全部叠加', md)


if __name__ == '__main__':
    unittest.main()
