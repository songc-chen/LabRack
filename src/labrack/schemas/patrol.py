"""Pydantic schemas for telemetry patrol, 1-to-1 inbox, and notification prefs (#06)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

NotificationChannel = Literal["inbox", "wecom", "wxpusher", "email"]
NotificationStatus = Literal["unread", "read", "acted", "dismissed"]
NotificationCategory = Literal[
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


class InboxMessageView(BaseModel):
    """Single 1-to-1 private inbox notification card."""

    message_id: str
    recipient_user_id: str
    channel: NotificationChannel = "inbox"
    category: NotificationCategory
    title: str
    body: str
    deep_link: Optional[str] = None
    action_type: Optional[str] = None
    action_payload: Dict[str, Any] = Field(default_factory=dict)
    status: NotificationStatus
    created_at: datetime
    acted_at: Optional[datetime] = None


class InboxListResponse(BaseModel):
    """Caller's 1-to-1 inbox notifications and unread count."""

    messages: List[InboxMessageView]
    unread_count: int


class InboxMutationResponse(InboxMessageView):
    """Response returned after read/snooze/dismiss/action mutations."""

    ok: bool = True
    snoozed_until: Optional[datetime] = None
    action_executed: Optional[str] = None


class InboxSnoozeRequest(BaseModel):
    """Optional custom snooze duration in minutes."""

    minutes: Optional[int] = Field(default=None, ge=1, le=10080)


class InboxActionRequest(BaseModel):
    """Action invocation payload from a 1-to-1 inbox card."""

    action: Optional[str] = Field(default=None, min_length=1, max_length=64)
    confirm: bool = True
    reason: Optional[str] = Field(default=None, max_length=500)


class NotificationPrefsView(BaseModel):
    """Per-user 1-to-1 private notification channel configuration."""

    user_id: str
    inbox_enabled: bool = True
    wecom_user_id: Optional[str] = None
    wxpusher_uid: Optional[str] = None
    email: Optional[str] = None
    enabled_channels: List[NotificationChannel] = Field(
        default_factory=lambda: ["inbox"]
    )
    updated_at: datetime


class NotificationPrefsUpdateRequest(BaseModel):
    """Update personal 1-to-1 notification channels and endpoints."""

    inbox_enabled: Optional[bool] = None
    wecom_user_id: Optional[str] = Field(default=None, max_length=128)
    wxpusher_uid: Optional[str] = Field(default=None, max_length=128)
    email: Optional[str] = Field(default=None, max_length=254)
    enabled_channels: Optional[List[NotificationChannel]] = None


class PatrolTickResult(BaseModel):
    """Summary of one non-destructive telemetry patrol cycle."""

    ticked_at: datetime
    inspected_nodes: int
    skipped_nodes: List[str] = Field(default_factory=list)
    notifications_sent: int = 0
    alerts_by_category: Dict[str, int] = Field(default_factory=dict)
    emitted_message_ids: List[str] = Field(default_factory=list)
