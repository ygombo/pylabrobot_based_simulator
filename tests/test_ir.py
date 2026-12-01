import json
import tempfile
import unittest
from pathlib import Path

import pylabrobot.resources as plr_resources
from pydantic import ValidationError

from labsim.ir import (
  LABWARE_TYPES,
  PROTOCOL_TEMPLATES,
  ChangeRejected,
  Experiment,
  ExperimentStore,
  Operation,
  Protocol,
  Resource,
  apply_changes,
  diff,
  parse_wells,
  validate_experiment,
)
from labsim.ir import service
from labsim.ir.changes import ApplyContext, summarize
from labsim.ir.models import upgrade_experiment
from labsim.twin import BUILTIN_DEFINITIONS, TEMPLATES as LAB_TEMPLATES, TwinStore
from labsim.twin.store import Conflict

DEFS = {d.id: d for d in BUILTIN_DEFINITIONS}
ABSORBANCE = PROTOCOL_TEMPLATES["absorbance_standard_curve"]
FLUORESCENCE = PROTOCOL_TEMPLATES["fluorescence_incubation_assay"]


def transfer(op_id, source, dest, volume, tips=None, deps=(), **kw):
  params = {"source": {"labware": source[0], "wells": source[1]},
            "steps": [{"destination": {"labware": dest[0], "wells": dest[1]}, "volume_ul": volume}]}
  if tips:
    params["tips"] = {"labware": tips[0], "wells": tips[1]}
  return Operation(id=op_id, type="transfer", instrument="lh", parameters=params,
                   dependencies=list(deps), estimated_duration_s=30, **kw)


def small_experiment(*ops, resources=None) -> Experiment:
  return Experiment(
    id="exp_t", name="t", protocol=Protocol(name="manual"),
    instruments=[{"id": "lh", "name": "Liquid handler"}],
    resources=resources if resources is not None else [
      Resource(id="src", name="Source", kind="plate", labware_type="cor_96_wellplate_360uL_Fb"),
      Resource(id="dst", name="Destination", kind="plate", labware_type="cor_96_wellplate_360uL_Fb"),
      Resource(id="tips", name="Tips", kind="tip_rack", labware_type="hamilton_96_tiprack_300uL_filter"),
      Resource(id="water", name="Water", kind="reagent", volume_ul_per_well=300,
               container={"labware": "src", "wells": "A1:H1"}),
    ],
    operations=list(ops),
  )


def codes(report, severity="error"):
  return report.codes(severity)


class TestModels(unittest.TestCase):
  def test_operation_parameters_are_typed_per_operation_type(self):
    op = Operation(id="i", type="incubate", parameters={"labware": "p", "duration_s": "60"})
    self.assertEqual(op.parameters["duration_s"], 60.0)
    with self.assertRaisesRegex(ValidationError, "duration_s"):
      Operation(id="i", type="incubate", parameters={"labware": "p"})
    with self.assertRaisesRegex(ValidationError, "mode"):
      Operation(id="d", type="detect", parameters={"labware": "p", "mode": "smell"})
    with self.assertRaisesRegex(ValidationError, "teleport"):
      Operation(id="x", type="transfer", parameters={"teleport": True})
    with self.assertRaises(ValidationError):  # unknown operation type
      Operation(id="x", type="levitate")

  def test_custom_operations_accept_free_parameters(self):
    op = Operation(id="c", type="custom", parameters={"anything": [1, 2]})
    self.assertEqual(op.parameters["anything"], [1, 2])

  def test_ids_and_wells_are_checked(self):
    with self.assertRaises(ValidationError):
      small_experiment(transfer("a", ("src", "A1"), ("dst", "A1"), 10), transfer("a", ("src", "A1"), ("dst", "A2"), 10))
    with self.assertRaises(ValidationError):
      Operation(id="t", type="transfer", parameters={
        "source": {"labware": "s", "wells": "Z99"}, "steps": [{"destination": {"labware": "d", "wells": "A1"}, "volume_ul": 1}]})
    with self.assertRaises(ValidationError):  # labware must be in the catalog and of the right kind
      Resource(id="p", name="p", kind="plate", labware_type="hamilton_96_tiprack_300uL_filter")

  def test_well_ranges(self):
    self.assertEqual(parse_wells("A1:C2"), ["A1", "B1", "C1", "A2", "B2", "C2"])
    self.assertEqual(parse_wells("A1:H1,A3"), [f"{r}1" for r in "ABCDEFGH"] + ["A3"])
    with self.assertRaises(ValueError):
      parse_wells("A2", LABWARE_TYPES["agenbio_1_troughplate_190mL_Fl"])
    with self.assertRaises(ValueError):
      parse_wells("A1,A1")

  def test_labware_catalog_matches_pylabrobot(self):
    for t in LABWARE_TYPES.values():
      resource = getattr(plr_resources, t.plr_factory)(name="x")
      self.assertEqual((resource.num_items_y, resource.num_items_x), (t.rows, t.columns), t.id)
      if t.kind == "tip_rack":
        self.assertAlmostEqual(resource.get_tip("A1").maximal_volume, t.well_max_volume_ul, places=2)
      else:
        self.assertAlmostEqual(resource.get_item(0).max_volume, t.well_max_volume_ul, places=2)

  def test_json_round_trip_and_schema(self):
    x = FLUORESCENCE.instantiate("exp_f", "F", {"excitation_nm": 485, "emission_nm": 528})
    self.assertEqual(Experiment.model_validate_json(x.model_dump_json()), x)
    schema = Experiment.model_json_schema()
    self.assertIn("operations", schema["properties"])

  def test_newer_schema_refused(self):
    with self.assertRaises(ValueError):
      upgrade_experiment({"schema_version": 99})


class TestValidation(unittest.TestCase):
  def test_integrity(self):
    x = small_experiment(
      transfer("a", ("src", "A1:H1"), ("nowhere", "A1:H1"), 10, deps=["ghost"]),
      Operation(id="m", type="move_labware", instrument="robot", parameters={"labware": "dst", "destination": "mars"}),
    )
    self.assertEqual(codes(validate_experiment(x)), ["unknown_reference"] * 4)

  def test_cycle(self):
    x = small_experiment(
      transfer("a", ("src", "A1"), ("dst", "A1"), 10, deps=["b"]),
      transfer("b", ("src", "A1"), ("dst", "A2"), 10, deps=["a"]),
    )
    self.assertIn("circular_dependency", codes(validate_experiment(x)))

  def test_wells_must_exist_on_the_labware(self):
    x = small_experiment(transfer("a", ("src", "A1:H1"), ("dst", "A13:H13"), 10))
    self.assertIn("invalid_wells", codes(validate_experiment(x)))

  def test_volume_ledger(self):
    ok = small_experiment(transfer("a", ("src", "A1:H1"), ("dst", "A1:H1"), 100, tips=("tips", "A1:H1")))
    self.assertEqual(codes(validate_experiment(ok)), [])
    short = small_experiment(transfer("a", ("src", "A1:H1"), ("dst", "A1:H1"), 350, tips=("tips", "A1:H1")))
    report = validate_experiment(short)
    self.assertIn("insufficient_volume", codes(report))
    overflow = small_experiment(
      transfer("a", ("src", "A1:H1"), ("dst", "A1:H1"), 200, tips=("tips", "A1:H1")),
      transfer("b", ("dst", "A1:H1"), ("dst", "A1:H1"), 0.5, tips=("tips", "A2:H2")),
      resources=small_experiment().resources + [
        Resource(id="more", name="More", kind="reagent", volume_ul_per_well=300,
                 container={"labware": "dst", "wells": "A1:H1"})],
    )
    self.assertIn("overflow", codes(validate_experiment(overflow)))  # 300 + 200 > 360

  def test_tips(self):
    reuse = small_experiment(
      transfer("a", ("src", "A1:H1"), ("dst", "A1:H1"), 10, tips=("tips", "A1:H1")),
      transfer("b", ("src", "A1:H1"), ("dst", "A2:H2"), 10, tips=("tips", "A1:H1")),
    )
    self.assertIn("tip_reuse", codes(validate_experiment(reuse)))
    count = small_experiment(transfer("a", ("src", "A1:H1"), ("dst", "A1:H1"), 10, tips=("tips", "A1:D1")))
    self.assertIn("tip_count", codes(validate_experiment(count)))
    capacity = small_experiment(transfer("a", ("src", "A1"), ("dst", "A1:H1"), 361, tips=("tips", "A1:H1")))
    self.assertIn("tip_capacity", codes(validate_experiment(capacity)))

  def test_missing_information_is_reported_not_invented(self):
    x = FLUORESCENCE.instantiate("exp_f", "F")
    report = service.validate(x)
    self.assertEqual(codes(report).count("missing_parameter"), 2)
    self.assertIn("assumption", codes(report, "info"))  # CO2 5%
    self.assertNotIn("excitation_nm", x.operation("p1_read").parameters)

  def test_lab_binding(self):
    lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
    x = ABSORBANCE.instantiate("exp_a", "A", lab_id="lab_a")
    report = validate_experiment(x, lab, DEFS)
    self.assertEqual(codes(report), ["unassigned_role"] * 4)
    x, notes = apply_changes(x, [{"type": "auto_assign"}], ApplyContext(layout=lab, definitions=DEFS))
    self.assertEqual({r.id: r.assigned_instance for r in x.instruments},
                     {"liquid_handler": "liquid_handler", "plate_mover": "liquid_handler",
                      "incubation": "heater_shaker", "reader": "plate_reader"})
    self.assertEqual(len(notes), 4)
    self.assertTrue(validate_experiment(x, lab, DEFS).ok)

    # Operating limits: the heater-shaker cannot cool below room temperature.
    cold, _ = apply_changes(x, [{"type": "set_parameters", "values": {"temperature_c": 10}}])
    self.assertIn("outside_limits", codes(validate_experiment(cold, lab, DEFS)))
    # Unavailable instrument.
    lab.instrument("plate_reader").available = False
    self.assertIn("instrument_unavailable", codes(validate_experiment(x, lab, DEFS)))

  def test_missing_capability_names_what_is_missing(self):
    lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
    x = FLUORESCENCE.instantiate("exp_f", "F", {"excitation_nm": 485, "emission_nm": 528}, lab_id="lab_a")
    x, _ = apply_changes(x, [{"type": "auto_assign"}], ApplyContext(layout=lab, definitions=DEFS))
    issues = [i for i in validate_experiment(x, lab, DEFS).issues if i.code == "unassigned_role"]
    self.assertEqual(len(issues), 1)
    self.assertIn("co2_control", issues[0].message)

  def test_most_specific_instrument_is_preferred(self):
    lab = LAB_TEMPLATES["cell_assay_cell"][1]("lab_c")
    x = FLUORESCENCE.instantiate("exp_f", "F", {"excitation_nm": 485, "emission_nm": 528}, lab_id="lab_c")
    x, _ = apply_changes(x, [{"type": "auto_assign"}], ApplyContext(layout=lab, definitions=DEFS))
    self.assertEqual(x.role("plate_mover").assigned_instance, "robot_arm")  # not the liquid handler
    self.assertTrue(validate_experiment(x, lab, DEFS).ok)


class TestTemplates(unittest.TestCase):
  def test_parameter_rules(self):
    x = ABSORBANCE.instantiate("exp_a", "A", {"dye_volumes_ul": [0, 150], "well_volume_ul": 100})
    report = service.validate(x)
    self.assertIn("invalid_parameter", codes(report))
    self.assertEqual(x.operations, [])  # nothing generated from invalid parameters

  def test_reagent_volumes_come_from_the_ledger(self):
    # The case ExperimentConfig.validate refuses: buffer for 5 conditions at 300 uL needs 920 uL.
    x = ABSORBANCE.instantiate("exp_a", "A", {"dye_volumes_ul": [0, 50, 100, 200, 250], "well_volume_ul": 300})
    self.assertIn("overflow", codes(service.validate(x)))

  def test_fluorescence_fresh_tips_per_column(self):
    x = FLUORESCENCE.instantiate("exp_f", "F", {"excitation_nm": 485, "emission_nm": 528})
    self.assertTrue(service.validate(x).ok)
    reagent = x.operation("p1_add_reagent").parameters
    self.assertEqual(reagent["change_tips"], "per_step")
    self.assertEqual(len(parse_wells(reagent["tips"]["wells"])), 96)


class TestChanges(unittest.TestCase):
  def setUp(self):
    self.x = ABSORBANCE.instantiate("exp_a", "A")

  def test_set_parameters_regenerates_operations(self):
    y, _ = apply_changes(self.x, [{"type": "set_parameters", "values": {"plates": 3}}])
    self.assertEqual(len(y.operations), len(self.x.operations) + 7)
    self.assertEqual(y.protocol.parameter("plates").source, "user")
    entries = diff(self.x, y)
    self.assertIn("7 operations added", summarize(entries))
    self.assertIn("protocol.parameters[plates].value", [e.path for e in entries])

  def test_unknown_parameter_rejected(self):
    with self.assertRaises(ChangeRejected):
      apply_changes(self.x, [{"type": "set_parameters", "values": {"plates_count": 3}}])

  def test_schema_violations_rejected(self):
    with self.assertRaises(ChangeRejected):
      apply_changes(self.x, [{"type": "update_operation", "id": "p1_incubate",
                              "fields": {"parameters": {"labware": "assay1"}}}])  # no duration
    with self.assertRaises(ChangeRejected):
      apply_changes(self.x, [{"type": "update_operation", "id": "p1_incubate", "fields": {"id": "x"}}])
    with self.assertRaises(ChangeRejected):
      apply_changes(self.x, [{"type": "explode"}])

  def test_integrity_violations_rejected(self):
    with self.assertRaisesRegex(ChangeRejected, "circle"):
      apply_changes(self.x, [{"type": "update_operation", "id": "p1_add_buffer", "fields": {"dependencies": ["p1_return"]}}])
    with self.assertRaisesRegex(ChangeRejected, "unknown resource"):
      apply_changes(self.x, [{"type": "remove_resource", "id": "assay1"}])

  def test_remove_operation_keeps_order_and_detaches(self):
    y, notes = apply_changes(self.x, [{"type": "remove_operation", "id": "p1_move_to_reader"}])
    self.assertEqual(y.operation("p1_read").dependencies, ["p1_incubate"])
    self.assertTrue(y.protocol.detached)
    z, notes = apply_changes(y, [{"type": "set_parameters", "values": {"plates": 1}}])
    self.assertEqual(len(z.operations), len(y.operations))  # detached: not regenerated
    self.assertTrue(any("detached" in n for n in notes))

  def test_regeneration_keeps_assignments(self):
    lab = LAB_TEMPLATES["absorbance_workcell"][1]("lab_a")
    x = self.x.model_copy(update={"lab_id": "lab_a"})
    x, _ = apply_changes(x, [{"type": "auto_assign"}], ApplyContext(layout=lab, definitions=DEFS))
    y, _ = apply_changes(x, [{"type": "set_parameters", "values": {"incubation_min": 30}}])
    self.assertEqual(y.role("reader").assigned_instance, "plate_reader")
    self.assertEqual(y.operation("p2_incubate").parameters["duration_s"], 1800)

  def test_set_lab_clears_assignments(self):
    x = self.x.model_copy(update={"instruments": [r.model_copy(update={"assigned_instance": "foo"}) for r in self.x.instruments]})
    y, notes = apply_changes(x, [{"type": "set_lab", "lab_id": "lab_b"}])
    self.assertTrue(all(r.assigned_instance is None for r in y.instruments))


class TestStore(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.root = Path(self.tmp.name)
    self.store = ExperimentStore(self.root)
    self.twin = TwinStore(self.root)
    self.lab = self.twin.create_lab(LAB_TEMPLATES["absorbance_workcell"][1]("lab_a"))

  def tearDown(self):
    self.tmp.cleanup()

  def test_versions_are_immutable_and_history_is_kept(self):
    x = service.create_from_template(self.store, ABSORBANCE.id, "A", lab_id="lab_a", twin=self.twin)
    self.assertEqual(x.version, 1)
    self.assertTrue(service.validate(x, self.twin).ok)
    v1 = (self.root / "experiments" / x.id / "v000001.json").read_text()
    y, entries, _ = service.commit_changes(self.store, x.id, 1, [{"type": "set_parameters", "values": {"plates": 1}}], twin=self.twin)
    self.assertEqual(y.version, 2)
    self.assertEqual((self.root / "experiments" / x.id / "v000001.json").read_text(), v1)
    self.assertEqual(self.store.get(x.id, 1).protocol.parameter("plates").value, 2)
    with self.assertRaises(Conflict):  # stale base version
      service.commit_changes(self.store, x.id, 1, [{"type": "set_metadata", "name": "B"}])
    z = service.revert(self.store, x.id, 1, 2)
    self.assertEqual((z.version, len(z.operations)), (3, len(x.operations)))
    self.assertEqual([h.version for h in self.store.history(x.id)], [1, 2, 3])
    self.assertIn("reverted", self.store.history(x.id)[-1].summary)

  def test_no_op_change_makes_no_version(self):
    x = service.create_from_template(self.store, ABSORBANCE.id, "A")
    y, entries, _ = service.commit_changes(self.store, x.id, 1, [{"type": "set_metadata", "name": "A"}])
    self.assertEqual((y.version, entries), (1, []))


if __name__ == "__main__":
  unittest.main()
