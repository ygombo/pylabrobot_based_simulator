"""Evaluating scenarios: plan them, find what limits them, and say what one change would gain.

The bottleneck is read from the plan, not guessed from utilization alone:

  critical chain   walk back from the operation that ends last. An operation that started as
                   soon as it was ready was held up by a dependency, so the chain continues
                   with the dependency that finished last. One that waited was held up by an
                   instrument (the planner records which, per operation), so the chain
                   continues with the operation that freed that instrument.
  bottleneck       the instrument the critical chain spends the most time on (working, or
                   being waited for). When the plan is as short as its dependency chain (the
                   lower bound), dependencies limit it, not instruments, and adding
                   instruments cannot help.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Dict, List, Literal, Mapping, Optional

from pydantic import BaseModel, Field

from labsim.ir.validation import Issue, Severity
from labsim.planning import Plan, plan
from labsim.twin.models import InstrumentDefinition
from labsim.whatif.scenario import Derived
from labsim.workflow import build_workflow

EPS = 1e-6


class ChainStep(BaseModel):
  operation_id: str
  description: str = ""
  start_s: float
  end_s: float
  instruments: List[str]
  waited_s: float = 0.0
  waited_for: Optional[str] = Field(default=None, description="Instrument it waited for, if it waited")
  link: Literal["start", "dependency", "instrument", "constraint"] = "start"


class LaneSummary(BaseModel):
  instance: str
  name: str
  busy_s: float
  utilization: float
  wait_caused_s: float = Field(description="Waiting of operations attributed to this instrument")
  critical_s: float = Field(description="Time of the critical chain this instrument works")
  added: bool = False


class Bottleneck(BaseModel):
  limited_by: Literal["instrument", "dependencies", "nothing"]
  instance: Optional[str] = None
  name: Optional[str] = None
  utilization: float = 0.0
  critical_s: float = 0.0
  wait_caused_s: float = 0.0
  summary: str
  chain: List[ChainStep] = Field(default_factory=list)


class Overrun(BaseModel):
  operation_id: str
  planned_s: float
  simulated_s: float


class SimulatedSummary(BaseModel):
  run_id: str
  recording_id: Optional[str]
  status: str
  ok: Optional[bool]
  makespan_s: Optional[float]
  version: int
  vs_plan_s: Optional[float] = Field(default=None, description="Simulated minus planned makespan")
  overruns: List[Overrun] = Field(default_factory=list, description="Operations that took clearly longer than planned, worst first")
  vs_baseline_s: Optional[float] = Field(default=None, description="Simulated minus the baseline's simulated makespan")
  injected: List[str] = Field(default_factory=list, description="Failures injected into the run")
  failed: int = 0
  skipped: int = 0
  retried: int = Field(default=0, description="Operations that needed more than one attempt")
  recoveries: Dict[str, int] = Field(default_factory=dict, description="Recovery decisions by action")
  downtime_s: float = 0.0


def simulated_summary(run, p: Optional[Plan]) -> SimulatedSummary:
  """A finished run (labsim.engine RunInfo) of a scenario, compared with the scenario's plan."""
  result = run.result or {}
  makespan = result.get("makespan_s")
  out = SimulatedSummary(run_id=run.id, recording_id=run.recording_id, status=run.status, ok=result.get("ok"),
                         makespan_s=makespan, version=run.version, injected=list(getattr(run, "injected", []) or []),
                         failed=len([k for k in result.get("failures") or {} if k != "_engine"]),
                         skipped=len(result.get("skipped") or {}), retried=len(result.get("attempts") or {}))
  for r in result.get("recoveries") or []:
    out.recoveries[r.get("action", "?")] = out.recoveries.get(r.get("action", "?"), 0) + 1
  end = makespan or 0.0
  out.downtime_s = round(sum((d["end_s"] if d.get("end_s") is not None else end) - d["start_s"]
                             for d in result.get("downtime") or []), 6)
  if p is not None and p.complete and makespan is not None:
    out.vs_plan_s = round(makespan - p.metrics.makespan_s, 6)
    planned = {o.operation_id: o.end_s - o.start_s for o in p.operations}
    overruns = [Overrun(operation_id=op, planned_s=planned[op], simulated_s=s)
                for op, s in (result.get("durations") or {}).items()
                if op in planned and s - planned[op] > max(1.0, 0.05 * planned[op])]
    out.overruns = sorted(overruns, key=lambda o: o.planned_s - o.simulated_s)[:5]
  return out


class ScenarioResult(BaseModel):
  scenario_id: Optional[str] = Field(description="None for the baseline")
  name: str
  source: str = "user"
  rationale: str = ""
  feasible: bool
  objective: str
  allocation: str
  changes: List[str]
  notes: List[str]
  issues: List[Issue]
  added_instruments: List[str]
  removed_instruments: List[str]
  makespan_s: Optional[float]
  lower_bound_s: float
  total_wait_s: float
  mean_utilization: float
  lanes: List[LaneSummary]
  bottleneck: Bottleneck
  plan: Plan
  delta_s: Optional[float] = Field(default=None, description="Makespan minus the baseline's")
  delta_ratio: Optional[float] = None
  simulated: Optional[SimulatedSummary] = None
  failures: List[str] = Field(default_factory=list, description="Failures injected when simulated (not planned)")


def _fmt(t: float) -> str:
  t = int(round(t))
  return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def critical_chain(p: Plan, dependencies: Mapping[str, List[str]]) -> List[ChainStep]:
  """The chain of operations that decides when the plan ends, first operation first."""
  if not p.operations:
    return []
  ops = {o.operation_id: o for o in p.operations}
  order = {o.operation_id: i for i, o in enumerate(p.operations)}
  current = max(p.operations, key=lambda o: (o.end_s, order[o.operation_id]))
  chain: List[ChainStep] = []
  seen = set()
  while current is not None and current.operation_id not in seen:
    seen.add(current.operation_id)
    step = ChainStep(operation_id=current.operation_id, description=current.description, start_s=current.start_s,
                     end_s=current.end_s, instruments=list(current.instruments), waited_s=current.waited_s)
    nxt = None
    if current.waited_s > EPS:
      # Held up by an instrument: continue with the operation that freed it.
      blockers = sorted(((s, k) for k, s in current.waited_for.items() if k != "priority"), reverse=True)
      blocker = blockers[0][1] if blockers else (current.instruments[0] if current.instruments else None)
      step.waited_for = blocker
      step.link = "instrument"
      freed = [o for o in p.operations if o.operation_id not in seen and abs(o.end_s - current.start_s) < 1e-3
               and o.end_s <= current.start_s + 1e-3]
      prefer = [o for o in freed if blocker in o.instruments] or [o for o in freed if set(o.instruments) & set(current.instruments)] or freed
      nxt = max(prefer, key=lambda o: (o.end_s - o.start_s, order[o.operation_id])) if prefer else None
    if nxt is None:
      deps = [ops[d] for d in dependencies.get(current.operation_id, []) if d in ops and d not in seen]
      binding = [d for d in deps if abs(d.end_s - current.ready_s) < 1e-3]
      if binding:
        if step.link != "instrument":
          step.link = "dependency"
        nxt = max(binding, key=lambda o: order[o.operation_id])
      elif current.ready_s > EPS and step.link != "instrument":
        step.link = "constraint"
    chain.append(step)
    current = nxt
  chain.reverse()
  if chain:
    chain[0].link = "start" if chain[0].link == "dependency" else chain[0].link
  return chain


def analyse(p: Plan, dependencies: Mapping[str, List[str]], dependency_bound_s: float,
            added: Optional[List[str]] = None) -> tuple:
  """(lane summaries, bottleneck) of a plan."""
  names = {lane.instance: lane.name for lane in p.lanes}
  caused: Dict[str, float] = defaultdict(float)
  for o in p.operations:
    for k, s in o.waited_for.items():
      if k != "priority":
        caused[k] += s
  chain = critical_chain(p, dependencies)
  on_chain: Dict[str, float] = defaultdict(float)
  for step in chain:  # the steps tile the plan; a wait overlaps the step that freed the instrument
    for iid in step.instruments:
      on_chain[iid] += step.end_s - step.start_s
  lanes = [LaneSummary(instance=lane.instance, name=lane.name, busy_s=round(lane.busy_s, 6),
                       utilization=round(lane.utilization, 6), wait_caused_s=round(caused.get(lane.instance, 0.0), 6),
                       critical_s=round(on_chain.get(lane.instance, 0.0), 6), added=lane.instance in (added or []))
           for lane in p.lanes]

  makespan = p.metrics.makespan_s
  if makespan <= EPS:
    return lanes, Bottleneck(limited_by="nothing", summary="nothing to schedule", chain=chain)
  if makespan <= dependency_bound_s * 1.001 + EPS:
    longest = max(chain, key=lambda s: s.end_s - s.start_s, default=None)
    what = f"; its longest step is {longest.operation_id} ({_fmt(longest.end_s - longest.start_s)})" if longest else ""
    return lanes, Bottleneck(
      limited_by="dependencies", critical_s=makespan, chain=chain,
      summary=f"limited by dependencies: {_fmt(makespan)} is as short as the chain of operations that depend on "
              f"each other{what}. More instruments cannot make it shorter; shorter operations can",
    )
  # The plan is longer than its dependencies allow by `excess`; that comes from waiting for
  # instruments on the critical chain. The instrument waited for longest there is the bottleneck.
  excess = makespan - dependency_bound_s
  chain_wait: Dict[str, float] = defaultdict(float)
  for step in chain:
    if step.waited_for:
      chain_wait[step.waited_for] += step.waited_s
  ranked = sorted(lanes, key=lambda lane: (-chain_wait.get(lane.instance, 0.0), -lane.wait_caused_s, -lane.busy_s, lane.instance))
  top = ranked[0] if ranked else None
  if top is None:
    return lanes, Bottleneck(limited_by="nothing", summary="no instruments are used", chain=chain)
  summary = (f"{top.name} limits the plan: it takes {_fmt(excess)} longer than its dependencies allow "
             f"({_fmt(dependency_bound_s)}), mostly waiting for {top.name}")
  if top.wait_caused_s > EPS:
    summary += f" (operations wait {_fmt(top.wait_caused_s)} for it in total)"
  summary += f"; it is busy {top.utilization:.0%} of the time"
  return lanes, Bottleneck(limited_by="instrument", instance=top.instance, name=top.name, utilization=top.utilization,
                           critical_s=top.critical_s, wait_caused_s=top.wait_caused_s, summary=summary, chain=chain)


def evaluate(derived: Derived, definitions: Mapping[str, InstrumentDefinition], scenario_id: Optional[str] = None,
             name: str = "Baseline", source: str = "user", rationale: str = "") -> ScenarioResult:
  """Plan a derived scenario and analyse the plan. Deterministic: same scenario, same result."""
  wf = build_workflow(derived.experiment, derived.layout, definitions)
  p = plan(derived.experiment, derived.layout, definitions, derived.objective, derived.allocation, workflow=wf)
  deps = {n.id: list(n.dependencies) for n in wf.nodes}
  lanes, bottleneck = analyse(p, deps, wf.dependency_bound_s, derived.added)
  issues = list(derived.issues) + [i for i in p.issues if i.severity != Severity.INFO]
  feasible = p.complete and not any(i.severity == Severity.ERROR for i in issues)
  return ScenarioResult(
    scenario_id=scenario_id, name=name, source=source, rationale=rationale, feasible=feasible,
    objective=derived.objective, allocation=derived.allocation, changes=derived.changes, notes=derived.notes,
    issues=issues, added_instruments=derived.added, removed_instruments=derived.removed,
    makespan_s=p.metrics.makespan_s if p.complete else None, lower_bound_s=p.metrics.lower_bound_s,
    total_wait_s=p.metrics.total_wait_s, mean_utilization=p.metrics.mean_utilization,
    lanes=lanes, bottleneck=bottleneck, plan=p,
    failures=[c for c in derived.changes if c.startswith("failure: ") or c.startswith("recovery: ")]
    if derived.failures is not None and derived.failures.injects() else [],
  )
