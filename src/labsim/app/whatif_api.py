"""HTTP API for what-if analysis (labsim.whatif): scenarios stored beside an experiment, their
comparison with the baseline, generated improvement scenarios, and recorded simulations of a
scenario. Nothing here changes an experiment or a lab."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

from labsim.engine.process import RunInfo, RunManager
from labsim.ir import ExperimentStore, service
from labsim.ir.changes import ChangeRejected
from labsim.planning import plan
from labsim.twin import TwinStore
from labsim.whatif import (
  Scenario,
  ScenarioComparison,
  ScenarioStore,
  Suggestions,
  Variation,
  attach_simulation_deltas,
  compare_scenarios,
  derive,
  new_scenario_id,
  SimulatedSummary,
  simulated_summary,
  suggest,
)
from labsim.workflow import build_workflow


class ScenarioRequest(BaseModel):
  name: str = Field(min_length=1, max_length=120)
  description: str = Field(default="", max_length=2000)
  variation: Variation = Field(default_factory=Variation)
  source: str = Field(default="user", pattern="^(user|generated)$")
  rationale: str = Field(default="", max_length=2000)


class CompareRequest(BaseModel):
  version: Optional[int] = None
  scenario_ids: Optional[List[str]] = Field(default=None, description="Default: every stored scenario")


class SuggestRequest(BaseModel):
  version: Optional[int] = None


class ScenarioRunRequest(BaseModel):
  version: Optional[int] = None
  speed: Optional[float] = Field(default=None, description="Simulated seconds per wall second; null = as fast as possible")
  seed: int = 0


def build_router(scenarios: ScenarioStore, runs: RunManager, twin: TwinStore, store: ExperimentStore) -> APIRouter:
  router = APIRouter(prefix="/api/experiments/{experiment_id}")

  def checked(experiment_id: str, scenario: Scenario, version: Optional[int] = None) -> None:
    """A scenario is stored only if it applies to the experiment (its latest version by default)."""
    experiment = store.get(experiment_id, version)
    layout, definitions = service.lab_for(experiment, twin)
    try:
      derive(experiment, layout, definitions or {}, scenario.variation)
    except ChangeRejected as e:
      raise HTTPException(422, f"the scenario does not apply: {e}") from None

  def simulated(experiment_id: str, version: int, result) -> Optional[SimulatedSummary]:
    """The latest finished simulation of a scenario (or of the baseline, with its objective)."""
    finished = [r for r in runs.list(experiment_id) if r.version == version and r.scenario_id == result.scenario_id
                and r.status != "running"
                and (result.scenario_id is not None or (r.objective == result.objective and not r.injected))]
    return simulated_summary(finished[-1], result.plan) if finished else None

  @router.get("/scenarios", response_model=List[Scenario])
  def list_scenarios(experiment_id: str) -> List[Scenario]:
    store.get(experiment_id)  # 404 for unknown experiments
    return scenarios.list(experiment_id)

  @router.post("/scenarios", response_model=Scenario, status_code=201)
  def create(experiment_id: str, request: ScenarioRequest) -> Scenario:
    scenario = Scenario(id=new_scenario_id(), experiment_id=experiment_id, **request.model_dump())
    checked(experiment_id, scenario)
    try:
      return scenarios.add(scenario)
    except ValueError as e:
      raise HTTPException(409, str(e)) from None

  @router.put("/scenarios/{scenario_id}", response_model=Scenario)
  def update(experiment_id: str, scenario_id: str, request: ScenarioRequest) -> Scenario:
    try:
      current = scenarios.get(experiment_id, scenario_id)
    except KeyError:
      raise HTTPException(404, f"no scenario {scenario_id!r}") from None
    scenario = Scenario.model_validate({**current.model_dump(), **request.model_dump()})
    checked(experiment_id, scenario)
    return scenarios.replace(scenario)

  @router.delete("/scenarios/{scenario_id}", status_code=204)
  def delete(experiment_id: str, scenario_id: str) -> Response:
    try:
      scenarios.delete(experiment_id, scenario_id)
    except KeyError:
      raise HTTPException(404, f"no scenario {scenario_id!r}") from None
    return Response(status_code=204)

  @router.post("/whatif", response_model=ScenarioComparison)
  def compare(experiment_id: str, request: CompareRequest) -> ScenarioComparison:
    """Plan the baseline and the scenarios, and attach each one's latest simulation."""
    experiment = store.get(experiment_id, request.version)
    layout, definitions = service.lab_for(experiment, twin)
    chosen = scenarios.list(experiment_id)
    if request.scenario_ids is not None:
      unknown = set(request.scenario_ids) - {s.id for s in chosen}
      if unknown:
        raise HTTPException(404, f"no scenario {sorted(unknown)[0]!r}")
      chosen = [s for s in chosen if s.id in request.scenario_ids]
    try:
      result = compare_scenarios(experiment, layout, definitions or {}, chosen)
    except ValueError as e:
      raise HTTPException(422, f"cannot plan the experiment: {e}") from None
    for r in [result.baseline] + result.scenarios:
      r.simulated = simulated(experiment_id, experiment.version, r)
    return attach_simulation_deltas(result)

  @router.post("/whatif/suggest", response_model=Suggestions)
  def suggestions(experiment_id: str, request: SuggestRequest) -> Suggestions:
    """Scenarios aimed at the bottleneck, planned so their gain is known. Nothing is stored."""
    experiment = store.get(experiment_id, request.version)
    layout, definitions = service.lab_for(experiment, twin)
    try:
      return suggest(experiment, layout, definitions or {}, scenarios.list(experiment_id))
    except ValueError as e:
      raise HTTPException(422, f"cannot plan the experiment: {e}") from None

  @router.post("/scenarios/{scenario_id}/runs", response_model=RunInfo, status_code=201)
  def simulate(experiment_id: str, scenario_id: str, request: ScenarioRunRequest) -> RunInfo:
    """Simulate a scenario in the engine, recorded like any run. The run uses the scenario's
    copies of the experiment and lab; its results can be played back and compared, not saved."""
    try:
      scenario = scenarios.get(experiment_id, scenario_id)
    except KeyError:
      raise HTTPException(404, f"no scenario {scenario_id!r}") from None
    if request.speed is not None and request.speed <= 0:
      raise HTTPException(422, "speed must be positive (or null for as fast as possible)")
    experiment = store.get(experiment_id, request.version)
    layout, definitions = service.lab_for(experiment, twin)
    definitions = definitions or {}
    try:
      d = derive(experiment, layout, definitions, scenario.variation)
      workflow = build_workflow(d.experiment, d.layout, definitions)
      predicted = plan(d.experiment, d.layout, definitions, d.objective, d.allocation, workflow=workflow)
    except (ChangeRejected, ValueError) as e:
      raise HTTPException(422, f"cannot simulate the scenario: {e}") from None
    if any(i.severity == "error" for i in d.issues):
      raise HTTPException(422, "cannot simulate the scenario: " + "; ".join(i.message for i in d.issues if i.severity == "error"))
    run = runs.start(
      json.loads(d.experiment.model_dump_json()), json.loads(d.layout.model_dump_json()) if d.layout else None,
      [json.loads(x.model_dump_json()) for x in definitions.values()], d.objective, d.allocation, request.seed,
      request.speed, workflow=json.loads(workflow.model_dump_json()), plan=json.loads(predicted.model_dump_json()),
      scenario={"id": scenario.id, "name": scenario.name, "variation": json.loads(scenario.variation.model_dump_json()),
                "changes": d.changes},
      failures=json.loads(d.failures.model_dump_json()) if d.failures is not None else None,
    )
    return run.info

  return router
