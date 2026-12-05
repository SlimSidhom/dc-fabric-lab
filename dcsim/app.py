# SPDX-License-Identifier: Apache-2.0
"""HTTP/WebSocket API and the background workers (apply jobs, telemetry)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError

from .drivers.base import Driver
from .drivers.clab import ClabDriver
from .drivers.mock import MockDriver
from .intent import Intent, example_intent, validate_intent
from .paths import expected_route
from .planner import Planner, diff_objects, full_config
from .topology import Topology, load_topology

STATIC = Path(__file__).parent / "static"


class Hub:
    def __init__(self):
        self.clients: set[WebSocket] = set()
        self.history: deque[dict] = deque(maxlen=3000)

    async def send(self, msg: dict):
        if msg.get("type") == "log":
            self.history.append(msg)
        dead = []
        for ws in list(self.clients):
            try:
                await ws.send_text(json.dumps(msg))
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)


class Sim:
    """All mutable server state."""

    def __init__(self, mode: str, topology: Path, state_dir: Path):
        self.mode = mode
        self.topo_dir = topology.parent
        self.state_root = state_dir
        self.hub = Hub()
        self.jobs: dict[str, dict] = {}
        self.lock = asyncio.Lock()
        self.lab: dict = {"state": "absent", "nodes": {}}
        self.telemetry: dict = {"links": {}, "sessions": {}, "nodes": {}, "ts": 0}
        self._prev: dict = {}
        self._tick = 0
        self.topo: Topology = load_topology(topology)
        self.driver: Driver = MockDriver(self.topo) if mode == "sim" else ClabDriver(self.topo)
        self._load_state()

    # ----------------------------------------------------------- persistence
    @property
    def state_dir(self) -> Path:
        d = self.state_root / self.topo.name
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _load_state(self):
        p = self.state_dir / "intent.json"
        if p.exists():
            try:
                self.intent = Intent.model_validate_json(p.read_text())
            except ValidationError:
                self.intent = example_intent(self.topo)
        else:
            self.intent = example_intent(self.topo)
        a = self.state_dir / "applied.json"
        self.applied: dict[str, dict] = json.loads(a.read_text()) if (a.exists() and self.mode != "sim") else {}

    def save_intent(self):
        (self.state_dir / "intent.json").write_text(self.intent.model_dump_json(indent=2))

    def save_applied(self):
        (self.state_dir / "applied.json").write_text(json.dumps(self.applied, indent=1))

    # ------------------------------------------------------------------ logs
    async def log(self, level: str, msg: str, src: str = "app"):
        await self.hub.send({"type": "log", "ts": time.time(), "level": level, "src": src, "msg": msg})

    def logger(self, src: str):
        async def _log(level: str, msg: str):
            await self.log(level, msg, src)
        return _log

    async def refresh_lab(self):
        self.lab = await self.driver.lab_status()
        return self.lab

    # ------------------------------------------------------------------ jobs
    def start_job(self, kind: str, title: str, fn) -> dict:
        job = {"id": uuid.uuid4().hex[:8], "kind": kind, "title": title, "status": "running",
               "started": time.time(), "result": None}
        self.jobs[job["id"]] = job

        async def runner():
            await self.hub.send({"type": "job", "job": job})
            try:
                job["result"] = await fn()
                job["status"] = "done" if (job["result"] or {}).get("ok", True) else "failed"
            except Exception as e:  # surface any failure to the GUI
                job["status"], job["result"] = "failed", {"ok": False, "error": str(e)}
                await self.log("error", f"{title}: {e}")
            job["ended"] = time.time()
            await self.hub.send({"type": "job", "job": job})
            await self.hub.send({"type": "state"})

        asyncio.create_task(runner())
        return job

    # ---------------------------------------------------------------- plan
    def planner(self) -> Planner:
        return Planner(self.topo, self.intent)

    def plan(self, full: bool = False) -> dict:
        p = self.planner()
        desired = p.desired()
        nodes = {}
        for name, d in desired.items():
            if d["type"] == "srl":
                tx = diff_objects(self.applied.get(name, {}), d["objects"], full)
                nodes[name] = {"type": "srl", "deletes": tx["deletes"], "resets": tx["resets"], "sets": tx["sets"],
                               "added": tx["added"], "changed": tx["changed"], "removed": tx["removed"],
                               "pending": not tx["empty"]}
            else:
                digest = hashlib.sha1(d["script"].encode()).hexdigest()[:12]
                pending = full or self.applied.get(name, {}).get("digest") != digest
                nodes[name] = {"type": "linux", "script": d["script"], "plan": d["plan"], "digest": digest,
                               "pending": pending}
        return {"nodes": nodes, "warnings": p.warnings, "pending": [n for n, v in nodes.items() if v["pending"]]}

    async def apply(self, full: bool = False, only: set[str] | None = None) -> dict:
        async with self.lock:
            if self.lab.get("state") != "running":
                await self.refresh_lab()
            if self.lab.get("state") != "running":
                await self.log("warn", "Deploy the lab before applying configuration.")
                return {"ok": False, "error": "lab is not running"}
            p = self.planner()
            desired = p.desired()
            sem = asyncio.Semaphore(int(os.environ.get("DCSIM_PARALLEL", "6")))
            results: dict[str, dict] = {}

            async def do_srl(name: str, objs: dict):
                tx = diff_objects(self.applied.get(name, {}), objs, full)
                if tx["empty"]:
                    return
                lines = tx["deletes"] + tx["resets"] + tx["sets"]
                async with sem:
                    ok, out = await self.driver.push_srl(name, lines, {k: o.record() for k, o in objs.items()})
                summary = f"+{len(tx['added'])} ~{len(tx['changed'])} -{len(tx['removed'])} objects, {len(lines)} lines"
                if ok:
                    self.applied[name] = {k: o.record() for k, o in objs.items()}
                    await self.log("info", f"committed {out} ({summary})", name)
                else:
                    await self.log("error", f"commit failed ({summary}):\n{out}", name)
                results[name] = {"ok": ok, "lines": len(lines)}

            async def do_linux(name: str, d: dict):
                digest = hashlib.sha1(d["script"].encode()).hexdigest()[:12]
                if not full and self.applied.get(name, {}).get("digest") == digest:
                    return
                async with sem:
                    ok, out = await self.driver.push_linux(name, d["script"], d["plan"])
                n = len(d["plan"].get("subifs", [])) or sum(len(i["subifs"]) for i in d["plan"].get("ifaces", []))
                if ok:
                    self.applied[name] = {"digest": digest, "subifs": n}
                    await self.log("info", f"interfaces configured ({n} VLAN sub-interface{'s' if n != 1 else ''})", name)
                else:
                    await self.log("error", f"configuration failed: {out}", name)
                results[name] = {"ok": ok}

            await self.log("info", "Applying " + ("full configuration" if full else "changes") + "...")
            tasks = []
            for name, d in desired.items():
                if only and name not in only:
                    continue
                tasks.append(do_srl(name, d["objects"]) if d["type"] == "srl" else do_linux(name, d))
            await asyncio.gather(*tasks)
            self.save_applied()
            failed = [n for n, r in results.items() if not r["ok"]]
            if not results:
                await self.log("info", "Nothing to change: the lab already matches the design.")
            elif failed:
                await self.log("error", f"Apply finished with errors on: {', '.join(sorted(failed))}")
            else:
                await self.log("info", f"Apply finished: {len(results)} node(s) updated.")
            return {"ok": not failed, "nodes": results}

    # ------------------------------------------------------------ telemetry
    def bgp_wants(self) -> dict[str, list[tuple[str, str]]]:
        want: dict[str, list[tuple[str, str]]] = {}
        for node, objs in self.applied.items():
            if node not in self.topo.nodes or not self.topo.nodes[node].is_srl:
                continue
            for rec in objs.values():
                m = rec.get("meta", {})
                if m.get("kind") in ("bgp-nbr", "pece"):
                    want.setdefault(node, []).append((m.get("ni", "default"), m["peer_ip"]))
        return want

    async def poll(self):
        if self.lab.get("state") != "running":
            self.telemetry = {"links": {}, "sessions": {}, "nodes": {}, "ts": time.time()}
            return
        want: dict[str, list[str]] = {}
        for l in self.topo.links:
            want.setdefault(l.a, []).append(l.a_if)
            want.setdefault(l.b, []).append(l.b_if)
        now = time.time()
        ctr = await self.driver.counters(want)
        links = {}
        for l in self.topo.links:
            side, ifn, flip = (l.a, l.a_if, False) if ctr.get(l.a, {}).get(l.a_if) else (l.b, l.b_if, True)
            cur = ctr.get(side, {}).get(ifn)
            prev = self._prev.get((side, ifn))
            ab = ba = 0.0
            if cur and prev and now > prev[0]:
                dt = now - prev[0]
                out_bps = max(0, cur["out"] - prev[1]["out"]) * 8 / dt
                in_bps = max(0, cur["in"] - prev[1]["in"]) * 8 / dt
                ab, ba = (in_bps, out_bps) if flip else (out_bps, in_bps)
            if cur:
                self._prev[(side, ifn)] = (now, cur)
            links[l.id] = {"ab": ab, "ba": ba, "oper": (cur or {}).get("oper", "unknown"),
                           "admin": "disable" if l.id in self.intent.fabric.disabled_links else "enable"}
        self._tick += 1
        sessions = self.telemetry.get("sessions", {})
        if self._tick % 2 == 1 or not sessions:
            sessions = await self.driver.bgp(self.bgp_wants())
        # per-link underlay session state
        for l in self.topo.fabric_links:
            for rec in self.applied.get(l.a, {}).values():
                m = rec.get("meta", {})
                if m.get("kind") == "bgp-nbr" and m.get("link") == l.id:
                    links[l.id]["bgp"] = sessions.get(l.a, {}).get(m["peer_ip"], "unknown")
        nodes = {}
        for n in self.topo.nodes.values():
            if n.is_srl:
                st = list(sessions.get(n.name, {}).values())
                if not self.applied.get(n.name):
                    nodes[n.name] = "idle"
                elif st and all(s == "established" for s in st):
                    nodes[n.name] = "ok"
                elif st:
                    nodes[n.name] = "warn"
                else:
                    nodes[n.name] = "configured"
            elif n.role == "external":
                nodes[n.name] = "ok"
            else:
                nodes[n.name] = "ok" if self.applied.get(n.name, {}).get("subifs") else "idle"
        wants = self.bgp_wants()
        self.telemetry = {"links": links, "sessions": sessions, "nodes": nodes, "ts": now,
                          "expected_sessions": sum(len(v) for v in wants.values())}

    async def telemetry_loop(self):
        interval = float(os.environ.get("DCSIM_POLL_SECONDS", "2"))
        status_every = 5
        i = 0
        while True:
            try:
                if i % status_every == 0 and not self.lock.locked():
                    before = self.lab.get("state")
                    await self.refresh_lab()
                    if before != self.lab.get("state"):
                        await self.hub.send({"type": "state"})
                await self.poll()
                await self.hub.send({"type": "telemetry", **self.telemetry})
            except Exception as e:  # keep polling through transient errors
                await self.log("warn", f"telemetry: {e}", "telemetry")
            i += 1
            await asyncio.sleep(interval)

    # -------------------------------------------------------------- views
    def topology_view(self) -> dict:
        p = self.planner()
        d = self.topo.to_dict()
        for n in d["nodes"]:
            name = n["name"]
            n["loopback"] = p.addr.loopback.get(name)
            n["asn"] = p.addr.asn.get(name)
            n["interfaces"] = []
            for l in self.topo.links_of(name):
                ifn = l.local_if(name)
                pp = p.addr.p2p.get((name, ifn))
                n["interfaces"].append({"if": ifn, "peer": l.other(name)[0], "peer_if": l.other(name)[1],
                                        "ip": pp["ip"] + "/31" if pp else None, "link": l.id, "kind": l.kind})
            n["container"] = self.lab.get("nodes", {}).get(name, {}).get("container")
            n["mgmt_ip"] = self.lab.get("nodes", {}).get(name, {}).get("mgmt_ip")
            n["state"] = self.lab.get("nodes", {}).get(name, {}).get("state", "absent")
            n["rr"] = name in d["route_reflectors"] and self.intent.fabric.overlay
        return d


# ===================================================================== API
class Selection(BaseModel):
    file: str


class LinkAdmin(BaseModel):
    link: str
    enabled: bool


class TrafficReq(BaseModel):
    src: str
    dst: str            # endpoint id from /api/endpoints or a raw IP
    count: int = 5
    duration: int = 10
    streams: int = 4
    udp: bool = False
    bandwidth: str = "1G"


def create_app(mode: str = "sim", topology: str | Path = "topologies/dc-5stage.clab.yml",
               state_dir: str | Path = "state") -> FastAPI:
    sim = Sim(mode, Path(topology), Path(state_dir))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await sim.refresh_lab()
        if sim.mode != "sim" and sim.lab["state"] == "absent" and sim.applied:
            sim.applied = {}
            sim.save_applied()
        task = asyncio.create_task(sim.telemetry_loop())
        await sim.log("info", f"DC fabric simulator started in {'simulation' if mode == 'sim' else 'containerlab'} "
                              f"mode with topology {sim.topo.path.name}")
        yield
        task.cancel()

    app = FastAPI(title="DC Fabric Simulator", lifespan=lifespan)
    app.state.sim = sim

    def resolve_dst(dst: str) -> tuple[str, str]:
        """endpoint id or IP -> (host, ip)."""
        for e in sim.planner().endpoints():
            if dst in (e["id"], e["ip"]):
                return e["host"], e["ip"]
        return "", dst

    # ---------------------------------------------------------------- state
    @app.get("/api/state")
    async def state():
        p = sim.planner()
        return {
            "mode": sim.driver.mode,
            "topology": sim.topology_view(),
            "topologies": sorted(f.name for f in sim.topo_dir.glob("*.clab.yml")),
            "lab": sim.lab,
            "intent": sim.intent.model_dump(),
            "issues": validate_intent(sim.intent, sim.topo),
            "warnings": p.warnings,
            "endpoints": p.endpoints(),
            "attachments": p.attachments,
            "pending": sim.plan()["pending"],
            "jobs": sorted(sim.jobs.values(), key=lambda j: -j["started"])[:10],
            "log": list(sim.hub.history)[-150:],
        }

    @app.post("/api/topology")
    async def select_topology(sel: Selection):
        path = sim.topo_dir / Path(sel.file).name
        if not path.exists():
            raise HTTPException(404, f"{sel.file} not found in {sim.topo_dir}")
        if sim.lab.get("state") not in ("absent", "error", None):
            raise HTTPException(409, "Destroy the running lab before switching topology.")
        sim.topo = load_topology(path)
        sim.driver.set_topology(sim.topo)
        sim._load_state()
        sim._prev = {}
        await sim.refresh_lab()
        await sim.log("info", f"Topology switched to {path.name}")
        await sim.hub.send({"type": "state"})
        return {"ok": True}

    # ------------------------------------------------------------------ lab
    @app.post("/api/lab/deploy")
    async def deploy():
        async def run():
            async with sim.lock:
                ok = await sim.driver.deploy(sim.logger("containerlab"))
                sim.applied = {}
                sim.save_applied()
                sim._prev = {}
                await sim.refresh_lab()
                return {"ok": ok}
        return sim.start_job("deploy", "Deploy lab", run)

    @app.post("/api/lab/destroy")
    async def destroy():
        async def run():
            async with sim.lock:
                ok = await sim.driver.destroy(sim.logger("containerlab"))
                sim.applied = {}
                sim.save_applied()
                await sim.refresh_lab()
                return {"ok": ok}
        return sim.start_job("destroy", "Destroy lab", run)

    # --------------------------------------------------------------- intent
    @app.get("/api/intent")
    async def get_intent():
        return sim.intent.model_dump()

    @app.put("/api/intent")
    async def put_intent(body: dict):
        try:
            new = Intent.model_validate(body)
        except ValidationError as e:
            raise HTTPException(422, [f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors()])
        issues = validate_intent(new, sim.topo)
        if issues:
            raise HTTPException(400, issues)
        sim.intent = new
        sim.save_intent()
        await sim.hub.send({"type": "state"})
        return {"ok": True, "pending": sim.plan()["pending"]}

    @app.post("/api/intent/example")
    async def load_example():
        fabric = sim.intent.fabric
        sim.intent = example_intent(sim.topo)
        sim.intent.fabric = fabric
        sim.save_intent()
        await sim.hub.send({"type": "state"})
        return {"ok": True}

    # ----------------------------------------------------------------- plan
    @app.get("/api/plan")
    async def plan(full: bool = False):
        return sim.plan(full)

    @app.post("/api/apply")
    async def apply(full: bool = False):
        return sim.start_job("apply", "Apply configuration", lambda: sim.apply(full))

    @app.get("/api/nodes/{name}/config")
    async def node_config(name: str):
        if name not in sim.topo.nodes:
            raise HTTPException(404)
        p = sim.planner()
        desired = p.desired().get(name)
        if not desired:
            return {"type": "none"}
        if desired["type"] == "srl":
            tx = diff_objects(sim.applied.get(name, {}), desired["objects"])
            running = [ln for r in sorted(sim.applied.get(name, {}).values(), key=lambda r: (r["order"], r["key"]))
                       for ln in r["sets"]]
            return {"type": "srl", "desired": full_config(desired["objects"]),
                    "pending": ["enter candidate private"] + tx["deletes"] + tx["resets"] + tx["sets"] + ["commit now"]
                    if not tx["empty"] else [], "running": list(dict.fromkeys(running))}
        return {"type": "linux", "script": desired["script"], "plan": desired["plan"]}

    @app.get("/api/nodes/{name}/cli")
    async def node_cli(name: str, cmd: str):
        if name not in sim.topo.nodes:
            raise HTTPException(404)
        await sim.log("info", f"{name}# {cmd}", "cli")
        return {"output": await sim.driver.cli(name, cmd)}

    @app.post("/api/links/admin")
    async def link_admin(body: LinkAdmin):
        link_id = body.link
        l = sim.topo.link(link_id)
        if not l:
            raise HTTPException(404)
        dis = set(sim.intent.fabric.disabled_links)
        dis.discard(link_id) if body.enabled else dis.add(link_id)
        sim.intent.fabric.disabled_links = sorted(dis)
        sim.save_intent()
        await sim.log("info", f"Link {l.a}:{l.a_if} <-> {l.b}:{l.b_if} {'enabled' if body.enabled else 'shut down'}")
        if sim.lab.get("state") == "running":
            return sim.start_job("apply", "Change link state", lambda: sim.apply(only={l.a, l.b}))
        await sim.hub.send({"type": "state"})
        return {"ok": True}

    # -------------------------------------------------------------- traffic
    def link_is_up(l):
        if l.id in sim.intent.fabric.disabled_links:
            return False
        if isinstance(sim.driver, MockDriver):
            return sim.driver.underlay_up(l) if l.kind == "fabric" else sim.driver.link_up(l)
        st = sim.telemetry.get("links", {}).get(l.id, {})
        return st.get("bgp", "established") == "established" if l.kind == "fabric" else True

    @app.get("/api/path")
    async def path(src: str, dst: str):
        _, ip = resolve_dst(dst)
        r = expected_route(sim.planner(), src, ip, link_is_up)
        if not r.get("ok"):
            return {"ok": False, "reason": r.get("reason", "no path")}
        ids = {l.id for l in r["head"] + r["tail"]}
        for p in r["fabric"]:
            ids |= {l.id for l in p}
        return {"ok": True, "links": sorted(ids), "ecmp": len(r["fabric"])}

    @app.post("/api/traffic/ping")
    async def ping(req: TrafficReq):
        _, ip = resolve_dst(req.dst)
        await sim.log("info", f"{req.src}$ ping -c {req.count} {ip}", "traffic")
        res = await sim.driver.ping(req.src, ip, max(1, min(req.count, 50)))
        res.pop("path", None)
        await sim.log("info" if res["ok"] else "warn",
                      f"ping {req.src} -> {ip}: {res['received']}/{res['sent']} replies"
                      + (f", avg {res['rtt_avg']} ms" if res.get("rtt_avg") else ""), "traffic")
        return res

    @app.post("/api/traffic/traceroute")
    async def traceroute(req: TrafficReq):
        _, ip = resolve_dst(req.dst)
        await sim.log("info", f"{req.src}$ traceroute {ip}", "traffic")
        res = await sim.driver.traceroute(req.src, ip)
        res.pop("path", None)
        return res

    @app.post("/api/traffic/iperf")
    async def iperf(req: TrafficReq):
        host, ip = resolve_dst(req.dst)
        if not host:
            raise HTTPException(400, "iperf needs a destination host from the endpoint list")
        duration, streams = max(2, min(req.duration, 120)), max(1, min(req.streams, 16))

        async def run():
            res = await sim.driver.iperf(req.src, host, ip, duration, streams, req.udp, req.bandwidth,
                                         sim.logger("traffic"))
            if res.get("ok"):
                rate = f"{res['bps'] / 1e9:.2f} Gbit/s" if res["bps"] >= 1e9 else f"{res['bps'] / 1e6:.1f} Mbit/s"
                await sim.log("info", f"iperf3 {req.src} -> {ip}: {rate} average", "traffic")
            else:
                await sim.log("warn", f"iperf3 {req.src} -> {ip} failed: {res.get('error')}", "traffic")
            return res
        return sim.start_job("iperf", f"iperf3 {req.src} → {ip}", run)

    @app.get("/api/log")
    async def full_log():
        return list(sim.hub.history)

    @app.get("/api/telemetry")
    async def telemetry():
        return sim.telemetry

    @app.get("/api/jobs/{job_id}")
    async def job(job_id: str):
        if job_id not in sim.jobs:
            raise HTTPException(404)
        return sim.jobs[job_id]

    # ------------------------------------------------------------ websocket
    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        await socket.accept()
        sim.hub.clients.add(socket)
        try:
            await socket.send_text(json.dumps({"type": "telemetry", **sim.telemetry}))
            while True:
                await socket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            sim.hub.clients.discard(socket)

    # --------------------------------------------------------------- static
    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
