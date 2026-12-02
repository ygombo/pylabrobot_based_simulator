"""Playback engine (labsim.playback): reconstruction from recordings alone must reproduce, exactly,
the states the engine went through live; windows, steps and the timeline must agree with it."""

import asyncio
import contextlib
import copy
import io
import json
import pathlib
import stat
import tempfile
import time
import unittest

from fastapi.testclient import TestClient

from labsim.app import create_app
from labsim.engine import execute
from labsim.engine.events import SimEvent, SimState, apply
from labsim.ir import PROTOCOL_TEMPLATES, apply_changes
from labsim.ir.changes import ApplyContext
from labsim.playback import PlaybackSession
from labsim.recording import RecordingConfig, RecordingStore, SnapshotPolicy
from labsim.twin import BUILTIN_DEFINITIONS, TEMPLATES as LAB_TEMPLATES

DEFS = {d.id: d for d in BUILTIN_DEFINITIONS}


def bound(x, lab):
  x = x.model_copy(update={"lab_id": lab.id})
  x, _ = apply_changes(x, [{"type": "auto_assign"}], ApplyContext(layout=lab, definitions=DEFS))
  return x


def absorbance():
  lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
  return bound(PROTOCOL_TEMPLATES["absorbance_standard_curve"].instantiate("exp_a", "Abs"), lab), lab


def fluorescence():
  lab = LAB_TEMPLATES["cell_assay_cell"][1]("lab_c")
  x = bound(PROTOCOL_TEMPLATES["fluorescence_incubation_assay"].instantiate(
    "exp_f", "F", {"excitation_nm": 485, "emission_nm": 528}), lab)
  return x, lab


def record_live(store, x, lab, policy):
  """Run the engine, recording it, and keep the state the engine was in after every event."""
  writer = store.begin("run_pb", x.model_dump(mode="json"), lab.model_dump(mode="json"),
                       [d.model_dump(mode="json") for d in DEFS.values()], {"nodes": []}, {"metrics": {}},
                       RecordingConfig(objective="makespan", snapshots=policy))
  live = SimState()
  states = {0: SimState()}
  events = []

  def sink(e: SimEvent):
    events.append(e)
    writer.append(e)
    apply(live, e)
    states[e.seq] = copy.deepcopy(live)

  result = asyncio.run(execute(x, lab, DEFS, sink, objective="makespan"))
  writer.finish({"status": result.status, "ok": result.ok, "makespan_s": result.makespan_s}, result.status)
  store.seal(writer.metadata.recording_id)
  return writer.metadata.recording_id, events, states


def live_state_at(events, states, t):
  seq = max([0] + [e.seq for e in events if e.t <= t + 1e-9])
  return states[seq]


class Case(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.root = pathlib.Path(self.tmp.name)
    self.store = RecordingStore(self.root)

  def tearDown(self):
    for p in self.root.rglob("*"):  # sealed archives are read-only
      p.chmod(p.stat().st_mode | stat.S_IWUSR)
    self.tmp.cleanup()

  def session(self, rid):
    with self.store.open(rid) as reader:
      return PlaybackSession(reader)


class TestDeterminism(Case):
  def test_every_position_reconstructs_the_live_state(self):
    x, lab = absorbance()
    rid, events, states = record_live(self.store, x, lab, SnapshotPolicy(interval_s=100, every_events=25))
    s = self.session(rid)
    self.assertGreater(len(s.snapshots), 3)
    for seq, expected in states.items():
      self.assertEqual(s.state_at_seq(seq).model_dump(), expected.model_dump(), f"seq {seq}")
    for t in [0, 0.5, 44.2, 100, 615, 615.0001, 700, 1000, 1335.9, 1336, 1e6]:
      self.assertEqual(s.state_at_time(t).model_dump(), live_state_at(events, states, t).model_dump(), f"t {t}")

  def test_long_assay_selected_times(self):
    x, lab = fluorescence()  # 24 h incubation: snapshots by time do the work
    rid, events, states = record_live(self.store, x, lab, SnapshotPolicy(interval_s=600, every_events=500))
    s = self.session(rid)
    end = events[-1].t
    self.assertGreater(end, 24 * 3600)
    times = [0, 1, 3600, 12 * 3600 + 7, 24 * 3600, end - 1, end] + [end * k / 37 for k in range(37)]
    for t in times:
      self.assertEqual(s.state_at_time(t).model_dump(), live_state_at(events, states, t).model_dump(), f"t {t}")

  def test_two_sessions_over_one_recording_agree(self):
    x, lab = absorbance()
    rid, _, _ = record_live(self.store, x, lab, SnapshotPolicy())
    a, b = self.session(rid), self.session(rid)
    for t in range(0, 1400, 50):
      self.assertEqual(a.state_at_time(t).model_dump(), b.state_at_time(t).model_dump())
    self.assertEqual(a.timeline().model_dump(), b.timeline().model_dump())


class TestWindowsAndSteps(Case):
  def setUp(self):
    super().setUp()
    x, lab = absorbance()
    self.rid, self.events, self.states = record_live(self.store, x, lab, SnapshotPolicy(interval_s=100, every_events=25))
    self.s = self.session(self.rid)

  def fold(self, window, t):
    state = SimState.model_validate(window["base_state"])
    for e in window["events"]:
      if e["t"] > t + 1e-9:
        break
      apply(state, SimEvent.model_validate(e))
    return state

  def test_a_window_reconstructs_every_moment_it_covers(self):
    for t0, t1, cap in [(-0.001, 2000, 5000), (100, 400, 5000), (600, 650, 3), (0, 1336, 10), (-0.001, 0, 2)]:
      w = self.s.window(t0, t1, cap)
      valid_to = w["valid_to"] if w["valid_to"] is not None else 1e9
      self.assertGreater(valid_to, t0)
      self.assertEqual(w["base_state"], self.s.state_at_time(t0).model_dump(mode="json"))
      if w["valid_to"] is not None:
        self.assertTrue(all(e["t"] < w["valid_to"] for e in w["events"]))
      for k in range(11):
        t = t0 + (min(valid_to, t1 + 50) - t0) * k / 10
        if t0 <= t < valid_to:
          self.assertEqual(self.fold(w, t).model_dump(), live_state_at(self.events, self.states, t).model_dump(),
                           (t0, t1, cap, t))

  def test_dense_windows_never_split_a_moment(self):
    times = [e.t for e in self.events]
    w = self.s.window(-0.001, 2000, 1)
    first_t = w["events"][0]["t"]
    self.assertEqual(len(w["events"]), times.count(first_t))  # all events at the first moment
    self.assertGreater(w["valid_to"], first_t)

  def test_steps(self):
    last = self.events[-1].seq
    self.assertEqual(self.s.step(0, 0, 1)["seq"], 1)
    self.assertEqual(self.s.step(1, 0, -1), {"seq": 0, "t": 0.0, "event": None})
    self.assertEqual(self.s.step(last, 1336, 1)["seq"], last)
    mid = self.s.step(40, 0, 1)
    self.assertEqual((mid["seq"], mid["t"]), (41, self.events[40].t))
    self.assertEqual(mid["event"]["type"], self.events[40].type)
    bounds = self.s.timeline().boundaries
    nxt = self.s.step(0, 0, 1, "operation")
    self.assertEqual(nxt["t"], bounds[1] if bounds[0] == 0 else bounds[0])
    self.assertEqual(nxt["seq"], self.s.last_seq_at(nxt["t"]))
    self.assertEqual(self.s.step(0, 700, -1, "operation")["t"], max(b for b in bounds if b < 700))
    self.assertEqual(self.s.step(0, 1336, 1, "operation")["t"], 1336)
    with self.assertRaises(ValueError):
      self.s.step(0, 0, 1, "hour")


class TestTimeline(Case):
  def test_timeline_matches_the_events(self):
    x, lab = absorbance()
    rid, events, states = record_live(self.store, x, lab, SnapshotPolicy())
    tl = self.session(rid).timeline()
    final = states[events[-1].seq]
    self.assertEqual((tl.events, tl.last_seq, tl.duration_s), (len(events), events[-1].seq, 1336.0))
    self.assertEqual({o.id for o in tl.operations}, set(final.operations))
    for o in tl.operations:
      st = final.operations[o.id]
      self.assertEqual((o.start_s, o.end_s, o.status), (st.start_s, st.end_s, st.status))
      self.assertGreaterEqual(o.waited_s, 0)
      self.assertLessEqual(o.ready_s, o.start_s)
    self.assertEqual(len(tl.transfers), sum(1 for e in events if e.type == "labware.moved"))
    self.assertTrue(all(m.end_s is not None and m.end_s >= m.start_s for m in tl.transfers))
    self.assertEqual(len(tl.measurements), sum(1 for e in events if e.type == "measurement"))
    self.assertEqual({l.instance for l in tl.lanes}, {i for o in final.operations.values() for i in o.instruments})
    for lane in tl.lanes:
      self.assertAlmostEqual(lane.busy_s, sum(i.end_s - i.start_s for i in lane.intervals))
      self.assertTrue(all(a.end_s <= b.start_s + 1e-9 for a, b in zip(lane.intervals, lane.intervals[1:])
                          if lane.kind != "heater_shaker"))
    self.assertEqual(tl.boundaries, sorted(set(tl.boundaries)))
    self.assertIn("run.completed", [m.type for m in tl.markers])
    # The waits are the ones the planner explains: a plate waits for the shared heater-shaker.
    self.assertGreater(sum(o.waited_s for o in tl.operations), 0)

  def test_cli_prints_the_timeline(self):
    from labsim.recording.__main__ import main
    x, lab = absorbance()
    rid, _, _ = record_live(self.store, x, lab, SnapshotPolicy())
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
      self.assertEqual(main(["timeline", str(self.store.archive_path(rid))]), 0)
    text = out.getvalue()
    self.assertIn("completed, ", text)
    self.assertIn("p1_read", text)
    self.assertIn("waited", text)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
      main(["timeline", str(self.store.archive_path(rid)), "--json"])
    self.assertEqual(json.loads(out.getvalue())["recording_id"], rid)

  def test_failures_and_skips_are_markers(self):
    x, lab = fluorescence()
    next(r for r in x.resources if r.id == "media").volume_ul_per_well = 20000  # enough for one plate
    rid, events, _ = record_live(self.store, x, lab, SnapshotPolicy())
    tl = self.session(rid).timeline()
    severities = {m.type: m.severity for m in tl.markers}
    self.assertEqual(severities.get("operation.failed"), "error")
    self.assertEqual(severities.get("operation.skipped"), "warning")
    failed = [o for o in tl.operations if o.status == "failed"]
    self.assertTrue(failed and all(o.error for o in failed))

  def test_interrupted_recording_plays_up_to_where_it_stopped(self):
    x, lab = absorbance()
    writer = self.store.begin("run_cut", x.model_dump(mode="json"), lab.model_dump(mode="json"), [], {}, {},
                              RecordingConfig(objective="makespan"))
    events = []

    def sink(e):
      if len(events) < 60:
        events.append(e)
        writer.append(e)

    asyncio.run(execute(x, lab, DEFS, sink, objective="makespan"))
    rid = writer.metadata.recording_id
    s = self.session(rid)  # still a partial directory
    tl = s.timeline()
    self.assertEqual(tl.events, 60)
    self.assertAlmostEqual(tl.duration_s, events[-1].t)
    running = [o for o in tl.operations if o.status == "running"]
    self.assertTrue(all(o.end_s == tl.duration_s for o in running))


class TestApi(unittest.TestCase):
  def test_playback_endpoints(self):
    with tempfile.TemporaryDirectory() as tmp, TestClient(create_app(pathlib.Path(tmp))) as client:
      xid = next(e["id"] for e in client.get("/api/experiments").json() if e["template"].startswith("absorbance"))
      rid = client.post(f"/api/experiments/{xid}/runs", json={"objective": "fifo"}).json()["id"]
      deadline = time.monotonic() + 60
      while client.get(f"/api/runs/{rid}").json()["info"]["status"] == "running" and time.monotonic() < deadline:
        client.get(f"/api/runs/{rid}/events", params={"after": 0, "wait": 1})
      recording = client.get(f"/api/runs/{rid}").json()["info"]["recording_id"]
      base = f"/api/recordings/{recording}/playback"

      opened = client.get(base).json()
      tl = opened["timeline"]
      self.assertEqual(opened["context"]["experiment"]["id"], xid)
      self.assertIsNotNone(opened["context"]["layout"])
      self.assertEqual(opened["final_state"]["status"], "completed")
      self.assertEqual(tl["duration_s"], 1336.0)
      self.assertEqual(client.get(f"{base}/timeline").json(), tl)

      w = client.get(f"{base}/window", params={"t0": 600, "t1": 700}).json()
      at = client.get(f"{base}/state", params={"t": 600}).json()
      self.assertEqual(w["base_state"], at["state"])
      self.assertEqual(w["base_seq"], at["seq"])
      self.assertTrue(all(600 < e["t"] <= 700 for e in w["events"]))
      self.assertEqual(client.get(f"{base}/window", params={"t0": 10, "t1": 5}).status_code, 422)

      by_seq = client.get(f"{base}/state", params={"seq": tl["last_seq"]}).json()
      self.assertEqual(by_seq["state"], opened["final_state"])
      self.assertEqual(client.get(f"{base}/state").status_code, 422)
      step = client.get(f"{base}/step", params={"seq": 0, "t": 0, "direction": 1}).json()
      self.assertEqual((step["seq"], step["event"]["type"]), (1, "run.started"))
      self.assertEqual(client.get(f"{base}/step", params={"seq": 0, "t": 0, "unit": "x"}).status_code, 422)
      self.assertEqual(client.get("/api/recordings/rec_0000000000/playback").status_code, 404)

      # Playback never touches the experiment, its runs or the lab.
      versions = client.get(f"/api/experiments/{xid}/history").json()
      runs = client.get("/api/runs").json()
      for t in (0, 300, 900, 1336):
        client.get(f"{base}/window", params={"t0": t - 100, "t1": t + 100})
      self.assertEqual(client.get(f"/api/experiments/{xid}/history").json(), versions)
      self.assertEqual(client.get("/api/runs").json(), runs)
      self.assertEqual(client.delete(f"/api/recordings/{recording}").status_code, 204)
      self.assertEqual(client.get(base).status_code, 404)  # the cached session went with it


if __name__ == "__main__":
  unittest.main()
