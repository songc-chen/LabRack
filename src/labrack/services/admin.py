"""Exclusive Reservations, priority/walltime approvals, drain, and emergency controls (#09)."""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional, Set

from labrack.adapters.ports import AdapterError, NodeUnreachableError, SlurmAdapter
from labrack.config import HelperConfig, NodeConfig
from labrack.identity import IdentityResolver
from labrack.models import (
    PublicJobView,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
    ReservationView,
)
from labrack.schemas.admin import (
    AdminDecisionRequest,
    AdminDrainPreview,
    AdminInboxResponse,
    AdminRequestView,
    AuditLogEntryView,
    AuditLogResponse,
    EmergencyTerminateResponse,
    NodeControlResponse,
    PriorityRequestCreate,
    ReservationReleaseResponse,
    ReservationRequestCreate,
)
from labrack.services.notifications import NotificationService
from labrack.store import AdminRequestRecord, OperationalStore
from labrack.translator import normalize_slurm_state, translate_job_state

ClockFn = Callable[[], datetime]
logger = logging.getLogger(__name__)

_ALLOCATED_STATES = {"running", "starting", "suspended", "completing"}
_TERMINAL_STATES = {"completed", "cancelled", "timeout", "failed"}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class AdminValidationError(ValueError):
    """Raised when a request or control command fails validation (HTTP 400)."""


class AdminForbiddenError(PermissionError):
    """Raised when a caller lacks ownership or admin allowlist privileges (HTTP 403)."""


class AdminNotFoundError(LookupError):
    """Raised when a workstation, job, request, or reservation is missing (HTTP 404)."""


class AdminConflictError(RuntimeError):
    """Raised on conflicting reservations or already-resolved requests (HTTP 409)."""


class AdminUnavailableError(RuntimeError):
    """Raised when the target workstation's Slurm adapter is unreachable (HTTP 503)."""


class AdminService:
    """Manages priority/walltime exceptions, Exclusive Reservations, drain, and audits."""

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
        if not reason:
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
        self._validate_walltime(kind, req.requested_walltime_minutes)
        if (
            kind == "walltime" and normalized_state == "running"
            and req.requested_walltime_minutes is not None
            and req.requested_walltime_minutes <= raw_job.walltime_limit_minutes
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
            requested_walltime_minutes=req.requested_walltime_minutes,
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
        self._store.create_admin_request(record)

        requester_ref = self._identity.resolve_user_ref(actor_user_id)
        requester_name = requester_ref.display_name if requester_ref else actor_user_id
        target = "Priority QOS" if kind == "priority" else "Walltime"
        if req.requested_walltime_minutes is not None:
            target += f" (TimeLimit → {req.requested_walltime_minutes}m)"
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
                    f"for job #{raw_job.job_id} on {node.display_name}. Reason: {reason}"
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

    def submit_reservation_request(
        self, actor_user_id: str, req: ReservationRequestCreate
    ) -> AdminRequestView:
        node = self._require_node(req.node_id)
        reason = req.reason.strip()
        if not reason:
            raise AdminValidationError("A non-empty reason is required.")

        if req.permanent or req.duration_hours is None or req.duration_hours <= 0:
            raise AdminValidationError(
                "Exclusive Reservations must be strictly time-bounded; "
                "permanent or unbounded reservations are rejected."
            )

        max_hours = self._config.policy.max_exclusive_reservation_days * 24
        if req.duration_hours > max_hours:
            raise AdminValidationError(
                f"Requested duration ({req.duration_hours}h) exceeds the maximum allowed "
                f"{self._config.policy.max_exclusive_reservation_days} days ({max_hours}h)."
            )

        if node.reservation_scope == "whole_node_only" and not req.whole_node:
            raise AdminValidationError(
                f"Workstation '{node.node_id}' (Slurm {node.slurm_version}) only supports "
                "whole-node Exclusive Reservations (whole_node=True). For single-GPU urgent work, "
                "submit a normal job and request priority QOS instead."
            )

        gpu_count = node.gpu_count if req.whole_node else req.gpu_count
        if gpu_count < 1 or gpu_count > node.gpu_count:
            raise AdminValidationError(
                f"Requested {gpu_count} GPUs is outside {node.node_id} bounds (1..{node.gpu_count})."
            )

        collabs: List[str] = []
        seen: Set[str] = set()
        for raw_cid in [actor_user_id, *req.collaborators]:
            cleaned = raw_cid.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                collabs.append(cleaned)

        if not (1 <= len(collabs) <= 3):
            raise AdminValidationError(
                "Exclusive Reservations require 1 to 3 collaborators (including requester)."
            )

        for cid in collabs:
            if self._identity.get_user(cid) is None:
                raise AdminValidationError(
                    f"Collaborator '{cid}' is not a configured canonical user."
                )
            if not self._identity.local_username_for(cid, node.node_id):
                raise AdminValidationError(
                    f"Collaborator '{cid}' has no mapped local Linux account on '{node.node_id}'."
                )

        now = self._clock()
        start_time: Optional[datetime] = None
        end_time: Optional[datetime] = None
        if req.start_time is not None:
            start_time = _ensure_utc(req.start_time)
            end_time = start_time + timedelta(hours=req.duration_hours)
            if end_time <= now:
                raise AdminValidationError(
                    "Scheduled reservation end_time must be in the future."
                )

        request_id = f"req_{secrets.token_hex(8)}"
        record = AdminRequestRecord(
            request_id=request_id,
            kind="reservation",
            requester_user_id=actor_user_id,
            node_id=node.node_id,
            job_id=None,
            requested_qos=None,
            requested_walltime_minutes=None,
            collaborators=collabs,
            gpu_count=gpu_count,
            whole_node=req.whole_node,
            start_time=start_time,
            end_time=end_time,
            duration_hours=req.duration_hours,
            reason=reason,
            status="pending",
            reviewed_by=None,
            review_note=None,
            created_reservation_name=None,
            created_at=now,
            reviewed_at=None,
        )
        self._store.create_admin_request(record)

        requester_ref = self._identity.resolve_user_ref(actor_user_id)
        requester_name = requester_ref.display_name if requester_ref else actor_user_id
        scope_label = (
            f"whole node ({gpu_count} GPUs)"
            if req.whole_node
            else f"{gpu_count} GPU(s)"
        )
        for admin in self._identity.list_admins():
            self._notifications.send_private_notification(
                recipient_user_id=admin.user_id,
                category="admin_request",
                title=(
                    f"Exclusive Reservation request from {requester_name} ({node.node_id})"
                ),
                body=(
                    f"{requester_name} requested {scope_label} on {node.display_name} "
                    f"for {req.duration_hours}h (collaborators: {', '.join(collabs)}). "
                    f"Reason: {reason}"
                ),
                deep_link="/admin",
                action_payload={
                    "request_id": request_id,
                    "kind": "reservation",
                    "node_id": node.node_id,
                    "gpu_count": gpu_count,
                    "whole_node": req.whole_node,
                    "duration_hours": req.duration_hours,
                },
            )

        logger.info(
            "Reservation requested: request_id=%s node_id=%s user_id=%s gpus=%d whole_node=%s duration_hours=%s",
            request_id,
            node.node_id,
            actor_user_id,
            gpu_count,
            req.whole_node,
            req.duration_hours,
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
        previews = (
            [self._build_drain_preview(node, now) for node in self._config.nodes]
            if include_previews else []
        )
        return AdminInboxResponse(
            generated_at=now,
            requests=requests,
            pending_count=pending_count,
            drain_previews=previews,
        )

    def _build_drain_preview(
        self, node: NodeConfig, now: datetime
    ) -> AdminDrainPreview:
        slurm_node: Optional[RawSlurmNode] = None
        raw_jobs: List[RawSlurmJob] = []
        raw_reservations: List[RawSlurmReservation] = []
        try:
            slurm_node = self._slurm.get_node(node.node_id)
            raw_jobs = self._slurm.list_jobs(node.node_id)
            raw_reservations = self._slurm.list_reservations(node.node_id, jobs=raw_jobs)
        except AdapterError:
            slurm_node = None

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

        active_res: List[ReservationView] = []
        upcoming_res: List[ReservationView] = []
        for res in raw_reservations:
            res_start = _ensure_utc(res.start_time)
            res_end = _ensure_utc(res.end_time)
            res_view = self._to_reservation_view(res, now)
            if res_start <= now < res_end:
                active_res.append(res_view)
            elif res_start > now:
                upcoming_res.append(res_view)

        return AdminDrainPreview(
            node_id=node.node_id,
            display_name=node.display_name,
            slurm_state=slurm_node.slurm_state if slurm_node else "unreachable",
            drain_reason=slurm_node.reason if slurm_node else None,
            gpu_count=node.gpu_count,
            running_jobs=running_views,
            estimated_drain_finish_at=estimated_finish,
            estimated_drain_minutes=estimated_minutes,
            active_reservations=active_res,
            upcoming_reservations=upcoming_res,
        )

    # ------------------------------------------------------------------
    # Approve / Decline Requests
    # ------------------------------------------------------------------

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

        return self._approve_reservation(
            admin_user_id=admin_user_id,
            record=record,
            decision=decision,
            note=note,
            now=now,
        )

    def _validate_walltime(self, kind: str, minutes: Optional[int]) -> None:
        if minutes is None:
            if kind == "walltime":
                raise AdminValidationError("Specify the target walltime in minutes.")
            return
        policy = self._config.policy
        maximum = (
            policy.priority_qos_max_walltime_minutes
            if kind == "priority"
            else policy.long_qos_max_walltime_minutes
        )
        if not 1 <= minutes <= maximum:
            raise AdminValidationError(f"Requested walltime must be between 1 and {maximum}m.")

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
        self._validate_walltime(record.kind, minutes)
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
                    f", walltime: {record.requested_walltime_minutes}m"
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

    def _approve_reservation(
        self,
        *,
        admin_user_id: str,
        record: AdminRequestRecord,
        decision: Optional[AdminDecisionRequest],
        note: Optional[str],
        now: datetime,
    ) -> AdminRequestView:
        node = self._require_node(record.node_id)
        duration_hours = record.duration_hours or 1
        start_raw = (
            decision.start_time if decision and decision.start_time else None
        ) or record.start_time or now
        start_time = _ensure_utc(start_raw)
        if start_time < now:
            start_time = now
        end_time = start_time + timedelta(hours=duration_hours)

        local_usernames: List[str] = []
        for cid in record.collaborators:
            local_name = self._identity.local_username_for(cid, node.node_id)
            if not local_name:
                raise AdminValidationError(
                    f"Collaborator '{cid}' has no mapped local Linux account on '{node.node_id}'."
                )
            local_usernames.append(local_name)

        try:
            existing_jobs = self._slurm.list_jobs(node.node_id)
            existing_res = self._slurm.list_reservations(node.node_id, jobs=existing_jobs)
        except NodeUnreachableError as exc:
            raise AdminUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise AdminValidationError(str(exc)) from exc

        overlapping = [
            r
            for r in existing_res
            if _ensure_utc(r.start_time) < end_time
            and start_time < _ensure_utc(r.end_time)
        ]

        if record.whole_node:
            if overlapping:
                raise AdminConflictError(
                    f"Cannot approve whole-node reservation on {node.node_id}: "
                    "another Exclusive Reservation overlaps the requested window."
                )
            gpu_count = node.gpu_count
            gpu_indices = list(range(node.gpu_count))
        else:
            if node.reservation_scope == "whole_node_only":
                raise AdminValidationError(
                    f"Workstation '{node.node_id}' only supports whole-node reservations."
                )
            if any(r.whole_node for r in overlapping):
                raise AdminConflictError(
                    f"Cannot approve partial reservation on {node.node_id}: "
                    "a whole-node reservation already overlaps this window."
                )

            reserved_indices: Set[int] = {
                idx for r in overlapping for idx in r.gpu_indices
            }
            unindexed_reserved = sum(
                r.gpu_count for r in overlapping if not r.gpu_indices
            )
            available = [
                i for i in range(node.gpu_count) if i not in reserved_indices
            ]
            gpu_count = record.gpu_count or 1
            if len(available) - unindexed_reserved < gpu_count:
                raise AdminConflictError(
                    f"Insufficient unreserved GPUs on {node.node_id} during the requested "
                    f"window ({max(0, len(available) - unindexed_reserved)} available, {gpu_count} requested)."
                )

            busy_indices = {
                idx
                for j in existing_jobs
                if normalize_slurm_state(j.raw_state) in _ALLOCATED_STATES
                for idx in j.allocated_gpu_indices
            }
            idle_first = [i for i in available if i not in busy_indices] + [
                i for i in available if i in busy_indices
            ]
            gpu_indices = sorted(idle_first[:gpu_count])

        existing_names = {r.reservation_name for r in existing_res}
        base_slug = record.request_id.replace("req_", "")[:8]
        res_name = f"res-{node.node_id}-{base_slug}"
        suffix = 1
        while res_name in existing_names:
            res_name = f"res-{node.node_id}-{base_slug}-{suffix}"
            suffix += 1

        raw_res = RawSlurmReservation(
            reservation_name=res_name,
            node_id=node.node_id,
            local_usernames=local_usernames,
            gpu_count=gpu_count,
            gpu_indices=gpu_indices,
            whole_node=record.whole_node,
            start_time=start_time,
            end_time=end_time,
            flags=["IGNORE_JOBS"],
            reason=record.reason,
        )
        try:
            created = self._slurm.create_reservation(raw_res)
        except NodeUnreachableError as exc:
            raise AdminUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise AdminConflictError(str(exc)) from exc

        updated = self._store.update_admin_request(
            record.request_id,
            status="approved",
            reviewed_by=admin_user_id,
            review_note=note,
            created_reservation_name=created.reservation_name,
            reviewed_at=now,
        )
        assert updated is not None

        self._store.append_audit_log(
            audit_id=f"aud_{secrets.token_hex(8)}",
            actor_user_id=admin_user_id,
            action="reservation_approved",
            node_id=node.node_id,
            target_id=created.reservation_name,
            reason=note or record.reason,
            details={
                "request_id": record.request_id,
                "requester_user_id": record.requester_user_id,
                "collaborators": list(record.collaborators),
                "gpu_count": created.gpu_count,
                "gpu_indices": list(created.gpu_indices),
                "whole_node": created.whole_node,
                "start_time": created.start_time.isoformat(),
                "end_time": created.end_time.isoformat(),
                "flags": list(created.flags),
            },
            created_at=now,
        )

        recipients: List[str] = []
        for cid in [record.requester_user_id, *record.collaborators]:
            if cid not in recipients:
                recipients.append(cid)

        scope_desc = (
            "for the whole workstation"
            if created.whole_node
            else f"for {created.gpu_count} GPU(s)"
        )
        for recipient_user_id in recipients:
            self._notifications.send_private_notification(
                recipient_user_id=recipient_user_id,
                category="admin_decision",
                title=(
                    f"Exclusive Reservation approved: {created.reservation_name} ({node.node_id})"
                ),
                body=(
                    f"Non-preemptive reservation '{created.reservation_name}' on {node.display_name} "
                    f"is active/scheduled {scope_desc} "
                    f"({duration_hours}h window). Existing running jobs finish naturally."
                    + (f" Note: {note}" if note else "")
                ),
                deep_link=f"/nodes/{node.node_id}",
                action_payload={
                    "request_id": record.request_id,
                    "decision": "approved",
                    "node_id": node.node_id,
                    "reservation_name": created.reservation_name,
                },
            )

        logger.info(
            "Reservation approved: reservation=%s request_id=%s node_id=%s admin_user_id=%s user_id=%s gpus=%d whole_node=%s",
            created.reservation_name,
            record.request_id,
            node.node_id,
            admin_user_id,
            record.requester_user_id,
            created.gpu_count,
            created.whole_node,
        )
        return self._to_request_view(updated)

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
                f"was declined." + (f" Reason: {note}" if note else "")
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
    # Early Release of Exclusive Reservation
    # ------------------------------------------------------------------

    def release_reservation(
        self,
        actor_user_id: str,
        is_admin: bool,
        node_id: str,
        reservation_name: str,
    ) -> ReservationReleaseResponse:
        node = self._require_node(node_id)
        try:
            reservations = self._slurm.list_reservations(node.node_id)
        except NodeUnreachableError as exc:
            raise AdminUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise AdminValidationError(str(exc)) from exc

        matched = next(
            (r for r in reservations if r.reservation_name == reservation_name),
            None,
        )
        if matched is None:
            raise AdminNotFoundError(
                f"Reservation '{reservation_name}' not found on workstation '{node_id}'."
            )

        actor_local = self._identity.local_username_for(actor_user_id, node_id)
        is_owner = (
            actor_local is not None and actor_local in matched.local_usernames
        ) or any(
            self._identity.resolve(node_id, local_name).user_id == actor_user_id
            for local_name in matched.local_usernames
        )
        if not is_admin and not is_owner:
            raise AdminForbiddenError(
                "Only a listed reservation collaborator or an administrator can release this reservation early."
            )

        try:
            self._slurm.delete_reservation(node_id, reservation_name)
        except NodeUnreachableError as exc:
            raise AdminUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise AdminValidationError(str(exc)) from exc

        now = self._clock()
        self._store.delete_patrol_state(
            f"unused_reservation:{node_id}:{reservation_name}"
        )

        collab_user_ids: List[str] = []
        for local_name in matched.local_usernames:
            resolved = self._identity.resolve(node_id, local_name)
            if resolved.user_id not in collab_user_ids:
                collab_user_ids.append(resolved.user_id)

        candidate_inboxes: List[str] = list(collab_user_ids)
        for uid in [actor_user_id, *(a.user_id for a in self._identity.list_admins())]:
            if uid not in candidate_inboxes:
                candidate_inboxes.append(uid)

        acted_ids: List[str] = []
        for uid in candidate_inboxes:
            for notif in self._store.list_notifications(uid, limit=200):
                if (
                    notif.category == "unused_reservation"
                    and notif.action_payload.get("node_id") == node_id
                    and notif.action_payload.get("reservation_name")
                    == reservation_name
                    and notif.status != "acted"
                ):
                    self._store.update_notification_status(
                        notif.message_id, status="acted", acted_at=now
                    )
                    acted_ids.append(notif.message_id)

        audit_id = f"aud_{secrets.token_hex(8)}"
        self._store.append_audit_log(
            audit_id=audit_id,
            actor_user_id=actor_user_id,
            action="reservation_early_release",
            node_id=node_id,
            target_id=reservation_name,
            reason="Released early and returned GPUs to shared pool",
            details={
                "collaborators": collab_user_ids,
                "acted_notification_ids": acted_ids,
            },
            created_at=now,
        )

        for recipient_user_id in collab_user_ids:
            self._notifications.send_private_notification(
                recipient_user_id=recipient_user_id,
                category="admin_decision",
                title=f"Reservation {reservation_name} released early ({node_id})",
                body=(
                    f"Exclusive Reservation '{reservation_name}' on {node.display_name} "
                    f"was released early by {actor_user_id}. GPUs have returned to the shared pool."
                ),
                deep_link=f"/nodes/{node_id}",
                action_payload={
                    "node_id": node_id,
                    "reservation_name": reservation_name,
                    "released_by": actor_user_id,
                },
            )

        logger.info(
            "Reservation released early: reservation=%s node_id=%s user_id=%s",
            reservation_name,
            node_id,
            actor_user_id,
        )
        return ReservationReleaseResponse(
            released=True,
            node_id=node_id,
            reservation_name=reservation_name,
            audit_id=audit_id,
            acted_notification_ids=acted_ids,
        )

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
            elapsed_minutes=raw.elapsed_minutes,
            remaining_minutes=remaining_minutes,
            submitted_at=raw.submitted_at,
            started_at=raw.started_at,
            estimated_start_at=raw.estimated_start_at,
            reservation_name=raw.reservation_name,
            state_explanation=explanation,
            badges=badges,
        )

    def _to_reservation_view(
        self, res: RawSlurmReservation, now: datetime
    ) -> ReservationView:
        owners = [
            self._identity.resolve(res.node_id, local_name)
            for local_name in res.local_usernames
        ]
        res_start = _ensure_utc(res.start_time)
        res_end = _ensure_utc(res.end_time)
        remaining_minutes = max(0, int((res_end - now).total_seconds() // 60))
        return ReservationView(
            reservation_name=res.reservation_name,
            node_id=res.node_id,
            owners=owners,
            gpu_count=res.gpu_count,
            gpu_indices=list(res.gpu_indices),
            whole_node=res.whole_node,
            start_time=res_start,
            end_time=res_end,
            remaining_minutes=remaining_minutes,
            non_preemptive="IGNORE_JOBS" in res.flags,
            reason=res.reason,
        )
