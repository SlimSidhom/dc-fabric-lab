# SPDX-License-Identifier: Apache-2.0
"""Fabric path computation (ECMP shortest paths) shared by the simulator and the GUI."""
from __future__ import annotations

import ipaddress
from collections import deque
from typing import Callable

from .planner import EXTERNAL_PREFIXES, Planner
from .topology import Link, Topology


def ecmp_paths(topo: Topology, src: str, dst: str, is_up: Callable[[Link], bool],
               max_paths: int = 32) -> list[list[Link]]:
    """All equal-cost (hop count) paths between two fabric nodes over fabric links."""
    if src == dst:
        return [[]]
    adj: dict[str, list[tuple[str, Link]]] = {}
    for l in topo.fabric_links:
        if is_up(l):
            adj.setdefault(l.a, []).append((l.b, l))
            adj.setdefault(l.b, []).append((l.a, l))
    dist = {src: 0}
    preds: dict[str, list[tuple[str, Link]]] = {}
    q = deque([src])
    while q:
        u = q.popleft()
        for v, l in adj.get(u, []):
            if v not in dist:
                dist[v] = dist[u] + 1
                q.append(v)
            if dist[v] == dist[u] + 1:
                preds.setdefault(v, []).append((u, l))
    if dst not in dist:
        return []
    out: list[list[Link]] = []

    def walk(node: str, acc: list[Link]):
        if len(out) >= max_paths:
            return
        if node == src:
            out.append(list(reversed(acc)))
            return
        for u, l in preds.get(node, []):
            walk(u, acc + [l])

    walk(dst, [])
    return out


def classify_destination(planner: Planner, dst_ip: str) -> dict:
    """What lives at dst_ip according to the intent."""
    ip = ipaddress.ip_address(dst_ip)
    for a in planner.attachments:
        if a["ip"] == dst_ip:
            return dict(kind="host", **a)
    for s in planner.intent.segments:
        if s.vrf and dst_ip == s.gateway:
            return dict(kind="gateway-ip", segment=s.name, vrf=s.vrf)
    for p in EXTERNAL_PREFIXES:
        if ip in ipaddress.ip_network(p):
            return dict(kind="external")
    return dict(kind="unknown")


def expected_route(planner: Planner, src_host: str, dst_ip: str, is_up: Callable[[Link], bool]) -> dict:
    """Links a flow from src_host to dst_ip should cross, per the intent (ECMP alternatives in `fabric`)."""
    topo = planner.topo
    src = next((a for a in planner.attachments if a["host"] == src_host), None)
    if not src:
        return dict(ok=False, reason=f"{src_host} is not attached to any network")
    dst = classify_destination(planner, dst_ip)
    src_access = next((l for l in topo.links_of(src_host, "access")), None)
    head = [src_access] if src_access else []
    if dst["kind"] == "host":
        dst_access = next((l for l in topo.links_of(dst["host"], "access")), None)
        paths = ecmp_paths(topo, src["leaf"], dst["leaf"], is_up)
        return dict(ok=bool(paths), src_leaf=src["leaf"], dst_node=dst["leaf"], head=head,
                    fabric=paths, tail=[dst_access] if dst_access else [], dst_host=dst["host"])
    if dst["kind"] == "gateway-ip":
        return dict(ok=True, src_leaf=src["leaf"], dst_node=src["leaf"], head=head, fabric=[[]], tail=[])
    if dst["kind"] == "external":
        best: list[list[Link]] = []
        best_len = None
        gw_tail: dict[str, list[Link]] = {}
        for gw in topo.by_role("gateway"):
            ps = ecmp_paths(topo, src["leaf"], gw.name, is_up)
            wan = [l for l in topo.links_of(gw.name, "wan") if is_up(l)]
            if not ps or not wan:
                continue
            isp = wan[0].other(gw.name)[0]
            ext = [l for l in topo.links_of(isp, "ext")]
            gw_tail[gw.name] = wan[:1] + ext[:1]
            if best_len is None or len(ps[0]) < best_len:
                best, best_len = [p + gw_tail[gw.name] for p in ps], len(ps[0])
            elif len(ps[0]) == best_len:
                best += [p + gw_tail[gw.name] for p in ps]
        return dict(ok=bool(best), src_leaf=src["leaf"], dst_node="isp", head=head, fabric=best, tail=[])
    return dict(ok=False, reason=f"{dst_ip} is not a known endpoint")
