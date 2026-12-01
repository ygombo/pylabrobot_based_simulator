"""Starting layouts. New labs can start blank or from one of these."""

from __future__ import annotations

from typing import Callable, Dict, List, Tuple

from labsim.twin.models import InstrumentInstance, LabLayout, Pose, Workspace

BENCH_TOP = 900.0

# (id, definition, name, x, y, z, rotation)
_Placement = Tuple[str, str, str, float, float, float, float]


def _instances(rows: List[_Placement]) -> List[InstrumentInstance]:
  return [
    InstrumentInstance(id=iid, definition_id=did, name=name,
                       pose=Pose(x_mm=x, y_mm=y, z_mm=z, rotation_deg=rot))
    for iid, did, name, x, y, z, rot in rows
  ]


def absorbance_workcell(lab_id: str, name: str = "Absorbance assay workcell") -> LabLayout:
  """The workcell of examples/simple_experiment.py: a STARlet-class liquid handler, a
  heater-shaker and a plate reader. In PyLabRobot the heater-shaker and reader sit on (or next
  to) the deck; here they stand on the same bench."""
  return LabLayout(
    id=lab_id, name=name,
    description="Liquid handler, heater-shaker and absorbance reader on one bench "
                "(examples/simple_experiment.py).",
    workspace=Workspace(width_mm=3000, depth_mm=2500, height_mm=2500),
    instruments=_instances([
      ("bench_1", "bench_2000", "Bench", 1500, 600, 0, 0),
      ("liquid_handler", "liquid_handler_8ch", "STARlet", 1125, 600, BENCH_TOP, 0),
      ("heater_shaker", "heater_shaker", "Heater-shaker", 1875, 600, BENCH_TOP, 0),
      ("plate_reader", "plate_reader_multimode", "Plate reader", 2225, 600, BENCH_TOP, 0),
    ]),
  )


def cell_assay_cell(lab_id: str, name: str = "Cell-based assay cell") -> LabLayout:
  """A robot arm in the middle, serving a liquid handler and reader on a bench in front, two
  incubators behind, and a centrifuge on a cart."""
  return LabLayout(
    id=lab_id, name=name,
    description="Robot-arm cell: liquid handler, two incubators, centrifuge and plate reader.",
    workspace=Workspace(width_mm=6000, depth_mm=4500, height_mm=3000),
    instruments=_instances([
      ("bench_1", "bench_2000", "Front bench", 3000, 1100, 0, 0),
      ("liquid_handler", "liquid_handler_8ch", "Liquid handler", 2800, 1100, BENCH_TOP, 180),
      ("plate_reader", "plate_reader_multimode", "Plate reader", 3725, 1100, BENCH_TOP, 180),
      ("robot_arm", "robot_arm", "Robot arm", 3000, 2200, 0, 0),
      ("incubator_1", "incubator_co2", "Incubator 1", 2200, 3300, 0, 0),
      ("incubator_2", "incubator_co2", "Incubator 2", 3000, 3300, 0, 0),
      ("cart_1", "cart_800", "Cart", 3900, 3300, 0, 0),
      ("centrifuge", "plate_centrifuge", "Centrifuge", 3900, 3300, 750, 0),
    ]),
  )


def blank(lab_id: str, name: str = "New lab") -> LabLayout:
  return LabLayout(id=lab_id, name=name)


TEMPLATES: Dict[str, Tuple[str, Callable[..., LabLayout]]] = {
  "blank": ("Empty lab", blank),
  "absorbance_workcell": ("Absorbance assay workcell (simple_experiment)", absorbance_workcell),
  "cell_assay_cell": ("Cell-based assay cell with robot arm", cell_assay_cell),
}
