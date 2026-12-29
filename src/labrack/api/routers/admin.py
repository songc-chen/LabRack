"""Priority/walltime request and Admin Workspace routes (#09)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from labrack.api.deps import require_admin, require_user
from labrack.schemas.admin import (
    AdminDecisionRequest,
    AdminInboxResponse,
    AdminMaintenanceCreateRequest,
    AdminMaintenanceDeleteResponse,
    AdminMaintenanceResponse,
    AdminRequestView,
    AdminUserDisableResponse,
    AdminUserListResponse,
    AdminUserProvisionRequest,
    AdminUserProvisionResponse,
    AuditLogResponse,
    EmergencyTerminateRequest,
    EmergencyTerminateResponse,
    NodeControlResponse,
    NodeDrainRequest,
    PriorityRequestCreate,
)
from labrack.schemas.admin_usage import (
    AdminUsageSummaryResponse,
    AdminUsageUserDetailResponse,
    UsageWindowDays,
    UsageWorkloadFilter,
)
from labrack.services.admin import (
    AdminConflictError,
    AdminForbiddenError,
    AdminNotFoundError,
    AdminService,
    AdminUnavailableError,
    AdminUnprocessableError,
    AdminValidationError,
)
from labrack.services.admin_usage import AdminUsageNotFoundError, AdminUsageService
from labrack.services.auth import AuthContext
from labrack.services.notifications import NotificationService

router = APIRouter(tags=["admin"])


def get_admin_service(request: Request) -> AdminService:
    """Resolve or lazily construct AdminService from app.state adapters."""
    existing = getattr(request.app.state, "admin_service", None)
    if existing is not None:
        return existing  # type: ignore[return-value]

    notifications = getattr(request.app.state, "notification_service", None)
    if notifications is None:
        notifications = NotificationService(
            config=request.app.state.config,
            store=request.app.state.store,
            notifier=request.app.state.notifier,
            slurm=request.app.state.slurm,
            identity=request.app.state.identity,
            clock=request.app.state.clock,
        )
        request.app.state.notification_service = notifications

    service = AdminService(
        config=request.app.state.config,
        slurm=request.app.state.slurm,
        store=request.app.state.store,
        notifications=notifications,
        identity=request.app.state.identity,
        clock=request.app.state.clock,
    )
    request.app.state.admin_service = service
    return service


def get_admin_usage_service(request: Request) -> AdminUsageService:
    """Resolve or lazily construct AdminUsageService from app.state adapters."""
    existing = getattr(request.app.state, "admin_usage_service", None)
    if existing is not None:
        return existing  # type: ignore[return-value]

    service = AdminUsageService(
        config=request.app.state.config,
        slurm=request.app.state.slurm,
        store=request.app.state.store,
        identity=request.app.state.identity,
        clock=request.app.state.clock,
    )
    request.app.state.admin_usage_service = service
    return service


def _raise_http(exc: Exception) -> None:
    if isinstance(exc, AdminUnprocessableError):
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if isinstance(exc, AdminValidationError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, AdminForbiddenError):
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if isinstance(exc, AdminNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, AdminConflictError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, AdminUnavailableError):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    raise exc


@router.post("/requests/priority", response_model=AdminRequestView)
def submit_priority_request(
    payload: PriorityRequestCreate,
    auth: AuthContext = Depends(require_user),
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminRequestView:
    """Request admin-approved priority QOS or extended walltime for a caller-owned job."""
    try:
        return admin_service.submit_priority_request(auth.user.user_id, payload)
    except (
        AdminValidationError,
        AdminForbiddenError,
        AdminNotFoundError,
        AdminConflictError,
        AdminUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.get("/admin/inbox", response_model=AdminInboxResponse)
def get_admin_inbox(
    request: Request,
    include_previews: bool = True,
    auth: AuthContext = Depends(require_admin),
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminInboxResponse:
    """List pending/recent admin requests alongside live per-node Drain Previews."""
    try:
        inbox = admin_service.get_admin_inbox(auth.user.user_id, include_previews=include_previews)
        _, data = request.app.state.lease_service.execute(
            auth.user.user_id, True, "list", None, {}, None, channel=auth.scope,
        )
        inbox.lease_reviews = [lease for lease in data["leases"] if lease["review_id"]]
        inbox.stalled_leases = [
            lease for lease in data["leases"]
            if lease["state"] == "submitting" and lease.get("stale")
        ]
        inbox.lease_review_history = request.app.state.lease_service.review_history(auth.user.user_id)
        inbox.pending_count += len(inbox.lease_reviews) + len(inbox.stalled_leases)
        return inbox
    except (
        AdminValidationError,
        AdminForbiddenError,
        AdminNotFoundError,
        AdminConflictError,
        AdminUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.post(
    "/admin/requests/{request_id}/approve",
    response_model=AdminRequestView,
)
def approve_admin_request(
    request_id: str,
    payload: Optional[AdminDecisionRequest] = Body(default=None),
    auth: AuthContext = Depends(require_admin),
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminRequestView:
    """Approve a pending priority or walltime exception request."""
    try:
        return admin_service.approve_request(
            auth.user.user_id, request_id, decision=payload
        )
    except (
        AdminValidationError,
        AdminForbiddenError,
        AdminNotFoundError,
        AdminConflictError,
        AdminUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.post(
    "/admin/requests/{request_id}/decline",
    response_model=AdminRequestView,
)
def decline_admin_request(
    request_id: str,
    payload: Optional[AdminDecisionRequest] = Body(default=None),
    auth: AuthContext = Depends(require_admin),
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminRequestView:
    """Decline a pending priority or walltime request."""
    try:
        return admin_service.decline_request(
            auth.user.user_id, request_id, decision=payload
        )
    except (
        AdminValidationError,
        AdminForbiddenError,
        AdminNotFoundError,
        AdminConflictError,
        AdminUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.post("/admin/nodes/{node_id}/drain", response_model=NodeControlResponse)
def drain_node(
    node_id: str,
    payload: NodeDrainRequest,
    auth: AuthContext = Depends(require_admin),
    admin_service: AdminService = Depends(get_admin_service),
) -> NodeControlResponse:
    """Gently drain a workstation without killing running jobs."""
    try:
        return admin_service.drain_node(auth.user.user_id, node_id, payload.reason)
    except (
        AdminValidationError,
        AdminForbiddenError,
        AdminNotFoundError,
        AdminConflictError,
        AdminUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.post("/admin/nodes/{node_id}/resume", response_model=NodeControlResponse)
def resume_node(
    node_id: str,
    auth: AuthContext = Depends(require_admin),
    admin_service: AdminService = Depends(get_admin_service),
) -> NodeControlResponse:
    """Resume a drained workstation."""
    try:
        return admin_service.resume_node(auth.user.user_id, node_id)
    except (
        AdminValidationError,
        AdminForbiddenError,
        AdminNotFoundError,
        AdminConflictError,
        AdminUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.post(
    "/admin/nodes/{node_id}/maintenance",
    response_model=AdminMaintenanceResponse,
)
def create_node_maintenance_window(
    node_id: str,
    payload: AdminMaintenanceCreateRequest,
    auth: AuthContext = Depends(require_admin),
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminMaintenanceResponse:
    """Schedule a future Slurm Flags=MAINT,IGNORE_JOBS reservation on a workstation."""
    try:
        return admin_service.create_maintenance_window(
            auth.user.user_id, node_id, payload
        )
    except (
        AdminValidationError,
        AdminForbiddenError,
        AdminNotFoundError,
        AdminConflictError,
        AdminUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.delete(
    "/admin/nodes/{node_id}/maintenance/{reservation_name}",
    response_model=AdminMaintenanceDeleteResponse,
)
def delete_node_maintenance_window(
    node_id: str,
    reservation_name: str,
    auth: AuthContext = Depends(require_admin),
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminMaintenanceDeleteResponse:
    """Cancel a LabRack-managed Slurm maintenance window on a workstation."""
    try:
        return admin_service.delete_maintenance_window(
            auth.user.user_id, node_id, reservation_name
        )
    except (
        AdminValidationError,
        AdminForbiddenError,
        AdminNotFoundError,
        AdminConflictError,
        AdminUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.post(
    "/admin/jobs/{node_id}/{job_id}/terminate",
    response_model=EmergencyTerminateResponse,
)
def emergency_terminate_job(
    node_id: str,
    job_id: str,
    payload: EmergencyTerminateRequest,
    auth: AuthContext = Depends(require_admin),
    admin_service: AdminService = Depends(get_admin_service),
) -> EmergencyTerminateResponse:
    """Execute an audited Emergency Termination with confirmation, reason, and 1-to-1 alert."""
    try:
        return admin_service.emergency_terminate(
            auth.user.user_id,
            node_id,
            job_id,
            confirm=payload.confirm,
            reason=payload.reason,
        )
    except (
        AdminValidationError,
        AdminForbiddenError,
        AdminNotFoundError,
        AdminConflictError,
        AdminUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.get("/admin/audit", response_model=AuditLogResponse)
def list_audit_log(
    limit: int = Query(default=100, ge=1, le=500),
    auth: AuthContext = Depends(require_admin),
    admin_service: AdminService = Depends(get_admin_service),
) -> AuditLogResponse:
    """List immutable administrative and coordination audit log entries."""
    try:
        return admin_service.list_audit_log(auth.user.user_id, limit=limit)
    except (
        AdminValidationError,
        AdminForbiddenError,
        AdminNotFoundError,
        AdminConflictError,
        AdminUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


def parse_usage_days(days: int = Query(default=14)) -> UsageWindowDays:
    """Validate and narrow the rolling usage window days query parameter."""
    if days == 7:
        return 7
    if days == 14:
        return 14
    if days == 30:
        return 30
    raise HTTPException(
        status_code=422, detail="days must be one of 7, 14, or 30"
    )


@router.get("/admin/usage", response_model=AdminUsageSummaryResponse)
def get_admin_usage_summary(
    days: UsageWindowDays = Depends(parse_usage_days),
    workload: UsageWorkloadFilter = Query(default="all"),
    auth: AuthContext = Depends(require_admin),
    usage_service: AdminUsageService = Depends(get_admin_usage_service),
) -> AdminUsageSummaryResponse:
    """Administrator-only per-user batch resource usage summary (no submit_line)."""
    _ = auth
    return usage_service.get_usage_summary(days=days, workload=workload)


@router.get("/admin/usage/{user_id}", response_model=AdminUsageUserDetailResponse)
def get_admin_usage_user_detail(
    user_id: str,
    days: UsageWindowDays = Depends(parse_usage_days),
    workload: UsageWorkloadFilter = Query(default="all"),
    auth: AuthContext = Depends(require_admin),
    usage_service: AdminUsageService = Depends(get_admin_usage_service),
) -> AdminUsageUserDetailResponse:
    """Administrator-only per-user batch job drill-down including submit_line."""
    _ = auth
    try:
        return usage_service.get_user_usage_detail(
            user_id, days=days, workload=workload
        )
    except AdminUsageNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/admin/users", response_model=AdminUserListResponse)
def list_admin_users(
    auth: AuthContext = Depends(require_admin),
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminUserListResponse:
    """List merged allowlist users (static fleet.yaml + Hub SQLite managed overlay)."""
    try:
        return admin_service.list_users(auth.user.user_id)
    except (
        AdminValidationError,
        AdminForbiddenError,
        AdminNotFoundError,
        AdminConflictError,
        AdminUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.post("/admin/users", response_model=AdminUserProvisionResponse)
def provision_admin_user(
    payload: AdminUserProvisionRequest,
    auth: AuthContext = Depends(require_admin),
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminUserProvisionResponse:
    """Provision a local Linux user into Slurm on a workstation and map them on the Hub."""
    try:
        return admin_service.provision_user(auth.user.user_id, payload)
    except (
        AdminValidationError,
        AdminForbiddenError,
        AdminNotFoundError,
        AdminConflictError,
        AdminUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.post(
    "/admin/users/{user_id}/disable",
    response_model=AdminUserDisableResponse,
)
def disable_admin_user(
    user_id: str,
    auth: AuthContext = Depends(require_admin),
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminUserDisableResponse:
    """Disable a dynamically managed user and revoke all active sessions/tokens."""
    try:
        return admin_service.disable_user(auth.user.user_id, user_id)
    except (
        AdminValidationError,
        AdminForbiddenError,
        AdminNotFoundError,
        AdminConflictError,
        AdminUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover
