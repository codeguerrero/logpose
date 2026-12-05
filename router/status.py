#!/usr/bin/env python3
"""Read-only status API for the logpose router.

Reads what the router is actually doing and serves it as JSON:
  - the loaded rules (routes.json, written by gen-config.sh),
  - each connection privoxy made: host, upstream used, success or failure
    (parsed from the per-profile privoxy logs),
  - the exit IP and country of the direct route and of every upstream,
    probed periodically.

Endpoints (GET): /api/health, /api/routes, /api/exits,
/api/connections?profile=&limit=, /api/route?profile=&host=&port=

Only the browser extension should read it: requests whose Host header is not
the local address (DNS rebinding) or whose Origin is a web page are refused,
and no CORS header is ever sent. Python 3.9+, standard library only.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RUN_DIR = os.environ.get("LOGPOSE_RUN_DIR", "/run/logpose")
LISTEN_PORT = int(os.environ.get("LOGPOSE_STATUS_PORT", "3127"))
PROBE_INTERVAL = int(os.environ.get("LOGPOSE_PROBE_INTERVAL", "60"))
IP_ENDPOINT = os.environ.get("IP_ENDPOINT", "https://ipinfo.io/json")
ALLOWED_HOSTS = {"127.0.0.1:%d" % LISTEN_PORT, "localhost:%d" % LISTEN_PORT}
ALLOWED_HOSTS.update(h for h in os.environ.get("LOGPOSE_STATUS_HOSTS", "").split(",") if h)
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
        upstreams = {}
        for up in self.routes["upstreams"]:
            scheme = "socks5h" if up["type"] == "socks5" else "http"
            result = probe_exit("%s://%s" % (scheme, up["address"]))
            result["leak"] = bool(result["ok"] and direct["ok"] and result["ip"] == direct["ip"])
            upstreams[up["name"]] = result
        with self.lock:
            self.exits = {"direct": direct, "upstreams": upstreams}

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

    def do_GET(self):
        if self.headers.get("Host", "") not in ALLOWED_HOSTS:
            return self.send_json(403, {"error": "unexpected Host header"})
        origin = self.headers.get("Origin", "")
        if origin and not origin.startswith(("chrome-extension://", "moz-extension://")):
            return self.send_json(403, {"error": "web page origins are not allowed"})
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
            time.sleep(PROBE_INTERVAL)

    threading.Thread(target=collect_loop, daemon=True).start()
    threading.Thread(target=probe_loop, daemon=True).start()
    server = make_server(state, "0.0.0.0", LISTEN_PORT)
    print("logpose: status API on :%d" % LISTEN_PORT, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
