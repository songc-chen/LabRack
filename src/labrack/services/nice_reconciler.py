"""Unified Nice composition reconciler combining Fairshare, Yield, and Swaps (#07 + #08)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable, Dict, Optional

from labrack.adapters.ports import AdapterError, SlurmAdapter
from labrack.config import HelperConfig
from labrack.identity import IdentityResolver
from labrack.services.fairshare import FairshareService
from labrack.store import OperationalStore
from labrack.translator import normalize_slurm_state

ClockFn = Callable[[], datetime]

_MIN_NICE = -10000
_MAX_NICE = 10000
_FAIRSHARE_QOS = {"normal", "long"}
_COORD_QOS = {"normal", "long", "priority"}
_ACTIVE_DEPENDENCY_TARGET_STATES = {
    "pending",
    "running",
    "starting",
    "suspended",
    "completing",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _clamp_nice(value: int) -> int:
    return max(_MIN_NICE, min(_MAX_NICE, value))


class NiceReconciler:
    """Reconciles Slurm job `Nice` values for pending non-reservation batch jobs."""

    def __init__(
        self,
        config: HelperConfig,
        slurm: SlurmAdapter,
        store: OperationalStore,
        fairshare_service: FairshareService,
        identity: Optional[IdentityResolver] = None,
        clock: ClockFn = _utc_now,
    ) -> None:
        self._config = config
        self._slurm = slurm
        self._store = store
        self._fairshare_service = fairshare_service
        self._identity = identity or IdentityResolver(config.users)
        self._clock = clock

    def reconcile_node(
        self, node_id: str, now: Optional[datetime] = None
    ) -> int:
        """Reconcile pending non-reservation batch jobs on one workstation in two passes."""
        current = now or self._clock()
        try:
            jobs = self._slurm.list_jobs(node_id)
        except AdapterError:
            return 0

        by_id = {j.job_id: j for j in jobs}

        # Deactivate finished, missing, non-pending, or reservation-bound Yield & Re-queue overrides.
        for rec in self._store.list_active_yield_resume_overrides(node_id):
            j = by_id.get(rec.job_id)
            if (
                j is None
                or normalize_slurm_state(j.raw_state) != "pending"
                or j.lease_id or j.reservation_name
            ):
                self._store.deactivate_yield_resume_override(
                    node_id, rec.job_id, updated_at=current
                )

        # Auto-clear deadlocked after:B dependencies for all pending non-reservation jobs
        # with a YieldResumeRecord (even if deactivated by voluntary_yield or peer swap).
        for j in jobs:
            if normalize_slurm_state(j.raw_state) != "pending":
                continue
            if j.lease_id or j.reservation_name:
                continue
            resume_rec = self._store.get_yield_resume_override(node_id, j.job_id)
            if resume_rec is None or resume_rec.after_job_id is None:
                continue
            b_job = by_id.get(resume_rec.after_job_id)
            if (
                j.raw_reason == "DependencyNeverSatisfied"
                or b_job is None
                or normalize_slurm_state(b_job.raw_state)
                not in _ACTIVE_DEPENDENCY_TARGET_STATES
            ):
                try:
                    self._slurm.clear_job_dependency(node_id, j.job_id)
                except AdapterError:
                    pass
                else:
                    self._store.clear_yield_resume_dependency(
                        node_id, j.job_id, updated_at=current
                    )

        updated = 0
        pass1_updated = False

        # Pass 1: Non-yield_resume pending batch jobs (plus yield_resume overridden by active voluntary yield).
        for job in jobs:
            if job.qos not in _COORD_QOS:
                continue
            if normalize_slurm_state(job.raw_state) != "pending":
                continue
            if job.lease_id or job.reservation_name:
                continue

            yield_rec = self._store.get_yield_override(node_id, job.job_id)
            yield_resume_rec = self._store.get_yield_resume_override(
                node_id, job.job_id
            )
            has_active_yield = yield_rec is not None and yield_rec.active
            has_active_resume = (
                yield_resume_rec is not None and yield_resume_rec.active
            )
            if has_active_resume and not has_active_yield:
                continue

            owner_user_id = self._identity.resolve(
                node_id, job.local_username
            ).user_id
            fairshare_nice = (
                self._fairshare_service.get_fairshare_nice(owner_user_id, now=current)
                if job.qos in _FAIRSHARE_QOS
                else 0
            )
            yield_offset = yield_rec.yield_offset if has_active_yield else 0
            swap_rec = self._store.get_swap_applied_offset(node_id, job.job_id)
            swap_offset = swap_rec.swap_offset if swap_rec is not None else 0

            target_nice = _clamp_nice(fairshare_nice + yield_offset + swap_offset)
            if job.nice != target_nice:
                try:
                    self._slurm.update_job_nice(node_id, job.job_id, target_nice)
                    updated += 1
                    pass1_updated = True
                except AdapterError:
                    continue

        if pass1_updated:
            try:
                jobs = self._slurm.list_jobs(node_id)
                by_id = {j.job_id: j for j in jobs}
            except AdapterError:
                pass

        # Pass 2: Active YieldResumeRecord jobs (A').
        for j in jobs:
            if j.qos not in _COORD_QOS:
                continue
            if normalize_slurm_state(j.raw_state) != "pending":
                continue
            if j.lease_id or j.reservation_name:
                continue

            rec = self._store.get_yield_resume_override(node_id, j.job_id)
            if rec is None or not rec.active:
                continue
            yield_rec = self._store.get_yield_override(node_id, j.job_id)
            if yield_rec is not None and yield_rec.active:
                continue

            owner_user_id = self._identity.resolve(
                node_id, j.local_username
            ).user_id
            fairshare_nice = (
                self._fairshare_service.get_fairshare_nice(owner_user_id, now=current)
                if j.qos in _FAIRSHARE_QOS
                else 0
            )
            swap_rec = self._store.get_swap_applied_offset(node_id, j.job_id)
            swap_offset = swap_rec.swap_offset if swap_rec is not None else 0
            other_nice = fairshare_nice + swap_offset

            after_job_id = rec.after_job_id
            b_job = by_id.get(after_job_id) if after_job_id else None

            # Auto-clear deadlocked after:B dependency if B disappeared or ended without starting.
            if after_job_id is not None and (
                j.raw_reason == "DependencyNeverSatisfied"
                or b_job is None
                or normalize_slurm_state(b_job.raw_state)
                not in _ACTIVE_DEPENDENCY_TARGET_STATES
            ):
                try:
                    self._slurm.clear_job_dependency(node_id, j.job_id)
                except AdapterError:
                    pass
                else:
                    cleared = self._store.clear_yield_resume_dependency(
                        node_id, j.job_id, updated_at=current
                    )
                    if cleared is not None:
                        rec = cleared
                    after_job_id = None
                    b_job = None

            other_pending = [
                o
                for o in jobs
                if o.job_id != j.job_id
                and normalize_slurm_state(o.raw_state) == "pending"
                and not o.lease_id and not o.reservation_name
                and (o.gpu_count == 0) == (j.gpu_count == 0)
            ]
            current_j = j
            for _ in range(3):
                base_prio_a = current_j.priority + current_j.nice
                is_subcase_a = (
                    after_job_id is not None
                    and b_job is not None
                    and normalize_slurm_state(b_job.raw_state) == "pending"
                    and current_j.raw_reason != "DependencyNeverSatisfied"
                )
                if is_subcase_a:
                    assert b_job is not None
                    behind_b = [
                        o
                        for o in other_pending
                        if o.job_id != b_job.job_id
                        and (-o.priority, o.nice, o.submitted_at, o.job_id)
                        > (-b_job.priority, b_job.nice, b_job.submitted_at, b_job.job_id)
                    ]
                    max_behind_b = max((o.priority for o in behind_b), default=0)
                    if b_job.priority <= 1:
                        desired_total_nice = _clamp_nice(
                            max(base_prio_a - 1, b_job.nice + 1)
                        )
                    else:
                        if b_job.priority - max_behind_b >= 2:
                            desired_prio_a = min(
                                b_job.priority - 1,
                                max(max_behind_b + 1, b_job.priority - 50),
                            )
                        else:
                            desired_prio_a = b_job.priority - 1
                        desired_total_nice = _clamp_nice(base_prio_a - desired_prio_a)
                else:
                    if other_pending:
                        max_other_job = min(
                            other_pending,
                            key=lambda o: (
                                -o.priority,
                                o.nice,
                                o.submitted_at,
                                o.job_id,
                            ),
                        )
                        desired_prio_a = max_other_job.priority + 50
                        desired_total_nice = _clamp_nice(base_prio_a - desired_prio_a)
                    else:
                        desired_prio_a = max(base_prio_a + 50, 1050)
                        desired_total_nice = _clamp_nice(base_prio_a - desired_prio_a)

                new_resume_offset = desired_total_nice - other_nice
                if new_resume_offset != rec.yield_resume_offset:
                    rec = self._store.upsert_yield_resume_override(
                        node_id=rec.node_id,
                        job_id=rec.job_id,
                        original_job_id=rec.original_job_id,
                        owner_user_id=rec.owner_user_id,
                        after_job_id=after_job_id,
                        yield_resume_offset=new_resume_offset,
                        remaining_walltime_minutes=rec.remaining_walltime_minutes,
                        active=rec.active,
                        created_at=rec.created_at,
                        updated_at=current,
                    )

                target_nice = _clamp_nice(other_nice + new_resume_offset)
                if current_j.nice == target_nice:
                    if current_j.priority > 1 or desired_total_nice == current_j.nice:
                        break

                try:
                    self._slurm.update_job_nice(node_id, j.job_id, target_nice)
                    updated += 1
                except AdapterError:
                    break

                try:
                    refreshed = self._slurm.get_job(node_id, j.job_id)
                except AdapterError:
                    break
                if refreshed is None:
                    break

                if is_subcase_a:
                    assert b_job is not None
                    converged = (
                        (-refreshed.priority, refreshed.nice)
                        > (-b_job.priority, b_job.nice)
                    ) and (
                        b_job.priority <= 1
                        or b_job.priority - max_behind_b < 2
                        or refreshed.priority > max_behind_b
                        or refreshed.nice == _MIN_NICE
                    )
                else:
                    if not other_pending:
                        converged = (
                            refreshed.priority >= 1050 or refreshed.nice == _MIN_NICE
                        )
                    else:
                        converged = (
                            (-refreshed.priority, refreshed.nice)
                            < (-max_other_job.priority, max_other_job.nice)
                        ) or refreshed.nice == _MIN_NICE

                if converged:
                    break
                current_j = refreshed

        return updated

    def reconcile_all(self, now: Optional[datetime] = None) -> Dict[str, int]:
        """Reconcile Nice across all configured workstations with per-node fault isolation."""
        current = now or self._clock()
        return {
            node_cfg.node_id: self.reconcile_node(node_cfg.node_id, now=current)
            for node_cfg in self._config.nodes
        }
