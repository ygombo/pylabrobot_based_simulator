"""Protocol templates: parameterized generators of Experiment IR.

A template declares its parameters (type, unit, range, default, whether a default may be
assumed) and builds roles, resources and operations from their values. Experiments created from a
template keep `protocol.template`, so changing a parameter regenerates the operations, until
someone edits operations by hand (the protocol is then `detached`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from labsim.ir.models import (
  Experiment,
  InstrumentRole,
  Operation,
  Parameter,
  Protocol,
  Resource,
  Source,
)
from labsim.ir.validation import Issue, Severity


@dataclass(frozen=True)
class ParameterSpec:
  name: str
  label: str
  type: str  # number | integer | number_list | boolean
  unit: Optional[str] = None
  default: Any = None  # None: required, never assumed
  default_source: Source = Source.DEFAULT
  min: Optional[float] = None
  max: Optional[float] = None
  description: str = ""
  default_note: str = ""

  @property
  def required(self) -> bool:
    return self.default is None

  def check(self, value: Any) -> Optional[str]:
    """Why `value` is not acceptable, or None."""
    if value is None:
      return None  # reported as missing_parameter
    numbers: List[Any]
    if self.type == "boolean":
      return None if isinstance(value, bool) else "must be true or false"
    if self.type == "number_list":
      if not isinstance(value, list) or not value:
        return "must be a non-empty list of numbers"
      numbers = value
    else:
      numbers = [value]
    for v in numbers:
      if isinstance(v, bool) or not isinstance(v, (int, float)):
        return "must be a number"
      if self.type == "integer" and int(v) != v:
        return "must be a whole number"
      if self.min is not None and v < self.min:
        return f"must be at least {self.min:g}"
      if self.max is not None and v > self.max:
        return f"must be at most {self.max:g}"
    return None

  def to_dict(self) -> Dict[str, Any]:
    return {
      "name": self.name, "label": self.label, "type": self.type, "unit": self.unit,
      "default": self.default, "default_source": self.default_source.value, "min": self.min,
      "max": self.max, "required": self.required, "description": self.description,
    }


@dataclass
class Generated:
  roles: List[InstrumentRole]
  resources: List[Resource]
  operations: List[Operation]
  procedure: List[str]
  assumptions: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class ProtocolTemplate:
  id: str
  name: str
  description: str
  objective: str
  parameters: List[ParameterSpec]
  build: Callable[[Dict[str, Any]], Generated]
  check: Callable[[Dict[str, Any]], List[str]] = lambda values: []
  version: str = "1"

  def spec(self, name: str) -> ParameterSpec:
    return next(p for p in self.parameters if p.name == name)

  def default_parameters(self, values: Optional[Dict[str, Any]] = None,
                         source: Source = Source.USER) -> List[Parameter]:
    values = values or {}
    unknown = set(values) - {p.name for p in self.parameters}
    if unknown:
      raise ValueError(f"{self.id} has no parameters {sorted(unknown)}")
    params = []
    for spec in self.parameters:
      if spec.name in values:
        params.append(Parameter(name=spec.name, value=values[spec.name], unit=spec.unit, source=source))
      else:
        params.append(Parameter(name=spec.name, value=spec.default, unit=spec.unit,
                                source=spec.default_source, note=spec.default_note))
    return params

  def parameter_issues(self, values: Dict[str, Any]) -> List[Issue]:
    issues = []
    for spec in self.parameters:
      problem = spec.check(values.get(spec.name))
      if problem:
        issues.append(Issue(severity=Severity.ERROR, code="invalid_parameter",
                            message=f"{spec.label} ({spec.name}) {problem}"))
    if not issues and all(values.get(s.name) is not None for s in self.parameters):
      issues += [Issue(severity=Severity.ERROR, code="invalid_parameter", message=m)
                 for m in self.check(values)]
    return issues

  def can_build(self, values: Dict[str, Any]) -> bool:
    """Values are complete enough and in range to generate operations. Required values that
    only feed operation parameters (like a wavelength) may be missing: the operation is generated
    without them and validation reports them."""
    return not self.parameter_issues(values)

  def instantiate(
    self, experiment_id: str, name: str, values: Optional[Dict[str, Any]] = None,
    source: Source = Source.USER, lab_id: Optional[str] = None,
  ) -> Experiment:
    protocol = Protocol(name=self.name, version=self.version, template=self.id,
                        parameters=self.default_parameters(values, source))
    experiment = Experiment(id=experiment_id, name=name, objective=self.objective,
                            description=self.description, lab_id=lab_id, protocol=protocol)
    return regenerate(experiment, self)


def regenerate(experiment: Experiment, template: ProtocolTemplate) -> Experiment:
  """Rebuild roles, resources, operations and procedure from the protocol parameters, keeping
  instrument assignments of roles that still exist. Leaves the experiment unchanged if the
  parameters are invalid (validation reports why)."""
  values = experiment.protocol.values()
  if not template.can_build(values):
    return experiment
  generated = template.build(values)
  previous = {r.id: r for r in experiment.instruments}
  roles = []
  for role in generated.roles:
    old = previous.get(role.id)
    if old is not None and old.assigned_instance is not None:
      role = role.model_copy(update={"assigned_instance": old.assigned_instance,
                                     "assignment_source": old.assignment_source})
    roles.append(role)
  protocol = experiment.protocol.model_copy(update={
    "procedure": generated.procedure, "assumptions": generated.assumptions, "detached": False,
  })
  return Experiment.model_validate({
    **experiment.model_dump(mode="json"),
    "protocol": protocol.model_dump(mode="json"),
    "instruments": [r.model_dump(mode="json") for r in roles],
    "resources": [r.model_dump(mode="json") for r in generated.resources],
    "operations": [o.model_dump(mode="json") for o in generated.operations],
  })
