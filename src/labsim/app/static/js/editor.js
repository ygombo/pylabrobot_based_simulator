// Editor state: the lab being edited, definitions, selection, undo/redo, dirty flag.
// Every change to the lab goes through `mutate`, which records undo history and emits 'change'.
// Events: 'lab' (a different lab was loaded), 'change' (lab edited), 'pose' (live transform,
// no history), 'selection', 'validation', 'definitions', 'saved'.

const HISTORY_LIMIT = 200;

export class Editor extends EventTarget {
  constructor() {
    super();
    this.lab = null;
    this.definitions = new Map();
    this.meta = null;
    this.selection = [];
    this.validation = { ok: true, issues: [], supports: {} };
    this.undoStack = [];
    this.redoStack = [];
    this.dirty = false;
  }

  emit(type, detail) {
    this.dispatchEvent(new CustomEvent(type, { detail }));
  }

  setDefinitions(list) {
    this.definitions = new Map(list.map((d) => [d.id, d]));
    this.emit('definitions');
  }

  setLab(lab) {
    this.lab = lab;
    this.selection = [];
    this.undoStack = [];
    this.redoStack = [];
    this.dirty = false;
    this.validation = { ok: true, issues: [], supports: {} };
    this.emit('lab');
    this.emit('selection');
  }

  markSaved(saved) {
    this.lab.revision = saved.revision;
    this.lab.created_at = saved.created_at;
    this.lab.updated_at = saved.updated_at;
    this.dirty = false;
    this.emit('saved');
  }

  definition(id) {
    return this.definitions.get(id);
  }

  instance(id) {
    return this.lab?.instruments.find((i) => i.id === id);
  }

  dimensions(instance) {
    return instance.dimensions || this.definition(instance.definition_id)?.dimensions ||
      { width_mm: 300, depth_mm: 300, height_mm: 300 };
  }

  color(instance) {
    return instance.color || this.definition(instance.definition_id)?.color || '#9ca3af';
  }

  // History.

  checkpoint() {
    this.undoStack.push(JSON.stringify(this.lab));
    if (this.undoStack.length > HISTORY_LIMIT) this.undoStack.shift();
    this.redoStack = [];
  }

  mutate(fn, { checkpoint = true } = {}) {
    if (checkpoint) this.checkpoint();
    fn(this.lab);
    this.dirty = true;
    this.selection = this.selection.filter((id) => this.instance(id));
    this.emit('change');
  }

  // Ends a live edit (a gizmo drag) that called checkpoint() at its start.
  commitLive() {
    this.dirty = true;
    this.emit('change');
  }

  undo() {
    if (!this.undoStack.length) return;
    this.redoStack.push(JSON.stringify(this.lab));
    this._restore(this.undoStack.pop());
  }

  redo() {
    if (!this.redoStack.length) return;
    this.undoStack.push(JSON.stringify(this.lab));
    this._restore(this.redoStack.pop());
  }

  _restore(json) {
    const { revision, updated_at } = this.lab; // history never rewinds the saved revision
    this.lab = Object.assign(JSON.parse(json), { revision, updated_at });
    this.dirty = true;
    this.selection = this.selection.filter((id) => this.instance(id));
    this.emit('change');
    this.emit('selection');
  }

  // Selection: up to two instruments (two = measure between them).

  select(ids) {
    this.selection = ids.filter((id) => this.instance(id)).slice(-2);
    this.emit('selection');
  }

  toggleSelect(id) {
    const ids = this.selection.includes(id)
      ? this.selection.filter((s) => s !== id)
      : [...this.selection, id];
    this.select(ids);
  }

  // Instruments.

  nextInstanceId(definitionId) {
    const taken = new Set(this.lab.instruments.map((i) => i.id));
    let n = 1;
    while (taken.has(`${definitionId}_${n}`)) n += 1;
    return `${definitionId}_${n}`;
  }

  addInstance(definitionId, pose, id = null) {
    const definition = this.definition(definitionId);
    const instanceId = id && !this.instance(id) ? id : this.nextInstanceId(definitionId);
    const count = this.lab.instruments.filter((i) => i.definition_id === definitionId).length;
    const instance = {
      id: instanceId,
      definition_id: definitionId,
      name: count ? `${definition.name} ${count + 1}` : definition.name,
      pose: roundPose(pose),
      dimensions: null,
      color: null,
      state: 'idle',
      available: true,
      configuration: {},
    };
    this.mutate((lab) => lab.instruments.push(instance));
    this.select([instanceId]);
    return instance;
  }

  duplicate(id) {
    const source = this.instance(id);
    if (!source) return null;
    const dims = this.dimensions(source);
    const copy = JSON.parse(JSON.stringify(source));
    copy.id = this.nextInstanceId(source.definition_id);
    copy.name = `${source.name} copy`;
    copy.pose.x_mm += dims.width_mm + Math.max(this.lab.workspace.min_clearance_mm, 50);
    copy.pose = roundPose(copy.pose);
    this.mutate((lab) => lab.instruments.push(copy));
    this.select([copy.id]);
    return copy;
  }

  remove(ids) {
    if (!ids.length) return;
    this.mutate((lab) => {
      lab.instruments = lab.instruments.filter((i) => !ids.includes(i.id));
    });
    this.select([]);
  }

  // Set an instrument's pose; whatever stands on it moves (and turns) with it.
  setPose(id, pose) {
    const instance = this.instance(id);
    if (!instance) return;
    const start = { ...instance.pose };
    const next = roundPose(pose);
    const riders = this.riders(id);
    this.mutate(() => {
      const turn = (next.rotation_deg - start.rotation_deg) * Math.PI / 180;
      const c = Math.cos(turn), s = Math.sin(turn);
      const dz = next.z_mm - start.z_mm;
      for (const riderId of riders) {
        const r = this.instance(riderId);
        const dx = r.pose.x_mm - start.x_mm, dy = r.pose.y_mm - start.y_mm;
        r.pose = roundPose({
          x_mm: next.x_mm + dx * c - dy * s,
          y_mm: next.y_mm + dx * s + dy * c,
          z_mm: r.pose.z_mm + dz,
          rotation_deg: r.pose.rotation_deg + turn * 180 / Math.PI,
        });
      }
      instance.pose = next;
    });
  }

  // Instruments resting on `id`, directly or indirectly (from the server's validation).
  riders(id, seen = new Set()) {
    for (const rider of this.validation.supports?.[id] || []) {
      if (!seen.has(rider) && rider !== id) {
        seen.add(rider);
        this.riders(rider, seen);
      }
    }
    return [...seen];
  }
}

export function roundPose(pose) {
  const r = (v) => Math.round(v * 10) / 10;
  let rotation = ((pose.rotation_deg % 360) + 360) % 360;
  rotation = Math.round(rotation * 100) / 100;
  if (rotation >= 360) rotation = 0;
  return { x_mm: r(pose.x_mm), y_mm: r(pose.y_mm), z_mm: Math.max(0, r(pose.z_mm)), rotation_deg: rotation };
}
