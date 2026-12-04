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
from labsim.ai.schema import AssistantOutput, NewLab, ValueSpec
from labsim.ir import service
from labsim.ir.changes import ApplyContext, ChangeRejected, DiffEntry, apply_changes, summarize
from labsim.ir.models import Experiment, Source
from labsim.ir.store import ExperimentStore, new_experiment_id
from labsim.ir.templates import PROTOCOL_TEMPLATES
from labsim.ir.validation import ExperimentReport
from labsim.twin.builder import LabRequestError, build_lab
from labsim.twin.models import LabLayout
from labsim.twin.store import Conflict, NotFound, TwinStore, new_lab_id

MAX_ATTEMPTS = 2
DESIGN_ATTEMPTS = 3  # a protocol written step by step gets one more round of the app's error messages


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
  status: Literal["pending", "applied", "rejected", "answered", "failed", "superseded"]
  kind: Literal["create", "modify", "scenario", "answer"]
  prompt: str
  thread_id: Optional[str] = Field(default=None, description="The conversation this message belongs to (the Design page)")
  designed: bool = Field(default=False, description="A protocol written step by step (no template)")
  lab: Optional[Dict[str, Any]] = Field(default=None, description="A new lab to build with the experiment (not saved yet)")
  preview: Optional[Dict[str, Any]] = Field(default=None, description="What the planner makes of the result")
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
  applied_lab_id: Optional[str] = None
  run_id: Optional[str] = Field(default=None, description="The simulation started when it was applied")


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

  def list(self, experiment_id: Optional[str] = None, limit: int = 50, thread_id: Optional[str] = None) -> List[Proposal]:
    items = [Proposal.model_validate_json(p.read_text(encoding="utf-8")) for p in self.dir.glob("prop_*.json")]
    if thread_id is not None:
      items = [p for p in items if p.thread_id == thread_id]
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
               feedback: Optional[str], thread_id: Optional[str] = None) -> str:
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
      results = self._results(experiment)
      if results:
        section += "\n" + results
    if thread_id is not None:
      turns = [p for p in self.proposals.list(thread_id=thread_id) if p.status != "failed"]
    elif experiment is not None:
      turns = [p for p in self.proposals.list(experiment.id) if p.status != "failed"]
    else:
      turns = []
    history = [{"prompt": p.prompt, "reply": p.reply} for p in turns]
    draft = next((p for p in reversed(turns) if p.kind == "create" and p.status == "pending"), None)
    if experiment is None and draft is not None:
      section = self._draft_text(draft)
    return user_message(prompt, labs, definitions, lab_id, section, history, feedback)

  def _draft_text(self, draft: Proposal) -> str:
    """A proposed experiment the user has not created yet: what they are talking about."""
    candidate = Experiment.model_validate(draft.candidate)
    lines = ["Draft under discussion (proposed in this conversation, not created yet). If the user asks to change it, "
             "return the whole revised draft again with create_experiment or design_experiment.",
             experiment_text(candidate, draft.validation, None, None)]
    if draft.lab:
      lab = LabLayout.model_validate(draft.lab)
      names = ", ".join(i.name for i in lab.instruments if not i.id.startswith("bench_"))
      lines.append(f"  New lab in the draft: {lab.name}: {names} (new_lab, not saved yet)")
    if draft.preview and draft.preview.get("complete"):
      pv = draft.preview
      lines.append(f"  Planned: total {pv['makespan_s']:.0f} s ({pv['objective']}), busiest {pv.get('bottleneck')}")
    return "\n".join(lines)

  def _results(self, experiment: Experiment) -> Optional[str]:
    """What the latest finished simulation of this version produced, in short: the user may
    ask whether it gave what they wanted."""
    if self.runs is None:
      return None
    runs = [r for r in self.runs.list(experiment.id) if r.version == experiment.version and r.status != "running"]
    if not runs or not runs[-1].result:
      return None
    result = runs[-1].result
    lines = [f"  Latest simulation of this version: {runs[-1].status}, {_round_s(result.get('makespan_s'))} s"]
    for op, data in list((result.get("outputs") or {}).items())[:8]:
      values = data.get("values") if isinstance(data, dict) else None
      if not values or not isinstance(values, list) or not values or not isinstance(values[0], list):
        continue
      cols = len(values[0])
      means = [sum(row[c] for row in values) / len(values) for c in range(cols)]
      what = f"{data.get('mode', 'read')} {data.get('wavelength_nm') or data.get('emission_nm') or ''}".strip()
      lines.append(f"    - {op}: {data.get('labware')} {what}: column means {', '.join(f'{m:.3g}' for m in means)}")
    return "\n".join(lines)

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

  def _interpret(self, out: AssistantOutput, proposal: Proposal, experiment: Optional[Experiment],
                 strict: bool = False) -> None:
    proposal.reply = out.reply
    proposal.missing_information = list(out.missing_information)
    proposal.assumptions = list(out.assumptions)
    proposal.suggested_objective = out.suggested_objective
    proposal.notes, proposal.lab, proposal.preview, proposal.designed = [], None, None, False
    if out.intent == "design_experiment" or out.design is not None:
      self._design(out, proposal, strict)
    elif out.intent == "create_experiment" or out.new_experiment is not None:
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
    lab_id, layout = self._resolve_lab(out, spec.lab_id, proposal)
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
    for name, unit in ((p.name, p.unit) for p in candidate.protocol.parameters):
      for v in views:
        if v.name == name:
          v.unit = unit
    proposal.kind = "create"
    proposal.values = views
    self._finish(candidate, layout, proposal, strict=False)
    proposal.summary = (f"new experiment from template {template.name}: {len(candidate.operations)} operations, "
                        f"{len(candidate.resources)} resources")
    proposal.change_summaries = [f"Create “{candidate.name}” ({template.name})"]

  # Lab, durations, validation and the planner's view, shared by template and designed experiments.

  def _resolve_lab(self, out: AssistantOutput, lab_id: Optional[str], proposal: Proposal) -> Tuple[Optional[str], Optional[LabLayout]]:
    """(lab id, layout): a new lab the model asked for (kept in the proposal until it is
    accepted), the lab it named, or the lab open in the workspace."""
    if out.new_lab is not None:
      layout = self._new_lab(out.new_lab)
      proposal.lab = layout.model_dump(mode="json")
      return layout.id, layout
    lab_id = lab_id or proposal.lab_id
    if lab_id is None:
      return None, None
    try:
      return lab_id, self.twin.get_lab(lab_id)
    except NotFound:
      raise ProposalProblem(f"there is no lab {lab_id!r}; use an id from the list of labs, or new_lab") from None

  def _new_lab(self, spec: NewLab) -> LabLayout:
    try:
      layout, notes = build_lab(new_lab_id(), spec.name, spec.instruments, self.twin.definitions())
    except LabRequestError as e:
      raise ProposalProblem(f"new_lab: {e}") from None
    if notes:
      raise ProposalProblem("new_lab: " + "; ".join(notes))
    return layout

  def _finish(self, candidate: Experiment, layout: Optional[LabLayout], proposal: Proposal, strict: bool) -> None:
    defs = self.twin.definitions()
    if layout is not None:
      try:
        candidate, notes = apply_changes(candidate, [{"type": "auto_assign"}], ApplyContext(layout=layout, definitions=defs))
      except ChangeRejected as e:
        raise ProposalProblem(str(e)) from None
      proposal.notes += notes
    if proposal.designed:
      candidate = with_estimated_durations(candidate, layout, defs)
    report = service.validate(candidate, self.twin, layout=layout)
    errors = [i for i in report.issues if i.severity.value == "error"]
    if errors and strict:
      raise ProposalProblem("the experiment does not validate: " + "; ".join(f"{i.code}: {i.message}" for i in errors[:8]))
    proposal.candidate = candidate.model_dump(mode="json")
    proposal.validation = report
    proposal.preview = None if errors else plan_preview(candidate, layout, defs)

  def _design(self, out: AssistantOutput, proposal: Proposal, strict: bool) -> None:
    """An experiment written operation by operation (no template fits). The model's JSON
    becomes an Experiment only through the IR's own validation; its errors go back to the model."""
    from pydantic import ValidationError
    spec = out.design
    if spec is None:
      raise ProposalProblem("intent design_experiment needs design")
    try:
      data = json.loads(spec.experiment_json)
    except json.JSONDecodeError:
      raise ProposalProblem(f"experiment_json is not JSON: {spec.experiment_json[:200]!r}") from None
    if not isinstance(data, dict):
      raise ProposalProblem("experiment_json must be one JSON object")
    protocol = data.get("protocol") or {}
    if not isinstance(protocol, dict):
      raise ProposalProblem("experiment_json.protocol must be an object")
    lab_id, layout = self._resolve_lab(out, spec.lab_id, proposal)
    objects = lambda key, src=data: [x for x in (src.get(key) or []) if isinstance(x, dict)]
    raw = {
      "id": new_experiment_id(), "name": (spec.name or protocol.get("name") or "Assistant experiment")[:200],
      "description": data.get("description") or "", "objective": data.get("objective") or "", "lab_id": lab_id,
      "protocol": {
        "name": protocol.get("name") or spec.name or "Assistant protocol", "template": None, "detached": True,
        "parameters": [{**p, "source": Source.AI.value} for p in objects("parameters", protocol)],
        "procedure": protocol.get("procedure") or [], "assumptions": protocol.get("assumptions") or [],
      },
      "instruments": [{**r, "assigned_instance": None} for r in objects("instruments")],
      "resources": [{**r, "source": Source.AI.value} for r in objects("resources")],
      "operations": [{**o, "source": Source.AI.value} for o in objects("operations")],
    }
    if not raw["operations"]:
      raise ProposalProblem("experiment_json has no operations")
    try:
      candidate = Experiment.model_validate(raw)
    except ValidationError as e:
      problems = "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()[:8])
      raise ProposalProblem(f"experiment_json is not a valid experiment: {problems}") from None
    proposal.kind = "create"
    proposal.designed = True
    self._finish(candidate, layout, proposal, strict)
    groups = sorted({o.group for o in candidate.operations if o.group})
    proposal.summary = (f"new experiment written step by step: {len(candidate.operations)} operations, "
                        f"{len(candidate.resources)} resources, {len(groups)} group(s)")
    proposal.change_summaries = [f"Create “{candidate.name}” ({len(candidate.operations)} steps, written by the assistant)"]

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
    if proposal.validation.ok:
      layout, defs = service.lab_for(candidate, self.twin)
      after = plan_preview(candidate, layout, defs or {})
      before = plan_preview(experiment, *service.lab_for(experiment, self.twin)) if after else None
      if after:
        proposal.preview = {**after, "before_s": before.get("makespan_s") if before else None}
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

  def propose(self, prompt: str, experiment_id: Optional[str] = None, lab_id: Optional[str] = None,
              thread_id: Optional[str] = None) -> Proposal:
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
      lab_id=lab_id or (experiment.lab_id if experiment else None), thread_id=thread_id,
    )
    system = system_prompt()
    feedback: Optional[str] = None
    attempt, limit = 0, MAX_ATTEMPTS
    while attempt < limit:
      attempt += 1
      proposal.attempts = attempt
      completion: Completion = self.backend.complete(system, self._context(prompt, experiment, proposal.lab_id, feedback, thread_id))
      proposal.model = completion.model
      for key, value in completion.usage.items():
        proposal.usage[key] = proposal.usage.get(key, 0) + value
      if completion.output.design is not None:
        limit = DESIGN_ATTEMPTS
      try:
        # A design that does not validate goes back to the model, except on the last attempt,
        # where the user gets it with its errors listed.
        self._interpret(completion.output, proposal, experiment, strict=attempt < limit)
        break
      except ProposalProblem as e:
        proposal.errors.append(str(e))
        feedback = f"{e}\nYour output was:\n{completion.output.model_dump_json()}"
    else:
      proposal.status = "failed"
      proposal.reply = completion.output.reply
    if thread_id is not None and proposal.kind == "create" and proposal.status == "pending":
      for older in self.proposals.list(thread_id=thread_id):  # a revised draft replaces the one before
        if older.kind == "create" and older.status == "pending" and older.id != proposal.id:
          older.status = "superseded"
          self.proposals.save(older)
    return self.proposals.save(proposal)

  def apply(self, proposal_id: str) -> Tuple[Proposal, Experiment]:
    proposal = self.proposals.get(proposal_id)
    if proposal.status != "pending" or proposal.kind == "answer":
      raise Conflict(f"proposal {proposal_id} is {proposal.status}; only pending proposals can be applied")
    if proposal.kind == "scenario":
      return self._keep_scenario(proposal)
    if proposal.kind == "create":
      candidate = Experiment.model_validate(proposal.candidate)
      if proposal.lab is not None:  # the lab the assistant built for it
        lab = self.twin.create_lab(LabLayout.model_validate(proposal.lab))
        proposal.applied_lab_id = lab.id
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


# Helpers shared with the API.

def _round_s(x: Any) -> Any:
  return round(x, 1) if isinstance(x, float) else x


_TYPICAL_S = {"move_labware": 18.0, "heat": 600.0, "cool": 600.0, "detect": 30.0, "mix": 30.0, "dispense": 20.0,
              "aspirate": 10.0, "wash": 90.0, "seal": 10.0, "peel": 15.0, "load_labware": 15.0,
              "unload_labware": 15.0, "store": 5.0, "centrifuge": 300.0}


def estimate_duration(op: Any, definition: Any) -> float:
  """A typical duration for an operation the assistant wrote without one: its own duration
  parameter, the transfer model the templates use, the instrument's typical time, or a default."""
  from labsim.ir.templates.absorbance import transfer_estimate
  t, p = op.type.value, op.parameters
  if p.get("duration_s") is not None:
    return float(p["duration_s"])
  if t == "transfer":
    return transfer_estimate([float(step.get("volume_ul", 0)) for step in p.get("steps", [])])
  typical = definition.processing_time_estimates_s.get(t) if definition is not None else None
  return float(typical if typical is not None else _TYPICAL_S.get(t, 60.0))


def with_estimated_durations(x: Experiment, layout: Optional[LabLayout], definitions: Dict[str, Any]) -> Experiment:
  instances = {i.id: i for i in (layout.instruments if layout else [])}
  roles = {r.id: r for r in x.instruments}
  ops = []
  for op in x.operations:
    if op.estimated_duration_s is None:
      role = roles.get(op.instrument or "")
      inst = instances.get(role.assigned_instance) if role and role.assigned_instance else None
      definition = definitions.get(inst.definition_id) if inst else None
      op = op.model_copy(update={"estimated_duration_s": round(estimate_duration(op, definition), 1),
                                 "duration_source": Source.ESTIMATE})
    ops.append(op)
  return x.model_copy(update={"operations": ops})


def plan_preview(x: Experiment, layout: Optional[LabLayout], definitions: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
  """The planner's best schedule for an experiment, in a few numbers (the Design page's card)."""
  from labsim.planning import compare
  try:
    comparison = compare(x, layout, definitions or {})
  except (ValueError, KeyError):
    return None
  best = comparison.plans[comparison.recommended]
  m = best.metrics
  lane = next((l for l in best.lanes if l.instance == m.bottleneck), None)
  return {
    "complete": best.complete, "objective": best.objective, "makespan_s": m.makespan_s,
    "lower_bound_s": m.lower_bound_s, "total_wait_s": m.total_wait_s,
    "bottleneck": lane.name if lane else None, "bottleneck_utilization": m.bottleneck_utilization,
    "steps": len(x.operations), "groups": len({o.group for o in x.operations if o.group}),
  }
