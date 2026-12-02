# Development notes

Where the platform stands, why it is built the way it is, and what comes next. Update this file
at the end of every milestone.

## 1. Starting point (assessment before Milestone 1)

**What existed.** `labsim`, a Python library with no UI, server or database:

| Piece | What it does | Reuse in the platform |
|---|---|---|
| `clock.VirtualClock` | Patches `asyncio.sleep` so simulated time advances instantly and deterministically | Core of the simulation engine's clock and time acceleration (M6) |
| `simulation.Simulation`, `world.World` | Seeded simulation context; tracks species in every container/tip | Simulation engine state (M6); results model (M2) |
| `backends/` | Simulated PyLabRobot backends: STAR (real firmware strings + physics), plate reader, heater-shaker | The simulation side of the PyLabRobot adapter (M6, hardware adapter later) |
| `protocol.ProtocolRecorder` | Subscribes to PyLabRobot's event bus and firmware log; renders protocols | Prototype of event capture for the recording engine (M8) |
| `scheduler.Scheduler` | Run-time dispatcher: all-or-nothing instrument grants, holds, priorities, Gantt, utilization | Its resource semantics carry into the deterministic planner (M4) |
| `examples/` | Two complete experiments (one scheduled, parameterized with `ExperimentConfig`) | First protocols to import into the Experiment IR (M2) |
| `tests/` | 38 tests | Kept green throughout |

**What was missing:** everything platform-shaped. That means a web app, a spatial digital twin, persistence, a
declarative Experiment IR, a workflow graph, a planning scheduler, a controllable (pause/step)
simulation engine, recording/playback, and an AI layer.

**Constraints.** Python 3.10. PyLabRobot is pinned at `1.0.0b1`, so its front ends live under
`pylabrobot.legacy.*`. The current simulator runs a protocol as Python code, not as data, so the
IR has to become the thing that drives it.

## 2. Target architecture

```
                        ┌──────────────────────── labsim.app (FastAPI + browser UI) ─────────────────────┐
                        │ workspace (3D) · library · properties · workflow/Gantt · timeline · assistant │
                        └───────────────▲──────────────────────────────▲────────────────────────────────┘
                                        │ REST/JSON (+ events stream, M6)│
 labsim.ai (M5) ── proposals ──► validated state layer ◄── manual edits │
   (never executes; output          │                                   │
    must pass schemas)              ▼                                   │
                   labsim.twin (M1)        labsim.ir (M2)               │
                   lab layout, library ◄── Experiment IR: operations,   │
                   spatial validation      resources, requirements      │
                                │                 │                     │
                                │                 ▼                     │
                                │         labsim.workflow (M3) ── DAG, checks
                                │                 │
                                └──────► labsim.planning (M4) ── deterministic schedule
                                                  │
                                                  ▼
                                   labsim.engine (M6) ── sim clock, states, events ──► labsim.recording (M8)
                                                  │                                     .labrec, snapshots
                                                  │                                          │
                                                  │                                labsim.playback (M9)
                                                  │                                seek, windows, timeline
                                                  │                                          │
                 labsim.whatif (M10): scenarios on copies ── plan ── simulate ── compare ◄───┘
                 (bottlenecks, generated scenarios, recording comparison)
                                  ┌───────────────┴───────────────┐
                         simulation adapters               hardware adapter (explicit opt-in)
                         (labsim.backends, virtual)        (PyLabRobot real backends)
```

Rules that every milestone keeps:
- **One source of truth per concern.** The layout lives in `LabLayout` and the experiment in the IR
  (`labsim.ir.Experiment`). Geometry and validation run only in Python. The browser renders, edits and asks the API.
- **AI proposes, code decides.** AI output is parsed into the same pydantic models and goes through
  the same validators as manual edits.
- **Simulation is the default.** Hardware execution is a separate adapter that has to be chosen
  explicitly. Playback never talks to an adapter.
- **Determinism.** Placement, validation, scheduling and simulation must give the same output for
  the same input. Recordings are immutable once finished.

## 3. Milestone status

| # | Milestone | Status |
|---|---|---|
| 0 | Assessment | Done (section 1) |
| 1 | Digital twin and interactive workspace | **Done** |
| 2 | Experiment IR | **Done** |
| 3 | Workflow engine | **Done** |
| 4 | Scheduling engine | **Done** |
| 5 | AI experiment assistant | **Done** |
| 6 | Simulation engine | **Done** |
| 7 | Visual simulation integration | **Done** |
| 8 | Recording engine | **Done** |
| 9 | Playback engine | **Done** |
| 10 | What-if analysis and optimization | **Done** |
| 11 | Failure simulation | Next |
| 12 | Integration and refinement | Not started |

### Milestone 1: what was built

- **`labsim.twin`** (pure Python, no web dependencies):
  - `models.py`: `InstrumentDefinition`, `InstrumentInstance`, `Pose`, `Dimensions`, `Port`,
    `PlrBinding`, `Workspace`, `LabLayout`. Also the shared vocabulary (`Category`,
    `OperationType`, `InstrumentState`, `DataSource`). Schema versions and an `upgrade_layout`
    hook handle stored data.
  - `geometry.py`: oriented boxes, separating-axis collision, polygon distance, support
    ("rests on") detection, workspace bounds and measurements.
  - `validation.py`: `validate_layout` returns errors (`collision`, `out_of_bounds`,
    `unknown_definition`) and warnings (`clearance`, `unsupported`), plus a `supports` map of what
    stands on what. It also has `find_free_pose` (deterministic, grid-based placement) and
    `measure_instances`.
  - `library.py`: 22 built-in definitions across all categories, including benches. They carry
    PyLabRobot bindings where PyLabRobot has a front end, and all values are marked `estimate`.
  - `store.py`: JSON file store with atomic writes and revision checks (a stale save gets 409).
  - `templates.py`: an empty lab; the absorbance workcell from `examples/simple_experiment.py`;
    and a robot-arm cell (liquid handler, two incubators, centrifuge, reader).
- **`labsim.app`**:
  - `server.py`: FastAPI. Endpoints for definitions (CRUD for custom ones), labs (CRUD, export
    and import with custom definitions bundled), layout services (`validate`, `measure`, `place`)
    and JSON schemas.
  - `static/`: Three.js r187, copied into the repo, as plain ES modules with no build step.
    - The workspace has a grid, a room outline and axes.
    - Camera: orbit, pan and zoom. "3D" is a perspective view; "Top" is an orthographic plan view.
    - The library lets you search, drag an instrument onto the floor or a bench top, or click to
      place it in free space.
    - Move/rotate gizmo with grid and 15° snapping. What stands on an instrument moves with it.
    - Properties panel: pose, dimension override, colour, state, availability, and the
      definition's details.
    - Shift-click two instruments to measure clearance between them.
    - Live validation: offending instruments are outlined red or orange, and the issues panel
      selects them when clicked.
    - Undo/redo, save (Ctrl+S, with conflict detection), new lab from template, import, export,
      and custom definitions.

### Design decisions

1. **FastAPI + pydantic v2** for the backend. Pydantic models are the schema layer for the twin
   now and for the IR and AI output later; `model_json_schema()` gives LLM structured-output
   schemas for free.
2. **Three.js as plain ES modules, copied into the repo, with no bundler** (the project is
   Python-first). React Three Fiber would need a Node build toolchain; reconsider if the UI grows
   large.
3. **Z-up, millimetres, pose = footprint centre + bottom + yaw.** Matches PyLabRobot's Z-up, and
   the camera uses `up = +Z`, so there is no axis swapping. PyLabRobot positions resources by
   their front-left-bottom corner; adapters convert.
4. **Geometry only on the server.** The browser asks the API to validate after every edit (about
   1 ms locally). It adds a round trip but means one implementation that AI and tests also use.
5. **Definitions vs instances.** Instances may override dimensions and colour. Definitions carry
   capabilities, operations, capacity, time estimates, ports and a PyLabRobot binding, which the IR
   and scheduler will match against.
6. **Saving a layout with spatial errors is allowed.** Layouts are often mid-edit. Errors are
   returned with the save. A later "apply" step (an AI proposal, starting a simulation) will
   require `ok`.
7. **File store behind an interface** (`TwinStore`). JSON files suit one user and are easy to diff.
   A SQLite store with the same methods would be the step for multi-user use.
8. **Benches are instruments in a `furniture` category.** Anything whose bottom sits on a top
   surface is "supported": it doesn't count as a collision, and it moves with its support.

### Milestone 2: what was built

- **`labsim.ir.models`**: the versioned Experiment IR (`schema_version` 1).
  - Metadata, `Protocol` (parameters with provenance, procedure, assumptions, scientific
    validation status), `InstrumentRole`, `Resource`, `Operation`, `Schedule` and `Results`.
  - Operation parameters are typed per operation type (`PARAMETER_MODELS`: transfer, incubate,
    detect, move_labware, ...). An incubation without a duration is a schema error, not a
    runtime surprise.
  - Provenance (`Source`) is attached to protocol parameters, per-operation parameters, durations,
    role assignments, operations and resources. The values are user / AI recommendation /
    assumption / estimate / default / template / imported / validated.
- **`labsim.ir.labware`**: a labware catalog keyed by PyLabRobot factory names (a test checks
  them against PyLabRobot) and well addressing (`A1:H1`, comma lists).
- **`labsim.ir.validation`**: a report of errors, warnings and info items.
  - Integrity: references, cycles, wells that exist on the labware, resource kinds.
  - Resource ledger: enough liquid in every source well, no overflow, tip count, reuse and
    capacity.
  - Completeness: missing required parameters, assumptions and AI recommendations to confirm,
    missing durations.
  - Lab binding: every role assigned to an available instance with the needed capabilities, the
    operation types supported, and parameters inside the instance's `limits`.
    `rank_candidates` chooses deterministically, preferring the most specific instrument.
- **`labsim.ir.templates`**: parameterized protocol generators.
  - `absorbance_standard_curve` is `examples/simple_experiment.py` as IR, with a two-way bridge to
    `ExperimentConfig`.
  - `fluorescence_incubation_assay` is the example from the specification. Its
    excitation/emission wavelengths are required and never assumed; CO2 5% is flagged as an
    assumption.
- **`labsim.ir.changes`**, the state layer. There are 11 typed changes: `set_parameters`
  (regenerates template operations), `set_lab`, `assign_instrument`, `auto_assign` (explains each
  choice), `add/update/remove_operation` (removing an operation bridges its dependencies),
  `add/update/remove_resource` and `set_metadata`.
  - A change set that breaks the schema or integrity is refused.
  - Hand-editing operations detaches the protocol from its template.
  - `diff` and `summarize` produce the preview and the history line.
- **`labsim.ir.store`**: append-only versions (`v000001.json` written with exclusive create,
  never overwritten) plus `history.jsonl`. Stale commits get a conflict. A revert is a new
  version.
- **`labsim.ir.service`**: validation together with the template's rules and the bound lab,
  plus propose/commit/revert. Provenance is stamped from whoever sends a change: anything
  arriving with `source=ai_recommendation` is recorded as such, and only a person can mark a
  protocol validated.
- **Twin**: `InstrumentDefinition.limits` (operating ranges per parameter), filled for the
  built-in instruments. The field is optional, so existing layouts and definitions load
  unchanged.
- **API** (`labsim/app/experiments_api.py`):
  - `/api/protocol-templates`, `/api/labware-types` and `/api/schema/experiment`.
  - `/api/experiments`: list, create, import, export and delete.
  - `.../changes` (with `preview`), `.../revert`, `.../history`, and `?version=` reads.
  - There is no endpoint that overwrites an experiment wholesale.
  - On first start, one example experiment per template is created, bound to the matching
    template lab.
- **UI**: an Experiment tab (right) and an Operations tab (bottom).
  - The Experiment tab has the experiment selector, new/import/export/delete, and the lab
    binding (offering to switch to the open lab).
  - Parameters show a source badge and missing required values are highlighted. Edits go
    through a "Review changes" diff dialog and are applied as a new version.
  - Roles: candidate instruments, required capabilities and auto-assign. Hovering a role
    highlights its instrument in 3D.
  - Also resources, procedure, assumptions, validation and history (revert, undo last change).
  - The operations table shows group, type, role → instrument, estimated duration, dependencies
    and issue markers. Selecting a row opens the operation's details and highlights its
    instrument in 3D.
- **Existing experiment integrated**:
  - `python examples/simple_experiment.py --export-ir x.json` writes the IR.
  - `--experiment x.json` runs an IR file on the existing simulator.
  - Tests check that the IR's operations match the scheduler's tasks one-to-one, and that a run
    from IR is identical to the direct run.

### Milestone 2 design decisions

9. **Units in field names** (`volume_ul`, `duration_s`) rather than `{value, unit}` pairs. This
   avoids unit-conversion bugs and matches `ExperimentConfig`. Templates declare display units.
10. **Instruments are referenced by role, not by instance.** An experiment says "a reader with
    fluorescence"; binding to a lab is a separate, explainable step, so the same IR runs in
    another lab or a what-if layout (M10).
11. **Typed parameters, validated in the `Operation` model.** AI output and hand edits hit the
    same schema. `custom` is the only open-ended operation type.
12. **Validation reports; it does not block.** Only integrity errors refuse a change.
    Incomplete experiments are normal while designing, so "ready" is a property of the report.
13. **Templates regenerate; hand edits detach.** This keeps parameter-level editing (and the
    `ExperimentConfig` bridge) honest. The detached state is visible in the UI and the bridge
    refuses to run it as the template.
14. **Immutable versions.** Recordings (M8) will cite `(experiment id, version)`, and nothing can
    change what that pair means.
15. **Order-independent ledger now, ordered simulation later.** Per-well totals catch shortages
    and overflows without a schedule. Labware location tracking and ordering conflicts belong
    to the workflow engine (M3).

### Milestone 3: what was built

- **`labsim.workflow.engine`**: `build_workflow(experiment, layout, definitions) -> Workflow`.
  - **Graph:** a deterministic topological order (Kahn's algorithm, ties broken by position),
    levels (what could run in parallel), earliest and latest start with unlimited instruments,
    slack, the critical path, and `ready_operations(done, running)` for the simulation engine.
  - **Bounds:** the dependency bound (critical path), the resource bound (the busiest
    instrument's total work, per assigned instance, so a liquid handler that is also the plate
    mover is counted once) and `makespan_lower_bound_s`. For `simple_experiment` this finds the
    heater-shaker bottleneck: bound 21.6 min against the 22.3 min the scheduler achieves.
  - **Races:** two operations with no dependency between them that touch the same labware where
    order matters. That is a move against anything, or filling wells another operation reads.
    Reads of the same well and additive fills don't conflict. Races are reported grouped per
    operation.
  - **Sequence:** labware location simulated along the order. It checks that every operation
    finds its labware on its instrument (`labware_not_there`, naming the move that took it
    away), that no liquid is drawn before it was put in (`volume_order`, beyond the IR's total
    ledger), and flags pointless moves and labware left on an instrument at the end.
  - **Capacity:** plates the dependencies *force* onto the same instrument at once, beyond its
    `capacity.plates`. Plates that merely could overlap are the scheduler's problem, not an
    error.
  - **Occupancy:** for every operation, the roles it `uses` and the roles it `acquires` or
    `releases` by moving labware. A plate's home (e.g. its deck position) is storage, not a
    hold. Tests check this reproduces the uses/acquire/release that `examples/simple_experiment.py`
    hand-wrote for `labsim.scheduler`.
  - **Requirements:** tips per rack, microlitres drawn per reagent, labware, and per-instrument
    busy time.
  - Workflow issues are part of experiment validation (`service.validate`), so the API, the
    panel and the operations table show one report.
- **`labsim.ir.operation_types`**: description, required capabilities, JSON schema and a valid
  example for each operation type (`GET /api/operation-types`). Tests check every example
  against its schema.
- **API**: `GET /api/experiments/{id}/workflow?version=`.
- **UI**:
  - A **Workflow** tab with an SVG graph: lanes per group (plate or job), columns per level,
    instrument-coloured nodes. The critical path is highlighted, errors and warnings are marked
    on nodes, and lane labels stay visible while scrolling. A summary line shows the bounds and
    the busiest instrument.
  - The operation details gain timing, slack, occupancy and dependents.
  - An **operation editor** covers description, instrument, group, duration, dependencies,
    constraints and parameters (JSON). Edits are previewed as a diff, and refusals such as a
    cycle are shown inline.
  - **Add operation** offers type, role and dependencies, and pre-fills parameters with the
    type's example.
  - The bottom panel can be resized by dragging (the size is remembered).

### Milestone 3 design decisions

16. **Races are errors; schedules are not the workflow's business.** If the dependencies leave
    the order of two conflicting operations open, the experiment is ambiguous and must be fixed.
    In exchange, one simulated order represents them all, which keeps the ordered checks simple
    and exact.
17. **Capacity errors only when forced.** Two plates that *could* overlap on a one-plate
    instrument are normal (the scheduler serializes them). It is an error only when the
    dependencies leave no way to avoid the overlap.
18. **Home is storage.** Labware sitting at its starting location doesn't hold that instrument,
    matching how the deck is used today. Holds are still recorded (with `from_operation=None`),
    so a plate that starts inside a one-plate instrument still counts against its capacity.
19. **Operation edits use the same change layer.** The workflow editor only produces
    `update_operation` / `add_operation` / `remove_operation` changes. Integrity refusals
    (cycles, unknown references) and the diff preview come from the server, as for parameters.

### Milestone 4: what was built

- **`labsim.planning.planner`**: `plan(experiment, layout, definitions, objective, allocation) -> Plan`.
  A deterministic list scheduler that simulates time over the workflow's order, durations and
  occupancy.
  - **Use:** an instrument runs one operation at a time. Roles that share an instrument (the
    liquid handler as plate mover) share its time. Passive operations (incubate, store, wait) in
    an instrument with several plate places run side by side.
  - **Holds:** a plate occupies one of an instrument's plate places from the start of the move
    in to the end of the move out. A full instrument accepts no more plates.
  - **Constraints:** `earliest_start_s` is honoured. A missed `max_start_delay_s` is reported as
    `constraint_violated`.
  - **Allocation:** `assigned` (the IR's role assignments) or `pool`. With a pool, each plate
    picks the least-busy capable instrument for a role and keeps it, e.g. a second
    heater-shaker. Unassigned roles plan on virtual instruments.
  - **Objectives (priority rules):**
    - `makespan`: least slack first.
    - `fifo`: what is already waiting goes first, then plate order; this is exactly what
      `labsim.scheduler` does live.
    - `waiting`: finish started plates first.
    - `balance`: pool allocation, least-busy instrument.
    - Maximizing utilization equals minimizing makespan for fixed work, and the number of
      transfers is fixed by the workflow, so both are reported as metrics rather than offered as
      objectives.
  - **Explanations:** every operation says when it became ready and what held it up, attributed
    to the blocker that lasted longest, with durations. For example, "waited 13:16 for
    Heater-shaker busy with preheat; full (holding assay1)".
  - **Deadlock detection:** plates holding instruments each other needs are reported with the
    blocking holds.
  - **Metrics:** makespan, the lower bound (from the workflow) and the gap to it, total waiting
    and waiting per plate, utilization per instrument, the bottleneck, and transfers.
  - `compare()` plans every objective and recommends one (complete first, then fastest, then
    least waiting), with a reason.
- **Cross-check with the live scheduler:** with the durations measured in a real run of
  `examples/simple_experiment.py` (now exposed through `main(..., run_log={})`), the `fifo`
  plan reproduces the live dispatcher's start times exactly for 1–4 plates (a test).
- **`labsim.planning.verify`**: an independent check of a stored schedule. It flags a stale
  fingerprint, missing or duplicate operations, wrong durations, dependency or earliest-start
  violations, and an instrument doing two exclusive things at once. It is part of experiment
  validation.
- **IR:**
  - `ScheduleEntry` gains `ready_s`, `waited_s` and `explanation`. `Schedule` gains
    `allocation`, `metrics` and `fingerprint` (all optional, so schema version 1 still loads).
  - `schedule_fingerprint()` hashes operations, durations, dependencies, assignments and the lab.
  - A `set_schedule` change sets status `scheduled`. The assistant may not store schedules: times
    come from the planner.
- **Workflow:** passive work in a multi-plate instrument counts 1/capacity toward the resource
  bound. Two 24 h incubations in a 42-plate incubator are not 48 h of work; this was found in
  the Gantt check, where the bound exceeded the plan.
- **API:**
  - `GET /api/planning/objectives`.
  - `POST /api/experiments/{id}/plans` (compare; stores nothing).
  - `POST /api/experiments/{id}/schedule` (the server plans with the chosen objective and stores
    the result as a new version; the client never supplies times).
- **UI**: a **Schedule** tab.
  - A comparison table of the four objectives: total time, gap to the lower bound, waiting and
    busiest instrument, with the recommendation and its reason.
  - A Gantt chart of the selected plan. Instrument lanes show busy bars, parallel work stacked
    and plate holds shaded. One lane per plate shows its waiting periods in red. The lower bound
    and the end are marked, with zoom.
  - Store or clear the schedule; a stored schedule is shown as out of date once the experiment
    changes.
  - The operation details show the planned start and end and why.

### Milestone 4 design decisions

20. **A list scheduler that simulates time, not an optimizer.** It is deterministic, fast,
    explainable and provably consistent with the live dispatcher. Better plans come from
    priority rules and comparisons. An exact solver (CP-SAT/MILP) can be added behind
    `plan()` later and checked with `verify_schedule`.
21. **Instrument semantics in one place.** Use, holds, capacity and passive sharing are defined
    in the planner and mirrored by `verify_schedule`. The workflow only says which roles an
    operation touches.
22. **The server decides times.** Storing a schedule means asking the server to plan.
    A client-supplied schedule (import, API) is verified, never trusted. Times are never accepted
    from the assistant.
23. **Stale, not deleted.** Changing the experiment keeps the stored schedule (for the history)
    but marks it stale by fingerprint. Recordings (M8) will cite the fingerprint too.

### Milestone 5: what was built

- **`labsim.ai`**: the experiment assistant. Natural language goes in, and a *proposal* comes out
  that is validated against the IR and applied only when a person accepts it.
  - **Design:** one Claude call per message with structured output, not an agent loop. The app
    already performs every action deterministically (change layer, workflow, planner), so the
    model only has to propose, and code decides everything else.
  - `schema.AssistantOutput` is a closed schema: intent, reply, new experiment (template plus
    values), parameter updates, other changes, missing information, assumptions and a suggested
    objective. Values and IR changes travel as JSON strings, because structured outputs need
    closed objects; the app parses and validates them.
  - `context`: a stable, cacheable system prompt holds the rules, templates (with required
    parameters), the change reference, operation types and objectives. A per-request user
    message carries the labs and capabilities, the experiment, its validation, the workflow
    bounds, the planner's results and recent conversation.
  - `backend.ClaudeBackend` uses `claude-opus-5-5` via `client.beta.messages.parse`, with
    adaptive thinking (always on for this model) and effort `medium` set explicitly
    (`LABSIM_AI_MODEL` and `LABSIM_AI_EFFORT` override them). The system prompt is cached. It
    uses **server-side refusal fallbacks** (`fallbacks: "default"`), and handles refusals,
    truncation and API errors as typed messages.
  - `assistant.Assistant` interprets the output.
    - **Create:** it picks the template, instantiates it, auto-assigns instruments in the lab
      and validates. Nothing is stored yet.
    - **Modify:** parameter updates become `set_parameters`, other changes are parsed and stamped
      as AI, and the result is previewed with `service.propose`.
    - **Answer:** no changes.
    - An unusable proposal (bad JSON, unknown template or parameter, integrity refusal, a
      schedule or "validated" from the AI) is retried once with the app's error. Then it fails
      without touching anything.
  - **Provenance by evidence:** a value counts as the user's only if the model quotes the user's
    words and the quote really is in the message (case-, whitespace- and µ/°-normalized).
    Anything else is recorded as `ai_recommendation`, as are its operations and resources.
    Template defaults keep their own provenance (e.g. CO2 5% stays `assumption`). Required
    scientific values are never filled in: the system prompt forbids it and validation reports
    them.
  - **Audit trail:** every proposal (prompt, output, changes, diff, validation, errors, usage,
    outcome) is stored in `data/assistant/proposals/`. Accepting applies it at the version it was
    made against: a stale proposal is a 409, so the user asks again. The history records it as
    `ai_recommendation`.
- **API**: `GET /api/assistant/status`, `POST /api/assistant/proposals`, `GET .../proposals[?experiment_id]`,
  and `POST .../proposals/{id}/apply` and `/reject`. Without credentials the assistant is off
  (status says why, and proposing returns 503); everything else works.
- **UI**: an **Assistant** tab (right). It switches between the open experiment and a new
  experiment, and shows a conversation of cards with:
  - the reply and "I need from you" questions
  - each value marked either "you said ‘…’" or "AI recommendation"
  - the changes, assumptions and validation after the change
  - Review diff / Create / Reject
  - a link that opens a suggested scheduling objective in the Schedule tab.

### Milestone 5 design decisions

24. **A workflow, not an agent.** The model gets everything it needs in one request and returns
    one proposal. Validation, retries and application are ordinary code. This keeps the AI out of
    execution and makes every step testable with a scripted backend. An agent loop (or Managed
    Agents) would only pay off if the assistant had to explore on its own, e.g. read
    literature or protocols.
25. **Evidence, not claims, for provenance.** The model can't mark a value as user-provided
    without a quote the code can find in the user's message.
26. **Same gate as humans.** AI proposals go through `stamp_source`, the change layer, the
    workflow engine and the planner's verification, exactly like edits from the UI, plus two
    AI-only refusals (schedules and "validated").
27. **Tests never call the API.** `Backend` is a one-method protocol. Python tests and the
    browser test (`tests/ui/fake_ai_server.py`) use scripted backends, and a fake client checks
    the exact request `ClaudeBackend` sends.

### Milestone 6: what was built

- **`labsim.engine.runner.execute`** runs an experiment *generically from its IR* in simulated
  time.
  - The planner's state machine (now exported as `labsim.planning.Dispatcher`, with live
    `begin`/`complete`) is the controller. Whenever a step ends, it starts every ready step whose
    instruments are free, in the objective's priority order.
  - Durations are not estimates: each step really runs in the simulated workcell.
  - An operation failure is contained: its dependents are skipped, everything else continues,
    and a liquid handler that failed mid-transfer drops its tips first.
- **`labsim.engine.workcell`** builds the workcell from the IR and the lab layout.
  - PyLabRobot front ends run on labsim simulators where the definition's binding names one
    (liquid handler with STAR firmware, heater-shaker, plate reader). Other instruments are
    virtual: they spend the step's estimated time.
  - A PyLabRobot deck is built from the IR's labware: tip carriers and plate carriers packed from
    track 1. Machines are placed beside the carriers when they fit, so the gripper can reach
    them.
  - The World is filled with reagents and their optical properties.
- **`labsim.engine.executors`** covers each operation type.
  - **Transfers:** tips, per-step tip changes, and channels spread inside one reservoir well.
  - **Incubate / heat / shake:** on the heater-shaker model. Temperature waits are bounded in
    *simulated* time, because PyLabRobot's own timeout is wall-clock.
  - **Reads:** absorbance, fluorescence and luminescence through the reader model.
  - **Moves:** with the liquid handler's gripper when both ends are on its deck (opening and
    closing the reader drawer), otherwise virtual (robot arm), always updating PyLabRobot's
    resource tree and labware location.
- **Events** (`labsim.engine.events`): run started, paused, resumed, speed, completed, stopped
  and failed; operation started, completed, failed and skipped; instrument state; every STAR
  firmware command; labware moved; measurement; warning. `apply` / `replay(until_t)` rebuild
  the state at any time. They are the basis for recording and playback (M8/M9).
- **Runs in child processes** (`labsim.engine.process`):
  - The virtual clock patches `asyncio.sleep` process-wide, so every run gets its own process.
  - A `Pacer` on the clock's new pacer hook gives wall-clock speeds (1×–1000×, or as fast as
    possible) and pause, resume, single step and stop, controlled over a pipe.
  - `RunManager` streams events into `data/runs/<id>/events.jsonl` and `run.json` (atomic),
    folds them into live state, reloads finished runs on restart, and stops processes on server
    shutdown.
- **IR:** a `simulated` source and a `set_results` change (status `simulated`; outputs say
  `simulated`, never real; the assistant can't record results). Validation notes "stored results
  are simulated".
- **API:** `POST /api/experiments/{id}/runs`, `GET /api/runs[?experiment_id]`, `GET /api/runs/{id}`,
  `GET /api/runs/{id}/events?after&wait`, `GET /api/runs/{id}/stream` (server-sent events),
  `POST /api/runs/{id}/control`, and `POST /api/runs/{id}/save` (optionally replacing estimates
  with simulated durations).
- **UI:** a **Simulation** tab.
  - Objective and speed, Start / Pause / Resume / Step / Stop.
  - A simulated clock and progress, live instruments (state, current step, command count) and
    labware locations, and an event log (firmware commands optional).
  - Results with read summaries, and "Save results to experiment".
  - Past runs, replayable for viewing.
  - Busy instruments light up in the 3D view.
- **Cross-check (test):** for 1–4 plates, running the absorbance template through the engine
  gives exactly the timeline (e.g. 1336.0 s) and the simulated absorbances of
  `examples/simple_experiment.py`, which drives PyLabRobot by hand. The 24 h fluorescence assay
  runs in under a second of wall time.

### Milestone 6 design decisions

28. **The planner's rules are the dispatcher's rules.** Plans and runs share one state machine
    (use, holds, capacity, priorities). A plan is what the run would do with estimated
    durations, and the difference between them is exactly the estimation error.
29. **One process per run.** It isolates virtual time from the server, makes stop absolute, and
    a crash only loses that run. Events cross the boundary as JSON.
30. **Events are the record.** The UI, the run files and later recordings are all folds over
    the same event stream. No component keeps a private truth.
31. **Virtual where there is no model, and say so.** Instruments without a simulator take their
    estimated time, moves without a gripper model are marked `virtual`, and reads without
    optical properties come with a warning. Simulated results are always labelled simulated.

### Milestone 7: what was built

- **Data-driven motion.** Move steps now report their start (`labware.moving`) as well as their
  end (`labware.moved`), and the reducer tracks labware in motion. Where a plate is at any
  simulated time follows from the events alone; nothing in the UI animates on its own.
- **`static/js/player.js` — `SimPlayer`**: a run's events plus a clock over them.
  - State at the view time comes from the same reducer as `labsim/engine/events.py`
    (incremental going forward, rebuilt going back).
  - Moving plates get a progress value: from their start and end events, or from the step's
    estimate while a live move hasn't ended.
  - Three clock modes:
    - **live**: extrapolated between events at the run's speed, holding (never jumping back)
      when paused
    - **review**: scrub to any time
    - **playback**: 1×–3600×
  - Non-finite times are ignored.
- **3D workspace** (`viewport.setSimFrame`):
  - Labware appears as boxes (plates, reservoirs and tip racks at their real footprints) in a
    grid on the instrument it is on. Plates are coloured by plate or job and labelled.
  - During a move a plate travels between the two instruments on an arc.
  - Busy instruments pulse, and their labels show the current step.
  - The scene is kept when the lab is rebuilt, and cleared when there is no run or the run
    belongs to another lab (the HUD offers to open it).
- **HUD** in the viewport: run status, mode (live / review / playback), simulated clock,
  progress, time left by plan (and in wall time at the run's speed), and active steps.
- **Simulation tab** (rebuilt on the player):
  - A timeline slider with play/pause and playback speed, and a "Live" button to rejoin a
    running run.
  - An as-run Gantt (instrument lanes and plate holds from the events) with a cursor at the
    time shown and the planned end marked.
  - The event log is filtered to the time shown; clicking an event jumps there and focuses its
    instrument.
- **Linked views:**
  - The operations table gains a Run column, and workflow nodes show running (pulsing), done,
    failed and skipped at the time shown.
  - Clicking an as-run bar selects the step and zooms the 3D camera onto its instrument.
- `renderGantt` was extracted from the Schedule view, so plans and runs share one Gantt
  renderer.

### Milestone 7 design decisions

32. **The player is the only clock.** Every view (3D, HUD, tables, graph, Gantt) reads the
    player's state at one time. Live, review and playback are the same code with a different
    clock, so M9's playback engine extends this rather than replacing it.
33. **Extrapolate, never invent.** Between events the live clock advances at the run's speed
    (the engine paces simulated time continuously). It never runs backwards, and a move whose
    end hasn't arrived stops at 95% until it does.
34. **Abstract motion until there is a motion model.** Plates move between instrument tops
    along an arc. Real paths (gripper and robot-arm kinematics, ports, collision-free
    trajectories) can replace `_slot` and the arc without touching the event model.

### Milestone 8: what was built

- **`labsim.recording`**, the `.labrec` format (version 1), a zip archive with deflate:
  - `manifest.json`: format, version, recording id, and the SHA-256 and size of every file.
  - `metadata.json` and `config.json`: what ran (experiment, version, lab, objective,
    allocation, seed, speed), status, duration, counts, snapshot policy, labsim version.
  - Context: `experiment.json` (the IR version that ran), `layout.json`, `definitions.json` (only
    those the layout uses), `workflow.json`, `plan.json` (predicted times) and `result.json`.
  - `events.jsonl`: every event, in the specification's schema (event_id, session_id,
    experiment_id, sequence, simulation_time_ms, wall_time, event_type, source_id, payload).
  - `snapshots.jsonl`: the full reducer state right after the run starts, every 60 simulated
    seconds or 250 events (configurable), and at the end.
  - Annotations (name, description) live beside the archive (`.annotations.json`), and are
    added as an un-manifested entry on export, so renaming never changes a recording.
- **Writer:** recording happens while the session runs. A partial directory holds the context
  (written atomically at start) and append-only, flushed `events.jsonl` and `snapshots.jsonl`.
  Snapshots are folds of the *recorded* events, so replaying the file reproduces them exactly.
  At the end, the result and metadata are written and the store seals the recording.
- **Sealing:** written once through a hard link from a staged file (or exclusive create where
  links aren't available), so an existing recording is never replaced. The archive is
  read-only. Sealing twice is refused.
- **Crash recovery:** on start-up, partial recordings no session is writing are sealed with
  status `interrupted`. A half-written last line is dropped, and the snapshots are trimmed to
  the events that exist.
- **Reader:** reads sealed archives or partial directories.
  - `state_at(t)` seeks via the nearest snapshot plus the following events. A test checks it
    equals a full replay at many times.
  - `verify()` checks the manifest checksums and listing, sequence continuity, a single
    session, metadata counts, and replays every snapshot.
  - Newer format versions are refused with a clear message.
- **Library:** list and search, summary, rename and describe, delete, export (sealed only),
  and import. Import verifies first; the same recording is kept once, and a different
  recording with the same id is refused.
- **Runs are recordings:** `RunManager` records every session (`RunInfo.recording_id`).
  - Events are written to the recording before anyone sees them, and a run counts as finished
    only once its recording is sealed. Status, save and the finished flag change together.
  - Runs reload their events from their recordings after a restart; legacy run event files
    still load.
- **API** (`/api/recordings`): list `?q&experiment_id`, get, `PATCH` (annotations), `DELETE`,
  `/download`, `/import` (raw body), `/verify`, `/events?after&limit&format=sim|recorded`,
  `/snapshots`, `/state?t=` (snapshot seek), `/context`, and `/import-lab` (adds the recorded
  lab as a new lab to view a recording made elsewhere).
- **CLI:** `python -m labsim.recording info|verify|state --t|events FILE.labrec`.
- **UI:**
  - A **Recordings** library: search, inline rename, descriptions, Open (plays back in the
    Simulation view), Details, Export, Verify, Delete, and Import .labrec.
  - A "● Recording · N events" indicator in the HUD and the Simulation tab while a session
    runs, and "recording rec_… · export .labrec · library" after it ends.
  - A recording from another installation plays back from its own recorded experiment. The 3D
    view offers to import its recorded lab.

### Milestone 8 design decisions

35. **The recording is the run's storage.** No second copy of events: the live view, reloads,
    the library and exports all read the recording. Being recorded is not an option you can
    forget to switch on.
36. **Immutable means written once by construction.** Staged file, read-only, hard-link
    publish, checksums. Mutable annotations live elsewhere.
37. **Snapshots are derived, never authoritative.** They are folds of the recorded events, the
    integrity check replays them, and seeking that ignored them would give the same state, only
    slower.
38. **Self-contained.** A recording carries everything needed to understand and replay it
    (experiment, layout, definitions, workflow, plan), so it opens on an installation that has
    never seen the experiment.

### Milestone 9: what was built

- **`labsim.playback`**: `PlaybackSession` reconstructs a recorded session from the recording
  alone. It never uses the experiment store, the lab store, the engine or an instrument.
  - `state_at_seq(seq)` and `state_at_time(t)`: the nearest snapshot plus the events after it.
    A position is a time and, when stepping event by event, the last event applied, because
    several events often share one moment.
  - `window(t0, t1, max_events)`: the state at `t0` and the events in `(t0, t1]`.
    - Dense windows are cut after `max_events`, but never between events with the same time.
    - `valid_to` (the time of the first event left out) says up to when the window is
      exact. `t0` may be negative, which means before everything.
  - `step(seq, t, direction, unit)`: the next or previous event (sequences are contiguous), or
    the next or previous time an operation starts or ends.
  - `timeline()`, which covers:
    - instrument lanes (intervals, busy time) and operations with ready, start, end, waited,
      status and error
    - transfers (start and end of every plate move) and plate holds
    - markers: failures and run failures are errors, skips and warnings are warnings, and
      readings and run events are info
    - every reading with its values, and the operation boundaries
  - Interrupted recordings play up to where they stop. Operations still running at that point
    end with the recording.
- **API** (`/api/recordings/{id}/playback`): open (context, annotations, timeline, final
  state), `/timeline`, `/window?t0&t1&max_events`, `/state?t=|seq=`, `/step?seq&t&direction&unit`.
  Sessions over sealed recordings are cached (4 at a time) and forgotten on delete. A recording
  still being written is read afresh on every request.
- **CLI:** `python -m labsim.recording timeline FILE.labrec [--json]` prints the as-run timeline,
  with waits, failures and warnings.
- **UI:** opening a recording (from the library, or "play back" after a run) enters playback:
  - **Read-only, from the recording:**
    - The 3D viewport shows the recorded lab layout through a read-only model, not the
      editor's lab. It stays there if the editor opens another lab.
    - Instruments can be selected, but nothing moves, no gizmo appears and nothing can be
      dropped.
    - A "▶ PLAYBACK · read-only" banner sits on the viewport, and "Exit playback" restores the
      editor's lab.
  - **Windowed player:** `SimPlayer.openSource` plays from a `RecordingSource`. It fetches
    windows of about two minutes of playback around the playhead (at least 600 simulated
    seconds), and fetches the next window before the current one runs out. When a window is
    late, the clock waits at the window's edge instead of showing a wrong state. The server
    state is converted to the player's shape by `fromServerState`.
  - **Transport:**
    - Jump to start or end, previous/next operation boundary, previous/next event, and
      play/pause.
    - Stop (to before the first event), restart, and speeds 0.25× to 100× (plus 1000× and
      3600× for long runs).
    - A slider, a seek box (`1:02:03`, `62:03`, `3723`, `1h2m3s`), and an event counter.
    - Keyboard: Space plays or pauses, ←/→ step by event, Shift+←/→ by operation, Home/End.
  - **Interactive timeline:** lanes per instrument (operations coloured by plate, plates held
    shown grey), rows per plate with hatched waits, a transfers row, an events row, and the
    planned end. It zooms 1–256× and follows the cursor.
    - Clicking the background seeks.
    - Clicking an operation seeks to its start, highlights and focuses its instruments in 3D,
      and shows its details: ready, ran, waited, and planned times with the planner's
      explanation.
    - Clicking a marker seeks to that exact event.
    - Clicking a transfer seeks to the move and highlights both ends.
  - Beside the timeline: instruments and labware at the cursor, the events around the cursor
    (the current one highlighted, later ones dimmed, each clickable), and details of the
    selection or of the event at the cursor, linking to its operation. The recorded results
    appear at the end.
- **Determinism checks:**
  - The engine's live state after every event equals `state_at_seq`, and live states at
    selected times equal `state_at_time`, for the 22-minute absorbance run and the 24-hour
    fluorescence assay. Windows equal the live states over the range they cover.
  - In the browser, the windowed player equals a full replay at 14 times and over 15 event
    steps in both directions.

### Milestone 9 design decisions

39. **Positions are (time, event).** Time alone can't step through the five events that happen
    at 0:00. The cap is cleared by anything that moves time (play, seek, scrub).
40. **The server reconstructs, the browser folds.** The server sends a snapshot-based base
    state plus a window of events, and the browser applies events with the same reducer it uses
    live. Seeking costs one request; playing costs one request every couple of minutes of
    playback.
41. **Exact or waiting, never approximate.** A window states up to when it is exact
    (`valid_to`). The player shows the last exact state and waits rather than guess.
42. **Playback is a mode, not a copy of the editor.** The viewport renders a read-only layout
    model (an `Editor` nobody edits), so the recorded lab is drawn by the same code as the live
    one, and the editor's lab, selection and undo history are untouched.

### Milestone 10: what was built

- **`labsim.whatif`**: what-if analysis over an experiment. It never modifies the experiment or its lab.
  - **Scenarios** (`scenario.py`): a scenario is the base experiment plus a `Variation`:
    - objective and allocation
    - protocol parameters (template protocols regenerate their operations)
    - added instruments: copies of lab instruments, placed in free space next to the original
      (on the same bench, or the floor if the bench is full) with the access clearance kept
    - instruments out of service: roles bound to them move to the next capable instrument, or
      the scenario gets an error
    - role assignments
    - duration factors per role, and durations per operation
  - `derive()` applies a variation to in-memory copies through the same typed IR changes
    (`labsim.ir.changes`) and placement rules as manual edits. Unknown instruments, roles,
    operations or parameters are refused. Adding instruments switches to the instrument pool
    unless the scenario says otherwise, because a copy only helps if plates may use it.
  - **Evaluation** (`analysis.py`): plans the derived scenario and analyses the plan:
    - utilization, the waiting each instrument causes, and the critical chain
    - **Critical chain**: walk back from the operation that ends last. An operation that waited
      continues the chain with the operation that freed the instrument it waited for; one that
      did not wait continues with the dependency that finished last. The chain tiles the plan
      from 0 to its end.
    - **Bottleneck**: when the plan is as short as its dependency chain, *dependencies* limit
      it, and more instruments cannot help. Otherwise the instrument the critical chain waits
      for longest is the bottleneck.
    - To support this, the planner now records per operation what it waited for
      (`PlannedOperation.waited_for`, instance → seconds). The same attribution drives the
      explanation text.
  - **Comparison** (`compare.py`):
    - `compare_scenarios`: baseline and scenarios, with deltas and a recommendation (shortest
      feasible, then least waiting, then fewest added instruments). A scenario that no longer
      applies (an operation it changes was removed) is reported as infeasible with the reason.
    - `suggest`: generated scenarios aimed at the bottleneck, each planned so its gain is known:
      another instrument like the bottleneck, sharing the bottleneck's work with capable idle
      instruments already in the lab, and the other objectives. Variations already stored are
      not suggested again, and nothing is stored.
    - `compare_recordings`: two playback sessions side by side. Durations, waits, per-operation
      start and duration deltas, per-instrument utilization, the first operation that differs,
      and both timelines in the Gantt view's shape.
  - **Store** (`store.py`): scenarios live in `data/scenarios/<experiment>.json`, beside the
    experiment. Creating, editing or deleting one never makes an experiment version. Deleting
    the experiment deletes its scenarios.
  - Warns when an added copy misses a setup operation (`setup_not_repeated`). Example: the
    absorbance protocol's `preheat` warms only the assigned heater-shaker.
- **Scenario simulations:**
  - A scenario can be simulated by the engine. The run gets the scenario's copies of the
    experiment and lab, and is recorded like any run.
  - `RunInfo.scenario_id/scenario_name`, `RecordingConfig.scenario` and
    `RecordingMetadata.scenario_name` say which scenario a run is. These are optional fields,
    so format version 1 is unchanged.
  - Such runs cannot be saved into the experiment (409).
  - Each scenario in a comparison carries its latest simulation: the simulated makespan, the
    difference from the plan, and the operations that took clearly longer than planned.
  - The planner's lower bound now accounts for pooled instruments: a role's work divided by
    the instruments in its pool. Before, it could exceed what a pooled plan achieves.
- **API:**
  - `GET/POST /api/experiments/{id}/scenarios` and `PUT/DELETE .../scenarios/{sid}`. A
    scenario is stored only if it applies (422 otherwise).
  - `POST /api/experiments/{id}/whatif` `{version?, scenario_ids?}` compares them.
  - `POST /api/experiments/{id}/whatif/suggest` generates scenarios.
  - `POST /api/experiments/{id}/scenarios/{sid}/runs` simulates one.
  - `GET /api/recordings/compare?a&b` compares two recordings.
- **CLI:**
  - `python -m labsim.whatif [--data-dir] experiments|compare ID|suggest ID [--json]`
  - `python -m labsim.recording compare A.labrec B.labrec [--json]`
- **UI:** a **What-if** tab in the bottom panel.
  - **Scenario table:**
    - baseline and scenarios with planned time, difference from the baseline, waiting,
      bottleneck, warnings, and the latest simulation (with its difference from the plan)
    - Simulate, Play back, Edit and Delete per row, and badges for suggested and best scenarios
  - **New scenario / Edit:** an inline form.
    - objective, allocation and the template's numeric and boolean parameters
    - per lab instrument: copies to add, and an out-of-service box
    - per role: the instrument to use and a duration percentage
    - blank fields keep the baseline
  - **Suggest improvements** lists the generated scenarios with their gain, rationale and
    warnings, each with "Keep as scenario".
  - **Selection details:**
    - the bottleneck and the critical chain (→ dependency, ⇢ waited for an instrument)
    - utilization per instrument, baseline against scenario, with "added" and "bottleneck" tags
    - the baseline and scenario Gantt charts on one time scale
    - the simulation result, with its overruns and "Compare with the baseline run"
  - **Recording comparison:**
    - the two recordings, the operations that differ (start and duration, A → B), utilization
      A → B, and both as-run Gantt charts on one time scale
    - opened from a scenario, or by ticking two recordings in the library and pressing
      "Compare (2/2)"
  - The library tags scenario recordings. The Simulation tab's run list names scenario runs and
    opens them as playback, since they ran in a copy of the lab.
- **Found on the first scenario simulation:**
  - The plan says a second heater-shaker saves 4:43 on the 2-plate absorbance assay (22:29 →
    17:46). The simulation took 26:41: the new shaker was never pre-heated, so plate 1's
    incubation took 15:17 instead of 5:00.
  - The comparison shows exactly that ("p1_incubate 15:17 instead of 5:00"), and the generated
    scenario carries the `setup_not_repeated` warning. This is the reason for evaluating at two
    levels.

### Milestone 10 design decisions

43. **A scenario is a variation, not a copy.** Stored scenarios hold only what they change, and
    are applied to the experiment version being compared. They follow the experiment as it
    evolves, and one that stops applying says why instead of silently comparing stale copies.
44. **Variations go through the existing change and placement code.** A scenario is exactly as
    valid as the manual edit it stands for. AI or generated scenarios get no special path, and
    the base is copied, never edited.
45. **The bottleneck comes from the plan's causality, not from utilization.** The busiest
    instrument is often not the one that sets the end time. In the 24-hour assay the incubator
    runs longest but the liquid handler causes the extra time. The critical chain and the
    planner's wait attribution say which instrument the end time actually waited for. When
    dependencies set the end time, the analysis says that more instruments cannot help.
46. **Plan everything, simulate what matters.** Planning a scenario takes milliseconds;
    simulating one takes seconds and is recorded. Both results sit side by side, and
    differences between them are reported per operation, never averaged away.
47. **Scenario runs are recordings, not results.** They are tagged, compared and played back,
    but cannot be saved into the experiment, whose results must come from the experiment as
    it is.

### Files

- Milestone 10: new `src/labsim/whatif/*` (scenario, analysis, compare, store, `__main__`),
  `src/labsim/app/whatif_api.py`, `src/labsim/app/static/js/whatif.js`, `tests/test_whatif.py`.
  Changed `planning/planner.py` (`waited_for`, pooled lower bound), `engine/process.py`
  (scenario runs), `recording/format.py` and `store.py` (scenario in config, metadata and
  summaries), `playback/session.py` (config), `app/runs_api.py` (scenario runs are not saved),
  `app/recordings_api.py` (`/compare`), `app/experiments_api.py` (scenarios go with their
  experiment), `app/server.py`, `recording/__main__.py` (`compare`), `static/index.html`,
  `main.js`, `recordings.js` (pick two to compare, scenario tags), `simulation.js` (scenario
  runs), `app.css`, `tests/ui/smoke.mjs`.
- Milestone 9: new `src/labsim/playback/*` (session), `src/labsim/app/static/js/playback.js`
  (source, state adapter, read-only layout, timeline), `tests/test_playback.py`. Changed
  `app/recordings_api.py` (playback endpoints, session cache), `recording/__main__.py`
  (`timeline`), `static/js/player.js` (windows, (time, event) positions, transport, stepping),
  `simulation.js` (playback mode), `viewport.js` (read-only mode), `app.css`,
  `tests/ui/smoke.mjs`.
- Milestone 8: new `src/labsim/recording/*` (format, reader, store, `__main__`),
  `src/labsim/app/recordings_api.py`, `src/labsim/app/static/js/recordings.js`,
  `tests/test_recording.py`. Changed `engine/process.py` (recording runs, atomic finish),
  `app/runs_api.py` (workflow and plan in the recording), `app/server.py`,
  `static/js/simulation.js` (recording indicator and links, opening recordings),
  `player.js` (context), `main.js`, `index.html`, `app.css`, `tests/ui/smoke.mjs`.
- Milestone 7: new `src/labsim/app/static/js/player.js`. Changed `engine/executors.py`
  (`labware.moving`), `engine/events.py` (moving), `static/js/simulation.js` (rebuilt on the
  player, HUD, timeline, as-run Gantt), `viewport.js` (labware, busy pulse, frames),
  `schedule.js` (`renderGantt`), `experiments.js` and `workflow.js` (run status), `main.js`,
  `app.css`, `tests/test_engine.py`, `tests/ui/smoke.mjs`.
- Milestone 6: new `src/labsim/engine/*`, `src/labsim/app/runs_api.py`,
  `src/labsim/app/static/js/simulation.js`, `tests/test_engine.py`. Changed `src/labsim/clock.py`
  (pacer hook, `settle_passes`), `planning/planner.py` (live `begin`/`complete`/`prepare`/
  `ready_candidates`), `planning/__init__.py` (`Dispatcher`), `ir/models.py` (`simulated`),
  `ir/changes.py` (`set_results`), `ir/service.py`, `app/server.py` (lifespan, run manager),
  `index.html`, `main.js`, `app.css`, `tests/ui/smoke.mjs`.
- Milestone 5: new `src/labsim/ai/*`, `src/labsim/app/assistant_api.py`,
  `src/labsim/app/static/js/assistant.js`, `tests/test_assistant.py`, `tests/ui/fake_ai_server.py`.
  Changed `pyproject.toml` (`anthropic`), `ir/service.py` (`history_source`), `app/server.py`,
  `index.html`, `main.js`, `app.css`, `tests/ui/smoke.mjs` (now starts the scripted-assistant
  server).
- Milestone 4: new `src/labsim/planning/*`, `src/labsim/app/static/js/schedule.js`,
  `tests/test_planning.py`. Changed `src/labsim/ir/models.py` (schedule fields, fingerprint),
  `ir/changes.py` (`set_schedule`), `ir/service.py`, `workflow/engine.py` (passive share),
  `app/experiments_api.py`, `static/js/experiments.js`, `main.js`, `index.html`, `app.css`,
  `examples/simple_experiment.py` (`run_log`), `tests/ui/smoke.mjs`.
- Milestone 3: new `src/labsim/workflow/*`, `src/labsim/ir/operation_types.py`,
  `src/labsim/app/static/js/workflow.js`, `tests/test_workflow.py`. Changed
  `src/labsim/ir/service.py` (workflow issues in validation), `ir/validation.py` (helpers made
  public), `app/experiments_api.py`, `static/js/experiments.js` (workflow info, editor, add
  operation), `main.js`, `index.html`, `app.css`, `tests/ui/smoke.mjs`.
- Milestone 2: new `src/labsim/ir/*`, `src/labsim/app/experiments_api.py`,
  `src/labsim/app/static/js/experiments.js`, `tests/test_ir.py`. Changed
  `src/labsim/twin/models.py` and `library.py` (limits), `src/labsim/app/server.py`,
  `static/index.html`, `app.css`, `main.js` and `viewport.js` (tabs, highlighting),
  `examples/simple_experiment.py` (`--experiment`, `--export-ir`), `tests/test_example.py`,
  `tests/test_app_api.py`, `tests/ui/smoke.mjs`.
- Milestone 1: `src/labsim/twin/*`, `src/labsim/app/*` (incl. `static/`), `tests/test_twin_geometry.py`,
  `tests/test_twin_layout.py`, `tests/test_app_api.py`, `tests/ui/` (browser smoke test),
  `DEVELOPMENT.md`.
- Changed: `pyproject.toml` (pydantic, fastapi, uvicorn; httpx for tests; `labsim-app` script;
  package data), `.gitignore` (`data/`, `node_modules/`), `README.md`.
- Unchanged: the simulator (`clock`, `simulation`, `world`, `backends`, `protocol`,
  `scheduler`), the examples and their tests.

## 4. Running and testing

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/labsim-app                       # http://127.0.0.1:8000, data in ./data
.venv/bin/labsim-app --port 9000 --data-dir /path/to/labs

.venv/bin/python -m pytest                 # 223 tests: simulator, twin, IR, workflow, planning, assistant, engine, recording, playback, what-if, API
cd tests/ui && npm install && npm test     # headless Chrome, 112 checks (needs Chrome; scripted assistant)
.venv/bin/python -m labsim.recording verify data/recordings/rec_….labrec
.venv/bin/python -m labsim.recording timeline data/recordings/rec_….labrec
.venv/bin/python -m labsim.recording compare data/recordings/rec_A.labrec data/recordings/rec_B.labrec
.venv/bin/python -m labsim.whatif experiments          # then: compare EXPERIMENT_ID, suggest EXPERIMENT_ID

# Experiment IR from the command line
.venv/bin/python examples/simple_experiment.py --config examples/configs/six_point_curve.json --export-ir six.json
.venv/bin/python examples/simple_experiment.py --experiment six.json
```

The assistant needs Anthropic credentials: `export ANTHROPIC_API_KEY=...` or `ant auth login`,
then start the app. `LABSIM_AI=off` disables it, and `LABSIM_AI_MODEL` / `LABSIM_AI_EFFORT`
override the model (default `claude-opus-5-5`) and effort (default `medium`).

On first start, an empty data directory gets the two template labs and one experiment per
protocol template. Existing data directories get the experiments added.

## 5. Known issues and limits

- Instruments turn about Z only. The gizmo moves in X/Y only; height is set in the properties panel
  or by dropping onto a surface.
- Clearance is one number per workspace. Per-side access zones (doors, the front of a liquid
  handler) and robot reach (`capacity.reach_mm`) are stored but not checked yet.
- Instruments mounted on another instrument's deck (PyLabRobot's on-deck heater-shaker) are not
  modelled as children yet. The absorbance template puts them on the bench instead.
- Undo history lasts only for the browser session.
- The file store has no authentication and suits a single user; revisions prevent silent
  overwrites.
- Validation compares every pair of instruments, which is fine up to a few hundred.
- Built-in dimensions and times are estimates (shown as "est." in the UI).
- Starlette prints a deprecation warning about `httpx` in its test client. It is harmless.
- Experiment IR (M2):
  - Experiments are validated against the *saved* lab layout. The panel says so while the open
    layout has unsaved edits.
  - Running IR on the simulator works for the absorbance template only, through
    `ExperimentConfig`. A generic IR → PyLabRobot executor is part of the simulation engine (M6).
  - Only two protocol templates exist. A hand-built (template-less) experiment can be made
    through the API or by import, but not yet from the UI.

- Workflow (M3):
  - Conditional execution (branches that depend on a measurement) is not modelled. The IR has no
    construct for it yet. Add one when a protocol needs it, rather than speculatively.
  - The operation editor edits parameters as JSON, checked by the server. A form per operation
    type (generated from `/api/operation-types` schemas) would be friendlier.
  - Durations are estimates from templates or the user. The simulation engine (M6) will be able
    to measure them.
  - Labware location is per role. Positions within an instrument (deck sites, incubator slots)
    are not modelled.

- Scheduling (M4):
  - Priority rules are heuristics. `makespan` (least slack first) is not always optimal, and no
    exact optimizer exists yet. The lower bound and gap show how far a plan could still improve.
  - A `max_start_delay_s` is reported when missed, not enforced (no lookahead).
  - In pool allocation a plate keeps its instrument per role, but separate roles are pooled
    independently. Preheating only warms the assigned instrument.
  - Plans use the duration estimates. Measured durations arrive with the simulation engine (M6),
    which will close the loop.
  - The lower bound divides a pooled role's work by its pool size. Roles that share one
    instrument (a gripper on the liquid handler) still count separately, so it is a valid but
    loose bound.

- Assistant (M5):
  - Not exercised against the live API in development (no credentials on the development
    machine). The request shape is tested with a fake client, and behaviour with scripted
    backends. The first live sessions should be watched; the system prompt is the place to tune.
  - The system prompt is about 2K tokens, below the minimum Opus caches. `cache_control` is set
    but has no effect until the prompt grows (more templates).
  - One structured call per message; a proposal can't ask a follow-up question and then
    continue. A clarifying question is a separate turn.
  - Only template-based creation; experiments without a template can be changed operation by
    operation, not created from scratch by the assistant.
  - Each proposal costs one or two requests (a retry when the first is unusable); usage is
    recorded on the proposal.

- Simulation engine (M6):
  - Physics comes from the three labsim simulators. Centrifuges, washers, sealers, incubators
    and robot arms are virtual (time only), and moves without a gripper model are virtual.
  - Only one liquid handler deck per liquid-handler instance, with fixed carrier types (L5 tip
    and plate carriers). Labware the deck cannot hold makes the run fail with a message.
  - Simulated fluorescence and luminescence are background unless a reagent carries optical
    properties (`fluorescence_rfu_per_um` in its properties); templates don't set them yet.
  - Step backward is not possible in a live run. Playback (M9) steps both ways through the
    recording.
  - Runs are not failure-injected yet (M11); failures come from the physics (empty wells,
    overflows, out-of-range settings).

- Visual simulation (M7):
  - Labware positions are a grid on the instrument's top face, not deck sites or incubator
    slots; a liquid handler's deck layout is not drawn.
  - Motion is an arc between instrument tops. There is no gripper or robot-arm kinematics yet.
  - "Time left" uses the plan, so it is an estimate that ignores what the run has learned.
  - Live runs and runs opened from the runs list keep their whole event list in the browser;
    recordings play back in windows (M9).

- Recording (M8):
  - Archives are uncompressed in memory when read; fine for realistic sizes (a 2-plate run is
    about 17 kB), not designed for gigabyte recordings.
  - Import accepts up to 200 MB per file.

- Playback (M9):
  - The server reads a whole recording into memory to build a session (cached for sealed
    recordings). The browser only ever holds a window. This is fine for realistic recordings,
    and a recording of millions of events would want an index into the archive instead.
  - The timeline is drawn from the whole recording's timeline (operations, transfers, markers),
    not windowed. That's a few hundred items for real protocols.
  - Firmware commands are events, so stepping event by event walks through them too. The log
    hides them unless "firmware commands" is ticked.
  - Plate motion in 3D is interpolated between a move's recorded start and end. There is no
    kinematics yet (see M7).
  - Runs opened from the runs list (not from a recording) keep the M7 review mode. Their
    "play back" link opens the same session as a recording.

- What-if analysis (M10):
  - Generated scenarios cover the bottleneck (one more instrument, sharing with idle capable
    instruments) and the objectives. There is no search over combinations. Two more shakers,
    or a shaker and a reader, are made by hand in the editor.
  - Added instruments are copies of existing ones. Adding a model the lab does not have yet
    means adding it to the lab (on a copy of the lab, if it is only a trial).
  - Setup operations are not repeated for added copies; the analysis warns instead. The
    absorbance protocol pre-heats only the assigned shaker, so its scenario simulates slower
    than planned.
  - Duration factors scale estimates. They do not change the physics of a simulation, so a
    "2× faster reader" scenario simulates at the reader's real speed. Simulate only scenarios
    whose changes the engine models (instruments, parameters, allocation, objective).
  - The scenario form edits numeric and boolean template parameters. Lists (the absorbance dye
    volumes) and per-operation durations can be set through the API.
  - The comparison plans each scenario on every request, which takes milliseconds per scenario
    and is fine for the 50 an experiment may hold.

## 6. Next: Milestone 11, failure simulation

From the specification: instrument failure, operation failure, resource shortage, delayed
operations and basic recovery scenarios. Building on what exists:

1. **Failure models as data:** a `FailurePlan` in a run's configuration (recorded with the run).
   It lists failures by instrument (down from t, for a duration), by operation (fails on
   attempt n, with an error), by delay (an operation starts or runs late), and by shortage (a
   reagent or tip rack runs out). It is seeded, so a failing run replays deterministically.
2. **The engine injects them** at the points it already has: instrument availability in the
   dispatcher, operation execution (`execute_operation`), and resource draws (volume and tip
   tracking). Failures become events of their own type (`instrument.failed`,
   `operation.delayed`, `resource.exhausted`), so recordings, playback markers and the
   timeline show them without special cases.
3. **Basic recovery:** retry an operation (n times, after a delay), and move to another
   capable instrument (the pool allocation already knows the alternatives). Otherwise skip
   what depends on the failure, as today. A recovery policy is part of the failure plan, and
   every recovery decision is an event.
4. **What-if integration:** a scenario can carry a failure plan ("incubator 1 down for 2 h at
   t = 3 h"). The comparison shows the cost of a failure and what recovery saves, and suggests
   scenarios for the riskiest instrument (the bottleneck).
5. **Tests:** failures are deterministic under a seed; a run without a failure plan is
   unchanged event for event; recovery reaches the same results as a clean run when an
   alternative exists; playback reconstructs failing runs exactly.
