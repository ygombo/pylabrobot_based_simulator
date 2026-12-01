"""Recording: every simulation session as an event stream with snapshots, sealed into a
portable, immutable .labrec archive (see format.py)."""

from labsim.recording.format import (
  EXTENSION,
  FORMAT_VERSION,
  Annotations,
  IntegrityReport,
  RecordedEvent,
  RecordingConfig,
  RecordingMetadata,
  RecordingSummary,
  Snapshot,
  SnapshotPolicy,
)
from labsim.recording.reader import RecordingError, RecordingReader
from labsim.recording.store import RecordingStore, RecordingWriter, new_recording_id

__all__ = [
  "Annotations", "EXTENSION", "FORMAT_VERSION", "IntegrityReport", "RecordedEvent", "RecordingConfig",
  "RecordingError", "RecordingMetadata", "RecordingReader", "RecordingStore", "RecordingSummary",
  "RecordingWriter", "Snapshot", "SnapshotPolicy", "new_recording_id",
]
