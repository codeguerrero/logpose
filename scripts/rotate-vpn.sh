#!/bin/sh
# Asks the VPN upstream for a new exit IP: the router tells gluetun to
# reconnect (a random server matching vpn.env) and waits for the new exit.
# Needs config/vpn-auth/config.toml with an apikey (see README).
set -u
port=${LOGPOSE_STATUS_PORT:-3127}
body=$(curl -sS --noproxy '*' --max-time 260 -X POST \
  -H 'X-Logpose-Action: rotate-vpn' -w '\n%{http_code}' \
  "http://127.0.0.1:$port/api/vpn/rotate") || { echo 'FAIL: router status API unreachable' >&2; exit 1; }
code=${body##*
}
json=${body%
*}
if [ "$code" != 200 ]; then
  printf 'FAIL (%s): %s\n' "$code" "$json" >&2
  exit 1
fi
printf '%s\n' "$json" | python3 -c '
import json, sys
d = json.load(sys.stdin)
print("%s: %s -> %s (%s)%s" % (d["upstream"], d["old_ip"] or "unknown", d["new_ip"], d["country"] or "?",
      "" if d["changed"] else "  [same IP: gluetun picked the same server, run it again]"))'
