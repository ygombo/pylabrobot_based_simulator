"""The labsim app with a scripted assistant backend, for the browser smoke test (no API calls).

  python tests/ui/fake_ai_server.py PORT DATA_DIR
"""

import json
import sys
from pathlib import Path

import uvicorn

from labsim.ai import AssistantOutput, Completion
from labsim.ai.context import _design_example
from labsim.app import create_app


def _out(**kw) -> AssistantOutput:
  base = dict(intent="answer", reply="", new_experiment=None, design=None, new_lab=None, parameter_updates=[], other_changes=[],
              missing_information=[], assumptions=[], suggested_objective=None, scenario=None)
  return AssistantOutput.model_validate({**base, **kw})


def _value(name, value, quote):
  return {"name": name, "value_json": json.dumps(value), "quote": quote}


def _washed_design(wavelength=450):
  """The prompt's example design plus a plate wash on a washer (an ELISA-like run)."""
  data = json.loads(_design_example())
  data["objective"] = "A dye standard curve read after a wash"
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
  read = next(o for o in ops if o["id"] == "p1_read")
  read["parameters"]["wavelength_nm"] = wavelength
  read["description"] = f"Read absorbance at {wavelength} nm"
  return data


def _design(name, wavelength, reply):
  return _out(intent="design_experiment", reply=reply,
              design={"name": name, "lab_id": None, "experiment_json": json.dumps(_washed_design(wavelength))},
              new_lab={"name": "Wash and read cell",
                       "instruments": ["liquid_handler_8ch", "heater_shaker", "plate_washer", "plate_reader_absorbance"]},
              assumptions=["one assay plate", "dye stock 50 uM", "incubation 5 min at 37 C"],
              missing_information=["Which dye or analyte is it, and at which wavelength does it absorb?"])


class KeywordBackend:
  """Answers like the real assistant would for the prompts the smoke test sends."""

  model = "scripted-test-backend"

  def complete(self, system: str, user: str) -> Completion:
    prompt = user.rsplit("<<<", 1)[-1].lower()
    if "washer" in prompt:
      out = _design("Washed dye curve (assistant)", 450, "A one-plate dye curve with a wash before the read, in a new lab with a washer.")
    elif "600 nm" in prompt:
      out = _design("Washed dye curve at 600 nm (assistant)", 600, "Same draft, read at 600 nm.")
    elif "shorter incubation" in prompt:
      params = {"labware": "assay1", "duration_s": 120, "temperature_c": 37, "shake_rpm": 800}
      out = _out(intent="modify_experiment", reply="Incubation shortened to 2 min.",
                 other_changes=[{"summary": "Incubate for 2 min instead of 5", "change_json": json.dumps(
                   {"type": "update_operation", "id": "p1_incubate", "fields": {"parameters": params, "estimated_duration_s": 120}})}])
    elif "fluorescence" in prompt:
      out = _out(
        intent="create_experiment",
        reply="A fluorescence assay on two plates with a 24 h CO2 incubation, in the robot-arm cell.",
        new_experiment={"template": "fluorescence_incubation_assay", "name": "Fluorescence assay (assistant)",
                        "lab_id": None,
                        "values": [_value("plates", 2, "two plates"), _value("media_volume_ul", 200, "200 µL media"),
                                   _value("reagent_volume_ul", 50, "50 µL reagent"), _value("incubation_h", 24, "24 h")]},
        missing_information=["Which fluorophore? I need the excitation and emission wavelengths."],
        assumptions=["5% CO2"])
    elif "minutes" in prompt:
      out = _out(intent="modify_experiment", reply="Incubation set to 10 minutes.",
                 parameter_updates=[_value("incubation_min", 10, "10 minutes")])
    elif "what if" in prompt:
      out = _out(intent="propose_scenario", reply="Here is a scenario with a second heater-shaker, planned on a copy of the lab.",
                 scenario={"name": "Second heater-shaker (assistant)", "rationale": "The heater-shaker is the bottleneck.",
                           "variation_json": json.dumps({"add_instruments": [{"copy_of": "heater_shaker"}]})})
    elif "bottleneck" in prompt:
      out = _out(intent="answer", reply="The heater-shaker is the busiest instrument.", suggested_objective="balance")
    else:
      out = _out(intent="clarify", reply="Could you say what you would like to change?")
    return Completion(output=out, model=self.model, usage={"input_tokens": 1, "output_tokens": 1})


if __name__ == "__main__":
  port, data = int(sys.argv[1]), Path(sys.argv[2])
  uvicorn.run(create_app(data, assistant_backend=KeywordBackend()), host="127.0.0.1", port=port, log_level="warning")
