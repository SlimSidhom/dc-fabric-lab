# SPDX-License-Identifier: Apache-2.0
"""Driver interface: how the app talks to the lab (real containerlab or the simulator)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Awaitable, Callable

from ..topology import Topology

Log = Callable[[str, str], Awaitable[None]]  # (level, message)


class Driver(ABC):
    mode = "base"

    def __init__(self, topo: Topology):
        self.topo = topo

    def set_topology(self, topo: Topology):
        self.topo = topo

    # ----------------------------------------------------------- lifecycle
    @abstractmethod
    async def lab_status(self) -> dict:
        """{"state": absent|running|partial, "nodes": {name: {state, mgmt_ip, container}}}"""

    @abstractmethod
    async def deploy(self, log: Log) -> bool: ...

    @abstractmethod
    async def destroy(self, log: Log) -> bool: ...

    # ------------------------------------------------------------- config
    @abstractmethod
    async def push_srl(self, node: str, lines: list[str], objects: dict) -> tuple[bool, str]:
        """Apply flat-CLI lines atomically. `objects` = resulting object records (for the simulator)."""

    @abstractmethod
    async def push_linux(self, node: str, script: str, plan: dict) -> tuple[bool, str]: ...

    @abstractmethod
    async def cli(self, node: str, command: str) -> str: ...

    # ---------------------------------------------------------- telemetry
    @abstractmethod
    async def counters(self, want: dict[str, list[str]]) -> dict[str, dict[str, dict]]:
        """{node: {ifname: {"in": octets, "out": octets, "oper": "up"|"down"}}}"""

    @abstractmethod
    async def bgp(self, want: dict[str, list[tuple[str, str]]]) -> dict[str, dict[str, str]]:
        """want {node: [(network_instance, peer_ip)]} -> {node: {peer_ip: session_state}}"""

    # ------------------------------------------------------------ traffic
    @abstractmethod
    async def ping(self, src: str, dst_ip: str, count: int = 5) -> dict: ...

    @abstractmethod
    async def traceroute(self, src: str, dst_ip: str) -> dict: ...

    @abstractmethod
    async def iperf(self, src: str, dst_host: str, dst_ip: str, duration: int, streams: int,
                    udp: bool, bandwidth: str, log: Log) -> dict: ...
