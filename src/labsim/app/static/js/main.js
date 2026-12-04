// Workspace application: wires editor state, the 3D viewport, panels and the API together.

import { api } from './api.js';
import { Editor } from './editor.js';
import { ExperimentPanel, ExperimentState, OperationsTable, experimentApi, renderDiff } from './experiments.js';
import { h, IssuesPanel, LibraryPanel, PropertiesPanel } from './panels.js';
import { Viewport } from './viewport.js';
import { AssistantPanel } from './assistant.js';
import { ScheduleView } from './schedule.js';
import { SimPlayer } from './player.js';
import { RecordingLibrary } from './recordings.js';
import { SimulationView } from './simulation.js';
import { WhatIfView } from './whatif.js';
import { WorkflowView } from './workflow.js';
import { ExperimentMode } from './xpmode.js';
import { initTheme } from './theme.js';

const $ = (selector) => document.querySelector(selector);
const editor = new Editor();
let xp = null; // the Experiment mode (Protocol → Schedule → Run), created below

// Toasts.

function toast(message, kind = 'info') {
  const el = h('div', { class: `toast ${kind}` }, message);
  $('#toasts').append(el);
  setTimeout(() => el.remove(), kind === 'error' ? 7000 : 3500);
}

async function guarded(fn) {
  try {
    return await fn();
  } catch (error) {
    console.error(error);
    toast(error.message || String(error), 'error');
    return undefined;
  }
}

// Validation: every change is checked by the server (labsim.twin.validation).

let validateTimer = null;
let validationSeq = 0;
function scheduleValidation() {
  clearTimeout(validateTimer);
  validateTimer = setTimeout(async () => {
    const seq = ++validationSeq;
    const report = await guarded(() => api.validate(editor.lab));
    if (!report || seq !== validationSeq) return;
    editor.validation = report;
    viewport.setIssues(report.issues);
    editor.emit('validation');
  }, 120);
}

let measureSeq = 0;
async function updateMeasurement() {
  const seq = ++measureSeq;
  if (editor.selection.length !== 2) {
    viewport.clearMeasurement();
    return;
  }
  const [a, b] = editor.selection;
  const m = await guarded(() => api.measure(editor.lab, a, b));
  if (seq !== measureSeq) return;
  viewport.showMeasurement(m);
  properties.setMeasurement(m);
}

// Viewport and panels.

const viewport = new Viewport($('#viewport'), editor, {
  onDropDefinition: (definitionId, pose) => editor.addInstance(definitionId, pose),
  onStatus: (text) => { $('#cursor').textContent = text; },
});
window.labsim = { editor, viewport, api }; // handle for debugging and UI tests
initTheme($('#theme-toggle'), (theme) => viewport.setTheme(theme));

const library = new LibraryPanel($('#library'), editor, {
  onAdd: (definitionId) => guarded(async () => {
    const { pose } = await api.place(editor.lab, definitionId, null);
    if (!pose) return toast('No free floor space for that instrument. Enlarge the workspace or move things.', 'error');
    editor.addInstance(definitionId, pose);
  }),
  onDragDefinition: (definitionId) => { viewport.draggingDefinition = definitionId; },
  onNewDefinition: () => openDefinitionDialog(),
  onDeleteDefinition: (definition) => guarded(async () => {
    if (!confirm(`Delete the custom definition "${definition.name}"?`)) return;
    await api.deleteDefinition(definition.id);
    editor.setDefinitions(await api.definitions());
    toast(`Deleted ${definition.name}`);
  }),
});

const properties = new PropertiesPanel($('#properties'), editor, {
  onDelete: (ids) => editor.remove(ids),
  onDuplicate: (id) => editor.duplicate(id),
  onFocus: (id) => viewport.focus(id),
});
new IssuesPanel($('#issues'), editor);

editor.addEventListener('lab', () => {
  viewport.buildEnvironment();
  viewport.sync();
  viewport.frame('iso');
  viewport.setSnap($('#snap').checked);
  scheduleValidation();
  renderTitle();
});
editor.addEventListener('change', () => {
  viewport.buildEnvironment();
  viewport.sync();
  viewport.setSnap($('#snap').checked);
  scheduleValidation();
  updateMeasurement();
  renderTitle();
});
editor.addEventListener('selection', () => {
  viewport.sync();
  properties.setMeasurement(null);
  updateMeasurement();
  renderTitle();
});
editor.addEventListener('saved', renderTitle);

function renderTitle() {
  $('#save').classList.toggle('dirty', editor.dirty);
  $('#save').title = editor.dirty ? 'Unsaved changes (Ctrl+S)' : 'Saved';
  $('#undo').disabled = !editor.undoStack.length;
  $('#redo').disabled = !editor.redoStack.length;
  document.title = `${editor.dirty ? '• ' : ''}${editor.lab?.name || 'labsim'} · labsim workspace`;
}

// Labs.

async function refreshLabList(selectId) {
  const labs = await api.labs();
  const select = $('#lab-select');
  select.replaceChildren(...labs.map((l) => h('option', { value: l.id, selected: l.id === selectId }, `${l.name} (${l.instrument_count})`)));
  return labs;
}

function confirmDiscard() {
  return !editor.dirty || confirm('Discard unsaved changes to this lab?');
}

async function openLab(id) {
  const lab = await api.lab(id);
  editor.setLab(lab);
  localStorage.setItem('labsim.lastLab', id);
  await refreshLabList(id);
}

async function saveLab() {
  const result = await guarded(() => api.saveLab(editor.lab));
  if (!result) return;
  editor.markSaved(result.lab);
  await refreshLabList(editor.lab.id);
  const errors = result.validation.issues.filter((i) => i.severity === 'error').length;
  toast(errors ? `Saved (revision ${result.lab.revision}) with ${errors} layout error${errors > 1 ? 's' : ''}` : `Saved (revision ${result.lab.revision})`, errors ? 'warn' : 'info');
}

$('#lab-select').addEventListener('change', (e) => {
  if (!confirmDiscard()) {
    e.target.value = editor.lab.id;
    return;
  }
  guarded(() => openLab(e.target.value));
});
$('#save').addEventListener('click', saveLab);
$('#undo').addEventListener('click', () => editor.undo());
$('#redo').addEventListener('click', () => editor.redo());
$('#new-lab').addEventListener('click', () => {
  if (!confirmDiscard()) return;
  const form = $('#new-lab-form');
  form.reset();
  form.template.replaceChildren(...editor.meta.templates.map((t) => h('option', { value: t.id }, t.label)));
  $('#new-lab-dialog').showModal();
});
$('#new-lab-form').addEventListener('submit', (e) => {
  if (e.submitter?.value !== 'create') return;
  const form = e.target;
  guarded(async () => {
    const lab = await api.createLab(form.elements.namedItem('name').value.trim(), form.template.value);
    await openLab(lab.id);
    toast(`Created ${lab.name}`);
  });
});
$('#delete-lab').addEventListener('click', () => guarded(async () => {
  if (!confirm(`Delete the lab "${editor.lab.name}"? This cannot be undone.`)) return;
  await api.deleteLab(editor.lab.id);
  editor.dirty = false;
  const labs = await refreshLabList();
  if (labs.length) await openLab(labs[0].id);
  else await openLab((await api.createLab('New lab', 'blank')).id);
}));
$('#export').addEventListener('click', () => {
  if (editor.dirty) toast('Exporting the last saved version. Save first to include your changes.', 'warn');
  window.location.href = api.exportUrl(editor.lab.id);
});
$('#import').addEventListener('click', () => $('#import-file').click());
$('#import-file').addEventListener('change', (e) => guarded(async () => {
  const file = e.target.files[0];
  e.target.value = '';
  if (!file || !confirmDiscard()) return;
  const lab = await api.importLab(JSON.parse(await file.text()));
  editor.setDefinitions(await api.definitions());
  await openLab(lab.id);
  toast(`Imported ${lab.name} as a new lab`);
}));

// Tools.

function setMode(mode) {
  viewport.setMode(mode);
  $('#mode-translate').classList.toggle('active', mode === 'translate');
  $('#mode-rotate').classList.toggle('active', mode === 'rotate');
}
$('#mode-translate').addEventListener('click', () => setMode('translate'));
$('#mode-rotate').addEventListener('click', () => setMode('rotate'));
$('#snap').addEventListener('change', (e) => viewport.setSnap(e.target.checked));
$('#labels').addEventListener('change', (e) => viewport.setLabels(e.target.checked));
$('#view-iso').addEventListener('click', () => viewport.frame('iso'));
$('#view-top').addEventListener('click', () => viewport.frame('top'));
for (const [button, panel] of [['#toggle-left', 'left'], ['#toggle-right', 'right'], ['#toggle-bottom', 'bottom']]) {
  $(button).addEventListener('click', () => document.body.classList.toggle(`hide-${panel}`));
}

// Custom instrument definitions.

function openDefinitionDialog() {
  const form = $('#definition-form');
  form.reset();
  form.category.replaceChildren(...editor.meta.categories.map((c) => h('option', { value: c.id, selected: c.id === 'custom' }, c.label)));
  form.querySelector('.operations').replaceChildren(...editor.meta.operations.map((op) =>
    h('label', { class: 'check' }, h('input', { type: 'checkbox', name: 'operations', value: op }), op)));
  $('#definition-error').textContent = '';
  $('#definition-dialog').showModal();
}

$('#definition-form').addEventListener('submit', async (e) => {
  if (e.submitter?.value !== 'create') return;
  e.preventDefault();
  const form = e.target;
  const name = form.elements.namedItem('name').value.trim();
  const definition = {
    id: form.def_id.value.trim() || name.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 48),
    name,
    category: form.category.value,
    description: form.description.value,
    dimensions: { width_mm: Number(form.width.value), depth_mm: Number(form.depth.value), height_mm: Number(form.height.value) },
    color: form.color.value,
    capabilities: form.capabilities.value.split(',').map((s) => s.trim().toLowerCase()).filter(Boolean),
    supported_operations: [...form.querySelectorAll('input[name=operations]:checked')].map((i) => i.value),
    data_source: form.data_source.value,
  };
  try {
    const created = await api.createDefinition(definition);
    editor.setDefinitions(await api.definitions());
    $('#definition-dialog').close();
    toast(`Added ${created.name} to the library`);
  } catch (error) {
    $('#definition-error').textContent = error.message;
  }
});

// Keyboard.

window.addEventListener('keydown', (e) => {
  const typing = ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName);
  const mod = e.ctrlKey || e.metaKey;
  if (xp?.active) return; // the lab is not edited in the Experiment mode
  if (mod && e.key.toLowerCase() === 's') { e.preventDefault(); saveLab(); return; }
  if (typing) return;
  if (mod && e.key.toLowerCase() === 'z') { e.preventDefault(); e.shiftKey ? editor.redo() : editor.undo(); return; }
  if (mod && e.key.toLowerCase() === 'y') { e.preventDefault(); editor.redo(); return; }
  if (mod && e.key.toLowerCase() === 'd') { e.preventDefault(); if (editor.selection[0]) editor.duplicate(editor.selection[0]); return; }
  if (e.key === 'Delete' || e.key === 'Backspace') { editor.remove(editor.selection); return; }
  if (e.key === 'Escape') { editor.select([]); return; }
  if (e.key === 'w' || e.key === 'g') setMode('translate');
  if (e.key === 'e' || e.key === 'r') setMode('rotate');
  if (e.key === 'f' && editor.selection[0]) viewport.focus(editor.selection[0]);
});

window.addEventListener('beforeunload', (e) => {
  if (editor.dirty) e.preventDefault();
});

// Tabs (right: Lab / Experiment; bottom: Layout issues / Operations).

function showTab(group, name) {
  if (xp?.active && xp.showView(name)) return;
  const nav = document.querySelector(`.tabs[data-group="${group}"]`);
  for (const tab of nav.querySelectorAll('.tab')) tab.classList.toggle('active', tab.dataset.tab === name);
  for (const pane of nav.parentElement.querySelectorAll('.tab-body')) pane.hidden = pane.dataset.pane !== name;
  if (name === 'schedule') experiments.emit('plans');
  if (name === 'whatif') whatIf.show();
}
for (const nav of document.querySelectorAll('.tabs')) {
  nav.addEventListener('click', (e) => {
    const tab = e.target.closest('.tab');
    if (tab) showTab(nav.dataset.group, tab.dataset.tab);
  });
}

// Experiments (Experiment IR): state, panel, operations table.

const experiments = new ExperimentState();
window.labsim.experiments = experiments;

function confirmDiff(preview) {
  const dialog = $('#diff-dialog');
  dialog.querySelector('.diff-body').replaceChildren(...renderDiff(preview));
  dialog.returnValue = '';
  dialog.showModal();
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => resolve(dialog.returnValue === 'apply'), { once: true });
  });
}

function highlightForExperiment() {
  const x = experiments.experiment;
  const op = experiments.operation(experiments.selectedOp);
  const role = op && experiments.role(op.instrument);
  const sameLab = x && editor.lab && x.lab_id === editor.lab.id;
  viewport.setHighlight(sameLab && role?.assigned_instance ? [role.assigned_instance] : []);
}

const experimentPanel = new ExperimentPanel($('#experiment'), experiments, editor, {
  toast,
  guarded,
  onHighlight: (ids) => (ids.length ? viewport.setHighlight(ids) : highlightForExperiment()),
  onOpenLab: (labId) => {
    if (confirmDiscard()) guarded(() => openLab(labId));
  },
  confirmDiff,
});
new OperationsTable($('#operations'), experiments, editor);
new WorkflowView($('#workflow'), experiments, editor, {
  onAddOperation: () => experimentPanel.addOperation(),
});
new ScheduleView($('#schedule'), experiments, { guarded, toast });
const assistant = new AssistantPanel($('#assistant'), experiments, editor, {
  toast, guarded, confirmDiff,
  onSuggestObjective: (objective) => {
    const index = experiments.comparison?.plans.findIndex((p) => p.objective === objective) ?? -1;
    if (index >= 0) experiments.selectedPlan = index;
    showTab('bottom', 'schedule');
  },
  onScenario: async (scenarioId) => {
    whatIf.selected = scenarioId;
    whatIf.stale = true;
    showTab('bottom', 'whatif');
  },
});
window.labsim.assistant = assistant;
const player = new SimPlayer();
const recordingLibrary = new RecordingLibrary($('#recordings-dialog'), {
  toast, guarded,
  onOpen: async (recordingId) => {
    $('#recordings-dialog').close();
    showTab('bottom', 'simulation');
    await simulation.openRecording(recordingId);
  },
  onCompare: async (a, b) => {
    $('#recordings-dialog').close();
    showTab('bottom', 'whatif');
    await whatIf.compareRecordings(a, b);
  },
});
const simulation = new SimulationView($('#simulation'), experiments, editor, viewport, player, {
  toast, guarded,
  onOpenLab: (labId) => { if (confirmDiscard()) guarded(() => openLab(labId)); },
  onLibrary: () => recordingLibrary.open(),
});
$('#open-recordings').addEventListener('click', () => recordingLibrary.open());
const whatIf = new WhatIfView($('#whatif'), experiments, editor, {
  toast, guarded,
  onPlayback: async (recordingId) => {
    showTab('bottom', 'simulation');
    await simulation.openRecording(recordingId);
  },
});
window.labsim.library = recordingLibrary;
window.labsim.whatIf = whatIf;
window.labsim.simulation = simulation;
window.labsim.player = player;

// Live operation statuses for the operations table and the workflow graph.
function publishRunStatus() {
  const x = experiments.experiment;
  const s = player.run && player.events.length ? player.state() : null;
  experiments.runStatus = s && x && s.experimentId === x.id
    ? Object.fromEntries(Object.entries(s.operations).map(([id, o]) => [id, o.status])) : null;
  experiments.emit('runstatus');
}
player.addEventListener('state', publishRunStatus);
player.addEventListener('reset', publishRunStatus);

// Resizable bottom panel (the workflow graph needs room).
{
  const saved = Number(localStorage.getItem('labsim.bottomHeight'));
  if (saved) document.body.style.setProperty('--bottom', `${saved}px`);
  $('#bottom-resizer').addEventListener('pointerdown', (down) => {
    down.preventDefault();
    const start = down.clientY;
    const initial = $('.panel.bottom').getBoundingClientRect().height;
    document.body.classList.add('resizing');
    const move = (e) => {
      const height = Math.round(Math.min(window.innerHeight * 0.75, Math.max(90, initial + start - e.clientY)));
      document.body.style.setProperty('--bottom', `${height}px`);
      localStorage.setItem('labsim.bottomHeight', String(height));
    };
    const up = () => {
      document.body.classList.remove('resizing');
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
  });
}

experiments.addEventListener('selection', () => {
  if (experiments.selectedOp && !xp?.active) showTab('right', 'experiment');
  highlightForExperiment();
});
experiments.addEventListener('experiment', highlightForExperiment);
editor.addEventListener('lab', highlightForExperiment);
// The experiment is validated against the saved lab, so re-check after every save.
editor.addEventListener('saved', () => guarded(() => experiments.reload()));

$('#experiment-dialog form').addEventListener('submit', (e) => {
  if (e.submitter?.value !== 'create') return;
  const panel = e.target;
  guarded(async () => {
    const body = {
      name: panel.elements.namedItem('name').value.trim(),
      template: panel.template.value,
      lab_id: panel.bind.checked ? editor.lab?.id : null,
    };
    const view = await experimentApi.create(body);
    await experiments.refreshList();
    await experiments.load(view.experiment.id);
    showTab('right', 'experiment');
    toast(`Created ${view.experiment.name}`);
  });
});
$('#experiment-import-file').addEventListener('change', (e) => guarded(async () => {
  const file = e.target.files[0];
  e.target.value = '';
  if (!file) return;
  const view = await experimentApi.importExperiment(JSON.parse(await file.text()));
  await experiments.refreshList();
  await experiments.load(view.experiment.id);
  toast(`Imported ${view.experiment.name} as a new experiment`);
}));

// Experiment mode.

xp = new ExperimentMode({
  experiments, editor, viewport, player, simulation, whatIf, experimentPanel, toast, guarded, confirmDiff,
  openLab: (labId) => openLab(labId),
  restoreTabs: () => {
    for (const nav of document.querySelectorAll('.tabs')) showTab(nav.dataset.group, nav.querySelector('.tab.active')?.dataset.tab);
  },
});
window.labsim.xp = xp;
window.labsim.design = xp.design;
$('#mode-experiment').addEventListener('click', () => xp.setMode('experiment'));
$('#mode-lab').addEventListener('click', () => xp.setMode('lab'));
$('#xp-recordings').addEventListener('click', () => recordingLibrary.open());

// Start.

async function start() {
  const [meta, definitions] = await Promise.all([api.meta(), api.definitions()]);
  editor.meta = meta;
  editor.setDefinitions(definitions);
  const labs = await api.labs();
  const last = localStorage.getItem('labsim.lastLab');
  const id = labs.find((l) => l.id === last)?.id || labs[0]?.id || (await api.createLab('New lab', 'blank')).id;
  await openLab(id);
  await experiments.init();
  const lastExperiment = localStorage.getItem('labsim.lastExperiment');
  let pick = experiments.list.find((s) => s.id === lastExperiment);
  // First visit: an experiment that is ready to run, if there is one.
  for (const s of pick ? [] : experiments.list.slice(0, 10)) {
    const view = await experimentApi.get(s.id).catch(() => null);
    if (view && !view.validation.issues.some((i) => i.severity === 'error')) { pick = s; break; }
  }
  pick ||= experiments.list.find((s) => s.lab_id === editor.lab.id) || experiments.list[0];
  await experiments.load(pick?.id || null);
  await assistant.init().catch((e) => console.warn('assistant status unavailable', e));
  xp.setMode(localStorage.getItem('labsim.mode') === 'lab' ? 'lab' : 'experiment');
  document.body.classList.add('ready');
}

guarded(start);
