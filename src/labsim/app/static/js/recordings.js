// Recording library: every simulation session is recorded as an immutable .labrec. Browse,
// search, rename and describe (annotations live beside the recording), verify, export, import,
// delete, and open a recording for playback.

import { h } from './panels.js';

async function request(method, path, body, raw = false) {
  const options = { method, headers: {} };
  if (raw) {
    options.headers['Content-Type'] = 'application/octet-stream';
    options.body = body;
  } else if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : JSON.stringify(data?.detail));
  return data;
}

const clock = (t) => {
  if (t == null) return '—';
  t = Math.round(t);
  const hh = Math.floor(t / 3600), mm = Math.floor((t % 3600) / 60), ss = t % 60;
  return `${hh}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}`;
};
const size = (b) => (b > 1e6 ? `${(b / 1e6).toFixed(1)} MB` : `${Math.max(1, Math.round(b / 1e3))} kB`);

export const recordingsApi = {
  list: (q = '') => request('GET', `/api/recordings?q=${encodeURIComponent(q)}`),
  annotate: (id, patch) => request('PATCH', `/api/recordings/${id}`, patch),
  verify: (id) => request('POST', `/api/recordings/${id}/verify`),
  remove: (id) => request('DELETE', `/api/recordings/${id}`),
  importFile: (bytes) => request('POST', '/api/recordings/import', bytes, true),
  context: (id) => request('GET', `/api/recordings/${id}/context`),
  events: (id) => request('GET', `/api/recordings/${id}/events`),
  importLab: (id) => request('POST', `/api/recordings/${id}/import-lab`),
  downloadUrl: (id) => `/api/recordings/${id}/download`,
};

export class RecordingLibrary {
  constructor(dialog, { toast, guarded, onOpen, onCompare }) {
    this.dialog = dialog;
    this.handlers = { toast, guarded, onOpen, onCompare };
    this.chosen = []; // up to two recordings to compare, in the order picked
    this.items = [];
    this.query = '';
    this.verified = {};
    this.expanded = null;
  }

  async open() {
    await this.refresh();
    if (!this.dialog.open) this.dialog.showModal();
  }

  async refresh() {
    await this.handlers.guarded(async () => {
      this.items = await recordingsApi.list(this.query);
      this.render();
    });
  }

  render() {
    const search = h('input', {
      type: 'search', class: 'search', placeholder: 'Search name, experiment, lab, objective…', value: this.query,
      oninput: (e) => { this.query = e.target.value; clearTimeout(this.searchTimer); this.searchTimer = setTimeout(() => this.refresh(), 200); },
    });
    const file = h('input', { type: 'file', accept: '.labrec', hidden: true, onchange: (e) => this.importFile(e.target.files[0]) });
    const rows = this.items.map((r) => {
      const verified = this.verified[r.recording_id];
      const pick = this.chosen.indexOf(r.recording_id);
      return [h('tr', { class: `rec-row ${this.expanded === r.recording_id ? 'expanded' : ''}`, dataset: { recording: r.recording_id } },
        h('td', { class: 'rec-pick' }, h('label', { title: 'Choose two recordings to compare' },
          h('input', { type: 'checkbox', checked: pick >= 0, onchange: (e) => this.choose(r.recording_id, e.target.checked) }),
          pick >= 0 ? ` ${'AB'[pick]}` : '')),
        h('td', {}, h('input', { class: 'rec-name', type: 'text', value: r.name, title: 'Rename (does not change the recording)',
          onchange: (e) => this.annotate(r.recording_id, { name: e.target.value }) }),
          h('small', {}, `${r.experiment_name} v${r.experiment_version}${r.lab_name ? ` · ${r.lab_name}` : ''}`,
            r.scenario_name ? h('span', { class: 'badge', title: 'A what-if scenario: the experiment and lab with its changes' }, `scenario ${r.scenario_name}`) : '',
            r.injected_failures ? h('span', { class: 'badge warn', title: 'Failures were injected into this run (search “failures” to list them all)' }, `⚡ ${r.injected_failures}`) : '')),
        h('td', {}, new Date(r.started_at).toLocaleString()),
        h('td', { class: 'num' }, clock(r.duration_s)),
        h('td', { class: 'num' }, `${r.operations} ops · ${r.instruments} inst.`),
        h('td', { class: 'num' }, `${r.events} ev · ${r.snapshots} snap`),
        h('td', {}, h('span', { class: `run-status ${r.status === 'completed' ? (r.ok ? 'done' : 'failed') : r.status === 'recording' ? 'running' : 'skipped'}` }, r.status),
          !r.sealed && h('small', {}, ' recording…')),
        h('td', { class: 'num' }, r.sealed ? `v${r.format_version} · ${size(r.size_bytes)}` : '—'),
        h('td', { class: 'rec-actions' },
          h('button', { class: 'btn primary', onclick: () => this.handlers.onOpen(r.recording_id) }, 'Open'),
          h('button', { class: 'btn', onclick: () => { this.expanded = this.expanded === r.recording_id ? null : r.recording_id; this.render(); } }, 'Details'),
          r.sealed && h('a', { class: 'btn', href: recordingsApi.downloadUrl(r.recording_id), download: '' }, 'Export'),
          h('button', { class: 'btn', onclick: () => this.verify(r.recording_id) }, verified ? (verified.ok ? 'Verified ✓' : 'Problems ✗') : 'Verify'),
          r.sealed && h('button', { class: 'btn subtle', onclick: () => this.remove(r) }, 'Delete'))),
      this.expanded === r.recording_id && h('tr', { class: 'rec-detail' }, h('td', { colspan: 9 },
        h('label', { class: 'field stacked' }, h('span', {}, 'Description'),
          h('textarea', { rows: 2, onchange: (e) => this.annotate(r.recording_id, { description: e.target.value }) }, r.description)),
        h('div', { class: 'hint' }, `${r.recording_id} · objective ${r.objective} · experiment ${r.experiment_id} · `,
          r.sealed ? 'sealed and read-only (names and descriptions are kept beside it)' : 'still being recorded'),
        verified && h('div', { class: verified.ok ? 'text-ok' : 'text-error' },
          verified.ok ? `Integrity verified: ${verified.checked.files || 0} files checksummed, ${verified.checked.events} events, ${verified.checked.snapshots_replayed ?? 0} snapshots replayed.`
            : verified.problems.join('; '))))];
    }).flat().filter(Boolean);
    this.dialog.querySelector('.rec-body').replaceChildren(
      h('div', { class: 'rec-toolbar' }, search,
        h('button', { class: 'btn', disabled: this.chosen.length !== 2, title: 'Tick two recordings to compare them on aligned timelines',
          onclick: () => this.handlers.onCompare?.(this.chosen[0], this.chosen[1]) }, `Compare (${this.chosen.length}/2)`),
        h('button', { class: 'btn', onclick: () => file.click() }, 'Import .labrec…'), file),
      this.items.length
        ? h('table', { class: 'recordings' },
          h('thead', {}, h('tr', {}, ['', 'Recording', 'Recorded', 'Duration', 'Scope', 'Content', 'Status', 'Format · size', ''].map((t) => h('th', {}, t)))),
          h('tbody', {}, rows))
        : h('p', { class: 'hint' }, this.query ? 'No recording matches.' : 'No recordings yet. Every simulation run is recorded automatically.'));
  }

  choose(id, on) {
    this.chosen = this.chosen.filter((c) => c !== id);
    if (on) this.chosen = [...this.chosen, id].slice(-2);
    this.render();
  }

  async annotate(id, patch) {
    await this.handlers.guarded(async () => {
      await recordingsApi.annotate(id, patch);
      await this.refresh();
    });
  }

  async verify(id) {
    await this.handlers.guarded(async () => {
      this.verified[id] = await recordingsApi.verify(id);
      this.expanded = id;
      this.render();
    });
  }

  async remove(r) {
    if (!confirm(`Delete the recording "${r.name}"? This cannot be undone.`)) return;
    await this.handlers.guarded(async () => {
      await recordingsApi.remove(r.recording_id);
      this.chosen = this.chosen.filter((c) => c !== r.recording_id);
      await this.refresh();
    });
  }

  async importFile(fileObject) {
    if (!fileObject) return;
    await this.handlers.guarded(async () => {
      const summary = await recordingsApi.importFile(await fileObject.arrayBuffer());
      this.handlers.toast(`Imported recording “${summary.name}”`);
      this.query = '';
      await this.refresh();
    });
  }
}
