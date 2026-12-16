"""Offline unit tests for Market Pulse, Event Calendar, Dual-Horizon Diagnosis, and UI renderers."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo
import pandas as pd

from event_calendar import build_event_calendar, monthly_events
from market_pulse import compute_sentiment_score, evaluate_index_moat
from portfolio_test_fixture import account_fixture
from stock_diagnosis import build_ohlcv_series, build_stock_diagnosis
from web_dashboard import create_app

CST = ZoneInfo('Asia/Shanghai')
ROOT = Path(__file__).resolve().parent


def _synthetic_bars(start_price=3600.0, slope=0.0, count=70, vol_last=100.0, vol_prev=150.0):
    days = pd.bdate_range(end='2026-12-07', periods=count)
    bars = []
    for i, d in enumerate(days):
        c = round(start_price + slope * i, 2)
        bars.append({
            'date': str(d.date()), 'open': c - 1.0, 'close': c, 'high': c + 2.0,
            'low': c - 2.0, 'volume': vol_last if i == count - 1 else vol_prev,
        })
    return bars


class MarketPulseAndDiagnosisTests(unittest.TestCase):
    def test_index_moat_classifies_bull_warn_and_double_breakdown(self):
        # Rising trend -> 多头排列 + 放量
        bull = evaluate_index_moat('sh000001', '000001', '上证指数',
                                   _synthetic_bars(3200, 6.0, vol_last=200.0, vol_prev=150.0))
        self.assertTrue(bull['valid'])
        self.assertTrue(bull['is_bull'])
        self.assertEqual(bull['status'], '多头排列')
        self.assertEqual(bull['vol_label'], '放量')
        self.assertGreater(bull['momentum_20d_pct'], 0)

        # Falling trend -> 双线破位 + 缩量
        bear = evaluate_index_moat('sh000001', '000001', '上证指数',
                                   _synthetic_bars(4000, -6.0, vol_last=100.0, vol_prev=150.0))
        self.assertFalse(bear['is_bull'])
        self.assertEqual(bear['status'], '双线破位')
        self.assertEqual(bear['vol_label'], '缩量')
        self.assertLess(bear['ma20_diff_pct'], 0)
        self.assertLess(bear['ma60_diff_pct'], 0)

    def test_sentiment_score_ranges_and_respects_max_exposure_cap(self):
        cold_indices = [
            evaluate_index_moat(f'sh00000{i}', f'00000{i}', f'指数{i}',
                                _synthetic_bars(4000, -5.0, vol_last=100.0, vol_prev=150.0))
            for i in range(4)
        ]
        cold = compute_sentiment_score(
            {'up_pct': 23.0, 'limit_up': 43, 'limit_down': 28, 'broken_rate_pct': 32.0, 'prev_zt_avg_pct': -0.5},
            cold_indices, 11500.0, max_exposure_pct=80.0,
        )
        self.assertLess(cold['score'], 50)
        self.assertEqual(cold['bull_count'], 0)
        self.assertLessEqual(cold['suggested_position_pct'], 30)
        self.assertEqual(len(cold['breakdown']), 5)

        hot_indices = [
            evaluate_index_moat(f'sh00000{i}', f'00000{i}', f'指数{i}',
                                _synthetic_bars(3200, 6.0, vol_last=210.0, vol_prev=150.0))
            for i in range(4)
        ]
        hot = compute_sentiment_score(
            {'up_pct': 78.0, 'limit_up': 95, 'limit_down': 3, 'broken_rate_pct': 14.0, 'prev_zt_avg_pct': 3.5},
            hot_indices, 21000.0, max_exposure_pct=60.0,
        )
        self.assertGreaterEqual(hot['score'], 75)
        self.assertEqual(hot['bull_count'], 4)
        self.assertLessEqual(hot['suggested_position_pct'], 60)

    def test_event_calendar_december_2026_schedule_and_sh_tracking(self):
        events = monthly_events(2026, 12)
        by_id = {e['id']: e for e in events}
        self.assertEqual(by_id['nfp-2026-12']['date'], '2026-12-04')
        self.assertEqual(by_id['fomc-2026-12-10']['date'], '2026-12-10')
        self.assertEqual(by_id['futures-2026-12']['date'], '2026-12-18')
        self.assertIn('四巫日', by_id['futures-2026-12']['title'])
        self.assertEqual(by_id['lpr-2026-12']['date'], '2026-12-21')  # 20th is Sunday -> Monday 21st
        self.assertEqual(by_id['etf-opt-2026-12']['date'], '2026-12-23')
        self.assertEqual(by_id['pmi-2026-12']['date'], '2026-12-31')

        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            sh_bars = [
                {'date': '2026-12-04', 'open': 3610, 'close': 3618.69, 'high': 3625, 'low': 3600, 'volume': 100},
                {'date': '2026-12-07', 'open': 3606, 'close': 3600.62, 'high': 3622, 'low': 3578, 'volume': 90},
            ]
            (out / 'sh_index_daily_cache.json').write_text(json.dumps({
                'updated_at': '2026-12-07T15:05:00+08:00', 'bars': sh_bars,
            }), encoding='utf-8')
            now = datetime(2026, 12, 7, 15, 5, tzinfo=CST)
            cal = build_event_calendar(out, month='2026-12', now=now, fetch_sh=False)
            self.assertEqual(cal['month'], '2026-12')
            self.assertEqual(cal['high_risk_count'], 3)
            ev_map = {e['id']: e for e in cal['events']}
            # NFP on 12-04 evening impacts next trading day 12-07 (-0.50%)
            self.assertTrue(ev_map['nfp-2026-12']['passed'])
            self.assertEqual(ev_map['nfp-2026-12']['post_market']['trade_date'], '2026-12-07')
            self.assertAlmostEqual(ev_map['nfp-2026-12']['post_market']['sh_pct'], -0.5, places=2)
            # FOMC on 12-10 is 3 days away -> appears in near_high_risk
            self.assertEqual(ev_map['fomc-2026-12-10']['countdown'], '3天后')
            self.assertTrue(any(e['id'] == 'fomc-2026-12-10' for e in cal['near_high_risk']))

    def test_ohlcv_weekly_aggregation_and_dual_horizon_diagnosis(self):
        days = pd.bdate_range(end='2026-12-07', periods=160)
        closes = [15.0 + i * 0.03 for i in range(160)]
        hist = pd.DataFrame({
            'date': days, 'open': [c - 0.05 for c in closes], 'high': [c + 0.15 for c in closes],
            'low': [c - 0.15 for c in closes], 'close': closes, 'volume': [50000 + i * 100 for i in range(160)],
        })
        daily, weekly = build_ohlcv_series(hist)
        self.assertEqual(len(daily), 90)
        self.assertGreaterEqual(len(weekly), 25)
        self.assertIsNotNone(daily[-1]['ma20'])
        self.assertIsNotNone(weekly[-1]['ma20'])

        fund = {
            'available': True, 'report_period': '2026-09-30', 'pe_ttm': 21.8, 'pb': 4.1,
            'market_cap_yi': 165.0, 'roe': 19.5, 'gross_margin': 54.4,
            'profit_yoy': 6.8, 'revenue_yoy': 5.9, 'cashflow_to_profit': 0.99, 'debt_ratio': 20.6,
        }
        diag = build_stock_diagnosis(
            daily, weekly,
            {'macd': {'status': '多头柱'}, 'rsi': {'rsi14': 58.0}},
            {'interpretation': {'action': '偏买入观察', 'phase': '上升笔'}},
            fund,
        )
        self.assertGreaterEqual(diag['short_term']['score'], 70)
        self.assertGreaterEqual(diag['medium_term']['score'], 70)
        self.assertIsNotNone(diag['medium_term']['fundamental_score'])

        # Without fundamentals (e.g. ETF) still returns transparent weekly-only score
        etf_diag = build_stock_diagnosis(daily, weekly, {}, {}, {'available': False, 'reason': 'ETF无财报'})
        self.assertIn('周线', etf_diag['medium_term']['verdict'])
        self.assertIsNone(etf_diag['medium_term']['fundamental_score'])

    def test_web_routes_for_pulse_calendar_and_analyze_demo(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / 'output'
            out.mkdir()
            (root / 'config.json').write_text(json.dumps(account_fixture()), encoding='utf-8')
            client = create_app(root).test_client()
            headers = {'Host': '127.0.0.1:8765'}

            # Event calendar route (offline=1)
            cal_res = client.get('/api/event-calendar?month=2026-12&offline=1', headers=headers)
            self.assertEqual(cal_res.status_code, 200, cal_res.json)
            self.assertEqual(cal_res.json['month'], '2026-12')
            self.assertEqual(client.get('/api/event-calendar?month=bad', headers=headers).status_code, 400)

            # Market pulse route (mocked cache)
            (out / 'market_pulse.json').write_text(json.dumps({
                'valid': True, 'asof': '2026-12-07',
                'updated_at': datetime.now(CST).isoformat(timespec='seconds'),
                'score': 41, 'tier': 'cold', 'headline': '低迷', 'suggested_position_pct': 30,
                'trend_position_pct': 30, 'sentiment_position_pct': 41,
                'bull_count': 0, 'total_indices': 4, 'breakdown': [], 'indices': [],
            }), encoding='utf-8')
            pulse_res = client.get('/api/market-pulse', headers=headers)
            self.assertEqual(pulse_res.status_code, 200, pulse_res.json)
            self.assertEqual(pulse_res.json['score'], 41)

            # /api/analyze demo returns ohlcv_daily, ohlcv_weekly, diagnosis
            ana_res = client.get('/api/analyze/300274?mode=demo', headers=headers)
            self.assertEqual(ana_res.status_code, 200, ana_res.json)
            self.assertGreater(len(ana_res.json['ohlcv_daily']), 50)
            self.assertGreater(len(ana_res.json['ohlcv_weekly']), 20)
            self.assertIn('short_term', ana_res.json['diagnosis'])
            self.assertIn('medium_term', ana_res.json['diagnosis'])

    @unittest.skipUnless(shutil.which('node'), 'Node is required for JS renderer checks')
    def test_frontend_renderers_for_pulse_calendar_dual_klines_and_diagnosis(self):
        harness = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const nodes=new Map();
function element(id){if(!nodes.has(id))nodes.set(id,{textContent:'',innerHTML:'',className:'',hidden:false,dataset:{},style:{},classList:{add(){},remove(){}},addEventListener(){}});return nodes.get(id);}
const context={assert,console,Intl,Date,JSON,Number,String,Math,Set,Map,Array,Error,Promise,encodeURIComponent,
 document:{querySelector(){return {content:'csrf'};},getElementById:element,addEventListener(){}},
 localStorage:{getItem(){return '[]';},setItem(){}},setTimeout(){return 1;},clearTimeout(){},setInterval(){},
 window:{addEventListener(){}},confirm(){return true;}};
vm.createContext(context);vm.runInContext(fs.readFileSync('static/dashboard.js','utf8'),context);
vm.runInContext(`
 renderMarketPulse({
  valid:true, asof:'2026-12-07', updated_at:'2026-12-07T15:00:00+08:00', source:'测试源',
  score:41, tier:'cold', headline:'低迷 · 轻仓等信号', suggested_position_pct:30,
  trend_position_pct:30, sentiment_position_pct:41, turnover_wan_yi:1.51,
  advancing:1534, declining:3555, up_pct:29.4, limit_up:51, limit_down:42, broken_rate_pct:31.1,
  bull_count:0, total_indices:4,
  breakdown:[{label:'赚钱效应',score:11.0,max:30,detail:'上涨占比 29.4%'}],
  indices:[{name:'上证指数',valid:true,status:'双线破位',status_level:'bear',price:3600.62,pct:-0.5,momentum_20d_pct:-1.99,ma20:3601.71,ma20_diff_pct:-0.4,ma60:3724.77,ma60_diff_pct:-3.7,vol_ratio:0.67,vol_label:'缩量'}],
 });
 assert.ok($('pulse-body').innerHTML.includes('41') && $('pulse-body').innerHTML.includes('炸板率 31.1%'));
 assert.ok($('pulse-indices').innerHTML.includes('双线破位') && $('pulse-indices').innerHTML.includes('MA20生命线'));

 renderEventCalendar({
  month:'2026-12', prev_month:'2026-11', next_month:'2027-01', total_count:7, high_risk_count:3, upcoming_count:6, passed_count:1,
  near_high_risk:[{countdown:'3天后',date:'2026-12-10',weekday:'周四',time:'03:00',title:'美联储议息'}],
  events:[{date:'2026-12-10',weekday:'周四',time:'03:00',title:'美联储议息',risk:'high',risk_label:'高风险',category:'海外宏观',impact:'影响利率',passed:false,delta_days:3,countdown:'3天后',post_market:null,post_market_status:'未发生'}],
 });
 assert.ok(!$('calendar-near-banner').hidden && $('calendar-list').innerHTML.includes('美联储议息'));

 const bars=[
  {date:'2026-11-01',open:17,high:18,low:16.5,close:17.8,volume:1000,ma5:17.2,ma10:17.0,ma20:16.8},
  {date:'2026-11-02',open:17.8,high:18.5,low:17.5,close:18.2,volume:1200,ma5:17.5,ma10:17.2,ma20:16.9},
  {date:'2026-11-03',open:18.2,high:18.9,low:18.0,close:18.6,volume:1400,ma5:17.9,ma10:17.4,ma20:17.0},
  {date:'2026-11-04',open:18.6,high:19.1,low:18.1,close:18.7,volume:1300,ma5:18.2,ma10:17.6,ma20:17.1},
 ];
 const khtml=plotDualKlines(bars,bars,{stop_loss:16.5,take_profit_1:20.0,take_profit_2:21.5,reference:18.0},bars);
 assert.ok(khtml.includes('日K线') && khtml.includes('周K线') && khtml.includes('<rect'));

 renderStockDiagnosis({
  short_term:{horizon:'短线 · 3~20交易日',score:84,grade:'A',verdict:'多维共振',parts:[{label:'均线',score:26,max:30,detail:'多头'}]},
  medium_term:{horizon:'中线 · 3~12个月',score:72,grade:'B',verdict:'稳健',fundamental_score:35.5,parts:[{label:'基本面',score:35.5,max:50,detail:'2026-09-30'}]},
  fundamentals:{available:true,report_period:'2026-09-30',pe_ttm:21.8,pb:4.1,market_cap_yi:165.0,roe:19.5,gross_margin:54.4,profit_yoy:6.8,revenue_yoy:5.9,cashflow_to_profit:0.99,debt_ratio:20.6},
  disclaimer:'仅作研究参考',
 });
 assert.ok($('stock-diagnosis-card').innerHTML.includes('19.50%') && $('stock-diagnosis-card').innerHTML.includes('54.40%') && $('stock-diagnosis-card').innerHTML.includes('35.5/50分'));
`,context);
'''
        res = subprocess.run(['node', '-e', harness], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_intraday_volume_projection_and_missing_indices_degradation(self):
        from market_pulse import _intraday_volume_fraction

        morning = datetime(2026, 12, 14, 9, 46, tzinfo=CST)
        frac = _intraday_volume_fraction(morning)
        self.assertIsNotNone(frac)
        self.assertTrue(0.18 <= frac <= 0.28, frac)
        self.assertIsNone(_intraday_volume_fraction(datetime(2026, 12, 14, 15, 10, tzinfo=CST)))

        # Intraday projection avoids falsely labeling early-session volume as 缩量
        bars = _synthetic_bars(3600, 1.0, vol_last=150.0, vol_prev=150.0)
        moat = evaluate_index_moat(
            'sh000001', '000001', '上证指数', bars,
            {'price': 3680.0, 'pct': 0.5, 'volume': 40.0},
            today_str='2026-12-08', intraday_vol_scale=1.0 / frac,
        )
        self.assertTrue(moat['vol_projected'])
        self.assertGreater(moat['vol_ratio'], 1.0)
        self.assertEqual(moat['vol_label'], '放量')

        # Missing index bars must NOT masquerade as 0/4 or clamp trend_cap to 30%
        degraded = compute_sentiment_score(
            {'up_pct': 70.0, 'limit_up': 45, 'limit_down': 5},
            [{'symbol': 'sh000001', 'valid': False}],
            3900.0, max_exposure_pct=80.0, projected_turnover_yi=17200.0,
        )
        by_key = {b['key']: b for b in degraded['breakdown']}
        self.assertEqual(by_key['index_position']['detail'], '指数日线待核验')
        self.assertEqual(degraded['trend_position_pct'], 60)
        self.assertGreater(by_key['volume_energy']['score'], 8.0)
        self.assertIn('预估 1.72万亿', by_key['volume_energy']['detail'])

    def test_diagnosis_flat_rsi14_chase_penalty_and_partial_fundamentals(self):
        days = pd.bdate_range(end='2026-12-07', periods=160)
        closes = [15.0 + i * 0.03 for i in range(155)] + [20.5, 22.0, 23.5, 25.0, 26.8]
        hist = pd.DataFrame({
            'date': days, 'open': [c - 0.1 for c in closes], 'high': [c + 0.2 for c in closes],
            'low': [c - 0.2 for c in closes], 'close': closes, 'volume': [50000] * 159 + [120000],
        })
        daily, weekly = build_ohlcv_series(hist)

        # Flat top-level rsi14 from technical_engine.py must be recognized and rendered
        diag = build_stock_diagnosis(
            daily, weekly,
            {'macd': {'status': '多头柱'}, 'rsi14': 58.2},
            {'interpretation': {'action': '继续观察', 'phase': '上升笔'}},
            {'available': True, 'has_financials': False, 'pe_ttm': 30.0},
        )
        ind_part = [p for p in diag['short_term']['parts'] if p['label'] == 'MACD与RSI动能'][0]
        self.assertIn('RSI 58.2', ind_part['detail'])
        self.assertEqual(ind_part['score'], 20.0)
        # Valuation-only payload without financial statements falls back to weekly trend (no 0/50 Grade D poisoning)
        self.assertIsNone(diag['medium_term']['fundamental_score'])
        self.assertGreaterEqual(diag['medium_term']['score'], 80)


if __name__ == '__main__':
    unittest.main()
