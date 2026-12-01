"""Spatial validation of a lab layout, and deterministic placement helpers.

Every layout change (manual edits now; AI proposals later) goes through `validate_layout` before
it is trusted. Errors make a layout physically impossible; warnings flag things a person should
look at.
"""

from __future__ import annotations

import math
from enum import Enum
from typing import Dict, List, Mapping, Optional

from pydantic import BaseModel, Field

from labsim.twin.geometry import (
  TOLERANCE_MM,
  Box,
  Measurement,
  collides,
  footprint_penetration,
  measure,
  outside_workspace,
  rests_on,
  vertical_overlap,
)
from labsim.twin.models import (
  Category,
  InstrumentDefinition,
  InstrumentInstance,
  LabLayout,
  Pose,
)


class Severity(str, Enum):
  ERROR = "error"
  WARNING = "warning"


class Issue(BaseModel):
  severity: Severity
  code: str
  message: str
  instrument_ids: List[str] = Field(default_factory=list)
  details: Dict[str, float] = Field(default_factory=dict)


class ValidationReport(BaseModel):
  ok: bool  # no errors (warnings allowed)
  issues: List[Issue]
  # Which instruments rest on which: {support id: [ids standing on it]}. Editors move riders
  # with their support.
  supports: Dict[str, List[str]] = Field(default_factory=dict)

  @property
  def errors(self) -> List[Issue]:
    return [i for i in self.issues if i.severity == Severity.ERROR]

  @property
  def warnings(self) -> List[Issue]:
    return [i for i in self.issues if i.severity == Severity.WARNING]


def instance_box(instance: InstrumentInstance, definition: InstrumentDefinition) -> Box:
  dims = instance.effective_dimensions(definition)
  p = instance.pose
  return Box(p.x_mm, p.y_mm, dims.width_mm, dims.depth_mm, p.rotation_deg, p.z_mm,
             p.z_mm + dims.height_mm)


def layout_boxes(
  layout: LabLayout, definitions: Mapping[str, InstrumentDefinition]
) -> Dict[str, Box]:
  """Boxes of every instance whose definition is known."""
  return {
    i.id: instance_box(i, definitions[i.definition_id])
    for i in layout.instruments if i.definition_id in definitions
  }


def validate_layout(
  layout: LabLayout, definitions: Mapping[str, InstrumentDefinition]
) -> ValidationReport:
  issues: List[Issue] = []
  ws = layout.workspace

  for instance in layout.instruments:
    if instance.definition_id not in definitions:
      issues.append(Issue(
        severity=Severity.ERROR, code="unknown_definition", instrument_ids=[instance.id],
        message=f"{instance.name}: no instrument definition {instance.definition_id!r}",
      ))
  boxes = layout_boxes(layout, definitions)
  instances = {i.id: i for i in layout.instruments if i.id in boxes}
  furniture = {
    iid for iid, i in instances.items()
    if definitions[i.definition_id].category == Category.FURNITURE
  }

  supports: Dict[str, List[str]] = {}
  for iid, box in boxes.items():
    for oid, other in boxes.items():
      if oid != iid and box.z0 > TOLERANCE_MM and rests_on(box, other):
        supports.setdefault(oid, []).append(iid)

  for iid, box in boxes.items():
    where = outside_workspace(box, ws.width_mm, ws.depth_mm, ws.height_mm)
    if where:
      issues.append(Issue(
        severity=Severity.ERROR, code="out_of_bounds", instrument_ids=[iid],
        message=f"{instances[iid].name} is outside the workspace: {where}",
      ))
    if box.z0 > TOLERANCE_MM and not any(iid in riders for riders in supports.values()):
      issues.append(Issue(
        severity=Severity.WARNING, code="unsupported", instrument_ids=[iid],
        details={"z_mm": box.z0},
        message=(
          f"{instances[iid].name} floats at z = {box.z0:.0f} mm: nothing under its centre has its "
          "top at that height"
        ),
      ))

  ids = list(boxes)
  for n, a_id in enumerate(ids):
    for b_id in ids[n + 1:]:
      a, b = boxes[a_id], boxes[b_id]
      names = f"{instances[a_id].name} and {instances[b_id].name}"
      if collides(a, b):
        depth = footprint_penetration(a.corners, b.corners)
        issues.append(Issue(
          severity=Severity.ERROR, code="collision", instrument_ids=[a_id, b_id],
          details={"horizontal_overlap_mm": round(depth, 1),
                   "vertical_overlap_mm": round(vertical_overlap(a, b), 1)},
          message=f"{names} overlap by {depth:.0f} mm",
        ))
        continue
      # Access clearance between pieces of equipment standing side by side.
      if a_id in furniture or b_id in furniture or ws.min_clearance_mm <= 0:
        continue
      if vertical_overlap(a, b) <= TOLERANCE_MM:
        continue  # one is above the other (stacked or on different levels)
      m = measure(a, b)
      if m.horizontal_clearance_mm < ws.min_clearance_mm - TOLERANCE_MM:
        issues.append(Issue(
          severity=Severity.WARNING, code="clearance", instrument_ids=[a_id, b_id],
          details={"clearance_mm": round(m.horizontal_clearance_mm, 1),
                   "required_mm": ws.min_clearance_mm},
          message=(
            f"{names} are {m.horizontal_clearance_mm:.0f} mm apart; the workspace asks for "
            f"{ws.min_clearance_mm:g} mm"
          ),
        ))

  order = {Severity.ERROR: 0, Severity.WARNING: 1}
  issues.sort(key=lambda i: (order[i.severity], i.code, i.instrument_ids))
  return ValidationReport(
    ok=not any(i.severity == Severity.ERROR for i in issues), issues=issues, supports=supports
  )


def measure_instances(
  layout: LabLayout, definitions: Mapping[str, InstrumentDefinition], a_id: str, b_id: str
) -> Measurement:
  a, b = layout.instrument(a_id), layout.instrument(b_id)
  return measure(instance_box(a, definitions[a.definition_id]),
                 instance_box(b, definitions[b.definition_id]))


def next_instance_id(layout: LabLayout, definition_id: str) -> str:
  taken = {i.id for i in layout.instruments}
  n = 1
  while f"{definition_id}_{n}" in taken:
    n += 1
  return f"{definition_id}_{n}"


def find_free_pose(
  layout: LabLayout,
  definitions: Mapping[str, InstrumentDefinition],
  definition: InstrumentDefinition,
  near: Optional[Pose] = None,
  rotation_deg: float = 0.0,
) -> Optional[Pose]:
  """The free floor position closest to `near` (default: workspace centre) where `definition`
  fits inside the workspace without colliding and with the workspace's access clearance.
  Candidates are on the workspace grid, so the result is deterministic. None if nothing fits."""
  ws = layout.workspace
  dims = definition.dimensions
  step = max(ws.grid_mm, 10.0)
  target = near or Pose(x_mm=ws.width_mm / 2, y_mm=ws.depth_mm / 2)
  others = list(layout_boxes(layout, definitions).values())
  furniture_ids = {d.id for d in definitions.values() if d.category == Category.FURNITURE}
  clearance = 0.0 if definition.id in furniture_ids else ws.min_clearance_mm

  candidates = []
  nx, ny = int(ws.width_mm // step), int(ws.depth_mm // step)
  for i in range(nx + 1):
    for j in range(ny + 1):
      x, y = i * step, j * step
      candidates.append((math.hypot(x - target.x_mm, y - target.y_mm), x, y))
  candidates.sort()

  for _, x, y in candidates:
    box = Box(x, y, dims.width_mm, dims.depth_mm, rotation_deg, 0.0, dims.height_mm)
    if outside_workspace(box, ws.width_mm, ws.depth_mm, ws.height_mm):
      continue
    # Grow the box by the clearance so neighbours keep their access gap.
    padded = Box(x, y, dims.width_mm + 2 * clearance, dims.depth_mm + 2 * clearance,
                 rotation_deg, 0.0, dims.height_mm)
    if any(collides(padded, other) for other in others):
      continue
    return Pose(x_mm=x, y_mm=y, z_mm=0.0, rotation_deg=rotation_deg)
  return None
