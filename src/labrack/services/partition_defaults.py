"""Shared helpers for resolving live Slurm partition defaults with config fallbacks."""

from __future__ import annotations

from typing import Dict, Mapping, Optional, Tuple

from labrack.adapters.ports import AdapterError, SlurmAdapter
from labrack.config import NodeConfig
from labrack.models import RawPartitionDefaults


def fetch_node_partition_defaults(
    slurm: SlurmAdapter,
    node_cfg: NodeConfig,
    *,
    extra_partitions: Tuple[str, ...] = (),
) -> Dict[str, RawPartitionDefaults]:
    """Fetch a workstation's partition defaults in a single adapter call when supported."""
    batch_getter = getattr(slurm, "get_node_partition_defaults", None)
    if callable(batch_getter):
        try:
            part_map = batch_getter(node_cfg.node_id)
            if isinstance(part_map, dict):
                return part_map
        except AdapterError:
            return {}

    single_getter = getattr(slurm, "get_partition_defaults", None)
    if not callable(single_getter):
        return {}

    result: Dict[str, RawPartitionDefaults] = {}
    seen = set()
    for part_name in (node_cfg.partition, node_cfg.cpu_partition, *extra_partitions):
        if not part_name or part_name in seen:
            continue
        seen.add(part_name)
        try:
            found = single_getter(node_cfg.node_id, part_name)
        except AdapterError:
            continue
        if found is not None:
            result[part_name] = found
    return result


def resolve_partition_preview_defaults(
    node_cfg: NodeConfig,
    part_map: Mapping[str, RawPartitionDefaults],
    *,
    gpu_partition: Optional[str] = None,
    cpu_partition: Optional[str] = None,
) -> Tuple[int, float, float]:
    """Resolve ``(def_cpus_per_gpu, def_mem_gb_per_gpu, def_mem_gb_per_cpu)``.

    GPU defaults strictly come from the target GPU partition (falling back to
    ``node_cfg``). CPU-only ``def_mem_gb_per_cpu`` strictly comes from the target CPU
    partition (falling back to ``node_cfg.default_mem_gb_per_cpu``) so GPU-partition
    values never overwrite CPU-only previews or pre-validation.
    """
    def_cpus_per_gpu = node_cfg.default_cpus_per_gpu
    def_mem_gb_per_gpu = float(node_cfg.default_mem_gb_per_gpu)
    def_mem_gb_per_cpu = float(node_cfg.default_mem_gb_per_cpu)

    main_key = gpu_partition or node_cfg.partition
    cpu_key = cpu_partition or node_cfg.cpu_partition

    main_part = part_map.get(main_key)
    if main_part is not None:
        if main_part.def_cpu_per_gpu and main_part.def_cpu_per_gpu > 0:
            def_cpus_per_gpu = int(main_part.def_cpu_per_gpu)
        if main_part.def_mem_gb_per_gpu and main_part.def_mem_gb_per_gpu > 0:
            def_mem_gb_per_gpu = float(main_part.def_mem_gb_per_gpu)

    cpu_part = part_map.get(cpu_key)
    if cpu_part is not None:
        if cpu_part.def_mem_gb_per_cpu and cpu_part.def_mem_gb_per_cpu > 0:
            def_mem_gb_per_cpu = float(cpu_part.def_mem_gb_per_cpu)

    return def_cpus_per_gpu, def_mem_gb_per_gpu, def_mem_gb_per_cpu


def is_gpu_shared_ram_mode(
    node_cfg: NodeConfig,
    part_map: Mapping[str, RawPartitionDefaults],
    *,
    gpu_partition: Optional[str] = None,
) -> bool:
    """Auto-detect C2 shared-RAM mode from live ``scontrol show partition`` (``CR_Core``)."""
    main_key = gpu_partition or node_cfg.partition
    main_part = part_map.get(main_key)
    return bool(main_part is not None and main_part.is_shared_ram)
