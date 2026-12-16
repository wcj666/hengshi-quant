(() => {
'use strict';
window.hengshiActionCenter = true;

const node = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, char =>
  ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[char]));
const amount = value => Number.isFinite(value) ? '¥' + value.toFixed(2) : '—';
const price = value => Number.isFinite(value) ? value.toFixed(4).replace(/(\.\d{3})0$/, '$1') : '—';
const metric = (label, value) => '<div><dt>' + esc(label) + '</dt><dd>' + esc(value) + '</dd></div>';
const list = values => values.length ? '<ul>' + values.map(value => '<li>' + esc(value) + '</li>').join('') + '</ul>' : '';
const quantity = value => value == null ? '—' : value + ' 股/份';

let busy = false, audio = null, sound = false, preferencesDirty = false, loadedPrefs = false;
let current = null, generation = 0, desktopTest = '';
let token = document.querySelector?.('meta[name="csrf-token"]')?.content || '';
let heldBottomAlerts = [], marketBottomAlert = null;
const notices = new Map();
try {
  for (const [key, value] of JSON.parse(localStorage.getItem('hengshi_strong_alert_counts') || '[]')) notices.set(key, value);
} catch {}

// Standalone pages do not share the dashboard's request helpers or its token.
async function actionApi(path, method = 'GET', payload) {
  for (let attempt = 0; attempt < 2; attempt++) {
    if (method !== 'GET' && !token) {
      const session = await fetch('/api/session', {credentials:'same-origin', cache:'no-store'});
      const data = await session.json();
      if (!session.ok || !data.csrf_token) throw Error('安全会话恢复失败，请刷新页面后重试');
      token = data.csrf_token;
    }
    const options = {method, credentials:'same-origin', cache:'no-store'};
    if (method !== 'GET') options.headers = {'X-CSRF-Token':token};
    if (payload !== undefined) {
      options.headers = {...options.headers, 'Content-Type':'application/json'};
      options.body = JSON.stringify(payload);
    }
    const response = await fetch(path, options);
    const data = await response.json();
    if (attempt === 0 && response.status === 403 && data.code === 'csrf_expired') {
      token = '';
      continue;
    }
    if (!response.ok || data.error) throw Error(data.error || '读取失败');
    return data;
  }
}

function beep() {
  if (!sound || !audio || ['suspended','interrupted','closed'].includes(audio.state)) return false;
  const oscillator = audio.createOscillator(), gain = audio.createGain();
  oscillator.connect(gain);
  gain.connect(audio.destination);
  oscillator.frequency.value = 760;
  gain.gain.value = .08;
  oscillator.start();
  gain.gain.exponentialRampToValueAtTime(.001, audio.currentTime + .35);
  oscillator.stop(audio.currentTime + .4);
  return true;
}

function resetAlerts(message) {
  current = null;
  node('strong-alerts')?.replaceChildren();
  heldBottomAlerts = [];
  drawBottom();
  if (node('action-status')) node('action-status').textContent = message;
  if (node('action-cards')) node('action-cards').innerHTML = '<p class="tip">实时行动卡已撤销，恢复数据后重新核验。</p>';
  if (node('action-note')) node('action-note').textContent = '';
}

function renderThreshold(item) {
  const direction = item.direction === 'at_or_above' ? '≥' : '≤';
  let detail = '等待有效报价';
  if (Number.isFinite(item.distance)) {
    const pct = Number.isFinite(item.distance_pct) ? '（' + item.distance_pct.toFixed(2) + '%）' : '';
    detail = item.distance > 0 ? '还差 ' + price(item.distance) + ' 元' + pct :
      Number.isFinite(item.max_price) && -item.distance > item.max_price - item.price + 1e-8 ?
        '已超过最高接受价' : '价格已到位';
  }
  const basisBadge = item.basis ? ' <span class="cost-basis-tag' + (item.unconfirmed ? ' pending' : '') + '">' + esc(item.basis) + '</span>' : '';
  const nearBadge = item.near ? '<span class="near-badge">临近预警</span>' : '';
  return '<li><b>' + esc(item.label + ' ' + direction + ' ' + price(item.price)) +
    '</b>' + basisBadge + (item.max_price == null ? '' : ' · 最高接受价 ' + price(item.max_price)) +
    ' · ' + esc(detail) + nearBadge + '</li>';
}

function renderT(t) {
  if (!t) return '';
  const values = [];
  if (t.cycle) {
    values.push(metric('实际卖出均价', price(t.sell_price)), metric('尚未接回', quantity(t.remaining_quantity)));
    if (t.buyback_cap != null) values.push(metric('接回最高参考价（风控）', price(t.buyback_cap)));
  } else if (t.opening_price_floor != null) {
    values.push(metric('分时均价', price(t.vwap)), metric('按成本推算的高抛参考门槛', price(t.opening_price_floor)));
    if (t.cost_buyback_cap != null) values.push(metric('试算接回上限（假设卖出）', price(t.cost_buyback_cap)));
  }
  if (!t.cycle && t.available_quantity != null) {
    values.push(metric('已核对可卖', quantity(t.available_quantity)));
    if (t.minimum_spread == null && t.t_capacity != null) values.push(metric('T测算数量上限', quantity(t.t_capacity)));
  }
  if (t.break_even_buy_price != null) values.push(metric(t.cycle ? '本轮保本接回价' : '试算保本接回价', price(t.break_even_buy_price)));
  if (t.minimum_spread != null) {
    values.push(metric('至少需要的价差（元/股或份）', price(t.minimum_spread)),
                metric('本次测算数量', quantity(t.break_even_quantity)));
  }
  const cost = t.minimum_gross == null ? '' :
    '<p>毛价差风控门槛 ' + amount(t.minimum_gross) + ' · 费用与滑点预留 ' + amount(t.fee_reserve) +
    ' · 预计往返费用 ' + (t.fee_basis?.includes('reserve')
      ? '待核验，按 ' + amount(t.fee_coverage_assumption) + ' 覆盖试算' : amount(t.estimated_roundtrip_fee)) + '。</p>';
  const distance = t.distance_to_cap > 0 ?
    '<p>现价高于接回上限 ' + price(t.distance_to_cap) + ' 元，等待；尾盘不追价接回。</p>' : '';
  const checks = [...new Set([...(t.blockers || []), ...(t.checks || []).map(check => check.detail)])]
    .filter(detail => detail && detail !== t.reason);
  return '<div class="action-t"><h4>做 T · ' + esc(t.status) + '</h4>' +
    (values.length ? '<dl>' + values.join('') + '</dl>' : '') + cost + distance +
    (t.reason ? '<p>' + esc(t.reason) + '</p>' : '') + list(checks) + '</div>';
}

function renderCard(card, open) {
  const thresholds = card.thresholds || [];
  const expireLocal = card.expires_at ? new Date(card.expires_at).toLocaleTimeString('zh-CN',
    {timeZone:'Asia/Shanghai', hour12:false}) : '';
  const context = [
    card.quote_at && '报价时间 ' + new Date(card.quote_at).toLocaleTimeString('zh-CN', {timeZone:'Asia/Shanghai', hour12:false}),
    expireLocal && '本轮核验有效至 ' + expireLocal,
    card.plan?.valid_on && '计划有效日 ' + card.plan.valid_on
  ].filter(Boolean).join(' · ');
  const ctxParts = [];
  if (card.sector_context) {
    const sc = card.sector_context;
    if (Number.isFinite(sc.index_pct)) ctxParts.push((sc.index_name || '指数') + ' ' + (sc.index_pct >= 0 ? '+' : '') + sc.index_pct.toFixed(2) + '%');
    if (sc.sector && Number.isFinite(sc.sector_pct)) ctxParts.push(sc.sector + ' ' + (sc.sector_pct >= 0 ? '+' : '') + sc.sector_pct.toFixed(2) + '%');
  }
  const copyBtn = card.order_checklist ? '<button type="button" class="btn small ghost action-copy-btn" data-copy-checklist="' +
    esc(card.order_checklist) + '">复制下单核对要素</button>' : '';
  const curStop = Number(card.plan?.stop_loss || 0);
  const raiseBtn = (Number.isFinite(card.raise_stop_to) && card.raise_stop_to > curStop + 1e-6 && curStop > 0)
    ? '<button type="button" class="btn small primary action-raise-stop-btn" data-raise-code="' + esc(card.code) +
      '" data-raise-stop="' + esc(card.raise_stop_to) + '" data-raise-name="' + esc(card.name) +
      '">复核并上移止损至估算价 ' + esc(price(card.raise_stop_to)) + '</button>' : '';
  const cl = card.cost_levels;
  const applyCostBtn = (cl && (card.plan_source === 'cost_preview' || card.plan_source === 'stop_only' || card.cost_plan_stale))
    ? '<button type="button" class="btn small primary action-apply-cost-btn" data-apply-cost-code="' + esc(card.code) +
      '" data-apply-cost-name="' + esc(card.name) + '" data-apply-cost-basis="' + esc(cl.basis || '') +
      '" data-apply-cost-stop="' + esc(cl.stop_loss) + '" data-apply-cost-tp1="' + esc(cl.take_profit_1) +
      '" data-apply-cost-tp2="' + esc(cl.take_profit_2) + '">' +
      (card.cost_plan_stale ? '按新比例重算成本止损止盈' : '按成本锁定止损止盈') + '</button>' : '';
  const sourceLabels = {
    auto_cost: ['auto', '按买入成本自动测算'],
    cost_preview: ['preview', '按买入成本预估（待锁定）'],
    stop_only: ['partial', '已锁止损 · 止盈按成本预估'],
    manual: ['manual', '已手工锁定计划'],
  };
  const sourceInfo = sourceLabels[card.plan_source];
  const sourceBadge = sourceInfo
    ? '<span class="cost-source-badge ' + sourceInfo[0] + '">' + esc(sourceInfo[1]) + '</span>' : '';
  const pnlText = Number.isFinite(card.cost_pnl_pct)
    ? (card.cost_pnl_pct >= 0 ? '+' : '') + card.cost_pnl_pct.toFixed(2) + '%' : null;
  return '<article class="action-card ' + esc(card.state) + '"><div class="action-heading"><strong>' +
    esc(card.name) + ' ' + esc(card.code) + '</strong><span>' + sourceBadge + '<b>' + esc(card.label) + '</b></span></div>' +
    (ctxParts.length ? '<p class="action-context-bar">联动环境：' + esc(ctxParts.join(' · ')) + '</p>' : '') +
    '<p>' + esc(card.reason) +
    '</p><dl>' + metric(card.side === 'sell' ? '卖出参考价' : '最新参考价', price(card.price)) +
    (Number.isFinite(card.cost) ? metric('买入成本', price(card.cost)) : '') +
    (pnlText != null ? metric('成本盈亏', pnlText) : '') +
    metric('本次核验上限', quantity(card.quantity)) +
    (card.available_quantity == null ? '' : metric('券商记录可卖', quantity(card.available_quantity))) +
    (card.estimated_cash_after == null ? '' : metric('扣预计费用后现金', amount(card.estimated_cash_after))) +
    (card.cash_after == null ? '' : metric('预留后保守可用现金', amount(card.cash_after))) +
    '</dl>' + (thresholds.length ? '<ul class="action-thresholds">' + thresholds.map(renderThreshold).join('') + '</ul>' : '') +
    list(card.blockers || []) + (context ? '<p>' + esc(context) + '</p>' : '') +
    (card.notification ? '<p class="action-notice">' + esc(card.notification) + '</p>' : '') +
    (card.validation_status ? '<p class="action-notice">' + esc(({pending:'待验证观察',excluded:'已停用强提醒',verified:'本次分段验证通过',risk:'保留风险提醒'})[card.validation_status]) + '：' + esc(card.validation_reason) + '</p>' : '') +
    (card.followup ? '<p class="action-notice">原目标 ' + esc(card.original_target) + '，已成交 ' + esc(card.filled_before) + '，剩余目标 ' + esc(card.remaining_target) + ' 股/份。每次执行前重新核对可卖数量。</p>' : '') +
    renderT(card.t) + '<details data-card-code="' + esc(card.code) + '"' + (open ? ' open' : '') +
    '><summary>有效期、失效条件与费用</summary>' +
    (card.plan?.signal_date ? '<p>计划信号日 ' + esc(card.plan.signal_date) + '。</p>' : '') +
    (card.reserved_cost != null ? '<p>预计手续费 ' + amount(card.estimated_fee) + ' · 额外安全预留 ' + amount(card.safety_reserve) + '。' + esc(card.fee_note) + '</p>' : '') +
    list(card.cancel || []) + (card.inventory_at ? '<p>券商数量记录于 ' + esc(card.inventory_at) + '</p>' : '') +
    '</details>' + applyCostBtn + raiseBtn + copyBtn + (card.alert_id && card.quantity != null ? '<a href="/trade-reconcile?alert_id=' + encodeURIComponent(card.alert_id) +
      '">登记实际成交</a>' : '') + '</article>';
}

function drawSafetyDistances(rows) {
  const wrap = node('safety-distance-wrap');
  if (!wrap) return;
  if (!rows || !rows.length) { wrap.hidden = true; wrap.innerHTML = ''; return; }
  const levelCell = (val, isAuto, unconfirmed) => {
    if (!Number.isFinite(val)) return '—';
    const tag = unconfirmed ? '<small class="safety-auto">（成本待锁）</small>'
      : isAuto ? '<small class="safety-auto">（成本）</small>' : '';
    return esc(price(val)) + tag;
  };
  const body = rows.map(row => {
    const stopText = Number.isFinite(row.stop_distance_pct)
      ? (row.stop_distance_pct <= 0 ? '已触及' : row.stop_distance_pct.toFixed(2) + '%')
      : (Number.isFinite(row.stop_loss) ? '等待报价' : '未设止损');
    const tp1Text = Number.isFinite(row.tp1_distance_pct)
      ? (row.tp1_distance_pct <= 0 ? '已到位' : row.tp1_distance_pct.toFixed(2) + '%')
      : (Number.isFinite(row.take_profit_1) ? '等待报价' : '—');
    const tp2Text = Number.isFinite(row.tp2_distance_pct)
      ? (row.tp2_distance_pct <= 0 ? '已到位' : row.tp2_distance_pct.toFixed(2) + '%')
      : (Number.isFinite(row.take_profit_2) ? '等待报价' : '—');
    const cls = row.near_stop ? 'safety-near' : Number.isFinite(row.stop_distance_pct) ? 'safety-safe' : '';
    return '<tr><td>' + esc(row.name + ' ' + row.code) + '</td><td>' + esc(price(row.cost)) + '</td><td>' +
      esc(price(row.price)) + '</td><td>' + levelCell(row.stop_loss, row.stop_is_auto, row.stop_unconfirmed) +
      '</td><td class="' + cls + '">' + esc(stopText) + '</td><td>' +
      levelCell(row.take_profit_1, row.tp1_is_auto, false) + '</td><td>' + esc(tp1Text) + '</td><td>' +
      levelCell(row.take_profit_2, row.tp2_is_auto, false) + '</td><td>' + esc(tp2Text) + '</td><td>' +
      esc(row.label) + '</td></tr>';
  }).join('');
  wrap.hidden = false;
  wrap.innerHTML = '<table><thead><tr><th>持仓安全距离表</th><th>买入成本</th><th>现价</th><th>止损位</th><th>距止损</th><th>第一止盈</th><th>距一盈</th><th>第二止盈</th><th>距二盈</th><th>状态</th></tr></thead><tbody>' + body + '</tbody></table>';
}

function drawCloseoutBanner(items, preopen = []) {
  const banner = node('closeout-checklist-banner');
  if (!banner) return;
  const hasClose = Array.isArray(items) && items.length > 0;
  const hasPre = Array.isArray(preopen) && preopen.length > 0;
  if (!hasClose && !hasPre) { banner.hidden = true; banner.innerHTML = ''; return; }
  banner.hidden = false;
  const parts = [];
  if (hasPre) {
    parts.push('<strong>09:25 竞价跳空风险预案（以券商 9:25 最终撮合为准）：</strong>' +
      list(preopen.map(item => (item.name || item.code || '') + ' · ' + item.title + '：' + item.reason)));
  }
  if (hasClose) {
    parts.push('<strong>14:40 尾盘决策清单（14:57 集合竞价前请确认）：</strong>' +
      list(items.map(item => (item.name || item.code || '') + ' · ' + item.kind + '：' + item.detail)));
  }
  banner.innerHTML = parts.join('');
}

let wxPrefsSynced = false;
function drawWechatHealthBanner(queue) {
  const banner = node('wechat-health-banner');
  if (!banner) return;
  const h = queue?.health;
  if (!h || !h.needs_keepalive) {
    banner.hidden = true;
    banner.innerHTML = '';
    return;
  }
  banner.hidden = false;
  banner.innerHTML = '<div class="wechat-health-text"><strong>⚠ 微信机器人推送异常</strong> · ' +
    esc(h.headline || '个人微信机器人会话可能已失效（ret=-2），请在微信里给机器人发个“1”刷新会话。') +
    '</div><button type="button" class="btn small primary" id="banner-test-wechat">已发“1”，测试恢复</button>';
  node('banner-test-wechat')?.addEventListener('click', async event => {
    const btn = event.currentTarget;
    btn.disabled = true;
    btn.textContent = '测试中…';
    try {
      const res = await actionApi('/api/wechat-queue/test', 'POST');
      showToast(res.message || '已投递测试消息，请稍候核对微信');
      setTimeout(() => void refresh(), 2500);
    } catch (err) {
      showToast(err.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = '已发“1”，测试恢复';
    }
  });
}

function drawWechatDelivery(queue) {
  drawWechatHealthBanner(queue);
  const prefs = queue?.preferences;
  if (prefs && !wxPrefsSynced && node('wx-pref-maxims')) {
    node('wx-pref-maxims').checked = Boolean(prefs.include_maxims);
    node('wx-pref-hot-sectors').checked = Boolean(prefs.include_hot_sectors);
    node('wx-pref-market-activity').checked = Boolean(prefs.include_market_activity);
    node('wx-pref-health-alert').checked = prefs.health_desktop_alert !== false;
    node('wx-pref-keepalive').checked = prefs.keepalive_reminders !== false;
    wxPrefsSynced = true;
  }
  const summary = node('action-wechat-status');
  if (!summary || !queue) return;
  const delivery = queue.delivery || {};
  const counts = delivery.counts || {};
  if (queue.ready) {
    summary.textContent = '本地队列待处理 ' + (queue.pending_count || 0) + ' 条。今日记录 ' + (delivery.total || 0) +
      ' 条，微信已受理 ' + (counts.accepted || 0) + '，拒收 ' + (counts.rejected || 0) +
      '，过期 ' + (counts.expired || 0) + '，结果未确认 ' + (counts.unconfirmed || 0) + '。手机收信需在微信核对。';
  } else {
    summary.textContent = '本机微信通知队列未就绪。';
  }
  const details = node('action-wechat-details');
  const container = node('action-wechat-history');
  if (!details || !container) return;
  const rows = delivery.recent || [];
  details.hidden = rows.length === 0;
  const states = {
    queued: '已入队', preparing: '准备复盘', sending: '正在发送', accepted: '微信已受理',
    rejected: '微信拒收', expired: '已过期', unconfirmed: '结果未确认', disabled: '通道未启用',
    invalid: '条目无效', pending_calendar: '待核验交易日', pending_data: '待核验收盘数据',
    pending_binding: '等待微信绑定', skipped: '已跳过', transport_unavailable: '网关暂不可用', recipient_changed: '微信绑定已变更',
  };
  const categories = {
    'market-maxims': '大A祖训', 'market-activity': '大盘异动', 'opening-reduction': '开盘减仓',
    'trade-stop': '止损或风控', 'trade-trailing': '跟踪止盈', 'trade-breakeven': '浮盈保护',
    'trade-tp': '止盈', 'trade-near': '关键价提醒', 'trade-t': '做 T', 'trade-entry': '买入条件复核',
    'trade-alert': '交易提醒', 'trade-preopen': '竞价预案', 'trade-closeout': '尾盘清单',
    'trade-test': '联通测试', 'close-summary': '收盘复盘',
  };
  const reasons = {
    wechat_prepare_failed: '微信返回 ret=-2', gateway_timeout: '网关等待超时',
    gateway_unreachable: '网关连接失败', interrupted_after_claim: '发送过程曾中断',
    expired_before_send: '发送前失效', expired_before_retry: '补发前失效',
    invalid_event: '通知格式无效', binding_disabled: '微信通道不可用', binding_changed: '收件人设置发生变化',
    calendar_missing: '缺少交易日历', calendar_unverified: '交易日历未核验',
    calendar_out_of_range: '交易日历未覆盖当天', preparation_timeout: '生成复盘超时',
    binding_unavailable: '微信绑定待恢复',
  };
  const html = rows.map(row => {
    const grouping = row.batch_size > 1 ? ' · 合并 ' + row.batch_size + ' 条' : '';
    const reason = reasons[row.error] || '';
    return '<tr><td>' + esc(row.updated_at?.slice(11, 19)) + '</td><td>' +
      esc((categories[row.category] || row.category) + grouping) + '</td><td>' +
      esc(states[row.status] || row.status) + '</td><td>' + esc(row.attempts ?? '—') +
      '</td><td>' + esc(reason || '—') + '</td></tr>';
  }).join('');
  container.innerHTML = rows.length ? '<table><thead><tr><th>更新时间</th><th>通知类别</th><th>发送状态</th><th>尝试次数</th><th>说明</th></tr></thead><tbody>' + html + '</tbody></table>' : '';
}

function drawCards(data) {
  if (!node('action-cards')) return;
  node('action-status').textContent = (data.valid ? '盘中行情已核验' : data.pause_reason || '暂停实时提醒') +
    (data.mode === 'exit_only' ? ' · 退出休息模式' : '');
  node('action-note').textContent = (data.cash_floor == null ? '' :
    '总仓规则对应现金至少 ' + amount(data.cash_floor) + '。') + data.note;
  node('action-validation').textContent = [data.validation_note, data.validation_policy?.reason].filter(Boolean).join('。');
  node('action-desktop-status').textContent = [data.desktop_status, desktopTest].filter(Boolean).join('。');
  drawWechatDelivery(data.wechat_queue);
  if (!loadedPrefs && !preferencesDirty) {
    node('execution-mode').value = data.preferences.mode;
    node('native-sound').checked = data.preferences.native_sound;
    loadedPrefs = true;
  }
  const container = node('action-cards');
  const open = new Set([...container.querySelectorAll('details[open]')].map(item => item.dataset.cardCode));
  container.innerHTML = data.cards.map(card => renderCard(card, open.has(card.code))).join('') || '<p>暂无行动卡。</p>';
  drawSafetyDistances(data.safety_distances);
  drawCloseoutBanner(data.closeout_checklist, data.preopen_alerts);
}

function alertMarkup(alert) {
  const c = alert.closeout;
  const closeout = alert.ledger_notice && c ? '<dl class="action-closeout">' +
    metric('已卖出', quantity(c.sold_quantity)) + metric('已接回', quantity(c.buyback_quantity)) +
    metric('未接回', quantity(c.remaining_quantity)) + metric(c.cash_basis === 'actual' ? '本轮实际净现金流' : '本轮净现金流估算',
      amount(c.net_cash_actual ?? c.net_cash_estimate)) + '</dl><p>' + esc(c.cash_note) + '</p><p>' + esc(c.fee_note) + '</p>' : '';
  return '<article class="strong-alert ' + (alert.side === 'sell' ? 'sell' : alert.side === 'buy' ? 'buy' : 'risk') +
    '" data-alert-id="' + esc(alert.id) + '"><div><strong>' + esc(alert.name) + ' · ' + esc(alert.kind) + '</strong><p>' + esc(alert.reason) +
    '</p>' + closeout + '<span>' + (alert.ledger_notice ? '实际成交账本收尾；本条不依赖行情，不提供买卖指令' : alert.side ? '参考价 ' + price(alert.price) + ' · 核验数量 ' + quantity(alert.quantity) :
      '条件观察，请在行动卡核对条件；当前不提供下单数量') +
    '</span></div><div class="action-buttons"><button data-id="' + esc(alert.id) + '" data-day="' + esc(alert.day) +
    '" data-feedback="seen">已看到</button><button data-id="' + esc(alert.id) + '" data-day="' + esc(alert.day) +
    '" data-feedback="deferred">暂不执行</button>' + (alert.ledger_notice && c ?
      '<button data-close-cycle="' + esc(alert.cycle_id) + '" data-remaining="' + esc(c.remaining_quantity) + '">确认保留现金结束本轮</button>' : '') + (alert.side ?
      '<a href="/trade-reconcile?alert_id=' + encodeURIComponent(alert.id) + '">登记成交</a>' : '') + '</div></article>';
}

function drawBottom() {
  const bottom = node('action-bottom-alert');
  if (!bottom) return;
  const market = marketBottomAlert;
  const count = heldBottomAlerts.length + Number(Boolean(market));
  const marketHtml = market ? '<article class="strong-alert' + (market.direction === 'down' ? ' sell' : '') +
    '"><div><strong>' + esc(market.title) + '</strong><p>' + esc(market.body) +
    '</p></div><div class="action-buttons"><a href="/#market-activity">查看大盘监控</a>' +
    '<button type="button" data-market-dismiss>知道了</button></div></article>' : '';
  const heldFooter = heldBottomAlerts.length ?
    '<small>持仓提醒过期即撤销，反馈会同步到行动卡和收盘复盘。</small>' +
    '<div class="action-bottom-sound"><button type="button" data-bottom-sound>' +
    (sound ? '网页声音已启用 · 试听' : '启用网页声音') +
    '</button><span id="action-bottom-status" role="status"></span></div>' : '';
  const html = count ? '<div class="action-bottom-heading"><b>当前盘中提醒</b><span>共 ' + count +
    ' 条</span></div>' + marketHtml + heldBottomAlerts.map(alertMarkup).join('') + heldFooter : '';
  if (bottom.innerHTML !== html) bottom.innerHTML = html;
  bottom.hidden = !count;
}

function drawAlerts(data, allowSound = true) {
  const now = Date.now();
  const globalFresh = data.deadline == null || (Number.isFinite(data.deadline) && data.deadline > now);
  const active = (data.alerts || []).filter(alert =>
    (alert.ledger_notice || alert.portfolio_quote_limited || data.valid && globalFresh) &&
    Number.isFinite(alert.deadline ?? data.deadline) && (alert.deadline ?? data.deadline) > now &&
    (alert.ledger_notice || !(data.cards || []).some(card => card.code === alert.code &&
      (card.state === 'paused' || (card.deadline != null && card.deadline <= now)))) &&
    !['seen','deferred'].includes(alert.feedback?.action) &&
    !['seen','deferred','partial'].includes(alert.status) && alert.native);
  if (node('strong-alerts')) node('strong-alerts').innerHTML = active.map(alertMarkup).join('');
  heldBottomAlerts = active;
  drawBottom();
  if (!allowSound || !sound) return;
  const due = active.filter(alert => {
    const previous = notices.get(alert.id) || {count:0, last:0};
    return previous.count < ((alert.repeatable ?? Boolean(alert.side)) ? 3 : 1) && now - previous.last >= 60000;
  });
  if (due.length && beep()) {
    for (const alert of due) notices.set(alert.id, {count:(notices.get(alert.id)?.count || 0) + 1, last:now});
    try { localStorage.setItem('hengshi_strong_alert_counts', JSON.stringify([...notices].slice(-250))); } catch {}
  }
}

function expire(data, now) {
  const elapsed = at => at != null && at <= now;
  let changed = false;
  if (elapsed(data.deadline)) {
    if (!(data.alerts || []).some(a => (a.ledger_notice || a.portfolio_quote_limited) && !elapsed(a.deadline))) {
      resetAlerts('行情、持仓或交易时段核验已过期，等待刷新。');
      return false;
    }
    data.valid = false;
    data.alerts = data.alerts.filter(a => a.ledger_notice || a.portfolio_quote_limited);
    const partialIds = new Set(data.alerts.filter(a => a.portfolio_quote_limited).map(a => a.id));
    for (const card of data.cards) if (!partialIds.has(card.alert_id)) card.deadline = now;
    data.deadline = null;
    changed = true;
  }
  for (const card of data.cards) {
    const cardExpired = elapsed(card.deadline);
    if (cardExpired) {
      changed = true;
      Object.assign(card, {deadline:null, expires_at:null, state:'paused', label:'行情或条件已过期',
        reason:'等待新一轮行情与条件核验。', price:null, quantity:null, cash_after:null, fee:null,
        side:null, alert_id:null, notification:null, blockers:[], quote_at:null});
      for (const threshold of card.thresholds) { threshold.distance = null; threshold.distance_pct = null; }
    }
    if (card.t && (cardExpired || elapsed(card.t.deadline))) {
      changed = true;
      const {cycle, remaining_quantity, sell_price} = card.t;
      card.t = {cycle, remaining_quantity, sell_price, status:'等待最新分时复核'};
    }
  }
  const remaining = data.alerts.filter(alert => !elapsed(alert.deadline));
  changed ||= remaining.length !== data.alerts.length;
  data.alerts = remaining;
  return changed;
}

async function refresh() {
  if (busy) return;
  busy = true;
  const requested = Date.now(), version = generation;
  try {
    const data = await actionApi('/api/action-center');
    if (version !== generation) return;
    // Anchor the server's remaining TTL to request start so network latency can
    // shorten a card's lifetime but cannot extend it.
    const deadline = at => at ? requested + Date.parse(at) - Date.parse(data.asof) : null;
    data.deadline = deadline(data.expires_at);
    for (const item of [...data.cards, ...data.alerts]) {
      item.deadline = deadline(item.expires_at || data.expires_at);
      if (item.t) item.t.deadline = deadline(item.t.expires_at);
    }
    current = data;
    expire(data, Date.now());
    if (current) {
      drawCards(data);
      drawAlerts(data);
    }
  } catch (error) {
    if (version === generation) resetAlerts('读取失败，暂停提醒。' + error.message);
  } finally {
    busy = false;
  }
}

function checkExpiry() {
  if (!current) return;
  if (expire(current, Date.now()) && current) {
    drawCards(current);
    drawAlerts(current, false);
  }
}

async function review() {
  try {
    const data = await actionApi('/api/t-performance'), summary = data.summary;
    node('t-performance-summary').innerHTML = '<div class="action-metrics"><span>实际配对净收益 <b>' +
      amount(summary.actual_paired_net) + '</b></span><span>费用待补的估算 <b>' +
      amount(summary.estimated_paired_net) + '</b></span><span>已结束且费用完整样本 <b>' +
      esc(summary.closed_actual_samples ?? 0) + '</b></span></div><p>' + (data.notes || []).map(esc).join('；') +
      '</p><p>统计窗口 ' + esc(data.window_start) + ' 至 ' + esc(data.window_end) +
      '。未接回部分的持有对比：' + amount(summary.unmatched_mark_comparison) + '（独立估算，非已实现T收益）。</p>';
  } catch (error) {
    node('t-performance-summary').textContent = '复盘暂不可用：' + error.message;
  }
}

async function feedback(event) {
  const close = event.target.closest('[data-close-cycle]');
  if (close) {
    close.disabled = true;
    generation++;
    try {
      await actionApi('/api/t-cycles/' + encodeURIComponent(close.dataset.closeCycle) + '/close', 'POST',
        {leave_cash:true, remaining_quantity:Number(close.dataset.remaining)});
      resetAlerts('本轮已确认保留现金，等待刷新账本。');
      await refresh();
    } catch (error) {
      if (typeof showToast === 'function') showToast(error.message, true);
      else if (node('action-bottom-status')) node('action-bottom-status').textContent = error.message;
    } finally { close.disabled = false; }
    return;
  }
  const button = event.target.closest('[data-feedback]');
  if (!button) return;
  // Do not let an older, in-flight refresh restore a reminder after feedback.
  generation++;
  button.disabled = true;
  try {
    await actionApi('/api/action-feedback/' + encodeURIComponent(button.dataset.id), 'POST',
      {action:button.dataset.feedback, day:button.dataset.day});
    if (current) {
      current.alerts = current.alerts.filter(alert => alert.id !== button.dataset.id);
      drawAlerts(current, false);
    }
    await refresh();
  } catch (error) {
    if (typeof showToast === 'function') showToast(error.message, true);
    else if (node('action-bottom-status')) node('action-bottom-status').textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

function soundStatus() {
  const message = !sound ? '网页声音已关闭，可点击试听。' :
    audio.state === 'running' ? '网页声音已启用，有效强提醒最多响 3 次，间隔至少 60 秒。' :
      '网页声音暂不可用，请重新点击试听或检查浏览器的音频权限。';
  if (node('action-sound-status')) node('action-sound-status').textContent = message;
  if (node('action-bottom-status')) node('action-bottom-status').textContent = message;
}

async function enableSound() {
  try {
    if (!audio || audio.state === 'closed') {
      audio = new (window.AudioContext || window.webkitAudioContext)();
      audio.onstatechange = soundStatus;
    }
    await audio.resume();
    sound = true;
    if (!beep()) throw Error('声音暂不可用');
    if (current) drawAlerts(current, false);
    soundStatus();
  } catch {
    sound = false;
    const message = '试听失败，请检查浏览器是否允许播放声音。';
    if (node('action-sound-status')) node('action-sound-status').textContent = message;
    if (node('action-bottom-status')) node('action-bottom-status').textContent = message;
  }
}

function livePolling() {
  refresh();
  setInterval(() => { if (!document.hidden) refresh(); }, 10000);
  setInterval(checkExpiry, 1000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      checkExpiry();
      refresh();
    }
  });
}

function init() {
  let bottom = node('action-bottom-alert');
  if (!bottom) {
    bottom = document.createElement('aside');
    bottom.id = 'action-bottom-alert';
    bottom.className = 'action-bottom-alert';
    bottom.hidden = true;
    bottom.setAttribute('role', 'region');
    bottom.setAttribute('aria-label', '当前盘中提醒');
    bottom.setAttribute('aria-live', 'polite');
    document.body.appendChild(bottom);
  }
  bottom.addEventListener('click', event => {
    if (event.target.closest('[data-market-dismiss]')) {
      marketBottomAlert = null;
      drawBottom();
    } else if (event.target.closest('[data-bottom-sound]')) enableSound();
    else feedback(event);
  });
  document.addEventListener('hengshi-market-alert', event => {
    marketBottomAlert = event.detail;
    drawBottom();
  });
  if (!node('action-cards')) {
    livePolling();
    return;
  }
  node('strong-alerts').addEventListener('click', feedback);
  node('action-refresh').addEventListener('click', refresh);
  node('action-cards').addEventListener('click', async event => {
    const applyCostBtn = event.target.closest?.('[data-apply-cost-code]');
    if (applyCostBtn) {
      const code = applyCostBtn.getAttribute('data-apply-cost-code');
      const name = applyCostBtn.getAttribute('data-apply-cost-name') || code;
      const basis = applyCostBtn.getAttribute('data-apply-cost-basis') || '按买入成本自动测算';
      const stop = Number(applyCostBtn.getAttribute('data-apply-cost-stop'));
      const tp1 = Number(applyCostBtn.getAttribute('data-apply-cost-tp1'));
      const tp2 = Number(applyCostBtn.getAttribute('data-apply-cost-tp2'));
      if (!code) return;
      const promptMsg = `确认按买入成本为 ${name}（${code}）锁定止损 ${price(stop)} / 第一止盈 ${price(tp1)} / 第二止盈 ${price(tp2)}？\n依据：${basis}（仅本地风控提醒，不自动下单）`;
      if (!confirm(promptMsg)) return;
      applyCostBtn.disabled = true;
      try {
        const res = await actionApi('/api/trade-plan/' + encodeURIComponent(code) + '/apply-cost-plan', 'POST', {});
        if (typeof showToast === 'function') showToast(res.message || '已按买入成本锁定止损止盈');
        await refresh();
      } catch (error) {
        if (typeof showToast === 'function') showToast(error.message, true);
      } finally { applyCostBtn.disabled = false; }
      return;
    }
    const raiseBtn = event.target.closest?.('[data-raise-code]');
    if (raiseBtn) {
      const code = raiseBtn.getAttribute('data-raise-code');
      const stop = Number(raiseBtn.getAttribute('data-raise-stop'));
      const name = raiseBtn.getAttribute('data-raise-name') || code;
      if (!code || !Number.isFinite(stop) || stop <= 0) return;
      if (!confirm(`确认将 ${name}（${code}）的固定止损上移至估算价 ${price(stop)}？（仅更新本地提醒，不自动下单）`)) return;
      raiseBtn.disabled = true;
      try {
        const res = await actionApi('/api/trade-plan/' + encodeURIComponent(code) + '/raise-stop', 'POST',
          {stop_loss: stop, reason: 'V2 浮盈达阈值后复核上移止损'});
        showToast(res.message || '已上移固定止损');
        await refresh();
      } catch (error) { showToast(error.message, true); }
      finally { raiseBtn.disabled = false; }
      return;
    }
    const copyBtn = event.target.closest?.('[data-copy-checklist]');
    if (!copyBtn) return;
    const text = copyBtn.getAttribute('data-copy-checklist') || '';
    try {
      await navigator.clipboard?.writeText(text);
      showToast('已复制下单核对要素（非委托单，请在券商确认）');
    } catch { showToast(text); }
  });
  const focusBtn = node('focus-mode-toggle');
  if (focusBtn) {
    const applyFocus = enabled => {
      document.body?.classList?.toggle('focus-mode', enabled);
      focusBtn.setAttribute('aria-pressed', String(enabled));
      focusBtn.textContent = enabled ? '退出专注视图' : '盘中专注视图';
    };
    try { applyFocus(localStorage.getItem('hengshi_focus_mode') === '1'); } catch {}
    focusBtn.addEventListener('click', () => {
      const next = !document.body?.classList?.contains('focus-mode');
      applyFocus(next);
      try { localStorage.setItem('hengshi_focus_mode', next ? '1' : '0'); } catch {}
    });
  }
  const premarketBtn = node('premarket-confirm-sellable');
  async function loadPremarket() {
    if (!premarketBtn && !node('premarket-events-banner')) return;
    try {
      const info = await actionApi('/api/premarket-check');
      if (premarketBtn) {
        const codes = (info.unchanged_holdings || []).map(row => row.code);
        premarketBtn.hidden = !codes.length;
        premarketBtn.dataset.codes = JSON.stringify(codes);
        if (codes.length) premarketBtn.textContent = '一键确认昨日老仓可卖（' + codes.length + '只）';
      }
      const banner = node('premarket-events-banner');
      if (banner) {
        const notes = [];
        for (const item of info.gap_cancelled || []) notes.push(item.name + '（' + item.code + '）集合竞价高开超 Ecap，当日计划作废');
        for (const ev of info.corporate_events || []) notes.push(ev.code + ' ' + ev.kind + '：' + ev.detail);
        banner.hidden = !notes.length;
        banner.innerHTML = notes.length ? '<strong>盘前风险提示：</strong>' + list(notes) : '';
      }
    } catch {}
  }
  if (premarketBtn) {
    premarketBtn.addEventListener('click', async () => {
      let codes = [];
      try { codes = JSON.parse(premarketBtn.dataset.codes || '[]'); } catch {}
      if (!codes.length) return;
      premarketBtn.disabled = true;
      try {
        const res = await actionApi('/api/premarket-check/confirm-sellable', 'POST', {codes});
        showToast(res.message || '已确认昨日老仓今日可卖数量');
        premarketBtn.hidden = true;
        await refresh();
      } catch (error) { showToast(error.message, true); }
      finally { premarketBtn.disabled = false; }
    });
  }
  loadPremarket();
  for (const id of ['execution-mode','native-sound']) node(id).addEventListener('change', () => { preferencesDirty = true; });
  node('save-execution').addEventListener('click', async () => {
    try {
      const result = await actionApi('/api/execution-preferences', 'PUT',
        {mode:node('execution-mode').value, native_sound:node('native-sound').checked});
      preferencesDirty = false;
      loadedPrefs = false;
      showToast(result.message);
      generation++;
      resetAlerts('设置已改变，等待重新核验。');
      await refresh();
    } catch (error) { showToast(error.message, true); }
  });
  node('enable-action-sound').addEventListener('click', enableSound);
  node('mute-action-sound').addEventListener('click', () => { sound = false; soundStatus(); });
  node('test-action-desktop').addEventListener('click', async event => {
    const button = event.currentTarget;
    button.disabled = true;
    node('action-desktop-status').textContent = '正在测试桌面通知…';
    try { desktopTest = (await actionApi('/api/action-desktop-test', 'POST')).message; }
    catch (error) { desktopTest = error.message; }
    finally {
      node('action-desktop-status').textContent = [current?.desktop_status, desktopTest].filter(Boolean).join('。');
      button.disabled = false;
    }
  });
  node('save-wechat-prefs')?.addEventListener('click', async event => {
    const button = event.currentTarget;
    button.disabled = true;
    const payload = {
      include_maxims: Boolean(node('wx-pref-maxims')?.checked),
      include_hot_sectors: Boolean(node('wx-pref-hot-sectors')?.checked),
      include_market_activity: Boolean(node('wx-pref-market-activity')?.checked),
      health_desktop_alert: Boolean(node('wx-pref-health-alert')?.checked),
      keepalive_reminders: Boolean(node('wx-pref-keepalive')?.checked),
    };
    payload.priority_only = !payload.include_maxims && !payload.include_hot_sectors && !payload.include_market_activity;
    try {
      const res = await actionApi('/api/wechat-queue/preferences', 'PUT', payload);
      showToast(res.message || '微信降噪设置已保存');
      wxPrefsSynced = false;
      await refresh();
    } catch (error) {
      showToast('保存失败：' + error.message, true);
    } finally {
      button.disabled = false;
    }
  });
  node('test-action-wechat')?.addEventListener('click', async event => {
    const button = event.currentTarget;
    button.disabled = true;
    const st = node('action-wechat-status');
    if (st) st.textContent = '正在向微信机器人队列投递测试消息…';
    try {
      const res = await actionApi('/api/wechat-queue/test', 'POST');
      showToast(res.message || '已投递到微信机器人队列');
      if (st) st.textContent = res.message || '已投递测试消息，请在微信查收。';
    } catch (error) {
      showToast(error.message, true);
      if (st) st.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  livePolling();
  review();
  setInterval(() => { if (!document.hidden) review(); }, 60000);
}
document.addEventListener('DOMContentLoaded',init);
})();
