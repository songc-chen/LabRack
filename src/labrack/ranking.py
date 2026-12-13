"""Shared pure pending-job same-pool ordering and ranking helpers."""

from __future__ import annotations

from typing import Dict, List, Sequence

from labrack.models import RawSlurmJob
from labrack.translator import normalize_slurm_state


def sort_pending_same_pool(
    jobs: Sequence[RawSlurmJob], *, is_cpu_only: bool
) -> List[RawSlurmJob]:
    """Return pending jobs in one resource pool ordered by scheduling rank."""
    pending = [
        j
        for j in jobs
        if normalize_slurm_state(j.raw_state) == "pending"
        and (j.gpu_count == 0) == is_cpu_only
    ]
    return sorted(
        pending,
        key=lambda j: (-j.priority, j.nice, j.submitted_at, j.job_id),
    )


def pending_pool_ranks(jobs: Sequence[RawSlurmJob]) -> Dict[str, int]:
    """Compute 1-based per-pool pending queue positions keyed by ``job_id``."""
    ranks: Dict[str, int] = {}
    for is_cpu_only in (False, True):
        for idx, job in enumerate(
            sort_pending_same_pool(jobs, is_cpu_only=is_cpu_only),
            start=1,
        ):
            ranks[job.job_id] = idx
    return ranks
