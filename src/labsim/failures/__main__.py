"""Failure simulation from the command line, over an app data directory:

  python -m labsim.failures example                          # a failure plan to start from (JSON)
  python -m labsim.failures check EXPERIMENT_ID PLAN.json    # does the plan fit the experiment?
  python -m labsim.failures run EXPERIMENT_ID PLAN.json      # simulate with the failures, and without
  ... [--data-dir data] [--version N] [--seed N] [--json]

`run` simulates in this process (not recorded): the experiment once as it is and once with the
failure plan, and reports what the failures cost, what failed and every recovery decision.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

from labsim.failures import (
  FailurePlan, InstrumentFailure, OperationFailure, RecoveryPolicy, Shortage, check_plan, describe_recovery,
)
from labsim.ir import ExperimentStore, service
from labsim.ir.models import schedule_fingerprint
from labsim.twin import TwinStore

EXAMPLE = FailurePlan(
  failures=[
    InstrumentFailure(instance="heater_shaker", at_s=700, duration_s=600, reason="lost power"),
    OperationFailure(operation="p1_read", attempts=1, error="barcode not read"),
    Shortage(resource="tips", available=16, reason="partial rack loaded"),
  ],
  recovery=RecoveryPolicy(retries=1, retry_delay_s=30, switch_instrument=True, replenish_after_s=300),
)


def _fmt(t: float) -> str:
  t = int(round(t))
  return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def _load(args):
  root = Path(args.data_dir)
  store, twin = ExperimentStore(root), TwinStore(root)
  experiment = store.get(args.experiment_id, args.version)
  layout, definitions = service.lab_for(experiment, twin)
  plan = FailurePlan.model_validate_json(Path(args.plan).read_text())
  return experiment, layout, definitions or {}, plan


def main(argv=None) -> int:
  parser = argparse.ArgumentParser(prog="python -m labsim.failures", description=__doc__.split("\n")[0])
  parser.add_argument("--data-dir", default="data")
  sub = parser.add_subparsers(dest="command", required=True)
  sub.add_parser("example")
  for name in ("check", "run"):
    p = sub.add_parser(name)
    p.add_argument("experiment_id")
    p.add_argument("plan", help="failure plan (JSON file)")
    p.add_argument("--version", type=int)
    if name == "run":
      p.add_argument("--seed", type=int, default=0)
      p.add_argument("--json", action="store_true")
  args = parser.parse_args(argv)
  if args.command == "example":
    print(EXAMPLE.model_dump_json(indent=2, exclude_none=True))
    return 0
  try:
    experiment, layout, definitions, plan = _load(args)
  except Exception as e:
    print(f"error: {e}", file=sys.stderr)
    return 2
  problems = check_plan(plan, experiment, layout)
  if args.command == "check":
    for p in problems:
      print(f"  - {p}")
    print("the plan fits the experiment" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0
  if problems:
    print("the failure plan does not fit: " + "; ".join(problems), file=sys.stderr)
    return 1

  from labsim.engine import execute  # patches asyncio.sleep while it runs: only in this command
  fresh = experiment.schedule is not None and experiment.schedule.fingerprint == schedule_fingerprint(experiment)
  objective = experiment.schedule.objective if fresh else "makespan"
  allocation = experiment.schedule.allocation if fresh else None
  events = []
  clean = asyncio.run(execute(experiment, layout, definitions, lambda e: None, objective, allocation, args.seed))
  failing = asyncio.run(execute(experiment, layout, definitions, events.append, objective, allocation, args.seed,
                                failures=plan))
  if args.json:
    print(json.dumps({"clean": clean.to_dict(), "with_failures": failing.to_dict(),
                      "cost_s": round(failing.makespan_s - clean.makespan_s, 6)}, indent=2, default=str))
    return 0
  print(f"{experiment.name} v{experiment.version} (objective {objective}, seed {args.seed})")
  for line in failing.injected:
    print(f"  injected: {line}")
  if describe_recovery(plan.recovery):
    print(f"  recovery: {', '.join(describe_recovery(plan.recovery))}")
  cost = failing.makespan_s - clean.makespan_s
  print(f"\n  without failures {_fmt(clean.makespan_s):>9}  {'ok' if clean.ok else 'with failures'}")
  print(f"  with failures    {_fmt(failing.makespan_s):>9}  {'ok' if failing.ok else 'NOT ok'}"
        f"  ({'+' if cost >= 0 else '-'}{_fmt(abs(cost))})")
  for op, error in failing.failures.items():
    print(f"  failed   {op}: {error}")
  if failing.skipped:
    print(f"  skipped  {len(failing.skipped)} operation(s): {', '.join(list(failing.skipped)[:6])}"
          f"{' ...' if len(failing.skipped) > 6 else ''}")
  for op, n in failing.attempts.items():
    print(f"  attempts {op}: {n}")
  shown = {"instrument.failed", "instrument.recovered", "operation.attempt_failed", "operation.delayed", "recovery",
           "resource.shortage", "resource.exhausted", "resource.replenished"}
  print()
  for e in events:
    if e.type in shown:
      detail = ", ".join(f"{k}={v}" for k, v in e.data.items() if k not in ("name",))
      print(f"  {_fmt(e.t):>9}  {e.type:<25} {detail}")
  return 0 if failing.ok else 1


if __name__ == "__main__":
  sys.exit(main())
