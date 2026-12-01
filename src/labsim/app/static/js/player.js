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
      break;
    case 'run.paused': s.status = 'paused'; break;
    case 'run.resumed': s.status = 'running'; break;
    case 'run.speed': s.speed = d.speed; break;
    case 'run.completed': s.status = 'completed'; s.makespan = d.makespan_s; s.ok = d.ok; break;
    case 'run.stopped': s.status = 'stopped'; s.makespan = d.makespan_s; s.ok = false; break;
    case 'run.failed': s.status = 'failed'; s.ok = false; s.warnings.push(d.error); break;
    case 'operation.started': s.operations[d.op] = { status: 'running', start: e.t, instruments: d.instruments }; break;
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

export class SimPlayer extends EventTarget {
  constructor() {
    super();
    this.reset(null);
  }

  reset(run) {
    this.run = run; // RunInfo
    this.context = null; // a recording's context (experiment, layout, ...) when one is open
    this.events = [];
    this.latest = emptyState(); // state after every event received
    this.cache = { index: 0, state: emptyState() }; // state at this.t
    this.t = 0;
    this.live = false;
    this.follow = true; // live: the view follows the live clock
    this.playing = false;
    this.playSpeed = 60;
    this.lastEvent = { t: 0, wall: performance.now() };
    this.liveT = 0;
    this.statusKey = '';
    this.estimate = () => 20; // seconds a move is expected to take, until its end event arrives
    cancelAnimationFrame(this.raf);
    this.raf = null;
    this.dispatchEvent(new Event('reset'));
  }

  push(e) {
    this.events.push(e);
    applyEvent(this.latest, e);
    this.lastEvent = { t: e.t, wall: performance.now() };
    if (this.live && this.follow) this.setTime(Math.max(this.t, e.t), false);
    else if (!this.live) this.setTime(this.t, false);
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
    return this.latest.makespan ?? (this.events.length ? this.events[this.events.length - 1].t : 0);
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

  setTime(t, user = true) {
    if (!Number.isFinite(t)) return;
    if (user && this.live) this.follow = t >= this.liveClock() - 1e-6;
    this.t = Math.max(0, t);
    this.dispatchEvent(new Event('frame'));
    const s = this.state();
    const key = JSON.stringify([s.status, Object.values(s.operations).map((o) => o.status), Object.values(s.instruments).map((i) => i.state)]);
    if (key !== this.statusKey) {
      this.statusKey = key;
      this.dispatchEvent(new Event('state'));
    }
  }

  // State at the view time (incremental forward; rebuilt from the start when going back).
  state() {
    if (this.cache.time !== undefined && !(this.t >= this.cache.time)) this.cache = { index: 0, state: emptyState() };
    const { events } = this;
    let { index, state } = this.cache;
    while (index < events.length && events[index].t <= this.t + 1e-9) {
      applyEvent(state, events[index]);
      index += 1;
    }
    this.cache = { index, state, time: this.t };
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
      const duration = done ? Math.max(done.t - m.start, 1e-6) : this.estimate(m.op);
      const progress = Math.min(done ? 1 : 0.95, Math.max(0, (this.t - m.start) / duration));
      return { labware, from: m.from, to: m.to, op: m.op, progress };
    });
  }

  play(speed) {
    if (speed) this.playSpeed = speed;
    if (this.live) return;
    if (this.t >= this.end - 1e-6) this.setTime(0);
    this.playing = true;
    this.lastTick = performance.now();
    this.loop();
  }

  pause() {
    this.playing = false;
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
        const t = Math.min(this.end, this.t + ((now - this.lastTick) / 1000) * this.playSpeed);
        this.setTime(t, false);
        if (t >= this.end) this.playing = false;
      }
      this.lastTick = now;
      if ((this.live && this.latest.status === 'running') || this.playing) this.raf = requestAnimationFrame(tick);
    };
    this.raf = requestAnimationFrame(tick);
  }
}
