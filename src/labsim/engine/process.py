"""Runs in a child process, controlled and watched from the web app.

The engine patches asyncio.sleep while it runs (virtual time), so every run gets its own
process: the server's event loop is never affected. The child streams events and the final
result through a queue; the parent sends controls (pause, resume, step, speed, stop) through a
pipe. `RunManager` keeps every run's events in memory and in data/runs/<id>/events.jsonl, folds
them into live state, and lets viewers wait for new events.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing as mp
import threading
import time
import uuid
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from labsim.engine.events import SimEvent, SimState, apply

SPEEDS = (1.0, 10.0, 100.0, 1000.0, None)  # simulated seconds per wall second; None = as fast as possible
POLL_S = 0.05


class Pacer:
  """Called by the virtual clock before every time step (in the child). Waits wall time so the
  run goes at `speed`, holds while paused, lets one step through on 'step', raises on 'stop'."""

  def __init__(self, conn: Any, emit: Any, speed: Optional[float]) -> None:
    self.conn, self.emit, self.speed = conn, emit, speed
    self.paused = False
    self.step_once = False

  def _handle(self, message: Dict[str, Any], now: float) -> None:
    from labsim.engine.runner import RunStopped
    cmd = message.get("cmd")
    if cmd == "pause" and not self.paused:
      self.paused = True
      self.emit("run.paused", t=now)
    elif cmd == "resume" and self.paused:
      self.paused = False
      self.emit("run.resumed", t=now)
    elif cmd == "step":
      self.step_once = True
      if not self.paused:
        self.paused = True
        self.emit("run.paused", t=now)
    elif cmd == "speed":
      self.speed = message.get("value")
      self.emit("run.speed", {"speed": self.speed}, t=now)
    elif cmd == "stop":
      raise RunStopped()

  def _drain(self, now: float, timeout: float) -> None:
    if self.conn.poll(timeout):
      self._handle(self.conn.recv(), now)

  def __call__(self, now: float, nxt: float) -> None:
    self._drain(now, 0)
    waited = 0.0  # wall seconds already spent pacing this step
    while True:
      if self.paused:
        if self.step_once:  # let exactly this step through; stay paused for the next
          self.step_once = False
          return
        self._drain(now, 0.25)
        continue
      if not self.speed:
        return
      need = (nxt - now) / self.speed
      if waited >= need:
        return
      t0 = time.monotonic()
      self._drain(now, min(POLL_S, need - waited))
      waited += time.monotonic() - t0


def _child(conn: Any, queue: Any, payload: Dict[str, Any]) -> None:
  warnings.simplefilter("ignore", DeprecationWarning)
  from labsim.engine.runner import execute
  from labsim.ir.models import Experiment
  from labsim.twin.models import InstrumentDefinition, LabLayout

  from labsim.failures import FailurePlan
  experiment = Experiment.model_validate(payload["experiment"])
  failures = FailurePlan.model_validate(payload["failures"]) if payload.get("failures") else None
  from labsim.planning import Plan
  predicted = Plan.model_validate(payload["plan"]) if payload.get("plan") else None
  layout = LabLayout.model_validate(payload["layout"]) if payload.get("layout") else None
  definitions = {d["id"]: InstrumentDefinition.model_validate(d) for d in payload["definitions"]}

  def sink(event: SimEvent) -> None:
    queue.put({"kind": "event", "event": event.model_dump(mode="json")})

  try:
    result = asyncio.run(execute(
      experiment, layout, definitions, sink, payload.get("objective", "makespan"), payload.get("allocation"),
      payload.get("seed", 0), make_pacer=lambda emit: Pacer(conn, emit, payload.get("speed")),
      speed=payload.get("speed"), failures=failures, predicted=predicted,
    ))
    queue.put({"kind": "result", "result": result.to_dict()})
  except Exception as e:
    queue.put({"kind": "result", "result": {"status": "failed", "ok": False, "failures": {"_engine": repr(e)}}})
  finally:
    queue.put(None)


class RunInfo(BaseModel):
  id: str
  experiment_id: str
  version: int
  lab_id: Optional[str]
  objective: str
  allocation: Optional[str]
  seed: int
  speed: Optional[float]
  created_at: datetime
  status: str = "running"
  result: Optional[Dict[str, Any]] = None
  saved_version: Optional[int] = Field(default=None, description="Experiment version the results were saved to")
  recording_id: Optional[str] = Field(default=None, description="The session's recording (labsim.recording)")
  scenario_id: Optional[str] = Field(default=None, description="What-if scenario simulated (labsim.whatif), if any")
  scenario_name: Optional[str] = None
  injected: List[str] = Field(default_factory=list, description="Failures injected (labsim.failures), described")
  recovery: List[str] = Field(default_factory=list, description="The recovery policy of the run, described")


class Run:
  def __init__(self, info: RunInfo, directory: Path) -> None:
    self.info = info
    self.dir = directory
    self.events: List[SimEvent] = []
    self.state = SimState()
    self.cond = threading.Condition()
    self.process: Optional[mp.Process] = None
    self.conn: Any = None
    self.writer: Any = None  # the session's RecordingWriter while it runs
    self.finished = False

  def add(self, event: SimEvent) -> None:
    with self.cond:
      self.events.append(event)
      apply(self.state, event)
      self.cond.notify_all()

  def finish(self, result: Dict[str, Any], persist: Optional[Any] = None) -> None:
    """Status, saved record and the finished flag change together: nobody sees a final status
    for a run that is still being recorded or saved."""
    with self.cond:
      self.info.result = result
      self.info.status = result.get("status", "failed")
      if persist is not None:
        persist()
      self.finished = True
      self.cond.notify_all()

  def wait(self, after: int, timeout: float) -> List[SimEvent]:
    """Events with seq > after; waits up to `timeout` seconds for the first one."""
    with self.cond:
      if not any(e.seq > after for e in self.events) and not self.finished:
        self.cond.wait(timeout)
      return [e for e in self.events if e.seq > after]

  def control(self, message: Dict[str, Any]) -> None:
    if self.finished or self.conn is None or self.info.status != "running":
      raise RuntimeError("the run has finished")
    self.conn.send(message)


class RunManager:
  """Runs simulation sessions; every session is recorded (labsim.recording) as it happens."""

  def __init__(self, root: Path, recordings: Optional[Any] = None) -> None:
    from labsim.recording import RecordingStore
    self.dir = Path(root) / "runs"
    self.dir.mkdir(parents=True, exist_ok=True)
    self.recordings = recordings or RecordingStore(root)
    self.runs: Dict[str, Run] = {}
    self.ctx = mp.get_context("spawn")
    self.recordings.recover(active=set())  # seal recordings a previous server left unfinished
    self._load_finished()

  def _load_finished(self) -> None:
    for meta in self.dir.glob("*/run.json"):
      info = RunInfo.model_validate_json(meta.read_text())
      run = Run(info, meta.parent)
      events: List[SimEvent] = []
      if info.recording_id and self.recordings.exists(info.recording_id):
        with self.recordings.open(info.recording_id) as reader:
          events = reader.sim_events()
      elif (meta.parent / "events.jsonl").exists():  # runs from before recordings existed
        events = [SimEvent.model_validate_json(l) for l in (meta.parent / "events.jsonl").read_text().splitlines() if l]
      for event in events:
        run.add(event)
      if info.status == "running":  # the server stopped mid-run
        info.status = "interrupted"
      run.finished = True
      self.runs[info.id] = run

  def _save(self, run: Run) -> None:
    tmp = run.dir / ".run.json.tmp"
    tmp.write_text(run.info.model_dump_json(indent=2))
    tmp.replace(run.dir / "run.json")  # atomic: readers never see a half-written file

  def start(self, experiment: Dict[str, Any], layout: Optional[Dict[str, Any]], definitions: List[Dict[str, Any]],
            objective: str, allocation: Optional[str], seed: int, speed: Optional[float],
            workflow: Optional[Dict[str, Any]] = None, plan: Optional[Dict[str, Any]] = None,
            scenario: Optional[Dict[str, Any]] = None, failures: Optional[Dict[str, Any]] = None) -> Run:
    """Start a recorded session. `scenario` ({id, name, variation}) marks a what-if run: the
    experiment and layout passed are the scenario's copies, never the stored ones. `failures` is
    a failure plan (labsim.failures) to inject; it is recorded with the run."""
    from labsim.failures import FailurePlan, describe_plan, describe_recovery
    from labsim.recording import RecordingConfig
    injected: List[str] = []
    recovery: List[str] = []
    if failures:
      failure_plan = FailurePlan.model_validate(failures)
      failures = json.loads(failure_plan.model_dump_json()) if (failure_plan.injects() or failure_plan.recovers()) else None
      names = {i["id"]: i.get("name", i["id"]) for i in (layout or {}).get("instruments", [])}
      names.update({r["id"]: r.get("name", r["id"]) for r in experiment.get("resources", [])})
      injected = describe_plan(failure_plan, names) if failure_plan.injects() else []
      recovery = describe_recovery(failure_plan.recovery) if failures else []
    run_id = f"run_{uuid.uuid4().hex[:10]}"
    writer = self.recordings.begin(run_id, experiment, layout, definitions, workflow, plan,
                                   RecordingConfig(objective=objective, allocation=allocation, seed=seed, speed=speed,
                                                   scenario=scenario, failures=failures or None))
    info = RunInfo(id=run_id, experiment_id=experiment["id"], version=experiment["version"],
                   lab_id=experiment.get("lab_id"), objective=objective, allocation=allocation, seed=seed,
                   speed=speed, created_at=datetime.now(timezone.utc), recording_id=writer.metadata.recording_id,
                   scenario_id=(scenario or {}).get("id"), scenario_name=(scenario or {}).get("name"),
                   injected=injected, recovery=recovery)
    run = Run(info, self.dir / run_id)
    run.writer = writer
    run.dir.mkdir(parents=True)
    self._save(run)
    parent_conn, child_conn = self.ctx.Pipe()
    queue = self.ctx.Queue()
    payload = {"experiment": experiment, "layout": layout, "definitions": definitions, "objective": objective,
               "allocation": allocation, "seed": seed, "speed": speed, "failures": failures or None, "plan": plan}
    run.process = self.ctx.Process(target=_child, args=(child_conn, queue, payload), daemon=True)
    run.process.start()
    run.conn = parent_conn
    self.runs[run_id] = run
    threading.Thread(target=self._pump, args=(run, queue), daemon=True).start()
    return run

  def _pump(self, run: Run, queue: Any) -> None:
    result: Optional[Dict[str, Any]] = None
    writer = run.writer
    while True:
      try:
        message = queue.get(timeout=1.0)
      except Exception:
        if run.process is not None and not run.process.is_alive():
          result = result or {"status": "failed", "ok": False, "failures": {"_engine": "the simulation process died"}}
          break
        continue
      if message is None:
        break
      if message["kind"] == "event":
        event = SimEvent.model_validate(message["event"])
        writer.append(event)  # recorded (flushed) before anyone sees it
        run.add(event)
      elif message["kind"] == "result":
        result = message["result"]
    result = result or {"status": "failed", "ok": False}
    writer.finish(result, result.get("status", "failed"))
    self.recordings.seal(writer.metadata.recording_id)  # sealed before anyone is told the run finished
    run.finish(result, persist=lambda: self._save(run))
    if run.process is not None:
      run.process.join(timeout=5)

  def get(self, run_id: str) -> Run:
    return self.runs[run_id]

  def list(self, experiment_id: Optional[str] = None) -> List[RunInfo]:
    infos = [r.info for r in self.runs.values() if experiment_id is None or r.info.experiment_id == experiment_id]
    return sorted(infos, key=lambda i: i.created_at)

  def mark_saved(self, run: Run, version: int) -> None:
    run.info.saved_version = version
    self._save(run)

  def shutdown(self) -> None:
    for run in self.runs.values():
      if run.process is not None and run.process.is_alive():
        run.process.terminate()
