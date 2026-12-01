"""Laboratory digital twin: instrument definitions, instrument instances and lab layouts.

Conventions (shared by every module that touches space, including the 3D workspace):
  - Unit: millimetres. Angles: degrees.
  - Right-handed, Z up. The lab floor is the plane z = 0; the workspace spans
    0 <= x <= width_mm, 0 <= y <= depth_mm, 0 <= z <= height_mm.
  - An instrument's pose is the centre of its footprint (x, y) and its bottom face (z), plus a
    rotation about +Z, counter-clockwise seen from above. Its width runs along the local x axis,
    its depth along local y. (PyLabRobot locates resources by their front-left-bottom corner;
    adapters convert.)

A definition says what a kind of equipment is and can do; an instance is one unit of it placed in
a lab. Instances may override the definition's dimensions and colour.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

LAYOUT_SCHEMA_VERSION = 1
DEFINITION_SCHEMA_VERSION = 1

ID_PATTERN = r"^[a-z0-9][a-z0-9_\-]{0,63}$"
COLOR_PATTERN = r"^#[0-9a-fA-F]{6}$"
MAX_EXTENT_MM = 50_000.0


def utc_now() -> datetime:
  return datetime.now(timezone.utc).replace(microsecond=0)


def slugify(text: str, fallback: str = "item") -> str:
  slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:48]
  return slug or fallback


class _Model(BaseModel):
  model_config = ConfigDict(extra="forbid", validate_assignment=True)


class Category(str, Enum):
  LIQUID_HANDLING = "liquid_handling"
  PLATE_HANDLING = "plate_handling"
  INCUBATION = "incubation"
  CENTRIFUGATION = "centrifugation"
  DETECTION = "detection"
  STORAGE = "storage"
  ROBOTIC_HANDLING = "robotic_handling"
  FURNITURE = "furniture"
  CUSTOM = "custom"


CATEGORY_LABELS = {
  Category.LIQUID_HANDLING: "Liquid Handling",
  Category.PLATE_HANDLING: "Plate Handling",
  Category.INCUBATION: "Incubation",
  Category.CENTRIFUGATION: "Centrifugation",
  Category.DETECTION: "Detection and Analysis",
  Category.STORAGE: "Storage",
  Category.ROBOTIC_HANDLING: "Robotic Handling",
  Category.FURNITURE: "Benches and Furniture",
  Category.CUSTOM: "Custom Instruments",
}


class OperationType(str, Enum):
  """Operation vocabulary shared with the (upcoming) Experiment IR and workflow engine."""

  ASPIRATE = "aspirate"
  DISPENSE = "dispense"
  TRANSFER = "transfer"
  MIX = "mix"
  WASH = "wash"
  INCUBATE = "incubate"
  SHAKE = "shake"
  HEAT = "heat"
  COOL = "cool"
  CENTRIFUGE = "centrifuge"
  DETECT = "detect"
  STORE = "store"
  SEAL = "seal"
  PEEL = "peel"
  MOVE_LABWARE = "move_labware"
  LOAD_LABWARE = "load_labware"
  UNLOAD_LABWARE = "unload_labware"
  WAIT = "wait"
  CUSTOM = "custom"


class DataSource(str, Enum):
  """Where numbers in a definition come from. Anything not measured is labelled as such."""

  ESTIMATE = "estimate"
  VENDOR_DATASHEET = "vendor_datasheet"
  MEASURED = "measured"
  USER = "user"


class InstrumentState(str, Enum):
  IDLE = "idle"
  BUSY = "busy"
  ERROR = "error"
  OFFLINE = "offline"
  MAINTENANCE = "maintenance"


class Dimensions(_Model):
  width_mm: float = Field(gt=0, le=MAX_EXTENT_MM, description="Along local x")
  depth_mm: float = Field(gt=0, le=MAX_EXTENT_MM, description="Along local y")
  height_mm: float = Field(gt=0, le=MAX_EXTENT_MM, description="Along z")


class Pose(_Model):
  x_mm: float = Field(ge=-MAX_EXTENT_MM, le=MAX_EXTENT_MM)
  y_mm: float = Field(ge=-MAX_EXTENT_MM, le=MAX_EXTENT_MM)
  z_mm: float = Field(default=0.0, ge=0, le=MAX_EXTENT_MM)
  rotation_deg: float = Field(default=0.0, description="About +Z, counter-clockwise from above")

  @field_validator("rotation_deg")
  @classmethod
  def _normalize_rotation(cls, value: float) -> float:
    value = value % 360.0
    return 0.0 if abs(value - 360.0) < 1e-9 else round(value, 6)


class Port(_Model):
  """A place where labware enters or leaves the instrument, in the instrument's local frame
  (relative to the pose origin, before rotation). Used later for transfer paths."""

  name: str = Field(min_length=1, max_length=64)
  x_mm: float = 0.0
  y_mm: float = 0.0
  z_mm: float = 0.0
  kind: str = Field(default="plate_io", pattern=r"^[a-z_]{1,32}$")


class Range(_Model):
  """Inclusive operating range of one parameter, e.g. temperature_c 4-105."""

  min: Optional[float] = None
  max: Optional[float] = None

  @model_validator(mode="after")
  def _ordered(self) -> "Range":
    if self.min is not None and self.max is not None and self.min > self.max:
      raise ValueError(f"min {self.min} > max {self.max}")
    return self

  def contains(self, value: float) -> bool:
    return (self.min is None or value >= self.min) and (self.max is None or value <= self.max)

  def describe(self) -> str:
    if self.min is not None and self.max is not None:
      return f"{self.min:g}-{self.max:g}"
    return f">= {self.min:g}" if self.min is not None else f"<= {self.max:g}"


class PlrBinding(_Model):
  """How a definition maps onto PyLabRobot, for the simulation and hardware adapters."""

  frontend: str = Field(description="PLR front end class, e.g. pylabrobot.legacy.plate_reading.PlateReader")
  simulation_backend: Optional[str] = Field(default=None, description="Import path of a simulator")
  hardware_backend: Optional[str] = Field(default=None, description="Import path of a real driver")


class InstrumentDefinition(_Model):
  schema_version: int = DEFINITION_SCHEMA_VERSION
  id: str = Field(pattern=ID_PATTERN)
  name: str = Field(min_length=1, max_length=120)
  category: Category
  description: str = Field(default="", max_length=2000)
  dimensions: Dimensions
  color: str = Field(default="#8a94a6", pattern=COLOR_PATTERN)
  capabilities: List[str] = Field(default_factory=list)
  supported_operations: List[OperationType] = Field(default_factory=list)
  capacity: Dict[str, int] = Field(default_factory=dict, description="e.g. {'plates': 22}")
  processing_time_estimates_s: Dict[str, float] = Field(
    default_factory=dict, description="Typical seconds per operation type; estimates"
  )
  resource_requirements: List[str] = Field(default_factory=list)
  limits: Dict[str, Range] = Field(
    default_factory=dict,
    description="Operating ranges keyed by operation parameter name, e.g. temperature_c, "
                "shake_rpm, volume_ul, wavelength_nm. Experiments are checked against them.",
  )
  ports: List[Port] = Field(default_factory=list)
  interfaces: List[str] = Field(default_factory=list, description="e.g. usb, serial, ethernet, sila2")
  plr: Optional[PlrBinding] = None
  data_source: DataSource = DataSource.ESTIMATE
  builtin: bool = False
  metadata: Dict[str, Any] = Field(default_factory=dict)

  @field_validator("capabilities", "resource_requirements", "interfaces")
  @classmethod
  def _slugs(cls, values: List[str]) -> List[str]:
    for value in values:
      if not re.fullmatch(r"[a-z0-9][a-z0-9_.\-]{0,63}", value):
        raise ValueError(f"{value!r} must be lower-case letters, digits, '_', '-' or '.'")
    return list(dict.fromkeys(values))

  @field_validator("capacity")
  @classmethod
  def _capacity(cls, values: Dict[str, int]) -> Dict[str, int]:
    if any(v < 0 for v in values.values()):
      raise ValueError("capacities must be >= 0")
    return values

  @field_validator("processing_time_estimates_s")
  @classmethod
  def _durations(cls, values: Dict[str, float]) -> Dict[str, float]:
    if any(v < 0 for v in values.values()):
      raise ValueError("durations must be >= 0")
    return values


class InstrumentInstance(_Model):
  id: str = Field(pattern=ID_PATTERN)
  definition_id: str = Field(pattern=ID_PATTERN)
  name: str = Field(min_length=1, max_length=120)
  pose: Pose
  dimensions: Optional[Dimensions] = Field(default=None, description="Overrides the definition")
  color: Optional[str] = Field(default=None, pattern=COLOR_PATTERN)
  state: InstrumentState = InstrumentState.IDLE
  available: bool = True
  configuration: Dict[str, Any] = Field(default_factory=dict)

  def effective_dimensions(self, definition: InstrumentDefinition) -> Dimensions:
    return self.dimensions or definition.dimensions


class Workspace(_Model):
  width_mm: float = Field(default=8000.0, gt=0, le=MAX_EXTENT_MM)
  depth_mm: float = Field(default=6000.0, gt=0, le=MAX_EXTENT_MM)
  height_mm: float = Field(default=3000.0, gt=0, le=MAX_EXTENT_MM)
  grid_mm: float = Field(default=50.0, gt=0, le=1000.0, description="Snapping step")
  min_clearance_mm: float = Field(
    default=50.0, ge=0, le=5000.0, description="Gap wanted between instruments for access"
  )


class LabLayout(_Model):
  schema_version: int = LAYOUT_SCHEMA_VERSION
  id: str = Field(pattern=ID_PATTERN)
  name: str = Field(min_length=1, max_length=120)
  description: str = Field(default="", max_length=4000)
  workspace: Workspace = Field(default_factory=Workspace)
  instruments: List[InstrumentInstance] = Field(default_factory=list)
  revision: int = Field(default=0, ge=0, description="Incremented by the store on every save")
  created_at: datetime = Field(default_factory=utc_now)
  updated_at: datetime = Field(default_factory=utc_now)

  @model_validator(mode="after")
  def _unique_ids(self) -> "LabLayout":
    seen = set()
    for instance in self.instruments:
      if instance.id in seen:
        raise ValueError(f"duplicate instrument id {instance.id!r}")
      seen.add(instance.id)
    return self

  def instrument(self, instance_id: str) -> InstrumentInstance:
    for instance in self.instruments:
      if instance.id == instance_id:
        return instance
    raise KeyError(instance_id)


class LabSummary(_Model):
  id: str
  name: str
  description: str
  instrument_count: int
  revision: int
  updated_at: datetime


def upgrade_layout(data: Dict[str, Any]) -> Dict[str, Any]:
  """Bring a stored layout up to LAYOUT_SCHEMA_VERSION. Add a step here for every version bump."""
  version = data.get("schema_version", 1)
  if version > LAYOUT_SCHEMA_VERSION:
    raise ValueError(
      f"layout schema version {version} is newer than this installation supports "
      f"({LAYOUT_SCHEMA_VERSION})"
    )
  return data
