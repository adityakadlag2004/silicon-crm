// Thunder search (Ctrl K) and the Thunder AI drawer. Markup lives in base.html;
// matching and permissions are server-side (clients/services/thunder.py).
(function () {
  const root = document.getElementById('thunder');
  if (!root) return;
  const input = document.getElementById('thunderInput');
  const list = document.getElementById('thunderResults');
  const searchUrl = root.dataset.searchUrl;
  const askUrl = root.dataset.askUrl || '';
  const actUrl = root.dataset.actUrl || '';
  const csrf = root.dataset.csrf;
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const store = (k, v) => { try { v === undefined ? sessionStorage.removeItem(k) : sessionStorage.setItem(k, JSON.stringify(v)); } catch (e) {} };
  const load = (k, d) => { try { return JSON.parse(sessionStorage.getItem(k)) ?? d; } catch (e) { return d; } };

  // ── Palette ────────────────────────────────────────────────────────────
  let items = [], active = 0, seq = 0, timer = null;
  const RECENT = 'thunderRecent';
  const recent = () => { try { return JSON.parse(localStorage.getItem(RECENT)) || []; } catch (e) { return []; } };
  function remember(it) {
    if (!it.url) return;
    const r = recent().filter(x => x.url !== it.url);
    r.unshift({label: it.label, sub: it.sub, icon: it.icon, url: it.url, kind: it.kind});
    try { localStorage.setItem(RECENT, JSON.stringify(r.slice(0, 6))); } catch (e) {}
  }

  function openPalette(q) {
    root.hidden = false;
    document.body.classList.add('kn-thunder-on');
    input.value = q || '';
    input.focus();
    run();
  }
  function closePalette() {
    root.hidden = true;
    document.body.classList.remove('kn-thunder-on');
  }

  const GROUPS = {page: 'Pages', client: 'Clients', lead: 'Leads', policy: 'Policies', employee: 'Team', ask: 'Thunder AI', recent: 'Recent'};
  function render(groups) {
    items = [];
    let html = '';
    for (const [kind, rows] of groups) {
      if (!rows.length) continue;
      html += `<div class="kn-thunder-group">${GROUPS[kind]}</div>`;
      for (const it of rows) {
        const i = items.push(it) - 1;
        html += `<a class="kn-thunder-item" role="option" id="thunder-opt-${i}" data-i="${i}" href="${esc(it.url || '#')}">
          <i class="bi bi-${esc(it.icon)}"></i><span class="kn-thunder-label">${esc(it.label)}</span>
          <span class="kn-thunder-sub">${esc(it.sub || '')}</span></a>`;
      }
    }
    const q = input.value.trim();
    list.innerHTML = html || `<div class="kn-thunder-empty">${q ? `Nothing matches “${esc(q)}”.` : 'Type a page, client name, phone, PAN or policy number.'}</div>`;
    setActive(0);
  }
  function setActive(i) {
    if (!items.length) return;
    active = (i + items.length) % items.length;
    list.querySelectorAll('.kn-thunder-item').forEach(a => a.classList.toggle('active', +a.dataset.i === active));
    const el = document.getElementById(`thunder-opt-${active}`);
    el && el.scrollIntoView({block: 'nearest'});
    input.setAttribute('aria-activedescendant', el ? el.id : '');
  }
  function choose(i) {
    const it = items[i];
    if (!it) return;
    if (it.kind === 'ask') { closePalette(); openAi(); send(it.q); return; }
    remember(it);
    window.location.href = it.url;
  }

  function run() {
    const q = input.value.trim();
    clearTimeout(timer);
    if (!q) { render([['recent', recent()]]); return; }
    const ask = askUrl && q.length >= 3 ? [{kind: 'ask', q, icon: 'stars', label: `Ask Thunder AI: “${q}”`, sub: 'answers from your data'}] : [];
    timer = setTimeout(async () => {
      const mine = ++seq;
      try {
        const res = await fetch(`${searchUrl}?q=${encodeURIComponent(q)}`, {credentials: 'same-origin'});
        if (!res.ok || mine !== seq) return;
        const data = await res.json();
        if (mine !== seq) return;
        const by = k => data.records.filter(r => r.kind === k);
        // A record whose name was typed beats a page that merely shares a word.
        const order = data.records.length && !data.pages.some(p => p.label.toLowerCase().startsWith(q.toLowerCase()))
          ? [['client', by('client')], ['lead', by('lead')], ['policy', by('policy')], ['employee', by('employee')], ['page', data.pages]]
          : [['page', data.pages], ['client', by('client')], ['lead', by('lead')], ['policy', by('policy')], ['employee', by('employee')]];
        render([...order, ['ask', ask]]);
      } catch (e) { /* offline: leave the last results up */ }
    }, 120);
  }

  input.addEventListener('input', run);
  input.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown') { e.preventDefault(); setActive(active + 1); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setActive(active - 1); }
    else if (e.key === 'Enter') { e.preventDefault(); choose(active); }
    else if (e.key === 'Escape') { closePalette(); }
  });
  list.addEventListener('click', e => {
    const a = e.target.closest('.kn-thunder-item');
    if (!a) return;
    if (e.ctrlKey || e.metaKey || e.shiftKey) { remember(items[+a.dataset.i]); return; }  // new tab: let the browser do it
    e.preventDefault();
    choose(+a.dataset.i);
  });
  list.addEventListener('mousemove', e => {
    const a = e.target.closest('.kn-thunder-item');
    if (a && +a.dataset.i !== active) setActive(+a.dataset.i);
  });
  root.addEventListener('mousedown', e => { if (e.target === root) closePalette(); });
  root.querySelector('[data-thunder-close]').addEventListener('click', closePalette);
  document.querySelectorAll('[data-thunder-open]').forEach(b => b.addEventListener('click', () => openPalette()));
  document.addEventListener('keydown', e => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) || e.target.isContentEditable;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); root.hidden ? openPalette() : closePalette(); }
    else if (e.key === '/' && !typing && root.hidden) { e.preventDefault(); openPalette(); }
  });

  // ── Thunder AI drawer (admins only: the markup is absent otherwise) ────
  const ai = document.getElementById('thunderAi');
  if (!ai || !askUrl) return;
  const logEl = document.getElementById('thunderAiLog');
  const form = document.getElementById('thunderAiForm');
  const box = document.getElementById('thunderAiInput');
  const HIST = 'thunderAiHistory', OPEN = 'thunderAiOpen';
  let history = load(HIST, []), busy = false;

  // Markdown the assistant is asked to write: paragraphs, bullets, **bold**,
  // `code`, [text](url). Escaped first; only in-app or https links survive,
  // and nothing is ever rendered as an image (no request leaves on render).
  function md(text) {
    const inline = s => esc(s)
      .replace(/\[([^\]]+)\]\(((?:\/(?![\/\\])|https:\/\/)[^\s)]*)\)/g, (m, t, u) =>
        `<a href="${u}"${u.startsWith('/') ? '' : ' target="_blank" rel="noopener noreferrer"'}>${t}</a>`)
      .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
      .replace(/`([^`]+)`/g, '<code>$1</code>');
    return text.split(/\n{2,}/).map(block => {
      const lines = block.split('\n');
      if (lines.every(l => /^\s*[-*•] /.test(l))) return '<ul>' + lines.map(l => `<li>${inline(l.replace(/^\s*[-*•] /, ''))}</li>`).join('') + '</ul>';
      return '<p>' + lines.map(l => /^\s*[-*•] /.test(l) ? '• ' + inline(l.replace(/^\s*[-*•] /, '')) : inline(l)).join('<br>') + '</p>';
    }).join('');
  }
  function bubble(role, text, cls) {
    const d = document.createElement('div');
    d.className = `kn-ai-msg kn-ai-${role}` + (cls ? ' ' + cls : '');
    d.innerHTML = role === 'assistant' ? md(text) : esc(text).replace(/\n/g, '<br>');
    logEl.appendChild(d);
    logEl.scrollTop = logEl.scrollHeight;
    return d;
  }
  // A change the bot drafted: nothing is saved until Confirm (services/assistant.py).
  function card(entry, a) {
    const d = document.createElement('div');
    d.className = 'kn-ai-card';
    const foot = () => a.state === 'done'
      ? `<span class="kn-ai-card-ok"><i class="bi bi-check-circle-fill"></i> ${esc(a.result.message)}</span>`
        + (a.result.url ? ` <a href="${esc(a.result.url)}">Open</a>` : '')
      : a.state === 'cancelled' ? '<span class="kn-ai-card-off">Cancelled — nothing was saved</span>'
      : `<button type="button" class="kn-ai-confirm">Confirm</button><button type="button" class="kn-ai-cancel">Cancel</button>`
        + (a.error ? `<span class="kn-ai-card-err">${esc(a.error)}</span>` : '');
    const draw = () => {
      d.innerHTML = `<div class="kn-ai-card-title"><i class="bi bi-pencil-square"></i> ${esc(a.title)}</div>
        <ul>${a.lines.map(l => `<li>${esc(l)}</li>`).join('')}</ul><div class="kn-ai-card-foot">${foot()}</div>`;
    };
    d.addEventListener('click', async e => {
      if (e.target.closest('.kn-ai-cancel')) { a.state = 'cancelled'; store(HIST, history); draw(); return; }
      const btn = e.target.closest('.kn-ai-confirm');
      if (!btn) return;
      btn.disabled = true; btn.textContent = 'Saving…';
      try {
        const res = await fetch(actUrl, {
          method: 'POST', credentials: 'same-origin',
          headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
          body: JSON.stringify({token: a.token}),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) throw new Error(data.error || 'Could not save — try again.');
        a.state = 'done'; a.result = {message: data.message, url: data.url}; delete a.error;
      } catch (err) {
        a.error = err.message;
      }
      store(HIST, history); draw();
    });
    draw();
    logEl.appendChild(d);
    logEl.scrollTop = logEl.scrollHeight;
  }
  // What the bot is told happened to its drafts, so "did you create it?" has an answer.
  const outcome = t => (t.actions || []).map(a => `\n[${a.title}: ${
    a.state === 'done' ? 'confirmed — ' + a.result.message : a.state === 'cancelled' ? 'cancelled by the user' : 'not confirmed yet'}]`).join('');
  const EXAMPLES = ['Drive link for a client', 'Task updates on a client', 'Create a task for a client', 'Health renewals due this month',
                    'Who sold the most life insurance this FY?', 'Overdue tasks of my team'];
  function paint() {
    logEl.innerHTML = '';
    if (!history.length) {
      const w = document.createElement('div');
      w.className = 'kn-ai-welcome';
      w.innerHTML = `<div class="kn-ai-avatar"><i class="bi bi-stars"></i></div>
        <strong>Hi! Ask me anything about your book.</strong>
        <span>Clients, policies, renewals, tasks, sales, leads, team: I read it all, live.</span>
        <div class="kn-ai-chips">${EXAMPLES.map(q => `<button type="button" class="kn-ai-chip">${esc(q)}</button>`).join('')}</div>`;
      w.addEventListener('click', e => {
        const chip = e.target.closest('.kn-ai-chip');
        if (!chip) return;
        // Questions that need a name go to the box to finish; the rest are sent.
        if (/a client/.test(chip.textContent)) { box.value = chip.textContent.replace('a client', ''); box.focus(); }
        else send(chip.textContent);
      });
      logEl.appendChild(w);
    }
    history.forEach(t => { bubble(t.role, t.text); (t.actions || []).forEach(a => card(t, a)); });
  }
  function openAi() { ai.hidden = false; document.body.classList.add('kn-ai-on'); store(OPEN, 1); paint(); box.focus(); }
  function closeAi() { ai.hidden = true; document.body.classList.remove('kn-ai-on'); store(OPEN); stopMic(); }

  async function send(q) {
    q = (q || '').trim();
    if (!q || busy) return;
    busy = true;
    if (!history.length) logEl.innerHTML = '';
    history.push({role: 'user', text: q});
    bubble('user', q);
    const wait = bubble('assistant', '', 'kn-ai-typing');
    wait.innerHTML = '<span></span><span></span><span></span>';
    wait.setAttribute('aria-label', 'Thunder AI is looking it up');
    try {
      const res = await fetch(askUrl, {
        method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
        body: JSON.stringify({messages: history.map(t => ({role: t.role, text: t.text + outcome(t)}))}),
      });
      const data = await res.json().catch(() => ({}));
      wait.remove();
      if (!res.ok || !data.ok) throw new Error(data.error || 'Thunder AI is unavailable right now — try again.');
      const entry = {role: 'assistant', text: data.reply,
                     actions: (data.actions || []).map(a => ({...a, state: 'pending'}))};
      history.push(entry);
      store(HIST, history);
      bubble('assistant', data.reply);
      entry.actions.forEach(a => card(entry, a));
    } catch (e) {
      wait.remove();
      history.pop();  // the question was not answered; hand it back
      box.value = q;
      bubble('assistant', e.message || 'Network error — try again.', 'kn-ai-error');
    } finally {
      busy = false;
    }
  }

  // ── Mic: the browser's own speech recognition (Chrome, Edge, Safari). ──
  // Dictates into the box rather than sending: a misheard client name should
  // be fixable before it is asked. Hidden where the browser has no recogniser.
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const mic = document.getElementById('thunderAiMic');
  let rec = null;
  function stopMic() { if (rec) rec.stop(); }
  if (SR && mic) {
    mic.hidden = false;
    mic.addEventListener('click', () => {
      if (rec) { rec.stop(); return; }
      rec = new SR();
      rec.lang = 'en-IN';
      rec.interimResults = true;
      const before = box.value.trim() ? box.value.trim() + ' ' : '';
      rec.onresult = e => { box.value = before + [...e.results].map(r => r[0].transcript).join(''); grow(); };
      rec.onerror = e => {
        if (e.error === 'not-allowed' || e.error === 'service-not-allowed')
          bubble('assistant', 'Microphone is blocked. Allow it for this site in the browser, then tap the mic again.', 'kn-ai-error');
      };
      rec.onend = () => { rec = null; mic.classList.remove('listening'); mic.setAttribute('aria-pressed', 'false'); box.focus(); };
      mic.classList.add('listening');
      mic.setAttribute('aria-pressed', 'true');
      rec.start();
    });
  }

  const grow = () => { box.style.height = 'auto'; box.style.height = Math.min(box.scrollHeight, 120) + 'px'; };
  box.addEventListener('input', grow);
  form.addEventListener('submit', e => { e.preventDefault(); stopMic(); const q = box.value; box.value = ''; grow(); send(q); });
  box.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); } });
  document.getElementById('thunderAiClose').addEventListener('click', closeAi);
  document.getElementById('thunderAiNew').addEventListener('click', () => { history = []; store(HIST); paint(); box.focus(); });
  document.querySelectorAll('[data-thunder-ai]').forEach(b => b.addEventListener('click', () => ai.hidden ? openAi() : closeAi()));
  document.addEventListener('keydown', e => { if (e.key === 'Escape' && !ai.hidden && root.hidden) closeAi(); });
  if (load(OPEN, 0)) openAi();  // stays open across the links it gives you
})();
