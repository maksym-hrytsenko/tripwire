'use strict';
// The analytics page: auth (Telegram Mini App or personal link), data, filters, charts, details, summary.

(function () {
  const { TimeScale, CandleChart, priceText } = window.TripwireChart;
  const DAY = 86400;
  const tg = window.Telegram && window.Telegram.WebApp;
  const $ = (id) => document.getElementById(id);
  const state = { meta: null, events: [], filtered: [], tableLimit: 100, charts: {}, scales: {}, labels: {} };
  const filters = { asset: '', dir: '', cat: '', z: 6, news: '', bot: '' };

  // --- auth --------------------------------------------------------------------------------------------------

  function linkToken() {
    const hash = new URLSearchParams(location.hash.slice(1));
    let token = hash.get('k');
    if (token) {
      localStorage.setItem('tripwire.k', token);
      history.replaceState(null, '', location.pathname + location.search); // keep the token out of the address bar
    } else {
      token = localStorage.getItem('tripwire.k');
    }
    if (token) {
      const expires = Number(token.split('.')[2] || 0);
      if (expires * 1000 < Date.now()) { localStorage.removeItem('tripwire.k'); return null; }
    }
    return token;
  }

  function authHeader() {
    if (tg && tg.initData) return 'tma ' + tg.initData;
    const token = linkToken();
    return token ? 'Bearer ' + token : '';
  }

  const AUTH = authHeader();

  async function api(path) {
    const response = await fetch('api/' + path, { headers: { Authorization: AUTH }, cache: 'no-store' });
    if (response.status === 401 || response.status === 429) {
      showGate();
      throw new Error('owner only');
    }
    if (!response.ok) throw new Error('HTTP ' + response.status);
    return response.json();
  }

  function showGate() {
    $('gate').hidden = false;
    document.querySelector('main').hidden = true;
    $('filters').hidden = true;
  }

  // --- theme -------------------------------------------------------------------------------------------------

  function applyTheme() {
    const scheme = tg && tg.colorScheme ? tg.colorScheme : null;
    if (scheme) document.documentElement.dataset.theme = scheme;
  }

  let colorCache = null;
  function colors() {
    if (colorCache) return colorCache;
    const css = getComputedStyle(document.documentElement);
    const v = (name) => css.getPropertyValue(name).trim();
    colorCache = {
      surface: v('--surface'), text: v('--text'), text2: v('--text-2'), muted: v('--muted'), grid: v('--grid'),
      up: v('--up'), down: v('--down'), news: v('--news'), volume: v('--volume'), crosshair: v('--crosshair'),
    };
    return colorCache;
  }

  function redrawAll() {
    colorCache = null;
    Object.values(state.charts).forEach((c) => c.draw());
    drawMonths();
  }

  // --- formatting --------------------------------------------------------------------------------------------

  const fmtFull = new Intl.DateTimeFormat('uk-UA', { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric',
    hour: '2-digit', minute: '2-digit' });
  const fmtShort = new Intl.DateTimeFormat('uk-UA', { day: '2-digit', month: '2-digit', year: '2-digit',
    hour: '2-digit', minute: '2-digit' });
  const fmtUtc = new Intl.DateTimeFormat('uk-UA', { hour: '2-digit', minute: '2-digit', timeZone: 'UTC' });
  const fmtMonth = new Intl.DateTimeFormat('uk-UA', { month: 'short', year: 'numeric' });
  const fmtMonthShort = new Intl.DateTimeFormat('uk-UA', { month: 'short', year: '2-digit' });
  const pct = (v) => (v > 0 ? '+' : v < 0 ? '−' : '') + Math.abs(v).toFixed(2) + '%';
  const CONF = { strong: 'сильний збіг', weak: 'слабкий збіг', manual: 'перевірено вручну', none: 'без явної новини' };
  const WINDOWS = { '15m': '15 хв', '1h': '1 год', '1d': '1 день' };
  const RES_NAMES = { 60: '1 хв', 300: '5 хв', 900: '15 хв', 3600: '1 год', 14400: '4 год', 86400: '1 день', 604800: '1 тиждень' };

  function label(cat) {
    if (!cat) return 'без явної новини';
    const text = state.labels[cat] || cat.replace(/^other:/, '');
    return text.charAt(0).toUpperCase() + text.slice(1);
  }

  function hasNews(e) { return e.conf !== 'none' && !!e.cat; }

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === 'class') node.className = v;
      else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v);
    }
    for (const child of children) {
      if (child === null || child === undefined || child === false) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }

  function openLink(url) {
    if (tg && tg.openLink) tg.openLink(url);
    else window.open(url, '_blank', 'noopener,noreferrer');
  }

  // --- tooltip -----------------------------------------------------------------------------------------------

  const tooltip = {
    node: $('tooltip'),
    place(canvas, p) {
      const r = canvas.getBoundingClientRect();
      const n = this.node;
      n.hidden = false;
      const x = r.left + p.x + 14, y = r.top + p.y + 14;
      const maxX = window.innerWidth - n.offsetWidth - 8;
      n.style.left = Math.max(8, Math.min(x, maxX)) + 'px';
      n.style.top = Math.min(y, window.innerHeight - n.offsetHeight - 8) + 'px';
    },
    showCandle(asset, c, res, canvas, p) {
      const change = ((c[4] - c[1]) / c[1]) * 100;
      this.node.replaceChildren(
        el('div', { class: 'tt-title' }, asset + ' · ' + fmtShort.format(new Date(c[0] * 1000)) + ' · ' + (RES_NAMES[res] || '')),
        el('div', {}, el('b', {}, priceText(c[4])), ' закриття, ', el('b', {}, pct(change))),
        el('div', { class: 'muted' }, 'відкр. ' + priceText(c[1]) + ' · макс. ' + priceText(c[2]) + ' · мін. ' + priceText(c[3])));
      this.place(canvas, p);
    },
    showMarkers(items, canvas, p) {
      const rows = items.slice(0, 4).map((m) => el('div', { class: 'tt-row' },
        el('b', {}, (m.dir === 'up' ? '▲ ' : '▼ ') + pct(m.pct)), ' |z| ' + m.z.toFixed(1) + ' · ' + label(m.cat),
        m.push ? ' · ϟ бот' : ''));
      const head = items.length > 1 ? items.length + ' подій поруч: натисніть, щоб наблизити'
        : fmtShort.format(new Date(items[0].t * 1000)) + ' · натисніть для деталей';
      this.node.replaceChildren(el('div', { class: 'tt-title' }, head), ...rows);
      this.place(canvas, p);
    },
    hide() { this.node.hidden = true; },
  };

  // --- filters -----------------------------------------------------------------------------------------------

  function matches(e) {
    if (filters.asset && !e.assets.includes(filters.asset)) return false;
    if (filters.dir && e.dir !== filters.dir) return false;
    if (filters.cat && e.cat !== filters.cat) return false;
    if (e.z < filters.z) return false;
    if (filters.news === 'yes' && !hasNews(e)) return false;
    if (filters.news === 'no' && hasNews(e)) return false;
    if (filters.bot === 'push' && !e.push) return false;
    if (filters.bot === 'miss' && e.push) return false;
    return true;
  }

  function applyFilters() {
    state.filtered = state.events.filter(matches);
    const show = (asset) => !filters.asset || filters.asset === asset;
    $('block-crypto').hidden = !(show('BTC') || show('ETH'));
    for (const asset of ['BTC', 'ETH']) {
      $('chart-' + asset).hidden = !show(asset);
      $('chart-' + asset).previousElementSibling.hidden = !show(asset);
    }
    $('block-nvda').hidden = !show('NVDA');
    for (const [asset, chart] of Object.entries(state.charts)) {
      const markers = [];
      for (const e of state.filtered) {
        const m = e.moves[asset];
        if (!m || !e.assets.includes(asset)) continue;
        const z = Math.max(...Object.values(m.z).map(Math.abs));
        const win = Object.entries(m.z).sort((a, b) => Math.abs(b[1]) - Math.abs(a[1]))[0][0];
        markers.push({ id: e.id, t: m.onset, dir: e.dir, z, pct: m.pct[win], news: hasNews(e), push: e.push,
          cat: e.cat });
      }
      chart.setMarkers(markers);
      chart.resize();
      chart.draw();
      chart.scheduleLoad();
    }
    renderSummary();
  }

  function fillCategories() {
    const counts = {};
    for (const e of state.events) if (e.cat) counts[e.cat] = (counts[e.cat] || 0) + 1;
    const select = $('f-cat');
    const entries = Object.entries(counts).sort((a, b) => b[1] - a[1]);
    for (const [cat, n] of entries) select.append(el('option', { value: cat }, label(cat) + ' (' + n + ')'));
  }

  function bindFilters() {
    const map = { 'f-asset': 'asset', 'f-dir': 'dir', 'f-cat': 'cat', 'f-news': 'news', 'f-bot': 'bot' };
    for (const [id, key] of Object.entries(map)) {
      $(id).addEventListener('change', (ev) => { filters[key] = ev.target.value; state.tableLimit = 100; applyFilters(); });
    }
    $('f-z').addEventListener('input', (ev) => {
      filters.z = Number(ev.target.value);
      $('f-z-out').value = filters.z;
      clearTimeout(state.zTimer);
      state.zTimer = setTimeout(applyFilters, 120);
    });
    document.querySelectorAll('.presets button').forEach((b) => b.addEventListener('click', () => {
      const days = Number(b.dataset.days);
      for (const scale of Object.values(state.scales)) {
        if (days === 0) scale.set(scale.min, scale.max);
        else scale.set(scale.max - days * DAY, scale.max + days * DAY * 0.03);
      }
    }));
    $('toggle-filters').addEventListener('click', (ev) => {
      const open = $('filters').classList.toggle('collapsed') === false;
      ev.target.setAttribute('aria-expanded', String(open));
    });
  }

  // --- charts ------------------------------------------------------------------------------------------------

  function spansOf(asset) {
    const out = {};
    for (const [res, span] of Object.entries(state.meta.assets[asset] || {})) out[Number(res)] = span;
    return out;
  }

  async function loadCandles(asset, from, to, px, span) {
    const data = await api(`candles?asset=${asset}&from=${from}&to=${to}&px=${px}&span=${span}`);
    const res = $('res-' + asset);
    if (res) res.textContent = data.res ? 'свічки ' + (RES_NAMES[data.res] || data.res + ' с') : '';
    return data;
  }

  function buildCharts() {
    const now = Math.floor(Date.now() / 1000);
    const range = (assets) => {
      let lo = Infinity;
      for (const a of assets) for (const span of Object.values(spansOf(a))) lo = Math.min(lo, span[0]);
      return lo === Infinity ? now - 365 * DAY : lo;
    };
    state.scales.crypto = new TimeScale(range(['BTC', 'ETH']), now);
    state.scales.nvda = new TimeScale(range(['NVDA']), now);
    for (const scale of Object.values(state.scales)) scale.set(now - 91 * DAY, now + 3 * DAY);
    const make = (asset, scale, showTime) => new CandleChart($('chart-' + asset), {
      asset, scale, showTime, spans: spansOf(asset), load: loadCandles, tooltip, colors,
      onMarker: (m) => openDetail(m.id),
    });
    state.charts.BTC = make('BTC', state.scales.crypto, false);
    state.charts.ETH = make('ETH', state.scales.crypto, true);
    state.charts.NVDA = make('NVDA', state.scales.nvda, true);
    const fifteen = spansOf('NVDA')[900];
    if (fifteen) {
      document.querySelector('#block-nvda .hint').textContent = 'годинні свічки з торгами до й після біржі; '
        + '15-хвилинні — від ' + new Intl.DateTimeFormat('uk-UA', { day: 'numeric', month: 'short', year: 'numeric' })
          .format(new Date(fifteen[0] * 1000));
    }
  }

  function focus(e, hours = 6) {
    const scale = e.grp === 'nvda' ? state.scales.nvda : state.scales.crypto;
    const t = e.onset;
    scale.set(t - hours * 3600, t + hours * 3600);
    const block = $(e.grp === 'nvda' ? 'block-nvda' : 'block-crypto');
    block.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  // --- detail panel ------------------------------------------------------------------------------------------

  async function openDetail(id) {
    const brief = state.events.find((e) => e.id === id);
    Object.values(state.charts).forEach((c) => c.select(id));
    const panel = $('detail');
    const body = $('detail-body');
    body.replaceChildren(el('p', { class: 'muted' }, 'Завантаження…'));
    panel.hidden = false;
    let e;
    try { e = await api('event/' + encodeURIComponent(id)); }
    catch (err) { body.replaceChildren(el('p', {}, 'Не вдалося завантажити подію.')); return; }
    const when = new Date(e.onset * 1000);
    const head = el('div', { class: 'd-head ' + e.direction },
      el('div', { class: 'd-move' }, (e.direction === 'up' ? '▲ ' : '▼ ') + pct(e.pct)),
      el('div', {}, el('b', {}, e.assets.join(' + ')), ' · |z| ' + e.strength.toFixed(1)),
      el('div', { class: 'muted' }, fmtFull.format(when) + ' (UTC ' + fmtUtc.format(when) + ')'));

    const windows = e.grp === 'nvda' ? ['1h', '1d'] : ['15m', '1h', '1d'];
    const table = el('table', { class: 'd-moves' },
      el('thead', {}, el('tr', {}, el('th', {}, 'Актив'), ...windows.map((w) => el('th', {}, WINDOWS[w])))));
    const tbody = el('tbody');
    for (const [asset, m] of Object.entries(e.moves)) {
      const reference = !e.assets.includes(asset);
      tbody.append(el('tr', { class: reference ? 'muted' : '' },
        el('td', {}, asset + (reference ? ' (ринок)' : '')),
        ...windows.map((w) => el('td', {}, m.pct[w] === undefined ? '—'
          : el('span', {}, pct(m.pct[w]), el('small', {}, ' z ' + m.z[w].toFixed(1)))))));
    }
    table.append(tbody);

    const found = e.confidence !== 'none' && !!e.category; // the full event names its fields in full
    const cause = el('section', { class: 'd-sec' }, el('h3', {}, 'Причина'),
      el('p', {}, el('b', {}, found ? label(e.category) : 'Без явної новини'),
        found ? ' · ' + CONF[e.confidence] : ''),
      e.confidence === 'none' ? el('p', { class: 'muted' },
        'Поруч не знайшлося заголовка, що пояснює рух частіше, ніж буває випадково. Причину не вигадано.') : null,
      e.note ? el('p', { class: 'muted' }, e.note) : null);

    const newsList = el('ul', { class: 'd-news' });
    const items = e.news || [];
    if (e.cause && e.cause.title && !items.some((n) => n.title === e.cause.title)) {
      items.unshift({ t: e.cause.t, source: e.cause.source, title: e.cause.title, url: e.cause.url, category: e.category });
    }
    for (const n of items) {
      const lag = n.t ? Math.round((n.t - e.onset) / 60) : null;
      const title = n.url ? el('a', { href: n.url, target: '_blank', rel: 'noopener noreferrer',
        onclick: (ev) => { ev.preventDefault(); openLink(n.url); } }, n.title) : el('span', {}, n.title);
      newsList.append(el('li', {}, title, el('div', { class: 'muted' },
        [n.source, n.t ? fmtShort.format(new Date(n.t * 1000)) : null,
          lag === null ? null : (lag > 0 ? '+' : lag < 0 ? '−' : '') + Math.abs(lag) + ' хв від початку',
          n.category ? label(n.category) : null].filter(Boolean).join(' · '))));
    }
    const news = el('section', { class: 'd-sec' }, el('h3', {}, 'Знайдені новини'),
      items.length ? newsList : el('p', { class: 'muted' }, 'Жодного заголовка-кандидата в джерелах.'));

    const bot = e.bot || {};
    const botBody = [];
    if (bot.push && bot.headline) {
      const h = bot.headline;
      botBody.push(el('p', {}, el('b', {}, 'ϟ Надіслав би термінове'), ' (поріг ' + bot.threshold + '): ',
        '«' + h.title + '»'), el('p', { class: 'muted' }, [h.label, 'бал ' + h.score,
        h.similarity ? 'схожість на зразок ' + h.similarity.toFixed(2) : null, h.source].filter(Boolean).join(' · ')));
      if (bot.push_without_own_exemplar === false) {
        botBody.push(el('p', { class: 'warn' }, 'Лише завдяки зразку з цієї ж події: у бектесті без нього фільтр пропустив би рух.'));
      }
    } else {
      botBody.push(el('p', {}, el('b', {}, 'Пропустив'), ': жоден заголовок за годину до й після початку руху не пройшов поріг '
        + (bot.threshold || 75) + '.'));
    }
    if ('sent' in bot) {
      botBody.push(el('p', { class: 'muted' }, bot.sent ? 'Насправді бот надіслав: «' + bot.sent.title + '»'
        : 'Насправді бот термінового не надсилав.'));
    } else {
      botBody.push(el('p', { class: 'muted' }, 'Оцінка за поточними правилами й зразками (рівні 1–2), без перевірки ШІ.'));
    }
    const botSec = el('section', { class: 'd-sec' }, el('h3', {}, 'Фільтр бота'), ...botBody);

    const actions = el('div', { class: 'd-actions' },
      el('button', { type: 'button', onclick: () => focus(e, 3) }, 'Наблизити ±3 год'),
      el('button', { type: 'button', class: 'ghost', onclick: () => focus(e, 48) }, '±2 дні'));
    body.replaceChildren(head, table, cause, news, botSec, actions);
    if (brief) brief.seen = true;
  }

  function closeDetail() {
    $('detail').hidden = true;
    Object.values(state.charts).forEach((c) => c.select(null));
  }

  // --- summary -----------------------------------------------------------------------------------------------

  function renderSummary() {
    const list = state.filtered;
    const withNews = list.filter(hasNews).length;
    const pushed = list.filter((e) => e.push).length;
    const missedExplained = list.filter((e) => hasNews(e) && !e.push).length;
    const tile = (value, text) => el('div', { class: 'tile' }, el('div', { class: 'tile-v' }, value), el('div', { class: 'muted' }, text));
    const share = (n) => (list.length ? Math.round((n / list.length) * 100) : 0) + '%';
    $('tiles').replaceChildren(
      tile(String(list.length), 'подій за фільтрами'),
      tile(share(withNews), 'з новиною-причиною (' + withNews + ')'),
      tile(share(pushed), 'бот визнав би терміновими (' + pushed + ')'),
      tile(String(missedExplained), 'пропуски фільтра з відомою причиною'));
    drawMonths();
    renderTable();
  }

  function monthBuckets() {
    const buckets = new Map();
    for (const e of state.filtered) {
      const d = new Date(e.onset * 1000);
      const key = d.getFullYear() * 12 + d.getMonth();
      const b = buckets.get(key) || { key, news: 0, none: 0, push: 0 };
      if (hasNews(e)) b.news += 1; else b.none += 1;
      if (e.push) b.push += 1;
      buckets.set(key, b);
    }
    if (!buckets.size) return [];
    const keys = [...buckets.keys()];
    const out = [];
    for (let k = Math.min(...keys); k <= Math.max(...keys); k++) out.push(buckets.get(k) || { key: k, news: 0, none: 0, push: 0 });
    return out;
  }

  function drawMonths() {
    const canvas = $('months');
    const r = canvas.getBoundingClientRect();
    if (!r.width) return;
    const d = window.devicePixelRatio || 1;
    canvas.width = Math.round(r.width * d);
    canvas.height = Math.round(r.height * d);
    const ctx = canvas.getContext('2d');
    ctx.setTransform(d, 0, 0, d, 0, 0);
    ctx.clearRect(0, 0, r.width, r.height);
    const C = colors();
    const data = monthBuckets();
    state.monthBars = [];
    if (!data.length) return;
    const pad = { l: 30, r: 8, t: 8, b: 22 };
    const w = r.width - pad.l - pad.r, h = r.height - pad.t - pad.b;
    const max = Math.max(...data.map((b) => b.news + b.none), 1);
    const step = Math.max(1, Math.ceil(max / 4));
    ctx.font = '11px system-ui, sans-serif';
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'right';
    for (let v = 0; v <= max; v += step) {
      const y = pad.t + h - (v / max) * h;
      ctx.strokeStyle = C.grid; ctx.beginPath(); ctx.moveTo(pad.l, y + 0.5); ctx.lineTo(pad.l + w, y + 0.5); ctx.stroke();
      ctx.fillStyle = C.text2; ctx.fillText(String(v), pad.l - 6, y);
    }
    const slot = w / data.length;
    const bw = Math.max(2, Math.min(28, slot - 2));
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    const every = Math.ceil(64 / slot);
    data.forEach((b, i) => {
      const x = pad.l + i * slot + (slot - bw) / 2;
      const hn = (b.news / max) * h, hx = (b.none / max) * h;
      const base = pad.t + h;
      if (b.news) { ctx.fillStyle = C.news; roundTop(ctx, x, base - hn, bw, hn, !b.none); }
      if (b.none) { ctx.fillStyle = C.muted; roundTop(ctx, x, base - hn - hx - (b.news ? 2 : 0), bw, hx, true); }
      if (i % every === 0) {
        ctx.fillStyle = C.text2;
        ctx.fillText(fmtMonthShort.format(new Date(Math.floor(b.key / 12), b.key % 12, 1)), x + bw / 2, base + 6);
      }
      state.monthBars.push({ x0: pad.l + i * slot, x1: pad.l + (i + 1) * slot, b });
    });
  }

  function roundTop(ctx, x, y, w, h, round) {
    if (h <= 0) return;
    const r = round ? Math.min(4, w / 2, h) : 0;
    ctx.beginPath();
    ctx.moveTo(x, y + h); ctx.lineTo(x, y + r); ctx.quadraticCurveTo(x, y, x + r, y);
    ctx.lineTo(x + w - r, y); ctx.quadraticCurveTo(x + w, y, x + w, y + r); ctx.lineTo(x + w, y + h);
    ctx.closePath(); ctx.fill();
  }

  function bindMonths() {
    const canvas = $('months');
    canvas.addEventListener('pointermove', (ev) => {
      const r = canvas.getBoundingClientRect();
      const x = ev.clientX - r.left;
      const hit = (state.monthBars || []).find((m) => x >= m.x0 && x < m.x1);
      if (!hit) { tooltip.hide(); return; }
      const b = hit.b;
      tooltip.node.replaceChildren(
        el('div', { class: 'tt-title' }, fmtMonth.format(new Date(Math.floor(b.key / 12), b.key % 12, 1))),
        el('div', {}, el('b', {}, String(b.news + b.none)), ' подій: ', el('b', {}, String(b.news)), ' з новиною, ',
          el('b', {}, String(b.none)), ' без явної'),
        el('div', { class: 'muted' }, 'бот визнав би терміновими: ' + b.push));
      tooltip.place(canvas, { x: x, y: ev.clientY - r.top });
    });
    canvas.addEventListener('pointerleave', () => tooltip.hide());
  }

  function renderTable() {
    const rows = state.filtered.slice().sort((a, b) => b.onset - a.onset);
    const tbody = document.querySelector('#events-table tbody');
    tbody.replaceChildren(...rows.slice(0, state.tableLimit).map((e) => el('tr', {
      tabindex: '0', onclick: () => { focus(e); openDetail(e.id); },
      onkeydown: (ev) => { if (ev.key === 'Enter') { focus(e); openDetail(e.id); } },
    },
    el('td', {}, fmtShort.format(new Date(e.onset * 1000))),
    el('td', {}, e.assets.join('+')),
    el('td', { class: e.dir }, (e.dir === 'up' ? '▲ ' : '▼ ') + pct(e.pct)),
    el('td', {}, e.z.toFixed(1)),
    el('td', {}, hasNews(e) ? label(e.cat) : '—'),
    el('td', {}, hasNews(e) ? '●' : '○'),
    el('td', {}, e.push ? 'ϟ' : '—'))));
    $('more').hidden = rows.length <= state.tableLimit;
    $('table-hint').textContent = rows.length ? 'новіші вгорі; натисніть рядок, щоб відкрити на графіку' : 'немає подій за цими фільтрами';
  }

  // --- start -------------------------------------------------------------------------------------------------

  function openFromUrl() {
    const params = new URLSearchParams(location.search);
    const at = Number(params.get('at'));
    const asset = (params.get('asset') || '').toUpperCase();
    if (!at) return;
    const group = asset === 'NVDA' ? 'nvda' : 'crypto';
    const near = state.events.filter((e) => e.grp === group && Math.abs(e.onset - at) <= 3 * 3600)
      .sort((a, b) => Math.abs(a.onset - at) - Math.abs(b.onset - at))[0];
    const scale = state.scales[group];
    scale.set(at - 6 * 3600, at + 6 * 3600);
    if (near) openDetail(near.id);
  }

  function status() {
    const last = state.meta.last_ok;
    if (!last) { $('status').textContent = ''; return; }
    const minutes = Math.round((Date.now() / 1000 - last) / 60);
    const ago = minutes < 60 ? minutes + ' хв тому' : Math.round(minutes / 60) + ' год тому';
    $('status').textContent = state.events.length + ' різких рухів з |z| ≥ ' + state.meta.event_z
      + ' · дані оновлено ' + ago;
  }

  async function start() {
    applyTheme();
    if (tg) {
      tg.ready();
      tg.expand();
      if (tg.disableVerticalSwipes) tg.disableVerticalSwipes();
      tg.onEvent && tg.onEvent('themeChanged', () => { applyTheme(); redrawAll(); });
    }
    window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', redrawAll);
    if (!AUTH) { showGate(); return; }
    try {
      const [meta, events] = await Promise.all([api('meta'), api('events')]);
      state.meta = meta;
      state.labels = meta.labels || {};
      state.events = events.events;
    } catch (err) {
      if (err.message !== 'owner only') $('status').textContent = 'Не вдалося завантажити дані: ' + err.message;
      return;
    }
    status();
    fillCategories();
    bindFilters();
    bindMonths();
    buildCharts();
    applyFilters();
    openFromUrl();
    $('detail-close').addEventListener('click', closeDetail);
    document.addEventListener('keydown', (ev) => { if (ev.key === 'Escape') closeDetail(); });
    $('more').addEventListener('click', () => { state.tableLimit += 200; renderTable(); });
    window.addEventListener('resize', () => drawMonths());
    setInterval(async () => {  // new events from the server's scheduled update
      try {
        const [meta, events] = await Promise.all([api('meta'), api('events')]);
        state.meta = meta;
        if (events.events.length !== state.events.length) { state.events = events.events; applyFilters(); }
        status();
      } catch (err) { /* keep the current view */ }
    }, 10 * 60 * 1000);
  }

  start();
})();
