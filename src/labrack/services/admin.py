"""Priority/walltime approvals, drain, emergency controls, and audit log (#09)."""

from __future__ import annotations

import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from functools import wraps
from threading import Lock
from typing import Callable, Dict, List, Optional

from labrack.adapters.ports import (
    AdapterError,
    NodeUnreachableError,
    SlurmAdapter,
    SlurmCommandError,
)
from labrack.config import HelperConfig, NodeConfig
from labrack.duration import format_minutes
from labrack.identity import DirectoryUserEntry, IdentityResolver
from labrack.models import (
    PublicJobView,
    RawMaintenanceWindow,
    RawSlurmJob,
    RawSlurmNode,
)
from labrack.node_agent import MAINT_RESERVATION_NAME_RE, validate_username
from labrack.schemas.admin import (
    AdminDecisionRequest,
    AdminDrainPreview,
    AdminInboxResponse,
    AdminMaintenanceCreateRequest,
    AdminMaintenanceDeleteResponse,
    AdminMaintenanceResponse,
    AdminMaintenanceWindowView,
    AdminRequestView,
    AdminUserDisableResponse,
    AdminUserListResponse,
    AdminUserProvisionRequest,
    AdminUserProvisionResponse,
    AdminUserView,
    AuditLogEntryView,
    AuditLogResponse,
    EmergencyTerminateResponse,
    NodeControlResponse,
    PriorityRequestCreate,
)
from labrack.services.notifications import NotificationService
from labrack.store import AdminRequestRecord, OperationalStore
from labrack.translator import normalize_slurm_state, translate_job_state

ClockFn = Callable[[], datetime]
logger = logging.getLogger(__name__)

_ALLOCATED_STATES = {"running", "starting", "suspended", "completing"}
_TERMINAL_STATES = {"completed", "cancelled", "timeout", "failed"}
_CANONICAL_USER_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


_MAX_SLURM_MINUTES = 2**32 - 2


class AdminValidationError(ValueError):
    """Raised when a request or control command fails validation (HTTP 400)."""


class AdminUnprocessableError(AdminValidationError):
    """Raised when request semantics violate field constraints (HTTP 422)."""


class AdminForbiddenError(PermissionError):
    """Raised when a caller lacks ownership or admin allowlist privileges (HTTP 403)."""


class AdminNotFoundError(LookupError):
    """Raised when a workstation, job, or request is missing (HTTP 404)."""


class AdminConflictError(RuntimeError):
    """Raised on already-resolved or conflicting admin requests (HTTP 409)."""


class AdminUnavailableError(RuntimeError):
    """Raised when the target workstation's Slurm adapter is unreachable (HTTP 503)."""


def _serialize_decision(method):
    """Keep the pending check and Slurm write together in the single Hub worker."""

    @wraps(method)
    def decide(self, *args, **kwargs):
        with self._decision_lock:
            return method(self, *args, **kwargs)

    return decide


def _walltime_summary(record: AdminRequestRecord) -> str:
    total = record.requested_walltime_minutes
    original = record.original_walltime_minutes
    if total is None:
        return ""
    if original is None or total <= original:
        return f"TimeLimit → {total}m"
    return f"+{format_minutes(total - original)}, {format_minutes(original)} → {format_minutes(total)}"


class AdminService:
    """Manages priority/walltime exceptions, drain, emergency controls, and audits."""

    def __init__(
        self,
        *,
        config: HelperConfig,
        slurm: SlurmAdapter,
        store: OperationalStore,
        notifications: NotificationService,
        identity: Optional[IdentityResolver] = None,
        clock: ClockFn = _utc_now,
    ) -> None:
        self._config = config
        self._decision_lock = Lock()
        self._slurm = slurm
        self._store = store
        self._notifications = notifications
        self._identity = identity or IdentityResolver(config.users)
        self._clock = clock

    # ------------------------------------------------------------------
    # Researcher Request Submission
    # ------------------------------------------------------------------

    def submit_priority_request(
        self, actor_user_id: str, req: PriorityRequestCreate
    ) -> AdminRequestView:
        node = self._require_node(req.node_id)
        reason = req.reason.strip()
        if req.requested_qos == "priority" and not reason:
            raise AdminValidationError("A non-empty reason is required.")

        raw_job = self._fetch_job_or_404(node.node_id, req.job_id)
        owner = self._identity.resolve(node.node_id, raw_job.local_username)
        if owner.user_id != actor_user_id:
            raise AdminForbiddenError(
                "You can only request priority or walltime extensions for your own jobs."
            )

        if raw_job.lease_id:
            raise AdminValidationError("Use the lease review or adjustment workflow")
        normalized_state = normalize_slurm_state(raw_job.raw_state)
        if normalized_state in _TERMINAL_STATES:
            raise AdminValidationError(
                f"Job {req.job_id} is already in terminal state ({raw_job.raw_state})."
            )
        if req.requested_qos == "priority" and normalized_state != "pending":
            raise AdminValidationError(
                "Priority QOS requests apply only to queued (PENDING) jobs."
            )
        if req.requested_qos != "priority" and normalized_state not in {
            "pending",
            "running",
        }:
            raise AdminValidationError(
                f"Extended walltime requests require a pending or running job (got {raw_job.raw_state})."
            )

        kind = "priority" if req.requested_qos == "priority" else "walltime"
        minutes = req.requested_walltime_minutes
        if (minutes is not None or req.additional_minutes is not None) and not raw_job.walltime_limit_is_finite:
            raise AdminValidationError("Cannot change an unlimited or unknown job time limit.")
        if req.additional_minutes is not None:
            if req.expected_walltime_minutes != raw_job.walltime_limit_minutes:
                raise AdminConflictError("The time limit changed. Refresh and review the new deadline.")
            minutes = raw_job.walltime_limit_minutes + req.additional_minutes
        self._validate_walltime(kind, minutes, raw_job)
        if (
            kind == "walltime" and normalized_state == "running"
            and minutes is not None and minutes <= raw_job.walltime_limit_minutes
        ):
            raise AdminValidationError(
                f"Request more than the current limit of {raw_job.walltime_limit_minutes}m."
            )

        now = self._clock()
        request_id = f"req_{secrets.token_hex(8)}"
        record = AdminRequestRecord(
            request_id=request_id,
            kind=kind,
            requester_user_id=actor_user_id,
            node_id=node.node_id,
            job_id=raw_job.job_id,
            requested_qos="priority" if kind == "priority" else None,
            requested_walltime_minutes=minutes,
            original_walltime_minutes=raw_job.walltime_limit_minutes if minutes is not None else None,
            collaborators=[],
            gpu_count=raw_job.gpu_count,
            whole_node=False,
            start_time=None,
            end_time=None,
            duration_hours=None,
            reason=reason,
            status="pending",
            reviewed_by=None,
            review_note=None,
            created_reservation_name=None,
            created_at=now,
            reviewed_at=None,
        )
        saved = self._store.create_admin_request(record)
        if saved.request_id != request_id:
            return self._to_request_view(saved)

        requester_ref = self._identity.resolve_user_ref(actor_user_id)
        requester_name = requester_ref.display_name if requester_ref else actor_user_id
        target = "Priority QOS" if kind == "priority" else "Walltime"
        if minutes is not None:
            target += f" ({_walltime_summary(record)})"
        for admin in self._identity.list_admins():
            self._notifications.send_private_notification(
                recipient_user_id=admin.user_id,
                category="admin_request",
                title=(
                    f"{target} request from "
                    f"{requester_name} ({node.node_id} #{raw_job.job_id})"
                ),
                body=(
                    f"{requester_name} requested {target} "
                    f"for job #{raw_job.job_id} on {node.display_name}."
                    + (f" Reason: {reason}" if reason else "")
                ),
                deep_link="/admin",
                action_payload={
                    "request_id": request_id,
                    "kind": kind,
                    "node_id": node.node_id,
                    "job_id": raw_job.job_id,
                },
            )

        return self._to_request_view(record)

    # ------------------------------------------------------------------
    # Admin Inbox & Drain Preview
    # ------------------------------------------------------------------

    def get_admin_inbox(self, actor_user_id: str, *, include_previews: bool = True) -> AdminInboxResponse:
        self._require_admin(actor_user_id)
        now = self._clock()
        records = self._store.list_admin_requests()
        requests = [self._to_request_view(r) for r in records]
        pending_count = sum(1 for r in records if r.status == "pending")
        maint_reasons = self._load_maintenance_reasons() if include_previews else {}
        previews = (
            [
                self._build_drain_preview(node, now, maint_reasons=maint_reasons)
                for node in self._config.nodes
            ]
            if include_previews
            else []
        )
        return AdminInboxResponse(
            generated_at=now,
            requests=requests,
            pending_count=pending_count,
            drain_previews=previews,
        )

    def _load_maintenance_reasons(self) -> Dict[str, str]:
        """Map LabRack maintenance reservation_name -> latest audited reason."""
        reasons: Dict[str, str] = {}
        for row in self._store.list_audit_log(limit=500):
            if row.action != "node_maintenance_create":
                continue
            if row.target_id and row.reason and row.target_id not in reasons:
                reasons[row.target_id] = row.reason
        return reasons

    def _build_drain_preview(
        self,
        node: NodeConfig,
        now: datetime,
        *,
        maint_reasons: Optional[Dict[str, str]] = None,
    ) -> AdminDrainPreview:
        slurm_node: Optional[RawSlurmNode] = None
        raw_jobs: List[RawSlurmJob] = []
        try:
            slurm_node = self._slurm.get_node(node.node_id)
            raw_jobs = self._slurm.list_jobs(node.node_id)
        except AdapterError:
            slurm_node = None

        raw_windows: List[RawMaintenanceWindow] = []
        if slurm_node is not None:
            try:
                raw_windows = self._slurm.list_maintenance_windows(node.node_id)
            except AdapterError as exc:
                logger.warning(
                    "Maintenance window query failed for %s (fail-soft): %s",
                    node.node_id,
                    exc,
                )
                raw_windows = []

        reason_map = maint_reasons if maint_reasons is not None else {}
        maintenance_windows = [
            AdminMaintenanceWindowView(
                reservation_name=win.reservation_name,
                node_id=node.node_id,
                start_time=_ensure_utc(win.start_time),
                end_time=_ensure_utc(win.end_time),
                duration_minutes=win.duration_minutes,
                state=win.state,
                reason=win.reason or reason_map.get(win.reservation_name),
                flags=list(win.flags),
                is_labrack_managed=win.reservation_name.startswith("labrack_maint_"),
            )
            for win in raw_windows
        ]

        running_raw = [
            j
            for j in raw_jobs
            if normalize_slurm_state(j.raw_state) in _ALLOCATED_STATES
        ]
        running_views = [self._to_public_job(j, now) for j in running_raw]

        drain_ends: List[datetime] = []
        for job in running_raw:
            if job.started_at is not None:
                job_end = _ensure_utc(job.started_at) + timedelta(
                    minutes=job.walltime_limit_minutes
                )
            else:
                remaining = max(0, job.walltime_limit_minutes - job.elapsed_minutes)
                job_end = now + timedelta(minutes=remaining)
            drain_ends.append(max(now, job_end))

        estimated_finish = max(drain_ends) if drain_ends else None
        estimated_minutes = (
            max(0, int((estimated_finish - now).total_seconds() // 60))
            if estimated_finish is not None
            else 0
        )

        return AdminDrainPreview(
            node_id=node.node_id,
            display_name=node.display_name,
            slurm_state=slurm_node.slurm_state if slurm_node else "unreachable",
            drain_reason=slurm_node.reason if slurm_node else None,
            gpu_count=node.gpu_count,
            running_jobs=running_views,
            estimated_drain_finish_at=estimated_finish,
            estimated_drain_minutes=estimated_minutes,
            maintenance_windows=maintenance_windows,
        )

    # ------------------------------------------------------------------
    # Approve / Decline Requests
    # ------------------------------------------------------------------

    @_serialize_decision
    def approve_request(
        self,
        admin_user_id: str,
        request_id: str,
        decision: Optional[AdminDecisionRequest] = None,
    ) -> AdminRequestView:
        self._require_admin(admin_user_id)
        record = self._store.get_admin_request(request_id)
        if record is None:
            raise AdminNotFoundError(f"Admin request '{request_id}' not found.")
        if record.status != "pending":
            raise AdminConflictError(
                f"Request '{request_id}' is already {record.status}."
            )

        now = self._clock()
        note = decision.note.strip() if decision and decision.note else None

        if record.kind in {"priority", "walltime"}:
            return self._approve_priority_or_walltime(
                admin_user_id=admin_user_id,
                record=record,
                note=note,
                now=now,
            )

        raise AdminValidationError(
            "Exclusive Reservations have been retired; use Interactive Leases instead."
        )

    def _validate_walltime(self, kind: str, minutes: Optional[int], job: RawSlurmJob) -> None:
        if minutes is None:
            if kind == "walltime":
                raise AdminValidationError("Specify the target walltime in minutes.")
            return
        policy = self._config.policy
        maximum = (
            policy.priority_qos_max_walltime_minutes
            if kind == "priority" or job.qos == "priority"
            else policy.long_qos_max_walltime_minutes
        )
        if kind == "walltime" and job.gpu_count == 0:
            cpu_cap = self._require_node(job.node_id).cpu_partition_max_walltime_minutes
            maximum = min(maximum, cpu_cap) if maximum is not None else cpu_cap
        if minutes > _MAX_SLURM_MINUTES:
            raise AdminValidationError("Time limit exceeds the Slurm minute range.")
        if minutes < 1 or (maximum is not None and minutes > maximum):
            if maximum is not None:
                raise AdminValidationError(f"Requested walltime must be between 1 and {maximum}m.")
            raise AdminValidationError("Requested walltime must be at least 1m.")

    def _approve_priority_or_walltime(
        self,
        *,
        admin_user_id: str,
        record: AdminRequestRecord,
        note: Optional[str],
        now: datetime,
    ) -> AdminRequestView:
        if not record.job_id:
            raise AdminValidationError("Priority/walltime request is missing job_id.")
        raw_job = self._fetch_job_or_404(record.node_id, record.job_id)
        if raw_job.lease_id:
            raise AdminValidationError("Use the lease review or adjustment workflow")
        normalized_state = normalize_slurm_state(raw_job.raw_state)
        if normalized_state in _TERMINAL_STATES:
            raise AdminConflictError(
                f"Job #{record.job_id} is already in terminal state ({raw_job.raw_state})."
            )

        if normalized_state not in {"pending", "running"} or (
            record.kind == "priority" and normalized_state != "pending"
        ):
            raise AdminConflictError(
                f"Cannot approve {record.kind} for a job in state {raw_job.raw_state}."
            )
        minutes = record.requested_walltime_minutes
        owner = self._identity.resolve(record.node_id, raw_job.local_username)
        if owner.user_id != record.requester_user_id:
            raise AdminConflictError("The job owner changed. Decline this outdated request.")
        if minutes is not None and not raw_job.walltime_limit_is_finite:
            raise AdminConflictError("The job time limit is now unlimited or unknown.")
        if (
            minutes is not None and record.original_walltime_minutes is None
            and minutes < raw_job.walltime_limit_minutes
        ):
            raise AdminConflictError(
                "This legacy request would shorten the job without a recorded original limit. "
                "Decline it and ask the owner to confirm a new request."
            )
        if (
            record.original_walltime_minutes is not None
            and record.original_walltime_minutes != raw_job.walltime_limit_minutes
        ):
            raise AdminConflictError(
                f"The limit changed to {raw_job.walltime_limit_minutes}m. "
                "Decline this request and ask the owner to confirm a new extension."
            )
        self._validate_walltime(record.kind, minutes, raw_job)
        if (
            record.kind == "walltime" and normalized_state == "running"
            and minutes is not None and minutes <= raw_job.walltime_limit_minutes
        ):
            raise AdminConflictError(
                f"The current limit is already {raw_job.walltime_limit_minutes}m. "
                "Decline this outdated extension."
            )
        target_qos: Optional[str] = None
        if record.kind == "priority":
            target_qos = "priority"
        elif (
            normalized_state == "pending"
            and minutes is not None
            and minutes > self._config.policy.normal_qos_max_walltime_minutes
            and raw_job.qos not in {"long", "priority"}
        ):
            target_qos = "long"

        try:
            if target_qos is not None:
                self._slurm.update_job_qos(record.node_id, record.job_id, target_qos)
            if record.requested_walltime_minutes is not None:
                self._slurm.update_job_walltime(
                    record.node_id, record.job_id, record.requested_walltime_minutes
                )
        except NodeUnreachableError as exc:
            raise AdminUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise AdminValidationError(str(exc)) from exc

        updated = self._store.update_admin_request(
            record.request_id,
            status="approved",
            reviewed_by=admin_user_id,
            review_note=note,
            reviewed_at=now,
        )
        assert updated is not None

        self._store.append_audit_log(
            audit_id=f"aud_{secrets.token_hex(8)}",
            actor_user_id=admin_user_id,
            action=f"{record.kind}_request_approved",
            node_id=record.node_id,
            target_id=record.job_id,
            reason=note or record.reason,
            details={
                "request_id": record.request_id,
                "requester_user_id": record.requester_user_id,
                "applied_qos": target_qos or raw_job.qos,
                "requested_walltime_minutes": record.requested_walltime_minutes,
                "original_walltime_minutes": record.original_walltime_minutes,
            },
            created_at=now,
        )

        self._notifications.send_private_notification(
            recipient_user_id=record.requester_user_id,
            category="admin_decision",
            title=f"Approved: {record.kind} request for #{record.job_id} ({record.node_id})",
            body=(
                f"Your {record.kind} request for job #{record.job_id} on {record.node_id} "
                f"was approved (QOS: {target_qos or raw_job.qos}"
                + (
                    f", walltime: {_walltime_summary(record)}"
                    if record.requested_walltime_minutes is not None
                    else ""
                )
                + ")."
                + (f" Note: {note}" if note else "")
            ),
            deep_link=f"/jobs/{record.node_id}/{record.job_id}",
            action_payload={
                "request_id": record.request_id,
                "decision": "approved",
                "node_id": record.node_id,
                "job_id": record.job_id,
            },
        )
        logger.info(
            "Admin approved %s request: request_id=%s job_id=%s node_id=%s admin_user_id=%s user_id=%s qos=%s",
            record.kind,
            record.request_id,
            record.job_id,
            record.node_id,
            admin_user_id,
            record.requester_user_id,
            target_qos or raw_job.qos,
        )
        return self._to_request_view(updated)

    @_serialize_decision
    def decline_request(
        self,
        admin_user_id: str,
        request_id: str,
        decision: Optional[AdminDecisionRequest] = None,
    ) -> AdminRequestView:
        self._require_admin(admin_user_id)
        record = self._store.get_admin_request(request_id)
        if record is None:
            raise AdminNotFoundError(f"Admin request '{request_id}' not found.")
        if record.status != "pending":
            raise AdminConflictError(
                f"Request '{request_id}' is already {record.status}."
            )

        now = self._clock()
        note = decision.note.strip() if decision and decision.note else None
        updated = self._store.update_admin_request(
            record.request_id,
            status="declined",
            reviewed_by=admin_user_id,
            review_note=note,
            reviewed_at=now,
        )
        assert updated is not None

        self._store.append_audit_log(
            audit_id=f"aud_{secrets.token_hex(8)}",
            actor_user_id=admin_user_id,
            action=f"{record.kind}_request_declined",
            node_id=record.node_id,
            target_id=record.job_id or record.request_id,
            reason=note or record.reason,
            details={
                "request_id": record.request_id,
                "requester_user_id": record.requester_user_id,
            },
            created_at=now,
        )

        self._notifications.send_private_notification(
            recipient_user_id=record.requester_user_id,
            category="admin_decision",
            title=f"Declined: {record.kind} request on {record.node_id}",
            body=(
                f"Your {record.kind} request ({record.request_id}) on {record.node_id} "
                f"was declined."
                + (f" Requested: {_walltime_summary(record)}." if record.original_walltime_minutes else "")
                + (f" Reason: {note}" if note else "")
            ),
            deep_link="/inbox",
            action_payload={
                "request_id": record.request_id,
                "decision": "declined",
                "node_id": record.node_id,
            },
        )
        logger.info(
            "Admin declined %s request: request_id=%s node_id=%s admin_user_id=%s user_id=%s",
            record.kind,
            record.request_id,
            record.node_id,
            admin_user_id,
            record.requester_user_id,
        )
        return self._to_request_view(updated)

    # ------------------------------------------------------------------
    # Node Drain / Resume & Emergency Termination & Audit Log
    # ------------------------------------------------------------------

    def drain_node(
        self, admin_user_id: str, node_id: str, reason: str
    ) -> NodeControlResponse:
        self._require_admin(admin_user_id)
        node = self._require_node(node_id)
        clean_reason = reason.strip()
        if not clean_reason:
            raise AdminValidationError("A non-empty drain reason is required.")

        try:
            self._slurm.drain_node(node.node_id, clean_reason)
            slurm_node = self._slurm.get_node(node.node_id)
        except NodeUnreachableError as exc:
            raise AdminUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise AdminValidationError(str(exc)) from exc

        now = self._clock()
        audit_id = f"aud_{secrets.token_hex(8)}"
        self._store.append_audit_log(
            audit_id=audit_id,
            actor_user_id=admin_user_id,
            action="node_drain",
            node_id=node.node_id,
            target_id=node.node_id,
            reason=clean_reason,
            details={"slurm_state": slurm_node.slurm_state},
            created_at=now,
        )
        return NodeControlResponse(
            ok=True,
            node_id=node.node_id,
            slurm_state=slurm_node.slurm_state,
            reason=slurm_node.reason,
            audit_id=audit_id,
        )

    def resume_node(self, admin_user_id: str, node_id: str) -> NodeControlResponse:
        self._require_admin(admin_user_id)
        node = self._require_node(node_id)
        try:
            self._slurm.resume_node(node.node_id)
            slurm_node = self._slurm.get_node(node.node_id)
        except NodeUnreachableError as exc:
            raise AdminUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise AdminValidationError(str(exc)) from exc

        now = self._clock()
        audit_id = f"aud_{secrets.token_hex(8)}"
        self._store.append_audit_log(
            audit_id=audit_id,
            actor_user_id=admin_user_id,
            action="node_resume",
            node_id=node.node_id,
            target_id=node.node_id,
            reason="Administrator resumed workstation",
            details={"slurm_state": slurm_node.slurm_state},
            created_at=now,
        )
        return NodeControlResponse(
            ok=True,
            node_id=node.node_id,
            slurm_state=slurm_node.slurm_state,
            reason=slurm_node.reason,
            audit_id=audit_id,
        )

    def create_maintenance_window(
        self,
        admin_user_id: str,
        node_id: str,
        req: AdminMaintenanceCreateRequest,
    ) -> AdminMaintenanceResponse:
        self._require_admin(admin_user_id)
        node = self._require_node(node_id)
        now = _ensure_utc(self._clock())

        start_utc = _ensure_utc(req.start_time).replace(microsecond=0)
        if start_utc <= now:
            raise AdminUnprocessableError(
                "Maintenance start_time must be strictly in the future."
            )
        if not 15 <= req.duration_minutes <= 10080:
            raise AdminUnprocessableError(
                "Maintenance duration_minutes must be between 15 and 10080 (7 days)."
            )
        clean_reason = req.reason.strip()
        if not clean_reason or len(clean_reason) > 200 or "\n" in clean_reason or "\r" in clean_reason:
            raise AdminUnprocessableError(
                "Maintenance reason must be a single-line string (1..200 chars)."
            )

        try:
            existing = self._slurm.list_maintenance_windows(node.node_id)
        except NodeUnreachableError as exc:
            raise AdminUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise AdminValidationError(str(exc)) from exc

        if any(
            win.reservation_name.startswith("labrack_maint_")
            and _ensure_utc(win.end_time) > now
            for win in existing
        ):
            raise AdminConflictError(
                f"Workstation {node.node_id} already has an active or upcoming LabRack maintenance window."
            )

        slug = re.sub(r"[^A-Za-z0-9]", "", node.node_id).lower() or "node"
        reservation_name = f"labrack_maint_{slug}_{start_utc.strftime('%Y%m%d%H%M')}"

        try:
            created = self._slurm.create_maintenance_window(
                node.node_id,
                reservation_name=reservation_name,
                start_time=start_utc,
                duration_minutes=req.duration_minutes,
                reason=clean_reason,
            )
        except NodeUnreachableError as exc:
            raise AdminUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            lowered = str(exc).lower()
            if "already exists" in lowered or "duplicate" in lowered:
                raise AdminConflictError(str(exc)) from exc
            raise AdminValidationError(str(exc)) from exc

        audit_id = f"aud_{secrets.token_hex(8)}"
        self._store.append_audit_log(
            audit_id=audit_id,
            actor_user_id=admin_user_id,
            action="node_maintenance_create",
            node_id=node.node_id,
            target_id=reservation_name,
            reason=clean_reason,
            details={
                "reservation_name": reservation_name,
                "start_time": start_utc.isoformat(),
                "end_time": _ensure_utc(created.end_time).isoformat(),
                "duration_minutes": req.duration_minutes,
                "flags": list(created.flags),
            },
            created_at=now,
        )
        view = AdminMaintenanceWindowView(
            reservation_name=created.reservation_name,
            node_id=node.node_id,
            start_time=_ensure_utc(created.start_time),
            end_time=_ensure_utc(created.end_time),
            duration_minutes=created.duration_minutes,
            state=created.state,
            reason=clean_reason,
            flags=list(created.flags),
            is_labrack_managed=True,
        )
        logger.info(
            "Scheduled maintenance window: node_id=%s reservation=%s admin=%s start=%s duration=%dm",
            node.node_id,
            reservation_name,
            admin_user_id,
            start_utc.isoformat(),
            req.duration_minutes,
        )
        return AdminMaintenanceResponse(
            node_id=node.node_id,
            action="create",
            maintenance_window=view,
            audit_id=audit_id,
            message=f"Scheduled maintenance window {reservation_name} on {node.node_id}.",
        )

    def delete_maintenance_window(
        self,
        admin_user_id: str,
        node_id: str,
        reservation_name: str,
    ) -> AdminMaintenanceDeleteResponse:
        self._require_admin(admin_user_id)
        node = self._require_node(node_id)
        cleaned_name = reservation_name.strip()
        if not cleaned_name.startswith("labrack_maint_") or not MAINT_RESERVATION_NAME_RE.match(
            cleaned_name
        ):
            raise AdminForbiddenError(
                f"Refusing to cancel non-LabRack or invalid reservation '{cleaned_name}'. "
                "Only LabRack-managed reservations prefixed with 'labrack_maint_' may be deleted."
            )

        try:
            self._slurm.delete_maintenance_window(node.node_id, cleaned_name)
        except NodeUnreachableError as exc:
            raise AdminUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            lowered = str(exc).lower()
            if (
                "not found" in lowered
                or "does not exist" in lowered
                or "invalid reservation" in lowered
            ):
                raise AdminNotFoundError(str(exc)) from exc
            raise AdminValidationError(str(exc)) from exc

        now = _ensure_utc(self._clock())
        audit_id = f"aud_{secrets.token_hex(8)}"
        self._store.append_audit_log(
            audit_id=audit_id,
            actor_user_id=admin_user_id,
            action="node_maintenance_delete",
            node_id=node.node_id,
            target_id=cleaned_name,
            reason=f"Administrator cancelled maintenance window {cleaned_name}",
            details={"reservation_name": cleaned_name},
            created_at=now,
        )
        logger.info(
            "Cancelled maintenance window: node_id=%s reservation=%s admin=%s",
            node.node_id,
            cleaned_name,
            admin_user_id,
        )
        return AdminMaintenanceDeleteResponse(
            node_id=node.node_id,
            reservation_name=cleaned_name,
            action="delete",
            audit_id=audit_id,
            message=f"Cancelled maintenance window {cleaned_name} on {node.node_id}.",
        )

    def emergency_terminate(
        self,
        admin_user_id: str,
        node_id: str,
        job_id: str,
        *,
        confirm: bool,
        reason: str,
    ) -> EmergencyTerminateResponse:
        self._require_admin(admin_user_id)
        if confirm is not True:
            raise AdminValidationError(
                "Explicit confirmation (confirm=true) is required for Emergency Termination."
            )
        clean_reason = reason.strip()
        if not clean_reason:
            raise AdminValidationError(
                "A mandatory non-empty reason is required for Emergency Termination."
            )

        node = self._require_node(node_id)
        raw_job = self._fetch_job_or_404(node.node_id, job_id)
        normalized = normalize_slurm_state(raw_job.raw_state)
        if normalized in _TERMINAL_STATES:
            raise AdminValidationError(
                f"Job #{job_id} is already in terminal state ({raw_job.raw_state})."
            )

        try:
            if raw_job.lease_id:
                from labrack.services.leases import LeaseService

                LeaseService(self._config, self._store, self._slurm, self._clock).emergency_cancel(
                    raw_job.lease_id, node.node_id, job_id
                )
            else:
                self._slurm.cancel_job(node.node_id, job_id)
        except NodeUnreachableError as exc:
            raise AdminUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise AdminValidationError(str(exc)) from exc

        owner = self._identity.resolve(node.node_id, raw_job.local_username)
        now = self._clock()
        audit_id = f"aud_{secrets.token_hex(8)}"
        self._store.append_audit_log(
            audit_id=audit_id,
            actor_user_id=admin_user_id,
            action="emergency_termination",
            node_id=node.node_id,
            target_id=job_id,
            reason=clean_reason,
            details={
                "job_owner": owner.user_id,
                "local_username": raw_job.local_username,
                "qos": raw_job.qos,
                "prior_state": raw_job.raw_state,
            },
            created_at=now,
        )

        self._notifications.send_private_notification(
            recipient_user_id=owner.user_id,
            category="emergency_termination",
            title=f"Emergency termination of job #{job_id} on {node.node_id}",
            body=(
                f"Administrator {admin_user_id} terminated job #{job_id} on "
                f"{node.display_name}. Reason: {clean_reason}"
            ),
            deep_link=f"/nodes/{node.node_id}",
            action_payload={
                "node_id": node.node_id,
                "job_id": job_id,
                "reason": clean_reason,
                "audit_id": audit_id,
            },
        )

        logger.warning(
            "Emergency termination: job_id=%s node_id=%s admin_user_id=%s user_id=%s qos=%s",
            job_id,
            node.node_id,
            admin_user_id,
            owner.user_id,
            raw_job.qos,
        )
        return EmergencyTerminateResponse(
            terminated=True,
            node_id=node.node_id,
            job_id=job_id,
            audit_id=audit_id,
            notified_user_id=owner.user_id,
        )

    def list_audit_log(
        self, admin_user_id: str, *, limit: int = 100
    ) -> AuditLogResponse:
        self._require_admin(admin_user_id)
        rows = self._store.list_audit_log(limit=limit)
        entries = [
            AuditLogEntryView(
                audit_id=r.audit_id,
                historical="reservation" in r.action,
                kind="reservation" if "reservation" in r.action else None,
                actor_user_id=r.actor_user_id,
                action=r.action,
                node_id=r.node_id,
                target_id=r.target_id,
                reason=r.reason,
                details=dict(r.details),
                created_at=r.created_at,
            )
            for r in rows
        ]
        return AuditLogResponse(entries=entries, total=len(entries))

    # ------------------------------------------------------------------
    # Online User Onboarding & Directory Management
    # ------------------------------------------------------------------

    @staticmethod
    def _to_user_view(entry: DirectoryUserEntry) -> AdminUserView:
        return AdminUserView(
            user_id=entry.user_id,
            display_name=entry.display_name,
            aliases=dict(entry.aliases),
            is_admin=entry.is_admin,
            source=entry.source,
            enabled=entry.enabled,
        )

    def list_users(self, admin_user_id: str) -> AdminUserListResponse:
        self._require_admin(admin_user_id)
        entries = self._identity.list_directory()
        views = [self._to_user_view(entry) for entry in entries]
        return AdminUserListResponse(users=views, total=len(views))

    def provision_user(
        self, admin_user_id: str, payload: AdminUserProvisionRequest
    ) -> AdminUserProvisionResponse:
        self._require_admin(admin_user_id)
        node = self._require_node(payload.node_id.strip())

        raw_user_id = payload.user_id
        if "\x00" in raw_user_id or any(
            ord(ch) < 32 or ord(ch) == 127 for ch in raw_user_id
        ):
            raise AdminUnprocessableError("user_id must not contain control characters.")
        user_id = raw_user_id.strip()
        if not user_id or user_id.startswith("local:") or user_id == "root":
            raise AdminUnprocessableError(
                f"Invalid or disallowed canonical user_id: {payload.user_id!r}"
            )
        if not _CANONICAL_USER_ID_RE.match(user_id):
            raise AdminUnprocessableError(
                f"Invalid canonical user_id format: {payload.user_id!r}"
            )

        raw_local = (
            payload.local_username.strip()
            if payload.local_username and payload.local_username.strip()
            else user_id
        )
        try:
            local_username = validate_username(raw_local)
        except ValueError as exc:
            raise AdminUnprocessableError(str(exc)) from exc

        existing_entry = self._identity.get_directory_entry(user_id)
        if payload.display_name is not None and payload.display_name.strip():
            raw_dn = payload.display_name
            if "\x00" in raw_dn or "\n" in raw_dn or "\r" in raw_dn or any(
                ord(ch) < 32 or ord(ch) == 127 for ch in raw_dn
            ):
                raise AdminUnprocessableError(
                    "display_name must be a single line without control characters."
                )
            display_name = raw_dn.strip()
        elif existing_entry is not None:
            display_name = existing_entry.display_name
        else:
            display_name = user_id

        existing_owner = self._identity.find_alias_owner(node.node_id, local_username)
        if existing_owner is not None and existing_owner != user_id:
            raise AdminConflictError(
                f"Local account '{local_username}' on '{node.node_id}' is already mapped to user '{existing_owner}'."
            )

        cfg_user = self._identity.get_config_user(user_id)
        if (
            cfg_user is not None
            and node.node_id in cfg_user.aliases
            and cfg_user.aliases[node.node_id] != local_username
        ):
            raise AdminConflictError(
                f"User '{user_id}' already has a static fleet.yaml alias on '{node.node_id}' "
                f"('{cfg_user.aliases[node.node_id]}')."
            )

        try:
            self._slurm.provision_user(node.node_id, local_username)
        except NodeUnreachableError as exc:
            raise AdminUnavailableError(str(exc)) from exc
        except SlurmCommandError as exc:
            raise AdminValidationError(str(exc)) from exc
        except AdapterError as exc:
            raise AdminValidationError(str(exc)) from exc

        now = self._clock()
        self._store.upsert_managed_user_alias(
            user_id=user_id,
            display_name=display_name,
            node_id=node.node_id,
            local_username=local_username,
            now=now,
        )
        self._identity.reload_managed_users()

        updated_entry = self._identity.get_directory_entry(user_id)
        assert updated_entry is not None

        audit_id = f"aud_{secrets.token_hex(8)}"
        self._store.append_audit_log(
            audit_id=audit_id,
            actor_user_id=admin_user_id,
            action="admin_user_provision",
            node_id=node.node_id,
            target_id=user_id,
            reason=f"Provisioned local user '{local_username}' on {node.node_id}",
            details={
                "local_username": local_username,
                "display_name": updated_entry.display_name,
                "source": updated_entry.source,
            },
            created_at=now,
        )
        return AdminUserProvisionResponse(
            user=self._to_user_view(updated_entry),
            node_id=node.node_id,
            local_username=local_username,
            audit_id=audit_id,
            onboarding_commands=[
                "lab auth web",
                f"lab auth token --label {node.node_id} --save",
            ],
        )

    def disable_user(
        self, admin_user_id: str, target_user_id: str
    ) -> AdminUserDisableResponse:
        self._require_admin(admin_user_id)
        cleaned_id = target_user_id.strip()
        if self._identity.get_config_user(cleaned_id) is not None:
            raise AdminConflictError(
                f"User '{cleaned_id}' is defined in fleet.yaml and cannot be disabled via API."
            )
        if self._store.get_managed_user(cleaned_id) is None:
            raise AdminNotFoundError(f"Managed user '{cleaned_id}' not found.")

        now = self._clock()
        self._store.set_managed_user_enabled(cleaned_id, enabled=False, now=now)
        revoked = self._store.revoke_all_user_auth_tokens(cleaned_id, revoked_at=now)
        self._identity.reload_managed_users()

        updated_entry = self._identity.get_directory_entry(cleaned_id)
        assert updated_entry is not None

        audit_id = f"aud_{secrets.token_hex(8)}"
        self._store.append_audit_log(
            audit_id=audit_id,
            actor_user_id=admin_user_id,
            action="admin_user_disable",
            node_id=None,
            target_id=cleaned_id,
            reason="Administrator disabled managed user and revoked active tokens",
            details={"revoked_tokens": revoked},
            created_at=now,
        )
        return AdminUserDisableResponse(
            user=self._to_user_view(updated_entry),
            revoked_tokens=revoked,
            audit_id=audit_id,
        )

    # ------------------------------------------------------------------
    # Internal Helpers
    # ------------------------------------------------------------------

    def _require_admin(self, user_id: str) -> None:
        if not self._identity.is_admin(user_id):
            raise AdminForbiddenError("Administrator allowlist privileges required.")

    def _require_node(self, node_id: str) -> NodeConfig:
        node = self._config.get_node(node_id)
        if node is None:
            raise AdminNotFoundError(f"Unknown workstation: {node_id}")
        return node

    def _fetch_job_or_404(self, node_id: str, job_id: str) -> RawSlurmJob:
        try:
            job = self._slurm.get_job(node_id, job_id)
        except NodeUnreachableError as exc:
            raise AdminUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise AdminValidationError(str(exc)) from exc
        if job is None:
            raise AdminNotFoundError(
                f"Job #{job_id} not found on workstation '{node_id}'."
            )
        return job

    def _to_request_view(self, record: AdminRequestRecord) -> AdminRequestView:
        requester_ref = self._identity.resolve_user_ref(record.requester_user_id)
        return AdminRequestView(
            request_id=record.request_id,
            kind=record.kind,
            requester_user_id=record.requester_user_id,
            requester_display_name=(
                requester_ref.display_name if requester_ref else record.requester_user_id
            ),
            node_id=record.node_id,
            job_id=record.job_id,
            requested_qos=record.requested_qos,
            requested_walltime_minutes=record.requested_walltime_minutes,
            original_walltime_minutes=record.original_walltime_minutes,
            collaborators=list(record.collaborators),
            gpu_count=record.gpu_count,
            whole_node=record.whole_node,
            start_time=record.start_time,
            end_time=record.end_time,
            duration_hours=record.duration_hours,
            reason=record.reason,
            status=record.status,
            reviewed_by=record.reviewed_by,
            review_note=record.review_note,
            created_reservation_name=record.created_reservation_name,
            created_at=record.created_at,
            reviewed_at=record.reviewed_at,
        )

    def _to_public_job(self, raw: RawSlurmJob, now: datetime) -> PublicJobView:
        owner = self._identity.resolve(raw.node_id, raw.local_username)
        normalized = normalize_slurm_state(raw.raw_state)
        explanation = translate_job_state(
            raw.raw_state,
            raw.raw_reason,
            qos=raw.qos,
            gpu_count=raw.gpu_count,
            is_cpu_only=(raw.gpu_count == 0),
            requested_cpus=raw.cpus,
            requested_mem_gb=raw.mem_gb,
            voluntary_yield_active=raw.voluntary_yield_active,
        )
        remaining_minutes: Optional[int] = None
        if normalized in _ALLOCATED_STATES:
            remaining_minutes = max(0, raw.walltime_limit_minutes - raw.elapsed_minutes)

        badges: List[str] = []
        if raw.lease_id:
            badges.append("Interactive Lease")
        elif raw.qos == "dev":
            badges.append("Interactive dev")
        elif raw.qos == "priority":
            badges.append("Admin priority")
        if raw.reservation_name:
            badges.append(f"Reservation: {raw.reservation_name}")

        return PublicJobView(
            job_id=raw.job_id,
            node_id=raw.node_id,
            owner=owner,
            state=normalized,
            qos=raw.qos,
            gpu_count=raw.gpu_count,
            allocated_gpu_indices=list(raw.allocated_gpu_indices),
            requested_cpus=raw.cpus,
            requested_mem_gb=raw.mem_gb,
            enforceable_limit=raw.enforced_limit,
            walltime_limit_minutes=raw.walltime_limit_minutes,
            walltime_limit_is_finite=raw.walltime_limit_is_finite,
            elapsed_minutes=raw.elapsed_minutes,
            remaining_minutes=remaining_minutes,
            submitted_at=raw.submitted_at,
            started_at=raw.started_at,
            estimated_start_at=raw.estimated_start_at,
            reservation_name=raw.reservation_name,
            state_explanation=explanation,
            badges=badges,
        )
