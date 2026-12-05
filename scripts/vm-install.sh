#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Runs on the VM (as root) after the app is copied to /opt/dcfabric-lab.
# Builds the venv and installs/restarts the dcfabric-lab systemd service.
# Usage: sudo bash /opt/dcfabric-lab/scripts/vm-install.sh [topology-file]
set -euo pipefail
APP=/opt/dcfabric-lab
TOPOLOGY="${1:-dc-5stage.clab.yml}"
STATE=/var/lib/dcfabric-lab/state

cd "$APP"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
mkdir -p "$STATE"

cat > /etc/systemd/system/dcfabric-lab.service <<EOF
[Unit]
Description=DC Fabric Lab GUI (containerlab mode)
After=docker.service network-online.target
Wants=docker.service network-online.target

[Service]
WorkingDirectory=$APP
Environment=DCSIM_MODE=clab
Environment=DCSIM_TOPOLOGY=$APP/topologies/$TOPOLOGY
ExecStart=$APP/.venv/bin/python -m dcsim --host 127.0.0.1 --port 8080 --state-dir $STATE
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable dcfabric-lab >/dev/null 2>&1
systemctl restart dcfabric-lab
sleep 2
systemctl is-active --quiet dcfabric-lab || { journalctl -u dcfabric-lab -n 30 --no-pager; exit 1; }
echo "dcfabric-lab is running on the VM at 127.0.0.1:8080 (topology: $TOPOLOGY)"
