// Playback of recordings (labsim.playback on the server). Everything here comes from the
// recording alone: the experiment, the lab layout and the instrument definitions it ran with,
// its timeline, and windows of its events. Nothing talks to the engine, the experiment store or
// the lab store, and nothing can be changed.
//
//   RecordingSource   what a SimPlayer plays a recording from (windows of events around the playhead)
//   recordedLayout    a read-only layout model for the 3D viewport (the recorded lab)
//   PlaybackTimeline  the interactive timeline: instrument lanes, plates and their waits,
//                     transfers, and markers (errors, warnings, readings, run events)

import { Editor } from './editor.js';
import { h } from './panels.js';

const SVG = 'http://www.w3.org/2000/svg';
const GROUP_COLORS = ['#3b82f6', '#f97316', '#10b981', '#a78bfa', '#eab308', '#ec4899', '#14b8a6', '#ef4444'];

async function get(path) {
  const response = await fetch(path);
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : `HTTP ${response.status}`);
  return data;
}

export const clock = (t) => {
  if (t == null || !Number.isFinite(t)) return '—';
  const neg = t < 0;
  t = Math.abs(t);
  const whole = Math.floor(t + 1e-9);
  const hh = Math.floor(whole / 3600), mm = Math.floor((whole % 3600) / 60), ss = whole % 60;
  const frac = t - whole >= 0.05 ? `.${Math.floor((t - whole) * 10 + 1e-6)}` : '';
  return `${neg ? '-' : ''}${hh}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}${frac}`;
};

// "1:02:03", "62:03", "3723", "3723.5", "1h2m3s" -> seconds (null when unreadable).
export function parseClock(text) {
  text = String(text).trim();
  if (!text) return null;
  const units = text.match(/^(?:(\d+(?:\.\d+)?)h)?\s*(?:(\d+(?:\.\d+)?)m)?\s*(?:(\d+(?:\.\d+)?)s)?$/i);
  if (units && (units[1] || units[2] || units[3])) return (Number(units[1] || 0) * 3600) + (Number(units[2] || 0) * 60) + Number(units[3] || 0);
  const parts = text.split(':');
  if (parts.length > 3 || parts.some((p) => !/^\d+(\.\d+)?$/.test(p))) return null;
  return parts.reduce((sum, p) => sum * 60 + Number(p), 0);
}

// A state from the server (labsim.engine.events.SimState) in the player's shape (player.js).
export function fromServerState(py, timeline, seq) {
  const kinds = Object.fromEntries(timeline.instruments.map((i) => [i.id, i.kind]));
  const map = (o, f) => Object.fromEntries(Object.entries(o || {}).map(([k, v]) => [k, f(v, k)]));
  const failed = timeline.markers.find((m) => m.type === 'run.failed' && m.seq <= seq);
  return {
    status: py.status, t: py.t, speed: py.speed, planned: timeline.planned_s, makespan: py.makespan_s, ok: py.ok,
    experimentId: py.experiment_id, version: py.version,
    instruments: map(py.instruments, (i, id) => ({ name: i.name, kind: kinds[id], state: i.state, op: i.operation, commands: i.commands, fault: i.fault })),
    labware: { ...py.labware },
    moving: map(py.moving, (m) => ({ from: m.from, to: m.to, op: m.op, start: m.start_s })),
    operations: map(py.operations, (o) => ({ status: o.status, start: o.start_s, end: o.end_s, instruments: o.instruments, error: o.error, attempt: o.attempt, delay: o.delay_s })),
    measurements: timeline.measurements.filter((m) => m.seq <= seq).map((m) => m.data),
    warnings: [...py.warnings, ...(failed ? [failed.label] : [])],
    events: py.events,
    recoveries: py.recoveries || 0, resources: { ...(py.resources || {}) }, failures: timeline.injected || [],
  };
}

export class RecordingSource {
  static async open(recordingId) {
    return new RecordingSource(recordingId, await get(`/api/recordings/${recordingId}/playback`));
  }

  constructor(recordingId, opened) {
    this.id = recordingId;
    this.context = opened.context;
    this.annotations = opened.annotations;
    this.timeline = opened.timeline;
    this.latest = fromServerState(opened.final_state, this.timeline, this.timeline.last_seq);
    this.requests = 0; // windows fetched (for tests and the status line)
  }

  get base() {
    return `/api/recordings/${this.id}/playback`;
  }

  async window(t0, t1) {
    this.requests += 1;
    const w = await get(`${this.base}/window?t0=${t0}&t1=${t1}`);
    return { base: fromServerState(w.base_state, this.timeline, w.base_seq), baseSeq: w.base_seq, events: w.events, validTo: w.valid_to };
  }

  step(seq, t, direction, unit) {
    return get(`${this.base}/step?seq=${seq}&t=${t}&direction=${direction}&unit=${unit}`);
  }

  transferEnd(labware, start) {
    return this.timeline.transfers.find((x) => x.labware === labware && Math.abs(x.start_s - start) < 1e-6)?.end_s ?? null;
  }
}

// The recorded lab as a read-only layout model (an editor nobody edits: the viewport reads it).
export function recordedLayout(context) {
  if (!context.layout) return null;
  const model = new Editor();
  model.setDefinitions(context.definitions || []);
  model.setLab(JSON.parse(JSON.stringify(context.layout)));
  return model;
}

// Interactive timeline.

function s(tag, attrs = {}, ...children) {
  const el = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== undefined && v !== null && v !== false) el.setAttribute(k, v);
  for (const c of children.flat()) if (c !== null && c !== undefined && c !== false) el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return el;
}

function niceStep(pps) {
  const steps = [1, 2, 5, 10, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 43200, 86400];
  return steps.find((st) => st * pps >= 80) || steps[steps.length - 1];
}

const LABEL_W = 150;
const ROW = 24;
const AXIS = 20;

// selection: { kind: 'operation' | 'event' | 'transfer', id | seq | index }
export class PlaybackTimeline {
  constructor({ onSeek, onSelect }) {
    this.onSeek = onSeek;
    this.onSelect = onSelect;
    this.zoom = 1;
    this.el = h('div', { class: 'pb-timeline' });
    this.scroll = h('div', { class: 'pb-scroll' });
    this.labels = h('div', { class: 'pb-labels' });
    this.toolbar = h('div', { class: 'pb-tl-bar' });
    this.el.append(this.toolbar, h('div', { class: 'pb-body' }, this.labels, this.scroll));
    this.key = null;
  }

  // Rebuild only when what is drawn changes; the cursor moves on its own (setCursor).
  update(timeline, { experiment, selection, width }) {
    const key = JSON.stringify([timeline.recording_id, this.zoom, selection, Math.round(width)]);
    if (key === this.key) return this.el;
    this.key = key;
    this.timeline = timeline;
    const ops = new Map((experiment?.operations || []).map((o) => [o.id, o]));
    const groups = [...new Set(timeline.operations.map((o) => o.group).filter(Boolean))];
    const color = (g) => GROUP_COLORS[Math.max(0, groups.indexOf(g)) % GROUP_COLORS.length];
    const span = Math.max(timeline.duration_s, timeline.planned_s || 0, 1);
    const inner = Math.max(200, width - LABEL_W - 16);
    const pps = (inner / span) * this.zoom;
    this.pps = pps;
    const X = (t) => t * pps;
    const W = span * pps + 20;

    const rows = [
      ...timeline.lanes.map((lane) => ({ kind: 'lane', lane })),
      ...groups.map((g) => ({ kind: 'group', group: g })),
      { kind: 'transfers' },
      { kind: 'markers' },
    ];
    const H = AXIS + rows.length * ROW + 6;
    this.height = H;
    const svg = s('svg', { class: 'pb-svg', width: W, height: H });
    this.svg = svg;
    const sel = selection || {};

    const step = niceStep(pps);
    for (let t = 0; t <= span + 1e-6; t += step) {
      svg.append(s('line', { x1: X(t), x2: X(t), y1: AXIS - 4, y2: H, class: 'grid' }));
      svg.append(s('text', { x: X(t) + 3, y: 12, class: 'tick' }, clock(t).replace(/^0:/, '')));
    }
    svg.append(s('rect', { x: 0, y: 0, width: W, height: AXIS, class: 'pb-axis' }));

    const labels = [];
    const opBar = (o, start, end, y, height, extra = '') => {
      const w = Math.max(2, (end - start) * pps);
      const x = ops.get(o.op || o.id);
      const id = o.op || o.id;
      const status = o.status;
      const note = status === 'failed' ? '\nFAILED' : status === 'retried' ? '\nattempt failed; tried again' : '';
      const g = s('g', { class: `pb-bar ${status} ${sel.kind === 'operation' && sel.id === id ? 'selected' : ''} ${extra}`, 'data-op': id },
        s('title', {}, `${id} · ${x?.description || ''}\n${clock(start)} – ${clock(end)} (${clock(end - start)})${note}`),
        s('rect', { x: X(start), y, width: w, height, rx: 2, fill: color(x?.group ?? o.group) }),
        w > 50 && height >= 12 && s('text', { x: X(start) + 3, y: y + height / 2 + 4, class: 'bar-text' }, (x?.description || id).slice(0, Math.floor(w / 6.2))));
      g.addEventListener('click', (e) => { e.stopPropagation(); this.onSelect({ kind: 'operation', id }); });
      return g;
    };

    rows.forEach((row, k) => {
      const y = AXIS + k * ROW;
      svg.append(s('rect', { x: 0, y, width: W, height: ROW, class: `pb-row ${row.kind} ${k % 2 ? 'odd' : ''}` }));
      if (row.kind === 'lane') {
        const l = row.lane;
        labels.push(h('div', { class: 'pb-label', style: `top:${y}px`, title: `${l.kind} · busy ${clock(l.busy_s)} (${Math.round((l.busy_s / span) * 100)}%)` },
          h('span', {}, l.name), h('small', {}, `${Math.round((l.busy_s / span) * 100)}%`)));
        for (const hold of timeline.holds.filter((x) => x.instance === l.instance)) {
          svg.append(s('rect', { x: X(hold.start_s), y: y + 2, width: Math.max(1, (hold.end_s - hold.start_s) * pps), height: ROW - 4, class: 'hold' },
            s('title', {}, `${hold.labware} on ${l.name}: ${clock(hold.start_s)} – ${clock(hold.end_s)}`)));
        }
        for (const d of (timeline.downtime || []).filter((x) => x.instance === l.instance)) {
          svg.append(s('rect', { x: X(d.start_s), y: y + 1, width: Math.max(2, (d.end_s - d.start_s) * pps), height: ROW - 2, class: 'pb-down' },
            s('title', {}, `${l.name} down ${clock(d.start_s)} – ${clock(d.end_s)}${d.repaired ? '' : ' (not repaired)'}${d.reason ? `: ${d.reason}` : ''}`)));
        }
        const rowsEnd = [];
        const rowOf = l.intervals.map((b) => {
          let r = rowsEnd.findIndex((end) => end <= b.start_s + 1e-6);
          if (r < 0) { r = rowsEnd.length; rowsEnd.push(0); }
          rowsEnd[r] = b.end_s;
          return r;
        });
        const barH = (ROW - 8) / Math.max(1, rowsEnd.length);
        l.intervals.forEach((b, i) => svg.append(opBar(b, b.start_s, b.end_s, y + 4 + rowOf[i] * barH, barH)));
      } else if (row.kind === 'group') {
        const list = timeline.operations.filter((o) => o.group === row.group && o.start_s != null);
        const waited = list.reduce((sum, o) => sum + o.waited_s, 0);
        labels.push(h('div', { class: 'pb-label plate', style: `top:${y}px` }, h('span', {}, `Plate ${row.group}`), waited > 0.5 ? h('small', {}, `waits ${clock(waited)}`) : ''));
        for (const o of list) {
          for (const a of o.attempts || []) svg.append(opBar({ ...o, status: 'retried' }, a.start_s, a.end_s, y + 7, 10));
          if (o.waited_s > 0.5) {
            svg.append(s('rect', { x: X(o.ready_s), y: y + 9, width: Math.max(1, o.waited_s * pps), height: 6, class: 'wait' },
              s('title', {}, `${o.id} waited ${clock(o.waited_s)}: ready at ${clock(o.ready_s)}, started at ${clock(o.start_s)}`)));
          }
          svg.append(opBar(o, o.start_s, o.end_s ?? timeline.duration_s, y + 7, 10));
        }
      } else if (row.kind === 'transfers') {
        labels.push(h('div', { class: 'pb-label', style: `top:${y}px` }, h('span', {}, 'Transfers'), h('small', {}, String(timeline.transfers.length))));
        timeline.transfers.forEach((tr, i) => {
          const end = tr.end_s ?? timeline.duration_s;
          const selected = sel.kind === 'transfer' && sel.index === i;
          const g = s('g', { class: `pb-transfer ${selected ? 'selected' : ''}`, 'data-index': i },
            s('title', {}, `${tr.labware}: ${tr.source ?? 'off deck'} → ${tr.target ?? 'off deck'}\n${clock(tr.start_s)} – ${clock(end)}${tr.op ? ` (${tr.op})` : ''}`),
            s('rect', { x: X(tr.start_s), y: y + 7, width: Math.max(3, (end - tr.start_s) * pps), height: 10, rx: 5 }));
          g.addEventListener('click', (e) => { e.stopPropagation(); this.onSelect({ kind: 'transfer', index: i }); });
          svg.append(g);
        });
      } else {
        labels.push(h('div', { class: 'pb-label', style: `top:${y}px` }, h('span', {}, 'Events'), h('small', {}, String(timeline.markers.length))));
        for (const m of timeline.markers) {
          const x = X(m.t);
          const selected = sel.kind === 'event' && sel.seq === m.seq;
          const shape = m.type === 'measurement'
            ? s('path', { d: `M${x},${y + 5} l5,7 l-5,7 l-5,-7 z` })
            : s('rect', { x: x - 2, y: y + 4, width: 4, height: ROW - 8 });
          const g = s('g', { class: `pb-marker ${m.severity} ${m.type.replace('.', '-')} ${selected ? 'selected' : ''}`, 'data-seq': m.seq },
            s('title', {}, `${clock(m.t)} · ${m.label}`), shape);
          g.addEventListener('click', (e) => { e.stopPropagation(); this.onSelect({ kind: 'event', seq: m.seq, t: m.t }); });
          svg.append(g);
        }
      }
    });
    if (timeline.planned_s) {
      svg.append(s('line', { x1: X(timeline.planned_s), x2: X(timeline.planned_s), y1: AXIS - 6, y2: H, class: 'bound' }, s('title', {}, `Planned end ${clock(timeline.planned_s)}`)));
    }
    svg.append(s('line', { x1: X(timeline.duration_s), x2: X(timeline.duration_s), y1: AXIS - 6, y2: H, class: 'end' }, s('title', {}, `Recording ends ${clock(timeline.duration_s)}`)));
    this.cursor = s('line', { x1: 0, x2: 0, y1: 0, y2: H, class: 'cursor' });
    svg.append(this.cursor);
    svg.addEventListener('click', (e) => {
      const rect = svg.getBoundingClientRect();
      this.onSeek(Math.max(0, Math.min(timeline.duration_s, (e.clientX - rect.left) / pps)));
    });

    this.labels.replaceChildren(...labels);
    this.labels.style.height = `${H}px`;
    this.scroll.replaceChildren(svg);
    this.toolbar.replaceChildren(
      h('span', { class: 'section-title inline' }, 'Timeline'),
      h('span', { class: 'muted' }, `click to seek · bars: operations by plate · hatched: waiting · grey: plate held · pills: transfers · ticks: events${(timeline.downtime || []).length ? ' · red band: instrument down' : ''}`),
      h('span', { class: 'spacer' }),
      h('button', { class: 'icon-btn', title: 'Zoom out', disabled: this.zoom <= 1, onclick: () => this.setZoom(this.zoom / 2) }, '−'),
      h('span', { class: 'mono muted' }, `${this.zoom}×`),
      h('button', { class: 'icon-btn', title: 'Zoom in', disabled: this.zoom >= 256, onclick: () => this.setZoom(this.zoom * 2) }, '+'),
      h('button', { class: 'btn subtle', title: 'Show the whole recording', disabled: this.zoom === 1, onclick: () => this.setZoom(1) }, 'Fit'));
    return this.el;
  }

  setZoom(zoom) {
    const centre = this.cursorT ?? 0;
    this.zoom = Math.max(1, Math.min(256, zoom));
    this.key = null;
    this.onZoom?.();
    this.follow(centre, true);
  }

  // Move the cursor (and keep it in view when zoomed in).
  setCursor(t) {
    this.cursorT = t;
    if (!this.cursor) return;
    const x = t * this.pps;
    this.cursor.setAttribute('x1', x);
    this.cursor.setAttribute('x2', x);
    this.follow(t);
  }

  follow(t, centre = false) {
    const x = t * (this.pps || 0);
    const view = this.scroll.clientWidth;
    if (!view) return;
    if (centre || x < this.scroll.scrollLeft + 20 || x > this.scroll.scrollLeft + view - 20) {
      this.scroll.scrollLeft = Math.max(0, x - view / 2);
    }
  }
}
