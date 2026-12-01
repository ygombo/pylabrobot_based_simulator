import asyncio
import importlib.util
import pathlib
import tempfile
import time
import unittest

from fastapi.testclient import TestClient

from labsim.app import create_app
from labsim.engine import RunStopped, execute, replay
from labsim.engine.process import Pacer, RunManager
from labsim.ir import PROTOCOL_TEMPLATES, apply_changes
from labsim.ir.changes import ApplyContext
from labsim.twin import BUILTIN_DEFINITIONS, TEMPLATES as LAB_TEMPLATES

DEFS = {d.id: d for d in BUILTIN_DEFINITIONS}
EXAMPLES = pathlib.Path(__file__).parent.parent / "examples"


def load_example(name):
  spec = importlib.util.spec_from_file_location(name, EXAMPLES / f"{name}.py")
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def bound(x, lab):
  x = x.model_copy(update={"lab_id": lab.id})
  x, _ = apply_changes(x, [{"type": "auto_assign"}], ApplyContext(layout=lab, definitions=DEFS))
  return x


def run(x, lab, **kw):
  events = []
  result = asyncio.run(execute(x, lab, DEFS, events.append, **kw))
  return result, events


def fluorescence(media_ul=None):
  lab = LAB_TEMPLATES["cell_assay_cell"][1]("lab_c")
  x = bound(PROTOCOL_TEMPLATES["fluorescence_incubation_assay"].instantiate(
    "exp_f", "F", {"excitation_nm": 485, "emission_nm": 528}), lab)
  if media_ul is not None:
    next(r for r in x.resources if r.id == "media").volume_ul_per_well = media_ul
  return x, lab


class TestAgainstTheExample(unittest.TestCase):
  """The engine runs the IR generically; for the absorbance template it must reproduce
  examples/simple_experiment.py exactly: same timeline, same simulated absorbances."""

  def test_same_makespan_and_measurements(self):
    ex = load_example("simple_experiment")
    lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
    for plates in (1, 2, 3, 4):
      with self.subTest(plates=plates):
        cfg = ex.ExperimentConfig(plates=plates)
        log = {}
        direct = asyncio.run(ex.main(cfg, verbose=False, save=False, run_log=log))
        result, events = run(bound(ex.experiment_from_config(cfg), lab), lab, objective="fifo")
        self.assertEqual((result.status, result.ok), ("completed", True))
        self.assertAlmostEqual(result.makespan_s, log["scheduler"].makespan, places=6)
        for e in (e for e in events if e.type == "measurement"):
          values = e.data["values"]
          by_column = [[values[r][c] for r in range(8)] for c in range(len(cfg.dye_volumes_ul))]
          expected = [[round(v, 5) for v in vs] for vs in direct[e.data["labware"]].values()]
          self.assertEqual(by_column, expected)


class TestEvents(unittest.TestCase):
  def setUp(self):
    self.lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
    self.x = bound(PROTOCOL_TEMPLATES["absorbance_standard_curve"].instantiate("exp_a", "A"), self.lab)
    self.result, self.events = run(self.x, self.lab)

  def test_events_fold_to_the_final_state(self):
    self.assertEqual(self.events[0].type, "run.started")
    self.assertEqual(self.events[-1].type, "run.completed")
    self.assertEqual([e.seq for e in self.events], list(range(1, len(self.events) + 1)))
    self.assertTrue(all(a.t <= b.t for a, b in zip(self.events, self.events[1:]) if b.type != "run.completed"))
    state = replay(self.events)
    self.assertEqual(state.status, "completed")
    self.assertTrue(all(o.status == "done" for o in state.operations.values()))
    self.assertEqual(state.labware["assay1"], "liquid_handler")  # back home
    self.assertTrue(all(i.state == "idle" for i in state.instruments.values()))
    self.assertGreater(state.instruments["liquid_handler"].commands, 20)  # STAR firmware
    self.assertEqual(state.measurements, 2)

  def test_moves_have_a_start_and_an_end(self):
    starts = [e for e in self.events if e.type == "labware.moving"]
    ends = [e for e in self.events if e.type == "labware.moved"]
    self.assertEqual([e.data["op"] for e in starts], [e.data["op"] for e in ends])
    for a, b in zip(starts, ends):
      self.assertLess(a.seq, b.seq)
      self.assertLessEqual(a.t, b.t)
      during = replay(self.events, until_t=(a.t + b.t) / 2)
      self.assertEqual(during.moving[a.data["labware"]]["to"], a.data["to"])
      self.assertNotIn(a.data["labware"], replay(self.events, until_t=b.t).moving)

  def test_state_at_any_time(self):
    start = next(e.t for e in self.events if e.type == "operation.completed" and e.data["op"] == "p1_load_incubation")
    mid = replay(self.events, until_t=start + 60)
    self.assertEqual(mid.labware["assay1"], "heater_shaker")
    self.assertEqual(mid.operations["p1_incubate"].status, "running")
    self.assertEqual(mid.instruments["heater_shaker"].state, "busy")

  def test_results_carry_measured_durations_and_outputs(self):
    self.assertEqual(set(self.result.durations), {o.id for o in self.x.operations})
    self.assertIn("measurement", self.result.outputs["p1_read"])
    self.assertNotEqual(self.result.makespan_s, self.result.planned_makespan_s)  # estimates vs simulation


class TestVirtualInstrumentsAndFailures(unittest.TestCase):
  def test_long_assay_with_virtual_incubator_and_arm(self):
    x, lab = fluorescence()
    t0 = time.monotonic()
    result, events = run(x, lab)
    self.assertLess(time.monotonic() - t0, 30)  # 24 h of simulated time
    self.assertTrue(result.ok)
    self.assertGreater(result.makespan_s, 24 * 3600)
    moves = [e.data for e in events if e.type == "labware.moved"]
    self.assertEqual({m["how"] for m in moves}, {"virtual"})  # the robot arm is not simulated physically
    self.assertIn("background only", " ".join(result.warnings))

  def test_a_failure_stops_only_what_depends_on_it(self):
    x, lab = fluorescence(media_ul=20000)  # enough for one plate
    result, events = run(x, lab)
    self.assertFalse(result.ok)
    self.assertEqual(list(result.failures), ["p2_add_media"])
    self.assertTrue(all(o.startswith("p2_") for o in result.skipped))
    self.assertEqual(len([o for o in result.outputs if o.startswith("p1_")]), 7)
    state = replay(events)
    self.assertEqual(state.operations["p2_add_media"].status, "failed")
    self.assertEqual(state.operations["p2_read"].status, "skipped")


class FakeConn:
  def __init__(self, messages=()):
    self.messages = list(messages)

  def poll(self, timeout):
    if self.messages:
      return True
    time.sleep(timeout)
    return False

  def recv(self):
    return self.messages.pop(0)


class TestPacing(unittest.TestCase):
  def setUp(self):
    self.log = []
    self.emit = lambda type, data=None, t=None: self.log.append(type)

  def test_speed(self):
    t0 = time.monotonic()
    Pacer(FakeConn(), self.emit, 100.0)(0, 20)  # 20 simulated seconds at 100x
    self.assertAlmostEqual(time.monotonic() - t0, 0.2, delta=0.1)

  def test_step_and_stop(self):
    p = Pacer(FakeConn([{"cmd": "step"}]), self.emit, None)
    p(0, 5)
    self.assertTrue(p.paused)
    self.assertEqual(self.log, ["run.paused"])
    with self.assertRaises(RunStopped):
      Pacer(FakeConn([{"cmd": "stop"}]), self.emit, None)(0, 1)

  def test_stop_ends_the_run(self):
    lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
    x = bound(PROTOCOL_TEMPLATES["absorbance_standard_curve"].instantiate("exp_a", "A"), lab)
    steps = []

    def make_pacer(emit):
      def pacer(now, nxt):
        steps.append(nxt)
        if len(steps) > 10:
          raise RunStopped()
      return pacer

    result, events = run(x, lab, make_pacer=make_pacer)
    self.assertEqual(result.status, "stopped")
    self.assertEqual(events[-1].type, "run.stopped")


class TestProcesses(unittest.TestCase):
  def test_run_in_a_child_process_and_reload(self):
    with tempfile.TemporaryDirectory() as tmp:
      lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
      x = bound(PROTOCOL_TEMPLATES["absorbance_standard_curve"].instantiate("exp_a", "A"), lab)
      manager = RunManager(pathlib.Path(tmp))
      r = manager.start(x.model_dump(mode="json"), lab.model_dump(mode="json"),
                        [d.model_dump(mode="json") for d in DEFS.values()], "fifo", None, 0, None)
      deadline = time.monotonic() + 60
      while not r.finished and time.monotonic() < deadline:
        r.wait(len(r.events), 1.0)
      self.assertEqual(r.info.status, "completed")
      self.assertEqual(r.state.makespan_s, 1336.0)
      reloaded = RunManager(pathlib.Path(tmp)).get(r.info.id)
      self.assertEqual(len(reloaded.events), len(r.events))
      self.assertEqual(reloaded.state.status, "completed")


class TestApi(unittest.TestCase):
  def test_run_save_and_controls(self):
    with tempfile.TemporaryDirectory() as tmp, TestClient(create_app(pathlib.Path(tmp))) as client:
      xid = next(e["id"] for e in client.get("/api/experiments").json() if e["template"].startswith("absorbance"))
      run_info = client.post(f"/api/experiments/{xid}/runs", json={"objective": "fifo"}).json()
      rid = run_info["id"]
      seen, deadline = 0, time.monotonic() + 60
      while time.monotonic() < deadline:
        items = client.get(f"/api/runs/{rid}/events", params={"after": seen, "wait": 2}).json()
        seen = items[-1]["seq"] if items else seen
        if client.get(f"/api/runs/{rid}").json()["info"]["status"] != "running":
          break
      self.assertEqual(client.get(f"/api/runs/{rid}").json()["state"]["makespan_s"], 1336.0)
      self.assertEqual(client.post(f"/api/runs/{rid}/control", json={"cmd": "pause"}).status_code, 409)
      saved = client.post(f"/api/runs/{rid}/save", json={}).json()
      x = saved["experiment"]
      self.assertEqual((x["version"], x["status"], x["results"]["recording_id"]), (2, "simulated", rid))
      self.assertEqual({o["kind"] for o in x["results"]["outputs"]}, {"simulated"})
      self.assertIn("simulated_results", [i["code"] for i in saved["validation"]["issues"]])
      self.assertEqual(client.post(f"/api/runs/{rid}/save", json={}).status_code, 409)  # experiment moved on
      self.assertEqual(client.get("/api/history-check").status_code, 404)
      history = client.get(f"/api/experiments/{xid}/history").json()
      self.assertEqual(history[-1]["source"], "simulation")
      self.assertEqual(client.post(f"/api/experiments/{xid}/runs", json={"objective": "fastest"}).status_code, 422)


if __name__ == "__main__":
  unittest.main()
