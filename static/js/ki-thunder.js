// Thunder search (Ctrl K) and the Thunder AI drawer. Markup lives in base.html;
// matching and permissions are server-side (clients/services/thunder.py).
(function () {
  const root = document.getElementById('thunder');
  if (!root) return;
  const input = document.getElementById('thunderInput');
  const list = document.getElementById('thunderResults');
  const searchUrl = root.dataset.searchUrl;
  const askUrl = root.dataset.askUrl || '';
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
  function paint() {
    logEl.innerHTML = '';
    if (!history.length) bubble('assistant', 'Ask me anything about your book — e.g. **Drive link for Ramesh Patil**, **task updates on Sunita Joshi**, **health renewals due this month**, **who sold the most life insurance this FY**.', 'kn-ai-hint');
    history.forEach(t => bubble(t.role, t.text));
  }
  function openAi() { ai.hidden = false; store(OPEN, 1); paint(); box.focus(); }
  function closeAi() { ai.hidden = true; store(OPEN); }

  async function send(q) {
    q = (q || '').trim();
    if (!q || busy) return;
    busy = true;
    if (!history.length) logEl.innerHTML = '';
    history.push({role: 'user', text: q});
    bubble('user', q);
    const wait = bubble('assistant', 'Looking it up…', 'kn-ai-wait');
    try {
      const res = await fetch(askUrl, {
        method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
        body: JSON.stringify({messages: history}),
      });
      const data = await res.json().catch(() => ({}));
      wait.remove();
      if (!res.ok || !data.ok) throw new Error(data.error || 'Thunder AI is unavailable right now — try again.');
      history.push({role: 'assistant', text: data.reply});
      store(HIST, history);
      bubble('assistant', data.reply);
    } catch (e) {
      wait.remove();
      history.pop();  // the question was not answered; hand it back
      box.value = q;
      bubble('assistant', e.message || 'Network error — try again.', 'kn-ai-error');
    } finally {
      busy = false;
    }
  }

  form.addEventListener('submit', e => { e.preventDefault(); const q = box.value; box.value = ''; send(q); });
  box.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); } });
  document.getElementById('thunderAiClose').addEventListener('click', closeAi);
  document.getElementById('thunderAiNew').addEventListener('click', () => { history = []; store(HIST); paint(); box.focus(); });
  document.querySelectorAll('[data-thunder-ai]').forEach(b => b.addEventListener('click', () => ai.hidden ? openAi() : closeAi()));
  document.addEventListener('keydown', e => { if (e.key === 'Escape' && !ai.hidden && root.hidden) closeAi(); });
  if (load(OPEN, 0)) openAi();  // stays open across the links it gives you
})();
