"""WeChat ClawBot (iLink HTTPS long-polling) 1-to-1 pairing, Apple-UX mobile cards, and actions."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from labrack._qr import encode_qr_matrix
from labrack.adapters.ilink_clawbot import (
    ILinkClawBotTransport,
    ILinkInboundMessage,
    ILinkTransportError,
    redact_secrets,
)
from labrack.adapters.ports import AdapterError
from labrack.config import HelperConfig
from labrack.duration import format_minutes
from labrack.identity import IdentityResolver
from labrack.models import NodeStatusView
from labrack.schemas.admin import AdminDecisionRequest, PriorityRequestCreate
from labrack.schemas.jobs import JobTemplateView, PrivateJobView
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
from labrack.services.notifications import (
    NotificationConflictError,
    NotificationForbiddenError,
    NotificationNotFoundError,
    NotificationService,
)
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
_SESSION_CONTEXT_TTL = timedelta(minutes=30)
_CONFIRM_TTL = timedelta(minutes=5)
_DIVIDER = "────────────"

_CN_NUM_MAP = {
    "零": "0",
    "一": "1",
    "二": "2",
    "两": "2",
    "三": "3",
    "四": "4",
    "五": "5",
    "六": "6",
    "七": "7",
    "八": "8",
    "九": "9",
}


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


def _with_signpost(body: str, hint: str) -> str:
    return f"{body}\n\n{_DIVIDER}\n💡 {hint}"


def _normalize_colloquial(text: str) -> str:
    """Light deterministic normalization for mobile Chinese/English input."""
    cleaned = text.strip()
    # Full-width digits/spaces/hash -> ASCII
    trans = str.maketrans("０１２３４５６７８９＃　", "0123456789# ")
    cleaned = cleaned.translate(trans)
    cleaned = cleaned.rstrip("。！!？?~～ ")
    # Normalize `第2个` / `第二个` / `二号机` -> digits
    cleaned = re.sub(
        r"第([一二两三四五六七八九])个?",
        lambda m: f"第{_CN_NUM_MAP[m.group(1)]}个",
        cleaned,
    )
    cleaned = re.sub(
        r"([一二两三四五六七八九])(个?小时|天|张|卡|号机)",
        lambda m: f"{_CN_NUM_MAP[m.group(1)]}{m.group(2)}",
        cleaned,
    )
    return cleaned.strip()


def _format_minutes(minutes: Optional[int]) -> str:
    if minutes is None or minutes < 0:
        return "—"
    return format_minutes(int(minutes))


def _format_eta(now: datetime, estimated: Optional[datetime], *, zh: bool) -> Optional[str]:
    if estimated is None:
        return None
    delta = max(0, int((_ensure_utc(estimated) - _ensure_utc(now)).total_seconds() // 60))
    if delta < 1:
        return "即将开始" if zh else "<1m"
    text = _format_minutes(delta)
    return f"约 {text} 后开始" if zh else f"in ~{text}"


def _short_path(cwd: Optional[str]) -> str:
    if not cwd:
        return ""
    cleaned = re.sub(r"^/home/[^/]+", "~", cwd.strip())
    parts = [p for p in cleaned.split("/") if p]
    if len(parts) <= 2:
        return cleaned
    return f"{parts[0]}/…/{parts[-1]}"


def _truncate_command(cmd: Optional[str], *, limit: int = 64) -> Optional[str]:
    if not cmd:
        return None
    one_line = " ".join(cmd.strip().split())
    if not one_line:
        return None
    if len(one_line) <= limit:
        return one_line
    return one_line[: limit - 1].rstrip() + "…"


def _resolve_job_command(
    job: PrivateJobView, template: Optional[JobTemplateView]
) -> Optional[str]:
    cmd = (job.command or "").strip() or (
        template.command.strip() if template and template.command else ""
    )
    script = (job.script_path or "").strip() or (
        template.script_path.strip() if template and template.script_path else ""
    )
    if script and cmd:
        return cmd if script in cmd else f"{script} {cmd}"
    return cmd or script or None


def _resolve_job_work_dir(
    job: PrivateJobView, template: Optional[JobTemplateView]
) -> Optional[str]:
    return (job.work_dir or "").strip() or (
        template.work_dir.strip() if template and template.work_dir else None
    )


def _strip_hash(raw: str) -> str:
    return raw.strip().lstrip("#").strip()


def _parse_duration_minutes(text: str) -> Optional[int]:
    """Parse concise EN/ZH duration tokens like '4h', '30m', '7d', '2小时', '半天', '明天'."""
    cleaned = _normalize_colloquial(text).lower()
    if not cleaned:
        return None
    if any(k in cleaned for k in ("明天", "tomorrow")):
        return 24 * 60
    if "半天" in cleaned:
        return 12 * 60
    total = 0
    matched = False
    for num_s, unit in re.findall(
        r"(\d+(?:\.\d+)?)\s*(d|day|days|天|h|hr|hrs|hour|hours|个小时|小时|时|m|min|mins|minute|minutes|分钟|分)",
        cleaned,
    ):
        matched = True
        val = float(num_s)
        if unit in {"d", "day", "days", "天"}:
            total += int(round(val * 1440))
        elif unit in {"h", "hr", "hrs", "hour", "hours", "个小时", "小时", "时"}:
            total += int(round(val * 60))
        else:
            total += int(round(val))
    return total if matched and total > 0 else None


def _parse_gpu_count(text: str) -> Optional[int]:
    cleaned = _normalize_colloquial(text).lower()
    if "cpu" in cleaned or "仅cpu" in cleaned or "无卡" in cleaned:
        return 0
    m = re.search(r"(\d+)\s*(?:张\s*)?(?:卡|gpu|g\b)", cleaned)
    if m:
        return int(m.group(1))
    return None


def _extract_ordinal_index(text: str) -> Optional[int]:
    m = re.search(r"第\s*(\d+)\s*个?", _normalize_colloquial(text))
    if m:
        return int(m.group(1))
    return None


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


@dataclass(frozen=True)
class _ContextItem:
    index: int
    kind: str  # "job" | "lease"
    node_id: str
    job_id: Optional[str]
    lease_id: Optional[str]
    state: str
    walltime_limit_minutes: Optional[int] = None
    lease_version: int = 1


@dataclass(frozen=True)
class _PendingConfirmation:
    action: str  # "cancel"
    item: _ContextItem
    zh: bool
    expires_at: datetime


@dataclass
class _UserSessionContext:
    updated_at: datetime
    items: List[_ContextItem] = field(default_factory=list)
    pending_confirm: Optional[_PendingConfirmation] = None
    latest_swap_id: Optional[str] = None
    latest_idle_message_id: Optional[str] = None
    latest_alert_job: Optional[Tuple[str, str]] = None  # (node_id, job_id)
    pending_admin_ids: List[str] = field(default_factory=list)
    inbox_swaps: List[str] = field(default_factory=list)
    inbox_idles: List[str] = field(default_factory=list)
    inbox_unread_ids: List[str] = field(default_factory=list)
    watches: Dict[str, datetime] = field(default_factory=dict)  # node_id or "*" -> created_at


def _error_signpost(status: int, code: str, *, zh: bool) -> str:
    if status == 403 or code == "ADMIN_REQUIRED":
        return (
            "此操作权限不足；发「我」管理你的个人任务"
            if zh
            else "Insufficient permissions; reply 'my' to manage your own tasks"
        )
    if status == 409:
        return (
            "状态刚发生变化，发「我」刷新最新状态"
            if zh
            else "State just changed; reply 'my' to refresh"
        )
    if status == 503:
        return (
            "该节点暂不可达，发「总览」查看其他在线机器"
            if zh
            else "Node temporarily unavailable; reply 'status' to check other workstations"
        )
    return (
        "发「我」查看当前有效任务 · 「总览」看集群状态"
        if zh
        else "Reply 'my' to check active tasks or 'status' for fleet overview"
    )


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
    return _with_signpost(text, _error_signpost(status, code, zh=zh))


def _format_raw_exception(exc: Exception, *, status: int, code: str, zh: bool) -> str:
    header = "操作失败：" if zh else "Action failed: "
    detail = str(exc).strip() or code
    body = f"{header}HTTP {status} {code}\n{detail}"
    return _with_signpost(body, _error_signpost(status, code, zh=zh))


class WeChatClawBotService:
    """Manages 1-to-1 ClawBot QR pairing, outbound iLink long-polling, and mobile UX."""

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
        notifications: Optional[NotificationService] = None,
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
        self._notifications = notifications
        self._identity = identity or IdentityResolver(config.users)
        self._clock = clock
        self._pending_qr: Dict[str, _PendingQrSession] = {}
        self._contexts: Dict[str, _UserSessionContext] = {}

    def _get_context(self, user_id: str) -> _UserSessionContext:
        now = _ensure_utc(self._clock())
        ctx = self._contexts.get(user_id)
        if ctx is None:
            ctx = _UserSessionContext(updated_at=now)
            self._contexts[user_id] = ctx
            return ctx
        if ctx.pending_confirm is not None and now > ctx.pending_confirm.expires_at:
            ctx.pending_confirm = None
        if now - ctx.updated_at > _SESSION_CONTEXT_TTL:
            watches = dict(ctx.watches)
            ctx = _UserSessionContext(updated_at=now, watches=watches)
            self._contexts[user_id] = ctx
        return ctx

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
            if poll_result["bound"] or poll_result.get("pairing_status") == "expired":
                return poll_result

        return {
            "owner_user_id": owner_user_id,
            "bound": False,
            "pairing_status": "pending",
            "qrcode": session.qrcode,
            "qrcode_url": session.qrcode_url,
            "qrcode_matrix": encode_qr_matrix(session.qrcode_url) if session.qrcode_url else None,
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
            "pending_qrcode_matrix": (
                encode_qr_matrix(pending.qrcode_url)
                if pending is not None and pending.qrcode_url
                else None
            ),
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
        self._contexts.pop(target, None)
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
    # Active-Window Push Hook (Option A: Self-contained cards, zero dead links)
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

    def _lookup_owner_job_snippet(
        self, owner_user_id: str, node_id: str, job_id: str
    ) -> Optional[str]:
        """Return a concise owner-private command snippet for an owner's own alert."""
        try:
            my_jobs = self._jobs.get_my_jobs(owner_user_id)
        except Exception:  # noqa: BLE001
            return None
        tpl_map = {
            (t.node_id, t.last_job_id): t for t in my_jobs.templates if t.last_job_id
        }
        for job in my_jobs.jobs:
            if job.node_id == node_id and job.job_id == job_id:
                cmd = _truncate_command(
                    _resolve_job_command(job, tpl_map.get((node_id, job_id)))
                )
                return f"❯ {cmd}" if cmd else None
        return None

    def _format_push_card(
        self,
        owner_user_id: str,
        *,
        title: str,
        body: str,
        category: Optional[str],
        action_payload: Optional[Dict[str, Any]],
        message_id: Optional[str],
    ) -> str:
        payload = action_payload or {}
        ctx = self._get_context(owner_user_id)
        ctx.updated_at = _ensure_utc(self._clock())

        event_type = str(payload.get("type") or "")
        node_id = str(payload.get("node_id") or "").strip()
        job_id = str(payload.get("job_id") or "").strip()

        if event_type.startswith("lease."):
            lease_id = str(payload.get("lease_id") or "")
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            id_tag = f"#{job_id}" if job_id else "交互租约"
            if event_type == "lease.started":
                if node_id and job_id:
                    ctx.latest_alert_job = (node_id, job_id)
                return _with_signpost(
                    f"🟢 交互租约已就绪 · {id_tag}（{node_id}）\n到工位打开终端或 VS Code 将自动接入。",
                    f"回「释放 {id_tag}」提前释放 · 「我」查看状态",
                )
            if event_type == "lease.review_requested":
                if lease_id:
                    if lease_id in ctx.pending_admin_ids:
                        ctx.pending_admin_ids.remove(lease_id)
                    ctx.pending_admin_ids.insert(0, lease_id)
                req_owner = str(data.get("owner_id") or "")
                req_terms = data.get("requested") if isinstance(data.get("requested"), dict) else {}
                gpus = req_terms.get("gpu_count", "?")
                mins = req_terms.get("duration_minutes")
                reason = str(data.get("reason") or "").strip()
                lines = [
                    f"📋 待审批 · 交互租约（{node_id}）",
                    f"申请人：{req_owner} · {gpus} GPU · {_format_minutes(mins)}",
                ]
                if reason:
                    lines.append(f"说明：{reason}")
                return _with_signpost("\n".join(lines), "回「批」批准 · 「拒」驳回 · 「我的信箱」看全部待办")
            if event_type == "lease.decided":
                decision = str(data.get("decision") or "")
                reason = str(data.get("reason") or "").strip()
                label = "已批准" if decision == "approve" else "已驳回"
                lines = [f"📋 交互租约审批结果：{label} · {id_tag}（{node_id}）"]
                if reason:
                    lines.append(f"备注：{reason}")
                return _with_signpost("\n".join(lines), "回「我」查看最新状态")
            if event_type == "lease.expiring":
                if node_id and job_id:
                    ctx.latest_alert_job = (node_id, job_id)
                return _with_signpost(
                    f"⏱ 交互租约即将到期 · {id_tag}（{node_id}）",
                    "回「续2h」延长 · 「停」提前释放",
                )
            if event_type == "lease.idle":
                if node_id and job_id:
                    ctx.latest_alert_job = (node_id, job_id)
                if message_id:
                    ctx.latest_idle_message_id = message_id
                return _with_signpost(
                    f"💤 交互租约长时间空闲 · {id_tag}（{node_id}）",
                    "回「没事」忽略 · 「停」立即释放 GPU",
                )
            if event_type == "lease.adjusted":
                total_mins = data.get("total_minutes")
                return _with_signpost(
                    f"⏱ 交互租约时长已更新 · {id_tag}（{node_id}）→ {_format_minutes(total_mins)}",
                    "回「我」查看最新状态",
                )
            if event_type == "lease.failed":
                conflict_job = str(data.get("conflict_job_id") or "").strip()
                conflict_qos = str(data.get("conflict_qos") or "").strip()
                next_step = str(data.get("next_step") or "").strip()
                lines = [f"❌ 交互租约提交被拒绝（{node_id}）"]
                if conflict_job:
                    qos_part = f"（{conflict_qos}）" if conflict_qos else ""
                    lines.append(f"冲突作业：#{conflict_job}{qos_part}")
                if next_step:
                    lines.append(f"建议：{next_step}")
                return _with_signpost("\n".join(lines), "回「我」查看状态或重新提交")
            if event_type == "lease.recovered":
                reason = str(data.get("reason") or "").strip()
                lines = [f"🔄 交互租约审批已重新打开（{node_id}）"]
                if reason:
                    lines.append(f"说明：{reason}")
                return _with_signpost("\n".join(lines), "回「我」查看最新审批状态")

        if category == "walltime_warning":
            if node_id and job_id:
                ctx.latest_alert_job = (node_id, job_id)
            lines = [f"⏱ {title}", body]
            if node_id and job_id:
                cmd_line = self._lookup_owner_job_snippet(owner_user_id, node_id, job_id)
                if cmd_line:
                    lines.append(cmd_line)
            return _with_signpost("\n".join(lines), "回「续4h」申请延长 · 「停」立即取消")

        if category == "idle_nudge":
            if node_id and job_id:
                ctx.latest_alert_job = (node_id, job_id)
            if message_id:
                ctx.latest_idle_message_id = message_id
            lines = [f"💤 {title}", body]
            if node_id and job_id:
                cmd_line = self._lookup_owner_job_snippet(owner_user_id, node_id, job_id)
                if cmd_line:
                    lines.append(cmd_line)
            return _with_signpost("\n".join(lines), "回「没事」静音 2 小时 · 「停」立即释放 GPU")

        if category == "swap_request":
            swap_id = str(payload.get("swap_id") or "").strip()
            if swap_id:
                ctx.latest_swap_id = swap_id
            return _with_signpost(f"🤝 {title}\n{body}", "回「同意」或「婉拒」")

        if category == "admin_request":
            req_id = str(payload.get("request_id") or "").strip()
            if req_id:
                if req_id in ctx.pending_admin_ids:
                    ctx.pending_admin_ids.remove(req_id)
                ctx.pending_admin_ids.insert(0, req_id)
            return _with_signpost(f"📋 {title}\n{body}", "回「批」批准 · 「拒」驳回 · 「我的信箱」看全部")

        return _with_signpost(f"{title}\n\n{body}" if body else title, "回「我」查看最新状态")

    def push_active_window_sync(
        self,
        owner_user_id: str,
        *,
        title: str,
        body: str,
        deep_link: Optional[str] = None,
        category: Optional[str] = None,
        action_payload: Optional[Dict[str, Any]] = None,
        message_id: Optional[str] = None,
    ) -> bool:
        """Send a 1-to-1 ClawBot push only if owner is actively bound & inside context window."""
        _ = deep_link
        if not self._config.wechat_clawbot.enabled:
            return False
        if self._identity.get_user(owner_user_id) is None:
            return False
        binding = self._store.get_active_wechat_binding(owner_user_id)
        if binding is None or not self.is_in_active_window(binding):
            return False
        assert binding.context_token is not None

        text = self._format_push_card(
            owner_user_id,
            title=title,
            body=body,
            category=category,
            action_payload=action_payload,
            message_id=message_id,
        )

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
    # Outbound Long-Poll Worker & Free-GPU Watches
    # ------------------------------------------------------------------

    async def _check_watches(self, binding: WeChatBindingRecord) -> None:
        ctx = self._contexts.get(binding.owner_user_id)
        if not ctx or not ctx.watches:
            return
        if not self.is_in_active_window(binding):
            ctx.watches.clear()
            return
        assert binding.context_token is not None
        try:
            fleet = self._fleet.get_fleet_status()
        except Exception:  # noqa: BLE001
            return

        triggered: List[Tuple[str, NodeStatusView]] = []
        for watch_key in list(ctx.watches.keys()):
            if watch_key == "*":
                for node in fleet.nodes:
                    if node.health == "online" and node.free_gpu_count > 0:
                        triggered.append((watch_key, node))
                        break
            else:
                for node in fleet.nodes:
                    if node.node_id == watch_key and node.health == "online" and node.free_gpu_count > 0:
                        triggered.append((watch_key, node))
                        break

        for watch_key, node in triggered:
            ctx.watches.pop(watch_key, None)
            msg = _with_signpost(
                f"🟢 空卡提醒：{node.node_id}（{node.gpu_model}）现已空出 "
                f"{node.free_gpu_count}/{node.gpu_count} 张 GPU！",
                f"回「约 {node.node_id} 1卡 2h」立即预热交互卡 · 「总览」看全集群",
            )
            try:
                await self._transport.send_message(
                    base_url=binding.base_url,
                    bot_token=binding.bot_token,
                    to_user_id=binding.ilink_user_id,
                    text=msg,
                    context_token=binding.context_token,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "WeChat ClawBot watch alert failed for user=%s: %s",
                    binding.owner_user_id,
                    redact_secrets(str(exc), [binding.bot_token, binding.context_token]),
                )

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

            refreshed = self._store.get_active_wechat_binding(binding.owner_user_id)
            if refreshed is not None:
                await self._check_watches(refreshed)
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

        now = _ensure_utc(self._clock())
        if not self._store.mark_wechat_message_seen(
            message.message_id, owner_user_id=active.owner_user_id, seen_at=now
        ):
            return False

        effective_ctx = (message.context_token or active.context_token or "").strip()
        if message.context_token:
            self._store.update_wechat_binding_context(
                active.owner_user_id,
                context_token=message.context_token,
                context_updated_at=now,
                updated_at=now,
            )

        reply = self._route_command(
            owner_user_id=active.owner_user_id,
            message_id=message.message_id,
            raw_text=message.text,
        )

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
    # Zero-Dead-End Natural Mobile Router (4-Layer Deterministic Pipeline)
    # ------------------------------------------------------------------

    def _resolve_node_shorthand(self, token: str) -> Optional[str]:
        cleaned = _normalize_colloquial(token).lower()
        if self._config.get_node(cleaned) is not None:
            return cleaned
        if cleaned.isdigit():
            idx = int(cleaned)
            candidate = f"node-{idx}"
            if self._config.get_node(candidate) is not None:
                return candidate
            if 1 <= idx <= len(self._config.nodes):
                return self._config.nodes[idx - 1].node_id
        m = re.fullmatch(r"(?:node|n|节点)[-_\s]?(\d+)", cleaned)
        if m:
            candidate = f"node-{m.group(1)}"
            if self._config.get_node(candidate) is not None:
                return candidate
        m_cn = re.search(r"(\d+)\s*号机", cleaned)
        if m_cn:
            candidate = f"node-{m_cn.group(1)}"
            if self._config.get_node(candidate) is not None:
                return candidate
        return None

    def _node_list_text(self) -> str:
        return "、".join(n.node_id for n in self._config.nodes)

    def _route_command(
        self, *, owner_user_id: str, message_id: str, raw_text: str
    ) -> str:
        raw_clean = raw_text.strip()
        if not raw_clean:
            return self._help_text(owner_user_id, zh=True, is_greeting=True)

        text = _normalize_colloquial(raw_clean)
        zh = _is_zh(text)
        lowered = text.lower()
        ctx = self._get_context(owner_user_id)

        # Stage A: Pending confirmation gate — never traps the user in a mode.
        confirm_interrupted_prefix = ""
        if ctx.pending_confirm is not None:
            if lowered in {"确认", "确定", "是的", "是", "confirm", "yes", "y"}:
                pending = ctx.pending_confirm
                ctx.pending_confirm = None
                return self._execute_cancel_item(
                    owner_user_id=owner_user_id,
                    message_id=message_id,
                    item=pending.item,
                    zh=pending.zh or zh,
                )
            if lowered in {"算了", "放弃", "不", "不要", "取消确认", "no", "n", "abort"}:
                pending = ctx.pending_confirm
                ctx.pending_confirm = None
                id_lbl = f"#{pending.item.job_id}" if pending.item.job_id else "交互租约"
                return (
                    f"已放弃操作，{id_lbl}（{pending.item.node_id}）保持运行。"
                    if (pending.zh or zh)
                    else f"Cancelled confirmation; {id_lbl} on {pending.item.node_id} remains active."
                )
            # Interrupted by a new intent -> silently clear confirmation & process new command.
            ctx.pending_confirm = None
            confirm_interrupted_prefix = (
                "（已自动取消刚才的停止确认）\n\n"
                if zh
                else "(Cancelled previous stop confirmation)\n\n"
            )

        reply = self._dispatch_intent(
            owner_user_id=owner_user_id,
            message_id=message_id,
            raw_text=raw_clean,
            text=text,
            lowered=lowered,
            zh=zh,
        )
        return confirm_interrupted_prefix + reply

    def _dispatch_intent(
        self,
        *,
        owner_user_id: str,
        message_id: str,
        raw_text: str,
        text: str,
        lowered: str,
        zh: bool,
    ) -> str:
        tokens = text.split()
        head = tokens[0].lower() if tokens else ""

        # 1. Warm Greeting & 2-Level Help
        greetings = {"你好", "您好", "在吗", "哈喽", "早", "早上好", "hi", "hello", "hey", "/start"}
        helps = {"help", "?", "？", "帮助", "怎么用", "能干嘛", "指令", "菜单", "功能"}
        if lowered in greetings:
            return self._help_text(owner_user_id, zh=zh or lowered in {"你好", "您好", "在吗", "哈喽", "早", "早上好"}, is_greeting=True)
        if head in helps or any(p in lowered for p in ("怎么用", "能干嘛", "有什么功能")):
            return self._help_text(owner_user_id, zh=zh or head in {"？", "帮助", "怎么用", "能干嘛", "指令", "菜单", "功能"}, is_greeting=False)

        # 2. Fleet Overview (`总览` / `空卡` / `有卡吗` / `几张卡空闲` / `能跑吗` / `谁在用` / `status`)
        if lowered in {
            "status", "fleet", "总览", "状态", "空卡", "卡", "有卡吗", "有空卡吗",
            "看卡", "集群", "能跑吗", "谁在用", "几张卡空闲", "还有卡吗",
        } or any(p in lowered for p in ("几张卡", "有没有卡", "有空卡吗", "哪台有卡", "哪台空")):
            return self._cmd_fleet_status(zh=zh)

        # 3. Unified `我` / `我的` (Tasks + Unhandled Inbox) vs. Focused `我的任务` vs. `我的信箱`
        if lowered in {"my", "我", "我的", "看下我的", "我的状态"}:
            return self._cmd_my_hub(owner_user_id, zh=zh)
        if lowered in {
            "我的任务", "任务", "进度", "作业", "排到我了吗", "跑完了吗", "跑得怎么样", "jobs", "tasks",
        } or any(p in lowered for p in ("排到我", "跑完了吗", "我的作业", "我的任务")):
            return self._cmd_my_tasks(owner_user_id, zh=zh)
        if lowered in {
            "我的信箱", "信箱", "消息", "通知", "待办", "有消息吗", "待审批", "审批", "谁在审批",
            "inbox", "pending", "approvals",
        } or any(p in lowered for p in ("有消息吗", "未处理消息", "我的信箱", "谁在审批")):
            return self._cmd_my_inbox(owner_user_id, zh=zh)

        # 4. Mark Inbox Read (`已读` / `清空信箱` / `mark read`)
        if lowered in {"已读", "全部已读", "清空信箱", "清除提醒", "mark read", "read all"}:
            return self._cmd_mark_inbox_read(owner_user_id, zh=zh)

        # 5. Single-node detail (`1` / `2` / `3` / `node-3` / `节点 node-3` / `节点9` / `3号机怎么样`)
        if head in {"node", "节点"} and len(tokens) >= 2:
            resolved = self._resolve_node_shorthand(tokens[1])
            if resolved is None:
                return self._unknown_node_reply(tokens[1], zh=zh)
            return self._cmd_node_status(resolved, zh=zh)
        m_node_attached = re.fullmatch(r"(?:node|节点)[-_]?(\d+)", text, re.IGNORECASE)
        if m_node_attached:
            resolved = self._resolve_node_shorthand(text)
            if resolved is None:
                return self._unknown_node_reply(m_node_attached.group(1), zh=zh)
            return self._cmd_node_status(resolved, zh=zh)
        if len(tokens) == 1:
            resolved_node = self._resolve_node_shorthand(tokens[0])
            if resolved_node is not None:
                return self._cmd_node_status(resolved_node, zh=zh)
        m_node_q = re.search(r"(\d+)\s*号机", text)
        if m_node_q and not any(k in lowered for k in ("约", "盯", "停", "释放", "续", "加急", "优先")):
            resolved_node = self._resolve_node_shorthand(f"{m_node_q.group(1)}号机")
            if resolved_node is None:
                return self._unknown_node_reply(f"{m_node_q.group(1)}号机", zh=zh)
            return self._cmd_node_status(resolved_node, zh=zh)

        # 6. Idle nudge snooze (`没事` / `没事1` / `忽略` / `在跑` / `已知晓` / `snooze`)
        m_snz = re.match(r"^(?:没事|忽略|在跑|正常|已知晓|snooze|ignore)\s*(\d*)$", text, re.IGNORECASE)
        if m_snz:
            idx = int(m_snz.group(1)) if m_snz.group(1) else None
            return self._cmd_snooze_idle(owner_user_id, index=idx, zh=zh)

        # 7. Free-GPU Watch (`盯`, `盯3`, `盯 node-3`, `有空卡叫我`, `取消盯`, `watch`, `unwatch`)
        if lowered in {"取消盯", "不盯了", "停止盯", "关闭提醒", "unwatch"}:
            return self._cmd_unwatch(owner_user_id, zh=zh)
        if (
            head in {"盯", "watch"}
            or re.match(r"^盯(?:\s|\d|node|n|节点|$)", text, re.IGNORECASE)
            or any(p in lowered for p in ("有空卡叫我", "有卡叫我", "有卡通知我", "空卡提醒"))
        ):
            rest = ""
            if any(p in lowered for p in ("有空卡叫我", "有卡叫我", "有卡通知我", "空卡提醒")):
                m_n = re.search(r"(?:node[-_ ]?\d+|\d+\s*号机)", text, re.IGNORECASE)
                rest = m_n.group(0) if m_n else ""
            elif head in {"盯", "watch"}:
                rest = " ".join(tokens[1:]).strip()
            else:
                rest = text[1:].strip()
            return self._cmd_watch(owner_user_id, rest, zh=zh)

        # 8. Priority QOS Request (`提高优先级` / `优先级` / `加急` / `插队` / `提权` / `priority` / `urgent`)
        m_pri = re.match(
            r"^(?:提高优先级|申请优先级|优先级|加急|插队|提权|priority|urgent)\s*(.*)$",
            text,
            re.IGNORECASE,
        )
        if m_pri:
            return self._cmd_priority_request(
                owner_user_id=owner_user_id,
                rest=m_pri.group(1).strip(),
                zh=zh,
            )
        if any(p in lowered for p in ("提高优先级", "申请加急", "想要优先", "排太慢")):
            return self._cmd_priority_request(owner_user_id=owner_user_id, rest="", zh=zh)

        # 9. Pre-warm Interactive Lease (`约 1卡 2h`, `我想连一下GPU`, `开张卡调试`, `book 1g 2h`)
        if (
            head in {"约", "约卡", "预热", "申请交互", "交互卡", "book", "dev"}
            or re.match(r"^约(?:卡)?(?:\s|\d|node|n|节点|cpu|仅cpu)", text, re.IGNORECASE)
            or any(p in lowered for p in ("连一下gpu", "开张卡", "约张卡", "交互式"))
        ):
            if head in {"约", "约卡", "预热", "申请交互", "交互卡", "book", "dev"}:
                rest = " ".join(tokens[1:]).strip()
            elif text.startswith("约"):
                rest = re.sub(r"^约(?:卡)?", "", text).strip()
            else:
                rest = text
            return self._cmd_book_lease(
                owner_user_id=owner_user_id,
                message_id=message_id,
                rest=rest,
                zh=zh,
            )

        # 10. Extend walltime (`续4h`, `续1 7d`, `续#3001 4h`, `加时`, `延到明天`, `我想多跑一会`, `快到期了`, `extend`)
        m_ext = re.match(r"^(?:续时|续|加时|延长|延到明天|extend)\s*(.*)$", text, re.IGNORECASE)
        if m_ext and (
            head in {"续", "续时", "加时", "延长", "延到明天", "extend"}
            or re.match(r"^(?:续时|续|加时|延长)(?:[#\d]|\s|到)", text)
        ):
            return self._cmd_extend(
                owner_user_id=owner_user_id,
                message_id=message_id,
                full_text=text,
                rest=m_ext.group(1).strip(),
                zh=zh,
            )
        if any(p in lowered for p in ("多跑一会", "多跑一会儿", "快到期了", "时间不够", "再跑久点")):
            return self._cmd_extend(
                owner_user_id=owner_user_id,
                message_id=message_id,
                full_text=text,
                rest=text,
                zh=zh,
            )

        # 11. Cancel / Release (with negative-intent guard like `别停` / `不要停`)
        has_neg_stop = any(p in lowered for p in ("别停", "不要停", "别取消", "不要取消", "don't stop", "do not stop"))
        if not has_neg_stop:
            m_rel = re.match(
                r"^(?:release|cancel|stop|释放|取消|停掉|停)\s*(.*)$",
                text,
                re.IGNORECASE,
            )
            if m_rel and (
                head in {"release", "cancel", "stop", "释放", "取消", "停掉", "停"}
                or re.match(r"^(?:release|cancel|stop|释放|取消|停掉|停)[#\d]", text, re.IGNORECASE)
            ):
                rest = m_rel.group(1).strip()
                rel_args = rest.split() if rest else []
                return self._cmd_release(
                    owner_user_id=owner_user_id,
                    message_id=message_id,
                    args=rel_args,
                    zh=zh,
                )
            if any(p in lowered for p in ("帮我停", "停了吧", "不跑了", "关掉", "卡死了")):
                ord_idx = _extract_ordinal_index(text)
                m_h = re.search(r"#(\d+)", text)
                rel_args = [f"#{m_h.group(1)}"] if m_h else ([str(ord_idx)] if ord_idx else [])
                return self._cmd_release(
                    owner_user_id=owner_user_id,
                    message_id=message_id,
                    args=rel_args,
                    zh=zh,
                )

        # 12. Peer swap consent (`swap agree <id>`, `同意换位 <id>`, `同意`, `同意1`, `婉拒`, `婉拒1`)
        if head in {"swap", "换位"} and len(tokens) >= 3:
            sub = tokens[1].lower()
            swap_id = _strip_hash(tokens[2])
            if sub in {"agree", "accept", "yes", "同意"}:
                return self._cmd_swap_respond(owner_user_id, swap_id, "agree", zh=zh)
            if sub in {"decline", "reject", "no", "not_now", "拒绝", "婉拒"}:
                return self._cmd_swap_respond(owner_user_id, swap_id, "not_now", zh=zh)
        m_sw_ok = re.match(r"^(?:同意换位|同意)\s*(.*)$", text)
        if m_sw_ok and (head in {"同意换位", "同意"} or re.match(r"^同意\d+$", text)):
            target = _strip_hash(m_sw_ok.group(1).split()[0]) if m_sw_ok.group(1).strip() else None
            return self._cmd_swap_contextual(owner_user_id, target, "agree", zh=zh)
        m_sw_no = re.match(r"^(?:拒绝换位|拒绝|婉拒)\s*(.*)$", text)
        if m_sw_no and (head in {"拒绝换位", "拒绝", "婉拒"} or re.match(r"^(?:拒绝|婉拒)\d+$", text)):
            target = _strip_hash(m_sw_no.group(1).split()[0]) if m_sw_no.group(1).strip() else None
            return self._cmd_swap_contextual(owner_user_id, target, "not_now", zh=zh)

        # 13. Admin-gated approvals (`approve <id>`, `批准 <id>`, `批`, `批1`, `拒1`)
        m_adm_ok = re.match(r"^(?:approve|批准|批)\s*(.*)$", text, re.IGNORECASE)
        if m_adm_ok and (head in {"approve", "批准", "批"} or re.match(r"^(?:批准|批)[#\d]", text)):
            return self._cmd_admin_contextual(
                actor_user_id=owner_user_id,
                message_id=message_id,
                rest=m_adm_ok.group(1).strip(),
                approve=True,
                zh=zh,
            )
        m_adm_no = re.match(r"^(?:deny|decline|reject|驳回|拒)\s*(.*)$", text, re.IGNORECASE)
        if m_adm_no and (head in {"deny", "decline", "reject", "驳回", "拒"} or re.match(r"^(?:驳回|拒)[#\d]", text)):
            return self._cmd_admin_contextual(
                actor_user_id=owner_user_id,
                message_id=message_id,
                rest=m_adm_no.group(1).strip(),
                approve=False,
                zh=zh,
            )

        # 14. Layer 3: Smart Soft-Landing Fallback (Zero Dead-Ends)
        return self._smart_fallback(raw_text=raw_text, lowered=lowered, zh=zh)

    # ------------------------------------------------------------------
    # Layer 1 & Layer 3: Clean 2-Level Help & Smart Fallback
    # ------------------------------------------------------------------

    def _help_text(
        self, owner_user_id: str, *, zh: bool, is_greeting: bool = False
    ) -> str:
        inbox_count = 0
        if is_greeting:
            try:
                inbox_bundle = self._collect_inbox_items(owner_user_id)
                inbox_count = inbox_bundle["total"]
            except Exception:  # noqa: BLE001
                inbox_count = 0

        if zh:
            subtitle = (
                f"你有 {inbox_count} 条未处理消息，发「我」即可一并查看。"
                if inbox_count > 0
                else "直接发中文即可使用，不用背指令。"
            )
            body = (
                f"LabRack 算力助手\n"
                f"{subtitle}\n\n"
                f"总览\n"
                f"· 空卡 / 总览 — 集群空卡与排队\n"
                f"· 1 / 2 / 3 — 单台机器详情\n\n"
                f"我\n"
                f"· 我 / 我的 — 任务与未处理信箱\n"
                f"· 我的任务 / 我的信箱 — 单独查看"
            )
            return _with_signpost(body, "先发「总览」或「我」，相关操作会在卡片底部提示")

        subtitle_en = (
            f"You have {inbox_count} unhandled inbox item(s) — reply 'my' to view."
            if inbox_count > 0
            else "Reply naturally — no commands to memorize."
        )
        body_en = (
            f"LabRack Assistant\n"
            f"{subtitle_en}\n\n"
            f"Fleet\n"
            f"· status — Free GPUs & queue\n"
            f"· 1 / 2 / 3 — Workstation detail\n\n"
            f"Me\n"
            f"· my — Tasks & unhandled inbox\n"
            f"· tasks / inbox — Focused view"
        )
        return _with_signpost(body_en, "Start with 'status' or 'my'; next actions appear at the bottom of each card")

    def _smart_fallback(self, *, raw_text: str, lowered: str, zh: bool) -> str:
        # Weak clue: waiting / queue slowness
        if any(k in lowered for k in ("慢", "等太久", "不开始", "排多久", "还没跑", "wait", "slow", "queue")):
            return _with_signpost(
                "想看排队进度或申请优先队列吗？\n· 发「我的任务」查看排队顺位与预计开始时间\n· 发「提高优先级」为排队作业申请加急"
                if zh
                else "Checking queue wait or need priority?\n· Reply 'tasks' for queue rank & ETA\n· Reply 'priority' to request Priority QOS",
                "回「我的任务」或「提高优先级」" if zh else "Reply 'tasks' or 'priority'",
            )
        # Honest boundary: scripts / logs / SSH
        if any(k in lowered for k in ("提交", "脚本", "train", "python", "日志", "log", "ssh", "vscode", "连不上")):
            return _with_signpost(
                "提交训练脚本与查看日志请在终端或网页端操作。\n微信适合随时查空卡、盯卡、加时、加急、释放和响应消息。"
                if zh
                else "Submit scripts and inspect logs from your terminal or Web dashboard.\nUse WeChat for free-GPU checks, watches, extensions, priority requests, cancellations, and inbox actions.",
                "回「总览」看空卡 · 「我」看任务与信箱" if zh else "Reply 'status' or 'my'",
            )
        # General calm redirect (zero harsh error tone)
        if zh:
            return (
                f"想查算力还是管理任务？你可以直接发：\n"
                f"· 「总览」— 看现在哪台有空卡\n"
                f"· 「我」— 看你的任务与未处理消息\n"
                f"· 「帮助」— 查看全部入口"
            )
        return (
            f"Looking for free GPUs or your tasks? Try:\n"
            f"· 'status' — Fleet free GPUs & queue\n"
            f"· 'my' — Your tasks & unhandled inbox\n"
            f"· 'help' — Main shortcuts"
        )

    def _unknown_node_reply(self, raw_node: str, *, zh: bool) -> str:
        nodes_str = self._node_list_text()
        if zh:
            return _with_signpost(
                f"未找到节点「{raw_node}」，当前集群节点：{nodes_str}。",
                "回「1 / 2 / 3」看单机 · 「总览」看全部空卡",
            )
        return _with_signpost(
            f"Unknown workstation '{raw_node}'. Available nodes: {nodes_str}.",
            "Reply '1 / 2 / 3' for node detail or 'status' for fleet overview",
        )

    # ------------------------------------------------------------------
    # Fleet & Node Decision Cards
    # ------------------------------------------------------------------

    def _soonest_release_minutes(self, node: NodeStatusView) -> Optional[int]:
        remaining: List[int] = []
        for job in node.running_jobs:
            if job.gpu_count > 0:
                rem = max(0, job.walltime_limit_minutes - job.elapsed_minutes)
                remaining.append(rem)
        return min(remaining) if remaining else None

    def _cmd_fleet_status(self, *, zh: bool) -> str:
        fleet = self._fleet.get_fleet_status()
        s = fleet.summary
        lines = [
            (
                f"集群概况：{s.online_nodes}/{s.total_nodes} 在线 · "
                f"空闲 GPU {s.free_gpus}/{s.total_gpus} · 排队 {s.queued_jobs}"
                if zh
                else f"Fleet Status: {s.online_nodes}/{s.total_nodes} online, "
                f"{s.free_gpus}/{s.total_gpus} GPUs free, {s.queued_jobs} queued"
            )
        ]
        for node in fleet.nodes:
            if node.health != "online":
                state_label = (
                    f"⚪ {node.node_id}：{node.health}（{node.health_note or '不可用'}）"
                    if zh
                    else f"- {node.node_id}: {node.health} ({node.health_note or 'unavailable'})"
                )
                lines.append(state_label)
                continue
            if node.free_gpu_count > 0:
                lines.append(
                    f"🟢 {node.node_id}（{node.gpu_model}）：空 {node.free_gpu_count}/{node.gpu_count} 张"
                    + (f" · 排队 {len(node.queue)}" if node.queue else "")
                    if zh
                    else f"- {node.node_id} ({node.gpu_model}): "
                    f"{node.free_gpu_count}/{node.gpu_count} free, queue={len(node.queue)}"
                )
            else:
                soonest = self._soonest_release_minutes(node)
                eta_hint = (
                    f" · 最快约 {_format_minutes(soonest)} 后空卡"
                    if soonest is not None
                    else ""
                )
                eta_hint_en = (
                    f", soonest ~{_format_minutes(soonest)}"
                    if soonest is not None
                    else ""
                )
                lines.append(
                    f"⏳ {node.node_id}（{node.gpu_model}）：0/{node.gpu_count} 空 · 排队 {len(node.queue)}{eta_hint}"
                    if zh
                    else f"- {node.node_id} ({node.gpu_model}): "
                    f"0/{node.gpu_count} free, queue={len(node.queue)}{eta_hint_en}"
                )

        if s.free_gpus > 0:
            hint = (
                "回「1 / 2 / 3」看单机 · 「约 1卡 2h」预热交互卡 · 「我」看自己"
                if zh
                else "Reply '1/2/3' for node · 'book 1g 2h' for lease · 'my' for tasks"
            )
        else:
            hint = (
                "回「1 / 2 / 3」看单机 · 「盯」有空卡时通知你 · 「我」看自己"
                if zh
                else "Reply '1/2/3' for node · 'watch' for free-GPU alert · 'my' for tasks"
            )
        return _with_signpost("\n".join(lines), hint)

    def _cmd_node_status(self, node_id: str, *, zh: bool) -> str:
        node = self._fleet.get_node_status(node_id)
        if node is None:
            return self._unknown_node_reply(node_id, zh=zh)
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
            return _with_signpost(
                "\n".join(lines),
                "回「总览」查看其他在线机器" if zh else "Reply 'status' to check other workstations",
            )

        res_cpus = node.host_resources.reserved_cpus or 0
        res_mem = node.host_resources.reserved_mem_gb or 0.0
        lines.append(
            f"GPU: {node.free_gpu_count}/{node.gpu_count} free ({node.busy_gpu_count} busy), "
            f"CPU: {res_cpus}/{node.host_resources.allocatable_cpus}, "
            f"RAM: {res_mem:.0f}/{node.host_resources.allocatable_mem_gb:.0f}GB"
        )
        soonest = self._soonest_release_minutes(node)
        if node.free_gpu_count == 0 and soonest is not None:
            lines.append(
                f"最快预计释放：约 {_format_minutes(soonest)} 后"
                if zh
                else f"Soonest release: ~{_format_minutes(soonest)}"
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

        if node.free_gpu_count > 0:
            hint = (
                f"回「约 {node.node_id} 1卡 2h」预热交互卡 · 「总览」返回"
                if zh
                else f"Reply 'book {node.node_id} 1g 2h' or 'status'"
            )
        else:
            hint = (
                f"回「盯 {node.node_id}」有空卡时通知你 · 「总览」返回"
                if zh
                else f"Reply 'watch {node.node_id}' or 'status'"
            )
        return _with_signpost("\n".join(lines), hint)

    # ------------------------------------------------------------------
    # Unified `我` (Tasks + Inbox), `我的任务`, `我的信箱` & Reusable Rich Card
    # ------------------------------------------------------------------

    def _collect_my_items(
        self, owner_user_id: str
    ) -> Tuple[
        List[_ContextItem],
        List[PrivateJobView],
        List[Dict[str, Any]],
        Dict[Tuple[str, str], JobTemplateView],
    ]:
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
        lease_job_keys = {
            (str(ls["node_id"]), str(ls["job_id"]))
            for ls in active_leases
            if ls.get("job_id")
        }
        batch_jobs = [
            job for job in my_jobs.jobs if (job.node_id, job.job_id) not in lease_job_keys
        ]
        tpl_map = {
            (t.node_id, t.last_job_id): t
            for t in my_jobs.templates
            if t.last_job_id
        }

        items: List[_ContextItem] = []
        running_batch = [j for j in batch_jobs if j.state != "pending"]
        running_leases = [ls for ls in active_leases if str(ls.get("state")) == "running"]
        queued_leases = [ls for ls in active_leases if str(ls.get("state")) != "running"]
        pending_batch = [j for j in batch_jobs if j.state == "pending"]

        for job in running_batch:
            items.append(
                _ContextItem(
                    index=len(items) + 1,
                    kind="job",
                    node_id=job.node_id,
                    job_id=job.job_id,
                    lease_id=None,
                    state=job.state,
                    walltime_limit_minutes=job.walltime_limit_minutes,
                )
            )
        for lease in running_leases:
            items.append(
                _ContextItem(
                    index=len(items) + 1,
                    kind="lease",
                    node_id=str(lease["node_id"]),
                    job_id=str(lease["job_id"]) if lease.get("job_id") else None,
                    lease_id=str(lease["lease_id"]),
                    state=str(lease["state"]),
                    walltime_limit_minutes=int(lease.get("duration_minutes") or 0),
                    lease_version=int(lease.get("version") or 1),
                )
            )
        for job in pending_batch:
            items.append(
                _ContextItem(
                    index=len(items) + 1,
                    kind="job",
                    node_id=job.node_id,
                    job_id=job.job_id,
                    lease_id=None,
                    state=job.state,
                    walltime_limit_minutes=job.walltime_limit_minutes,
                )
            )
        for lease in queued_leases:
            items.append(
                _ContextItem(
                    index=len(items) + 1,
                    kind="lease",
                    node_id=str(lease["node_id"]),
                    job_id=str(lease["job_id"]) if lease.get("job_id") else None,
                    lease_id=str(lease["lease_id"]),
                    state=str(lease["state"]),
                    walltime_limit_minutes=int(lease.get("duration_minutes") or 0),
                    lease_version=int(lease.get("version") or 1),
                )
            )

        ctx = self._get_context(owner_user_id)
        ctx.items = items
        ctx.updated_at = _ensure_utc(self._clock())
        return items, batch_jobs, active_leases, tpl_map

    def _gpu_vitals_line(
        self, node: Optional[NodeStatusView], gpu_indices: List[int], *, zh: bool
    ) -> Optional[str]:
        if node is None:
            return None
        if node.health != "online":
            return "遥测过时" if zh else "Telemetry stale"
        if not gpu_indices:
            return None
        slots = [
            g
            for g in node.gpus
            if g.index in set(gpu_indices) and g.observed_usage is not None
        ]
        if not slots:
            return None
        vram_used = sum(
            s.observed_usage.vram_used_gb for s in slots if s.observed_usage is not None
        )
        vram_total = sum(
            s.observed_usage.vram_total_gb for s in slots if s.observed_usage is not None
        )
        avg_util = (
            sum(
                s.observed_usage.compute_utilization_pct
                for s in slots
                if s.observed_usage is not None
            )
            / len(slots)
        )
        if vram_total <= 0:
            return None
        return (
            f"显存 {vram_used:.1f}/{vram_total:.0f} GB · 算力 {avg_util:.0f}%"
            if zh
            else f"VRAM {vram_used:.1f}/{vram_total:.0f} GB · Compute {avg_util:.0f}%"
        )

    def _render_single_task_block(
        self,
        it: _ContextItem,
        *,
        now: datetime,
        node_map: Dict[str, NodeStatusView],
        job_map: Dict[Tuple[str, str], PrivateJobView],
        lease_map: Dict[str, Dict[str, Any]],
        tpl_map: Dict[Tuple[str, str], JobTemplateView],
        zh: bool,
    ) -> str:
        node = node_map.get(it.node_id)
        if it.kind == "job" and it.job_id:
            job = job_map[(it.node_id, it.job_id)]
            tpl = tpl_map.get((job.node_id, job.job_id))
            cmd = _truncate_command(_resolve_job_command(job, tpl))
            cwd = _short_path(_resolve_job_work_dir(job, tpl))

            if job.state == "pending":
                eta = _format_eta(now, job.estimated_start_at, zh=zh)
                rank_str = (
                    (f"排队第 {job.queue_position}" if job.queue_position else "排队中")
                    if zh
                    else (f"queue #{job.queue_position}" if job.queue_position else "queued")
                )
                eta_suffix = f"（{eta}）" if eta and zh else (f" ({eta})" if eta else "")
                res_str = "仅 CPU" if job.gpu_count == 0 else f"{job.gpu_count} GPU"
                card = [f"[{it.index}] ⏳ #{job.job_id} · {job.node_id} · {res_str} · {rank_str}{eta_suffix}"]
                if cmd:
                    card.append(f"❯ {cmd}")
                if cwd:
                    card.append(cwd)
                return "\n".join(card)

            is_cpu = job.gpu_count == 0
            badge = "🔵" if is_cpu else "🟢"
            state_lbl = (
                ("运行中（仅 CPU）" if is_cpu else "运行中")
                if zh
                else ("Running (CPU-only)" if is_cpu else "Running")
            )
            card = [f"[{it.index}] {badge} #{job.job_id} · {job.node_id} · {state_lbl}"]
            if not is_cpu:
                vitals = self._gpu_vitals_line(node, job.allocated_gpu_indices, zh=zh)
                if vitals:
                    card.append(vitals)
            else:
                own_mem = job.mem_observed_used_gb
                mem_str = f"{own_mem:.1f} GB" if own_mem is not None else "—"
                pool_used = node.mem_observed_used_gb if node else None
                pool_max = node.host_resources.allocatable_mem_gb if node else None
                if pool_used is not None and pool_max:
                    card.append(
                        f"内存 {mem_str} · 共享池 {pool_used:.0f}/{pool_max:.0f} GB"
                        if zh
                        else f"RAM {mem_str} · Pool {pool_used:.0f}/{pool_max:.0f} GB"
                    )
                else:
                    card.append(f"内存 {mem_str}" if zh else f"RAM {mem_str}")
            if cmd:
                card.append(f"❯ {cmd}")
            rem = max(0, job.walltime_limit_minutes - job.elapsed_minutes)
            res_part = (
                f"{job.requested_cpus}c"
                if is_cpu
                else f"{job.gpu_count} GPU · {job.requested_cpus}c"
            )
            time_part = (
                f"{_format_minutes(job.elapsed_minutes)} / {_format_minutes(job.walltime_limit_minutes)}（剩 {_format_minutes(rem)}）"
                if zh
                else f"{_format_minutes(job.elapsed_minutes)} / {_format_minutes(job.walltime_limit_minutes)} ({_format_minutes(rem)} left)"
            )
            card.append(f"{cwd} · {res_part} · {time_part}" if cwd else f"{res_part} · {time_part}")
            return "\n".join(card)

        # Interactive Lease (always shows #job_id when scheduled, never bare hex when awaiting approval)
        assert it.lease_id is not None
        ls = lease_map[it.lease_id]
        l_state = str(ls.get("state") or "")
        badge = "🟢" if l_state == "running" else "⏳"
        dur_m = int(ls.get("duration_minutes") or 0)
        if ls.get("job_id"):
            state_text = (
                {"running": "交互租约（运行中）", "queued": "交互租约（排队中）"}.get(l_state, f"交互租约（{l_state}）")
                if zh
                else f"Interactive Lease ({l_state})"
            )
            card = [f"[{it.index}] {badge} #{ls['job_id']} · {ls['node_id']} · {state_text}"]
            if node is not None:
                matched_pub = next(
                    (j for j in node.running_jobs if j.job_id == str(ls["job_id"])),
                    None,
                )
                if matched_pub is not None:
                    vitals = self._gpu_vitals_line(
                        node, matched_pub.allocated_gpu_indices, zh=zh
                    )
                    if vitals:
                        card.append(vitals)
            rem_part = ""
            if ls.get("ends_at"):
                try:
                    ends_dt = _ensure_utc(datetime.fromisoformat(str(ls["ends_at"])))
                    rem_m = max(0, int((ends_dt - now).total_seconds() // 60))
                    rem_part = f" · 剩 {_format_minutes(rem_m)}" if zh else f" · {_format_minutes(rem_m)} left"
                except ValueError:
                    pass
            card.append(
                f"{ls['gpu_count']} GPU · 时长 {_format_minutes(dur_m)}{rem_part}"
                if zh
                else f"{ls['gpu_count']} GPU · {_format_minutes(dur_m)}{rem_part}"
            )
            return "\n".join(card)

        # Unscheduled lease (e.g., awaiting_approval) — clean label, zero random hex noise
        label = (
            "待审批 · 交互租约"
            if l_state == "awaiting_approval"
            else f"交互租约（{l_state}）"
        ) if zh else (
            "Awaiting Approval · Interactive Lease"
            if l_state == "awaiting_approval"
            else f"Interactive Lease ({l_state})"
        )
        return f"[{it.index}] ⏳ {ls['node_id']} · {label}（{ls['gpu_count']} GPU · {_format_minutes(dur_m)}）"

    def _render_tasks_body(
        self,
        *,
        items: List[_ContextItem],
        batch_jobs: List[PrivateJobView],
        active_leases: List[Dict[str, Any]],
        tpl_map: Dict[Tuple[str, str], JobTemplateView],
        zh: bool,
    ) -> str:
        now = _ensure_utc(self._clock())
        fleet = self._fleet.get_fleet_status()
        node_map = {n.node_id: n for n in fleet.nodes}
        job_map = {(j.node_id, j.job_id): j for j in batch_jobs}
        lease_map = {str(ls["lease_id"]): ls for ls in active_leases}

        active_items = [it for it in items if it.state not in {"pending", "queued", "awaiting_approval"}]
        queued_items = [it for it in items if it.state in {"pending", "queued", "awaiting_approval"}]

        sections: List[str] = []
        if active_items:
            sec_lines = [
                f"🟢 运行中（{len(active_items)}）" if zh else f"🟢 Running ({len(active_items)})"
            ]
            for it in active_items:
                sec_lines.append(
                    self._render_single_task_block(
                        it,
                        now=now,
                        node_map=node_map,
                        job_map=job_map,
                        lease_map=lease_map,
                        tpl_map=tpl_map,
                        zh=zh,
                    )
                )
            sections.append("\n\n".join(sec_lines))

        if queued_items:
            sec_lines = [
                f"⏳ 排队中（{len(queued_items)}）" if zh else f"⏳ Queued ({len(queued_items)})"
            ]
            for it in queued_items:
                sec_lines.append(
                    self._render_single_task_block(
                        it,
                        now=now,
                        node_map=node_map,
                        job_map=job_map,
                        lease_map=lease_map,
                        tpl_map=tpl_map,
                        zh=zh,
                    )
                )
            sections.append("\n\n".join(sec_lines))

        return f"\n\n{_DIVIDER}\n".join(sections)

    def _dynamic_task_footer(self, items: List[_ContextItem], *, zh: bool) -> str:
        parts: List[str] = []
        if items:
            first_idx = items[0].index
            parts.append(f"停{first_idx}" if zh else f"stop {first_idx}")
            parts.append(f"续{first_idx} 4h" if zh else f"extend {first_idx} 4h")
        pending_batch = next((it for it in items if it.kind == "job" and it.state == "pending"), None)
        if pending_batch is not None:
            parts.append(f"加急{pending_batch.index}" if zh else f"priority {pending_batch.index}")
        parts.append("总览" if zh else "status")
        prefix = "任务操作：" if zh else "Actions: "
        return prefix + " · ".join(parts)

    def _collect_inbox_items(self, owner_user_id: str) -> Dict[str, Any]:
        """Collect all unhandled inbox items (swaps, admin reviews, idle nudges, unread notices)."""
        swaps = [
            s
            for s in self._store.list_swap_requests(status="pending")
            if (owner_user_id in s.consents and s.consents.get(owner_user_id) == "pending")
            or (
                s.stage == "running_owner"
                and s.running_target_owner_user_id == owner_user_id
                and s.running_owner_decision == "pending"
            )
        ]

        admins: List[Tuple[str, str]] = []
        if self._identity.is_admin(owner_user_id):
            admins = self._list_pending_admin_items(owner_user_id)

        raw_notifs = self._store.list_notifications(owner_user_id, limit=30)
        idles = [
            r
            for r in raw_notifs
            if r.category == "idle_nudge" and r.status in {"unread", "read"}
        ]
        # Other unread notifications that aren't already represented by live swaps/admin/idle lists
        handled_cats = {"idle_nudge", "swap_request", "admin_request"}
        others = [
            r
            for r in raw_notifs
            if r.status == "unread" and r.category not in handled_cats
        ]

        ctx = self._get_context(owner_user_id)
        ctx.inbox_swaps = [s.swap_id for s in swaps]
        ctx.inbox_idles = [r.message_id for r in idles]
        ctx.inbox_unread_ids = [r.message_id for r in others]
        if swaps:
            ctx.latest_swap_id = swaps[0].swap_id
        if idles:
            ctx.latest_idle_message_id = idles[0].message_id

        return {
            "swaps": swaps,
            "admins": admins,
            "idles": idles,
            "others": others,
            "total": len(swaps) + len(admins) + len(idles) + len(others),
        }

    def _render_inbox_section(
        self,
        inbox: Dict[str, Any],
        *,
        task_items: Optional[List[_ContextItem]] = None,
        zh: bool,
    ) -> str:
        swaps = inbox["swaps"]
        admins = inbox["admins"]
        idles = inbox["idles"]
        others = inbox["others"]
        total = inbox["total"]

        lines: List[str] = [
            f"📬 未处理信箱（{total}）" if zh else f"📬 Unhandled Inbox ({total})"
        ]

        for idx, s in enumerate(swaps, start=1):
            tag = f" [换{idx}]" if len(swaps) > 1 else ""
            cmd_ok = f"同意{idx}" if len(swaps) > 1 else "同意"
            cmd_no = f"婉拒{idx}" if len(swaps) > 1 else "婉拒"
            if zh:
                lines.append(
                    f"🤝 换位请求{tag} · {s.node_id} · #{s.requester_job_id} 想与你的 #{s.target_job_id} 换位\n"
                    f"↳ 回「{cmd_ok}」或「{cmd_no}」"
                )
            else:
                lines.append(
                    f"🤝 Swap{tag} · {s.node_id} · #{s.requester_job_id} <-> #{s.target_job_id}\n"
                    f"↳ Reply 'swap agree {s.swap_id}' or 'swap decline {s.swap_id}'"
                )

        for idx, (tid, desc) in enumerate(admins, start=1):
            tag = f" [批{idx}]" if len(admins) > 1 else ""
            cmd_ok = f"批{idx}" if len(admins) > 1 else "批"
            cmd_no = f"拒{idx}" if len(admins) > 1 else "拒"
            if zh:
                lines.append(
                    f"📋 待审批{tag} · {desc}\n"
                    f"↳ 回「{cmd_ok}」批准或「{cmd_no}」驳回"
                )
            else:
                lines.append(
                    f"📋 Pending Approval [{idx}] · {desc} ({tid})\n"
                    f"↳ Reply 'approve {idx}' or 'deny {idx}'"
                )

        for idx, r in enumerate(idles, start=1):
            tag = f" [闲{idx}]" if len(idles) > 1 else ""
            cmd_snz = f"没事{idx}" if len(idles) > 1 else "没事"
            if zh:
                lines.append(
                    f"💤 {r.title}\n"
                    f"↳ 回「{cmd_snz}」静音 2 小时"
                )
            else:
                lines.append(
                    f"💤 {r.title}\n"
                    f"↳ Reply 'snooze' to silence for 2h"
                )

        for r in others[:5]:
            icon = "⏱" if r.category == "walltime_warning" else "🔔"
            action_hint = "回「已读」标记已处理" if zh else "Reply 'mark read'"
            if r.category == "walltime_warning" and task_items:
                jid = str(r.action_payload.get("job_id") or "")
                matched = next((it for it in task_items if it.job_id == jid), None)
                if matched:
                    action_hint = (
                        f"回「续{matched.index} 4h」申请加时 · 「已读」"
                        if zh
                        else f"Reply 'extend {matched.index} 4h' or 'mark read'"
                    )
            lines.append(f"{icon} {r.title}\n↳ {action_hint}")

        return "\n\n".join(lines)

    def _cmd_my_hub(self, owner_user_id: str, *, zh: bool) -> str:
        """Unified `我` / `我的` view: My Tasks + Unhandled Inbox."""
        items, batch_jobs, active_leases, tpl_map = self._collect_my_items(owner_user_id)
        inbox = self._collect_inbox_items(owner_user_id)

        if not items and inbox["total"] == 0:
            return _with_signpost(
                "当前没有运行中或排队中的任务，信箱也已清空。"
                if zh
                else "No active jobs, leases, or unhandled inbox items.",
                "回「空卡」看空闲 GPU · 「约 1卡 2h」预热交互租约"
                if zh
                else "Reply 'status' for free GPUs or 'book 1g 2h' for a lease",
            )

        active_cnt = sum(1 for it in items if it.state not in {"pending", "queued", "awaiting_approval"})
        queued_cnt = len(items) - active_cnt

        parts: List[str] = []
        if zh:
            summary_bits: List[str] = []
            if items:
                summary_bits.append(f"{active_cnt} 活跃 · {queued_cnt} 排队")
            else:
                summary_bits.append("暂无任务")
            if inbox["total"] > 0:
                summary_bits.append(f"{inbox['total']} 待处理")
            parts.append("我的状态 · " + " · ".join(summary_bits))
        else:
            parts.append(
                f"My Overview · {active_cnt} active · {queued_cnt} queued"
                + (f" · {inbox['total']} inbox" if inbox["total"] > 0 else "")
            )

        if items:
            parts.append(
                self._render_tasks_body(
                    items=items,
                    batch_jobs=batch_jobs,
                    active_leases=active_leases,
                    tpl_map=tpl_map,
                    zh=zh,
                )
            )

        if inbox["total"] > 0:
            inbox_text = self._render_inbox_section(inbox, task_items=items, zh=zh)
            if items:
                parts.append(f"{_DIVIDER}\n{inbox_text}")
            else:
                parts.append(inbox_text)

        footer = (
            self._dynamic_task_footer(items, zh=zh)
            if items
            else ("按上方提示回复即可 · 「空卡」看集群" if zh else "Reply as prompted above · 'status' for fleet")
        )
        return _with_signpost("\n\n".join(parts), footer)

    def _cmd_my_tasks(self, owner_user_id: str, *, zh: bool) -> str:
        """Focused `我的任务` view (tasks only, zero inbox noise)."""
        items, batch_jobs, active_leases, tpl_map = self._collect_my_items(owner_user_id)
        if not items:
            return _with_signpost(
                "当前没有运行中或排队中的任务。" if zh else "You have no active jobs or leases.",
                "回「空卡」看空闲 GPU · 「约 1卡 2h」预热交互租约"
                if zh
                else "Reply 'status' for free GPUs or 'book 1g 2h' for a lease",
            )
        active_cnt = sum(1 for it in items if it.state not in {"pending", "queued", "awaiting_approval"})
        queued_cnt = len(items) - active_cnt
        header = (
            f"我的任务 · {active_cnt} 活跃 · {queued_cnt} 排队"
            if zh
            else f"My Tasks · {active_cnt} active · {queued_cnt} queued"
        )
        body = header + "\n\n" + self._render_tasks_body(
            items=items,
            batch_jobs=batch_jobs,
            active_leases=active_leases,
            tpl_map=tpl_map,
            zh=zh,
        )
        return _with_signpost(body, self._dynamic_task_footer(items, zh=zh))

    def _cmd_my_inbox(self, owner_user_id: str, *, zh: bool) -> str:
        """Focused `我的信箱` view (unhandled inbox items only)."""
        items, _, _, _ = self._collect_my_items(owner_user_id)
        inbox = self._collect_inbox_items(owner_user_id)
        if inbox["total"] == 0:
            return _with_signpost(
                "信箱已清空，当前没有待处理消息。" if zh else "Inbox clear — no unhandled items.",
                "回「我」看当前状态 · 「总览」看集群空卡" if zh else "Reply 'my' or 'status'",
            )
        body = self._render_inbox_section(inbox, task_items=items, zh=zh)
        hint = (
            "按每条下方提示回复即可 · 「已读」清空纯提醒"
            if zh
            else "Reply as prompted above · 'mark read' to clear notices"
        )
        return _with_signpost(body, hint)

    def _cmd_mark_inbox_read(self, owner_user_id: str, *, zh: bool) -> str:
        if self._notifications is None:
            return _with_signpost(
                "通知服务暂不可用。" if zh else "Notification service unavailable.",
                "回「我」查看当前状态" if zh else "Reply 'my'",
            )
        inbox = self._collect_inbox_items(owner_user_id)
        unread_ids = list(inbox["others"])
        count = 0
        for rec in unread_ids:
            try:
                self._notifications.mark_read(owner_user_id, rec.message_id)
                count += 1
            except Exception:  # noqa: BLE001
                continue
        if count == 0:
            return _with_signpost(
                "当前没有可标记已读的纯提醒消息。" if zh else "No unread info notifications to clear.",
                "回「我的信箱」看待办项 · 「我」看任务" if zh else "Reply 'inbox' or 'my'",
            )
        return _with_signpost(
            f"✅ 已将 {count} 条提醒消息标记为已读。" if zh else f"Marked {count} notification(s) as read.",
            "回「我」查看最新状态" if zh else "Reply 'my'",
        )

    # ------------------------------------------------------------------
    # Priority QOS Request (`提高优先级` / `加急`)
    # ------------------------------------------------------------------

    def _cmd_priority_request(
        self,
        *,
        owner_user_id: str,
        rest: str,
        zh: bool,
    ) -> str:
        items, batch_jobs, active_leases, tpl_map = self._collect_my_items(owner_user_id)
        eligible = [it for it in items if it.kind == "job" and it.state == "pending"]

        tokens = rest.split() if rest else []
        explicit_target: Optional[_ContextItem] = None
        explicit_invalid_reason: Optional[str] = None
        reason_tokens = list(tokens)

        if tokens:
            first = tokens[0]
            cleaned = _strip_hash(first)
            if first.startswith("#") and cleaned.isdigit():
                matched = next((it for it in items if it.job_id == cleaned), None)
                if matched is not None:
                    reason_tokens = tokens[1:]
                    if matched.kind == "job" and matched.state == "pending":
                        explicit_target = matched
                    else:
                        explicit_invalid_reason = f"#{matched.job_id}"
            elif cleaned.isdigit():
                idx = int(cleaned)
                matched = next((it for it in items if it.index == idx or it.job_id == cleaned), None)
                if matched is not None:
                    reason_tokens = tokens[1:]
                    if matched.kind == "job" and matched.state == "pending":
                        explicit_target = matched
                    else:
                        explicit_invalid_reason = (
                            f"#{matched.job_id}" if matched.job_id else f"[{matched.index}]"
                        )

        if not eligible:
            if explicit_invalid_reason:
                return _with_signpost(
                    f"作业 {explicit_invalid_reason} 已在运行中（或为交互租约），无需排期加急。"
                    if zh
                    else f"Task {explicit_invalid_reason} is already active and cannot request queue priority.",
                    "想延长运行时长请回「续1 4h」 · 「我的任务」看全部任务"
                    if zh
                    else "Reply 'extend 1 4h' to extend runtime or 'tasks'",
                )
            return _with_signpost(
                "你当前没有排队中的批处理作业，无法申请提高优先级。\n运行中任务如需加时请发「续4h」。"
                if zh
                else "You have no queued batch jobs eligible for Priority QOS.",
                "回「我的任务」查看当前任务 · 「空卡」看集群" if zh else "Reply 'tasks' or 'status'",
            )

        target_item: Optional[_ContextItem] = explicit_target
        if target_item is None and explicit_invalid_reason is None and len(eligible) == 1:
            target_item = eligible[0]

        if target_item is None:
            # Rich disambiguation: re-index ONLY eligible queued jobs (WYSIWYG) and show full rich cards!
            reindexed = [
                _ContextItem(
                    index=i,
                    kind=it.kind,
                    node_id=it.node_id,
                    job_id=it.job_id,
                    lease_id=it.lease_id,
                    state=it.state,
                    walltime_limit_minutes=it.walltime_limit_minutes,
                )
                for i, it in enumerate(eligible, start=1)
            ]
            ctx = self._get_context(owner_user_id)
            ctx.items = reindexed
            ctx.updated_at = _ensure_utc(self._clock())

            lead = (
                f"{explicit_invalid_reason} 不在排队中；以下是你当前可申请提高优先级的排队作业："
                if explicit_invalid_reason
                else f"你有 {len(reindexed)} 个排队作业可申请提高优先级，请指定编号："
            ) if zh else (
                f"{explicit_invalid_reason} is not queued; eligible queued jobs:"
                if explicit_invalid_reason
                else f"You have {len(reindexed)} queued jobs eligible for Priority QOS:"
            )
            cards = self._render_tasks_body(
                items=reindexed,
                batch_jobs=batch_jobs,
                active_leases=active_leases,
                tpl_map=tpl_map,
                zh=zh,
            )
            hint = (
                "回「加急1」为 [1] 申请优先队列（可附理由，如「加急1 明天截稿」）"
                if zh
                else "Reply 'priority 1 [reason]' to submit"
            )
            return _with_signpost(f"{lead}\n\n{cards}", hint)

        assert target_item.job_id is not None
        reason = " ".join(reason_tokens).strip() or "Requested via WeChat"
        try:
            view = self._admin.submit_priority_request(
                owner_user_id,
                PriorityRequestCreate(
                    node_id=target_item.node_id,
                    job_id=target_item.job_id,
                    requested_qos="priority",
                    reason=reason,
                ),
            )
        except AdminForbiddenError as exc:
            return _format_raw_exception(exc, status=403, code="FORBIDDEN", zh=zh)
        except AdminNotFoundError as exc:
            return _format_raw_exception(exc, status=404, code="NOT_FOUND", zh=zh)
        except AdminConflictError as exc:
            return _format_raw_exception(exc, status=409, code="CONFLICT", zh=zh)
        except AdminValidationError as exc:
            return _format_raw_exception(exc, status=400, code="VALIDATION_ERROR", zh=zh)
        except AdminUnavailableError as exc:
            return _format_raw_exception(exc, status=503, code="SCHEDULER_UNAVAILABLE", zh=zh)

        return (
            f"✅ 已提交优先队列申请 · #{target_item.job_id}（{target_item.node_id}）\n"
            f"理由：{reason} · 单号 {view.request_id}\n"
            f"已通知管理员审批；审批通过后将提升排队顺位，不会打断运行中的作业。"
            if zh
            else f"Submitted Priority QOS request for #{target_item.job_id} @ {target_item.node_id} "
            f"(id {view.request_id}). Admins have been notified."
        )

    # ------------------------------------------------------------------
    # Cancel / Release (Explicit immediate + Fuzzy 2-step + Rich disambiguation)
    # ------------------------------------------------------------------

    def _execute_cancel_item(
        self,
        *,
        owner_user_id: str,
        message_id: str,
        item: _ContextItem,
        zh: bool,
    ) -> str:
        is_admin = self._identity.is_admin(owner_user_id)
        if item.kind == "lease" and item.lease_id:
            status, payload = self._leases.execute(
                owner_user_id,
                is_admin,
                "release",
                item.lease_id,
                {"expected_version": item.lease_version},
                key=f"wechat:{message_id}",
                channel="wechat",
            )
            if status >= 400:
                return _format_lease_error(status, payload, zh=zh)
            id_str = f"#{item.job_id}（{item.lease_id}）" if item.job_id else item.lease_id
            return (
                f"✅ 已释放租约 {id_str} @ {item.node_id}（状态：{payload.get('state')}）。"
                if zh
                else f"Released lease {id_str} @ {item.node_id} (state: {payload.get('state')})."
            )

        assert item.job_id is not None
        try:
            res = self._jobs.cancel_job(owner_user_id, item.node_id, item.job_id)
        except JobForbiddenError as exc:
            return _format_raw_exception(exc, status=403, code="FORBIDDEN", zh=zh)
        except JobNotFoundError as exc:
            return _format_raw_exception(exc, status=404, code="NOT_FOUND", zh=zh)
        except JobValidationError as exc:
            return _format_raw_exception(exc, status=400, code="VALIDATION_ERROR", zh=zh)
        except JobUnavailableError as exc:
            return _format_raw_exception(exc, status=503, code="SCHEDULER_UNAVAILABLE", zh=zh)

        return (
            f"✅ 已取消作业 #{res.job_id} @ {res.node_id}（审计：{res.audit_id}）。"
            if zh
            else f"Cancelled job #{res.job_id} @ {res.node_id} (audit: {res.audit_id})."
        )

    def _cmd_release(
        self,
        *,
        owner_user_id: str,
        message_id: str,
        args: List[str],
        zh: bool,
    ) -> str:
        if not args:
            items, batch_jobs, active_leases, tpl_map = self._collect_my_items(owner_user_id)
            if not items:
                return _with_signpost(
                    "当前没有运行中或排队中的任务，无需取消。"
                    if zh
                    else "You have no active jobs or leases to cancel.",
                    "回「总览」看集群状态 · 「我」看信箱" if zh else "Reply 'status' or 'my'",
                )
            ctx = self._get_context(owner_user_id)
            target_item: Optional[_ContextItem] = None
            if len(items) == 1:
                target_item = items[0]
            elif ctx.latest_alert_job is not None:
                a_node, a_job = ctx.latest_alert_job
                target_item = next(
                    (it for it in items if it.node_id == a_node and it.job_id == a_job),
                    None,
                )
            if target_item is not None:
                ctx.pending_confirm = _PendingConfirmation(
                    action="cancel",
                    item=target_item,
                    zh=zh,
                    expires_at=_ensure_utc(self._clock()) + _CONFIRM_TTL,
                )
                id_lbl = f"#{target_item.job_id}" if target_item.job_id else "交互租约"
                kind_lbl = "交互租约" if target_item.kind == "lease" else "作业"
                snippet = (
                    self._lookup_owner_job_snippet(owner_user_id, target_item.node_id, target_item.job_id)
                    if target_item.job_id
                    else None
                )
                header = (
                    f"⚠️ 确认取消{kind_lbl} {id_lbl}（{target_item.node_id}）吗？"
                    if zh
                    else f"Confirm cancelling {id_lbl} on {target_item.node_id}?"
                )
                if snippet:
                    header += f"\n{snippet}"
                return _with_signpost(
                    header,
                    "回「确认」立即执行 · 「算了」保持运行" if zh else "Reply 'confirm' to proceed or 'no' to keep running",
                )

            cards = self._render_tasks_body(
                items=items,
                batch_jobs=batch_jobs,
                active_leases=active_leases,
                tpl_map=tpl_map,
                zh=zh,
            )
            return _with_signpost(
                f"你有 {len(items)} 个任务，请指定要停止的编号：\n\n{cards}"
                if zh
                else f"You have {len(items)} active tasks. Choose which one to stop:\n\n{cards}",
                "回「停1」立即取消 [1]（也可写「停2」或「释放#作业ID」）"
                if zh
                else "Reply 'stop 1' or 'release #<job_id>'",
            )

        is_admin = self._identity.is_admin(owner_user_id)
        if len(args) == 1:
            raw_arg = args[0]
            has_hash = raw_arg.startswith("#")
            target_id = _strip_hash(raw_arg)

            if not has_hash and target_id.isdigit() and int(target_id) <= 20:
                idx = int(target_id)
                ctx = self._get_context(owner_user_id)
                if not ctx.items:
                    self._collect_my_items(owner_user_id)
                    ctx = self._get_context(owner_user_id)
                matched_idx = next((it for it in ctx.items if it.index == idx), None)
                if matched_idx is not None:
                    return self._execute_cancel_item(
                        owner_user_id=owner_user_id,
                        message_id=message_id,
                        item=matched_idx,
                        zh=zh,
                    )

            _, leases_payload = self._leases.execute(
                owner_user_id, False, "list", None, {}, None, channel="wechat"
            )
            for item in leases_payload.get("leases") or []:
                if item.get("lease_id") == target_id or str(item.get("job_id") or "") == target_id:
                    return self._execute_cancel_item(
                        owner_user_id=owner_user_id,
                        message_id=message_id,
                        item=_ContextItem(
                            index=0,
                            kind="lease",
                            node_id=str(item["node_id"]),
                            job_id=str(item["job_id"]) if item.get("job_id") else None,
                            lease_id=str(item["lease_id"]),
                            state=str(item["state"]),
                            lease_version=int(item.get("version") or 1),
                        ),
                        zh=zh,
                    )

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
                    f"✅ 已释放租约 {target_id}（状态：{payload.get('state')}）。"
                    if zh
                    else f"Released lease {target_id} (state: {payload.get('state')})."
                )

            matches: List[Tuple[str, str]] = []
            for node in self._config.nodes:
                try:
                    raw = self._jobs._slurm.get_job(node.node_id, target_id)
                except AdapterError:
                    continue
                if raw is not None:
                    matches.append((node.node_id, raw.job_id))
            if not matches:
                # Zero-dead-end: replay user's current valid rich cards when index/ID wasn't found!
                items, batch_jobs, active_leases, tpl_map = self._collect_my_items(owner_user_id)
                if items:
                    cards = self._render_tasks_body(
                        items=items,
                        batch_jobs=batch_jobs,
                        active_leases=active_leases,
                        tpl_map=tpl_map,
                        zh=zh,
                    )
                    return _with_signpost(
                        f"未找到编号「{raw_arg}」，以上是你当前的有效任务：\n\n{cards}"
                        if zh
                        else f"Task '{raw_arg}' not found. Your current tasks:\n\n{cards}",
                        "回「停1」执行停止（按上方编号选择）" if zh else "Reply 'stop 1' using the index above",
                    )
                return _with_signpost(
                    f"未找到租约或作业：#{target_id}，且你当前没有活跃任务。"
                    if zh
                    else f"Lease or job not found: #{target_id}, and you have no active tasks.",
                    "回「总览」看集群状态" if zh else "Reply 'status'",
                )
            if len(matches) > 1:
                nodes_str = ", ".join(nid for nid, _ in matches)
                return _with_signpost(
                    f"作业 #{target_id} 存在于多个节点（{nodes_str}），请指定节点："
                    if zh
                    else f"Job #{target_id} exists on multiple nodes ({nodes_str}):",
                    f"回「释放 {matches[0][0]} {target_id}」" if zh else f"Reply 'release {matches[0][0]} {target_id}'",
                )
            node_id, job_id = matches[0]
        else:
            node_id = self._resolve_node_shorthand(args[0]) or args[0]
            job_id = _strip_hash(args[1])

        return self._execute_cancel_item(
            owner_user_id=owner_user_id,
            message_id=message_id,
            item=_ContextItem(
                index=0,
                kind="job",
                node_id=node_id,
                job_id=job_id,
                lease_id=None,
                state="running",
            ),
            zh=zh,
        )

    # ------------------------------------------------------------------
    # Extend Walltime (Rich Disambiguation on Missing Duration or Multi-Task)
    # ------------------------------------------------------------------

    def _cmd_extend(
        self,
        *,
        owner_user_id: str,
        message_id: str,
        full_text: str,
        rest: str,
        zh: bool,
    ) -> str:
        items, batch_jobs, active_leases, tpl_map = self._collect_my_items(owner_user_id)
        if not items:
            return _with_signpost(
                "当前没有运行中或排队中的任务可延长。" if zh else "No active jobs or leases to extend.",
                "回「空卡」看空闲 GPU · 「我」查看状态" if zh else "Reply 'status' or 'my'",
            )

        delta_minutes = _parse_duration_minutes(full_text)
        if delta_minutes is None:
            cards = self._render_tasks_body(
                items=items,
                batch_jobs=batch_jobs,
                active_leases=active_leases,
                tpl_map=tpl_map,
                zh=zh,
            )
            if len(items) == 1:
                return _with_signpost(
                    f"要为当前任务延长多久？\n\n{cards}" if zh else f"How long would you like to add?\n\n{cards}",
                    "回「续4h」、「续1d」或「延到明天」即可申请" if zh else "Reply 'extend 4h' or 'extend 1d'",
                )
            return _with_signpost(
                f"请指定要延长的任务编号和时长：\n\n{cards}" if zh else f"Specify task index and duration:\n\n{cards}",
                "回「续1 4h」为 [1] 申请延长 4 小时" if zh else "Reply 'extend 1 4h'",
            )

        target_item: Optional[_ContextItem] = None
        m_hash = re.search(r"#(\d+)", rest)
        if m_hash:
            jid = m_hash.group(1)
            target_item = next((it for it in items if it.job_id == jid), None)
            if target_item is None:
                cards = self._render_tasks_body(
                    items=items,
                    batch_jobs=batch_jobs,
                    active_leases=active_leases,
                    tpl_map=tpl_map,
                    zh=zh,
                )
                dur_str = _format_minutes(delta_minutes)
                return _with_signpost(
                    f"未找到你的活跃作业 #{jid}，以下是当前可延长的任务：\n\n{cards}"
                    if zh
                    else f"Active job #{jid} not found. Your current tasks:\n\n{cards}",
                    f"回「续1 {dur_str}」为 [1] 申请延长 {dur_str}" if zh else f"Reply 'extend 1 {dur_str}'",
                )
        else:
            parts = rest.split()
            if len(parts) >= 2 and parts[0].isdigit():
                first = parts[0]
                idx = int(first)
                target_item = next(
                    (it for it in items if it.index == idx or it.job_id == first), None
                )
            elif _extract_ordinal_index(full_text) is not None:
                idx = _extract_ordinal_index(full_text)
                target_item = next((it for it in items if it.index == idx), None)

        if target_item is None:
            ctx = self._get_context(owner_user_id)
            if len(items) == 1:
                target_item = items[0]
            elif ctx.latest_alert_job is not None:
                a_node, a_job = ctx.latest_alert_job
                target_item = next(
                    (it for it in items if it.node_id == a_node and it.job_id == a_job),
                    None,
                )

        if target_item is None:
            # Rich disambiguation (Fig 5 -> Fig 6): replay full task cards with extend-specific footer!
            cards = self._render_tasks_body(
                items=items,
                batch_jobs=batch_jobs,
                active_leases=active_leases,
                tpl_map=tpl_map,
                zh=zh,
            )
            dur_str = _format_minutes(delta_minutes)
            return _with_signpost(
                f"你有 {len(items)} 个任务，请指定要延长 {dur_str} 的编号：\n\n{cards}"
                if zh
                else f"You have {len(items)} tasks. Choose which one to extend by {dur_str}:\n\n{cards}",
                f"回「续1 {dur_str}」为 [1] 申请延长 {dur_str}（也可写「续2 {dur_str}」）"
                if zh
                else f"Reply 'extend 1 {dur_str}' (or 'extend 2 {dur_str}')",
            )

        current_limit = target_item.walltime_limit_minutes or 0
        new_total = current_limit + delta_minutes

        if target_item.kind == "lease" and target_item.lease_id:
            status, payload = self._leases.execute(
                owner_user_id,
                self._identity.is_admin(owner_user_id),
                "extensions",
                target_item.lease_id,
                {
                    "expected_version": target_item.lease_version,
                    "total_minutes": new_total,
                    "reason": "Requested via WeChat",
                },
                key=f"wechat:{message_id}",
                channel="wechat",
            )
            if status >= 400:
                return _format_lease_error(status, payload, zh=zh)
            id_lbl = f"#{target_item.job_id}" if target_item.job_id else "交互租约"
            if payload.get("review_id"):
                return (
                    f"⏳ 已提交交互租约加时申请：{id_lbl} @ {target_item.node_id}"
                    f"（{_format_minutes(current_limit)} → {_format_minutes(new_total)}），等待管理员审批。"
                    if zh
                    else f"Submitted lease extension request for {id_lbl} @ {target_item.node_id} "
                    f"({_format_minutes(current_limit)} -> {_format_minutes(new_total)}), awaiting admin approval."
                )
            return (
                f"✅ 交互租约 {id_lbl} @ {target_item.node_id} 已延长至 {_format_minutes(new_total)}。"
                if zh
                else f"Extended lease {id_lbl} @ {target_item.node_id} to {_format_minutes(new_total)}."
            )

        assert target_item.job_id is not None
        try:
            view = self._admin.submit_priority_request(
                owner_user_id,
                PriorityRequestCreate(
                    node_id=target_item.node_id,
                    job_id=target_item.job_id,
                    additional_minutes=delta_minutes,
                    expected_walltime_minutes=current_limit,
                ),
            )
        except AdminForbiddenError as exc:
            return _format_raw_exception(exc, status=403, code="FORBIDDEN", zh=zh)
        except AdminNotFoundError as exc:
            return _format_raw_exception(exc, status=404, code="NOT_FOUND", zh=zh)
        except AdminConflictError as exc:
            return _format_raw_exception(exc, status=409, code="CONFLICT", zh=zh)
        except AdminValidationError as exc:
            return _format_raw_exception(exc, status=400, code="VALIDATION_ERROR", zh=zh)
        except AdminUnavailableError as exc:
            return _format_raw_exception(exc, status=503, code="SCHEDULER_UNAVAILABLE", zh=zh)

        return (
            f"✅ 已提交延长时长申请：#{target_item.job_id} @ {target_item.node_id}"
            f"（+{_format_minutes(delta_minutes)}，{_format_minutes(current_limit)} → {_format_minutes(new_total)}，单号 {view.request_id}），已通知管理员审批。"
            if zh
            else f"Submitted walltime extension request for #{target_item.job_id} @ {target_item.node_id} "
            f"(+{_format_minutes(delta_minutes)}, {_format_minutes(current_limit)} -> {_format_minutes(new_total)}, id {view.request_id})."
        )

    # ------------------------------------------------------------------
    # Snooze Idle Nudge (`没事` / `没事1` / `snooze`)
    # ------------------------------------------------------------------

    def _cmd_snooze_idle(
        self, owner_user_id: str, *, index: Optional[int] = None, zh: bool
    ) -> str:
        if self._notifications is None:
            return _with_signpost(
                "通知服务暂不可用。" if zh else "Notification service unavailable.",
                "回「我」查看当前状态" if zh else "Reply 'my'",
            )
        ctx = self._get_context(owner_user_id)
        target_msg_id: Optional[str] = None
        if index is not None:
            if not ctx.inbox_idles:
                self._collect_inbox_items(owner_user_id)
                ctx = self._get_context(owner_user_id)
            if 1 <= index <= len(ctx.inbox_idles):
                target_msg_id = ctx.inbox_idles[index - 1]
        if target_msg_id is None:
            target_msg_id = ctx.latest_idle_message_id
        if target_msg_id is None:
            for rec in self._store.list_notifications(owner_user_id, limit=20):
                if rec.category == "idle_nudge" and rec.status in {"unread", "read"}:
                    target_msg_id = rec.message_id
                    break
        if target_msg_id is None:
            return _with_signpost(
                "当前没有待处理的空跑提醒。" if zh else "No active idle GPU nudge to snooze.",
                "回「我的信箱」看全部消息 · 「我」看任务" if zh else "Reply 'inbox' or 'my'",
            )
        try:
            res = self._notifications.snooze_message(owner_user_id, target_msg_id)
        except (NotificationNotFoundError, NotificationForbiddenError, NotificationConflictError) as exc:
            return _format_raw_exception(exc, status=400, code="SNOOZE_FAILED", zh=zh)
        if ctx.latest_idle_message_id == target_msg_id:
            ctx.latest_idle_message_id = None
        mins = self._config.policy.idle_snooze_minutes
        return (
            f"✅ 已静音 {_format_minutes(mins)}（提醒 {res.message_id}，期间不再打扰）。"
            if zh
            else f"Snoozed idle nudge for {_format_minutes(mins)} ({res.message_id})."
        )

    # ------------------------------------------------------------------
    # Pre-warm Interactive Lease (`约 1卡 2h` / `book 1g 2h`)
    # ------------------------------------------------------------------

    def _pick_best_node(self, gpu_count: int) -> Optional[str]:
        fleet = self._fleet.get_fleet_status()
        online = [
            n
            for n in fleet.nodes
            if n.health == "online" and (gpu_count == 0 or n.gpu_count >= gpu_count)
        ]
        if not online:
            return None
        if gpu_count == 0:
            online.sort(key=lambda n: len(n.queue))
            return online[0].node_id
        enough = [n for n in online if n.free_gpu_count >= gpu_count]
        if enough:
            enough.sort(key=lambda n: (-n.free_gpu_count, len(n.queue)))
            return enough[0].node_id
        online.sort(key=lambda n: (len(n.queue), -n.gpu_count))
        return online[0].node_id

    def _cmd_book_lease(
        self,
        *,
        owner_user_id: str,
        message_id: str,
        rest: str,
        zh: bool,
    ) -> str:
        gpu_count = _parse_gpu_count(rest)
        if gpu_count is None:
            gpu_count = 1
        duration_minutes = _parse_duration_minutes(rest) or 120

        node_id: Optional[str] = None
        for tok in rest.split():
            cand = self._resolve_node_shorthand(tok)
            if cand is not None:
                node_id = cand
                break
        if node_id is None:
            node_id = self._pick_best_node(gpu_count)
        if node_id is None:
            return _with_signpost(
                f"当前没有在线节点支持 {gpu_count} 张 GPU 的交互租约。"
                if zh
                else f"No online workstation can accommodate a {gpu_count}-GPU interactive lease.",
                "回「总览」查看各节点状态" if zh else "Reply 'status'",
            )

        body: Dict[str, Any] = {
            "node_id": node_id,
            "gpu_count": gpu_count,
            "duration_minutes": duration_minutes,
        }
        if gpu_count > 1 or duration_minutes > 120:
            body["reason"] = "Requested via WeChat"

        status, payload = self._leases.execute(
            owner_user_id,
            self._identity.is_admin(owner_user_id),
            "create",
            None,
            body,
            key=f"wechat:{message_id}",
            channel="wechat",
        )
        if status >= 400:
            return _format_lease_error(status, payload, zh=zh)

        l_state = str(payload.get("state") or "")
        job_tag = f"#{payload['job_id']}" if payload.get("job_id") else "待审批"
        if l_state == "running":
            return _with_signpost(
                f"✅ 交互租约已就绪：{job_tag} @ {node_id}（{gpu_count} GPU · {_format_minutes(duration_minutes)}）。\n"
                f"到工位打开终端或 VS Code 将自动接入。"
                if zh
                else f"Interactive lease running: {job_tag} @ {node_id} ({gpu_count} GPU, {_format_minutes(duration_minutes)}).",
                f"回「释放 {job_tag}」提前释放 · 「我」查看状态" if zh else f"Reply 'release {job_tag}' or 'my'",
            )
        if l_state == "awaiting_approval":
            return _with_signpost(
                f"⏳ 交互租约申请已提交：{node_id}（{gpu_count} GPU · {_format_minutes(duration_minutes)}），等待管理员审批。"
                if zh
                else f"Interactive lease on {node_id} ({gpu_count} GPU, {_format_minutes(duration_minutes)}) submitted for admin approval.",
                "回「我」查看审批进度" if zh else "Reply 'my' to track status",
            )
        return _with_signpost(
            f"⏳ 交互租约已入队：{job_tag} @ {node_id}（{gpu_count} GPU · {_format_minutes(duration_minutes)}），排到后会私聊通知你。"
            if zh
            else f"Interactive lease queued: {job_tag} @ {node_id} ({gpu_count} GPU, {_format_minutes(duration_minutes)}).",
            "回「我」查看排队进度" if zh else "Reply 'my' to check status",
        )

    # ------------------------------------------------------------------
    # Free-GPU Watch (`盯 node-3` / `盯3` / `有空卡叫我` / `取消盯`)
    # ------------------------------------------------------------------

    def _cmd_watch(self, owner_user_id: str, rest: str, *, zh: bool) -> str:
        watch_key = "*"
        if rest:
            resolved = self._resolve_node_shorthand(rest.split()[0])
            if resolved is None:
                return self._unknown_node_reply(rest, zh=zh)
            watch_key = resolved

        fleet = self._fleet.get_fleet_status()
        target_nodes = (
            fleet.nodes
            if watch_key == "*"
            else [n for n in fleet.nodes if n.node_id == watch_key]
        )
        for node in target_nodes:
            if node.health == "online" and node.free_gpu_count > 0:
                return _with_signpost(
                    f"🟢 {node.node_id}（{node.gpu_model}）现在就有 {node.free_gpu_count}/{node.gpu_count} 张空闲 GPU！"
                    if zh
                    else f"{node.node_id} ({node.gpu_model}) already has {node.free_gpu_count}/{node.gpu_count} free GPUs!",
                    f"回「约 {node.node_id} 1卡 2h」立即预热交互卡" if zh else f"Reply 'book {node.node_id} 1g 2h'",
                )

        ctx = self._get_context(owner_user_id)
        ctx.watches[watch_key] = _ensure_utc(self._clock())
        scope_lbl = "全集群任意节点" if watch_key == "*" else watch_key
        scope_en = "any workstation" if watch_key == "*" else watch_key
        return _with_signpost(
            f"👀 已开启空卡提醒（{scope_lbl}）：有空卡会第一时间私聊通知你。"
            if zh
            else f"Watching {scope_en} for a free GPU during the active window.",
            "回「取消盯」关闭提醒 · 「总览」看集群" if zh else "Reply 'unwatch' or 'status'",
        )

    def _cmd_unwatch(self, owner_user_id: str, *, zh: bool) -> str:
        ctx = self._get_context(owner_user_id)
        count = len(ctx.watches)
        ctx.watches.clear()
        if count == 0:
            return _with_signpost(
                "当前没有开启中的空卡提醒。" if zh else "No active GPU watches.",
                "回「盯」开启提醒 · 「总览」看集群" if zh else "Reply 'watch' or 'status'",
            )
        return _with_signpost(
            f"✅ 已关闭 {count} 个空卡提醒。" if zh else f"Cleared {count} GPU watch(es).",
            "回「总览」看集群状态" if zh else "Reply 'status'",
        )

    # ------------------------------------------------------------------
    # Contextual Swaps & Admin Approvals
    # ------------------------------------------------------------------

    def _cmd_swap_contextual(
        self, owner_user_id: str, explicit_id: Optional[str], decision: str, *, zh: bool
    ) -> str:
        swap_id = explicit_id
        ctx = self._get_context(owner_user_id)
        if swap_id and swap_id.isdigit() and int(swap_id) <= 20:
            idx = int(swap_id)
            if not ctx.inbox_swaps:
                self._collect_inbox_items(owner_user_id)
                ctx = self._get_context(owner_user_id)
            if 1 <= idx <= len(ctx.inbox_swaps):
                swap_id = ctx.inbox_swaps[idx - 1]

        if not swap_id:
            if ctx.latest_swap_id:
                swap_id = ctx.latest_swap_id
            else:
                inbox = self._collect_inbox_items(owner_user_id)
                pending = inbox["swaps"]
                if len(pending) == 1:
                    swap_id = pending[0].swap_id
                elif len(pending) > 1:
                    return self._cmd_my_inbox(owner_user_id, zh=zh)
        if not swap_id:
            return _with_signpost(
                "当前没有待你响应的换位请求。" if zh else "No pending swap request requires your response.",
                "回「我的信箱」看全部消息 · 「我」看当前状态" if zh else "Reply 'inbox' or 'my'",
            )
        return self._cmd_swap_respond(owner_user_id, swap_id, decision, zh=zh)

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

        ctx = self._get_context(owner_user_id)
        if ctx.latest_swap_id == swap_id:
            ctx.latest_swap_id = None
        if zh:
            return f"✅ 已提交换位响应 {view.swap_id}（结果：{view.status}）。"
        return f"Swap {view.swap_id} updated (status: {view.status})."

    def _list_pending_admin_items(self, actor_user_id: str) -> List[Tuple[str, str]]:
        """Return [(target_id, summary_line), ...] for open admin requests and lease reviews."""
        out: List[Tuple[str, str]] = []
        for req in self._store.list_admin_requests():
            if req.status == "pending":
                kind_lbl = "优先队列" if req.kind == "priority" else "延长时长"
                detail = (
                    f"{req.requester_user_id} · {req.node_id} #{req.job_id} · {kind_lbl}"
                    + (f" +{_format_minutes(req.requested_walltime_minutes - req.original_walltime_minutes)}"
                       if req.original_walltime_minutes and req.requested_walltime_minutes
                       and req.requested_walltime_minutes > req.original_walltime_minutes else "")
                    + (
                        f" → {_format_minutes(req.requested_walltime_minutes)}"
                        if req.requested_walltime_minutes
                        else ""
                    )
                )
                out.append((req.request_id, detail))
        _, all_leases = self._leases.execute(
            actor_user_id, True, "list", None, {}, None, channel="wechat"
        )
        for ls in all_leases.get("leases") or []:
            if ls.get("review_id"):
                jid_part = f" #{ls['job_id']}" if ls.get("job_id") else ""
                detail = (
                    f"{ls.get('owner_id')} · {ls.get('node_id')}{jid_part} · 交互租约 "
                    f"({ls.get('gpu_count')} GPU / {_format_minutes(ls.get('duration_minutes'))})"
                )
                out.append((str(ls["lease_id"]), detail))
        ctx = self._get_context(actor_user_id)
        ctx.pending_admin_ids = [tid for tid, _ in out]
        return out

    def _cmd_admin_contextual(
        self,
        *,
        actor_user_id: str,
        message_id: str,
        rest: str,
        approve: bool,
        zh: bool,
    ) -> str:
        if not self._identity.is_admin(actor_user_id):
            return _with_signpost(
                "操作失败：HTTP 403 ADMIN_REQUIRED\n需要管理员权限。"
                if zh
                else "Action failed: HTTP 403 ADMIN_REQUIRED\nAdministrator privileges required.",
                _error_signpost(403, "ADMIN_REQUIRED", zh=zh),
            )
        tokens = rest.split() if rest else []
        target_id: Optional[str] = None
        note: Optional[str] = None
        if tokens:
            first = _strip_hash(tokens[0])
            note = " ".join(tokens[1:]).strip() or None
            if first.isdigit() and int(first) <= 20:
                ctx = self._get_context(actor_user_id)
                if not ctx.pending_admin_ids:
                    self._list_pending_admin_items(actor_user_id)
                    ctx = self._get_context(actor_user_id)
                idx = int(first) - 1
                if 0 <= idx < len(ctx.pending_admin_ids):
                    target_id = ctx.pending_admin_ids[idx]
                else:
                    return self._cmd_my_inbox(actor_user_id, zh=zh)
            else:
                target_id = first
        else:
            items = self._list_pending_admin_items(actor_user_id)
            if not items:
                return _with_signpost(
                    "当前没有待审批事项。" if zh else "No pending approval requests.",
                    "回「我」查看你的任务与状态" if zh else "Reply 'my'",
                )
            if len(items) == 1:
                target_id = items[0][0]
            else:
                return self._cmd_my_inbox(actor_user_id, zh=zh)

        assert target_id is not None
        return self._cmd_admin_decide(
            actor_user_id=actor_user_id,
            message_id=message_id,
            target_id=target_id,
            approve=approve,
            note=note,
            zh=zh,
        )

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
            return _with_signpost(
                "操作失败：HTTP 403 ADMIN_REQUIRED\n需要管理员权限。"
                if zh
                else "Action failed: HTTP 403 ADMIN_REQUIRED\nAdministrator privileges required.",
                _error_signpost(403, "ADMIN_REQUIRED", zh=zh),
            )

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
                return f"✅ 已{'批准' if approve else '驳回'}申请 {view.request_id}（状态：{view.status}）。"
            return f"{'Approved' if approve else 'Declined'} request {view.request_id} (status: {view.status})."

        lease_row = self._leases._load(target_id)
        if lease_row is None:
            _, all_leases = self._leases.execute(
                actor_user_id, True, "list", None, {}, None, channel="wechat"
            )
            for item in all_leases.get("leases") or []:
                if item.get("review_id") == target_id:
                    lease_row = self._leases._load(item["lease_id"])
                    break

        if lease_row is None:
            return _with_signpost(
                f"未找到待审批申请或租约：{target_id}"
                if zh
                else f"Pending request or lease not found: {target_id}",
                "回「我的信箱」查看当前全部待审批事项" if zh else "Reply 'inbox' to list pending approvals",
            )
        review_id = lease_row.get("review_id")
        if not review_id:
            return _with_signpost(
                f"操作失败：HTTP 409 NO_OPEN_REVIEW\n租约 {lease_row['lease_id']} 当前无待审批项。"
                if zh
                else f"Action failed: HTTP 409 NO_OPEN_REVIEW\nLease {lease_row['lease_id']} has no open review.",
                _error_signpost(409, "NO_OPEN_REVIEW", zh=zh),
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

        id_lbl = f"#{payload['job_id']}" if payload.get("job_id") else "交互租约"
        if zh:
            return f"✅ 已{'批准' if approve else '驳回'}租约 {id_lbl}（状态：{payload.get('state')}）。"
        return f"{'Approved' if approve else 'Denied'} lease {id_lbl} (state: {payload.get('state')})."
