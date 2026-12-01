"""The simulation engine: executes an experiment, generically from its IR, in simulated time.

The planner's state machine (labsim.planning.Dispatcher) is the live controller: whenever an
operation ends it starts every ready operation whose instruments are free, in the objective's
priority order. Here durations are not estimates: each operation runs in the simulated workcell
(PyLabRobot front ends on labsim simulators, virtual instruments otherwise) and takes as long
as it takes. Everything that happens is reported as events (labsim.engine.events).

`execute` runs in the calling process and patches asyncio.sleep while it runs (virtual time),
so the web app runs it in a child process (labsim.engine.process).
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional

from pylabrobot.io.validation_utils import LOG_LEVEL_IO
from pylabrobot.resources import set_tip_tracking, set_volume_tracking

from labsim.engine.events import SimEvent, wall_now
from labsim.engine.executors import OpContext, current_instance, current_op, execute_operation
from labsim.engine.workcell import Workcell, build_workcell
from labsim.ir.models import Experiment
from labsim.planning import Dispatcher, plan
from labsim.simulation import Simulation
from labsim.twin.models import InstrumentDefinition, LabLayout
from labsim.workflow import build_workflow

# Settle passes of the virtual clock for engine runs: more than the default, because starting
# an operation goes through a few more awaits (task creation, the dispatcher's wait) before its
# first sleep, and time must not move on before every operation started at an instant has
# registered its sleep.
ENGINE_SETTLE_PASSES = 12


class RunStopped(Exception):
  """Raised by a pacer to stop a run."""


@dataclass
class RunResult:
  status: str  # completed | stopped | failed
  ok: bool
  makespan_s: float
  planned_makespan_s: Optional[float]
  objective: str
  allocation: str
  durations: Dict[str, float] = field(default_factory=dict)
  outputs: Dict[str, Dict[str, Any]] = field(default_factory=dict)
  failures: Dict[str, str] = field(default_factory=dict)
  skipped: Dict[str, str] = field(default_factory=dict)
  warnings: List[str] = field(default_factory=list)
  events: int = 0

  def to_dict(self) -> Dict[str, Any]:
    return dict(self.__dict__)


class Emitter:
  """Numbers events and stamps them with simulated and wall time."""

  def __init__(self, sink: Callable[[SimEvent], None], clock: Callable[[], float]) -> None:
    self.sink, self.clock, self.seq = sink, clock, 0

  def __call__(self, type: str, data: Optional[Dict[str, Any]] = None, source: Optional[str] = None,
               t: Optional[float] = None) -> SimEvent:
    self.seq += 1
    event = SimEvent(seq=self.seq, t=round(self.clock() if t is None else t, 6), wall=wall_now(),
                     type=type, source=source, data=data or {})
    self.sink(event)
    return event


class _FirmwareTap(logging.Handler):
  """PyLabRobot logs every STAR firmware command at LOG_LEVEL_IO; report each one as an event
  of the operation that caused it."""

  def __init__(self, emit: Emitter) -> None:
    super().__init__(level=LOG_LEVEL_IO)
    self.emit_event = emit

  def emit(self, record: logging.LogRecord) -> None:
    if record.levelno != LOG_LEVEL_IO:
      return
    op, instance = current_op.get(), current_instance.get()
    if op is None:
      return
    self.emit_event("instrument.command", {"instance": instance, "op": op, "command": record.getMessage()}, source=instance)


def _descendants(op_id: str, children: Mapping[str, List[str]]) -> List[str]:
  out, stack = [], list(children.get(op_id, []))
  while stack:
    o = stack.pop()
    if o not in out:
      out.append(o)
      stack.extend(children.get(o, []))
  return out


async def execute(
  experiment: Experiment,
  layout: Optional[LabLayout],
  definitions: Mapping[str, InstrumentDefinition],
  sink: Callable[[SimEvent], None],
  objective: str = "makespan",
  allocation: Optional[str] = None,
  seed: int = 0,
  make_pacer: Optional[Callable[["Emitter"], Callable[[float, float], None]]] = None,
  speed: Optional[float] = None,
) -> RunResult:
  """Run the experiment. `make_pacer(emitter)` returns the clock's pacer (labsim.engine.process
  uses it for wall-clock speed, pause, step and stop); without one the run goes as fast as
  possible."""
  allocation = allocation or ("pool" if objective == "balance" else "assigned")
  wf = build_workflow(experiment, layout, definitions)
  predicted = plan(experiment, layout, definitions, objective, allocation, workflow=wf)
  d = Dispatcher(experiment, wf, layout, definitions, objective, allocation, live=True)
  d.prepare()
  children: Dict[str, List[str]] = {}
  for n in wf.nodes:
    for dep in n.dependencies:
      children.setdefault(dep, []).append(n.id)
  ops = {op.id: op for op in experiment.operations}
  result = RunResult("completed", True, 0.0, predicted.metrics.makespan_s if predicted.complete else None,
                     objective, allocation)

  set_tip_tracking(True)
  set_volume_tracking(True)
  pl_logger = logging.getLogger("pylabrobot")
  previous_level = pl_logger.level
  with Simulation(seed=seed) as sim:
    sim.clock.settle_passes = ENGINE_SETTLE_PASSES
    running: Dict[asyncio.Task, str] = {}
    emit = Emitter(lambda e: (sink(e), setattr(result, "events", result.events + 1)), sim.now)
    tap = _FirmwareTap(emit)
    pl_logger.addHandler(tap)
    pl_logger.setLevel(LOG_LEVEL_IO)
    try:
      role_instance = {r: d.assigned[r] for r in d.assigned}
      wc: Workcell = build_workcell(sim, experiment, layout, definitions, list(d.instances), role_instance)
      for m in wc.machines.values():
        if m.plr is not None:
          await m.plr.setup()
      emit("run.started", {
        "experiment_id": experiment.id, "version": experiment.version, "objective": objective,
        "allocation": allocation, "speed": speed, "planned_makespan_s": result.planned_makespan_s,
        "instruments": [{"id": iid, "name": m.name, "kind": m.kind} for iid, m in wc.machines.items()],
        "labware": dict(wc.location), "operations": list(wf.order),
      })
      for w in wc.warnings:
        result.warnings.append(w)
        emit("warning", {"message": w})
      if make_pacer is not None:  # after setup: pacing and pausing apply to the experiment itself
        sim.clock.pacer = make_pacer(emit)

      pending = list(wf.order)

      async def run_op(op_id: str, chosen: Dict[str, str]) -> Dict[str, Any]:
        return await execute_operation(OpContext(ops[op_id], experiment, chosen, wc, emit))

      while pending or running:
        now = sim.now()
        started = True
        while started:
          started = False
          for o in d.ready_candidates(pending, now):
            ok, _, chosen = d.feasible(o, now)
            if not ok:
              continue
            d.begin(o, now, chosen)
            pending.remove(o)
            emit("operation.started", {"op": o, "instruments": d.placed[o], "chosen": chosen}, source=o)
            for iid in d.placed[o]:
              emit("instrument.state", {"instance": iid, "state": "busy", "op": o}, source=iid)
            running[asyncio.ensure_future(run_op(o, chosen))] = o
            started = True
            break
        if not running:
          if not pending:
            break
          later = [ops[o].constraints.earliest_start_s or 0.0 for o in pending]
          later = [t for t in later if t > now]
          if later:
            await asyncio.sleep(min(later) - now)
            continue
          for o in pending:
            result.skipped[o] = "blocked: the instruments it needs are held by plates that cannot move on"
            emit("operation.skipped", {"op": o, "reason": result.skipped[o]}, source=o)
          pending.clear()
          break
        done, _ = await asyncio.wait(list(running), return_when=asyncio.FIRST_COMPLETED)
        for task in sorted(done, key=lambda t: d.index[running[t]]):
          o = running.pop(task)
          t = sim.now()
          error = task.exception()
          if isinstance(error, RunStopped):
            raise error
          d.complete(o, t)
          for iid in d.placed[o]:
            if d.instances[iid].busy_with in (o, None) or d.instances[iid].busy_until <= t:
              emit("instrument.state", {"instance": iid, "state": "idle", "op": None}, source=iid)
          result.durations[o] = round(t - d.start[o], 6)
          if error is not None:
            message = f"{type(error).__name__}: {error}"
            result.failures[o] = message
            emit("operation.failed", {"op": o, "error": message}, source=o)
            for skipped in _descendants(o, children):
              if skipped in pending:
                pending.remove(skipped)
                result.skipped[skipped] = f"depends on {o}, which failed"
                emit("operation.skipped", {"op": skipped, "reason": result.skipped[skipped]}, source=skipped)
          else:
            output = task.result() or {}
            result.outputs[o] = {"duration_s": result.durations[o], "instruments": d.placed[o], **output}
            emit("operation.completed", {"op": o, "duration_s": result.durations[o]}, source=o)

      result.makespan_s = max(d.end.values(), default=0.0)
      result.ok = not result.failures and not result.skipped
      emit("run.completed", {"ok": result.ok, "makespan_s": result.makespan_s,
                             "planned_makespan_s": result.planned_makespan_s,
                             "failures": result.failures, "skipped": result.skipped}, t=result.makespan_s)
    except RunStopped:
      for task in list(running):
        task.cancel()
      await asyncio.gather(*running, return_exceptions=True)
      result.status, result.ok = "stopped", False
      result.makespan_s = sim.now()
      emit("run.stopped", {"makespan_s": sim.now()})
    except Exception as e:  # an engine error, not an operation failure
      result.status, result.ok = "failed", False
      result.failures["_engine"] = f"{type(e).__name__}: {e}"
      emit("run.failed", {"error": result.failures["_engine"], "trace": traceback.format_exc(limit=5)})
    finally:
      sim.clock.pacer = None
      pl_logger.removeHandler(tap)
      pl_logger.setLevel(previous_level)
  return result
