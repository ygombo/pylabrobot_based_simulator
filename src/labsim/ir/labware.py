"""Labware types the IR can refer to, and well addressing.

Each type names the PyLabRobot resource factory it corresponds to (checked by the test suite), so
an experiment can later be turned into a PyLabRobot deck without guessing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional

_ROWS = "ABCDEFGHIJKLMNOP"


@dataclass(frozen=True)
class LabwareType:
  id: str
  kind: str  # plate | tip_rack | reservoir
  rows: int
  columns: int
  well_max_volume_ul: float  # for tip racks: the tip's capacity
  plr_factory: str
  description: str

  @property
  def wells(self) -> int:
    return self.rows * self.columns


LABWARE_TYPES: Dict[str, LabwareType] = {t.id: t for t in [
  LabwareType("cor_96_wellplate_360uL_Fb", "plate", 8, 12, 360.0, "cor_96_wellplate_360uL_Fb",
              "Corning 96-well, 360 uL, flat bottom"),
  LabwareType("cor_96_wellplate_2mL_Vb", "plate", 8, 12, 2393.04, "cor_96_wellplate_2mL_Vb",
              "Corning 96-well deep well, 2 mL, V bottom"),
  LabwareType("agenbio_1_troughplate_190mL_Fl", "reservoir", 1, 1, 190000.0,
              "agenbio_1_troughplate_190mL_Fl", "Single-well reservoir, 190 mL"),
  LabwareType("celltreat_12_troughplate_15mL_Vb", "reservoir", 1, 12, 15674.51528,
              "celltreat_12_troughplate_15mL_Vb", "12-column reservoir, 15 mL per column"),
  LabwareType("hamilton_96_tiprack_50uL_filter", "tip_rack", 8, 12, 60.0,
              "hamilton_96_tiprack_50uL_filter", "Hamilton 96 tips, 50 uL, filter"),
  LabwareType("hamilton_96_tiprack_300uL_filter", "tip_rack", 8, 12, 360.0,
              "hamilton_96_tiprack_300uL_filter", "Hamilton 96 tips, 300 uL, filter"),
  LabwareType("hamilton_96_tiprack_1000uL_filter", "tip_rack", 8, 12, 1065.0,
              "hamilton_96_tiprack_1000uL_filter", "Hamilton 96 tips, 1000 uL, filter"),
]}

_WELL = re.compile(r"^([A-P])(\d{1,2})$")


def well_name(row: int, column: int) -> str:
  return f"{_ROWS[row]}{column + 1}"


def parse_well(name: str) -> tuple:
  match = _WELL.match(name.strip().upper())
  if not match:
    raise ValueError(f"{name!r} is not a well name like A1")
  return _ROWS.index(match.group(1)), int(match.group(2)) - 1


def parse_wells(spec: str, labware: Optional[LabwareType] = None) -> List[str]:
  """'A1:H1' (a rectangle, column by column like PyLabRobot), 'A1,B1,C1', or a mix.
  With `labware`, every well must exist on it."""
  wells: List[str] = []
  for part in [p.strip() for p in spec.split(",") if p.strip()]:
    if ":" in part:
      start, end = part.split(":", 1)
      (r0, c0), (r1, c1) = parse_well(start), parse_well(end)
      if r0 > r1 or c0 > c1:
        raise ValueError(f"{part!r}: the range must run from top-left to bottom-right")
      wells.extend(well_name(r, c) for c in range(c0, c1 + 1) for r in range(r0, r1 + 1))
    else:
      wells.append(well_name(*parse_well(part)))
  if not wells:
    raise ValueError("no wells given")
  if len(set(wells)) != len(wells):
    raise ValueError(f"{spec!r} names a well twice")
  if labware is not None:
    for w in wells:
      r, c = parse_well(w)
      if r >= labware.rows or c >= labware.columns:
        raise ValueError(f"{w} is not on {labware.id} ({labware.rows} x {labware.columns})")
  return wells


def column_range(column: int, rows: int = 8) -> str:
  """'A3:H3' for column 3 (1-based)."""
  return f"A{column}:{_ROWS[rows - 1]}{column}"
