"""HTTP API for the recording library (labsim.recording)."""

from __future__ import annotations

import re
import threading
from collections import OrderedDict
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from labsim.playback import PlaybackSession, Timeline
from labsim.recording import (
  Annotations,
  IntegrityReport,
  RecordingError,
  RecordingStore,
  RecordingSummary,
)
from labsim.twin import InstrumentDefinition, LabLayout, TwinStore
from labsim.twin.store import new_lab_id

MAX_UPLOAD_BYTES = 200 * 1024 * 1024
SESSION_CACHE = 4  # playback sessions of sealed recordings kept in memory


class AnnotationsPatch(BaseModel):
  name: Optional[str] = Field(default=None, max_length=200)
  description: Optional[str] = Field(default=None, max_length=4000)


def build_router(store: RecordingStore, twin: TwinStore) -> APIRouter:
  router = APIRouter(prefix="/api/recordings")

  def opened(recording_id: str):
    try:
      return store.open(recording_id)
    except KeyError:
      raise HTTPException(404, f"no recording {recording_id!r}") from None
    except RecordingError as e:
      raise HTTPException(422, str(e)) from None

  # Playback sessions. A sealed recording never changes, so its session is cached; a recording
  # still being written (or interrupted before sealing) is read afresh every time.
  sessions: "OrderedDict[str, PlaybackSession]" = OrderedDict()
  lock = threading.Lock()

  def session(recording_id: str) -> PlaybackSession:
    with lock:
      cached = sessions.get(recording_id)
      if cached is not None and store.archive_path(recording_id).exists():
        sessions.move_to_end(recording_id)
        return cached
    with opened(recording_id) as reader:
      built = PlaybackSession(reader)
      sealed = reader.sealed
    if sealed:
      with lock:
        sessions[recording_id] = built
        while len(sessions) > SESSION_CACHE:
          sessions.popitem(last=False)
    return built

  def forget(recording_id: str) -> None:
    with lock:
      sessions.pop(recording_id, None)

  @router.get("", response_model=List[RecordingSummary])
  def list_recordings(q: str = "", experiment_id: Optional[str] = None) -> List[RecordingSummary]:
    return store.list(q, experiment_id)

  @router.post("/import", response_model=RecordingSummary, status_code=201)
  async def import_recording(request: Request) -> RecordingSummary:
    data = await request.body()
    if not data:
      raise HTTPException(422, "send the .labrec file as the request body")
    if len(data) > MAX_UPLOAD_BYTES:
      raise HTTPException(413, "recording too large")
    try:
      recording_id = store.import_bytes(data)
    except RecordingError as e:
      raise HTTPException(422, str(e)) from None
    return store.summary(recording_id)

  @router.get("/compare")
  def compare(a: str, b: str) -> Dict[str, Any]:
    """Two recordings side by side (labsim.whatif): durations, waits, every operation's start
    and duration, instrument utilization, the first difference, and both timelines."""
    from labsim.whatif import compare_recordings  # what-if analysis builds on playback
    result = compare_recordings(session(a), session(b))
    result.a.name, result.b.name = store.summary(a).name, store.summary(b).name
    return result.model_dump(mode="json")

  @router.get("/{recording_id}")
  def get(recording_id: str) -> Dict[str, Any]:
    with opened(recording_id) as reader:
      return {
        "summary": store.summary(recording_id).model_dump(mode="json"),
        "metadata": reader.metadata.model_dump(mode="json"),
        "config": reader.config.model_dump(mode="json"),
        "manifest": reader.manifest.model_dump(mode="json") if reader.manifest else None,
        "annotations": store.annotations(recording_id).model_dump(mode="json"),
      }

  @router.patch("/{recording_id}", response_model=RecordingSummary)
  def annotate(recording_id: str, patch: AnnotationsPatch) -> RecordingSummary:
    if not store.exists(recording_id):
      raise HTTPException(404, f"no recording {recording_id!r}")
    current = store.annotations(recording_id)
    store.set_annotations(recording_id, Annotations(
      name=current.name if patch.name is None else patch.name.strip(),
      description=current.description if patch.description is None else patch.description))
    return store.summary(recording_id)

  @router.delete("/{recording_id}", status_code=204)
  def delete(recording_id: str) -> Response:
    forget(recording_id)
    try:
      store.delete(recording_id)
    except KeyError:
      raise HTTPException(404, f"no recording {recording_id!r}") from None
    except RecordingError as e:
      raise HTTPException(409, str(e)) from None
    return Response(status_code=204)

  @router.get("/{recording_id}/download")
  def download(recording_id: str) -> Response:
    if not store.exists(recording_id):
      raise HTTPException(404, f"no recording {recording_id!r}")
    try:
      data = store.export_bytes(recording_id)
    except RecordingError as e:
      raise HTTPException(409, str(e)) from None
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", store.annotations(recording_id).name or recording_id).strip("_") or recording_id
    return Response(data, media_type="application/vnd.labsim.recording+zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}.{recording_id}.labrec"'})

  @router.post("/{recording_id}/verify", response_model=IntegrityReport)
  def verify(recording_id: str) -> IntegrityReport:
    with opened(recording_id) as reader:
      return reader.verify()

  @router.get("/{recording_id}/events")
  def events(recording_id: str, after: int = 0, limit: int = 0, format: str = "sim") -> List[Dict[str, Any]]:
    with opened(recording_id) as reader:
      items = [e for e in reader.events() if e.sequence > after]
      if limit:
        items = items[:limit]
      if format == "recorded":
        return [e.model_dump(mode="json") for e in items]
      return [e.to_sim().model_dump(mode="json") for e in items]

  @router.get("/{recording_id}/snapshots")
  def snapshots(recording_id: str) -> List[Dict[str, Any]]:
    with opened(recording_id) as reader:
      return [{"sequence": s.sequence, "simulation_time_ms": s.simulation_time_ms} for s in reader.snapshots()]

  @router.get("/{recording_id}/state")
  def state(recording_id: str, t: float) -> Dict[str, Any]:
    """The reconstructed state at simulated time t (seconds): nearest snapshot plus events."""
    with opened(recording_id) as reader:
      return reader.state_at(t).model_dump(mode="json")

  @router.get("/{recording_id}/context")
  def context(recording_id: str) -> Dict[str, Any]:
    """What the session ran on, so it can be shown without the experiment or lab stores."""
    with opened(recording_id) as reader:
      return {name: reader.json(f"{name}.json") for name in
              ("metadata", "config", "experiment", "layout", "definitions", "workflow", "plan", "result")}

  # Playback (labsim.playback): everything is reconstructed from the recording alone.

  @router.get("/{recording_id}/playback")
  def playback_open(recording_id: str) -> Dict[str, Any]:
    """Open a recording for playback: what it ran on, its timeline, and its final state."""
    with opened(recording_id) as reader:
      context = {name: reader.json(f"{name}.json") for name in
                 ("metadata", "config", "experiment", "layout", "definitions", "workflow", "plan", "result")}
      annotations = store.annotations(recording_id).model_dump(mode="json")
    s = session(recording_id)
    timeline = s.timeline()
    return {
      "context": context, "annotations": annotations, "timeline": timeline.model_dump(mode="json"),
      "final_state": s.state_at_seq(timeline.last_seq).model_dump(mode="json"),
    }

  @router.get("/{recording_id}/playback/timeline", response_model=Timeline)
  def playback_timeline(recording_id: str) -> Timeline:
    return session(recording_id).timeline()

  @router.get("/{recording_id}/playback/window")
  def playback_window(recording_id: str, t0: float, t1: float, max_events: int = 5000) -> Dict[str, Any]:
    """The state at t0 and the events in (t0, t1]: what a player needs around its playhead."""
    if t1 < t0:
      raise HTTPException(422, "t1 must not be before t0")
    return session(recording_id).window(t0, t1, max(1, min(max_events, 20000)))

  @router.get("/{recording_id}/playback/state")
  def playback_state(recording_id: str, t: Optional[float] = None, seq: Optional[int] = None) -> Dict[str, Any]:
    """The state after every event up to time t, or up to event seq."""
    s = session(recording_id)
    if seq is None and t is None:
      raise HTTPException(422, "give t or seq")
    position = seq if seq is not None else s.last_seq_at(t)
    return {"seq": position, "t": t if seq is None else s.time_of(position),
            "state": s.state_at_seq(position).model_dump(mode="json")}

  @router.get("/{recording_id}/playback/step")
  def playback_step(recording_id: str, seq: int, t: float, direction: int = 1, unit: str = "event") -> Dict[str, Any]:
    """Where a step lands: the next or previous event, or operation start or end."""
    try:
      return session(recording_id).step(seq, t, direction, unit)
    except ValueError as e:
      raise HTTPException(422, str(e)) from None

  @router.post("/{recording_id}/import-lab", response_model=LabLayout, status_code=201)
  def import_lab(recording_id: str) -> LabLayout:
    """Add the recorded lab layout (and any definitions this installation lacks) as a new lab,
    to view a recording made elsewhere. The recording itself is not changed."""
    with opened(recording_id) as reader:
      layout = reader.json("layout.json")
      definitions = reader.json("definitions.json") or []
      meta = reader.metadata
    if not layout:
      raise HTTPException(422, "this recording has no lab layout")
    known = twin.definitions()
    for d in definitions:
      if d["id"] not in known:
        twin.save_definition(InstrumentDefinition.model_validate({**d, "builtin": False}), create=True)
    lab = LabLayout.model_validate({**layout, "id": new_lab_id(), "name": f"{layout['name']} (from {meta.recording_id})", "revision": 0})
    return twin.create_lab(lab)

  return router
