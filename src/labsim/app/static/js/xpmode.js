// Experiment mode: the workspace as four steps, Design → Protocol → Schedule → Run, each on a full
// page. Design is a conversation with the assistant (design.js) that drafts and runs experiments.
// The Lab mode (the layout editor with its side and bottom panels) is unchanged; this mode reuses
// the same views (experiment panel, workflow graph, schedule, what-if, simulation, 3D viewport) by
// moving their elements into its pages, and puts them back on the way out. The lab is shown, never
// edited, here: the viewport is view-only and the layout shortcuts are off.

import { h } from './panels.js';
import { fmtDuration } from './workflow.js';
import { DesignView } from './design.js';

const STEPS = [
  ['design', 'Design', 'Describe what you want to run: the assistant drafts the protocol and lab, then builds and runs it'],
  ['protocol', 'Protocol', 'What the experiment does: its steps, parameters and instruments'],
  ['schedule', 'Schedule', 'When each step runs: compare schedules and what-if scenarios'],
  ['run', 'Run', 'Simulate it: watch the lab in 3D, follow the steps, see the results'],
];
const GROUP_COLORS = ['#3b82f6', '#f97316', '#10b981', '#a78bfa', '#eab308', '#ec4899', '#14b8a6', '#ef4444'];
const OBJECTIVE_LABELS = { makespan: 'Shortest total time', fifo: 'First come, first served', waiting: 'Least waiting', balance: 'Balanced load' };
const STATUS_ICONS = { pending: '', running: '◐', delayed: '◐', retrying: '↻', done: '✓', failed: '✕', skipped: '–' };

const clock = (t) => {
  t = Math.round(t || 0);
  const hh = Math.floor(t / 3600), mm = Math.floor((t % 3600) / 60), ss = t % 60;
  return hh ? `${hh}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}` : `${mm}:${String(ss).padStart(2, '0')}`;
};

export class ExperimentMode {
  constructor({ experiments, editor, viewport, player, simulation, whatIf, experimentPanel, openLab, toast, guarded, restoreTabs, confirmDiff }) {
    Object.assign(this, { experiments, editor, viewport, player, simulation, whatIf, experimentPanel, openLab, toast, guarded, restoreTabs, confirmDiff });
    this.mode = null; // set by setMode once the workspace has loaded
    this.step = localStorage.getItem('labsim.step') || 'design'; // a first visit starts with the conversation
    this.protocolView = localStorage.getItem('labsim.protocolView') || 'steps';
    this.scheduleView = 'plans';
    this.assistantOpen = false;
    this.moved = [];
    this.root = document.querySelector('#xp');
    this.build();
    for (const type of ['experiment', 'list', 'selection', 'runstatus', 'plans']) experiments.addEventListener(type, () => this.refresh());
    experiments.addEventListener('experiment', () => this.syncLab());
    editor.addEventListener('lab', () => this.refresh());
    editor.addEventListener('saved', () => this.refresh());
    player.addEventListener('state', () => this.renderNav());
    player.addEventListener('reset', () => this.renderNav());
  }

  get active() { return this.mode === 'experiment'; }

  build() {
    const page = (step, ...children) => h('section', { class: `xp-page xp-${step}`, 'data-step': step, hidden: true }, ...children);
    this.el = {
      nav: document.querySelector('#xp-steps'),
      select: document.querySelector('#xp-select'),
      lab: document.querySelector('#xp-lab'),
      protocolHead: h('div', { class: 'xp-head' }),
      stepsList: h('div', { class: 'xp-steps-list' }),
      graphHost: h('div', { class: 'xp-graph-host' }),
      protocolSide: h('div', { class: 'xp-side' }),
      scheduleHead: h('div', { class: 'xp-head' }),
      plansHost: h('div', { class: 'xp-plans-host' }),
      whatifHost: h('div', { class: 'xp-whatif-host' }),
      runTop: h('div', { class: 'xp-run-top' }),
      stage: h('div', { class: 'xp-stage' }),
      runSide: h('div', { class: 'xp-run-side' }),
      runBottom: h('div', { class: 'xp-run-bottom' }),
      assistant: h('aside', { class: 'xp-assistant', hidden: true }),
      design: h('div', { class: 'xp-design-host' }),
    };
    const e = this.el;
    // Camera controls over the 3D view (the Lab layout toolbar is hidden in this mode).
    const tool = (label, title, onclick) => h('button', { class: 'btn small', title, onclick }, label);
    e.stage.append(h('div', { class: 'xp-stage-tools' },
      tool('Fit', 'Fit the equipment in view', () => this.viewport.frame('fit')),
      tool('3D', 'The whole lab in 3D', () => this.viewport.frame('iso')),
      tool('Top', 'Plan view from above', () => this.viewport.frame('top')),
      tool('Labels', 'Show or hide the names of idle instruments', () => {
        const box = document.querySelector('#labels');
        const show = !this.viewport.showLabels;
        if (box) box.checked = show;
        this.viewport.setLabels(show);
      })));
    this.protocolSwitch = h('div', { class: 'segmented' });
    this.scheduleSwitch = h('div', { class: 'segmented' });
    this.design = new DesignView(e.design, {
      experiments: this.experiments, editor: this.editor, player: this.player, simulation: this.simulation,
      toast: this.toast, guarded: this.guarded, confirmDiff: this.confirmDiff,
      showStep: (step) => (step === 'whatif' ? this.showView('whatif') : this.setStep(step)),
    });
    this.pages = {
      design: page('design', e.design),
      protocol: page('protocol', e.protocolHead, h('div', { class: 'xp-cols' },
        h('div', { class: 'xp-main' }, this.protocolSwitch, e.stepsList, e.graphHost), e.protocolSide)),
      schedule: page('schedule', e.scheduleHead, this.scheduleSwitch, e.plansHost, e.whatifHost),
      run: page('run', e.runTop, h('div', { class: 'xp-run-main' }, e.stage, e.runSide), e.runBottom),
    };
    this.root.replaceChildren(h('div', { class: 'xp-body' }, ...Object.values(this.pages)), e.assistant);
    e.select.addEventListener('change', (ev) => this.guarded(() => this.experiments.load(ev.target.value)));
    document.querySelector('#xp-new').addEventListener('click', () => this.experimentPanel.newExperiment());
    document.querySelector('#xp-assistant-toggle').addEventListener('click', () => this.toggleAssistant());
  }

  // Moving a view's element into a page leaves a marker where it was, so it goes back exactly there.
  move(selector, host) {
    const node = document.querySelector(selector);
    const marker = document.createComment(`xp:${selector}`);
    node.replaceWith(marker);
    host.append(node);
    node.hidden = false;
    this.moved.push({ node, marker });
    return node;
  }

  setMode(mode) {
    if (mode === this.mode) return;
    this.mode = mode;
    localStorage.setItem('labsim.mode', mode);
    document.body.classList.toggle('mode-experiment', this.active);
    document.body.classList.toggle('mode-lab', !this.active);
    document.querySelector('#mode-experiment').classList.toggle('active', this.active);
    document.querySelector('#mode-lab').classList.toggle('active', !this.active);
    this.root.hidden = !this.active;
    if (this.active) {
      this.move('#experiment', this.el.protocolSide);
      this.move('#workflow', this.el.graphHost);
      this.move('#schedule', this.el.plansHost);
      this.move('#whatif', this.el.whatifHost);
      this.move('#viewport', this.el.stage);
      this.move('#simulation', this.el.runBottom);
      this.move('#assistant', this.el.assistant);
      this.simulation.setSlots({ top: this.el.runTop, side: this.el.runSide });
      this.viewport.setViewOnly(true);
      this.editor.select([]);
      this.syncLab();
    } else {
      this.simulation.setSlots(null);
      for (const { node, marker } of this.moved.reverse()) marker.replaceWith(node);
      this.moved = [];
      this.viewport.setViewOnly(false);
      this.restoreTabs();
    }
    this.setStep(this.step);
    window.dispatchEvent(new Event('resize'));
  }

  setStep(step) {
    this.step = STEPS.some(([s]) => s === step) ? step : 'design';
    localStorage.setItem('labsim.step', this.step);
    for (const [name, el] of Object.entries(this.pages)) el.hidden = name !== this.step;
    if (!this.active || this.step !== 'design') this.design.hide();
    if (!this.active) return;
    if (this.step === 'design') this.design.show();
    if (this.step === 'schedule') {
      this.experiments.emit('plans');
      if (this.scheduleView === 'whatif') this.whatIf.show();
    }
    if (this.step === 'run') {
      this.simulation.render();
      this.viewport.resize();
      this.viewport.frame('fit');
    }
    this.refresh();
  }

  // Views asking for one of their old tabs (an assistant suggestion, a recording opened for
  // playback) land on the matching step.
  showView(name) {
    const map = { experiment: 'protocol', operations: 'protocol', workflow: 'protocol', schedule: 'schedule', whatif: 'schedule', simulation: 'run' };
    if (!map[name]) return false;
    if (name === 'whatif') this.scheduleView = 'whatif';
    if (name === 'schedule') this.scheduleView = 'plans';
    if (name === 'workflow') this.protocolView = 'graph';
    this.setStep(map[name]);
    return true;
  }

  toggleAssistant(open = !this.assistantOpen) {
    this.assistantOpen = open;
    this.el.assistant.hidden = !open;
    document.querySelector('#xp-assistant-toggle').classList.toggle('active', open);
    window.dispatchEvent(new Event('resize'));
  }

  // The 3D view shows the experiment's lab: open it when the layout has no unsaved edits.
  async syncLab() {
    const x = this.experiments.experiment;
    if (!this.active || !x?.lab_id || this.editor.lab?.id === x.lab_id || this.editor.dirty) return this.refresh();
    await this.guarded(() => this.openLab(x.lab_id));
  }

  refresh() {
    if (!this.active) return;
    this.renderNav();
    // The conversation names the experiment it is about; never re-render under the user's typing.
    if (this.step === 'design' && !document.activeElement?.classList.contains('design-input')) this.design.render();
    if (this.step === 'protocol') this.renderProtocol();
    if (this.step === 'schedule') this.renderSchedule();
    if (this.step === 'run') this.renderLabNotice();
  }

  // Header: experiment picker, its lab, and the three steps with their state.
  renderNav() {
    if (!this.active) return;
    const { list, experiment: x, validation } = this.experiments;
    this.el.select.replaceChildren(...(list.length
      ? list.map((s) => h('option', { value: s.id, selected: s.id === x?.id }, `${s.name} (v${s.version})`))
      : [h('option', {}, 'No experiments')]));
    const labName = x?.lab_id ? (this.editor.lab?.id === x.lab_id ? this.editor.lab.name : x.lab_id) : 'no lab';
    this.el.lab.textContent = x ? `in ${labName}` : '';
    const errors = (validation?.issues || []).filter((i) => i.severity === 'error').length;
    const warnings = (validation?.issues || []).filter((i) => i.severity === 'warning').length;
    const plan = this.experiments.plan();
    const latest = this.player.latest;
    const runState = this.player.run && this.player.run.experiment_id === x?.id ? latest.status : null;
    const state = {
      design: this.design.status && !this.design.status.enabled ? 'AI off' : '',
      protocol: !x ? '' : errors ? `${errors} error${errors > 1 ? 's' : ''}` : warnings ? `${warnings} warning${warnings > 1 ? 's' : ''}` : `${x.operations.length} steps`,
      schedule: plan?.complete ? clock(plan.metrics.makespan_s) : '',
      run: runState || '',
    };
    const tone = { design: 'warn', protocol: errors ? 'error' : warnings ? 'warn' : 'ok', schedule: 'ok', run: runState === 'completed' && latest.ok ? 'ok' : runState === 'running' ? 'live' : runState ? 'warn' : '' };
    this.el.nav.replaceChildren(...STEPS.map(([step, label, title], i) => [
      i > 0 && h('span', { class: 'xp-arrow' }, '→'),
      h('button', { class: `xp-step-btn ${this.step === step ? 'active' : ''}`, 'data-step': step, title, onclick: () => this.setStep(step) },
        h('span', { class: 'xp-num' }, String(i + 1)), label, state[step] && h('small', { class: `xp-state ${tone[step]}` }, state[step])),
    ]).flat().filter(Boolean));
  }

  nextButton(step, label) {
    return h('button', { class: 'btn primary xp-next', onclick: () => this.setStep(step) }, label);
  }

  // Step 1: the protocol as a readable list of steps, grouped by plate, in the order they run.
  renderProtocol() {
    const x = this.experiments.experiment;
    const e = this.el;
    this.protocolSwitch.replaceChildren(...[['steps', 'Steps'], ['graph', 'Dependency graph']].map(([v, label]) =>
      h('button', { class: `seg ${this.protocolView === v ? 'active' : ''}`, onclick: () => { this.protocolView = v; localStorage.setItem('labsim.protocolView', v); this.renderProtocol(); } }, label)));
    e.stepsList.hidden = this.protocolView !== 'steps';
    e.graphHost.hidden = this.protocolView !== 'graph';
    if (!x) {
      e.protocolHead.replaceChildren(h('div', { class: 'xp-title' }, h('h1', {}, 'No experiment yet')),
        h('button', { class: 'btn primary', onclick: () => this.experimentPanel.newExperiment() }, 'New experiment…'));
      e.stepsList.replaceChildren(h('p', { class: 'hint' }, 'Create an experiment from a protocol template, or describe one in the Design step and let the assistant build it.'));
      return;
    }
    const template = this.experiments.template();
    const v = this.experiments.validation;
    const errors = (v?.issues || []).filter((i) => i.severity === 'error').length;
    e.protocolHead.replaceChildren(
      h('div', { class: 'xp-title' },
        h('h1', {}, x.name),
        h('div', { class: 'subtitle' }, `${template ? template.name : 'hand-built protocol'} · version ${x.version} · ${x.operations.length} steps · ${x.instruments.length} instrument roles`,
          ' · ', h('span', { class: errors ? 'text-error' : 'text-ok' }, errors ? `${errors} error(s): fix them before scheduling` : 'valid'))),
      this.nextButton('schedule', 'Next: Schedule →'));
    if (this.protocolView === 'steps') e.stepsList.replaceChildren(...this.stepsList(x).filter((n) => n instanceof Node));
  }

  stepsList(x) {
    const plan = this.experiments.plan();
    const wf = this.experiments.workflow;
    const planned = new Map((plan?.operations || []).map((o) => [o.operation_id, o]));
    const nodes = new Map((wf?.nodes || []).map((n) => [n.id, n]));
    const at = (op) => planned.get(op.id)?.start_s ?? nodes.get(op.id)?.earliest_start_s ?? 0;
    const ops = [...x.operations].map((op, i) => ({ op, i })).sort((a, b) => at(a.op) - at(b.op) || a.i - b.i).map((o) => o.op);
    const groups = [...new Set(x.operations.map((o) => o.group || ''))];
    const color = (g) => GROUP_COLORS[Math.max(0, groups.indexOf(g || '')) % GROUP_COLORS.length];
    const roleName = (id) => this.experiments.role(id)?.name || id || 'no instrument';
    const instance = (id) => {
      const role = this.experiments.role(id);
      if (!role?.assigned_instance) return role ? 'unassigned' : '';
      const lab = this.editor.lab;
      return lab?.id === x.lab_id ? lab.instruments.find((i) => i.id === role.assigned_instance)?.name || role.assigned_instance : role.assigned_instance;
    };
    const status = this.experiments.runStatus || {};
    const order = groups.slice().sort((a, b) => (a === '') - (b === ''));
    const describe = (op) => this.experiments.operation(op)?.description || op;
    // A group is a plate's when its steps use or change a plate; otherwise it is shared set-up.
    const plates = new Set(x.resources.filter((r) => r.kind === 'plate').map((r) => r.id));
    const ownsPlate = (g) => x.operations.some((o) => (o.group || '') === g && [...o.inputs, ...o.outputs].some((r) => plates.has(r)));
    const groupTitle = (g) => (!g ? 'Shared steps' : ownsPlate(g) ? `Plate ${g}` : `Shared steps (${g})`);
    const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
    const issues = (this.experiments.validation?.issues || []).filter((i) => i.severity !== 'info');
    return [
      issues.length > 0 && h('div', { class: 'xp-issues notice' },
        h('strong', {}, `${issues.length} issue${issues.length > 1 ? 's' : ''} to check`, issues.some((i) => i.severity === 'error') ? ' (errors stop the experiment from being scheduled and run)' : ''),
        h('ul', { class: 'issues compact' }, issues.map((i) => h('li', {
          class: `issue ${i.severity}`, onclick: () => i.operation_ids[0] && this.experiments.selectOp(i.operation_ids[0]),
        }, h('span', { class: 'sev' }, i.severity === 'error' ? '●' : '▲'), i.message)))),
      h('div', { class: 'xp-legend hint' }, 'Steps in the order the selected schedule runs them. Click a step to see or edit its details on the right.'),
      ...order.map((g) => {
        const steps = ops.filter((o) => (o.group || '') === g);
        const total = steps.reduce((sum, o) => sum + (o.estimated_duration_s || 0), 0);
        return h('div', { class: 'xp-group' },
          h('div', { class: 'xp-group-head' }, h('span', { class: 'swatch', style: `background:${color(g)}` }),
            h('strong', {}, groupTitle(g)), h('small', { class: 'muted' }, `${plural(steps.length, 'step')} · ${fmtDuration(total)} of work`)),
          h('ol', { class: 'xp-step-list' }, steps.map((op) => {
            const issues = this.experiments.issuesFor(op.id).filter((i) => i.severity !== 'info');
            const node = nodes.get(op.id);
            const entry = planned.get(op.id);
            const crossDeps = op.dependencies.filter((d) => (this.experiments.operation(d)?.group || '') !== g);
            const st = status[op.id];
            return h('li', {
              class: `xp-step ${this.experiments.selectedOp === op.id ? 'selected' : ''} ${st ? `st-${st}` : ''}`,
              onclick: () => this.experiments.selectOp(op.id),
            },
            h('span', { class: 'xp-step-time mono', title: 'Planned start' }, entry ? clock(entry.start_s) : ''),
            h('span', { class: 'xp-step-main' },
              h('span', { class: 'xp-step-desc' }, st && STATUS_ICONS[st] && h('span', { class: `xp-st ${st}` }, STATUS_ICONS[st]), op.description || op.id,
                node?.critical && h('span', { class: 'badge crit', title: 'On the critical path: any delay delays the whole experiment' }, 'critical'),
                issues.length > 0 && h('span', { class: `badge ${issues.some((i) => i.severity === 'error') ? 'err' : 'warn'}`, title: issues.map((i) => i.message).join('\n') }, issues.some((i) => i.severity === 'error') ? 'error' : 'warning')),
              h('small', { class: 'muted' }, `${op.type.replace(/_/g, ' ')} · ${roleName(op.instrument)}${instance(op.instrument) ? ` → ${instance(op.instrument)}` : ''}`,
                crossDeps.length ? ` · after ${crossDeps.map(describe).join(', ')}` : '')),
            h('span', { class: 'xp-step-dur', title: 'Estimated duration' }, fmtDuration(op.estimated_duration_s || 0)));
          })));
      }),
      h('div', { class: 'button-row' }, h('button', { class: 'btn', onclick: () => this.experimentPanel.addOperation() }, '+ Add step…')),
    ];
  }

  // Step 2: the chosen schedule in numbers, then the plans and Gantt (or the what-if scenarios).
  renderSchedule() {
    const x = this.experiments.experiment;
    const e = this.el;
    this.scheduleSwitch.replaceChildren(...[['plans', 'Schedules'], ['whatif', 'What-if scenarios']].map(([v, label]) =>
      h('button', { class: `seg ${this.scheduleView === v ? 'active' : ''}`, onclick: () => {
        this.scheduleView = v;
        this.renderSchedule();
        if (v === 'whatif') this.whatIf.show();
        else this.experiments.emit('plans');
      } }, label)));
    e.plansHost.hidden = this.scheduleView !== 'plans';
    e.whatifHost.hidden = this.scheduleView !== 'whatif';
    if (!x) return e.scheduleHead.replaceChildren(h('div', { class: 'xp-title' }, h('h1', {}, 'Schedule')), h('p', { class: 'hint' }, 'No experiment loaded.'));
    const plan = this.experiments.plan();
    const chip = (label, value, title) => h('div', { class: 'xp-chip', title: title || '' }, h('small', {}, label), h('strong', {}, value));
    const bottleneck = plan?.lanes?.find((l) => l.instance === plan.metrics.bottleneck);
    e.scheduleHead.replaceChildren(
      h('div', { class: 'xp-title' }, h('h1', {}, 'Schedule'),
        h('div', { class: 'subtitle' }, 'Pick how the steps are ordered. The chart shows every instrument (top) and every plate (bottom) over time; striped bars are plates waiting.')),
      plan ? h('div', { class: 'xp-chips' },
        chip('Schedule', OBJECTIVE_LABELS[plan.objective] || plan.objective),
        chip('Total time', plan.complete ? clock(plan.metrics.makespan_s) : 'incomplete'),
        chip('Best possible', clock(plan.metrics.lower_bound_s), 'No schedule can be shorter than this lower bound'),
        chip('Plates waiting', clock(plan.metrics.total_wait_s), 'Total time plates spend waiting for an instrument'),
        bottleneck && chip('Busiest', `${bottleneck.name} ${Math.round(bottleneck.utilization * 100)}%`)) : h('p', { class: 'text-error' }, 'No plan: fix the errors in the Protocol step.'),
      this.nextButton('run', 'Next: Run →'));
  }

  renderLabNotice() {
    const x = this.experiments.experiment;
    this.el.stage.querySelector('.xp-stage-notice')?.remove();
    let text = null;
    if (x && !x.lab_id) text = 'This experiment is not bound to a lab, so the 3D view cannot show it. Bind one in the Protocol step.';
    else if (x && this.editor.lab?.id !== x.lab_id && this.editor.dirty) text = 'The lab layout has unsaved edits. Save or discard them in Lab layout mode to show this experiment\'s lab.';
    if (text) this.el.stage.append(h('div', { class: 'xp-stage-notice notice' }, text));
  }
}
