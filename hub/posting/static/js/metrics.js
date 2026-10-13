/* Analytics dashboard. One state object (the filters), one fetch, one render per
   widget. A click on a chart adds a filter to the state and everything redraws
   from the server's answer, so no widget ever disagrees with another.

   Everything is built with DOM calls, never innerHTML: post text is pasted in
   from anywhere. */
(() => {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const compact = new Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 1 });
  const full = new Intl.NumberFormat('en');

  function el(tag, props, ...kids) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props || {})) {
      if (value === false || value == null) continue;
      if (key === 'text') node.textContent = value;
      else if (key === 'class') node.className = value;
      else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? '' : value);
    }
    for (const kid of kids.flat()) {
      if (kid == null || kid === false) continue;
      node.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return node;
  }
  const clear = (node) => { while (node.firstChild) node.removeChild(node.firstChild); return node; };
  const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const num = (v) => (v == null ? '—' : full.format(v));
  const short = (v) => (v == null ? '—' : compact.format(v));
  const pct = (v, digits = 0) => (v == null ? '—' : `${(v * 100).toFixed(digits)}%`);
  const hourName = (h) => `${h % 12 === 0 ? 12 : h % 12} ${h < 12 ? 'AM' : 'PM'}`;
  const dateName = (iso) => {
    const [y, m, d] = iso.split('-').map(Number);
    return new Date(y, m - 1, d).toLocaleDateString('en', { month: 'short', day: 'numeric' });
  };

  // --- State -------------------------------------------------------------------------

  const KEYS = ['sentiment', 'word', 'weekday', 'hour', 'day', 'post', 'format', 'topic', 'emotion'];
  const fresh = () => ({
    platforms: [], days: '30', start: '', end: '', kind: '', field: '', compare: true,
    sentiment: '', word: '', weekday: '', hour: '', day: '', post: '', format: '', topic: '', emotion: '',
  });
  let state = fresh();
  let metric = 'interactions';
  let gran = 'day';
  let feature = 'format';
  let board = 'hashtags';
  let data = null;
  const hidden = new Set();
  const charts = {};
  let ticket = 0;
  const typeNames = JSON.parse(($('#type-names') || {}).textContent || '{}');

  function readUrl() {
    const q = new URLSearchParams(location.search);
    state = fresh();
    state.platforms = (q.get('platform') || '').split(',').filter(Boolean);
    state.days = q.get('days') || '30';
    for (const k of ['start', 'end', 'kind', 'sentiment', 'word', 'weekday', 'hour', 'day', 'post', 'format', 'topic', 'emotion']) state[k] = q.get(k) || '';
    state.field = q.get('author_field') || '';
    state.compare = q.get('compare') !== '0';
    if (state.start && state.end) state.days = 'custom';
    metric = q.get('metric') || metric;
    gran = q.get('granularity') === 'week' ? 'week' : 'day';
  }

  function query(extra = {}, { withView = false } = {}) {
    const s = { ...state, ...extra };
    const q = new URLSearchParams();
    if (s.platforms.length) q.set('platform', s.platforms.join(','));
    if (s.days === 'custom' || (s.start && s.end)) { q.set('start', s.start); q.set('end', s.end); }
    else q.set('days', s.days);
    if (s.kind) q.set('kind', s.kind);
    if (s.field) q.set('author_field', s.field);
    for (const k of KEYS) if (s[k] !== '' && s[k] != null) q.set(k, s[k]);
    if (!s.compare) q.set('compare', '0');
    if (withView) { q.set('metric', metric); q.set('granularity', gran); }
    return q;
  }

  async function refresh() {
    const mine = ++ticket;
    history.replaceState(null, '', `?${query({}, { withView: true })}`);
    document.body.classList.add('mx-loading');
    $('#mx-error').hidden = true;
    try {
      const response = await fetch(`/api/metrics/dashboard?${query({}, { withView: true })}`, { headers: { Accept: 'application/json' } });
      if (response.status === 401) { location.href = '/login'; return; }
      if (!response.ok) throw new Error(`The server answered ${response.status}`);
      const body = await response.json();
      if (mine !== ticket) return;
      data = body;
      render();
    } catch (err) {
      if (mine !== ticket) return;
      const box = $('#mx-error');
      box.textContent = `Could not load the numbers: ${err.message}`;
      box.hidden = false;
    } finally {
      if (mine === ticket) document.body.classList.remove('mx-loading');
    }
  }

  const toggle = (key, value) => { state[key] = state[key] === String(value) ? '' : String(value); refresh(); };

  // --- Colours and chart plumbing -----------------------------------------------------

  const platformColor = (key) => {
    const keys = (data && data.options.platforms.map((p) => p.key)) || [];
    const i = Math.max(0, keys.indexOf(key));
    return css(`--s${(i % 8) + 1}`);
  };
  const platformName = (key) => (data && data.platform_names[key]) || key;

  function makeChart(id, config) {
    if (charts[id]) charts[id].destroy();
    const ink = css('--muted');
    const grid = css('--mx-grid');
    const opts = config.options = config.options || {};
    opts.responsive = true;
    opts.maintainAspectRatio = false;
    opts.animation = false;
    const plugins = opts.plugins = opts.plugins || {};
    plugins.tooltip = {
      backgroundColor: css('--surface'), titleColor: css('--text'), bodyColor: css('--text'),
      borderColor: css('--border'), borderWidth: 1, padding: 8, ...(plugins.tooltip || {}),
    };
    plugins.legend = plugins.legend || { display: false };
    for (const scale of Object.values(opts.scales || {})) {
      scale.grid = { color: grid, ...(scale.grid || {}) };
      scale.ticks = { color: ink, ...(scale.ticks || {}) };
      scale.border = { color: grid };
      if (scale.title) scale.title = { color: ink, ...scale.title };
    }
    charts[id] = new Chart($(`#${id}`), config);
    return charts[id];
  }

  function note(id, text) {
    const target = $(`#${id}`);
    target.textContent = text || '';
  }

  // --- Filters bar --------------------------------------------------------------------

  function syncFilters() {
    const options = data.options;
    for (const chip of $$('#f-platforms .mx-chip')) {
      const on = state.platforms.includes(chip.dataset.platform);
      chip.setAttribute('aria-pressed', String(on));
      $('.mx-dot', chip).style.background = platformColor(chip.dataset.platform);
    }
    const days = $('#f-days');
    const known = $$('option', days).some((o) => o.value === state.days);
    days.value = known ? state.days : 'custom';
    $('#f-custom').hidden = days.value !== 'custom';
    $('#f-start').value = state.start;
    $('#f-end').value = state.end;
    $('#f-compare').checked = state.compare;
    fillSelect($('#f-kind'), options.kinds, state.kind, (k) => typeNames[k] || k);
    fillSelect($('#f-field'), options.fields, state.field, (f) => f);

    const active = clear($('#f-active'));
    const chip = (label, key) => active.append(el('button', { type: 'button', class: 'mx-chip mx-removable', onclick: () => { for (const k of [].concat(key)) state[k] = ''; refresh(); } }, label));
    if (state.sentiment) chip(`Tone: ${state.sentiment}`, 'sentiment');
    if (state.word) chip(`Word: ${state.word}`, 'word');
    if (state.weekday !== '' && state.hour !== '') chip(`${WEEKDAYS[Number(state.weekday)]} ${hourName(Number(state.hour))}`, ['weekday', 'hour']);
    if (state.day) chip(`Day: ${dateName(state.day)}`, 'day');
    if (state.post) chip(`Post #${state.post}`, 'post');
    if (state.format) chip(`Type: ${formatLabel(state.format)}`, 'format');
    if (state.topic) chip(`Topic: ${state.topic}`, 'topic');
    if (state.emotion) chip(`Emotion: ${emotionName(state.emotion)}`, 'emotion');
  }

  function fillSelect(select, values, current, label) {
    const keep = select.options[0];
    clear(select).append(keep);
    const all = new Set(values);
    if (current) all.add(current);
    for (const v of [...all].sort()) select.append(el('option', { value: v, text: label(v) }));
    select.value = current;
  }

  function bindFilters() {
    $('#f-platforms').addEventListener('click', (e) => {
      const chip = e.target.closest('.mx-chip');
      if (!chip) return;
      const key = chip.dataset.platform;
      state.platforms = state.platforms.includes(key) ? state.platforms.filter((p) => p !== key) : [...state.platforms, key];
      refresh();
    });
    $('#f-days').addEventListener('change', (e) => {
      if (e.target.value === 'custom') { $('#f-custom').hidden = false; return; }
      state.days = e.target.value; state.start = state.end = ''; refresh();
    });
    const dates = () => { if ($('#f-start').value && $('#f-end').value) { state.start = $('#f-start').value; state.end = $('#f-end').value; state.days = 'custom'; refresh(); } };
    $('#f-start').addEventListener('change', dates);
    $('#f-end').addEventListener('change', dates);
    $('#f-kind').addEventListener('change', (e) => { state.kind = e.target.value; refresh(); });
    $('#f-field').addEventListener('change', (e) => { state.field = e.target.value; refresh(); });
    $('#f-compare').addEventListener('change', (e) => { state.compare = e.target.checked; refresh(); });
    $('#f-reset').addEventListener('click', () => { state = fresh(); metric = 'interactions'; gran = 'day'; refresh(); });
    $('#c-metric').addEventListener('click', (e) => { const b = e.target.closest('button'); if (b) { metric = b.dataset.metric; refresh(); } });
    $('#ex-expand').addEventListener('click', () => { $$('#emotion-examples details').forEach((d) => { d.open = true; }); });
    $('#ex-collapse').addEventListener('click', () => { $$('#emotion-examples details').forEach((d) => { d.open = false; }); });
    $('#c-board').addEventListener('click', (e) => { const b = e.target.closest('button'); if (b) { board = b.dataset.board; renderBoard(); } });
    $('#c-gran').addEventListener('click', (e) => { const b = e.target.closest('button'); if (b) { gran = b.dataset.gran; refresh(); } });
  }

  // --- KPI tiles ----------------------------------------------------------------------

  function spark(values) {
    const pts = values.map((v, i) => [i, v]).filter(([, v]) => v != null);
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 100 28');
    svg.setAttribute('preserveAspectRatio', 'none');
    svg.setAttribute('aria-hidden', 'true');
    if (pts.length < 2) return svg;
    const max = Math.max(...pts.map(([, v]) => v));
    const min = Math.min(...pts.map(([, v]) => v));
    const span = max - min || 1;
    const line = document.createElementNS('http://www.w3.org/2000/svg', 'polyline');
    line.setAttribute('points', pts.map(([i, v]) => `${(i / Math.max(1, values.length - 1)) * 100},${26 - ((v - min) / span) * 24}`).join(' '));
    svg.append(line);
    return svg;
  }

  function delta(change, { invert = false, absolute = null } = {}) {
    if (absolute != null) {
      if (absolute === 0) return el('span', { class: 'mx-kpi-delta', text: 'no change' });
      return el('span', { class: `mx-kpi-delta ${absolute > 0 ? 'up' : 'down'}`, text: `${absolute > 0 ? '▲' : '▼'} ${num(Math.abs(absolute))} this period` });
    }
    if (change == null) return el('span', { class: 'mx-kpi-delta', text: data.kpis.previous ? 'no earlier numbers' : '' });
    const good = invert ? change < 0 : change > 0;
    const cls = change === 0 ? '' : good ? 'up' : 'down';
    return el('span', { class: `mx-kpi-delta ${cls}`, text: `${change > 0 ? '▲' : change < 0 ? '▼' : '='} ${Math.abs(change * 100).toFixed(0)}% vs before` });
  }

  function renderKpis() {
    const k = data.kpis;
    const cur = k.current;
    const failureDelta = k.failure_rate != null && k.failure_rate_before != null ? k.failure_rate - k.failure_rate_before : null;
    const tiles = [
      { label: 'Views', value: short(cur.views), d: delta(k.change.views), spark: k.spark.views, metric: 'views', title: 'Platforms that do not report views show as —' },
      { label: 'Reach', value: short(cur.reach), d: delta(k.change.reach), spark: k.spark.reach, metric: 'reach', title: 'Only Facebook and Instagram report reach' },
      { label: 'Interactions', value: short(cur.interactions), d: delta(k.change.interactions), spark: k.spark.interactions, metric: 'interactions' },
      { label: 'Engagement rate', value: pct(cur.engagement_rate, 1), d: delta(k.change.engagement_rate), title: 'Interactions per view, for posts whose platform reports views' },
      { label: 'Followers', value: short(k.followers), d: delta(null, { absolute: k.followers_change }), spark: k.spark.followers, href: '#mix' },
      { label: 'Posts', value: num(cur.posts), d: delta(k.change.posts), spark: k.spark.posts, drawer: true },
      { label: 'Failure rate', value: pct(k.failure_rate, 1), d: failureDelta == null ? el('span', { class: 'mx-kpi-delta', text: `${k.failed} of ${k.finished} sends` }) : el('span', { class: `mx-kpi-delta ${failureDelta > 0 ? 'down' : failureDelta < 0 ? 'up' : ''}`, text: `${failureDelta > 0 ? '▲' : failureDelta < 0 ? '▼' : '='} ${Math.abs(failureDelta * 100).toFixed(1)} pts · ${k.failed} of ${k.finished}` }), href: '/metrics/failures' },
    ];
    const host = clear($('#kpis'));
    for (const t of tiles) {
      const body = [el('span', { class: 'mx-kpi-label', text: t.label }), el('span', { class: 'mx-kpi-value', text: t.value }), t.d, t.spark ? spark(t.spark) : null];
      if (t.href && t.href.startsWith('/')) {
        host.append(el('a', { class: 'mx-kpi', href: t.href, title: t.title }, body));
        continue;
      }
      host.append(el('button', {
        type: 'button', class: 'mx-kpi', title: t.title, 'aria-pressed': String(t.metric === metric),
        onclick: () => {
          if (t.metric) { metric = t.metric; refresh(); $('#trends').scrollIntoView(); }
          else if (t.drawer) openDrawer({});
          else if (t.href) $(t.href).scrollIntoView();
        },
      }, body));
    }
  }

  // --- Trend --------------------------------------------------------------------------

  function legend(host, items, onToggle) {
    clear(host);
    for (const item of items) {
      host.append(el('button', { type: 'button', 'aria-pressed': String(!hidden.has(item.key)), onclick: () => onToggle(item.key) },
        el('i', { class: 'mx-swatch', style: `background:${item.color}` }), item.label));
    }
  }

  function renderTrend() {
    for (const b of $$('#c-metric button')) b.setAttribute('aria-pressed', String(b.dataset.metric === metric));
    for (const b of $$('#c-gran button')) b.setAttribute('aria-pressed', String(b.dataset.gran === gran));
    const names = Object.keys(data.series).filter((k) => k !== 'all');
    const all = data.series.all || [];
    const labels = all.map((p) => p.date);
    const lookup = (rows) => new Map(rows.map((p) => [p.date, p[metric]]));
    const sets = [];
    const items = [];
    const ink = css('--text');
    for (const name of names) items.push({ key: name, label: platformName(name), color: platformColor(name) });
    if (names.length > 1) items.push({ key: 'all', label: 'All platforms', color: ink });
    const spikeDates = new Set(data.spikes.map((s) => s.date));
    for (const item of items) {
      if (hidden.has(item.key)) continue;
      const rows = lookup(data.series[item.key]);
      const isAll = item.key === 'all';
      const carries = isAll || names.length === 1;
      sets.push({
        label: item.label, data: labels.map((l) => (rows.has(l) ? rows.get(l) : null)),
        borderColor: item.color, backgroundColor: item.color, borderWidth: isAll ? 3 : 2, tension: 0, spanGaps: true,
        pointRadius: labels.map((l) => (carries && spikeDates.has(l) ? 7 : 2)),
        pointHoverRadius: 6, pointBackgroundColor: labels.map((l) => (carries && spikeDates.has(l) ? css('--warn') : item.color)),
        pointBorderColor: css('--surface'), pointBorderWidth: labels.map((l) => (carries && spikeDates.has(l) ? 2 : 0)),
      });
    }
    legend($('#trend-legend'), items, (key) => { hidden.has(key) ? hidden.delete(key) : hidden.add(key); renderTrend(); });
    const anyData = sets.some((s) => s.data.some((v) => v != null));
    note('trend-note', anyData ? '' : `No platform in this selection reports ${metric} for these posts.`);
    const chart = makeChart('ch-trend', {
      type: 'line', data: { labels, datasets: sets },
      options: {
        interaction: { mode: 'index', intersect: false },
        scales: {
          x: { ticks: { callback(v) { return dateName(this.getLabelForValue(v)); }, maxRotation: 0, autoSkipPadding: 14 } },
          y: { beginAtZero: true, ticks: { callback: (v) => short(v) } },
        },
        plugins: { tooltip: { callbacks: { title: (items2) => (gran === 'week' ? `Week of ${dateName(items2[0].label)}` : dateName(items2[0].label)), label: (c) => `${c.dataset.label}: ${num(c.parsed.y)}` } } },
        onClick: (_e, elements) => {
          if (!elements.length) return;
          const date = labels[elements[0].index];
          if (gran === 'day') { state.day = date; refresh(); openDrawer({ day: date }); return; }
          const end = new Date(date + 'T00:00:00'); end.setDate(end.getDate() + 6);
          const iso = `${end.getFullYear()}-${String(end.getMonth() + 1).padStart(2, '0')}-${String(end.getDate()).padStart(2, '0')}`;
          openDrawer({ start: date, end: iso, days: 'custom' });
        },
      },
    });
    // The zoom strip: two sliders over the day indices.
    const range = $('#trend-range');
    range.hidden = labels.length < 8;
    const from = $('#range-from'); const to = $('#range-to');
    for (const input of [from, to]) { input.max = String(Math.max(0, labels.length - 1)); }
    from.value = '0'; to.value = String(Math.max(0, labels.length - 1));
    const zoom = () => {
      let a = Number(from.value); let b = Number(to.value);
      if (a > b) [a, b] = [b, a];
      chart.options.scales.x.min = a; chart.options.scales.x.max = b;
      chart.update('none');
    };
    from.oninput = zoom; to.oninput = zoom;
    $('#range-reset').onclick = () => { from.value = '0'; to.value = to.max; zoom(); };

    const host = clear($('#spikes'));
    if (data.spikes.length) host.append(el('span', { class: 'small muted', text: 'Spikes:' }));
    for (const s of data.spikes) {
      host.append(el('button', { type: 'button', class: 'mx-chip', onclick: () => { state.day = s.date; refresh(); openDrawer({ day: s.date }); } },
        `${dateName(s.date)}: ${short(s.value)} ${metric} (usually ${short(s.typical)}) · ${s.posts} post${s.posts === 1 ? '' : 's'}`));
    }
    if (!data.spikes.length && gran === 'day' && anyData) host.append(el('span', { class: 'small muted', text: 'No spikes: no day stood far above the usual (needs at least 7 days with numbers).' }));
  }

  // --- Breakdown ----------------------------------------------------------------------

  function renderMix() {
    const keys = ['likes', 'reposts', 'replies', 'quotes', 'saves'];
    const surface = css('--surface');
    makeChart('ch-mix', {
      type: 'bar',
      data: {
        labels: data.mix.map((p) => p.date),
        datasets: keys.map((k, i) => ({ label: k[0].toUpperCase() + k.slice(1), data: data.mix.map((p) => p[k]), backgroundColor: css(`--s${i + 1}`), borderColor: surface, borderWidth: 1, stack: 'mix' })),
      },
      options: {
        interaction: { mode: 'index', intersect: false },
        plugins: { legend: { display: true, position: 'bottom', labels: { color: css('--muted'), boxWidth: 12 } }, tooltip: { callbacks: { title: (i) => dateName(i[0].label) } } },
        scales: { x: { stacked: true, ticks: { callback(v) { return dateName(this.getLabelForValue(v)); }, maxRotation: 0, autoSkipPadding: 14 } }, y: { stacked: true, beginAtZero: true, ticks: { callback: (v) => short(v) } } },
      },
    });
  }

  function renderPlatforms() {
    const rows = data.platforms;
    makeChart('ch-platforms', {
      type: 'bar',
      data: { labels: rows.map((r) => platformName(r.platform)), datasets: [{ data: rows.map((r) => r.per_post), backgroundColor: rows.map((r) => platformColor(r.platform)), borderRadius: 4 }] },
      options: {
        indexAxis: 'y',
        scales: { x: { beginAtZero: true, title: { display: true, text: 'interactions per post' } }, y: { grid: { display: false } } },
        plugins: { tooltip: { callbacks: { label: (c) => `${num(c.parsed.x)} per post across ${rows[c.dataIndex].read} read of ${rows[c.dataIndex].posts} posts` } } },
        onClick: (_e, els) => { if (els.length) { const key = rows[els[0].index].platform; state.platforms = state.platforms.length === 1 && state.platforms[0] === key ? [] : [key]; refresh(); } },
      },
    });
  }

  function renderFollowers() {
    const series = data.followers;
    const names = Object.keys(series).filter((k) => k !== 'all');
    const dates = [...new Set(Object.values(series).flat().map((p) => p.date))].sort();
    if (!dates.length) {
      if (charts['ch-followers']) { charts['ch-followers'].destroy(); delete charts['ch-followers']; }
      note('follow-note', 'No follower counts yet. They are read once a day with the post numbers; Reddit does not report them.');
      return;
    }
    note('follow-note', 'Counted once a day.');
    const keys = names.length > 1 ? [...names, 'all'] : names;
    makeChart('ch-followers', {
      type: 'line',
      data: {
        labels: dates,
        datasets: keys.map((k) => {
          const rows = new Map(series[k].map((p) => [p.date, p.followers]));
          return { label: k === 'all' ? 'All platforms' : platformName(k), data: dates.map((d) => (rows.has(d) ? rows.get(d) : null)), borderColor: k === 'all' ? css('--text') : platformColor(k), backgroundColor: k === 'all' ? css('--text') : platformColor(k), borderWidth: k === 'all' ? 3 : 2, pointRadius: 2, spanGaps: true, tension: 0 };
        }),
      },
      options: {
        interaction: { mode: 'index', intersect: false },
        plugins: { legend: { display: keys.length > 1, position: 'bottom', labels: { color: css('--muted'), boxWidth: 12 } }, tooltip: { callbacks: { title: (i) => dateName(i[0].label) } } },
        scales: { x: { ticks: { callback(v) { return dateName(this.getLabelForValue(v)); }, maxRotation: 0, autoSkipPadding: 14 } }, y: { ticks: { callback: (v) => short(v) } } },
      },
    });
  }

  const TONES = [['positive', '--s1'], ['neutral', '--muted'], ['negative', '--s2']];
  function renderTone() {
    const counts = data.sentiment.counts;
    const values = TONES.map(([k]) => counts[k] || 0);
    const total = values.reduce((a, b) => a + b, 0);
    const colours = TONES.map(([, v]) => css(v));
    makeChart('ch-tone', {
      type: 'doughnut',
      data: { labels: TONES.map(([k]) => k), datasets: [{ data: values, backgroundColor: colours, borderColor: css('--surface'), borderWidth: 2 }] },
      options: {
        cutout: '62%',
        plugins: { tooltip: { callbacks: { label: (c) => `${c.label}: ${c.parsed} post${c.parsed === 1 ? '' : 's'}` } } },
        onClick: (_e, els) => { if (els.length) toggle('sentiment', TONES[els[0].index][0]); },
      },
    });
    const host = clear($('#tone-legend'));
    TONES.forEach(([k], i) => host.append(el('button', { type: 'button', 'aria-pressed': String(state.sentiment === k), onclick: () => toggle('sentiment', k) },
      el('i', { class: 'mx-swatch', style: `background:${colours[i]}` }), `${k} ${values[i]}${total ? ` (${Math.round((values[i] / total) * 100)}%)` : ''}`)));
    if (data.sentiment.average != null) host.append(el('span', { class: 'small muted', text: `Average tone ${data.sentiment.average > 0 ? '+' : ''}${data.sentiment.average}` }));
  }

  function renderScatter() {
    const groupsBy = {};
    for (const p of data.scatter) (groupsBy[p.platform] = groupsBy[p.platform] || []).push(p);
    makeChart('ch-scatter', {
      type: 'bubble',
      data: {
        datasets: Object.entries(groupsBy).map(([platform, pts]) => ({
          label: platformName(platform), backgroundColor: platformColor(platform) + 'bb', borderColor: css('--surface'), borderWidth: 1,
          data: pts.map((p) => ({ x: p.length, y: p.score, r: p.views ? Math.min(14, 3 + Math.sqrt(p.views) / 6) : 4, id: p.id, views: p.views })),
        })),
      },
      options: {
        scales: { x: { beginAtZero: true, title: { display: true, text: 'characters' } }, y: { beginAtZero: true, title: { display: true, text: 'score (1 = usual)' } } },
        plugins: { legend: { display: true, position: 'bottom', labels: { color: css('--muted'), boxWidth: 12 } }, tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${c.raw.x} chars, score ${c.raw.y}${c.raw.views ? `, ${short(c.raw.views)} views` : ''}` } } },
        onClick: (_e, els) => { if (els.length) { const raw = charts['ch-scatter'].data.datasets[els[0].datasetIndex].data[els[0].index]; openDrawer({ post: raw.id }); } },
      },
    });
  }

  // --- Best times ----------------------------------------------------------------------

  function renderTimes() {
    const { cells, top } = data.times;
    const map = new Map(cells.map((c) => [`${c.weekday}-${c.hour}`, c]));
    const best = Math.max(0.0001, ...cells.map((c) => c.score || 0));
    const slots = clear($('#top-slots'));
    if (!top.length) slots.append(el('span', { class: 'small muted', text: `Not enough posts yet to name a best time: a slot needs at least ${data.times.min_posts} read posts.` }));
    top.forEach((c, i) => slots.append(el('button', { type: 'button', class: 'mx-slot', onclick: () => { state.weekday = String(c.weekday); state.hour = String(c.hour); refresh(); } },
      `#${i + 1} `, el('b', { text: `${WEEKDAYS[c.weekday]} ${hourName(c.hour)}` }), ` · ${c.score}× usual · ${c.posts} posts`)));
    const grid = clear($('#heat'));
    grid.append(el('span'));
    for (let h = 0; h < 24; h += 1) grid.append(el('span', { class: 'hh', text: h % 3 === 0 ? hourName(h).replace(' ', '').toLowerCase() : '' }));
    const tip = $('#tip');
    for (let w = 0; w < 7; w += 1) {
      grid.append(el('span', { class: 'hl', text: WEEKDAYS[w] }));
      for (let h = 0; h < 24; h += 1) {
        const c = map.get(`${w}-${h}`);
        const label = c ? `${WEEKDAYS[w]} ${hourName(h)}: ${c.posts} post${c.posts === 1 ? '' : 's'}${c.score != null ? `, ${c.score}× usual` : ', not read yet'}${c.thin ? ' (too few to trust)' : ''}` : `${WEEKDAYS[w]} ${hourName(h)}: no posts`;
        const cell = el('button', { type: 'button', class: `hc${c ? ' has' : ''}${c && c.thin ? ' thin' : ''}`, 'aria-label': label, 'aria-pressed': String(state.weekday === String(w) && state.hour === String(h)),
          onclick: () => { if (c) { state.weekday = String(w); state.hour = String(h); refresh(); } } });
        if (c && c.score != null) cell.style.background = `color-mix(in srgb, ${css('--s1')} ${Math.round(18 + (c.score / best) * 82)}%, ${css('--surface')})`;
        else if (c) cell.style.background = css('--border');
        cell.addEventListener('mouseenter', () => { tip.textContent = label; tip.hidden = false; const r = cell.getBoundingClientRect(); tip.style.left = `${Math.min(window.innerWidth - 260, r.left)}px`; tip.style.top = `${r.bottom + 6}px`; });
        cell.addEventListener('mouseleave', () => { tip.hidden = true; });
        grid.append(cell);
      }
    }
  }

  // --- Words ---------------------------------------------------------------------------

  const toneClass = (s) => (s >= 0.05 ? 'tone-pos' : s <= -0.05 ? 'tone-neg' : 'tone-neu');
  function renderWords() {
    legend($('#word-legend'), [], () => {});
    const lg = $('#word-legend');
    lg.append(el('span', { class: 'tone-pos', text: '● positive' }), el('span', { class: 'tone-neu', text: '● neutral' }), el('span', { class: 'tone-neg', text: '● negative' }));
    const host = clear($('#cloud'));
    const words = data.words;
    if (!words.length) host.append(el('span', { class: 'small muted', text: 'Not enough scored posts yet. Words appear once posts have been read and share words.' }));
    const counts = words.map((w) => w.count);
    const lo = Math.min(...counts); const hi = Math.max(...counts);
    for (const w of words) {
      const size = 0.85 + 1.7 * ((w.count - lo) / (hi - lo || 1));
      host.append(el('button', { type: 'button', class: toneClass(w.sentiment), style: `font-size:${size.toFixed(2)}rem`, title: `${w.count} posts · tone ${w.sentiment}`, 'aria-pressed': String(state.word === w.word), onclick: () => toggle('word', w.word) }, w.word));
    }
    const tags = clear($('#tags'));
    if (!data.hashtags.length) tags.append(el('span', { class: 'small muted', text: 'No hashtags in the top posts.' }));
    for (const t of data.hashtags) tags.append(el('button', { type: 'button', class: 'mx-chip', 'aria-pressed': String(state.word === t.tag), onclick: () => toggle('word', t.tag) }, `${t.tag} · ${t.count}`));
  }

  // --- What works ----------------------------------------------------------------------

  function renderWorks() {
    const features = Object.keys(data.works);
    if (!features.includes(feature)) feature = features[0];
    const tabs = clear($('#c-feature'));
    for (const f of features) tabs.append(el('button', { type: 'button', 'aria-pressed': String(f === feature), onclick: () => { feature = f; renderWorks(); } }, data.feature_titles[f] || f));
    if (!feature) {
      if (charts['ch-works']) { charts['ch-works'].destroy(); delete charts['ch-works']; }
      return;
    }
    const groups = data.works[feature];
    const good = css('--s1'); const bad = css('--s2');
    makeChart('ch-works', {
      type: 'bar',
      data: {
        labels: groups.map((g) => `${feature === 'emotion' ? emotionName(g.label) : g.label.replace(/_/g, ' ')} (${g.n})`),
        datasets: [{ data: groups.map((g) => Math.round((g.lift - 1) * 100)), backgroundColor: groups.map((g) => (g.lift >= 1 ? good : bad) + (g.thin ? '55' : '')), borderRadius: 4 }],
      },
      options: {
        indexAxis: 'y',
        scales: { x: { title: { display: true, text: '% better (right) or worse (left) than your average' } }, y: { grid: { display: false } } },
        plugins: { tooltip: { callbacks: { label: (c) => { const g = groups[c.dataIndex]; return `${g.lift}× your average over ${g.n} post${g.n === 1 ? '' : 's'}${g.thin ? ' — too few to trust' : ''}`; } } } },
        onClick: (_e, els) => {
          if (!els.length) return;
          const g = groups[els[0].index];
          if (g.feature === 'format') { const hit = data.options.formats.find(([, name]) => name === g.label); if (hit) toggle('format', hit[0]); }
          else if (g.feature === 'author_field') { state.field = g.label; refresh(); }
          else if (g.feature === 'sentiment') toggle('sentiment', g.label);
          else if (g.feature === 'emotion') toggle('emotion', g.label);
        },
      },
    });
  }

  // --- Post types --------------------------------------------------------------------------

  const KIND_SLOT = { quote: 1, quote_photo: 1, quote_image: 7, custom_text: 3, text_photo: 3, image: 5, custom_card: 5, news_link: 4, thread: 2, video: 8 };
  const kindColour = (key) => (KIND_SLOT[key] ? css(`--s${KIND_SLOT[key]}`) : css('--muted'));
  const formatLabel = (key) => {
    const hit = data && data.options.formats.find(([k]) => k === key);
    return hit ? hit[1] : key;
  };

  function renderFormats() {
    const rows = data.formats;
    makeChart('ch-formats', {
      type: 'bar',
      data: { labels: rows.map((r) => `${r.label} (${r.posts})`), datasets: [{ data: rows.map((r) => r.score), backgroundColor: rows.map((r) => kindColour(r.key) + (r.read < 3 ? '66' : '')), borderRadius: 4 }] },
      options: {
        indexAxis: 'y',
        scales: { x: { beginAtZero: true, title: { display: true, text: 'average score (1 = usual)' } }, y: { grid: { display: false } } },
        plugins: { tooltip: { callbacks: { label: (c) => { const r = rows[c.dataIndex]; return `${r.score == null ? 'not read yet' : `score ${r.score}`} · ${num(r.per_post)} interactions per post · ${r.read} of ${r.posts} read${r.read < 3 ? ' (too few to trust)' : ''}`; } } } },
        onClick: (_e, els) => { if (els.length) toggle('format', rows[els[0].index].key); },
      },
    });
  }

  // --- Emotions ---------------------------------------------------------------------------

  const EMOTION_SLOT = { joy: 4, trust: 1, anticipation: 3, surprise: 5, sadness: 7, fear: 2, anger: 8, disgust: 6 };
  const emotionColour = (key) => (EMOTION_SLOT[key] ? css(`--s${EMOTION_SLOT[key]}`) : css('--muted'));
  const emotionName = (key) => (data && data.emotion_names && data.emotion_names[key]) || key;

  const openEmotions = new Set();

  function renderEmotionExamples() {
    const host = clear($('#emotion-examples'));
    $('#ex-controls').hidden = !data.emotions_available;
    if (!data.emotions_available) return;
    for (const row of data.emotions) {
      const details = el('details', { class: 'mx-ex' });
      details.open = openEmotions.has(row.key);
      details.addEventListener('toggle', () => { if (details.open) openEmotions.add(row.key); else openEmotions.delete(row.key); });
      details.append(el('summary', {}, el('i', { class: 'mx-dot', style: `background:${emotionColour(row.key)}` }), ` ${row.label} \u00b7 ${row.posts} post${row.posts === 1 ? '' : 's'}`));
      for (const ex of data.emotion_examples[row.key] || []) {
        details.append(el('div', { class: 'mx-ex-item' },
          el('div', { class: 'mx-ex-text', text: ex.text || '(no text)' }),
          el('div', { class: 'small muted', text: ex.words.length ? `because of: ${ex.words.join(', ')}` : (row.key === 'neutral' ? 'no emotion words found' : '') }),
          el('div', { class: 'small muted', text: `${platformName(ex.platform)} \u00b7 ${ex.posted} \u00b7 ${ex.interactions == null ? 'not read yet' : `${num(ex.interactions)} interaction${ex.interactions === 1 ? '' : 's'}`}` })));
      }
      details.append(el('button', { type: 'button', class: 'btn btn-sm', onclick: () => { state.emotion = row.key; refresh(); openDrawer({ emotion: row.key }, 'interactions'); } }, `See all ${row.posts} post${row.posts === 1 ? '' : 's'}`));
      host.append(details);
    }
  }

  function renderEmotions() {
    const rows = data.emotions;
    renderEmotionExamples();
    if (!data.emotions_available) {
      if (charts['ch-emotions']) { charts['ch-emotions'].destroy(); delete charts['ch-emotions']; }
      $('#emotion-note').textContent = 'The emotional read is switched off: its word-list file could not be read. Tone and everything else are unaffected.';
      return;
    }
    makeChart('ch-emotions', {
      type: 'bar',
      data: { labels: rows.map((r) => `${r.label} (${r.posts})`), datasets: [{ data: rows.map((r) => r.score), backgroundColor: rows.map((r) => emotionColour(r.key) + (r.read < 3 ? '66' : '')), borderRadius: 4 }] },
      options: {
        indexAxis: 'y',
        scales: { x: { beginAtZero: true, title: { display: true, text: 'average score (1 = usual)' } }, y: { grid: { display: false } } },
        plugins: { tooltip: { callbacks: { label: (c) => { const r = rows[c.dataIndex]; return `${r.score == null ? 'not read yet' : `score ${r.score}`} · ${num(r.per_post)} interactions per post · ${r.read} of ${r.posts} read${r.read < 3 ? ' (too few to trust)' : ''}`; } } } },
        onClick: (_e, els) => {
          if (!els.length) return;
          const key = rows[els[0].index].key;
          const turningOn = state.emotion !== key;
          toggle('emotion', key);
          if (turningOn) openDrawer({ emotion: key }, 'interactions');
        },
      },
    });
  }

  // --- Leaderboards -----------------------------------------------------------------------

  function boardRow(entry, index, max, kindBoard) {
    const active = kindBoard === 'hashtags' ? state.word === entry.label.toLowerCase() : state.topic === entry.label.toLowerCase();
    const width = entry.score != null && max ? Math.max(3, (entry.score / max) * 100) : 0;
    const dots = entry.platforms.map((p) => el('i', { class: 'mx-dot', title: platformName(p), style: `background:${platformColor(p)}` }));
    const bar = el('span', { class: 'bar' }, el('i', { style: `width:${width}%` }));
    const numbers = [`score ${entry.score == null ? '—' : entry.score}`, entry.lift == null ? null : `${entry.lift}× avg`, `${entry.posts} post${entry.posts === 1 ? '' : 's'}`, `${num(entry.per_post)} per post`].filter(Boolean).join(' · ');
    return el('div', { class: 'mx-row' },
      el('span', { class: 'rank', text: index == null ? '' : String(index + 1) }),
      el('button', { type: 'button', class: 'name', 'aria-pressed': String(active), title: 'Filter everything to this', onclick: () => toggle(kindBoard === 'hashtags' ? 'word' : 'topic', entry.label.toLowerCase()) }, entry.label),
      bar,
      el('span', { class: 'nums' }, numbers, ' ', dots, ' ',
        entry.best_id ? el('button', { type: 'button', class: 'btn btn-ghost btn-sm', onclick: () => openDrawer({ post: entry.best_id }) }, 'Best post') : null));
  }

  function renderBoard() {
    for (const b of $$('#c-board button')) b.setAttribute('aria-pressed', String(b.dataset.board === board));
    const lb = data.leaderboards;
    const set = lb[board];
    const host = clear($('#board'));
    const thin = $('#board-thin');
    $('#board-note').textContent = board === 'hashtags'
      ? 'Hashtags in the text each platform received (including ones the app added), ranked by how their posts did against what is usual on their platform. Score 1 is usual; “× avg” compares with all your posts here.'
      : 'Threads takes one topic tag per post instead of hashtags, so it has its own board. Ranked the same way, over Threads posts only.';
    if (board === 'topics' && !lb.threads_selected) {
      host.append(el('p', { class: 'muted', text: 'Threads is filtered out. Select Threads in the platform chips to see its topics.' }));
      thin.hidden = true;
      return;
    }
    if (!set.ranked.length) host.append(el('p', { class: 'muted', text: set.thin.length ? 'No tag has been used often enough to rank yet (it needs at least three posts).' : (board === 'hashtags' ? 'No hashtags in these posts.' : 'No Threads post in this view used a topic tag.') }));
    const max = Math.max(0, ...set.ranked.map((r) => r.score || 0));
    set.ranked.forEach((entry, i) => host.append(boardRow(entry, i, max, board)));
    thin.hidden = !set.thin.length;
    if (set.thin.length) {
      $('#board-thin-title').textContent = `Too few posts to rank (${set.thin.length})`;
      const body = clear($('#board-thin-body'));
      set.thin.forEach((entry) => body.append(boardRow(entry, null, max, board)));
    }
  }

  // --- Drawer ----------------------------------------------------------------------------

  let drawerExtra = {};
  let drawerOpener = null;

  function describe(extra) {
    const s = { ...state, ...extra };
    const bits = [];
    if (s.post) bits.push(`post #${s.post}`);
    if (s.day) bits.push(dateName(s.day));
    if (s.start && s.end && extra.start) bits.push(`${dateName(s.start)} – ${dateName(s.end)}`);
    if (s.weekday !== '' && s.hour !== '') bits.push(`${WEEKDAYS[Number(s.weekday)]} ${hourName(Number(s.hour))}`);
    if (s.sentiment) bits.push(`${s.sentiment} tone`);
    if (s.format) bits.push(`${formatLabel(s.format)}`);
    if (s.topic) bits.push(`topic ${s.topic}`);
    if (s.emotion) bits.push(emotionName(s.emotion));
    if (s.word) bits.push(`“${s.word}”`);
    return bits.length ? bits.join(' · ') : 'All posts in this view';
  }

  async function openDrawer(extra, sort = 'score') {
    drawerExtra = extra;
    $('#drawer-sort').value = sort;
    drawerOpener = document.activeElement;
    const drawer = $('#drawer');
    drawer.hidden = false;
    $('#drawer-title').textContent = 'Posts';
    $('#drawer-sub').textContent = describe(extra);
    const body = clear($('#drawer-body'));
    body.append(el('p', { class: 'muted', text: 'Loading…' }));
    $('#drawer-close').focus();
    await loadDrawer();
  }

  async function loadDrawer() {
    const q = query(drawerExtra);
    q.set('sort', $('#drawer-sort').value);
    $('#drawer-csv').href = `/api/metrics/posts.csv?${query(drawerExtra)}`;
    const body = clear($('#drawer-body'));
    try {
      const response = await fetch(`/api/metrics/posts?${q}`, { headers: { Accept: 'application/json' } });
      if (!response.ok) throw new Error(`The server answered ${response.status}`);
      const { posts } = await response.json();
      $('#drawer-title').textContent = `${posts.length} post${posts.length === 1 ? '' : 's'}`;
      if (!posts.length) body.append(el('p', { class: 'muted', text: 'No posts match.' }));
      for (const p of posts) body.append(postCard(p));
    } catch (err) {
      body.append(el('div', { class: 'alert alert-error', text: `Could not load posts: ${err.message}` }));
    }
  }

  function postCard(p) {
    const safe = /^https?:\/\//.test(p.permalink || '');
    const nums = [['Views', p.views], ['Reach', p.reach], ['Likes', p.likes], ['Reposts', p.reposts], ['Replies', p.replies], ['Quotes', p.quotes], ['Saves', p.saves]];
    return el('article', { class: 'mx-post' },
      el('div', { class: 'mx-post-meta' },
        el('span', {}, el('i', { class: 'mx-dot', style: `background:${platformColor(p.platform)}` }), ' ', platformName(p.platform)),
        el('span', { text: p.posted }),
        el('span', { class: `kind-badge kind-${p.format.key}`, text: p.format.label }),
        p.emotion && p.emotion.key !== 'neutral' ? el('span', { class: 'mx-badge', title: 'The main feeling in the words', text: p.emotion.label }) : null,
        p.read ? el('span', { class: 'mx-badge', text: `${p.score == null ? '' : `${p.score}× usual · `}${p.tone}` }) : el('span', { class: 'mx-badge', text: 'not read yet' }),
        safe ? el('a', { href: p.permalink, target: '_blank', rel: 'noopener noreferrer', text: 'Open' }) : null),
      data.emotions_available && p.emotion ? el('div', { class: 'small muted', text: p.emotion.key === 'neutral' ? 'No clear emotion: no emotion words found.' : `Reads as ${p.emotion.label}${p.emotion_words.length ? ` because of: ${p.emotion_words.join(', ')}` : ''}${p.also_feels.length ? `; also ${p.also_feels.map(emotionName).join(', ')}` : ''}.` }) : null,
      p.thread_posts > 1 ? el('div', { class: 'small muted', text: `Thread of ${p.thread_posts} posts \u00b7 the numbers are the whole thread${p.first_post != null ? `; the first post alone: ${p.first_post} interactions` : ''}` }) : null,
      el('div', { class: 'mx-post-text', text: p.text || '(no text)' }),
      p.read ? el('div', { class: 'mx-post-nums' }, nums.map(([name, v]) => el('span', {}, `${name} `, el('b', { text: num(v) })))) : null,
      p.reasons.length ? el('div', {}, el('div', { class: 'small muted', text: 'Why it probably did well' }), el('ul', { class: 'mx-reasons' }, p.reasons.map((r) => el('li', { text: r })))) : null);
  }

  function closeDrawer() {
    $('#drawer').hidden = true;
    if (drawerOpener && document.contains(drawerOpener)) drawerOpener.focus();
  }

  // --- Render ----------------------------------------------------------------------------

  function render() {
    syncFilters();
    const empty = $('#mx-empty');
    empty.hidden = data.counts.posts > 0;
    empty.textContent = 'No posts match in this period. Numbers appear one day after a post goes out, once it has been read.';
    if (data.counts.posts && data.counts.unscored === data.counts.posts) {
      empty.hidden = false;
      empty.textContent = 'These posts have not been read yet, so there are no numbers to chart. Use “Refresh now” on the Results page, or wait for the next daily pass.';
    }
    renderKpis();
    renderTrend();
    renderMix();
    renderPlatforms();
    renderFollowers();
    renderTone();
    renderScatter();
    renderTimes();
    renderWords();
    renderBoard();
    renderWorks();
    renderFormats();
    renderEmotions();
  }

  function init() {
    readUrl();
    bindFilters();
    $('#drawer-close').addEventListener('click', closeDrawer);
    $('#drawer-sort').addEventListener('change', loadDrawer);
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !$('#drawer').hidden) closeDrawer(); });
    // Sticky filters sit under the pinned header, whatever its height.
    const header = $('.site-header');
    const place = () => document.documentElement.style.setProperty('--header-h', `${header ? header.offsetHeight : 104}px`);
    place();
    window.addEventListener('resize', place);
    // Colours are read from CSS, so a change of light/dark setting needs a redraw.
    window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => { if (data) render(); });
    refresh();
  }

  init();
})();
