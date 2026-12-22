"""Request/response schemas for authenticated job submission, cancel, and owner history (#05)."""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field

from labrack.models import JobOwnerRef, PublicJobView, QosName


class JobSubmitRequest(BaseModel):
    """Job submission payload shared by Web, CLI, and Agent entrypoints."""

    node_id: str = Field(min_length=1)
    qos: QosName = "normal"
    gpu_count: Optional[int] = Field(default=None, ge=0)
    cpus: Optional[int] = Field(default=None, ge=1)
    mem_gb: Optional[float] = Field(default=None, gt=0.0)
    min_vram_gb: Optional[float] = Field(default=None, gt=0.0)
    walltime_minutes: Optional[int] = Field(default=None, ge=1)
    work_dir: str = Field(min_length=1)
    script_path: Optional[str] = None
    command: Optional[str] = None
    args: Optional[str] = None
    partition: Optional[str] = None


class JobRerunRequest(BaseModel):
    """Optional parameter overrides when re-running an owner-private template."""

    node_id: Optional[str] = Field(default=None, min_length=1)
    qos: Optional[QosName] = None
    gpu_count: Optional[int] = Field(default=None, ge=0)
    cpus: Optional[int] = Field(default=None, ge=1)
    mem_gb: Optional[float] = Field(default=None, gt=0.0)
    min_vram_gb: Optional[float] = Field(default=None, gt=0.0)
    walltime_minutes: Optional[int] = Field(default=None, ge=1)
    work_dir: Optional[str] = None
    script_path: Optional[str] = None
    command: Optional[str] = None
    partition: Optional[str] = None


class JobSubmitResponse(BaseModel):
    """Submitted job confirmation with resolved proportional defaults and template ID."""

    job: PublicJobView
    template_id: str
    local_username: str
    cpus: int
    mem_gb: float
    proportional_defaults_applied: bool = False
    warning: Optional[str] = None


class JobCancelResponse(BaseModel):
    """Owner-initiated job cancellation confirmation."""

    cancelled: bool = True
    node_id: str
    job_id: str
    audit_id: str


class JobTemplateView(BaseModel):
    """Strictly owner-private submission template for Clone & Re-run."""

    template_id: str
    owner_user_id: str
    node_id: str
    local_username: str
    last_job_id: Optional[str] = None
    qos: QosName
    gpu_count: int
    cpus: int
    mem_gb: float
    walltime_minutes: int
    work_dir: str
    script_path: Optional[str] = None
    command: Optional[str] = None
    reservation_name: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class CompletedJobView(BaseModel):
    """Owner-private completed Slurm job summary from sacct / history."""

    job_id: str
    node_id: str
    local_username: str
    state: str
    qos: QosName
    gpu_count: int
    cpus: int
    mem_gb: float
    walltime_limit_minutes: int
    elapsed_minutes: int
    submitted_at: datetime
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    reservation_name: Optional[str] = None
    work_dir: Optional[str] = None
    script_path: Optional[str] = None
    command: Optional[str] = None
    template_id: Optional[str] = None

    # Owner-private self-reflection efficiency metrics (backward-compatible optional fields).
    is_interactive: bool = False
    gpu_model: Optional[str] = None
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


class PrivateJobView(PublicJobView):
    """Owner-private active/pending job summary exposed only on /api/v1/my/jobs."""

    command: Optional[str] = None
    script_path: Optional[str] = None
    work_dir: Optional[str] = None


class MyJobsResponse(BaseModel):
    """Caller's active and pending jobs across all workstations plus personal templates."""

    generated_at: datetime
    owner: JobOwnerRef
    jobs: List[PrivateJobView]
    running_jobs: List[PrivateJobView]
    pending_jobs: List[PrivateJobView]
    templates: List[JobTemplateView]
    unavailable_node_ids: List[str] = Field(default_factory=list)


class MyHistoryResponse(BaseModel):
    """Strictly owner-private job templates and completed Slurm jobs."""

    generated_at: datetime
    owner: JobOwnerRef
    templates: List[JobTemplateView]
    completed_jobs: List[CompletedJobView]
    unavailable_node_ids: List[str] = Field(default_factory=list)
