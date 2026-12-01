import asyncio
import importlib.util
import pathlib
import tempfile
import unittest

from fastapi.testclient import TestClient

from labsim.app import create_app
from labsim.ir import (
  PROTOCOL_TEMPLATES,
  ChangeRejected,
  Experiment,
  InstrumentRole,
  Operation,
  Protocol,
  Resource,
  apply_changes,
)
from labsim.ir import service
from labsim.ir.changes import ApplyContext
from labsim.planning import compare, plan
from labsim.planning.verify import verify_schedule
from labsim.twin import BUILTIN_DEFINITIONS, TEMPLATES as LAB_TEMPLATES, InstrumentInstance, Pose

DEFS = {d.id: d for d in BUILTIN_DEFINITIONS}
ABSORBANCE = PROTOCOL_TEMPLATES["absorbance_standard_curve"]
EXAMPLES = pathlib.Path(__file__).parent.parent / "examples"


def load_example(name):
  spec = importlib.util.spec_from_file_location(name, EXAMPLES / f"{name}.py")
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def bound(x: Experiment, lab):
  x = x.model_copy(update={"lab_id": lab.id})
  x, _ = apply_changes(x, [{"type": "auto_assign"}], ApplyContext(layout=lab, definitions=DEFS))
  return x


def absorbance(plates=2, lab=None, **values):
  lab = lab or LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
  return bound(ABSORBANCE.instantiate("exp_a", "A", {"plates": plates, **values}), lab), lab


def wait(op_id, duration, role=None, deps=(), **kw):
  return Operation(id=op_id, type="wait", instrument=role, parameters={"duration_s": duration},
                   estimated_duration_s=duration, dependencies=list(deps), **kw)


def manual(*ops, roles=("a", "b")):
  return Experiment(id="exp_m", name="m", protocol=Protocol(name="manual"),
                    instruments=[InstrumentRole(id=r, name=r.upper()) for r in roles], operations=list(ops))


def overlaps(p, a, b):
  ea, eb = p.entry(a), p.entry(b)
  return ea.start_s < eb.end_s and eb.start_s < ea.end_s


class TestAgainstTheLiveScheduler(unittest.TestCase):
  """With the durations measured in a real run of examples/simple_experiment.py, the planner's
  'fifo' rule reproduces the live dispatcher (labsim.scheduler) exactly."""

  def test_same_timeline_for_one_to_four_plates(self):
    ex = load_example("simple_experiment")
    lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
    for plates in (1, 2, 3, 4):
      with self.subTest(plates=plates):
        cfg = ex.ExperimentConfig(plates=plates)
        log = {}
        asyncio.run(ex.main(cfg, verbose=False, save=False, run_log=log))
        live = log["scheduler"]
        x = bound(ex.experiment_from_config(cfg), lab)
        measured = {}
        for job in live.jobs:
          ops = [x.operation("preheat")] if job.name == "SYS" else [o for o in x.operations if o.group == job.name]
          for op, task in zip(ops, job.tasks):
            measured[op.id] = (task.start, task.end)
        x, _ = apply_changes(x, [{"type": "update_operation", "id": k, "fields": {"estimated_duration_s": e - s}}
                                 for k, (s, e) in measured.items()])
        p = plan(x, lab, DEFS, "fifo")
        self.assertTrue(p.complete)
        self.assertAlmostEqual(p.metrics.makespan_s, live.makespan, places=6)
        for entry in p.operations:
          self.assertAlmostEqual(entry.start_s, measured[entry.operation_id][0], places=6, msg=entry.operation_id)


class TestSemantics(unittest.TestCase):
  def test_one_instrument_one_operation_at_a_time(self):
    p = plan(manual(wait("x", 10, "a"), wait("y", 10, "a"), wait("z", 30, "b")))
    self.assertFalse(overlaps(p, "x", "y"))
    self.assertTrue(overlaps(p, "x", "z"))  # different instruments run in parallel
    self.assertEqual(p.metrics.makespan_s, 30)
    self.assertEqual(p.entry("y").waited_s, 10)
    self.assertIn("busy with x", p.entry("y").explanation)

  def test_plates_hold_a_one_plate_instrument(self):
    x, lab = absorbance(plates=2)
    p = plan(x, lab, DEFS, "makespan")
    # Plate 2 cannot be loaded until plate 1 has left the heater-shaker.
    self.assertGreaterEqual(p.entry("p2_load_incubation").start_s, p.entry("p1_move_to_reader").end_s - 1e-6)
    self.assertIn("full (holding assay1)", p.entry("p2_load_incubation").explanation)
    hs = next(l for l in p.lanes if l.instance == "heater_shaker")
    self.assertEqual([h.labware for h in hs.holds], ["assay1", "assay2"])

  def test_passive_incubation_shares_a_multi_plate_incubator(self):
    lab = LAB_TEMPLATES["cell_assay_cell"][1]("lab_c")
    x = bound(PROTOCOL_TEMPLATES["fluorescence_incubation_assay"].instantiate(
      "exp_f", "F", {"excitation_nm": 485, "emission_nm": 528}), lab)
    p = plan(x, lab, DEFS)
    self.assertTrue(overlaps(p, "p1_incubate", "p2_incubate"))  # 24 h together, not 48 h
    self.assertLess(p.metrics.makespan_s, 25 * 3600)
    # Side-by-side work counts 1/capacity: the bound stays a valid lower bound, utilization <= 100%.
    self.assertLessEqual(p.metrics.lower_bound_s, p.metrics.makespan_s)
    self.assertGreater(p.metrics.lower_bound_s, 24 * 3600)
    self.assertTrue(all(lane.utilization <= 1.0 for lane in p.lanes))

  def test_pool_allocation_uses_a_second_heater_shaker(self):
    lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
    lab.workspace.width_mm = 4000
    lab.instruments.append(InstrumentInstance(id="heater_shaker_2", definition_id="heater_shaker",
                                              name="Heater-shaker 2", pose=Pose(x_mm=3500, y_mm=600)))
    x = bound(ABSORBANCE.instantiate("exp_a", "A", {"plates": 4, "preheat": False}), lab)
    one = plan(x, lab, DEFS, "makespan")
    two = plan(x, lab, DEFS, "balance")
    self.assertEqual(two.allocation, "pool")
    used = {i for o in two.operations if o.operation_id.endswith("_incubate") for i in o.instruments}
    self.assertEqual(used, {"heater_shaker", "heater_shaker_2"})
    self.assertLess(two.metrics.makespan_s, one.metrics.makespan_s * 0.8)
    for p_ in (1, 2, 3, 4):  # a plate stays on the shaker it was loaded onto
      self.assertEqual(two.entry(f"p{p_}_incubate").instruments, [i for i in two.entry(f"p{p_}_load_incubation").instruments if i.startswith("heater")])

  def test_priority_rules_matter(self):
    # Chain a1 -> a2(long, on b) vs. single b-free task; makespan rule starts the long chain first.
    x = manual(wait("short", 10, "a"), wait("head", 10, "a"), wait("tail", 50, "b", deps=["head"]))
    self.assertEqual(plan(x, objective="makespan").metrics.makespan_s, 60)
    self.assertEqual(plan(x, objective="fifo").metrics.makespan_s, 70)

  def test_constraints(self):
    x = manual(wait("x", 10, "a"), wait("y", 5, "b"),
               wait("late", 5, "b", constraints={"earliest_start_s": 100}),
               wait("hurry", 5, "a", deps=["y"], constraints={"max_start_delay_s": 1}))
    p = plan(x)
    self.assertEqual(p.entry("late").start_s, 100)
    self.assertIn("earliest-start", p.entry("late").explanation)
    self.assertIn("constraint_violated", [i.code for i in p.issues])  # a is busy with x until 10

  def test_deadlock_is_detected(self):
    # Each plate takes one single-plate instrument and then needs the other's.
    lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
    roles = [InstrumentRole(id="mover", name="Mover", assigned_instance="liquid_handler"),
             InstrumentRole(id="shaker", name="Shaker", assigned_instance="heater_shaker"),
             InstrumentRole(id="reader", name="Reader", assigned_instance="plate_reader"),
             InstrumentRole(id="lh", name="LH", assigned_instance="liquid_handler")]
    plates = [Resource(id=f"p{i}", name=f"P{i}", kind="plate", labware_type="cor_96_wellplate_360uL_Fb", location="lh") for i in (1, 2)]
    def mv(op_id, plate, dest, deps=()):
      return Operation(id=op_id, type="move_labware", instrument="mover", estimated_duration_s=10, dependencies=list(deps),
                       parameters={"labware": plate, "destination": dest})
    x = Experiment(id="exp_d", name="d", protocol=Protocol(name="manual"), lab_id="lab_a", instruments=roles, resources=plates,
                   operations=[mv("a1", "p1", "shaker"), mv("a2", "p1", "reader", ["a1"]), mv("a3", "p1", "home", ["a2"]),
                               mv("b1", "p2", "reader"), mv("b2", "p2", "shaker", ["b1"]), mv("b3", "p2", "home", ["b2"])])
    p = plan(x, lab, DEFS, "makespan")
    self.assertFalse(p.complete)
    self.assertIn("deadlock", [i.code for i in p.issues])

  def test_unassigned_roles_plan_on_virtual_instruments(self):
    x = ABSORBANCE.instantiate("exp_a", "A")
    p = plan(x)
    self.assertTrue(p.complete)
    self.assertIn("planned_unassigned", [i.code for i in p.issues])
    self.assertTrue(all(l.instance.startswith("role:") for l in p.lanes))

  def test_deterministic(self):
    x, lab = absorbance(plates=3)
    a, b = plan(x, lab, DEFS), plan(x, lab, DEFS)
    self.assertEqual(a.model_dump(), b.model_dump())

  def test_compare_recommends_and_respects_the_lower_bound(self):
    x, lab = absorbance(plates=4)
    c = compare(x, lab, DEFS)
    self.assertEqual({p.objective for p in c.plans}, {"makespan", "fifo", "waiting", "balance"})
    best = c.plans[c.recommended]
    self.assertTrue(all(best.metrics.makespan_s <= p.metrics.makespan_s + 1e-6 for p in c.plans))
    for p in c.plans:
      self.assertGreaterEqual(p.metrics.makespan_s, p.metrics.lower_bound_s - 1e-6)
    self.assertEqual(best.metrics.bottleneck, "heater_shaker")


class TestStoredSchedules(unittest.TestCase):
  def test_verify_and_staleness(self):
    x, lab = absorbance()
    p = plan(x, lab, DEFS)
    x, _ = apply_changes(x, [{"type": "set_schedule", "schedule": p.to_schedule().model_dump(mode="json")}])
    self.assertEqual(x.status, "scheduled")
    self.assertEqual(verify_schedule(x, x.schedule, lab, DEFS), [])
    # Tampered: two operations on the liquid handler at once.
    bad = x.schedule.model_copy(deep=True)
    e = next(e for e in bad.entries if e.operation_id == "p2_add_buffer")
    e.start_s, e.end_s = 0.0, e.end_s - e.start_s
    bad.fingerprint = ""
    self.assertIn("schedule_invalid", [i.code for i in verify_schedule(x, bad, lab, DEFS)])
    # Any change to what the schedule depends on makes it stale.
    y, _ = apply_changes(x, [{"type": "set_parameters", "values": {"incubation_min": 10}}])
    self.assertEqual([i.code for i in verify_schedule(y, y.schedule, lab, DEFS)], ["schedule_stale"])
    z, _ = apply_changes(y, [{"type": "set_schedule", "schedule": None}])
    self.assertIsNone(z.schedule)

  def test_assistant_cannot_store_schedules(self):
    x, lab = absorbance()
    change = {"type": "set_schedule", "schedule": plan(x, lab, DEFS).to_schedule().model_dump(mode="json")}
    with self.assertRaises(ChangeRejected):
      service.propose(x, [change], source="ai_recommendation")

  def test_api(self):
    with tempfile.TemporaryDirectory() as tmp:
      client = TestClient(create_app(pathlib.Path(tmp)))
      xid = next(e["id"] for e in client.get("/api/experiments").json() if e["template"].startswith("absorbance"))
      comparison = client.post(f"/api/experiments/{xid}/plans", json={}).json()
      self.assertEqual(len(comparison["plans"]), 4)
      stored = client.post(f"/api/experiments/{xid}/schedule", json={"base_version": 1, "objective": "fifo"})
      self.assertEqual(stored.status_code, 200)
      body = stored.json()
      self.assertEqual(body["experiment"]["version"], 2)
      self.assertEqual(body["experiment"]["schedule"]["objective"], "fifo")
      self.assertNotIn("schedule_stale", [i["code"] for i in body["validation"]["issues"]])
      self.assertEqual(client.post(f"/api/experiments/{xid}/schedule", json={"base_version": 1}).status_code, 409)
      self.assertEqual(client.post(f"/api/experiments/{xid}/plans", json={"objectives": ["fastest"]}).status_code, 422)
      self.assertIn("makespan", client.get("/api/planning/objectives").json())


if __name__ == "__main__":
  unittest.main()
