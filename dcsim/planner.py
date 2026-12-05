# SPDX-License-Identifier: Apache-2.0
"""Turn topology + intent into per-device configuration.

SR Linux config is produced as *objects*: small groups of flat-CLI `set` lines
with the matching `delete` lines. Diffing the desired objects against what was
last pushed gives a minimal, atomic transaction per node:

    enter candidate private
    <deletes for removed objects>   (children first)
    <resets for changed objects>
    <sets for added / changed objects>  (parents first)
    commit now

Hosts and the ISP router are Linux containers; they get idempotent shell scripts.
"""
from __future__ import annotations

import hashlib
import ipaddress
import re
from dataclasses import asdict, dataclass, field

from .intent import Intent, Segment
from .topology import Node, Topology

EXTERNAL_PREFIXES = ["203.0.113.0/24", "198.51.100.0/24"]
ANYCAST_ROUTES_VIA_FABRIC = EXTERNAL_PREFIXES
LOOPBACK_BASE = {"superspine": 0, "spine": 10, "leaf": 100, "gateway": 200}


# --------------------------------------------------------------------- objects
@dataclass
class CfgObj:
    key: str
    order: int
    sets: list[str]
    deletes: list[str] = field(default_factory=list)
    reset: list[str] = field(default_factory=list)
    parents: list[str] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    @property
    def digest(self) -> str:
        return hashlib.sha1("\n".join(self.sets).encode()).hexdigest()[:12]

    def record(self) -> dict:
        d = asdict(self)
        d["digest"] = self.digest
        return d


# ------------------------------------------------------------------ addressing
class Addressing:
    def __init__(self, topo: Topology, intent: Intent):
        f = intent.fabric
        self.topo = topo
        self.loopback: dict[str, str] = {}
        self.asn: dict[str, int] = {}
        self.p2p: dict[tuple[str, str], dict] = {}
        self.wan: dict[tuple[str, str], dict] = {}

        lb = ipaddress.ip_network(f.loopback_pool)
        for role, base in LOOPBACK_BASE.items():
            for n in topo.by_role(role):
                self.loopback[n.name] = str(lb.network_address + base + n.seq)
                self.asn[n.name] = {
                    "superspine": f.asn_superspine,
                    "spine": f.asn_spine_base + (n.pod or 1),
                    "leaf": f.asn_leaf_base + n.seq,
                    "gateway": f.asn_gateway_base + n.seq,
                }[role]

        p2p = ipaddress.ip_network(f.p2p_pool)
        for i, l in enumerate(topo.fabric_links):
            a_ip = p2p.network_address + 2 * i
            b_ip = a_ip + 1
            self.p2p[(l.a, l.a_if)] = dict(ip=str(a_ip), peer=l.b, peer_if=l.b_if, peer_ip=str(b_ip), link=l.id)
            self.p2p[(l.b, l.b_if)] = dict(ip=str(b_ip), peer=l.a, peer_if=l.a_if, peer_ip=str(a_ip), link=l.id)

        wan = ipaddress.ip_network(f.wan_pool)
        for vi, vrf in enumerate(intent.vrfs, start=1):
            if not vrf.external:
                continue
            for gw in topo.by_role("gateway"):
                for l in topo.links_of(gw.name, "wan"):
                    isp, isp_if = l.other(gw.name)
                    base = wan.network_address + vi * 256 + (gw.seq - 1) * 2
                    self.wan[(vrf.name, gw.name)] = dict(
                        gw_if=l.local_if(gw.name), gw_ip=str(base), isp=isp, isp_if=isp_if,
                        isp_ip=str(base + 1), vlan=vrf.wan_vlan, link=l.id)
                    break

    def router_id(self, node: str) -> str:
        return self.loopback[node]


def resolve_attachments(topo: Topology, intent: Intent) -> list[dict]:
    """Attachments with leaf port and IP filled in (auto IPs avoid manual ones)."""
    out = []
    taken: dict[str, set[str]] = {}
    for a in intent.attachments:
        seg = intent.segment(a.segment)
        if seg and a.ip:
            taken.setdefault(seg.name, set()).add(a.ip)
    for a in intent.attachments:
        seg = intent.segment(a.segment)
        port = topo.host_port(a.host)
        if not seg or not port or a.host not in topo.nodes:
            continue
        net = ipaddress.ip_network(seg.subnet)
        used = taken.setdefault(seg.name, set())
        ip = a.ip
        if not ip:
            used_now = used | {seg.gateway}
            m = re.search(r"(\d+)$", a.host)
            num = int(m.group(1)) if m else topo.nodes[a.host].seq
            pref = net.network_address + (num if num >= 10 else 10 + num)
            if pref in net and pref != net.broadcast_address and str(pref) not in used_now:
                ip = str(pref)
            else:
                ip = next(str(h) for h in net.hosts() if str(h) not in used_now)
            used.add(ip)
        leaf, leaf_if, host_if = port
        out.append(dict(host=a.host, segment=seg.name, vlan=seg.vlan, ip=ip, prefixlen=net.prefixlen,
                        leaf=leaf, leaf_if=leaf_if, host_if=host_if, vrf=seg.vrf, gateway=seg.gateway))
    return out


# -------------------------------------------------------------------- planner
class Planner:
    def __init__(self, topo: Topology, intent: Intent):
        self.topo = topo
        self.intent = intent
        self.addr = Addressing(topo, intent)
        self.attachments = resolve_attachments(topo, intent)
        self.warnings: list[str] = []
        f = intent.fabric
        if f.overlay and not f.underlay:
            self.warnings.append("The EVPN overlay needs the underlay: enable both.")
        if (intent.segments or intent.vrfs) and not (f.overlay and f.underlay):
            self.warnings.append("Networks are only pushed once the underlay and EVPN overlay are enabled.")

    # ------------------------------------------------------------ helpers
    @property
    def services_on(self) -> bool:
        return self.intent.fabric.underlay and self.intent.fabric.overlay

    def link_admin(self, link_id: str) -> str:
        return "disable" if link_id in self.intent.fabric.disabled_links else "enable"

    def segments_on(self, node: str) -> list[Segment]:
        names = {a["segment"] for a in self.attachments if a["leaf"] == node}
        return [s for s in self.intent.segments if s.name in names]

    def vrfs_on(self, node: Node):
        if node.role == "gateway":
            return [v for v in self.intent.vrfs if v.external]
        names = {s.vrf for s in self.segments_on(node.name) if s.vrf}
        return [v for v in self.intent.vrfs if v.name in names]

    def rt(self, vni: int) -> str:
        return f"target:{self.intent.fabric.overlay_asn}:{vni}"

    @staticmethod
    def evi_for_vrf(index: int) -> int:
        return 5000 + index

    # ------------------------------------------------------------ SR Linux
    def node_objects(self, name: str) -> dict[str, CfgObj]:
        node = self.topo.nodes[name]
        objs: dict[str, CfgObj] = {}
        if not node.is_srl or not node.is_fabric:
            return objs
        f = self.intent.fabric

        def add(o: CfgObj):
            objs[o.key] = o

        def port(ifname: str, admin: str = "enable", vlan_tagging: bool = False):
            key = f"port:{ifname}"
            lines = [f"set / interface {ifname} admin-state {admin}"]
            if vlan_tagging:
                lines.append(f"set / interface {ifname} vlan-tagging true")
            if key in objs:  # merge (vlan-tagging may be added by a later caller)
                for ln in lines:
                    if ln not in objs[key].sets:
                        objs[key].sets.append(ln)
                return
            add(CfgObj(key, 5, lines, meta={"kind": "port", "if": ifname, "admin": admin}))

        if not f.underlay:
            return objs

        me = name
        lo = self.addr.loopback[me]
        asn = self.addr.asn[me]

        add(CfgObj("policy:all", 1, ["set / routing-policy policy all default-action policy-result accept"],
                   deletes=["delete / routing-policy policy all"]))
        add(CfgObj("ni:default", 2, ["set / network-instance default type default",
                                    "set / network-instance default admin-state enable"],
                   meta={"kind": "ni"}))
        add(CfgObj("if:system0.0", 10, [
            "set / interface system0 admin-state enable",
            "set / interface system0 subinterface 0 admin-state enable",
            "set / interface system0 subinterface 0 ipv4 admin-state enable",
            f"set / interface system0 subinterface 0 ipv4 address {lo}/32",
            "set / network-instance default interface system0.0",
        ], deletes=["delete / network-instance default interface system0.0",
                    "delete / interface system0 subinterface 0"],
            reset=["delete / interface system0 subinterface 0 ipv4 address"],
            parents=["ni:default"], meta={"kind": "loopback", "ip": lo}))

        for l in self.topo.links_of(me, "fabric"):
            ifn = l.local_if(me)
            p = self.addr.p2p[(me, ifn)]
            port(ifn, self.link_admin(l.id))
            add(CfgObj(f"if:{ifn}.0", 10, [
                f"set / interface {ifn} subinterface 0 admin-state enable",
                f"set / interface {ifn} subinterface 0 ipv4 admin-state enable",
                f"set / interface {ifn} subinterface 0 ipv4 address {p['ip']}/31",
                f"set / interface {ifn} subinterface 0 ip-mtu {f.underlay_mtu}",
                f"set / network-instance default interface {ifn}.0",
            ], deletes=[f"delete / network-instance default interface {ifn}.0",
                        f"delete / interface {ifn} subinterface 0"],
                reset=[f"delete / interface {ifn} subinterface 0 ipv4 address"],
                parents=["ni:default"],
                meta={"kind": "p2p", "if": ifn, "ip": p["ip"], "peer": p["peer"], "link": l.id,
                      "mtu": f.underlay_mtu}))

        add(CfgObj("bgp", 20, [
            "set / network-instance default protocols bgp admin-state enable",
            f"set / network-instance default protocols bgp autonomous-system {asn}",
            f"set / network-instance default protocols bgp router-id {lo}",
            "set / network-instance default protocols bgp afi-safi ipv4-unicast admin-state enable",
            "set / network-instance default protocols bgp afi-safi ipv4-unicast multipath allow-multiple-as true",
            f"set / network-instance default protocols bgp afi-safi ipv4-unicast multipath maximum-paths {f.ecmp}",
        ], deletes=["delete / network-instance default protocols bgp"], parents=["ni:default"],
            meta={"kind": "bgp", "asn": asn}))
        add(CfgObj("bgp-group:underlay", 30, [
            "set / network-instance default protocols bgp group underlay admin-state enable",
            "set / network-instance default protocols bgp group underlay export-policy [ all ]",
            "set / network-instance default protocols bgp group underlay import-policy [ all ]",
            "set / network-instance default protocols bgp group underlay timers minimum-advertisement-interval 1",
        ], deletes=["delete / network-instance default protocols bgp group underlay"],
            parents=["bgp", "policy:all"], meta={"kind": "group", "name": "underlay"}))
        for l in self.topo.links_of(me, "fabric"):
            p = self.addr.p2p[(me, l.local_if(me))]
            peer = p["peer"]
            add(CfgObj(f"bgp-nbr:{p['peer_ip']}", 40, [
                f"set / network-instance default protocols bgp neighbor {p['peer_ip']} peer-group underlay",
                f"set / network-instance default protocols bgp neighbor {p['peer_ip']} peer-as {self.addr.asn[peer]}",
                f"set / network-instance default protocols bgp neighbor {p['peer_ip']} description {peer}",
            ], deletes=[f"delete / network-instance default protocols bgp neighbor {p['peer_ip']}"],
                reset=[f"delete / network-instance default protocols bgp neighbor {p['peer_ip']}"],
                parents=["bgp-group:underlay"],
                meta={"kind": "bgp-nbr", "group": "underlay", "ni": "default", "peer_ip": p["peer_ip"],
                      "peer_node": peer, "link": l.id}))

        # ----------------------------------------------------------- overlay
        rrs = [n.name for n in self.topo.route_reflectors]
        is_rr = me in rrs
        if f.overlay and (is_rr or node.role in ("leaf", "gateway")):
            grp = "set / network-instance default protocols bgp group overlay"
            lines = [
                f"{grp} admin-state enable",
                f"{grp} peer-as {f.overlay_asn}",
                f"{grp} local-as as-number {f.overlay_asn}",
                f"{grp} export-policy [ all ]",
                f"{grp} import-policy [ all ]",
                f"{grp} afi-safi evpn admin-state enable",
                f"{grp} afi-safi ipv4-unicast admin-state disable",
                f"{grp} timers minimum-advertisement-interval 1",
            ]
            if is_rr:
                cluster = self.addr.loopback[rrs[0]]
                lines += [f"{grp} route-reflector client true", f"{grp} route-reflector cluster-id {cluster}"]
            add(CfgObj("bgp-group:overlay", 30, lines,
                       deletes=["delete / network-instance default protocols bgp group overlay"],
                       parents=["bgp", "policy:all"], meta={"kind": "group", "name": "overlay", "rr": is_rr}))
            if is_rr:
                peers = [n.name for n in self.topo.nodes.values()
                         if n.role in ("leaf", "gateway") and n.is_srl]
            else:
                peers = rrs
            for peer in sorted(peers):
                pip = self.addr.loopback[peer]
                add(CfgObj(f"bgp-nbr:{pip}", 40, [
                    f"set / network-instance default protocols bgp neighbor {pip} peer-group overlay",
                    f"set / network-instance default protocols bgp neighbor {pip} transport local-address {lo}",
                    f"set / network-instance default protocols bgp neighbor {pip} description {peer}",
                ], deletes=[f"delete / network-instance default protocols bgp neighbor {pip}"],
                    reset=[f"delete / network-instance default protocols bgp neighbor {pip}"],
                    parents=["bgp-group:overlay"],
                    meta={"kind": "bgp-nbr", "group": "overlay", "ni": "default", "peer_ip": pip,
                          "peer_node": peer}))

        # ---------------------------------------------------------- services
        if self.services_on and node.role in ("leaf", "gateway"):
            self._services(node, objs, add, port)
        return objs

    def _services(self, node: Node, objs, add, port):
        me = node.name
        vrfs = self.vrfs_on(node)
        vrf_index = {v.name: i for i, v in enumerate(self.intent.vrfs, start=1)}

        for v in vrfs:
            ni = f"ip-vrf-{v.name}"
            key = f"ipvrf:{v.name}:{v.l3_vni}"
            add(CfgObj(key, 50, [
                f"set / tunnel-interface vxlan1 vxlan-interface {v.l3_vni} type routed",
                f"set / tunnel-interface vxlan1 vxlan-interface {v.l3_vni} ingress vni {v.l3_vni}",
                f"set / network-instance {ni} type ip-vrf",
                f"set / network-instance {ni} admin-state enable",
                f"set / network-instance {ni} vxlan-interface vxlan1.{v.l3_vni}",
                f"set / network-instance {ni} protocols bgp-evpn bgp-instance 1 admin-state enable",
                f"set / network-instance {ni} protocols bgp-evpn bgp-instance 1 vxlan-interface vxlan1.{v.l3_vni}",
                f"set / network-instance {ni} protocols bgp-evpn bgp-instance 1 evi {self.evi_for_vrf(vrf_index[v.name])}",
                f"set / network-instance {ni} protocols bgp-evpn bgp-instance 1 ecmp {min(self.intent.fabric.ecmp, 8)}",
                f"set / network-instance {ni} protocols bgp-vpn bgp-instance 1 route-target export-rt {self.rt(v.l3_vni)}",
                f"set / network-instance {ni} protocols bgp-vpn bgp-instance 1 route-target import-rt {self.rt(v.l3_vni)}",
            ], deletes=[f"delete / network-instance {ni}",
                        f"delete / tunnel-interface vxlan1 vxlan-interface {v.l3_vni}"],
                meta={"kind": "ipvrf", "vrf": v.name, "vni": v.l3_vni, "rt": self.rt(v.l3_vni)}))

            if node.role == "gateway" and v.external and (v.name, me) in self.addr.wan:
                w = self.addr.wan[(v.name, me)]
                ifn, sub = w["gw_if"], v.wan_vlan
                port(ifn, self.link_admin(w["link"]), vlan_tagging=True)
                bgp = f"set / network-instance {ni} protocols bgp"
                add(CfgObj(f"pece:{v.name}:{ifn}.{sub}", 60, [
                    f"set / interface {ifn} subinterface {sub} type routed",
                    f"set / interface {ifn} subinterface {sub} admin-state enable",
                    f"set / interface {ifn} subinterface {sub} vlan encap single-tagged vlan-id {sub}",
                    f"set / interface {ifn} subinterface {sub} ipv4 admin-state enable",
                    f"set / interface {ifn} subinterface {sub} ipv4 address {w['gw_ip']}/31",
                    f"set / network-instance {ni} interface {ifn}.{sub}",
                    f"{bgp} admin-state enable",
                    f"{bgp} autonomous-system {self.addr.asn[me]}",
                    f"{bgp} router-id {self.addr.loopback[me]}",
                    f"{bgp} afi-safi ipv4-unicast admin-state enable",
                    f"{bgp} afi-safi ipv4-unicast multipath allow-multiple-as true",
                    f"{bgp} afi-safi ipv4-unicast multipath maximum-paths 4",
                    f"{bgp} group wan admin-state enable",
                    f"{bgp} group wan peer-as {self.intent.fabric.isp_asn}",
                    f"{bgp} group wan export-policy [ all ]",
                    f"{bgp} group wan import-policy [ all ]",
                    f"{bgp} neighbor {w['isp_ip']} peer-group wan",
                    f"{bgp} neighbor {w['isp_ip']} description isp",
                ], deletes=[f"delete / network-instance {ni} protocols bgp",
                            f"delete / network-instance {ni} interface {ifn}.{sub}",
                            f"delete / interface {ifn} subinterface {sub}"],
                    reset=[f"delete / interface {ifn} subinterface {sub} ipv4 address"],
                    parents=[key, "policy:all"],
                    meta={"kind": "pece", "vrf": v.name, "ni": ni, "peer_ip": w["isp_ip"], "peer_node": w["isp"],
                          "if": f"{ifn}.{sub}", "link": w["link"]}))

        for s in self.segments_on(me):
            ni = f"mac-vrf-{s.name}"
            mkey = f"macvrf:{s.name}:{s.vlan}:{s.vni}"
            add(CfgObj(mkey, 50, [
                f"set / tunnel-interface vxlan1 vxlan-interface {s.vni} type bridged",
                f"set / tunnel-interface vxlan1 vxlan-interface {s.vni} ingress vni {s.vni}",
                f"set / network-instance {ni} type mac-vrf",
                f"set / network-instance {ni} admin-state enable",
                f"set / network-instance {ni} vxlan-interface vxlan1.{s.vni}",
                f"set / network-instance {ni} protocols bgp-evpn bgp-instance 1 admin-state enable",
                f"set / network-instance {ni} protocols bgp-evpn bgp-instance 1 vxlan-interface vxlan1.{s.vni}",
                f"set / network-instance {ni} protocols bgp-evpn bgp-instance 1 evi {s.vlan}",
                f"set / network-instance {ni} protocols bgp-vpn bgp-instance 1 route-target export-rt {self.rt(s.vni)}",
                f"set / network-instance {ni} protocols bgp-vpn bgp-instance 1 route-target import-rt {self.rt(s.vni)}",
            ], deletes=[f"delete / network-instance {ni}",
                        f"delete / tunnel-interface vxlan1 vxlan-interface {s.vni}"],
                meta={"kind": "macvrf", "segment": s.name, "vni": s.vni, "rt": self.rt(s.vni)}))

            for a in self.attachments:
                if a["leaf"] != me or a["segment"] != s.name:
                    continue
                ifn, sub = a["leaf_if"], s.vlan
                link = next((l.id for l in self.topo.links_of(me, "access") if l.local_if(me) == ifn), "")
                port(ifn, self.link_admin(link), vlan_tagging=True)
                add(CfgObj(f"att:{ifn}.{sub}", 60, [
                    f"set / interface {ifn} subinterface {sub} type bridged",
                    f"set / interface {ifn} subinterface {sub} admin-state enable",
                    f"set / interface {ifn} subinterface {sub} vlan encap single-tagged vlan-id {sub}",
                    f"set / network-instance {ni} interface {ifn}.{sub}",
                ], deletes=[f"delete / network-instance {ni} interface {ifn}.{sub}",
                            f"delete / interface {ifn} subinterface {sub}"],
                    parents=[mkey],
                    meta={"kind": "att", "segment": s.name, "host": a["host"], "if": f"{ifn}.{sub}", "link": link}))

            if s.vrf and self.intent.vrf(s.vrf):
                v = self.intent.vrf(s.vrf)
                vni_ni = f"ip-vrf-{v.name}"
                sub = s.vlan
                add(CfgObj(f"irb:{s.name}:{sub}:{v.name}", 70, [
                    "set / interface irb0 admin-state enable",
                    f"set / interface irb0 subinterface {sub} admin-state enable",
                    f"set / interface irb0 subinterface {sub} ipv4 admin-state enable",
                    f"set / interface irb0 subinterface {sub} ipv4 address {s.gateway}/{s.prefixlen} anycast-gw true",
                    f"set / interface irb0 subinterface {sub} ipv4 arp learn-unsolicited true",
                    f"set / interface irb0 subinterface {sub} ipv4 arp host-route populate dynamic",
                    f"set / interface irb0 subinterface {sub} ipv4 arp evpn advertise dynamic",
                    f"set / interface irb0 subinterface {sub} anycast-gw virtual-router-id 1",
                    f"set / network-instance {ni} interface irb0.{sub}",
                    f"set / network-instance {vni_ni} interface irb0.{sub}",
                ], deletes=[f"delete / network-instance {vni_ni} interface irb0.{sub}",
                            f"delete / network-instance {ni} interface irb0.{sub}",
                            f"delete / interface irb0 subinterface {sub}"],
                    reset=[f"delete / interface irb0 subinterface {sub} ipv4 address"],
                    parents=[mkey, f"ipvrf:{v.name}:{v.l3_vni}"],
                    meta={"kind": "irb", "segment": s.name, "vrf": v.name, "gw": s.gateway}))

    # ----------------------------------------------------------------- Linux
    def host_plan(self, host: str) -> dict:
        port = self.topo.host_port(host)
        host_if = port[2] if port else "eth1"
        subifs, routes, seen = [], [], set()
        mine = [a for a in self.attachments if a["host"] == host] if self.services_on else []
        for a in mine:
            subifs.append(dict(vlan=a["vlan"], ip=a["ip"], prefixlen=a["prefixlen"], segment=a["segment"]))
        for a in mine:
            if not a["vrf"]:
                continue
            dev = f"{host_if}.{a['vlan']}"
            vrf = self.intent.vrf(a["vrf"])
            prefixes = [s.subnet for s in self.intent.segments if s.vrf == a["vrf"] and s.name != a["segment"]]
            if vrf and vrf.external:
                prefixes += EXTERNAL_PREFIXES
            for p in prefixes:
                if p not in seen and p not in {self.intent.segment(x["segment"]).subnet for x in mine}:
                    seen.add(p)
                    routes.append(dict(prefix=p, via=a["gateway"], dev=dev))
        return dict(host=host, iface=host_if, subifs=subifs, routes=routes)

    @staticmethod
    def linux_script(iface_plans: list[dict]) -> str:
        """iface_plans: [{iface, subifs:[{vlan, ip, prefixlen}], routes:[...]}] -> idempotent sh."""
        keep = " ".join(f"{p['iface']}.{s['vlan']}" for p in iface_plans for s in p["subifs"])
        lines = ["set -e", f'KEEP=" {keep} "']
        for p in sorted({p["iface"] for p in iface_plans}):
            esc = p.replace(".", r"\.")
            lines += [
                f"ip link set {p} up",
                f"for d in $(ip -o link show | sed -n 's/^[0-9]*: \\({esc}\\.[0-9]*\\)@.*/\\1/p'); do",
                '  case "$KEEP" in *" $d "*) ;; *) ip link del "$d" ;; esac',
                "done",
            ]
        for p in iface_plans:
            for s in p["subifs"]:
                d = f"{p['iface']}.{s['vlan']}"
                lines += [
                    f"ip link show {d} >/dev/null 2>&1 || ip link add link {p['iface']} name {d} type vlan id {s['vlan']}",
                    f"ip link set {d} mtu 1500 up",
                    f"ip addr flush dev {d}",
                    f"ip addr add {s['ip']}/{s['prefixlen']} dev {d}",
                ]
            for r in p.get("routes", []):
                lines.append(f"ip route replace {r['prefix']} via {r['via']} dev {r['dev']}")
        return "\n".join(lines) + "\n"

    def isp_plan(self) -> dict[str, list[dict]]:
        """{isp_node: [{iface, subifs}]} - provider side of each external VRF hand-off."""
        out: dict[str, dict[str, list]] = {}
        if self.services_on:
            for (_vrf, _gw), w in self.addr.wan.items():
                out.setdefault(w["isp"], {}).setdefault(w["isp_if"], []).append(
                    dict(vlan=w["vlan"], ip=w["isp_ip"], prefixlen=31))
        res = {}
        for isp in [n.name for n in self.topo.by_role("isp")]:
            ifaces = out.get(isp, {})
            res[isp] = [dict(iface=i, subifs=s, routes=[]) for i, s in sorted(ifaces.items())]
        return res

    # ------------------------------------------------------------------ whole
    def desired(self) -> dict[str, dict]:
        """Everything the GUI would push: {target: {...}}."""
        out = {}
        for n in self.topo.nodes.values():
            if n.is_srl and n.is_fabric:
                out[n.name] = {"type": "srl", "objects": self.node_objects(n.name)}
            elif n.role == "host":
                plan = self.host_plan(n.name)
                out[n.name] = {"type": "linux", "plan": plan, "script": self.linux_script([plan])}
        for isp, ifplans in self.isp_plan().items():
            out[isp] = {"type": "linux", "plan": {"isp": True, "ifaces": ifplans},
                        "script": self.linux_script(ifplans)}
        return out

    def endpoints(self) -> list[dict]:
        eps = []
        if self.services_on:
            for a in self.attachments:
                eps.append(dict(id=f"{a['host']}/{a['segment']}", host=a["host"], ip=a["ip"],
                                label=f"{a['host']} in {a['segment']} ({a['ip']})", segment=a["segment"]))
        for n in self.topo.by_role("external"):
            eps.append(dict(id=n.name, host=n.name, ip="203.0.113.10", label=f"{n.name} on the internet (203.0.113.10)",
                            segment=None))
        return eps


# ------------------------------------------------------------------- diffing
def diff_objects(applied: dict[str, dict], desired: dict[str, CfgObj], full: bool = False) -> dict:
    """Build the transaction to move a node from `applied` records to `desired` objects."""
    removed = [applied[k] for k in applied if k not in desired]
    added = [o for k, o in desired.items() if k not in applied]
    changed = [o for k, o in desired.items() if k in applied and applied[k]["digest"] != o.digest]
    touched = {o.key for o in added}
    busy = touched | {o.key for o in changed}
    forced = [o for o in desired.values()
              if o.key not in busy and (full or any(p in touched for p in o.parents))]

    deletes = [ln for r in sorted(removed, key=lambda r: -r["order"]) for ln in r["deletes"]]
    resets = [ln for o in sorted(changed, key=lambda o: -o.order) for ln in o.reset]
    sets = [ln for o in sorted(added + changed + forced, key=lambda o: o.order) for ln in o.sets]
    # de-duplicate while keeping order (sticky lines such as irb0 admin-state appear in several objects)
    seen, uniq_sets = set(), []
    for ln in sets:
        if ln not in seen:
            seen.add(ln)
            uniq_sets.append(ln)
    return dict(deletes=deletes, resets=resets, sets=uniq_sets,
                added=[o.key for o in added], changed=[o.key for o in changed],
                removed=[r["key"] for r in removed],
                empty=not (deletes or resets or uniq_sets))


def full_config(objs: dict[str, CfgObj]) -> list[str]:
    seen, out = set(), []
    for o in sorted(objs.values(), key=lambda o: (o.order, o.key)):
        for ln in o.sets:
            if ln not in seen:
                seen.add(ln)
                out.append(ln)
    return out
