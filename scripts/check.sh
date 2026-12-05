#!/bin/sh
# Shows container health and the exit IP of the direct route and of each
# upstream in config/upstreams.conf, measured from inside the router. Exits 1
# when a container is not running, an upstream does not answer, or an upstream
# exits from the direct IP.
set -u
cd "$(dirname "$0")/.."
endpoint=${IP_ENDPOINT:-https://api.ipify.org}
status=0

docker compose ps -a --format 'table {{.Name}}\t{{.Status}}'
for name in $(docker compose ps -a --format '{{.Name}}'); do
  if [ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" != true ]; then
    printf 'FAIL: %s is not running\n' "$name" >&2
    status=1
  fi
done
[ "$(docker inspect -f '{{.State.Running}}' logpose-router 2>/dev/null)" = true ] || exit 1

ip_via() { # <curl proxy args...>
  docker exec logpose-router curl -fsS --max-time 20 "$@" "$endpoint" 2>/dev/null || echo unreachable
}
direct=$(ip_via --noproxy '*')
printf '\n%-16s %s\n' direct "$direct"

upstreams=$(sed 's/#.*//' config/upstreams.conf | awk 'NF == 3')
while read -r up type address; do
  [ -n "$up" ] || continue
  if [ "$type" = socks5 ]; then proxy="socks5h://$address"; else proxy="http://$address"; fi
  ip=$(ip_via -x "$proxy")
  printf '%-16s %s\n' "$up" "$ip"
  if [ "$ip" = unreachable ]; then
    printf 'FAIL: %s does not answer\n' "$up" >&2
    status=1
  elif [ "$ip" = "$direct" ]; then
    printf 'FAIL: %s exits from the direct IP\n' "$up" >&2
    status=1
  fi
done <<EOF
$upstreams
EOF

printf '\nprofiles:\n'
docker exec logpose-router sh -c 'for c in /run/logpose/*.conf; do n=${c##*/}; printf "  %s -> 127.0.0.1:%s\n" "${n%.conf}" "$(sed -n "s/^listen-address .*://p" "$c")"; done'
[ "$status" -eq 0 ] && echo 'OK'
exit "$status"
