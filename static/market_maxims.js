(() => {
  const banner = document.getElementById('market-maxims');
  if (!banner) return;

  const title = document.getElementById('market-maxims-title');
  const action = document.getElementById('market-maxims-action');
  const actionText = document.getElementById('market-maxims-action-text');
  const detail = document.getElementById('market-maxims-detail');
  const date = document.getElementById('market-maxims-date');
  const phase = document.getElementById('market-maxims-phase');
  const matchMeta = document.getElementById('market-maxims-match-meta');
  const more = document.getElementById('market-maxims-more');
  const moreTitle = document.getElementById('market-maxims-more-title');
  const matches = document.getElementById('market-maxims-matches');
  const indices = document.getElementById('market-maxims-indices');
  const source = document.getElementById('market-maxims-source');
  const catalog = document.getElementById('market-maxims-catalog');
  const catalogTitle = document.getElementById('market-maxims-catalog-title');
  const ruleList = document.getElementById('market-maxims-rules');
  const chinaDate = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai', dateStyle: 'short' });
  const unavailable = { status: 'unavailable', title: '行情待核验', detail: '暂时无法读取祖训提示，下一轮会重新核对。' };
  const severity = { risk: '风险', watch: '观察' };
  let lastRender;
  let lastCatalog;
  let requestPending = false;

  function text(value) {
    return typeof value === 'string' ? value : '';
  }

  function element(tag, content, className) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (content) node.textContent = content;
    return node;
  }

  function setOptional(node, content) {
    node.hidden = !content;
    node.textContent = content;
  }

  function matchContext(match) {
    return [severity[match.severity], text(match.scope), text(match.moment)].filter(Boolean).join(' · ');
  }

  function matchNode(match) {
    const row = element('li', '', 'market-maxims-match');
    const label = element('strong', match.label);
    label.dataset.severity = match.severity;
    row.append(label, element('small', matchContext(match)));
    const advice = text(match.action).trim();
    if (advice) {
      const line = element('p', '', 'market-maxims-action');
      line.append(element('strong', '怎么办'), ` ${advice}`);
      row.append(line);
    }
    if (match.evidence) row.append(element('div', match.evidence));
    return row;
  }

  function renderCatalog(rules) {
    if (!Array.isArray(rules)) return;
    const available = rules.filter(rule => rule && text(rule.text));
    const current = JSON.stringify(available);
    if (current === lastCatalog) return;
    lastCatalog = current;

    const groups = new Map();
    for (const rule of available) {
      const group = text(rule.group) || '祖训';
      if (!groups.has(group)) groups.set(group, []);
      groups.get(group).push(rule);
    }

    const sections = [];
    for (const [group, entries] of groups) {
      const section = element('div', '', 'market-maxims-rule-group');
      const list = element('ul', '', 'market-maxims-rule-list');
      list.setAttribute('role', 'list');
      for (const rule of entries) {
        const number = Number(rule.id);
        const index = Number.isInteger(number) && number >= 1 && number <= 30 ? `${number}.` : '原有';
        const row = element('li', '', 'market-maxims-rule');
        const body = element('div', rule.text);
        if (text(rule.condition)) body.append(element('small', rule.condition));
        row.append(element('span', index, 'market-maxims-rule-index'), body);
        list.append(row);
      }
      section.append(element('h3', group), list);
      sections.push(section);
    }

    catalogTitle.textContent = `祖训清单（${available.length} 条）`;
    ruleList.replaceChildren(...sections);
    catalog.hidden = available.length === 0;
  }

  function render(data) {
    renderCatalog(data?.rules);
    const today = chinaDate.format(new Date());
    if (!text(data?.status) || (data.date && data.date !== today)) data = unavailable;
    const current = data.date === today;
    const hasMatches = Array.isArray(data.matches);
    const entries = current && hasMatches ? data.matches.filter(match => (
      match && text(match.label) && (match.severity === 'risk' || match.severity === 'watch')
    )) : [];
    const primary = entries.find(match => match.severity === 'risk') || entries[0];
    const additional = entries.filter(match => match !== primary);
    const display = {
      status: data.status,
      severity: primary?.severity || (current && !hasMatches && data.status === 'triggered' ? 'risk' : 'neutral'),
      title: primary?.label || text(data.title) || '今日暂无祖训命中',
      action: text(primary?.action).trim(),
      detail: text(primary?.evidence) || text(data.detail),
      meta: primary ? matchContext(primary) : '',
      date: current ? data.date : '',
      phase: text(data.phase),
      source: [text(data.source), text(data.coverage)].filter(Boolean).join(' · '),
      indices: current && Array.isArray(data.indices) ? data.indices : [],
      additional,
    };
    const view = JSON.stringify(display);
    if (view === lastRender) return;
    lastRender = view;

    banner.dataset.status = display.status;
    banner.dataset.severity = display.severity;
    title.textContent = display.title;
    action.hidden = !display.action;
    actionText.textContent = display.action;
    detail.textContent = display.detail;
    date.dateTime = display.date;
    setOptional(date, display.date);
    setOptional(phase, display.phase);
    setOptional(matchMeta, display.meta);
    setOptional(source, display.source);

    moreTitle.textContent = `其他命中（${additional.length} 项）`;
    matches.replaceChildren(...additional.map(matchNode));
    more.hidden = additional.length === 0;

    const rows = display.indices.filter(Boolean).map(row => {
      const gap = row.gap_pct;
      const change = Number.isFinite(gap) ? `${gap > 0 ? '+' : ''}${gap.toFixed(2)}%` : '待核验';
      return element('li', `${row.name || row.code} ${change}`);
    });
    indices.replaceChildren(...rows);
    indices.hidden = rows.length === 0;
  }

  async function refresh() {
    if (document.hidden) return;
    if (date.dateTime && date.dateTime !== chinaDate.format(new Date())) render(unavailable);
    if (requestPending) return;
    requestPending = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await fetch('/api/market-maxims', { cache: 'no-store', signal: controller.signal });
      if (!response.ok) throw new Error('Market maxims unavailable');
      render(await response.json());
    } catch {
      render(unavailable);
    } finally {
      clearTimeout(timeout);
      requestPending = false;
    }
  }

  refresh();
  setInterval(refresh, 15000);
  document.addEventListener('visibilitychange', refresh);
  document.getElementById('refresh')?.addEventListener('click', refresh);
})();
