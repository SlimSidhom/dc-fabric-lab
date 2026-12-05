# SPDX-License-Identifier: Apache-2.0
"""End-to-end through the HTTP API with the simulation driver."""
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dcsim.app import create_app

TOPO = Path(__file__).resolve().parent.parent / "topologies" / "dc-5stage.clab.yml"


def wait(c, job, timeout=30):
    t0 = time.time()
    while time.time() - t0 < timeout:
        j = c.get(f"/api/jobs/{job['id']}").json()
        if j["status"] != "running":
            return j
        time.sleep(0.2)
    raise AssertionError("job did not finish")


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app("sim", TOPO, tmp_path)) as c:
        yield c


def enable(c, **flags):
    it = c.get("/api/intent").json()
    it["fabric"].update(flags)
    assert c.put("/api/intent", json=it).status_code == 200


def ping(c, src, dst):
    return c.post("/api/traffic/ping", json={"src": src, "dst": dst, "count": 2}).json()


def test_full_flow(client):
    c = client
    assert c.post("/api/apply").json()  # refused while absent (job fails)
    assert wait(c, c.post("/api/lab/deploy").json())["status"] == "done"
    enable(c, underlay=True)
    assert wait(c, c.post("/api/apply").json())["status"] == "done"
    assert not ping(c, "h11", "h21/web")["ok"]          # no overlay yet
    enable(c, overlay=True)
    assert wait(c, c.post("/api/apply").json())["status"] == "done"
    assert c.get("/api/state").json()["pending"] == []
    assert ping(c, "h11", "h21/web")["ok"]               # L2 across pods
    assert ping(c, "h11", "h22/app")["ok"]               # L3 symmetric IRB
    assert ping(c, "h11", "ext1")["ok"]                  # out via gateways and ISP
    assert ping(c, "h12", "h22/storage")["ok"]           # L2-only network
    assert not ping(c, "h11", "h22/storage")["ok"]       # not attached: no route


def test_link_failure_reroutes(client):
    c = client
    wait(c, c.post("/api/lab/deploy").json())
    enable(c, underlay=True, overlay=True)
    wait(c, c.post("/api/apply").json())
    before = c.get("/api/path", params={"src": "h11", "dst": "h22/app"}).json()["ecmp"]
    for l in ["spine11:ethernet-1/1--leaf11:ethernet-1/49", "spine12:ethernet-1/1--leaf11:ethernet-1/50"][:1]:
        wait(c, c.post("/api/links/admin", json={"link": l, "enabled": False}).json())
    after = c.get("/api/path", params={"src": "h11", "dst": "h22/app"}).json()["ecmp"]
    assert after < before and ping(c, "h11", "h22/app")["ok"]
    wait(c, c.post("/api/links/admin", json={"link": "spine12:ethernet-1/1--leaf11:ethernet-1/50", "enabled": False}).json())
    r = ping(c, "h11", "h22/app")
    assert not r["ok"] and "EVPN" in r["hint"]


def test_external_path_uses_both_gateways(client):
    c = client
    wait(c, c.post("/api/lab/deploy").json())
    enable(c, underlay=True, overlay=True)
    wait(c, c.post("/api/apply").json())
    p = c.get("/api/path", params={"src": "h11", "dst": "ext1"}).json()
    assert p["ok"] and p["ecmp"] == 8   # 2 spines x 2 super-spines x 2 gateways
    assert any(l.startswith("isp:eth1--gw1") for l in p["links"]) and any(l.startswith("isp:eth2--gw2") for l in p["links"])


def test_invalid_intent_rejected(client):
    it = client.get("/api/intent").json()
    it["segments"].append({"name": "x", "vlan": 10, "vni": 1, "subnet": "10.99.0.0/24"})
    r = client.put("/api/intent", json=it)
    assert r.status_code == 400 and any("VLAN 10" in m for m in r.json()["detail"])


def test_small_underlay_mtu_breaks_vxlan_tcp(client):
    c = client
    wait(c, c.post("/api/lab/deploy").json())
    enable(c, underlay=True, overlay=True, underlay_mtu=1500)
    wait(c, c.post("/api/apply").json())
    assert ping(c, "h11", "h22/app")["ok"]                     # small packets fit
    j = wait(c, c.post("/api/traffic/iperf", json={"src": "h11", "dst": "h22/app", "duration": 2}).json())
    assert j["result"]["ok"] is False and "MTU" in j["result"]["hint"]
