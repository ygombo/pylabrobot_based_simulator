"""Recording storage: write while a session runs, seal into an immutable .labrec when it ends.

  data/recordings/<id>.partial/     a recording in progress: context files plus append-only
                                    events.jsonl and snapshots.jsonl (crash-safe: every line is
                                    flushed; a server crash leaves a readable prefix)
  data/recordings/<id>.labrec       a sealed recording: written once (exclusive create),
                                    read-only, checksummed
  data/recordings/<id>.annotations.json   name and description (editable; not part of the recording)

On start-up, partial recordings left by a crash are sealed with status "interrupted".
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import shutil
import stat
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, IO, List, Optional

from labsim.engine.events import SimEvent, SimState, apply
from labsim.recording.format import (
  CONTENT_FILES,
  EXTENSION,
  FORMAT_VERSION,
  Annotations,
  Manifest,
  ManifestEntry,
  RecordedEvent,
  RecordingConfig,
  RecordingMetadata,
  RecordingSummary,
  Snapshot,
)
from labsim.recording.reader import RecordingError, RecordingReader

ID = re.compile(r"^rec_[0-9a-f]{10}$")


def _labsim_version() -> str:
  try:
    from importlib.metadata import version
    return version("labsim")
  except Exception:
    return ""


def _write_json_atomic(path: Path, data: Any) -> None:
  tmp = path.with_name(f".{path.name}.tmp")
  tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
  os.replace(tmp, path)


def _publish(staged: Path, target: Path) -> None:
  """Move a finished, read-only file into place without ever replacing an existing one."""
  try:
    os.link(staged, target)  # atomic, and fails if the target exists
  except FileExistsError:
    raise RecordingError(f"{target.name} already exists; recordings are written once") from None
  except OSError:  # filesystems without hard links: exclusive create
    with open(target, "xb") as out:
      out.write(staged.read_bytes())
    os.chmod(target, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
  staged.unlink()


def new_recording_id() -> str:
  return f"rec_{uuid.uuid4().hex[:10]}"



def _injected(failures: Optional[Dict[str, Any]]) -> int:
  if not failures:
    return 0
  rnd = failures.get("random") or {}
  return len(failures.get("failures", [])) + (1 if rnd.get("operation_failure_rate") or rnd.get("delay_rate") else 0)

class RecordingWriter:
  """Appends one session's events (and snapshots by policy) to a partial recording."""

  def __init__(self, directory: Path, metadata: RecordingMetadata, config: RecordingConfig) -> None:
    self.dir = directory
    self.metadata = metadata
    self.config = config
    self.state = SimState()
    self.events = 0
    self.snapshots = 0
    self._last_snapshot_ms: Optional[int] = None
    self._events_since_snapshot = 0
    self._last_sequence = 0
    self._events_file: IO[str] = open(directory / "events.jsonl", "a", encoding="utf-8")
    self._snapshots_file: IO[str] = open(directory / "snapshots.jsonl", "a", encoding="utf-8")
    self.closed = False

  def append(self, event: SimEvent) -> RecordedEvent:
    if self.closed:
      raise RecordingError("the recording is closed")
    recorded = RecordedEvent.from_sim(event, self.metadata.session_id, self.metadata.experiment_id)
    self._events_file.write(recorded.model_dump_json() + "\n")
    self._events_file.flush()
    # Snapshots are folds of the *recorded* events, so a replay of the file reproduces them exactly.
    apply(self.state, recorded.to_sim())
    self.events += 1
    self._events_since_snapshot += 1
    self._last_sequence = recorded.sequence
    policy = self.config.snapshots
    due = (
      self._last_snapshot_ms is None
      or self._events_since_snapshot >= policy.every_events
      or (recorded.simulation_time_ms - self._last_snapshot_ms >= policy.interval_s * 1000
          and self._events_since_snapshot >= min(policy.min_events, policy.every_events))
    )
    if due:
      self._snapshot(recorded.simulation_time_ms)
    return recorded

  def _snapshot(self, t_ms: int) -> None:
    snap = Snapshot(sequence=self._last_sequence, simulation_time_ms=t_ms, state=copy.deepcopy(self.state))
    self._snapshots_file.write(snap.model_dump_json() + "\n")
    self._snapshots_file.flush()
    self.snapshots += 1
    self._last_snapshot_ms = t_ms
    self._events_since_snapshot = 0

  def finish(self, result: Dict[str, Any], status: str) -> None:
    """Final snapshot, result and metadata. The store then seals the directory."""
    if self.closed:
      return
    if self._events_since_snapshot:
      self._snapshot(int(round(self.state.t * 1000)))
    self._events_file.close()
    self._snapshots_file.close()
    self.closed = True
    self.metadata.status = status
    self.metadata.ok = result.get("ok")
    self.metadata.finished_at = datetime.now(timezone.utc)
    self.metadata.duration_s = result.get("makespan_s", self.state.makespan_s or self.state.t)
    self.metadata.events = self.events
    self.metadata.snapshots = self.snapshots
    _write_json_atomic(self.dir / "result.json", result)
    _write_json_atomic(self.dir / "metadata.json", json.loads(self.metadata.model_dump_json()))


class RecordingStore:
  def __init__(self, root: Path) -> None:
    self.dir = Path(root) / "recordings"
    self.dir.mkdir(parents=True, exist_ok=True)

  # Paths.

  def _check(self, recording_id: str) -> str:
    if not ID.match(recording_id):
      raise KeyError(recording_id)
    return recording_id

  def archive_path(self, recording_id: str) -> Path:
    return self.dir / f"{self._check(recording_id)}{EXTENSION}"

  def partial_path(self, recording_id: str) -> Path:
    return self.dir / f"{self._check(recording_id)}.partial"

  def _annotations_path(self, recording_id: str) -> Path:
    return self.dir / f"{self._check(recording_id)}.annotations.json"

  def exists(self, recording_id: str) -> bool:
    return self.archive_path(recording_id).exists() or self.partial_path(recording_id).exists()

  # Writing.

  def begin(
    self, session_id: str, experiment: Dict[str, Any], layout: Optional[Dict[str, Any]],
    definitions: List[Dict[str, Any]], workflow: Optional[Dict[str, Any]], plan: Optional[Dict[str, Any]],
    config: RecordingConfig, recording_id: Optional[str] = None,
  ) -> RecordingWriter:
    recording_id = recording_id or new_recording_id()
    directory = self.partial_path(recording_id)
    directory.mkdir(parents=False)
    used = {i["definition_id"] for i in (layout or {}).get("instruments", [])}
    config.labsim_version = config.labsim_version or _labsim_version()
    metadata = RecordingMetadata(
      recording_id=recording_id, session_id=session_id, experiment_id=experiment["id"],
      experiment_name=experiment.get("name", ""), experiment_version=experiment.get("version", 0),
      lab_id=(layout or {}).get("id"), lab_name=(layout or {}).get("name"), objective=config.objective,
      started_at=datetime.now(timezone.utc),
      planned_duration_s=(plan or {}).get("metrics", {}).get("makespan_s"),
      operations=len(experiment.get("operations", [])),
      instruments=len((layout or {}).get("instruments", [])),
      scenario_name=(config.scenario or {}).get("name"),
      injected_failures=_injected(config.failures),
    )
    for name, data in (
      ("config.json", json.loads(config.model_dump_json())), ("experiment.json", experiment),
      ("layout.json", layout), ("definitions.json", [d for d in definitions if d["id"] in used]),
      ("workflow.json", workflow), ("plan.json", plan),
      ("metadata.json", json.loads(metadata.model_dump_json())),
    ):
      _write_json_atomic(directory / name, data)
    return RecordingWriter(directory, metadata, config)

  def seal(self, recording_id: str) -> Path:
    """Pack a finished partial recording into its immutable archive."""
    partial = self.partial_path(recording_id)
    target = self.archive_path(recording_id)
    if target.exists():
      raise RecordingError(f"{recording_id} is already sealed; recordings are written once")
    files: Dict[str, bytes] = {}
    for name in CONTENT_FILES:
      path = partial / name
      files[name] = path.read_bytes() if path.exists() else (b"" if name.endswith(".jsonl") else b"null")
    metadata = json.loads(files["metadata.json"])
    manifest = Manifest(
      recording_id=recording_id, created_at=datetime.now(timezone.utc), labsim_version=_labsim_version(),
      version=FORMAT_VERSION,
      files={name: ManifestEntry(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data)) for name, data in files.items()},
    )
    tmp = self.dir / f".{recording_id}.labrec.tmp"
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
      zf.writestr("manifest.json", manifest.model_dump_json(indent=2))
      for name, data in files.items():
        zf.writestr(name, data)
    os.chmod(tmp, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    _publish(tmp, target)
    shutil.rmtree(partial)
    if not self._annotations_path(recording_id).exists():
      self.set_annotations(recording_id, Annotations(
        name=f"{metadata.get('experiment_name', '')} · {metadata.get('objective', '')}".strip(" ·")))
    return target

  def recover(self, active: set) -> List[str]:
    """Seal partial recordings no session is writing any more (the server stopped mid-run)."""
    recovered = []
    for partial in sorted(self.dir.glob("rec_*.partial")):
      recording_id = partial.name[:-len(".partial")]
      if recording_id in active or self.archive_path(recording_id).exists():
        continue
      reader = RecordingReader(partial)
      metadata = reader.metadata
      events = reader.events()
      state = SimState()
      for e in events:
        apply(state, e.to_sim())
      # Rewrite the event file without a possibly half-written last line.
      (partial / "events.jsonl").write_text("".join(e.model_dump_json() + "\n" for e in events), encoding="utf-8")
      snaps = [s for s in reader.snapshots() if s.sequence <= (events[-1].sequence if events else 0)]
      (partial / "snapshots.jsonl").write_text("".join(s.model_dump_json() + "\n" for s in snaps), encoding="utf-8")
      metadata.status = "interrupted"
      metadata.ok = False
      metadata.events, metadata.snapshots = len(events), len(snaps)
      metadata.duration_s = state.t
      metadata.finished_at = datetime.now(timezone.utc)
      _write_json_atomic(partial / "metadata.json", json.loads(metadata.model_dump_json()))
      _write_json_atomic(partial / "result.json", {"status": "interrupted", "ok": False,
                                                    "failures": {"_engine": "the server stopped during the run"}})
      self.seal(recording_id)
      recovered.append(recording_id)
    return recovered

  # Reading and the library.

  def open(self, recording_id: str) -> RecordingReader:
    archive = self.archive_path(recording_id)
    if archive.exists():
      return RecordingReader(archive)
    partial = self.partial_path(recording_id)
    if partial.exists():
      return RecordingReader(partial)
    raise KeyError(recording_id)

  def annotations(self, recording_id: str) -> Annotations:
    path = self._annotations_path(recording_id)
    return Annotations.model_validate_json(path.read_text()) if path.exists() else Annotations()

  def set_annotations(self, recording_id: str, annotations: Annotations) -> Annotations:
    _write_json_atomic(self._annotations_path(recording_id), json.loads(annotations.model_dump_json()))
    return annotations

  def summary(self, recording_id: str) -> RecordingSummary:
    with self.open(recording_id) as reader:
      meta = reader.metadata
      sealed = reader.sealed
      live_events = len(reader.events()) if not sealed else meta.events
      live_snaps = len(reader.snapshots()) if not sealed else meta.snapshots
      version = reader.manifest.version if reader.manifest else FORMAT_VERSION
    notes = self.annotations(recording_id)
    path = self.archive_path(recording_id)
    return RecordingSummary(
      recording_id=recording_id, name=notes.name or meta.experiment_name, description=notes.description,
      status=meta.status, ok=meta.ok, experiment_id=meta.experiment_id, experiment_name=meta.experiment_name,
      experiment_version=meta.experiment_version, lab_name=meta.lab_name, objective=meta.objective,
      started_at=meta.started_at, duration_s=meta.duration_s, operations=meta.operations,
      instruments=meta.instruments, events=live_events, snapshots=live_snaps, format_version=version,
      size_bytes=path.stat().st_size if path.exists() else 0, sealed=sealed, scenario_name=meta.scenario_name,
      injected_failures=meta.injected_failures,
    )

  def ids(self) -> List[str]:
    found = {p.name[:-len(EXTENSION)] for p in self.dir.glob(f"rec_*{EXTENSION}")}
    found |= {p.name[:-len(".partial")] for p in self.dir.glob("rec_*.partial")}
    return sorted(i for i in found if ID.match(i))

  def list(self, query: str = "", experiment_id: Optional[str] = None) -> List[RecordingSummary]:
    out = []
    q = query.strip().lower()
    for recording_id in self.ids():
      try:
        s = self.summary(recording_id)
      except (RecordingError, ValueError, KeyError):
        continue
      if experiment_id and s.experiment_id != experiment_id:
        continue
      if q and q not in " ".join([s.recording_id, s.name, s.description, s.experiment_name, s.lab_name or "", s.objective, s.status, s.scenario_name or "",
                                 "failures" if s.injected_failures else ""]).lower():
        continue
      out.append(s)
    return sorted(out, key=lambda s: s.started_at, reverse=True)

  def delete(self, recording_id: str) -> None:
    archive = self.archive_path(recording_id)
    if self.partial_path(recording_id).exists():
      raise RecordingError("the recording is still being written")
    if not archive.exists():
      raise KeyError(recording_id)
    os.chmod(archive, stat.S_IWUSR | stat.S_IRUSR)
    archive.unlink()
    self._annotations_path(recording_id).unlink(missing_ok=True)

  # Exchange.

  def export_bytes(self, recording_id: str) -> bytes:
    """The sealed archive as recorded, plus the current annotations as an extra entry (not in
    the manifest, so checksums are unaffected)."""
    archive = self.archive_path(recording_id)
    if not archive.exists():
      raise RecordingError("only sealed recordings can be exported")
    out = io.BytesIO()
    with zipfile.ZipFile(archive) as src, zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as dst:
      for item in src.infolist():
        if item.filename != "annotations.json":
          dst.writestr(item, src.read(item.filename))
      dst.writestr("annotations.json", self.annotations(recording_id).model_dump_json(indent=2))
    return out.getvalue()

  def import_bytes(self, data: bytes) -> str:
    """Verify an archive and add it to the library. The same recording imported twice is kept
    once; a different recording with an existing id is refused."""
    tmp = self.dir / f".import-{uuid.uuid4().hex}.labrec"
    tmp.write_bytes(data)
    try:
      with RecordingReader(tmp) as reader:
        if not reader.sealed:
          raise RecordingError("not a sealed recording")
        report = reader.verify()
        if not report.ok:
          raise RecordingError("integrity check failed: " + "; ".join(report.problems))
        recording_id = reader.manifest.recording_id
        notes = reader.annotations
        manifest_bytes = reader.read_bytes("manifest.json")
      self._check(recording_id)
      target = self.archive_path(recording_id)
      if target.exists():
        with zipfile.ZipFile(target) as existing:
          if existing.read("manifest.json") == manifest_bytes:
            return recording_id  # already in the library
        raise RecordingError(f"a different recording with id {recording_id} already exists")
      # Store without the exported annotations entry (annotations live beside the archive).
      clean = io.BytesIO()
      with zipfile.ZipFile(tmp) as src, zipfile.ZipFile(clean, "w", compression=zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
          if item.filename != "annotations.json":
            dst.writestr(item, src.read(item.filename))
      staged = self.dir / f".{recording_id}.labrec.tmp"
      staged.write_bytes(clean.getvalue())
      os.chmod(staged, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
      _publish(staged, target)
      self.set_annotations(recording_id, notes)
      return recording_id
    finally:
      tmp.unlink(missing_ok=True)
