#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""End-to-end test against a REAL containerlab lab, driven through the app's API
exactly the way the GUI does it.

    python tests/integration/real_lab.py --topology topologies/dc-mini.clab.yml --out artifacts

Stages (each one is a PASS/FAIL check; diagnostics are always collected):
  deploy -> underlay -> BGP up -> overlay -> EVPN up -> reachability matrix
  -> traceroute -> iperf3 + live counters -> link failure & recovery
  -> VNI change (delete + recreate in one commit) -> network removal
  -> full teardown (overlay off, underlay off) -> rebuild -> destroy

Needs: Docker, containerlab (sudo is fine: set DCSIM_CLAB_CMD="sudo containerlab").
Not collected by pytest (file name doesn't start with test_).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]


class Run:
    def __init__(self, base: str, out: Path):
        self.c = httpx.Client(base_url=base, timeout=180)
        self.out = out
        self.results: list[dict] = []
        self.t0 = time.time()

    # ------------------------------------------------------------- helpers
    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append({"name": name, "ok": bool(ok), "detail": detail, "t": round(time.time() - self.t0)})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""), flush=True)
        return bool(ok)

    def job(self, resp: httpx.Response, timeout: float) -> dict:
        resp.raise_for_status()
        jid = resp.json()["id"]
        end = time.time() + timeout
        while time.time() < end:
            j = self.c.get(f"/api/jobs/{jid}").json()
            if j["status"] != "running":
                return j
            time.sleep(2)
        return {"status": "timeout", "result": {"ok": False, "error": f"job did not finish in {timeout}s"}}

    def intent(self) -> dict:
        return self.c.get("/api/intent").json()

    def put_intent(self, it: dict):
        r = self.c.put("/api/intent", json=it)
        if r.status_code != 200:
            raise RuntimeError(f"intent rejected: {r.text}")

    def apply(self, label: str, timeout: float = 300) -> bool:
        j = self.job(self.c.post("/api/apply"), timeout)
        res = j.get("result") or {}
        bad = [n for n, v in (res.get("nodes") or {}).items() if not v.get("ok")]
        detail = f"{len(res.get('nodes') or {})} node(s) updated" + (f"; failed: {', '.join(bad)}" if bad else "")
        if not res.get("ok", False) and not bad:
            detail = res.get("error", "apply failed")
        ok = self.check(f"apply: {label}", j["status"] == "done" and res.get("ok", False), detail)
        if not ok:
            self.print_log_tail(60)
        return ok

    def wait_sessions(self, label: str, timeout: float) -> bool:
        """Wait until every BGP session the pushed config defines is established."""
        end = time.time() + timeout
        down: list[str] = []
        total = expected = 0
        time.sleep(5)  # let the poller pick up the new config
        while time.time() < end:
            t = self.c.get("/api/telemetry").json()
            s, expected = t.get("sessions", {}), t.get("expected_sessions", 0)
            total = sum(len(v) for v in s.values())
            down = [f"{n}->{ip}:{st}" for n, peers in s.items() for ip, st in peers.items() if st != "established"]
            if expected and total == expected and not down:
                return self.check(f"BGP: {label}", True, f"{total} sessions established "
                                                         f"after {round(timeout - (end - time.time()))}s")
            time.sleep(4)
        return self.check(f"BGP: {label}", False, f"{total}/{expected} sessions reported, "
                                                  f"{len(down)} not established: {', '.join(down[:12])}")

    def ping(self, src: str, dst: str, count: int = 2) -> dict:
        return self.c.post("/api/traffic/ping", json={"src": src, "dst": dst, "count": count}).json()

    def ping_until(self, src: str, dst: str, timeout: float) -> dict:
        end = time.time() + timeout
        r: dict = {}
        while time.time() < end:
            r = self.ping(src, dst, 3)
            if r.get("ok"):
                return r
            time.sleep(4)
        return r

    def cli(self, node: str, cmd: str) -> str:
        return self.c.get(f"/api/nodes/{node}/cli", params={"cmd": cmd}).json().get("output", "")

    def print_log_tail(self, n: int):
        try:
            log = self.c.get("/api/log").json()[-n:]
            print("----- activity log (tail) -----")
            for m in log:
                print(f"  {m.get('level','?'):5} {m.get('src','')[:12]:12} {m.get('msg','')}")
            print("-------------------------------", flush=True)
        except Exception as e:
            print(f"(could not read activity log: {e})")


def expected_pairs(state: dict) -> list[tuple[str, str, bool, str]]:
    """(src_host, dst_endpoint_id, should_work, why) for every host pair."""
    intent = state["intent"]
    vrf_of = {s["name"]: s.get("vrf") for s in intent["segments"]}
    ext = {v["name"] for v in intent["vrfs"] if v.get("external")}
    atts = state["attachments"]
    out = []
    srcs = sorted({a["host"] for a in atts})
    for src in srcs:
        mine = [a for a in atts if a["host"] == src]
        my_segs = {a["segment"] for a in mine}
        my_vrfs = {vrf_of[s] for s in my_segs if vrf_of[s]}
        for b in atts:
            if b["host"] == src:
                continue
            if b["segment"] in my_segs:
                out.append((src, f"{b['host']}/{b['segment']}", True, f"same network {b['segment']}"))
            elif vrf_of[b["segment"]] and vrf_of[b["segment"]] in my_vrfs:
                out.append((src, f"{b['host']}/{b['segment']}", True, f"routed in VRF {vrf_of[b['segment']]}"))
            else:
                out.append((src, f"{b['host']}/{b['segment']}", False, "different VRF / layer-2 only"))
        if my_vrfs & ext:
            out.append((src, "ext1", True, "VRF exported to the ISP"))
    return out


def collect(run: Run, out: Path, srl_nodes: list[str], clab_cmd: str, topo: Path):
    (out / "nodes").mkdir(parents=True, exist_ok=True)
    try:
        (out / "activity.log").write_text("\n".join(
            f"{time.strftime('%H:%M:%S', time.gmtime(m.get('ts', 0)))} {m.get('level','?'):5} {m.get('src','')}: {m.get('msg','')}"
            for m in run.c.get("/api/log").json()))
        (out / "state.json").write_text(json.dumps(run.c.get("/api/state").json(), indent=1))
        (out / "telemetry.json").write_text(json.dumps(run.c.get("/api/telemetry").json(), indent=1))
    except Exception as e:
        print(f"(could not read app state: {e})")
    for n in srl_nodes:
        parts = []
        for cmd in ("show version", "show network-instance default protocols bgp neighbor",
                    "show network-instance summary", "info flat"):
            try:
                parts.append(f"===== {cmd}\n{run.cli(n, cmd)}")
            except Exception as e:
                parts.append(f"===== {cmd}\nerror: {e}")
        (out / "nodes" / f"{n}.txt").write_text("\n\n".join(parts))
    for name, cmd in (("docker-stats.txt", "docker stats --no-stream"),
                      ("containerlab-inspect.txt", f"{clab_cmd} inspect -t {topo}"),
                      ("free.txt", "free -m")):
        try:
            res = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=60)
            (out / name).write_text(res.stdout + res.stderr)
        except Exception as e:
            (out / name).write_text(str(e))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--topology", default="topologies/dc-mini.clab.yml")
    ap.add_argument("--out", default="artifacts")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--keep", action="store_true", help="leave the lab running at the end")
    ap.add_argument("--mode", default="clab", choices=["clab", "sim"], help="sim = dry-run this harness on the simulator")
    ap.add_argument("--min-iperf-mbps", type=float, default=float(os.environ.get("MIN_IPERF_MBPS", "1")),
                    help="fail the iperf3 check below this throughput")
    a = ap.parse_args()

    topo = (ROOT / a.topology).resolve() if not Path(a.topology).is_absolute() else Path(a.topology)
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    clab_cmd = os.environ.get("DCSIM_CLAB_CMD", "containerlab")

    app_log = open(out / "app.log", "w")
    app = subprocess.Popen([sys.executable, "-m", "dcsim", "--mode", a.mode, "--topology", str(topo),
                            "--port", str(a.port), "--state-dir", str(out / "state")],
                           cwd=ROOT, stdout=app_log, stderr=subprocess.STDOUT)
    run = Run(f"http://127.0.0.1:{a.port}", out)
    srl_nodes: list[str] = []
    try:
        for _ in range(60):
            try:
                st = run.c.get("/api/state").json()
                break
            except Exception:
                time.sleep(1)
        else:
            run.check("app starts", False, "no answer on the API after 60 s")
            return 1
        run.check("app starts", True, f"mode={st['mode']} topology={st['topology']['file']}")
        srl_nodes = [n["name"] for n in st["topology"]["nodes"] if n["kind"] in ("nokia_srlinux", "srl")]

        # ---------------------------------------------------------- deploy
        j = run.job(run.c.post("/api/lab/deploy"), 1200)
        st = run.c.get("/api/state").json()
        if not run.check("deploy lab", j["status"] == "done" and st["lab"]["state"] == "running",
                         f"lab state {st['lab']['state']}, {len(st['lab'].get('nodes', {}))} containers"):
            run.print_log_tail(80)
            return 1
        print(run.cli(srl_nodes[0], "show version"), flush=True)

        run.c.post("/api/intent/example")

        # -------------------------------------------------------- underlay
        it = run.intent()
        it["fabric"]["underlay"] = True
        run.put_intent(it)
        if not run.apply("underlay (eBGP fabric)"):
            return 1
        run.wait_sessions("underlay established", 240)
        via = sorted({m["msg"].split("(")[0].replace("committed", "").strip()
                      for m in run.c.get("/api/log").json() if m.get("msg", "").startswith("committed")})
        run.check("config push method", bool(via), ", ".join(via))

        # --------------------------------------------------------- overlay
        it = run.intent()
        it["fabric"]["overlay"] = True
        run.put_intent(it)
        if not run.apply("EVPN overlay + tenant networks"):
            return 1
        run.wait_sessions("underlay + overlay + WAN established", 300)

        # ---------------------------------------------------- reachability
        st = run.c.get("/api/state").json()
        pairs = expected_pairs(st)
        first_ok = next((p for p in pairs if p[2]), None)
        if first_ok:
            r = run.ping_until(first_ok[0], first_ok[1], 120)
            run.check(f"first ping {first_ok[0]} -> {first_ok[1]} (convergence)", r.get("ok"),
                      f"{r.get('received')}/{r.get('sent')} replies")
        for src, dst, should, why in pairs:
            r = run.ping_until(src, dst, 40) if should else run.ping(src, dst, 2)
            got = bool(r.get("ok"))
            run.check(f"ping {src} -> {dst} {'reachable' if should else 'isolated'} ({why})", got == should,
                      f"{r.get('received')}/{r.get('sent')} replies" + ("" if got == should else f"; output: {r.get('output','')[-200:]}"))

        ext_src = next((p[0] for p in pairs if p[1] == "ext1"), None)
        if ext_src:
            r = run.c.post("/api/traffic/traceroute", json={"src": ext_src, "dst": "ext1"}).json()
            run.check(f"traceroute {ext_src} -> ext1", r.get("ok"), " ".join(h["ip"] for h in r.get("hops", [])))

        # ------------------------------------------------- iperf + counters
        cross = next((p for p in pairs if p[2] and p[1] != "ext1"
                      and st["attachments"] and _leaf(st, p[0]) != _leaf(st, p[1].split("/")[0])), first_ok)
        if cross:
            jr = run.c.post("/api/traffic/iperf", json={"src": cross[0], "dst": cross[1], "duration": 8, "streams": 2})
            time.sleep(6)
            links = run.c.get("/api/telemetry").json().get("links", {})
            busy = {k: max(v["ab"], v["ba"]) for k, v in links.items() if max(v["ab"], v["ba"]) > 1e6}
            run.check("live counters show the iperf traffic on fabric links", bool(busy),
                      ", ".join(f"{k.split('--')[0]}={v / 1e6:.0f}Mb/s" for k, v in list(busy.items())[:4]))
            j = run.job(jr, 60)
            res = j.get("result") or {}
            run.check(f"iperf3 {cross[0]} -> {cross[1]} (floor {a.min_iperf_mbps:g} Mbit/s)",
                      res.get("ok") and res.get("bps", 0) >= a.min_iperf_mbps * 1e6,
                      f"{res.get('bps', 0) / 1e6:.1f} Mbit/s" if res.get("ok") else str(res.get("error")))

        # ------------------------------------------------- link failure
        if cross:
            leaf = _leaf(st, cross[0])
            fl = next((l for l in st["topology"]["links"] if l["kind"] == "fabric" and leaf in (l["a"], l["b"])), None)
            if fl:
                j = run.job(run.c.post("/api/links/admin", json={"link": fl["id"], "enabled": False}), 120)
                run.check(f"shut link {fl['id']}", j["status"] == "done")
                time.sleep(8)
                r = run.ping_until(cross[0], cross[1], 60)
                run.check(f"traffic survives the failure ({cross[0]} -> {cross[1]})", r.get("ok"),
                          f"{r.get('received')}/{r.get('sent')} replies")
                j = run.job(run.c.post("/api/links/admin", json={"link": fl["id"], "enabled": True}), 120)
                run.check(f"restore link {fl['id']}", j["status"] == "done")
                run.wait_sessions("all sessions back after link restore", 180)

        # ----------------------------------------- change and remove services
        it = run.intent()
        web = next(s for s in it["segments"] if s["name"] == "web")
        web["vni"] += 1
        run.put_intent(it)
        if run.apply(f"change VNI of 'web' to {web['vni']} (mac-vrf deleted + recreated in one commit)"):
            web_pair = next((p for p in expected_pairs(run.c.get('/api/state').json())
                             if p[2] and p[1].endswith("/web")), None)
            if web_pair:
                r = run.ping_until(web_pair[0], web_pair[1], 90)
                run.check(f"web still works after VNI change ({web_pair[0]} -> {web_pair[1]})", r.get("ok"))

        it = run.intent()
        it["segments"] = [s for s in it["segments"] if s["name"] != "storage"]
        it["attachments"] = [x for x in it["attachments"] if x["segment"] != "storage"]
        run.put_intent(it)
        if run.apply("remove network 'storage'"):
            leftovers = [n for n in srl_nodes if "mac-vrf-storage" in run.cli(n, "info flat")]
            run.check("no mac-vrf-storage left on any switch", not leftovers, ", ".join(leftovers))

        # ------------------------------------------ teardown and rebuild
        it = run.intent()
        it["fabric"]["overlay"] = False
        run.put_intent(it)
        run.apply("overlay off (removes every tenant network and the EVPN sessions)")
        it["fabric"]["underlay"] = False
        run.put_intent(it)
        if run.apply("underlay off (removes BGP, interfaces, policy)"):
            leftovers = [n for n in srl_nodes if "protocols bgp" in run.cli(n, "info flat")]
            run.check("no BGP left on any switch", not leftovers, ", ".join(leftovers))
        it["fabric"]["underlay"] = it["fabric"]["overlay"] = True
        run.put_intent(it)
        if run.apply("rebuild underlay + overlay from scratch"):
            run.wait_sessions("everything re-established", 300)
            if first_ok:
                r = run.ping_until(first_ok[0], first_ok[1], 120)
                run.check(f"ping after rebuild {first_ok[0]} -> {first_ok[1]}", r.get("ok"))
        return 0
    except Exception as e:
        run.check("test harness", False, repr(e))
        return 1
    finally:
        collect(run, out, srl_nodes, clab_cmd, topo)
        failed = [r for r in run.results if not r["ok"]]
        (out / "results.json").write_text(json.dumps(run.results, indent=1))
        for name in ("docker-stats.txt", "free.txt"):
            f = out / name
            if f.exists():
                print(f"----- {name} -----\n{f.read_text()}")
        print("\n=================== SUMMARY ===================")
        print(f"{len(run.results) - len(failed)} passed, {len(failed)} failed")
        for r in failed:
            print(f"  FAIL {r['name']}: {r['detail']}")
        if failed:
            run.print_log_tail(120)
        if not a.keep:
            try:
                run.job(run.c.post("/api/lab/destroy"), 300)
            except Exception:
                pass
        app.terminate()
        try:
            app.wait(10)
        except subprocess.TimeoutExpired:
            app.kill()
        if failed:
            sys.exit(1)


def _leaf(state: dict, host: str) -> str | None:
    return next((a["leaf"] for a in state["attachments"] if a["host"] == host), None)


if __name__ == "__main__":
    sys.exit(main() or 0)
