// Tests for extension/core.js. Run: node --test tests/
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import vm from 'node:vm';

const require = createRequire(import.meta.url);
const core = require('../extension/core.js');
const fixtures = JSON.parse(readFileSync(new URL('./fixtures/match-cases.json', import.meta.url)));

test('matcher follows the shared cases (same as the router)', () => {
  for (const c of fixtures.cases) {
    assert.equal(core.matchUpstream(fixtures.rules, c.host, c.port), c.expect, JSON.stringify(c));
  }
});

test('portFromUrl uses the explicit port or the scheme default', () => {
  assert.equal(core.portFromUrl('https://example.com/a'), 443);
  assert.equal(core.portFromUrl('http://example.com/a'), 80);
  assert.equal(core.portFromUrl('wss://ws.example.com/'), 443);
  assert.equal(core.portFromUrl('http://100.30.232.92:8080/x'), 8080);
  assert.equal(core.portFromUrl('https://user@example.net:8443/'), 8443);
});

test('PAC sends listed hosts to the router without direct fallback, the rest direct', () => {
  const pac = core.buildPac(fixtures.rules, 3129);
  const sandbox = {};
  vm.runInNewContext(pac, sandbox);
  const find = (url, host) => sandbox.FindProxyForURL(url, host);
  assert.equal(find('https://www.example.com/', 'www.example.com'), 'PROXY 127.0.0.1:3129');
  assert.equal(find('http://100.30.232.92:8080/', '100.30.232.92'), 'PROXY 127.0.0.1:3129');
  assert.equal(find('https://100.30.232.92/', '100.30.232.92'), 'DIRECT');
  assert.equal(find('https://unlisted.org/', 'unlisted.org'), 'DIRECT');
  assert.equal(find('https://example.net:8443/', 'example.net'), 'PROXY 127.0.0.1:3129');
});

test('Firefox proxy info mirrors the PAC decision', () => {
  assert.deepEqual(core.proxyInfoFor(fixtures.rules, 3128, 'https://api.example.com/'),
    { type: 'http', host: '127.0.0.1', port: 3128 });
  assert.deepEqual(core.proxyInfoFor(fixtures.rules, 3128, 'https://unlisted.org/'), { type: 'direct' });
  assert.deepEqual(core.proxyInfoFor(fixtures.rules, 3128, 'about:blank'), { type: 'direct' });
});

test('Firefox handler waits for the stored profile instead of going direct (event page wake-up)', async () => {
  let loads = 0;
  const handler = core.makeFirefoxProxyHandler(async () => {
    loads += 1;
    await new Promise((r) => setTimeout(r, 10));
    return { port: 3129, rules: fixtures.rules };
  });
  const [first, second] = await Promise.all([
    handler.onRequest({ url: 'https://www.example.com/' }),
    handler.onRequest({ url: 'https://www.example.com/' }),
  ]);
  assert.deepEqual(first, { type: 'http', host: '127.0.0.1', port: 3129 });
  assert.deepEqual(second, first);
  assert.equal(loads, 1);
  handler.reset();
  await handler.onRequest({ url: 'https://unlisted.org/' });
  assert.equal(loads, 2);
});

test('Firefox handler goes direct only when no profile is selected', async () => {
  const handler = core.makeFirefoxProxyHandler(async () => null);
  assert.deepEqual(await handler.onRequest({ url: 'https://www.example.com/' }), { type: 'direct' });
});

test('labels are short upper-case upstream names', () => {
  assert.equal(core.label('vpn'), 'VPN');
  assert.equal(core.label('nb-proxy'), 'NB');
  assert.equal(core.label('office_gateway'), 'OFFI');
});

const okExit = { ok: true, ip: '2.2.2.2', country: 'US', leak: false };
const route = (over) => ({ rule_upstream: 'vpn', last: { upstream: 'vpn', observed: true, ok: true }, exit: okExit, ...over });

test('badge: green only when the three legs are observed and healthy', () => {
  const b = core.badgeFor({ route: route(), leg1: { viaRouter: true } });
  assert.deepEqual([b.text, b.level], ['VPN', 'ok']);
  assert.equal(b.title, 'logpose · vpn\nBrowser → router\nRouter → vpn\nExit: 2.2.2.2 (US)');
  assert.deepEqual(b.lines, [
    { text: 'Browser → router', level: 'ok' },
    { text: 'Router → vpn', level: 'ok' },
    { text: 'Exit: 2.2.2.2 (US)', level: 'ok' },
  ]);
});

test('badge lines are short and carry their own level', () => {
  const lines = (state) => core.badgeFor(state).lines.map((l) => l.level + ' ' + l.text);
  assert.deepEqual(lines({ route: route({ last: null }), leg1: null }),
    ['pending Browser → router: waiting', 'pending Router → vpn: waiting', 'ok Exit: 2.2.2.2 (US)']);
  assert.deepEqual(lines({ route: route({ last: { upstream: 'vpn', observed: false, ok: true } }), leg1: { viaRouter: false } }),
    ['error Browser → router: bypassed', 'pending Router → vpn: assumed', 'ok Exit: 2.2.2.2 (US)']);
  assert.deepEqual(lines({ route: route({ last: { upstream: 'vpn', observed: true, ok: false }, exit: { ...okExit, leak: true } }), leg1: { viaRouter: true } }),
    ['ok Browser → router', 'error Router → vpn: failed', 'error Exit: 2.2.2.2 = your IP (leak)']);
  assert.deepEqual(lines({ route: route({ last: { upstream: null, observed: true, ok: true }, exit: { ok: false } }), leg1: { viaRouter: true } }),
    ['ok Browser → router', 'error Router → direct, not vpn', 'error Exit: down']);
  assert.deepEqual(lines({ route: null, routerError: 'timeout', listed: true, upstream: 'vpn' }), ['error Router unreachable: timeout']);
  assert.deepEqual(lines({ route: { rule_upstream: null, last: null, exit: okExit }, leg1: null }), ['info Direct', 'ok Exit: 2.2.2.2 (US)']);
  assert.deepEqual(lines({ off: true }), ['info Off']);
});

test('badge: amber while a leg is not observed yet', () => {
  assert.equal(core.badgeFor({ route: route({ last: null }), leg1: { viaRouter: true } }).level, 'pending');
  assert.equal(core.badgeFor({ route: route({ last: { upstream: 'vpn', observed: false, ok: true } }), leg1: { viaRouter: true } }).level, 'pending');
  assert.equal(core.badgeFor({ route: route(), leg1: null }).level, 'pending');
});

test('badge: red on failure, leak, exit down, unexpected direct leg, or router down', () => {
  const red = (state) => assert.equal(core.badgeFor(state).level, 'error', JSON.stringify(state));
  red({ route: route({ last: { upstream: 'vpn', observed: true, ok: false } }), leg1: { viaRouter: true } });
  red({ route: route({ exit: { ...okExit, leak: true } }), leg1: { viaRouter: true } });
  red({ route: route({ exit: { ok: false, ip: null } }), leg1: { viaRouter: true } });
  red({ route: route(), leg1: { viaRouter: false } });
  red({ route: null, routerError: 'unreachable', listed: true, upstream: 'vpn' });
});

test('badge: empty when the host goes direct, and when the extension is off', () => {
  const direct = core.badgeFor({ route: { rule_upstream: null, last: null, exit: okExit }, leg1: null });
  assert.deepEqual([direct.text, direct.level], ['', 'direct']);
  assert.deepEqual([core.badgeFor({ off: true }).text, core.badgeFor({ off: true }).level], ['', 'off']);
});

test('badge: a selected profile missing from the router is an error, not direct', () => {
  const b = core.badgeFor({ missingProfile: 'nb' });
  assert.equal(b.level, 'error');
  assert.deepEqual(b.lines, [{ text: "Profile 'nb' not found: pick another", level: 'error' }]);
});

test('badge: a direct connection for a listed host is an error', () => {
  const b = core.badgeFor({ route: route({ last: { upstream: null, observed: true, ok: true } }), leg1: { viaRouter: true } });
  assert.equal(b.level, 'error');
});

// Chrome 148+ also exposes the extension APIs as `browser`, so the background
// must not take Firefox-only paths (proxy.onRequest) just because it exists.
function fakeExtensionApi({ firefoxProxy }) {
  const any = () => new Proxy(function () {}, {
    get: (t, k) => (k === 'then' ? undefined : any()),
    apply: () => Promise.resolve({}),
  });
  const proxy = { settings: { set: async () => {}, clear: async () => {} } };
  if (firefoxProxy) proxy.onRequest = proxy.onError = { addListener: () => {} };
  return new Proxy({}, { get: (t, k) => (k === 'proxy' ? proxy : any()) });
}

function loadBackground(globals) {
  const sandbox = { ...core, console, setTimeout, clearTimeout, URL, URLSearchParams, AbortController, ...globals };
  vm.runInNewContext(readFileSync(new URL('../extension/background.js', import.meta.url), 'utf8'), sandbox);
}

test('background loads in Chrome 148+, where browser is an alias of chrome', () => {
  const chrome = fakeExtensionApi({ firefoxProxy: false });
  assert.doesNotThrow(() => loadBackground({ chrome, browser: chrome }));
});

test('background still loads in older Chrome (no browser) and in Firefox', () => {
  assert.doesNotThrow(() => loadBackground({ chrome: fakeExtensionApi({ firefoxProxy: false }) }));
  const browser = fakeExtensionApi({ firefoxProxy: true });
  assert.doesNotThrow(() => loadBackground({ browser, chrome: browser }));
});

test('rotateMessage reports the new VPN IP, an unchanged server, and failures', () => {
  assert.deepEqual(core.rotateMessage(200, { old_ip: '2.2.2.2', new_ip: '3.3.3.3', country: 'US', changed: true }),
    { level: 'ok', text: 'New IP: 2.2.2.2 → 3.3.3.3 (US)' });
  assert.deepEqual(core.rotateMessage(200, { old_ip: null, new_ip: '3.3.3.3', country: 'US', changed: false }),
    { level: 'pending', text: 'Same IP: 3.3.3.3 (US), try again' });
  assert.deepEqual(core.rotateMessage(503, { error: 'VPN control is not configured' }),
    { level: 'error', text: 'Failed: VPN control is not configured' });
  assert.deepEqual(core.rotateMessage(502, null), { level: 'error', text: 'Failed: HTTP 502' });
});
