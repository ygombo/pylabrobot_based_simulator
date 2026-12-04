"""A lab layout from a list of instruments, for labs the assistant proposes ("an ELISA with a
washer, an incubator and a reader" when no saved lab has them).

Deterministic and simple: bench-top instruments stand side by side on a row of benches at the
front; tall, floor-standing instruments (incubators, storage, robot arms) stand on the floor in
a row behind, across an aisle. A robot arm, if any, stands in the aisle, and the bench
instruments then face it. The result is checked with the same layout validation as any lab.
"""

from __future__ import annotations

import math
from typing import Dict, List, Mapping, Sequence, Tuple

from labsim.twin.models import Category, Dimensions, InstrumentDefinition, InstrumentInstance, LabLayout, Pose, Workspace
from labsim.twin.validation import validate_layout

BENCH = "bench_2000"
BENCH_TOP = 900.0
MARGIN = 600.0
GAP = 150.0     # between instruments on a bench or the floor (more than the access clearance)
AISLE = 1400.0  # between the bench row and the floor row
FLOOR_CATEGORIES = {Category.STORAGE, Category.ROBOTIC_HANDLING}


class LabRequestError(ValueError):
  """The requested instruments cannot make a lab; the message says why."""


def stands_on_floor(definition: InstrumentDefinition) -> bool:
  """Storage, robot arms and tall instruments such as CO2 incubators; liquid handlers go on a
  bench, as in the built-in labs."""
  if definition.category == Category.LIQUID_HANDLING:
    return False
  return definition.category in FLOOR_CATEGORIES or definition.dimensions.height_mm >= 800


def _ids(definition_ids: Sequence[str]) -> List[Tuple[str, str]]:
  """(instance id, definition id): the definition id, with _2, _3 … for repeats."""
  seen: Dict[str, int] = {}
  out = []
  for did in definition_ids:
    seen[did] = seen.get(did, 0) + 1
    out.append((did if seen[did] == 1 else f"{did}_{seen[did]}", did))
  return out


def build_lab(lab_id: str, name: str, definition_ids: Sequence[str],
              definitions: Mapping[str, InstrumentDefinition]) -> Tuple[LabLayout, List[str]]:
  """The layout and notes about it (what was skipped, layout warnings)."""
  notes: List[str] = []
  wanted = []
  for did in definition_ids:
    d = definitions.get(did)
    if d is None:
      raise LabRequestError(f"there is no instrument definition {did!r}; use ids from the instrument library")
    if d.category == Category.FURNITURE:
      notes.append(f"{d.name}: benches and carts are added as needed")
      continue
    wanted.append(did)
  if not wanted:
    raise LabRequestError("the lab needs at least one instrument")
  if len(wanted) > 24:
    raise LabRequestError("at most 24 instruments in a generated lab")

  placed = _ids(wanted)
  counts: Dict[str, int] = {}
  for _, did in placed:
    counts[did] = counts.get(did, 0) + 1
  number: Dict[str, int] = {}

  def instance(iid: str, did: str, x: float, y: float, z: float, rot: float) -> InstrumentInstance:
    d = definitions[did]
    number[did] = number.get(did, 0) + 1
    label = d.name if counts[did] == 1 else f"{d.name} {number[did]}"
    return InstrumentInstance(id=iid, definition_id=did, name=label,
                              pose=Pose(x_mm=round(x), y_mm=round(y), z_mm=z, rotation_deg=rot))

  bench_items = [(iid, did) for iid, did in placed if not stands_on_floor(definitions[did])]
  floor_items = [(iid, did) for iid, did in placed if stands_on_floor(definitions[did])]
  arms = [(iid, did) for iid, did in floor_items if definitions[did].category == Category.ROBOTIC_HANDLING
          and "plate_transport" in definitions[did].capabilities]
  arm = arms[0] if arms else None
  back = [item for item in floor_items if item != arm]
  bench_dims = definitions[BENCH].dimensions if BENCH in definitions else None
  bench_w = bench_dims.width_mm if bench_dims else 2000.0
  bench_d = bench_dims.depth_mm if bench_dims else 900.0
  facing = 180.0 if arm else 0.0  # bench instruments face the arm behind them

  # Bench row: pack instruments onto benches, left to right. An instrument wider than a bench
  # gets a bench of its own, lengthened to fit.
  benches: List[Tuple[float, List[Tuple[str, str]]]] = []
  for item in bench_items:
    w = definitions[item[1]].dimensions.width_mm
    if benches:
      length, items = benches[-1]
      used = sum(definitions[d].dimensions.width_mm for _, d in items) + GAP * (len(items) + 1)
      if used + w + GAP <= length:
        items.append(item)
        continue
    benches.append((max(bench_w, w + 2 * GAP), [item]))

  instruments: List[InstrumentInstance] = []
  y_bench = MARGIN + bench_d / 2
  x0 = MARGIN
  for b, (length, items) in enumerate(benches):
    cx = x0 + length / 2
    resized = Dimensions(width_mm=length, depth_mm=bench_d, height_mm=BENCH_TOP) if length != bench_w else None
    instruments.append(InstrumentInstance(id=f"bench_{b + 1}", definition_id=BENCH, name=f"Bench {b + 1}" if len(benches) > 1 else "Bench",
                                          pose=Pose(x_mm=cx, y_mm=y_bench, z_mm=0.0), dimensions=resized))
    total = sum(definitions[d].dimensions.width_mm for _, d in items) + GAP * (len(items) - 1)
    x = cx - total / 2
    for iid, did in items:
      w = definitions[did].dimensions.width_mm
      instruments.append(instance(iid, did, x + w / 2, y_bench, BENCH_TOP, facing))
      x += w + GAP
    x0 += length + GAP
  row_end = x0 - GAP if benches else MARGIN

  # Floor row behind the aisle; the arm in the aisle, centred on the benches.
  front_edge = MARGIN + bench_d if benches else MARGIN
  y_back_edge = front_edge + (AISLE if benches or arm else 0.0)
  depth_back = max((definitions[d].dimensions.depth_mm for _, d in back), default=0.0)
  x = MARGIN
  for iid, did in back:
    dims = definitions[did].dimensions
    instruments.append(instance(iid, did, x + dims.width_mm / 2, y_back_edge + depth_back / 2, 0.0, 0.0))
    x += dims.width_mm + GAP
  back_end = x - GAP if back else MARGIN
  if arm is not None:
    centre = (MARGIN + row_end) / 2 if benches else (MARGIN + back_end) / 2
    instruments.append(instance(arm[0], arm[1], centre, front_edge + AISLE / 2, 0.0, 0.0))

  width = max(row_end, back_end, MARGIN + 1000) + MARGIN
  depth = (y_back_edge + depth_back if back else front_edge + (AISLE if arm else 0.0)) + MARGIN
  height = max([BENCH_TOP + definitions[d].dimensions.height_mm for _, d in bench_items]
               + [definitions[d].dimensions.height_mm for _, d in floor_items] + [2500.0]) + 300
  ceil = lambda v: float(math.ceil(v / 500.0) * 500)
  layout = LabLayout(
    id=lab_id, name=name[:120] or "Assistant lab",
    description="Built by the assistant from: " + ", ".join(definitions[d].name for _, d in placed),
    workspace=Workspace(width_mm=ceil(width), depth_mm=ceil(depth), height_mm=ceil(height)),
    instruments=instruments,
  )
  report = validate_layout(layout, definitions)
  notes += [f"layout {i.severity.value}: {i.message}" for i in report.issues if i.severity.value != "info"]
  return layout, notes
