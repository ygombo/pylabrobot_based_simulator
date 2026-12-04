"""End to end: one journey through every module, over HTTP and the command line, on a fresh data
directory. Lab design -> assistant -> Experiment IR -> workflow -> plan -> recorded run -> saved
results -> playback -> export/import -> what-if (suggested and AI scenarios, simulated) -> an
injected failure -> recording comparison -> the CLI tools -> `labsim check`. Plus the checker
itself, on damaged data."""

import contextlib
import io
import json
import pathlib
import shutil
import tempfile
import time
import unittest
import zipfile

from fastapi.testclient import TestClient

from labsim.__main__ import main as labsim_main
from labsim.ai import AssistantOutput, Completion
from labsim.app import create_app
from labsim.check import check_data_dir

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "compat"


def out(**kw) -> AssistantOutput:
  base = dict(intent="answer", reply="ok", new_experiment=None, design=None, new_lab=None, parameter_updates=[], other_changes=[],
              missing_information=[], assumptions=[], suggested_objective=None, scenario=None)
  return AssistantOutput.model_validate({**base, **kw})


class Scripted:
  model = "scripted"

  def __init__(self):
    self.outputs = []

  def complete(self, system, user):
    return Completion(output=self.outputs.pop(0), model="scripted", usage={})


def wait(client, run_id, timeout=120):
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    info = client.get(f"/api/runs/{run_id}").json()["info"]
    if info["status"] != "running":
      return info
    client.get(f"/api/runs/{run_id}/events", params={"after": 10 ** 9, "wait": 1})
  raise AssertionError("the run did not finish")


def cli(*argv) -> str:
  buffer = io.StringIO()
  with contextlib.redirect_stdout(buffer):
    code = labsim_main(list(argv))
  return f"{code}\n{buffer.getvalue()}"


class TestJourney(unittest.TestCase):
  def test_design_plan_run_analyse(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = pathlib.Path(tmp) / "data"
      ai = Scripted()
      with TestClient(create_app(root, assistant_backend=ai)) as c:
        # 1. A lab of our own, from a template, renamed and saved.
        lab = c.post("/api/labs", json={"name": "Bench A", "template": "absorbance_workcell"}).json()
        lab["description"] = "integration test bench"
        saved = c.put(f"/api/labs/{lab['id']}", json=lab).json()
        self.assertTrue(saved["validation"]["ok"], saved["validation"])

        # 2. The assistant creates the experiment in it; the user's stated value is the user's.
        ai.outputs.append(out(intent="create_experiment", reply="Two plates.", new_experiment={
          "template": "absorbance_standard_curve", "name": "Curve on bench A", "lab_id": lab["id"],
          "values": [{"name": "plates", "value_json": "2", "quote": "two plates"}]}))
        p = c.post("/api/assistant/proposals", json={"prompt": "A standard curve on two plates", "lab_id": lab["id"]}).json()
        x = c.post(f"/api/assistant/proposals/{p['id']}/apply").json()["experiment"]
        xid, base = x["id"], f"/api/experiments/{x['id']}"
        self.assertEqual(x["lab_id"], lab["id"])
        self.assertEqual(next(q for q in x["protocol"]["parameters"] if q["name"] == "plates")["source"], "user")

        # 3. Validate, workflow, plans, a stored schedule.
        view = c.get(base).json()
        self.assertTrue(view["validation"]["ok"])
        self.assertGreater(c.get(f"{base}/workflow").json()["dependency_bound_s"], 0)
        plans = c.post(f"{base}/plans", json={"objectives": ["makespan", "fifo"]}).json()
        self.assertTrue(all(pl["complete"] for pl in plans["plans"]))
        scheduled = c.post(f"{base}/schedule", json={"base_version": x["version"], "objective": "makespan"}).json()
        version = scheduled["experiment"]["version"]

        # 4. A recorded run, saved with its simulated durations.
        run = c.post(f"{base}/runs", json={"version": version}).json()
        info = wait(c, run["id"])
        self.assertTrue(info["result"]["ok"])
        saved_x = c.post(f"/api/runs/{run['id']}/save", json={"use_measured_durations": True}).json()["experiment"]
        self.assertEqual(saved_x["status"], "simulated")
        self.assertEqual({o["kind"] for o in saved_x["results"]["outputs"]}, {"simulated"})

        # 5. Playback equals the live run; export and import into another installation.
        rid = info["recording_id"]
        self.assertTrue(c.post(f"/api/recordings/{rid}/verify").json()["ok"])
        end = c.get(f"/api/recordings/{rid}/playback/state", params={"t": info["result"]["makespan_s"]}).json()["state"]
        live = c.get(f"/api/runs/{run['id']}").json()["state"]
        self.assertEqual(end["operations"], live["operations"])
        archive = c.get(f"/api/recordings/{rid}/download").content
        with TestClient(create_app(pathlib.Path(tmp) / "elsewhere")) as other:
          imported = other.post("/api/recordings/import", content=archive,
                                headers={"Content-Type": "application/octet-stream"}).json()
          self.assertEqual(imported["recording_id"], rid)
          self.assertTrue(other.post(f"/api/recordings/{rid}/verify").json()["ok"])

        # 6. What-if: a suggestion and an AI scenario kept, planned, the best one simulated.
        latest = c.get(base).json()["experiment"]["version"]
        top = c.post(f"{base}/whatif/suggest", json={}).json()["suggestions"][0]
        kept = c.post(f"{base}/scenarios", json={"name": top["scenario"]["name"], "variation": top["scenario"]["variation"],
                                                 "source": "generated", "rationale": top["scenario"]["rationale"]}).json()
        ai.outputs.append(out(intent="propose_scenario", reply="FIFO, for comparison.", scenario={
          "name": "First come, first served", "rationale": "simpler dispatch", "variation_json": json.dumps({"objective": "fifo"})}))
        q = c.post("/api/assistant/proposals", json={"prompt": "What if we dispatch first come, first served?", "experiment_id": xid}).json()
        self.assertEqual(q["kind"], "scenario")
        applied = c.post(f"/api/assistant/proposals/{q['id']}/apply").json()
        self.assertEqual(c.get(base).json()["experiment"]["version"], latest)  # a scenario changes nothing
        comparison = c.post(f"{base}/whatif", json={}).json()
        self.assertEqual({s["source"] for s in comparison["scenarios"]}, {"generated", "ai"})
        self.assertIn(applied["scenario_id"], [s["scenario_id"] for s in comparison["scenarios"]])
        self.assertEqual(comparison["recommended"], kept["id"])
        wait(c, c.post(f"{base}/scenarios/{kept['id']}/runs", json={}).json()["id"])

        # 7. An injected failure: recovered, recorded, compared with a clean run.
        clean = wait(c, c.post(f"{base}/runs", json={}).json()["id"])
        failing = c.post(f"{base}/runs", json={"failures": {
          "failures": [{"kind": "operation", "operation": "p1_read", "attempts": 1}], "recovery": {"retries": 1}}}).json()
        failing_info = wait(c, failing["id"])
        self.assertTrue(failing_info["result"]["ok"])
        cmp = c.get("/api/recordings/compare", params={"a": clean["recording_id"], "b": failing_info["recording_id"]}).json()
        self.assertEqual(cmp["b"]["retried"], 1)
        self.assertIn("injected failure", cmp["summary"])

      # 8. The command line over the same directory (the app has stopped).
      self.assertTrue(cli("experiments", "--data-dir", str(root)).startswith("0\n"))
      self.assertIn("Curve on bench A", cli("experiments", "--data-dir", str(root)))
      whatif = cli("whatif", "--data-dir", str(root), "compare", xid)
      self.assertIn("First come, first served", whatif)
      verify = cli("recording", "verify", str(root / "recordings" / f"{rid}.labrec"))
      self.assertTrue(verify.startswith("0\n"), verify)
      ran = cli("run", xid, "--data-dir", str(root), "--quiet")
      self.assertTrue(ran.startswith("0\n"), ran)
      self.assertIn("completed: ok", ran)

      # 9. The whole directory checks out.
      report = check_data_dir(root)
      self.assertTrue(report.ok, report.problems)
      self.assertEqual(report.counts["recordings"], 5)  # run, scenario, clean, failing, CLI
      self.assertEqual(report.warnings, [x for x in report.warnings if "Fluorescence" in x])  # only the seeded draft


class TestCheck(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.root = pathlib.Path(self.tmp.name) / "data"
    shutil.copytree(FIXTURES / "m10", self.root)

  def tearDown(self):
    self.tmp.cleanup()

  def test_old_data_checks_out(self):
    report = check_data_dir(self.root)
    self.assertTrue(report.ok, report.problems)
    self.assertEqual(report.counts, {"labs": 2, "experiments": 2, "experiment_versions": 5, "runs": 3, "recordings": 3})

  def test_damage_is_a_problem_and_drift_a_warning(self):
    # A recording whose events were edited after sealing.
    archive = next((self.root / "recordings").glob("*.labrec"))
    with zipfile.ZipFile(archive) as z:
      files = {n: z.read(n) for n in z.namelist()}
    files["events.jsonl"] = files["events.jsonl"].replace(b'"simulation_time_ms":0', b'"simulation_time_ms":1', 1)
    archive.chmod(0o644)  # sealed recordings are read-only; tampering needs this first
    with zipfile.ZipFile(archive, "w") as z:
      for n, data in files.items():
        z.writestr(n, data)
    # A run record that no longer reads.
    next((self.root / "runs").glob("*/run.json")).write_text("{not json")
    # A scenario that refers to an operation the experiment no longer has.
    scenarios = next((self.root / "scenarios").glob("*.json"))
    data = json.loads(scenarios.read_text())
    entries = data["scenarios"] if isinstance(data, dict) else data
    entries[0]["variation"]["durations"] = {"no_such_operation": 10}
    scenarios.write_text(json.dumps(data))
    report = check_data_dir(self.root)
    self.assertFalse(report.ok)
    text = " | ".join(report.problems)
    self.assertIn(archive.stem, text)
    self.assertIn("run.json cannot be read", text)
    self.assertTrue(any("no longer applies" in w for w in report.warnings), report.warnings)
    self.assertTrue(cli("check", "--data-dir", str(self.root)).startswith("1\n"))


class TestCommand(unittest.TestCase):
  def test_help_and_unknown(self):
    self.assertIn("labsim run EXPERIMENT_ID", cli("--help"))
    with contextlib.redirect_stderr(io.StringIO()):
      self.assertTrue(cli("levitate").startswith("2\n"))


if __name__ == "__main__":
  unittest.main()
