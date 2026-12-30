// Jarvis Messenger Bridge - safe, local-only bridge between Chrome and Jarvis.
// Runs only when Jarvis opens its temporary localhost endpoint (127.0.0.1:8765).

const BRIDGE = 'http://127.0.0.1:8765';

const SITES = [
  { name: 'WhatsApp',   domains: ['web.whatsapp.com'],    url: 'https://web.whatsapp.com/' },
  { name: 'Messenger',  domains: ['messenger.com', 'facebook.com/messages'], url: 'https://www.messenger.com/' },
  { name: 'Instagram',  domains: ['instagram.com/direct'], url: 'https://www.instagram.com/direct/inbox/' },
  { name: 'Discord',    domains: ['discord.com/app', 'discord.com/channels', 'canary.discord.com'], url: 'https://discord.com/app' },
  { name: 'Slack',      domains: ['app.slack.com'],       url: 'https://app.slack.com/client' },
  { name: 'Telegram',   domains: ['web.telegram.org'],    url: 'https://web.telegram.org/' },
  { name: 'Teams',      domains: ['teams.microsoft.com'], url: 'https://teams.microsoft.com/' }
];

function matches(tabUrl, site) {
  const u = (tabUrl || '').toLowerCase();
  return site.domains.some(d => u.includes(d));
}

function extractPage() {
  const title = document.title || '';
  const url = location.href || '';
  const body = (document.body && document.body.innerText || '')
    .replace(/\s+/g, ' ').trim().slice(0, 1600);
  let unread = 0;
  const attrs = document.querySelectorAll('[aria-label],[title],[data-testid]');
  for (let i = 0; i < Math.min(attrs.length, 400); i++) {
    const el = attrs[i];
    const s = ((el.getAttribute('aria-label') || '') + ' ' +
               (el.getAttribute('title') || '') + ' ' +
               (el.getAttribute('data-testid') || ''));
    if (/unread|nieprzeczytan|new message|nowa wiadomo|badge/i.test(s)) unread++;
  }
  const m = title.match(/\((\d+)\)/);
  if (m) unread = Math.max(unread, parseInt(m[1], 10) || 0);
  const rows = [];
  const sels = [
    '[role="listitem"]', '[data-testid*="chat"]', '[data-testid*="conversation"]',
    'a[href*="/t/"]', 'div[class*="chat-list"] > div', 'div[class*="ChatList"] > div'
  ];
  for (const sel of sels) {
    const nodes = document.querySelectorAll(sel);
    for (let i = 0; i < Math.min(nodes.length, 60); i++) {
      const el = nodes[i];
      const txt = (el.innerText || el.getAttribute('aria-label') || '')
        .replace(/\s+/g, ' ').trim();
      if (txt.length > 3 && txt.length < 240 && !rows.includes(txt)) rows.push(txt);
      if (rows.length >= 8) break;
    }
    if (rows.length >= 8) break;
  }
  return { title, url, unread, rows, body };
}

const LOGIN_HINTS = /zaloguj si[ęe]|log in|sign in|qr code|scan to log/i;

async function waitForTab(tabId, seconds) {
  for (let i = 0; i < seconds * 2; i++) {
    await new Promise(r => setTimeout(r, 500));
    try {
      const tab = await chrome.tabs.get(tabId);
      if (tab.status === 'complete' && tab.title && tab.title !== 'Nowa karta') return tab;
    } catch (e) { return null; }
  }
  return null;
}

async function inspectSite(site, allTabs) {
  let tab = allTabs.find(t => matches(t.url, site));
  let opened = false;
  if (!tab) {
    try {
      tab = await chrome.tabs.create({ url: site.url, active: false });
      opened = true;
      tab = await waitForTab(tab.id, 7) || tab;
    } catch (e) {
      return { name: site.name, logged_in: false, unread: 0, items: [], note: 'could not open tab' };
    }
  }
  try {
    const res = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: extractPage
    });
    const d = (res && res[0] && res[0].result) || {};
    const body = d.body || '';
    const rows = (d.rows || []).map(s => String(s).trim()).filter(Boolean);
    const loggedIn = !(
      (d.url || '').toLowerCase().includes('/login') ||
      (d.url || '').toLowerCase().includes('/signin') ||
      (LOGIN_HINTS.test(body.slice(0, 400)) && rows.length === 0)
    );
    return {
      name: site.name,
      url: d.url || tab.url,
      title: d.title || '',
      logged_in: loggedIn,
      unread: Number(d.unread) || 0,
      items: rows.slice(0, 8),
      body: body.slice(0, 700),
      note: loggedIn ? '' : 'not logged in / login screen'
    };
  } catch (e) {
    return { name: site.name, logged_in: false, unread: 0, items: [], note: String(e) };
  } finally {
    if (opened) {
      try { await chrome.tabs.remove(tab.id); } catch (e) {}
    }
  }
}

let busy = false;
async function poll() {
  if (busy) return;
  try {
    const r = await fetch(BRIDGE + '/poll', { cache: 'no-store' });
    if (!r.ok) return;
    const job = await r.json();
    if (!job || job.task !== 'check' || !Array.isArray(job.sites)) return;
    busy = true;
    const allTabs = await chrome.tabs.query({});
    const findings = [];
    for (const site of job.sites) {
      findings.push(await inspectSite(site, allTabs));
    }
    await fetch(BRIDGE + '/result', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ findings })
    });
  } catch (e) {
    // Jarvis bridge not running - silent.
  } finally {
    busy = false;
  }
}

setInterval(poll, 1500);
