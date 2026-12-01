"""Simulation events, and the state they add up to.

Events are the source of truth of a run: the live UI, the stored run record and (later)
recordings and playback all rebuild state with the same `apply`. Event types:

  run.started          experiment, version, objective, instruments, labware locations, operations
  run.paused / run.resumed / run.speed
  run.completed        ok, makespan, failures       run.stopped        run.failed (engine error)
  operation.started    op, instruments              operation.completed   op, duration
  operation.failed     op, error                    operation.skipped     op, reason
  instrument.state     instance, state (busy/idle), op
  instrument.command   instance, op, command (STAR firmware string)
  labware.moving       labware, from, to, op (the move starts; labware.moved when it ends)
  labware.moved        labware, from, to (instance ids or null), op
  measurement          op, labware, mode, wavelength/excitation/emission, values (rows x columns)
  warning              message
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class SimEvent(BaseModel):
  seq: int
  t: float = Field(description="Simulated seconds since the run started")
  wall: str = Field(description="Wall-clock time (UTC, ISO 8601)")
  type: str
  source: Optional[str] = Field(default=None, description="Instrument instance or operation id")
  data: Dict[str, Any] = Field(default_factory=dict)


def wall_now() -> str:
  return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class OperationState(BaseModel):
  status: str = "pending"  # pending | running | done | failed | skipped
  start_s: Optional[float] = None
  end_s: Optional[float] = None
  instruments: List[str] = Field(default_factory=list)
  error: Optional[str] = None


class InstrumentRuntime(BaseModel):
  name: str = ""
  state: str = "idle"  # idle | busy | error
  operation: Optional[str] = None
  commands: int = 0


class SimState(BaseModel):
  """Everything a viewer needs at one moment of a run."""

  status: str = "created"  # created | running | paused | completed | failed | stopped
  t: float = 0.0
  speed: Optional[float] = None  # simulated seconds per wall second; None = as fast as possible
  experiment_id: Optional[str] = None
  version: Optional[int] = None
  objective: Optional[str] = None
  instruments: Dict[str, InstrumentRuntime] = Field(default_factory=dict)
  labware: Dict[str, Optional[str]] = Field(default_factory=dict, description="labware -> instance it is on")
  moving: Dict[str, Dict[str, Any]] = Field(default_factory=dict, description="labware in motion -> from, to, op, start_s")
  operations: Dict[str, OperationState] = Field(default_factory=dict)
  measurements: int = 0
  warnings: List[str] = Field(default_factory=list)
  events: int = 0
  makespan_s: Optional[float] = None
  ok: Optional[bool] = None

  @property
  def progress(self) -> float:
    if not self.operations:
      return 0.0
    finished = sum(1 for o in self.operations.values() if o.status in ("done", "failed", "skipped"))
    return finished / len(self.operations)


def apply(state: SimState, event: SimEvent) -> SimState:
  """Fold one event into the state (in place; returns it)."""
  d = event.data
  state.t = max(state.t, event.t)
  state.events += 1
  kind = event.type
  if kind == "run.started":
    state.status = "running"
    state.experiment_id, state.version, state.objective = d.get("experiment_id"), d.get("version"), d.get("objective")
    state.speed = d.get("speed")
    state.instruments = {i["id"]: InstrumentRuntime(name=i.get("name", i["id"])) for i in d.get("instruments", [])}
    state.labware = dict(d.get("labware", {}))
    state.operations = {o: OperationState() for o in d.get("operations", [])}
  elif kind == "run.paused":
    state.status = "paused"
  elif kind == "run.resumed":
    state.status = "running"
  elif kind == "run.speed":
    state.speed = d.get("speed")
  elif kind in ("run.completed", "run.stopped", "run.failed"):
    state.status = {"run.completed": "completed", "run.stopped": "stopped", "run.failed": "failed"}[kind]
    state.makespan_s = d.get("makespan_s", state.t)
    state.ok = d.get("ok", False) if kind == "run.completed" else False
  elif kind == "operation.started":
    op = state.operations.setdefault(d["op"], OperationState())
    op.status, op.start_s, op.instruments = "running", event.t, list(d.get("instruments", []))
  elif kind == "operation.completed":
    op = state.operations.setdefault(d["op"], OperationState())
    op.status, op.end_s = "done", event.t
  elif kind == "operation.failed":
    op = state.operations.setdefault(d["op"], OperationState())
    op.status, op.end_s, op.error = "failed", event.t, d.get("error")
  elif kind == "operation.skipped":
    op = state.operations.setdefault(d["op"], OperationState())
    op.status, op.error = "skipped", d.get("reason")
  elif kind == "instrument.state":
    inst = state.instruments.setdefault(d["instance"], InstrumentRuntime(name=d["instance"]))
    inst.state, inst.operation = d["state"], d.get("op")
  elif kind == "instrument.command":
    state.instruments.setdefault(d["instance"], InstrumentRuntime(name=d["instance"])).commands += 1
  elif kind == "labware.moving":
    state.moving[d["labware"]] = {"from": d.get("from"), "to": d.get("to"), "op": d.get("op"), "start_s": event.t}
  elif kind == "labware.moved":
    state.labware[d["labware"]] = d.get("to")
    state.moving.pop(d["labware"], None)
  elif kind == "measurement":
    state.measurements += 1
  elif kind == "warning":
    state.warnings.append(d.get("message", ""))
  return state


def replay(events: List[SimEvent], until_t: Optional[float] = None) -> SimState:
  state = SimState()
  for event in events:
    if until_t is not None and event.t > until_t:
      break
    apply(state, event)
  return state
