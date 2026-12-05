# SPDX-License-Identifier: Apache-2.0
"""Parse a containerlab topology file into a role-aware fabric model."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROLES = ["external", "isp", "gateway", "superspine", "spine", "leaf", "host"]
FABRIC_ROLES = {"superspine", "spine", "leaf", "gateway"}
# lower number = higher in the hierarchy (gets the even /31 address)
TIER = {"isp": 0, "superspine": 1, "gateway": 2, "spine": 2, "leaf": 3, "host": 4, "external": -1}


def natural_key(s: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s)]


def normalize_if(kind: str, name: str) -> str:
    """containerlab endpoint name -> name the NOS uses (e1-49 -> ethernet-1/49)."""
    if kind in ("nokia_srlinux", "srl"):
        m = re.fullmatch(r"e(\d+)-(\d+)(?:-(\d+))?", name)
        if m:
            base = f"ethernet-{m.group(1)}/{m.group(2)}"
            return base + (f"/{m.group(3)}" if m.group(3) else "")
    return name


def guess_role(name: str) -> str:
    n = name.lower()
    for prefix, role in (("superspine", "superspine"), ("ss", "superspine"), ("spine", "spine"),
                         ("leaf", "leaf"), ("bl", "gateway"), ("gw", "gateway"), ("dcgw", "gateway"),
                         ("isp", "isp"), ("wan", "isp"), ("ext", "external"), ("h", "host")):
        if n.startswith(prefix):
            return role
    return "host"


@dataclass
class Node:
    name: str
    kind: str
    role: str
    pod: int | None = None
    image: str = ""
    type: str = ""
    seq: int = 0  # 1-based index within its role (natural sort order)

    @property
    def is_srl(self) -> bool:
        return self.kind in ("nokia_srlinux", "srl")

    @property
    def is_fabric(self) -> bool:
        return self.role in FABRIC_ROLES


@dataclass
class Link:
    id: str
    a: str
    a_if: str
    b: str
    b_if: str
    kind: str  # fabric | access | wan | ext

    def other(self, node: str) -> tuple[str, str]:
        return (self.b, self.b_if) if node == self.a else (self.a, self.a_if)

    def local_if(self, node: str) -> str:
        return self.a_if if node == self.a else self.b_if


@dataclass
class Topology:
    name: str
    path: Path
    nodes: dict[str, Node] = field(default_factory=dict)
    links: list[Link] = field(default_factory=list)

    # ---------------------------------------------------------------- queries
    def by_role(self, role: str) -> list[Node]:
        return sorted((n for n in self.nodes.values() if n.role == role),
                      key=lambda n: (n.pod or 0, natural_key(n.name)))

    def links_of(self, node: str, kind: str | None = None) -> list[Link]:
        return [l for l in self.links if node in (l.a, l.b) and (kind is None or l.kind == kind)]

    @property
    def fabric_links(self) -> list[Link]:
        return [l for l in self.links if l.kind == "fabric"]

    def link(self, link_id: str) -> Link | None:
        return next((l for l in self.links if l.id == link_id), None)

    def host_port(self, host: str) -> tuple[str, str, str] | None:
        """(leaf, leaf_if, host_if) for a host's first fabric attachment."""
        for l in self.links_of(host, "access"):
            if l.a == host:
                return l.b, l.b_if, l.a_if
            return l.a, l.a_if, l.b_if
        return None

    @property
    def route_reflectors(self) -> list[Node]:
        return self.by_role("superspine") or self.by_role("spine")

    @property
    def container_prefix(self) -> str:
        return f"clab-{self.name}-"

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "file": self.path.name,
            "nodes": [
                {"name": n.name, "kind": n.kind, "role": n.role, "pod": n.pod,
                 "image": n.image, "type": n.type, "seq": n.seq}
                for n in sorted(self.nodes.values(), key=lambda n: (ROLES.index(n.role), n.pod or 0, natural_key(n.name)))
            ],
            "links": [l.__dict__ for l in self.links],
            "route_reflectors": [n.name for n in self.route_reflectors],
        }


def load_topology(path: str | Path) -> Topology:
    path = Path(path)
    doc = yaml.safe_load(path.read_text())
    topo = doc.get("topology", {})
    kinds = topo.get("kinds", {}) or {}
    defaults = topo.get("defaults", {}) or {}
    t = Topology(name=doc["name"], path=path)

    for name, spec in (topo.get("nodes") or {}).items():
        spec = spec or {}
        kind = spec.get("kind") or defaults.get("kind", "linux")
        labels = {str(k): str(v) for k, v in (spec.get("labels") or {}).items()}
        role = labels.get("dcsim.role") or guess_role(name)
        if role not in ROLES:
            raise ValueError(f"node {name}: unknown dcsim.role '{role}' (use one of {ROLES})")
        pod = labels.get("dcsim.pod")
        image = spec.get("image") or (kinds.get(kind) or {}).get("image") or defaults.get("image", "")
        t.nodes[name] = Node(name=name, kind=kind, role=role, pod=int(pod) if pod else None,
                             image=image, type=spec.get("type", (kinds.get(kind) or {}).get("type", "")))

    for role in ROLES:
        for i, n in enumerate(t.by_role(role), start=1):
            n.seq = i

    for i, link in enumerate(topo.get("links") or []):
        eps = link.get("endpoints")
        if not eps or len(eps) != 2:
            continue  # special link types (host:, mgmt-net:, ...) are ignored
        (a, a_if), (b, b_if) = (e.split(":", 1) for e in eps)
        if a not in t.nodes or b not in t.nodes:
            continue
        na, nb = t.nodes[a], t.nodes[b]
        # keep the higher tier on the "a" side so addressing is deterministic
        if TIER[nb.role] < TIER[na.role]:
            (a, a_if, na), (b, b_if, nb) = (b, b_if, nb), (a, a_if, na)
        roles = {na.role, nb.role}
        if na.is_fabric and nb.is_fabric:
            kind = "fabric"
        elif "host" in roles:
            kind = "access"
        elif "isp" in roles and ("gateway" in roles):
            kind = "wan"
        else:
            kind = "ext"
        t.links.append(Link(
            id=f"{a}:{normalize_if(na.kind, a_if)}--{b}:{normalize_if(nb.kind, b_if)}",
            a=a, a_if=normalize_if(na.kind, a_if), b=b, b_if=normalize_if(nb.kind, b_if), kind=kind))
    return t
