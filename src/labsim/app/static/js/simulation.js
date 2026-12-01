// Simulation view (bottom panel) and the 3D heads-up display. Runs of labsim.engine are
// started and controlled here; what is shown (3D, HUD, the as-run Gantt, operation statuses)
// is the SimPlayer's state at its current time, built only from the run's events.

import { h } from './panels.js';
import { recordingsApi } from './recordings.js';
import { renderGantt } from './schedule.js';

const SPEEDS = [[1, '1×'], [10, '10×'], [100, '100×'], [1000, '1000×'], [null, 'as fast as possible']];
const PLAYBACK = [[1, '1×'], [10, '10×'], [60, '60×'], [600, '600×'], [3600, '3600×']];
const OBJECTIVE_LABELS = { makespan: 'Shortest total time', fifo: 'First come, first served', waiting: 'Least waiting', balance: 'Balanced load' };
const GROUP_COLORS = ['#3b82f6', '#f97316', '#10b981', '#a78bfa', '#eab308', '#ec4899', '#14b8a6', '#ef4444'];
const KIND_COLORS = { tip_rack: '#d9dee7', reservoir: '#8b5cf6', plate: '#94a3b8' };

const clock = (t) => {
  t = Math.round(t || 0);
  const hh = Math.floor(t / 3600), mm = Math.floor((t % 3600) / 60), ss = t % 60;
  return `${hh}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}`;
};

async function request(method, path, body) {
  const response = await fetch(path, { method, headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined });
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : JSON.stringify(data?.detail));
  return data;
}

function describeEvent(e) {
  const d = e.data;
  switch (e.type) {
    case 'operation.started': return `start ${d.op} on ${d.instruments.join(', ')}`;
    case 'operation.completed': return `done ${d.op} (${Math.round(d.duration_s)} s)`;
    case 'operation.failed': return `FAILED ${d.op}: ${d.error}`;
    case 'operation.skipped': return `skipped ${d.op}: ${d.reason}`;
    case 'instrument.state': return `${d.instance} ${d.state}${d.op ? ` (${d.op})` : ''}`;
    case 'instrument.command': return `${d.instance} ⟵ ${d.command.slice(0, 70)}`;
    case 'labware.moving': return `${d.labware} leaving ${d.from ?? '—'} for ${d.to ?? '—'}`;
    case 'labware.moved': return `${d.labware}: ${d.from ?? '—'} → ${d.to ?? '—'} (${d.how})`;
    case 'measurement': return `read ${d.labware} (${d.mode}${d.wavelength_nm ? ` ${d.wavelength_nm} nm` : ''})`;
    case 'run.completed': return `run completed ${d.ok ? 'ok' : 'with failures'}: ${clock(d.makespan_s)}`;
    default: return e.type.replace('run.', 'run ') + (d.message ? `: ${d.message}` : d.speed !== undefined ? `: ${d.speed ?? 'max'}` : '');
  }
}

export class SimulationView {
  constructor(root, experiments, editor, viewport, player, { toast, guarded, onOpenLab, onLibrary }) {
    this.root = root;
    this.experiments = experiments;
    this.editor = editor;
    this.viewport = viewport;
    this.player = player;
    this.handlers = { toast, guarded, onOpenLab, onLibrary };
    this.runs = [];
    this.speed = 100;
    this.objective = null;
    this.showCommands = false;
    this.source = null;
    this.lastRender = 0;
    this.hud = h('div', { class: 'sim-hud', hidden: true });
    viewport.container.append(this.hud);
    experiments.addEventListener('experiment', () => this.onExperiment());
    editor.addEventListener('lab', () => this.onFrame(true));
    player.addEventListener('frame', () => this.onFrame());
    player.addEventListener('state', () => this.scheduleRender());
    player.addEventListener('reset', () => { this.viewport.clearSim(); this.onFrame(true); });
    player.estimate = (op) => this.operation(op)?.estimated_duration_s || 20;
  }

  get run() { return this.player.run; }

  // The experiment the run executed: from its recording when one is open (it may not be in
  // this installation), otherwise the experiment in the editor.
  experiment() {
    return this.player.context?.experiment || this.experiments.experiment;
  }

  operation(opId) {
    return this.experiment()?.operations.find((o) => o.id === opId);
  }

  async onExperiment() {
    const x = this.experiments.experiment;
    if (this.run && x && this.run.experiment_id !== x.id) this.reset();
    await this.refreshRuns();
    this.render();
  }

  async refreshRuns() {
    const x = this.experiments.experiment;
    this.runs = x ? await request('GET', `/api/runs?experiment_id=${x.id}`).catch(() => []) : [];
  }

  defaultObjective() {
    const x = this.experiments.experiment;
    return this.objective || x?.schedule?.objective || this.experiments.plan()?.objective || 'makespan';
  }

  reset() {
    this.source?.close();
    this.source = null;
    this.player.reset(null);
  }

  // The run's lab is the one open in the workspace (otherwise the 3D view cannot show it).
  labShown() {
    const lab = this.run?.lab_id;
    return !!lab && this.editor.lab?.id === lab;
  }

  labwareInfo() {
    const x = this.experiment();
    if (!x) return {};
    const groups = [...new Set(x.operations.map((o) => o.group))];
    const groupOf = {};
    for (const op of x.operations) for (const r of op.outputs) groupOf[r] ??= op.group;
    return Object.fromEntries(x.resources.filter((r) => ['plate', 'tip_rack', 'reservoir'].includes(r.kind)).map((r, order) => {
      const g = groupOf[r.id];
      const color = r.kind === 'plate' && g ? GROUP_COLORS[groups.indexOf(g) % GROUP_COLORS.length] : KIND_COLORS[r.kind];
      return [r.id, { kind: r.kind, color, order, label: r.id }];
    }));
  }

  onFrame(force = false) {
    const p = this.player;
    if (!this.run || p.events.length === 0) {
      this.viewport.clearSim();
      this.hud.hidden = true;
      return;
    }
    const state = p.state();
    if (this.labShown()) {
      this.viewport.setSimFrame({
        state, moves: p.moves(), labware: this.labwareInfo(),
        describe: (op) => this.operation(op)?.description || op || '',
      });
    } else {
      this.viewport.clearSim();
    }
    this.renderHud(state);
    const cursor = this.root.querySelector('#sim-time');
    if (cursor) {
      cursor.value = String(p.t);
      this.root.querySelector('#sim-time-label').textContent = clock(p.t);
    }
    const now = performance.now();
    if (force || now - this.lastRender > 250) this.render();
  }

  renderHud(state) {
    const p = this.player;
    const ops = Object.entries(state.operations);
    const finished = ops.filter(([, o]) => ['done', 'failed', 'skipped'].includes(o.status)).length;
    const running = ops.filter(([, o]) => o.status === 'running');
    const planned = state.planned;
    const remaining = planned != null ? Math.max(0, planned - p.t) : null;
    const wall = remaining != null && state.speed && p.live ? remaining / state.speed : null;
    const mode = p.live ? (p.follow ? 'live' : 'reviewing live run') : p.playing ? 'playback' : 'review';
    this.hud.hidden = false;
    this.hud.replaceChildren(...[
      h('div', { class: 'hud-row' },
        h('span', { class: `sim-badge ${p.latest.status}`, title: 'Status of the run' }, p.latest.status), h('span', { class: 'hud-mode' }, mode),
        h('span', { class: 'hud-clock', title: 'Simulated time shown' }, clock(p.t))),
      h('div', { class: 'sim-progress' }, h('div', { style: `width:${ops.length ? Math.round((finished / ops.length) * 100) : 0}%` })),
      h('div', { class: 'hud-row muted' }, `${finished}/${ops.length} operations`,
        remaining != null && state.status !== 'completed' ? ` · ≈${clock(remaining)} left by plan${wall != null ? ` (${clock(wall)} at ${state.speed}×)` : ''}` : '',
        state.status === 'completed' ? ` · finished at ${clock(state.makespan)}` : ''),
      running.length > 0 && h('ul', { class: 'hud-ops' }, running.slice(0, 5).map(([id]) =>
        h('li', {}, this.operation(id)?.description || id))),
      !this.labShown() && this.run?.lab_id && h('div', { class: 'hud-row' },
        this.labKnown === false && this.run.recording_id
          ? h('button', { class: 'btn', onclick: () => this.importLab() }, 'Show in 3D (import its lab from the recording)')
          : h('button', { class: 'btn', onclick: () => this.handlers.onOpenLab(this.run.lab_id) }, 'Show in 3D (open its lab)')),
      p.live && h('div', { class: 'hud-row rec' }, h('span', { class: 'rec-dot' }, '●'), `Recording · ${p.latest.events} events`),
    ].filter((n) => n instanceof Node));
  }

  scheduleRender() {
    clearTimeout(this.renderTimer);
    this.renderTimer = setTimeout(() => this.render(), 60);
  }

  async start() {
    const x = this.experiments.experiment;
    if (!x) return;
    this.reset();
    await this.handlers.guarded(async () => {
      const run = await request('POST', `/api/experiments/${x.id}/runs`, { version: x.version, objective: this.defaultObjective(), speed: this.speed });
      this.player.startLive(run);
      this.listen(run.id);
      this.render();
    });
  }

  listen(runId) {
    const source = new EventSource(`/api/runs/${runId}/stream?after=${this.player.events.length ? this.player.events[this.player.events.length - 1].seq : 0}`);
    this.source = source;
    // Messages from a stream the view has moved on from (another run is shown) are ignored.
    const current = () => this.source === source && this.player.run?.id === runId;
    source.addEventListener('sim', (m) => { if (current()) this.player.push(JSON.parse(m.data)); });
    source.addEventListener('end', async (m) => {
      source.close();
      if (!current()) return;
      this.source = null;
      this.player.finishLive(JSON.parse(m.data));
      await this.refreshRuns();
      this.render();
    });
  }

  async view(runId) {
    this.reset();
    await this.handlers.guarded(async () => {
      const [info, events] = await Promise.all([request('GET', `/api/runs/${runId}`), request('GET', `/api/runs/${runId}/events`)]);
      if (['running'].includes(info.info.status)) {
        this.player.startLive(info.info);
        for (const e of events) this.player.push(e);
        this.listen(runId);
      } else {
        this.player.load(info.info, events);
      }
      this.render();
    });
  }

  async openRecording(recordingId) {
    await this.handlers.guarded(async () => {
      const [context, events] = await Promise.all([recordingsApi.context(recordingId), recordingsApi.events(recordingId)]);
      const meta = context.metadata;
      const local = this.experiments.list.find((e) => e.id === meta.experiment_id);
      if (local && this.experiments.experiment?.id !== meta.experiment_id) await this.experiments.load(meta.experiment_id);
      this.source?.close();
      this.source = null;
      const labs = await fetch('/api/labs').then((r) => r.json()).catch(() => []);
      this.labKnown = !meta.lab_id || labs.some((l) => l.id === meta.lab_id);
      const run = {
        id: meta.session_id, recording_id: meta.recording_id, experiment_id: meta.experiment_id,
        version: meta.experiment_version, lab_id: meta.lab_id, objective: meta.objective, status: meta.status,
        result: context.result, fromRecording: true,
      };
      this.player.load(run, events);
      this.player.context = context;
      this.onFrame(true);
      this.handlers.toast(`Opened recording ${meta.recording_id}: ${events.length} events`);
    });
  }

  async importLab() {
    await this.handlers.guarded(async () => {
      const lab = await recordingsApi.importLab(this.run.recording_id);
      this.run.lab_id = lab.id;
      this.labKnown = true;
      this.handlers.onOpenLab(lab.id);
      this.handlers.toast(`Added “${lab.name}” to your labs`);
    });
  }

  async control(cmd, value) {
    if (!this.run) return;
    await this.handlers.guarded(() => request('POST', `/api/runs/${this.run.id}/control`, { cmd, value }));
  }

  async save() {
    const use = this.root.querySelector('#sim-use-durations')?.checked;
    await this.handlers.guarded(async () => {
      const saved = await request('POST', `/api/runs/${this.run.id}/save`, { use_measured_durations: !!use });
      this.run.saved_version = saved.experiment.version;
      await this.experiments.load(saved.experiment.id);
      await this.experiments.refreshList();
      this.handlers.toast(`Saved simulated results as version ${saved.experiment.version}`);
      this.render();
    });
  }

  focusOperation(opId) {
    this.experiments.selectOp(opId);
    const inst = this.player.state().operations[opId]?.instruments?.[0]
      || this.player.events.find((e) => e.type === 'operation.started' && e.data.op === opId)?.data.instruments?.[0];
    if (inst && this.labShown()) this.viewport.focus(inst);
  }

  render() {
    if (this.scrubbing) return; // never rebuild the slider under the user's pointer
    this.lastRender = performance.now();
    const x = this.experiments.experiment;
    if (!x) return this.root.replaceChildren(h('p', { class: 'hint' }, 'No experiment loaded.'));
    const p = this.player;
    const s = p.state();
    const latest = p.latest;
    const live = p.live && ['running', 'paused', 'idle'].includes(latest.status);
    const finished = this.run && !p.live;
    const objectives = this.experiments.objectives || {};

    const controls = h('div', { class: 'sim-controls' },
      h('label', {}, 'Objective ', h('select', { disabled: live, onchange: (e) => { this.objective = e.target.value; } },
        Object.keys(objectives).map((o) => h('option', { value: o, selected: o === this.defaultObjective(), title: objectives[o] }, OBJECTIVE_LABELS[o] || o)))),
      h('label', {}, 'Speed ', h('select', {
        onchange: (e) => { this.speed = e.target.value === '' ? null : Number(e.target.value); if (live) this.control('speed', this.speed); },
      }, SPEEDS.map(([v, label]) => h('option', { value: v ?? '', selected: v === this.speed }, label)))),
      h('button', { class: 'btn primary', disabled: live, onclick: () => this.start() }, finished ? 'Run again' : 'Start'),
      latest.status === 'paused'
        ? h('button', { class: 'btn', onclick: () => this.control('resume') }, 'Resume')
        : h('button', { class: 'btn', disabled: !live || latest.status !== 'running', onclick: () => this.control('pause') }, 'Pause'),
      h('button', { class: 'btn', disabled: !live, title: 'Advance to the next moment something happens, then pause', onclick: () => this.control('step') }, 'Step'),
      h('button', { class: 'btn danger', disabled: !live, onclick: () => this.control('stop') }, 'Stop'),
      this.run && !live && h('button', { class: 'btn subtle', onclick: () => { this.reset(); this.render(); } }, 'Clear'));

    const timeline = this.run && p.events.length > 0 && h('div', { class: 'sim-timeline' },
      !live && h('button', { class: 'icon-btn', title: p.playing ? 'Pause playback' : 'Play back', onclick: () => { p.playing ? p.pause() : p.play(); this.render(); } }, p.playing ? '❚❚' : '▶'),
      !live && h('select', { title: 'Playback speed', onchange: (e) => { p.playSpeed = Number(e.target.value); } },
        PLAYBACK.map(([v, label]) => h('option', { value: v, selected: v === p.playSpeed }, label))),
      h('input', { id: 'sim-time', type: 'range', min: 0, max: Math.max(p.end, p.live ? p.liveClock() : 0, 1), step: 'any', value: p.t,
        onpointerdown: () => { this.scrubbing = true; },
        onpointerup: () => { this.scrubbing = false; this.render(); },
        oninput: (e) => { p.pause(); p.setTime(Number(e.target.value)); } }),
      h('span', { id: 'sim-time-label', class: 'mono' }, clock(p.t)),
      live && !p.follow && h('button', { class: 'btn', onclick: () => { p.follow = true; p.loop(); } }, 'Live'));

    const ops = Object.values(s.operations);
    const done = ops.filter((o) => ['done', 'failed', 'skipped'].includes(o.status)).length;
    const status = h('div', { class: 'sim-status' },
      h('span', { class: `sim-badge ${latest.status}` }, latest.status),
      h('span', { class: 'sim-clock', title: 'Simulated time shown' }, clock(p.t)),
      h('div', { class: 'sim-progress', title: `${done} of ${ops.length} operations` }, h('div', { style: `width:${ops.length ? Math.round((done / ops.length) * 100) : 0}%` })),
      h('span', {}, `${done}/${ops.length} operations · ${latest.events} events`),
      latest.planned != null && h('span', { class: 'muted' }, `planned ${clock(latest.planned)}`),
      latest.makespan != null && h('strong', {}, `simulated ${clock(latest.makespan)}`),
      live && h('span', { class: 'rec' }, h('span', { class: 'rec-dot' }, '●'), ' recording'),
      this.run?.recording_id && !live && h('span', { class: 'rec-links' },
        `recording ${this.run.recording_id}`,
        h('a', { class: 'link-btn', href: recordingsApi.downloadUrl(this.run.recording_id), download: '' }, 'export .labrec'),
        h('button', { class: 'link-btn', onclick: () => this.handlers.onLibrary?.() }, 'library')));

    const instruments = h('div', { class: 'sim-col' },
      h('div', { class: 'section-title' }, 'Instruments'),
      Object.entries(s.instruments).map(([id, i]) => h('div', { class: `sim-inst ${i.state}`, onclick: () => this.labShown() && this.viewport.focus(id) },
        h('span', { class: 'dot' }, '●'), h('span', {}, i.name), h('small', {}, i.op || (i.kind === 'virtual' ? 'virtual' : 'idle'), i.commands ? ` · ${i.commands} cmds` : ''))),
      h('div', { class: 'section-title' }, 'Labware'),
      Object.entries(s.labware).filter(([id]) => this.labwareInfo()[id]?.kind === 'plate').map(([id, where]) =>
        h('div', { class: 'sim-lw' }, h('span', {}, id), h('small', {}, s.moving[id] ? `moving to ${s.instruments[s.moving[id].to]?.name || s.moving[id].to}` : s.instruments[where]?.name || where || 'off deck'))));

    const shown = p.events.filter((e) => e.t <= p.t + 1e-9 && (this.showCommands || e.type !== 'instrument.command'));
    const log = h('div', { class: 'sim-col wide' },
      h('div', { class: 'section-title' }, 'Events up to the time shown',
        h('label', { class: 'toggle' }, h('input', { type: 'checkbox', checked: this.showCommands, onchange: (e) => { this.showCommands = e.target.checked; this.render(); } }), ' firmware commands')),
      h('div', { class: 'sim-log' }, shown.slice(-150).reverse().map((e) =>
        h('div', { class: `sim-ev ${e.type.replace('.', '-')}`, onclick: () => this.onEventClick(e) },
          h('span', { class: 'mono' }, clock(e.t)), describeEvent(e)))));

    const history = h('div', { class: 'sim-col' },
      h('div', { class: 'section-title' }, `Runs of this experiment (${this.runs.length})`),
      [...this.runs].reverse().slice(0, 8).map((r) => h('div', { class: `sim-run ${this.run?.id === r.id ? 'current' : ''}`, onclick: () => this.view(r.id) },
        h('span', {}, `v${r.version} · ${OBJECTIVE_LABELS[r.objective] || r.objective}`),
        h('small', {}, `${r.status}${r.result?.makespan_s ? ` · ${clock(r.result.makespan_s)}` : ''}${r.saved_version ? ` · saved v${r.saved_version}` : ''}`))));

    this.root.replaceChildren(...[controls, status, timeline,
      latest.warnings.length > 0 && h('div', { class: 'notice' }, latest.warnings.join(' · ')),
      finished && this.results(),
      this.run && p.events.length > 0 && this.asRunGantt(s),
      h('div', { class: 'sim-grid' }, instruments, log, history)].filter((n) => n instanceof Node));
  }

  onEventClick(e) {
    const op = e.data.op;
    if (op) this.focusOperation(op);
    else if (e.data.instance && this.labShown()) this.viewport.focus(e.data.instance);
    this.player.pause();
    this.player.setTime(e.t);
  }

  // The run as it happened: instruments busy and plates held, from the events, with the cursor at
  // the time shown.
  asRunGantt(stateAtT) {
    const p = this.player;
    const x = this.experiment();
    const ops = new Map(x.operations.map((o) => [o.id, o]));
    const end = p.live ? Math.max(p.liveClock(), p.latest.t) : p.end;
    const lanes = new Map();
    const lane = (id) => {
      if (!lanes.has(id)) lanes.set(id, { instance: id, name: p.latest.instruments[id]?.name || id, roles: [], capacity: null, busy: [], holds: [], utilization: 0 });
      return lanes.get(id);
    };
    const started = {};
    const operations = [];
    const holdStart = {};
    const kinds = Object.fromEntries(Object.entries(p.latest.instruments).map(([id, i]) => [id, i.kind]));
    for (const e of p.events) {
      const d = e.data;
      if (e.type === 'run.started') for (const [lw, where] of Object.entries(d.labware)) if (where && this.labwareInfo()[lw]?.kind === 'plate') holdStart[lw] = { where, t: 0 };
      if (e.type === 'operation.started') started[d.op] = { t: e.t, instruments: d.instruments };
      if (e.type === 'operation.completed' || e.type === 'operation.failed') {
        const st = started[d.op];
        if (st) {
          for (const iid of st.instruments) lane(iid).busy.push({ start_s: st.t, end_s: e.t, operation_id: d.op });
          operations.push({ operation_id: d.op, group: ops.get(d.op)?.group, description: ops.get(d.op)?.description || d.op,
            start_s: st.t, end_s: e.t, ready_s: st.t, waited_s: 0, status: e.type === 'operation.failed' ? 'failed' : '' });
          delete started[d.op];
        }
      }
      if (e.type === 'labware.moved') {
        const prev = holdStart[d.labware];
        if (prev && kinds[prev.where] !== 'liquid_handler') lane(prev.where).holds.push({ start_s: prev.t, end_s: e.t, labware: d.labware });
        if (d.to) holdStart[d.labware] = { where: d.to, t: e.t };
      }
    }
    for (const [op, st] of Object.entries(started)) {  // still running
      for (const iid of st.instruments) lane(iid).busy.push({ start_s: st.t, end_s: end, operation_id: op });
      operations.push({ operation_id: op, group: ops.get(op)?.group, description: ops.get(op)?.description || op,
        start_s: st.t, end_s: end, ready_s: st.t, waited_s: 0, status: 'running' });
    }
    for (const [lw, hs] of Object.entries(holdStart)) {
      if (kinds[hs.where] && kinds[hs.where] !== 'liquid_handler' && !lane(hs.where).holds.some((hd) => hd.labware === lw && hd.start_s === hs.t)) {
        lane(hs.where).holds.push({ start_s: hs.t, end_s: end, labware: lw });
      }
    }
    for (const l of lanes.values()) l.utilization = end ? l.busy.reduce((sum, b) => sum + (b.end_s - b.start_s), 0) / end : 0;
    const groups = [...new Set(x.operations.map((o) => o.group))];
    const plan = {
      lanes: [...lanes.values()].filter((l) => l.busy.length || l.holds.length).sort((a, b) => a.name.localeCompare(b.name)),
      operations, metrics: { makespan_s: end, lower_bound_s: p.latest.planned, plate_wait_s: undefined },
    };
    return h('div', { class: 'sim-gantt' },
      h('div', { class: 'section-title' }, 'As simulated', h('span', { class: 'muted' }, 'green line: planned end · white line: time shown')),
      renderGantt(plan, {
        width: Math.max(400, (this.root.clientWidth || 900) - 30), groupColor: (g) => GROUP_COLORS[Math.max(0, groups.indexOf(g)) % GROUP_COLORS.length],
        selectedOp: this.experiments.selectedOp, onSelect: (op) => this.focusOperation(op), cursor: p.t, boundLabel: 'Planned end',
        span: Math.max(end, p.latest.planned || 0),
      }));
  }

  results() {
    const s = this.player.latest;
    const result = this.run?.result || {};
    const failures = Object.entries(result.failures || {});
    const skipped = Object.keys(result.skipped || {}).length;
    const reads = s.measurements.map((m) => {
      const columns = m.values[0].map((_, c) => m.values.reduce((sum, row) => sum + row[c], 0) / m.values.length);
      return h('tr', {}, h('td', {}, m.labware), h('td', {}, `${m.mode}${m.wavelength_nm ? ` ${m.wavelength_nm} nm` : ''}`),
        h('td', { class: 'mono' }, columns.slice(0, 12).map((v) => v.toFixed(3)).join('  ')));
    });
    return h('div', { class: 'sim-results' },
      h('div', { class: s.ok ? 'text-ok' : 'text-error' },
        s.status === 'completed' ? (s.ok ? 'Completed: every operation ran.' : `Completed with ${failures.length} failure(s), ${skipped} skipped.`) : `Run ${s.status}.`),
      ...failures.map(([op, msg]) => h('div', { class: 'text-error' }, `${op}: ${msg}`)),
      reads.length > 0 ? h('table', { class: 'sim-reads' },
        h('thead', {}, h('tr', {}, h('th', {}, 'Plate'), h('th', {}, 'Read'), h('th', {}, 'Column means (simulated)'))), h('tbody', {}, reads)) : '',
      this.run?.status === 'completed' && !this.run.saved_version && !this.run.fromRecording ? h('div', { class: 'button-row tight' },
        h('button', { class: 'btn primary', onclick: () => this.save() }, 'Save results to experiment'),
        h('label', { class: 'toggle', title: 'Replace duration estimates with the simulated durations (edits operations, detaching a template protocol)' },
          h('input', { type: 'checkbox', id: 'sim-use-durations' }), ' use simulated durations for planning')) : '',
      this.run?.saved_version ? h('div', { class: 'hint' }, `Saved as version ${this.run.saved_version}. Results are marked simulated, never as measurements.`) : '');
  }
}
