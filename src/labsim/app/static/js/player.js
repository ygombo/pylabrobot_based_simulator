// SimPlayer: a run's events and a clock over them. Everything visual (3D workspace, HUD,
// operation statuses, the as-run Gantt) asks the player for the state at its current time,
// so live runs, finished runs and scrubbing all use the same code. State comes only from
// events (mirror of labsim/engine/events.py apply); nothing is animated on its own.
//
// Events: 'frame' (the view time moved), 'state' (an operation or instrument changed state),
// 'reset' (a different run).

export function emptyState() {
  return {
    status: 'idle', t: 0, speed: null, planned: null, makespan: null, ok: null, experimentId: null, version: null,
    instruments: {}, labware: {}, moving: {}, operations: {}, measurements: [], warnings: [], events: 0,
    recoveries: 0, resources: {}, failures: [],
  };
}

export function applyEvent(s, e) {
  const d = e.data;
  s.t = Math.max(s.t, e.t);
  s.events += 1;
  switch (e.type) {
    case 'run.started':
      s.status = 'running';
      s.experimentId = d.experiment_id;
      s.version = d.version;
      s.speed = d.speed;
      s.planned = d.planned_makespan_s;
      s.instruments = Object.fromEntries(d.instruments.map((i) => [i.id, { name: i.name, kind: i.kind, state: 'idle', op: null, commands: 0 }]));
      s.labware = { ...d.labware };
      s.operations = Object.fromEntries(d.operations.map((o) => [o, { status: 'pending' }]));
      s.failures = d.failures || [];
      break;
    case 'run.paused': s.status = 'paused'; break;
    case 'run.resumed': s.status = 'running'; break;
    case 'run.speed': s.speed = d.speed; break;
    case 'run.completed': s.status = 'completed'; s.makespan = d.makespan_s; s.ok = d.ok; break;
    case 'run.stopped': s.status = 'stopped'; s.makespan = d.makespan_s; s.ok = false; break;
    case 'run.failed': s.status = 'failed'; s.ok = false; s.warnings.push(d.error); break;
    case 'operation.started': {
      const prev = s.operations[d.op] || {};
      s.operations[d.op] = { status: 'running', start: e.t, instruments: d.instruments, attempt: d.attempt || 0, delay: prev.delay || 0 };
      break;
    }
    case 'operation.attempt_failed': Object.assign(s.operations[d.op] ||= {}, { status: 'retrying', end: e.t, error: d.error }); break;
    case 'operation.delayed': {
      const o = (s.operations[d.op] ||= {});
      o.delay = (o.delay || 0) + (d.delay_s || d.extra_s || 0);
      if (d.phase === 'start') o.status = 'delayed';
      break;
    }
    case 'instrument.failed': Object.assign(s.instruments[d.instance] ||= { name: d.instance, commands: 0 }, { state: 'down', op: null, fault: d.reason }); break;
    case 'instrument.recovered': Object.assign(s.instruments[d.instance] ||= { name: d.instance, commands: 0 }, { state: 'idle', fault: null }); break;
    case 'recovery': s.recoveries += 1; break;
    case 'resource.shortage': s.resources[d.resource] = 'short'; break;
    case 'resource.exhausted': s.resources[d.resource] = 'exhausted'; break;
    case 'resource.replenished': s.resources[d.resource] = 'replenished'; break;
    case 'operation.completed': Object.assign(s.operations[d.op] ||= {}, { status: 'done', end: e.t }); break;
    case 'operation.failed': Object.assign(s.operations[d.op] ||= {}, { status: 'failed', end: e.t, error: d.error }); break;
    case 'operation.skipped': Object.assign(s.operations[d.op] ||= {}, { status: 'skipped', error: d.reason }); break;
    case 'instrument.state': Object.assign(s.instruments[d.instance] ||= { name: d.instance, commands: 0 }, { state: d.state, op: d.op }); break;
    case 'instrument.command': (s.instruments[d.instance] ||= { name: d.instance, commands: 0 }).commands += 1; break;
    case 'labware.moving': s.moving[d.labware] = { from: d.from, to: d.to, op: d.op, start: e.t }; break;
    case 'labware.moved': s.labware[d.labware] = d.to; delete s.moving[d.labware]; break;
    case 'measurement': s.measurements.push(d); break;
    case 'warning': s.warnings.push(d.message); break;
    default: break;
  }
  return s;
}

const clone = (s) => JSON.parse(JSON.stringify(s));

// Playback speeds (simulated seconds per wall second).
export const PLAYBACK_SPEEDS = [0.25, 0.5, 1, 2, 5, 10, 100, 1000, 3600];

// The player's position is a time t and, when stepping event by event, the last event applied
// (cap): several events can share one moment. Recordings are played from a source that hands out
// windows (the state at t0 plus the events after it), so a long recording is never loaded whole;
// live and finished runs keep all their events (base = the empty state).
export class SimPlayer extends EventTarget {
  constructor() {
    super();
    this.reset(null);
  }

  reset(run) {
    this.run = run; // RunInfo
    this.context = null; // a recording's context (experiment, layout, ...) when one is open
    this.source = null; // RecordingSource while a recording is played back
    this.events = []; // all events (runs), or the current window's (recordings)
    this.base = { state: emptyState(), seq: 0, t0: -Infinity }; // state the events start from
    this.validTo = Infinity; // the window reconstructs every t < validTo
    this.pending = null; // window request in flight
    this.latest = emptyState(); // state after every event received
    this.cache = { index: 0, state: emptyState(), base: this.base }; // state at this.t
    this.t = 0;
    this.cap = Infinity;
    this.live = false;
    this.follow = true; // live: the view follows the live clock
    this.playing = false;
    this.playSpeed = 10;
    this.lastEvent = { t: 0, wall: performance.now() };
    this.liveT = 0;
    this.statusKey = '';
    this._bounds = null;
    this.estimate = () => 20; // seconds a move is expected to take, until its end event arrives
    cancelAnimationFrame(this.raf);
    this.raf = null;
    this.dispatchEvent(new Event('reset'));
  }

  push(e) {
    this.events.push(e);
    applyEvent(this.latest, e);
    this._bounds = null;
    this.lastEvent = { t: e.t, wall: performance.now() };
    if (this.live && this.follow) this.setTime(Math.max(this.t, e.t), false);
    else if (!this.live) this.setTime(this.t, false, this.cap);
    this.loop();
  }

  load(run, events) {
    this.reset(run);
    for (const e of events) {
      this.events.push(e);
      applyEvent(this.latest, e);
    }
    this.setTime(this.end, true);
  }

  // Play back a recording through its source (see playback.js): windows of events are fetched
  // around the playhead as it moves.
  async openSource(run, source) {
    this.reset(run);
    this.source = source;
    this.context = source.context;
    this.latest = source.latest;
    this.base = { state: emptyState(), seq: 0, t0: Infinity }; // nothing loaded yet
    this.validTo = -Infinity;
    await this.ensure(0, 0);
    this.setTime(0, true, Infinity);
  }

  startLive(run) {
    this.reset(run);
    this.live = true;
    this.loop();
  }

  finishLive(info) {
    this.run = info;
    this.live = false;
    this.follow = true;
    this.setTime(this.end, true);
  }

  get end() {
    if (this.source) return this.source.timeline.duration_s;
    return this.latest.makespan ?? (this.events.length ? this.events[this.events.length - 1].t : 0);
  }

  get lastSeq() {
    return this.source ? this.source.timeline.last_seq : this.latest.events;
  }

  // The last event applied at the position (0: none).
  get seq() {
    return this.state().events;
  }

  // Simulated time now, for a live run: last event time plus wall time elapsed at the run's speed.
  liveClock() {
    const s = this.latest;
    // Paused or as fast as possible: hold where the clock is (never jump back between events).
    if (s.status !== 'running' || !s.speed) return Math.max(this.liveT, this.lastEvent.t);
    const t = this.lastEvent.t + ((performance.now() - this.lastEvent.wall) / 1000) * s.speed;
    this.liveT = Math.max(this.liveT, t);
    return this.liveT;
  }

  // Move the view to time t (cap: stop after this event, for event-by-event stepping).
  setTime(t, user = true, cap = Infinity) {
    if (!Number.isFinite(t)) return;
    if (user && this.live) this.follow = t >= this.liveClock() - 1e-6;
    this.t = Math.max(0, this.source ? Math.min(t, this.end) : t);
    this.cap = cap;
    this.dispatchEvent(new Event('frame'));
    const s = this.state();
    const key = JSON.stringify([s.status, Object.values(s.operations).map((o) => o.status), Object.values(s.instruments).map((i) => i.state)]);
    if (key !== this.statusKey) {
      this.statusKey = key;
      this.dispatchEvent(new Event('state'));
    }
  }

  // Windows (recordings).

  covers(t, cap = Infinity) {
    if (!this.source) return true;
    return t >= this.base.t0 && cap >= this.base.seq && t < this.validTo;
  }

  // Seconds of recording per window: about two minutes of playback at the current speed.
  windowSpan() {
    return Math.max(600, this.playSpeed * 120);
  }

  // Load the window around time t (unless one is already on its way). Resolves when it is in.
  ensure(t, cap = Infinity) {
    if (!this.source) return Promise.resolve();
    if (this.pending) return this.pending;
    const span = this.windowSpan();
    const lead = this.playing ? Math.min(span * 0.05, 30) : span / 2;
    const t0 = t - Math.max(lead, 0.001); // strictly before t: every event at t is in the window
    const source = this.source;
    const request = source.window(t0, t0 + span).then((w) => {
      if (this.pending !== request || this.source !== source) return;
      this.pending = null;
      this.base = { state: w.base, seq: w.baseSeq, t0 };
      this.events = w.events;
      this.validTo = w.validTo ?? Infinity;
      this.cache = { index: 0, state: emptyState(), base: null };
      this.setTime(this.t, false, this.cap);
      if (!this.covers(this.t, this.cap)) return this.ensure(this.t, this.cap); // the playhead moved on
      return undefined;
    }, (err) => {
      if (this.pending === request) this.pending = null;
      this.dispatchEvent(new CustomEvent('error', { detail: err }));
    });
    this.pending = request;
    return request;
  }

  // State at the view time (incremental forward; rebuilt from the base when going back).
  state() {
    if (!this.covers(this.t, this.cap)) {
      this.ensure(this.t, this.cap);
      return this.cache.state; // the last state shown, until the window arrives
    }
    const c = this.cache;
    if (c.base !== this.base || c.time === undefined || !(this.t >= c.time) || this.cap < c.cap) {
      this.cache = { index: 0, state: clone(this.base.state), base: this.base };
    }
    const { events } = this;
    let { index, state } = this.cache;
    while (index < events.length && events[index].t <= this.t + 1e-9 && events[index].seq <= this.cap) {
      applyEvent(state, events[index]);
      index += 1;
    }
    this.cache = { index, state, time: this.t, cap: this.cap, base: this.base };
    return state;
  }

  snapshot() {
    return clone(this.state());
  }

  // Plates in motion at the view time, with progress 0..1.
  moves() {
    const s = this.state();
    return Object.entries(s.moving).map(([labware, m]) => {
      const done = this.events.find((e) => e.type === 'labware.moved' && e.data.op === m.op && e.data.labware === labware);
      const endT = done ? done.t : this.source?.transferEnd(labware, m.start);
      const duration = endT != null ? Math.max(endT - m.start, 1e-6) : this.estimate(m.op);
      const progress = Math.min(endT != null ? 1 : 0.95, Math.max(0, (this.t - m.start) / duration));
      return { labware, from: m.from, to: m.to, op: m.op, progress };
    });
  }

  // Transport.

  play(speed) {
    if (speed) this.playSpeed = speed;
    if (this.live) return;
    if (this.t >= this.end - 1e-6) this.setTime(0);
    this.cap = Infinity;
    this.playing = true;
    this.lastTick = performance.now();
    this.loop();
    this.dispatchEvent(new Event('transport'));
  }

  pause() {
    if (!this.playing) return;
    this.playing = false;
    this.dispatchEvent(new Event('transport'));
  }

  stop() {
    this.pause();
    this.setTime(0, true, 0);
  }

  restart() {
    this.setTime(0, true, Infinity);
    this.play();
  }

  setSpeed(speed) {
    this.playSpeed = speed;
    this.dispatchEvent(new Event('transport'));
  }

  // Times where an operation starts or ends.
  boundaries() {
    if (this.source) return this.source.timeline.boundaries;
    if (!this._bounds) {
      const set = new Set(this.events.filter((e) => /^operation\.(started|completed|failed)$/.test(e.type)).map((e) => e.t));
      this._bounds = [...set].sort((a, b) => a - b);
    }
    return this._bounds;
  }

  // Step to the next (dir 1) or previous (-1) event; returns the event (null at the start).
  async stepEvent(dir) {
    this.pause();
    if (this.source && !this.covers(this.t, this.cap)) await this.ensure(this.t, this.cap);
    const target = this.seq + (dir > 0 ? 1 : -1);
    if (target <= 0) {
      this.setTime(0, true, 0);
      return null;
    }
    if (target > this.lastSeq) return null;
    let e = this.events.find((x) => x.seq === target);
    if (!e && this.source) e = (await this.source.step(target - 1, this.t, 1, 'event')).event;
    if (!e) return null;
    this.setTime(e.t, true, e.seq);
    if (this.source && !this.covers(e.t, e.seq)) await this.ensure(e.t, e.seq);
    return e;
  }

  // Step to the next or previous moment an operation starts or ends.
  stepOperation(dir) {
    this.pause();
    const bounds = this.boundaries();
    const t = dir > 0
      ? (bounds.find((b) => b > this.t + 1e-6) ?? this.end)
      : ([...bounds].reverse().find((b) => b < this.t - 1e-6) ?? 0);
    this.setTime(t, true);
    return t;
  }

  // The event at the position (the last one applied), when it is loaded.
  currentEvent() {
    const seq = this.seq;
    return seq ? this.events.find((e) => e.seq === seq) || null : null;
  }

  loop() {
    if (this.raf) return;
    const tick = () => {
      this.raf = null;
      const now = performance.now();
      if (this.live && this.follow) {
        const t = Math.min(this.liveClock(), Math.max(this.lastEvent.t, this.t) + 3600);
        if (t !== this.t) this.setTime(t, false);
      } else if (this.playing) {
        let t = Math.min(this.end, this.t + ((now - this.lastTick) / 1000) * this.playSpeed);
        if (this.source) {
          // Fetch the next window before this one runs out; wait at its edge if it is late.
          const left = this.validTo - t;
          if (!this.pending && left < (this.validTo - this.base.t0) * 0.35) this.ensure(Math.min(t, this.validTo - 1e-3));
          if (t >= this.validTo) t = this.pending ? Math.max(this.t, this.validTo - 1e-3) : t;
        }
        this.setTime(t, false);
        if (t >= this.end) {
          this.playing = false;
          this.dispatchEvent(new Event('transport'));
        }
      }
      this.lastTick = now;
      if ((this.live && this.latest.status === 'running') || this.playing) this.raf = requestAnimationFrame(tick);
    };
    this.raf = requestAnimationFrame(tick);
  }
}
