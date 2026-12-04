# labsim architecture

labsim is a digital twin for laboratory automation, built on PyLabRobot. You design a lab in
3D, describe an experiment (by hand or with an AI assistant), plan it on the lab's
instruments, simulate it with PyLabRobot front ends on simulated instruments, record every run,
play runs back, compare what-if scenarios, and inject failures to see what they cost.

This document is the map for people who maintain or integrate it: the packages and their
layering, the data contracts between them, where data lives, the invariants every change must
keep, and how they are tested. `DEVELOPMENT.md` has the history (milestones, decisions,
limits); `README.md` has the user's view.

## 1. Invariants

These hold everywhere, and the tests check them.

1. **One source of truth per concern.** The lab is a `LabLayout` (`labsim.twin`). The experiment
   is an `Experiment` in the IR (`labsim.ir`). A run is its event stream (`labsim.engine`). A
   recorded run is its `.labrec` archive (`labsim.recording`). Everything else is derived from
   these: workflows, plans, timelines, comparisons and states.
2. **Deterministic.** The same input gives the same output: layout validation, workflows,
   plans, simulations (virtual clock, seeded randomness, including random failures), playback
   states and what-if analyses. A run without a failure plan is the same event for event as
   before failure simulation existed. This version reproduces runs recorded by earlier
   versions event for event (`tests/test_compat.py`).
3. **AI proposes, code decides.** The assistant's output is a closed schema. Every value it
   proposes goes through the same validators and change layer as a manual edit. Nothing it
   proposes is stored until a person accepts. It never schedules, never runs anything, and
   never states a planned or simulated number itself.
4. **Simulation is separate from hardware.** Runs use labsim's simulated backends behind
   PyLabRobot front ends. Nothing in a run, a scenario, a failure plan or playback reaches a
   real instrument.
5. **Recordings are immutable.** A sealed `.labrec` is written read-only, with a SHA-256
   manifest. Playback, comparison and import only read it. Annotations live beside it.
6. **Experiments are versioned.** Every change makes a new version with a history entry (who:
   user, AI or simulation). Results saved from a run are marked simulated, never measured.
   Scenario runs and runs with injected failures are never saved into an experiment.
7. **Estimates are labelled.** Built-in dimensions and durations are estimates, and they say so
   in the UI. Simulated durations can replace them only by an explicit save.

## 2. Packages and layering

```
                    app (FastAPI + browser UI)          __main__ (labsim CLI)   check
                      │                                    │
   ai ──────────┐     │                                    │
   (proposals)  ▼     ▼                                    ▼
             whatif ── failures                         (all packages, read-only for check)
               │          │
   playback ◄─ recording ◄─┼── engine ── backends, workcell, world, clock, simulation
               │          │      │            (PyLabRobot simulators)
               └──────────┴──► planning ──► workflow ──► ir ──► twin
```

Arrows point at what a package uses. The core is layered: `twin` → `ir` → `workflow` →
`planning` → `engine` → `recording` → `playback`, with `failures` beside `engine` and `whatif`
on top. Three orchestration modules reach upward with deferred imports, and are the only places
allowed to: `ir.service` (validation also checks workflows and stored schedules),
`engine.process` (a run session records itself), and the command-line modules.

| Package | Responsibility | Main types and functions |
|---|---|---|
| `labsim.clock`, `simulation`, `world`, `backends` | Virtual time for asyncio; the simulated instruments behind PyLabRobot front ends (liquid handler, Hamilton STAR firmware, plate reader, heater-shaker); liquids and species in wells | `VirtualClock`, `Simulation`, `World`, `Sim*Backend` |
| `labsim.twin` | Instrument library, lab layouts, 3D geometry, spatial validation, placement, lab builder (a layout from a list of instruments), layout store | `InstrumentDefinition`, `LabLayout`, `validate_layout`, `build_lab`, `TwinStore` |
| `labsim.ir` | The Experiment IR: schema, validation, protocol templates, typed changes, versioned store | `Experiment`, `Operation`, `apply_changes`, `validate_experiment`, `ExperimentStore`, `service` |
| `labsim.workflow` | Dependency graph, ordered checks, instrument occupancy and plate holds, bounds | `build_workflow`, `Workflow` |
| `labsim.planning` | Deterministic list scheduler (objectives, pools), explanations and wait attribution; the dispatcher state machine the engine runs live | `plan`, `Plan`, `compare`, `Dispatcher` |
| `labsim.engine` | Executes the IR in simulated time: workcell, executors per operation type, events, run processes | `execute`, `SimEvent`, `SimState`, `apply`, `RunManager` |
| `labsim.failures` | Failure plans (instrument, operation, delay, shortage, random), recovery policies, checks, deterministic injection decisions | `FailurePlan`, `check_plan`, `Injector` |
| `labsim.recording` | The `.labrec` format: writer, reader (seek, verify), library store, import/export | `RecordingStore`, `RecordingReader`, `RecordingConfig` |
| `labsim.playback` | States at any time or event, event windows, steps, the as-run timeline | `PlaybackSession`, `Timeline` |
| `labsim.whatif` | Scenarios on copies, bottleneck analysis (critical chain), generated improvements and risks, scenario and recording comparison | `Variation`, `derive`, `evaluate`, `compare_scenarios`, `suggest`, `compare_recordings` |
| `labsim.ai` | The experiment assistant: prompts, closed output schema, proposals (create from a template or a step-by-step design, modify, scenario), conversations, planner previews, provenance checks, audit trail | `Assistant`, `AssistantOutput`, `Proposal` |
| `labsim.app` | HTTP API and the browser workspace (Three.js, no build step) | `create_app` |
| `labsim.check` | Read-only integrity and meaning check of a data directory | `check_data_dir` |
| `labsim.__main__` | The `labsim` command | `labsim run`, `check`, ... |

The browser code (`app/static/js`) is presentation: it renders what the API returns. It has two
modes over one set of views:
- **Experiment** (`xpmode.js`): Protocol → Schedule → Run pages.
- **Lab layout**: the editor with side and bottom panels.

Switching modes moves the views' elements between the two layouts; no view is duplicated. One mirror
exists on purpose: live runs fold their events in the browser (`player.js` `applyEvent`, a copy
of `engine.events.apply`). The browser test checks it against the server's fold at many times
and events of a recording.

## 3. Data flow

```
design      lab (twin) ──► experiment (ir) ◄── assistant proposals (ai), accepted by a person
check       validation (ir.service: IR + template + lab + workflow)
plan        workflow ──► plan (planning) ──► stored schedule (a new version)
run         plan + engine + [failure plan] ──► events ──► recording (.labrec) ──► saved results
                                                │
analyse                                         ├──► playback (states, windows, timeline)
                                                ├──► recording comparison
            scenarios (whatif) ──► plans on copies ──► scenario runs (recorded) ──► comparison
```

A run is one child process (`engine.process.RunManager`). The engine patches `asyncio.sleep`
while it runs, so it never shares the server's event loop. The child streams events through a
queue. The parent records each event (flushed) before anyone sees it, folds it into live state,
and seals the recording before it reports the run finished. `labsim run` starts runs the same
way (`app.runs_api.start_experiment_run`), so command-line runs show up in the app.

## 4. Contracts

**Experiment IR** (`ir/models.py`). An experiment holds:
- a protocol: template and parameters with provenance (user, AI recommendation, assumption,
  default)
- instrument roles bound to lab instances
- resources
- operations: a type, typed parameters, a role, dependencies, an estimated duration with its
  source, a group (plate) and constraints
- a stored schedule (with the fingerprint of what it planned) and results

Every change goes through `ir.changes` (typed change objects). The JSON Schema is served at
`/api/schema/experiment`.

**Events** (`engine/events.py`). Every event has `seq`, simulated time `t`, wall time, `type`,
`source` and `data`. Types:
- `run.*`
- `operation.started|completed|failed|skipped`
- `instrument.state|command`
- `labware.moving|moved`
- `measurement`
- `warning`

With failures, these also appear:
- `instrument.failed|recovered`
- `operation.attempt_failed|delayed`
- `resource.shortage|exhausted|replenished`
- `recovery`

`apply` folds events into `SimState`. It is the only definition of state, used live, in
recordings and in playback. New fields must fold the same for old event streams (see section
8).

**Recording format** (`.labrec`, version 1) is a zip archive:
- `manifest.json`: format, version, and SHA-256 and size per file
- `metadata.json` and `config.json`: objective, seed, speed, snapshot policy, and if present
  the scenario and failure plan
- `experiment.json`, `layout.json`, `definitions.json`, `workflow.json`, `plan.json`: everything
  needed to show the run without the stores
- `events.jsonl`
- `snapshots.jsonl`: the state after event `sequence`, by policy (every 250 events, or after
  60 simulated seconds once 50 events have passed)
- `result.json`

Readers refuse newer format versions and accept older ones. Fields added since version 1 are
optional.

**Failure plan** (`failures/models.py`) has these parts:
- `failures`, each one of:
  - `instrument` (instance, at, duration)
  - `operation` (attempts, after)
  - `delay` (start, extra)
  - `shortage` (resource, available)
- `random`: rates per attempt and per operation
- `recovery`: retries and delay, switch instrument, wait for repair, replenish after, and skip
  dependents or abort

It is checked against an experiment and lab (`check_plan`), recorded in the run's config, and
can be carried by a scenario.

**Scenario variation** (`whatif/scenario.py`) can change:
- objective and allocation
- parameters
- added instruments (copies) and removed ones
- role assignments
- duration factors per role and durations per operation
- failures

`derive` applies a variation to copies through the same change layer and placement rules as
manual edits.

**Assistant output** (`ai/schema.py`): a closed schema used as the structured-output format.
- `intent`: create (a template), design (a protocol written step by step), modify,
  propose_scenario, answer or clarify
- `new_experiment`, `design` (the experiment as JSON), `new_lab` (instrument library ids),
  `parameter_updates`, `other_changes`, `scenario`
- `missing_information`, `assumptions`, `suggested_objective`

Open-ended content (parameter values, changes, variations) travels as JSON strings that the app
parses and validates. The model and request shape (Claude Opus 5.5, adaptive thinking, effort,
cached system prompt, refusal fallbacks) are set in `ai/backend.py`.

## 5. Where data lives

One data directory (default `./data`):

```
labs/<lab>.json                      layouts (revisioned)
instrument_definitions/              custom definitions (built-ins are in the package)
experiments/<exp>/v000001.json ...   every version, immutable; history.jsonl
scenarios/<exp>.json                 what-if scenarios (go with their experiment)
runs/<run>/run.json                  run records (events live in the recording)
recordings/<rec>.labrec              sealed, read-only archives; <rec>.annotations.json beside
recordings/<rec>.partial/            a recording being written (sealed on the next start)
assistant/proposals/                 every assistant proposal (audit trail)
```

The stores write whole files atomically (temporary file and rename). A recording in progress
appends and flushes each event, and a recording a crash left unsealed is sealed when the app
next starts. Labs carry revisions and experiment changes carry their base version, so
concurrent edits fail loudly instead of overwriting each other. `labsim check` verifies a
directory without changing it.

## 6. Interfaces

- **HTTP API.** The routers are `server.py` (labs, definitions, library), `experiments_api`,
  `assistant_api`, `runs_api` (including server-sent events), `recordings_api` (library,
  playback, compare) and `whatif_api`. OpenAPI is at `/docs` and `/openapi.json`.
- **Command line:**
  - `labsim app | experiments | run | check | recording | whatif | failures`
  - `python -m labsim ...` is the same command
  - each module also runs alone (`python -m labsim.recording ...`)

## 7. Performance

Measured on the synthetic campaign in `tests/test_performance.py` (one shared incubator, so
plates queue). Run `python tests/test_performance.py` to reproduce.

| Plates (operations) | Plan | Engine run | Record + run | Open recording | Archive |
|---|---|---|---|---|---|
| 24 (72) | 6 ms | 20 ms | 44 ms | 4 ms | 10 kB |
| 96 (288) | 73 ms | 157 ms | 0.3 s | 42 ms | 73 kB |
| 384 (1,152) | 1.3 s | 1.6 s | 4.3 s | 92 ms | 768 kB |

Template experiments (2 to 4 plates) plan in milliseconds, and a scenario comparison of 30
scenarios takes about 0.2 s.

The remaining growth in planning is inherent to explaining waits: each waiting operation's
blocker is recorded at every instant it waits. The dispatcher itself is linear in practice:
- readiness is tracked incrementally
- an operation found blocked is not re-checked until time moves, because starting an
  operation never frees an instrument

## 8. Compatibility

- **What changes are allowed:** new fields are optional, with defaults that fold old data the
  same way. State fields derived from events change only on events that carry them (example:
  an operation's attempt number comes from retry events, so clean runs, old or new, fold the
  same).
- **How it is checked:** `tests/fixtures/compat/` holds data directories written by earlier
  versions themselves: Milestone 8 (commit 8a69b1e) and Milestone 10 (f932919). See
  `make_fixture.py` there. `tests/test_compat.py` opens them with this version and requires:
  - every version, run, recording and scenario opens
  - recordings verify
  - playback seeks equal replays
  - the archives stay byte-identical
  - re-running the experiment reproduces the old run event for event
- **Format changes:** a change that cannot stay compatible bumps `FORMAT_VERSION` and adds a
  fixture.

## 9. Tests

| Kind | Where | What |
|---|---|---|
| Unit and property | `tests/test_*.py` per package | models, validation, planning rules, engine semantics, recording integrity, playback determinism, what-if, failures, assistant (scripted backends, no API calls) |
| Golden | engine and planner tests | the engine reproduces `examples/simple_experiment.py`; reference runs and plans are unchanged by optimizations |
| Compatibility | `tests/test_compat.py` | data written by Milestones 8 and 10 |
| Integration | `tests/test_integration.py` | one journey through every module over HTTP and the CLI; `labsim check` on damaged data |
| Performance guards | `tests/test_performance.py` | snapshot counts, lazy opening, generous time limits |
| Browser | `tests/ui/smoke.mjs` | headless Chrome through the whole workspace, with screenshots |

CI runs the Python tests and the browser test (`.github/workflows/tests.yml`).

## 10. Extension points

- **An instrument model:** add an `InstrumentDefinition` (built-in in `twin/library.py`, or
  custom through the API). For physics, implement a labsim backend for the PyLabRobot front end
  and name it in the definition's binding. Without one, the instrument is virtual (time only).
- **An operation type:**
  1. parameters in `ir/models.py`
  2. its occupancy in `ir/operation_types.py`
  3. an executor in `engine/executors.py` (falls back to virtual)
  4. its catalog entry, served at `/api/operation-types` (the UI edits parameters as JSON
     checked by the server)
- **A protocol template:** a module in `ir/templates/` (see `absorbance.py`). Parameters declare units, limits and which values
  must come from the user.
- **A scheduling objective:** a priority key in `planning/planner.py` (`_Planner.key`) and an
  entry in `OBJECTIVES`. The engine uses it live automatically.
- **A failure kind:** a model in `failures/models.py`, its decision in `failures/injector.py`, and
  its effect at the matching point of `engine/runner.py`. Emit events for it, and fold them in
  `engine/events.py` and `player.js`.
- **A hardware adapter:** keep it out of `labsim.engine`. A hardware run must be an explicit,
  separate entry point that never reuses simulation runs, scenarios or failure plans (section 1,
  invariant 4).
