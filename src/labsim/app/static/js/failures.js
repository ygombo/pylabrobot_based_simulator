// Failure plan editor (labsim.failures): what goes wrong in a simulated run and how it recovers.
// Used by the Simulation tab (inject failures into a run) and by the what-if scenario editor
// (a scenario that carries failures). The server checks the plan against the experiment; this
// only builds it. Times are typed as h:mm:ss, m:ss or seconds.

import { h } from './panels.js';
import { parseClock } from './playback.js';

const KINDS = {
  instrument: 'Instrument down',
  operation: 'Operation fails',
  delay: 'Operation delayed',
  shortage: 'Resource short',
};
const LIQUIDS = ['reagent', 'sample']; // labsim.ir LIQUID_KINDS

export const fmtClock = (t) => {
  if (t == null || t === '') return '';
  t = Math.round(Number(t));
  const hh = Math.floor(t / 3600), mm = Math.floor((t % 3600) / 60), ss = t % 60;
  return hh ? `${hh}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}` : `${mm}:${String(ss).padStart(2, '0')}`;
};

export const RECOVERY_DEFAULTS = { retries: 0, retry_delay_s: 30, switch_instrument: false, wait_for_repair: true, replenish_after_s: null, on_failure: 'skip_dependents' };

// Whether a plan injects anything (a recovery policy alone does not).
export function injects(plan) {
  const r = plan?.random;
  return !!plan && ((plan.failures || []).length > 0 || !!(r && (r.operation_failure_rate > 0 || r.delay_rate > 0)));
}

// One line per failure, for tables and badges.
export function describeFailure(f, names = {}) {
  const n = (id) => names[id] || id;
  switch (f.kind) {
    case 'instrument': return `${n(f.instance)} down at ${fmtClock(f.at_s)} ${f.duration_s ? `for ${fmtClock(f.duration_s)}` : 'for the rest of the run'}`;
    case 'operation': return `${f.operation} fails ${f.after_s ? `after ${fmtClock(f.after_s)}` : 'as it starts'}${(f.attempts || 1) > 1 ? ` (first ${f.attempts} attempts)` : ''}`;
    case 'delay': return `${f.operation}${f.start_s ? ` starts ${fmtClock(f.start_s)} late` : ''}${f.extra_s ? ` runs ${fmtClock(f.extra_s)} longer` : ''}`;
    case 'shortage': return `${n(f.resource)}: only ${f.available}`;
    default: return f.kind;
  }
}

export class FailureEditor {
  // experiment: the IR (operations, resources); instruments: [{ id, name }]; plan: a FailurePlan or null.
  constructor({ experiment, instruments, plan = null, title = 'Failures to inject', onChange = null }) {
    this.experiment = experiment;
    this.instruments = instruments;
    this.title = title;
    this.onChange = onChange;
    this.rows = h('div', { class: 'fe-rows' });
    const p = plan || {};
    this.el = h('div', { class: 'fe' });
    this.build(p);
  }

  changed() { this.onChange?.(); }

  build(p) {
    const r = { ...RECOVERY_DEFAULTS, ...(p.recovery || {}) };
    const rnd = p.random || {};
    const add = h('select', {
      class: 'fe-add', title: 'Add a failure',
      onchange: (e) => { if (e.target.value) { this.addRow({ kind: e.target.value }); e.target.value = ''; this.changed(); } },
    }, h('option', { value: '' }, '+ Add a failure…'), Object.entries(KINDS).map(([k, label]) => h('option', { value: k }, label)));
    const num = (name, value, attrs = {}) => h('input', { type: 'number', name, value: value ?? '', ...attrs, oninput: () => this.changed() });
    const time = (name, value, placeholder = '0:00') => h('input', { type: 'text', name, class: 'fe-time mono', placeholder, value: fmtClock(value), oninput: () => this.changed() });
    const check = (name, checked) => h('input', { type: 'checkbox', name, checked, onchange: () => this.changed() });
    const lbl = (text, input, title) => h('label', { class: 'fe-field', title }, h('span', {}, text), input);
    this.random = h('div', { class: 'fe-line' },
      h('span', { class: 'fe-kind' }, 'Random'),
      lbl('failures %', num('random_fail', rnd.operation_failure_rate ? Math.round(rnd.operation_failure_rate * 1000) / 10 : '', { min: 0, max: 100, step: 'any', placeholder: '0' }),
        'Chance that each attempt of an operation fails (seeded: the same seed gives the same failures)'),
      lbl('fail', h('select', { name: 'random_at', onchange: () => this.changed() },
        h('option', { value: 'start', selected: rnd.at !== 'anytime' }, 'as it starts'),
        h('option', { value: 'anytime', selected: rnd.at === 'anytime' }, 'part way (work done stays done)'))),
      lbl('delays %', num('random_delay', rnd.delay_rate ? Math.round(rnd.delay_rate * 1000) / 10 : '', { min: 0, max: 100, step: 'any', placeholder: '0' }),
        'Chance that an operation starts late'),
      lbl('up to', time('random_max_delay', rnd.max_delay_s ?? 300, '5:00')));
    this.recovery = h('div', { class: 'fe-line' },
      h('span', { class: 'fe-kind' }, 'Recovery'),
      lbl('retries', num('retries', r.retries || '', { min: 0, max: 10, step: 1, placeholder: '0' }), 'Retries of a failed operation'),
      lbl('after', time('retry_delay', r.retry_delay_s, '0:30'), 'Wait before a retry'),
      lbl('switch instrument', check('switch_instrument', r.switch_instrument), 'Use another capable instrument while one is down (unless a plate is on it)'),
      lbl('wait for repair', check('wait_for_repair', r.wait_for_repair), 'Wait for a down instrument to be repaired; otherwise what needs it fails'),
      lbl('replenish after', time('replenish_after', r.replenish_after_s, 'never'), 'An operator refills what ran out after this long (blank: nobody does)'),
      lbl('on failure', h('select', { name: 'on_failure', onchange: () => this.changed() },
        h('option', { value: 'skip_dependents', selected: r.on_failure !== 'abort' }, 'skip what depends on it'),
        h('option', { value: 'abort', selected: r.on_failure === 'abort' }, 'abort the run'))));
    this.el.replaceChildren(
      h('div', { class: 'fe-head' }, h('span', { class: 'section-title inline' }, this.title), add,
        h('small', { class: 'muted' }, 'Failures happen only in simulation; plans never assume them.')),
      this.rows, this.random, this.recovery);
    this.rows.replaceChildren();
    for (const f of p.failures || []) this.addRow(f);
  }

  addRow(f) {
    const ops = this.experiment?.operations || [];
    const resources = (this.experiment?.resources || []).filter((r) => r.kind === 'tip_rack' || (LIQUIDS.includes(r.kind) && (r.container || r.total_volume_ul != null)));
    const time = (name, value, placeholder = '0:00', title = '') => h('input', { type: 'text', name, class: 'fe-time mono', placeholder, title, value: fmtClock(value), oninput: () => this.changed() });
    const text = (name, value, placeholder) => h('input', { type: 'text', name, class: 'fe-reason', placeholder, value: value || '', maxlength: 200, oninput: () => this.changed() });
    const select = (name, options, value) => h('select', { name, onchange: () => this.changed() }, options.map(([v, label]) => h('option', { value: v, selected: v === value }, label)));
    const lbl = (label, input, title) => h('label', { class: 'fe-field', title }, h('span', {}, label), input);
    const opOptions = ops.map((o) => [o.id, `${o.id} · ${o.description || o.type}`]);
    let fields;
    if (f.kind === 'instrument') {
      fields = [
        lbl('instrument', select('instance', this.instruments.map((i) => [i.id, i.name]), f.instance)),
        lbl('at', time('at_s', f.at_s ?? 0, '0:00', 'Simulated time after the run starts')),
        lbl('for', time('duration_s', f.duration_s, 'rest of run', 'Until it is repaired (blank: for the rest of the run)')),
        text('reason', f.reason, 'reason (instrument fault)')];
    } else if (f.kind === 'operation') {
      fields = [
        lbl('operation', select('operation', opOptions, f.operation)),
        lbl('first attempts', h('input', { type: 'number', name: 'attempts', min: 1, max: 20, step: 1, value: f.attempts ?? 1, oninput: () => this.changed() }), 'Its first n attempts fail'),
        lbl('after', time('after_s', f.after_s ?? 0, '0:00', '0: it fails as it starts, before doing anything')),
        text('error', f.error, 'error (simulated failure)')];
    } else if (f.kind === 'delay') {
      fields = [
        lbl('operation', select('operation', opOptions, f.operation)),
        lbl('starts late', time('start_s', f.start_s, '0:00')),
        lbl('runs longer', time('extra_s', f.extra_s, '0:00')),
        text('reason', f.reason, 'reason (delayed)')];
    } else {
      const unit = (id) => {
        const r = resources.find((x) => x.id === id);
        return !r ? '' : r.kind === 'tip_rack' ? 'tips' : r.container ? `µL per well (normally ${r.volume_ul_per_well})` : `µL (normally ${r.total_volume_ul})`;
      };
      const unitEl = h('small', { class: 'muted' }, unit(f.resource || resources[0]?.id));
      const res = h('select', { name: 'resource', onchange: (e) => { unitEl.textContent = unit(e.target.value); this.changed(); } },
        resources.map((r) => h('option', { value: r.id, selected: r.id === f.resource }, `${r.name} (${r.kind.replace('_', ' ')})`)));
      fields = [
        lbl('resource', res),
        lbl('available', h('input', { type: 'number', name: 'available', min: 0, step: 'any', value: f.available ?? 0, oninput: () => this.changed() })),
        unitEl, text('reason', f.reason, 'reason (ran short)')];
    }
    const row = h('div', { class: 'fe-line fe-row', dataset: { kind: f.kind } },
      h('span', { class: 'fe-kind' }, KINDS[f.kind]), ...fields,
      h('button', { type: 'button', class: 'icon-btn', title: 'Remove this failure', onclick: () => { row.remove(); this.changed(); } }, '×'));
    this.rows.append(row);
  }

  // The plan, or null when it injects nothing and recovers nothing. Throws on an unreadable time.
  value() {
    const read = (el, optional = false) => {
      const text = el.value.trim();
      if (!text) {
        if (optional) return null;
        return 0;
      }
      const v = parseClock(text);
      if (v == null) throw new Error(`Not a time: “${text}” (try 1:02:03, 5:00 or 300)`);
      return v;
    };
    const q = (root, name) => root.querySelector(`[name="${name}"]`);
    const failures = [...this.rows.querySelectorAll('.fe-row')].map((row) => {
      const kind = row.dataset.kind;
      const reason = (name) => q(row, name)?.value.trim();
      if (kind === 'instrument') {
        const f = { kind, instance: q(row, 'instance').value, at_s: read(q(row, 'at_s')), duration_s: read(q(row, 'duration_s'), true) };
        if (reason('reason')) f.reason = reason('reason');
        return f;
      }
      if (kind === 'operation') {
        const f = { kind, operation: q(row, 'operation').value, attempts: Number(q(row, 'attempts').value || 1), after_s: read(q(row, 'after_s')) };
        if (reason('error')) f.error = reason('error');
        return f;
      }
      if (kind === 'delay') {
        const f = { kind, operation: q(row, 'operation').value, start_s: read(q(row, 'start_s')), extra_s: read(q(row, 'extra_s')) };
        if (!f.start_s && !f.extra_s) throw new Error(`The delay of ${f.operation} needs a late start or a longer run`);
        if (reason('reason')) f.reason = reason('reason');
        return f;
      }
      const f = { kind, resource: q(row, 'resource').value, available: Number(q(row, 'available').value || 0) };
      if (reason('reason')) f.reason = reason('reason');
      return f;
    });
    const plan = { failures };
    const fail = Number(q(this.random, 'random_fail').value || 0) / 100;
    const delay = Number(q(this.random, 'random_delay').value || 0) / 100;
    if (fail > 0 || delay > 0) {
      plan.random = { operation_failure_rate: fail, delay_rate: delay, at: q(this.random, 'random_at').value,
        max_delay_s: read(q(this.random, 'random_max_delay'), true) ?? 300 };
    }
    const rec = this.recovery;
    plan.recovery = {
      retries: Number(q(rec, 'retries').value || 0),
      retry_delay_s: read(q(rec, 'retry_delay'), true) ?? 30,
      switch_instrument: q(rec, 'switch_instrument').checked,
      wait_for_repair: q(rec, 'wait_for_repair').checked,
      replenish_after_s: read(q(rec, 'replenish_after'), true),
      on_failure: q(rec, 'on_failure').value,
    };
    const r = plan.recovery;
    const recovers = r.retries > 0 || r.switch_instrument || r.replenish_after_s != null || r.on_failure === 'abort' || !r.wait_for_repair;
    return injects(plan) || recovers ? plan : null;
  }

  count() {
    try { const p = this.value(); return p ? (p.failures.length + (p.random ? 1 : 0)) : 0; } catch { return this.rows.children.length; }
  }
}
