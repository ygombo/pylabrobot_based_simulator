// Workflow view (bottom panel): the experiment's dependency graph as an SVG.
// Columns are dependency levels (what could run in parallel), lanes are groups (one per plate or
// job). Critical path, issues and the selected operation are highlighted; click selects.

import { h } from './panels.js';

const SVG = 'http://www.w3.org/2000/svg';
const NODE_W = 168;
const NODE_H = 36;
const COL_W = 196;
const ROW_GAP = 8;
const LANE_PAD = 10;
const LABEL_W = 12; // left margin inside the SVG; lane labels are a sticky column beside it
const LANE_LABEL_W = 44;
const PALETTE = ['#3b82f6', '#f97316', '#10b981', '#a78bfa', '#eab308', '#ef4444', '#14b8a6', '#ec4899'];

function s(tag, attrs = {}, ...children) {
  const el = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== undefined && v !== null) el.setAttribute(k, v);
  for (const c of children.flat()) if (c !== null && c !== undefined) el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return el;
}

export const fmtDuration = (sec) => {
  if (sec === null || sec === undefined) return '—';
  if (sec >= 3600) return `${(sec / 3600).toFixed(1)} h`;
  if (sec >= 60) return `${(sec / 60).toFixed(1)} min`;
  return `${Math.round(sec)} s`;
};

export class WorkflowView {
  constructor(root, state, editor, { onAddOperation }) {
    this.root = root;
    this.state = state;
    this.editor = editor;
    this.onAddOperation = onAddOperation;
    for (const type of ['experiment', 'selection', 'runstatus']) state.addEventListener(type, () => this.render());
  }

  roleColor(roleId) {
    const x = this.state.experiment;
    const role = this.state.role(roleId);
    const lab = this.editor.lab;
    if (role?.assigned_instance && lab && x.lab_id === lab.id) {
      const inst = lab.instruments.find((i) => i.id === role.assigned_instance);
      if (inst) return this.editor.color(inst);
    }
    const index = x.instruments.findIndex((r) => r.id === roleId);
    return index >= 0 ? PALETTE[index % PALETTE.length] : '#6b7280';
  }

  render() {
    const x = this.state.experiment;
    const wf = this.state.workflow;
    if (!x) return this.root.replaceChildren(h('p', { class: 'hint' }, 'No experiment loaded.'));
    if (!wf) {
      return this.root.replaceChildren(h('p', { class: 'hint' },
        'The workflow cannot be built while the experiment has broken references or a dependency cycle (see the Experiment tab).'));
    }
    const busiest = wf.requirements.roles[0];
    const busiestName = busiest ? (this.state.role(busiest.role)?.name || busiest.role) : '—';
    const summary = h('div', { class: 'wf-summary' },
      h('span', {}, `${wf.nodes.length} operations · ${wf.levels} levels`),
      h('span', { title: 'Length of the longest chain of dependencies, with unlimited instruments' },
        `critical path ${fmtDuration(wf.dependency_bound_s)}`),
      h('span', { title: 'Total work of the busiest instrument' }, `busiest: ${busiestName} ${fmtDuration(wf.resource_bound_s)}`),
      h('strong', { title: 'No schedule can finish faster than this' }, `makespan ≥ ${fmtDuration(wf.makespan_lower_bound_s)}`),
      h('span', { class: 'wf-legend' }, x.instruments.map((r) =>
        h('span', {}, h('i', { style: `background:${this.roleColor(r.id)}` }), r.name))),
      h('button', { class: 'btn', onclick: () => this.onAddOperation() }, '+ Add operation'));
    this.root.replaceChildren(summary, this.graph(wf));
    this.root.querySelector('.wf-node.selected')?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }

  graph(wf) {
    // Lanes: groups in order of first appearance.
    const lanes = [];
    for (const n of wf.nodes) {
      const g = n.group || '—';
      if (!lanes.includes(g)) lanes.push(g);
    }
    const slots = new Map(); // lane|level -> count
    const pos = new Map();
    const laneRows = new Map(lanes.map((l) => [l, 1]));
    for (const n of wf.nodes) {
      const lane = n.group || '—';
      const key = `${lane}|${n.level}`;
      const row = slots.get(key) || 0;
      slots.set(key, row + 1);
      laneRows.set(lane, Math.max(laneRows.get(lane), row + 1));
      pos.set(n.id, { lane, level: n.level, row });
    }
    let y = 0;
    const laneY = new Map();
    for (const lane of lanes) {
      laneY.set(lane, y);
      y += LANE_PAD * 2 + laneRows.get(lane) * (NODE_H + ROW_GAP) - ROW_GAP;
    }
    const width = LABEL_W + wf.levels * COL_W + 20;
    const height = y;
    const xy = (id) => {
      const p = pos.get(id);
      return { x: LABEL_W + p.level * COL_W, y: laneY.get(p.lane) + LANE_PAD + p.row * (NODE_H + ROW_GAP) };
    };

    const issues = new Map();
    for (const i of this.state.validation?.issues || []) {
      for (const id of i.operation_ids) {
        if (i.severity === 'error' || !issues.has(id)) issues.set(id, i.severity);
      }
    }
    const critical = new Set(wf.critical_path);
    const criticalEdges = new Set(wf.critical_path.slice(1).map((id, k) => `${wf.critical_path[k]}>${id}`));

    const svg = s('svg', { class: 'wf-graph', width, height, viewBox: `0 0 ${width} ${height}` });
    const labels = h('div', { class: 'wf-lanes', style: `width:${LANE_LABEL_W}px;height:${height}px` });
    lanes.forEach((lane, k) => {
      const top = laneY.get(lane);
      const bottom = k + 1 < lanes.length ? laneY.get(lanes[k + 1]) : height;
      svg.append(s('rect', { x: 0, y: top, width, height: bottom - top, class: k % 2 ? 'lane odd' : 'lane' }));
      labels.append(h('div', { class: `wf-lane-label ${k % 2 ? 'odd' : ''}`, style: `top:${top}px;height:${bottom - top}px` }, lane));
    });
    for (const [from, to] of wf.edges) {
      if (!pos.has(from) || !pos.has(to)) continue;
      const a = xy(from), b = xy(to);
      const x1 = a.x + NODE_W, y1 = a.y + NODE_H / 2, x2 = b.x, y2 = b.y + NODE_H / 2;
      const mid = (x1 + x2) / 2;
      svg.append(s('path', {
        d: `M${x1},${y1} C${mid},${y1} ${mid},${y2} ${x2 - 4},${y2}`,
        class: `edge ${criticalEdges.has(`${from}>${to}`) ? 'critical' : ''}`, 'marker-end': 'url(#arrow)',
      }));
    }
    svg.prepend(s('defs', {}, s('marker', { id: 'arrow', viewBox: '0 0 8 8', refX: 4, refY: 4, markerWidth: 6, markerHeight: 6, orient: 'auto' },
      s('path', { d: 'M0,0 L8,4 L0,8 z', class: 'arrowhead' }))));

    for (const n of wf.nodes) {
      const { x, y: ny } = xy(n.id);
      const severity = issues.get(n.id);
      const label = n.description || n.id;
      const runStatus = this.state.runStatus?.[n.id];
      const classes = ['wf-node', critical.has(n.id) && 'critical', severity, n.id === this.state.selectedOp && 'selected',
        runStatus && `run-${runStatus}`].filter(Boolean).join(' ');
      const occ = n.occupancy;
      const tip = [
        `${n.id} (${n.type})`, label,
        `duration ${fmtDuration(n.duration_s)} · earliest start ${fmtDuration(n.earliest_start_s)} · slack ${fmtDuration(n.slack_s)}${n.critical ? ' · critical' : ''}`,
        `uses: ${occ.uses.join(', ') || '—'}`,
        occ.acquires.length ? `places labware on: ${occ.acquires.join(', ')}` : null,
        occ.releases.length ? `takes labware off: ${occ.releases.join(', ')}` : null,
      ].filter(Boolean).join('\n');
      const g = s('g', { class: classes, transform: `translate(${x},${ny})`, 'data-op': n.id },
        s('title', {}, tip),
        s('rect', { width: NODE_W, height: NODE_H, rx: 5, class: 'box' }),
        s('rect', { width: 5, height: NODE_H, rx: 2, fill: this.roleColor(n.role) }),
        s('text', { x: 12, y: 15, class: 'node-title' }, label.length > 24 ? `${label.slice(0, 23)}…` : label),
        s('text', { x: 12, y: 29, class: 'node-sub' }, `${n.type} · ${fmtDuration(n.duration_s)}`),
        severity && s('circle', { cx: NODE_W - 9, cy: 9, r: 4, class: `mark ${severity}` }));
      g.addEventListener('click', () => this.state.selectOp(n.id));
      svg.append(g);
    }
    return h('div', { class: 'wf-scroll' }, h('div', { class: 'wf-inner' }, labels, svg));
  }
}
