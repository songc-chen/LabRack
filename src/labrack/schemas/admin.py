"""Pydantic request/response schemas for Admin Workspace and exception requests (#09)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from labrack.models import PublicJobView


class PriorityRequestCreate(BaseModel):
    """Researcher request for admin-approved priority QOS or extended walltime."""

    node_id: str = Field(min_length=1)
    job_id: str = Field(min_length=1)
    requested_walltime_minutes: Optional[int] = Field(default=None, ge=1)
    additional_minutes: Optional[int] = Field(default=None, strict=True, ge=1)
    expected_walltime_minutes: Optional[int] = Field(default=None, strict=True, ge=1)
    # Preserve priority-only clients that omit both fields.
    requested_qos: Optional[Literal["priority", "long"]] = Field(
        default_factory=lambda data: (
            "priority"
            if data.get("requested_walltime_minutes") is None and data.get("additional_minutes") is None
            else None
        )
    )
    reason: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def check_extension(self) -> "PriorityRequestCreate":
        if (self.additional_minutes is None) != (self.expected_walltime_minutes is None):
            raise ValueError("Extra time requires the current time limit and the increase.")
        if self.additional_minutes is not None and (
            self.requested_walltime_minutes is not None or self.requested_qos is not None
        ):
            raise ValueError("Request extra time separately from an absolute limit or priority.")
        return self


class AdminRequestView(BaseModel):
    """Serialized admin approval request (priority, walltime, or historical reservation)."""

    request_id: str
    kind: Literal["priority", "walltime", "reservation"]
    requester_user_id: str
    requester_display_name: Optional[str] = None
    node_id: str
    job_id: Optional[str] = None
    requested_qos: Optional[str] = None
    requested_walltime_minutes: Optional[int] = None
    original_walltime_minutes: Optional[int] = None
    collaborators: List[str] = Field(default_factory=list)
    gpu_count: Optional[int] = None
    whole_node: bool = False
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    duration_hours: Optional[int] = None
    reason: str
    status: Literal["pending", "approved", "declined", "cancelled"]
    reviewed_by: Optional[str] = None
    review_note: Optional[str] = None
    created_reservation_name: Optional[str] = None
    created_at: datetime
    reviewed_at: Optional[datetime] = None


class AdminMaintenanceWindowView(BaseModel):
    """Active or upcoming Slurm Flags=MAINT reservation on a workstation."""

    reservation_name: str
    node_id: str
    start_time: datetime
    end_time: datetime
    duration_minutes: int
    state: Literal["INACTIVE", "ACTIVE"]
    reason: Optional[str] = None
    flags: List[str] = Field(default_factory=list)
    is_labrack_managed: bool = False


class AdminDrainPreview(BaseModel):
    """Live per-node running workload and drain-window preview for administrators."""

    node_id: str
    display_name: str
    slurm_state: str
    drain_reason: Optional[str] = None
    gpu_count: int
    running_jobs: List[PublicJobView] = Field(default_factory=list)
    estimated_drain_finish_at: Optional[datetime] = None
    estimated_drain_minutes: int = 0
    maintenance_windows: List[AdminMaintenanceWindowView] = Field(default_factory=list)


class AdminInboxResponse(BaseModel):
    """Admin Approval Inbox payload with live drain previews per workstation."""

    generated_at: datetime
    requests: List[AdminRequestView] = Field(default_factory=list)
    lease_review_history: list[dict] = Field(default_factory=list)
    lease_reviews: list[dict] = Field(default_factory=list)
    stalled_leases: list[dict] = Field(default_factory=list)
    pending_count: int = 0
    drain_previews: List[AdminDrainPreview] = Field(default_factory=list)


class AdminDecisionRequest(BaseModel):
    """Optional note and start-time override when approving or declining a request."""

    note: Optional[str] = Field(default=None, max_length=500)
    start_time: Optional[datetime] = None


class NodeDrainRequest(BaseModel):
    """Payload for gently draining a workstation without killing running jobs."""

    reason: str = Field(min_length=1, max_length=500)


class NodeControlResponse(BaseModel):
    """Result of an administrator node Drain or Resume operation."""

    ok: bool = True
    node_id: str
    slurm_state: str
    reason: Optional[str] = None
    audit_id: str


class AdminMaintenanceCreateRequest(BaseModel):
    """Payload for scheduling a future Slurm Flags=MAINT reservation."""

    start_time: datetime
    duration_minutes: int = Field(ge=15, le=10080)
    reason: str = Field(min_length=1, max_length=200)

    @field_validator("start_time")
    @classmethod
    def _require_tz_aware_start_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("start_time must be a timezone-aware ISO-8601 datetime.")
        return value.astimezone(timezone.utc)

    @field_validator("reason")
    @classmethod
    def _validate_single_line_reason(cls, value: str) -> str:
        if "\x00" in value or "\n" in value or "\r" in value:
            raise ValueError("reason must be a single line without newlines or null bytes.")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("reason must not contain control characters.")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reason must be a non-empty string.")
        if len(cleaned) > 200:
            raise ValueError("reason must be at most 200 characters.")
        return cleaned


class AdminMaintenanceResponse(BaseModel):
    """Audited result of scheduling a Slurm maintenance window."""

    node_id: str
    action: Literal["create"] = "create"
    maintenance_window: AdminMaintenanceWindowView
    audit_id: str
    message: str


class AdminMaintenanceDeleteResponse(BaseModel):
    """Audited result of cancelling a LabRack-managed Slurm maintenance window."""

    node_id: str
    reservation_name: str
    action: Literal["delete"] = "delete"
    audit_id: str
    message: str


class EmergencyTerminateRequest(BaseModel):
    """Mandatory double-confirmation payload for audited Emergency Termination."""

    confirm: bool = False
    reason: str = Field(default="", max_length=500)


class EmergencyTerminateResponse(BaseModel):
    """Audited result of an emergency job termination."""

    terminated: bool = True
    node_id: str
    job_id: str
    audit_id: str
    notified_user_id: Optional[str] = None


class AuditLogEntryView(BaseModel):
    historical: bool = False
    actions: list[str] = Field(default_factory=list)
    kind: Optional[str] = None
    """Single immutable audit log entry."""

    audit_id: str
    actor_user_id: str
    action: str
    node_id: Optional[str] = None
    target_id: str
    reason: Optional[str] = None
    details: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class AuditLogResponse(BaseModel):
    """Immutable audit log listing for administrators."""

    entries: List[AuditLogEntryView] = Field(default_factory=list)
    total: int = 0


class AdminUserView(BaseModel):
    """Merged allowlist user entry returned to administrators."""

    user_id: str
    display_name: str
    aliases: Dict[str, str] = Field(default_factory=dict)
    is_admin: bool = False
    source: Literal["config", "managed"]
    enabled: bool = True


class AdminUserListResponse(BaseModel):
    """Allowlist directory listing for administrators."""

    users: List[AdminUserView] = Field(default_factory=list)
    total: int = 0


class AdminUserProvisionRequest(BaseModel):
    """Request to provision a local Linux user into Slurm and map them on the Hub."""

    user_id: str = Field(min_length=1, max_length=64)
    node_id: str = Field(min_length=1, max_length=64)
    local_username: Optional[str] = Field(default=None, max_length=64)
    display_name: Optional[str] = Field(default=None, max_length=120)


class AdminUserProvisionResponse(BaseModel):
    """Audited result of online user onboarding or cross-node alias mapping."""

    user: AdminUserView
    node_id: str
    local_username: str
    audit_id: str
    onboarding_commands: List[str] = Field(default_factory=list)


class AdminUserDisableResponse(BaseModel):
    """Audited result of disabling a dynamically managed user."""

    user: AdminUserView
    revoked_tokens: int
    audit_id: str
