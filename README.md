# DC Fabric Lab

A web GUI that sits on top of a predefined [containerlab](https://containerlab.dev) data-center
topology and lets you configure it to carry traffic: deploy the lab, bring up an eBGP IP fabric,
add the BGP EVPN overlay, create tenant networks and VRFs, attach hosts, connect a VRF to an ISP,
then ping, traceroute and iperf3 between hosts while the diagram shows live throughput on each link.

![DC Fabric Lab: iperf3 across pods with one uplink shut](docs/screenshot.png)

The switches are Nokia SR Linux containers. Hosts are `network-multitool` Linux containers.
The ISP is an FRR router that ships with its own config.

It runs in two modes:

| Mode | What answers | Needs |
|---|---|---|
| `sim` (default) | A built-in model of the fabric that reasons over the exact config the GUI generates: BGP comes up only when both ends agree, EVPN needs a path through a route reflector, ECMP hashes iperf streams across equal-cost paths, and failed pings explain why. | Python 3.10+ only |
| `clab` | The real lab: containerlab deploys it, SR Linux takes config over JSON-RPC, and hosts are driven with `docker exec`. | Linux host with Docker and containerlab |

## Quick start (simulation, any laptop)

```bash
pip install -r requirements.txt
python -m dcsim                      # http://127.0.0.1:8080
```

## Run the real lab in GitHub Codespaces (free tier)

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/SlimSidhom/dc-fabric-lab?quickstart=1)

The repo ships a `.devcontainer/` built on containerlab's own Codespaces image
(Docker-in-Docker with containerlab 0.82.0). Creating a codespace:

1. installs the Python dependencies and pre-pulls the SR Linux, multitool and FRR images (first start only, a few minutes);
2. starts the GUI in containerlab mode on the 3-stage lite topology and opens forwarded port 8080 in your browser.

Then click **Deploy lab** and follow the three tabs.

| Codespace machine | Use it for | Free hours per month* |
|---|---|---|
| 4-core / 16 GB (default) | `dc-3stage-lite` | about 30 |
| 8-core / 32 GB (choose it under *Machine type* when creating) | `dc-5stage` | about 15 |

\*GitHub's free plan is 120 core-hours and 15 GB of storage a month. The spending limit defaults to $0,
so a codespace stops instead of billing you. A codespace also stops after 30 idle minutes (adjustable in
your GitHub settings). The containers stop with it, so click **Deploy lab** again after a restart.

If the page doesn't open, run `bash scripts/run-lab.sh` in the codespace terminal. The background log is `/tmp/dcfabric-lab.log`.

## Run the real lab on a Google Cloud VM

`scripts/gcp-lab.sh` builds an Ubuntu 24.04 VM with Docker and containerlab, copies the app to it, and runs it as a
systemd service. The GUI only listens on the VM's `127.0.0.1` and you reach it through an SSH tunnel, so
no firewall port is opened. Run it from any machine with the `gcloud` CLI. Cloud Shell has it preinstalled:
clone the repo there, or upload the zip and unzip it.

```bash
gcloud config set project <PROJECT_ID>
scripts/gcp-lab.sh create          # e2-standard-8 Spot VM (8 vCPU / 32 GB) for the 5-stage lab, ~10 min
scripts/gcp-lab.sh tunnel          # keep it open, browse http://localhost:8080
                                   # (Cloud Shell: Web Preview > Preview on port 8080)
scripts/gcp-lab.sh stop            # when you're done: stop paying for CPU/RAM (disk is kept)
scripts/gcp-lab.sh start           # next session, then `tunnel` again and redeploy the lab from the GUI
scripts/gcp-lab.sh delete          # remove VM + disk
```

- `create --lite` makes an e2-standard-4 (4 vCPU / 16 GB) and starts on the lite topology.
- `install` pushes local code changes to the VM and restarts the app. `status`, `logs` and `ssh` do what they say.
- Defaults you can override with environment variables: `ZONE=europe-west1-b`, `SPOT=1` (Spot VM, stops if Google reclaims the capacity),
  `AUTO_STOP_HOURS=4` (the VM powers itself off 4 h after each boot as a cost guard; `sudo shutdown -c` on the VM cancels it),
  `DISK_GB=50`, `MACHINE`, `VM`, `PROJECT`, `LOCAL_PORT`.
- The project needs an active billing account. `create` checks this first and stops with instructions if billing is off.

## Run against a real containerlab lab on your own Linux host

```bash
# 1. Linux host (or WSL2 / a Linux VM) with Docker and containerlab installed
bash -c "$(curl -sL https://get.containerlab.dev)"

# 2. Pull images ahead of time (optional; containerlab pulls them on deploy)
docker pull ghcr.io/nokia/srlinux:24.10.1
docker pull ghcr.io/srl-labs/network-multitool
docker pull quay.io/frrouting/frr:9.1.0

# 3. Start the GUI on the same host (it needs to reach the lab's management network)
pip install -r requirements.txt
DCSIM_CLAB_CMD="sudo containerlab" python -m dcsim --mode clab --host 0.0.0.0
```

Then open `http://<host>:8080`, click **Deploy lab**, and work through the three tabs.

Resource guide. In CI, SR Linux 24.10 used about 1.8 GB of RAM per node: the lite lab took ~12 GB and the mini lab ~10 GB
on a 16 GB runner. Linux hosts and FRR use a few MB:

| Topology | SR Linux nodes | Linux containers | Suggested host |
|---|---|---|---|
| `dc-5stage` (default) | 12 | 6 | 32 GB RAM, 8 vCPU |
| `dc-3stage-lite` | 6 | 5 | 16 GB RAM, 4 vCPU |
| `dc-mini` (2 spines, 2 leaves, 1 gateway) | 5 | 5 | 12–16 GB RAM, 4 vCPU (runs in 8 GB, but swaps) |

Switch topology from the drop-down in the header while no lab is deployed.

## The predefined topologies

```
dc-5stage                                         dc-3stage-lite

ext1 ── isp ──┬── gw1 ──┐   WAN edge              ext1 ── isp ── gw1 (border leaf)
              └── gw2 ──┤                                         │
                    ss1 · ss2  super-spines (RR)           spine1 · spine2 (RR)
       ┌──────────────┴─────────────┐                    leaf1 · leaf2 · leaf3
  spine11 · spine12          spine21 · spine22             h1      h2      h3
  leaf11  · leaf12           leaf21  · leaf22
    h11      h12               h21      h22
        pod 1                      pod 2
```

Roles come from containerlab labels (`dcsim.role`: `superspine|spine|leaf|gateway|host|isp|external`,
plus `dcsim.pod`). Add leaves, pods or hosts to a `.clab.yml` in `topologies/` and the GUI,
addressing and config generation adapt.

## What the GUI configures

**1. Fabric**

- *Underlay (RFC 7938 eBGP):* /31 per fabric link from `10.0.0.0/16`, loopbacks (`system0`) from `10.255.0.0/24`.
  Super-spines share AS 65000. Spines share one AS per pod (65100 + pod). Each leaf and gateway gets its own AS (65200 + n, 65300 + n).
  ECMP uses `multipath allow-multiple-as` and `maximum-paths`.
- *Overlay:* iBGP EVPN in AS 65500 (`local-as`) between loopbacks. Route reflectors sit on the super-spines, or on the spines in a 3-stage topology.

**2. Networks**

- *Network* = MAC-VRF + bridged VXLAN interface + VLAN-tagged access sub-interface on each leaf that has an attached host.
  Route targets are set explicitly (`target:65500:<vni>`) because each leaf has a different underlay AS.
- *VRF* = IP-VRF + routed VXLAN interface (symmetric IRB, EVPN type-5). Every leaf gets the same anycast gateway on `irb0.<vlan>`,
  with ARP host routes advertised into EVPN.
- *External VRF* = the DC gateways add a VLAN sub-interface toward the ISP (`100.64.<vrf>.x/31`) and run eBGP inside the VRF.
  The ISP (FRR, AS 64999) accepts any peer in `100.64.0.0/16`, sends a default route, and announces `203.0.113.0/24`, where `ext1` lives.
- Hosts get `eth1.<vlan>` sub-interfaces, addresses, and routes to the other subnets in their VRF via the anycast gateway.

**3. Traffic:** ping, traceroute and iperf3 (TCP or UDP, parallel streams) between any attached host and `ext1`.
**Show path** highlights the equal-cost paths the flow can take. Click any link to shut it down and watch traffic move to the remaining paths.

Every change is staged against the design and pushed only when you click **Apply changes**. **Review** shows the exact
SR Linux CLI per device. Each device gets a single atomic transaction:

```
enter candidate private
delete … (removed objects, children first)
set …    (added / changed objects)
commit now
```

Clicking a device shows interfaces, BGP sessions, the pending, full and last-pushed config, and a box to run any CLI command on the node.

## Configuration (environment variables)

| Variable | Default | Purpose |
|---|---|---|
| `DCSIM_MODE` | `sim` | `sim` or `clab` (same as `--mode`) |
| `DCSIM_CLAB_CMD` | `containerlab` | e.g. `sudo containerlab` |
| `DCSIM_DOCKER_CMD` | `docker` | e.g. `sudo docker` |
| `DCSIM_SRL_USER` / `DCSIM_SRL_PASSWORD` | `admin` / `NokiaSrl1!` | SR Linux credentials (containerlab defaults) |
| `DCSIM_SRL_SCHEME` | `http` | JSON-RPC scheme toward SR Linux mgmt (`https` also works) |
| `DCSIM_PUSH_METHOD` | `jsonrpc` | `jsonrpc` (JSON-RPC `cli` method, falls back to `sr_cli` on error) or `sr_cli` (always `docker exec … sr_cli`) |
| `DCSIM_POLL_SECONDS` | `2` | Telemetry interval (interface counters, BGP state) |
| `DCSIM_PARALLEL` | `6` | Devices configured in parallel |
| `DCSIM_SRL_LICENSED` | unset | Simulation only: `1` models licensed SR Linux throughput (Gbit/s) instead of the 1,000-packets-per-second license-less cap |

The design you build is saved in `state/<lab-name>/intent.json`. In `clab` mode, what was last pushed is saved in `applied.json`.

## Tested on real SR Linux

On every push to `main`, the `real-lab` CI job deploys **`dc-3stage-lite` and `dc-mini` in parallel** with SR Linux 24.10.1 and
containerlab 0.82.0 on GitHub's standard runners (4 vCPU / 16 GB; free, because the repo is public). It drives each lab through the
app's API. Each run covers 38 checks, all passing on both topologies:
- eBGP underlay and iBGP EVPN with route reflectors;
- L2 and symmetric-IRB L3 networks, and the ISP hand-off;
- the host reachability matrix, including the isolation cases;
- iperf3 with live counters;
- link failure, VNI change, network removal, and full teardown and rebuild.

Config reaches the switches through the JSON-RPC `cli` method; the `sr_cli` fallback isn't needed.

The first run found one real bug: TCP stalled over VXLAN because SR Linux routed sub-interfaces default to a
1500-byte IP MTU. Fabric links are now configured with `ip-mtu 9000`, set as *Fabric link IP MTU* in step 1.

**Throughput is capped by SR Linux licensing, not by the host.** Without a license, the SR Linux container limits its datapath to
1,000 packets per second, so iperf3 reaches a few Mbit/s (3–4 Mbit/s in CI, on both the 8 GB and the 16 GB runner). The tests use
iperf3 to prove the path carries data end to end, not to measure capacity. The simulator models the same cap; set
`DCSIM_SRL_LICENSED=1` to simulate licensed nodes. If you have an SR Linux license file, containerlab loads it when you add
`license: <path-to-file>` under `kinds: nokia_srlinux:` in the topology.

If you pin a different SR Linux release, check `planner.py`, where every command lives in one place. Multipath and
routing-policy syntax have moved between releases. Older containerlab releases call the SR Linux types
`ixrd2l`/`ixrd3l` instead of `ixr-d2l`/`ixr-d3l`.

## Project layout

```
topologies/              containerlab files + ISP (FRR) config
dcsim/topology.py        reads a .clab.yml into roles, pods, links
dcsim/intent.py          the design you edit in the GUI (+ validation)
dcsim/planner.py         addressing plan, SR Linux CLI objects, host/ISP scripts, minimal diffs
dcsim/paths.py           ECMP path computation
dcsim/drivers/clab.py    containerlab + JSON-RPC + docker exec
dcsim/drivers/mock.py    the simulator
dcsim/app.py             FastAPI: REST, WebSocket, apply jobs, telemetry poller
dcsim/static/            the GUI (vanilla JS, no build step, fonts bundled for offline use)
tests/                   pytest: generator checks + end-to-end runs in simulation
tests/integration/       real_lab.py: end-to-end test against a real containerlab lab
.github/workflows/       CI: unit tests + real-lab job on GitHub Actions
.devcontainer/           GitHub Codespaces / VS Code dev container (containerlab Docker-in-Docker)
scripts/run-lab.sh       start the GUI (foreground or --background); picks sudo for docker/containerlab if needed
scripts/codespace-setup.sh  venv + dependencies + image pre-pull (Codespaces postCreate)
scripts/gcp-lab.sh       create / tunnel / stop / start / install / delete a Google Cloud VM running the lab
scripts/gcp-startup.sh   VM boot script: Docker + containerlab, kernel limits, image pre-pull, auto-stop
scripts/vm-install.sh    on the VM: venv + systemd service `dcfabric-lab`
```

## Tests

- `python -m pytest -q`: unit tests for addressing, config generation and diffs on every topology, plus end-to-end runs through the API in simulation mode.
- `tests/integration/real_lab.py`: the same journey a user takes in the GUI, against a **real** containerlab lab.
  It deploys the lab and applies the underlay, then the overlay with the tenant networks, and waits for every BGP session.
  It then pings every host pair (expecting isolation where the design says so) and the internet host, runs a traceroute
  and an iperf3 while checking live counters, shuts a link, changes a VNI, removes a network, tears everything down
  and rebuilds it. Diagnostics (activity log, `info flat` per switch, `docker stats`) go to `--out`.

  ```bash
  DCSIM_CLAB_CMD="sudo containerlab" python tests/integration/real_lab.py --topology topologies/dc-mini.clab.yml --out artifacts
  python tests/integration/real_lab.py --mode sim --topology topologies/dc-mini.clab.yml   # dry-run of the harness itself
  ```
- `.github/workflows/tests.yml` runs both on every push to `main`: the unit tests, then the real-lab job on `dc-3stage-lite` and `dc-mini`
  in parallel. Public repo, so the standard runners are free. *Actions > tests > Run workflow* runs a single topology
  (`dc-5stage` needs ~24 GB and doesn't fit a standard runner). Download the `real-lab-diagnostics-<topology>` artifact when a check fails.

## License

Copyright 2026 Slim Sidhom. Licensed under the [Apache License, Version 2.0](LICENSE); see also [NOTICE](NOTICE).

The bundled fonts (Barlow, Barlow Semi Condensed and IBM Plex Mono) are under the SIL Open Font License 1.1 (see `dcsim/static/fonts/`).
The container images the topologies run (SR Linux, FRR, network-multitool) are not part of this repository and keep their own licenses.
