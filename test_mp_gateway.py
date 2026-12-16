"""衡势小程序网关离线测试：python3 test_mp_gateway.py"""
import json
import tempfile
import threading
import unittest
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import mp_gateway as g

PULSE = {
    'valid': True, 'asof': '2026-12-07', 'score': 47, 'tier': 'neutral', 'headline': '中性震荡',
    'suggested_position_pct': 30, 'trend_position_pct': 30, 'sentiment_position_pct': 47,
    'turnover_wan_yi': 1.57, 'advancing': 1534, 'declining': 3555, 'flat': 132, 'up_pct': 29.4,
    'limit_up': 51, 'limit_down': 42, 'broken_rate_pct': 31.1, 'bull_count': 0, 'total_indices': 1,
    'breakdown': [{'key': 'profit_effect', 'label': '赚钱效应', 'score': 11.0, 'max': 30, 'detail': 'x'}],
    'indices': [{'code': '000001', 'name': '上证指数', 'price': 3600.62, 'pct': -0.5, 'status': '双线破位',
                 'status_level': 'bear', 'ma20': 3602.34, 'ma20_diff_pct': -0.05, 'ma60': 3724.98,
                 'ma60_diff_pct': -3.34, 'momentum_20d_pct': -1.64, 'vol_ratio': 0.94, 'vol_label': '平量'}],
    'errors': [],
}
CAL = {'month': '2026-12', 'total_count': 2, 'high_risk_count': 1, 'upcoming_count': 1,
       'events': [{'id': 'a', 'title': '非农', 'date': '2026-12-04', 'time': '21:30', 'passed': True,
                   'risk': 'high', 'post_market': {'sh_pct': -0.5}},
                  {'id': 'b', 'title': '议息', 'date': '2026-12-10', 'time': '03:00', 'passed': False,
                   'risk': 'high', 'post_market': None}],
       'near_high_risk': []}
ANALYZE = {
    'code': '002690', 'name': '美亚光电', 'asset_type': 'stock',
    'score': {'涨跌幅%': 2.81, '量比5日': 1.47},
    'ohlcv_daily': [{'date': '2026-12-04', 'open': 18, 'high': 18.3, 'low': 17.9, 'close': 18.18, 'volume': 1e6, 'ma5': 18},
                    {'date': '2026-12-07', 'open': 18.12, 'high': 18.92, 'low': 18.12, 'close': 18.69, 'volume': 1.2e6, 'ma5': 18.1},
                    {'date': 'bad', 'open': None, 'high': 1, 'low': 1, 'close': 1}],
    'ohlcv_weekly': [],
    'diagnosis': {'short_term': {'score': 90, 'grade': 'A', 'parts': [{'label': '均线', 'score': 30, 'max': 30}]},
                  'medium_term': {'score': 84, 'grade': 'A', 'parts': []},
                  'fundamentals': {'available': True, 'roe': 19.5, 'pe_ttm': 'nan'}},
    'swing': {'label': '暂不买入', 'levels': {'stop': 17.41, 'target1': 22.33},
              'blockers': ['市场闸门未通过', {'name': '趋势', 'detail': '未满足'}]},
    'chan': {'support': 16.9, 'interpretation': {'phase': '中枢上方'}},
}
STATE = {
    'fresh': True,
    'risk': {'equity': 1000.0, 'exposure': 400.0, 'cash': 600.0, 'baseline': 1250.0,
             'pnl': {'daily_pnl': 10, 'daily_pct': 1.0},
             'positions': [{'code': '600641', 'name': 'A', 'quantity': 100, 'cost': 5, 'price': 4,
                            'previous_close': 4.2, 'value': 400.0, 'stop_breached': True,
                            'levels': {'stop_loss': 4.5}}]},
    'display_snapshot': {'quotes': [{'code': '600641', 'strategy_exit': {'action': 'exit', 'reason': '止损'}}]},
    'watchlist': [{'code': '603009', 'name': 'B', 'price': '61.5', 'pct': '4.4497'}],
}


class ShapeTests(unittest.TestCase):
    def test_num_rejects_non_finite(self):
        self.assertIsNone(g.num('nan'))
        self.assertIsNone(g.num(True))
        self.assertEqual(g.num('4.4497', 2), 4.45)

    def test_market(self):
        m = g.shape_market(PULSE, None, None, CAL)
        self.assertEqual(m['sentiment']['score'], 47)
        self.assertEqual(m['indices'][0]['name'], '上证指数')
        self.assertEqual(m['events']['next']['id'], 'b')
        self.assertFalse(m['sectors']['valid'])
        json.dumps(m, allow_nan=False)

    def test_stock_drops_invalid_bars_and_flattens_blockers(self):
        s = g.shape_stock(ANALYZE)
        self.assertEqual(len(s['daily']), 2)
        self.assertEqual(s['quote']['price'], 18.69)
        self.assertEqual(s['quote']['pct'], 2.81)
        self.assertIsNone(s['fundamentals']['pe_ttm'])
        self.assertEqual(s['plan']['blockers'], ['市场闸门未通过', '趋势：未满足'])
        json.dumps(s, allow_nan=False)

    def test_portfolio(self):
        p = g.shape_portfolio(STATE)
        pos = p['positions'][0]
        self.assertEqual(pos['floating_pct'], -20.0)
        self.assertEqual(pos['weight_pct'], 40.0)
        self.assertEqual(pos['exit_action'], 'exit')
        self.assertEqual(p['account']['position_pct'], 40.0)
        self.assertEqual(p['account']['change_vs_baseline_pct'], -20.0)
        self.assertEqual(p['watchlist'][0]['pct'], 4.45)

    def test_portfolio_uses_matched_broker_costs_and_pnl(self):
        now = datetime(2026, 12, 8, 15, 10, tzinfo=g.CST)
        rows = [
            {'code': '600641', 'name': 'A', 'type': 'stock', 'quantity': 100, 'cost': 33.795,
             'price': 34.01, 'previous_close': 30, 'value': 3401.0},
            {'code': '002690', 'name': 'B', 'type': 'stock', 'quantity': 200, 'cost': 14.330,
             'price': 14.26, 'previous_close': 14, 'value': 2852.0},
        ]
        snapshot = {
            'asof': '2026-12-08T15:05:00+08:00', 'available_cash': 1000.0,
            'total_assets': 7253.0, 'total_market_value': 6253.0,
            'broker_daily_reference_pnl': 43.29, 'broker_daily_reference_pct': 0.59,
            'broker_total_pnl': 99.99,
            'positions': [
                {**rows[0], 'screenshot_price': 34.01, 'available_quantity': 100,
                 'broker_daily_pnl': 30.0, 'broker_floating_pnl': 19.51},
                {**rows[1], 'screenshot_price': 14.26, 'available_quantity': 0,
                 'broker_daily_pnl': -2.0, 'broker_floating_pnl': -18.0},
            ],
        }
        state = {
            'broker_snapshot': snapshot,
            'risk': {'cash': 1000.0, 'equity': 7253.0, 'exposure': 6253.0, 'positions': rows,
                     'pnl': {'daily_pnl': 453.0, 'daily_pct': 6.23, 'floating_pnl': 7.5}},
        }
        quotes = {'600641': {'price': 34.01}, '002690': {'price': 14.26}}
        p = g.shape_portfolio(state, quotes, now=now)
        self.assertEqual([row['cost'] for row in p['positions']], [33.795, 14.330])
        self.assertEqual([row['available_quantity'] for row in p['positions']], [100, 0])
        self.assertEqual([row['daily_pnl'] for row in p['positions']], [30.0, -2.0])
        self.assertEqual([row['floating_pnl'] for row in p['positions']], [19.51, -18.0])
        a = p['account']
        self.assertEqual((a['daily_pnl'], a['daily_pct'], a['daily_pnl_source']), (43.29, 0.59, 'broker_snapshot'))
        self.assertEqual((a['floating_pnl'], a['floating_pnl_source']), (1.51, 'broker_snapshot'))
        self.assertEqual(a['broker_total_pnl'], 99.99)

        quotes['600641']['price'] = 34.21
        moved = g.shape_portfolio(state, quotes, now=now)
        self.assertEqual(moved['account']['daily_pnl'], 63.29)
        self.assertEqual(moved['account']['daily_pnl_source'], 'broker_snapshot_marked')
        self.assertEqual(moved['account']['floating_pnl'], 21.51)
        self.assertEqual(moved['positions'][0]['daily_pnl'], 50.0)

        next_day = g.shape_portfolio(state, quotes, now=now.replace(day=9))
        self.assertEqual(next_day['account']['daily_pnl'], 473.0)
        self.assertEqual(next_day['account']['daily_pnl_source'], 'estimate')
        self.assertNotIn('available_quantity', next_day['positions'][0])

        snapshot['positions'][1].pop('broker_floating_pnl')
        partial = g.shape_portfolio(state, quotes, now=now)
        self.assertEqual(partial['account']['floating_pnl'], 27.5)
        self.assertEqual(partial['account']['floating_pnl_source'], 'estimate')

        snapshot['positions'][0]['cost'] = 33.8
        unmatched = g.shape_portfolio(state, quotes, now=now)
        self.assertEqual(unmatched['account']['daily_pnl'], 473.0)
        self.assertEqual(unmatched['positions'][0]['cost'], 33.795)

    def test_smartbox(self):
        text = 'v_hint="sz~002690~\\u7f8e\\u4e9a\\u5149\\u7535~mygd~GP-A^hk~02714~x~y~GP^sh~000001~\\u4e0a\\u8bc1~szzs~ZS"'
        rows = g.parse_smartbox(text)
        self.assertEqual([r['code'] for r in rows], ['002690', '000001'])
        self.assertEqual(rows[0]['name'], '美亚光电')
        self.assertEqual(rows[1]['kind'], 'index')


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.token_path = Path(self.tmp.name) / 'tokens.json'
        self.token = g.add_token('tester', self.token_path)
        self.gw = g.Gateway('http://127.0.0.1:1', token_path=self.token_path, ths_key_path=None)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), g.make_handler(self.gw))
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def call(self, path, token=None, method='GET'):
        req = Request(f'http://127.0.0.1:{self.port}{path}', method=method)
        if token:
            req.add_header('Authorization', 'Bearer ' + token)
        try:
            with urlopen(req, timeout=5) as res:
                return res.status, json.loads(res.read())
        except HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_token_file_stores_hash_only(self):
        self.assertNotIn(self.token, self.token_path.read_text())

    def test_ping_is_public_but_data_needs_token(self):
        self.assertEqual(self.call('/api/mp/v1/ping')[0], 200)
        self.assertEqual(self.call('/api/mp/v1/market')[0], 401)
        self.assertEqual(self.call('/api/mp/v1/market', 'hs_wrong')[0], 401)

    def test_browser_pages_serve_only_allowlisted_assets(self):
        root = Path(self.tmp.name)
        static = root / 'static'
        static.mkdir()
        (static / 'kanpan.html').write_text('<title>衡势 · 在线看盘</title>', encoding='utf-8')
        (static / 'private.txt').write_text('private', encoding='utf-8')
        progress = static / 'jinjie'
        progress.mkdir()
        (progress / 'index.html').write_text('<title>每日进阶</title>', encoding='utf-8')
        (progress / 'plans.js').write_text('export const workouts = [];', encoding='utf-8')
        (progress / 'records.json').write_text('{"private": true}', encoding='utf-8')
        with mock.patch.object(g, 'ROOT', root):
            with urlopen(f'http://127.0.0.1:{self.port}/kanpan', timeout=5) as response:
                self.assertEqual(response.status, 200)
                self.assertIn('衡势', response.read().decode('utf-8'))
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
                self.assertIn("form-action 'none'", response.headers['Content-Security-Policy'])
            with urlopen(f'http://127.0.0.1:{self.port}/jinjie', timeout=5) as response:
                self.assertEqual(response.status, 200)
                self.assertIn('每日进阶', response.read().decode('utf-8'))
            with urlopen(f'http://127.0.0.1:{self.port}/jinjie/plans.js', timeout=5) as response:
                self.assertEqual(response.headers.get_content_type(), 'text/javascript')
            self.assertEqual(self.call('/kanpan/private.txt')[0], 404)
            self.assertEqual(self.call('/kanpan/../tokens.json')[0], 404)
            self.assertEqual(self.call('/kanpan', method='POST')[0], 405)
            self.assertEqual(self.call('/jinjie/records.json')[0], 404)
            self.assertEqual(self.call('/jinjie/api/state')[0], 404)
            self.assertEqual(self.call('/jinjie', method='PUT')[0], 405)
            self.assertEqual(self.call('/api/mp/v1/recommendations')[0], 401)

    def test_public_market_routes_hide_account_fields_and_never_force_refresh(self):
        market = g.shape_market(PULSE, None, None, CAL)
        market['cash'] = 12345
        market['indices'][0]['private'] = 'private'
        recs = g.shape_recommendations({'strategies': {'portfolio': {
            'metrics': [{'label': '已核验行业', 'value': '4个'}, {'label': '市场参考总仓位上限', 'value': '31%'}],
            'candidates': [{'code': '600641', 'price': 4, 'name': '示例'}],
        }}})
        recs['strategies']['portfolio']['candidates'][0]['cost'] = 99
        with mock.patch.object(self.gw, 'market', return_value=market) as load_market:
            status, body = self.call('/kanpan/market?refresh=1')
        self.assertEqual(status, 200)
        load_market.assert_called_once_with()
        public_market = body['data']
        self.assertEqual(public_market['indices'][0]['price'], 3600.62)
        self.assertNotIn('private', public_market['indices'][0])
        self.assertNotIn('cash', public_market)
        self.assertNotIn('suggested_position_pct', public_market['sentiment'])
        with mock.patch.object(self.gw, 'recommendations', return_value=recs) as load_recs:
            status, body = self.call('/kanpan/recommendations')
        self.assertEqual(status, 200)
        load_recs.assert_called_once_with()
        public_portfolio = body['data']['strategies']['portfolio']
        self.assertEqual(public_portfolio['metrics'], [{'label': '已核验行业', 'value': '4个'}])
        self.assertNotIn('cost', public_portfolio['candidates'][0])
        self.assertEqual(self.call('/kanpan/portfolio')[0], 404)
        self.assertEqual(self.call('/api/mp/v1/portfolio')[0], 401)

    def test_writes_are_rejected(self):
        self.assertEqual(self.call('/api/mp/v1/market', self.token, 'POST')[0], 405)

    def test_unknown_and_invalid_routes(self):
        self.assertEqual(self.call('/api/positions', self.token)[0], 404)
        self.assertEqual(self.call('/api/mp/v1/stock/abc', self.token)[0], 400)

    def test_upstream_down_reports_clear_error(self):
        status, body = self.call('/api/mp/v1/portfolio', self.token)
        self.assertEqual(status, 502)
        self.assertIn('本地面板无法访问', body['error'])

    def test_success_path_and_cache(self):
        calls = []

        def fake_fetch(path, timeout=60, optional=False):
            calls.append(path)
            return STATE
        with mock.patch.object(self.gw, 'fetch', side_effect=fake_fetch):
            s1, b1 = self.call('/api/mp/v1/portfolio', self.token)
            s2, _ = self.call('/api/mp/v1/portfolio', self.token)
        self.assertEqual((s1, s2), (200, 200))
        self.assertEqual(b1['data']['positions'][0]['code'], '600641')
        self.assertEqual(calls, ['/api/state'])

    def test_recommendations_require_auth_and_project_only_public_fields(self):
        path = '/api/mp/v1/recommendations'
        self.assertEqual(self.call(path)[0], 401)
        payload = {
            'generated_at': '2026-12-07T15:05:00+08:00',
            'excluded': ['123456'],
            'strategies': {
                'leader': {
                    'principle': '情绪溢价依赖持续流动性',
                    'tone': 'watch', 'status': 'watch',
                    'metrics': [{'label': '炸板率', 'value': None, 'balance': 1}],
                    'candidates': [
                        {'code': '600641', 'name': 'A', 'tradeable': True, 'cost': 10, 'price': 4},
                        {'code': None, 'name': 'invalid'},
                    ],
                    'positions': ['secret'],
                },
            },
        }
        with mock.patch.object(self.gw, 'fetch', return_value=payload) as fetch:
            status, body = self.call(path, self.token)
        fetch.assert_called_once_with('/api/stock-recommendations')
        self.assertEqual(status, 200)
        data = body['data']
        self.assertNotIn('excluded', data)
        self.assertEqual(
            tuple(data['strategies']),
            ('short', 'mid', 'portfolio', 'leader', 'bottom_fractal', 'uptrend_pullback'),
        )
        leader = data['strategies']['leader']
        self.assertNotIn('positions', leader)
        self.assertEqual(leader['metrics'], [{'label': '炸板率', 'value': None, 'note': None}])
        self.assertEqual(len(leader['candidates']), 1)
        self.assertNotIn('cost', leader['candidates'][0])
        self.assertTrue(leader['candidates'][0]['tradeable'])

    def test_ths_parsers_and_enrichment(self):
        self.assertEqual(g.ths_code('002690'), '002690.SZ')
        self.assertEqual(g.ths_code('600641'), '600641.SH')
        self.assertIsNone(g.ths_code('588170'))
        snaps = g.parse_ths_snapshots({'code': 0, 'data': {'item': [
            {'thscode': '600641.SH', 'ticker': '600641', 'last_price': 5.5, 'prev_price': 5.0,
             'open_price': 5.1, 'high_price': 5.6, 'low_price': 5.0, 'price_change_ratio_pct': 10.0,
             'volume': 100000, 'turnover': 55000000}
        ]}})
        boards = g.parse_ths_boards({'code': 0, 'data': {'item': [
            {'thscode': '600641.SH', 'index_list': [
                {'name': '半导体', 'type': 'industry'},
                {'name': '融资融券', 'type': 'cn_concept'},
                {'name': '芯片概念', 'type': 'cn_concept'},
            ]}
        ]}})
        self.assertEqual(boards['600641']['industry'], '半导体')
        self.assertEqual(boards['600641']['concepts'], ['芯片概念'])
        p = g.shape_portfolio(STATE, ths_quotes=snaps, ths_boards=boards)
        self.assertEqual(p['quote_source'], '同花顺实时')
        self.assertEqual(p['positions'][0]['price'], 5.5)
        self.assertEqual(p['positions'][0]['floating_pnl'], 50.0)
        self.assertEqual(p['positions'][0]['industry'], '半导体')
        self.assertEqual(p['account']['equity'], 1150.0)
        s = g.shape_stock(ANALYZE, ths_quote=snaps['600641'], ths_board=boards['600641'])
        self.assertEqual(s['quote']['source'], '同花顺实时')
        self.assertEqual(s['boards']['industry'], '半导体')
        self.assertEqual(s['boards']['concepts'], ['芯片概念'])

    def test_maxims_route(self):
        payload = {
            'date': '2026-12-07', 'phase': '收盘', 'status': 'triggered', 'title': '三日未创新高',
            'coverage': '行情 4/4', 'indices': [{'code': '000001', 'name': '上证指数', 'gap_pct': -0.35}],
            'matches': [{'id': 11, 'text': '三天不创新高', 'scope': '深证成指', 'severity': 'risk', 'evidence': 'e', 'action': 'a'}],
            'rules': [{'id': 0, 'group': '开盘观察', 'text': '高开必跑', 'condition': '三大指数高开'}],
        }
        with mock.patch.object(self.gw, 'fetch', return_value=payload):
            status, body = self.call('/api/mp/v1/maxims', self.token)
        self.assertEqual(status, 200)
        self.assertEqual(body['data']['matches'][0]['id'], 11)
        self.assertEqual(body['data']['rules'][0]['group'], '开盘观察')

    def test_v1_row_mapping_portfolio_frozen_cash_etf_and_pack_ignore(self):
        v1 = g._v1_row({
            'code': '600988', 'name': '赤峰黄金', 'close': 40.5, 'pct': 7.57,
            'trigger_price': 39.5, 'entry_price': 40.2, 'stop_loss': 38.48,
            'take_profit_1': 44.5, 'entry_status': '等待回踩', 'entry_reason': '放量突破',
        })
        self.assertEqual(v1['trigger'], 39.5)
        self.assertEqual(v1['entry_cap'], 40.2)
        self.assertEqual(v1['stop'], 38.48)
        self.assertEqual(v1['target1'], 44.5)
        self.assertEqual(v1['label'], '等待回踩')
        self.assertEqual(v1['reasons'], ['放量突破'])

        # Frozen cash included + stale stop_breached cleared on live recovery
        st = {
            'fresh': False,
            'risk': {
                'cash': 600.0, 'frozen_cash': 200.0, 'equity': 1300.0, 'exposure': 500.0,
                'positions': [{
                    'code': '600641', 'name': '先导基电', 'type': 'stock', 'quantity': 100,
                    'cost': 5.0, 'price': 4.5, 'value': 450.0, 'stop_breached': True,
                    'levels': {'stop_loss': 4.8},
                }],
            },
        }
        p = g.shape_portfolio(st, ths_quotes={'600641': {'price': 5.2, 'prev_close': 5.0, 'pct': 4.0}})
        self.assertEqual(p['account']['equity'], 1320.0)
        self.assertEqual(p['account']['frozen_cash'], 200.0)
        self.assertFalse(p['positions'][0]['stop_breached'])

        # Unpriced ETF must NOT be silently summed as 0 or hide stale flag
        st_etf = {
            'fresh': False,
            'risk': {
                'cash': 1000.0, 'equity': None, 'exposure': None,
                'positions': [
                    {'code': '600641', 'name': '先导基电', 'type': 'stock', 'quantity': 100, 'cost': 5.0, 'price': None, 'value': None},
                    {'code': '518880', 'name': '黄金ETF', 'type': 'etf', 'quantity': 100, 'cost': 7.5, 'price': None, 'value': None},
                ],
            },
        }
        p_etf = g.shape_portfolio(st_etf, ths_quotes={'600641': {'price': 5.5, 'prev_close': 5.0, 'pct': 10.0}})
        self.assertFalse(p_etf['fresh'])
        self.assertIsNone(p_etf['account']['equity'])

        # project.config.json must ignore utils/local.js so production tokens are never bundled
        proj_cfg = json.loads((Path(__file__).resolve().parent / 'miniprogram' / 'project.config.json').read_text(encoding='utf-8'))
        ignored = {item.get('value') for item in (proj_cfg.get('packOptions') or {}).get('ignore') or [] if isinstance(item, dict)}
        self.assertIn('utils/local.js', ignored)


if __name__ == '__main__':
    unittest.main(verbosity=2)
