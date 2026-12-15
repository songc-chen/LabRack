"""Non-destructive pynvml & cgroup telemetry patrol service (#06)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Set

from labrack.adapters.ports import AdapterError, SlurmAdapter, TelemetryAdapter
from labrack.config import HelperConfig, NodeConfig
from labrack.identity import IdentityResolver
from labrack.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
)
from labrack.schemas.patrol import PatrolTickResult
from labrack.services.notifications import NotificationService
from labrack.store import OperationalStore, PatrolStateRecord
from labrack.translator import normalize_slurm_state

ClockFn = Callable[[], datetime]

_ALLOCATED_STATES = {"running", "starting", "suspended", "completing"}
_OFFLINE_SLURM_STATES = {"down", "down*", "unknown", "fail", "failing", "power_down"}
_MAX_TELEMETRY_FUTURE_SKEW_SECONDS = 0.5


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class PatrolService:
    """Runs read-only telemetry patrol rules and emits 1-to-1 private notifications.

    Invariants:
    - Never auto-kills jobs or unmanaged SSH processes.
    - Never emits alerts for stale, missing, duplicate, or unreachable node telemetry.
    - Routes every alert strictly 1-to-1 (never broadcasts or @-mentions groups).
    """

    def __init__(
        self,
        *,
        config: HelperConfig,
        slurm: SlurmAdapter,
        telemetry: TelemetryAdapter,
        store: OperationalStore,
        notifications: NotificationService,
        identity: Optional[IdentityResolver] = None,
        clock: ClockFn = _utc_now,
    ) -> None:
        self._config = config
        self._slurm = slurm
        self._telemetry = telemetry
        self._store = store
        self._notifications = notifications
        self._identity = identity or IdentityResolver(config.users)
        self._clock = clock

    def run_tick(self) -> PatrolTickResult:
        """Inspect all configured nodes once and emit deduplicated 1-to-1 alerts."""
        now = self._clock()
        inspected_nodes = 0
        skipped_nodes: List[str] = []
        alerts_by_category: Dict[str, int] = {}
        emitted_message_ids: List[str] = []

        for node_cfg in self._config.nodes:
            snapshot = self._fetch_fresh_node_snapshot(node_cfg, now)
            if snapshot is None:
                skipped_nodes.append(node_cfg.node_id)
                continue
            inspected_nodes += 1
            _, raw_jobs, raw_reservations, telemetry = snapshot
            self._evaluate_node(
                node_cfg=node_cfg,
                raw_jobs=raw_jobs,
                raw_reservations=raw_reservations,
                telemetry=telemetry,
                now=now,
                alerts_by_category=alerts_by_category,
                emitted_message_ids=emitted_message_ids,
            )

        return PatrolTickResult(
            ticked_at=now,
            inspected_nodes=inspected_nodes,
            skipped_nodes=skipped_nodes,
            notifications_sent=len(emitted_message_ids),
            alerts_by_category=alerts_by_category,
            emitted_message_ids=emitted_message_ids,
        )

    def _fetch_fresh_node_snapshot(
        self, node_cfg: NodeConfig, now: datetime
    ) -> Optional[
        tuple[RawSlurmNode, List[RawSlurmJob], List[RawSlurmReservation], RawNodeTelemetry]
    ]:
        try:
            slurm_node = self._slurm.get_node(node_cfg.node_id)
            raw_jobs = self._slurm.list_jobs(node_cfg.node_id)
            raw_reservations = self._slurm.list_reservations(
                node_cfg.node_id, jobs=raw_jobs
            )
            telemetry = self._telemetry.get_node_telemetry(node_cfg.node_id)
        except AdapterError:
            return None

        if slurm_node.node_id != node_cfg.node_id:
            return None
        state = slurm_node.slurm_state.strip().lower()
        if state.endswith("*") or state in _OFFLINE_SLURM_STATES:
            return None

        check_now = max(now, self._clock())
        if (
            telemetry.node_id != node_cfg.node_id
            or telemetry.sampled_at.utcoffset() is None
            or (telemetry.sampled_at - check_now).total_seconds()
            > _MAX_TELEMETRY_FUTURE_SKEW_SECONDS
        ):
            return None
        age_seconds = max(0.0, (check_now - telemetry.sampled_at).total_seconds())
        if age_seconds > self._config.policy.telemetry_staleness_seconds:
            return None

        return slurm_node, raw_jobs, raw_reservations, telemetry

    def _evaluate_node(
        self,
        *,
        node_cfg: NodeConfig,
        raw_jobs: List[RawSlurmJob],
        raw_reservations: List[RawSlurmReservation],
        telemetry: RawNodeTelemetry,
        now: datetime,
        alerts_by_category: Dict[str, int],
        emitted_message_ids: List[str],
    ) -> None:
        gpu_samples: Dict[int, Optional[RawGpuTelemetry]] = {}
        for sample in telemetry.gpus:
            gpu_samples[sample.index] = None if sample.index in gpu_samples else sample

        allocated_jobs = [
            j
            for j in raw_jobs
            if normalize_slurm_state(j.raw_state) in _ALLOCATED_STATES
        ]
        running_jobs = [
            j for j in raw_jobs if not j.lease_id and normalize_slurm_state(j.raw_state) == "running"
        ]
        gpu_job_map: Dict[int, RawSlurmJob] = {}
        for job in allocated_jobs:
            for idx in job.allocated_gpu_indices:
                if idx not in gpu_job_map:
                    gpu_job_map[idx] = job

        active_reservations = [
            r for r in raw_reservations if r.start_time <= now < r.end_time
        ]

        self._check_externally_occupied_gpus(
            node_cfg=node_cfg,
            gpu_samples=gpu_samples,
            gpu_job_map=gpu_job_map,
            now=now,
            alerts_by_category=alerts_by_category,
            emitted_message_ids=emitted_message_ids,
        )
        self._check_idle_squatting(
            node_cfg=node_cfg,
            running_jobs=running_jobs,
            gpu_samples=gpu_samples,
            now=now,
            alerts_by_category=alerts_by_category,
            emitted_message_ids=emitted_message_ids,
        )
        self._check_expiring_walltime(
            node_cfg=node_cfg,
            running_jobs=running_jobs,
            now=now,
            alerts_by_category=alerts_by_category,
            emitted_message_ids=emitted_message_ids,
        )
        self._check_unused_reservations(
            node_cfg=node_cfg,
            active_reservations=active_reservations,
            allocated_jobs=allocated_jobs,
            gpu_samples=gpu_samples,
            now=now,
            alerts_by_category=alerts_by_category,
            emitted_message_ids=emitted_message_ids,
        )

    # ------------------------------------------------------------------
    # Rule 1: Externally Occupied GPU
    # ------------------------------------------------------------------

    def _check_externally_occupied_gpus(
        self,
        *,
        node_cfg: NodeConfig,
        gpu_samples: Dict[int, Optional[RawGpuTelemetry]],
        gpu_job_map: Dict[int, RawSlurmJob],
        now: datetime,
        alerts_by_category: Dict[str, int],
        emitted_message_ids: List[str],
    ) -> None:
        node_id = node_cfg.node_id
        for gpu_idx in range(node_cfg.gpu_count):
            gpu = gpu_samples.get(gpu_idx)
            if gpu is None or not gpu.unmanaged_pids:
                for user in self._config.users:
                    self._store.delete_patrol_state(
                        f"externally_occupied:{node_id}:gpu-{gpu_idx}:{user.user_id}"
                    )
                continue

            job = gpu_job_map.get(gpu_idx)
            if job is not None:
                recipients = self._resolve_job_recipients(node_id, job.local_username)
            else:
                recipients = self._resolve_unmanaged_pid_recipients(node_id, gpu)

            pids_preview = ", ".join(str(p) for p in gpu.unmanaged_pids[:5])
            if len(gpu.unmanaged_pids) > 5:
                pids_preview += ", ..."

            for recipient_user_id in recipients:
                dedup_key = f"externally_occupied:{node_id}:gpu-{gpu_idx}:{recipient_user_id}"
                state = self._store.get_patrol_state(dedup_key)
                if state is not None:
                    if state.snoozed_until is not None and now < state.snoozed_until:
                        continue
                    already_notified = state.last_notified_at is not None and (
                        state.snoozed_until is None
                        or state.last_notified_at >= state.snoozed_until
                    )
                    if already_notified:
                        self._store.upsert_patrol_state(
                            PatrolStateRecord(
                                dedup_key=dedup_key,
                                category="externally_occupied",
                                node_id=node_id,
                                target_id=f"gpu-{gpu_idx}",
                                first_seen_at=state.first_seen_at,
                                last_notified_at=state.last_notified_at,
                                snoozed_until=state.snoozed_until,
                                consecutive_samples=state.consecutive_samples + 1,
                                updated_at=now,
                            )
                        )
                        continue

                msg = self._notifications.send_private_notification(
                    recipient_user_id=recipient_user_id,
                    category="externally_occupied",
                    title=f"Unmanaged GPU process detected on {node_id} GPU {gpu_idx}",
                    body=(
                        f"GPU {gpu_idx} on {node_cfg.display_name} has unmanaged process(es) "
                        f"outside Slurm cgroups (PID: {pids_preview}). "
                        "This GPU is excluded from free capacity and will never be auto-killed; "
                        "please migrate workloads to `labrack dev` or `labrack run` when convenient."
                    ),
                    deep_link=f"/nodes/{node_id}",
                    action_type=None,
                    action_payload={
                        "node_id": node_id,
                        "gpu_index": gpu_idx,
                        "pids": list(gpu.unmanaged_pids),
                        "dedup_key": dedup_key,
                    },
                )
                alerts_by_category["externally_occupied"] = (
                    alerts_by_category.get("externally_occupied", 0) + 1
                )
                emitted_message_ids.append(msg.message_id)
                self._store.upsert_patrol_state(
                    PatrolStateRecord(
                        dedup_key=dedup_key,
                        category="externally_occupied",
                        node_id=node_id,
                        target_id=f"gpu-{gpu_idx}",
                        first_seen_at=state.first_seen_at if state else now,
                        last_notified_at=now,
                        snoozed_until=None,
                        consecutive_samples=(state.consecutive_samples + 1) if state else 1,
                        updated_at=now,
                    )
                )

    # ------------------------------------------------------------------
    # Rule 2: Suspected Idle Squatting (non-shaming, never auto-kill)
    # ------------------------------------------------------------------

    def _check_idle_squatting(
        self,
        *,
        node_cfg: NodeConfig,
        running_jobs: List[RawSlurmJob],
        gpu_samples: Dict[int, Optional[RawGpuTelemetry]],
        now: datetime,
        alerts_by_category: Dict[str, int],
        emitted_message_ids: List[str],
    ) -> None:
        node_id = node_cfg.node_id
        policy = self._config.policy

        for job in running_jobs:
            if not job.allocated_gpu_indices:
                continue
            allocated_gpus: List[RawGpuTelemetry] = []
            missing_gpu = False
            for idx in job.allocated_gpu_indices:
                sample = gpu_samples.get(idx)
                if sample is None:
                    missing_gpu = True
                    break
                allocated_gpus.append(sample)
            if missing_gpu or not allocated_gpus:
                continue

            dedup_key = f"idle_nudge:{node_id}:{job.job_id}"
            state = self._store.get_patrol_state(dedup_key)

            raw_low_compute_ready = all(
                gpu.suspected_low_compute_minutes >= policy.idle_squatting_window_minutes
                for gpu in allocated_gpus
            )
            all_meet_thresholds = all(
                self._gpu_meets_idle_thresholds(gpu) for gpu in allocated_gpus
            )
            is_idle_sample = raw_low_compute_ready or all_meet_thresholds

            if not is_idle_sample:
                if state is not None:
                    if state.snoozed_until is not None and now < state.snoozed_until:
                        self._store.delete_patrol_state(dedup_key)
                        self._store.upsert_patrol_state(
                            PatrolStateRecord(
                                dedup_key=dedup_key,
                                category="idle_nudge",
                                node_id=node_id,
                                target_id=job.job_id,
                                first_seen_at=now,
                                last_notified_at=state.last_notified_at,
                                snoozed_until=state.snoozed_until,
                                consecutive_samples=0,
                                updated_at=now,
                            )
                        )
                    else:
                        self._store.delete_patrol_state(dedup_key)
                continue

            reset_streak = state is not None and state.consecutive_samples == 0
            first_seen_at = (
                state.first_seen_at
                if (state is not None and not reset_streak)
                else now
            )
            consecutive_samples = (
                (state.consecutive_samples + 1) if state is not None else 1
            )
            last_notified_at = state.last_notified_at if state is not None else None
            snoozed_until = state.snoozed_until if state is not None else None

            elapsed_seconds = (now - first_seen_at).total_seconds()
            sustained = raw_low_compute_ready or (
                elapsed_seconds >= policy.idle_squatting_window_minutes * 60
                and consecutive_samples >= 2
            )

            is_snoozed = snoozed_until is not None and now < snoozed_until
            already_notified = last_notified_at is not None and (
                snoozed_until is None or last_notified_at >= snoozed_until
            )

            if sustained and not is_snoozed and not already_notified:
                observed_mins = max(
                    int(elapsed_seconds // 60),
                    max(g.suspected_low_compute_minutes for g in allocated_gpus),
                )
                for recipient_user_id in self._resolve_job_recipients(
                    node_id, job.local_username
                ):
                    msg = self._notifications.send_private_notification(
                        recipient_user_id=recipient_user_id,
                        category="idle_nudge",
                        title=f"Gentle check-in on job #{job.job_id} ({node_id})",
                        body=(
                            f"Your job #{job.job_id} on {node_cfg.display_name} has held GPU "
                            f"VRAM with low compute activity for ~{observed_mins}m. "
                            "If it is finished or waiting on data, you can cancel it early "
                            f"or snooze reminders for {policy.idle_snooze_minutes}m."
                        ),
                        deep_link=f"/jobs/{node_id}/{job.job_id}",
                        action_type="cancel_job",
                        action_payload={
                            "node_id": node_id,
                            "job_id": job.job_id,
                            "dedup_key": dedup_key,
                            "available_actions": ["cancel_job", "snooze_idle"],
                        },
                    )
                    alerts_by_category["idle_nudge"] = (
                        alerts_by_category.get("idle_nudge", 0) + 1
                    )
                    emitted_message_ids.append(msg.message_id)
                last_notified_at = now
                snoozed_until = None

            if reset_streak:
                self._store.delete_patrol_state(dedup_key)
            self._store.upsert_patrol_state(
                PatrolStateRecord(
                    dedup_key=dedup_key,
                    category="idle_nudge",
                    node_id=node_id,
                    target_id=job.job_id,
                    first_seen_at=first_seen_at,
                    last_notified_at=last_notified_at,
                    snoozed_until=snoozed_until,
                    consecutive_samples=consecutive_samples,
                    updated_at=now,
                )
            )

    def _gpu_meets_idle_thresholds(self, gpu: RawGpuTelemetry) -> bool:
        policy = self._config.policy
        return (
            gpu.vram_used_gb >= policy.idle_vram_min_gb
            and gpu.compute_utilization_pct <= policy.idle_compute_pct_threshold
            and gpu.memory_controller_pct <= policy.idle_mem_ctrl_pct_threshold
            and gpu.power_watts
            <= gpu.power_limit_watts * policy.idle_power_tdp_ratio_threshold
        )

    # ------------------------------------------------------------------
    # Rule 3: Expiring Walltime (capped at half of short job walltime)
    # ------------------------------------------------------------------

    def _check_expiring_walltime(
        self,
        *,
        node_cfg: NodeConfig,
        running_jobs: List[RawSlurmJob],
        now: datetime,
        alerts_by_category: Dict[str, int],
        emitted_message_ids: List[str],
    ) -> None:
        node_id = node_cfg.node_id
        warning_cap = self._config.policy.walltime_warning_minutes

        for job in running_jobs:
            remaining_minutes = max(0, job.walltime_limit_minutes - job.elapsed_minutes)
            threshold = min(warning_cap, max(1, job.walltime_limit_minutes // 2))
            if remaining_minutes > threshold:
                continue

            dedup_key = f"walltime_warning:{node_id}:{job.job_id}"
            state = self._store.get_patrol_state(dedup_key)
            if state is not None and state.last_notified_at is not None:
                continue

            for recipient_user_id in self._resolve_job_recipients(
                node_id, job.local_username
            ):
                msg = self._notifications.send_private_notification(
                    recipient_user_id=recipient_user_id,
                    category="walltime_warning",
                    title=f"Walltime reminder: job #{job.job_id} ({remaining_minutes}m left)",
                    body=(
                        f"Your job #{job.job_id} on {node_cfg.display_name} has about "
                        f"{remaining_minutes}m remaining before its {job.walltime_limit_minutes}m "
                        "walltime limit. Save checkpoints or request an extension if needed."
                    ),
                    deep_link=f"/jobs/{node_id}/{job.job_id}",
                    action_type=None,
                    action_payload={
                        "node_id": node_id,
                        "job_id": job.job_id,
                        "remaining_minutes": remaining_minutes,
                        "dedup_key": dedup_key,
                    },
                )
                alerts_by_category["walltime_warning"] = (
                    alerts_by_category.get("walltime_warning", 0) + 1
                )
                emitted_message_ids.append(msg.message_id)

            self._store.upsert_patrol_state(
                PatrolStateRecord(
                    dedup_key=dedup_key,
                    category="walltime_warning",
                    node_id=node_id,
                    target_id=job.job_id,
                    first_seen_at=now,
                    last_notified_at=now,
                    snoozed_until=None,
                    consecutive_samples=1,
                    updated_at=now,
                )
            )

    # ------------------------------------------------------------------
    # Rule 4: Extended Unused Exclusive Reservation (paused while draining)
    # ------------------------------------------------------------------

    def _check_unused_reservations(
        self,
        *,
        node_cfg: NodeConfig,
        active_reservations: List[RawSlurmReservation],
        allocated_jobs: List[RawSlurmJob],
        gpu_samples: Dict[int, Optional[RawGpuTelemetry]],
        now: datetime,
        alerts_by_category: Dict[str, int],
        emitted_message_ids: List[str],
    ) -> None:
        node_id = node_cfg.node_id
        nudge_hours = self._config.policy.unused_reservation_nudge_hours
        threshold_delta = timedelta(hours=nudge_hours)

        for res in active_reservations:
            reserved_indices: Set[int] = (
                set(range(node_cfg.gpu_count))
                if res.whole_node
                else set(res.gpu_indices)
            )
            if not reserved_indices:
                continue

            dedup_key = f"unused_reservation:{node_id}:{res.reservation_name}"

            has_active_or_draining_job = any(
                j.reservation_name == res.reservation_name
                or bool(set(j.allocated_gpu_indices) & reserved_indices)
                for j in allocated_jobs
            )
            has_unmanaged_or_missing = any(
                (gpu_samples.get(idx) is None) or bool(gpu_samples[idx].unmanaged_pids)  # type: ignore[index]
                for idx in reserved_indices
            )

            if has_active_or_draining_job or has_unmanaged_or_missing:
                self._store.delete_patrol_state(dedup_key)
                continue

            state = self._store.get_patrol_state(dedup_key)
            first_seen_at = state.first_seen_at if state is not None else now
            consecutive_samples = (
                (state.consecutive_samples + 1) if state is not None else 1
            )
            last_notified_at = state.last_notified_at if state is not None else None
            snoozed_until = state.snoozed_until if state is not None else None

            is_snoozed = snoozed_until is not None and now < snoozed_until
            already_notified = last_notified_at is not None and (
                snoozed_until is None or last_notified_at >= snoozed_until
            )

            if (
                (now - first_seen_at) >= threshold_delta
                and not is_snoozed
                and not already_notified
            ):
                recipients = self._resolve_reservation_recipients(node_id, res)
                for recipient_user_id in recipients:
                    msg = self._notifications.send_private_notification(
                        recipient_user_id=recipient_user_id,
                        category="unused_reservation",
                        title=(
                            f"Exclusive reservation {res.reservation_name} has been idle "
                            f"for {nudge_hours}h+"
                        ),
                        body=(
                            f"Reserved GPUs for '{res.reservation_name}' on "
                            f"{node_cfg.display_name} have had no active jobs for over "
                            f"{nudge_hours}h. If your sprint is done, releasing it early "
                            "returns those GPUs to the shared pool."
                        ),
                        deep_link=f"/nodes/{node_id}",
                        action_type="release_reservation",
                        action_payload={
                            "node_id": node_id,
                            "reservation_name": res.reservation_name,
                            "dedup_key": dedup_key,
                            "available_actions": ["release_reservation"],
                        },
                    )
                    alerts_by_category["unused_reservation"] = (
                        alerts_by_category.get("unused_reservation", 0) + 1
                    )
                    emitted_message_ids.append(msg.message_id)
                last_notified_at = now
                snoozed_until = None

            self._store.upsert_patrol_state(
                PatrolStateRecord(
                    dedup_key=dedup_key,
                    category="unused_reservation",
                    node_id=node_id,
                    target_id=res.reservation_name,
                    first_seen_at=first_seen_at,
                    last_notified_at=last_notified_at,
                    snoozed_until=snoozed_until,
                    consecutive_samples=consecutive_samples,
                    updated_at=now,
                )
            )

    # ------------------------------------------------------------------
    # Recipient resolution helpers (strictly 1-to-1)
    # ------------------------------------------------------------------

    def _resolve_job_recipients(self, node_id: str, local_username: str) -> List[str]:
        owner = self._identity.resolve(node_id, local_username)
        if owner.is_mapped:
            return [owner.user_id]
        return [admin.user_id for admin in self._identity.list_admins()]

    def _resolve_unmanaged_pid_recipients(
        self, node_id: str, gpu: RawGpuTelemetry
    ) -> List[str]:
        resolved: List[str] = []
        seen: Set[str] = set()
        for pid in gpu.unmanaged_pids:
            local_name = gpu.unmanaged_pid_owners.get(pid)
            if not local_name:
                continue
            mapped = self._identity.resolve_mapped(node_id, local_name)
            if mapped is not None and mapped.user_id not in seen:
                seen.add(mapped.user_id)
                resolved.append(mapped.user_id)
        if resolved:
            return resolved
        return [admin.user_id for admin in self._identity.list_admins()]

    def _resolve_reservation_recipients(
        self, node_id: str, res: RawSlurmReservation
    ) -> List[str]:
        resolved: List[str] = []
        seen: Set[str] = set()
        for local_name in res.local_usernames:
            mapped = self._identity.resolve_mapped(node_id, local_name)
            if mapped is not None and mapped.user_id not in seen:
                seen.add(mapped.user_id)
                resolved.append(mapped.user_id)
        if resolved:
            return resolved
        return [admin.user_id for admin in self._identity.list_admins()]
