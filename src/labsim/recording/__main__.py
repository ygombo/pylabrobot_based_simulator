"""Inspect .labrec recordings without the app:

  python -m labsim.recording info FILE.labrec
  python -m labsim.recording verify FILE.labrec
  python -m labsim.recording state FILE.labrec --t 700      # reconstructed state at t seconds
  python -m labsim.recording events FILE.labrec [--type operation.completed]
  python -m labsim.recording timeline FILE.labrec [--json]  # as run: lanes, operations, waits, markers
  python -m labsim.recording compare A.labrec B.labrec [--json]  # two recordings side by side
"""

import argparse
import json
import sys

from labsim.recording import RecordingError, RecordingReader


def main(argv=None) -> int:
  parser = argparse.ArgumentParser(prog="python -m labsim.recording", description=__doc__.split("\n")[0])
  sub = parser.add_subparsers(dest="command", required=True)
  for name in ("info", "verify", "state", "events", "timeline"):
    p = sub.add_parser(name)
    p.add_argument("file")
    if name == "state":
      p.add_argument("--t", type=float, required=True, help="simulated seconds")
    if name == "events":
      p.add_argument("--type", help="only this event type")
    if name == "timeline":
      p.add_argument("--json", action="store_true", help="the whole timeline as JSON")
  p = sub.add_parser("compare")
  p.add_argument("file")
  p.add_argument("other")
  p.add_argument("--json", action="store_true")
  args = parser.parse_args(argv)
  if args.command == "compare":
    return _compare(args)
  try:
    with RecordingReader(args.file) as r:
      if args.command == "info":
        meta = r.metadata
        print(json.dumps({"recording_id": meta.recording_id, "status": meta.status, "ok": meta.ok,
                          "experiment": f"{meta.experiment_name} (v{meta.experiment_version})", "lab": meta.lab_name,
                          "objective": meta.objective, "duration_s": meta.duration_s, "events": meta.events,
                          "snapshots": meta.snapshots, "format_version": r.manifest.version if r.manifest else None,
                          "annotations": r.annotations.model_dump()}, indent=2, default=str))
      elif args.command == "verify":
        report = r.verify()
        print("ok" if report.ok else "FAILED", json.dumps(report.checked))
        for problem in report.problems:
          print(" -", problem)
        return 0 if report.ok else 1
      elif args.command == "state":
        print(r.state_at(args.t).model_dump_json(indent=2))
      elif args.command == "timeline":
        from labsim.playback import PlaybackSession  # the playback engine reads recordings
        tl = PlaybackSession(r).timeline()
        if args.json:
          print(tl.model_dump_json(indent=2))
          return 0
        clock = lambda t: "--:--:--" if t is None else f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:04.1f}"
        print(f"{tl.recording_id}: {tl.status}, {tl.events} events, {clock(tl.duration_s)} simulated"
              + (f" (planned {clock(tl.planned_s)})" if tl.planned_s is not None else ""))
        for lane in tl.lanes:
          print(f"  {lane.name:<24} busy {clock(lane.busy_s)} ({lane.busy_s / max(tl.duration_s, 1e-9):.0%}), {len(lane.intervals)} operations")
        print()
        for o in tl.operations:
          wait = f"  waited {clock(o.waited_s)}" if o.waited_s > 0.5 else ""
          print(f"  {clock(o.start_s)} - {clock(o.end_s)}  {o.status:<8} {o.id:<24} {', '.join(o.instruments)}{wait}")
        for m in tl.markers:
          if m.severity != "info":
            print(f"  {clock(m.t)}  {m.severity.upper():<8} {m.label}")
      else:
        for e in r.events():
          if not args.type or e.event_type == args.type:
            print(e.model_dump_json())
  except RecordingError as e:
    print(f"error: {e}", file=sys.stderr)
    return 2
  return 0


def _compare(args) -> int:
  from labsim.playback import PlaybackSession
  from labsim.whatif import compare_recordings  # what-if analysis compares recordings
  from labsim.whatif.analysis import _fmt
  try:
    with RecordingReader(args.file) as a, RecordingReader(args.other) as b:
      result = compare_recordings(PlaybackSession(a), PlaybackSession(b))
  except RecordingError as e:
    print(f"error: {e}", file=sys.stderr)
    return 2
  if args.json:
    print(result.model_dump_json(indent=2))
    return 0
  for tag, side in (("A", result.a), ("B", result.b)):
    print(f"{tag}: {side.recording_id} {side.name}{f' [{side.scenario}]' if side.scenario else ''}, {side.status}, "
          f"{_fmt(side.duration_s)}, waits {_fmt(side.total_wait_s)}")
  print(result.summary)
  for i in result.instruments:
    a = "-" if i.a_utilization is None else f"{i.a_utilization:.0%}"
    b = "-" if i.b_utilization is None else f"{i.b_utilization:.0%}"
    print(f"  {i.name:<28} {a:>5} -> {b:>5}")
  for o in result.operations:
    if o.start_delta_s is None or abs(o.start_delta_s) > 0.5 or abs(o.duration_delta_s or 0) > 0.5:
      start = "-" if o.start_delta_s is None else f"{o.start_delta_s:+.0f} s"
      took = "-" if o.duration_delta_s is None else f"{o.duration_delta_s:+.0f} s"
      print(f"  {o.operation_id:<26} start {start:>8}  duration {took:>8}  {o.a_status} -> {o.b_status}")
  return 0


if __name__ == "__main__":
  sys.exit(main())
