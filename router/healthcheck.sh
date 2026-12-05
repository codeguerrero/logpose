#!/bin/sh
# Healthy when every profile port and the status API accept connections.
set -eu
ports=$(cat /run/logpose/ports)
for port in $ports 3127; do
  nc -z 127.0.0.1 "$port"
done
