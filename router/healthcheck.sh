#!/bin/sh
# Healthy when every profile port accepts connections.
set -eu
ports=$(cat /run/logpose/ports)
for port in $ports; do
  nc -z 127.0.0.1 "$port"
done
