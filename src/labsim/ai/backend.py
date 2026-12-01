"""The model behind the assistant. `ClaudeBackend` calls the Claude API with structured output;
tests use any object with the same `complete` method."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Protocol

from labsim.ai.schema import AssistantOutput

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "medium"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class BackendError(Exception):
  """The model could not produce a usable answer (declined, truncated, unreachable)."""


@dataclass
class Completion:
  output: AssistantOutput
  model: str
  usage: Dict[str, int] = field(default_factory=dict)


class Backend(Protocol):
  model: str

  def complete(self, system: str, user: str) -> Completion: ...


def credentials_available() -> bool:
  """Whether the Anthropic SDK can find credentials (env vars, an `ant auth login` profile,
  or workload identity federation), without calling the API."""
  if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
    return True
  if os.environ.get("ANTHROPIC_FEDERATION_RULE_ID") and os.environ.get("ANTHROPIC_ORGANIZATION_ID"):
    return True
  config = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "anthropic"
  return config.is_dir() and any(config.iterdir())


class ClaudeBackend:
  """One request per user message: adaptive thinking (always on for this model), effort set
  explicitly, a cached system prompt, the AssistantOutput schema as structured output, and
  server-side refusal fallbacks."""

  def __init__(self, model: Optional[str] = None, effort: Optional[str] = None, client: Any = None) -> None:
    self.model = model or os.environ.get("LABSIM_AI_MODEL", DEFAULT_MODEL)
    self.effort = effort or os.environ.get("LABSIM_AI_EFFORT", DEFAULT_EFFORT)
    if client is None:
      import anthropic  # imported lazily so the app runs without the assistant
      client = anthropic.Anthropic()
    self.client = client

  def complete(self, system: str, user: str) -> Completion:
    import anthropic
    try:
      response = self.client.beta.messages.parse(
        model=self.model,
        max_tokens=16000,
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": user}],
        output_format=AssistantOutput,
        output_config={"effort": self.effort},
        betas=[FALLBACK_BETA],
        fallbacks="default",
      )
    except anthropic.AuthenticationError:
      raise BackendError("Anthropic credentials were rejected; check ANTHROPIC_API_KEY or `ant auth login`") from None
    except anthropic.RateLimitError:
      raise BackendError("the Claude API is rate-limiting requests; try again shortly") from None
    except anthropic.BadRequestError as e:
      raise BackendError(f"the Claude API rejected the request: {e.message}") from None
    except anthropic.APIStatusError as e:
      raise BackendError(f"the Claude API returned an error ({e.status_code})") from None
    except anthropic.APIConnectionError:
      raise BackendError("could not reach the Claude API") from None

    if response.stop_reason == "refusal":
      category = getattr(response.stop_details, "category", None) if response.stop_details else None
      raise BackendError(f"the model declined this request{f' ({category})' if category else ''}")
    if response.stop_reason == "max_tokens":
      raise BackendError("the answer was cut off; try a narrower request")
    if response.parsed_output is None:
      raise BackendError("the model did not return a proposal in the expected format")
    usage = response.usage
    return Completion(
      output=response.parsed_output,
      model=response.model,
      usage={
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_read_input_tokens": usage.cache_read_input_tokens or 0,
      },
    )
