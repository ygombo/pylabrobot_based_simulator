// What-if analysis (bottom panel): scenarios of the current experiment, planned by the server
// (labsim.whatif) and compared with the baseline: total time, waiting, bottleneck, utilization
// per instrument, Gantt charts on one time scale, and recorded simulations of any scenario.
// Suggested scenarios come from the bottleneck analysis. Also compares two recordings.
//
// Nothing here changes the experiment or the lab: scenarios are stored beside the experiment and
// evaluated on copies on the server.

import { FailureEditor } from './failures.js';
import { h } from './panels.js';
import { renderGantt } from './schedule.js';

const GROUP_COLORS = ['#3b82f6', '#f97316', '#10b981', '#a78bfa', '#eab308', '#ec4899', '#14b8a6', '#ef4444'];
const OBJECTIVE_LABELS = { makespan: 'Shortest total time', fifo: 'First come, first served', waiting: 'Least waiting', balance: 'Balanced load' };

async function request(method, path, body) {
  const options = { method, headers: {} };
  if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = data?.detail;
    throw new Error(typeof detail === 'string' ? detail : Array.isArray(detail) ? detail.map((d) => `${(d.loc || []).slice(1).join('.')}: ${d.msg}`).join('; ') : JSON.stringify(detail));
  }
  return data;
}

export const clock = (t) => {
  if (t == null) return '—';
  t = Math.round(t);
  const hh = Math.floor(t / 3600), mm = Math.floor((t % 3600) / 60), ss = t % 60;
  return hh ? `${hh}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}` : `${mm}:${String(ss).padStart(2, '0')}`;
};
const signed = (s) => (s == null ? '—' : `${s < -0.5 ? '−' : '+'}${clock(Math.abs(s))}`);
const pct = (r) => `${r < 0 ? '−' : ''}${Math.abs(r) < 0.1 ? (Math.abs(r) * 100).toFixed(1) : Math.round(Math.abs(r) * 100)}%`;
const key = (r) => r.scenario_id ?? 'baseline';

export class WhatIfView {
  constructor(root, experiments, editor, { toast, guarded, onPlayback }) {
    this.root = root;
    this.experiments = experiments;
    this.editor = editor;
    this.handlers = { toast, guarded, onPlayback };
    this.comparison = null; // labsim.whatif ScenarioComparison of the current version
    this.scenarios = []; // stored scenarios (for editing)
    this.suggestions = null; // generated scenarios, shown until hidden or the experiment changes
    this.selected = null; // 'baseline' or a scenario id
    this.editing = null; // { id (null for a new one), scenario }
    this.lab = null; // the experiment's saved lab (instruments to add or take out of service)
    this.pending = new Map(); // scenario key -> run id being simulated
    this.recordings = null; // a recording comparison, shown instead of the scenarios
    this.loadedFor = null;
    this.stale = true;
    experiments.addEventListener('experiment', () => this.onExperiment());
    new ResizeObserver(() => { if (!this.root.hidden) this.renderSoon(); }).observe(root);
  }

  experiment() { return this.experiments.experiment; }

  async onExperiment() {
    this.stale = true;
    if (!this.root.hidden) await this.load();
  }

  // Called when the tab is shown.
  async show() {
    // Comparisons need room: make the bottom panel at least half the window (up to 420 px).
    const want = Math.min(420, Math.round(window.innerHeight * 0.5));
    const panel = this.root.closest('.panel.bottom');
    if (panel && panel.getBoundingClientRect().height < want) document.body.style.setProperty('--bottom', `${want}px`);
    if (this.stale) await this.load();
    else this.render();
  }

  async load() {
    const x = this.experiment();
    this.stale = false;
    if (!x) {
      this.comparison = null;
      return this.render();
    }
    const loadKey = `${x.id}@${x.version}`;
    if (loadKey !== this.loadedFor) {
      if (this.loadedFor?.split('@')[0] !== x.id) { this.selected = null; this.editing = null; }
      this.suggestions = null;
    }
    this.loadedFor = loadKey;
    try {
      const [comparison, scenarios, lab] = await Promise.all([
        request('POST', `/api/experiments/${x.id}/whatif`, { version: x.version }),
        request('GET', `/api/experiments/${x.id}/scenarios`),
        x.lab_id ? request('GET', `/api/labs/${x.lab_id}`).catch(() => null) : null,
      ]);
      // The experiment may have changed while waiting; only the latest answer is shown.
      if (this.loadedFor !== loadKey) return;
      Object.assign(this, { comparison, scenarios, lab, error: null });
    } catch (e) {
      this.comparison = null;
      this.error = e.message;
    }
    this.render();
  }

  renderSoon() {
    clearTimeout(this.renderTimer);
    this.renderTimer = setTimeout(() => this.render(), 80);
  }

  results() {
    return this.comparison ? [this.comparison.baseline, ...this.comparison.scenarios] : [];
  }

  current() {
    const all = this.results();
    return all.find((r) => key(r) === this.selected)
      || all.find((r) => r.scenario_id && r.scenario_id === this.comparison?.recommended) || all[0] || null;
  }

  render() {
    if (this.recordings) return this.renderRecordings();
    const x = this.experiment();
    if (!x) return this.root.replaceChildren(h('p', { class: 'hint' }, 'No experiment loaded.'));
    if (this.error) return this.root.replaceChildren(h('p', { class: 'hint text-error' }, `What-if analysis is not available: ${this.error}`));
    if (!this.comparison) return this.root.replaceChildren(h('p', { class: 'hint' }, 'Planning scenarios…'));
    const cmp = this.comparison;
    const head = h('div', { class: 'wi-head' },
      h('div', {},
        h('strong', {}, `What-if · ${x.name} v${x.version}`),
        h('div', { class: 'hint' }, 'Scenarios are planned on copies of the experiment and lab; nothing here changes them. ', cmp.reason, '.')),
      h('div', { class: 'button-row tight' },
        h('button', { class: 'btn primary', onclick: () => this.edit(null) }, 'New scenario'),
        h('button', { class: 'btn', title: 'Scenarios aimed at the bottleneck, each planned to show its gain', onclick: () => this.suggest() }, 'Suggest improvements')));
    const sel = this.current();
    this.root.replaceChildren(...[head,
      this.editing && this.renderEditor(),
      this.table(cmp, sel),
      this.suggestions && this.renderSuggestions(),
      sel && this.details(sel, cmp.baseline)].filter(Boolean));
  }

  table(cmp, sel) {
    const rows = this.results().map((r) => {
      const baseline = !r.scenario_id;
      const problems = r.issues.filter((i) => i.severity !== 'info');
      const delta = r.delta_s;
      const sim = r.simulated;
      const running = this.pending.has(key(r));
      const b = r.bottleneck;
      return h('tr', { class: `${r === sel ? 'selected' : ''}`, dataset: { scenario: key(r) }, onclick: () => { this.selected = key(r); this.render(); } },
        h('td', {},
          h('div', { class: 'wi-name' }, baseline ? 'Baseline' : r.name,
            r.source === 'generated' && h('span', { class: 'badge', title: r.rationale }, 'suggested'),
            r.source === 'ai' && h('span', { class: 'badge', title: `Proposed by the assistant: ${r.rationale}` }, 'AI'),
            r.scenario_id && r.scenario_id === cmp.recommended && h('span', { class: 'badge crit', title: cmp.reason }, 'best'),
            r.failures?.length > 0 && h('span', { class: 'badge warn', title: `Failures injected when simulated (the plan assumes none):\n${r.failures.join('\n')}` }, '⚡ failures')),
          h('small', {}, baseline ? `${OBJECTIVE_LABELS[r.objective] || r.objective} · ${r.allocation === 'pool' ? 'instrument pool' : 'assigned instruments'}` : r.changes.join(' · ') || 'no changes')),
        h('td', { class: 'num' }, r.makespan_s != null ? clock(r.makespan_s) : h('span', { class: 'text-error' }, 'infeasible')),
        h('td', { class: `num ${delta < -0.5 ? 'text-ok' : delta > 0.5 ? 'text-error' : ''}` },
          baseline || delta == null ? '—'
            : r.failures?.length && Math.abs(delta) < 0.5 ? h('span', { class: 'muted', title: 'Plans never include failures: the Simulated column shows what they cost' }, 'same plan')
              : `${signed(delta)} (${pct(r.delta_ratio)})`),
        h('td', { class: 'num' }, clock(r.total_wait_s)),
        h('td', { title: b.summary }, b.limited_by === 'instrument' ? `${b.name} ${Math.round(b.utilization * 100)}%` : b.limited_by),
        h('td', { class: 'num' }, running ? h('span', { class: 'muted' }, 'simulating…')
          : sim ? h('span', { title: sim.overruns.length ? `Took longer than planned: ${sim.overruns.map((o) => `${o.operation_id} ${clock(o.simulated_s)} (planned ${clock(o.planned_s)})`).join(', ')}` : 'As planned' },
            sim.makespan_s != null ? clock(sim.makespan_s) : sim.status,
            r.failures?.length > 0 && sim.vs_baseline_s != null
              ? h('span', { class: sim.vs_baseline_s > 0.5 ? 'text-error' : 'text-ok', title: 'Against the baseline’s simulation: what the failures cost' }, ` (${signed(sim.vs_baseline_s)} vs baseline run)`)
              : sim.vs_plan_s != null && Math.abs(sim.vs_plan_s) > Math.max(1, 0.05 * (r.makespan_s || 0)) && h('span', { class: 'text-warning' }, ` (${signed(sim.vs_plan_s)} vs plan)`),
            (sim.failed > 0 || sim.skipped > 0) && h('span', { class: 'text-error', title: 'Operations that failed / were skipped in the simulation' }, ` ✗${sim.failed}/${sim.skipped}`))
            : h('span', { class: 'muted' }, 'not simulated')),
        h('td', {}, problems.length ? h('span', { class: problems.some((i) => i.severity === 'error') ? 'text-error' : 'text-warning', title: problems.map((i) => i.message).join('\n') }, `▲ ${problems.length}`) : ''),
        h('td', {}, h('div', { class: 'wi-actions' },
          h('button', { class: 'btn', disabled: running || !r.feasible, title: 'Run this scenario in the simulation engine (recorded)', onclick: (e) => { e.stopPropagation(); this.simulate(r); } }, sim ? 'Simulate again' : 'Simulate'),
          sim?.recording_id && h('button', { class: 'btn', onclick: (e) => { e.stopPropagation(); this.handlers.onPlayback(sim.recording_id); } }, 'Play back'),
          !baseline && h('button', { class: 'btn', onclick: (e) => { e.stopPropagation(); this.edit(r.scenario_id); } }, 'Edit'),
          !baseline && h('button', { class: 'btn subtle', onclick: (e) => { e.stopPropagation(); this.remove(r); } }, 'Delete'))));
    });
    return h('div', { class: 'wi-table' }, h('table', { class: 'plans wi' },
      h('thead', {}, h('tr', {}, ['Scenario', 'Planned', 'vs baseline', 'Waiting', 'Bottleneck', 'Simulated', '', ''].map((t) => h('th', {}, t)))),
      h('tbody', {}, rows)),
      cmp.scenarios.length === 0 && h('p', { class: 'hint' }, 'No scenarios yet. Make one with “New scenario”, or let “Suggest improvements” propose some from the bottleneck.'));
  }

  details(r, baseline) {
    const isBase = !r.scenario_id;
    const b = r.bottleneck;
    const chain = b.chain.map((st, i) => h('span', { class: `wi-step ${st.link}`, title: `${st.description}\n${clock(st.start_s)}–${clock(st.end_s)}${st.waited_for ? `\nwaited ${clock(st.waited_s)} for ${st.waited_for}` : ''}` },
      i ? (st.link === 'instrument' ? ' ⇢ ' : ' → ') : '', st.operation_id));
    const sim = r.simulated;
    const baseSim = baseline.simulated;
    const info = h('div', { class: 'wi-info' },
      h('div', { class: 'section-title' }, isBase ? 'Baseline' : r.name),
      r.rationale && h('div', { class: 'hint' }, r.rationale),
      ...r.issues.filter((i) => i.severity !== 'info').map((i) => h('div', { class: i.severity === 'error' ? 'text-error' : 'text-warning' }, `▲ ${i.message}`)),
      ...r.notes.map((n) => h('div', { class: 'hint' }, n)),
      h('div', { class: 'wi-bottleneck' }, h('strong', {}, b.limited_by === 'instrument' ? `Bottleneck: ${b.name}` : b.limited_by === 'dependencies' ? 'Limited by dependencies' : 'No bottleneck'), h('div', {}, b.summary)),
      chain.length > 0 && h('div', { class: 'wi-chain', title: '→ dependency · ⇢ waited for an instrument' }, h('span', { class: 'muted' }, 'Critical chain: '), chain),
      r.failures?.length > 0 && h('div', { class: 'wi-failures' },
        h('strong', {}, '⚡ Failures when simulated'), h('ul', {}, r.failures.map((f) => h('li', {}, f))),
        !sim && h('div', { class: 'hint' }, 'The plan above assumes no failures. Simulate this scenario (and the baseline) to see what they cost.')),
      sim && h('div', { class: 'wi-sim' },
        h('div', {}, `Simulated ${clock(sim.makespan_s)} (${sim.status}${sim.ok === false ? ', with failures' : ''})`,
          sim.vs_plan_s != null && `, ${signed(sim.vs_plan_s)} against the plan.`),
        sim.injected?.length > 0 && h('div', { class: sim.vs_baseline_s > 0.5 || sim.failed ? 'text-error' : 'text-ok' },
          sim.vs_baseline_s != null ? `The failures cost ${signed(sim.vs_baseline_s)} against the baseline run (${clock(baseSim.makespan_s)})` : 'Simulate the baseline to see what the failures cost',
          sim.failed || sim.skipped ? `; ${sim.failed} operation(s) failed, ${sim.skipped} skipped.` : '; every operation finished.'),
        (Object.keys(sim.recoveries || {}).length > 0 || sim.downtime_s > 0) && h('div', { class: 'hint' },
          Object.keys(sim.recoveries || {}).length ? `Recovery: ${Object.entries(sim.recoveries).map(([a, n]) => `${a} ${n}`).join(', ')}` : '',
          sim.retried ? ` · ${sim.retried} operation(s) retried` : '', sim.downtime_s > 0 ? ` · instruments down ${clock(sim.downtime_s)}` : ''),
        sim.overruns.length > 0 && h('div', { class: 'text-warning' }, 'Took longer than planned: ',
          sim.overruns.map((o) => `${o.operation_id} ${clock(o.simulated_s)} instead of ${clock(o.planned_s)}`).join(', ')),
        h('div', { class: 'button-row tight' },
          h('button', { class: 'btn', onclick: () => this.handlers.onPlayback(sim.recording_id) }, 'Play back'),
          !isBase && baseSim?.recording_id && h('button', { class: 'btn', title: 'The baseline run and this scenario’s run on aligned timelines',
            onclick: () => this.compareRecordings(baseSim.recording_id, sim.recording_id) }, 'Compare with the baseline run'))));
    return h('div', { class: 'wi-details' },
      h('div', { class: 'wi-cols' }, info, this.utilization(isBase ? null : baseline, r)),
      this.gantts(isBase ? [r] : [baseline, r]));
  }

  // Utilization per instrument: the baseline's (grey) against the scenario's (blue).
  utilization(baseline, r) {
    const names = new Map();
    for (const l of [...(baseline?.lanes || []), ...r.lanes]) names.set(l.instance, l.name);
    const of = (res, iid) => res?.lanes.find((l) => l.instance === iid);
    const rows = [...names.keys()].sort((a, b) => (of(r, b)?.busy_s || 0) - (of(r, a)?.busy_s || 0)).map((iid) => {
      const a = of(baseline, iid), s = of(r, iid);
      return h('div', { class: 'wi-util-row', title: `${names.get(iid)}: busy ${clock(s?.busy_s)} in this scenario${baseline ? `, ${clock(a?.busy_s)} in the baseline` : ''}; operations waited ${clock(s?.wait_caused_s || 0)} for it` },
        h('span', { class: 'wi-util-name' }, names.get(iid), s?.added && h('span', { class: 'badge' }, 'added'), r.bottleneck.instance === iid && h('span', { class: 'badge crit' }, 'bottleneck')),
        h('span', { class: 'wi-bars' },
          baseline && h('span', { class: 'wi-bar base', style: `width:${Math.round((a?.utilization || 0) * 100)}%` }),
          h('span', { class: 'wi-bar', style: `width:${Math.round((s?.utilization || 0) * 100)}%` })),
        h('span', { class: 'num' }, baseline ? `${a ? Math.round(a.utilization * 100) : '—'} → ${s ? Math.round(s.utilization * 100) : '—'}%` : `${Math.round((s?.utilization || 0) * 100)}%`));
    });
    return h('div', { class: 'wi-util' }, h('div', { class: 'section-title' }, 'Utilization', baseline && h('span', { class: 'muted' }, ' baseline → scenario')), rows);
  }

  // Gantt charts on one time scale, so the scenario lines up with the baseline.
  gantts(results) {
    const span = Math.max(...results.map((r) => Math.max(r.plan.metrics.makespan_s, r.plan.metrics.lower_bound_s || 0)), 1);
    const width = Math.max(400, (this.root.clientWidth || 900) - 30);
    const groups = [...new Set(results.flatMap((r) => r.plan.operations.map((o) => o.group)))];
    return h('div', { class: 'wi-gantts' }, results.map((r) => [
      h('div', { class: 'section-title' }, `${r.scenario_id ? r.name : 'Baseline'} · planned ${clock(r.makespan_s)}`),
      renderGantt(r.plan, {
        width, span, groupColor: (g) => GROUP_COLORS[Math.max(0, groups.indexOf(g)) % GROUP_COLORS.length],
        selectedOp: this.experiments.selectedOp, onSelect: (op) => this.experiments.selectOp?.(op),
      })]).flat());
  }

  renderSuggestions() {
    const s = this.suggestions;
    return h('div', { class: 'wi-suggest' },
      h('div', { class: 'section-title' }, 'Suggested by the bottleneck analysis',
        h('button', { class: 'link-btn', onclick: () => { this.suggestions = null; this.render(); } }, 'hide')),
      h('div', { class: 'hint' }, s.summary),
      s.suggestions.length === 0 ? h('div', { class: 'hint' }, 'Nothing new to suggest: the scenarios already cover it.')
        : s.suggestions.map((sg, i) => [
          sg.kind === 'risk' && s.suggestions[i - 1]?.kind !== 'risk' && h('div', { class: 'section-title' }, 'Risks to test',
            h('span', { class: 'muted' }, ' failures of the bottleneck: simulate them to see what they cost and what recovery saves')),
          h('div', { class: `wi-sg ${sg.helps ? 'helps' : ''} ${sg.kind}`, dataset: { kind: sg.kind || 'improvement' } },
          h('span', { class: 'wi-sg-name' }, sg.scenario.name),
          h('span', { class: `num ${sg.helps ? 'text-ok' : 'muted'}` }, sg.kind === 'risk' ? 'simulate' : sg.helps ? `−${clock(sg.gain_s)} (${pct(sg.gain_s / s.baseline.makespan_s)})` : 'no gain'),
          h('span', { class: 'wi-sg-why' }, sg.scenario.rationale,
            ...sg.result.issues.filter((i) => i.severity !== 'info').map((i) => h('span', { class: 'text-warning' }, ` ▲ ${i.message}`))),
          h('button', { class: 'btn', onclick: () => this.keep(sg) }, 'Keep as scenario'))]).flat().filter(Boolean));
  }

  // Scenario editor. Blank fields keep the baseline's value.
  renderEditor() {
    // Built once per edit: re-rendering (a resize, a reload) keeps what was typed.
    if (this.editing.form) return this.editing.form;
    const x = this.experiment();
    const scenario = this.editing.scenario;
    const v = scenario.variation;
    const template = this.experiments.template();
    const values = Object.fromEntries(x.protocol.parameters.map((p) => [p.name, p.value]));
    const specs = (template?.parameters || []).filter((p) => ['integer', 'number', 'boolean'].includes(p.type));
    const objectives = Object.keys(this.experiments.objectives || OBJECTIVE_LABELS);
    const lab = this.lab;
    const instruments = (lab?.instruments || []).filter((i) => this.editor.definition(i.definition_id)?.category !== 'furniture');
    const copies = (iid) => v.add_instruments.filter((a) => a.copy_of === iid).length;
    const field = (label, input, hint) => h('label', { class: 'field stacked' }, h('span', {}, label), input, hint && h('small', { class: 'muted' }, hint));
    const form = h('form', { class: 'wi-editor', onsubmit: (e) => { e.preventDefault(); this.save(e.target); } },
      h('div', { class: 'section-title' }, this.editing.id ? `Edit scenario “${scenario.name}”` : 'New scenario'),
      h('div', { class: 'wi-form-grid' },
        h('div', {},
          field('Name', h('input', { name: 'name', required: true, maxlength: 120, value: scenario.name || '' })),
          field('Description', h('input', { name: 'description', maxlength: 2000, value: scenario.description || '' })),
          field('Objective', h('select', { name: 'objective' },
            h('option', { value: '' }, `Same as the baseline (${this.comparison.baseline.objective})`),
            objectives.map((o) => h('option', { value: o, selected: v.objective === o }, OBJECTIVE_LABELS[o] || o)))),
          field('Instrument allocation', h('select', { name: 'allocation' },
            h('option', { value: '' }, 'Same as the baseline (pool when instruments are added)'),
            h('option', { value: 'assigned', selected: v.allocation === 'assigned' }, 'Assigned instruments only'),
            h('option', { value: 'pool', selected: v.allocation === 'pool' }, 'Instrument pool: any capable instrument'))),
          specs.length > 0 && h('div', { class: 'section-title' }, 'Protocol parameters'),
          specs.map((p) => field(`${p.label || p.name}${p.unit ? ` (${p.unit})` : ''}`,
            p.type === 'boolean'
              ? h('select', { name: `param:${p.name}`, dataset: { type: p.type } },
                h('option', { value: '' }, `unchanged (${values[p.name]})`),
                ['true', 'false'].map((b) => h('option', { value: b, selected: v.parameters[p.name] !== undefined && String(v.parameters[p.name]) === b }, b)))
              : h('input', { name: `param:${p.name}`, type: 'number', step: p.type === 'integer' ? 1 : 'any', min: p.min ?? undefined, max: p.max ?? undefined,
                placeholder: `unchanged (${values[p.name]})`, value: v.parameters[p.name] ?? '', dataset: { type: p.type } })))),
        h('div', {},
          h('div', { class: 'section-title' }, `Instruments${lab ? ` in ${lab.name}` : ''}`),
          lab ? h('table', { class: 'wi-inst' },
            h('thead', {}, h('tr', {}, h('th', {}, 'Instrument'), h('th', { title: 'Copies of this instrument added in the scenario' }, 'Add'), h('th', { title: 'Not available in the scenario' }, 'Out of service'))),
            h('tbody', {}, instruments.map((i) => h('tr', {},
              h('td', {}, i.name),
              h('td', {}, h('input', { type: 'number', name: `add:${i.id}`, min: 0, max: 4, step: 1, value: copies(i.id) || '', placeholder: '0' })),
              h('td', {}, h('input', { type: 'checkbox', name: `remove:${i.id}`, checked: v.remove_instruments.includes(i.id) }))))))
            : h('p', { class: 'hint' }, 'The experiment is not bound to a lab, so instruments cannot be added or taken out of service.'),
          h('div', { class: 'section-title' }, 'Roles'),
          h('table', { class: 'wi-inst' },
            h('thead', {}, h('tr', {}, h('th', {}, 'Role'), h('th', {}, 'Instrument'), h('th', { title: 'Durations of the role’s operations, as a percentage of the estimates' }, 'Duration %'))),
            h('tbody', {}, x.instruments.map((role) => h('tr', {},
              h('td', {}, role.name),
              h('td', {}, h('select', { name: `assign:${role.id}`, disabled: !lab },
                h('option', { value: '' }, `unchanged (${lab?.instruments.find((i) => i.id === role.assigned_instance)?.name || role.assigned_instance || 'unassigned'})`),
                (lab?.instruments || []).filter((i) => i.id !== role.assigned_instance || v.assignments[role.id] === i.id)
                  .filter((i) => this.editor.definition(i.definition_id)?.category !== 'furniture')
                  .map((i) => h('option', { value: i.id, selected: v.assignments[role.id] === i.id }, i.name)))),
              h('td', {}, h('input', { type: 'number', name: `factor:${role.id}`, min: 5, max: 2000, step: 1, placeholder: '100',
                value: v.duration_factors[role.id] != null ? Math.round(v.duration_factors[role.id] * 100) : '' })))))))),
      this.failureEditor().el,
      h('div', { class: 'button-row tight' },
        h('button', { type: 'button', class: 'btn subtle', onclick: () => { this.editing = null; this.render(); } }, 'Cancel'),
        h('button', { type: 'submit', class: 'btn primary' }, this.editing.id ? 'Save scenario' : 'Add scenario')));
    this.editing.form = form;
    return form;
  }

  // The scenario's failures (simulation only), kept for the whole edit so re-rendering keeps what was typed.
  failureEditor() {
    if (!this.editing.failures) {
      const x = this.experiment();
      const added = (this.editing.scenario.variation.add_instruments || []).length;
      const instruments = (this.lab?.instruments || []).filter((i) => this.editor.definition(i.definition_id)?.category !== 'furniture');
      this.editing.failures = new FailureEditor({
        experiment: x, instruments, plan: this.editing.scenario.variation.failures,
        title: `Failures when simulated${added ? ' (instruments of the lab; added copies cannot be chosen here)' : ''}`,
      });
    }
    return this.editing.failures;
  }

  variationFrom(form) {
    const v = { parameters: {}, add_instruments: [], remove_instruments: [], assignments: {}, duration_factors: {}, durations: {} };
    const objective = form.elements.namedItem('objective').value;
    const allocation = form.elements.namedItem('allocation').value;
    if (objective) v.objective = objective;
    if (allocation) v.allocation = allocation;
    // Keep what the form does not show (operation durations set through the API).
    const previous = this.editing.scenario.variation;
    v.durations = { ...(previous.durations || {}) };
    const named = new Map(previous.add_instruments.map((a) => [a.copy_of, a.name]));
    const failures = this.editing.failures?.value();
    if (failures) v.failures = failures;
    for (const el of form.elements) {
      if (!el.name || !el.name.includes(':')) continue;
      if (el.closest('.fe')) continue;
      const [kind, id] = el.name.split(/:(.*)/s);
      if (kind === 'param' && el.value !== '') {
        v.parameters[id] = el.dataset.type === 'boolean' ? el.value === 'true' : Number(el.value);
      } else if (kind === 'add') {
        for (let n = 0; n < Number(el.value || 0); n += 1) v.add_instruments.push(named.get(id) ? { copy_of: id, name: named.get(id) } : { copy_of: id });
      } else if (kind === 'remove' && el.checked) {
        v.remove_instruments.push(id);
      } else if (kind === 'assign' && el.value) {
        v.assignments[id] = el.value;
      } else if (kind === 'factor' && el.value !== '' && Number(el.value) !== 100) {
        v.duration_factors[id] = Number(el.value) / 100;
      }
    }
    return v;
  }

  edit(scenarioId) {
    const stored = scenarioId && this.scenarios.find((s) => s.id === scenarioId);
    const empty = { parameters: {}, add_instruments: [], remove_instruments: [], assignments: {}, duration_factors: {}, durations: {} };
    this.editing = stored ? { id: stored.id, scenario: structuredClone(stored) }
      : { id: null, scenario: { name: `Scenario ${this.scenarios.length + 1}`, description: '', variation: empty } };
    this.render();
    this.root.querySelector('.wi-editor input[name="name"]')?.focus();
  }

  async save(form) {
    const x = this.experiment();
    let variation;
    try {
      variation = this.variationFrom(form);
    } catch (e) {
      return this.handlers.toast(e.message, 'error'); // the user's input (an unreadable time), not a fault
    }
    await this.handlers.guarded(async () => {
      const body = {
        name: form.elements.namedItem('name').value.trim(),
        description: form.elements.namedItem('description').value,
        variation,
        source: this.editing.scenario.source === 'generated' ? 'generated' : 'user',
        rationale: this.editing.scenario.rationale || '',
      };
      const saved = this.editing.id
        ? await request('PUT', `/api/experiments/${x.id}/scenarios/${this.editing.id}`, body)
        : await request('POST', `/api/experiments/${x.id}/scenarios`, body);
      this.editing = null;
      this.selected = saved.id;
      await this.load();
      this.handlers.toast(`Scenario “${saved.name}” saved`);
    });
  }

  async remove(r) {
    if (!confirm(`Delete the scenario “${r.name}”? Its recorded simulations stay in the library.`)) return;
    const x = this.experiment();
    await this.handlers.guarded(async () => {
      await request('DELETE', `/api/experiments/${x.id}/scenarios/${r.scenario_id}`);
      if (this.selected === r.scenario_id) this.selected = null;
      await this.load();
    });
  }

  async suggest() {
    const x = this.experiment();
    await this.handlers.guarded(async () => {
      this.suggestions = await request('POST', `/api/experiments/${x.id}/whatif/suggest`, { version: x.version });
      this.render();
    });
  }

  async keep(sg) {
    const x = this.experiment();
    await this.handlers.guarded(async () => {
      const s = sg.scenario;
      const saved = await request('POST', `/api/experiments/${x.id}/scenarios`,
        { name: s.name, description: '', variation: s.variation, source: 'generated', rationale: s.rationale });
      this.suggestions.suggestions = this.suggestions.suggestions.filter((other) => other !== sg);
      this.selected = saved.id;
      await this.load();
      this.handlers.toast(`Kept “${saved.name}” as a scenario`);
    });
  }

  // Simulate the baseline or a scenario in the engine (as fast as possible, recorded), then
  // refresh the comparison with the result.
  async simulate(r) {
    const x = this.experiment();
    const k = key(r);
    await this.handlers.guarded(async () => {
      const run = r.scenario_id
        ? await request('POST', `/api/experiments/${x.id}/scenarios/${r.scenario_id}/runs`, { version: x.version })
        : await request('POST', `/api/experiments/${x.id}/runs`, { version: x.version, objective: r.objective, allocation: r.allocation });
      this.pending.set(k, run.id);
      this.render();
      let info = run;
      while (info.status === 'running') {
        await request('GET', `/api/runs/${run.id}/events?after=1000000000&wait=1`);
        info = (await request('GET', `/api/runs/${run.id}`)).info;
      }
      this.pending.delete(k);
      if (this.experiment()?.id === x.id) await this.load();
      this.handlers.toast(`Simulated ${r.scenario_id ? `“${r.name}”` : 'the baseline'}: ${info.status}, ${clock(info.result?.makespan_s)} (planned ${clock(r.makespan_s)})`);
    }).finally(() => { this.pending.delete(k); this.render(); });
  }

  // Two recordings side by side.
  async compareRecordings(a, b) {
    await this.handlers.guarded(async () => {
      this.recordings = await request('GET', `/api/recordings/compare?a=${encodeURIComponent(a)}&b=${encodeURIComponent(b)}`);
      this.render();
    });
  }

  renderRecordings() {
    const c = this.recordings;
    const side = (tag, s) => h('tr', {},
      h('td', {}, h('strong', {}, tag)), h('td', {}, s.name, s.scenario && h('span', { class: 'badge' }, `scenario ${s.scenario}`),
        s.injected?.length > 0 && h('span', { class: 'badge warn', title: s.injected.join('\n') }, `⚡ ${s.injected.length} injected`)),
      h('td', { class: 'mono' }, s.recording_id), h('td', {}, `v${s.experiment_version}`), h('td', {}, s.status),
      h('td', { class: 'num' }, clock(s.duration_s)), h('td', { class: 'num' }, clock(s.planned_s)), h('td', { class: 'num' }, clock(s.total_wait_s)),
      h('td', { class: 'num' }, s.events),
      h('td', {}, h('button', { class: 'btn', onclick: () => this.handlers.onPlayback(s.recording_id) }, 'Play back')));
    const changed = c.operations.filter((o) => o.start_delta_s == null || Math.abs(o.start_delta_s) > 0.5 || Math.abs(o.duration_delta_s || 0) > 0.5 || o.a_status !== o.b_status);
    const utilRows = c.instruments.map((i) => h('div', { class: 'wi-util-row' },
      h('span', { class: 'wi-util-name' }, i.name),
      h('span', { class: 'wi-bars' },
        h('span', { class: 'wi-bar base', style: `width:${Math.round((i.a_utilization || 0) * 100)}%` }),
        h('span', { class: 'wi-bar', style: `width:${Math.round((i.b_utilization || 0) * 100)}%` })),
      h('span', { class: 'num' }, `${i.a_utilization == null ? '—' : Math.round(i.a_utilization * 100)} → ${i.b_utilization == null ? '—' : Math.round(i.b_utilization * 100)}%`)));
    const span = Math.max(c.a.duration_s, c.b.duration_s, c.a.planned_s || 0, c.b.planned_s || 0, 1);
    const width = Math.max(400, (this.root.clientWidth || 900) - 30);
    const groups = [...new Set([...c.a.gantt.operations, ...c.b.gantt.operations].map((o) => o.group))];
    const gantt = (tag, s) => [h('div', { class: 'section-title' }, `${tag}: ${s.name}${s.scenario ? ` (scenario ${s.scenario})` : ''} · ran ${clock(s.duration_s)}`),
      renderGantt(s.gantt, { width, span, boundLabel: 'Planned end', groupColor: (g) => GROUP_COLORS[Math.max(0, groups.indexOf(g)) % GROUP_COLORS.length] })];
    this.root.replaceChildren(
      h('div', { class: 'wi-head' },
        h('div', {}, h('strong', {}, 'Comparing two recordings'), h('div', { class: c.duration_delta_s < -0.5 ? 'text-ok' : c.duration_delta_s > 0.5 ? 'text-warning' : 'hint' }, c.summary),
          !c.same_experiment && h('div', { class: 'hint text-warning' }, 'They are recordings of different experiments; operations are matched by id.')),
        h('div', { class: 'button-row tight' }, h('button', { class: 'btn', onclick: () => { this.recordings = null; this.render(); } }, 'Close comparison'))),
      h('div', { class: 'wi-table' }, h('table', { class: 'plans wi-rec' },
        h('thead', {}, h('tr', {}, ['', 'Recording', 'Id', 'Version', 'Status', 'Ran', 'Planned', 'Waiting', 'Events', ''].map((t) => h('th', {}, t)))),
        h('tbody', {}, side('A', c.a), side('B', c.b)))),
      h('div', { class: 'wi-cols' },
        h('div', { class: 'wi-info' },
          h('div', { class: 'section-title' }, `Operations that differ (${changed.length} of ${c.operations.length})`),
          changed.length === 0 ? h('div', { class: 'hint' }, 'Every operation started at the same time and took as long.')
            : h('table', { class: 'plans wi-ops' },
              h('thead', {}, h('tr', {}, ['Operation', 'Start A → B', 'Duration A → B', 'Status'].map((t) => h('th', {}, t)))),
              h('tbody', {}, changed.slice(0, 40).map((o) => h('tr', { class: o.operation_id === c.first_divergence ? 'selected' : '' },
                h('td', { title: o.description }, o.operation_id),
                h('td', { class: 'num' }, `${clock(o.a_start_s)} → ${clock(o.b_start_s)}`, o.start_delta_s != null && Math.abs(o.start_delta_s) > 0.5 ? h('small', { class: 'muted' }, ` ${signed(o.start_delta_s)}`) : ''),
                h('td', { class: 'num' }, `${clock(o.a_duration_s)} → ${clock(o.b_duration_s)}`, o.duration_delta_s != null && Math.abs(o.duration_delta_s) > 0.5 ? h('small', { class: o.duration_delta_s > 0 ? 'text-warning' : 'text-ok' }, ` ${signed(o.duration_delta_s)}`) : ''),
                h('td', {}, o.a_status === o.b_status ? o.a_status : `${o.a_status} → ${o.b_status}`)))))),
        h('div', { class: 'wi-util' }, h('div', { class: 'section-title' }, 'Utilization', h('span', { class: 'muted' }, ' A → B')), utilRows)),
      h('div', { class: 'wi-gantts' }, gantt('A', c.a), gantt('B', c.b)));
  }
}
