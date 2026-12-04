import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import List

from fastapi.testclient import TestClient

from labsim.ai import (
  Assistant,
  AssistantOutput,
  BackendError,
  ClaudeBackend,
  Completion,
  ProposalStore,
  quote_verified,
)
from labsim.ai.context import system_prompt
from labsim.app import create_app
from labsim.ir import ExperimentStore, service
from labsim.twin import TEMPLATES as LAB_TEMPLATES, TwinStore
from labsim.twin.store import Conflict

SPEC_PROMPT = ("I want to perform a fluorescence assay using two 96-well plates. Transfer 200 µL of media, "
               "add 50 µL of reagent, incubate at 37°C for 24 hours, and measure fluorescence. Use the "
               "available instruments and optimize the workflow to minimize total execution time.")


def output(**kw) -> AssistantOutput:
  base = dict(intent="answer", reply="ok", new_experiment=None, design=None, new_lab=None, parameter_updates=[], other_changes=[],
              missing_information=[], assumptions=[], suggested_objective=None, scenario=None)
  return AssistantOutput.model_validate({**base, **kw})


def value(name, v, quote=None):
  import json
  return {"name": name, "value_json": json.dumps(v), "quote": quote}


class ScriptedBackend:
  model = "scripted"

  def __init__(self, *outputs: AssistantOutput) -> None:
    self.outputs = list(outputs)
    self.calls: List[tuple] = []

  def complete(self, system: str, user: str) -> Completion:
    self.calls.append((system, user))
    return Completion(output=self.outputs.pop(0), model="scripted", usage={"input_tokens": 100, "output_tokens": 20})


class AssistantCase(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    root = Path(self.tmp.name)
    self.twin = TwinStore(root)
    self.cell = self.twin.create_lab(LAB_TEMPLATES["cell_assay_cell"][1]("lab_cell"))
    self.abs_lab = self.twin.create_lab(LAB_TEMPLATES["absorbance_workcell"][1]("lab_abs"))
    self.store = ExperimentStore(root)
    self.proposals = ProposalStore(root)
    self.absorbance = service.create_from_template(self.store, "absorbance_standard_curve", "Abs",
                                                   lab_id="lab_abs", twin=self.twin)

  def tearDown(self):
    self.tmp.cleanup()

  def assistant(self, *outputs):
    backend = ScriptedBackend(*outputs)
    return Assistant(backend, self.twin, self.store, self.proposals), backend


class TestCreate(AssistantCase):
  def spec_output(self, **overrides):
    return output(
      intent="create_experiment", reply="A fluorescence assay with a 24 h incubation.",
      new_experiment={"template": "fluorescence_incubation_assay", "name": "Fluorescence assay", "lab_id": "lab_cell",
                      "values": [value("plates", 2, "two 96-well plates"), value("media_volume_ul", 200, "200 µL of media"),
                                 value("reagent_volume_ul", 50, "50 µL of reagent"), value("temperature_c", 37, "37°C"),
                                 value("incubation_h", 24, "24 hours")]},
      missing_information=["Which fluorophore? I need the excitation and emission wavelengths."],
      assumptions=["5% CO2"], suggested_objective="makespan", **overrides)

  def test_the_specification_example(self):
    assistant, backend = self.assistant(self.spec_output())
    before = len(self.store.list())
    p = assistant.propose(SPEC_PROMPT, lab_id="lab_cell")
    self.assertEqual((p.kind, p.status, p.attempts), ("create", "pending", 1))
    self.assertEqual({v.source for v in p.values}, {"user"})  # every quote is in the prompt
    self.assertEqual(sorted(i.code for i in p.validation.errors), ["missing_parameter", "missing_parameter"])
    self.assertEqual(len(self.store.list()), before)  # nothing stored before acceptance
    self.assertIn("excitation", p.missing_information[0])

    applied, x = assistant.apply(p.id)
    self.assertEqual((applied.status, x.version), ("applied", 1))
    params = {q.name: q for q in x.protocol.parameters}
    self.assertEqual(params["plates"].source, "user")
    self.assertIn("two 96-well plates", params["plates"].note)
    self.assertEqual(params["co2_percent"].source, "assumption")  # left at the template's flagged default
    self.assertIsNone(params["excitation_nm"].value)  # not invented
    self.assertEqual(x.role("plate_mover").assigned_instance, "robot_arm")
    self.assertEqual(self.store.history(x.id)[0].source, "ai_recommendation")

  def test_unverifiable_quotes_become_ai_recommendations(self):
    out = self.spec_output()
    out.new_experiment.values[4].quote = "a full day"  # not in the prompt
    out.new_experiment.values[0].quote = None
    assistant, _ = self.assistant(out)
    p = assistant.propose(SPEC_PROMPT, lab_id="lab_cell")
    sources = {v.name: v.source for v in p.values}
    self.assertEqual((sources["incubation_h"], sources["plates"], sources["media_volume_ul"]),
                     ("ai_recommendation", "ai_recommendation", "user"))
    _, x = assistant.apply(p.id)
    self.assertEqual(x.protocol.parameter("incubation_h").source, "ai_recommendation")

  def test_quote_normalization(self):
    self.assertTrue(quote_verified("200 uL of MEDIA", "transfer 200 µL of media"))
    self.assertTrue(quote_verified("37 C", "at 37°C"))
    self.assertFalse(quote_verified("", "anything"))
    self.assertFalse(quote_verified("48 hours", "24 hours"))


class TestModify(AssistantCase):
  def test_parameter_change_is_previewed_then_applied(self):
    assistant, _ = self.assistant(output(
      intent="modify_experiment", reply="Three plates, 10 min incubation.",
      parameter_updates=[value("plates", 3, "use 3 plates"), value("incubation_min", 10, "10 minutes")]))
    p = assistant.propose("Change the incubation to 10 minutes and use 3 plates", self.absorbance.id)
    self.assertEqual((p.kind, p.status), ("modify", "pending"))
    self.assertIn("7 operations added", p.summary)
    self.assertTrue(p.validation.ok)
    self.assertEqual(self.store.get(self.absorbance.id).version, 1)  # not applied yet
    _, x = assistant.apply(p.id)
    self.assertEqual(x.version, 2)
    self.assertEqual(x.protocol.parameter("plates").source, "user")
    self.assertEqual(self.store.history(x.id)[-1].source, "ai_recommendation")

  def test_unusable_proposal_is_retried_with_the_apps_error(self):
    cycle = {"summary": "reorder", "change_json": '{"type": "update_operation", "id": "p1_add_buffer", "fields": {"dependencies": ["p1_return"]}}'}
    fixed = {"summary": "longer read", "change_json": '{"type": "update_operation", "id": "p1_read", "fields": {"estimated_duration_s": 60}}'}
    assistant, backend = self.assistant(
      output(intent="modify_experiment", other_changes=[cycle]),
      output(intent="modify_experiment", other_changes=[fixed]))
    p = assistant.propose("Make the first read take a minute", self.absorbance.id)
    self.assertEqual((p.status, p.attempts, len(backend.calls)), ("pending", 2, 2))
    self.assertIn("circle", backend.calls[1][1])  # the second request carries the error
    self.assertEqual(len(p.errors), 1)
    self.assertTrue(any(d.path.endswith("estimated_duration_s") for d in p.diff))

  def test_persistent_failure_changes_nothing(self):
    bad = output(intent="create_experiment", new_experiment={"template": "time_machine", "name": "x", "lab_id": None, "values": []})
    assistant, _ = self.assistant(bad, bad)
    p = assistant.propose("build me something")
    self.assertEqual((p.status, len(p.errors)), ("failed", 2))
    with self.assertRaises(Conflict):
      assistant.apply(p.id)

  def test_assistant_cannot_schedule_or_validate(self):
    for change in ('{"type": "set_schedule", "schedule": {"entries": []}}',
                   '{"type": "set_metadata", "validation_status": "validated"}'):
      with self.subTest(change=change):
        out = output(intent="modify_experiment", other_changes=[{"summary": "x", "change_json": change}])
        assistant, _ = self.assistant(out, out)
        self.assertEqual(assistant.propose("do it", self.absorbance.id).status, "failed")

  def test_stale_proposal_is_refused(self):
    assistant, _ = self.assistant(output(intent="modify_experiment", parameter_updates=[value("plates", 1, "1 plate")]))
    p = assistant.propose("Use 1 plate", self.absorbance.id)
    service.commit_changes(self.store, self.absorbance.id, 1, [{"type": "set_metadata", "name": "renamed"}])
    with self.assertRaises(Conflict):
      assistant.apply(p.id)


class TestContext(AssistantCase):
  def test_answers_use_the_planners_numbers(self):
    assistant, backend = self.assistant(output(intent="answer", reply="The heater-shaker is the bottleneck.",
                                               suggested_objective="balance"))
    p = assistant.propose("Which instrument is the bottleneck?", self.absorbance.id)
    self.assertEqual((p.kind, p.status, p.suggested_objective), ("answer", "answered", "balance"))
    user = backend.calls[0][1]
    self.assertIn("Planner results", user)
    self.assertIn("busiest instrument heater_shaker", user)
    self.assertIn("Bottleneck: Heater-shaker limits the plan", user)  # from the critical chain (labsim.whatif)
    self.assertIn("Critical chain: preheat", user)
    self.assertIn("Which instrument is the bottleneck?", user)

  def test_system_prompt_is_stable_and_stateless(self):
    assistant, backend = self.assistant(output(), output())
    assistant.propose("hello", self.absorbance.id)
    assistant.propose("hello again")
    self.assertEqual(backend.calls[0][0], backend.calls[1][0])
    self.assertEqual(backend.calls[0][0], system_prompt())
    self.assertNotIn(self.absorbance.id, backend.calls[0][0])
    self.assertIn("hello", backend.calls[1][1])  # conversation history of the experiment...
    self.assertNotIn("hello again", backend.calls[0][1])


class TestScenarios(AssistantCase):
  """The assistant proposes what-if scenarios; the app validates and plans them like the user's
  own, and stores one only when the user accepts it. Nothing is simulated or changed."""

  def setUp(self):
    super().setUp()
    from labsim.whatif import ScenarioStore
    self.scenarios = ScenarioStore(Path(self.tmp.name))

  def assistant(self, *outputs):
    assistant, backend = super().assistant(*outputs)
    assistant.scenarios = self.scenarios
    return assistant, backend

  def scenario(self, variation, name="Second shaker"):
    import json
    return output(intent="propose_scenario", reply="A scenario.",
                  scenario={"name": name, "rationale": "the shaker is the bottleneck", "variation_json": json.dumps(variation)})

  def test_a_scenario_is_planned_then_kept(self):
    assistant, backend = self.assistant(self.scenario({"add_instruments": [{"copy_of": "heater_shaker"}]}))
    p = assistant.propose("What if we had a second heater-shaker?", self.absorbance.id)
    self.assertEqual((p.kind, p.status), ("scenario", "pending"))
    self.assertLess(p.scenario["makespan_s"], p.scenario["baseline_s"])
    self.assertIn("+ another Heater-shaker", p.change_summaries)
    self.assertTrue(p.scenario["issues"])  # the preheat warning (setup_not_repeated)
    self.assertEqual(self.scenarios.list(self.absorbance.id), [])
    applied, experiment = assistant.apply(p.id)
    kept = self.scenarios.list(self.absorbance.id)
    self.assertEqual([(s.id, s.source, s.name) for s in kept], [(applied.applied_scenario_id, "ai", "Second shaker")])
    self.assertEqual(kept[0].rationale, "the shaker is the bottleneck")
    self.assertEqual(experiment.version, self.absorbance.version)  # the experiment is unchanged
    self.assertEqual(len(self.store.history(self.absorbance.id)), 1)
    with self.assertRaises(Conflict):
      assistant.apply(p.id)

  def test_an_unusable_scenario_is_retried_then_fails(self):
    assistant, backend = self.assistant(self.scenario({"remove_instruments": ["nope"]}),
                                        self.scenario({"objective": "fastest"}))
    p = assistant.propose("What if the shaker broke?", self.absorbance.id)
    self.assertEqual(p.status, "failed")
    self.assertIn("'nope' is not an instrument", p.errors[0])
    self.assertIn("unknown objective", p.errors[1])
    self.assertIn("Your previous proposal could not be used", backend.calls[1][1])
    self.assertEqual(self.scenarios.list(self.absorbance.id), [])

  def test_failure_scenarios_and_context(self):
    assistant, backend = self.assistant(self.scenario({"failures": {"failures": [
      {"kind": "instrument", "instance": "heater_shaker", "at_s": 700, "duration_s": 600}], "recovery": {"retries": 1}}},
      name="Shaker fails"))
    p = assistant.propose("What if the heater-shaker fails for 10 minutes?", self.absorbance.id)
    self.assertEqual(p.kind, "scenario")
    self.assertEqual(p.scenario["makespan_s"], p.scenario["baseline_s"])  # plans never include failures
    self.assertTrue(any(f.startswith("failure: Heater-shaker down") for f in p.scenario["failures"]))
    system = backend.calls[0][0]
    self.assertIn("propose_scenario", system)
    self.assertIn('"kind": "instrument"', system)
    assistant.apply(p.id)
    assistant2, backend2 = self.assistant(output(intent="answer", reply="ok"))
    assistant2.propose("What scenarios do we have?", self.absorbance.id)
    self.assertIn("Shaker fails [ai]", backend2.calls[0][1])

  def test_a_scenario_needs_an_experiment(self):
    assistant, _ = self.assistant(self.scenario({"objective": "fifo"}), self.scenario({"objective": "fifo"}))
    p = assistant.propose("What if we used FIFO?")
    self.assertEqual(p.status, "failed")
    self.assertIn("no experiment is selected", p.errors[0])


class FakeClient:
  def __init__(self, response):
    self.kwargs = None
    self.response = response
    self.beta = SimpleNamespace(messages=SimpleNamespace(parse=self.parse))

  def parse(self, **kwargs):
    self.kwargs = kwargs
    return self.response


def response(stop_reason="end_turn", parsed=None):
  usage = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=None)
  return SimpleNamespace(stop_reason=stop_reason, stop_details=SimpleNamespace(category="cyber"),
                         parsed_output=parsed, usage=usage, model="claude-opus-5-5")


class TestClaudeBackend(unittest.TestCase):
  def test_request_shape(self):
    client = FakeClient(response(parsed=output()))
    completion = ClaudeBackend(client=client).complete("SYSTEM", "USER")
    k = client.kwargs
    self.assertEqual(k["model"], "claude-opus-5-5")
    self.assertIs(k["output_format"], AssistantOutput)
    self.assertEqual(k["output_config"], {"effort": "medium"})
    self.assertEqual((k["betas"], k["fallbacks"]), (["server-side-fallback-2026-07-01"], "default"))
    self.assertEqual(k["system"][0]["cache_control"], {"type": "ephemeral"})
    self.assertEqual(k["messages"], [{"role": "user", "content": "USER"}])
    self.assertNotIn("thinking", k)  # always on for this model; effort is the control
    self.assertEqual(completion.usage["output_tokens"], 5)

  def test_refusal_and_bad_output_raise(self):
    with self.assertRaisesRegex(BackendError, "declined.*cyber"):
      ClaudeBackend(client=FakeClient(response("refusal"))).complete("s", "u")
    with self.assertRaisesRegex(BackendError, "cut off"):
      ClaudeBackend(client=FakeClient(response("max_tokens"))).complete("s", "u")
    with self.assertRaisesRegex(BackendError, "format"):
      ClaudeBackend(client=FakeClient(response(parsed=None))).complete("s", "u")


class TestApi(unittest.TestCase):
  def test_disabled_without_credentials(self):
    with tempfile.TemporaryDirectory() as tmp:
      import os
      from unittest import mock
      with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "", "XDG_CONFIG_HOME": tmp}):
        client = TestClient(create_app(Path(tmp)))
        status = client.get("/api/assistant/status").json()
        self.assertFalse(status["enabled"])
        self.assertIn("ANTHROPIC_API_KEY", status["reason"])
        self.assertEqual(client.post("/api/assistant/proposals", json={"prompt": "hi"}).status_code, 503)

  def test_propose_apply_reject(self):
    with tempfile.TemporaryDirectory() as tmp:
      backend = ScriptedBackend(
        output(intent="modify_experiment", parameter_updates=[value("plates", 1, "one plate")]),
        output(intent="modify_experiment", parameter_updates=[value("plates", 4, "four plates")]))
      client = TestClient(create_app(Path(tmp), assistant_backend=backend))
      self.assertTrue(client.get("/api/assistant/status").json()["enabled"])
      xid = next(e["id"] for e in client.get("/api/experiments").json() if e["template"].startswith("absorbance"))
      p = client.post("/api/assistant/proposals", json={"prompt": "Run one plate only", "experiment_id": xid}).json()
      self.assertEqual(p["values"][0]["source"], "user")
      applied = client.post(f"/api/assistant/proposals/{p['id']}/apply").json()
      self.assertEqual(applied["experiment"]["version"], 2)
      self.assertEqual(client.post(f"/api/assistant/proposals/{p['id']}/apply").status_code, 409)
      q = client.post("/api/assistant/proposals", json={"prompt": "four plates", "experiment_id": xid}).json()
      self.assertEqual(client.post(f"/api/assistant/proposals/{q['id']}/reject").json()["status"], "rejected")
      listed = client.get("/api/assistant/proposals", params={"experiment_id": xid}).json()
      self.assertEqual([x["status"] for x in listed], ["applied", "rejected"])
      self.assertEqual(client.get("/api/assistant/proposals/prop_000000000000").status_code, 404)


if __name__ == "__main__":
  unittest.main()
