/*
 * logpose extension background (Chrome service worker / Firefox event page).
 *  - Applies the chosen profile: listed hosts go to the router port, without
 *    direct fallback; everything else goes direct.
 *  - Leg 1 (browser -> router): observed from webRequest for each tab's page.
 *  - Legs 2 and 3 (router -> upstream, exit IP): read from the router status
 *    API on 127.0.0.1:3127.
 *  - Shows the result as the toolbar badge of each tab.
 */
/* global chrome, browser, importScripts, matchUpstream, portFromUrl, buildPac, makeFirefoxProxyHandler, badgeFor, BADGE_COLORS */
if (typeof importScripts === 'function' && typeof matchUpstream === 'undefined') importScripts('core.js');

const api = typeof browser !== 'undefined' ? browser : chrome;
// Feature check, not `typeof browser`: Chrome 148+ also defines `browser`, but
// only Firefox has proxy.onRequest (Chrome proxies through a PAC script).
const IS_FIREFOX = !!(api.proxy && api.proxy.onRequest);
const STATUS_URL = 'http://127.0.0.1:3127';
const PAGE_TYPES = { urls: ['<all_urls>'], types: ['main_frame'] };

async function settings() {
  const { profile = null, routes = null } = await api.storage.local.get(['profile', 'routes']);
  const prof = routes && profile ? routes.profiles.find((p) => p.name === profile) || null : null;
  return { profile, routes, prof };
}

async function statusApi(path) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 3000);
  try {
    const resp = await fetch(STATUS_URL + path, { signal: ctrl.signal, cache: 'no-store' });
    const body = await resp.json();
    if (!resp.ok) throw new Error(body.error || 'HTTP ' + resp.status);
    return body;
  } finally {
    clearTimeout(timer);
  }
}

// Keeps a cached copy of the router rules so the proxy stays fail-closed even
// when the router is down at browser start.
async function refreshRoutes() {
  try {
    const routes = await statusApi('/api/routes');
    const { routes: cached } = await api.storage.local.get('routes');
    if (JSON.stringify(cached) !== JSON.stringify(routes)) {
      await api.storage.local.set({ routes });
      await applyProxy();
    }
    return routes;
  } catch (e) {
    return null;
  }
}

async function applyProxy() {
  if (IS_FIREFOX) {
    firefoxHandler.reset();
    return;
  }
  const { prof } = await settings();
  if (!prof) {
    await chrome.proxy.settings.clear({ scope: 'regular' });
    return;
  }
  await chrome.proxy.settings.set({
    value: { mode: 'pac_script', pacScript: { data: buildPac(prof.rules, prof.port), mandatory: true } },
    scope: 'regular',
  });
}

// Registered synchronously at the top level so it is in place when the event
// page wakes up; it waits for the stored profile before deciding.
const firefoxHandler = makeFirefoxProxyHandler(async () => (await settings()).prof);
if (IS_FIREFOX) {
  browser.proxy.onRequest.addListener((details) => firefoxHandler.onRequest(details), { urls: ['<all_urls>'] });
  browser.proxy.onError.addListener((err) => console.warn('logpose proxy error:', err.message));
}

// Leg 1: did this tab's page go through the router?
async function recordLeg1(details, error) {
  if (details.tabId < 0 || details.fromCache) return;
  const { prof } = await settings();
  let viaRouter;
  if (details.proxyInfo !== undefined) {
    // Firefox reports the proxy it used.
    const p = details.proxyInfo;
    viaRouter = !!p && p.host === '127.0.0.1' && (!prof || p.port === prof.port);
  } else if (details.ip) {
    // Chrome reports the address it connected to: the router when proxied.
    viaRouter = details.ip === '127.0.0.1' || details.ip === '::1';
  } else if (!error) {
    return;
  }
  let host;
  try {
    host = new URL(details.url).hostname;
  } catch (e) {
    return;
  }
  const key = 'leg1:' + details.tabId;
  await api.storage.session.set({ [key]: { host, viaRouter: viaRouter === undefined ? null : viaRouter, error, at: Date.now() } });
  await updateBadge(details.tabId);
  // The router reads its connection log every second; check again shortly.
  setTimeout(() => updateBadge(details.tabId), 2500);
}

api.webRequest.onCompleted.addListener((d) => recordLeg1(d, null), PAGE_TYPES);
api.webRequest.onErrorOccurred.addListener((d) => recordLeg1(d, d.error), PAGE_TYPES);

async function tabState(tabId) {
  let tab;
  try {
    tab = await api.tabs.get(tabId);
  } catch (e) {
    return null;
  }
  const { profile, routes, prof } = await settings();
  let url;
  try {
    url = new URL(tab.url || '');
  } catch (e) {
    return { state: { off: !profile, route: null }, host: null };
  }
  if (!/^(https?|wss?):$/.test(url.protocol)) return { state: { off: !profile, route: null }, host: null };
  if (!profile) return { state: { off: true }, host: url.hostname };
  if (routes && !prof) return { state: { missingProfile: profile }, host: url.hostname };

  const host = url.hostname;
  const port = portFromUrl(url.href);
  const stored = (await api.storage.session.get('leg1:' + tabId))['leg1:' + tabId];
  const leg1 = stored && stored.host === host && stored.viaRouter !== null
    ? { viaRouter: stored.viaRouter, error: stored.error }
    : null;
  const rules = prof ? prof.rules : [];
  const upstream = matchUpstream(rules, host, port);
  try {
    const query = new URLSearchParams({ profile, host, port: String(port) });
    const route = await statusApi('/api/route?' + query);
    return { state: { route, leg1 }, host, profile, routes };
  } catch (e) {
    return { state: { route: null, routerError: e.message, listed: !!upstream, upstream, leg1 }, host, profile, routes };
  }
}

async function updateBadge(tabId) {
  const info = await tabState(tabId);
  if (!info) return;
  const badge = badgeFor(info.state);
  await api.action.setBadgeText({ tabId, text: badge.text });
  await api.action.setBadgeBackgroundColor({ tabId, color: BADGE_COLORS[badge.level] });
  await api.action.setTitle({ tabId, title: badge.title });
  await api.storage.session.set({ ['badge:' + tabId]: { badge, host: info.host, state: info.state } });
}

async function updateActiveTabs() {
  const tabs = await api.tabs.query({ active: true });
  await Promise.all(tabs.map((t) => updateBadge(t.id)));
}

api.tabs.onActivated.addListener(({ tabId }) => updateBadge(tabId));
api.tabs.onUpdated.addListener((tabId, change) => {
  if (change.status === 'complete' || change.url) updateBadge(tabId);
});
api.tabs.onRemoved.addListener((tabId) => api.storage.session.remove(['leg1:' + tabId, 'badge:' + tabId]));

api.storage.onChanged.addListener(async (changes, area) => {
  if (area === 'local' && (changes.profile || changes.routes)) {
    await applyProxy();
    await updateActiveTabs();
  }
});

api.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === 'refresh') {
    return refreshRoutes().then(updateActiveTabs).then(() => true);
  }
  return undefined;
});

api.alarms.create('logpose-refresh', { periodInMinutes: 0.5 });
api.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === 'logpose-refresh') refreshRoutes().then(updateActiveTabs);
});

api.runtime.onStartup.addListener(() => applyProxy().then(refreshRoutes));
api.runtime.onInstalled.addListener(() => applyProxy().then(refreshRoutes));
// Firefox event pages and restarted Chrome workers start here too.
applyProxy();
