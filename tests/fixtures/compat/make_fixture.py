"""Write a data directory with an *older* labsim, for the backward-compatibility tests.

    git worktree add /tmp/labsim-m8 8a69b1e        # or f932919 (Milestone 10)
    PYTHONPATH=/tmp/labsim-m8/src python tests/fixtures/compat/make_fixture.py OUT_DIR

It uses only what that version's API offers, as a user would have: the template labs and
experiments, a lab edit, an experiment edit, a saved schedule, a recorded run saved into the
experiment, a run left unsaved, and (if the version has them) recording annotations and what-if
scenarios with a simulated scenario.
"""

import pathlib
import shutil
import sys
import time

from fastapi.testclient import TestClient

import labsim
from labsim.app import create_app


def wait(client, run_id):
  for _ in range(600):
    info = client.get(f"/api/runs/{run_id}").json()["info"]
    if info["status"] != "running":
      return info
    time.sleep(0.2)
  raise SystemExit("run did not finish")


def main(out: pathlib.Path) -> None:
  if out.exists():
    shutil.rmtree(out)
  print("labsim from", pathlib.Path(labsim.__file__).parent)
  with TestClient(create_app(out)) as c:
    routes = set(c.get("/openapi.json").json()["paths"])
    labs = c.get("/api/labs").json()
    lab = c.get(f"/api/labs/{next(l['id'] for l in labs if 'bsorbance' in l['name'])}").json()
    lab["name"] = lab["name"] + " (edited)"
    saved = c.put(f"/api/labs/{lab['id']}", json=lab)
    assert saved.status_code == 200, saved.text
    xs = c.get("/api/experiments").json()
    xid = next(x["id"] for x in xs if x["template"].startswith("absorbance"))
    x = c.get(f"/api/experiments/{xid}").json()["experiment"]
    changed = c.post(f"/api/experiments/{xid}/changes", json={"base_version": x["version"], "source": "user",
                     "changes": [{"type": "update_operation", "id": "p1_read", "fields": {"description": "Read plate 1 (edited)"}}]})
    assert changed.status_code == 200, changed.text
    version = changed.json()["experiment"]["version"]
    sched = c.post(f"/api/experiments/{xid}/schedule", json={"base_version": version, "objective": "makespan"})
    assert sched.status_code == 200, sched.text
    version = sched.json()["experiment"]["version"]
    run = c.post(f"/api/experiments/{xid}/runs", json={"version": version}).json()
    info = wait(c, run["id"])
    assert c.post(f"/api/runs/{run['id']}/save", json={}).status_code == 200
    other = c.post(f"/api/experiments/{xid}/runs", json={"version": version, "objective": "fifo"}).json()
    other_info = wait(c, other["id"])
    if info.get("recording_id"):
      c.patch(f"/api/recordings/{info['recording_id']}", json={"name": "Saved run", "description": "from an older labsim"})
    if any("/scenarios" in p for p in routes):
      s = c.post(f"/api/experiments/{xid}/scenarios", json={"name": "Another shaker", "variation": {"add_instruments": [{"copy_of": "heater_shaker"}]}}).json()
      c.post(f"/api/experiments/{xid}/scenarios", json={"name": "FIFO", "variation": {"objective": "fifo"}})
      latest = c.get(f"/api/experiments/{xid}").json()["experiment"]["version"]
      wait(c, c.post(f"/api/experiments/{xid}/scenarios/{s['id']}/runs", json={"version": latest}).json()["id"])
    print("experiment", xid, "runs", run["id"], other_info["id"])
  for path in sorted(out.rglob("*")):
    if path.is_file():
      print(f"  {path.relative_to(out)} {path.stat().st_size} B")


if __name__ == "__main__":
  main(pathlib.Path(sys.argv[1]).resolve())
