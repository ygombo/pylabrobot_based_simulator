"""Designing experiments from a broad description: protocols written step by step, labs built for
them, the planner's preview, conversations on the Design page, and Build & run."""

import json
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from labsim.ai import Assistant, AssistantOutput, Completion, ProposalStore
from labsim.ai.context import _design_example
from labsim.app import create_app
from labsim.ir import ExperimentStore
from labsim.twin import TwinStore
from labsim.twin.builder import LabRequestError, build_lab
from labsim.twin.library import BUILTIN_DEFINITIONS
from labsim.twin.templates import TEMPLATES as LAB_TEMPLATES
from labsim.twin.validation import validate_layout

DEFS = {d.id: d for d in BUILTIN_DEFINITIONS}


def output(**kw) -> AssistantOutput:
  base = dict(intent="answer", reply="ok", new_experiment=None, design=None, new_lab=None, parameter_updates=[],
              other_changes=[], missing_information=[], assumptions=[], suggested_objective=None, scenario=None)
  return AssistantOutput.model_validate({**base, **kw})


def washed_design() -> dict:
  """The prompt's example plus a plate wash on a washer: a step type with no detailed model."""
  data = json.loads(_design_example())
  data["instruments"].append({"id": "washer", "name": "Plate washer", "capabilities": ["plate_wash"]})
  ops = data["operations"]
  i = next(k for k, o in enumerate(ops) if o["id"] == "p1_move_to_reader")
  ops[i]["dependencies"] = ["p1_wash_out"]
  ops[i:i] = [
    {"id": "p1_to_washer", "type": "move_labware", "description": "Move plate to the washer", "instrument": "plate_mover",
     "parameters": {"labware": "assay1", "destination": "washer"}, "inputs": ["assay1"], "dependencies": ["p1_incubate"], "group": "P1"},
    {"id": "p1_wash", "type": "wash", "description": "Wash 3 times", "instrument": "washer",
     "parameters": {"labware": "assay1", "cycles": 3, "volume_ul": 300}, "inputs": ["assay1"], "outputs": ["assay1"],
     "dependencies": ["p1_to_washer"], "group": "P1"},
    {"id": "p1_wash_out", "type": "move_labware", "description": "Take the plate out of the washer", "instrument": "plate_mover",
     "parameters": {"labware": "assay1", "destination": "home"}, "inputs": ["assay1"], "dependencies": ["p1_wash"], "group": "P1"},
  ]
  return data


def design(data, name="Designed assay", lab_id=None, new_lab=None, reply="Here is a draft."):
  return output(intent="design_experiment", reply=reply,
                design={"name": name, "lab_id": lab_id, "experiment_json": json.dumps(data)},
                new_lab=new_lab, assumptions=["20000 1/(M*cm) absorptivity"],
                missing_information=["Which dye concentration do you need?"])


class Scripted:
  model = "scripted"

  def __init__(self, *outputs):
    self.outputs, self.calls = list(outputs), []

  def complete(self, system, user):
    self.calls.append((system, user))
    return Completion(output=self.outputs.pop(0), model="scripted", usage={"input_tokens": 1, "output_tokens": 1})


class DesignCase(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    root = Path(self.tmp.name)
    self.twin = TwinStore(root)
    self.twin.create_lab(LAB_TEMPLATES["absorbance_workcell"][1]("lab_abs"))
    self.store = ExperimentStore(root)
    self.proposals = ProposalStore(root)

  def tearDown(self):
    self.tmp.cleanup()

  def assistant(self, *outputs):
    backend = Scripted(*outputs)
    return Assistant(backend, self.twin, self.store, self.proposals), backend


class TestBuildLab(unittest.TestCase):
  def test_layouts_are_valid_and_deterministic(self):
    for ids in (["liquid_handler_8ch", "plate_washer", "incubator_co2", "plate_reader_multimode"],
                ["liquid_handler_96", "heater_shaker", "heater_shaker", "robot_arm", "incubator_co2", "fridge_4c", "plate_sealer"],
                ["plate_reader_absorbance"]):
      with self.subTest(ids=ids):
        lab, notes = build_lab("lab_t", "Test", ids, DEFS)
        self.assertEqual(notes, [])
        report = validate_layout(lab, DEFS)
        self.assertFalse([i for i in report.issues if i.severity.value == "error"], report.issues)
        placed = [i.definition_id for i in lab.instruments if not i.id.startswith("bench_")]
        self.assertEqual(sorted(placed), sorted(ids))
        self.assertEqual(len({i.id for i in lab.instruments}), len(lab.instruments))
        self.assertEqual(lab, build_lab("lab_t", "Test", ids, DEFS)[0])

  def test_bench_instruments_face_a_robot_arm(self):
    lab, _ = build_lab("lab_t", "Test", ["liquid_handler_96", "robot_arm", "incubator_co2"], DEFS)
    by_def = {i.definition_id: i for i in lab.instruments}
    self.assertEqual(by_def["liquid_handler_96"].pose.z_mm, 900)
    self.assertEqual(by_def["liquid_handler_96"].pose.rotation_deg, 180)
    self.assertEqual(by_def["incubator_co2"].pose.z_mm, 0)
    bench = next(i for i in lab.instruments if i.id == "bench_1")
    self.assertGreater(bench.dimensions.width_mm, 2000)  # lengthened for the 1.75 m liquid handler

  def test_bad_requests(self):
    with self.assertRaises(LabRequestError):
      build_lab("lab_t", "Test", ["time_machine"], DEFS)
    with self.assertRaises(LabRequestError):
      build_lab("lab_t", "Test", ["bench_2000"], DEFS)


class TestDesign(DesignCase):
  def test_a_design_in_an_existing_lab_is_validated_and_planned(self):
    assistant, _ = self.assistant(design(json.loads(_design_example()), lab_id="lab_abs"))
    p = assistant.propose("Absorbance curve of my dye on one plate")
    self.assertEqual((p.status, p.kind, p.designed, p.attempts), ("pending", "create", True, 1))
    self.assertTrue(p.validation.ok, [i.message for i in p.validation.issues if i.severity.value == "error"])
    self.assertTrue(p.preview["complete"])
    self.assertGreater(p.preview["makespan_s"], 300)
    self.assertEqual(p.preview["groups"], 2)  # P1 and the shared set-up
    candidate = p.candidate
    self.assertTrue(candidate["protocol"]["detached"])
    self.assertTrue(all(o["estimated_duration_s"] is not None for o in candidate["operations"]))
    self.assertTrue(all(o["source"] == "ai_recommendation" for o in candidate["operations"]))
    self.assertTrue(all(r["assigned_instance"] for r in candidate["instruments"]))
    _, x = assistant.apply(p.id)
    self.assertEqual((x.lab_id, x.version, len(x.operations)), ("lab_abs", 1, len(candidate["operations"])))

  def test_a_new_lab_is_built_for_instruments_no_lab_has(self):
    lab = {"name": "Wash and read cell", "instruments": ["liquid_handler_8ch", "heater_shaker", "plate_washer", "plate_reader_absorbance"]}
    assistant, _ = self.assistant(design(washed_design(), new_lab=lab))
    p = assistant.propose("Read my dye after washing, with a washer")
    self.assertTrue(p.validation.ok, [i.message for i in p.validation.issues if i.severity.value == "error"])
    self.assertIsNotNone(p.lab)
    self.assertEqual(self.twin.list_labs().__len__(), 1)  # nothing is stored before acceptance
    washer = next(r for r in p.candidate["instruments"] if r["id"] == "washer")
    self.assertEqual(washer["assigned_instance"], "plate_washer")
    wash = next(o for o in p.candidate["operations"] if o["id"] == "p1_wash")
    self.assertEqual(wash["estimated_duration_s"], 90.0)  # the washer's typical time
    proposal, x = assistant.apply(p.id)
    self.assertEqual(x.lab_id, proposal.applied_lab_id)
    self.assertEqual(self.twin.get_lab(x.lab_id).name, "Wash and read cell")

  def test_an_invalid_design_goes_back_to_the_model_with_the_apps_errors(self):
    broken = json.loads(_design_example())
    broken["operations"][1]["parameters"]["source"]["labware"] = "nowhere"
    assistant, backend = self.assistant(design(broken, lab_id="lab_abs"), design(json.loads(_design_example()), lab_id="lab_abs"))
    p = assistant.propose("Absorbance curve")
    self.assertEqual((p.status, p.attempts, len(p.errors)), ("pending", 2, 1))
    self.assertIn("nowhere", backend.calls[1][1])
    self.assertTrue(p.validation.ok)

  def test_a_design_that_never_validates_is_shown_with_its_errors(self):
    short = json.loads(_design_example())
    next(r for r in short["resources"] if r["id"] == "dye")["volume_ul_per_well"] = 30.0  # not enough dye
    assistant, backend = self.assistant(*(design(short, lab_id="lab_abs") for _ in range(3)))
    p = assistant.propose("Absorbance curve")
    self.assertEqual((p.status, p.attempts, len(backend.calls)), ("pending", 3, 3))
    self.assertFalse(p.validation.ok)
    self.assertIsNone(p.preview)

  def test_an_inconsistent_design_fails_after_three_attempts(self):
    broken = json.loads(_design_example())
    broken["operations"][1]["parameters"]["source"]["labware"] = "nowhere"
    assistant, backend = self.assistant(*(design(broken, lab_id="lab_abs") for _ in range(3)))
    p = assistant.propose("Absorbance curve")
    self.assertEqual((p.status, p.attempts), ("failed", 3))
    self.assertIn("nowhere", p.errors[0])

  def test_unknown_instruments_for_a_new_lab_are_refused(self):
    bad = design(json.loads(_design_example()), new_lab={"name": "x", "instruments": ["flux_capacitor"]})
    good = design(json.loads(_design_example()), lab_id="lab_abs")
    assistant, backend = self.assistant(bad, good)
    p = assistant.propose("Absorbance curve")
    self.assertIn("flux_capacitor", backend.calls[1][1])
    self.assertIsNone(p.lab)

  def test_the_prompt_lists_the_instrument_library_and_the_design_reference(self):
    assistant, backend = self.assistant(output(intent="clarify", reply="What would you like to measure?"))
    assistant.propose("Run something")
    system, user = backend.calls[0]
    self.assertIn("Design reference", system)
    self.assertIn("plate_washer: Microplate washer", user)
    json.loads(_design_example())  # the example in the prompt is valid JSON


class TestConversation(DesignCase):
  def test_a_revised_draft_replaces_the_one_before(self):
    first = design(json.loads(_design_example()), lab_id="lab_abs")
    second = design(json.loads(_design_example()), name="Revised assay", lab_id="lab_abs", reply="Now read at 600 nm.")
    assistant, backend = self.assistant(first, second)
    a = assistant.propose("Absorbance curve of my dye", thread_id="thr_abc123")
    b = assistant.propose("Read it at 600 nm instead", thread_id="thr_abc123")
    self.assertEqual(self.proposals.get(a.id).status, "superseded")
    self.assertEqual(b.status, "pending")
    user = backend.calls[1][1]
    self.assertIn("Draft under discussion", user)
    self.assertIn("Absorbance curve of my dye", user)  # the conversation so far
    self.assertEqual([p.id for p in self.proposals.list(thread_id="thr_abc123")], [a.id, b.id])

  def test_after_creation_the_conversation_continues_on_the_experiment(self):
    first = design(json.loads(_design_example()), lab_id="lab_abs")
    change = output(intent="modify_experiment", reply="Longer read.",
                    other_changes=[{"summary": "longer read", "change_json": json.dumps(
                      {"type": "update_operation", "id": "p1_read", "fields": {"estimated_duration_s": 600}})}])
    assistant, backend = self.assistant(first, change)
    a = assistant.propose("Absorbance curve", thread_id="thr_abc123")
    _, x = assistant.apply(a.id)
    b = assistant.propose("Make the read take ten minutes", experiment_id=x.id, thread_id="thr_abc123")
    self.assertEqual(b.kind, "modify")
    self.assertGreater(b.preview["makespan_s"], b.preview["before_s"])
    self.assertIn("Absorbance curve", backend.calls[1][1])


class TestBuildAndRun(unittest.TestCase):
  def test_build_and_run_stores_the_schedule_and_starts_a_simulation(self):
    with tempfile.TemporaryDirectory() as tmp:
      backend = Scripted(design(json.loads(_design_example()), lab_id=None))
      app = create_app(Path(tmp), assistant_backend=backend)
      with TestClient(app) as client:
        lab_id = next(l["id"] for l in client.get("/api/labs").json() if l["name"].startswith("Absorbance"))
        p = client.post("/api/assistant/proposals", json={"prompt": "A dye curve", "lab_id": lab_id, "thread_id": "thr_abc123"}).json()
        self.assertEqual((p["status"], p["thread_id"]), ("pending", "thr_abc123"))
        result = client.post(f"/api/assistant/proposals/{p['id']}/apply", json={"run": True, "speed": None}).json()
        self.assertIsNone(result["run_error"])
        x = result["experiment"]
        self.assertEqual(x["version"], 2)  # created, then the planner's schedule stored
        self.assertIsNotNone(x["schedule"])
        run_id = result["run"]["id"]
        self.assertEqual(client.get(f"/api/assistant/proposals/{p['id']}").json()["run_id"], run_id)
        for _ in range(200):
          info = client.get(f"/api/runs/{run_id}").json()["info"]
          if info["status"] != "running":
            break
          time.sleep(0.1)
        self.assertEqual(info["status"], "completed")
        listed = client.get("/api/assistant/proposals", params={"thread_id": "thr_abc123"}).json()
        self.assertEqual([q["id"] for q in listed], [p["id"]])


if __name__ == "__main__":
  unittest.main()
