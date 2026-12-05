#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Start the DC Fabric Lab GUI.
#   bash scripts/run-lab.sh               # foreground
#   bash scripts/run-lab.sh --background  # detached, log in /tmp/dcfabric-lab.log
# Settings (environment): DCSIM_MODE=clab|sim, DCSIM_TOPOLOGY, DCSIM_HOST, DCSIM_PORT
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

MODE="${DCSIM_MODE:-clab}"
TOPOLOGY="${DCSIM_TOPOLOGY:-topologies/dc-5stage.clab.yml}"
HOST="${DCSIM_HOST:-127.0.0.1}"
PORT="${DCSIM_PORT:-8080}"
LOG="${DCSIM_LOG:-/tmp/dcfabric-lab.log}"
PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"

if [ "$MODE" = "clab" ]; then
  # Use plain docker/containerlab when they work for this user, otherwise sudo.
  if [ "$(id -u)" -eq 0 ]; then
    export DCSIM_DOCKER_CMD="${DCSIM_DOCKER_CMD:-docker}" DCSIM_CLAB_CMD="${DCSIM_CLAB_CMD:-containerlab}"
  else
    for _ in $(seq 30); do docker info >/dev/null 2>&1 && break; sudo -n docker info >/dev/null 2>&1 && break; sleep 2; done
    if docker info >/dev/null 2>&1; then
      export DCSIM_DOCKER_CMD="${DCSIM_DOCKER_CMD:-docker}"
    else
      export DCSIM_DOCKER_CMD="${DCSIM_DOCKER_CMD:-sudo docker}"
    fi
    export DCSIM_CLAB_CMD="${DCSIM_CLAB_CMD:-sudo containerlab}"
  fi
  command -v containerlab >/dev/null || { echo "containerlab is not installed (see README)"; exit 1; }
fi

ARGS=(-m dcsim --mode "$MODE" --topology "$TOPOLOGY" --host "$HOST" --port "$PORT")
if [ "${1:-}" = "--background" ]; then
  pkill -f "dcsim --mode" 2>/dev/null || true
  if command -v setsid >/dev/null; then
    setsid nohup "$PY" "${ARGS[@]}" >"$LOG" 2>&1 < /dev/null &
  else
    nohup "$PY" "${ARGS[@]}" >"$LOG" 2>&1 < /dev/null &
  fi
  echo "DC Fabric Lab started in the background on port $PORT (log: $LOG)"
else
  exec "$PY" "${ARGS[@]}"
fi
