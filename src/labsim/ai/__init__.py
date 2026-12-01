"""Experiment assistant: natural language -> validated Experiment IR proposals (see assistant.py)."""

from labsim.ai.assistant import Assistant, Proposal, ProposalProblem, ProposalStore, quote_verified
from labsim.ai.backend import Backend, BackendError, ClaudeBackend, Completion, credentials_available
from labsim.ai.schema import AssistantOutput, NewExperiment, ProposedChange, ValueSpec

__all__ = [
  "Assistant", "AssistantOutput", "Backend", "BackendError", "ClaudeBackend", "Completion",
  "NewExperiment", "Proposal", "ProposalProblem", "ProposalStore", "ProposedChange", "ValueSpec",
  "credentials_available", "quote_verified",
]
