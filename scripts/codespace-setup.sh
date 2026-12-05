#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# One-time setup inside the GitHub Codespace (or any dev container / Linux host):
# Python venv with the app's dependencies, then pre-pull the lab images so the
# first "Deploy lab" click doesn't wait on downloads.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

SUDO=""
[ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null && SUDO="sudo"

if ! python3 -m venv --help >/dev/null 2>&1 || ! python3 -c "import ensurepip" >/dev/null 2>&1; then
  echo "==> Installing Python 3 + venv"
  if command -v apt-get >/dev/null; then
    $SUDO apt-get update -y && $SUDO apt-get install -y python3 python3-venv python3-pip
  elif command -v apk >/dev/null; then
    $SUDO apk add --no-cache python3 py3-pip
  fi
fi

echo "==> Creating .venv and installing requirements"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

if [ "${SKIP_PULL:-0}" != "1" ]; then
  DOCKER="docker"
  docker info >/dev/null 2>&1 || DOCKER="$SUDO docker"
  for _ in $(seq 30); do $DOCKER info >/dev/null 2>&1 && break; sleep 2; done
  if $DOCKER info >/dev/null 2>&1; then
    # every image referenced by the topology files
    images=$(grep -ho 'image: *[^ ]*' topologies/*.clab.yml | awk '{print $2}' | sort -u)
    for img in $images; do
      echo "==> Pulling $img"
      $DOCKER pull -q "$img" || echo "    (pull failed; containerlab will retry on deploy)"
    done
  else
    echo "==> Docker is not reachable yet; images will be pulled on the first deploy."
  fi
fi
echo "==> Setup done. Start the GUI with: bash scripts/run-lab.sh"
