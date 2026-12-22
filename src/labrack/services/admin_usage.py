"""Administrator-only batch resource usage aggregation & governance grading service."""

from __future__ import annotations

import logging
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

from labrack.adapters.ports import AdapterError, SlurmAdapter
from labrack.adapters.slurm_route2 import is_interactive_accounting_job
from labrack.config import HelperConfig, NodeConfig
from labrack.identity import IdentityResolver
from labrack.models import RawAccountingJob
from labrack.schemas.admin_usage import (
    AdminUsageJobDetail,
    AdminUsageSummaryResponse,
    AdminUsageThresholds,
    AdminUsageUserDetailResponse,
    AdminUsageUserSummary,
    UsageGrade,
    UsageWindowDays,
    UsageWorkloadFilter,
)
from labrack.store import JobGpuMetricsRecord, OperationalStore

ClockFn = Callable[[], datetime]
logger = logging.getLogger(__name__)

_MIN_QUALIFYING_ELAPSED_SECONDS = 60
_GRADE_SORT_ORDER: Dict[UsageGrade, int] = {
    "red": 0,
    "amber": 1,
    "green": 2,
    "gray": 3,
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class AdminUsageNotFoundError(LookupError):
    """Raised when a requested user_id is unknown and has no accounting history."""


@dataclass(frozen=True)
class JobEfficiencyMetrics:
    """Shared per-job walltime, GPU/VRAM, CPU, and MaxRSS efficiency metrics."""

    gpu_model: Optional[str]
    walltime_fill_pct: Optional[float]
    is_severe_over_request: bool
    avg_gpu_util_pct: Optional[float]
    active_gpu_ratio_pct: Optional[float]
    avg_vram_used_gb: Optional[float]
    vram_total_gb: Optional[float]
    avg_vram_pct: Optional[float]
    avg_cpu_util_pct: Optional[float]
    effective_cpu_cores: Optional[float]
    max_rss_gb: Optional[float]
    valid_gpu_metrics: Optional[JobGpuMetricsRecord]


def compute_job_efficiency_metrics(
    *,
    state: str,
    is_interactive: bool,
    gpu_count: int,
    cpus_allocated: int,
    timelimit_minutes: Optional[int],
    elapsed_seconds: int,
    total_cpu_seconds: Optional[float],
    max_rss_gb: Optional[float],
    node_gpu_model: Optional[str],
    gpu_metrics: Optional[JobGpuMetricsRecord],
    over_req_min_walltime_hours: float,
    over_req_max_fill_pct: float,
) -> JobEfficiencyMetrics:
    """Compute canonical per-job efficiency metrics shared by /admin/usage and /my/history.

    Rules:
    - ``is_severe_over_request`` requires COMPLETED state, non-interactive workload,
      ``elapsed_seconds >= 60``, ``timelimit >= over_req_min_walltime_hours``, and
      raw unrounded fill ``< over_req_max_fill_pct``.
    - GPU metric fields are strictly ``None`` for CPU-only jobs or pre-rollout GPU
      jobs without ``job_gpu_metrics`` samples.
    - CPU/RSS fields are strictly ``None`` when step accounting data is unavailable.
    """
    raw_fill_pct: Optional[float] = None
    walltime_fill_pct: Optional[float] = None
    if timelimit_minutes is not None and timelimit_minutes > 0:
        raw_fill_pct = (elapsed_seconds / (timelimit_minutes * 60.0)) * 100.0
        walltime_fill_pct = round(raw_fill_pct, 1)

    is_completed = state.strip().upper().startswith("COMPLETED")
    is_severe_over_request = bool(
        is_completed
        and not is_interactive
        and elapsed_seconds >= _MIN_QUALIFYING_ELAPSED_SECONDS
        and timelimit_minutes is not None
        and timelimit_minutes >= over_req_min_walltime_hours * 60.0
        and raw_fill_pct is not None
        and raw_fill_pct < over_req_max_fill_pct
    )

    gpu_model: Optional[str] = None
    avg_gpu_util_pct: Optional[float] = None
    active_gpu_ratio_pct: Optional[float] = None
    avg_vram_used_gb: Optional[float] = None
    vram_total_gb: Optional[float] = None
    avg_vram_pct: Optional[float] = None
    valid_metrics: Optional[JobGpuMetricsRecord] = None

    if gpu_count > 0 and gpu_metrics is not None and gpu_metrics.sample_count > 0:
        valid_metrics = gpu_metrics
        gpu_model = node_gpu_model
        samples = float(gpu_metrics.sample_count)
        avg_gpu_util_pct = round(gpu_metrics.util_sum / samples, 1)
        active_gpu_ratio_pct = round(
            (float(gpu_metrics.active_samples) / samples) * 100.0, 1
        )
        avg_vram_used_gb = round(gpu_metrics.vram_sum_gb / samples, 1)
        if gpu_metrics.vram_total_gb > 0.0:
            vram_total_gb = round(gpu_metrics.vram_total_gb, 1)
            avg_vram_pct = round(
                (gpu_metrics.vram_sum_gb / (samples * gpu_metrics.vram_total_gb))
                * 100.0,
                1,
            )

    avg_cpu_util_pct: Optional[float] = None
    effective_cpu_cores: Optional[float] = None
    if (
        total_cpu_seconds is not None
        and cpus_allocated > 0
        and elapsed_seconds > 0
    ):
        effective_cpu_cores = round(total_cpu_seconds / elapsed_seconds, 1)
        avg_cpu_util_pct = round(
            (total_cpu_seconds / (cpus_allocated * elapsed_seconds)) * 100.0,
            1,
        )

    resolved_max_rss_gb = (
        round(max_rss_gb, 1)
        if max_rss_gb is not None and max_rss_gb > 0
        else None
    )

    return JobEfficiencyMetrics(
        gpu_model=gpu_model,
        walltime_fill_pct=walltime_fill_pct,
        is_severe_over_request=is_severe_over_request,
        avg_gpu_util_pct=avg_gpu_util_pct,
        active_gpu_ratio_pct=active_gpu_ratio_pct,
        avg_vram_used_gb=avg_vram_used_gb,
        vram_total_gb=vram_total_gb,
        avg_vram_pct=avg_vram_pct,
        avg_cpu_util_pct=avg_cpu_util_pct,
        effective_cpu_cores=effective_cpu_cores,
        max_rss_gb=resolved_max_rss_gb,
        valid_gpu_metrics=valid_metrics,
    )


@dataclass
class _EvaluatedJob:
    user_id: str
    display_name: str
    detail: AdminUsageJobDetail
    gpu_hours: float
    cpu_core_hours: float
    elapsed_seconds: int
    total_cpu_seconds: Optional[float]
    gpu_metrics: Optional[JobGpuMetricsRecord]


class AdminUsageService:
    """Aggregates multi-node non-`-X` sacct accounting with SQLite job_gpu_metrics.

    Read-only governance observability:
    - Excludes interactive workloads (Interactive Leases, qos=dev, srun/salloc).
    - Includes only batch GPU/CPU jobs with Elapsed >= 60s.
    - Fails soft per node: unreachable nodes are recorded in unavailable_node_ids.
    - Never fabricates zero GPU metrics for pre-rollout jobs without NVML samples.
    """

    def __init__(
        self,
        *,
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

    def get_thresholds(self) -> AdminUsageThresholds:
        p = self._config.policy
        return AdminUsageThresholds(
            min_sample_jobs=p.usage_min_sample_jobs,
            gpu_util_healthy_pct=p.usage_gpu_util_healthy_pct,
            gpu_util_watch_pct=p.usage_gpu_util_watch_pct,
            over_req_healthy_pct=p.usage_over_req_healthy_pct,
            over_req_watch_pct=p.usage_over_req_watch_pct,
            over_req_min_walltime_hours=p.usage_over_req_min_walltime_hours,
            over_req_max_fill_pct=p.usage_over_req_max_fill_pct,
        )

    def get_usage_summary(
        self,
        *,
        days: UsageWindowDays = 14,
        workload: UsageWorkloadFilter = "all",
    ) -> AdminUsageSummaryResponse:
        now = self._clock()
        thresholds = self.get_thresholds()
        grouped, unavailable_nodes = self._collect_evaluated_jobs(
            now=now, days=days, workload=workload, thresholds=thresholds
        )

        summaries: List[AdminUsageUserSummary] = []
        for user_id, items in grouped.items():
            display_name = items[0].display_name
            summaries.append(
                self._summarize_user(
                    user_id=user_id,
                    display_name=display_name,
                    items=items,
                    thresholds=thresholds,
                )
            )

        summaries.sort(
            key=lambda u: (
                _GRADE_SORT_ORDER[u.grade],
                -u.gpu_hours,
                -u.cpu_core_hours,
                u.user_id,
            )
        )

        return AdminUsageSummaryResponse(
            generated_at=now,
            window_days=days,
            workload=workload,
            thresholds=thresholds,
            unavailable_node_ids=unavailable_nodes,
            users=summaries,
        )

    def get_user_usage_detail(
        self,
        user_id: str,
        *,
        days: UsageWindowDays = 14,
        workload: UsageWorkloadFilter = "all",
    ) -> AdminUsageUserDetailResponse:
        now = self._clock()
        thresholds = self.get_thresholds()
        grouped, unavailable_nodes = self._collect_evaluated_jobs(
            now=now, days=days, workload=workload, thresholds=thresholds
        )

        items = grouped.get(user_id)
        if items is None:
            known_user = self._identity.get_user(user_id)
            if known_user is None:
                raise AdminUsageNotFoundError(
                    f"No usage records found for user '{user_id}'"
                )
            display_name = known_user.display_name
            items = []
        else:
            display_name = items[0].display_name

        summary = self._summarize_user(
            user_id=user_id,
            display_name=display_name,
            items=items,
            thresholds=thresholds,
        )
        sorted_items = sorted(
            items,
            key=lambda it: (
                it.detail.started_at
                or it.detail.ended_at
                or datetime.min.replace(tzinfo=timezone.utc),
                it.detail.node_id,
                it.detail.job_id,
            ),
            reverse=True,
        )

        return AdminUsageUserDetailResponse(
            generated_at=now,
            window_days=days,
            workload=workload,
            unavailable_node_ids=unavailable_nodes,
            summary=summary,
            jobs=[it.detail for it in sorted_items],
        )

    # ------------------------------------------------------------------
    # Internal collection & aggregation helpers
    # ------------------------------------------------------------------

    def _collect_evaluated_jobs(
        self,
        *,
        now: datetime,
        days: UsageWindowDays,
        workload: UsageWorkloadFilter,
        thresholds: AdminUsageThresholds,
    ) -> Tuple[Dict[str, List[_EvaluatedJob]], List[str]]:
        since = now - timedelta(days=int(days))
        metrics_map = self._store.list_job_gpu_metrics()
        grouped: Dict[str, List[_EvaluatedJob]] = {}
        unavailable_nodes: List[str] = []

        for node_cfg in self._config.nodes:
            try:
                raw_jobs = self._slurm.list_accounting_jobs(
                    node_cfg.node_id, since=since
                )
            except AdapterError as exc:
                logger.warning(
                    "Admin usage query failed for node %s (fail-soft): %s",
                    node_cfg.node_id,
                    exc,
                )
                unavailable_nodes.append(node_cfg.node_id)
                continue

            for raw in raw_jobs:
                evaluated = self._evaluate_raw_job(
                    raw=raw,
                    node_cfg=node_cfg,
                    workload_filter=workload,
                    thresholds=thresholds,
                    metrics=metrics_map.get((node_cfg.node_id, raw.job_id)),
                )
                if evaluated is None:
                    continue
                grouped.setdefault(evaluated.user_id, []).append(evaluated)

        return grouped, unavailable_nodes

    def _evaluate_raw_job(
        self,
        *,
        raw: RawAccountingJob,
        node_cfg: NodeConfig,
        workload_filter: UsageWorkloadFilter,
        thresholds: AdminUsageThresholds,
        metrics: Optional[JobGpuMetricsRecord],
    ) -> Optional[_EvaluatedJob]:
        if raw.is_interactive or is_interactive_accounting_job(
            qos=raw.qos,
            job_name=raw.job_name,
            comment=raw.comment,
            submit_line=raw.submit_line,
        ):
            return None
        if raw.elapsed_seconds < _MIN_QUALIFYING_ELAPSED_SECONDS:
            return None

        workload_type = "gpu" if raw.gpu_count > 0 else "cpu"
        if workload_filter != "all" and workload_type != workload_filter:
            return None

        owner = self._identity.resolve(node_cfg.node_id, raw.local_username)
        elapsed_minutes = round(raw.elapsed_seconds / 60.0, 1)
        gpu_hours = (raw.gpu_count * raw.elapsed_seconds) / 3600.0
        cpu_core_hours = (raw.cpus_allocated * raw.elapsed_seconds) / 3600.0

        eff = compute_job_efficiency_metrics(
            state=raw.state,
            is_interactive=False,
            gpu_count=raw.gpu_count,
            cpus_allocated=raw.cpus_allocated,
            timelimit_minutes=raw.timelimit_minutes,
            elapsed_seconds=raw.elapsed_seconds,
            total_cpu_seconds=raw.total_cpu_seconds,
            max_rss_gb=raw.max_rss_gb,
            node_gpu_model=node_cfg.gpu_model,
            gpu_metrics=metrics,
            over_req_min_walltime_hours=thresholds.over_req_min_walltime_hours,
            over_req_max_fill_pct=thresholds.over_req_max_fill_pct,
        )

        detail = AdminUsageJobDetail(
            node_id=node_cfg.node_id,
            job_id=raw.job_id,
            workload_type=workload_type,
            partition=raw.partition,
            qos=raw.qos,
            state=raw.state,
            gpu_count=raw.gpu_count,
            gpu_model=eff.gpu_model,
            cpus_allocated=raw.cpus_allocated,
            timelimit_minutes=raw.timelimit_minutes,
            elapsed_minutes=elapsed_minutes,
            walltime_fill_pct=eff.walltime_fill_pct,
            is_severe_over_request=eff.is_severe_over_request,
            avg_gpu_util_pct=eff.avg_gpu_util_pct,
            active_gpu_ratio_pct=eff.active_gpu_ratio_pct,
            avg_vram_used_gb=eff.avg_vram_used_gb,
            vram_total_gb=eff.vram_total_gb,
            avg_vram_pct=eff.avg_vram_pct,
            avg_cpu_util_pct=eff.avg_cpu_util_pct,
            effective_cpu_cores=eff.effective_cpu_cores,
            max_rss_gb=eff.max_rss_gb,
            submit_line=raw.submit_line,
            started_at=raw.started_at,
            ended_at=raw.ended_at,
        )

        return _EvaluatedJob(
            user_id=owner.user_id,
            display_name=owner.display_name,
            detail=detail,
            gpu_hours=gpu_hours,
            cpu_core_hours=cpu_core_hours,
            elapsed_seconds=raw.elapsed_seconds,
            total_cpu_seconds=raw.total_cpu_seconds,
            gpu_metrics=eff.valid_gpu_metrics,
        )

    def _summarize_user(
        self,
        *,
        user_id: str,
        display_name: str,
        items: List[_EvaluatedJob],
        thresholds: AdminUsageThresholds,
    ) -> AdminUsageUserSummary:
        qualifying_job_count = len(items)
        gpu_job_count = sum(1 for it in items if it.detail.workload_type == "gpu")
        cpu_job_count = sum(1 for it in items if it.detail.workload_type == "cpu")
        completed_items = [
            it for it in items if it.detail.state.strip().upper().startswith("COMPLETED")
        ]
        completed_job_count = len(completed_items)

        gpu_hours = round(sum(it.gpu_hours for it in items), 1)
        cpu_core_hours = round(sum(it.cpu_core_hours for it in items), 1)

        # Sample-weighted GPU aggregates across GPU jobs with NVML accumulator rows.
        gpu_metric_items = [it for it in items if it.gpu_metrics is not None]
        gpu_metrics_job_count = len(gpu_metric_items)
        avg_gpu_util_pct: Optional[float] = None
        active_gpu_ratio_pct: Optional[float] = None
        avg_vram_pct: Optional[float] = None
        if gpu_metric_items:
            total_samples = sum(it.gpu_metrics.sample_count for it in gpu_metric_items if it.gpu_metrics)
            if total_samples > 0:
                total_util_sum = sum(
                    it.gpu_metrics.util_sum for it in gpu_metric_items if it.gpu_metrics
                )
                total_active_samples = sum(
                    it.gpu_metrics.active_samples for it in gpu_metric_items if it.gpu_metrics
                )
                avg_gpu_util_pct = round(total_util_sum / float(total_samples), 1)
                active_gpu_ratio_pct = round(
                    (float(total_active_samples) / float(total_samples)) * 100.0, 1
                )

                vram_weighted_sum = 0.0
                vram_samples = 0
                for it in gpu_metric_items:
                    m = it.gpu_metrics
                    if m is not None and m.vram_total_gb > 0.0 and m.sample_count > 0:
                        job_vram_pct = (m.vram_sum_gb / (float(m.sample_count) * m.vram_total_gb)) * 100.0
                        vram_weighted_sum += job_vram_pct * float(m.sample_count)
                        vram_samples += m.sample_count
                if vram_samples > 0:
                    avg_vram_pct = round(vram_weighted_sum / float(vram_samples), 1)

        # Core-second-weighted unified CPU utilization across all batch jobs with TotalCPU.
        cpu_items = [it for it in items if it.total_cpu_seconds is not None]
        avg_cpu_util_pct: Optional[float] = None
        if cpu_items:
            denom = sum(
                float(it.detail.cpus_allocated * it.elapsed_seconds) for it in cpu_items
            )
            if denom > 0.0:
                numer = sum(float(it.total_cpu_seconds or 0.0) for it in cpu_items)
                avg_cpu_util_pct = round((numer / denom) * 100.0, 1)

        # Walltime fill median & severe over-request rate (COMPLETED batch jobs only).
        fill_values = [
            it.detail.walltime_fill_pct
            for it in completed_items
            if it.detail.walltime_fill_pct is not None
        ]
        median_walltime_fill_pct = (
            round(float(statistics.median(fill_values)), 1) if fill_values else None
        )

        severe_over_req_total = completed_job_count
        severe_over_req_count = sum(
            1 for it in completed_items if it.detail.is_severe_over_request
        )
        severe_over_req_pct = (
            round((float(severe_over_req_count) / float(severe_over_req_total)) * 100.0, 1)
            if severe_over_req_total > 0
            else None
        )

        grade, grade_reasons = self._compute_grade(
            qualifying_job_count=qualifying_job_count,
            avg_gpu_util_pct=avg_gpu_util_pct,
            severe_over_req_pct=severe_over_req_pct,
            thresholds=thresholds,
        )

        return AdminUsageUserSummary(
            user_id=user_id,
            display_name=display_name,
            grade=grade,
            grade_reasons=grade_reasons,
            qualifying_job_count=qualifying_job_count,
            gpu_job_count=gpu_job_count,
            cpu_job_count=cpu_job_count,
            completed_job_count=completed_job_count,
            gpu_hours=gpu_hours,
            cpu_core_hours=cpu_core_hours,
            avg_gpu_util_pct=avg_gpu_util_pct,
            active_gpu_ratio_pct=active_gpu_ratio_pct,
            avg_vram_pct=avg_vram_pct,
            gpu_metrics_job_count=gpu_metrics_job_count,
            avg_cpu_util_pct=avg_cpu_util_pct,
            median_walltime_fill_pct=median_walltime_fill_pct,
            severe_over_req_count=severe_over_req_count,
            severe_over_req_total=severe_over_req_total,
            severe_over_req_pct=severe_over_req_pct,
        )

    @staticmethod
    def _compute_grade(
        *,
        qualifying_job_count: int,
        avg_gpu_util_pct: Optional[float],
        severe_over_req_pct: Optional[float],
        thresholds: AdminUsageThresholds,
    ) -> Tuple[UsageGrade, List[str]]:
        if qualifying_job_count < thresholds.min_sample_jobs:
            return "gray", ["insufficient_sample"]
        if avg_gpu_util_pct is None and severe_over_req_pct is None:
            return "gray", ["insufficient_sample"]

        reasons: List[str] = []
        is_red = False
        is_amber = False

        if avg_gpu_util_pct is not None:
            if avg_gpu_util_pct < thresholds.gpu_util_watch_pct:
                reasons.append("low_gpu_util")
                is_red = True
            elif avg_gpu_util_pct < thresholds.gpu_util_healthy_pct:
                reasons.append("watch_gpu_util")
                is_amber = True

        if severe_over_req_pct is not None:
            if severe_over_req_pct >= thresholds.over_req_watch_pct:
                reasons.append("high_over_request")
                is_red = True
            elif severe_over_req_pct >= thresholds.over_req_healthy_pct:
                reasons.append("watch_over_request")
                is_amber = True

        if is_red:
            return "red", reasons
        if is_amber:
            return "amber", reasons
        return "green", reasons
