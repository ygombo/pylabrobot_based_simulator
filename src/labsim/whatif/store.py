"""Scenarios are stored beside the experiment they vary (data/scenarios/<experiment id>.json),
never inside it: creating, editing or deleting a scenario never makes a new experiment version."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import List

from labsim.whatif.scenario import Scenario

MAX_SCENARIOS = 50


class ScenarioStore:
  def __init__(self, root: Path) -> None:
    self.dir = Path(root) / "scenarios"
    self.dir.mkdir(parents=True, exist_ok=True)
    self.lock = threading.Lock()

  def _path(self, experiment_id: str) -> Path:
    if not experiment_id or "/" in experiment_id or experiment_id.startswith("."):
      raise KeyError(experiment_id)
    return self.dir / f"{experiment_id}.json"

  def _read(self, experiment_id: str) -> List[Scenario]:
    path = self._path(experiment_id)
    if not path.exists():
      return []
    return [Scenario.model_validate(s) for s in json.loads(path.read_text()).get("scenarios", [])]

  def _write(self, experiment_id: str, scenarios: List[Scenario]) -> None:
    path = self._path(experiment_id)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"experiment_id": experiment_id,
                               "scenarios": [json.loads(s.model_dump_json()) for s in scenarios]}, indent=2))
    tmp.replace(path)  # atomic

  def list(self, experiment_id: str) -> List[Scenario]:
    with self.lock:
      return self._read(experiment_id)

  def get(self, experiment_id: str, scenario_id: str) -> Scenario:
    for s in self.list(experiment_id):
      if s.id == scenario_id:
        return s
    raise KeyError(scenario_id)

  def add(self, scenario: Scenario) -> Scenario:
    with self.lock:
      scenarios = self._read(scenario.experiment_id)
      if any(s.id == scenario.id for s in scenarios):
        raise ValueError(f"scenario {scenario.id!r} already exists")
      if len(scenarios) >= MAX_SCENARIOS:
        raise ValueError(f"an experiment can have at most {MAX_SCENARIOS} scenarios")
      scenarios.append(scenario)
      self._write(scenario.experiment_id, scenarios)
      return scenario

  def replace(self, scenario: Scenario) -> Scenario:
    with self.lock:
      scenarios = self._read(scenario.experiment_id)
      index = next((i for i, s in enumerate(scenarios) if s.id == scenario.id), None)
      if index is None:
        raise KeyError(scenario.id)
      scenario = scenario.model_copy(update={"created_at": scenarios[index].created_at,
                                             "updated_at": datetime.now(timezone.utc)})
      scenarios[index] = scenario
      self._write(scenario.experiment_id, scenarios)
      return scenario

  def delete(self, experiment_id: str, scenario_id: str) -> None:
    with self.lock:
      scenarios = self._read(experiment_id)
      kept = [s for s in scenarios if s.id != scenario_id]
      if len(kept) == len(scenarios):
        raise KeyError(scenario_id)
      self._write(experiment_id, kept)

  def delete_all(self, experiment_id: str) -> None:
    with self.lock:
      path = self._path(experiment_id)
      if path.exists():
        path.unlink()
