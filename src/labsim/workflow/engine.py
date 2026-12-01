"""Workflow engine: turns an Experiment IR into a dependency graph and checks it in order.

What it adds to IR validation (which looks at each operation and at totals):

  graph       a deterministic topological order, parallel levels, earliest/latest start times
              with infinite instruments, slack and the critical path.
  races       two operations that neither depends on the other but touch the same labware in a
              way where order matters (a move, or filling wells another one reads): the result
              would depend on whichever the scheduler happens to run first.
  sequence    labware location simulated along the order: every operation finds its labware on
              its instrument; liquid is in a well before it is drawn; labware is put back.
  capacity    plates forced (by dependencies) to sit on an instrument at the same time beyond
              its capacity.
  occupancy   for every operation, the instrument roles it uses while running, and the roles it
              starts or stops holding by moving labware: the input of the scheduler (M4).

Because races are errors, the single simulated order is representative of every order the
dependencies allow. Pure functions; no I/O.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Set, Tuple

from pydantic import BaseModel, Field

from labsim.ir.labware import parse_wells
from labsim.ir.models import (
  LABWARE_KINDS,
  LIQUID_KINDS,
  Experiment,
  MixParams,
  Operation,
  TransferParams,
  AspirateParams,
  DispenseParams,
  WashParams,
  DetectParams,
)
from labsim.ir.validation import INTEGRITY_CODES, Issue, Severity, integrity_errors, labware_refs
from labsim.twin.models import InstrumentDefinition, LabLayout, OperationType

EPS = 1e-6


class Occupancy(BaseModel):
  """What an operation does to instruments, by role id."""

  uses: List[str] = Field(default_factory=list, description="Busy while the operation runs")
  acquires: List[str] = Field(default_factory=list, description="Labware placed here, away from home (held from now on)")
  releases: List[str] = Field(default_factory=list, description="Labware taken away from here (no longer held)")


class Node(BaseModel):
  id: str
  type: str
  description: str
  group: Optional[str]
  role: Optional[str]
  duration_s: float
  level: int
  earliest_start_s: float
  earliest_finish_s: float
  latest_start_s: float
  slack_s: float
  critical: bool
  dependencies: List[str]
  dependents: List[str]
  occupancy: Occupancy


class Hold(BaseModel):
  """Labware sitting on an instrument role between two operations (None: from the start / to the end)."""

  labware: str
  role: str
  from_operation: Optional[str]
  until_operation: Optional[str]


class RoleLoad(BaseModel):
  role: str
  instance: Optional[str]
  busy_s: float
  operations: int


class Requirements(BaseModel):
  tips: Dict[str, int] = Field(default_factory=dict, description="Tip rack -> tips used")
  liquids_ul: Dict[str, float] = Field(default_factory=dict, description="Reagent/sample -> uL drawn")
  labware: List[str] = Field(default_factory=list)
  roles: List[RoleLoad] = Field(default_factory=list)


class Workflow(BaseModel):
  experiment_id: str
  version: int
  order: List[str]
  nodes: List[Node]
  edges: List[Tuple[str, str]]
  levels: int
  critical_path: List[str]
  dependency_bound_s: float = Field(description="Length of the critical path (unlimited instruments)")
  resource_bound_s: float = Field(description="Busiest instrument's total work")
  makespan_lower_bound_s: float
  holds: List[Hold]
  requirements: Requirements
  issues: List[Issue]

  def node(self, op_id: str) -> Node:
    return next(n for n in self.nodes if n.id == op_id)


# Access of an operation to a piece of labware.

@dataclass(frozen=True)
class _Access:
  op: str
  labware: str
  kind: str  # move | read | write | rw
  wells: Optional[frozenset]  # None: the whole labware


def _wells(spec: Optional[str]) -> Optional[frozenset]:
  return frozenset(parse_wells(spec)) if spec else None


def _accesses(op: Operation) -> List[_Access]:
  p = op.typed_parameters()
  out: List[_Access] = []
  if op.type == OperationType.MOVE_LABWARE:
    return [_Access(op.id, p.labware, "move", None)]
  if isinstance(p, TransferParams):
    out.append(_Access(op.id, p.source.labware, "read", _wells(p.source.wells)))
    out += [_Access(op.id, s.destination.labware, "write", _wells(s.destination.wells)) for s in p.steps]
  elif isinstance(p, AspirateParams):
    out.append(_Access(op.id, p.source.labware, "read", _wells(p.source.wells)))
  elif isinstance(p, DispenseParams):
    out.append(_Access(op.id, p.destination.labware, "write", _wells(p.destination.wells)))
  elif isinstance(p, MixParams):
    out.append(_Access(op.id, p.wells.labware, "rw", _wells(p.wells.wells)))
  elif isinstance(p, DetectParams):
    out.append(_Access(op.id, p.labware, "read", _wells(p.wells)))
  elif isinstance(p, WashParams):
    out.append(_Access(op.id, p.labware, "rw", None))
  else:
    labware = getattr(p, "labware", None)
    if isinstance(labware, str):
      out.append(_Access(op.id, labware, "rw", None))  # incubate, shake, centrifuge, seal, ...
  return out


def _conflict(a: _Access, b: _Access) -> Optional[str]:
  if a.kind == "move" or b.kind == "move":
    return "move"
  writes = {"write", "rw"}
  reads = {"read", "rw"}
  if (a.kind in writes and b.kind in reads) or (b.kind in writes and a.kind in reads):
    if a.wells is None or b.wells is None or a.wells & b.wells:
      return "content"
  return None


# Graph.

def _topological_order(ops: List[Operation]) -> List[str]:
  """Kahn's algorithm; ties broken by position in the experiment, so the order is stable."""
  index = {op.id: i for i, op in enumerate(ops)}
  remaining = {op.id: {d for d in op.dependencies if d in index} for op in ops}
  dependents: Dict[str, List[str]] = defaultdict(list)
  for op in ops:
    for d in remaining[op.id]:
      dependents[d].append(op.id)
  ready = sorted((i for i, deps in remaining.items() if not deps), key=index.get)
  order = []
  while ready:
    current = ready.pop(0)
    order.append(current)
    for child in dependents[current]:
      remaining[child].discard(current)
      if not remaining[child]:
        ready.append(child)
        ready.sort(key=index.get)
  return order


def ancestors(experiment: Experiment, order: List[str]) -> Dict[str, int]:
  """Bitset of every operation's (transitive) dependencies, by position in `order`."""
  pos = {op_id: i for i, op_id in enumerate(order)}
  deps = {op.id: op.dependencies for op in experiment.operations}
  anc: Dict[str, int] = {}
  for op_id in order:
    bits = 0
    for d in deps[op_id]:
      if d in pos:
        bits |= anc[d] | (1 << pos[d])
    anc[op_id] = bits
  return anc


class _Analysis:
  def __init__(self, x: Experiment, layout: Optional[LabLayout],
               definitions: Mapping[str, InstrumentDefinition]) -> None:
    self.x = x
    self.ops = {op.id: op for op in x.operations}
    self.order = _topological_order(x.operations)
    self.pos = {op_id: i for i, op_id in enumerate(self.order)}
    self.anc = ancestors(x, self.order)
    self.issues: List[Issue] = []
    self.layout = layout
    self.definitions = definitions
    self.roles = {r.id: r for r in x.instruments}
    self.labware = {r.id: r for r in x.resources if r.kind in LABWARE_KINDS}

  def add(self, severity: Severity, code: str, message: str, **refs: Iterable[str]) -> None:
    self.issues.append(Issue(severity=severity, code=code, message=message,
                             **{k: list(v) for k, v in refs.items()}))

  def before(self, a: str, b: str) -> bool:
    """a must finish before b starts."""
    return bool(self.anc[b] >> self.pos[a] & 1)

  def ordered(self, a: str, b: str) -> bool:
    return self.before(a, b) or self.before(b, a)

  def role_name(self, role_id: Optional[str]) -> str:
    if role_id is None:
      return "nowhere"
    role = self.roles.get(role_id)
    return role.name if role else role_id

  # Races.

  def races(self) -> None:
    by_labware: Dict[str, List[_Access]] = defaultdict(list)
    for op_id in self.order:
      for access in _accesses(self.ops[op_id]):
        if access.labware in self.labware and self.labware[access.labware].kind.value != "tip_rack":
          by_labware[access.labware].append(access)
    for labware, accesses in by_labware.items():
      # Every conflicting, unordered pair of operations on this labware.
      pairs: Dict[frozenset, str] = {}
      for i, a in enumerate(accesses):
        for b in accesses[i + 1:]:
          if a.op == b.op or self.ordered(a.op, b.op):
            continue
          kind = _conflict(a, b)
          if kind is not None and (kind == "move" or frozenset((a.op, b.op)) not in pairs):
            pairs[frozenset((a.op, b.op))] = kind
      # Report them grouped: repeatedly the operation in most pairs, with all its partners.
      while pairs:
        count: Dict[str, int] = defaultdict(int)
        for pair in pairs:
          for op_id in pair:
            count[op_id] += 1
        hub = max(count, key=lambda o: (count[o], self.pos[o]))
        partners = sorted((next(iter(pair - {hub})) for pair in pairs if hub in pair), key=self.pos.get)
        moves = any(pairs[frozenset((hub, o))] == "move" for o in partners)
        what = "one of them moves it" if moves else "some fill wells the others use"
        listed = ", ".join(partners[:5]) + (f" and {len(partners) - 5} more" if len(partners) > 5 else "")
        self.add(Severity.ERROR, "race",
                 f"{hub} and {listed} act on {labware} ({what}) with no dependency between them, so "
                 f"the result depends on which runs first; make {hub} depend on the right one",
                 operation_ids=[hub] + partners, resource_ids=[labware])
        pairs = {pair: kind for pair, kind in pairs.items() if hub not in pair}

  # Sequence: location and volumes along the order.

  def sequence(self) -> Tuple[Dict[str, Occupancy], List[Hold]]:
    home = {lid: r.location for lid, r in self.labware.items()}
    where = dict(home)
    moved_by: Dict[str, Optional[str]] = {lid: None for lid in self.labware}
    open_holds: Dict[str, Hold] = {}
    holds: List[Hold] = []
    for lid, role in where.items():
      if role is not None:
        open_holds[lid] = Hold(labware=lid, role=role, from_operation=None, until_operation=None)

    volume: Dict[Tuple[str, str], float] = defaultdict(float)
    for r in self.x.resources:
      if r.kind in LIQUID_KINDS and r.container is not None:
        for w in parse_wells(r.container.wells):
          volume[(r.container.labware, w)] += r.volume_ul_per_well or 0.0
    total_in: Dict[Tuple[str, str], float] = defaultdict(float)
    total_out: Dict[Tuple[str, str], float] = defaultdict(float)
    for op in self.x.operations:
      p = op.typed_parameters()
      if isinstance(p, TransferParams):
        for src, dst, amount in _pairs(p):
          total_out[src] += amount
          total_in[dst] += amount
    start = dict(volume)
    short_in_total = {w for w, out in total_out.items() if out > start.get(w, 0) + total_in.get(w, 0) + EPS}
    reported_wells: Set[Tuple[str, str]] = set()

    occupancy: Dict[str, Occupancy] = {}
    for op_id in self.order:
      op = self.ops[op_id]
      occ = Occupancy(uses=[op.instrument] if op.instrument else [])
      if op.type == OperationType.MOVE_LABWARE:
        lid = op.parameters["labware"]
        if lid not in where:
          occupancy[op_id] = occ
          continue
        src = where[lid]
        dest = op.parameters["destination"]
        dst = home[lid] if dest == "home" else dest
        if src == dst:
          self.add(Severity.WARNING, "pointless_move",
                   f"{op_id} moves {lid} to {self.role_name(dst)}, where it already is",
                   operation_ids=[op_id])
        else:
          for role in (src, dst):
            if role is not None and role not in occ.uses:
              occ.uses.append(role)
          # Home is storage (e.g. a deck position), not an instrument the plate occupies.
          if src is not None and src != home[lid]:
            occ.releases.append(src)
          if src is not None:
            hold = open_holds.pop(lid, None)
            if hold is not None:
              holds.append(hold.model_copy(update={"until_operation": op_id}))
          if dst is not None and dst != home[lid]:
            occ.acquires.append(dst)
          if dst is not None:
            open_holds[lid] = Hold(labware=lid, role=dst, from_operation=op_id, until_operation=None)
          where[lid] = dst
          moved_by[lid] = op_id
      else:
        for lid, _, _ in labware_refs(op):
          if lid not in where or op.instrument is None:
            continue
          if where[lid] != op.instrument:
            how = f" (moved there by {moved_by[lid]})" if moved_by[lid] else ""
            self.add(Severity.ERROR, "labware_not_there",
                     f"{op_id} needs {lid} on {self.role_name(op.instrument)}, but at that point it is "
                     f"on {self.role_name(where[lid])}{how}", operation_ids=[op_id], resource_ids=[lid])
        p = op.typed_parameters()
        if isinstance(p, TransferParams):
          early: Dict[str, List[str]] = defaultdict(list)
          for src, dst, amount in _pairs(p):
            volume[src] -= amount
            if volume[src] < -EPS and src not in short_in_total and src not in reported_wells:
              reported_wells.add(src)
              early[src[0]].append(src[1])
            volume[dst] += amount
          for labware, wells in early.items():
            self.add(Severity.ERROR, "volume_order",
                     f"{op_id} draws from {labware} {', '.join(wells[:6])}{' ...' if len(wells) > 6 else ''} "
                     "before enough liquid has been put there", operation_ids=[op_id], resource_ids=[labware])
      occupancy[op_id] = occ

    for lid, hold in open_holds.items():
      holds.append(hold)
      if home[lid] is not None and where[lid] != home[lid]:
        self.add(Severity.WARNING, "labware_not_returned",
                 f"{lid} ends on {self.role_name(where[lid])}, not back on {self.role_name(home[lid])}; "
                 "it keeps occupying that instrument", resource_ids=[lid])
    return occupancy, holds

  # Capacity.

  def capacity(self, holds: List[Hold]) -> None:
    if self.layout is None:
      return
    instances = {i.id: i for i in self.layout.instruments}
    by_role: Dict[str, List[Hold]] = defaultdict(list)
    for hold in holds:
      by_role[hold.role].append(hold)
    for role_id, role_holds in by_role.items():
      role = self.roles.get(role_id)
      instance = instances.get(role.assigned_instance) if role and role.assigned_instance else None
      definition = self.definitions.get(instance.definition_id) if instance else None
      capacity = definition.capacity.get("plates") if definition else None
      if capacity is None or len(role_holds) <= capacity:
        continue
      for hold in role_holds:
        overlapping = [other for other in role_holds if other is not hold and self._forced_overlap(hold, other)]
        if len(overlapping) + 1 > capacity:
          names = ", ".join(sorted({hold.labware} | {o.labware for o in overlapping}))
          self.add(Severity.ERROR, "capacity_exceeded",
                   f"{names} must all be on {self.role_name(role_id)} at the same time, but "
                   f"{instance.name} holds {capacity} plate{'s' if capacity != 1 else ''}",
                   roles=[role_id], instrument_ids=[instance.id], resource_ids=[hold.labware])
          break

  def _forced_overlap(self, a: Hold, b: Hold) -> bool:
    """The dependencies force a and b to overlap in time."""
    def starts_before_end(start: Optional[str], end: Optional[str]) -> bool:
      if start is None or end is None:
        return True  # there from the beginning, or never leaves
      return self.before(start, end)
    return starts_before_end(a.from_operation, b.until_operation) and \
      starts_before_end(b.from_operation, a.until_operation)

  # Times.

  def times(self) -> Dict[str, Tuple[float, float, float, int]]:
    """op -> (earliest start, earliest finish, latest start, level)."""
    duration = {op_id: self.ops[op_id].estimated_duration_s or 0.0 for op_id in self.order}
    es: Dict[str, float] = {}
    level: Dict[str, int] = {}
    for op_id in self.order:
      deps = [d for d in self.ops[op_id].dependencies if d in es]
      es[op_id] = max((es[d] + duration[d] for d in deps), default=0.0)
      level[op_id] = max((level[d] + 1 for d in deps), default=0)
    end = max((es[o] + duration[o] for o in self.order), default=0.0)
    children: Dict[str, List[str]] = defaultdict(list)
    for op_id in self.order:
      for d in self.ops[op_id].dependencies:
        children[d].append(op_id)
    ls: Dict[str, float] = {}
    for op_id in reversed(self.order):
      latest_finish = min((ls[c] for c in children[op_id]), default=end)
      ls[op_id] = latest_finish - duration[op_id]
    return {o: (es[o], es[o] + duration[o], ls[o], level[o]) for o in self.order}


def _pairs(p: TransferParams) -> List[Tuple[Tuple[str, str], Tuple[str, str], float]]:
  """(source well, destination well, uL) for every channel of every step."""
  source = parse_wells(p.source.wells)
  out = []
  for step in p.steps:
    dest = parse_wells(step.destination.wells)
    for i, w in enumerate(dest):
      src = source[0] if len(source) == 1 else source[min(i, len(source) - 1)]
      out.append(((p.source.labware, src), (step.destination.labware, w), step.volume_ul))
  return out


def build_workflow(
  experiment: Experiment,
  layout: Optional[LabLayout] = None,
  definitions: Optional[Mapping[str, InstrumentDefinition]] = None,
) -> Workflow:
  """Analyse an experiment. If its references are broken (see IR validation) the graph is built
  from what is consistent and only the integrity problems are reported."""
  broken = integrity_errors(experiment)
  if broken:
    raise ValueError("the experiment is inconsistent: " + broken[0].message)
  a = _Analysis(experiment, layout, definitions or {})
  a.races()
  occupancy, holds = a.sequence()
  a.capacity(holds)
  times = a.times()

  # Critical path: follow zero-slack operations back from the one that finishes last.
  end = max((t[1] for t in times.values()), default=0.0)
  critical = {o for o, (es, ef, ls, _) in times.items() if abs(ls - es) < 1e-6}
  path: List[str] = []
  current = max((o for o in critical if abs(times[o][1] - end) < 1e-6), key=lambda o: a.pos[o], default=None)
  while current is not None:
    path.append(current)
    es = times[current][0]
    current = next((d for d in a.ops[current].dependencies
                    if d in critical and abs(times[d][1] - es) < 1e-6), None)
  path.reverse()

  dependents: Dict[str, List[str]] = defaultdict(list)
  for op in experiment.operations:
    for d in op.dependencies:
      dependents[d].append(op.id)
  nodes = []
  for op_id in a.order:
    op = a.ops[op_id]
    es, ef, ls, level = times[op_id]
    nodes.append(Node(
      id=op_id, type=op.type.value, description=op.description, group=op.group, role=op.instrument,
      duration_s=op.estimated_duration_s or 0.0, level=level, earliest_start_s=es,
      earliest_finish_s=ef, latest_start_s=ls, slack_s=max(0.0, ls - es), critical=op_id in path,
      dependencies=list(op.dependencies), dependents=dependents[op_id], occupancy=occupancy[op_id],
    ))

  requirements = _requirements(experiment, nodes, layout, definitions or {})
  busiest = max((r.busy_s for r in requirements.roles), default=0.0)
  severity_order = {Severity.ERROR: 0, Severity.WARNING: 1, Severity.INFO: 2}
  return Workflow(
    experiment_id=experiment.id, version=experiment.version, order=a.order, nodes=nodes,
    edges=[(d, op.id) for op in experiment.operations for d in op.dependencies],
    levels=max((n.level for n in nodes), default=-1) + 1, critical_path=path,
    dependency_bound_s=end, resource_bound_s=busiest, makespan_lower_bound_s=max(end, busiest),
    holds=holds, requirements=requirements,
    issues=sorted(a.issues, key=lambda i: severity_order[i.severity]),
  )


PASSIVE_TYPES = {"incubate", "store", "wait"}


def _requirements(experiment: Experiment, nodes: List[Node], layout: Optional[LabLayout],
                  definitions: Mapping[str, InstrumentDefinition]) -> Requirements:
  tips: Dict[str, int] = defaultdict(int)
  drawn: Dict[Tuple[str, str], float] = defaultdict(float)
  for op in experiment.operations:
    p = op.typed_parameters()
    if isinstance(p, TransferParams):
      if p.tips:
        tips[p.tips.labware] += len(parse_wells(p.tips.wells))
      for src, _, amount in _pairs(p):
        drawn[src] += amount
  liquids: Dict[str, float] = defaultdict(float)
  for r in experiment.resources:
    if r.kind in LIQUID_KINDS and r.container is not None:
      for w in parse_wells(r.container.wells):
        liquids[r.id] += drawn.get((r.container.labware, w), 0.0)

  # Instrument load: by assigned instance when bound (two roles may share one instrument),
  # otherwise by role.
  roles = {r.id: r for r in experiment.instruments}
  assigned = layout is not None and all(r.assigned_instance for r in experiment.instruments)
  load: Dict[str, List[float]] = defaultdict(lambda: [0.0, 0])
  label: Dict[str, Tuple[str, Optional[str]]] = {}
  for node in nodes:
    keys = set()
    for role_id in node.occupancy.uses:
      instance = roles[role_id].assigned_instance if assigned and role_id in roles else None
      key = instance or role_id
      if key in keys:
        continue
      keys.add(key)
      label.setdefault(key, (role_id, instance))
      # Passive work in an instrument with several plate places runs side by side: it uses
      # 1/capacity of the instrument (so 2 plates incubating 24 h in a 42-plate incubator are
      # not 48 h of work).
      share = 1.0
      if node.type in PASSIVE_TYPES and instance is not None and layout is not None:
        inst = next((i for i in layout.instruments if i.id == instance), None)
        definition = definitions.get(inst.definition_id) if inst else None
        capacity = definition.capacity.get("plates") if definition else None
        if capacity and capacity > 1:
          share = 1.0 / capacity
      load[key][0] += node.duration_s * share
      load[key][1] += 1
  role_loads = [RoleLoad(role=label[k][0], instance=label[k][1], busy_s=v[0], operations=int(v[1]))
                for k, v in sorted(load.items(), key=lambda kv: -kv[1][0])]
  return Requirements(
    tips=dict(tips), liquids_ul={k: round(v, 3) for k, v in liquids.items() if v > 0},
    labware=[r.id for r in experiment.resources if r.kind in LABWARE_KINDS], roles=role_loads,
  )


def ready_operations(workflow: Workflow, done: Iterable[str], running: Iterable[str] = ()) -> List[str]:
  """Operations whose dependencies are all done and that are not done or running, in order."""
  done, running = set(done), set(running)
  deps = {n.id: n.dependencies for n in workflow.nodes}
  return [o for o in workflow.order
          if o not in done and o not in running and all(d in done for d in deps[o])]


def workflow_issues(experiment: Experiment, layout: Optional[LabLayout] = None,
                    definitions: Optional[Mapping[str, InstrumentDefinition]] = None) -> List[Issue]:
  """The workflow's checks, for inclusion in experiment validation; empty if the IR is broken."""
  if any(i.code in INTEGRITY_CODES for i in integrity_errors(experiment)):
    return []
  return build_workflow(experiment, layout, definitions).issues
