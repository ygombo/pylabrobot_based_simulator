"""What-if analysis from the command line, over an app data directory:

  python -m labsim.whatif experiments                   # ids and names
  python -m labsim.whatif compare EXPERIMENT_ID         # baseline and stored scenarios, planned
  python -m labsim.whatif suggest EXPERIMENT_ID         # bottleneck and generated scenarios
  ... [--data-dir data] [--version N] [--json]
"""

import argparse
import sys
from pathlib import Path

from labsim.ir import ExperimentStore, service
from labsim.twin import TwinStore
from labsim.whatif import ScenarioStore, compare_scenarios, suggest
from labsim.whatif.analysis import _fmt


def _row(r, baseline=False) -> str:
  total = _fmt(r.makespan_s) if r.makespan_s is not None else "infeasible"
  delta = "" if baseline or r.delta_s is None else f"{'+' if r.delta_s >= 0 else '-'}{_fmt(abs(r.delta_s))}"
  return f"  {r.name[:32]:<32} {total:>9} {delta:>9}  wait {_fmt(r.total_wait_s):>8}  {', '.join(r.changes) or '-'}"


def main(argv=None) -> int:
  parser = argparse.ArgumentParser(prog="python -m labsim.whatif", description=__doc__.split("\n")[0])
  parser.add_argument("--data-dir", default="data")
  sub = parser.add_subparsers(dest="command", required=True)
  sub.add_parser("experiments")
  for name in ("compare", "suggest"):
    p = sub.add_parser(name)
    p.add_argument("experiment_id")
    p.add_argument("--version", type=int)
    p.add_argument("--json", action="store_true")
  args = parser.parse_args(argv)
  root = Path(args.data_dir)
  store = ExperimentStore(root)
  if args.command == "experiments":
    for s in store.list():
      print(f"{s.id}  v{s.version}  {s.name}")
    return 0
  twin = TwinStore(root)
  try:
    experiment = store.get(args.experiment_id, args.version)
  except Exception as e:
    print(f"error: {e}", file=sys.stderr)
    return 2
  layout, definitions = service.lab_for(experiment, twin)
  if args.command == "compare":
    result = compare_scenarios(experiment, layout, definitions or {}, ScenarioStore(root).list(experiment.id))
    if args.json:
      print(result.model_dump_json(indent=2))
      return 0
    print(f"{experiment.name} v{experiment.version}")
    print(_row(result.baseline, baseline=True))
    for r in result.scenarios:
      print(_row(r))
    print(f"\n{result.baseline.bottleneck.summary}\n{result.reason}")
  else:
    result = suggest(experiment, layout, definitions or {}, ScenarioStore(root).list(experiment.id))
    if args.json:
      print(result.model_dump_json(indent=2))
      return 0
    print(f"{experiment.name} v{experiment.version}: {result.baseline.bottleneck.summary}\n")
    print(_row(result.baseline, baseline=True))
    for s in result.suggestions:
      print(_row(s.result) + ("" if s.helps else "  (no gain)"))
    print(f"\n{result.summary}")
  return 0


if __name__ == "__main__":
  sys.exit(main())
