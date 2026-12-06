/*
 * Pure logic shared by the background script, the popup and the tests:
 * rule matching (same semantics as the router), proxy decisions (Chrome PAC,
 * Firefox proxy info) and the badge for a tab. No browser APIs here.
 */

/* Upstream name for host:port, or null (direct). The last matching rule wins,
 * as in privoxy. ES5 only: its source is embedded in the Chrome PAC script. */
function matchUpstream(rules, host, port) {
  host = String(host).toLowerCase();
  if (host.charAt(host.length - 1) === '.') host = host.slice(0, -1);
  var found = null;
  for (var i = 0; i < rules.length; i++) {
    var r = rules[i];
    if (r.port !== null && r.port !== port) continue;
    var suffix = '.' + r.host;
    var isSub = r.subdomains && host.length > suffix.length &&
      host.indexOf(suffix, host.length - suffix.length) !== -1;
    if (host === r.host || isSub) found = r.upstream;
  }
  return found;
}

/* Port of a URL: the explicit one or the scheme default. ES5 (used by PAC). */
function portFromUrl(url) {
  var m = /^([a-z][a-z0-9+.-]*):\/\/(?:[^\/@]*@)?(\[[^\]]*\]|[^\/:?#]*)(?::(\d+))?/i.exec(url);
  if (!m) return null;
  if (m[3]) return parseInt(m[3], 10);
  var scheme = m[1].toLowerCase();
  return scheme === 'https' || scheme === 'wss' ? 443 : 80;
}

/* Chrome: PAC script that sends listed hosts to the profile's router port with
 * no DIRECT fallback (fail closed) and everything else direct. */
function buildPac(rules, routerPort) {
  return [
    'var RULES = ' + JSON.stringify(rules) + ';',
    matchUpstream.toString(),
    portFromUrl.toString(),
    'function FindProxyForURL(url, host) {',
    '  if (matchUpstream(RULES, host, portFromUrl(url))) return "PROXY 127.0.0.1:' + Number(routerPort) + '";',
    '  return "DIRECT";',
    '}',
  ].join('\n');
}

/* Firefox: proxy.onRequest result for a URL, same decision as the PAC. */
function proxyInfoFor(rules, routerPort, url) {
  var host;
  try {
    host = new URL(url).hostname;
  } catch (e) {
    return { type: 'direct' };
  }
  if (!host || !matchUpstream(rules, host, portFromUrl(url))) return { type: 'direct' };
  return { type: 'http', host: '127.0.0.1', port: routerPort };
}

/* Firefox: proxy.onRequest handler. Firefox MV3 background scripts are event
 * pages that restart on wake-up, so the profile is loaded (once) before the
 * first decision instead of answering "direct" while storage is read. */
function makeFirefoxProxyHandler(loadProfile) {
  var loading = null;
  return {
    onRequest: function (details) {
      if (!loading) loading = Promise.resolve().then(loadProfile);
      return loading.then(function (prof) {
        return prof ? proxyInfoFor(prof.rules, prof.port, details.url) : { type: 'direct' };
      });
    },
    reset: function () {
      loading = null;
    },
  };
}

/* Short badge text for an upstream name: its first word, upper case, 4 chars. */
function label(name) {
  return String(name).split(/[^a-zA-Z0-9]/)[0].slice(0, 4).toUpperCase();
}

/*
 * Badge for a tab. state:
 *   off          extension disabled
 *   route        /api/route answer from the router, or null if unreachable
 *   routerError  why the router could not be read
 *   listed, upstream  local rule decision, used when the router is unreachable
 *   leg1         { viaRouter: bool } from webRequest, or null if not seen yet
 * Returns { text, level, title, lines }: lines are [{ text, level }] for the
 * popup, and title is the same text for the toolbar tooltip.
 * Levels: off, direct, ok (all three legs observed and healthy), pending (a leg
 * not observed yet), error (a leg failed or leaks).
 */
function badgeFor(state) {
  if (state.off) return badge('', 'off', 'logpose: off', [line('Off', 'info')]);
  if (state.missingProfile) {
    var missing = "Profile '" + state.missingProfile + "' not found: pick another";
    return badge('!', 'error', 'logpose: ' + missing, [line(missing, 'error')]);
  }
  if (!state.route) {
    if (state.listed) {
      var down = line('Router unreachable: ' + (state.routerError || 'unknown'), 'error');
      return badge(label(state.upstream), 'error', 'logpose · ' + state.upstream + '\n' + down.text, [down]);
    }
    return badge('', 'direct', 'logpose: direct', [line('Direct', 'info')]);
  }
  var r = state.route;
  var expected = r.rule_upstream;
  if (!expected) {
    var directLines = [line('Direct', 'info'), exitLine(r.exit)];
    return badge('', 'direct', 'logpose: direct\n' + directLines[1].text, directLines);
  }

  var lines = [];
  if (!state.leg1) lines.push(line('Browser → router: waiting', 'pending'));
  else if (!state.leg1.viaRouter) lines.push(line('Browser → router: bypassed', 'error'));
  else lines.push(line('Browser → router', 'ok'));

  var last = r.last;
  var leg2 = 'Router → ' + expected;
  if (!last) lines.push(line(leg2 + ': waiting', 'pending'));
  else if (last.observed && last.upstream !== expected) {
    lines.push(line('Router → ' + (last.upstream || 'direct') + ', not ' + expected, 'error'));
  } else if (!last.ok) lines.push(line(leg2 + ': failed', 'error'));
  else if (!last.observed) lines.push(line(leg2 + ': assumed', 'pending'));
  else lines.push(line(leg2, 'ok'));

  lines.push(exitLine(r.exit));

  var levels = lines.map(function (l) { return l.level; });
  var level = levels.indexOf('error') >= 0 ? 'error' : levels.indexOf('pending') >= 0 ? 'pending' : 'ok';
  var title = ['logpose · ' + expected].concat(lines.map(function (l) { return l.text; })).join('\n');
  return badge(label(expected), level, title, lines);
}

function badge(text, level, title, lines) {
  return { text: text, level: level, title: title, lines: lines };
}

function line(text, level) {
  return { text: text, level: level };
}

function exitLine(exit) {
  if (!exit || !exit.ok) return line('Exit: down', 'error');
  if (exit.leak) return line('Exit: ' + exit.ip + ' = your IP (leak)', 'error');
  return line('Exit: ' + exit.ip + (exit.country ? ' (' + exit.country + ')' : ''), 'ok');
}

/* Text for the result of POST /api/vpn/rotate. */
function rotateMessage(code, body) {
  if (code === 200) {
    var where = body.new_ip + (body.country ? ' (' + body.country + ')' : '');
    if (!body.changed) return { level: 'pending', text: 'Same IP: ' + where + ', try again' };
    return { level: 'ok', text: 'New IP: ' + (body.old_ip || '?') + ' → ' + where };
  }
  return { level: 'error', text: 'Failed: ' + ((body && body.error) || 'HTTP ' + code) };
}

var BADGE_COLORS = { ok: '#1a7f37', pending: '#9a6700', error: '#cf222e', direct: '#6e7781', off: '#6e7781' };

if (typeof module !== 'undefined') {
  module.exports = { matchUpstream, portFromUrl, buildPac, proxyInfoFor, makeFirefoxProxyHandler, label, badgeFor, rotateMessage, BADGE_COLORS };
}
