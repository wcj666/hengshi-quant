"""Regression coverage for data shared by the strategy, watchlist, and paper engine."""
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from market_pulse import PULSE_FILE
from mp_gateway import shape_recommendations, shape_web_recommendations
from paper_entry_confirmation import entry_blockers
import paper_short_term as paper
from sector_fund_flow import save_snapshot
from stock_recommendations import RecommendationContext, build_recommendations
from strategy_runtime import CST, _account_view, ledger_hash, write
from test_paper_short_term import _make_quote
from test_strategy_risk import account, configuration, run


class SharedSignalRegressions(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name)
        self.now = datetime(2026, 12, 11, 14, 40, tzinfo=CST)
        days = [self.now.date() - timedelta(days=offset) for offset in range(110, -1, -1)]
        self.sessions = [day.isoformat() for day in days if day.weekday() < 5]
        self.previous = self.sessions[-2]
        write(self.output / 'strategy_calendar.json', {'verified': True, 'dates': self.sessions})
        self.cfg = configuration()
        self.cfg['strategy_v1']['regime_sizing'] = True
        self.cfg['watchlist'] = [{'code': '600001', 'name': '量价候选', 'type': 'stock', 'sector': '电网设备'}]
        self.cfg_path = self.output / 'config.json'
        write(self.cfg_path, self.cfg)
        self.context = RecommendationContext(self.output)
        worker = patch.object(self.context, '_schedule')
        worker.start()
        self.addCleanup(worker.stop)

    def benchmark(self, sessions):
        history = [
            {'date': day, 'open': 3000 + offset, 'high': 3010 + offset,
             'low': 2990 + offset, 'close': 3005 + offset, 'volume': 1e8}
            for offset, day in enumerate(sessions)
        ]
        write(self.output / 'strategy_evidence' / 'benchmark.json', {'history': history})

    def pulse(self, stamp=None, **fields):
        payload = {
            'valid': True, 'updated_at': (stamp or self.now).isoformat(),
            'pool_day': self.sessions[-1], 'score': 72, 'tier': 'warm',
            'limit_up': 50, 'limit_down': 3, 'broken_rate_pct': 12,
            'leader_pools': {'previous': [
                {'code': '600001', 'name': '量价候选', 'streak': 2, 'sector': '电网设备'},
            ]},
            **fields,
        }
        write(self.output / PULSE_FILE, payload)

    def quote(self):
        return _make_quote('600001', '量价候选', price=20, pct=6.95, open_px=19.8,
                           high=20.05, prev_close=18.7, vwap=19.9, now=self.now)

    def recommendations(self, gate='pass'):
        q = self.quote()
        row = dict(q, source_timestamp=self.now.isoformat(), amount=3e8, ask_price=q['ask1'])
        live = {'phase': 'live', 'status': '盘中有效盘口', 'source': '测试行情',
                'asof': row['source_timestamp'], 'shortlist': [row], 'eligible_rows': [row],
                'fresh_rows': [row], 'next_refresh_in': 30}
        meta = {'mode': 'live', 'scan_ok': True, 'verified_asof': self.previous,
                'v1_screen': {'market_gate': gate}}
        return build_recommendations(self.cfg, meta, [], live, self.context,
                                     now=self.now, completed_day=self.previous)

    def sizing(self):
        context = _account_view(self.output, self.cfg, account(ledger_hash=ledger_hash(self.cfg)), self.now)
        return context, run(self.cfg, context, price=self.quote()['price'])['sizing'][0]

    def test_v2_gate_closes_until_expected_and_complete_benchmark_is_restored(self):
        self.pulse()
        for sessions in (None, self.sessions[:-2], self.sessions[-40:-1]):
            with self.subTest(sessions=len(sessions or [])):
                if sessions is not None:
                    self.benchmark(sessions)
                context, size = self.sizing()
                self.assertTrue(context['benchmark_stale'])
                self.assertEqual(context['benchmark_expected_asof'], self.previous)
                self.assertEqual(size['max_buy_shares'], 0)
                self.assertIn('大盘待核验', size['reason'])
        self.benchmark(self.sessions)
        context, size = self.sizing()
        self.assertFalse(context['benchmark_stale'])
        self.assertEqual(context['benchmark_asof'], self.previous)
        self.assertEqual(context['market_regime']['regime'], 'strong_bull')
        self.assertGreaterEqual(size['max_buy_shares'], 100)

    def test_stale_pulse_leaves_verified_books_visible_and_paper_stop_active(self):
        self.benchmark(self.sessions)
        buy_time = self.now - timedelta(days=1)
        paper.execute_manual_short_trade(
            self.output, '600010', 'buy', 100, '回归测试旧仓', now=buy_time,
            quote_fetcher=lambda _: {'600010': _make_quote('600010', '旧仓', price=20, now=buy_time)},
        )
        self.pulse(self.now - timedelta(seconds=180))
        active = self.recommendations()['strategies']
        for key in ('short', 'portfolio'):
            self.assertEqual(active[key]['status'], 'ready')
            self.assertTrue(active[key]['candidates'][0]['tradeable'])
        self.assertTrue(paper.resolve_market_gate(self.output, paper.DEFAULT_SETTINGS, now=self.now)['allow_new_buys'])
        self.assertGreaterEqual(self.sizing()[1]['max_buy_shares'], 100)

        without_gate = self.recommendations(gate=None)['strategies']
        self.assertTrue(all(without_gate[key]['status'] == 'watch' for key in ('short', 'portfolio')))

        self.pulse(self.now - timedelta(seconds=181))
        to_exit = _make_quote('600010', '旧仓', price=19, prev_close=20, now=self.now)
        for issue in ('stale', 'missing', 'wrong_pool_day'):
            with self.subTest(pulse=issue):
                if issue == 'missing':
                    (self.output / PULSE_FILE).unlink()
                elif issue == 'wrong_pool_day':
                    self.pulse(pool_day=self.previous)
                report = self.recommendations()
                public = shape_web_recommendations(shape_recommendations(report))['strategies']
                for key in ('short', 'portfolio'):
                    self.assertEqual(report['strategies'][key]['status'], 'watch')
                    self.assertIn('暂停新增', public[key]['action'])
                    self.assertEqual(public[key]['candidates'][0]['code'], '600001')
                    self.assertIs(public[key]['candidates'][0]['tradeable'], False)
                self.assertFalse(paper.resolve_market_gate(
                    self.output, paper.DEFAULT_SETTINGS, now=self.now)['allow_new_buys'])
                context, size = self.sizing()
                self.assertFalse(context['benchmark_stale'])
                self.assertEqual(size['max_buy_shares'], 0)
                self.assertIn('大盘情绪缺失或过期', size['reason'])
                if issue == 'stale':
                    result = paper.run_short_term_tick(
                        self.output, self.cfg_path, now=self.now,
                        quote_fetcher=lambda _: {'600010': to_exit, '600001': self.quote()},
                        ma_fetcher=lambda *_: {},
                    )
                    self.assertEqual(result['executed_count'], 1)
                    snapshot = result['snapshot']
                    self.assertFalse(snapshot['market_gate']['allow_new_buys'])
                    self.assertEqual(snapshot['positions'], [])
                    self.assertEqual(snapshot['trades'][0]['trigger'], 'stop_loss')

    def test_sector_flow_expiry_agrees_in_recommendations_and_paper(self):
        self.pulse()
        fresh_score = {}
        for age, freshness in ((180, True), (181, False), (18300, False), (-1, False)):
            with self.subTest(age=age):
                stamp = self.now - timedelta(seconds=age)
                save_snapshot(self.output, {
                    'status': 'ready', 'stale': False, 'asof': stamp.isoformat(),
                    '_all_industries': [{'name': '电网设备', 'change_pct': 2.1, 'net_yi': 6.0}],
                })
                report = self.recommendations()['strategies']
                blockers = entry_blockers(
                    self.output, {}, self.cfg, [('600001', '测试')], {'600001': self.quote()}, self.now,
                )['600001']
                self.assertEqual(any('板块行情缺失或超过3分钟' in reason for reason in blockers), not freshness)
                for key in ('portfolio', 'leader'):
                    row = report[key]['candidates'][0]
                    details = ' '.join(row['details'])
                    evidence = '资金共振' if key == 'portfolio' else '同步走强'
                    self.assertEqual(evidence in details, freshness)
                    if freshness:
                        fresh_score[key] = row['score']
                    else:
                        self.assertLess(row['score'], fresh_score[key])
                        self.assertIn('板块资金待更新', details)
                    if age >= 0:
                        self.assertIn(stamp.strftime('%m-%d %H:%M:%S'), details)
