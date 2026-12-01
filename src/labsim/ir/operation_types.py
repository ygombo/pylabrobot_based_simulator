"""What each operation type means, what it needs from an instrument, and a valid example of its
parameters (shown by editors as a starting point; checked by the tests)."""

from __future__ import annotations

from typing import Any, Dict, List

from labsim.ir.models import PARAMETER_MODELS
from labsim.ir.validation import BASE_CAPABILITIES
from labsim.twin.models import OperationType as Op

_PLATE = "assay1"
_COL = {"labware": _PLATE, "wells": "A1:H1"}

DESCRIPTIONS: Dict[Op, str] = {
  Op.TRANSFER: "Aspirate from a source and dispense into one or more destinations with the same tips",
  Op.ASPIRATE: "Take liquid up into tips",
  Op.DISPENSE: "Bulk-dispense a liquid into wells",
  Op.MIX: "Mix wells by repeated aspirate/dispense",
  Op.WASH: "Wash a plate (aspirate and refill)",
  Op.INCUBATE: "Keep labware at conditions (temperature, shaking, CO2) for a time",
  Op.SHAKE: "Shake labware",
  Op.HEAT: "Bring an instrument to temperature",
  Op.COOL: "Bring an instrument down to temperature",
  Op.CENTRIFUGE: "Spin labware",
  Op.DETECT: "Measure absorbance, fluorescence, luminescence or take images",
  Op.STORE: "Put labware into storage",
  Op.SEAL: "Seal a plate",
  Op.PEEL: "Remove a plate seal",
  Op.MOVE_LABWARE: "Move labware to another instrument (or home)",
  Op.LOAD_LABWARE: "Load labware into an instrument",
  Op.UNLOAD_LABWARE: "Unload labware from an instrument",
  Op.WAIT: "Wait for a time",
  Op.CUSTOM: "Anything else; parameters are not checked",
}

EXAMPLES: Dict[Op, Dict[str, Any]] = {
  Op.TRANSFER: {"source": {"labware": "reagents", "wells": "A1:H1"},
                "steps": [{"destination": _COL, "volume_ul": 50}],
                "tips": {"labware": "tips", "wells": "A1:H1"}},
  Op.ASPIRATE: {"source": _COL, "volume_ul": 50},
  Op.DISPENSE: {"destination": _COL, "volume_ul": 50},
  Op.MIX: {"wells": _COL, "volume_ul": 50, "cycles": 3},
  Op.WASH: {"labware": _PLATE, "cycles": 3, "volume_ul": 300},
  Op.INCUBATE: {"labware": _PLATE, "duration_s": 600, "temperature_c": 37},
  Op.SHAKE: {"labware": _PLATE, "shake_rpm": 800, "duration_s": 60},
  Op.HEAT: {"temperature_c": 37, "wait": True},
  Op.COOL: {"temperature_c": 4, "wait": True},
  Op.CENTRIFUGE: {"labware": _PLATE, "speed_g": 1000, "duration_s": 120},
  Op.DETECT: {"labware": _PLATE, "mode": "absorbance", "wavelength_nm": 450},
  Op.STORE: {"labware": _PLATE},
  Op.SEAL: {"labware": _PLATE},
  Op.PEEL: {"labware": _PLATE},
  Op.MOVE_LABWARE: {"labware": _PLATE, "destination": "home"},
  Op.LOAD_LABWARE: {"labware": _PLATE},
  Op.UNLOAD_LABWARE: {"labware": _PLATE},
  Op.WAIT: {"duration_s": 60},
  Op.CUSTOM: {},
}


def catalog() -> List[Dict[str, Any]]:
  return [
    {"type": op.value, "description": DESCRIPTIONS[op],
     "capabilities": sorted(BASE_CAPABILITIES.get(op, set())),
     "example": EXAMPLES[op], "schema": PARAMETER_MODELS[op].model_json_schema()}
    for op in Op
  ]
