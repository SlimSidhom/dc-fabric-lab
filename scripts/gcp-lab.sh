#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# -----------------------------------------------------------------------------
# Run DC Fabric Lab on a Google Compute Engine VM.
#
# Run this from any machine with the gcloud CLI (your laptop, or Cloud Shell):
#
#   scripts/gcp-lab.sh create          # VM + Docker + containerlab + the app (8 vCPU / 32 GB, Spot)
#   scripts/gcp-lab.sh create --lite   # smaller VM (4 vCPU / 16 GB) for the 3-stage lite lab
#   scripts/gcp-lab.sh tunnel          # then open http://localhost:8080
#   scripts/gcp-lab.sh stop            # stop paying for CPU/RAM (disk is kept)
#   scripts/gcp-lab.sh start           # start again later, then `tunnel`
#   scripts/gcp-lab.sh install         # push code changes to the VM and restart the app
#   scripts/gcp-lab.sh status | logs | ssh
#   scripts/gcp-lab.sh delete          # remove the VM and its disk
#
# The GUI listens on 127.0.0.1 on the VM and is reached through an SSH tunnel:
# no firewall rule is opened and the app is never exposed to the internet.
#
# Settings (environment variables, all optional):
#   PROJECT          Google Cloud project   (default: gcloud's configured project)
#   ZONE             europe-west1-b
#   VM               dcfabric-lab
#   MACHINE          e2-standard-8           (e2-standard-4 with --lite)
#   SPOT             1                        (0 = standard on-demand VM)
#   DISK_GB          50
#   AUTO_STOP_HOURS  4                        (VM powers itself off after N hours; 0 = never)
#   LOCAL_PORT       8080                     (local end of the SSH tunnel)
# -----------------------------------------------------------------------------
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"

CMD="${1:-help}"; shift || true
LITE=0; YES=0
for a in "$@"; do
  case "$a" in
    --lite) LITE=1 ;;
    --yes|-y) YES=1 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

VM="${VM:-dcfabric-lab}"
ZONE="${ZONE:-europe-west1-b}"
SPOT="${SPOT:-1}"
DISK_GB="${DISK_GB:-50}"
AUTO_STOP_HOURS="${AUTO_STOP_HOURS:-4}"
LOCAL_PORT="${LOCAL_PORT:-8080}"
if [ "$LITE" = 1 ]; then
  MACHINE="${MACHINE:-e2-standard-4}"; TOPOLOGY="dc-3stage-lite.clab.yml"
else
  MACHINE="${MACHINE:-e2-standard-8}"; TOPOLOGY="dc-5stage.clab.yml"
fi

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }

command -v gcloud >/dev/null || die "gcloud CLI not found. Install it (https://cloud.google.com/sdk/docs/install) or run this from Cloud Shell."
PROJECT="${PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"

gc()  { gcloud --project "$PROJECT" --quiet "$@"; }
ssh_vm() { gc compute ssh "$VM" --zone "$ZONE" "$@"; }

need_project() {
  [ -n "$PROJECT" ] && [ "$PROJECT" != "(unset)" ] || die "No project set. Run: gcloud config set project <PROJECT_ID>   (or export PROJECT=...)"
}

check_billing() {
  local enabled
  enabled="$(gcloud billing projects describe "$PROJECT" --format='value(billingEnabled)' 2>/dev/null || true)"
  case "$enabled" in
    True|true) return 0 ;;
    False|false)
      die "Billing is not enabled on project '$PROJECT', so Compute Engine cannot create VMs.
   Fix it in the console: Billing > Account management. If your billing account was closed for
   an unpaid balance, pay it and add a valid card (or contact Cloud Billing support to reinstate
   it), then link the account to this project:
     gcloud billing projects link $PROJECT --billing-account=<ACCOUNT_ID>" ;;
    *) warn "Could not read the billing status of '$PROJECT' (continuing; VM creation will fail if billing is off)." ;;
  esac
}

vm_status() { gc compute instances describe "$VM" --zone "$ZONE" --format='value(status)' 2>/dev/null || true; }

wait_ready() {
  say "Waiting for the VM to finish installing Docker + containerlab and pulling images (5-10 min)..."
  local out
  for _ in $(seq 1 80); do
    out="$(gc compute instances get-serial-port-output "$VM" --zone "$ZONE" 2>/dev/null || true)"
    if grep -q "DCFABRIC_READY" <<<"$out"; then
      say "VM provisioned."
      return 0
    fi
    if grep -q "DCFABRIC_FAILED" <<<"$out"; then
      grep -A3 "DCFABRIC_FAILED" <<<"$out" | tail -4 >&2
      die "Provisioning failed on the VM. Inspect with: $0 ssh   then   sudo journalctl -u google-startup-scripts"
    fi
    printf '.'; sleep 15
  done
  echo
  die "Timed out waiting for provisioning. Check: gcloud compute instances get-serial-port-output $VM --zone $ZONE"
}

install_app() {
  local tmp tgz
  tmp="$(mktemp -d)"; tgz="$tmp/dcfabric-lab.tgz"
  say "Packaging the app"
  COPYFILE_DISABLE=1 tar -C "$ROOT" -czf "$tgz" \
      --exclude='./.git' --exclude='./.venv' --exclude='./state' --exclude='./clab-*' \
      --exclude='./topologies/clab-*' --exclude='*/__pycache__' --exclude='./.pytest_cache' .
  say "Copying it to $VM"
  gc compute scp "$tgz" "$VM:/tmp/dcfabric-lab.tgz" --zone "$ZONE"
  rm -rf "$tmp"
  say "Installing and (re)starting the dcfabric-lab service"
  ssh_vm --command "sudo mkdir -p /opt/dcfabric-lab && sudo tar -xzf /tmp/dcfabric-lab.tgz -C /opt/dcfabric-lab && sudo bash /opt/dcfabric-lab/scripts/vm-install.sh $TOPOLOGY"
}

case "$CMD" in
  create)
    need_project
    check_billing
    [ -z "$(vm_status)" ] || die "VM '$VM' already exists in $ZONE. Use: $0 start | install | delete"
    say "Enabling the Compute Engine API (no-op if already on)"
    gc services enable compute.googleapis.com
    args=(compute instances create "$VM" --zone "$ZONE" --machine-type "$MACHINE"
          --image-family ubuntu-2404-lts-amd64 --image-project ubuntu-os-cloud
          --boot-disk-size "${DISK_GB}GB" --boot-disk-type pd-balanced
          --metadata-from-file "startup-script=$HERE/gcp-startup.sh"
          --metadata "auto-stop-hours=$AUTO_STOP_HOURS"
          --labels app=dcfabric-lab)
    if [ "$SPOT" = 1 ]; then
      args+=(--provisioning-model=SPOT --instance-termination-action=STOP)
    fi
    say "Creating $VM ($MACHINE, $([ "$SPOT" = 1 ] && echo Spot || echo on-demand)) in $ZONE, project $PROJECT"
    gc "${args[@]}"
    wait_ready
    install_app
    say "Done. Next: $0 tunnel   then open http://localhost:$LOCAL_PORT"
    [ "$AUTO_STOP_HOURS" != 0 ] && say "Cost guard: the VM powers itself off ${AUTO_STOP_HOURS}h after each boot (cancel on the VM with: sudo shutdown -c)."
    ;;

  install)
    need_project
    [ "$(vm_status)" = "RUNNING" ] || die "VM '$VM' is not running. Start it with: $0 start"
    install_app
    ;;

  tunnel)
    need_project
    [ "$(vm_status)" = "RUNNING" ] || die "VM '$VM' is not running. Start it with: $0 start"
    say "Tunnel open: http://localhost:$LOCAL_PORT  (Ctrl-C to close)"
    say "In Cloud Shell, use Web Preview > Preview on port $LOCAL_PORT instead of localhost."
    ssh_vm -- -N -L "${LOCAL_PORT}:127.0.0.1:8080"
    ;;

  status)
    need_project
    st="$(vm_status)"
    [ -n "$st" ] || { echo "VM '$VM' does not exist in $ZONE."; exit 0; }
    gc compute instances describe "$VM" --zone "$ZONE" \
      --format='table(name,status,machineType.basename(),scheduling.provisioningModel,zone.basename())'
    if [ "$st" = "RUNNING" ]; then
      ssh_vm --command "systemctl is-active dcfabric-lab; sudo containerlab inspect --all 2>/dev/null | head -40" || true
    fi
    ;;

  logs)
    need_project
    ssh_vm --command "sudo journalctl -u dcfabric-lab -n 100 -f"
    ;;

  ssh)
    need_project
    ssh_vm
    ;;

  stop)
    need_project
    say "Stopping $VM (containers stop too; redeploy the lab from the GUI after the next start)"
    gc compute instances stop "$VM" --zone "$ZONE"
    ;;

  start)
    need_project
    gc compute instances start "$VM" --zone "$ZONE"
    say "Started. The GUI comes back automatically; open it with: $0 tunnel"
    ;;

  delete)
    need_project
    if [ "$YES" != 1 ]; then
      read -r -p "Delete VM '$VM' and its disk in $ZONE (project $PROJECT)? This cannot be undone. [y/N] " ans
      [ "$ans" = "y" ] || [ "$ans" = "Y" ] || { echo "Cancelled."; exit 0; }
    fi
    gc compute instances delete "$VM" --zone "$ZONE" --delete-disks=all
    ;;

  help|-h|--help|*)
    awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); if ($0 !~ /^-+$/) print; next } NR > 2 { exit }' "$0"
    ;;
esac
