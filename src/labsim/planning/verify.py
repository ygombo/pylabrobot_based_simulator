"""Independent check of a stored schedule against its experiment.

Schedules can arrive from anywhere (the planner, an import, an assistant's suggestion), so they
are verified, not trusted: every operation exactly once, durations as estimated, dependencies and
earliest starts respected, and no instrument doing two exclusive things at once.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Dict, List, Mapping, Optional

from labsim.ir.models import Experiment, Schedule, schedule_fingerprint
from labsim.ir.validation import Issue, Severity
from labsim.planning.planner import SHARED_TYPES
from labsim.twin.models import InstrumentDefinition, LabLayout

EPS = 1e-3


def verify_schedule(
  experiment: Experiment, schedule: Schedule, layout: Optional[LabLayout] = None,
  definitions: Optional[Mapping[str, InstrumentDefinition]] = None,
) -> List[Issue]:
  if schedule.fingerprint and schedule.fingerprint != schedule_fingerprint(experiment):
    return [Issue(severity=Severity.WARNING, code="schedule_stale",
                  message="the stored schedule was planned for an earlier state of the experiment "
                          "(operations, durations or instruments changed); plan again")]
  issues: List[Issue] = []

  def bad(message: str, ops: List[str]) -> None:
    issues.append(Issue(severity=Severity.ERROR, code="schedule_invalid", message=message, operation_ids=ops))

  entries = {}
  for e in schedule.entries:
    if e.operation_id in entries:
      bad(f"{e.operation_id} is scheduled twice", [e.operation_id])
    entries[e.operation_id] = e
  ops = {op.id: op for op in experiment.operations}
  missing = [o for o in ops if o not in entries]
  extra = [o for o in entries if o not in ops]
  if missing:
    bad(f"not scheduled: {', '.join(missing[:6])}", missing[:10])
  if extra:
    bad(f"schedules unknown operations: {', '.join(extra[:6])}", [])
  for op_id, op in ops.items():
    e = entries.get(op_id)
    if e is None:
      continue
    if op.estimated_duration_s is not None and abs((e.end_s - e.start_s) - op.estimated_duration_s) > EPS:
      bad(f"{op_id} lasts {e.end_s - e.start_s:g} s in the schedule but {op.estimated_duration_s:g} s in the experiment", [op_id])
    for d in op.dependencies:
      if d in entries and e.start_s < entries[d].end_s - EPS:
        bad(f"{op_id} starts before {d}, which it depends on, has finished", [op_id, d])
    earliest = op.constraints.earliest_start_s
    if earliest is not None and e.start_s < earliest - EPS:
      bad(f"{op_id} starts before its earliest start", [op_id])

  capacity: Dict[str, Optional[int]] = {}
  if layout is not None:
    for inst in layout.instruments:
      definition = (definitions or {}).get(inst.definition_id)
      capacity[inst.id] = definition.capacity.get("plates") if definition else None
  by_instance: Dict[str, List] = defaultdict(list)
  for op_id, e in entries.items():
    if op_id not in ops:
      continue
    for iid in e.instruments:
      shared = ops[op_id].type.value in SHARED_TYPES and (capacity.get(iid) or 1) > 1
      if not shared and e.end_s - e.start_s > EPS:
        by_instance[iid].append((e.start_s, e.end_s, op_id))
  for iid, spans in by_instance.items():
    spans.sort()
    for (s1, e1, o1), (s2, e2, o2) in zip(spans, spans[1:]):
      if s2 < e1 - EPS:
        bad(f"{iid} runs {o1} and {o2} at the same time", [o1, o2])
        break
  return issues
