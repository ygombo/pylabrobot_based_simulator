"""Inspect .labrec recordings without the app:

  python -m labsim.recording info FILE.labrec
  python -m labsim.recording verify FILE.labrec
  python -m labsim.recording state FILE.labrec --t 700      # reconstructed state at t seconds
  python -m labsim.recording events FILE.labrec [--type operation.completed]
"""

import argparse
import json
import sys

from labsim.recording import RecordingError, RecordingReader


def main(argv=None) -> int:
  parser = argparse.ArgumentParser(prog="python -m labsim.recording", description=__doc__.split("\n")[0])
  sub = parser.add_subparsers(dest="command", required=True)
  for name in ("info", "verify", "state", "events"):
    p = sub.add_parser(name)
    p.add_argument("file")
    if name == "state":
      p.add_argument("--t", type=float, required=True, help="simulated seconds")
    if name == "events":
      p.add_argument("--type", help="only this event type")
  args = parser.parse_args(argv)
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
      else:
        for e in r.events():
          if not args.type or e.event_type == args.type:
            print(e.model_dump_json())
  except RecordingError as e:
    print(f"error: {e}", file=sys.stderr)
    return 2
  return 0


if __name__ == "__main__":
  sys.exit(main())
