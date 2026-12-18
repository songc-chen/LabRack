"""Production 1-to-1 private notification channel adapter (Inbox, WeCom, WxPusher, Email)."""

from __future__ import annotations

import os
import smtplib
from email.message import EmailMessage
from typing import Any, Callable, Dict, Optional

import httpx

from labrack.adapters.ilink_clawbot import redact_secrets
from labrack.adapters.ports import NotificationDeliveryError
from labrack.config import HelperConfig
from labrack.identity import IdentityResolver
from labrack.models import NotificationMessage
from labrack.store import OperationalStore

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

SmtpFactory = Callable[[str, int, float], Any]


def _validate_single_target(target: Optional[str], *, field_name: str) -> str:
    if target is None:
        raise NotificationDeliveryError(f"Missing target address for {field_name}")
    cleaned = target.strip()
    lowered = cleaned.lower()
    if (
        not cleaned
        or lowered in _DISALLOWED_RECIPIENT_TOKENS
        or lowered.startswith("@")
        or any(sep in cleaned for sep in (",", ";", "|"))
        or any(ch.isspace() for ch in cleaned)
    ):
        raise ValueError(
            f"Broadcast or multi-recipient target is disallowed for {field_name}: {target!r}"
        )
    return cleaned


def _default_smtp_factory(host: str, port: int, timeout: float) -> smtplib.SMTP:
    return smtplib.SMTP(host, port, timeout=timeout)


class Route2PrivateNotifier:
    """Strict 1-to-1 PrivateNotifier supporting inbox, WeCom App, WxPusher, and SMTP email."""

    def __init__(
        self,
        config: HelperConfig,
        store: Optional[OperationalStore] = None,
        *,
        http_client: Optional[httpx.Client] = None,
        transport: Optional[httpx.BaseTransport] = None,
        smtp_factory: Optional[SmtpFactory] = None,
        timeout: float = 10.0,
    ) -> None:
        self._config = config
        self._store = store
        self._identity = IdentityResolver(config.users)
        self._smtp_factory = smtp_factory or _default_smtp_factory
        self._timeout = timeout
        if http_client is not None:
            self._client = http_client
            self._owns_client = False
        else:
            self._client = httpx.Client(transport=transport, timeout=timeout)
            self._owns_client = True

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def send(self, message: NotificationMessage) -> None:
        recipient_user_id = _validate_single_target(
            message.recipient_user_id, field_name="recipient_user_id"
        )

        if message.channel == "inbox":
            # Persisted directly to SQLite `notifications` by NotificationService.
            return

        wecom_user_id, wxpusher_uid, email_addr = self._resolve_addresses(
            recipient_user_id
        )

        if message.channel == "wecom":
            self._send_wecom(message, wecom_user_id)
        elif message.channel == "wxpusher":
            self._send_wxpusher(message, wxpusher_uid)
        elif message.channel == "email":
            self._send_email(message, email_addr)
        else:
            raise NotificationDeliveryError(
                f"Unsupported notification channel: {message.channel!r}"
            )

    def _resolve_addresses(
        self, user_id: str
    ) -> tuple[Optional[str], Optional[str], Optional[str]]:
        if self._store is not None:
            prefs = self._store.get_notification_prefs(user_id)
            if prefs is not None:
                return prefs.wecom_user_id, prefs.wxpusher_uid, prefs.email

        user_cfg = self._identity.get_user(user_id)
        if user_cfg is not None:
            return user_cfg.wecom_user_id, user_cfg.wxpusher_uid, user_cfg.email
        return None, None, None

    def _format_text(self, message: NotificationMessage) -> str:
        parts = [message.title, "", message.body]
        base = (self._config.notifications.public_base_url or "").rstrip("/")
        if message.deep_link:
            link = (
                f"{base}{message.deep_link}"
                if base and message.deep_link.startswith("/")
                else message.deep_link
            )
            parts.extend(["", f"Open: {link}"])
        return "\n".join(parts)

    def _send_wecom(
        self, message: NotificationMessage, wecom_user_id: Optional[str]
    ) -> None:
        target = _validate_single_target(wecom_user_id, field_name="wecom_user_id")
        cfg = self._config.notifications
        secret = (
            os.environ.get(cfg.wecom_secret_env, "").strip()
            if cfg.wecom_secret_env
            else ""
        )
        if not cfg.wecom_corp_id or not cfg.wecom_agent_id or not secret:
            raise NotificationDeliveryError(
                "WeCom App credentials are not configured"
            )

        try:
            token_resp = self._client.get(
                "https://qyapi.weixin.qq.com/cgi-bin/gettoken",
                params={"corpid": cfg.wecom_corp_id, "corpsecret": secret},
            )
            token_resp.raise_for_status()
            token_data = token_resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise NotificationDeliveryError(
                redact_secrets(f"Failed acquiring WeCom access token: {exc}", [secret])
            ) from exc

        if token_data.get("errcode", 0) != 0 or not token_data.get("access_token"):
            raise NotificationDeliveryError(
                redact_secrets(
                    f"WeCom gettoken error: {token_data.get('errmsg', 'unknown')}",
                    [secret],
                )
            )

        access_token = str(token_data["access_token"])
        agent_id: Any = (
            int(cfg.wecom_agent_id)
            if str(cfg.wecom_agent_id).isdigit()
            else cfg.wecom_agent_id
        )
        payload: Dict[str, Any] = {
            "touser": target,
            "msgtype": "text",
            "agentid": agent_id,
            "text": {"content": self._format_text(message)},
            "safe": 0,
        }
        try:
            send_resp = self._client.post(
                "https://qyapi.weixin.qq.com/cgi-bin/message/send",
                params={"access_token": access_token},
                json=payload,
            )
            send_resp.raise_for_status()
            send_data = send_resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise NotificationDeliveryError(
                redact_secrets(
                    f"Failed sending WeCom private message: {exc}",
                    [secret, access_token],
                )
            ) from exc

        if send_data.get("errcode", 0) != 0:
            raise NotificationDeliveryError(
                redact_secrets(
                    f"WeCom message/send error: {send_data.get('errmsg', 'unknown')}",
                    [secret, access_token],
                )
            )
        if send_data.get("invaliduser") or send_data.get("unlicenseduser"):
            raise NotificationDeliveryError(
                "WeCom message/send rejected recipient (invaliduser/unlicenseduser)"
            )

    def _send_wxpusher(
        self, message: NotificationMessage, wxpusher_uid: Optional[str]
    ) -> None:
        target = _validate_single_target(wxpusher_uid, field_name="wxpusher_uid")
        cfg = self._config.notifications
        app_token = (
            os.environ.get(cfg.wxpusher_app_token_env, "").strip()
            if cfg.wxpusher_app_token_env
            else ""
        )
        if not app_token:
            raise NotificationDeliveryError(
                "WxPusher app token is not configured"
            )

        payload = {
            "appToken": app_token,
            "content": self._format_text(message),
            "summary": message.title[:100],
            "contentType": 1,
            "uids": [target],
        }
        try:
            resp = self._client.post(
                "https://wxpusher.zjiecode.com/api/send/message",
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise NotificationDeliveryError(
                redact_secrets(
                    f"Failed sending WxPusher private message: {exc}", [app_token]
                )
            ) from exc

        if data.get("code") not in (None, 1000) and not data.get("success", False):
            raise NotificationDeliveryError(
                f"WxPusher send error: {data.get('msg', 'unknown')}"
            )

    def _send_email(
        self, message: NotificationMessage, email_addr: Optional[str]
    ) -> None:
        target = _validate_single_target(email_addr, field_name="email")
        cfg = self._config.notifications
        if not cfg.smtp_host or not cfg.smtp_from:
            raise NotificationDeliveryError(
                "SMTP host or sender address is not configured"
            )

        email_msg = EmailMessage()
        email_msg["From"] = cfg.smtp_from
        email_msg["To"] = target
        email_msg["Subject"] = message.title
        email_msg.set_content(self._format_text(message))

        try:
            with self._smtp_factory(cfg.smtp_host, cfg.smtp_port, self._timeout) as smtp:
                smtp.send_message(email_msg)
        except (smtplib.SMTPException, OSError) as exc:
            raise NotificationDeliveryError(
                f"Failed sending private email notification: {exc}"
            ) from exc
