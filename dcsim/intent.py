# SPDX-License-Identifier: Apache-2.0
"""Desired-state ("intent") model edited from the GUI."""
from __future__ import annotations

import ipaddress
import re

from pydantic import BaseModel, Field, field_validator

from .topology import Topology

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")


class Fabric(BaseModel):
    underlay: bool = False          # eBGP IP fabric (RFC 7938)
    overlay: bool = False           # iBGP EVPN with route reflectors
    p2p_pool: str = "10.0.0.0/16"
    loopback_pool: str = "10.255.0.0/24"
    asn_superspine: int = 65000
    asn_spine_base: int = 65100     # + pod number
    asn_leaf_base: int = 65200      # + leaf index
    asn_gateway_base: int = 65300   # + gateway index
    overlay_asn: int = 65500
    ecmp: int = Field(default=8, ge=1, le=64)
    underlay_mtu: int = Field(default=9000, ge=1280, le=9486)  # IP MTU of fabric links (room for VXLAN)
    wan_pool: str = "100.64.0.0/16"
    isp_asn: int = 64999
    disabled_links: list[str] = []  # link ids administratively shut

    @field_validator("p2p_pool", "loopback_pool", "wan_pool")
    @classmethod
    def _net(cls, v: str) -> str:
        ipaddress.ip_network(v)
        return v


class Vrf(BaseModel):
    name: str
    l3_vni: int = Field(ge=1, le=16777215)
    external: bool = False          # advertise to / learn from the ISP via the gateways
    wan_vlan: int = Field(default=100, ge=2, le=4094)


class Segment(BaseModel):
    name: str
    vlan: int = Field(ge=2, le=4094)
    vni: int = Field(ge=1, le=16777215)
    subnet: str
    vrf: str | None = None          # None = pure layer-2 stretch, no gateway

    @field_validator("subnet")
    @classmethod
    def _subnet(cls, v: str) -> str:
        net = ipaddress.ip_network(v, strict=True)
        if net.version != 4 or net.prefixlen > 29:
            raise ValueError("subnet must be an IPv4 network of /29 or larger")
        return str(net)

    @property
    def gateway(self) -> str:
        return str(ipaddress.ip_network(self.subnet)[1])

    @property
    def prefixlen(self) -> int:
        return ipaddress.ip_network(self.subnet).prefixlen


class Attachment(BaseModel):
    host: str
    segment: str
    ip: str | None = None           # auto-assigned when empty


class Intent(BaseModel):
    fabric: Fabric = Fabric()
    vrfs: list[Vrf] = []
    segments: list[Segment] = []
    attachments: list[Attachment] = []

    def vrf(self, name: str | None) -> Vrf | None:
        return next((v for v in self.vrfs if v.name == name), None)

    def segment(self, name: str) -> Segment | None:
        return next((s for s in self.segments if s.name == name), None)


def example_intent(topo: Topology) -> Intent:
    """A ready-to-apply tenant: two routed subnets + one L2-only stretch."""
    hosts = [n.name for n in topo.by_role("host")]
    intent = Intent(
        vrfs=[Vrf(name="blue", l3_vni=50001, external=True, wan_vlan=100)],
        segments=[
            Segment(name="web", vlan=10, vni=10010, subnet="10.10.10.0/24", vrf="blue"),
            Segment(name="app", vlan=20, vni=10020, subnet="10.10.20.0/24", vrf="blue"),
            Segment(name="storage", vlan=30, vni=10030, subnet="10.10.30.0/24", vrf=None),
        ],
    )
    if hosts:
        # web on the first host of each half, app on the others: traffic crosses pods
        for i, h in enumerate(hosts):
            intent.attachments.append(Attachment(host=h, segment="web" if i % 2 == 0 else "app"))
        if len(hosts) >= 2:
            a, b = hosts[1], hosts[-1]
            if a == b:
                a = hosts[0]
            intent.attachments.append(Attachment(host=a, segment="storage"))
            intent.attachments.append(Attachment(host=b, segment="storage"))
    return intent


def validate_intent(intent: Intent, topo: Topology) -> list[str]:
    """Cross-object checks. Returns human-readable problems (empty = OK)."""
    issues: list[str] = []
    seen_vni: dict[int, str] = {}
    for v in intent.vrfs:
        if not NAME_RE.match(v.name):
            issues.append(f"VRF name '{v.name}': use lowercase letters, digits and dashes")
        if v.l3_vni in seen_vni:
            issues.append(f"VNI {v.l3_vni} is used by both {seen_vni[v.l3_vni]} and VRF {v.name}")
        seen_vni[v.l3_vni] = f"VRF {v.name}"
    if len({v.name for v in intent.vrfs}) != len(intent.vrfs):
        issues.append("VRF names must be unique")
    if len({v.wan_vlan for v in intent.vrfs if v.external}) != len([v for v in intent.vrfs if v.external]):
        issues.append("each external VRF needs its own WAN VLAN")

    vlans: dict[int, str] = {}
    nets: list[tuple[ipaddress.IPv4Network, str]] = []
    for s in intent.segments:
        if not NAME_RE.match(s.name):
            issues.append(f"network name '{s.name}': use lowercase letters, digits and dashes")
        if s.vni in seen_vni:
            issues.append(f"VNI {s.vni} is used by both {seen_vni[s.vni]} and network {s.name}")
        seen_vni[s.vni] = f"network {s.name}"
        if s.vlan in vlans:
            issues.append(f"VLAN {s.vlan} is used by both {vlans[s.vlan]} and {s.name}")
        vlans[s.vlan] = s.name
        if s.vrf and not intent.vrf(s.vrf):
            issues.append(f"network {s.name} refers to unknown VRF '{s.vrf}'")
        net = ipaddress.ip_network(s.subnet)
        for other, oname in nets:
            if net.overlaps(other):
                issues.append(f"subnet of {s.name} overlaps {oname}")
        nets.append((net, s.name))
    if len({s.name for s in intent.segments}) != len(intent.segments):
        issues.append("network names must be unique")

    used_ips: dict[str, str] = {}
    pairs = set()
    for a in intent.attachments:
        seg = intent.segment(a.segment)
        if a.host not in topo.nodes or topo.nodes[a.host].role != "host":
            issues.append(f"attachment: '{a.host}' is not a host in this topology")
            continue
        if not topo.host_port(a.host):
            issues.append(f"host {a.host} has no link to a leaf")
        if not seg:
            issues.append(f"attachment {a.host}: unknown network '{a.segment}'")
            continue
        if (a.host, a.segment) in pairs:
            issues.append(f"{a.host} is attached to {a.segment} twice")
        pairs.add((a.host, a.segment))
        if a.ip:
            try:
                ip = ipaddress.ip_address(a.ip)
            except ValueError:
                issues.append(f"{a.host}: '{a.ip}' is not an IP address")
                continue
            net = ipaddress.ip_network(seg.subnet)
            if ip not in net or ip in (net.network_address, net.broadcast_address):
                issues.append(f"{a.host}: {a.ip} is not a usable address in {seg.subnet}")
            if a.ip == seg.gateway and seg.vrf:
                issues.append(f"{a.host}: {a.ip} is the anycast gateway of {seg.name}")
            if a.ip in used_ips:
                issues.append(f"{a.ip} is assigned twice ({used_ips[a.ip]}, {a.host})")
            used_ips[a.ip] = a.host

    for lid in intent.fabric.disabled_links:
        if not topo.link(lid):
            issues.append(f"disabled link '{lid}' does not exist in this topology")

    lb = ipaddress.ip_network(intent.fabric.loopback_pool)
    if lb.num_addresses < 256:
        issues.append("loopback pool must be a /24 or larger")
    return issues
