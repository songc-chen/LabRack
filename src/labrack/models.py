"""Domain and API models for the Thin Helper Layer.

Adapter-level raw models (prefixed with ``Raw``) carry internal Slurm/NVML
fields, including private job fields such as ``command`` or ``work_dir``.
Public API models strictly omit all private fields so read-only dashboard
endpoints never leak scripts, commands, paths, or log locations.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

QosName = Literal["dev", "normal", "long", "priority"]


# ---------------------------------------------------------------------------
# Adapter-level raw models (internal seam payloads)
# ---------------------------------------------------------------------------


class EnforceableResourceLimit(BaseModel):
    """Kernel-enforced cgroup boundaries applied to a job or GPU slot."""

    gpu_count: int = Field(ge=0)
    gpu_exclusive: bool = True
    cpus: Optional[int] = None
    mem_gb: Optional[float] = None
    vram_policy: str = "whole_gpu_observed_not_sliced"


class RawPartitionDefaults(BaseModel):
    """Live Slurm partition defaults parsed from ``scontrol show partition -o``."""

    partition: str
    def_cpu_per_gpu: Optional[int] = None
    def_mem_gb_per_gpu: Optional[float] = None
    def_mem_gb_per_cpu: Optional[float] = None
    max_cpus_per_node: Optional[int] = None
    max_time_minutes: Optional[int] = None
    select_type_parameters: Optional[str] = None

    @property
    def is_shared_ram(self) -> bool:
        """True when live Slurm reports ``CR_CORE`` (without ``CR_CORE_MEMORY``)."""
        if not self.select_type_parameters:
            return False
        tokens = {
            tok.strip().upper()
            for tok in self.select_type_parameters.split(",")
            if tok.strip()
        }
        return "CR_CORE" in tokens and "CR_CORE_MEMORY" not in tokens


class RawSlurmNode(BaseModel):
    """Raw workstation state reported by Slurm (e.g. ``sinfo``)."""

    node_id: str
    slurm_node: Optional[str] = None
    slurm_state: str = "idle"
    reason: Optional[str] = None
    cpus_total: int = 0
    cpus_allocated: int = 0
    mem_total_gb: float = 0.0
    mem_allocated_gb: float = 0.0
    gpus_total: int = 0
    gpus_allocated: int = 0
    allocation_data_known: bool = True
    allocation_conflict: bool = False
    os_reserved_cpus: Optional[int] = None
    os_reserved_cpu_cores: List[int] = Field(default_factory=list)
    os_reserved_mem_gb: Optional[float] = None
    cpu_partition_max_cpus: Optional[int] = None
    cpu_partition_max_mem_gb: Optional[float] = None


class RawSlurmJob(BaseModel):
    """Raw job record reported by Slurm (e.g. ``squeue`` / ``scontrol``).

    Private fields (``command``, ``script_path``, ``work_dir``, ``stdout_path``,
    ``stderr_path``) MUST NEVER be serialized into public read-only API views.
    """

    lease_id: Optional[str] = None
    job_id: str
    node_id: str
    local_username: str
    partition: str = "main"
    qos: QosName = "normal"
    raw_state: str = "PENDING"
    raw_reason: str = "None"
    gpu_count: int = Field(default=1, ge=0)
    allocated_gpu_indices: List[int] = Field(default_factory=list)
    allocated_cpu_cores: List[int] = Field(default_factory=list)
    mem_observed_used_gb: Optional[float] = None
    mem_limit_gb: Optional[float] = None
    mem_swap_used_gb: Optional[float] = None
    cpus: int = Field(default=1, ge=1)
    mem_gb: float = Field(default=1.0, gt=0.0)
    walltime_limit_minutes: int = Field(default=60, ge=1)
    walltime_limit_is_finite: bool = True
    elapsed_minutes: int = Field(default=0, ge=0)
    submitted_at: datetime
    started_at: Optional[datetime] = None
    estimated_start_at: Optional[datetime] = None
    nice: int = 0
    priority: int = 1000
    reservation_name: Optional[str] = None
    swap_consent_tag: Optional[str] = None
    voluntary_yield_active: bool = False
    enforced_limit: Optional[EnforceableResourceLimit] = None
    dependency: Optional[str] = None
    # Strictly private fields — excluded from all public views.
    command: Optional[str] = None
    script_path: Optional[str] = None
    work_dir: Optional[str] = None
    stdout_path: Optional[str] = None
    stderr_path: Optional[str] = None


class RawAccountingJob(BaseModel):
    """Raw accounting record parsed from non-`-X` ``sacct`` (parent + step rows).

    Carries private ``submit_line`` which MUST ONLY be exposed on admin-only
    per-user drill-down endpoints (never on public or summary endpoints).
    """

    node_id: str
    job_id: str
    local_username: str
    partition: str = "main"
    qos: str = "normal"
    state: str = "COMPLETED"
    job_name: Optional[str] = None
    comment: Optional[str] = None
    gpu_count: int = Field(default=0, ge=0)
    cpus_allocated: int = Field(default=1, ge=1)
    timelimit_minutes: Optional[int] = None
    elapsed_seconds: int = Field(default=0, ge=0)
    total_cpu_seconds: Optional[float] = None
    max_rss_gb: Optional[float] = None
    submit_line: Optional[str] = None
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    has_batch_step: bool = False
    is_interactive: bool = False


class RawMaintenanceWindow(BaseModel):
    """Raw Slurm maintenance reservation parsed from ``scontrol show reservation -o``."""

    reservation_name: str
    node_id: str
    start_time: datetime
    end_time: datetime
    duration_minutes: int = Field(ge=0)
    state: Literal["INACTIVE", "ACTIVE"] = "INACTIVE"
    flags: List[str] = Field(default_factory=list)
    reason: Optional[str] = None
    is_labrack_managed: bool = False


class RawJobSubmission(BaseModel):
    """Raw job submission payload dispatched to a SlurmAdapter."""

    node_id: str = Field(min_length=1)
    local_username: str = Field(min_length=1)
    partition: str = Field(default="main", min_length=1)
    qos: QosName = "normal"
    gpu_count: int = Field(default=1, ge=0)
    cpus: Optional[int] = Field(default=None, ge=1)
    mem_gb: Optional[float] = Field(default=None, gt=0.0)
    min_vram_gb: Optional[float] = None
    walltime_limit_minutes: int = Field(default=60, ge=1)
    work_dir: str = Field(min_length=1)
    script_path: Optional[str] = None
    command: Optional[str] = None
    dependency: Optional[str] = None
    hold: bool = False


class OSIdentityAssertion(BaseModel):
    """Cryptographically verifiable OS-level user identity assertion."""

    node_id: str = Field(min_length=1)
    local_username: Optional[str] = None
    uid: Optional[int] = None
    issued_at: datetime
    nonce: str = Field(min_length=1)
    proof: str = Field(min_length=1)
    mechanism: Literal["so_peercred", "munge", "fake"] = "fake"


class RawGpuTelemetry(BaseModel):
    """Point-in-time NVML + cgroup telemetry for a single physical GPU."""

    index: int = Field(ge=0)
    model: str
    compute_utilization_pct: float = Field(ge=0.0, le=100.0)
    memory_controller_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    vram_used_gb: float = Field(ge=0.0)
    vram_total_gb: float = Field(gt=0.0)
    power_watts: float = Field(ge=0.0)
    power_limit_watts: float = Field(gt=0.0)
    temperature_c: Optional[int] = None
    active_pids: List[int] = Field(default_factory=list)
    unmanaged_pids: List[int] = Field(default_factory=list)
    unmanaged_pid_owners: Dict[int, str] = Field(default_factory=dict)
    suspected_low_compute_minutes: int = Field(default=0, ge=0)


class RawNodeTelemetry(BaseModel):
    """Point-in-time host + GPU telemetry snapshot for a workstation."""

    node_id: str
    sampled_at: datetime
    cpu_observed_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    mem_observed_used_gb: float = Field(default=0.0, ge=0.0)
    mem_total_gb: float = Field(gt=0.0)
    shared_pool_mem_live_gb: Optional[float] = Field(default=None, ge=0.0)
    shared_pool_mem_high_gb: Optional[float] = Field(default=None, ge=0.0)
    shared_pool_mem_max_gb: Optional[float] = Field(default=None, ge=0.0)
    shared_pool_swap_used_gb: Optional[float] = Field(default=None, ge=0.0)
    shared_pool_swap_max_gb: Optional[float] = Field(default=None, ge=0.0)
    shared_pool_pressure_some_avg10: Optional[float] = Field(default=None, ge=0.0)
    gpus: List[RawGpuTelemetry] = Field(default_factory=list)


class NotificationMessage(BaseModel):
    """Strict 1-to-1 private notification payload."""

    message_id: Optional[str] = None
    recipient_user_id: str = Field(min_length=1)
    channel: Literal["inbox", "wecom", "wxpusher", "email"] = "inbox"
    category: Literal[
        "walltime_warning",
        "idle_nudge",
        "unused_reservation",
        "externally_occupied",
        "swap_request",
        "swap_update",
        "admin_request",
        "admin_decision",
        "emergency_termination",
        "memory_pressure",
    ]
    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    deep_link: Optional[str] = None
    action_type: Optional[str] = None
    action_payload: Dict[str, Any] = Field(default_factory=dict)
    status: Literal["unread", "read", "acted", "dismissed"] = "unread"
    created_at: datetime
    acted_at: Optional[datetime] = None


# ---------------------------------------------------------------------------
# Public API response models (zero private job fields)
# ---------------------------------------------------------------------------


class JobOwnerRef(BaseModel):
    """Canonical human Job Owner resolved across heterogeneous workstations."""

    user_id: str
    display_name: str
    is_mapped: bool = True


class PlainLanguageExplanation(BaseModel):
    """Human-friendly translation of Slurm state and wait reason."""

    headline: str
    detail: str
    next_step: str
    raw_state: str
    raw_reason: str


class ObservedGpuUsage(BaseModel):
    """Point-in-time observed GPU telemetry (never treated as free capacity)."""

    compute_utilization_pct: float
    memory_controller_pct: float
    vram_used_gb: float
    vram_total_gb: float
    power_watts: float
    power_limit_watts: float
    temperature_c: Optional[int] = None
    sampled_at: datetime


class GpuReservationRef(BaseModel):
    """Scheduler capacity committed to a running job."""

    job_id: Optional[str] = None
    qos: Optional[QosName] = None
    reserved_until: Optional[datetime] = None
    owners: List[JobOwnerRef] = Field(default_factory=list)
    reason: Optional[str] = None


class HostResourceBreakdown(BaseModel):
    """Explicit separation of observed, reserved, and enforceable host capacity."""

    sampled_at: Optional[datetime] = None
    observed_cpu_pct: Optional[float] = None
    observed_mem_used_gb: Optional[float] = None
    reserved_cpus: Optional[int] = None
    reserved_mem_gb: Optional[float] = None
    allocatable_cpus: int
    allocatable_mem_gb: float
    total_cpus: int
    total_mem_gb: float
    gpu_shared_ram_mode: bool = False
    shared_pool_mem_live_gb: Optional[float] = None
    shared_pool_mem_high_gb: Optional[float] = None
    shared_pool_mem_max_gb: Optional[float] = None
    shared_pool_swap_used_gb: Optional[float] = None
    shared_pool_swap_max_gb: Optional[float] = None


class GpuSlotView(BaseModel):
    """Public card model for one physical GPU slot."""

    index: int
    model: str
    vram_total_gb: int
    state: Literal[
        "free",
        "busy_batch",
        "busy_dev",
        "reserved",
        "externally_occupied",
        "offline",
        "unknown",
    ]
    owner: Optional[JobOwnerRef] = None
    job_id: Optional[str] = None
    qos: Optional[QosName] = None
    observed_usage: Optional[ObservedGpuUsage] = None
    reservation: Optional[GpuReservationRef] = None
    enforceable_limit: Optional[EnforceableResourceLimit] = None
    attention_flag: Literal["none", "low_compute", "externally_occupied"] = "none"
    attention_label: Optional[str] = None
    sampled_at: Optional[datetime] = None


class PublicJobView(BaseModel):
    """Strictly public job summary for dashboard queue strips and tables."""

    job_id: str
    node_id: str
    owner: JobOwnerRef
    state: Literal[
        "pending",
        "starting",
        "suspended",
        "running",
        "completing",
        "completed",
        "cancelled",
        "timeout",
        "failed",
        "unknown",
    ]
    qos: QosName
    partition: str = "main"
    is_cpu_only: bool = False
    gpu_count: int
    allocated_gpu_indices: List[int] = Field(default_factory=list)
    allocated_cpu_cores: List[int] = Field(default_factory=list)
    mem_observed_used_gb: Optional[float] = None
    mem_limit_gb: Optional[float] = None
    mem_swap_used_gb: Optional[float] = None
    requested_cpus: int
    requested_mem_gb: float
    enforceable_limit: Optional[EnforceableResourceLimit] = None
    walltime_limit_minutes: int
    walltime_limit_is_finite: bool = True
    elapsed_minutes: int
    remaining_minutes: Optional[int] = None
    submitted_at: datetime
    started_at: Optional[datetime] = None
    estimated_start_at: Optional[datetime] = None
    queue_position: Optional[int] = None
    reservation_name: Optional[str] = None
    state_explanation: PlainLanguageExplanation
    fairshare_explanation: Optional[str] = None
    badges: List[str] = Field(default_factory=list)


class RawSlurmDiagnostics(BaseModel):
    """Expandable raw Slurm scheduling diagnostics (zero private paths/commands)."""

    raw_state: str
    raw_reason: str
    partition: str
    nice: int
    priority: int
    reservation_name: Optional[str] = None


class JobDetailResponse(BaseModel):
    """Public slide-over drawer payload for a single job."""

    job: PublicJobView
    raw_slurm: RawSlurmDiagnostics
    fairshare_explanation: Optional[str] = None
    generated_at: datetime


class DebugCommandPreset(BaseModel):
    """1-click copy interactive debug command preset for a workstation."""

    label: str
    duration_minutes: int
    lab_command: str
    slurm_command: str


class PublicMaintenanceWindowView(BaseModel):
    """Public-safe view of an active or upcoming Slurm MAINT reservation."""

    reservation_name: str
    start_time: datetime
    end_time: datetime
    duration_minutes: int = Field(ge=1)
    state: Literal["INACTIVE", "ACTIVE"]
    reason: Optional[str] = None


class NodeStatusView(BaseModel):
    """Public status card and queue strip for a single workstation."""

    node_id: str
    display_name: str
    hostname: Optional[str] = None
    slurm_node: Optional[str] = None
    gpu_model: str
    gpu_count: int
    gpu_vram_gb: int
    slurm_version: str
    health: Literal["online", "stale", "offline", "unknown"]
    health_note: Optional[str] = None
    telemetry_sampled_at: Optional[datetime] = None
    telemetry_age_seconds: Optional[int] = None
    is_stale: bool = False
    staleness_threshold_seconds: int
    free_gpu_count: int
    busy_gpu_count: int
    reserved_gpu_count: int
    externally_occupied_gpu_count: int
    unavailable_gpu_count: int
    cpus_total: int = 0
    allocatable_cpus: int = 0
    os_reserved_cpus: int = 0
    os_reserved_cpu_cores: List[int] = Field(default_factory=list)
    mem_total_gb: float = 0.0
    allocatable_mem_gb: float = 0.0
    os_reserved_mem_gb: float = 0.0
    mem_observed_used_gb: Optional[float] = None
    gpu_shared_ram_mode: bool = False
    default_cpus_per_gpu: int = 1
    default_mem_gb_per_gpu: float = 1.0
    default_mem_gb_per_cpu: float = 1.0
    cpu_partition: str = "cpu"
    cpu_partition_max_cpus: Optional[int] = None
    cpu_partition_max_mem_gb: Optional[float] = None
    cpu_partition_max_walltime_minutes: int = 1440
    long_qos_max_walltime_minutes: Optional[int] = None
    priority_qos_max_walltime_minutes: Optional[int] = None
    dev_qos_max_walltime_minutes: int = 120
    host_resources: HostResourceBreakdown
    gpus: List[GpuSlotView]
    running_jobs: List[PublicJobView] = Field(default_factory=list)
    queue: List[PublicJobView] = Field(default_factory=list)
    maintenance_windows: List[PublicMaintenanceWindowView] = Field(default_factory=list)
    debug_command_presets: List[DebugCommandPreset] = Field(default_factory=list)


class FleetSummary(BaseModel):
    """Top-level 3-second glanceable fleet summary counts."""

    total_nodes: int
    online_nodes: int
    stale_or_offline_nodes: int
    total_gpus: int
    free_gpus: int
    busy_gpus: int
    reserved_gpus: int
    externally_occupied_gpus: int
    unavailable_gpus: int
    running_jobs: int
    queued_jobs: int


class FleetStatusResponse(BaseModel):
    """Unified multi-workstation read-only dashboard payload."""

    generated_at: datetime
    refresh_interval_seconds: int
    staleness_threshold_seconds: int
    dev_qos_max_walltime_minutes: int = 120
    summary: FleetSummary
    nodes: List[NodeStatusView]


class QueueResponse(BaseModel):
    """Unified cross-node queue listing (public fields only)."""

    generated_at: datetime
    total_jobs: int
    unavailable_node_ids: List[str] = Field(default_factory=list)
    jobs: List[PublicJobView]


class OnboardingStep(BaseModel):
    """One card in the 60-second 3-step newcomer quick-start guide."""

    step: int
    title: str
    summary: str
    command_example: str


class OnboardingGuideResponse(BaseModel):
    """Structured 3-step newcomer onboarding guide."""

    estimated_seconds: int = 60
    steps: List[OnboardingStep]


class HealthResponse(BaseModel):
    """Liveness response for monitoring and startup checks."""

    status: Literal["ok"] = "ok"
    topology: Literal["route1", "route2"]
    configured_nodes: int
    generated_at: datetime
