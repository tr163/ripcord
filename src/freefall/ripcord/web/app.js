/* Ripcord Flight Deck frontend: talks only to the local control API. */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const transcript = $('transcript');
  const input = $('taskInput');
  const form = $('taskForm');
  const sendBtn = $('sendBtn');
  const stopBtn = $('stopBtn');
  const bootTemplate = $('bootCard') ? $('bootCard').cloneNode(true) : null;

  const state = { busy: false, connected: false, started: false, history: false, filter: '', firstStatus: true };

  // ---------------------------------------------------------------- helpers
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function showToast(message) {
    const toast = $('toast');
    toast.textContent = message;
    toast.classList.add('show');
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => toast.classList.remove('show'), 4200);
  }

  function fmtUptime(sec) {
    sec = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    const pad = (n) => String(n).padStart(2, '0');
    return h ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
  }

  async function getJSON(url, opts) {
    const response = await fetch(url, opts);
    let data = null;
    try { data = await response.json(); } catch (err) { /* non-JSON error body */ }
    if (!response.ok) throw new Error((data && data.error) || `HTTP ${response.status}`);
    return data;
  }

  function nearBottom() {
    return transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 160;
  }

  function append(node, force) {
    const stick = force || nearBottom();
    transcript.appendChild(node);
    if (stick) transcript.scrollTop = transcript.scrollHeight;
  }

  function clearBoot() {
    const boot = $('bootCard');
    if (boot) boot.remove();
  }

  // ------------------------------------------------------------- transcript
  function splitLine(line) {
    const m = String(line).match(/^\[\s*([\d.]+)\]\s?(.*)$/s);
    return m ? { ts: m[1], body: m[2] } : { ts: '', body: String(line) };
  }

  function classify(line) {
    const raw = String(line).replace(/^\[\s*[\d.]+\]\s*/, '');
    if (/^cmd\s/.test(raw)) return 'cmd';
    if (/^gate:|^step_done/.test(raw)) return 'gate';
    if (/^observer/.test(raw)) return 'observer';
    if (/^reflector/.test(raw)) return 'reflector';
    if (/^supervisor/.test(raw)) return 'supervisor';
    if (/^queued|^\[queued\]/.test(raw)) return 'queued';
    if (/^task:/.test(raw)) return 'task-line';
    if (/^result:/.test(raw)) return 'result-line';
    if (/^say:/.test(raw)) return 'say';
    if (/error|failed|refused|unavailable|KILL/i.test(raw)) return 'error';
    return '';
  }

  function addLog(line, opts = {}) {
    if (!opts.muted) clearBoot();
    const { ts, body } = splitLine(line);
    const kind = classify(line);
    const row = el('div', `line ${kind}${opts.muted ? ' chip-line' : ''}`.trim());
    if (ts) row.appendChild(el('span', 'ts', `+${ts}s`));
    row.appendChild(el('span', 'body', body));
    append(row, opts.force);
  }

  function addTask(task) {
    clearBoot();
    const card = el('div', 'task-card');
    card.appendChild(el('span', 'tag', 'TASK'));
    card.appendChild(el('span', 'task-text', task.text || ''));
    const time = new Date().toLocaleTimeString('en-GB', { hour12: false });
    card.appendChild(el('span', 'task-time', time));
    append(card, true);
  }

  function addResult(ev) {
    clearBoot();
    const status = ev.status || 'result';
    const card = el('div', `result-card ${status}`);
    card.appendChild(el('span', 'verdict', status.replace('_', ' ')));
    const summary = ev.summary || ev.error || (status === 'cancelled' ? 'Task cancelled.' : 'No summary');
    card.appendChild(el('span', 'result-text', summary));
    const meta = `${ev.turns ?? '—'} TURN(S) · ${ev.commands ?? '—'} CMD`;
    card.appendChild(el('span', 'result-meta', meta));
    append(card, true);
  }

  // ---------------------------------------------------------------- status
  function applyStatus(s) {
    state.started = !!s.started;
    state.busy = !!s.busy;
    state.history = !!s.history;
    document.body.classList.toggle('busy', state.busy);

    const mode = $('modePill');
    mode.textContent = s.live ? 'LIVE INPUT' : 'DRY RUN';
    mode.classList.toggle('live', !!s.live);

    const pill = $('statePill');
    pill.classList.remove('ready', 'busy', 'offline');
    let label = 'READY';
    if (!s.started) { label = 'OFFLINE'; pill.classList.add('offline'); }
    else if (s.busy) { label = 'EXECUTING'; pill.classList.add('busy'); }
    else { pill.classList.add('ready'); }
    $('stateText').textContent = label;

    $('modelName').textContent = s.provider || s.model || '—';
    $('modelName').title = s.model || s.provider || '';
    const hedge = Array.isArray(s.hedge) && s.hedge.length ? ` +HEDGE×${s.hedge.length}` : '';
    $('footModel').textContent =
      `${s.model || ''}${hedge}  ·  OBS ${s.observer ? 'ON' : 'OFF'} · REF ${s.reflector ? 'ON' : 'OFF'} · SUP ${s.supervisor ? 'ON' : 'OFF'} · HIST ${s.history ? 'ON' : 'OFF'}`;
    $('uptime').textContent = fmtUptime(s.uptime_s);

    const queueLen = Array.isArray(s.queue) ? s.queue.length : 0;
    sendBtn.disabled = !state.started;
    stopBtn.disabled = !state.busy && queueLen === 0;
    const queueNote = queueLen ? ` · ${queueLen} queued` : '';
    $('hintLine').textContent = state.busy
      ? `Executing${queueNote} — commands stream live; ABORT stops the current run and clears the queue.`
      : (queueLen ? `${queueLen} queued — starting next…` : 'Planner commands stream line-by-line. Submit while busy to queue the next task.');

    if (state.firstStatus && Array.isArray(s.log_tail) && s.log_tail.length && !transcript.querySelector('.task-card')) {
      s.log_tail.slice(-6).forEach((line) => addLog(line, { force: true, muted: true }));
    }
    state.firstStatus = false;
  }

  async function refreshStatus() {
    try {
      applyStatus(await getJSON('/api/status'));
    } catch (err) {
      const pill = $('statePill');
      pill.classList.remove('ready', 'busy', 'offline');
      pill.classList.add('offline');
      $('stateText').textContent = 'OFFLINE';
      sendBtn.disabled = true;
      stopBtn.disabled = true;
    }
  }

  // ----------------------------------------------------------------- board
  let boardBusy = false;

  function renderBoard(b) {
    if (!b || b.enabled === false) {
      $('boardTask').textContent = '—';
      $('boardFrame').textContent = '—';
      $('boardVersion').textContent = 'off';
      $('obsSummary').textContent = 'Blackboard off (start with --observer or --reflector).';
      return;
    }
    $('boardTask').textContent = b.task || '—';
    $('boardVersion').textContent = `v${b.version ?? 0}`;
    const f = b.frame;
    $('boardFrame').textContent = f ? `${f.width || '?'}×${f.height || '?'} #${f.seq}` : '—';

    const planList = $('planList');
    planList.textContent = '';
    const plan = b.plan;
    if (!plan || !Array.isArray(plan.steps) || !plan.steps.length) {
      planList.appendChild(el('li', 'empty', 'No plan yet (start with --supervisor).'));
    } else {
      plan.steps.forEach((step) => {
        const status = step.status || 'pending';
        const li = el('li', `plan-${status}`);
        const mark = status === 'done' ? '✓' : status === 'active' ? '▸' : status === 'blocked' ? '!' : '·';
        li.appendChild(el('span', 'plan-mark', mark));
        const title = `${step.id}. ${step.title}`;
        li.appendChild(el('span', 'plan-text', title));
        if (step.note) li.title = `${title} — ${step.note}`;
        planList.appendChild(li);
      });
    }

    const o = b.observation;
    $('obsSummary').textContent = o ? `${o.app ? o.app + ' — ' : ''}${o.summary || ''}` : 'No observation yet.';
    const changes = $('obsChanges');
    changes.textContent = '';
    if (o && Array.isArray(o.changes)) {
      o.changes.slice(0, 4).forEach((change) => changes.appendChild(el('span', '', change)));
    }

    const list = $('actionList');
    list.textContent = '';
    const actions = (b.actions || []).slice(-6);
    if (!actions.length) {
      list.appendChild(el('li', 'empty', 'No actions queued.'));
    } else {
      actions.forEach((action) => {
        const line = `${action.line || ''}${action.detail ? `  (${action.detail})` : ''}`;
        list.appendChild(el('li', action.ok === false ? 'bad' : '', line));
      });
    }

    const box = $('reflectionBox');
    const ref = b.reflection;
    box.classList.toggle('done', !!(ref && ref.task_completed && !ref.should_continue));
    const target = $('reflectionText');
    if (!ref) {
      target.textContent = 'No verdict yet.';
      target.classList.add('muted');
    } else {
      target.classList.remove('muted');
      const verdict = ref.task_completed ? 'COMPLETE' : (ref.should_continue ? 'CONTINUE' : 'BLOCKED');
      const plan = ref.next_action_plan ? ` — ${ref.next_action_plan}` : '';
      const note = ref.note ? `  (${ref.note})` : '';
      target.textContent = `${verdict} · step ${ref.step ?? '—'}${plan}${note}`;
    }
  }

  async function refreshBoard() {
    if (boardBusy) return;
    boardBusy = true;
    try { renderBoard(await getJSON('/api/board')); } catch (err) { /* API offline */ }
    boardBusy = false;
  }

  // --------------------------------------------------------------- history
  let historyBusy = false;

  function summarizeHistory(ev) {
    const d = ev.data || {};
    switch (ev.kind) {
      case 'action': return `${d.line || ''}${d.ok === false ? '  [FAIL]' : ''}`;
      case 'observation': return `${d.app ? d.app + ' — ' : ''}${d.summary || ''}`;
      case 'reflection': {
        const verdict = d.task_completed ? 'complete' : (d.should_continue ? 'continue' : 'blocked');
        return `${verdict}${d.next_action_plan ? ': ' + d.next_action_plan : (d.note ? ': ' + d.note : '')}`;
      }
      case 'task': return d.task || '';
      case 'intent': return `${d.source || ''}: ${d.text || ''}`;
      case 'frame':
      case 'frame_mark': return `seq ${d.seq ?? '?'} · ${d.width || '?'}×${d.height || '?'}`;
      default: return JSON.stringify(d).slice(0, 120);
    }
  }

  function fmtWall(ts) {
    try { return new Date(ts * 1000).toLocaleTimeString('en-GB', { hour12: false }); } catch (err) { return ''; }
  }

  async function refreshHistory() {
    if (historyBusy) return;
    historyBusy = true;
    try {
      const q = new URLSearchParams({ limit: '24' });
      if (state.filter) q.set('kind', state.filter);
      const data = await getJSON(`/api/history?${q.toString()}`);
      const list = $('historyList');
      list.textContent = '';
      const events = (data.events || []).slice().reverse();
      if (!events.length) {
        list.appendChild(el('li', 'empty', state.filter ? 'No matching events.' : 'No archived events. Start with --history.'));
      } else {
        events.forEach((ev) => {
          const li = el('li', `kind-${ev.kind || ''}`);
          li.appendChild(el('span', 'h-time', fmtWall(ev.ts)));
          li.appendChild(el('span', 'h-kind', ev.kind || ''));
          const text = summarizeHistory(ev);
          const span = el('span', 'h-text', text);
          span.title = text;
          li.appendChild(span);
          list.appendChild(li);
        });
      }
    } catch (err) { /* API offline */ }
    historyBusy = false;
  }

  // ------------------------------------------------------------------- SSE
  let source = null;

  function setConnected(on) {
    state.connected = on;
    const conn = $('conn');
    conn.classList.toggle('on', on);
    $('connText').textContent = on ? 'LIVE LINK' : 'LINK LOST';
  }

  function applyBusyFromEvent(busy) {
    state.busy = busy;
    document.body.classList.toggle('busy', busy);
    sendBtn.disabled = !state.started;
    stopBtn.disabled = !busy;
  }

  function handleEvent(ev) {
    switch (ev.type) {
      case 'status':
        applyStatus(ev);
        break;
      case 'log':
        addLog(ev.line);
        break;
      case 'task':
        addTask(ev);
        applyBusyFromEvent(true);
        refreshBoard();
        break;
      case 'queued':
        addLog(`[queued] #${ev.id} position ${ev.position} — ${ev.text || ''}`);
        refreshStatus();
        break;
      case 'queue_clear':
        addLog(`[queue] cleared #${ev.id}`);
        break;
      case 'continuing':
        addLog(`[continuing] segment ${ev.segment}/${ev.max_segments} after ${ev.reason}`);
        refreshStatus();
        break;
      case 'result':
        addResult(ev);
        applyBusyFromEvent(false);
        refreshBoard();
        refreshHistory();
        refreshStatus();
        break;
      case 'observer':
        $('obsSummary').textContent = `${ev.app ? ev.app + ' — ' : ''}${ev.summary || ''}`;
        break;
      case 'observer_error':
        addLog(`[observer] error: ${ev.error || ''}`);
        break;
      default:
        break;
    }
  }

  function connect() {
    if (source) source.close();
    source = new EventSource('/api/events');
    source.onopen = () => setConnected(true);
    source.onerror = () => setConnected(false);
    source.onmessage = (e) => {
      let ev = null;
      try { ev = JSON.parse(e.data); } catch (err) { return; }
      if (ev && typeof ev === 'object') handleEvent(ev);
    };
  }

  // ----------------------------------------------------------------- input
  function autoGrow() {
    input.style.height = 'auto';
    input.style.height = `${Math.min(input.scrollHeight, 150)}px`;
  }

  input.addEventListener('input', autoGrow);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      form.requestSubmit();
    } else if (e.key === 'Escape') {
      input.value = '';
      autoGrow();
    }
  });

  let submitting = false;

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const text = input.value.trim();
    if (!text || submitting) return;
    submitting = true;
    try {
      const response = await fetch('/api/task', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text }),
      });
      let data = {};
      try { data = await response.json(); } catch (err) { /* ignore */ }
      if (!response.ok) {
        showToast(data.error || `Request failed (${response.status})`);
        return;
      }
      input.value = '';
      autoGrow();
      if (data.state === 'queued') {
        showToast(data.duplicate ? `Already queued (#${data.id})` : `Queued #${data.id} at position ${data.position}`);
      } else if (!state.connected) {
        clearBoot();
        addTask({ text });
        applyBusyFromEvent(true);
      }
    } catch (err) {
      showToast('Control API unreachable — is `ripcord api` still running?');
    } finally {
      submitting = false;
    }
  });

  stopBtn.addEventListener('click', async () => {
    stopBtn.disabled = true;
    try {
      await fetch('/api/stop', { method: 'POST' });
    } catch (err) {
      showToast('Stop request failed');
    }
    refreshStatus();
  });

  $('clearBtn').addEventListener('click', () => {
    transcript.textContent = '';
    if (bootTemplate) transcript.appendChild(bootTemplate.cloneNode(true));
  });

  $('boardRefresh').addEventListener('click', refreshBoard);
  document.querySelectorAll('.filter').forEach((button) => {
    button.addEventListener('click', () => {
      document.querySelectorAll('.filter').forEach((b) => b.classList.remove('active'));
      button.classList.add('active');
      state.filter = button.dataset.kind || '';
      refreshHistory();
    });
  });

  // ------------------------------------------------------------------ boot
  setConnected(false);
  connect();
  refreshStatus();
  refreshBoard();
  refreshHistory();
  setInterval(refreshStatus, 2500);
  setInterval(() => {
    if (!document.hidden) {
      refreshBoard();
      if (state.history) refreshHistory();
    }
  }, 6000);
})();
