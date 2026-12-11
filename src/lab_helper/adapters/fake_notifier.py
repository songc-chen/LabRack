"""In-memory strict 1-to-1 Private Notification Sink for Seam 1 testing."""

from __future__ import annotations

from typing import List

from lab_helper.adapters.ports import NotificationDeliveryError
from lab_helper.models import NotificationMessage

_DISALLOWED_RECIPIENT_TOKENS = {"all", "@all", "everyone", "@everyone", "group", "broadcast"}


class InMemoryPrivateNotifier:
    """Records every 1-to-1 private notification and rejects broadcast targets."""

    def __init__(self, *, offline: bool = False) -> None:
        self.offline = offline
        self.messages: List[NotificationMessage] = []

    def send(self, message: NotificationMessage) -> None:
        normalized_recipient = message.recipient_user_id.strip().lower()
        if not normalized_recipient or normalized_recipient in _DISALLOWED_RECIPIENT_TOKENS:
            raise ValueError(
                f"Broadcast or group notification target is disallowed: {message.recipient_user_id!r}"
            )
        if self.offline:
            raise NotificationDeliveryError("Private notification backend is offline")
        self.messages.append(message.model_copy(deep=True))

    def messages_for(self, user_id: str) -> List[NotificationMessage]:
        return [msg for msg in self.messages if msg.recipient_user_id == user_id]

    def clear(self) -> None:
        self.messages.clear()
