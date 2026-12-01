// Side panels: instrument library (left), properties (right), validation issues (bottom).

export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
    else if (key === 'class') el.className = value;
    else if (key === 'dataset') Object.assign(el.dataset, value);
    else if (value === true) el.setAttribute(key, '');
    else el.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

const fmt = (v, digits = 0) => Number(v).toLocaleString('en-US', { maximumFractionDigits: digits });
const dimsText = (d) => `${fmt(d.width_mm)} × ${fmt(d.depth_mm)} × ${fmt(d.height_mm)} mm`;

// Library.

export class LibraryPanel {
  constructor(root, editor, { onAdd, onNewDefinition, onDeleteDefinition, onDragDefinition }) {
    this.root = root;
    this.editor = editor;
    this.handlers = { onAdd, onNewDefinition, onDeleteDefinition, onDragDefinition };
    this.filter = '';
    this.collapsed = new Set(['furniture']);
    editor.addEventListener('definitions', () => this.render());
  }

  render() {
    const categories = this.editor.meta?.categories || [];
    const query = this.filter.trim().toLowerCase();
    const matches = (d) => !query || [d.name, d.id, d.category, ...d.capabilities].join(' ').toLowerCase().includes(query);
    const search = h('input', {
      type: 'search', placeholder: 'Search instruments, capabilities', value: this.filter, class: 'search',
      oninput: (e) => { this.filter = e.target.value; this.render(); this.root.querySelector('.search').focus(); },
    });
    const groups = categories.map(({ id, label }) => {
      const items = [...this.editor.definitions.values()].filter((d) => d.category === id && matches(d));
      if (!items.length) return null;
      const open = query || !this.collapsed.has(id);
      return h('section', { class: 'lib-group' },
        h('button', {
          class: `lib-heading ${open ? 'open' : ''}`,
          onclick: () => { this.collapsed.has(id) ? this.collapsed.delete(id) : this.collapsed.add(id); this.render(); },
        }, h('span', { class: 'chevron' }, open ? '▾' : '▸'), label, h('span', { class: 'count' }, items.length)),
        open && h('ul', {}, items.map((d) => this.item(d))));
    });
    this.root.replaceChildren(
      h('div', { class: 'panel-title' }, 'Instrument library'),
      search,
      h('div', { class: 'hint' }, 'Drag onto the workspace, or click to place in free space.'),
      h('div', { class: 'lib-groups' }, groups),
      h('button', { class: 'btn wide', onclick: () => this.handlers.onNewDefinition() }, '+ New instrument definition'),
    );
  }

  item(d) {
    return h('li', {
      class: 'lib-item', draggable: 'true', title: `${d.description}\n${dimsText(d.dimensions)}`,
      dataset: { definitionId: d.id },
      ondragstart: (e) => {
        e.dataTransfer.setData('application/x-labsim-definition', d.id);
        e.dataTransfer.effectAllowed = 'copy';
        this.handlers.onDragDefinition(d.id);
      },
      ondragend: () => this.handlers.onDragDefinition(null),
      onclick: () => this.handlers.onAdd(d.id),
    },
    h('span', { class: 'swatch', style: `background:${d.color}` }),
    h('span', { class: 'lib-name' }, d.name, h('small', {}, dimsText(d.dimensions))),
    d.data_source === 'estimate' && h('span', { class: 'badge', title: 'Dimensions and times are estimates' }, 'est.'),
    !d.builtin && h('button', {
      class: 'icon-btn', title: 'Delete this custom definition',
      onclick: (e) => { e.stopPropagation(); this.handlers.onDeleteDefinition(d); },
    }, '×'));
  }
}

// Properties.

function numberField(label, value, onCommit, { step = 1, min, unit = 'mm', placeholder } = {}) {
  return h('label', { class: 'field' },
    h('span', {}, label),
    h('span', { class: 'input-unit' },
      h('input', {
        type: 'number', step, min, value: value ?? '', placeholder,
        onchange: (e) => {
          if (e.target.value === '') return onCommit(null);
          const v = Number(e.target.value);
          if (Number.isFinite(v)) onCommit(v);
        },
      }),
      h('em', {}, unit)));
}

function textField(label, value, onCommit, attrs = {}) {
  return h('label', { class: 'field' }, h('span', {}, label),
    h('input', { type: 'text', value, ...attrs, onchange: (e) => onCommit(e.target.value) }));
}

function chips(values) {
  return h('div', { class: 'chips' }, values.length ? values.map((v) => h('span', { class: 'chip' }, v)) : h('span', { class: 'muted' }, 'none'));
}

function row(label, value) {
  return h('div', { class: 'kv' }, h('span', {}, label), h('span', {}, value));
}

export class PropertiesPanel {
  constructor(root, editor, { onMeasure, onDelete, onDuplicate, onFocus }) {
    this.root = root;
    this.editor = editor;
    this.handlers = { onMeasure, onDelete, onDuplicate, onFocus };
    this.measurement = null;
    for (const type of ['selection', 'lab', 'change', 'definitions', 'saved']) {
      editor.addEventListener(type, () => this.render());
    }
    editor.addEventListener('pose', () => this.updatePose());
  }

  setMeasurement(measurement) {
    this.measurement = measurement;
    this.render();
  }

  render() {
    const { lab, selection } = this.editor;
    if (!lab) return this.root.replaceChildren();
    const view = selection.length === 2 ? this.measureView(selection)
      : selection.length === 1 ? this.instanceView(this.editor.instance(selection[0]))
      : this.labView(lab);
    return this.root.replaceChildren(...view.flat(Infinity).filter((n) => n instanceof Node));
  }

  // Cheap live update while dragging the gizmo.
  updatePose() {
    const instance = this.editor.instance(this.editor.selection[0]);
    if (!instance || this.editor.selection.length !== 1) return;
    for (const key of ['x_mm', 'y_mm', 'z_mm', 'rotation_deg']) {
      const input = this.root.querySelector(`[data-pose="${key}"] input`);
      if (input && document.activeElement !== input) input.value = instance.pose[key];
    }
  }

  labView(lab) {
    const ws = lab.workspace;
    const setWs = (key) => (v) => v !== null && v > 0 && this.editor.mutate((l) => { l.workspace[key] = v; });
    return [
      h('div', { class: 'panel-title' }, 'Lab'),
      textField('Name', lab.name, (v) => v.trim() && this.editor.mutate((l) => { l.name = v.trim(); })),
      h('label', { class: 'field' }, h('span', {}, 'Description'),
        h('textarea', { rows: 3, onchange: (e) => this.editor.mutate((l) => { l.description = e.target.value; }) }, lab.description)),
      h('div', { class: 'section-title' }, 'Workspace'),
      numberField('Width (x)', ws.width_mm, setWs('width_mm'), { step: 100, min: 100 }),
      numberField('Depth (y)', ws.depth_mm, setWs('depth_mm'), { step: 100, min: 100 }),
      numberField('Height (z)', ws.height_mm, setWs('height_mm'), { step: 100, min: 100 }),
      numberField('Snap grid', ws.grid_mm, setWs('grid_mm'), { step: 10, min: 1 }),
      numberField('Min. clearance', ws.min_clearance_mm,
        (v) => v !== null && v >= 0 && this.editor.mutate((l) => { l.workspace.min_clearance_mm = v; }), { step: 10, min: 0 }),
      h('div', { class: 'section-title' }, 'Info'),
      row('Instruments', lab.instruments.length),
      row('Revision', lab.revision),
      row('Saved', lab.updated_at ? new Date(lab.updated_at).toLocaleString() : '—'),
      row('Lab id', h('code', {}, lab.id)),
      h('p', { class: 'hint' }, 'Select an instrument to edit it. Shift-click a second one to measure between them.'),
    ];
  }

  instanceView(instance) {
    const definition = this.editor.definition(instance.definition_id);
    const dims = this.editor.dimensions(instance);
    const edit = (fn) => this.editor.mutate(() => fn(this.editor.instance(instance.id)));
    const setPose = (key) => (v) => v !== null && this.editor.setPose(instance.id, { ...instance.pose, [key]: v });
    const setDim = (key) => (v) => {
      if (v === null || v <= 0) return;
      edit((i) => { i.dimensions = { ...this.editor.dimensions(i), [key]: v }; });
    };
    const poseField = (label, key, opts) => {
      const field = numberField(label, instance.pose[key], setPose(key), opts);
      field.dataset.pose = key;
      return field;
    };
    const states = ['idle', 'busy', 'error', 'offline', 'maintenance'];
    return [
      h('div', { class: 'panel-title' }, instance.name,
        h('button', { class: 'icon-btn', title: 'Zoom to (double-click in view)', onclick: () => this.handlers.onFocus(instance.id) }, '⌖')),
      h('div', { class: 'subtitle' }, definition ? definition.name : `missing definition ${instance.definition_id}`),
      textField('Name', instance.name, (v) => v.trim() && edit((i) => { i.name = v.trim(); })),
      row('Id', h('code', {}, instance.id)),
      h('div', { class: 'section-title' }, 'Pose'),
      poseField('X', 'x_mm', { step: 10 }),
      poseField('Y', 'y_mm', { step: 10 }),
      poseField('Z (bottom)', 'z_mm', { step: 10, min: 0 }),
      poseField('Rotation', 'rotation_deg', { step: 15, unit: '°' }),
      h('div', { class: 'section-title' },
        'Dimensions', instance.dimensions && h('button', {
          class: 'link-btn', onclick: () => edit((i) => { i.dimensions = null; }),
        }, 'reset to definition')),
      numberField('Width', dims.width_mm, setDim('width_mm'), { step: 10, min: 1 }),
      numberField('Depth', dims.depth_mm, setDim('depth_mm'), { step: 10, min: 1 }),
      numberField('Height', dims.height_mm, setDim('height_mm'), { step: 10, min: 1 }),
      h('div', { class: 'section-title' }, 'Appearance and status'),
      h('label', { class: 'field' }, h('span', {}, 'Color'),
        h('span', { class: 'color-row' },
          h('input', { type: 'color', value: this.editor.color(instance), onchange: (e) => edit((i) => { i.color = e.target.value; }) }),
          instance.color && h('button', { class: 'link-btn', onclick: () => edit((i) => { i.color = null; }) }, 'default'))),
      h('label', { class: 'field' }, h('span', {}, 'State'),
        h('select', { onchange: (e) => edit((i) => { i.state = e.target.value; }) },
          states.map((s) => h('option', { value: s, selected: s === instance.state }, s)))),
      h('label', { class: 'field checkbox' },
        h('input', { type: 'checkbox', checked: instance.available, onchange: (e) => edit((i) => { i.available = e.target.checked; }) }),
        h('span', {}, 'Available for scheduling')),
      definition && this.definitionInfo(definition),
      h('div', { class: 'button-row' },
        h('button', { class: 'btn', onclick: () => this.handlers.onDuplicate(instance.id) }, 'Duplicate'),
        h('button', { class: 'btn danger', onclick: () => this.handlers.onDelete([instance.id]) }, 'Delete')),
    ];
  }

  definitionInfo(d) {
    const times = Object.entries(d.processing_time_estimates_s);
    const capacity = Object.entries(d.capacity);
    return h('div', { class: 'definition-info' },
      h('div', { class: 'section-title' }, 'Definition',
        d.data_source === 'estimate' && h('span', { class: 'badge', title: 'Values are estimates, not vendor specifications' }, 'estimated values')),
      row('Category', this.editor.meta.categories.find((c) => c.id === d.category)?.label || d.category),
      row('Size', dimsText(d.dimensions)),
      h('div', { class: 'kv-block' }, h('span', {}, 'Capabilities'), chips(d.capabilities)),
      h('div', { class: 'kv-block' }, h('span', {}, 'Operations'), chips(d.supported_operations)),
      capacity.length > 0 && row('Capacity', capacity.map(([k, v]) => `${k} ${fmt(v)}`).join(', ')),
      times.length > 0 && row('Typical times', times.map(([k, v]) => `${k} ${fmt(v)} s`).join(', ')),
      d.resource_requirements.length > 0 && row('Needs', d.resource_requirements.join(', ')),
      d.interfaces.length > 0 && row('Interfaces', d.interfaces.join(', ')),
      d.plr && h('div', { class: 'kv-block' }, h('span', {}, 'PyLabRobot'),
        h('code', { class: 'block' }, d.plr.frontend.split('.').pop(),
          d.plr.simulation_backend ? ` · sim: ${d.plr.simulation_backend.split('.').pop()}` : ' · no simulator yet')),
      d.description && h('p', { class: 'muted' }, d.description));
  }

  measureView([a, b]) {
    const A = this.editor.instance(a), B = this.editor.instance(b);
    const m = this.measurement;
    return [
      h('div', { class: 'panel-title' }, 'Measurement'),
      h('div', { class: 'subtitle' }, `${A.name} ↔ ${B.name}`),
      m ? [
        row('Clearance', `${fmt(m.clearance_mm, 1)} mm`),
        row('Horizontal gap', `${fmt(m.horizontal_clearance_mm, 1)} mm`),
        row('Vertical gap', `${fmt(m.vertical_gap_mm, 1)} mm`),
        row('Centre to centre', `${fmt(m.center_distance_mm, 1)} mm`),
        row('Required clearance', `${fmt(this.editor.lab.workspace.min_clearance_mm)} mm`),
      ] : h('p', { class: 'muted' }, 'Measuring…'),
      h('p', { class: 'hint' }, 'Clearance is the shortest gap between the two boxes. Shift-click to change the pair.'),
      h('div', { class: 'button-row' }, h('button', { class: 'btn', onclick: () => this.editor.select([]) }, 'Done')),
    ];
  }
}

// Validation issues.

export class IssuesPanel {
  constructor(root, editor) {
    this.root = root;
    this.editor = editor;
    editor.addEventListener('validation', () => this.render());
    editor.addEventListener('lab', () => this.render());
  }

  render() {
    const issues = this.editor.validation.issues || [];
    const errors = issues.filter((i) => i.severity === 'error').length;
    const warnings = issues.length - errors;
    const summary = !issues.length ? 'Layout valid: no collisions, everything inside the workspace'
      : [errors && `${errors} error${errors > 1 ? 's' : ''}`, warnings && `${warnings} warning${warnings > 1 ? 's' : ''}`].filter(Boolean).join(' · ');
    this.root.replaceChildren(
      h('div', { class: `issues-summary ${errors ? 'has-errors' : warnings ? 'has-warnings' : 'ok'}` }, summary),
      h('ul', { class: 'issues' }, issues.map((issue) => h('li', {
        class: `issue ${issue.severity}`, title: 'Select the instruments involved',
        onclick: () => this.editor.select(issue.instrument_ids),
      }, h('span', { class: 'sev' }, issue.severity === 'error' ? '●' : '▲'), h('span', { class: 'code' }, issue.code), issue.message))),
    );
  }
}
