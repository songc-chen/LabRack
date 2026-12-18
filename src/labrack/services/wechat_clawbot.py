"""WeChat ClawBot (iLink HTTPS long-polling) 1-to-1 pairing, query, and action service."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from labrack.adapters.ilink_clawbot import (
    ILinkClawBotTransport,
    ILinkInboundMessage,
    ILinkTransportError,
    redact_secrets,
)
from labrack.adapters.ports import AdapterError
from labrack.config import HelperConfig
from labrack.identity import IdentityResolver
from labrack.schemas.admin import AdminDecisionRequest
from labrack.services.admin import (
    AdminConflictError,
    AdminForbiddenError,
    AdminNotFoundError,
    AdminService,
    AdminUnavailableError,
    AdminValidationError,
)
from labrack.services.fleet import FleetService
from labrack.services.jobs import (
    JobForbiddenError,
    JobNotFoundError,
    JobsService,
    JobUnavailableError,
    JobValidationError,
)
from labrack.services.leases import LeaseService
from labrack.services.swaps import (
    SwapBadGatewayError,
    SwapConflictError,
    SwapForbiddenError,
    SwapNotFoundError,
    SwapService,
    SwapUnavailableError,
    SwapValidationError,
)
from labrack.store import OperationalStore, WeChatBindingRecord

ClockFn = Callable[[], datetime]
logger = logging.getLogger(__name__)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_zh(text: str) -> bool:
    return bool(_CJK_RE.search(text))


def _mask_identifier(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) <= 6:
        return "***"
    return f"{cleaned[:3]}***{cleaned[-3:]}"


class WeChatValidationError(ValueError):
    """Raised on invalid WeChat pairing or request inputs (HTTP 400)."""


class WeChatForbiddenError(PermissionError):
    """Raised when caller is not allowlisted or lacks admin permission (HTTP 403)."""


class WeChatNotFoundError(LookupError):
    """Raised when a WeChat binding does not exist (HTTP 404)."""


class WeChatConflictError(RuntimeError):
    """Raised on duplicate or cross-user WeChat binding conflicts (HTTP 409)."""


class WeChatUnavailableError(RuntimeError):
    """Raised when outbound iLink transport fails (HTTP 503)."""


@dataclass(frozen=True)
class _PendingQrSession:
    owner_user_id: str
    qrcode: str
    qrcode_url: str
    base_url: str
    created_at: datetime


def _format_lease_error(status: int, payload: Dict[str, Any], *, zh: bool) -> str:
    code = str(payload.get("error_code") or "ERROR")
    parts = [f"HTTP {status} {code}"]
    cmd = payload.get("command")
    exit_code = payload.get("exit_code")
    raw_stderr = payload.get("raw_stderr")
    if cmd:
        parts.append(f"({cmd} exit={exit_code})")
    header = "操作失败：" if zh else "Action failed: "
    text = header + " ".join(parts)
    if isinstance(raw_stderr, str) and raw_stderr.strip():
        text += f"\n{raw_stderr.strip()}"
    return text


def _format_raw_exception(exc: Exception, *, status: int, code: str, zh: bool) -> str:
    header = "操作失败：" if zh else "Action failed: "
    detail = str(exc).strip() or code
    return f"{header}HTTP {status} {code}\n{detail}"


class WeChatClawBotService:
    """Manages 1-to-1 ClawBot QR pairing, outbound iLink long-polling, and commands."""

    def __init__(
        self,
        *,
        config: HelperConfig,
        store: OperationalStore,
        transport: ILinkClawBotTransport,
        fleet_service: FleetService,
        jobs_service: JobsService,
        lease_service: LeaseService,
        swap_service: SwapService,
        admin_service: AdminService,
        identity: Optional[IdentityResolver] = None,
        clock: ClockFn = _utc_now,
    ) -> None:
        self._config = config
        self._store = store
        self._transport = transport
        self._fleet = fleet_service
        self._jobs = jobs_service
        self._leases = lease_service
        self._swaps = swap_service
        self._admin = admin_service
        self._identity = identity or IdentityResolver(config.users)
        self._clock = clock
        self._pending_qr: Dict[str, _PendingQrSession] = {}

    # ------------------------------------------------------------------
    # Pairing, Status & Revocation
    # ------------------------------------------------------------------

    def _require_allowlisted_user(self, user_id: str) -> None:
        if self._identity.get_user(user_id) is None:
            raise WeChatForbiddenError(
                f"User '{user_id}' is not in the configured LabRack allowlist."
            )

    async def start_pairing(
        self, owner_user_id: str, *, wait: bool = False
    ) -> Dict[str, Any]:
        """Start a 1-to-1 ClawBot QR pairing session for an authenticated owner."""
        if not self._config.wechat_clawbot.enabled:
            raise WeChatUnavailableError("WeChat ClawBot is disabled.")
        self._require_allowlisted_user(owner_user_id)
        existing = self._store.get_active_wechat_binding(owner_user_id)
        if existing is not None:
            raise WeChatConflictError(
                "Your account already has an active WeChat ClawBot binding. "
                "Unbind it first before pairing again."
            )

        base_url = self._config.wechat_clawbot.base_url.rstrip("/")
        try:
            qr = await self._transport.start_qr_pairing(base_url=base_url)
        except ILinkTransportError as exc:
            raise WeChatUnavailableError(str(exc)) from exc

        now = _ensure_utc(self._clock())
        session = _PendingQrSession(
            owner_user_id=owner_user_id,
            qrcode=qr.qrcode,
            qrcode_url=qr.qrcode_img_content,
            base_url=base_url,
            created_at=now,
        )
        self._pending_qr[owner_user_id] = session

        if wait:
            poll_result = await self._poll_pending_session(session)
            if poll_result["bound"]:
                return poll_result

        return {
            "owner_user_id": owner_user_id,
            "bound": False,
            "pairing_status": "pending",
            "qrcode": session.qrcode,
            "qrcode_url": session.qrcode_url,
            "created_at": now.isoformat(),
        }

    async def _poll_pending_session(
        self, session: _PendingQrSession
    ) -> Dict[str, Any]:
        try:
            res = await self._transport.poll_qr_status(
                base_url=session.base_url, qrcode=session.qrcode
            )
        except ILinkTransportError as exc:
            raise WeChatUnavailableError(str(exc)) from exc

        now = _ensure_utc(self._clock())
        if res.status == "expired":
            self._pending_qr.pop(session.owner_user_id, None)
            return {
                "owner_user_id": session.owner_user_id,
                "bound": False,
                "pairing_status": "expired",
                "qrcode": None,
                "qrcode_url": None,
            }

        if res.status != "confirmed":
            return {
                "owner_user_id": session.owner_user_id,
                "bound": False,
                "pairing_status": "pending",
                "qrcode": session.qrcode,
                "qrcode_url": session.qrcode_url,
            }

        bot_token = (res.bot_token or "").strip()
        ilink_user_id = (res.ilink_user_id or "").strip()
        if not bot_token or not ilink_user_id:
            raise WeChatUnavailableError(
                "iLink confirmation did not include bot_token and ilink_user_id"
            )

        record = WeChatBindingRecord(
            owner_user_id=session.owner_user_id,
            ilink_user_id=ilink_user_id,
            bot_token=bot_token,
            bot_id=res.bot_id,
            base_url=(res.base_url or session.base_url).rstrip("/"),
            context_token=None,
            context_updated_at=None,
            get_updates_buf="",
            created_at=now,
            updated_at=now,
            revoked_at=None,
        )
        try:
            self._store.create_wechat_binding(record)
        except ValueError as exc:
            self._pending_qr.pop(session.owner_user_id, None)
            raise WeChatConflictError(str(exc)) from exc

        self._pending_qr.pop(session.owner_user_id, None)
        self._store.append_audit_log(
            audit_id=f"aud_{secrets.token_hex(8)}",
            actor_user_id=session.owner_user_id,
            action="wechat_bind",
            node_id=None,
            target_id=session.owner_user_id,
            reason="Owner paired 1-to-1 WeChat ClawBot",
            details={
                "ilink_user_id_masked": _mask_identifier(ilink_user_id),
                "bot_id": res.bot_id,
            },
            created_at=now,
        )
        return {
            "owner_user_id": session.owner_user_id,
            "bound": True,
            "pairing_status": "bound",
            "ilink_user_id_masked": _mask_identifier(ilink_user_id),
            "created_at": now.isoformat(),
        }

    async def get_status(
        self, owner_user_id: str, *, poll_pending: bool = True
    ) -> Dict[str, Any]:
        """Return sanitized 1-to-1 binding status (never exposes bot_token/context_token)."""
        self._require_allowlisted_user(owner_user_id)
        pending = self._pending_qr.get(owner_user_id)
        if (
            pending is not None
            and poll_pending
            and self._config.wechat_clawbot.enabled
        ):
            await self._poll_pending_session(pending)
            pending = self._pending_qr.get(owner_user_id)

        binding = self._store.get_active_wechat_binding(owner_user_id)
        now = _ensure_utc(self._clock())
        window_seconds = self._config.wechat_clawbot.context_window_seconds
        active_window = False
        context_expires_at: Optional[str] = None
        if binding is not None and binding.context_token and binding.context_updated_at:
            expires = _ensure_utc(binding.context_updated_at) + timedelta(
                seconds=window_seconds
            )
            if now <= expires:
                active_window = True
                context_expires_at = expires.isoformat()

        pairing_status = "unbound"
        if binding is not None:
            pairing_status = "bound"
        elif pending is not None:
            pairing_status = "pending"

        return {
            "enabled": self._config.wechat_clawbot.enabled,
            "owner_user_id": owner_user_id,
            "bound": binding is not None,
            "pairing_status": pairing_status,
            "ilink_user_id_masked": (
                _mask_identifier(binding.ilink_user_id) if binding is not None else None
            ),
            "active_window": active_window,
            "context_expires_at": context_expires_at,
            "created_at": (
                _ensure_utc(binding.created_at).isoformat() if binding is not None else None
            ),
            "pending_qrcode": pending.qrcode if pending is not None else None,
            "pending_qrcode_url": pending.qrcode_url if pending is not None else None,
        }

    def unbind(
        self, actor_user_id: str, *, target_user_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Revoke a 1-to-1 WeChat binding (owner self-service or admin revocation)."""
        self._require_allowlisted_user(actor_user_id)
        target = (target_user_id or actor_user_id).strip()
        if target != actor_user_id and not self._identity.is_admin(actor_user_id):
            raise WeChatForbiddenError(
                "Only an administrator can revoke another user's WeChat binding."
            )

        self._pending_qr.pop(target, None)
        now = _ensure_utc(self._clock())
        revoked = self._store.revoke_wechat_binding(target, revoked_at=now)
        if revoked is None:
            raise WeChatNotFoundError(
                f"No active WeChat ClawBot binding found for '{target}'."
            )

        self._store.append_audit_log(
            audit_id=f"aud_{secrets.token_hex(8)}",
            actor_user_id=actor_user_id,
            action="wechat_unbind",
            node_id=None,
            target_id=target,
            reason=(
                "Owner unbound WeChat ClawBot"
                if actor_user_id == target
                else "Administrator revoked WeChat ClawBot binding"
            ),
            details={"target_user_id": target},
            created_at=now,
        )
        return {
            "ok": True,
            "owner_user_id": target,
            "bound": False,
            "revoked_at": now.isoformat(),
        }

    # ------------------------------------------------------------------
    # Active-Window Push Hook (Option A: Inbox-first, degrade silently)
    # ------------------------------------------------------------------

    def is_in_active_window(
        self, binding: WeChatBindingRecord, *, now: Optional[datetime] = None
    ) -> bool:
        if binding.revoked_at is not None or not binding.bot_token:
            return False
        if not binding.context_token or binding.context_updated_at is None:
            return False
        current = _ensure_utc(now or self._clock())
        elapsed = (current - _ensure_utc(binding.context_updated_at)).total_seconds()
        return 0 <= elapsed <= self._config.wechat_clawbot.context_window_seconds

    def push_active_window_sync(
        self,
        owner_user_id: str,
        *,
        title: str,
        body: str,
        deep_link: Optional[str] = None,
    ) -> bool:
        """Send a 1-to-1 ClawBot push only if owner is actively bound & inside context window."""
        if not self._config.wechat_clawbot.enabled:
            return False
        if self._identity.get_user(owner_user_id) is None:
            return False
        binding = self._store.get_active_wechat_binding(owner_user_id)
        if binding is None or not self.is_in_active_window(binding):
            return False
        assert binding.context_token is not None

        parts = [title, "", body]
        base = (self._config.notifications.public_base_url or "").rstrip("/")
        if deep_link:
            link = f"{base}{deep_link}" if base and deep_link.startswith("/") else deep_link
            parts.extend(["", f"Open: {link}"])
        text = "\n".join(parts)

        try:
            self._transport.send_message_sync(
                base_url=binding.base_url,
                bot_token=binding.bot_token,
                to_user_id=binding.ilink_user_id,
                text=text,
                context_token=binding.context_token,
            )
            return True
        except Exception as exc:  # noqa: BLE001 - silent fallback to Inbox by contract
            logger.warning(
                "WeChat ClawBot active-window push degraded silently to Inbox for user=%s: %s",
                owner_user_id,
                redact_secrets(str(exc), [binding.bot_token, binding.context_token]),
            )
            return False

    # ------------------------------------------------------------------
    # Outbound Long-Poll Worker & Command Router
    # ------------------------------------------------------------------

    async def poll_once(self) -> int:
        """Poll outbound iLink once for all active 1-to-1 bindings."""
        processed = 0
        bindings = self._store.list_active_wechat_bindings()
        timeout_s = self._config.wechat_clawbot.poll_timeout_seconds
        for binding in bindings:
            if self._identity.get_user(binding.owner_user_id) is None:
                continue
            try:
                batch = await self._transport.get_updates(
                    base_url=binding.base_url,
                    bot_token=binding.bot_token,
                    get_updates_buf=binding.get_updates_buf,
                    timeout_seconds=timeout_s,
                )
            except Exception as exc:  # noqa: BLE001 - isolated per binding
                logger.warning(
                    "WeChat ClawBot poll failed for user=%s: %s",
                    binding.owner_user_id,
                    redact_secrets(str(exc), [binding.bot_token, binding.context_token]),
                )
                continue

            if batch.get_updates_buf != binding.get_updates_buf:
                self._store.update_wechat_binding_context(
                    binding.owner_user_id,
                    get_updates_buf=batch.get_updates_buf,
                    updated_at=_ensure_utc(self._clock()),
                )

            for msg in batch.messages:
                if await self.handle_inbound_message(binding, msg):
                    processed += 1
        return processed

    async def run_forever(
        self, stop_event: asyncio.Event, *, idle_sleep_seconds: float = 1.0
    ) -> None:
        """Background outbound long-polling loop (cancelled cleanly on app shutdown)."""
        while not stop_event.is_set():
            try:
                processed = await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "WeChat ClawBot worker loop error: %s",
                    redact_secrets(str(exc)),
                )
                processed = 0
            if processed == 0:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=idle_sleep_seconds)
                except asyncio.TimeoutError:
                    continue

    async def handle_inbound_message(
        self, binding: WeChatBindingRecord, message: ILinkInboundMessage
    ) -> bool:
        """Validate sender/binding/idempotency, execute command, and send 1-to-1 reply."""
        # 1. Re-verify live active binding & strict 1-to-1 sender match (zero data on reject).
        active = self._store.get_active_wechat_binding(binding.owner_user_id)
        if active is None or active.revoked_at is not None or not active.bot_token:
            return False
        if active.bot_token != binding.bot_token:
            return False
        if not message.from_user_id or active.ilink_user_id != message.from_user_id:
            logger.warning(
                "Rejected WeChat message from unmapped/cross-user sender on owner=%s",
                binding.owner_user_id,
            )
            return False
        by_sender = self._store.get_active_wechat_binding_by_ilink_user(
            message.from_user_id
        )
        if by_sender is None or by_sender.owner_user_id != active.owner_user_id:
            return False
        if self._identity.get_user(active.owner_user_id) is None:
            return False

        # 2. Idempotent message-ID deduplication (zero side effects on redelivery).
        now = _ensure_utc(self._clock())
        if not self._store.mark_wechat_message_seen(
            message.message_id, owner_user_id=active.owner_user_id, seen_at=now
        ):
            return False

        # 3. Refresh active context window.
        effective_ctx = (message.context_token or active.context_token or "").strip()
        if message.context_token:
            self._store.update_wechat_binding_context(
                active.owner_user_id,
                context_token=message.context_token,
                context_updated_at=now,
                updated_at=now,
            )

        # 4. Route command and format 1-to-1 reply.
        reply = self._route_command(
            owner_user_id=active.owner_user_id,
            message_id=message.message_id,
            raw_text=message.text,
        )

        # 5. Send 1-to-1 reply strictly to the verified owner's ilink_user_id.
        if effective_ctx:
            try:
                await self._transport.send_message(
                    base_url=active.base_url,
                    bot_token=active.bot_token,
                    to_user_id=active.ilink_user_id,
                    text=reply,
                    context_token=effective_ctx,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "WeChat ClawBot reply failed for user=%s: %s",
                    active.owner_user_id,
                    redact_secrets(str(exc), [active.bot_token, effective_ctx]),
                )
        return True

    # ------------------------------------------------------------------
    # Bilingual Command Router (EN + ZH)
    # ------------------------------------------------------------------

    def _route_command(
        self, *, owner_user_id: str, message_id: str, raw_text: str
    ) -> str:
        text = raw_text.strip()
        zh = _is_zh(text)
        if not text:
            return self._help_text(zh=zh)

        tokens = text.split()
        head = tokens[0].lower()

        # Help
        if head in {"help", "?", "帮助"}:
            return self._help_text(zh=zh)

        # Fleet status
        if head in {"status", "fleet", "状态", "总览"} and len(tokens) == 1:
            return self._cmd_fleet_status(zh=zh)

        # My jobs & leases
        if head in {"my", "jobs", "我的", "我的任务"} and len(tokens) == 1:
            return self._cmd_my_work(owner_user_id, zh=zh)

        # Explicit node query: `node <id>` / `节点 <id>` or bare `<node_id>`
        if head in {"node", "节点"} and len(tokens) >= 2:
            return self._cmd_node_status(tokens[1], zh=zh)
        if len(tokens) == 1 and self._config.get_node(tokens[0]) is not None:
            return self._cmd_node_status(tokens[0], zh=zh)

        # Owner release: `release <id>` / `release <node_id> <job_id>` / `释放 ...`
        if head in {"release", "cancel", "释放", "取消"}:
            return self._cmd_release(
                owner_user_id=owner_user_id,
                message_id=message_id,
                args=tokens[1:],
                zh=zh,
            )

        # Peer swap consent:
        # `swap agree <swap_id>` / `swap decline <swap_id>` / `同意换位 <swap_id>` / `拒绝换位 <swap_id>`
        if head in {"swap", "换位"} and len(tokens) >= 3:
            sub = tokens[1].lower()
            swap_id = tokens[2]
            if sub in {"agree", "accept", "yes", "同意"}:
                return self._cmd_swap_respond(owner_user_id, swap_id, "agree", zh=zh)
            if sub in {"decline", "reject", "no", "not_now", "拒绝"}:
                return self._cmd_swap_respond(owner_user_id, swap_id, "not_now", zh=zh)
        if head in {"同意换位", "同意"} and len(tokens) >= 2:
            return self._cmd_swap_respond(owner_user_id, tokens[1], "agree", zh=zh)
        if head in {"拒绝换位", "拒绝"} and len(tokens) >= 2:
            return self._cmd_swap_respond(owner_user_id, tokens[1], "not_now", zh=zh)

        # Admin-gated approvals: `approve <id> [note]` / `deny <id> [note]` / `批准` / `驳回`
        if head in {"approve", "批准"} and len(tokens) >= 2:
            note = " ".join(tokens[2:]).strip() or None
            return self._cmd_admin_decide(
                actor_user_id=owner_user_id,
                message_id=message_id,
                target_id=tokens[1],
                approve=True,
                note=note,
                zh=zh,
            )
        if head in {"deny", "decline", "reject", "驳回"} and len(tokens) >= 2:
            note = " ".join(tokens[2:]).strip() or None
            return self._cmd_admin_decide(
                actor_user_id=owner_user_id,
                message_id=message_id,
                target_id=tokens[1],
                approve=False,
                note=note,
                zh=zh,
            )

        if zh:
            return f"未识别的指令：{text}\n\n" + self._help_text(zh=True)
        return f"Unknown command: {text}\n\n" + self._help_text(zh=False)

    def _help_text(self, *, zh: bool) -> str:
        if zh:
            return (
                "LabRack 微信指令：\n"
                "- 状态 / status：查看集群 GPU 空闲与排队概况\n"
                "- <节点ID>（如 node-3）：查看单节点状态\n"
                "- 我的 / my：查看自己的作业与交互式租约\n"
                "- 释放 <租约ID或作业ID>：释放自己的交互式租约或取消作业\n"
                "- 同意换位 <swap_id> / 拒绝换位 <swap_id>：响应队列换位请求\n"
                "- 批准 <id> [备注] / 驳回 <id> [备注]：管理员审批"
            )
        return (
            "LabRack WeChat commands:\n"
            "- status: Fleet GPU availability & queue summary\n"
            "- <node_id> (e.g. node-3): Single workstation status\n"
            "- my: Your active jobs and interactive leases\n"
            "- release <lease_id|job_id>: Release your lease or cancel your job\n"
            "- swap agree <swap_id> / swap decline <swap_id>: Respond to a peer swap\n"
            "- approve <id> [note] / deny <id> [note]: Admin approvals"
        )

    def _cmd_fleet_status(self, *, zh: bool) -> str:
        fleet = self._fleet.get_fleet_status()
        s = fleet.summary
        lines = [
            (
                f"集群概况：{s.online_nodes}/{s.total_nodes} 在线，"
                f"空闲 GPU {s.free_gpus}/{s.total_gpus}，排队 {s.queued_jobs}"
                if zh
                else f"Fleet Status: {s.online_nodes}/{s.total_nodes} online, "
                f"{s.free_gpus}/{s.total_gpus} GPUs free, {s.queued_jobs} queued"
            )
        ]
        for node in fleet.nodes:
            if node.health != "online":
                state_label = (
                    f"{node.health}（{node.health_note or '不可用'}）"
                    if zh
                    else f"{node.health} ({node.health_note or 'unavailable'})"
                )
                lines.append(f"- {node.node_id}: {state_label}")
            else:
                lines.append(
                    f"- {node.node_id} ({node.gpu_model}): "
                    f"{node.free_gpu_count}/{node.gpu_count} free, "
                    f"queue={len(node.queue)}"
                )
        return "\n".join(lines)

    def _cmd_node_status(self, node_id: str, *, zh: bool) -> str:
        node = self._fleet.get_node_status(node_id)
        if node is None:
            return (
                f"未找到节点：{node_id}"
                if zh
                else f"Unknown workstation: {node_id}"
            )
        lines = [
            (
                f"{node.node_id}（{node.gpu_model}）状态：{node.health}"
                if zh
                else f"{node.node_id} ({node.gpu_model}) health: {node.health}"
            )
        ]
        if node.health != "online":
            if node.health_note:
                lines.append(
                    f"说明：{node.health_note}" if zh else f"Note: {node.health_note}"
                )
            return "\n".join(lines)

        res_cpus = node.host_resources.reserved_cpus or 0
        res_mem = node.host_resources.reserved_mem_gb or 0.0
        lines.append(
            f"GPU: {node.free_gpu_count}/{node.gpu_count} free ({node.busy_gpu_count} busy), "
            f"CPU: {res_cpus}/{node.host_resources.allocatable_cpus}, "
            f"RAM: {res_mem:.0f}/{node.host_resources.allocatable_mem_gb:.0f}GB"
        )
        if node.queue:
            q_preview = ", ".join(
                f"#{j.job_id}({j.owner.display_name}, {j.gpu_count}g)"
                for j in node.queue[:5]
            )
            lines.append(
                f"排队（{len(node.queue)}）：{q_preview}"
                if zh
                else f"Queued ({len(node.queue)}): {q_preview}"
            )
        else:
            lines.append("当前无排队作业。" if zh else "No queued jobs.")
        return "\n".join(lines)

    def _cmd_my_work(self, owner_user_id: str, *, zh: bool) -> str:
        my_jobs = self._jobs.get_my_jobs(owner_user_id)
        _, leases_payload = self._leases.execute(
            owner_user_id, False, "list", None, {}, None, channel="wechat"
        )
        active_leases = [
            item
            for item in (leases_payload.get("leases") or [])
            if item.get("owner_id") == owner_user_id
            and item.get("state") not in {"expired", "released", "completed", "failed", "denied"}
        ]

        lines: List[str] = []
        if active_leases:
            lines.append("我的交互式租约：" if zh else "My Interactive Leases:")
            for lease in active_leases:
                lines.append(
                    f"- {lease['lease_id']} @ {lease['node_id']} "
                    f"[{lease['state']}] {lease['gpu_count']} GPU / {lease['duration_minutes']}m"
                )
        if my_jobs.jobs:
            lines.append("我的作业：" if zh else "My Active Jobs:")
            for job in my_jobs.jobs:
                lines.append(
                    f"- #{job.job_id} @ {job.node_id} [{job.state}] "
                    f"{job.gpu_count} GPU ({job.qos})"
                )
        if not lines:
            return (
                "当前没有运行中或排队中的作业/租约。"
                if zh
                else "You have no active jobs or interactive leases."
            )
        return "\n".join(lines)

    def _cmd_release(
        self,
        *,
        owner_user_id: str,
        message_id: str,
        args: List[str],
        zh: bool,
    ) -> str:
        if not args:
            return (
                "用法：释放 <lease_id|job_id> 或 释放 <node_id> <job_id>"
                if zh
                else "Usage: release <lease_id|job_id> or release <node_id> <job_id>"
            )

        is_admin = self._identity.is_admin(owner_user_id)
        if len(args) == 1:
            target_id = args[0]
            # First check if target_id is a lease_id or a lease's Slurm job_id.
            _, leases_payload = self._leases.execute(
                owner_user_id, False, "list", None, {}, None, channel="wechat"
            )
            matched_lease_id: Optional[str] = None
            matched_version: int = 1
            for item in leases_payload.get("leases") or []:
                if item.get("lease_id") == target_id or str(item.get("job_id") or "") == target_id:
                    matched_lease_id = str(item["lease_id"])
                    matched_version = int(item.get("version") or 1)
                    break
            if matched_lease_id is not None:
                status, payload = self._leases.execute(
                    owner_user_id,
                    is_admin,
                    "release",
                    matched_lease_id,
                    {"expected_version": matched_version},
                    key=f"wechat:{message_id}",
                    channel="wechat",
                )
                if status >= 400:
                    return _format_lease_error(status, payload, zh=zh)
                return (
                    f"已释放租约 {matched_lease_id}（状态：{payload.get('state')}）。"
                    if zh
                    else f"Released lease {matched_lease_id} (state: {payload.get('state')})."
                )

            # Check if target_id is a lease owned by someone else -> let LeaseService enforce 403/audit.
            lease_row = self._leases._load(target_id)
            if lease_row is not None:
                status, payload = self._leases.execute(
                    owner_user_id,
                    is_admin,
                    "release",
                    target_id,
                    {"expected_version": int(lease_row.get("version") or 1)},
                    key=f"wechat:{message_id}",
                    channel="wechat",
                )
                if status >= 400:
                    return _format_lease_error(status, payload, zh=zh)
                return (
                    f"已释放租约 {target_id}（状态：{payload.get('state')}）。"
                    if zh
                    else f"Released lease {target_id} (state: {payload.get('state')})."
                )

            # Otherwise look up active batch jobs across nodes for this job_id.
            matches: List[Tuple[str, str]] = []
            for node in self._config.nodes:
                try:
                    raw = self._jobs._slurm.get_job(node.node_id, target_id)
                except AdapterError:
                    continue
                if raw is not None:
                    matches.append((node.node_id, raw.job_id))
            if not matches:
                return (
                    f"未找到租约或作业：{target_id}"
                    if zh
                    else f"Lease or job not found: {target_id}"
                )
            if len(matches) > 1:
                nodes_str = ", ".join(nid for nid, _ in matches)
                return (
                    f"作业 #{target_id} 存在于多个节点（{nodes_str}），请指定节点：释放 <node_id> {target_id}"
                    if zh
                    else f"Job #{target_id} exists on multiple nodes ({nodes_str}); specify: release <node_id> {target_id}"
                )
            node_id, job_id = matches[0]
        else:
            node_id, job_id = args[0], args[1]

        try:
            res = self._jobs.cancel_job(owner_user_id, node_id, job_id)
        except JobForbiddenError as exc:
            return _format_raw_exception(exc, status=403, code="FORBIDDEN", zh=zh)
        except JobNotFoundError as exc:
            return _format_raw_exception(exc, status=404, code="NOT_FOUND", zh=zh)
        except JobValidationError as exc:
            return _format_raw_exception(exc, status=400, code="VALIDATION_ERROR", zh=zh)
        except JobUnavailableError as exc:
            return _format_raw_exception(exc, status=503, code="SCHEDULER_UNAVAILABLE", zh=zh)

        return (
            f"已取消作业 #{res.job_id} @ {res.node_id}（审计：{res.audit_id}）。"
            if zh
            else f"Cancelled job #{res.job_id} @ {res.node_id} (audit: {res.audit_id})."
        )

    def _cmd_swap_respond(
        self,
        owner_user_id: str,
        swap_id: str,
        decision: str,
        *,
        zh: bool,
    ) -> str:
        try:
            view = self._swaps.respond_to_swap(
                owner_user_id, swap_id, decision, source="wechat"  # type: ignore[arg-type]
            )
        except SwapForbiddenError as exc:
            return _format_raw_exception(exc, status=403, code="FORBIDDEN", zh=zh)
        except SwapNotFoundError as exc:
            return _format_raw_exception(exc, status=404, code="NOT_FOUND", zh=zh)
        except SwapConflictError as exc:
            return _format_raw_exception(exc, status=409, code="CONFLICT", zh=zh)
        except SwapValidationError as exc:
            return _format_raw_exception(exc, status=400, code="VALIDATION_ERROR", zh=zh)
        except (SwapUnavailableError, SwapBadGatewayError) as exc:
            return _format_raw_exception(exc, status=503, code="SCHEDULER_UNAVAILABLE", zh=zh)

        if zh:
            return f"已提交换位响应 {view.swap_id}（结果：{view.status}）。"
        return f"Swap {view.swap_id} updated (status: {view.status})."

    def _cmd_admin_decide(
        self,
        *,
        actor_user_id: str,
        message_id: str,
        target_id: str,
        approve: bool,
        note: Optional[str],
        zh: bool,
    ) -> str:
        if not self._identity.is_admin(actor_user_id):
            return (
                "操作失败：HTTP 403 ADMIN_REQUIRED\n需要管理员权限。"
                if zh
                else "Action failed: HTTP 403 ADMIN_REQUIRED\nAdministrator privileges required."
            )

        # 1. Check AdminRequest (priority / walltime).
        admin_req = self._store.get_admin_request(target_id)
        if admin_req is not None:
            decision_body = AdminDecisionRequest(note=note)
            try:
                view = (
                    self._admin.approve_request(actor_user_id, target_id, decision_body)
                    if approve
                    else self._admin.decline_request(actor_user_id, target_id, decision_body)
                )
            except AdminForbiddenError as exc:
                return _format_raw_exception(exc, status=403, code="ADMIN_REQUIRED", zh=zh)
            except AdminNotFoundError as exc:
                return _format_raw_exception(exc, status=404, code="NOT_FOUND", zh=zh)
            except AdminConflictError as exc:
                return _format_raw_exception(exc, status=409, code="CONFLICT", zh=zh)
            except AdminValidationError as exc:
                return _format_raw_exception(exc, status=400, code="VALIDATION_ERROR", zh=zh)
            except AdminUnavailableError as exc:
                return _format_raw_exception(exc, status=503, code="SCHEDULER_UNAVAILABLE", zh=zh)

            if zh:
                return f"已{'批准' if approve else '驳回'}申请 {view.request_id}（状态：{view.status}）。"
            return f"{'Approved' if approve else 'Declined'} request {view.request_id} (status: {view.status})."

        # 2. Check Lease review (by lease_id or review_id).
        lease_row = self._leases._load(target_id)
        if lease_row is None:
            # Also allow matching by open review_id.
            _, all_leases = self._leases.execute(
                actor_user_id, True, "list", None, {}, None, channel="wechat"
            )
            for item in all_leases.get("leases") or []:
                if item.get("review_id") == target_id:
                    lease_row = self._leases._load(item["lease_id"])
                    break

        if lease_row is None:
            return (
                f"未找到待审批申请或租约：{target_id}"
                if zh
                else f"Pending request or lease not found: {target_id}"
            )
        review_id = lease_row.get("review_id")
        if not review_id:
            return (
                f"操作失败：HTTP 409 NO_OPEN_REVIEW\n租约 {lease_row['lease_id']} 当前无待审批项。"
                if zh
                else f"Action failed: HTTP 409 NO_OPEN_REVIEW\nLease {lease_row['lease_id']} has no open review."
            )

        status, payload = self._leases.execute(
            actor_user_id,
            True,
            "decisions",
            lease_row["lease_id"],
            {
                "expected_version": int(lease_row.get("version") or 1),
                "review_id": review_id,
                "decision": "approve" if approve else "deny",
                "reason": note or ("Approved via WeChat" if approve else "Denied via WeChat"),
            },
            key=f"wechat:{message_id}",
            channel="wechat",
        )
        if status >= 400:
            return _format_lease_error(status, payload, zh=zh)

        if zh:
            return (
                f"已{'批准' if approve else '驳回'}租约 {lease_row['lease_id']}"
                f"（状态：{payload.get('state')}）。"
            )
        return (
            f"{'Approved' if approve else 'Denied'} lease {lease_row['lease_id']} "
            f"(state: {payload.get('state')})."
        )
