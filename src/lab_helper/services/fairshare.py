"""Cross-node global Fairshare accumulator and plain-language explanation (#08)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable, Optional

from lab_helper.adapters.ports import AdapterError, SlurmAdapter
from lab_helper.config import HelperConfig
from lab_helper.identity import IdentityResolver
from lab_helper.models import JobOwnerRef, RawSlurmJob
from lab_helper.schemas.fairshare import FairshareMeResponse
from lab_helper.store import OperationalStore
from lab_helper.translator import normalize_slurm_state

ClockFn = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_wait_age(now: datetime, submitted_at: datetime) -> str:
    minutes = max(0, int((_ensure_utc(now) - _ensure_utc(submitted_at)).total_seconds() // 60))
    if minutes < 1:
        return "<1m"
    if minutes < 60:
        return f"{minutes}m"
    hours, rem = divmod(minutes, 60)
    if rem == 0:
        return f"{hours}h"
    return f"{hours}h {rem}m"


class FairshareService:
    """Aggregates cross-node 1-minute GPU slices with 72h half-life decay and 0.5x idle discount."""

    def __init__(
        self,
        config: HelperConfig,
        slurm: SlurmAdapter,
        store: OperationalStore,
        identity: Optional[IdentityResolver] = None,
        clock: ClockFn = _utc_now,
    ) -> None:
        self._config = config
        self._slurm = slurm
        self._store = store
        self._identity = identity or IdentityResolver(config.users)
        self._clock = clock

    def record_slice(self, now: Optional[datetime] = None) -> int:
        """Decay all accumulators to `now` and record 1-minute slices for running jobs."""
        current = _ensure_utc(now or self._clock())
        half_life_minutes = self._config.policy.fairshare_half_life_hours * 60.0

        # 1. Decay all persisted rows (including idle users / pending-only users).
        for acc in self._store.list_fairshare_accumulators():
            last_updated = _ensure_utc(acc.last_updated_at)
            delta_minutes = (current - last_updated).total_seconds() / 60.0
            if delta_minutes <= 0.0:
                continue
            decay_factor = 2.0 ** (-delta_minutes / half_life_minutes)
            self._store.upsert_fairshare_accumulator(
                user_id=acc.user_id,
                decayed_gpu_minutes=acc.decayed_gpu_minutes * decay_factor,
                last_updated_at=current,
            )

        # 2. Record 1-minute usage slices per healthy node, deduplicated per (slice_minute, node, job).
        slice_minute = current.replace(second=0, microsecond=0)
        recorded_count = 0

        for node_cfg in self._config.nodes:
            try:
                raw_jobs = self._slurm.list_jobs(node_cfg.node_id)
            except AdapterError:
                continue

            pending_gpu_owners = {
                self._identity.resolve(node_cfg.node_id, job.local_username).user_id
                for job in raw_jobs
                if normalize_slurm_state(job.raw_state) == "pending" and job.gpu_count > 0
            }
            pending_cpu_owners = {
                self._identity.resolve(node_cfg.node_id, job.local_username).user_id
                for job in raw_jobs
                if normalize_slurm_state(job.raw_state) == "pending" and job.gpu_count == 0
            }

            for job in raw_jobs:
                if normalize_slurm_state(job.raw_state) != "running":
                    continue
                if job.gpu_count <= 0 and self._config.policy.fairshare_cpu_ram_weight <= 0.0:
                    continue

                is_new_slice = self._store.record_fairshare_slice(
                    slice_minute=slice_minute,
                    node_id=node_cfg.node_id,
                    job_id=job.job_id,
                    now=current,
                )
                if not is_new_slice:
                    continue

                owner_user_id = self._identity.resolve(
                    node_cfg.node_id, job.local_username
                ).user_id
                pool_pending_owners = (
                    pending_gpu_owners if job.gpu_count > 0 else pending_cpu_owners
                )
                has_other_pending = any(
                    pending_uid != owner_user_id for pending_uid in pool_pending_owners
                )
                c_idle = (
                    self._config.policy.fairshare_contested_multiplier
                    if has_other_pending
                    else self._config.policy.fairshare_uncontested_multiplier
                )
                if job.gpu_count > 0:
                    slice_gpu_minutes = (
                        1.0 * job.gpu_count * node_cfg.gpu_billing_weight * c_idle
                    )
                else:
                    cpu_share = float(job.cpus) / float(max(1, node_cfg.allocatable_cpus))
                    mem_share = float(job.mem_gb) / float(max(1.0, float(node_cfg.allocatable_mem_gb)))
                    slice_gpu_minutes = (
                        1.0
                        * self._config.policy.fairshare_cpu_ram_weight
                        * max(cpu_share, mem_share)
                        * c_idle
                    )

                existing = self._store.get_fairshare_accumulator(owner_user_id)
                base_minutes = existing.decayed_gpu_minutes if existing is not None else 0.0
                self._store.upsert_fairshare_accumulator(
                    user_id=owner_user_id,
                    decayed_gpu_minutes=base_minutes + slice_gpu_minutes,
                    last_updated_at=current,
                )
                recorded_count += 1

        return recorded_count

    def _decayed_usage(
        self, user_id: str, now: Optional[datetime] = None
    ) -> tuple[float, Optional[datetime]]:
        current = _ensure_utc(now or self._clock())
        acc = self._store.get_fairshare_accumulator(user_id)
        if acc is None:
            return 0.0, None
        last_updated = _ensure_utc(acc.last_updated_at)
        elapsed_minutes = max(0.0, (current - last_updated).total_seconds() / 60.0)
        half_life_minutes = self._config.policy.fairshare_half_life_hours * 60.0
        decayed_minutes = acc.decayed_gpu_minutes * (
            2.0 ** (-elapsed_minutes / half_life_minutes)
        )
        return decayed_minutes, last_updated

    def get_fairshare_nice(
        self, user_id: str, now: Optional[datetime] = None
    ) -> int:
        """Map a canonical user's decayed GPU-hours linearly into [0, max_nice_offset]."""
        decayed_minutes, _ = self._decayed_usage(user_id, now=now)
        decayed_hours = decayed_minutes / 60.0
        max_nice = self._config.policy.fairshare_max_nice_offset
        ref_hours = self._config.policy.fairshare_reference_gpu_hours
        scaled = round((decayed_hours / ref_hours) * max_nice)
        return max(0, min(max_nice, int(scaled)))

    def get_user_summary(
        self, user_id: str, now: Optional[datetime] = None
    ) -> FairshareMeResponse:
        """Return caller's personal Fairshare summary without exposing peer totals."""
        current = _ensure_utc(now or self._clock())
        decayed_minutes, last_updated = self._decayed_usage(user_id, now=current)
        decayed_hours = decayed_minutes / 60.0
        fs_nice = self.get_fairshare_nice(user_id, now=current)
        half_life = self._config.policy.fairshare_half_life_hours
        max_nice = self._config.policy.fairshare_max_nice_offset
        ref_hours = self._config.policy.fairshare_reference_gpu_hours

        user_ref = self._identity.resolve_user_ref(user_id)
        if user_ref is None:
            user_ref = JobOwnerRef(
                user_id=user_id, display_name=user_id, is_mapped=False
            )

        if decayed_hours <= 0.0:
            summary = (
                f"You have 0.0 decayed GPU-hours over the {half_life}h half-life "
                f"(Fairshare Nice +0), giving your normal and long queued jobs baseline priority."
            )
        else:
            summary = (
                f"Your recent {half_life}h-decayed usage is {decayed_hours:.1f} GPU-hours, "
                f"applying Fairshare Nice +{fs_nice} (cap +{max_nice}) to pending normal and "
                f"long jobs while wait-age boost prevents starvation."
            )

        return FairshareMeResponse(
            user_id=user_id,
            display_name=user_ref.display_name,
            user=user_ref,
            decayed_gpu_hours=decayed_hours,
            decayed_gpu_minutes=decayed_minutes,
            fairshare_nice=fs_nice,
            half_life_hours=half_life,
            max_nice_offset=max_nice,
            reference_gpu_hours=ref_hours,
            plain_language_summary=summary,
            last_updated_at=last_updated,
            generated_at=current,
        )

    def explain_job_priority(
        self, raw_job: RawSlurmJob, now: Optional[datetime] = None
    ) -> str:
        """Return a 1-sentence plain-language priority explanation for one job."""
        current = _ensure_utc(now or self._clock())
        owner_user_id = self._identity.resolve(
            raw_job.node_id, raw_job.local_username
        ).user_id
        decayed_minutes, _ = self._decayed_usage(owner_user_id, now=current)
        decayed_hours = decayed_minutes / 60.0
        fs_nice = self.get_fairshare_nice(owner_user_id, now=current)
        half_life = self._config.policy.fairshare_half_life_hours
        wait_age = _format_wait_age(current, raw_job.submitted_at)

        if raw_job.reservation_name:
            return (
                f"Protected by Exclusive Reservation '{raw_job.reservation_name}' without "
                f"Fairshare Nice adjustments, while your recent {half_life}h-decayed usage "
                f"is {decayed_hours:.1f} GPU-hours."
            )
        if raw_job.qos == "dev":
            return (
                f"Interactive dev QOS schedules with elevated priority without Fairshare Nice "
                f"penalties (your recent {half_life}h-decayed usage is {decayed_hours:.1f} GPU-hours)."
            )

        normalized_state = normalize_slurm_state(raw_job.raw_state)
        if normalized_state != "pending":
            if raw_job.qos == "priority":
                return (
                    f"Admin-approved priority QOS elevates queue placement without Fairshare Nice "
                    f"penalties (your recent {half_life}h-decayed usage is {decayed_hours:.1f} GPU-hours)."
                )
            return (
                f"Currently {normalized_state} with your recent {half_life}h-decayed usage at "
                f"{decayed_hours:.1f} GPU-hours (Fairshare Nice +{fs_nice})."
            )

        yield_rec = self._store.get_yield_override(raw_job.node_id, raw_job.job_id)
        yield_active = raw_job.voluntary_yield_active or bool(
            yield_rec is not None and yield_rec.active
        )
        yield_resume_rec = self._store.get_yield_resume_override(
            raw_job.node_id, raw_job.job_id
        )
        yield_resume_active = bool(
            yield_resume_rec is not None and yield_resume_rec.active
        )
        swap_rec = self._store.get_swap_applied_offset(raw_job.node_id, raw_job.job_id)
        consent_tag = (
            swap_rec.consent_tag
            if swap_rec is not None and swap_rec.consent_tag
            else raw_job.swap_consent_tag
        )

        context_clauses = []
        if yield_active:
            context_clauses.append("voluntary step-back is active")
        if yield_resume_active:
            context_clauses.append("yield & re-queue handover resume priority is active")
        if consent_tag:
            context_clauses.append(f"peer swap ({consent_tag}) is active")
        elif swap_rec is not None and swap_rec.swap_offset != 0:
            context_clauses.append("a consented peer swap offset is active")

        extra = ""
        if context_clauses:
            extra = ", and " + " and ".join(context_clauses)

        if raw_job.qos == "priority":
            return (
                f"Admin-approved priority QOS elevates queue placement without Fairshare Nice "
                f"penalties (your recent {half_life}h-decayed usage is {decayed_hours:.1f} GPU-hours){extra}."
            )

        return (
            f"Recent {half_life}h-decayed usage is {decayed_hours:.1f} GPU-hours "
            f"(Fairshare Nice +{fs_nice}), and after waiting {wait_age} Slurm's wait-age "
            f"boost keeps advancing this job so it cannot starve{extra}."
        )
