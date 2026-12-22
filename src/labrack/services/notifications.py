"""Strict 1-to-1 private notification service and inbox action handler (#06)."""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from labrack.adapters.ilink_clawbot import redact_secrets
from labrack.adapters.ports import AdapterError, PrivateNotifier, SlurmAdapter
from labrack.config import HelperConfig
from labrack.identity import IdentityResolver
from labrack.models import NotificationMessage
from labrack.schemas.patrol import (
    InboxListResponse,
    InboxMessageView,
    InboxMutationResponse,
    NotificationCategory,
    NotificationChannel,
    NotificationPrefsUpdateRequest,
    NotificationPrefsView,
)
from labrack.store import (
    NotificationPrefsRecord,
    NotificationRecord,
    OperationalStore,
    PatrolStateRecord,
)

ClockFn = Callable[[], datetime]
logger = logging.getLogger(__name__)

_ALLOWED_CHANNELS = ("inbox", "wecom", "wxpusher", "email")
_DISALLOWED_RECIPIENT_TOKENS = {
    "all",
    "@all",
    "everyone",
    "@everyone",
    "group",
    "broadcast",
    "channel",
    "@channel",
    "here",
    "@here",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class NotificationNotFoundError(LookupError):
    """Raised when a target notification or job does not exist (404)."""


class NotificationForbiddenError(PermissionError):
    """Raised when a caller attempts to access another user's private inbox item (403)."""


class NotificationConflictError(RuntimeError):
    """Raised when an inbox card action was already executed (409)."""


class NotificationValidationError(ValueError):
    """Raised on invalid channel config, broadcast target, or unsupported action (400)."""


class NotificationUpstreamError(RuntimeError):
    """Raised when Slurm rejects or cannot execute an inbox action (503)."""


def validate_single_recipient(target: str, *, field_name: str = "recipient_user_id") -> str:
    """Enforce strictly 1-to-1 targets and reject group/broadcast/multi-recipient tokens."""
    cleaned = target.strip()
    lowered = cleaned.lower()
    if (
        not cleaned
        or lowered in _DISALLOWED_RECIPIENT_TOKENS
        or lowered.startswith("@")
        or any(sep in cleaned for sep in (",", ";", "|"))
        or any(ch.isspace() for ch in cleaned)
    ):
        raise NotificationValidationError(
            f"Broadcast or group target is disallowed for {field_name}: {target!r}"
        )
    return cleaned


class NotificationService:
    """Delivers strict 1-to-1 notifications, persists inbox state, and executes card actions."""

    def __init__(
        self,
        *,
        config: HelperConfig,
        store: OperationalStore,
        notifier: PrivateNotifier,
        slurm: Optional[SlurmAdapter] = None,
        identity: Optional[IdentityResolver] = None,
        clock: ClockFn = _utc_now,
        wechat_push_hook: Optional[Callable[..., bool]] = None,
    ) -> None:
        self._config = config
        self._store = store
        self._notifier = notifier
        self._slurm = slurm
        self._identity = identity or IdentityResolver(config.users)
        self._clock = clock
        self._wechat_push_hook = wechat_push_hook

    def set_wechat_push_hook(self, hook: Optional[Callable[..., bool]]) -> None:
        """Attach an optional active-window 1-to-1 WeChat ClawBot push hook."""
        self._wechat_push_hook = hook

    # ------------------------------------------------------------------
    # 1-to-1 Dispatch
    # ------------------------------------------------------------------

    def send_private_notification(
        self,
        *,
        recipient_user_id: str,
        category: NotificationCategory,
        title: str,
        body: str,
        deep_link: Optional[str] = None,
        action_type: Optional[str] = None,
        action_payload: Optional[Dict[str, Any]] = None,
    ) -> InboxMessageView:
        """Persist a 1-to-1 notification and dispatch to enabled personal channels.

        Notifier backend failures degrade silently (logged only) and never abort
        callers, patrol ticks, or scheduling APIs.
        """
        canonical_recipient = validate_single_recipient(
            recipient_user_id, field_name="recipient_user_id"
        )
        now = self._clock()
        message_id = f"msg_{secrets.token_hex(10)}"
        payload = dict(action_payload or {})

        record = NotificationRecord(
            message_id=message_id,
            recipient_user_id=canonical_recipient,
            channel="inbox",
            category=category,
            title=title,
            body=body,
            deep_link=deep_link,
            action_type=action_type,
            action_payload=payload,
            status="unread",
            created_at=now,
            acted_at=None,
        )
        self._store.create_notification(record)

        prefs = self.get_prefs(canonical_recipient)
        channels_to_dispatch: List[NotificationChannel] = list(prefs.enabled_channels)
        if prefs.inbox_enabled and "inbox" not in channels_to_dispatch:
            channels_to_dispatch.insert(0, "inbox")
        if not prefs.inbox_enabled:
            channels_to_dispatch = [ch for ch in channels_to_dispatch if ch != "inbox"]

        for channel in channels_to_dispatch:
            if channel == "wecom" and prefs.wecom_user_id:
                validate_single_recipient(prefs.wecom_user_id, field_name="wecom_user_id")
            elif channel == "wxpusher" and prefs.wxpusher_uid:
                validate_single_recipient(prefs.wxpusher_uid, field_name="wxpusher_uid")
            elif channel == "email" and prefs.email:
                validate_single_recipient(prefs.email, field_name="email")

            msg = NotificationMessage(
                message_id=message_id,
                recipient_user_id=canonical_recipient,
                channel=channel,
                category=category,
                title=title,
                body=body,
                deep_link=deep_link,
                action_type=action_type,
                action_payload=payload,
                status="unread",
                created_at=now,
                acted_at=None,
            )
            try:
                self._notifier.send(msg)
            except Exception as exc:  # noqa: BLE001 - silent degradation by contract
                logger.warning(
                    "Private notification delivery degraded silently for user=%s channel=%s: %s",
                    canonical_recipient,
                    channel,
                    redact_secrets(str(exc)),
                )

        if self._wechat_push_hook is not None:
            try:
                try:
                    self._wechat_push_hook(
                        canonical_recipient,
                        title=title,
                        body=body,
                        deep_link=deep_link,
                        category=category,
                        action_payload=payload,
                        message_id=message_id,
                    )
                except TypeError:
                    self._wechat_push_hook(
                        canonical_recipient,
                        title=title,
                        body=body,
                        deep_link=deep_link,
                    )
            except Exception as exc:  # noqa: BLE001 - silent degradation by contract
                logger.warning(
                    "WeChat ClawBot push hook degraded silently for user=%s: %s",
                    canonical_recipient,
                    redact_secrets(str(exc)),
                )

        return self._to_view(record)

    # ------------------------------------------------------------------
    # Inbox queries & lifecycle
    # ------------------------------------------------------------------

    def list_inbox(
        self,
        user_id: str,
        *,
        include_dismissed: bool = False,
        limit: int = 100,
    ) -> InboxListResponse:
        visible = self._store.list_notifications(
            user_id, limit=limit, include_dismissed=include_dismissed
        )
        unread_count = self._store.count_unread(user_id)
        return InboxListResponse(
            messages=[self._to_view(r) for r in visible],
            unread_count=unread_count,
        )

    def _get_owned_record(self, user_id: str, message_id: str) -> NotificationRecord:
        record = self._store.get_notification(message_id)
        if record is None:
            raise NotificationNotFoundError(f"Notification {message_id} not found")
        if record.recipient_user_id != user_id:
            raise NotificationForbiddenError(
                "Cannot access or mutate another user's private notification"
            )
        return record

    def mark_read(self, user_id: str, message_id: str) -> InboxMutationResponse:
        record = self._get_owned_record(user_id, message_id)
        if record.status == "unread":
            updated = self._store.update_notification_status(message_id, status="read")
            assert updated is not None
            record = updated
        return self._to_mutation_response(record)

    def dismiss_message(self, user_id: str, message_id: str) -> InboxMutationResponse:
        self._get_owned_record(user_id, message_id)
        updated = self._store.update_notification_status(message_id, status="dismissed")
        assert updated is not None
        return self._to_mutation_response(updated)

    def snooze_message(
        self,
        user_id: str,
        message_id: str,
        *,
        minutes: Optional[int] = None,
    ) -> InboxMutationResponse:
        record = self._get_owned_record(user_id, message_id)
        now = self._clock()
        snooze_minutes = (
            minutes if minutes is not None else self._config.policy.idle_snooze_minutes
        )
        snoozed_until = now + timedelta(minutes=snooze_minutes)

        dedup_key = record.action_payload.get("dedup_key")
        if isinstance(dedup_key, str) and dedup_key:
            existing_state = self._store.get_patrol_state(dedup_key)
            if existing_state is not None:
                self._store.upsert_patrol_state(
                    PatrolStateRecord(
                        dedup_key=existing_state.dedup_key,
                        category=existing_state.category,
                        node_id=existing_state.node_id,
                        target_id=existing_state.target_id,
                        first_seen_at=existing_state.first_seen_at,
                        last_notified_at=existing_state.last_notified_at or record.created_at,
                        snoozed_until=snoozed_until,
                        consecutive_samples=existing_state.consecutive_samples,
                        updated_at=now,
                    )
                )
            else:
                node_id = str(record.action_payload.get("node_id") or "")
                target_id = str(
                    record.action_payload.get("job_id")
                    or record.action_payload.get("reservation_name")
                    or message_id
                )
                self._store.upsert_patrol_state(
                    PatrolStateRecord(
                        dedup_key=dedup_key,
                        category=record.category,
                        node_id=node_id,
                        target_id=target_id,
                        first_seen_at=record.created_at,
                        last_notified_at=record.created_at,
                        snoozed_until=snoozed_until,
                        consecutive_samples=1,
                        updated_at=now,
                    )
                )

        updated = self._store.update_notification_status(
            message_id, status="acted", acted_at=now
        )
        assert updated is not None
        return self._to_mutation_response(
            updated, snoozed_until=snoozed_until, action_executed="snooze_idle"
        )

    def execute_inbox_action(
        self,
        user_id: str,
        message_id: str,
        *,
        action: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> InboxMutationResponse:
        record = self._get_owned_record(user_id, message_id)
        if record.status == "acted":
            raise NotificationConflictError(
                "Action has already been completed for this notification"
            )

        resolved_action = (action or record.action_type or "").strip()
        if not resolved_action:
            raise NotificationValidationError("No executable action specified for notification")

        if resolved_action in {"snooze_idle", "snooze"}:
            return self.snooze_message(user_id, message_id)

        now = self._clock()
        if resolved_action == "cancel_job":
            if self._slurm is None:
                raise NotificationUpstreamError("Slurm adapter unavailable")
            node_id = record.action_payload.get("node_id")
            job_id = record.action_payload.get("job_id")
            if not isinstance(node_id, str) or not isinstance(job_id, str):
                raise NotificationValidationError(
                    "Notification is missing node_id or job_id payload"
                )
            try:
                job = self._slurm.get_job(node_id, job_id)
            except AdapterError as exc:
                raise NotificationUpstreamError(str(exc)) from exc
            if job is None:
                raise NotificationNotFoundError(
                    f"Job {job_id} not found on workstation {node_id}"
                )
            job_owner = self._identity.resolve(node_id, job.local_username)
            if job_owner.user_id != user_id and not self._identity.is_admin(user_id):
                raise NotificationForbiddenError(
                    "Only the job owner or an administrator can cancel this job"
                )
            try:
                if job.lease_id:
                    raise NotificationValidationError("Use lease release for interactive allocations")
                self._slurm.cancel_job(node_id, job_id)
            except AdapterError as exc:
                raise NotificationUpstreamError(str(exc)) from exc
            self._store.append_audit_log(
                audit_id=f"aud_{secrets.token_hex(10)}",
                actor_user_id=user_id,
                action="cancel_job",
                node_id=node_id,
                target_id=job_id,
                reason=reason or "Cancelled via 1-to-1 inbox nudge",
                details={
                    "source": "inbox",
                    "message_id": message_id,
                    "category": record.category,
                },
                created_at=now,
            )
            updated = self._store.update_notification_status(
                message_id, status="acted", acted_at=now
            )
            assert updated is not None
            return self._to_mutation_response(updated, action_executed="cancel_job")

        if resolved_action == "release_reservation":
            raise NotificationValidationError(
                "Exclusive Reservations have been retired; use Interactive Leases instead."
            )

        raise NotificationValidationError(
            f"Unsupported inbox action: {resolved_action!r}"
        )

    # ------------------------------------------------------------------
    # Notification Preferences
    # ------------------------------------------------------------------

    def get_prefs(self, user_id: str) -> NotificationPrefsView:
        stored = self._store.get_notification_prefs(user_id)
        if stored is not None:
            channels: List[NotificationChannel] = [
                ch for ch in stored.enabled_channels if ch in _ALLOWED_CHANNELS
            ]  # type: ignore[misc]
            return NotificationPrefsView(
                user_id=stored.user_id,
                inbox_enabled=stored.inbox_enabled,
                wecom_user_id=stored.wecom_user_id,
                wxpusher_uid=stored.wxpusher_uid,
                email=stored.email,
                enabled_channels=channels,
                updated_at=stored.updated_at,
            )

        user_cfg = self._identity.get_user(user_id)
        wecom_user_id = user_cfg.wecom_user_id if user_cfg else None
        wxpusher_uid = user_cfg.wxpusher_uid if user_cfg else None
        email = user_cfg.email if user_cfg else None

        default_channels: List[NotificationChannel] = ["inbox"]
        if wecom_user_id:
            default_channels.append("wecom")
        if wxpusher_uid:
            default_channels.append("wxpusher")
        if email:
            default_channels.append("email")

        return NotificationPrefsView(
            user_id=user_id,
            inbox_enabled=True,
            wecom_user_id=wecom_user_id,
            wxpusher_uid=wxpusher_uid,
            email=email,
            enabled_channels=default_channels,
            updated_at=self._clock(),
        )

    def _assert_target_not_owned_by_other(
        self,
        *,
        user_id: str,
        field: str,
        value: str,
    ) -> None:
        for cfg_user in self._config.users:
            if cfg_user.user_id == user_id:
                continue
            existing_cfg_val = getattr(cfg_user, field, None)
            if isinstance(existing_cfg_val, str) and existing_cfg_val.strip() == value:
                raise NotificationValidationError(
                    f"Cross-user target override is disallowed for {field}"
                )
        other = self._store.find_other_user_with_notification_target(
            exclude_user_id=user_id,
            field=field,  # type: ignore[arg-type]
            value=value,
        )
        if other is not None:
            raise NotificationValidationError(
                f"Cross-user target override is disallowed for {field}"
            )

    def update_prefs(
        self, user_id: str, payload: NotificationPrefsUpdateRequest
    ) -> NotificationPrefsView:
        current = self.get_prefs(user_id)
        fields_set = payload.model_fields_set

        wecom_user_id = current.wecom_user_id
        if "wecom_user_id" in fields_set:
            if payload.wecom_user_id is None or not payload.wecom_user_id.strip():
                wecom_user_id = None
            else:
                wecom_user_id = validate_single_recipient(
                    payload.wecom_user_id, field_name="wecom_user_id"
                )
                self._assert_target_not_owned_by_other(
                    user_id=user_id, field="wecom_user_id", value=wecom_user_id
                )

        wxpusher_uid = current.wxpusher_uid
        if "wxpusher_uid" in fields_set:
            if payload.wxpusher_uid is None or not payload.wxpusher_uid.strip():
                wxpusher_uid = None
            else:
                wxpusher_uid = validate_single_recipient(
                    payload.wxpusher_uid, field_name="wxpusher_uid"
                )
                self._assert_target_not_owned_by_other(
                    user_id=user_id, field="wxpusher_uid", value=wxpusher_uid
                )

        email = current.email
        if "email" in fields_set:
            if payload.email is None or not payload.email.strip():
                email = None
            else:
                email = validate_single_recipient(payload.email, field_name="email")
                self._assert_target_not_owned_by_other(
                    user_id=user_id, field="email", value=email
                )

        channels: List[NotificationChannel] = list(current.enabled_channels)
        if "enabled_channels" in fields_set and payload.enabled_channels is not None:
            deduped: List[NotificationChannel] = []
            for ch in payload.enabled_channels:
                if ch not in _ALLOWED_CHANNELS:
                    raise NotificationValidationError(f"Unsupported channel: {ch!r}")
                if ch not in deduped:
                    deduped.append(ch)
            channels = deduped

        inbox_enabled = current.inbox_enabled
        if "inbox_enabled" in fields_set and payload.inbox_enabled is not None:
            inbox_enabled = payload.inbox_enabled
            if inbox_enabled and "inbox" not in channels:
                channels.insert(0, "inbox")
            elif not inbox_enabled:
                channels = [ch for ch in channels if ch != "inbox"]
        elif "enabled_channels" in fields_set and payload.enabled_channels is not None:
            inbox_enabled = "inbox" in channels

        now = self._clock()
        saved = self._store.upsert_notification_prefs(
            NotificationPrefsRecord(
                user_id=user_id,
                inbox_enabled=inbox_enabled,
                wecom_user_id=wecom_user_id,
                wxpusher_uid=wxpusher_uid,
                email=email,
                enabled_channels=list(channels),
                updated_at=now,
            )
        )
        return NotificationPrefsView(
            user_id=saved.user_id,
            inbox_enabled=saved.inbox_enabled,
            wecom_user_id=saved.wecom_user_id,
            wxpusher_uid=saved.wxpusher_uid,
            email=saved.email,
            enabled_channels=channels,
            updated_at=saved.updated_at,
        )

    # ------------------------------------------------------------------
    # Mapping helpers
    # ------------------------------------------------------------------

    def _card_payload(self, record: NotificationRecord) -> Dict[str, Any]:
        payload = dict(record.action_payload)
        if record.category != "admin_request" or payload.get("type") != "lease.review_requested":
            return payload

        data = dict(payload.get("data") or {})
        if not data.get("owner_id") and any(
            user.user_id == record.recipient_user_id and user.is_admin for user in self._config.users
        ):
            owner = self._store.review_card_owner(record.message_id, record.recipient_user_id)
            if owner:
                data["owner_id"] = owner
        if not data.get("owner_id") or record.status in {"acted", "dismissed"}:
            data["actions"] = []
        return {**payload, "data": data}

    def _to_view(self, record: NotificationRecord) -> InboxMessageView:
        return InboxMessageView(
            message_id=record.message_id,
            recipient_user_id=record.recipient_user_id,
            channel=record.channel,  # type: ignore[arg-type]
            category=record.category,  # type: ignore[arg-type]
            title=record.title,
            body=record.body,
            deep_link=record.deep_link,
            action_type=record.action_type,
            action_payload=self._card_payload(record),
            status=record.status,
            created_at=record.created_at,
            acted_at=record.acted_at,
        )

    def _to_mutation_response(
        self,
        record: NotificationRecord,
        *,
        snoozed_until: Optional[datetime] = None,
        action_executed: Optional[str] = None,
    ) -> InboxMutationResponse:
        return InboxMutationResponse(
            ok=True,
            message_id=record.message_id,
            recipient_user_id=record.recipient_user_id,
            channel=record.channel,  # type: ignore[arg-type]
            category=record.category,  # type: ignore[arg-type]
            title=record.title,
            body=record.body,
            deep_link=record.deep_link,
            action_type=record.action_type,
            action_payload=self._card_payload(record),
            status=record.status,
            created_at=record.created_at,
            acted_at=record.acted_at,
            snoozed_until=snoozed_until,
            action_executed=action_executed,
        )
