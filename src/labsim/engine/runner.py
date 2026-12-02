"""The simulation engine: executes an experiment, generically from its IR, in simulated time.

The planner's state machine (labsim.planning.Dispatcher) is the live controller: whenever an
operation ends it starts every ready operation whose instruments are free, in the objective's
priority order. Here durations are not estimates: each operation runs in the simulated workcell
(PyLabRobot front ends on labsim simulators, virtual instruments otherwise) and takes as long
as it takes. Everything that happens is reported as events (labsim.engine.events).

Failures (labsim.failures) are injected here when the run has a failure plan: instruments go
down and come back, attempts fail, operations start late or overrun, liquids and tips run short.
The recovery policy decides what follows, and every failure and every recovery decision is an
event. Without a failure plan nothing of this happens: the run is the same, event for event.

`execute` runs in the calling process and patches asyncio.sleep while it runs (virtual time),
so the web app runs it in a child process (labsim.engine.process).
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from pylabrobot.io.validation_utils import LOG_LEVEL_IO
from pylabrobot.resources import set_tip_tracking, set_volume_tracking

from labsim.engine.events import SimEvent, wall_now
from labsim.engine.executors import OpContext, current_instance, current_op, execute_operation, fault
from labsim.engine.workcell import Workcell, build_workcell
from labsim.failures import (
  EXHAUSTION_ERRORS,
  FailurePlan,
  Injector,
  Interrupted,
  ResourceExhausted,
  SimulatedFailure,
  Unavailable,
  describe_plan,
  describe_recovery,
)
from labsim.ir.labware import parse_wells
from labsim.ir.models import LIQUID_KINDS, DispenseParams, Experiment, ResourceKind
from labsim.planning import Dispatcher, Plan, plan
from labsim.simulation import Simulation
from labsim.twin.models import InstrumentDefinition, LabLayout
from labsim.workflow import build_workflow

# Settle passes of the virtual clock for engine runs: more than the default, because starting
# an operation goes through a few more awaits (task creation, the dispatcher's wait) before its
# first sleep, and time must not move on before every operation started at an instant has
# registered its sleep.
ENGINE_SETTLE_PASSES = 12
EPS = 1e-6
INF = float("inf")
MAX_REPLENISH = 3  # per operation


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
  attempts: Dict[str, int] = field(default_factory=dict)  # operations that needed more than one attempt
  recoveries: List[Dict[str, Any]] = field(default_factory=list)  # every recovery decision
  downtime: List[Dict[str, Any]] = field(default_factory=list)  # instance, start_s, end_s (None: until the end), reason
  injected: List[str] = field(default_factory=list)  # the failure plan, described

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
  failures: Optional[FailurePlan] = None,
  predicted: Optional[Plan] = None,
) -> RunResult:
  """Run the experiment. `make_pacer(emitter)` returns the clock's pacer (labsim.engine.process
  uses it for wall-clock speed, pause, step and stop); without one the run goes as fast as
  possible. `failures` injects a failure plan (labsim.failures). `predicted` is the run's plan
  when the caller already has it (it is only reported, never followed)."""
  allocation = allocation or ("pool" if objective == "balance" else "assigned")
  inj = Injector(failures, seed, experiment)
  recovery = inj.recovery
  wf = build_workflow(experiment, layout, definitions)
  if predicted is None:
    predicted = plan(experiment, layout, definitions, objective, allocation, workflow=wf)
  d = Dispatcher(experiment, wf, layout, definitions, objective, allocation, live=True)
  if recovery.switch_instrument:
    d.enable_failover(layout, definitions)
  d.prepare()
  children: Dict[str, List[str]] = {}
  for n in wf.nodes:
    for dep in n.dependencies:
      children.setdefault(dep, []).append(n.id)
  ops = {op.id: op for op in experiment.operations}
  order = {o: i for i, o in enumerate(wf.order)}
  resources = {r.id: r for r in experiment.resources}
  result = RunResult("completed", True, 0.0, predicted.metrics.makespan_s if predicted.complete else None,
                     objective, allocation)
  names = {i.id: i.name for i in (layout.instruments if layout else [])}
  if inj.active:
    result.injected = describe_plan(inj.plan, {**names, **{r.id: r.name for r in experiment.resources}})

  # Liquids in wells that run short start with less (PyLabRobot's volume tracking then fails the
  # step that needs more); bottles are counted here.
  in_wells = {rid for rid in inj.shortages if resources[rid].kind in LIQUID_KINDS and resources[rid].container is not None}
  bottles: Dict[str, float] = {rid: f.available for rid, f in inj.shortages.items()
                               if resources[rid].kind in LIQUID_KINDS and resources[rid].container is None}
  run_experiment = experiment
  if in_wells:
    run_experiment = experiment.model_copy(deep=True)
    for r in run_experiment.resources:
      if r.id in in_wells:
        r.volume_ul_per_well = inj.shortages[r.id].available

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
      wc: Workcell = build_workcell(sim, run_experiment, layout, definitions, list(d.instances), role_instance)
      for m in wc.machines.values():
        if m.plr is not None:
          await m.plr.setup()
      started_data = {
        "experiment_id": experiment.id, "version": experiment.version, "objective": objective,
        "allocation": allocation, "speed": speed, "planned_makespan_s": result.planned_makespan_s,
        "instruments": [{"id": iid, "name": m.name, "kind": m.kind} for iid, m in wc.machines.items()],
        "labware": dict(wc.location), "operations": list(wf.order),
      }
      if result.injected:
        started_data["failures"] = result.injected
        started_data["recovery"] = describe_recovery(recovery)
      emit("run.started", started_data)
      for w in wc.warnings:
        result.warnings.append(w)
        emit("warning", {"message": w})
      for rid, f in inj.shortages.items():
        r = resources[rid]
        if r.kind == ResourceKind.TIP_RACK:
          rack = wc.labware[rid]
          rack.set_tip_state([i < int(f.available) for i in range(rack.num_items)])
          normal, unit = rack.num_items, "tips"
        elif rid in in_wells:
          normal, unit = r.volume_ul_per_well, "uL per well"
        else:
          normal, unit = r.total_volume_ul, "uL"
        emit("resource.shortage", {"resource": rid, "name": r.name, "available": f.available, "normal": normal,
                                   "unit": unit, "reason": f.reason}, source=rid)
      if make_pacer is not None:  # after setup: pacing and pausing apply to the experiment itself
        sim.clock.pacer = make_pacer(emit)

      pending = list(wf.order)
      attempts: Dict[str, int] = {}
      held: Dict[str, float] = {}  # operation -> not before (a retry, a late start, a replenishment)
      failing: Dict[asyncio.Task, Tuple[float, str]] = {}  # attempts that fail part way: (when, error)
      interrupted: Dict[asyncio.Task, Exception] = {}
      replenishments: Dict[str, int] = {}
      refills: List[Tuple[float, str, str]] = []  # (when, resource, operation waiting for it)
      waiting_notice: set = set()
      timed: List[Tuple[float, int, str, Any]] = []  # (when, 0 up / 1 down, kind, downtime)
      for dt in inj.downtimes:
        timed.append((dt.start_s, 1, "down", dt))
        if dt.end_s is not None:
          timed.append((dt.end_s, 0, "up", dt))
      timed.sort(key=lambda x: (x[0], x[1], x[3].instance))
      open_downtime: Dict[str, Dict[str, Any]] = {}
      aborted = False

      def decide(action: str, op: Optional[str], **detail: Any) -> None:
        entry = {"t": round(sim.now(), 6), "action": action, "op": op, **detail}
        result.recoveries.append(entry)
        emit("recovery", {k: v for k, v in entry.items() if k != "t"}, source=op)

      def put_back(o: str, not_before: float) -> None:
        pending.append(o)
        pending.sort(key=order.get)
        held[o] = not_before

      async def run_op(op_id: str, chosen: Dict[str, str], attempt: int, fails: Optional[Tuple[float, str]]) -> Dict[str, Any]:
        op = ops[op_id]
        if fails is not None and fails[0] <= 0:
          raise SimulatedFailure(fails[1])
        if op.type.value == "dispense" and bottles:
          p = op.typed_parameters()
          assert isinstance(p, DispenseParams)
          if p.liquid in bottles:
            need = p.volume_ul * len(parse_wells(p.destination.wells))
            if bottles[p.liquid] + EPS < need:
              raise ResourceExhausted(p.liquid, f"{resources[p.liquid].name} ran out: {need:g} uL needed, "
                                                f"{bottles[p.liquid]:g} uL left")
            bottles[p.liquid] -= need
        output = await execute_operation(OpContext(op, experiment, chosen, wc, emit, attempt=attempt))
        extra = inj.overrun(op_id) if fails is None else None
        if extra is not None:
          emit("operation.delayed", {"op": op_id, "phase": "run", "extra_s": extra[0], "reason": extra[1]}, source=op_id)
          await asyncio.sleep(extra[0])
        return output

      def exhausted_resource(o: str, error: BaseException) -> Optional[str]:
        if isinstance(error, ResourceExhausted):
          return error.resource
        kind = type(error).__name__
        if kind not in EXHAUSTION_ERRORS:
          return None
        p = ops[o].typed_parameters()
        if kind == "NoTipError":
          tips = getattr(p, "tips", None)
          return tips.labware if tips is not None else None
        ref = getattr(p, "source", None) or getattr(p, "wells", None)
        if ref is None:
          return None
        wells = set(parse_wells(ref.wells))
        for r in experiment.resources:
          if r.kind in LIQUID_KINDS and r.container is not None and r.container.labware == ref.labware \
              and wells & set(parse_wells(r.container.wells)):
            return r.id
        return ref.labware

      def replenish(rid: str) -> None:
        r = resources.get(rid)
        if r is None:
          return
        if r.kind == ResourceKind.TIP_RACK and rid in wc.labware:
          wc.labware[rid].fill()
          amount = "a full rack"
        elif r.kind in LIQUID_KINDS and r.container is not None:
          holder = wc.labware.get(r.container.labware)
          for w in parse_wells(r.container.wells) if holder is not None else []:
            well = holder.get_well(w)
            missing = (r.volume_ul_per_well or 0.0) - sim.world.contents(well).volume
            if missing > EPS:
              sim.world.fill(well, missing, **r.composition)
          amount = f"{r.volume_ul_per_well:g} uL per well"
        else:
          bottles[rid] = r.total_volume_ul if r.total_volume_ul is not None else INF
          amount = f"{r.total_volume_ul:g} uL" if r.total_volume_ul is not None else "refilled"
        emit("resource.replenished", {"resource": rid, "name": r.name, "amount": amount}, source=rid)

      def go_idle(o: str, t: float) -> None:
        for iid in d.placed[o]:
          if iid in d.down:
            continue
          if d.instances[iid].busy_with in (o, None) or d.instances[iid].busy_until <= t:
            emit("instrument.state", {"instance": iid, "state": "idle", "op": None}, source=iid)

      def skip_descendants(o: str) -> None:
        for skipped in _descendants(o, children):
          if skipped in pending:
            pending.remove(skipped)
            held.pop(skipped, None)
            result.skipped[skipped] = f"depends on {o}, which failed"
            emit("operation.skipped", {"op": skipped, "reason": result.skipped[skipped]}, source=skipped)

      def give_up(o: str, message: str) -> None:
        nonlocal aborted
        result.failures[o] = message
        data = {"op": o, "error": message}
        if attempts.get(o, 1) > 1:
          data["attempt"] = attempts[o]
        emit("operation.failed", data, source=o)
        skip_descendants(o)
        if recovery.on_failure == "abort" and inj.active and not aborted:
          aborted = True
          decide("abort", o, detail=f"{o} failed: no more operations start")
          for skipped in list(pending):
            pending.remove(skipped)
            result.skipped[skipped] = f"the run was aborted after {o} failed"
            emit("operation.skipped", {"op": skipped, "reason": result.skipped[skipped]}, source=skipped)

      def on_time(now: float) -> None:
        """Instrument failures and repairs, attempts failing part way, replenishments."""
        while timed and timed[0][0] <= now + EPS:
          _, _, kind, dt = timed.pop(0)
          name = names.get(dt.instance, dt.instance)
          if kind == "down":
            d.down[dt.instance] = dt.end_s if dt.end_s is not None else INF
            machine = wc.machines.get(dt.instance)
            if machine is not None:
              fault(machine)
            record = {"instance": dt.instance, "start_s": round(now, 6), "end_s": None, "reason": dt.reason}
            open_downtime[dt.instance] = record
            result.downtime.append(record)
            emit("instrument.failed", {"instance": dt.instance, "reason": dt.reason, "until_s": dt.end_s}, source=dt.instance)
            for task, o in running.items():
              if dt.instance in d.placed[o] and task not in interrupted:
                interrupted[task] = Interrupted(f"{name} went down ({dt.reason})")
                task.cancel()
          else:
            d.down.pop(dt.instance, None)
            if dt.instance in open_downtime:
              open_downtime.pop(dt.instance)["end_s"] = round(now, 6)
            emit("instrument.recovered", {"instance": dt.instance}, source=dt.instance)
        for task, (when, error) in list(failing.items()):
          if when <= now + EPS and not task.done() and task not in interrupted:
            interrupted[task] = SimulatedFailure(error)
            task.cancel()
        for item in [r for r in refills if r[0] <= now + EPS]:
          refills.remove(item)
          replenish(item[1])
          if item[2] in held:
            held[item[2]] = now

      def next_time(now: float) -> Optional[float]:
        times = [t for t in held.values() if t > now + EPS and t < INF]
        times += [ops[o].constraints.earliest_start_s for o in pending if (ops[o].constraints.earliest_start_s or 0.0) > now + EPS]
        times += [w for w, _ in failing.values() if w > now + EPS]
        times += [w for w, _, _ in refills]
        if pending or running:
          times += [w for w, _, _, _ in timed]
        return min(times) if times else None

      def handle_failure(o: str, error: BaseException, t: float) -> None:
        message = f"{type(error).__name__}: {error}"
        rid = exhausted_resource(o, error)
        failed_attempts = attempts[o]
        if rid is not None and recovery.replenish_after_s is not None and replenishments.get(o, 0) < MAX_REPLENISH:
          replenishments[o] = replenishments.get(o, 0) + 1
          d.abort(o, t)
          go_idle(o, t)
          emit("operation.attempt_failed", {"op": o, "attempt": failed_attempts, "error": message}, source=o)
          emit("resource.exhausted", {"resource": rid, "op": o, "error": message}, source=rid)
          when = t + recovery.replenish_after_s
          decide("replenish", o, resource=rid, at_s=round(when, 6))
          refills.append((when, rid, o))
          put_back(o, INF)
          return
        retryable = not isinstance(error, Unavailable) and rid is None  # nothing comes back without a replenishment
        if retryable and inj.plan.recovers() and failed_attempts <= recovery.retries:
          d.abort(o, t)
          go_idle(o, t)
          emit("operation.attempt_failed", {"op": o, "attempt": failed_attempts, "error": message}, source=o)
          if rid is not None:
            emit("resource.exhausted", {"resource": rid, "op": o, "error": message}, source=rid)
          when = t + recovery.retry_delay_s
          decide("retry", o, attempt=failed_attempts + 1, at_s=round(when, 6))
          put_back(o, when)
          return
        d.complete(o, t)
        go_idle(o, t)
        result.durations[o] = round(t - d.start[o], 6)
        if failed_attempts > 1:
          result.attempts[o] = failed_attempts
        if rid is not None:
          emit("resource.exhausted", {"resource": rid, "op": o, "error": message}, source=rid)
        give_up(o, message)

      while pending or running:
        now = sim.now()
        on_time(now)
        started = True
        # Starting an operation never frees an instrument, so one found blocked stays blocked
        # until time moves or something ends: it is not checked again in this pass.
        blocked_now: set = set()
        while started:
          started = False
          for o in d.ready_candidates([p for p in pending if held.get(p, 0.0) <= now + EPS and p not in blocked_now], now):
            ok, blocker, chosen = d.feasible(o, now)
            if not ok:
              blocked_now.add(o)
              if blocker is not None and blocker[1] == "down":
                iid = blocker[0]
                if blocker[2] == INF or not recovery.wait_for_repair:
                  pending.remove(o)
                  attempts.setdefault(o, 0)
                  give_up(o, f"Unavailable: {names.get(iid, iid)} is down and nothing else can do {o}")
                  started = True
                  break
                if (o, iid, blocker[2]) not in waiting_notice:
                  waiting_notice.add((o, iid, blocker[2]))
                  decide("wait", o, instance=iid, until_s=round(blocker[2], 6))
              continue
            late = inj.start_delay(o) if inj.active else None
            if late is not None:
              held[o] = now + late[0]
              emit("operation.delayed", {"op": o, "phase": "start", "delay_s": late[0], "until_s": round(now + late[0], 6),
                                         "reason": late[1]}, source=o)
              started = True
              break
            attempts[o] = attempts.get(o, 0) + 1
            held.pop(o, None)
            d.begin(o, now, chosen)
            pending.remove(o)
            for op_id, role, was, now_on in d.switches:
              decide("switch", op_id, role=role, **{"from": was, "to": now_on})
            d.switches.clear()
            data = {"op": o, "instruments": d.placed[o], "chosen": chosen}
            if attempts[o] > 1:
              data["attempt"] = attempts[o]
            emit("operation.started", data, source=o)
            for iid in d.placed[o]:
              emit("instrument.state", {"instance": iid, "state": "busy", "op": o}, source=iid)
            fails = inj.operation_failure(o, attempts[o]) if inj.active else None
            task = asyncio.ensure_future(run_op(o, chosen, attempts[o], fails))
            running[task] = o
            if fails is not None and fails[0] > 0:
              failing[task] = (now + fails[0], fails[1])
            started = True
            break
        if not running:
          if not pending:
            break
          wake = next_time(now)
          if wake is not None:
            await asyncio.sleep(wake - now)
            continue
          for o in pending:
            result.skipped[o] = "blocked: the instruments it needs are held by plates that cannot move on"
            emit("operation.skipped", {"op": o, "reason": result.skipped[o]}, source=o)
          pending.clear()
          break
        wake = next_time(now)
        sleeper = asyncio.ensure_future(asyncio.sleep(wake - now)) if wake is not None else None
        done, _ = await asyncio.wait(list(running) + ([sleeper] if sleeper else []), return_when=asyncio.FIRST_COMPLETED)
        if sleeper is not None:
          if sleeper in done and not sleeper.cancelled() and sleeper.exception() is not None:
            raise sleeper.exception()  # RunStopped from the pacer
          if sleeper not in done:
            sleeper.cancel()
            await asyncio.gather(sleeper, return_exceptions=True)
          done = {task for task in done if task is not sleeper}
        for task in sorted(done, key=lambda t: d.index[running[t]]):
          o = running.pop(task)
          t = sim.now()
          planned_failure = failing.pop(task, None)
          if task in interrupted:
            error: Optional[BaseException] = interrupted.pop(task)
          else:
            error = task.exception()
          if isinstance(error, RunStopped):
            raise error
          if error is None and planned_failure is not None:  # the attempt ended before its failure point
            error = SimulatedFailure(planned_failure[1])
          if error is not None and (inj.active or recovery.replenish_after_s is not None or recovery.retries):
            handle_failure(o, error, t)
            continue
          d.complete(o, t)
          go_idle(o, t)
          result.durations[o] = round(t - d.start[o], 6)
          if attempts.get(o, 1) > 1:
            result.attempts[o] = attempts[o]
          if error is not None:
            message = f"{type(error).__name__}: {error}"
            result.failures[o] = message
            rid = exhausted_resource(o, error)
            if rid is not None:
              emit("resource.exhausted", {"resource": rid, "op": o, "error": message}, source=rid)
            emit("operation.failed", {"op": o, "error": message}, source=o)
            skip_descendants(o)
          else:
            output = task.result() or {}
            result.outputs[o] = {"duration_s": result.durations[o], "instruments": d.placed[o], **output}
            data = {"op": o, "duration_s": result.durations[o]}
            if attempts.get(o, 1) > 1:
              data["attempt"] = attempts[o]
            emit("operation.completed", data, source=o)

      result.makespan_s = max(list(d.end.values()) + [sim.now()])  # the run may end waiting (a repair), not working
      result.ok = not result.failures and not result.skipped
      completed = {"ok": result.ok, "makespan_s": result.makespan_s, "planned_makespan_s": result.planned_makespan_s,
                   "failures": result.failures, "skipped": result.skipped}
      if result.recoveries or result.downtime:
        completed["recoveries"] = len(result.recoveries)
        completed["downtime_s"] = round(sum((r["end_s"] if r["end_s"] is not None else result.makespan_s) - r["start_s"]
                                            for r in result.downtime), 6)
      emit("run.completed", completed, t=result.makespan_s)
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
