// Assistant panel (right sidebar): natural-language requests -> proposals from labsim.ai.
// Proposals are validated on the server and applied only when the user accepts them.

import { h } from './panels.js';

async function request(method, path, body) {
  const response = await fetch(path, {
    method, headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined,
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : JSON.stringify(data?.detail));
  return data;
}

const fmtValue = (v) => (Array.isArray(v) ? v.join(', ') : String(v));
const clock = (t) => {
  t = Math.round(t || 0);
  const hh = Math.floor(t / 3600), mm = Math.floor((t % 3600) / 60), ss = t % 60;
  return hh ? `${hh}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}` : `${mm}:${String(ss).padStart(2, '0')}`;
};

export class AssistantPanel {
  constructor(root, experiments, editor, { toast, guarded, confirmDiff, onSuggestObjective, onScenario }) {
    this.root = root;
    this.experiments = experiments;
    this.editor = editor;
    this.handlers = { toast, guarded, confirmDiff, onSuggestObjective, onScenario };
    this.status = null;
    this.scope = 'experiment'; // or 'new'
    this.proposals = [];
    this.busy = false;
    this.draft = '';
    experiments.addEventListener('experiment', () => this.refresh());
  }

  async init() {
    this.status = await request('GET', '/api/assistant/status');
    await this.refresh();
  }

  experimentId() {
    return this.scope === 'experiment' ? this.experiments.experiment?.id || null : null;
  }

  async refresh() {
    const id = this.experimentId();
    const all = await request('GET', `/api/assistant/proposals${id ? `?experiment_id=${id}` : ''}`).catch(() => []);
    // "New experiment" shows the creation requests (they have no experiment yet).
    this.proposals = id ? all : all.filter((p) => p.experiment_id === null).slice(-8);
    this.render();
  }

  render() {
    const x = this.experiments.experiment;
    const enabled = this.status?.enabled;
    const header = h('div', { class: 'ai-head' },
      h('div', { class: 'panel-title' }, 'Assistant'),
      enabled
        ? h('div', { class: 'hint' }, `Claude (${this.status.model}) turns requests into proposed changes. Nothing changes until you accept.`)
        : h('div', { class: 'notice' }, 'The assistant is off: ', this.status?.reason || 'checking…',
            h('div', { class: 'hint' }, 'Everything else works without it.')),
      h('div', { class: 'ai-scope' },
        h('label', {}, h('input', { type: 'radio', name: 'ai-scope', checked: this.scope === 'experiment', disabled: !x,
          onchange: () => { this.scope = 'experiment'; this.refresh(); } }), x ? ` About “${x.name}”` : ' No experiment open'),
        h('label', {}, h('input', { type: 'radio', name: 'ai-scope', checked: this.scope === 'new' || !x,
          onchange: () => { this.scope = 'new'; this.refresh(); } }), ' New experiment')));
    const conversation = h('div', { class: 'ai-log' },
      this.proposals.length ? this.proposals.map((p) => this.entry(p))
        : h('p', { class: 'hint' }, this.scope === 'new' || !x
          ? 'Describe an experiment, e.g. “Fluorescence assay on two plates: 200 µL media, 50 µL reagent, 37 °C for 24 h.”'
          : 'Ask for a change (“incubate for 10 minutes”), or a question (“what is the bottleneck?”).'),
      this.busy && h('div', { class: 'ai-thinking' }, 'Thinking… (this can take a little while)'));
    const input = h('textarea', {
      class: 'ai-input', rows: 3, placeholder: enabled ? 'Ask or describe… (Ctrl+Enter to send)' : 'Assistant is off', disabled: !enabled || this.busy,
      oninput: (e) => { this.draft = e.target.value; },
      onkeydown: (e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); this.send(); } },
    }, this.draft);
    const send = h('div', { class: 'button-row tight' },
      h('button', { class: 'btn primary', disabled: !enabled || this.busy, onclick: () => this.send() }, 'Send'));
    this.root.replaceChildren(header, conversation, input, send);
    conversation.scrollTop = conversation.scrollHeight;
  }

  entry(p) {
    const v = p.validation;
    const errors = v ? v.issues.filter((i) => i.severity === 'error').length : 0;
    const warnings = v ? v.issues.filter((i) => i.severity === 'warning').length : 0;
    return h('div', { class: `ai-entry ${p.status}`, dataset: { proposal: p.id } },
      h('div', { class: 'ai-user' }, p.prompt),
      h('div', { class: 'ai-reply' },
        h('div', { class: 'ai-text' }, p.reply || (p.status === 'failed' ? 'I could not produce a usable proposal.' : '')),
        p.missing_information.length > 0 && h('div', { class: 'ai-questions' },
          h('strong', {}, 'I need from you:'), h('ul', {}, p.missing_information.map((q) => h('li', {}, q)))),
        p.values.length > 0 && h('table', { class: 'ai-values' }, p.values.map((val) => h('tr', {},
          h('td', {}, val.name), h('td', {}, `${fmtValue(val.value)}${val.unit ? ` ${val.unit}` : ''}`),
          h('td', {}, val.source === 'user'
            ? h('span', { class: 'src src-user', title: 'Matched in your message' }, `you said “${val.quote}”`)
            : h('span', { class: 'src src-ai_recommendation' }, 'AI recommendation'))))),
        p.change_summaries.length > 0 && h('ul', { class: 'ai-changes' }, p.change_summaries.map((c) => h('li', {}, c))),
        p.kind === 'scenario' && p.scenario && this.scenarioBox(p.scenario),
        p.assumptions.length > 0 && h('div', { class: 'ai-assumptions' }, h('strong', {}, 'Assumed: '), p.assumptions.join('; ')),
        p.notes.length > 0 && h('div', { class: 'hint', title: p.notes.join('\n') }, this.condense(p.notes)),
        p.errors.length > 0 && h('details', { class: 'ai-errors' }, h('summary', {}, `${p.errors.length} attempt${p.errors.length > 1 ? 's' : ''} refused by the app`),
          h('ul', {}, p.errors.map((e) => h('li', {}, e)))),
        v && p.kind !== 'answer' && h('div', { class: errors ? 'text-error' : warnings ? 'text-warning' : 'text-ok' },
          `After this change: ${errors} error${errors === 1 ? '' : 's'}, ${warnings} warning${warnings === 1 ? '' : 's'}`),
        p.suggested_objective && h('button', { class: 'link-btn', onclick: () => this.handlers.onSuggestObjective(p.suggested_objective) },
          `Suggested scheduling objective: ${p.suggested_objective} — show it`),
        this.actions(p)));
  }

  // A proposed what-if scenario, as the app planned it (the model's numbers are never shown).
  scenarioBox(s) {
    const delta = s.delta_s;
    return h('div', { class: 'ai-scenario' },
      h('div', { class: 'section-title' }, `What-if scenario: ${s.name}`),
      s.rationale && h('div', { class: 'hint' }, s.rationale),
      s.makespan_s != null
        ? h('div', { class: delta < -0.5 ? 'text-ok' : delta > 0.5 ? 'text-warning' : '' },
          `Planned ${clock(s.makespan_s)} against ${clock(s.baseline_s)} for the experiment as it is`,
          s.failures?.length ? ' (failures act only when it is simulated)' : '')
        : h('div', { class: 'text-error' }, 'It cannot be planned as it stands.'),
      ...(s.issues || []).map((m) => h('div', { class: 'text-warning' }, `▲ ${m}`)),
      h('div', { class: 'hint' }, 'Adding it stores the scenario in the What-if tab. Nothing is changed or simulated.'));
  }

  // Auto-assignment explains every role; in the card a count is enough (full text on hover).
  condense(notes) {
    const assigned = notes.filter((n) => n.includes(' -> ')).length;
    const other = notes.filter((n) => !n.includes(' -> '));
    return [...other, assigned && `${assigned} instrument role${assigned > 1 ? 's' : ''} assigned`].filter(Boolean).join(' · ');
  }

  actions(p) {
    if (p.status === 'pending') {
      return h('div', { class: 'button-row tight' },
        p.kind === 'modify' && h('button', { class: 'btn primary', onclick: () => this.accept(p, true) }, 'Review diff…'),
        p.kind === 'create' && h('button', { class: 'btn primary', onclick: () => this.accept(p, false) }, 'Create experiment'),
        p.kind === 'scenario' && h('button', { class: 'btn primary', onclick: () => this.accept(p, false) }, 'Add to What-if'),
        h('button', { class: 'btn subtle', onclick: () => this.reject(p) }, 'Reject'));
    }
    if (p.status === 'applied' && p.kind === 'scenario') {
      return h('div', { class: 'ai-status applied' }, 'Added to What-if ',
        h('button', { class: 'link-btn', onclick: () => this.handlers.onScenario?.(p.applied_scenario_id) }, 'show it'));
    }
    const label = { applied: `Applied${p.applied_version ? ` as version ${p.applied_version}` : ''}`, rejected: 'Rejected', failed: 'Failed', answered: '' }[p.status];
    return label ? h('div', { class: `ai-status ${p.status}` }, label) : null;
  }

  async send() {
    const prompt = this.draft.trim();
    if (!prompt || this.busy) return;
    this.busy = true;
    this.render();
    try {
      await request('POST', '/api/assistant/proposals', {
        prompt, experiment_id: this.experimentId(), lab_id: this.editor.lab?.id || null,
      });
      this.draft = '';
    } catch (e) {
      this.handlers.toast(e.message, 'error');
    } finally {
      this.busy = false;
      await this.refresh();
    }
  }

  async accept(p, review) {
    if (review && !(await this.handlers.confirmDiff(p))) return;
    await this.handlers.guarded(async () => {
      const result = await request('POST', `/api/assistant/proposals/${p.id}/apply`);
      if (p.kind === 'scenario') {
        await this.refresh();
        this.handlers.toast(`Added “${p.scenario.name}” to the What-if tab`);
        this.handlers.onScenario?.(result.scenario_id);
        return;
      }
      await this.experiments.refreshList();
      if (p.kind === 'create') this.scope = 'experiment';
      await this.experiments.load(result.experiment.id);
      this.handlers.toast(p.kind === 'create' ? `Created “${result.experiment.name}”` : `Applied as version ${result.experiment.version}`);
    });
  }

  async reject(p) {
    await this.handlers.guarded(async () => {
      await request('POST', `/api/assistant/proposals/${p.id}/reject`);
      await this.refresh();
    });
  }
}
