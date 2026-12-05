#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Compute Engine startup script for the DC Fabric Lab VM. Runs as root on every boot.
# First boot: Docker + containerlab + Python, kernel limits for many SR Linux nodes,
# pre-pulled lab images. Every boot: arm the auto-stop cost guard.
set -uo pipefail
STATE=/var/lib/dcfabric-lab
MARK="$STATE/provisioned"
mkdir -p "$STATE"

fail() { echo "DCFABRIC_FAILED: $*"; exit 1; }

if [ ! -f "$MARK" ]; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -y || fail "apt-get update"
  apt-get install -y python3-venv python3-pip curl ca-certificates || fail "apt-get install python3"

  # Docker CE + docker compose + containerlab (+ gh), per containerlab.dev/install
  curl -sL https://containerlab.dev/setup | bash -s "all"
  command -v docker >/dev/null || fail "docker was not installed"
  command -v containerlab >/dev/null || fail "containerlab was not installed"
  systemctl enable --now docker

  # A dozen SR Linux containers need more inotify instances than Ubuntu's default.
  cat > /etc/sysctl.d/90-dcfabric-lab.conf <<'EOF'
fs.inotify.max_user_instances = 8192
fs.inotify.max_user_watches = 1048576
EOF
  sysctl --system >/dev/null

  for img in ghcr.io/nokia/srlinux:24.10.1 ghcr.io/srl-labs/network-multitool quay.io/frrouting/frr:9.1.0; do
    docker pull -q "$img" || echo "pull of $img failed; containerlab will retry on deploy"
  done
  touch "$MARK"
fi
echo "DCFABRIC_READY"

# Cost guard: power off N hours after boot (metadata key auto-stop-hours, 0 = off).
hours="$(curl -sf -H 'Metadata-Flavor: Google' \
  http://metadata.google.internal/computeMetadata/v1/instance/attributes/auto-stop-hours || echo 0)"
case "$hours" in ''|*[!0-9]*) hours=0 ;; esac
if [ "$hours" -gt 0 ]; then
  shutdown -h "+$((hours * 60))" "dcfabric-lab auto-stop after ${hours}h (cancel with: sudo shutdown -c)"
fi
exit 0
