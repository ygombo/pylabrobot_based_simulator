import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from labsim.app import create_app
from labsim.ir import PROTOCOL_TEMPLATES, Experiment, InstrumentRole, Operation, Protocol, Resource, apply_changes
from labsim.ir import service
from labsim.ir.changes import ApplyContext
from labsim.twin import BUILTIN_DEFINITIONS, TEMPLATES as LAB_TEMPLATES
from labsim.workflow import build_workflow, ready_operations

DEFS = {d.id: d for d in BUILTIN_DEFINITIONS}
ABSORBANCE = PROTOCOL_TEMPLATES["absorbance_standard_curve"]


def op(op_id, op_type="wait", deps=(), duration=10.0, instrument=None, **params):
  if op_type == "wait" and not params:
    params = {"duration_s": duration}
  return Operation(id=op_id, type=op_type, dependencies=list(deps), estimated_duration_s=duration,
                   instrument=instrument, parameters=params)


ROLES = [{"id": "lh", "name": "Liquid handler"}, {"id": "mover", "name": "Mover"},
         {"id": "shaker", "name": "Shaker"}, {"id": "reader", "name": "Reader"}]
PLATES = [
  Resource(id="src", name="Source", kind="plate", labware_type="cor_96_wellplate_360uL_Fb", location="lh"),
  Resource(id="p1", name="Plate 1", kind="plate", labware_type="cor_96_wellplate_360uL_Fb", location="lh"),
  Resource(id="p2", name="Plate 2", kind="plate", labware_type="cor_96_wellplate_360uL_Fb", location="lh"),
  Resource(id="water", name="Water", kind="reagent", volume_ul_per_well=300,
           container={"labware": "src", "wells": "A1:H1"}),
]


def experiment(*ops) -> Experiment:
  return Experiment(id="exp_w", name="w", protocol=Protocol(name="manual"), instruments=ROLES,
                    resources=PLATES, operations=list(ops))


def transfer(op_id, src, dst, volume=50.0, deps=()):
  return op(op_id, "transfer", deps, 30.0, "lh",
            source={"labware": src[0], "wells": src[1]},
            steps=[{"destination": {"labware": dst[0], "wells": dst[1]}, "volume_ul": volume}])


def move(op_id, plate, dest, deps=()):
  return op(op_id, "move_labware", deps, 15.0, "mover", labware=plate, destination=dest)


def codes(workflow):
  return sorted(i.code for i in workflow.issues)


class TestGraph(unittest.TestCase):
  def test_levels_critical_path_and_slack(self):
    w = build_workflow(experiment(op("a", duration=10), op("b", deps=["a"], duration=20),
                                  op("c", deps=["a"], duration=5), op("d", deps=["c"], duration=30)))
    self.assertEqual(w.order, ["a", "b", "c", "d"])
    self.assertEqual({n.id: n.level for n in w.nodes}, {"a": 0, "b": 1, "c": 1, "d": 2})
    self.assertEqual(w.critical_path, ["a", "c", "d"])
    self.assertEqual(w.dependency_bound_s, 45)
    self.assertEqual(w.node("b").slack_s, 15)
    self.assertEqual(w.node("a").dependents, ["b", "c"])

  def test_order_is_deterministic_and_respects_dependencies(self):
    ops = [op("z", deps=["y"]), op("y"), op("x")]
    w = build_workflow(experiment(*ops))
    self.assertEqual(w.order, ["y", "z", "x"])
    self.assertEqual(build_workflow(experiment(*ops)).order, w.order)

  def test_inconsistent_experiment_is_refused(self):
    with self.assertRaises(ValueError):
      build_workflow(experiment(op("a", deps=["b"]), op("b", deps=["a"])))

  def test_ready_operations(self):
    w = build_workflow(experiment(op("a"), op("b", deps=["a"]), op("c")))
    self.assertEqual(ready_operations(w, done=[]), ["a", "c"])
    self.assertEqual(ready_operations(w, done=["a"], running=["c"]), ["b"])


class TestOrderedChecks(unittest.TestCase):
  def test_unordered_fill_and_read_is_a_race(self):
    w = build_workflow(experiment(
      transfer("fill", ("src", "A1:H1"), ("p1", "A1:H1")),
      transfer("draw", ("p1", "A1:H1"), ("p2", "A1:H1"), 10),
    ))
    self.assertIn("race", codes(w))

  def test_ordered_or_independent_accesses_are_fine(self):
    w = build_workflow(experiment(
      transfer("fill", ("src", "A1:H1"), ("p1", "A1:H1")),
      transfer("draw", ("p1", "A1:H1"), ("p2", "A1:H1"), 10, deps=["fill"]),
      transfer("other", ("src", "A1:H1"), ("p1", "A2:H2")),  # different wells
      transfer("again", ("src", "A1:H1"), ("p2", "A3:H3")),  # reads of src only
    ))
    self.assertEqual(codes(w), [])

  def test_a_move_races_with_anything_unordered(self):
    w = build_workflow(experiment(
      transfer("fill", ("src", "A1:H1"), ("p1", "A1:H1")),
      move("away", "p1", "shaker"),
    ))
    races = [i for i in w.issues if i.code == "race"]
    self.assertEqual(len(races), 1)
    self.assertIn("moves it", races[0].message)

  def test_races_are_grouped_per_operation(self):
    chain = [transfer("t1", ("src", "A1:H1"), ("p1", "A1:H1"))]
    chain += [transfer(f"t{i}", ("src", "A1:H1"), ("p1", f"A{i}:H{i}"), deps=[f"t{i - 1}"]) for i in range(2, 5)]
    stray = op("stray", "detect", (), 20, "reader", labware="p1", mode="absorbance", wavelength_nm=450)
    races = [i for i in build_workflow(experiment(*chain, stray)).issues if i.code == "race"]
    self.assertEqual(len(races), 1)
    self.assertEqual(races[0].operation_ids[0], "stray")
    self.assertEqual(len(races[0].operation_ids), 5)

  def test_labware_must_be_where_the_operation_runs(self):
    w = build_workflow(experiment(op("shake", "shake", (), 60, "shaker", labware="p1", shake_rpm=800, duration_s=60)))
    issue = next(i for i in w.issues if i.code == "labware_not_there")
    self.assertIn("on Liquid handler", issue.message)
    ok = build_workflow(experiment(
      move("load", "p1", "shaker"),
      op("shake", "shake", ["load"], 60, "shaker", labware="p1", shake_rpm=800, duration_s=60),
      move("unload", "p1", "home", deps=["shake"]),
    ))
    self.assertEqual(codes(ok), [])

  def test_pointless_move_and_labware_left_behind(self):
    w = build_workflow(experiment(move("noop", "p1", "lh"), move("park", "p2", "reader")))
    self.assertEqual(codes(w), ["labware_not_returned", "pointless_move"])

  def test_drawing_before_filling(self):
    # Totals are fine (fill puts in 50, draw takes 10) but the draw is ordered first.
    w = build_workflow(experiment(
      transfer("draw", ("p1", "A1:H1"), ("p2", "A1:H1"), 10),
      transfer("fill", ("src", "A1:H1"), ("p1", "A1:H1"), deps=["draw"]),
    ))
    self.assertEqual(codes(w), ["volume_order"])

  def test_capacity_when_dependencies_force_two_plates_onto_one_shaker(self):
    lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
    assigned = {"lh": "liquid_handler", "mover": "liquid_handler", "shaker": "heater_shaker", "reader": "plate_reader"}
    roles = [InstrumentRole(**r, assigned_instance=assigned[r["id"]]) for r in ROLES]
    forced = experiment(
      move("in1", "p1", "shaker"), move("in2", "p2", "shaker", deps=["in1"]),
      move("out1", "p1", "home", deps=["in2"]), move("out2", "p2", "home", deps=["out1"]),
    ).model_copy(update={"instruments": roles, "lab_id": "lab_a"})
    self.assertIn("capacity_exceeded", codes(build_workflow(forced, lab, DEFS)))
    # Without the cross dependencies the scheduler can serialize them: no error.
    free = forced.model_copy(update={"operations": [
      move("in1", "p1", "shaker"), move("out1", "p1", "home", deps=["in1"]),
      move("in2", "p2", "shaker"), move("out2", "p2", "home", deps=["in2"])]})
    self.assertEqual(codes(build_workflow(free, lab, DEFS)), [])


class TestTemplatesAndOccupancy(unittest.TestCase):
  def setUp(self):
    self.lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
    x = ABSORBANCE.instantiate("exp_a", "A", lab_id="lab_a")
    self.x, _ = apply_changes(x, [{"type": "auto_assign"}], ApplyContext(layout=self.lab, definitions=DEFS))
    self.w = build_workflow(self.x, self.lab, DEFS)

  def test_templates_have_no_workflow_issues(self):
    self.assertEqual(self.w.issues, [])
    fluorescence = PROTOCOL_TEMPLATES["fluorescence_incubation_assay"].instantiate(
      "exp_f", "F", {"excitation_nm": 485, "emission_nm": 528})
    self.assertEqual(build_workflow(fluorescence).issues, [])

  def test_occupancy_matches_the_scheduler_semantics_of_simple_experiment(self):
    occ = {n.id: n.occupancy for n in self.w.nodes}
    self.assertEqual(occ["p1_load_incubation"].acquires, ["incubation"])
    self.assertEqual(occ["p1_load_incubation"].releases, [])  # the deck is home, not a hold
    self.assertEqual((occ["p1_move_to_reader"].acquires, occ["p1_move_to_reader"].releases), (["reader"], ["incubation"]))
    self.assertEqual((occ["p1_return"].acquires, occ["p1_return"].releases), ([], ["reader"]))
    self.assertEqual(set(occ["p1_move_to_reader"].uses), {"plate_mover", "incubation", "reader"})
    self.assertEqual(occ["p1_incubate"].uses, ["incubation"])

  def test_bounds_find_the_heater_shaker_bottleneck(self):
    busiest = self.w.requirements.roles[0]
    self.assertEqual(busiest.instance, "heater_shaker")
    self.assertGreater(self.w.resource_bound_s, self.w.dependency_bound_s)
    self.assertEqual(self.w.makespan_lower_bound_s, self.w.resource_bound_s)
    # The scheduler in examples/simple_experiment.py needs 22.3 min; no schedule can beat the bound.
    self.assertLess(self.w.makespan_lower_bound_s, 22.3 * 60)
    self.assertEqual(self.w.critical_path[0], "preheat")

  def test_requirements(self):
    r = self.w.requirements
    self.assertEqual(r.tips, {"tips": 32})
    self.assertEqual(r.liquids_ul, {"dye": 2 * 8 * (20 + 40 + 80), "buffer": 2 * 8 * (100 + 80 + 60 + 20)})


class TestApi(unittest.TestCase):
  def test_workflow_endpoint_and_validation(self):
    with tempfile.TemporaryDirectory() as tmp:
      client = TestClient(create_app(Path(tmp)))
      x = next(e for e in client.get("/api/experiments").json() if e["template"].startswith("absorbance"))
      w = client.get(f"/api/experiments/{x['id']}/workflow").json()
      self.assertEqual(len(w["nodes"]), x["operation_count"])
      self.assertGreater(w["makespan_lower_bound_s"], 0)
      # An unordered extra read shows up in the experiment's validation too.
      extra = {"id": "extra", "type": "detect", "instrument": "reader",
               "parameters": {"labware": "assay1", "mode": "absorbance", "wavelength_nm": 450}}
      r = client.post(f"/api/experiments/{x['id']}/changes",
                      json={"base_version": 1, "changes": [{"type": "add_operation", "operation": extra}]}).json()
      self.assertIn("race", [i["code"] for i in r["validation"]["issues"]])
      types = client.get("/api/operation-types").json()
      for t in types:
        Operation(id="x", type=t["type"], parameters=t["example"])


if __name__ == "__main__":
  unittest.main()
