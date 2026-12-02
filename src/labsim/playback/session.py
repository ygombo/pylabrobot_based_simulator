"""Playback engine: reconstruct a recorded session at any moment, from the recording alone.

A PlaybackSession answers what a player needs, without the experiment store, the lab store, the
simulation engine or any instrument (it never talks to them):

  state_at_time(t) / state_at_seq(seq)   the state after every event up to t (or up to seq),
                                         from the nearest snapshot plus the events after it
  window(t0, t1)                         the state at t0 and the events in (t0, t1], so a
                                         client never needs the whole recording
  step(seq, t, direction, unit)          the next or previous event, or operation start/end
  timeline()                             instrument activity, operations (with waits),
                                         transfers, plate holds and markers, for the timeline view

Sessions over sealed recordings are immutable and can be cached.
"""

from __future__ import annotations

import bisect
import copy
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from labsim.engine.events import SimState, apply
from labsim.recording.format import RecordedEvent, Snapshot
from labsim.recording.reader import RecordingReader


class LaneInterval(BaseModel):
  start_s: float
  end_s: float
  op: str
  status: str  # done | failed | retried (an attempt that failed) | running (cut off by the end of the recording)


class Attempt(BaseModel):
  """An attempt of an operation that failed and was tried again (labsim.failures)."""
  start_s: float
  end_s: float
  error: Optional[str] = None
  instruments: List[str] = Field(default_factory=list)
  start_seq: int
  end_seq: int


class Downtime(BaseModel):
  instance: str
  start_s: float
  end_s: float  # the end of the recording when it was not repaired
  reason: str = ""
  repaired: bool = True


class Lane(BaseModel):
  instance: str
  name: str
  kind: str
  intervals: List[LaneInterval] = Field(default_factory=list)
  busy_s: float = 0.0


class TimelineOperation(BaseModel):
  id: str
  group: Optional[str] = None
  description: str = ""
  type: str = ""
  instruments: List[str] = Field(default_factory=list)
  ready_s: Optional[float] = None
  start_s: Optional[float] = None
  end_s: Optional[float] = None
  waited_s: float = 0.0
  status: str = "pending"  # pending | done | failed | skipped | running
  error: Optional[str] = None
  start_seq: Optional[int] = None
  end_seq: Optional[int] = None
  attempts: List[Attempt] = Field(default_factory=list, description="Failed attempts before the last one")
  delay_s: float = 0.0


class Transfer(BaseModel):
  labware: str
  source: Optional[str]
  target: Optional[str]
  op: Optional[str]
  start_s: float
  end_s: Optional[float]
  start_seq: int
  end_seq: Optional[int]


class Hold(BaseModel):
  labware: str
  instance: str
  start_s: float
  end_s: float


class Marker(BaseModel):
  seq: int
  t: float
  type: str
  severity: str  # error | warning | info
  label: str
  op: Optional[str] = None
  instance: Optional[str] = None


class InstrumentInfo(BaseModel):
  id: str
  name: str
  kind: str = ""


class Measurement(BaseModel):
  seq: int
  t: float
  data: Dict[str, Any]


class Timeline(BaseModel):
  recording_id: str
  duration_s: float
  planned_s: Optional[float] = None
  status: str
  events: int
  last_seq: int
  instruments: List[InstrumentInfo]
  lanes: List[Lane]
  operations: List[TimelineOperation]
  transfers: List[Transfer]
  holds: List[Hold]
  markers: List[Marker]
  measurements: List[Measurement] = Field(description="Every reading with its values (for results)")
  boundaries: List[float] = Field(description="Times where an operation starts or ends, ascending")
  downtime: List[Downtime] = Field(default_factory=list, description="Instruments down (labsim.failures)")
  failures: Optional[Dict[str, Any]] = Field(default=None, description="The failure plan injected, if any")
  injected: List[str] = Field(default_factory=list, description="The injected failures, described")


class PlaybackSession:
  def __init__(self, reader: RecordingReader) -> None:
    self.recording_id = reader.metadata.recording_id
    self.metadata = reader.metadata
    self.config = reader.config
    self.events: List[RecordedEvent] = list(reader.events())
    self.snapshots = reader.snapshots()  # parsed when a seek needs one
    self.experiment: Dict[str, Any] = reader.json("experiment.json") or {}
    self.workflow: Dict[str, Any] = reader.json("workflow.json") or {}
    self.plan: Dict[str, Any] = reader.json("plan.json") or {}
    self._times = [e.simulation_time_ms for e in self.events]
    self._seqs = [e.sequence for e in self.events]
    self._snap_seqs = [h[0] for h in self.snapshots.headers()]
    self._timeline: Optional[Timeline] = None

  @property
  def duration_s(self) -> float:
    if self.metadata.duration_s is not None:
      return float(self.metadata.duration_s)
    return self._times[-1] / 1000 if self._times else 0.0

  # Positions.

  def last_seq_at(self, t_s: float) -> int:
    """The last event that has happened at time t (0 before the first)."""
    i = bisect.bisect_right(self._times, int(round(t_s * 1000))) - 1
    return self._seqs[i] if i >= 0 else 0

  def time_of(self, seq: int) -> float:
    i = bisect.bisect_left(self._seqs, seq)
    return self._times[i] / 1000 if 0 <= i < len(self._seqs) and self._seqs[i] == seq else 0.0

  # States.

  def _fold(self, base: SimState, after_seq: int, upto_seq: int) -> SimState:
    state = copy.deepcopy(base)
    start = bisect.bisect_right(self._seqs, after_seq)
    for e in self.events[start:]:
      if e.sequence > upto_seq:
        break
      apply(state, e.to_sim())
    return state

  def state_at_seq(self, seq: int) -> SimState:
    i = bisect.bisect_right(self._snap_seqs, seq) - 1
    if i >= 0:
      return self._fold(self.snapshots[i].state, self.snapshots[i].sequence, seq)
    return self._fold(SimState(), 0, seq)

  def state_at_time(self, t_s: float) -> SimState:
    return self.state_at_seq(self.last_seq_at(t_s))

  # Windows of events for players.

  def window(self, t0: float, t1: float, max_events: int = 5000) -> Dict[str, Any]:
    """The state at t0 (every event at or before t0) and the events after it up to t1.

    A dense window is cut after max_events, never between events that share a time. The window
    reconstructs every moment in [t0, valid_to): valid_to is the time of the first event it does
    not hold (None when it holds the end of the recording). t0 may be negative (before
    everything, an empty base state)."""
    base_seq = self.last_seq_at(t0)
    first = bisect.bisect_right(self._seqs, base_seq)
    end = bisect.bisect_right(self._times, int(round(t1 * 1000)))
    if end - first > max_events:
      end = first + max_events
      while end < len(self._times) and self._times[end] == self._times[end - 1]:
        end += 1
    events = self.events[first:end]
    return {
      "recording_id": self.recording_id,
      "t0": t0,
      "t1": t1,
      "valid_to": self._times[end] / 1000 if end < len(self._times) else None,
      "base_seq": base_seq,
      "base_state": self.state_at_seq(base_seq).model_dump(mode="json"),
      "events": [e.to_sim().model_dump(mode="json") for e in events],
    }

  # Stepping.

  def step(self, seq: int, t_s: float, direction: int, unit: str = "event") -> Dict[str, Any]:
    """The position after stepping from (seq, t): to the next or previous event (unit "event";
    sequences are contiguous, so that is seq ± 1), or to the next or previous time an operation
    starts or ends (unit "operation"). seq is the last event applied (0: none)."""
    last = self._seqs[-1] if self._seqs else 0
    if unit == "event":
      target = max(0, min(last, seq + (1 if direction > 0 else -1)))
      if target == 0:
        return {"seq": 0, "t": 0.0, "event": None}
      e = self.events[bisect.bisect_left(self._seqs, target)]
      return {"seq": e.sequence, "t": e.simulation_time_ms / 1000, "event": e.to_sim().model_dump(mode="json")}
    if unit != "operation":
      raise ValueError(f"unknown step unit {unit!r} (event or operation)")
    bounds = self.timeline().boundaries
    if direction > 0:
      later = [b for b in bounds if b > t_s + 1e-6]
      t = later[0] if later else self.duration_s
    else:
      earlier = [b for b in bounds if b < t_s - 1e-6]
      t = earlier[-1] if earlier else 0.0
    return {"seq": self.last_seq_at(t), "t": t, "event": None}

  # Timeline.

  def timeline(self) -> Timeline:
    if self._timeline is None:
      self._timeline = self._build_timeline()
    return self._timeline

  def _build_timeline(self) -> Timeline:
    ops_ir = {o["id"]: o for o in self.experiment.get("operations", [])}
    deps = {n["id"]: n.get("dependencies", []) for n in self.workflow.get("nodes", [])} or \
      {o["id"]: o.get("dependencies", []) for o in ops_ir.values()}
    names: Dict[str, Dict[str, str]] = {}
    operations: Dict[str, TimelineOperation] = {}
    lanes: Dict[str, Lane] = {}
    transfers: List[Transfer] = []
    open_moves: Dict[str, Transfer] = {}
    hold_start: Dict[str, tuple] = {}
    holds: List[Hold] = []
    markers: List[Marker] = []
    measurements: List[Measurement] = []
    planned: Optional[float] = (self.plan.get("metrics") or {}).get("makespan_s")
    duration = self.duration_s
    down: Dict[str, Downtime] = {}
    downtime: List[Downtime] = []
    injected: List[str] = []

    def op(op_id: str) -> TimelineOperation:
      if op_id not in operations:
        ir = ops_ir.get(op_id, {})
        operations[op_id] = TimelineOperation(id=op_id, group=ir.get("group"), description=ir.get("description", ""),
                                              type=ir.get("type", ""))
      return operations[op_id]

    for e in self.events:
      t, d, kind = e.simulation_time_ms / 1000, e.payload, e.event_type
      if kind == "run.started":
        for inst in d.get("instruments", []):
          names[inst["id"]] = inst
        planned = d.get("planned_makespan_s", planned)
        for o in d.get("operations", []):
          op(o)
        for lw, where in d.get("labware", {}).items():
          if where:
            hold_start[lw] = (where, 0.0)
        injected = list(d.get("failures", []))
      elif kind == "operation.started":
        o = op(d["op"])
        o.start_s, o.status, o.instruments, o.start_seq = t, "running", list(d.get("instruments", [])), e.sequence
        o.end_s, o.end_seq, o.error = None, None, None
      elif kind == "operation.attempt_failed":
        o = op(d["op"])
        if o.start_s is not None and o.start_seq is not None:
          o.attempts.append(Attempt(start_s=o.start_s, end_s=t, error=d.get("error"), instruments=o.instruments,
                                    start_seq=o.start_seq, end_seq=e.sequence))
        o.start_s, o.start_seq, o.status, o.error = None, None, "pending", d.get("error")
        markers.append(Marker(seq=e.sequence, t=t, type=kind, severity="warning",
                              label=f"{d['op']} attempt {d.get('attempt', 1)} failed", op=d["op"]))
      elif kind == "operation.delayed":
        o = op(d["op"])
        late = d.get("delay_s") or d.get("extra_s") or 0.0
        o.delay_s += late
        what = "starts" if d.get("phase") == "start" else "runs"
        markers.append(Marker(seq=e.sequence, t=t, type=kind, severity="warning",
                              label=f"{d['op']} {what} {round(late)} s late", op=d["op"]))
      elif kind == "instrument.failed":
        iid = d["instance"]
        down[iid] = Downtime(instance=iid, start_s=t, end_s=duration, reason=d.get("reason", ""), repaired=False)
        downtime.append(down[iid])
        name = names.get(iid, {}).get("name", iid)
        markers.append(Marker(seq=e.sequence, t=t, type=kind, severity="error", label=f"{name} down", instance=iid))
      elif kind == "instrument.recovered":
        iid = d["instance"]
        if iid in down:
          down[iid].end_s, down[iid].repaired = t, True
          down.pop(iid)
        name = names.get(iid, {}).get("name", iid)
        markers.append(Marker(seq=e.sequence, t=t, type=kind, severity="info", label=f"{name} repaired", instance=iid))
      elif kind in ("resource.shortage", "resource.exhausted", "resource.replenished"):
        label = {"resource.shortage": f"{d.get('name', d['resource'])}: only {d.get('available')} {d.get('unit', '')}",
                 "resource.exhausted": f"{d['resource']} ran out",
                 "resource.replenished": f"{d.get('name', d['resource'])} replenished"}[kind]
        severity = {"resource.shortage": "warning", "resource.exhausted": "error", "resource.replenished": "info"}[kind]
        markers.append(Marker(seq=e.sequence, t=t, type=kind, severity=severity, label=label.strip(), op=d.get("op")))
      elif kind == "recovery":
        action = d.get("action", "")
        label = {"retry": f"retry {d.get('op')}", "switch": f"{d.get('op')}: {d.get('from')} → {d.get('to')}",
                 "wait": f"{d.get('op')} waits for {d.get('instance')}", "replenish": f"replenish {d.get('resource')}",
                 "abort": "run aborted"}.get(action, action)
        markers.append(Marker(seq=e.sequence, t=t, type=kind, severity="error" if action == "abort" else "info",
                              label=label, op=d.get("op")))
      elif kind in ("operation.completed", "operation.failed"):
        o = op(d["op"])
        o.end_s, o.end_seq = t, e.sequence
        o.status = "done" if kind == "operation.completed" else "failed"
        if kind == "operation.failed":
          o.error = d.get("error")
          markers.append(Marker(seq=e.sequence, t=t, type=kind, severity="error", label=f"{d['op']} failed", op=d["op"]))
      elif kind == "operation.skipped":
        o = op(d["op"])
        o.status, o.error = "skipped", d.get("reason")
        markers.append(Marker(seq=e.sequence, t=t, type=kind, severity="warning", label=f"{d['op']} skipped", op=d["op"]))
      elif kind == "labware.moving":
        move = Transfer(labware=d["labware"], source=d.get("from"), target=d.get("to"), op=d.get("op"),
                        start_s=t, end_s=None, start_seq=e.sequence, end_seq=None)
        open_moves[d["labware"]] = move
        transfers.append(move)
      elif kind == "labware.moved":
        move = open_moves.pop(d["labware"], None)
        if move is not None:
          move.end_s, move.end_seq = t, e.sequence
        previous = hold_start.pop(d["labware"], None)
        if previous is not None:
          holds.append(Hold(labware=d["labware"], instance=previous[0], start_s=previous[1], end_s=t))
        if d.get("to"):
          hold_start[d["labware"]] = (d["to"], t)
      elif kind == "measurement":
        measurements.append(Measurement(seq=e.sequence, t=t, data=d))
        markers.append(Marker(seq=e.sequence, t=t, type=kind, severity="info", label=f"read {d.get('labware')}",
                              op=d.get("op"), instance=e.source_id))
      elif kind == "warning":
        markers.append(Marker(seq=e.sequence, t=t, type=kind, severity="warning", label=d.get("message", "")[:80]))
      elif kind in ("run.paused", "run.resumed", "run.stopped", "run.failed", "run.completed"):
        severity = "error" if kind == "run.failed" else "info"
        label = d.get("error") if kind == "run.failed" and d.get("error") else kind.replace("run.", "run ")
        markers.append(Marker(seq=e.sequence, t=t, type=kind, severity=severity, label=label))

    for o in operations.values():
      if o.status == "running":  # the recording ends while it runs
        o.end_s = duration
      for a in o.attempts:
        for iid in a.instruments:
          lane = lanes.get(iid)
          if lane is None:
            info = names.get(iid, {})
            lane = lanes[iid] = Lane(instance=iid, name=info.get("name", iid), kind=info.get("kind", ""))
          lane.intervals.append(LaneInterval(start_s=a.start_s, end_s=a.end_s, op=o.id, status="retried"))
          lane.busy_s += a.end_s - a.start_s
      if o.start_s is not None:
        first = o.attempts[0].start_s if o.attempts else o.start_s
        ready = max([0.0] + [operations[d].end_s or 0.0 for d in deps.get(o.id, []) if d in operations])
        o.ready_s = min(ready, first)
        o.waited_s = round(first - o.ready_s, 6)
        for iid in o.instruments:
          lane = lanes.get(iid)
          if lane is None:
            info = names.get(iid, {})
            lane = lanes[iid] = Lane(instance=iid, name=info.get("name", iid), kind=info.get("kind", ""))
          end = o.end_s if o.end_s is not None else duration
          lane.intervals.append(LaneInterval(start_s=o.start_s, end_s=end, op=o.id,
                                             status=o.status if o.status != "running" else "running"))
          lane.busy_s += end - o.start_s
    for d in downtime:  # an instrument that went down has a lane even if it did no work
      if d.instance not in lanes:
        info = names.get(d.instance, {})
        lanes[d.instance] = Lane(instance=d.instance, name=info.get("name", d.instance), kind=info.get("kind", ""))
    for lw, (where, start) in hold_start.items():
      holds.append(Hold(labware=lw, instance=where, start_s=start, end_s=duration))
    for lane in lanes.values():
      lane.intervals.sort(key=lambda i: i.start_s)
    bounds = sorted({b for o in operations.values() for b in (o.start_s, o.end_s) if b is not None}
                    | {b for o in operations.values() for a in o.attempts for b in (a.start_s, a.end_s)})
    ordered = sorted(operations.values(), key=lambda o: (o.start_s is None, o.start_s or 0.0, o.id))
    return Timeline(
      recording_id=self.recording_id, duration_s=duration,
      planned_s=planned, status=self.metadata.status, events=len(self.events),
      last_seq=self._seqs[-1] if self._seqs else 0,
      instruments=[InstrumentInfo(id=i, name=v.get("name", i), kind=v.get("kind", "")) for i, v in names.items()],
      lanes=sorted(lanes.values(), key=lambda l: l.name), operations=ordered,
      transfers=transfers, holds=holds, markers=markers, measurements=measurements, boundaries=bounds,
      downtime=downtime, failures=(self.config.failures if self.config else None), injected=injected,
    )
