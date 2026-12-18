"""Exclusive Reservation, priority/walltime request, and Admin Workspace routes (#09)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from labrack.api.deps import require_admin, require_non_agent_user
from labrack.schemas.admin import (
    AdminDecisionRequest,
    AdminInboxResponse,
    AdminRequestView,
    AuditLogResponse,
    EmergencyTerminateRequest,
    EmergencyTerminateResponse,
    NodeControlResponse,
    NodeDrainRequest,
    PriorityRequestCreate,
    ReservationReleaseResponse,
    ReservationRequestCreate,
)
from labrack.services.admin import (
    AdminConflictError,
    AdminForbiddenError,
    AdminNotFoundError,
    AdminService,
    AdminUnavailableError,
    AdminValidationError,
)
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


def _raise_http(exc: Exception) -> None:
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
    auth: AuthContext = Depends(require_non_agent_user),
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


@router.post("/requests/reservations", response_model=AdminRequestView)
def submit_reservation_request(
    payload: ReservationRequestCreate,
    auth: AuthContext = Depends(require_non_agent_user),
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminRequestView:
    """Request a strictly time-bounded Exclusive Reservation."""
    try:
        return admin_service.submit_reservation_request(auth.user.user_id, payload)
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
    "/reservations/{node_id}/{reservation_name}",
    response_model=ReservationReleaseResponse,
)
def release_reservation(
    node_id: str,
    reservation_name: str,
    auth: AuthContext = Depends(require_non_agent_user),
    admin_service: AdminService = Depends(get_admin_service),
) -> ReservationReleaseResponse:
    """Early-release an Exclusive Reservation (owner/collaborator or administrator)."""
    try:
        return admin_service.release_reservation(
            auth.user.user_id,
            auth.is_admin,
            node_id,
            reservation_name,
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
        inbox.lease_review_history = request.app.state.lease_service.review_history(auth.user.user_id)
        inbox.pending_count += len(inbox.lease_reviews)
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
    """Approve a priority/walltime exception or create a non-preemptive Slurm Reservation."""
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
    """Decline a pending priority, walltime, or Exclusive Reservation request."""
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
