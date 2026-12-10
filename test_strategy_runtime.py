"""Cash-flow accounting, evidence authority and local API regressions, no network."""
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import patch
import strategy_runtime as runtime
from portfolio_test_fixture import account_fixture
from web_dashboard import create_app,CSRF,json_hash

class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.out=Path(self.tmp.name)/'output'
        self.cfg=account_fixture();self.cfg['strategy_v1']={'enabled':True,**runtime.DEFAULTS}
        self.cfg['trade_plans']={};self.now=datetime.now(runtime.CST)
    def test_unverified_never_initializes(self):
        a=runtime.observe(self.out,self.cfg,60000,verified=False)
        self.assertFalse(a['initialized']);self.assertFalse(a['verified'])
    def test_example_needs_explicit_account_reconciliation(self):
        cfg = {**self.cfg, 'account_profile': 'example', 'positions': []}
        account = runtime.observe(self.out, cfg, cfg['cash'], verified=True)
        self.assertTrue(account['example_unconfirmed'])
        self.assertFalse((self.out/'strategy_account.json').exists())
        account = runtime.observe(self.out, cfg, 59_000, verified=True, reconcile=True)
        self.assertEqual(account['high_water'], 59_000)
        self.assertFalse(account['example_unconfirmed'])
    def test_unreadable_initialized_account_never_creates_new_start(self):
        self.out.mkdir()
        path = self.out/'strategy_account.json'
        path.write_text('{invalid')
        with self.assertRaisesRegex(ValueError, '禁止重置高水位'):
            runtime.observe(self.out, self.cfg, 60_000, verified=True)
        self.assertEqual(path.read_text(), '{invalid')
    def test_initialization_and_effective_risk_tiers_share_settings(self):
        from risk_extensions import tier_alerts, risk_level
        from strategy_v1 import strategy_prefs
        cfg = {'strategy_v1': {'enabled':True, 'loss_budget':900, 'account_risk_budget':950,
                               'min_fees':25, 'fee_reserve':30, 'pause_drawdown':300, 'reduce_drawdown':600}}
        limits = runtime.settings(cfg)
        self.assertEqual(limits, strategy_prefs(cfg))
        self.assertEqual((limits['loss_budget'],limits['min_fees']), (900,30))
        risk = {'valid':True,'budget':900,'used':610,'settings':limits,'strategy':{'enabled':True},
                'existing_planned_stress':0,'remaining':290}
        self.assertEqual(tier_alerts(risk)[0]['level'], 600)
        self.assertEqual(risk_level(risk)['drawdown_level'], 'high')
    def test_cash_flow_preserves_high_and_loss(self):
        a=runtime.observe(self.out,self.cfg,60000,verified=True)
        self.assertEqual(a['high_water'],60000)
        runtime.observe(self.out,self.cfg,59600,verified=True)
        runtime.add_flow(self.out,self.cfg,{'date':str(self.now.date()),'amount':8000})
        self.cfg['cash']+=8000
        a=runtime.observe(self.out,self.cfg,67600,verified=True)
        self.assertTrue(a['needs_reconcile']);self.assertFalse(a['verified'])
        a=runtime.observe(self.out,self.cfg,67600,verified=True,reconcile=True)
        self.assertEqual(a['high_water'],60000);self.assertEqual(a['drawdown'],400)
        self.assertEqual(a['adjusted_equity'],59600);self.assertEqual(a['net_external_flow'],8000)
        a=runtime.observe(self.out,self.cfg,68200,verified=True)
        self.assertEqual(a['high_water'],60200);self.assertEqual(a['drawdown'],0)
    def test_ledger_change_cannot_auto_reset(self):
        runtime.observe(self.out,self.cfg,60000,verified=True)
        self.cfg['positions'][0]['quantity']+=100
        a=runtime.observe(self.out,self.cfg,60500,verified=True)
        self.assertTrue(a['needs_reconcile']);self.assertEqual(a['high_water'],60000)
    def test_three_losses_calendar_pause_and_duplicate(self):
        runtime.observe(self.out,self.cfg,60000,verified=True)
        ds=[str((self.now+timedelta(days=i)).date()) for i in (0,1,2,3)]
        runtime.write(self.out/'strategy_calendar.json',{'verified':True,'dates':ds})
        for i in range(3):
            row=runtime.add_review(self.out,self.cfg,{'code':f'60000{i}','opened_on':ds[0],'closed_on':ds[0],'net_pnl':-100,'planned_risk':150})
        self.assertTrue(row['pause_trigger']);self.assertAlmostEqual(row['net_r'],-2/3,places=3)
        a=runtime.get_account(self.out,self.cfg);self.assertTrue(a['paused']);self.assertEqual(a['pause_until'],ds[2])
        with self.assertRaises(ValueError):runtime.add_review(self.out,self.cfg,{'code':'600002','opened_on':ds[0],'closed_on':ds[0],'net_pnl':1,'planned_risk':150})
        self.assertFalse(runtime.get_account(self.out,self.cfg,self.now+timedelta(days=3))['paused'])
    def test_budget_latch_survives_rebound(self):
        runtime.observe(self.out,self.cfg,60000,verified=True)
        a=runtime.observe(self.out,self.cfg,59000,verified=True);self.assertTrue(a['paused'])
        self.assertTrue(runtime.observe(self.out,self.cfg,61000,verified=True)['paused'])
    def test_percent_budget_latch_uses_same_equity_as_sizing(self):
        from portfolio_risk_overlay import resolve_dynamic_limits
        from strategy_defaults import V2_RECOMMENDED
        raw = self.cfg['strategy_v1']
        raw.update(sizing_mode='percent')
        validated, _ = runtime.validate_v2_settings({'sizing_mode':'percent'})
        displayed = runtime.v2_settings_view(self.cfg)
        effective = resolve_dynamic_limits(41000, runtime.settings(self.cfg), raw)
        keys = ('per_trade_risk_pct','loss_budget_pct','pause_drawdown_pct','reduce_drawdown_pct')
        for key in keys:
            self.assertEqual(validated[key], V2_RECOMMENDED[key])
            self.assertEqual(displayed[key], V2_RECOMMENDED[key])
            self.assertEqual(effective[key], V2_RECOMMENDED[key])
        runtime.observe(self.out, self.cfg, 42000, verified=True)
        early = runtime.observe(self.out, self.cfg, 41000, verified=True)
        self.assertFalse(early.get('budget_exhausted', False))
        exhausted = runtime.observe(self.out, self.cfg, 39900, verified=True)
        self.assertTrue(exhausted['budget_exhausted'])
        self.assertEqual(exhausted['budget_exhausted_limit'], 1995.0)

    def test_today_unsynced_t_fill_does_not_change_high_water(self):
        position = self.cfg['positions'][0]
        code = str(position['code']).zfill(6)
        runtime.observe(self.out, self.cfg, 60000, verified=True, at=self.now)
        runtime.write(self.out / 't_ledger.json', {'cycles':[{
            'code':code, 'date':self.now.date().isoformat(), 'base_quantity':position['quantity'],
            'quantity':100, 'buyback_quantity':0,
        }]})
        status = runtime.observe(self.out, self.cfg, 70000, verified=True, at=self.now)
        self.assertEqual(status['high_water'], 60000)
        self.assertEqual(status['unsynced_t_codes'], [code])
        self.assertFalse(status['verified'])
        with self.assertRaisesRegex(ValueError, '先完成成交对账'):
            runtime.observe(self.out, self.cfg, 70000, verified=True, reconcile=True, at=self.now)

    def test_entry_correlation_uses_completed_session_and_retains_missing_pairs(self):
        import pandas as pd
        clock = datetime(2026, 12, 10, 10, tzinfo=runtime.CST)
        held, missing, candidate = '600001', '600002', '600003'
        self.cfg['positions'] = [{'code':code,'quantity':100} for code in (held, missing)]
        self.cfg['trade_plans'] = {candidate:{'valid_on':'2026-12-10','setup_verified':True}}
        self.cfg['strategy_v1']['correlation_guard'] = True
        dates = [str(day.date()) for day in pd.bdate_range(end='2026-12-10', periods=70)]
        runtime.write(self.out/'strategy_calendar.json', {'verified':True,'dates':dates})
        history = []
        close = 12
        for idx, day in enumerate(dates[:-1]):
            close *= 1 + (idx % 7 - 3)/1000
            history.append(dict(date=day, open=close, close=close, high=close*1.01, low=close*.99, volume=100))
        for code, rows in ((held,history),(candidate,history),(missing,history[:-1])):
            runtime.write(self.out/'strategy_evidence'/f'{code}.json', {'history':rows})
        corr = runtime.get_account(self.out, self.cfg, clock)['entry_correlations'][candidate]
        self.assertEqual(corr['asof'], '2026-12-09')
        self.assertEqual(corr['high_corr_codes'], [held])
        self.assertEqual(corr['missing_codes'], [missing])
    def test_forged_setup_flag_rejected(self):
        fixed={'entry_price':10,'stop_loss':9.5,'take_profit_1':11,'take_profit_2':11.5}
        with self.assertRaises(ValueError):runtime.validate_metadata(self.out,self.cfg,'600000',{'sector':'银行','setup_verified':True},fixed)
    def test_legacy_does_not_fabricate_dates_or_setup(self):
        p=self.cfg['positions'][0];code=str(p['code'])
        fixed={'entry_price':10,'stop_loss':9.5,'take_profit_1':11,'take_profit_2':11.5}
        plan=runtime.validate_metadata(self.out,self.cfg,code,{'sector':'测试','legacy_exit_only':True},fixed)
        self.assertTrue(plan['legacy_exit_only']);self.assertFalse(plan['setup_verified'])
        self.assertNotIn('buy_date',plan);self.assertEqual(plan['initial_stop_loss'],9.5)
    def test_settings_cannot_increase_design_caps(self):
        with self.assertRaises(ValueError):runtime.validate_settings({'per_trade_risk':300})
        self.assertEqual(runtime.validate_settings({})['min_fees'],20)
        self.assertEqual(runtime.validate_settings({})['max_exposure_pct'],60)
        with self.assertRaises(ValueError):runtime.validate_settings({'max_exposure_pct':80.1})
    def test_complete_daily_cache_does_not_refetch_slow_upstream(self):
        today=str(self.now.date());yesterday=str((self.now-timedelta(days=1)).date())
        future=str((self.now+timedelta(days=7)).date())
        runtime.write(self.out/'strategy_calendar.json',{'verified':True,'dates':[yesterday,today,future],'fetched_at':self.now.isoformat()})
        expected=today if self.now.hour*60+self.now.minute>=905 else yesterday
        cache={'history':[{'date':expected}]*120,'fetched_at':self.now.isoformat()}
        runtime.write(self.out/'strategy_evidence'/'benchmark.json',cache)
        runtime.write(self.out/'strategy_evidence'/'002463.json',cache)
        with patch('akshare.tool_trade_date_hist_sina',side_effect=AssertionError('refetched calendar')),patch('akshare.index_zh_a_hist',side_effect=AssertionError('refetched index')),patch('asset_history.history_by_asset',side_effect=AssertionError('refetched stock')):
            self.assertEqual(runtime.refresh_evidence(self.out,self.cfg,'002463'),[])
    def test_filled_plan_preserves_s0_and_execution_fields(self):
        p=self.cfg['positions'][0];code=str(p['code'])
        prior={'entry_price':10,'stop_loss':9.5,'take_profit_1':11,'take_profit_2':11.5,
               'sector':'旧仓','legacy_exit_only':True,'buy_date':str(self.now.date()),'actual_entry':9.9,
               'initial_quantity':p['quantity'],'initial_stop_loss':9.5}
        self.cfg['trade_plans'][code]=prior
        raised={k:prior[k] for k in ('entry_price','stop_loss','take_profit_1','take_profit_2')};raised['stop_loss']=9.8
        plan=runtime.validate_metadata(self.out,self.cfg,code,{'sector':'旧仓'},raised)
        self.assertEqual(plan['initial_stop_loss'],9.5);self.assertEqual(plan['actual_entry'],9.9)
        self.assertEqual(plan['buy_date'],prior['buy_date']);self.assertEqual(plan['initial_quantity'],p['quantity'])
        with self.assertRaises(ValueError):runtime.validate_metadata(self.out,self.cfg,code,{'actual_entry':10.1},raised)
    def test_expired_unfilled_plan_can_be_reprepared(self):
        code='600000';self.cfg['trade_plans'][code]={'entry_price':8,'stop_loss':7.5,'take_profit_1':9,'take_profit_2':9.5,'valid_on':'2026-01-01'}
        levels={'entry_price':10,'stop_loss':9.5,'take_profit_1':11,'take_profit_2':11.5,'trigger_price':9.99}
        runtime.write(self.out/'strategy_prepared.json',{'proof':{'code':code,'setup':{'levels':levels,'valid_on':str(self.now.date()),'signal_date':str((self.now-timedelta(days=1)).date())}}})
        body={'sector':'银行','prepared_id':'proof','review':{k:True for k in ['fundamentals_ok','event_clear','corporate_action_clear','resistance_clear']}}
        plan=runtime.validate_metadata(self.out,self.cfg,code,body,{k:v for k,v in levels.items() if k!='trigger_price'})
        self.assertEqual(plan['entry_price'],10);self.assertEqual(plan['initial_stop_loss'],9.5)
    def test_api_and_unknown_risk_keeps_equity(self):
        (Path(self.tmp.name)/'config.json').write_text(json.dumps(self.cfg))
        app=create_app(Path(self.tmp.name));client=app.test_client();headers={'Host':'localhost','X-CSRF-Token':CSRF}
        self.assertEqual(client.get('/api/strategy',headers=headers).status_code,200)
        r=client.put('/api/strategy/settings',headers=headers,json={'fee_reserve':25,'account_risk_budget':900})
        self.assertEqual(r.status_code,200,r.json)
        r=client.put('/api/strategy/settings',headers=headers,json={'max_exposure_pct':80})
        self.assertEqual(r.status_code,200,r.json)
        self.assertEqual(client.get('/api/strategy',headers=headers).json['settings']['max_exposure_pct'],80)
        self.assertEqual(client.delete('/api/trade-plan/'+self.cfg['positions'][0]['code'],headers=headers).status_code,400)
        cfg=json.loads((Path(self.tmp.name)/'config.json').read_text());self.assertEqual(cfg['strategy_v1']['min_fees'],25)
        self.assertEqual(cfg['strategy_v1']['loss_budget'],900);self.assertEqual(cfg['baseline_equity'],self.cfg['baseline_equity'])
        r=client.put('/api/trade-plan',headers=headers,json={'code':self.cfg['positions'][0]['code'],'sector':'旧仓','legacy_exit_only':True,'entry_price':10,'stop_loss':9.5,'take_profit_1':11,'take_profit_2':11.5})
        self.assertEqual(r.status_code,200,r.json)
        self.assertEqual(client.post('/api/strategy/reconcile',headers=headers,json={}).status_code,400)
        self.assertEqual(client.put('/api/strategy/settings',headers={'Host':'localhost'},json={}).status_code,403)
        from risk_engine import compute
        prices={str(p['code']):float(p['baseline_price']) for p in cfg['positions']}
        risk=compute(cfg,prices,fresh=True,strategy_account=runtime.get_account(self.out,cfg))
        self.assertTrue(risk['valid']);self.assertIsNotNone(risk['equity']);self.assertIsNone(risk['existing_planned_stress'])
        self.assertEqual(risk['available_new_risk'],0)

    def test_batch_protective_stop_is_atomic_and_used_by_alerts(self):
        from close_review import _fixed_exit
        from intraday_monitor import evaluate
        from trade_levels import make_levels

        pos = self.cfg['positions'][0]
        code = pos['code']
        self.cfg.update(positions=[pos], watchlist=[], alert_levels=[])
        path = Path(self.tmp.name) / 'config.json'
        path.write_text(json.dumps(self.cfg))
        client = create_app(path.parent).test_client()
        headers = {'Host': 'localhost', 'X-CSRF-Token': CSRF}
        url = '/api/trade-plan/protective-stops'
        stops = [{'code': code, 'stop_loss': 80}]
        bad = stops + [{'code': '600000', 'stop_loss': 10}]
        self.assertEqual(client.put(url, headers=headers, json={'stops': bad}).status_code, 400)
        self.assertEqual(json.loads(path.read_text())['trade_plans'], {})
        response = client.put(url, headers=headers, json={'stops': stops})
        self.assertEqual(response.status_code, 200, response.json)
        cfg = json.loads(path.read_text())
        self.assertEqual(cfg['trade_plans'][code]['stop_loss'], 80)
        self.assertNotIn('take_profit_1', cfg['trade_plans'][code])
        self.assertIsNone(make_levels(cfg, code, price=81))
        above, above_events, risk = evaluate(cfg, {('stock', code): (81,)})
        self.assertIsNone(above[code]['take_profit_2'])
        self.assertFalse(any(event['code'] == code for event in above_events))
        self.assertEqual(risk['strategy']['unknown_stops'], [])
        self.assertEqual(risk['existing_planned_stress'], pos['quantity'] + risk['settings']['fee_reserve'])
        _, events, risk = evaluate(cfg, {('stock', code): (80,)})
        self.assertTrue(any(event['code'] == code and event['kind'] == '触及止损参考' for event in events))
        self.assertEqual(risk['stop_breaches'], [code])
        review = _fixed_exit(cfg, {**pos, 'price': 80}, True, self.now)
        self.assertEqual(review['trigger'], 'stop')
        self.assertIsNone(review['take_profit_1'])

    def test_frozen_cash_change_triggers_reconcile_without_polluting_hwm(self):
        runtime.observe(self.out, self.cfg, 60000, verified=True)
        self.cfg['frozen_cash'] = 500.0
        a = runtime.observe(self.out, self.cfg, 60500, verified=True)
        self.assertTrue(a['needs_reconcile'])
        self.assertFalse(a['verified'])
        self.assertEqual(a['high_water'], 60000)

    def test_t_buyback_excluded_from_opens_today(self):
        today = str(self.now.date())
        runtime.write(self.out / 't_ledger.json', {
            'availability': {},
            'cycles': [{
                'code': '600010', 'date': today,
                'fills': [{'broker_fill_id': 'fill-t-1', 'quantity': 200, 'price': 10.5}],
            }],
        })
        self.cfg['reconciled_trades'] = [
            {'id': 'fill-t-1', 'code': '600010', 'side': 'buy', 'date': today, 'quantity': 200, 'price': 10.5},
            {'id': 'fill-t-2', 'code': '600011', 'side': 'buy', 'date': today, 'quantity': 100, 'price': 8.0, 'purpose': 't_buyback'},
        ]
        a = runtime.get_account(self.out, self.cfg, self.now)
        self.assertEqual(a['opens_today'], 0)
        self.cfg['reconciled_trades'].append(
            {'id': 'fill-v1', 'code': '600012', 'side': 'buy', 'date': today, 'quantity': 100, 'price': 12.0}
        )
        a = runtime.get_account(self.out, self.cfg, self.now)
        self.assertEqual(a['opens_today'], 1)

    def test_cashflow_naive_timestamp_and_local_duplicate_guard(self):
        runtime.observe(self.out, self.cfg, 60000, verified=True)
        today = str(self.now.date())
        self.cfg['reconciled_cashflows'] = [
            {'id': 'cf-naive', 'date': today, 'amount': 1000.0, 'executed_at': f'{today}T10:00:00'}
        ]
        a = runtime.observe(self.out, self.cfg, 61000, verified=True, reconcile=True)
        self.assertTrue(a['verified'])
        runtime.add_flow(self.out, self.cfg, {'date': today, 'amount': 2000.0})
        with self.assertRaisesRegex(ValueError, '已存在'):
            runtime.add_flow(self.out, self.cfg, {'date': today, 'amount': 2000.0})

if __name__=='__main__':unittest.main()
