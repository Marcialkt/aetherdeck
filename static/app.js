"use strict";
/* AetherDeck - phone-first client */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const DBMIN = -160, DBSTEP = 180 / 255;
const LS = {
  get(k, d) { try { const v = localStorage.getItem("sdr." + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem("sdr." + k, JSON.stringify(v)); } catch {} },
};

let ws, S = null, CAPS = null, JOB = null, DEVICES = [], SCAN = { on: false, cur: null, hit: false };
let HUNT = { on: false, hit: false, info: "", cands: [], stats: {} }, AUTO = { on: false, what: null, detail: "" }, HLOG = [], SKEW = 0;
const MODE_INFO = { WFM: "FM radio", NFM: "Walkie / repeater", AM: "AM radio", USB: "Upper SSB", LSB: "Lower SSB", RAW: "View only" };
let RDS = null; // name and text of the FM station being heard
let step = LS.get("step", 100000);
const ui = { tab: LS.get("tab", "radio"), zoom: 1, peak: false, ref: LS.get("ref", -20), range: LS.get("range", 80), swMax: false, bands: LS.get("bands", true) };

/* ------------------------------------------------------------------ util */
function fmtHz(f, short) {
  if (f == null) return "--";
  const a = Math.abs(f);
  if (a >= 1e9) return (f / 1e9).toFixed(short ? 3 : 6) + " GHz";
  if (a >= 1e6) return (f / 1e6).toFixed(short ? 3 : 4) + " MHz";
  if (a >= 1e3) return (f / 1e3).toFixed(short ? 1 : 2) + " kHz";
  return Math.round(f) + " Hz";
}
function fmtBytes(b) { if (b > 1e9) return (b / 1e9).toFixed(2) + " GB"; if (b > 1e6) return (b / 1e6).toFixed(1) + " MB"; if (b > 1e3) return (b / 1e3).toFixed(0) + " kB"; return b + " B"; }
function fmtDur(s) { s = Math.floor(s); const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60); return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m ${s % 60}s`; }
function esc(s) { return String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function toast(text, level = "info", ms = 3500) {
  const t = document.createElement("div"); t.className = "toast " + level; t.textContent = tr(text);
  $("#toasts").appendChild(t); setTimeout(() => t.remove(), ms);
}
function send(o) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); }
function throttle(fn, ms) {
  let last = 0, timer = null, lastArgs;
  return (...a) => { lastArgs = a; const now = Date.now(); const run = () => { last = Date.now(); timer = null; fn(...lastArgs); };
    if (now - last >= ms) run(); else if (!timer) timer = setTimeout(run, ms - (now - last)); };
}
function niceStep(span, px) { const raw = span / Math.max(2, px / 80); const p = Math.pow(10, Math.floor(Math.log10(raw))); for (const m of [1, 2, 2.5, 5, 10]) if (p * m >= raw) return p * m; return p * 10; }

/* ------------------------------------------------------------------ colormap */
const LUT = (() => {
  const stops = [[0, 6, 8, 9], [.2, 16, 24, 30], [.36, 28, 40, 50], [.5, 64, 50, 44], [.62, 156, 86, 26], [.74, 240, 150, 40], [.85, 255, 196, 90], [.94, 255, 236, 186], [1, 255, 255, 248]];
  const out = new Uint8ClampedArray(256 * 4);
  for (let i = 0; i < 256; i++) {
    const t = i / 255; let k = 0; while (k < stops.length - 2 && t > stops[k + 1][0]) k++;
    const [t0, r0, g0, b0] = stops[k], [t1, r1, g1, b1] = stops[k + 1]; const u = (t - t0) / (t1 - t0);
    out.set([r0 + (r1 - r0) * u, g0 + (g1 - g0) * u, b0 + (b1 - b0) * u, 255], i * 4);
  }
  return out;
})();

/* ------------------------------------------------------------------ scope */
class Scope {
  constructor(spec, wf, opts = {}) {
    this.spec = spec; this.wf = wf; this.opts = opts; this.lv = opts.levels || ui;
    this.sctx = spec.getContext("2d"); this.wctx = wf.getContext("2d");
    this.frame = null; this.disp = null; this.dirty = false; this.peak = null; this.wfW = 0; this.wfCenter = null;
    this.resize(); const ro = new ResizeObserver(() => this.resize()); ro.observe(spec); ro.observe(wf);
  }
  resize() {
    const dpr = Math.min(2, devicePixelRatio || 1);
    this.dpr = dpr;
    this.spec.width = Math.round(this.spec.clientWidth * dpr); this.spec.height = Math.round(this.spec.clientHeight * dpr);
    const h = Math.round(this.wf.clientHeight);
    if (h && this.wf.height !== h) { // changing the height erases the canvas: keep the history
      let old = null;
      if (this.wfW) { old = document.createElement("canvas"); old.width = this.wf.width; old.height = this.wf.height; old.getContext("2d").drawImage(this.wf, 0, 0); }
      this.wf.height = h;
      if (old) { this.wctx.fillStyle = "#000"; this.wctx.fillRect(0, 0, this.wf.width, h); this.wctx.drawImage(old, 0, 0); }
    }
    this.dirty = true;
  }
  // ventana visible. shift = desplazamiento (en bins) entre lo que pide el usuario y lo que manda la Pi
  view() {
    const f = this.frame; if (!f) return null;
    const z = this.opts.zoom ? this.opts.zoom() : 1;
    const n = f.bins.length, vis = Math.max(16, Math.floor(n / z));
    const wc = this.opts.center ? this.opts.center() : null, want = wc != null ? wc : f.center;
    const shift = (want - f.center) / f.span * n;
    let mid = n / 2 + shift;
    if (z > 1 && this.opts.focus) mid = (this.opts.focus() - (f.center - f.span / 2)) / f.span * n;
    let i0 = Math.round(mid - vis / 2);
    if (z > 1 || !this.opts.center) i0 = Math.max(0, Math.min(n - vis, i0));
    const span = f.span * vis / n;
    return { i0, i1: i0 + vis, n, span, lo: f.center - f.span / 2 + f.span * i0 / n };
  }
  push(center, span, bins, noRow) {
    if (this.opts.auto) { // nivel automatico suave: suelo (percentil 20) y pico de cada barrido
      const s = Array.from(bins).sort((a, b) => a - b), fl = DBMIN + s[Math.floor(s.length * .2)] * DBSTEP, pk = DBMIN + s[s.length - 1] * DBSTEP;
      const ref = pk + 6, range = Math.max(25, ref - fl + 8), k = this.lv.init ? .25 : 1;
      this.lv.ref += (ref - this.lv.ref) * k; this.lv.range += (range - this.lv.range) * k; this.lv.init = true;
    }
    const moved = !this.frame || this.frame.center !== center || this.frame.span !== span || this.frame.bins.length !== bins.length;
    this.frame = { center, span, bins };
    if (moved || !this.disp) this.disp = Float32Array.from(bins);
    if (this.opts.maxHold && this.opts.maxHold()) {
      if (!this.peak || moved) this.peak = Float32Array.from(bins);
      else for (let i = 0; i < bins.length; i++) if (bins[i] > this.peak[i]) this.peak[i] = bins[i];
    } else if (this.opts.peak && this.opts.peak()) {
      if (!this.peak || moved) this.peak = Float32Array.from(bins);
      else for (let i = 0; i < bins.length; i++) this.peak[i] = Math.max(bins[i], this.peak[i] - 0.25);
    } else this.peak = null;
    if (!noRow) this.waterfallRow();
    this.dirty = true;
  }
  waterfallRow() {
    const f = this.frame, z = this.opts.zoom ? this.opts.zoom() : 1;
    const n = f.bins.length, w = Math.max(16, Math.floor(n / z));
    let i0 = Math.round(n / 2 - w / 2);
    if (z > 1 && this.opts.focus) i0 = Math.max(0, Math.min(n - w, Math.round((this.opts.focus() - (f.center - f.span / 2)) / f.span * n - w / 2)));
    const lo = f.center - f.span / 2 + f.span * i0 / n, span = f.span * w / n;
    const c = this.wctx, H = this.wf.height;
    if (this.wfW !== w || this.wfSpan !== span) {
      this.wf.width = w; this.wfW = w; this.wfSpan = span; c.fillStyle = "#000"; c.fillRect(0, 0, w, H); this.row = c.createImageData(w, 1); this.wfLo = lo;
    } else if (this.wfLo !== lo) { // la Pi se ha movido: desplaza la historia para que siga alineada
      const dx = Math.round((this.wfLo - lo) / span * w);
      if (Math.abs(dx) < w) { c.drawImage(this.wf, dx, 0); c.fillStyle = "#000"; dx > 0 ? c.fillRect(0, 0, dx, H) : c.fillRect(w + dx, 0, -dx, H); }
      else { c.fillStyle = "#000"; c.fillRect(0, 0, w, H); }
      this.wfLo = lo;
    }
    c.drawImage(this.wf, 0, 0, w, H - 1, 0, 1, w, H - 1);
    const low = this.lv.ref - this.lv.range, sc = 255 / this.lv.range, d = this.row.data, b = f.bins;
    for (let i = 0; i < w; i++) {
      const db = DBMIN + b[i0 + i] * DBSTEP; let k = ((db - low) * sc) | 0; k = k < 0 ? 0 : k > 255 ? 255 : k;
      d[i * 4] = LUT[k * 4]; d[i * 4 + 1] = LUT[k * 4 + 1]; d[i * 4 + 2] = LUT[k * 4 + 2]; d[i * 4 + 3] = 255;
    }
    c.putImageData(this.row, 0, 0);
  }
  draw() {
    const f = this.frame; if (!f) return;
    // animacion: la traza se acerca al ultimo frame a 60 fps
    const disp = this.disp, b = f.bins; let moving = false;
    for (let i = 0; i < b.length; i++) { const d = b[i] - disp[i]; if (d > 0.6 || d < -0.6) { disp[i] += d * 0.5; moving = true; } else disp[i] = b[i]; }
    const v = this.view();
    // cascada: desplazamiento optimista mientras la Pi se pone al dia
    const wantLo = v.lo, px = this.wfLo != null && this.wfSpan ? (this.wfLo - wantLo) / this.wfSpan * this.wf.clientWidth : 0;
    const tr = Math.abs(px) > 0.5 && Math.abs(px) < this.wf.clientWidth ? `translateX(${px.toFixed(1)}px)` : "";
    if (this.wf.style.transform !== tr) this.wf.style.transform = tr;
    if (!this.dirty && !moving && !this._wasShift && !px) return;
    this._wasShift = !!px; this.dirty = false;
    const c = this.sctx, W = this.spec.width, H = this.spec.height, dpr = this.dpr;
    c.fillStyle = "#070908"; c.fillRect(0, 0, W, H);
    const L = this.lv, top = L.ref, lo = L.ref - L.range, plotH = H - 18 * dpr, yOf = db => (top - db) / L.range * plotH;
    c.font = `600 ${11 * dpr}px "Avenir Next Condensed","Roboto Condensed","sans-serif-condensed","Bahnschrift",sans-serif`; c.textBaseline = "top"; c.lineWidth = 1;
    let dStep = 10; for (const st of [10, 20, 30, 40, 50]) { dStep = st; if (st / L.range * plotH >= 17 * dpr) break; }
    c.strokeStyle = "#18201b"; c.fillStyle = "#6c705f";
    for (let db = Math.ceil(lo / dStep) * dStep; db <= top; db += dStep) { const y = Math.round(yOf(db)) + .5; c.beginPath(); c.moveTo(0, y); c.lineTo(W, y); c.stroke(); if (y < plotH - 13 * dpr) c.fillText(db, 4 * dpr, y + 2); }
    const fs = niceStep(v.span, W / dpr);
    c.textAlign = "center";
    for (let fr = Math.ceil(v.lo / fs) * fs; fr <= v.lo + v.span; fr += fs) {
      const x = Math.round((fr - v.lo) / v.span * W) + .5; c.strokeStyle = "#18201b"; c.beginPath(); c.moveTo(x, 0); c.lineTo(x, plotH); c.stroke();
      c.fillStyle = "#9b9479"; c.fillText(fmtAxis(fr, fs), x, H - 13 * dpr);
    }
    c.textAlign = "left";
    if (this.opts.vfo) {
      const o = this.opts.vfo(); if (o) {
        const x = (o.f - v.lo) / v.span * W, bw = o.bw / v.span * W;
        c.fillStyle = "rgba(139,224,122,.10)"; c.fillRect(x - (o.side === "U" ? 0 : o.side === "L" ? bw : bw / 2), 0, bw, plotH);
        c.strokeStyle = "rgba(139,224,122,.95)"; c.beginPath(); c.moveTo(Math.round(x) + .5, 0); c.lineTo(Math.round(x) + .5, plotH); c.stroke();
      }
    }
    if (this.opts.marks) { // canales con actividad que ha visto el buscador
      const mk = this.opts.marks() || [];
      for (const f of mk) {
        const x = (f - v.lo) / v.span * W; if (x < 0 || x > W) continue;
        c.fillStyle = "rgba(143,184,232,.10)"; c.fillRect(x - 3 * dpr, 0, 6 * dpr, plotH);
        c.fillStyle = "#8fb8e8"; c.beginPath(); c.moveTo(x - 5 * dpr, 0); c.lineTo(x + 5 * dpr, 0); c.lineTo(x, 7 * dpr); c.closePath(); c.fill();
      }
    }
    const n = v.i1 - v.i0, N = b.length, pts = new Float32Array(W), floorY = plotH;
    for (let x = 0; x < W; x++) {
      const a = v.i0 + Math.floor(x * n / W), z = Math.max(a + 1, v.i0 + Math.floor((x + 1) * n / W)); let m = -1;
      for (let i = Math.max(0, a); i < Math.min(N, z); i++) if (disp[i] > m) m = disp[i];
      pts[x] = m < 0 ? floorY : Math.max(0, Math.min(plotH, yOf(DBMIN + m * DBSTEP)));
    }
    const g = c.createLinearGradient(0, 0, 0, plotH); g.addColorStop(0, "rgba(255,196,96,.40)"); g.addColorStop(.5, "rgba(255,177,59,.16)"); g.addColorStop(1, "rgba(255,177,59,0)");
    c.beginPath(); c.moveTo(0, plotH); for (let x = 0; x < W; x++) c.lineTo(x, pts[x]); c.lineTo(W, plotH); c.closePath(); c.fillStyle = g; c.fill();
    c.beginPath(); for (let x = 0; x < W; x++) x ? c.lineTo(x, pts[x]) : c.moveTo(x, pts[x]);
    c.shadowColor = "rgba(255,177,59,.6)"; c.shadowBlur = 6 * dpr; c.strokeStyle = "#ffc76e"; c.lineWidth = 1.3 * dpr; c.stroke(); c.shadowBlur = 0;
    if (ui.bands) this.drawBands(c, v, W, plotH, dpr);
    if (this.peak) {
      c.beginPath();
      for (let x = 0; x < W; x++) { const i = v.i0 + Math.floor(x * n / W); const y = i < 0 || i >= N ? plotH : Math.max(0, Math.min(plotH, yOf(DBMIN + this.peak[i] * DBSTEP))); x ? c.lineTo(x, y) : c.moveTo(x, y); }
      c.strokeStyle = "rgba(236,230,216,.55)"; c.lineWidth = 1 * dpr; c.stroke();
    }
    if (this.cursor != null) {
      const x = (this.cursor - v.lo) / v.span * W; c.strokeStyle = "#ece6d8"; c.setLineDash([4 * dpr, 4 * dpr]);
      c.beginPath(); c.moveTo(x, 0); c.lineTo(x, plotH); c.stroke(); c.setLineDash([]);
    }
  }
  drawBands(c, v, W, plotH, dpr) {
    c.textAlign = "center";
    for (const [name, a, b, kind] of BAND_PLAN) {
      const x0 = Math.max(0, (a * 1e6 - v.lo) / v.span * W), x1 = Math.min(W, (b * 1e6 - v.lo) / v.span * W);
      if (x1 <= 0 || x0 >= W || x1 - x0 < 2) continue;
      c.fillStyle = BAND_COLOR[kind]; c.fillRect(x0, plotH - 3 * dpr, x1 - x0, 3 * dpr);
      const label = t(name), w = c.measureText(label).width;
      if (w + 12 * dpr > x1 - x0) continue;
      const x = (x0 + x1) / 2;
      c.fillStyle = "rgba(7,9,8,.72)"; c.fillRect(x - w / 2 - 4 * dpr, plotH - 18 * dpr, w + 8 * dpr, 14 * dpr);
      c.fillStyle = BAND_COLOR[kind]; c.fillText(label, x, plotH - 16 * dpr);
    }
    c.textAlign = "left";
  }
  freqAt(clientX) {
    const r = this.spec.getBoundingClientRect(), v = this.view(); if (!v) return null;
    return v.lo + (clientX - r.left) / r.width * v.span;
  }
  dbAt(f) {
    const fr = this.frame; if (!fr) return null; const n = fr.bins.length;
    const i = Math.round((f - (fr.center - fr.span / 2)) / fr.span * n); if (i < 0 || i >= n) return null;
    let m = 0; for (let k = Math.max(0, i - 2); k <= Math.min(n - 1, i + 2); k++) m = Math.max(m, fr.bins[k]);
    return DBMIN + m * DBSTEP;
  }
  autoRange() {
    const f = this.frame; if (!f) return; const v = this.view();
    const arr = Array.from(f.bins.slice(Math.max(0, v.i0), Math.min(f.bins.length, v.i1))).sort((a, b) => a - b);
    const floor = DBMIN + arr[Math.floor(arr.length * .2)] * DBSTEP, peak = DBMIN + arr[arr.length - 1] * DBSTEP;
    ui.ref = Math.ceil((peak + 8) / 5) * 5; ui.range = Math.max(30, Math.ceil((ui.ref - floor + 12) / 5) * 5);
    LS.set("ref", ui.ref); LS.set("range", ui.range); $("#ref").value = ui.ref; $("#range").value = ui.range; this.dirty = true;
  }
}
function fmtAxis(f, st) { const d = st >= 1e6 ? 0 : st >= 1e5 ? 1 : st >= 1e4 ? 2 : st >= 1e3 ? 3 : 4; if (f >= 1e9) return (f / 1e9).toFixed(d + 3 > 6 ? 6 : d + 3).replace(/0+$/, "").replace(/\.$/, "") + "G"; return (f / 1e6).toFixed(d) + ""; }

/* what each part of the spectrum is for (MHz, ITU Region 1). Only informative. */
const BAND_COLOR = { bc: "#8fb8e8", ham: "#8be07a", ism: "#ffb13b", sci: "#d9a5e8" };
const BAND_PLAN = [
  ["Medium wave", .5265, 1.6065, "bc"], ["Amateur 160 m", 1.81, 2, "ham"], ["Amateur 80 m", 3.5, 3.8, "ham"], ["Shortwave 49 m", 5.9, 6.2, "bc"],
  ["Amateur 40 m", 7, 7.2, "ham"], ["Shortwave 41 m", 7.2, 7.45, "bc"], ["Shortwave 31 m", 9.4, 9.9, "bc"], ["Amateur 30 m", 10.1, 10.15, "ham"],
  ["Shortwave 25 m", 11.6, 12.1, "bc"], ["Shortwave 22 m", 13.57, 13.87, "bc"], ["Amateur 20 m", 14, 14.35, "ham"], ["Shortwave 19 m", 15.1, 15.8, "bc"],
  ["Shortwave 16 m", 17.48, 17.9, "bc"], ["Amateur 17 m", 18.068, 18.168, "ham"], ["Amateur 15 m", 21, 21.45, "ham"], ["Shortwave 13 m", 21.45, 21.85, "bc"],
  ["Amateur 12 m", 24.89, 24.99, "ham"], ["Amateur 10 m", 28, 29.7, "ham"], ["Amateur 6 m", 50, 52, "ham"], ["FM radio", 87.5, 108, "bc"],
  ["Weather satellites", 137, 138, "sci"], ["Amateur 2 m", 144, 146, "ham"], ["DAB digital radio", 174, 240, "bc"], ["Amateur 70 cm", 430, 440, "ham"],
  ["ISM 868", 863, 870, "ism"], ["ADS-B aircraft", 1089, 1091, "sci"], ["Amateur 23 cm", 1240, 1300, "ham"], ["Hydrogen line", 1420, 1421, "sci"],
  ["WiFi / Bluetooth", 2400, 2483.5, "ism"], ["WiFi 5 GHz", 5150, 5875, "ism"]];

const radio = new Scope($("#spec"), $("#wf"), {
  zoom: () => ui.zoom, center: () => S ? S.center : null, focus: () => S ? S.freq : 0, peak: () => ui.peak,
  marks: () => HUNT.on && !HUNT.hit ? HUNT.cands : null,
  vfo: () => S && S.mode !== "RAW" ? { f: S.freq, bw: S.mode === "WFM" ? (S.bw.WFM || 180000) : (S.bw[S.mode] || 10000), side: S.mode === "USB" ? "U" : S.mode === "LSB" ? "L" : "C" } : S ? { f: S.freq, bw: 0 } : null,
});
const sweep = new Scope($("#sspec"), $("#swf"), { maxHold: () => ui.swMax, auto: true, levels: { ref: -20, range: 60 } });
(function loop() { radio.draw(); sweep.draw(); requestAnimationFrame(loop); })();

/* ------------------------------------------------------------------ audio */
const audio = {
  ctx: null, gain: null, next: 0, on: false, el: null,
  enable() {
    if (!this.ctx) {
      const AC = window.AudioContext || window.webkitAudioContext; this.ctx = new AC({ latencyHint: "playback" });
      this.gain = this.ctx.createGain(); this.gain.connect(this.ctx.destination); this.setVol($("#vol").value);
      // iOS: un <audio> en bucle saca Web Audio del canal "timbre" (que respeta el interruptor de silencio)
      this.el = document.createElement("audio"); this.el.loop = true; this.el.setAttribute("playsinline", "");
      this.el.src = "data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQAAAAA=";
    }
    this.el.play().catch(() => {}); this.ctx.resume(); this.on = true; this.next = 0;
    this.meta();
  },
  meta() { // what the phone shows on the lock screen
    if (!("mediaSession" in navigator) || !this.on) return;
    navigator.mediaSession.metadata = new MediaMetadata({ title: (RDS && RDS.ps) || "AetherDeck", artist: (RDS && RDS.rt) || (S ? fmtHz(S.freq) + " " + S.mode : "") });
  },
  disable() { this.on = false; if (this.el) this.el.pause(); if (this.ctx) this.ctx.suspend(); },
  setVol(v) { if (this.gain) this.gain.gain.value = (v / 100) ** 2 * 1.5; },
  push(sr, pcm) {
    if (!this.on || !this.ctx) return;
    const ctx = this.ctx, n = pcm.length, buf = ctx.createBuffer(1, n, Math.round(sr)), ch = buf.getChannelData(0);
    for (let i = 0; i < n; i++) ch[i] = pcm[i] / 32768;
    const now = ctx.currentTime;
    if (this.next < now + 0.02) this.next = now + 0.15;          // arranque / hueco: prebuffer
    if (this.next - now > 0.8) return;                            // demasiado retraso: descarta
    const src = ctx.createBufferSource(); src.buffer = buf; src.connect(this.gain); src.start(this.next); this.next += buf.duration;
  },
};

/* ------------------------------------------------------------------ ws */
let wsDelay = 500;
function connect() {
  ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
  ws.binaryType = "arraybuffer";
  ws.onopen = () => { wsDelay = 500; $("#conn").classList.add("hidden"); send({ cmd: "hello" }); if (audio.on) send({ cmd: "audio", on: true }); };
  ws.onclose = () => { $("#conn").classList.remove("hidden"); setTimeout(connect, wsDelay); wsDelay = Math.min(5000, wsDelay * 1.6); };
  ws.onmessage = ev => {
    if (typeof ev.data !== "string") return onBinary(ev.data);
    const m = JSON.parse(ev.data);
    switch (m.t) {
      case "state": onState(m); break;
      case "caps": CAPS = m.caps; renderCaps(); break;
      case "meter": onMeter(m); break;
      case "toast": toast(m.text, m.level); break;
      case "log": addLog(tr(m.text)); break;
      case "decode": addDecode(m.d, true); break;
      case "ism": addIsm(m.d, true); break;
      case "sys": onSys(m); break;
      case "rds": RDS = m.rds; renderRds(); break;
      case "scan": onScan(m); break;
      case "hunt": HUNT = { on: m.on, hit: m.hit, info: m.info, band: m.band, cands: m.cands || [], stats: m.stats || {} };
        if (S && !dragging) { S.freq = m.freq; S.center = m.center; S.mode = m.mode; radio.dirty = true; renderFreq(); renderMode(); }
        renderHunt(); break;
      case "hunt_log": HLOG = m.items || []; renderHuntLog(); break;
      case "ident": AUTO = { on: m.on, what: m.what, detail: m.detail }; renderHunt(); break;
      case "history": HLOG = m.hunt_log || []; renderHuntLog();
        // it comes again after every reconnection: start from empty lists or everything would be repeated
        clearIsm(); decQ.mm = []; $("#mm-out").textContent = ""; $("#logs").textContent = "";
        m.ism.forEach(e => addIsm(e, false)); m.decodes.forEach(d => addDecode(d, false)); m.logs.forEach(l => addLog(tr(l.text), l.ts)); break;
    }
  };
}
function onBinary(buf) {
  const dv = new DataView(buf), type = dv.getUint8(0);
  if (type === 1 || type === 3 || type === 4) {
    const span = dv.getFloat32(4, true), center = dv.getFloat64(8, true), bins = new Uint8Array(buf, 16);
    if (type === 1) radio.push(center, span, bins); else sweep.push(center, span, bins, type === 4);
  } else if (type === 2) audio.push(dv.getFloat32(4, true), new Int16Array(buf, 8));
}

/* ------------------------------------------------------------------ state -> UI */
function setIfIdle(el, v) { if (el && document.activeElement !== el && !el._drag) el.value = v; }
function onState(m) {
  if (S && (dragging || Date.now() - lastTouch < 400)) { m.s.freq = S.freq; m.s.center = S.center; }
  if (m.now) SKEW = m.now - Date.now() / 1000; // reloj de la Pi frente al de este dispositivo
  S = m.s; JOB = m.job; DEVICES = m.devices; if (m.caps !== undefined) CAPS = m.caps; if (m.scan) SCAN = m.scan;
  if (JSON.stringify(m.rds) !== JSON.stringify(RDS)) { RDS = m.rds; renderRds(); }
  if (m.hunt) HUNT = { cands: [], stats: {}, ...m.hunt }; if (m.auto) AUTO = m.auto; renderHunt();
  if (!onState.once) { onState.once = true; buildStatic(m); }
  $$("#hunt-bands .chip").forEach(c => c.classList.toggle("on", (S.hunt_bands || []).includes(c.dataset.hb)));
  setIfIdle($("#hunt-hold"), String(Math.round(S.hunt_hold ?? 8)));
  const dev = DEVICES.find(d => d.supported) || DEVICES[0];
  const pill = $("#devpill"); pill.classList.toggle("ok", !!(dev && dev.supported)); pill.classList.toggle("live", !!JOB);
  $("#devname").textContent = dev ? tr(dev.name) + (JOB ? " · " + t({ rx: "listening", sweep: "sweeping", ism: "sensors" }[JOB.kind] || JOB.kind) : " · " + t("off")) + (dev.supported ? "" : " (" + tr(dev.note || "no driver") + ")") : t("No SDR");
  const rb = $("#runbtn"); rb.disabled = !(dev && dev.supported) && !JOB; rb.textContent = JOB ? t("Stop") : t("Start"); rb.classList.toggle("stop", !!JOB);
  renderStatusTags(); renderScan();
  setIfIdle($("#scan-hold"), String(S.scan_hold ?? 3));
  $("#nodev").classList.toggle("hidden", !!(dev && dev.supported));
  renderFreq(); renderMode();
  setIfIdle($("#sq"), S.squelch); $("#sq-out").textContent = S.squelch <= -150 ? t("open") : S.squelch + " dB";
  setIfIdle($("#fft"), S.fft); setIfIdle($("#fps"), S.fps); setIfIdle($("#ppm"), S.ppm);
  setIfIdle($("#nsq"), S.nsq); $("#nsq-out").textContent = nsqTxt(S.nsq); $("#voicef").checked = !!S.voicef;
  $("#dcblock").checked = S.dcblock; $("#autostart").checked = S.autostart; setIfIdle($("#idle"), S.idle_stop);
  const drv = dev ? dev.kind : "hackrf";
  $$("#sweep-presets [data-hack]").forEach(c => c.classList.toggle("hidden", drv === "rtlsdr"));
  const rates = (m.rates[drv] || []); const srSel = $("#sr");
  if (srSel._drv !== drv) { srSel._drv = drv; srSel.innerHTML = rates.map(r => `<option value="${r}">${(r / 1e6).toFixed(3).replace(/\.?0+$/, "")} MS/s${r > m.demod_max ? " (" + t("spectrum only") + ")" : ""}</option>`).join(""); }
  setIfIdle(srSel, S.sr[drv]);
  $("#sr-tag").textContent = JOB && JOB.kind === "rx" && JOB.fs ? (JOB.fs / 1e6).toFixed(2) + " MS/s" + (JOB.demod ? "" : " · " + t("no audio")) : "";
  renderBookmarks(); renderRec(); renderCaps();
  // barrido / ism
  setIfIdle($("#sw-a"), S.sweep.start); setIfIdle($("#sw-b"), S.sweep.stop); setIfIdle($("#sw-bin"), S.sweep.bin);
  setIfIdle($("#ism-f"), S.ism.freqs); setIfIdle($("#ism-sr"), S.ism.sr);
  const swOn = !!(JOB && JOB.kind === "sweep"), tg = $("#sw-toggle");
  tg.classList.toggle("on", swOn); tg.textContent = swOn ? "■ " + t("Stop") : "▶ " + t("Sweep");
  $("#sw-lbl").textContent = `${+S.sweep.start} – ${+S.sweep.stop} MHz`;
  $("#sw-st").textContent = swOn ? (JOB.sweeps_per_s ? t("sweeping · {n} /s", { n: JOB.sweeps_per_s }) : t("sweeping…")) : t("stopped · tap to change");
  $("#ism-start").classList.toggle("rec", !!(JOB && JOB.kind === "ism"));
  $("#mm-start").classList.toggle("rec", !!(JOB && JOB.mm));
  setPill("#mm-pill", JOB && JOB.mm ? t("running") : null);
  $$("#mm-decs .chip").forEach(c => c.classList.toggle("on", S.mm.includes(c.dataset.d)));
}
function renderRds() {
  const on = !!(RDS && (RDS.ps || RDS.rt)); $("#rds").classList.toggle("hidden", !on);
  $("#rds-ps").textContent = on ? RDS.ps : ""; $("#rds-pty").textContent = on ? t(RDS.pty) : ""; $("#rds-rt").textContent = on ? RDS.rt : "";
  audio.meta();
}
function setPill(sel, txt) { const p = $(sel); p.textContent = txt || t("stopped"); p.classList.toggle("on", !!txt); }
function renderStatusTags() {
  if (!S) return;
  const rec = JOB && (JOB.iq || JOB.wav);
  $("#rec-tag").classList.toggle("hidden", !rec);
  const st = $("#scan-tag"); st.classList.toggle("hidden", !SCAN.on); st.classList.toggle("hit", !!SCAN.hit);
  const b = SCAN.cur != null && S.bookmarks[SCAN.cur];
  st.textContent = SCAN.on ? (SCAN.hit ? "⏸ " : "⟳ ") + (b ? tr(b.name) : t("scan")) : "";
}
function renderScan() {
  const on = !!SCAN.on, btn = $("#scan-btn");
  btn.classList.toggle("on", on);
  $("#scan-lbl").textContent = on ? (SCAN.hit ? t("Listening · tap to stop") : t("Searching… · tap to stop")) : t("Scan memories");
  $("#scan-skip").disabled = !on;
}
function renderHunt() {
  const hb = $("#hunt-btn"), ab = $("#auto-btn");
  hb.classList.toggle("on", HUNT.on && !HUNT.hit); hb.classList.toggle("hit", HUNT.on && HUNT.hit);
  $("#hunt-lbl").textContent = !HUNT.on ? t("Find people talking") : HUNT.hit ? t("Listening  ■ stop") : t("Searching…  ■ stop");
  ab.classList.toggle("on", AUTO.on); $("#auto-lbl").textContent = AUTO.on ? "Auto ✓" : "Auto";
  const strip = $("#infostrip"), show = HUNT.on || AUTO.on;
  strip.classList.toggle("hidden", !show); strip.classList.toggle("hit", HUNT.on && HUNT.hit);
  strip.classList.toggle("dig", !!(AUTO.on && AUTO.what && /digital/i.test(AUTO.what)));
  $("#hunt-skip").classList.toggle("hidden", !(HUNT.on && HUNT.hit));
  let main = "", sub = "";
  if (HUNT.on) { main = HUNT.hit ? "🗣 " + tr(HUNT.info) : tr(HUNT.info) || t("Searching…"); sub = HUNT.hit ? t("When they stop talking it keeps searching on its own") : t("It only stops for real voice (not noise or data)"); }
  if (AUTO.on) { const id = (AUTO.what ? "🔍 " + tr(AUTO.what) : "🔍 " + t("Analysing…")) + (AUTO.detail ? " — " + tr(AUTO.detail) : ""); if (HUNT.on) sub = id; else { main = AUTO.what ? "🔍 " + tr(AUTO.what) : "🔍 " + t("Identifying what you hear…"); sub = tr(AUTO.detail) || t("Listening to work out what it is"); } }
  $("#info-main").textContent = main; $("#info-sub").textContent = sub;
  const st = HUNT.stats || {};
  $("#hunt-stats").textContent = HUNT.on && st.wps ? "⚡ " + t("{w} windows/s · full round {c} s · {n} windows", { w: st.wps.toFixed(1), c: st.cycle < 1 ? "< 1" : "≈ " + Math.round(st.cycle), n: st.windows }) + (st.hits ? " · " + t("{n} found", { n: st.hits }) : "") : "";
  $("#hunt-save").classList.toggle("hidden", !(HUNT.on && HUNT.hit));
  if (HUNT.hit && !renderHunt._hit) { if (navigator.vibrate) navigator.vibrate([70, 50, 70]); if (document.hidden && audio.on) document.title = "🗣 " + (tr(HUNT.info) || "AetherDeck"); }
  if (!HUNT.hit && renderHunt._hit) document.title = "AetherDeck";
  renderHunt._hit = !!HUNT.hit; radio.dirty = true;
  wakeLock(HUNT.on || AUTO.on || SCAN.on);
  if (strip._shown !== show) { strip._shown = show; requestAnimationFrame(() => radio.resize()); }
}
// la pantalla no se apaga mientras busca (movil)
let _wl = null;
async function wakeLock(on) {
  try {
    if (on && !_wl && !document.hidden && navigator.wakeLock) { _wl = await navigator.wakeLock.request("screen"); _wl.addEventListener("release", () => { _wl = null; }); }
    else if (!on && _wl) { const w = _wl; _wl = null; w.release(); }
  } catch { _wl = null; }
}
if ("mediaSession" in navigator) {
  try {
    navigator.mediaSession.setActionHandler("nexttrack", () => HUNT.on ? send({ cmd: "hunt_skip" }) : seek(1));
    navigator.mediaSession.setActionHandler("previoustrack", () => seek(-1));
    navigator.mediaSession.setActionHandler("pause", () => $("#audiobtn").click());
    navigator.mediaSession.setActionHandler("play", () => $("#audiobtn").click());
  } catch {}
}
function soundOn() { if (!audio.on) { audio.enable(); send({ cmd: "audio", on: true }); $("#audiobtn").classList.add("on"); } }
$("#hunt-btn").onclick = () => {
  const want = !HUNT.on;
  if (want) { soundOn(); HUNT = { on: true, hit: false, info: "Starting…" }; renderHunt(); }
  send({ cmd: "hunt", on: want });
};
$("#auto-btn").onclick = () => { if (!AUTO.on) soundOn(); send({ cmd: "auto", on: !AUTO.on }); };
$("#hunt-skip").onclick = () => send({ cmd: "hunt_skip" });
$("#hunt-save").onclick = () => S && saveMemory(S.freq, S.mode, S.bw[S.mode], (HUNT.band ? HUNT.band + " " : "") + (S.freq / 1e6).toFixed(4));
$("#hunt-bands").addEventListener("click", e => {
  const c = e.target.closest("[data-hb]"); if (!c || !S) return;
  const on = new Set(S.hunt_bands || []); on.has(c.dataset.hb) ? on.delete(c.dataset.hb) : on.add(c.dataset.hb);
  if (!on.size) return toast("Keep at least one band", "warn");
  S.hunt_bands = [...on]; c.classList.toggle("on"); send({ cmd: "hunt_bands", value: S.hunt_bands });
});
$("#hunt-hold").onchange = e => send({ cmd: "hunt_hold", value: +e.target.value });
$("#hunt-clear").onclick = () => send({ cmd: "hunt_clear" });
$("#hunt-log").addEventListener("click", e => {
  const g = e.target.closest("[data-hgo]"), s = e.target.closest("[data-hsave]");
  if (g) { soundOn(); send({ cmd: "hunt_go", f: +g.dataset.hgo }); }
  if (s) { const h = HLOG[+s.dataset.hsave]; if (h) saveMemory(h.f, h.mode, h.bw, h.band + " " + (h.f / 1e6).toFixed(4)); }
});
// atajos de teclado (ordenador)
document.addEventListener("keydown", e => {
  if (e.target.closest("input,select,textarea,#term,dialog") || e.ctrlKey || e.metaKey || e.altKey || !S) return;
  const k = e.key;
  if (k === "ArrowRight" || k === "ArrowLeft") { tune(S.freq + (k === "ArrowRight" ? step : -step)); }
  else if (k === "ArrowUp" || k === "ArrowDown") { const opts = $$("#step option").map(o => +o.value), i = opts.indexOf(step); setStep(opts[Math.max(0, Math.min(opts.length - 1, i + (k === "ArrowUp" ? 1 : -1)))]); }
  else if (k === " ") $("#audiobtn").click();
  else if (k === "h" || k === "H") $("#hunt-btn").click();
  else if ((k === "n" || k === "N") && HUNT.on) send({ cmd: "hunt_skip" });
  else if (k === "a" || k === "A") $("#auto-btn").click();
  else if (k === "f" || k === "F") $("#freq-edit").click();
  else if (k === "PageUp" || k === "PageDown") seek(k === "PageUp" ? 1 : -1);
  else return;
  e.preventDefault();
});
function onScan(m) {
  SCAN = { on: m.on, cur: m.cur, hit: m.hit };
  if (S && !dragging) { S.freq = m.freq; S.center = m.center; S.mode = m.mode; radio.dirty = true; renderFreq(); renderMode(); }
  renderScan(); renderStatusTags(); if (S) renderBookmarks();
}
function buildStatic(m) {
  $("#modes").innerHTML = m.modes.map(x => `<button data-mode="${x}"><b>${x}</b><small>${t(MODE_INFO[x] || "")}</small></button>`).join("");
  $("#mm-decs").innerHTML = m.mm_decoders.map(d => `<button class="chip" data-d="${d}">${d}</button>`).join("");
  $("#about").textContent = "AetherDeck v" + m.version;
  const mhz = f => (f / 1e6).toFixed(f < 1e8 ? 2 : 1).replace(/\.0$/, "");
  $("#hunt-bands").innerHTML = (m.hunt_list || []).map(b => `<button class="chip" data-hb="${esc(b.name)}"><b>${esc(tr(b.name))}</b><small>${mhz(b.lo)}–${mhz(b.hi)} · ${b.mode}</small></button>`).join("");
}
function ago(s) { return s < 60 ? t("now") : s < 3600 ? t("{n} min ago", { n: Math.round(s / 60) }) : t("{n} h ago", { n: Math.round(s / 3600) }); }
function renderHuntLog() {
  const el = $("#hunt-log"), now = Date.now() / 1000 + SKEW;
  el.innerHTML = HLOG.length ? HLOG.map((h, i) => {
    const live = HUNT.hit && i === 0 && !h.dur;
    return `<div class="hl${live ? " live" : ""}" data-hf="${h.f}"><div class="hf"><b>${(h.f / 1e6).toFixed(4)}</b><small>MHz · ${esc(h.mode)}</small></div>` +
      `<div class="hm"><span>${esc(tr(h.band))}</span><small>${live ? "🔊 " + t("talking now") : ago(now - h.t1) + (h.dur ? ` · ${Math.round(h.dur)} s` : "")}${h.db > -150 ? ` · ${Math.round(h.db)} dB` : ""}</small></div>` +
      `<button class="mini" data-hgo="${h.f}">▶</button><button class="mini ghost" data-hsave="${i}">★</button></div>`;
  }).join("") : `<p class="dim small">${t("Nothing yet. Press “Find people talking”: every conversation it finds shows up here so you can go back to it with one tap.")}</p>`;
  const n = HLOG.length, hc = $("#hunt-count"); hc.textContent = n; hc.classList.toggle("hidden", !n);
}
function saveMemory(f, mode, bw, name) {
  if (!S) return;
  if (S.bookmarks.some(b => Math.abs(b.freq - f) < 1)) return toast("Already in Memories", "warn");
  send({ cmd: "bookmarks", value: [...S.bookmarks, { name: name || fmtHz(f, true) + " " + mode, freq: f, mode, bw: bw || 0 }] });
  toast("★ Saved to Memories", "ok", 1800);
}
/* display de 7 segmentos: cada digito es un SVG con los 7 segmentos, encendidos o en fantasma */
const SEG_POLY = (() => {
  const h = (y, a, b) => `${a},${y} ${a + 5},${y - 5} ${b - 5},${y - 5} ${b},${y} ${b - 5},${y + 5} ${a + 5},${y + 5}`;
  const v = (x, a, b) => `${x},${a} ${x + 5},${a + 5} ${x + 5},${b - 5} ${x},${b} ${x - 5},${b - 5} ${x - 5},${a + 5}`;
  return { a: h(5, 7, 49), b: v(51, 7, 48), c: v(51, 52, 93), d: h(95, 7, 49), e: v(5, 52, 93), f: v(5, 7, 48), g: h(50, 7, 49) };
})();
const SEG_ON = { 0: "abcdef", 1: "bc", 2: "abged", 3: "abgcd", 4: "fgbc", 5: "afgcd", 6: "afgedc", 7: "abc", 8: "abcdefg", 9: "abfgcd" };
function segDigit(ch, blank) {
  const on = blank ? "" : SEG_ON[ch] || "";
  return `<svg viewBox="-1 -1 58 102" aria-hidden="true">${Object.keys(SEG_POLY).map(k => `<polygon points="${SEG_POLY[k]}"${on.includes(k) ? ' class="on"' : ""}/>`).join("")}</svg>`;
}
function renderFreq() {
  if (!S) return;
  const f = Math.round(S.freq), s = String(f).padStart(10, "0");
  let html = "", lead = true;
  for (let i = 0; i < 10; i++) {
    const place = 9 - i; if (s[i] !== "0" || place < 6) lead = false;
    html += `<span class="d${lead ? " lead" : ""}${10 ** place === step ? " sel" : ""}" data-p="${place}">${segDigit(s[i], lead)}</span>`;
    if (place === 9 || place === 6 || place === 3) html += `<span class="sep${lead ? " lead" : ""}"></span>`;
  }
  const el = $("#freq"); el.innerHTML = html + `<span class="u">Hz</span>`;
  el.setAttribute("aria-label", fmtHz(f));
}
function renderMode() {
  if (!S) return;
  $$("#modes button").forEach(b => b.classList.toggle("on", b.dataset.mode === S.mode));
  $("#mode-tag").textContent = S.mode;
  const bw = S.bw[S.mode] || 0, r = $("#bw");
  const lim = { WFM: [40000, 250000, 5000], NFM: [3000, 40000, 500], AM: [2000, 30000, 500], USB: [1000, 6000, 100], LSB: [1000, 6000, 100], RAW: [0, 0, 1] }[S.mode];
  r.min = lim[0]; r.max = lim[1]; r.step = lim[2]; r.disabled = S.mode === "RAW"; setIfIdle(r, bw);
  $("#bw-out").textContent = S.mode === "RAW" ? "—" : fmtHz(bw, true); $("#bw-tag").textContent = S.mode === "RAW" ? "" : fmtHz(bw, true);
  $("#step").value = String(step);
}
function onMeter(m) {
  const pct = Math.max(0, Math.min(100, (m.db + 130) / 130 * 100)); $("#mfill").style.width = pct + "%"; smNeedle(m.db);
  $("#mval").textContent = m.db.toFixed(1) + " dBFS" + (m.ovf ? ` · ovf ${m.ovf}` : "");
  const sg = $("#sig-tag"), act = !!m.act; if (sg._a !== act) { sg._a = act; sg.classList.toggle("on", act); sg.textContent = act ? t("● signal") : t("quiet"); }
  if (S) { $("#msq").style.left = Math.max(0, Math.min(100, (S.squelch + 130) / 130 * 100)) + "%"; smSquelch(S.squelch); }
  if (m.iq != null || m.wav != null) $("#rec-status").textContent = (m.iq != null ? `IQ: ${fmtBytes(m.iq)}  ` : "") + (m.wav != null && JOB && JOB.ar ? `Audio: ${(m.wav / JOB.ar).toFixed(0)} s` : "");
}
function renderCaps() {
  const g = $("#gains");
  if (!CAPS || !JOB || JOB.kind !== "rx") {
    if (g._k !== "none") { g._k = "none"; g.innerHTML = `<p class="dim">${t("Start the receiver to see the hardware controls.")}</p>`; $("#devset").innerHTML = `<p class="dim">—</p>`; $("#antennas").innerHTML = ""; $("#agc-wrap").classList.add("hidden"); $("#hwname").textContent = ""; }
    return;
  }
  const key = JSON.stringify(CAPS.gains.map(x => x.name)) + CAPS.driver;
  const stored = (S && S.gains[CAPS.driver]) || {};
  if (g._k !== key) {
    g._k = key;
    $("#hwname").textContent = CAPS.hw + (CAPS.info && CAPS.info.serial ? " · " + String(CAPS.info.serial).slice(-8) : "");
    const row = x => `<div class="sl"><label>${esc(x.name === "AMP" ? "Preamp" : x.name === "TUNER" ? t("Gain") : x.name)}</label><input type="range" data-gain="${esc(x.name)}" min="${x.min}" max="${x.max}" step="${x.step}"><output data-go="${esc(x.name)}"></output></div>`;
    const minor = CAPS.gains.filter(x => /^IF\d|^MIX/i.test(x.name)), main = CAPS.gains.filter(x => !minor.includes(x));
    g.innerHTML = main.map(row).join("") + (minor.length ? `<details class="ifs"><summary>${t("Internal stages")} (${minor.map(x => x.name).join(", ")})</summary>${minor.map(row).join("")}</details>` : "");
    $$("input[data-gain]", g).forEach(inp => {
      const out = $(`output[data-go="${inp.dataset.gain}"]`, g);
      const sendG = throttle(v => send({ cmd: "gain", name: inp.dataset.gain, value: v }), 150);
      inp.oninput = () => { inp._drag = true; out.textContent = inp.value + " dB"; sendG(+inp.value); };
      inp.onchange = () => { inp._drag = false; };
    });
    $("#agc-wrap").classList.toggle("hidden", !CAPS.agc);
    // ajustes genericos del dispositivo
    const ds = $("#devset");
    ds.innerHTML = CAPS.settings.length ? CAPS.settings.map(s => {
      const id = "ds-" + s.key; const tip = esc(s.desc || "");
      if (s.type === 0) return `<label class="tog" title="${tip}"><input type="checkbox" id="${id}" data-ds="${esc(s.key)}" ${String(s.value) === "true" ? "checked" : ""}><span>${esc(s.name)}</span></label>`;
      if (s.options && s.options.length) return `<label title="${tip}">${esc(s.name)}<select id="${id}" data-ds="${esc(s.key)}">${s.options.map(o => `<option ${o == s.value ? "selected" : ""}>${esc(o)}</option>`).join("")}</select></label>`;
      return `<label title="${tip}">${esc(s.name)}<input id="${id}" data-ds="${esc(s.key)}" value="${esc(s.value)}"></label>`;
    }).join("") : `<p class="dim">${t("This device has no extra settings.")}</p>`;
    $$("[data-ds]", ds).forEach(el => el.onchange = () => {
      if (/bias/i.test(el.dataset.ds) && el.checked && !confirm(t("This puts power on the antenna connector (for active LNAs). If your antenna does not support it you can damage something. Are you sure?"))) { el.checked = false; return; }
      send({ cmd: "devset", key: el.dataset.ds, value: el.type === "checkbox" ? String(el.checked) : el.value });
    });
    $("#antennas").innerHTML = CAPS.antennas.length > 1 ? `<label class="inline">${t("Antenna")} <select id="ant">${CAPS.antennas.map(a => `<option>${esc(a)}</option>`).join("")}</select></label>` : "";
    if ($("#ant")) $("#ant").onchange = e => send({ cmd: "antenna", value: e.target.value });
  }
  $$("input[data-gain]", g).forEach(inp => {
    const cur = stored[inp.dataset.gain] ?? (CAPS.gains.find(x => x.name === inp.dataset.gain) || {}).value;
    setIfIdle(inp, cur); $(`output[data-go="${inp.dataset.gain}"]`, g).textContent = (+inp.value).toFixed(inp.step < 1 ? 1 : 0) + " dB";
  });
  $("#agc").checked = !!(S && S.agc[CAPS.driver]);
}
function renderRec() {
  const iq = JOB && JOB.iq, wav = JOB && JOB.wav;
  const bi = $("#rec-iq"), bw = $("#rec-wav");
  bi.classList.toggle("rec", !!iq); bi.textContent = iq ? "■ " + t("Stop IQ") : "● " + t("Record IQ");
  bw.classList.toggle("rec", !!wav); bw.textContent = wav ? "■ " + t("Stop audio") : "● " + t("Record audio");
  if (!iq && !wav) $("#rec-status").textContent = t("Audio = what you hear (.wav). IQ = the raw signal (.cs8) for rtl_433, inspectrum, URH or GNU Radio.");
}
let bmEditing = false;
function renderBookmarks() {
  const el = $("#bookmarks"), key = JSON.stringify(S.bookmarks) + bmEditing + Math.round(S.freq) + JSON.stringify(SCAN);
  if (el._k === key) return; el._k = key; el.classList.toggle("editing", bmEditing);
  $("#bm-hint").textContent = bmEditing ? t("Exclude the memories you do not want in the scan, or delete them.") : t("Tap a memory to go to it. The scan steps through your memories and stops when someone transmits.");
  el.innerHTML = S.bookmarks.length ? S.bookmarks.map((b, i) => {
    const cls = ["bm", Math.abs(b.freq - S.freq) < 1 ? "cur" : "", b.skip ? "skip" : "",
      SCAN.on && SCAN.cur === i ? (SCAN.hit ? "hit" : "scanning") : ""].filter(Boolean).join(" ");
    return `<button class="${cls}" data-i="${i}" data-m="${b.mode}"><span class="nm">${esc(tr(b.name))}</span>` +
      `<small><b>${b.mode}</b> · ${fmtHz(b.freq, true)}</small>` +
      `<span class="acts"><span data-act="skip">${b.skip ? "✓ " + t("Include") : "⊘ " + t("Exclude")}</span><span class="del" data-act="del">✕ ${t("Delete")}</span></span></button>`;
  }).join("") : `<p class="dim small">${t("No memories yet. Tune something and press “+ Save current”.")}</p>`;
}

/* ------------------------------------------------------------------ sintonia */
function tune(f) { if (!S) return; S.freq = Math.max(0, f); radio.dirty = true; renderFreq(); sendFreq(S.freq); }
const sendFreq = throttle(f => send({ cmd: "freq", value: f }), 40);
const sendCenter = throttle(c => send({ cmd: "center", value: c }), 60);
let dragging = 0, lastTouch = 0;
function stepName(v) { return v >= 1e6 ? v / 1e6 + " MHz" : v >= 1e3 ? v / 1e3 + " kHz" : v + " Hz"; }
function setStep(v) { step = +v; LS.set("step", step); renderFreq(); $("#step").value = String(step); $("#steplbl").textContent = t("step") + " " + stepName(step); }

// digitos: tocar = elegir paso, deslizar = cambiar ese digito
(() => {
  const el = $("#freq"); let st = null;
  el.addEventListener("pointerdown", e => { const d = e.target.closest(".d"); if (!d || !S) return; el.setPointerCapture(e.pointerId); dragging++; st = { y: e.clientY, p: +d.dataset.p, f: S.freq, moved: false }; });
  el.addEventListener("pointermove", e => {
    if (!st) return; const dy = st.y - e.clientY; const k = Math.trunc(dy / 18);
    if (k !== 0) st.moved = true;
    if (st.moved) tune(st.f + k * 10 ** st.p);
  });
  el.addEventListener("pointerup", () => { if (st) { dragging = Math.max(0, dragging - 1); lastTouch = Date.now(); if (!st.moved) setStep(10 ** st.p); } st = null; });
  el.addEventListener("wheel", e => { e.preventDefault(); const d = e.target.closest(".d"); const s = d ? 10 ** +d.dataset.p : step; tune(S.freq + (e.deltaY < 0 ? s : -s)); }, { passive: false });
})();

// espectro/cascada: tocar = sintonizar, arrastrar = mover centro
const ZOOMS = [1, 2, 4, 8, 16];
function setZoom(z) { ui.zoom = z; const l = $("#zoomlbl"); l.textContent = z + "×"; l.classList.toggle("on", z > 1); radio.dirty = true; }
function bindScope(scopeEl, sc, onTap, onDrag, pinch) {
  let st = null, pz = null; const pts = new Map();
  scopeEl.addEventListener("pointerdown", e => {
    if (e.target.closest("button") || !sc.frame) return;
    scopeEl.setPointerCapture(e.pointerId); pts.set(e.pointerId, e.clientX);
    if (pts.size === 2 && pinch) { const [a, b] = [...pts.values()]; pz = { d: Math.abs(a - b) || 1, z: ui.zoom }; if (st) st.moved = true; return; }
    if (pts.size > 1) return;
    dragging++; st = { x: e.clientX, moved: false, view: sc.view() };
  });
  scopeEl.addEventListener("pointermove", e => {
    if (!pts.has(e.pointerId)) return; pts.set(e.pointerId, e.clientX);
    if (pz && pts.size === 2) {
      const [a, b] = [...pts.values()], r = pz.z * Math.abs(a - b) / pz.d;
      const z = ZOOMS.reduce((best, v) => Math.abs(Math.log(v / r)) < Math.abs(Math.log(best / r)) ? v : best, 1);
      if (z !== ui.zoom) setZoom(z);
      return;
    }
    if (!st || pz) return; const dx = e.clientX - st.x; if (Math.abs(dx) > 10) st.moved = true;
    if (st.moved && onDrag) onDrag(dx / scopeEl.clientWidth * st.view.span, st);
  });
  const end = e => {
    pts.delete(e.pointerId);
    if (!pts.size) { if (st) { dragging = Math.max(0, dragging - 1); lastTouch = Date.now(); } st = null; pz = null; }
  };
  scopeEl.addEventListener("pointercancel", end);
  scopeEl.addEventListener("pointerup", e => { if (st && !st.moved && !pz && pts.size === 1) onTap(sc.freqAt(e.clientX)); end(e); $(".scope-hint", scopeEl)?.classList.add("gone"); });
  scopeEl.addEventListener("wheel", e => { if (!S || scopeEl !== $("#scope")) return; e.preventDefault(); tune(S.freq + (e.deltaY < 0 ? step : -step)); }, { passive: false });
}
bindScope($("#scope"), radio, f => {
  if (f == null || !S) return; const snap = step <= 25000 ? step : 1000; tune(Math.round(f / snap) * snap);
}, (df, st) => {
  if (!st.c0) { st.c0 = S.center; st.f0 = S.freq; }
  const c = st.c0 - df; S.center = c; S.freq = st.f0 - df; radio.dirty = true; renderFreq(); sendCenter(c); sendFreq(S.freq);
}, true);

// rueda de sintonia: arrastra con el dedo, cada 14 px = 1 paso
(() => {
  const k = $("#knob"), ticks = $("#kticks"); let st = null;
  k.addEventListener("pointerdown", e => { if (!S) return; k.setPointerCapture(e.pointerId); dragging++; k.classList.add("active"); st = { x: e.clientX, f: S.freq, n: 0 }; });
  k.addEventListener("pointermove", e => {
    if (!st) return; const dx = e.clientX - st.x; ticks.style.backgroundPosition = `${dx}px 50%, ${dx}px 0`;
    const n = Math.trunc(-dx / 14);
    if (n !== st.n) { st.n = n; tune(Math.round((st.f + n * step) / step) * step); if (navigator.vibrate) navigator.vibrate(3); }
  });
  const end = () => { if (!st) return; st = null; dragging = Math.max(0, dragging - 1); lastTouch = Date.now(); k.classList.remove("active"); };
  k.addEventListener("pointerup", end); k.addEventListener("pointercancel", end);
})();

// paneles bajo el espectro
function setPanel(p) {
  LS.set("panel", p);
  $$("#dock button").forEach(b => b.classList.toggle("on", b.dataset.panel === p));
  $$("#panels .panel").forEach(x => x.classList.toggle("on", x.id === "p-" + p));
}
$("#dock").addEventListener("click", e => { const b = e.target.closest("button"); if (b) setPanel(b.dataset.panel); });
setPanel(LS.get("panel", "mode"));
$("#zoomlbl").onclick = () => setZoom(ZOOMS[(ZOOMS.indexOf(ui.zoom) + 1) % ZOOMS.length]);
bindScope($("#sscope"), sweep, f => {
  if (f == null) return;
  // engancha el pico mas cercano (±1 % del ancho) para no tener que acertar al pixel
  const fr = sweep.frame, n = fr.bins.length, lo = fr.center - fr.span / 2, i0 = Math.round((f - lo) / fr.span * n), r = Math.max(2, Math.round(n * .01));
  let bi = i0; for (let i = Math.max(0, i0 - r); i <= Math.min(n - 1, i0 + r); i++) if (fr.bins[i] > fr.bins[bi]) bi = i;
  sweep.cursor = lo + (bi + .5) / n * fr.span; sweep.dirty = true; swSel(sweep.cursor);
});

/* ------------------------------------------------------------------ eventos UI */
document.addEventListener("click", e => {
  const tb = e.target.closest("button,[data-go]"); if (!tb) return;
  if (tb.dataset.tab) return setTab(tb.dataset.tab);
  if (tb.dataset.go) return setTab(tb.dataset.go);
  if (tb.dataset.mode) { send({ cmd: "mode", value: tb.dataset.mode }); S.mode = tb.dataset.mode; renderMode(); return; }
  if (tb.dataset.step) return tune(S.freq + (+tb.dataset.step) * step);
  if (tb.dataset.tool) return runTool(tb.dataset.tool, tb);
  if (tb.dataset.clear) { send({ cmd: "clear", what: tb.dataset.clear }); ({ ism: clearIsm, decodes: () => $("#mm-out").textContent = "", logs: () => $("#logs").textContent = "" })[tb.dataset.clear](); return; }
  if (tb.dataset.ism) { $("#ism-f").value = tb.dataset.ism; return; }
  if (tb.dataset.d) { tb.classList.toggle("on"); return; }
  if (tb.dataset.sw) { const [a, b, w] = tb.dataset.sw.split(":"); $("#sw-a").value = a; $("#sw-b").value = b; $("#sw-bin").value = w; return startSweep(); }
  if (tb.classList.contains("bm")) {
    const i = +tb.dataset.i, b = S.bookmarks[i];
    if (bmEditing) {
      const act = e.target.closest("[data-act]"); if (!act) return;
      if (act.dataset.act === "skip") send({ cmd: "bookmarks", value: S.bookmarks.map((x, k) => k === i ? { ...x, skip: !x.skip } : x) });
      else if (confirm(t("Delete “{name}”?", { name: tr(b.name) }))) send({ cmd: "bookmarks", value: S.bookmarks.filter((_, k) => k !== i) });
      return;
    }
    S.freq = b.freq; S.mode = b.mode; renderFreq(); renderMode(); radio.dirty = true;
    send({ cmd: "bm_go", i }); return;
  }
});
$("#runbtn").onclick = () => send({ cmd: JOB ? "stop" : "rx_start" });
$("#step").onchange = e => setStep(e.target.value);
$("#audiobtn").onclick = () => {
  const on = !audio.on; on ? audio.enable() : audio.disable(); send({ cmd: "audio", on }); $("#audiobtn").classList.toggle("on", on);
  if (on && !JOB) send({ cmd: "rx_start" });
  if (on && S && S.mode === "RAW") toast("RAW mode has no audio: pick WFM/NFM/AM/USB/LSB", "warn");
};
$("#vol").oninput = e => { audio.setVol(e.target.value); $("#vol-out").textContent = e.target.value + "%"; LS.set("vol", +e.target.value); };
const sendBw = throttle(v => send({ cmd: "bw", value: v }), 150);
$("#bw").oninput = e => { e.target._drag = true; S.bw[S.mode] = +e.target.value; $("#bw-out").textContent = fmtHz(+e.target.value, true); sendBw(+e.target.value); };
$("#bw").onchange = e => { e.target._drag = false; };
const sendSq = throttle(v => send({ cmd: "squelch", value: v }), 150);
$("#sq").oninput = e => { e.target._drag = true; S.squelch = +e.target.value; $("#sq-out").textContent = S.squelch <= -150 ? t("open") : S.squelch + " dB"; sendSq(+e.target.value); };
$("#sq").onchange = e => { e.target._drag = false; };
$("#meter").onclick = () => { const v = parseFloat($("#mval").textContent); if (!isNaN(v)) { const sq = Math.round(v + 3); send({ cmd: "squelch", value: sq }); toast(t("Squelch set to {n} dB", { n: sq })); } };
$("#agc").onchange = e => send({ cmd: "agc", value: e.target.checked });
$("#sr").onchange = e => send({ cmd: "sr", value: +e.target.value });
$("#fft").onchange = e => send({ cmd: "fft", value: +e.target.value });
$("#fps").onchange = e => send({ cmd: "fps", value: +e.target.value });
$("#ppm").onchange = e => send({ cmd: "ppm", value: +e.target.value });
$("#dcblock").onchange = e => send({ cmd: "dcblock", value: e.target.checked });
function nsqTxt(v) { return !v ? t("off") : (v <= 3 ? t("strong") : v >= 8 ? t("gentle") : t("level")) + " " + v; }
$("#nsq").oninput = e => { e.target._drag = true; $("#nsq-out").textContent = nsqTxt(+e.target.value); send({ cmd: "nsq", value: +e.target.value }); };
$("#nsq").onchange = e => { e.target._drag = false; };
$("#voicef").onchange = e => send({ cmd: "voicef", value: e.target.checked });
$("#showbands").checked = ui.bands;
$("#showbands").onchange = e => { ui.bands = e.target.checked; LS.set("bands", ui.bands); radio.dirty = sweep.dirty = true; };
$("#autostart").onchange = e => send({ cmd: "autostart", value: e.target.checked });
$("#idle").onchange = e => send({ cmd: "idle_stop", value: +e.target.value });
$("#ref").onchange = e => { ui.ref = +e.target.value; LS.set("ref", ui.ref); radio.dirty = sweep.dirty = true; };
$("#range").onchange = e => { ui.range = Math.max(10, +e.target.value); LS.set("range", ui.range); radio.dirty = sweep.dirty = true; };
$("#autorange").onclick = () => radio.autoRange();
$("#peakhold").onclick = () => { ui.peak = !ui.peak; $("#peakhold").classList.toggle("on", ui.peak); };
$("#rec-iq").onclick = () => send({ cmd: "rec_iq", on: !(JOB && JOB.iq), seconds: +$("#iq-secs").value });
$("#rec-wav").onclick = () => send({ cmd: "rec_audio", on: !(JOB && JOB.wav) });
$("#bm-add").onclick = () => {
  const name = prompt(t("Memory name"), RDS && RDS.ps ? RDS.ps : fmtHz(S.freq, true) + " " + S.mode); if (!name) return;
  send({ cmd: "bookmarks", value: [...S.bookmarks, { name, freq: S.freq, mode: S.mode, bw: S.bw[S.mode] || 0 }] });
};
$("#bm-export").onclick = () => {
  const a = document.createElement("a"), url = URL.createObjectURL(new Blob([JSON.stringify({ aetherdeck: 1, memories: S.bookmarks }, null, 1)], { type: "application/json" }));
  a.href = url; a.download = "aetherdeck-memories.json"; document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 5000);
};
$("#bm-import").onclick = () => $("#bm-file").click();
$("#bm-file").onchange = async e => {
  const file = e.target.files[0]; e.target.value = ""; if (!file || !S) return;
  let list; try { list = JSON.parse(await file.text()); list = Array.isArray(list) ? list : list.memories; } catch { list = null; }
  if (!Array.isArray(list)) return toast("That file has no AetherDeck memories", "error");
  const have = new Set(S.bookmarks.map(b => Math.round(b.freq))), add = [];
  for (const b of list) {
    const f = b && Number(b.freq); if (!(f > 0 && f < 7.3e9) || have.has(Math.round(f))) continue;
    have.add(Math.round(f)); add.push({ name: String(b.name || fmtHz(f, true)), freq: f, mode: b.mode, bw: Number(b.bw) || 0, skip: !!b.skip });
  }
  const room = Math.max(0, 200 - S.bookmarks.length), n = Math.min(room, add.length);
  if (n) send({ cmd: "bookmarks", value: [...S.bookmarks, ...add.slice(0, n)] });
  toast(t("Memories added: {n}", { n }), n ? "ok" : "warn");
};
$("#scan-btn").onclick = () => send({ cmd: "scan", on: !SCAN.on });
$("#scan-skip").onclick = () => send({ cmd: "scan_skip" });
$("#scan-hold").onchange = e => send({ cmd: "scan_hold", value: +e.target.value });
$("#bm-edit").onclick = e => { bmEditing = !bmEditing; e.target.textContent = bmEditing ? t("Done") : t("Edit"); renderBookmarks(); };
$("#freq-edit").onclick = () => { const d = $("#dlg-freq"); $("#dlg-f").value = (S.freq / 1e6).toFixed(6).replace(/0+$/, "").replace(/\.$/, ""); $("#dlg-unit").value = "1e6"; d.showModal(); setTimeout(() => $("#dlg-f").select(), 50); };
$("#dlg-freq").addEventListener("close", () => {
  if ($("#dlg-freq").returnValue !== "ok") return;
  const v = parseFloat($("#dlg-f").value.replace(",", ".")); if (!isNaN(v)) { tune(v * +$("#dlg-unit").value); if (!JOB) send({ cmd: "rx_start" }); }
});

// barrido
const SWEEP_PRESETS = [["FM", "87:108:50000"], ["Shortwave", "3:30:10000", 1], ["Amateur 10 m", "28:30:5000"], ["Amateur 2 m", "144:146:5000"], ["DAB digital radio", "174:240:50000"], ["Amateur 70 cm", "430:440:10000"],
  ["ISM 868", "863:870:10000"], ["Amateur 23 cm", "1240:1300:50000"], ["WiFi 2.4 GHz", "2400:2500:250000", 1], ["WiFi 5 GHz", "5150:5925:500000", 1], ["All 1-6000", "1:6000:1000000", 1]]; // 1 = HackRF only
$("#sweep-presets").innerHTML = SWEEP_PRESETS.map(([n, v, hack]) => `<button class="chip"${hack ? " data-hack" : ""} data-sw="${v}">${t(n)}</button>`).join("");
$("#sweep-presets").addEventListener("click", e => { const b = e.target.closest("[data-sw]"); if (b) $$("#sweep-presets .chip").forEach(c => c.classList.toggle("on", c === b)); });
function startSweep() { sweep.peak = null; sweep.lv.init = false; sweep.cursor = null; swSel(null); send({ cmd: "sweep_start", start: +$("#sw-a").value, stop: +$("#sw-b").value, bin: +$("#sw-bin").value }); }
$("#sw-toggle").onclick = () => (JOB && JOB.kind === "sweep") ? send({ cmd: "stop" }) : startSweep();
$("#sw-edit").onclick = () => $("#dlg-sweep").showModal();
$("#dlg-sweep").addEventListener("close", () => { if ($("#dlg-sweep").returnValue === "ok") startSweep(); });
function swSel(f) {
  const on = f != null; $("#swc-go").disabled = $("#swc-zoom").disabled = !on;
  if (!on) { $("#swc-f").textContent = t("Tap a signal"); $("#swc-db").textContent = t("on the spectrum or waterfall"); return; }
  const db = sweep.dbAt(f); $("#swc-f").textContent = fmtHz(f); $("#swc-db").textContent = db != null ? db.toFixed(1) + " dB" : "";
}
$("#swc-zoom").onclick = () => { // re-barre ±10 % del rango alrededor de la señal, con mas resolucion
  const f = sweep.cursor; if (f == null) return; const span = Math.max(2, (+$("#sw-b").value - +$("#sw-a").value) / 5);
  $("#sw-a").value = Math.max(1, +(f / 1e6 - span / 2).toFixed(3)); $("#sw-b").value = +(f / 1e6 + span / 2).toFixed(3);
  $("#sw-bin").value = String([5000, 10000, 25000, 50000, 100000].find(b => span * 1e6 / b <= 2000) || 100000); startSweep();
};
$("#sw-max").onclick = () => { ui.swMax = !ui.swMax; sweep.peak = null; $("#sw-max").classList.toggle("on", ui.swMax); };
$("#swc-go").onclick = () => {
  if (sweep.cursor == null) return; const fm = sweep.cursor >= 87.5e6 && sweep.cursor <= 108e6;
  const f = fm ? Math.round(sweep.cursor / 1e5) * 1e5 : Math.round(sweep.cursor / 1000) * 1000;
  if (fm && S.mode !== "WFM") send({ cmd: "mode", value: "WFM" });
  send({ cmd: "rx_start" }); setTimeout(() => tune(f), 600); setTab("radio");
};

/* ---- buscar emisora: salta a la siguiente señal real del espectro (⏮ ⏭) ---- */
let seekState = null;
function seekStep(dir) {
  const fr = radio.frame; if (!fr || !S) return false;
  const n = fr.bins.length, lo = fr.center - fr.span / 2, binHz = fr.span / n;
  const bw = S.mode === "WFM" ? 200000 : Math.max(5000, S.bw[S.mode] || 10000);
  const w = Math.max(1, Math.round(bw / binHz / 6)), sm = new Float32Array(n);
  for (let i = 0; i < n; i++) { let a = 0, c = 0; for (let k = Math.max(0, i - w); k <= Math.min(n - 1, i + w); k++) { a += fr.bins[k]; c++; } sm[i] = a / c; }
  const sorted = Array.from(sm).sort((a, b) => a - b), floor = sorted[Math.floor(n * .3)], thr = floor + (S.mode === "WFM" ? 12 : 8) / DBSTEP;
  const edge = Math.round(n * .04), cur = Math.round((S.freq - lo) / binHz), guard = Math.round(bw / binHz * .75);
  for (let i = cur + dir * guard; i > edge && i < n - edge; i += dir) {
    if (sm[i] < thr) continue;
    let a = i, b = i; while (a > 0 && sm[a - 1] >= thr) a--; while (b < n - 1 && sm[b + 1] >= thr) b++;
    let pk = a; for (let k = a; k <= b; k++) if (sm[k] > sm[pk]) pk = k;
    let f = lo + (pk + .5) * binHz;
    f = S.mode === "WFM" ? Math.round(f / 1e5) * 1e5 : Math.round(f / Math.min(step, 12500)) * Math.min(step, 12500);
    if (Math.abs(f - S.freq) < bw / 2) { i = dir > 0 ? b : a; continue; }
    tune(f); toast("📻 " + fmtHz(f, true), "ok", 1200); return true;
  }
  return false;
}
function seek(dir) {
  if (!JOB || JOB.kind !== "rx") { send({ cmd: "rx_start" }); return; }
  if (seekStep(dir)) { seekState = null; return; }
  const fr = radio.frame; if (!fr) return;
  seekState = { dir, hops: (seekState && seekState.dir === dir ? seekState.hops : 0) + 1, until: Date.now() + 700 };
  if (seekState.hops > 12) { seekState = null; toast("No more stations in that direction", "warn"); return; }
  const c = S.center + dir * fr.span * .8; S.center = c; S.freq = c; renderFreq(); send({ cmd: "center", value: c }); send({ cmd: "freq", value: c });
  setTimeout(() => seekState && seek(dir), 700);
}
document.addEventListener("click", e => { const b = e.target.closest("[data-seek]"); if (b) { seekState = null; seek(+b.dataset.seek); } });

// decodificadores
$("#ism-start").onclick = () => send({ cmd: "ism_start", freqs: $("#ism-f").value || "433.92M", sr: +$("#ism-sr").value, hop: +$("#ism-hop").value });
$("#ism-stop").onclick = () => JOB && JOB.kind === "ism" && send({ cmd: "stop" });
$("#mm-start").onclick = () => {
  const decs = $$("#mm-decs .chip.on").map(c => c.dataset.d);
  if (!JOB || JOB.kind !== "rx") { send({ cmd: "rx_start" }); setTimeout(() => send({ cmd: "mm", on: true, decoders: decs }), 1500); }
  else send({ cmd: "mm", on: true, decoders: decs });
};
$("#mm-stop").onclick = () => send({ cmd: "mm", on: false });
$("#mm-tts").checked = LS.get("tts", false);
$("#mm-tts").onchange = e => { LS.set("tts", e.target.checked); if (e.target.checked && "speechSynthesis" in window) { const u = new SpeechSynthesisUtterance(t("Read aloud is on")); u.lang = SPEECH_LANG; speechSynthesis.speak(u); } };
$("#mm-aprs").onclick = () => {
  $$("#mm-decs .chip").forEach(c => c.classList.toggle("on", c.dataset.d === "AFSK1200"));
  send({ cmd: "mode", value: "NFM", bw: 12500 }); tune(144800000);
  if (!JOB || JOB.kind !== "rx") send({ cmd: "rx_start" });
  setTimeout(() => send({ cmd: "mm", on: true, decoders: ["AFSK1200"] }), 1500);
};
// one card per sensor with its latest reading (sensors repeat the same data all the time)
const SENSORS = new Map();
function clearIsm() { SENSORS.clear(); $("#ism-list").innerHTML = ""; $("#ism-count").textContent = 0; }
const ISM_UNIT = { temperature_C: ["Temperature", "°C"], temperature_F: ["Temperature", "°F"], humidity: ["Humidity", "%"], pressure_hPa: ["Pressure", "hPa"], wind_avg_km_h: ["Wind", "km/h"],
  wind_avg_m_s: ["Wind", "m/s"], wind_max_km_h: ["Gusts", "km/h"], wind_max_m_s: ["Gusts", "m/s"], wind_dir_deg: ["Wind direction", "°"], rain_mm: ["Rain", "mm"], light_lux: ["Light", "lux"], channel: ["Channel", ""] };
function addIsm(e, live) {
  const skip = new Set(["time", "model", "id", "mic", "mod", "freq", "freq1", "freq2", "rssi", "snr", "noise", "protocol", "battery_ok"]);
  const key = [e.model, e.id, e.channel].join("|"), when = Date.parse(e.time) / 1000;
  let s = SENSORS.get(key); const fresh = !s;
  if (fresh) {
    s = { n: 0, el: document.createElement("div"), data: {} }; s.el.className = "ev"; SENSORS.set(key, s);
    if (SENSORS.size > 150) { const [k, old] = SENSORS.entries().next().value; old.el.remove(); SENSORS.delete(k); }
  }
  // some sensors send temperature and wind in different messages: keep both
  s.n++; s.at = live || !when ? Date.now() / 1000 + SKEW : when; Object.assign(s.data, e);
  const kv = Object.entries(s.data).filter(([k]) => !skip.has(k)).map(([k, v]) => {
    const u = ISM_UNIT[k]; return `<span><b>${esc(u ? t(u[0]) : k)}</b> ${esc(typeof v === "object" ? JSON.stringify(v) : v)}${u && u[1] ? " " + u[1] : ""}</span>`;
  }).join("") + (s.data.battery_ok != null && +s.data.battery_ok < .2 ? `<span>🪫 ${t("low battery")}</span>` : "");
  s.el.innerHTML = `<div class="h">${esc(e.model || "?")}${e.id != null ? " #" + esc(e.id) : ""}<span><i class="age"></i> · ${s.n}×${e.rssi != null ? " · " + (+e.rssi).toFixed(1) + " dB" : ""}</span></div><div class="kv">${kv}</div>`;
  $(".age", s.el).textContent = ago(Date.now() / 1000 + SKEW - s.at);
  if (fresh) $("#ism-list").prepend(s.el);
  $("#ism-count").textContent = SENSORS.size;
  if (live && fresh && ui.tab !== "dec") toast(`📡 ${e.model || "Sensor"}${e.temperature_C != null ? " · " + e.temperature_C + "°C" : ""}`, "ok", 2000);
}
setInterval(() => { if (ui.tab === "dec") for (const s of SENSORS.values()) $(".age", s.el).textContent = ago(Date.now() / 1000 + SKEW - s.at); }, 5000);
const decQ = { mm: [] };
// lee en voz alta los mensajes de datos (APRS): lo que no es voz se convierte en voz
let ttsLast = "";
function speak(raw) {
  if (!("speechSynthesis" in window) || !LS.get("tts", false)) return;
  let txt = raw.replace(/^AFSK1200:\s*fm\s+(\S+).*?:/i, t("APRS from") + " $1: ")
    .replace(/<[A-Z]{2,4}>/g, " ").replace(/[_|^~{}\[\]]+/g, " ").trim().slice(0, 220);
  if (!txt || txt === ttsLast || speechSynthesis.pending) return; ttsLast = txt;
  const u = new SpeechSynthesisUtterance(txt); u.lang = SPEECH_LANG; u.rate = 1.05; speechSynthesis.speak(u);
}
function addDecode(d, live) {
  if (live) speak(d.text);
  decQ.mm.push(new Date(d.ts * 1000).toLocaleTimeString() + "  " + d.text);
  if (!addDecode.raf) addDecode.raf = requestAnimationFrame(() => {
    addDecode.raf = 0;
    const q = decQ.mm; if (!q.length) return; decQ.mm = [];
    const o = $("#mm-out");
    o.textContent = (q.reverse().join("\n") + "\n" + o.textContent).split("\n", 300).join("\n");
  });
}
function addLog(text, ts) { const o = $("#logs"); o.textContent = new Date((ts || Date.now() / 1000) * 1000).toLocaleTimeString() + "  " + text + "\n" + o.textContent.slice(0, 30000); }

/* ------------------------------------------------------------------ archivos */
async function loadFiles() {
  const r = await fetch("/api/files"); const files = await r.json();
  $("#files").innerHTML = files.length ? files.map(f => {
    const n = encodeURIComponent(f.name), isWav = f.name.endsWith(".wav"), isIq = f.name.endsWith(".cs8");
    return `<div class="file"><div class="n">${esc(f.name)}</div><div class="m">${fmtBytes(f.size)} · ${new Date(f.mtime * 1000).toLocaleString()}</div>
      <div class="a"><a href="/api/files/${n}" download>⬇ ${t("Download")}</a>${isWav ? `<button data-play="${n}">▶ ${t("Listen")}</button>` : ""}${isIq ? `<button data-an="${n}">rtl_433</button>` : ""}<button class="del" data-del="${n}">${t("Delete")}</button></div></div>`;
  }).join("") : `<p class="dim center">${t("No recordings yet.")}</p>`;
}
$("#files").addEventListener("click", async e => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.play) { const a = document.createElement("audio"); a.controls = true; a.src = `/api/files/${b.dataset.play}?inline=1`; b.closest(".file").appendChild(a); a.play(); b.remove(); }
  if (b.dataset.del && confirm(t("Delete “{name}”?", { name: decodeURIComponent(b.dataset.del) }))) { await fetch(`/api/files/${b.dataset.del}`, { method: "DELETE" }); loadFiles(); }
  if (b.dataset.an) {
    const o = $("#analyze-out"); o.classList.remove("hidden"); o.textContent = t("Analysing with rtl_433…"); o.scrollIntoView({ behavior: "smooth" });
    const r = await fetch(`/api/files/${b.dataset.an}/analyze`, { method: "POST" }); o.textContent = r.ok ? ((await r.json()).output || t("(nothing decoded)")) : await r.text();
  }
});
$("#files-refresh").onclick = loadFiles;

/* ------------------------------------------------------------------ sistema */
function onSys(m) {
  $("#t-temp").textContent = m.temp.toFixed(0) + "°"; $("#t-load").textContent = m.load[0].toFixed(2);
  if (ui.tab !== "sys" && ui.tab !== "files") return;
  const thr = m.throttled && m.throttled !== "0x0" ? `<b style="color:var(--warn)">${m.throttled}</b>` : "<b>OK</b>";
  $("#stats").innerHTML = [
    [`<b>${m.temp.toFixed(1)}°C</b>`, "CPU"], [`<b>${m.load[0].toFixed(2)}</b>`, t("1 min load")],
    [`<b>${((m.mem_total - m.mem_avail) / m.mem_total * 100).toFixed(0)}%</b>`, t("RAM of {n} MB", { n: (m.mem_total / 1024).toFixed(0) })],
    [`<b>${fmtBytes(m.disk_free)}</b>`, t("free on SD")], [thr, t("power")], [`<b>${fmtDur(m.uptime)}</b>`, t("Pi uptime")],
  ].map(([a, b]) => `<div class="stat">${a}<span>${b}</span></div>`).join("");
  $("#files-disk").textContent = t("{n} free on the SD card", { n: fmtBytes(m.disk_free) });
}
async function loadSys() {
  const r = await fetch("/api/sys"); const m = await r.json(); onSys(m);
  const known = new Set(m.devices.map(d => d.bus));
  $("#usb").innerHTML = m.usb.filter(u => !/root hub/i.test(u.product)).map(u => `<div class="usb ${known.has(u.bus) ? "sdr" : ""}"><span>${esc(u.product || u.manufacturer || t("Device"))}</span><code>${esc(u.id)} · ${esc(u.speed)}M</code></div>`).join("") || `<p class="dim">${t("Nothing.")}</p>`;
}
async function runTool(name, btn) {
  const o = $("#tool-out"); o.classList.remove("hidden"); o.textContent = t("Running {name}…", { name }); btn.disabled = true;
  try { const r = await fetch("/api/tool/" + name, { method: "POST" }); o.textContent = (await r.json()).output || t("(no output)"); }
  catch (e) { o.textContent = String(e); } finally { btn.disabled = false; }
}

/* ------------------------------------------------------------------ terminal */
let term, termWs, fit, ctrlOn = false;
function loadScript(src) { return new Promise((ok, ko) => { const s = document.createElement("script"); s.src = src; s.onload = ok; s.onerror = ko; document.head.appendChild(s); }); }
async function initTerm() {
  if (term) { setTimeout(() => fit.fit(), 50); term.focus(); return; }
  const l = document.createElement("link"); l.rel = "stylesheet"; l.href = "/static/vendor/xterm.min.css"; document.head.appendChild(l);
  await loadScript("/static/vendor/xterm.min.js"); await loadScript("/static/vendor/xterm-addon-fit.min.js");
  term = new Terminal({ fontSize: innerWidth < 500 ? 12 : 14, fontFamily: "ui-monospace,Menlo,monospace", cursorBlink: true, scrollback: 5000,
    theme: { background: "#000000", foreground: "#ece6d8", cursor: "#ffb13b", selectionBackground: "#ffb13b55", green: "#8be07a", cyan: "#8fb8e8", yellow: "#ffb13b" } });
  fit = new FitAddon.FitAddon(); term.loadAddon(fit); term.open($("#term")); fit.fit();
  term.onData(d => { if (ctrlOn && d.length === 1) { const c = d.toUpperCase().charCodeAt(0); if (c >= 64 && c <= 95) d = String.fromCharCode(c - 64); setCtrl(false); } termSend(d); });
  term.onResize(({ cols, rows }) => termWs && termWs.readyState === 1 && termWs.send(JSON.stringify({ t: "r", c: cols, r: rows })));
  new ResizeObserver(() => ui.tab === "term" && fit.fit()).observe($("#term"));
  termConnect();
}
function termConnect() {
  termWs = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/term"); termWs.binaryType = "arraybuffer";
  termWs.onopen = () => { termWs.send(JSON.stringify({ t: "r", c: term.cols, r: term.rows })); term.focus(); };
  termWs.onmessage = e => term.write(new Uint8Array(e.data));
  termWs.onclose = () => { term.write("\r\n\x1b[33m[" + t("session closed — tap here and press Enter to open another") + "]\x1b[0m\r\n"); termWs = null; };
}
function termSend(d) { if (!termWs) { if (d === "\r") termConnect(); return; } if (termWs.readyState === 1) termWs.send(JSON.stringify({ t: "i", d })); }
function setCtrl(on) { ctrlOn = on; $('#keybar [data-k="ctrl"]').classList.toggle("on", on); }
$("#keybar").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b || !term) return; const k = b.dataset.k;
  const map = { esc: "\x1b", tab: "\t", up: "\x1b[A", down: "\x1b[B", right: "\x1b[C", left: "\x1b[D", "^c": "\x03" };
  if (k === "ctrl") setCtrl(!ctrlOn); else termSend(map[k] ?? k);
  term.focus();
});

/* ------------------------------------------------------------------ tabs */
function setTab(tab) {
  ui.tab = tab; LS.set("tab", tab); document.body.classList.toggle("radio-on", tab === "radio");
  $$(".view").forEach(v => v.classList.toggle("active", v.id === "v-" + tab));
  $$("#tabs button").forEach(b => b.classList.toggle("on", b.dataset.tab === tab));
  if (tab === "files") loadFiles();
  if (tab === "sys") loadSys();
  if (tab === "term") initTerm().catch(e => toast(t("Could not load the terminal: {e}", { e }), "error"));
  if (tab === "radio") radio.resize(); if (tab === "sweep") sweep.resize();
  document.body.classList.toggle("radio-on", tab === "radio" || tab === "sweep");
  scrollTo(0, 0);
}

/* ------------------------------------------------------------------ init */
setStep(step);
$("#vol").value = LS.get("vol", 80); $("#vol-out").textContent = $("#vol").value + "%";
$("#ref").value = ui.ref; $("#range").value = ui.range;
$("#lang").value = LANG_PREF;
$("#lang").onchange = e => { setLang(e.target.value); location.reload(); };
setTab(document.getElementById("v-" + location.hash.slice(1)) ? location.hash.slice(1) : ui.tab); // #sweep, #dec… open that tab
connect();
document.addEventListener("visibilitychange", () => { if (!document.hidden && audio.on && audio.ctx) audio.ctx.resume(); });

// mantener pulsado: sin menú contextual salvo en campos de texto, salidas de texto y terminal
document.addEventListener("contextmenu", e => { if (!e.target.closest("input,textarea,select,.out,#term,a")) e.preventDefault(); });

/* medidores de aguja: esfera iluminada, arco verde→rojo y aguja.
   S-meter: señal en el canal (-130..0 dBFS). Modulación: nivel de la voz que suena (-50..0 dB). */
const SM_A = 50; // grados a cada lado de la vertical
const METERS = {
  sm: { el: "#meter", lo: -130, hi: 0, step: 5, mid: 10, majors: [-120, -80, -40, 0], hot: -30, unit: "dBFS", sq: true },
  md: { el: "#modmeter", lo: -50, hi: 0, step: 2.5, mid: 5, majors: [-40, -20, -10, 0], hot: -6, unit: t("audio") },
};
function meterAng(k, db) { const m = METERS[k]; return (Math.max(m.lo, Math.min(m.hi, db)) - m.lo) / (m.hi - m.lo) * 2 * SM_A - SM_A; }
function meterSet(k, db) { const t = `rotate(${meterAng(k, db).toFixed(1)}deg)`; for (const id of [`#${k}-needle`, `#${k}-shadow`]) { const n = $(id); if (n) n.style.transform = t; } }
function smAng(db) { return meterAng("sm", db); }
function smNeedle(db) { meterSet("sm", db); }
function smSquelch(db) { const n = $("#sm-sq"); if (n) n.style.transform = `rotate(${meterAng("sm", db).toFixed(1)}deg)`; }
for (const [k, m] of Object.entries(METERS)) {
  const cx = 100, cy = 112, pt = (deg, r) => { const a = deg * Math.PI / 180; return `${(cx + r * Math.sin(a)).toFixed(2)} ${(cy - r * Math.cos(a)).toFixed(2)}`; };
  let ticks = "", labels = "";
  for (let db = m.lo; db <= m.hi + 1e-6; db += m.step) {
    const a = meterAng(k, db), major = m.majors.includes(db), mid = Math.abs(db / m.mid - Math.round(db / m.mid)) < 1e-6;
    const r0 = major ? 77 : mid ? 82 : 86, red = db > m.hot;
    ticks += `<path d="M${pt(a, r0)} L${pt(a, 90)}" class="${red ? "hot" : ""}${major ? " maj" : ""}"/>`;
    if (major) { const [x, y] = pt(a, 69).split(" "); labels += `<text x="${x}" y="${(+y + 4).toFixed(1)}"${red ? ' class="hot"' : ""}>${db}</text>`; }
  }
  const g = (m.hot - m.lo) / (m.hi - m.lo);
  $(m.el).insertAdjacentHTML("afterbegin", `<svg class="sm" viewBox="0 0 200 100" aria-hidden="true">
    <defs><linearGradient id="${k}-g" x1="0" x2="1"><stop offset="0" stop-color="#2f9a48"/><stop offset="${(g * .6).toFixed(2)}" stop-color="#58b843"/><stop offset="${(g * .9).toFixed(2)}" stop-color="#d9b21c"/><stop offset="${g.toFixed(2)}" stop-color="#e5782a"/><stop offset="1" stop-color="#d23a2c"/></linearGradient></defs>
    <path class="band" stroke="url(#${k}-g)" d="M${pt(-SM_A, 94)} A94 94 0 0 1 ${pt(SM_A, 94)}"/>
    <g class="ticks">${ticks}</g><g class="lbl">${labels}</g>
    <text class="unit" x="100" y="65">${m.unit}</text>
    ${m.sq ? `<path id="sm-sq" class="sq" d="M${pt(0, 96)} L${pt(-2.2, 104)} L${pt(2.2, 104)} Z"/>` : ""}
    <line id="${k}-shadow" class="nsh" x1="102" y1="112" x2="102" y2="23"/>
    <line id="${k}-needle" class="needle" x1="100" y1="112" x2="100" y2="20"/>
    <path class="cover" d="M0 100 L0 82 Q100 68 200 82 L200 100 Z"/>
  </svg>`);
  meterSet(k, m.lo);
}
smSquelch(-130);

setTimeout(() => $$(".scope-hint").forEach(h => h.classList.add("gone")), 6000);

/* modulación: se mide cada trozo de audio al llegar y la aguja se mueve cuando ese trozo suena */
const MOD = { rest: null, shown: -99 };
function modLevel(pcm) {
  let sum = 0, pk = 0;
  for (let i = 0; i < pcm.length; i++) { const v = pcm[i] / 32768; sum += v * v; const a = v < 0 ? -v : v; if (a > pk) pk = a; }
  const rms = Math.sqrt(sum / Math.max(1, pcm.length));
  return 20 * Math.log10(Math.max(1e-5, Math.max(rms * 1.41, pk * 0.7))); // entre RMS y pico: como un VU con algo de nervio
}
function modShow(db) {
  meterSet("md", db);
  const tt = Math.round(db / 2) * 2; if (tt !== MOD.shown) { MOD.shown = tt; $("#modval").textContent = db <= -50 ? t("quiet") : tt + " dB"; }
  clearTimeout(MOD.rest); MOD.rest = setTimeout(() => { meterSet("md", -50); $("#modval").textContent = audio.on ? t("quiet") : t("sound off"); MOD.shown = -99; }, 400);
}
{
  const push = audio.push.bind(audio);
  audio.push = function (sr, pcm) {
    if (this.on && this.ctx) {
      const db = modLevel(pcm), ahead = Math.max(0, this.next - this.ctx.currentTime); // retraso hasta que este trozo suene
      push(sr, pcm);
      setTimeout(() => modShow(db), Math.max(0, ahead) * 1000);
      return;
    }
    push(sr, pcm);
  };
  const disable = audio.disable.bind(audio);
  audio.disable = function () { disable(); clearTimeout(MOD.rest); meterSet("md", -50); $("#modval").textContent = t("sound off"); };
}
