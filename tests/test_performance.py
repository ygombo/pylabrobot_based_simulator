"""Performance guards (Milestone 12). Mostly structural, so they do not flake: how many
snapshots a long sparse recording gets, that opening a recording does not parse every snapshot,
that planning and running stay far from quadratic blow-ups. Generous time limits back them up.

  python tests/test_performance.py [PLATES ...]    prints a benchmark (default 24 96 384)
"""

import asyncio
import pathlib
import sys
import tempfile
import time
import unittest

from labsim.engine import execute
from labsim.ir import Experiment, InstrumentRole, Operation, Protocol
from labsim.planning import plan
from labsim.playback import PlaybackSession
from labsim.recording import RecordingConfig, RecordingStore
from labsim.twin import BUILTIN_DEFINITIONS
from labsim.workflow import build_workflow

DEFS = {d.id: d for d in BUILTIN_DEFINITIONS}


def synthetic(plates: int) -> Experiment:
  """A screening campaign: every plate is prepared, incubated (one shared incubator, so plates
  queue) and read."""
  ops = []
  for i in range(1, plates + 1):
    g = f"p{i}"
    ops += [
      Operation(id=f"{g}_prep", type="wait", group=g, instrument="handler", parameters={"duration_s": 60}, estimated_duration_s=60),
      Operation(id=f"{g}_incubate", type="wait", group=g, instrument="incubator", parameters={"duration_s": 1800},
                estimated_duration_s=1800, dependencies=[f"{g}_prep"]),
      Operation(id=f"{g}_read", type="wait", group=g, instrument="reader", parameters={"duration_s": 45},
                estimated_duration_s=45, dependencies=[f"{g}_incubate"]),
    ]
  return Experiment(id=f"exp_{plates}", name=f"{plates} plates", protocol=Protocol(name="synthetic"),
                    instruments=[InstrumentRole(id=r, name=r) for r in ("handler", "incubator", "reader")], operations=ops)


def timed(f):
  t0 = time.perf_counter()
  result = f()
  return result, time.perf_counter() - t0


def record(x: Experiment, root: pathlib.Path):
  events = []
  p = plan(x, None, DEFS)
  asyncio.run(execute(x, None, DEFS, events.append, predicted=p))
  store = RecordingStore(root)
  writer = store.begin("run_perf", x.model_dump(mode="json"), None, [], None, None, RecordingConfig(objective="makespan"))
  for e in events:
    writer.append(e)
  writer.finish({"status": "completed", "ok": True, "makespan_s": events[-1].t}, "completed")
  store.seal(writer.metadata.recording_id)
  return store, writer.metadata.recording_id, events


class TestScaling(unittest.TestCase):
  def test_plan_and_run_96_plates(self):
    x = synthetic(96)
    p, planning = timed(lambda: plan(x, None, DEFS))
    self.assertTrue(p.complete)
    self.assertLess(planning, 2.0)  # about 0.1 s today
    events = []
    result, running = timed(lambda: asyncio.run(execute(x, None, DEFS, events.append, predicted=p)))
    self.assertEqual(result.makespan_s, p.metrics.makespan_s)
    self.assertLess(running, 5.0)  # about 0.2 s today

  def test_sparse_long_recordings_stay_small_and_open_lazily(self):
    x = synthetic(96)  # about two days of simulated time, an event every few minutes
    with tempfile.TemporaryDirectory() as tmp:
      store, rid, events = record(x, pathlib.Path(tmp))
      with store.open(rid) as reader:
        snapshots = reader.snapshots()
        # A snapshot by time needs 50 events since the last one, or 250 events in all.
        self.assertLessEqual(len(snapshots), len(events) // 50 + 2)
        self.assertEqual(snapshots._parsed, {})  # positions only, until a state is needed
        session = PlaybackSession(reader)
        session.state_at_time(events[len(events) // 2].t)
        self.assertLessEqual(len(snapshots._parsed), 1)
        self.assertTrue(reader.verify().ok)


def benchmark(sizes):
  for n in sizes:
    x = synthetic(n)
    wf, t_wf = timed(lambda: build_workflow(x, None, DEFS))
    p, t_plan = timed(lambda: plan(x, None, DEFS, workflow=wf))
    events = []
    _, t_run = timed(lambda: asyncio.run(execute(x, None, DEFS, events.append, predicted=p)))
    with tempfile.TemporaryDirectory() as tmp:
      (store, rid, _), t_rec = timed(lambda: record(x, pathlib.Path(tmp)))
      _, t_open = timed(lambda: PlaybackSession(store.open(rid)).timeline())
      size = store.archive_path(rid).stat().st_size
    print(f"{n:4} plates {len(x.operations):5} ops: workflow {t_wf * 1000:7.0f} ms  plan {t_plan * 1000:7.0f} ms  "
          f"run {t_run * 1000:7.0f} ms  record+run {t_rec * 1000:7.0f} ms  open {t_open * 1000:6.0f} ms  "
          f"{len(events)} events, {size // 1024} kB")


if __name__ == "__main__":
  benchmark([int(a) for a in sys.argv[1:]] or [24, 96, 384])
