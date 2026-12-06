"""Tests for router/status.py. Run: python3 -m unittest discover -s tests -p '*_test.py'"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
import status  # noqa: E402

FIXTURES = os.path.join(ROOT, "tests", "fixtures")

ROUTES = {
    "upstreams": [
        {"name": "vpn", "type": "http", "address": "vpn:8888"},
        {"name": "work", "type": "socks5", "address": "work-proxy:1080"},
    ],
    "profiles": [
        {
            "name": "a",
            "port": 3128,
            "rules": [
                {"host": "example.com", "port": None, "subdomains": True, "upstream": "vpn"},
                {"host": "example.net", "port": None, "subdomains": True, "upstream": "work"},
            ],
        }
    ],
}

# Real privoxy 3.0.34 output (debug 1, 2 and 512), one request per block.
LOG_DIRECT_OK = """\
2026-12-05 22:47:04.211 ffffab9e9b20 Request: example.org:443/
2026-12-05 22:47:04.211 ffffab9e9b20 Connect: to example.org:443
2026-12-05 22:47:04.429 ffffab9e9b20 Connect: Connected to example.org[172.66.157.237]:443.
2026-12-05 22:47:04.429 ffffab9e9b20 Connect: Created new connection to example.org:443 on socket 5.
2026-12-05 22:47:04.429 ffffab9e9b20 Connect: to example.org:443 successful
127.0.0.1 - - [05/Dec/2026:22:47:04 +0000] "CONNECT example.org:443 HTTP/1.1" 200 5389
"""
LOG_HTTP_UPSTREAM_FAILED = """\
2026-12-05 22:47:04.560 ffffab9e9b20 Request: www.example.com:443/
2026-12-05 22:47:04.560 ffffab9e9b20 Connect: via [vpn]:8888 to: www.example.com:443
127.0.0.1 - - [05/Dec/2026:22:47:04 +0000] "CONNECT www.example.com:443 HTTP/1.1" 500 775
"""
LOG_SOCKS_OK = """\
2026-12-05 22:48:32.100 ffff9e1c4b20 Request: example.net:443/
2026-12-05 22:48:32.100 ffff9e1c4b20 Connect: to example.net:443
2026-12-05 22:48:32.110 ffff9e1c4b20 Connect: Connected to work-proxy[192.168.148.2]:1080.
2026-12-05 22:48:32.300 ffff9e1c4b20 Connect: Created new connection to example.net:443 on socket 5.
2026-12-05 22:48:32.300 ffff9e1c4b20 Connect: to example.net:443 successful
127.0.0.1 - - [05/Dec/2026:22:48:32 +0000] "CONNECT example.net:443 HTTP/1.1" 200 5391
"""
LOG_SOCKS_FAILED = """\
2026-12-05 22:47:04.642 ffffab9e9b20 Request: example.net:443/
2026-12-05 22:47:04.642 ffffab9e9b20 Connect: to example.net:443
2026-12-05 22:47:04.646 ffffab9e9b20 Connect: socks5_connect: socks5 server unreachable
127.0.0.1 - - [05/Dec/2026:22:47:04 +0000] "CONNECT example.net:443 HTTP/1.1" 500 778
"""
LOG_PLAIN_HTTP = """\
2026-12-05 22:50:00.000 ffff00000001 Request: example.org/index.html
2026-12-05 22:50:00.010 ffff00000001 Connect: Connected to example.org[172.66.157.237]:80.
127.0.0.1 - - [05/Dec/2026:22:50:00 +0000] "GET http://example.org/index.html HTTP/1.1" 200 1256
"""


class MatcherTest(unittest.TestCase):
    def test_shared_cases(self):
        with open(os.path.join(FIXTURES, "match-cases.json")) as f:
            data = json.load(f)
        for case in data["cases"]:
            with self.subTest(case=case):
                self.assertEqual(status.match(data["rules"], case["host"], case["port"]), case["expect"])


class ParserTest(unittest.TestCase):
    def parse(self, text):
        parser = status.LogParser("a", ROUTES)
        return parser.feed(text)

    def test_direct_connection_is_observed(self):
        [event] = self.parse(LOG_DIRECT_OK)
        self.assertEqual(
            {k: event[k] for k in ("profile", "host", "port", "upstream", "observed", "ok", "status")},
            {"profile": "a", "host": "example.org", "port": 443, "upstream": None, "observed": True, "ok": True, "status": 200},
        )

    def test_http_upstream_is_observed_even_when_it_fails(self):
        [event] = self.parse(LOG_HTTP_UPSTREAM_FAILED)
        self.assertEqual((event["host"], event["upstream"], event["observed"], event["ok"], event["status"]),
                         ("www.example.com", "vpn", True, False, 500))

    def test_socks_upstream_is_observed_when_it_connects(self):
        [event] = self.parse(LOG_SOCKS_OK)
        self.assertEqual((event["upstream"], event["observed"], event["ok"]), ("work", True, True))

    def test_failed_socks_upstream_is_inferred_from_rules(self):
        [event] = self.parse(LOG_SOCKS_FAILED)
        self.assertEqual((event["upstream"], event["observed"], event["ok"]), ("work", False, False))

    def test_trailing_dot_host_is_normalized(self):
        [event] = self.parse(LOG_DIRECT_OK.replace("example.org:443", "example.org.:443"))
        self.assertEqual(event["host"], "example.org")

    def test_plain_http_request(self):
        [event] = self.parse(LOG_PLAIN_HTTP)
        self.assertEqual((event["host"], event["port"], event["upstream"], event["ok"]), ("example.org", 80, None, True))

    def test_blocks_split_across_feeds(self):
        parser = status.LogParser("a", ROUTES)
        text = LOG_SOCKS_OK + LOG_DIRECT_OK
        cut = len(text) // 2
        events = parser.feed(text[:cut]) + parser.feed(text[cut:])
        self.assertEqual([e["host"] for e in events], ["example.net", "example.org"])


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(cls.tmp, "log"))
        with open(os.path.join(cls.tmp, "routes.json"), "w") as f:
            json.dump(ROUTES, f)
        with open(os.path.join(cls.tmp, "log", "a.log"), "w") as f:
            f.write(LOG_HTTP_UPSTREAM_FAILED)
        cls.state = status.State(cls.tmp)
        cls.state.collect()
        cls.state.exits = {
            "direct": {"ip": "1.1.1.1", "country": "CL", "ok": True},
            "upstreams": {"vpn": {"ip": "2.2.2.2", "country": "US", "ok": True, "leak": False}},
        }
        cls.server = status.make_server(cls.state, "127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, path, headers=None):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), headers=headers or {})
        req.add_unredirected_header("Host", "127.0.0.1:3127")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.load(resp), dict(resp.headers)
        except urllib.error.HTTPError as err:
            return err.code, json.load(err), dict(err.headers)

    def test_route_reports_rule_last_connection_and_exit(self):
        code, body, _ = self.get("/api/route?profile=a&host=www.example.com&port=443")
        self.assertEqual(code, 200)
        self.assertEqual(body["rule_upstream"], "vpn")
        self.assertEqual((body["last"]["upstream"], body["last"]["observed"], body["last"]["ok"]), ("vpn", True, False))
        self.assertEqual(body["exit"]["country"], "US")

    def test_route_for_unlisted_host_uses_direct_exit(self):
        code, body, _ = self.get("/api/route?profile=a&host=unlisted.org&port=443")
        self.assertEqual((code, body["rule_upstream"], body["last"], body["exit"]["ip"]), (200, None, None, "1.1.1.1"))

    def test_unknown_profile(self):
        code, body, _ = self.get("/api/route?profile=zz&host=x.org&port=443")
        self.assertEqual((code, body["error"]), (404, "unknown profile 'zz'"))

    def test_routes_and_exits(self):
        self.assertEqual(self.get("/api/routes")[1], ROUTES)
        self.assertEqual(self.get("/api/exits")[1]["upstreams"]["vpn"]["ip"], "2.2.2.2")

    def test_web_pages_cannot_read_the_api(self):
        code, body, headers = self.get("/api/routes", {"Origin": "https://evil.example"})
        self.assertEqual((code, body["error"]), (403, "web page origins are not allowed"))
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_extension_origins_are_allowed(self):
        for origin in ("chrome-extension://abc", "moz-extension://abc"):
            self.assertEqual(self.get("/api/health", {"Origin": origin})[0], 200)

    def test_non_ascii_digits_are_rejected_cleanly(self):
        code, body, _ = self.get("/api/route?profile=a&host=x.org&port=%C2%B2")
        self.assertEqual((code, body["error"]), (400, "host and numeric port are required"))
        code, body, _ = self.get("/api/connections?profile=a&limit=%C2%B2")
        self.assertEqual(code, 200)

    def test_last_connection_is_per_port(self):
        code, body, _ = self.get("/api/route?profile=a&host=www.example.com&port=8443")
        self.assertEqual((code, body["last"]), (200, None))

    def test_dns_rebinding_host_is_rejected(self):
        req = urllib.request.Request("http://127.0.0.1:%d/api/routes" % self.port)
        req.add_unredirected_header("Host", "attacker.example:3127")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 403)


class LogRotationTest(unittest.TestCase):
    def test_large_log_is_truncated_after_reading(self):
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "log"))
        with open(os.path.join(tmp, "routes.json"), "w") as f:
            json.dump(ROUTES, f)
        path = os.path.join(tmp, "log", "a.log")
        with open(path, "w") as f:
            f.write(LOG_DIRECT_OK)
        state = status.State(tmp, max_log_bytes=10)
        state.collect()
        self.assertEqual(os.path.getsize(path), 0)
        self.assertEqual(state.last[("a", "example.org", 443)]["ok"], True)
        with open(path, "a") as f:
            f.write(LOG_SOCKS_OK)
        state.collect()
        self.assertEqual(state.last[("a", "example.net", 443)]["upstream"], "work")

    def test_last_connections_are_bounded(self):
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "log"))
        with open(os.path.join(tmp, "routes.json"), "w") as f:
            json.dump(ROUTES, f)
        with open(os.path.join(tmp, "log", "a.log"), "w") as f:
            for i in range(30):
                f.write(LOG_DIRECT_OK.replace("example.org", "h%d.example.org" % i))
        state = status.State(tmp, max_last=10)
        state.collect()
        self.assertEqual(len(state.last), 10)
        self.assertIn(("a", "h29.example.org", 443), state.last)


class ProbeDelayTest(unittest.TestCase):
    """Exits are measured every PROBE_INTERVAL, faster while any of them is down."""

    def test_all_up_waits_the_normal_interval(self):
        exits = {"direct": {"ok": True}, "upstreams": {"vpn": {"ok": True}, "work": {"ok": True}}}
        self.assertEqual(status.next_probe_delay(exits), status.PROBE_INTERVAL)

    def test_any_exit_down_probes_again_soon(self):
        for exits in ({"direct": {"ok": True}, "upstreams": {"vpn": {"ok": False}}},
                      {"direct": {"ok": False}, "upstreams": {"vpn": {"ok": True}}},
                      {"direct": None, "upstreams": {}}):
            self.assertEqual(status.next_probe_delay(exits), status.PROBE_RETRY_INTERVAL, exits)

    def test_no_upstreams_and_direct_up_waits_the_normal_interval(self):
        self.assertEqual(status.next_probe_delay({"direct": {"ok": True}, "upstreams": {}}), status.PROBE_INTERVAL)


class FakeGluetun:
    """Control server double: records PUT /v1/vpn/status calls."""

    def __init__(self, api_key):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        calls = self.calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_PUT(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.headers.get("X-API-Key") != api_key:
                    self.send_response(401)
                    self.end_headers()
                    return
                calls.append((self.path, body["status"]))
                data = json.dumps({"outcome": body["status"]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class RotateTest(unittest.TestCase):
    """POST /api/vpn/rotate: reconnects gluetun and reports the new exit IP."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "log"))
        with open(os.path.join(self.tmp, "routes.json"), "w") as f:
            json.dump(ROUTES, f)
        self.auth = os.path.join(self.tmp, "config.toml")
        with open(self.auth, "w") as f:
            f.write('[[roles]]\nname = "logpose"\nroutes = ["PUT /v1/vpn/status"]\nauth = "apikey"\napikey = "s3cret"\n')
        self.gluetun = FakeGluetun("s3cret")
        self.probes = iter([{"ok": False, "ip": None, "country": None, "error": "down", "checked_at": "t"},
                            {"ok": True, "ip": "3.3.3.3", "country": "US", "error": None, "checked_at": "t"}])
        saved = (status.VPN_CONTROL_URL, status.VPN_AUTH_FILE, status.probe_exit, status.ROTATE_POLL)
        status.VPN_CONTROL_URL, status.VPN_AUTH_FILE, status.ROTATE_POLL = self.gluetun.url, self.auth, 0
        status.probe_exit = lambda proxy: next(self.probes)
        self.addCleanup(lambda: self._restore(saved))
        self.state = status.State(self.tmp)
        self.state.exits = {"direct": {"ip": "1.1.1.1", "country": "VE", "ok": True},
                            "upstreams": {"vpn": {"ip": "2.2.2.2", "country": "US", "ok": True, "leak": False}}}
        self.server = status.make_server(self.state, "127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _restore(self, saved):
        status.VPN_CONTROL_URL, status.VPN_AUTH_FILE, status.probe_exit, status.ROTATE_POLL = saved
        self.server.shutdown()
        self.server.server_close()
        self.gluetun.close()

    def post(self, path="/api/vpn/rotate", headers=None):
        hdrs = {"X-Logpose-Action": "rotate-vpn"} if headers is None else headers
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.server.server_address[1], path),
                                     data=b"", headers=hdrs, method="POST")
        req.add_unredirected_header("Host", "127.0.0.1:3127")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as err:
            return err.code, json.load(err)

    def test_rotate_reconnects_and_reports_new_exit(self):
        code, body = self.post(headers={"X-Logpose-Action": "rotate-vpn", "Origin": "chrome-extension://abc"})
        self.assertEqual(code, 200)
        self.assertEqual(body, {"upstream": "vpn", "old_ip": "2.2.2.2", "new_ip": "3.3.3.3",
                                "country": "US", "changed": True})
        self.assertEqual(self.gluetun.calls, [("/v1/vpn/status", "stopped"), ("/v1/vpn/status", "running")])
        self.assertEqual(self.state.exits["upstreams"]["vpn"]["ip"], "3.3.3.3")
        self.assertFalse(self.state.exits["upstreams"]["vpn"]["leak"])

    def test_web_pages_cannot_rotate(self):
        code, body = self.post(headers={"X-Logpose-Action": "rotate-vpn", "Origin": "https://evil.example"})
        self.assertEqual((code, body["error"]), (403, "web page origins are not allowed"))
        self.assertEqual(self.gluetun.calls, [])

    def test_rotate_requires_the_action_header(self):
        code, body = self.post(headers={})
        self.assertEqual((code, body["error"]), (403, "missing X-Logpose-Action: rotate-vpn header"))
        self.assertEqual(self.gluetun.calls, [])

    def test_rotate_is_post_only(self):
        req = urllib.request.Request("http://127.0.0.1:%d/api/vpn/rotate" % self.server.server_address[1])
        req.add_unredirected_header("Host", "127.0.0.1:3127")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(self.gluetun.calls, [])

    def test_rotate_without_api_key_is_unavailable(self):
        for content in (None, 'apikey = "CHANGE_ME"\n'):
            if content is None:
                os.remove(self.auth)
            else:
                with open(self.auth, "w") as f:
                    f.write(content)
            code, body = self.post()
            self.assertEqual(code, 503)
            self.assertIn("config/vpn-auth/config.toml", body["error"])
        self.assertEqual(self.gluetun.calls, [])

    def test_rotate_reports_gluetun_rejection(self):
        with open(self.auth, "w") as f:
            f.write('apikey = "wrong"\n')
        code, body = self.post()
        self.assertEqual(code, 502)
        self.assertIn("401", body["error"])

    def test_dns_rebinding_host_cannot_rotate(self):
        req = urllib.request.Request("http://127.0.0.1:%d/api/vpn/rotate" % self.server.server_address[1],
                                     data=b"", headers={"X-Logpose-Action": "rotate-vpn"}, method="POST")
        req.add_unredirected_header("Host", "attacker.example:3127")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(self.gluetun.calls, [])


if __name__ == "__main__":
    unittest.main()
