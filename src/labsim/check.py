"""Check a data directory: does everything in it open, verify and still mean the same thing?

Read-only. Run it after upgrading labsim, after copying a data directory between machines, or
in CI over a directory written by an earlier version:

  labsim check [--data-dir data] [--json]

Problems (exit status 1) are damage: files that do not open, recordings that fail their
integrity check, experiment versions that cannot be read. Warnings are about meaning: layouts
with spatial errors, experiments that do not validate, stored schedules this planner would make
differently, scenarios that no longer apply. Those are normal while a lab is being designed,
but worth knowing after an upgrade.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List

from pydantic import BaseModel, Field


class CheckReport(BaseModel):
  root: str
  counts: Dict[str, int] = Field(default_factory=dict)
  problems: List[str] = Field(default_factory=list)
  warnings: List[str] = Field(default_factory=list)

  @property
  def ok(self) -> bool:
    return not self.problems


def check_data_dir(root: Path) -> CheckReport:
  from labsim.ir import ExperimentStore, service
  from labsim.ir.models import schedule_fingerprint
  from labsim.planning import plan
  from labsim.recording import RecordingStore
  from labsim.recording.reader import RecordingError, RecordingReader
  from labsim.twin import TwinStore
  from labsim.twin.validation import validate_layout
  from labsim.whatif import ScenarioStore, derive

  root = Path(root)
  report = CheckReport(root=str(root.resolve()))
  if not root.is_dir():
    report.problems.append(f"{root} is not a directory")
    return report
  twin = TwinStore(root)
  definitions = twin.definitions()

  # Labs.
  labs = 0
  for summary in twin.list_labs():
    try:
      lab = twin.get_lab(summary.id)
    except Exception as e:  # unreadable or invalid file
      report.problems.append(f"lab {summary.id}: cannot be read: {e}")
      continue
    labs += 1
    errors = [i for i in validate_layout(lab, definitions).issues if i.severity == "error"]
    if errors:
      report.warnings.append(f"lab {lab.name!r}: {len(errors)} layout error(s), e.g. {errors[0].message}")
  report.counts["labs"] = labs

  # Experiments: every version, the latest validated, current schedules re-planned.
  store = ExperimentStore(root)
  experiments = versions = 0
  for summary in store.list():
    try:
      history = store.history(summary.id)
      for entry in history:
        store.get(summary.id, entry.version)
        versions += 1
      latest = store.get(summary.id)
    except Exception as e:
      report.problems.append(f"experiment {summary.id}: cannot be read: {e}")
      continue
    experiments += 1
    validation = service.validate(latest, twin)
    if not validation.ok:
      first = next(i for i in validation.issues if i.severity.value == "error")
      report.warnings.append(f"experiment {latest.name!r} v{latest.version} does not validate: {first.message}")
    schedule = latest.schedule
    if schedule is not None and schedule.fingerprint == schedule_fingerprint(latest) and validation.ok:
      layout, defs = service.lab_for(latest, twin)
      try:
        fresh = plan(latest, layout, defs, schedule.objective, schedule.allocation)
        stored = {e.operation_id: (round(e.start_s, 3), round(e.end_s, 3)) for e in schedule.entries}
        now = {o.operation_id: (round(o.start_s, 3), round(o.end_s, 3)) for o in fresh.operations}
        if stored != now:
          report.warnings.append(f"experiment {latest.name!r} v{latest.version}: this planner schedules it "
                                 "differently from its stored schedule (re-plan to update it)")
      except ValueError as e:
        report.warnings.append(f"experiment {latest.name!r} v{latest.version}: cannot be planned: {e}")
    for scenario in ScenarioStore(root).list(summary.id):
      layout, defs = service.lab_for(latest, twin)
      try:
        derive(latest, layout, defs or {}, scenario.variation)
      except Exception as e:
        report.warnings.append(f"scenario {scenario.name!r} of {latest.name!r} no longer applies: {e}")
  report.counts["experiments"] = experiments
  report.counts["experiment_versions"] = versions

  # Runs: their records must read (the app loads them on start).
  runs = 0
  for meta in sorted((root / "runs").glob("*/run.json")):
    try:
      json.loads(meta.read_text())
      runs += 1
    except ValueError as e:
      report.problems.append(f"run {meta.parent.name}: run.json cannot be read: {e}")
  report.counts["runs"] = runs

  # Recordings: integrity, including every snapshot against the replayed events.
  recordings = RecordingStore(root)
  sealed = partial = 0
  for recording_id in recordings.ids():
    path = recordings.archive_path(recording_id)
    if not path.exists():
      partial += 1
      report.warnings.append(f"recording {recording_id} was never sealed (the app seals it on its next start)")
      continue
    try:
      with RecordingReader(path) as reader:
        result = reader.verify(deep=True)
    except RecordingError as e:
      report.problems.append(f"recording {recording_id}: {e}")
      continue
    sealed += 1
    if not result.ok:
      report.problems.append(f"recording {recording_id}: " + "; ".join(result.problems))
  report.counts["recordings"] = sealed
  if partial:
    report.counts["unsealed_recordings"] = partial
  return report


def main(argv=None) -> int:
  import argparse
  parser = argparse.ArgumentParser(prog="labsim check", description=__doc__.split("\n")[0])
  parser.add_argument("--data-dir", default="data")
  parser.add_argument("--json", action="store_true")
  args = parser.parse_args(argv)
  report = check_data_dir(Path(args.data_dir))
  if args.json:
    print(json.dumps({**report.model_dump(), "ok": report.ok}, indent=2))
    return 0 if report.ok else 1
  print(f"{report.root}: " + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in report.counts.items()))
  for p in report.problems:
    print(f"  PROBLEM  {p}")
  for w in report.warnings:
    print(f"  warning  {w}")
  print("ok" if report.ok else f"{len(report.problems)} problem(s)")
  return 0 if report.ok else 1
