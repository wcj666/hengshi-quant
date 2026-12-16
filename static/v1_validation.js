const byId = id => document.getElementById(id);
const number = (value, digits = 0) => Number.isFinite(value) ? value.toLocaleString('zh-CN', {
  minimumFractionDigits: digits, maximumFractionDigits: digits,
}) : '—';
const suffixed = (value, suffix) => Number.isFinite(value) ? number(value, 2) + suffix : '—';
const money = value => Number.isFinite(value) ? '¥' + number(value, 2) : '—';
const labels = { development: '开发区间', validation: '验证区间', holdout: '留出区间' };

function element(tag, value) {
  const node = document.createElement(tag);
  node.textContent = value ?? '—';
  return node;
}

function row(label, values) {
  const tr = document.createElement('tr');
  const heading = element('th', label);
  heading.scope = 'row';
  tr.append(heading, ...values.map(value => element('td', value)));
  return tr;
}

function list(id, messages) {
  byId(id).replaceChildren(...messages.map(message => element('li', message)));
  byId(id).hidden = messages.length === 0;
}

function render(report) {
  const { meta, periods } = report;
  const sample = byId('sample');
  sample.textContent = meta.demo ? '合成演示' : '历史数据回放';
  sample.className = 'sample-type' + (meta.demo ? ' demo' : '');
  byId('source').textContent = `${meta.source} · 日历 ${meta.calendar_source}`;
  byId('initial-cash').textContent = `每段以 ${money(meta.initial_cash)} 现金重新开始。期末未平仓按已核验收盘价估值。`;
  const frozenAt = meta.rules_freeze_scope === 'replay_run' && typeof meta.rules_frozen_at === 'string'
    ? meta.rules_frozen_at : '';
  const freeze = frozenAt ? frozenAt.replace('T', ' ').replace(/\+08:00$/, '（北京时间）') : '未记录';
  byId('rule-freeze').textContent = `本次回放规则锁定 ${freeze} · 事前规则冻结未核验`;
  const holdout = periods.find(period => period.key === 'holdout');
  byId('holdout-sample').textContent = `留出区间 ${number(holdout?.summary?.session_count)} 个交易日，已结束 ${number(holdout?.summary?.closed_trade_count)} 笔交易。`;
  byId('results').replaceChildren(...periods.map(period => {
    const stats = period.summary;
    const phase = labels[period.key];
    const result = row(phase, [
      `${period.start} 至 ${period.end}`, number(stats.session_count), number(stats.closed_trade_count),
      number(period.open_position_count), money(stats.net_pnl), suffixed(stats.return_pct, '%'),
      suffixed(stats.avg_net_r, ' R'), suffixed(stats.max_drawdown_pct, '%'),
    ]);
    if (phase && /^[0-9a-f]{32}$/.test(meta.run_id ?? '')) {
      const link = element('a', phase);
      link.href = `/backtest/validation/download/${meta.run_id}/${period.key}/result.json`;
      link.title = '下载区间逐笔报告';
      result.firstElementChild.replaceChildren(link);
    }
    return result;
  }));
  const fields = [
    'symbol_sessions', 'complete_minutes_sessions', 'suspended_sessions', 'missing_sessions',
    'partial_minute_sessions', 'corporate_action_unverified_sessions', 'daily_unready_sessions',
    'benchmark_unready_days', 'universe_missing_days',
  ];
  byId('coverage').replaceChildren(...periods.map(period =>
    row(labels[period.key], fields.map(field => number(period.input_coverage?.[field])))
  ));
  list('warnings', [
    ...[report.current_parameter_note].filter(Boolean),
    ...(meta.warnings ?? []),
    ...(meta.gaps ?? []).map(gap =>
      `未纳入对照 ${gap.start} 至 ${gap.end}（${number(gap.session_count)} 个交易日）`
    ),
  ]);
  const periodWarnings = periods.flatMap(period =>
    (period.warnings ?? []).map(message => labels[period.key] + ' · ' + message)
  );
  list('period-warnings', periodWarnings);
  byId('evidence').replaceChildren(...[
    ['历史输入 SHA-256', meta.bundle_sha256], ['回放引擎 SHA-256', meta.engine_sha256],
  ].map(([label, value]) => {
    const item = document.createElement('div');
    const digest = element('dd', value);
    digest.className = 'digest';
    item.append(element('dt', label), digest);
    return item;
  }));
  byId('status').textContent = meta.demo ? '合成演示仅用于检查分段和报告流程。'
    : periodWarnings.length ? '区间结果附有数据或样本提示，请结合下方记录查看。' : '已加载最近一次区间对照。';
  byId('status').className = meta.demo || periodWarnings.length ? 'status warn' : 'status';
  byId('report').hidden = false;
}

let analyticsState = null;

function svgNode(tag, attrs = {}, text = null) {
  const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  if (text !== null) el.textContent = String(text);
  return el;
}

function renderLineChart(containerId, points, valueKey, opts) {
  const box = byId(containerId);
  if (!box) return;
  box.replaceChildren();
  if (!Array.isArray(points) || points.length < 2) {
    box.append(element('p', '有效估值交易日不足，暂无法绘制曲线。'));
    return;
  }
  const vals = points.map(p => Number(p[valueKey])).filter(Number.isFinite);
  if (vals.length < 2) {
    box.append(element('p', '曲线数据不完整。'));
    return;
  }
  const W = 560, H = 185, L = 52, R = 16, T = 16, B = 28;
  let lo = opts.minZero ? Math.min(0, ...vals) : Math.min(...vals);
  let hi = opts.maxZero ? Math.max(0, ...vals) : Math.max(...vals);
  if (lo === hi) { lo -= 1; hi += 1; }
  const pad = (hi - lo) * 0.08;
  if (!opts.maxZero) hi += pad;
  if (!opts.minZero) lo -= pad;
  const x = i => L + i * (W - L - R) / Math.max(1, points.length - 1);
  const y = v => T + (hi - v) / Math.max(1e-9, hi - lo) * (H - T - B);
  const svg = svgNode('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': opts.ariaLabel });

  for (let i = 0; i <= 3; i++) {
    const v = lo + (hi - lo) * i / 3;
    const yy = y(v);
    svg.append(svgNode('line', { x1: L, x2: W - R, y1: yy.toFixed(1), y2: yy.toFixed(1), stroke: '#e5ebf2' }));
    svg.append(svgNode('text', { x: L - 6, y: (yy + 3).toFixed(1), 'text-anchor': 'end', 'font-size': 10, fill: '#6c7c92' }, opts.fmt(v)));
  }
  const coords = points.map((p, i) => `${x(i).toFixed(1)},${y(Number(p[valueKey])).toFixed(1)}`);
  if (opts.fillArea) {
    const y0 = y(0).toFixed(1);
    const poly = `${L},${y0} ${coords.join(' ')} ${x(points.length - 1).toFixed(1)},${y0}`;
    svg.append(svgNode('polygon', { points: poly, fill: opts.fillArea, opacity: '0.25' }));
  }
  svg.append(svgNode('polyline', {
    fill: 'none', stroke: opts.stroke, 'stroke-width': 2.1, 'stroke-linejoin': 'round', points: coords.join(' '),
  }));
  svg.append(svgNode('text', { x: L, y: H - 8, 'font-size': 10, fill: '#6c7c92' }, points[0].date));
  svg.append(svgNode('text', { x: W - R, y: H - 8, 'text-anchor': 'end', 'font-size': 10, fill: '#6c7c92' }, points[points.length - 1].date));
  box.append(svg);
}

function heatClass(v) {
  if (!Number.isFinite(v) || v === 0) return '';
  if (v >= 3) return 'heat-pos-hi';
  if (v > 0) return 'heat-pos-lo';
  if (v <= -3) return 'heat-neg-hi';
  return 'heat-neg-lo';
}

function renderAnalyticsPeriod(period) {
  const kpiBox = byId('analytics-kpis');
  const monthlyBox = byId('analytics-monthly');
  const ddBox = byId('analytics-drawdowns');
  const wfBox = byId('analytics-wf-rows');
  const wfSummary = byId('analytics-wf-summary');
  if (!kpiBox || !period) return;
  const s = period.summary || {};
  const a = period.analytics || {};
  const risk = a.risk || {};
  const wf = a.walk_forward || {};
  const cards = [
    ['年化收益 / 夏普', suffixed(s.annualized_return_pct, '%'), `夏普 ${number(s.sharpe_ratio, 2)}`],
    ['索提诺 / 卡玛', number(risk.sortino_ratio ?? s.sortino_ratio, 2), `卡玛 ${number(s.calmar_ratio, 2)}`],
    ['95% VaR / CVaR', suffixed(risk.var_95_pct, '%'), `尾部均值 CVaR ${suffixed(risk.cvar_95_pct, '%')}`],
    ['尾部盈亏比 / 半凯利', number(risk.tail_ratio, 2), `半凯利参考 ${suffixed(risk.half_kelly_pct, '%')}`],
    ['日度胜率 / 连胜', suffixed(risk.positive_days_pct, '%'), `最长连胜 ${number(risk.max_consecutive_wins)} 笔`],
    ['最佳 / 最差单日', suffixed(risk.best_day_pct, '%'), `最差单日 ${suffixed(risk.worst_day_pct, '%')}`],
    ['年化波动率', suffixed(risk.daily_vol_annualized_pct, '%'), `平均仓位 ${suffixed(s.avg_exposure_pct, '%')}`],
    ['滚动窗口稳定性', wf.stability_grade || '样本不足', wf.window_count ? `正收益窗口 ${suffixed(wf.positive_window_pct, '%')}（${wf.window_count}段）` : '需至少 20 个交易日'],
  ];
  kpiBox.replaceChildren(...cards.map(([label, val, detail]) => {
    const wrap = document.createElement('div');
    const vEl = element('dd', val);
    vEl.className = 'metric-value';
    const dEl = element('dd', detail);
    dEl.className = 'metric-detail';
    wrap.append(element('dt', label), vEl, dEl);
    return wrap;
  }));

  const uw = a.underwater || [];
  renderLineChart('analytics-equity-svg', uw, 'return_pct', {
    ariaLabel: '净值累计收益率曲线', stroke: '#23558d', fillArea: null, minZero: false, maxZero: false,
    fmt: v => `${v.toFixed(1)}%`,
  });
  renderLineChart('analytics-underwater-svg', uw, 'drawdown_pct', {
    ariaLabel: '水下回撤曲线', stroke: '#ae3140', fillArea: '#ae3140', minZero: true, maxZero: true,
    fmt: v => `${v.toFixed(1)}%`,
  });

  const months = a.monthly_returns || [];
  if (!months.length) {
    const tr = document.createElement('tr');
    const td = element('td', '暂无完整月度估值数据。');
    td.colSpan = 14; td.className = 'empty';
    tr.append(td);
    monthlyBox.replaceChildren(tr);
  } else {
    monthlyBox.replaceChildren(...months.map(m => {
      const tr = document.createElement('tr');
      const th = element('th', m.year); th.scope = 'row';
      tr.append(th);
      for (let i = 1; i <= 12; i++) {
        const key = String(i).padStart(2, '0');
        const val = m.months?.[key];
        const td = element('td', Number.isFinite(val) ? `${val > 0 ? '+' : ''}${val.toFixed(2)}%` : '—');
        td.className = heatClass(val);
        tr.append(td);
      }
      const ytd = element('td', Number.isFinite(m.ytd_pct) ? `${m.ytd_pct > 0 ? '+' : ''}${m.ytd_pct.toFixed(2)}%` : '—');
      ytd.className = heatClass(m.ytd_pct);
      tr.append(ytd);
      return tr;
    }));
  }

  const eps = a.drawdown_episodes || [];
  if (!eps.length) {
    const tr = document.createElement('tr');
    const td = element('td', '本区间无明显回撤记录。');
    td.colSpan = 5; td.className = 'empty';
    tr.append(td);
    ddBox.replaceChildren(tr);
  } else {
    ddBox.replaceChildren(...eps.map(ep => row(ep.peak_date, [
      ep.trough_date,
      ep.recovered ? ep.recovery_date : '未修复',
      `-${number(ep.max_drawdown_pct, 2)}%`,
      `${number(ep.drawdown_days)}日 / ${ep.recovered ? number(ep.recovery_days) + '日' : '—'}`,
    ])));
  }

  wfSummary.textContent = wf.window_count
    ? `按 ${wf.window_sessions} 日滚动窗口（步长 ${wf.step_sessions} 日）共切分 ${wf.window_count} 段：中位收益 ${suffixed(wf.median_window_return_pct, '%')} · 最差窗口 ${suffixed(wf.worst_window_return_pct, '%')} · 最大窗口回撤 ${suffixed(wf.worst_window_drawdown_pct, '%')}`
    : '该区间不足 20 个交易日，暂无法计算滚动窗口。';
  const wRows = wf.windows || [];
  if (!wRows.length) {
    const tr = document.createElement('tr');
    const td = element('td', '样本长度不足 20 个交易日。');
    td.colSpan = 4; td.className = 'empty';
    tr.append(td);
    wfBox.replaceChildren(tr);
  } else {
    wfBox.replaceChildren(...wRows.map(w => row(`${w.start} ~ ${w.end}`, [
      suffixed(w.return_pct, '%'), suffixed(w.max_drawdown_pct, '%'), number(w.sharpe, 2),
    ])));
  }
}

function renderAblation(ablation) {
  const wrap = byId('ablation-wrap');
  const rowsEl = byId('ablation-rows');
  const statusEl = byId('ablation-status');
  const badge = byId('ablation-badge');
  if (!wrap || !rowsEl) return;
  if (!ablation || !Array.isArray(ablation.variants) || !ablation.variants.length) {
    wrap.hidden = true;
    return;
  }
  badge.hidden = false;
  badge.textContent = ablation.demo ? '合成演示对照' : '历史数据消融';
  badge.className = 'sample-type' + (ablation.demo ? ' demo' : '');
  statusEl.textContent = `${ablation.start} 至 ${ablation.end} · 期初 ${money(ablation.initial_cash)} · ${ablation.note || ''}`;
  rowsEl.replaceChildren(...ablation.variants.map(v => row(v.label, [
    suffixed(v.return_pct, '%'),
    v.return_delta_pct == null ? '基线' : `${v.return_delta_pct >= 0 ? '+' : ''}${number(v.return_delta_pct, 2)}%`,
    suffixed(v.max_drawdown_pct, '%'),
    v.drawdown_delta_pct == null ? '基线' : `${v.drawdown_delta_pct >= 0 ? '+' : ''}${number(v.drawdown_delta_pct, 2)}%`,
    number(v.calmar_ratio, 2),
    suffixed(v.win_rate_pct, '%'),
    number(v.win_loss_ratio, 2),
    suffixed(v.avg_net_r, ' R'),
    number(v.closed_trade_count),
  ])));
  wrap.hidden = false;
}

async function loadAnalytics(ablationMode = '') {
  const query = ablationMode ? `?ablation=${encodeURIComponent(ablationMode)}` : '';
  try {
    const response = await fetch('/api/backtest/analytics' + query, { cache: 'no-store' });
    if (!response.ok) return;
    const data = await response.json();
    analyticsState = data;
    const sel = byId('analytics-period');
    if (sel && Array.isArray(data.periods) && data.periods.length) {
      sel.replaceChildren(...data.periods.map(p => {
        const opt = document.createElement('option');
        opt.value = p.key;
        opt.textContent = `${labels[p.key] || p.key}（${p.start} ~ ${p.end}）`;
        return opt;
      }));
      renderAnalyticsPeriod(data.periods[data.periods.length - 1]);
      sel.value = data.periods[data.periods.length - 1].key;
    }
    if (data.ablation) renderAblation(data.ablation);
  } catch (err) {
    console.warn('analytics load skipped:', err);
  }
}

async function refresh() {
  const button = byId('refresh');
  const status = byId('status');
  button.disabled = true;
  byId('report').hidden = true;
  status.className = 'status';
  status.textContent = '正在读取区间对照…';
  try {
    const response = await fetch('/api/backtest/validation', { cache: 'no-store' });
    const report = await response.json();
    if (!response.ok) throw new Error(report.error || '读取区间对照失败。');
    render(report);
  } catch (error) {
    status.className = 'status warn';
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
  await loadAnalytics();
}

byId('analytics-period')?.addEventListener('change', e => {
  const hit = (analyticsState?.periods || []).find(p => p.key === e.target.value);
  if (hit) renderAnalyticsPeriod(hit);
});
byId('run-demo-ablation')?.addEventListener('click', async e => {
  const btn = e.target;
  btn.disabled = true;
  try { await loadAnalytics('demo'); }
  finally { btn.disabled = false; }
});
byId('refresh').addEventListener('click', refresh);
refresh();
