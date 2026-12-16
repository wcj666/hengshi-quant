"""Unit & API tests for the independent short-term auto-trading paper engine."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import paper_short_term as pst
from web_dashboard import CSRF, create_app


def _make_quote(
    code='603009', name='北特科技', price=20.0, pct=3.6, *,
    open_px=19.4, high=20.1, low=19.3, prev_close=19.3,
    vwap=19.8, turnover=6.5, at_limit_up=False, at_limit_down=False,
    bid1=None, ask1=None, asset_type='stock', now=None,
):
    return {
        'code': code,
        'name': name,
        'type': asset_type,
        'price': price,
        'prev_close': prev_close,
        'open': open_px,
        'high': high,
        'low': low,
        'pct': pct,
        'turnover': turnover,
        'amount_wan': 15000.0,
        'vwap': vwap,
        'bid1': bid1 if bid1 is not None else round(price - 0.01, 2),
        'bid1_shares': 5000,
        'ask1': ask1 if ask1 is not None else round(price + 0.01, 2),
        'ask1_shares': 5000,
        'upper_limit': round(prev_close * 1.1, 2),
        'lower_limit': round(prev_close * 0.9, 2),
        'at_limit_up': at_limit_up,
        'at_limit_down': at_limit_down,
        'source_time': now.strftime('%Y%m%d%H%M%S') if now else '20261207101500',
    }


class ShortTermPaperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.output = self.root / 'output'
        self.output.mkdir(parents=True)
        (self.output / 'strategy_calendar.json').write_text(json.dumps({
            'verified': True, 'dates': ['2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09'],
        }), encoding='utf-8')
        self.cfg_path = self.root / 'config.json'
        self.cfg_path.write_text(json.dumps({
            'baseline_equity': 50000.0,
            'max_additional_loss': 5000.0,
            'cash': 50000.0,
            'positions': [],
            'watchlist': [{'code': '603009', 'name': '北特科技', 'type': 'stock'}],
        }, ensure_ascii=False), encoding='utf-8')

    def test_fees_and_settings_validation(self):
        fee_buy = pst.compute_trade_fee('stock', 'buy', 10000.0)
        self.assertEqual(fee_buy['commission'], 5.0)
        self.assertEqual(fee_buy['stamp_tax'], 0.0)
        self.assertEqual(fee_buy['transfer'], 0.1)
        self.assertEqual(fee_buy['total'], 5.1)

        fee_sell = pst.compute_trade_fee('stock', 'sell', 20000.0)
        self.assertEqual(fee_sell['commission'], 5.0)
        self.assertEqual(fee_sell['stamp_tax'], 10.0)
        self.assertEqual(fee_sell['transfer'], 0.2)
        self.assertEqual(fee_sell['total'], 15.2)

        fee_etf = pst.compute_trade_fee('etf', 'sell', 20000.0)
        self.assertEqual(fee_etf['stamp_tax'], 0.0)
        self.assertEqual(fee_etf['transfer'], 0.0)

        norm = pst.normalize_settings({'stop_loss_pct': 4.0, 'tp1_pct': 7.5, 'tp2_pct': 14.0,
                                       'custom_pool': '603009, 000417 999999 bad 600839'})
        self.assertEqual(norm['stop_loss_pct'], 4.0)
        self.assertEqual(norm['custom_pool'], ['603009', '000417', '600839'])

        with self.assertRaises(ValueError):
            pst.normalize_settings({'tp1_pct': 10.0, 'tp2_pct': 8.0})
        with self.assertRaises(ValueError):
            pst.normalize_settings({'stop_loss_pct': 99.0})

    def test_market_gate_throttles_by_pulse_score(self):
        settings = dict(pst.DEFAULT_SETTINGS)
        pulse_file = self.output / 'market_pulse.json'
        now = datetime(2026, 12, 7, 10, 30, tzinfo=pst.CST)
        pulse = {'valid': True, 'updated_at': now.isoformat(), 'pool_day': '2026-12-07'}

        pulse_file.write_text(json.dumps({**pulse, 'score': 22}), encoding='utf-8')
        g_freeze = pst.resolve_market_gate(self.output, settings, now=now)
        self.assertFalse(g_freeze['allow_new_buys'])
        self.assertEqual(g_freeze['max_exposure_pct'], 0.0)

        pulse_file.write_text(json.dumps({**pulse, 'score': 41}), encoding='utf-8')
        g_weak = pst.resolve_market_gate(self.output, settings, now=now)
        self.assertTrue(g_weak['allow_new_buys'])
        self.assertEqual(g_weak['max_exposure_pct'], 35.0)
        self.assertEqual(g_weak['max_positions'], 2)
        self.assertGreaterEqual(g_weak['min_buy_score'], 74)

        pulse_file.write_text(json.dumps({**pulse, 'score': 55}), encoding='utf-8')
        g_mid = pst.resolve_market_gate(self.output, settings, now=now)
        self.assertEqual(g_mid['max_exposure_pct'], 60.0)
        self.assertEqual(g_mid['max_positions'], 3)

        pulse_file.write_text(json.dumps({**pulse, 'score': 72}), encoding='utf-8')
        g_hot = pst.resolve_market_gate(self.output, settings, now=now)
        self.assertEqual(g_hot['max_exposure_pct'], 80.0)
        self.assertEqual(g_hot['max_positions'], 4)
        for later in (now + timedelta(minutes=4), now + timedelta(days=1)):
            g_stale = pst.resolve_market_gate(self.output, settings, now=later)
            self.assertIsNone(g_stale['pulse_score'])
            self.assertFalse(g_stale['allow_new_buys'])
            self.assertEqual(g_stale['max_exposure_pct'], 0.0)

    def test_candidate_scoring_and_anti_chase_gates(self):
        s = dict(pst.DEFAULT_SETTINGS)
        ma = {'ma5': 19.2, 'ma10': 18.8, 'ma20': 18.2, 'ret5': 8.0}

        # Healthy momentum stock passes with high score
        score, ok, blockers = pst.score_short_term_candidate(_make_quote(price=20.0, pct=3.6), ma, s)
        self.assertTrue(ok, blockers)
        self.assertGreaterEqual(score, 80)
        self.assertEqual(pst.score_short_term_candidate(_make_quote(), ma, s, score_penalty=10)[0], score - 10)
        for incomplete in ({**ma, 'ret5': 15.01}, {**ma, 'ma20': None}, {**ma, 'ma5': 20.0}):
            self.assertFalse(pst.score_short_term_candidate(_make_quote(), incomplete, s)[1])
        self.assertTrue(pst.score_short_term_candidate(_make_quote(pct=5.0), {**ma, 'ret5': 15.0}, s)[1])
        self.assertFalse(pst.score_short_term_candidate(_make_quote(pct=5.01), ma, s)[1])

        # Limit-up blocked
        _, ok_lu, blk_lu = pst.score_short_term_candidate(_make_quote(price=21.23, pct=10.0, at_limit_up=True), ma, s)
        self.assertFalse(ok_lu)
        self.assertTrue(any('涨停' in b for b in blk_lu))

        # Chasing too high blocked
        _, ok_hi, blk_hi = pst.score_short_term_candidate(_make_quote(price=20.9, pct=8.3), ma, s)
        self.assertFalse(ok_hi)
        self.assertTrue(any('防追高' in b for b in blk_hi))

        # Big upper shadow pullback blocked
        _, ok_pb, blk_pb = pst.score_short_term_candidate(_make_quote(price=20.0, high=21.0, pct=3.5), ma, s)
        self.assertFalse(ok_pb)
        self.assertTrue(any('回撤' in b for b in blk_pb))

        # Below VWAP blocked
        _, ok_vwap, blk_vwap = pst.score_short_term_candidate(_make_quote(price=19.6, vwap=20.0, pct=2.0), ma, s)
        self.assertFalse(ok_vwap)
        self.assertTrue(any('VWAP' in b for b in blk_vwap))

    def test_exit_discipline_t1_stop_tp_trailing_and_time_stop(self):
        s = dict(pst.DEFAULT_SETTINGS)
        day1 = datetime(2026, 12, 7, 10, 30, tzinfo=pst.CST)
        day2 = datetime(2026, 12, 8, 10, 30, tzinfo=pst.CST)
        day6_tail = datetime(2026, 12, 14, 14, 45, tzinfo=pst.CST)
        day4_tail = datetime(2026, 12, 10, 14, 45, tzinfo=pst.CST)

        pos = {
            'code': '603009', 'name': '北特科技', 'type': 'stock', 'quantity': 400,
            'avg_cost': 20.0, 'buy_date': '2026-12-07', 'peak_price': 20.0,
            'stop_loss': 19.1, 'tp1': 21.6, 'tp2': 23.0,
            'tp1_done': False, 'breakeven_raised': False,
        }

        # T+1 locked even if price crashes below stop_loss on same day
        sell, qty, trig, _ = pst.evaluate_position_exit(pos, _make_quote(price=18.5, pct=-7.5), None, s, day1)
        self.assertFalse(sell)
        self.assertEqual(trig, 't1_locked')

        # Limit down cannot sell next day
        sell, qty, trig, _ = pst.evaluate_position_exit(pos, _make_quote(price=18.0, pct=-10.0, at_limit_down=True), None, s, day2)
        self.assertFalse(sell)
        self.assertEqual(trig, 'limit_down')

        # Rigid stop-loss next day sells all 400
        sell, qty, trig, _ = pst.evaluate_position_exit(pos, _make_quote(price=19.05, pct=-4.75), None, s, day2)
        self.assertTrue(sell)
        self.assertEqual(qty, 400)
        self.assertEqual(trig, 'stop_loss')

        # TP1 sells half (200)
        sell, qty, trig, _ = pst.evaluate_position_exit(pos, _make_quote(price=21.65, pct=4.0), None, s, day2)
        self.assertTrue(sell)
        self.assertEqual(qty, 200)
        self.assertEqual(trig, 'take_profit_1')

        # TP2 sells full quantity
        sell, qty, trig, _ = pst.evaluate_position_exit(pos, _make_quote(price=23.05, pct=6.0), None, s, day2)
        self.assertTrue(sell)
        self.assertEqual(qty, 400)
        self.assertEqual(trig, 'take_profit_2')

        # Trailing profit lock: peak reached +7%; the subsequent drop exceeds 3.5%
        pos_trail = {**pos, 'peak_price': 21.4}
        sell, qty, trig, _ = pst.evaluate_position_exit(pos_trail, _make_quote(price=20.64, pct=1.0), None, s, day2)
        self.assertTrue(sell)
        self.assertEqual(trig, 'trailing_stop')
        self.assertEqual(qty, 400)

        # Time stop after 5 trading days at 14:45 with mediocre gain
        sell, qty, trig, _ = pst.evaluate_position_exit(pos, _make_quote(price=20.4, pct=0.5), {'ma5': 20.5}, s, day6_tail)
        self.assertTrue(sell)
        self.assertEqual(trig, 'time_stop')

        # 3-day weak rotation below MA5 at 14:45
        sell, qty, trig, _ = pst.evaluate_position_exit(pos, _make_quote(price=20.1, pct=-0.5), {'ma5': 20.35}, s, day4_tail)
        self.assertTrue(sell)
        self.assertEqual(trig, 'weak_rotation')

    def test_end_to_end_auto_buy_then_tp1_breakeven_and_off_session_idle(self):
        # Set active market pulse so buys are allowed up to 80%
        t_day1 = datetime(2026, 12, 7, 10, 5, tzinfo=pst.CST)
        (self.output / 'market_pulse.json').write_text(json.dumps({
            'valid': True, 'score': 68, 'updated_at': (t_day1 - timedelta(minutes=3)).isoformat(),
        }), encoding='utf-8')
        config = json.loads(self.cfg_path.read_text(encoding='utf-8'))
        config['watchlist'][0]['sector'] = '汽车零部件'
        self.cfg_path.write_text(json.dumps(config, ensure_ascii=False), encoding='utf-8')
        (self.output / 'sector_fund_flow.json').write_text(json.dumps({
            'status': 'ready', 'asof': (t_day1 - timedelta(minutes=3)).isoformat(),
            '_all_industries': [{'name': '汽车零部件', 'change_pct': 0.9, 'net_yi': 2.5}],
        }, ensure_ascii=False), encoding='utf-8')
        cfg_before = self.cfg_path.read_bytes()

        # Off-session tick must never execute trades
        off_time = datetime(2026, 12, 7, 15, 20, tzinfo=pst.CST)
        q_buy = {'603009': _make_quote('603009', '北特科技', price=20.0, pct=3.8, ask1=20.01, now=t_day1)}
        ma = {'603009': {'asof': '2026-12-04', 'ma5': 19.2, 'ma10': 18.8, 'ma20': 18.2, 'ret5': 8.0}}
        dates = ['2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09']
        res_off = pst.run_short_term_tick(
            self.output, self.cfg_path, now=off_time,
            quote_fetcher=lambda codes: q_buy,
            ma_fetcher=lambda codes, store, day: ma,
            calendar_reader=lambda: dates,
        )
        self.assertTrue(res_off['ok'])
        self.assertEqual(res_off['executed_count'], 0)
        self.assertEqual(res_off['status'], 'idle')
        self.assertEqual(len(res_off['snapshot']['candidates']), 1)

        # An initial advance and a separate pullback are only observations; one subsequent reclaim confirms entry.
        for offset, price in ((2, 20.0), (1, 19.81), (0, 20.0)):
            clock = t_day1 - timedelta(minutes=offset)
            quote = {**q_buy['603009'], 'price': price, 'source_time': clock.strftime('%Y%m%d%H%M%S')}
            res_buy = pst.run_short_term_tick(
                self.output, self.cfg_path, now=clock,
                quote_fetcher=lambda codes: {'603009': quote},
                ma_fetcher=lambda codes, store, day: ma,
                calendar_reader=lambda: dates,
            )
            self.assertEqual(res_buy['executed_count'], 0 if offset else 1)
        self.assertTrue(res_buy['ok'])
        self.assertEqual(res_buy['executed_count'], 1)
        snap1 = res_buy['snapshot']
        self.assertEqual(len(snap1['positions']), 1)
        pos1 = snap1['positions'][0]
        self.assertEqual(pos1['code'], '603009')
        self.assertEqual(pos1['sellable'], 0)  # T+1 locked
        self.assertEqual(pos1['quantity'], 800)
        self.assertLessEqual(snap1['trades'][0]['planned_stop_loss_yuan'], 750)
        self.assertGreater(pst._planned_trade_loss('stock', 20.01, 900, 4.0), 750)
        self.assertEqual(pos1['stop_loss'], pst._tick_round(pos1['avg_cost'] * 0.96))
        self.assertLess(snap1['cash'], 100000.0)

        # Next day 12-08 10:10 price hits +8.5% -> TP1 half exit & breakeven stop raised
        t_day2 = datetime(2026, 12, 8, 10, 10, tzinfo=pst.CST)
        q_tp1 = {'603009': _make_quote('603009', '北特科技', price=21.8, pct=9.0, prev_close=20.0, bid1=21.79, now=t_day2)}
        res_tp1 = pst.run_short_term_tick(
            self.output, self.cfg_path, now=t_day2,
            quote_fetcher=lambda codes: q_tp1,
            ma_fetcher=lambda codes, store, day: ma,
            calendar_reader=lambda: dates,
        )
        self.assertTrue(res_tp1['ok'])
        self.assertEqual(res_tp1['executed_count'], 1)
        snap2 = res_tp1['snapshot']
        self.assertEqual(len(snap2['positions']), 1)
        pos2 = snap2['positions'][0]
        self.assertTrue(pos2['tp1_done'])
        self.assertTrue(pos2['breakeven_raised'])
        self.assertEqual(pos2['quantity'], pos1['quantity'] // 2)
        self.assertGreater(pos2['stop_loss'], pos2['avg_cost'])
        self.assertGreater(snap2['realized_pnl'], 0)

        # Real config.json was NEVER modified
        self.assertEqual(self.cfg_path.read_bytes(), cfg_before)

    @patch.object(pst, 'entry_blockers', return_value={'603009': []})
    def test_auto_fill_requires_fresh_quote_and_verified_book_depth(self, _confirmation):
        code = '603009'
        morning = datetime(2026, 12, 7, 10, 30, tzinfo=pst.CST)
        next_day = morning + timedelta(days=1)
        quote = _make_quote(now=morning)
        (self.output / 'market_pulse.json').write_text(json.dumps({'valid': True, 'score': 68, 'updated_at': morning.isoformat()}))
        ma = {code: {'asof': '2026-12-04', 'ma5': 19.2, 'ma20': 18.2, 'ret5': 8}}
        def confirmation(*args, sectors):
            sectors[code] = '汽车零部件'
            return {code: []}
        _confirmation.side_effect = confirmation

        for invalid in ({'source_time': '20261204150000'}, {'source_time': '20261207095800'},
                        {'ask1_shares': 0}, {'ask1': None}, {'upper_limit': None}):
            with self.subTest(invalid=invalid):
                result = pst.run_short_term_tick(
                    self.output, self.cfg_path, now=morning,
                    quote_fetcher=lambda _: {code: {**quote, **invalid}},
                    ma_fetcher=lambda *args: ma,
                )
                self.assertEqual(result['executed_count'], 0)
                self.assertFalse(result['snapshot']['candidates'][0]['eligible'])

        buy = pst.run_short_term_tick(
            self.output, self.cfg_path, now=morning,
            quote_fetcher=lambda _: {code: {**quote, 'ask1_shares': 200}},
            ma_fetcher=lambda *args: ma,
        )
        trade = buy['snapshot']['trades'][0]
        self.assertEqual((trade['quantity'], trade['price']), (200, quote['ask1']))
        self.assertEqual(pst.parse_provider_time(trade['source_timestamp']), morning)
        pos = buy['snapshot']['positions'][0]

        old_peak = _make_quote(price=21.2, now=morning)
        old = pst.run_short_term_tick(
            self.output, self.cfg_path, now=next_day,
            quote_fetcher=lambda _: {code: old_peak}, ma_fetcher=lambda *args: ma,
        )
        self.assertFalse(old['snapshot']['valuation_complete'])
        self.assertEqual(old['snapshot']['positions'][0]['peak_price'], pos['peak_price'])

        stop_quote = _make_quote(price=19.0, now=next_day)
        blocked_zero = pst.run_short_term_tick(
            self.output, self.cfg_path, now=next_day,
            quote_fetcher=lambda _: {code: {**stop_quote, 'bid1_shares': 0}},
            ma_fetcher=lambda *args: ma,
        )
        self.assertEqual(blocked_zero['executed_count'], 0)
        partial = pst.run_short_term_tick(
            self.output, self.cfg_path, now=next_day,
            quote_fetcher=lambda _: {code: {**stop_quote, 'bid1_shares': 100}},
            ma_fetcher=lambda *args: ma,
        )
        self.assertEqual(partial['executed_count'], 1)
        self.assertEqual(partial['snapshot']['trades'][0]['quantity'], 100)
        self.assertEqual(partial['snapshot']['positions'][0]['quantity'], 100)
        next_book = _make_quote(price=19.0, now=next_day + timedelta(minutes=1))
        sold = pst.run_short_term_tick(
            self.output, self.cfg_path, now=next_day + timedelta(minutes=1),
            quote_fetcher=lambda _: {code: next_book}, ma_fetcher=lambda *args: ma,
        )
        self.assertEqual(sold['executed_count'], 1)
        self.assertEqual(sold['snapshot']['trades'][0]['price'], next_book['bid1'])
        self.assertEqual(sold['snapshot']['positions'], [])

    @patch.object(pst, 'entry_blockers', return_value={'603009': []})
    def test_stop_cooldown_keeps_exits_and_daily_limit_survives_later_tick(self, _confirmation):
        morning = datetime(2026, 12, 7, 10, 30, tzinfo=pst.CST)
        held = ('600001', '600002')
        for code in held:
            quote = _make_quote(code=code, now=morning)
            pst.execute_manual_short_trade(self.output, code, 'buy', 300, '持仓夹具', now=morning,
                                           quote_fetcher=lambda _: {code: quote})

        def tick(clock, stop_codes):
            codes = ['603009', *held]
            quotes = {code: _make_quote(code=code, price=19.0 if code in stop_codes else 20.0, now=clock)
                      for code in codes}
            return pst.run_short_term_tick(self.output, self.cfg_path, now=clock,
                                           quote_fetcher=lambda _: quotes, ma_fetcher=lambda *args: {})['snapshot']

        next_day = morning + timedelta(days=1)
        first = tick(next_day, held[:1])
        self.assertEqual(first['trade_count'], 3)
        self.assertEqual(first['trades'][0]['trigger'], 'stop_loss')
        self.assertIn('冷静期', first['entry_risk']['buy_block_reason'])
        second = tick(next_day + timedelta(minutes=10), held[1:])
        self.assertEqual(second['trade_count'], 4)
        self.assertEqual(second['trades'][0]['trigger'], 'stop_loss')
        self.assertGreaterEqual(second['entry_risk']['day_stop_loss_yuan'], 500)
        later = tick(next_day + timedelta(minutes=55), ())
        self.assertEqual(later['trade_count'], 4)
        self.assertIsNone(later['entry_risk']['cooldown_until'])
        self.assertIn('下一交易日', later['entry_risk']['buy_block_reason'])
        self.assertEqual(pst._entry_risk(pst.ensure_state(self.output), later['equity'], next_day + timedelta(days=1))
                         ['day_stop_loss_yuan'], 0)

    def test_baseline_compares_same_ledger_and_survives_reset(self):
        now = datetime(2026, 12, 7, 10, 30, tzinfo=pst.CST)
        state = pst.ensure_state(self.output, now=now)
        self.assertIsNone(pst.build_short_term_view(self.output, now=now)['baseline'])
        state['last_equity'] = state['cash'] = 98700.0
        archive = self.output / pst.SUBDIR / pst.BASELINE_FILE
        pst._atomic_write(archive, state)
        archived = archive.read_bytes()
        state['last_equity'] = state['cash'] = 99000.0
        pst._atomic_write(archive.with_name('state.json'), state)
        comparison = pst.build_short_term_view(self.output, now=now)['baseline']
        self.assertEqual(comparison['net_pnl'], -1300.0)
        self.assertEqual(comparison['equity_change'], 300.0)
        reset = pst.reset_short_term_account(self.output, now=now + timedelta(seconds=1))
        self.assertIsNone(reset['snapshot']['baseline']['equity_change'])
        self.assertEqual(archive.read_bytes(), archived)

    def test_daily_loss_counts_all_exit_reasons_and_throttles_new_risk(self):
        clock = datetime(2026, 12, 8, 10, tzinfo=pst.CST)
        self.assertEqual(pst._entry_risk({'high_water': 100000}, 100000, clock)['per_trade_yuan'], 750)
        drawdown_risk = pst._entry_risk({'high_water': 100000}, 97500, clock)
        self.assertEqual(drawdown_risk['position_multiplier'], 0.5)
        def trade(code, side, delta, *, trigger=None, pnl=None):
            return dict(code=code, side=side, quantity=100, net_cash_delta=delta,
                        trigger=trigger, at=clock.isoformat(), realized_pnl=pnl)

        trades = []
        for i, (trigger, pnl) in enumerate((
            ('time_stop', -260), ('weak_rotation', -240), ('manual_sell', -2), ('take_profit_1', 200),
        ), 1):
            code = f'60000{i}'
            trades.extend((trade(code, 'buy', -1000), trade(code, 'sell', 1000 + pnl, trigger=trigger, pnl=pnl)))
        risk = pst._entry_risk({'trades': trades, 'high_water': 100000}, 100000, clock)
        self.assertEqual(risk['day_stop_loss_yuan'], 502)
        self.assertEqual(risk['per_trade_yuan'], 375)
        self.assertIn('下一交易日', risk['buy_block_reason'])
        for hour, minute, inside in [(9, 59, False), (10, 0, True), (11, 15, True), (11, 16, False),
                                      (13, 14, False), (13, 15, True), (14, 35, True), (14, 36, False)]:
            self.assertEqual(pst._in_buy_window(clock.replace(hour=hour, minute=minute)), inside)

    def test_second_candidate_from_same_sector_is_blocked_in_one_tick(self):
        clock = datetime(2026, 12, 7, 10, 30, tzinfo=pst.CST)
        codes = ['603009', '600001']
        self.cfg_path.write_text(json.dumps({'watchlist': [{'code': code} for code in codes]}))
        (self.output / 'market_pulse.json').write_text(json.dumps({'valid': True, 'score': 68, 'updated_at': clock.isoformat()}))
        ma = {code: {'asof': '2026-12-04', 'ma5': 19.2, 'ma20': 18.2, 'ret5': 8} for code in codes}

        def confirmation(*args, sectors):
            sectors.update(dict.fromkeys(codes, '汽车零部件'))
            return {code: [] for code in codes}

        with patch.object(pst, 'entry_blockers', side_effect=confirmation):
            result = pst.run_short_term_tick(self.output, self.cfg_path, now=clock,
                quote_fetcher=lambda _: {code: _make_quote(code=code, now=clock) for code in codes},
                ma_fetcher=lambda *args: ma)
        self.assertEqual(result['executed_count'], 1)
        self.assertEqual(result['snapshot']['positions'][0]['entry_sector'], '汽车零部件')
        blocked = next(c for c in result['snapshot']['candidates'] if not c['held'])
        self.assertTrue(any('同板块限一只' in reason for reason in blocked['blockers']))

    def test_manual_requires_verified_session_and_cannot_reuse_book_depth(self):
        code = '603009'
        morning = datetime(2026, 12, 7, 10, 30, tzinfo=pst.CST)
        quote = {**_make_quote(now=morning), 'ask1_shares': 100}
        manual = pst.execute_manual_short_trade
        calendar = self.output / 'strategy_calendar.json'
        calendar.rename(calendar.with_suffix('.backup'))
        with self.assertRaisesRegex(ValueError, '交易日历未核验'):
            manual(self.output, code, 'buy', 100, '未核验交易日期', now=morning, quote_fetcher=lambda _: {code: quote})
        calendar.with_suffix('.backup').rename(calendar)
        for clock in (morning.replace(hour=12), morning.replace(hour=14, minute=57)):
            with self.assertRaisesRegex(ValueError, '休市|非连续交易时段'):
                manual(self.output, code, 'buy', 100, '非连续交易时段', now=clock, quote_fetcher=lambda _: {code: quote})
        bought = manual(self.output, code, 'buy', 100, '使用今日卖一', now=morning, quote_fetcher=lambda _: {code: quote})
        self.assertEqual(bought['trade']['quantity'], 100)
        soon = morning + timedelta(seconds=3)
        with self.assertRaisesRegex(ValueError, '同一盘口快照剩余可成交量'):
            manual(self.output, code, 'buy', 100, '相同盘口重复尝试', now=soon, quote_fetcher=lambda _: {code: quote})
        updated_quote = {**quote, 'source_time': soon.strftime('%Y%m%d%H%M%S')}
        bought_again = manual(self.output, code, 'buy', 100, '新盘口', now=soon, quote_fetcher=lambda _: {code: updated_quote})
        self.assertEqual(bought_again['snapshot']['trade_count'], 2)

    def test_web_api_endpoints_csrf_manual_trade_settings_and_reset(self):
        app = create_app(self.root)
        client = app.test_client()
        hdr = {'X-CSRF-Token': CSRF}

        # GET /api/paper-short-term works and initializes isolated state
        r = client.get('/api/paper-short-term')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json['initial_cash'], 100000.0)
        self.assertEqual(r.json['mode'], 'paper_short_term')

        # Page contains short-term UI and keeps legacy anchor text
        page = client.get('/paper-contest')
        self.assertEqual(page.status_code, 200)
        self.assertIn('独立虚拟账户', page.text)
        self.assertIn('st-holdings', page.text)
        self.assertIn('/static/paper_contest.js', page.text)

        # CSRF enforced on write routes
        self.assertEqual(client.post('/api/paper-short-term/tick', json={}).status_code, 403)
        self.assertEqual(client.put('/api/paper-short-term/settings', json={'auto_enabled': False}).status_code, 403)
        self.assertEqual(client.post('/api/paper-short-term/reset', json={'initial_cash': 50000}).status_code, 403)

        # PUT settings updates rules
        r_set = client.put('/api/paper-short-term/settings', json={
            'auto_enabled': False, 'stop_loss_pct': 3.5, 'custom_pool': '000417,600839'
        }, headers=hdr)
        self.assertEqual(r_set.status_code, 200, r_set.json)
        self.assertFalse(r_set.json['settings']['auto_enabled'])
        self.assertEqual(r_set.json['settings']['stop_loss_pct'], 3.5)
        self.assertEqual(r_set.json['settings']['custom_pool'], ['000417', '600839'])

        # Manual buy then same-day T+1 sell blocked
        now = datetime(2026, 12, 7, 10, 30, tzinfo=pst.CST)
        mock_quotes = {'000417': _make_quote('000417', '合百集团', price=10.0, prev_close=10.0, ask1=10.01, bid1=9.99, now=now)}
        with patch('paper_short_term.fetch_batch_quotes', return_value=mock_quotes), patch('paper_short_term.datetime', wraps=datetime) as clock:
            clock.now.return_value = now
            r_buy = client.post('/api/paper-short-term/trade', json={
                'code': '000417', 'side': 'buy', 'quantity': 200, 'reason': '手工试仓'
            }, headers=hdr)
            self.assertEqual(r_buy.status_code, 200, r_buy.json)
            self.assertEqual(r_buy.json['trade']['quantity'], 200)

            r_sell_t0 = client.post('/api/paper-short-term/trade', json={
                'code': '000417', 'side': 'sell', 'quantity': 100, 'reason': '当日尝试卖出'
            }, headers=hdr)
            self.assertEqual(r_sell_t0.status_code, 400)
            self.assertIn('T+1', r_sell_t0.json['error'])

        # Reset restores cash and keeps custom settings
        r_rst = client.post('/api/paper-short-term/reset', json={'initial_cash': 200000}, headers=hdr)
        self.assertEqual(r_rst.status_code, 200, r_rst.json)
        self.assertEqual(r_rst.json['snapshot']['cash'], 200000.0)
        self.assertEqual(r_rst.json['snapshot']['positions'], [])
        self.assertEqual(r_rst.json['snapshot']['settings']['custom_pool'], ['000417', '600839'])

    def test_short_term_hardening_pulse_sector_reentry_liquidity_and_weak_rotation(self):
        s = dict(pst.DEFAULT_SETTINGS)
        ma = {'ma5': 19.2, 'ma10': 18.8, 'ma20': 18.2, 'ret5': 8.0}

        # 1) Illiquid micro-cap stock (< 1亿元成交额) is blocked
        q_small = {**_make_quote(price=20.0, pct=3.6), 'amount_wan': 6500.0}
        _, ok_small, blk_small = pst.score_short_term_candidate(q_small, ma, s)
        self.assertFalse(ok_small)
        self.assertTrue(any('成交额' in b for b in blk_small))

        # 2) 2-day losing position below MA5 at 14:45 triggers weak_rotation early
        pos_lose = {
            'code': '603009', 'name': '北特科技', 'type': 'stock', 'quantity': 200,
            'avg_cost': 20.0, 'buy_date': '2026-12-07', 'peak_price': 20.2,
            'stop_loss': 19.1, 'tp1': 21.6, 'tp2': 23.0,
            'tp1_done': False, 'breakeven_raised': False,
        }
        day3_tail = datetime(2026, 12, 9, 14, 45, tzinfo=pst.CST)
        sell, qty, trig, _ = pst.evaluate_position_exit(
            pos_lose, _make_quote(price=19.6, pct=-1.5), {'ma5': 19.9}, s, day3_tail,
            ['2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09'],
        )
        self.assertTrue(sell)
        self.assertEqual((qty, trig), (200, 'weak_rotation'))

        # 3) _refresh_market_pulse_if_due refreshes once and throttles within cooldown
        pst._LAST_PULSE_REFRESH_AT.clear()
        clock = datetime(2026, 12, 7, 10, 30, tzinfo=pst.CST)
        with patch('market_pulse.build_market_pulse') as mock_pulse:
            self.assertTrue(pst._refresh_market_pulse_if_due(self.output, {}, clock))
            self.assertFalse(pst._refresh_market_pulse_if_due(self.output, {}, clock + timedelta(seconds=30)))
            self.assertTrue(pst._refresh_market_pulse_if_due(self.output, {}, clock + timedelta(seconds=61)))
            self.assertEqual(mock_pulse.call_count, 2)

        # 4) Manual holding without entry_sector does NOT freeze auto-buying a verified candidate,
        #    and a same-day stopped-out ticker cannot be re-bought even after cooldown expires.
        pst.execute_manual_short_trade(
            self.output, '600001', 'buy', 100, '手工测试持仓', now=clock,
            quote_fetcher=lambda _: {'600001': _make_quote(code='600001', name='手工股', now=clock)},
        )
        state = pst.ensure_state(self.output, now=clock)
        state['positions']['600001'].pop('entry_sector', None)
        state['trades'].append({
            'seq': 99, 'at': (clock - timedelta(minutes=45)).isoformat(timespec='seconds'),
            'code': '600009', 'name': '刚止损股', 'type': 'stock', 'side': 'sell',
            'quantity': 100, 'price': 19.0, 'gross': 1900.0, 'fee': {'total': 5.0},
            'net_cash_delta': 1895.0, 'realized_pnl': -100.0, 'realized_pct': -5.0,
            'trigger': 'stop_loss', 'reason': '刚性止损', 'auto': True,
        })
        pst._atomic_write(self.output / pst.SUBDIR / 'state.json', state)

        self.cfg_path.write_text(json.dumps({
            'watchlist': [{'code': '600009'}, {'code': '603009'}],
        }), encoding='utf-8')
        (self.output / 'market_pulse.json').write_text(
            json.dumps({'valid': True, 'score': 68, 'updated_at': clock.isoformat()}), encoding='utf-8'
        )
        ma_map = {
            '600001': {'asof': '2026-12-04', 'ma5': 19.2, 'ma20': 18.2, 'ret5': 5.0},
            '600009': {'asof': '2026-12-04', 'ma5': 19.2, 'ma20': 18.2, 'ret5': 5.0},
            '603009': {'asof': '2026-12-04', 'ma5': 19.2, 'ma20': 18.2, 'ret5': 5.0},
        }
        quotes = {
            '600001': _make_quote(code='600001', name='手工股', now=clock),
            '600009': _make_quote(code='600009', name='刚止损股', now=clock),
            '603009': _make_quote(code='603009', name='北特科技', now=clock),
        }

        def confirmation(*args, sectors):
            sectors['600009'] = '电子'
            sectors['603009'] = '汽车零部件'
            return {'600009': [], '603009': []}

        with patch.object(pst, 'entry_blockers', side_effect=confirmation):
            res = pst.run_short_term_tick(
                self.output, self.cfg_path, now=clock,
                quote_fetcher=lambda _: quotes, ma_fetcher=lambda *args: ma_map,
            )
        self.assertEqual(res['executed_count'], 1)
        bought_codes = {p['code'] for p in res['snapshot']['positions']}
        self.assertIn('603009', bought_codes)
        self.assertNotIn('600009', bought_codes)
        blocked_reentry = next(c for c in res['snapshot']['candidates'] if c['code'] == '600009')
        self.assertTrue(any('当日不再买回' in reason for reason in blocked_reentry['blockers']))

    def test_optimizations_breakeven_morning_weak_exit_equity_limit_and_intraday_pool(self):
        s = dict(pst.DEFAULT_SETTINGS)
        self.assertEqual((s['tp1_pct'], s['tp2_pct'], s['trailing_arm_pct'], s['trailing_drawdown_pct']),
                         (6.5, 12.0, 5.5, 2.2))

        # 1) Auto breakeven stop kicks in once peak_pnl_pct >= 4.5%
        day2_1015 = datetime(2026, 12, 8, 10, 15, tzinfo=pst.CST)
        day2_1035 = datetime(2026, 12, 8, 10, 35, tzinfo=pst.CST)
        pos_be = {
            'code': '603009', 'name': '北特科技', 'type': 'stock', 'quantity': 400,
            'avg_cost': 20.0, 'buy_date': '2026-12-07', 'peak_price': 20.92,
            'stop_loss': 19.2, 'tp1': 21.3, 'tp2': 22.4,
            'tp1_done': False, 'breakeven_raised': False,
        }
        sell, qty, trig, reason = pst.evaluate_position_exit(
            pos_be, _make_quote(price=20.0, pct=0.0), None, s, day2_1015
        )
        self.assertTrue(sell)
        self.assertEqual((qty, trig), (400, 'stop_loss'))
        self.assertIn('保本止损', reason)

        # 2) Next-day 10:30 morning weak-stock exit (down <= -1.5% and below open & VWAP)
        pos_weak = {
            'code': '603009', 'name': '北特科技', 'type': 'stock', 'quantity': 400,
            'avg_cost': 20.0, 'buy_date': '2026-12-07', 'peak_price': 20.1,
            'stop_loss': 19.2, 'tp1': 21.3, 'tp2': 22.4,
            'tp1_done': False, 'breakeven_raised': False,
        }
        q_weak = _make_quote(price=19.65, pct=-1.75, open_px=19.95, vwap=19.85)
        # Before 10:30 should not exit early
        self.assertFalse(pst.evaluate_position_exit(pos_weak, q_weak, None, s, day2_1015)[0])
        # At 10:35 triggers morning weak_rotation
        sell_w, qty_w, trig_w, reason_w = pst.evaluate_position_exit(pos_weak, q_weak, None, s, day2_1035)
        self.assertTrue(sell_w)
        self.assertEqual((qty_w, trig_w), (400, 'weak_rotation'))
        self.assertIn('早盘走弱', reason_w)

        # 3) Equity-scaled daily stop-loss cap
        self.assertEqual(pst._day_stop_loss_limit(40000.0), 400.0)
        self.assertEqual(pst._day_stop_loss_limit(100000.0), 500.0)
        self.assertEqual(pst._day_stop_loss_limit(200000.0), 1000.0)

        # 4) Continuous scoring differentiates candidates cleanly
        ma = {'ma5': 19.2, 'ma10': 18.8, 'ma20': 18.2, 'ret5': 8.0}
        sc_strong, ok_s, _ = pst.score_short_term_candidate(
            _make_quote(price=20.0, pct=3.5, high=20.05, turnover=9.0), ma, s
        )
        sc_mild, ok_m, _ = pst.score_short_term_candidate(
            _make_quote(price=20.0, pct=2.1, high=20.22, turnover=4.2), ma, s
        )
        self.assertTrue(ok_s and ok_m)
        self.assertGreater(sc_strong, sc_mild)

        # 5) Live intraday leaders from market_pulse.json enter candidate pool even when >=16 stocks exist
        (self.output / 'market_pulse.json').write_text(json.dumps({
            'valid': True,
            'leader_pools': {
                'broken': [{'code': '002456', 'sector': '电子'}],
                'previous': [{'code': '600839', 'sector': '家电'}],
            },
        }), encoding='utf-8')
        big_pool = [f'600{i:03d}' for i in range(1, 20)]
        cands = dict(pst.collect_candidates(self.output, {}, {'settings': {'custom_pool': big_pool}}, allow_network=False))
        self.assertEqual(cands.get('002456'), '盘中炸板活跃')
        self.assertEqual(cands.get('600839'), '昨涨停接力池')


if __name__ == '__main__':
    unittest.main()
