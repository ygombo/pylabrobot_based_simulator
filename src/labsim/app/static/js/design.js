// Design page (Experiment mode, first step): a conversation with the assistant that starts from a
// broad description ("run X with these instruments to get Y"). The assistant drafts the whole
// experiment (protocol, lab, planned schedule); Build & run creates it, stores the planner's
// schedule and starts the simulation. The conversation then continues on that experiment:
// every change comes back as a proposal with its effect on the planned time.

import { h } from './panels.js';

async function request(method, path, body) {
  const response = await fetch(path, {
    method, headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined,
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : JSON.stringify(data?.detail));
  return data;
}

const clock = (t) => {
  t = Math.round(t || 0);
  const hh = Math.floor(t / 3600), mm = Math.floor((t % 3600) / 60), ss = t % 60;
  return hh ? `${hh}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}` : `${mm}:${String(ss).padStart(2, '0')}`;
};
const fmtValue = (v) => (Array.isArray(v) ? v.join(', ') : String(v));
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
const newThreadId = () => `thr_${Math.random().toString(36).slice(2, 10)}${Date.now().toString(36)}`;

const EXAMPLES = [
  'Make an absorbance standard curve of a yellow dye from 0 to 40 µM on 3 plates, read at 430 nm.',
  'Run an ELISA on 2 plates with a liquid handler, a plate washer, an incubator and an absorbance reader, to get a standard curve at 450 nm.',
  'Cell viability assay: add reagent to 4 plates of cells, incubate 2 hours at 37 °C in a CO2 incubator, then read luminescence.',
];

export class DesignView {
  constructor(root, { experiments, editor, player, simulation, toast, guarded, confirmDiff, showStep }) {
    Object.assign(this, { root, experiments, editor, player, simulation, toast, guarded, confirmDiff, showStep });
    this.status = null;
    this.proposals = [];
    this.labs = new Map();
    this.busy = false;
    this.draft = '';
    this.visible = false;
    const saved = JSON.parse(localStorage.getItem('labsim.thread') || 'null');
    this.thread = saved?.id ? saved : { id: newThreadId(), experiment_id: null };
    // Live runs started from here: keep their status line current without re-rendering the page.
    player.addEventListener('state', () => this.visible && this.updateRunLines());
    player.addEventListener('reset', () => this.visible && this.updateRunLines());
  }

  saveThread() {
    localStorage.setItem('labsim.thread', JSON.stringify(this.thread));
  }

  // The experiment this conversation is about: the last one it created or changed, or the one
  // it was started on.
  experimentId() {
    const applied = [...this.proposals].reverse().find((p) => p.status === 'applied' && p.applied_experiment_id);
    return applied?.applied_experiment_id || this.thread.experiment_id || null;
  }

  async show() {
    this.visible = true;
    await this.refresh();
  }

  hide() {
    this.visible = false;
  }

  async refresh() {
    const [status, proposals, labs] = await Promise.all([
      this.status ? Promise.resolve(this.status) : request('GET', '/api/assistant/status').catch(() => ({ enabled: false, reason: 'unavailable' })),
      request('GET', `/api/assistant/proposals?thread_id=${this.thread.id}`).catch(() => []),
      request('GET', '/api/labs').catch(() => []),
    ]);
    this.status = status;
    this.proposals = proposals;
    this.labs = new Map(labs.map((l) => [l.id, l.name]));
    this.render();
  }

  newConversation(experimentId = null) {
    this.thread = { id: newThreadId(), experiment_id: experimentId };
    this.saveThread();
    this.proposals = [];
    this.draft = '';
    this.render();
  }

  render() {
    const enabled = this.status?.enabled;
    const open = this.experiments.experiment;
    const about = this.experimentId();
    const aboutName = about && (about === open?.id ? open.name : this.experiments.list.find((s) => s.id === about)?.name);
    const head = h('div', { class: 'xp-head' },
      h('div', { class: 'xp-title' }, h('h1', {}, 'What do you want to run?'),
        h('div', { class: 'subtitle' }, 'Describe the experiment in your own words: what to run, on which instruments, and what it should give you. ',
          'The assistant drafts the protocol and the lab; the planner schedules it; Build & run simulates it. Then refine it here.')),
      h('div', { class: 'design-head-actions' },
        h('button', { class: 'btn', onclick: () => this.newConversation() }, 'New conversation')));
    const context = h('div', { class: 'design-context hint' },
      about ? ['Talking about ', h('strong', {}, aboutName || about), '. Changes come back as proposals you can apply and re-run.']
        : ['Talking about a new experiment.'],
      !about && open && h('button', { class: 'link-btn', onclick: () => this.newConversation(open.id) }, `Talk about “${open.name}” instead`));
    const log = h('div', { class: 'design-log' },
      this.proposals.length ? this.proposals.map((p) => this.entry(p)) : this.welcome(enabled),
      this.busy && h('div', { class: 'design-msg ai thinking' }, h('div', { class: 'design-bubble' }, 'Designing… the assistant is writing the protocol and the app is checking and planning it. This can take a minute.')));
    const input = h('textarea', {
      class: 'design-input', rows: 3, disabled: !enabled || this.busy,
      placeholder: !enabled ? 'The assistant is off' : about ? 'Ask for a change: “use 4 plates”, “read at 600 nm too”, “why is it waiting?” (Ctrl+Enter to send)'
        : 'Describe the experiment… (Ctrl+Enter to send)',
      oninput: (e) => { this.draft = e.target.value; },
      onkeydown: (e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); this.send(); } },
    }, this.draft);
    const compose = h('div', { class: 'design-compose' }, input,
      h('button', { class: 'btn primary design-send', disabled: !enabled || this.busy, onclick: () => this.send() }, 'Send'));
    this.root.replaceChildren(h('div', { class: 'design-page' }, head,
      !enabled && h('div', { class: 'notice design-off' }, h('strong', {}, 'The assistant is off: '), this.status?.reason || 'checking…',
        h('div', { class: 'hint' }, 'Everything else works without it: create an experiment from a template with New, or import one in the Protocol step.')),
      context, log, compose));
    log.scrollTop = log.scrollHeight;
    this.updateRunLines();
  }

  welcome(enabled) {
    return h('div', { class: 'design-welcome' },
      h('p', {}, 'For example:'),
      h('div', { class: 'design-examples' }, EXAMPLES.map((text) => h('button', {
        class: 'design-example', disabled: !enabled, onclick: () => { this.draft = text; this.render(); this.root.querySelector('.design-input')?.focus(); },
      }, text))),
      h('p', { class: 'hint' }, 'Values you do not give are filled with typical ones and marked as the assistant\'s choice, so you can see what to check.'));
  }

  entry(p) {
    return h('div', { class: `design-turn ${p.status}`, 'data-proposal': p.id },
      h('div', { class: 'design-msg user' }, h('div', { class: 'design-bubble' }, p.prompt)),
      h('div', { class: 'design-msg ai' }, h('div', { class: 'design-bubble' },
        h('div', { class: 'design-reply' }, p.reply || (p.status === 'failed' ? 'I could not produce a usable proposal. Try saying it differently.' : '')),
        p.kind === 'create' && p.candidate && this.draftCard(p),
        p.kind === 'modify' && this.changeCard(p),
        p.kind === 'scenario' && p.scenario && this.scenarioCard(p),
        p.kind === 'answer' && p.missing_information.length > 0 && this.questions(p),
        p.errors.length > 0 && h('details', { class: 'ai-errors' }, h('summary', {}, `${plural(p.errors.length, 'attempt')} sent back by the app`),
          h('ul', {}, p.errors.map((e) => h('li', {}, e)))))));
  }

  questions(p) {
    return h('div', { class: 'design-questions' }, h('strong', {}, 'To make it yours, tell me:'),
      h('ul', {}, p.missing_information.map((q) => h('li', {}, q))));
  }

  errorsOf(p) {
    return (p.validation?.issues || []).filter((i) => i.severity === 'error');
  }

  // A drafted experiment: what it is, where it runs, how long the planner says it takes.
  draftCard(p) {
    const x = p.candidate;
    const pv = p.preview;
    const errors = this.errorsOf(p);
    // Assay plates: the plates that travel or get read (a reagent plate stays on the deck).
    const plateIds = new Set(x.resources.filter((r) => r.kind === 'plate').map((r) => r.id));
    const plates = new Set(x.operations.filter((o) => ['move_labware', 'detect'].includes(o.type))
      .map((o) => o.parameters.labware).filter((id) => plateIds.has(id))).size;
    const lab = p.lab
      ? h('span', {}, h('span', { class: 'badge info' }, 'new lab'), ` ${p.lab.name}: `,
        p.lab.instruments.filter((i) => !i.id.startsWith('bench_')).map((i) => i.name).join(', '))
      : x.lab_id ? (this.labs.get(x.lab_id) || x.lab_id) : h('span', { class: 'text-warning' }, 'no lab');
    const fact = (label, value) => h('div', { class: 'design-fact' }, h('small', {}, label), h('strong', {}, value));
    return h('div', { class: `design-card ${p.status}` },
      h('div', { class: 'design-card-head' }, h('strong', {}, x.name),
        h('span', { class: 'muted' }, p.designed ? 'protocol written by the assistant' : `from the template ${x.protocol.template}`)),
      x.objective && h('div', { class: 'design-objective' }, x.objective),
      h('div', { class: 'design-facts' },
        fact('Steps', String(x.operations.length)),
        fact('Assay plates', String(plates)),
        fact('Planned time', pv?.complete ? clock(pv.makespan_s) : '—'),
        pv?.bottleneck && fact('Busiest', `${pv.bottleneck} ${Math.round(pv.bottleneck_utilization * 100)}%`)),
      h('div', { class: 'design-lab' }, h('small', { class: 'muted' }, 'Lab: '), lab),
      x.protocol.procedure?.length > 0 && h('details', { class: 'design-outline', open: p.status === 'pending' },
        h('summary', {}, 'Protocol outline'), h('ol', {}, x.protocol.procedure.map((step) => h('li', {}, step)))),
      p.values.length > 0 && this.values(p),
      p.assumptions.length > 0 && h('div', { class: 'design-assumed' }, h('strong', {}, 'Chosen by the assistant: '), p.assumptions.join('; ')),
      p.missing_information.length > 0 && this.questions(p),
      errors.length > 0 && h('div', { class: 'design-errors' }, h('strong', {}, `${plural(errors.length, 'problem')} to fix before it can run:`),
        h('ul', {}, errors.slice(0, 6).map((i) => h('li', {}, i.message)))),
      this.draftActions(p, errors.length));
  }

  values(p) {
    return h('table', { class: 'ai-values' }, p.values.map((v) => h('tr', {},
      h('td', {}, v.name), h('td', {}, `${fmtValue(v.value)}${v.unit ? ` ${v.unit}` : ''}`),
      h('td', {}, v.source === 'user'
        ? h('span', { class: 'src src-user', title: 'Matched in your message' }, `you said “${v.quote}”`)
        : h('span', { class: 'src src-ai_recommendation' }, 'assistant\'s choice')))));
  }

  draftActions(p, errors) {
    if (p.status === 'pending') {
      return h('div', { class: 'button-row tight design-actions' },
        h('button', { class: 'btn primary design-build-run', disabled: errors > 0, title: errors ? 'Fix the problems first (ask the assistant, or build it and edit the protocol)' : 'Create it, store the best schedule and start the simulation',
          onclick: () => this.accept(p, true) }, '▶ Build & run'),
        h('button', { class: 'btn design-build', onclick: () => this.accept(p, false), title: 'Create it and open the protocol' }, 'Build only'),
        h('button', { class: 'btn subtle design-discard', onclick: () => this.reject(p) }, 'Discard'));
    }
    if (p.status === 'superseded') return h('div', { class: 'ai-status superseded' }, 'Replaced by the revised draft below');
    if (p.status === 'applied') return this.appliedLine(p);
    return p.status === 'rejected' ? h('div', { class: 'ai-status rejected' }, 'Discarded') : null;
  }

  appliedLine(p) {
    return h('div', { class: 'design-applied' },
      h('span', { class: 'text-ok' }, p.kind === 'create' ? '✓ Created' : `✓ Applied as version ${p.applied_version}`),
      p.run_id && h('span', { class: 'design-run', 'data-run': p.run_id }),
      h('button', { class: 'link-btn', onclick: () => this.open(p, 'protocol') }, 'Protocol'),
      h('button', { class: 'link-btn', onclick: () => this.open(p, 'schedule') }, 'Schedule'),
      h('button', { class: 'link-btn', onclick: () => this.open(p, 'run') }, p.run_id ? 'Run and results' : 'Run'));
  }

  // A change to the experiment, with its effect on the planned time.
  changeCard(p) {
    const pv = p.preview;
    const errors = this.errorsOf(p);
    const delta = pv?.before_s != null && pv.complete ? pv.makespan_s - pv.before_s : null;
    return h('div', { class: `design-card ${p.status}` },
      p.change_summaries.length > 0 && h('ul', { class: 'ai-changes' }, p.change_summaries.map((c) => h('li', {}, c))),
      p.values.length > 0 && this.values(p),
      delta != null && h('div', { class: `design-delta ${delta < -0.5 ? 'text-ok' : delta > 0.5 ? 'text-warning' : ''}` },
        `Planned time ${clock(pv.before_s)} → ${clock(pv.makespan_s)}`, Math.abs(delta) > 0.5 ? ` (${delta < 0 ? '−' : '+'}${clock(Math.abs(delta))})` : ' (no change)'),
      p.assumptions.length > 0 && h('div', { class: 'design-assumed' }, h('strong', {}, 'Chosen by the assistant: '), p.assumptions.join('; ')),
      p.missing_information.length > 0 && this.questions(p),
      errors.length > 0 && h('div', { class: 'design-errors' }, h('strong', {}, `After this change: ${plural(errors.length, 'error')}`),
        h('ul', {}, errors.slice(0, 4).map((i) => h('li', {}, i.message)))),
      p.status === 'pending' ? h('div', { class: 'button-row tight design-actions' },
        h('button', { class: 'btn primary design-apply-run', disabled: errors.length > 0, onclick: () => this.accept(p, true) }, '▶ Apply & re-run'),
        h('button', { class: 'btn', onclick: () => this.accept(p, false, true) }, 'Review diff…'),
        h('button', { class: 'btn subtle design-discard', onclick: () => this.reject(p) }, 'Discard'))
        : p.status === 'applied' ? this.appliedLine(p)
          : h('div', { class: `ai-status ${p.status}` }, { rejected: 'Discarded', superseded: 'Replaced' }[p.status] || ''));
  }

  scenarioCard(p) {
    const s = p.scenario;
    return h('div', { class: `design-card ${p.status}` },
      h('div', { class: 'design-card-head' }, h('strong', {}, `What-if: ${s.name}`)),
      s.rationale && h('div', { class: 'hint' }, s.rationale),
      s.makespan_s != null
        ? h('div', { class: s.delta_s < -0.5 ? 'text-ok' : s.delta_s > 0.5 ? 'text-warning' : '' }, `Planned ${clock(s.makespan_s)} against ${clock(s.baseline_s)} now`)
        : h('div', { class: 'text-error' }, 'It cannot be planned as it stands.'),
      p.status === 'pending'
        ? h('div', { class: 'button-row tight design-actions' },
          h('button', { class: 'btn primary', onclick: () => this.accept(p, false) }, 'Add to What-if'),
          h('button', { class: 'btn subtle design-discard', onclick: () => this.reject(p) }, 'Discard'))
        : p.status === 'applied' && h('div', { class: 'design-applied' }, h('span', { class: 'text-ok' }, '✓ Added to the What-if scenarios'),
          h('button', { class: 'link-btn', onclick: () => this.open(p, 'whatif') }, 'Show it')));
  }

  // The status of a run started from this conversation, kept current while it runs.
  updateRunLines() {
    for (const el of this.root.querySelectorAll('.design-run[data-run]')) {
      const id = el.dataset.run;
      const player = this.player;
      if (player.run?.id !== id) {
        el.textContent = ' · simulated';
        el.className = 'design-run muted';
        continue;
      }
      const s = player.latest;
      const reads = (s.measurements || []).length;
      if (player.live) {
        el.textContent = ` · simulation running ${clock(player.liveClock())}`;
        el.className = 'design-run text-accent';
      } else {
        el.textContent = ` · simulation ${s.status || 'finished'} in ${clock(player.end)}${reads ? `, ${plural(reads, 'plate read')}` : ''}`;
        el.className = `design-run ${s.status === 'completed' ? 'text-ok' : 'text-warning'}`;
      }
      el.dataset.run = id;
    }
  }

  async send() {
    const prompt = this.draft.trim();
    if (!prompt || this.busy) return;
    this.busy = true;
    this.saveThread();
    this.render();
    try {
      await request('POST', '/api/assistant/proposals', {
        prompt, thread_id: this.thread.id, experiment_id: this.experimentId(), lab_id: this.editor.lab?.id || null,
      });
      this.draft = '';
    } catch (e) {
      this.toast(e.message, 'error');
    } finally {
      this.busy = false;
      await this.refresh();
    }
  }

  async accept(p, run, review = false) {
    if (review && !(await this.confirmDiff(p))) return;
    await this.guarded(async () => {
      const body = p.kind === 'scenario' ? undefined : { run, speed: this.simulation.speed ?? null };
      const result = await request('POST', `/api/assistant/proposals/${p.id}/apply`, body);
      if (p.kind === 'scenario') {
        this.toast(`Added “${p.scenario.name}” to the What-if scenarios`);
        await this.refresh();
        return;
      }
      this.thread.experiment_id = result.experiment.id;
      this.saveThread();
      await this.experiments.refreshList();
      await this.experiments.load(result.experiment.id);
      if (result.run) {
        this.toast(`${p.kind === 'create' ? `Created “${result.experiment.name}”` : `Applied as version ${result.experiment.version}`}; the simulation is running`);
        this.showStep('run');
        await this.simulation.view(result.run.id);
      } else {
        if (result.run_error) this.toast(`Created, but not started: ${result.run_error}`, 'error');
        else this.toast(p.kind === 'create' ? `Created “${result.experiment.name}”` : `Applied as version ${result.experiment.version}`);
        this.showStep(result.run_error || p.kind === 'create' ? 'protocol' : 'schedule');
      }
      await this.refresh();
    });
  }

  async reject(p) {
    await this.guarded(async () => {
      await request('POST', `/api/assistant/proposals/${p.id}/reject`);
      await this.refresh();
    });
  }

  async open(p, step) {
    const id = p.applied_experiment_id;
    await this.guarded(async () => {
      if (id && this.experiments.experiment?.id !== id) await this.experiments.load(id);
      if (step === 'run' && p.run_id && this.player.run?.id !== p.run_id) await this.simulation.view(p.run_id);
      this.showStep(step);
    });
  }
}
