"""Browser-script behavior checks for V1 valuation/entry separation (no network)."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest

ROOT = Path(__file__).parent


@unittest.skipUnless(shutil.which('node'), 'Node is required for dashboard behavior checks')
class StrategyDashboardTests(unittest.TestCase):
    def run_js(self, code):
        harness = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const nodes=new Map();
function element(id){if(!nodes.has(id))nodes.set(id,{textContent:'',innerHTML:'',className:'',dataset:{},style:{},classList:{add(){},remove(){}},addEventListener(){},close(){this.closed=true;},showModal(){this.open=true;}});return nodes.get(id);}
const context={assert,console,Intl,Date,JSON,Number,String,Math,Set,Map,Array,Error,Promise,encodeURIComponent,
 document:{querySelector(){return {content:'csrf'};},getElementById:element,addEventListener(){}},
 localStorage:{getItem(){return '[]';},setItem(){}},setTimeout(){return 1;},clearTimeout(){},setInterval(){},
 window:{addEventListener(){}},confirm(){return true;}};
vm.createContext(context);vm.runInContext(fs.readFileSync('static/dashboard.js','utf8'),context);
vm.runInContext(CODE,context);
'''.replace('CODE', json.dumps(code))
        result = subprocess.run(['node', '-e', harness], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_draft_survives_polling_focus_change_and_resets_to_current_rules(self):
        self.run_js(r'''
const form=$('strategy-settings-form'),listeners={};
form.id='strategy-settings-form';
form.addEventListener=(name,fn)=>{listeners[name]=fn;};
form.elements=Object.fromEntries(STRATEGY_FIELDS.map(key=>[key,{value:''}]));
STRATEGY={enabled:true,settings:{max_exposure_pct:55,fee_reserve:22},account:{}};
trackDraft(form,()=>renderStrategy());
renderStrategy();
form.elements.max_exposure_pct.value='40';listeners.input();
document.activeElement=form.elements.fee_reserve;
STRATEGY.settings.max_exposure_pct=51;
renderStrategy();
assert.equal(form.elements.max_exposure_pct.value,'40');
listeners.reset({preventDefault(){}});
assert.equal(form.elements.max_exposure_pct.value,51);
assert.equal(editedForms.size,0);
''')

    def test_state_and_live_quote_response_for_different_ledgers_do_not_mix(self):
        self.run_js(r'''
(async()=>{
 let events=[];
 STORE={account_revision:'a',config:{cash:800,positions:[{code:'000111'}]}};
 render=s=>{events.push(['state',s.account_revision,s.config.cash,s.config.positions[0].code]);};
 refreshStrategy=async()=>{};
 applyLiveAccountSnapshot=()=>{events.push(['monitor',STORE.account_revision]);return true;};
 renderTradeSignals=()=>{};
 api=async path=>{
  if(path==='/api/state')return {account_revision:'b',config:{cash:1200,positions:[{code:'000222'}]}};
  return {account_revision:'b',mode:'live',market_session:true,calendar_ok:true,risk:{valid:true},quote_health:{all_held_usable:true}};
 };
 await refreshMonitor();
 assert.deepEqual(events,[['state','b',1200,'000222'],['monitor','b']]);
 let releaseOld;
 api=()=>new Promise(resolve=>{releaseOld=resolve;});
 const stale=refreshMonitor();
 stateRead++;STORE={account_revision:'c',config:{}};
 releaseOld({account_revision:'b'});
 await stale;
 assert.equal(events.length,2);
})();
''')

    def test_broker_total_pnl_and_homepage_task_order(self):
        template=(ROOT/'templates/dashboard.html').read_text(encoding='utf-8')
        self.assertLess(template.index('id="equity"'),template.index('id="action-cards"'))
        self.assertLess(template.index('id="risk-tier-banner"'),template.index('id="action-cards"'))
        self.assertLess(template.index('id="action-cards"'),template.index('id="market-maxims"'))
        self.assertIn('href="/trade-reconcile#broker-sync"',template)
        self.assertIn('id="running-build"',template)
        self.run_js(r'''
let pnl;
applyHistoricalAccountSnapshot=s=>{pnl=s.risk.pnl.floating_pnl;return true;};
const broker={broker_total_pnl:24,broker_floating_pnl:11,positions:[]};
applyBrokerAccountSnapshot(broker);
assert.equal(pnl,24);
assert.ok($('floating-label').innerHTML.includes('总盈亏'));
applyBrokerAccountSnapshot({...broker,broker_total_pnl:0});
assert.equal(pnl,0);
delete broker.broker_total_pnl;
applyBrokerAccountSnapshot(broker);
assert.equal(pnl,11);
''')

    def test_unknown_fixed_stop_retains_complete_assets_and_pnl(self):
        self.run_js(r'''
renderStrategy=()=>{};riskTier=()=>{};renderPositions=()=>{};renderSizing=()=>{throw Error('must not show entry sizing');};
STORE={config:{max_additional_loss:1000}};
const ok=applyLiveAccountSnapshot({risk:{equity:75000.0,budget:1000,remaining:null,used:null,existing_planned_stress:null,available_new_risk:0,over_budget:true,strategy:{blockers:['固定止损未知']},pnl:{valid:true,daily_valid:true,floating_pnl:-1800.00,daily_pnl:800.00,floating_pct:-2,daily_pct:1.35}},quote_health:{provider_timestamps_verified:true,held_count:6},quotes:[],market_time:'2026-11-11T10:00:00+08:00'});
if(!ok)throw Error('valuation was rejected because risk metadata is unknown');
if(!$('equity').textContent.includes('75,000.00'))throw Error('complete equity disappeared');
if(!$('floating-pnl').textContent.includes('1,800.00'))throw Error('floating PnL disappeared');
if(!$('daily-pnl').textContent.includes('800.00'))throw Error('daily PnL disappeared');
if(!$('sizing-table').innerHTML.includes('暂停新增'))throw Error('new entry must remain blocked');
''')

    def test_position_pnl_rates_use_cost_and_prior_close_without_inventing_broker_returns(self):
        self.run_js(r'''
const code='002463';
const position={code,name:'沪电股份',type:'stock',quantity:100,cost:10};
STORE={config:{cash:900,positions:[position]},risk:{positions:[]}};
const quote={code,held:true,price:11};
const risk={equity:2000,pnl:{floating_pnl:100,floating_pct:10,daily_pnl:-100,daily_pct:-8.33,
 positions:{[code]:{floating_pnl:100,daily_pnl:-100,previous_close:12}}}};
renderPositions(risk,[quote],{kind:'live',label:'腾讯盘中行情估算'});
let rows=$('positions-table').innerHTML;
assert.ok(rows.includes('持仓盈亏率按报价与持仓成本估算')&&rows.includes('+10.00%'));
assert.ok(rows.includes('当日盈亏率按报价与昨收估算')&&rows.includes('-8.33%'));
assert.ok($('holdings-account').innerHTML.includes('持仓盈亏率')&&$('holdings-account').innerHTML.includes('-8.33%'));
const broker={total_assets:2000,total_market_value:1100,available_cash:900,broker_total_pnl:200,
 broker_daily_reference_pct:-1.89,positions:[{...position,screenshot_price:11,market_value:1100,
  broker_floating_pnl:101,broker_daily_pnl:-310}]};
renderPositions(risk,[quote],{kind:'broker',label:'券商截图快照',broker});
rows=$('positions-table').innerHTML;
assert.ok(rows.includes('+10.00%')&&rows.includes('券商快照未同步此股的当日盈亏率'));
assert.ok(!rows.includes('-8.33%')&&!rows.includes('-31.00%'));
assert.ok($('holdings-account').innerHTML.includes('-1.89%'));
renderPositions(null,[],{kind:'unavailable'});
assert.ok(!$('positions-table').innerHTML.includes('+10.00%'));
''')

    def test_live_positions_anchor_to_same_day_broker_snapshot_pnl(self):
        self.run_js(r'''
const pos=[
 {code:'600410',name:'华胜天成',type:'stock',quantity:200,cost:27.388},
 {code:'600641',name:'先导基电',type:'stock',quantity:100,cost:37.318},
];
const broker={
 asof:'2026-12-04T11:11:00+08:00',total_assets:43622.41,total_market_value:8933.0,available_cash:34689.41,
 broker_total_pnl:3537.17,broker_daily_reference_pnl:33.14,broker_daily_reference_pct:0.08,
 positions:[
  {code:'600410',name:'华胜天成',type:'stock',quantity:200,cost:27.388,screenshot_price:27.5,market_value:5500,available_quantity:0,broker_floating_pnl:14.14,broker_daily_pnl:14.14},
  {code:'600641',name:'先导基电',type:'stock',quantity:100,cost:37.318,screenshot_price:34.33,market_value:3433,available_quantity:0,broker_floating_pnl:-306.01,broker_daily_pnl:21.0},
 ],
};
STORE={config:{cash:34689.41,positions:pos},risk:{positions:[]},broker_snapshot:broker};
const quotes=[{code:'600410',held:true,price:27.5},{code:'600641',held:true,price:34.03}];
const risk={equity:43592.41,pnl:{floating_pnl:-324.4,floating_pct:-3.5,daily_pnl:461.0,daily_pct:5.47,
 positions:{'600410':{floating_pnl:22.4,daily_pnl:500,previous_close:25.0},'600641':{floating_pnl:-346.8,daily_pnl:-21,previous_close:34.24}}}};
renderPositions(risk,quotes,{kind:'live',asof:'2026-12-04T11:20:00+08:00',label:'腾讯盘中行情估算',broker});
const acct=$('holdings-account').innerHTML;
// 600641 dropped 0.30 * 100 = -30.00 relative to 34.33 screenshot price
assert.ok(acct.includes('总盈亏')&&acct.includes('+¥3,507.17'),acct);
assert.ok(acct.includes('当日参考盈亏')&&acct.includes('+¥3.14'),acct);
const rows=$('positions-table').innerHTML;
assert.ok(rows.includes('+¥14.14')&&!rows.includes('+¥500.00'),rows);
assert.ok(rows.includes('¥-336.01')&&rows.includes('¥-9.00'),rows);
''')

    def test_scan_refreshes_results_even_when_started_from_an_idle_page(self):
        self.run_js(r'''
STORE={job:{running:false},meta:{mode:'live'},top:[],candidates:[]};
const calls=[];
api=async(path)=>{
 calls.push(path);
 if(path==='/api/scan')return {job:{running:true}};
 return {running:false,returncode:0,message:'已生成新报告'};
};
refresh=async()=>{calls.push('refresh');return true;};
(async()=>{
 await scan('live');
 while(scanPolling)await Promise.resolve();
 if(calls.join()!=='/api/scan,/api/job,refresh')throw Error('scan did not poll and refresh');
 if($('live-scan').disabled)throw Error('scan button not restored');
 if(!$('job-message').textContent.includes('已生成新报告'))throw Error('completion not shown');
})();
''')

    def test_recommendations_show_strategy_evidence_and_clear_unavailable_quotes(self):
        self.run_js(r'''
const sourceTime='2026-11-26T10:04:02+08:00';
const entry={code:'600150',name:'中国船舶',source_timestamp:sourceTime,price:34.71,pct:2.15,amount:241000000,
 price_kind:'live',tradeable:true,ask_price:34.72,upper_limit:37.38,reason:'盘中表现较强'};
const active={status:'ready',tone:'good',asof:sourceTime,principle:'以量价和流动性确认',
 headline:'盘中候选已更新',action:'先核对分时承接',metrics:[{label:'筛选数量',value:'1 只'}],criteria:['使用当天行情'],
 candidates:[{...entry,code:'600148',ask_price:0},{...entry,code:'600149',ask_price:37.38},entry]};
const result={strategies:{
 short:active,
 mid:{status:'watch',tone:'watch',asof:sourceTime,principle:'盈利与估值',
 candidates:[
  {...entry,name:'昨日收盘候选',price_kind:'close',source_timestamp:'2026-11-25',tradeable:false},
  {...entry,name:'盘中研究候选',tradeable:false,ask_price:0},
 ]},
 portfolio:{status:'watch',tone:'watch',principle:'组合风险优先',candidates:[]},
 leader:{status:'watch',tone:'risk',principle:'观察接力情绪',headline:'接力环境偏弱',
 metrics:[{label:'炸板率',value:null}],candidates:[]},
},excluded:['600199'],poll_seconds:3};
const tabs=['short','mid','portfolio','leader'].map(strategy=>{
 const events={}, attrs={};
 return {dataset:{strategy},id:'recommend-tab-'+strategy,events,attrs,
  addEventListener(name,handler){events[name]=handler;},setAttribute(name,value){attrs[name]=value;},
  focus(){document.activeElement=this;}};
});
document.querySelectorAll=()=>tabs;
$('recommend-panel').setAttribute=(name,value)=>{$('recommend-panel')[name]=value;};
initRecommendationTabs();
DAILY=result;
renderDailyObserve();
const card=$('daily-list').innerHTML;
for(const value of ['中国船舶','600150','最新价','34.710','+2.15%','卖一','34.72 元','2.41 亿元','10:04:02','加入自选','K 线与分析','盘中表现较强']){
 assert.ok(card.includes(value),`missing live card detail: ${value}`);
}
for(const value of ['600148','600149','收盘','日线研究候选']){
 assert.ok(!card.includes(value),`live card exposed a non-live candidate: ${value}`);
}
assert.equal($('nav-count-daily').textContent,1);
assert.ok($('daily-pill').textContent.includes('10:04:02'));
assert.ok($('daily-excludes').textContent.includes('600199'));
assert.ok($('recommend-action').textContent.includes('先核对分时承接'));
assert.ok($('recommend-criteria-list').innerHTML.includes('使用当天行情'));
DAILY={strategies:{short:{...active,status:'watch',headline:'大盘待核验',action:'暂停新增',
 candidates:active.candidates.map(row=>({...row,tradeable:false}))}}};
renderDailyObserve();
const observed=$('daily-list').innerHTML;
assert.ok(observed.includes('600150')&&observed.includes('仅观察'));
assert.ok(!observed.includes('600148')&&!observed.includes('600149'));
assert.ok($('recommend-action').textContent.includes('暂停新增'));
DAILY=result;
tabs[1].events.click();
assert.equal(tabs[1].attrs['aria-selected'],'true');
assert.equal($('recommend-panel')['aria-labelledby'],'recommend-tab-mid');
assert.ok($('daily-list').innerHTML.includes('盘中研究候选'));
assert.ok($('daily-list').innerHTML.includes('最新价'));
assert.ok($('daily-list').innerHTML.includes('10:04:02'));
assert.ok(!$('daily-list').innerHTML.includes('昨日收盘候选'));
assert.ok(!$('daily-list').innerHTML.includes('卖一'));
tabs[1].events.keydown({key:'ArrowRight',preventDefault(){}});
assert.equal(document.activeElement,tabs[2]);
assert.ok($('recommend-principle').textContent.includes('组合风险优先'));
assert.equal($('nav-count-daily').textContent,0);
tabs[2].events.keydown({key:'End',preventDefault(){}});
assert.ok($('recommend-metrics').innerHTML.includes('待核验'));
assert.equal($('recommend-context').dataset.tone,'risk');
tabs[3].events.keydown({key:'Home',preventDefault(){}});
const poll=[];
setTimeout=(_,delay)=>poll.push(delay);
api=async(path)=>{assert.equal(path,'/api/stock-recommendations');return result;};
(async()=>{
 await refreshDailyObserve();
 assert.ok($('daily-list').innerHTML.includes('600150'));
 api=async()=>{throw Error('network failed');};
 await refreshDailyObserve();
 assert.equal($('daily-list').innerHTML,'');
 assert.ok($('daily-warning').textContent.includes('更新失败'));
 assert.deepEqual(poll,[3000,10000]);
})();
''')

    def test_v1_screen_exposes_entry_levels_only_for_executable_rows(self):
        self.run_js(r'''
const live={code:'600150',name:'中国船舶',close:34.71,pct:2.15,trigger_price:34.72,entry_price:35,
 stop_loss:34,take_profit_1:37,take_profit_2:38,entry_status:'已核验',max_buy_shares:100,can_buy_now:true,
 expires_at:new Date(Date.now()+5000).toISOString()};
const waiting={...live,code:'600900',name:'长江电力',entry_status:'待人工核对',entry_reason:'尚未保存固定计划',can_buy_now:false};
v1Screen={asof:'2026-11-18',universe_count:6000,scanned_count:150,eligible_count:2,coverage_complete:false,
 message:'仅覆盖已复核样本',rows:[live,waiting]};
renderRanking();
const main=$('ranking-table').innerHTML,pending=$('v1-pending-table').innerHTML;
for(const amount of ['中国船舶','34.720','35.000','34.000','37.000','38.000','100 股/份']){
 if(!main.includes(amount))throw Error('executable row missing '+amount);
}
if(main.includes('长江电力')||pending.includes('100 股/份')||pending.includes('35.000'))throw Error('pending row shows executable guidance');
if(!pending.includes('长江电力')||!pending.includes('尚未保存固定计划'))throw Error('missing pending reason');
if($('v1-screen-message').textContent!=='仅覆盖已复核样本')throw Error('scan coverage status is hidden');
live.expires_at=new Date(Date.now()-5000).toISOString();renderRanking();
if($('ranking-table').innerHTML||!$('v1-pending-table').innerHTML.includes('报价已过期'))throw Error('expired quote still executable');
scanStarting=true;renderRanking();
if($('ranking-table').innerHTML||!$('v1-pending-panel').hidden)throw Error('rendered previous results during a scan');
''')

    def test_budget_resume_is_explicit_and_only_shown_for_latched_accounts(self):
        self.run_js(r'''
const fields={};for(const key of STRATEGY_FIELDS)fields[key]={value:''};
$('strategy-settings-form').elements=fields;
renderStrategy({enabled:true,account:{budget_exhausted:false}},{});
if(!$('strategy-resume-controls').hidden)throw Error('resume shown without budget latch');
renderStrategy({enabled:true,account:{budget_exhausted:true}},{});
if($('strategy-resume-controls').hidden)throw Error('resume hidden for latched account');
let requested=false;api=async(path,method,body)=>{if(path!=='/api/strategy/resume'||method!=='POST'||body.acknowledged!==true)throw Error('incorrect explicit resume request');requested=true;return {message:'review accepted'};};refresh=async()=>{};
resumeStrategy().then(()=>{if(!requested)throw Error('resume request missing');if($('strategy-resume').disabled)throw Error('button left disabled');});
''')

    def test_new_entry_requires_server_prepared_plan(self):
        self.run_js(r'''
const values={code:'600001',prepared_id:'',sector:'制造',legacy_exit_only:false,entry_price:'20',stop_loss:'19',take_profit_1:'22',take_profit_2:'23'};
const elements=new Proxy({}, {get:(target,key)=>({value:values[key]??'',checked:key==='legacy_exit_only'?false:true})});
let calls=0;api=async()=>{calls++;};
saveTradePlan({preventDefault(){},target:{elements}}).then(()=>{if(calls)throw Error('unprepared new plan reached save endpoint');if(!$('toast').className.includes('error'))throw Error('missing explicit error');});
''')

    def test_old_position_plan_does_not_invent_execution_history(self):
        self.run_js(r'''
const fields={};for(const key of ['code','prepared_id','entry_price','stop_loss','take_profit_1','take_profit_2','signal_date','trigger_price','resistance_price','buy_date','actual_entry','initial_quantity','tp1_sold_quantity','sector','legacy_exit_only','fundamentals_ok','event_clear','corporate_action_clear','resistance_clear'])fields[key]={value:'',checked:false};
$('plan-form').elements=fields;$('plan-form').reset=()=>{};
STORE={config:{positions:[{code:'300274',name:'旧仓',quantity:100,cost:97.22}],trade_plans:{}},watchlist:[]};
editTradePlan('300274');
if(!fields.legacy_exit_only.checked)throw Error('legacy position must default to exit-only');
for(const key of ['buy_date','actual_entry','initial_quantity','stop_loss'])if(fields[key].value!=='')throw Error('invented legacy history/stop '+key);
''')

    def test_zero_quantity_position_cannot_be_saved_as_exit_only(self):
        self.run_js(r'''
const fields={};for(const key of ['code','prepared_id','entry_price','stop_loss','take_profit_1','take_profit_2','signal_date','trigger_price','resistance_price','buy_date','actual_entry','initial_quantity','tp1_sold_quantity','sector','legacy_exit_only','fundamentals_ok','event_clear','corporate_action_clear','resistance_clear'])fields[key]={value:'',checked:false};
$('plan-form').elements=fields;$('plan-form').reset=()=>{};
STORE={config:{positions:[{code:'159929',name:'ETF旧记录',quantity:0}],trade_plans:{'159929':{legacy_exit_only:true}}},watchlist:[{code:'159929',name:'医药ETF'}]};
editTradePlan('159929');
if(fields.legacy_exit_only.checked||!fields.legacy_exit_only.disabled)throw Error('zero position incorrectly treated as legacy holding');
if(!fields.signal_date.required)throw Error('zero position bypassed V1 new-entry requirements');
''')

    def test_prepare_populates_all_server_fixed_prices(self):
        self.run_js(r'''
const fields={};for(const key of ['code','prepared_id','entry_price','stop_loss','take_profit_1','take_profit_2','signal_date','trigger_price','legacy_exit_only'])fields[key]={value:key==='code'?'600001':'',checked:false};
$('plan-form').elements=fields;
api=async()=>({ok:true,prepared_id:'server-proof',setup:{signal_date:'2026-11-10',valid_on:'2026-11-11',levels:{trigger_price:20,entry_price:20.2,stop_loss:19,take_profit_1:22.6,take_profit_2:23.8}}});
prepareTradePlan().then(()=>{for(const [key,value] of Object.entries({prepared_id:'server-proof',signal_date:'2026-11-10',trigger_price:20,entry_price:20.2,stop_loss:19,take_profit_1:22.6,take_profit_2:23.8}))if(fields[key].value!==value)throw Error('missing server value '+key);});
''')

    def test_v2_dynamic_settings_render_and_submit(self):
        self.run_js(r'''
const f2=$('strategy-v2-form'),listeners={};
f2.id='strategy-v2-form';
f2.addEventListener=(name,fn)=>{listeners[name]=fn;};
f2.elements={};
for(const k of [...V2_SEL_FIELDS,...V2_NUM_FIELDS])f2.elements[k]={value:''};
for(const k of V2_BOOL_FIELDS)f2.elements[k]={checked:false};
trackDraft(f2,()=>renderStrategy());
STRATEGY={
 enabled:true,
 settings:{max_exposure_pct:60,max_position_pct:15,max_sector_pct:30,max_positions:4,fee_reserve:20,per_trade_risk:150,account_risk_budget:1000,pause_drawdown:500,reduce_drawdown:800},
 v2_settings:{sizing_mode:'percent',per_trade_risk_pct:0.5,loss_budget_pct:4.0,pause_drawdown_pct:2.0,reduce_drawdown_pct:3.2,max_per_trade_risk_yuan:null,vol_target_pct:15,breakeven_r:1.2,min_close_position:0.6,pullback_mode:'vcp',trailing_mode:'ema10',correlation_action:'halve',cppi_drawdown:true,regime_sizing:true,correlation_guard:true,progressive_exposure:true,dynamic_fee_reserve:true,adaptive_stop_cap:true,require_positive_rs:true,rank_by_strength:true,t_adaptive_atr:true,t_strong_trend_guard:true},
 account:{},
};
// Off-market (no live equity yet): still shows percent mode rather than fixed yuan
renderStrategy(STRATEGY,{settings:{sizing_mode:'fixed_yuan',per_trade_risk:150,account_risk_budget:1000}});
assert.ok($('strategy-rules').innerHTML.includes('V2 净值百分比'));
assert.ok($('strategy-rules').innerHTML.includes('0.5% 净值'));
assert.equal(f2.elements.sizing_mode.value,'percent');
assert.equal(f2.elements.cppi_drawdown.checked,true);

// Live equity available: displays converted yuan amounts alongside percentages
renderStrategy(STRATEGY,{
 equity:100000,
 settings:{sizing_mode:'percent',per_trade_risk:500,per_trade_risk_pct:0.5,account_risk_budget:4000,loss_budget_pct:4,pause_drawdown:2000,pause_drawdown_pct:2,reduce_drawdown:3200,reduce_drawdown_pct:3.2,max_exposure_pct:60,max_position_pct:15,max_sector_pct:30,max_positions:4,fee_reserve:20},
 strategy:{sizing_mode:'percent',blockers:[]},
});
assert.ok($('strategy-rules').innerHTML.includes('0.5%（¥500.00）'));
assert.ok($('strategy-v2-preview').textContent.includes('100,000.00'));

// Draft tracking survives polling and submits PUT /api/strategy/v2-settings
f2.elements.per_trade_risk_pct.value='0.8';
listeners.input();
assert.ok($('strategy-v2-draft-status').textContent.includes('尚未保存'));
let submitted=null;
api=async(path,method,body)=>{submitted={path,method,body};return {ok:true,message:'ok'};};
refresh=async()=>{};
(async()=>{
 await saveStrategyV2Settings({preventDefault(){},target:f2});
 assert.equal(submitted.path,'/api/strategy/v2-settings');
 assert.equal(submitted.method,'PUT');
 assert.equal(submitted.body.per_trade_risk_pct,0.8);
 assert.equal(submitted.body.cppi_drawdown,true);
 assert.equal($('strategy-v2-draft-status').textContent,'');
})();
''')


if __name__ == '__main__':
    unittest.main()
