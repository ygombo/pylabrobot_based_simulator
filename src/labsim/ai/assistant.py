"""The experiment assistant: prompt -> validated proposal -> (on acceptance) new IR version.

The model only proposes. This module turns its structured output into IR changes, decides the
provenance of every value (a value counts as the user's only if the model quotes the user's own
words and the quote is really there), previews the result with the same change layer the UI
uses, and retries once with the app's error message when the proposal is unusable. Nothing is
stored as part of the experiment until a person accepts the proposal. Every proposal is kept
(data/assistant/) as an audit trail.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

from labsim.ai.backend import Backend, BackendError, Completion
from labsim.ai.context import experiment_text, system_prompt, user_message, whatif_text
from labsim.ai.schema import AssistantOutput, ValueSpec
from labsim.ir import service
from labsim.ir.changes import ApplyContext, ChangeRejected, DiffEntry, apply_changes, summarize
from labsim.ir.models import Experiment, Source
from labsim.ir.store import ExperimentStore, new_experiment_id
from labsim.ir.templates import PROTOCOL_TEMPLATES
from labsim.ir.validation import ExperimentReport
from labsim.twin.store import Conflict, NotFound, TwinStore

MAX_ATTEMPTS = 2


class ProposalProblem(Exception):
  """The model's output cannot be used as is; the message goes back to the model."""


class ValueView(BaseModel):
  name: str
  value: Any
  unit: Optional[str] = None
  source: str  # user | ai_recommendation
  quote: Optional[str] = None


class Proposal(BaseModel):
  id: str
  created_at: datetime
  status: Literal["pending", "applied", "rejected", "answered", "failed"]
  kind: Literal["create", "modify", "scenario", "answer"]
  prompt: str
  experiment_id: Optional[str] = None
  base_version: Optional[int] = None
  lab_id: Optional[str] = None
  reply: str = ""
  missing_information: List[str] = Field(default_factory=list)
  assumptions: List[str] = Field(default_factory=list)
  suggested_objective: Optional[str] = None
  values: List[ValueView] = Field(default_factory=list)
  change_summaries: List[str] = Field(default_factory=list)
  changes: List[Dict[str, Any]] = Field(default_factory=list)
  candidate: Optional[Dict[str, Any]] = None
  diff: List[DiffEntry] = Field(default_factory=list)
  summary: str = ""
  notes: List[str] = Field(default_factory=list)
  validation: Optional[ExperimentReport] = None
  errors: List[str] = Field(default_factory=list)
  attempts: int = 0
  model: Optional[str] = None
  usage: Dict[str, int] = Field(default_factory=dict)
  scenario: Optional[Dict[str, Any]] = Field(default=None, description="A proposed what-if scenario and its planned result")
  applied_scenario_id: Optional[str] = None
  applied_experiment_id: Optional[str] = None
  applied_version: Optional[int] = None


class ProposalStore:
  def __init__(self, root: Path) -> None:
    self.dir = Path(root) / "assistant" / "proposals"
    self.dir.mkdir(parents=True, exist_ok=True)

  def save(self, proposal: Proposal) -> Proposal:
    path = self.dir / f"{proposal.id}.json"
    fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      f.write(proposal.model_dump_json(indent=2))
    os.replace(tmp, path)
    return proposal

  def get(self, proposal_id: str) -> Proposal:
    if not re.fullmatch(r"prop_[0-9a-f]{12}", proposal_id):
      raise NotFound(proposal_id)
    path = self.dir / f"{proposal_id}.json"
    if not path.exists():
      raise NotFound(proposal_id)
    return Proposal.model_validate_json(path.read_text(encoding="utf-8"))

  def list(self, experiment_id: Optional[str] = None, limit: int = 50) -> List[Proposal]:
    items = [Proposal.model_validate_json(p.read_text(encoding="utf-8")) for p in self.dir.glob("prop_*.json")]
    if experiment_id is not None:
      items = [p for p in items if p.experiment_id == experiment_id or p.applied_experiment_id == experiment_id]
    return sorted(items, key=lambda p: p.created_at)[-limit:]


def _normalize(text: str) -> str:
  text = text.replace("µ", "u").replace("μ", "u").replace("°", " ")
  return re.sub(r"\s+", " ", text).strip().lower()


def quote_verified(quote: Optional[str], prompt: str) -> bool:
  return bool(quote and _normalize(quote) and _normalize(quote) in _normalize(prompt))


def _parse_values(specs: List[ValueSpec], prompt: str) -> Tuple[Dict[str, Any], Dict[str, Any], List[ValueView]]:
  """(values the user stated, values the assistant recommends, views for the UI)."""
  stated: Dict[str, Any] = {}
  recommended: Dict[str, Any] = {}
  views = []
  for spec in specs:
    try:
      value = json.loads(spec.value_json)
    except json.JSONDecodeError:
      raise ProposalProblem(f"value_json for {spec.name!r} is not JSON: {spec.value_json!r}") from None
    if spec.name in stated or spec.name in recommended:
      raise ProposalProblem(f"parameter {spec.name!r} is given twice")
    if quote_verified(spec.quote, prompt):
      stated[spec.name] = value
      views.append(ValueView(name=spec.name, value=value, source="user", quote=spec.quote))
    else:
      recommended[spec.name] = value
      views.append(ValueView(name=spec.name, value=value, source="ai_recommendation"))
  return stated, recommended, views


class Assistant:
  def __init__(self, backend: Optional[Backend], twin: TwinStore, experiments: ExperimentStore,
               proposals: ProposalStore, disabled_reason: Optional[str] = None) -> None:
    self.backend = backend
    self.twin = twin
    self.experiments = experiments
    self.proposals = proposals
    self.disabled_reason = disabled_reason if backend is None else None
    # Set by the app: what-if scenarios (proposed scenarios are stored there on acceptance) and
    # simulation runs (their outcomes are part of the context).
    self.scenarios: Any = None
    self.runs: Any = None

  @property
  def enabled(self) -> bool:
    return self.backend is not None

  # Context.

  def _context(self, prompt: str, experiment: Optional[Experiment], lab_id: Optional[str],
               feedback: Optional[str]) -> str:
    definitions = self.twin.definitions()
    labs = [self.twin.get_lab(s.id) for s in self.twin.list_labs()]
    section = None
    if experiment is not None:
      layout, defs = service.lab_for(experiment, self.twin)
      report = service.validate(experiment, self.twin)
      workflow = comparison = None
      try:
        from labsim.workflow import build_workflow
        from labsim.planning import compare
        workflow = build_workflow(experiment, layout, defs)
        comparison = compare(experiment, layout, defs)
      except ValueError:
        pass  # inconsistent IR: validation already says why
      section = experiment_text(experiment, report, workflow, comparison)
      analysis = self._whatif(experiment, layout, defs)
      if analysis:
        section += "\n" + analysis
    history = [{"prompt": p.prompt, "reply": p.reply}
               for p in self.proposals.list(experiment.id if experiment else None)
               if experiment is not None and p.status != "failed"]
    return user_message(prompt, labs, definitions, lab_id, section, history, feedback)

  def _whatif(self, experiment: Experiment, layout: Any, defs: Any) -> Optional[str]:
    from labsim.whatif import compare_scenarios
    stored = self.scenarios.list(experiment.id) if self.scenarios is not None else []
    try:
      comparison = compare_scenarios(experiment, layout, defs or {}, stored)
    except (ValueError, ChangeRejected):
      return None
    runs = [r for r in (self.runs.list(experiment.id) if self.runs is not None else [])
            if r.version == experiment.version and r.status != "running"]
    if self.runs is not None:
      from labsim.whatif import simulated_summary
      for r in [comparison.baseline] + comparison.scenarios:
        done = [x for x in runs if x.scenario_id == r.scenario_id and (r.scenario_id or (x.objective == r.objective and not x.injected))]
        r.simulated = simulated_summary(done[-1], r.plan) if done else None
    return whatif_text(comparison, runs)

  # Interpretation of the model's output.

  def _interpret(self, out: AssistantOutput, proposal: Proposal, experiment: Optional[Experiment]) -> None:
    proposal.reply = out.reply
    proposal.missing_information = list(out.missing_information)
    proposal.assumptions = list(out.assumptions)
    proposal.suggested_objective = out.suggested_objective
    if out.intent == "create_experiment" or out.new_experiment is not None:
      self._create(out, proposal)
    elif out.intent == "propose_scenario" or out.scenario is not None:
      if experiment is None:
        raise ProposalProblem("no experiment is selected; a scenario varies an existing experiment")
      self._scenario(out, proposal, experiment)
    elif out.parameter_updates or out.other_changes:
      if experiment is None:
        raise ProposalProblem("no experiment is selected, so there is nothing to modify; use create_experiment")
      self._modify(out, proposal, experiment)
    else:
      proposal.kind = "answer"
      proposal.status = "answered"

  def _create(self, out: AssistantOutput, proposal: Proposal) -> None:
    spec = out.new_experiment
    if spec is None:
      raise ProposalProblem("intent create_experiment needs new_experiment")
    template = PROTOCOL_TEMPLATES.get(spec.template)
    if template is None:
      raise ProposalProblem(f"unknown template {spec.template!r}; choose one of {sorted(PROTOCOL_TEMPLATES)}")
    stated, recommended, views = _parse_values(spec.values, proposal.prompt)
    known = {p.name for p in template.parameters}
    unknown = sorted((set(stated) | set(recommended)) - known)
    if unknown:
      raise ProposalProblem(f"template {template.id} has no parameters {unknown}; its parameters are {sorted(known)}")
    lab_id = spec.lab_id or proposal.lab_id
    if lab_id is not None:
      try:
        self.twin.get_lab(lab_id)
      except NotFound:
        raise ProposalProblem(f"there is no lab {lab_id!r}") from None
    candidate = template.instantiate(new_experiment_id(), spec.name or template.name,
                                     {**recommended, **stated}, Source.AI, lab_id)
    # Values the user stated (verified quotes) carry the user's provenance.
    params = []
    for p in candidate.protocol.parameters:
      view = next((v for v in views if v.name == p.name), None)
      if view is not None and view.source == "user":
        p = p.model_copy(update={"source": Source.USER, "note": f"from your request: “{view.quote}”"})
      params.append(p)
    candidate = Experiment.model_validate({
      **candidate.model_dump(mode="json"),
      "protocol": {**candidate.protocol.model_dump(mode="json"), "parameters": [p.model_dump(mode="json") for p in params]},
    })
    if lab_id is not None:
      layout, defs = service.lab_for(candidate, self.twin)
      if layout is not None:
        candidate, notes = apply_changes(candidate, [{"type": "auto_assign"}], ApplyContext(layout=layout, definitions=defs))
        proposal.notes += notes
    for name, unit in ((p.name, p.unit) for p in candidate.protocol.parameters):
      for v in views:
        if v.name == name:
          v.unit = unit
    proposal.kind = "create"
    proposal.values = views
    proposal.candidate = candidate.model_dump(mode="json")
    proposal.validation = service.validate(candidate, self.twin)
    proposal.summary = (f"new experiment from template {template.name}: {len(candidate.operations)} operations, "
                        f"{len(candidate.resources)} resources")
    proposal.change_summaries = [f"Create “{candidate.name}” ({template.name})"]

  def _modify(self, out: AssistantOutput, proposal: Proposal, experiment: Experiment) -> None:
    stated, recommended, views = _parse_values(out.parameter_updates, proposal.prompt)
    changes: List[Dict[str, Any]] = []
    if stated:
      changes.append({"type": "set_parameters", "values": stated, "source": Source.USER.value})
    if recommended:
      changes.append({"type": "set_parameters", "values": recommended, "source": Source.AI.value})
    others = []
    for change in out.other_changes:
      try:
        data = json.loads(change.change_json)
      except json.JSONDecodeError:
        raise ProposalProblem(f"change_json is not JSON: {change.change_json[:200]!r}") from None
      if not isinstance(data, dict):
        raise ProposalProblem("each change_json must be one JSON object")
      others.append(data)
    try:
      changes += service.stamp_source(others, Source.AI)  # assistant provenance; no schedules, no "validated"
      candidate, entries, notes = service.propose(experiment, changes, self.twin, Source.USER)
    except ChangeRejected as e:
      raise ProposalProblem(str(e)) from None
    units = {p.name: p.unit for p in experiment.protocol.parameters}
    for v in views:
      v.unit = units.get(v.name)
    proposal.kind = "modify"
    proposal.values = views
    proposal.changes = changes
    proposal.diff = entries
    proposal.summary = summarize(entries)
    proposal.notes += notes
    proposal.validation = service.validate(candidate, self.twin)
    proposal.change_summaries = (
      [f"Set {v.name} = {json.dumps(v.value)}{' ' + v.unit if v.unit else ''}" for v in views]
      + [c.summary for c in out.other_changes]
    )
    if not entries:
      proposal.notes.append("this proposal would not change anything")

  def _scenario(self, out: AssistantOutput, proposal: Proposal, experiment: Experiment) -> None:
    """A what-if scenario, validated and planned exactly as one the user makes (labsim.whatif)."""
    from pydantic import ValidationError
    from labsim.whatif import Scenario, Variation, compare_scenarios
    spec = out.scenario
    if spec is None:
      raise ProposalProblem("intent propose_scenario needs scenario")
    try:
      data = json.loads(spec.variation_json)
    except json.JSONDecodeError:
      raise ProposalProblem(f"variation_json is not JSON: {spec.variation_json[:200]!r}") from None
    try:
      variation = Variation.model_validate(data)
    except ValidationError as e:
      problems = "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()[:4])
      raise ProposalProblem(f"variation_json is not a valid variation: {problems}") from None
    if variation.is_empty():
      raise ProposalProblem("the variation changes nothing")
    layout, defs = service.lab_for(experiment, self.twin)
    trial = Scenario(id="proposed", experiment_id=experiment.id, name=spec.name or "AI scenario", variation=variation,
                     source="ai", rationale=spec.rationale)
    try:
      comparison = compare_scenarios(experiment, layout, defs or {}, [trial])
    except ValueError as e:
      raise ProposalProblem(f"the experiment cannot be planned: {e}") from None
    r = comparison.scenarios[0]
    invalid = [i.message for i in r.issues if i.code == "scenario_invalid"]
    if invalid:
      raise ProposalProblem(invalid[0])
    stored = self.scenarios.list(experiment.id) if self.scenarios is not None else []
    same = next((s for s in stored if s.variation == variation), None)
    if same is not None:
      proposal.notes.append(f"the What-if tab already has this scenario: {same.name}")
    base = comparison.baseline
    proposal.kind = "scenario"
    proposal.scenario = {
      "name": trial.name, "rationale": spec.rationale, "variation": json.loads(variation.model_dump_json()),
      "feasible": r.feasible, "makespan_s": r.makespan_s, "baseline_s": base.makespan_s, "delta_s": r.delta_s,
      "bottleneck": r.bottleneck.summary, "failures": r.failures,
      "issues": [i.message for i in r.issues if i.severity != "info"],
    }
    proposal.change_summaries = list(r.changes)
    proposal.summary = (f"scenario {trial.name}: planned {r.makespan_s:.0f} s against {base.makespan_s:.0f} s"
                        if r.makespan_s is not None else f"scenario {trial.name}: cannot be planned")

  # Public API.

  def propose(self, prompt: str, experiment_id: Optional[str] = None, lab_id: Optional[str] = None) -> Proposal:
    if self.backend is None:
      raise BackendError(self.disabled_reason or "the assistant is disabled")
    prompt = prompt.strip()
    if not prompt:
      raise ProposalProblem("empty message")
    experiment = self.experiments.get(experiment_id) if experiment_id else None
    proposal = Proposal(
      # Full resolution: several proposals can be made within one second, and lists are ordered by time.
      id=f"prop_{uuid.uuid4().hex[:12]}", created_at=datetime.now(timezone.utc), status="pending", kind="answer",
      prompt=prompt, experiment_id=experiment_id, base_version=experiment.version if experiment else None,
      lab_id=lab_id or (experiment.lab_id if experiment else None),
    )
    system = system_prompt()
    feedback: Optional[str] = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
      proposal.attempts = attempt
      completion: Completion = self.backend.complete(system, self._context(prompt, experiment, proposal.lab_id, feedback))
      proposal.model = completion.model
      for key, value in completion.usage.items():
        proposal.usage[key] = proposal.usage.get(key, 0) + value
      try:
        self._interpret(completion.output, proposal, experiment)
        break
      except ProposalProblem as e:
        proposal.errors.append(str(e))
        feedback = f"{e}\nYour output was:\n{completion.output.model_dump_json()}"
    else:
      proposal.status = "failed"
      proposal.reply = completion.output.reply
    return self.proposals.save(proposal)

  def apply(self, proposal_id: str) -> Tuple[Proposal, Experiment]:
    proposal = self.proposals.get(proposal_id)
    if proposal.status != "pending" or proposal.kind == "answer":
      raise Conflict(f"proposal {proposal_id} is {proposal.status}; only pending proposals can be applied")
    if proposal.kind == "scenario":
      return self._keep_scenario(proposal)
    if proposal.kind == "create":
      candidate = Experiment.model_validate(proposal.candidate)
      experiment = self.experiments.create(candidate, source=Source.AI.value,
                                           summary=f"created by the assistant: {proposal.prompt[:120]}")
    else:
      experiment, _, _ = service.commit_changes(
        self.experiments, proposal.experiment_id, proposal.base_version, proposal.changes,
        Source.USER, self.twin, history_source=Source.AI.value,
      )
    proposal.status = "applied"
    proposal.applied_experiment_id = experiment.id
    proposal.applied_version = experiment.version
    self.proposals.save(proposal)
    return proposal, experiment

  def _keep_scenario(self, proposal: Proposal) -> Tuple[Proposal, Experiment]:
    """Store an accepted scenario beside the experiment. Nothing is simulated or changed."""
    from labsim.whatif import Scenario, Variation, derive, new_scenario_id
    if self.scenarios is None:
      raise Conflict("what-if scenarios are not available here")
    experiment = self.experiments.get(proposal.experiment_id)
    spec = proposal.scenario or {}
    variation = Variation.model_validate(spec.get("variation", {}))
    layout, defs = service.lab_for(experiment, self.twin)
    try:
      derive(experiment, layout, defs or {}, variation)  # it must still apply to the latest version
    except ChangeRejected as e:
      raise Conflict(f"the scenario no longer applies to version {experiment.version}: {e}") from None
    scenario = self.scenarios.add(Scenario(
      id=new_scenario_id(), experiment_id=experiment.id, name=spec.get("name", "AI scenario")[:120],
      description=proposal.prompt[:2000], variation=variation, source="ai", rationale=spec.get("rationale", "")[:2000]))
    proposal.status = "applied"
    proposal.applied_scenario_id = scenario.id
    proposal.applied_experiment_id = experiment.id
    self.proposals.save(proposal)
    return proposal, experiment

  def reject(self, proposal_id: str) -> Proposal:
    proposal = self.proposals.get(proposal_id)
    if proposal.status != "pending":
      raise Conflict(f"proposal {proposal_id} is {proposal.status}")
    proposal.status = "rejected"
    return self.proposals.save(proposal)
