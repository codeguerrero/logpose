#!/bin/sh
# Runs every test. Set LOGPOSE_SKIP_DOCKER=1 to skip the Docker smoke test.
set -eu
dir=$(cd "$(dirname "$0")" && pwd)
sh "$dir/gen-config.test.sh"
python3 -m unittest discover -s "$dir" -p '*_test.py'
[ "${LOGPOSE_SKIP_DOCKER:-}" = 1 ] || sh "$dir/router-smoke.sh"
