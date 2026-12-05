#!/bin/sh
# Generates one privoxy config per profile from /etc/logpose (upstreams.conf and
# profiles/) and runs one privoxy per profile. If any of them stops, the
# container exits and its restart policy brings everything up again. Edit the config, then restart the router.
set -eu
trap 'exit 143' TERM INT

config=${LOGPOSE_CONFIG:-/etc/logpose}
run_dir=/run/logpose

gen-config.sh "$config/upstreams.conf" "$config/profiles" "$run_dir"

pids=''
for conf in "$run_dir"/*.conf; do
  name=${conf##*/}
  privoxy --no-daemon "$conf" &
  pids="$pids $!"
  printf 'logpose: profile %s on %s\n' "${name%.conf}" "$(sed -n 's/^listen-address //p' "$conf")"
done

while :; do
  for pid in $pids; do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo 'logpose: a privoxy instance stopped; exiting so the container restarts' >&2
      exit 1
    fi
  done
  sleep 5 &
  wait $!
done
