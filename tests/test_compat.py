"""Backward compatibility: data directories written by earlier versions of labsim open, verify,
play back and keep working with this one.

The fixtures were written by the versions themselves (tests/fixtures/compat/make_fixture.py):
  m8   commit 8a69b1e, Milestones 1-8 (recording format 1, runs recorded)
  m10  commit f932919, Milestones 1-10 (what-if scenarios, a simulated scenario)
Tests work on copies, never on the fixtures."""

import hashlib
import pathlib
import shutil
import tempfile
import time
import unittest

from fastapi.testclient import TestClient

from labsim.app import create_app
from labsim.engine.events import SimEvent, replay
from labsim.playback import PlaybackSession
from labsim.recording import RecordingStore

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "compat"


def wait(client, run_id, timeout=120):
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    info = client.get(f"/api/runs/{run_id}").json()["info"]
    if info["status"] != "running":
      return info
    client.get(f"/api/runs/{run_id}/events", params={"after": 10 ** 9, "wait": 1})
  raise AssertionError("the run did not finish")


def digests(root: pathlib.Path):
  return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (root / "recordings").glob("*.labrec")}


class CompatCase:
  fixture = ""

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.root = pathlib.Path(self.tmp.name) / "data"
    shutil.copytree(FIXTURES / self.fixture, self.root)
    self.before = digests(self.root)

  def tearDown(self):
    self.tmp.cleanup()

  def test_everything_opens_and_keeps_working(self):
    with TestClient(create_app(self.root)) as c:
      # Labs: both templates, one edited and saved by the old version.
      labs = {l["name"]: l for l in c.get("/api/labs").json()}
      self.assertIn("Absorbance assay workcell (edited)", labs)
      for lab in labs.values():
        self.assertEqual(c.get(f"/api/labs/{lab['id']}").status_code, 200)

      # Experiments: every version readable, the latest valid, its schedule still current and
      # equal to what this planner makes of it.
      xs = c.get("/api/experiments").json()
      x = next(e for e in xs if e["version"] > 1)
      base = f"/api/experiments/{x['id']}"
      history = c.get(f"{base}/history").json()
      self.assertEqual([h["version"] for h in history], list(range(1, x["version"] + 1)))
      for h in history:
        self.assertEqual(c.get(base, params={"version": h["version"]}).status_code, 200)
      view = c.get(base).json()
      self.assertTrue(view["validation"]["ok"], view["validation"])
      experiment = view["experiment"]
      self.assertEqual(next(o for o in experiment["operations"] if o["id"] == "p1_read")["description"], "Read plate 1 (edited)")
      self.assertTrue(experiment["results"]["outputs"])
      self.assertEqual(c.get(f"{base}/workflow").status_code, 200)
      schedule = experiment["schedule"]
      replanned = c.post(f"{base}/plans", json={"objectives": [schedule["objective"]]}).json()
      plan = replanned["plans"][0]
      self.assertEqual({e["operation_id"]: (e["start_s"], e["end_s"]) for e in schedule["entries"]},
                       {o["operation_id"]: (o["start_s"], o["end_s"]) for o in plan["operations"]})

      # Runs: loaded from their recordings, with the saved one marked.
      runs = c.get("/api/runs").json()
      self.assertTrue(runs and all(r["status"] == "completed" for r in runs))
      saved = next(r for r in runs if r["saved_version"])
      self.assertGreater(len(c.get(f"/api/runs/{saved['id']}/events").json()), 100)

      # Recordings: listed with their annotations, intact, and playable; every seek through a
      # snapshot written by the old version equals replaying the events from the start.
      recs = c.get("/api/recordings").json()
      self.assertIn("Saved run", [r["name"] for r in recs])
      store = RecordingStore(self.root)
      for r in recs:
        rid = r["recording_id"]
        report = c.post(f"/api/recordings/{rid}/verify").json()
        self.assertTrue(report["ok"], report)
        self.assertEqual(r["injected_failures"], 0)
        self.assertEqual(c.get(f"/api/recordings/{rid}/playback").status_code, 200)
        session = PlaybackSession(store.open(rid))
        events = [e.to_sim() for e in session.events]
        end = session.duration_s
        for t in [0, end / 7, end / 3, end / 2, end * 0.9, end]:
          expected = replay(events, until_t=t)
          self.assertEqual(session.state_at_time(t).model_dump(), expected.model_dump(), f"{rid} t={t}")

      # This version reproduces the old run exactly: same experiment version, same objective.
      old = next(r for r in runs if r["recording_id"] and not r.get("scenario_id") and r["objective"] == "makespan")
      new = c.post(f"{base}/runs", json={"version": old["version"], "objective": old["objective"]}).json()
      info = wait(c, new["id"])
      self.assertEqual(info["result"]["makespan_s"], old["result"]["makespan_s"])
      cmp = c.get("/api/recordings/compare", params={"a": old["recording_id"], "b": info["recording_id"]}).json()
      self.assertIsNone(cmp["first_divergence"], cmp["summary"])
      old_events = [SimEvent.model_validate(e) for e in c.get(f"/api/runs/{old['id']}/events").json()]
      new_events = [SimEvent.model_validate(e) for e in c.get(f"/api/runs/{new['id']}/events").json()]
      strip = lambda evs: [(e.t, e.type, e.data) for e in evs if e.type != "run.started"]
      self.assertEqual(strip(old_events), strip(new_events))

      # New work on top of old data: a new version and a what-if comparison.
      latest = c.get(base).json()["experiment"]["version"]
      changed = c.post(f"{base}/changes", json={"base_version": latest, "changes": [
        {"type": "update_operation", "id": "p2_read", "fields": {"description": "Read plate 2 (new)"}}]})
      self.assertEqual(changed.status_code, 200, changed.text)
      self.assertEqual(c.post(f"{base}/whatif", json={}).status_code, 200)
      self.extra_checks(c, base)

    # Recordings are immutable: the old archives are byte for byte what the old version wrote.
    after = digests(self.root)
    self.assertEqual({k: after[k] for k in self.before}, self.before)

  def extra_checks(self, client, base):
    pass


class TestMilestone8Data(CompatCase, unittest.TestCase):
  fixture = "m8"


class TestMilestone10Data(CompatCase, unittest.TestCase):
  fixture = "m10"

  def extra_checks(self, c, base):
    scenarios = c.get(f"{base}/scenarios").json()
    self.assertEqual(sorted(s["name"] for s in scenarios), ["Another shaker", "FIFO"])
    self.assertTrue(all(s["variation"].get("failures") is None for s in scenarios))
    # The scenario was simulated on the version it was made for.
    run = next(r for r in c.get("/api/runs").json() if r.get("scenario_id"))
    cmp = c.post(f"{base}/whatif", json={"version": run["version"]}).json()
    shaker = next(s for s in cmp["scenarios"] if s["name"] == "Another shaker")
    self.assertEqual(shaker["simulated"]["run_id"], run["id"])
    self.assertEqual(shaker["simulated"]["overruns"][0]["operation_id"], "p1_incubate")
    context = c.get(f"/api/recordings/{run['recording_id']}/context").json()
    self.assertIn("heater_shaker_1", [i["id"] for i in context["layout"]["instruments"]])


if __name__ == "__main__":
  unittest.main()
