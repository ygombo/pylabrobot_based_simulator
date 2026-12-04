"""HTTP API and web UI for the lab digital twin.

All spatial logic lives in labsim.twin; the browser only renders and edits, and asks this API to
validate, measure and place. Run with `python -m labsim.app` (see __main__.py).
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from labsim.twin import (
  CATEGORY_LABELS,
  TEMPLATES,
  Conflict,
  InstrumentDefinition,
  LabLayout,
  LabSummary,
  NotFound,
  OperationType,
  Pose,
  TwinStore,
  ValidationReport,
  find_free_pose,
  measure_instances,
  next_instance_id,
  validate_layout,
)
from labsim.app import assistant_api, recordings_api, runs_api, whatif_api
from labsim.recording import RecordingStore
from labsim.engine.process import RunManager
from labsim.app.experiments_api import build_router
from labsim.ir import ExperimentStore, Source
from labsim.ir import service as experiments
from labsim.twin.models import upgrade_layout
from labsim.twin.store import new_lab_id

STATIC_DIR = Path(__file__).parent / "static"
DEFAULT_DATA_DIR = Path(os.environ.get("LABSIM_DATA_DIR", "data"))


class CreateLabRequest(BaseModel):
  name: str = Field(min_length=1, max_length=120)
  template: str = "blank"


class SaveLabResponse(BaseModel):
  lab: LabLayout
  validation: ValidationReport


class MeasureRequest(BaseModel):
  lab: LabLayout
  a: str
  b: str


class PlaceRequest(BaseModel):
  lab: LabLayout
  definition_id: str
  near: Optional[Pose] = None
  rotation_deg: float = 0.0


class PlaceResponse(BaseModel):
  instance_id: str
  pose: Optional[Pose]  # None: no free spot


def _seed_experiments(twin: TwinStore, store: ExperimentStore) -> None:
  """One example experiment per template, bound to the matching template lab if present."""
  labs = {lab.name: lab.id for lab in twin.list_labs()}
  experiments.create_from_template(
    store, "absorbance_standard_curve", "Absorbance standard curve (simple_experiment)",
    lab_id=labs.get("Absorbance assay workcell"), twin=twin, source=Source.DEFAULT,
  )
  experiments.create_from_template(
    store, "fluorescence_incubation_assay", "Fluorescence assay, 24 h incubation",
    lab_id=labs.get("Cell-based assay cell"), twin=twin, source=Source.DEFAULT,
  )


def create_app(data_dir: Optional[Path] = None, seed: bool = True, assistant_backend: Any = None) -> FastAPI:
  """`assistant_backend` replaces the Claude backend (tests); by default the assistant uses
  Claude when credentials are available and is disabled otherwise."""
  root = Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR
  store = TwinStore(root)
  experiment_store = ExperimentStore(root)
  if seed and not store.list_labs():
    for template in ("absorbance_workcell", "cell_assay_cell"):
      store.create_lab(TEMPLATES[template][1](new_lab_id()))
  if seed and not experiment_store.list():
    _seed_experiments(store, experiment_store)

  recordings = RecordingStore(root)
  runs = RunManager(root, recordings)
  from labsim.whatif import ScenarioStore
  scenarios = ScenarioStore(root)

  @contextlib.asynccontextmanager
  async def lifespan(_: FastAPI):
    yield
    runs.shutdown()  # stop simulation processes with the server

  app = FastAPI(title="labsim digital twin", version="0.3.0", lifespan=lifespan)
  app.state.store = store
  app.state.experiments = experiment_store
  app.include_router(build_router(store, experiment_store, on_delete=scenarios.delete_all))
  app.state.assistant = assistant_api.make_assistant(store, experiment_store, root, assistant_backend)
  app.include_router(assistant_api.build_router(app.state.assistant, store, experiment_store, runs))
  app.state.assistant.scenarios, app.state.assistant.runs = scenarios, runs  # what-if context, kept scenarios
  app.state.runs = runs
  app.state.recordings = recordings
  app.include_router(runs_api.build_router(runs, store, experiment_store))
  app.include_router(recordings_api.build_router(recordings, store))
  app.state.scenarios = scenarios
  app.include_router(whatif_api.build_router(scenarios, runs, store, experiment_store))

  @app.exception_handler(NotFound)
  async def _not_found(request: Request, exc: NotFound) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": f"not found: {exc.args[0]}"})

  @app.exception_handler(Conflict)
  async def _conflict(request: Request, exc: Conflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})

  # Meta.

  @app.get("/api/health")
  def health() -> Dict[str, str]:
    return {"status": "ok"}

  @app.get("/api/meta")
  def meta() -> Dict[str, Any]:
    return {
      "categories": [{"id": c.value, "label": label} for c, label in CATEGORY_LABELS.items()],
      "templates": [{"id": k, "label": label} for k, (label, _) in TEMPLATES.items()],
      "operations": [op.value for op in OperationType],
      "units": {"length": "mm", "angle": "deg"},
      "axes": "right-handed, z up; pose = footprint centre and bottom, rotation about +z",
    }

  @app.get("/api/schema/lab")
  def lab_schema() -> Dict[str, Any]:
    return LabLayout.model_json_schema()

  @app.get("/api/schema/definition")
  def definition_schema() -> Dict[str, Any]:
    return InstrumentDefinition.model_json_schema()

  # Instrument definitions.

  @app.get("/api/definitions", response_model=List[InstrumentDefinition])
  def list_definitions() -> List[InstrumentDefinition]:
    return list(store.definitions().values())

  @app.get("/api/definitions/{definition_id}", response_model=InstrumentDefinition)
  def get_definition(definition_id: str) -> InstrumentDefinition:
    return store.definition(definition_id)

  @app.post("/api/definitions", response_model=InstrumentDefinition, status_code=201)
  def create_definition(definition: InstrumentDefinition) -> InstrumentDefinition:
    return store.save_definition(definition, create=True)

  @app.put("/api/definitions/{definition_id}", response_model=InstrumentDefinition)
  def update_definition(definition_id: str, definition: InstrumentDefinition) -> InstrumentDefinition:
    if definition.id != definition_id:
      raise HTTPException(400, "definition id in the body does not match the URL")
    return store.save_definition(definition, create=False)

  @app.delete("/api/definitions/{definition_id}", status_code=204)
  def delete_definition(definition_id: str) -> Response:
    store.delete_definition(definition_id)
    return Response(status_code=204)

  # Labs.

  @app.get("/api/labs", response_model=List[LabSummary])
  def list_labs() -> List[LabSummary]:
    return store.list_labs()

  @app.post("/api/labs", response_model=LabLayout, status_code=201)
  def create_lab(request: CreateLabRequest) -> LabLayout:
    if request.template not in TEMPLATES:
      raise HTTPException(400, f"unknown template {request.template!r}")
    return store.create_lab(TEMPLATES[request.template][1](new_lab_id(), request.name))

  @app.get("/api/labs/{lab_id}", response_model=LabLayout)
  def get_lab(lab_id: str) -> LabLayout:
    return store.get_lab(lab_id)

  @app.put("/api/labs/{lab_id}", response_model=SaveLabResponse)
  def save_lab(lab_id: str, lab: LabLayout) -> SaveLabResponse:
    """Save a layout. Spatial problems do not block saving (a layout is often mid-edit); they
    are returned with the saved lab. Schema errors are rejected with 422."""
    if lab.id != lab_id:
      raise HTTPException(400, "lab id in the body does not match the URL")
    saved = store.save_lab(lab)
    return SaveLabResponse(lab=saved, validation=validate_layout(saved, store.definitions()))

  @app.delete("/api/labs/{lab_id}", status_code=204)
  def delete_lab(lab_id: str) -> Response:
    store.delete_lab(lab_id)
    return Response(status_code=204)

  @app.get("/api/labs/{lab_id}/export")
  def export_lab(lab_id: str) -> Response:
    lab = store.get_lab(lab_id)
    definitions = store.definitions()
    used = sorted({i.definition_id for i in lab.instruments})
    package = {
      "format": "labsim.layout",
      "layout": json.loads(lab.model_dump_json()),
      # Custom definitions travel with the layout so it opens on another installation.
      "definitions": [
        json.loads(definitions[d].model_dump_json())
        for d in used if d in definitions and not definitions[d].builtin
      ],
    }
    return Response(
      json.dumps(package, indent=2), media_type="application/json",
      headers={"Content-Disposition": f'attachment; filename="{lab.id}.labsim-layout.json"'},
    )

  @app.post("/api/labs/import", response_model=LabLayout, status_code=201)
  def import_lab(package: Dict[str, Any]) -> LabLayout:
    """Import an exported layout (or a bare LabLayout). It always gets a new id, so importing
    never overwrites an existing lab."""
    raw = package.get("layout", package)
    try:
      definitions = [InstrumentDefinition.model_validate(d) for d in package.get("definitions", [])]
      lab = LabLayout.model_validate(upgrade_layout(dict(raw)))
    except (ValidationError, ValueError) as e:
      raise HTTPException(422, f"not a valid layout: {e}") from None
    known = store.definitions()
    for definition in definitions:
      if definition.id not in known:
        store.save_definition(definition, create=True)
    return store.create_lab(lab.model_copy(update={"id": new_lab_id()}))

  # Layout services: validation, measurement, placement. They take the layout being edited,
  # which may not be saved yet.

  @app.post("/api/layout/validate", response_model=ValidationReport)
  def validate(lab: LabLayout) -> ValidationReport:
    return validate_layout(lab, store.definitions())

  @app.post("/api/layout/measure")
  def measure(request: MeasureRequest) -> Dict[str, Any]:
    try:
      m = measure_instances(request.lab, store.definitions(), request.a, request.b)
    except KeyError as e:
      raise HTTPException(404, f"unknown instrument or definition {e.args[0]!r}") from None
    return m.__dict__

  @app.post("/api/layout/place", response_model=PlaceResponse)
  def place(request: PlaceRequest) -> PlaceResponse:
    definitions = store.definitions()
    if request.definition_id not in definitions:
      raise HTTPException(404, f"unknown definition {request.definition_id!r}")
    pose = find_free_pose(request.lab, definitions, definitions[request.definition_id],
                          near=request.near, rotation_deg=request.rotation_deg)
    return PlaceResponse(instance_id=next_instance_id(request.lab, request.definition_id), pose=pose)

  # Web UI.

  app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

  @app.get("/", include_in_schema=False)
  def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")

  return app
