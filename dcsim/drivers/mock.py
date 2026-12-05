# SPDX-License-Identifier: Apache-2.0
"""Simulation driver: no containers needed.

It keeps the configuration objects the app pushes and derives from them what a
real fabric would do - BGP sessions come up only when both ends agree, EVPN
reachability needs an overlay path through a route reflector, hosts need routes
back, ECMP spreads iperf streams over equal-cost paths - so the GUI behaves
like it does against a real containerlab lab, including the failure modes.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import os
import random
import time
from collections import defaultdict

from ..paths import ecmp_paths
from ..planner import EXTERNAL_PREFIXES
from ..topology import Link, Topology
from .base import Driver, Log

EXT_IP = "203.0.113.10"
# SR Linux container images without a license limit the datapath to 1000 packets/s
# (containerlab docs). Model that by default so simulated iperf3 matches the real lab;
# DCSIM_SRL_LICENSED=1 simulates licensed nodes instead.
UNLICENSED_PPS = 1000


def _mac(name: str) -> str:
    h = hashlib.md5(name.encode()).hexdigest()
    return "1A:" + ":".join(h[i:i + 2] for i in range(0, 10, 2)).upper()


def _in(ip: str, net: str) -> bool:
    try:
        return ipaddress.ip_address(ip) in ipaddress.ip_network(net, strict=False)
    except ValueError:
        return False


class MockDriver(Driver):
    mode = "simulation"

    def __init__(self, topo: Topology):
        super().__init__(topo)
        self.state = "absent"
        self.objs: dict[str, dict[str, dict]] = {}
        self.linux: dict[str, dict] = {}
        self.ctr: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0])
        self.flows: list[dict] = []
        self.last_tick = time.monotonic()

    def set_topology(self, topo: Topology):
        super().set_topology(topo)
        self.state, self.objs, self.linux, self.flows = "absent", {}, {}, []
        self.ctr.clear()

    # ---------------------------------------------------------- lifecycle
    def _ip(self, i: int) -> str:
        return f"172.30.30.{10 + i}"

    async def lab_status(self) -> dict:
        nodes = {}
        if self.state != "absent":
            for i, n in enumerate(sorted(self.topo.nodes)):
                nodes[n] = {"container": f"{self.topo.container_prefix}{n}", "state": "running",
                            "mgmt_ip": self._ip(i)}
        return {"state": self.state if self.state != "deploying" else "absent", "nodes": nodes}

    async def deploy(self, log: Log) -> bool:
        await log("info", f"$ containerlab deploy -t {self.topo.path.name} --reconfigure   (simulated)")
        await log("info", f"Creating lab directory clab-{self.topo.name}")
        await log("info", f"Creating docker network name={self.topo.name}-mgmt")
        for n in sorted(self.topo.nodes.values(), key=lambda n: n.name):
            await asyncio.sleep(0.12)
            await log("info", f"Creating container name={n.name} kind={n.kind} image={n.image}")
        await asyncio.sleep(0.3)
        for l in self.topo.links:
            await log("info", f"Created link: {l.a}:{l.a_if} <--> {l.b}:{l.b_if}")
        for n in self.topo.nodes.values():
            if n.is_srl:
                await asyncio.sleep(0.08)
                await log("info", f"Running postdeploy actions for Nokia SR Linux '{n.name}' node")
        self.state = "running"
        self.objs, self.linux = {}, {}
        self.ctr.clear()
        await log("info", f"Lab {self.topo.name} is up: {len(self.topo.nodes)} nodes, {len(self.topo.links)} links.")
        return True

    async def destroy(self, log: Log) -> bool:
        await log("info", f"$ containerlab destroy -t {self.topo.path.name} --cleanup   (simulated)")
        for n in sorted(self.topo.nodes):
            await asyncio.sleep(0.05)
            await log("info", f"Removed container: {self.topo.container_prefix}{n}")
        self.state, self.objs, self.linux, self.flows = "absent", {}, {}, []
        self.ctr.clear()
        return True

    # ------------------------------------------------------------- config
    async def push_srl(self, node: str, lines: list[str], objects: dict) -> tuple[bool, str]:
        if self.state != "running":
            return False, "lab is not running"
        bad = [ln for ln in lines if not ln.startswith(("set / ", "delete / "))]
        if bad:
            return False, f"Parsing error: unexpected command '{bad[0]}'"
        await asyncio.sleep(0.15 + 0.01 * len(lines) ** 0.5 + random.random() * 0.2)
        self.objs[node] = objects
        return True, "via simulator"

    async def push_linux(self, node: str, script: str, plan: dict) -> tuple[bool, str]:
        if self.state != "running":
            return False, "lab is not running"
        await asyncio.sleep(0.1)
        self.linux[node] = plan
        return True, "ok"

    # ---------------------------------------------------- state reasoning
    def _meta(self, node: str, kind: str) -> list[dict]:
        return [r["meta"] for r in self.objs.get(node, {}).values() if r.get("meta", {}).get("kind") == kind]

    def _admin(self, node: str, ifn: str) -> str:
        rec = self.objs.get(node, {}).get(f"port:{ifn}")
        return rec["meta"].get("admin", "enable") if rec else "enable"

    def link_up(self, l: Link) -> bool:
        if self.state != "running":
            return False
        for n, i in ((l.a, l.a_if), (l.b, l.b_if)):
            if self.topo.nodes[n].is_srl and self._admin(n, i) == "disable":
                return False
        return True

    def _nbr(self, a: str, b: str, group: str, link: str | None = None) -> bool:
        return any(m["peer_node"] == b and m["group"] == group and (link is None or m.get("link") == link)
                   for m in self._meta(a, "bgp-nbr"))

    def underlay_up(self, l: Link) -> bool:
        return (l.kind == "fabric" and self.link_up(l) and self._nbr(l.a, l.b, "underlay", l.id)
                and self._nbr(l.b, l.a, "underlay", l.id))

    def reach(self, src: str) -> set[str]:
        seen, todo = {src}, [src]
        while todo:
            u = todo.pop()
            for l in self.topo.links_of(u, "fabric"):
                v = l.other(u)[0]
                if v not in seen and self.underlay_up(l):
                    seen.add(v)
                    todo.append(v)
        return seen

    def overlay_up(self, a: str, b: str) -> bool:
        return self._nbr(a, b, "overlay") and self._nbr(b, a, "overlay") and b in self.reach(a)

    def rrs(self) -> list[str]:
        return [n for n in self.objs if any(m.get("rr") for m in self._meta(n, "group"))]

    def evpn_ok(self, a: str, b: str) -> bool:
        if a == b:
            return True
        if b not in self.reach(a):
            return False
        return any(self.overlay_up(a, r) and self.overlay_up(b, r) for r in self.rrs())

    def pece_up(self, gw: str, meta: dict) -> bool:
        l = self.topo.link(meta.get("link", ""))
        if not l or not self.link_up(l):
            return False
        isp = self.linux.get(meta["peer_node"], {})
        return any(s["ip"] == meta["peer_ip"] for f in isp.get("ifaces", []) for s in f["subifs"])

    # host helpers ----------------------------------------------------
    def _subifs(self, h: str) -> list[dict]:
        return self.linux.get(h, {}).get("subifs", [])

    def _egress(self, h: str, ip: str):
        for s in self._subifs(h):
            if _in(ip, f"{s['ip']}/{s['prefixlen']}"):
                return s, None
        plan = self.linux.get(h, {})
        for r in plan.get("routes", []):
            if _in(ip, r["prefix"]):
                vlan = int(r["dev"].rsplit(".", 1)[1])
                s = next((x for x in self._subifs(h) if x["vlan"] == vlan), None)
                if s:
                    return s, r["via"]
        return None, None

    def _leaf_seg(self, h: str, vlan: int):
        port = self.topo.host_port(h)
        if not port:
            return None, None, None
        leaf, leaf_if, _ = port
        att = next((m for m in self._meta(leaf, "att") if m["if"] == f"{leaf_if}.{vlan}"), None)
        seg = att["segment"] if att else None
        if seg and not any(m["segment"] == seg for m in self._meta(leaf, "macvrf")):
            seg = None
        return leaf, seg, next(iter(self.topo.links_of(h, "access")), None)

    def _irb(self, leaf: str, seg: str):
        return next((m for m in self._meta(leaf, "irb") if m["segment"] == seg), None)

    def _owner(self, ip: str):
        for h, plan in self.linux.items():
            for s in plan.get("subifs", []):
                if s["ip"] == ip:
                    return h, s
        return None, None

    def resolve(self, src: str, dst_ip: str) -> dict:
        """Forwarding decision for src -> dst_ip, with a reason when it fails."""
        fail = lambda why: {"ok": False, "hint": why}
        if self.state != "running":
            return fail("The lab is not deployed.")
        if src == "ext1" or self.topo.nodes.get(src) and self.topo.nodes[src].role == "external":
            return fail("Start traffic from a DC host; ext1 only answers.")
        sub, via = self._egress(src, dst_ip)
        if not sub:
            return fail(f"{src} has no address in that subnet and no route to it (apply a network to {src}).")
        leaf, seg, acc = self._leaf_seg(src, sub["vlan"])
        if not acc or not self.link_up(acc):
            return fail(f"The link between {src} and its leaf is down.")
        if not seg:
            return fail(f"{leaf} has no mac-vrf for VLAN {sub['vlan']} on {src}'s port.")
        src_net = f"{sub['ip']}/{sub['prefixlen']}"

        if via is None:  # same subnet
            irb = self._irb(leaf, seg)
            if irb and irb["gw"] == dst_ip:
                return {"ok": True, "kind": "gateway", "src_leaf": leaf, "dst_node": leaf, "hops": [dst_ip]}
            h2, s2 = self._owner(dst_ip)
            if not h2:
                return fail(f"Nothing answers ARP for {dst_ip} in {seg}.")
            leaf2, seg2, acc2 = self._leaf_seg(h2, s2["vlan"])
            if seg2 != seg:
                return fail(f"{h2} is not in network {seg} on {leaf2}.")
            if not acc2 or not self.link_up(acc2):
                return fail(f"The link between {h2} and {leaf2} is down.")
            if not self.evpn_ok(leaf, leaf2):
                return fail(f"No EVPN path between {leaf} and {leaf2}: check the underlay and the overlay sessions to the route reflectors.")
            return {"ok": True, "kind": "bridged", "src_leaf": leaf, "dst_node": leaf2, "dst_host": h2, "hops": [dst_ip]}

        irb = self._irb(leaf, seg)
        if not irb or irb["gw"] != via:
            return fail(f"{leaf} has no gateway {via} in {seg}: give the network a VRF so the leaves route it.")
        vrf = irb["vrf"]
        if not any(m["vrf"] == vrf for m in self._meta(leaf, "ipvrf")):
            return fail(f"{leaf} has no ip-vrf {vrf}.")
        if any(_in(dst_ip, p) for p in EXTERNAL_PREFIXES):
            gws = [(g, m) for g in self.objs for m in self._meta(g, "pece") if m["vrf"] == vrf]
            if not gws:
                return fail(f"VRF {vrf} is not connected to the WAN: mark it external.")
            up = [(g, m) for g, m in gws if self.pece_up(g, m)]
            if not up:
                return fail("The gateways' BGP sessions to the ISP are down.")
            ok = [(g, m) for g, m in up if self.evpn_ok(leaf, g)]
            if not ok:
                return fail(f"{leaf} has no EVPN path to a DC gateway.")
            g, m = ok[0]
            isp_gw = m["peer_ip"]
            gw_ip = str(ipaddress.ip_address(isp_gw) - 1)
            return {"ok": True, "kind": "external", "src_leaf": leaf, "dst_node": g,
                    "gateways": [x[0] for x in ok], "hops": [via, gw_ip, isp_gw, dst_ip]}
        h2, s2 = self._owner(dst_ip)
        if not h2:
            return fail(f"No host owns {dst_ip}.")
        leaf2, seg2, acc2 = self._leaf_seg(h2, s2["vlan"])
        irb2 = self._irb(leaf2, seg2) if seg2 else None
        if not irb2 or irb2["vrf"] != vrf:
            return fail(f"{h2}'s network is not routed in VRF {vrf} on {leaf2}.")
        if not acc2 or not self.link_up(acc2):
            return fail(f"The link between {h2} and {leaf2} is down.")
        if not self.evpn_ok(leaf, leaf2):
            return fail(f"No EVPN path between {leaf} and {leaf2}.")
        back, _ = self._egress(h2, sub["ip"])
        if not back:
            return fail(f"{h2} has no route back to {src_net}.")
        hops = [via] + ([irb2["gw"]] if leaf2 != leaf else []) + [dst_ip]
        return {"ok": True, "kind": "routed", "src_leaf": leaf, "dst_node": leaf2, "dst_host": h2, "hops": hops}

    def _flow_links(self, src: str, r: dict, salt: int) -> list[tuple[Link, str]]:
        """Ordered (link, from_node) list for one stream, ECMP-hashed."""
        acc = next(iter(self.topo.links_of(src, "access")))
        seq: list[Link] = [acc]
        targets = r.get("gateways") or [r["dst_node"]]
        options = []
        for t in targets:
            for p in ecmp_paths(self.topo, r["src_leaf"], t, self.underlay_up):
                options.append((t, p))
        if options:
            best = min(len(p) for _, p in options)
            options = [o for o in options if len(o[1]) == best]
            t, p = options[salt % len(options)]
            seq += p
            if r["kind"] == "external":
                wan = next((l for l in self.topo.links_of(t, "wan")), None)
                if wan:
                    seq.append(wan)
                    seq += self.topo.links_of(wan.other(t)[0], "ext")[:1]
        if r.get("dst_host"):
            seq += self.topo.links_of(r["dst_host"], "access")[:1]
        out, cur = [], src
        for l in seq:
            out.append((l, cur))
            cur = l.other(cur)[0]
        return out

    # ---------------------------------------------------------- telemetry
    def _tick(self):
        now = time.monotonic()
        dt, self.last_tick = now - self.last_tick, now
        for f in self.flows:
            octets = f["bps"] * dt / 8
            for l, frm in f["links"]:
                to = l.other(frm)[0]
                self.ctr[(frm, l.local_if(frm))][1] += octets
                self.ctr[(to, l.local_if(to))][0] += octets
                if f.get("ack"):
                    self.ctr[(to, l.local_if(to))][1] += octets * 0.02
                    self.ctr[(frm, l.local_if(frm))][0] += octets * 0.02
        for l in self.topo.fabric_links:  # BGP keepalives / EVPN updates: a trickle on live sessions
            if self.underlay_up(l):
                bps = random.uniform(1500, 6000)
                for n in (l.a, l.b):
                    c = self.ctr[(n, l.local_if(n))]
                    c[0] += bps * dt / 8
                    c[1] += bps * dt / 8

    async def counters(self, want: dict[str, list[str]]) -> dict[str, dict[str, dict]]:
        self._tick()
        out: dict[str, dict[str, dict]] = {}
        for node, ifaces in want.items():
            out[node] = {}
            for i in ifaces:
                link = next((l for l in self.topo.links_of(node) if l.local_if(node) == i), None)
                c = self.ctr[(node, i)]
                out[node][i] = {"in": int(c[0]), "out": int(c[1]),
                                "oper": "up" if link and self.link_up(link) else "down"}
        return out

    async def bgp(self, want: dict[str, list[tuple[str, str]]]) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        for node, peers in want.items():
            out[node] = {}
            nbrs = {m["peer_ip"]: m for m in self._meta(node, "bgp-nbr")}
            pece = {m["peer_ip"]: m for m in self._meta(node, "pece")}
            for _ni, ip in peers:
                if ip in nbrs:
                    m = nbrs[ip]
                    if m["group"] == "underlay":
                        l = self.topo.link(m.get("link", ""))
                        up = bool(l and self.underlay_up(l))
                    else:
                        up = self.overlay_up(node, m["peer_node"])
                    out[node][ip] = "established" if up else "active"
                elif ip in pece:
                    out[node][ip] = "established" if self.pece_up(node, pece[ip]) else "active"
                else:
                    out[node][ip] = "not-configured"
        return out

    # ------------------------------------------------------------ traffic
    async def ping(self, src: str, dst_ip: str, count: int = 5) -> dict:
        r = self.resolve(src, dst_ip)
        await asyncio.sleep(min(count * 0.2, 2))
        if not r["ok"]:
            lines = [f"PING {dst_ip} ({dst_ip}) 56(84) bytes of data.", "",
                     f"--- {dst_ip} ping statistics ---",
                     f"{count} packets transmitted, 0 received, 100% packet loss, time {count * 200}ms"]
            return {"ok": False, "sent": count, "received": 0, "loss": 100, "rtt_avg": None,
                    "output": "\n".join(lines), "hint": r["hint"]}
        base = {"gateway": 0.25, "bridged": 0.55, "routed": 0.7, "external": 0.95}[r["kind"]]
        rtts = [round(base + random.uniform(-0.08, 0.25), 3) for _ in range(count)]
        lines = [f"PING {dst_ip} ({dst_ip}) 56(84) bytes of data."]
        ttl = 64 - (len(r["hops"]) - 1)
        lines += [f"64 bytes from {dst_ip}: icmp_seq={i + 1} ttl={ttl} time={t} ms" for i, t in enumerate(rtts)]
        avg = sum(rtts) / len(rtts)
        lines += ["", f"--- {dst_ip} ping statistics ---",
                  f"{count} packets transmitted, {count} received, 0% packet loss, time {count * 200}ms",
                  f"rtt min/avg/max/mdev = {min(rtts):.3f}/{avg:.3f}/{max(rtts):.3f}/0.050 ms"]
        return {"ok": True, "sent": count, "received": count, "loss": 0, "rtt_avg": round(avg, 3),
                "output": "\n".join(lines), "path": r}

    async def traceroute(self, src: str, dst_ip: str) -> dict:
        r = self.resolve(src, dst_ip)
        await asyncio.sleep(0.6)
        if not r["ok"]:
            out = [f"traceroute to {dst_ip} ({dst_ip}), 10 hops max, 46 byte packets"] + \
                  [f" {i}  *" for i in range(1, 4)]
            return {"ok": False, "hops": [], "output": "\n".join(out), "hint": r["hint"]}
        hops = [{"hop": i + 1, "ip": ip, "rtt": round(0.3 + 0.2 * i + random.random() * 0.2, 3)}
                for i, ip in enumerate(r["hops"])]
        out = [f"traceroute to {dst_ip} ({dst_ip}), 10 hops max, 46 byte packets"] + \
              [f" {h['hop']}  {h['ip']}  {h['rtt']} ms" for h in hops]
        return {"ok": True, "hops": hops, "output": "\n".join(out), "path": r}

    async def iperf(self, src: str, dst_host: str, dst_ip: str, duration: int, streams: int,
                    udp: bool, bandwidth: str, log: Log) -> dict:
        r = self.resolve(src, dst_ip)
        await log("info", f"{src}$ iperf3 -c {dst_ip} -t {duration} -P {streams}" + (f" -u -b {bandwidth}" if udp else ""))
        if not r["ok"]:
            await asyncio.sleep(1)
            return {"ok": False, "error": "unable to connect to server: No route to host", "hint": r["hint"]}
        if r["kind"] != "gateway" and r["src_leaf"] != r["dst_node"]:
            mtus = [m.get("mtu", 1500) for m in self._meta(r["src_leaf"], "p2p")]
            if mtus and min(mtus) < 1550:
                await asyncio.sleep(duration)
                return {"ok": False, "error": "connected but no data arrived",
                        "hint": f"Fabric links on {r['src_leaf']} have an IP MTU of {min(mtus)}: full-size packets "
                                f"plus 50 bytes of VXLAN don't fit, so TCP stalls while small pings still work. "
                                f"Raise the fabric link MTU (step 1) to 1550 or more."}
        licensed = os.environ.get("DCSIM_SRL_LICENSED") == "1"
        cap = 3e9 if licensed else UNLICENSED_PPS * 1470 * 8   # ~11.8 Mbit/s of full-size datagrams
        requested = self._parse_bw(bandwidth or "1G") * streams
        if udp:
            total = min(requested, cap)
        elif licensed:
            total = random.uniform(2.1e9, 2.8e9) * (0.6 if r["kind"] == "external" else 1.0)
        else:
            total = random.uniform(2.8e6, 5.5e6)   # TCP backs off well below the packet cap
        per = total / streams
        salt0 = random.randint(0, 1000)
        flows = [{"bps": per, "links": self._flow_links(src, r, salt0 + i), "ack": not udp} for i in range(streams)]
        self.flows += flows
        intervals = []
        try:
            for t in range(duration):
                await asyncio.sleep(1)
                bps = total * random.uniform(0.93, 1.03)
                intervals.append(bps)
                rate = f"{bps / 1e9:5.2f} Gbits/sec" if bps >= 1e9 else f"{bps / 1e6:6.2f} Mbits/sec"
                await log("info", f"[SUM] {t:5.2f}-{t + 1:<6.2f} sec  {bps / 8 / 2**20:8.2f} MBytes  {rate}")
        finally:
            for f in flows:
                if f in self.flows:
                    self.flows.remove(f)
        avg = sum(intervals) / max(len(intervals), 1)
        res = {"ok": True, "bps": avg, "intervals": intervals, "paths": [[l.id for l, _ in f["links"]] for f in flows]}
        if udp:
            lost = max(0.0, 100 * (1 - cap / requested)) if requested > cap else random.uniform(0, 0.4)
            res.update(lost_percent=round(lost, 2), jitter_ms=round(random.uniform(0.01, 0.08), 3))
        else:
            res["retransmits"] = random.randint(0, 40)
        return res

    @staticmethod
    def _parse_bw(s: str) -> float:
        s = s.strip().upper()
        mult = {"K": 1e3, "M": 1e6, "G": 1e9}.get(s[-1:], 1)
        return float(s.rstrip("KMG") or 0) * mult

    # ---------------------------------------------------------------- CLI
    async def cli(self, node: str, command: str) -> str:
        await asyncio.sleep(0.15)
        if self.state != "running":
            return "error: lab is not running"
        n = self.topo.nodes[node]
        c = " ".join(command.split())
        if not n.is_srl:
            return self._linux_cli(node, c)
        if c in ("info flat", "info", "info flat from running"):
            lines = [ln for r in sorted(self.objs.get(node, {}).values(), key=lambda r: (r["order"], r["key"]))
                     for ln in r["sets"]]
            seen, out = set(), []
            for ln in lines:
                if ln not in seen:
                    seen.add(ln)
                    out.append(ln)
            return "\n".join(out) or "(no configuration pushed by the simulator yet)"
        if c == "show version":
            return (f"Hostname          : {node}\nChassis Type      : 7220 IXR-{(n.type or 'd2l').split('-')[-1].upper()}\n"
                    f"Software Version  : v24.10.1 (simulated)\nSystem Type       : {n.type or 'ixr-d2l'}")
        if c.startswith("show interface"):
            return self._show_interfaces(node)
        if c.startswith("show system lldp neighbor"):
            rows = [f"| {l.local_if(node):<16} | {l.other(node)[0]:<10} | {l.other(node)[1]:<16} |"
                    for l in self.topo.links_of(node)]
            return "+------------------+------------+------------------+\n| Port             | Neighbor   | Neighbor port    |\n" + "\n".join(rows)
        if "protocols bgp neighbor" in c or "bgp summary" in c:
            return self._show_bgp(node)
        if c.startswith("show network-instance") and "route-table" in c:
            ni = c.split()[2]
            return self._show_routes(node, ni)
        if "mac-table" in c:
            ni = c.split()[2]
            return self._show_macs(node, ni)
        if c.startswith("show network-instance") and "summary" in c:
            nis = ["default", "mgmt"] + [f"mac-vrf-{m['segment']}" for m in self._meta(node, "macvrf")] + \
                  [f"ip-vrf-{m['vrf']}" for m in self._meta(node, "ipvrf")]
            return "\n".join(f"  {x}" for x in nis)
        return ("This command is not simulated. In simulation mode try: show version, show interface, "
                "show system lldp neighbor, show network-instance default protocols bgp neighbor, "
                "show network-instance <name> route-table, show network-instance mac-vrf-<net> "
                "bridge-table mac-table all, info flat")

    def _linux_cli(self, node: str, c: str) -> str:
        plan = self.linux.get(node, {})
        if c.startswith("ip") and "addr" in c or c.startswith("ip -br a"):
            rows = ["lo               UNKNOWN        127.0.0.1/8", "eth0             UP             (mgmt)"]
            for s in plan.get("subifs", []):
                rows.append(f"{plan.get('iface', 'eth1')}.{s['vlan']:<11} UP             {s['ip']}/{s['prefixlen']}")
            for f in plan.get("ifaces", []):
                for s in f["subifs"]:
                    rows.append(f"{f['iface']}.{s['vlan']:<11} UP             {s['ip']}/{s['prefixlen']}")
            return "\n".join(rows)
        if c.startswith("ip r"):
            rows = ["default via 172.30.30.1 dev eth0"]
            for s in plan.get("subifs", []):
                net = ipaddress.ip_network(f"{s['ip']}/{s['prefixlen']}", strict=False)
                rows.append(f"{net} dev {plan['iface']}.{s['vlan']} proto kernel scope link src {s['ip']}")
            rows += [f"{r['prefix']} via {r['via']} dev {r['dev']}" for r in plan.get("routes", [])]
            return "\n".join(rows)
        return "Simulation mode supports: ip -br addr, ip route"

    def _show_interfaces(self, node: str) -> str:
        p2p = {m["if"]: m for m in self._meta(node, "p2p")}
        rows = ["+-----------------+-------+------+--------------------+--------------+",
                "| Port            | Admin | Oper | IPv4               | Neighbor     |",
                "+-----------------+-------+------+--------------------+--------------+"]
        for l in sorted(self.topo.links_of(node), key=lambda l: l.local_if(node)):
            i = l.local_if(node)
            ip = (p2p[i]["ip"] + "/31") if i in p2p else ""
            rows.append(f"| {i:<15} | {self._admin(node, i):<5} | {'up' if self.link_up(l) else 'down':<4} "
                        f"| {ip:<18} | {l.other(node)[0]:<12} |")
        lo = self._meta(node, "loopback")
        if lo:
            rows.append(f"| {'system0':<15} | {'enable':<5} | {'up':<4} | {lo[0]['ip'] + '/32':<18} | {'':<12} |")
        return "\n".join(rows + [rows[0]])

    def _show_bgp(self, node: str) -> str:
        rows = ["+------------------+-----------+----------+-------------+",
                "| Peer             | Group     | Peer AS  | State       |",
                "+------------------+-----------+----------+-------------+"]
        for m in self._meta(node, "bgp-nbr"):
            if m["group"] == "underlay":
                l = self.topo.link(m.get("link", ""))
                up = bool(l and self.underlay_up(l))
            else:
                up = self.overlay_up(node, m["peer_node"])
            peer_as = next((r["meta"]["asn"] for r in self.objs.get(m["peer_node"], {}).values()
                            if r["meta"].get("kind") == "bgp"), "?") if m["group"] == "underlay" else "65500*"
            rows.append(f"| {m['peer_ip']:<16} | {m['group']:<9} | {str(peer_as):<8} | "
                        f"{'established' if up else 'active':<11} |")
        for m in self._meta(node, "pece"):
            rows.append(f"| {m['peer_ip']:<16} | {'wan':<9} | {'64999':<8} | "
                        f"{'established' if self.pece_up(node, m) else 'active':<11} |")
        if len(rows) == 3:
            return "BGP is not configured on this node yet. Apply the fabric underlay first."
        return "\n".join(rows + [rows[0]])

    def _show_routes(self, node: str, ni: str) -> str:
        if ni == "default":
            rows = [f"{'Prefix':<20} {'Type':<8} {'Next-hop':<40}"]
            for m in self._meta(node, "p2p"):
                net = ipaddress.ip_network(m["ip"] + "/31", strict=False)
                rows.append(f"{str(net):<20} {'local':<8} {m['if']}.0")
            lo = {n: next(iter(self._meta(n, "loopback")), {}).get("ip") for n in self.objs}
            for dst in sorted(self.reach(node)):
                if not lo.get(dst):
                    continue
                if dst == node:
                    rows.append(f"{lo[dst] + '/32':<20} {'local':<8} system0.0")
                    continue
                nhs = []
                for p in ecmp_paths(self.topo, node, dst, self.underlay_up):
                    first = p[0]
                    peer = first.other(node)[0]
                    nh = next((m["peer_ip"] for m in self._meta(node, "bgp-nbr") if m.get("link") == first.id), peer)
                    if nh not in nhs:
                        nhs.append(nh)
                rows.append(f"{lo[dst] + '/32':<20} {'bgp':<8} {', '.join(nhs)}")
            return "\n".join(rows)
        vrf = ni.removeprefix("ip-vrf-")
        if not any(m["vrf"] == vrf for m in self._meta(node, "ipvrf")):
            return f"Network instance '{ni}' does not exist on {node}"
        rows = [f"{'Prefix':<20} {'Type':<10} {'Next-hop':<30}"]
        for m in self._meta(node, "irb"):
            if m["vrf"] == vrf:
                rows.append(f"{self._seg_net(m):<20} {'local':<10} irb0 ({m['segment']})")
        for other in self.objs:
            if other == node or not self.evpn_ok(node, other):
                continue
            for m in self._meta(other, "irb"):
                if m["vrf"] == vrf:
                    vtep = next(iter(self._meta(other, "loopback")), {}).get("ip")
                    rows.append(f"{self._seg_net(m):<20} {'bgp-evpn':<10} vxlan {vtep} ({other})")
            for m in self._meta(other, "pece"):
                if m["vrf"] == vrf and self.pece_up(other, m):
                    vtep = next(iter(self._meta(other, "loopback")), {}).get("ip")
                    rows.append(f"{'0.0.0.0/0':<20} {'bgp-evpn':<10} vxlan {vtep} ({other})")
                    for p in EXTERNAL_PREFIXES:
                        rows.append(f"{p:<20} {'bgp-evpn':<10} vxlan {vtep} ({other})")
        for m in self._meta(node, "pece"):
            if m["vrf"] == vrf and self.pece_up(node, m):
                rows.append(f"{'0.0.0.0/0':<20} {'bgp':<10} {m['peer_ip']} (isp)")
        return "\n".join(rows)

    def _seg_net(self, irb: dict) -> str:
        for plan in self.linux.values():
            for s in plan.get("subifs", []):
                if s["segment"] == irb["segment"]:
                    return str(ipaddress.ip_network(f"{s['ip']}/{s['prefixlen']}", strict=False))
        return f"{irb['gw']}/24"

    def _show_macs(self, node: str, ni: str) -> str:
        seg = ni.removeprefix("mac-vrf-")
        if not any(m["segment"] == seg for m in self._meta(node, "macvrf")):
            return f"Network instance '{ni}' does not exist on {node}"
        rows = [f"{'Address':<20} {'Destination':<34} {'Type':<10}"]
        for h in self.linux:
            for s in self._subifs(h):
                if s["segment"] != seg:
                    continue
                leaf, sg, _ = self._leaf_seg(h, s["vlan"])
                if sg != seg:
                    continue
                if leaf == node:
                    port = self.topo.host_port(h)
                    rows.append(f"{_mac(h + str(s['vlan'])):<20} {port[1] + '.' + str(s['vlan']):<34} {'learnt':<10}")
                elif self.evpn_ok(node, leaf):
                    vtep = next(iter(self._meta(leaf, "loopback")), {}).get("ip")
                    rows.append(f"{_mac(h + str(s['vlan'])):<20} {'vxlan-interface ' + str(vtep):<34} {'evpn':<10}")
        if self._irb(node, seg):
            rows.append(f"{'00:00:5E:00:01:01':<20} {'irb-interface':<34} {'anycast':<10}")
        return "\n".join(rows)
