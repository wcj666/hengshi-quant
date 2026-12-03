"""Tests for real-time Tonghuashun sector capital flow, holding mapping, alerts, and API."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import sector_fund_flow as sff
import ths_reference as ths
import wechat_queue
from web_dashboard import CSRF, create_app


def _sample_industries():
    return [
        {'行业': '贵金属', '行业指数': 3200.0, '行业-涨跌幅': 1.56, '流入资金': 60.0, '流出资金': 48.0, '净额': 12.0, '公司家数': 12, '领涨股': '株冶集团', '领涨股-涨跌幅': 4.2},
        {'行业': '白酒', '行业指数': 4100.0, '行业-涨跌幅': -1.05, '流入资金': 30.7, '流出资金': 28.8, '净额': 1.9, '公司家数': 20, '领涨股': '洋河股份', '领涨股-涨跌幅': 0.6},
        {'行业': '软件开发', '行业指数': 2800.0, '行业-涨跌幅': 1.90, '流入资金': 169.5, '流出资金': 164.0, '净额': 5.5, '公司家数': 140, '领涨股': '中科江南', '领涨股-涨跌幅': 18.1},
        {'行业': '半导体', '行业指数': 5400.0, '行业-涨跌幅': -1.02, '流入资金': 565.3, '流出资金': 653.15, '净额': -87.85, '公司家数': 165, '领涨股': '*ST闻泰', '领涨股-涨跌幅': 9.98},
        {'行业': 'IT服务', '行业指数': 2600.0, '行业-涨跌幅': 0.73, '流入资金': 192.8, '流出资金': 248.8, '净额': -56.0, '公司家数': 130, '领涨股': '中亦科技', '领涨股-涨跌幅': 19.99},
        {'行业': '元件', '行业指数': 3900.0, '行业-涨跌幅': -1.46, '流入资金': 234.3, '流出资金': 278.5, '净额': -44.2, '公司家数': 80, '领涨股': '泰晶科技', '领涨股-涨跌幅': 9.99},
    ]


def _sample_concepts():
    return [
        # Broad-market noise including duplicate pagination entry
        {'行业': '融资融券', '行业-涨跌幅': 0.10, '流入资金': 3551.6, '流出资金': 3959.5, '净额': -407.9, '领涨股': '天广实', '领涨股-涨跌幅': 31.18},
        {'行业': '融资融券', '行业-涨跌幅': 0.16, '流入资金': 3551.6, '流出资金': 3959.5, '净额': -407.9, '领涨股': '天广实', '领涨股-涨跌幅': 31.18},
        {'行业': '沪股通', '行业-涨跌幅': 0.12, '流入资金': 1633.0, '流出资金': 1809.4, '净额': -176.4, '领涨股': '中船特气', '领涨股-涨跌幅': 20.0},
        # Real thematic concepts
        {'行业': '金属铜', '行业-涨跌幅': 1.45, '流入资金': 120.0, '流出资金': 102.0, '净额': 18.0, '领涨股': '康普化学', '领涨股-涨跌幅': 13.0},
        {'行业': '电子身份证', '行业-涨跌幅': 3.02, '流入资金': 41.7, '流出资金': 35.3, '净额': 6.4, '领涨股': '中科江南', '领涨股-涨跌幅': 18.13},
        {'行业': '黄金概念', '行业-涨跌幅': -0.60, '流入资金': 86.5, '流出资金': 82.0, '净额': 4.5, '领涨股': '宝鼎科技', '领涨股-涨跌幅': 6.49},
        {'行业': '芯片概念', '行业-涨跌幅': 0.35, '流入资金': 1814.7, '流出资金': 2051.0, '净额': -236.3, '领涨股': '中船特气', '领涨股-涨跌幅': 20.0},
        {'行业': '华为概念', '行业-涨跌幅': 0.40, '流入资金': 1297.9, '流出资金': 1483.8, '净额': -185.9, '领涨股': '昆船智能', '领涨股-涨跌幅': 20.0},
    ]


class SectorFundFlowTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.output = Path(self.folder.name)
        (self.output / wechat_queue.QUEUE_DIRNAME).mkdir()
        self.now = datetime(2026, 12, 3, 13, 55, tzinfo=sff.CN)
        self.cfg = {
            'positions': [
                {'code': '600641', 'name': '先导基电', 'type': 'stock', 'quantity': 300, 'cost': 35.4, 'baseline_price': 35.4, 'sector': ''},
                {'code': '000636', 'name': '风华高科', 'type': 'stock', 'quantity': 200, 'cost': 34.2, 'baseline_price': 34.2, 'sector': ''},
                {'code': '002384', 'name': '东山精密', 'type': 'stock', 'quantity': 100, 'cost': 72.8, 'baseline_price': 72.8, 'sector': ''},
                {'code': '002261', 'name': '拓维信息', 'type': 'stock', 'quantity': 100, 'cost': 29.3, 'baseline_price': 29.3, 'sector': ''},
            ],
        }
        self.mock_boards = {
            '600641': {'thscode': '600641.SH', 'industry': '半导体', 'industry_code': '881121.TI', 'region': '上海', 'concepts': ['融资融券', '沪股通', '芯片概念']},
            '000636': {'thscode': '000636.SZ', 'industry': '元件', 'industry_code': '881122.TI', 'region': '广东', 'concepts': ['融资融券', '华为概念']},
            '002384': {'thscode': '002384.SZ', 'industry': '元件', 'industry_code': '881122.TI', 'region': '江苏', 'concepts': ['融资融券', '华为概念']},
            '002261': {'thscode': '002261.SZ', 'industry': '软件开发', 'industry_code': '881163.TI', 'region': '湖南', 'concepts': ['融资融券', '华为概念', '电子身份证']},
        }

    def test_ths_fetch_stock_boards_parses_and_sanitizes_errors(self):
        self.assertEqual(ths.stock_to_thscode('600641'), '600641.SH')
        self.assertEqual(ths.stock_to_thscode('002261'), '002261.SZ')
        self.assertEqual(ths.stock_to_thscode('920001'), '920001.BJ')
        self.assertIsNone(ths.stock_to_thscode('invalid'))

        resp = Mock(status_code=200)
        resp.json.return_value = {
            'code': 0,
            'data': {'item': [{
                'thscode': '002261.SZ',
                'index_list': [
                    {'thscode': '881163.TI', 'name': '软件开发', 'type': 'industry'},
                    {'thscode': '882001.TI', 'name': '湖南', 'type': 'region'},
                    {'thscode': '885806.TI', 'name': '华为概念', 'type': 'cn_concept'},
                    {'thscode': '885806.TI', 'name': '华为概念', 'type': 'cn_concept'},
                ],
            }]},
        }
        with patch.object(ths.requests, 'Session') as session_cls:
            get = session_cls.return_value.__enter__.return_value.get
            get.return_value = resp
            boards = ths.fetch_stock_boards('secret-key-xyz', ['002261'])
        self.assertEqual(boards['002261']['industry'], '软件开发')
        self.assertEqual(boards['002261']['concepts'], ['华为概念'])
        self.assertFalse(get.call_args.kwargs['allow_redirects'])

        err_resp = Mock(status_code=401)
        with patch.object(ths.requests, 'Session') as session_cls:
            session_cls.return_value.__enter__.return_value.get.return_value = err_resp
            with self.assertRaises(ths.ReferenceError) as ctx:
                ths.fetch_stock_boards('secret-key-xyz', ['002261'])
        self.assertNotIn('secret-key-xyz', str(ctx.exception))

    def test_normalization_filters_noise_dedups_and_classifies_divergence(self):
        ind_rows, _ = sff.normalize_flow_rows(
            _sample_industries(), 'industry',
            prev_net_map={'软件开发': 1.0, '半导体': -80.0},
        )
        by_ind = {r['name']: r for r in ind_rows}
        self.assertEqual(by_ind['IT服务']['divergence'], 'up_outflow')
        self.assertEqual(by_ind['白酒']['divergence'], 'down_inflow')
        self.assertEqual(by_ind['软件开发']['delta_net_yi'], 4.5)
        self.assertEqual(by_ind['半导体']['delta_net_yi'], -7.85)

        con_rows, noise_cnt = sff.normalize_flow_rows(_sample_concepts(), 'concept', filter_noise=True)
        names = {r['name'] for r in con_rows}
        self.assertEqual(noise_cnt, 3)  # 2x 融资融券 + 1x 沪股通
        self.assertNotIn('融资融券', names)
        self.assertNotIn('沪股通', names)
        self.assertIn('芯片概念', names)
        self.assertEqual({r['name']: r['divergence'] for r in con_rows}['芯片概念'], 'up_outflow')
        self.assertEqual({r['name']: r['divergence'] for r in con_rows}['黄金概念'], 'down_inflow')

    def test_holding_board_cache_and_fallback(self):
        fetch_mock = Mock(return_value=self.mock_boards)
        snap1 = sff.build_sector_flow_snapshot(
            self.output, self.cfg, _sample_industries(), _sample_concepts(),
            now=self.now, load_key_fn=lambda: 'fixture-key', fetch_boards_fn=fetch_mock,
        )
        self.assertEqual(snap1['status'], 'ready')
        self.assertTrue(snap1['ths_api_connected'])
        self.assertEqual(snap1['board_source'], 'ths_fuyao')
        self.assertEqual(fetch_mock.call_count, 1)

        # Verify holding flow details
        xd = snap1['holding_flows']['600641']
        self.assertEqual(xd['industry'], '半导体')
        self.assertEqual(xd['industry_net_yi'], -87.85)
        self.assertEqual(xd['risk_level'], 'warning')
        self.assertEqual(xd['top_concepts'][0]['name'], '芯片概念')  # 融资融券/沪股通 filtered

        # Second call within 24h must hit disk cache, NOT call API again
        snap2 = sff.build_sector_flow_snapshot(
            self.output, self.cfg, _sample_industries(), _sample_concepts(),
            now=self.now + timedelta(minutes=5), load_key_fn=lambda: 'fixture-key', fetch_boards_fn=fetch_mock,
        )
        self.assertEqual(fetch_mock.call_count, 1)
        self.assertEqual(snap2['holding_flows']['002261']['industry'], '软件开发')

        # Fallback to config sector when no key & empty cache
        with TemporaryDirectory() as tmp2:
            cfg_fb = {'positions': [{'code': '600641', 'name': '先导基电', 'type': 'stock', 'quantity': 100, 'sector': '半导体'}]}
            snap_fb = sff.build_sector_flow_snapshot(
                Path(tmp2), cfg_fb, _sample_industries(), _sample_concepts(),
                now=self.now, load_key_fn=lambda: None,
            )
            self.assertFalse(snap_fb['ths_api_connected'])
            self.assertEqual(snap_fb['holding_flows']['600641']['industry'], '半导体')
            self.assertEqual(snap_fb['holding_flows']['600641']['source'], 'config')

    def test_wechat_alerts_group_holdings_dedup_and_respect_session(self):
        prev_snap = {
            'status': 'ready',
            'asof': (self.now - timedelta(seconds=60)).isoformat(timespec='seconds'),
            '_industry_net_map': {'软件开发': 1.0, '半导体': -80.0},
            '_concept_net_map': {},
        }
        snap = sff.build_sector_flow_snapshot(
            self.output, self.cfg, _sample_industries(), _sample_concepts(),
            now=self.now, prev_snapshot=prev_snap,
            load_key_fn=lambda: 'fixture-key', fetch_boards_fn=lambda k, c: self.mock_boards,
        )

        # Off-hours must dispatch 0
        after_close = self.now.replace(hour=15, minute=10)
        self.assertEqual(sff.dispatch_sector_flow_alerts(self.output, self.cfg, snap, now=after_close), 0)

        # Live trading hours: should emit grouped holding alerts + hot industry + surge + hot concept
        sent = sff.dispatch_sector_flow_alerts(self.output, self.cfg, snap, now=self.now)
        self.assertGreaterEqual(sent, 4)

        queued = [json.loads(p.read_text(encoding='utf-8')) for p in (self.output / wechat_queue.QUEUE_DIRNAME).glob('*.json')]
        categories = {e['category'] for e in queued}
        # Only bridge-supported categories are emitted!
        self.assertTrue(categories.issubset({'trade-alert', 'market-activity'}))

        # 风华高科 & 东山精密 share 元件 -> merged into ONE alert
        elem_alerts = [e for e in queued if '元件' in e['title']]
        self.assertEqual(len(elem_alerts), 1)
        self.assertIn('风华高科', elem_alerts[0]['body'])
        self.assertIn('东山精密', elem_alerts[0]['body'])

        # 贵金属 (+12亿), 软件开发 (短时加速 +4.5亿), 金属铜 (+18亿) all queued
        titles = ' | '.join(e['title'] for e in queued)
        self.assertIn('半导体', titles)
        self.assertIn('贵金属', titles)
        self.assertIn('软件开发', titles)
        self.assertIn('金属铜', titles)

        # Immediate repeat must dedup to 0
        self.assertEqual(sff.dispatch_sector_flow_alerts(self.output, self.cfg, snap, now=self.now + timedelta(seconds=45)), 0)

    def test_web_endpoints_and_csrf_protection(self):
        (self.output / 'config.json').write_text(
            json.dumps({
                'cash': 20000, 'baseline_equity': 100000, 'baseline_date': '2026-12-01',
                'max_additional_loss': 5000, 'positions': self.cfg['positions'],
                'watchlist': [], 'alert_levels': [], 'trade_plans': {},
            }, ensure_ascii=False),
            encoding='utf-8',
        )
        client = create_app(self.output).test_client()
        with patch.object(sff, 'fetch_ths_sector_flows', return_value=(_sample_industries(), _sample_concepts())), \
             patch.object(ths, 'load_key', return_value='fixture-key'), \
             patch.object(ths, 'fetch_stock_boards', return_value=self.mock_boards):
            r = client.get('/api/sector-fund-flow')
        self.assertEqual(r.status_code, 200)
        payload = r.get_json()
        self.assertEqual(payload['status'], 'ready')
        self.assertTrue(all(not k.startswith('_') for k in payload))
        self.assertEqual(payload['industries_outflow'][0]['name'], '半导体')
        self.assertEqual(payload['filtered_noise_count'], 3)
        self.assertEqual(payload['holding_flows']['600641']['industry'], '半导体')

        # PUT alerts requires CSRF
        r_no_csrf = client.put('/api/sector-fund-flow/alerts', json={'holding_outflow_yi': 25})
        self.assertEqual(r_no_csrf.status_code, 403)

        r_ok = client.put(
            '/api/sector-fund-flow/alerts',
            headers={'Host': 'localhost', 'X-CSRF-Token': CSRF},
            json={'enabled': True, 'holding_outflow_yi': 25, 'hot_industry_inflow_yi': 6},
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.get_json()['alert_settings']['holding_outflow_yi'], 25.0)
        self.assertEqual(r_ok.get_json()['alert_settings']['hot_industry_inflow_yi'], 6.0)

        # Dashboard HTML includes sector fund flow UI elements
        html = client.get('/').data.decode('utf-8')
        self.assertIn('id="holding-sector-cards"', html)
        self.assertIn('id="sector-ind-inflow"', html)
        self.assertIn('id="sector-alert-form"', html)

    def test_background_monitor_is_non_blocking_and_handles_failure(self):
        monitor = sff.SectorFundFlowMonitor(
            fetch_flows_fn=lambda: (_sample_industries(), _sample_concepts()),
            load_key_fn=lambda: 'fixture-key',
            fetch_boards_fn=lambda k, c: self.mock_boards,
        )
        self.addCleanup(monitor._pool.shutdown)
        first = monitor.tick(self.output, self.cfg, active=True, notify=True, cal_ok=True, now=self.now)
        self.assertIsNone(first)
        monitor._future.result(timeout=5)
        second = monitor.tick(self.output, self.cfg, active=True, notify=True, cal_ok=True, now=self.now + timedelta(seconds=10))
        self.assertIsNotNone(second)
        self.assertEqual(second['holding_flows']['600641']['industry'], '半导体')
        self.assertTrue((self.output / sff.SNAPSHOT_FILE).exists())


if __name__ == '__main__':
    unittest.main()
