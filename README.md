# labsim

Simulated lab instruments for [PyLabRobot](https://github.com/PyLabRobot/pylabrobot). Protocols
written against PyLabRobot's standard front ends (`LiquidHandler`, `PlateReader`, `HeaterShaker`)
run unchanged on these simulators; swap the backend to run them on hardware.

What the simulators add over PyLabRobot's built-in "chatterbox" backends:

- **Virtual time.** Inside a `Simulation`, `asyncio.sleep` advances a simulated clock, so a 1 h
  incubation finishes instantly and every run gives the same timeline. Parallel work
  (`asyncio.gather`) takes as long as its slowest branch.
- **A chemistry model.** `sim.world` tracks which species are in every container and tip (PLR's
  volume tracker only tracks volume), so readers respond to what you actually pipetted.
- **Physical rules.** Overflowing wells, over-aspirating, shaking an unlocked plate, out-of-range
  temperatures or speeds, and reading with the drawer open all raise `SimulationError`.
- **A timeline.** Every operation is logged with simulated start and end times, for throughput and
  scheduling analysis.

PyLabRobot is pinned to `1.0.0b1`, where these front ends live under `pylabrobot.legacy.*`.

The project has grown into a lab automation digital twin. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
describes how it is built; [DEVELOPMENT.md](DEVELOPMENT.md) has the milestones, decisions and
known limits.

## Lab workspace (web app)

```bash
.venv/bin/labsim app            # then open http://127.0.0.1:8000 (data is stored in ./data)
```

The workspace has two modes, switched at the top left. The ☾ / ☀ button at the top right
switches between the light and dark themes; until you pick one, the app follows your system setting.

**Experiment** (the default) takes an experiment through four steps, each on its own page:

0. **Design** (where a first visit starts): describe what you want to run in your own words,
   e.g. "an ELISA on 2 plates with a washer, an incubator and a reader, to get a standard curve
   at 450 nm". The assistant drafts the whole experiment:
   - the protocol, from a template when one fits, otherwise written step by step;
   - the lab, an existing one or a new one built from the instrument library;
   - the planned time and bottleneck, calculated by the planner.

   Values you did not give are marked as the assistant's choice, with the questions that matter
   most. **Build & run** creates the experiment (and the lab), stores the best schedule and
   starts the simulation. Keep talking to refine it ("use 4 plates", "shorter incubation"):
   each change shows its effect on the planned time, and **Apply & re-run** runs the new
   version. It needs Anthropic credentials (see the Assistant tab below).
1. **Protocol**: the steps listed by plate in the order they run, each with its instrument and
   estimated duration. Validation problems are listed above them. Click a step to see or edit it
   beside the list, together with the parameters and instrument assignments. A dependency graph
   is one click away.
2. **Schedule**: the chosen schedule in numbers (total time, best possible time, plate waiting,
   busiest instrument) above the comparison of scheduling objectives and a Gantt chart of every
   instrument and plate. What-if scenarios are on the same page.
3. **Run**: the simulation with the lab in 3D:
   - Before the start, the planned schedule.
   - During the run, a status tile per instrument (working, idle, holding a plate, down) with
     the step it runs, and plates moving in 3D along their arcs. Tabs below: the timeline,
     a plate tracker (where each plate is, its progress, its next step, time waited), and
     the events in plain words.
   - At the end, the Results tab:
     - the outcome and the total time against the plan;
     - each plate read as a heat map or by condition, with mean, SD and CV per condition;
     - a standard curve with R² when the protocol varies one component;
     - each plate's history, and instrument use;
     - a CSV download of every well.

   An experiment with validation errors cannot be started. The page says why.

The header shows each step's state (valid or not, the planned time, the run's status). The
assistant opens beside any step. The lab is shown, never edited, in this mode.

**Lab layout** is an interactive 3D layout editor for the lab:

- Drag instruments from the library onto the floor or a bench top, or click one to place it in
  free space.
- Move and rotate instruments with the gizmo; moves snap to the grid and rotations to 15°.
- Edit position, dimensions, colour and state in the properties panel.
- Shift-click two instruments to measure the clearance between them.
- Every edit is checked on the server for collisions, out-of-bounds placement, missing access
  clearance and unsupported (floating) instruments. Problems are highlighted and listed in the
  issues panel.
- Layouts are saved with revision checks, and can be exported or imported as JSON (custom
  instrument definitions travel with them).

The **Experiment** tab works with experiments in the Experiment IR (`labsim.ir`):
- Create one from a protocol template: the absorbance standard curve from `simple_experiment`,
  or a fluorescence assay with a 24 h incubation.
- Bind it to a lab. Instruments are assigned by capability, each choice is explained, and you can
  override it.
- Edit parameters. Each value shows where it came from (user, assumption, estimate, AI), and
  every change is previewed as a diff and saved as a new, immutable version.
- Validation covers missing parameters (nothing critical is assumed), liquid volumes, tips,
  instrument capabilities and operating limits. The Operations tab lists every step with its
  instrument and estimated duration.
- The **Workflow** tab shows the dependency graph: lanes per plate, the critical path, and the
  lower bound on total time with the busiest instrument. The workflow engine (`labsim.workflow`)
  catches order problems: races between operations that don't wait for each other, a plate not
  on the instrument that needs it, liquid drawn before it was added, and instrument capacity.
  Operations can be added and edited there, with the same diff preview.
- The **Schedule** tab plans the experiment on the lab's instruments (`labsim.planning`):
  - It compares four objectives (shortest, first come first served, least waiting, balanced
    over a pool of instruments) against a lower bound.
  - It shows a Gantt chart with instrument lanes, plate holds and waiting periods, and explains
    why each step starts when it does.
  - The chosen schedule can be stored in the experiment as a new version. It is shown as out of
    date once the experiment changes.
- The **Assistant** tab (`labsim.ai`, Claude) turns plain-language requests into proposals:
  - It can create an experiment from a description, change one ("incubate for 10 minutes"), or
    answer questions from the planner's numbers and the what-if analysis.
  - Asked "what if ...", it proposes a what-if scenario. The app plans it on copies and shows
    the result, and "Add to What-if" keeps it there (tagged AI). Nothing is changed or simulated.
  - When you describe an experiment broadly, it fills in typical values so the draft can run,
    lists them as its choices and asks about the ones that matter most. A value counts as yours
    only when your own words are quoted; everything else is shown as an AI recommendation.
  - Nothing changes until you accept a proposal. It needs `ANTHROPIC_API_KEY` or
    `ant auth login`; without credentials it is off and everything else works.
- The **Simulation** tab runs the experiment in the simulator (`labsim.engine`), generically from
  the IR:
  - Simulated PyLabRobot instruments where they exist (STAR firmware, heater-shaker, plate
    reader); virtual instruments otherwise.
  - Speeds from 1× to as fast as possible, with pause, step and stop, and a live event stream.
  - Simulated measurements, which can be saved into the experiment, always marked simulated.
  - The 3D workspace follows the run: plates as objects on their instruments, moving between
    them, and busy instruments pulsing with their current step.
  - A time slider and playback for finished runs, an as-run Gantt, and live step status in the
    workflow graph and operations table. Everything comes from the run's events.
- Every session is **recorded** (`labsim.recording`) into a sealed, read-only `.labrec` archive:
  - It holds the experiment version, lab layout, definitions, workflow, plan, every event and
    state snapshots, with checksums.
  - The **Recordings** library can search, rename, verify, export, import and open
    recordings for playback.
  - `python -m labsim.recording info|verify|state|events|timeline FILE` reads one without the app.
- **Playback** (`labsim.playback`) rebuilds a recorded session from the recording alone:
  - The 3D view shows the recorded lab, read-only and marked as playback, even when it is not
    one of your labs. Playback never starts or controls a run.
  - Controls: play, pause, stop, restart, step by event or by operation (also ← → and
    Shift+← →), jump to start or end, seek to a typed time, and speeds 0.25× to 100× and
    beyond.
  - The interactive timeline shows instrument lanes, plates with their waiting periods,
    transfers, failures, warnings and readings. Clicking an item jumps there, highlights its
    instrument in 3D and shows the operation or event in detail.
  - Events load in windows around the playhead, so long recordings open instantly. States are
    tested to equal the live run's exactly.
- The **What-if** tab (`labsim.whatif`) compares scenarios of an experiment without changing the
  experiment or the lab:
  - A scenario can change the objective, the instrument allocation, protocol parameters, role
    assignments and durations. It can also add copies of instruments (placed in free space) or
    take instruments out of service.
  - Every scenario is planned against the baseline: total time, difference, waiting,
    utilization per instrument, and Gantt charts on one time scale.
  - The bottleneck comes from the plan's critical chain: the instrument the end time waits
    for, or "dependencies" when more instruments cannot help.
  - "Suggest improvements" generates scenarios aimed at the bottleneck and shows what each
    would gain.
  - Any scenario can be simulated (recorded, playable). The comparison then shows the
    simulated time next to the planned one, and which operations took longer than planned.
  - Two recordings, from the library or a scenario and its baseline, can be compared on aligned
    timelines.
  - `python -m labsim.whatif compare|suggest EXPERIMENT_ID` and
    `python -m labsim.recording compare A B` do the same without the app.
- **Failure simulation** (`labsim.failures`): runs and scenarios can carry a failure plan.
  - **What can fail:**
    - an instrument goes down at a time, for a while or for good, interrupting what runs on it
    - an operation fails on its first attempts
    - an operation starts late or runs long
    - a liquid or tip rack holds less than the protocol needs
    - random failure and delay rates, repeatable under a seed
  - **Recovery policy:** retry after a delay, switch to another capable instrument, wait for the
    repair, have an operator replenish what ran out, then skip what depends on a failure or
    abort.
  - Consequences follow the physics: a failed heater-shaker cools and must reheat, and a
    shortage empties real wells and racks. Every failure and recovery decision is an event.
  - Set failures with the **Failures** button in the Simulation tab, or in a what-if scenario.
    The 3D view, the as-run Gantt, playback and recording comparison show downtime, failed
    attempts and recoveries.
  - "Suggest improvements" also proposes risks for the bottleneck. Simulated, they show what a
    failure costs against the baseline run and what recovery saves.
  - Runs with injected failures are recorded but never saved into the experiment.
  - From the command line: `python -m labsim.failures example|check|run`.
- `examples/simple_experiment.py --export-ir FILE` / `--experiment FILE` converts between its
  config and the IR, and runs IR files on the simulator.
- `examples/experiments/dye_calibration_curve.json` is a ready-to-import experiment (an
  8-point dye calibration on 3 plates, read at 430 nm and at 600 nm for background). To use
  it, open the Protocol page, click **Import** in the panel on the right, then go to Run.

The same logic is available without the UI in `labsim.twin` (models, geometry, validation,
placement, store) and over HTTP (see `/docs` while the app runs).

## Command line

```bash
labsim experiments                      # ids, versions, status
labsim run EXPERIMENT_ID [--save]       # plan, simulate and record a run, as the app's Start button does
labsim run EXPERIMENT_ID --failures plan.json   # ... with injected failures (labsim failures example)
labsim check                            # verify a data directory: files, recordings, schedules, scenarios
labsim whatif compare|suggest EXPERIMENT_ID
labsim recording verify|timeline|compare ...
```

Every command takes `--data-dir` (default `./data`). `python -m labsim ...` is the same. Runs
started from the command line appear in the app, and their recordings in the library.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest
.venv/bin/python examples/serial_dilution_assay.py
.venv/bin/python examples/simple_experiment.py --backends labsim  # or --backends plr
```

`examples/simple_experiment.py` runs the experiment through the scheduler, one job per assay
plate (`--plates 1-4`, default 2). It prints what workcell scheduling software would show: the
schedule as executed (start, end, queue time per task), a Gantt chart per instrument,
utilization and throughput, then the execution log of every task down to the low-level commands
(Hamilton STAR firmware, or driver commands for the other instruments). The full report is saved
to `runs/` (`--full` prints firmware commands untruncated). With `--backends plr` it uses only
PyLabRobot's built-in simulators.

Every experimental parameter is a field of `ExperimentConfig`: plates, dye volumes (one per
column), well volume, dye stock concentration and absorptivity, wavelength, incubation temperature,
shaking speed and time, pre-heat, noise seed. Set them in a JSON file, with flags, or both (flags
override the file):

```bash
python examples/simple_experiment.py --print-config > my_run.json    # defaults as JSON; edit it
python examples/simple_experiment.py --config my_run.json --plates 3
python examples/simple_experiment.py --dye-volumes 0,10,20,40 --temperature 30 --minutes 15
python examples/simple_experiment.py --help                         # all parameters
```

`examples/configs/six_point_curve.json` is an example. The parameters are checked before the run
starts (plate count, well capacity, reagent volume, heater-shaker temperature and speed limits,
misspelled keys), and every report begins with the parameters it ran with.

To schedule your own workflow, use `labsim.scheduler.Scheduler`: one `Task` per unit of work,
naming the instruments it `uses` (busy during the task), `acquire`s (a plate now sits on it) and
`release`s; group a sample's tasks into a job with `add_job`; `await scheduler.run()`.

To record your own protocols, use `labsim.protocol.ProtocolRecorder`: register instruments with
`add_instrument`, label steps with `step(...)`, run inside `with recorder.recording():`, then
`print(recorder.render())`.

## Usage

```python
from pylabrobot.legacy.liquid_handling import LiquidHandler
from pylabrobot.resources.hamilton import STARLetDeck
from labsim import Simulation, SimLiquidHandlerBackend, Species

async def main():
  with Simulation(seed=0) as sim:
    sim.world.register(Species("dye", absorptivity={450: 20_000.0}))
    lh = LiquidHandler(backend=SimLiquidHandlerBackend(sim), deck=STARLetDeck())
    await lh.setup()
    # ... build the deck, then sim.world.fill(well, 200, dye=100) ...
    print(sim.format_timeline())
```

`labsim.workcell.build_assay_workcell` builds a complete reference layout: a STARlet deck with tips,
two plates, a heater-shaker and a plate reader.

## Layout

| Path | What it is |
|---|---|
| `src/labsim/clock.py` | `VirtualClock`: deterministic virtual time that replaces `asyncio.sleep` |
| `src/labsim/world.py` | `Species`, `Mixture`, `World`: what is in each container and tip |
| `src/labsim/simulation.py` | `Simulation`: clock + world + seeded RNG + timeline |
| `src/labsim/backends/` | Simulated liquid handler, Hamilton STAR (firmware + physics), plate reader, heater-shaker |
| `src/labsim/protocol.py` | `ProtocolRecorder`: prints a run as a protocol, down to firmware commands |
| `src/labsim/scheduler.py` | `Scheduler`: jobs and tasks dispatched on shared instruments; schedule, Gantt, utilization |
| `src/labsim/workcell.py` | Reference deck layout |
| `src/labsim/twin/` | Digital twin: instrument library, lab layouts, geometry, validation, store |
| `src/labsim/ir/` | Experiment IR: schema, validation, protocol templates, changes, versioned store |
| `src/labsim/workflow/` | Workflow engine: dependency graph, ordered checks, instrument occupancy, bounds |
| `src/labsim/planning/` | Scheduling: deterministic planner, objectives, explanations, schedule verification |
| `src/labsim/ai/` | Experiment assistant: Claude structured-output proposals (templates, step-by-step designs, changes, scenarios), provenance checks, audit trail |
| `src/labsim/engine/` | Simulation engine: IR execution on simulated PyLabRobot instruments, events, run processes |
| `src/labsim/recording/` | Recording: .labrec format, writer, reader (seek, verify), library store, CLI |
| `src/labsim/playback/` | Playback: states at any time or event, event windows, steps, the as-run timeline |
| `src/labsim/whatif/` | What-if analysis: scenarios on copies, bottleneck analysis, generated scenarios, scenario and recording comparison |
| `src/labsim/failures/` | Failure simulation: failure plans (instrument, operation, delay, shortage, random), recovery policy, checks, CLI |
| `src/labsim/app/` | FastAPI server and the browser workspace (`static/`, Three.js copied into the repo) |
| `src/labsim/__main__.py`, `check.py` | The `labsim` command; the data-directory checker |
| `docs/ARCHITECTURE.md` | Architecture: invariants, packages, contracts, data layout, compatibility, extension points |
| `tests/fixtures/compat/` | Data directories written by earlier versions, for the compatibility tests |
| `examples/` | End-to-end protocols |
| `tests/` | Unit and API tests, an example run; `tests/ui/` is a headless-browser smoke test |

## Instrument models

| Backend | Model | Tune with |
|---|---|---|
| `SimLiquidHandlerBackend` | 8 channels + 96-head + gripper arm; moves species proportionally | `LiquidHandlerTiming` |
| `SimSTARBackend` | The above, plus PyLabRobot's Hamilton STAR firmware generator; protocol errors raise before any firmware is built | `LiquidHandlerTiming` |
| `SimPlateReaderBackend` | A = Σ ε·c·l + blank + noise (l from liquid height); fluorescence and luminescence linear in concentration | `PlateReaderModel` |
| `SimHeaterShakerBackend` | First-order heating, optional active cooling, lock and speed limits | `HeaterShakerModel` |

## Adding an instrument

1. Find the abstract backend in `pylabrobot/legacy/<type>/backend.py` (for example
   `IncubatorBackend`, `CentrifugeBackend`, `ThermocyclerBackend`, `SealerBackend`).
2. Subclass it in `src/labsim/backends/`. Take `sim: Simulation` in the constructor.
3. Spend time with `await self.sim.operation(name, action, seconds)`. Read and change contents
   through `self.sim.world`. Raise `SimulationError` for anything the real device would refuse.
4. Attach it to the matching PyLabRobot front end and add a test in `tests/`.

## Limitations

- Only `asyncio.sleep` takes virtual time; any other await counts as instant. Don't run a live
  PyLabRobot visualizer inside a `Simulation`, because its own sleeps would be virtual too.
- Wells are treated as instantly well mixed, and nothing reacts. Kinetics (e.g. temperature-dependent
  reactions during incubation) would go in `World`.
- The timing defaults are placeholders. Calibrate them against logs from your instruments.
# pylabrobot_based_simulator
