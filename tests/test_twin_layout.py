import importlib
import json
import tempfile
import unittest
from pathlib import Path

from pydantic import ValidationError

from labsim.twin import (
  BUILTIN_DEFINITIONS,
  TEMPLATES,
  Conflict,
  Dimensions,
  InstrumentDefinition,
  InstrumentInstance,
  LabLayout,
  NotFound,
  Pose,
  TwinStore,
  Workspace,
  find_free_pose,
  next_instance_id,
  validate_layout,
)
from labsim.twin.models import upgrade_layout

DEFS = {d.id: d for d in BUILTIN_DEFINITIONS}


def inst(iid, definition, x, y, z=0.0, rot=0.0, **kwargs) -> InstrumentInstance:
  return InstrumentInstance(
    id=iid, definition_id=definition, name=iid,
    pose=Pose(x_mm=x, y_mm=y, z_mm=z, rotation_deg=rot), **kwargs,
  )


def lab(*instruments, **workspace) -> LabLayout:
  return LabLayout(id="test", name="Test", workspace=Workspace(**workspace),
                   instruments=list(instruments))


def codes(report):
  return sorted(i.code for i in report.issues)


class TestModels(unittest.TestCase):
  def test_rotation_is_normalized(self):
    self.assertEqual(Pose(x_mm=0, y_mm=0, rotation_deg=-90).rotation_deg, 270)
    self.assertEqual(Pose(x_mm=0, y_mm=0, rotation_deg=720).rotation_deg, 0)

  def test_rejects_bad_values(self):
    with self.assertRaises(ValidationError):
      Dimensions(width_mm=0, depth_mm=1, height_mm=1)
    with self.assertRaises(ValidationError):
      Pose(x_mm=0, y_mm=0, z_mm=-5)
    with self.assertRaises(ValidationError):
      inst("Bad Id", "robot_arm", 0, 0)
    with self.assertRaises(ValidationError):
      InstrumentDefinition(id="x", name="x", category="custom", supported_operations=["teleport"],
                           dimensions=Dimensions(width_mm=1, depth_mm=1, height_mm=1))

  def test_duplicate_instance_ids_rejected(self):
    with self.assertRaises(ValidationError):
      lab(inst("a", "robot_arm", 500, 500), inst("a", "robot_arm", 1500, 500))

  def test_unknown_fields_rejected(self):
    data = json.loads(lab().model_dump_json())
    data["colour"] = "red"
    with self.assertRaises(ValidationError):
      LabLayout.model_validate(data)

  def test_json_round_trip(self):
    original = TEMPLATES["cell_assay_cell"][1]("lab_x")
    self.assertEqual(LabLayout.model_validate_json(original.model_dump_json()), original)

  def test_newer_schema_version_refused(self):
    with self.assertRaises(ValueError):
      upgrade_layout({"schema_version": 99})

  def test_instance_dimension_override(self):
    i = inst("r", "plate_reader_multimode", 0, 0,
             dimensions=Dimensions(width_mm=1, depth_mm=2, height_mm=3))
    self.assertEqual(i.effective_dimensions(DEFS["plate_reader_multimode"]).height_mm, 3)


class TestLibrary(unittest.TestCase):
  def test_every_category_has_an_instrument(self):
    from labsim.twin import Category
    self.assertEqual({d.category for d in BUILTIN_DEFINITIONS}, set(Category))

  def test_builtin_values_are_marked_as_estimates(self):
    self.assertTrue(all(d.data_source == "estimate" and d.builtin for d in BUILTIN_DEFINITIONS))

  def test_pylabrobot_bindings_import(self):
    for d in BUILTIN_DEFINITIONS:
      if d.plr is None:
        continue
      for path in (d.plr.frontend, d.plr.simulation_backend, d.plr.hardware_backend):
        if path:
          module, _, name = path.rpartition(".")
          self.assertTrue(hasattr(importlib.import_module(module), name), path)

  def test_templates_are_valid(self):
    for key, (_, build) in TEMPLATES.items():
      report = validate_layout(build("lab_t"), DEFS)
      self.assertEqual(report.issues, [], key)


class TestValidation(unittest.TestCase):
  def test_collision(self):
    report = validate_layout(lab(inst("a", "plate_centrifuge", 1000, 1000),
                                 inst("b", "plate_centrifuge", 1300, 1000)), DEFS)
    self.assertFalse(report.ok)
    self.assertEqual(codes(report), ["collision"])
    self.assertEqual(report.issues[0].details["horizontal_overlap_mm"], 200)

  def test_rotation_matters(self):
    # 1750 mm wide liquid handler next to a reader: fine unrotated, collides when turned 90 deg.
    a = inst("lh", "liquid_handler_96", 1500, 1500)
    b = inst("r", "plate_reader_multimode", 1500, 2300)
    self.assertTrue(validate_layout(lab(a, b), DEFS).ok)
    a.pose = Pose(x_mm=1500, y_mm=1500, rotation_deg=90)
    self.assertEqual(codes(validate_layout(lab(a, b), DEFS)), ["collision"])

  def test_out_of_bounds_and_ceiling(self):
    report = validate_layout(lab(inst("a", "fridge_4c", 100, 3000), height_mm=1500), DEFS)
    self.assertEqual(codes(report), ["out_of_bounds"])
    self.assertIn("past x = 0", report.issues[0].message)
    self.assertIn("ceiling", report.issues[0].message)

  def test_instrument_on_bench_is_supported_not_colliding(self):
    report = validate_layout(lab(inst("bench", "bench_1500", 1000, 1000),
                                 inst("r", "plate_reader_multimode", 1000, 1000, z=900)), DEFS)
    self.assertEqual(report.issues, [])
    self.assertEqual(report.supports, {"bench": ["r"]})

  def test_floating_instrument_warns(self):
    report = validate_layout(lab(inst("r", "plate_reader_multimode", 1000, 1000, z=500)), DEFS)
    self.assertTrue(report.ok)  # a warning, not an error
    self.assertEqual(codes(report), ["unsupported"])

  def test_clearance_warning(self):
    # Readers 450 wide: centres 470 apart leaves 20 mm, under the 50 mm default.
    report = validate_layout(lab(inst("a", "plate_reader_multimode", 1000, 1000),
                                 inst("b", "plate_reader_multimode", 1470, 1000)), DEFS)
    self.assertEqual(codes(report), ["clearance"])
    self.assertEqual(report.issues[0].details["clearance_mm"], 20)
    report = validate_layout(lab(inst("a", "plate_reader_multimode", 1000, 1000),
                                 inst("b", "plate_reader_multimode", 1470, 1000),
                                 min_clearance_mm=0), DEFS)
    self.assertEqual(report.issues, [])

  def test_furniture_may_touch(self):
    report = validate_layout(lab(inst("b1", "bench_1500", 1000, 1000),
                                 inst("b2", "bench_1500", 2500, 1000)), DEFS)
    self.assertEqual(report.issues, [])

  def test_unknown_definition(self):
    report = validate_layout(lab(inst("a", "warp_drive", 500, 500)), DEFS)
    self.assertEqual(codes(report), ["unknown_definition"])


class TestPlacement(unittest.TestCase):
  def test_free_pose_avoids_everything(self):
    layout = TEMPLATES["cell_assay_cell"][1]("lab_t")
    for definition_id in ("plate_centrifuge", "fridge_4c", "bench_2000"):
      pose = find_free_pose(layout, DEFS, DEFS[definition_id])
      self.assertIsNotNone(pose)
      layout.instruments.append(InstrumentInstance(
        id=next_instance_id(layout, definition_id), definition_id=definition_id,
        name=definition_id, pose=pose))
      self.assertEqual(validate_layout(layout, DEFS).issues, [], definition_id)

  def test_free_pose_is_deterministic_and_nearest(self):
    layout = lab(width_mm=3000, depth_mm=3000)
    pose = find_free_pose(layout, DEFS, DEFS["robot_arm"], near=Pose(x_mm=777, y_mm=420))
    self.assertEqual((pose.x_mm, pose.y_mm), (800, 400))

  def test_no_room(self):
    self.assertIsNone(find_free_pose(lab(width_mm=500, depth_mm=500), DEFS, DEFS["fridge_4c"]))

  def test_next_instance_id(self):
    layout = lab(inst("robot_arm_1", "robot_arm", 500, 500))
    self.assertEqual(next_instance_id(layout, "robot_arm"), "robot_arm_2")


class TestStore(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.store = TwinStore(Path(self.tmp.name))

  def tearDown(self):
    self.tmp.cleanup()

  def test_create_save_reload(self):
    created = self.store.create_lab(TEMPLATES["absorbance_workcell"][1]("lab_a"))
    self.assertEqual(created.revision, 1)
    created.instruments[1].pose = Pose(x_mm=1200, y_mm=600, z_mm=900)
    saved = self.store.save_lab(created)
    self.assertEqual(saved.revision, 2)
    reloaded = self.store.get_lab("lab_a")
    self.assertEqual(reloaded, saved)
    self.assertEqual(reloaded.instruments[1].pose.x_mm, 1200)
    self.assertEqual([s.id for s in self.store.list_labs()], ["lab_a"])

  def test_stale_revision_is_a_conflict(self):
    created = self.store.create_lab(TEMPLATES["blank"][1]("lab_b"))
    self.store.save_lab(created)  # someone else saves revision 2
    with self.assertRaises(Conflict):
      self.store.save_lab(created)  # still holding revision 1

  def test_no_partial_files_left(self):
    self.store.create_lab(TEMPLATES["blank"][1]("lab_c"))
    self.assertEqual([p.name for p in (Path(self.tmp.name) / "labs").iterdir()], ["lab_c.json"])

  def test_missing_lab(self):
    with self.assertRaises(NotFound):
      self.store.get_lab("lab_nope")

  def test_custom_definitions(self):
    custom = InstrumentDefinition(
      id="acoustic", name="Acoustic dispenser", category="liquid_handling",
      dimensions=Dimensions(width_mm=700, depth_mm=800, height_mm=650),
      supported_operations=["dispense"],
    )
    self.store.save_definition(custom, create=True)
    self.assertIn("acoustic", self.store.definitions())
    with self.assertRaises(Conflict):
      self.store.save_definition(custom, create=True)
    with self.assertRaises(Conflict):  # built-ins are read-only
      self.store.save_definition(DEFS["robot_arm"].model_copy(), create=False)
    layout = lab(inst("a", "acoustic", 1000, 1000))
    self.store.create_lab(layout)
    with self.assertRaises(Conflict):  # in use
      self.store.delete_definition("acoustic")
    self.store.delete_lab("test")
    self.store.delete_definition("acoustic")
    self.assertNotIn("acoustic", self.store.definitions())


if __name__ == "__main__":
  unittest.main()
