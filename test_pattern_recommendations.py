"""Unit tests for bottom-fractal and uptrend-pullback recommendation algorithms."""
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

import pandas as pd

import mp_gateway as gw
import stock_recommendations as sr
from strategy_runtime import CST, write


def _make_live(rows, now, *, phase='live'):
    ts = now.isoformat()
    return {
        'phase': phase,
        'status': '盘中强势股 · 卖一有挂单' if phase == 'live' else '午间休市，13:00 恢复盘中检测',
        'source': '腾讯公开行情',
        'asof': ts if phase == 'live' else None,
        'shortlist': rows[:5],
        'eligible_rows': rows,
        'fresh_rows': rows,
        'universe_count': len(rows),
        'eligible_count': len(rows),
        'next_refresh_in': 30,
    }


def _make_uptrend_pullback_df(n=140):
    """Build a valid completed daily OHLCV DataFrame: rising trend -> 6% shrinking pullback -> stabilizing."""
    start = datetime(2026, 5, 1)
    rows = []
    price = 20.0
    for i in range(n):
        d = start + timedelta(days=i)
        if i < n - 8:
            # Smooth uptrend with mild oscillations so Chan & technicals are valid
            price = 20.0 + i * 0.14 + (0.6 if (i // 5) % 2 == 0 else -0.3)
            vol = 12_000_000
        elif i == n - 8:
            # 20-day peak 8 bars ago
            price = 42.0
            vol = 18_000_000
        elif i < n - 1:
            # Shrinking-volume pullback (~6.5%)
            step = i - (n - 8)
            price = 42.0 - step * 0.42
            vol = 7_500_000
        else:
            # Stabilizing day
            price = 39.8
            vol = 8_200_000
        o = round(price * 0.995, 2)
        c = round(price, 2)
        h = round(max(o, c) * 1.012, 2)
        lo = round(min(o, c) * 0.988, 2)
        rows.append({
            'date': pd.Timestamp(d.date()),
            'open': o, 'high': h, 'low': lo, 'close': c,
            'volume': float(vol), 'amount': float(vol * c),
        })
    return pd.DataFrame(rows)


class PatternRecommendationsTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 14, 14, 5, tzinfo=CST)
        self.ts = self.now.isoformat()
        self.completed = '2026-12-11'

    def test_extract_daily_pattern_features_computes_trend_and_shrinkage(self):
        df = _make_uptrend_pullback_df()
        feat = sr.extract_daily_pattern_features('002422', df)
        self.assertIsNotNone(feat)
        self.assertEqual(feat['code'], '002422')
        self.assertGreater(feat['ma20'], feat['ma20_prev5'])
        self.assertGreater(feat['ma20'], feat['ma60'])
        self.assertGreaterEqual(feat['days_since_high20'], 2)
        self.assertGreater(feat['pullback_dd_pct'], 3.8)
        self.assertLess(feat['vol_ratio5_20'], 0.95)
        self.assertGreater(feat['avg_amount20'], 1e8)

    def test_bottom_fractal_filters_weak_loss_and_ranks_strong_candidates(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            # Cache fundamentals: 002422 strong profit, 002714 loss-making
            write(out / 'fundamentals_cache' / '002422.json', {
                'available': True, 'fetched_at': self.ts, 'report_period': '2026-09-30',
                'profit_yoy': 22.18, 'pe_ttm': 36.5,
            })
            write(out / 'fundamentals_cache' / '002714.json', {
                'available': True, 'fetched_at': self.ts, 'report_period': '2026-09-30',
                'profit_yoy': -163.0, 'pe_ttm': -29.8,
            })
            base_feat = {
                'chan_valid': True, 'chan_phase': '笔级中枢上方（偏强，仍可能回调）', 'chan_action': '偏买入观察',
                'last_fractal': {'kind': '底分型', 'date': '2026-12-08', 'confirmed_on': '2026-12-11',
                                 'price': 43.88, 'bars_ago': 3},
                'ma5': 45.2, 'ma10': 44.8, 'ma20': 44.0, 'ma60': 42.1,
                'rsi14': 57.4, 'macd_bar': 0.25, 'macd_golden': False,
                'avg_amount20': 4e8, 'pivot_lower': 43.88, 'pivot_upper': 44.89,
                'recent_buy_point': '三买候选',
            }
            stocks = {
                '002422': base_feat,
                '002714': {**base_feat, 'recent_buy_point': None},  # loss-making -> rejected
                '600001': {**base_feat, 'chan_phase': '笔级中枢下方（偏弱，仍可能反弹）'},  # below pivot -> rejected
                '600002': {**base_feat, 'last_fractal': {**base_feat['last_fractal'], 'price': 46.5}},  # broken low -> rejected
                '600276': {**base_feat, 'recent_buy_point': None, 'ma5': 48.9, 'ma20': 48.0, 'ma60': 47.2,
                           'last_fractal': {'kind': '底分型', 'date': '2026-12-07', 'confirmed_on': '2026-12-08',
                                            'price': 47.2, 'bars_ago': 5}},
            }
            quotes = {
                '002422': {'code': '002422', 'name': '科伦药业', 'price': 45.6, 'open': 45.3, 'high': 45.9,
                           'pct': 1.2, 'amount': 3e8, 'ask_price': 45.61, 'upper_limit': 49.9, 'source_timestamp': self.ts},
                '002714': {'code': '002714', 'name': '亏损股', 'price': 45.5, 'open': 45.2, 'high': 45.8,
                           'pct': 1.0, 'amount': 5e8, 'ask_price': 45.51, 'upper_limit': 49.9, 'source_timestamp': self.ts},
                '600001': {'code': '600001', 'name': '中枢下方', 'price': 45.5, 'open': 45.2, 'high': 45.8,
                           'pct': 1.0, 'amount': 3e8, 'ask_price': 45.51, 'upper_limit': 49.9, 'source_timestamp': self.ts},
                '600002': {'code': '600002', 'name': '破位股', 'price': 45.5, 'open': 45.2, 'high': 45.8,
                           'pct': 1.0, 'amount': 3e8, 'ask_price': 45.51, 'upper_limit': 49.9, 'source_timestamp': self.ts},
                '600276': {'code': '600276', 'name': '恒瑞医药', 'price': 49.3, 'open': 48.9, 'high': 49.6,
                           'pct': 1.5, 'amount': 12e8, 'ask_price': 49.31, 'upper_limit': 53.5, 'source_timestamp': self.ts},
            }
            cands, matched = sr._bottom_fractal_score_and_filter(
                stocks, quotes, held=set(), excluded=set(), output=out, now=self.now,
            )
            self.assertEqual(matched, 2)
            self.assertEqual([c['code'] for c in cands], ['002422', '600276'])
            self.assertIn('三买候选', cands[0]['reason'])
            self.assertFalse(cands[0]['tradeable'])

    def test_uptrend_pullback_filters_chasing_and_heavy_volume(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            base_feat = {
                'ma5': 45.4, 'ma10': 45.0, 'ma20': 44.0, 'ma60': 42.1,
                'ma20_prev5': 43.3, 'ma60_prev10': 41.6,
                'high20': 46.96, 'days_since_high20': 6, 'pullback_low': 43.88, 'pullback_dd_pct': 6.56,
                'vol_ratio5_20': 0.77, 'avg_amount20': 4e8,
                'rsi14': 57.4, 'macd_bar': 0.25, 'macd_golden': False,
                'chan_phase': '笔级中枢上方（偏强，仍可能回调）',
                'last_fractal': {'kind': '底分型', 'bars_ago': 3},
            }
            stocks = {
                '002422': base_feat,
                '600010': {**base_feat, 'vol_ratio5_20': 1.35},  # heavy volume -> rejected
                '600011': {**base_feat},  # chasing +6.5% -> rejected
                '600012': {**base_feat, 'ma20_prev5': 44.5},  # MA20 falling -> rejected
            }
            quotes = {
                '002422': {'code': '002422', 'name': '科伦药业', 'price': 45.8, 'open': 45.4, 'high': 46.1,
                           'pct': 1.3, 'amount': 3e8, 'ask_price': 45.81, 'upper_limit': 49.9, 'source_timestamp': self.ts},
                '600010': {'code': '600010', 'name': '放量出货', 'price': 45.8, 'open': 45.4, 'high': 46.1,
                           'pct': 1.3, 'amount': 3e8, 'ask_price': 45.81, 'upper_limit': 49.9, 'source_timestamp': self.ts},
                '600011': {'code': '600011', 'name': '追高票', 'price': 48.0, 'open': 45.5, 'high': 48.2,
                           'pct': 6.5, 'amount': 3e8, 'ask_price': 48.01, 'upper_limit': 49.9, 'source_timestamp': self.ts},
                '600012': {'code': '600012', 'name': '均线向下', 'price': 45.8, 'open': 45.4, 'high': 46.1,
                           'pct': 1.3, 'amount': 3e8, 'ask_price': 45.81, 'upper_limit': 49.9, 'source_timestamp': self.ts},
            }
            cands, matched = sr._uptrend_pullback_score_and_filter(
                stocks, quotes, held=set(), excluded=set(), output=out, now=self.now,
            )
            self.assertEqual(matched, 1)
            self.assertEqual(cands[0]['code'], '002422')
            self.assertIn('回调 -6.6%', cands[0]['reason'])

    def test_build_recommendations_and_gateway_projection_end_to_end(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            write(out / 'market_pulse.json', {
                'valid': True, 'score': 68, 'tier': 'warm', 'updated_at': self.ts, 'asof': self.ts,
                'pool_day': '2026-12-14', 'limit_up': 45, 'limit_down': 4, 'broken_rate_pct': 20.0,
                'leader_pools': {'sealed': [], 'previous': [], 'broken': []},
            })
            write(out / sr.PATTERN_CACHE, {
                'completed_day': self.completed,
                'scanned_at': self.ts,
                'scanned_count': 88,
                'stocks': {
                    '002422': {
                        'chan_valid': True, 'chan_phase': '笔级中枢上方（偏强，仍可能回调）', 'chan_action': '偏买入观察',
                        'last_fractal': {'kind': '底分型', 'date': '2026-12-08', 'confirmed_on': '2026-12-11',
                                         'price': 43.88, 'bars_ago': 3},
                        'ma5': 45.4, 'ma10': 45.0, 'ma20': 44.0, 'ma60': 42.1,
                        'ma20_prev5': 43.3, 'ma60_prev10': 41.6,
                        'high20': 46.96, 'days_since_high20': 6, 'pullback_low': 43.88, 'pullback_dd_pct': 6.56,
                        'vol_ratio5_20': 0.77, 'avg_amount20': 4e8,
                        'rsi14': 57.4, 'macd_bar': 0.25, 'macd_golden': False,
                        'pivot_lower': 43.88, 'pivot_upper': 44.89, 'recent_buy_point': '三买候选',
                    },
                },
            })
            row = {'code': '002422', 'name': '科伦药业', 'price': 45.6, 'open': 45.3, 'high': 45.9,
                   'pct': 1.2, 'amount': 3e8, 'ask_price': 45.61, 'upper_limit': 49.9, 'source_timestamp': self.ts}
            ctx = sr.RecommendationContext(out)
            meta = {'mode': 'live', 'scan_ok': True, 'verified_asof': self.completed,
                    'v1_screen': {'market_gate': 'pass'}}
            rec = sr.build_recommendations({}, meta, [], _make_live([row], self.now), ctx,
                                           now=self.now, completed_day=self.completed)
            for key in ('bottom_fractal', 'uptrend_pullback'):
                sec = rec['strategies'][key]
                self.assertEqual(sec['status'], 'ready')
                self.assertEqual(sec['tone'], 'good')
                self.assertEqual(sec['candidates'][0]['code'], '002422')

            shaped = gw.shape_recommendations(rec)
            public = gw.shape_web_recommendations(shaped)
            self.assertIn('bottom_fractal', public['strategies'])
            self.assertIn('uptrend_pullback', public['strategies'])
            self.assertEqual(public['strategies']['bottom_fractal']['candidates'][0]['code'], '002422')
            self.assertTrue(public['strategies']['uptrend_pullback']['metrics'])

            # Closed session returns closed & empty candidates
            rec_closed = sr.build_recommendations({}, meta, [], _make_live([], self.now, phase='break'), ctx,
                                                  now=self.now, completed_day=self.completed)
            self.assertEqual(rec_closed['strategies']['bottom_fractal']['status'], 'closed')
            self.assertEqual(rec_closed['strategies']['uptrend_pullback']['candidates'], [])


if __name__ == '__main__':
    unittest.main()
