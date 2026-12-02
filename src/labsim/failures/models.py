"""Failure plans: what goes wrong in a simulated run, and how the run recovers.

A FailurePlan is data, recorded with the run it was injected into (labsim.recording), so a
failing run can be replayed and re-run exactly. Failures are injected only by the simulation
engine (labsim.engine); plans (labsim.planning) never assume them.

  instrument  an instrument goes down at a time, for a while or for the rest of the run; the
              operation running on it is interrupted
  operation   an operation fails on its first n attempts, part way through or as it starts
  delay       an operation starts late, or runs longer than it should
  shortage    a liquid or a tip rack holds less than the protocol needs, from the start

Random failures (a failure rate per attempt, a delay rate per operation) draw from a generator
seeded by the run's seed, the operation and the attempt, so they repeat exactly under a seed.

The recovery policy decides what happens after a failure: retry (n times, after a delay), move
to another capable instrument, wait for a repair, have an operator replenish what ran out, and
otherwise skip what depends on the failure or abort the run.
"""

from __future__ import annotations

from typing import Annotated, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_FAILURES = 50


class _Model(BaseModel):
  model_config = ConfigDict(extra="forbid")


class InstrumentFailure(_Model):
  kind: Literal["instrument"] = "instrument"
  instance: str = Field(min_length=1, description="Instrument instance id in the lab")
  at_s: float = Field(ge=0, description="Simulated seconds after the run starts")
  duration_s: Optional[float] = Field(default=None, gt=0, description="Until repaired; null = for the rest of the run")
  reason: str = Field(default="instrument fault", max_length=200)


class OperationFailure(_Model):
  kind: Literal["operation"] = "operation"
  operation: str = Field(min_length=1)
  attempts: int = Field(default=1, ge=1, le=20, description="The first n attempts fail")
  after_s: float = Field(default=0.0, ge=0, description="Seconds into the attempt; 0 = it fails as it starts, "
                                                         "before anything is done")
  error: str = Field(default="simulated failure", max_length=200)


class Delay(_Model):
  kind: Literal["delay"] = "delay"
  operation: str = Field(min_length=1)
  start_s: float = Field(default=0.0, ge=0, le=7 * 86400, description="It starts this much later than it could")
  extra_s: float = Field(default=0.0, ge=0, le=7 * 86400, description="It runs this much longer")
  reason: str = Field(default="delayed", max_length=200)

  @model_validator(mode="after")
  def _something(self) -> "Delay":
    if self.start_s <= 0 and self.extra_s <= 0:
      raise ValueError("a delay needs start_s or extra_s")
    return self


class Shortage(_Model):
  kind: Literal["shortage"] = "shortage"
  resource: str = Field(min_length=1, description="A liquid (in a container or a bottle) or a tip rack")
  available: float = Field(ge=0, description="uL per well (liquid in a container), uL in total (bottle), "
                                              "or tips (tip rack)")
  reason: str = Field(default="ran short", max_length=200)


Failure = Annotated[Union[InstrumentFailure, OperationFailure, Delay, Shortage], Field(discriminator="kind")]


class RandomFailures(_Model):
  operation_failure_rate: float = Field(default=0.0, ge=0, le=1, description="Chance each attempt fails")
  at: Literal["start", "anytime"] = Field(default="start", description="A failing attempt fails as it starts, or "
                                                                       "at a random point of it (part of the work done)")
  delay_rate: float = Field(default=0.0, ge=0, le=1, description="Chance an operation starts late")
  max_delay_s: float = Field(default=300.0, ge=0, le=86400)
  operation_types: Optional[List[str]] = Field(default=None, description="Only these operation types; null = all")


class RecoveryPolicy(_Model):
  retries: int = Field(default=0, ge=0, le=10, description="Retries of a failed operation")
  retry_delay_s: float = Field(default=30.0, ge=0, le=86400)
  switch_instrument: bool = Field(default=False, description="Use another capable instrument while one is down")
  wait_for_repair: bool = Field(default=True, description="Wait for a down instrument to be repaired; "
                                                          "otherwise what needs it fails")
  replenish_after_s: Optional[float] = Field(default=None, ge=0, le=86400,
                                             description="An operator replenishes what ran out after this long; "
                                                         "null = nobody does")
  on_failure: Literal["skip_dependents", "abort"] = "skip_dependents"


class FailurePlan(_Model):
  failures: List[Failure] = Field(default_factory=list, max_length=MAX_FAILURES)
  random: Optional[RandomFailures] = None
  recovery: RecoveryPolicy = Field(default_factory=RecoveryPolicy)

  def injects(self) -> bool:
    """Whether the plan changes anything at all (a recovery policy alone does not)."""
    r = self.random
    return bool(self.failures) or (r is not None and (r.operation_failure_rate > 0 or r.delay_rate > 0))

  def recovers(self) -> bool:
    r = self.recovery
    return r.retries > 0 or r.switch_instrument or r.replenish_after_s is not None


def _clock(t: float) -> str:
  t = int(round(t))
  return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def describe_failure(f: Failure, names: Optional[dict] = None) -> str:
  names = names or {}
  if isinstance(f, InstrumentFailure):
    name = names.get(f.instance, f.instance)
    span = f"for {_clock(f.duration_s)}" if f.duration_s else "for the rest of the run"
    return f"{name} down at {_clock(f.at_s)} {span} ({f.reason})"
  if isinstance(f, OperationFailure):
    when = "as it starts" if f.after_s <= 0 else f"after {_clock(f.after_s)}"
    times = "its first attempt" if f.attempts == 1 else f"its first {f.attempts} attempts"
    return f"{f.operation} fails {when} on {times} ({f.error})"
  if isinstance(f, Delay):
    parts = ([f"starts {_clock(f.start_s)} late"] if f.start_s else []) + ([f"runs {_clock(f.extra_s)} longer"] if f.extra_s else [])
    return f"{f.operation} {' and '.join(parts)} ({f.reason})"
  return f"{names.get(f.resource, f.resource)}: only {f.available:g} available ({f.reason})"


def describe_recovery(r: RecoveryPolicy) -> List[str]:
  out = []
  if r.retries:
    out.append(f"retry {r.retries}x after {_clock(r.retry_delay_s)}")
  if r.switch_instrument:
    out.append("switch to another instrument")
  if not r.wait_for_repair:
    out.append("do not wait for repairs")
  if r.replenish_after_s is not None:
    out.append(f"replenish after {_clock(r.replenish_after_s)}")
  if r.on_failure == "abort":
    out.append("abort on failure")
  return out


def describe_plan(plan: FailurePlan, names: Optional[dict] = None) -> List[str]:
  out = [describe_failure(f, names) for f in plan.failures]
  r = plan.random
  if r is not None and r.operation_failure_rate > 0:
    out.append(f"random failures ({r.operation_failure_rate:.0%} of attempts)")
  if r is not None and r.delay_rate > 0:
    out.append(f"random delays ({r.delay_rate:.0%} of operations, up to {_clock(r.max_delay_s)})")
  return out
