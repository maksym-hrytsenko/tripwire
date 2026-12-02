'use strict';
// Candlestick chart on canvas: shared time scale, zoom (wheel, pinch, double click, +/-), pan (drag, arrows),
// candles of a resolution chosen for the zoom, and sharp-move markers. No external libraries.

(function () {
  const MIN = 60, HOUR = 3600, DAY = 86400;
  const RESOLUTIONS = [60, 300, 900, 3600, 14400, 86400, 604800];

  function pickResolution(span, px, spans, start, end) {
    // the same rule as analytics/server.py: finest resolution with <= px/3 candles (at least 100) and data for most of the range
    const limit = Math.max(100, Math.min(1500, Math.floor(px / 3)));
    let fallback = null;
    for (const res of RESOLUTIONS) {
      const s = spans[res];
      if (!s || span / res > limit) continue;
      if (s[1] < start || s[0] > end) continue;
      if (fallback === null) fallback = res;
      if (s[0] <= start + (end - start) / 2) return res;
    }
    if (fallback !== null) return fallback;
    const all = Object.keys(spans).map(Number);
    return all.length ? Math.max(...all) : null;
  }

  class TimeScale {
    constructor(min, max) {
      this.min = min;
      this.max = max;
      this.from = max - 90 * DAY;
      this.to = max;
      this.hoverT = null;
      this.listeners = new Set();
    }
    on(fn) { this.listeners.add(fn); }
    emit(kind) { for (const fn of this.listeners) fn(kind); }
    set(from, to) {
      const full = (this.max - this.min) * 1.15;
      const span = Math.max(30 * MIN, Math.min(full, to - from));
      const center = (from + to) / 2;
      from = center - span / 2;
      to = center + span / 2;
      const pad = span * 0.15;
      if (to > this.max + pad) { to = this.max + pad; from = to - span; }
      if (from < this.min - pad) { from = this.min - pad; to = from + span; }
      this.from = from;
      this.to = to;
      this.emit('range');
    }
    zoom(factor, anchor) {
      this.set(anchor - (anchor - this.from) * factor, anchor + (this.to - anchor) * factor);
    }
    pan(dt) { this.set(this.from + dt, this.to + dt); }
    hover(t) { this.hoverT = t; this.emit('hover'); }
  }

  function niceStep(raw) {
    const p = Math.pow(10, Math.floor(Math.log10(raw)));
    const f = raw / p;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * p;
  }

  function priceText(v) {
    const a = Math.abs(v);
    const digits = a >= 1000 ? 0 : a >= 100 ? 1 : 2;
    return v.toLocaleString('uk-UA', { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }

  const TIME_STEPS = [MIN, 5 * MIN, 15 * MIN, 30 * MIN, HOUR, 2 * HOUR, 3 * HOUR, 6 * HOUR, 12 * HOUR, DAY, 2 * DAY,
    7 * DAY, 14 * DAY, 30 * DAY, 91 * DAY, 182 * DAY, 365 * DAY];
  const fmtTime = new Intl.DateTimeFormat('uk-UA', { hour: '2-digit', minute: '2-digit' });
  const fmtDay = new Intl.DateTimeFormat('uk-UA', { day: 'numeric', month: 'short' });
  const fmtMonth = new Intl.DateTimeFormat('uk-UA', { month: 'short', year: 'numeric' });
  const fmtYear = new Intl.DateTimeFormat('uk-UA', { year: 'numeric' });

  function timeTicks(from, to, width) {
    const span = to - from;
    const step = TIME_STEPS.find((s) => (s / span) * width >= 70) || 365 * DAY;
    const ticks = [];
    if (step >= 28 * DAY) {
      const months = Math.round(step / (30 * DAY));
      const d = new Date(from * 1000);
      d.setDate(1); d.setHours(0, 0, 0, 0);
      while (d.getMonth() % months !== 0) d.setMonth(d.getMonth() - 1);
      for (let guard = 0; guard < 400 && d.getTime() / 1000 <= to; guard++) {
        const t = d.getTime() / 1000;
        if (t >= from) ticks.push({ t, label: months >= 12 ? fmtYear.format(d) : fmtMonth.format(d) });
        d.setMonth(d.getMonth() + months);
      }
      return ticks;
    }
    const offset = new Date(from * 1000).getTimezoneOffset() * -60;
    let t = Math.ceil((from + offset) / step) * step - offset;
    for (let guard = 0; guard < 400 && t <= to; guard++, t += step) {
      const d = new Date(t * 1000);
      const midnight = d.getHours() === 0 && d.getMinutes() === 0;
      ticks.push({ t, label: step >= DAY || midnight ? fmtDay.format(d) : fmtTime.format(d), strong: midnight });
    }
    return ticks;
  }

  class CandleChart {
    constructor(canvas, opts) {
      this.canvas = canvas;
      this.ctx = canvas.getContext('2d');
      this.scale = opts.scale;
      this.asset = opts.asset;
      this.spans = opts.spans || {};
      this.showTime = !!opts.showTime;
      this.load = opts.load; // (asset, from, to, px, visible span) -> Promise<{res, candles}>
      this.onMarker = opts.onMarker || (() => {});
      this.tooltip = opts.tooltip;
      this.colors = opts.colors;
      this.candles = [];
      this.res = null;
      this.loaded = null;
      this.markers = [];
      this.alerts = [];
      this.forcedRes = null;
      this.onAlert = opts.onAlert || (() => {});
      this.onRes = opts.onRes || (() => {});
      this.hits = [];
      this.selected = null;
      this.pointer = null;
      this.seq = 0;
      this.pad = { l: 4, r: 66, t: 10, b: this.showTime ? 24 : 8 };
      this.scale.on((kind) => {
        this.draw();
        if (kind === 'range') this.scheduleLoad();
      });
      this.bind();
      this.resize();
      new ResizeObserver(() => { this.resize(); this.draw(); this.scheduleLoad(); }).observe(canvas);
    }

    resize() {
      const r = this.canvas.getBoundingClientRect();
      const d = window.devicePixelRatio || 1;
      this.w = r.width;
      this.h = r.height;
      this.canvas.width = Math.max(1, Math.round(r.width * d));
      this.canvas.height = Math.max(1, Math.round(r.height * d));
      this.ctx.setTransform(d, 0, 0, d, 0, 0);
    }

    get plotW() { return Math.max(10, this.w - this.pad.l - this.pad.r); }
    get plotH() { return Math.max(10, this.h - this.pad.t - this.pad.b); }
    x(t) { return this.pad.l + ((t - this.scale.from) / (this.scale.to - this.scale.from)) * this.plotW; }
    tAt(x) { return this.scale.from + ((x - this.pad.l) / this.plotW) * (this.scale.to - this.scale.from); }
    y(p) { return this.pad.t + (1 - (p - this.lo) / (this.hi - this.lo || 1)) * this.plotH * 0.84; }

    setMarkers(markers) { this.markers = markers.slice().sort((a, b) => a.t - b.t); this.draw(); }
    setAlerts(alerts) { this.alerts = alerts.slice().sort((a, b) => a.t - b.t); this.draw(); }
    setResolution(res) { this.forcedRes = res || null; this.loaded = null; this.scheduleLoad(); }
    select(id) { this.selected = id; this.draw(); }

    scheduleLoad() {
      clearTimeout(this.loadTimer);
      this.loadTimer = setTimeout(() => this.fetch(), 140);
    }

    async fetch() {
      const span = this.scale.to - this.scale.from;
      let res = pickResolution(span, Math.round(this.plotW), this.spans, this.scale.from, this.scale.to);
      if (this.forcedRes && this.spans[this.forcedRes] && span / this.forcedRes <= 3000) res = this.forcedRes;
      if (res === null) return;
      const l = this.loaded;
      if (l && l.res === res && l.from <= this.scale.from - span * 0.1 && l.to >= this.scale.to + span * 0.1) return;
      const seq = ++this.seq;
      const from = Math.floor(this.scale.from - span * 0.6);
      const to = Math.ceil(this.scale.to + span * 0.6);
      try {
        const data = await this.load(this.asset, from, to, Math.round(this.plotW), Math.round(span), this.forcedRes);
        if (seq !== this.seq) return;
        this.candles = data.candles || [];
        this.res = data.res;
        this.loaded = { res: data.res, from, to };
        this.onRes(data.res, !!this.forcedRes);
        this.draw();
      } catch (err) {
        if (seq === this.seq) { this.error = String(err.message || err); this.draw(); }
      }
    }

    visible() {
      const { from, to } = this.scale;
      const res = this.res || 0;
      return this.candles.filter((c) => c[0] + res >= from && c[0] <= to);
    }

    candleAt(t) {
      const res = this.res || 0;
      let lo = 0, hi = this.candles.length - 1;
      while (lo <= hi) {
        const mid = (lo + hi) >> 1;
        const c = this.candles[mid];
        if (t < c[0]) hi = mid - 1;
        else if (t >= c[0] + res) lo = mid + 1;
        else return c;
      }
      return this.candles[Math.max(0, Math.min(this.candles.length - 1, lo))] || null;
    }

    draw() {
      if (!this.w) return;
      const ctx = this.ctx;
      const C = this.colors();
      ctx.clearRect(0, 0, this.w, this.h);
      const vis = this.visible();
      if (!vis.length) {
        ctx.fillStyle = C.muted;
        ctx.font = '13px system-ui, sans-serif';
        ctx.textAlign = 'center';
        ctx.fillText(this.error ? 'Не вдалося завантажити ціни' : 'Немає цін за цей період', this.w / 2, this.h / 2);
        this.drawTimeAxis(C);
        this.hits = [];
        return;
      }
      let lo = Infinity, hi = -Infinity, vmax = 0;
      for (const c of vis) { lo = Math.min(lo, c[3]); hi = Math.max(hi, c[2]); vmax = Math.max(vmax, c[5]); }
      const padP = (hi - lo) * 0.12 || hi * 0.01;
      this.lo = lo - padP;
      this.hi = hi + padP;

      // grid and price axis
      const step = niceStep((this.hi - this.lo) / 5);
      ctx.font = '11px system-ui, sans-serif';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.lineWidth = 1;
      for (let p = Math.ceil(this.lo / step) * step; p <= this.hi; p += step) {
        const y = Math.round(this.y(p)) + 0.5;
        if (y < this.pad.t || y > this.pad.t + this.plotH * 0.84) continue;
        ctx.strokeStyle = C.grid;
        ctx.beginPath(); ctx.moveTo(this.pad.l, y); ctx.lineTo(this.pad.l + this.plotW, y); ctx.stroke();
        ctx.fillStyle = C.text2;
        ctx.fillText(priceText(p), this.pad.l + this.plotW + 6, y);
      }
      this.drawTimeAxis(C);

      // volume (bottom band) and candles
      const per = ((this.res || 60) / (this.scale.to - this.scale.from)) * this.plotW;
      const body = Math.max(1, Math.min(12, per * 0.7));
      const volTop = this.pad.t + this.plotH * 0.86;
      const volH = this.plotH * 0.14;
      ctx.save();
      ctx.beginPath(); ctx.rect(this.pad.l, 0, this.plotW, this.h); ctx.clip();
      for (const c of vis) {
        const x = this.x(c[0] + (this.res || 0) / 2);
        const up = c[4] >= c[1];
        if (vmax > 0 && c[5] > 0) {
          ctx.fillStyle = C.volume;
          const vh = (c[5] / vmax) * volH;
          ctx.fillRect(x - body / 2, volTop + volH - vh, body, vh);
        }
        ctx.strokeStyle = up ? C.up : C.down;
        ctx.fillStyle = up ? C.up : C.down;
        const yh = this.y(c[2]), yl = this.y(c[3]);
        ctx.beginPath(); ctx.moveTo(Math.round(x) + 0.5, yh); ctx.lineTo(Math.round(x) + 0.5, yl); ctx.stroke();
        if (body > 2) {
          const yo = this.y(c[1]), yc = this.y(c[4]);
          ctx.fillRect(x - body / 2, Math.min(yo, yc), body, Math.max(1, Math.abs(yc - yo)));
        }
      }
      this.drawMarkers(C);
      ctx.restore();

      // last price
      const last = this.candles[this.candles.length - 1];
      if (last && last[0] <= this.scale.to && last[0] >= this.scale.from) {
        const y = this.y(last[4]);
        ctx.fillStyle = last[4] >= last[1] ? C.up : C.down;
        ctx.fillRect(this.pad.l + this.plotW + 2, y - 8, this.pad.r - 4, 16);
        ctx.fillStyle = '#ffffff';
        ctx.textBaseline = 'middle';
        ctx.textAlign = 'left';
        ctx.fillText(priceText(last[4]), this.pad.l + this.plotW + 6, y);
      }
      this.drawCrosshair(C);
    }

    drawTimeAxis(C) {
      const ctx = this.ctx;
      const ticks = timeTicks(this.scale.from, this.scale.to, this.plotW);
      ctx.font = '11px system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'top';
      for (const tick of ticks) {
        const x = Math.round(this.x(tick.t)) + 0.5;
        if (x < this.pad.l || x > this.pad.l + this.plotW) continue;
        ctx.strokeStyle = C.grid;
        ctx.beginPath(); ctx.moveTo(x, this.pad.t); ctx.lineTo(x, this.pad.t + this.plotH); ctx.stroke();
        if (this.showTime) {
          ctx.fillStyle = tick.strong ? C.text : C.text2;
          ctx.fillText(tick.label, x, this.h - this.pad.b + 6);
        }
      }
    }

    drawMarkers(C) {
      const ctx = this.ctx;
      const { from, to } = this.scale;
      const items = this.markers.filter((m) => m.t >= from && m.t <= to).map((m) => ({ m, x: this.x(m.t) }));
      const buckets = [];
      for (const it of items) {
        const b = buckets[buckets.length - 1];
        if (b && it.x - b.x0 < 14) { b.items.push(it); if (it.m.size > b.rep.m.size) b.rep = it; }
        else buckets.push({ x0: it.x, items: [it], rep: it });
      }
      this.hits = [];
      this.drawAlerts(C);
      buckets.forEach((b, i) => {
        const m = b.rep.m;
        const x = b.rep.x;
        const c = this.candleAt(m.t);
        if (!c) return;
        const up = m.dir === 'up';
        const s = 5 + Math.min(7, Math.max(0, (m.size - 5) * 0.4));
        const anchor = up ? this.y(c[3]) + 5 : this.y(c[2]) - 5;
        const sign = up ? 1 : -1;
        const tipY = anchor;
        const baseY = anchor + sign * 2 * s;
        // the move: a triangle pointing in its direction, size by |z|
        // the move: a triangle in its direction, size by its %; filled = an instant jump, outline = a drift over days
        ctx.beginPath();
        ctx.moveTo(x, tipY); ctx.lineTo(x - s, baseY); ctx.lineTo(x + s, baseY); ctx.closePath();
        if (m.reaction === 'instant') {
          ctx.fillStyle = up ? C.up : C.down; ctx.strokeStyle = C.surface; ctx.lineWidth = 2; ctx.stroke(); ctx.fill();
        } else {
          ctx.fillStyle = C.surface; ctx.fill(); ctx.strokeStyle = up ? C.up : C.down; ctx.lineWidth = 2; ctx.stroke();
        }
        // the news: filled dot when a cause was found, hollow ring for "no clear news"
        const by = baseY + sign * 7;
        ctx.beginPath(); ctx.arc(x, by, 4.5, 0, Math.PI * 2);
        if (m.news) { ctx.fillStyle = C.news; ctx.fill(); ctx.strokeStyle = C.surface; ctx.lineWidth = 1.5; ctx.stroke(); }
        else { ctx.fillStyle = C.surface; ctx.fill(); ctx.strokeStyle = C.muted; ctx.lineWidth = 1.5; ctx.stroke(); }
        // the bot's filter would push it: a small bolt next to the dot
        if (m.push) {
          const bx = x + 8, bY = by;
          ctx.fillStyle = C.text;
          ctx.beginPath();
          ctx.moveTo(bx + 2, bY - 6); ctx.lineTo(bx - 1.5, bY + 0.5); ctx.lineTo(bx + 1, bY + 0.5);
          ctx.lineTo(bx - 1, bY + 6); ctx.lineTo(bx + 3.5, bY - 1); ctx.lineTo(bx + 1, bY - 1); ctx.closePath();
          ctx.fill();
        }
        if (this.selected && b.items.some((it) => it.m.id === this.selected)) {
          ctx.strokeStyle = C.text;
          ctx.lineWidth = 1.5;
          ctx.beginPath(); ctx.arc(x, (tipY + by) / 2, s + 9, 0, Math.PI * 2); ctx.stroke();
        }
        ctx.font = '11px system-ui, sans-serif';
        ctx.textBaseline = 'middle';
        ctx.textAlign = 'left';
        ctx.fillStyle = C.text2;
        const roomy = (i === buckets.length - 1 || buckets[i + 1].x0 - x > 48) && b.items.length === 1;
        if (b.items.length > 1) ctx.fillText('×' + b.items.length, x + s + 3, (tipY + baseY) / 2);
        else if (roomy) ctx.fillText((m.pct > 0 ? '+' : '') + m.pct.toFixed(1) + '%', x + s + 3, (tipY + baseY) / 2);
        this.hits.push({ x, y: (tipY + by) / 2, r: s + 10, bucket: b });
      });
    }

    drawAlerts(C) {
      // the bot's urgent alerts: a bell in a lane at the top, coloured by what the price did afterwards
      const ctx = this.ctx;
      const colour = { affected: C.up, drift: C.warn, not: C.muted, pending: C.text2, no_data: C.muted };
      const y = this.pad.t + 7;
      for (const a of this.alerts) {
        if (a.t < this.scale.from || a.t > this.scale.to) continue;
        const x = this.x(a.t);
        ctx.strokeStyle = C.grid; ctx.lineWidth = 1; ctx.setLineDash([2, 3]);
        ctx.beginPath(); ctx.moveTo(Math.round(x) + 0.5, y + 6); ctx.lineTo(Math.round(x) + 0.5, this.pad.t + this.plotH * 0.84);
        ctx.stroke(); ctx.setLineDash([]);
        ctx.fillStyle = colour[a.verdict] || C.text2;
        ctx.beginPath(); // a small bell
        ctx.moveTo(x - 5, y + 4); ctx.quadraticCurveTo(x - 5, y - 5, x, y - 5); ctx.quadraticCurveTo(x + 5, y - 5, x + 5, y + 4);
        ctx.closePath(); ctx.fill();
        ctx.beginPath(); ctx.arc(x, y + 6, 1.6, 0, Math.PI * 2); ctx.fill();
        this.hits.push({ x, y, r: 10, alert: a });
      }
    }

    drawCrosshair(C) {
      const t = this.scale.hoverT;
      if (t === null || t < this.scale.from || t > this.scale.to) return;
      const ctx = this.ctx;
      const x = Math.round(this.x(t)) + 0.5;
      ctx.strokeStyle = C.crosshair;
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(x, this.pad.t); ctx.lineTo(x, this.pad.t + this.plotH); ctx.stroke();
    }

    hitAt(px, py) {
      let best = null, bestD = Infinity;
      for (const h of this.hits) {
        const d = Math.hypot(px - h.x, py - h.y);
        if (d <= h.r && d < bestD) { best = h; bestD = d; }
      }
      return best;
    }

    local(ev) {
      const r = this.canvas.getBoundingClientRect();
      return { x: ev.clientX - r.left, y: ev.clientY - r.top };
    }

    bind() {
      const cv = this.canvas;
      const pointers = new Map();
      let drag = null;
      cv.addEventListener('pointerdown', (ev) => {
        cv.setPointerCapture(ev.pointerId);
        pointers.set(ev.pointerId, this.local(ev));
        const pts = [...pointers.values()];
        drag = {
          from: this.scale.from, to: this.scale.to, moved: false,
          x0: pts[0].x, dist0: pts.length > 1 ? Math.abs(pts[0].x - pts[1].x) : 0,
          center: pts.length > 1 ? this.tAt((pts[0].x + pts[1].x) / 2) : null,
        };
      });
      cv.addEventListener('pointermove', (ev) => {
        const p = this.local(ev);
        if (!pointers.has(ev.pointerId)) { this.hover(p); return; }
        pointers.set(ev.pointerId, p);
        const pts = [...pointers.values()];
        const span0 = drag.to - drag.from;
        if (pts.length > 1 && drag.dist0 > 10) {
          const dist = Math.abs(pts[0].x - pts[1].x);
          const factor = drag.dist0 / Math.max(10, dist);
          const c = drag.center;
          this.scale.set(c - (c - drag.from) * factor, c + (drag.to - c) * factor);
          drag.moved = true;
        } else if (pts.length === 1) {
          const dx = p.x - drag.x0;
          if (Math.abs(dx) > 3) drag.moved = true;
          if (drag.moved) {
            const dt = (-dx / this.plotW) * span0;
            this.scale.set(drag.from + dt, drag.to + dt);
          }
        }
      });
      const end = (ev) => {
        const p = this.local(ev);
        const wasClick = drag && !drag.moved && pointers.size === 1;
        pointers.delete(ev.pointerId);
        if (pointers.size === 0) drag = null;
        if (wasClick) this.click(p);
      };
      cv.addEventListener('pointerup', end);
      cv.addEventListener('pointercancel', (ev) => { pointers.delete(ev.pointerId); drag = null; });
      cv.addEventListener('pointerleave', () => { this.scale.hover(null); this.tooltip.hide(); cv.style.cursor = ''; });
      cv.addEventListener('wheel', (ev) => {
        ev.preventDefault();
        const p = this.local(ev);
        const span = this.scale.to - this.scale.from;
        if (Math.abs(ev.deltaX) > Math.abs(ev.deltaY)) this.scale.pan((ev.deltaX / this.plotW) * span);
        else this.scale.zoom(Math.exp(ev.deltaY * (ev.ctrlKey ? 0.01 : 0.0015)), this.tAt(p.x));
      }, { passive: false });
      cv.addEventListener('dblclick', (ev) => this.scale.zoom(0.5, this.tAt(this.local(ev).x)));
      cv.addEventListener('keydown', (ev) => {
        const span = this.scale.to - this.scale.from;
        const mid = (this.scale.from + this.scale.to) / 2;
        if (ev.key === 'ArrowLeft') this.scale.pan(-span * 0.2);
        else if (ev.key === 'ArrowRight') this.scale.pan(span * 0.2);
        else if (ev.key === '+' || ev.key === '=') this.scale.zoom(0.7, mid);
        else if (ev.key === '-') this.scale.zoom(1.4, mid);
        else return;
        ev.preventDefault();
      });
    }

    hover(p) {
      this.scale.hover(this.tAt(p.x));
      const hit = this.hitAt(p.x, p.y);
      this.canvas.style.cursor = hit ? 'pointer' : 'crosshair';
      if (hit && hit.alert) {
        this.tooltip.showAlert(hit.alert, this.canvas, p);
        return;
      }
      if (hit) {
        const items = hit.bucket.items.map((it) => it.m);
        this.tooltip.showMarkers(items, this.canvas, p);
        return;
      }
      const c = this.candleAt(this.tAt(p.x));
      if (c && p.x >= this.pad.l && p.x <= this.pad.l + this.plotW) this.tooltip.showCandle(this.asset, c, this.res, this.canvas, p);
      else this.tooltip.hide();
    }

    click(p) {
      const hit = this.hitAt(p.x, p.y);
      if (!hit) return;
      if (hit.alert) { this.onAlert(hit.alert); return; }
      const items = hit.bucket.items.map((it) => it.m);
      if (items.length > 1) {
        const ts = items.map((m) => m.t);
        const span = Math.max(12 * HOUR, (Math.max(...ts) - Math.min(...ts)) * 1.6);
        const mid = (Math.max(...ts) + Math.min(...ts)) / 2;
        this.scale.set(mid - span / 2, mid + span / 2);
        return;
      }
      this.onMarker(items[0]);
    }
  }

  window.TripwireChart = { TimeScale, CandleChart, pickResolution, priceText };
})();
