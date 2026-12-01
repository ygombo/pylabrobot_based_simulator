"""Deterministic spatial calculations for the digital twin.

Instruments are oriented boxes: a rectangle footprint rotated about Z, extruded from z0 to z1.
Everything here is pure functions on plain tuples, so the API, the layout validator and (later)
the AI layout generator all get the same answers.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

Point = Tuple[float, float]
Polygon = Sequence[Point]  # convex, counter-clockwise

TOLERANCE_MM = 0.5  # touching faces (an instrument resting on a bench) are not a collision


@dataclass(frozen=True)
class Box:
  """An oriented box: footprint centre (cx, cy), size, rotation about Z, bottom and top."""

  cx: float
  cy: float
  width: float
  depth: float
  rotation_deg: float
  z0: float
  z1: float

  @property
  def corners(self) -> List[Point]:
    """Footprint corners, counter-clockwise, starting front-left (local -x, -y)."""
    a = math.radians(self.rotation_deg)
    c, s = math.cos(a), math.sin(a)
    hw, hd = self.width / 2, self.depth / 2
    local = [(-hw, -hd), (hw, -hd), (hw, hd), (-hw, hd)]
    return [(self.cx + x * c - y * s, self.cy + x * s + y * c) for x, y in local]

  def to_world(self, x: float, y: float, z: float) -> Tuple[float, float, float]:
    """A point in the box's local frame (origin at footprint centre, bottom) in world space."""
    a = math.radians(self.rotation_deg)
    c, s = math.cos(a), math.sin(a)
    return (self.cx + x * c - y * s, self.cy + x * s + y * c, self.z0 + z)

  def bounds(self) -> Tuple[float, float, float, float]:
    xs, ys = zip(*self.corners)
    return min(xs), min(ys), max(xs), max(ys)


def _axes(polygon: Polygon) -> List[Point]:
  axes = []
  for i, (x0, y0) in enumerate(polygon):
    x1, y1 = polygon[(i + 1) % len(polygon)]
    nx, ny = y0 - y1, x1 - x0
    length = math.hypot(nx, ny)
    if length > 0:
      axes.append((nx / length, ny / length))
  return axes


def _project(polygon: Polygon, axis: Point) -> Tuple[float, float]:
  dots = [x * axis[0] + y * axis[1] for x, y in polygon]
  return min(dots), max(dots)


def footprint_penetration(a: Polygon, b: Polygon) -> float:
  """Separating-axis test for convex polygons. Returns how deep they overlap (the smallest overlap
  over all axes, mm); 0 or negative means they are separate or only touch."""
  depth = math.inf
  for axis in _axes(a) + _axes(b):
    a_min, a_max = _project(a, axis)
    b_min, b_max = _project(b, axis)
    depth = min(depth, min(a_max, b_max) - max(a_min, b_min))
    if depth <= 0:
      return depth
  return depth


def _closest_on_segment(p: Point, a: Point, b: Point) -> Point:
  dx, dy = b[0] - a[0], b[1] - a[1]
  length2 = dx * dx + dy * dy
  t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2))
  return a[0] + t * dx, a[1] + t * dy


def footprint_distance(a: Polygon, b: Polygon) -> Tuple[float, Point, Point]:
  """Shortest horizontal distance between two convex footprints, with the closest points.
  0 when they overlap."""
  if footprint_penetration(a, b) > 0:
    centre = (sum(x for x, _ in a) / len(a), sum(y for _, y in a) / len(a))
    return 0.0, centre, centre
  best = (math.inf, a[0], b[0])
  for poly_p, poly_q, flip in ((a, b, False), (b, a, True)):
    for p in poly_p:
      for i in range(len(poly_q)):
        q = _closest_on_segment(p, poly_q[i], poly_q[(i + 1) % len(poly_q)])
        d = math.hypot(p[0] - q[0], p[1] - q[1])
        if d < best[0]:
          best = (d, q, p) if flip else (d, p, q)
  return best


def vertical_overlap(a: Box, b: Box) -> float:
  """Positive when the boxes share a height range; negative is the vertical gap."""
  return min(a.z1, b.z1) - max(a.z0, b.z0)


def point_in_polygon(p: Point, polygon: Polygon) -> bool:
  """For a convex counter-clockwise polygon; points on an edge count as inside."""
  for i, (x0, y0) in enumerate(polygon):
    x1, y1 = polygon[(i + 1) % len(polygon)]
    if (x1 - x0) * (p[1] - y0) - (y1 - y0) * (p[0] - x0) < -1e-9:
      return False
  return True


def collides(a: Box, b: Box, tolerance: float = TOLERANCE_MM) -> bool:
  return (
    vertical_overlap(a, b) > tolerance
    and footprint_penetration(a.corners, b.corners) > tolerance
  )


def rests_on(top: Box, bottom: Box, tolerance: float = TOLERANCE_MM) -> bool:
  """`top` stands on `bottom`'s upper face with its centre over it."""
  return (
    abs(top.z0 - bottom.z1) <= tolerance
    and point_in_polygon((top.cx, top.cy), bottom.corners)
  )


@dataclass(frozen=True)
class Measurement:
  center_distance_mm: float  # between footprint centres, horizontal
  horizontal_clearance_mm: float  # between footprints; 0 if they overlap in plan view
  vertical_gap_mm: float  # between height ranges; 0 if they overlap in height
  clearance_mm: float  # straight-line gap between the boxes
  closest_a: Tuple[float, float, float]
  closest_b: Tuple[float, float, float]


def measure(a: Box, b: Box) -> Measurement:
  horizontal, pa, pb = footprint_distance(a.corners, b.corners)
  overlap = vertical_overlap(a, b)
  vertical = max(0.0, -overlap)
  if overlap >= 0:  # share a height: measure at the middle of the shared range
    za = zb = max(a.z0, b.z0) + overlap / 2
  elif a.z1 <= b.z0:
    za, zb = a.z1, b.z0
  else:
    za, zb = a.z0, b.z1
  return Measurement(
    center_distance_mm=math.hypot(a.cx - b.cx, a.cy - b.cy),
    horizontal_clearance_mm=horizontal,
    vertical_gap_mm=vertical,
    clearance_mm=math.hypot(horizontal, vertical),
    closest_a=(pa[0], pa[1], za),
    closest_b=(pb[0], pb[1], zb),
  )


def outside_workspace(
  box: Box, width: float, depth: float, height: float, tolerance: float = TOLERANCE_MM
) -> Optional[str]:
  """Why the box is not fully inside the workspace, or None."""
  x0, y0, x1, y1 = box.bounds()
  sides = []
  if x0 < -tolerance:
    sides.append(f"{-x0:.0f} mm past x = 0")
  if y0 < -tolerance:
    sides.append(f"{-y0:.0f} mm past y = 0")
  if x1 > width + tolerance:
    sides.append(f"{x1 - width:.0f} mm past x = {width:g}")
  if y1 > depth + tolerance:
    sides.append(f"{y1 - depth:.0f} mm past y = {depth:g}")
  if box.z1 > height + tolerance:
    sides.append(f"{box.z1 - height:.0f} mm above the ceiling ({height:g} mm)")
  return ", ".join(sides) or None
