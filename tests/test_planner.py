# SPDX-License-Identifier: Apache-2.0
import ipaddress
from pathlib import Path

import pytest

from dcsim.intent import Attachment, Segment, example_intent, validate_intent
from dcsim.planner import Planner, diff_objects, full_config
from dcsim.topology import load_topology

TOPOS = Path(__file__).resolve().parent.parent / "topologies"


@pytest.fixture(params=sorted(p.name for p in TOPOS.glob("*.clab.yml")))
def topo(request):
    return load_topology(TOPOS / request.param)


def enabled(topo):
    i = example_intent(topo)
    i.fabric.underlay = i.fabric.overlay = True
    return i


def test_roles_and_links(topo):
    assert topo.by_role("leaf") and topo.by_role("spine") and topo.by_role("gateway")
    kinds = {l.kind for l in topo.links}
    assert {"fabric", "access", "wan", "ext"} <= kinds
    for l in topo.links:
        for n, i in ((l.a, l.a_if), (l.b, l.b_if)):
            if topo.nodes[n].is_srl:
                assert i.startswith("ethernet-")


def test_example_intent_is_valid(topo):
    assert validate_intent(example_intent(topo), topo) == []


def test_addressing_unique(topo):
    p = Planner(topo, enabled(topo))
    lbs = list(p.addr.loopback.values())
    assert len(lbs) == len(set(lbs))
    ips = [v["ip"] for v in p.addr.p2p.values()]
    assert len(ips) == len(set(ips))
    for (node, ifn), v in p.addr.p2p.items():
        net = ipaddress.ip_network(v["ip"] + "/31", strict=False)
        assert ipaddress.ip_address(v["peer_ip"]) in net
    # leaves and gateways get unique ASNs; spines of a pod share one
    leaf_asns = [p.addr.asn[n.name] for n in topo.by_role("leaf") + topo.by_role("gateway")]
    assert len(leaf_asns) == len(set(leaf_asns))


def test_underlay_neighbors_are_symmetric(topo):
    p = Planner(topo, enabled(topo))
    for l in topo.fabric_links:
        a = p.node_objects(l.a)
        b = p.node_objects(l.b)
        a_peer = p.addr.p2p[(l.a, l.a_if)]["peer_ip"]
        b_peer = p.addr.p2p[(l.b, l.b_if)]["peer_ip"]
        assert f"bgp-nbr:{a_peer}" in a and f"bgp-nbr:{b_peer}" in b
        assert f"peer-as {p.addr.asn[l.b]}" in "\n".join(a[f"bgp-nbr:{a_peer}"].sets)


def test_overlay_peers_route_reflectors(topo):
    p = Planner(topo, enabled(topo))
    rrs = {n.name for n in topo.route_reflectors}
    for leaf in topo.by_role("leaf"):
        peers = {o.meta["peer_node"] for o in p.node_objects(leaf.name).values()
                 if o.meta.get("kind") == "bgp-nbr" and o.meta["group"] == "overlay"}
        assert peers == rrs
    for rr in rrs:
        cfg = "\n".join(full_config(p.node_objects(rr)))
        assert "route-reflector client true" in cfg


def test_services_only_where_attached(topo):
    p = Planner(topo, enabled(topo))
    for leaf in topo.by_role("leaf"):
        segs = {a["segment"] for a in p.attachments if a["leaf"] == leaf.name}
        macvrfs = {o.meta["segment"] for o in p.node_objects(leaf.name).values() if o.meta.get("kind") == "macvrf"}
        assert macvrfs == segs
    for gw in topo.by_role("gateway"):
        objs = p.node_objects(gw.name)
        assert any(o.meta.get("kind") == "pece" for o in objs.values())
        assert not any(o.meta.get("kind") == "macvrf" for o in objs.values())


def test_no_services_without_overlay(topo):
    i = example_intent(topo)
    i.fabric.underlay = True
    p = Planner(topo, i)
    for n in topo.by_role("leaf"):
        assert not any(o.meta.get("kind") in ("macvrf", "ipvrf", "irb", "att") for o in p.node_objects(n.name).values())
    assert p.warnings


def test_diff_is_minimal_and_ordered(topo):
    i = enabled(topo)
    p = Planner(topo, i)
    leaf = topo.by_role("leaf")[0].name
    objs = p.node_objects(leaf)
    applied = {k: o.record() for k, o in objs.items()}
    assert diff_objects(applied, objs)["empty"]
    # remove every attachment on that leaf -> deletes, children before parents
    i2 = i.model_copy(deep=True)
    i2.attachments = [a for a in i2.attachments if Planner(topo, i).topo.host_port(a.host)[0] != leaf]
    tx = diff_objects(applied, Planner(topo, i2).node_objects(leaf))
    assert tx["deletes"] and not tx["sets"]
    first_ni_delete = next(k for k, ln in enumerate(tx["deletes"]) if ln.startswith("delete / network-instance mac-vrf-") and " interface " not in ln)
    sub_deletes = [k for k, ln in enumerate(tx["deletes"]) if "subinterface" in ln]
    assert max(sub_deletes) < first_ni_delete


def test_vni_change_recreates_macvrf_and_rebinds(topo):
    i = enabled(topo)
    leaf = next(a for a in Planner(topo, i).attachments if a["segment"] == "web")["leaf"]
    applied = {k: o.record() for k, o in Planner(topo, i).node_objects(leaf).items()}
    i.segments[0].vni = 19999
    tx = diff_objects(applied, Planner(topo, i).node_objects(leaf))
    assert "delete / network-instance mac-vrf-web" in tx["deletes"]
    assert any("mac-vrf-web interface ethernet-" in ln for ln in tx["sets"])  # attachment re-bound


def test_validation_catches_conflicts(topo):
    i = example_intent(topo)
    i.segments.append(Segment(name="dup", vlan=10, vni=10010, subnet="10.10.10.0/25", vrf="nope"))
    i.attachments.append(Attachment(host="nobody", segment="web"))
    issues = " ".join(validate_intent(i, topo))
    for needle in ("VLAN 10", "VNI 10010", "unknown VRF", "overlaps", "not a host"):
        assert needle in issues


def test_host_script_is_idempotent_shell(topo):
    p = Planner(topo, enabled(topo))
    h = topo.by_role("host")[0].name
    script = p.desired()[h]["script"]
    assert script.startswith("set -e")
    assert "ip link add link eth1" in script and "ip addr add" in script


def test_underlay_mtu_leaves_room_for_vxlan(topo):
    p = Planner(topo, enabled(topo))
    for l in topo.fabric_links:
        sets = "\n".join(p.node_objects(l.a)[f"if:{l.a_if}.0"].sets)
        assert f"subinterface 0 ip-mtu {p.intent.fabric.underlay_mtu}" in sets
    assert p.intent.fabric.underlay_mtu >= 1550  # 1500-byte host packets + 50 bytes of VXLAN
