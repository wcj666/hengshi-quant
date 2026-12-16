(() => {
  'use strict';

  const $ = id => document.getElementById(id);
  const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
  const dateFormat = new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Shanghai',
  });
  const formatter = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 });
  const strategyStatus = { ready: '已就绪', watch: '观察中', review: '休市复盘', closed: '已休市', unavailable: '暂不可用' };
  let strategyData;
  let selected = 'short';
  let request;

  function element(tag, className, content) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (content !== undefined && content !== null) node.textContent = String(content);
    return node;
  }

  function timeLabel(value) {
    if (!value) return '';
    if (!String(value).includes('T')) return String(value);
    const date = new Date(value);
    return Number.isFinite(date.getTime()) ? dateFormat.format(date) + ' 北京时间' : '';
  }

  function number(value, unit = '') {
    return Number.isFinite(value) ? formatter.format(value) + unit : '—';
  }

  function change(value) {
    const color = value > 0 ? ' up' : value < 0 ? ' down' : '';
    return element('span', 'figure' + color,
      Number.isFinite(value) ? (value > 0 ? '+' : '') + formatter.format(value) + '%' : '—');
  }

  function stat(label, value) {
    const item = element('div');
    item.append(element('span', 'muted', label), element('strong', 'figure', value));
    return item;
  }

  function empty(text) {
    return element('p', 'card empty', text);
  }

  function renderMarket(data, failed) {
    const market = $('market-content');
    const sectors = $('sector-content');
    $('market-time').textContent = timeLabel(data?.updated_at || data?.asof);
    $('sector-time').textContent = [
      data?.sectors?.source, timeLabel(data?.sectors?.asof),
    ].filter(Boolean).join(' · ');
    if (!data?.valid) {
      const message = failed ? '大盘数据加载失败，请稍后刷新。' : '大盘数据暂不可用。';
      market.replaceChildren(empty(message));
    } else {
      const indices = element('div', 'indices');
      for (const index of data.indices || []) {
        const card = element('article', 'card index-card');
        card.append(element('strong', '', index.name || index.code), element('span', 'price figure', number(index.price)), change(index.pct));
        if (index.status) card.append(element('span', 'muted', index.status));
        indices.append(card);
      }
      if (!indices.childElementCount) indices.append(empty('暂无指数报价。'));
      const sentiment = data.sentiment || {};
      const stats = data.stats || {};
      const environment = element('article', 'card environment');
      const grid = element('div', 'stats');
      environment.append(element('h3', '', '市场环境'));
      if (sentiment.headline) environment.append(element('p', '', sentiment.headline));
      if (data.breadth?.valid && data.breadth.label) environment.append(element('p', 'muted', data.breadth.label));
      grid.append(
        stat('市场情绪', number(sentiment.score, ' / 100')),
        stat('成交额', number(stats.turnover_wan_yi, ' 万亿元')),
        stat('上涨家数', number(stats.advancing)),
        stat('下跌家数', number(stats.declining)),
        stat('涨停家数', number(stats.limit_up)),
        stat('跌停家数', number(stats.limit_down)),
      );
      environment.append(grid);
      market.replaceChildren(indices, environment);
    }
    const groups = element('div', 'groups');
    for (const [key, label] of [['industries_inflow', '行业净流入'], ['concepts_inflow', '概念净流入']]) {
      const rows = data?.sectors?.valid ? data.sectors[key] || [] : [];
      if (!rows.length) continue;
      const card = element('article', 'card sector-card');
      const list = element('ul', 'lines');
      for (const row of rows) {
        const line = element('li', 'pair');
        const values = element('div', 'values');
        values.append(change(row.change_pct), element('span', 'muted figure', number(row.net_yi, ' 亿')));
        line.append(element('strong', '', row.name), values);
        list.append(line);
      }
      card.append(element('h3', '', label), list);
      groups.append(card);
    }
    sectors.replaceChildren(groups.childElementCount ? groups : empty('板块资金数据暂不可用。'));
  }

  function renderStrategy() {
    const section = strategyData?.strategies?.[selected];
    const container = $('strategy');
    $('recommendation-time').textContent = timeLabel(section?.asof || strategyData?.generated_at);
    container.setAttribute('aria-labelledby', 'tab-' + selected);
    if (!section || section.status === 'unavailable') {
      container.replaceChildren(element('p', 'empty', '当前策略数据暂不可用。'));
      return;
    }
    const header = element('div');
    header.append(element('h3', '', [section.label, strategyStatus[section.status]].filter(Boolean).join(' · ')));
    if (section.headline) header.append(element('p', '', section.headline));
    if (section.principle) header.append(element('p', 'muted', section.principle));
    if (section.action) header.append(element('p', 'strategy-action', section.action));
    const metrics = element('div', 'stats');
    for (const item of section.metrics || []) {
      metrics.append(stat(item.label, item.value ?? '—'));
    }
    if (metrics.childElementCount) header.append(metrics);
    const criteria = element('details');
    if (section.criteria?.length) {
      criteria.append(element('summary', '', '选股条件'));
      const list = element('ul');
      for (const item of section.criteria) list.append(element('li', '', item));
      criteria.append(list);
      header.append(criteria);
    }
    if (section.source) header.append(element('p', 'muted', section.source));
    const candidates = element('div', 'candidates');
    for (const row of section.candidates || []) {
      const card = element('article', 'candidate');
      const head = element('div', 'pair');
      const name = element('strong', '', row.name || row.code);
      if (row.name && row.code) name.append(element('code', '', row.code));
      const values = element('div', 'values');
      values.append(element('span', 'figure', number(row.price, ' 元')), change(row.pct));
      head.append(name, values);
      card.append(head);
      if (row.reason) card.append(element('p', '', row.reason));
      if (Array.isArray(row.details) && row.details.length) {
        for (const detail of row.details.slice(0, 3)) {
          card.append(element('p', 'muted', '· ' + detail));
        }
      }
      const caption = [
        row.sector,
        timeLabel(row.source_timestamp),
        row.review_only || row.price_kind === 'review' ? '休市复盘 · 不可下单' : (row.tradeable === false ? '仅观察' : ''),
        row.tradeable === true && row.ask_price > 0 ? '卖一 ' + number(row.ask_price, ' 元') : '',
        row.one_lot_cost > 0 ? '1手约 ¥' + Math.round(row.one_lot_cost) : '',
      ].filter(Boolean).join(' · ');
      if (caption) card.append(element('p', 'muted', caption));
      candidates.append(card);
    }
    if (!candidates.childElementCount) candidates.append(element('p', 'empty', '当前没有符合条件的候选。'));
    container.replaceChildren(header, candidates);
  }

  function announce(message) {
    $('notice').textContent = message;
    $('notice').hidden = !message;
  }

  async function load(path, signal) {
    const response = await fetch('/kanpan/' + path, {
      headers: { Accept: 'application/json' },
      signal, cache: 'no-store', credentials: 'omit', redirect: 'error',
    });
    const value = await response.json();
    return response.ok && value?.ok ? value.data : null;
  }

  async function refresh() {
    request?.abort();
    const controller = new AbortController();
    request = controller;
    $('refresh').disabled = true;
    $('dashboard').setAttribute('aria-busy', 'true');
    announce('正在读取行情…');
    const timer = setTimeout(() => controller.abort(), 25000);
    try {
      const result = await Promise.allSettled([
        load('market', controller.signal), load('recommendations', controller.signal),
      ]);
      if (request !== controller) return;
      const [market, recommendations] = result.map(item => item.status === 'fulfilled' ? item.value : null);
      if (recommendations) strategyData = recommendations;
      renderMarket(market, !market);
      renderStrategy();
      if (market && recommendations) announce('');
      else announce(market || recommendations ? '部分数据暂不可用，已保留上次有效快照，请稍后刷新。' : '未能读取行情，请检查网络连接后刷新。');
    } finally {
      clearTimeout(timer);
      if (request === controller) {
        request = undefined;
        $('refresh').disabled = false;
        $('dashboard').setAttribute('aria-busy', 'false');
      }
    }
  }

  $('refresh').addEventListener('click', () => void refresh());
  function selectTab(tab) {
    selected = tab.dataset.strategy;
    for (const item of tabs) {
      item.setAttribute('aria-selected', String(item === tab));
      item.tabIndex = item === tab ? 0 : -1;
    }
    renderStrategy();
  }
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => selectTab(tab));
    tab.addEventListener('keydown', event => {
      const positions = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: tabs.length - 1 };
      if (!Object.hasOwn(positions, event.key)) return;
      event.preventDefault();
      const next = tabs[(positions[event.key] + tabs.length) % tabs.length];
      selectTab(next);
      next.focus();
    });
  });
  void refresh();
})();
