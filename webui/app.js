(() => {
  const $ = (id) => document.getElementById(id);
  const messages = $('messages');
  const terminal = $('terminal');
  const chatForm = $('chat-form');
  const chatInput = $('chat-input');
  const termForm = $('term-form');
  const termInput = $('term-input');
  const shellSelect = $('shell-select');
  const footConn = $('foot-conn');

  let busy = false;
  let sseOpen = false;
  let pendingJarvis = null;
  const termHistory = [];
  let histPos = 0;

  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));

  function scrollBottom(el) { el.scrollTop = el.scrollHeight; }

  function addChat(role, text) {
    if (pendingJarvis) { pendingJarvis.remove(); pendingJarvis = null; }
    const div = document.createElement('div');
    div.className = 'msg ' + role;
    const label = role === 'user' ? 'TY' : (role === 'jarvis' ? 'J.A.R.V.I.S.' : 'SYSTEM');
    div.innerHTML = `<div class="meta">${label} · ${new Date().toLocaleTimeString('pl-PL')}</div>${esc(text)}`;
    messages.appendChild(div);
    scrollBottom(messages);
  }

  function addTerm(kind, text, ts) {
    let cls = 'tline ' + (kind === 'out' ? 'out' : kind === 'cmd' ? 'cmd' : kind === 'err' ? 'err' : 'log');
    const extra = kind === 'log' && /^Jarvis:/.test(text) ? ' jarvis'
      : kind === 'log' && /^User/.test(text) ? ' user' : '';
    const div = document.createElement('div');
    div.className = cls + extra;
    div.innerHTML = `<span class="ts">${esc(ts || '')}</span>${esc(text)}`;
    terminal.appendChild(div);
    while (terminal.childElementCount > 600) terminal.removeChild(terminal.firstChild);
    scrollBottom(terminal);
  }

  function showThinking() {
    if (pendingJarvis) pendingJarvis.remove();
    pendingJarvis = document.createElement('div');
    pendingJarvis.className = 'msg system';
    pendingJarvis.textContent = '◌ Jarvis analizuje...';
    messages.appendChild(pendingJarvis);
    scrollBottom(messages);
  }

  async function api(path, body) {
    const opts = body === undefined ? {} : {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    };
    const r = await fetch(path, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return r.json();
  }

  async function refreshState() {
    try {
      const s = await api('/api/state');
      const setPill = (id, ok, label) => {
        const el = $(id);
        el.className = 'pill ' + (ok ? 'ok' : 'off');
        el.innerHTML = `<i></i> ${esc(label)}`;
      };
      setPill('pill-ai', s.ai_ready, s.ai_ready ? `AI · ${s.ai_model}` : 'AI OFF');
      setPill('pill-mic', !!s.mic, s.mic ? 'MIC OK' : 'MIC');
      setPill('pill-chrome', s.chrome_extension, s.chrome_extension ? 'CHROME OK' : 'CHROME');
      const voiceBtn = $('btn-voice');
      voiceBtn.textContent = '🎙 GŁOS: ' + (s.voice_enabled ? 'ON' : 'OFF');
      voiceBtn.classList.toggle('active', s.voice_enabled);
      const speakBtn = $('btn-speak');
      speakBtn.textContent = '🔊 MÓW: ' + (s.speak ? 'ON' : 'OFF');
      speakBtn.classList.toggle('active', s.speak);
      $('cwd-label').textContent = s.cwd;
      $('term-prompt').textContent = (shellSelect.value === 'cmd' ? 'C:\\>' : 'PS>');
      $('foot-url').textContent = s.url;
      $('foot-info').textContent = `${s.commands} komend · ${s.apps} aplikacji · ${s.known_messengers.join(', ') || 'brak komunikatorów'}`;
    } catch (e) {
      footConn.innerHTML = '<i class="conn-dot down"></i> ROZŁĄCZONO';
    }
  }

  function connectEvents() {
    const es = new EventSource('/api/events');
    es.onopen = () => {
      sseOpen = true;
      footConn.innerHTML = '<i class="conn-dot"></i> POŁĄCZONO';
    };
    es.onerror = () => {
      sseOpen = false;
      footConn.innerHTML = '<i class="conn-dot down"></i> ŁĄCZENIE...';
    };
    es.onmessage = (ev) => {
      let item;
      try { item = JSON.parse(ev.data); } catch { return; }
      if (item.kind === 'user') {
        addChat('user', item.text);
        addTerm('log', 'User: ' + item.text, item.ts);
      } else if (item.kind === 'log') {
        const m = item.text.match(/^Jarvis:\s*(.*)$/s);
        if (m) addChat('jarvis', m[1]);
        addTerm('log', item.text, item.ts);
      } else {
        addTerm(item.kind, item.text, item.ts);
      }
    };
  }

  chatForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const text = chatInput.value.trim();
    if (!text || busy) return;
    chatInput.value = '';
    busy = true;
    showThinking();
    try {
      const res = await api('/api/command', { text });
      if (pendingJarvis) { pendingJarvis.remove(); pendingJarvis = null; }
      if (!res.ok && res.reply && !sseOpen) addChat('jarvis', res.reply);
    } catch (err) {
      if (pendingJarvis) { pendingJarvis.remove(); pendingJarvis = null; }
      addChat('system', 'Błąd połączenia: ' + err.message);
    } finally {
      busy = false;
      chatInput.focus();
    }
  });

  document.querySelectorAll('#quick button').forEach((btn) => {
    btn.addEventListener('click', () => {
      chatInput.value = btn.dataset.cmd;
      chatForm.requestSubmit();
    });
  });

  termForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const command = termInput.value.trim();
    if (!command) return;
    termInput.value = '';
    termHistory.push(command);
    histPos = termHistory.length;
    try {
      await api('/api/terminal', { command, shell: shellSelect.value });
      refreshState();
    } catch (err) {
      addTerm('err', 'Błąd: ' + err.message);
    }
    termInput.focus();
  });

  termInput.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowUp' && termHistory.length) {
      e.preventDefault();
      histPos = Math.max(0, histPos - 1);
      termInput.value = termHistory[histPos];
    } else if (e.key === 'ArrowDown' && termHistory.length) {
      e.preventDefault();
      histPos = Math.min(termHistory.length, histPos + 1);
      termInput.value = termHistory[histPos] || '';
    }
  });

  shellSelect.addEventListener('change', () => {
    $('term-prompt').textContent = shellSelect.value === 'cmd' ? 'C:\\>' : 'PS>';
  });

  $('btn-voice').addEventListener('click', async () => {
    const s = await api('/api/state');
    await api('/api/voice', { enabled: !s.voice_enabled });
    refreshState();
  });

  $('btn-speak').addEventListener('click', async () => {
    const s = await api('/api/state');
    await api('/api/speak', { enabled: !s.speak });
    refreshState();
  });

  $('btn-help').addEventListener('click', async () => {
    const data = await api('/api/help');
    $('help-list').innerHTML = data.commands.map((c) => `<div>• ${esc(c)}</div>`).join('');
    $('help-modal').hidden = false;
  });
  $('btn-close-help').addEventListener('click', () => { $('help-modal').hidden = true; });
  $('help-modal').addEventListener('click', (e) => {
    if (e.target === $('help-modal')) $('help-modal').hidden = true;
  });

  addChat('system', 'JARVIS online · localhost · pełny dostęp do PC · wpisz polecenie lub użyj konsoli po prawej.');
  refreshState();
  connectEvents();
  chatInput.focus();
})();
