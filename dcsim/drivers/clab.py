# SPDX-License-Identifier: Apache-2.0
"""Real lab driver: containerlab for lifecycle, SR Linux JSON-RPC for config/state,
`docker exec` for Linux hosts and the ISP router."""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import shlex

import httpx

from ..topology import Topology
from .base import Driver, Log


def _strip(obj):
    """Drop YANG module prefixes from JSON keys ("srl_nokia-if:foo" -> "foo")."""
    if isinstance(obj, dict):
        return {k.split(":")[-1]: _strip(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_strip(v) for v in obj]
    return obj


def _leaf(value, name: str):
    if isinstance(value, dict):
        value = _strip(value)
        return value.get(name, next(iter(value.values()), None) if len(value) == 1 else None)
    return value


class ClabDriver(Driver):
    mode = "containerlab"

    def __init__(self, topo: Topology):
        super().__init__(topo)
        self.clab = shlex.split(os.environ.get("DCSIM_CLAB_CMD", "containerlab"))
        self.docker = shlex.split(os.environ.get("DCSIM_DOCKER_CMD", "docker"))
        self.user = os.environ.get("DCSIM_SRL_USER", "admin")
        self.password = os.environ.get("DCSIM_SRL_PASSWORD", "NokiaSrl1!")
        self.scheme = os.environ.get("DCSIM_SRL_SCHEME", "http")
        self.push_method = os.environ.get("DCSIM_PUSH_METHOD", "jsonrpc")  # jsonrpc | sr_cli
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=5.0), verify=False,
                                      auth=(self.user, self.password))
        self._nodes: dict[str, dict] = {}
        self._rpc_id = 0

    # ------------------------------------------------------------ process
    async def _run(self, args: list[str], stdin: str | None = None, timeout: float = 120) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(stdin.encode() if stdin else None), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return 124, f"timed out after {timeout}s: {' '.join(args)}"
        return proc.returncode, out.decode(errors="replace")

    async def _stream(self, args: list[str], log: Log, cwd: str | None = None) -> int:
        await log("info", "$ " + " ".join(args))
        proc = await asyncio.create_subprocess_exec(*args, cwd=cwd, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT)
        assert proc.stdout
        async for raw in proc.stdout:
            line = re.sub(r"\x1b\[[0-9;]*m", "", raw.decode(errors="replace").rstrip())
            if line:
                await log("info", line)
        return await proc.wait()

    def container(self, node: str) -> str:
        return self._nodes.get(node, {}).get("container") or f"{self.topo.container_prefix}{node}"

    async def _exec(self, node: str, cmd: str, timeout: float = 60) -> tuple[int, str]:
        return await self._run(self.docker + ["exec", self.container(node), "sh", "-c", cmd], timeout=timeout)

    # ---------------------------------------------------------- lifecycle
    async def lab_status(self) -> dict:
        rc, out = await self._run(self.docker + ["ps", "-a", "--filter", f"label=containerlab={self.topo.name}",
                                                 "--format", "{{json .}}"], timeout=20)
        if rc != 0:
            return {"state": "error", "error": out.strip(), "nodes": {}}
        nodes: dict[str, dict] = {}
        for line in out.splitlines():
            try:
                c = json.loads(line)
            except json.JSONDecodeError:
                continue
            labels = dict(kv.split("=", 1) for kv in c.get("Labels", "").split(",") if "=" in kv)
            name = labels.get("clab-node-name") or c["Names"].removeprefix(self.topo.container_prefix)
            nodes[name] = {"container": c["Names"], "state": c.get("State", "unknown"), "mgmt_ip": None}
        if nodes:
            rc, out = await self._run(self.docker + ["inspect"] + [n["container"] for n in nodes.values()], timeout=20)
            if rc == 0:
                for c in json.loads(out):
                    nm = c["Name"].lstrip("/")
                    ips = [n.get("IPAddress") for n in (c.get("NetworkSettings", {}).get("Networks") or {}).values()]
                    for v in nodes.values():
                        if v["container"] == nm:
                            v["mgmt_ip"] = next((i for i in ips if i), None)
        self._nodes = nodes
        expected = set(self.topo.nodes)
        running = {n for n, v in nodes.items() if v["state"] == "running"}
        state = "absent" if not nodes else ("running" if expected <= running else "partial")
        return {"state": state, "nodes": nodes}

    async def deploy(self, log: Log) -> bool:
        rc = await self._stream(self.clab + ["deploy", "-t", str(self.topo.path.resolve()), "--reconfigure"],
                                log, cwd=str(self.topo.path.parent))
        if rc != 0:
            await log("error", f"containerlab deploy exited with {rc}")
            return False
        await self.lab_status()
        await log("info", "Waiting for SR Linux management (JSON-RPC) on every node...")
        pending = [n.name for n in self.topo.nodes.values() if n.is_srl]
        for _ in range(60):
            results = await asyncio.gather(*(self._ready(n) for n in pending))
            pending = [n for n, ok in zip(pending, results) if not ok]
            if not pending:
                await log("info", "All SR Linux nodes answer JSON-RPC.")
                return True
            await asyncio.sleep(5)
        await log("warn", f"Still not answering JSON-RPC: {', '.join(pending)}")
        return True

    async def _ready(self, node: str) -> bool:
        try:
            await self._rpc(node, "cli", {"commands": ["show version"], "output-format": "text"})
            return True
        except Exception:
            return False

    async def destroy(self, log: Log) -> bool:
        rc = await self._stream(self.clab + ["destroy", "-t", str(self.topo.path.resolve()), "--cleanup"],
                                log, cwd=str(self.topo.path.parent))
        self._nodes = {}
        return rc == 0

    # ----------------------------------------------------------- JSON-RPC
    async def _rpc(self, node: str, method: str, params: dict):
        ip = self._nodes.get(node, {}).get("mgmt_ip")
        if not ip:
            await self.lab_status()
            ip = self._nodes.get(node, {}).get("mgmt_ip")
        if not ip:
            raise RuntimeError(f"{node}: no management IP (is the lab running?)")
        self._rpc_id += 1
        r = await self.http.post(f"{self.scheme}://{ip}/jsonrpc",
                                 json={"jsonrpc": "2.0", "id": self._rpc_id, "method": method, "params": params})
        r.raise_for_status()
        body = r.json()
        if "error" in body:
            err = body["error"]
            raise RuntimeError(err.get("message", str(err)) if isinstance(err, dict) else str(err))
        return body.get("result")

    # ------------------------------------------------------------- config
    async def push_srl(self, node: str, lines: list[str], objects: dict) -> tuple[bool, str]:
        tx = ["enter candidate private"] + lines + ["commit now"]
        errors = []
        if self.push_method == "jsonrpc":
            try:
                await self._rpc(node, "cli", {"commands": tx, "output-format": "text"})
                return True, "via JSON-RPC"
            except Exception as e:  # fall back to sr_cli inside the container
                errors.append(f"JSON-RPC: {e}")
        rc, out = await self._run(self.docker + ["exec", "-i", self.container(node), "sr_cli"],
                                  stdin="\n".join(tx) + "\n", timeout=180)
        if rc == 0 and not re.search(r"(?i)error|invalid|failed", out):
            return True, "via sr_cli" + (f" ({errors[0]})" if errors else "")
        errors.append(f"sr_cli: {out.strip()}")
        return False, "\n".join(errors)

    async def push_linux(self, node: str, script: str, plan: dict) -> tuple[bool, str]:
        rc, out = await self._exec(node, script)
        return rc == 0, out.strip() or ("ok" if rc == 0 else f"exit {rc}")

    @staticmethod
    def _text(res) -> str:
        if res is None:
            return ""
        if isinstance(res, list):
            return "\n".join(ClabDriver._text(r) for r in res if r)
        if isinstance(res, dict):
            return res.get("text") or json.dumps(_strip(res), indent=2)
        return str(res)

    async def cli(self, node: str, command: str) -> str:
        n = self.topo.nodes[node]
        if n.is_srl:
            try:
                return self._text(await self._rpc(node, "cli", {"commands": [command], "output-format": "text"}))
            except Exception as e:
                return f"error: {e}"
        rc, out = await self._exec(node, command)
        return out

    # ---------------------------------------------------------- telemetry
    async def counters(self, want: dict[str, list[str]]) -> dict[str, dict[str, dict]]:
        async def one(node: str, ifaces: list[str]):
            n = self.topo.nodes[node]
            res: dict[str, dict] = {}
            try:
                if n.is_srl:
                    cmds = []
                    for i in ifaces:
                        cmds.append({"path": f"/interface[name={i}]/statistics", "datastore": "state"})
                        cmds.append({"path": f"/interface[name={i}]/oper-state", "datastore": "state"})
                    out = await self._rpc(node, "get", {"commands": cmds})
                    for k, i in enumerate(ifaces):
                        st = _strip(out[2 * k] or {})
                        res[i] = {"in": int(st.get("in-octets", 0)), "out": int(st.get("out-octets", 0)),
                                  "oper": _leaf(out[2 * k + 1], "oper-state") or "unknown"}
                else:
                    rc, txt = await self._exec(node, "for i in /sys/class/net/eth*; do echo $(basename $i) "
                                                     "$(cat $i/statistics/rx_bytes) $(cat $i/statistics/tx_bytes) "
                                                     "$(cat $i/operstate); done", timeout=10)
                    for line in txt.splitlines():
                        p = line.split()
                        if len(p) == 4 and p[0] in ifaces:
                            res[p[0]] = {"in": int(p[1]), "out": int(p[2]), "oper": p[3]}
            except Exception:
                pass
            return node, res

        pairs = await asyncio.gather(*(one(n, i) for n, i in want.items() if n in self.topo.nodes))
        return dict(pairs)

    async def bgp(self, want: dict[str, list[tuple[str, str]]]) -> dict[str, dict[str, str]]:
        async def one(node: str, peers: list[tuple[str, str]]):
            res = {}
            for ni in sorted({p[0] for p in peers}):
                try:
                    out = await self._rpc(node, "get", {"commands": [
                        {"path": f"/network-instance[name={ni}]/protocols/bgp/neighbor", "datastore": "state"}]})
                    val = _strip(out[0] if out else {})
                    rows = val.get("neighbor", []) if isinstance(val, dict) else val
                    for r in rows or []:
                        res[r.get("peer-address")] = r.get("session-state", "unknown")
                except Exception:
                    continue
            return node, {ip: res.get(ip, "not-configured") for _, ip in peers}

        pairs = await asyncio.gather(*(one(n, p) for n, p in want.items()))
        return dict(pairs)

    # ------------------------------------------------------------ traffic
    async def ping(self, src: str, dst_ip: str, count: int = 5) -> dict:
        rc, out = await self._exec(src, f"ping -c {int(count)} -i 0.2 -W 1 {shlex.quote(dst_ip)}", timeout=count + 15)
        m = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received", out)
        rtt = re.search(r"= [\d.]+/([\d.]+)/", out)
        sent, recv = (int(m.group(1)), int(m.group(2))) if m else (count, 0)
        return {"ok": recv > 0, "sent": sent, "received": recv, "loss": round(100 * (sent - recv) / max(sent, 1)),
                "rtt_avg": float(rtt.group(1)) if rtt else None, "output": out.strip()}

    async def traceroute(self, src: str, dst_ip: str) -> dict:
        rc, out = await self._exec(src, f"traceroute -n -w 1 -q 1 -m 10 {shlex.quote(dst_ip)}", timeout=40)
        hops = []
        for line in out.splitlines():
            m = re.match(r"\s*(\d+)\s+(\S+)", line)
            if m and m.group(2) != "traceroute":
                hops.append({"hop": int(m.group(1)), "ip": m.group(2)})
        return {"ok": bool(hops) and hops[-1]["ip"] == dst_ip, "hops": hops, "output": out.strip()}

    async def iperf(self, src: str, dst_host: str, dst_ip: str, duration: int, streams: int,
                    udp: bool, bandwidth: str, log: Log) -> dict:
        port = random.randint(5300, 5999)
        await self._run(self.docker + ["exec", "-d", self.container(dst_host), "iperf3", "-s", "-1", "-p", str(port)])
        await asyncio.sleep(0.7)
        args = f"iperf3 -c {shlex.quote(dst_ip)} -p {port} -t {int(duration)} -P {int(streams)} -J"
        if udp:
            args += f" -u -b {shlex.quote(bandwidth or '1G')}"
        await log("info", f"{src}$ {args}")
        rc, out = await self._exec(src, args, timeout=duration + 30)
        try:
            data = json.loads(out[out.index("{"):])
        except (ValueError, json.JSONDecodeError):
            return {"ok": False, "error": out.strip()[-400:]}
        if "error" in data:
            return {"ok": False, "error": data["error"]}
        end = data.get("end", {})
        if udp:
            s = end.get("sum", {})
            return {"ok": True, "bps": s.get("bits_per_second", 0), "lost_percent": s.get("lost_percent"),
                    "jitter_ms": s.get("jitter_ms"), "intervals": [i["sum"]["bits_per_second"] for i in data.get("intervals", [])]}
        s = end.get("sum_received", {})
        if not s.get("bits_per_second"):
            return {"ok": False, "error": "connected but no data arrived: large packets are being dropped "
                                          "(check the underlay MTU)"}
        return {"ok": True, "bps": s.get("bits_per_second", 0),
                "retransmits": end.get("sum_sent", {}).get("retransmits"),
                "intervals": [i["sum"]["bits_per_second"] for i in data.get("intervals", [])]}
