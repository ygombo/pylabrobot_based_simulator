"""HTTP API for experiments (Experiment IR). All edits go through POST .../changes, which applies
typed changes via labsim.ir.changes; there is deliberately no endpoint that overwrites an
experiment wholesale."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field, ValidationError

from labsim.ir import (
  Experiment,
  ExperimentReport,
  ExperimentStore,
  ExperimentSummary,
  HistoryEntry,
  PROTOCOL_TEMPLATES,
  Source,
)
from labsim.ir import service
from labsim.ir.changes import ChangeRejected, DiffEntry, summarize
from labsim.ir.labware import LABWARE_TYPES
from labsim.ir.models import upgrade_experiment
from labsim.ir.store import new_experiment_id
from labsim.ir.operation_types import catalog as operation_catalog
from labsim.ir.validation import INTEGRITY_CODES, validate_experiment
from labsim.workflow import Workflow, build_workflow
from labsim.planning import OBJECTIVES, Comparison, Plan, compare, plan
from labsim.twin import TwinStore


class CreateExperimentRequest(BaseModel):
  name: str = Field(min_length=1, max_length=200)
  template: str
  parameters: Dict[str, Any] = Field(default_factory=dict)
  lab_id: Optional[str] = None


class ChangeRequest(BaseModel):
  base_version: int
  changes: List[Dict[str, Any]]
  source: Source = Source.USER
  preview: bool = False


class ChangeResponse(BaseModel):
  applied: bool
  experiment: Experiment
  diff: List[DiffEntry]
  summary: str
  notes: List[str]
  validation: ExperimentReport


class RevertRequest(BaseModel):
  to_version: int
  base_version: int


class PlansRequest(BaseModel):
  version: Optional[int] = None
  objectives: Optional[List[str]] = None


class ScheduleRequest(BaseModel):
  base_version: int
  objective: str = "makespan"
  allocation: Optional[str] = None


class ScheduleResponse(BaseModel):
  experiment: Experiment
  plan: Plan
  summary: str
  validation: ExperimentReport


class ExperimentView(BaseModel):
  experiment: Experiment
  validation: ExperimentReport


def build_router(twin: TwinStore, store: ExperimentStore, on_delete=None) -> APIRouter:
  """`on_delete(experiment_id)` removes what is stored beside an experiment (its what-if scenarios)."""
  router = APIRouter(prefix="/api")

  def view(experiment: Experiment) -> ExperimentView:
    return ExperimentView(experiment=experiment, validation=service.validate(experiment, twin))

  @router.get("/protocol-templates")
  def templates() -> List[Dict[str, Any]]:
    return [
      {"id": t.id, "name": t.name, "description": t.description, "objective": t.objective,
       "version": t.version, "parameters": [p.to_dict() for p in t.parameters]}
      for t in PROTOCOL_TEMPLATES.values()
    ]

  @router.get("/operation-types")
  def operation_types() -> List[Dict[str, Any]]:
    return operation_catalog()

  @router.get("/labware-types")
  def labware_types() -> List[Dict[str, Any]]:
    return [t.__dict__ for t in LABWARE_TYPES.values()]

  @router.get("/schema/experiment")
  def schema() -> Dict[str, Any]:
    return Experiment.model_json_schema()

  @router.get("/experiments", response_model=List[ExperimentSummary])
  def list_experiments() -> List[ExperimentSummary]:
    return store.list()

  @router.post("/experiments", response_model=ExperimentView, status_code=201)
  def create(request: CreateExperimentRequest) -> ExperimentView:
    if request.template not in PROTOCOL_TEMPLATES:
      raise HTTPException(400, f"unknown template {request.template!r}")
    try:
      experiment = service.create_from_template(
        store, request.template, request.name, request.parameters, request.lab_id, twin,
      )
    except (ChangeRejected, ValueError, ValidationError) as e:
      raise HTTPException(422, str(e)) from None
    return view(experiment)

  @router.post("/experiments/import", response_model=ExperimentView, status_code=201)
  def import_experiment(package: Dict[str, Any]) -> ExperimentView:
    """Import IR (bare, or as exported). It always gets a new id and starts at version 1."""
    raw = package.get("experiment", package)
    try:
      experiment = Experiment.model_validate(upgrade_experiment(dict(raw)))
    except (ValidationError, ValueError) as e:
      raise HTTPException(422, f"not a valid experiment: {e}") from None
    integrity = [i for i in validate_experiment(experiment).issues if i.code in INTEGRITY_CODES]
    if integrity:
      raise HTTPException(422, f"inconsistent experiment: {integrity[0].message}")
    experiment = experiment.model_copy(update={"id": new_experiment_id()})
    return view(store.create(experiment, source=Source.IMPORTED.value, summary="imported"))

  @router.get("/experiments/{experiment_id}", response_model=ExperimentView)
  def get(experiment_id: str, version: Optional[int] = None) -> ExperimentView:
    return view(store.get(experiment_id, version))

  @router.get("/experiments/{experiment_id}/workflow", response_model=Workflow)
  def workflow(experiment_id: str, version: Optional[int] = None) -> Workflow:
    """Dependency graph, timing bounds, occupancy and ordered checks of one version."""
    experiment = store.get(experiment_id, version)
    layout, definitions = service.lab_for(experiment, twin)
    try:
      return build_workflow(experiment, layout, definitions)
    except ValueError as e:
      raise HTTPException(422, str(e)) from None

  @router.get("/planning/objectives")
  def objectives() -> Dict[str, str]:
    return OBJECTIVES

  @router.post("/experiments/{experiment_id}/plans", response_model=Comparison)
  def plans(experiment_id: str, request: PlansRequest) -> Comparison:
    """Plan one version with several objectives and compare. Nothing is stored."""
    experiment = store.get(experiment_id, request.version)
    layout, definitions = service.lab_for(experiment, twin)
    try:
      return compare(experiment, layout, definitions, request.objectives)
    except ValueError as e:
      raise HTTPException(422, str(e)) from None

  @router.post("/experiments/{experiment_id}/schedule", response_model=ScheduleResponse)
  def store_schedule(experiment_id: str, request: ScheduleRequest) -> ScheduleResponse:
    """Plan on the server with the chosen objective and store the result as a new version.
    The client never supplies times."""
    base = store.get(experiment_id, request.base_version)
    layout, definitions = service.lab_for(base, twin)
    try:
      result = plan(base, layout, definitions, request.objective, request.allocation)
    except ValueError as e:
      raise HTTPException(422, str(e)) from None
    if not result.complete:
      raise HTTPException(422, "the plan is incomplete: " + "; ".join(i.message for i in result.issues if i.severity == "error"))
    change = {"type": "set_schedule", "schedule": result.to_schedule().model_dump(mode="json")}
    saved, entries, _ = service.commit_changes(store, experiment_id, request.base_version, [change], Source.USER, twin)
    return ScheduleResponse(experiment=saved, plan=result, summary=summarize(entries),
                            validation=service.validate(saved, twin))

  @router.get("/experiments/{experiment_id}/history", response_model=List[HistoryEntry])
  def history(experiment_id: str) -> List[HistoryEntry]:
    return store.history(experiment_id)

  @router.post("/experiments/{experiment_id}/changes", response_model=ChangeResponse)
  def change(experiment_id: str, request: ChangeRequest) -> ChangeResponse:
    try:
      if request.preview:
        base = store.get(experiment_id, request.base_version)
        result, entries, notes = service.propose(base, request.changes, twin, request.source)
        applied = False
      else:
        result, entries, notes = service.commit_changes(
          store, experiment_id, request.base_version, request.changes, request.source, twin,
        )
        applied = bool(entries)
    except ChangeRejected as e:
      raise HTTPException(422, {"message": str(e), "issues": [i.model_dump() for i in e.issues]}) from None
    return ChangeResponse(applied=applied, experiment=result, diff=entries, summary=summarize(entries),
                          notes=notes, validation=service.validate(result, twin))

  @router.post("/experiments/{experiment_id}/revert", response_model=ExperimentView)
  def revert(experiment_id: str, request: RevertRequest) -> ExperimentView:
    return view(service.revert(store, experiment_id, request.to_version, request.base_version))

  @router.get("/experiments/{experiment_id}/export")
  def export(experiment_id: str, version: Optional[int] = None) -> Response:
    experiment = store.get(experiment_id, version)
    package = {"format": "labsim.experiment", "experiment": json.loads(experiment.model_dump_json())}
    return Response(
      json.dumps(package, indent=2), media_type="application/json",
      headers={"Content-Disposition":
               f'attachment; filename="{experiment.id}.v{experiment.version}.labsim-experiment.json"'},
    )

  @router.delete("/experiments/{experiment_id}", status_code=204)
  def delete(experiment_id: str) -> Response:
    store.delete(experiment_id)
    if on_delete is not None:
      on_delete(experiment_id)
    return Response(status_code=204)

  return router
