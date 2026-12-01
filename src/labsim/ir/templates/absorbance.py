"""Absorbance standard curve: the experiment of examples/simple_experiment.py as IR.

Per assay plate: buffer then dye into one column per condition (8 replicates), incubate with
shaking, read absorbance, return the plate. Reagent plate: dye stock in column 2p-1 and buffer in
column 2p for plate p; tips likewise.

`config_values` / `values_from_config` convert to and from the example's ExperimentConfig, so
an IR experiment made here (or by the assistant) runs on the existing simulator today:
  python examples/simple_experiment.py --experiment my_experiment.json
"""

from __future__ import annotations

import math
from typing import Any, Dict, List

from labsim.ir.labware import column_range
from labsim.ir.models import (
  InstrumentRole,
  Operation,
  Resource,
  Source,
  WellRef,
)
from labsim.ir.templates.base import Generated, ParameterSpec, ProtocolTemplate

DEAD_VOLUME_UL = 20.0  # left in each reagent well (as in simple_experiment)
REAGENT_PLATE = "cor_96_wellplate_360uL_Fb"
TIPS = "hamilton_96_tiprack_1000uL_filter"

# Timing estimates (labsim LiquidHandlerTiming / PlateReaderModel / HeaterShakerModel defaults).
_TIP_PICKUP_S, _TIP_DROP_S, _ASPIRATE_S, _DISPENSE_S, _FLOW_UL_S = 6.0, 5.0, 4.0, 3.0, 100.0
_MOVE_S = 18.0
_READ_S = 5.0 + 96 * 0.25
_HEAT_UP_S = 180.0 * math.log(15.0 / 0.5)  # 22 -> 37 C to within 0.5 C, tau 180 s


def transfer_estimate(volumes: List[float]) -> float:
  per_step = sum(_ASPIRATE_S + _DISPENSE_S + 2 * v / _FLOW_UL_S for v in volumes)
  return round(_TIP_PICKUP_S + per_step + _TIP_DROP_S, 1)


PARAMETERS = [
  ParameterSpec("plates", "Assay plates", "integer", default=2, min=1, max=4,
                description="One job per plate; the plate carrier holds 4 assay plates"),
  ParameterSpec("dye_volumes_ul", "Dye volume per column", "number_list", "uL",
                default=[0.0, 20.0, 40.0, 80.0], min=0, max=360,
                description="One condition per column, 8 replicate wells each"),
  ParameterSpec("well_volume_ul", "Final volume per well", "number", "uL", default=100.0, min=1,
                max=360, description="Buffer makes up the rest"),
  ParameterSpec("dye_stock_um", "Dye stock concentration", "number", "uM", default=50.0, min=0.001),
  ParameterSpec("dye_absorptivity", "Dye molar absorptivity", "number", "1/(M*cm)", default=20000.0,
                min=0, description="At the read wavelength; used by the simulated reader"),
  ParameterSpec("wavelength_nm", "Read wavelength", "number", "nm", default=450.0, min=230, max=1000),
  ParameterSpec("temperature_c", "Incubation temperature", "number", "C", default=37.0, min=4,
                max=105),
  ParameterSpec("shake_rpm", "Shaking speed", "number", "rpm", default=800.0, min=200, max=3000),
  ParameterSpec("incubation_min", "Incubation time", "number", "min", default=5.0, min=0.1,
                max=24 * 60),
  ParameterSpec("preheat", "Pre-heat the incubation instrument", "boolean", default=True),
]


def _check(values: Dict[str, Any]) -> List[str]:
  problems = []
  vols = values["dye_volumes_ul"]
  if len(vols) > 12:
    problems.append("at most 12 dye volumes (one per plate column)")
  if len(set(vols)) != len(vols):
    problems.append("dye volumes must not repeat")
  over = [v for v in vols if v > values["well_volume_ul"]]
  if over:
    problems.append(f"dye volumes {over} exceed the final well volume {values['well_volume_ul']:g} uL")
  return problems


def _build(values: Dict[str, Any]) -> Generated:
  plates = int(values["plates"])
  vols = [float(v) for v in values["dye_volumes_ul"]]
  well = float(values["well_volume_ul"])
  duration_s = float(values["incubation_min"]) * 60
  preheat = bool(values["preheat"])

  roles = [
    InstrumentRole(id="liquid_handler", name="Liquid handler", capabilities=["pipetting"]),
    InstrumentRole(id="plate_mover", name="Plate mover", capabilities=["plate_transport"]),
    InstrumentRole(id="incubation", name="Heated shaker", capabilities=["temperature_control", "shaking"]),
    InstrumentRole(id="reader", name="Absorbance reader", capabilities=["absorbance"]),
  ]
  dye_cols = [2 * p - 1 for p in range(1, plates + 1)]
  buffer_cols = [2 * p for p in range(1, plates + 1)]
  resources = [
    Resource(id="tips", name="Tips 1000 uL", kind="tip_rack", labware_type=TIPS,
             location="liquid_handler", source=Source.TEMPLATE),
    Resource(id="reagents", name="Reagent plate", kind="plate", labware_type=REAGENT_PLATE,
             location="liquid_handler", source=Source.TEMPLATE),
    Resource(id="dye", name="Dye stock", kind="reagent", source=Source.TEMPLATE,
             container=WellRef(labware="reagents", wells=",".join(column_range(c) for c in dye_cols)),
             volume_ul_per_well=sum(vols) + DEAD_VOLUME_UL,
             composition={"dye": float(values["dye_stock_um"])},
             properties={"absorptivity_per_m_cm": {str(int(values["wavelength_nm"])): float(values["dye_absorptivity"])}}),
    Resource(id="buffer", name="Buffer", kind="reagent", source=Source.TEMPLATE,
             container=WellRef(labware="reagents", wells=",".join(column_range(c) for c in buffer_cols)),
             volume_ul_per_well=sum(well - v for v in vols) + DEAD_VOLUME_UL),
  ] + [
    Resource(id=f"assay{p}", name=f"Assay plate {p}", kind="plate", labware_type=REAGENT_PLATE,
             location="liquid_handler", source=Source.TEMPLATE)
    for p in range(1, plates + 1)
  ]

  ops: List[Operation] = []
  if preheat:
    ops.append(Operation(
      id="preheat", type="heat", instrument="incubation", group="SYS", source=Source.TEMPLATE,
      description=f"Pre-heat to {values['temperature_c']:g} C",
      parameters={"temperature_c": values["temperature_c"], "wait": True},
      estimated_duration_s=round(_HEAT_UP_S, 1),
    ))
  for p in range(1, plates + 1):
    plate, g = f"assay{p}", f"P{p}"
    buffer_steps = [
      {"destination": {"labware": plate, "wells": column_range(c)}, "volume_ul": well - v}
      for c, v in enumerate(vols, start=1) if well - v > 0
    ]
    dye_steps = [
      {"destination": {"labware": plate, "wells": column_range(c)}, "volume_ul": v}
      for c, v in enumerate(vols, start=1) if v > 0
    ]
    def op(suffix: str, **kwargs: Any) -> Operation:
      return Operation(id=f"p{p}_{suffix}", group=g, source=Source.TEMPLATE, **kwargs)
    chain: List[Operation] = []
    if buffer_steps:
      chain.append(op(
        "add_buffer", type="transfer", instrument="liquid_handler", description="Add buffer",
        parameters={"source": {"labware": "reagents", "wells": column_range(2 * p)},
                    "steps": buffer_steps, "tips": {"labware": "tips", "wells": column_range(2 * p)},
                    "liquid": "buffer"},
        inputs=["reagents", "tips"], outputs=[plate],
        estimated_duration_s=transfer_estimate([s["volume_ul"] for s in buffer_steps]),
      ))
    if dye_steps:
      chain.append(op(
        "add_dye", type="transfer", instrument="liquid_handler", description="Add dye",
        parameters={"source": {"labware": "reagents", "wells": column_range(2 * p - 1)},
                    "steps": dye_steps, "tips": {"labware": "tips", "wells": column_range(2 * p - 1)},
                    "liquid": "dye"},
        inputs=["reagents", "tips"], outputs=[plate],
        estimated_duration_s=transfer_estimate([s["volume_ul"] for s in dye_steps]),
      ))
    chain += [
      op("load_incubation", type="move_labware", instrument="plate_mover",
         description="Move plate to the heated shaker",
         parameters={"labware": plate, "destination": "incubation"}, inputs=[plate],
         estimated_duration_s=_MOVE_S),
      op("incubate", type="incubate", instrument="incubation",
         description=f"Incubate {values['temperature_c']:g} C, {values['shake_rpm']:g} rpm, "
                     f"{values['incubation_min']:g} min",
         parameters={"labware": plate, "duration_s": duration_s, "temperature_c": values["temperature_c"],
                     "shake_rpm": values["shake_rpm"]},
         inputs=[plate], outputs=[plate],
         estimated_duration_s=round(duration_s + (0 if preheat else _HEAT_UP_S), 1)),
      op("move_to_reader", type="move_labware", instrument="plate_mover",
         description="Move plate to the reader",
         parameters={"labware": plate, "destination": "reader"}, inputs=[plate],
         estimated_duration_s=_MOVE_S + 6),
      op("read", type="detect", instrument="reader",
         description=f"Read absorbance at {values['wavelength_nm']:g} nm",
         parameters={"labware": plate, "mode": "absorbance", "wavelength_nm": values["wavelength_nm"]},
         inputs=[plate], estimated_duration_s=_READ_S),
      op("return", type="move_labware", instrument="plate_mover",
         description="Return plate to its carrier",
         parameters={"labware": plate, "destination": "home"}, inputs=[plate],
         estimated_duration_s=_MOVE_S + 6),
    ]
    for previous, current in zip(chain, chain[1:]):
      current.dependencies.append(previous.id)
    if preheat:
      chain[[o.type.value for o in chain].index("incubate")].dependencies.append("preheat")
    ops += chain

  conditions = ", ".join(f"{v:g}" for v in vols)
  procedure = [
    f"Fill the reagent plate: dye stock ({values['dye_stock_um']:g} uM) in odd columns 1-{2 * plates - 1}, "
    f"buffer in even columns 2-{2 * plates}.",
    f"For each of {plates} assay plate(s): add buffer, then {conditions} uL dye, one column per "
    f"condition (8 replicates), to {well:g} uL per well.",
    f"Incubate at {values['temperature_c']:g} C with shaking at {values['shake_rpm']:g} rpm for "
    f"{values['incubation_min']:g} min.",
    f"Read absorbance at {values['wavelength_nm']:g} nm, then return the plate.",
  ]
  assumptions = [
    f"{DEAD_VOLUME_UL:g} uL dead volume is left in every reagent well.",
    "Wells mix during shaking; there is no separate mixing step.",
  ]
  return Generated(roles, resources, ops, procedure, assumptions)


TEMPLATE = ProtocolTemplate(
  id="absorbance_standard_curve",
  name="Absorbance standard curve",
  description="Known amounts of a dye in buffer, read by absorbance, to check that the signal is "
              "linear in concentration (examples/simple_experiment.py).",
  objective="Measure absorbance against dye concentration and fit a standard curve",
  parameters=PARAMETERS, build=_build, check=_check,
)


# Bridge to examples/simple_experiment.py's ExperimentConfig.

_CONFIG_FIELDS = ["plates", "dye_volumes_ul", "well_volume_ul", "dye_stock_um", "dye_absorptivity",
                  "temperature_c", "shake_rpm", "preheat"]


def values_from_config(config: Dict[str, Any]) -> Dict[str, Any]:
  """Template parameters from ExperimentConfig fields (a dict, e.g. dataclasses.asdict)."""
  values = {k: config[k] for k in _CONFIG_FIELDS if k in config}
  if "wavelength_nm" in config:
    values["wavelength_nm"] = float(config["wavelength_nm"])
  if "incubation_min" in config:
    values["incubation_min"] = config["incubation_min"]
  return values


def config_values(experiment: Any) -> Dict[str, Any]:
  """ExperimentConfig fields from an IR experiment built from this template."""
  if experiment.protocol.template != TEMPLATE.id:
    raise ValueError(f"experiment uses template {experiment.protocol.template!r}, not {TEMPLATE.id!r}")
  if experiment.protocol.detached:
    raise ValueError("the experiment's operations were edited by hand; it no longer matches the template")
  values = experiment.protocol.values()
  config = {k: values[k] for k in _CONFIG_FIELDS}
  config["plates"] = int(config["plates"])
  config["shake_rpm"] = int(config["shake_rpm"])
  config["wavelength_nm"] = int(values["wavelength_nm"])
  config["incubation_min"] = values["incubation_min"]
  config["title"] = experiment.name
  return config
