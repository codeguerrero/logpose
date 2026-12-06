#!/usr/bin/env python3
"""Status API for the logpose router.

Reads what the router is actually doing and serves it as JSON:
  - the loaded rules (routes.json, written by gen-config.sh),
  - each connection privoxy made: host, upstream used, success or failure
    (parsed from the per-profile privoxy logs),
  - the exit IP and country of the direct route and of every upstream,
    probed periodically.

Endpoints (GET): /api/health, /api/routes, /api/exits,
/api/connections?profile=&limit=, /api/route?profile=&host=&port=
The one write action (POST): /api/vpn/rotate asks gluetun's control server
for a new VPN connection, so the VPN upstream gets a new exit IP.

Only the browser extension and local tools should use it: requests whose Host
header is not the local address (DNS rebinding) or whose Origin is a web page
are refused, and no CORS header is ever sent. POST also requires the
X-Logpose-Action header, which a web page cannot send without a CORS
preflight that this server never answers. Python 3.9+, standard library only.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import http.client
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RUN_DIR = os.environ.get("LOGPOSE_RUN_DIR", "/run/logpose")
LISTEN_PORT = int(os.environ.get("LOGPOSE_STATUS_PORT", "3127"))
PROBE_INTERVAL = int(os.environ.get("LOGPOSE_PROBE_INTERVAL", "60"))
# While any exit is down (e.g. gluetun still connecting), measure again sooner.
PROBE_RETRY_INTERVAL = int(os.environ.get("LOGPOSE_PROBE_RETRY_INTERVAL", "5"))
IP_ENDPOINT = os.environ.get("IP_ENDPOINT", "https://ipinfo.io/json")
ALLOWED_HOSTS = {"127.0.0.1:%d" % LISTEN_PORT, "localhost:%d" % LISTEN_PORT}
ALLOWED_HOSTS.update(h for h in os.environ.get("LOGPOSE_STATUS_HOSTS", "").split(",") if h)
# gluetun control server and its API key (a role allowed PUT /v1/vpn/status).
VPN_CONTROL_URL = os.environ.get("LOGPOSE_VPN_CONTROL", "http://vpn:8000")
VPN_AUTH_FILE = os.environ.get("LOGPOSE_VPN_AUTH", "/etc/logpose/vpn-auth/config.toml")
VPN_UPSTREAM = os.environ.get("LOGPOSE_VPN_UPSTREAM", "vpn")
ROTATE_TIMEOUT = 150  # seconds to wait for the new exit IP (gluetun may try several servers)
ROTATE_POLL = 2
ROTATE_HEADER, ROTATE_VALUE = "X-Logpose-Action", "rotate-vpn"
API_KEY_PLACEHOLDER = "CHANGE_ME"
MAX_LOG_BYTES = 5 * 1024 * 1024
RECENT_LIMIT = 500
MAX_LAST = 5000


def is_number(value):
    return re.fullmatch(r"[0-9]+", value or "") is not None


def match(rules, host, port):
    """Upstream name for host:port, or None (direct). Last matching rule wins,
    as in privoxy."""
    host = host.lower().rstrip(".")
    found = None
    for rule in rules:
        if rule["port"] is not None and rule["port"] != port:
            continue
        if host == rule["host"] or (rule["subdomains"] and host.endswith("." + rule["host"])):
            found = rule["upstream"]
    return found


def split_host_port(value, default_port):
    host, sep, port = value.rpartition(":")
    if not (sep and is_number(port)):
        host, port = value, default_port
    return host.lower().rstrip("."), int(port)


LINE_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+ ([0-9a-f]+) (\w+): (.*)$")
CLF_RE = re.compile(r'^\S+ - - \[[^\]]+\] "(\S+) (\S+) [^"]*" (\d{3}) ')
CONNECTED_RE = re.compile(r"^Connected to (\S+?)\[[^\]]*\]:(\d+)\.$")
VIA_RE = re.compile(r"^via \[([^\]]+)\]:(\d+) to: ")


class LogParser:
    """Turns privoxy debug 1|2|512 output into one event per request."""

    def __init__(self, profile, routes):
        self.profile = profile
        self.rules = next((p["rules"] for p in routes["profiles"] if p["name"] == profile), [])
        self.upstream_by_address = {u["address"]: u["name"] for u in routes["upstreams"]}
        self.pending = {}  # thread id -> request in progress
        self.buffer = ""

    def feed(self, text):
        self.buffer += text
        *lines, self.buffer = self.buffer.split("\n")
        events = []
        for line in lines:
            event = self._line(line)
            if event:
                events.append(event)
        return events

    def _line(self, line):
        m = LINE_RE.match(line)
        if m:
            stamp, thread, level, msg = m.groups()
            if level == "Request":
                target = msg.split("/", 1)[0]
                host, port = split_host_port(target, 80)
                self.pending[thread] = {"time": stamp.replace(" ", "T"), "host": host, "port": port, "via": None, "connected": None}
            elif level == "Connect" and thread in self.pending:
                via = VIA_RE.match(msg)
                connected = CONNECTED_RE.match(msg)
                if via:
                    self.pending[thread]["via"] = "%s:%s" % via.groups()
                elif connected:
                    self.pending[thread]["connected"] = (connected.group(1).lower(), int(connected.group(2)))
            return None
        m = CLF_RE.match(line)
        if not m:
            return None
        method, target, code = m.groups()
        if method == "CONNECT":
            host, port = split_host_port(target, 443)
        else:
            parsed = urllib.parse.urlsplit(target)
            host, port = (parsed.hostname or "").lower().rstrip("."), parsed.port or 80
        # The status line carries no thread id: pair it with the oldest open
        # request for the same host and port.
        for thread, req in self.pending.items():
            if (req["host"], req["port"]) == (host, port):
                del self.pending[thread]
                return self._event(req, int(code))
        return None

    def _event(self, req, code):
        upstream, observed = None, False
        if req["via"]:
            upstream = self.upstream_by_address.get(req["via"])
            observed = upstream is not None
        elif req["connected"]:
            chost, cport = req["connected"]
            address = "%s:%d" % (chost, cport)
            if address in self.upstream_by_address:
                upstream, observed = self.upstream_by_address[address], True
            elif (chost, cport) == (req["host"], req["port"]):
                upstream, observed = None, True
        if not observed:
            upstream = match(self.rules, req["host"], req["port"])
        return {
            "profile": self.profile,
            "host": req["host"],
            "port": req["port"],
            "upstream": upstream,
            "observed": observed,
            "ok": 200 <= code < 400,
            "status": code,
            "time": req["time"],
        }


class State:
    def __init__(self, run_dir, max_log_bytes=MAX_LOG_BYTES, max_last=MAX_LAST):
        self.run_dir = run_dir
        self.max_log_bytes = max_log_bytes
        self.max_last = max_last
        with open(os.path.join(run_dir, "routes.json")) as f:
            self.routes = json.load(f)
        self.parsers = {p["name"]: LogParser(p["name"], self.routes) for p in self.routes["profiles"]}
        self.offsets = {name: 0 for name in self.parsers}
        self.last = OrderedDict()  # (profile, host, port) -> latest event, bounded
        self.recent = []
        self.exits = {"direct": None, "upstreams": {}}
        self.lock = threading.Lock()
        self.rotating = threading.Lock()

    def profile(self, name):
        return next((p for p in self.routes["profiles"] if p["name"] == name), None)

    def collect(self):
        """Read new log lines of every profile."""
        for name, parser in self.parsers.items():
            path = os.path.join(self.run_dir, "log", "%s.log" % name)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if size < self.offsets[name]:
                self.offsets[name] = 0
            with open(path, "r", errors="replace") as f:
                f.seek(self.offsets[name])
                text = f.read()
                self.offsets[name] = f.tell()
            events = parser.feed(text)
            # privoxy appends, so truncating in place is safe.
            if self.offsets[name] > self.max_log_bytes:
                open(path, "w").close()
                self.offsets[name] = 0
            with self.lock:
                for event in events:
                    key = (name, event["host"], event["port"])
                    self.last[key] = event
                    self.last.move_to_end(key)
                while len(self.last) > self.max_last:
                    self.last.popitem(last=False)
                self.recent = (self.recent + events)[-RECENT_LIMIT:]

    def probe(self):
        """Measure the exit IP of the direct route and of every upstream."""
        direct = probe_exit(None)
        upstreams = {up["name"]: probe_upstream(up, direct) for up in self.routes["upstreams"]}
        with self.lock:
            self.exits = {"direct": direct, "upstreams": upstreams}

    def rotate_vpn(self):
        """Reconnect gluetun and wait for the new exit IP. Returns (code, body)."""
        up = next((u for u in self.routes["upstreams"] if u["name"] == VPN_UPSTREAM), None)
        if not up:
            return 404, {"error": "no upstream named '%s'" % VPN_UPSTREAM}
        key = read_api_key(VPN_AUTH_FILE)
        if not key:
            return 503, {"error": "VPN control is not configured: set an apikey in config/vpn-auth/config.toml "
                                  "and recreate the containers (see README)"}
        if not self.rotating.acquire(blocking=False):
            return 409, {"error": "a VPN rotation is already running"}
        try:
            with self.lock:
                old = self.exits["upstreams"].get(VPN_UPSTREAM) or {}
                direct = self.exits["direct"] or {"ok": False}
            try:
                gluetun_set_status(key, "stopped")
            except (OSError, ValueError, http.client.HTTPException) as err:
                return 502, {"error": "gluetun control server: %s" % err}
            try:
                gluetun_set_status(key, "running")
            except (OSError, ValueError, http.client.HTTPException) as err:
                # Stopped but not restarted: ask once more so the VPN is not left down.
                try:
                    gluetun_set_status(key, "running")
                except (OSError, ValueError, http.client.HTTPException):
                    pass
                return 502, {"error": "gluetun control server: %s" % err}
            deadline = time.monotonic() + ROTATE_TIMEOUT
            while True:
                result = probe_upstream(up, direct)
                if result["ok"] or time.monotonic() >= deadline:
                    break
                time.sleep(ROTATE_POLL)
            with self.lock:
                self.exits["upstreams"][VPN_UPSTREAM] = result
            if not result["ok"]:
                return 504, {"error": "VPN reconnected but its exit did not answer: %s" % result["error"]}
            return 200, {"upstream": VPN_UPSTREAM, "old_ip": old.get("ip"), "new_ip": result["ip"],
                         "country": result["country"], "changed": result["ip"] != old.get("ip")}
        finally:
            self.rotating.release()

    def route(self, profile, host, port):
        rules = profile["rules"]
        host = host.lower().rstrip(".")
        with self.lock:
            last = self.last.get((profile["name"], host, port))
            exits = self.exits
        rule_upstream = match(rules, host, port)
        upstream = last["upstream"] if last else rule_upstream
        exit_info = exits["upstreams"].get(upstream) if upstream else exits["direct"]
        return {"profile": profile["name"], "host": host, "port": port,
                "rule_upstream": rule_upstream, "last": last, "exit": exit_info}


def next_probe_delay(exits):
    """Seconds until the next exit probe: short while any exit is down."""
    results = [exits.get("direct")] + list(exits.get("upstreams", {}).values())
    return PROBE_INTERVAL if all(r and r.get("ok") for r in results) else PROBE_RETRY_INTERVAL


def probe_upstream(up, direct):
    scheme = "socks5h" if up["type"] == "socks5" else "http"
    result = probe_exit("%s://%s" % (scheme, up["address"]))
    result["leak"] = bool(result["ok"] and direct["ok"] and result["ip"] == direct["ip"])
    return result


API_KEY_RE = re.compile(r'^\s*apikey\s*=\s*"([^"]*)"', re.M)


def read_api_key(path):
    """The first apikey of gluetun's auth config, or None if unset."""
    try:
        with open(path) as f:
            m = API_KEY_RE.search(f.read())
    except OSError:
        return None
    key = m.group(1).strip() if m else ""
    return key if key and key != API_KEY_PLACEHOLDER else None


def gluetun_set_status(key, wanted):
    req = urllib.request.Request(VPN_CONTROL_URL + "/v1/vpn/status", method="PUT",
                                 data=json.dumps({"status": wanted}).encode(),
                                 headers={"X-API-Key": key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
    except urllib.error.HTTPError as err:
        raise ValueError("HTTP %d setting VPN %s" % (err.code, wanted))


def probe_exit(proxy):
    cmd = ["curl", "-fsS", "--max-time", "15"]
    cmd += ["-x", proxy] if proxy else ["--noproxy", "*"]
    checked = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        out = subprocess.run(cmd + [IP_ENDPOINT], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as err:
        return {"ok": False, "ip": None, "country": None, "error": str(err), "checked_at": checked}
    if out.returncode != 0:
        return {"ok": False, "ip": None, "country": None, "error": out.stderr.strip()[:200], "checked_at": checked}
    body = out.stdout.strip()
    try:
        data = json.loads(body)
        ip, country = data.get("ip"), data.get("country")
    except ValueError:
        ip, country = body, None
    return {"ok": bool(ip), "ip": ip, "country": country, "error": None, "checked_at": checked}


class Handler(BaseHTTPRequestHandler):
    state = None  # set by make_server

    def log_message(self, *args):
        pass

    def send_json(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def refused(self):
        """Error body when the request is not from the extension or a local tool."""
        if self.headers.get("Host", "") not in ALLOWED_HOSTS:
            return {"error": "unexpected Host header"}
        origin = self.headers.get("Origin", "")
        if origin and not origin.startswith(("chrome-extension://", "moz-extension://")):
            return {"error": "web page origins are not allowed"}
        return None

    def do_POST(self):
        refused = self.refused()
        if refused:
            return self.send_json(403, refused)
        if urllib.parse.urlsplit(self.path).path != "/api/vpn/rotate":
            return self.send_json(404, {"error": "not found"})
        if self.headers.get(ROTATE_HEADER, "") != ROTATE_VALUE:
            return self.send_json(403, {"error": "missing %s: %s header" % (ROTATE_HEADER, ROTATE_VALUE)})
        return self.send_json(*self.state.rotate_vpn())

    def do_GET(self):
        refused = self.refused()
        if refused:
            return self.send_json(403, refused)
        url = urllib.parse.urlsplit(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        state = self.state
        if url.path == "/api/health":
            return self.send_json(200, {"ok": True})
        if url.path == "/api/routes":
            return self.send_json(200, state.routes)
        if url.path == "/api/exits":
            with state.lock:
                return self.send_json(200, state.exits)
        if url.path in ("/api/route", "/api/connections"):
            profile = state.profile(query.get("profile", ""))
            if not profile:
                return self.send_json(404, {"error": "unknown profile '%s'" % query.get("profile", "")})
            if url.path == "/api/connections":
                limit = int(query["limit"]) if is_number(query.get("limit")) else 50
                with state.lock:
                    events = [e for e in state.recent if e["profile"] == profile["name"]]
                events = events[-limit:] if limit else []
                return self.send_json(200, {"connections": events})
            host = query.get("host", "")
            port = query.get("port", "443")
            if not host or not is_number(port):
                return self.send_json(400, {"error": "host and numeric port are required"})
            return self.send_json(200, state.route(profile, host, int(port)))
        return self.send_json(404, {"error": "not found"})


def make_server(state, host, port):
    handler = type("BoundHandler", (Handler,), {"state": state})
    return ThreadingHTTPServer((host, port), handler)


def main():
    state = State(RUN_DIR)

    def collect_loop():
        while True:
            state.collect()
            time.sleep(1)

    def probe_loop():
        while True:
            state.probe()
            with state.lock:
                delay = next_probe_delay(state.exits)
            time.sleep(delay)

    threading.Thread(target=collect_loop, daemon=True).start()
    threading.Thread(target=probe_loop, daemon=True).start()
    server = make_server(state, "0.0.0.0", LISTEN_PORT)
    print("logpose: status API on :%d" % LISTEN_PORT, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
