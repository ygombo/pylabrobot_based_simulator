// Experiment (IR) state and panels. Every edit is a typed change sent to the server
// (POST /api/experiments/{id}/changes); significant ones are previewed as a diff first.

import { h } from './panels.js';

const fmtSeconds = (s) => {
  if (s === null || s === undefined) return '—';
  if (s >= 3600) return `${(s / 3600).toFixed(s % 3600 ? 1 : 0)} h`;
  if (s >= 60) return `${(s / 60).toFixed(s % 60 ? 1 : 0)} min`;
  return `${Math.round(s)} s`;
};

const SOURCE_LABELS = {
  user: 'user', ai_recommendation: 'AI', assumption: 'assumption', estimate: 'estimate',
  default: 'default', template: 'template', imported: 'imported', validated: 'validated',
};
const sourceBadge = (source) => h('span', { class: `src src-${source}`, title: `Source: ${source}` }, SOURCE_LABELS[source] || source);

async function request(method, path, body) {
  const response = await fetch(path, {
    method, headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined,
  });
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = data?.detail;
    const message = typeof detail === 'string' ? detail : detail?.message || JSON.stringify(detail);
    throw new Error(message);
  }
  return data;
}

export const experimentApi = {
  templates: () => request('GET', '/api/protocol-templates'),
  list: () => request('GET', '/api/experiments'),
  get: (id) => request('GET', `/api/experiments/${id}`),
  create: (body) => request('POST', '/api/experiments', body),
  change: (id, baseVersion, changes, preview = false) =>
    request('POST', `/api/experiments/${id}/changes`, { base_version: baseVersion, changes, preview }),
  history: (id) => request('GET', `/api/experiments/${id}/history`),
  revert: (id, toVersion, baseVersion) =>
    request('POST', `/api/experiments/${id}/revert`, { to_version: toVersion, base_version: baseVersion }),
  importExperiment: (pkg) => request('POST', '/api/experiments/import', pkg),
  workflow: (id, version) => request('GET', `/api/experiments/${id}/workflow?version=${version}`),
  operationTypes: () => request('GET', '/api/operation-types'),
  plans: (id, version) => request('POST', `/api/experiments/${id}/plans`, { version }),
  objectives: () => request('GET', '/api/planning/objectives'),
  exportUrl: (id) => `/api/experiments/${id}/export`,
  remove: (id) => request('DELETE', `/api/experiments/${id}`),
};

// State.

export class ExperimentState extends EventTarget {
  constructor() {
    super();
    this.list = [];
    this.templates = [];
    this.experiment = null;
    this.validation = null;
    this.history = [];
    this.selectedOp = null;
    this.workflow = null; // dependency graph, bounds, occupancy (null if the IR is inconsistent)
    this.comparison = null; // alternative plans (labsim.planning) for the current version
    this.selectedPlan = null; // index into comparison.plans; null = the recommended one
    this.objectives = {};
    this.operationTypes = [];
  }

  emit(type) { this.dispatchEvent(new Event(type)); }

  template() {
    return this.templates.find((t) => t.id === this.experiment?.protocol.template) || null;
  }

  async init() {
    [this.templates, this.operationTypes, this.objectives] = await Promise.all([
      experimentApi.templates(), experimentApi.operationTypes(), experimentApi.objectives()]);
    await this.refreshList();
  }

  node(id) {
    return this.workflow?.nodes.find((n) => n.id === id) || null;
  }

  plan() {
    if (!this.comparison) return null;
    return this.comparison.plans[this.selectedPlan ?? this.comparison.recommended] || null;
  }

  async refreshList() {
    this.list = await experimentApi.list();
    this.emit('list');
  }

  async load(id) {
    if (!id) {
      this.experiment = null;
      this.validation = null;
      this.history = [];
      this.workflow = null;
      this.comparison = null;
    } else {
      const view = await experimentApi.get(id);
      this.experiment = view.experiment;
      this.validation = view.validation;
      const [history, workflow, comparison] = await Promise.all([
        experimentApi.history(id),
        experimentApi.workflow(id, view.experiment.version).catch(() => null),
        experimentApi.plans(id, view.experiment.version).catch(() => null),
      ]);
      this.history = history;
      this.workflow = workflow;
      if (this.comparison?.plans && comparison?.plans && this.selectedPlan !== null) {
        // Keep the user's chosen objective across versions.
        const objective = this.comparison.plans[this.selectedPlan]?.objective;
        const index = comparison.plans.findIndex((pl) => pl.objective === objective);
        this.selectedPlan = index >= 0 ? index : null;
      }
      this.comparison = comparison;
      localStorage.setItem('labsim.lastExperiment', id);
    }
    if (this.selectedOp && !this.experiment?.operations.some((o) => o.id === this.selectedOp)) this.selectedOp = null;
    this.emit('experiment');
  }

  async reload() {
    if (this.experiment) await this.load(this.experiment.id);
  }

  async preview(changes) {
    return experimentApi.change(this.experiment.id, this.experiment.version, changes, true);
  }

  async apply(changes) {
    const result = await experimentApi.change(this.experiment.id, this.experiment.version, changes, false);
    await this.load(this.experiment.id);
    await this.refreshList();
    return result;
  }

  async revert(version) {
    await experimentApi.revert(this.experiment.id, version, this.experiment.version);
    await this.load(this.experiment.id);
    await this.refreshList();
  }

  selectOp(id) {
    this.selectedOp = id;
    this.emit('selection');
  }

  operation(id) {
    return this.experiment?.operations.find((o) => o.id === id);
  }

  role(id) {
    return this.experiment?.instruments.find((r) => r.id === id);
  }

  issuesFor(opId) {
    return (this.validation?.issues || []).filter((i) => i.operation_ids.includes(opId));
  }
}

// Panel (right sidebar, "Experiment" tab).

export class ExperimentPanel {
  constructor(root, state, editor, { toast, guarded, onHighlight, onOpenLab, confirmDiff }) {
    this.root = root;
    this.state = state;
    this.editor = editor; // lab editor: current lab and instance names
    this.handlers = { toast, guarded, onHighlight, onOpenLab, confirmDiff };
    this.pending = {}; // parameter edits not yet applied
    for (const type of ['experiment', 'list', 'selection']) state.addEventListener(type, () => this.render());
    for (const type of ['lab', 'saved']) editor.addEventListener(type, () => this.render());
    let wasDirty = false; // re-render when the layout's unsaved state flips (for the notice)
    editor.addEventListener('change', () => {
      if (editor.dirty !== wasDirty) this.render();
      wasDirty = editor.dirty;
    });
    editor.addEventListener('saved', () => { wasDirty = false; });
  }

  instanceName(id) {
    if (!id) return 'unassigned';
    const lab = this.editor.lab;
    if (lab && this.state.experiment?.lab_id === lab.id) return lab.instruments.find((i) => i.id === id)?.name || id;
    return id;
  }

  render() {
    const x = this.state.experiment;
    const header = this.header();
    if (!x) {
      this.root.replaceChildren(header, h('p', { class: 'hint' }, 'No experiment yet. Create one from a protocol template.'));
      return;
    }
    const body = this.state.selectedOp ? this.operationView(this.state.operation(this.state.selectedOp)) : this.overview(x);
    this.root.replaceChildren(header, ...[body].flat(Infinity).filter((n) => n instanceof Node));
  }

  header() {
    const { list, experiment } = this.state;
    return h('div', { class: 'exp-header' },
      h('select', {
        class: 'exp-select', title: 'Open an experiment',
        onchange: (e) => this.handlers.guarded(() => this.state.load(e.target.value)),
      }, list.length ? list.map((s) => h('option', { value: s.id, selected: s.id === experiment?.id }, `${s.name} (v${s.version})`))
        : h('option', {}, 'No experiments')),
      h('div', { class: 'button-row tight' },
        h('button', { class: 'btn', onclick: () => this.newExperiment() }, 'New'),
        h('button', { class: 'btn', onclick: () => document.querySelector('#experiment-import-file').click() }, 'Import'),
        experiment && h('button', { class: 'btn', onclick: () => { window.location.href = experimentApi.exportUrl(experiment.id); } }, 'Export'),
        experiment && h('button', { class: 'btn subtle', onclick: () => this.deleteExperiment() }, 'Delete')));
  }

  overview(x) {
    const v = this.state.validation;
    const errors = v.issues.filter((i) => i.severity === 'error').length;
    const warnings = v.issues.filter((i) => i.severity === 'warning').length;
    const template = this.state.template();
    return [
      h('div', { class: 'panel-title' }, x.name),
      h('div', { class: 'subtitle' },
        `version ${x.version} · ${x.status} · `,
        h('span', { class: errors ? 'text-error' : warnings ? 'text-warning' : 'text-ok' },
          errors ? `${errors} error${errors > 1 ? 's' : ''}` : warnings ? `${warnings} warning${warnings > 1 ? 's' : ''}` : 'valid')),
      this.labBinding(x),
      h('label', { class: 'field stacked' }, h('span', {}, 'Objective'),
        h('textarea', { rows: 2, onchange: (e) => this.applySmall([{ type: 'set_metadata', objective: e.target.value }]) }, x.objective)),
      h('div', { class: 'section-title' }, 'Protocol',
        h('span', { class: `badge ${x.protocol.validation_status === 'validated' ? 'ok' : ''}`, title: 'Scientific validation status' }, x.protocol.validation_status)),
      h('div', { class: 'kv' }, h('span', {}, 'Template'), h('span', {}, template ? template.name : 'none (hand-built)', x.protocol.detached && h('span', { class: 'badge', title: 'Operations were edited by hand' }, 'detached'))),
      this.parameters(x, template),
      this.roles(x),
      this.resources(x),
      x.protocol.procedure.length > 0 && h('div', {},
        h('div', { class: 'section-title' }, 'Procedure'),
        h('ol', { class: 'procedure' }, x.protocol.procedure.map((s) => h('li', {}, s)))),
      x.protocol.assumptions.length > 0 && h('div', {},
        h('div', { class: 'section-title' }, 'Assumptions', h('span', { class: 'badge' }, 'check these')),
        h('ul', { class: 'assumptions' }, x.protocol.assumptions.map((s) => h('li', {}, s)))),
      this.issues(v),
      this.historyView(x),
    ];
  }

  labBinding(x) {
    const lab = this.editor.lab;
    if (!x.lab_id) {
      return h('div', { class: 'notice' }, 'Not bound to a lab. ',
        lab && h('button', { class: 'link-btn', onclick: () => this.bindToCurrentLab() }, `Use ${lab.name}`));
    }
    if (lab && x.lab_id === lab.id) {
      return h('div', {},
        h('div', { class: 'kv' }, h('span', {}, 'Lab'), h('span', {}, lab.name)),
        this.editor.dirty && h('div', { class: 'notice' },
          'The layout has unsaved changes. Instruments and validation use the saved layout until you save.'));
    }
    return h('div', { class: 'notice' }, `Bound to another lab (${x.lab_id}). `,
      h('button', { class: 'link-btn', onclick: () => this.handlers.onOpenLab(x.lab_id) }, 'Open it'), ' · ',
      lab && h('button', { class: 'link-btn', onclick: () => this.bindToCurrentLab() }, `Use ${lab.name} instead`));
  }

  bindToCurrentLab() {
    if (this.editor.dirty) this.handlers.toast('The experiment is checked against the saved lab. Save the layout to include your edits.', 'warn');
    this.applySmall([{ type: 'set_lab', lab_id: this.editor.lab.id }, { type: 'auto_assign' }]);
  }

  parameters(x, template) {
    const specs = template ? template.parameters : x.protocol.parameters.map((p) => ({ name: p.name, label: p.name, type: Array.isArray(p.value) ? 'number_list' : typeof p.value === 'boolean' ? 'boolean' : 'number', unit: p.unit }));
    const rows = specs.map((spec) => {
      const param = x.protocol.parameters.find((p) => p.name === spec.name) || { value: null, source: 'default' };
      const pending = Object.prototype.hasOwnProperty.call(this.pending, spec.name);
      const value = pending ? this.pending[spec.name] : param.value;
      const set = (v) => { this.pending[spec.name] = v; this.render(); };
      let input;
      if (spec.type === 'boolean') {
        input = h('input', { type: 'checkbox', checked: !!value, onchange: (e) => set(e.target.checked) });
      } else if (spec.type === 'number_list') {
        input = h('input', {
          type: 'text', value: Array.isArray(value) ? value.join(', ') : '',
          onchange: (e) => set(e.target.value.split(',').map((s) => s.trim()).filter(Boolean).map(Number)),
        });
      } else {
        input = h('input', {
          type: 'number', step: spec.type === 'integer' ? 1 : 'any', min: spec.min ?? undefined, max: spec.max ?? undefined,
          value: value ?? '', placeholder: spec.required ? 'required' : '',
          onchange: (e) => set(e.target.value === '' ? null : Number(e.target.value)),
        });
      }
      const missing = (value === null || value === undefined) && spec.required;
      return h('div', { class: `param ${pending ? 'pending' : ''} ${missing ? 'missing' : ''}`, title: spec.description || '' },
        h('span', { class: 'param-label' }, spec.label),
        h('span', { class: 'input-unit' }, input, h('em', { title: spec.unit || '' }, spec.unit || '')),
        pending ? h('span', { class: 'src src-user' }, 'edited') : sourceBadge(param.source));
    });
    const dirty = Object.keys(this.pending).length > 0;
    return h('div', {},
      h('div', { class: 'section-title' }, 'Parameters'),
      rows,
      dirty && h('div', { class: 'button-row' },
        h('button', { class: 'btn', onclick: () => { this.pending = {}; this.render(); } }, 'Discard'),
        h('button', { class: 'btn primary', onclick: () => this.reviewParameters() }, 'Review changes…')));
  }

  async reviewParameters() {
    const changes = [{ type: 'set_parameters', values: { ...this.pending }, source: 'user' }];
    await this.handlers.guarded(async () => {
      const preview = await this.state.preview(changes);
      if (!(await this.handlers.confirmDiff(preview))) return;
      await this.state.apply(changes);
      this.pending = {};
      this.handlers.toast(`Saved version ${this.state.experiment.version}: ${preview.summary}`);
    });
  }

  async applySmall(changes) {
    await this.handlers.guarded(async () => {
      const result = await this.state.apply(changes);
      const assigned = result.notes.filter((n) => n.includes(' -> ')).length;
      const other = result.notes.filter((n) => !n.includes(' -> '));
      const message = [...other, assigned && `${assigned} instrument role${assigned > 1 ? 's' : ''} assigned (see Instruments)`].filter(Boolean);
      if (message.length) this.handlers.toast(message.join(' · '));
    });
  }

  roles(x) {
    const bindings = Object.fromEntries((this.state.validation.bindings || []).map((b) => [b.role, b]));
    const sameLab = this.editor.lab && x.lab_id === this.editor.lab.id;
    return h('div', {},
      h('div', { class: 'section-title' }, 'Instruments',
        x.lab_id && h('button', { class: 'link-btn', onclick: () => this.applySmall([{ type: 'auto_assign', keep_valid: false }]) }, 'auto-assign')),
      x.instruments.map((role) => {
        const binding = bindings[role.id];
        const options = new Set(binding ? binding.candidates : []);
        if (role.assigned_instance) options.add(role.assigned_instance);
        return h('div', {
          class: 'role', onmouseenter: () => sameLab && role.assigned_instance && this.handlers.onHighlight([role.assigned_instance]),
          onmouseleave: () => this.handlers.onHighlight([]),
        },
        h('div', { class: 'role-head' }, h('strong', {}, role.name), sourceBadge(role.assignment_source)),
        h('select', {
          disabled: !x.lab_id,
          onchange: (e) => this.applySmall([{ type: 'assign_instrument', role: role.id, instance_id: e.target.value || null, source: 'user' }]),
        },
        h('option', { value: '', selected: !role.assigned_instance }, x.lab_id ? '— unassigned —' : 'bind a lab first'),
        [...options].map((id) => h('option', { value: id, selected: id === role.assigned_instance },
          `${this.instanceName(id)}${binding && !binding.candidates.includes(id) ? ' (not capable)' : ''}`))),
        binding && h('div', { class: 'chips' }, binding.required_capabilities.map((c) => h('span', { class: 'chip' }, c))));
      }));
  }

  resources(x) {
    const describe = (r) => {
      if (r.container) {
        const vol = r.volume_ul_per_well !== null && r.volume_ul_per_well !== undefined ? `${Math.round(r.volume_ul_per_well).toLocaleString()} uL/well` : '';
        const conc = Object.entries(r.composition || {}).map(([k, c]) => `${k} ${c} uM`).join(', ');
        return [`${r.container.labware} ${r.container.wells}`, vol, conc].filter(Boolean).join(' · ');
      }
      return [r.labware_type, r.location && `on ${r.location}`].filter(Boolean).join(' · ');
    };
    return h('div', {},
      h('div', { class: 'section-title' }, `Resources (${x.resources.length})`),
      h('ul', { class: 'resources' }, x.resources.map((r) => h('li', {},
        h('span', { class: 'res-kind' }, r.kind.replace('_', ' ')), h('strong', {}, r.name), h('small', {}, describe(r))))));
  }

  issues(v) {
    if (!v.issues.length) return h('div', { class: 'section-title' }, 'Validation', h('span', { class: 'text-ok' }, 'no issues'));
    return h('div', {},
      h('div', { class: 'section-title' }, 'Validation'),
      h('ul', { class: 'issues compact' }, v.issues.map((i) => h('li', {
        class: `issue ${i.severity}`,
        onclick: () => {
          if (i.operation_ids.length) this.state.selectOp(i.operation_ids[0]);
          if (i.instrument_ids.length) this.handlers.onHighlight(i.instrument_ids);
        },
      }, h('span', { class: 'sev' }, i.severity === 'error' ? '●' : i.severity === 'warning' ? '▲' : 'i'), i.message))));
  }

  historyView(x) {
    const entries = [...this.state.history].reverse().slice(0, 12);
    return h('div', {},
      h('div', { class: 'section-title' }, 'History',
        x.version > 1 && h('button', { class: 'link-btn', onclick: () => this.handlers.guarded(() => this.state.revert(x.version - 1)) }, 'undo last change')),
      h('ul', { class: 'history' }, entries.map((e) => h('li', {},
        h('span', { class: 'ver' }, `v${e.version}`),
        h('span', { class: 'hist-text' }, e.summary, h('small', {}, `${new Date(e.timestamp).toLocaleString()} · ${e.source}`)),
        e.version !== x.version && h('button', { class: 'link-btn', title: 'Make a new version with this content', onclick: () => this.handlers.guarded(() => this.state.revert(e.version)) }, 'revert')))));
  }

  operationView(op) {
    if (!op) return [];
    if (this.editing === op.id) return this.operationEditor(op);
    const x = this.state.experiment;
    const role = this.state.role(op.instrument);
    const issues = this.state.issuesFor(op.id);
    const p = op.parameters;
    const paramRows = Object.entries(p).map(([key, value]) => {
      let text;
      if (key === 'steps') text = value.map((s) => `${s.destination.labware} ${s.destination.wells} ← ${s.volume_ul} uL`).join('\n');
      else if (value && typeof value === 'object' && 'labware' in value) text = `${value.labware} ${value.wells}`;
      else text = String(value);
      return h('div', { class: 'kv' }, h('span', {}, key), h('span', { class: 'pre' }, text, op.parameter_sources[key] && sourceBadge(op.parameter_sources[key])));
    });
    return [
      h('button', { class: 'link-btn back', onclick: () => this.state.selectOp(null) }, '← experiment'),
      h('div', { class: 'panel-title' }, op.description || op.id),
      h('div', { class: 'subtitle' }, `${op.type} · ${op.id}${op.group ? ` · ${op.group}` : ''}`),
      issues.length > 0 && h('ul', { class: 'issues compact' }, issues.map((i) => h('li', { class: `issue ${i.severity}` }, h('span', { class: 'sev' }, '●'), i.message))),
      h('div', { class: 'kv' }, h('span', {}, 'Instrument'), h('span', {}, role ? `${role.name} → ${this.instanceName(role.assigned_instance)}` : 'none')),
      h('div', { class: 'kv' }, h('span', {}, 'Duration'), h('span', {}, fmtSeconds(op.estimated_duration_s), ' ', sourceBadge(op.duration_source))),
      h('div', { class: 'kv' }, h('span', {}, 'Depends on'), h('span', {}, op.dependencies.length
        ? op.dependencies.map((d) => h('button', { class: 'link-btn', onclick: () => this.state.selectOp(d) }, d))
        : 'nothing')),
      h('div', { class: 'kv' }, h('span', {}, 'Status'), h('span', {}, op.status)),
      h('div', { class: 'kv' }, h('span', {}, 'Defined by'), h('span', {}, sourceBadge(op.source))),
      this.workflowInfo(op),
      this.scheduleInfo(op),
      h('div', { class: 'section-title' }, 'Parameters'),
      paramRows,
      (op.inputs.length || op.outputs.length) && h('div', {},
        h('div', { class: 'section-title' }, 'Resources'),
        h('div', { class: 'kv' }, h('span', {}, 'Uses'), h('span', {}, op.inputs.join(', ') || '—')),
        h('div', { class: 'kv' }, h('span', {}, 'Changes'), h('span', {}, op.outputs.join(', ') || '—'))),
      (op.constraints.earliest_start_s !== undefined && op.constraints.earliest_start_s !== null || op.constraints.max_start_delay_s !== undefined && op.constraints.max_start_delay_s !== null) && h('div', {},
        h('div', { class: 'section-title' }, 'Constraints'),
        h('pre', { class: 'json' }, JSON.stringify(op.constraints, null, 1))),
      h('div', { class: 'button-row' },
        h('button', { class: 'btn', onclick: () => { this.editing = op.id; this.render(); } }, 'Edit'),
        h('button', { class: 'btn danger', onclick: () => this.removeOperation(op) }, 'Remove operation')),
      x.protocol.template && !x.protocol.detached && h('p', { class: 'hint' }, 'Editing or removing an operation detaches the protocol from its template: parameter changes will no longer regenerate operations.'),
    ];
  }

  // Timing and instrument occupancy from the workflow engine.
  workflowInfo(op) {
    const node = this.state.node(op.id);
    if (!node) return null;
    const names = (roles) => roles.map((r) => this.state.role(r)?.name || r).join(', ');
    const occ = node.occupancy;
    return h('div', {},
      h('div', { class: 'section-title' }, 'Workflow', node.critical && h('span', { class: 'badge crit', title: 'On the critical path: any delay delays the whole experiment' }, 'critical')),
      h('div', { class: 'kv' }, h('span', {}, 'Earliest start'), h('span', {}, `${fmtSeconds(node.earliest_start_s)} (level ${node.level + 1})`)),
      h('div', { class: 'kv' }, h('span', {}, 'Slack'), h('span', {}, node.critical ? 'none' : fmtSeconds(node.slack_s))),
      h('div', { class: 'kv' }, h('span', {}, 'Occupies'), h('span', {}, names(occ.uses) || '—')),
      occ.acquires.length > 0 && h('div', { class: 'kv' }, h('span', {}, 'Puts labware on'), h('span', {}, names(occ.acquires))),
      occ.releases.length > 0 && h('div', { class: 'kv' }, h('span', {}, 'Takes labware off'), h('span', {}, names(occ.releases))),
      node.dependents.length > 0 && h('div', { class: 'kv' }, h('span', {}, 'Needed by'), h('span', {},
        node.dependents.map((d) => h('button', { class: 'link-btn', onclick: () => this.state.selectOp(d) }, d)))));
  }

  // When the selected plan (and the stored schedule) run this operation, and why then.
  scheduleInfo(op) {
    const plan = this.state.plan();
    const entry = plan?.operations.find((o) => o.operation_id === op.id);
    const stored = this.state.experiment.schedule?.entries.find((e) => e.operation_id === op.id);
    if (!entry && !stored) return null;
    const clock = (t) => fmtSeconds(t);
    return h('div', {},
      h('div', { class: 'section-title' }, `Schedule (${plan ? plan.objective : 'stored'})`),
      entry && h('div', { class: 'kv' }, h('span', {}, 'Planned'), h('span', {}, `${clock(entry.start_s)} → ${clock(entry.end_s)} on ${entry.instruments.join(', ') || '—'}`)),
      entry && h('div', { class: 'kv' }, h('span', {}, 'Why then'), h('span', {}, entry.explanation)),
      stored && plan && stored.start_s !== entry?.start_s && h('div', { class: 'kv' }, h('span', {}, 'Stored'), h('span', {}, `${clock(stored.start_s)} → ${clock(stored.end_s)}`)));
  }

  // Editing an operation (any field the IR allows), previewed as a diff.
  operationEditor(op) {
    const x = this.state.experiment;
    const constraints = op.constraints || {};
    const others = x.operations.filter((o) => o.id !== op.id);
    const form = h('form', { class: 'op-edit', onsubmit: (e) => { e.preventDefault(); this.reviewOperationEdit(op, form); } },
      h('label', { class: 'field stacked' }, h('span', {}, 'Description'), h('input', { name: 'description', type: 'text', value: op.description })),
      h('label', { class: 'field' }, h('span', {}, 'Instrument'),
        h('select', { name: 'instrument' }, h('option', { value: '' }, '— none —'),
          x.instruments.map((r) => h('option', { value: r.id, selected: r.id === op.instrument }, r.name)))),
      h('label', { class: 'field' }, h('span', {}, 'Group'), h('input', { name: 'group', type: 'text', value: op.group || '' })),
      h('label', { class: 'field' }, h('span', {}, 'Duration (s)'), h('input', { name: 'duration', type: 'number', min: 0, step: 'any', value: op.estimated_duration_s ?? '' })),
      h('label', { class: 'field stacked' }, h('span', {}, 'Depends on (Ctrl-click to pick several)'),
        h('select', { name: 'dependencies', multiple: true, size: Math.min(8, Math.max(3, others.length)) },
          others.map((o) => h('option', { value: o.id, selected: op.dependencies.includes(o.id) }, `${o.id} · ${o.description}`)))),
      h('label', { class: 'field' }, h('span', {}, 'Earliest start (s)'), h('input', { name: 'earliest', type: 'number', min: 0, step: 'any', value: constraints.earliest_start_s ?? '' })),
      h('label', { class: 'field' }, h('span', {}, 'Max start delay (s)'), h('input', { name: 'max_delay', type: 'number', min: 0, step: 'any', value: constraints.max_start_delay_s ?? '', title: 'Must start within this long after its dependencies finish' })),
      h('label', { class: 'field stacked' }, h('span', {}, `Parameters (${op.type}, JSON)`),
        h('textarea', { name: 'parameters', rows: 10, class: 'code', spellcheck: 'false' }, JSON.stringify(op.parameters, null, 2))),
      h('p', { class: 'error-text' }),
      h('div', { class: 'button-row' },
        h('button', { class: 'btn', type: 'button', onclick: () => { this.editing = null; this.render(); } }, 'Cancel'),
        h('button', { class: 'btn primary', type: 'submit' }, 'Review changes…')));
    return [
      h('div', { class: 'panel-title' }, `Edit ${op.id}`),
      h('div', { class: 'subtitle' }, op.type),
      form,
    ];
  }

  async reviewOperationEdit(op, form) {
    const error = form.querySelector('.error-text');
    const num = (v) => (v === '' ? null : Number(v));
    let parameters;
    try {
      parameters = JSON.parse(form.parameters.value);
    } catch (e) {
      error.textContent = `Parameters are not valid JSON: ${e.message}`;
      return;
    }
    const proposed = {
      description: form.description.value,
      instrument: form.instrument.value || null,
      group: form.group.value.trim() || null,
      estimated_duration_s: num(form.duration.value),
      dependencies: [...form.dependencies.selectedOptions].map((o) => o.value),
      constraints: { earliest_start_s: num(form.earliest.value), max_start_delay_s: num(form.max_delay.value) },
      parameters,
    };
    const current = { ...op, constraints: { earliest_start_s: op.constraints?.earliest_start_s ?? null, max_start_delay_s: op.constraints?.max_start_delay_s ?? null } };
    const fields = Object.fromEntries(Object.entries(proposed).filter(([k, v]) => JSON.stringify(v) !== JSON.stringify(current[k] ?? null)));
    if (!Object.keys(fields).length) {
      error.textContent = 'Nothing changed.';
      return;
    }
    if ('estimated_duration_s' in fields) fields.duration_source = 'user';
    await this.previewAndApply([{ type: 'update_operation', id: op.id, fields }], error, () => {
      this.editing = null;
    });
  }

  // Preview → review dialog → apply. Refusals (e.g. a dependency cycle) are shown in `errorEl`.
  async previewAndApply(changes, errorEl, onApplied) {
    let preview;
    try {
      preview = await this.state.preview(changes);
    } catch (e) {
      if (errorEl) errorEl.textContent = e.message;
      else this.handlers.toast(e.message, 'error');
      return false;
    }
    if (!(await this.handlers.confirmDiff(preview))) return false;
    await this.handlers.guarded(async () => {
      onApplied?.();
      await this.state.apply(changes);
      this.handlers.toast(`Saved version ${this.state.experiment.version}: ${preview.summary}`);
    });
    return true;
  }

  // New operation (from the workflow view or the operations table).
  addOperation() {
    const x = this.state.experiment;
    if (!x) return;
    const dialog = document.querySelector('#operation-dialog');
    const form = dialog.querySelector('form');
    const types = this.state.operationTypes;
    let n = x.operations.length + 1;
    while (x.operations.some((o) => o.id === `op_${n}`)) n += 1;
    form.reset();
    form.op_id.value = `op_${n}`;
    form.type.replaceChildren(...types.map((t) => h('option', { value: t.type }, t.type)));
    form.instrument.replaceChildren(h('option', { value: '' }, '— none —'), ...x.instruments.map((r) => h('option', { value: r.id }, r.name)));
    form.dependencies.replaceChildren(...x.operations.map((o) => h('option', { value: o.id, selected: o.id === this.state.selectedOp }, `${o.id} · ${o.description}`)));
    const fill = () => {
      const t = types.find((k) => k.type === form.type.value);
      form.querySelector('.type-description').textContent = t ? `${t.description}${t.capabilities.length ? ` · needs ${t.capabilities.join(', ')}` : ''}` : '';
      form.parameters.value = JSON.stringify(t?.example || {}, null, 2);
    };
    form.type.onchange = fill;
    fill();
    form.querySelector('.error-text').textContent = '';
    form.onsubmit = async (e) => {
      e.preventDefault();
      if (e.submitter?.value === 'cancel') return dialog.close();
      const error = form.querySelector('.error-text');
      let parameters;
      try {
        parameters = JSON.parse(form.parameters.value);
      } catch (err) {
        error.textContent = `Parameters are not valid JSON: ${err.message}`;
        return;
      }
      const operation = {
        id: form.op_id.value.trim(), type: form.type.value, description: form.description.value,
        instrument: form.instrument.value || null, group: form.group.value.trim() || null,
        dependencies: [...form.dependencies.selectedOptions].map((o) => o.value),
        estimated_duration_s: form.duration.value === '' ? null : Number(form.duration.value),
        duration_source: 'user', parameters,
      };
      let preview;
      try {
        preview = await this.state.preview([{ type: 'add_operation', operation }]);
      } catch (err) {
        error.textContent = err.message;
        return;
      }
      dialog.close();
      if (!(await this.handlers.confirmDiff(preview))) return;
      await this.handlers.guarded(async () => {
        await this.state.apply([{ type: 'add_operation', operation }]);
        this.state.selectOp(operation.id);
        this.handlers.toast(`Added ${operation.id} (version ${this.state.experiment.version})`);
      });
    };
    dialog.showModal();
  }

  async removeOperation(op) {
    const changes = [{ type: 'remove_operation', id: op.id }];
    await this.handlers.guarded(async () => {
      const preview = await this.state.preview(changes);
      if (!(await this.handlers.confirmDiff(preview))) return;
      this.state.selectedOp = null;
      await this.state.apply(changes);
      this.handlers.toast(`Removed ${op.id} (version ${this.state.experiment.version})`);
    });
  }

  newExperiment() {
    const dialog = document.querySelector('#experiment-dialog');
    const form = dialog.querySelector('form');
    form.reset();
    form.template.replaceChildren(...this.state.templates.map((t) => h('option', { value: t.id }, t.name)));
    form.querySelector('.template-description').textContent = this.state.templates[0]?.description || '';
    form.template.onchange = () => {
      form.querySelector('.template-description').textContent = this.state.templates.find((t) => t.id === form.template.value)?.description || '';
    };
    form.querySelector('.lab-name').textContent = this.editor.lab?.name || '';
    dialog.showModal();
  }

  async deleteExperiment() {
    const x = this.state.experiment;
    if (!confirm(`Delete the experiment "${x.name}" and all its versions?`)) return;
    await this.handlers.guarded(async () => {
      await experimentApi.remove(x.id);
      await this.state.refreshList();
      await this.state.load(this.state.list[0]?.id || null);
    });
  }
}

// Operations table (bottom panel, "Operations" tab).

export class OperationsTable {
  constructor(root, state, editor) {
    this.root = root;
    this.state = state;
    this.editor = editor;
    for (const type of ['experiment', 'selection', 'runstatus']) state.addEventListener(type, () => this.render());
  }

  render() {
    const x = this.state.experiment;
    if (!x) return this.root.replaceChildren(h('p', { class: 'hint' }, 'No experiment loaded.'));
    const run = this.state.runStatus;
    const total = x.operations.reduce((sum, op) => sum + (op.estimated_duration_s || 0), 0);
    const roleName = (id) => {
      const role = this.state.role(id);
      if (!role) return id || '—';
      const lab = this.editor.lab;
      const inst = lab && x.lab_id === lab.id ? lab.instruments.find((i) => i.id === role.assigned_instance)?.name : role.assigned_instance;
      return `${role.name} → ${inst || 'unassigned'}`;
    };
    const rows = x.operations.map((op, n) => {
      const issues = this.state.issuesFor(op.id);
      const severity = issues.some((i) => i.severity === 'error') ? 'error' : issues.some((i) => i.severity === 'warning') ? 'warning' : '';
      return h('tr', {
        class: `${op.id === this.state.selectedOp ? 'selected' : ''} ${severity}`,
        onclick: () => this.state.selectOp(op.id), dataset: { op: op.id },
      },
      h('td', { class: 'num' }, n + 1),
      h('td', {}, op.group || ''),
      h('td', {}, severity && h('span', { class: `dot ${severity}` }, '●'), op.description || op.id),
      h('td', { class: 'mono' }, op.type),
      h('td', {}, roleName(op.instrument)),
      h('td', { class: 'num' }, fmtSeconds(op.estimated_duration_s)),
      h('td', { class: 'mono deps' }, op.dependencies.join(', ')),
      run && h('td', {}, h('span', { class: `run-status ${run[op.id] || 'pending'}` }, run[op.id] || 'pending')));
    });
    this.root.replaceChildren(
      h('div', { class: 'ops-summary' },
        `${x.name} · v${x.version} · ${x.operations.length} operations · ${fmtSeconds(total)} of instrument work (estimated, before scheduling)`),
      h('table', { class: 'ops' },
        h('thead', {}, h('tr', {}, ['#', 'Group', 'Operation', 'Type', 'Instrument', 'Est. duration', 'Depends on', ...(run ? ['Run'] : [])].map((t) => h('th', {}, t)))),
        h('tbody', {}, rows)));
    this.root.querySelector('tr.selected')?.scrollIntoView({ block: 'nearest' });
  }
}

export function renderDiff(preview) {
  const fmt = (v) => (v === null || v === undefined ? '—' : typeof v === 'object' ? (v.id || v.name || JSON.stringify(v).slice(0, 60)) : String(v));
  const counts = { error: 0, warning: 0 };
  for (const i of preview.validation.issues) if (i.severity in counts) counts[i.severity] += 1;
  return [
    h('p', {}, preview.summary),
    h('ul', { class: 'diff' }, preview.diff.slice(0, 60).map((d) => h('li', { class: `diff-${d.kind}` },
      h('code', {}, d.path), ' ',
      d.kind === 'changed' ? [h('span', { class: 'before' }, fmt(d.before)), ' → ', h('span', { class: 'after' }, fmt(d.after))]
        : h('span', { class: d.kind === 'added' ? 'after' : 'before' }, `${d.kind} ${fmt(d.after ?? d.before)}`)))),
    preview.diff.length > 60 && h('p', { class: 'hint' }, `…and ${preview.diff.length - 60} more`),
    preview.notes.length > 0 && h('ul', { class: 'notes' }, preview.notes.map((n) => h('li', {}, n))),
    h('p', { class: counts.error ? 'text-error' : 'text-ok' },
      `After this change: ${counts.error} error${counts.error === 1 ? '' : 's'}, ${counts.warning} warning${counts.warning === 1 ? '' : 's'}.`),
  ].flat().filter((n) => n instanceof Node);
}
