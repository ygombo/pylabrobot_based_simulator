"""The state layer: every modification of an experiment is a typed Change.

The UI, the importer and (later) the AI assistant all express edits as lists of changes, which
`apply_changes` applies to a copy of the experiment. A change set is refused (ChangeRejected)
when it would break the schema or the experiment's integrity (dangling references, cycles,
impossible wells); scientific or lab problems are allowed and reported, because experiments are
designed incrementally. `diff` describes exactly what a change set did, for previews and history.
"""

from __future__ import annotations

from typing import Annotated, Any, Dict, List, Literal, Mapping, Optional, Tuple, Union

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from labsim.ir.models import (
  Experiment,
  ExperimentStatus,
  Operation,
  Resource,
  Results,
  Schedule,
  Source,
  ValidationStatus,
)
from labsim.ir.templates import PROTOCOL_TEMPLATES, regenerate
from labsim.ir.validation import Issue, integrity_errors, rank_candidates, role_requirements
from labsim.twin.models import InstrumentDefinition, LabLayout


class ChangeRejected(Exception):
  def __init__(self, message: str, issues: Optional[List[Issue]] = None) -> None:
    super().__init__(message)
    self.issues = issues or []


# Change types.

class SetMetadata(BaseModel):
  type: Literal["set_metadata"] = "set_metadata"
  name: Optional[str] = None
  description: Optional[str] = None
  objective: Optional[str] = None
  status: Optional[ExperimentStatus] = None
  validation_status: Optional[ValidationStatus] = None


class SetParameters(BaseModel):
  """Set protocol parameters. For template protocols the operations are regenerated."""

  type: Literal["set_parameters"] = "set_parameters"
  values: Dict[str, Any]
  source: Source = Source.USER


class SetLab(BaseModel):
  type: Literal["set_lab"] = "set_lab"
  lab_id: Optional[str] = None


class AssignInstrument(BaseModel):
  type: Literal["assign_instrument"] = "assign_instrument"
  role: str
  instance_id: Optional[str] = None
  source: Source = Source.USER


class AutoAssign(BaseModel):
  """Bind every unassigned (or invalidly assigned) role to the most specific capable instance."""

  type: Literal["auto_assign"] = "auto_assign"
  keep_valid: bool = True


class AddOperation(BaseModel):
  type: Literal["add_operation"] = "add_operation"
  operation: Operation


_EDITABLE_OPERATION_FIELDS = {
  "description", "instrument", "requirements", "parameters", "inputs", "outputs", "dependencies",
  "estimated_duration_s", "duration_source", "constraints", "group", "parameter_sources",
}


class UpdateOperation(BaseModel):
  type: Literal["update_operation"] = "update_operation"
  id: str
  fields: Dict[str, Any]


class RemoveOperation(BaseModel):
  """Remove an operation. Operations that depended on it inherit its dependencies, so the order
  of everything else is preserved."""

  type: Literal["remove_operation"] = "remove_operation"
  id: str


class AddResource(BaseModel):
  type: Literal["add_resource"] = "add_resource"
  resource: Resource


class UpdateResource(BaseModel):
  type: Literal["update_resource"] = "update_resource"
  id: str
  fields: Dict[str, Any]


class RemoveResource(BaseModel):
  type: Literal["remove_resource"] = "remove_resource"
  id: str


class SetSchedule(BaseModel):
  """Store a schedule (normally produced by labsim.planning on the server), or clear it."""

  type: Literal["set_schedule"] = "set_schedule"
  schedule: Optional[Schedule] = None


class SetResults(BaseModel):
  """Store a run's results (normally from labsim.engine, by the server). Outputs say whether they
  are predicted, simulated or real."""

  type: Literal["set_results"] = "set_results"
  results: Results


Change = Annotated[
  Union[SetMetadata, SetParameters, SetLab, AssignInstrument, AutoAssign, AddOperation,
        UpdateOperation, RemoveOperation, AddResource, UpdateResource, RemoveResource, SetSchedule,
        SetResults],
  Field(discriminator="type"),
]
CHANGE_LIST = TypeAdapter(List[Change])


class ApplyContext(BaseModel):
  """What some changes need to know about the world (the target lab, for assignment)."""

  model_config = {"arbitrary_types_allowed": True}
  layout: Optional[LabLayout] = None
  definitions: Dict[str, InstrumentDefinition] = Field(default_factory=dict)


# Applying.

def _data(experiment: Experiment) -> Dict[str, Any]:
  return experiment.model_dump(mode="json")


def _find(items: List[Dict[str, Any]], item_id: str, what: str) -> Dict[str, Any]:
  for item in items:
    if item["id"] == item_id:
      return item
  raise ChangeRejected(f"no {what} {item_id!r}")


def _detach(data: Dict[str, Any], notes: List[str]) -> None:
  if data["protocol"]["template"] and not data["protocol"]["detached"]:
    data["protocol"]["detached"] = True
    notes.append("operations edited by hand: parameter changes will no longer regenerate them")


def _apply_one(data: Dict[str, Any], change: BaseModel, ctx: ApplyContext, notes: List[str]) -> Dict[str, Any]:
  if isinstance(change, SetMetadata):
    for key in ("name", "description", "objective", "status"):
      value = getattr(change, key)
      if value is not None:
        data[key] = value.value if hasattr(value, "value") else value
    if change.validation_status is not None:
      data["protocol"]["validation_status"] = change.validation_status.value
    return data

  if isinstance(change, SetParameters):
    params = {p["name"]: p for p in data["protocol"]["parameters"]}
    template = PROTOCOL_TEMPLATES.get(data["protocol"]["template"] or "")
    for name, value in change.values.items():
      if name not in params:
        if template is not None:
          raise ChangeRejected(f"protocol has no parameter {name!r}")
        params[name] = {"name": name, "value": value, "unit": None, "source": change.source.value, "note": ""}
      else:
        params[name].update(value=value, source=change.source.value, note="")
    data["protocol"]["parameters"] = list(params.values())
    if template is not None and not data["protocol"]["detached"]:
      experiment = Experiment.model_validate(data)
      if not template.can_build(experiment.protocol.values()):
        notes.append("parameters are not valid yet; operations were left as they were")
        return data
      return _data(regenerate(experiment, template))
    if data["protocol"]["detached"]:
      notes.append("protocol is detached from its template: operations were not regenerated")
    return data

  if isinstance(change, SetLab):
    if data.get("lab_id") != change.lab_id:
      data["lab_id"] = change.lab_id
      for role in data["instruments"]:
        role["assigned_instance"] = None
        role["assignment_source"] = Source.DEFAULT.value
      notes.append("lab changed: instrument assignments cleared")
    return data

  if isinstance(change, AssignInstrument):
    role = _find(data["instruments"], change.role, "instrument role")
    if change.instance_id is not None and ctx.layout is not None and change.instance_id not in {
      i.id for i in ctx.layout.instruments
    }:
      raise ChangeRejected(f"{change.instance_id!r} is not an instrument in {ctx.layout.name}")
    role["assigned_instance"] = change.instance_id
    role["assignment_source"] = change.source.value
    return data

  if isinstance(change, AutoAssign):
    if ctx.layout is None:
      raise ChangeRejected("auto-assignment needs the experiment to be bound to a lab")
    experiment = Experiment.model_validate(data)
    needs = role_requirements(experiment)
    for role in data["instruments"]:
      caps, op_types = needs[role["id"]]
      candidates = rank_candidates(ctx.layout, ctx.definitions, caps, op_types)
      current = role["assigned_instance"]
      if change.keep_valid and current in candidates:
        continue
      if candidates:
        role["assigned_instance"] = candidates[0]
        role["assignment_source"] = Source.DEFAULT.value  # chosen by rule, not yet confirmed
        others = f"; alternatives: {', '.join(candidates[1:])}" if len(candidates) > 1 else ""
        notes.append(f"{role['name']} -> {candidates[0]} (most specific instrument with "
                     f"{', '.join(sorted(caps))}{others})")
      else:
        role["assigned_instance"] = None
        notes.append(f"{role['name']}: no instrument in {ctx.layout.name} has {', '.join(sorted(caps))}")
    return data

  if isinstance(change, AddOperation):
    if any(op["id"] == change.operation.id for op in data["operations"]):
      raise ChangeRejected(f"operation {change.operation.id!r} already exists")
    data["operations"].append(change.operation.model_dump(mode="json"))
    _detach(data, notes)
    return data

  if isinstance(change, UpdateOperation):
    op = _find(data["operations"], change.id, "operation")
    illegal = set(change.fields) - _EDITABLE_OPERATION_FIELDS
    if illegal:
      raise ChangeRejected(f"cannot edit {sorted(illegal)} of an operation")
    op.update(change.fields)
    _detach(data, notes)
    return data

  if isinstance(change, RemoveOperation):
    removed = _find(data["operations"], change.id, "operation")
    data["operations"] = [op for op in data["operations"] if op["id"] != change.id]
    for op in data["operations"]:
      if change.id in op["dependencies"]:
        op["dependencies"] = list(dict.fromkeys(
          [d for d in op["dependencies"] if d != change.id] + removed["dependencies"]
        ))
    _detach(data, notes)
    return data

  if isinstance(change, AddResource):
    if any(r["id"] == change.resource.id for r in data["resources"]):
      raise ChangeRejected(f"resource {change.resource.id!r} already exists")
    data["resources"].append(change.resource.model_dump(mode="json"))
    _detach(data, notes)
    return data

  if isinstance(change, UpdateResource):
    resource = _find(data["resources"], change.id, "resource")
    if "id" in change.fields:
      raise ChangeRejected("a resource's id cannot change")
    resource.update(change.fields)
    _detach(data, notes)
    return data

  if isinstance(change, RemoveResource):
    _find(data["resources"], change.id, "resource")
    data["resources"] = [r for r in data["resources"] if r["id"] != change.id]
    _detach(data, notes)
    return data

  if isinstance(change, SetSchedule):
    if change.schedule is None:
      data["schedule"] = None
      if data["status"] == "scheduled":
        data["status"] = "draft"
      return data
    known = {op["id"] for op in data["operations"]}
    unknown = [e.operation_id for e in change.schedule.entries if e.operation_id not in known]
    if unknown:
      raise ChangeRejected(f"the schedule names unknown operations: {', '.join(unknown[:5])}")
    data["schedule"] = change.schedule.model_dump(mode="json")
    if data["status"] in ("draft", "ready"):
      data["status"] = "scheduled"
    return data

  if isinstance(change, SetResults):
    known = {op["id"] for op in data["operations"]}
    unknown = [o.operation_id for o in change.results.outputs if o.operation_id not in known]
    if unknown:
      raise ChangeRejected(f"results for unknown operations: {', '.join(unknown[:5])}")
    data["results"] = change.results.model_dump(mode="json")
    kinds = {o.kind for o in change.results.outputs}
    if kinds == {"simulated"} and data["status"] in ("draft", "ready", "scheduled"):
      data["status"] = "simulated"
    return data

  raise ChangeRejected(f"unknown change {change!r}")


def apply_changes(
  experiment: Experiment, changes: List[Any], ctx: Optional[ApplyContext] = None,
) -> Tuple[Experiment, List[str]]:
  """Apply changes (Change models or plain dicts) to a copy of `experiment`. Returns the new
  experiment (same version number; the store assigns the next) and human-readable notes."""
  ctx = ctx or ApplyContext()
  try:
    parsed = CHANGE_LIST.validate_python(list(changes))
  except ValidationError as e:
    raise ChangeRejected(f"invalid change: {e.errors()[0]['msg']} at {e.errors()[0]['loc']}") from None
  data = _data(experiment)
  notes: List[str] = []
  for change in parsed:
    data = _apply_one(data, change, ctx, notes)
  try:
    result = Experiment.model_validate(data)
  except ValidationError as e:
    first = e.errors()[0]
    where = ".".join(str(p) for p in first["loc"])
    raise ChangeRejected(f"the result is not a valid experiment: {where}: {first['msg']}") from None
  broken = integrity_errors(result)
  if broken:
    raise ChangeRejected("the change would leave the experiment inconsistent: " + broken[0].message, broken)
  return result, notes


# Diffs.

class DiffEntry(BaseModel):
  path: str
  kind: Literal["added", "removed", "changed"]
  before: Any = None
  after: Any = None


_IGNORED = {"version", "updated_at", "created_at"}


def _keyed(items: List[Any]) -> Optional[Dict[str, Any]]:
  if items and all(isinstance(i, dict) for i in items):
    for key in ("id", "name", "operation_id"):
      if all(key in i for i in items):
        values = [i[key] for i in items]
        if len(set(values)) == len(values):
          return {i[key]: i for i in items}
  return None


def _diff(a: Any, b: Any, path: str, out: List[DiffEntry]) -> None:
  if a == b:
    return
  if isinstance(a, dict) and isinstance(b, dict):
    for key in list(a) + [k for k in b if k not in a]:
      if not path and key in _IGNORED:
        continue
      sub = f"{path}.{key}" if path else key
      if key not in b:
        out.append(DiffEntry(path=sub, kind="removed", before=a[key]))
      elif key not in a:
        out.append(DiffEntry(path=sub, kind="added", after=b[key]))
      else:
        _diff(a[key], b[key], sub, out)
    return
  if isinstance(a, list) and isinstance(b, list):
    ka, kb = _keyed(a), _keyed(b)
    if ka is not None and kb is not None or (not a and kb is not None) or (not b and ka is not None):
      ka, kb = ka or {}, kb or {}
      for key in list(ka) + [k for k in kb if k not in ka]:
        sub = f"{path}[{key}]"
        if key not in kb:
          out.append(DiffEntry(path=sub, kind="removed", before=ka[key]))
        elif key not in ka:
          out.append(DiffEntry(path=sub, kind="added", after=kb[key]))
        else:
          _diff(ka[key], kb[key], sub, out)
      return
  out.append(DiffEntry(path=path, kind="changed", before=a, after=b))


def diff(before: Experiment, after: Experiment) -> List[DiffEntry]:
  out: List[DiffEntry] = []
  _diff(_data(before), _data(after), "", out)
  return out


def summarize(entries: List[DiffEntry]) -> str:
  """One line, e.g. 'protocol.parameters[plates] changed; 7 operations added'."""
  if not entries:
    return "no changes"
  counts: Dict[Tuple[str, str], int] = {}
  singles = []
  for e in entries:
    top = e.path.split("[")[0].split(".")[0]
    if e.kind in ("added", "removed") and "[" in e.path and e.path.count("[") == 1 and e.path.endswith("]"):
      counts[(top, e.kind)] = counts.get((top, e.kind), 0) + 1
    else:
      singles.append(e.path)
  parts = [f"{n} {top} {kind}" for (top, kind), n in counts.items()]
  if len(singles) > 4:
    parts.append(f"{len(singles)} fields changed")
  else:
    parts += [f"{p} changed" for p in singles]
  return "; ".join(parts)
