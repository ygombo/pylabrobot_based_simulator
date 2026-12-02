"""The .labrec recording format (version 1).

A recording is a zip archive (deflate) holding everything needed to reconstruct a simulation
session without the experiment store, the lab store or any instrument:

  manifest.json      format, version, recording id, and a SHA-256 + size for every other file
  metadata.json      what was recorded: experiment, lab, objective, status, duration, counts
  config.json        simulation configuration (objective, allocation, seed, speed, snapshot policy)
  experiment.json    the Experiment IR version that ran
  layout.json        the lab layout (null when the experiment had no lab)
  definitions.json   the instrument definitions the layout uses
  workflow.json      the workflow analysis (dependency graph, occupancy, bounds)
  plan.json          the planner's plan for the run's objective (predicted times)
  events.jsonl       every event, in sequence order (RecordedEvent, one per line)
  snapshots.jsonl    full state every so often (Snapshot, one per line) for fast seeking
  result.json        the run's result (status, failures, durations, outputs)

User annotations (name, description) are kept outside the manifest (annotations.json), so a
recording can be renamed without changing what was recorded.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from labsim.engine.events import SimEvent, SimState

FORMAT = "labrec"
FORMAT_VERSION = 1
EXTENSION = ".labrec"
CONTENT_FILES = [
  "metadata.json", "config.json", "experiment.json", "layout.json", "definitions.json",
  "workflow.json", "plan.json", "events.jsonl", "snapshots.jsonl", "result.json",
]


class RecordedEvent(BaseModel):
  """One event as stored: the engine's SimEvent with stable, self-describing field names."""

  event_id: str
  session_id: str
  experiment_id: str
  sequence: int
  simulation_time_ms: int
  wall_time: str
  event_type: str
  source_id: Optional[str] = None
  payload: Dict[str, Any] = Field(default_factory=dict)

  @classmethod
  def from_sim(cls, event: SimEvent, session_id: str, experiment_id: str) -> "RecordedEvent":
    return cls(
      event_id=f"{session_id}-{event.seq:07d}", session_id=session_id, experiment_id=experiment_id,
      sequence=event.seq, simulation_time_ms=int(round(event.t * 1000)), wall_time=event.wall,
      event_type=event.type, source_id=event.source, payload=event.data,
    )

  def to_sim(self) -> SimEvent:
    return SimEvent(seq=self.sequence, t=self.simulation_time_ms / 1000, wall=self.wall_time,
                    type=self.event_type, source=self.source_id, data=self.payload)


class Snapshot(BaseModel):
  """State after the event `sequence` (and every earlier one)."""

  sequence: int
  simulation_time_ms: int
  state: SimState


class SnapshotPolicy(BaseModel):
  interval_s: float = Field(default=60.0, gt=0, description="Simulated seconds between snapshots")
  every_events: int = Field(default=250, ge=1, description="...or after this many events")
  min_events: int = Field(default=50, ge=1, description="A snapshot by time needs at least this many events since "
                                                        "the last one (sparse events: replaying a few is cheap)")


class RecordingConfig(BaseModel):
  objective: str
  allocation: Optional[str] = None
  seed: int = 0
  speed: Optional[float] = None
  snapshots: SnapshotPolicy = Field(default_factory=SnapshotPolicy)
  labsim_version: str = ""
  scenario: Optional[Dict[str, Any]] = Field(default=None, description="What-if scenario simulated (id, name, variation), if any")
  failures: Optional[Dict[str, Any]] = Field(default=None, description="Failure plan injected (labsim.failures), if any")


class RecordingMetadata(BaseModel):
  recording_id: str
  session_id: str
  status: str = "recording"  # recording | completed | stopped | failed | interrupted
  ok: Optional[bool] = None
  experiment_id: str
  experiment_name: str
  experiment_version: int
  lab_id: Optional[str] = None
  lab_name: Optional[str] = None
  objective: str
  started_at: datetime
  finished_at: Optional[datetime] = None
  duration_s: Optional[float] = None  # simulated
  planned_duration_s: Optional[float] = None
  operations: int = 0
  instruments: int = 0
  events: int = 0
  snapshots: int = 0
  scenario_name: Optional[str] = None
  injected_failures: int = Field(default=0, description="Failures in the injected failure plan (random ones count once)")


class ManifestEntry(BaseModel):
  sha256: str
  bytes: int


class Manifest(BaseModel):
  format: str = FORMAT
  version: int = FORMAT_VERSION
  recording_id: str
  created_at: datetime
  labsim_version: str = ""
  files: Dict[str, ManifestEntry]


class Annotations(BaseModel):
  name: str = ""
  description: str = ""


class IntegrityReport(BaseModel):
  ok: bool
  problems: List[str] = Field(default_factory=list)
  checked: Dict[str, int] = Field(default_factory=dict)


class RecordingSummary(BaseModel):
  """What the library lists."""

  recording_id: str
  name: str
  description: str
  status: str
  ok: Optional[bool]
  experiment_id: str
  experiment_name: str
  experiment_version: int
  lab_name: Optional[str]
  objective: str
  started_at: datetime
  duration_s: Optional[float]
  operations: int
  instruments: int
  events: int
  snapshots: int
  format_version: int
  size_bytes: int
  sealed: bool
  scenario_name: Optional[str] = None
  injected_failures: int = 0
