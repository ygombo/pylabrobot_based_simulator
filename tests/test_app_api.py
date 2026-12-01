import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from labsim.app import create_app


class TestApi(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.client = TestClient(create_app(Path(self.tmp.name)))

  def tearDown(self):
    self.tmp.cleanup()

  def first_lab(self, name_prefix="Absorbance"):
    labs = self.client.get("/api/labs").json()
    summary = next(l for l in labs if l["name"].startswith(name_prefix))
    return self.client.get(f"/api/labs/{summary['id']}").json()

  def test_seeds_template_labs_and_serves_ui(self):
    names = sorted(l["name"] for l in self.client.get("/api/labs").json())
    self.assertEqual(names, ["Absorbance assay workcell", "Cell-based assay cell"])
    page = self.client.get("/")
    self.assertEqual(page.status_code, 200)
    self.assertIn("importmap", page.text)
    self.assertEqual(self.client.get("/static/vendor/three/three.module.js").status_code, 200)

  def test_meta_and_definitions(self):
    meta = self.client.get("/api/meta").json()
    self.assertIn("incubate", meta["operations"])
    self.assertEqual(meta["units"]["length"], "mm")
    definitions = self.client.get("/api/definitions").json()
    self.assertTrue(any(d["id"] == "liquid_handler_8ch" for d in definitions))
    self.assertIn("properties", self.client.get("/api/schema/lab").json())

  def test_edit_validate_save_reload(self):
    lab = self.first_lab()
    reader = next(i for i in lab["instruments"] if i["id"] == "plate_reader")
    reader["pose"]["x_mm"] = 1875  # onto the heater-shaker
    report = self.client.post("/api/layout/validate", json=lab).json()
    self.assertFalse(report["ok"])
    self.assertIn("collision", [i["code"] for i in report["issues"]])

    response = self.client.put(f"/api/labs/{lab['id']}", json=lab)
    self.assertEqual(response.status_code, 200)  # saving a layout with problems is allowed
    body = response.json()
    self.assertEqual(body["lab"]["revision"], 2)
    self.assertFalse(body["validation"]["ok"])
    reloaded = self.client.get(f"/api/labs/{lab['id']}").json()
    self.assertEqual(next(i for i in reloaded["instruments"] if i["id"] == "plate_reader")["pose"]["x_mm"], 1875)

    # The editor that still holds revision 1 is refused.
    stale = self.client.put(f"/api/labs/{lab['id']}", json=lab)
    self.assertEqual(stale.status_code, 409)

  def test_schema_errors_are_rejected(self):
    lab = self.first_lab()
    lab["instruments"][0]["pose"]["z_mm"] = -10
    self.assertEqual(self.client.put(f"/api/labs/{lab['id']}", json=lab).status_code, 422)
    self.assertEqual(self.client.post("/api/layout/validate", json={"id": "x"}).status_code, 422)

  def test_measure_and_place(self):
    lab = self.first_lab()
    m = self.client.post("/api/layout/measure",
                         json={"lab": lab, "a": "heater_shaker", "b": "plate_reader"}).json()
    self.assertAlmostEqual(m["horizontal_clearance_mm"], 50)
    placed = self.client.post("/api/layout/place",
                              json={"lab": lab, "definition_id": "plate_centrifuge"}).json()
    self.assertEqual(placed["instance_id"], "plate_centrifuge_1")
    lab["instruments"].append({"id": placed["instance_id"], "definition_id": "plate_centrifuge",
                               "name": "Centrifuge", "pose": placed["pose"]})
    self.assertEqual(self.client.post("/api/layout/validate", json=lab).json()["issues"], [])

  def test_create_delete_lab(self):
    created = self.client.post("/api/labs", json={"name": "Empty", "template": "blank"})
    self.assertEqual(created.status_code, 201)
    lab_id = created.json()["id"]
    self.assertEqual(self.client.delete(f"/api/labs/{lab_id}").status_code, 204)
    self.assertEqual(self.client.get(f"/api/labs/{lab_id}").status_code, 404)
    self.assertEqual(self.client.post("/api/labs", json={"name": "x", "template": "nope"}).status_code, 400)

  def test_export_import_with_custom_definition(self):
    definition = {
      "id": "acoustic", "name": "Acoustic dispenser", "category": "liquid_handling",
      "dimensions": {"width_mm": 700, "depth_mm": 800, "height_mm": 650},
    }
    self.assertEqual(self.client.post("/api/definitions", json=definition).status_code, 201)
    self.assertEqual(self.client.post("/api/definitions", json=definition).status_code, 409)
    lab = self.first_lab()
    lab["instruments"].append({"id": "acoustic_1", "definition_id": "acoustic", "name": "Echo",
                               "pose": {"x_mm": 1500, "y_mm": 1900}})
    self.client.put(f"/api/labs/{lab['id']}", json=lab)
    package = self.client.get(f"/api/labs/{lab['id']}/export").json()
    self.assertEqual([d["id"] for d in package["definitions"]], ["acoustic"])

    # Import into a fresh installation: the custom definition travels with the layout.
    with tempfile.TemporaryDirectory() as other:
      client = TestClient(create_app(Path(other), seed=False))
      imported = client.post("/api/labs/import", json=package)
      self.assertEqual(imported.status_code, 201)
      self.assertNotEqual(imported.json()["id"], lab["id"])
      self.assertEqual(len(imported.json()["instruments"]), 5)
      self.assertEqual(client.get("/api/definitions/acoustic").status_code, 200)
      report = client.post("/api/layout/validate", json=imported.json()).json()
      self.assertNotIn("unknown_definition", [i["code"] for i in report["issues"]])

    # Built-in and in-use definitions cannot be deleted.
    self.assertEqual(self.client.delete("/api/definitions/robot_arm").status_code, 409)
    self.assertEqual(self.client.delete("/api/definitions/acoustic").status_code, 409)

  def test_import_rejects_garbage(self):
    self.assertEqual(self.client.post("/api/labs/import", json={"layout": {"id": 3}}).status_code, 422)


class TestExperimentApi(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.client = TestClient(create_app(Path(self.tmp.name)))

  def tearDown(self):
    self.tmp.cleanup()

  def seeded(self, template):
    summary = next(e for e in self.client.get("/api/experiments").json() if e["template"] == template)
    return self.client.get(f"/api/experiments/{summary['id']}").json()

  def change(self, experiment_id, base, changes, **kw):
    return self.client.post(f"/api/experiments/{experiment_id}/changes",
                            json={"base_version": base, "changes": changes, **kw})

  def test_seeded_experiments_are_bound_and_assigned(self):
    view = self.seeded("absorbance_standard_curve")
    self.assertTrue(view["validation"]["ok"], view["validation"]["issues"])
    roles = {r["id"]: r["assigned_instance"] for r in view["experiment"]["instruments"]}
    self.assertEqual(roles["incubation"], "heater_shaker")
    fluo = self.seeded("fluorescence_incubation_assay")
    self.assertFalse(fluo["validation"]["ok"])
    self.assertEqual(roles_of(fluo)["plate_mover"], "robot_arm")

  def test_templates_and_schema(self):
    templates = {t["id"]: t for t in self.client.get("/api/protocol-templates").json()}
    excitation = next(p for p in templates["fluorescence_incubation_assay"]["parameters"] if p["name"] == "excitation_nm")
    self.assertTrue(excitation["required"])
    self.assertIn("operations", self.client.get("/api/schema/experiment").json()["properties"])

  def test_preview_then_apply_then_revert(self):
    view = self.seeded("fluorescence_incubation_assay")
    xid = view["experiment"]["id"]
    values = [{"type": "set_parameters", "values": {"excitation_nm": 485, "emission_nm": 528}}]
    preview = self.change(xid, 1, values, preview=True).json()
    self.assertFalse(preview["applied"])
    self.assertTrue(preview["validation"]["ok"])
    self.assertEqual(self.client.get(f"/api/experiments/{xid}").json()["experiment"]["version"], 1)

    applied = self.change(xid, 1, values, source="ai_recommendation").json()
    self.assertTrue(applied["applied"])
    self.assertEqual(applied["experiment"]["version"], 2)
    self.assertIn("ai_recommendation", [i["code"] for i in applied["validation"]["issues"]])
    params = {p["name"]: p["source"] for p in applied["experiment"]["protocol"]["parameters"]}
    self.assertEqual(params["excitation_nm"], "ai_recommendation")  # not "user", whatever the change said
    sneaky = self.change(xid, 2, [{"type": "set_metadata", "validation_status": "validated"}], source="ai_recommendation")
    self.assertEqual(sneaky.status_code, 422)

    self.assertEqual(self.change(xid, 1, [{"type": "set_metadata", "name": "late"}]).status_code, 409)
    rejected = self.change(xid, 2, [{"type": "update_operation", "id": "p1_read", "fields": {"dependencies": ["p1_return"]}}])
    self.assertEqual(rejected.status_code, 422)
    self.assertEqual(rejected.json()["detail"]["issues"][0]["code"], "circular_dependency")

    reverted = self.client.post(f"/api/experiments/{xid}/revert", json={"to_version": 1, "base_version": 2}).json()
    self.assertEqual(reverted["experiment"]["version"], 3)
    self.assertFalse(reverted["validation"]["ok"])
    history = self.client.get(f"/api/experiments/{xid}/history").json()
    self.assertEqual([(h["version"], h["source"]) for h in history][1], (2, "ai_recommendation"))
    old = self.client.get(f"/api/experiments/{xid}", params={"version": 2}).json()["experiment"]
    self.assertEqual(old["version"], 2)

  def test_create_in_a_lab_without_the_right_instruments(self):
    labs = {l["name"]: l["id"] for l in self.client.get("/api/labs").json()}
    created = self.client.post("/api/experiments", json={
      "name": "Fluo in the small workcell", "template": "fluorescence_incubation_assay",
      "parameters": {"excitation_nm": 485, "emission_nm": 528}, "lab_id": labs["Absorbance assay workcell"]})
    self.assertEqual(created.status_code, 201)
    issues = created.json()["validation"]["issues"]
    unassigned = [i for i in issues if i["code"] == "unassigned_role"]
    self.assertEqual(len(unassigned), 1)
    self.assertIn("co2_control", unassigned[0]["message"])
    bad = self.client.post("/api/experiments", json={"name": "x", "template": "absorbance_standard_curve",
                                                     "parameters": {"plate_count": 2}})
    self.assertEqual(bad.status_code, 422)

  def test_lab_changes_show_up_in_experiment_validation(self):
    view = self.seeded("absorbance_standard_curve")
    lab = self.client.get(f"/api/labs/{view['experiment']['lab_id']}").json()
    lab["instruments"] = [i for i in lab["instruments"] if i["id"] != "plate_reader"]
    self.client.put(f"/api/labs/{lab['id']}", json=lab)
    again = self.client.get(f"/api/experiments/{view['experiment']['id']}").json()
    self.assertIn("unknown_instrument", [i["code"] for i in again["validation"]["issues"]])

  def test_export_import(self):
    view = self.seeded("absorbance_standard_curve")
    package = self.client.get(f"/api/experiments/{view['experiment']['id']}/export").json()
    self.assertEqual(package["format"], "labsim.experiment")
    imported = self.client.post("/api/experiments/import", json=package)
    self.assertEqual(imported.status_code, 201)
    self.assertNotEqual(imported.json()["experiment"]["id"], view["experiment"]["id"])
    self.assertEqual(imported.json()["experiment"]["version"], 1)
    package["experiment"]["operations"][1]["dependencies"] = ["p1_return"]
    self.assertEqual(self.client.post("/api/experiments/import", json=package).status_code, 422)
    self.assertEqual(self.client.post("/api/experiments/import", json={"id": "x"}).status_code, 422)


def roles_of(view):
  return {r["id"]: r["assigned_instance"] for r in view["experiment"]["instruments"]}


if __name__ == "__main__":
  unittest.main()
