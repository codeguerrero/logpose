#!/bin/sh
# Builds the router image and checks real routing without real upstreams:
# the upstream hostnames do not exist on this test network, so a listed
# domain must fail (never go direct) and an unlisted one must go direct.
# Needs Docker and internet access from containers.
set -u
root=$(cd "$(dirname "$0")/.." && pwd)
scratch=$(mktemp -d)
image=logpose-router-smoke
name=logpose-router-smoke-$$
cleanup() { docker rm -f "$name" >/dev/null 2>&1; rm -rf "$scratch"; }
trap cleanup EXIT
failures=0
fail() { printf 'FAIL: %s\n' "$1" >&2; failures=$((failures + 1)); }

cfg=$scratch/config
mkdir -p "$cfg/profiles/a" "$cfg/profiles/b"
printf 'up-http http missing-http:8888\nup-socks socks5 missing-socks:1080\n' > "$cfg/upstreams.conf"
echo 3128 > "$cfg/profiles/a/port"
printf 'example.com\n1.1.1.1:443\n' > "$cfg/profiles/a/up-http.txt"
echo 3129 > "$cfg/profiles/b/port"
echo 'example.org' > "$cfg/profiles/b/up-socks.txt"

docker build -q -t "$image" "$root/router" >/dev/null || { echo 'FAIL: image build' >&2; exit 1; }
docker run -d --name "$name" -v "$cfg:/etc/logpose:ro" "$image" >/dev/null ||
  { echo 'FAIL: container start' >&2; exit 1; }

tries=0
until docker exec "$name" /usr/local/bin/healthcheck.sh 2>/dev/null; do
  tries=$((tries + 1))
  [ "$tries" -le 20 ] || { fail 'router never became healthy'; docker logs "$name" >&2; exit 1; }
  sleep 1
done

# code <port> <url>: HTTP status seen by a client of that profile (000 = no response).
code() {
  docker exec "$name" curl -s -o /dev/null -w '%{http_code}' --max-time 20 \
    -x "http://127.0.0.1:$1" "$2"
}

c=$(code 3128 https://example.org/); [ "$c" = 200 ] || fail "profile a: unlisted example.org should go direct (got $c)"
c=$(code 3128 https://www.example.com/); [ "$c" != 200 ] || fail 'profile a: example.com is listed for up-http and must not go direct'
c=$(code 3129 https://example.com/); [ "$c" = 200 ] || fail "profile b: unlisted example.com should go direct (got $c)"
c=$(code 3129 https://example.org/); [ "$c" != 200 ] || fail 'profile b: example.org is listed for up-socks and must not go direct'

# connect <port> <url>: status of the proxy's CONNECT reply (200 = tunnel opened).
connect() {
  docker exec "$name" curl -s -o /dev/null -w '%{http_connect}' --max-time 20 \
    -x "http://127.0.0.1:$1" "$2"
}
c=$(connect 3128 https://1.1.1.1/); [ "$c" != 200 ] || fail 'profile a: 1.1.1.1:443 is listed for up-http and must not go direct'
c=$(connect 3128 https://1.0.0.1/); [ "$c" = 200 ] || fail "profile a: unlisted 1.0.0.1 should go direct (got $c)"
c=$(connect 3129 https://1.1.1.1/); [ "$c" = 200 ] || fail "profile b: 1.1.1.1 is unlisted there and should go direct (got $c)"

# The status API reports what privoxy actually did, per connection.
api() { docker exec "$name" curl -s --max-time 5 "http://127.0.0.1:3127$1"; }
field() { python3 -c 'import json,sys; d=json.load(sys.stdin); print(eval(sys.argv[1], {"d": d}))' "$1"; }
sleep 2
r=$(api '/api/route?profile=a&host=example.org&port=443')
[ "$(printf '%s' "$r" | field 'd["last"]["upstream"], d["last"]["observed"], d["last"]["ok"]')" = '(None, True, True)' ] ||
  fail "status: example.org should be an observed, successful direct connection (got $r)"
r=$(api '/api/route?profile=a&host=www.example.com&port=443')
[ "$(printf '%s' "$r" | field 'd["rule_upstream"], d["last"]["upstream"], d["last"]["observed"], d["last"]["ok"]')" = "('up-http', 'up-http', True, False)" ] ||
  fail "status: www.example.com should be an observed, failed up-http connection (got $r)"
r=$(api '/api/route?profile=b&host=example.org&port=443')
[ "$(printf '%s' "$r" | field 'd["last"]["upstream"], d["last"]["observed"], d["last"]["ok"]')" = "('up-socks', False, False)" ] ||
  fail "status: a failed SOCKS connection should be inferred from the rules (got $r)"
r=$(docker exec "$name" curl -s -o /dev/null -w '%{http_code}' -H 'Origin: https://evil.example' http://127.0.0.1:3127/api/routes)
[ "$r" = 403 ] || fail "status: web page origins must be refused (got $r)"

# Invalid profiles stop the container instead of serving a partial config.
echo 'bad domain' > "$cfg/profiles/a/up-http.txt"
docker restart "$name" >/dev/null 2>&1
sleep 2
[ "$(docker inspect -f '{{.State.Running}}' "$name")" = false ] || fail 'invalid profile: router kept running'

if [ "$failures" -gt 0 ]; then
  printf '%s failure(s)\n' "$failures" >&2
  exit 1
fi
echo 'router-smoke: all tests passed'
