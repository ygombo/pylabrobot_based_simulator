"""HTTP API for the experiment assistant. Proposals are created here and applied only by an
explicit accept."""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from labsim.ai import Assistant, BackendError, Proposal, ProposalProblem, ProposalStore, credentials_available
from labsim.ai.backend import Backend
from labsim.ir import ExperimentStore
from labsim.ir import service
from labsim.twin import TwinStore


class ProposeRequest(BaseModel):
  prompt: str = Field(min_length=1, max_length=4000)
  experiment_id: Optional[str] = None
  lab_id: Optional[str] = None
  thread_id: Optional[str] = Field(default=None, pattern=r"^thr_[0-9a-z]{6,32}$",
                                   description="The conversation on the Design page")


class ApplyRequest(BaseModel):
  run: bool = Field(default=False, description="Also store the planner's best schedule and start a simulation")
  speed: Optional[float] = Field(default=None, description="Simulated seconds per wall second; null = as fast as possible")


def make_assistant(twin: TwinStore, experiments: ExperimentStore, root, backend: Optional[Backend] = None) -> Assistant:
  """The configured assistant: a given backend (tests), Claude when credentials exist, or a
  disabled assistant that says why."""
  proposals = ProposalStore(root)
  if backend is not None:
    return Assistant(backend, twin, experiments, proposals)
  if os.environ.get("LABSIM_AI", "").lower() in ("off", "0", "false"):
    return Assistant(None, twin, experiments, proposals, "turned off (LABSIM_AI=off)")
  if not credentials_available():
    return Assistant(None, twin, experiments, proposals,
                     "no Anthropic credentials: set ANTHROPIC_API_KEY or run `ant auth login`, then restart")
  try:
    from labsim.ai import ClaudeBackend
    return Assistant(ClaudeBackend(), twin, experiments, proposals)
  except Exception as e:  # e.g. the anthropic package is missing
    return Assistant(None, twin, experiments, proposals, f"could not start: {e}")


def build_router(assistant: Assistant, twin: TwinStore, experiments: ExperimentStore, runs: Any = None) -> APIRouter:
  router = APIRouter(prefix="/api/assistant")

  @router.get("/status")
  def status() -> Dict[str, Any]:
    backend = assistant.backend
    return {
      "enabled": assistant.enabled,
      "model": getattr(backend, "model", None),
      "effort": getattr(backend, "effort", None),
      "reason": assistant.disabled_reason,
    }

  @router.post("/proposals", response_model=Proposal, status_code=201)
  def propose(request: ProposeRequest) -> Proposal:
    if not assistant.enabled:
      raise HTTPException(503, f"The assistant is off: {assistant.disabled_reason}")
    try:
      return assistant.propose(request.prompt, request.experiment_id, request.lab_id, request.thread_id)
    except BackendError as e:
      raise HTTPException(502, str(e)) from None
    except ProposalProblem as e:
      raise HTTPException(422, str(e)) from None

  @router.get("/proposals", response_model=List[Proposal])
  def list_proposals(experiment_id: Optional[str] = None, thread_id: Optional[str] = None) -> List[Proposal]:
    return assistant.proposals.list(experiment_id, thread_id=thread_id)

  @router.get("/proposals/{proposal_id}", response_model=Proposal)
  def get_proposal(proposal_id: str) -> Proposal:
    return assistant.proposals.get(proposal_id)

  @router.post("/proposals/{proposal_id}/apply")
  def apply(proposal_id: str, request: Optional[ApplyRequest] = None) -> Dict[str, Any]:
    proposal, experiment = assistant.apply(proposal_id)
    run_info, run_error = None, None
    if request is not None and request.run and proposal.kind != "scenario":
      experiment, run_info, run_error = _schedule_and_run(experiment, request.speed)
      if run_info is not None:
        proposal.run_id = run_info["id"]
        assistant.proposals.save(proposal)
    return {"proposal": proposal.model_dump(mode="json"), "scenario_id": proposal.applied_scenario_id,
            "experiment": experiment.model_dump(mode="json"),
            "validation": service.validate(experiment, twin).model_dump(mode="json"),
            "run": run_info, "run_error": run_error}

  def _schedule_and_run(experiment, speed):
    """Build & run: the planner's recommended schedule is stored (as the Schedule step's "Store"
    does), then the run starts as the Run step's Start button does. A refusal does not undo
    the experiment; the message says what to fix."""
    from labsim.app.runs_api import RunRefused, start_experiment_run
    from labsim.ir import Source
    from labsim.planning import compare
    if runs is None:
      return experiment, None, "simulation runs are not available here"
    report = service.validate(experiment, twin)
    if not report.ok:
      errors = sum(1 for i in report.issues if i.severity.value == "error")
      return experiment, None, f"the experiment has {errors} validation error(s); fix them in the Protocol step, then run it"
    layout, definitions = service.lab_for(experiment, twin)
    try:
      comparison = compare(experiment, layout, definitions)
    except ValueError as e:
      return experiment, None, f"it cannot be planned: {e}"
    best = comparison.plans[comparison.recommended]
    if not best.complete:
      return experiment, None, "the planner could not schedule every step"
    change = {"type": "set_schedule", "schedule": best.to_schedule().model_dump(mode="json")}
    experiment, _, _ = service.commit_changes(experiments, experiment.id, experiment.version, [change],
                                              Source.USER, twin, history_source="planner")
    try:
      run = start_experiment_run(runs, twin, experiment, best.objective, best.allocation, speed=speed)
    except RunRefused as e:
      return experiment, None, str(e)
    return experiment, run.info.model_dump(mode="json"), None

  @router.post("/proposals/{proposal_id}/reject", response_model=Proposal)
  def reject(proposal_id: str) -> Proposal:
    return assistant.reject(proposal_id)

  return router
