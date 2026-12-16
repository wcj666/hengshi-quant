'use strict';
let csrf = document.querySelector('meta[name="csrf-token"]').content;
let sessionRefresh=null;
const $=id=>document.getElementById(id);
let monitorBusy=false;
let stateRead=0, strategyRead=0;
let currentSection='overview';
const editedForms=new Set();
function showDraftStatus(){
 const node=$('strategy-draft-status');
 if(node)node.textContent=editedForms.has('strategy-settings-form')?'有尚未保存的修改':'';
 const v2node=$('strategy-v2-draft-status');
 if(v2node)v2node.textContent=editedForms.has('strategy-v2-form')?'有尚未保存的修改':'';
}
function trackDraft(form,restore){
 form.addEventListener('input',()=>{editedForms.add(form.id);showDraftStatus();});
 form.addEventListener('reset',e=>{
  e.preventDefault();
  editedForms.delete(form.id);
  restore();
  showDraftStatus();
 });
}
function savedForm(form){
 editedForms.delete(form.id);
 showDraftStatus();
}
function visibleSection(...sections){
 return !document.hidden&&sections.includes(currentSection);
}
let STORE=null, editCode=null, busy=false;
let scanJob=null, scanStarting=false, scanPolling=false;
let v1Screen=null, v1ScreenRequest=null, v1ScreenExpiry=null;
let EXIT_SUGGESTIONS={},planSuggestionSerial=0;
let DAILY=null, STRATEGY=null;
let dailyRead=0, dailyPollTimer=null, dailyStrategy='short', dailyFilter='all';
let afterCloseRequest=null;
let T_OBSERVE=null,tObserveBusy=false,tWriteBusy=false;
let SECTOR_FLOW=null,LIVE_HOLDING_SECTOR_FLOWS=null,sectorFlowBusy=false,sectorFlowAlertSynced=false;
let popupQueue=[],popupActive=null,signalSeen=new Set();
try{signalSeen=new Set(JSON.parse(localStorage.getItem('henga_signal_seen_v33')||'[]'));}catch{}
const format=(v,n=2)=>v===null||v===undefined||v===''?'—':Number(v).toLocaleString('zh-CN',{minimumFractionDigits:n,maximumFractionDigits:n});
const money=v=>v===null||v===undefined?'—':'¥'+format(v,2);
const escapeHtml=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const val=v=>v===null||v===undefined?'—':escapeHtml(String(v));
const pct=v=>v===null||v===undefined?'—':format(v,2)+'%';
const chg=v=>{let x=Number(v);return v===null||v===undefined?'':(x>0?'up':x<0?'down':'');};
const positive=v=>Number(v)>=0?'up':'down';
const signedClass=v=>v===null||v===undefined||v===''?'':(Number(v)>0?'pnl-gain':Number(v)<0?'pnl-loss':'pct-flat');
const signedPctText=v=>v===null||v===undefined?'—':`<span class="${signedClass(v)}">${Number(v)>0?'+':''}${format(v,2)}%</span>`;
const signedMoneyText=v=>v===null||v===undefined?'—':`<span class="${signedClass(v)}">${Number(v)>0?'+':''}${money(v)}</span>`;
const signedYiText=v=>v===null||v===undefined?'—':`<span class="${signedClass(v)}">${Number(v)>0?'+':''}${format(v,2)}亿</span>`;
const signedDeltaYiText=v=>v===null||v===undefined?'<span class="muted">—</span>':`<span class="${signedClass(v)}">${Number(v)>0?'+':''}${format(v,2)}亿</span>`;
const signedPriceText=(price,signal,digits=3)=>price===null||price===undefined?'—':`<span class="${signedClass(signal)}">${format(price,digits)}</span>`;
function riskTier(r){
 const node=$('risk-tier-banner');if(!node)return;
 const x=r?.alert_level; const key=x?.level||'unavailable';
 node.className='risk-tier-banner tier-'+key;
 node.textContent=x?`三级账户回撤提醒：${x.label} · 回撤已用 ${x.used_pct??'—'}%`:'三级风险预警：等待完整有效持仓行情';
}
async function showTrades(){
 const d=await api('/api/trades');const rows=(d.rows||[]).map(x=>tr([escapeHtml(x.date),escapeHtml(x.code),x.side==='buy'?'<span class="pnl-gain">买入</span>':'<span class="pnl-loss">卖出</span>',format(x.quantity,0),format(x.price,3),money(x.fee),money(x.net_cash_change),escapeHtml(x.note||'—')]));
 $('trades-table').innerHTML=rows.length?table(['日期','代码','方向','数量','成交价','费用','现金变化（仅日志）','备注'],rows):'<p class="tip">暂无人工登记的真实成交；不会自动推测以前的交易。</p>';
}
function curveSvg(rows){
 if(!rows.length)return '<p class="tip">暂无连续净值记录；软件只会从启用本功能后开始积累有效公开行情快照。</p>';
 if(rows.length===1)return `<div class="curve-single">${escapeHtml(rows[0].day_cn)} · 估算净值 ${money(rows[0].equity_estimate)}</div>`;
 const W=880,H=240,L=68,R=20,T=22,B=38;
 const values=rows.map(x=>Number(x.equity_estimate));let lo=Math.min(...values),hi=Math.max(...values);if(lo===hi){lo-=1;hi+=1;}const pad=(hi-lo)*.12;lo-=pad;hi+=pad;
 const x=i=>L+i*(W-L-R)/(rows.length-1),y=v=>H-B-(v-lo)/(hi-lo)*(H-T-B);
 const ticks=[lo,(lo+hi)/2,hi].map(v=>`<line x1="${L}" y1="${y(v).toFixed(1)}" x2="${W-R}" y2="${y(v).toFixed(1)}" stroke="#e2e8ef"/><text x="${L-7}" y="${y(v)+4}" fill="#8395a7" font-size="10" text-anchor="end">${format(v,0)}</text>`).join('');
 // Break visual lines when manual portfolio settings changed: otherwise jump misleads.
 let segments=[],part=[];
 rows.forEach((r,i)=>{if(i&&r.config_hash!==rows[i-1].config_hash){if(part.length)segments.push(part);part=[];}part.push(`${x(i).toFixed(1)},${y(values[i]).toFixed(1)}`)});if(part.length)segments.push(part);
 const paths=segments.map(a=>`<polyline fill="none" stroke="#c44c55" stroke-width="2.5" points="${a.join(' ')}"/>`).join('');
 return `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="升级后已记录的估算资产曲线，账户配置发生变化时断开">${ticks}${paths}<text x="${L}" y="${H-9}" font-size="11" fill="#7a8b99">${escapeHtml(rows[0].day_cn)}</text><text x="${W-R}" y="${H-9}" text-anchor="end" font-size="11" fill="#7a8b99">${escapeHtml(rows.at(-1).day_cn)}</text></svg>`;
}
async function refreshCurve(){try{const d=await api('/api/equity-curve');$('equity-curve-chart').innerHTML=curveSvg(d.rows||[]);$('curve-source').textContent=d.source||'';}catch(e){$('curve-source').textContent='历史净值记录加载失败：'+e.message;}}
async function simulateReduction(e){e.preventDefault();const f=e.target;
 $('reduction-result').textContent='正在读取本轮有效持仓行情…';
 try{const d=await api('/api/reduction','POST',{code:f.elements['code'].value,quantity:Number(f.elements['quantity'].value)});
  $('reduction-result').innerHTML=`<strong>仅模拟：${escapeHtml(d.name)} 卖出 ${format(d.quantity,0)}，参考价格 ${format(d.price,3)}</strong><p>假设卖出所得 ${money(d.sale_proceeds)}；计划止损压力 ${money(d.planned_stress_before)} → ${money(d.planned_stress_after)}（减少 ${money(d.stress_reduction)}）</p><p>模拟后可分配新交易风险：${money(d.available_new_risk_after)}；净值仍约 ${money(d.equity_after)}（忽略费用）</p><small>${escapeHtml(d.note)}</small>`;
 }catch(err){$('reduction-result').textContent='当前不能模拟：'+err.message;}}
async function saveManualTrade(e){e.preventDefault();const f=e.target;const data={};for(const k of ['date','code','side','quantity','price','fee','note'])data[k]=f.elements[k].value;
 if(!confirm('确认这是一笔已经真实发生的成交？保存记录不会自动修改持仓和现金。'))return;
 try{const r=await api('/api/trades','POST',data);showToast(r.message);await showTrades();f.elements['note'].value='';}catch(err){showToast('保存失败：'+err.message,true);}}
function renderSignalReview(v){const node=$('signal-review');if(!node)return;
 if(!v){node.textContent='缠论与MACD交叉证据待核验。';return;}
 const checks=(v.checks||[]).map(x=>`<li>${escapeHtml(x)}</li>`).join('');
 node.innerHTML=`<div class="signal-review-top"><strong>${escapeHtml(v.decision||'继续观察')}</strong><span>${v.verified?'本级别证据一致':'等待进一步确认'}</span></div><ul>${checks}</ul><small>${escapeHtml(v.note||'不是自动买卖指令')}</small>`;}
function showPnl(p, sourceNote){
  if($('floating-label'))$('floating-label').innerHTML='浮动盈亏 <small>按持仓成本估算</small>';
  const f=$('floating-pnl'), d=$('daily-pnl');
  const apply=(element,amount)=>{element.textContent=amount===null||amount===undefined?'—':`${amount>0?'+':''}${money(amount)}`;element.className=amount===null||amount===undefined?'':amount>0?'pnl-gain':amount<0?'pnl-loss':'pct-flat';};
  apply(f,p?.floating_pnl);apply(d,p?.daily_pnl);
  $('floating-sub').textContent=p?.valid?`持仓成本收益率 ${pct(p.floating_pct)} · ${sourceNote}`:'行情或成本缺失，暂不计算';
  $('daily-sub').textContent=p?.daily_valid?`昨收比 ${p.daily_pct>0?'+':''}${pct(p.daily_pct)} · ${sourceNote}`:(p?.note||'缺少完整昨收报价，不计算');
}

const showToast=(message,error=false)=>{const t=$('toast');t.textContent=message;t.className='toast'+(error?' error':'');clearTimeout(t._timer);t._timer=setTimeout(()=>t.classList.add('hidden'),4300);};
async function renewSession(){
 if(!sessionRefresh)sessionRefresh=(async()=>{
  const r=await fetch('/api/session',{credentials:'same-origin',cache:'no-store'});
  const d=await r.json();
  if(!r.ok||typeof d.csrf_token!=='string'||!d.csrf_token)throw Error('安全会话恢复失败，请刷新页面后重试');
  csrf=d.csrf_token;
 })().finally(()=>{sessionRefresh=null;});
 return sessionRefresh;
}
async function api(path,method='GET',obj){
 for(let attempt=0;attempt<2;attempt++){
  const sentToken=csrf,o={method,credentials:'same-origin',headers:{'X-CSRF-Token':sentToken}};
  if(obj!==undefined){o.headers['Content-Type']='application/json';o.body=JSON.stringify(obj);}
  const r=await fetch(path,o);let data;try{data=await r.json()}catch{throw Error('服务器没有返回有效JSON');}
  // This explicit response is issued before the handler: nothing was saved or
  // launched. Retry it once; never retry ambiguous network/HTTP failures.
  if(attempt===0&&r.status===403&&data.code==='csrf_expired'){
   if(csrf===sentToken)await renewSession();
   continue;
  }
  if(!r.ok||data.error)throw Error(data.error||`HTTP ${r.status}`);
  return data;
 }
}
let _lastInboxCheckAt=0,_lastInboxCount=0;
async function refreshBrokerSyncNudge(state){
 const box=$('broker-sync-nudge');
 if(!box)return;
 const broker=state?.config?.broker_snapshot||{};
 const msgs=[];
 if(broker.asof){
  const t=Date.parse(String(broker.asof));
  if(Number.isFinite(t)){
   const days=Math.floor((Date.now()-t)/86400000);
   if(days>=1)msgs.push(`券商持仓台账已滞后 ${days} 天（上次 ${String(broker.asof).slice(0,16).replace('T',' ')}），建议同步最新持仓截图`);
  }
 }
 if(Date.now()-_lastInboxCheckAt>60000){
  _lastInboxCheckAt=Date.now();
  try{
   const inbox=await api('/api/broker-snapshot/inbox');
   _lastInboxCount=Array.isArray(inbox?.items)?inbox.items.length:0;
  }catch{_lastInboxCount=0;}
 }
 if(_lastInboxCount>0){
  msgs.unshift(`收件箱有 ${_lastInboxCount} 张待同步的券商持仓截图`);
 }
 if(msgs.length){
  box.innerHTML=`⚠ ${escapeHtml(msgs.join('；'))}。<a class="btn small ghost" style="margin-left:10px" href="/trade-reconcile#broker-sync">前往一键同步 →</a>`;
  box.hidden=false;
 }else{
  box.hidden=true;
 }
}
async function refresh(){
 const request=++stateRead;
 try{
  const s=await api('/api/state');
  if(request!==stateRead)return false;
  if(s.account_revision!==STORE?.account_revision){
   STRATEGY=null;
   v1Screen=null;
   strategyRead++;
  }
  STORE=s;
  render(s);
  void refreshBrokerSyncNudge(s);
  if(visibleSection('overview','risk','settings'))void refreshStrategy();
  if(!document.hidden)void refreshMonitor();
  if(visibleSection('scanner'))await refreshV1Screen();
  if(visibleSection('after-close-picks'))void refreshAfterClosePicks();
  if(visibleSection('premarket'))void refreshMarketContext();
  if(visibleSection('signals-t'))void refreshTObserve();
  return true;
 }catch(e){if(request===stateRead)showToast('读取失败：'+e.message,true);return false;}
}
function table(headers, rows){if(!rows.length)return '<div class="empty">暂无数据。请先运行演示扫描或联网扫描。</div>';return `<table><thead><tr>${headers.map(h=>`<th>${escapeHtml(h)}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table>`;}
function tr(cells){return '<tr>'+cells.map(c=>`<td>${c}</td>`).join('')+'</tr>';}
function pill(t,cls='muted'){return `<span class="pill ${cls}">${escapeHtml(t)}</span>`;}

const STRATEGY_FIELDS=['max_exposure_pct','max_position_pct','max_sector_pct','max_positions','fee_reserve','per_trade_risk','account_risk_budget'];
const V2_NUM_FIELDS=['per_trade_risk_pct','loss_budget_pct','pause_drawdown_pct','reduce_drawdown_pct','max_per_trade_risk_yuan','vol_target_pct','breakeven_r','min_close_position','max_pair_correlation','trailing_atr_mult'];
const V2_SEL_FIELDS=['sizing_mode','pullback_mode','trailing_mode','correlation_action'];
const V2_BOOL_FIELDS=['cppi_drawdown','regime_sizing','correlation_guard','progressive_exposure','dynamic_fee_reserve','adaptive_stop_cap','require_positive_rs','rank_by_strength','t_adaptive_atr','t_strong_trend_guard'];
const noteText=x=>typeof x==='string'?x:(x?.reason||x?.message||x?.label||JSON.stringify(x));
function renderStrategy(data=STRATEGY,risk=STORE?.risk){
 if(!$('strategy-panel'))return;
 const d=data||{},v=risk?.strategy||d.risk||{},prefs=risk?.settings||d.settings||{};
 const v2=d.v2_settings||{};
 const isPct=v2.sizing_mode==='percent'||v.sizing_mode==='percent'||prefs.sizing_mode==='percent';
 const dynSrc=prefs.sizing_mode==='percent'?prefs:(d.effective_settings?.sizing_mode==='percent'?d.effective_settings:(d.dynamic_preview?.sizing_mode==='percent'?d.dynamic_preview:null));
 const dynResolved=Boolean(dynSrc);
 const enabled=d.enabled??v.enabled??false,account=v.account||d.account||{};
 let blockers=[...new Set([...(d.blockers||[]),...(v.blockers||[])].map(noteText))];
 const legacyMissing=d.legacy_positions||[];
 if(legacyMissing.length){
  blockers=blockers.filter(x=>!x.includes('待补：')&&!/已有持仓.*(缺少固定止损|待补固定止损|缺少行业分类|待补行业分类)/.test(x));
  for(const [key,label] of [['固定退出价','固定风控退出计划待补'],['行业分类','行业分类待补']]){
   const names=legacyMissing.filter(p=>(p.missing||[]).includes(key)).map(p=>p.name||p.code);
   if(names.length)blockers.unshift(label+'：'+names.join('、'));
  }
 }
 if(blockers.some(x=>x.includes('现有持仓超过')))blockers=blockers.filter(x=>!x.includes('已达同时持仓数量上限'));
 const ruleAmt=(amount,percent)=>isPct
  ? dynResolved?`${dynSrc[percent]}%（${money(dynSrc[amount])}）`:v2[percent]==null?'—':`${v2[percent]}% 净值`
  :money(prefs[amount]);
 const riskStr=ruleAmt('per_trade_risk','per_trade_risk_pct');
 const budgetStr=ruleAmt('account_risk_budget','loss_budget_pct');
 const pauseStr=ruleAmt('pause_drawdown','pause_drawdown_pct');
 const reduceStr=ruleAmt('reduce_drawdown','reduce_drawdown_pct');
 const feeStr=v2.dynamic_fee_reserve?'动态费率估算':money(prefs.fee_reserve);
 const labels=[['定仓模式',isPct?'V2 净值百分比':'V1 固定金额'],['总权益仓位',pct(prefs.max_exposure_pct)],['单一证券',pct(prefs.max_position_pct)],['同一行业',pct(prefs.max_sector_pct)],['持仓数量',prefs.max_positions==null?'—':prefs.max_positions+'只'],['单笔总风险',riskStr],['费用滑点预留',feeStr],['账户预算',budgetStr],['回撤暂停新增',pauseStr],['回撤减风险复核',reduceStr]];
 const reg=account.market_regime;
 if(reg?.regime&&reg.regime!=='unknown'){
  const capTxt=reg.exposure_cap_pct!=null?`仓位${reg.exposure_cap_pct}%`:'仓位缩减';
  const rMap={strong_bull:`强多头（标准上限${reg.exposure_cap_pct!=null?reg.exposure_cap_pct+'%':''}）`,weak_rebound:`弱反弹（${capTxt}/风险60%）`,bear_defensive:'空头防守（禁新开）'};
  labels.push(['市场环境',rMap[reg.regime]||reg.label||'—']);
 }
 const vt=account.vol_target;
 if(vt?.enabled&&vt.realized_annual_vol_pct!=null){
  labels.push(['波动率目标',`${vt.realized_annual_vol_pct}% → ${Math.round((vt.vol_multiplier??1)*100)}%`]);
 }
 const mb=account.market_breadth;
 if(mb?.valid){
  labels.push(['市场宽度',`${format(mb.breadth_pct,1)}%${mb.stale_for_benchmark?'（待更新）':''}`]);
 }
 $('strategy-rules').innerHTML=labels.map(([name,value])=>`<div><span>${name}</span><strong>${value}</strong></div>`).join('');
 $('strategy-status').textContent=!enabled?'策略未启用':blockers.length?(isPct?'V2动态 · 暂停新增':'暂停新增 · 旧仓过渡'):(isPct?'V2 动态百分比已启用':'V1已启用 · 待逐笔核验');
 $('strategy-status').className='pill '+(blockers.length?'danger':'muted');
 const initialized=account.initialized===true,verified=account.verified===true;
 $('strategy-resume-controls').hidden=account.budget_exhausted!==true;
 const verTag=isPct?'V2 账户':'V1账户';
 $('strategy-account').textContent=account.example_unconfirmed?`当前为示例台账。填写实际持仓和现金后，在「外部资金流水与对账」确认 ${verTag} 起点。`:!initialized?`${verTag}待初始化：核对持仓、现金与资金流水，再用完整行情建立起点。`:`${verTag} ${verified&&!account.needs_reconcile?'已核对':'待核对'} · 调流后净值 ${money(account.adjusted_equity)} · 历史高点 ${money(account.high_water??account.high_water_mark)} · 回撤 ${money(account.drawdown)} · 起点后外部净流入 ${money(account.net_external_flow)}${account.pause_until?' · 暂停至 '+account.pause_until:''}。对账、入金及版本升级均不重置高点。`;
 const b=$('strategy-blockers');b.className='signal-note'+(blockers.length?' blocked':'');b.innerHTML=blockers.length?'<strong>当前新增阻断原因</strong><ul>'+blockers.map(x=>`<li>${escapeHtml(x)}</li>`).join('')+'</ul>':'账户规则暂无阻断；仍须通过完整日线形态、有效次日计划、时段及券商报价核验。';
 const fees=(risk?.positions||[]).reduce((sum,p)=>sum+Number(p.future_fee_reserve||0),0);
 $('strategy-exposure').innerHTML=[['当前权益仓位',pct(v.exposure_pct)],['当前持仓',v.position_count==null?'—':v.position_count+'只'],['已有仓未来费用预留',fees?money(fees):'待固定计划'],['可新增风险',money(risk?.available_new_risk)]].map(([k,x])=>`<div><span>${k}</span><strong>${x}</strong></div>`).join('');
 const legacy=d.legacy_positions||[];
 const transition=(v.transition||[]).map(noteText);
 $('strategy-legacy').innerHTML=(transition.length?'<p class="tip">'+transition.map(escapeHtml).join('；')+'</p>':'')+(legacy.length?table(['旧仓','代码','行业','待完成事项'],legacy.map(x=>tr([escapeHtml(x.name||x.code),escapeHtml(x.code),escapeHtml(x.sector||'待补'),escapeHtml((x.reasons||x.blockers||x.missing||[x.reason||'核验固定退出计划及实际持有记录']).map(noteText).join('；'))]))):'<p class="tip">暂无旧仓过渡清单；以当前后端核验为准。</p>');
 const sectors=Object.entries(v.sector_exposure||{});$('strategy-sectors').innerHTML=sectors.length?table(['行业','市值','占净值','上限'],sectors.map(([name,x])=>tr([escapeHtml(name),money(x.value??x.market_value),pct(x.pct),pct(prefs.max_sector_pct)]))):'<p class="tip">行业数据待补；不能按零敞口放行新增。</p>';
 $('strategy-flows').innerHTML=(d.flows||[]).length?table(['日期','外部净流入','备注'],d.flows.map(x=>tr([escapeHtml(x.date),signedMoneyText(x.amount),escapeHtml(x.note||'—')]))):'<p class="tip">尚无起点后外部资金流水。</p>';
 $('strategy-reviews').innerHTML=(d.reviews||[]).length?table(['代码','开仓 / 平仓','净盈亏','净R','规则','改进'],d.reviews.map(x=>tr([escapeHtml(x.code),escapeHtml((x.opened_on||'—')+' / '+(x.closed_on||'—')),signedMoneyText(x.net_pnl),Number(x.planned_risk)>0?format(Number(x.net_pnl)/Number(x.planned_risk),2):'—',x.violation?'存在违规':'遵守',escapeHtml(x.note||'—')]))):'<p class="tip">尚无完整平仓复盘。不会从持仓截图推测成交。</p>';
 const basePrefs=d.settings||prefs;
 const f=$('strategy-settings-form');for(const key of STRATEGY_FIELDS)if(!editedForms.has('strategy-settings-form')&&f?.elements?.[key])f.elements[key].value=basePrefs[key]??'';
 const f2=$('strategy-v2-form');
 if(f2?.elements&&!editedForms.has('strategy-v2-form')&&Object.keys(v2).length){
  for(const k of V2_SEL_FIELDS)if(f2.elements[k])f2.elements[k].value=v2[k]??'';
  for(const k of V2_NUM_FIELDS)if(f2.elements[k])f2.elements[k].value=v2[k]==null?'':v2[k];
  for(const k of V2_BOOL_FIELDS)if(f2.elements[k])f2.elements[k].checked=v2[k]===true;
 }
 const preview=$('strategy-v2-preview');
 if(preview){
  const eq=Number.isFinite(risk?.equity)&&risk.equity>0?risk.equity:(Number.isFinite(d.dynamic_preview?.equity)?d.dynamic_preview.equity:null);
  const srcTag=Number.isFinite(risk?.equity)&&risk.equity>0?'估算净值':(d.dynamic_preview?.source||'参考净值');
  if(isPct&&dynResolved&&eq){
   preview.textContent=`当前已全面启用 V2 净值百分比体系（${srcTag} ${money(eq)}）：单笔风险上限 ${money(dynSrc.per_trade_risk)}（${dynSrc.per_trade_risk_pct}%），账户总回撤预算 ${money(dynSrc.account_risk_budget)}（${dynSrc.loss_budget_pct}%），暂停线 ${money(dynSrc.pause_drawdown)}（${dynSrc.pause_drawdown_pct}%），减风险线 ${money(dynSrc.reduce_drawdown)}（${dynSrc.reduce_drawdown_pct}%）。`;
  }else if(isPct){
   preview.textContent=`V2 净值百分比定仓，单笔风险 ${riskStr}，总预算 ${budgetStr}。行情齐备后显示对应金额。`;
  }else{
   preview.textContent='当前为已淘汰的 V1 固定金额模式；建议点击下方「一键恢复并应用 V2 最推荐设置」切回 V2 净值百分比体系。';
  }
 }
}
async function refreshStrategy(){const request=++strategyRead;try{const result=await api('/api/strategy');if(request!==strategyRead)return;STRATEGY=result;renderStrategy(STRATEGY);}catch(e){if(request!==strategyRead)return;$('strategy-status').textContent='规则读取失败';$('strategy-blockers').textContent='读取失败：'+e.message;showToast('规则读取失败：'+e.message,true);}}
async function saveStrategySettings(e){e.preventDefault();const data={};for(const key of STRATEGY_FIELDS)data[key]=Number(e.target.elements[key].value);try{const d=await api('/api/strategy/settings','PUT',data);savedForm(e.target);showToast(d.message||'仓位与兜底上限已保存');await refresh();}catch(err){showToast('保存失败：'+err.message,true);}}
async function saveStrategyV2Settings(e){
 e.preventDefault();
 const els=e.target.elements,data={};
 for(const k of V2_SEL_FIELDS)if(els[k])data[k]=els[k].value;
 for(const k of V2_NUM_FIELDS)if(els[k])data[k]=els[k].value===''?null:Number(els[k].value);
 for(const k of V2_BOOL_FIELDS)if(els[k])data[k]=Boolean(els[k].checked);
 try{
  const d=await api('/api/strategy/v2-settings','PUT',data);
  savedForm(e.target);
  const st=$('strategy-v2-draft-status');if(st)st.textContent='';
  showToast(d.message||'V2 动态风控设置已保存');
  await refresh();
 }catch(err){showToast('V2 设置保存失败：'+err.message,true);}
}
async function applyRecommendedV2(){
 const f2=$('strategy-v2-form');
 try{
  const rec=STRATEGY?.v2_recommended||(await api('/api/strategy')).v2_recommended;
  if(!rec)throw new Error('未读取到策略服务器的推荐参数');
  const d=await api('/api/strategy/v2-settings','PUT',rec);
  if(f2)savedForm(f2);
  const st=$('strategy-v2-draft-status');if(st)st.textContent='';
  showToast(d.message||'已一键切换并保存为 V2 最推荐设置');
  await refresh();
 }catch(err){showToast('应用 V2 推荐设置失败：'+err.message,true);}
}
async function saveStrategyFlow(e){e.preventDefault();const f=e.target;try{const d=await api('/api/strategy/cashflows','POST',{date:f.elements.date.value,amount:Number(f.elements.amount.value),note:f.elements.note.value});showToast(d.message||'资金流水已登记，请核对当前台账');f.elements.amount.value='';f.elements.note.value='';await refresh();}catch(err){showToast('资金流水保存失败：'+err.message,true);}}
async function reconcileStrategy(){
 const body={};
 if(STRATEGY?.account?.example_unconfirmed){
   if(!confirm('请确认台账已填写你的真实持仓与现金。确认后将用已核验行情建立 V1 起点。'))return;
   body.confirmed_actual_account=true;
 }
 try{const d=await api('/api/strategy/reconcile','POST',body);showToast(d.message||'已完成台账核对；历史高点保留');await refresh();}catch(e){showToast('台账核对未通过：'+e.message,true);}
}
async function resumeStrategy(){const button=$('strategy-resume');button.disabled=true;try{const d=await api('/api/strategy/resume','POST',{acknowledged:true});showToast(d.message||'已解除预算耗尽锁定；回撤高点保留，仍须重新核验新增条件');await refresh();}catch(e){showToast('恢复未通过：'+e.message,true);}finally{button.disabled=false;}}
async function saveStrategyReview(e){e.preventDefault();const f=e.target,data={};for(const k of ['code','opened_on','closed_on','note'])data[k]=f.elements[k].value;for(const k of ['net_pnl','planned_risk'])data[k]=Number(f.elements[k].value);data.violation=f.elements.violation.value==='true';try{const d=await api('/api/strategy/reviews','POST',data);showToast(d.message||'复盘已保存');f.reset();await refresh();}catch(err){showToast('复盘保存失败：'+err.message,true);}}

function render(s){
 if(s.exit_suggestions)EXIT_SUGGESTIONS=s.exit_suggestions;
 if(s.sector_fund_flow){SECTOR_FLOW=s.sector_fund_flow;if(s.sector_fund_flow.holding_flows)LIVE_HOLDING_SECTOR_FLOWS=s.sector_fund_flow.holding_flows;}
 const r=s.risk,c=s.config,meta=s.meta||{};
 riskTier(s.fresh?r:null);
 $('baseline').textContent=money(c.baseline_equity);
 $('baseline-date').textContent=c.baseline_date||'—';
 $('equity').textContent=money(r.equity);
 showPnl(r.pnl,s.fresh?'盘后/快照估算':'非有效行情');
 $('cash').textContent=money(c.cash);
 $('remaining').textContent=money(r.remaining);
 $('remaining-sub').textContent='预算上限 '+money(r.budget??c.max_additional_loss);
 $('equity-sub').textContent=r.valid?'完整行情快照估算（非券商资产）':'行情不完整，暂不计算';
 $('data-badge').textContent=s.fresh?'近期联网快照':meta.mode==='demo'?'演示数据':'行情不可用于风控';
 $('data-badge').className='pill '+(s.fresh?'':'muted');
 const inlineBadge=$('data-badge-inline'); if(inlineBadge){inlineBadge.textContent=s.fresh?'近期联网快照':meta.mode==='demo'?'演示数据':'行情不可用于风控'; inlineBadge.className='inline-tag '+(s.fresh?'':'muted');}
 const note=$('data-note');note.className='data-note'+(s.fresh?'':' warn');note.textContent=s.fresh?
 `当前快照抓取于 ${meta.generated_at||'未知'}；该时间不是交易所确认的报价时间。报告可能有延迟，交易前须核对券商。`:
 `${s.fresh_reason}。网页仍可修改自选池与仓位；必须重新获取真实行情后才能计算新增买入数量。`;
 $('risk-used').textContent=money(r.used);$('risk-stress').textContent=money(r.existing_planned_stress);$('new-risk').textContent=money(r.available_new_risk);
 $('risk-tag').textContent=!r.valid?'需刷新':r.strategy?.blockers?.length?'V1暂停新增':r.over_budget?'风险超预算':'预算内';$('risk-tag').className='pill '+(!r.valid?'muted':r.over_budget?'danger':'');
 let ratio=r.valid&&r.used!=null&&r.existing_planned_stress!=null?Math.max(0,Math.min(100,(r.used+r.existing_planned_stress)/r.budget*100)):0;
 $('risk-fill').style.width=ratio+'%';
 if(!scanStarting&&!scanPolling)scanJob=s.job;
 updateScanControls();
 const reportNotes=[...(meta.source_notes||[])];
 if(meta.expected_daily_asof)reportNotes.push('应复核日线 '+meta.expected_daily_asof);
 if(meta.mode==='live'&&meta.scan_ok!==false)reportNotes.push(meta.verified_asof?'实际日线截至 '+meta.verified_asof:'本次没有可用的日线复核');
 if(meta.mode==='live'&&s.latest_completed_day&&meta.verified_asof&&s.latest_completed_day!==meta.verified_asof){
  reportNotes.push('历史榜单，最近完成交易日为 '+s.latest_completed_day);
 }
 if(meta.errors_count)reportNotes.push('有 '+meta.errors_count+' 项数据异常，详见完整报告');
 $('scan-source').textContent=reportNotes.join(' · ');
 renderRanking();renderSector();renderSectorFundFlow();renderWatch();renderPositions();renderSizing();renderStrategy(STRATEGY,r);if(visibleSection('daily-observe')||!DAILY)void refreshDailyObserve();if(!SECTOR_FLOW||SECTOR_FLOW.status!=='ready')void refreshSectorFundFlow(false);
 const choices=(c.positions||[]).filter(p=>Number(p.quantity)>0).map(p=>`<option value="${escapeHtml(p.code)}">${escapeHtml(p.name)}（${escapeHtml(p.code)}，${format(p.quantity,0)}）</option>`).join('');
 const choose=$('reduction-code');if(choose){const prev=choose.value;choose.innerHTML='<option value="">请选择持仓</option>'+choices;if([...choose.options].some(o=>o.value===prev))choose.value=prev;}

 renderLedgerForms(s);
 if(!s.fresh)applyLatestAccountSnapshot(s);
}
function renderLedgerForms(s){
 const r=s.risk;
 if(!editedForms.has('risk-form'))for(const name of ['stop_stock','stop_etf','stop_convertible','tp1_pct','tp2_pct','per_trade_risk','max_position_pct','min_reward_risk','max_breakout_extension_pct'])$('risk-form').elements[name].value=r.settings[name]??s.config.risk_settings?.[name]??s.config[name]??'';
 if(!editedForms.has('account-form'))$('account-form').elements['cash'].value=s.config.cash;

}
function renderRanking(){
 const running=scanStarting||scanJob?.running;
 const screen=running?null:v1Screen;
 const rows=screen?.rows||[];
 const canEnter=row=>row.can_buy_now===true&&Number.isInteger(row.max_buy_shares)&&row.max_buy_shares>0&&Date.parse(row.expires_at)>Date.now();
 const executable=rows.filter(canEnter);
 const pending=rows.filter(row=>!canEnter(row));
 clearTimeout(v1ScreenExpiry);
 if(executable.length){
  const nextExpiry=Math.min(...executable.map(row=>Date.parse(row.expires_at)));
  v1ScreenExpiry=setTimeout(renderRanking,Math.max(0,nextExpiry-Date.now()));
 }
 const info=$('v1-screen-message');
 $('scan-time').textContent=screen?.asof||'—';
 $('scan-count').textContent=format(screen?.universe_count,0);
 $('verify-count').textContent=format(screen?.scanned_count,0);
 $('v1-eligible-count').textContent=format(screen?.eligible_count,0);
 $('v1-executable-count').textContent=screen?`${executable.length} 只`:'—';
 $('v1-executable-count').className='pill'+(executable.length?'':' muted');
 info.textContent=running?'扫描进行中，完成后更新。':screen?.message||'等待 V1 筛选结果。';
 info.className='signal-note'+(screen&&!screen.coverage_complete?' blocked':'');
 $('ranking-table').innerHTML=executable.length?table(
  ['证券','收盘 / 涨跌','触发下沿','最高买入价','固定止损','第一止盈','第二止盈','最多可买','条件'],
  executable.map(row=>tr([
   `<strong>${val(row.name)}</strong> ${val(row.code)}`,`${priceText(row.close)} · ${signedPctText(row.pct)}`,
   priceText(row.trigger_price),priceText(row.entry_price),priceText(row.stop_loss),
   priceText(row.take_profit_1),priceText(row.take_profit_2),`${format(row.max_buy_shares,0)} 股/份`,
   val(row.entry_reason||row.entry_status),
  ]))):'';
 const pendingPanel=$('v1-pending-panel');
 if(pending.length&&pendingPanel.hidden)pendingPanel.open=!executable.length;
 pendingPanel.hidden=!pending.length;
 $('v1-pending-count').textContent=pending.length?`${pending.length} 只`:'';
 $('v1-pending-table').innerHTML=pending.length?table(
  ['证券','收盘 / 涨跌','状态','入场拦截原因'],
  pending.map(row=>tr([
   `<strong>${val(row.name)}</strong> ${val(row.code)}`,
   `${priceText(row.close)} · ${signedPctText(row.pct)}`,
   val(row.can_buy_now?'入场待核':row.entry_status),
   val(row.can_buy_now?'报价已过期，等待重新核验':row.entry_reason)+
    (row.one_lot&&!row.can_buy_now?`<p class="tip">${escapeHtml(oneLotEconomics(row.one_lot,true))}</p>`:''),
  ]))):'';
}
function refreshV1Screen(){
 if(!v1ScreenRequest){
  const revision=STORE?.account_revision;
  v1ScreenRequest=api('/api/v1-screen').then(data=>{if(revision===STORE?.account_revision)v1Screen=data;})
   .catch(()=>{v1Screen={message:'暂时无法核对 V1 入场条件，请稍后重试。',rows:[]};})
   .finally(()=>{v1ScreenRequest=null;renderRanking();});
 }
 return v1ScreenRequest;
}
function dailyQuoteTime(value){
 if(!value)return '—';
 const time=new Date(value);
 return Number.isNaN(time.getTime())?'—':time.toLocaleTimeString('zh-CN',{
  timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false,
 });
}
function dailyTurnover(value){
 if(value==null)return '—';
 if(value>=1e8)return `${format(value/1e8)} 亿元`;
 if(value>=1e4)return `${format(value/1e4)} 万元`;
 return `${format(value)} 元`;
}
function recommendationTime(value){
 if(!value)return '';
 if(/^\d{4}-\d{2}-\d{2}$/.test(value))return value;
 const date=new Date(value);
 if(Number.isNaN(date.getTime()))return '';
 return `${date.toLocaleDateString('sv-SE',{timeZone:'Asia/Shanghai'})} ${dailyQuoteTime(value)}`;
}
function recommendationNote(id,text){
 const node=$(id);
 node.textContent=text||'';
 node.hidden=!node.textContent;
}
function matchRecommendFilter(row,filter){
 if(!filter||filter==='all')return true;
 const lot=row.one_lot_cost!=null?Number(row.one_lot_cost):(row.price!=null?Number(row.price)*100:null);
 if(filter==='lot3k')return lot!=null&&lot<=3000;
 if(filter==='lot5k')return lot!=null&&lot<=5000;
 if(filter==='stop6')return row.stop_dist_pct!=null&&Number(row.stop_dist_pct)<=6;
 if(filter==='mainline')return row.is_mainline===true||(row.sector_net_yi!=null&&Number(row.sector_net_yi)>0);
 return true;
}
function validRecommendRows(data,strategyKey){
 const needsOrderBook=strategyKey==='short'||strategyKey==='portfolio'||strategyKey==='leader';
 const isReview=data?.status==='review';
 return (data?.candidates||[]).filter(row=>{
  if(!/^\d{6}$/.test(row.code))return false;
  if(isReview)return row.price_kind==='review';
  if(row.price_kind!=='live')return false;
  return !needsOrderBook||((row.tradeable===true||(data?.status==='watch'&&row.tradeable===false))&&row.ask_price>0&&(
   row.upper_limit==null||(row.price<row.upper_limit&&row.ask_price<row.upper_limit)
  ));
 });
}
function renderDailyObserve(){
 if(!DAILY)return;
 const gateBar=$('recommend-gate-bar');
 if(gateBar){
  const g=DAILY.market_gate;
  if(g&&g.label){
   const gTone=['good','watch','risk'].includes(g.tone)?g.tone:'muted';
   if(gateBar.dataset)gateBar.dataset.tone=gTone;
   gateBar.innerHTML=`<span class="gate-tag">三档市场闸门 · ${escapeHtml(g.label)}</span><span class="gate-reason">${escapeHtml(g.reason||'')}</span>`;
   gateBar.hidden=false;
  }else{
   gateBar.innerHTML='';
   gateBar.hidden=true;
  }
 }
 const data=DAILY.strategies?.[dailyStrategy];
 const needsOrderBook=dailyStrategy==='short'||dailyStrategy==='portfolio'||dailyStrategy==='leader';
 const isReview=data?.status==='review';
 const allRows=validRecommendRows(data,dailyStrategy);
 const rows=allRows.filter(row=>matchRecommendFilter(row,dailyFilter));
 const tabs=[...document.querySelectorAll('.recommend-tabs [role="tab"]')];
 tabs.forEach(tab=>{
  const key=tab.dataset?.strategy;
  if(!key||!tab.querySelector)return;
  const cnt=validRecommendRows(DAILY.strategies?.[key],key).length;
  let badge=tab.querySelector('.tab-badge');
  if(!badge&&typeof document.createElement==='function'){
   badge=document.createElement('span');
   badge.className='tab-badge';
   tab.appendChild(badge);
  }
  if(badge){badge.textContent=cnt>0?String(cnt):'';badge.hidden=cnt===0;}
 });
 const states={ready:'已更新', watch:'观察', review:'复盘参考', closed:'休市', unavailable:'数据待核验'};
 const tone=['good','watch','risk'].includes(data?.tone)?data.tone:'muted';
 const asof=recommendationTime(data?.asof);
 const badge=$('daily-pill');
 badge.textContent=[states[data?.status]||states.unavailable,asof].filter(Boolean).join(' · ');
 badge.className=tone==='good'?'pill':'pill muted';
 $('recommend-context').dataset.tone=tone;
 $('recommend-principle').textContent=data?.principle||'策略资料暂不可用';
 recommendationNote('daily-warning',data?.headline||DAILY.error||'等待当日有效行情。');
 recommendationNote('recommend-action',data?.action? `怎么办 · ${data.action}`:'');
 recommendationNote('recommend-source',data?.source);
 recommendationNote('daily-excludes',DAILY.excluded?.length?`已排除 ${DAILY.excluded.join('、')}`:'');
 const metrics=$('recommend-metrics');
 metrics.innerHTML=(data?.metrics||[]).map(metric=>`<div>
  <dt>${escapeHtml(metric.label)}</dt>
  <dd>${escapeHtml(metric.value??'待核验')}${metric.note?`<small>${escapeHtml(metric.note)}</small>`:''}</dd>
 </div>`).join('');
 metrics.hidden=!metrics.innerHTML;
 const criteria=$('recommend-criteria-list');
 criteria.innerHTML=(data?.criteria||[]).map(value=>`<li>${escapeHtml(value)}</li>`).join('');
 $('recommend-criteria').hidden=!criteria.innerHTML;
 $('nav-count-daily').textContent=rows.length;
 $('recommend-count').textContent=dailyFilter==='all'?`${rows.length} 只`:`${rows.length} / ${allRows.length} 只`;
 recommendationNote('recommend-empty',rows.length?'':(allRows.length?'当前筛选条件下暂无匹配标的，可切回「全部」查看。':(data?.empty_message||'当前没有符合该策略条件的标的。')));
 const watchCodes=new Set((STORE?.watchlist||[]).map(x=>x.code));
 $('daily-list').innerHTML=rows.map(x=>{
  const code=escapeHtml(x.code);
  const add=watchCodes.has(x.code)?pill('已在自选'):
   `<button type="button" class="btn small ghost" data-action="promote-daily" data-code="${code}">加入自选</button>`;
  const time=recommendationTime(x.source_timestamp);
  const subtitle=[x.code,x.sector,time,isReview?'休市复盘 · 不可下单':(needsOrderBook&&x.tradeable===false?'仅观察':'')].filter(Boolean).join(' · ');
  const priceLabel=x.price_kind==='review'?'快照价':x.price_kind==='close'?'收盘价':x.price_kind==='live'?'最新价':'参考价';
  const details=(x.details||[]).map(detail=>`<li>${escapeHtml(detail)}</li>`).join('');
  const quoteMetrics=[
   ...(!isReview&&x.tradeable===true&&x.ask_price>0?[['卖一',`${format(x.ask_price,2)} 元`]]:[]),
   ...(x.amount>0?[['当日成交额',dailyTurnover(x.amount)]]:[]),
   ...(x.stop_loss>0?[['参考止损',`${format(x.stop_loss,2)} 元${x.stop_dist_pct!=null?` (-${format(x.stop_dist_pct,1)}%)`:''}`]]:[]),
   ...(x.one_lot_cost>0?[['1手成本',`¥${format(x.one_lot_cost,0)}`]]:[]),
  ].map(([label,value])=>`<div><dt>${label}</dt><dd>${escapeHtml(value)}</dd></div>`).join('');
  return `<article class="daily-card recommend-card">
   <div class="daily-header"><div><strong>${escapeHtml(x.name||x.code)}</strong><small>${escapeHtml(subtitle)}</small></div>
   ${x.score!=null?`<span class="daily-rank" aria-label="策略评分">${format(x.score,1)} 分</span>`:''}</div>
   ${x.price!=null||x.pct!=null?`<div class="daily-price"><small class="daily-close-label">${priceLabel}</small> ${signedPriceText(x.price,x.pct)} ${x.pct!=null?`<small>${signedPctText(x.pct)}</small>`:''}</div>`:''}
   ${quoteMetrics?`<dl class="recommend-stock-metrics">${quoteMetrics}</dl>`:''}
   ${x.reason?`<p class="daily-reason">${escapeHtml(x.reason)}</p>`:''}
   ${details?`<ul class="daily-reason">${details}</ul>`:''}
   <div class="daily-actions"><button type="button" class="btn small primary" data-action="analyze" data-code="${code}">K 线与分析</button>
   ${add}<button type="button" class="btn small ghost" data-action="exclude-daily" data-code="${code}">排除</button></div>
  </article>`;
 }).join('');
}
async function refreshDailyObserve(){
 clearTimeout(dailyPollTimer);
 const read=++dailyRead;
 let result;
 try{result=await api('/api/stock-recommendations');}
 catch{result={error:'推荐股更新失败，请稍后重试。',excluded:DAILY?.excluded,poll_seconds:10};}
 if(read!==dailyRead)return;
 DAILY=result;
 renderDailyObserve();
 const delay=Math.min(120,Math.max(1,Number(result.poll_seconds)||60));
 dailyPollTimer=setTimeout(()=>{if(visibleSection('daily-observe'))void refreshDailyObserve();},delay*1000);
}
function initRecommendationTabs(){
 const tabs=[...document.querySelectorAll('.recommend-tabs [role="tab"]')];
 function select(index,focus=false){
  const current=tabs[index];
  dailyStrategy=current.dataset.strategy;
  tabs.forEach((tab,i)=>{
   tab.setAttribute('aria-selected',String(i===index));
   tab.tabIndex=i===index?0:-1;
  });
  $('recommend-panel').setAttribute('aria-labelledby',current.id);
  $('recommend-criteria').open=false;
  if(focus)current.focus();
  renderDailyObserve();
 }
  tabs.forEach((tab,index)=>{
  tab.addEventListener('click',()=>select(index));
  tab.addEventListener('keydown',event=>{
   const keys={ArrowLeft:(index+tabs.length-1)%tabs.length,ArrowRight:(index+1)%tabs.length,Home:0,End:tabs.length-1};
   if(!Object.hasOwn(keys,event.key))return;
   event.preventDefault();
   select(keys[event.key],true);
  });
 });
 const filterWrap=$('recommend-filters');
 if(filterWrap&&typeof filterWrap.addEventListener==='function'){
  filterWrap.addEventListener('click',ev=>{
   const btn=ev.target?.closest?.('[data-filter]');
   if(!btn)return;
   dailyFilter=btn.dataset.filter||'all';
   filterWrap.querySelectorAll?.('[data-filter]').forEach(el=>el.classList?.toggle?.('on',el===btn));
   renderDailyObserve();
  });
 }
}
function renderAfterClosePicks(data){
 const rows=(data.rows||[]).slice(0,5);
 const plans=rows.filter(row=>row.kind==='setup').length;
 $('after-close-asof').textContent=data.asof||'—';
 $('after-close-next-session').textContent=data.next_session||'—';
 $('after-close-coverage').textContent=data.scanned_count==null?'—':`${format(data.scanned_count,0)} / ${format(data.universe_count,0)}`;
 $('after-close-count').textContent=data.asof?`${rows.length} 只 · ${plans} 只形态通过`:'—';
 const status=$('after-close-status');
 status.textContent=data.message||'暂无候选。';
 status.className='signal-note'+(data.coverage_complete&&data.market_gate==='pass'?'':' blocked');
 for(const [id,message] of [['after-close-market',data.market_reason],['after-close-account',data.account_message]]){
  const node=$(id);
  node.textContent=message&&message!==status.textContent?message:'';
  node.hidden=!node.textContent;
 }
 $('after-close-list').innerHTML=rows.map(row=>{
  const code=escapeHtml(row.code);
  const setup=row.kind==='setup';
  const reasons=(row.reasons||[]).map(reason=>`<li>${escapeHtml(reason)}</li>`).join('');
  return `<article class="daily-card">
   <div class="daily-header"><div><strong>${escapeHtml(row.name)}</strong><small>${code}</small></div>
    ${pill(setup?'形态通过 · 待复核':'仅观察',setup?'':'muted')}</div>
   <div class="daily-price"><small class="daily-close-label">收盘价</small> ${signedPriceText(row.close,row.pct)} <small>${signedPctText(row.pct)}</small></div>
   ${setup?`<div class="daily-stats">触发价 ${priceText(row.trigger_price)} · 买入上限 ${priceText(row.entry_price)} · 止损参考 ${priceText(row.stop_loss)}</div>`:''}
   ${reasons?`<ul class="daily-reason">${reasons}</ul>`:''}
   <div class="daily-actions"><button type="button" class="btn small ghost" data-action="analyze" data-code="${code}">查看分析</button></div>
  </article>`;
 }).join('');
}
function refreshAfterClosePicks(){
 if(afterCloseRequest)return afterCloseRequest;
 const button=$('after-close-refresh');
 button.disabled=true;
 afterCloseRequest=api('/api/after-close-picks').then(renderAfterClosePicks)
  .catch(()=>renderAfterClosePicks({message:'暂时无法读取盘后候选，请稍后刷新。'}))
  .finally(()=>{button.disabled=false;afterCloseRequest=null;});
 return afterCloseRequest;
}
function chanVisualization(c){
 const bars=c.chart_bars||[],stroke=c.strokes||[];
 if(bars.length<2)return '<p class="tip">K线不足，无法绘制缠论辅助结构。</p>';
 const values=bars.map(x=>Number(x.close));
 const ext=[...values,...stroke.flatMap(s=>[s.start_price,s.end_price])];
 if(c.pivot)ext.push(c.pivot.upper,c.pivot.lower);
 let lo=Math.min(...ext.filter(Number.isFinite)),hi=Math.max(...ext.filter(Number.isFinite)),span=Math.max(.01,hi-lo);lo-=span*.07;hi+=span*.07;
 const W=900,H=260,L=48,R=25,T=15,B=32;
 const ix=bars[0].index,last=bars.at(-1).index;
 const x=p=>L+(p-ix)/Math.max(1,last-ix)*(W-L-R);
 const y=p=>H-B-(p-lo)/(hi-lo)*(H-T-B);
 let svg=`<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="历史日线收盘线及简化缠论已确认笔和中枢区间示意">`;
 for(let i=0;i<4;i++){const val=lo+(hi-lo)*i/3,yy=y(val);svg+=`<line x1="${L}" y1="${yy}" x2="${W-R}" y2="${yy}" stroke="#e4eaf0"/><text x="${L-4}" y="${yy+3}" font-size="10" text-anchor="end" fill="#8592a0">${format(val,2)}</text>`;}
 if(c.pivot){for(const [val,label] of [[c.pivot.lower,'中枢下沿'],[c.pivot.upper,'中枢上沿']]){let yy=y(val);svg+=`<line x1="${L}" y1="${yy}" x2="${W-R}" y2="${yy}" stroke="#7296b3" stroke-dasharray="3 6"/><text x="${W-R-2}" y="${yy-4}" font-size="10" text-anchor="end" fill="#7296b3">${label} ${format(val,2)}</text>`;}}
 svg+=`<polyline fill="none" stroke="#314e68" stroke-width="1.6" points="${bars.map(k=>`${x(k.index).toFixed(1)},${y(k.close).toFixed(1)}`).join(' ')}"/>`;
 for(const s of stroke){if(s.end_index<ix||s.start_index>last)continue;
  let x1=x(Math.max(ix,s.start_index)),x2=x(Math.min(last,s.end_index));
  if(s.start_index<ix||s.end_index>last)continue;
  svg+=`<line x1="${x1}" y1="${y(s.start_price)}" x2="${x2}" y2="${y(s.end_price)}" stroke="${s.direction==='上笔'?'#ca5963':'#159580'}" stroke-width="2.8"/><circle cx="${x2}" cy="${y(s.end_price)}" r="3.2" fill="#fff" stroke="#4e6279"/>`;
 }
 svg+=`<text x="${L}" y="${H-9}" font-size="11" fill="#8895a4">${escapeHtml(bars[0].date)}</text><text x="${W-R}" y="${H-9}" font-size="11" text-anchor="end" fill="#8895a4">${escapeHtml(bars.at(-1).date)}</text></svg>`;
 return svg;
}

// Completed daily OHLCV research graphics. No intraday volume extrapolation.
function technicalPlot(rows,kind){
 if(!Array.isArray(rows)||rows.length<3)return '<p class="tip">有效历史K线不足，不能作图。</p>';
 const W=730,H=195,L=43,R=15,T=19,B=27;
 const usable=rows.slice(-65), bw=(W-L-R)/usable.length;
 const vals=kind==='macd' ? usable.flatMap(r=>[r.dif,r.dea,r.macd_bar,0]) : usable.flatMap(r=>[r.volume,r.volume_ma5,0]);
 const fin=vals.map(Number).filter(Number.isFinite);
 if(!fin.length)return '<p class="tip">指标数据缺失，暂停绘图。</p>';
 let low=kind==='macd'?Math.min(0,...fin):0,high=Math.max(...fin);
 if(kind==='macd'){const margin=Math.max((high-low)*.09,.001);low-=margin;high+=margin;}
 else high=Math.max(high,1)*1.08;
 const range=Math.max(high-low,.001);
 const x=i=>L+(i+.5)*bw;
 const y=v=>T+(high-v)/range*(H-T-B);
 let svg=`<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${kind==='macd'?'DIF、DEA曲线及MACD红绿柱':'历史日成交量及5日均量曲线'}">`;
 for(let i=0;i<=3;i++){const v=low+(high-low)*i/3,yy=y(v);svg+=`<line x1="${L}" y1="${yy}" x2="${W-R}" y2="${yy}" stroke="#e5ebf0"/><text x="${L-6}" y="${yy+4}" text-anchor="end" font-size="10" fill="#8794a3">${kind==='macd'?format(v,2):format(v/10000,0)}</text>`;}
 if(kind==='macd'){
   const y0=y(0);
   usable.forEach((r,i)=>{if(!Number.isFinite(Number(r.macd_bar)))return;const top=Math.min(y(r.macd_bar),y0),height=Math.max(1,Math.abs(y(r.macd_bar)-y0));svg+=`<rect x="${(x(i)-bw*.26).toFixed(2)}" y="${top.toFixed(2)}" width="${Math.max(1.4,bw*.52).toFixed(2)}" height="${height.toFixed(2)}" fill="${r.macd_bar>=0?'#c6535d':'#1b987e'}" opacity=".72"/>`;});
   for(const [key,col] of [['dif','#4168a7'],['dea','#e59b34']]){
     const pts=usable.map((r,i)=>Number.isFinite(Number(r[key]))?`${x(i).toFixed(2)},${y(r[key]).toFixed(2)}`:null).filter(Boolean).join(' ');
     svg+=`<polyline points="${pts}" stroke="${col}" stroke-width="2" fill="none" stroke-linejoin="round"/>`;
   }
   svg+=`<text x="${L+4}" y="${T+3}" font-size="10" fill="#4168a7">DIF</text><text x="${L+38}" y="${T+3}" font-size="10" fill="#b47c25">DEA</text>`;
 }else{
   usable.forEach((r,i)=>{const v=Number(r.volume);if(!Number.isFinite(v))return;const yv=y(v),h=Math.max(0,y(0)-yv);const up=i>0?Number(r.close)>=Number(usable[i-1].close):false;svg+=`<rect x="${(x(i)-bw*.38).toFixed(2)}" y="${yv.toFixed(2)}" width="${Math.max(1.2,bw*.76).toFixed(2)}" height="${h.toFixed(2)}" fill="${up?'#c6535d':'#1b987e'}" opacity=".75"/>`;});
   const pts=usable.map((r,i)=>r.volume_ma5===null?null:`${x(i).toFixed(2)},${y(r.volume_ma5).toFixed(2)}`).filter(Boolean).join(' ');
   svg+=`<polyline points="${pts}" stroke="#4d6eb3" stroke-width="2" fill="none"/>`;
   svg+=`<text x="${L+3}" y="${T+4}" font-size="10" fill="#7c90a0">单位：源数据万单位</text>`;
 }
 svg+=`<text x="${L}" y="${H-7}" font-size="10" fill="#8492a0">${escapeHtml(usable[0].date)}</text><text x="${W-R}" y="${H-7}" text-anchor="end" font-size="10" fill="#8492a0">${escapeHtml(usable.at(-1).date)}</text></svg>`;
 return svg;
}
function renderSwing(s){
 const node=$('swing-decision');if(!node)return;
 if(!s){node.textContent='正在核对日线趋势、量能和缠论结构…';return;}
 const level=s.levels||{};
 const lines=(s.checks||[]).map(x=>`<div class="swing-check"><span class="${x.passed?'pass':'pending'}">${x.passed?'✓':'·'} ${escapeHtml(x.name)}</span><span>${escapeHtml(x.detail)}</span></div>`).join('');
 const blockers=(s.blockers||[]).length?`<div class="swing-blockers"><strong>${escapeHtml(s.blockers_title||'目前暂停新增')}</strong><ul>${s.blockers.map(x=>`<li>${escapeHtml(x)}</li>`).join('')}</ul></div>`:'';
 const pr=s.price_review,priceReview=pr?.valid?`<p class="tip">结构观察（日线截至 ${escapeHtml(pr.asof)}）：20日低点 ${priceText(pr.support)} · 20日高点 ${priceText(pr.resistance)} · MA20 ${priceText(pr.ma20)}。这些是观察位，不是已锁定的止损或卖出委托。</p>`:'';
 const economics=entryEconomics(s.entry_economics);
 node.innerHTML=`<article class="swing-card ${escapeHtml(s.tone||'neutral')}">
 <div class="swing-header"><span>操作参考 · ${escapeHtml(s.horizon)}</span><span>日线截至 ${escapeHtml(s.asof||'待核验')}</span></div>
 <h3>${escapeHtml(s.label)}</h3><p class="swing-summary">${escapeHtml(s.summary)}</p>
 <div class="swing-prices"><span>最新参考 <b>${priceText(level.current)}</b></span><span>止损 / 失效参考 <b>${priceText(level.stop)}</b></span><span>第一止盈 <b>${priceText(level.target1)}</b></span><span>第二止盈 <b>${priceText(level.target2)}</b></span></div>
 <p class="tip">${escapeHtml(level.source||'缺少有效价格依据')}${level.quote_asof?' · 报价参考 '+escapeHtml(new Date(level.quote_asof).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}))+'，重新分析可更新':''}${s.chan_confirmation?` · ${escapeHtml(s.chan_confirmation.kind)}，${escapeHtml(s.chan_confirmation.confirmed_on)}确认（${s.chan_confirmation.bars_ago}根日K前）`:''}</p>
 ${priceReview}${blockers}${s.max_buy_shares?`<p class="swing-capacity">预算测算上限 ${format(s.max_buy_shares,0)} 股/份 · 净收益风险比 ${format(s.reward_risk,2)}</p>`:''}${economics?`<p class="tip">${escapeHtml(economics)}</p>`:''}
 <details class="swing-evidence" open><summary>为什么这样判断</summary>${lines}</details><small>${escapeHtml(s.note)}</small></article>`;
}
function renderTechnical(t,j,opts={}){
 const result=$('integrated-decision'),metrics=$('technical-metrics');
 if(!result||!metrics)return;
 if(!t?.valid){
    result.innerHTML=`<div class="technical-summary neutral"><strong>继续观察 · 指标数据不足</strong><p>${escapeHtml(t?.reason||'没有完整历史OHLCV')}</p></div>`;
    metrics.innerHTML='';$('macd-chart').innerHTML='';$('volume-chart').innerHTML='';$('technical-note').textContent='未满足已完成K线、有效成交量和计算指标的要求，不输出综合结论。';return;
 }
 const holding=Boolean(STORE?.config?.positions?.some(p=>p.code===opts.code));
 const risk=STORE?.risk;
 const cannotAdd=!STORE?.fresh||!risk?.valid||Number(risk.available_new_risk)<=0||!Number.isFinite(Number(risk.available_new_risk));
 const canWarn=(j?.action||'').includes('买入')&&cannotAdd;
 const tone=(j?.action||'').includes('减仓')?'bear':(j?.action||'').includes('买入')?'bull':'neutral';
 const riskWarn=canWarn?'<p class="technical-risk">技术观察可能偏强，但账户快照或新增风险预算未通过核验：暂停新增。</p>':'';
 const heading=canWarn?'技术有买入观察条件，但当前暂停新增':j?.action||'继续观察';
 const due=opts.mode==='demo'?'（合成演示数据，禁止交易）':'';
 const reasons=(j?.reasons||[]).map(s=>`<li>${escapeHtml(s)}</li>`).join('');
 result.innerHTML=`<div class="technical-summary ${tone}">
  <div class="technical-summary-top"><span>综合倾向 · ${escapeHtml(j?.alignment||'待核验')}</span><span>已完成日K ${escapeHtml(t.asof)}${due}</span></div>
  <strong>${escapeHtml(heading)}</strong><p>${escapeHtml(j?.summary||'指标未达一致')}</p>
  <ul>${reasons}</ul>${riskWarn}<small>${escapeHtml(j?.risk_note||'研究参考，不自动交易')}</small>
 </div>`;
 const metricItems=[
  ['MACD(12,26,9)',`${t.macd.status}`,`${t.macd.dif} / ${t.macd.dea} / ${t.macd.bar}`],
  ['成交量 / 前5日均量',t.volume.ratio5==null?'—':`${format(t.volume.ratio5,2)} 倍`,t.volume.status],
  ['均线 MA5 / MA10',`${format(t.ma['5'],3)} / ${format(t.ma['10'],3)}`,t.trend],
  ['均线 MA20 / MA60',`${format(t.ma['20'],3)} / ${format(t.ma['60'],3)}`,'日线已收盘价计算'],
  ['RSI14',format(t.rsi14,1),t.rsi_status],
  ['ATR14 / 波动占比',`${format(t.atr14,3)} / ${format(t.atr_pct,2)}%`,'波动风险，不是止损保障']
 ];
 metrics.innerHTML=metricItems.map(([label,value,note])=>`<div class="technical-kpi"><small>${escapeHtml(label)}</small><strong>${escapeHtml(value)}</strong><span>${escapeHtml(note)}</span></div>`).join('');
 $('macd-chart').innerHTML=technicalPlot(t.chart,'macd');
 $('volume-chart').innerHTML=technicalPlot(t.chart,'volume');
 $('technical-note').textContent=t.note+'。如果缠论与MACD/成交量冲突，则继续观察；ETF与转债需按自身历史数据口径核验。';
}

function renderChan(c, opts={}){
 const out=$('chan-plain');
 if($('chan-points'))$('chan-points').innerHTML='';
 if(!c||!c.valid){out.innerHTML='<div class="chan-placeholder">结构证据不足：继续观察。'+escapeHtml(c?.reason||'缺少可靠日线')+'</div>';$('chan-status').textContent=c?.reason||'缺少缠论数据';$('chan-chart').innerHTML='';$('chan-metrics').innerHTML='';return;}
 const n=c.interpretation;
 if(n){
  const holding=Boolean(STORE?.config?.positions?.some(p=>p.code===opts.code));
  const risk=STORE?.risk;
  const cannotAdd=!STORE?.fresh||!risk?.valid||!Number.isFinite(Number(risk.available_new_risk))||Number(risk.available_new_risk)<=0;
  let actionLabel=n.action;
  if(n.action==='偏卖出/减仓观察'&&!holding)actionLabel='偏回避买入 / 风险观察';
  if(n.action==='偏买入观察'&&cannotAdd)actionLabel='技术偏强，但当前暂停新增';
  const tone=n.action==='偏买入观察'&&!cannotAdd?'bull':n.action==='偏卖出/减仓观察'?'bear':'neutral';
  const reason=(n.reasons||[]).map(x=>`<li>${escapeHtml(x)}</li>`).join('');
  const budget=n.action==='偏买入观察' ?
    (cannotAdd?'<div class="chan-budget blocked">账户风险预算不足、行情不完整或已过期：这只是技术观察，不显示允许新增的结论。</div>':
    '<div class="chan-budget">技术结构偏强不等于可以立即买入。实际买入前须用最新券商行情和风险计算复核。</div>') : '';
  const demo=opts.mode==='demo'?' <span class="chan-demo">演示数据，严禁交易</span>':'';
  out.innerHTML=`<div class="chan-decision ${tone}">
   <div class="chan-decision-header"><span>历史K线缠论 · 固定旧笔核验</span><small>数据截至 ${escapeHtml(n.basis_date)}${demo}</small></div>
   <div class="chan-verdict"><strong>${escapeHtml(actionLabel)}</strong><p>${escapeHtml(n.summary||'请结合后续走势确认。')}</p><span>仅为条件式研究结论，不是实时委托信号</span></div>
   <div class="chan-phase-grid">
    <div><small>当前阶段</small><strong>${escapeHtml(n.phase)}</strong></div>
    <div><small>顶分区 / 底分区</small><strong>${escapeHtml(n.zone)}</strong></div>
    <div><small>最近一笔</small><strong>${escapeHtml(n.latest_stroke)}</strong></div>
   </div>
   <div class="chan-detail-grid"><div><small>下一步看什么</small><p>${escapeHtml(n.trigger)}</p></div><div><small>什么情况说明判断失效</small><p>${escapeHtml(n.invalidation)}</p></div></div>
   <div class="chan-why"><strong>为什么这么判断？</strong><ul>${reason}</ul></div>
   ${budget}<p class="chan-caution">${escapeHtml(n.disclaimer)}${opts.mode==='demo'?' 合成价格不可用于交易。':''}</p>
  </div>`;
 }else{out.innerHTML='<div class="chan-placeholder">目前只检测到基础缠论结构，继续观察。</div>';}
 $('chan-status').textContent=c.condition+'。'+c.note;
 const pts=(c.recent_points||[]).slice(-8).reverse();
 if($('chan-points'))$('chan-points').innerHTML=`<div class="chan-point-heading"><strong>一/二/三类买卖点结构候选</strong><small>仅笔级形态候选，不代表严格的已确认买卖点</small></div>`+
 (pts.length?pts.map(x=>`<div class="chan-point-item ${x.kind.includes('买')?'buy':'sell'}"><div><strong>${escapeHtml(x.kind)}</strong><span>${escapeHtml(x.date)} · ${priceText(x.price)}元</span><small>右侧K线确认：${escapeHtml(x.confirmed_on)}</small></div><p>${escapeHtml(x.why)} · ${escapeHtml(x.status)}</p></div>`).join(''):
 '<p class="tip">最近没有符合固定规则的一、二、三类买卖点结构候选。这是正常结果，不应硬凑信号。</p>');
 $('chan-chart').innerHTML=chanVisualization(c);
 const infos=[['有效历史日K',c.raw_count],['合并K线',c.merged_count],['已确认分型',c.fractals_count],['完整旧笔',c.strokes_count],['笔级中枢数量',c.zone_count],['笔级中枢下沿',c.pivot?.lower??'未形成'],['笔级中枢上沿',c.pivot?.upper??'未形成'],['结构支撑',c.support??'未确认'],['结构压力',c.resistance??'未确认']];
 $('chan-metrics').innerHTML=infos.map(x=>`<div class="chan-mini"><small>${escapeHtml(x[0])}</small><strong>${escapeHtml(x[1])}</strong></div>`).join('');
}
function renderSector(){
 const mbNode=$('market-breadth-card'),mb=STORE?.market_breadth;
 if(mbNode){
  if(mb?.valid){
   const parts=[
    `日期 ${escapeHtml(mb.asof||'—')}`,
    `综合宽度 <strong>${format(mb.breadth_pct,1)}%</strong>`,
    `上涨占比 <strong>${format(mb.advancing_pct,1)}%</strong>（${mb.advancing_count}/${mb.total_count}）`,
    `涨停 / 跌停 <strong>${mb.limit_up_count} / ${mb.limit_down_count}</strong>`,
    `强股(≥3%) / 弱股(≤-3%) <strong>${mb.strong_up_count} / ${mb.strong_down_count}</strong>`+(mb.stockbee_ratio!=null?`（比值 ${mb.stockbee_ratio}）`:''),
   ];
   if(mb.above_ma20_pct!=null)parts.push(`样本站上MA20 <strong>${format(mb.above_ma20_pct,1)}%</strong>`);
   mbNode.innerHTML=`<p>${escapeHtml(mb.label||'')}</p><p class="tip">${parts.join(' · ')}</p>`;
  }else{
   mbNode.textContent='尚未采集全市场宽度，运行一次联网盘后扫描后自动生成并联动 V2 三档市场环境。';
  }
 }
 let x=STORE?.meta?.mode?STORE.sectors:[];
 $('sector-table').innerHTML=table(['#','行业名称','涨跌幅','相对沪深300(RS)','近5日RS','上涨家数','下跌家数','上涨占比','强度/RS分'],x.map((r,i)=>tr([i+1,val(r.name),signedPctText(r.pct),signedPctText(r['相对沪深300(RS%)']),signedPctText(r['近5日RS%']),val(r.up),val(r.down),pct(r['上涨占比%']),`<strong>${val(r['板块RS排名分']??r['板块强度分'])}</strong>`])));
}
function holdingSectorFlow(code){
 return LIVE_HOLDING_SECTOR_FLOWS?.[code]||SECTOR_FLOW?.holding_flows?.[code]||STORE?.sector_fund_flow?.holding_flows?.[code]||null;
}
function divergenceBadge(div,label){
 if(!div)return '';
 const cls=div==='up_outflow'?'div-warn':'div-inflow';
 const shortTxt=div==='up_outflow'?'涨但大流出':'跌但大流入';
 return `<span class="divergence-badge ${cls}" title="${escapeHtml(label||shortTxt)}">${shortTxt}</span>`;
}
function renderFlowTable(rows,kind){
 if(!rows||!rows.length)return '<p class="tip">暂无符合条件的实时板块资金流数据。</p>';
 return table(['#','板块','涨跌幅','资金净额','短时增量','领涨股','背离信号'],rows.map((r,i)=>{
  const leader=r.leader_name?`${escapeHtml(r.leader_name)}${r.leader_pct!=null?' '+signedPctText(r.leader_pct):''}`:'—';
  const divHtml=r.divergence?divergenceBadge(r.divergence,r.divergence_label):'<span class="muted">—</span>';
  return tr([i+1,`<strong>${escapeHtml(r.name)}</strong>`,signedPctText(r.change_pct),`<strong>${signedYiText(r.net_yi)}</strong>`,signedDeltaYiText(r.delta_net_yi),leader,divHtml]);
 }));
}
function renderSectorFundFlow(){
 const data=SECTOR_FLOW;
 const thsPill=$('sector-ths-pill'),flowPill=$('sector-flow-pill'),metaNode=$('sector-flow-meta');
 const noiseBadge=$('sector-flow-noise-badge'),holdCards=$('holding-sector-cards');
 if(!holdCards)return;
 if(!data){
  if(metaNode)metaNode.textContent='等待读取同花顺实时板块资金流…';
  return;
 }
 if(thsPill){
  thsPill.textContent=data.ths_api_connected?'同花顺官方API持仓映射已联通':'持仓板块使用本地回退';
  thsPill.className='pill'+(data.ths_api_connected?'':' muted');
 }
 if(flowPill){
  const t=holdingsTime(data.asof);
  flowPill.textContent=data.status==='ready'?(data.stale?`快照偏旧 · ${t||'—'}`:`已更新 · ${t?t.split(' ').pop():'—'}`):'暂不可用';
  flowPill.className='pill'+(data.status==='ready'&&!data.stale?'':' muted');
 }
 if(noiseBadge){
  noiseBadge.textContent=data.filtered_noise_count?`已过滤 ${data.filtered_noise_count} 项宽基噪音`:'宽基噪音过滤已启用';
 }
 if(metaNode){
  const parts=[data.source||'同花顺即时资金流'];
  if(data.delta_window_seconds!=null)parts.push(`短时增量对比窗口 ${data.delta_window_seconds} 秒`);
  if(data.error)parts.push('提示：'+data.error);
  metaNode.textContent=parts.join(' · ');
 }
 if($('sector-flow-note')&&data.note)$('sector-flow-note').textContent=data.note;

 const hlist=data.holding_list||[];
 if(!hlist.length){
  holdCards.innerHTML='<p class="tip">当前无有效股票持仓，或等待同花顺实时板块资金流加载。</p>';
 }else{
  holdCards.innerHTML=hlist.map(h=>{
   const riskCls=h.risk_level||'neutral';
   const indNet=h.industry_net_yi!=null?signedYiText(h.industry_net_yi):'<span class="muted">待匹配</span>';
   const indPct=h.industry_change_pct!=null?signedPctText(h.industry_change_pct):'—';
   const deltaTxt=h.industry_delta_yi!=null?` <small class="muted">Δ${signedDeltaYiText(h.industry_delta_yi)}</small>`:'';
   const rankTxt=h.industry_rank_out?`流出第 ${h.industry_rank_out}`:h.industry_rank_in?`流入第 ${h.industry_rank_in}`:'';
   const concepts=(h.top_concepts||[]).slice(0,3).map(c=>`<span class="concept-chip ${c.net_yi<0?'is-out':'is-in'}">${escapeHtml(c.name)} ${signedYiText(c.net_yi)}</span>`).join('');
   const srcLabel=h.source==='ths_fuyao'?'同花顺官方API':h.source==='cache'?'同花顺缓存':'台账配置';
   return `<article class="holding-sector-card risk-${escapeHtml(riskCls)}">
    <div class="holding-sector-top">
     <div><strong>${escapeHtml(h.name)}</strong><small>${escapeHtml(h.code)} · ${escapeHtml(srcLabel)}</small></div>
     <span class="holding-risk-tag risk-${escapeHtml(riskCls)}">${escapeHtml(h.risk_label||'平稳')}</span>
    </div>
    <div class="holding-sector-main">
     <span class="holding-sector-ind">${escapeHtml(h.industry||'待归类')}</span>
     <span class="holding-sector-val">${indNet} ${indPct}${deltaTxt}</span>
    </div>
    ${rankTxt||h.industry_divergence?`<div class="holding-sector-sub">${rankTxt?`<span>全市场行业${escapeHtml(rankTxt)}</span>`:''}${divergenceBadge(h.industry_divergence,h.industry_divergence_label)}</div>`:''}
    ${concepts?`<div class="concept-chips">${concepts}</div>`:'<div class="holding-sector-sub"><span class="muted">暂无关联主题概念数据</span></div>'}
   </article>`;
  }).join('');
 }

 if($('sector-ind-inflow'))$('sector-ind-inflow').innerHTML=renderFlowTable(data.industries_inflow,'industry');
 if($('sector-ind-outflow'))$('sector-ind-outflow').innerHTML=renderFlowTable(data.industries_outflow,'industry');
 if($('sector-con-inflow'))$('sector-con-inflow').innerHTML=renderFlowTable(data.concepts_inflow,'concept');
 if($('sector-con-outflow'))$('sector-con-outflow').innerHTML=renderFlowTable(data.concepts_outflow,'concept');

 const divRows=[
  ...(data.industries_divergence||[]).map(r=>({...r,scope:'行业'})),
  ...(data.concepts_divergence||[]).map(r=>({...r,scope:'概念'})),
 ].sort((a,b)=>Math.abs(b.net_yi||0)-Math.abs(a.net_yi||0)).slice(0,12);
 if($('sector-divergence-table')){
  $('sector-divergence-table').innerHTML=divRows.length?table(['类型','板块','涨跌幅','资金净额','背离性质'],divRows.map(r=>tr([
   escapeHtml(r.scope),`<strong>${escapeHtml(r.name)}</strong>`,signedPctText(r.change_pct),signedYiText(r.net_yi),divergenceBadge(r.divergence,r.divergence_label)
  ]))):'<p class="tip">当前暂未检测到明显的涨跌与资金背离板块。</p>';
 }

 const alerts=data.alerts_today||[];
 if($('sector-alerts-count'))$('sector-alerts-count').textContent=`${alerts.length} 条`;
 if($('sector-alerts-history')){
  const kindLabel={holding_outflow:'持仓流出预警',hot_industry_inflow:'行业强势流入',industry_surge:'行业短时加速',hot_concept_inflow:'概念强势流入'};
  $('sector-alerts-history').innerHTML=alerts.length?table(['时间','类别','板块','资金净额','说明'],[...alerts].reverse().slice(0,12).map(a=>tr([
   escapeHtml((a.at||'').slice(11,19)||'—'),escapeHtml(kindLabel[a.kind]||a.kind||'异动'),`<strong>${escapeHtml(a.sector||'—')}</strong>`,signedYiText(a.net_yi),escapeHtml(a.subtitle||a.title||'—')
  ]))):'<p class="tip">今日尚无板块资金微信异动记录（交易时段后台每 45 秒自动核验，达到阈值且当日去重后入队）。</p>';
 }

 const form=$('sector-alert-form');
 if(form&&data.alert_settings&&!sectorFlowAlertSynced&&!editedForms.has('sector-alert-form')){
  const s=data.alert_settings;
  form.elements.enabled.checked=s.enabled!==false;
  for(const k of ['holding_outflow_yi','hot_industry_inflow_yi','hot_concept_inflow_yi','surge_delta_yi','max_hot_alerts_per_day']){
   if(form.elements[k]&&s[k]!=null)form.elements[k].value=s[k];
  }
  sectorFlowAlertSynced=true;
 }
}
async function refreshSectorFundFlow(force=false){
 if(sectorFlowBusy)return;
 sectorFlowBusy=true;
 const btn=$('sector-flow-refresh');
 if(btn&&force){btn.disabled=true;btn.textContent='刷新中…';}
 try{
  const d=await api('/api/sector-fund-flow'+(force?'?refresh=1':''));
  SECTOR_FLOW=d;
  if(d?.holding_flows)LIVE_HOLDING_SECTOR_FLOWS=d.holding_flows;
  renderSectorFundFlow();
  if(STORE)renderPositions();
  if(force)showToast(d?.status==='ready'?'同花顺实时板块资金流已刷新':(d?.error||'暂时无法刷新板块资金流'),d?.status!=='ready');
 }catch(e){
  if(force)showToast('刷新板块资金流失败：'+e.message,true);
 }finally{
  sectorFlowBusy=false;
  if(btn){btn.disabled=false;btn.textContent='↻ 立即刷新资金流';}
 }
}
async function saveSectorAlertSettings(e){
 e.preventDefault();
 const f=e.target;
 const payload={
  enabled:f.elements.enabled.checked,
  holding_outflow_yi:Number(f.elements.holding_outflow_yi.value),
  hot_industry_inflow_yi:Number(f.elements.hot_industry_inflow_yi.value),
  hot_concept_inflow_yi:Number(f.elements.hot_concept_inflow_yi.value),
  surge_delta_yi:Number(f.elements.surge_delta_yi.value),
  max_hot_alerts_per_day:Number(f.elements.max_hot_alerts_per_day.value),
 };
 try{
  const r=await api('/api/sector-fund-flow/alerts','PUT',payload);
  if(SECTOR_FLOW)SECTOR_FLOW.alert_settings=r.alert_settings;
  editedForms.delete('sector-alert-form');
  sectorFlowAlertSynced=false;
  renderSectorFundFlow();
  showToast(r.message||'板块资金提醒阈值已保存');
 }catch(err){
  showToast('保存失败：'+err.message,true);
 }
}
function priceText(v){return v===null||v===undefined?'—':format(v,3)}
function planCell(levels,code=null){
 if(!levels){
  const s=EXIT_SUGGESTIONS[code],t=s?.technical;
  if(t?.valid){const p=s.valid?s.plan:null,wide=s.status==='risk_mismatch';return `<div class="level-stack"><span>支撑 / 压力 ${priceText(t.support)} / ${priceText(t.resistance)}</span><span>MA20 ${priceText(t.ma20)}</span>${p?`<span class="stop-color">${wide?'远端结构':'建议止损'} ${priceText(p.stop_loss)}</span>${wide?'<small>距离超过6%，暂不可采用；优先减仓复核</small>':`<span class="tp-color">分批退出① / ② ${priceText(p.take_profit_1)} / ${priceText(p.take_profit_2)}</span>`}`:''}<small>完整日线 ${escapeHtml(t.asof)} · 结构观察${p&&!wide?' / 退出草案':''}，未锁定</small></div>`;}
  return '<span class="muted">'+escapeHtml(s?.reason||(code?'完整日线读取中，等待技术价位核验':'尚无已核验固定计划'))+'</span>';
 }
 if(levels.stop_only===true)return `<div class="level-stack"><span class="stop-color">固定止损 ${priceText(levels.stop_loss)}</span></div>`;
 const a=levels,exitOnly=STORE?.config?.trade_plans?.[code]?.legacy_exit_only;
 return `<div class="level-stack"><span class="stop-color">止损 ${priceText(a.stop_loss)}</span><span class="tp-color">${exitOnly?'退出':'止盈'}① ${priceText(a.take_profit_1)}</span><span class="tp2-color">${exitOnly?'退出':'止盈'}② ${priceText(a.take_profit_2)}</span>${a.auto_cost_plan?'<small>按成本自动测算</small>':a.manual?'<small>手工锁定</small>':'<small>按比例模拟</small>'}</div>`;
}
function renderWatch(){const s=STORE;let levels=new Map(s.config.alert_levels.map(x=>[x.code,x]));let rows=s.watchlist.map(x=>{let lvl=levels.get(x.code)||{};let level=`${lvl.below??'—'} / ${lvl.above??'—'}`;return tr([`<strong>${escapeHtml(x.name)}</strong>`,val(x.code),signedPriceText(x.price,x.pct,3),signedPctText(x.pct),escapeHtml(level),planCell(x.levels,x.code),`<button class="btn small ghost" data-action="analyze" data-code="${x.code}">分析</button> <button class="btn small ghost" data-action="plan" data-code="${x.code}">止盈止损</button> <button class="btn small ghost" data-action="level" data-code="${x.code}">突破位</button> <button class="btn small danger" data-action="remove-watch" data-code="${x.code}">删除</button>`]);});$('watch-table').innerHTML=table(['股票','代码','快照价','当日涨跌','破位/突破','关键止盈止损参考价','操作'],rows);}
function holdingsTime(value){
 if(!Number.isFinite(Date.parse(value||'')))return '';
 return new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
}
function thsReferenceStatus(reference){
 if(reference?.status==='not_configured')return '同花顺参考行情待授权';
 if(reference?.status==='unavailable')return '同花顺参考行情暂不可用';
 if(reference?.status==='idle')return '同花顺参考行情等待盘中更新';
 if(reference?.status==='ready'){
  const time=holdingsTime(reference.asof);
  if(time)return '同花顺参考行情 · 查询于 '+time+' · 仅供对照';
 }
 return '';
}
function holdingKeyPrices(levels,code){
 const technical=EXIT_SUGGESTIONS[code]?.technical;
 const levelsHtml=planCell(levels,code);
 const recordedResistance=STORE.config.trade_plans?.[code]?.resistance_price;
 let context='';
 if(!technical?.valid)context='<small>支撑 / 压力 — / —</small>';
 else if(levels)context=`支撑 ${priceText(technical.support)} · 压力 ${priceText(technical.resistance)}<small>日线结构 · ${escapeHtml(technical.asof)}</small>`;
 const manual=recordedResistance!=null?`<small>计划压力 ${priceText(recordedResistance)}</small>`:'';
 return levelsHtml+(context||manual?`<div class="holding-structure">${context}${manual}</div>`:'');
}
function holdingPnlRate(price,basis){
 return Number.isFinite(price)&&price>0&&Number.isFinite(basis)&&basis>0
  ? (price-basis)/basis*100 : null;
}
function holdingPnlLine(label,amount,rate,rateLabel){
 return `<span><small>${label}</small><span>${signedMoneyText(amount)} <span title="${rateLabel}">${signedPctText(rate)}</span></span></span>`;
}
function cnDay(value){
 if(!Number.isFinite(Date.parse(value||'')))return '';
 return new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date(value));
}
function buildBrokerLiveAnchor(broker,holdings,quotesByCode,rowsByCode,liveAsof){
 if(!broker||!Array.isArray(broker.positions))return null;
 const bMap=new Map(broker.positions.map(row=>[row.code,row]));
 if(bMap.size!==holdings.length)return null;
 for(const p of holdings){
  const b=bMap.get(p.code);
  if(!b||Number(b.quantity)!==Number(p.quantity))return null;
 }
 const sameDay=Boolean(broker.asof&&cnDay(broker.asof)&&cnDay(broker.asof)===(cnDay(liveAsof)||cnDay(new Date().toISOString())));
 let liveDelta=0,allPriced=true;
 const byCode=new Map();
 for(const p of holdings){
  const b=bMap.get(p.code);
  const price=quotesByCode.get(p.code)?.price??rowsByCode.get(p.code)?.price;
  const snapPrice=Number(b.screenshot_price);
  const hasDelta=Number.isFinite(price)&&Number.isFinite(snapPrice);
  const delta=hasDelta?Math.round((price-snapPrice)*p.quantity*100)/100:0;
  if(!hasDelta)allPriced=false;
  liveDelta+=delta;
  const floating=b.broker_floating_pnl!=null?Math.round((Number(b.broker_floating_pnl)+delta)*100)/100:null;
  const daily=sameDay&&b.broker_daily_pnl!=null?Math.round((Number(b.broker_daily_pnl)+delta)*100)/100:null;
  byCode.set(p.code,{row:b,delta,floating,daily,available:sameDay?b.available_quantity:undefined});
 }
 liveDelta=Math.round(liveDelta*100)/100;
 const totalPnl=broker.broker_total_pnl!=null?Math.round((Number(broker.broker_total_pnl)+liveDelta)*100)/100:null;
 const dailyPnl=sameDay&&broker.broker_daily_reference_pnl!=null?Math.round((Number(broker.broker_daily_reference_pnl)+liveDelta)*100)/100:null;
 let dailyPct=null;
 if(sameDay&&dailyPnl!=null&&Number.isFinite(Number(broker.total_assets))&&Number.isFinite(Number(broker.broker_daily_reference_pnl))){
  const prevEq=Number(broker.total_assets)-Number(broker.broker_daily_reference_pnl);
  if(prevEq>0)dailyPct=Math.round(dailyPnl/prevEq*10000)/100;
 }
 return {sameDay,allPriced,liveDelta,totalPnl,dailyPnl,dailyPct,byCode};
}
function renderHoldingsAccount({risk,broker,brokerAnchor,kind,label,asof,marketValue,cash,equity,exposure,thsReference}){
 const node=$('holdings-account');
 if(!node)return;
 const time=holdingsTime(asof);
 const referenceStatus=thsReferenceStatus(thsReference);
 const referenceNote=thsReference?.status==='ready'?'同花顺查询时间仅标记接口返回，衡势提醒使用已核验源时间的腾讯报价。':thsReference?.error||'';
 const brokerTime=holdingsTime(broker?.asof);
 const brokerView=kind==='broker'&&broker;
 const anchoredTotal=brokerAnchor&&brokerAnchor.totalPnl!=null;
 const anchoredDaily=brokerAnchor&&brokerAnchor.dailyPnl!=null;
 const totalPnl=brokerView?broker.broker_total_pnl??broker.positions_floating_pnl??broker.broker_floating_pnl:anchoredTotal?brokerAnchor.totalPnl:risk?.pnl?.floating_pnl;
 const dailyPnl=brokerView?broker.broker_daily_reference_pnl:anchoredDaily?brokerAnchor.dailyPnl:risk?.pnl?.daily_pnl;
 const costValue=brokerView?(broker.positions||[]).reduce((sum,row)=>sum+row.cost*row.quantity,0):null;
 const floatingRate=brokerView?holdingPnlRate(marketValue,costValue):risk?.pnl?.floating_pct;
 const dailyRate=brokerView?broker.broker_daily_reference_pct:anchoredDaily?brokerAnchor.dailyPct:risk?.pnl?.daily_pct;
 const totalLabel=(brokerView&&broker.broker_total_pnl!=null)||anchoredTotal?'总盈亏':'持仓浮动盈亏';
 const totalDetail=anchoredTotal&&!brokerView?`券商快照基准 + 盘中实时变动`:(floatingRate==null?'':`持仓盈亏率 ${signedPctText(floatingRate)}`);
 const dailyLabel=brokerView||anchoredDaily?'当日参考盈亏':'当日估算盈亏';
 const withdrawableLabel=brokerTime&&!brokerView?`券商快照 ${brokerTime}`:'';
 const metrics=[
  [totalLabel,signedMoneyText(totalPnl),totalDetail],
  [dailyLabel,signedMoneyText(dailyPnl),dailyRate==null?'':`当日盈亏率 ${signedPctText(dailyRate)}`],
  ['持仓市值',money(marketValue)],
  ['可用资金',money(cash)],
  ['可取资金',money(broker?.withdrawable_cash),escapeHtml(withdrawableLabel)],
 ];
 node.innerHTML=`<div class="holdings-account-top">
  <div><span class="holdings-account-label">人民币账户 · CNY</span><span class="holdings-source">${escapeHtml(label)}${time?` <time datetime="${escapeHtml(asof)}">${escapeHtml(time)}</time>`:''}</span>
  <span class="holdings-source">${referenceStatus?`<span title="${escapeHtml(referenceNote)}">${escapeHtml(referenceStatus)}</span> · `:''}<a href="/quote-source">行情源设置</a></span></div>
  <span class="holdings-exposure">仓位 <strong>${exposure==null?'—':format(exposure,1)+'%'}</strong></span>
 </div>
 <dl class="holdings-metrics">
  <div class="holdings-equity"><dt>总资产</dt><dd>${money(equity)}</dd></div>
  ${metrics.map(([name,value,detail])=>`<div><dt>${name}</dt><dd>${value}</dd>${detail&&detail!=='—'?`<dd class="holdings-metric-detail">${detail}</dd>`:''}</div>`).join('')}
 </dl>`;
}
function renderPositions(risk=null,quotes=[],source={}){
 const node=$('positions-table');
 if(!node||!STORE)return;
 const kind=source.kind||(STORE.fresh?'scan':'unavailable');
 const thsReference=source.thsReference;
 const referenceQuotes=thsReference?.status==='ready'&&holdingsTime(thsReference.asof)?thsReference.quotes:null;
 const broker=source.broker===undefined?STORE.broker_snapshot:source.broker;
 const brokerView=kind==='broker'&&broker;
 const cash=brokerView?broker.available_cash:STORE.config.cash;
 risk=risk|| (kind==='unavailable'?null:STORE.risk);
 const equity=brokerView?broker.total_assets:risk?.equity;
 const holdings=(STORE.config.positions||[]).filter(p=>p.quantity>0);
 const rowsByCode=new Map((risk?.positions||[]).map(row=>[row.code,row]));
 const quotesByCode=new Map(quotes.filter(row=>row.held).map(row=>[row.code,row]));
 const brokerByCode=new Map((brokerView?broker.positions||[]:[]).map(row=>[row.code,row]));
 const brokerAnchor=!brokerView&&kind==='live'?buildBrokerLiveAnchor(broker,holdings,quotesByCode,rowsByCode,source.asof):null;
 const rows=holdings.map(p=>{
  const tracked=rowsByCode.get(p.code)||{};
  const brokerRow=brokerByCode.get(p.code);
  const anchor=brokerAnchor?.byCode.get(p.code);
  const quote=quotesByCode.get(p.code);
  const pnl=risk?.pnl?.positions?.[p.code];
  const price=brokerRow?brokerRow.screenshot_price:quote?.price??tracked.price;
  const marketValue=brokerRow?brokerRow.market_value:Number.isFinite(price)?Math.round(price*p.quantity*100)/100:tracked.value;
  const savedPlan=STORE.config.trade_plans?.[p.code];
  const levels=savedPlan?.stop_only===true?savedPlan:tracked.levels??STORE.risk?.positions?.find(row=>row.code===p.code)?.levels;
  const costVal=anchor?.row?.cost??brokerRow?.cost??p.cost;
  const floating=brokerRow?brokerRow.broker_floating_pnl:(anchor?.floating??pnl?.floating_pnl??tracked.floating_pnl);
  const daily=brokerRow?brokerRow.broker_daily_pnl:(anchor?.daily??pnl?.daily_pnl??tracked.daily_pnl);
  const costBasis=Number.isFinite(costVal)&&costVal>0?costVal*p.quantity:null;
  const dailyRate=brokerRow?brokerRow.broker_daily_pct:(anchor?.daily!=null?(costBasis&&anchor.available===0?anchor.daily/costBasis*100:holdingPnlRate(price,pnl?.previous_close)):holdingPnlRate(price,pnl?.previous_close));
  return {p,price,marketValue,levels,stopBreached:tracked.stop_breached,
   floating,daily,
   floatingRate:holdingPnlRate(price,costVal),
   dailyRate,
   anchoredDaily:Boolean(anchor?.daily!=null),
   available:brokerRow?brokerRow.available_quantity:anchor?.available};
 });
 const marketValue=brokerView?broker.total_market_value:rows.every(row=>Number.isFinite(row.marketValue))
  ? rows.reduce((sum,row)=>sum+row.marketValue,0):null;
 const exposure=equity>0&&Number.isFinite(marketValue)?marketValue/equity*100:null;
 renderHoldingsAccount({risk,broker,brokerAnchor,kind,label:source.label||(kind==='scan'?'扫描快照估算':'等待资产快照'),
  asof:source.asof??(kind==='scan'?STORE.meta?.generated_at:null),marketValue,cash,equity,exposure,thsReference});
 const count=$('holdings-count');
 if(count)count.textContent=`${rows.length} 只证券`;
 const quotedPrice=brokerView?'快照价':kind==='live'?'行情估算价':'参考价';
 const availableHeading=brokerView?'快照可用':'券商可用';
 const columnHeadings=['证券 / 市值','持仓盈亏 / 当日盈亏',`持仓 / ${availableHeading}`,`成本 / ${quotedPrice}`,'个股仓位','关键价格'];
 const rowHtml=rows.map(({p,price,marketValue,levels,stopBreached,floating,daily,floatingRate,dailyRate,anchoredDaily,available})=>{
  const code=escapeHtml(p.code);
  const name=escapeHtml(p.name);
  const description=[p.code,p.type==='stock'?'股票':p.type==='etf'?'ETF':'转债',p.sector].filter(Boolean).join(' · ');
  const secFlow=holdingSectorFlow(p.code);
  let sectorBadgeHtml='';
  if(secFlow&&secFlow.industry){
   const netTxt=secFlow.industry_net_yi!=null?`${secFlow.industry_net_yi>0?'+':''}${format(secFlow.industry_net_yi,2)}亿`:'';
   const pctTxt=secFlow.industry_change_pct!=null?` ${secFlow.industry_change_pct>0?'+':''}${format(secFlow.industry_change_pct,2)}%`:'';
   const divTxt=secFlow.industry_divergence==='up_outflow'?' · 分歧':secFlow.industry_divergence==='down_inflow'?' · 低吸':'';
   const cTip=(secFlow.top_concepts||[]).slice(0,3).map(c=>`${c.name} ${c.net_yi>0?'+':''}${format(c.net_yi,2)}亿`).join(' / ');
   const srcTip=secFlow.source==='ths_fuyao'?'同花顺官方API映射':'本地映射';
   const tipText=[secFlow.summary,cTip?`关联概念：${cTip}`:'',srcTip].filter(Boolean).join(' ｜ ');
   sectorBadgeHtml=`<a href="#sectors" class="holding-sector-badge risk-${escapeHtml(secFlow.risk_level||'neutral')}" title="${escapeHtml(tipText)}">${escapeHtml(secFlow.industry)}${netTxt?' '+escapeHtml(netTxt):''}${pctTxt?` (${escapeHtml(pctTxt.trim())})`:''}${escapeHtml(divTxt)}</a>`;
  }
  const priceSignal=daily??(Number.isFinite(price)?price-p.cost:null);
  const reference=referenceQuotes?.[p.code];
  const referenceHtml=Number.isFinite(reference?.price)&&reference.price>0?
   `<span><small>同花顺参考</small>${priceText(reference.price)}</span>`:'';
  const weight=equity>0&&Number.isFinite(marketValue)?format(marketValue/equity*100,1)+'%':'—';
  const button=(action,text)=>`<button type="button" class="btn small ghost" data-action="${action}" data-code="${code}" aria-label="${text} ${name}">${text}</button>`;
  const floatingPnl=holdingPnlLine('持仓盈亏',floating,floatingRate,'持仓盈亏率按报价与持仓成本估算');
  const dailyRateLabel=brokerView?(dailyRate==null?'券商快照未同步此股的当日盈亏率':'券商当日参考盈亏率'):anchoredDaily?'当日盈亏以券商截图成交成本为基准叠加实时变动':'当日盈亏率按报价与昨收估算';
  const dailyPnl=holdingPnlLine(brokerView||anchoredDaily?'当日参考':'当日估算',daily,dailyRate,dailyRateLabel);
  return `<tr role="row">
   <th scope="row" role="rowheader" class="holding-security"><strong>${name}</strong><small>${escapeHtml(description)}</small>${sectorBadgeHtml}<span>${money(marketValue)}</span></th>
   <td role="cell" class="holding-numeric">${floatingPnl}${dailyPnl}</td>
   <td role="cell" class="holding-numeric"><span><small>持仓</small>${format(p.quantity,0)}</span><span><small>${availableHeading}</small>${Number.isInteger(available)?format(available,0):'待核验'}</span></td>
   <td role="cell" class="holding-numeric"><span><small>成本</small>${format(p.cost,3)}</span><span><small>${quotedPrice}</small>${signedPriceText(price,priceSignal,3)}</span>${referenceHtml}</td>
   <td role="cell" class="holding-weight"><small>个股仓位</small><strong>${weight}</strong></td>
   <td role="cell" class="holding-levels"><span class="holding-mobile-title">关键价格</span>
    ${holdingKeyPrices(levels,p.code)}${stopBreached?pill('已触及参考止损','danger'):''}
    <div class="holding-row-actions">${button('plan','设置关键价')}${button('analyze','分析')}${button('edit-position','编辑')}${button('remove-position','移除')}</div>
   </td>
  </tr>`;
 }).join('');
 const html=rows.length?`<table class="holdings-table" role="table">
  <thead role="rowgroup"><tr role="row">${columnHeadings.map(name=>`<th scope="col" role="columnheader">${name}</th>`).join('')}</tr></thead>
  <tbody role="rowgroup">${rowHtml}</tbody>
 </table>`:'<p class="empty">暂无持仓。同步券商记录或添加本地持仓。</p>';
 if(node._holdingsMarkup===html)return;
 const focused=document.activeElement;
 const focus=node.contains?.(focused)?focused?.dataset:null;
 node.innerHTML=html;
 node._holdingsMarkup=html;
 if(focus?.action&&focus?.code){
  [...node.querySelectorAll('button[data-action]')].find(button=>
   button.dataset.action===focus.action&&button.dataset.code===focus.code)?.focus({preventScroll:true});
 }
}
function oneLotEconomics(lot,blocked){
 if(!lot)return '';
 const limit=blocked&&lot.binding_constraint?` · 最紧额度 ${lot.binding_constraint}`:'';
 return `按最高买入价估算，一手市值 ${money(lot.notional)} · 含费计划风险 ${money(lot.total_planned_risk)}${limit}`;
}
function entryEconomics(s){
 const lot=oneLotEconomics(s?.one_lot,!s?.max_buy_shares);
 if(s?.tested_quantity==null)return lot;
 const fees=s.estimated_costs_known
   ? `预计双边费用 止损 ${money(s.expected_stop_fees)} / 第一目标 ${money(s.expected_target_fees)}`
   : '双边费用待核，收益风险比按预留保守筛选';
 const rr=s.reward_risk==null?'待核':format(s.reward_risk,2);
 return [lot,`测算 ${format(s.tested_quantity,0)} 股/份`,fees,
         `预计退出滑点 止损 ${money(s.stop_slippage)} / 第一目标 ${money(s.target_slippage)}`,
         `风控预留基准 ${money(s.fee_reserve)} · 计入风险的费用和滑点 ${money(s.risk_cost_allowance)}`,
         `计划总风险 ${money(s.total_planned_risk)} · 全仓按第一目标退出的净收益风险比 ${rr}`].filter(Boolean).join(' · ');
}
function renderSizing(liveSizing=null){
 const rows=(liveSizing??STORE.risk.sizing).map(p=>tr([
   escapeHtml(p.name),val(p.code),p.price===null?'—':format(p.price,3),planCell(p.levels),
   p.max_buy_shares===null?pill('暂无有效计算'):p.max_buy_shares===0?pill('V1条件未通过','danger'):`<strong>${format(p.max_buy_shares,0)}股/份</strong>`,
   `<span class="muted">${escapeHtml(p.reason||'')}</span>${p.tested_quantity!=null||p.one_lot?`<p class="tip">${escapeHtml(entryEconomics(p))}</p>`:''}`]));
 $('sizing-table').innerHTML=table(['证券','代码','快照价','参考止盈止损','最多新增股数','计算说明'],rows);
}
function plotCandlestickSvg(bars, opts = {}) {
 if (!bars || bars.length < 2) return '';
 const title = opts.title || '日K线';
 const levels = opts.levels || null;
 const showMa10 = opts.showMa10 !== false;
 const fixedStop = levels?.stop_only === true;
 const lines = levels ? [
  { v: levels.stop_loss, text: (fixedStop ? '固定止损 ' : '止损 ') + priceText(levels.stop_loss), color: '#bf4c59' },
  { v: levels.take_profit_1, text: '止盈① ' + priceText(levels.take_profit_1), color: '#158b70' },
  { v: levels.take_profit_2, text: '止盈② ' + priceText(levels.take_profit_2), color: '#467bb8' },
  { v: levels.reference, text: '参考价 ' + priceText(levels.reference), color: '#8d99a9' },
 ].filter(line => Number.isFinite(line.v)) : [];
 const pricePool = [];
 for (const b of bars) {
  if (Number.isFinite(b.low)) pricePool.push(b.low);
  if (Number.isFinite(b.high)) pricePool.push(b.high);
  for (const k of ['ma5', 'ma10', 'ma20']) if (Number.isFinite(b[k])) pricePool.push(b[k]);
 }
 for (const l of lines) pricePool.push(l.v);
 let low = Math.min(...pricePool), high = Math.max(...pricePool);
 let range = high - low || 1;
 low -= range * 0.06; high += range * 0.06; range = high - low;
 const maxVol = Math.max(...bars.map(b => Number(b.volume) || 0), 1);

 const W = 900, H = 310, L = 56, R = lines.length ? 150 : 22, T = 16, priceH = 198, volGap = 14, volH = 58;
 const volTop = T + priceH + volGap, volBot = volTop + volH;
 const plotW = W - L - R;
 const step = plotW / bars.length;
 const candleW = Math.max(2, Math.min(9, step * 0.66));
 const cx = i => L + (i + 0.5) * step;
 const py = v => T + priceH - (v - low) / range * priceH;
 const vy = v => volBot - (Math.max(0, v) / maxVol) * volH;

 const last = bars.at(-1);
 const maText = [
  Number.isFinite(last.ma5) ? `<span class="kline-ma5">MA5 ${format(last.ma5, 2)}</span>` : '',
  showMa10 && Number.isFinite(last.ma10) ? `<span class="kline-ma10">MA10 ${format(last.ma10, 2)}</span>` : '',
  Number.isFinite(last.ma20) ? `<span class="kline-ma20">MA20 ${format(last.ma20, 2)}</span>` : '',
 ].filter(Boolean).join(' ');
 const ohlcText = `开 ${format(last.open, 2)} · 高 ${format(last.high, 2)} · 低 ${format(last.low, 2)} · 收 ${format(last.close, 2)}`;

 let svg = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="${escapeHtml(title)}">`;
 for (let k = 0; k < 5; k++) {
  const v = low + range * k / 4, yy = py(v);
  svg += `<line x1="${L}" x2="${W - R}" y1="${yy.toFixed(1)}" y2="${yy.toFixed(1)}" stroke="#e6ecf2"/>`;
  svg += `<text x="${L - 6}" y="${(yy + 4).toFixed(1)}" text-anchor="end" fill="#8190a1" font-size="10">${format(v, 2)}</text>`;
 }
 svg += `<line x1="${L}" x2="${W - R}" y1="${volTop}" y2="${volTop}" stroke="#edf1f5"/>`;

 for (let i = 0; i < bars.length; i++) {
  const b = bars[i], x = cx(i);
  const up = b.close >= b.open;
  const col = up ? '#cf434b' : '#158f72';
  const yHi = py(b.high), yLo = py(b.low), yOp = py(b.open), yCl = py(b.close);
  const bodyTop = Math.min(yOp, yCl), bodyH = Math.max(1.2, Math.abs(yCl - yOp));
  svg += `<line x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${yHi.toFixed(1)}" y2="${yLo.toFixed(1)}" stroke="${col}" stroke-width="1"/>`;
  svg += `<rect x="${(x - candleW / 2).toFixed(1)}" y="${bodyTop.toFixed(1)}" width="${candleW.toFixed(1)}" height="${bodyH.toFixed(1)}" fill="${col}"/>`;
  const vh = Math.max(1, volBot - vy(b.volume || 0));
  svg += `<rect x="${(x - candleW / 2).toFixed(1)}" y="${(volBot - vh).toFixed(1)}" width="${candleW.toFixed(1)}" height="${vh.toFixed(1)}" fill="${col}" fill-opacity="0.62"/>`;
 }

 const drawMa = (key, color) => {
  const pts = [];
  for (let i = 0; i < bars.length; i++) {
   if (Number.isFinite(bars[i][key])) pts.push(`${cx(i).toFixed(1)},${py(bars[i][key]).toFixed(1)}`);
  }
  if (pts.length >= 2) svg += `<polyline fill="none" stroke="${color}" stroke-width="1.5" points="${pts.join(' ')}"/>`;
 };
 drawMa('ma5', '#d99326');
 if (showMa10) drawMa('ma10', '#3b7dd8');
 drawMa('ma20', '#8c56b8');

 for (const line of lines) {
  const yy = py(line.v);
  svg += `<line x1="${L}" y1="${yy.toFixed(1)}" x2="${W - R}" y2="${yy.toFixed(1)}" stroke="${line.color}" stroke-dasharray="5,4" stroke-width="1.5"/>`;
  svg += `<circle cx="${W - R}" cy="${yy.toFixed(1)}" r="2.8" fill="${line.color}"/>`;
  svg += `<text x="${W - R + 8}" y="${(yy + 4).toFixed(1)}" font-size="11" font-weight="700" fill="${line.color}">${escapeHtml(line.text)}</text>`;
 }

 const mid = bars[Math.floor(bars.length / 2)];
 svg += `<text x="${L}" y="${H - 6}" font-size="10" fill="#7c8d9f">${escapeHtml(bars[0].date)}</text>`;
 if (mid) svg += `<text x="${cx(Math.floor(bars.length / 2)).toFixed(1)}" y="${H - 6}" text-anchor="middle" font-size="10" fill="#7c8d9f">${escapeHtml(mid.date)}</text>`;
 svg += `<text x="${W - R}" y="${H - 6}" text-anchor="end" font-size="10" fill="#7c8d9f">${escapeHtml(last.date)}</text></svg>`;
 return `<div class="kline-card"><div class="kline-head"><div><strong>${escapeHtml(title)}</strong> ${maText}</div><span class="kline-ohlc">${escapeHtml(ohlcText)}</span></div>${svg}</div>`;
}
function plotDualKlines(daily, weekly, levels, fallbackHistory) {
 if (!daily || daily.length < 2) return plot(fallbackHistory, levels);
 const dailyHtml = plotCandlestickSvg(daily, { title: `日K线（近${daily.length}日）`, levels, showMa10: true });
 const weeklyHtml = (weekly && weekly.length >= 4)
  ? plotCandlestickSvg(weekly, { title: `周K线（近${weekly.length}周）`, levels: null, showMa10: false })
  : '';
 return `<div class="kline-stack">${dailyHtml}${weeklyHtml}</div>`;
}
function renderStockDiagnosis(diag, meta = {}) {
 const box = $('stock-diagnosis-card');
 if (!box) return;
 if (!diag || !diag.short_term) { box.innerHTML = ''; return; }
 const st = diag.short_term, mt = diag.medium_term || {}, f = diag.fundamentals || {};
 const scoreCls = s => s >= 80 ? 'diag-high' : s >= 65 ? 'diag-mid' : s >= 50 ? 'diag-warn' : 'diag-low';
 const renderParts = parts => (parts || []).map(p =>
  `<li><span>${escapeHtml(p.label)}</span><b>${p.score}/${p.max}</b><small>${escapeHtml(p.detail || '')}</small></li>`
 ).join('');
 const valTags = [];
 if (Number.isFinite(f.pe_ttm)) valTags.push(`PE(TTM) ${format(f.pe_ttm, 1)}`);
 if (Number.isFinite(f.pb)) valTags.push(`PB ${format(f.pb, 2)}`);
 if (Number.isFinite(f.market_cap_yi)) valTags.push(`总市值 ${format(f.market_cap_yi, 1)}亿`);
 if (f.report_period) valTags.push(`财报期 ${f.report_period}`);

 let fundGrid = '';
 if (f.available) {
  const items = [
   ['ROE（净资产收益率）', Number.isFinite(f.roe) ? format(f.roe, 2) + '%' : '—', Number.isFinite(f.roe) && f.roe >= 15 ? '高盈利质量' : Number.isFinite(f.roe) && f.roe >= 8 ? '盈利尚可' : '盈利偏弱'],
   ['销售毛利率', Number.isFinite(f.gross_margin) ? format(f.gross_margin, 2) + '%' : '—', Number.isFinite(f.gross_margin) && f.gross_margin >= 35 ? '较强定价权' : '竞争型毛利'],
   ['净利润增速', Number.isFinite(f.profit_yoy) ? (f.profit_yoy >= 0 ? '+' : '') + format(f.profit_yoy, 1) + '%' : '—', Number.isFinite(f.prev_profit_yoy) ? `上期 ${f.prev_profit_yoy >= 0 ? '+' : ''}${format(f.prev_profit_yoy, 1)}%` : (f.net_profit_text || '同比')],
   ['营收增速', Number.isFinite(f.revenue_yoy) ? (f.revenue_yoy >= 0 ? '+' : '') + format(f.revenue_yoy, 1) + '%' : '—', f.revenue_text ? `营收 ${f.revenue_text}` : '同比'],
   ['现金流 / 净利', Number.isFinite(f.cashflow_to_profit) ? format(f.cashflow_to_profit, 2) : '—', Number.isFinite(f.cashflow_to_profit) ? (f.cashflow_to_profit >= 0.8 ? '利润含金量高' : f.cashflow_to_profit >= 0.4 ? '含金量一般' : '关注回款压力') : '待核验'],
   ['资产负债率', Number.isFinite(f.debt_ratio) ? format(f.debt_ratio, 1) + '%' : '—', Number.isFinite(f.debt_ratio) ? (f.debt_ratio <= 40 ? '财务稳健' : f.debt_ratio <= 65 ? '杠杆适中' : '负债偏高') : '待核验'],
  ];
  fundGrid = `<div class="diag-fund-wrap"><div class="diag-fund-head"><strong>基本面体检</strong><span>${escapeHtml(valTags.join(' · '))}</span>${mt.fundamental_score != null ? `<b>${mt.fundamental_score}/50分</b>` : ''}</div><div class="diag-fund-grid">${items.map(([k, v, sub]) => `<div class="diag-fund-item"><small>${escapeHtml(k)}</small><strong>${escapeHtml(v)}</strong><span>${escapeHtml(sub)}</span></div>`).join('')}</div></div>`;
 } else if (valTags.length) {
  fundGrid = `<p class="tip">${escapeHtml(valTags.join(' · '))} · ${escapeHtml(f.reason || '')}</p>`;
 }
 box.innerHTML = `<div class="diag-horizons">
  <article class="diag-box ${scoreCls(st.score)}">
   <div class="diag-box-top"><span>${escapeHtml(st.horizon)}</span><b class="diag-grade">${escapeHtml(st.grade)}级</b></div>
   <div class="diag-score-row"><strong>${st.score}</strong><span>/ 100</span></div>
   <p>${escapeHtml(st.verdict)}</p>
   <ul class="diag-part-list">${renderParts(st.parts)}</ul>
  </article>
  <article class="diag-box ${scoreCls(mt.score)}">
   <div class="diag-box-top"><span>${escapeHtml(mt.horizon || '中线 · 3~12个月')}</span><b class="diag-grade">${escapeHtml(mt.grade || '—')}级</b></div>
   <div class="diag-score-row"><strong>${mt.score ?? '—'}</strong><span>/ 100</span></div>
   <p>${escapeHtml(mt.verdict || '')}</p>
   <ul class="diag-part-list">${renderParts(mt.parts)}</ul>
  </article>
 </div>${fundGrid}<p class="tip">${escapeHtml(diag.disclaimer || '')}</p>`;
}
let PULSE_BUSY = false, CURRENT_CAL_MONTH = null;
function renderMarketPulse(d) {
 const body = $('pulse-body'), idxBox = $('pulse-indices'), pill = $('pulse-score-pill'), moatPill = $('pulse-moat-pill'), meta = $('pulse-meta');
 if (!body || !idxBox) return;
 if (!d || !d.valid) {
  body.innerHTML = `<p class="tip">${escapeHtml(d?.error || '暂时无法获取大盘情绪数据，点击右上角重试。')}</p>`;
  if (pill) { pill.textContent = '待刷新'; pill.className = 'pill muted'; }
  return;
 }
 const tierCls = `pulse-tier-${d.tier || 'neutral'}`;
 if (pill) {
  pill.textContent = `温度 ${d.score} / 100 · 参考仓位 ≤${d.suggested_position_pct}%`;
  pill.className = 'pill ' + (d.score >= 60 ? '' : d.score < 45 ? 'danger' : 'muted');
 }
 if (meta) {
  const t = holdingsTime(d.updated_at);
  meta.textContent = `${d.asof || ''} · 更新于 ${t ? t.split(' ').pop() : '—'} · ${d.source || ''}`;
 }
 const turnTxt = Number.isFinite(d.turnover_wan_yi)
  ? `${format(d.turnover_wan_yi, 2)} 万亿` + (Number.isFinite(d.projected_turnover_wan_yi) && d.projected_turnover_wan_yi > d.turnover_wan_yi * 1.05 ? ` (预估${format(d.projected_turnover_wan_yi, 2)})` : '')
  : '—';
 const advDecTxt = (d.advancing != null && d.declining != null) ? `${d.advancing} : ${d.declining}` : '—';
 const upPctTxt = Number.isFinite(d.up_pct) ? `上涨占比 ${format(d.up_pct, 1)}%` : '待核验';
 const ztDtTxt = (d.limit_up != null && d.limit_down != null) ? `${d.limit_up} / ${d.limit_down}` : '—';
 const brParts = [];
 if (Number.isFinite(d.broken_rate_pct)) brParts.push(`炸板率 ${format(d.broken_rate_pct, 1)}%`);
 if (Number.isFinite(d.prev_zt_avg_pct)) brParts.push(`昨涨停今均 ${d.prev_zt_avg_pct >= 0 ? '+' : ''}${format(d.prev_zt_avg_pct, 2)}%`);
 const barsHtml = (d.breakdown || []).map(item => {
  const pctFill = Math.max(0, Math.min(100, (item.score / item.max) * 100));
  const barCls = pctFill >= 65 ? 'bar-hot' : pctFill >= 40 ? 'bar-mid' : 'bar-cold';
  return `<div class="pulse-bar-row"><div class="pulse-bar-meta"><span>${escapeHtml(item.label)} <small>${escapeHtml(item.detail || '')}</small></span><b>${item.score} / ${item.max}</b></div><div class="pulse-bar-track"><div class="pulse-bar-fill ${barCls}" style="width:${pctFill.toFixed(1)}%"></div></div></div>`;
 }).join('');
 const tg = d.tiered_gate;
 const tgTone = tg && ['good', 'watch', 'risk'].includes(tg.tone) ? tg.tone : 'muted';
 const gateHtml = tg && tg.label
  ? `<div class="gate-banner" data-tone="${tgTone}"><span class="gate-tag">三档市场闸门 · ${escapeHtml(tg.label)}</span><span class="gate-reason">${escapeHtml(tg.reason || '')}</span></div>`
  : '';
 body.innerHTML = `<div class="pulse-hero ${tierCls}">
  <div class="pulse-temp"><small>大盘情绪温度</small><div class="pulse-temp-num"><strong>${d.score}</strong><span>/ 100</span></div></div>
  <div class="pulse-verdict"><strong>${escapeHtml(d.headline || '')}</strong><small>综合趋势上限 ${d.trend_position_pct}% 与情绪温度 ${d.sentiment_position_pct}%，参考总仓位控制在 ${d.suggested_position_pct}% 以内</small></div>
 </div>${gateHtml}
 <div class="pulse-kpi-grid">
  <div class="pulse-kpi"><small>参考仓位上限</small><strong>${d.suggested_position_pct}%</strong><span>趋势 ${d.trend_position_pct}% / 情绪 ${d.sentiment_position_pct}%</span></div>
  <div class="pulse-kpi"><small>两市成交额</small><strong>${escapeHtml(turnTxt)}</strong><span>沪深实时合计</span></div>
  <div class="pulse-kpi"><small>涨跌家数</small><strong>${escapeHtml(advDecTxt)}</strong><span>${escapeHtml(upPctTxt)}</span></div>
  <div class="pulse-kpi"><small>涨停 / 跌停</small><strong>${escapeHtml(ztDtTxt)}</strong><span>${escapeHtml(brParts.join(' · ') || '全市场池')}</span></div>
 </div>
 <div class="pulse-bars">${barsHtml}</div>`;

 if (moatPill) {
  moatPill.textContent = `多头 ${d.bull_count ?? 0}/${d.total_indices ?? 4}`;
  moatPill.className = 'pill ' + ((d.bull_count || 0) >= 3 ? '' : (d.bull_count || 0) === 0 ? 'danger' : 'muted');
 }
 idxBox.innerHTML = (d.indices || []).map(idx => {
  if (!idx.valid) return `<article class="moat-card"><strong>${escapeHtml(idx.name)}</strong><p class="tip">${escapeHtml(idx.status || '暂不可用')}</p></article>`;
  const stCls = `moat-status-${idx.status_level || 'neutral'}`;
  const pctCls = idx.pct > 0 ? 'pnl-gain' : idx.pct < 0 ? 'pnl-loss' : '';
  const diffTxt = v => Number.isFinite(v) ? `(${v >= 0 ? '+' : ''}${format(v, 1)}%)` : '';
  return `<article class="moat-card ${stCls}">
   <div class="moat-top">
    <div><strong>${escapeHtml(idx.name)}</strong> <span class="moat-badge ${stCls}">${escapeHtml(idx.status)}</span></div>
    <div class="moat-price"><strong>${format(idx.price, 2)}</strong><span class="${pctCls}">${idx.pct != null ? (idx.pct >= 0 ? '+' : '') + format(idx.pct, 2) + '%' : '—'}</span></div>
   </div>
   <div class="moat-mom">20日动量 ${idx.momentum_20d_pct != null ? `<b class="${idx.momentum_20d_pct >= 0 ? 'pnl-gain' : 'pnl-loss'}">${idx.momentum_20d_pct >= 0 ? '+' : ''}${format(idx.momentum_20d_pct, 2)}%</b>` : '—'}</div>
   <div class="moat-metrics">
    <div><small>MA20生命线</small><b>${format(idx.ma20, 2)}</b><span>${escapeHtml(diffTxt(idx.ma20_diff_pct))}</span></div>
    <div><small>MA60牛熊线</small><b>${idx.ma60 != null ? format(idx.ma60, 2) : '—'}</b><span>${escapeHtml(diffTxt(idx.ma60_diff_pct))}</span></div>
    <div><small>量能态度</small><b>${idx.vol_ratio != null ? format(idx.vol_ratio, 2) : '—'} · ${escapeHtml(idx.vol_label || '—')}</b><span>相对20日均量</span></div>
   </div>
  </article>`;
 }).join('');
 if ($('pulse-note') && d.note) $('pulse-note').textContent = d.note;
}
async function refreshMarketPulse(force = false) {
 if (PULSE_BUSY || !$('pulse-body')) return;
 PULSE_BUSY = true;
 const btn = $('pulse-refresh');
 if (btn && force) { btn.disabled = true; btn.textContent = '刷新中…'; }
 try {
  const d = await api('/api/market-pulse' + (force ? '?refresh=1' : ''));
  renderMarketPulse(d);
  if (force) showToast(d?.valid ? `大盘情绪已更新：${d.score}/100` : '大盘情绪暂不可用', !d?.valid);
 } catch (e) {
  if (force) showToast('刷新大盘情绪失败：' + e.message, true);
 } finally {
  PULSE_BUSY = false;
  if (btn) { btn.disabled = false; btn.textContent = '↻ 刷新情绪'; }
 }
}
function renderEventCalendar(d) {
 const listEl = $('calendar-list'), statsEl = $('calendar-stats'), monthEl = $('calendar-month-label'), banner = $('calendar-near-banner');
 if (!listEl || !d) return;
 CURRENT_CAL_MONTH = d.month;
 if (monthEl) monthEl.textContent = d.month || '—';
 if ($('calendar-prev')) $('calendar-prev').dataset.month = d.prev_month || '';
 if ($('calendar-next')) $('calendar-next').dataset.month = d.next_month || '';
 if (statsEl) {
  statsEl.innerHTML = `<div><small>本月共</small><strong>${d.total_count} 项</strong></div><div><small>高风险事件</small><strong class="pnl-gain">${d.high_risk_count} 项</strong></div><div><small>待发生 / 已过</small><strong>${d.upcoming_count} / ${d.passed_count}</strong></div>`;
 }
 if (banner) {
  const near = d.near_high_risk || [];
  banner.hidden = !near.length;
  banner.innerHTML = near.length
   ? '<strong>临近高风险事件预警：</strong>' + near.map(e => `${escapeHtml(e.countdown)}（${escapeHtml(e.date)} ${escapeHtml(e.weekday)} ${escapeHtml(e.time)}）${escapeHtml(e.title)}`).join(' ｜ ')
   : '';
 }
 listEl.innerHTML = (d.events || []).map(ev => {
  const riskCls = ev.risk === 'high' ? 'cal-risk-high' : 'cal-risk-med';
  const cdCls = ev.passed ? 'cal-cd-passed' : (ev.risk === 'high' && ev.delta_days <= 4 ? 'cal-cd-urgent' : 'cal-cd-soon');
  let postHtml = `<span class="muted">${escapeHtml(ev.post_market_status || '未发生')}</span>`;
  if (ev.post_market && Number.isFinite(ev.post_market.sh_pct)) {
   const p = ev.post_market.sh_pct;
   postHtml = `<b class="${p > 0 ? 'pnl-gain' : p < 0 ? 'pnl-loss' : ''}">${p >= 0 ? '+' : ''}${format(p, 2)}%</b> <small class="muted">(${escapeHtml(ev.post_market.trade_date)})</small>`;
  }
  return `<article class="cal-card ${riskCls}${ev.passed ? ' is-passed' : ''}">
   <div class="cal-card-top">
    <div class="cal-time"><span class="cal-cd ${cdCls}">${escapeHtml(ev.countdown)}</span><span>${escapeHtml(ev.date)} ${escapeHtml(ev.weekday)} ${escapeHtml(ev.time)}</span></div>
    <div class="cal-tags"><span class="cal-tag ${riskCls}">${escapeHtml(ev.risk_label)}</span><span class="cal-tag cal-cat">${escapeHtml(ev.category)}</span></div>
   </div>
   <h4>${escapeHtml(ev.title)}</h4>
   <p>${escapeHtml(ev.impact)}</p>
   <div class="cal-foot"><span>事件后一交易日上证</span><span>${postHtml}</span></div>
  </article>`;
 }).join('') || '<p class="tip">该月暂无核心事件记录。</p>';
}
async function refreshEventCalendar(month = null) {
 if (!$('calendar-list')) return;
 try {
  const qs = month ? `?month=${encodeURIComponent(month)}` : '';
  const d = await api('/api/event-calendar' + qs);
  renderEventCalendar(d);
 } catch (e) {
  if ($('calendar-list')) $('calendar-list').innerHTML = `<p class="tip">事件日历读取失败：${escapeHtml(e.message)}</p>`;
 }
}
function plot(data,levels){
 if(!data||data.length<2)return '历史行情不足';
 const values=data.map(x=>Number(x.close));
 const fixedStop=levels?.stop_only===true;
 const lines=levels?[{v:levels.stop_loss,text:(fixedStop?'固定止损 ':'止损 ')+priceText(levels.stop_loss),color:'#bf4c59'},
 {v:levels.take_profit_1,text:'止盈① '+priceText(levels.take_profit_1),color:'#158b70'},
 {v:levels.take_profit_2,text:'止盈② '+priceText(levels.take_profit_2),color:'#467bb8'},
 {v:levels.reference,text:'参考价 '+priceText(levels.reference),color:'#8d99a9'}].filter(line=>Number.isFinite(line.v)):[];
 const bounded=values.concat(lines.map(x=>x.v).filter(Number.isFinite));
 let low=Math.min(...bounded),high=Math.max(...bounded);let range=high-low||1;low-=range*.075;high+=range*.075;range=high-low;
 const W=900,H=300,L=55,R=153,T=18,B=30;
 const y=v=>H-B-(v-low)/range*(H-T-B), x=i=>L+i*(W-L-R)/(values.length-1);
 const pts=values.map((v,i)=>`${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ');
 const chartLabel=fixedStop?'最近历史日线收盘走势及固定止损':'最近历史日线收盘走势及关键价位';
 let markup=`<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="${chartLabel}">`;
 for(let k=0;k<5;k++){let v=low+range*k/4;let yy=y(v);markup+=`<line x1="${L}" x2="${W-R}" y1="${yy}" y2="${yy}" stroke="#e4eaf0"/><text x="${L-5}" y="${yy+4}" text-anchor="end" fill="#8290a0" font-size="10">${format(v,2)}</text>`}
 for(const line of lines){let yy=y(line.v);markup+=`<line x1="${L}" y1="${yy}" x2="${W-R}" y2="${yy}" stroke="${line.color}" stroke-dasharray="6,5" stroke-width="1.8"/><circle cx="${W-R}" cy="${yy}" r="3" fill="${line.color}"/><text x="${W-R+10}" y="${yy+4}" font-size="12" font-weight="700" fill="${line.color}">${escapeHtml(line.text)}</text>`}
 markup+=`<polyline fill="none" stroke="#28475a" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" points="${pts}"/><circle cx="${x(values.length-1)}" cy="${y(values.at(-1))}" r="4" fill="#1b9784"/><text x="${L}" y="${H-9}" font-size="11" fill="#788a9e">起 ${escapeHtml(data[0].date)}</text><text x="${W-R}" y="${H-9}" text-anchor="end" font-size="11" fill="#788a9e">截至 ${escapeHtml(data.at(-1).date)}</text></svg>`;
 return markup;
}
function levelCards(l){if(!l)return '<p class="tip">'+(STORE?.config?.strategy_v1?.enabled?'固定计划待补：新候选请先生成V1形态计划，旧仓请记录实际退出计划。':'尚不能生成关键价位，需要行情或手动输入参考价格。')+'</p>';
 if(l.stop_only===true)return `<div class="level-cards"><div class="level-card stop"><small>固定止损</small><strong>${priceText(l.stop_loss)}</strong><span>已锁定</span></div></div>`;
 return `<div class="level-cards"><div class="level-card"><small>分析参考价</small><strong>${priceText(l.reference)}</strong><span>${escapeHtml(l.reference_source)}</span></div><div class="level-card stop"><small>止损参考</small><strong>${priceText(l.stop_loss)}</strong><span>${escapeHtml(l.stop_source)}</span></div><div class="level-card tp"><small>第一止盈</small><strong>${priceText(l.take_profit_1)}</strong><span>${escapeHtml(l.tp1_source)}</span></div><div class="level-card tp2"><small>第二止盈</small><strong>${priceText(l.take_profit_2)}</strong><span>${escapeHtml(l.tp2_source)}</span></div></div>`;
}
let analysisSerial=0;
async function runAnalysis(code,mode='live'){
 const reqId=++analysisSerial;
 const stock=STORE.watchlist.find(p=>p.code===code);$('analysis-title').textContent=(stock?.name||code)+' · 读取历史日线中…';
 $('analysis-badge').textContent='加载中';$('chart-area').textContent='正在获取行情数据…';if($('stock-diagnosis-card'))$('stock-diagnosis-card').innerHTML='<p class="tip">正在拉取日K/周K与最新基本面体检…</p>';$('chan-status').textContent='正在计算历史缠论结构…';if($('chan-points'))$('chan-points').innerHTML='';$('chan-plain').innerHTML='<div class="chan-placeholder">正在识别最近分型、笔与中枢结构…</div>';$('chan-chart').innerHTML='';$('chan-metrics').innerHTML='';$('analysis-metrics').innerHTML='';$('analysis-levels').innerHTML='';renderTechnical(null,null);renderSignalReview(null);renderSwing(null);
 if(location.hash!=='#watch')history.pushState(null,'','#watch');
 showSection('watch',false);
 document.getElementById('analyze-panel').scrollIntoView({behavior:'smooth',block:'center'});
 try{
 const d=await api(`/api/analyze/${encodeURIComponent(code)}?mode=${mode}`);
 if(reqId!==analysisSerial)return;
 $('analysis-title').textContent=`${d.name} · ${d.code} | ${d.score['日期']}`;
 $('analysis-badge').textContent=mode==='demo'?'演示数据':`${d.asset_type==='etf'?'ETF':d.asset_type==='convertible'?'转债':'股票'}日K/周K · ${d.chan?.raw_count??0}根 · ${d.analysis_window?.label||'最近1年'}`;
 renderStockDiagnosis(d.diagnosis, d);
 $('chart-area').innerHTML=plotDualKlines(d.ohlcv_daily,d.ohlcv_weekly,d.levels,d.history);
 $('analysis-levels').innerHTML=levelCards(d.levels)+(STORE.watchlist.some(x=>x.code===d.code)||STORE.config.positions.some(x=>x.code===d.code)?`<button class="btn small ghost" data-action="plan" data-code="${d.code}">✎ 设置/锁定关键价位</button>`:'<p class="tip">每日候选需先加入手动自选池，才可锁定分析价位。</p>');
 let fields=[['最近收盘',d.score['收盘']],['涨跌幅',pct(d.score['涨跌幅%'])],['趋势评分',d.score['观察评分']+'/100'],['5日均线',d.score.MA5],['20日均线',d.score.MA20],['量比(相对5日)',d.score['量比5日']],['20日新高',d.score['20日突破']]];
 $('analysis-metrics').innerHTML=fields.map(x=>`<div class="metric-mini"><small>${escapeHtml(x[0])}</small><strong>${escapeHtml(x[1]??'—')}</strong></div>`).join('');
 renderSwing(d.swing);renderTechnical(d.technical,d.integrated,{mode:d.mode,code:d.code});renderSignalReview(d.signal_review);
 renderChan(d.chan,{mode:d.mode,code:d.code});
 $('analysis-note').textContent=(d.analysis_window?`${d.analysis_window.label}：${d.analysis_window.start} 至 ${d.analysis_window.data_end||d.analysis_window.end}。`:'')+d.disclaimer+'。'+d.score['说明']+'。止盈止损都是研究参考线，不是交易委托。';
 }catch(e){if(reqId!==analysisSerial)return;if($('stock-diagnosis-card'))$('stock-diagnosis-card').innerHTML='';renderSwing({label:'数据不足，先观望',summary:e.message,checks:[],levels:{},note:'未形成有效分析。'});$('analysis-badge').textContent='失败';$('chart-area').textContent=e.message;$('chan-plain').innerHTML='<div class="chan-placeholder">无法形成买卖观察结论：'+escapeHtml(e.message)+'</div>';renderTechnical({valid:false,reason:e.message},null);renderSignalReview(null);showToast(e.message,true);}
}
function editTradePlan(code){
 const position=STORE.config.positions.find(p=>p.code===code&&Number(p.quantity)>0),watch=STORE.watchlist.find(p=>p.code===code),prior=STORE.config.trade_plans?.[code];
 const stopOnly=prior?.stop_only===true;
 const f=$('plan-form');f.reset();planSuggestionSerial++;if(f.elements.exit_suggestion_token)f.elements.exit_suggestion_token.value='';f.elements.code.value=code;f.elements.prepared_id.value=prior?.prepared_id||'';
 for(const key of ['buy_date','actual_entry','initial_quantity','tp1_sold_quantity'])f.elements[key].disabled=false;
 for(const key of ['entry_price','stop_loss','take_profit_1','take_profit_2','signal_date','trigger_price','resistance_price','buy_date','actual_entry','initial_quantity','tp1_sold_quantity'])f.elements[key].value=prior?.[key]??'';
 f.elements.sector.value=prior?.sector||position?.sector||'';
 f.elements.legacy_exit_only.checked=Boolean(position&&(prior?.legacy_exit_only??true));f.elements.legacy_exit_only.disabled=!position;
 for(const key of ['fundamentals_ok','event_clear','corporate_action_clear','resistance_clear'])f.elements[key].checked=prior?.review?.[key]===true;
 $('plan-title').textContent=`${position?.name||watch?.name||code}（${code}）：V1固定计划`;
 $('plan-description').textContent=position?'有持仓的证券可单独保存固定止损，也可填写完整退出计划。真实成交信息未知可留空。':'新开仓必须先生成后端核验的固定计划，再逐项人工复核；形态未通过不能仅手填价位放行。';
 $('plan-setup').textContent=stopOnly?`已锁定固定止损 ${priceText(prior.stop_loss)}。`:
  prior?'已有固定计划；保存修改仍须由后端校验止损、版本和准备记录。':'尚未生成V1固定计划。系统不会按成本百分比补造旧仓止损。';
 $('plan-setup').className='signal-note';updatePlanMode();
 if($('plan-suggest'))$('plan-suggest').hidden=!position;
 if($('plan-manual'))$('plan-manual').hidden=!position;
 $('plan-prepare').hidden=!!position;
 if($('plan-reference-label'))$('plan-reference-label').textContent=position?'剩余仓位参考价（非实际买入价）':'允许最高成交价 Ecap（元）';
 const stopSave=$('plan-stop-save');
 if(stopSave){stopSave.hidden=!position||Boolean(prior&&!stopOnly);stopSave.disabled=false;}
 if($('plan-save')){$('plan-save').disabled=false;$('plan-save').textContent=stopOnly?'保存完整退出计划':prior?'保存原固定计划':'采用系统建议并保存';}if($('plan-suggest'))$('plan-suggest').disabled=false;
 $('plan-dialog').showModal();
 if(position&&!prior)loadExitSuggestion(code);
 
}
function updatePlanMode(){const f=$('plan-form'),legacy=f.elements.legacy_exit_only.checked,held=STORE?.config?.positions?.some(p=>p.code===f.elements.code.value&&Number(p.quantity)>0);for(const key of ['entry_price','stop_loss','take_profit_1','take_profit_2','trigger_price','signal_date'])f.elements[key].readOnly=!legacy;f.elements.stop_loss.readOnly=!legacy&&!held;f.elements.signal_date.required=!legacy;f.elements.trigger_price.required=!legacy;if(f.elements.sector)f.elements.sector.required=!legacy;if(!legacy&&f.elements.exit_suggestion_token)f.elements.exit_suggestion_token.value='';}
async function loadExitSuggestion(code){
 const f=$('plan-form'),serial=++planSuggestionSerial,button=$('plan-suggest'),save=$('plan-save');
 const stopSave=$('plan-stop-save');
 if(!f.elements.legacy_exit_only.checked)return;
 for(const key of ['buy_date','actual_entry','initial_quantity','tp1_sold_quantity'])f.elements[key].disabled=true;
 if(f.elements.exit_suggestion_token)f.elements.exit_suggestion_token.value='';
 if(button)button.disabled=true;if(save)save.disabled=true;if(stopSave)stopSave.disabled=true;
 $('plan-setup').className='signal-note';$('plan-setup').textContent='正在读取已核验的最新完整日线，生成剩余仓位退出草案…';
 try{
  const s=await api('/api/exit-suggestion/'+encodeURIComponent(code));
  if(serial!==planSuggestionSerial||f.elements.code.value!==code||!f.elements.legacy_exit_only.checked)return;
  EXIT_SUGGESTIONS[code]=s;
  for(const key of ['buy_date','actual_entry','initial_quantity','tp1_sold_quantity'])f.elements[key].disabled=!s.preserved;
  if(!s.valid){$('plan-setup').className='signal-note blocked';$('plan-setup').textContent=(s.reason||'完整日线尚未核验')+'。后台正在补取；稍后点击“刷新系统建议”。也可手动录入已核验价位。';return;}
  if(s.preserved&&s.status==='stop_only'){
   f.elements.stop_loss.value=s.plan?.stop_loss??'';
   $('plan-setup').textContent=`已锁定固定止损 ${priceText(s.plan?.stop_loss)}。`;
   if(save){save.disabled=false;save.textContent='保存完整退出计划';}
   return;
  }
  for(const key of ['entry_price','stop_loss','take_profit_1','take_profit_2'])f.elements[key].value=s.plan[key]??'';
  if(f.elements.exit_suggestion_token)f.elements.exit_suggestion_token.value=s.preserved?'':(s.suggestion_token||'');
  for(const key of ['entry_price','stop_loss','take_profit_1','take_profit_2'])f.elements[key].readOnly=!s.preserved;
  const stress=s.planned_stress==null?'':`；现有全部数量计划压力约 ${money(s.planned_stress)} 元`;
  const width=s.stop_distance_pct==null?'':`；止损距离 ${Number(s.stop_distance_pct).toFixed(2)}%`;
  $('plan-description').textContent=s.preserved?'保留已锁定的原止损与目标；系统不会随行情下移止损。':s.adoptable?'已自动填入系统退出草案，核对后单击“采用系统建议并保存”即可锁定；分批退出目标不代表该笔整体盈利或回本；不补造真实成交日期或价格，不产生新增买入额度。':'暂无适合1～2周周期的可采用近端方案。下方四价仅为远端结构研究草案；优先减仓复核或等待结构，不为凑6%强行抬高止损。';
  $('plan-setup').className='signal-note'+(s.warnings?.length?' blocked':'');
  const manualStop=!s.preserved&&stopSave&&!stopSave.hidden?'如要单独设置止损，请点“手动调整”后填写。':'';
  $('plan-setup').textContent=`${s.preserved?'已有固定计划保持原价':'完整日线 '+s.asof+'；'+s.plan.suggestion_method}${width}${stress}。${(s.warnings||[]).join('；')}${manualStop}`;
  if(save){save.disabled=!s.preserved&&!s.adoptable;save.textContent=s.preserved?'保存原固定计划':s.adoptable?'采用系统建议并保存':'远端结构参考，暂不可采用';}
 }catch(e){if(serial===planSuggestionSerial){$('plan-setup').className='signal-note blocked';$('plan-setup').textContent='建议读取失败：'+e.message+'。请刷新系统建议，或手动录入已核验价位。';}}
 finally{if(serial===planSuggestionSerial){if(button)button.disabled=false;if(stopSave)stopSave.disabled=f.elements.stop_loss.readOnly===true;}}
}
function enableManualExitPlan(){
 const f=$('plan-form');if(!f.elements.legacy_exit_only.checked)return;
 for(const key of ['buy_date','actual_entry','initial_quantity','tp1_sold_quantity'])f.elements[key].disabled=false;
 planSuggestionSerial++;if(f.elements.exit_suggestion_token)f.elements.exit_suggestion_token.value='';
 for(const key of ['entry_price','stop_loss','take_profit_1','take_profit_2'])f.elements[key].readOnly=false;
 if($('plan-save')){$('plan-save').disabled=false;$('plan-save').textContent='保存手动固定计划';}
 if($('plan-stop-save'))$('plan-stop-save').disabled=false;
 if($('plan-suggest'))$('plan-suggest').disabled=false;
 $('plan-setup').textContent='手动调整模式：请按已核验依据填写。已有固定止损不能下移；未保存前仍是草案。';
}
async function prepareTradePlan(){
 const f=$('plan-form'),code=f.elements.code.value,b=$('plan-prepare');b.disabled=true;$('plan-setup').textContent='正在核验已完成日线与市场闸门…';
 try{const d=await api('/api/strategy/prepare/'+encodeURIComponent(code),'POST',{}),setup=d.setup||{},levels=setup.levels||setup;
  $('plan-setup').className='signal-note'+(d.ok?'':' blocked');
  const reasons=d.blockers||setup.blockers||[];$('plan-setup').textContent=d.ok?'形态与固定价格已准备。人工核验通过后方可保存；成交前仍须重新核对预算及报价。':'未通过：'+reasons.map(noteText).join('；');
  if(!d.ok){f.elements.prepared_id.value='';showToast('V1固定计划未通过：'+reasons.map(noteText).join('；'),true);return;}
  const values={entry_price:levels.entry_price??levels.entry_cap??levels.ecap??setup.entry_cap,stop_loss:levels.stop_loss??levels.initial_stop??setup.stop_loss,take_profit_1:levels.take_profit_1??levels.tp1,take_profit_2:levels.take_profit_2??levels.tp2,signal_date:setup.signal_date??levels.signal_date,trigger_price:setup.trigger_price??levels.trigger_price};
  for(const [key,value] of Object.entries(values))f.elements[key].value=value??'';
  f.elements.prepared_id.value=d.prepared_id||'';f.elements.legacy_exit_only.checked=false;updatePlanMode();
 }catch(e){$('plan-setup').textContent='准备失败：'+e.message;showToast('V1计划准备失败：'+e.message,true);}finally{b.disabled=false;}
}
async function saveTradePlan(e){e.preventDefault();const f=e.target;
 if(f.elements.legacy_exit_only.checked&&f.elements.exit_suggestion_token?.value){
  const button=$('plan-save');if(button)button.disabled=true;
  try{const result=await api('/api/exit-suggestion/'+encodeURIComponent(f.elements.code.value)+'/adopt','POST',{suggestion_token:f.elements.exit_suggestion_token.value,sector:f.elements.sector.value.trim()});$('plan-dialog').close();await refresh();showToast(result.message);}
  catch(err){showToast('建议未保存：'+err.message,true);}finally{if(button)button.disabled=false;}
  return;
 }
 const data={code:f.elements.code.value,strategy_version:'1.0',prepared_id:f.elements.prepared_id.value,sector:f.elements.sector.value.trim(),legacy_exit_only:f.elements.legacy_exit_only.checked,review:{}};
 for(const k of ['entry_price','stop_loss','take_profit_1','take_profit_2','signal_date','trigger_price','resistance_price','buy_date','actual_entry','initial_quantity','tp1_sold_quantity'])if(f.elements[k].value!=='')data[k]=f.elements[k].value;
 for(const k of ['fundamentals_ok','event_clear','corporate_action_clear','resistance_clear'])data.review[k]=f.elements[k].checked;
 if(!data.legacy_exit_only&&!data.prepared_id){showToast('请先生成并通过V1固定计划核验',true);return;}
 try{const r=await api('/api/trade-plan','PUT',data);$('plan-dialog').close();await refresh();showToast(r.message||'固定计划已保存');}catch(err){showToast('计划保存失败：'+err.message,true);}}
async function saveProtectiveStop(event){
 const f=$('plan-form'),button=event.currentTarget,field=f.elements.stop_loss,code=f.elements.code.value;
 const stop=Number(field.value);
 if(button.disabled||button.hidden)return;
 if(field.readOnly||!Number.isFinite(stop)||stop<=0||!field.reportValidity()){
  showToast('请填写有效的固定止损价',true);
  return;
 }
 const serial=++planSuggestionSerial;
 const controls=[button,$('plan-save'),$('plan-suggest'),$('plan-manual')];
 const priorDisabled=controls.map(control=>control.disabled);
 controls.forEach(control=>{control.disabled=true;});
 try{
  const result=await api('/api/trade-plan/protective-stops','PUT',{stops:[{code,stop_loss:stop}]});
  if(result.ok!==true)throw Error(result.message||'服务器未确认保存');
  if(serial===planSuggestionSerial)$('plan-dialog').close();
  const refreshed=await refresh(),saved=STORE?.config?.trade_plans?.[code];
  if(!refreshed||saved?.stop_only!==true||Number(saved.stop_loss)!==stop){showToast('固定止损已保存，请刷新持仓确认显示',true);return;}
  showToast(result.message||'固定止损已保存');
 }catch(error){showToast('固定止损保存失败：'+error.message,true);}
 finally{if(serial===planSuggestionSerial)controls.forEach((control,i)=>{control.disabled=priorDisabled[i];});}
}
async function resetTradePlan(){const code=$('plan-form').elements.code.value;if(!confirm(`删除 ${code} 的固定计划？V1将暂停该证券新增；已有持仓风险可能变为待核验。`))return;try{const r=await api('/api/trade-plan/'+code,'DELETE');$('plan-dialog').close();await refresh();showToast(r.message);}catch(e){showToast(e.message,true)}}
function updateScanControls(){
 const pending=scanStarting||Boolean(scanJob?.running);
 $('live-scan').disabled=pending;
 $('job-message').textContent=pending?'扫描正在进行，完成后自动刷新…':
   (scanJob?.message||'尚未扫描').trim().slice(0,600);
}
async function scan(mode){
 if(scanStarting||scanJob?.running)return;
 scanStarting=true;
 updateScanControls();
 renderRanking();
 try{
  const result=await api('/api/scan','POST',{mode,top:150});
  scanJob=result.job;
 }catch(e){showToast(e.message,true);}
 finally{scanStarting=false;updateScanControls();renderRanking();}
 if(scanJob?.running)void pollScan();
}
async function pollScan(){
 if(scanStarting||scanPolling||!scanJob?.running)return;
 scanPolling=true;
 try{
  const job=await api('/api/job');
  if(job.running)return;
  // Keep the previous ranking hidden until the new state has loaded.
  if(!(await refresh()))return;
  scanJob=STORE?.job?.running?STORE.job:job;
  updateScanControls();
  renderRanking();
  if(!scanJob.running)showToast(job.returncode===0?'扫描结束，榜单已更新。':'扫描未完成，请查看扫描状态。',job.returncode!==0);
 }catch(e){$('job-message').textContent='暂时无法读取扫描状态，正在重试。';}
 finally{scanPolling=false;}
}
async function updateWatch(event){event.preventDefault();const f=event.target;try{await api('/api/watchlist','POST',{code:f.elements['code'].value.trim(),name:f.elements['name'].value.trim()});f.reset();await refresh();showToast('观察池更新成功');}catch(e){showToast(e.message,true)}}
async function updateRisk(event){event.preventDefault();const f=event.target;let obj={};for(const k of ['stop_stock','stop_etf','stop_convertible','tp1_pct','tp2_pct','per_trade_risk','max_position_pct','min_reward_risk','max_breakout_extension_pct'])obj[k]=Number(f.elements[k].value);try{const d=await api('/api/risk-settings','PUT',obj);savedForm(f);showToast(d.message);await refresh();}catch(e){showToast(e.message,true)}}
function clearPosition(){const f=$('position-form');f.reset();editCode=null;f.elements['code'].readOnly=false;$('position-form-title').textContent='增加/更新持仓记录';$('position-save').textContent='保存新持仓';}
async function updatePosition(event){event.preventDefault();const f=event.target;let obj={};for(const k of ['code','name','type','sector','theme','quantity','cost','baseline_price'])obj[k]=f.elements[k].value;try{const d=await api('/api/positions',editCode?'PUT':'POST',obj);clearPosition();showToast(d.message);await refresh();}catch(e){showToast(e.message,true)}}
async function updateAccount(e){e.preventDefault();try{const d=await api('/api/account','PUT',{cash:Number(e.target.elements['cash'].value)});savedForm(e.target);showToast(d.message);await refresh();}catch(e){showToast(e.message,true)}}
async function dynamicButton(e){const b=e.target.closest('[data-action]');if(!b)return;const {action,code}=b.dataset;if(action==='analyze')return STORE?runAnalysis(code,'live'):showToast('账户数据正在加载，请稍候');
 if(action==='plan')return editTradePlan(code);
 if(action==='promote-daily'){
  const x=DAILY?.strategies?.[dailyStrategy]?.candidates?.find(row=>row.code===code);if(!x)return;
  try{const r=await api('/api/watchlist','POST',{code,name:x.name});showToast(r.message);await refresh();}catch(e){showToast(e.message,true)}return;
 }
 if(action==='exclude-daily'){
  if(!confirm(`将 ${code} 从推荐股名单中排除？`))return;
  try{const r=await api('/api/daily-excludes','POST',{code});showToast(r.message);await refreshDailyObserve();}catch(e){showToast(e.message,true)}return;
 }
 if(action==='remove-watch'){const name=STORE.watchlist.find(x=>x.code===code)?.name||code;if(!confirm(`从观察池删除 ${name}（${code}）？持仓台账不变。`))return;try{const d=await api(`/api/watchlist/${code}`,'DELETE');await refresh();showToast(d.message);}catch(e){showToast(e.message,true)}}
 if(action==='level'){
 const name=STORE.watchlist.find(x=>x.code===code)?.name||code;const old=STORE.config.alert_levels.find(x=>x.code===code)||{};
 const lower=prompt(`${name}：跌破观察价（留空代表关闭）`,old.below??'');if(lower===null)return;
 const higher=prompt(`${name}：突破观察价（留空代表关闭）`,old.above??'');if(higher===null)return;
 try{const d=await api('/api/levels','PUT',{code,below:lower.trim(),above:higher.trim()});await refresh();showToast(d.message);}catch(e){showToast(e.message,true)}}
 if(action==='edit-position'){const p=STORE.config.positions.find(x=>x.code===code);if(!p)return;const f=$('position-form');$('position-editor').open=true;for(const k of ['code','name','type','sector','theme','quantity','cost','baseline_price'])f.elements[k].value=p[k]??'';f.elements['code'].readOnly=true;editCode=code;$('position-form-title').textContent='编辑持仓 '+p.name;$('position-save').textContent='保存更新';f.scrollIntoView({behavior:'smooth',block:'center'});}
 if(action==='remove-position'){if(!confirm(`将持仓 ${code} 从本地台账移除？必须自己同步现金，该操作不会在券商卖出。`))return;try{const d=await api(`/api/positions/${code}`,'DELETE');await refresh();showToast(d.message);}catch(e){showToast(e.message,true)}}
}
async function restoreDaily(e){
 e.preventDefault();const code=e.target.elements['code'].value.trim();
 try{const r=await api('/api/daily-excludes','DELETE',{code});showToast(r.message);e.target.reset();await refreshDailyObserve();}catch(e){showToast(e.message,true)}
}
function applyLiveAccountSnapshot(d){
 const r=d.risk;
 riskTier(r);
 const budget=Number(r.budget||STORE?.config?.max_additional_loss||0);
 const used=Number(r.used), stress=Number(r.existing_planned_stress);
 const equityValid=r.equity!==null&&r.equity!==undefined&&Number.isFinite(Number(r.equity));
 if(!equityValid)return false;
 const riskComplete=[r.remaining,r.used,r.existing_planned_stress,r.available_new_risk].every(v=>v!==null&&v!==undefined&&Number.isFinite(Number(v)));
 const strategyBlocked=(r.strategy?.blockers||[]).length>0;
 renderStrategy(STRATEGY,r);
 const verified=d.quote_health?.provider_timestamps_verified===true;
 const liveHoldings=(STORE?.config?.positions||[]).filter(p=>p.quantity>0);
 const liveAnchor=STORE?buildBrokerLiveAnchor(d.broker_snapshot??STORE.broker_snapshot,liveHoldings,
  new Map((d.quotes||[]).filter(q=>q.held).map(q=>[q.code,q])),
  new Map((r.positions||[]).map(row=>[row.code,row])),d.market_time):null;
 const overviewPnl=liveAnchor&&(liveAnchor.totalPnl!=null||liveAnchor.dailyPnl!=null)?{
  ...(r.pnl||{}),
  floating_pnl:liveAnchor.totalPnl??r.pnl?.floating_pnl,
  daily_pnl:liveAnchor.dailyPnl??r.pnl?.daily_pnl,
  daily_pct:liveAnchor.dailyPct??r.pnl?.daily_pct,
  daily_valid:liveAnchor.dailyPnl!=null?true:r.pnl?.daily_valid,
  valid:liveAnchor.totalPnl!=null?true:r.pnl?.valid,
 }:r.pnl;
 showPnl(overviewPnl,verified?'快照估算':'源时间未核验');
 if(liveAnchor?.totalPnl!=null){
  if($('floating-label'))$('floating-label').innerHTML='总盈亏 <small>券商快照基准 + 盘中实时</small>';
  $('floating-sub').textContent='含已清仓落袋盈亏 · 按同花顺截图基准叠加盘中涨跌';
 }
 if(liveAnchor?.dailyPnl!=null){
  $('daily-sub').textContent=`当日参考收益率 ${liveAnchor.dailyPct>0?'+':''}${pct(liveAnchor.dailyPct)} · 券商快照基准叠加盘中涨跌`;
 }
 if(STORE){
  renderPositions(r,d.quotes||[],{kind:'live',asof:d.market_time,broker:d.broker_snapshot,
   label:verified?'腾讯盘中行情估算':'腾讯盘中估算 · 源时间未全核验',thsReference:d.ths_reference});
  if(d.entry_costs_stale)$('sizing-table').innerHTML='<div class="empty">券商费用参数已更新，等待新一轮开仓测算。</div>';
  else if(verified&&!strategyBlocked&&riskComplete)renderSizing(r.sizing||[]);
  else if(strategyBlocked||!riskComplete)$('sizing-table').innerHTML='<div class="empty">V1账户、固定止损或行业条件待核验，暂停新增股数；最新资产与盈亏继续显示。</div>';
  else $('sizing-table').innerHTML='<div class="empty">源报价时间未全部核验，暂停显示新增可买股数；请核对券商报价。</div>';
 }
 $('equity').textContent=money(r.equity);
 $('equity-sub').textContent='最新完整持仓快照估算 · 非券商资产 / 非逐笔实时';
 $('remaining').textContent=money(r.remaining);
 $('remaining-sub').textContent='账户额外回撤预算上限 '+money(budget);
 $('risk-used').textContent=money(r.used);
 $('risk-stress').textContent=money(r.existing_planned_stress);
 $('new-risk').textContent=verified?money(r.available_new_risk):'—';
 const ratio=riskComplete&&budget>0?Math.max(0,Math.min(100,(used+stress)/budget*100)):0;
 $('risk-fill').style.width=ratio+'%';
 $('risk-tag').textContent=strategyBlocked||!riskComplete?'V1暂停新增':r.over_budget?'风险超预算':verified?'盘中预算估算':'参考估算·暂停新增';
 $('risk-tag').className='pill'+(r.over_budget?' danger':'');
 const localTime=d.market_time?new Date(d.market_time).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'未知';
 $('data-badge').textContent='盘中估算快照';
 $('data-badge').className='pill';
 const b=$('data-badge-inline');if(b){b.textContent='盘中估算快照';b.className='inline-tag';}
 const note=$('data-note');note.className='data-note'+(verified?'':' warn');
 note.textContent=`更新 ${localTime} · ${d.quote_health?.held_count??'—'}只持仓 · ${verified?'源时间已核验，仍可能延迟':'源时间未核验，仅供估算，暂停交易提醒'}。${strategyBlocked?'V1新增被规则阻断；资产估值与盈亏仍有效。':''}`;
 return true;
}
function displaySnapshotChoices(data,allowBroker=true){
 const candidates=[];
 if(data.display_snapshot)candidates.push({kind:'quote',snapshot:data.display_snapshot});
 if(allowBroker&&data.broker_snapshot)candidates.push({kind:'broker',snapshot:data.broker_snapshot});
 return candidates.filter(x=>Number.isFinite(Date.parse(x.snapshot.asof||'')))
  .sort((a,b)=>{
   const at=Date.parse(a.snapshot.asof),bt=Date.parse(b.snapshot.asof);
   const acn=new Date(at+8*3600000).toISOString(),bcn=new Date(bt+8*3600000).toISOString();
   // A broker's closing screenshot includes actual fills/fees/realized P&L.
   // Later provider dissemination of the same closing day cannot replace it.
   if(acn.slice(0,10)===bcn.slice(0,10)&&acn.slice(11,16)>='15:00'&&bcn.slice(11,16)>='15:00'&&a.kind!==b.kind)return a.kind==='broker'?-1:1;
   return bt-at||(a.kind==='broker'?-1:1);
  });
}
function applyLatestAccountSnapshot(data,monitor={}){
 for(const item of displaySnapshotChoices(data,monitor.market_session!==true)){
  if(item.kind==='broker'?applyBrokerAccountSnapshot(item.snapshot):applyHistoricalAccountSnapshot(item.snapshot,{...monitor,broker_snapshot:data.broker_snapshot}))return true;
 }
 return false;
}
function applyHistoricalAccountSnapshot(snapshot,monitor={}){
 const r=snapshot?.risk;
 if(!r||!Number.isFinite(Number(r.equity))||r.equity===null)return false;
 const asof=snapshot.asof?new Date(snapshot.asof).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'未知';
 const manual=snapshot.kind==='broker_screenshot';
 const label=manual?'券商截图快照':monitor.market_session===true?'最近完整快照':'休市参考快照';
 const provider=manual?'同花顺 / 国金证券（手动同步）':(snapshot.source||'').startsWith('腾讯')?'腾讯公开行情':'公开行情';
 const timeLabel=manual?'截图时间':'报价时间';
 showPnl(r.pnl,`${label} · ${asof}`);
 if(STORE)renderPositions(r,snapshot.quotes||[],{
  kind:manual?'broker':'historical',label,asof:snapshot.asof,
  broker:manual?snapshot.broker:monitor.broker_snapshot,
  thsReference:!monitor.stale&&monitor.market_session===true?monitor.ths_reference:undefined,
 });
 $('equity').textContent=money(r.equity);
 $('equity-sub').textContent=`${label} · ${timeLabel} ${asof}`;
 $('data-badge').textContent=label;$('data-badge').className='pill muted';
 const badge=$('data-badge-inline');if(badge){badge.textContent=label;badge.className='inline-tag muted';}
 $('data-note').className='data-note';
 $('data-note').textContent=`${monitor.market_session===true?'当前完整报价不可用，显示最近成功估值':'休市保留账户估值'} · ${provider} · ${timeLabel} ${asof}。当前不计算新增交易额度。`;
 const broker=monitor.broker_snapshot;
 if(!manual&&broker&&Number.isFinite(Date.parse(broker.asof||''))){
  const brokerTime=new Date(broker.asof).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
  $('data-note').textContent+=` 券商截图原值（${brokerTime}）另供对账：总资产 ${money(broker.total_assets)}，${broker.broker_pnl_label||'总盈亏'} ${money(broker.broker_total_pnl??broker.broker_floating_pnl)}，当日参考盈亏 ${money(broker.broker_daily_reference_pnl)}；与公开行情估算口径不同。`;
 }
 riskTier(null);
 $('remaining').textContent='—';$('remaining-sub').textContent='休市或历史快照，交易时重新核验';
 $('risk-used').textContent=money(r.used);$('risk-stress').textContent=money(r.existing_planned_stress);
 $('new-risk').textContent='—';$('risk-fill').style.width='0%';
 $('risk-tag').textContent='历史参考';$('risk-tag').className='pill muted';
 $('sizing-table').innerHTML='<div class="empty">当前显示最近完整估值，暂停计算新增买入股数。</div>';
 return true;
}
function applyBrokerAccountSnapshot(broker){
 if(!broker)return false;
 const rows=(broker.positions||[]).map(p=>({...p,price:p.screenshot_price,value:p.market_value,
  floating_pnl:p.broker_floating_pnl,daily_pnl:p.broker_daily_pnl,
  levels:STORE?.risk?.positions?.find(x=>x.code===p.code)?.levels}));
 const r={equity:broker.total_assets,used:null,existing_planned_stress:null,positions:rows,
  pnl:{valid:true,daily_valid:true,floating_pnl:broker.broker_total_pnl??broker.broker_floating_pnl,floating_pct:null,
       daily_pnl:broker.broker_daily_reference_pnl,daily_pct:broker.broker_daily_reference_pct}};
 if(!applyHistoricalAccountSnapshot({kind:'broker_screenshot',asof:broker.asof,source:broker.source,risk:r,quotes:[],broker}))return false;
 if($('floating-label'))$('floating-label').innerHTML=escapeHtml(broker.broker_pnl_label||(broker.broker_total_pnl!=null?'总盈亏':'浮动盈亏'))+' <small>券商截图原值</small>';
 $('floating-sub').textContent='券商截图原始盈亏 · 手动同步';
 $('daily-sub').textContent=`券商截图当日参考收益率 ${pct(broker.broker_daily_reference_pct)} · 手动同步`;
 return true;
}
function markUnavailableIntraday(d){
 const active=(d.mode==='live'&&d.market_session===true)||(!d.mode&&d.stale===true);
 if(!active)return;
 if(STORE)renderPositions(null,[],{kind:'unavailable',label:'盘中行情暂不可用',broker:d.broker_snapshot,
  thsReference:d.stale?undefined:d.ths_reference});
 $('data-badge').textContent='盘中数据不可用';$('data-badge').className='pill muted';
 const b=$('data-badge-inline');if(b){b.textContent='盘中数据不可用';b.className='inline-tag muted';}
 $('data-note').className='data-note warn';
 $('data-note').textContent=`盘中没有可用的完整持仓行情：${d.status||'采集失败'}。账户上一次显示的金额只能当历史参考，禁止据此判断新增仓位或风险额度。`;
 riskTier(null);
 $('risk-tag').textContent='预算未核验';$('risk-tag').className='pill muted';
 $('remaining').textContent='—';$('risk-used').textContent='—';$('risk-stress').textContent='—';$('new-risk').textContent='—';
 $('risk-fill').style.width='0%';
 $('sizing-table').innerHTML='<div class="empty">盘中风险预算未核验，暂停计算新增买入股数。</div>';
 $('equity').textContent='—';$('floating-pnl').textContent='—';$('daily-pnl').textContent='—';
 $('floating-pnl').className='';$('daily-pnl').className='';
 $('equity-sub').textContent='盘中价格不完整/过期，当前净值不可用';
 $('floating-sub').textContent='本轮盘中数据不可用，不可依据旧盈亏交易';
 $('daily-sub').textContent='本轮盘中数据不可用，不可依据旧盈亏交易';
}
async function refreshMonitor(){
 if(monitorBusy)return;
 monitorBusy=true;
 const request=stateRead;
 try{
  const d=await api('/api/intraday');
  if(request!==stateRead)return;
  if(d.account_revision&&STORE&&d.account_revision!==STORE.account_revision){
   const synced=await refresh();
   // A second change may have committed while the state request was in flight.
   if(!synced||d.account_revision!==STORE.account_revision)return;
  }
  if(d.exit_suggestions)EXIT_SUGGESTIONS=d.exit_suggestions;
  if(d.holding_sector_flows?.holding_flows)LIVE_HOLDING_SECTOR_FLOWS=d.holding_sector_flows.holding_flows;
  const usable=!d.stale&&d.mode==='live'&&d.market_session===true&&d.calendar_ok===true&&d.risk?.valid===true&&d.quote_health?.all_held_usable===true&&!d.quote_health?.block_new_signals;
  const pillNode=$('monitor-pill');
  pillNode.textContent=d.stale?'数据过期 / 未运行':d.mode==='demo'?'演示模式':d.market_session&&d.calendar_ok?'盘中轮询':'暂停 / 休市';
  $('monitor-status').textContent=(d.status||'尚无状态')+`（目标间隔 ${d.interval_seconds??10}秒`+(d.actual_cycle_gap_seconds!=null?`，实际两轮间隔 ${d.actual_cycle_gap_seconds}秒`:'')+(d.seconds_since_update!==undefined?`，距离上次完成 ${d.seconds_since_update}秒`:'')+(d.fetch_duration_seconds!==undefined?`，本轮耗时 ${d.fetch_duration_seconds}秒`:'')+'；不是交易所逐笔实时报价）';
  $('monitor-market-time').textContent=d.market_time||'—';
  $('monitor-update').textContent=(d.fetch_finished_at||d.updated_at)?new Date(d.fetch_finished_at||d.updated_at).toLocaleString('zh-CN'):'—';
  const provider=(d.data_source||'').startsWith('腾讯')?'腾讯公开行情':'公开报价';
  $('monitor-mode').textContent=d.mode==='demo'?'演示（禁止交易）':d.source_timestamp_verified?`${provider} · 持仓源时间已核验`:`${provider} · 部分源时间未核验`;
  const referenceStatus=d.mode==='live'&&!d.stale?thsReferenceStatus(d.ths_reference):'';
  if(referenceStatus)$('monitor-mode').textContent+=' · '+referenceStatus;
  $('monitor-risk').textContent=usable?`累计回撤 ${money(d.risk.used)} / 剩余预算 ${money(d.risk.remaining)}`:'完整持仓风险报价不可用，暂停新增';
  // Every 6s the browser checks the most recent completed background cycle. It does
  // not cause a new quote request. All account and risk values are one snapshot.
  if(STORE){
   if(usable){if(!applyLiveAccountSnapshot(d))markUnavailableIntraday(d);}
   else if(!applyLatestAccountSnapshot(d,d))markUnavailableIntraday(d);
  }
  const quality=d.quote_health||{};
  const bad=[...(quality.missing||[]),...(quality.invalid_jump||[]),...(quality.suspected_freeze||[]),...(quality.stale_source||[])];
  const unverified=quality.unverified_source||[];
  const qualityMsg=`行情质量：持仓${quality.held_count??'—'}只 · 源时间戳已核验${quality.verified_count??0}只 · ${bad.length?'异常/可疑代码 '+[...new Set(bad)].join('、'):'未发现明显跳价或长时间不变'} · ${unverified.length?'尚无可核验源时间：'+unverified.join('、')+'；仅参考估值，暂停新交易提醒':'行情源时间已核验（仍非逐笔实时）'}`;
  $('quote-health-banner').textContent=qualityMsg;
  $('quote-health-banner').className='signal-note'+((bad.length||unverified.length)?' blocked':'');
  const hrows=Object.entries(quality.by_code||{}).map(([code,x])=>tr([escapeHtml(code),x.price==null?'—':format(x.price,3),escapeHtml({ok:'已获取（不一定实时）',missing:'缺失',invalid_jump:'异常跳价',stale_source:'源时间过期',suspected_freeze:'报价长期未变'}[x.status]||'待核查'),x.source_timestamp?escapeHtml(x.source_timestamp):'未提供 / 未核验',format(x.consecutive_same??0,0)]));
  $('quote-health-table').innerHTML=hrows.length?table(['持仓代码','采集价','状态','行情源时间（如可验证）','连续相同次数'],hrows):'';
  const displayedQuotes=usable?(d.quotes||[]):(d.display_snapshot?.quotes||d.quotes||[]);
  let qs=displayedQuotes.map(x=>tr([escapeHtml(x.name),escapeHtml(x.code),!usable?(d.display_snapshot&&x.price!==null?`${format(x.price,3)}（历史参考）`:'—（不可用于风控）'):(x.price===null?'—':format(x.price,3)),
   x.held?'持仓':'自选',x.stop_loss===undefined?'—':priceText(x.stop_loss),x.take_profit_1===undefined?'—':priceText(x.take_profit_1),x.take_profit_2===undefined?'—':priceText(x.take_profit_2)]));
  $('intraday-quotes').innerHTML=table(['名称','代码','参考快照价','类型','止损','止盈①','止盈②'],qs);
  let items=(d.recent_alerts&&d.recent_alerts.length?d.recent_alerts:d.alerts||[]).slice(-20).reverse();
  let es=items.map(x=>tr([escapeHtml(x.at||'本轮'),escapeHtml(x.name),escapeHtml(x.kind),priceText(x.price),priceText(x.level)]));
  $('intraday-alerts').innerHTML=es.length?table(['触发时间','标的','提醒类型','快照值','参考位'],es):'<p class="tip">暂无提醒；同一天同类型的提醒默认仅通知一次。</p>';
  $('monitor-errors').textContent=(d.errors||[]).slice(0,4).join('；')+' '+(d.warning||'');
  renderTradeSignals(d);
 }catch(e){
  if(request!==stateRead)return;
  $('monitor-status').textContent='获取监控状态失败：'+e.message;
  if(STORE)markUnavailableIntraday({mode:'live',market_session:true,status:e.message});
  renderTradeSignals({stale:true,mode:'live',trade_signals:[],recent_trade_signals:[],risk:null});
 }finally{monitorBusy=false;}
}

const tPhaseLabel=phase=>({sell_watch:'高抛条件观察',sell_ready:'高抛条件观察',sell_first:'先卖后买观察',buyback_ready:'接回条件观察',buyback_wait:'等待企稳',buyback_blocked:'回补受限',buyback_watch:'接回条件观察',buyback:'接回条件观察',carry_cash:'保留现金',risk_first:'风险处理优先',too_small:'底仓不足',inactive:'暂停新开T',wait:'等待条件',blocked:'条件待核验',closed:'本轮结束',expired:'历史轮次'}[phase]||'条件观察');
function discardTPopups(allowed=[]){
 const ids=new Set(allowed.map(x=>x.id));
 popupQueue=popupQueue.filter(x=>x.category!=='t'||ids.has(x.id));
 if(popupActive?.category==='t'&&!ids.has(popupActive.id))nextTradePopup();
}
function tCycleRemaining(cycle){
 const raw=cycle.unbought_quantity??(Number(cycle.quantity)-Number(cycle.buyback_quantity||0));
 const n=Number(raw);return Number.isFinite(n)?Math.max(0,n):null;
}
function setTSelectOptions(formId,field,options,placeholder){
 const select=$(formId)?.elements?.[field];if(!select)return;
 const previous=select.value||'',html='<option value="">'+escapeHtml(placeholder)+'</option>'+options.map(([value,label])=>`<option value="${escapeHtml(value)}">${escapeHtml(label)}</option>`).join('');
 if(select.innerHTML!==html){select.innerHTML=html;select.value=options.some(([value])=>String(value)===previous)?previous:'';}
}
function tFeeTerms(model){
 return [['stock','股票'],['etf','股票 ETF']].map(([kind,label])=>{
  const row=model?.[kind]||{};
  const rate=row.commission_per_10k==null?'佣金待核对':'佣金万 '+format(row.commission_per_10k,2);
  const minimum=row.minimum_commission==null?'最低佣金待核对':'单笔最低 '+money(row.minimum_commission);
  return label+' · '+rate+' · '+minimum;
 }).join(' ｜ ');
}
function seedTFeeForm(data){
 const form=$('t-fee-form'),fields=form?.elements,kind=fields?.kind?.value;
 if(!kind)return;
 const terms=data?.settings?.fee_model?.[kind]||{};
 fields.commission_per_10k.value=terms.commission_per_10k??'';
 fields.minimum_commission.value=terms.minimum_commission??'';
 form.dataset.feeReady='true';
}
function renderTObserve(data){
 if(!$('t-observation-list'))return;
 const d=data||{},active=d.enabled===true&&!d.stale,rows=d.rows||[],cycles=d.cycles||[];
 if(!active)discardTPopups();
 const status=typeof d.status==='string'?d.status:'等待分时行情与成交记录核验';
 $('t-status').textContent=status+(d.asof?' · 数据截至 '+d.asof:'')+(active?'':'；当前不可用于实时做T');
 const ready=active?rows.filter(r=>r.tradable===true).length:0;
 $('t-count').textContent=!d.enabled?'做T观察未启用':d.stale?'暂停实时提示':`${rows.length}只持仓 · ${ready}只条件通过`;
 $('t-count').className='pill '+(active?'':'muted');
 $('t-settings').textContent=`先卖后买 · 每只每天最多 1 轮 · 最低费用与滑点预留 ${money(d.settings?.fee_reserve)}。按实际卖出或假设卖出分别测算保本价和风控接回上限。`;
 const feeSummary=$('t-fee-model-summary');
 if(feeSummary)feeSummary.textContent=tFeeTerms(d.settings?.fee_model);
 if($('t-fee-form')?.dataset?.feeReady!=='true')seedTFeeForm(d);
 $('t-observation-list').innerHTML=rows.length?rows.map(row=>{
  const blockers=(row.blockers||[]).map(noteText),price=active?row.price:null;
  const quantity=active&&row.tradable===true&&!blockers.length&&Number.isInteger(row.quantity)&&row.quantity>=100?row.quantity:null;
  const net=active?row.net_spread_estimate:null,gross=active?row.gross_spread_estimate:null;
  const inCycle=Boolean(row.cycle_id),modeled=active&&Number.isFinite(row.break_even_gap);
  const cycleNote=row.phase==='closed'?'今天本轮已经结束。':row.phase==='expired'?'历史未完成轮次待人工复盘。':
    inCycle?'需同时通过价差、企稳和接回风控。':'实际卖出并登记后才会核对接回条件。';
  const feesPending=active&&(row.fee_basis||[]).includes('reserve');
  const feeLabel=feesPending?`费率待核，按 ${money(row.fee_coverage_assumption)} 覆盖试算`:(row.fee_basis||[]).includes('comparable_fills')?'采用相近实付样本':'采用已核对费率或实付费用';
  const checks=active?(row.checks||[]):[];
  const blockerList=active&&blockers.length?'<ul class="t-blockers">'+blockers.map(x=>`<li>${escapeHtml(x)}</li>`).join('')+'</ul>':'';
  const checklist=checks.length?'<ul class="t-checklist">'+checks.map(c=>`<li class="${c.passed===true?'pass':'pending'}"><strong>${c.passed===true?'已通过':c.passed===false?'未通过':'待核验'} · ${escapeHtml(c.label)}</strong><span>${escapeHtml(c.detail)}</span></li>`).join('')+'</ul>':'';
  return `<article class="t-observation-card ${active&&blockers.length?'blocked':''}"><div class="signal-card-head"><strong>${escapeHtml(row.name||row.code)}（${escapeHtml(row.code)}）</strong><span class="signal-tag">${escapeHtml(active?(row.status||tPhaseLabel(row.phase)):'历史/待更新')}</span></div>
  <p>${escapeHtml(active?(row.reason||row.status||'等待后端条件核验'):status+'，不沿用旧价位作为实时做T条件。'+(row.last_status?' 上轮状态：'+row.last_status:''))}</p>
  <div class="t-price-grid"><div><span>最新参考</span><b>${priceText(price)}</b></div><div><span>分时均价</span><b>${priceText(active?row.vwap:null)}</b></div><div><span>${inCycle?'实际卖出价':row.phase==='sell_ready'?'高抛参考':'高抛观察门槛'}</span><b>${priceText(active?(inCycle?row.sell_price:row.opening_price_floor??row.target_sell):null)}</b></div><div><span>${inCycle?'风控接回上限':'试算接回上限（假设卖出）'}</span><b>${priceText(active?(inCycle?row.target_buy:row.cost_buyback_cap):null)}</b></div></div>
  ${modeled?`<div class="signal-fields"><span>${inCycle?'本轮':'试算'}保本接回价 <strong>${priceText(row.break_even_buy_price)}</strong></span><span>${format(row.break_even_quantity,0)} 股／份保本价差 <strong>${format(row.break_even_gap,4)} 元／股或份</strong></span><span>${escapeHtml(feeLabel)}</span></div>`:''}
  <div class="signal-fields"><span>条件通过的T数量 <strong>${quantity===null?'—（待核验）':format(quantity,0)}</strong></span><span>${inCycle?'按现价接回的毛价差':'假设回落至分时均价的毛价差'} <strong>${money(gross)}</strong></span><span>预计往返费用 <strong>${feesPending?'待核验':money(active?row.estimated_roundtrip_fee:null)}</strong></span><span>扣费后估算（未扣额外滑点） <strong>${money(net)}</strong></span></div>
  ${active?`<div class="signal-fields">${inCycle?`<span>实际卖出后尚未接回 <strong>${row.remaining_quantity==null?'待核验':format(row.remaining_quantity,0)+' 股／份'}</strong></span>`:`<span>已核对可卖 <strong>${row.available_quantity==null?'待核验':format(row.available_quantity,0)+' 股／份'}</strong></span><span>T测算数量上限 <strong>${row.t_capacity==null?'待核验':format(row.t_capacity,0)+' 股／份'}</strong></span>`}<span>费用与滑点预留 <strong>${money(row.fee_reserve)}</strong></span><span>毛价差风控门槛 <strong>${money(row.minimum_gross)}</strong></span></div>`:''}
  ${blockerList}
  ${checklist}
  <small>${active?'报价时间 '+escapeHtml(row.quote_asof||'待核验')+' · 完整分钟截至 '+escapeHtml(row.minute_asof||'待核验')+'。'+cycleNote:''}</small></article>`;
 }).join(''):'<p class="tip">尚无可核验的做T观察。请等待分钟行情与本地持仓匹配；不会用演示价格补齐。</p>';
 const availability=Array.isArray(d.availability)?d.availability:Object.entries(d.availability||{}).map(([code,x])=>({...x,code}));
 $('t-availability-list').innerHTML=availability.length?'<h4>已记录的可卖数量（非券商实时同步）</h4>'+table(['代码','核对时间','来源','记录可卖数量'],availability.map(x=>tr([escapeHtml(x.code),escapeHtml(x.confirmed_at||x.date||'待核验'),x.source==='broker_screenshot'?'当日持仓截图':'手动核对',format(x.available_quantity,0)])))+'<p class="tip">当日截图仅在持仓、成本和现金匹配时复用；之后若有成交或挂单冻结，请重新核对可卖数量。</p>':'<p class="tip">尚未确认今日可卖数量；只展示观察，不核定可执行股数。</p>';
 $('t-cycle-list').innerHTML=cycles.length?'<h4>本地T轮次</h4>'+table(['标的 / 日期','实际T卖出','已接回 / 未接回','已配对毛差','已配对净盈亏','状态'],[...cycles].reverse().map(c=>{
  const closed=c.status==='closed',unmatched=tCycleRemaining(c),reduced=unmatched>0&&(c.status==='cash'||c.expired);
  const netLabel=c.paired_net_actual!=null?money(c.paired_net_actual)+'（实付费用 '+money(c.paired_fee_actual)+'）':c.paired_net_estimate!=null?money(c.paired_net_estimate)+'（费用待补，含预留估算）':'—';
  const status=(c.expired?'历史轮次 · ':'')+(closed?'已结束':c.status==='cash'?'余量留现金':c.status==='open'?'未结束':'待核验');
  const remainder=reduced?'（余量记为减仓'+(c.unmatched_sell_fee_actual!=null?'，分摊费用 '+money(c.unmatched_sell_fee_actual):'')+'）':'';
  return tr([escapeHtml((c.name||c.code||'')+' / '+(c.date||'未知')),format(c.quantity,0)+' × '+priceText(c.sell_price),format(c.buyback_quantity||0,0)+' / '+format(unmatched,0)+remainder,money(c.paired_gross_estimate),netLabel,escapeHtml(status+(c.ledger_sync_required?' · 持仓与现金待同步':''))]);
 })):'<p class="tip">尚无实际T卖出记录；普通风险减仓不会被自动当成做T。</p>';
 const holdings=STORE?.config?.positions?STORE.config.positions.filter(p=>Number(p.quantity)>0):rows;
 const securities=holdings.map(p=>[String(p.code),(p.name||p.code)+'（'+p.code+'）']);
 for(const id of ['t-availability-form','t-sell-form'])setTSelectOptions(id,'code',securities,'选择持仓');
 const open=cycles.filter(c=>c.status==='open'),label=c=>(c.name||c.code)+' · '+c.date+' · 未接回 '+format(tCycleRemaining(c),0);
 setTSelectOptions('t-buyback-form','cycle_id',open.filter(c=>!c.expired&&tCycleRemaining(c)>0).map(c=>[String(c.id),label(c)]),'选择未结束轮次');
 setTSelectOptions('t-close-form','cycle_id',open.map(c=>[String(c.id),label(c)]),'选择未结束轮次');
}
async function refreshTObserve(){
 if(tObserveBusy||!$('t-observation-list'))return;
 tObserveBusy=true;
 try{T_OBSERVE=await api('/api/t-observe');renderTObserve(T_OBSERVE);}
 catch(e){renderTObserve({...T_OBSERVE,enabled:T_OBSERVE?.enabled??true,stale:true,status:'做T观察读取失败：'+e.message});}
 finally{tObserveBusy=false;}
}
function tInput(form,key,{integer=false,zero=false}={}){
 const raw=form.elements[key]?.value,n=Number(raw);
 if(raw===undefined||raw===''||!Number.isFinite(n)||(zero?n<0:n<=0)||(integer&&!Number.isInteger(n)))throw Error(integer?'数量需填写有效整数':'请填写有效成交价格');
 return n;
}
function tCode(form){const code=form.elements.code.value.trim();if(!/^\d{6}$/.test(code))throw Error('请选择6位证券代码');return code;}
function tOptionalAmount(form,key){
 const raw=form.elements[key]?.value?.trim();
 if(!raw)return null;
 const n=Number(raw);
 if(!Number.isFinite(n)||n<0)throw Error('费用或费率须为非负数字');
 return n;
}
async function mutateT(event,build){
 event.preventDefault();if(tWriteBusy)return;
 const form=event.target,button=event.submitter;
 try{
  const {path,method,body}=build(form);
  tWriteBusy=true;if(button)button.disabled=true;
  const d=await api(path,method,body);
  if(path!=='/api/t-fees')form.reset();
  showToast(d.message||'本地做T记录已保存；请同步实际持仓和现金');
  await refreshTObserve();
 }catch(e){showToast('做T记录未保存：'+e.message,true);}
 finally{tWriteBusy=false;if(button)button.disabled=false;}
}
function saveTAvailability(event){return mutateT(event,form=>{
 if(!form.elements.availability_confirmed.checked)throw Error('先核对并确认今日券商可卖数量');
 return {path:'/api/t-availability',method:'PUT',body:{code:tCode(form),available_quantity:tInput(form,'available_quantity',{integer:true,zero:true})}};
});}
function saveTSell(event){return mutateT(event,form=>{
 if(!form.elements.sell_filled.checked)throw Error('仅可登记已经真实成交的T高抛');
 const id=form.elements.broker_fill_id?.value?.trim(),fields=id?{broker_fill_id:id}:{quantity:tInput(form,'quantity',{integer:true}),sell_price:tInput(form,'sell_price'),fee:tOptionalAmount(form,'fee')};
 return {path:'/api/t-cycles',method:'POST',body:{code:tCode(form),...fields,sell_filled:true}};
});}
function saveTBuyback(event){return mutateT(event,form=>{
 if(!form.elements.buy_filled.checked)throw Error('仅可登记已经真实成交的接回');
 const id=form.elements.cycle_id.value,cycle=(T_OBSERVE?.cycles||[]).find(x=>String(x.id)===id&&x.status==='open'&&!x.expired);
 if(!cycle)throw Error('先选择已登记实际T卖出的有效轮次');
 const fillId=form.elements.broker_fill_id?.value?.trim(),fields=fillId?{broker_fill_id:fillId}:{quantity:tInput(form,'quantity',{integer:true}),price:tInput(form,'price'),fee:tOptionalAmount(form,'fee')};
 const remaining=tCycleRemaining(cycle);
 if(!remaining||(!fillId&&fields.quantity>remaining))throw Error('接回数量不能超过本轮尚未接回的实际T卖出量');
 return {path:'/api/t-cycles/'+encodeURIComponent(id)+'/buyback',method:'POST',body:{...fields,buy_filled:true}};
});}
function saveTFeeTerms(event){return mutateT(event,form=>({
 path:'/api/t-fees',method:'PUT',body:{kind:form.elements.kind.value,commission_per_10k:tOptionalAmount(form,'commission_per_10k'),minimum_commission:tOptionalAmount(form,'minimum_commission')},
}));}
function closeTCycle(event){return mutateT(event,form=>{
 if(!form.elements.leave_cash.checked)throw Error('请确认结束本轮并保留现金');
 const id=form.elements.cycle_id.value,cycle=(T_OBSERVE?.cycles||[]).find(x=>String(x.id)===id&&x.status==='open');
 if(!cycle)throw Error('请选择尚未结束的轮次');
 return {path:'/api/t-cycles/'+encodeURIComponent(id)+'/close',method:'POST',body:{leave_cash:true}};
});}
function initTObserve(){
 for(const [id,handler] of [['t-availability-form',saveTAvailability],['t-sell-form',saveTSell],['t-buyback-form',saveTBuyback],['t-close-form',closeTCycle],['t-fee-form',saveTFeeTerms]])$(id)?.addEventListener('submit',handler);
 $('t-refresh')?.addEventListener('click',refreshTObserve);
 $('t-fee-form')?.elements?.kind?.addEventListener('change',()=>seedTFeeForm(T_OBSERVE));
 setInterval(()=>{if(visibleSection('signals-t'))void refreshTObserve();},15000);
}

function signalCard(x,active){
 const priority=x.priority==='high'?'需优先复核':'观察条件';
 const label={add:'新增观察',reduce:'减仓/止盈复核',switch:'换仓比较',t:'做T条件观察'}[x.category]||'观察';
 const where=x.code==='PORT'?'全账户':`${x.name}（${x.code}）`;
 const sell=x.category==='reduce'||x.trigger==='sell_ready';
 const quantity=sell?x.executable_shares:x.shares;
 return `<article class="signal-card ${escapeHtml(x.category||'')}" aria-label="${escapeHtml(label)}">
 <div class="signal-card-head"><strong>${escapeHtml(where)} · ${escapeHtml(x.title)}</strong><span class="signal-tag">${active?escapeHtml(priority):'历史记录'}</span></div>
 <div class="signal-fields"><span>观察价/回撤 <strong>${x.price===null?'—':priceText(x.price)}</strong></span>
 <span>触发阈值 <strong>${priceText(x.level)}</strong></span>
 ${active&&quantity?`<span>${sell||x.category==='t'?'本轮核验上限':'理论上限'} <strong>${format(quantity,0)} 股/份/张</strong></span>`:''}</div>
 <p>${escapeHtml(x.reason)}${x.sell_execution_blocker?' · '+escapeHtml(x.sell_execution_blocker):''}</p>
 <small>${escapeHtml(x.at||x.day||'本轮监控')} · ${escapeHtml(x.data_note||'第三方行情，需复核')}</small></article>`;
}
function renderTradeSignals(d){
 const sessionReady=!d.stale&&d.mode==='live'&&d.market_session===true&&d.calendar_ok===true;
 const activeAllowed=sessionReady&&!d.quote_health?.block_trade_signals;
 const eligible=x=>activeAllowed || (sessionReady && x.portfolio_quote_limited===true && x.trigger==='stop');
 const live=(d.trade_signals||[]).filter(eligible);
 discardTPopups(live.filter(x=>x.category==='t'));
 for(const cat of ['reduce','t']){
   const current=live.filter(x=>x.category===cat);
   const recent=(d.recent_trade_signals||[]).filter(x=>x.category===cat).slice(-5).reverse();
   $(`nav-count-${cat}`).textContent=current.length;
   $(`signal-${cat}-badge`).textContent=current.length?`${current.length}条待复核`:!activeAllowed?'未在有效盘中监测':'无当前触发';
   $(`signal-${cat}-badge`).className='pill '+(current.length&&cat==='reduce'?'danger':!activeAllowed?'muted':'');
   const box=$(`signal-${cat}-list`);
   box.innerHTML=current.length?current.map(x=>signalCard(x,true)).join(''):
     `<div class="panel"><p class="tip">${activeAllowed?'本轮未检测到符合该类别的条件。':'当前不在有效实时轮询状态，不能产生交易信号。'}</p></div>`;
   if(recent.length){box.innerHTML+=`<div class="signal-note">历史触发记录（非当前信号，不应据此交易）</div>`+recent.map(x=>signalCard(x,false)).join('');}
 }
 $('signal-reduce-note').textContent=activeAllowed?'减仓/止盈提示来自第三方快照，须检查券商实时价格、流动性和整账户风险。':live.length?'组合核验暂停，以下为单只持仓的固定止损复核。':'盘中轮询未就绪；历史信号不可用来替代新行情。';
 if(!sessionReady||window.hengshiActionCenter)return;
 const now=Date.now();
 const fresh=(d.new_trade_signals||[]).filter(eligible).filter(x=>{
   const t=Date.parse(x.at||'');
   return Number.isFinite(t)&&now-t>=0&&now-t<12*60*1000&&!signalSeen.has(x.id);
 }).sort((a,b)=>Number(b.priority==='high')-Number(a.priority==='high'));
 for(const x of fresh){signalSeen.add(x.id);popupQueue.push(x);}
 if(fresh.length){
   try{localStorage.setItem('henga_signal_seen_v33',JSON.stringify([...signalSeen].slice(-250)));}catch{}
   if(!popupActive)nextTradePopup();
 }
}
function nextTradePopup(){
 const x=popupQueue.shift();
 popupActive=x||null;
 const el=$('trade-signal-popup');
 if(!x){el.className='trade-signal-popup hidden';return;}
 el.className='trade-signal-popup '+(x.category==='vix'?'reduce':x.category);
 $('trade-popup-tag').textContent=(x.is_demo?'演示 · ':'')+({reduce:'减仓/止盈复核',add:'新增观察',switch:'换仓比较',t:'做T条件观察',vix:`VIX 恐慌预警 ≥${x.tier??28}`}[x.category]||'观察信号');
 $('trade-popup-time').textContent=x.at?new Date(x.at).toLocaleTimeString('zh-CN'):'本轮';
 $('trade-popup-title').textContent=x.title;
 $('trade-popup-reason').textContent=x.reason;
 $('trade-popup-level').textContent=x.category==='vix'
  ? `CBOE VIX 当前 ${format(x.price,2)} ｜ 预警阈值 ≥ ${format(x.level,0)}`
  : `${x.name} · 参考价/回撤 ${priceText(x.price)} ｜ 观察阈值 ${priceText(x.level)}`;
}
function demoTradePopup(){popupQueue.push({id:'ui-demo',category:'reduce',code:'000000',name:'虚构演示标的',title:'【纯演示】底部减仓提示效果',reason:'这是一条人为生成的界面测试提示，不包含真实行情、持仓或交易建议，也不会进入历史信号记录。',price:20,level:19,at:new Date().toISOString(),is_demo:true});if(!popupActive)nextTradePopup();}
function demoVixPopup(){popupQueue.push({id:'vix-ui-demo',category:'vix',tier:28,target_section:'overview',code:'VIX',name:'美股 VIX 恐慌指数',title:'【演示】VIX 恐慌脉冲 ≥28（模拟 29.40）',reason:'当美股 VIX 实时突破 28 / 30 / 35 时，衡势会同步触发本底部弹窗 + Mac 桌面通知 + 微信机器人推送（本条仅为界面效果预览，不会发送真实微信）。',price:29.4,level:28,at:new Date().toISOString(),is_demo:true});if(!popupActive)nextTradePopup();}
function dismissTradePopup(){nextTradePopup()}
function viewTradePopup(){
 const target=popupActive?.target_section;
 const cat=popupActive?.category;
 dismissTradePopup();
 if(target){history.pushState(null,'','#'+target);showSection(target);}
 else if(cat){history.pushState(null,'','#signals-'+cat);showSection('signals-'+cat);}
}
function maybeQueueVixPopup(v){
 const alert=v?.active_alert;
 if(!alert||!alert.id||signalSeen.has(alert.id))return;
 signalSeen.add(alert.id);
 try{localStorage.setItem('henga_signal_seen_v33',JSON.stringify([...signalSeen].slice(-250)));}catch{}
 popupQueue.push({...alert,category:'vix',target_section:'overview'});
 if(!popupActive)nextTradePopup();
}

let marketContextBusy=false;
async function refreshMarketContext(){
 if(!visibleSection('premarket')||marketContextBusy)return;
 marketContextBusy=true;
 try{
   const d=await api('/api/market-context');
   const demo=d.mode==='demo',old=d.stale;
   $('premarket-pill').textContent=demo?'演示数据':old?'数据过期':({cancellable:'可撤单阶段',locked:'不可撤单阶段',confirmation:'9:25后观察',closed:'非竞价时段'}[d.phase]||'等待更新');
   $('premarket-status').textContent=(d.status||'无数据')+(old?'；缓存已过期，请检查采集进程':'')+(demo?'；模拟数据禁止交易':'');
   const rows=(d.auction?.rows||[]).map(x=>tr([
     escapeHtml(x.name||''),escapeHtml(x.code||''),
     x.price===null||x.price===undefined?'—':format(x.price,3)+(x.usable===false?'（不可用）':''),
     x.indicative_change_pct===null||x.indicative_change_pct===undefined?'—':format(x.indicative_change_pct,2)+'%',
     escapeHtml(x.source_time||'—'),escapeHtml(x.quality||'未核验')]));
   $('auction-table').innerHTML=rows.length?table(['股票','代码','盘前参考价','相对昨收（如可用）','源记录时间','数据状态'],rows):'<p class="tip">当前没有可用的盘前竞价分钟数据。竞价不代表已成交，不提供虚假的委比或资金净流入。</p>';
   $('auction-errors').textContent=(d.auction?.errors||[]).slice(0,3).join('；')+(d.auction?.limited?'；为避免限流仅监测前12只股票':'');
   const g=(d.global?.rows||[]);
   $('global-market-grid').innerHTML=g.map(x=>{
     const unusable=!x.usable||old||demo;
     const n=x.price==null?'—':format(x.price,2);
     const pct=x.pct==null?'—':(x.pct>=0?'+':'')+format(x.pct,2)+'%';
     const color=x.pct>=0?'up':'down';
     return `<article class="global-card ${unusable?'dim':''}"><div class="global-title">${escapeHtml(x.name||'')}</div>`+
       `<div class="global-price">${escapeHtml(n)} <span class="${color}">${escapeHtml(pct)}</span></div>`+
       `<small>${escapeHtml(x.source_time||'没有源时间')} · ${escapeHtml(x.quality||'无数据')}</small></article>`;
   }).join('')||'<p class="tip">尚无海外指数数据</p>';
   $('global-status').textContent=(d.global?.source||'待获取')+(d.global?.error?'；接口错误：'+d.global.error:'')+'。美股日期可能对应上周五，日韩可能因休市、延迟而不可用。';
   if(d.vix)renderVixCard(d.vix);
   else void refreshVix(false);
 }catch(e){$('premarket-status').textContent='读取失败：'+e.message;}finally{marketContextBusy=false;}
}
let vixBusy=false;
function renderVixCard(v){
 const body=$('vix-card-body'),pillNode=$('vix-regime-pill'),srcNode=$('vix-source'),hintNode=$('vix-hint');
 if(!body)return;
 if(!v||!v.usable){
  if(pillNode){pillNode.textContent='暂不可用';pillNode.className='pill muted';}
  if(srcNode)srcNode.textContent=v?.error||'暂时无法获取 VIX 恐慌指数，请点击右侧刷新重试。';
  body.innerHTML='<p class="tip">尚未获取到有效 VIX 报价。</p>';
  return;
 }
 const reg=v.regime||{};
 const lvl=reg.level||'calm';
 if(pillNode){
  pillNode.textContent=reg.label||'—';
  pillNode.className='pill vix-pill-'+lvl;
 }
 const chgSign=v.change>0?'+':'';
 const pctTxt=v.pct==null?'—':`${v.pct>0?'+':''}${format(v.pct,2)}%`;
 const chgTxt=v.change==null?'':`${chgSign}${format(v.change,2)} (${pctTxt})`;
 const cls=v.change>0?'pnl-gain':v.change<0?'pnl-loss':'';
 const hl=(v.day_high!=null&&v.day_low!=null)?`${format(v.day_high,2)} / ${format(v.day_low,2)}`:'—';
 const peak30=v.high_30d!=null?`${format(v.high_30d,2)}（低 ${format(v.low_30d,2)}）`:'—';
 const breach=`≥28: ${v.days_over_28??0}次 · ≥30: ${v.days_over_30??0}次 · ≥35: ${v.days_over_35??0}次`;
 body.innerHTML=`
  <div class="vix-metric vix-main vix-border-${escapeHtml(lvl)}">
   <small>当前 VIX 恐慌指数</small>
   <strong>${format(v.price,2)}</strong>
   <span class="${cls}">${escapeHtml(chgTxt||'—')}</span>
  </div>
  <div class="vix-metric">
   <small>前收 / 日内高低</small>
   <strong>${v.prev_close!=null?format(v.prev_close,2):'—'}</strong>
   <span>${escapeHtml(hl)}</span>
  </div>
  <div class="vix-metric">
   <small>近 1 个月最高 VIX</small>
   <strong>${v.high_30d!=null?format(v.high_30d,2):'—'}</strong>
   <span>${escapeHtml(peak30)}</span>
  </div>
  <div class="vix-metric">
   <small>近 1 个月恐慌脉冲统计</small>
   <strong>${v.days_over_28??0} 天 ≥ 28</strong>
   <span>${escapeHtml(breach)}</span>
  </div>`;
 if(srcNode){
  srcNode.textContent=`来源：${v.source||'Yahoo / CBOE'} · 美东时点 ${v.source_time||'—'} · 本机更新 ${v.fetched_at||'—'}`+(v.stale?'（已回退最近快照）':'');
 }
 if(hintNode){
  hintNode.textContent=(reg.hint||'')+' 注：VIX 均值回归仅作美股宽基与外盘情绪参考，绝非 A 股个股直接买点。';
 }
 maybeQueueVixPopup(v);
}
async function refreshVix(force=false){
 if(vixBusy)return;
 vixBusy=true;
 const btn=$('vix-refresh');
 if(btn&&force){btn.disabled=true;btn.textContent='刷新中…';}
 try{
  const d=await api('/api/vix'+(force?'?refresh=1':''));
  renderVixCard(d);
  if(force)showToast(d?.usable?`VIX 已更新：${format(d.price,2)}（${d.regime?.label||''}）`:(d?.error||'VIX 暂时无法刷新'),!d?.usable);
 }catch(e){
  if(force)showToast('刷新 VIX 失败：'+e.message,true);
 }finally{
  vixBusy=false;
  if(btn){btn.disabled=false;btn.textContent='↻ 刷新 VIX';}
 }
}


function setActiveNav(sectionId){
 let selected=null;
 document.querySelectorAll('.nav-link[href^="#"]').forEach(link=>{
   const active=link.getAttribute('href')===`#${sectionId}`;
   link.classList.toggle('active',active);
   link.classList.toggle('current',active);
   if(active){link.setAttribute('aria-current','location');selected=link;}
   else link.removeAttribute('aria-current');
 });
 // Only scroll the fixed desktop sidebar, never move the main document.
 const sidebar=document.querySelector('.sidebar');
 if(!selected||!sidebar||window.innerWidth<=750)return;
 const sr=sidebar.getBoundingClientRect(),lr=selected.getBoundingClientRect();
 const bottom=sr.bottom-20,top=sr.top+20;
 if(lr.bottom>bottom+8)sidebar.scrollTop+=lr.bottom-bottom;
 else if(lr.top<top-8)sidebar.scrollTop-=top-lr.top;
}
function showSection(id, scroll=true){
 const sections=[...document.querySelectorAll('main > section')];
 const target=document.getElementById(id);
 const page=sections.find(section=>section===target||section.contains(target))||$('overview');
 currentSection=page.id;
 sections.forEach(section=>{section.hidden=section!==page;});
 if(STORE)refreshSection();
 const selected=id==='chan-study'?'watch':id==='reduction-preview'?id:page.id;
 const active=document.querySelector(`.nav-link[href="#${selected}"]`);
 if(active?.closest('details'))active.closest('details').open=true;
 setActiveNav(selected);
 if(scroll){
  if(target&&target!==page)target.scrollIntoView({block:'start'});
  else window.scrollTo({top:0,behavior:'instant'});
 }
}
function refreshSection(){
 if(document.hidden)return;
 switch(currentSection){
  case 'scanner': if(!scanStarting&&!scanJob?.running)void refreshV1Screen();break;
  case 'premarket': void refreshMarketContext();break;
  case 'daily-observe': void refreshDailyObserve();break;
  case 'after-close-picks': void refreshAfterClosePicks();break;
  case 'signals-t': void refreshTObserve();break;
  case 'settings': void refreshStrategy();break;
  case 'sectors': void refreshSectorFundFlow(false);break;
  case 'overview': case 'risk': case 'intraday': case 'signals-reduce': void refreshMonitor();break;
 }
}
function setupNavigation(){
 const update=()=>showSection(location.hash.slice(1)||'overview');
 document.querySelectorAll('a[href^="#"]').forEach(link=>link.addEventListener('click',event=>{
  const id=link.hash.slice(1);
  if(!document.getElementById(id))return;
  event.preventDefault();
  if(location.hash!==link.hash)history.pushState(null,'',link.hash);
  showSection(id);
 }));
 window.addEventListener('hashchange',update);
 window.addEventListener('popstate',update);
 update();
}


let chanHoldingsBusy=false;
async function checkAllHoldingsChan(){
 const box=$('chan-holdings-results'); if(!box||!STORE||chanHoldingsBusy)return;
 const holdings=STORE.config.positions||[];
 if(!holdings.length){box.innerHTML='<p class="tip">没有持仓台账。</p>';return;}
 const btn=$('chan-check-holdings');
 chanHoldingsBusy=true;
 if(btn)btn.disabled=true;
 box.innerHTML='<p class="tip">正在逐只读取真实历史日线。数据源可能限流，请不要多次重复点击。</p>';
 const parts=[];
 try{
  for(const p of holdings){
   try{
     const data=await api('/api/analyze/'+encodeURIComponent(p.code)+'?mode=live');
     const c=data.chan||{};const i=c.interpretation||{};
     const integrated=data.integrated||{};const t=data.technical||{};const swing=data.swing;const wording=swing?swing.label:(c.valid&&t.valid)?`${integrated.action||'继续观察'} · ${integrated.alignment||'待核验'} · ${i.phase||'结构待核验'}`:`继续观察 · ${!c.valid?(c.reason||'缠论历史数据不足'):(t.reason||'技术指标数据不足')}`;
     parts.push(`<article class="chan-holding"><div><strong>${escapeHtml(p.name)}（${escapeHtml(p.code)}）</strong><span class="${(integrated.action||'').includes('减仓')?'pnl-loss':(integrated.action||'').includes('买入')?'pnl-gain':''}">${escapeHtml(wording)}</span></div><p>${escapeHtml(swing?.summary||'等待完整证据')}</p><small>${escapeHtml(data.analysis_window?.label||'最近1年')}日线 ${c.raw_count??0} 根 · MACD ${escapeHtml(t.macd?.status||'未确认')} · 5日量比 ${escapeHtml(t.volume?.ratio5??'—')} · ${escapeHtml(data.score?.['日期']||'—')} · ${escapeHtml(c.confirmation||'未通过严格多级别验证')}</small><button class="btn small ghost" data-action="analyze" data-code="${escapeHtml(p.code)}">查看结构详情</button></article>`);
   }catch(e){parts.push(`<article class="chan-holding"><strong>${escapeHtml(p.name)}（${escapeHtml(p.code)}）</strong><p class="tip">历史数据获取失败：${escapeHtml(e.message)}。暂停判断。</p></article>`);}
   box.innerHTML=parts.join('');
  }
 }finally{
  chanHoldingsBusy=false;
  if(btn)btn.disabled=false;
 }
}
function init(){
 initRecommendationTabs();
 trackDraft($('strategy-settings-form'),()=>renderStrategy());
 if($('strategy-v2-form'))trackDraft($('strategy-v2-form'),()=>renderStrategy());
 for(const id of ['risk-form','account-form'])trackDraft($(id),()=>{if(STORE)renderLedgerForms(STORE);});
 $('plan-stop-save')?.addEventListener('click',saveProtectiveStop);
 initTObserve();for(const [id,handler] of [['strategy-settings-form',saveStrategySettings],['strategy-v2-form',saveStrategyV2Settings],['strategy-flow-form',saveStrategyFlow],['strategy-review-form',saveStrategyReview]])$(id)?.addEventListener('submit',handler);$('v2-apply-recommended')?.addEventListener('click',applyRecommendedV2);$('strategy-reconcile')?.addEventListener('click',reconcileStrategy);$('strategy-resume')?.addEventListener('click',resumeStrategy);$('plan-prepare')?.addEventListener('click',prepareTradePlan);$('plan-suggest')?.addEventListener('click',()=>loadExitSuggestion($('plan-form').elements.code.value));$('plan-manual')?.addEventListener('click',enableManualExitPlan);$('plan-form').elements.legacy_exit_only.addEventListener('change',updatePlanMode);$('strategy-flow-form').elements.date.value=new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());if($('quick-analysis-form'))$('quick-analysis-form').addEventListener('submit',event=>{event.preventDefault();if(!STORE){showToast('账户数据正在加载，请稍候');return;}runAnalysis(event.target.elements['code'].value.trim());});if($('reduction-form'))$('reduction-form').addEventListener('submit',simulateReduction);if($('manual-trade-form')){$('manual-trade-form').addEventListener('submit',saveManualTrade);$('manual-trade-form').elements['date'].value=new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());}if($('trades-refresh'))$('trades-refresh').addEventListener('click',()=>showTrades().catch(e=>showToast(e.message,true)));if($('curve-refresh'))$('curve-refresh').addEventListener('click',refreshCurve);refreshCurve();showTrades().catch(console.warn);if($('chan-check-holdings'))$('chan-check-holdings').addEventListener('click',checkAllHoldingsChan); setupNavigation(); $('daily-refresh').addEventListener('click',refreshDailyObserve);$('daily-restore-form').addEventListener('submit',restoreDaily);$('test-trade-popup').addEventListener('click',demoTradePopup);$('trade-popup-close').addEventListener('click',dismissTradePopup);$('trade-popup-dismiss').addEventListener('click',dismissTradePopup);$('trade-popup-detail').addEventListener('click',viewTradePopup);
 $('refresh').addEventListener('click',refresh);$('premarket-refresh').addEventListener('click',()=>{void refreshMarketContext();void refreshVix(true);});$('vix-refresh')?.addEventListener('click',()=>refreshVix(true));$('vix-test-popup')?.addEventListener('click',demoVixPopup);$('monitor-refresh').addEventListener('click',refreshMonitor);$('live-scan').addEventListener('click',()=>scan('live'));$('watch-form').addEventListener('submit',updateWatch);$('risk-form').addEventListener('submit',updateRisk);$('account-form').addEventListener('submit',updateAccount);$('position-form').addEventListener('submit',updatePosition);$('position-clear').addEventListener('click',clearPosition);$('plan-form').addEventListener('submit',saveTradePlan);$('plan-close').addEventListener('click',()=>$('plan-dialog').close());$('plan-reset').addEventListener('click',resetTradePlan);document.addEventListener('click',dynamicButton);
 setInterval(pollScan,3000);
 setInterval(()=>{$('clock').textContent=new Date().toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',month:'2-digit',day:'2-digit'})},15000);
 setInterval(()=>{if(!document.hidden&&visibleSection('overview','settings'))void refreshStrategy();},30000);
 setInterval(()=>{if(!document.hidden&&visibleSection('overview','risk','intraday','signals-reduce','signals-t'))void refreshMonitor();},6000);
 setInterval(()=>{if(!document.hidden&&visibleSection('scanner')&&!scanStarting&&!scanJob?.running)void refreshV1Screen();},6000);
 $('after-close-refresh').addEventListener('click',refreshAfterClosePicks);
 $('sector-flow-refresh')?.addEventListener('click',()=>refreshSectorFundFlow(true));
 $('sector-alert-form')?.addEventListener('submit',saveSectorAlertSettings);
 if($('sector-alert-form'))trackDraft($('sector-alert-form'),()=>{sectorFlowAlertSynced=false;renderSectorFundFlow();});
 $('pulse-refresh')?.addEventListener('click',()=>refreshMarketPulse(true));
 $('calendar-prev')?.addEventListener('click',e=>{const m=e.currentTarget.dataset.month;if(m)void refreshEventCalendar(m);});
 $('calendar-next')?.addEventListener('click',e=>{const m=e.currentTarget.dataset.month;if(m)void refreshEventCalendar(m);});
 $('calendar-today')?.addEventListener('click',()=>refreshEventCalendar(null));
 setInterval(()=>{if(!document.hidden&&visibleSection('overview'))void refreshMarketPulse(false);},180000);
 void refreshMarketPulse(false);
 void refreshEventCalendar(null);
 setInterval(()=>{if(!document.hidden&&visibleSection('sectors','risk'))void refreshSectorFundFlow(false);},45000);
 setInterval(()=>{if(!document.hidden&&visibleSection('after-close-picks'))void refreshAfterClosePicks();},60000);
 setInterval(()=>{if(!document.hidden)void refreshMarketContext();},6000);
 setInterval(()=>{if(!document.hidden)void refreshVix(false);},90000);
 void refreshVix(false);
 document.addEventListener('visibilitychange',()=>{if(!document.hidden)void refresh();});
 window.addEventListener('pageshow',e=>{if(e.persisted)void refresh();});
 void refresh();
}
document.addEventListener('DOMContentLoaded',init);
