(() => {
'use strict';

const byId = suffix => document.getElementById('market-activity-' + suffix);
const seenKey = 'hengshi_market_activity_seen';
const seen = new Set();
const lifetime = 2 * 60 * 1000;
const clock = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai', hour:'2-digit', minute:'2-digit', hourCycle:'h23'});
let busy = false, popupExpiry;

function readSeen() {
  try {
    for (const id of JSON.parse(localStorage.getItem(seenKey) || '[]')) seen.add(id);
  } catch {}
}

function notify(detail) {
  document.dispatchEvent(new CustomEvent('hengshi-market-alert', {detail}));
}

function showAlert(data) {
  const event = data.last_event;
  const age = Date.now() - Date.parse(event?.market_at);
  if (data.status !== 'watching' || !Number.isFinite(age) || age < 0 || age >= lifetime) {
    clearTimeout(popupExpiry);
    notify(null);
    return;
  }
  if (typeof event.id !== 'string' || !event.id || !['up','down'].includes(event.direction) ||
      typeof event.title !== 'string' || typeof event.body !== 'string') return;
  readSeen();
  if (seen.has(event.id)) return;
  seen.add(event.id);
  try { localStorage.setItem(seenKey, JSON.stringify([...seen].slice(-60))); } catch {}
  clearTimeout(popupExpiry);
  notify(event);
  popupExpiry = setTimeout(() => notify(null), lifetime - age);
}

function signedPct(value) {
  return Number.isFinite(value) ? (value > 0 ? '+' : '') + value.toFixed(2) + '%' : '—';
}

function render(data) {
  const status = byId('status');
  if (!status) return;
  const labels = {watching:'监测中', waiting:'等待有效行情与历史基线', closed:'非交易时段', stale:'行情暂不可用'};
  const label = labels[data.status] || labels.waiting;
  if (status.textContent !== label) status.textContent = label;
  const watching = data.status === 'watching';
  status.className = watching ? 'pill' : 'pill muted';
  byId('metrics').hidden = !watching;
  byId('amount').textContent = Number.isFinite(data.amount_yi) ? data.amount_yi.toFixed(1) + ' 亿' : '—';
  byId('ratio').textContent = Number.isFinite(data.ratio) && Number.isFinite(data.baseline_yi) ?
    data.ratio.toFixed(2) + ' 倍 · ' + data.baseline_yi.toFixed(1) + ' 亿' : '—';
  byId('sh').textContent = signedPct(data.sh_pct);
  byId('sz').textContent = signedPct(data.sz_pct);
  const observed = Date.parse(data.observed_at);
  byId('time').hidden = !watching || !Number.isFinite(observed);
  byId('time').textContent = Number.isFinite(observed) ? '行情截至北京时间 ' + clock.format(observed) : '';
  const event = data.last_event;
  const marketAt = Date.parse(event?.market_at);
  byId('last').hidden = !event || !Number.isFinite(marketAt);
  byId('last').textContent = byId('last').hidden ? '' :
    '最近异动 ' + clock.format(marketAt) + ' · ' + event.title + '。' + event.body;
}

async function refresh() {
  if (busy || document.hidden) return;
  busy = true;
  try {
    const response = await fetch('/api/market-activity', {credentials:'same-origin', cache:'no-store'});
    if (!response.ok) throw Error('读取失败');
    const data = await response.json();
    render(data);
    if (!document.hidden) showAlert(data);
  } catch {
    const stale = {status:'stale'};
    render(stale);
    showAlert(stale);
  } finally {
    busy = false;
  }
}

document.addEventListener('DOMContentLoaded', () => {
  refresh();
  setInterval(refresh, 20000);
  document.addEventListener('visibilitychange', refresh);
  window.addEventListener('pageshow', event => { if (event.persisted) refresh(); });
});
})();
