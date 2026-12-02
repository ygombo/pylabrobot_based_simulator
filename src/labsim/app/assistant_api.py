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


def build_router(assistant: Assistant, twin: TwinStore, experiments: ExperimentStore) -> APIRouter:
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
      return assistant.propose(request.prompt, request.experiment_id, request.lab_id)
    except BackendError as e:
      raise HTTPException(502, str(e)) from None
    except ProposalProblem as e:
      raise HTTPException(422, str(e)) from None

  @router.get("/proposals", response_model=List[Proposal])
  def list_proposals(experiment_id: Optional[str] = None) -> List[Proposal]:
    return assistant.proposals.list(experiment_id)

  @router.get("/proposals/{proposal_id}", response_model=Proposal)
  def get_proposal(proposal_id: str) -> Proposal:
    return assistant.proposals.get(proposal_id)

  @router.post("/proposals/{proposal_id}/apply")
  def apply(proposal_id: str) -> Dict[str, Any]:
    proposal, experiment = assistant.apply(proposal_id)
    return {"proposal": proposal.model_dump(mode="json"), "scenario_id": proposal.applied_scenario_id,
            "experiment": experiment.model_dump(mode="json"),
            "validation": service.validate(experiment, twin).model_dump(mode="json")}

  @router.post("/proposals/{proposal_id}/reject", response_model=Proposal)
  def reject(proposal_id: str) -> Proposal:
    return assistant.reject(proposal_id)

  return router
