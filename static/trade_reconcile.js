const byId = id => document.getElementById(id);
const form = byId('reconcile-form');
const fields = form.elements;
const query = new URLSearchParams(location.search);
let token = document.querySelector('meta[name="csrf-token"]').content;
let pending = null;
let editVersion = 0;
const holdings = new Map();
const alertId = query.get('alert_id');
const money = value => typeof value === 'number' ? '¥' + value.toFixed(2) : '—';
const stampText = value => value?.slice(0, 19).replace('T', ' ') || '—';
const sideNames = { buy: '买入', sell: '卖出', deposit: '资金转入', withdraw: '资金转出' };
const snapshotFields = ['asof', 'available_cash', 'frozen_cash', 'withdrawable_cash', 'total_assets', 'total_market_value',
  'broker_total_pnl', 'broker_daily_reference_pnl', 'broker_daily_reference_pct', 'positions_floating_pnl', 'released_pnl'];
const snapshotColumns = [['代码', 'code'], ['名称', 'name'], ['类型', 'type'], ['持仓', 'quantity'],
  ['可卖', 'available_quantity'], ['成本', 'cost'], ['现价', 'screenshot_price'], ['市值', 'market_value'],
  ['持仓盈亏', 'broker_floating_pnl'], ['当日盈亏', 'broker_daily_pnl']];
const workflows = { balance: 'account-balance', snapshot: 'broker-snapshot', archive: 'trade-archive' };

function element(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text ?? '—';
  return node;
}

function status(text, warning = false) {
  byId('status').textContent = text;
  byId('status').className = 'status' + (warning ? ' warn' : '');
}

async function api(path, payload, retry = true) {
  const options = { cache: 'no-store', credentials: 'same-origin' };
  if (payload !== undefined) {
    options.method = 'POST';
    options.headers = { 'X-CSRF-Token': token };
    if (payload instanceof FormData) options.body = payload;
    else {
      options.headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(payload);
    }
  }
  const response = await fetch(path, options);
  const data = await response.json();
  if (retry && response.status === 403 && data.code === 'csrf_expired') {
    token = (await api('/api/session')).csrf_token;
    return api(path, payload, false);
  }
  if (!response.ok) throw new Error(data.error || '读取失败');
  return data;
}

function addHolding(code, label, quantity) {
  byId('holdings-wrap').hidden = false;
  const row = holdings.get(code);
  if (row) {
    row.expected.textContent = quantity;
    return;
  }
  const tr = element('tr');
  const expected = element('td', quantity);
  function input(name) {
    const field = element('input');
    field.type = 'number';
    field.min = '0';
    field.step = '1';
    field.setAttribute('aria-label', code + ' ' + name);
    const td = element('td');
    td.append(field);
    tr.append(td);
    return field;
  }
  tr.append(element('td', label || code), expected);
  const holding = { expected, quantity: input('券商持仓'), available: input('券商可卖') };
  holdings.set(code, holding);
  byId('broker-positions').append(tr);
}

function tableWithRows(label, headers, rows) {
  const table = element('table');
  const header = element('tr');
  header.append(...headers.map(title => element('th', title)));
  const thead = element('thead');
  thead.append(header);
  const tbody = element('tbody');
  for (const row of rows) {
    const line = element('tr');
    line.append(...row.map(value => element('td', value)));
    tbody.append(line);
  }
  table.append(thead, tbody);
  const wrap = element('div');
  wrap.className = 'table-wrap';
  wrap.tabIndex = 0;
  wrap.setAttribute('aria-label', label);
  wrap.append(table);
  return wrap;
}

function renderRows(target, events, archive = false) {
  if (!events.length) {
    target.replaceChildren(element('p', archive ? '暂无归档成交。' : '暂无流水。'));
    return;
  }
  const headers = ['北京时间', '证券／流水编号', '方向', '数量', '成交价', '实际费用'];
  if (!archive) headers.push('资金变动', '卖出净盈亏估算', '净 R 估算', '不利价差');
  const rows = events.map(event => {
    const values = [stampText(event.executed_at), [event.code, event.fill_id].filter(Boolean).join(' · ') || '—',
      sideNames[event.side], event.quantity, event.price, money(event.fee)];
    if (!archive) values.push(money(event.net_cash_change ?? event.amount), money(event.net_pnl_estimate),
      event.net_r_estimate, money(event.adverse_slippage));
    return values;
  });
  target.replaceChildren(tableWithRows(archive ? '历史成交明细' : '成交与资金变动明细', headers, rows));
}

function renderSnapshot(result) {
  const { snapshot, changes } = result;
  const changed = new Map(changes.map(row => [row.code, row]));
  const costLevels = result.cost_levels || {};
  const costChanges = result.cost_plan_changes || [];
  const changeLabels = { added: '新增', updated: '更新', removed: '移除' };
  const positionPnl = [['broker_floating_pnl', '持仓盈亏'], ['broker_daily_pnl', '当日参考盈亏']]
    .filter(([key]) => snapshot.positions.some(row => row[key] != null));
  const formatLevels = code => {
    const lv = costLevels[code];
    if (!lv) return '—';
    const base = `止损 ${lv.stop_loss} / 一盈 ${lv.take_profit_1} / 二盈 ${lv.take_profit_2}`;
    return lv.action_label ? `${base}（${lv.action_label}）` : base;
  };
  const values = snapshot.positions.map(row => {
    const change = changed.get(row.code);
    const diff = (key, value) => change?.kind === 'updated' && change.before[key] !== value ?
      `${change.before[key]} → ${value}` : value;
    return [`${row.code} ${row.name}`, changeLabels[change?.kind] || '一致', diff('quantity', row.quantity),
      row.available_quantity ?? '待核验', diff('cost', row.cost), row.screenshot_price, money(row.market_value),
      formatLevels(row.code),
      ...positionPnl.map(([key]) => money(row[key]))];
  });
  for (const row of changes.filter(row => row.kind === 'removed')) {
    values.push([`${row.code} ${row.name}`, '移除', `${row.before.quantity} → 0`, '—', row.before.cost, '—', '—', '—',
      ...positionPnl.map(() => '—')]);
  }
  const target = byId('preview-rows');
  const payouts = Object.entries({ broker_total_pnl: '券商总盈亏', broker_daily_reference_pnl: '当日参考盈亏',
    positions_floating_pnl: '持仓浮动盈亏', released_pnl: '已清仓盈亏' }).filter(([key]) => snapshot[key] != null);
  const reported = ['券商总资产 ' + money(snapshot.total_assets), '持仓市值 ' + money(snapshot.total_market_value),
    '可取资金 ' + money(snapshot.withdrawable_cash), ...payouts.map(([key, label]) => label + ' ' + money(snapshot[key]))];
  if (snapshot.broker_daily_reference_pct != null) reported.push('当日参考收益率 ' + snapshot.broker_daily_reference_pct + '%');
  target.replaceChildren(element('p', reported.join(' · ')));
  if (costChanges.length) {
    const updatedCount = costChanges.filter(item => item.action !== 'removed_auto').length;
    const removedCount = costChanges.filter(item => item.action === 'removed_auto').length;
    const parts = [];
    if (updatedCount) parts.push(`将按买入成本自动生成/更新 ${updatedCount} 只持仓的止损与两级止盈`);
    if (removedCount) parts.push(`清理 ${removedCount} 只已清仓证券的旧成本计划`);
    target.append(element('p', `按成本自动止损止盈：${parts.join('，')}；确认同步后将直接显示在主页「当前持仓行动」。`));
  }
  if (values.length) target.append(tableWithRows('券商截图持仓核对',
    ['证券', '台账变化', '持仓数量', '券商可卖', '成本', '截图现价', '市值', '按成本止损 / 止盈① / 止盈②', ...positionPnl.map(([, label]) => label)], values));
  else target.append(element('p', '当前为零持仓。'));
}

async function refresh(message) {
  const data = await api('/api/trade-reconcile');
  byId('broker-positions').replaceChildren();
  holdings.clear();
  for (const row of data.positions) {
    if (row.quantity > 0) addHolding(row.code, row.code + ' ' + row.name, row.quantity);
  }
  byId('holdings-wrap').hidden = holdings.size === 0;
  const history = [...data.trades, ...data.flows].sort((a, b) => b.executed_at.localeCompare(a.executed_at));
  renderRows(byId('history'), history);
  renderRows(byId('archive-history'), data.archived_trades ?? [], true);
  const pnl = data.period_pnl;
  byId('account-change').hidden = !pnl;
  if (pnl) byId('account-change').textContent = '自上次台账核对调流后盈亏 ' + money(pnl.amount) +
    ' · 期间净转入 ' + money(pnl.net_external_flow) + ' · 起点 ' + pnl.from.slice(0, 19).replace('T', ' ');
  status(message || '本地可用现金 ' + money(data.cash) +
    ' · 冻结资金 ' + money(data.frozen_cash ?? 0) +
    ' · 券商可取资金 ' + money(data.withdrawable_cash));
  const receiptLabel = data.last_checked_mode === 'balance_only' ? '最近余额核对' : '最近成交对账';
  const sources = [data.last_snapshot ? '券商截图 ' + stampText(data.last_snapshot) : '',
    data.last_checked ? receiptLabel + ' ' + stampText(data.last_checked) +
      (data.last_checked_matches ? '' : '（与当前台账有差异）') : '',
    data.last_adopted && data.last_adopted !== data.last_snapshot ? '最近持仓同步 ' + stampText(data.last_adopted) : ''];
  const source = ({ receipt: '对账凭据', snapshot: '券商截图' })[data.cash_source];
  if (source && data.withdrawable_cash != null) sources.push('可取资金来源 ' + source);
  byId('account-source').textContent = sources.filter(Boolean).join(' · ');
  byId('account-source').hidden = !sources.some(Boolean);
  byId('archive-cutoff').textContent = data.archive_cutoff ? '可归档截至 ' + stampText(data.archive_cutoff) +
    ' 的实际成交。' : '同步券商持仓或完成账户对账后，可按台账截止时间归档。';
  fields.mode.querySelector('option[value="archive"]').disabled = !data.archive_cutoff;
  if (!data.archive_cutoff && fields.mode.value === 'archive') fields.mode.value = 'manual';
  fields.frozen_cash.value = data.frozen_cash ?? 0;
  form.hidden = false;
  updateMode();
}

function updateMode() {
  const mode = fields.mode.value;
  const archive = mode === 'archive';
  const csv = mode === 'csv' || (archive && fields.archive_input.value === 'csv');
  const balance = mode === 'balance';
  const snapshot = mode === 'snapshot';
  for (const option of fields.side.options) if (['deposit', 'withdraw'].includes(option.value)) option.disabled = archive;
  if (archive && !['buy', 'sell'].includes(fields.side.value)) fields.side.value = 'buy';
  const trade = ['buy', 'sell'].includes(fields.side.value);
  byId('manual').hidden = byId('manual').disabled = csv || balance || snapshot;
  byId('csv').hidden = byId('csv').disabled = !csv;
  byId('balance-only').hidden = byId('balance-only').disabled = !balance;
  byId('archive-input').hidden = byId('archive-input').disabled = !archive;
  byId('snapshot-panel').hidden = byId('snapshot-input').disabled = !snapshot;
  byId('account-review').hidden = byId('account-balances').disabled = archive || snapshot;
  byId('trade-fields').hidden = byId('trade-fields').disabled = !trade;
  byId('flow-field').hidden = fields.amount.disabled = trade;
  byId('reference-field').hidden = fields.reference_price.disabled = archive;
  byId('planned-risk-field').hidden = fields.planned_risk.disabled = archive;
  byId('fill-id-label').textContent = archive ? '券商成交编号' : '成交或流水编号';
  fields.fill_id.required = archive;
  byId('snapshot-ocr-button').disabled = fields.screenshots.files.length === 0;
}

function invalidate() {
  pending = null;
  byId('confirm').hidden = true;
  byId('preview').hidden = true;
}

function collectBalances() {
  const positions = {};
  for (const [code, row] of holdings) {
    if (row.quantity.value === '' && row.available.value === '') continue;
    positions[code] = { quantity: row.quantity.value, available_quantity: row.available.value };
  }
  return { asof: fields.asof.value, available_cash: fields.available_cash.value,
    frozen_cash: fields.frozen_cash.value,
    withdrawable_cash: fields.withdrawable_cash.value, total_assets: fields.total_assets.value, positions };
}

function snapshotTable(rows) {
  const header = snapshotColumns.map(([label]) => label).join('\t');
  const lines = rows.map(row => snapshotColumns.map(([, key]) => String(row[key] ?? '').replace(/[\t\r\n]/g, ' ')).join('\t'));
  return [header, ...lines].join('\n');
}

function collectSnapshot() {
  const snapshot = Object.fromEntries(snapshotFields.map(key => [key, fields['snapshot_' + key].value]));
  return { ...snapshot, holdings_table: fields.holdings_table.value, complete: fields.snapshot_complete.checked,
    empty_positions: fields.empty_positions.checked,
    auto_cost_plans: fields.auto_cost_plans ? fields.auto_cost_plans.checked : true };
}

byId('snapshot-template').addEventListener('click', () => {
  if (!fields.holdings_table.value.trim()) fields.holdings_table.value = snapshotTable([]) + '\n';
  fields.holdings_table.focus();
  fields.holdings_table.setSelectionRange(fields.holdings_table.value.length, fields.holdings_table.value.length);
  invalidate();
  editVersion += 1;
});

let pendingInbox = null;

function applyOcrResult(result, version, note) {
  if (version !== editVersion) {
    note.textContent = '表单已修改，识别结果未填入。';
    return;
  }
  for (const key of snapshotFields) {
    if (result[key] == null || result[key] === '') continue;
    fields['snapshot_' + key].value = key === 'asof' ? String(result[key]).trim().replace(' ', 'T').slice(0, 19) : result[key];
  }
  if (!fields.snapshot_asof.value) {
    fields.snapshot_asof.value = new Intl.DateTimeFormat('sv-SE', {
      timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
    }).format(new Date()).replace(' ', 'T');
  }
  if (result.positions?.length) {
    fields.holdings_table.value = snapshotTable(result.positions);
    fields.empty_positions.checked = false;
  }
  fields.snapshot_complete.checked = false;
  pendingInbox = result.inbox_fingerprint ? { fingerprint: result.inbox_fingerprint, files: result.inbox_files || [] } : null;
  note.textContent = ['已填入能够识别的字段，请对照原截图核对并补充。', ...(result.warnings ?? [])].join(' ');
  editVersion += 1;
}

async function runOcrFiles(files) {
  const button = byId('snapshot-ocr-button');
  const note = byId('ocr-note');
  if (files.length < 1 || files.length > 2) {
    note.textContent = '请选择一张或两张券商截图。';
    note.hidden = false;
    return;
  }
  const version = editVersion;
  const body = new FormData();
  for (const file of files) body.append('screenshots', file);
  note.hidden = false;
  note.textContent = '正在本机识别截图…';
  button.disabled = true;
  invalidate();
  try {
    const result = await api('/api/broker-snapshot/ocr', body);
    applyOcrResult(result, version, note);
  } catch (error) {
    note.textContent = error.message + ' 可以在下方直接填写或粘贴。';
  } finally {
    button.disabled = fields.screenshots.files.length === 0;
  }
}

async function refreshInbox() {
  const inboxNote = byId('inbox-note');
  const inboxBtn = byId('snapshot-inbox-button');
  if (!inboxNote || !inboxBtn) return;
  try {
    const info = await api('/api/broker-snapshot/inbox');
    const names = (info.files || []).map(f => f.name).join('、');
    if (info.has_new && info.files?.length) {
      inboxNote.textContent = `检测到桌面收件箱有 ${info.files.length} 张新截图（${names}），点击「读取桌面收件箱最新截图」即可一键识别填入！`;
      inboxBtn.disabled = false;
    } else if (info.files?.length) {
      inboxNote.textContent = `桌面收件箱（${info.folder}）最新截图 ${names} 已识别过，可再次点击重新读取。`;
      inboxBtn.disabled = false;
    } else {
      inboxNote.textContent = `把同花顺持仓截图拖入桌面「衡势持仓截图」文件夹（或在此页直接按 Command+V 粘贴截图），即可一键识别同步。`;
      inboxBtn.disabled = true;
    }
  } catch {
    inboxNote.textContent = '收件箱暂不可读；可直接上传或按 Command+V 粘贴截图。';
  }
}

byId('snapshot-ocr-button').addEventListener('click', () => runOcrFiles([...fields.screenshots.files]));

byId('snapshot-inbox-button')?.addEventListener('click', async () => {
  const btn = byId('snapshot-inbox-button');
  const note = byId('ocr-note');
  const version = editVersion;
  btn.disabled = true;
  note.hidden = false;
  note.textContent = '正在读取桌面「衡势持仓截图」收件箱并识别…';
  invalidate();
  try {
    const result = await api('/api/broker-snapshot/inbox/ocr', {});
    applyOcrResult(result, version, note);
  } catch (error) {
    note.textContent = error.message;
  } finally {
    btn.disabled = false;
  }
});

document.addEventListener('paste', event => {
  if (fields.mode.value !== 'snapshot') return;
  const items = [...(event.clipboardData?.items || [])];
  const images = items
    .filter(item => item.kind === 'file' && /^image\/(png|jpeg)$/.test(item.type))
    .map(item => item.getAsFile())
    .filter(Boolean)
    .slice(0, 2);
  if (!images.length) return;
  event.preventDefault();
  runOcrFiles(images);
});

form.addEventListener('input', () => { invalidate(); editVersion += 1; });
form.addEventListener('change', () => { updateMode(); invalidate(); editVersion += 1; });
form.addEventListener('submit', async event => {
  event.preventDefault();
  invalidate();
  byId('preview').hidden = true;
  const button = byId('preview-button');
  const version = editVersion;
  button.disabled = true;
  try {
    const mode = fields.mode.value;
    const workflow = workflows[mode] || 'trade-reconcile';
    const balance = mode === 'balance';
    const snapshot = mode === 'snapshot';
    const archive = mode === 'archive';
    const data = snapshot ? collectSnapshot() : archive ? { already_in_ledger: fields.already_in_ledger.checked } :
      { broker: collectBalances() };
    if (balance) {
      data.mode = 'balance_only';
      data.no_activity = fields.no_activity.checked;
    } else if (mode === 'csv' || (archive && fields.archive_input.value === 'csv')) {
      data.csv = await fields.file.files[0].text();
    } else if (!snapshot) {
      const row = {};
      const keys = ['executed_at', 'side', 'fill_id', 'code', 'quantity', 'price', 'fee', 'name', 'type'];
      if (!archive) keys.push('reference_price', 'planned_risk', 'amount');
      for (const key of keys) row[key] = fields[key].value;
      if (alertId && !archive) row.alert_id = alertId;
      data.events = [row];
    }
    const result = await api('/api/' + workflow + '/preview', data);
    if (version !== editVersion) {
      status('表单在核对期间已修改，请重新预览。', true);
      return;
    }
    for (const row of result.positions ?? []) addHolding(row.code, row.code, row.quantity);
    const cashChange = () => '可用现金 ' + money(result.cash_before) + ' → ' + money(result.cash_after) +
      ' · 冻结资金 ' + money(result.frozen_before ?? 0) + ' → ' + money(result.frozen_after ?? 0);
    const eventChange = () => result.events.length + ' 条新增 · ' + result.duplicates.length + ' 条已计入或重复';
    let summary;
    if (snapshot) summary = stampText(result.snapshot.asof) + ' · ' + cashChange();
    else if (archive) summary = '归档截止 ' + stampText(result.cutoff) + ' · ' + eventChange();
    else if (balance) summary = cashChange() + ' · 总现金 ' + money(result.total_cash_after);
    else summary = cashChange() + ' · ' + eventChange();
    byId('preview-summary').textContent = summary;
    const differences = byId('differences');
    const issues = result.differences ?? [];
    differences.replaceChildren(...issues.map(text => element('li', text)));
    differences.hidden = !issues.length;
    if (balance) byId('preview-rows').replaceChildren(element('p', '本次只核对账户余额和可卖数量，不生成成交或资金流水。'));
    else if (snapshot) renderSnapshot(result);
    else renderRows(byId('preview-rows'), result.events, archive);
    byId('preview').hidden = false;
    if (result.token) pending = { token: result.token, data, workflow };
    byId('confirm').textContent = snapshot ? '确认同步券商持仓与现金' : archive ? '确认归档成交' : '确认更新本地台账';
    byId('confirm').hidden = !pending;
    status(issues.length ? '请核对差异后重新预览。' : result.duplicate ? '这份券商截图已同步。' : '预览完成。', !!issues.length);
    byId('preview').scrollIntoView({ block: 'nearest' });
  } catch (error) {
    status(error.message, true);
  } finally {
    button.disabled = false;
  }
});

byId('confirm').addEventListener('click', async () => {
  if (!pending) return;
  const button = byId('confirm');
  button.disabled = true;
  try {
    const { workflow, token: confirmationToken, data } = pending;
    const result = await api('/api/' + workflow + '/confirm', { token: confirmationToken, data });
    invalidate();
    for (const key of ['fill_id', 'price', 'quantity', 'fee', 'amount', 'reference_price', 'planned_risk']) fields[key].value = '';
    fields.file.value = '';
    fields.snapshot_complete.checked = fields.already_in_ledger.checked = false;
    if (workflow === 'broker-snapshot') {
      fields.screenshots.value = '';
      byId('ocr-note').hidden = true;
      if (pendingInbox) {
        const toArchive = pendingInbox;
        pendingInbox = null;
        api('/api/broker-snapshot/inbox/archive', toArchive).then(() => refreshInbox()).catch(() => {});
      }
    }
    await refresh(result.message);
  } catch (error) {
    status(error.message, true);
  } finally {
    button.disabled = false;
  }
});

const clock = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
}).format(new Date()).replace(' ', 'T');
fields.asof.value = clock;
fields.executed_at.value = clock.slice(0, 10) + 'T';
const requestedMode = query.get('mode') || (window.location.hash === '#broker-sync' ? 'snapshot' : '');
if (!alertId && ['snapshot', 'archive'].includes(requestedMode)) fields.mode.value = requestedMode;
updateMode();
refresh().catch(error => status(error.message, true));
refreshInbox();
document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshInbox(); });
setInterval(() => { if (!document.hidden && fields.mode.value === 'snapshot') refreshInbox(); }, 10000);
if (alertId) {
  api('/api/alert-journal').then(data => {
    const alert = data.rows.find(row => row.id === alertId);
    if (!alert || !alert.side) throw new Error('该提醒暂不可关联，请从提醒记录打开对应流水。');
    fields.code.value = alert.code;
    fields.side.value = alert.side;
    byId('alert-context').textContent = '关联提醒 · ' + alert.name + ' · ' + alert.kind;
    byId('alert-context').hidden = false;
    updateMode();
  }).catch(error => status(error.message, true));
}
