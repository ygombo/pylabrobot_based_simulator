"""HTTP API for simulation runs (labsim.engine): start, watch (server-sent events), control, and
save results into the experiment."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import anyio
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from labsim.engine.process import SPEEDS, RunInfo, RunManager
from labsim.ir import ExperimentStore, Source, service
from labsim.ir.models import OperationOutput, Results, schedule_fingerprint
from labsim.planning import OBJECTIVES, plan
from labsim.twin import TwinStore
from labsim.workflow import build_workflow


class StartRunRequest(BaseModel):
  version: Optional[int] = None
  objective: Optional[str] = None
  allocation: Optional[str] = None
  speed: Optional[float] = Field(default=None, description="Simulated seconds per wall second; null = as fast as possible")
  seed: int = 0


class ControlRequest(BaseModel):
  cmd: str = Field(pattern="^(pause|resume|step|speed|stop)$")
  value: Optional[float] = None


class SaveRequest(BaseModel):
  use_measured_durations: bool = False


def build_router(runs: RunManager, twin: TwinStore, store: ExperimentStore) -> APIRouter:
  router = APIRouter(prefix="/api")

  def get_run(run_id: str):
    try:
      return runs.get(run_id)
    except KeyError:
      raise HTTPException(404, f"no run {run_id!r}") from None

  @router.post("/experiments/{experiment_id}/runs", response_model=RunInfo, status_code=201)
  def start(experiment_id: str, request: StartRunRequest) -> RunInfo:
    experiment = store.get(experiment_id, request.version)
    layout, definitions = service.lab_for(experiment, twin)
    objective, allocation = request.objective, request.allocation
    if objective is None:  # the stored schedule's objective when it is current
      fresh = experiment.schedule is not None and experiment.schedule.fingerprint == schedule_fingerprint(experiment)
      objective = experiment.schedule.objective if fresh else "makespan"
      allocation = allocation or (experiment.schedule.allocation if fresh else None)
    if objective not in OBJECTIVES:
      raise HTTPException(422, f"unknown objective {objective!r}")
    if request.speed is not None and request.speed <= 0:
      raise HTTPException(422, "speed must be positive (or null for as fast as possible)")
    try:
      workflow = build_workflow(experiment, layout, definitions)
      predicted = plan(experiment, layout, definitions, objective, allocation, workflow=workflow)
    except ValueError as e:
      raise HTTPException(422, f"cannot run: {e}") from None
    run = runs.start(
      json.loads(experiment.model_dump_json()), json.loads(layout.model_dump_json()) if layout else None,
      [json.loads(d.model_dump_json()) for d in (definitions or {}).values()],
      objective, allocation, request.seed, request.speed,
      workflow=json.loads(workflow.model_dump_json()), plan=json.loads(predicted.model_dump_json()),
    )
    return run.info

  @router.get("/runs", response_model=List[RunInfo])
  def list_runs(experiment_id: Optional[str] = None) -> List[RunInfo]:
    return runs.list(experiment_id)

  @router.get("/runs/speeds")
  def speeds() -> List[Optional[float]]:
    return list(SPEEDS)

  @router.get("/runs/{run_id}")
  def get(run_id: str) -> Dict[str, Any]:
    run = get_run(run_id)
    return {"info": run.info.model_dump(mode="json"), "state": run.state.model_dump(mode="json"),
            "progress": run.state.progress}

  @router.get("/runs/{run_id}/events")
  def events(run_id: str, after: int = 0, wait: float = 0.0) -> List[Dict[str, Any]]:
    run = get_run(run_id)
    items = run.wait(after, min(wait, 30.0)) if wait > 0 else [e for e in run.events if e.seq > after]
    return [e.model_dump(mode="json") for e in items]

  @router.get("/runs/{run_id}/stream")
  async def stream(run_id: str, after: int = 0) -> StreamingResponse:
    run = get_run(run_id)

    async def generate():
      last = after
      while True:
        items = await anyio.to_thread.run_sync(run.wait, last, 10.0)
        for e in items:
          last = e.seq
          yield f"id: {e.seq}\nevent: sim\ndata: {e.model_dump_json()}\n\n"
        if run.finished and not [e for e in run.events if e.seq > last]:
          yield f"event: end\ndata: {json.dumps(run.info.model_dump(mode='json'))}\n\n"
          return
        if not items:
          yield ": keep-alive\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

  @router.post("/runs/{run_id}/control")
  def control(run_id: str, request: ControlRequest) -> Dict[str, Any]:
    run = get_run(run_id)
    message: Dict[str, Any] = {"cmd": request.cmd}
    if request.cmd == "speed":
      message["value"] = request.value
    try:
      run.control(message)
    except RuntimeError as e:
      raise HTTPException(409, str(e)) from None
    return {"ok": True}

  @router.post("/runs/{run_id}/save")
  def save(run_id: str, request: SaveRequest) -> Dict[str, Any]:
    """Store the run's results in the experiment version it ran (a new version), marked simulated."""
    run = get_run(run_id)
    if not run.finished or not run.info.result:
      raise HTTPException(409, "the run has not finished")
    result = run.info.result
    if run.info.scenario_id:
      raise HTTPException(409, f"this run simulated the scenario {run.info.scenario_name!r}, not the experiment; "
                               "its results cannot be saved into the experiment")
    if run.info.status not in ("completed",):
      raise HTTPException(409, f"the run {run.info.status}; only completed runs can be saved")
    outputs = [OperationOutput(operation_id=op, kind="simulated", data=data)
               for op, data in result.get("outputs", {}).items()]
    results = Results(
      outputs=outputs,
      errors=[f"{op}: {msg}" for op, msg in {**result.get("failures", {}), **result.get("skipped", {})}.items()],
      warnings=list(result.get("warnings", [])), recording_id=run.info.id,
    )
    changes: List[Dict[str, Any]] = [{"type": "set_results", "results": results.model_dump(mode="json")}]
    if request.use_measured_durations:
      for op, seconds in result.get("durations", {}).items():
        if op in result.get("outputs", {}):
          changes.append({"type": "update_operation", "id": op,
                          "fields": {"estimated_duration_s": seconds, "duration_source": Source.SIMULATED.value}})
    saved, entries, notes = service.commit_changes(store, run.info.experiment_id, run.info.version, changes,
                                                   Source.USER, twin, history_source="simulation")
    runs.mark_saved(run, saved.version)
    return {"experiment": saved.model_dump(mode="json"), "notes": notes,
            "validation": service.validate(saved, twin).model_dump(mode="json")}

  return router
