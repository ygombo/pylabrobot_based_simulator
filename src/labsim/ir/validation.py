"""Semantic validation of an Experiment IR.

Schema validation (types, ranges, well syntax, unique ids) happens when the pydantic model is
built. This module checks what a schema cannot:

  integrity   references between operations, roles and resources; dependency cycles; wells that
              do not exist on the labware. Changes that break integrity are refused.
  resources   a per-well volume ledger (enough liquid, no overflow), tip use and tip capacity.
  completeness missing parameters, assumptions and AI recommendations still to confirm.
  lab         every role bound to an available instance that has the capabilities, supports the
              operation types, and whose operating limits contain the parameters.

Problems are reported, not raised: an experiment is often incomplete while it is being designed.
"""

from __future__ import annotations

from collections import defaultdict
from enum import Enum
from typing import Dict, Iterable, List, Mapping, Optional, Set, Tuple

from pydantic import BaseModel, Field

from labsim.ir.labware import LABWARE_TYPES, LabwareType, parse_wells
from labsim.ir.models import (
  LABWARE_KINDS,
  LIQUID_KINDS,
  DetectParams,
  DispenseParams,
  Experiment,
  IncubateParams,
  MixParams,
  Operation,
  ResourceKind,
  Source,
  TransferParams,
  WellRef,
)
from labsim.twin.models import (
  InstrumentDefinition,
  InstrumentState,
  LabLayout,
  OperationType,
)


class Severity(str, Enum):
  ERROR = "error"
  WARNING = "warning"
  INFO = "info"


# Codes that mean the experiment is internally inconsistent. The change layer refuses changes
# that introduce them.
INTEGRITY_CODES = {"unknown_reference", "circular_dependency", "invalid_wells", "wrong_resource_kind"}


class Issue(BaseModel):
  severity: Severity
  code: str
  message: str
  operation_ids: List[str] = Field(default_factory=list)
  resource_ids: List[str] = Field(default_factory=list)
  roles: List[str] = Field(default_factory=list)
  instrument_ids: List[str] = Field(default_factory=list)


class RoleBinding(BaseModel):
  role: str
  required_capabilities: List[str]
  operation_types: List[str]
  assigned_instance: Optional[str]
  candidates: List[str]  # capable, available lab instances, best first


class ExperimentReport(BaseModel):
  ok: bool  # no errors
  issues: List[Issue]
  bindings: List[RoleBinding] = Field(default_factory=list)  # filled when a lab is given

  @property
  def errors(self) -> List[Issue]:
    return [i for i in self.issues if i.severity == Severity.ERROR]

  def codes(self, severity: Optional[Severity] = None) -> List[str]:
    return sorted(i.code for i in self.issues if severity is None or i.severity == severity)


# Capabilities each operation needs from its instrument.

BASE_CAPABILITIES: Dict[OperationType, Set[str]] = {
  OperationType.TRANSFER: {"pipetting"},
  OperationType.ASPIRATE: {"pipetting"},
  OperationType.MIX: {"pipetting"},
  OperationType.DISPENSE: {"liquid_handling"},
  OperationType.WASH: {"plate_wash"},
  OperationType.SHAKE: {"shaking"},
  OperationType.HEAT: {"temperature_control"},
  OperationType.COOL: {"temperature_control"},
  OperationType.CENTRIFUGE: {"centrifugation"},
  OperationType.STORE: {"plate_storage"},
  OperationType.SEAL: {"plate_seal"},
  OperationType.PEEL: {"plate_peel"},
  OperationType.MOVE_LABWARE: {"plate_transport"},
}


def required_capabilities(op: Operation) -> Set[str]:
  caps = set(BASE_CAPABILITIES.get(op.type, set())) | set(op.requirements)
  params = op.parameters
  if op.type == OperationType.INCUBATE:
    if params.get("temperature_c") is not None:
      caps.add("temperature_control")
    if params.get("shake_rpm"):
      caps.add("shaking")
    if params.get("co2_percent") is not None:
      caps.add("co2_control")
  if op.type == OperationType.DETECT:
    caps.add(params["mode"])
  return caps


def role_requirements(experiment: Experiment) -> Dict[str, Tuple[Set[str], Set[str]]]:
  """role id -> (capabilities needed, operation types it performs)."""
  needs: Dict[str, Tuple[Set[str], Set[str]]] = {
    role.id: (set(role.capabilities), set()) for role in experiment.instruments
  }
  for op in experiment.operations:
    if op.instrument in needs:
      needs[op.instrument][0].update(required_capabilities(op))
      needs[op.instrument][1].add(op.type.value)
  return needs


# Helpers.

def labware_refs(op: Operation) -> List[Tuple[str, Optional[str], str]]:
  """(resource id, wells or None, what) for every labware the operation names."""
  p = op.typed_parameters()
  refs: List[Tuple[str, Optional[str], str]] = []
  if isinstance(p, TransferParams):
    refs.append((p.source.labware, p.source.wells, "source"))
    refs += [(s.destination.labware, s.destination.wells, "destination") for s in p.steps]
    if p.tips:
      refs.append((p.tips.labware, p.tips.wells, "tips"))
  elif isinstance(p, MixParams):
    refs.append((p.wells.labware, p.wells.wells, "wells"))
    if p.tips:
      refs.append((p.tips.labware, p.tips.wells, "tips"))
  else:
    for field in ("source", "destination", "tips"):
      ref = getattr(p, field, None)
      if isinstance(ref, WellRef):
        refs.append((ref.labware, ref.wells, field))
    labware = getattr(p, "labware", None)
    if isinstance(labware, str):
      refs.append((labware, getattr(p, "wells", None), "labware"))
  return refs


def _find_cycle(experiment: Experiment) -> Optional[List[str]]:
  graph = {op.id: [d for d in op.dependencies] for op in experiment.operations}
  state: Dict[str, int] = {}
  stack: List[str] = []

  def visit(node: str) -> Optional[List[str]]:
    state[node] = 1
    stack.append(node)
    for dep in graph.get(node, []):
      if dep not in graph:
        continue
      if state.get(dep) == 1:
        return stack[stack.index(dep):] + [dep]
      if state.get(dep) is None:
        found = visit(dep)
        if found:
          return found
    stack.pop()
    state[node] = 2
    return None

  for op_id in graph:
    if state.get(op_id) is None:
      found = visit(op_id)
      if found:
        return found
  return None


def _limit_values(op: Operation) -> Dict[str, List[float]]:
  """Parameter values to compare with an instrument's operating limits."""
  p = op.typed_parameters()
  values: Dict[str, List[float]] = defaultdict(list)
  if isinstance(p, TransferParams):
    values["volume_ul"] += [s.volume_ul for s in p.steps]
  for key in ("volume_ul", "temperature_c", "shake_rpm", "co2_percent", "humidity_percent",
              "speed_g", "wavelength_nm", "excitation_nm", "emission_nm"):
    value = getattr(p, key, None)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and (
      key != "shake_rpm" or value > 0
    ):
      values[key].append(float(value))
  return values


# The validator.

class _Checker:
  def __init__(self, experiment: Experiment) -> None:
    self.x = experiment
    self.issues: List[Issue] = []
    self.resources = {r.id: r for r in experiment.resources}
    self.roles = {r.id: r for r in experiment.instruments}
    self.op_ids = {op.id for op in experiment.operations}

  def add(self, severity: Severity, code: str, message: str, **refs: Iterable[str]) -> None:
    self.issues.append(Issue(severity=severity, code=code, message=message,
                             **{k: list(v) for k, v in refs.items()}))

  def labware_type(self, resource_id: str) -> Optional[LabwareType]:
    resource = self.resources.get(resource_id)
    return LABWARE_TYPES.get(resource.labware_type) if resource and resource.labware_type else None

  # Integrity.

  def integrity(self) -> None:
    for op in self.x.operations:
      for dep in op.dependencies:
        if dep == op.id or dep not in self.op_ids:
          self.add(Severity.ERROR, "unknown_reference",
                   f"{op.id} depends on {'itself' if dep == op.id else repr(dep)}, which is not an operation",
                   operation_ids=[op.id])
      if op.instrument is not None and op.instrument not in self.roles:
        self.add(Severity.ERROR, "unknown_reference",
                 f"{op.id} runs on role {op.instrument!r}, which the experiment does not define",
                 operation_ids=[op.id])
      for rid in op.inputs + op.outputs:
        if rid not in self.resources:
          self.add(Severity.ERROR, "unknown_reference", f"{op.id} lists unknown resource {rid!r}",
                   operation_ids=[op.id])
      for rid, wells, what in labware_refs(op):
        resource = self.resources.get(rid)
        if resource is None:
          self.add(Severity.ERROR, "unknown_reference", f"{op.id}: {what} {rid!r} is not a resource",
                   operation_ids=[op.id])
          continue
        if resource.kind not in LABWARE_KINDS:
          self.add(Severity.ERROR, "wrong_resource_kind",
                   f"{op.id}: {what} {rid!r} is a {resource.kind.value}, not labware",
                   operation_ids=[op.id], resource_ids=[rid])
          continue
        if what == "tips" and resource.kind != ResourceKind.TIP_RACK:
          self.add(Severity.ERROR, "wrong_resource_kind", f"{op.id}: tips must come from a tip rack",
                   operation_ids=[op.id], resource_ids=[rid])
        if what != "tips" and resource.kind == ResourceKind.TIP_RACK:
          self.add(Severity.ERROR, "wrong_resource_kind", f"{op.id}: {what} {rid!r} is a tip rack",
                   operation_ids=[op.id], resource_ids=[rid])
        if wells:
          try:
            parse_wells(wells, self.labware_type(rid))
          except ValueError as e:
            self.add(Severity.ERROR, "invalid_wells", f"{op.id}: {e}", operation_ids=[op.id],
                     resource_ids=[rid])
      if op.type == OperationType.MOVE_LABWARE:
        dest = op.parameters["destination"]
        if dest != "home" and dest not in self.roles:
          self.add(Severity.ERROR, "unknown_reference",
                   f"{op.id} moves to {dest!r}, which is neither a role nor 'home'",
                   operation_ids=[op.id])
      liquid = op.parameters.get("liquid")
      if liquid is not None and (liquid not in self.resources or self.resources[liquid].kind not in LIQUID_KINDS):
        self.add(Severity.ERROR, "unknown_reference", f"{op.id}: liquid {liquid!r} is not a reagent or sample",
                 operation_ids=[op.id])
    for resource in self.x.resources:
      if resource.location is not None and resource.location not in self.roles:
        self.add(Severity.ERROR, "unknown_reference",
                 f"{resource.id} starts on role {resource.location!r}, which is not defined",
                 resource_ids=[resource.id])
      if resource.container is not None:
        holder = self.resources.get(resource.container.labware)
        if holder is None or holder.kind not in (ResourceKind.PLATE, ResourceKind.RESERVOIR):
          self.add(Severity.ERROR, "unknown_reference",
                   f"{resource.id} sits in {resource.container.labware!r}, which is not a plate or reservoir",
                   resource_ids=[resource.id])
        else:
          try:
            parse_wells(resource.container.wells, self.labware_type(holder.id))
          except ValueError as e:
            self.add(Severity.ERROR, "invalid_wells", f"{resource.id}: {e}", resource_ids=[resource.id])
    cycle = _find_cycle(self.x)
    if cycle:
      self.add(Severity.ERROR, "circular_dependency",
               "operations depend on each other in a circle: " + " -> ".join(cycle),
               operation_ids=cycle[:-1])

  # Resources: volumes and tips (independent of order; ordered checks come with the workflow engine).

  def ledger(self) -> None:
    if any(i.code in INTEGRITY_CODES for i in self.issues):
      return  # references are broken; the numbers would be meaningless
    volume: Dict[Tuple[str, str], float] = defaultdict(float)  # (labware, well) -> uL
    drawn: Dict[Tuple[str, str], float] = defaultdict(float)
    filled: Dict[Tuple[str, str], float] = defaultdict(float)
    for r in self.x.resources:
      if r.kind in LIQUID_KINDS and r.container is not None:
        for w in parse_wells(r.container.wells):
          volume[(r.container.labware, w)] += r.volume_ul_per_well or 0.0
    initial = dict(volume)

    tips_used: Dict[Tuple[str, str], str] = {}
    for op in self.x.operations:
      p = op.typed_parameters()
      if isinstance(p, TransferParams):
        source = parse_wells(p.source.wells)
        channels = None
        for step in p.steps:
          dest = parse_wells(step.destination.wells)
          if len(source) not in (1, len(dest)):
            self.add(Severity.ERROR, "channel_mismatch",
                     f"{op.id}: {len(source)} source wells cannot feed {len(dest)} destination wells",
                     operation_ids=[op.id])
            return
          channels = channels or len(dest)
          for i, w in enumerate(dest):
            src = source[0] if len(source) == 1 else source[i]
            drawn[(p.source.labware, src)] += step.volume_ul
            filled[(step.destination.labware, w)] += step.volume_ul
        if p.tips:
          tips = parse_wells(p.tips.wells)
          per_step = p.change_tips == "per_step"
          expected = (channels or 0) * (len(p.steps) if per_step else 1)
          if len(tips) != expected:
            self.add(Severity.ERROR, "tip_count",
                     f"{op.id}: needs {expected} tips ({channels} channels"
                     f"{f' x {len(p.steps)} steps' if per_step else ''}) but names {len(tips)}",
                     operation_ids=[op.id], resource_ids=[p.tips.labware])
          for t in tips:
            key = (p.tips.labware, t)
            if key in tips_used:
              self.add(Severity.ERROR, "tip_reuse",
                       f"tip {p.tips.labware} {t} is used by both {tips_used[key]} and {op.id}",
                       operation_ids=[tips_used[key], op.id], resource_ids=[p.tips.labware])
              break
            tips_used[key] = op.id
          tip_type = self.labware_type(p.tips.labware)
          largest = max(s.volume_ul for s in p.steps)
          if tip_type and largest > tip_type.well_max_volume_ul:
            self.add(Severity.ERROR, "tip_capacity",
                     f"{op.id}: {largest:g} uL does not fit {tip_type.id} tips "
                     f"({tip_type.well_max_volume_ul:g} uL)", operation_ids=[op.id])
      elif isinstance(p, DispenseParams):
        for w in parse_wells(p.destination.wells):
          filled[(p.destination.labware, w)] += p.volume_ul
      elif isinstance(p, MixParams):
        lw = self.labware_type(p.wells.labware)
        for w in parse_wells(p.wells.wells):
          need = p.volume_ul
          have = initial.get((p.wells.labware, w), 0.0) + filled[(p.wells.labware, w)]
          if lw and need > have > 0:
            self.add(Severity.WARNING, "mix_volume",
                     f"{op.id}: mixing {need:g} uL in {w}, which holds about {have:g} uL",
                     operation_ids=[op.id])
            break

    by_labware: Dict[str, List[str]] = defaultdict(list)
    for (labware, w), amount in drawn.items():
      available = initial.get((labware, w), 0.0) + filled.get((labware, w), 0.0)
      if amount > available + 1e-6:
        by_labware[labware].append(f"{w} ({amount:g} of {available:g} uL)")
    for labware, wells in by_labware.items():
      self.add(Severity.ERROR, "insufficient_volume",
               f"not enough liquid in {labware}: " + ", ".join(sorted(wells)[:6]) +
               (" ..." if len(wells) > 6 else ""), resource_ids=[labware])
    over: Dict[str, List[str]] = defaultdict(list)
    for (labware, w), amount in filled.items():
      lw = self.labware_type(labware)
      final = initial.get((labware, w), 0.0) + amount - drawn.get((labware, w), 0.0)
      if lw and final > lw.well_max_volume_ul + 1e-6:
        over[labware].append(f"{w} ({final:g} uL)")
    for labware, wells in over.items():
      lw = self.labware_type(labware)
      self.add(Severity.ERROR, "overflow",
               f"wells of {labware} would hold more than {lw.well_max_volume_ul:g} uL: " +
               ", ".join(sorted(wells)[:6]) + (" ..." if len(wells) > 6 else ""),
               resource_ids=[labware])
    for (labware, w), amount in initial.items():
      lw = self.labware_type(labware)
      if lw and amount > lw.well_max_volume_ul + 1e-6:
        self.add(Severity.ERROR, "overflow",
                 f"{labware} {w} starts with {amount:g} uL but holds {lw.well_max_volume_ul:g} uL",
                 resource_ids=[labware])
        break

  # Completeness.

  def completeness(self, required_parameters: Iterable[str]) -> None:
    missing_protocol = set()
    for name in required_parameters:
      p = self.x.protocol.parameter(name)
      if p is None or p.value is None:
        missing_protocol.add(name)
        self.add(Severity.ERROR, "missing_parameter",
                 f"parameter {name!r} is required and has no value; it cannot be assumed")
    for p in self.x.protocol.parameters:
      if p.value is None:
        continue
      if p.source == Source.ASSUMPTION:
        self.add(Severity.INFO, "assumption",
                 f"{p.name} = {p.value}{' ' + p.unit if p.unit else ''} is an assumption"
                 f"{': ' + p.note if p.note else ''}")
      elif p.source == Source.AI:
        self.add(Severity.INFO, "ai_recommendation",
                 f"{p.name} = {p.value}{' ' + p.unit if p.unit else ''} was recommended by the assistant; confirm it")
    for op in self.x.operations:
      if op.type == OperationType.DETECT:
        p = op.typed_parameters()
        assert isinstance(p, DetectParams)
        missing = []
        if p.mode == "absorbance" and p.wavelength_nm is None:
          missing.append("wavelength_nm")
        if p.mode == "fluorescence":
          missing += [k for k in ("excitation_nm", "emission_nm") if getattr(p, k) is None]
        missing = [m for m in missing if m not in missing_protocol]  # already reported once
        if missing:
          self.add(Severity.ERROR, "missing_parameter",
                   f"{op.id}: {p.mode} needs {', '.join(missing)}", operation_ids=[op.id])
      if op.instrument is None and op.type not in (OperationType.WAIT, OperationType.CUSTOM):
        self.add(Severity.ERROR, "unassigned_operation", f"{op.id} has no instrument role",
                 operation_ids=[op.id])
      if op.estimated_duration_s is None:
        self.add(Severity.WARNING, "no_duration", f"{op.id} has no duration estimate",
                 operation_ids=[op.id])
      if op.type == OperationType.INCUBATE:
        p = op.typed_parameters()
        assert isinstance(p, IncubateParams)
        if p.temperature_c is None:
          self.add(Severity.WARNING, "no_temperature",
                   f"{op.id}: incubation temperature not given (room temperature assumed)",
                   operation_ids=[op.id])
    if self.x.protocol.validation_status != "validated":
      self.add(Severity.INFO, "not_validated",
               "the protocol has not been scientifically validated; simulated results are not measurements")

  # Lab binding.

  def lab(self, layout: Optional[LabLayout], definitions: Mapping[str, InstrumentDefinition]) -> List[RoleBinding]:
    if self.x.lab_id is None:
      if self.x.instruments:
        self.add(Severity.WARNING, "no_lab", "the experiment is not bound to a lab layout yet")
      return []
    if layout is None:
      self.add(Severity.ERROR, "unknown_lab", f"lab {self.x.lab_id!r} does not exist")
      return []
    instances = {i.id: i for i in layout.instruments}
    bindings = []
    for role_id, (caps, op_types) in role_requirements(self.x).items():
      role = self.roles[role_id]
      candidates = rank_candidates(layout, definitions, caps, op_types)
      bindings.append(RoleBinding(
        role=role_id, required_capabilities=sorted(caps), operation_types=sorted(op_types),
        assigned_instance=role.assigned_instance, candidates=candidates,
      ))
      if role.assigned_instance is None:
        hint = (f"capable: {', '.join(candidates)}" if candidates
                else f"no instrument in {layout.name} has {', '.join(sorted(caps)) or 'what it needs'}")
        self.add(Severity.ERROR, "unassigned_role", f"role {role.name!r} has no instrument ({hint})",
                 roles=[role_id])
        continue
      instance = instances.get(role.assigned_instance)
      if instance is None:
        self.add(Severity.ERROR, "unknown_instrument",
                 f"role {role.name!r} is assigned to {role.assigned_instance!r}, which is not in {layout.name}",
                 roles=[role_id])
        continue
      definition = definitions.get(instance.definition_id)
      if definition is None:
        self.add(Severity.ERROR, "unknown_instrument", f"{instance.name} has no definition",
                 roles=[role_id], instrument_ids=[instance.id])
        continue
      missing_caps = caps - set(definition.capabilities)
      if missing_caps:
        self.add(Severity.ERROR, "missing_capability",
                 f"{instance.name} ({role.name}) lacks {', '.join(sorted(missing_caps))}",
                 roles=[role_id], instrument_ids=[instance.id])
      unsupported = op_types - {o.value for o in definition.supported_operations}
      if unsupported:
        self.add(Severity.ERROR, "unsupported_operation",
                 f"{instance.name} ({role.name}) does not support {', '.join(sorted(unsupported))}",
                 roles=[role_id], instrument_ids=[instance.id])
      if not instance.available:
        self.add(Severity.ERROR, "instrument_unavailable",
                 f"{instance.name} ({role.name}) is marked unavailable", roles=[role_id],
                 instrument_ids=[instance.id])
      elif instance.state in (InstrumentState.ERROR, InstrumentState.OFFLINE, InstrumentState.MAINTENANCE):
        self.add(Severity.WARNING, "instrument_state",
                 f"{instance.name} ({role.name}) is {instance.state.value}", roles=[role_id],
                 instrument_ids=[instance.id])
      for op in self.x.operations:
        if op.instrument != role_id:
          continue
        for key, values in _limit_values(op).items():
          limit = definition.limits.get(key)
          if limit is None:
            continue
          bad = [v for v in values if not limit.contains(v)]
          if bad:
            self.add(Severity.ERROR, "outside_limits",
                     f"{op.id}: {key} {bad[0]:g} is outside {instance.name}'s range {limit.describe()}",
                     operation_ids=[op.id], roles=[role_id], instrument_ids=[instance.id])
    return bindings


def rank_candidates(
  layout: LabLayout, definitions: Mapping[str, InstrumentDefinition], capabilities: Set[str],
  operation_types: Set[str],
) -> List[str]:
  """Available lab instances that can play a role, most specific first (fewest unneeded
  capabilities), then by id, so the choice is deterministic."""
  scored = []
  for instance in layout.instruments:
    definition = definitions.get(instance.definition_id)
    if definition is None or not instance.available:
      continue
    if not capabilities <= set(definition.capabilities):
      continue
    if not operation_types <= {o.value for o in definition.supported_operations}:
      continue
    scored.append((len(set(definition.capabilities) - capabilities), instance.id))
  return [iid for _, iid in sorted(scored)]


def validate_experiment(
  experiment: Experiment,
  layout: Optional[LabLayout] = None,
  definitions: Optional[Mapping[str, InstrumentDefinition]] = None,
  required_parameters: Iterable[str] = (),
) -> ExperimentReport:
  checker = _Checker(experiment)
  checker.integrity()
  checker.ledger()
  checker.completeness(required_parameters)
  bindings = checker.lab(layout, definitions or {})
  order = {Severity.ERROR: 0, Severity.WARNING: 1, Severity.INFO: 2}
  issues = sorted(checker.issues, key=lambda i: order[i.severity])
  return ExperimentReport(ok=not any(i.severity == Severity.ERROR for i in issues), issues=issues,
                          bindings=bindings)


def integrity_errors(experiment: Experiment) -> List[Issue]:
  checker = _Checker(experiment)
  checker.integrity()
  return [i for i in checker.issues if i.code in INTEGRITY_CODES]
