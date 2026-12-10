import {workouts, lessons} from '/jinjie/plans.js';
const view=document.querySelector('#view');
const status=document.querySelector('#system');
const epoch='2026-12-03';
const storageKey='hengshi.daily-progress.v1';
const dayMs=86400000;
const weekdays=['周日','周一','周二','周三','周四','周五','周六'];
const defaults={start:epoch, habits:['喝水','按时吃饭','减少久坐','按时准备睡觉'], schedule:[0,1,2,3,4,5,6]};
let settings=defaults, records={}, date=today(), page='today', week=0, draft, dirty=false, busy=false, ready=false;
function today(){return new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date());}
const shift=(d,n)=>new Date(Date.parse(d)+n*dayMs).toISOString().slice(0,10);
const weekday=d=>new Date(d+'T00:00Z').getUTCDay();
const day=d=>Math.round((Date.parse(d)-Date.parse(settings.start))/dayMs)+1;
const rate=(a,b)=>b?Math.round(a*1000/b)/10:0;
const pct=(a,b)=>b?rate(a,b)+'%':'—';
const esc=value=>String(value??'').replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
const names=['健身','英语','生活习惯'];
function bounds(d){return day(d)>=1&&day(d)<=90;}
const clamp=d=>d<settings.start?settings.start:d>shift(settings.start,89)?shift(settings.start,89):d;
function counts(row){return row?.counts??(row?.groups??[[],[],[]]).map(group=>[group.filter(item=>item.done).length,group.length]);}
function summarize(rows){return rows.flatMap(counts).reduce(([a,b],[c,d])=>[a+c,b+d],[0,0]);}
function streak(){
 const dates=Object.keys(records).filter(d=>d<=today()).sort();
 let best=0, run=0, previous='';
 for(const d of dates){run=previous&&shift(previous,1)===d?run+1:1;best=Math.max(best,run);previous=d;}
 return [previous>=shift(today(),-1)?run:0,best,dates.length];
}
function task(raw){const [label,detail='']=raw.split('|');return {label,detail,done:false};}
function makeDraft(d){
 if(records[d]?.groups)return structuredClone(records[d]);
 const [workout,minutes,exercises]=workouts[settings.schedule[weekday(d)]];
 const [lesson,...phrases]=lessons[weekday(d)];
 const practice='录制一段关于「'+lesson+'」的回答';
 return {workout,minutes,lesson,phrases,note:'',condition:'normal',conditionNote:'',
  groups:[exercises.map(task),['听读与跟读|5分钟，逐句朗读下方例句','替换关键词开口说|5分钟，每句独立造一个新句子',practice+'|5分钟，说45–60秒，回听后重录一次'].map(task),settings.habits.map(label=>({label,detail:'',done:false}))]};
}
function navigation(){
 document.querySelectorAll('[data-page]').forEach(button=>{
  const target=button.dataset.page;
  button.disabled=!ready&&target!=='today';
  if(target===page)button.setAttribute('aria-current','page');
  else button.removeAttribute('aria-current');
 });
}
function leave(){return !busy&&(!dirty||confirm('当前修改还没保存。离开此页？'));}
function open(next,d){if((!ready&&next!=='today')||!leave())return;dirty=false;page=next;if(d)date=d;else if(next==='today')date=clamp(today());if(next==='today')draft=makeDraft(date);render();}
function dateControls(){
 return `<div class="controls"><input id="date" aria-label="查看日期" type="date" min="${settings.start}" max="${shift(settings.start,89)}" value="${date}"><select aria-label="查看计划天数" id="day">${Array.from({length:90},(_,i)=>`<option value="${i+1}" ${i+1===day(date)?'selected':''}>Day ${i+1}</option>`).join('')}</select></div>`;
}
function checkGroup(group){return draft.groups[group].map((item,i)=>`<label class="check"><input type="checkbox" data-group="${group}" data-item="${i}" ${ready?'':'disabled'} ${item.done?'checked':''}><span>${esc(item.label)}${item.detail?`<small>${esc(item.detail)}</small>`:''}</span></label>`).join('')||'<p class="muted">暂无打卡项，可在计划设置中添加。</p>';}
const needsRest=()=>draft.condition!=='normal'||Boolean(draft.conditionNote.trim());
function daily(){
 const row=records[date], historical=Boolean(row?.counts), [done,total]=summarize([historical?row:draft]);
 const [current,best,logged]=streak(), [allDone,allTotal]=summarize(Object.values(records));
 return `<section class="hero"><div><div class="eyebrow">${date} · ${weekdays[weekday(date)]} · ${date===today()?'今日打卡':'日期记录'}</div><h1>${bounds(date)?'Day '+day(date)+' <small>/ 90</small>':date}</h1><p>${historical?esc(row.workout??'历史汇总'):`${esc(draft.workout)} <span>·</span> ${esc(draft.lesson)}`}</p></div><div class="ring" id="ring" ${ready?'':'hidden'}><div><span id="dayRate">${pct(done,total)}</span><small>当日完成率</small></div></div></section>
 <section class="stats" aria-label="打卡统计" ${ready?'':'hidden'}><div class="stat"><span>连续打卡</span><strong>${current} 天</strong></div><div class="stat"><span>累计完成率</span><strong>${pct(allDone,allTotal)}</strong></div><div class="stat"><span>已记录 / 最长连续</span><strong>${logged} / ${best} 天</strong></div></section>
 <div class="head"><h2>每日任务</h2>${dateControls()}</div>
 ${today()!==clamp(today())?`<p class="notice">今天在当前 90 天计划范围之外。正在显示 ${date}，可在计划设置中调整起始日。</p>`:''}
 ${historical?`<section class="card"><h3>已导入的历史汇总</h3><p class="muted">已记录各类完成数量。逐项明细和身体状态未记录。</p>${counts(row).map(([a,b],i)=>`<div class="summary">${names[i]} · 完成 ${a}/${b} · 未完成 ${b-a}</div>`).join('')}<label class="field"><span>补充备注</span><textarea id="legacyNote" maxlength="1500">${esc(row.note)}</textarea></label><button class="btn primary" id="saveLegacy">保存补充备注</button></section>`:`
 <div class="grid"><div class="stack"><section class="card"><div class="head"><h3>居家训练</h3><span class="tag">${draft.minutes} 分钟</span></div><p>${esc(draft.workout)} · 初学者</p><p class="muted">力量训练组间休息约 45–90 秒，按状态放慢节奏。</p><p id="recovery" class="notice" ${needsRest()?'':'hidden'}>今天可以降低强度或休息。身体不适时先停止训练，恢复后再继续。</p>${checkGroup(0)}</section>
 <section class="card"><div class="head"><h3>英语口语</h3><span class="tag orange">15 分钟</span></div><p>${esc(draft.lesson)}</p>${checkGroup(1)}${draft.phrases.map(p=>{const [en,zh]=p.split('|');return `<div class="phrase"><strong lang="en">${esc(en)}</strong><small>${esc(zh)}</small></div>`;}).join('')}</section></div>
 <div class="stack"><section class="card"><h3>生活习惯</h3>${checkGroup(2)}</section><section class="card" ${ready?'':'hidden'}><h3>身体状态与备注</h3><label class="field"><span>身体状态</span><select id="condition">${Object.entries({normal:'正常',tired:'疲劳',unwell:'身体不适'}).map(([value,label])=>`<option value="${value}" ${value===draft.condition?'selected':''}>${label}</option>`).join('')}</select></label><label class="field"><span>疲劳或不适备注</span><textarea id="conditionNote" maxlength="1500">${esc(draft.conditionNote)}</textarea></label><label class="field"><span>打卡备注</span><textarea id="note" maxlength="1500" placeholder="今天做得怎么样？">${esc(draft.note)}</textarea></label></section>
 <section class="card" ${ready?'':'hidden'}><h3>遗漏项提醒</h3><p id="missing"></p><div id="missingList"></div><button class="btn primary" id="save" ${date>today()?'disabled':''}>保存打卡</button>${date>today()?'<p class="muted">这一天尚未到来，可提前查看任务。</p>':''}</section></div></div>`}
 `;
}
function drawProgress(){
 if(!ready||!document.querySelector('#missing'))return;
 const [a,b]=summarize([draft]);
 document.querySelector('#dayRate').textContent=pct(a,b);
 document.querySelector('#ring').style.setProperty('--pct',rate(a,b)+'%');
 document.querySelector('#missing').textContent=a===b?'已勾选全部任务':`还有 ${b-a} 项未完成`;
 document.querySelector('#missingList').innerHTML=draft.groups.map((items,i)=>{
  const left=items.filter(item=>!item.done).map(item=>esc(item.label));
  return left.length?`<details class="field"><summary>${names[i]} · ${left.length} 项</summary><small>${left.join('、')}</small></details>`:'';
 }).join('');
}
function rowLink(d,row){
 const [a,b]=summarize([row]);
 return `<button class="listrow" data-date="${d}"><span>${d} · ${bounds(d)?'Day '+day(d):'计划范围外'}<br><small>${row.counts?esc(row.workout??'历史汇总'):esc(row.workout)+' · '+esc(row.lesson)}</small></span><strong>${pct(a,b)}</strong></button>`;
}
function history(){
 const sorted=Object.keys(records).sort().reverse();
 const first=settings.start, last=shift(settings.start,89), end=today()<last?today():last;
 const omitted=[];
 for(let d=first;d<end||d===end&&d<today();d=shift(d,1))if(!records[d])omitted.push(d);
 return `<div class="head"><h2>训练与英语任务历史</h2>${dateControls()}</div><section class="card"><p>按日期或 Day 查看训练、英语内容及各项完成情况。记录保留当日的任务快照。</p><button id="jump" class="btn">查看所选日期</button><div class="recordList">${sorted.map(d=>rowLink(d,records[d])).join('')||'<p>暂无打卡记录。</p>'}</div></section><section class="card recordList"><h3>本浏览器未记录日期</h3>${omitted.length?`<p>本浏览器有 ${omitted.length} 个计划日期尚未保存记录。</p><div class="controls">${omitted.slice().reverse().map(d=>`<button class="btn" data-date="${d}">${d}</button>`).join('')}</div>`:'<p>本浏览器没有待补记的已过计划日期。</p>'}</section>`;
}
function review(){
 const monday=shift(settings.start,-((weekday(settings.start)+6)%7));
 const weeks=Math.ceil((89+(weekday(settings.start)+6)%7+1)/7);
 const start=shift(monday,week*7);
 const dates=Array.from({length:7},(_,i)=>shift(start,i));
 const rows=dates.filter(bounds).map(d=>records[d]).filter(Boolean);
 const [a,b]=summarize(rows);
 return `<div class="head"><h2>周复盘</h2><select aria-label="查看计划周" id="week">${Array.from({length:weeks},(_,i)=>`<option value="${i}" ${week===i?'selected':''}>第 ${i+1} 周 · ${shift(monday,i*7).slice(5)}</option>`).join('')}</select></div>
 <section class="card"><h3>${start} 至 ${shift(start,6)}</h3><p class="muted">已记录 ${rows.length} 天 · 完成 ${a}/${b} 项 · 完成率 ${pct(a,b)}</p>
 <div class="weekgrid">${dates.map(d=>{const row=records[d];return `<button data-date="${d}" ${bounds(d)?'':'disabled'}>${weekdays[weekday(d)]} ${d.slice(8)}<small>${!bounds(d)?'计划外':row?pct(...summarize([row])):d<today()?'漏打卡':'待打卡'}</small></button>`;}).join('')}</div>
 ${names.map((name,i)=>{const [x,y]=rows.map(row=>counts(row)[i]).reduce(([a,b],[c,d])=>[a+c,b+d],[0,0]);return `<div class="summary"><strong>${name}</strong> · ${x}/${y} · ${pct(x,y)} · 未完成 ${y-x} 项</div>`;}).join('')}
 <label class="field"><span>本周复盘备注</span><textarea id="weekNote" maxlength="1500" placeholder="本周做得好的一件事，以及下周想调整的一件事">${esc(settings.weekNotes?.[start])}</textarea></label><button class="btn primary" id="saveWeek" data-week-start="${start}">保存周复盘</button></section>`;
}
function plan(){
 return `<div class="head"><h2>计划设置</h2></div><section class="card"><h3>计划日期与每周训练</h3><p class="muted">修改起始日会重新计算 Day 编号。已保存记录仍按原日期和任务内容保留。</p><label class="field"><span>Day 1 日期</span><input id="start" type="date" min="2020-01-01" max="2099-12-31" value="${settings.start}"></label><div class="grid">${weekdays.map((_,i)=>{const j=(i+1)%7;return `<label class="field"><span>${weekdays[j]}</span><select data-workout="${j}">${workouts.map(([title],k)=>`<option value="${k}" ${settings.schedule[j]===k?'selected':''}>${esc(title)}</option>`).join('')}</select></label>`;}).join('')}</div><label class="field"><span>生活习惯打卡项，每行一项</span><textarea id="habits" maxlength="1200">${esc(settings.habits.join('\n'))}</textarea></label><button class="btn primary" id="saveSettings">保存计划</button></section>`;
}
function render(){
 navigation();
 view.innerHTML=({today:daily,history,review,settings:plan})[page]();
 drawProgress();
}
function save(button,path,payload,apply) {
 if (!ready || busy) return;
 busy = true;
 button.disabled = true;
 const next = path === 'settings'
  ? {settings: payload, records}
  : {settings, records: {...records, [path.slice('records/'.length)]: payload}};
 try {
  localStorage.setItem(storageKey, JSON.stringify(next));
  apply();
  status.textContent = '已保存到当前浏览器。';
 } catch {
  status.textContent = '保存失败。请确认浏览器允许储存网页数据，当前输入仍保留。';
 } finally {
  busy = false;
  button.disabled = false;
 }
}
function chooseDate(d){
 if(!d||!bounds(d)){render();return;}
 if(page==='history'){date=d;render();return;}
 if(!leave()){document.querySelector('#date').value=date;document.querySelector('#day').value=day(date);return;}
 date=d;draft=makeDraft(date);dirty=false;render();
}
document.querySelector('nav').addEventListener('click',e=>{
 if(!e.target.dataset.page)return;
 const next=e.target.dataset.page;
 if(next==='review'&&page!=='review'){
  const d=clamp(today());
  week=Math.floor((day(d)-1+(weekday(settings.start)+6)%7)/7);
 }
 open(next);
});
view.addEventListener('change',e=>{
 const t=e.target;
 if(t.id==='date')chooseDate(t.value);
 if(t.id==='day')chooseDate(shift(settings.start,Number(t.value)-1));
 if(t.id==='week'){if(leave()){week=Number(t.value);dirty=false;render();}else t.value=week;}
 if(t.dataset.group!==undefined){draft.groups[t.dataset.group][t.dataset.item].done=t.checked;dirty=true;drawProgress();}
 if(t.id==='condition'){draft.condition=t.value;dirty=true;document.querySelector('#recovery').hidden=!needsRest();}
 if(t.dataset.workout!==undefined)dirty=true;
});
view.addEventListener('input',e=>{
 const t=e.target;
 if(t.id==='conditionNote'||t.id==='note'){draft[t.id]=t.value;dirty=true;if(t.id==='conditionNote')document.querySelector('#recovery').hidden=!needsRest();}
 if(['legacyNote','weekNote','start','habits'].includes(t.id))dirty=true;
});
view.addEventListener('click',e=>{
 const t=e.target.closest('button');
 if(!t)return;
 if(t.dataset.date||t.id==='jump'){
  const d=t.dataset.date??date;
  if(bounds(d)){open('today',d);}
  else if(records[d]&&leave()){
   page='today';date=d;draft=makeDraft(date);dirty=false;render();
  }
 }
 if(t.id==='save'||t.id==='saveLegacy'){
  if(date>today())return;
  const d=date;
  const payload=t.id==='save'?structuredClone(draft):{...records[d],note:document.querySelector('#legacyNote').value};
  const sent=t.id==='save'?JSON.stringify(draft):JSON.stringify(payload.note);
  save(t,'records/'+d,payload,()=>{
   records[d]=payload;
   dirty=t.id==='save'?JSON.stringify(draft)!==sent:JSON.stringify(document.querySelector('#legacyNote').value)!==sent;
   if(!dirty)render();
  });
 }
 if(t.id==='saveWeek'){
  const notes={...settings.weekNotes,[t.dataset.weekStart]:document.querySelector('#weekNote').value};
  const payload={...settings,weekNotes:notes};
  save(t,'settings',payload,()=>{settings=payload;dirty=document.querySelector('#weekNote').value!==notes[t.dataset.weekStart];});
 }
 if(t.id==='saveSettings'){
  const start=document.querySelector('#start');
  if(!start.value||!start.reportValidity()){start.focus();return;}
  const payload={...settings,start:start.value,habits:[...new Set(document.querySelector('#habits').value.split('\n').map(s=>s.trim()).filter(Boolean))].slice(0,30),schedule:[]};
  const inputValues=JSON.stringify([...view.querySelectorAll('input,textarea,select')].map(input=>input.value));
  view.querySelectorAll('[data-workout]').forEach(s=>payload.schedule[s.dataset.workout]=Number(s.value));
  save(t,'settings',payload,()=>{settings=payload;date=clamp(date);dirty=inputValues!==JSON.stringify([...view.querySelectorAll('input,textarea,select')].map(input=>input.value));});
 }
});
window.addEventListener('beforeunload',event=>{if(dirty){event.preventDefault();event.returnValue='';}});
function validDay(value) {
 return typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value) &&
  Number.isFinite(Date.parse(value)) && new Date(value).toISOString().slice(0,10) === value;
}

function validRecord(value) {
 if (!value || typeof value !== 'object') return false;
 return Array.isArray(value.groups) && value.groups.length === 3 &&
  value.groups.every(group => Array.isArray(group) && group.every(item =>
   item && typeof item.label === 'string' && typeof item.done === 'boolean')) &&
  Array.isArray(value.phrases) && value.phrases.every(phrase => typeof phrase === 'string') &&
  Number.isFinite(value.minutes) && typeof value.conditionNote === 'string';
}

function restore() {
 const saved = JSON.parse(localStorage.getItem(storageKey) || '{}');
 if (!saved || typeof saved !== 'object') return;
 const stored = saved.settings || {};
 settings = {
  start: validDay(stored.start) ? stored.start : defaults.start,
  habits: Array.isArray(stored.habits) ? stored.habits.filter(h => typeof h === 'string').slice(0,30) : defaults.habits,
  schedule: Array.isArray(stored.schedule) && stored.schedule.length === 7 &&
   stored.schedule.every(i => Number.isInteger(i) && i >= 0 && i < workouts.length) ? stored.schedule : defaults.schedule,
  weekNotes: stored.weekNotes && typeof stored.weekNotes === 'object' ? stored.weekNotes : {},
 };
 records = Object.fromEntries(Object.entries(saved.records || {}).filter(([date,record]) =>
  validDay(date) && validRecord(record)));
}

try {
 restore();
 status.textContent = '';
} catch {
 status.textContent = '暂时无法读取本浏览器的打卡记录。';
}
ready = true;
date = clamp(today());
draft = makeDraft(date);
render();
