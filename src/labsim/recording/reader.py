"""Reading recordings: sealed .labrec archives, or the partial directory of one in progress."""

from __future__ import annotations

import bisect
import copy
import hashlib
import json
import re
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import ValidationError

from labsim.engine.events import SimEvent, SimState, apply
from labsim.recording.format import (
  CONTENT_FILES,
  FORMAT,
  FORMAT_VERSION,
  Annotations,
  IntegrityReport,
  Manifest,
  RecordedEvent,
  RecordingConfig,
  RecordingMetadata,
  Snapshot,
)


class RecordingError(Exception):
  pass


_HEADER = re.compile(r'^\{"sequence":(-?\d+),"simulation_time_ms":(-?\d+),')


class Snapshots(Sequence):
  """Snapshot lines of a recording. Positions (sequence, time) come from each line's start;
  a snapshot's state is parsed the first time it is used. A partial recording may end in a
  half-written line, which is ignored."""

  def __init__(self, lines: List[str], tolerate_last: bool = False) -> None:
    self._lines = lines
    self._parsed: Dict[int, Snapshot] = {}
    self._headers: List[Tuple[int, int]] = []
    for i, line in enumerate(lines):
      m = _HEADER.match(line)
      if m:
        self._headers.append((int(m.group(1)), int(m.group(2))))
        continue
      try:  # written by another serializer: parse it whole
        snap = Snapshot.model_validate_json(line)
      except ValidationError:
        if tolerate_last and i == len(lines) - 1:
          self._lines = lines[:-1]
          break
        raise
      self._parsed[i] = snap
      self._headers.append((snap.sequence, snap.simulation_time_ms))
    if tolerate_last and self._lines and len(self._lines) == len(lines):
      try:
        self[len(self._lines) - 1]
      except ValidationError:
        self._lines = self._lines[:-1]
        self._headers = self._headers[:-1]

  def headers(self) -> List[Tuple[int, int]]:
    """(sequence, simulation_time_ms) of every snapshot, without parsing states."""
    return list(self._headers)

  def __len__(self) -> int:
    return len(self._headers)

  def __getitem__(self, index):
    if isinstance(index, slice):
      return [self[i] for i in range(*index.indices(len(self)))]
    if index < 0:
      index += len(self)
    if not 0 <= index < len(self):
      raise IndexError(index)
    if index not in self._parsed:
      self._parsed[index] = Snapshot.model_validate_json(self._lines[index])
    return self._parsed[index]


class RecordingReader:
  def __init__(self, path: Path) -> None:
    self.path = Path(path)
    self.sealed = self.path.is_file()
    if self.sealed:
      try:
        self._zip = zipfile.ZipFile(self.path)
      except zipfile.BadZipFile:
        raise RecordingError(f"{self.path.name} is not a .labrec archive") from None
      names = set(self._zip.namelist())
      if "manifest.json" not in names:
        raise RecordingError("not a recording: manifest.json is missing")
      manifest = json.loads(self._zip.read("manifest.json"))
      if manifest.get("format") != FORMAT:
        raise RecordingError(f"not a recording (format {manifest.get('format')!r})")
      if int(manifest.get("version", 0)) > FORMAT_VERSION:
        raise RecordingError(f"recording format version {manifest['version']} is newer than this "
                             f"installation supports ({FORMAT_VERSION}); update labsim to open it")
      self.manifest: Optional[Manifest] = Manifest.model_validate(manifest)
    else:
      if not self.path.is_dir():
        raise RecordingError(f"no recording at {self.path}")
      self.manifest = None
    self._events: Optional[List[RecordedEvent]] = None
    self._snapshots: Optional[Snapshots] = None

  # Raw files.

  def has(self, name: str) -> bool:
    if self.sealed:
      return name in self._zip.namelist()
    return (self.path / name).exists()

  def read_bytes(self, name: str) -> bytes:
    if self.sealed:
      return self._zip.read(name)
    return (self.path / name).read_bytes()

  def json(self, name: str) -> Any:
    return json.loads(self.read_bytes(name)) if self.has(name) else None

  def close(self) -> None:
    if self.sealed:
      self._zip.close()

  # Content.

  @property
  def metadata(self) -> RecordingMetadata:
    return RecordingMetadata.model_validate(self.json("metadata.json"))

  @property
  def config(self) -> RecordingConfig:
    return RecordingConfig.model_validate(self.json("config.json"))

  @property
  def annotations(self) -> Annotations:
    data = self.json("annotations.json")
    return Annotations.model_validate(data) if data else Annotations()

  def events(self) -> List[RecordedEvent]:
    if self._events is None:
      text = self.read_bytes("events.jsonl").decode("utf-8") if self.has("events.jsonl") else ""
      # A crash can leave a half-written last line in a partial recording: ignore it.
      lines = [l for l in text.splitlines() if l.strip()]
      events = []
      for i, line in enumerate(lines):
        try:
          events.append(RecordedEvent.model_validate_json(line))
        except ValidationError:
          if self.sealed or i != len(lines) - 1:
            raise
      self._events = events
    return self._events

  def sim_events(self) -> List[SimEvent]:
    return [e.to_sim() for e in self.events()]

  def snapshots(self) -> "Snapshots":
    """The snapshots, parsed when used: opening a recording reads only their positions."""
    if self._snapshots is None:
      text = self.read_bytes("snapshots.jsonl").decode("utf-8") if self.has("snapshots.jsonl") else ""
      self._snapshots = Snapshots([l for l in text.splitlines() if l.strip()], tolerate_last=not self.sealed)
    return self._snapshots

  # Seeking: nearest snapshot at or before t, then the events after it.

  def state_at(self, t_s: float) -> SimState:
    t_ms = int(round(t_s * 1000))
    snaps = self.snapshots()
    times = [h[1] for h in snaps.headers()]
    i = bisect.bisect_right(times, t_ms) - 1
    if i >= 0:
      base = snaps[i]
      state = copy.deepcopy(base.state)
      after = base.sequence
    else:
      state, after = SimState(), 0
    for e in self.events():
      if e.sequence <= after:
        continue
      if e.simulation_time_ms > t_ms:
        break
      apply(state, e.to_sim())
    return state

  # Integrity.

  def verify(self, deep: bool = True) -> IntegrityReport:
    problems: List[str] = []
    checked: Dict[str, int] = {}
    if self.sealed:
      assert self.manifest is not None
      if self.manifest.recording_id != self.json("metadata.json").get("recording_id"):
        problems.append("manifest and metadata name different recordings")
      for name in CONTENT_FILES:
        if name not in self.manifest.files:
          problems.append(f"{name} is not listed in the manifest")
      for name, entry in self.manifest.files.items():
        if not self.has(name):
          problems.append(f"{name} is listed but missing")
          continue
        data = self.read_bytes(name)
        if len(data) != entry.bytes or hashlib.sha256(data).hexdigest() != entry.sha256:
          problems.append(f"{name} does not match its checksum (modified or corrupted)")
      checked["files"] = len(self.manifest.files)
    try:
      events = self.events()
      snapshots = list(self.snapshots()) if deep else self.snapshots()  # deep: every state parsed
    except (ValidationError, ValueError) as e:
      return IntegrityReport(ok=False, problems=problems + [f"unreadable content: {e}"], checked=checked)
    checked["events"] = len(events)
    checked["snapshots"] = len(snapshots)
    for a, b in zip(events, events[1:]):
      if b.sequence != a.sequence + 1:
        problems.append(f"event sequence jumps from {a.sequence} to {b.sequence}")
        break
    if events and events[0].sequence != 1:
      problems.append("events do not start at sequence 1")
    session = {e.session_id for e in events}
    if len(session) > 1:
      problems.append("events from more than one session")
    meta = self.json("metadata.json") or {}
    if self.sealed and meta.get("events") not in (None, len(events)):
      problems.append(f"metadata says {meta.get('events')} events, the stream has {len(events)}")
    if deep and not problems:
      # Every snapshot must equal the replay of the events up to it.
      state, index = SimState(), 0
      for snap in snapshots:
        while index < len(events) and events[index].sequence <= snap.sequence:
          apply(state, events[index].to_sim())
          index += 1
        if state != snap.state:
          problems.append(f"snapshot at sequence {snap.sequence} differs from the replayed events")
          break
      checked["snapshots_replayed"] = len(snapshots)
    return IntegrityReport(ok=not problems, problems=problems, checked=checked)

  def __enter__(self) -> "RecordingReader":
    return self

  def __exit__(self, *exc: Any) -> None:
    self.close()
