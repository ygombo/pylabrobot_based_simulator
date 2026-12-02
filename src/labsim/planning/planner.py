"""Deterministic scheduling: Workflow + lab -> a timed plan on lab instruments.

A list scheduler that simulates time. Whenever something finishes, it starts every operation
whose dependencies are done and whose instruments are free, in the order given by the objective's
priority rule. Instrument semantics (the same as labsim.scheduler, which runs experiments live):

  use        an operation occupies every instrument it uses for its whole duration, one at a time.
             Exception: passive operations (incubate, store, wait) in an instrument that holds
             several plates share it (24 plates can incubate together; the door is still used
             one plate at a time by moves).
  hold       a plate placed on an instrument (workflow.holds) occupies one of its plate places
             (definition capacity "plates") from the start of the move in until the end of the
             move out. A full instrument accepts no more plates.

Roles map to their assigned instance ("assigned" allocation), or each (plate, role) picks one of
the capable instruments when first needed and keeps it ("pool" allocation). Unassigned roles
become virtual instruments so a design can be planned before it is bound to a lab.

The AI may suggest objectives; only this code decides times. Same input, same plan.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Mapping, Optional, Set, Tuple

from pydantic import BaseModel, Field

from labsim.ir.models import Experiment, Schedule, ScheduleEntry, schedule_fingerprint
from labsim.ir.validation import Issue, Severity, rank_candidates, role_requirements
from labsim.twin.models import InstrumentDefinition, LabLayout, OperationType
from labsim.workflow import Workflow, build_workflow

EPS = 1e-6
SHARED_TYPES = {OperationType.INCUBATE.value, OperationType.STORE.value, OperationType.WAIT.value}

OBJECTIVES = {
  "makespan": "Shortest total time: always start the operation with the longest chain still behind it",
  "fifo": "First come, first served: operations already waiting go before newly ready ones, then plates in listed order (what labsim.scheduler does live)",
  "waiting": "Least waiting: finish plates already started before starting new ones",
  "balance": "Balanced load: spread each role over every capable instrument, least busy first",
}


class PlannedOperation(BaseModel):
  operation_id: str
  group: Optional[str]
  description: str
  start_s: float
  end_s: float
  ready_s: float
  waited_s: float
  instruments: List[str]
  explanation: str
  waited_for: Dict[str, float] = Field(default_factory=dict,
                                       description="Wait attributed to what held it back: instance id -> seconds ('priority': other operations went first)")


class Interval(BaseModel):
  start_s: float
  end_s: float
  operation_id: Optional[str] = None
  labware: Optional[str] = None
  group: Optional[str] = None


class Lane(BaseModel):
  instance: str
  name: str
  roles: List[str]
  capacity: Optional[int]
  busy: List[Interval]
  holds: List[Interval]
  busy_s: float = Field(description="Instrument time used; passive work counts 1/capacity")
  utilization: float


class PlanMetrics(BaseModel):
  makespan_s: float
  lower_bound_s: float
  gap_to_bound: float = Field(description="(makespan - lower bound) / lower bound")
  total_wait_s: float
  plate_wait_s: Dict[str, float]
  bottleneck: Optional[str]
  bottleneck_utilization: float
  mean_utilization: float
  transfers: int


class Plan(BaseModel):
  experiment_id: str
  version: int
  objective: str
  allocation: str
  complete: bool
  operations: List[PlannedOperation]
  lanes: List[Lane]
  metrics: PlanMetrics
  issues: List[Issue]
  fingerprint: str

  def entry(self, op_id: str) -> PlannedOperation:
    return next(o for o in self.operations if o.operation_id == op_id)

  def to_schedule(self) -> Schedule:
    return Schedule(
      entries=[ScheduleEntry(operation_id=o.operation_id, start_s=o.start_s, end_s=o.end_s,
                             instruments=o.instruments, ready_s=o.ready_s, waited_s=o.waited_s,
                             explanation=o.explanation) for o in self.operations],
      objective=self.objective, allocation=self.allocation, generated_by="labsim.planning",
      makespan_s=self.metrics.makespan_s, fingerprint=self.fingerprint,
      metrics={"total_wait_s": self.metrics.total_wait_s, "lower_bound_s": self.metrics.lower_bound_s,
               "bottleneck_utilization": self.metrics.bottleneck_utilization,
               "mean_utilization": self.metrics.mean_utilization, "transfers": float(self.metrics.transfers)},
    )


def _fmt(t: float) -> str:
  t = int(round(t))
  return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


@dataclass
class _Instance:
  id: str
  name: str
  capacity: Optional[int]  # plates; None = unlimited
  roles: Set[str] = field(default_factory=set)
  busy_until: float = 0.0
  busy_with: Optional[str] = None
  busy_total: float = 0.0
  busy: List[Interval] = field(default_factory=list)


class _Planner:
  def __init__(self, x: Experiment, wf: Workflow, layout: Optional[LabLayout],
               definitions: Mapping[str, InstrumentDefinition], objective: str, allocation: str,
               live: bool = False) -> None:
    self.x, self.wf, self.objective, self.allocation = x, wf, objective, allocation
    self.live = live  # durations unknown until operations end (labsim.engine)
    self.ops = {op.id: op for op in x.operations}
    self.nodes = {n.id: n for n in wf.nodes}
    self.index = {op_id: i for i, op_id in enumerate(op.id for op in x.operations)}
    self.issues: List[Issue] = []
    self.instances: Dict[str, _Instance] = {}
    names = {i.id: i for i in (layout.instruments if layout else [])}
    self.roles = {r.id: r for r in x.instruments}

    def instance(iid: str) -> _Instance:
      if iid not in self.instances:
        inst = names.get(iid)
        if inst is None:  # a virtual instrument for an unassigned role
          self.instances[iid] = _Instance(iid, self.roles[iid[5:]].name + " (unassigned)", None)
        else:
          definition = definitions.get(inst.definition_id)
          cap = definition.capacity.get("plates") if definition else None
          self.instances[iid] = _Instance(iid, inst.name, cap)
      return self.instances[iid]
    self.instance = instance

    # Role -> candidate instances.
    self.assigned: Dict[str, str] = {}
    self.pools: Dict[str, List[str]] = {}
    needs = role_requirements(x)
    unassigned = []
    for role in x.instruments:
      if role.assigned_instance and role.assigned_instance in names:
        self.assigned[role.id] = role.assigned_instance
      else:
        self.assigned[role.id] = f"role:{role.id}"
        unassigned.append(role.name)
      pool = [self.assigned[role.id]]
      if allocation == "pool" and layout is not None:
        caps, types = needs[role.id]
        pool += [c for c in rank_candidates(layout, definitions, caps, types) if c not in pool]
      self.pools[role.id] = pool
      for iid in pool:
        instance(iid).roles.add(role.id)
    if unassigned:
      self.issues.append(Issue(severity=Severity.INFO, code="planned_unassigned",
                               message="planned with virtual instruments for unassigned roles: " + ", ".join(unassigned)))
    self.sticky: Dict[Tuple[Optional[str], str], str] = {}

    # Plate holds from the workflow, with the instance decided when they start.
    self.holds_by_start: Dict[Optional[str], List] = defaultdict(list)
    for hold in wf.holds:
      self.holds_by_start[hold.from_operation].append(hold)
    self.active_holds: Dict[str, List[Tuple[str, str, float]]] = defaultdict(list)  # instance -> (labware, until_op, start)
    self.hold_log: Dict[str, List[Interval]] = defaultdict(list)

    self.start: Dict[str, float] = {}
    self.end: Dict[str, float] = {}
    self.ready: Dict[str, float] = {}
    self.blocked: Dict[str, List[Tuple[float, Optional[Tuple[str, str, float]]]]] = defaultdict(list)
    self.placed: Dict[str, List[str]] = {}
    self.group_start: Dict[Optional[str], float] = {}
    self.group_rank = {}
    for op in x.operations:
      self.group_rank.setdefault(op.group, len(self.group_rank))

  # Role -> instance for one operation.

  def _choices(self, op_id: str, role: str) -> List[str]:
    if role not in self.roles:
      return []
    group = self.ops[op_id].group
    if self.allocation != "pool" or group is None:
      return [self.assigned[role]]
    key = (group, role)
    if key in self.sticky:
      return [self.sticky[key]]
    pool = self.pools[role]
    # Least busy first; the assigned instance wins ties.
    return sorted(pool, key=lambda iid: (self.instances[iid].busy_total, iid != self.assigned[role], iid))

  def _hold_instance(self, hold, chosen: Dict[str, str]) -> str:
    if hold.role in chosen:
      return chosen[hold.role]
    group = self.ops[hold.from_operation].group if hold.from_operation else None
    if self.allocation == "pool" and (group, hold.role) in self.sticky:
      return self.sticky[(group, hold.role)]
    return self.assigned.get(hold.role, f"role:{hold.role}")

  # Feasibility of starting an operation now.

  def feasible(self, op_id: str, t: float) -> Tuple[bool, Optional[Tuple[str, str, float]], Dict[str, str]]:
    """(ok, blocker, chosen instances). The blocker is (instance id, description, until) for the
    role that stays blocked longest; `until` is inf when it waits for a plate to leave."""
    node = self.nodes[op_id]
    shared = node.type in SHARED_TYPES
    chosen: Dict[str, str] = {}
    blockers: List[Tuple[str, str, float]] = []
    for role in node.occupancy.uses:
      options = self._choices(op_id, role)
      if not options:
        continue
      best: Optional[Tuple[str, str, float]] = None
      for iid in options:
        inst = self.instances[iid]
        if iid in chosen.values():  # two roles on one instrument (a gripper on the liquid handler)
          chosen[role] = iid
          best = None
          break
        exclusive = not (shared and inst.capacity is not None and inst.capacity > 1)
        if role in node.occupancy.acquires and not self._has_room(iid, op_id):
          held = ", ".join(lw for lw, _, _ in self.active_holds[iid])
          blocker = (iid, f"full (holding {held})", float("inf"))
        elif exclusive and inst.busy_until > t + EPS:
          blocker = (iid, f"busy with {inst.busy_with}", inst.busy_until)
        else:
          chosen[role] = iid
          best = None
          break
        if best is None or blocker[2] < best[2]:
          best = blocker  # among pool options, the one that frees up first
      if best is not None:
        blockers.append(best)
    if blockers:
      return False, max(blockers, key=lambda b: b[2]), {}
    return True, None, chosen

  def _has_room(self, iid: str, op_id: str) -> bool:
    cap = self.instances[iid].capacity
    if cap is None:
      return True
    incoming = sum(1 for h in self.holds_by_start.get(op_id, []))
    return len(self.active_holds[iid]) + max(incoming, 1) <= cap

  def begin(self, op_id: str, t: float, chosen: Dict[str, str], duration: Optional[float] = None) -> None:
    """Start an operation at t on the chosen instances. Planning passes the estimated duration;
    live execution (labsim.engine) passes None and calls complete() when it actually ends."""
    known = duration is not None or not self.live
    if duration is None and not self.live:
      duration = self.nodes[op_id].duration_s
    node = self.nodes[op_id]
    self.start[op_id] = t
    if known:
      self.end[op_id] = t + duration
    shared = node.type in SHARED_TYPES
    used = []
    for role, iid in chosen.items():
      inst = self.instances[iid]
      if self.allocation == "pool" and self.ops[op_id].group is not None:
        self.sticky.setdefault((self.ops[op_id].group, role), iid)
      if iid in used:
        continue
      used.append(iid)
      if not (shared and inst.capacity is not None and inst.capacity > 1):
        inst.busy_until = t + duration if known else float("inf")
        inst.busy_with = op_id
    self.placed[op_id] = used
    if known:
      self._account(op_id, t, t + duration)
    for hold in self.holds_by_start.get(op_id, []):
      iid = self._hold_instance(hold, chosen)
      self.instance(iid) if iid.startswith("role:") else None
      self.active_holds[iid].append((hold.labware, hold.until_operation, t))
    self.group_start.setdefault(self.ops[op_id].group, t)

  def _account(self, op_id: str, start: float, end: float) -> None:
    shared = self.nodes[op_id].type in SHARED_TYPES
    for iid in self.placed[op_id]:
      inst = self.instances[iid]
      inst.busy.append(Interval(start_s=start, end_s=end, operation_id=op_id, group=self.ops[op_id].group))
      if shared and inst.capacity is not None and inst.capacity > 1:
        inst.busy_total += (end - start) / inst.capacity  # side by side with other plates
      else:
        inst.busy_total += end - start

  def complete(self, op_id: str, t: float) -> None:
    """Live execution: the operation ended at t; its instruments are free from now on."""
    self.end[op_id] = t
    self._account(op_id, self.start[op_id], t)
    for iid in self.placed[op_id]:
      inst = self.instances[iid]
      if inst.busy_with == op_id:
        inst.busy_until = t
    self.finish_holds(t)

  def prepare(self) -> None:
    """Holds of labware that starts on an instrument."""
    for hold in self.holds_by_start.get(None, []):
      iid = self._hold_instance(hold, {})
      if iid.startswith("role:"):
        self.instance(iid)
      self.active_holds[iid].append((hold.labware, hold.until_operation, 0.0))

  def ready_candidates(self, pending: List[str], t: float) -> List[str]:
    """Pending operations whose dependencies have ended and whose earliest start has come, in
    priority order."""
    out = []
    for o in pending:
      deps = self.nodes[o].dependencies
      if all(d in self.end and self.end[d] <= t + EPS for d in deps):
        ready = max([self.ops[o].constraints.earliest_start_s or 0.0] + [self.end[d] for d in deps])
        self.ready.setdefault(o, ready)
        if ready <= t + EPS:
          out.append(o)
    return sorted(out, key=self.key(t))

  def finish_holds(self, t: float) -> None:
    for iid, holds in self.active_holds.items():
      keep = []
      for labware, until, started in holds:
        if until is not None and until in self.end and self.end[until] <= t + EPS:
          self.hold_log[iid].append(Interval(start_s=started, end_s=self.end[until], labware=labware))
        else:
          keep.append((labware, until, started))
      self.active_holds[iid] = keep

  # Priority rules.

  def key(self, t: float) -> Callable[[str], tuple]:
    node, index = self.nodes, self.index
    if self.objective == "fifo":
      # Requests already waiting are served before ones that became ready just now.
      return lambda o: (self.ready[o] >= t - EPS, self.group_rank[self.ops[o].group], index[o])
    if self.objective == "waiting":
      return lambda o: (self.ops[o].group not in self.group_start,
                        self.group_start.get(self.ops[o].group, 0.0), node[o].latest_start_s, index[o])
    return lambda o: (node[o].latest_start_s, index[o])  # makespan, balance

  # The simulation.

  def run(self) -> None:
    self.prepare()
    pending = list(self.wf.order)
    deps = {o: self.nodes[o].dependencies for o in pending}
    earliest = {o: self.ops[o].constraints.earliest_start_s or 0.0 for o in pending}
    t = 0.0
    while pending:
      self.finish_holds(t)
      progressed = True
      while progressed:
        progressed = False
        candidates = []
        for o in pending:
          if all(d in self.end and self.end[d] <= t + EPS for d in deps[o]):
            ready = max([earliest[o]] + [self.end[d] for d in deps[o]])
            self.ready.setdefault(o, ready)
            if ready <= t + EPS:
              candidates.append(o)
        for o in sorted(candidates, key=self.key(t)):
          ok, blocker, chosen = self.feasible(o, t)
          if ok:
            self.begin(o, t, chosen)
            pending.remove(o)
            progressed = True
            break
          self.blocked[o].append((t, blocker))
      if not pending:
        break
      future = [e for e in self.end.values() if e > t + EPS]
      future += [earliest[o] for o in pending if earliest[o] > t + EPS]
      if not future:
        def why(o: str) -> str:
          if not self.blocked[o] or self.blocked[o][-1][1] is None:
            return "waiting"
          iid, what, _ = self.blocked[o][-1][1]
          return f"{self.instances[iid].name} {what}"
        waiting = ", ".join(f"{o} ({why(o)})" for o in pending[:4])
        self.issues.append(Issue(
          severity=Severity.ERROR, code="deadlock", operation_ids=pending[:10],
          message=f"no operation can start: {waiting}{' ...' if len(pending) > 4 else ''}. Plates hold "
                  "instruments each other needs; add a dependency or capacity"))
        break
      t = min(future)
    self.finish_holds(float("inf"))
    for iid, holds in self.active_holds.items():  # labware that never leaves
      for labware, until, started in holds:
        self.hold_log[iid].append(Interval(start_s=started, end_s=max(self.end.values(), default=0.0), labware=labware))

  def attribution(self, op_id: str) -> Dict[str, List]:
    """The wait of an operation split by what held it back: instance id (or 'priority') ->
    [seconds, descriptions], by how long each was the blocker that frees up last."""
    start, ready = self.start[op_id], self.ready[op_id]
    samples = [(t, b) for t, b in self.blocked.get(op_id, []) if t >= ready - EPS]
    per_instance: Dict[str, List] = {}
    if start - ready <= EPS:
      return per_instance
    for k, (t, blocker) in enumerate(samples):
      until = samples[k + 1][0] if k + 1 < len(samples) else start
      key = blocker[0] if blocker else "priority"
      entry = per_instance.setdefault(key, [0.0, []])
      entry[0] += until - t
      if blocker and blocker[1] not in entry[1]:
        entry[1].append(blocker[1])
    return per_instance

  def explanation(self, op_id: str) -> str:
    start, ready = self.start[op_id], self.ready[op_id]
    deps = self.nodes[op_id].dependencies
    constraint = self.ops[op_id].constraints.earliest_start_s
    if deps:
      last = max(deps, key=lambda d: self.end[d])
      why_ready = f"ready at {_fmt(ready)} when {last} finished"
    elif constraint:
      why_ready = f"ready at {_fmt(ready)} (earliest-start constraint)"
    else:
      why_ready = "ready from the start"
    if start - ready <= EPS:
      return f"{why_ready}; started immediately"
    per_instance = self.attribution(op_id)
    parts = []
    for key, (seconds, whats) in sorted(per_instance.items(), key=lambda kv: -kv[1][0]):
      if seconds <= EPS:
        continue
      if key == "priority":
        parts.append(f"other operations had priority ({_fmt(seconds)})")
      else:
        parts.append(f"{self.instances[key].name} {'; '.join(whats[:3])} ({_fmt(seconds)})")
    return f"{why_ready}; waited {_fmt(start - ready)} for " + ", then ".join(parts or ["other operations"])


def plan(
  experiment: Experiment,
  layout: Optional[LabLayout] = None,
  definitions: Optional[Mapping[str, InstrumentDefinition]] = None,
  objective: str = "makespan",
  allocation: Optional[str] = None,
  workflow: Optional[Workflow] = None,
) -> Plan:
  if objective not in OBJECTIVES:
    raise ValueError(f"unknown objective {objective!r}; choose from {sorted(OBJECTIVES)}")
  allocation = allocation or ("pool" if objective == "balance" else "assigned")
  if allocation not in ("assigned", "pool"):
    raise ValueError("allocation must be 'assigned' or 'pool'")
  definitions = definitions or {}
  wf = workflow or build_workflow(experiment, layout, definitions)
  p = _Planner(experiment, wf, layout, definitions, objective, allocation)
  p.run()

  operations = []
  for op_id in sorted(p.start, key=lambda o: (p.start[o], p.index[o])):
    operations.append(PlannedOperation(
      operation_id=op_id, group=p.ops[op_id].group, description=p.ops[op_id].description,
      start_s=round(p.start[op_id], 6), end_s=round(p.end[op_id], 6), ready_s=round(p.ready[op_id], 6),
      waited_s=round(p.start[op_id] - p.ready[op_id], 6), instruments=p.placed[op_id],
      explanation=p.explanation(op_id),
      waited_for={k: round(v[0], 6) for k, v in p.attribution(op_id).items() if v[0] > EPS},
    ))
  makespan = max(p.end.values(), default=0.0)

  for o in operations:  # timing constraints the plan could not meet
    limit = p.ops[o.operation_id].constraints.max_start_delay_s
    if limit is not None and o.waited_s > limit + EPS:
      p.issues.append(Issue(severity=Severity.WARNING, code="constraint_violated",
                            message=f"{o.operation_id} starts {_fmt(o.waited_s)} after it is ready; the limit is {_fmt(limit)}",
                            operation_ids=[o.operation_id]))

  lanes = []
  for iid, inst in p.instances.items():
    if not inst.busy and not p.hold_log.get(iid):
      continue
    lanes.append(Lane(
      instance=iid, name=inst.name, roles=sorted(inst.roles), capacity=inst.capacity,
      busy=sorted(inst.busy, key=lambda b: b.start_s),
      # Plates on an instrument with limited places; labware on a deck (unlimited) is not a hold.
      holds=sorted(p.hold_log.get(iid, []) if inst.capacity is not None else [], key=lambda h: h.start_s),
      busy_s=inst.busy_total, utilization=inst.busy_total / makespan if makespan else 0.0,
    ))
  lanes.sort(key=lambda lane: -lane.busy_s)

  plate_wait: Dict[str, float] = defaultdict(float)
  for o in operations:
    if o.group:
      plate_wait[o.group] += o.waited_s
  bottleneck = lanes[0] if lanes else None
  bound = wf.makespan_lower_bound_s
  if allocation == "pool":  # a role's work can be shared by every instrument in its pool
    shared = [r.busy_s / max(1, len(p.pools.get(r.role, []))) for r in wf.requirements.roles]
    bound = max([wf.dependency_bound_s] + shared)
  metrics = PlanMetrics(
    makespan_s=makespan, lower_bound_s=bound,
    gap_to_bound=(makespan - bound) / bound if bound else 0.0,
    total_wait_s=sum(o.waited_s for o in operations), plate_wait_s=dict(plate_wait),
    bottleneck=bottleneck.instance if bottleneck else None,
    bottleneck_utilization=bottleneck.utilization if bottleneck else 0.0,
    mean_utilization=sum(l.utilization for l in lanes) / len(lanes) if lanes else 0.0,
    transfers=sum(1 for op in experiment.operations if op.type == OperationType.MOVE_LABWARE),
  )
  return Plan(
    experiment_id=experiment.id, version=experiment.version, objective=objective, allocation=allocation,
    complete=len(operations) == len(experiment.operations), operations=operations, lanes=lanes,
    metrics=metrics, issues=p.issues, fingerprint=schedule_fingerprint(experiment),
  )


class Comparison(BaseModel):
  plans: List[Plan]
  recommended: int
  reason: str


def compare(
  experiment: Experiment,
  layout: Optional[LabLayout] = None,
  definitions: Optional[Mapping[str, InstrumentDefinition]] = None,
  objectives: Optional[List[str]] = None,
) -> Comparison:
  """Plan with each objective and recommend one: complete first, then shortest, then least waiting."""
  wf = build_workflow(experiment, layout, definitions)
  plans = [plan(experiment, layout, definitions, o, workflow=wf) for o in (objectives or list(OBJECTIVES))]
  best = min(range(len(plans)), key=lambda i: (not plans[i].complete, round(plans[i].metrics.makespan_s, 3),
                                              round(plans[i].metrics.total_wait_s, 3), i))
  b = plans[best]
  others = [p for i, p in enumerate(plans) if i != best and p.complete]
  if others and all(abs(p.metrics.makespan_s - b.metrics.makespan_s) < EPS for p in others):
    reason = f"all objectives give {_fmt(b.metrics.makespan_s)}; {b.objective} waits least"
  else:
    reason = f"{b.objective} finishes first ({_fmt(b.metrics.makespan_s)}, lower bound {_fmt(b.metrics.lower_bound_s)})"
  return Comparison(plans=plans, recommended=best, reason=reason)
