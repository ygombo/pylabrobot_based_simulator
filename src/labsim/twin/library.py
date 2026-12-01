"""Built-in instrument definitions.

Dimensions and processing times are typical values for each class of equipment, rounded, and
marked data_source="estimate". They are starting points, not specifications: override them per
instance, or add definitions with measured values (data_source="measured" or "vendor_datasheet").
"""

from __future__ import annotations

from typing import Dict, List

from labsim.twin.models import (
  Category,
  Dimensions,
  InstrumentDefinition,
  OperationType as Op,
  PlrBinding,
  Port,
  Range,
)

_LEGACY = "pylabrobot.legacy"


def _front_port(depth: float, height: float, name: str = "plate_io") -> Port:
  """A labware port on the front face, at the top."""
  return Port(name=name, x_mm=0.0, y_mm=-depth / 2, z_mm=height)


def _define(
  id: str, name: str, category: Category, size: tuple, color: str, description: str = "",
  capabilities: List[str] = (), operations: List[Op] = (), times: Dict[str, float] = None,
  capacity: Dict[str, int] = None, requirements: List[str] = (), interfaces: List[str] = (),
  plr: PlrBinding = None, ports: List[Port] = None, metadata: Dict = None,
  limits: Dict[str, tuple] = None,
) -> InstrumentDefinition:
  width, depth, height = size
  return InstrumentDefinition(
    id=id, name=name, category=category, description=description,
    dimensions=Dimensions(width_mm=width, depth_mm=depth, height_mm=height), color=color,
    capabilities=list(capabilities), supported_operations=list(operations),
    processing_time_estimates_s=times or {}, capacity=capacity or {},
    resource_requirements=list(requirements), interfaces=list(interfaces), plr=plr,
    ports=ports if ports is not None else (
      [] if category == Category.FURNITURE else [_front_port(depth, height)]
    ),
    builtin=True, metadata=metadata or {},
    limits={k: Range(min=lo, max=hi) for k, (lo, hi) in (limits or {}).items()},
  )


BUILTIN_DEFINITIONS: List[InstrumentDefinition] = [
  # Liquid handling.
  _define(
    "liquid_handler_8ch", "Liquid handler, 8 channels + gripper", Category.LIQUID_HANDLING,
    (1250, 800, 900), "#3b82f6",
    "Deck-based pipetting robot (Hamilton STARlet class): 8 independent channels and a plate "
    "gripper. Runs on labsim's SimSTARBackend in simulation.",
    ["liquid_handling", "pipetting", "plate_transport", "tip_handling"],
    [Op.ASPIRATE, Op.DISPENSE, Op.TRANSFER, Op.MIX, Op.MOVE_LABWARE, Op.LOAD_LABWARE,
     Op.UNLOAD_LABWARE],
    {"aspirate": 4, "dispense": 3, "transfer": 15, "move_labware": 18},
    {"deck_tracks": 30, "channels": 8}, ["tips", "power", "compressed_air"], ["usb"],
    PlrBinding(frontend=f"{_LEGACY}.liquid_handling.LiquidHandler",
               simulation_backend="labsim.backends.SimSTARBackend",
               hardware_backend=f"{_LEGACY}.liquid_handling.backends.hamilton.STAR_backend.STARBackend"),
    limits={"volume_ul": (0.5, 1000)},
  ),
  _define(
    "liquid_handler_96", "Liquid handler, 96-channel head", Category.LIQUID_HANDLING,
    (1750, 800, 900), "#2563eb",
    "Large deck pipetting robot (Hamilton STAR class) with 8 channels and a 96-channel head.",
    ["liquid_handling", "pipetting", "pipetting_96", "plate_transport", "tip_handling"],
    [Op.ASPIRATE, Op.DISPENSE, Op.TRANSFER, Op.MIX, Op.MOVE_LABWARE, Op.LOAD_LABWARE,
     Op.UNLOAD_LABWARE],
    {"aspirate": 4, "dispense": 3, "transfer": 12, "move_labware": 18},
    {"deck_tracks": 54, "channels": 96}, ["tips", "power", "compressed_air"], ["usb"],
    PlrBinding(frontend=f"{_LEGACY}.liquid_handling.LiquidHandler",
               simulation_backend="labsim.backends.SimLiquidHandlerBackend"),
    limits={"volume_ul": (0.5, 1000)},
  ),
  _define(
    "reagent_dispenser", "Bulk reagent dispenser", Category.LIQUID_HANDLING,
    (350, 450, 300), "#60a5fa",
    "Peristaltic or valve dispenser that fills whole plates with one reagent.",
    ["liquid_handling", "bulk_dispense"], [Op.DISPENSE],
    {"dispense": 20}, {"plates": 1}, ["power"], ["usb"],
    limits={"volume_ul": (0.5, 2500)},
  ),
  _define(
    "plate_washer", "Microplate washer", Category.LIQUID_HANDLING,
    (400, 450, 350), "#93c5fd", "Aspirates and dispenses wash buffer across a plate.",
    ["liquid_handling", "plate_wash"], [Op.WASH], {"wash": 90}, {"plates": 1},
    ["power", "wash_buffer", "waste"], ["usb"],
  ),
  # Plate handling.
  _define(
    "plate_hotel", "Plate hotel, 10 positions", Category.PLATE_HANDLING,
    (200, 300, 600), "#a78bfa", "Static rack the robot arm can reach; buffer storage for plates.",
    ["plate_storage"], [Op.STORE], {"store": 0}, {"plates": 10},
  ),
  _define(
    "plate_sealer", "Plate sealer", Category.PLATE_HANDLING,
    (300, 500, 300), "#8b5cf6", "Heat-seals plates with foil.",
    ["plate_seal"], [Op.SEAL], {"seal": 10}, {"plates": 1}, ["power", "seal_film"], ["serial"],
  ),
  _define(
    "plate_peeler", "Plate seal peeler", Category.PLATE_HANDLING,
    (300, 450, 300), "#7c3aed", "Removes plate seals.",
    ["plate_peel"], [Op.PEEL], {"peel": 15}, {"plates": 1}, ["power"], ["serial"],
  ),
  # Incubation.
  _define(
    "incubator_co2", "Automated CO2 incubator", Category.INCUBATION,
    (600, 650, 900), "#f97316",
    "Plate incubator with an automated transfer door and internal storage (Cytomat class).",
    ["incubation", "temperature_control", "co2_control", "humidity_control", "plate_storage"],
    [Op.INCUBATE, Op.STORE, Op.LOAD_LABWARE, Op.UNLOAD_LABWARE],
    {"load_labware": 20, "unload_labware": 20}, {"plates": 42},
    ["power", "co2"], ["ethernet"],
    PlrBinding(frontend=f"{_LEGACY}.storage.Incubator"),
    limits={"temperature_c": (25, 50), "co2_percent": (0, 20)},
  ),
  _define(
    "heater_shaker", "Heater-shaker", Category.INCUBATION,
    (150, 110, 80), "#fb923c",
    "Bench or deck heater-shaker for one plate. Runs on labsim's SimHeaterShakerBackend.",
    ["heating", "shaking", "temperature_control"], [Op.SHAKE, Op.HEAT, Op.INCUBATE],
    {"shake": 300, "heat": 600}, {"plates": 1}, ["power"], ["usb"],
    PlrBinding(frontend=f"{_LEGACY}.heating_shaking.HeaterShaker",
               simulation_backend="labsim.backends.SimHeaterShakerBackend"),
    # Heats only: it cannot cool below room temperature.
    limits={"temperature_c": (22, 105), "shake_rpm": (200, 3000)},
  ),
  _define(
    "thermocycler", "Thermocycler", Category.INCUBATION,
    (300, 450, 300), "#ea580c", "PCR thermocycler with automated lid.",
    ["thermocycling", "temperature_control"], [Op.HEAT, Op.COOL, Op.INCUBATE],
    {"incubate": 3600}, {"plates": 1}, ["power"], ["usb"],
    PlrBinding(frontend=f"{_LEGACY}.thermocycling.Thermocycler"),
    limits={"temperature_c": (4, 99)},
  ),
  # Centrifugation.
  _define(
    "plate_centrifuge", "Plate centrifuge", Category.CENTRIFUGATION,
    (500, 600, 450), "#eab308", "Benchtop centrifuge with automated loading for plates.",
    ["centrifugation"], [Op.CENTRIFUGE, Op.LOAD_LABWARE, Op.UNLOAD_LABWARE],
    {"centrifuge": 300, "load_labware": 15}, {"plates": 2}, ["power"], ["usb"],
    PlrBinding(frontend=f"{_LEGACY}.centrifuge.Centrifuge"),
    limits={"speed_g": (50, 3000)},
  ),
  # Detection and analysis.
  _define(
    "plate_reader_multimode", "Multimode plate reader", Category.DETECTION,
    (450, 500, 350), "#10b981",
    "Absorbance, fluorescence and luminescence reader. Runs on labsim's SimPlateReaderBackend.",
    ["absorbance", "fluorescence", "luminescence"], [Op.DETECT, Op.LOAD_LABWARE, Op.UNLOAD_LABWARE],
    {"detect": 60, "load_labware": 3}, {"plates": 1}, ["power"], ["usb"],
    PlrBinding(frontend=f"{_LEGACY}.plate_reading.PlateReader",
               simulation_backend="labsim.backends.SimPlateReaderBackend"),
    limits={"wavelength_nm": (230, 1000), "excitation_nm": (250, 900), "emission_nm": (280, 900)},
  ),
  _define(
    "plate_reader_absorbance", "Absorbance plate reader", Category.DETECTION,
    (300, 400, 200), "#34d399", "Compact absorbance-only reader.",
    ["absorbance"], [Op.DETECT], {"detect": 30}, {"plates": 1}, ["power"], ["usb"],
    PlrBinding(frontend=f"{_LEGACY}.plate_reading.PlateReader",
               simulation_backend="labsim.backends.SimPlateReaderBackend"),
    limits={"wavelength_nm": (230, 1000)},
  ),
  _define(
    "plate_imager", "Plate imager", Category.DETECTION,
    (500, 550, 450), "#059669", "Automated microscope for plate imaging.",
    ["imaging", "fluorescence"], [Op.DETECT], {"detect": 300}, {"plates": 1}, ["power"], ["usb"],
    limits={"excitation_nm": (350, 750), "emission_nm": (400, 800)},
  ),
  # Storage.
  _define(
    "plate_carousel", "Plate storage carousel", Category.STORAGE,
    (450, 450, 1100), "#64748b", "Rotating stacker for plates and tip racks.",
    ["plate_storage", "tip_storage"], [Op.STORE, Op.LOAD_LABWARE, Op.UNLOAD_LABWARE],
    {"load_labware": 15, "unload_labware": 15}, {"plates": 120}, ["power"], ["ethernet"],
  ),
  _define(
    "fridge_4c", "Automated 4 C store", Category.STORAGE,
    (700, 750, 1800), "#475569", "Refrigerated plate store with an automated door.",
    ["plate_storage", "cold_storage", "temperature_control"],
    [Op.STORE, Op.LOAD_LABWARE, Op.UNLOAD_LABWARE],
    {"load_labware": 25, "unload_labware": 25}, {"plates": 200}, ["power"], ["ethernet"],
  ),
  # Robotic handling.
  _define(
    "robot_arm", "Plate-handling robot arm", Category.ROBOTIC_HANDLING,
    (250, 250, 900), "#ef4444",
    "Collaborative arm with a plate gripper that moves labware between instruments. The box is "
    "its folded envelope; capacity.reach_mm is how far it reaches from its base centre.",
    ["plate_transport"], [Op.MOVE_LABWARE], {"move_labware": 15}, {"reach_mm": 900},
    ["power"], ["ethernet"], ports=[],
  ),
  _define(
    "robot_rail", "Linear rail for robot arm", Category.ROBOTIC_HANDLING,
    (3000, 300, 150), "#f87171", "Floor or bench rail that extends a robot arm's reach.",
    ["robot_rail"], [], {}, {"travel_mm": 2700}, ["power"], ["ethernet"], ports=[],
  ),
  # Benches and furniture: things other equipment stands on.
  _define(
    "bench_1500", "Lab bench 1500 x 750", Category.FURNITURE, (1500, 750, 900), "#c8b89a",
    "Bench top at 900 mm. Place instruments on it at z = 900.",
  ),
  _define(
    "bench_2000", "Lab bench 2000 x 900", Category.FURNITURE, (2000, 900, 900), "#bfae8c",
    "Bench top at 900 mm.",
  ),
  _define(
    "cart_800", "Mobile instrument cart", Category.FURNITURE, (800, 600, 750), "#a8a29e",
    "Top at 750 mm.",
  ),
  # Custom.
  _define(
    "custom_box", "Custom instrument", Category.CUSTOM, (500, 500, 500), "#9ca3af",
    "Generic box for equipment that is not in the library yet. Set its dimensions per instance.",
    capabilities=["custom"], operations=[Op.CUSTOM],
  ),
]
