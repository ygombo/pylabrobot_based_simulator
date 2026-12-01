"""File-based persistence for lab layouts and custom instrument definitions.

Layout:  <root>/labs/<lab id>.json
         <root>/instrument_definitions/<definition id>.json   (custom definitions only)

Writes are atomic (temp file + rename), and every save of a layout checks and increments its
`revision`, so two editors cannot silently overwrite each other. The store is the only thing that
touches these files; swap it for a database-backed class with the same methods when needed.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Dict, List, Optional

from labsim.twin.library import BUILTIN_DEFINITIONS
from labsim.twin.models import (
  InstrumentDefinition,
  LabLayout,
  LabSummary,
  upgrade_layout,
  utc_now,
)


class NotFound(KeyError):
  pass


class Conflict(Exception):
  pass


def _write_atomic(path: Path, text: str) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      f.write(text)
      f.flush()
      os.fsync(f.fileno())
    os.replace(tmp, path)
  except BaseException:
    if os.path.exists(tmp):
      os.unlink(tmp)
    raise


def new_lab_id() -> str:
  return f"lab_{uuid.uuid4().hex[:10]}"


class TwinStore:
  def __init__(self, root: Path) -> None:
    self.root = Path(root)
    self.labs_dir = self.root / "labs"
    self.definitions_dir = self.root / "instrument_definitions"
    self.labs_dir.mkdir(parents=True, exist_ok=True)
    self.definitions_dir.mkdir(parents=True, exist_ok=True)

  # Instrument definitions.

  def definitions(self) -> Dict[str, InstrumentDefinition]:
    """Built-in definitions, then custom ones, by id."""
    result = {d.id: d for d in BUILTIN_DEFINITIONS}
    for path in sorted(self.definitions_dir.glob("*.json")):
      definition = InstrumentDefinition.model_validate_json(path.read_text(encoding="utf-8"))
      result.setdefault(definition.id, definition)
    return result

  def definition(self, definition_id: str) -> InstrumentDefinition:
    try:
      return self.definitions()[definition_id]
    except KeyError:
      raise NotFound(definition_id) from None

  def save_definition(self, definition: InstrumentDefinition, create: bool) -> InstrumentDefinition:
    existing = self.definitions().get(definition.id)
    if existing is not None and existing.builtin:
      raise Conflict(f"{definition.id!r} is a built-in definition; use another id")
    if create and existing is not None:
      raise Conflict(f"definition {definition.id!r} already exists")
    if not create and existing is None:
      raise NotFound(definition.id)
    definition = definition.model_copy(update={"builtin": False})
    _write_atomic(self.definitions_dir / f"{definition.id}.json", definition.model_dump_json(indent=2))
    return definition

  def delete_definition(self, definition_id: str) -> None:
    definition = self.definition(definition_id)
    if definition.builtin:
      raise Conflict(f"{definition_id!r} is a built-in definition")
    users = [lab.name for lab in self._all_labs() if any(
      i.definition_id == definition_id for i in lab.instruments
    )]
    if users:
      raise Conflict(f"{definition_id!r} is used in: {', '.join(users)}")
    (self.definitions_dir / f"{definition_id}.json").unlink()

  # Lab layouts.

  def _lab_path(self, lab_id: str) -> Path:
    return self.labs_dir / f"{lab_id}.json"

  def _read_lab(self, path: Path) -> LabLayout:
    data = upgrade_layout(json.loads(path.read_text(encoding="utf-8")))
    return LabLayout.model_validate(data)

  def _all_labs(self) -> List[LabLayout]:
    return [self._read_lab(p) for p in sorted(self.labs_dir.glob("*.json"))]

  def list_labs(self) -> List[LabSummary]:
    labs = [
      LabSummary(id=lab.id, name=lab.name, description=lab.description,
                 instrument_count=len(lab.instruments), revision=lab.revision,
                 updated_at=lab.updated_at)
      for lab in self._all_labs()
    ]
    return sorted(labs, key=lambda s: s.updated_at, reverse=True)

  def get_lab(self, lab_id: str) -> LabLayout:
    path = self._lab_path(lab_id)
    if not path.exists():
      raise NotFound(lab_id)
    return self._read_lab(path)

  def create_lab(self, lab: LabLayout) -> LabLayout:
    if self._lab_path(lab.id).exists():
      raise Conflict(f"lab {lab.id!r} already exists")
    now = utc_now()
    lab = lab.model_copy(update={"revision": 1, "created_at": now, "updated_at": now})
    _write_atomic(self._lab_path(lab.id), lab.model_dump_json(indent=2))
    return lab

  def save_lab(self, lab: LabLayout, expected_revision: Optional[int] = None) -> LabLayout:
    """Overwrite a stored lab. `expected_revision` defaults to lab.revision: the revision the
    editor loaded. A mismatch means someone else saved in between."""
    current = self.get_lab(lab.id)
    expected = lab.revision if expected_revision is None else expected_revision
    if current.revision != expected:
      raise Conflict(
        f"lab {lab.id!r} was saved by someone else (revision {current.revision}, "
        f"you have {expected}); reload it"
      )
    lab = lab.model_copy(update={
      "revision": current.revision + 1, "created_at": current.created_at, "updated_at": utc_now(),
    })
    _write_atomic(self._lab_path(lab.id), lab.model_dump_json(indent=2))
    return lab

  def delete_lab(self, lab_id: str) -> None:
    path = self._lab_path(lab_id)
    if not path.exists():
      raise NotFound(lab_id)
    path.unlink()
