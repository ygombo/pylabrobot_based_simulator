"""Comparing scenarios with their baseline, generating improvement scenarios from the
bottleneck, and comparing two recordings of what actually ran."""

from __future__ import annotations

from typing import Dict, List, Literal, Mapping, Optional

from pydantic import BaseModel, Field

from labsim.failures import FailurePlan, InstrumentFailure, RecoveryPolicy
from labsim.ir.changes import ChangeRejected
from labsim.ir.models import Experiment
from labsim.ir.validation import rank_candidates, role_requirements
from labsim.planning import OBJECTIVES
from labsim.twin.models import InstrumentDefinition, LabLayout
from labsim.whatif.analysis import ScenarioResult, _fmt, evaluate
from labsim.whatif.scenario import AddedInstrument, Scenario, Variation, derive

EPS = 1e-6


class ScenarioComparison(BaseModel):
  experiment_id: str
  version: int
  baseline: ScenarioResult
  scenarios: List[ScenarioResult]
  recommended: Optional[str] = Field(description="Scenario id of the best feasible alternative, None if none beats the baseline")
  reason: str


def _pct(ratio: float) -> str:
  return f"{ratio:.1%}" if abs(ratio) < 0.1 else f"{ratio:.0%}"


def _with_delta(result: ScenarioResult, baseline: ScenarioResult) -> ScenarioResult:
  if result.makespan_s is not None and baseline.makespan_s:
    result.delta_s = round(result.makespan_s - baseline.makespan_s, 6)
    result.delta_ratio = round(result.delta_s / baseline.makespan_s, 6)
  return result


def evaluate_scenario(base: Experiment, layout: Optional[LabLayout], definitions: Mapping[str, InstrumentDefinition],
                      scenario: Scenario) -> ScenarioResult:
  derived = derive(base, layout, definitions, scenario.variation)
  return evaluate(derived, definitions, scenario.id, scenario.name, scenario.source, scenario.rationale)


def compare_scenarios(base: Experiment, layout: Optional[LabLayout], definitions: Mapping[str, InstrumentDefinition],
                      scenarios: List[Scenario]) -> ScenarioComparison:
  """Plan the baseline and every scenario. A scenario that no longer applies (say an operation
  it changes was removed) is reported as infeasible with the reason, not dropped."""
  baseline = evaluate(derive(base, layout, definitions, Variation()), definitions)
  results = []
  for s in scenarios:
    try:
      results.append(_with_delta(evaluate_scenario(base, layout, definitions, s), baseline))
    except (ChangeRejected, ValueError) as e:
      results.append(_unusable(s, str(e), baseline))
  best = _best(results, baseline)
  if best is None:
    reason = "no scenario is shorter than the baseline" if results else "no scenarios yet"
  else:
    reason = (f"{best.name} finishes in {_fmt(best.makespan_s)}, {_fmt(-best.delta_s)} "
              f"({_pct(-best.delta_ratio)}) sooner than the baseline")
  return ScenarioComparison(experiment_id=base.id, version=base.version, baseline=baseline, scenarios=results,
                            recommended=best.scenario_id if best else None, reason=reason)


def _best(results: List[ScenarioResult], baseline: ScenarioResult) -> Optional[ScenarioResult]:
  # Scenarios with failures are stress tests, not improvements.
  better = [r for r in results if r.feasible and not r.failures and r.makespan_s is not None
            and r.delta_s is not None and r.delta_s < -0.5]
  if not better:
    return None
  # Shortest, then least waiting, then the fewest added instruments (the cheapest change).
  return min(better, key=lambda r: (round(r.makespan_s, 3), round(r.total_wait_s, 3), len(r.added_instruments), r.name))


def _unusable(s: Scenario, message: str, baseline: ScenarioResult) -> ScenarioResult:
  from labsim.ir.validation import Issue, Severity
  from labsim.whatif.analysis import Bottleneck
  return ScenarioResult(
    scenario_id=s.id, name=s.name, source=s.source, rationale=s.rationale, feasible=False,
    objective=s.variation.objective or baseline.objective, allocation=s.variation.allocation or baseline.allocation,
    changes=[], notes=[], issues=[Issue(severity=Severity.ERROR, code="scenario_invalid", message=message)],
    added_instruments=[], removed_instruments=[], makespan_s=None, lower_bound_s=0.0, total_wait_s=0.0,
    mean_utilization=0.0, lanes=[], bottleneck=Bottleneck(limited_by="nothing", summary=message),
    plan=baseline.plan.model_copy(update={"operations": [], "lanes": [], "complete": False}),
  )


# Generated scenarios.

class Suggestion(BaseModel):
  scenario: Scenario
  result: ScenarioResult
  gain_s: float = Field(description="Baseline makespan minus the scenario's (positive = faster)")
  helps: bool
  kind: Literal["improvement", "risk"] = Field(default="improvement", description="risk: a failure to simulate, "
                                                                                  "to see what it costs and what recovery saves")


RISK_DOWNTIME_S = 1800.0


def attach_simulation_deltas(comparison: ScenarioComparison) -> ScenarioComparison:
  """Simulated makespans relative to the baseline's simulation (what failures cost)."""
  base = comparison.baseline.simulated
  for r in comparison.scenarios:
    if r.simulated is not None and base is not None and r.simulated.makespan_s is not None and base.makespan_s is not None:
      r.simulated.vs_baseline_s = round(r.simulated.makespan_s - base.makespan_s, 6)
  return comparison


def _risk_time(baseline: ScenarioResult, instance: str) -> Optional[float]:
  """Halfway into the bottleneck's longest planned operation: a failure there costs the most."""
  lane = next((l for l in baseline.plan.lanes if l.instance == instance), None)
  if lane is None or not lane.busy:
    return None
  longest = max(lane.busy, key=lambda i: (i.end_s - i.start_s, -i.start_s))
  return round((longest.start_s + longest.end_s) / 2, 1)


class Suggestions(BaseModel):
  experiment_id: str
  version: int
  baseline: ScenarioResult
  suggestions: List[Suggestion]
  summary: str


def suggest(base: Experiment, layout: Optional[LabLayout], definitions: Mapping[str, InstrumentDefinition],
            existing: Optional[List[Scenario]] = None) -> Suggestions:
  """Scenarios aimed at the baseline's bottleneck, each planned so its gain is known:

    another instrument like the bottleneck (with plates spread over both)
    sharing the bottleneck's work with capable instruments the lab already has
    the other dispatch objectives

  Only changes the platform can make are generated; nothing is stored."""
  baseline = evaluate(derive(base, layout, definitions, Variation()), definitions)
  candidates: List[tuple] = []
  b = baseline.bottleneck
  names = {i.id: i for i in (layout.instruments if layout else [])}
  if b.limited_by == "instrument" and b.instance in names:
    inst = names[b.instance]
    definition = definitions.get(inst.definition_id)
    candidates.append((
      f"Another {inst.name}",
      Variation(add_instruments=[AddedInstrument(copy_of=inst.id)], allocation="pool"),
      f"{b.summary}. A second {definition.name if definition else inst.name} lets plates use either.",
    ))
    # Capable instruments already in the lab that the assigned allocation leaves idle.
    needs = role_requirements(base)
    roles = [r for r in base.instruments if r.assigned_instance == inst.id]
    spare = sorted({c for r in roles for c in rank_candidates(layout, definitions, *needs[r.id]) if c != inst.id})
    if spare and baseline.allocation != "pool":
      candidates.append((
        "Share the work (instrument pool)", Variation(allocation="pool"),
        f"{b.summary}. {', '.join(names[c].name for c in spare)} can do the same work and would share it.",
      ))
  for objective in OBJECTIVES:
    if objective != baseline.objective:
      candidates.append((f"Objective: {objective}", Variation(objective=objective),
                         f"Dispatch by another rule ({OBJECTIVES[objective]})."))
  # Risks: the bottleneck failing where it hurts most, without and with recovery.
  risks: List[tuple] = []
  if b.limited_by == "instrument" and b.instance in names:
    at = _risk_time(baseline, b.instance)
    if at is not None:
      down = InstrumentFailure(instance=b.instance, at_s=at, duration_s=RISK_DOWNTIME_S, reason="what-if: bottleneck failure")
      inst = names[b.instance]
      why = (f"{inst.name} is the bottleneck; it fails at {_fmt(at)}, halfway through its longest operation, "
             f"and is repaired after {_fmt(RISK_DOWNTIME_S)}. Simulate it to see what the failure costs.")
      risks.append((f"Risk: {inst.name} down {_fmt(RISK_DOWNTIME_S)}", Variation(failures=FailurePlan(failures=[down])), why))
      risks.append((f"Risk: {inst.name} down {_fmt(RISK_DOWNTIME_S)}, with recovery",
                    Variation(failures=FailurePlan(failures=[down], recovery=RecoveryPolicy(
                      retries=1, retry_delay_s=60, switch_instrument=True, replenish_after_s=600))),
                    why + " Recovery: retry once after a minute, use another capable instrument while it is down, "
                          "replenish what runs out."))

  taken = [s.variation for s in (existing or [])]
  out = []
  for kind, items in (("improvement", candidates), ("risk", risks)):
    for name, variation, why in items:
      if variation in taken:
        continue
      scenario = Scenario(id=f"gen_{len(out) + 1}", experiment_id=base.id, name=name, variation=variation,
                          source="generated", rationale=why)
      try:
        result = _with_delta(evaluate_scenario(base, layout, definitions, scenario), baseline)
      except (ChangeRejected, ValueError):
        continue
      gain = -(result.delta_s or 0.0) if result.makespan_s is not None and kind == "improvement" else 0.0
      out.append(Suggestion(scenario=scenario, result=result, gain_s=round(gain, 6), kind=kind,
                            helps=kind == "improvement" and result.feasible and gain > 0.5))
  out.sort(key=lambda s: (s.kind == "risk", not s.helps, -s.gain_s, s.scenario.name))
  helpful = [s for s in out if s.helps]
  if helpful:
    top = helpful[0]
    summary = (f"{top.scenario.name} saves {_fmt(top.gain_s)} ({_pct(top.gain_s / baseline.makespan_s)}): "
               f"{_fmt(baseline.makespan_s)} -> {_fmt(top.result.makespan_s)}")
    if any(i.severity == "warning" for i in top.result.issues):
      summary += "; it has warnings, so simulate it before relying on it"
  elif b.limited_by == "dependencies":
    summary = b.summary
  else:
    summary = "none of the generated scenarios is shorter than the baseline"
  return Suggestions(experiment_id=base.id, version=base.version, baseline=baseline, suggestions=out, summary=summary)


# Recordings.

class RecordingSide(BaseModel):
  recording_id: str
  name: str
  experiment_id: str
  experiment_version: int
  scenario: Optional[str] = None
  objective: str
  status: str
  duration_s: float
  planned_s: Optional[float]
  events: int
  total_wait_s: float
  failed: int
  injected: List[str] = Field(default_factory=list, description="Failures injected into the run")
  retried: int = 0
  downtime_s: float = 0.0
  instruments: Dict[str, Dict[str, float]] = Field(description="instance -> {busy_s, utilization}")
  gantt: Dict = Field(description="The timeline in the shape the Gantt view draws")


class OperationDelta(BaseModel):
  operation_id: str
  description: str = ""
  group: Optional[str] = None
  a_start_s: Optional[float] = None
  b_start_s: Optional[float] = None
  a_duration_s: Optional[float] = None
  b_duration_s: Optional[float] = None
  a_waited_s: float = 0.0
  b_waited_s: float = 0.0
  a_status: str = "missing"
  b_status: str = "missing"
  start_delta_s: Optional[float] = None
  duration_delta_s: Optional[float] = None


class InstrumentDelta(BaseModel):
  instance: str
  name: str
  a_busy_s: Optional[float] = None
  b_busy_s: Optional[float] = None
  a_utilization: Optional[float] = None
  b_utilization: Optional[float] = None


class RecordingComparison(BaseModel):
  a: RecordingSide
  b: RecordingSide
  same_experiment: bool
  duration_delta_s: float
  wait_delta_s: float
  operations: List[OperationDelta]
  instruments: List[InstrumentDelta]
  first_divergence: Optional[str] = Field(description="First operation (by start in A) whose start or duration differs")
  summary: str


def _side(session) -> RecordingSide:
  tl = session.timeline()
  meta = session.metadata
  config = session.config
  duration = max(tl.duration_s, 1e-9)
  names = {i.id: i.name for i in tl.instruments}
  ops = {o.id: o for o in tl.operations}
  lanes = []
  for lane in tl.lanes:
    holds = [{"start_s": h.start_s, "end_s": h.end_s, "labware": h.labware} for h in tl.holds
             if h.instance == lane.instance and lane.kind != "liquid_handler"]
    lanes.append({"instance": lane.instance, "name": lane.name, "roles": [], "capacity": None,
                  "busy": [{"start_s": i.start_s, "end_s": i.end_s, "operation_id": i.op, "status": i.status,
                            "group": ops[i.op].group if i.op in ops else None} for i in lane.intervals],
                  "holds": holds, "utilization": lane.busy_s / duration,
                  "down": [{"start_s": d.start_s, "end_s": d.end_s, "reason": d.reason} for d in tl.downtime
                           if d.instance == lane.instance]})
  operations = [{"operation_id": o.id, "group": o.group, "description": o.description, "start_s": o.start_s,
                 "end_s": o.end_s, "ready_s": o.ready_s if o.ready_s is not None else o.start_s,
                 "waited_s": o.waited_s, "explanation": o.error or "", "status": o.status if o.status != "done" else ""}
                for o in tl.operations if o.start_s is not None and o.end_s is not None]
  plate_wait: Dict[str, float] = {}
  for o in tl.operations:
    if o.group:
      plate_wait[o.group] = plate_wait.get(o.group, 0.0) + o.waited_s
  scenario = getattr(config, "scenario", None) or {}
  return RecordingSide(
    recording_id=tl.recording_id, name=meta.experiment_name,
    experiment_id=meta.experiment_id, experiment_version=meta.experiment_version, scenario=scenario.get("name"),
    objective=meta.objective, status=tl.status, duration_s=tl.duration_s, planned_s=tl.planned_s, events=tl.events,
    total_wait_s=round(sum(o.waited_s for o in tl.operations), 6),
    failed=sum(1 for o in tl.operations if o.status == "failed"),
    injected=list(tl.injected), retried=sum(1 for o in tl.operations if o.attempts),
    downtime_s=round(sum(d.end_s - d.start_s for d in tl.downtime), 6),
    instruments={lane.instance: {"busy_s": lane.busy_s, "utilization": lane.busy_s / duration} for lane in tl.lanes},
    gantt={"lanes": lanes, "operations": operations,
           "metrics": {"makespan_s": tl.duration_s, "lower_bound_s": tl.planned_s, "plate_wait_s": plate_wait},
           "names": names},
  )


def compare_recordings(a, b) -> RecordingComparison:
  """Two playback sessions (labsim.playback) side by side: what ran, for how long, on what."""
  sa, sb = _side(a), _side(b)
  ta, tb = a.timeline(), b.timeline()
  oa, ob = {o.id: o for o in ta.operations}, {o.id: o for o in tb.operations}
  ids = [o.id for o in sorted(ta.operations, key=lambda o: (o.start_s if o.start_s is not None else float("inf")))]
  ids += [o.id for o in tb.operations if o.id not in oa]
  ops = []
  first = None
  for op_id in ids:
    x, y = oa.get(op_id), ob.get(op_id)
    d = OperationDelta(operation_id=op_id, description=(x or y).description, group=(x or y).group)
    if x is not None:
      d.a_start_s, d.a_waited_s, d.a_status = x.start_s, x.waited_s, x.status
      d.a_duration_s = (x.end_s - x.start_s) if x.start_s is not None and x.end_s is not None else None
    if y is not None:
      d.b_start_s, d.b_waited_s, d.b_status = y.start_s, y.waited_s, y.status
      d.b_duration_s = (y.end_s - y.start_s) if y.start_s is not None and y.end_s is not None else None
    if d.a_start_s is not None and d.b_start_s is not None:
      d.start_delta_s = round(d.b_start_s - d.a_start_s, 6)
    if d.a_duration_s is not None and d.b_duration_s is not None:
      d.duration_delta_s = round(d.b_duration_s - d.a_duration_s, 6)
    differs = (d.a_status != d.b_status or abs(d.start_delta_s or 0.0) > 0.5 or abs(d.duration_delta_s or 0.0) > 0.5
               or d.start_delta_s is None)
    if first is None and differs:
      first = op_id
    ops.append(d)
  names = {**{i.id: i.name for i in tb.instruments}, **{i.id: i.name for i in ta.instruments}}
  instances = list(dict.fromkeys([lane.instance for lane in ta.lanes] + [lane.instance for lane in tb.lanes]))
  instruments = []
  for iid in instances:
    ia, ib = sa.instruments.get(iid), sb.instruments.get(iid)
    instruments.append(InstrumentDelta(
      instance=iid, name=names.get(iid, iid), a_busy_s=ia["busy_s"] if ia else None, b_busy_s=ib["busy_s"] if ib else None,
      a_utilization=ia["utilization"] if ia else None, b_utilization=ib["utilization"] if ib else None))
  delta = round(sb.duration_s - sa.duration_s, 6)
  if abs(delta) < 0.5:
    summary = f"both take {_fmt(sa.duration_s)}"
  else:
    summary = f"B {'finishes' if delta < 0 else 'takes'} {_fmt(abs(delta))} {'sooner' if delta < 0 else 'longer'} than A ({_fmt(sb.duration_s)} vs {_fmt(sa.duration_s)})"
  if first is None:
    summary += "; every operation starts and lasts the same"
  else:
    summary += f"; they first differ at {first}"
  for side, label in ((sa, "A"), (sb, "B")):
    if side.injected:
      summary += f"; {label} had {len(side.injected)} injected failure{'s' if len(side.injected) > 1 else ''}"
      if side.failed:
        summary += f" ({side.failed} operation{'s' if side.failed > 1 else ''} failed)"
  return RecordingComparison(
    a=sa, b=sb, same_experiment=sa.experiment_id == sb.experiment_id, duration_delta_s=delta,
    wait_delta_s=round(sb.total_wait_s - sa.total_wait_s, 6), operations=ops, instruments=instruments,
    first_divergence=first, summary=summary,
  )
