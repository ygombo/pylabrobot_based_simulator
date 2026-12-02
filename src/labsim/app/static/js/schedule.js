// Schedule view (bottom panel): alternative plans from labsim.planning compared side by side, and
// a Gantt chart of the chosen one. Instrument lanes show busy operations and plates held;
// plate lanes show each plate's operations and its waiting periods. Times come from the server.

import { h } from './panels.js';
import { fmtDuration } from './workflow.js';

const SVG = 'http://www.w3.org/2000/svg';
const LABEL_W = 150;
const LANE_H = 30;
const AXIS_H = 22;
const GROUP_COLORS = ['#3b82f6', '#f97316', '#10b981', '#a78bfa', '#eab308', '#ec4899', '#14b8a6', '#ef4444'];
const OBJECTIVE_LABELS = { makespan: 'Shortest total time', fifo: 'First come, first served', waiting: 'Least waiting', balance: 'Balanced load (instrument pool)' };

function s(tag, attrs = {}, ...children) {
  const el = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== undefined && v !== null) el.setAttribute(k, v);
  for (const c of children.flat()) if (c !== null && c !== undefined) el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return el;
}

const clock = (t) => {
  t = Math.round(t);
  const hh = Math.floor(t / 3600), mm = Math.floor((t % 3600) / 60), ss = t % 60;
  return hh ? `${hh}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}` : `${mm}:${String(ss).padStart(2, '0')}`;
};

function niceStep(seconds, pixelsPerSecond) {
  const steps = [1, 5, 10, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 43200, 86400];
  return steps.find((st) => st * pixelsPerSecond >= 70) || steps[steps.length - 1];
}

export class ScheduleView {
  constructor(root, state, { guarded, toast }) {
    this.root = root;
    this.state = state;
    this.guarded = guarded;
    this.toast = toast;
    this.zoom = 1;
    for (const type of ['experiment', 'selection', 'plans']) state.addEventListener(type, () => this.render());
    new ResizeObserver(() => { if (!this.root.hidden) this.render(); }).observe(root);
  }

  groupColor(group) {
    const groups = [...new Set(this.state.experiment.operations.map((o) => o.group))];
    const i = groups.indexOf(group);
    return GROUP_COLORS[(i < 0 ? 0 : i) % GROUP_COLORS.length];
  }

  render() {
    const x = this.state.experiment;
    const cmp = this.state.comparison;
    if (!x) return this.root.replaceChildren(h('p', { class: 'hint' }, 'No experiment loaded.'));
    if (!cmp) {
      return this.root.replaceChildren(h('p', { class: 'hint' },
        'No plan: the experiment has broken references or a dependency cycle (see the Experiment tab).'));
    }
    const plan = cmp.plans[this.state.selectedPlan] || cmp.plans[cmp.recommended];
    this.root.replaceChildren(this.table(cmp, plan, x), this.planIssues(plan), this.gantt(plan));
    this.root.querySelector('.gantt-bar.selected')?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }

  table(cmp, selected, x) {
    const stored = x.schedule;
    const stale = (this.state.validation?.issues || []).some((i) => i.code === 'schedule_stale');
    const storedText = stored
      ? `${stale ? 'Stored schedule is out of date' : 'Stored'}: ${OBJECTIVE_LABELS[stored.objective] || stored.objective}, ${clock(stored.makespan_s || 0)}`
      : 'No schedule stored yet';
    const rows = cmp.plans.map((p, i) => h('tr', {
      class: `${p === selected ? 'selected' : ''}`, onclick: () => { this.state.selectedPlan = i; this.state.emit('plans'); },
      title: this.state.objectives?.[p.objective] || '',
    },
    h('td', {}, h('input', { type: 'radio', name: 'plan', checked: p === selected })),
    h('td', {}, OBJECTIVE_LABELS[p.objective] || p.objective, i === cmp.recommended && h('span', { class: 'badge crit', title: cmp.reason }, 'recommended')),
    h('td', { class: 'num' }, p.complete ? clock(p.metrics.makespan_s) : 'incomplete'),
    h('td', { class: 'num' }, `${p.metrics.gap_to_bound >= 0 ? '+' : ''}${(p.metrics.gap_to_bound * 100).toFixed(1)}%`),
    h('td', { class: 'num' }, clock(p.metrics.total_wait_s)),
    h('td', { class: 'num' }, `${Math.round(p.metrics.bottleneck_utilization * 100)}%`),
    h('td', {}, p.issues.filter((iss) => iss.severity !== 'info').length ? h('span', { class: 'text-warning' }, `${p.issues.filter((iss) => iss.severity !== 'info').length} issue(s)`) : '')));
    return h('div', { class: 'plan-head' },
      h('table', { class: 'plans' },
        h('thead', {}, h('tr', {}, ['', 'Objective', 'Total time', 'Above bound', 'Waiting', 'Busiest', ''].map((t) => h('th', {}, t)))),
        h('tbody', {}, rows)),
      h('div', { class: 'plan-actions' },
        h('div', { class: 'hint' }, `Lower bound ${clock(selected.metrics.lower_bound_s)} (no schedule can be shorter). ${cmp.reason}.`),
        h('div', { class: `hint ${stale ? 'text-warning' : ''}` }, storedText),
        h('div', { class: 'button-row tight' },
          h('button', { class: 'btn primary', disabled: !selected.complete, onclick: () => this.store(selected) }, 'Store this schedule'),
          stored && h('button', { class: 'btn subtle', onclick: () => this.clear() }, 'Clear stored'),
          h('span', { class: 'sep' }),
          h('button', { class: 'icon-btn', title: 'Zoom out', onclick: () => { this.zoom = Math.max(1, this.zoom / 2); this.render(); } }, '−'),
          h('button', { class: 'icon-btn', title: 'Zoom in', onclick: () => { this.zoom = Math.min(64, this.zoom * 2); this.render(); } }, '+'))));
  }

  planIssues(plan) {
    const issues = plan.issues.filter((i) => i.severity !== 'info');
    if (!issues.length) return h('div');
    return h('ul', { class: 'issues compact' }, issues.map((i) => h('li', {
      class: `issue ${i.severity}`, onclick: () => i.operation_ids[0] && this.state.selectOp(i.operation_ids[0]),
    }, h('span', { class: 'sev' }, i.severity === 'error' ? '●' : '▲'), i.message)));
  }

  async store(plan) {
    await this.guarded(async () => {
      const x = this.state.experiment;
      const response = await fetch(`/api/experiments/${x.id}/schedule`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ base_version: x.version, objective: plan.objective, allocation: plan.allocation }),
      });
      const body = await response.json();
      if (!response.ok) throw new Error(typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail));
      await this.state.load(x.id);
      await this.state.refreshList();
      this.toast(`Stored the ${OBJECTIVE_LABELS[plan.objective] || plan.objective} schedule as version ${this.state.experiment.version}`);
    });
  }

  async clear() {
    await this.guarded(async () => {
      await this.state.apply([{ type: 'set_schedule', schedule: null }]);
      this.toast('Stored schedule cleared');
    });
  }

  gantt(plan) {
    return renderGantt(plan, {
      width: Math.max(400, (this.root.clientWidth || 900) - 30), zoom: this.zoom,
      groupColor: (g) => this.groupColor(g), selectedOp: this.state.selectedOp,
      onSelect: (op) => this.state.selectOp(op),
    });
  }
}

// A Gantt chart of a plan-shaped object: { lanes: [{instance, name, roles, capacity, busy, holds,
// utilization}], operations: [{operation_id, group, description, start_s, end_s, ready_s,
// waited_s, explanation}], metrics: {makespan_s, lower_bound_s, plate_wait_s} }.
// Options: width, zoom, groupColor, selectedOp, onSelect(opId), cursor (a time to mark),
// boundLabel (what the green line means), span (time axis length).
export function renderGantt(plan, opts) {
  const { width, zoom = 1, groupColor, selectedOp, onSelect } = opts;
  const span = Math.max(opts.span ?? 0, plan.metrics.makespan_s, plan.metrics.lower_bound_s ?? 0, 1);
  const pps = ((width - LABEL_W - 20) / span) * zoom;
  const X = (t) => LABEL_W + t * pps;
  const groups = [...new Set(plan.operations.map((o) => o.group).filter(Boolean))];
  const lanes = [
    ...plan.lanes.map((l) => ({ kind: 'instrument', lane: l })),
    ...groups.map((g) => ({ kind: 'plate', group: g })),
  ];
  const totalW = LABEL_W + span * pps + 30;
  const totalH = AXIS_H + lanes.length * LANE_H + 14;
  const svg = s('svg', { class: 'gantt', width: totalW, height: totalH });

  const bar = (op, start, end, y, height, status) => {
    if (!op) return null;
    const w = Math.max(2, (end - start) * pps);
    const retried = status === 'retried';
    const g = s('g', { class: `gantt-bar ${op.operation_id === selectedOp ? 'selected' : ''} ${retried ? 'retried' : op.status || ''}`, 'data-op': op.operation_id },
      s('title', {}, `${op.operation_id} · ${op.description}\n${clock(start)}–${clock(end)} (${fmtDuration(end - start)})${retried ? '\nattempt failed; tried again' : op.explanation ? `\n${op.explanation}` : ''}`),
      s('rect', { x: X(start), y, width: w, height, rx: 2, fill: groupColor(op.group) }),
      w > 60 && height > 12 && s('text', { x: X(start) + 4, y: y + height / 2 + 4, class: 'bar-text' },
        (op.description || op.operation_id).slice(0, Math.floor(w / 6.2))));
    g.addEventListener('click', () => onSelect?.(op.operation_id));
    return g;
  };

  const step = niceStep(span, pps);
  for (let t = 0; t <= span + 1e-6; t += step) {
    svg.append(s('line', { x1: X(t), x2: X(t), y1: AXIS_H - 4, y2: totalH, class: 'grid' }));
    svg.append(s('text', { x: X(t) + 3, y: 13, class: 'tick' }, clock(t)));
  }
  if (plan.metrics.lower_bound_s != null) {
    const lb = plan.metrics.lower_bound_s;
    svg.append(s('line', { x1: X(lb), x2: X(lb), y1: AXIS_H - 6, y2: totalH, class: 'bound' }, s('title', {}, `${opts.boundLabel || 'Lower bound'} ${clock(lb)}`)));
  }
  svg.append(s('line', { x1: X(plan.metrics.makespan_s), x2: X(plan.metrics.makespan_s), y1: AXIS_H - 6, y2: totalH, class: 'end' },
    s('title', {}, `Finishes at ${clock(plan.metrics.makespan_s)}`)));

  const labels = h('div', { class: 'gantt-labels', style: `width:${LABEL_W}px;height:${totalH}px` });
  const byOp = new Map(plan.operations.map((o) => [o.operation_id, o]));
  lanes.forEach((row, k) => {
    const y = AXIS_H + k * LANE_H;
    svg.append(s('rect', { x: 0, y, width: totalW, height: LANE_H, class: `glane ${row.kind} ${k % 2 ? 'odd' : ''}` }));
    if (row.kind === 'instrument') {
      const l = row.lane;
      labels.append(h('div', { class: 'gantt-label', style: `top:${y}px;height:${LANE_H}px`, title: `${(l.roles || []).join(', ')}${l.capacity ? ` · ${l.capacity} plate place${l.capacity > 1 ? 's' : ''}` : ''}` },
        h('span', {}, l.name), h('small', {}, `${Math.round(l.utilization * 100)}%`)));
      for (const hold of l.holds) {
        svg.append(s('rect', { x: X(hold.start_s), y: y + 2, width: Math.max(1, (hold.end_s - hold.start_s) * pps), height: LANE_H - 4, class: 'hold' },
          s('title', {}, `${hold.labware} on ${l.name}: ${clock(hold.start_s)}–${clock(hold.end_s)}`)));
      }
      // Operations running side by side (plates incubating together) get stacked rows.
      const rowsEnd = [];
      const rowOf = l.busy.map((b) => {
        let r = rowsEnd.findIndex((end) => end <= b.start_s + 1e-6);
        if (r < 0) { r = rowsEnd.length; rowsEnd.push(0); }
        rowsEnd[r] = b.end_s;
        return r;
      });
      const barH = (LANE_H - 12) / Math.max(1, rowsEnd.length);
      for (const d of l.down || []) {
        svg.append(s('rect', { x: X(d.start_s), y: y + 1, width: Math.max(2, (d.end_s - d.start_s) * pps), height: LANE_H - 2, class: 'down' },
          s('title', {}, `${l.name} down ${clock(d.start_s)}–${clock(d.end_s)}${d.reason ? `: ${d.reason}` : ''}`)));
      }
      l.busy.forEach((b, i) => svg.append(bar(byOp.get(b.operation_id), b.start_s, b.end_s, y + 6 + rowOf[i] * barH, barH, b.status)));
    } else {
      const wait = plan.metrics.plate_wait_s?.[row.group];
      labels.append(h('div', { class: 'gantt-label plate', style: `top:${y}px;height:${LANE_H}px` },
        h('span', {}, `Plate ${row.group}`), wait != null ? h('small', {}, `waits ${clock(wait)}`) : ''));
      for (const o of plan.operations.filter((op) => op.group === row.group)) {
        if (o.waited_s > 0.5) {
          svg.append(s('rect', { x: X(o.ready_s), y: y + 11, width: (o.start_s - o.ready_s) * pps, height: 8, class: 'wait' },
            s('title', {}, `${o.operation_id} waits ${clock(o.waited_s)}: ${o.explanation}`)));
        }
        svg.append(bar(o, o.start_s, o.end_s, y + 9, 12));
      }
    }
  });
  if (opts.cursor != null) {
    svg.append(s('line', { x1: X(opts.cursor), x2: X(opts.cursor), y1: 0, y2: totalH, class: 'cursor' }, s('title', {}, clock(opts.cursor))));
  }
  return h('div', { class: 'gantt-scroll' }, h('div', { class: 'gantt-inner' }, labels, svg));
}
