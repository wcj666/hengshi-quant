"""Regression tests covering all three waves of the 2026-12-15 deep audit upgrades."""
from __future__ import annotations

from datetime import datetime
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import action_center as ac
import mp_gateway as gw
import portfolio_risk_overlay as overlay
import sector_fund_flow as sff
import stock_recommendations as sr
import trade_levels as tl
from strategy_runtime import CST, write


class DeepAuditUpgradesTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 15, 10, 30, tzinfo=CST)
        self.ts = self.now.isoformat()

    def test_wave1_market_pulse_interlock_freeze_and_cold_tiers(self):
        settings = {'per_trade_risk': 200.0, 'max_exposure_pct': 70.0, 'fee_reserve': 20.0}
        frozen = overlay.combine_risk_scaling(settings, pulse_info={'score': 24, 'tier': 'freeze'})
        self.assertTrue(frozen['blocked'])
        self.assertEqual(frozen['per_trade_risk'], 0.0)
        self.assertEqual(frozen['max_exposure_pct'], 0.0)

        cold = overlay.combine_risk_scaling(settings, pulse_info={'score': 38, 'tier': 'cold'})
        self.assertFalse(cold['blocked'])
        self.assertEqual(cold['per_trade_risk'], 100.0)
        self.assertEqual(cold['max_exposure_pct'], 35.0)

        warm = overlay.combine_risk_scaling(settings, pulse_info={'score': 68, 'tier': 'warm'})
        self.assertFalse(warm['blocked'])
        self.assertEqual(warm['per_trade_risk'], 200.0)
        self.assertEqual(warm['max_exposure_pct'], 70.0)

    def test_wave1_anti_averaging_down_stop_floor_stays_valid_order(self):
        cfg = {'risk_settings': {'stop_stock': 5.0, 'tp1_pct': 10.0, 'tp2_pct': 15.0},
               'strategy_v1': {'enabled': True}}
        prior = {'entry_price': 34.0, 'stop_loss': 32.3, 'initial_stop_loss': 32.3,
                 'take_profit_1': 37.4, 'take_profit_2': 39.1, 'auto_cost_plan': True}
        pos = {'code': '002080', 'name': '中材科技', 'type': 'stock', 'quantity': 200, 'cost': 31.0}
        plan = tl.build_cost_auto_plan(cfg, pos, synced_asof=self.ts, prior_plan=prior, preserve_stop_floor=True)
        self.assertEqual(plan['stop_loss'], 32.3)
        self.assertTrue(plan['stop_floor_locked'])
        self.assertEqual(plan['actual_entry'], 31.0)
        self.assertEqual(plan['initial_quantity'], 200)
        cfg['trade_plans'] = {'002080': plan}
        lv = tl.make_levels(cfg, '002080', price=30.5, position=pos, asset_type='stock')
        self.assertIsNotNone(lv)
        self.assertTrue(lv['valid_order'])
        self.assertEqual(lv['stop_loss'], 32.3)

    def test_wave1_breached_stop_on_limit_down_never_vanishes_from_closeout(self):
        cards = [{
            'code': '000158', 'name': '常山北明', 'state': 'wait', 'quantity': None,
            'price': 22.66, 'limit_down_seal_yi': 4.12,
            'thresholds': [{'label': '固定止损', 'price': 26.47, 'distance_pct': -16.81}],
        }]
        items = ac._closeout_checklist(datetime(2026, 12, 15, 14, 45, tzinfo=CST), cards, [])
        self.assertTrue(any(it['code'] == '000158' and '已破固定止损' in it['kind'] for it in items))
        self.assertIn('4.12 亿元', items[0]['detail'])

    def test_wave1_gateway_stale_while_error_fallback(self):
        gateway = gw.Gateway('http://127.0.0.1:9')
        calls = {'n': 0}
        def loader():
            calls['n'] += 1
            if calls['n'] == 1:
                return {'ok_val': 42}
            raise gw.UpstreamError('upstream down', 502)
        first = gateway.cached('test_key', 0.01, loader)
        self.assertEqual(first, {'ok_val': 42})
        # Force TTL expiry while keeping entry within 24h stale window
        with gateway._cache_lock:
            gateway._cache['test_key'] = (0.0, {'ok_val': 42})
            gateway._cache['test_key'] = (gw.time.time() - 120, {'ok_val': 42})
        fallback = gateway.cached('test_key', 10, loader)
        self.assertEqual(fallback, {'ok_val': 42})

    def test_wave2_industry_alias_and_leader_excludes_held_with_divergence_channel(self):
        self.assertEqual(sff.canonical_industry_name('半导体及元件'), '半导体')
        self.assertEqual(sff.canonical_industry_name('计算机应用'), '软件开发')
        self.assertEqual(sff.canonical_industry_name('酿酒行业'), '白酒')

        pulse = {
            'score': 68, 'tier': 'warm', 'limit_up': 55, 'limit_down': 3, 'broken_rate_pct': 18.0,
            'leader_pools': {
                'sealed': [
                    {'code': '600011', 'name': '助攻1', 'sector': '半导体', 'streak': 2},
                    {'code': '600012', 'name': '助攻2', 'sector': '半导体及元件', 'streak': 1},
                ],
                'previous': [
                    {'code': '002080', 'name': '已持仓股', 'sector': '玻璃玻纤', 'streak': 2},
                    {'code': '600584', 'name': '长电科技', 'sector': '半导体', 'streak': 2},
                ],
                'broken': [],
            },
        }
        held_row = {'code': '002080', 'name': '已持仓股', 'price': 35.0, 'open': 34.5, 'high': 35.2,
                    'pct': 3.0, 'amount': 5e8, 'ask_price': 35.01, 'upper_limit': 37.4, 'source_timestamp': self.ts}
        div_row = {'code': '600584', 'name': '长电科技', 'price': 41.0, 'open': 40.8, 'high': 41.4, 'vwap': 40.9,
                   'pct': -1.2, 'amount': 12e8, 'ask_price': 41.01, 'upper_limit': 45.6, 'source_timestamp': self.ts}
        live = {'phase': 'live', 'status': '盘中', 'source': '腾讯', 'asof': self.ts,
                'eligible_rows': [held_row], 'fresh_rows': [held_row, div_row], 'shortlist': []}
        cfg = {'positions': [{'code': '002080', 'quantity': 100}]}
        card = sr._leader(pulse, live, set(), cfg=cfg)
        codes = [c['code'] for c in card['candidates']]
        self.assertNotIn('002080', codes)
        self.assertIn('600584', codes)
        self.assertEqual(card['candidates'][0]['sector_sealed_count'], 2)

    def test_wave2_bottom_fractal_rejects_intraday_low_breach_and_negative_live_pe(self):
        base_feat = {
            'chan_valid': True, 'chan_phase': '笔级中枢上方', 'chan_action': '偏买入观察',
            'last_fractal': {'kind': '底分型', 'date': '2026-12-10', 'confirmed_on': '2026-12-12',
                             'price': 20.0, 'bars_ago': 3},
            'ma5': 20.8, 'ma10': 20.5, 'ma20': 20.2, 'ma60': 19.0,
            'rsi14': 55.0, 'macd_bar': 0.12, 'macd_golden': True, 'avg_amount20': 3e8,
        }
        stocks = {'600100': base_feat, '600101': base_feat, '600102': base_feat}
        quotes = {
            '600100': {'code': '600100', 'name': '合规票', 'price': 21.0, 'open': 20.7, 'high': 21.1, 'low': 20.6,
                       'pct': 1.5, 'amount': 3.5e8, 'pe_ttm': 24.0, 'upper_limit': 22.8, 'source_timestamp': self.ts},
            '600101': {'code': '600101', 'name': '盘中破底票', 'price': 21.0, 'open': 20.7, 'high': 21.1, 'low': 19.5,
                       'pct': 1.5, 'amount': 3.5e8, 'pe_ttm': 24.0, 'upper_limit': 22.8, 'source_timestamp': self.ts},
            '600102': {'code': '600102', 'name': '实时亏损票', 'price': 21.0, 'open': 20.7, 'high': 21.1, 'low': 20.6,
                       'pct': 1.5, 'amount': 3.5e8, 'pe_ttm': -18.5, 'upper_limit': 22.8, 'source_timestamp': self.ts},
        }
        cands, matched = sr._bottom_fractal_score_and_filter(stocks, quotes, held=set(), excluded=set(), now=self.now)
        self.assertEqual(matched, 1)
        self.assertEqual(cands[0]['code'], '600100')
        self.assertEqual(cands[0]['stop_loss'], 20.0)
        self.assertEqual(cands[0]['one_lot_cost'], 2100.0)

    def test_wave2_review_mode_populates_after_close_candidates(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            write(out / sr.PATTERN_CACHE, {
                'completed_day': '2026-12-14', 'scanned_at': self.ts, 'scanned_count': 60,
                'stocks': {
                    '002422': {
                        'chan_valid': True, 'chan_phase': '笔级中枢上方', 'chan_action': '偏买入观察',
                        'last_fractal': {'kind': '底分型', 'date': '2026-12-10', 'confirmed_on': '2026-12-12',
                                         'price': 43.0, 'bars_ago': 3},
                        'ma5': 45.0, 'ma10': 44.5, 'ma20': 43.8, 'ma60': 42.0,
                        'ma20_prev5': 43.2, 'ma60_prev10': 41.5, 'high20': 47.0, 'days_since_high20': 6,
                        'pullback_low': 43.5, 'pullback_dd_pct': 7.45, 'vol_ratio5_20': 0.8, 'avg_amount20': 4e8,
                        'rsi14': 56.0, 'macd_bar': 0.2, 'macd_golden': False,
                    }
                },
            })
            row = {'code': '002422', 'name': '科伦药业', 'price': 45.6, 'open': 45.2, 'high': 45.8, 'low': 45.0,
                   'pct': 1.2, 'amount': 3.2e8, 'ask_price': 45.61, 'upper_limit': 49.9, 'pe_ttm': 28.0,
                   'source_timestamp': self.ts}
            live_closed = {
                'phase': 'closed', 'status': '今日已收盘', 'source': '腾讯公开行情', 'asof': None,
                'shortlist': [], 'next_refresh_in': 30,
                'review_snapshot': {'asof': self.ts, 'day': '2026-12-15', 'universe_count': 5000,
                                    'fresh_rows': [row], 'eligible_rows': [row]},
            }
            ctx = sr.RecommendationContext(out)
            rec = sr.build_recommendations({}, {}, [], live_closed, ctx, now=self.now, completed_day='2026-12-14')
            bf = rec['strategies']['bottom_fractal']
            self.assertEqual(bf['status'], 'review')
            self.assertEqual(bf['candidates'][0]['price_kind'], 'review')
            self.assertFalse(bf['candidates'][0]['tradeable'])
            self.assertTrue(bf['candidates'][0]['review_only'])

    def test_wave3_gateway_shapes_stock_chan_levels_paper_nan_and_market_rs(self):
        shaped_stock = gw.shape_stock({
            'code': '002422', 'name': '科伦药业', 'asset_type': 'stock',
            'ohlcv_daily': [{'date': '2026-12-15', 'open': 45.0, 'high': 46.0, 'low': 44.8, 'close': 45.6, 'volume': 100000}],
            'levels': {'reference': 45.0, 'stop_loss': 42.75, 'take_profit_1': 49.5, 'take_profit_2': 51.75,
                       'stop_source': '手动设置', 'manual': True, 'fixed': True},
            'technical': {'macd': {'status': '金叉', 'dif': 0.52, 'dea': 0.41, 'bar': 0.22, 'golden_cross': True}},
            'chan': {
                'pivot': {'lower': 43.2, 'upper': 45.1, 'start_date': '2026-11-20', 'end_date': '2026-12-10'},
                'recent_fractals': [{'kind': '底分型', 'date': '2026-12-08', 'confirmed_on': '2026-12-10', 'price': 43.2, 'bars_ago': 3}],
                'recent_points': [{'kind': '三买候选', 'date': '2026-12-11', 'price': 45.2, 'note': '突破回踩'}],
            },
        })
        self.assertEqual(shaped_stock['plan']['locked_levels']['stop_loss'], 42.75)
        self.assertEqual(shaped_stock['chan']['pivot']['lower'], 43.2)
        self.assertEqual(shaped_stock['chan']['recent_fractals'][0]['kind'], '底分型')
        self.assertTrue(shaped_stock['technical']['macd']['golden_cross'])

        paper = gw.shape_short_term_paper({
            'equity': 101234.5, 'cash': 80000.0, 'market_value': 21234.5,
            'return_pct': float('nan'), 'max_drawdown_pct': float('inf'),
            'positions': [{'code': '002422', 'name': '科伦药业', 'quantity': 200, 'sellable': 200,
                           'avg_cost': 44.0, 'last_price': 45.6, 'stop_loss': 42.24, 'tp1': 46.86, 'tp2': 49.28}],
        })
        encoded = json.dumps(paper, allow_nan=False)
        self.assertIn('002422', encoded)
        self.assertIsNone(paper['account']['return_pct'])
        self.assertIsNone(paper['account']['max_drawdown_pct'])
        self.assertGreater(paper['positions'][0]['stop_distance_pct'], 0)

        mkt = gw.shape_market({'valid': True, 'score': 62}, sectors_rs=[
            {'name': '电网设备', 'pct': 2.62, '近5日RS%': 7.81, '上涨占比%': 92.1, 'leader': '新特电气', 'leader_pct': 19.98},
        ])
        self.assertEqual(mkt['sectors']['rs_rank'][0]['name'], '电网设备')
        self.assertEqual(mkt['sectors']['rs_rank'][0]['rs5'], 7.81)


class TieredMarketGateTests(unittest.TestCase):
    def _idx(self, *, bull=False, above20=False):
        return {'valid': True, 'is_bull': bull, 'above_ma20': above20}

    def test_resolve_tiered_market_gate_all_tiers(self):
        from market_pulse import resolve_tiered_market_gate

        # Tier 1: pass via v1_gate='pass' without red flags
        clean_pulse = {
            'score': 58, 'limit_down': 6, 'broken_rate_pct': 18.0,
            'indices': [self._idx(bull=True, above20=True), self._idx(bull=False, above20=True)],
        }
        g_pass = resolve_tiered_market_gate(clean_pulse, v1_gate='pass')
        self.assertEqual(g_pass['tier'], 'pass')
        self.assertIsNone(g_pass['exposure_cap_pct'])
        self.assertEqual(g_pass['risk_multiplier'], 1.0)
        self.assertIn('short', g_pass['allowed_strategies'])

        # Tier 1: pass via >=2 bull indices + score>=55 even if v1_gate=='blocked'
        two_bull_pulse = {
            'score': 60, 'limit_down': 5, 'broken_rate_pct': 20.0,
            'indices': [
                self._idx(bull=True, above20=True),
                self._idx(bull=True, above20=True),
                self._idx(bull=False, above20=False),
                self._idx(bull=False, above20=False),
            ],
        }
        g_bull = resolve_tiered_market_gate(two_bull_pulse, v1_gate='blocked')
        self.assertEqual(g_bull['tier'], 'pass')

        # Tier 2: cautious (oscillation trial <=35%)
        cautious_pulse = {
            'score': 49, 'limit_down': 12, 'broken_rate_pct': 24.5,
            'indices': [
                self._idx(bull=False, above20=True),
                self._idx(bull=False, above20=True),
                self._idx(bull=False, above20=False),
                self._idx(bull=False, above20=False),
            ],
        }
        g_cautious = resolve_tiered_market_gate(cautious_pulse, v1_gate='blocked')
        self.assertEqual(g_cautious['tier'], 'cautious')
        self.assertEqual(g_cautious['exposure_cap_pct'], 35.0)
        self.assertEqual(g_cautious['risk_multiplier'], 0.5)
        self.assertIn('bottom_fractal', g_cautious['allowed_strategies'])
        self.assertIn('uptrend_pullback', g_cautious['allowed_strategies'])
        self.assertNotIn('short', g_cautious['allowed_strategies'])
        self.assertNotIn('portfolio', g_cautious['allowed_strategies'])

        # Tier 3: blocked on panic red lines (e.g. 2026-12-15 live market: score=46, ld=31, br=41.2%)
        panic_pulse = {
            'score': 46, 'limit_down': 31, 'broken_rate_pct': 41.2,
            'indices': [
                self._idx(bull=False, above20=True),
                self._idx(bull=False, above20=True),
                self._idx(bull=False, above20=False),
                self._idx(bull=False, above20=False),
            ],
        }
        g_panic = resolve_tiered_market_gate(panic_pulse, v1_gate='blocked')
        self.assertEqual(g_panic['tier'], 'blocked')
        self.assertEqual(g_panic['exposure_cap_pct'], 0.0)
        self.assertEqual(g_panic['risk_multiplier'], 0.0)
        self.assertIn('跌停 31 只', g_panic['reason'])
        self.assertIn('炸板率 41.2%', g_panic['reason'])

        # Tier 3: blocked when 0/4 indices above MA20 or score < 45
        g_zero = resolve_tiered_market_gate({
            'score': 50, 'limit_down': 5, 'broken_rate_pct': 18.0,
            'indices': [self._idx(above20=False), self._idx(above20=False)],
        }, v1_gate='blocked')
        self.assertEqual(g_zero['tier'], 'blocked')

        g_cold = resolve_tiered_market_gate({
            'score': 42, 'limit_down': 5, 'broken_rate_pct': 18.0,
            'indices': [self._idx(above20=True), self._idx(above20=True)],
        }, v1_gate='blocked')
        self.assertEqual(g_cold['tier'], 'blocked')

        # Unknown when pulse is missing/stale even if v1_gate='pass' (fail-closed)
        self.assertEqual(resolve_tiered_market_gate({}, v1_gate='pass')['tier'], 'unknown')
        self.assertEqual(resolve_tiered_market_gate({}, v1_gate=None)['tier'], 'unknown')

    def test_portfolio_risk_overlay_oscillation_trial_and_legacy_compat(self):
        import pandas as pd
        import portfolio_risk_overlay as pro

        # 70-day declining benchmark frame (close below falling MA20)
        df = pd.DataFrame([
            {'date': f'2026-09-{i+1:02d}', 'close': 4300.0 - i * 4.0, 'open': 4300.0 - i * 4.0,
             'high': 4310.0 - i * 4.0, 'low': 4290.0 - i * 4.0, 'volume': 1e8}
            for i in range(70)
        ])

        # Without pulse_doc -> legacy bear_defensive (0.0 / 0.0)
        reg_legacy = pro.market_regime(df, base_exposure_pct=80.0)
        self.assertEqual(reg_legacy['regime'], 'bear_defensive')
        self.assertEqual(reg_legacy['exposure_cap_pct'], 0.0)
        self.assertEqual(reg_legacy['risk_multiplier'], 0.0)

        # With cautious pulse_doc -> oscillation_trial (<=35%, 0.5x)
        cautious_pulse = {
            'valid': True, 'score': 51, 'limit_down': 10, 'broken_rate_pct': 22.0,
            'indices': [self._idx(above20=True), self._idx(above20=True), self._idx(above20=False)],
        }
        reg_trial = pro.market_regime(df, base_exposure_pct=80.0, pulse_doc=cautious_pulse)
        self.assertEqual(reg_trial['regime'], 'oscillation_trial')
        self.assertEqual(reg_trial['exposure_cap_pct'], 35.0)
        self.assertEqual(reg_trial['risk_multiplier'], 0.5)
        comb = pro.combine_risk_scaling(
            {'per_trade_risk': 300.0, 'max_exposure_pct': 80.0, 'fee_reserve': 10.0},
            regime_info=reg_trial,
            dd_info={'tier': 'normal', 'risk_multiplier': 1.0, 'exposure_cap_pct': 80.0, 'reason': None},
            regime_sizing=True,
        )
        self.assertFalse(comb['blocked'])
        self.assertEqual(comb['max_exposure_pct'], 35.0)
        self.assertEqual(comb['risk_multiplier'], 0.5)

        # With panic pulse_doc -> remains bear_defensive (0.0 / 0.0)
        panic_pulse = {
            'valid': True, 'score': 46, 'limit_down': 30, 'broken_rate_pct': 40.0,
            'indices': [self._idx(above20=True), self._idx(above20=True)],
        }
        reg_panic = pro.market_regime(df, base_exposure_pct=80.0, pulse_doc=panic_pulse)
        self.assertEqual(reg_panic['regime'], 'bear_defensive')
        self.assertEqual(reg_panic['exposure_cap_pct'], 0.0)

    def test_recommendations_and_gateway_expose_tiered_market_gate(self):
        import mp_gateway as gw
        import stock_recommendations as sr
        from market_pulse import resolve_tiered_market_gate

        cautious_pulse = {
            'valid': True, 'score': 50, 'limit_down': 10, 'broken_rate_pct': 20.0,
            'limit_up': 45, 'up_pct': 52.0, 'turnover_wan_yi': 1.45,
            'indices': [self._idx(above20=True), self._idx(above20=True), self._idx(above20=False)],
        }
        tg = resolve_tiered_market_gate(cautious_pulse, v1_gate='blocked')
        self.assertEqual(tg['tier'], 'cautious')

        q_row = {
            'code': '000999', 'name': '测试股', 'price': 20.80, 'pct': 2.5,
            'open': 20.40, 'high': 20.90, 'low': 20.30, 'amount': 4.5e8,
            'ask_price': 20.81, 'upper_limit': 22.30, 'pe_ttm': 18.0,
            'turnover': 6.5, 'vwap': 20.55,
            'source_timestamp': '2026-12-15T10:30:00+08:00',
        }
        live = {
            'phase': 'live',
            'status': '盘中实时',
            'source': '腾讯实时盘口',
            'asof': '2026-12-15T10:30:00+08:00',
            'fresh_rows': [q_row],
            'eligible_rows': [q_row],
            'shortlist': [q_row],
            'universe_count': 100,
            'eligible_count': 1,
        }
        snap = {
            'asof': '2026-12-14',
            'scanned_count': 180,
            'stocks': {
                '000999': {
                    'chan_valid': True,
                    'last_fractal': {'kind': '底分型', 'date': '2026-12-12', 'confirmed_on': '2026-12-14', 'price': 19.80, 'bars_ago': 2},
                    'chan_phase': '中枢上方', 'chan_action': '偏多观察', 'recent_buy_point': '三买',
                    'ma5': 20.3, 'ma10': 20.1, 'ma20': 19.9, 'ma60': 19.2,
                    'avg_amount20': 3.5e8, 'macd_bar': 0.25, 'macd_golden': True, 'rsi14': 56.0,
                },
            },
        }
        bf = sr._bottom_fractal(live, cautious_pulse, 'blocked', snap, set(), tiered_gate=tg)
        self.assertEqual(bf['status'], 'ready')
        self.assertEqual(bf['tone'], 'watch')
        self.assertIn('≤35%', bf['action'])
        self.assertEqual(len(bf['candidates']), 1)

        # Short strategy stays defensive (watch, no tradeable chase) in cautious tier
        sh = sr._short(live, cautious_pulse, 'blocked', tiered_gate=tg)
        self.assertEqual(sh['status'], 'watch')
        self.assertIn('禁用短线追高', sh['action'])
        self.assertFalse(sh['candidates'][0]['tradeable'])

        # Gateway shapes carry market_gate on both market and recommendations endpoints
        mkt = gw.shape_market({**cautious_pulse, 'tiered_gate': tg})
        self.assertEqual(mkt['market_gate']['tier'], 'cautious')
        self.assertEqual(mkt['market_gate']['exposure_cap_pct'], 35.0)

        rec = gw.shape_recommendations({'generated_at': '2026-12-15T10:30:00+08:00', 'market_gate': tg, 'strategies': {}})
        self.assertEqual(rec['market_gate']['tier'], 'cautious')
        self.assertIn('bottom_fractal', rec['market_gate']['allowed_strategies'])


if __name__ == '__main__':
    unittest.main()
