// Simulation view (bottom panel) and the 3D heads-up display. Runs of labsim.engine are
// started and controlled here; what is shown (3D, HUD, the as-run Gantt, operation statuses)
// is the SimPlayer's state at its current time, built only from the run's events.
//
// Recordings open in playback mode (Milestone 9): a read-only view reconstructed from the
// recording alone (its experiment, its lab layout in 3D, windows of its events), with full
// transport controls, an interactive timeline and event details. Playback never starts, controls
// or saves a run.

import { FailureEditor } from './failures.js';
import { h } from './panels.js';
import { PLAYBACK_SPEEDS } from './player.js';
import { PlaybackTimeline, RecordingSource, parseClock, recordedLayout } from './playback.js';
import { recordingsApi } from './recordings.js';
import { renderGantt } from './schedule.js';

const SPEEDS = [[1, '1×'], [10, '10×'], [100, '100×'], [1000, '1000×'], [null, 'as fast as possible']];
const PLAYBACK = PLAYBACK_SPEEDS.map((v) => [v, `${v}×`]);
const OBJECTIVE_LABELS = { makespan: 'Shortest total time', fifo: 'First come, first served', waiting: 'Least waiting', balance: 'Balanced load' };
const GROUP_COLORS = ['#3b82f6', '#f97316', '#10b981', '#a78bfa', '#eab308', '#ec4899', '#14b8a6', '#ef4444'];
const KIND_COLORS = { tip_rack: '#d9dee7', reservoir: '#8b5cf6', plate: '#94a3b8' };

const clock = (t) => {
  t = Math.round(t || 0);
  const hh = Math.floor(t / 3600), mm = Math.floor((t % 3600) / 60), ss = t % 60;
  return `${hh}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}`;
};
// Playback shows tenths: several things can happen within one second.
const fine = (t) => {
  const whole = Math.floor((t || 0) + 1e-9);
  const tenth = Math.floor(((t || 0) - whole) * 10 + 1e-6);
  return `${clock(whole)}.${tenth}`;
};
const TYPING = ['INPUT', 'TEXTAREA', 'SELECT'];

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
    case 'run.completed': return `run completed ${d.ok ? 'ok' : 'with failures'}: ${clock(d.makespan_s)}${d.recoveries ? ` · ${d.recoveries} recovery decision(s)` : ''}`;
    case 'operation.attempt_failed': return `attempt ${d.attempt} of ${d.op} failed: ${d.error}`;
    case 'operation.delayed': return d.phase === 'start' ? `${d.op} starts ${clock(d.delay_s)} late (${d.reason})` : `${d.op} runs ${clock(d.extra_s)} longer (${d.reason})`;
    case 'instrument.failed': return `${d.instance} DOWN: ${d.reason}${d.until_s != null ? ` (repaired at ${clock(d.until_s)})` : ' (for the rest of the run)'}`;
    case 'instrument.recovered': return `${d.instance} repaired`;
    case 'resource.shortage': return `${d.name || d.resource}: only ${d.available} ${d.unit} (normally ${d.normal})`;
    case 'resource.exhausted': return `${d.resource} ran out (${d.op})`;
    case 'resource.replenished': return `${d.name || d.resource} replenished: ${d.amount}`;
    case 'recovery': return describeRecovery(d);
    default: return e.type.replace('run.', 'run ') + (d.message ? `: ${d.message}` : d.speed !== undefined ? `: ${d.speed ?? 'max'}` : '');
  }
}

function describeRecovery(d) {
  switch (d.action) {
    case 'retry': return `recovery: retry ${d.op} (attempt ${d.attempt}) at ${clock(d.at_s)}`;
    case 'switch': return `recovery: ${d.op} moves from ${d.from} to ${d.to}`;
    case 'wait': return `recovery: ${d.op} waits for ${d.instance} (repaired at ${clock(d.until_s)})`;
    case 'replenish': return `recovery: replenish ${d.resource} at ${clock(d.at_s)}, then retry ${d.op}`;
    case 'abort': return `recovery: abort the run (${d.detail || d.op})`;
    default: return `recovery: ${d.action} ${d.op || ''}`;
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
    this.banner = h('div', { class: 'pb-banner', hidden: true });
    viewport.container.append(this.hud, this.banner);
    this.selection = null; // playback: { kind: operation | event | transfer | instrument, ... }
    this.failureEditor = null; // failures to inject into the next run (labsim.failures)
    this.failuresFor = null;
    this.showFailures = false;
    this.lab = null; // the experiment's lab (instruments a failure can hit)
    this.timeline = new PlaybackTimeline({
      onSeek: (t) => { this.player.pause(); this.player.setTime(t); },
      onSelect: (sel) => this.select(sel),
    });
    this.timeline.onZoom = () => this.render();
    experiments.addEventListener('experiment', () => this.onExperiment());
    editor.addEventListener('lab', () => this.onFrame(true));
    player.addEventListener('frame', () => this.onFrame());
    player.addEventListener('state', () => this.scheduleRender());
    player.addEventListener('transport', () => this.updateTransport());
    player.addEventListener('error', (e) => this.handlers.toast(`Playback: ${e.detail?.message || e.detail}`, 'error'));
    player.addEventListener('reset', () => { this.viewport.clearSim(); this.onFrame(true); });
    player.estimate = (op) => this.operation(op)?.estimated_duration_s || 20;
    window.addEventListener('keydown', (e) => this.onKey(e));
  }

  get playback() { return !!this.player.source; }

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
    // A recording plays back on its own: switching the experiment in the editor does not close it.
    if (this.run && x && this.run.experiment_id !== x.id && !this.playback) this.reset();
    if (x?.lab_id !== this.lab?.id) this.lab = x?.lab_id ? await request('GET', `/api/labs/${x.lab_id}`).catch(() => null) : null;
    await this.refreshRuns();
    this.render();
  }

  // The failure editor for the experiment shown (kept while only its version changes).
  failures() {
    const x = this.experiments.experiment;
    const key = `${x.id}|${this.lab?.id || ''}`;
    if (!this.failureEditor || this.failuresFor !== key) {
      const previous = this.failuresFor?.split('|')[0] === x.id ? this.failureEditor : null;
      let plan = null;
      try { plan = previous?.value() || null; } catch { plan = null; }
      const instruments = (this.lab?.instruments || []).filter((i) => this.editor.definition(i.definition_id)?.category !== 'furniture');
      this.failureEditor = new FailureEditor({ experiment: x, instruments, plan, onChange: () => this.updateFailureButton() });
      this.failuresFor = key;
    }
    this.failureEditor.experiment = x;
    return this.failureEditor;
  }

  updateFailureButton() {
    const button = this.root.querySelector('.sim-failures-btn');
    if (!button || !this.failureEditor) return;
    const n = this.failureEditor.count();
    button.textContent = n ? `⚡ Failures (${n})` : 'Failures…';
    button.classList.toggle('active', n > 0);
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
    this.leavePlayback();
    this.player.reset(null);
  }

  // The run's lab is the one open in the workspace (otherwise the 3D view cannot show it). In
  // playback the 3D view shows the recorded lab instead.
  labShown() {
    if (this.playback) return !!this.viewport.readOnly;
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
    if (this.playback) {
      this.timeline.setCursor(p.t);
      this.updateTransport();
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
    const mode = this.playback ? (p.playing ? `playback ${p.playSpeed}×` : 'playback (paused)')
      : p.live ? (p.follow ? 'live' : 'reviewing live run') : p.playing ? 'playback' : 'review';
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
      this.playback && !this.labShown() && h('div', { class: 'hud-row muted' }, 'This recording has no lab layout to show in 3D.'),
      !this.playback && !this.labShown() && this.run?.lab_id && h('div', { class: 'hud-row' },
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
    let failures = null;
    try {
      failures = this.failureEditor ? this.failureEditor.value() : null;
    } catch (e) {
      return this.handlers.toast(e.message, 'error'); // the user's input, not a fault
    }
    this.reset();
    await this.handlers.guarded(async () => {
      const body = { version: x.version, objective: this.defaultObjective(), speed: this.speed };
      if (failures) body.failures = failures;
      const run = await request('POST', `/api/experiments/${x.id}/runs`, body);
      if (run.injected?.length) this.handlers.toast(`Running with ${run.injected.length} injected failure(s): ${run.injected[0]}${run.injected.length > 1 ? ' …' : ''}`);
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

  // Playback of a recording: reconstructed from the recording alone, read-only.
  async openRecording(recordingId) {
    await this.handlers.guarded(async () => {
      const source = await RecordingSource.open(recordingId);
      this.source?.close();
      this.source = null;
      const meta = source.context.metadata;
      const run = {
        id: meta.session_id, recording_id: meta.recording_id, experiment_id: meta.experiment_id,
        version: meta.experiment_version, lab_id: meta.lab_id, objective: meta.objective, status: meta.status,
        result: source.context.result, fromRecording: true,
      };
      this.selection = null;
      this.timeline.zoom = 1;
      this.timeline.key = null;
      this.pb = null;
      await this.player.openSource(run, source);
      const model = recordedLayout(source.context);
      if (model) this.viewport.showReadOnly(model, { onPick: (id) => id && this.select({ kind: 'instrument', id }) });
      else this.viewport.exitReadOnly();
      this.viewport.setHighlight([]);
      this.renderBanner();
      // Playback needs room for the transport and the timeline (the user's own size is kept if larger).
      const bottom = parseFloat(getComputedStyle(document.body).getPropertyValue('--bottom')) || 0;
      if (bottom < 420 && !document.body.classList.contains('hide-bottom')) {
        document.body.style.setProperty('--bottom', `${Math.min(420, Math.round(window.innerHeight * 0.5))}px`);
        window.dispatchEvent(new Event('resize'));
      }
      this.onFrame(true);
      this.handlers.toast(`Playing back ${source.annotations?.name || meta.recording_id}: ${source.timeline.events} events, ${clock(source.timeline.duration_s)}`);
    });
  }

  leavePlayback() {
    if (!this.player.source && !this.viewport.readOnly) return;
    this.player.pause();
    this.viewport.exitReadOnly();
    this.viewport.setHighlight([]);
    this.banner.hidden = true;
    this.selection = null;
    this.pb = null;
  }

  closePlayback() {
    this.reset();
    this.render();
  }

  renderBanner() {
    const src = this.player.source;
    this.banner.hidden = !src;
    if (!src) return;
    const meta = src.context.metadata;
    const lab = src.context.layout ? `the recorded lab “${src.context.layout.name}”` : 'no lab layout recorded';
    this.banner.title = `Recording ${meta.recording_id}: ${src.annotations?.name || meta.experiment_name}. Shown read-only from ${lab}; nothing here runs or changes anything.`;
    this.banner.replaceChildren(
      h('span', { class: 'pb-tag' }, '▶ PLAYBACK'),
      h('span', { class: 'pb-banner-name' }, src.annotations?.name || meta.experiment_name),
      h('span', { class: 'muted' }, 'read-only'),
      h('button', { class: 'btn', onclick: () => this.closePlayback() }, 'Exit playback'));
  }

  // Selecting something in the timeline, the event list or the 3D view: seek to it, highlight its
  // instruments, show its details.
  select(sel) {
    const p = this.player;
    const tl = p.source?.timeline;
    if (!tl) return;
    this.selection = sel;
    let instruments = [];
    if (sel.kind === 'operation') {
      const o = tl.operations.find((x) => x.id === sel.id);
      if (o?.start_s != null) { p.pause(); p.setTime(o.start_s); }
      instruments = o?.instruments || [];
    } else if (sel.kind === 'event') {
      p.pause();
      p.setTime(sel.t, true, sel.seq);
      const e = p.events.find((x) => x.seq === sel.seq);
      const marker = tl.markers.find((m) => m.seq === sel.seq);
      const op = e?.data.op || marker?.op;
      instruments = [e?.data.instance || marker?.instance || e?.source].filter((i) => i && tl.instruments.some((x) => x.id === i));
      if (!instruments.length && op) instruments = tl.operations.find((x) => x.id === op)?.instruments || [];
    } else if (sel.kind === 'transfer') {
      const tr = tl.transfers[sel.index];
      if (tr) { p.pause(); p.setTime(tr.start_s, true, tr.start_seq); }
      instruments = [tr?.source, tr?.target].filter(Boolean);
    } else if (sel.kind === 'instrument') {
      instruments = [sel.id];
    }
    this.viewport.setHighlight(instruments);
    if (instruments[0] && this.labShown() && sel.kind !== 'instrument') this.viewport.focus(instruments[0]);
    this.render();
  }

  onKey(e) {
    if (!this.playback || TYPING.includes(document.activeElement?.tagName) || e.ctrlKey || e.metaKey || e.altKey) return;
    if (this.root.closest('[hidden]')) return; // the Simulation tab is not shown
    const p = this.player;
    const keys = {
      ' ': () => (p.playing ? p.pause() : p.play()),
      ArrowRight: () => (e.shiftKey ? p.stepOperation(1) : p.stepEvent(1)),
      ArrowLeft: () => (e.shiftKey ? p.stepOperation(-1) : p.stepEvent(-1)),
      Home: () => { p.pause(); p.setTime(0); },
      End: () => { p.pause(); p.setTime(p.end); },
    };
    if (!keys[e.key]) return;
    e.preventDefault();
    keys[e.key]();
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
    if (this.playback) return this.renderPlayback();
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
      h('button', { class: `btn sim-failures-btn ${this.failureEditor?.count() ? 'active' : ''}`, title: 'Inject failures into the run and choose how it recovers (simulation only)',
        onclick: () => { this.showFailures = !this.showFailures; this.render(); } },
        this.failureEditor?.count() ? `⚡ Failures (${this.failureEditor.count()})` : 'Failures…'),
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
        h('button', { class: 'link-btn', onclick: () => this.openRecording(this.run.recording_id) }, 'play back'),
        h('a', { class: 'link-btn', href: recordingsApi.downloadUrl(this.run.recording_id), download: '' }, 'export .labrec'),
        h('button', { class: 'link-btn', onclick: () => this.handlers.onLibrary?.() }, 'library')));

    const instruments = h('div', { class: 'sim-col' },
      h('div', { class: 'section-title' }, 'Instruments'),
      Object.entries(s.instruments).map(([id, i]) => h('div', { class: `sim-inst ${i.state}`, onclick: () => this.labShown() && this.viewport.focus(id) },
        h('span', { class: 'dot' }, '●'), h('span', {}, i.name), h('small', {}, i.state === 'down' ? `DOWN${i.fault ? `: ${i.fault}` : ''}` : i.op || (i.kind === 'virtual' ? 'virtual' : 'idle'), i.commands ? ` · ${i.commands} cmds` : ''))),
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
      [...this.runs].reverse().slice(0, 8).map((r) => h('div', {
        class: `sim-run ${this.run?.id === r.id ? 'current' : ''}`,
        // A what-if scenario ran in a copy of the lab, so it is shown from its recording (read-only).
        onclick: () => (r.scenario_id && r.recording_id && r.status !== 'running' ? this.openRecording(r.recording_id) : this.view(r.id)),
        title: r.scenario_id ? 'What-if scenario: opens its recording in playback' : '',
      },
        h('span', {}, `v${r.version} · ${r.scenario_name ? `scenario “${r.scenario_name}”` : OBJECTIVE_LABELS[r.objective] || r.objective}`,
          r.injected?.length ? h('span', { class: 'badge warn', title: r.injected.join('\n') }, `⚡ ${r.injected.length}`) : ''),
        h('small', {}, `${r.status}${r.result?.makespan_s ? ` · ${clock(r.result.makespan_s)}` : ''}${r.saved_version ? ` · saved v${r.saved_version}` : ''}`))));

    let failurePanel = null;
    if (this.showFailures) {
      const editor = this.failures();
      editor.el.inert = live;
      failurePanel = h('div', { class: 'sim-failures' }, editor.el);
    }
    this.root.replaceChildren(...[controls, failurePanel, status, timeline,
      latest.warnings.length > 0 && h('div', { class: 'notice' }, latest.warnings.join(' · ')),
      finished && this.results(),
      this.run && p.events.length > 0 && this.asRunGantt(s),
      h('div', { class: 'sim-grid' }, instruments, log, history)].filter((n) => n instanceof Node));
  }

  // Playback layout: header, transport (built once per recording so typing and dragging are
  // never interrupted), the interactive timeline, then state, events and details at the cursor.
  renderPlayback() {
    const p = this.player;
    const src = p.source;
    if (!this.pb || !this.root.contains(this.pb.root)) {
      this.pb = {
        root: h('div', { class: 'pb' }),
        header: h('div', { class: 'pb-header' }),
        transport: this.buildTransport(),
        timeline: h('div', { class: 'pb-timeline-host' }),
        grid: h('div', { class: 'sim-grid pb-grid' }),
        results: h('div'),
      };
      this.pb.root.append(this.pb.header, this.pb.transport.el, this.pb.timeline, this.pb.grid, this.pb.results);
      this.root.replaceChildren(this.pb.root);
    }
    const meta = src.context.metadata;
    const tl = src.timeline;
    const final = p.latest;
    this.pb.header.replaceChildren(...[
      h('span', { class: 'pb-tag' }, 'PLAYBACK'),
      h('strong', {}, src.annotations?.name || meta.experiment_name),
      h('span', { class: `sim-badge ${tl.status}`, title: 'How the recorded session ended' }, tl.status),
      h('span', { class: 'muted' }, `${meta.experiment_name} v${meta.experiment_version} · ${OBJECTIVE_LABELS[meta.objective] || meta.objective}${meta.lab_name ? ` · ${meta.lab_name}` : ''}`),
      h('span', {}, `${tl.events} events · ${clock(tl.duration_s)} simulated`),
      tl.planned_s != null && h('span', { class: 'muted' }, `planned ${clock(tl.planned_s)}`),
      final.warnings.length > 0 && h('span', { class: 'text-warning', title: final.warnings.join('\n') }, `${final.warnings.length} warning(s)`),
      (tl.injected || []).length > 0 && h('span', { class: 'badge warn', title: `Injected failures:\n${tl.injected.join('\n')}` }, `⚡ ${tl.injected.length} injected`),
      h('span', { class: 'spacer' }),
      h('span', { class: 'rec-links' }, meta.recording_id,
        h('a', { class: 'link-btn', href: recordingsApi.downloadUrl(meta.recording_id), download: '' }, 'export .labrec'),
        h('button', { class: 'link-btn', onclick: () => this.handlers.onLibrary?.() }, 'library')),
      h('button', { class: 'btn', onclick: () => this.closePlayback() }, 'Exit playback'),
    ].filter((n) => n instanceof Node));
    this.updateTransport();
    const width = (this.root.clientWidth || 900) - 30;
    const timelineEl = this.timeline.update(tl, { experiment: this.experiment(), selection: this.selection, width });
    if (timelineEl.parentNode !== this.pb.timeline) this.pb.timeline.replaceChildren(timelineEl);
    this.timeline.setCursor(p.t);

    const state = p.state();
    const kinds = Object.fromEntries(tl.instruments.map((i) => [i.id, i]));
    const name = (id) => kinds[id]?.name || id || 'off deck';
    const selInst = this.selection?.kind === 'instrument' ? this.selection.id : null;
    const instruments = h('div', { class: 'sim-col' },
      h('div', { class: 'section-title' }, `Instruments at ${fine(p.t)}`),
      Object.entries(state.instruments).map(([id, i]) => h('div', { class: `sim-inst ${i.state} ${selInst === id ? 'selected' : ''}`, onclick: () => this.select({ kind: 'instrument', id }) },
        h('span', { class: 'dot' }, '●'), h('span', {}, i.name), h('small', {}, i.state === 'down' ? `DOWN${i.fault ? `: ${i.fault}` : ''}` : i.op || (i.kind === 'virtual' ? 'virtual' : 'idle'), i.commands ? ` · ${i.commands} cmds` : ''))),
      h('div', { class: 'section-title' }, 'Labware'),
      Object.entries(state.labware).filter(([id]) => this.labwareInfo()[id]?.kind === 'plate').map(([id, where]) =>
        h('div', { class: 'sim-lw' }, h('span', {}, id), h('small', {}, state.moving[id] ? `moving to ${name(state.moving[id].to)}` : name(where)))));

    const seq = state.events;
    const around = p.events.filter((e) => this.showCommands || e.type !== 'instrument.command');
    const at = around.findIndex((e) => e.seq > seq);
    const cut = at < 0 ? around.length : at;
    const shown = around.slice(Math.max(0, cut - 40), cut + 25);
    const log = h('div', { class: 'sim-col wide' },
      h('div', { class: 'section-title' }, `Events around the cursor (event ${seq} of ${tl.last_seq})`,
        h('label', { class: 'toggle' }, h('input', { type: 'checkbox', checked: this.showCommands, onchange: (e) => { this.showCommands = e.target.checked; this.render(); } }), ' firmware commands')),
      h('div', { class: 'sim-log pb-log' }, shown.map((e) =>
        h('div', {
          class: `sim-ev ${e.type.replace('.', '-')} ${e.seq === seq ? 'current' : ''} ${e.seq > seq ? 'future' : ''}`,
          'data-seq': e.seq, onclick: () => this.select({ kind: 'event', seq: e.seq, t: e.t }),
        }, h('span', { class: 'mono' }, fine(e.t)), h('span', { class: 'mono muted' }, `#${e.seq}`), describeEvent(e)))));

    this.pb.grid.replaceChildren(instruments, log, h('div', { class: 'sim-col pb-details' }, this.details(state)));
    this.pb.results.replaceChildren(...[p.t >= p.end - 1e-6 && this.results()].filter((n) => n instanceof Node));
    // Keep the current event in view inside the log (never scroll the panel itself).
    const current = this.pb.grid.querySelector('.sim-ev.current');
    const box = current?.parentElement;
    if (current && box) box.scrollTop = Math.max(0, current.offsetTop - box.clientHeight / 2);
  }

  buildTransport() {
    const p = this.player;
    const button = (label, title, onclick, cls = 'icon-btn') => h('button', { class: cls, title, onclick }, label);
    const t = {};
    t.play = button('▶', 'Play / pause (Space)', () => (p.playing ? p.pause() : p.play()), 'icon-btn play');
    t.slider = h('input', {
      type: 'range', min: 0, max: Math.max(p.end, 1), step: 'any', value: p.t, class: 'pb-slider',
      onpointerdown: () => { this.scrubbing = true; p.pause(); },
      onpointerup: () => { this.scrubbing = false; this.render(); },
      oninput: (e) => p.setTime(Number(e.target.value)),
    });
    t.time = h('span', { class: 'mono pb-time' });
    t.seq = h('span', { class: 'mono muted' });
    t.speed = h('select', { title: 'Playback speed (simulated seconds per second)', onchange: (e) => p.setSpeed(Number(e.target.value)) },
      PLAYBACK.map(([v, label]) => h('option', { value: v, selected: v === p.playSpeed }, label)));
    t.seek = h('input', { type: 'text', class: 'pb-seek mono', placeholder: 'h:mm:ss', title: 'Go to a time: 1:02:03, 62:03, 3723 or 1h2m3s',
      onkeydown: (e) => { if (e.key === 'Enter') go(); } });
    const go = () => {
      const value = parseClock(t.seek.value);
      if (value == null) return this.handlers.toast(`Not a time: “${t.seek.value}” (try 1:02:03)`, 'error');
      p.pause();
      p.setTime(Math.min(value, p.end));
      t.seek.value = '';
      t.seek.blur();
    };
    t.el = h('div', { class: 'pb-transport' },
      button('⏮', 'Jump to the start (Home)', () => { p.pause(); p.setTime(0); }),
      button('⇤', 'Previous operation start or end (Shift+←)', () => p.stepOperation(-1)),
      button('‹', 'Previous event (←)', () => p.stepEvent(-1)),
      t.play,
      button('›', 'Next event (→)', () => p.stepEvent(1)),
      button('⇥', 'Next operation start or end (Shift+→)', () => p.stepOperation(1)),
      button('⏭', 'Jump to the end (End)', () => { p.pause(); p.setTime(p.end); }),
      button('■', 'Stop: back to the start, before the first event', () => p.stop()),
      button('↻', 'Restart: play from the start', () => p.restart()),
      t.speed, t.slider, t.time, t.seq, t.seek, h('button', { class: 'btn', onclick: go }, 'Go'));
    t.slider.addEventListener('pointercancel', () => { this.scrubbing = false; });
    return t;
  }

  updateTransport() {
    const t = this.pb?.transport;
    if (!t) return;
    const p = this.player;
    t.play.textContent = p.playing ? '❚❚' : '▶';
    t.play.title = p.playing ? 'Pause (Space)' : (p.t >= p.end - 1e-6 ? 'Play again from the start (Space)' : 'Play (Space)');
    t.slider.max = String(Math.max(p.end, 1));
    if (!this.scrubbing) t.slider.value = String(p.t);
    t.time.textContent = `${fine(p.t)} / ${clock(p.end)}`;
    t.seq.textContent = `event ${p.covers(p.t, p.cap) ? p.seq : '…'}/${p.lastSeq}`;
    if (Number(t.speed.value) !== p.playSpeed) t.speed.value = String(p.playSpeed);
  }

  // Details of the selection, or of the event at the cursor.
  details(state) {
    const p = this.player;
    const tl = p.source.timeline;
    const names = Object.fromEntries(tl.instruments.map((i) => [i.id, i.name]));
    const name = (id) => names[id] || id || 'off deck';
    const kv = (k, v) => v != null && v !== '' && h('div', { class: 'kv' }, h('span', {}, k), h('span', {}, v));
    const sel = this.selection;
    const title = (text) => h('div', { class: 'section-title' }, text, sel && h('button', { class: 'link-btn', onclick: () => { this.selection = null; this.viewport.setHighlight([]); this.render(); } }, 'clear'));
    const eventDetails = (e) => [
      kv('Event', `#${e.seq} · ${e.type}`), kv('Time', fine(e.t)), kv('Source', names[e.source] || e.source),
      e.data.op && h('div', { class: 'kv' }, h('span', {}, 'Operation'),
        h('button', { class: 'link-btn', title: 'Show this operation', onclick: () => this.select({ kind: 'operation', id: e.data.op }) },
          `${e.data.op} · ${this.operation(e.data.op)?.description || ''}`)),
      h('div', { class: 'pb-describe' }, describeEvent(e)),
      h('pre', { class: 'pb-json' }, JSON.stringify(e.data, null, 1).slice(0, 1500)),
    ];
    if (sel?.kind === 'operation') {
      const o = tl.operations.find((x) => x.id === sel.id);
      const ir = this.operation(sel.id);
      const planned = (p.context?.plan?.operations || []).find((x) => x.operation_id === sel.id);
      if (o) {
        return [title('Operation'),
          kv('Id', o.id), kv('Step', ir?.description || o.description), kv('Type', o.type), kv('Plate', o.group),
          kv('Instruments', o.instruments.map(name).join(', ')),
          kv('Status', `${o.status}${state.operations[o.id] ? ` (at cursor: ${state.operations[o.id].status})` : ''}`),
          kv('Ready', o.ready_s != null ? fine(o.ready_s) : null),
          kv('Ran', o.start_s != null ? `${fine(o.start_s)} – ${o.end_s != null ? fine(o.end_s) : '…'} (${clock((o.end_s ?? tl.duration_s) - o.start_s)})` : 'never started'),
          o.waited_s > 0.5 && kv('Waited', `${clock(o.waited_s)} after it was ready`),
          planned && kv('Planned', `${clock(planned.start_s)} – ${clock(planned.end_s)}`),
          planned?.explanation && h('div', { class: 'hint' }, planned.explanation),
          o.error && h('div', { class: 'text-error' }, o.error),
          h('div', { class: 'button-row tight' },
            o.start_s != null && h('button', { class: 'btn', onclick: () => { p.pause(); p.setTime(o.start_s); } }, 'Go to start'),
            o.end_s != null && h('button', { class: 'btn', onclick: () => { p.pause(); p.setTime(o.end_s); } }, 'Go to end'))];
      }
    }
    if (sel?.kind === 'transfer') {
      const tr = tl.transfers[sel.index];
      if (tr) {
        return [title('Transfer'), kv('Labware', tr.labware), kv('From', name(tr.source)), kv('To', name(tr.target)),
          kv('Operation', tr.op), kv('Moving', `${fine(tr.start_s)} – ${tr.end_s != null ? fine(tr.end_s) : '…'}`)];
      }
    }
    if (sel?.kind === 'instrument') {
      const lane = tl.lanes.find((l) => l.instance === sel.id);
      const now = state.instruments[sel.id];
      return [title('Instrument'), kv('Name', name(sel.id)), kv('Id', sel.id), kv('Kind', tl.instruments.find((i) => i.id === sel.id)?.kind),
        kv('At cursor', now ? `${now.state}${now.op ? ` · ${now.op}` : ''}` : 'not used'),
        lane && kv('Busy', `${clock(lane.busy_s)} over ${lane.intervals.length} operation(s) (${Math.round((lane.busy_s / Math.max(tl.duration_s, 1)) * 100)}%)`),
        lane && h('div', { class: 'pb-oplist' }, lane.intervals.map((i) => h('button', { class: 'link-btn', onclick: () => this.select({ kind: 'operation', id: i.op }) }, `${fine(i.start_s)} ${i.op}`)))];
    }
    if (sel?.kind === 'event') {
      const e = p.events.find((x) => x.seq === sel.seq);
      if (e) return [title('Event'), ...eventDetails(e)];
    }
    const e = p.currentEvent();
    return [h('div', { class: 'section-title' }, 'At the cursor'), ...(e ? eventDetails(e) : [h('div', { class: 'hint' }, 'Before the first event. Step forward (→) or play.')])];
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
      if (e.type === 'operation.attempt_failed' && started[d.op]) {
        for (const iid of started[d.op].instruments) lane(iid).busy.push({ start_s: started[d.op].t, end_s: e.t, operation_id: d.op, status: 'retried' });
        delete started[d.op];
      }
      if (e.type === 'instrument.failed') (lane(d.instance).down ||= []).push({ start_s: e.t, end_s: null, reason: d.reason });
      if (e.type === 'instrument.recovered') { const open = (lane(d.instance).down || []).find((x) => x.end_s == null); if (open) open.end_s = e.t; }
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
    for (const l of lanes.values()) {
      l.utilization = end ? l.busy.reduce((sum, b) => sum + (b.end_s - b.start_s), 0) / end : 0;
      for (const dt of l.down || []) dt.end_s ??= end;
    }
    const groups = [...new Set(x.operations.map((o) => o.group))];
    const plan = {
      lanes: [...lanes.values()].filter((l) => l.busy.length || l.holds.length || l.down?.length).sort((a, b) => a.name.localeCompare(b.name)),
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
    const injected = this.run?.injected?.length ? this.run.injected : s.failures || [];
    const recoveries = result.recoveries || [];
    const byAction = recoveries.reduce((m, r) => ({ ...m, [r.action]: (m[r.action] || 0) + 1 }), {});
    const retried = Object.entries(result.attempts || {});
    const downtime = (result.downtime || []).reduce((sum, d) => sum + ((d.end_s ?? result.makespan_s ?? 0) - d.start_s), 0);
    return h('div', { class: 'sim-results' },
      h('div', { class: s.ok ? 'text-ok' : 'text-error' },
        s.status === 'completed' ? (s.ok ? `Completed: every operation ran${retried.length ? ' (after recovering)' : ''}.` : `Completed with ${failures.length} failure(s), ${skipped} skipped.`) : `Run ${s.status}.`),
      ...failures.map(([op, msg]) => h('div', { class: 'text-error' }, `${op}: ${msg}`)),
      injected.length > 0 && h('div', { class: 'sim-injected' }, h('strong', {}, '⚡ Injected: '), injected.join(' · ')),
      (recoveries.length > 0 || downtime > 0) && h('div', { class: 'hint' },
        recoveries.length ? `Recovery: ${recoveries.length} decision(s) (${Object.entries(byAction).map(([a, n]) => `${a} ${n}`).join(', ')})` : '',
        retried.length ? ` · retried ${retried.map(([op, n]) => `${op} ×${n}`).join(', ')}` : '',
        downtime > 0 ? ` · instruments down ${clock(downtime)} in total` : ''),
      reads.length > 0 ? h('table', { class: 'sim-reads' },
        h('thead', {}, h('tr', {}, h('th', {}, 'Plate'), h('th', {}, 'Read'), h('th', {}, 'Column means (simulated)'))), h('tbody', {}, reads)) : '',
      this.run?.scenario_id ? h('div', { class: 'hint' }, `What-if scenario “${this.run.scenario_name}”: compare it in the What-if tab; its results are not saved into the experiment.`) : '',
      this.run?.injected?.length && !this.run.scenario_id ? h('div', { class: 'hint' }, 'Failures were injected into this run, so its results are not saved into the experiment.') : '',
      this.run?.status === 'completed' && !this.run.saved_version && !this.run.fromRecording && !this.run.scenario_id && !this.run.injected?.length ? h('div', { class: 'button-row tight' },
        h('button', { class: 'btn primary', onclick: () => this.save() }, 'Save results to experiment'),
        h('label', { class: 'toggle', title: 'Replace duration estimates with the simulated durations (edits operations, detaching a template protocol)' },
          h('input', { type: 'checkbox', id: 'sim-use-durations' }), ' use simulated durations for planning')) : '',
      this.run?.saved_version ? h('div', { class: 'hint' }, `Saved as version ${this.run.saved_version}. Results are marked simulated, never as measurements.`) : '');
  }
}
