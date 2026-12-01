"""Versioned, append-only storage of experiments.

  <root>/experiments/<id>/v000001.json   one immutable file per version (never overwritten)
  <root>/experiments/<id>/history.jsonl  one line per version: who/what/when and the changes

A version, once written, never changes, so a recording or schedule that cites
(experiment id, version) can always be reproduced. Reverting creates a new version with old
content; nothing is lost.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from labsim.ir.models import Experiment, ExperimentSummary, upgrade_experiment
from labsim.twin.models import utc_now
from labsim.twin.store import Conflict, NotFound

_VERSION_FILE = re.compile(r"^v(\d{6})\.json$")


class HistoryEntry(BaseModel):
  version: int
  timestamp: str
  source: str  # user | ai_recommendation | imported | template | system ...
  summary: str
  changes: List[Dict[str, Any]] = Field(default_factory=list)
  notes: List[str] = Field(default_factory=list)


def new_experiment_id() -> str:
  return f"exp_{uuid.uuid4().hex[:10]}"


def _write_new(path: Path, text: str) -> None:
  """Write a file that must not exist yet (exclusive create), durably."""
  with open(path, "x", encoding="utf-8") as f:
    f.write(text)
    f.flush()
    os.fsync(f.fileno())


class ExperimentStore:
  def __init__(self, root: Path) -> None:
    self.dir = Path(root) / "experiments"
    self.dir.mkdir(parents=True, exist_ok=True)

  def _exp_dir(self, experiment_id: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_\-]{0,63}", experiment_id):
      raise NotFound(experiment_id)
    return self.dir / experiment_id

  def versions(self, experiment_id: str) -> List[int]:
    d = self._exp_dir(experiment_id)
    if not d.is_dir():
      raise NotFound(experiment_id)
    return sorted(int(m.group(1)) for p in d.iterdir() if (m := _VERSION_FILE.match(p.name)))

  def get(self, experiment_id: str, version: Optional[int] = None) -> Experiment:
    versions = self.versions(experiment_id)
    if not versions:
      raise NotFound(experiment_id)
    v = versions[-1] if version is None else version
    path = self._exp_dir(experiment_id) / f"v{v:06d}.json"
    if not path.exists():
      raise NotFound(f"{experiment_id} version {v}")
    return Experiment.model_validate(upgrade_experiment(json.loads(path.read_text(encoding="utf-8"))))

  def list(self) -> List[ExperimentSummary]:
    out = []
    for d in self.dir.iterdir():
      if not d.is_dir():
        continue
      try:
        x = self.get(d.name)
      except NotFound:
        continue
      out.append(ExperimentSummary(
        id=x.id, name=x.name, version=x.version, status=x.status, lab_id=x.lab_id,
        template=x.protocol.template, operation_count=len(x.operations), updated_at=x.updated_at,
      ))
    return sorted(out, key=lambda s: s.updated_at, reverse=True)

  def history(self, experiment_id: str) -> List[HistoryEntry]:
    path = self._exp_dir(experiment_id) / "history.jsonl"
    if not path.exists():
      raise NotFound(experiment_id)
    return [HistoryEntry.model_validate_json(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

  def _write_version(self, experiment: Experiment, entry: HistoryEntry) -> Experiment:
    d = self._exp_dir(experiment.id)
    d.mkdir(parents=True, exist_ok=True)
    try:
      _write_new(d / f"v{experiment.version:06d}.json", experiment.model_dump_json(indent=2))
    except FileExistsError:
      raise Conflict(f"version {experiment.version} of {experiment.id} was written by someone else; reload") from None
    with open(d / "history.jsonl", "a", encoding="utf-8") as f:
      f.write(entry.model_dump_json() + "\n")
    return experiment

  def create(self, experiment: Experiment, source: str = "user", summary: str = "created") -> Experiment:
    if self._exp_dir(experiment.id).exists():
      raise Conflict(f"experiment {experiment.id!r} already exists")
    now = utc_now()
    experiment = experiment.model_copy(update={"version": 1, "created_at": now, "updated_at": now})
    entry = HistoryEntry(version=1, timestamp=now.isoformat(), source=source, summary=summary)
    return self._write_version(experiment, entry)

  def commit(
    self, experiment: Experiment, base_version: int, source: str, summary: str,
    changes: Optional[List[Dict[str, Any]]] = None, notes: Optional[List[str]] = None,
  ) -> Experiment:
    """Store `experiment` as the version after `base_version`. Conflict if someone else
    committed since `base_version`."""
    current = self.versions(experiment.id)[-1]
    if current != base_version:
      raise Conflict(
        f"{experiment.id} is at version {current}; your change was made against version "
        f"{base_version}. Reload and try again."
      )
    first = self.get(experiment.id, 1)
    experiment = experiment.model_copy(update={
      "version": current + 1, "created_at": first.created_at, "updated_at": utc_now(),
    })
    entry = HistoryEntry(version=experiment.version, timestamp=experiment.updated_at.isoformat(),
                         source=source, summary=summary, changes=changes or [], notes=notes or [])
    return self._write_version(experiment, entry)

  def delete(self, experiment_id: str) -> None:
    d = self._exp_dir(experiment_id)
    if not d.is_dir():
      raise NotFound(experiment_id)
    shutil.rmtree(d)
