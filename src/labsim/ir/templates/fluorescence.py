"""Fluorescence assay with long incubation (the example from the project specification):

  "Fluorescence assay using two 96-well plates. Transfer 200 uL of media, add 50 uL of reagent,
   incubate at 37 C for 24 hours, and measure fluorescence."

Excitation and emission wavelengths depend on the fluorophore and are not in that description,
so they are required parameters with no default: the experiment stays invalid until someone
provides them. CO2 is filled in as an assumption and flagged as such.
"""

from __future__ import annotations

from typing import Any, Dict, List

from labsim.ir.labware import column_range
from labsim.ir.models import InstrumentRole, Operation, Resource, Source, WellRef
from labsim.ir.templates.absorbance import _MOVE_S, transfer_estimate
from labsim.ir.templates.base import Generated, ParameterSpec, ProtocolTemplate

PLATE = "cor_96_wellplate_360uL_Fb"
MEDIA_RESERVOIR = "agenbio_1_troughplate_190mL_Fl"
REAGENT_RESERVOIR = "celltreat_12_troughplate_15mL_Vb"
MEDIA_DEAD_UL = 10_000.0
REAGENT_DEAD_UL = 1_000.0
_READ_S = 5.0 + 96 * 0.5  # fluorescence reads are slower than absorbance (estimate)

PARAMETERS = [
  ParameterSpec("plates", "Assay plates", "integer", default=2, min=1, max=4),
  ParameterSpec("columns", "Columns per plate", "integer", default=12, min=1, max=12),
  ParameterSpec("media_volume_ul", "Media per well", "number", "uL", default=200.0, min=1, max=360),
  ParameterSpec("reagent_volume_ul", "Reagent per well", "number", "uL", default=50.0, min=1, max=360),
  ParameterSpec("temperature_c", "Incubation temperature", "number", "C", default=37.0, min=4, max=60),
  ParameterSpec("incubation_h", "Incubation time", "number", "h", default=24.0, min=0.01, max=24 * 14),
  ParameterSpec("co2_percent", "CO2", "number", "%", default=5.0, min=0, max=20,
                default_source=Source.ASSUMPTION,
                default_note="usual for mammalian cell culture; not stated in the request"),
  ParameterSpec("excitation_nm", "Excitation wavelength", "number", "nm", min=250, max=900,
                description="Depends on the fluorophore; must be provided"),
  ParameterSpec("emission_nm", "Emission wavelength", "number", "nm", min=280, max=900,
                description="Depends on the fluorophore; must be provided"),
]


def _check(values: Dict[str, Any]) -> List[str]:
  total = values["media_volume_ul"] + values["reagent_volume_ul"]
  if total > 360:
    return [f"media + reagent = {total:g} uL is more than a well holds (360 uL)"]
  if values["emission_nm"] <= values["excitation_nm"]:
    return ["emission wavelength must be longer than excitation"]
  return []


def _build(values: Dict[str, Any]) -> Generated:
  plates, columns = int(values["plates"]), int(values["columns"])
  media, reagent = float(values["media_volume_ul"]), float(values["reagent_volume_ul"])
  duration_s = float(values["incubation_h"]) * 3600

  roles = [
    InstrumentRole(id="liquid_handler", name="Liquid handler", capabilities=["pipetting"]),
    InstrumentRole(id="plate_mover", name="Plate mover", capabilities=["plate_transport"]),
    InstrumentRole(id="incubator", name="CO2 incubator", capabilities=["incubation"]),
    InstrumentRole(id="reader", name="Fluorescence reader", capabilities=["fluorescence"]),
  ]
  resources = [
    Resource(id="media_reservoir", name="Media reservoir", kind="reservoir",
             labware_type=MEDIA_RESERVOIR, location="liquid_handler", source=Source.TEMPLATE),
    Resource(id="media", name="Culture media", kind="reagent", source=Source.TEMPLATE,
             container=WellRef(labware="media_reservoir", wells="A1"),
             volume_ul_per_well=plates * columns * 8 * media + MEDIA_DEAD_UL),
    Resource(id="reagent_reservoir", name="Reagent reservoir", kind="reservoir",
             labware_type=REAGENT_RESERVOIR, location="liquid_handler", source=Source.TEMPLATE),
    Resource(id="reagent", name="Assay reagent", kind="reagent", source=Source.TEMPLATE,
             container=WellRef(labware="reagent_reservoir", wells=f"A1:A{plates}"),
             volume_ul_per_well=columns * 8 * reagent + REAGENT_DEAD_UL),
    Resource(id="media_tips", name="Tips 1000 uL (media)", kind="tip_rack",
             labware_type="hamilton_96_tiprack_1000uL_filter", location="liquid_handler",
             source=Source.TEMPLATE),
  ]
  ops: List[Operation] = []
  for p in range(1, plates + 1):
    plate, g = f"assay{p}", f"P{p}"
    resources += [
      Resource(id=plate, name=f"Assay plate {p}", kind="plate", labware_type=PLATE,
               location="liquid_handler", source=Source.TEMPLATE),
      Resource(id=f"reagent_tips{p}", name=f"Tips 300 uL (reagent, plate {p})", kind="tip_rack",
               labware_type="hamilton_96_tiprack_300uL_filter", location="liquid_handler",
               source=Source.TEMPLATE),
    ]
    dest = [{"destination": {"labware": plate, "wells": column_range(c)}} for c in range(1, columns + 1)]

    def op(suffix: str, **kwargs: Any) -> Operation:
      return Operation(id=f"p{p}_{suffix}", group=g, source=Source.TEMPLATE, **kwargs)

    chain = [
      op("add_media", type="transfer", instrument="liquid_handler", description=f"Add {media:g} uL media",
         parameters={"source": {"labware": "media_reservoir", "wells": "A1"},
                     "steps": [{**d, "volume_ul": media} for d in dest],
                     "tips": {"labware": "media_tips", "wells": column_range(p)}, "liquid": "media"},
         inputs=["media_reservoir", "media_tips"], outputs=[plate],
         estimated_duration_s=transfer_estimate([media] * columns)),
      op("add_reagent", type="transfer", instrument="liquid_handler",
         description=f"Add {reagent:g} uL reagent, fresh tips per column",
         parameters={"source": {"labware": "reagent_reservoir", "wells": f"A{p}"},
                     "steps": [{**d, "volume_ul": reagent} for d in dest], "change_tips": "per_step",
                     "tips": {"labware": f"reagent_tips{p}", "wells": f"A1:H{columns}"}, "liquid": "reagent"},
         inputs=["reagent_reservoir", f"reagent_tips{p}"], outputs=[plate],
         estimated_duration_s=round(transfer_estimate([reagent] * columns) + (columns - 1) * 11, 1)),
      op("load_incubator", type="move_labware", instrument="plate_mover",
         description="Move plate into the incubator",
         parameters={"labware": plate, "destination": "incubator"}, inputs=[plate],
         estimated_duration_s=_MOVE_S + 20),
      op("incubate", type="incubate", instrument="incubator",
         description=f"Incubate {values['temperature_c']:g} C, {values['co2_percent']:g}% CO2, "
                     f"{values['incubation_h']:g} h",
         parameters={"labware": plate, "duration_s": duration_s, "temperature_c": values["temperature_c"],
                     "co2_percent": values["co2_percent"]},
         parameter_sources={"co2_percent": Source.ASSUMPTION} if values.get("co2_percent") == 5.0 else {},
         inputs=[plate], outputs=[plate], estimated_duration_s=duration_s, duration_source=Source.USER),
      op("move_to_reader", type="move_labware", instrument="plate_mover",
         description="Move plate to the reader",
         parameters={"labware": plate, "destination": "reader"}, inputs=[plate],
         estimated_duration_s=_MOVE_S + 20),
      op("read", type="detect", instrument="reader", description="Read fluorescence",
         parameters={"labware": plate, "mode": "fluorescence",
                     "excitation_nm": values.get("excitation_nm"), "emission_nm": values.get("emission_nm")},
         inputs=[plate], estimated_duration_s=_READ_S),
      op("return", type="move_labware", instrument="plate_mover", description="Return plate",
         parameters={"labware": plate, "destination": "home"}, inputs=[plate],
         estimated_duration_s=_MOVE_S),
    ]
    for previous, current in zip(chain, chain[1:]):
      current.dependencies.append(previous.id)
    ops += chain

  ex, em = values.get("excitation_nm"), values.get("emission_nm")
  wavelengths = f"Ex {ex:g} / Em {em:g} nm" if ex is not None and em is not None else "Ex/Em not set"
  procedure = [
    f"For each of {plates} plate(s), columns 1-{columns}: add {media:g} uL media, then {reagent:g} uL "
    "reagent with fresh tips per column.",
    f"Incubate at {values['temperature_c']:g} C, {values['co2_percent']:g}% CO2 for "
    f"{values['incubation_h']:g} h.",
    f"Read fluorescence ({wavelengths}), then return the plate.",
  ]
  assumptions = [
    "Plates start empty; seeding cells is not part of this protocol. Add a step if the assay needs it.",
    "Fresh tips for every reagent column so the reagent reservoir is not contaminated.",
    f"Dead volume: {MEDIA_DEAD_UL / 1000:g} mL media, {REAGENT_DEAD_UL / 1000:g} mL reagent per reservoir well.",
  ]
  return Generated(roles, resources, ops, procedure, assumptions)


TEMPLATE = ProtocolTemplate(
  id="fluorescence_incubation_assay",
  name="Fluorescence assay with incubation",
  description="Media and reagent into 96-well plates, long CO2 incubation, fluorescence read.",
  objective="Measure fluorescence after reagent incubation",
  parameters=PARAMETERS, build=_build, check=_check,
)
