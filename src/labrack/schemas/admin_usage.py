"""Pydantic schemas for Admin Resource Usage Observability (frozen v1 contract)."""

from __future__ import annotations

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

UsageWindowDays = Literal[7, 14, 30]
UsageWorkloadFilter = Literal["all", "gpu", "cpu"]
UsageGrade = Literal["gray", "green", "amber", "red"]


class AdminUsageThresholds(BaseModel):
    """Configured read-only visual grading thresholds surfaced to UI/CLI."""

    min_sample_jobs: int = Field(default=3, ge=1)
    gpu_util_healthy_pct: float = Field(default=50.0, ge=0.0, le=100.0)
    gpu_util_watch_pct: float = Field(default=20.0, ge=0.0, le=100.0)
    over_req_healthy_pct: float = Field(default=20.0, ge=0.0, le=100.0)
    over_req_watch_pct: float = Field(default=50.0, ge=0.0, le=100.0)
    over_req_min_walltime_hours: float = Field(default=24.0, gt=0.0)
    over_req_max_fill_pct: float = Field(default=20.0, ge=0.0, le=100.0)


class AdminUsageUserSummary(BaseModel):
    """Per-user aggregated batch usage summary (zero submit_line fields)."""

    user_id: str
    display_name: str
    grade: UsageGrade
    grade_reasons: List[str] = Field(default_factory=list)
    qualifying_job_count: int = Field(default=0, ge=0)
    gpu_job_count: int = Field(default=0, ge=0)
    cpu_job_count: int = Field(default=0, ge=0)
    completed_job_count: int = Field(default=0, ge=0)
    gpu_hours: float = Field(default=0.0, ge=0.0)
    cpu_core_hours: float = Field(default=0.0, ge=0.0)
    avg_gpu_util_pct: Optional[float] = None
    active_gpu_ratio_pct: Optional[float] = None
    avg_vram_pct: Optional[float] = None
    gpu_metrics_job_count: int = Field(default=0, ge=0)
    avg_cpu_util_pct: Optional[float] = None
    median_walltime_fill_pct: Optional[float] = None
    severe_over_req_count: int = Field(default=0, ge=0)
    severe_over_req_total: int = Field(default=0, ge=0)
    severe_over_req_pct: Optional[float] = None


class AdminUsageSummaryResponse(BaseModel):
    """Response for GET /api/v1/admin/usage."""

    generated_at: datetime
    window_days: UsageWindowDays = 14
    workload: UsageWorkloadFilter = "all"
    thresholds: AdminUsageThresholds
    unavailable_node_ids: List[str] = Field(default_factory=list)
    users: List[AdminUsageUserSummary] = Field(default_factory=list)


class AdminUsageJobDetail(BaseModel):
    """Per-job drill-down detail returned exclusively inside /admin/usage/{user_id}."""

    node_id: str
    job_id: str
    workload_type: Literal["gpu", "cpu"]
    partition: str
    qos: str
    state: str
    gpu_count: int = Field(ge=0)
    gpu_model: Optional[str] = None
    cpus_allocated: int = Field(ge=1)
    timelimit_minutes: Optional[int] = None
    elapsed_minutes: float = Field(ge=0.0)
    walltime_fill_pct: Optional[float] = None
    is_severe_over_request: bool = False
    avg_gpu_util_pct: Optional[float] = None
    active_gpu_ratio_pct: Optional[float] = None
    avg_vram_used_gb: Optional[float] = None
    vram_total_gb: Optional[float] = None
    avg_vram_pct: Optional[float] = None
    avg_cpu_util_pct: Optional[float] = None
    effective_cpu_cores: Optional[float] = None
    max_rss_gb: Optional[float] = None
    submit_line: Optional[str] = None
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None


class AdminUsageUserDetailResponse(BaseModel):
    """Response for GET /api/v1/admin/usage/{user_id}."""

    generated_at: datetime
    window_days: UsageWindowDays = 14
    workload: UsageWorkloadFilter = "all"
    unavailable_node_ids: List[str] = Field(default_factory=list)
    summary: AdminUsageUserSummary
    jobs: List[AdminUsageJobDetail] = Field(default_factory=list)
