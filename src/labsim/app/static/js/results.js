// Run results, made to be read and handed on: a summary of how the run went, each plate read
// with its layout (worked out from the protocol's transfers), replicate statistics per condition,
// a standard curve when one component varies across conditions, CSV export, and each plate's
// history (every step and move, with the time it waited in between).
//
// Everything here is computed in the browser from the run's events and the experiment that ran;
// values come from the simulator and are labelled as simulated wherever they are shown.

import { h } from './panels.js';

const SVG = 'http://www.w3.org/2000/svg';
const s = (tag, attrs = {}, ...children) => {
  const el = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== undefined && v !== null && v !== false) el.setAttribute(k, v);
  for (const c of children.flat()) if (c !== null && c !== undefined && c !== false) el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return el;
};

export const clock = (t) => {
  if (t == null || !Number.isFinite(t)) return '—';
  const v = Math.max(0, Math.round(t));
  return `${Math.floor(v / 3600)}:${String(Math.floor((v % 3600) / 60)).padStart(2, '0')}:${String(v % 60).padStart(2, '0')}`;
};
export const duration = (t) => {
  if (t == null || !Number.isFinite(t)) return '—';
  const v = Math.round(t);
  if (v < 60) return `${v} s`;
  if (v < 3600) return `${Math.floor(v / 60)} min${v % 60 ? ` ${v % 60} s` : ''}`;
  return `${Math.floor(v / 3600)} h${Math.floor((v % 3600) / 60) ? ` ${Math.floor((v % 3600) / 60)} min` : ''}`;
};

const ROWS = 'ABCDEFGHIJKLMNOP';
const wellName = (r, c) => `${ROWS[r]}${c + 1}`;
function parseWell(name) {
  const m = /^([A-P])(\d{1,2})$/.exec(String(name).trim().toUpperCase());
  return m ? [ROWS.indexOf(m[1]), Number(m[2]) - 1] : null;
}

// 'A1:H1' (a rectangle), 'A1,B1' or a mix, as labsim.ir.labware.parse_wells.
export function parseWells(spec) {
  const wells = [];
  for (const part of String(spec || '').split(',').map((p) => p.trim()).filter(Boolean)) {
    if (part.includes(':')) {
      const [a, b] = part.split(':').map(parseWell);
      if (!a || !b) continue;
      for (let c = a[1]; c <= b[1]; c += 1) for (let r = a[0]; r <= b[0]; r += 1) wells.push(wellName(r, c));
    } else {
      const w = parseWell(part);
      if (w) wells.push(wellName(...w));
    }
  }
  return wells;
}

const fmt = (v, digits = 3) => {
  if (v == null || !Number.isFinite(v)) return '—';
  const a = Math.abs(v);
  if (a !== 0 && (a < 0.001 || a >= 1e5)) return v.toExponential(2);
  return v.toFixed(a >= 100 ? 1 : digits);
};
const num = (v) => (Number.isInteger(v) ? String(v) : String(Number(v.toPrecision(4))));

// What each well of a plate received: liquid volumes and the resulting concentration of every
// species (from the reagents' compositions), from the protocol's transfer steps.
export function plateLayout(experiment, plateId) {
  const resources = new Map((experiment?.resources || []).map((r) => [r.id, r]));
  const wells = new Map();
  for (const op of experiment?.operations || []) {
    if (op.type !== 'transfer') continue;
    const p = op.parameters || {};
    const liquid = p.liquid || p.source?.labware || 'liquid';
    const steps = Array.isArray(p.steps) ? p.steps : p.destination ? [{ destination: p.destination, volume_ul: p.volume_ul }] : [];
    for (const step of steps) {
      if (step.destination?.labware !== plateId || !(step.volume_ul > 0)) continue;
      for (const w of parseWells(step.destination.wells)) {
        const entry = wells.get(w) || { liquids: {} };
        entry.liquids[liquid] = (entry.liquids[liquid] || 0) + step.volume_ul;
        wells.set(w, entry);
      }
    }
  }
  for (const entry of wells.values()) {
    const total = Object.values(entry.liquids).reduce((a, b) => a + b, 0);
    entry.total_ul = total;
    entry.conc = {};
    for (const [liquid, vol] of Object.entries(entry.liquids)) {
      for (const [species, c] of Object.entries(resources.get(liquid)?.composition || {})) {
        entry.conc[species] = (entry.conc[species] || 0) + (c * vol) / total;
      }
    }
    entry.key = Object.entries(entry.liquids).sort(([a], [b]) => a.localeCompare(b)).map(([l, v]) => `${l} ${num(v)} uL`).join(' + ');
  }
  const names = Object.fromEntries([...resources.values()].map((r) => [r.id, r.name || r.id]));
  return { wells, names };
}

const mean = (xs) => xs.reduce((a, b) => a + b, 0) / xs.length;
const sd = (xs) => {
  if (xs.length < 2) return null;
  const m = mean(xs);
  return Math.sqrt(xs.reduce((a, b) => a + (b - m) ** 2, 0) / (xs.length - 1));
};

function linearFit(points) {
  const n = points.length;
  if (n < 3) return null;
  const mx = mean(points.map((p) => p[0])), my = mean(points.map((p) => p[1]));
  const sxx = points.reduce((a, [x]) => a + (x - mx) ** 2, 0);
  if (sxx === 0) return null;
  const slope = points.reduce((a, [x, y]) => a + (x - mx) * (y - my), 0) / sxx;
  const intercept = my - slope * mx;
  const ssTot = points.reduce((a, [, y]) => a + (y - my) ** 2, 0);
  const ssRes = points.reduce((a, [x, y]) => a + (y - (intercept + slope * x)) ** 2, 0);
  return { slope, intercept, r2: ssTot ? 1 - ssRes / ssTot : 1, n };
}

// A plate read grouped into conditions (wells that received the same thing), with statistics
// and, when one species' concentration varies over 3 or more levels, a linear standard curve.
export function analyzeRead(m, experiment) {
  const { wells, names } = plateLayout(experiment, m.labware);
  const groups = new Map();
  m.values.forEach((row, r) => row.forEach((v, c) => {
    const w = wellName(r, c);
    const info = wells.get(w);
    const key = info ? info.key : 'empty';
    if (!groups.has(key)) groups.set(key, { key, wells: [], values: [], info });
    const g = groups.get(key);
    g.wells.push(w);
    g.values.push(v);
  }));
  const species = [...new Set([...wells.values()].flatMap((w) => Object.keys(w.conc)))];
  let variable = null;
  let levels = 0;
  for (const sp of species) {
    const distinct = new Set([...groups.values()].filter((g) => g.info).map((g) => Number((g.info.conc[sp] || 0).toPrecision(6)))).size;
    if (distinct > levels) { variable = sp; levels = distinct; }
  }
  const conditions = [...groups.values()].map((g) => {
    const x = g.info && variable ? g.info.conc[variable] || 0 : null;
    const label = !g.info ? 'Empty (nothing added)'
      : variable && levels > 1 ? `${variable} ${num(x)} µM`
      : Object.entries(g.info.liquids).map(([l, v]) => `${names[l] || l} ${num(v)} µL`).join(' + ');
    const mu = mean(g.values), sigma = sd(g.values);
    return { ...g, label, x, n: g.values.length, mean: mu, sd: sigma, cv: sigma != null && mu ? (sigma / Math.abs(mu)) * 100 : null };
  }).sort((a, b) => (a.info ? 0 : 1) - (b.info ? 0 : 1) || (a.x ?? 0) - (b.x ?? 0) || a.label.localeCompare(b.label));
  const points = levels >= 3 ? conditions.filter((c) => c.info).flatMap((c) => c.values.map((v) => [c.x, v])) : [];
  const fit = linearFit(points);
  const byWell = new Map(conditions.flatMap((c, i) => c.wells.map((w) => [w, i])));
  return { conditions, variable: levels > 1 ? variable : null, fit, byWell, layoutKnown: wells.size > 0 };
}

// --- Heat maps ------------------------------------------------------------------------------

// The theme's heat scale (--heat-0 … --heat-3 in app.css, the same stops as .heat-scale), mixed
// in CSS so open heat maps follow a theme change without being rebuilt.
function heat(f) {
  const x = Math.min(1, Math.max(0, f)) * 3;
  const i = Math.min(2, Math.floor(x));
  const u = Math.round((x - i) * 100);
  return `color-mix(in srgb, var(--heat-${i}) ${100 - u}%, var(--heat-${i + 1}))`;
}
export const CONDITION_COLORS = ['#38bdf8', '#f97316', '#a78bfa', '#10b981', '#eab308', '#ec4899', '#14b8a6', '#ef4444', '#84cc16', '#6366f1', '#f43f5e', '#22d3ee'];

// The plate as a grid of wells: by value (heat map) or by condition (layout).
export function plateGrid(m, { mode = 'values', analysis = null, selected = null, onPick = null } = {}) {
  const rows = m.values.length, cols = m.values[0]?.length || 0;
  const all = m.values.flat();
  const lo = Math.min(...all), hi = Math.max(...all);
  const span = hi - lo || 1;
  const cells = [h('span'), ...Array.from({ length: cols }, (_, c) => h('span', { class: 'heat-head' }, String(c + 1)))];
  m.values.forEach((row, r) => {
    cells.push(h('span', { class: 'heat-head' }, ROWS[r]));
    row.forEach((v, c) => {
      const w = wellName(r, c);
      const ci = analysis?.byWell.get(w);
      const cond = ci != null ? analysis.conditions[ci] : null;
      const color = mode === 'layout'
        ? (cond?.info ? CONDITION_COLORS[ci % CONDITION_COLORS.length] : 'var(--grid)')
        : heat((v - lo) / span);
      cells.push(h('span', {
        class: `heat-cell ${selected != null && ci === selected ? 'picked' : ''} ${selected != null && ci !== selected ? 'dim' : ''}`,
        style: `background:${color}`, 'data-well': w,
        title: `${w}: ${fmt(v)}${cond ? `\n${cond.label}` : ''}`,
        onclick: onPick && ci != null ? () => onPick(ci) : null,
      }));
    });
  });
  return {
    grid: h('div', { class: 'heat-grid', style: `grid-template-columns: 18px repeat(${cols}, 1fr)` }, cells),
    lo, hi, rows, cols,
  };
}

// The compact heat map used where there is little room (Lab mode, playback).
export function plateHeatmap(m, color) {
  const { grid, lo, hi, rows, cols } = plateGrid(m);
  const digits = hi < 10 ? 3 : 1;
  const means = m.values[0].map((_, c) => m.values.reduce((sum, row) => sum + row[c], 0) / rows);
  return h('div', { class: 'heat-card' },
    h('div', { class: 'heat-title' }, h('span', { class: 'swatch', style: `background:${color || '#94a3b8'}` }), h('strong', {}, m.labware),
      h('span', { class: 'muted' }, `${readLabel(m)} · ${rows}×${cols} wells`)),
    grid,
    h('div', { class: 'heat-legend' }, h('span', {}, lo.toFixed(digits)), h('span', { class: 'heat-scale' }), h('span', {}, hi.toFixed(digits))),
    h('div', { class: 'heat-means mono', title: 'Mean of each column' }, `column means: ${means.map((v) => v.toFixed(digits)).join(' ')}`));
}

export function readLabel(m) {
  if (m.mode === 'absorbance') return `absorbance ${m.wavelength_nm ?? ''} nm`;
  if (m.mode === 'fluorescence') return `fluorescence Ex ${m.excitation_nm ?? '?'} / Em ${m.emission_nm ?? '?'} nm`;
  return m.mode || 'read';
}
const unitOf = (m) => (m.mode === 'absorbance' ? 'OD' : m.mode === 'fluorescence' ? 'RFU' : '');

// --- Standard curve chart ---------------------------------------------------------------------

function curveChart(a, m, selected) {
  const W = 340, H = 220, L = 52, R = 12, T = 12, B = 36;
  const pts = a.conditions.filter((c) => c.info);
  const xs = pts.map((c) => c.x), ys = pts.flatMap((c) => c.values);
  const xMax = Math.max(...xs) || 1, yMin = Math.min(0, ...ys), yMax = Math.max(...ys) * 1.08 || 1;
  const X = (x) => L + (x / xMax) * (W - L - R);
  const Y = (y) => T + (1 - (y - yMin) / (yMax - yMin)) * (H - T - B);
  const svg = s('svg', { class: 'curve', viewBox: `0 0 ${W} ${H}`, width: '100%' });
  for (let i = 0; i <= 4; i += 1) {
    const yv = yMin + ((yMax - yMin) * i) / 4;
    svg.append(s('line', { x1: L, x2: W - R, y1: Y(yv), y2: Y(yv), class: 'grid' }), s('text', { x: L - 6, y: Y(yv) + 3, class: 'tick end' }, fmt(yv, 2)));
  }
  for (const c of pts) svg.append(s('text', { x: X(c.x), y: H - B + 14, class: 'tick mid' }, num(c.x)));
  svg.append(s('text', { x: (L + W - R) / 2, y: H - 4, class: 'axis mid' }, `${a.variable} (µM)`),
    s('text', { x: 12, y: (T + H - B) / 2, class: 'axis mid', transform: `rotate(-90 12 ${(T + H - B) / 2})` }, unitOf(m) || 'signal'));
  if (a.fit) {
    svg.append(s('line', { x1: X(0), y1: Y(a.fit.intercept), x2: X(xMax), y2: Y(a.fit.intercept + a.fit.slope * xMax), class: 'fit' }));
  }
  pts.forEach((c) => {
    const ci = a.conditions.indexOf(c);
    const color = CONDITION_COLORS[ci % CONDITION_COLORS.length];
    for (const v of c.values) svg.append(s('circle', { cx: X(c.x), cy: Y(v), r: 2.2, fill: color, opacity: 0.5 }));
    if (c.sd != null) svg.append(s('line', { x1: X(c.x), x2: X(c.x), y1: Y(c.mean - c.sd), y2: Y(c.mean + c.sd), stroke: color, 'stroke-width': 1.5 }));
    svg.append(s('rect', { x: X(c.x) - 4, y: Y(c.mean) - 4, width: 8, height: 8, fill: color, style: `stroke: var(${ci === selected ? '--navy' : '--heading'})`, 'stroke-width': ci === selected ? 2 : 1 },
      s('title', {}, `${c.label}: mean ${fmt(c.mean)}${c.sd != null ? ` ± ${fmt(c.sd)}` : ''} (n=${c.n})`)));
  });
  return svg;
}

// --- CSV --------------------------------------------------------------------------------------

const csvCell = (v) => {
  const text = v == null ? '' : String(v);
  return /[",\n]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text;
};
export function readsCsv(measurements, experiment, meta = {}, events = []) {
  const times = readTimes(measurements, events);
  const head = ['run', 'experiment', 'version', 'plate', 'read_at_s', 'mode', 'wavelength_nm', 'excitation_nm', 'emission_nm', 'well', 'row', 'column', 'condition', 'variable', 'concentration_um', 'value', 'simulated'];
  const lines = [head.join(',')];
  for (const m of measurements) {
    const a = analyzeRead(m, experiment);
    const at = times.get(m);
    m.values.forEach((row, r) => row.forEach((v, c) => {
      const w = wellName(r, c);
      const cond = a.conditions[a.byWell.get(w)];
      lines.push([meta.run, meta.experiment, meta.version, m.labware, at != null ? Math.round(at) : '', m.mode, m.wavelength_nm, m.excitation_nm, m.emission_nm,
        w, ROWS[r], c + 1, cond?.label, a.variable, cond?.x != null ? Number(cond.x.toPrecision(6)) : '', v, 'yes'].map(csvCell).join(','));
    }));
  }
  return `${lines.join('\n')}\n`;
}
// When each read happened: the n-th read of the state is the n-th measurement event.
function readTimes(measurements, events) {
  const reads = events.filter((e) => e.type === 'measurement');
  return new Map(measurements.map((m, i) => [m, reads[i]?.t ?? null]));
}

export function download(name, text, type = 'text/csv') {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = h('a', { href: url, download: name });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
const slug = (t) => String(t || 'run').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 40);

// --- Plate history ----------------------------------------------------------------------------

const plateOf = (op) => op?.parameters?.labware || null;
const usesPlate = (op, plate) => !!op && (plateOf(op) === plate || (op.inputs || []).includes(plate) || (op.outputs || []).includes(plate)
  || (op.type === 'transfer' && (op.parameters?.steps || []).some((st) => st.destination?.labware === plate)));

// The steps of a protocol that work on a plate.
export function operationsOf(experiment, plate) {
  return (experiment?.operations || []).filter((op) => usesPlate(op, plate));
}

// Each tracked plate's life in the run: every step that used it and every move, in order, with
// the time it waited before each step.
export function plateHistories(events, experiment, plates, instrumentName) {
  const ops = new Map((experiment?.operations || []).map((o) => [o.id, o]));
  const uses = usesPlate;
  const out = {};
  for (const plate of plates) {
    const rows = [];
    const open = {};
    let lastEnd = null;
    let where = null;
    for (const e of events) {
      const d = e.data;
      if (e.type === 'run.started') { where = d.labware?.[plate] ?? null; lastEnd = 0; }
      if (e.type === 'operation.started' && uses(ops.get(d.op), plate)) {
        open[d.op] = { op: d.op, start: e.t, instruments: d.instruments || [], wait: lastEnd != null ? Math.max(0, e.t - lastEnd) : 0, where };
      }
      if (['operation.completed', 'operation.failed'].includes(e.type) && open[d.op]) {
        const row = open[d.op];
        delete open[d.op];
        row.end = e.t;
        row.status = e.type === 'operation.failed' ? 'failed' : 'done';
        row.description = ops.get(d.op)?.description || d.op;
        row.type = ops.get(d.op)?.type;
        rows.push(row);
        lastEnd = e.t;
      }
      if (e.type === 'operation.attempt_failed' && open[d.op]) open[d.op].retried = (open[d.op].retried || 0) + 1;
      if (e.type === 'labware.moved' && d.labware === plate) {
        where = d.to;
        const move = (d.op && open[d.op]) || Object.values(open).find((r) => ops.get(r.op)?.type === 'move_labware');
        if (move) { move.from = d.from; move.to = d.to; }
      }
    }
    for (const row of Object.values(open)) rows.push({ ...row, status: 'running', description: ops.get(row.op)?.description || row.op });
    const busy = rows.reduce((a, r) => a + ((r.end ?? r.start) - r.start), 0);
    const waited = rows.reduce((a, r) => a + r.wait, 0);
    out[plate] = { rows, busy, waited, first: rows[0]?.start ?? null, last: rows.length ? rows[rows.length - 1].end ?? null : null, where, name: instrumentName };
  }
  return out;
}

// --- The Results view ---------------------------------------------------------------------------

export class ResultsView {
  constructor() {
    this.section = 'data'; // data | plates | summary
    this.mode = {}; // plate -> 'values' | 'layout'
    this.picked = {}; // plate -> condition index
  }

  // ctx: { run, state (final), events, experiment, planned, labware (info by id), instruments (name by id),
  //        groupColor, onFocusOp, extra: Node[] (save / notices) }
  render(ctx) {
    const rerender = () => this.host?.replaceWith(this.render(ctx));
    const sections = [['summary', 'Summary'], ['data', `Plate data (${ctx.state.measurements.length})`], ['plates', 'Plate history']];
    const body = this.section === 'summary' ? this.summary(ctx)
      : this.section === 'plates' ? this.history(ctx)
      : this.data(ctx, rerender);
    this.host = h('div', { class: 'res' },
      this.headline(ctx),
      h('div', { class: 'res-nav' },
        h('div', { class: 'segmented' }, sections.map(([id, label]) => h('button', {
          class: `seg ${this.section === id ? 'active' : ''}`, 'data-section': id, onclick: () => { this.section = id; rerender(); },
        }, label))),
        h('span', { class: 'spacer' }),
        ctx.state.measurements.length > 0 && h('button', {
          class: 'btn res-csv', title: 'Every well of every plate read: plate, well, condition, concentration and value',
          onclick: () => download(`${slug(ctx.experiment?.name)}-${slug(ctx.run?.id)}.csv`, readsCsv(ctx.state.measurements, ctx.experiment,
            { run: ctx.run?.id, experiment: ctx.experiment?.name, version: ctx.run?.version }, ctx.events)),
        }, '⇩ Download data (CSV)')),
      body,
      ...(ctx.extra || []));
    return this.host;
  }

  headline(ctx) {
    const st = ctx.state;
    const total = Object.keys(st.operations).length;
    const done = Object.values(st.operations).filter((o) => o.status === 'done').length;
    const failed = Object.values(st.operations).filter((o) => o.status === 'failed').length;
    const skipped = Object.values(st.operations).filter((o) => o.status === 'skipped').length;
    const ok = st.status === 'completed' && st.ok;
    const live = ['running', 'paused', 'idle'].includes(st.status);
    const delta = st.makespan != null && st.planned ? st.makespan - st.planned : null;
    const tone = ok ? 'ok' : st.status === 'completed' ? 'warn' : 'error';
    const tile = (label, value, sub, cls = '') => h('div', { class: `res-tile ${cls}` }, h('small', {}, label), h('strong', {}, value), sub && h('span', { class: 'muted' }, sub));
    return h('div', { class: `res-head ${tone}` },
      live ? tile('Outcome', '◐ Running', 'results so far', 'outcome live')
        : tile('Outcome', ok ? '✓ Completed' : st.status === 'completed' ? '⚠ Completed with problems' : `✕ ${st.status}`,
          ok ? 'every step ran' : `${failed} failed · ${skipped} skipped`, `outcome ${tone}`),
      tile(live ? 'Time so far' : 'Total time', clock(st.makespan ?? st.t), delta != null ? `${delta >= 0 ? '+' : '−'}${duration(Math.abs(delta))} vs plan (${clock(st.planned)})` : ''),
      tile('Steps', `${done} / ${total}`, failed || skipped ? `${failed} failed, ${skipped} skipped` : 'all done'),
      tile('Plates read', String(st.measurements.length), st.measurements.length ? [...new Set(st.measurements.map(readLabel))].join(', ') : 'no reads in this protocol'),
      st.failures?.length ? tile('Injected failures', String(st.failures.length), `${st.recoveries} recovery decision(s)`, 'warn') : null);
  }

  data(ctx, rerender) {
    const reads = ctx.state.measurements;
    if (!reads.length) return h('p', { class: 'hint' }, 'This protocol reads no plates. See the Summary and Plate history.');
    return h('div', { class: 'res-reads' }, reads.map((m, i) => this.readCard(m, i, ctx, rerender)));
  }

  readCard(m, index, ctx, rerender) {
    const a = analyzeRead(m, ctx.experiment);
    const key = `${m.labware}#${index}`;
    const mode = this.mode[key] || 'values';
    const picked = this.picked[key] ?? null;
    const pick = (ci) => { this.picked[key] = this.picked[key] === ci ? null : ci; rerender(); };
    const { grid, lo, hi } = plateGrid(m, { mode, analysis: a, selected: picked, onPick: pick });
    const color = ctx.labware?.[m.labware]?.color || '#94a3b8';
    const at = readTimes(ctx.state.measurements, ctx.events).get(m);
    const legend = mode === 'values'
      ? h('div', { class: 'heat-legend' }, h('span', {}, fmt(lo)), h('span', { class: 'heat-scale' }), h('span', {}, fmt(hi)), h('span', { class: 'muted' }, unitOf(m)))
      : h('div', { class: 'heat-legend layout' }, a.conditions.map((c, ci) => h('span', { class: 'chip', onclick: () => pick(ci) },
        h('span', { class: 'swatch', style: `background:${c.info ? CONDITION_COLORS[ci % CONDITION_COLORS.length] : 'var(--grid)'}` }), c.label)));
    const table = h('table', { class: 'res-table' },
      h('thead', {}, h('tr', {}, h('th', {}, 'Condition'), h('th', {}, 'Wells'), h('th', { class: 'r' }, 'n'), h('th', { class: 'r' }, 'Mean'), h('th', { class: 'r' }, 'SD'), h('th', { class: 'r' }, 'CV %'))),
      h('tbody', {}, a.conditions.map((c, ci) => h('tr', { class: `${picked === ci ? 'picked' : ''} ${c.info ? '' : 'muted'}`, onclick: () => pick(ci) },
        h('td', {}, h('span', { class: 'swatch', style: `background:${c.info ? CONDITION_COLORS[ci % CONDITION_COLORS.length] : 'var(--grid)'}` }), c.label),
        h('td', { class: 'mono small' }, wellSummary(c.wells)),
        h('td', { class: 'r' }, String(c.n)), h('td', { class: 'r mono' }, fmt(c.mean)), h('td', { class: 'r mono' }, fmt(c.sd)),
        h('td', { class: `r mono ${c.cv != null && c.cv > 15 && c.info ? 'text-warning' : ''}` }, c.cv != null ? c.cv.toFixed(1) : '—')))));
    const curve = a.variable && a.conditions.filter((c) => c.info).length >= 3;
    return h('div', { class: 'res-card', 'data-plate': m.labware },
      h('div', { class: 'res-card-head' },
        h('span', { class: 'swatch', style: `background:${color}` }), h('strong', {}, m.labware),
        h('span', { class: 'muted' }, `${readLabel(m)} · read at ${clock(at)}`),
        h('span', { class: 'spacer' }),
        h('div', { class: 'segmented small' }, [['values', 'Values'], ['layout', 'Layout']].map(([id, label]) => h('button', {
          class: `seg ${mode === id ? 'active' : ''}`, title: id === 'layout' ? 'Colour wells by what they received (from the protocol)' : 'Colour wells by the value read',
          onclick: () => { this.mode[key] = id; rerender(); },
        }, label))),
        h('button', { class: 'link-btn', title: 'This plate only, as CSV', onclick: () => download(`${slug(ctx.experiment?.name)}-${m.labware}.csv`,
          readsCsv([m], ctx.experiment, { run: ctx.run?.id, experiment: ctx.experiment?.name, version: ctx.run?.version },
            ctx.events.filter((e) => e.type === 'measurement').slice(index, index + 1))) }, 'CSV')),
      h('div', { class: 'res-card-body' },
        h('div', { class: 'res-plate' }, grid, legend),
        h('div', { class: 'res-stats' },
          !a.layoutKnown && h('p', { class: 'hint' }, 'The protocol adds nothing to this plate by transfer, so the wells cannot be grouped into conditions.'),
          table,
          curve && h('div', { class: 'res-curve' },
            h('div', { class: 'section-title' }, 'Standard curve', h('span', { class: 'muted' }, 'replicates, mean ± SD and a linear fit')),
            curveChart(a, m, picked),
            a.fit && h('div', { class: 'res-fit mono' },
              `${unitOf(m) || 'signal'} = ${fmt(a.fit.slope, 4)} × [${a.variable}] ${a.fit.intercept >= 0 ? '+' : '−'} ${fmt(Math.abs(a.fit.intercept), 4)}`,
              h('span', { class: a.fit.r2 >= 0.98 ? 'text-ok' : 'text-warning' }, `  R² = ${a.fit.r2.toFixed(4)}`))),
          !curve && a.conditions.filter((c) => c.info).length === 1 && h('p', { class: 'hint' },
            'Every well received the same thing: the CV is the plate\'s uniformity.'))));
  }

  summary(ctx) {
    const st = ctx.state;
    const end = st.makespan ?? st.t ?? 0;
    // Instrument use, from the events.
    const busy = {};
    const started = {};
    for (const e of ctx.events) {
      const d = e.data;
      if (e.type === 'operation.started') started[d.op] = { t: e.t, instruments: d.instruments || [] };
      if (['operation.completed', 'operation.failed', 'operation.attempt_failed'].includes(e.type) && started[d.op]) {
        for (const i of started[d.op].instruments) busy[i] = (busy[i] || 0) + (e.t - started[d.op].t);
        delete started[d.op];
      }
    }
    const rows = Object.entries(st.instruments).filter(([, i]) => i.kind !== 'virtual')
      .map(([id, i]) => ({ id, name: i.name, busy: busy[id] || 0 })).sort((a, b) => b.busy - a.busy);
    const plates = Object.keys(ctx.labware || {}).filter((id) => ctx.labware[id].tracked);
    const hist = plateHistories(ctx.events, ctx.experiment, plates);
    const waited = Object.values(hist).reduce((a, p) => a + p.waited, 0);
    const result = ctx.run?.result || {};
    const failures = Object.entries(result.failures || {});
    return h('div', { class: 'res-summary' },
      h('div', { class: 'res-block' },
        h('div', { class: 'section-title' }, 'Instrument use', h('span', { class: 'muted' }, `share of the ${clock(end)} run each instrument was working`)),
        rows.map((r) => {
          const u = end ? r.busy / end : 0;
          return h('div', { class: 'util-row' }, h('span', {}, r.name), h('div', { class: 'util-bar' }, h('div', { style: `width:${Math.round(u * 100)}%` })),
            h('span', { class: 'mono' }, `${Math.round(u * 100)}%`), h('small', { class: 'muted' }, duration(r.busy)));
        })),
      h('div', { class: 'res-block' },
        h('div', { class: 'section-title' }, 'Plates'),
        plates.map((p) => h('div', { class: 'util-row' }, h('span', {}, h('span', { class: 'swatch', style: `background:${ctx.labware[p].color}` }), ` ${p}`),
          h('small', {}, `${hist[p].rows.length} steps · in process ${duration(hist[p].busy)} · waited ${duration(hist[p].waited)}`))),
        h('p', { class: 'hint' }, `Plates waited ${duration(waited)} in total between steps (time a plate was ready but its next instrument was not).`)),
      (failures.length > 0 || st.failures?.length > 0) && h('div', { class: 'res-block' },
        h('div', { class: 'section-title' }, 'Problems'),
        (st.failures || []).map((f) => h('div', { class: 'sim-injected' }, '⚡ ', f)),
        failures.map(([op, msg]) => h('div', { class: 'text-error' }, `${ctx.experiment?.operations.find((o) => o.id === op)?.description || op}: ${msg}`))),
      st.warnings.length > 0 && h('div', { class: 'res-block' }, h('div', { class: 'section-title' }, 'Warnings'), st.warnings.map((w) => h('div', { class: 'notice' }, w))));
  }

  history(ctx) {
    const plates = Object.keys(ctx.labware || {}).filter((id) => ctx.labware[id].tracked);
    const hist = plateHistories(ctx.events, ctx.experiment, plates);
    const name = (id) => ctx.instruments?.[id] || id || 'off deck';
    if (!plates.length) return h('p', { class: 'hint' }, 'No plates are tracked in this protocol.');
    return h('div', { class: 'res-history' }, plates.map((p) => h('div', { class: 'res-block' },
      h('div', { class: 'section-title' }, h('span', { class: 'swatch', style: `background:${ctx.labware[p].color}` }), ` ${p}`,
        h('span', { class: 'muted' }, `${hist[p].rows.length} steps · waited ${duration(hist[p].waited)}`)),
      h('table', { class: 'res-table' },
        h('thead', {}, h('tr', {}, h('th', {}, 'Start'), h('th', {}, 'End'), h('th', {}, 'Step'), h('th', {}, 'Where'), h('th', { class: 'r' }, 'Took'), h('th', { class: 'r' }, 'Waited before'))),
        h('tbody', {}, hist[p].rows.map((r) => h('tr', { class: r.status, onclick: () => ctx.onFocusOp?.(r.op) },
          h('td', { class: 'mono' }, clock(r.start)), h('td', { class: 'mono' }, r.end != null ? clock(r.end) : '…'),
          h('td', {}, r.description, r.retried ? h('span', { class: 'badge warn' }, `retried ×${r.retried}`) : '', r.status === 'failed' ? h('span', { class: 'badge err' }, 'failed') : ''),
          h('td', {}, r.to ? `${name(r.from)} → ${name(r.to)}` : r.instruments.map(name).join(', ')),
          h('td', { class: 'r mono' }, r.end != null ? duration(r.end - r.start) : '…'),
          h('td', { class: `r mono ${r.wait > 60 ? 'text-warning' : 'muted'}` }, r.wait > 0.5 ? duration(r.wait) : '—'))))))));
  }
}

function wellSummary(wells) {
  // Whole columns read as 'col 3'; otherwise the first few wells.
  const byCol = {};
  for (const w of wells) (byCol[w.slice(1)] ||= []).push(w);
  const cols = Object.entries(byCol);
  if (cols.every(([, ws]) => ws.length >= 8)) return cols.length > 4 ? `${cols.length} columns` : `col ${cols.map(([c]) => c).join(', ')}`;
  return wells.length > 4 ? `${wells.slice(0, 3).join(', ')} … (${wells.length})` : wells.join(', ');
}
