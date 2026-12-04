// Browser smoke test for the workspace UI. Starts the app on a new data directory under the
// system temp dir, drives headless Chrome through the main interactions, and exits non-zero on
// any failure.
//
//   cd tests/ui && npm install && npm test
//
// Env: CHROME (browser binary, default /usr/bin/google-chrome), LABSIM_PYTHON (default
// ../../.venv/bin/python), OUT (screenshot directory, default the data directory).
import puppeteer from 'puppeteer-core';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const PYTHON = process.env.LABSIM_PYTHON || path.resolve(here, '../../.venv/bin/python');
const CHROME = process.env.CHROME || '/usr/bin/google-chrome';
const PORT = 8790 + Math.floor(Math.random() * 100);
const URL = `http://127.0.0.1:${PORT}/`;
const DATA = fs.mkdtempSync(path.join(os.tmpdir(), 'labsim-ui-'));
const OUT = process.env.OUT || DATA;
fs.mkdirSync(OUT, { recursive: true });
// The app with a scripted assistant backend, so the assistant flow runs without API calls.
const server = spawn(PYTHON, [path.join(here, 'fake_ai_server.py'), String(PORT), DATA], { stdio: 'inherit' });
process.on('exit', () => server.kill());
for (let i = 0; ; i++) {
  try { if ((await fetch(`${URL}api/health`)).ok) break; } catch { /* not up yet */ }
  if (i > 100) throw new Error('server did not start');
  await new Promise((r) => setTimeout(r, 100));
}

const results = [];
const check = (name, ok, extra = '') => { results.push({ name, ok }); console.log(`${ok ? 'PASS' : 'FAIL'} ${name} ${extra}`); };

const browser = await puppeteer.launch({
  executablePath: CHROME, headless: 'new',
  args: ['--no-sandbox', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--window-size=1600,950'],
  defaultViewport: { width: 1600, height: 950 },
});
const page = await browser.newPage();
const errors = [];
page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
// 422 and 409 responses are expected where the test makes the server refuse a change (an invalid
// edit, saving a what-if scenario's run into the experiment).
page.on('console', (m) => { if (m.type() === 'error' && !/status of (422|409)/.test(m.text())) errors.push(`console: ${m.text()}`); });
page.on('dialog', (d) => d.accept());

// The app follows the system theme until the user picks one; the checks start from light.
await page.emulateMediaFeatures([{ name: 'prefers-color-scheme', value: 'light' }]);
await page.goto(URL, { waitUntil: 'networkidle0' });
await page.waitForSelector('body.ready', { timeout: 15000 });
await page.evaluate(() => new Promise((r) => setTimeout(r, 500)));
// The workspace opens in the Experiment mode; most checks below use the Lab layout mode (the
// Experiment mode has its own checks at the end).
const firstMode = await page.evaluate(() => ({ body: document.body.className, step: window.labsim.xp.step,
  experiment: window.labsim.experiments.experiment?.name, stageHasViewport: !!document.querySelector('.xp-stage #viewport') }));
await page.evaluate(() => window.labsim.xp.setMode('lab'));
const settle = (ms = 400) => page.evaluate((t) => new Promise((r) => setTimeout(r, t)), ms);

// Open the absorbance workcell.
await page.evaluate(async () => {
  const sel = document.querySelector('#lab-select');
  const opt = [...sel.options].find((o) => o.textContent.startsWith('Absorbance'));
  sel.value = opt.value;
  sel.dispatchEvent(new Event('change'));
});
await settle(800);
const labName = await page.evaluate(() => window.labsim.editor.lab.name);
check('opens a lab', labName === 'Absorbance assay workcell', labName);
check('renders instruments', await page.evaluate(() => window.labsim.viewport.objects.size) === 4);
check('library lists definitions', await page.$$eval('.lib-item', (els) => els.length) >= 15);
check('valid layout reported', (await page.$eval('.issues-summary', (e) => e.textContent)).startsWith('Layout valid'));
await page.screenshot({ path: `${OUT}/01-workcell.png` });

// Select by clicking in the 3D view.
const click = async (id, opts = {}) => {
  const p = await page.evaluate((i) => window.labsim.viewport.screenPosition(i), id);
  if (opts.shift) await page.keyboard.down('Shift');
  await page.mouse.click(p.x, p.y);
  if (opts.shift) await page.keyboard.up('Shift');
  await settle();
};
await page.evaluate(() => window.labsim.viewport.frame('top'));
await settle();
await click('plate_reader');
check('click selects instrument', JSON.stringify(await page.evaluate(() => window.labsim.editor.selection)) === '["plate_reader"]');
check('properties show it', (await page.$eval('#properties .panel-title', (e) => e.textContent)).includes('Plate reader'));

// Move with the gizmo: find the X arrow by hovering along the projected +x direction.
const startPose = await page.evaluate(() => ({ ...window.labsim.editor.instance('plate_reader').pose }));
const handle = await page.evaluate(() => {
  const { viewport } = window.labsim;
  const g = viewport.objects.get('plate_reader').group;
  const rect = viewport.renderer.domElement.getBoundingClientRect();
  const project = (x, y, z) => {
    const v = g.position.clone(); v.x += x; v.y += y; v.z += z; v.project(viewport.camera);
    return { x: rect.left + (v.x + 1) / 2 * rect.width, y: rect.top + (1 - v.y) / 2 * rect.height };
  };
  return { o: project(0, 0, 0), dx: project(100, 0, 0) };
});
let found = false;
const dir = { x: handle.dx.x - handle.o.x, y: handle.dx.y - handle.o.y };
const len = Math.hypot(dir.x, dir.y);
for (let t = 10; t < 200 && !found; t += 3) {
  const x = handle.o.x + dir.x / len * t, y = handle.o.y + dir.y / len * t;
  await page.mouse.move(x, y);
  found = await page.evaluate(() => window.labsim.viewport.gizmo.axis === 'X');
  if (found) {
    await page.mouse.down();
    for (let k = 1; k <= 10; k++) await page.mouse.move(x - 8 * k, y);
    await page.mouse.up();
  }
}
await settle(600);
const movedPose = await page.evaluate(() => ({ ...window.labsim.editor.instance('plate_reader').pose }));
check('gizmo drag moves along x', found && movedPose.x_mm < startPose.x_mm && movedPose.y_mm === startPose.y_mm,
  `${startPose.x_mm} -> ${movedPose.x_mm}`);
check('move snaps to grid', movedPose.x_mm % 50 === 0);
const issuesAfterMove = await page.evaluate(() => window.labsim.editor.validation.issues.map((i) => i.code));
check('moving into the heater-shaker is flagged', issuesAfterMove.includes('collision') || issuesAfterMove.includes('clearance'), issuesAfterMove.join(','));
await page.screenshot({ path: `${OUT}/02-moved.png` });

// Undo returns it.
await page.keyboard.down('Control'); await page.keyboard.press('z'); await page.keyboard.up('Control');
await settle();
check('undo restores pose', (await page.evaluate(() => window.labsim.editor.instance('plate_reader').pose.x_mm)) === startPose.x_mm);
await page.keyboard.down('Control'); await page.keyboard.press('y'); await page.keyboard.up('Control');
await settle();
check('redo re-applies', (await page.evaluate(() => window.labsim.editor.instance('plate_reader').pose.x_mm)) === movedPose.x_mm);
await page.keyboard.down('Control'); await page.keyboard.press('z'); await page.keyboard.up('Control');
await settle();

// Rotate through the properties panel.
await click('plate_reader');
const rot = await page.$('[data-pose="rotation_deg"] input');
await rot.click({ clickCount: 3 }); await rot.type('90'); await page.keyboard.press('Tab');
await settle();
check('rotation from panel', (await page.evaluate(() => window.labsim.editor.instance('plate_reader').pose.rotation_deg)) === 90);

// Change dimensions through the panel.
await page.evaluate(() => {
  const field = [...document.querySelectorAll('#properties .field')].find((f) => f.textContent.startsWith('Width'));
  const input = field.querySelector('input'); input.value = '600'; input.dispatchEvent(new Event('change'));
});
await settle();
check('dimension override', (await page.evaluate(() => window.labsim.editor.instance('plate_reader').dimensions?.width_mm)) === 600);

// Bench moves carry instruments standing on it (supports come from the server).
await settle(300);
const supports = await page.evaluate(() => window.labsim.editor.riders('bench_1').sort());
check('server reports what stands on the bench', JSON.stringify(supports) === '["heater_shaker","liquid_handler","plate_reader"]', JSON.stringify(supports));

// Moving the bench from the properties panel carries what stands on it; then undo.
await page.evaluate(() => window.labsim.editor.select(['bench_1']));
await settle();
const lhBefore = await page.evaluate(() => window.labsim.editor.instance('liquid_handler').pose.y_mm);
await page.evaluate(() => {
  const input = document.querySelector('[data-pose="y_mm"] input');
  input.value = '900'; input.dispatchEvent(new Event('change'));
});
await settle();
const lhAfter = await page.evaluate(() => window.labsim.editor.instance('liquid_handler').pose.y_mm);
check('moving a bench moves its instruments', lhAfter - lhBefore === 300, `${lhBefore} -> ${lhAfter}`);
await page.keyboard.down('Control'); await page.keyboard.press('z'); await page.keyboard.up('Control');
await settle();
check('undo puts bench and instruments back', (await page.evaluate(() => window.labsim.editor.instance('liquid_handler').pose.y_mm)) === lhBefore);

// Shift-click two instruments to measure.
await page.keyboard.press('Escape');
await click('liquid_handler');
await click('heater_shaker', { shift: true });
await settle(600);
const measureText = await page.$eval('#properties', (e) => e.textContent);
check('measurement panel', measureText.includes('Clearance') && measureText.includes('mm'), measureText.slice(0, 120));
await page.screenshot({ path: `${OUT}/03-measure.png` });

// Drag and drop from the library onto the floor.
await page.keyboard.press('Escape');
await page.evaluate(() => window.labsim.viewport.frame('iso'));
await settle();
// The incubation group is open by default; drag the CO2 incubator.
const dropped = await page.evaluate(async () => {
  const item = document.querySelector('.lib-item[data-definition-id="incubator_co2"]');
  if (!item) return 'no item';
  const canvas = window.labsim.viewport.renderer.domElement;
  const rect = canvas.getBoundingClientRect();
  const dt = new DataTransfer();
  item.dispatchEvent(new DragEvent('dragstart', { dataTransfer: dt, bubbles: true }));
  // Aim at the floor point (400, 2000).
  const p = window.labsim.viewport.objects.get('bench_1').group.position.clone();
  p.set(400, 2000, 0); p.project(window.labsim.viewport.camera);
  const x = rect.left + (p.x + 1) / 2 * rect.width, y = rect.top + (1 - p.y) / 2 * rect.height;
  canvas.dispatchEvent(new DragEvent('dragover', { dataTransfer: dt, clientX: x, clientY: y, bubbles: true, cancelable: true }));
  canvas.dispatchEvent(new DragEvent('drop', { dataTransfer: dt, clientX: x, clientY: y, bubbles: true, cancelable: true }));
  item.dispatchEvent(new DragEvent('dragend', { dataTransfer: dt, bubbles: true }));
  return 'ok';
});
await settle(600);
const added = await page.evaluate(() => window.labsim.editor.lab.instruments.at(-1));
check('drag-and-drop adds instrument', dropped === 'ok' && added.definition_id === 'incubator_co2' &&
  Math.abs(added.pose.x_mm - 400) <= 50 && Math.abs(added.pose.y_mm - 2000) <= 50 && added.pose.z_mm === 0,
  JSON.stringify(added.pose));

// Click-to-add places in free space without collisions.
await page.click('.lib-item[data-definition-id="plate_centrifuge"]');
await settle(800);
const auto = await page.evaluate(() => window.labsim.editor.lab.instruments.at(-1));
const autoIssues = await page.evaluate((id) => window.labsim.editor.validation.issues.filter((i) => i.instrument_ids.includes(id)).map((i) => i.code), auto.id);
check('click-to-add finds a free spot', auto.definition_id === 'plate_centrifuge' && autoIssues.length === 0, `${JSON.stringify(auto.pose)} ${autoIssues}`);

// Force a collision and see it reported and highlighted.
await page.evaluate((id) => window.labsim.editor.mutate((lab) => {
  const i = lab.instruments.find((x) => x.id === id); i.pose.x_mm = 1500; i.pose.y_mm = 600;
}), auto.id);
await settle(600);
const summary = await page.$eval('.issues-summary', (e) => e.textContent);
check('collision appears in issues panel', summary.includes('error'), summary);
const edgeColor = await page.evaluate((id) => window.labsim.viewport.objects.get(id).edges.material.color.getHex(), auto.id);
check('colliding instrument highlighted red', edgeColor === 0xc62828, edgeColor.toString(16));
await page.screenshot({ path: `${OUT}/04-collision.png` });
await page.keyboard.down('Control'); await page.keyboard.press('z'); await page.keyboard.up('Control');
await settle(500);

// Save and reload.
const rev = await page.evaluate(() => window.labsim.editor.lab.revision);
await page.keyboard.down('Control'); await page.keyboard.press('s'); await page.keyboard.up('Control');
await settle(800);
const saved = await page.evaluate(() => ({ rev: window.labsim.editor.lab.revision, dirty: window.labsim.editor.dirty, n: window.labsim.editor.lab.instruments.length, id: window.labsim.editor.lab.id }));
check('save increments revision', saved.rev === rev + 1 && !saved.dirty, JSON.stringify(saved));
await page.reload({ waitUntil: 'networkidle0' });
await page.waitForSelector('body.ready');
await settle(600);
const reloaded = await page.evaluate(() => ({ id: window.labsim.editor.lab.id, n: window.labsim.editor.lab.instruments.length, w: window.labsim.editor.instance('plate_reader').dimensions?.width_mm }));
check('reload restores saved lab', reloaded.id === saved.id && reloaded.n === saved.n && reloaded.w === 600, JSON.stringify(reloaded));

// Export, then import through the file input.
const exported = await page.evaluate(async (id) => (await fetch(`/api/labs/${id}/export`)).text(), saved.id);
fs.writeFileSync(`${OUT}/export.json`, exported);
const input = await page.$('#import-file');
await input.uploadFile(`${OUT}/export.json`);
await settle(1200);
const imported = await page.evaluate(() => ({ id: window.labsim.editor.lab.id, n: window.labsim.editor.lab.instruments.length }));
check('import creates a new lab with the same instruments', imported.id !== saved.id && imported.n === saved.n, JSON.stringify(imported));

// New lab from template through the dialog.
await page.click('#new-lab');
await page.waitForSelector('#new-lab-dialog[open]');
await page.evaluate(() => {
  const f = document.querySelector('#new-lab-form');
  f.elements.namedItem('name').value = 'UI test cell';
  f.template.value = 'cell_assay_cell';
});
await page.click('#new-lab-form button[value=create]');
await settle(1200);
const created = await page.evaluate(() => ({ name: window.labsim.editor.lab.name, n: window.labsim.editor.lab.instruments.length }));
check('new lab from template', created.name === 'UI test cell' && created.n === 8, JSON.stringify(created));
await page.screenshot({ path: `${OUT}/05-cell.png` });

// Drop onto the bench top: lands at z = 900.
await page.evaluate(() => window.labsim.viewport.frame('top'));
await settle();
await page.evaluate(async () => {
  const item = document.querySelector('.lib-item[data-definition-id="heater_shaker"]');
  const canvas = window.labsim.viewport.renderer.domElement;
  const rect = canvas.getBoundingClientRect();
  const dt = new DataTransfer();
  item.dispatchEvent(new DragEvent('dragstart', { dataTransfer: dt, bubbles: true }));
  const p = window.labsim.viewport.objects.get('bench_1').group.position.clone();
  p.set(2080, 1300, 900); p.project(window.labsim.viewport.camera);
  const x = rect.left + (p.x + 1) / 2 * rect.width, y = rect.top + (1 - p.y) / 2 * rect.height;
  canvas.dispatchEvent(new DragEvent('dragover', { dataTransfer: dt, clientX: x, clientY: y, bubbles: true, cancelable: true }));
  canvas.dispatchEvent(new DragEvent('drop', { dataTransfer: dt, clientX: x, clientY: y, bubbles: true, cancelable: true }));
});
await settle(600);
const onBench = await page.evaluate(() => window.labsim.editor.lab.instruments.at(-1));
check('drop on bench top sets z to bench height', onBench.definition_id === 'heater_shaker' && onBench.pose.z_mm === 900 && Math.abs(onBench.pose.x_mm - 2080) <= 50, JSON.stringify(onBench.pose));



// Custom definition through the dialog.
await page.evaluate(() => document.querySelector('.btn.wide').click());
await page.waitForSelector('#definition-dialog[open]');
const defName = `Acoustic dispenser ${Date.now() % 100000}`;
await page.type('#definition-form input[name=name]', defName);
await page.evaluate(() => {
  const f = document.querySelector('#definition-form');
  f.width.value = '700'; f.depth.value = '800'; f.height.value = '650';
  f.capabilities.value = 'acoustic_dispense, nanoliter';
  f.querySelector('input[value=dispense]').checked = true;
});
await page.click('#definition-form button[value=create]');
await settle(800);
const custom = await page.evaluate((n) => window.labsim.editor.definition(n.toLowerCase().replace(/[^a-z0-9]+/g, '_')), defName);
check('custom definition added', custom && custom.dimensions.width_mm === 700 && custom.capabilities.includes('nanoliter'));
check('custom definition in library', !!(await page.$(`.lib-item[data-definition-id="${custom?.id}"]`)));

// ---- Milestone 2: experiments (IR) ----
const X = () => page.evaluate(() => {
  const s = window.labsim.experiments;
  return { id: s.experiment?.id, name: s.experiment?.name, version: s.experiment?.version, lab: s.experiment?.lab_id,
    ops: s.experiment?.operations.length, codes: (s.validation?.issues || []).filter((i) => i.severity === 'error').map((i) => i.code) };
});
check('seeded experiments listed', (await page.evaluate(() => window.labsim.experiments.list.length)) >= 2);
await page.click('.tabs[data-group="right"] .tab[data-tab="experiment"]');
check('experiment tab opens', await page.$eval('#experiment', (e) => !e.hidden));
await page.evaluate(async () => {
  const s = window.labsim.experiments;
  await s.load(s.list.find((e) => e.template === 'fluorescence_incubation_assay').id);
});
await settle(500);
let x = await X();
check('fluorescence experiment flags missing wavelengths', x.codes.filter((c) => c === 'missing_parameter').length === 2 &&
  (await page.$$eval('#experiment .param.missing', (els) => els.length)) === 2, JSON.stringify(x.codes));

// Bind it to the open lab: roles are auto-assigned (robot arm moves plates, an incubator incubates).
await page.evaluate(() => [...document.querySelectorAll('#experiment .notice .link-btn')].find((b) => b.textContent.startsWith('Use'))?.click());
await settle(800);
x = await X();
const roles = await page.evaluate(() => Object.fromEntries(window.labsim.experiments.experiment.instruments.map((r) => [r.id, r.assigned_instance])));
check('binding to the open lab auto-assigns roles', x.lab === (await page.evaluate(() => window.labsim.editor.lab.id)) &&
  roles.plate_mover === 'robot_arm' && roles.incubator === 'incubator_1', JSON.stringify(roles));

// Fill in the wavelengths, review the diff, apply.
const before = x.version;
await page.evaluate(() => {
  for (const [label, value] of [['Excitation wavelength', '485'], ['Emission wavelength', '528']]) {
    const row = [...document.querySelectorAll('#experiment .param')].find((r) => r.textContent.startsWith(label));
    const input = row.querySelector('input'); input.value = value; input.dispatchEvent(new Event('change'));
  }
});
await settle();
await page.evaluate(() => [...document.querySelectorAll('#experiment button')].find((b) => b.textContent.startsWith('Review'))?.click());
await page.waitForSelector('#diff-dialog[open]');
const diffText = await page.$eval('#diff-dialog', (d) => d.textContent);
check('diff preview lists the changes', diffText.includes('excitation_nm') && diffText.includes('0 errors'), diffText.slice(0, 160));
await page.screenshot({ path: `${OUT}/06-diff.png` });
await page.click('#diff-dialog button[value=apply]');
await settle(900);
x = await X();
check('applied as a new version, now valid', x.version === before + 1 && x.codes.length === 0, JSON.stringify(x));

// Operations table: select the read step; the reader is highlighted in 3D.
await page.click('.tabs[data-group="bottom"] .tab[data-tab="operations"]');
await settle();
check('operations table lists every operation', (await page.$$eval('#operations tbody tr', (r) => r.length)) === x.ops);
await page.click('#operations tr[data-op="p1_read"]');
await settle(400);
const opTitle = await page.$eval('#experiment .panel-title', (e) => e.textContent);
const highlighted = await page.evaluate(() => [...window.labsim.viewport.highlighted]);
check('selecting an operation shows it and highlights its instrument', opTitle === 'Read fluorescence' &&
  JSON.stringify(highlighted) === '["plate_reader"]', `${opTitle} ${JSON.stringify(highlighted)}`);
await page.screenshot({ path: `${OUT}/07-operation.png` });

// Undo via history (a revert is a new version; nothing is lost).
await page.evaluate(() => [...document.querySelectorAll('#experiment .link-btn')].find((b) => b.textContent === '← experiment')?.click());
await settle();
await page.evaluate(() => [...document.querySelectorAll('#experiment .link-btn')].find((b) => b.textContent === 'undo last change')?.click());
await settle(900);
x = await X();
check('undo makes a new version with the old content', x.version === before + 2 && x.codes.includes('missing_parameter'), JSON.stringify(x));

// New experiment from the absorbance template, in the open lab.
await page.evaluate(() => [...document.querySelectorAll('#experiment .exp-header button')].find((b) => b.textContent === 'New')?.click());
await page.waitForSelector('#experiment-dialog[open]');
await page.evaluate(() => {
  const f = document.querySelector('#experiment-dialog form');
  f.elements.namedItem('name').value = 'UI absorbance';
  f.template.value = 'absorbance_standard_curve';
});
await page.click('#experiment-dialog button[value=create]');
await settle(1000);
x = await X();
check('new experiment from template', x.name === 'UI absorbance' && x.ops === 15 && x.version === 1, JSON.stringify(x));
await page.screenshot({ path: `${OUT}/08-absorbance.png` });

// ---- Milestone 3: workflow ----
// Taller bottom panel by dragging the resizer.
{
  const bar = await page.$('#bottom-resizer');
  const box = await bar.boundingBox();
  const heightBefore = await page.$eval('.panel.bottom', (e) => e.getBoundingClientRect().height);
  await page.mouse.move(box.x + 200, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(box.x + 200, box.y - 150, { steps: 5 });
  await page.mouse.up();
  const heightAfter = await page.$eval('.panel.bottom', (e) => e.getBoundingClientRect().height);
  check('bottom panel resizes', heightAfter - heightBefore > 100, `${heightBefore} -> ${heightAfter}`);
}
await page.click('.tabs[data-group="bottom"] .tab[data-tab="workflow"]');
await settle(400);
x = await X();
const wfText = await page.$eval('#workflow', (e) => e.textContent);
check('workflow graph shows every operation', (await page.$$eval('#workflow .wf-node', (n) => n.length)) === x.ops &&
  wfText.includes('makespan ≥') && (await page.$$eval('#workflow .wf-node.critical', (n) => n.length)) > 0, wfText.slice(0, 120));
await page.click('#workflow .wf-node[data-op="p1_read"]');
await settle(400);
const opPanel = await page.$eval('#experiment', (e) => e.textContent);
check('clicking a node shows its timing and occupancy', opPanel.includes('Earliest start') && opPanel.includes('Occupies'), opPanel.slice(0, 160));
await page.screenshot({ path: `${OUT}/09-workflow.png` });

// Edit an operation's duration through the editor and diff.
await page.evaluate(() => [...document.querySelectorAll('#experiment button')].find((b) => b.textContent === 'Edit')?.click());
await settle();
await page.evaluate(() => { const f = document.querySelector('#experiment form.op-edit'); f.duration.value = '120'; });
await page.evaluate(() => document.querySelector('#experiment form.op-edit button[type=submit]').click());
await page.waitForSelector('#diff-dialog[open]');
await page.click('#diff-dialog button[value=apply]');
await settle(900);
const edited = await page.evaluate(() => ({ v: window.labsim.experiments.experiment.version, d: window.labsim.experiments.operation('p1_read').estimated_duration_s, detached: window.labsim.experiments.experiment.protocol.detached, node: window.labsim.experiments.node('p1_read')?.duration_s }));
check('operation edit applied as a new version', edited.v === x.version + 1 && edited.d === 120 && edited.node === 120 && edited.detached, JSON.stringify(edited));

// A dependency cycle is refused with a message, and nothing is saved.
await page.evaluate(() => [...document.querySelectorAll('#experiment button')].find((b) => b.textContent === 'Edit')?.click());
await settle();
await page.evaluate(() => {
  const f = document.querySelector('#experiment form.op-edit');
  for (const o of f.dependencies.options) o.selected = o.value === 'p1_return';
  f.querySelector('button[type=submit]').click();
});
await settle(600);
const cycleError = await page.$eval('#experiment .error-text', (e) => e.textContent);
check('cycle refused in the editor', cycleError.includes('circle') && (await page.evaluate(() => window.labsim.experiments.experiment.version)) === edited.v, cycleError);
await page.evaluate(() => [...document.querySelectorAll('#experiment button')].find((b) => b.textContent === 'Cancel')?.click());

// Add an operation that reads plate 1 without waiting for anything: the workflow flags the race.
await page.evaluate(() => [...document.querySelectorAll('#workflow button')].find((b) => b.textContent.includes('Add operation'))?.click());
await page.waitForSelector('#operation-dialog[open]');
await page.evaluate(() => {
  const f = document.querySelector('#operation-dialog form');
  f.op_id.value = 'extra_read';
  f.type.value = 'detect'; f.type.dispatchEvent(new Event('change'));
  f.description.value = 'Extra read';
  f.instrument.value = 'reader';
  for (const o of f.dependencies.options) o.selected = false;
  f.duration.value = '30';
});
await page.click('#operation-dialog button[value=create]');
await page.waitForSelector('#diff-dialog[open]');
const addDiff = await page.$eval('#diff-dialog', (d) => d.textContent);
await page.click('#diff-dialog button[value=apply]');
await settle(1000);
const raceCodes = await page.evaluate(() => window.labsim.experiments.validation.issues.filter((i) => i.operation_ids.includes('extra_read')).map((i) => i.code));
const raceNode = await page.$eval('#workflow .wf-node[data-op="extra_read"]', (n) => n.getAttribute('class'));
check('added operation is checked by the workflow engine', addDiff.includes('extra_read') && raceCodes.includes('race') &&
  raceCodes.includes('labware_not_there') && raceNode.includes('error'), `${raceCodes} ${raceNode}`);
await page.screenshot({ path: `${OUT}/10-race.png` });

// ---- Milestone 4: scheduling ----
await page.click('.tabs[data-group="bottom"] .tab[data-tab="schedule"]');
await settle(600);
const planRows = await page.$$eval('#schedule table.plans tbody tr', (r) => r.map((tr) => tr.textContent));
check('schedule tab compares four objectives', planRows.length === 4 && planRows.some((t) => t.includes('recommended')), planRows.join(' | '));
const bars = await page.$$eval('#schedule .gantt-bar', (b) => b.length);
x = await X();
check('gantt shows every operation on instruments and plate lanes', bars >= x.ops && (await page.$$('#schedule .gantt .bound')).length === 1, `${bars} bars for ${x.ops} ops`);
await page.screenshot({ path: `${OUT}/11-schedule.png` });

await page.click('#schedule .gantt-bar[data-op="p2_add_buffer"]');
await settle(400);
const why = await page.$eval('#experiment', (e) => e.textContent);
check('clicking a bar explains its start time', why.includes('Why then') && why.includes('waited'), why.slice(why.indexOf('Why then'), why.indexOf('Why then') + 120));

// Store the first-come-first-served plan; then make it stale by editing a duration.
await page.evaluate(() => [...document.querySelectorAll('#schedule table.plans tbody tr')].find((tr) => tr.textContent.includes('First come'))?.click());
await settle(300);
const versionBefore = (await X()).version;
await page.evaluate(() => [...document.querySelectorAll('#schedule button')].find((b) => b.textContent === 'Store this schedule')?.click());
await settle(1200);
const stored = await page.evaluate(() => ({ v: window.labsim.experiments.experiment.version, s: window.labsim.experiments.experiment.schedule?.objective,
  codes: window.labsim.experiments.validation.issues.map((i) => i.code) }));
const storedText = await page.$eval('#schedule .plan-actions', (e) => e.textContent);
check('schedule stored as a new version', stored.v === versionBefore + 1 && stored.s === 'fifo' && !stored.codes.includes('schedule_stale') &&
  storedText.includes('Stored: First come'), `${JSON.stringify(stored)} ${storedText.slice(0, 80)}`);
check('selected objective survives the reload', (await page.$eval('#schedule table.plans tr.selected', (tr) => tr.textContent)).includes('First come'));
await page.evaluate(async () => {
  const s = window.labsim.experiments;
  await s.apply([{ type: 'update_operation', id: 'p1_read', fields: { estimated_duration_s: 200 } }]);
});
await settle(800);
const staleText = await page.$eval('#schedule .plan-actions', (e) => e.textContent);
check('editing the experiment marks the stored schedule out of date', staleText.includes('out of date') &&
  (await page.evaluate(() => window.labsim.experiments.validation.issues.some((i) => i.code === 'schedule_stale'))), staleText.slice(0, 100));

// ---- Milestone 5: assistant (scripted backend; see fake_ai_server.py) ----
await page.click('.tabs[data-group="right"] .tab[data-tab="assistant"]');
await settle(400);
check('assistant tab shows it is enabled', (await page.$eval('#assistant', (e) => e.textContent)).includes('Nothing changes until you accept'));
const ask = async (text) => {
  await page.evaluate((t) => { const a = document.querySelector('#assistant .ai-input'); a.value = t; a.dispatchEvent(new Event('input')); }, text);
  await page.evaluate(() => [...document.querySelectorAll('#assistant button')].find((b) => b.textContent === 'Send')?.click());
  await page.waitForFunction(() => !window.labsim.assistant.busy, { timeout: 20000 });
  await settle(500);
};
// New experiment from a description.
await page.evaluate(() => [...document.querySelectorAll('#assistant input[name=ai-scope]')][1].click());
await settle(300);
const experimentsBefore = await page.evaluate(() => window.labsim.experiments.list.length);
await ask('Fluorescence assay on two plates: 200 µL media, 50 µL reagent, incubate 24 h at 37 C.');
const card = await page.$eval('#assistant .ai-entry:last-child', (e) => e.textContent);
check('proposal shows questions and where each value came from', card.includes('I need from you') && card.includes('you said “two plates”')
  && card.includes('After this change: 2 errors'), card.slice(0, 200));
check('nothing is created before accepting', (await page.evaluate(() => window.labsim.experiments.list.length)) === experimentsBefore);
await page.screenshot({ path: `${OUT}/12-assistant-create.png` });
await page.evaluate(() => [...document.querySelectorAll('#assistant .ai-entry:last-child button')].find((b) => b.textContent === 'Create experiment')?.click());
await settle(1200);
const createdX = await page.evaluate(() => ({ name: window.labsim.experiments.experiment.name, n: window.labsim.experiments.list.length,
  plates: window.labsim.experiments.experiment.protocol.parameters.find((p) => p.name === 'plates') }));
check('accepting creates the experiment with user provenance', createdX.name === 'Fluorescence assay (assistant)' && createdX.n === experimentsBefore + 1
  && createdX.plates.source === 'user', JSON.stringify(createdX));

// Modify the current (absorbance) experiment by prompt, through the diff.
await page.evaluate(async () => {
  const s = window.labsim.experiments;
  await s.load(s.list.find((e) => e.name === 'UI absorbance').id);
});
await settle(500);
const vBefore = await page.evaluate(() => window.labsim.experiments.experiment.version);
await ask('Incubate for 10 minutes instead');
await page.evaluate(() => [...document.querySelectorAll('#assistant .ai-entry:last-child button')].find((b) => b.textContent.startsWith('Review'))?.click());
await page.waitForSelector('#diff-dialog[open]');
await page.click('#diff-dialog button[value=apply]');
await settle(1200);
const modified = await page.evaluate(() => ({ v: window.labsim.experiments.experiment.version,
  incubation: window.labsim.experiments.experiment.protocol.parameters.find((p) => p.name === 'incubation_min') }));
check('accepted modification becomes a new version', modified.v === vBefore + 1 && modified.incubation.value === 10 && modified.incubation.source === 'user', JSON.stringify(modified));
check('the entry is marked applied', (await page.$eval('#assistant .ai-entry:last-child', (e) => e.textContent)).includes(`Applied as version ${vBefore + 1}`));

// A question; the suggested objective opens the schedule tab.
await ask('What is the bottleneck?');
await page.evaluate(() => [...document.querySelectorAll('#assistant .ai-entry:last-child .link-btn')].find((b) => b.textContent.includes('Suggested scheduling objective'))?.click());
await settle(500);
const planShown = await page.evaluate(() => ({ tab: !document.querySelector('#schedule').hidden,
  objective: window.labsim.experiments.plan()?.objective }));
check('suggested objective is shown in the schedule tab', planShown.tab && planShown.objective === 'balance', JSON.stringify(planShown));
await page.screenshot({ path: `${OUT}/13-assistant-modify.png` });

// ---- Milestone 6: simulation engine ----
await page.evaluate(async () => {
  const s = window.labsim.experiments;
  await s.load(s.list.find((e) => e.name === 'Absorbance standard curve (simple_experiment)').id);
});
await page.click('.tabs[data-group="bottom"] .tab[data-tab="simulation"]');
await settle(500);
const simVersion = await page.evaluate(() => window.labsim.experiments.experiment.version);
await page.evaluate(() => {
  const sel = [...document.querySelectorAll('#simulation .sim-controls select')][1];
  sel.value = ''; sel.dispatchEvent(new Event('change'));            // as fast as possible
  [...document.querySelectorAll('#simulation .sim-controls select')][0].value = 'fifo';
  [...document.querySelectorAll('#simulation .sim-controls select')][0].dispatchEvent(new Event('change'));
});
await page.evaluate(() => [...document.querySelectorAll('#simulation button')].find((b) => /Start/.test(b.textContent))?.click());
await page.waitForFunction(() => window.labsim.player.latest.status === 'completed' && window.labsim.simulation.run?.status === 'completed', { timeout: 60000 });
await settle(400);
const sim = await page.evaluate(() => ({ s: window.labsim.player.latest, text: document.querySelector('#simulation').textContent,
  heatCells: document.querySelectorAll('#simulation .heat-cell').length }));
check('simulation runs to completion with the same time as the example', sim.s.makespan === 1336 && sim.s.ok === true && sim.text.includes('finished in 0:22:16'),
  `${sim.s.makespan} ${sim.s.ok}`);
check('no stray text in the simulation panel', !/\bfalse\b|\bnull\b|undefined/.test(sim.text), sim.text.slice(0, 200));
check('live state shows instruments, labware and reads', Object.keys(sim.s.instruments).length === 3 && sim.s.measurements.length === 2
  && sim.text.includes('column means') && sim.heatCells === 192, sim.text.slice(0, 120));
await page.screenshot({ path: `${OUT}/14-simulation.png` });
await page.evaluate(() => [...document.querySelectorAll('#simulation button')].find((b) => b.textContent === 'Save results to experiment')?.click());
await settle(1200);
const savedX = await page.evaluate(() => ({ v: window.labsim.experiments.experiment.version, status: window.labsim.experiments.experiment.status,
  kinds: [...new Set(window.labsim.experiments.experiment.results.outputs.map((o) => o.kind))] }));
check('results saved as a new version, marked simulated', savedX.v === simVersion + 1 && savedX.status === 'simulated' && savedX.kinds.join() === 'simulated', JSON.stringify(savedX));

// A real-time run can be paused, resumed and stopped.
await page.evaluate(() => {
  const sel = [...document.querySelectorAll('#simulation .sim-controls select')][1];
  sel.value = '1'; sel.dispatchEvent(new Event('change'));
});
await page.evaluate(() => [...document.querySelectorAll('#simulation button')].find((b) => /Start|Run again/.test(b.textContent))?.click());
await page.waitForFunction(() => window.labsim.player.latest.status === 'running', { timeout: 30000 });
await settle(800);
await page.evaluate(() => [...document.querySelectorAll('#simulation button')].find((b) => b.textContent === 'Pause')?.click());
await page.waitForFunction(() => window.labsim.player.latest.status === 'paused', { timeout: 10000 });
const pausedAt = await page.evaluate(() => window.labsim.player.latest.t);
await settle(1200);
const stillAt = await page.evaluate(() => window.labsim.player.latest.t);
check('paused run does not advance', stillAt === pausedAt, `${pausedAt} -> ${stillAt}`);
await page.evaluate(() => [...document.querySelectorAll('#simulation button')].find((b) => b.textContent === 'Resume')?.click());
await page.waitForFunction(() => window.labsim.player.latest.status === 'running', { timeout: 10000 });
await page.evaluate(() => [...document.querySelectorAll('#simulation button')].find((b) => b.textContent === 'Stop')?.click());
await page.waitForFunction(() => window.labsim.player.latest.status === 'stopped', { timeout: 10000 });
await page.waitForFunction(() => window.labsim.simulation.runs.length >= 2 && !window.labsim.player.live, { timeout: 10000 }).catch(() => {});
check('stopped run is listed', (await page.evaluate(() => window.labsim.simulation.runs.length)) >= 2);

// ---- Milestone 7: visual simulation ----
// Re-open the completed run (first in the list) and show it in 3D: its lab must be open.
await page.evaluate(async () => {
  const sim = window.labsim.simulation;
  await sim.refreshRuns();
  await sim.view(sim.runs.find((r) => r.status === 'completed').id);
});
await settle(600);
check('HUD offers to open the run\'s lab', (await page.$eval('.sim-hud', (e) => e.textContent)).includes('Show in 3D'));
await page.evaluate(() => [...document.querySelectorAll('.sim-hud button')].find((b) => b.textContent.startsWith('Show in 3D'))?.click());
await page.waitForFunction(() => window.labsim.editor.lab?.name === 'Absorbance assay workcell', { timeout: 10000 });
await settle(800);
const P = (f, ...args) => page.evaluate(f, ...args);
const times = await P(() => {
  const ev = window.labsim.player.events;
  const incubating = ev.find((e) => e.type === 'operation.started' && e.data.op === 'p1_incubate').t + 60;
  const moving = ev.find((e) => e.type === 'labware.moving' && e.data.op === 'p1_load_incubation');
  const moved = ev.find((e) => e.type === 'labware.moved' && e.data.op === 'p1_load_incubation');
  return { incubating, mid: (moving.t + moved.t) / 2, end: window.labsim.player.end };
});
const where = (t) => P((time) => {
  const { player, viewport } = window.labsim;
  player.pause(); player.setTime(time);
  const plate = viewport.simLabware.get('assay1')?.group.position;
  const hs = viewport.objects.get('heater_shaker').group.position, lh = viewport.objects.get('liquid_handler').group.position;
  const instHS = window.labsim.editor.dimensions(window.labsim.editor.instance('heater_shaker'));
  const instLH = window.labsim.editor.dimensions(window.labsim.editor.instance('liquid_handler'));
  return { plate: plate && { x: plate.x, y: plate.y, z: plate.z }, hs: { x: hs.x, y: hs.y, top: hs.z + instHS.height_mm },
    lh: { x: lh.x, top: lh.z + instLH.height_mm }, busy: [...viewport.simBusy.keys()], label: document.querySelector('.instrument-label.sim-busy')?.textContent || '',
    labware: viewport.simLabware.size };
}, t);
const inc = await where(times.incubating);
check('plates appear in 3D on their instruments', inc.labware >= 4, String(inc.labware));
check('during incubation the plate sits on the heater-shaker, which is busy', inc.plate && Math.abs(inc.plate.x - inc.hs.x) < 80 && Math.abs(inc.plate.y - inc.hs.y) < 80
  && inc.busy.includes('heater_shaker') && inc.label.includes('Incubate'), JSON.stringify(inc));
await page.screenshot({ path: `${OUT}/15-visual-incubation.png` });
const mid = await where(times.mid);
check('mid-move the plate is between the instruments, lifted', mid.plate && mid.plate.x > Math.min(mid.lh.x, mid.hs.x) && mid.plate.x < Math.max(mid.lh.x, mid.hs.x) + 100
  && mid.plate.z > (mid.hs.top + mid.lh.top) / 2 + 100, JSON.stringify(mid));  // lifted above the straight line between the two tops
await page.screenshot({ path: `${OUT}/16-visual-move.png` });
await where(times.incubating);
await page.click('.tabs[data-group="bottom"] .tab[data-tab="workflow"]');
await settle(400);
check('workflow graph shows live status', (await page.$eval('#workflow .wf-node[data-op="p1_incubate"]', (n) => n.getAttribute('class'))).includes('run-running')
  && (await page.$eval('#workflow .wf-node[data-op="p1_add_buffer"]', (n) => n.getAttribute('class'))).includes('run-done'));
await page.click('.tabs[data-group="bottom"] .tab[data-tab="operations"]');
await settle(300);
check('operations table shows run status', (await page.$eval('#operations tr[data-op="p1_incubate"]', (r) => r.textContent)).includes('running'));
await page.click('.tabs[data-group="bottom"] .tab[data-tab="simulation"]');
await settle(300);
// Playback moves time forward; at the end everything is done.
await P(() => { window.labsim.player.setTime(0); window.labsim.player.play(3600); });
await settle(700);
const playedTo = await P(() => window.labsim.player.t);
check('playback advances simulated time', playedTo > 300 && playedTo <= times.end, String(playedTo));
await page.waitForFunction(() => !window.labsim.player.playing, { timeout: 10000 });
check('playback ends with every operation done', await P(() => Object.values(window.labsim.player.state().operations).every((o) => o.status === 'done')));
// The as-run Gantt links to the operation and the instrument.
await page.evaluate(() => document.querySelector('#simulation .sim-gantt .gantt-bar[data-op="p2_read"]')?.dispatchEvent(new MouseEvent('click', { bubbles: true })));
await settle(400);
check('clicking an as-run bar selects that operation', (await P(() => window.labsim.experiments.selectedOp)) === 'p2_read');
await page.screenshot({ path: `${OUT}/17-visual-gantt.png` });

// ---- Milestone 8: recording ----
// A live run shows that it is being recorded.
await page.evaluate(() => {
  const sel = [...document.querySelectorAll('#simulation .sim-controls select')][1];
  sel.value = '1'; sel.dispatchEvent(new Event('change'));
});
await page.evaluate(() => [...document.querySelectorAll('#simulation button')].find((b) => /Start|Run again/.test(b.textContent))?.click());
await page.waitForFunction(() => window.labsim.player.latest.status === 'running', { timeout: 30000 });
await settle(500);
check('a running session shows it is recording', (await page.$eval('.sim-hud', (e) => e.textContent)).includes('Recording')
  && !!(await page.$('#simulation .sim-status .rec')));
await page.evaluate(() => [...document.querySelectorAll('#simulation button')].find((b) => b.textContent === 'Stop')?.click());
await page.waitForFunction(() => !window.labsim.player.live && window.labsim.player.run?.status === 'stopped', { timeout: 15000 });
await settle(500);
check('finished run links to its recording', (await page.$eval('#simulation .sim-status', (e) => e.textContent)).includes('export .labrec'));

// The library lists every session; rename, verify, open.
await page.click('#open-recordings');
await page.waitForSelector('#recordings-dialog[open] table.recordings');
const recs = await P(() => window.labsim.library.items.map((r) => ({ id: r.recording_id, status: r.status, sealed: r.sealed, events: r.events })));
check('library lists every recorded session, sealed', recs.length >= 3 && recs.every((r) => r.sealed) && recs.some((r) => r.status === 'stopped'), JSON.stringify(recs));
const target = recs.find((r) => r.status === 'completed');
await page.evaluate((id) => {
  const input = document.querySelector(`#recordings-dialog tr[data-recording="${id}"] .rec-name`);
  input.value = 'Calibration run A'; input.dispatchEvent(new Event('change'));
}, target.id);
await settle(800);
check('renaming works without touching the recording', (await P(() => window.labsim.library.items.find((r) => r.name === 'Calibration run A')?.recording_id)) === target.id);
await page.evaluate((id) => [...document.querySelectorAll(`#recordings-dialog tr[data-recording="${id}"] button`)].find((b) => b.textContent === 'Verify')?.click(), target.id);
await settle(1000);
check('integrity verification passes', (await page.$eval('#recordings-dialog', (d) => d.textContent)).includes('Integrity verified'));
await page.screenshot({ path: `${OUT}/18-library.png` });
await page.evaluate((id) => [...document.querySelectorAll(`#recordings-dialog tr[data-recording="${id}"] button`)].find((b) => b.textContent === 'Open')?.click(), target.id);
await page.waitForFunction((id) => window.labsim.player.run?.recording_id === id, { timeout: 15000 }, target.id);
await settle(600);
const opened = await P(() => ({ events: window.labsim.player.source?.timeline.events, end: window.labsim.player.end, dialog: document.querySelector('#recordings-dialog').open,
  tab: !document.querySelector('#simulation').hidden }));
check('opening a recording plays it back in the simulation view', opened.events === target.events && opened.end > 0 && !opened.dialog && opened.tab, JSON.stringify(opened));

// ---- Milestone 9: playback ----
const pbStart = await P(async (rid) => {
  const p = window.labsim.player;
  const ctx = p.source.context;
  return {
    banner: document.querySelector('.pb-banner')?.hidden === false ? document.querySelector('.pb-banner').textContent : '',
    readOnly: !!window.labsim.viewport.readOnly,
    shown: [...window.labsim.viewport.objects.keys()].sort().join(),
    recorded: ctx.layout.instruments.map((i) => i.id).sort().join(),
    windowed: p.events.length < p.source.timeline.events, requests: p.source.requests,
    t: p.t, seq: p.seq, atZero: p.events.filter((e) => e.t === 0).length, // opens at 0:00 with what happens at 0:00
    runs: (await (await fetch('/api/runs')).json()).length,
    versions: (await (await fetch(`/api/experiments/${ctx.metadata.experiment_id}/history`)).json()).length,
    lanes: document.querySelectorAll('#simulation .pb-label').length,
    bars: document.querySelectorAll('#simulation .pb-bar').length,
    markers: document.querySelectorAll('#simulation .pb-marker').length,
    speeds: [...document.querySelectorAll('#simulation .pb-transport select option')].map((o) => Number(o.value)),
  };
}, target.id);
check('playback is clearly marked and read-only', pbStart.banner.includes('PLAYBACK') && pbStart.banner.includes('read-only') && pbStart.readOnly, pbStart.banner);
check('3D shows the lab layout from the recording', pbStart.shown === pbStart.recorded && pbStart.shown.length > 0, `${pbStart.shown} vs ${pbStart.recorded}`);
check('playback loads windows of events, not the whole recording', pbStart.windowed && pbStart.requests >= 1 && pbStart.t === 0 && pbStart.seq === pbStart.atZero, JSON.stringify(pbStart));
check('timeline has lanes, operation bars and event markers', pbStart.lanes >= 3 + 2 && pbStart.bars >= 20 && pbStart.markers >= 3, JSON.stringify(pbStart));
check('playback speeds from 0.25x to 100x', [0.25, 0.5, 1, 2, 5, 10, 100].every((v) => pbStart.speeds.includes(v)), pbStart.speeds.join());
await page.screenshot({ path: `${OUT}/19-playback.png` });

// Determinism in the browser: the windowed player shows exactly the state a full replay gives.
const det = await P(async (rid) => {
  const { applyEvent, emptyState } = await import('/static/js/player.js');
  const all = await (await fetch(`/api/recordings/${rid}/events`)).json();
  const p = window.labsim.player;
  const canon = (s) => JSON.stringify({
    status: s.status, labware: s.labware, events: s.events, measurements: s.measurements.length, ok: s.ok ?? null,
    moving: Object.fromEntries(Object.entries(s.moving).map(([k, m]) => [k, [m.from, m.to, m.op, m.start]])),
    ops: Object.fromEntries(Object.entries(s.operations).map(([k, o]) => [k, [o.status, o.start ?? null, o.end ?? null]])),
    inst: Object.fromEntries(Object.entries(s.instruments).map(([k, i]) => [k, [i.state, i.op ?? null, i.commands]])),
  });
  const wait = async () => { for (let i = 0; i < 100 && !p.covers(p.t, p.cap); i++) await new Promise((r) => setTimeout(r, 30)); };
  const bad = [];
  const times = [0, 0.1, 44.2, 300, 615, 615.5, 700, 999, 1300, 1335.9, p.end, 650, 20, 1200];
  const before = p.source.requests;
  for (const t of times) {
    p.setTime(t);
    await wait();
    const full = emptyState();
    for (const e of all) { if (e.t > t + 1e-9) break; applyEvent(full, e); }
    if (canon(p.state()) !== canon(full)) bad.push(t);
  }
  // Event by event, both ways.
  p.setTime(600);
  await wait();
  for (let k = 0; k < 15; k++) {
    const e = await p.stepEvent(k < 10 ? 1 : -1);
    const full = emptyState();
    for (const x of all) { if (x.seq > e.seq) break; applyEvent(full, x); }
    if (canon(p.state()) !== canon(full)) bad.push(`seq ${e.seq}`);
  }
  return { bad, refetched: p.source.requests - before, total: all.length };
}, target.id);
check('windowed playback reconstructs exactly the replayed state (times and events)', det.bad.length === 0 && det.refetched >= 2, JSON.stringify(det));

// Transport controls.
const tr = await P(async () => {
  const p = window.labsim.player;
  const click = (title) => [...document.querySelectorAll('#simulation .pb-transport button')].find((b) => b.title.startsWith(title)).click();
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const out = {};
  click('Stop'); await sleep(100);
  out.stop = [p.t, p.seq];
  click('Next event'); await sleep(200); click('Next event'); await sleep(200);
  out.next2 = p.seq;
  click('Previous event'); await sleep(200);
  out.prev = p.seq;
  click('Next operation'); await sleep(200);
  out.nextOp = p.t;
  out.firstBoundary = p.boundaries().find((b) => b > 0);
  click('Next operation'); await sleep(100);
  out.nextOp2 = p.t;
  click('Previous operation'); await sleep(100);
  out.prevOp = p.t;
  click('Jump to the end'); await sleep(300);
  out.end = [p.t, p.end, p.seq, p.lastSeq];
  click('Jump to the start'); await sleep(300);
  out.start = p.t;
  const seek = document.querySelector('#simulation .pb-seek');
  seek.value = '0:10:15';
  seek.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  await sleep(300);
  out.seek = p.t;
  const speed = document.querySelector('#simulation .pb-transport select');
  speed.value = '100'; speed.dispatchEvent(new Event('change'));
  click('Play'); await sleep(1200);
  out.playing = p.playing;
  click('Pause'); const pausedAt = p.t; await sleep(400);
  out.played = [pausedAt, p.t, p.playSpeed];
  click('Restart'); await sleep(300);
  out.restart = [p.playing, p.t < 100];
  click('Pause');
  return out;
});
check('stop returns to before the first event', tr.stop[0] === 0 && tr.stop[1] === 0, JSON.stringify(tr.stop));
check('step forward and back by event', tr.next2 === 2 && tr.prev === 1, JSON.stringify(tr));
check('step by operation start/end', tr.nextOp === tr.firstBoundary && tr.nextOp2 > tr.nextOp && tr.prevOp === tr.nextOp, JSON.stringify(tr));
check('jump to end and start', tr.end[0] === tr.end[1] && tr.end[2] === tr.end[3] && tr.start === 0, JSON.stringify(tr.end));
check('seek to a typed time', tr.seek === 615, String(tr.seek));
check('play at 100x advances, pause holds, restart plays from the start', tr.playing && tr.played[0] > 615 + 50 && tr.played[0] === tr.played[1] && tr.played[2] === 100 && tr.restart[0] && tr.restart[1], JSON.stringify(tr));

// Timeline interaction: an operation bar, an event marker, and the background.
const tlClick = await P(async () => {
  const p = window.labsim.player;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const bar = document.querySelector('#simulation .pb-bar[data-op="p1_read"]');
  bar.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  await sleep(300);
  const op = p.source.timeline.operations.find((o) => o.id === 'p1_read');
  const out = { opT: p.t, opStart: op.start_s, highlighted: [...window.labsim.viewport.highlighted], details: document.querySelector('#simulation .pb-details')?.textContent || '',
    selectedBar: !!document.querySelector('#simulation .pb-bar.selected[data-op="p1_read"]') };
  const m = p.source.timeline.markers.find((x) => x.type === 'measurement');
  document.querySelector(`#simulation .pb-marker[data-seq="${m.seq}"]`).dispatchEvent(new MouseEvent('click', { bubbles: true }));
  await sleep(300);
  out.marker = [p.t, m.t, p.seq, m.seq];
  out.markerDetails = document.querySelector('#simulation .pb-details')?.textContent || '';
  const svg = document.querySelector('#simulation .pb-svg');
  const r = svg.getBoundingClientRect();
  const x = r.left + window.labsim.simulation.timeline.pps * 300;
  svg.dispatchEvent(new MouseEvent('click', { bubbles: true, clientX: x, clientY: r.top + 10 }));
  await sleep(200);
  out.bg = p.t;
  return out;
});
check('selecting an operation seeks to it, highlights its instrument in 3D and shows details',
  tlClick.opT === tlClick.opStart && tlClick.highlighted.includes('plate_reader') && tlClick.details.includes('p1_read') && tlClick.details.includes('Ran') && tlClick.selectedBar,
  JSON.stringify(tlClick).slice(0, 300));
check('selecting an event marker seeks to that event and shows it', tlClick.marker[0] === tlClick.marker[1] && tlClick.marker[2] === tlClick.marker[3] && tlClick.markerDetails.includes('measurement'), JSON.stringify(tlClick.marker));
check('clicking the timeline seeks there', Math.abs(tlClick.bg - 300) < 2, String(tlClick.bg));
await page.screenshot({ path: `${OUT}/20-playback-selection.png` });

// Keyboard: arrows step by event.
await page.evaluate(() => document.activeElement?.blur());
const seqBefore = await P(() => window.labsim.player.seq);
await page.keyboard.press('ArrowRight');
await settle(300);
check('arrow keys step by event', (await P(() => window.labsim.player.seq)) === seqBefore + 1);

// The recorded lab stays in 3D even when the editor opens another lab; exiting restores the editor's.
await page.evaluate(() => {
  const sel = document.querySelector('#lab-select');
  const opt = [...sel.options].find((o) => !o.textContent.startsWith('Absorbance'));
  sel.value = opt.value; sel.dispatchEvent(new Event('change'));
});
await settle(1000);
const pbOther = await P(async () => ({
  shown: [...window.labsim.viewport.objects.keys()].sort().join(),
  recorded: window.labsim.player.source.context.layout.instruments.map((i) => i.id).sort().join(),
  editorLab: window.labsim.editor.lab.instruments.map((i) => i.id).sort().join(),
  runs: (await (await fetch('/api/runs')).json()).length,
  versions: (await (await fetch(`/api/experiments/${window.labsim.player.source.context.metadata.experiment_id}/history`)).json()).length,
}));
check('the recorded lab stays shown when the editor switches labs', pbOther.shown === pbOther.recorded && pbOther.editorLab !== pbOther.recorded, JSON.stringify(pbOther));
check('playback never started a run or changed the experiment', pbOther.runs === pbStart.runs && pbOther.versions === pbStart.versions, JSON.stringify([pbStart.runs, pbOther.runs, pbStart.versions, pbOther.versions]));
await page.evaluate(() => [...document.querySelectorAll('.pb-banner button')].find((b) => b.textContent === 'Exit playback').click());
await settle(600);
const pbExit = await P(() => ({ banner: document.querySelector('.pb-banner').hidden, readOnly: !!window.labsim.viewport.readOnly, source: !!window.labsim.player.source,
  shown: [...window.labsim.viewport.objects.keys()].sort().join(), editorLab: window.labsim.editor.lab.instruments.map((i) => i.id).sort().join() }));
check('exiting playback restores the editor lab', pbExit.banner && !pbExit.readOnly && !pbExit.source && pbExit.shown === pbExit.editorLab, JSON.stringify(pbExit));

// Export, delete, import: the recording comes back, with its name.
const stoppedRec = recs.find((r) => r.status === 'stopped');
const roundTrip = await P(async (id) => {
  const bytes = await (await fetch(`/api/recordings/${id}/download`)).arrayBuffer();
  await fetch(`/api/recordings/${id}`, { method: 'DELETE' });
  const afterDelete = (await (await fetch('/api/recordings')).json()).length;
  const imported = await (await fetch('/api/recordings/import', { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: bytes })).json();
  const afterImport = (await (await fetch('/api/recordings')).json()).length;
  return { size: bytes.byteLength, afterDelete, afterImport, id: imported.recording_id };
}, stoppedRec.id);
check("export, delete and import round-trip", roundTrip.id === stoppedRec.id && roundTrip.afterImport === roundTrip.afterDelete + 1 && roundTrip.size > 1000, JSON.stringify(roundTrip));

// What-if analysis (M10): scenarios planned on copies, suggestions from the bottleneck, scenario
// simulations (recorded), and recording comparison. Nothing changes the experiment or the lab.
const waitFor = async (f, ms = 20000, ...args) => {
  const until = Date.now() + ms;
  for (;;) {
    const v = await page.evaluate(f, ...args);
    if (v) return v;
    if (Date.now() > until) return v;
    await settle(150);
  }
};
const absX = await P(async () => {
  const list = await (await fetch('/api/experiments')).json();
  const x = list.find((e) => e.template?.startsWith('absorbance'));
  await window.labsim.experiments.load(x.id);
  return x.id;
});
const wiBefore = await P(async (id) => ({
  versions: (await (await fetch(`/api/experiments/${id}/history`)).json()).length,
  lab: await (await fetch(`/api/labs/${window.labsim.experiments.experiment.lab_id}`)).json(),
}), absX);
await page.click('.tabs[data-group="bottom"] .tab[data-tab="whatif"]');
await waitFor(() => window.labsim.whatIf.comparison && document.querySelector('#whatif table.wi'));
const wi1 = await P(() => ({
  rows: document.querySelectorAll('#whatif table.wi tbody tr').length,
  bottleneck: window.labsim.whatIf.comparison.baseline.bottleneck.instance,
  text: document.querySelector('#whatif').textContent,
}));
check('what-if tab shows the baseline and its bottleneck', wi1.rows >= 1 && wi1.bottleneck === 'heater_shaker' && wi1.text.includes('Bottleneck: Heater-shaker'), JSON.stringify(wi1).slice(0, 200));

await P(() => [...document.querySelectorAll('#whatif .wi-head button')].find((b) => b.textContent === 'Suggest improvements').click());
await waitFor(() => document.querySelector('#whatif .wi-suggest'));
const sg = await P(() => [...document.querySelectorAll('#whatif .wi-sg')].map((e) => ({ name: e.querySelector('.wi-sg-name').textContent, helps: e.classList.contains('helps'), text: e.textContent })));
check('suggestions target the bottleneck and show their gain', sg[0]?.name === 'Another Heater-shaker' && sg[0].helps && sg[0].text.includes('−') && sg[0].text.includes('preheat'), JSON.stringify(sg).slice(0, 300));
await P(() => document.querySelector('#whatif .wi-sg button').click());
await waitFor(() => window.labsim.whatIf.comparison.scenarios.length === 1);
const kept = await P(() => {
  const w = window.labsim.whatIf;
  const r = w.comparison.scenarios[0];
  const row = document.querySelector(`#whatif tr[data-scenario="${r.scenario_id}"]`);
  return { id: r.scenario_id, delta: r.delta_s, best: w.comparison.recommended === r.scenario_id, row: row?.textContent || '', selected: row?.classList.contains('selected'),
    gantts: [...document.querySelectorAll('#whatif .wi-gantts svg.gantt')].map((s) => s.getAttribute('width')),
    util: document.querySelector('#whatif .wi-util')?.textContent || '' };
});
check('a kept suggestion becomes a scenario, shorter than the baseline, marked best', kept.delta < 0 && kept.best && kept.selected && kept.row.includes('best'), JSON.stringify(kept).slice(0, 300));
check('baseline and scenario Gantts share one time scale, utilization compared per instrument',
  kept.gantts.length === 2 && kept.gantts[0] === kept.gantts[1] && kept.util.includes('added') && kept.util.includes('Heater-shaker (2)'), JSON.stringify(kept.gantts) + kept.util.slice(0, 120));

// A scenario from the editor.
await P(() => [...document.querySelectorAll('#whatif .wi-head button')].find((b) => b.textContent === 'New scenario').click());
await waitFor(() => document.querySelector('#whatif .wi-editor'));
await P(() => {
  const f = document.querySelector('#whatif .wi-editor');
  f.elements.namedItem('name').value = 'FIFO, faster reader';
  f.elements.namedItem('objective').value = 'fifo';
  f.elements.namedItem('factor:reader').value = '50';
  f.elements.namedItem('param:plates').value = '3';
  f.requestSubmit();
});
await waitFor(() => window.labsim.whatIf.comparison.scenarios.length === 2 && !document.querySelector('#whatif .wi-editor'));
const made = await P(async (id) => {
  const s = (await (await fetch(`/api/experiments/${id}/scenarios`)).json()).find((x) => x.name === 'FIFO, faster reader');
  const r = window.labsim.whatIf.comparison.scenarios.find((x) => x.scenario_id === s?.id);
  return { v: s?.variation, changes: r?.changes, feasible: r?.feasible };
}, absX);
check('the scenario editor stores a validated variation', made.v?.objective === 'fifo' && made.v.duration_factors.reader === 0.5 && made.v.parameters.plates === 3
  && made.feasible && made.changes.includes('plates = 3'), JSON.stringify(made));
const refused = await P(async (id) => (await fetch(`/api/experiments/${id}/scenarios`, { method: 'POST', headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ name: 'bad', variation: { remove_instruments: ['nope'] } }) })).status, absX);
check('a scenario that does not apply is refused', refused === 422, String(refused));
await page.screenshot({ path: `${OUT}/21-whatif.png` });

// Simulate the baseline and the kept scenario (recorded runs).
for (const key of ['baseline', kept.id]) {
  await P((k) => document.querySelector(`#whatif tr[data-scenario="${k}"] .wi-actions button`).click(), key);
  await waitFor((k) => !window.labsim.whatIf.pending.size && window.labsim.whatIf.results().find((r) => (r.scenario_id ?? 'baseline') === k)?.simulated, 90000, key);
}
const simmed = await P((id) => {
  const w = window.labsim.whatIf;
  const s = w.comparison.scenarios.find((r) => r.scenario_id === id);
  w.selected = id; w.render();
  return { base: w.comparison.baseline.simulated, s: s.simulated, text: document.querySelector('#whatif .wi-sim')?.textContent || '' };
}, kept.id);
check('simulating a scenario records it and compares it with its plan', simmed.s?.recording_id && simmed.base?.recording_id && simmed.s.overruns[0]?.operation_id === 'p1_incubate'
  && simmed.text.includes('Took longer than planned'), JSON.stringify(simmed).slice(0, 300));
const scnRun = await P(async () => (await (await fetch('/api/runs')).json()).find((r) => r.scenario_id));
check('a scenario run cannot be saved into the experiment', (await P(async (id) => (await fetch(`/api/runs/${id}/save`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })).status, scnRun.id)) === 409);

await P(() => [...document.querySelectorAll('#whatif .wi-sim button')].find((b) => b.textContent === 'Compare with the baseline run').click());
await waitFor(() => window.labsim.whatIf.recordings && document.querySelector('#whatif table.wi-rec'));
const rc = await P(() => ({ text: document.querySelector('#whatif').textContent, gantts: [...document.querySelectorAll('#whatif .wi-gantts svg.gantt')].map((s) => s.getAttribute('width')),
  first: window.labsim.whatIf.recordings.first_divergence, b: window.labsim.whatIf.recordings.b.scenario }));
check('two runs compared on aligned timelines', rc.gantts.length === 2 && rc.gantts[0] === rc.gantts[1] && rc.first && rc.b === 'Another Heater-shaker'
  && rc.text.includes('Operations that differ'), JSON.stringify({ ...rc, text: rc.text.slice(0, 120) }));
await page.screenshot({ path: `${OUT}/22-whatif-recordings.png` });
await P(() => [...document.querySelectorAll('#whatif button')].find((b) => b.textContent === 'Close comparison').click());

// The library compares any two recordings.
await page.click('#open-recordings');
await waitFor(() => document.querySelector('#recordings-dialog').open && window.labsim.library.items.some((r) => r.scenario_name));
const libScenario = await P(() => window.labsim.library.items.find((r) => r.scenario_name)?.scenario_name);
await P(() => { const boxes = document.querySelectorAll('#recordings-dialog .rec-pick input'); boxes[0].click(); });
await settle(100);
await P(() => { const boxes = document.querySelectorAll('#recordings-dialog .rec-pick input'); boxes[1].click(); });
await settle(100);
await P(() => [...document.querySelectorAll('#recordings-dialog button')].find((b) => b.textContent.startsWith('Compare (2/2)')).click());
await waitFor(() => window.labsim.whatIf.recordings && !document.querySelector('#recordings-dialog').open);
check('the library lists scenario recordings and compares two picked ones', libScenario === 'Another Heater-shaker'
  && (await P(() => !document.querySelector('#whatif').hidden && !!document.querySelector('#whatif table.wi-rec'))), String(libScenario));
await P(() => [...document.querySelectorAll('#whatif button')].find((b) => b.textContent === 'Close comparison').click());

// Playing back a scenario run shows the scenario's lab (with the added heater-shaker).
await P((id) => { const w = window.labsim.whatIf; w.selected = id; w.render(); [...document.querySelectorAll('#whatif .wi-sim button')].find((b) => b.textContent === 'Play back').click(); }, kept.id);
await waitFor(() => window.labsim.viewport.readOnly && window.labsim.simulation.playback);
const pbScn = await P(() => [...window.labsim.viewport.objects.keys()]);
check('a scenario run plays back in its own lab', pbScn.includes('heater_shaker_1'), pbScn.join());
await P(() => [...document.querySelectorAll('.pb-banner button')].find((b) => b.textContent === 'Exit playback').click());
await settle(300);

const wiAfter = await P(async (id) => ({
  versions: (await (await fetch(`/api/experiments/${id}/history`)).json()).length,
  lab: await (await fetch(`/api/labs/${window.labsim.experiments.experiment.lab_id}`)).json(),
}), absX);
check('what-if analysis never changed the experiment or the lab', wiAfter.versions === wiBefore.versions && JSON.stringify(wiAfter.lab) === JSON.stringify(wiBefore.lab),
  JSON.stringify([wiBefore.versions, wiAfter.versions, wiBefore.lab.revision, wiAfter.lab.revision]));
await page.click('.tabs[data-group="bottom"] .tab[data-tab="whatif"]');
await waitFor((id) => document.querySelector(`#whatif tr[data-scenario="${id}"]`), 5000, kept.id);
await P((id) => [...document.querySelectorAll(`#whatif tr[data-scenario="${id}"] button`)].find((b) => b.textContent === 'Delete').click(), kept.id);
await waitFor(() => window.labsim.whatIf.comparison.scenarios.length === 1);
check('deleting a scenario keeps its recordings', (await P(async () => (await (await fetch('/api/recordings')).json()).some((r) => r.scenario_name === 'Another Heater-shaker'))));

// Failure simulation (M11): inject failures into a run, see them live, in the results, in playback
// (timeline and 3D) and in what-if scenarios.
await page.click('.tabs[data-group="bottom"] .tab[data-tab="simulation"]');
await settle(300);
await P(() => {
  const sim = window.labsim.simulation;
  sim.reset(); sim.render();
  const selects = [...document.querySelectorAll('#simulation .sim-controls select')];
  selects[0].value = 'makespan'; selects[0].dispatchEvent(new Event('change'));
  selects[1].value = ''; selects[1].dispatchEvent(new Event('change'));  // as fast as possible
  document.querySelector('#simulation .sim-failures-btn').click();
});
await waitFor(() => document.querySelector('#simulation .sim-failures .fe'));
await P(() => {
  const add = document.querySelector('#simulation .fe-add');
  add.value = 'instrument'; add.dispatchEvent(new Event('change'));
  const row = document.querySelector('#simulation .fe-row[data-kind="instrument"]');
  const set = (name, value) => { const el = row.querySelector(`[name="${name}"]`); el.value = value; el.dispatchEvent(new Event('input')); el.dispatchEvent(new Event('change')); };
  set('instance', 'heater_shaker'); set('at_s', '11:40'); set('duration_s', '10:00'); set('reason', 'lost power');
  const retries = document.querySelector('#simulation .fe [name="retries"]');
  retries.value = '1'; retries.dispatchEvent(new Event('input'));
});
const failBtn = await P(() => document.querySelector('#simulation .sim-failures-btn').textContent);
// An unreadable time is refused before anything runs.
const runsBefore = await P(async () => (await (await fetch('/api/runs')).json()).length);
await P(() => { const el = document.querySelector('#simulation .fe-row [name="at_s"]'); el.value = 'soon'; });
await P(() => [...document.querySelectorAll('#simulation button')].find((b) => /Start/.test(b.textContent)).click());
await settle(500);
const refusedTime = await P(async () => ({ toast: [...document.querySelectorAll('#toasts .toast.error')].map((t) => t.textContent).join(' | '),
  runs: (await (await fetch('/api/runs')).json()).length }));
check('the failure editor refuses an unreadable time', refusedTime.toast.includes('Not a time') && refusedTime.runs === runsBefore, JSON.stringify(refusedTime));
await P(() => { const el = document.querySelector('#simulation .fe-row [name="at_s"]'); el.value = '11:40'; });
await P(() => [...document.querySelectorAll('#simulation button')].find((b) => /Start/.test(b.textContent)).click());
await page.waitForFunction(() => window.labsim.simulation.run?.status && window.labsim.simulation.run.status !== 'running' && window.labsim.player.latest.status === 'completed', { timeout: 90000 });
await settle(500);
const failRun = await P(() => {
  const sim = window.labsim.simulation;
  return { injected: sim.run.injected, attempts: sim.run.result.attempts, text: document.querySelector('#simulation').textContent,
    save: [...document.querySelectorAll('#simulation button')].some((b) => b.textContent === 'Save results to experiment'),
    down: document.querySelectorAll('#simulation .sim-gantt rect.down').length, retried: document.querySelectorAll('#simulation .sim-gantt .gantt-bar.retried').length,
    badge: document.querySelector('#simulation .sim-run.current .badge.warn')?.textContent || '' };
});
check('a run with an injected failure recovers and says so', failBtn.includes('Failures (1)') && failRun.injected?.[0]?.includes('Heater-shaker down at 11:40')
  && failRun.attempts?.p1_incubate === 2 && failRun.text.includes('⚡ Injected') && failRun.text.includes('Recovery:') && failRun.text.includes('DOWN'),
  JSON.stringify({ ...failRun, text: failRun.text.slice(0, 160) }));
check('the as-run Gantt shows the downtime and the failed attempt; the run is not saveable', failRun.down === 1 && failRun.retried >= 1 && !failRun.save
  && failRun.badge.includes('⚡') && failRun.text.includes('not saved into the experiment'), JSON.stringify({ down: failRun.down, retried: failRun.retried, save: failRun.save, badge: failRun.badge }));
check('no stray text with failures', !/\bfalse\b|\bnull\b|undefined|NaN/.test(failRun.text), failRun.text.slice(0, 200));
await page.screenshot({ path: `${OUT}/23-failures-run.png` });

// Playback of the failing run: downtime band, failed attempt, markers, and the instrument down in 3D.
await P(() => [...document.querySelectorAll('#simulation .rec-links button')].find((b) => b.textContent === 'play back').click());
await waitFor(() => window.labsim.simulation.playback && document.querySelector('.pb-svg'));
await P(() => { window.labsim.player.pause(); window.labsim.player.setTime(1000); });
await waitFor(() => document.querySelector('#simulation .sim-inst.down'), 10000);
await settle(400);
const pbFail = await P(() => ({
  down: document.querySelectorAll('.pb-svg .pb-down').length, retried: document.querySelectorAll('.pb-svg .pb-bar.retried').length,
  markers: [...document.querySelectorAll('.pb-svg .pb-marker')].map((m) => m.getAttribute('class')).join(' '),
  label: document.querySelector('.instrument-label.sim-down')?.textContent || '',
  edge: window.labsim.viewport.objects.get('heater_shaker')?.edges.material.color.getHex(),
  header: document.querySelector('.pb-header')?.textContent || '',
  inst: document.querySelector('#simulation .sim-inst.down')?.textContent || '',
}));
check('playback shows the downtime, the failed attempt and the failure events', pbFail.down === 1 && pbFail.retried >= 2
  && pbFail.markers.includes('instrument-failed') && pbFail.markers.includes('recovery') && pbFail.header.includes('1 injected'), JSON.stringify({ ...pbFail, markers: pbFail.markers.slice(0, 80) }));
check('while it is down the instrument is red in 3D and marked down', pbFail.label.includes('down (lost power)') && pbFail.edge === 0xc62828 && pbFail.inst.includes('DOWN: lost power'),
  JSON.stringify({ label: pbFail.label, edge: pbFail.edge, inst: pbFail.inst }));
await page.screenshot({ path: `${OUT}/24-failures-playback.png` });
await P(() => [...document.querySelectorAll('.pb-banner button')].find((b) => b.textContent === 'Exit playback').click());
await settle(300);

// What-if: risks of the bottleneck, simulated, with their cost against the baseline run.
await page.click('.tabs[data-group="bottom"] .tab[data-tab="whatif"]');
await waitFor(() => window.labsim.whatIf.comparison && document.querySelector('#whatif table.wi'));
await P(() => [...document.querySelectorAll('#whatif .wi-head button')].find((b) => b.textContent === 'Suggest improvements').click());
await waitFor(() => document.querySelector('#whatif .wi-sg.risk'));
const risks = await P(() => [...document.querySelectorAll('#whatif .wi-sg.risk')].map((e) => e.querySelector('.wi-sg-name').textContent));
check('suggestions include risks of the bottleneck to test', risks.length === 2 && risks[1].includes('with recovery')
  && (await P(() => document.querySelector('#whatif .wi-suggest').textContent.includes('Risks to test'))), JSON.stringify(risks));
await P(() => [...document.querySelectorAll('#whatif .wi-sg.risk')][1].querySelector('button').click());
await waitFor(() => window.labsim.whatIf.comparison.scenarios.some((s) => s.failures.length));
const risk = await P(() => window.labsim.whatIf.comparison.scenarios.find((s) => s.failures.length));
await P((id) => document.querySelector(`#whatif tr[data-scenario="${id}"] .wi-actions button`).click(), risk.scenario_id);
await waitFor((id) => !window.labsim.whatIf.pending.size && window.labsim.whatIf.comparison.scenarios.find((s) => s.scenario_id === id)?.simulated, 90000, risk.scenario_id);
const riskSim = await P((id) => {
  const w = window.labsim.whatIf;
  w.selected = id; w.render();
  const r = w.comparison.scenarios.find((s) => s.scenario_id === id);
  return { sim: r.simulated, recommended: w.comparison.recommended, row: document.querySelector(`#whatif tr[data-scenario="${id}"]`).textContent,
    details: document.querySelector('#whatif .wi-details').textContent };
}, risk.scenario_id);
check('a risk scenario is planned without its failure, simulated with it, and never recommended', riskSim.row.includes('⚡ failures')
  && riskSim.recommended !== risk.scenario_id && riskSim.sim.injected.length === 1 && riskSim.sim.vs_baseline_s > 0
  && riskSim.details.includes('The failures cost') && riskSim.details.includes('Failures when simulated'), JSON.stringify({ ...riskSim, details: riskSim.details.slice(0, 200) }));
await page.screenshot({ path: `${OUT}/25-whatif-risk.png` });
await P((id) => [...document.querySelectorAll(`#whatif tr[data-scenario="${id}"] button`)].find((b) => b.textContent === 'Edit').click(), risk.scenario_id);
await waitFor(() => document.querySelector('#whatif .wi-editor .fe-row'));
const failEdit = await P(() => ({
  instance: document.querySelector('#whatif .wi-editor .fe-row [name="instance"]').value,
  switch: document.querySelector('#whatif .wi-editor .fe [name="switch_instrument"]').checked,
}));
check('the scenario editor shows its failures and recovery', failEdit.instance === 'heater_shaker' && failEdit.switch, JSON.stringify(failEdit));
await P(() => [...document.querySelectorAll('#whatif .wi-editor button')].find((b) => b.textContent === 'Cancel').click());
const libFail = await P(async () => (await (await fetch('/api/recordings?q=failures')).json()).length);
check('the library finds recordings with injected failures', libFail >= 2, String(libFail));

// Integration and refinement (M12): the assistant proposes what-if scenarios; the editor keeps
// what was typed; the layout fits a laptop screen.
await P(async (id) => { await window.labsim.experiments.load(id); }, absX);
await page.click('.tabs[data-group="right"] .tab[data-tab="assistant"]');
await settle(300);
await P(() => [...document.querySelectorAll('#assistant input[name=ai-scope]')][0].click());
await settle(300);
const scenariosBeforeAi = await P(async (id) => (await (await fetch(`/api/experiments/${id}/scenarios`)).json()).length, absX);
await ask('What if we had a second heater-shaker?');
const aiCard = await P(() => document.querySelector('#assistant .ai-entry:last-child')?.textContent || '');
check('the assistant proposes a what-if scenario, planned by the app, nothing stored yet', aiCard.includes('What-if scenario: Second heater-shaker (assistant)')
  && /Planned \d+:\d\d against \d+:\d\d/.test(aiCard) && aiCard.includes('Add to What-if')
  && (await P(async (id) => (await (await fetch(`/api/experiments/${id}/scenarios`)).json()).length, absX)) === scenariosBeforeAi, aiCard.slice(0, 200));
await page.screenshot({ path: `${OUT}/26-assistant-scenario.png` });
await P(() => [...document.querySelectorAll('#assistant .ai-entry:last-child button')].find((b) => b.textContent === 'Add to What-if').click());
await waitFor(() => !document.querySelector('#whatif').hidden && window.labsim.whatIf.comparison?.scenarios.some((s) => s.source === 'ai'));
await settle(300);
const aiRow = await P(() => {
  const r = window.labsim.whatIf.comparison.scenarios.find((s) => s.source === 'ai');
  const row = document.querySelector(`#whatif tr[data-scenario="${r.scenario_id}"]`);
  return { text: row?.textContent || '', selected: row?.classList.contains('selected'), card: document.querySelector('#assistant .ai-entry:last-child')?.textContent || '' };
});
check('accepting stores it as an AI scenario and opens it in What-if', aiRow.text.includes('AI') && aiRow.selected && aiRow.card.includes('Added to What-if'), JSON.stringify(aiRow).slice(0, 200));

await P(() => [...document.querySelectorAll('#whatif .wi-head button')].find((b) => b.textContent === 'New scenario').click());
await waitFor(() => document.querySelector('#whatif .wi-editor'));
await P(() => { const f = document.querySelector('#whatif .wi-editor'); f.elements.namedItem('name').value = 'Typed, not saved'; f.elements.namedItem('factor:reader').value = '70'; });
await P(() => window.labsim.whatIf.render());
await P(() => window.dispatchEvent(new Event('resize')));
await settle(300);
const kept2 = await P(() => { const f = document.querySelector('#whatif .wi-editor'); return [f?.elements.namedItem('name').value, f?.elements.namedItem('factor:reader').value]; });
check('the scenario editor keeps what was typed when the panel re-renders', kept2[0] === 'Typed, not saved' && kept2[1] === '70', JSON.stringify(kept2));
await P(() => [...document.querySelectorAll('#whatif .wi-editor button')].find((b) => b.textContent === 'Cancel').click());

await page.setViewport({ width: 1366, height: 768 });
await P(() => { document.body.style.removeProperty('--bottom'); localStorage.removeItem('labsim.bottomHeight'); });
await settle(500);
const fit = await P(() => {
  const buttons = [...document.querySelectorAll('.topbar button, .topbar select, .topbar label')].filter((b) => b.offsetParent);
  const right = Math.max(...buttons.map((b) => b.getBoundingClientRect().right));
  const bar = document.querySelector('.topbar');
  return { right, width: window.innerWidth, scroll: bar.scrollWidth <= bar.clientWidth, over: bar.scrollWidth - bar.clientWidth,
    groups: [...bar.children].filter((g) => g.offsetParent).map((g) => `${g.className || g.id}:${Math.round(g.getBoundingClientRect().width)}`),
    bottom: Math.round(document.querySelector('.panel.bottom').getBoundingClientRect().height) };
});
check('at 1366x768 the whole toolbar is visible and the bottom panel gets room', fit.right <= fit.width && fit.scroll && fit.bottom >= 200, JSON.stringify(fit));
await page.screenshot({ path: `${OUT}/27-laptop.png` });
await page.setViewport({ width: 1600, height: 950 });

// Experiment mode: Protocol → Schedule → Run on full pages, reusing the same views.
check('the workspace opens in the Experiment mode on a runnable experiment, its lab in the 3D stage',
  firstMode.body.includes('mode-experiment') && firstMode.step === 'design' && firstMode.stageHasViewport && /Absorbance/.test(firstMode.experiment || ''), JSON.stringify(firstMode));
await page.click('#mode-experiment');
await settle(500);
await P(() => {
  const sel = document.querySelector('#xp-select');
  sel.value = [...sel.options].find((o) => o.textContent.startsWith('Absorbance standard curve (simple_experiment)')).value;
  sel.dispatchEvent(new Event('change'));
});
await waitFor(() => window.labsim.experiments.experiment?.name.startsWith('Absorbance standard curve (simple'));
await page.click('.xp-step-btn[data-step="protocol"]');
await settle(500);
const xpProtocol = await P(() => {
  const x = window.labsim.experiments.experiment;
  const rows = [...document.querySelectorAll('.xp-protocol .xp-step')];
  rows[2].click();
  return { rows: rows.length, ops: x.operations.length, groups: [...document.querySelectorAll('.xp-group-head strong')].map((g) => g.textContent),
    selected: window.labsim.experiments.selectedOp, side: document.querySelector('.xp-side #experiment')?.textContent || '',
    labBody: document.body.classList.contains('mode-lab'), panels: [...document.querySelectorAll('body > .panel')].filter((el) => el.offsetParent).length };
});
await settle(300);
const sideTitle = await P(() => document.querySelector('.xp-side .panel-title')?.textContent || '');
check('Protocol: every step listed by plate, a click shows its details beside the list',
  xpProtocol.rows === xpProtocol.ops && xpProtocol.groups.includes('Plate P1') && xpProtocol.groups.some((g) => g.startsWith('Shared steps'))
  && xpProtocol.selected && sideTitle.length > 0 && !xpProtocol.labBody && xpProtocol.panels === 0, JSON.stringify({ ...xpProtocol, side: undefined, sideTitle }));
await page.screenshot({ path: `${OUT}/28-xp-protocol.png` });
const viewOnly = await P(() => {
  const { editor, viewport } = window.labsim;
  const before = editor.lab.instruments.length;
  editor.select([editor.lab.instruments[0].id]);
  window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Delete' }));
  const out = { viewOnly: viewport.viewOnly, gizmo: !!viewport.gizmo.object, before, after: editor.lab.instruments.length, dirty: editor.dirty };
  editor.select([]);
  return out;
});
check('the lab is shown but never edited in the Experiment mode', viewOnly.viewOnly && !viewOnly.gizmo && viewOnly.before === viewOnly.after && !viewOnly.dirty, JSON.stringify(viewOnly));

await page.click('.xp-step-btn[data-step="schedule"]');
await settle(800);
const xpSchedule = await P(() => ({ chips: document.querySelector('.xp-schedule .xp-chips')?.textContent || '',
  gantt: !!document.querySelector('.xp-plans-host #schedule svg.gantt'), visible: !document.querySelector('.xp-schedule').hidden }));
check('Schedule: the chosen plan in numbers and its Gantt chart', xpSchedule.visible && xpSchedule.gantt && xpSchedule.chips.includes('Total time') && xpSchedule.chips.includes('22:'), JSON.stringify(xpSchedule));
await page.screenshot({ path: `${OUT}/29-xp-schedule.png` });

await page.click('.xp-step-btn[data-step="run"]');
await settle(600);
const ready = await P(() => ({ card: document.querySelector('.xp-run-side')?.textContent || '', planned: !!document.querySelector('.xp-run-bottom svg.gantt'),
  stage: !!document.querySelector('.xp-stage #viewport canvas') }));
check('Run: before starting, the plan and what the run will do', ready.card.includes('Ready to run') && ready.planned && ready.stage, ready.card.slice(0, 100));
await P(() => { const sel = document.querySelectorAll('.xp-run-top .sim-controls select')[1]; sel.value = '100'; sel.dispatchEvent(new Event('change')); });
await P(() => document.querySelector('.xp-run-top .sim-start').click());
await waitFor(() => document.querySelector('.xp-run-side .sim-inst.tile.busy .now-step'), 20000);
const live = await P(() => ({ board: document.querySelector('.xp-run-side .board')?.textContent || '', nav: document.querySelector('.xp-step-btn[data-step="run"]').textContent,
  plates: window.labsim.viewport.simLabware?.size || 0, tiles: document.querySelectorAll('.xp-run-side .sim-inst.tile').length,
  tabs: [...document.querySelectorAll('.run-tab')].map((b) => b.dataset.tab) }));
check('Run: live, a tile per instrument with the step it is running, plates in 3D, the step state in the header',
  live.board.includes('Instruments') && live.board.includes('Working') && live.tiles >= 3 && /running/.test(live.nav) && live.plates > 0
  && ['schedule', 'plates', 'events', 'results', 'runs'].every((t) => live.tabs.includes(t)), JSON.stringify(live).slice(0, 240));
await page.screenshot({ path: `${OUT}/30-xp-run-live.png` });
await P(() => document.querySelector('.run-tab[data-tab="plates"]').click());
await settle(300);
const platesTab = await P(() => [...document.querySelectorAll('.run-tab-body .plate-row')].map((r) => ({ plate: r.dataset.plate, status: r.querySelector('.chip')?.textContent, text: r.textContent })));
check('Run: the Plates tab tracks every plate (status, location, progress, next step)', platesTab.length === 2 && platesTab.every((r) => r.status && /\d\/7/.test(r.text)), JSON.stringify(platesTab).slice(0, 240));
await P(() => document.querySelector('.run-tab[data-tab="events"]').click());
await settle(300);
const eventsTab = await P(() => [...document.querySelectorAll('.run-tab-body .event-row')].map((r) => r.textContent));
check('Run: the Events tab reads in plain words', eventsTab.length > 2 && eventsTab.some((t) => t.includes('Add buffer — started on STARlet')) && eventsTab.some((t) => t.includes('Run started')), eventsTab.slice(-3).join(' | '));
await P(() => window.labsim.simulation.control('speed', null));
await page.waitForFunction(() => window.labsim.player.latest.status === 'completed' && window.labsim.simulation.run?.status === 'completed', { timeout: 60000 });
await settle(600);
const done = await P(() => ({ heat: document.querySelectorAll('.xp-run-bottom .res-card .heat-cell').length, nav: document.querySelector('.xp-step-btn[data-step="run"]').textContent,
  status: document.querySelector('.xp-run-top .sim-status')?.textContent || '', tab: document.querySelector('.run-tab.active')?.dataset.tab,
  head: document.querySelector('.res-head')?.textContent || '', curves: document.querySelectorAll('.res-card svg.curve').length,
  fit: document.querySelector('.res-fit')?.textContent || '', conditions: [...(document.querySelectorAll('.res-card')[0]?.querySelectorAll('.res-table tbody tr') || [])].map((r) => r.cells[0].textContent) }));
check('Run: finished, it opens on the results: outcome, plate data, conditions and a standard curve',
  done.tab === 'results' && done.heat === 192 && done.nav.includes('completed') && done.status.includes('finished in') && done.head.includes('Completed')
  && done.curves === 2 && /R² = 0\.99/.test(done.fit) && ['dye 0 µM', 'dye 10 µM', 'dye 20 µM', 'dye 40 µM'].every((c) => done.conditions.includes(c)), JSON.stringify(done).slice(0, 400));
const csv = await P(async () => {
  const m = await import('/static/js/results.js');
  const p = window.labsim.player;
  const lines = m.readsCsv(p.latest.measurements, window.labsim.simulation.experiment(), { run: 'r' }, p.events).trim().split('\n');
  return { n: lines.length, head: lines[0], row: lines[2] };
});
check('Run: the data downloads as CSV, one row per well with its condition and read time', csv.n === 193 && csv.head.includes('concentration_um') && /,assay1,\d+,absorbance,450,.*,A2,A,2,dye 10 µM,dye,10,/.test(csv.row), JSON.stringify(csv));
await P(() => document.querySelector('.run-tabs')?.scrollIntoView());
await settle(300);
await page.screenshot({ path: `${OUT}/31-xp-run-results.png` });
await P(() => document.querySelector('.res-nav .seg[data-section="plates"]').click());
await settle(300);
const history = await P(() => [...document.querySelectorAll('.res-history .res-block')].map((b) => b.querySelectorAll('tbody tr').length));
check('Run: each plate\'s history lists its steps', history.length === 2 && history.every((n) => n === 7), JSON.stringify(history));
await P(() => document.querySelector('.res-nav .seg[data-section="summary"]').click());
await settle(200);
const utilRows = await P(() => document.querySelectorAll('.res-summary .util-row').length);
check('Run: the summary shows instrument use and plate waiting', utilRows >= 5, String(utilRows));

await P(() => {
  const sel = document.querySelector('#xp-select');
  sel.value = [...sel.options].find((o) => o.textContent.startsWith('Fluorescence')).value;
  sel.dispatchEvent(new Event('change'));
});
await waitFor(() => window.labsim.experiments.experiment?.name.startsWith('Fluorescence'));
await settle(500);
const blocked = await P(() => ({ disabled: document.querySelector('.xp-run-top .sim-start')?.disabled, why: document.querySelector('.xp-run-top .sim-blocked')?.textContent || '',
  labShown: window.labsim.editor.lab.id === window.labsim.experiments.experiment.lab_id }));
check('an experiment with validation errors cannot be started; its own lab is shown', blocked.disabled && blocked.why.includes('validation error') && blocked.labShown, JSON.stringify(blocked));

// Design: describe an experiment broadly, the assistant drafts it (protocol, new lab, planned
// time), a revision replaces the draft, Build & run creates and simulates it, and a change
// proposed afterwards is applied and re-run.
await page.click('.xp-step-btn[data-step="design"]');
await settle(500);
const designStart = await P(() => ({ visible: !document.querySelector('.xp-design').hidden, examples: document.querySelectorAll('.design-example').length,
  enabled: !document.querySelector('.design-input').disabled, turns: document.querySelectorAll('.design-turn').length }));
check('Design: a conversation page with example requests', designStart.visible && designStart.examples === 3 && designStart.enabled, JSON.stringify(designStart));
const sendDesign = async (text) => {
  const before = await P(() => document.querySelectorAll('.design-turn').length);
  await page.click('.design-input');
  await page.keyboard.type(text);
  await page.click('.design-send');
  await waitFor((n) => document.querySelectorAll('.design-turn').length > n && !window.labsim.design.busy, 20000, before);
  await settle(300);
};
await P(() => window.labsim.design.newConversation());
await sendDesign('Run a dye curve on one plate, washed in a plate washer before the read');
const draft = await P(() => {
  const card = document.querySelector('.design-turn:last-child .design-card');
  return { text: card?.textContent || '', run: !card?.querySelector('.design-build-run')?.disabled, questions: !!card?.querySelector('.design-questions'),
    labs: window.labsim.editor.lab.name };
});
check('the assistant drafts the whole experiment: steps, a new lab with the washer, the planned time',
  draft.text.includes('protocol written by the assistant') && draft.text.includes('new lab') && draft.text.includes('Wash and read cell')
  && /Planned time\d+:\d\d/.test(draft.text) && draft.text.includes('Chosen by the assistant') && draft.questions && draft.run, JSON.stringify(draft).slice(0, 400));
await page.screenshot({ path: `${OUT}/40-design-draft.png` });
await sendDesign('Read at 600 nm instead');
const revised = await P(() => [...document.querySelectorAll('.design-turn')].map((t) => t.className.replace('design-turn ', '')));
check('a revised draft replaces the one before', revised.length === 2 && revised[0] === 'superseded' && revised[1] === 'pending', JSON.stringify(revised));
await page.click('.design-turn:last-child .design-build-run');
await waitFor(() => window.labsim.xp.step === 'run' && window.labsim.player.run && window.labsim.experiments.experiment?.name.includes('600 nm'), 20000);
const built = await P(() => ({ lab: window.labsim.editor.lab.name, schedule: !!window.labsim.experiments.experiment.schedule,
  version: window.labsim.experiments.experiment.version, live: window.labsim.player.live, step: window.labsim.xp.step }));
check('Build & run creates the lab and the experiment, stores the schedule and starts the simulation',
  built.lab === 'Wash and read cell' && built.schedule && built.version === 2 && built.step === 'run', JSON.stringify(built));
await waitFor(() => !window.labsim.player.live && window.labsim.player.latest.status === 'completed', 60000);
await settle(800);
await P(() => [...document.querySelectorAll('.res-nav .seg')].find((b) => b.textContent.startsWith('Plate data'))?.click());
await settle(300);
const builtDone = await P(() => ({ heat: document.querySelectorAll('.xp-run-bottom .res-card .heat-cell').length,
  read: document.querySelector('.xp-run-bottom .res-card-head')?.textContent || '' }));
check('the designed experiment runs to the end and its plate read is in the results', builtDone.heat === 96 && builtDone.read.includes('600 nm'), JSON.stringify(builtDone));
await page.screenshot({ path: `${OUT}/41-design-run.png` });
await page.click('.xp-step-btn[data-step="design"]');
await settle(500);
const runLine = await P(() => document.querySelector('.design-run')?.textContent || '');
check('the conversation shows the finished simulation', runLine.includes('completed') && runLine.includes('1 plate read'), runLine);
const firstRun = await P(() => window.labsim.player.run.id);
await sendDesign('Use a shorter incubation');
const change = await P(() => ({ text: document.querySelector('.design-turn:last-child .design-card')?.textContent || '',
  about: document.querySelector('.design-context')?.textContent || '' }));
check('a change is proposed on the experiment with its effect on the planned time',
  /Planned time \d+:\d\d → \d+:\d\d \(−3:00\)/.test(change.text) && change.about.includes('600 nm'), JSON.stringify(change));
await page.click('.design-turn:last-child .design-apply-run');
await waitFor((id) => window.labsim.xp.step === 'run' && window.labsim.player.run && window.labsim.player.run.id !== id, 20000, firstRun);
const rerun = await P(() => ({ version: window.labsim.experiments.experiment.version, duration: window.labsim.experiments.operation('p1_incubate')?.parameters.duration_s }));
check('Apply & re-run makes a new version and simulates it', rerun.version === 4 && rerun.duration === 120, JSON.stringify(rerun));
await waitFor(() => !window.labsim.player.live, 60000);
await page.click('.xp-step-btn[data-step="design"]');
await settle(400);
await page.screenshot({ path: `${OUT}/42-design-iterate.png` });

await page.click('#mode-lab');
await settle(500);
const back = await P(() => ({ sim: document.querySelector('#simulation').parentElement.classList.contains('bottom'),
  viewport: document.querySelector('#viewport').parentElement === document.body, experiment: document.querySelector('#experiment').parentElement.classList.contains('right'),
  visibleBottom: [...document.querySelectorAll('.panel.bottom .tab-body')].filter((el) => !el.hidden).length, xpHidden: document.querySelector('#xp').hidden }));
check('back in the Lab layout mode every view is where it was', back.sim && back.viewport && back.experiment && back.visibleBottom === 1 && back.xpHidden, JSON.stringify(back));

// Dark theme: the header button switches it, the 3D scene and the open heat maps follow, and the
// choice survives a reload.
await P(async () => { // a heat map to watch
  const { plateGrid } = await import('/static/js/results.js');
  const probe = plateGrid({ labware: 'probe', values: [[0, 1, 2]] }).grid;
  probe.id = 'theme-probe';
  probe.style.cssText += ';position:fixed;left:0;bottom:0;width:60px;visibility:hidden';
  document.body.append(probe);
});
const themeState = () => P(() => {
  const cell = document.querySelectorAll('#theme-probe .heat-cell')[1];
  const rgb = (el) => getComputedStyle(el).backgroundColor;
  return { theme: document.documentElement.dataset.theme, stored: localStorage.getItem('labsim.theme'),
    body: rgb(document.body), scene: window.labsim.viewport.scene.background.getHex(),
    cell: cell ? rgb(cell) : null, button: document.querySelector('#theme-toggle').title };
});
const light = await themeState();
await page.click('#theme-toggle');
await settle(300);
const dark = await themeState();
check('the theme button switches to the dark theme, 3D scene included', light.theme === 'light' && dark.theme === 'dark' && dark.stored === 'dark'
  && dark.body === 'rgb(22, 24, 27)' && dark.scene === 0x1b1e22 && dark.button.includes('light'), JSON.stringify({ light, dark }));
check('open heat maps follow the theme without being rebuilt', light.cell && dark.cell && light.cell !== dark.cell, JSON.stringify([light.cell, dark.cell]));
await page.screenshot({ path: path.join(OUT, 'dark-lab.png') });
await page.reload({ waitUntil: 'networkidle0' });
await page.waitForSelector('body.ready', { timeout: 15000 });
await settle(500);
const darkReload = await P(() => ({ theme: document.documentElement.dataset.theme, scene: window.labsim.viewport.scene.background.getHex(),
  fits: document.querySelector('.topbar').scrollWidth <= document.querySelector('.topbar').clientWidth,
  button: document.querySelector('#theme-toggle').getBoundingClientRect().right <= window.innerWidth }));
check('the dark theme is remembered after a reload and the toolbar still fits', darkReload.theme === 'dark' && darkReload.scene === 0x1b1e22 && darkReload.fits && darkReload.button, JSON.stringify(darkReload));
await page.screenshot({ path: path.join(OUT, 'dark-experiment.png') });
await page.click('#theme-toggle');
await settle(200);
const back2 = await themeState();
check('switching back gives the light theme', back2.theme === 'light' && back2.stored === 'light' && back2.scene === 0xeceff2, JSON.stringify(back2));

check('no browser errors', errors.length === 0, errors.join(' | '));
await browser.close();
const failed = results.filter((r) => !r.ok).length;
console.log(`\n${results.length - failed}/${results.length} checks passed; screenshots in ${OUT}`);
server.kill();
process.exit(failed ? 1 : 0);
