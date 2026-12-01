import asyncio
import io
import json
import pathlib
import stat
import tempfile
import time
import unittest
import zipfile

from fastapi.testclient import TestClient

from labsim.app import create_app
from labsim.engine import execute, replay
from labsim.engine.process import RunManager
from labsim.ir import PROTOCOL_TEMPLATES, apply_changes
from labsim.ir.changes import ApplyContext
from labsim.recording import (
  Annotations,
  RecordingConfig,
  RecordingError,
  RecordingReader,
  RecordingStore,
  SnapshotPolicy,
)
from labsim.twin import BUILTIN_DEFINITIONS, TEMPLATES as LAB_TEMPLATES

DEFS = {d.id: d for d in BUILTIN_DEFINITIONS}


def experiment():
  lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
  x = PROTOCOL_TEMPLATES["absorbance_standard_curve"].instantiate("exp_a", "Abs", lab_id="lab_a")
  x, _ = apply_changes(x, [{"type": "auto_assign"}], ApplyContext(layout=lab, definitions=DEFS))
  return x, lab


def record(store, policy=None, finish=True):
  x, lab = experiment()
  writer = store.begin("run_test", x.model_dump(mode="json"), lab.model_dump(mode="json"),
                       [d.model_dump(mode="json") for d in DEFS.values()], {"nodes": []}, {"metrics": {"makespan_s": 1349.2}},
                       RecordingConfig(objective="fifo", snapshots=policy or SnapshotPolicy(interval_s=120, every_events=40)))
  events = []

  def sink(e):
    events.append(e)
    writer.append(e)

  result = asyncio.run(execute(x, lab, DEFS, sink, objective="fifo"))
  if finish:
    writer.finish({"status": result.status, "ok": result.ok, "makespan_s": result.makespan_s}, result.status)
    store.seal(writer.metadata.recording_id)
  return writer.metadata.recording_id, events


class StoreCase(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.root = pathlib.Path(self.tmp.name)
    self.store = RecordingStore(self.root)

  def tearDown(self):
    for p in self.root.rglob("*"):  # sealed archives are read-only
      p.chmod(p.stat().st_mode | stat.S_IWUSR)
    self.tmp.cleanup()


class TestFormat(StoreCase):
  def test_seeking_reconstructs_exactly_the_replayed_state(self):
    rid, live = record(self.store)
    with self.store.open(rid) as r:
      self.assertTrue(r.sealed)
      events = r.sim_events()
      self.assertEqual(len(events), len(live))
      for t in range(0, 1400, 13):
        self.assertEqual(r.state_at(t).model_dump(), replay(events, until_t=t).model_dump(), t)
      # The recorded state matches what the engine produced live.
      self.assertEqual(r.state_at(1e9).model_dump(), replay(live).model_dump())

  def test_snapshots_follow_the_policy(self):
    rid, _ = record(self.store, SnapshotPolicy(interval_s=1e9, every_events=25))
    with self.store.open(rid) as r:
      snaps = r.snapshots()
      self.assertEqual(snaps[0].sequence, 1)  # right after the run starts
      self.assertEqual([s.sequence for s in snaps[1:-1]], [26, 51, 76, 101, 126])
      self.assertEqual(snaps[-1].sequence, len(r.events()))  # and at the end
      self.assertTrue(r.verify().ok)

  def test_event_schema(self):
    rid, _ = record(self.store)
    with self.store.open(rid) as r:
      first = json.loads(r.read_bytes("events.jsonl").decode().splitlines()[0])
      self.assertEqual(set(first), {"event_id", "session_id", "experiment_id", "sequence", "simulation_time_ms",
                                    "wall_time", "event_type", "source_id", "payload"})
      self.assertEqual((first["sequence"], first["event_type"], first["session_id"]), (1, "run.started", "run_test"))
      context = {n: r.json(n) for n in ("experiment.json", "layout.json", "definitions.json", "config.json", "plan.json")}
      self.assertEqual(context["experiment.json"]["id"], "exp_a")
      self.assertEqual({d["id"] for d in context["definitions.json"]}, {"bench_2000", "liquid_handler_8ch", "heater_shaker", "plate_reader_multimode"})
      self.assertEqual(context["config.json"]["objective"], "fifo")


class TestIntegrityAndImmutability(StoreCase):
  def test_sealed_recordings_are_read_only_and_written_once(self):
    rid, _ = record(self.store)
    path = self.store.archive_path(rid)
    self.assertFalse(path.stat().st_mode & stat.S_IWUSR)
    with self.assertRaises(RecordingError):
      self.store.seal(rid)
    before = path.read_bytes()
    self.store.set_annotations(rid, Annotations(name="Renamed", description="notes"))
    self.assertEqual(path.read_bytes(), before)  # annotations live beside the recording
    self.assertEqual(self.store.summary(rid).name, "Renamed")

  def test_tampering_is_detected(self):
    rid, _ = record(self.store)
    data = self.store.export_bytes(rid)
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
      for item in src.infolist():
        content = src.read(item.filename)
        if item.filename == "events.jsonl":
          content = content.replace(b'"run.completed"', b'"run.stopped"')
        dst.writestr(item.filename, content)
    other = RecordingStore(self.root / "other")
    with self.assertRaisesRegex(RecordingError, "checksum"):
      other.import_bytes(out.getvalue())

  def test_newer_format_and_garbage_are_refused(self):
    rid, _ = record(self.store)
    data = self.store.export_bytes(rid)
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
      for item in src.infolist():
        content = src.read(item.filename)
        if item.filename == "manifest.json":
          content = json.dumps({**json.loads(content), "version": 99}).encode()
        dst.writestr(item.filename, content)
    with self.assertRaisesRegex(RecordingError, "newer"):
      RecordingStore(self.root / "o1").import_bytes(out.getvalue())
    with self.assertRaisesRegex(RecordingError, "not a .labrec"):
      RecordingStore(self.root / "o2").import_bytes(b"hello")

  def test_crash_recovery_seals_what_was_written(self):
    rid, events = record(self.store, finish=False)  # the server "died" before finishing
    partial = self.store.partial_path(rid)
    with open(partial / "events.jsonl", "a") as f:
      f.write('{"event_id": "half-writ')  # a line cut off by the crash
    self.assertEqual(self.store.list()[0].sealed, False)
    recovered = RecordingStore(self.root).recover(active=set())
    self.assertEqual(recovered, [rid])
    with self.store.open(rid) as r:
      self.assertTrue(r.sealed)
      self.assertEqual(r.metadata.status, "interrupted")
      self.assertEqual(len(r.events()), len(events))
      self.assertTrue(r.verify().ok)


class TestExchange(StoreCase):
  def test_export_import_between_installations(self):
    rid, _ = record(self.store)
    self.store.set_annotations(rid, Annotations(name="Two plates", description="first try"))
    data = self.store.export_bytes(rid)
    other = RecordingStore(self.root / "elsewhere")
    self.assertEqual(other.import_bytes(data), rid)
    self.assertEqual(other.import_bytes(data), rid)  # importing again keeps one copy
    self.assertEqual(len(other.list()), 1)
    self.assertEqual(other.summary(rid).name, "Two plates")
    with self.store.open(rid) as a, other.open(rid) as b:
      self.assertEqual(a.state_at(700).model_dump(), b.state_at(700).model_dump())
      self.assertTrue(b.verify().ok)

  def test_search_and_delete(self):
    rid, _ = record(self.store)
    self.store.set_annotations(rid, Annotations(name="Calibration", description="dye curve"))
    self.assertEqual([s.recording_id for s in self.store.list("dye")], [rid])
    self.assertEqual(self.store.list("nothing-matches"), [])
    self.store.delete(rid)
    self.assertEqual(self.store.list(), [])


class TestCommandLine(StoreCase):
  def test_info_verify_and_state(self):
    import contextlib
    from labsim.recording.__main__ import main
    rid, _ = record(self.store)
    path = str(self.store.archive_path(rid))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
      self.assertEqual(main(["verify", path]), 0)
      self.assertEqual(main(["state", path, "--t", "700"]), 0)
    text = out.getvalue()
    self.assertTrue(text.startswith("ok"))
    self.assertIn('"assay1": "heater_shaker"', text)
    with contextlib.redirect_stderr(io.StringIO()):
      self.assertEqual(main(["info", str(self.root / "missing.labrec")]), 2)


class TestRunsAreRecorded(StoreCase):
  def test_every_run_is_recorded_and_reloaded_from_its_recording(self):
    x, lab = experiment()
    manager = RunManager(self.root)
    run = manager.start(x.model_dump(mode="json"), lab.model_dump(mode="json"),
                        [d.model_dump(mode="json") for d in DEFS.values()], "fifo", None, 0, None)
    deadline = time.monotonic() + 60
    while not run.finished and time.monotonic() < deadline:
      run.wait(len(run.events), 1.0)
    rid = run.info.recording_id
    with manager.recordings.open(rid) as r:
      self.assertTrue(r.sealed)
      self.assertEqual(r.metadata.status, "completed")
      self.assertEqual(len(r.events()), len(run.events))
      self.assertTrue(r.verify().ok)
    self.assertFalse(any(run.dir.glob("events.jsonl")))  # events live in the recording only
    again = RunManager(self.root).get(run.info.id)
    self.assertEqual([e.model_dump() for e in again.events], [e.to_sim().model_dump() for e in RecordingReader(manager.recordings.archive_path(rid)).events()])


class TestApi(unittest.TestCase):
  def test_library(self):
    with tempfile.TemporaryDirectory() as tmp, TestClient(create_app(pathlib.Path(tmp))) as client:
      xid = next(e["id"] for e in client.get("/api/experiments").json() if e["template"].startswith("absorbance"))
      rid = client.post(f"/api/experiments/{xid}/runs", json={"objective": "fifo"}).json()["id"]
      deadline = time.monotonic() + 60
      while client.get(f"/api/runs/{rid}").json()["info"]["status"] == "running" and time.monotonic() < deadline:
        client.get(f"/api/runs/{rid}/events", params={"after": 0, "wait": 1})
      recording_id = client.get(f"/api/runs/{rid}").json()["info"]["recording_id"]
      listed = client.get("/api/recordings").json()
      self.assertEqual([r["recording_id"] for r in listed], [recording_id])
      self.assertTrue(listed[0]["sealed"])
      self.assertEqual(client.patch(f"/api/recordings/{recording_id}", json={"name": "Run A", "description": "fifo"}).json()["name"], "Run A")
      self.assertEqual(len(client.get("/api/recordings", params={"q": "run a"}).json()), 1)
      self.assertTrue(client.post(f"/api/recordings/{recording_id}/verify").json()["ok"])
      state = client.get(f"/api/recordings/{recording_id}/state", params={"t": 700}).json()
      self.assertEqual(state["labware"]["assay1"], "heater_shaker")
      self.assertEqual(client.get(f"/api/recordings/{recording_id}/context").json()["experiment"]["id"], xid)
      events = client.get(f"/api/recordings/{recording_id}/events", params={"format": "recorded", "limit": 2}).json()
      self.assertEqual([e["sequence"] for e in events], [1, 2])
      download = client.get(f"/api/recordings/{recording_id}/download")
      self.assertIn("Run_A", download.headers["content-disposition"])
      lab = client.post(f"/api/recordings/{recording_id}/import-lab").json()
      self.assertIn("(from rec_", lab["name"])
      self.assertEqual(client.delete(f"/api/recordings/{recording_id}").status_code, 204)
      self.assertEqual(client.get("/api/recordings").json(), [])
      imported = client.post("/api/recordings/import", content=download.content,
                             headers={"Content-Type": "application/octet-stream"})
      self.assertEqual((imported.status_code, imported.json()["name"]), (201, "Run A"))
      self.assertEqual(client.post("/api/recordings/import", content=b"junk").status_code, 422)
      self.assertEqual(client.get("/api/recordings/rec_0000000000").status_code, 404)


if __name__ == "__main__":
  unittest.main()
