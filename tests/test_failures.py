"""Failure simulation (labsim.failures): failure plans, injection by the engine, recovery,
recording and playback of failing runs, the API, what-if scenarios with failures, and the CLI."""

import asyncio
import contextlib
import io
import json
import pathlib
import tempfile
import unittest

from fastapi.testclient import TestClient
from pydantic import ValidationError

from labsim.app import create_app
from labsim.engine import execute, replay
from labsim.failures import FailurePlan, check_plan, describe_plan, downtimes
from labsim.ir import PROTOCOL_TEMPLATES, apply_changes
from labsim.ir.changes import ApplyContext, ChangeRejected
from labsim.twin import BUILTIN_DEFINITIONS, TEMPLATES as LAB_TEMPLATES
from labsim.whatif import Variation, compare_scenarios, derive, suggest
from labsim.whatif.scenario import Scenario

DEFS = {d.id: d for d in BUILTIN_DEFINITIONS}
FAILURE_EVENTS = {"instrument.failed", "instrument.recovered", "operation.attempt_failed", "operation.delayed",
                  "resource.shortage", "resource.exhausted", "resource.replenished", "recovery"}


def bound(x, lab):
  x = x.model_copy(update={"lab_id": lab.id})
  x, _ = apply_changes(x, [{"type": "auto_assign"}], ApplyContext(layout=lab, definitions=DEFS))
  return x


def absorbance():
  lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
  return bound(PROTOCOL_TEMPLATES["absorbance_standard_curve"].instantiate("exp_a", "A", {"plates": 2}), lab), lab


def cell_assay():
  lab = LAB_TEMPLATES["cell_assay_cell"][1]("lab_c")
  x = bound(PROTOCOL_TEMPLATES["fluorescence_incubation_assay"].instantiate(
    "exp_f", "F", {"excitation_nm": 485, "emission_nm": 528}), lab)
  return x, lab


def run(x, lab, plan=None, seed=0):
  events = []
  failures = FailurePlan.model_validate(plan) if isinstance(plan, dict) else plan
  result = asyncio.run(execute(x, lab, DEFS, events.append, seed=seed, failures=failures))
  return result, events


def strip(events):
  return [(e.t, e.type, e.source, e.data) for e in events]


def readings(events):
  return [(e.data["labware"], e.data["values"]) for e in events if e.type == "measurement"]


def of(events, kind):
  return [e.data for e in events if e.type == kind]


class TestPlans(unittest.TestCase):
  def test_models_and_checks(self):
    x, lab = absorbance()
    plan = FailurePlan.model_validate({"failures": [
      {"kind": "instrument", "instance": "nope", "at_s": 1},
      {"kind": "operation", "operation": "p1_read"}, {"kind": "operation", "operation": "p1_read", "attempts": 2},
      {"kind": "shortage", "resource": "assay1", "available": 1},
      {"kind": "shortage", "resource": "tips", "available": 2.5},
      {"kind": "delay", "operation": "nope", "start_s": 5},
    ], "random": {"operation_types": ["levitate"]}})
    problems = " | ".join(check_plan(plan, x, lab))
    for expected in ("'nope' is not an instrument", "two operation failures for 'p1_read'", "only liquids and tip racks",
                     "whole number of tips", "'nope' is not an operation", "unknown operation types"):
      self.assertIn(expected, problems)
    good = FailurePlan.model_validate({"failures": [{"kind": "instrument", "instance": "heater_shaker", "at_s": 700, "duration_s": 600},
                                                    {"kind": "shortage", "resource": "dye", "available": 60}]})
    self.assertEqual(check_plan(good, x, lab), [])
    self.assertIn("Heater-shaker down at 11:40 for 10:00", describe_plan(good, {"heater_shaker": "Heater-shaker"})[0])
    with self.assertRaises(ValidationError):
      FailurePlan.model_validate({"failures": [{"kind": "delay", "operation": "p1_read"}]})  # neither late nor longer
    with self.assertRaises(ValidationError):
      FailurePlan.model_validate({"failures": [{"kind": "meteor", "operation": "p1_read"}]})
    self.assertFalse(FailurePlan(recovery={"retries": 2}).injects())
    self.assertTrue(FailurePlan(random={"delay_rate": 0.1}).injects())

  def test_overlapping_downtimes_merge(self):
    plan = FailurePlan.model_validate({"failures": [
      {"kind": "instrument", "instance": "a", "at_s": 10, "duration_s": 100, "reason": "x"},
      {"kind": "instrument", "instance": "a", "at_s": 50, "duration_s": 100, "reason": "y"},
      {"kind": "instrument", "instance": "a", "at_s": 500, "duration_s": 10},
      {"kind": "instrument", "instance": "b", "at_s": 20}]})
    spans = [(d.instance, d.start_s, d.end_s) for d in downtimes(plan)]
    self.assertEqual(spans, [("a", 10, 150), ("b", 20, None), ("a", 500, 510)])


class TestInjection(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    cls.x, cls.lab = absorbance()
    cls.clean, cls.clean_events = run(cls.x, cls.lab)

  def test_without_failures_nothing_changes(self):
    """No plan, an empty plan and a recovery policy alone give the same run, event for event."""
    self.assertTrue(self.clean.ok)
    self.assertFalse({e.type for e in self.clean_events} & FAILURE_EVENTS)
    for plan in (FailurePlan(), FailurePlan(recovery={"retries": 2, "switch_instrument": True, "replenish_after_s": 60})):
      _, events = run(self.x, self.lab, plan)
      self.assertEqual(strip(events), strip(self.clean_events))

  def test_instrument_down_without_recovery(self):
    result, events = run(self.x, self.lab, {"failures": [{"kind": "instrument", "instance": "heater_shaker", "at_s": 700, "duration_s": 600}]})
    self.assertFalse(result.ok)
    self.assertEqual(list(result.failures), ["p1_incubate"])
    self.assertIn("Interrupted: Heater-shaker went down", result.failures["p1_incubate"])
    # Plate 2 cannot use the shaker while plate 1 is stuck on it: skipped once the repair shows it.
    self.assertIn("blocked", result.skipped["p2_incubate"])
    self.assertEqual(result.makespan_s, 1300.0)  # the run ended waiting for the repair
    times = [e.t for e in events]
    self.assertEqual(times, sorted(times))
    self.assertEqual(result.downtime, [{"instance": "heater_shaker", "start_s": 700.0, "end_s": 1300.0, "reason": "instrument fault"}])
    mid = replay([e for e in events if e.t <= 1000])
    self.assertEqual(mid.instruments["heater_shaker"].state, "down")
    self.assertEqual(replay(events).instruments["heater_shaker"].state, "idle")

  def test_instrument_down_with_retry_reaches_the_same_results(self):
    result, events = run(self.x, self.lab, {"failures": [{"kind": "instrument", "instance": "heater_shaker", "at_s": 700, "duration_s": 600}],
                                            "recovery": {"retries": 1, "retry_delay_s": 30}})
    self.assertTrue(result.ok)
    self.assertEqual(result.attempts, {"p1_incubate": 2})
    self.assertEqual(readings(events), readings(self.clean_events))
    self.assertEqual([r["action"] for r in result.recoveries if r["op"] == "p1_incubate"], ["retry", "wait"])
    # The shaker lost its heat while down, so the retried incubation heats up again first.
    self.assertGreater(result.durations["p1_incubate"], self.clean.durations["p1_incubate"] + 60)
    self.assertGreater(result.makespan_s, 1300 + 300)
    state = replay(events)
    self.assertEqual(state.operations["p1_incubate"].attempt, 2)
    self.assertEqual(state.recoveries, len(result.recoveries))

  def test_operation_failure_and_retry(self):
    result, events = run(self.x, self.lab, {"failures": [{"kind": "operation", "operation": "p1_read"}],
                                            "recovery": {"retries": 1, "retry_delay_s": 20}})
    self.assertTrue(result.ok)
    failed = of(events, "operation.attempt_failed")
    self.assertEqual([(f["op"], f["attempt"]) for f in failed], [("p1_read", 1)])
    self.assertEqual(readings(events), readings(self.clean_events))
    started = [e for e in events if e.type == "operation.started" and e.data["op"] == "p1_read"]
    self.assertEqual(started[1].t - started[0].t, 20)
    self.assertEqual(started[1].data["attempt"], 2)
    # Without retries the same failure is final: what depends on it is skipped, and plate 1 never
    # leaves the reader, so plate 2 cannot be read either.
    result, _ = run(self.x, self.lab, {"failures": [{"kind": "operation", "operation": "p1_read", "error": "lid stuck"}]})
    self.assertEqual(result.failures, {"p1_read": "SimulatedFailure: lid stuck"})
    self.assertIn("depends on p1_read", result.skipped["p1_return"])
    self.assertIn("blocked", result.skipped["p2_read"])

  def test_failure_part_way_through_an_attempt(self):
    result, events = run(self.x, self.lab, {"failures": [{"kind": "operation", "operation": "p1_incubate", "after_s": 100}],
                                            "recovery": {"retries": 1, "retry_delay_s": 0}})
    self.assertTrue(result.ok)
    start = next(e.t for e in events if e.type == "operation.started" and e.data["op"] == "p1_incubate")
    failed = next(e for e in events if e.type == "operation.attempt_failed")
    self.assertEqual(failed.t - start, 100)

  def test_interrupted_transfer_retries_with_spare_tips_and_a_replenishment(self):
    result, events = run(self.x, self.lab, {"failures": [{"kind": "instrument", "instance": "liquid_handler", "at_s": 60, "duration_s": 120}],
                                            "recovery": {"retries": 2, "retry_delay_s": 10, "replenish_after_s": 300}})
    self.assertTrue(result.ok, result.failures)
    actions = [r["action"] for r in result.recoveries]
    self.assertIn("replenish", actions)  # the interrupted attempt had already drawn buffer
    self.assertEqual(of(events, "resource.replenished")[0]["resource"], "buffer")
    self.assertFalse([e for e in events if e.type == "operation.attempt_failed" and "NoTip" in e.data["error"]])

  def test_tip_shortage_and_replenishment(self):
    plan = {"failures": [{"kind": "shortage", "resource": "tips", "available": 16}]}
    result, events = run(self.x, self.lab, plan)
    self.assertFalse(result.ok)
    self.assertEqual(of(events, "resource.shortage")[0]["normal"], 96)
    self.assertEqual(of(events, "resource.exhausted")[0]["resource"], "tips")
    result, events = run(self.x, self.lab, {**plan, "recovery": {"replenish_after_s": 300}})
    self.assertTrue(result.ok)
    self.assertEqual([r["action"] for r in result.recoveries], ["replenish"])
    self.assertEqual(readings(events), readings(self.clean_events))

  def test_liquid_shortage_without_recovery_is_not_retried(self):
    result, events = run(self.x, self.lab, {"failures": [{"kind": "shortage", "resource": "dye", "available": 60}],
                                            "recovery": {"retries": 3}})
    self.assertEqual(set(result.failures), {"p1_add_dye", "p2_add_dye"})
    self.assertEqual(result.attempts, {})  # retrying cannot bring liquid back
    self.assertEqual({d["resource"] for d in of(events, "resource.exhausted")}, {"dye"})

  def test_delays(self):
    result, events = run(self.x, self.lab, {"failures": [{"kind": "delay", "operation": "p1_read", "start_s": 100, "extra_s": 60}]})
    self.assertTrue(result.ok)
    delayed = of(events, "operation.delayed")
    self.assertEqual([d["phase"] for d in delayed], ["start", "run"])
    self.assertAlmostEqual(result.durations["p1_read"], self.clean.durations["p1_read"] + 60, places=3)
    start = next(e.t for e in events if e.type == "operation.started" and e.data["op"] == "p1_read")
    clean_start = next(e.t for e in self.clean_events if e.type == "operation.started" and e.data["op"] == "p1_read")
    self.assertGreaterEqual(start, clean_start + 100)

  def test_abort(self):
    result, events = run(self.x, self.lab, {"failures": [{"kind": "operation", "operation": "p1_add_dye", "attempts": 5}],
                                            "recovery": {"retries": 1, "on_failure": "abort"}})
    self.assertEqual(result.attempts, {"p1_add_dye": 2})
    self.assertEqual(result.recoveries[-1]["action"], "abort")
    self.assertTrue(any("aborted" in reason for reason in result.skipped.values()))
    self.assertNotIn("p2_read", result.outputs)

  def test_random_failures_repeat_under_a_seed(self):
    plan = {"random": {"operation_failure_rate": 0.25, "delay_rate": 0.25}, "recovery": {"retries": 3}}
    a = run(self.x, self.lab, plan, seed=1)
    b = run(self.x, self.lab, plan, seed=1)
    self.assertEqual(strip(a[1]), strip(b[1]))
    self.assertTrue(a[0].attempts or of(a[1], "operation.delayed"))
    c = run(self.x, self.lab, plan, seed=2)
    self.assertNotEqual(strip(a[1]), strip(c[1]))


class TestSwitching(unittest.TestCase):
  def test_switch_to_another_incubator_or_fail(self):
    x, lab = cell_assay()
    clean, _ = run(x, lab)
    plan = {"failures": [{"kind": "instrument", "instance": "incubator_1", "at_s": 10}]}
    result, events = run(x, lab, {**plan, "recovery": {"switch_instrument": True}})
    self.assertTrue(result.ok)
    self.assertEqual(result.makespan_s, clean.makespan_s)
    switches = [r for r in result.recoveries if r["action"] == "switch"]
    self.assertEqual({(s["from"], s["to"]) for s in switches}, {("incubator_1", "incubator_2")})
    self.assertEqual(result.outputs["p1_incubate"]["instruments"], ["incubator_2"])
    self.assertEqual(replay(events).labware, replay(run(x, lab)[1]).labware)  # every plate back home
    result, _ = run(x, lab, plan)
    self.assertIn("Unavailable", result.failures["p1_load_incubator"])
    self.assertFalse(result.ok)

  def test_a_plate_on_a_failed_instrument_cannot_switch(self):
    x, lab = cell_assay()
    result, _ = run(x, lab, {"failures": [{"kind": "instrument", "instance": "incubator_1", "at_s": 800}],  # plate 1 inside, plate 2 being loaded
                             "recovery": {"switch_instrument": True, "retries": 1, "replenish_after_s": 0}})
    self.assertIn("p1_incubate", result.failures)  # plate 1 is inside the dead incubator
    self.assertNotIn("p2_read", result.failures)
    self.assertIn("p2_read", result.outputs)


def wait_for(client, run_id, timeout=120):
  import time
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    info = client.get(f"/api/runs/{run_id}").json()["info"]
    if info["status"] != "running":
      return info
    client.get(f"/api/runs/{run_id}/events", params={"after": 10 ** 9, "wait": 1})
  raise AssertionError("the run did not finish")


DOWN = {"failures": [{"kind": "instrument", "instance": "heater_shaker", "at_s": 700, "duration_s": 600, "reason": "lost power"}],
        "recovery": {"retries": 1, "retry_delay_s": 30}}


class TestApiAndPlayback(unittest.TestCase):
  def test_runs_recordings_playback_and_whatif(self):
    with tempfile.TemporaryDirectory() as tmp, TestClient(create_app(pathlib.Path(tmp))) as client:
      xid = next(e["id"] for e in client.get("/api/experiments").json() if e["template"].startswith("absorbance"))
      base = f"/api/experiments/{xid}"
      bad = client.post(f"{base}/runs", json={"failures": {"failures": [{"kind": "instrument", "instance": "nope", "at_s": 1}]}})
      self.assertEqual(bad.status_code, 422)
      self.assertIn("does not fit", bad.json()["detail"])

      run = client.post(f"{base}/runs", json={"failures": DOWN}).json()
      self.assertEqual(run["injected"], ["Heater-shaker down at 11:40 for 10:00 (lost power)"])
      self.assertEqual(run["recovery"], ["retry 1x after 0:30"])
      info = wait_for(client, run["id"])
      self.assertTrue(info["result"]["ok"])
      self.assertEqual(info["result"]["attempts"], {"p1_incubate": 2})
      self.assertEqual(client.post(f"/api/runs/{run['id']}/save", json={}).status_code, 409)

      # The recording carries the plan; playback rebuilds the failing run exactly.
      rid = info["recording_id"]
      rec = client.get(f"/api/recordings/{rid}").json()
      self.assertEqual(rec["config"]["failures"]["failures"][0]["instance"], "heater_shaker")
      self.assertEqual(rec["summary"]["injected_failures"], 1)
      self.assertEqual([r["recording_id"] for r in client.get("/api/recordings", params={"q": "failures"}).json()], [rid])
      opened = client.get(f"/api/recordings/{rid}/playback").json()
      tl = opened["timeline"]
      self.assertEqual([(d["instance"], d["start_s"], d["end_s"], d["repaired"]) for d in tl["downtime"]],
                       [("heater_shaker", 700.0, 1300.0, True)])
      op = next(o for o in tl["operations"] if o["id"] == "p1_incubate")
      self.assertEqual(len(op["attempts"]), 1)
      self.assertIn("Interrupted", op["attempts"][0]["error"])
      self.assertEqual(op["status"], "done")
      lane = next(l for l in tl["lanes"] if l["instance"] == "heater_shaker")
      self.assertIn("retried", [i["status"] for i in lane["intervals"]])
      self.assertTrue({"instrument.failed", "instrument.recovered", "operation.attempt_failed", "recovery"}
                      <= {m["type"] for m in tl["markers"]})
      self.assertEqual(tl["injected"], run["injected"])
      during = client.get(f"/api/recordings/{rid}/playback/state", params={"t": 1000}).json()
      self.assertEqual(during["state"]["instruments"]["heater_shaker"]["state"], "down")
      events = client.get(f"/api/runs/{run['id']}/events").json()
      final = client.get(f"/api/recordings/{rid}/playback/state", params={"t": info["result"]["makespan_s"]}).json()["state"]
      from labsim.engine.events import SimEvent
      live = replay([SimEvent.model_validate(e) for e in events]).model_dump(mode="json")
      self.assertEqual(final["operations"], live["operations"])
      self.assertEqual(final["instruments"], live["instruments"])

      # What-if: a scenario with failures is planned without them, simulated with them.
      created = client.post(f"{base}/scenarios", json={"name": "Shaker fails", "variation": {"failures": DOWN}})
      self.assertEqual(created.status_code, 201)
      sid = created.json()["id"]
      self.assertEqual(client.post(f"{base}/scenarios", json={"name": "x", "variation": {"failures": {"failures": [
        {"kind": "operation", "operation": "nope"}]}}}).status_code, 422)
      comparison = client.post(f"{base}/whatif", json={}).json()
      scenario = comparison["scenarios"][0]
      self.assertEqual(scenario["makespan_s"], comparison["baseline"]["makespan_s"])
      self.assertIn("failure: Heater-shaker down at 11:40 for 10:00 (lost power)", scenario["failures"])
      self.assertIsNone(comparison["recommended"])
      self.assertIsNone(comparison["baseline"]["simulated"])  # the run with failures is not the baseline's
      sim_run = client.post(f"{base}/scenarios/{sid}/runs", json={}).json()
      self.assertEqual(len(sim_run["injected"]), 1)
      wait_for(client, sim_run["id"])
      clean_run = client.post(f"{base}/runs", json={}).json()
      wait_for(client, clean_run["id"])
      comparison = client.post(f"{base}/whatif", json={}).json()
      sim = comparison["scenarios"][0]["simulated"]
      self.assertEqual(sim["run_id"], sim_run["id"])
      self.assertEqual(comparison["baseline"]["simulated"]["run_id"], clean_run["id"])
      self.assertGreater(sim["vs_baseline_s"], 600)
      self.assertEqual((sim["failed"], sim["retried"], sim["downtime_s"]), (0, 1, 600.0))
      self.assertEqual(sim["recoveries"]["retry"], 1)

      # Comparing the clean run and the failing one.
      a = client.get(f"/api/runs/{clean_run['id']}").json()["info"]["recording_id"]
      b = client.get(f"/api/runs/{sim_run['id']}").json()["info"]["recording_id"]
      cmp = client.get("/api/recordings/compare", params={"a": a, "b": b}).json()
      self.assertEqual(cmp["b"]["retried"], 1)
      self.assertEqual(cmp["b"]["downtime_s"], 600.0)
      self.assertIn("B had 1 injected failure", cmp["summary"])
      shaker = next(l for l in cmp["b"]["gantt"]["lanes"] if l["instance"] == "heater_shaker")
      self.assertEqual(shaker["down"][0]["start_s"], 700.0)

      # Suggestions include risks for the bottleneck.
      risks = [s for s in client.post(f"{base}/whatif/suggest", json={}).json()["suggestions"] if s["kind"] == "risk"]
      self.assertEqual(len(risks), 2)
      self.assertTrue(all(not s["helps"] for s in risks))
      self.assertTrue(risks[1]["scenario"]["variation"]["failures"]["recovery"]["switch_instrument"])


class TestWhatIfModels(unittest.TestCase):
  def test_scenario_failures_are_checked_against_the_scenario_lab(self):
    x, lab = absorbance()
    added = Variation.model_validate({"add_instruments": [{"copy_of": "heater_shaker"}], "failures": {
      "failures": [{"kind": "instrument", "instance": "heater_shaker_1", "at_s": 10}]}})
    d = derive(x, lab, DEFS, added)
    self.assertEqual(d.failures.failures[0].instance, "heater_shaker_1")
    with self.assertRaises(ChangeRejected):
      derive(x, lab, DEFS, Variation.model_validate({"failures": {"failures": [{"kind": "instrument", "instance": "heater_shaker_1", "at_s": 10}]}}))
    s = Scenario(id="s1", experiment_id=x.id, name="fails", variation=Variation.model_validate({"failures": DOWN}))
    cmp = compare_scenarios(x, lab, DEFS, [s])
    self.assertTrue(cmp.scenarios[0].failures)
    self.assertIn("failures happen only when the scenario is simulated", " ".join(cmp.scenarios[0].notes))
    risks = [sg for sg in suggest(x, lab, DEFS).suggestions if sg.kind == "risk"]
    down = risks[0].scenario.variation.failures.failures[0]
    self.assertEqual(down.instance, "heater_shaker")
    lane = next(l for l in cmp.baseline.plan.lanes if l.instance == "heater_shaker")
    longest = max(lane.busy, key=lambda i: i.end_s - i.start_s)  # halfway into it: the costliest moment
    self.assertAlmostEqual(down.at_s, (longest.start_s + longest.end_s) / 2, places=0)


class TestCli(unittest.TestCase):
  def test_example_check_run(self):
    from labsim.failures.__main__ import main
    with tempfile.TemporaryDirectory() as tmp:
      create_app(pathlib.Path(tmp))
      from labsim.ir import ExperimentStore
      xid = next(s.id for s in ExperimentStore(pathlib.Path(tmp)).list() if "bsorbance" in s.name)
      out = io.StringIO()
      with contextlib.redirect_stdout(out):
        self.assertEqual(main(["example"]), 0)
      plan_path = pathlib.Path(tmp) / "plan.json"
      plan_path.write_text(out.getvalue())
      self.assertEqual(len(FailurePlan.model_validate_json(out.getvalue()).failures), 3)
      out = io.StringIO()
      with contextlib.redirect_stdout(out):
        self.assertEqual(main(["--data-dir", tmp, "check", xid, str(plan_path)]), 0)
        self.assertEqual(main(["--data-dir", tmp, "run", xid, str(plan_path)]), 0)
      text = out.getvalue()
      self.assertIn("the plan fits", text)
      self.assertIn("with failures", text)
      self.assertIn("instrument.failed", text)
      bad = pathlib.Path(tmp) / "bad.json"
      bad.write_text(json.dumps({"failures": [{"kind": "operation", "operation": "nope"}]}))
      with contextlib.redirect_stdout(io.StringIO()):
        self.assertEqual(main(["--data-dir", tmp, "check", xid, str(bad)]), 1)
      out = io.StringIO()
      with contextlib.redirect_stdout(out):
        self.assertEqual(main(["--data-dir", tmp, "run", xid, str(plan_path), "--json"]), 0)
      self.assertIn("cost_s", json.loads(out.getvalue()))


if __name__ == "__main__":
  unittest.main()
