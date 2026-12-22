"""Outbound WeChat ClawBot (iLink HTTPS long-polling) adapter and Seam 1 fake transport."""

from __future__ import annotations

import logging
import re
import secrets
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Literal, Optional, Sequence

import httpx

logger = logging.getLogger(__name__)

_SECRET_QUERY_RE = re.compile(
    r"(?i)((?:corpsecret|access_token|bot_token|context_token|qrcode|token|secret|apikey|api_key|password)=)([^&\s'\"\\)]+)"
)
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)([^\s'\"\\,;]+)")


def redact_secrets(text: str, extra_secrets: Sequence[Optional[str]] = ()) -> str:
    """Redact tokens, credentials, and secret-bearing query params from log/error strings."""
    if not text:
        return ""
    sanitized = _SECRET_QUERY_RE.sub(r"\1[REDACTED]", text)
    sanitized = _BEARER_RE.sub(r"\1[REDACTED]", sanitized)
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    return sanitized


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class ILinkTransportError(RuntimeError):
    """Raised when an outbound iLink HTTPS call fails (always secret-redacted)."""


@dataclass(frozen=True)
class ILinkQrSession:
    qrcode: str
    qrcode_img_content: str
    expires_at: Optional[datetime] = None


@dataclass(frozen=True)
class ILinkQrPollResult:
    status: Literal["wait", "scaned", "confirmed", "expired"]
    bot_token: Optional[str] = None
    ilink_user_id: Optional[str] = None
    bot_id: Optional[str] = None
    base_url: Optional[str] = None


@dataclass(frozen=True)
class ILinkInboundMessage:
    message_id: str
    from_user_id: str
    text: str
    context_token: Optional[str] = None
    received_at: datetime = field(default_factory=_utc_now)


@dataclass(frozen=True)
class ILinkUpdatesBatch:
    messages: List[ILinkInboundMessage]
    get_updates_buf: str = ""


@dataclass(frozen=True)
class SentILinkMessage:
    to_user_id: str
    text: str
    context_token: str
    base_url: str
    sent_at: datetime = field(default_factory=_utc_now)


class ILinkClawBotTransport(ABC):
    """Abstract outbound iLink transport (real HTTPS or Seam 1 in-memory fake)."""

    @abstractmethod
    async def start_qr_pairing(self, *, base_url: str) -> ILinkQrSession:
        """Request a new 1-to-1 ClawBot pairing QR code."""

    @abstractmethod
    async def poll_qr_status(
        self, *, base_url: str, qrcode: str
    ) -> ILinkQrPollResult:
        """Poll scan/confirmation status for a pending QR code."""

    @abstractmethod
    async def get_updates(
        self,
        *,
        base_url: str,
        bot_token: str,
        get_updates_buf: str,
        timeout_seconds: int = 35,
    ) -> ILinkUpdatesBatch:
        """Long-poll outbound iLink for new 1-to-1 user messages."""

    @abstractmethod
    async def send_message(
        self,
        *,
        base_url: str,
        bot_token: str,
        to_user_id: str,
        text: str,
        context_token: str,
    ) -> None:
        """Send a 1-to-1 text message within an active context_token window."""

    @abstractmethod
    def send_message_sync(
        self,
        *,
        base_url: str,
        bot_token: str,
        to_user_id: str,
        text: str,
        context_token: str,
    ) -> None:
        """Synchronous 1-to-1 send helper for sync NotificationService hooks."""

    async def aclose(self) -> None:
        """Release underlying HTTP resources."""


def _extract_text_from_ilink_msg(raw: Dict[str, Any]) -> str:
    items = raw.get("item_list")
    if isinstance(items, list):
        parts: List[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            text_item = item.get("text_item")
            if isinstance(text_item, dict) and isinstance(text_item.get("text"), str):
                parts.append(text_item["text"])
        if parts:
            return "\n".join(parts).strip()
    if isinstance(raw.get("text"), str):
        return raw["text"].strip()
    return ""


def _build_send_payload(
    *, to_user_id: str, text: str, context_token: str
) -> Dict[str, Any]:
    return {
        "msg": {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": f"labrack_{secrets.token_hex(8)}",
            "message_type": 2,
            "message_state": 2,
            "context_token": context_token,
            "item_list": [
                {
                    "type": 1,
                    "text_item": {"text": text},
                }
            ],
        },
        "base_info": {"channel_version": "labrack-1.0"},
    }


def _auth_headers(bot_token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {bot_token}",
        "AuthorizationType": "ilink_bot_token",
        "Content-Type": "application/json",
    }


class HttpILinkClawBotTransport(ILinkClawBotTransport):
    """Production outbound HTTPS iLink client (`https://ilinkai.weixin.qq.com`)."""

    def __init__(
        self,
        *,
        async_client: Optional[httpx.AsyncClient] = None,
        sync_client: Optional[httpx.Client] = None,
        timeout: float = 15.0,
    ) -> None:
        self._timeout = timeout
        if async_client is not None:
            self._async_client = async_client
            self._owns_async = False
        else:
            self._async_client = httpx.AsyncClient(timeout=timeout)
            self._owns_async = True
        if sync_client is not None:
            self._sync_client = sync_client
            self._owns_sync = False
        else:
            self._sync_client = httpx.Client(timeout=timeout)
            self._owns_sync = True

    async def aclose(self) -> None:
        if self._owns_async:
            await self._async_client.aclose()
        if self._owns_sync:
            self._sync_client.close()

    def close(self) -> None:
        if self._owns_sync:
            self._sync_client.close()

    async def start_qr_pairing(self, *, base_url: str) -> ILinkQrSession:
        url = f"{base_url.rstrip('/')}/ilink/bot/get_bot_qrcode"
        try:
            resp = await self._async_client.get(url, params={"bot_type": "3"})
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            msg = redact_secrets(f"iLink get_bot_qrcode failed: {exc}")
            logger.warning("%s", msg)
            raise ILinkTransportError(msg) from exc

        qrcode = str(data.get("qrcode") or "").strip()
        img = str(data.get("qrcode_img_content") or "").strip()
        if not qrcode:
            raise ILinkTransportError("iLink get_bot_qrcode returned an empty qrcode")
        return ILinkQrSession(qrcode=qrcode, qrcode_img_content=img)

    async def poll_qr_status(
        self, *, base_url: str, qrcode: str
    ) -> ILinkQrPollResult:
        url = f"{base_url.rstrip('/')}/ilink/bot/get_qrcode_status"
        try:
            resp = await self._async_client.get(
                url,
                params={"qrcode": qrcode},
                headers={"iLink-App-ClientVersion": "1"},
                timeout=max(40.0, self._timeout),
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            msg = redact_secrets(f"iLink get_qrcode_status failed: {exc}", [qrcode])
            logger.warning("%s", msg)
            raise ILinkTransportError(msg) from exc

        raw_status = str(data.get("status") or "wait").strip().lower()
        if raw_status not in {"wait", "scaned", "confirmed", "expired"}:
            raw_status = "wait"
        return ILinkQrPollResult(
            status=raw_status,  # type: ignore[arg-type]
            bot_token=(str(data["bot_token"]).strip() if data.get("bot_token") else None),
            ilink_user_id=(
                str(data["ilink_user_id"]).strip() if data.get("ilink_user_id") else None
            ),
            bot_id=(
                str(data["ilink_bot_id"]).strip() if data.get("ilink_bot_id") else None
            ),
            base_url=(str(data["baseurl"]).strip() if data.get("baseurl") else None),
        )

    async def get_updates(
        self,
        *,
        base_url: str,
        bot_token: str,
        get_updates_buf: str,
        timeout_seconds: int = 35,
    ) -> ILinkUpdatesBatch:
        url = f"{base_url.rstrip('/')}/ilink/bot/getupdates"
        payload = {
            "get_updates_buf": get_updates_buf,
            "base_info": {"channel_version": "labrack-1.0"},
        }
        try:
            resp = await self._async_client.post(
                url,
                headers=_auth_headers(bot_token),
                json=payload,
                timeout=float(max(5, timeout_seconds + 5)),
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            msg = redact_secrets(f"iLink getupdates failed: {exc}", [bot_token])
            logger.warning("%s", msg)
            raise ILinkTransportError(msg) from exc

        ret = data.get("ret", 0)
        if ret not in (0, None):
            err = redact_secrets(
                f"iLink getupdates returned ret={ret} errmsg={data.get('errmsg', '')}",
                [bot_token],
            )
            logger.warning("%s", err)
            raise ILinkTransportError(err)

        raw_msgs = data.get("msgs") or []
        parsed: List[ILinkInboundMessage] = []
        now = _utc_now()
        for idx, raw in enumerate(raw_msgs):
            if not isinstance(raw, dict):
                continue
            from_uid = str(raw.get("from_user_id") or "").strip()
            msg_id = str(
                raw.get("message_id")
                or raw.get("seq")
                or raw.get("client_id")
                or f"ilink_{int(now.timestamp())}_{idx}"
            ).strip()
            text = _extract_text_from_ilink_msg(raw)
            ctx_tok = raw.get("context_token")
            parsed.append(
                ILinkInboundMessage(
                    message_id=msg_id,
                    from_user_id=from_uid,
                    text=text,
                    context_token=str(ctx_tok).strip() if ctx_tok else None,
                    received_at=now,
                )
            )
        new_buf = str(data.get("get_updates_buf") or get_updates_buf)
        return ILinkUpdatesBatch(messages=parsed, get_updates_buf=new_buf)

    async def send_message(
        self,
        *,
        base_url: str,
        bot_token: str,
        to_user_id: str,
        text: str,
        context_token: str,
    ) -> None:
        url = f"{base_url.rstrip('/')}/ilink/bot/sendmessage"
        payload = _build_send_payload(
            to_user_id=to_user_id, text=text, context_token=context_token
        )
        try:
            resp = await self._async_client.post(
                url,
                headers=_auth_headers(bot_token),
                json=payload,
                timeout=self._timeout,
            )
            resp.raise_for_status()
            data = resp.json() if resp.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            msg = redact_secrets(
                f"iLink sendmessage failed: {exc}", [bot_token, context_token]
            )
            logger.warning("%s", msg)
            raise ILinkTransportError(msg) from exc

        ret = data.get("ret", 0) if isinstance(data, dict) else 0
        if ret not in (0, None):
            err = redact_secrets(
                f"iLink sendmessage returned ret={ret} errmsg={data.get('errmsg', '')}",
                [bot_token, context_token],
            )
            logger.warning("%s", err)
            raise ILinkTransportError(err)

    def send_message_sync(
        self,
        *,
        base_url: str,
        bot_token: str,
        to_user_id: str,
        text: str,
        context_token: str,
    ) -> None:
        url = f"{base_url.rstrip('/')}/ilink/bot/sendmessage"
        payload = _build_send_payload(
            to_user_id=to_user_id, text=text, context_token=context_token
        )
        try:
            resp = self._sync_client.post(
                url,
                headers=_auth_headers(bot_token),
                json=payload,
                timeout=self._timeout,
            )
            resp.raise_for_status()
            data = resp.json() if resp.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            msg = redact_secrets(
                f"iLink sendmessage failed: {exc}", [bot_token, context_token]
            )
            logger.warning("%s", msg)
            raise ILinkTransportError(msg) from exc

        ret = data.get("ret", 0) if isinstance(data, dict) else 0
        if ret not in (0, None):
            err = redact_secrets(
                f"iLink sendmessage returned ret={ret} errmsg={data.get('errmsg', '')}",
                [bot_token, context_token],
            )
            logger.warning("%s", err)
            raise ILinkTransportError(err)


class FakeILinkClawBotTransport(ILinkClawBotTransport):
    """In-memory fake iLink transport for deterministic Seam 1 testing."""

    def __init__(self) -> None:
        self._qr_counter = 0
        self._qr_results: Dict[str, ILinkQrPollResult] = {}
        self._inbound: Dict[str, Deque[ILinkInboundMessage]] = {}
        self.sent_messages: List[SentILinkMessage] = []
        self._next_send_error: Optional[str] = None
        self._next_poll_error: Optional[str] = None

    def confirm_qr(
        self,
        qrcode: str,
        *,
        bot_token: str,
        ilink_user_id: str,
        bot_id: Optional[str] = "bot_fake",
        base_url: Optional[str] = None,
    ) -> None:
        self._qr_results[qrcode] = ILinkQrPollResult(
            status="confirmed",
            bot_token=bot_token,
            ilink_user_id=ilink_user_id,
            bot_id=bot_id,
            base_url=base_url,
        )

    def expire_qr(self, qrcode: str) -> None:
        self._qr_results[qrcode] = ILinkQrPollResult(status="expired")

    def push_inbound(self, bot_token: str, message: ILinkInboundMessage) -> None:
        self._inbound.setdefault(bot_token, deque()).append(message)

    def fail_next_send(self, raw_error: str) -> None:
        self._next_send_error = raw_error

    def fail_next_poll(self, raw_error: str) -> None:
        self._next_poll_error = raw_error

    async def start_qr_pairing(self, *, base_url: str) -> ILinkQrSession:
        self._qr_counter += 1
        code = f"fake_qr_{self._qr_counter}"
        self._qr_results[code] = ILinkQrPollResult(status="wait")
        return ILinkQrSession(
            qrcode=code,
            qrcode_img_content=f"{base_url.rstrip('/')}/qr/{code}",
        )

    async def poll_qr_status(
        self, *, base_url: str, qrcode: str
    ) -> ILinkQrPollResult:
        return self._qr_results.get(qrcode, ILinkQrPollResult(status="expired"))

    async def get_updates(
        self,
        *,
        base_url: str,
        bot_token: str,
        get_updates_buf: str,
        timeout_seconds: int = 35,
    ) -> ILinkUpdatesBatch:
        if self._next_poll_error is not None:
            raw = self._next_poll_error
            self._next_poll_error = None
            msg = redact_secrets(raw, [bot_token])
            logger.warning("%s", msg)
            raise ILinkTransportError(msg)

        queue = self._inbound.get(bot_token)
        msgs: List[ILinkInboundMessage] = []
        if queue:
            while queue:
                msgs.append(queue.popleft())
        next_buf = f"buf_{len(msgs)}" if msgs else get_updates_buf
        return ILinkUpdatesBatch(messages=msgs, get_updates_buf=next_buf)

    async def send_message(
        self,
        *,
        base_url: str,
        bot_token: str,
        to_user_id: str,
        text: str,
        context_token: str,
    ) -> None:
        self.send_message_sync(
            base_url=base_url,
            bot_token=bot_token,
            to_user_id=to_user_id,
            text=text,
            context_token=context_token,
        )

    def send_message_sync(
        self,
        *,
        base_url: str,
        bot_token: str,
        to_user_id: str,
        text: str,
        context_token: str,
    ) -> None:
        if self._next_send_error is not None:
            raw = self._next_send_error
            self._next_send_error = None
            msg = redact_secrets(raw, [bot_token, context_token])
            logger.warning("%s", msg)
            raise ILinkTransportError(msg)
        self.sent_messages.append(
            SentILinkMessage(
                to_user_id=to_user_id,
                text=text,
                context_token=context_token,
                base_url=base_url,
                sent_at=_utc_now(),
            )
        )
