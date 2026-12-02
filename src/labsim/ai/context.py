"""Prompts for the assistant.

The system prompt holds everything stable (role, rules, templates, change reference) so it is
byte-identical across requests and can be cached. Everything about the current state (labs,
the experiment, its validation, workflow bounds and plans, the conversation) goes in the user
message.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from labsim.ir.models import Experiment
from labsim.ir.operation_types import catalog
from labsim.ir.templates import PROTOCOL_TEMPLATES
from labsim.ir.validation import ExperimentReport
from labsim.planning import OBJECTIVES, Comparison
from labsim.twin.models import InstrumentDefinition, LabLayout
from labsim.workflow import Workflow

RULES = """\
You are the experiment assistant of labsim, a laboratory automation digital twin. Scientists
describe experiments in plain language; you turn that into proposals for the structured
Experiment IR. The app validates every proposal, shows the user a diff, and applies nothing
unless the user accepts. You never run instruments, never write code, and never set schedule
times: a deterministic planner computes schedules.

Rules:
- Never invent critical scientific values. Wavelengths, concentrations, volumes, temperatures,
  times and organisms come from the user. If one is needed and missing, leave it out and ask in
  missing_information. Template defaults that are plain conventions (e.g. CO2 5%) may stand,
  but list them in assumptions.
- quote: only fill it with words copied verbatim from the user's latest message that state the
  value ("24 hours", "200 uL"). Otherwise null. The app checks the quote; unverified values are
  shown as your recommendation.
- Prefer protocol templates. To create an experiment, pick the template that fits and give only
  the parameters that differ from its defaults. Convert units to the template's units
  (48 hours -> incubation_h 48; 24 h -> incubation_min 1440 for templates in minutes).
- To change an experiment built from a template, use parameter_updates; the app regenerates its
  operations. Use other_changes for anything else (instrument assignment, adding, editing or
  removing operations, metadata, binding a lab). Editing operations by hand detaches the
  protocol from its template; say so when you do it.
- Questions about time, throughput, bottlenecks or schedules: answer only from the workflow
  bounds and the planner's results in the context. Do not do your own scheduling arithmetic.
  You may suggest a scheduling objective.
- Bottlenecks: the what-if analysis in the context names the instrument the end time actually
  waits for (from the plan's critical chain). The busiest instrument is often not it; say which
  is which when it matters.
- "What if ..." questions, and alternatives the user wants to compare without changing the
  experiment (another instrument like an existing one, an instrument out of service, another
  objective or allocation, other parameters, slower or faster roles, an instrument failure and
  how the run recovers): use intent propose_scenario. The app plans the scenario on copies and
  shows the user its result; the user keeps it in the What-if tab and decides whether to
  simulate it. Never state a scenario's effect yourself before the app has planned it.
- If the request is ambiguous or you cannot express it with the changes available, use intent
  clarify or answer and explain. Do not guess.
- Keep reply short and plain: what you propose and why, in a few sentences.
"""

CHANGE_REFERENCE = """\
Change objects for other_changes (change_json), one JSON object each:
  {"type": "set_metadata", "name"?: str, "description"?: str, "objective"?: str}
  {"type": "set_lab", "lab_id": str | null}            (clears instrument assignments)
  {"type": "assign_instrument", "role": role_id, "instance_id": instrument_id | null}
  {"type": "auto_assign"}                              (bind roles to the most specific capable instruments)
  {"type": "add_operation", "operation": {"id": str, "type": operation_type, "description": str,
      "instrument": role_id, "group": str | null, "dependencies": [operation ids],
      "estimated_duration_s": number, "parameters": {...per operation type...}}}
  {"type": "update_operation", "id": operation_id, "fields": {any of: description, instrument,
      dependencies, estimated_duration_s, parameters, group, constraints}}
  {"type": "remove_operation", "id": operation_id}     (dependents inherit its dependencies)
Ids are lower-case letters, digits, '_' or '-'. Volumes are in uL, times in seconds, temperatures
in C, wavelengths in nm. Labware is referenced by resource id and wells like "A1:H1".
"""


def _templates_text() -> str:
  out = []
  for t in PROTOCOL_TEMPLATES.values():
    params = []
    for p in t.parameters:
      default = "REQUIRED (no default; ask the user)" if p.required else f"default {json.dumps(p.default)}"
      limits = "" if p.min is None and p.max is None else f", range {p.min:g}-{p.max:g}" if p.min is not None and p.max is not None else ""
      params.append(f"    - {p.name} ({p.type}{', ' + p.unit if p.unit else ''}{limits}): {p.label}; {default}"
                    f"{'; assumption' if p.default_source.value == 'assumption' else ''}")
    out.append(f"- {t.id}: {t.name}. {t.description}\n" + "\n".join(params))
  return "\n".join(out)


def _operations_text() -> str:
  return "\n".join(
    f"- {o['type']}: {o['description']}. Example parameters: {json.dumps(o['example'])}" for o in catalog()
  )


def system_prompt() -> str:
  """Stable across requests (cacheable): no state, no timestamps."""
  objectives = "\n".join(f"- {k}: {v}" for k, v in OBJECTIVES.items())
  return (
    f"{RULES}\nProtocol templates:\n{_templates_text()}\n\n{CHANGE_REFERENCE}\n{SCENARIO_REFERENCE}\n"
    f"Operation types:\n{_operations_text()}\n\nScheduling objectives:\n{objectives}\n"
  )


def _lab_text(lab: LabLayout, definitions: Dict[str, InstrumentDefinition]) -> str:
  rows = []
  for i in lab.instruments:
    d = definitions.get(i.definition_id)
    if d is None or d.category.value == "furniture":
      continue
    flags = "" if i.available else " [unavailable]"
    rows.append(f"    - {i.id}: {i.name} ({d.name}; capabilities {', '.join(d.capabilities)}){flags}")
  return f"- {lab.id}: {lab.name}\n" + "\n".join(rows)


SCENARIO_REFERENCE = """\
Scenario variations (scenario.variation_json), one JSON object; every field optional:
  {"objective": "makespan" | "fifo" | "waiting" | "balance",
   "allocation": "assigned" | "pool",                  (pool: any capable instrument may take the work)
   "parameters": {template parameter: value},
   "add_instruments": [{"copy_of": instrument_id}],    (copies placed in free space; pool by default)
   "remove_instruments": [instrument_id],              (out of service; roles move to another instrument)
   "assignments": {role_id: instrument_id},
   "duration_factors": {role_id: factor 0.05-20},      (e.g. 0.5 = that role's steps take half as long)
   "durations": {operation_id: seconds},
   "failures": {"failures": [failure, ...], "recovery": {...}}}
Failures act only when the scenario is simulated; plans never include them. A failure is one of:
  {"kind": "instrument", "instance": instrument_id, "at_s": seconds, "duration_s": seconds | null}
  {"kind": "operation", "operation": operation_id, "attempts": n, "after_s": seconds}
  {"kind": "delay", "operation": operation_id, "start_s": seconds, "extra_s": seconds}
  {"kind": "shortage", "resource": resource_id, "available": amount}
Recovery: {"retries": n, "retry_delay_s": s, "switch_instrument": bool, "wait_for_repair": bool,
  "replenish_after_s": s | null, "on_failure": "skip_dependents" | "abort"}
"""


def whatif_text(comparison: Any, runs: List[Any]) -> str:
  """The what-if analysis of the current version: bottleneck, stored scenarios, simulations."""
  b = comparison.baseline.bottleneck
  chain = " -> ".join(s.operation_id for s in b.chain[:14]) + (" ..." if len(b.chain) > 14 else "")
  lines = ["  What-if analysis (planned on copies of the experiment):",
           f"    Bottleneck: {b.summary}", f"    Critical chain: {chain or '-'}"]
  if comparison.scenarios:
    lines.append("    Stored scenarios:")
    for r in comparison.scenarios[:20]:
      planned = f"planned {_round(r.makespan_s)} s ({r.delta_s:+.0f} s)" if r.makespan_s is not None and r.delta_s is not None else "infeasible"
      sim = r.simulated
      simulated = (f"; simulated {_round(sim.makespan_s)} s{f', {sim.failed} failed' if sim.failed else ''}"
                   if sim is not None and sim.makespan_s is not None else "")
      lines.append(f"      - {r.name} [{r.source}]: {'; '.join(r.changes) or 'no changes'}; {planned}{simulated}")
  else:
    lines.append("    Stored scenarios: none")
  if runs:
    lines.append("    Recent simulations of this version:")
    for run in runs[-5:]:
      result = run.result or {}
      what = f"scenario {run.scenario_name}" if run.scenario_name else f"objective {run.objective}"
      extra = (f", injected: {'; '.join(run.injected)}" if run.injected else "")
      failed = result.get("failures") or {}
      lines.append(f"      - {what}: {run.status}, {_round(result.get('makespan_s'))} s"
                   f"{f', failed: {sorted(failed)}' if failed else ''}{extra}")
  return "\n".join(lines)


def _round(x: Any) -> Any:
  return round(x, 1) if isinstance(x, float) else x


def experiment_text(
  x: Experiment, report: Optional[ExperimentReport], workflow: Optional[Workflow],
  comparison: Optional[Comparison],
) -> str:
  params = [f"    - {p.name} = {json.dumps(p.value)}{' ' + p.unit if p.unit else ''} [{p.source.value}]"
            for p in x.protocol.parameters]
  roles = [f"    - {r.id} ({r.name}): {r.assigned_instance or 'unassigned'}; needs {', '.join(r.capabilities)}"
           for r in x.instruments]
  ops = [f"    - {o.id} [{o.type.value}] {o.description} | role {o.instrument} | after {', '.join(o.dependencies) or '-'}"
         f" | {_round(o.estimated_duration_s)} s" for o in x.operations]
  lines = [
    f"Current experiment: {x.id} \"{x.name}\" version {x.version}, status {x.status.value}, lab {x.lab_id}",
    f"  Objective: {x.objective}",
    f"  Template: {x.protocol.template}{' (detached: operations edited by hand)' if x.protocol.detached else ''}",
    "  Parameters:", *params, "  Instrument roles:", *roles,
    f"  Resources: {', '.join(f'{r.id} ({r.kind.value})' for r in x.resources)}",
    f"  Operations ({len(x.operations)}):", *ops[:80],
  ]
  if len(ops) > 80:
    lines.append(f"    ... {len(ops) - 80} more")
  if report is not None:
    issues = [f"    - {i.severity.value}: {i.code}: {i.message}" for i in report.issues if i.severity.value != "info"]
    lines += ["  Validation:", *(issues or ["    - no errors or warnings"])]
  if workflow is not None:
    busiest = workflow.requirements.roles[0] if workflow.requirements.roles else None
    lines.append(
      f"  Workflow: critical path {_round(workflow.dependency_bound_s)} s, busiest instrument "
      f"{busiest.instance or busiest.role if busiest else '-'} with {_round(busiest.busy_s) if busiest else 0} s of work, "
      f"lower bound on total time {_round(workflow.makespan_lower_bound_s)} s")
  if comparison is not None:
    lines.append("  Planner results (seconds):")
    for p in comparison.plans:
      m = p.metrics
      lines.append(f"    - {p.objective}: total {_round(m.makespan_s)}, waiting {_round(m.total_wait_s)}, "
                   f"busiest instrument {m.bottleneck} at {m.bottleneck_utilization:.0%}{'' if p.complete else ', INCOMPLETE'}")
    lines.append(f"    recommended: {comparison.plans[comparison.recommended].objective} ({comparison.reason})")
  if x.schedule is not None:
    lines.append(f"  Stored schedule: objective {x.schedule.objective}, total {_round(x.schedule.makespan_s)} s")
  return "\n".join(lines)


def user_message(
  prompt: str,
  labs: List[LabLayout],
  definitions: Dict[str, InstrumentDefinition],
  current_lab_id: Optional[str],
  experiment_section: Optional[str],
  history: List[Dict[str, str]],
  feedback: Optional[str] = None,
) -> str:
  parts = ["Labs:", *(_lab_text(lab, definitions) for lab in labs),
           f"The lab open in the workspace: {current_lab_id or 'none'}"]
  parts.append(experiment_section or "No experiment is selected: a request to build something means create_experiment.")
  if history:
    parts.append("Conversation so far (oldest first):")
    for turn in history[-6:]:
      parts.append(f"  user: {turn['prompt']}\n  assistant: {turn['reply']}")
  if feedback:
    parts.append(f"Your previous proposal could not be used:\n{feedback}\nReturn a corrected proposal.")
  parts.append(f"User's latest message:\n<<<\n{prompt}\n>>>")
  return "\n\n".join(parts)
