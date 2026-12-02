"""Checking a failure plan against an experiment, and the decisions the engine asks for while it
runs: which attempts fail and when, which operations start late or overrun, when instruments go
down and come back. Every decision is a pure function of the plan, the run's seed and the
operation (and attempt), so it does not depend on the order things happen in."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

from labsim.failures.models import (
  Delay,
  FailurePlan,
  InstrumentFailure,
  OperationFailure,
  Shortage,
)
from labsim.ir.models import LABWARE_KINDS, LIQUID_KINDS, Experiment, ResourceKind
from labsim.twin.models import LabLayout, OperationType


class SimulatedFailure(Exception):
  """An operation failure from the failure plan."""


class Interrupted(Exception):
  """An instrument the operation was using went down."""


class Unavailable(Exception):
  """The operation needs an instrument that is down, and will not wait for it."""


class ResourceExhausted(Exception):
  """A liquid bottle ran out (liquids in wells and tips are checked by PyLabRobot itself)."""

  def __init__(self, resource: str, message: str) -> None:
    super().__init__(message)
    self.resource = resource


# PyLabRobot errors that mean a liquid or a tip rack ran out.
EXHAUSTION_ERRORS = {"TooLittleLiquidError", "NoTipError", "ResourceExhausted"}


def check_plan(plan: FailurePlan, experiment: Experiment, layout: Optional[LabLayout]) -> List[str]:
  """What in the plan does not fit the experiment and its lab (empty: it fits)."""
  errors: List[str] = []
  instances = {i.id for i in (layout.instruments if layout else [])}
  ops = {o.id for o in experiment.operations}
  resources = {r.id: r for r in experiment.resources}
  seen: Set[Tuple[str, str]] = set()
  for f in plan.failures:
    if isinstance(f, InstrumentFailure):
      if f.instance not in instances:
        errors.append(f"{f.instance!r} is not an instrument in the experiment's lab")
      continue
    if isinstance(f, Shortage):
      r = resources.get(f.resource)
      if r is None:
        errors.append(f"{f.resource!r} is not a resource of the experiment")
      elif r.kind == ResourceKind.TIP_RACK:
        if f.available != int(f.available):
          errors.append(f"{r.name}: a tip rack holds a whole number of tips")
      elif r.kind in LABWARE_KINDS or r.kind not in LIQUID_KINDS:
        errors.append(f"{r.name} is a {r.kind.value}: only liquids and tip racks can run short")
      elif r.container is None and r.total_volume_ul is None:
        errors.append(f"{r.name} has no container or bottle volume, so it cannot run short")
      key = ("shortage", f.resource)
    else:
      if f.operation not in ops:
        errors.append(f"{f.operation!r} is not an operation of the experiment")
      key = (f.kind, f.operation)
    if key in seen:
      errors.append(f"two {key[0]} failures for {key[1]!r}: combine them into one")
    seen.add(key)
  if plan.random and plan.random.operation_types:
    known = {t.value for t in OperationType}
    unknown = [t for t in plan.random.operation_types if t not in known]
    if unknown:
      errors.append(f"unknown operation types {unknown}")
  return errors


@dataclass
class Downtime:
  instance: str
  start_s: float
  end_s: Optional[float]  # None = for the rest of the run
  reason: str


def downtimes(plan: FailurePlan) -> List[Downtime]:
  """Instrument failures, with overlapping ones on the same instrument merged."""
  by_instance: Dict[str, List[Downtime]] = {}
  for f in sorted((f for f in plan.failures if isinstance(f, InstrumentFailure)), key=lambda f: (f.instance, f.at_s)):
    end = f.at_s + f.duration_s if f.duration_s else None
    spans = by_instance.setdefault(f.instance, [])
    last = spans[-1] if spans else None
    if last is not None and (last.end_s is None or f.at_s <= last.end_s):
      last.end_s = None if (last.end_s is None or end is None) else max(last.end_s, end)
      last.reason = f"{last.reason}; {f.reason}"
    else:
      spans.append(Downtime(f.instance, f.at_s, end, f.reason))
  return sorted((d for spans in by_instance.values() for d in spans), key=lambda d: (d.start_s, d.instance))


class Injector:
  def __init__(self, plan: Optional[FailurePlan], seed: int, experiment: Experiment) -> None:
    self.plan = plan or FailurePlan()
    self.seed = seed
    self.types = {o.id: o.type.value for o in experiment.operations}
    self.estimates = {o.id: o.estimated_duration_s or 0.0 for o in experiment.operations}
    self.failures = {f.operation: f for f in self.plan.failures if isinstance(f, OperationFailure)}
    self.delays = {f.operation: f for f in self.plan.failures if isinstance(f, Delay)}
    self.shortages = {f.resource: f for f in self.plan.failures if isinstance(f, Shortage)}
    self.downtimes = downtimes(self.plan)
    self._delayed: Set[str] = set()
    self._overran: Set[str] = set()

  @property
  def active(self) -> bool:
    return self.plan.injects()

  @property
  def recovery(self):
    return self.plan.recovery

  def _rng(self, *key: object) -> random.Random:
    return random.Random("|".join(str(k) for k in (self.seed,) + key))

  def _random_applies(self, op: str) -> bool:
    r = self.plan.random
    return r is not None and (not r.operation_types or self.types.get(op) in r.operation_types)

  def operation_failure(self, op: str, attempt: int) -> Optional[Tuple[float, str]]:
    """(seconds into the attempt, error) when this attempt fails."""
    f = self.failures.get(op)
    if f is not None and attempt <= f.attempts:
      return f.after_s, f.error
    r = self.plan.random
    if self._random_applies(op) and r.operation_failure_rate > 0:
      rng = self._rng("fail", op, attempt)
      if rng.random() < r.operation_failure_rate:
        when = rng.uniform(0.0, self.estimates.get(op, 0.0)) if r.at == "anytime" else 0.0
        return round(when, 3), "random failure"
    return None

  def start_delay(self, op: str) -> Optional[Tuple[float, str]]:
    """How late the operation starts (asked once, when it could first start)."""
    if op in self._delayed:
      return None
    self._delayed.add(op)
    f = self.delays.get(op)
    if f is not None and f.start_s > 0:
      return f.start_s, f.reason
    r = self.plan.random
    if self._random_applies(op) and r.delay_rate > 0:
      rng = self._rng("delay", op)
      if rng.random() < r.delay_rate:
        return round(rng.uniform(0.0, r.max_delay_s), 3), "random delay"
    return None

  def overrun(self, op: str) -> Optional[Tuple[float, str]]:
    """How much longer the operation runs (once, on the attempt that succeeds)."""
    if op in self._overran:
      return None
    self._overran.add(op)
    f = self.delays.get(op)
    if f is not None and f.extra_s > 0:
      return f.extra_s, f.reason
    return None
