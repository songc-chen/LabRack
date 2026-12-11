"""Pydantic schemas for Voluntary Yield and Peer Queue Swaps (#07)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from lab_helper.models import JobOwnerRef, PublicJobView, QosName

SwapStatus = Literal["pending", "applied", "declined", "expired", "aborted"]
SwapKind = Literal["adjacent", "multihop", "running_handover"]
SwapStage = Literal["pending_peers", "running_owner"]
SwapDecision = Literal["agree", "not_now", "yield_requeue"]
RunningOwnerDecision = Literal["pending", "yielded_requeued", "not_now"]

QUICK_PICK_SWAP_REASONS: tuple[str, ...] = (
    "Deadline approaching",
    "Short quick test",
    "Demo / meeting soon",
    "Checkpoint ready",
    "Other",
)


class SwapJobSummary(BaseModel):
    """Public objective summary of a queued job participating in a swap."""

    job_id: str
    node_id: str
    owner: JobOwnerRef
    qos: QosName
    state: str
    gpu_count: int
    walltime_limit_minutes: int
    elapsed_minutes: int = 0
    queue_position: int
    priority: int
    nice: int
    submitted_at: datetime
    reservation_name: Optional[str] = None


class VoluntaryYieldRequest(BaseModel):
    """Request body for unilateral Voluntary Yield or undo while pending."""

    undo: bool = False


class VoluntaryYieldResponse(BaseModel):
    """Result of applying or undoing a unilateral Voluntary Yield."""

    ok: bool = True
    node_id: str
    job_id: str
    undo: bool = False
    voluntary_yield_active: bool
    yield_offset: int
    applied_nice: int
    new_queue_position: Optional[int] = None
    audit_id: str
    message: str


class SwapPreviewRequest(BaseModel):
    """Preview an adjacent or multi-hop peer queue swap before sending cards."""

    node_id: str = Field(min_length=1)
    requester_job_id: str = Field(min_length=1)
    target_job_id: str = Field(min_length=1)


class SwapPreviewResponse(BaseModel):
    """Objective comparison and transparent bypassed-owners preview for a swap."""

    eligible: bool = True
    node_id: str
    kind: SwapKind
    requester_job: SwapJobSummary
    target_job: SwapJobSummary
    bypassed_jobs: List[SwapJobSummary] = Field(default_factory=list)
    bypassed_owners: List[JobOwnerRef] = Field(default_factory=list)
    consent_required_count: int
    requester_gpu_count: int
    target_gpu_count: int
    gpu_count_delta: int
    requester_walltime_minutes: int
    target_walltime_minutes: int
    walltime_delta_minutes: int
    comparison_summary: str
    quick_pick_reasons: List[str] = Field(
        default_factory=lambda: list(QUICK_PICK_SWAP_REASONS)
    )
    initial_stage: SwapStage = "pending_peers"
    two_phase: bool = False
    phase1_bypassed_jobs: List[SwapJobSummary] = Field(default_factory=list)
    phase1_bypassed_owners: List[JobOwnerRef] = Field(default_factory=list)
    running_target_owner: Optional[JobOwnerRef] = None
    target_remaining_minutes: Optional[int] = None


class SwapCreateRequest(BaseModel):
    """Create a 30-minute expiring adjacent, multi-hop, or running-handover swap request."""

    node_id: str = Field(min_length=1)
    requester_job_id: str = Field(min_length=1)
    target_job_id: str = Field(min_length=1)
    reason_chip: Optional[str] = Field(default=None, max_length=120)
    note: Optional[str] = Field(default=None, max_length=240)


class SwapRespondRequest(BaseModel):
    """Calm 1-to-1 peer decision on a pending swap or Phase-2 running-job handover."""

    decision: SwapDecision
    checkpoint_confirmed: bool = False
    work_dir: Optional[str] = Field(default=None, max_length=1024)
    script_path: Optional[str] = Field(default=None, max_length=1024)
    command: Optional[str] = Field(default=None, max_length=4096)


class YieldRequeueResponse(BaseModel):
    """Result of cancelling a running job and re-queuing it with locked remaining walltime."""

    ok: bool = True
    node_id: str
    original_job_id: str
    new_job: PublicJobView
    target_job_id: str
    target_owner: JobOwnerRef
    qos: QosName
    original_walltime_minutes: int
    remaining_walltime_minutes: int
    dependency: Optional[str] = None
    yield_resume_offset: int
    applied_nice: int
    new_queue_position: Optional[int] = None
    audit_id: str
    message: str


class SwapHandoverPreviewResponse(BaseModel):
    """Owner-only Phase-2 handover preview locked to requester #k (no target dropdown)."""

    eligible: bool
    swap_id: str
    node_id: str
    original_job_id: str
    requester_job: SwapJobSummary
    requester_owner: JobOwnerRef
    qos: QosName
    original_walltime_minutes: int
    elapsed_minutes: int
    remaining_walltime_minutes: int
    recoverable: bool
    work_dir: Optional[str] = None
    script_path: Optional[str] = None
    command: Optional[str] = None
    work_dir_exists: bool
    script_path_exists: bool
    paths_valid: bool
    path_error: Optional[str] = None
    expires_at: datetime
    blocker_message: Optional[str] = None


class SwapRequestView(BaseModel):
    """Public-safe view of a peer queue swap request and per-owner consents."""

    swap_id: str
    node_id: str
    kind: SwapKind
    status: SwapStatus
    stage: SwapStage = "pending_peers"
    requester_user_id: str
    requester_display_name: str
    requester_job_id: str
    target_job_id: str
    reason_chip: Optional[str] = None
    note: Optional[str] = None
    requester_job: Optional[SwapJobSummary] = None
    target_job: Optional[SwapJobSummary] = None
    bypassed_jobs: List[Dict[str, Any]] = Field(default_factory=list)
    bypassed_owners: List[JobOwnerRef] = Field(default_factory=list)
    consents: Dict[str, str] = Field(default_factory=dict)
    phase1_owners: List[JobOwnerRef] = Field(default_factory=list)
    phase1_consents: Dict[str, str] = Field(default_factory=dict)
    running_target_owner: Optional[JobOwnerRef] = None
    running_owner_decision: Optional[RunningOwnerDecision] = None
    phase2_started_at: Optional[datetime] = None
    requeued_job_id: Optional[str] = None
    handover_result: Optional[YieldRequeueResponse] = None
    consent_tag: Optional[str] = None
    created_at: datetime
    expires_at: datetime
    resolved_at: Optional[datetime] = None
    audit_id: Optional[str] = None


class SwapListResponse(BaseModel):
    """List of swap requests involving the authenticated caller."""

    swaps: List[SwapRequestView]
    generated_at: datetime
