"""How each operation type runs in the simulated workcell.

Operations on instruments with a labsim simulator go through the real PyLabRobot front end
(firmware strings, physics, volume and optics models). Operations on virtual instruments spend
the operation's estimated duration on the simulated clock. Either way the world model (liquids
in wells, labware locations) stays consistent.
"""

from __future__ import annotations

import asyncio
import contextvars
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from pylabrobot.resources import Coordinate

from labsim.engine.workcell import Machine, Workcell
from labsim.ir.labware import parse_wells
from labsim.ir.models import (
  DetectParams,
  DispenseParams,
  Experiment,
  IncubateParams,
  MixParams,
  MoveLabwareParams,
  Operation,
  ShakeParams,
  TemperatureParams,
  TransferParams,
  WaitParams,
)
from labsim.twin.models import OperationType

current_op: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("current_op", default=None)
current_instance: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("current_instance", default=None)

CHANNEL_PITCH_MM = 9.0
DEFAULT_FOCAL_HEIGHT_MM = 13.0


class ExecutionError(Exception):
  pass


@dataclass
class OpContext:
  op: Operation
  experiment: Experiment
  chosen: Dict[str, str]  # role -> instance id (from the dispatcher)
  wc: Workcell
  emit: Callable[..., None]
  attempt: int = 1  # > 1 when retrying after a failure (labsim.failures)

  def instance(self, role: Optional[str]) -> Optional[str]:
    return self.chosen.get(role) if role else None

  def machine(self, role: Optional[str]) -> Optional[Machine]:
    return self.wc.machine(self.instance(role))

  async def virtual(self, action: str, seconds: Optional[float] = None) -> None:
    duration = self.op.estimated_duration_s if seconds is None else seconds
    await self.wc.sim.operation(self.instance(self.op.instrument) or "virtual", action, duration or 0.0, op=self.op.id)


def _tips(ctx: OpContext, rack: Any, names: List[str]) -> List[Any]:
  """The tip spots a step uses. A retry takes fresh tips from the same rack when the planned
  ones were used by the failed attempt."""
  spots = [rack.get_item(name) for name in names]
  if ctx.attempt > 1 and not all(s.tracker.has_tip for s in spots):
    planned = _planned_tips(ctx.experiment, rack.name, ctx.op.id)  # never take tips a later step needs
    fresh = [s for s in rack.get_all_items() if s.tracker.has_tip and s.name.rsplit("_", 1)[-1] not in planned]
    if len(fresh) < len(spots):
      raise ExecutionError(f"{rack.name} has {len(fresh)} spare tips; the retry needs {len(spots)}")
    return fresh[:len(spots)]
  return spots


def _planned_tips(experiment: Experiment, rack: str, except_op: str) -> set:
  out = set()
  for op in experiment.operations:
    tips = op.parameters.get("tips") if op.id != except_op else None
    if isinstance(tips, dict) and tips.get("labware") == rack:
      out.update(parse_wells(tips.get("wells", "")))
  return out


def _spread_offsets(n: int) -> List[Coordinate]:
  """Channels side by side (9 mm apart) inside one large well, e.g. a reservoir."""
  return [Coordinate(0, ((n - 1) / 2 - i) * CHANNEL_PITCH_MM, 0) for i in range(n)]


async def transfer(ctx: OpContext) -> Dict[str, Any]:
  p = ctx.op.typed_parameters()
  assert isinstance(p, TransferParams)
  m = ctx.machine(ctx.op.instrument)
  if m is None or m.kind != "liquid_handler":
    await ctx.virtual("transfer")
    return {"modelled": False}
  lh = m.plr
  source = ctx.wc.labware[p.source.labware]
  src = [source.get_well(w) for w in parse_wells(p.source.wells)]
  if p.tips is None:
    raise ExecutionError("a transfer without tips cannot be simulated")
  rack = ctx.wc.labware[p.tips.labware]
  tip_names = parse_wells(p.tips.wells)
  channels = len(parse_wells(p.steps[0].destination.wells))
  volume_total = 0.0
  tips_used = 0
  for k, step in enumerate(p.steps):
    if k == 0 or p.change_tips == "per_step":
      if k > 0:
        await lh.discard_tips()
      batch = tip_names[tips_used:tips_used + channels]
      tips_used += channels
      await lh.pick_up_tips(_tips(ctx, rack, batch))
    dest_plate = ctx.wc.labware[step.destination.labware]
    dest = [dest_plate.get_well(w) for w in parse_wells(step.destination.wells)]
    vols = [step.volume_ul] * len(dest)
    if len(src) == 1 and len(dest) > 1:
      await lh.aspirate([src[0]] * len(dest), vols=vols, spread="custom", offsets=_spread_offsets(len(dest)))
    else:
      await lh.aspirate(src[:len(dest)], vols=vols)
    await lh.dispense(dest, vols=vols)
    volume_total += sum(vols)
  await lh.discard_tips()
  return {"modelled": True, "volume_ul": volume_total, "tips": tips_used}


async def mix(ctx: OpContext) -> Dict[str, Any]:
  p = ctx.op.typed_parameters()
  assert isinstance(p, MixParams)
  m = ctx.machine(ctx.op.instrument)
  if m is None or m.kind != "liquid_handler" or p.tips is None:
    await ctx.virtual("mix")
    return {"modelled": False}
  lh = m.plr
  plate = ctx.wc.labware[p.wells.labware]
  wells = [plate.get_well(w) for w in parse_wells(p.wells.wells)]
  rack = ctx.wc.labware[p.tips.labware]
  await lh.pick_up_tips(_tips(ctx, rack, parse_wells(p.tips.wells)[:len(wells)]))
  for _ in range(p.cycles):
    await lh.aspirate(wells, vols=[p.volume_ul] * len(wells))
    await lh.dispense(wells, vols=[p.volume_ul] * len(wells))
  await lh.discard_tips()
  return {"modelled": True}


async def dispense(ctx: OpContext) -> Dict[str, Any]:
  """Bulk dispense from a dispenser's bottle: the liquid appears in the wells."""
  p = ctx.op.typed_parameters()
  assert isinstance(p, DispenseParams)
  await ctx.virtual("dispense")
  plate = ctx.wc.labware.get(p.destination.labware)
  liquid = next((r for r in ctx.experiment.resources if r.id == p.liquid), None) if p.liquid else None
  if plate is not None:
    for w in parse_wells(p.destination.wells):
      ctx.wc.sim.world.fill(plate.get_well(w), p.volume_ul, **(liquid.composition if liquid else {}))
  return {"modelled": plate is not None}


MAX_HEATING_S = 4 * 3600.0


async def _wait_for_temperature(ctx: OpContext, hs: Any, target: float, tolerance: float = 0.5) -> None:
  """PyLabRobot's wait_for_temperature (poll every second until within tolerance), but bounded
  in simulated time: its own timeout is wall-clock, which never runs out in virtual time."""
  start = ctx.wc.sim.now()
  while abs(await hs.get_temperature() - target) >= tolerance:
    if ctx.wc.sim.now() - start > MAX_HEATING_S:
      raise ExecutionError(f"{hs.name} did not reach {target:g} C within {MAX_HEATING_S / 3600:g} h")
    await asyncio.sleep(1.0)


async def incubate(ctx: OpContext) -> Dict[str, Any]:
  p = ctx.op.typed_parameters()
  assert isinstance(p, IncubateParams)
  m = ctx.machine(ctx.op.instrument)
  if m is not None and m.kind == "heater_shaker":
    hs = m.plr
    if p.temperature_c is not None:
      await hs.set_temperature(p.temperature_c)
      await _wait_for_temperature(ctx, hs, p.temperature_c)
    if p.shake_rpm:
      await hs.shake(speed=p.shake_rpm, duration=p.duration_s)
    else:
      await asyncio.sleep(p.duration_s)
    return {"modelled": True}
  await ctx.virtual("incubate", p.duration_s)
  return {"modelled": False}


async def temperature(ctx: OpContext) -> Dict[str, Any]:
  p = ctx.op.typed_parameters()
  assert isinstance(p, TemperatureParams)
  m = ctx.machine(ctx.op.instrument)
  if m is not None and m.kind == "heater_shaker":
    await m.plr.set_temperature(p.temperature_c)
    if p.wait:
      await _wait_for_temperature(ctx, m.plr, p.temperature_c)
    return {"modelled": True}
  await ctx.virtual(ctx.op.type.value)
  return {"modelled": False}


async def shake(ctx: OpContext) -> Dict[str, Any]:
  p = ctx.op.typed_parameters()
  assert isinstance(p, ShakeParams)
  m = ctx.machine(ctx.op.instrument)
  if m is not None and m.kind == "heater_shaker":
    await m.plr.shake(speed=p.shake_rpm, duration=p.duration_s)
    return {"modelled": True}
  await ctx.virtual("shake", p.duration_s)
  return {"modelled": False}


async def detect(ctx: OpContext) -> Dict[str, Any]:
  p = ctx.op.typed_parameters()
  assert isinstance(p, DetectParams)
  m = ctx.machine(ctx.op.instrument)
  if m is None or m.kind != "plate_reader":
    await ctx.virtual("detect")
    ctx.emit("warning", {"message": f"{ctx.op.id}: no reader simulator for this instrument; no data"})
    return {"modelled": False}
  reader = m.plr
  if p.mode == "absorbance":
    reads = await reader.read_absorbance(wavelength=int(p.wavelength_nm), use_new_return_type=True)
  elif p.mode == "fluorescence":
    reads = await reader.read_fluorescence(int(p.excitation_nm), int(p.emission_nm),
                                           focal_height=DEFAULT_FOCAL_HEIGHT_MM, use_new_return_type=True)
  elif p.mode == "luminescence":
    reads = await reader.read_luminescence(focal_height=DEFAULT_FOCAL_HEIGHT_MM, use_new_return_type=True)
  else:
    await ctx.virtual("detect")
    return {"modelled": False}
  values = [[round(float(v), 5) for v in row] for row in reads[0]["data"]]
  detail = {k: v for k, v in (("wavelength_nm", p.wavelength_nm), ("excitation_nm", p.excitation_nm),
                               ("emission_nm", p.emission_nm)) if v is not None}
  ctx.emit("measurement", {"op": ctx.op.id, "labware": p.labware, "mode": p.mode, **detail,
                           "values": values, "kind": "simulated"}, source=m.instance_id)
  return {"modelled": True, "measurement": {"labware": p.labware, "mode": p.mode, **detail, "values": values}}


async def move(ctx: OpContext) -> Dict[str, Any]:
  p = ctx.op.typed_parameters()
  assert isinstance(p, MoveLabwareParams)
  wc = ctx.wc
  plate = wc.labware[p.labware]
  src_iid = wc.location.get(p.labware)
  home_iid, home_holder = wc.home[p.labware]
  dst_iid = home_iid if p.destination == "home" else ctx.instance(p.destination)
  src, dst = wc.machine(src_iid), wc.machine(dst_iid)
  mover = ctx.machine(ctx.op.instrument)
  target = home_holder if p.destination == "home" else (dst.plr if dst and dst.kind in ("heater_shaker", "plate_reader") else None)

  # Start and end of the motion are both events, so viewers can place the plate at any moment.
  ctx.emit("labware.moving", {"labware": p.labware, "from": src_iid, "to": dst_iid, "op": ctx.op.id})
  readers = [m for m in (src, dst) if m is not None and m.kind == "plate_reader"]
  try:
    for r in readers:
      await r.plr.open()
    on_same_deck = (
      mover is not None and mover.kind == "liquid_handler" and target is not None
      and _on_deck(plate, mover) and (_on_deck(target, mover))
    )
    if on_same_deck:
      await mover.plr.move_plate(plate, target)
      how = "gripper"
    else:
      await ctx.virtual("move_labware")
      if plate.parent is not None:
        plate.unassign()
      if target is not None:
        target.assign_child_resource(plate)
      how = "virtual"
    for r in readers:
      await r.plr.close()
  except asyncio.CancelledError:
    # Interrupted (an instrument went down): the plate was never put down at the destination,
    # so it stays where it was (labsim.failures).
    if mover is not None and mover.kind == "liquid_handler":
      mover.plr._resource_pickup = None
    if plate.parent is None:
      holder = home_holder if src_iid == home_iid else (src.plr if src and src.kind in ("heater_shaker", "plate_reader") else None)
      if holder is not None:
        holder.assign_child_resource(plate)
    ctx.emit("labware.moved", {"labware": p.labware, "from": src_iid, "to": src_iid, "op": ctx.op.id, "how": "interrupted"})
    raise
  wc.location[p.labware] = dst_iid
  ctx.emit("labware.moved", {"labware": p.labware, "from": src_iid, "to": dst_iid, "op": ctx.op.id, "how": how})
  return {"modelled": how == "gripper", "from": src_iid, "to": dst_iid}


def _on_deck(resource: Any, liquid_handler: Machine) -> bool:
  deck = liquid_handler.plr.deck
  node = resource
  while node is not None:
    if node is deck:
      return True
    node = node.parent
  return False


async def wait(ctx: OpContext) -> Dict[str, Any]:
  p = ctx.op.typed_parameters()
  assert isinstance(p, WaitParams)
  await asyncio.sleep(p.duration_s)
  return {"modelled": True}


async def virtual(ctx: OpContext) -> Dict[str, Any]:
  await ctx.virtual(ctx.op.type.value)
  return {"modelled": False}


EXECUTORS = {
  OperationType.TRANSFER: transfer,
  OperationType.MIX: mix,
  OperationType.DISPENSE: dispense,
  OperationType.INCUBATE: incubate,
  OperationType.HEAT: temperature,
  OperationType.COOL: temperature,
  OperationType.SHAKE: shake,
  OperationType.DETECT: detect,
  OperationType.MOVE_LABWARE: move,
  OperationType.WAIT: wait,
}


async def _recover(ctx: OpContext) -> None:
  """After a failed operation, leave its liquid handler usable: drop any tips it still holds."""
  m = ctx.machine(ctx.op.instrument)
  if m is None or m.kind != "liquid_handler":
    return
  head = m.plr.head
  held = [channel for channel, tracker in head.items() if tracker.has_tip]
  if held:
    try:
      await m.plr.discard_tips(use_channels=held)
    except Exception:
      for channel in held:  # the simulator refused; clear the bookkeeping so the next step can start
        head[channel].remove_tip()


def _abandon(ctx: OpContext) -> None:
  """After an interrupted operation (no simulated time passes: its instrument is down): the
  tips it held are lost and nothing stays in the gripper."""
  m = ctx.machine(ctx.op.instrument)
  if m is None or m.kind != "liquid_handler":
    return
  for tracker in m.plr.head.values():
    if tracker.has_tip:
      tracker.remove_tip()
  m.plr._resource_pickup = None


def fault(machine: Machine) -> None:
  """An instrument goes down: a heater-shaker stops shaking and its heater turns off (it coasts
  back towards ambient, so it has to heat up again after the repair)."""
  if machine.kind == "heater_shaker":
    backend = machine.plr.backend
    backend.speed = 0.0
    backend._retarget(backend.model.ambient)
    backend.sim.record(backend.name, "fault")


async def execute_operation(ctx: OpContext) -> Dict[str, Any]:
  current_op.set(ctx.op.id)
  current_instance.set(ctx.instance(ctx.op.instrument))
  try:
    return await EXECUTORS.get(ctx.op.type, virtual)(ctx)
  except asyncio.CancelledError:
    _abandon(ctx)
    raise
  except Exception:
    await _recover(ctx)
    raise
