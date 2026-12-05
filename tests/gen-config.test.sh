#!/bin/sh
# Tests for router/gen-config.sh. Runs on macOS and Alpine; no Docker needed.
set -u
root=$(cd "$(dirname "$0")/.." && pwd)
gen="$root/router/gen-config.sh"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
failures=0

fail() { printf 'FAIL: %s\n' "$1" >&2; failures=$((failures + 1)); }

# new_case <name>: fresh config in $c (upstreams.conf + profiles/), output in $o.
# Default upstreams: one HTTP and one SOCKS5, with arbitrary names.
new_case() {
  c="$scratch/$1/config"
  o="$scratch/$1/out"
  mkdir -p "$c/profiles"
  printf '# name type address\nvpn http vpn:8888\nwork-proxy socks5 work-proxy:1080\n' > "$c/upstreams.conf"
}
profile() { mkdir -p "$c/profiles/$1"; printf '%s\n' "$2" > "$c/profiles/$1/port"; }
run() { sh "$gen" "$c/upstreams.conf" "$c/profiles" "$o" > "$scratch/stdout" 2> "$scratch/stderr"; }
has_line() { grep -qxF "$2" "$1" || fail "$3: missing line '$2' in ${1##*/}"; }
expect_error() {
  if run; then fail "$1: expected a non-zero exit"; fi
  grep -qF "$2" "$scratch/stderr" || fail "$1: stderr lacks '$2' (got: $(cat "$scratch/stderr"))"
}

# Each profile gets its own config: its port, direct by default, then one rule
# per listed domain toward the upstream declared in upstreams.conf.
new_case basic
profile a 3128
printf 'gitlab.example.com\n' > "$c/profiles/a/work-proxy.txt"
printf 'video.example.org\n' > "$c/profiles/a/vpn.txt"
profile b 3129
run || fail "basic: exit $? ($(cat "$scratch/stderr"))"
has_line "$o/a.conf" 'listen-address 0.0.0.0:3128' basic
has_line "$o/a.conf" 'forward / .' basic
has_line "$o/a.conf" 'forward-socks5t .gitlab.example.com/ work-proxy:1080 .' basic
has_line "$o/a.conf" 'forward .video.example.org/ vpn:8888' basic
has_line "$o/b.conf" 'listen-address 0.0.0.0:3129' basic
grep -Eq '^forward-|^forward \.' "$o/b.conf" && fail "basic: profile without lists must only go direct"
[ "$(grep -n 'forward / \.' "$o/a.conf" | cut -d: -f1)" -lt "$(grep -n 'forward-socks5t' "$o/a.conf" | cut -d: -f1)" ] ||
  fail "basic: the direct default must come before the domain rules (last match wins)"
[ "$(cat "$o/ports")" = '3128 3129' ] || fail "basic: ports file is '$(cat "$o/ports")'"
# Each privoxy logs its connections to its own file for the status service.
has_line "$o/a.conf" 'debug 1' basic
has_line "$o/a.conf" 'debug 2' basic
has_line "$o/a.conf" 'debug 512' basic
[ -d "$o/log" ] || fail "basic: log dir was not created"
# routes.json describes the loaded rules, in privoxy order, for the status API.
expected_routes='{"upstreams":[{"name":"vpn","type":"http","address":"vpn:8888"},{"name":"work-proxy","type":"socks5","address":"work-proxy:1080"}],"profiles":[{"name":"a","port":3128,"rules":[{"host":"video.example.org","port":null,"subdomains":true,"upstream":"vpn"},{"host":"gitlab.example.com","port":null,"subdomains":true,"upstream":"work-proxy"}]},{"name":"b","port":3129,"rules":[]}]}'
actual_routes=$(python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1])), separators=(",", ":")))' "$o/routes.json" 2>&1)
[ "$actual_routes" = "$expected_routes" ] || fail "basic: routes.json is $actual_routes"

# Upstream names and addresses come only from upstreams.conf.
new_case custom-upstreams
printf 'office http 10.0.0.5:3128\n' > "$c/upstreams.conf"
profile a 3128
printf 'intranet.example.com\n' > "$c/profiles/a/office.txt"
run || fail "custom-upstreams: exit $? ($(cat "$scratch/stderr"))"
has_line "$o/a.conf" 'forward .intranet.example.com/ 10.0.0.5:3128' custom-upstreams

# Comments, blank lines, wildcards, leading dots and case are normalized.
new_case normalize
profile a 3128
printf '# comment\n\n  *.A.Example.com  \n.b.example.com\nc.example.com # trailing\n' > "$c/profiles/a/vpn.txt"
run || fail "normalize: exit $? ($(cat "$scratch/stderr"))"
has_line "$o/a.conf" 'forward .a.example.com/ vpn:8888' normalize
has_line "$o/a.conf" 'forward .b.example.com/ vpn:8888' normalize
has_line "$o/a.conf" 'forward .c.example.com/ vpn:8888' normalize

# IPv4 addresses match only themselves; an optional :port narrows a rule to it.
new_case ip-and-port
profile a 3128
printf '100.30.232.92:8080\n10.1.2.3\napi.example.com:8443\n' > "$c/profiles/a/vpn.txt"
run || fail "ip-and-port: exit $? ($(cat "$scratch/stderr"))"
has_line "$o/a.conf" 'forward 100.30.232.92:8080/ vpn:8888' ip-and-port
has_line "$o/a.conf" 'forward 10.1.2.3/ vpn:8888' ip-and-port
has_line "$o/a.conf" 'forward .api.example.com:8443/ vpn:8888' ip-and-port
ip_rules=$(python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))["profiles"][0]["rules"], separators=(",", ":")))' "$o/routes.json" 2>&1)
[ "$ip_rules" = '[{"host":"100.30.232.92","port":8080,"subdomains":false,"upstream":"vpn"},{"host":"10.1.2.3","port":null,"subdomains":false,"upstream":"vpn"},{"host":"api.example.com","port":8443,"subdomains":true,"upstream":"vpn"}]' ] ||
  fail "ip-and-port: routes.json rules are $ip_rules"

# Ports are normalized (leading zeros) so routes.json stays valid JSON.
new_case port-leading-zero
profile a 3128
printf 'example.com:0443\n' > "$c/profiles/a/vpn.txt"
run || fail "port-leading-zero: exit $? ($(cat "$scratch/stderr"))"
has_line "$o/a.conf" 'forward .example.com:443/ vpn:8888' port-leading-zero
python3 -c 'import json,sys; r=json.load(open(sys.argv[1]))["profiles"][0]["rules"][0]; sys.exit(r["port"] != 443)' "$o/routes.json" 2>/dev/null ||
  fail "port-leading-zero: routes.json must be valid JSON with port 443"

new_case port-out-of-range
profile a 3128
printf 'example.com:70000\n' > "$c/profiles/a/vpn.txt"
expect_error port-out-of-range "profile a: invalid domain 'example.com:70000'"

new_case port-zero
profile a 3128
printf 'example.com:0\n' > "$c/profiles/a/vpn.txt"
expect_error port-zero "profile a: invalid domain 'example.com:0'"

new_case bad-port
profile a 3128
printf 'api.example.com:http\n' > "$c/profiles/a/vpn.txt"
expect_error bad-port "profile a: invalid domain 'api.example.com:http'"

# The same domain may go to different upstreams in different profiles.
new_case per-profile
profile a 3128
printf 'same.example.com\n' > "$c/profiles/a/work-proxy.txt"
profile b 3129
printf 'same.example.com\n' > "$c/profiles/b/vpn.txt"
run || fail "per-profile: exit $? ($(cat "$scratch/stderr"))"
has_line "$o/a.conf" 'forward-socks5t .same.example.com/ work-proxy:1080 .' per-profile
has_line "$o/b.conf" 'forward .same.example.com/ vpn:8888' per-profile

new_case unknown-upstream
profile a 3128
printf 'x.example.com\n' > "$c/profiles/a/tor.txt"
expect_error unknown-upstream "profile a: unknown upstream 'tor' (defined: vpn work-proxy)"

new_case bad-upstream-type
printf 'vpn ftp vpn:21\n' > "$c/upstreams.conf"
profile a 3128
expect_error bad-upstream-type "upstreams.conf line 1: type 'ftp' must be http or socks5"

new_case bad-upstream-address
printf 'vpn http vpn\n' > "$c/upstreams.conf"
profile a 3128
expect_error bad-upstream-address "upstreams.conf line 1: address 'vpn' must be host:port"

new_case bad-upstream-host
printf 'vpn http "vpn":8888\n' > "$c/upstreams.conf"
profile a 3128
expect_error bad-upstream-host "upstreams.conf line 1: address '\"vpn\":8888' must be host:port"

new_case bad-upstream-fields
printf 'vpn http\n' > "$c/upstreams.conf"
profile a 3128
expect_error bad-upstream-fields "upstreams.conf line 1: expected 'name type host:port'"

new_case duplicate-upstream
printf 'vpn http vpn:8888\nvpn socks5 other:1080\n' > "$c/upstreams.conf"
profile a 3128
expect_error duplicate-upstream "upstreams.conf line 2: upstream 'vpn' is already defined"

new_case missing-upstreams
rm "$c/upstreams.conf"
profile a 3128
expect_error missing-upstreams "upstreams file $c/upstreams.conf does not exist"

new_case duplicate-domain
profile a 3128
printf 'x.example.com\n' > "$c/profiles/a/work-proxy.txt"
printf '*.X.example.com\n' > "$c/profiles/a/vpn.txt"
expect_error duplicate-domain "profile a: x.example.com is listed for more than one upstream"

new_case bad-domain
profile a 3128
printf 'https://x.example.com/path\n' > "$c/profiles/a/vpn.txt"
expect_error bad-domain "profile a: invalid domain 'https://x.example.com/path'"

new_case missing-port
mkdir -p "$c/profiles/a"
expect_error missing-port "profile a: missing port file"

new_case port-range
profile a 9000
expect_error port-range "profile a: port 9000 is outside 3128-3135"

new_case duplicate-port
profile a 3128
profile b 3128
expect_error duplicate-port "profile b: port 3128 is already used"

new_case no-profiles
expect_error no-profiles "no profiles in"

if [ "$failures" -gt 0 ]; then
  printf '%s failure(s)\n' "$failures" >&2
  exit 1
fi
echo 'gen-config: all tests passed'
