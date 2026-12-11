"""Deterministic in-memory Fake Telemetry Adapter for Seam 1 testing and local dev."""

from __future__ import annotations

from typing import Dict, Iterable, Set

from lab_helper.adapters.ports import NodeUnreachableError
from lab_helper.models import RawNodeTelemetry


class FakeTelemetryAdapter:
    """In-memory NVML + cgroup telemetry source supporting stale and offline injection."""

    def __init__(
        self,
        snapshots: Iterable[RawNodeTelemetry] = (),
        unreachable_nodes: Iterable[str] = (),
    ) -> None:
        self._snapshots: Dict[str, RawNodeTelemetry] = {
            snap.node_id: snap.model_copy(deep=True) for snap in snapshots
        }
        self._unreachable_nodes: Set[str] = set(unreachable_nodes)

    def put_snapshot(self, snapshot: RawNodeTelemetry) -> None:
        self._snapshots[snapshot.node_id] = snapshot.model_copy(deep=True)

    def set_node_unreachable(self, node_id: str, unreachable: bool = True) -> None:
        if unreachable:
            self._unreachable_nodes.add(node_id)
        else:
            self._unreachable_nodes.discard(node_id)

    def get_node_telemetry(self, node_id: str) -> RawNodeTelemetry:
        if node_id in self._unreachable_nodes:
            raise NodeUnreachableError(f"Telemetry unreachable for {node_id}")
        snapshot = self._snapshots.get(node_id)
        if snapshot is None:
            raise NodeUnreachableError(f"No telemetry snapshot available for {node_id}")
        return snapshot.model_copy(deep=True)
