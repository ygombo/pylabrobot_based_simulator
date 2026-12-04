"""Experiment operations that combine the IR with the lab (twin) and the stores. The API and
scripts call these; they hold no state of their own."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from labsim.ir.changes import ApplyContext, ChangeRejected, DiffEntry, apply_changes, diff, summarize
from labsim.ir.models import Experiment, Source
from labsim.ir.store import ExperimentStore
from labsim.ir.templates import PROTOCOL_TEMPLATES, ProtocolTemplate
from labsim.ir.validation import ExperimentReport, Issue, Severity, validate_experiment
from labsim.twin.models import LabLayout
from labsim.twin.store import NotFound, TwinStore


def template_for(experiment: Experiment) -> Optional[ProtocolTemplate]:
  return PROTOCOL_TEMPLATES.get(experiment.protocol.template or "")


def lab_for(experiment: Experiment, twin: Optional[TwinStore]) -> Tuple[Optional[LabLayout], Optional[Dict[str, Any]]]:
  """The experiment's saved lab layout and the definitions, or (None, None)."""
  if experiment.lab_id is None or twin is None:
    return None, None
  try:
    return twin.get_lab(experiment.lab_id), twin.definitions()
  except NotFound:
    return None, twin.definitions()


def validate(experiment: Experiment, twin: Optional[TwinStore] = None, layout: Optional[LabLayout] = None) -> ExperimentReport:
  """Full validation: IR checks, the template's parameter rules, the bound lab, and the workflow
  (order-dependent checks). `layout` stands in for a lab that is not saved yet (one the
  assistant proposes)."""
  if layout is not None:
    definitions = twin.definitions() if twin is not None else {}
  else:
    layout, definitions = lab_for(experiment, twin)
  template = template_for(experiment)
  required = [p.name for p in template.parameters if p.required] if template else []
  report = validate_experiment(experiment, layout, definitions, required_parameters=required)
  extra: List[Issue] = []
  if template is not None:
    extra += template.parameter_issues(experiment.protocol.values())
    if experiment.protocol.detached:
      extra.append(Issue(severity=Severity.INFO, code="detached",
                         message="operations were edited by hand; parameters no longer regenerate them"))
  from labsim.workflow import workflow_issues  # the workflow engine builds on the IR
  extra += workflow_issues(experiment, layout, definitions)
  kinds = {o.kind for o in experiment.results.outputs}
  if "simulated" in kinds:
    extra.append(Issue(severity=Severity.INFO, code="simulated_results",
                       message=f"stored results are simulated (run {experiment.results.recording_id}), not measurements"))
  if experiment.schedule is not None:
    from labsim.planning.verify import verify_schedule  # so does the planner
    extra += verify_schedule(experiment, experiment.schedule, layout, definitions)
  issues = sorted(report.issues + extra, key=lambda i: ["error", "warning", "info"].index(i.severity.value))
  return ExperimentReport(ok=not any(i.severity == Severity.ERROR for i in issues),
                          issues=issues, bindings=report.bindings)


def context(experiment: Experiment, twin: Optional[TwinStore]) -> ApplyContext:
  if twin is None or experiment.lab_id is None:
    return ApplyContext()
  try:
    return ApplyContext(layout=twin.get_lab(experiment.lab_id), definitions=twin.definitions())
  except NotFound:
    return ApplyContext()


def stamp_source(changes: List[Any], source: Source) -> List[Dict[str, Any]]:
  """Provenance is decided by who sends a change, not by what the change claims: changes from
  the assistant (or an importer) record their values with that source, so AI output can never
  pass itself off as user-provided. Only a person may mark a protocol validated."""
  out = []
  for change in changes:
    data = dict(change) if isinstance(change, dict) else change.model_dump(mode="json")
    if source != Source.USER:
      if data.get("type") in ("set_parameters", "assign_instrument"):
        data["source"] = source.value
      if data.get("type") == "set_metadata" and data.get("validation_status") == "validated":
        raise ChangeRejected("only a person can mark a protocol as scientifically validated")
      if data.get("type") == "set_results" and source == Source.AI:
        raise ChangeRejected("results come from runs; the assistant cannot record them")
      if data.get("type") == "set_schedule" and data.get("schedule") is not None and source == Source.AI:
        raise ChangeRejected("schedules are made by the planner; the assistant can only suggest an objective")
      if data.get("type") in ("add_operation", "add_resource"):
        key = "operation" if data["type"] == "add_operation" else "resource"
        data[key] = {**data[key], "source": source.value}
    out.append(data)
  return out


def propose(
  experiment: Experiment, changes: List[Any], twin: Optional[TwinStore] = None,
  source: Source = Source.USER,
) -> Tuple[Experiment, List[DiffEntry], List[str]]:
  """Apply changes without saving: the candidate experiment, its diff and notes. Changes that
  move the experiment to another lab are applied first so assignment sees the new lab."""
  changes = stamp_source(changes, source)
  candidate, notes = experiment, []
  lab_changes = [c for c in changes if (c.get("type") if isinstance(c, dict) else getattr(c, "type", None)) == "set_lab"]
  others = [c for c in changes if c not in lab_changes]
  if lab_changes:
    candidate, notes = apply_changes(candidate, lab_changes, ApplyContext())
  if others:
    candidate, more = apply_changes(candidate, others, context(candidate, twin))
    notes += more
  return candidate, diff(experiment, candidate), notes


def commit_changes(
  store: ExperimentStore, experiment_id: str, base_version: int, changes: List[Any],
  source: Source = Source.USER, twin: Optional[TwinStore] = None,
  history_source: Optional[str] = None,
) -> Tuple[Experiment, List[DiffEntry], List[str]]:
  """Apply and store changes. `source` decides the provenance stamped on values (see
  stamp_source); `history_source` (default: source) is what the history records as the origin,
  e.g. an assistant proposal a person accepted."""
  base = store.get(experiment_id, base_version)
  candidate, entries, notes = propose(base, changes, twin, source)
  if not entries:
    return base, entries, notes
  dumped = stamp_source(changes, source)
  saved = store.commit(candidate, base_version, history_source or source.value, summarize(entries), dumped, notes)
  return saved, entries, notes


def revert(store: ExperimentStore, experiment_id: str, to_version: int, base_version: int) -> Experiment:
  """A new version whose content is that of `to_version`."""
  old = store.get(experiment_id, to_version)
  return store.commit(old, base_version, "user", f"reverted to version {to_version}",
                      [{"type": "revert", "to_version": to_version}])


def create_from_template(
  store: ExperimentStore, template_id: str, name: str, values: Optional[Dict[str, Any]] = None,
  lab_id: Optional[str] = None, twin: Optional[TwinStore] = None, experiment_id: Optional[str] = None,
  source: Source = Source.USER,
) -> Experiment:
  from labsim.ir.store import new_experiment_id
  template = PROTOCOL_TEMPLATES.get(template_id)
  if template is None:
    raise ChangeRejected(f"unknown protocol template {template_id!r}")
  experiment = template.instantiate(experiment_id or new_experiment_id(), name, values, source, lab_id)
  if lab_id is not None and twin is not None:
    ctx = context(experiment, twin)
    if ctx.layout is not None:
      experiment, _ = apply_changes(experiment, [{"type": "auto_assign"}], ctx)
  return store.create(experiment, source=source.value, summary=f"created from template {template.name}")
