"""Build a simulated workcell from an experiment, its lab layout and instrument definitions.

  - Every lab instance a role can use becomes a Machine. Definitions whose PyLabRobot binding
    names a labsim simulator get a real PyLabRobot front end on that simulator (liquid handler,
    heater-shaker, plate reader). Everything else is virtual: it spends the operation's
    estimated time and keeps state.
  - Labware that starts on a liquid handler is placed on its deck: tip racks on tip carriers,
    plates and reservoirs on plate carriers, packed from track 1. PyLabRobot-backed machines are
    placed on that deck after the carriers when they fit, so the liquid handler's gripper can
    reach them; otherwise they stand alone and moves to them are virtual.
  - Reagents and samples are filled into their wells in the simulator's World, with species
    registered from their composition and optical properties.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from pylabrobot.legacy.heating_shaking import HeaterShaker
from pylabrobot.legacy.liquid_handling import LiquidHandler
from pylabrobot.legacy.plate_reading import PlateReader
import pylabrobot.resources as plr
from pylabrobot.resources import Coordinate
from pylabrobot.resources.hamilton import STARDeck, STARLetDeck

from labsim.backends import SimHeaterShakerBackend, SimLiquidHandlerBackend, SimPlateReaderBackend, SimSTARBackend
from labsim.ir.labware import LABWARE_TYPES, parse_wells
from labsim.ir.models import LABWARE_KINDS, LIQUID_KINDS, Experiment, ResourceKind
from labsim.simulation import Simulation
from labsim.twin.models import InstrumentDefinition, LabLayout
from labsim.world import Species

SITES_PER_CARRIER = 5
CARRIER_TRACKS = 6


class WorkcellError(Exception):
  pass


@dataclass
class Machine:
  instance_id: str
  name: str
  kind: str  # liquid_handler | heater_shaker | plate_reader | virtual
  plr: Any = None  # the PyLabRobot front end
  deck_of: Optional[str] = None  # instance id of the liquid handler whose deck it stands on


@dataclass
class Workcell:
  sim: Simulation
  machines: Dict[str, Machine]
  labware: Dict[str, Any]  # resource id -> PyLabRobot resource
  home: Dict[str, Tuple[Optional[str], Any]]  # resource id -> (instance id, holder on a deck or None)
  location: Dict[str, Optional[str]]  # resource id -> instance id it is on now
  warnings: List[str] = field(default_factory=list)

  def machine(self, instance_id: Optional[str]) -> Optional[Machine]:
    return self.machines.get(instance_id) if instance_id else None


def _kind(definition: Optional[InstrumentDefinition]) -> str:
  backend = (definition.plr.simulation_backend or "") if definition and definition.plr else ""
  if backend.endswith(("SimSTARBackend", "SimLiquidHandlerBackend")):
    return "liquid_handler"
  if backend.endswith("SimHeaterShakerBackend"):
    return "heater_shaker"
  if backend.endswith("SimPlateReaderBackend"):
    return "plate_reader"
  return "virtual"


def _species(x: Experiment) -> List[Species]:
  found: Dict[str, Species] = {}
  for r in x.resources:
    if r.kind not in LIQUID_KINDS:
      continue
    absorptivity = {int(float(k)): float(v) for k, v in (r.properties.get("absorptivity_per_m_cm") or {}).items()}
    fluorescence = {}
    for key, v in (r.properties.get("fluorescence_rfu_per_um") or {}).items():
      ex, em = str(key).split("/")
      fluorescence[(int(ex), int(em))] = float(v)
    for name in r.composition:
      if name not in found:
        found[name] = Species(name, absorptivity=absorptivity, fluorescence=fluorescence)
  return list(found.values())


def build_workcell(
  sim: Simulation, x: Experiment, layout: Optional[LabLayout],
  definitions: Mapping[str, InstrumentDefinition], instance_ids: List[str],
  role_instance: Mapping[str, str],
) -> Workcell:
  """`instance_ids`: every instance the dispatcher may use; `role_instance`: the instance each
  role starts on (where labware with that location lives)."""
  names = {i.id: i for i in (layout.instruments if layout else [])}
  machines: Dict[str, Machine] = {}
  for iid in instance_ids:
    inst = names.get(iid)
    definition = definitions.get(inst.definition_id) if inst else None
    kind = _kind(definition)
    name = inst.name if inst else iid
    if kind == "liquid_handler":
      backend_name = definition.plr.simulation_backend or ""
      backend = SimSTARBackend(sim, name=iid) if backend_name.endswith("SimSTARBackend") else SimLiquidHandlerBackend(sim, name=iid)
      deck = STARDeck() if (definition.capacity.get("deck_tracks") or 30) > 30 else STARLetDeck()
      machines[iid] = Machine(iid, name, kind, LiquidHandler(backend=backend, deck=deck))
    elif kind == "heater_shaker":
      machines[iid] = Machine(iid, name, kind, HeaterShaker(
        name=iid, size_x=147.0, size_y=104.0, size_z=70.0, backend=SimHeaterShakerBackend(sim, name=iid),
        child_location=Coordinate(9.66, 9.26, 65.0)))
    elif kind == "plate_reader":
      machines[iid] = Machine(iid, name, kind, PlateReader(
        name=iid, size_x=128.0, size_y=86.0, size_z=40.0, backend=SimPlateReaderBackend(sim, name=iid)))
    else:
      machines[iid] = Machine(iid, name, "virtual")

  # Labware objects.
  labware: Dict[str, Any] = {}
  for r in x.resources:
    if r.kind in LABWARE_KINDS:
      factory = getattr(plr, LABWARE_TYPES[r.labware_type].plr_factory)
      labware[r.id] = factory(name=r.id)

  # Decks.
  home: Dict[str, Tuple[Optional[str], Any]] = {}
  location: Dict[str, Optional[str]] = {}
  lh_ids = [iid for iid, m in machines.items() if m.kind == "liquid_handler"]
  for r in x.resources:
    if r.kind not in LABWARE_KINDS:
      continue
    location[r.id] = role_instance.get(r.location) if r.location else None
  for lh_id in lh_ids:
    deck = machines[lh_id].plr.deck
    tips = [r.id for r in x.resources if r.kind == ResourceKind.TIP_RACK and location.get(r.id) == lh_id]
    plates = [r.id for r in x.resources if r.kind in (ResourceKind.PLATE, ResourceKind.RESERVOIR) and location.get(r.id) == lh_id]
    track = 1
    end_x = 100.0
    for group, carrier_factory, prefix in ((tips, plr.hamilton_tip_carrier_L5, "tip_carrier"),
                                           (plates, plr.hamilton_plate_carrier_L5_ac, "plate_carrier")):
      for start in range(0, len(group), SITES_PER_CARRIER):
        carrier = carrier_factory(name=f"{lh_id}_{prefix}_{start // SITES_PER_CARRIER + 1}")
        for site, rid in enumerate(group[start:start + SITES_PER_CARRIER]):
          carrier[site] = labware[rid]
          home[rid] = (lh_id, labware[rid].parent)
        try:
          deck.assign_child_resource(carrier, track=track)
        except Exception as e:
          raise WorkcellError(f"the deck of {machines[lh_id].name} has no room for {carrier.name}: {e}") from None
        end_x = carrier.get_absolute_location().x + carrier.get_size_x()
        track += CARRIER_TRACKS
    # PyLabRobot machines beside the carriers, within the gripper's reach when they fit.
    x_pos = end_x + 15.0
    for iid, m in machines.items():
      if m.kind not in ("heater_shaker", "plate_reader") or m.deck_of is not None:
        continue
      if x_pos + m.plr.get_size_x() > deck.get_size_x():
        continue
      try:
        deck.assign_child_resource(m.plr, location=Coordinate(x_pos, 150.0, 100.0))
      except Exception:
        continue
      m.deck_of = lh_id
      x_pos += m.plr.get_size_x() + 15.0

  for r in x.resources:
    if r.kind in LABWARE_KINDS and r.id not in home:
      home[r.id] = (location.get(r.id), None)  # off-deck (e.g. starts in an incubator): tracked virtually
      machine = machines.get(location.get(r.id) or "")
      if machine is not None and machine.kind in ("heater_shaker", "plate_reader"):
        machine.plr.assign_child_resource(labware[r.id])

  # Liquids.
  warnings: List[str] = []
  species = _species(x)
  sim.world.register(*species)
  for r in x.resources:
    if r.kind in LIQUID_KINDS and r.container is not None:
      holder = labware.get(r.container.labware)
      if holder is None:
        continue
      for w in parse_wells(r.container.wells):
        sim.world.fill(holder.get_well(w), r.volume_ul_per_well or 0.0, **r.composition)
  fluorescent = any(s.fluorescence for s in species)
  if any(op.type.value == "detect" and op.parameters.get("mode") == "fluorescence" for op in x.operations) and not fluorescent:
    warnings.append("no species has fluorescence properties: simulated fluorescence reads are background only")
  return Workcell(sim, machines, labware, home, location, warnings)
