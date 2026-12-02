"""labsim from the command line: one entry point for every module.

  labsim app [--port 8000] [--data-dir data]        the web app
  labsim experiments [--data-dir data]               experiments and their versions
  labsim run EXPERIMENT_ID [options]                 plan, simulate and record a run, as the app does
  labsim check [--data-dir data]                     verify a data directory (after an upgrade, a copy)
  labsim recording verify|info|timeline|compare ...  recordings (.labrec)
  labsim whatif compare|suggest EXPERIMENT_ID        what-if analysis
  labsim failures example|check|run ...              failure plans

`python -m labsim ...` is the same command.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import List, Optional

SUBMODULES = {
  "recording": "labsim.recording.__main__",
  "whatif": "labsim.whatif.__main__",
  "failures": "labsim.failures.__main__",
  "check": "labsim.check",
}


def _fmt(t: Optional[float]) -> str:
  if t is None:
    return "-"
  t = int(round(t))
  return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def experiments(argv: List[str]) -> int:
  parser = argparse.ArgumentParser(prog="labsim experiments")
  parser.add_argument("--data-dir", default="data")
  args = parser.parse_args(argv)
  from labsim.ir import ExperimentStore
  for s in ExperimentStore(Path(args.data_dir)).list():
    print(f"{s.id}  v{s.version:<3} {s.status:<10} {s.name}")
  return 0


def run(argv: List[str]) -> int:
  parser = argparse.ArgumentParser(prog="labsim run", description="Plan, simulate and record one experiment "
                                   "version, exactly as the app's Start button does (the run and its recording "
                                   "appear in the app).")
  parser.add_argument("experiment_id")
  parser.add_argument("--data-dir", default="data")
  parser.add_argument("--version", type=int)
  parser.add_argument("--objective", help="default: the stored schedule's, else makespan")
  parser.add_argument("--allocation", choices=["assigned", "pool"])
  parser.add_argument("--seed", type=int, default=0)
  parser.add_argument("--failures", type=Path, help="failure plan (JSON) to inject")
  parser.add_argument("--save", action="store_true", help="save the results into the experiment (a new version)")
  parser.add_argument("--use-simulated-durations", action="store_true", help="with --save: update duration estimates")
  parser.add_argument("--quiet", action="store_true")
  args = parser.parse_args(argv)

  from labsim.app.runs_api import RunRefused, save_run_results, start_experiment_run
  from labsim.engine.process import RunManager
  from labsim.failures import FailurePlan
  from labsim.ir import ExperimentStore
  from labsim.twin import TwinStore

  root = Path(args.data_dir)
  store, twin = ExperimentStore(root), TwinStore(root)
  try:
    experiment = store.get(args.experiment_id, args.version)
    failures = FailurePlan.model_validate_json(args.failures.read_text()) if args.failures else None
  except Exception as e:
    print(f"error: {e}", file=sys.stderr)
    return 2
  runs = RunManager(root)
  try:
    try:
      r = start_experiment_run(runs, twin, experiment, args.objective, args.allocation, args.seed, None, failures)
    except RunRefused as e:
      print(f"error: {e}", file=sys.stderr)
      return 2
    if not args.quiet:
      print(f"{experiment.name} v{experiment.version}: run {r.info.id} ({r.info.objective}), recording {r.info.recording_id}")
      for line in r.info.injected:
        print(f"  injected: {line}")
    shown = 0.0
    while not r.finished:
      time.sleep(0.2)
      if not args.quiet and time.monotonic() - shown > 2:
        shown = time.monotonic()
        state = r.state
        print(f"  {_fmt(state.t)} simulated, {round(state.progress * 100)}% of operations", flush=True)
    result = r.info.result or {}
    planned = result.get("planned_makespan_s")
    print(f"{r.info.status}: {'ok' if result.get('ok') else 'NOT ok'}, {_fmt(result.get('makespan_s'))} simulated"
          f" (planned {_fmt(planned)})")
    for op, error in (result.get("failures") or {}).items():
      print(f"  failed   {op}: {error}")
    if result.get("skipped"):
      print(f"  skipped  {len(result['skipped'])} operation(s)")
    if result.get("recoveries"):
      print(f"  recovery {len(result['recoveries'])} decision(s)")
    if args.save:
      try:
        saved, _ = save_run_results(runs, twin, store, r, args.use_simulated_durations)
        print(f"saved as version {saved.version}")
      except RunRefused as e:
        print(f"not saved: {e}", file=sys.stderr)
        return 1
    return 0 if result.get("ok") else 1
  finally:
    runs.shutdown()


def app(argv: List[str]) -> int:
  from labsim.app.__main__ import main as app_main
  app_main(argv)
  return 0


def main(argv: Optional[List[str]] = None) -> int:
  argv = list(sys.argv[1:] if argv is None else argv)
  commands = {"app": app, "experiments": experiments, "run": run}
  if not argv or argv[0] in ("-h", "--help", "help"):
    print(__doc__)
    return 0
  command, rest = argv[0], argv[1:]
  if command in commands:
    return commands[command](rest)
  if command in SUBMODULES:
    import importlib
    return importlib.import_module(SUBMODULES[command]).main(rest) or 0
  print(f"labsim: unknown command {command!r}\n{__doc__}", file=sys.stderr)
  return 2


if __name__ == "__main__":
  sys.exit(main())
