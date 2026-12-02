"""Scenarios: an experiment plus variations, evaluated on copies.

A scenario never modifies its base experiment or lab. `derive` applies its variation to
in-memory copies, through the same typed changes (labsim.ir.changes) and placement rules
(labsim.twin) that manual edits use, so a scenario is exactly as valid as the edits it stands
for:

  objective, allocation      how the planner and the engine dispatch
  parameters                 protocol parameters (template protocols regenerate operations)
  add_instruments            copies of lab instruments, placed in free space next to the original
  remove_instruments         instruments out of service (roles bound to them are reassigned)
  assignments                role -> instrument
  duration_factors           role -> factor on the estimated duration of its operations
  durations                  operation -> estimated duration in seconds
"""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field

from labsim.failures import FailurePlan, check_plan, describe_plan, describe_recovery
from labsim.ir.changes import ApplyContext, ChangeRejected, apply_changes
from labsim.ir.models import Experiment, schedule_fingerprint
from labsim.ir.validation import Issue, Severity, rank_candidates, role_requirements
from labsim.planning import OBJECTIVES
from labsim.twin.geometry import Box, collides, outside_workspace, rests_on
from labsim.twin.models import InstrumentDefinition, InstrumentInstance, LabLayout, Pose
from labsim.twin.validation import layout_boxes, next_instance_id

ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"


class AddedInstrument(BaseModel):
  model_config = ConfigDict(extra="forbid")
  copy_of: str = Field(pattern=ID_PATTERN, description="Instrument in the base lab to add another one of")
  name: Optional[str] = Field(default=None, max_length=120)


class Variation(BaseModel):
  """What a scenario changes. Empty = the baseline."""

  model_config = ConfigDict(extra="forbid")
  objective: Optional[str] = None
  allocation: Optional[Literal["assigned", "pool"]] = None
  parameters: Dict[str, Any] = Field(default_factory=dict)
  add_instruments: List[AddedInstrument] = Field(default_factory=list, max_length=12)
  remove_instruments: List[str] = Field(default_factory=list, description="Out of service in this scenario")
  assignments: Dict[str, Optional[str]] = Field(default_factory=dict, description="Role id -> instance id")
  duration_factors: Dict[str, float] = Field(default_factory=dict, description="Role id -> factor (0.05 to 20)")
  durations: Dict[str, float] = Field(default_factory=dict, description="Operation id -> seconds")
  failures: Optional[FailurePlan] = Field(default=None, description="Failures injected when the scenario is simulated "
                                                                     "(labsim.failures); plans never assume them")

  def is_empty(self) -> bool:
    return self == Variation()


class Scenario(BaseModel):
  id: str
  experiment_id: str
  name: str = Field(min_length=1, max_length=120)
  description: str = Field(default="", max_length=2000)
  variation: Variation = Field(default_factory=Variation)
  source: Literal["user", "generated", "ai"] = "user"
  rationale: str = Field(default="", description="Why a generated scenario was proposed")
  created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
  updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


def new_scenario_id() -> str:
  return f"scn_{uuid.uuid4().hex[:10]}"


def baseline_dispatch(experiment: Experiment) -> tuple:
  """(objective, allocation) the experiment runs with when nothing else is said: its stored
  schedule's when that is current (what a run would use), else the shortest-time objective."""
  fresh = experiment.schedule is not None and experiment.schedule.fingerprint == schedule_fingerprint(experiment)
  if fresh:
    return experiment.schedule.objective or "makespan", experiment.schedule.allocation
  return "makespan", None


class Derived(BaseModel):
  """A scenario made concrete: the experiment and lab it would run with."""

  model_config = ConfigDict(arbitrary_types_allowed=True)
  experiment: Experiment
  layout: Optional[LabLayout]
  objective: str
  allocation: str
  added: List[str] = Field(default_factory=list, description="Ids of instruments the scenario adds")
  removed: List[str] = Field(default_factory=list)
  changes: List[str] = Field(default_factory=list, description="What the scenario changes, in words")
  notes: List[str] = Field(default_factory=list)
  issues: List[Issue] = Field(default_factory=list)
  failures: Optional[FailurePlan] = None


def _surface_pose(layout: LabLayout, definitions: Mapping[str, InstrumentDefinition],
                  original: InstrumentInstance) -> Optional[Pose]:
  """A free spot for a copy of `original` as close to it as possible, on the same surface (the
  same bench top, or the floor), keeping the workspace's access clearance. Deterministic."""
  definition = definitions[original.definition_id]
  dims = original.effective_dimensions(definition)
  ws = layout.workspace
  boxes = layout_boxes(layout, definitions)
  z = original.pose.z_mm
  surfaces = [b for iid, b in boxes.items() if iid != original.id and abs(b.z1 - z) <= 1.0] if z > 1.0 else []
  step = max(ws.grid_mm, 10.0)
  clearance = ws.min_clearance_mm
  rot = original.pose.rotation_deg
  candidates = []
  nx, ny = int(ws.width_mm // step), int(ws.depth_mm // step)
  for i in range(nx + 1):
    for j in range(ny + 1):
      x, y = i * step, j * step
      candidates.append((math.hypot(x - original.pose.x_mm, y - original.pose.y_mm), x, y))
  candidates.sort()
  for _, x, y in candidates:
    box = Box(x, y, dims.width_mm, dims.depth_mm, rot, z, z + dims.height_mm)
    if outside_workspace(box, ws.width_mm, ws.depth_mm, ws.height_mm):
      continue
    if z > 1.0 and not any(rests_on(box, s) for s in surfaces):
      continue
    padded = Box(x, y, dims.width_mm + 2 * clearance, dims.depth_mm + 2 * clearance, rot, z, z + dims.height_mm)
    if any(collides(padded, other) for other in boxes.values()):
      continue
    return Pose(x_mm=x, y_mm=y, z_mm=z, rotation_deg=rot)
  return None


def _place_copy(layout: LabLayout, definitions: Mapping[str, InstrumentDefinition], original: InstrumentInstance,
                name: Optional[str]) -> InstrumentInstance:
  pose = _surface_pose(layout, definitions, original)
  if pose is None and original.pose.z_mm > 1.0:  # no room on its bench: stand it on the floor nearby
    floor = original.model_copy(update={"pose": original.pose.model_copy(update={"z_mm": 0.0})})
    pose = _surface_pose(layout, definitions, floor)
  if pose is None:
    raise ChangeRejected(f"there is no free place for another {original.name} in {layout.name}")
  base_id = original.id.rstrip("0123456789").rstrip("_") or original.id
  iid = next_instance_id(layout, base_id)
  same = sum(1 for i in layout.instruments if i.definition_id == original.definition_id)
  return InstrumentInstance(
    id=iid, definition_id=original.definition_id, name=name or f"{original.name} ({same + 1})",
    pose=pose, dimensions=original.dimensions, color=original.color, configuration=dict(original.configuration),
  )


def describe(variation: Variation, experiment: Experiment, layout: Optional[LabLayout]) -> List[str]:
  names = {i.id: i.name for i in (layout.instruments if layout else [])}
  roles = {r.id: r.name for r in experiment.instruments}
  out = []
  if variation.objective:
    out.append(f"objective: {variation.objective}")
  if variation.allocation:
    out.append("instrument pool" if variation.allocation == "pool" else "assigned instruments only")
  for k, v in variation.parameters.items():
    out.append(f"{k} = {v}")
  for a in variation.add_instruments:
    out.append(f"+ another {names.get(a.copy_of, a.copy_of)}")
  for iid in variation.remove_instruments:
    out.append(f"- {names.get(iid, iid)} out of service")
  for role, iid in variation.assignments.items():
    out.append(f"{roles.get(role, role)} on {names.get(iid, iid) if iid else 'nothing'}")
  for role, f in variation.duration_factors.items():
    out.append(f"{roles.get(role, role)} {'faster' if f < 1 else 'slower'} (x{f:g})")
  for op, s in variation.durations.items():
    out.append(f"{op} takes {s:g} s")
  if variation.failures is not None and variation.failures.injects():
    labels = {**names, **{r.id: r.name for r in experiment.resources}}
    out += [f"failure: {d}" for d in describe_plan(variation.failures, labels)]
    recovery = describe_recovery(variation.failures.recovery)
    if recovery:
      out.append("recovery: " + ", ".join(recovery))
  return out


def derive(base: Experiment, layout: Optional[LabLayout], definitions: Mapping[str, InstrumentDefinition],
           variation: Variation) -> Derived:
  """Apply a variation to copies of the experiment and its lab. Raises ChangeRejected when the
  variation cannot apply (unknown instruments, roles, operations or parameters)."""
  objective, allocation = baseline_dispatch(base)
  objective = variation.objective or objective
  if objective not in OBJECTIVES:
    raise ChangeRejected(f"unknown objective {objective!r}; choose from {sorted(OBJECTIVES)}")
  notes: List[str] = []
  issues: List[Issue] = []
  derived_layout = layout.model_copy(deep=True) if layout is not None else None
  added: List[str] = []
  if (variation.add_instruments or variation.remove_instruments) and derived_layout is None:
    raise ChangeRejected("the experiment is not bound to a lab, so instruments cannot be added or removed")

  if derived_layout is not None:
    known = {i.id: i for i in derived_layout.instruments}
    for iid in variation.remove_instruments:
      if iid not in known:
        raise ChangeRejected(f"{iid!r} is not an instrument in {derived_layout.name}")
      known[iid].available = False
    for a in variation.add_instruments:
      original = known.get(a.copy_of)
      if original is None:
        raise ChangeRejected(f"{a.copy_of!r} is not an instrument in {derived_layout.name}")
      if original.definition_id not in definitions:
        raise ChangeRejected(f"{original.name} has no known definition, so it cannot be copied")
      copy = _place_copy(derived_layout, definitions, original, a.name)
      derived_layout.instruments.append(copy)
      added.append(copy.id)

  # Experiment changes, in the order the IR needs: parameters regenerate operations, then roles,
  # then durations of the (regenerated) operations.
  changes: List[Dict[str, Any]] = []
  if variation.parameters:
    changes.append({"type": "set_parameters", "values": dict(variation.parameters)})
  roles = {r.id for r in base.instruments}
  for role, iid in variation.assignments.items():
    if role not in roles:
      raise ChangeRejected(f"the experiment has no instrument role {role!r}")
    changes.append({"type": "assign_instrument", "role": role, "instance_id": iid})
  ctx = ApplyContext(layout=derived_layout, definitions=dict(definitions))
  experiment, more = apply_changes(base, changes, ctx) if changes else (base.model_copy(deep=True), [])
  notes += [n for n in more if "detached" not in n]

  # Roles bound to an instrument taken out of service move to the next capable one.
  if variation.remove_instruments and derived_layout is not None:
    needs = role_requirements(experiment)
    reassign = []
    for role in experiment.instruments:
      if role.assigned_instance in variation.remove_instruments and role.id not in variation.assignments:
        caps, types = needs[role.id]
        candidates = rank_candidates(derived_layout, definitions, caps, types)
        reassign.append({"type": "assign_instrument", "role": role.id, "instance_id": candidates[0] if candidates else None})
        if candidates:
          notes.append(f"{role.name} moves to {derived_layout.instrument(candidates[0]).name}")
        else:
          issues.append(Issue(severity=Severity.ERROR, code="no_instrument",
                              message=f"no instrument in service can be the {role.name} "
                                      f"({', '.join(sorted(caps)) or 'its operations'})"))
    if reassign:
      experiment, _ = apply_changes(experiment, reassign, ctx)

  op_changes = []
  ops = {op.id: op for op in experiment.operations}
  for role, factor in variation.duration_factors.items():
    if role not in roles:
      raise ChangeRejected(f"the experiment has no instrument role {role!r}")
    if not 0.05 <= factor <= 20:
      raise ChangeRejected(f"duration factor {factor:g} for {role} is outside 0.05 to 20")
    for op in experiment.operations:
      if op.instrument == role and op.estimated_duration_s is not None and op.id not in variation.durations:
        op_changes.append({"type": "update_operation", "id": op.id,
                           "fields": {"estimated_duration_s": round(op.estimated_duration_s * factor, 6)}})
  for op_id, seconds in variation.durations.items():
    if op_id not in ops:
      raise ChangeRejected(f"the experiment has no operation {op_id!r}")
    if seconds < 0:
      raise ChangeRejected(f"{op_id}: a duration cannot be negative")
    op_changes.append({"type": "update_operation", "id": op_id, "fields": {"estimated_duration_s": float(seconds)}})
  if op_changes:
    experiment, _ = apply_changes(experiment, op_changes, ctx)

  for role in experiment.instruments:
    if role.assigned_instance and derived_layout is not None:
      inst = next((i for i in derived_layout.instruments if i.id == role.assigned_instance), None)
      if inst is not None and not inst.available and role.id in variation.assignments:
        issues.append(Issue(severity=Severity.ERROR, code="no_instrument",
                            message=f"{role.name} is assigned to {inst.name}, which is out of service"))

  # Setup operations (pre-heating, cooling) prepare the one instrument their role is bound to;
  # an added copy starts without them, so plates there may take longer than planned.
  for iid, a in zip(added, variation.add_instruments):
    bound = {r.id for r in experiment.instruments if r.assigned_instance == a.copy_of}
    setup = [op for op in experiment.operations if op.instrument in bound and op.type.value in ("heat", "cool")]
    if setup:
      copy = derived_layout.instrument(iid)
      issues.append(Issue(severity=Severity.WARNING, code="setup_not_repeated", operation_ids=[o.id for o in setup],
                          message=f"{', '.join(o.id for o in setup)} prepares only {known[a.copy_of].name}; {copy.name} "
                                  "starts without it, so plates there may take longer than planned (simulate to check)"))

  if variation.allocation:
    allocation = variation.allocation
  elif added:  # an added instrument only helps if plates may use it
    allocation = "pool"
    notes.append("instruments added: plates are spread over every capable instrument (instrument pool)")
  allocation = allocation or ("pool" if objective == "balance" else "assigned")
  failures = variation.failures if variation.failures is not None and variation.failures.injects() else None
  if variation.failures is not None:
    problems = check_plan(variation.failures, experiment, derived_layout)
    if problems:
      raise ChangeRejected("the failure plan does not fit: " + "; ".join(problems))
    if failures is not None:
      notes.append("failures happen only when the scenario is simulated: its plan is the plan without them")

  # The schedule stored in the base belongs to the base; the scenario is planned afresh.
  experiment = experiment.model_copy(update={"schedule": None})
  return Derived(experiment=experiment, layout=derived_layout, objective=objective, allocation=allocation,
                 added=added, removed=list(variation.remove_instruments),
                 changes=describe(variation, base, derived_layout or layout), notes=notes, issues=issues,
                 failures=variation.failures)
