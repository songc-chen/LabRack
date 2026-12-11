"""1-to-1 private inbox and notification preference endpoints (#06)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from lab_helper.api.deps import require_non_agent_user
from lab_helper.schemas.patrol import (
    InboxActionRequest,
    InboxListResponse,
    InboxMutationResponse,
    InboxSnoozeRequest,
    NotificationPrefsUpdateRequest,
    NotificationPrefsView,
)
from lab_helper.services.auth import AuthContext
from lab_helper.services.notifications import (
    NotificationConflictError,
    NotificationForbiddenError,
    NotificationNotFoundError,
    NotificationService,
    NotificationUpstreamError,
    NotificationValidationError,
)

router = APIRouter(tags=["inbox"])


def get_notification_service(request: Request) -> NotificationService:
    """Resolve or lazily construct NotificationService from app.state adapters."""
    existing = getattr(request.app.state, "notification_service", None)
    if existing is not None:
        return existing  # type: ignore[return-value]
    service = NotificationService(
        config=request.app.state.config,
        store=request.app.state.store,
        notifier=request.app.state.notifier,
        slurm=request.app.state.slurm,
        identity=request.app.state.identity,
        clock=request.app.state.clock,
    )
    request.app.state.notification_service = service
    return service


def _raise_http(exc: Exception) -> None:
    if isinstance(exc, NotificationNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, NotificationForbiddenError):
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if isinstance(exc, NotificationConflictError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, NotificationValidationError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, NotificationUpstreamError):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    raise exc


@router.get("/inbox", response_model=InboxListResponse)
def get_inbox(
    include_dismissed: bool = Query(default=False),
    auth: AuthContext = Depends(require_non_agent_user),
    notifications: NotificationService = Depends(get_notification_service),
) -> InboxListResponse:
    """List the caller's strictly 1-to-1 private inbox notifications."""
    return notifications.list_inbox(
        auth.user.user_id, include_dismissed=include_dismissed
    )


@router.post("/inbox/{message_id}/read", response_model=InboxMutationResponse)
def mark_inbox_read(
    message_id: str,
    auth: AuthContext = Depends(require_non_agent_user),
    notifications: NotificationService = Depends(get_notification_service),
) -> InboxMutationResponse:
    """Mark one 1-to-1 notification as read."""
    try:
        return notifications.mark_read(auth.user.user_id, message_id)
    except (
        NotificationNotFoundError,
        NotificationForbiddenError,
    ) as exc:
        _raise_http(exc)
        raise  # unreachable


@router.post("/inbox/{message_id}/snooze", response_model=InboxMutationResponse)
def snooze_inbox_message(
    message_id: str,
    payload: Optional[InboxSnoozeRequest] = Body(default=None),
    auth: AuthContext = Depends(require_non_agent_user),
    notifications: NotificationService = Depends(get_notification_service),
) -> InboxMutationResponse:
    """Snooze an inbox nudge card and suppress patrol re-alerts during the snooze window."""
    minutes = payload.minutes if payload is not None else None
    try:
        return notifications.snooze_message(
            auth.user.user_id, message_id, minutes=minutes
        )
    except (
        NotificationNotFoundError,
        NotificationForbiddenError,
        NotificationValidationError,
    ) as exc:
        _raise_http(exc)
        raise  # unreachable


@router.post("/inbox/{message_id}/dismiss", response_model=InboxMutationResponse)
def dismiss_inbox_message(
    message_id: str,
    auth: AuthContext = Depends(require_non_agent_user),
    notifications: NotificationService = Depends(get_notification_service),
) -> InboxMutationResponse:
    """Dismiss a notification from the caller's active inbox."""
    try:
        return notifications.dismiss_message(auth.user.user_id, message_id)
    except (
        NotificationNotFoundError,
        NotificationForbiddenError,
    ) as exc:
        _raise_http(exc)
        raise  # unreachable


@router.post("/inbox/{message_id}/action", response_model=InboxMutationResponse)
def execute_inbox_card_action(
    message_id: str,
    payload: Optional[InboxActionRequest] = Body(default=None),
    auth: AuthContext = Depends(require_non_agent_user),
    notifications: NotificationService = Depends(get_notification_service),
) -> InboxMutationResponse:
    """Execute a card action (cancel_job, release_reservation, or snooze_idle)."""
    if payload is not None and not payload.confirm:
        raise HTTPException(status_code=400, detail="Action confirmation required")
    action = payload.action if payload is not None else None
    reason = payload.reason if payload is not None else None
    try:
        return notifications.execute_inbox_action(
            auth.user.user_id,
            message_id,
            action=action,
            reason=reason,
        )
    except (
        NotificationNotFoundError,
        NotificationForbiddenError,
        NotificationConflictError,
        NotificationValidationError,
        NotificationUpstreamError,
    ) as exc:
        _raise_http(exc)
        raise  # unreachable


@router.get("/me/notifications", response_model=NotificationPrefsView)
def get_my_notification_prefs(
    auth: AuthContext = Depends(require_non_agent_user),
    notifications: NotificationService = Depends(get_notification_service),
) -> NotificationPrefsView:
    """Fetch the caller's personal 1-to-1 notification channel preferences."""
    return notifications.get_prefs(auth.user.user_id)


@router.put("/me/notifications", response_model=NotificationPrefsView)
def update_my_notification_prefs(
    payload: NotificationPrefsUpdateRequest,
    auth: AuthContext = Depends(require_non_agent_user),
    notifications: NotificationService = Depends(get_notification_service),
) -> NotificationPrefsView:
    """Update the caller's personal 1-to-1 notification channel preferences."""
    try:
        return notifications.update_prefs(auth.user.user_id, payload)
    except NotificationValidationError as exc:
        _raise_http(exc)
        raise  # unreachable
