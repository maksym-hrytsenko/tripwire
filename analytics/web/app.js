'use strict';
// The analytics page: owner auth, a menu of sections with the address in the URL hash, charts with zoom,
// events with filters, the real impact of the bot's alerts, the alert history and the criteria.

(function () {
  const { TimeScale, CandleChart, priceText } = window.TripwireChart;
  const DAY = 86400;
  const tg = window.Telegram && window.Telegram.WebApp;
  const $ = (id) => document.getElementById(id);
  const state = { meta: null, events: [], impact: {}, impactDays: '30', criteria: null, charts: {}, scales: {},
    labels: {}, group: 'crypto', tableLimit: 100, sort: 'onset', built: false };
  const filters = { asset: '', dir: '', reaction: '', outcome: '', cat: '', news: '', bot: '', min: 3 };

  // --- auth ----------------------------------------------------------------------------------------------------

  function linkToken() {
    const match = location.hash.match(/[#&]k=([^&]+)/);
    let token = match ? decodeURIComponent(match[1]) : null;
    if (token) {
      localStorage.setItem('tripwire.k', token);
      const rest = location.hash.replace(/[#&]k=[^&]+/, '').replace(/^#?&?/, '');
      history.replaceState(null, '', location.pathname + location.search + '#' + (rest || 'overview')); // token out of the bar
    } else {
      token = localStorage.getItem('tripwire.k');
    }
    if (token && Number(token.split('.')[2] || 0) * 1000 < Date.now()) { localStorage.removeItem('tripwire.k'); return null; }
    return token;
  }

  const TOKEN = tg && tg.initData ? null : linkToken();
  const AUTH = tg && tg.initData ? 'tma ' + tg.initData : (TOKEN ? 'Bearer ' + TOKEN : '');

  async function api(path) {
    const response = await fetch('api/' + path, { headers: { Authorization: AUTH }, cache: 'no-store' });
    if (response.status === 401 || response.status === 429) { showGate(); throw new Error('owner only'); }
    if (!response.ok) throw new Error('HTTP ' + response.status);
    return response.json();
  }

  function showGate() { $('gate').hidden = false; $('main').hidden = true; $('tabs').hidden = true; }

  // --- helpers -------------------------------------------------------------------------------------------------

  function applyTheme() { if (tg && tg.colorScheme) document.documentElement.dataset.theme = tg.colorScheme; }
  let colorCache = null;
  function colors() {
    if (colorCache) return colorCache;
    const css = getComputedStyle(document.documentElement);
    const v = (n) => css.getPropertyValue(n).trim();
    colorCache = { surface: v('--surface'), text: v('--text'), text2: v('--text-2'), muted: v('--muted'),
      grid: v('--grid'), up: v('--up'), down: v('--down'), news: v('--news'), volume: v('--volume'),
      crosshair: v('--crosshair'), warn: v('--warn') };
    return colorCache;
  }

  const fmtFull = new Intl.DateTimeFormat('uk-UA', { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric',
    hour: '2-digit', minute: '2-digit' });
  const fmtShort = new Intl.DateTimeFormat('uk-UA', { day: '2-digit', month: '2-digit', year: '2-digit',
    hour: '2-digit', minute: '2-digit' });
  const fmtUtc = new Intl.DateTimeFormat('uk-UA', { hour: '2-digit', minute: '2-digit', timeZone: 'UTC' });
  const fmtMonth = new Intl.DateTimeFormat('uk-UA', { month: 'short', year: '2-digit' });
  const pct = (v, d = 1) => (v > 0 ? '+' : v < 0 ? '−' : '') + Math.abs(v).toFixed(d) + '%';
  const share = (a, b) => (b ? Math.round((a / b) * 100) + ' %' : '—');
  const hours = (s) => (s < 3600 ? Math.round(s / 60) + ' хв' : s < 2 * DAY ? (s / 3600).toFixed(1).replace('.0', '') + ' год'
    : (s / DAY).toFixed(1).replace('.0', '') + ' дн.');
  const REACTION = { instant: 'миттєвий', drift: 'дрейф за дні' };
  const OUTCOME = { held: 'утримався', reverted: 'відкотився', full: 'повернувся до рівня до руху' };
  const VERDICT = { affected: '✅ рух за добу', drift: '〰️ лише за дні', not: '➖ без руху', pending: '⏳ міряється',
    no_data: 'немає цін' };
  const CONF = { strong: 'сильний збіг', weak: 'слабкий збіг', manual: 'перевірено вручну' };
  const WINDOWS = ['15m', '1h', '4h', '24h', '3d', '7d'];
  const WINDOW_NAMES = { '15m': '15 хв', '1h': '1 год', '4h': '4 год', '24h': '24 год', '3d': '3 дні', '7d': '7 днів' };
  const RES_NAMES = { 60: '1 хв', 300: '5 хв', 900: '15 хв', 3600: '1 год', 14400: '4 год', 86400: '1 день', 604800: '1 тиждень' };

  function label(cat) {
    if (!cat) return 'без явної новини';
    const text = state.labels[cat] || cat.replace(/^other:/, '');
    return text.charAt(0).toUpperCase() + text.slice(1);
  }
  const hasNews = (e) => e.conf !== 'none' && !!e.cat;

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === 'class') node.className = v;
      else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v);
    }
    for (const c of children) if (c !== null && c !== undefined && c !== false) node.append(c instanceof Node ? c : String(c));
    return node;
  }
  function link(url, text) {
    if (!url) return el('span', {}, text);
    return el('a', { href: url, target: '_blank', rel: 'noopener noreferrer', onclick: (ev) => {
      ev.preventDefault(); ev.stopPropagation();
      if (tg && tg.openLink) tg.openLink(url); else window.open(url, '_blank', 'noopener,noreferrer');
    } }, text);
  }
  const tile = (value, text, cls) => el('div', { class: 'tile ' + (cls || '') }, el('div', { class: 'tile-v' }, value), el('div', { class: 'muted' }, text));
  const groupOf = (rows) => (rows.some((r) => r.asset === 'NVDA') && !rows.some((r) => r.asset === 'BTC' || r.asset === 'ETH') ? 'nvda' : 'crypto');

  // --- tooltip -------------------------------------------------------------------------------------------------

  const tooltip = {
    node: $('tooltip'),
    place(canvas, p) {
      const r = canvas.getBoundingClientRect();
      const n = this.node;
      n.hidden = false;
      n.style.left = Math.max(8, Math.min(r.left + p.x + 14, window.innerWidth - n.offsetWidth - 8)) + 'px';
      n.style.top = Math.min(r.top + p.y + 14, window.innerHeight - n.offsetHeight - 8) + 'px';
    },
    showCandle(asset, c, res, canvas, p) {
      this.node.replaceChildren(
        el('div', { class: 'tt-title' }, asset + ' · ' + fmtShort.format(new Date(c[0] * 1000)) + ' · ' + (RES_NAMES[res] || '')),
        el('div', {}, el('b', {}, priceText(c[4])), ' · ', el('b', {}, pct(((c[4] - c[1]) / c[1]) * 100, 2))),
        el('div', { class: 'muted' }, 'макс. ' + priceText(c[2]) + ' · мін. ' + priceText(c[3])));
      this.place(canvas, p);
    },
    showMarkers(items, canvas, p) {
      const rows = items.slice(0, 4).map((m) => el('div', { class: 'tt-row' },
        el('b', {}, (m.dir === 'up' ? '▲ ' : '▼ ') + pct(m.pct)), ' ' + (REACTION[m.reaction] || '') + ' · ' + label(m.cat)));
      const head = items.length > 1 ? items.length + ' подій поруч — клік наближає' : fmtShort.format(new Date(items[0].t * 1000)) + ' — клік: деталі';
      this.node.replaceChildren(el('div', { class: 'tt-title' }, head), ...rows);
      this.place(canvas, p);
    },
    showAlert(a, canvas, p) {
      this.node.replaceChildren(el('div', { class: 'tt-title' }, '🔔 ' + fmtShort.format(new Date(a.t * 1000)) + ' · ' + (VERDICT[a.verdict] || '')),
        el('div', {}, a.title), el('div', { class: 'muted' }, a.summary));
      this.place(canvas, p);
    },
    hide() { this.node.hidden = true; },
  };

  // --- router --------------------------------------------------------------------------------------------------

  const SECTIONS = ['overview', 'charts', 'events', 'impact', 'alerts', 'criteria'];
  function route() {
    const name = (location.hash.replace(/^#/, '') || 'overview').split(/[?&]/)[0];  // Telegram appends its own &…
    const section = SECTIONS.includes(name) ? name : 'overview';
    for (const s of SECTIONS) $('page-' + s).hidden = s !== section;
    document.querySelectorAll('#tabs a').forEach((a) => {
      a.classList.toggle('on', a.dataset.section === section);
      if (a.dataset.section === section) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
    });
    tooltip.hide();
    if (section === 'charts') showCharts();
    if (section === 'events') renderEvents();
    if (section === 'impact') loadImpact(state.impactDays);
    if (section === 'alerts') renderAlerts();
    if (section === 'criteria') renderCriteria();
    if (section === 'overview') renderOverview();
  }
  const go = (section) => { if (location.hash !== '#' + section) location.hash = section; else route(); };

  // --- data ----------------------------------------------------------------------------------------------------

  async function impactData(days) {
    if (!state.impact[days]) state.impact[days] = await api('impact?days=' + days);
    return state.impact[days];
  }
  function alertsFrom(rows) {
    const items = new Map();
    for (const r of rows) {
      const a = items.get(r.item_id) || { id: r.item_id, title: r.title, url: r.url, label: r.label || r.event_type,
        t: Math.floor(Date.parse(r.sent_at) / 1000), rows: [] };
      a.rows.push(r);
      items.set(r.item_id, a);
    }
    for (const a of items.values()) {
      const vs = new Set(a.rows.map((r) => r.verdict));
      a.verdict = ['affected', 'drift', 'pending', 'not'].find((v) => vs.has(v)) || 'no_data';
      a.summary = a.rows.map((r) => r.asset + ' ' + (r.changes['24h'] !== undefined ? pct(r.changes['24h']) + ' за добу' : '…')).join(' · ');
    }
    return [...items.values()].sort((x, y) => y.t - x.t);
  }

  // --- overview ------------------------------------------------------------------------------------------------

  async function renderOverview() {
    const since = Date.now() / 1000 - 30 * DAY;
    const recent = state.events.filter((e) => e.onset >= since);
    const missed = recent.filter((e) => e.reaction === 'instant' && !e.push).length;
    let im = { summary: { alerts: 0, affected: 0, drift: 0, not: 0, pending: 0 }, rows: [] };
    try { im = await impactData('30'); } catch (err) { /* the bot's database may be empty */ }
    const s = im.summary;
    $('ov-tiles').replaceChildren(
      tile(String(recent.length), 'значущих рухів за 30 днів'),
      tile(String(s.alerts), 'термінових сповіщень за 30 днів'),
      tile(s.alerts ? s.affected + ' з ' + s.alerts : '—', 'сповіщень із рухом на поріг за добу', s.affected ? 'ok' : ''),
      tile(String(missed), 'миттєвих рухів, які бот пропустив', missed ? 'warn' : ''));
    const moves = state.events.slice().sort((a, b) => b.onset - a.onset).slice(0, 5);
    $('ov-moves').replaceChildren(...(moves.length ? moves.map(moveRow) : [el('li', { class: 'muted' }, 'Немає подій.')]));
    const alerts = alertsFrom(im.rows).slice(0, 5);
    $('ov-alerts').replaceChildren(...(alerts.length ? alerts.map(alertRow)
      : [el('li', { class: 'muted' }, 'За 30 днів бот не надсилав термінових про ринок (або вимір іще не почався).')]));
  }
  function moveRow(e) {
    return el('li', { tabindex: '0', onclick: () => openDetail(e.id), onkeydown: (ev) => { if (ev.key === 'Enter') openDetail(e.id); } },
      el('span', { class: 'when' }, fmtShort.format(new Date(e.onset * 1000))),
      el('b', { class: e.dir }, (e.dir === 'up' ? '▲ ' : '▼ ') + pct(e.pct)),
      el('span', {}, e.assets.join('+') + ' · ' + REACTION[e.reaction]),
      el('span', { class: 'muted' }, hasNews(e) ? label(e.cat) : 'без явної новини'));
  }
  function alertRow(a) {
    return el('li', { tabindex: '0', onclick: () => openAlert(a), onkeydown: (ev) => { if (ev.key === 'Enter') openAlert(a); } },
      el('span', { class: 'when' }, fmtShort.format(new Date(a.t * 1000))),
      el('span', { class: 'verdict ' + a.verdict }, VERDICT[a.verdict]),
      el('span', { class: 'title' }, a.title));
  }

  // --- charts --------------------------------------------------------------------------------------------------

  function spansOf(asset) {
    const out = {};
    for (const [res, span] of Object.entries(state.meta.assets[asset] || {})) out[Number(res)] = span;
    return out;
  }
  async function loadCandles(asset, from, to, px, span, res) {
    return api(`candles?asset=${asset}&from=${from}&to=${to}&px=${px}&span=${span}` + (res ? '&res=' + res : ''));
  }
  function buildCharts() {
    if (state.built) return;
    state.built = true;
    const now = Math.floor(Date.now() / 1000);
    const lowest = (assets) => Math.min(...assets.flatMap((a) => Object.values(spansOf(a)).map((s) => s[0])), now - 365 * DAY);
    state.scales.crypto = new TimeScale(lowest(['BTC', 'ETH']), now);
    state.scales.nvda = new TimeScale(lowest(['NVDA']), now);
    for (const scale of Object.values(state.scales)) {
      scale.set(now - 91 * DAY, now + 3 * DAY);
      scale.on((kind) => { if (kind === 'range') syncDates(); });
    }
    const make = (asset, scale, showTime) => new CandleChart($('chart-' + asset), {
      asset, scale, showTime, spans: spansOf(asset), load: loadCandles, tooltip, colors,
      onMarker: (m) => openDetail(m.id), onAlert: (a) => openAlert(a),
      onRes: (res, forced) => { $('res-' + asset).textContent = 'свічки ' + (RES_NAMES[res] || res + ' с') + (forced ? '' : ' (авто)'); },
    });
    state.charts.BTC = make('BTC', state.scales.crypto, false);
    state.charts.ETH = make('ETH', state.scales.crypto, true);
    state.charts.NVDA = make('NVDA', state.scales.nvda, true);
    const fifteen = spansOf('NVDA')[900];
    $('nvda-hint').textContent = 'годинні свічки з торгами до й після біржі' + (fifteen ? '; 15-хвилинні — від '
      + new Date(fifteen[0] * 1000).toLocaleDateString('uk-UA') : '');
    updateMarkers();
    loadAlertsOnCharts();
  }
  async function loadAlertsOnCharts() {
    try {
      const all = alertsFrom((await impactData('all')).rows);
      for (const [asset, chart] of Object.entries(state.charts)) chart.setAlerts(all.filter((a) => a.rows.some((r) => r.asset === asset)));
    } catch (err) { /* no alerts yet */ }
  }
  function updateMarkers() {
    for (const [asset, chart] of Object.entries(state.charts)) {
      const markers = [];
      for (const e of state.events) {
        const m = e.moves[asset];
        if (!m) continue;
        markers.push({ id: e.id, t: m.onset, dir: e.dir, size: Math.abs(m.pct), pct: m.pct, reaction: m.reaction || e.reaction,
          news: hasNews(e), push: e.push, cat: e.cat });
      }
      chart.setMarkers(markers);
    }
  }
  const currentScale = () => state.scales[state.group];
  function setGroup(group) {
    state.group = group;
    $('block-crypto').hidden = group !== 'crypto';
    $('block-nvda').hidden = group !== 'nvda';
    document.querySelectorAll('#page-charts .seg [data-group]').forEach((b) => b.classList.toggle('on', b.dataset.group === group));
    for (const c of Object.values(state.charts)) { c.resize(); c.draw(); c.scheduleLoad(); }
    syncDates();
  }
  function showCharts() {
    buildCharts();
    setGroup(state.group);
    requestAnimationFrame(() => { for (const c of Object.values(state.charts)) { c.resize(); c.draw(); c.scheduleLoad(); } });
  }
  function syncDates() {
    const s = currentScale();
    if (!s) return;
    const iso = (t) => new Date(t * 1000).toISOString().slice(0, 10);
    $('range-from').value = iso(s.from);
    $('range-to').value = iso(Math.min(s.to, s.max));
  }
  function bindCharts() {
    document.querySelectorAll('#page-charts .seg [data-group]').forEach((b) => b.addEventListener('click', () => setGroup(b.dataset.group)));
    document.querySelectorAll('#page-charts .seg [data-days]').forEach((b) => b.addEventListener('click', () => {
      const days = Number(b.dataset.days);
      const s = currentScale();
      if (days === 0) s.set(s.min, s.max); else s.set(s.max - days * DAY, s.max + days * DAY * 0.03);
    }));
    $('range-form').addEventListener('submit', (ev) => {
      ev.preventDefault();
      const from = Date.parse($('range-from').value) / 1000;
      const to = Date.parse($('range-to').value) / 1000 + DAY;
      if (from && to && to > from) currentScale().set(from, to);
    });
    const zoom = (f) => { const s = currentScale(); s.zoom(f, (s.from + s.to) / 2); };
    $('zoom-in').addEventListener('click', () => zoom(0.6));
    $('zoom-out').addEventListener('click', () => zoom(1.7));
    $('zoom-reset').addEventListener('click', () => { const s = currentScale(); s.set(s.max - 91 * DAY, s.max + 3 * DAY); });
    $('res-pick').addEventListener('change', (ev) => { for (const c of Object.values(state.charts)) c.setResolution(Number(ev.target.value) || null); });
  }
  function focusOn(t, group, hoursAround) {
    state.group = group;
    go('charts');
    setTimeout(() => { setGroup(group); currentScale().set(t - hoursAround * 3600, t + hoursAround * 3600); }, 0);
  }

  // --- event and alert details ---------------------------------------------------------------------------------

  async function openDetail(id) {
    Object.values(state.charts).forEach((c) => c.select(id));
    const body = $('detail-body');
    body.replaceChildren(el('p', { class: 'muted' }, 'Завантаження…'));
    $('detail').hidden = false;
    let e;
    try { e = await api('event/' + encodeURIComponent(id)); } catch (err) { body.replaceChildren(el('p', {}, 'Не вдалося завантажити подію.')); return; }
    const when = new Date(e.onset * 1000);
    const lead = e.moves[e.lead] || Object.values(e.moves)[0] || {};
    const head = el('div', { class: 'd-head ' + e.direction },
      el('div', { class: 'd-move' }, (e.direction === 'up' ? '▲ ' : '▼ ') + pct(e.pct)),
      el('div', {}, el('b', {}, e.assets.join(' + ')), ' · ', REACTION[e.reaction] || '', ' · ', OUTCOME[e.outcome] || ''),
      el('div', { class: 'muted' }, fmtFull.format(when) + ' (UTC ' + fmtUtc.format(when) + ')'));
    const table = el('table', { class: 'd-moves' }, el('thead', {}, el('tr', {}, el('th', {}, 'Від початку'),
      ...WINDOWS.map((w) => el('th', {}, WINDOW_NAMES[w])))));
    const tbody = el('tbody');
    for (const [asset, m] of Object.entries(e.moves)) {
      const w = m.windows || {};
      tbody.append(el('tr', {}, el('td', {}, asset), ...WINDOWS.map((k) => el('td', { class: w[k] > 0 ? 'up' : w[k] < 0 ? 'down' : '' },
        w[k] === undefined ? '—' : pct(w[k])))));
    }
    table.append(tbody);
    const facts = el('p', { class: 'muted' }, 'Поріг досягнуто за ' + hours(lead.reach || e.reach || 0)
      + ' · максимум за 7 днів ' + pct(lead.extreme_7d || e.pct) + ' · увесь рух ' + pct(lead.pct || e.pct)
      + (lead.trend ? ' · частина довшого тренду' : ''));
    const found = e.confidence !== 'none' && !!e.category;
    const cause = el('section', { class: 'd-sec' }, el('h3', {}, 'Причина'),
      el('p', {}, el('b', {}, found ? label(e.category) : 'Без явної новини'), found ? ' · ' + (CONF[e.confidence] || '') : ''),
      found ? null : el('p', { class: 'muted' }, 'Поруч немає заголовка, який буває перед такими рухами частіше, ніж у випадкові моменти. Причину не вигадано.'),
      e.note ? el('p', { class: 'muted' }, e.note) : null);
    const items = (e.news || []).slice();
    if (e.cause && e.cause.title && !items.some((n) => n.title === e.cause.title)) items.unshift({ ...e.cause, category: e.category });
    const newsList = el('ul', { class: 'd-news' }, ...items.map((n) => {
      const lag = n.t ? n.t - e.onset : null;
      const lagText = lag === null ? null : (lag <= 0 ? 'за ' + hours(-lag) + ' до початку' : 'через ' + hours(lag) + ' після');
      return el('li', {}, link(n.url, n.title), el('div', { class: 'muted' },
        [n.source, n.t ? fmtShort.format(new Date(n.t * 1000)) : null, lagText, n.category ? label(n.category) : null].filter(Boolean).join(' · ')));
    }));
    const news = el('section', { class: 'd-sec' }, el('h3', {}, 'Новини перед рухом'),
      items.length ? newsList : el('p', { class: 'muted' }, 'Жодного заголовка-кандидата в джерелах.'));
    const bot = e.bot || {};
    const botSec = el('section', { class: 'd-sec' }, el('h3', {}, 'Фільтр бота'),
      bot.push && bot.headline ? el('p', {}, el('b', {}, 'Зловив би: '), '«' + bot.headline.title + '»' + (bot.headline.label || bot.headline.type ? ' (' + (bot.headline.label || bot.headline.type) + ')' : ''))
        : el('p', {}, el('b', {}, 'Пропустив'), ': жоден заголовок від ' + (e.reaction === 'instant' ? 'години' : 'доби') + ' до руху й до досягнення порогу не пройшов фільтр.'),
      'sent' in bot ? el('p', { class: 'muted' }, bot.sent ? 'Насправді бот надіслав: «' + bot.sent.title + '»' : 'Насправді бот термінового не надсилав.') : null);
    const actions = el('div', { class: 'd-actions' },
      el('button', { type: 'button', onclick: () => focusOn(e.onset, e.grp, 24) }, 'На графіку ±1 день'),
      el('button', { type: 'button', class: 'ghost', onclick: () => focusOn(e.onset, e.grp, 24 * 7) }, '±7 днів'));
    body.replaceChildren(head, table, facts, cause, news, botSec, actions);
  }

  function openAlert(a) {
    $('detail').hidden = false;
    const table = el('table', { class: 'd-moves' }, el('thead', {}, el('tr', {}, el('th', {}, 'Актив (поріг)'),
      ...['1h', '4h', '24h', '3d', '7d'].map((w) => el('th', {}, WINDOW_NAMES[w])), el('th', {}, 'Висновок'))));
    const tbody = el('tbody');
    for (const r of a.rows) {
      tbody.append(el('tr', {}, el('td', {}, r.asset + ' (' + r.threshold + ' %)'),
        ...['1h', '4h', '24h', '3d', '7d'].map((w) => el('td', {}, r.changes[w] === undefined ? '—' : pct(r.changes[w]))),
        el('td', {}, VERDICT[r.verdict] || r.verdict)));
    }
    table.append(tbody);
    const group = groupOf(a.rows);
    $('detail-body').replaceChildren(
      el('div', { class: 'd-head' }, el('div', { class: 'd-move small' }, '🔔 ' + (VERDICT[a.verdict] || '')),
        el('div', {}, link(a.url, a.title)), el('div', { class: 'muted' }, fmtFull.format(new Date(a.t * 1000)) + ' · ' + a.label)),
      table,
      el('p', { class: 'muted' }, 'Зміна від ціни в момент сповіщення. ✅ — поріг за добу, 〰️ — лише за 2–7 днів (не доказ впливу).'),
      el('div', { class: 'd-actions' }, el('button', { type: 'button', onclick: () => focusOn(a.t, group, 24) }, 'На графіку ±1 день'),
        el('button', { type: 'button', class: 'ghost', onclick: () => focusOn(a.t, group, 24 * 7) }, '±7 днів')));
  }
  function closeDetail() { $('detail').hidden = true; Object.values(state.charts).forEach((c) => c.select(null)); }

  // --- events --------------------------------------------------------------------------------------------------

  function matches(e) {
    if (filters.asset && !e.assets.includes(filters.asset)) return false;
    if (filters.dir && e.dir !== filters.dir) return false;
    if (filters.reaction && e.reaction !== filters.reaction) return false;
    if (filters.outcome && e.outcome !== filters.outcome) return false;
    if (filters.cat && e.cat !== filters.cat) return false;
    if (filters.news === 'yes' && !hasNews(e)) return false;
    if (filters.news === 'no' && hasNews(e)) return false;
    if (filters.bot === 'push' && !e.push) return false;
    if (filters.bot === 'miss' && e.push) return false;
    return Math.abs(e.pct) >= filters.min;
  }
  function renderEvents() {
    const list = state.events.filter(matches);
    const withNews = list.filter(hasNews).length;
    const caught = list.filter((e) => e.push).length;
    const instant = list.filter((e) => e.reaction === 'instant');
    $('ev-tiles').replaceChildren(tile(String(list.length), 'подій за фільтрами'),
      tile(share(instant.length, list.length), 'миттєвих (' + instant.length + ')'),
      tile(share(withNews, list.length), 'з причиною (' + withNews + ')'),
      tile(share(caught, list.length), 'зловив би бот (' + caught + ')'),
      tile(String(instant.filter((e) => !e.push).length), 'миттєвих пропусків', 'warn'));
    drawMonths(list);
    const rows = list.slice().sort((a, b) => (state.sort === 'size' ? Math.abs(b.pct) - Math.abs(a.pct) : b.onset - a.onset));
    document.querySelectorAll('#events-table th[data-sort]').forEach((th) => {
      th.textContent = th.textContent.replace(/ [↓]$/, '') + (th.dataset.sort === state.sort ? ' ↓' : '');
    });
    document.querySelector('#events-table tbody').replaceChildren(...rows.slice(0, state.tableLimit).map((e) => {
      const w = (e.moves[e.lead] || {}).windows || {};
      return el('tr', { tabindex: '0', onclick: () => openDetail(e.id), onkeydown: (ev) => { if (ev.key === 'Enter') openDetail(e.id); } },
        el('td', {}, fmtShort.format(new Date(e.onset * 1000))), el('td', {}, e.assets.join('+')),
        el('td', { class: e.dir }, (e.dir === 'up' ? '▲ ' : '▼ ') + pct(e.pct)),
        el('td', {}, (REACTION[e.reaction] || '') + ', ' + hours(e.reach || 0)),
        el('td', {}, w['24h'] === undefined ? '—' : pct(w['24h'])),
        el('td', {}, (w['7d'] === undefined ? '—' : pct(w['7d'])) + (e.outcome && e.outcome !== 'held' ? ' ↩' : '')),
        el('td', {}, hasNews(e) ? label(e.cat) : '—'), el('td', {}, e.push ? '✓' : '—'));
    }));
    $('more').hidden = rows.length <= state.tableLimit;
  }
  function drawMonths(list) {
    const canvas = $('months');
    const r = canvas.getBoundingClientRect();
    if (!r.width) return;
    const d = window.devicePixelRatio || 1;
    canvas.width = Math.round(r.width * d); canvas.height = Math.round(r.height * d);
    const ctx = canvas.getContext('2d');
    ctx.setTransform(d, 0, 0, d, 0, 0);
    ctx.clearRect(0, 0, r.width, r.height);
    const C = colors();
    const buckets = new Map();
    for (const e of list) {
      const dt = new Date(e.onset * 1000);
      const key = dt.getFullYear() * 12 + dt.getMonth();
      const b = buckets.get(key) || { key, news: 0, none: 0 };
      if (hasNews(e)) b.news += 1; else b.none += 1;
      buckets.set(key, b);
    }
    if (!buckets.size) return;
    const keys = [...buckets.keys()];
    const data = [];
    for (let k = Math.min(...keys); k <= Math.max(...keys); k++) data.push(buckets.get(k) || { key: k, news: 0, none: 0 });
    const pad = { l: 28, r: 6, t: 8, b: 20 }, w = r.width - pad.l - pad.r, h = r.height - pad.t - pad.b;
    const max = Math.max(...data.map((b) => b.news + b.none), 1);
    ctx.font = '11px system-ui, sans-serif'; ctx.textBaseline = 'middle'; ctx.textAlign = 'right';
    const step = Math.max(1, Math.ceil(max / 4));
    for (let v = 0; v <= max; v += step) {
      const y = pad.t + h - (v / max) * h;
      ctx.strokeStyle = C.grid; ctx.beginPath(); ctx.moveTo(pad.l, y + 0.5); ctx.lineTo(pad.l + w, y + 0.5); ctx.stroke();
      ctx.fillStyle = C.text2; ctx.fillText(String(v), pad.l - 5, y);
    }
    const slot = w / data.length, bw = Math.max(2, Math.min(26, slot - 2)), every = Math.ceil(56 / slot);
    ctx.textAlign = 'center'; ctx.textBaseline = 'top';
    data.forEach((b, i) => {
      const x = pad.l + i * slot + (slot - bw) / 2, base = pad.t + h;
      const hn = (b.news / max) * h, hx = (b.none / max) * h;
      ctx.fillStyle = C.news; ctx.fillRect(x, base - hn, bw, hn);
      ctx.fillStyle = C.muted; ctx.fillRect(x, base - hn - hx - (b.news && b.none ? 2 : 0), bw, hx);
      if (i % every === 0) { ctx.fillStyle = C.text2; ctx.fillText(fmtMonth.format(new Date(Math.floor(b.key / 12), b.key % 12, 1)), x + bw / 2, base + 5); }
    });
  }
  function bindEvents() {
    const map = { 'f-asset': 'asset', 'f-dir': 'dir', 'f-reaction': 'reaction', 'f-outcome': 'outcome', 'f-cat': 'cat', 'f-news': 'news', 'f-bot': 'bot' };
    for (const [id, key] of Object.entries(map)) $(id).addEventListener('change', (ev) => { filters[key] = ev.target.value; state.tableLimit = 100; renderEvents(); });
    $('f-min').addEventListener('input', (ev) => { filters.min = Number(ev.target.value); $('f-min-out').value = filters.min; renderEvents(); });
    $('f-min-out').value = filters.min;
    $('more').addEventListener('click', () => { state.tableLimit += 200; renderEvents(); });
    document.querySelectorAll('#events-table th[data-sort]').forEach((th) => th.addEventListener('click', () => { state.sort = th.dataset.sort; renderEvents(); }));
    const counts = {};
    for (const e of state.events) if (hasNews(e)) counts[e.cat] = (counts[e.cat] || 0) + 1;
    for (const [cat, n] of Object.entries(counts).sort((a, b) => b[1] - a[1])) $('f-cat').append(el('option', { value: cat }, label(cat) + ' (' + n + ')'));
  }

  // --- impact & alerts -----------------------------------------------------------------------------------------

  async function loadImpact(days) {
    state.impactDays = days;
    document.querySelectorAll('#impact-period [data-days]').forEach((b) => b.classList.toggle('on', b.dataset.days === days));
    let data;
    try { data = await impactData(days); } catch (err) { $('im-tiles').replaceChildren(el('p', {}, 'Немає даних.')); return; }
    const s = data.summary;
    const measured = s.affected + s.drift + s.not;
    $('im-tiles').replaceChildren(tile(String(s.alerts), 'термінових сповіщень'),
      tile(String(s.affected), '✅ з рухом на поріг за добу (' + share(s.affected, measured) + ' виміряних)', 'ok'),
      tile(String(s.drift), '〰️ рух лише за 2–7 днів'), tile(String(s.not), '➖ без руху'), tile(String(s.pending), '⏳ ще міряється'));
    if (!state.criteria) { try { state.criteria = await api('criteria'); } catch (err) { /* later */ } }
    const base = state.criteria && state.criteria.backtest && state.criteria.backtest.periods && state.criteria.backtest.periods['24m'];
    $('im-baseline').textContent = base ? 'Для порівняння, бектест за 21 місяць: після сповіщень фільтра ціна рухалась на поріг за добу в '
      + Math.round(base.precision['24h'] * 100) + ' % випадків, після випадкових моментів — у ' + Math.round(base.random['24h'] * 100)
      + ' %; за 7 днів — ' + Math.round(base.precision['7d'] * 100) + ' % проти ' + Math.round(base.random['7d'] * 100) + ' %.' : '';
    const types = Object.entries(s.by_type).sort((a, b) => b[1].alerts - a[1].alerts);
    document.querySelector('#im-types tbody').replaceChildren(...(types.length ? types.map(([name, t]) => el('tr', {}, el('td', {}, name),
      el('td', {}, t.alerts), el('td', {}, t.affected), el('td', {}, t.drift), el('td', {}, t.not), el('td', {}, t.pending),
      el('td', {}, t.median_move.toFixed(1) + ' %')))
      : [el('tr', {}, el('td', { colspan: '7', class: 'muted' }, 'Сповіщень за цей період немає.'))]));
  }
  async function renderAlerts() {
    let rows = [];
    try { rows = (await impactData('all')).rows; } catch (err) { /* empty */ }
    const verdict = $('al-verdict').value;
    const list = alertsFrom(rows).filter((a) => !verdict || a.verdict === verdict);
    $('al-list').replaceChildren(...(list.length ? list.map((a) => {
      const group = groupOf(a.rows);
      return el('li', { tabindex: '0', onclick: () => focusOn(a.t, group, 24), onkeydown: (ev) => { if (ev.key === 'Enter') focusOn(a.t, group, 24); } },
        el('div', { class: 'al-head' }, el('span', { class: 'when' }, fmtShort.format(new Date(a.t * 1000))),
          el('span', { class: 'verdict ' + a.verdict }, VERDICT[a.verdict]), el('span', { class: 'muted' }, a.label)),
        el('div', { class: 'title' }, link(a.url, a.title)),
        el('div', { class: 'chips' }, ...a.rows.map((r) => el('span', { class: 'chip' }, r.asset + ' (поріг ' + r.threshold + ' %): '
          + (['1h', '4h', '24h', '3d', '7d'].map((w) => (r.changes[w] === undefined ? null : WINDOW_NAMES[w] + ' ' + pct(r.changes[w])))
            .filter(Boolean).join(' · ') || 'ще немає вимірів')))));
    }) : [el('li', { class: 'muted' }, verdict ? 'Немає сповіщень із таким висновком.'
      : 'Сповіщень ще немає: бот записує вплив кожного термінового про ринок від версії 0.6.')]));
  }

  // --- criteria ------------------------------------------------------------------------------------------------

  async function renderCriteria() {
    if (!state.criteria) { try { state.criteria = await api('criteria'); } catch (err) { return; } }
    const c = state.criteria;
    const p = c.prefs || {};
    const th = p.impact_thresholds || c.thresholds || {};
    $('cr-current').replaceChildren(el('h3', {}, 'Зараз'),
      el('ul', { class: 'plain' },
        el('li', {}, el('b', {}, 'Значущий рух: '), Object.entries(th).map(([a, v]) => a + ' ' + v + ' %').join(', '),
          ' · змінити: ', el('code', {}, '/report threshold NVDA 7')),
        el('li', {}, el('b', {}, 'Фільтр термінових: '), 'поріг ' + (p.urgent_event_threshold ?? 75) + ', активи '
          + (p.urgent_assets || ['BTC', 'ETH', 'NVDA']).join(', ') + ', перевірка ШІ ' + (p.urgent_ai_verify === false ? 'вимкнена' : 'увімкнена')
          + ' · змінити: ', el('code', {}, '/urgent threshold 80')),
        el('li', {}, el('b', {}, 'Щотижневий звіт впливу: '), p.impact_weekly === false ? 'вимкнено' : 'щопонеділка о 09:00',
          ' · ', el('code', {}, '/report weekly on|off'))));
    const vol = {};
    document.querySelector('#cr-thresholds tbody').replaceChildren(...(c.threshold_table || []).map((r) => {
      vol[r.asset] = r.daily_vol;
      return el('tr', { class: Number(th[r.asset]) === r.threshold ? 'current' : '' }, el('td', {}, r.asset), el('td', {}, r.threshold + ' %'),
        el('td', {}, r.moves), el('td', {}, r.per_month), el('td', {}, r.instant), el('td', {}, r.drift), el('td', {}, r.held), el('td', {}, r.reverted));
    }));
    $('cr-vol').textContent = Object.entries(vol).map(([a, v]) => a + ' ' + v + ' %').join(', ');
    const periods = (c.backtest && c.backtest.periods) || {};
    document.querySelector('#cr-backtest tbody').replaceChildren(...Object.entries(periods).map(([name, s]) => {
      const r = s.recall;
      const cell = (h) => Math.round(s.precision[h] * 100) + ' % (' + Math.round(s.random[h] * 100) + ' %)';
      return el('tr', {}, el('td', {}, name.replace('m', ' міс.')), el('td', {}, s.pushes), el('td', {}, s.per_month),
        el('td', {}, cell('4h')), el('td', {}, cell('24h')), el('td', {}, cell('7d')),
        el('td', {}, r.crypto.instant_caught + ' з ' + r.crypto.instant + ' (' + r.crypto.instant_random + ')'),
        el('td', {}, r.nvda.instant_caught + ' з ' + r.nvda.instant + ' (' + r.nvda.instant_random + ')'));
    }));
    const byType = (c.backtest && c.backtest.by_type) || {};
    const types = c.types.filter((t) => t.urgent || byType[t.id]).sort((a, b) => ((byType[b.id] || {}).pushes || 0) - ((byType[a.id] || {}).pushes || 0));
    document.querySelector('#cr-types tbody').replaceChildren(...types.map((t) => {
      const b = byType[t.id];
      return el('tr', { class: t.urgent ? '' : 'muted' }, el('td', {}, t.label), el('td', {}, t.urgent ? 'так' : 'ні'),
        el('td', {}, b ? b.pushes : '—'), el('td', {}, b ? Math.round(b.hit_24h * 100) + ' %' : '—'),
        el('td', {}, b ? Math.round(b.random_24h * 100) + ' %' : '—'));
    }));
    document.querySelector('#cr-known tbody').replaceChildren(...(c.known || []).map((k) => el('tr', {},
      el('td', {}, k.case + ' (' + k.at.slice(0, 10) + ')'), el('td', {}, k.pct === null ? 'не знайдено' : pct(k.pct)),
      el('td', {}, (REACTION[k.reaction] || '—') + (k.outcome ? ', ' + (OUTCOME[k.outcome] || '') : '')),
      el('td', {}, (k.cause || '—') + (k.title ? ': «' + k.title.slice(0, 90) + '»' : '')))));
  }

  // --- start ---------------------------------------------------------------------------------------------------

  function status() {
    const last = state.meta.last_ok;
    const th = state.meta.thresholds || {};
    const ago = last ? Math.round((Date.now() / 1000 - last) / 60) : null;
    $('status').textContent = 'Значущий рух: ' + Object.entries(th).map(([a, v]) => a + ' ≥ ' + v + ' %').join(', ')
      + ' · ' + state.events.length + ' подій' + (ago === null ? '' : ' · дані оновлено ' + (ago < 60 ? ago + ' хв' : Math.round(ago / 60) + ' год') + ' тому');
  }
  function openFromBot() {
    const params = new URLSearchParams(location.search);
    const at = Number(params.get('at'));
    if (!at) return false;
    const group = (params.get('asset') || '').toUpperCase() === 'NVDA' ? 'nvda' : 'crypto';
    history.replaceState(null, '', location.pathname + '#charts');
    focusOn(at, group, 24);
    const near = state.events.filter((e) => e.grp === group && Math.abs(e.onset - at) <= DAY)
      .sort((a, b) => Math.abs(a.onset - at) - Math.abs(b.onset - at))[0];
    if (near) setTimeout(() => openDetail(near.id), 50);
    return true;
  }
  async function start() {
    applyTheme();
    if (tg) {
      tg.ready(); tg.expand();
      if (tg.disableVerticalSwipes) tg.disableVerticalSwipes();
      if (tg.onEvent) tg.onEvent('themeChanged', () => { applyTheme(); colorCache = null; Object.values(state.charts).forEach((c) => c.draw()); });
    }
    if (!AUTH) { showGate(); return; }
    try {
      const [meta, events] = await Promise.all([api('meta'), api('events')]);
      state.meta = meta; state.labels = meta.labels || {}; state.events = events.events;
    } catch (err) { if (err.message !== 'owner only') $('status').textContent = 'Не вдалося завантажити дані: ' + err.message; return; }
    status();
    api('criteria').then((c) => { state.criteria = c; state.meta.thresholds = c.thresholds; status(); }).catch(() => {});
    bindCharts(); bindEvents();
    document.querySelectorAll('[data-go]').forEach((b) => b.addEventListener('click', () => {
      if (b.dataset.go === 'charts') { const d = Number(b.dataset.days); focusOn(Date.now() / 1000 - (d * DAY) / 2, b.dataset.group, d * 12); return; }
      go(b.dataset.go);
    }));
    document.querySelectorAll('#impact-period [data-days]').forEach((b) => b.addEventListener('click', () => loadImpact(b.dataset.days)));
    $('al-verdict').addEventListener('change', renderAlerts);
    $('detail-close').addEventListener('click', closeDetail);
    document.addEventListener('keydown', (ev) => { if (ev.key === 'Escape') closeDetail(); });
    window.addEventListener('hashchange', route);
    window.addEventListener('resize', () => { if (!$('page-events').hidden) drawMonths(state.events.filter(matches)); });
    if (!openFromBot()) route();
    setInterval(async () => {
      try {
        const [meta, events] = await Promise.all([api('meta'), api('events')]);
        Object.assign(state.meta, meta, { thresholds: state.meta.thresholds });
        state.impact = {};
        if (events.events.length !== state.events.length) { state.events = events.events; updateMarkers(); }
        status();
      } catch (err) { /* keep the current view */ }
    }, 10 * 60 * 1000);
  }

  start();
})();
