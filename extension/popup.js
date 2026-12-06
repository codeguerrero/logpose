/* global chrome, browser, rotateMessage */
const api = typeof browser !== 'undefined' ? browser : chrome;
const STATUS_URL = 'http://127.0.0.1:3127';
const $ = (id) => document.getElementById(id);

async function statusApi(path) {
  const resp = await fetch(STATUS_URL + path, { cache: 'no-store' });
  const body = await resp.json();
  if (!resp.ok) throw new Error(body.error || 'HTTP ' + resp.status);
  return body;
}

function text(el, value) {
  el.textContent = value;
  return el;
}

async function renderPermission() {
  const granted = await api.permissions.contains({ origins: ['<all_urls>'] });
  $('permission').hidden = granted;
}

async function renderProfiles() {
  const { profile = null, routes = null } = await api.storage.local.get(['profile', 'routes']);
  const select = $('profile');
  select.length = 1;
  for (const p of (routes && routes.profiles) || []) {
    const opt = document.createElement('option');
    opt.value = p.name;
    text(opt, `${p.name} (127.0.0.1:${p.port})`);
    select.append(opt);
  }
  select.value = profile || '';
}

function legClass(line) {
  if (/DIRECT|failed|down|leak|unreachable|not the expected/.test(line)) return 'error';
  if (/not observed yet|no connection yet|inferred/.test(line)) return 'pending';
  if (/^exit: /.test(line) || /observed/.test(line)) return 'ok';
  return 'info';
}

async function renderTab() {
  const [tab] = await api.tabs.query({ active: true, currentWindow: true });
  const legs = $('legs');
  legs.replaceChildren();
  if (!tab) return;
  const saved = (await api.storage.session.get('badge:' + tab.id))['badge:' + tab.id];
  text($('tab-host'), (saved && saved.host) || '—');
  if (!saved) return;
  const lines = saved.badge.title.split('\n');
  for (const line of lines.slice(saved.badge.level === 'direct' || saved.badge.level === 'off' ? 0 : 1)) {
    const li = text(document.createElement('li'), line);
    li.className = legClass(line);
    legs.append(li);
  }
}

async function renderExits() {
  const tbody = $('exits').tBodies[0];
  tbody.replaceChildren();
  try {
    const exits = await statusApi('/api/exits');
    $('router-error').hidden = true;
    const rows = [['direct', exits.direct], ...Object.entries(exits.upstreams || {})];
    for (const [name, e] of rows) {
      const tr = document.createElement('tr');
      tr.append(text(document.createElement('td'), name));
      const value = !e ? 'not probed yet' : !e.ok ? 'down' : `${e.ip}${e.country ? ' · ' + e.country : ''}${e.leak ? ' · LEAK' : ''}`;
      const td = text(document.createElement('td'), value);
      if (e && (!e.ok || e.leak)) td.className = 'error';
      tr.append(td);
      tbody.append(tr);
    }
  } catch (e) {
    text($('router-error'), `Router status unreachable (${e.message}). Is logpose running?`).hidden = false;
  }
}

async function render() {
  await Promise.all([renderPermission(), renderProfiles(), renderTab(), renderExits()]);
}

$('profile').addEventListener('change', async (e) => {
  await api.storage.local.set({ profile: e.target.value || null });
  setTimeout(render, 300);
});
$('grant').addEventListener('click', async () => {
  await api.permissions.request({ origins: ['<all_urls>'] });
  render();
});
$('rotate').addEventListener('click', async () => {
  const button = $('rotate');
  const status = $('rotate-status');
  button.disabled = true;
  status.className = 'pending';
  text(status, 'Reconnecting the VPN… (can take a few minutes)');
  let result;
  try {
    // The custom header is what lets the router tell the extension from a web page.
    const resp = await fetch(STATUS_URL + '/api/vpn/rotate', {
      method: 'POST', cache: 'no-store', headers: { 'X-Logpose-Action': 'rotate-vpn' } });
    result = rotateMessage(resp.status, await resp.json().catch(() => null));
  } catch (e) {
    result = rotateMessage(0, { error: `router unreachable (${e.message})` });
  }
  status.className = result.level;
  text(status, result.text);
  button.disabled = false;
  render();
});
$('refresh').addEventListener('click', async () => {
  await api.runtime.sendMessage({ type: 'refresh' });
  render();
});

api.runtime.sendMessage({ type: 'refresh' }).catch(() => {}).finally(render);
render();
