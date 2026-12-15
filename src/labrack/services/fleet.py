"""Read-only fleet visibility, staleness isolation, and public queue aggregation."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from labrack.adapters.ports import AdapterError, SlurmAdapter, TelemetryAdapter
from labrack.config import HelperConfig, NodeConfig
from labrack.identity import IdentityResolver
from labrack.services.fairshare import FairshareService
from labrack.services.partition_defaults import (
    fetch_node_partition_defaults,
    resolve_partition_preview_defaults,
)
from labrack.store import OperationalStore
from labrack.models import (
    DebugCommandPreset,
    FleetStatusResponse,
    FleetSummary,
    GpuReservationRef,
    GpuSlotView,
    HostResourceBreakdown,
    JobDetailResponse,
    JobOwnerRef,
    NodeStatusView,
    ObservedGpuUsage,
    OnboardingGuideResponse,
    OnboardingStep,
    PublicJobView,
    QueueResponse,
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmDiagnostics,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
    ReservationView,
)
from labrack.ranking import pending_pool_ranks, sort_pending_same_pool
from labrack.translator import normalize_slurm_state, translate_job_state

ClockFn = Callable[[], datetime]
logger = logging.getLogger(__name__)

_ALLOCATED_STATES = {"running", "starting", "suspended", "completing"}
_SCHEDULABLE_STATES = {
    "idle",
    "mixed",
    "mix",
    "allocated",
    "alloc",
    "completing",
    "comp",
}
_OFFLINE_SLURM_STATES = {"down", "down*", "unknown", "fail", "failing", "power_down"}
_DRAINING_SLURM_STATES = {"drain", "drng", "draining", "drained"}
_MAINTENANCE_SLURM_FLAGS = {"maint", "maintenance"}
_MAX_TELEMETRY_FUTURE_SKEW_SECONDS = 0.5
_DEBUG_PRESETS: Tuple[Tuple[str, int, str], ...] = (
    ("30m", 30, "00:30:00"),
    ("1h", 60, "01:00:00"),
    ("2h", 120, "02:00:00"),
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_estimated_window(now: datetime, estimated: Optional[datetime]) -> Optional[str]:
    if estimated is None:
        return None
    delta_minutes = max(0, int((estimated - now).total_seconds() // 60))
    if delta_minutes < 1:
        return "in <1 min"
    if delta_minutes < 60:
        return f"in ~{delta_minutes}m"
    hours, mins = divmod(delta_minutes, 60)
    if mins == 0:
        return f"in ~{hours}h"
    return f"in ~{hours}h {mins}m"


class FleetService:
    """Builds unified, public-safe fleet and queue views across heterogeneous nodes."""

    def __init__(
        self,
        config: HelperConfig,
        slurm: SlurmAdapter,
        telemetry: TelemetryAdapter,
        identity: Optional[IdentityResolver] = None,
        clock: ClockFn = _utc_now,
        fairshare_service: Optional[FairshareService] = None,
        store: Optional[OperationalStore] = None,
    ) -> None:
        self._config = config
        self._slurm = slurm
        self._telemetry = telemetry
        self._identity = identity or IdentityResolver(config.users)
        self._clock = clock
        self._fairshare_service = fairshare_service
        self._store = store
        self._last_node_health: Dict[str, str] = {}

    def _record_health_transition(
        self, node_id: str, health: str, health_note: Optional[str]
    ) -> None:
        prev = self._last_node_health.get(node_id)
        if prev == health:
            return
        self._last_node_health[node_id] = health
        if prev is None:
            if health != "online":
                logger.warning(
                    "Node health observed as %s: node_id=%s note=%s",
                    health,
                    node_id,
                    health_note or "none",
                )
            return
        if health == "online":
            logger.info(
                "Node health transitioned: node_id=%s %s->%s",
                node_id,
                prev,
                health,
            )
        else:
            logger.warning(
                "Node health transitioned: node_id=%s %s->%s note=%s",
                node_id,
                prev,
                health,
                health_note or "none",
            )

    def get_fleet_status(self) -> FleetStatusResponse:
        now = self._clock()
        node_views = [self._build_node_view(node, now) for node in self._config.nodes]
        final_now = max(now, self._clock())
        node_views = [
            self._revalidate_node_freshness(view, final_now) for view in node_views
        ]
        for view in node_views:
            self._record_health_transition(view.node_id, view.health, view.health_note)

        summary = FleetSummary(
            total_nodes=len(node_views),
            online_nodes=sum(1 for n in node_views if n.health == "online"),
            stale_or_offline_nodes=sum(1 for n in node_views if n.health != "online"),
            total_gpus=sum(n.gpu_count for n in node_views),
            free_gpus=sum(n.free_gpu_count for n in node_views),
            busy_gpus=sum(n.busy_gpu_count for n in node_views),
            reserved_gpus=sum(n.reserved_gpu_count for n in node_views),
            externally_occupied_gpus=sum(
                n.externally_occupied_gpu_count for n in node_views
            ),
            unavailable_gpus=sum(n.unavailable_gpu_count for n in node_views),
            running_jobs=sum(len(n.running_jobs) for n in node_views),
            queued_jobs=sum(len(n.queue) for n in node_views),
        )

        return FleetStatusResponse(
            generated_at=final_now,
            refresh_interval_seconds=self._config.policy.dashboard_refresh_seconds,
            staleness_threshold_seconds=self._config.policy.telemetry_staleness_seconds,
            dev_qos_max_walltime_minutes=self._config.policy.dev_qos_max_walltime_minutes,
            summary=summary,
            nodes=node_views,
        )

    def get_node_status(self, node_id: str) -> Optional[NodeStatusView]:
        node_cfg = self._config.get_node(node_id)
        if node_cfg is None:
            return None
        view = self._build_node_view(node_cfg, self._clock())
        self._record_health_transition(view.node_id, view.health, view.health_note)
        return view

    def get_queue(
        self,
        *,
        node_id: Optional[str] = None,
        owner: Optional[str] = None,
        qos: Optional[str] = None,
        state: Optional[str] = None,
    ) -> QueueResponse:
        now = self._clock()
        target_nodes = (
            [n for n in self._config.nodes if n.node_id == node_id]
            if node_id
            else list(self._config.nodes)
        )

        unavailable = []
        jobs: List[PublicJobView] = []
        for node_cfg in target_nodes:
            try:
                raw_jobs = self._slurm.list_jobs(node_cfg.node_id)
            except AdapterError:
                unavailable.append(node_cfg.node_id)
                continue
            free_gpus, free_cpus, free_mem_gb = self._estimate_node_free_capacity(
                node_cfg, raw_jobs
            )
            _, running, pending = self._job_views(
                raw_jobs,
                now,
                free_gpus=free_gpus,
                free_cpus=free_cpus,
                free_mem_gb=free_mem_gb,
            )
            candidates = running + pending
            for job in candidates:
                if owner and job.owner.user_id != owner:
                    continue
                if qos and job.qos != qos:
                    continue
                if state and job.state != state:
                    continue
                jobs.append(job)

        return QueueResponse(generated_at=now, total_jobs=len(jobs), jobs=jobs, unavailable_node_ids=unavailable)

    def get_job_detail(self, node_id: str, job_id: str) -> Optional[JobDetailResponse]:
        node_cfg = self._config.get_node(node_id)
        if node_cfg is None:
            return None
        now = self._clock()
        raw_job = self._slurm.get_job(node_id, job_id)
        if raw_job is None:
            return None

        queue_pos: Optional[int] = None
        free_gpus: Optional[int] = None
        free_cpus: Optional[int] = None
        free_mem_gb: Optional[float] = None
        if normalize_slurm_state(raw_job.raw_state) == "pending":
            try:
                all_jobs = self._slurm.list_jobs(node_id)
                pending_sorted = sort_pending_same_pool(
                    all_jobs, is_cpu_only=(raw_job.gpu_count == 0)
                )
                for idx, candidate in enumerate(pending_sorted, start=1):
                    if candidate.job_id == job_id:
                        queue_pos = idx
                        break
                free_gpus, free_cpus, free_mem_gb = self._estimate_node_free_capacity(
                    node_cfg, all_jobs
                )
            except AdapterError:
                queue_pos = None

        public_job = self._to_public_job(
            raw_job,
            now,
            queue_position=queue_pos,
            free_gpus=free_gpus,
            free_cpus=free_cpus,
            free_mem_gb=free_mem_gb,
        )
        raw_diag = RawSlurmDiagnostics(
            raw_state=public_job.state_explanation.raw_state,
            raw_reason=public_job.state_explanation.raw_reason,
            partition=raw_job.partition,
            nice=raw_job.nice,
            priority=raw_job.priority,
            reservation_name=raw_job.reservation_name,
        )
        return JobDetailResponse(
            job=public_job,
            raw_slurm=raw_diag,
            fairshare_explanation=public_job.fairshare_explanation,
            generated_at=now,
        )

    def get_onboarding_guide(self) -> OnboardingGuideResponse:
        default_node = self._config.nodes[0].node_id
        return OnboardingGuideResponse(
            estimated_seconds=60,
            steps=[
                OnboardingStep(
                    step=1,
                    title="Pair your browser in 10 seconds",
                    summary=(
                        "Run one command on any logged-in workstation to bind your browser "
                        "without passwords, unlocking My Jobs highlights and 1-click actions."
                    ),
                    command_example="lab auth web",
                ),
                OnboardingStep(
                    step=2,
                    title="Debug interactively or launch training",
                    summary=(
                        "Grab a short-TTL interactive GPU lease for debugging or submit a "
                        "batch job with automatic proportional CPU and RAM defaults."
                    ),
                    command_example=(
                        f"lab dev --node {default_node} --gpus 1 --time 1h  # or: "
                        f"lab run --gpus 1 --time 12h -- python train.py"
                    ),
                ),
                OnboardingStep(
                    step=3,
                    title="Coordinate politely with teammates",
                    summary=(
                        "Use Step Back if you are not in a rush, request a transparent Peer "
                        "Queue Swap for urgent deadlines, and watch your private 1-to-1 inbox."
                    ),
                    command_example="lab status",
                ),
            ],
        )

    # ------------------------------------------------------------------
    # Internal node aggregation helpers
    # ------------------------------------------------------------------

    def _build_node_view(self, node_cfg: NodeConfig, now: datetime) -> NodeStatusView:
        staleness_limit = self._config.policy.telemetry_staleness_seconds
        slurm_node: Optional[RawSlurmNode] = None
        raw_jobs: List[RawSlurmJob] = []
        raw_reservations: List[RawSlurmReservation] = []
        jobs_loaded = False
        try:
            slurm_node = self._slurm.get_node(node_cfg.node_id)
            raw_jobs = self._slurm.list_jobs(node_cfg.node_id)
            jobs_loaded = True
            raw_reservations = self._slurm.list_reservations(
                node_cfg.node_id, jobs=raw_jobs
            )
        except AdapterError:
            slurm_node = None

        try:
            telemetry = self._telemetry.get_node_telemetry(node_cfg.node_id)
        except AdapterError:
            telemetry = None

        # Fetch cached partition defaults BEFORE final staleness / health evaluation
        # so slow partition queries cannot leave expired telemetry reported as online/free.
        part_map = (
            fetch_node_partition_defaults(self._slurm, node_cfg)
            if slurm_node is not None
            else {}
        )
        (
            default_cpus_per_gpu,
            default_mem_gb_per_gpu,
            default_mem_gb_per_cpu,
        ) = resolve_partition_preview_defaults(node_cfg, part_map)

        check_now = max(now, self._clock())
        telemetry_age = None
        if telemetry is not None:
            if (
                telemetry.node_id != node_cfg.node_id
                or telemetry.sampled_at.utcoffset() is None
                or (telemetry.sampled_at - check_now).total_seconds()
                > _MAX_TELEMETRY_FUTURE_SKEW_SECONDS
            ):
                telemetry = None
            else:
                telemetry_age = max(
                    0.0, (check_now - telemetry.sampled_at).total_seconds()
                )
        is_stale = telemetry_age is None or telemetry_age > staleness_limit
        state = slurm_node.slurm_state.strip().lower() if slurm_node else ""
        health_note = None
        state_parts = set(state.split("+"))
        maintenance = (
            (state.endswith("$") and state[:-1] in _SCHEDULABLE_STATES)
            or (
                bool(state_parts & _MAINTENANCE_SLURM_FLAGS)
                and all(
                    part in _SCHEDULABLE_STATES
                    or part in _MAINTENANCE_SLURM_FLAGS
                    or part == "reserved"
                    for part in state_parts
                )
            )
        )
        if slurm_node is None or slurm_node.node_id != node_cfg.node_id:
            health, health_note = "offline", "Scheduler status unavailable."
        elif state.endswith("*") or state in _OFFLINE_SLURM_STATES:
            health, health_note = "offline", "Workstation unavailable to the scheduler."
        elif telemetry is None:
            health, health_note = "offline", "No valid telemetry snapshot available."
        elif is_stale:
            health, health_note = "stale", "Telemetry has exceeded its freshness limit."
        elif maintenance:
            health, health_note = "online", "Workstation in maintenance reservation. Resources are unavailable for general scheduling."
        elif state in _DRAINING_SLURM_STATES:
            health, health_note = "online", "Workstation draining. Existing jobs may continue."
        elif state in _SCHEDULABLE_STATES:
            health = "online"
        else:
            health, health_note = "unknown", "Scheduler availability has not been confirmed."

        # Translate active and upcoming scheduled reservations
        active_reservations = self._build_reservations(raw_reservations, now)
        upcoming_reservations = self._build_upcoming_reservations(raw_reservations, now)

        # Separate running jobs first so GPU slots & remaining capacity are resolved before translating wait reasons
        running_raw = [
            j for j in raw_jobs if normalize_slurm_state(j.raw_state) in _ALLOCATED_STATES
        ]

        # When scontrol show node AllocTRES is missing or malformed (without an
        # unresolved conflict), promote job-snapshot totals only when every
        # allocated job has verified allocation evidence covering sinfo CPUs.
        slurm_node = self._reconcile_node_allocation_from_jobs(
            slurm_node, running_raw, jobs_loaded=jobs_loaded
        )

        # Build GPU slot cards
        gpus = self._build_gpu_slots(
            node_cfg=node_cfg,
            health=health,
            slurm_node=slurm_node,
            telemetry=telemetry,
            running_jobs=running_raw,
            active_reservations=active_reservations,
        )

        # Compute summary counts strictly from resolved GPU slots
        free_gpus = sum(1 for g in gpus if g.state == "free")
        busy_gpus = sum(1 for g in gpus if g.state in {"busy_batch", "busy_dev"})
        reserved_gpus = sum(1 for g in gpus if g.state == "reserved")
        ext_occ_gpus = sum(1 for g in gpus if g.state == "externally_occupied")
        unavail_gpus = sum(1 for g in gpus if g.state in {"offline", "unknown"})

        # Remaining allocatable capacity for accurate `Resources` wait-reason explanations (online nodes only)
        if health == "online" and not maintenance and slurm_node is not None and slurm_node.allocation_data_known:
            ctx_free_gpus: Optional[int] = free_gpus
            ctx_free_cpus: Optional[int] = max(
                0, node_cfg.allocatable_cpus - slurm_node.cpus_allocated
            )
            ctx_free_mem_gb: Optional[float] = round(
                max(0.0, float(node_cfg.allocatable_mem_gb) - float(slurm_node.mem_allocated_gb)),
                1,
            )
        else:
            ctx_free_gpus = None
            ctx_free_cpus = None
            ctx_free_mem_gb = None

        _, running_views, queue_views = self._job_views(
            raw_jobs,
            now,
            free_gpus=ctx_free_gpus,
            free_cpus=ctx_free_cpus,
            free_mem_gb=ctx_free_mem_gb,
        )

        host_resources = HostResourceBreakdown(
            sampled_at=telemetry.sampled_at if telemetry else None,
            observed_cpu_pct=telemetry.cpu_observed_pct if telemetry else None,
            observed_mem_used_gb=telemetry.mem_observed_used_gb if telemetry else None,
            reserved_cpus=(
                slurm_node.cpus_allocated
                if slurm_node is not None and not slurm_node.allocation_conflict
                else None
            ),
            reserved_mem_gb=(
                slurm_node.mem_allocated_gb
                if slurm_node is not None and slurm_node.allocation_data_known
                else None
            ),
            allocatable_cpus=node_cfg.allocatable_cpus,
            allocatable_mem_gb=float(node_cfg.allocatable_mem_gb),
            total_cpus=node_cfg.total_cpus,
            total_mem_gb=float(node_cfg.total_mem_gb),
        )

        presets = []
        if health == "online" and state in _SCHEDULABLE_STATES:
            presets = self._build_debug_presets(node_cfg)

        os_reserved_cpus = (
            slurm_node.os_reserved_cpus
            if slurm_node is not None and slurm_node.os_reserved_cpus is not None
            else node_cfg.os_reserved_cpus
        )
        os_reserved_cpu_cores = (
            list(slurm_node.os_reserved_cpu_cores)
            if slurm_node is not None and slurm_node.os_reserved_cpu_cores
            else []
        )
        os_reserved_mem_gb = (
            slurm_node.os_reserved_mem_gb
            if slurm_node is not None and slurm_node.os_reserved_mem_gb is not None
            else node_cfg.os_reserved_mem_gb
        )
        cpu_part_max_cpus = (
            slurm_node.cpu_partition_max_cpus
            if slurm_node is not None and slurm_node.cpu_partition_max_cpus is not None
            else node_cfg.resolved_cpu_partition_max_cpus
        )
        cpu_part_max_mem_gb = (
            slurm_node.cpu_partition_max_mem_gb
            if slurm_node is not None and slurm_node.cpu_partition_max_mem_gb is not None
            else node_cfg.resolved_cpu_partition_max_mem_gb
        )

        resolved_slurm_node = slurm_node.slurm_node if slurm_node is not None else None
        resolved_hostname = node_cfg.hostname or resolved_slurm_node

        return NodeStatusView(
            node_id=node_cfg.node_id,
            display_name=node_cfg.display_name,
            hostname=resolved_hostname,
            slurm_node=resolved_slurm_node,
            gpu_model=node_cfg.gpu_model,
            gpu_count=node_cfg.gpu_count,
            gpu_vram_gb=node_cfg.gpu_vram_gb,
            slurm_version=node_cfg.slurm_version,
            reservation_scope=node_cfg.reservation_scope,
            health=health,  # type: ignore[arg-type]
            health_note=health_note,
            telemetry_sampled_at=telemetry.sampled_at if telemetry else None,
            telemetry_age_seconds=int(telemetry_age) if telemetry_age is not None else None,
            is_stale=is_stale,
            staleness_threshold_seconds=staleness_limit,
            free_gpu_count=free_gpus,
            busy_gpu_count=busy_gpus,
            reserved_gpu_count=reserved_gpus,
            externally_occupied_gpu_count=ext_occ_gpus,
            unavailable_gpu_count=unavail_gpus,
            cpus_total=node_cfg.total_cpus,
            allocatable_cpus=node_cfg.allocatable_cpus,
            os_reserved_cpus=os_reserved_cpus,
            os_reserved_cpu_cores=os_reserved_cpu_cores,
            mem_total_gb=float(node_cfg.total_mem_gb),
            allocatable_mem_gb=float(node_cfg.allocatable_mem_gb),
            os_reserved_mem_gb=float(os_reserved_mem_gb),
            mem_observed_used_gb=(
                round(float(telemetry.mem_observed_used_gb), 2)
                if telemetry is not None and not is_stale
                else None
            ),
            default_cpus_per_gpu=default_cpus_per_gpu,
            default_mem_gb_per_gpu=default_mem_gb_per_gpu,
            default_mem_gb_per_cpu=default_mem_gb_per_cpu,
            cpu_partition=node_cfg.cpu_partition,
            cpu_partition_max_cpus=cpu_part_max_cpus,
            cpu_partition_max_mem_gb=float(cpu_part_max_mem_gb),
            cpu_partition_max_walltime_minutes=node_cfg.cpu_partition_max_walltime_minutes,
            dev_qos_max_walltime_minutes=self._config.policy.dev_qos_max_walltime_minutes,
            host_resources=host_resources,
            gpus=gpus,
            active_reservations=active_reservations,
            upcoming_reservations=upcoming_reservations,
            running_jobs=running_views,
            queue=queue_views,
            debug_command_presets=presets,
        )

    def _build_gpu_slots(
        self,
        *,
        node_cfg: NodeConfig,
        health: str,
        slurm_node: Optional[RawSlurmNode],
        telemetry: Optional[RawNodeTelemetry],
        running_jobs: List[RawSlurmJob],
        active_reservations: List[ReservationView],
    ) -> List[GpuSlotView]:
        samples: Dict[int, Optional[RawGpuTelemetry]] = {}
        for sample in telemetry.gpus if telemetry else []:
            # Duplicate indices cannot identify a physical device reliably.
            samples[sample.index] = None if sample.index in samples else sample

        count = node_cfg.gpu_count
        jobs: Dict[int, Optional[RawSlurmJob]] = {}
        reservations: Dict[int, Optional[ReservationView]] = {}
        uncertain = (
            slurm_node is None
            or not slurm_node.allocation_data_known
            or slurm_node.slurm_state.strip().lower() not in _SCHEDULABLE_STATES
            or slurm_node.gpus_total != count
            or slurm_node.gpus_allocated != sum(job.gpu_count for job in running_jobs)
        )
        for job in running_jobs:
            indices = set(job.allocated_gpu_indices)
            if len(indices) != job.gpu_count or len(indices) != len(job.allocated_gpu_indices):
                uncertain = True
            for index in indices:
                if not 0 <= index < count or index in jobs:
                    uncertain = True
                    jobs[index] = None
                else:
                    jobs[index] = job
        for res in active_reservations:
            indices = range(count) if res.whole_node else res.gpu_indices
            if not res.whole_node and (
                node_cfg.reservation_scope == "whole_node_only"
                or len(indices) != len(set(indices))
                or len(set(indices)) != res.gpu_count
            ):
                uncertain = True
            for index in indices:
                if not 0 <= index < count or index in reservations:
                    uncertain = True
                    reservations[index] = None
                else:
                    reservations[index] = res

        slots = []
        for index in range(count):
            gpu = samples.get(index)
            observed = self._to_observed_gpu(gpu, telemetry.sampled_at) if gpu and telemetry else None
            slot = GpuSlotView(
                index=index, model=gpu.model if gpu else node_cfg.gpu_model,
                vram_total_gb=node_cfg.gpu_vram_gb, state="unknown",
                observed_usage=observed, sampled_at=observed.sampled_at if observed else None,
            )
            slots.append(slot)
            if health != "online":
                slot.state = "offline" if health == "offline" else "unknown"
                continue

            job = jobs.get(index)
            res = reservations.get(index)
            if res:
                slot.state = "reserved"
                slot.owner = res.owners[0] if res.owners else None
                slot.reservation_name = res.reservation_name
                slot.reservation = GpuReservationRef(
                    reservation_name=res.reservation_name, reserved_until=res.end_time,
                    owners=res.owners, reason=res.reason,
                )
            if job:
                slot.state = "busy_dev" if job.lease_id or job.qos == "dev" else "busy_batch"
                slot.owner = self._identity.resolve(node_cfg.node_id, job.local_username)
                slot.job_id = job.job_id
                slot.qos = job.qos
                slot.enforceable_limit = job.enforced_limit
                if res is None:
                    slot.reservation_name = job.reservation_name
                    slot.reservation = GpuReservationRef(
                        job_id=job.job_id, qos=job.qos, owners=[slot.owner],
                        reservation_name=job.reservation_name,
                    )
                if gpu and gpu.suspected_low_compute_minutes >= self._config.policy.idle_squatting_window_minutes:
                    slot.attention_flag = "low_compute"
                    slot.attention_label = f"Low compute ({gpu.suspected_low_compute_minutes}m)"
            if gpu and gpu.unmanaged_pids:
                if job is None:
                    slot.state = "externally_occupied"
                slot.attention_flag = "externally_occupied"
                slot.attention_label = "Externally occupied (unmanaged GPU process)"
            elif not job and not res and gpu and not gpu.active_pids and not uncertain:
                slot.state = "free"
        return slots

    def _to_reservation_view(
        self, res: RawSlurmReservation, now: datetime
    ) -> ReservationView:
        now_utc = _ensure_utc(now)
        res_start = _ensure_utc(res.start_time)
        res_end = _ensure_utc(res.end_time)
        owners = [
            self._identity.resolve(res.node_id, local_name)
            for local_name in res.local_usernames
        ]
        remaining_minutes = max(0, int((res_end - now_utc).total_seconds() // 60))
        return ReservationView(
            reservation_name=res.reservation_name,
            node_id=res.node_id,
            owners=owners,
            gpu_count=res.gpu_count,
            gpu_indices=list(res.gpu_indices),
            whole_node=res.whole_node,
            start_time=res_start,
            end_time=res_end,
            remaining_minutes=remaining_minutes,
            non_preemptive="IGNORE_JOBS" in res.flags,
            reason=res.reason,
        )

    def _build_reservations(
        self, raw_reservations: List[RawSlurmReservation], now: datetime
    ) -> List[ReservationView]:
        now_utc = _ensure_utc(now)
        active: List[ReservationView] = []
        for res in raw_reservations:
            res_start = _ensure_utc(res.start_time)
            res_end = _ensure_utc(res.end_time)
            if not res_start <= now_utc < res_end:
                continue
            active.append(self._to_reservation_view(res, now_utc))
        return active

    def _build_upcoming_reservations(
        self, raw_reservations: List[RawSlurmReservation], now: datetime
    ) -> List[ReservationView]:
        now_utc = _ensure_utc(now)
        upcoming: List[ReservationView] = []
        for res in raw_reservations:
            res_start = _ensure_utc(res.start_time)
            res_end = _ensure_utc(res.end_time)
            if res_start > now_utc and res_end > res_start:
                upcoming.append(self._to_reservation_view(res, now_utc))
        upcoming.sort(key=lambda item: (item.start_time, item.reservation_name))
        return upcoming

    @staticmethod
    def _reconcile_node_allocation_from_jobs(
        slurm_node: Optional[RawSlurmNode],
        running_raw: List[RawSlurmJob],
        *,
        jobs_loaded: bool,
    ) -> Optional[RawSlurmNode]:
        """Promote unknown node allocation only when the job snapshot credibly explains sinfo CPUs.

        Never overrides an unresolved adapter conflict (e.g. unparseable ``sinfo``
        CPU count or positive ``scontrol`` allocation disagreeing with ``sinfo``).
        Allocated jobs must carry verified ``enforced_limit`` allocation evidence
        (and verified GPU indices when GPUs are allocated) rather than request or
        placeholder values.
        """
        if (
            slurm_node is None
            or slurm_node.allocation_data_known
            or slurm_node.allocation_conflict
            or not jobs_loaded
        ):
            return slurm_node
        if slurm_node.cpus_allocated == 0:
            if running_raw:
                return slurm_node
            return slurm_node.model_copy(
                update={
                    "gpus_allocated": 0,
                    "mem_allocated_gb": 0.0,
                    "allocation_data_known": True,
                }
            )
        if not running_raw:
            return slurm_node

        snapshot_cpus = 0
        snapshot_gpus = 0
        snapshot_mem_gb = 0.0
        for job in running_raw:
            limit = job.enforced_limit
            if (
                limit is None
                or limit.cpus is None
                or limit.cpus <= 0
                or limit.mem_gb is None
                or limit.mem_gb <= 0.0
            ):
                return slurm_node
            if limit.gpu_count > 0:
                indices = set(job.allocated_gpu_indices)
                if (
                    len(indices) != limit.gpu_count
                    or len(indices) != len(job.allocated_gpu_indices)
                ):
                    return slurm_node
            snapshot_cpus += int(limit.cpus)
            snapshot_gpus += int(limit.gpu_count)
            snapshot_mem_gb += float(limit.mem_gb)

        if snapshot_cpus < slurm_node.cpus_allocated:
            return slurm_node
        return slurm_node.model_copy(
            update={
                "gpus_allocated": snapshot_gpus,
                "mem_allocated_gb": round(snapshot_mem_gb, 2),
                "allocation_data_known": True,
            }
        )

    @staticmethod
    def _revalidate_node_freshness(
        view: NodeStatusView, check_now: datetime
    ) -> NodeStatusView:
        """Re-check telemetry age after fleet-wide queries so expired samples never report free."""
        if view.health != "online" or view.telemetry_sampled_at is None:
            return view
        age = max(0.0, (check_now - view.telemetry_sampled_at).total_seconds())
        if age <= view.staleness_threshold_seconds:
            return view
        stale_gpus = [
            GpuSlotView(
                index=g.index,
                model=g.model,
                vram_total_gb=g.vram_total_gb,
                state="unknown",
                observed_usage=g.observed_usage,
                sampled_at=g.sampled_at,
            )
            for g in view.gpus
        ]
        return view.model_copy(
            update={
                "health": "stale",
                "health_note": "Telemetry has exceeded its freshness limit.",
                "telemetry_age_seconds": int(age),
                "is_stale": True,
                "free_gpu_count": 0,
                "busy_gpu_count": 0,
                "reserved_gpu_count": 0,
                "externally_occupied_gpu_count": 0,
                "unavailable_gpu_count": len(stale_gpus),
                "mem_observed_used_gb": None,
                "gpus": stale_gpus,
                "debug_command_presets": [],
            }
        )

    def _estimate_node_free_capacity(
        self, node_cfg: NodeConfig, raw_jobs: List[RawSlurmJob]
    ) -> Tuple[Optional[int], Optional[int], Optional[float]]:
        """Best-effort remaining GPU/CPU/RAM estimate for queue/job detail translation."""
        try:
            slurm_node = self._slurm.get_node(node_cfg.node_id)
        except AdapterError:
            return None, None, None
        state = slurm_node.slurm_state.strip().lower()
        if state.endswith("*") or state in _OFFLINE_SLURM_STATES or state not in _SCHEDULABLE_STATES:
            return None, None, None
        running_raw = [
            j for j in raw_jobs if normalize_slurm_state(j.raw_state) in _ALLOCATED_STATES
        ]
        slurm_node = self._reconcile_node_allocation_from_jobs(
            slurm_node, running_raw, jobs_loaded=True
        )
        if slurm_node is None or not slurm_node.allocation_data_known:
            return None, None, None
        allocated_gpus = max(
            slurm_node.gpus_allocated, sum(j.gpu_count for j in running_raw)
        )
        mem_allocated = float(slurm_node.mem_allocated_gb)
        free_gpus = max(0, node_cfg.gpu_count - allocated_gpus)
        free_cpus = max(0, node_cfg.allocatable_cpus - slurm_node.cpus_allocated)
        free_mem_gb = round(
            max(0.0, float(node_cfg.allocatable_mem_gb) - mem_allocated),
            1,
        )
        return free_gpus, free_cpus, free_mem_gb

    def _job_views(
        self,
        raw_jobs: List[RawSlurmJob],
        now: datetime,
        *,
        free_gpus: Optional[int] = None,
        free_cpus: Optional[int] = None,
        free_mem_gb: Optional[float] = None,
    ) -> Tuple[List[RawSlurmJob], List[PublicJobView], List[PublicJobView]]:
        running_raw = [
            j for j in raw_jobs if normalize_slurm_state(j.raw_state) in _ALLOCATED_STATES
        ]
        pending_raw = self._sort_pending_jobs(raw_jobs)
        rank_by_id = pending_pool_ranks(raw_jobs)

        running_views = [self._to_public_job(j, now) for j in running_raw]
        queue_views = [
            self._to_public_job(
                j,
                now,
                queue_position=rank_by_id.get(j.job_id),
                free_gpus=free_gpus,
                free_cpus=free_cpus,
                free_mem_gb=free_mem_gb,
            )
            for j in pending_raw
        ]

        return running_raw, running_views, queue_views

    def _sort_pending_jobs(self, jobs: List[RawSlurmJob]) -> List[RawSlurmJob]:
        pending = [j for j in jobs if normalize_slurm_state(j.raw_state) == "pending"]
        return sorted(
            pending,
            key=lambda j: (-j.priority, j.nice, j.submitted_at, j.job_id),
        )

    def _to_public_job(
        self,
        raw: RawSlurmJob,
        now: datetime,
        *,
        queue_position: Optional[int] = None,
        free_gpus: Optional[int] = None,
        free_cpus: Optional[int] = None,
        free_mem_gb: Optional[float] = None,
    ) -> PublicJobView:
        owner = self._identity.resolve(raw.node_id, raw.local_username)
        normalized = normalize_slurm_state(raw.raw_state)
        estimated_window = _format_estimated_window(now, raw.estimated_start_at)
        yield_rec = (
            self._store.get_yield_override(raw.node_id, raw.job_id)
            if self._store is not None
            else None
        )
        voluntary_yield_active = (
            yield_rec.active if yield_rec is not None else raw.voluntary_yield_active
        )
        swap_rec = (
            self._store.get_swap_applied_offset(raw.node_id, raw.job_id)
            if self._store is not None
            else None
        )
        swap_consent_tag = (
            swap_rec.consent_tag
            if swap_rec is not None and swap_rec.consent_tag
            else raw.swap_consent_tag
        )
        explanation = translate_job_state(
            raw.raw_state,
            raw.raw_reason,
            qos=raw.qos,
            gpu_count=raw.gpu_count,
            is_cpu_only=(raw.gpu_count == 0),
            requested_cpus=raw.cpus,
            requested_mem_gb=raw.mem_gb,
            free_gpus=free_gpus,
            free_cpus=free_cpus,
            free_mem_gb=free_mem_gb,
            voluntary_yield_active=voluntary_yield_active,
            estimated_start_window=estimated_window,
        )

        remaining_minutes: Optional[int] = None
        if normalized in {"running", "completing"}:
            remaining_minutes = max(0, raw.walltime_limit_minutes - raw.elapsed_minutes)

        badges: List[str] = []
        if raw.lease_id:
            badges.append("Interactive Lease")
        elif raw.qos == "dev":
            badges.append("Interactive dev")
        elif raw.qos == "priority":
            badges.append("Admin priority")
        if raw.reservation_name:
            badges.append(f"Reservation: {raw.reservation_name}")
        if swap_consent_tag:
            badges.append(swap_consent_tag)
        if voluntary_yield_active:
            badges.append("Stepped back")
        yield_resume_rec = (
            self._store.get_yield_resume_override(raw.node_id, raw.job_id)
            if self._store is not None
            else None
        )
        if (
            yield_resume_rec is not None
            and yield_resume_rec.active
            and normalized == "pending"
        ):
            badges.append("Yielded & re-queued")

        fairshare_explanation: Optional[str] = None
        if self._fairshare_service is not None:
            fairshare_explanation = self._fairshare_service.explain_job_priority(
                raw, now=now
            )

        return PublicJobView(
            job_id=raw.job_id,
            node_id=raw.node_id,
            owner=owner,
            state=normalized,
            qos=raw.qos,
            partition=raw.partition,
            is_cpu_only=(raw.gpu_count == 0),
            gpu_count=raw.gpu_count,
            allocated_gpu_indices=list(raw.allocated_gpu_indices),
            allocated_cpu_cores=(
                list(raw.allocated_cpu_cores)
                if normalized in _ALLOCATED_STATES
                else []
            ),
            mem_observed_used_gb=(
                raw.mem_observed_used_gb
                if normalized in _ALLOCATED_STATES
                else None
            ),
            requested_cpus=raw.cpus,
            requested_mem_gb=raw.mem_gb,
            enforceable_limit=raw.enforced_limit if normalized in _ALLOCATED_STATES else None,
            walltime_limit_minutes=raw.walltime_limit_minutes,
            elapsed_minutes=raw.elapsed_minutes,
            remaining_minutes=remaining_minutes,
            submitted_at=raw.submitted_at,
            started_at=raw.started_at,
            estimated_start_at=raw.estimated_start_at,
            queue_position=queue_position,
            reservation_name=raw.reservation_name,
            state_explanation=explanation,
            fairshare_explanation=fairshare_explanation,
            badges=badges,
        )

    @staticmethod
    def _to_observed_gpu(
        gpu_tel: RawGpuTelemetry, sampled_at: datetime
    ) -> ObservedGpuUsage:
        return ObservedGpuUsage(
            compute_utilization_pct=gpu_tel.compute_utilization_pct,
            memory_controller_pct=gpu_tel.memory_controller_pct,
            vram_used_gb=gpu_tel.vram_used_gb,
            vram_total_gb=gpu_tel.vram_total_gb,
            power_watts=gpu_tel.power_watts,
            power_limit_watts=gpu_tel.power_limit_watts,
            temperature_c=gpu_tel.temperature_c,
            sampled_at=sampled_at,
        )

    def _build_debug_presets(self, node_cfg: NodeConfig) -> List[DebugCommandPreset]:
        max_dev = self._config.policy.dev_qos_max_walltime_minutes
        presets: List[DebugCommandPreset] = []
        for label, minutes, slurm_time in _DEBUG_PRESETS:
            if minutes > max_dev:
                continue
            presets.append(
                DebugCommandPreset(
                    label=label,
                    duration_minutes=minutes,
                    lab_command=f"lab dev --node {node_cfg.node_id} --gpus 1 --time {label}",
                    slurm_command=(
                        f"srun --partition={node_cfg.partition} --qos=dev "
                        f"--gpus=1 --time={slurm_time} --pty bash"
                    ),
                )
            )
        return presets
