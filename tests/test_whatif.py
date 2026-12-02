"""What-if analysis (labsim.whatif): scenarios on copies, bottlenecks, generated scenarios,
comparisons, recorded scenario simulations, and recording comparison."""

import asyncio
import contextlib
import io
import json
import pathlib
import tempfile
import time
import unittest

from fastapi.testclient import TestClient

from labsim.app import create_app
from labsim.engine import execute
from labsim.ir import PROTOCOL_TEMPLATES, ChangeRejected, Experiment, InstrumentRole, Operation, Protocol, apply_changes
from labsim.ir.changes import ApplyContext
from labsim.planning import plan
from labsim.twin import BUILTIN_DEFINITIONS, TEMPLATES as LAB_TEMPLATES
from labsim.twin.validation import validate_layout
from labsim.whatif import (
  AddedInstrument,
  Scenario,
  ScenarioStore,
  Variation,
  compare_scenarios,
  derive,
  evaluate,
  suggest,
)

DEFS = {d.id: d for d in BUILTIN_DEFINITIONS}


def bound(x, lab):
  x = x.model_copy(update={"lab_id": lab.id})
  x, _ = apply_changes(x, [{"type": "auto_assign"}], ApplyContext(layout=lab, definitions=DEFS))
  return x


def absorbance(plates=2, **values):
  lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
  x = bound(PROTOCOL_TEMPLATES["absorbance_standard_curve"].instantiate("exp_a", "A", {"plates": plates, **values}), lab)
  return x, lab


def cell_assay(**values):
  lab = LAB_TEMPLATES["cell_assay_cell"][1]("lab_c")
  x = bound(PROTOCOL_TEMPLATES["fluorescence_incubation_assay"].instantiate("exp_f", "F", values), lab)
  return x, lab


def dump(model):
  return json.loads(model.model_dump_json())


ANOTHER_SHAKER = Variation(add_instruments=[AddedInstrument(copy_of="heater_shaker")])


class TestScenarios(unittest.TestCase):
  def test_the_base_is_never_modified(self):
    x, lab = absorbance()
    before = (dump(x), dump(lab))
    variations = [
      ANOTHER_SHAKER,
      Variation(parameters={"plates": 4}, objective="fifo", duration_factors={"reader": 0.5}),
      Variation(remove_instruments=["plate_reader"]),
      Variation(assignments={"incubation": None}, durations={"p1_read": 99}),
    ]
    for v in variations:
      with self.subTest(v=v):
        d = derive(x, lab, DEFS, v)
        evaluate(d, DEFS)
        self.assertEqual((dump(x), dump(lab)), before)

  def test_added_instrument_is_a_placed_copy_on_the_same_bench(self):
    x, lab = absorbance()
    d = derive(x, lab, DEFS, Variation(add_instruments=[AddedInstrument(copy_of="heater_shaker"),
                                                       AddedInstrument(copy_of="heater_shaker", name="HS B")]))
    self.assertEqual(len(d.added), 2)
    self.assertEqual(len(set(i.id for i in d.layout.instruments)), len(lab.instruments) + 2)
    copies = [d.layout.instrument(i) for i in d.added]
    self.assertEqual({c.definition_id for c in copies}, {"heater_shaker"})
    self.assertEqual(copies[1].name, "HS B")
    report = validate_layout(d.layout, DEFS)
    self.assertTrue(report.ok, report.issues)
    self.assertIn(copies[0].id, report.supports.get("bench_1", []))  # stands on the bench, not in the air
    self.assertEqual(d.allocation, "pool")  # an added instrument only helps if plates may use it
    self.assertEqual(derive(x, lab, DEFS, ANOTHER_SHAKER.model_copy(update={"allocation": "assigned"})).allocation, "assigned")

  def test_out_of_service_instruments(self):
    x, lab = cell_assay()
    d = derive(x, lab, DEFS, Variation(remove_instruments=["incubator_1"]))
    role = next(r for r in d.experiment.instruments if r.id == "incubator")
    self.assertEqual(role.assigned_instance, "incubator_2")  # the next capable one
    self.assertTrue(evaluate(d, DEFS).feasible)
    d = derive(x, lab, DEFS, Variation(remove_instruments=["plate_reader"]))
    self.assertIn("no_instrument", [i.code for i in d.issues])
    self.assertFalse(evaluate(d, DEFS).feasible)

  def test_parameters_and_durations(self):
    x, lab = absorbance(2)
    d = derive(x, lab, DEFS, Variation(parameters={"plates": 3}))
    self.assertEqual(len({o.group for o in d.experiment.operations if o.group and o.group != "SYS"}), 3)
    d = derive(x, lab, DEFS, Variation(duration_factors={"reader": 2.0}, durations={"p1_read": 10}))
    reads = {o.id: o.estimated_duration_s for o in d.experiment.operations if o.instrument == "reader"}
    base = {o.id: o.estimated_duration_s for o in x.operations if o.instrument == "reader"}
    self.assertEqual(reads["p1_read"], 10)
    self.assertEqual(reads["p2_read"], base["p2_read"] * 2)

  def test_invalid_variations_are_rejected(self):
    x, lab = absorbance()
    for v in (Variation(add_instruments=[AddedInstrument(copy_of="nope")]), Variation(remove_instruments=["nope"]),
              Variation(assignments={"nope": None}), Variation(durations={"nope": 1}),
              Variation(duration_factors={"reader": 100}), Variation(parameters={"nope": 1}),
              Variation(objective="fastest")):
      with self.subTest(v=v), self.assertRaises(ChangeRejected):
        derive(x, lab, DEFS, v)
    with self.assertRaises(ChangeRejected):  # no lab to add to
      derive(x.model_copy(update={"lab_id": None}), None, DEFS, ANOTHER_SHAKER)
    with self.assertRaises(Exception):
      Variation.model_validate({"surprise": 1})

  def test_evaluation_is_deterministic(self):
    x, lab = absorbance(3)
    a = evaluate(derive(x, lab, DEFS, ANOTHER_SHAKER), DEFS)
    b = evaluate(derive(x, lab, DEFS, ANOTHER_SHAKER), DEFS)
    self.assertEqual(dump(a), dump(b))


class TestBottlenecks(unittest.TestCase):
  def test_wait_attribution_is_complete(self):
    for x, lab in (absorbance(3), cell_assay(plates=4, incubation_h=0.1)):
      p = plan(x, lab, DEFS)
      for o in p.operations:
        self.assertAlmostEqual(sum(o.waited_for.values()), o.waited_s, places=4, msg=o.operation_id)

  def test_heater_shaker_limits_the_absorbance_assay(self):
    x, lab = absorbance(2)
    r = evaluate(derive(x, lab, DEFS, Variation()), DEFS)
    b = r.bottleneck
    self.assertEqual((b.limited_by, b.instance), ("instrument", "heater_shaker"))
    # The critical chain tiles the plan: from 0 to the end, each step starting when the last ends.
    self.assertEqual(b.chain[0].start_s, 0.0)
    self.assertAlmostEqual(b.chain[-1].end_s, r.makespan_s)
    for prev, step in zip(b.chain, b.chain[1:]):
      self.assertAlmostEqual(step.start_s, prev.end_s, places=3)
    self.assertIn("heater_shaker", {s.waited_for for s in b.chain})
    lanes = {lane.instance: lane for lane in r.lanes}
    self.assertGreater(lanes["heater_shaker"].wait_caused_s, lanes["liquid_handler"].wait_caused_s)

  def test_dependency_limited_plans_say_so(self):
    x = Experiment(id="exp_m", name="m", protocol=Protocol(name="manual"),
                   instruments=[InstrumentRole(id="a", name="A"), InstrumentRole(id="b", name="B")],
                   operations=[Operation(id="o1", type="wait", instrument="a", parameters={"duration_s": 60}, estimated_duration_s=60),
                               Operation(id="o2", type="wait", instrument="b", parameters={"duration_s": 30}, estimated_duration_s=30, dependencies=["o1"])])
    r = evaluate(derive(x, None, DEFS, Variation()), DEFS)
    self.assertEqual(r.bottleneck.limited_by, "dependencies")
    self.assertEqual([s.operation_id for s in r.bottleneck.chain], ["o1", "o2"])

  def test_pool_lower_bound_stays_below_the_plan(self):
    x, lab = absorbance(4)
    r = evaluate(derive(x, lab, DEFS, ANOTHER_SHAKER), DEFS)
    self.assertLessEqual(r.lower_bound_s, r.makespan_s + 1e-6)
    self.assertGreaterEqual(r.plan.metrics.gap_to_bound, -1e-9)


class TestComparisonAndSuggestions(unittest.TestCase):
  def test_suggestions_target_the_bottleneck(self):
    x, lab = absorbance(2)
    s = suggest(x, lab, DEFS)
    top = s.suggestions[0]
    self.assertEqual(top.scenario.name, "Another Heater-shaker")
    self.assertTrue(top.helps)
    self.assertAlmostEqual(top.gain_s, s.baseline.makespan_s - top.result.makespan_s)
    self.assertEqual(top.scenario.source, "generated")
    self.assertIn("setup_not_repeated", [i.code for i in top.result.issues])  # preheat warms one shaker only
    self.assertIn("Heater-shaker", top.scenario.rationale)
    self.assertEqual(sorted(sg.scenario.variation.objective for sg in s.suggestions if sg.scenario.variation.objective),
                     ["balance", "fifo", "waiting"])
    # Variations already stored as scenarios are not suggested again.
    again = suggest(x, lab, DEFS, [Scenario(id="s1", experiment_id=x.id, name="mine", variation=top.scenario.variation)])
    self.assertNotIn("Another Heater-shaker", [sg.scenario.name for sg in again.suggestions])

  def test_compare_recommends_the_best_and_keeps_broken_scenarios(self):
    x, lab = absorbance(2)
    scenarios = [Scenario(id="s1", experiment_id=x.id, name="Another shaker", variation=ANOTHER_SHAKER),
                 Scenario(id="s2", experiment_id=x.id, name="FIFO", variation=Variation(objective="fifo")),
                 Scenario(id="s3", experiment_id=x.id, name="Gone", variation=Variation(durations={"p9_read": 5}))]
    c = compare_scenarios(x, lab, DEFS, scenarios)
    by = {r.scenario_id: r for r in c.scenarios}
    self.assertEqual(c.recommended, "s1")
    self.assertAlmostEqual(by["s1"].delta_s, by["s1"].makespan_s - c.baseline.makespan_s)
    self.assertLess(by["s1"].delta_ratio, 0)
    self.assertFalse(by["s3"].feasible)
    self.assertEqual(by["s3"].issues[0].code, "scenario_invalid")
    self.assertIn("Another shaker", c.reason)


class TestPlanAndSimulationAgree(unittest.TestCase):
  def test_a_scenario_replanned_with_measured_durations_matches_its_simulation(self):
    """Under fifo the planner and the engine dispatch alike, so with the durations the
    simulation measured, the scenario's plan reproduces the simulated timeline."""
    x, lab = absorbance(3)
    v = Variation(add_instruments=[AddedInstrument(copy_of="heater_shaker")], objective="fifo")
    d = derive(x, lab, DEFS, v)
    events = []
    result = asyncio.run(execute(d.experiment, d.layout, DEFS, events.append, d.objective, d.allocation))
    self.assertEqual(result.status, "completed")
    self.assertTrue(any(e.type == "operation.started" and "heater_shaker_1" in e.data["instruments"] for e in events))
    measured = derive(x, lab, DEFS, v.model_copy(update={"durations": dict(result.durations)}))
    p = plan(measured.experiment, measured.layout, DEFS, measured.objective, measured.allocation)
    started = {e.data["op"]: e.t for e in events if e.type == "operation.started"}
    for o in p.operations:
      self.assertAlmostEqual(o.start_s, started[o.operation_id], places=3, msg=o.operation_id)
    self.assertAlmostEqual(p.metrics.makespan_s, result.makespan_s, places=3)


def wait_for(client, run_id, timeout=90):
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    info = client.get(f"/api/runs/{run_id}").json()["info"]
    if info["status"] != "running":
      return info
    client.get(f"/api/runs/{run_id}/events", params={"after": 10 ** 9, "wait": 1})
  raise AssertionError("the run did not finish")


class TestApi(unittest.TestCase):
  def test_scenarios_compare_suggest_simulate(self):
    with tempfile.TemporaryDirectory() as tmp, TestClient(create_app(pathlib.Path(tmp))) as client:
      xid = next(e["id"] for e in client.get("/api/experiments").json() if e["template"].startswith("absorbance"))
      x0 = client.get(f"/api/experiments/{xid}").json()["experiment"]
      labs_before = client.get("/api/labs").json()
      base = f"/api/experiments/{xid}"

      self.assertEqual(client.get(f"{base}/scenarios").json(), [])
      suggestions = client.post(f"{base}/whatif/suggest", json={}).json()
      top = suggestions["suggestions"][0]
      self.assertTrue(top["helps"])
      created = client.post(f"{base}/scenarios", json={"name": top["scenario"]["name"], "variation": top["scenario"]["variation"],
                                                       "source": "generated", "rationale": top["scenario"]["rationale"]})
      self.assertEqual(created.status_code, 201)
      sid = created.json()["id"]
      self.assertEqual(client.post(f"{base}/scenarios", json={"name": "x", "variation": {"remove_instruments": ["nope"]}}).status_code, 422)
      self.assertEqual(client.post(f"{base}/scenarios", json={"name": "x", "variation": {"bogus": 1}}).status_code, 422)
      fifo = client.post(f"{base}/scenarios", json={"name": "FIFO", "variation": {"objective": "fifo"}}).json()
      renamed = client.put(f"{base}/scenarios/{fifo['id']}", json={"name": "First come", "variation": {"objective": "fifo"}})
      self.assertEqual(renamed.json()["name"], "First come")
      self.assertEqual(client.put(f"{base}/scenarios/{fifo['id']}", json={"name": "x", "variation": {"durations": {"nope": 1}}}).status_code, 422)
      self.assertEqual(client.delete(f"{base}/scenarios/{fifo['id']}").status_code, 204)
      self.assertEqual(client.delete(f"{base}/scenarios/{fifo['id']}").status_code, 404)

      comparison = client.post(f"{base}/whatif", json={}).json()
      self.assertEqual(comparison["recommended"], sid)
      self.assertEqual(comparison["baseline"]["bottleneck"]["instance"], "heater_shaker")
      self.assertEqual(client.post(f"{base}/whatif", json={"scenario_ids": ["nope"]}).status_code, 404)

      # Simulating a scenario: recorded, tagged, compared with its plan, never saved into the experiment.
      run = client.post(f"{base}/scenarios/{sid}/runs", json={}).json()
      self.assertEqual(run["scenario_id"], sid)
      info = wait_for(client, run["id"])
      self.assertEqual(info["status"], "completed")
      self.assertEqual(client.post(f"/api/runs/{run['id']}/save", json={}).status_code, 409)
      baseline_run = client.post(f"{base}/runs", json={}).json()
      wait_for(client, baseline_run["id"])
      comparison = client.post(f"{base}/whatif", json={}).json()
      sim = comparison["scenarios"][0]["simulated"]
      self.assertEqual((sim["run_id"], sim["recording_id"]), (run["id"], info["recording_id"]))
      self.assertAlmostEqual(sim["vs_plan_s"], sim["makespan_s"] - comparison["scenarios"][0]["makespan_s"], places=4)
      self.assertEqual(sim["overruns"][0]["operation_id"], "p1_incubate")  # the shaker nobody pre-heated
      self.assertEqual(comparison["baseline"]["simulated"]["run_id"], baseline_run["id"])
      rec = client.get(f"/api/recordings/{info['recording_id']}").json()
      self.assertEqual(rec["summary"]["scenario_name"], "Another Heater-shaker")
      self.assertEqual(rec["config"]["scenario"]["id"], sid)
      context = client.get(f"/api/recordings/{info['recording_id']}/context").json()
      self.assertIn("heater_shaker_1", [i["id"] for i in context["layout"]["instruments"]])

      # Recording comparison.
      a = client.get(f"/api/runs/{baseline_run['id']}").json()["info"]["recording_id"]
      cmp = client.get("/api/recordings/compare", params={"a": a, "b": info["recording_id"]}).json()
      self.assertTrue(cmp["same_experiment"])
      self.assertEqual(cmp["b"]["scenario"], "Another Heater-shaker")
      self.assertIsNotNone(cmp["first_divergence"])
      self.assertIn("heater_shaker_1", [i["instance"] for i in cmp["instruments"]])
      self.assertEqual(len(cmp["b"]["gantt"]["lanes"]), 4)
      same = client.get("/api/recordings/compare", params={"a": a, "b": a}).json()
      self.assertIsNone(same["first_divergence"])
      self.assertEqual(same["duration_delta_s"], 0)
      self.assertEqual(client.get("/api/recordings/compare", params={"a": a, "b": "rec_nope"}).status_code, 404)

      # Nothing changed the experiment or the lab.
      self.assertEqual([h["version"] for h in client.get(f"{base}/history").json()], [x0["version"]])
      self.assertEqual(client.get(f"{base}").json()["experiment"], x0)
      self.assertEqual(client.get("/api/labs").json(), labs_before)

      # Scenarios persist, and go with their experiment.
      self.assertEqual(len(ScenarioStore(pathlib.Path(tmp)).list(xid)), 1)
      client.delete(base)
      self.assertEqual(ScenarioStore(pathlib.Path(tmp)).list(xid), [])
      self.assertEqual(client.get(f"{base}/scenarios").status_code, 404)


class TestCli(unittest.TestCase):
  def test_whatif_and_recording_compare(self):
    from labsim.recording.__main__ import main as recording_main
    from labsim.whatif.__main__ import main as whatif_main
    with tempfile.TemporaryDirectory() as tmp:
      create_app(pathlib.Path(tmp))
      out = io.StringIO()
      with contextlib.redirect_stdout(out):
        whatif_main(["--data-dir", tmp, "experiments"])
      xid = next(line.split()[0] for line in out.getvalue().splitlines() if "Absorbance" in line)
      out = io.StringIO()
      with contextlib.redirect_stdout(out):
        self.assertEqual(whatif_main(["--data-dir", tmp, "suggest", xid]), 0)
        self.assertEqual(whatif_main(["--data-dir", tmp, "compare", xid, "--json"]), 0)
      text = out.getvalue()
      self.assertIn("Another Heater-shaker", text)
      self.assertIn("Heater-shaker limits the plan", text)

      x, lab = absorbance(1)
      from labsim.engine.process import RunManager
      manager = RunManager(pathlib.Path(tmp))
      r = manager.start(x.model_dump(mode="json"), lab.model_dump(mode="json"), [d.model_dump(mode="json") for d in DEFS.values()],
                        "fifo", None, 0, None)
      deadline = time.monotonic() + 60
      while not r.finished and time.monotonic() < deadline:
        r.wait(len(r.events), 1.0)
      path = manager.recordings.archive_path(r.info.recording_id)
      out = io.StringIO()
      with contextlib.redirect_stdout(out):
        self.assertEqual(recording_main(["compare", str(path), str(path)]), 0)
      self.assertIn("every operation starts and lasts the same", out.getvalue())


if __name__ == "__main__":
  unittest.main()
