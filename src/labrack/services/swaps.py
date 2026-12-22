"""Peer Queue Swap and Voluntary Yield coordination service (#07)."""

from __future__ import annotations

import logging
import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from labrack.adapters.ports import (
    AdapterError,
    NodePrivilegeError,
    NodeUnreachableError,
    SlurmAdapter,
)
from labrack.config import HelperConfig
from labrack.identity import IdentityResolver
from labrack.models import JobOwnerRef, PublicJobView, RawJobSubmission, RawSlurmJob
from labrack.schemas.swaps import (
    SwapCreateRequest,
    SwapDecision,
    SwapHandoverPreviewResponse,
    SwapJobSummary,
    SwapKind,
    SwapListResponse,
    SwapPreviewResponse,
    SwapRequestView,
    SwapStage,
    VoluntaryYieldResponse,
    YieldRequeueResponse,
)
from labrack.services.fairshare import FairshareService
from labrack.services.nice_reconciler import NiceReconciler
from labrack.services.notifications import NotificationService
from labrack.store import JobTemplateRecord, OperationalStore, SwapRequestRecord
from labrack.translator import normalize_slurm_state, translate_job_state

ClockFn = Callable[[], datetime]
logger = logging.getLogger(__name__)

_MIN_NICE = -10000
_MAX_NICE = 10000
_FAIRSHARE_QOS = {"normal", "long"}
_TRANSFERABLE_QOS = {"normal", "long", "priority"}
_ALLOCATED_STATES = {"running", "starting", "suspended", "completing"}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_minutes_short(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes}m"
    hours, rem = divmod(minutes, 60)
    if rem == 0:
        return f"{hours}h"
    return f"{hours}h {rem}m"


def _format_estimated_window(
    now: datetime, estimated: Optional[datetime]
) -> Optional[str]:
    if estimated is None:
        return None
    delta_minutes = max(0, int((_ensure_utc(estimated) - _ensure_utc(now)).total_seconds() // 60))
    if delta_minutes < 1:
        return "in <1 min"
    if delta_minutes < 60:
        return f"in ~{delta_minutes}m"
    hours, mins = divmod(delta_minutes, 60)
    if mins == 0:
        return f"in ~{hours}h"
    return f"in ~{hours}h {mins}m"


def _format_consent_tag(owners: List[JobOwnerRef]) -> str:
    names = [o.display_name for o in owners]
    if not names:
        return "Swapped with peer consent"
    if len(names) == 1:
        return f"Swapped with {names[0]}'s consent"
    return f"Swapped with {', '.join(names[:-1])} & {names[-1]}'s consent"


class SwapValidationError(ValueError):
    """Raised when a yield/swap request violates queue, QOS, or reservation rules (400)."""


class SwapForbiddenError(PermissionError):
    """Raised when caller is not authorized to mutate a job or respond to a swap (403)."""


class SwapNotFoundError(LookupError):
    """Raised when node, job, or swap request does not exist (404)."""


class SwapConflictError(RuntimeError):
    """Raised when job or swap request state no longer permits the operation (409)."""


class SwapBadGatewayError(RuntimeError):
    """Raised when upstream Slurm re-submission fails after cancel (502)."""


class SwapUnavailableError(RuntimeError):
    """Raised when the target workstation's Slurm adapter is unreachable (503)."""


class SwapService:
    """Handles Voluntary Yield, Adjacent 1-to-1 Swaps, and Multi-Hop Transparent Swaps."""

    def __init__(
        self,
        *,
        config: HelperConfig,
        slurm: SlurmAdapter,
        store: OperationalStore,
        notifications: NotificationService,
        nice_reconciler: NiceReconciler,
        fairshare_service: Optional[FairshareService] = None,
        identity: Optional[IdentityResolver] = None,
        clock: ClockFn = _utc_now,
    ) -> None:
        self._config = config
        self._slurm = slurm
        self._store = store
        self._notifications = notifications
        self._nice_reconciler = nice_reconciler
        self._fairshare_service = fairshare_service or getattr(
            nice_reconciler, "_fairshare_service", None
        )
        self._identity = identity or IdentityResolver(config.users)
        self._clock = clock
        self._swap_lock = threading.RLock()

    # ------------------------------------------------------------------
    # Voluntary Yield (unilateral & undoable while pending)
    # ------------------------------------------------------------------

    def voluntary_yield(
        self,
        actor_user_id: str,
        node_id: str,
        job_id: str,
        *,
        undo: bool = False,
    ) -> VoluntaryYieldResponse:
        if self._config.get_node(node_id) is None:
            raise SwapNotFoundError(f"Unknown workstation: {node_id}")

        with self._swap_lock:
            raw_jobs = self._list_jobs_or_raise(node_id)
            job = next((j for j in raw_jobs if j.job_id == job_id), None)
            if job is None:
                raise SwapNotFoundError(
                    f"Job #{job_id} not found on workstation {node_id}"
                )

            owner = self._identity.resolve(node_id, job.local_username)
            if owner.user_id != actor_user_id:
                raise SwapForbiddenError(
                    "Only the job owner can voluntarily yield or undo yield on this job"
                )

            self._assert_transferable_pending_batch(job, label="Target")

            now = _ensure_utc(self._clock())
            if undo:
                yield_offset = 0
                self._store.set_yield_override(
                    node_id=node_id,
                    job_id=job_id,
                    owner_user_id=actor_user_id,
                    yield_offset=0,
                    active=False,
                    updated_at=now,
                )
                self._set_fake_job_flags(
                    node_id, job_id, voluntary_yield_active=False
                )
                self._nice_reconciler.reconcile_node(node_id, now=now)

                updated_jobs = self._list_jobs_or_raise(node_id)
                updated_pending = self._sort_pending_same_pool(
                    updated_jobs, is_cpu_only=(job.gpu_count == 0)
                )
                updated_job = next(
                    (j for j in updated_jobs if j.job_id == job_id), job
                )
                new_pos = self._queue_position(updated_pending, job_id)

                audit_id = f"aud_{secrets.token_hex(8)}"
                self._store.append_audit_log(
                    audit_id=audit_id,
                    actor_user_id=actor_user_id,
                    action="voluntary_yield_undo",
                    node_id=node_id,
                    target_id=job_id,
                    reason="Owner undid voluntary yield while pending",
                    details={
                        "qos": job.qos,
                        "applied_nice": updated_job.nice,
                        "new_queue_position": new_pos,
                    },
                    created_at=now,
                )
                logger.info(
                    "Voluntary yield undone: job_id=%s node_id=%s user_id=%s qos=%s new_pos=%s",
                    job_id,
                    node_id,
                    actor_user_id,
                    job.qos,
                    new_pos,
                )
                return VoluntaryYieldResponse(
                    ok=True,
                    node_id=node_id,
                    job_id=job_id,
                    undo=True,
                    voluntary_yield_active=False,
                    yield_offset=0,
                    applied_nice=updated_job.nice,
                    new_queue_position=new_pos,
                    audit_id=audit_id,
                    message=(
                        f"Restored queue priority for job #{job_id} on {node_id}."
                    ),
                )

            # undo=False: deactivate any active YieldResumeRecord so Pass 2 never undoes step-back
            self._store.deactivate_yield_resume_override(
                node_id, job_id, updated_at=now
            )

            # Reconcile fairshare Nice before computing next_peer / yield_offset so freshly
            # submitted peers have settled priorities and cannot drop below our computed Nice.
            if self._nice_reconciler.reconcile_node(node_id, now=now) > 0:
                raw_jobs = self._list_jobs_or_raise(node_id)
                refreshed_job = next(
                    (j for j in raw_jobs if j.job_id == job_id), None
                )
                if refreshed_job is not None:
                    job = refreshed_job
                    self._assert_transferable_pending_batch(job, label="Target")

            # Compute yield_offset so job drops behind the next pending peer in the same workload pool
            pending_sorted = self._sort_pending_same_pool(
                raw_jobs, is_cpu_only=(job.gpu_count == 0)
            )
            job_idx = next(
                (idx for idx, j in enumerate(pending_sorted) if j.job_id == job_id),
                None,
            )
            next_peer: Optional[RawSlurmJob] = None
            if job_idx is not None:
                next_peer = next(
                    (
                        j
                        for j in pending_sorted[job_idx + 1 :]
                        if j.qos in _TRANSFERABLE_QOS and not j.reservation_name and not j.lease_id
                    ),
                    None,
                )

            fs_nice = (
                self._get_fairshare_nice(actor_user_id, now)
                if job.qos in _FAIRSHARE_QOS
                else 0
            )
            swap_rec = self._store.get_swap_applied_offset(node_id, job_id)
            swap_offset = swap_rec.swap_offset if swap_rec is not None else 0
            resume_rec = self._store.get_yield_resume_override(node_id, job_id)
            yield_resume_offset = (
                resume_rec.yield_resume_offset
                if resume_rec is not None and resume_rec.active
                else 0
            )
            base_other_nice = fs_nice + swap_offset + yield_resume_offset

            if next_peer is not None:
                job_base_prio = job.priority + job.nice
                if next_peer.priority > 1:
                    desired_total_nice = job_base_prio - (next_peer.priority - 1)
                else:
                    desired_total_nice = next_peer.nice + 1
                yield_offset = max(1, desired_total_nice - base_other_nice)
            else:
                yield_offset = 1

            self._store.set_yield_override(
                node_id=node_id,
                job_id=job_id,
                owner_user_id=actor_user_id,
                yield_offset=yield_offset,
                active=True,
                updated_at=now,
            )
            self._set_fake_job_flags(node_id, job_id, voluntary_yield_active=True)
            self._nice_reconciler.reconcile_node(node_id, now=now)

            updated_jobs = self._list_jobs_or_raise(node_id)
            updated_pending = self._sort_pending_same_pool(
                updated_jobs, is_cpu_only=(job.gpu_count == 0)
            )
            updated_job = next(
                (j for j in updated_jobs if j.job_id == job_id), job
            )
            new_pos = self._queue_position(updated_pending, job_id)

            audit_id = f"aud_{secrets.token_hex(8)}"
            self._store.append_audit_log(
                audit_id=audit_id,
                actor_user_id=actor_user_id,
                action="voluntary_yield",
                node_id=node_id,
                target_id=job_id,
                reason="Owner voluntarily yielded queue position",
                details={
                    "qos": job.qos,
                    "yield_offset": yield_offset,
                    "applied_nice": updated_job.nice,
                    "new_queue_position": new_pos,
                },
                created_at=now,
            )
            logger.info(
                "Voluntary yield applied: job_id=%s node_id=%s user_id=%s qos=%s new_pos=%s",
                job_id,
                node_id,
                actor_user_id,
                job.qos,
                new_pos,
            )
            return VoluntaryYieldResponse(
                ok=True,
                node_id=node_id,
                job_id=job_id,
                undo=False,
                voluntary_yield_active=True,
                yield_offset=yield_offset,
                applied_nice=updated_job.nice,
                new_queue_position=new_pos,
                audit_id=audit_id,
                message=(
                    f"Thank you for stepping back on job #{job_id}. "
                    f"You can undo this anytime while the job remains pending."
                ),
            )

    # ------------------------------------------------------------------
    # Peer Queue Swap Preview & Creation
    # ------------------------------------------------------------------

    def preview_swap(
        self,
        actor_user_id: str,
        node_id: str,
        requester_job_id: str,
        target_job_id: str,
    ) -> SwapPreviewResponse:
        if self._config.get_node(node_id) is None:
            raise SwapNotFoundError(f"Unknown workstation: {node_id}")

        raw_jobs = self._list_jobs_or_raise(node_id)
        by_id = {j.job_id: j for j in raw_jobs}

        req_job = by_id.get(requester_job_id)
        if req_job is None:
            raise SwapNotFoundError(
                f"Requester job #{requester_job_id} not found on {node_id}"
            )
        tgt_job = by_id.get(target_job_id)
        if tgt_job is None:
            raise SwapNotFoundError(
                f"Target job #{target_job_id} not found on {node_id}"
            )

        req_owner = self._identity.resolve(node_id, req_job.local_username)
        if req_owner.user_id != actor_user_id:
            raise SwapForbiddenError(
                "Only the requester job's owner can preview or initiate a swap"
            )

        if requester_job_id == target_job_id:
            raise SwapValidationError("Cannot swap a job with itself.")

        tgt_owner = self._identity.resolve(node_id, tgt_job.local_username)
        if tgt_owner.user_id == actor_user_id:
            raise SwapValidationError(
                "Target job belongs to you; choose a teammate's job or use Voluntary Yield."
            )

        self._assert_transferable_pending_batch(req_job, label="Requester")

        if (req_job.gpu_count == 0) != (tgt_job.gpu_count == 0):
            raise SwapValidationError(
                f"Cannot swap between a CPU-only job and a GPU job "
                f"(#{req_job.job_id} has {req_job.gpu_count} GPU(s), #{tgt_job.job_id} has {tgt_job.gpu_count} GPU(s)). "
                f"CPU-only jobs support Step Back (Voluntary Yield), not cross-type GPU/CPU Peer Queue Swaps."
            )
        if req_job.gpu_count == 0:
            raise SwapValidationError(
                f"CPU-only job #{req_job.job_id} supports Step Back (Voluntary Yield) but not Peer Queue Swaps."
            )

        if tgt_job.reservation_name:
            raise SwapValidationError(
                f"Target job #{tgt_job.job_id} is attached to Exclusive Reservation "
                f"'{tgt_job.reservation_name}' and cannot participate in peer queue swaps."
            )
        if tgt_job.lease_id:
            raise SwapValidationError("Interactive leases cannot be transferred")
        if tgt_job.qos not in _TRANSFERABLE_QOS:
            raise SwapValidationError(
                f"Target job #{tgt_job.job_id} has qos='{tgt_job.qos}'. "
                f"Only non-reservation batch jobs (normal, long, priority) can participate "
                f"in peer queue swaps; dev interactive leases are excluded."
            )

        tgt_state = normalize_slurm_state(tgt_job.raw_state)
        pending_sorted = self._sort_pending_same_pool(raw_jobs, is_cpu_only=False)
        pos_by_id = {j.job_id: idx for idx, j in enumerate(pending_sorted)}
        req_idx = pos_by_id.get(requester_job_id)
        if req_idx is None:
            raise SwapConflictError(
                f"Requester job #{requester_job_id} must be actively pending in the workstation queue."
            )

        if tgt_state == "running":
            if not tgt_owner.is_mapped:
                raise SwapValidationError(
                    f"Target running job #{tgt_job.job_id} belongs to unmapped local account "
                    f"'{tgt_owner.display_name}' and cannot receive 1-to-1 handover cards."
                )
            remaining_minutes = tgt_job.walltime_limit_minutes - tgt_job.elapsed_minutes
            if remaining_minutes <= 0:
                raise SwapValidationError(
                    f"Target running job #{tgt_job.job_id} has no remaining walltime "
                    f"({tgt_job.elapsed_minutes}m elapsed of {tgt_job.walltime_limit_minutes}m limit)."
                )

            phase1_slice = pending_sorted[:req_idx]
            for inter_job in phase1_slice:
                if inter_job.reservation_name or inter_job.lease_id or inter_job.qos not in _TRANSFERABLE_QOS:
                    raise SwapValidationError(
                        f"Cannot swap past non-transferable job #{inter_job.job_id} "
                        f"(qos={inter_job.qos}, reservation={inter_job.reservation_name})."
                    )

            phase1_summaries = [
                self._to_job_summary(j, queue_position=pos_by_id[j.job_id] + 1)
                for j in phase1_slice
            ]
            phase1_owners: List[JobOwnerRef] = []
            seen_owners: set[str] = set()
            for summary in phase1_summaries:
                uid = summary.owner.user_id
                if uid == actor_user_id or uid in seen_owners:
                    continue
                seen_owners.add(uid)
                phase1_owners.append(summary.owner)

            all_owners = list(phase1_owners)
            if tgt_owner.user_id not in seen_owners:
                all_owners.append(tgt_owner)

            req_summary = self._to_job_summary(req_job, queue_position=req_idx + 1)
            tgt_summary = self._to_job_summary(tgt_job, queue_position=0)
            initial_stage: SwapStage = (
                "pending_peers" if phase1_owners else "running_owner"
            )
            comparison_summary = (
                f"Your job #{req_job.job_id}: {req_job.gpu_count} GPU · "
                f"{_format_minutes_short(req_job.walltime_limit_minutes)} walltime vs "
                f"Running #{tgt_job.job_id}: {tgt_job.gpu_count} GPU · "
                f"{_format_minutes_short(remaining_minutes)} remaining"
            )
            return SwapPreviewResponse(
                eligible=True,
                node_id=node_id,
                kind="running_handover",
                requester_job=req_summary,
                target_job=tgt_summary,
                bypassed_jobs=phase1_summaries,
                bypassed_owners=all_owners,
                consent_required_count=len(all_owners),
                requester_gpu_count=req_job.gpu_count,
                target_gpu_count=tgt_job.gpu_count,
                gpu_count_delta=req_job.gpu_count - tgt_job.gpu_count,
                requester_walltime_minutes=req_job.walltime_limit_minutes,
                target_walltime_minutes=tgt_job.walltime_limit_minutes,
                walltime_delta_minutes=(
                    req_job.walltime_limit_minutes - tgt_job.walltime_limit_minutes
                ),
                comparison_summary=comparison_summary,
                initial_stage=initial_stage,
                two_phase=bool(phase1_owners),
                phase1_bypassed_jobs=phase1_summaries,
                phase1_bypassed_owners=phase1_owners,
                running_target_owner=tgt_owner,
                target_remaining_minutes=remaining_minutes,
            )

        self._assert_transferable_pending_batch(tgt_job, label="Target")

        tgt_idx = pos_by_id.get(target_job_id)
        if tgt_idx is None:
            raise SwapConflictError(
                "Both jobs must be actively pending in the workstation queue."
            )
        if req_idx <= tgt_idx:
            raise SwapValidationError(
                f"Job #{requester_job_id} (position #{req_idx + 1}) is not behind "
                f"target job #{target_job_id} (position #{tgt_idx + 1})."
            )

        bypassed_slice = pending_sorted[tgt_idx:req_idx]
        for inter_job in bypassed_slice:
            if inter_job.reservation_name or inter_job.lease_id or inter_job.qos not in _TRANSFERABLE_QOS:
                raise SwapValidationError(
                    f"Cannot swap past non-transferable job #{inter_job.job_id} "
                    f"(qos={inter_job.qos}, reservation={inter_job.reservation_name})."
                )

        bypassed_summaries = [
            self._to_job_summary(j, queue_position=pos_by_id[j.job_id] + 1)
            for j in bypassed_slice
        ]
        bypassed_owners: List[JobOwnerRef] = []
        seen_owners = set()
        for summary in bypassed_summaries:
            uid = summary.owner.user_id
            if uid == actor_user_id or uid in seen_owners:
                continue
            seen_owners.add(uid)
            bypassed_owners.append(summary.owner)

        kind: SwapKind = "adjacent" if len(bypassed_slice) == 1 else "multihop"
        req_summary = self._to_job_summary(req_job, queue_position=req_idx + 1)
        tgt_summary = self._to_job_summary(tgt_job, queue_position=tgt_idx + 1)

        comparison_summary = (
            f"Your job #{req_job.job_id}: {req_job.gpu_count} GPU · "
            f"{_format_minutes_short(req_job.walltime_limit_minutes)} walltime vs "
            f"Target #{tgt_job.job_id}: {tgt_job.gpu_count} GPU · "
            f"{_format_minutes_short(tgt_job.walltime_limit_minutes)} walltime"
        )

        return SwapPreviewResponse(
            eligible=True,
            node_id=node_id,
            kind=kind,
            requester_job=req_summary,
            target_job=tgt_summary,
            bypassed_jobs=bypassed_summaries,
            bypassed_owners=bypassed_owners,
            consent_required_count=len(bypassed_owners),
            requester_gpu_count=req_job.gpu_count,
            target_gpu_count=tgt_job.gpu_count,
            gpu_count_delta=req_job.gpu_count - tgt_job.gpu_count,
            requester_walltime_minutes=req_job.walltime_limit_minutes,
            target_walltime_minutes=tgt_job.walltime_limit_minutes,
            walltime_delta_minutes=(
                req_job.walltime_limit_minutes - tgt_job.walltime_limit_minutes
            ),
            comparison_summary=comparison_summary,
            initial_stage="pending_peers",
            two_phase=False,
            phase1_bypassed_jobs=bypassed_summaries,
            phase1_bypassed_owners=bypassed_owners,
            running_target_owner=None,
            target_remaining_minutes=None,
        )

    def create_swap(
        self, actor_user_id: str, req: SwapCreateRequest
    ) -> SwapRequestView:
        now = _ensure_utc(self._clock())
        self.expire_stale_swaps(now=now)

        preview = self.preview_swap(
            actor_user_id,
            req.node_id,
            req.requester_job_id,
            req.target_job_id,
        )

        # Reject duplicate active pending request (and enforce single active running_handover per #0)
        for existing in self._store.list_swap_requests(status="pending"):
            if (
                existing.node_id == req.node_id
                and existing.requester_job_id == req.requester_job_id
                and existing.target_job_id == req.target_job_id
            ):
                raise SwapConflictError(
                    f"An active swap request ({existing.swap_id}) already exists for "
                    f"#{req.requester_job_id} -> #{req.target_job_id} on {req.node_id}."
                )
            if (
                preview.kind == "running_handover"
                and existing.kind == "running_handover"
                and existing.node_id == req.node_id
                and existing.target_job_id == req.target_job_id
            ):
                raise SwapConflictError(
                    f"Running job #{req.target_job_id} on {req.node_id} already has an active "
                    f"handover request ({existing.swap_id}). Wait for it to resolve before creating another."
                )

        reason_chip = (
            req.reason_chip.strip()
            if req.reason_chip and req.reason_chip.strip()
            else None
        )
        note = (
            " ".join(req.note.splitlines()).strip()
            if req.note and req.note.strip()
            else None
        )

        expires_at = now + timedelta(minutes=self._config.policy.swap_expiry_minutes)
        swap_id = f"swp_{secrets.token_hex(8)}"
        is_running_handover = preview.kind == "running_handover"
        stage: SwapStage = preview.initial_stage
        phase1_owners = preview.phase1_bypassed_owners
        consents: Dict[str, str] = {
            owner.user_id: "pending" for owner in phase1_owners
        }
        bypassed_payload = [
            job.model_dump(mode="json") for job in preview.phase1_bypassed_jobs
        ]
        bypassed_job_qoses = {
            j.job_id: j.qos for j in preview.phase1_bypassed_jobs
        }
        running_owner_uid = (
            preview.running_target_owner.user_id
            if preview.running_target_owner is not None
            else None
        )

        record = SwapRequestRecord(
            swap_id=swap_id,
            node_id=req.node_id,
            requester_user_id=actor_user_id,
            requester_job_id=req.requester_job_id,
            target_job_id=req.target_job_id,
            kind=preview.kind,
            reason_chip=reason_chip,
            note=note,
            bypassed_jobs=bypassed_payload,
            consents=consents,
            status="pending",
            created_at=now,
            expires_at=expires_at,
            resolved_at=None,
            requester_qos=preview.requester_job.qos,
            target_qos=preview.target_job.qos,
            bypassed_job_qoses=bypassed_job_qoses,
            stage=stage,
            running_target_owner_user_id=running_owner_uid,
            running_owner_decision="pending" if is_running_handover else None,
            phase2_started_at=now if stage == "running_owner" else None,
            requeued_job_id=None,
        )
        self._store.create_swap_request(record)

        requester_name = preview.requester_job.owner.display_name
        reason_line = f" Reason: {reason_chip}." if reason_chip else ""
        note_line = f" Note: {note}" if note else ""

        if stage == "pending_peers":
            bypassed_names = ", ".join(o.display_name for o in phase1_owners)
            target_owner_name = preview.target_job.owner.display_name
            for owner in phase1_owners:
                affected_own_jobs = [
                    {
                        "job_id": j.job_id,
                        "current_position": j.queue_position,
                        "projected_position": j.queue_position + 1,
                    }
                    for j in preview.phase1_bypassed_jobs
                    if j.owner.user_id == owner.user_id
                ]
                affected_text = ", ".join(
                    f"#{item['job_id']} (#{item['current_position']} → #{item['projected_position']})"
                    for item in affected_own_jobs
                )
                affected_line = (
                    f" Your affected job(s): {affected_text}."
                    if affected_text
                    else ""
                )
                target_desc = (
                    f"running job #{req.target_job_id} ({target_owner_name})"
                    if is_running_handover
                    else f"queued job #{req.target_job_id} ({target_owner_name})"
                )
                if is_running_handover:
                    title = (
                        f"Queue swap request on {req.node_id} "
                        f"(#{req.requester_job_id} → running #{req.target_job_id})"
                    )
                    scope_text = (
                        f"Phase 1 of 2: requires consent from queued peer(s) ({bypassed_names}) "
                        f"before asking running job #{req.target_job_id}'s owner to yield & re-queue."
                    )
                elif preview.kind == "multihop":
                    title = (
                        f"Multi-hop queue swap request on {req.node_id} "
                        f"(#{req.requester_job_id} ahead of #{req.target_job_id})"
                    )
                    scope_text = (
                        f"This multi-hop swap bypasses {len(preview.phase1_bypassed_jobs)} job(s) "
                        f"and requires unanimous consent from: {bypassed_names}."
                    )
                else:
                    title = (
                        f"Peer queue swap request on {req.node_id} "
                        f"(#{req.requester_job_id} ↔ #{req.target_job_id})"
                    )
                    scope_text = "This 1-to-1 swap applies immediately if you agree."

                body = (
                    f"{requester_name} asks to move job #{req.requester_job_id} "
                    f"({preview.requester_gpu_count} GPU, "
                    f"{_format_minutes_short(preview.requester_walltime_minutes)}) "
                    f"ahead of {target_desc} "
                    f"({preview.target_gpu_count} GPU, "
                    f"{_format_minutes_short(preview.target_walltime_minutes)}) on {req.node_id}."
                    f"{affected_line} {scope_text}{reason_line}{note_line} "
                    f"Expires in {self._config.policy.swap_expiry_minutes}m."
                )

                self._notifications.send_private_notification(
                    recipient_user_id=owner.user_id,
                    category="swap_request",
                    title=title,
                    body=body,
                    deep_link="/inbox",
                    action_type="swap_respond",
                    action_payload={
                        "swap_id": swap_id,
                        "node_id": req.node_id,
                        "kind": preview.kind,
                        "stage": "pending_peers",
                        "target_is_running": is_running_handover,
                        "requester_user_id": actor_user_id,
                        "requester_display_name": requester_name,
                        "requester_job_id": req.requester_job_id,
                        "target_job_id": req.target_job_id,
                        "requester_gpu_count": preview.requester_gpu_count,
                        "target_gpu_count": preview.target_gpu_count,
                        "requester_walltime_minutes": preview.requester_walltime_minutes,
                        "target_walltime_minutes": preview.target_walltime_minutes,
                        "reason_chip": reason_chip,
                        "note": note,
                        "affected_own_jobs": affected_own_jobs,
                        "bypassed_owners": [
                            o.model_dump(mode="json") for o in phase1_owners
                        ],
                        "expires_at": expires_at.isoformat(),
                        "available_actions": ["agree", "not_now"],
                    },
                )
        else:
            # Direct Phase 2 (#1 -> #0): notify running job owner immediately
            self._send_phase2_handover_card(
                record,
                req_job=preview.requester_job,
                tgt_job=preview.target_job,
                remaining_minutes=preview.target_remaining_minutes or 0,
                phase1_owners=[],
                expires_at=expires_at,
            )

        logger.info(
            "Swap created: swap_id=%s kind=%s stage=%s node_id=%s user_id=%s requester_job_id=%s target_job_id=%s qos=%s",
            swap_id,
            preview.kind,
            record.stage,
            req.node_id,
            actor_user_id,
            req.requester_job_id,
            req.target_job_id,
            preview.requester_job.qos,
        )
        return self._to_swap_view(
            record,
            requester_job=preview.requester_job,
            target_job=preview.target_job,
        )

    # ------------------------------------------------------------------
    # Respond, Re-validate, Apply, Decline, Abort & Expire
    # ------------------------------------------------------------------

    def _notify_progress(self, rec: SwapRequestRecord) -> None:
        phase_two = rec.stage == "running_owner"
        event = "swap_phase2_started" if phase_two else "swap_progress"
        agreed = sum(value == "agree" for value in rec.consents.values())
        total = len(rec.consents)
        self._notifications.send_private_notification(
            recipient_user_id=rec.requester_user_id,
            category="swap_update",
            title=f"Swap request #{rec.requester_job_id} on {rec.node_id}",
            body=(
                "All queued peers agreed. Waiting for the running job owner."
                if phase_two else f"{agreed}/{total} queued peers agreed. Waiting for the others."
            ),
            deep_link="/inbox",
            action_type=event,
            action_payload={
                "swap_id": rec.swap_id, "node_id": rec.node_id, "event": event,
                "status": "pending", "stage": rec.stage, "agreed": agreed, "total": total,
            },
        )

    def respond_to_swap(
        self,
        actor_user_id: str,
        swap_id: str,
        decision: SwapDecision,
        *,
        checkpoint_confirmed: bool = False,
        work_dir: Optional[str] = None,
        script_path: Optional[str] = None,
        command: Optional[str] = None,
        source: str = "web",
    ) -> SwapRequestView:
        now = _ensure_utc(self._clock())
        self.expire_stale_swaps(now=now)

        initial_rec = self._store.get_swap_request(swap_id)
        if initial_rec is None:
            raise SwapNotFoundError(f"Swap request '{swap_id}' not found")

        with self._swap_lock:
            current_rec = self._store.get_swap_request(swap_id)
            if current_rec is None:
                raise SwapNotFoundError(f"Swap request '{swap_id}' not found")
            if current_rec.status != "pending":
                raise SwapConflictError(
                    f"Swap request '{swap_id}' is already {current_rec.status}"
                )

            # Branch 2: Phase 2 running-job handover response
            if current_rec.stage == "running_owner":
                return self._respond_phase2_handover(
                    actor_user_id=actor_user_id,
                    rec=current_rec,
                    decision=decision,
                    checkpoint_confirmed=checkpoint_confirmed,
                    work_dir=work_dir,
                    script_path=script_path,
                    command=command,
                    source=source,
                    now=now,
                )

            # Branch 1: Phase 1 pending peers (adjacent, multihop, or running_handover Phase 1)
            if actor_user_id not in current_rec.consents:
                raise SwapForbiddenError(
                    "You are not a required consenter on this swap request"
                )
            if decision == "yield_requeue":
                raise SwapValidationError(
                    "Phase 1 pending peers can only respond with 'agree' or 'not_now'."
                )

            rec, outcome = self._store.record_swap_consent(
                swap_id,
                actor_user_id=actor_user_id,
                decision=decision,
                now=now,
            )
            if outcome == "not_found" or rec is None:
                raise SwapNotFoundError(f"Swap request '{swap_id}' not found")
            if outcome == "not_consenter":
                raise SwapForbiddenError(
                    "You are not a required consenter on this swap request"
                )
            if outcome == "not_pending":
                raise SwapConflictError(
                    f"Swap request '{swap_id}' is already {rec.status}"
                )
            if outcome == "conflict":
                raise SwapConflictError(
                    "You have already recorded a different decision for this swap request"
                )

            updated_consents = dict(rec.consents)
            actor_name = self._display_name_for(actor_user_id)

            if decision == "not_now":
                self._mark_swap_notifications_acted(swap_id, rec=rec, now=now)
                self._notifications.send_private_notification(
                    recipient_user_id=rec.requester_user_id,
                    category="swap_update",
                    title=f"Swap request #{rec.requester_job_id} declined",
                    body=(
                        f"{actor_name} is not able to swap right now for job "
                        f"#{rec.requester_job_id} on {rec.node_id}. Queue order is unchanged."
                    ),
                    deep_link="/inbox",
                    action_type="swap_declined",
                    action_payload={
                        "swap_id": swap_id,
                        "node_id": rec.node_id,
                        "event": "swap_declined",
                        "status": "declined",
                        "declined_by": actor_user_id,
                    },
                )
                audit_id = f"aud_{secrets.token_hex(8)}"
                self._store.append_audit_log(
                    audit_id=audit_id,
                    actor_user_id=actor_user_id,
                    action="peer_swap_declined",
                    node_id=rec.node_id,
                    target_id=swap_id,
                    reason="Peer selected Not now",
                    details={
                        "requester_job_id": rec.requester_job_id,
                        "target_job_id": rec.target_job_id,
                        "stage": "pending_peers",
                        "consents": updated_consents,
                    },
                    created_at=now,
                )
                logger.info(
                    "Swap declined: swap_id=%s node_id=%s user_id=%s requester_job_id=%s target_job_id=%s",
                    swap_id,
                    rec.node_id,
                    actor_user_id,
                    rec.requester_job_id,
                    rec.target_job_id,
                )
                return self._to_swap_view(rec, audit_id=audit_id)

            # decision == "agree"
            if not all(state == "agree" for state in updated_consents.values()):
                self._mark_swap_notifications_acted(
                    swap_id, recipient_user_id=actor_user_id, rec=rec, now=now
                )
                if current_rec.consents[actor_user_id] == "pending":
                    self._notify_progress(rec)
                return self._to_swap_view(rec)

            # Running-handover Phase 1 unanimous -> validate and advance to Phase 2 (#0 owner)
            if rec.kind == "running_handover":
                validation_ok, abort_reason, raw_jobs = (
                    self._revalidate_running_handover(rec)
                )
                if not validation_ok:
                    aborted_rec = self._store.update_swap_request(
                        swap_id,
                        consents=updated_consents,
                        status="aborted",
                        resolved_at=now,
                        expected_status="pending",
                    )
                    assert aborted_rec is not None
                    self._store.mark_swap_notifications_status(
                        swap_id, new_status="dismissed", now=now
                    )
                    participants = [rec.requester_user_id] + [
                        uid
                        for uid in rec.consents.keys()
                        if uid != rec.requester_user_id
                    ]
                    for participant in dict.fromkeys(participants):
                        self._notifications.send_private_notification(
                            recipient_user_id=participant,
                            category="swap_update",
                            title=(
                                f"Swap #{rec.requester_job_id} → #{rec.target_job_id} aborted safely"
                            ),
                            body=(
                                f"Queue state on {rec.node_id} changed before Phase 1 consent "
                                f"completed ({abort_reason}). The handover was safely aborted "
                                f"without disturbing running job #{rec.target_job_id}."
                            ),
                            deep_link="/inbox",
                            action_type="swap_aborted",
                            action_payload={
                                "swap_id": swap_id,
                                "node_id": rec.node_id,
                                "event": "swap_aborted",
                                "status": "aborted",
                                "reason": abort_reason,
                            },
                        )
                    audit_id = f"aud_{secrets.token_hex(8)}"
                    self._store.append_audit_log(
                        audit_id=audit_id,
                        actor_user_id=actor_user_id,
                        action="peer_swap_aborted",
                        node_id=rec.node_id,
                        target_id=swap_id,
                        reason=abort_reason,
                        details={
                            "requester_job_id": rec.requester_job_id,
                            "target_job_id": rec.target_job_id,
                            "stage": "pending_peers",
                            "consents": updated_consents,
                        },
                        created_at=now,
                    )
                    return self._to_swap_view(aborted_rec, audit_id=audit_id)

                new_expires_at = now + timedelta(
                    minutes=self._config.policy.swap_expiry_minutes
                )
                phase2_rec = self._store.update_swap_request(
                    swap_id,
                    consents=updated_consents,
                    status="pending",
                    expected_status="pending",
                    stage="running_owner",
                    expires_at=new_expires_at,
                    running_owner_decision="pending",
                    phase2_started_at=now,
                )
                assert phase2_rec is not None
                self._store.mark_swap_notifications_status(
                    swap_id,
                    new_status="acted",
                    action_types=["swap_respond"],
                    now=now,
                )

                by_id = {j.job_id: j for j in raw_jobs}
                pending_sorted = self._sort_pending_same_pool(
                    raw_jobs, is_cpu_only=False
                )
                pos_by_id = {j.job_id: idx for idx, j in enumerate(pending_sorted)}
                req_raw = by_id[rec.requester_job_id]
                tgt_raw = by_id[rec.target_job_id]
                req_summary = self._to_job_summary(
                    req_raw, queue_position=pos_by_id[req_raw.job_id] + 1
                )
                tgt_summary = self._to_job_summary(tgt_raw, queue_position=0)
                remaining_minutes = max(
                    1, tgt_raw.walltime_limit_minutes - tgt_raw.elapsed_minutes
                )
                phase1_owners = self._extract_bypassed_owners(phase2_rec)
                self._send_phase2_handover_card(
                    phase2_rec,
                    req_job=req_summary,
                    tgt_job=tgt_summary,
                    remaining_minutes=remaining_minutes,
                    phase1_owners=phase1_owners,
                    expires_at=new_expires_at,
                )
                self._notify_progress(phase2_rec)

                audit_id = f"aud_{secrets.token_hex(8)}"
                self._store.append_audit_log(
                    audit_id=audit_id,
                    actor_user_id=actor_user_id,
                    action="peer_swap_phase2_started",
                    node_id=rec.node_id,
                    target_id=swap_id,
                    reason="All Phase 1 queued peers agreed; routed handover card to running job owner",
                    details={
                        "requester_job_id": rec.requester_job_id,
                        "target_job_id": rec.target_job_id,
                        "running_target_owner": rec.running_target_owner_user_id,
                        "consents": updated_consents,
                        "expires_at": new_expires_at.isoformat(),
                    },
                    created_at=now,
                )
                return self._to_swap_view(
                    phase2_rec,
                    requester_job=req_summary,
                    target_job=tgt_summary,
                    audit_id=audit_id,
                )

            # Pending-to-pending swap: all required owners have agreed -> run pre-apply re-validation!
            validation_ok, abort_reason, raw_jobs = self._revalidate_before_apply(rec)
            if not validation_ok:
                aborted_rec = self._store.update_swap_request(
                    swap_id,
                    consents=updated_consents,
                    status="aborted",
                    resolved_at=now,
                    expected_status="pending",
                )
                assert aborted_rec is not None
                self._mark_swap_notifications_acted(
                    swap_id, rec=aborted_rec, now=now
                )

                participants = [rec.requester_user_id] + [
                    uid for uid in rec.consents.keys() if uid != rec.requester_user_id
                ]
                for participant in dict.fromkeys(participants):
                    self._notifications.send_private_notification(
                        recipient_user_id=participant,
                        category="swap_update",
                        title=f"Swap #{rec.requester_job_id} ↔ #{rec.target_job_id} aborted safely",
                        body=(
                            f"Queue state on {rec.node_id} changed before unanimous consent "
                            f"completed ({abort_reason}). The swap was safely aborted and no "
                            f"queue priorities were modified."
                        ),
                        deep_link="/inbox",
                        action_type="swap_aborted",
                        action_payload={
                            "swap_id": swap_id,
                            "node_id": rec.node_id,
                            "event": "swap_aborted",
                            "status": "aborted",
                            "reason": abort_reason,
                        },
                    )

                audit_id = f"aud_{secrets.token_hex(8)}"
                self._store.append_audit_log(
                    audit_id=audit_id,
                    actor_user_id=actor_user_id,
                    action="peer_swap_aborted",
                    node_id=rec.node_id,
                    target_id=swap_id,
                    reason=abort_reason,
                    details={
                        "requester_job_id": rec.requester_job_id,
                        "target_job_id": rec.target_job_id,
                        "consents": updated_consents,
                    },
                    created_at=now,
                )
                return self._to_swap_view(aborted_rec, audit_id=audit_id)

            # Valid unanimous consent -> clear prior yield_overrides & yield_resume_overrides, solve offsets, reconcile Nice
            pending_sorted = self._sort_pending_same_pool(raw_jobs, is_cpu_only=False)
            pos_by_id = {j.job_id: idx for idx, j in enumerate(pending_sorted)}
            req_idx = pos_by_id[rec.requester_job_id]
            tgt_idx = pos_by_id[rec.target_job_id]
            bypassed_slice = pending_sorted[tgt_idx:req_idx]
            trailing_jobs = pending_sorted[req_idx + 1 :]
            bypassed_ids = [b.job_id for b in bypassed_slice]
            trailing_ids = [t.job_id for t in trailing_jobs]

            by_id = {j.job_id: j for j in raw_jobs}
            req_job = by_id[rec.requester_job_id]

            self._store.set_yield_override(
                node_id=rec.node_id,
                job_id=rec.requester_job_id,
                owner_user_id=rec.requester_user_id,
                yield_offset=0,
                active=False,
                updated_at=now,
            )
            self._store.deactivate_yield_resume_override(
                rec.node_id, rec.requester_job_id, updated_at=now
            )
            for b_job in bypassed_slice:
                self._store.deactivate_yield_resume_override(
                    rec.node_id, b_job.job_id, updated_at=now
                )

            ordered_owners = self._extract_bypassed_owners(rec)
            consent_tag = _format_consent_tag(ordered_owners)
            self._set_fake_job_flags(
                rec.node_id,
                rec.requester_job_id,
                voluntary_yield_active=False,
                swap_consent_tag=consent_tag,
            )

            swap_offset = 0
            bypassed_offsets: Dict[str, int] = {}

            for _attempt in range(3):
                req_fs_nice = (
                    self._get_fairshare_nice(rec.requester_user_id, now)
                    if req_job.qos in _FAIRSHARE_QOS
                    else 0
                )
                req_resume_offset = 0
                req_base_prio = req_job.priority + req_job.nice
                highest_bypassed_prio = max(
                    (j.priority for j in bypassed_slice), default=0
                )

                desired_target_nice = req_base_prio - (highest_bypassed_prio + 50)
                min_b_nice = 0
                if highest_bypassed_prio <= 1:
                    min_b_nice = min(
                        (j.nice for j in bypassed_slice if j.priority <= 1),
                        default=0,
                    )
                    desired_target_nice = min(desired_target_nice, min_b_nice - 50)
                desired_target_nice = max(
                    _MIN_NICE, min(_MAX_NICE, desired_target_nice)
                )

                path1_ok = (
                    (req_base_prio - desired_target_nice > highest_bypassed_prio)
                    if highest_bypassed_prio > 1
                    else (desired_target_nice < min_b_nice)
                )

                used_path2 = False
                cascade_ids: List[str] = []
                unpushed_ids: List[str] = []
                effective_floor = 0
                req_effective_prio = max(1, req_base_prio - _MIN_NICE)

                if path1_ok:
                    swap_offset = desired_target_nice - req_fs_nice - req_resume_offset
                    self._store.set_swap_applied_offset(
                        node_id=rec.node_id,
                        job_id=rec.requester_job_id,
                        swap_offset=swap_offset,
                        consent_tag=consent_tag,
                        updated_at=now,
                    )
                else:
                    used_path2 = True
                    max_fs = (
                        self._config.policy.fairshare_max_nice_offset
                        if req_job.qos in _FAIRSHARE_QOS
                        else 0
                    )
                    swap_offset = _MIN_NICE - max_fs - req_resume_offset
                    self._store.set_swap_applied_offset(
                        node_id=rec.node_id,
                        job_id=rec.requester_job_id,
                        swap_offset=swap_offset,
                        consent_tag=consent_tag,
                        updated_at=now,
                    )

                    to_push = [
                        b
                        for b in bypassed_slice
                        if (-b.priority, b.nice) <= (-req_effective_prio, _MIN_NICE)
                        or (b.priority == req_effective_prio and b.nice < _MAX_NICE)
                    ]
                    to_push_ids = {b.job_id for b in to_push}
                    unpushed_bypassed = [
                        b for b in bypassed_slice if b.job_id not in to_push_ids
                    ]
                    floor_prio = max(
                        (j.priority for j in unpushed_bypassed + trailing_jobs),
                        default=0,
                    )
                    trailing_floor = max(
                        (j.priority for j in trailing_jobs), default=0
                    )

                    if req_effective_prio - floor_prio >= len(to_push) + 1:
                        cascade = to_push
                        effective_floor = floor_prio
                    else:
                        cascade = [
                            b
                            for b in bypassed_slice
                            if b.job_id in to_push_ids
                            or b.priority
                            >= req_effective_prio - 50 - len(bypassed_slice)
                        ]
                        effective_floor = trailing_floor

                    cascade_id_set = {b.job_id for b in cascade}
                    cascade_ids = [b.job_id for b in cascade]
                    unpushed_ids = [
                        b.job_id
                        for b in bypassed_slice
                        if b.job_id not in cascade_id_set
                    ]

                    gap = max(1, req_effective_prio - effective_floor)
                    top_margin = (
                        max(1, min(50, gap - len(cascade)))
                        if gap > len(cascade)
                        else 1
                    )

                    for idx, b_job in enumerate(cascade):
                        desired_b_prio = max(1, req_effective_prio - top_margin - idx)
                        if effective_floor > 0 and gap > len(cascade):
                            desired_b_prio = max(desired_b_prio, effective_floor + 1)
                        b_base_prio = b_job.priority + b_job.nice
                        b_desired_total_nice = min(
                            _MAX_NICE,
                            max(b_job.nice, b_base_prio - desired_b_prio),
                        )
                        b_owner_id = self._identity.resolve(
                            rec.node_id, b_job.local_username
                        ).user_id
                        b_fs_nice = (
                            self._get_fairshare_nice(b_owner_id, now)
                            if b_job.qos in _FAIRSHARE_QOS
                            else 0
                        )
                        b_yield_rec = self._store.get_yield_override(
                            rec.node_id, b_job.job_id
                        )
                        b_yield_offset = (
                            b_yield_rec.yield_offset
                            if b_yield_rec is not None and b_yield_rec.active
                            else 0
                        )
                        b_resume_offset = 0
                        b_swap_offset = (
                            b_desired_total_nice
                            - b_fs_nice
                            - b_yield_offset
                            - b_resume_offset
                        )
                        existing_b_swap = self._store.get_swap_applied_offset(
                            rec.node_id, b_job.job_id
                        )
                        existing_b_tag = (
                            existing_b_swap.consent_tag if existing_b_swap else None
                        )
                        self._store.set_swap_applied_offset(
                            node_id=rec.node_id,
                            job_id=b_job.job_id,
                            swap_offset=b_swap_offset,
                            consent_tag=existing_b_tag,
                            updated_at=now,
                        )
                        bypassed_offsets[b_job.job_id] = b_swap_offset

                self._nice_reconciler.reconcile_node(rec.node_id, now=now)

                try:
                    raw_jobs = self._slurm.list_jobs(rec.node_id)
                except AdapterError:
                    break
                by_id = {j.job_id: j for j in raw_jobs}
                if rec.requester_job_id not in by_id:
                    break
                req_job = by_id[rec.requester_job_id]
                bypassed_slice = sorted(
                    [by_id[bid] for bid in bypassed_ids if bid in by_id],
                    key=lambda j: (-j.priority, j.nice, j.submitted_at, j.job_id),
                )
                trailing_jobs = [
                    by_id[tid] for tid in trailing_ids if tid in by_id
                ]

                strict_ahead = all(
                    (
                        req_job.priority > b.priority
                        if req_job.priority > 1 and b.nice < _MAX_NICE
                        else (-req_job.priority, req_job.nice)
                        < (-b.priority, b.nice)
                    )
                    for b in bypassed_slice
                )
                cascade_ok = True
                if used_path2 and cascade_ids:
                    cascade_jobs = [
                        by_id[cid] for cid in cascade_ids if cid in by_id
                    ]
                    unpushed_and_trailing = [
                        by_id[jid]
                        for jid in (unpushed_ids + trailing_ids)
                        if jid in by_id
                    ]
                    if (
                        unpushed_and_trailing
                        and effective_floor < req_effective_prio - len(cascade_ids)
                    ):
                        for c_job in cascade_jobs:
                            if any(
                                (-c_job.priority, c_job.nice)
                                > (-u_job.priority, u_job.nice)
                                for u_job in unpushed_and_trailing
                            ):
                                cascade_ok = False
                                break
                    all_at_bounds = req_job.nice == _MIN_NICE and all(
                        c_job.nice == _MAX_NICE for c_job in cascade_jobs
                    )
                else:
                    all_at_bounds = (
                        req_job.nice == _MIN_NICE and not bypassed_slice
                    )

                if (strict_ahead and cascade_ok) or all_at_bounds:
                    break

            applied_rec = self._store.update_swap_request(
                swap_id,
                consents=updated_consents,
                status="applied",
                resolved_at=now,
                expected_status="pending",
            )
            assert applied_rec is not None
            self._mark_swap_notifications_acted(swap_id, rec=applied_rec, now=now)

            self._notifications.send_private_notification(
                recipient_user_id=rec.requester_user_id,
                category="swap_update",
                title=f"Peer swap applied for job #{rec.requester_job_id}",
                body=(
                    f"Job #{rec.requester_job_id} on {rec.node_id} has been moved ahead "
                    f"of #{rec.target_job_id} ({consent_tag})."
                ),
                deep_link="/inbox",
                action_type="swap_applied",
                action_payload={
                    "swap_id": swap_id,
                    "node_id": rec.node_id,
                    "event": "swap_applied",
                    "status": "applied",
                    "consent_tag": consent_tag,
                },
            )

            audit_id = f"aud_{secrets.token_hex(8)}"
            self._store.append_audit_log(
                audit_id=audit_id,
                actor_user_id=actor_user_id,
                action="peer_swap_applied",
                node_id=rec.node_id,
                target_id=swap_id,
                reason=rec.reason_chip,
                details={
                    "requester_user_id": rec.requester_user_id,
                    "requester_job_id": rec.requester_job_id,
                    "target_job_id": rec.target_job_id,
                    "requester_qos": rec.requester_qos,
                    "target_qos": rec.target_qos,
                    "kind": rec.kind,
                    "swap_offset": swap_offset,
                    "bypassed_offsets": bypassed_offsets,
                    "consent_tag": consent_tag,
                    "consents": updated_consents,
                },
                created_at=now,
            )
            logger.info(
                "Swap applied: swap_id=%s kind=%s node_id=%s user_id=%s requester_job_id=%s target_job_id=%s qos=%s",
                swap_id,
                rec.kind,
                rec.node_id,
                actor_user_id,
                rec.requester_job_id,
                rec.target_job_id,
                rec.requester_qos,
            )
            return self._to_swap_view(
                applied_rec, consent_tag=consent_tag, audit_id=audit_id
            )

    def list_swaps(self, actor_user_id: str) -> SwapListResponse:
        now = _ensure_utc(self._clock())
        self.expire_stale_swaps(now=now)
        all_swaps = self._store.list_swap_requests()
        involved = [
            rec
            for rec in all_swaps
            if rec.requester_user_id == actor_user_id
            or actor_user_id in rec.consents
            or (
                rec.running_target_owner_user_id == actor_user_id
                and rec.stage == "running_owner"
            )
        ]
        views: List[SwapRequestView] = []
        for rec in involved:
            consent_tag: Optional[str] = None
            if rec.status == "applied":
                offset_rec = self._store.get_swap_applied_offset(
                    rec.node_id, rec.requester_job_id
                )
                consent_tag = (
                    offset_rec.consent_tag
                    if offset_rec and offset_rec.consent_tag
                    else _format_consent_tag(self._extract_bypassed_owners(rec))
                )
            views.append(self._to_swap_view(rec, consent_tag=consent_tag))
        return SwapListResponse(swaps=views, generated_at=now)

    def expire_stale_swaps(self, now: Optional[datetime] = None) -> int:
        current = _ensure_utc(now or self._clock())
        with self._swap_lock:
            pending = self._store.list_swap_requests(status="pending")
            expired_count = 0
            for rec in pending:
                if _ensure_utc(rec.expires_at) > current:
                    continue
                updated = self._store.update_swap_request(
                    rec.swap_id,
                    consents=dict(rec.consents),
                    status="expired",
                    resolved_at=current,
                    expected_status="pending",
                )
                if updated is None:
                    continue
                self._store.mark_swap_notifications_status(
                    rec.swap_id, new_status="dismissed", now=current
                )
                notify_uids = [rec.requester_user_id]
                if rec.kind == "running_handover" and rec.stage == "running_owner":
                    notify_uids.extend(rec.consents.keys())
                for uid in dict.fromkeys(notify_uids):
                    if rec.kind == "running_handover":
                        exp_title = f"Handover request #{rec.requester_job_id} expired"
                        if rec.stage == "running_owner":
                            exp_body = (
                                f"Running-job handover request (#{rec.requester_job_id} → "
                                f"#{rec.target_job_id} on {rec.node_id}) expired after "
                                f"{self._config.policy.swap_expiry_minutes} minutes waiting for "
                                f"the running job owner's handover response."
                            )
                        else:
                            exp_body = (
                                f"Running-job handover request (#{rec.requester_job_id} → "
                                f"#{rec.target_job_id} on {rec.node_id}) expired after "
                                f"{self._config.policy.swap_expiry_minutes} minutes without "
                                f"completing Phase 1 peer consent."
                            )
                    else:
                        exp_title = f"Swap request #{rec.requester_job_id} expired"
                        exp_body = (
                            f"Peer swap request (#{rec.requester_job_id} ↔ "
                            f"#{rec.target_job_id} on {rec.node_id}) expired after "
                            f"{self._config.policy.swap_expiry_minutes} minutes without full consent."
                        )
                    self._notifications.send_private_notification(
                        recipient_user_id=uid,
                        category="swap_update",
                        title=exp_title,
                        body=exp_body,
                        deep_link="/inbox",
                        action_type="swap_expired",
                        action_payload={
                            "swap_id": rec.swap_id,
                            "node_id": rec.node_id,
                            "event": "swap_expired",
                            "status": "expired",
                            "stage": rec.stage,
                        },
                    )
                self._store.append_audit_log(
                    audit_id=f"aud_{secrets.token_hex(8)}",
                    actor_user_id="system",
                    action="peer_swap_expired",
                    node_id=rec.node_id,
                    target_id=rec.swap_id,
                    reason="Swap request exceeded expiry window",
                    details={
                        "requester_job_id": rec.requester_job_id,
                        "target_job_id": rec.target_job_id,
                        "stage": rec.stage,
                    },
                    created_at=current,
                )
                expired_count += 1
            return expired_count

    # ------------------------------------------------------------------
    # Unified Two-Phase Running-Job Handover (D-009)
    # ------------------------------------------------------------------

    def preview_swap_handover(
        self,
        actor_user_id: str,
        swap_id: str,
        *,
        source: str = "web",
    ) -> SwapHandoverPreviewResponse:
        now = _ensure_utc(self._clock())
        self.expire_stale_swaps(now=now)

        rec = self._store.get_swap_request(swap_id)
        if rec is None:
            raise SwapNotFoundError(f"Swap request '{swap_id}' not found")
        if actor_user_id != rec.running_target_owner_user_id:
            raise SwapForbiddenError(
                "Only the running job's owner can preview or execute Phase 2 handover."
            )
        if rec.kind != "running_handover":
            raise SwapValidationError(
                f"Swap request '{swap_id}' is not a running-job handover."
            )
        if rec.status != "pending":
            raise SwapConflictError(
                f"Swap request '{swap_id}' is already {rec.status}"
            )
        if rec.stage != "running_owner":
            raise SwapConflictError(
                "Swap request is still waiting for Phase 1 queued peer consent."
            )

        validation_ok, abort_reason, raw_jobs = self._revalidate_running_handover(rec)
        by_id = {j.job_id: j for j in raw_jobs}
        job_a = by_id.get(rec.target_job_id)
        job_k = by_id.get(rec.requester_job_id)
        if not validation_ok or job_a is None or job_k is None:
            raise SwapConflictError(
                abort_reason or "Involved jobs are no longer eligible for handover."
            )

        pending_sorted = self._sort_pending_same_pool(raw_jobs, is_cpu_only=False)
        pos_by_id = {j.job_id: idx for idx, j in enumerate(pending_sorted)}
        req_pos = pos_by_id.get(job_k.job_id, 0) + 1
        req_summary = self._to_job_summary(job_k, queue_position=req_pos)
        remaining_minutes = max(
            1, job_a.walltime_limit_minutes - job_a.elapsed_minutes
        )

        existing_tpl = self._store.get_job_template_by_last_job(
            rec.node_id, job_a.job_id, actor_user_id
        )
        if existing_tpl is not None:
            work_dir = existing_tpl.work_dir
            script_path = existing_tpl.script_path
            command = existing_tpl.command
        else:
            work_dir = job_a.work_dir
            script_path = job_a.script_path
            command = job_a.command

        recoverable = bool(work_dir and (script_path or command))
        work_dir_exists = False
        script_path_exists = False
        paths_valid = False
        path_error: Optional[str] = None

        if recoverable:
            try:
                work_dir_exists = bool(
                    self._slurm.validate_path(
                        rec.node_id, job_a.local_username, work_dir or ""
                    )
                )
                script_path_exists = (
                    bool(
                        self._slurm.validate_path(
                            rec.node_id, job_a.local_username, script_path
                        )
                    )
                    if script_path
                    else True
                )
            except (NodeUnreachableError, NodePrivilegeError) as exc:
                raise SwapUnavailableError(str(exc)) from exc
            except AdapterError as exc:
                path_error = str(exc)
            else:
                paths_valid = work_dir_exists and script_path_exists
                if not work_dir_exists:
                    path_error = (
                        f"Working directory '{work_dir}' does not exist or is not accessible "
                        f"to '{job_a.local_username}' on {rec.node_id}."
                    )
                elif not script_path_exists:
                    path_error = (
                        f"Script path '{script_path}' does not exist or is not accessible "
                        f"to '{job_a.local_username}' on {rec.node_id}."
                    )
        else:
            path_error = (
                "No saved launch template found; provide work_dir and command or "
                "script_path before yielding and re-queuing."
            )

        blocker_message: Optional[str] = None
        if source in {"web", "agent"} and not self._config.policy.allow_web_submit:
            blocker_message = (
                "Web and Agent job submission is disabled by policy (allow_web_submit=False). "
                "Use `labrack swap --respond` from the CLI to yield and re-queue."
            )

        return SwapHandoverPreviewResponse(
            eligible=bool(paths_valid and blocker_message is None),
            swap_id=rec.swap_id,
            node_id=rec.node_id,
            original_job_id=job_a.job_id,
            requester_job=req_summary,
            requester_owner=req_summary.owner,
            qos=job_a.qos,
            original_walltime_minutes=job_a.walltime_limit_minutes,
            elapsed_minutes=job_a.elapsed_minutes,
            remaining_walltime_minutes=remaining_minutes,
            recoverable=recoverable,
            work_dir=work_dir,
            script_path=script_path,
            command=command,
            work_dir_exists=work_dir_exists,
            script_path_exists=script_path_exists,
            paths_valid=paths_valid,
            path_error=path_error,
            expires_at=rec.expires_at,
            blocker_message=blocker_message,
        )

    def _send_phase2_handover_card(
        self,
        rec: SwapRequestRecord,
        *,
        req_job: SwapJobSummary,
        tgt_job: SwapJobSummary,
        remaining_minutes: int,
        phase1_owners: List[JobOwnerRef],
        expires_at: datetime,
    ) -> None:
        if not rec.running_target_owner_user_id:
            return
        requester_name = req_job.owner.display_name
        reason_line = f" Reason: {rec.reason_chip}." if rec.reason_chip else ""
        note_line = f" Note: {rec.note}" if rec.note else ""
        phase1_line = (
            f" Queued peer(s) ({', '.join(o.display_name for o in phase1_owners)}) "
            f"have already agreed."
            if phase1_owners
            else ""
        )
        title = (
            f"Running-job handover request on {rec.node_id} "
            f"(#{rec.requester_job_id} → your running #{rec.target_job_id})"
        )
        body = (
            f"{requester_name} asks to move queued job #{rec.requester_job_id} "
            f"({req_job.gpu_count} GPU, {_format_minutes_short(req_job.walltime_limit_minutes)}) "
            f"ahead of your running job #{rec.target_job_id} "
            f"({tgt_job.gpu_count} GPU, {_format_minutes_short(remaining_minutes)} remaining) "
            f"on {rec.node_id}.{phase1_line}{reason_line}{note_line} "
            f"Save your checkpoint and choose 'Yield & Re-queue' to resume next with locked "
            f"remaining walltime, or choose 'Not now' to keep running unchanged. "
            f"Expires in {self._config.policy.swap_expiry_minutes}m."
        )
        self._notifications.send_private_notification(
            recipient_user_id=rec.running_target_owner_user_id,
            category="swap_request",
            title=title,
            body=body,
            deep_link="/inbox",
            action_type="swap_handover",
            action_payload={
                "swap_id": rec.swap_id,
                "node_id": rec.node_id,
                "kind": "running_handover",
                "stage": "running_owner",
                "requester_user_id": rec.requester_user_id,
                "requester_display_name": requester_name,
                "requester_job_id": rec.requester_job_id,
                "target_job_id": rec.target_job_id,
                "requester_gpu_count": req_job.gpu_count,
                "target_gpu_count": tgt_job.gpu_count,
                "requester_walltime_minutes": req_job.walltime_limit_minutes,
                "target_walltime_minutes": tgt_job.walltime_limit_minutes,
                "target_remaining_minutes": remaining_minutes,
                "reason_chip": rec.reason_chip,
                "note": rec.note,
                "phase1_owners": [
                    o.model_dump(mode="json") for o in phase1_owners
                ],
                "expires_at": expires_at.isoformat(),
                "available_actions": ["yield_requeue", "not_now"],
            },
        )

    def _revalidate_running_handover(
        self, rec: SwapRequestRecord
    ) -> Tuple[bool, str, List[RawSlurmJob]]:
        try:
            raw_jobs = self._slurm.list_jobs(rec.node_id)
        except AdapterError as exc:
            return False, f"workstation scheduler unavailable: {exc}", []

        by_id = {j.job_id: j for j in raw_jobs}
        job_a = by_id.get(rec.target_job_id)
        if job_a is None:
            return False, f"running job #{rec.target_job_id} is no longer active", raw_jobs
        state_a = normalize_slurm_state(job_a.raw_state)
        if state_a != "running":
            return False, f"target job #{rec.target_job_id} is now {state_a}", raw_jobs
        if job_a.reservation_name:
            return (
                False,
                f"running job #{rec.target_job_id} is bound to reservation '{job_a.reservation_name}'",
                raw_jobs,
            )
        if job_a.lease_id or job_a.qos not in _TRANSFERABLE_QOS or job_a.qos != rec.target_qos:
            return (
                False,
                f"running job #{rec.target_job_id} changed QOS from '{rec.target_qos}' to '{job_a.qos}'",
                raw_jobs,
            )
        if job_a.walltime_limit_minutes - job_a.elapsed_minutes <= 0:
            return (
                False,
                f"running job #{rec.target_job_id} has no remaining walltime",
                raw_jobs,
            )

        job_k = by_id.get(rec.requester_job_id)
        if job_k is None:
            return False, f"requester job #{rec.requester_job_id} left the queue", raw_jobs
        state_k = normalize_slurm_state(job_k.raw_state)
        if state_k != "pending":
            return False, f"requester job #{rec.requester_job_id} is now {state_k}", raw_jobs
        if job_k.reservation_name:
            return (
                False,
                f"requester job #{rec.requester_job_id} is bound to reservation '{job_k.reservation_name}'",
                raw_jobs,
            )
        if job_k.lease_id or job_k.qos not in _TRANSFERABLE_QOS or job_k.qos != rec.requester_qos:
            return (
                False,
                f"requester job #{rec.requester_job_id} changed QOS from '{rec.requester_qos}' to '{job_k.qos}'",
                raw_jobs,
            )

        pending_sorted = self._sort_pending_same_pool(raw_jobs, is_cpu_only=False)
        pos_by_id = {j.job_id: idx for idx, j in enumerate(pending_sorted)}
        req_idx = pos_by_id.get(rec.requester_job_id)
        if req_idx is None:
            return False, f"requester job #{rec.requester_job_id} is no longer pending", raw_jobs

        known_bypassed_ids: set[str] = set()
        for b in rec.bypassed_jobs:
            bid = str(b.get("job_id") or "")
            if not bid:
                continue
            known_bypassed_ids.add(bid)
            b_job = by_id.get(bid)
            if b_job is None:
                return False, f"bypassed job #{bid} left the queue", raw_jobs
            b_state = normalize_slurm_state(b_job.raw_state)
            if b_state != "pending":
                return False, f"bypassed job #{bid} is now {b_state}", raw_jobs
            if b_job.reservation_name or b_job.lease_id or b_job.qos not in _TRANSFERABLE_QOS:
                return (
                    False,
                    f"bypassed job #{bid} is no longer transferable",
                    raw_jobs,
                )
            expected_qos = rec.bypassed_job_qoses.get(bid, b_job.qos)
            if b_job.qos != expected_qos:
                return (
                    False,
                    f"bypassed job #{bid} changed QOS from '{expected_qos}' to '{b_job.qos}'",
                    raw_jobs,
                )
            b_idx = pos_by_id.get(bid)
            if b_idx is None or req_idx <= b_idx:
                return (
                    False,
                    f"requester job #{rec.requester_job_id} is no longer behind job #{bid}",
                    raw_jobs,
                )

        for inter_job in pending_sorted[:req_idx]:
            if inter_job.reservation_name or inter_job.lease_id or inter_job.qos not in _TRANSFERABLE_QOS:
                return (
                    False,
                    f"non-transferable job #{inter_job.job_id} sits ahead of #{rec.requester_job_id}",
                    raw_jobs,
                )
            inter_owner = self._identity.resolve(
                rec.node_id, inter_job.local_username
            ).user_id
            if (
                inter_job.job_id not in known_bypassed_ids
                and inter_owner != rec.requester_user_id
            ):
                return (
                    False,
                    f"new queued job #{inter_job.job_id} entered ahead of #{rec.requester_job_id}",
                    raw_jobs,
                )

        return True, "", raw_jobs

    def _apply_pending_slice_swap(
        self,
        rec: SwapRequestRecord,
        raw_jobs: List[RawSlurmJob],
        bypassed_slice: List[RawSlurmJob],
        trailing_jobs: List[RawSlurmJob],
        consent_tag: str,
        now: datetime,
    ) -> Tuple[int, Dict[str, int]]:
        """Apply signed Nice swap_offsets moving rec.requester_job_id ahead of bypassed_slice."""
        by_id = {j.job_id: j for j in raw_jobs}
        req_job = by_id[rec.requester_job_id]
        bypassed_ids = [b.job_id for b in bypassed_slice]
        trailing_ids = [t.job_id for t in trailing_jobs]

        self._store.set_yield_override(
            node_id=rec.node_id,
            job_id=rec.requester_job_id,
            owner_user_id=rec.requester_user_id,
            yield_offset=0,
            active=False,
            updated_at=now,
        )
        self._store.deactivate_yield_resume_override(
            rec.node_id, rec.requester_job_id, updated_at=now
        )
        for b_job in bypassed_slice:
            self._store.deactivate_yield_resume_override(
                rec.node_id, b_job.job_id, updated_at=now
            )

        self._set_fake_job_flags(
            rec.node_id,
            rec.requester_job_id,
            voluntary_yield_active=False,
            swap_consent_tag=consent_tag,
        )

        swap_offset = 0
        bypassed_offsets: Dict[str, int] = {}

        for _attempt in range(3):
            req_fs_nice = (
                self._get_fairshare_nice(rec.requester_user_id, now)
                if req_job.qos in _FAIRSHARE_QOS
                else 0
            )
            req_base_prio = req_job.priority + req_job.nice
            highest_bypassed_prio = max(
                (j.priority for j in bypassed_slice), default=0
            )

            desired_target_nice = req_base_prio - (highest_bypassed_prio + 50)
            min_b_nice = 0
            if highest_bypassed_prio <= 1:
                min_b_nice = min(
                    (j.nice for j in bypassed_slice if j.priority <= 1),
                    default=0,
                )
                desired_target_nice = min(desired_target_nice, min_b_nice - 50)
            desired_target_nice = max(
                _MIN_NICE, min(_MAX_NICE, desired_target_nice)
            )

            path1_ok = (
                (req_base_prio - desired_target_nice > highest_bypassed_prio)
                if highest_bypassed_prio > 1
                else (desired_target_nice < min_b_nice)
            )

            used_path2 = False
            cascade_ids: List[str] = []
            unpushed_ids: List[str] = []
            effective_floor = 0
            req_effective_prio = max(1, req_base_prio - _MIN_NICE)

            if path1_ok:
                swap_offset = desired_target_nice - req_fs_nice
                self._store.set_swap_applied_offset(
                    node_id=rec.node_id,
                    job_id=rec.requester_job_id,
                    swap_offset=swap_offset,
                    consent_tag=consent_tag,
                    updated_at=now,
                )
            else:
                used_path2 = True
                max_fs = (
                    self._config.policy.fairshare_max_nice_offset
                    if req_job.qos in _FAIRSHARE_QOS
                    else 0
                )
                swap_offset = _MIN_NICE - max_fs
                self._store.set_swap_applied_offset(
                    node_id=rec.node_id,
                    job_id=rec.requester_job_id,
                    swap_offset=swap_offset,
                    consent_tag=consent_tag,
                    updated_at=now,
                )

                to_push = [
                    b
                    for b in bypassed_slice
                    if (-b.priority, b.nice) <= (-req_effective_prio, _MIN_NICE)
                    or (b.priority == req_effective_prio and b.nice < _MAX_NICE)
                ]
                to_push_ids = {b.job_id for b in to_push}
                unpushed_bypassed = [
                    b for b in bypassed_slice if b.job_id not in to_push_ids
                ]
                floor_prio = max(
                    (j.priority for j in unpushed_bypassed + trailing_jobs),
                    default=0,
                )
                trailing_floor = max(
                    (j.priority for j in trailing_jobs), default=0
                )

                if req_effective_prio - floor_prio >= len(to_push) + 1:
                    cascade = to_push
                    effective_floor = floor_prio
                else:
                    cascade = [
                        b
                        for b in bypassed_slice
                        if b.job_id in to_push_ids
                        or b.priority
                        >= req_effective_prio - 50 - len(bypassed_slice)
                    ]
                    effective_floor = trailing_floor

                cascade_id_set = {b.job_id for b in cascade}
                cascade_ids = [b.job_id for b in cascade]
                unpushed_ids = [
                    b.job_id
                    for b in bypassed_slice
                    if b.job_id not in cascade_id_set
                ]

                gap = max(1, req_effective_prio - effective_floor)
                top_margin = (
                    max(1, min(50, gap - len(cascade)))
                    if gap > len(cascade)
                    else 1
                )

                for idx, b_job in enumerate(cascade):
                    desired_b_prio = max(1, req_effective_prio - top_margin - idx)
                    if effective_floor > 0 and gap > len(cascade):
                        desired_b_prio = max(desired_b_prio, effective_floor + 1)
                    b_base_prio = b_job.priority + b_job.nice
                    b_desired_total_nice = min(
                        _MAX_NICE,
                        max(b_job.nice, b_base_prio - desired_b_prio),
                    )
                    b_owner_id = self._identity.resolve(
                        rec.node_id, b_job.local_username
                    ).user_id
                    b_fs_nice = (
                        self._get_fairshare_nice(b_owner_id, now)
                        if b_job.qos in _FAIRSHARE_QOS
                        else 0
                    )
                    b_yield_rec = self._store.get_yield_override(
                        rec.node_id, b_job.job_id
                    )
                    b_yield_off = (
                        b_yield_rec.yield_offset
                        if b_yield_rec and b_yield_rec.active
                        else 0
                    )
                    b_swap_off = b_desired_total_nice - b_fs_nice - b_yield_off
                    bypassed_offsets[b_job.job_id] = b_swap_off
                    existing_b_swap = self._store.get_swap_applied_offset(
                        rec.node_id, b_job.job_id
                    )
                    self._store.set_swap_applied_offset(
                        node_id=rec.node_id,
                        job_id=b_job.job_id,
                        swap_offset=b_swap_off,
                        consent_tag=(
                            existing_b_swap.consent_tag
                            if existing_b_swap is not None
                            else None
                        ),
                        updated_at=now,
                    )

            self._nice_reconciler.reconcile_node(rec.node_id, now=now)

            refreshed_jobs = self._list_jobs_or_raise(rec.node_id)
            by_id = {j.job_id: j for j in refreshed_jobs}
            if rec.requester_job_id not in by_id:
                break
            req_job = by_id[rec.requester_job_id]
            bypassed_slice = [by_id[bid] for bid in bypassed_ids if bid in by_id]
            trailing_jobs = [by_id[tid] for tid in trailing_ids if tid in by_id]

            strict_ahead = all(
                ((-req_job.priority, req_job.nice) < (-b.priority, b.nice))
                for b in bypassed_slice
            )
            cascade_ok = True
            if used_path2 and cascade_ids:
                cascade_jobs = [by_id[cid] for cid in cascade_ids if cid in by_id]
                unpushed_and_trailing = [
                    by_id[jid]
                    for jid in (unpushed_ids + trailing_ids)
                    if jid in by_id
                ]
                if (
                    unpushed_and_trailing
                    and effective_floor < req_effective_prio - len(cascade_ids)
                ):
                    for c_job in cascade_jobs:
                        if any(
                            (-c_job.priority, c_job.nice)
                            > (-u_job.priority, u_job.nice)
                            for u_job in unpushed_and_trailing
                        ):
                            cascade_ok = False
                            break
                all_at_bounds = req_job.nice == _MIN_NICE and all(
                    c_job.nice == _MAX_NICE for c_job in cascade_jobs
                )
            else:
                all_at_bounds = req_job.nice == _MIN_NICE and not bypassed_slice

            if (strict_ahead and cascade_ok) or all_at_bounds:
                break

        return swap_offset, bypassed_offsets

    def _respond_phase2_handover(
        self,
        *,
        actor_user_id: str,
        rec: SwapRequestRecord,
        decision: SwapDecision,
        checkpoint_confirmed: bool,
        work_dir: Optional[str],
        script_path: Optional[str],
        command: Optional[str],
        source: str,
        now: datetime,
    ) -> SwapRequestView:
        if actor_user_id != rec.running_target_owner_user_id:
            raise SwapForbiddenError(
                "Only the running job's owner can respond to Phase 2 handover."
            )
        if decision == "agree":
            raise SwapValidationError(
                "Phase 2 running-job handover requires 'yield_requeue' or 'not_now'."
            )

        actor_name = self._display_name_for(actor_user_id)
        swap_id = rec.swap_id
        node_id = rec.node_id

        if decision == "not_now":
            declined_rec = self._store.update_swap_request(
                swap_id,
                consents=dict(rec.consents),
                status="declined",
                resolved_at=now,
                expected_status="pending",
                running_owner_decision="not_now",
            )
            assert declined_rec is not None
            self._store.mark_swap_notifications_status(
                swap_id, new_status="acted", now=now
            )
            notify_uids = [rec.requester_user_id] + list(rec.consents.keys())
            for uid in dict.fromkeys(notify_uids):
                self._notifications.send_private_notification(
                    recipient_user_id=uid,
                    category="swap_update",
                    title=f"Running-job handover #{rec.requester_job_id} declined",
                    body=(
                        f"{actor_name} is not able to yield running job #{rec.target_job_id} "
                        f"right now on {node_id}. Queue order is unchanged."
                    ),
                    deep_link="/inbox",
                    action_type="swap_declined",
                    action_payload={
                        "swap_id": swap_id,
                        "node_id": node_id,
                        "event": "swap_declined",
                        "status": "declined",
                        "stage": "running_owner",
                        "declined_by": actor_user_id,
                    },
                )
            audit_id = f"aud_{secrets.token_hex(8)}"
            self._store.append_audit_log(
                audit_id=audit_id,
                actor_user_id=actor_user_id,
                action="peer_swap_declined",
                node_id=node_id,
                target_id=swap_id,
                reason="Running job owner selected Not now",
                details={
                    "requester_job_id": rec.requester_job_id,
                    "target_job_id": rec.target_job_id,
                    "stage": "running_owner",
                    "consents": dict(rec.consents),
                },
                created_at=now,
            )
            return self._to_swap_view(declined_rec, audit_id=audit_id)

        # decision == "yield_requeue"
        if checkpoint_confirmed is not True:
            raise SwapValidationError(
                "Explicit checkpoint confirmation (checkpoint_confirmed=true) is required "
                "before yielding and re-queueing a running job."
            )
        if source in {"web", "agent"} and not self._config.policy.allow_web_submit:
            raise SwapForbiddenError(
                "Web and Agent job submission is disabled by policy (allow_web_submit=False). "
                "Use `labrack swap --respond` from the CLI to yield and re-queue."
            )

        validation_ok, abort_reason, raw_jobs = self._revalidate_running_handover(rec)
        if not validation_ok:
            aborted_rec = self._store.update_swap_request(
                swap_id,
                consents=dict(rec.consents),
                status="aborted",
                resolved_at=now,
                expected_status="pending",
            )
            assert aborted_rec is not None
            self._store.mark_swap_notifications_status(
                swap_id, new_status="dismissed", now=now
            )
            participants = [rec.requester_user_id, actor_user_id] + list(
                rec.consents.keys()
            )
            live_target = next(
                (j for j in raw_jobs if j.job_id == rec.target_job_id), None
            )
            if (
                live_target is not None
                and normalize_slurm_state(live_target.raw_state) == "running"
            ):
                target_note = (
                    f"Running job #{rec.target_job_id} remains running untouched."
                )
            else:
                target_note = (
                    "No new cancellation was performed by this aborted handover."
                )
            for participant in dict.fromkeys(participants):
                self._notifications.send_private_notification(
                    recipient_user_id=participant,
                    category="swap_update",
                    title=f"Handover #{rec.requester_job_id} → #{rec.target_job_id} aborted safely",
                    body=(
                        f"Queue or job state on {node_id} changed before handover executed "
                        f"({abort_reason}). {target_note}"
                    ),
                    deep_link="/inbox",
                    action_type="swap_aborted",
                    action_payload={
                        "swap_id": swap_id,
                        "node_id": node_id,
                        "event": "swap_aborted",
                        "status": "aborted",
                        "stage": "running_owner",
                        "reason": abort_reason,
                    },
                )
            self._store.append_audit_log(
                audit_id=f"aud_{secrets.token_hex(8)}",
                actor_user_id=actor_user_id,
                action="peer_swap_aborted",
                node_id=node_id,
                target_id=swap_id,
                reason=abort_reason,
                details={
                    "requester_job_id": rec.requester_job_id,
                    "target_job_id": rec.target_job_id,
                    "stage": "running_owner",
                },
                created_at=now,
            )
            raise SwapConflictError(abort_reason)

        by_id = {j.job_id: j for j in raw_jobs}
        job_a = by_id[rec.target_job_id]
        job_b = by_id[rec.requester_job_id]
        owner_a = self._identity.resolve(node_id, job_a.local_username)
        owner_b = self._identity.resolve(node_id, job_b.local_username)
        remaining_minutes = job_a.walltime_limit_minutes - job_a.elapsed_minutes

        existing_tpl = self._store.get_job_template_by_last_job(
            node_id, job_a.job_id, actor_user_id
        )
        if existing_tpl is not None:
            base_work_dir = existing_tpl.work_dir
            base_script_path = existing_tpl.script_path
            base_command = existing_tpl.command
            partition = existing_tpl.partition or job_a.partition
            min_vram_gb = existing_tpl.min_vram_gb
        else:
            base_work_dir = job_a.work_dir
            base_script_path = job_a.script_path
            base_command = job_a.command
            partition = job_a.partition
            min_vram_gb = None

        cleaned_work_dir = work_dir.strip() if work_dir and work_dir.strip() else None
        cleaned_script = (
            script_path.strip() if script_path and script_path.strip() else None
        )
        cleaned_cmd = command.strip() if command and command.strip() else None

        final_work_dir = (
            cleaned_work_dir if cleaned_work_dir is not None else base_work_dir
        )
        if cleaned_cmd is not None and cleaned_script is None:
            final_command: Optional[str] = cleaned_cmd
            final_script_path: Optional[str] = None
        elif cleaned_script is not None and cleaned_cmd is None:
            final_script_path = cleaned_script
            final_command = None
        elif cleaned_script is not None and cleaned_cmd is not None:
            final_script_path = cleaned_script
            final_command = cleaned_cmd
        else:
            final_script_path = base_script_path
            final_command = base_command

        if not final_work_dir or (not final_script_path and not final_command):
            raise SwapValidationError(
                f"Job #{job_a.job_id} requires a non-empty work_dir and either command or "
                f"script_path for safe re-queueing."
            )

        try:
            work_dir_exists = bool(
                self._slurm.validate_path(node_id, job_a.local_username, final_work_dir)
            )
            script_path_exists = (
                bool(
                    self._slurm.validate_path(
                        node_id, job_a.local_username, final_script_path
                    )
                )
                if final_script_path
                else True
            )
        except (NodeUnreachableError, NodePrivilegeError) as exc:
            raise SwapUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise SwapValidationError(str(exc)) from exc

        if not work_dir_exists:
            raise SwapValidationError(
                f"Working directory '{final_work_dir}' does not exist or is not accessible "
                f"to '{job_a.local_username}' on {node_id}."
            )
        if not script_path_exists:
            raise SwapValidationError(
                f"Script path '{final_script_path}' does not exist or is not accessible "
                f"to '{job_a.local_username}' on {node_id}."
            )

        # Persist final launch template BEFORE cancelling #0 so recovery is guaranteed on failure
        saved_tpl = JobTemplateRecord(
            template_id=(
                existing_tpl.template_id
                if existing_tpl is not None
                else f"tpl_{secrets.token_hex(8)}"
            ),
            owner_user_id=actor_user_id,
            node_id=node_id,
            local_username=job_a.local_username,
            last_job_id=job_a.job_id,
            qos=job_a.qos,
            gpu_count=job_a.gpu_count,
            cpus=job_a.cpus,
            mem_gb=job_a.mem_gb,
            walltime_minutes=(
                existing_tpl.walltime_minutes
                if existing_tpl is not None
                else remaining_minutes
            ),
            work_dir=final_work_dir,
            script_path=final_script_path,
            command=final_command,
            reservation_name=None,
            partition=partition,
            min_vram_gb=min_vram_gb,
            created_at=(
                existing_tpl.created_at if existing_tpl is not None else now
            ),
            updated_at=now,
        )
        self._store.upsert_job_template(saved_tpl)

        # Atomic Step 1: Snapshot offsets/overrides, then advance #k to queue head #1 if Phase-1 peers exist
        pending_sorted = self._sort_pending_same_pool(raw_jobs, is_cpu_only=False)
        pos_by_id = {j.job_id: idx for idx, j in enumerate(pending_sorted)}
        req_idx = pos_by_id[job_b.job_id]
        phase1_slice = pending_sorted[:req_idx]
        trailing_jobs = pending_sorted[req_idx + 1 :]
        phase1_owners = self._extract_bypassed_owners(rec)
        consent_tag: Optional[str] = None
        rollback_snapshots: Dict[str, Dict[str, Any]] = {}
        if phase1_slice:
            for snap_job in [job_b] + list(phase1_slice):
                rollback_snapshots[snap_job.job_id] = {
                    "swap": self._store.get_swap_applied_offset(
                        node_id, snap_job.job_id
                    ),
                    "yield": self._store.get_yield_override(
                        node_id, snap_job.job_id
                    ),
                    "resume": self._store.get_yield_resume_override(
                        node_id, snap_job.job_id
                    ),
                    "fake_yield_active": snap_job.voluntary_yield_active,
                    "fake_consent_tag": snap_job.swap_consent_tag,
                }
            consent_tag = _format_consent_tag(phase1_owners)
            self._apply_pending_slice_swap(
                rec, raw_jobs, phase1_slice, trailing_jobs, consent_tag, now
            )

        def _rollback_step1_and_abort_on_cancel_failure(err_msg: str) -> None:
            for snap_jid, snap in rollback_snapshots.items():
                prev_swap = snap["swap"]
                if prev_swap is not None:
                    self._store.set_swap_applied_offset(
                        node_id=node_id,
                        job_id=snap_jid,
                        swap_offset=prev_swap.swap_offset,
                        consent_tag=prev_swap.consent_tag,
                        updated_at=now,
                    )
                else:
                    self._store.delete_swap_applied_offset(node_id, snap_jid)

                prev_yield = snap["yield"]
                if prev_yield is not None:
                    self._store.set_yield_override(
                        node_id=node_id,
                        job_id=snap_jid,
                        owner_user_id=prev_yield.owner_user_id,
                        yield_offset=prev_yield.yield_offset,
                        active=prev_yield.active,
                        updated_at=now,
                    )
                else:
                    self._store.delete_yield_override(node_id, snap_jid)

                prev_resume = snap["resume"]
                if prev_resume is not None:
                    self._store.upsert_yield_resume_override(
                        node_id=node_id,
                        job_id=snap_jid,
                        original_job_id=prev_resume.original_job_id,
                        owner_user_id=prev_resume.owner_user_id,
                        after_job_id=prev_resume.after_job_id,
                        yield_resume_offset=prev_resume.yield_resume_offset,
                        remaining_walltime_minutes=prev_resume.remaining_walltime_minutes,
                        active=prev_resume.active,
                        created_at=prev_resume.created_at,
                        updated_at=now,
                    )
                else:
                    self._store.delete_yield_resume_override(node_id, snap_jid)

                self._set_fake_job_flags(
                    node_id,
                    snap_jid,
                    voluntary_yield_active=snap["fake_yield_active"],
                    swap_consent_tag=snap["fake_consent_tag"],
                )

            if rollback_snapshots:
                try:
                    self._nice_reconciler.reconcile_node(node_id, now=now)
                except Exception:
                    pass

            self._store.update_swap_request(
                swap_id,
                consents=dict(rec.consents),
                status="aborted",
                resolved_at=now,
                expected_status="pending",
            )
            self._store.mark_swap_notifications_status(
                swap_id, new_status="dismissed", now=now
            )
            participants = [rec.requester_user_id, actor_user_id] + list(
                rec.consents.keys()
            )
            for participant in dict.fromkeys(participants):
                try:
                    self._notifications.send_private_notification(
                        recipient_user_id=participant,
                        category="swap_update",
                        title=f"Handover #{rec.requester_job_id} → #{rec.target_job_id} aborted",
                        body=(
                            f"Failed to cancel running job #{job_a.job_id} on {node_id} "
                            f"({err_msg}). Queue order has been restored and running job "
                            f"#{job_a.job_id} remains untouched."
                        ),
                        deep_link="/inbox",
                        action_type="swap_aborted",
                        action_payload={
                            "swap_id": swap_id,
                            "node_id": node_id,
                            "event": "swap_aborted",
                            "status": "aborted",
                            "stage": "running_owner",
                            "reason": f"cancel_failed: {err_msg}",
                        },
                    )
                except Exception:
                    pass
            self._store.append_audit_log(
                audit_id=f"aud_{secrets.token_hex(8)}",
                actor_user_id=actor_user_id,
                action="peer_swap_aborted",
                node_id=node_id,
                target_id=swap_id,
                reason=f"cancel_failed: {err_msg}",
                details={
                    "requester_job_id": rec.requester_job_id,
                    "target_job_id": rec.target_job_id,
                    "stage": "running_owner",
                    "rolled_back_jobs": list(rollback_snapshots.keys()),
                },
                created_at=now,
            )

        def _abort_after_cancel_submit_failure(err_msg: str) -> None:
            self._record_submit_failure_audit(
                actor_user_id=actor_user_id,
                node_id=node_id,
                job_a=job_a,
                target_job_id=job_b.job_id,
                remaining_minutes=remaining_minutes,
                error=err_msg,
                now=now,
            )
            self._store.update_swap_request(
                swap_id,
                consents=dict(rec.consents),
                status="aborted",
                resolved_at=now,
                expected_status="pending",
            )
            self._store.mark_swap_notifications_status(
                swap_id, new_status="dismissed", now=now
            )
            participants = [actor_user_id, rec.requester_user_id] + list(
                rec.consents.keys()
            )
            for participant in dict.fromkeys(participants):
                try:
                    self._notifications.send_private_notification(
                        recipient_user_id=participant,
                        category="swap_update",
                        title=(
                            f"Handover #{rec.requester_job_id} → #{rec.target_job_id}: "
                            f"re-queue failed after cancel"
                        ),
                        body=(
                            f"Running job #{job_a.job_id} on {node_id} was cancelled, "
                            f"but re-queue submission failed ({err_msg}). "
                            f"The launch template for #{job_a.job_id} is preserved in "
                            f"My Jobs -> Job History for recovery."
                        ),
                        deep_link="/inbox",
                        action_type="swap_aborted",
                        action_payload={
                            "swap_id": swap_id,
                            "node_id": node_id,
                            "event": "swap_aborted",
                            "status": "aborted",
                            "stage": "running_owner",
                            "reason": f"requeue_failed: {err_msg}",
                            "original_job_cancelled": True,
                        },
                    )
                except Exception:
                    pass

        # Atomic Step 2: Cancel running job #0
        try:
            self._slurm.cancel_job(node_id, job_a.job_id)
        except NodeUnreachableError as exc:
            _rollback_step1_and_abort_on_cancel_failure(str(exc))
            raise SwapUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            _rollback_step1_and_abort_on_cancel_failure(str(exc))
            raise SwapBadGatewayError(
                f"Failed to cancel running job #{job_a.job_id} on {node_id}: {exc}"
            ) from exc

        # Atomic Step 3: Re-submit #0' with locked remaining walltime and dependency=after:<k>
        target_dep = f"after:{job_b.job_id}"
        submission = RawJobSubmission(
            node_id=node_id,
            local_username=job_a.local_username,
            partition=partition,
            qos=job_a.qos,
            gpu_count=job_a.gpu_count,
            cpus=job_a.cpus,
            mem_gb=job_a.mem_gb,
            min_vram_gb=min_vram_gb,
            walltime_limit_minutes=remaining_minutes,
            work_dir=final_work_dir,
            script_path=final_script_path,
            command=final_command,
            reservation_name=None,
            dependency=target_dep,
        )
        used_after_job_id: Optional[str] = job_b.job_id
        new_job: Optional[RawSlurmJob] = None
        try:
            new_job = self._slurm.submit_job(submission)
        except NodeUnreachableError as exc:
            _abort_after_cancel_submit_failure(str(exc))
            raise SwapUnavailableError(
                f"Workstation {node_id} became unreachable after cancelling #{job_a.job_id}. "
                f"Your launch template is preserved in My Jobs -> Job History for recovery. ({exc})"
            ) from exc
        except AdapterError as exc:
            err_lower = str(exc).lower()
            if "dependency" in err_lower or "invalid job id" in err_lower:
                used_after_job_id = None
                retry_submission = submission.model_copy(
                    update={"dependency": None}
                )
                try:
                    new_job = self._slurm.submit_job(retry_submission)
                except NodeUnreachableError as retry_exc:
                    _abort_after_cancel_submit_failure(str(retry_exc))
                    raise SwapUnavailableError(
                        f"Workstation {node_id} became unreachable while retrying re-queue after cancelling #{job_a.job_id}. "
                        f"Your launch template is preserved in My Jobs -> Job History for recovery. ({retry_exc})"
                    ) from retry_exc
                except AdapterError as retry_exc:
                    _abort_after_cancel_submit_failure(str(retry_exc))
                    raise SwapBadGatewayError(
                        f"Re-queue submission failed after cancelling #{job_a.job_id}: {retry_exc}. "
                        f"Your launch template is preserved in My Jobs -> Job History for recovery."
                    ) from retry_exc
            else:
                _abort_after_cancel_submit_failure(str(exc))
                raise SwapBadGatewayError(
                    f"Re-queue submission failed after cancelling #{job_a.job_id}: {exc}. "
                    f"Your launch template is preserved in My Jobs -> Job History for recovery."
                ) from exc

        assert new_job is not None

        # Atomic Step 4: Persist YieldResumeRecord, link JobTemplateRecord to new_job, reconcile Nice
        self._store.upsert_yield_resume_override(
            node_id=node_id,
            job_id=new_job.job_id,
            original_job_id=job_a.job_id,
            owner_user_id=actor_user_id,
            after_job_id=used_after_job_id,
            yield_resume_offset=0,
            remaining_walltime_minutes=remaining_minutes,
            active=True,
            created_at=now,
            updated_at=now,
        )
        self._store.upsert_job_template(
            JobTemplateRecord(
                template_id=saved_tpl.template_id,
                owner_user_id=saved_tpl.owner_user_id,
                node_id=saved_tpl.node_id,
                local_username=saved_tpl.local_username,
                last_job_id=new_job.job_id,
                qos=saved_tpl.qos,
                gpu_count=saved_tpl.gpu_count,
                cpus=saved_tpl.cpus,
                mem_gb=saved_tpl.mem_gb,
                walltime_minutes=saved_tpl.walltime_minutes,
                work_dir=saved_tpl.work_dir,
                script_path=saved_tpl.script_path,
                command=saved_tpl.command,
                reservation_name=saved_tpl.reservation_name,
                partition=saved_tpl.partition,
                min_vram_gb=saved_tpl.min_vram_gb,
                created_at=saved_tpl.created_at,
                updated_at=now,
            )
        )

        self._nice_reconciler.reconcile_node(node_id, now=now)
        refreshed_jobs = self._list_jobs_or_raise(node_id)
        updated_pending = self._sort_pending_same_pool(
            refreshed_jobs, is_cpu_only=False
        )
        refreshed_new_job = next(
            (j for j in refreshed_jobs if j.job_id == new_job.job_id),
            new_job,
        )
        new_pos = self._queue_position(updated_pending, new_job.job_id)
        resume_rec = self._store.get_yield_resume_override(node_id, new_job.job_id)
        final_offset = (
            resume_rec.yield_resume_offset if resume_rec is not None else 0
        )
        final_dependency = refreshed_new_job.dependency

        # Atomic Step 5: Mark swap applied, grey out Inbox card, notify 1-to-1, audit log
        applied_rec = self._store.update_swap_request(
            swap_id,
            consents=dict(rec.consents),
            status="applied",
            resolved_at=now,
            expected_status="pending",
            running_owner_decision="yielded_requeued",
            requeued_job_id=new_job.job_id,
        )
        assert applied_rec is not None
        self._store.mark_swap_notifications_status(
            swap_id, new_status="acted", now=now
        )

        notify_uids = [owner_b.user_id] + [
            uid for uid in rec.consents.keys() if uid != owner_b.user_id
        ]
        for uid in dict.fromkeys(notify_uids):
            try:
                self._notifications.send_private_notification(
                    recipient_user_id=uid,
                    category="swap_update",
                    title=(
                        f"{owner_a.display_name} yielded job #{job_a.job_id} on {node_id} "
                        f"for job #{job_b.job_id}"
                    ),
                    body=(
                        f"{owner_a.display_name} saved a checkpoint and yielded running job "
                        f"#{job_a.job_id} on {node_id} so queued job #{job_b.job_id} "
                        f"can start next. Re-queued job #{new_job.job_id} is set to resume "
                        f"with {_format_minutes_short(remaining_minutes)} remaining walltime "
                        f"after #{job_b.job_id} starts."
                    ),
                    deep_link=f"/nodes/{node_id}",
                    action_type="yield_requeue_handover",
                    action_payload={
                        "swap_id": swap_id,
                        "node_id": node_id,
                        "original_job_id": job_a.job_id,
                        "new_job_id": new_job.job_id,
                        "target_job_id": job_b.job_id,
                        "remaining_walltime_minutes": remaining_minutes,
                    },
                )
            except Exception:
                pass

        audit_id = f"aud_{secrets.token_hex(8)}"
        self._store.append_audit_log(
            audit_id=audit_id,
            actor_user_id=actor_user_id,
            action="yield_and_requeue",
            node_id=node_id,
            target_id=new_job.job_id,
            reason="Owner yielded running job via Phase 2 Inbox handover",
            details={
                "swap_id": swap_id,
                "original_job_id": job_a.job_id,
                "new_job_id": new_job.job_id,
                "target_job_id": job_b.job_id,
                "original_walltime_minutes": job_a.walltime_limit_minutes,
                "remaining_walltime_minutes": remaining_minutes,
                "qos": job_a.qos,
                "dependency": final_dependency,
                "yield_resume_offset": final_offset,
                "applied_nice": refreshed_new_job.nice,
                "phase1_consents": dict(rec.consents),
            },
            created_at=now,
        )
        logger.info(
            "Running handover applied: swap_id=%s node_id=%s user_id=%s cancelled_job_id=%s requeued_job_id=%s requester_job_id=%s qos=%s",
            swap_id,
            node_id,
            actor_user_id,
            job_a.job_id,
            new_job.job_id,
            rec.requester_job_id,
            job_a.qos,
        )

        public_new_job = self._to_public_job(
            refreshed_new_job, now, queue_position=new_pos
        )
        handover_resp = YieldRequeueResponse(
            ok=True,
            node_id=node_id,
            original_job_id=job_a.job_id,
            new_job=public_new_job,
            target_job_id=job_b.job_id,
            target_owner=owner_b,
            qos=job_a.qos,
            original_walltime_minutes=job_a.walltime_limit_minutes,
            remaining_walltime_minutes=remaining_minutes,
            dependency=final_dependency,
            yield_resume_offset=final_offset,
            applied_nice=refreshed_new_job.nice,
            new_queue_position=new_pos,
            audit_id=audit_id,
            message=(
                f"Yielded running job #{job_a.job_id} and re-queued #{new_job.job_id} "
                f"with {remaining_minutes}m remaining walltime behind #{job_b.job_id}."
            ),
        )
        return self._to_swap_view(
            applied_rec,
            consent_tag=consent_tag,
            audit_id=audit_id,
            handover_result=handover_resp,
        )

    def _record_submit_failure_audit(
        self,
        *,
        actor_user_id: str,
        node_id: str,
        job_a: RawSlurmJob,
        target_job_id: str,
        remaining_minutes: int,
        error: str,
        now: datetime,
    ) -> None:
        self._store.append_audit_log(
            audit_id=f"aud_{secrets.token_hex(8)}",
            actor_user_id=actor_user_id,
            action="yield_requeue_submit_failed",
            node_id=node_id,
            target_id=job_a.job_id,
            reason="Re-queue submission failed after cancelling running job",
            details={
                "original_job_id": job_a.job_id,
                "target_job_id": target_job_id,
                "remaining_walltime_minutes": remaining_minutes,
                "qos": job_a.qos,
                "error": error,
            },
            created_at=now,
        )

    def _to_public_job(
        self,
        raw: RawSlurmJob,
        now: datetime,
        *,
        queue_position: Optional[int] = None,
    ) -> PublicJobView:
        owner = self._identity.resolve(raw.node_id, raw.local_username)
        normalized = normalize_slurm_state(raw.raw_state)
        estimated_window = _format_estimated_window(now, raw.estimated_start_at)
        yield_rec = self._store.get_yield_override(raw.node_id, raw.job_id)
        voluntary_yield_active = (
            yield_rec.active if yield_rec is not None else raw.voluntary_yield_active
        )
        swap_rec = self._store.get_swap_applied_offset(raw.node_id, raw.job_id)
        swap_consent_tag = (
            swap_rec.consent_tag
            if swap_rec is not None and swap_rec.consent_tag
            else raw.swap_consent_tag
        )
        explanation = translate_job_state(
            raw.raw_state,
            raw.raw_reason,
            qos=raw.qos,
            gpu_count=raw.gpu_count,
            is_cpu_only=(raw.gpu_count == 0),
            requested_cpus=raw.cpus,
            requested_mem_gb=raw.mem_gb,
            voluntary_yield_active=voluntary_yield_active,
            estimated_start_window=estimated_window,
        )

        remaining_minutes: Optional[int] = None
        if normalized in {"running", "completing"}:
            remaining_minutes = max(
                0, raw.walltime_limit_minutes - raw.elapsed_minutes
            )

        badges: List[str] = []
        if raw.lease_id:
            badges.append("Interactive Lease")
        elif raw.qos == "dev":
            badges.append("Interactive dev")
        elif raw.qos == "priority":
            badges.append("Admin priority")
        if raw.reservation_name:
            badges.append(f"Reservation: {raw.reservation_name}")
        if swap_consent_tag:
            badges.append(swap_consent_tag)
        if voluntary_yield_active:
            badges.append("Stepped back")
        yield_resume_rec = self._store.get_yield_resume_override(
            raw.node_id, raw.job_id
        )
        if (
            yield_resume_rec is not None
            and yield_resume_rec.active
            and normalized == "pending"
        ):
            badges.append("Yielded & re-queued")

        fairshare_explanation: Optional[str] = None
        if self._fairshare_service is not None:
            fairshare_explanation = self._fairshare_service.explain_job_priority(
                raw, now=now
            )

        return PublicJobView(
            job_id=raw.job_id,
            node_id=raw.node_id,
            owner=owner,
            state=normalized,
            qos=raw.qos,
            partition=raw.partition,
            is_cpu_only=(raw.gpu_count == 0),
            gpu_count=raw.gpu_count,
            allocated_gpu_indices=list(raw.allocated_gpu_indices),
            allocated_cpu_cores=(
                list(raw.allocated_cpu_cores)
                if normalized in _ALLOCATED_STATES
                else []
            ),
            mem_observed_used_gb=(
                raw.mem_observed_used_gb
                if normalized in _ALLOCATED_STATES
                else None
            ),
            requested_cpus=raw.cpus,
            requested_mem_gb=raw.mem_gb,
            enforceable_limit=(
                raw.enforced_limit if normalized in _ALLOCATED_STATES else None
            ),
            walltime_limit_minutes=raw.walltime_limit_minutes,
            elapsed_minutes=raw.elapsed_minutes,
            remaining_minutes=remaining_minutes,
            submitted_at=raw.submitted_at,
            started_at=raw.started_at,
            estimated_start_at=raw.estimated_start_at,
            queue_position=queue_position,
            reservation_name=raw.reservation_name,
            state_explanation=explanation,
            fairshare_explanation=fairshare_explanation,
            badges=badges,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _list_jobs_or_raise(self, node_id: str) -> List[RawSlurmJob]:
        try:
            return self._slurm.list_jobs(node_id)
        except (NodeUnreachableError, NodePrivilegeError) as exc:
            raise SwapUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise SwapValidationError(str(exc)) from exc

    @staticmethod
    def _sort_pending_jobs(raw_jobs: List[RawSlurmJob]) -> List[RawSlurmJob]:
        pending = [
            j for j in raw_jobs if normalize_slurm_state(j.raw_state) == "pending"
        ]
        return sorted(
            pending,
            key=lambda j: (-j.priority, j.nice, j.submitted_at, j.job_id),
        )

    @staticmethod
    def _sort_pending_same_pool(
        raw_jobs: List[RawSlurmJob], *, is_cpu_only: bool
    ) -> List[RawSlurmJob]:
        pending = [
            j
            for j in raw_jobs
            if normalize_slurm_state(j.raw_state) == "pending"
            and (j.gpu_count == 0) == is_cpu_only
        ]
        return sorted(
            pending,
            key=lambda j: (-j.priority, j.nice, j.submitted_at, j.job_id),
        )

    @staticmethod
    def _queue_position(
        pending_sorted: List[RawSlurmJob], job_id: str
    ) -> Optional[int]:
        for idx, job in enumerate(pending_sorted, start=1):
            if job.job_id == job_id:
                return idx
        return None

    @staticmethod
    def _assert_transferable_pending_batch(
        job: RawSlurmJob, *, label: str
    ) -> None:
        if job.reservation_name:
            raise SwapValidationError(
                f"{label} job #{job.job_id} is attached to Exclusive Reservation "
                f"'{job.reservation_name}' and cannot participate in Voluntary Yield or Peer Swaps."
            )
        if job.lease_id or job.qos not in _TRANSFERABLE_QOS:
            raise SwapValidationError(
                f"{label} job #{job.job_id} has qos='{job.qos}'. Only pending non-reservation "
                f"batch jobs (normal, long, priority) can participate in Voluntary Yield or Peer Swaps "
                f"('dev' interactive leases are non-transferable)."
            )
        state = normalize_slurm_state(job.raw_state)
        if state != "pending":
            raise SwapConflictError(
                f"{label} job #{job.job_id} is currently '{state}', not pending."
            )

    def _revalidate_before_apply(
        self, rec: SwapRequestRecord
    ) -> Tuple[bool, str, List[RawSlurmJob]]:
        try:
            raw_jobs = self._slurm.list_jobs(rec.node_id)
        except AdapterError as exc:
            return False, f"workstation scheduler unavailable: {exc}", []

        by_id = {j.job_id: j for j in raw_jobs}
        required_ids: List[str] = [rec.requester_job_id, rec.target_job_id]
        for b in rec.bypassed_jobs:
            bid = str(b.get("job_id") or "")
            if bid and bid not in required_ids:
                required_ids.append(bid)

        for jid in required_ids:
            job = by_id.get(jid)
            if job is None:
                return False, f"job #{jid} left the queue", raw_jobs
            state = normalize_slurm_state(job.raw_state)
            if state != "pending":
                return False, f"job #{jid} is now {state}", raw_jobs
            if job.reservation_name:
                return (
                    False,
                    f"job #{jid} is now bound to reservation '{job.reservation_name}'",
                    raw_jobs,
                )
            if job.lease_id or job.qos not in _TRANSFERABLE_QOS:
                return (
                    False,
                    f"job #{jid} changed QOS to non-transferable '{job.qos}'",
                    raw_jobs,
                )
            if jid == rec.requester_job_id:
                expected_qos = rec.requester_qos
            else:
                expected_qos = rec.bypassed_job_qoses.get(
                    jid,
                    rec.target_qos if jid == rec.target_job_id else job.qos,
                )
            if job.qos != expected_qos:
                return (
                    False,
                    f"job #{jid} changed QOS from '{expected_qos}' to '{job.qos}'",
                    raw_jobs,
                )

        pending_sorted = self._sort_pending_same_pool(raw_jobs, is_cpu_only=False)
        pos_by_id = {j.job_id: idx for idx, j in enumerate(pending_sorted)}
        req_idx = pos_by_id.get(rec.requester_job_id)
        if req_idx is None:
            return False, f"job #{rec.requester_job_id} is no longer pending", raw_jobs

        for jid in required_ids[1:]:
            peer_idx = pos_by_id.get(jid)
            if peer_idx is None or req_idx <= peer_idx:
                return (
                    False,
                    f"job #{rec.requester_job_id} is no longer behind job #{jid}",
                    raw_jobs,
                )

        known_bypassed_ids = {rec.target_job_id}
        for b in rec.bypassed_jobs:
            bid = str(b.get("job_id") or "")
            if bid:
                known_bypassed_ids.add(bid)

        tgt_idx = pos_by_id.get(rec.target_job_id)
        if tgt_idx is None:
            return (
                False,
                f"target job #{rec.target_job_id} is no longer pending",
                raw_jobs,
            )

        for inter_job in pending_sorted[tgt_idx + 1 : req_idx]:
            if inter_job.reservation_name or inter_job.lease_id or inter_job.qos not in _TRANSFERABLE_QOS:
                return (
                    False,
                    f"non-transferable job #{inter_job.job_id} entered queue between #{rec.target_job_id} and #{rec.requester_job_id}",
                    raw_jobs,
                )
            inter_owner = self._identity.resolve(
                rec.node_id, inter_job.local_username
            ).user_id
            if (
                inter_job.job_id not in known_bypassed_ids
                and inter_owner != rec.requester_user_id
            ):
                return (
                    False,
                    f"new job #{inter_job.job_id} entered queue between #{rec.target_job_id} and #{rec.requester_job_id}",
                    raw_jobs,
                )

        return True, "", raw_jobs

    def _get_fairshare_nice(self, user_id: str, now: datetime) -> int:
        if self._fairshare_service is not None:
            return self._fairshare_service.get_fairshare_nice(user_id, now=now)
        return 0

    def _set_fake_job_flags(
        self,
        node_id: str,
        job_id: str,
        *,
        voluntary_yield_active: Optional[bool] = None,
        swap_consent_tag: Optional[str] = None,
    ) -> None:
        jobs_map = getattr(self._slurm, "_jobs", None)
        if not isinstance(jobs_map, dict):
            return
        for raw_job in jobs_map.get(node_id, []):
            if raw_job.job_id == job_id:
                if voluntary_yield_active is not None:
                    raw_job.voluntary_yield_active = voluntary_yield_active
                if swap_consent_tag is not None:
                    raw_job.swap_consent_tag = swap_consent_tag
                break

    def _mark_swap_notifications_acted(
        self,
        swap_id: str,
        *,
        recipient_user_id: Optional[str] = None,
        rec: Optional[SwapRequestRecord] = None,
        now: datetime,
    ) -> None:
        if rec is None:
            rec = self._store.get_swap_request(swap_id)
        if rec is None:
            return
        recipients = (
            [recipient_user_id]
            if recipient_user_id is not None
            else list(rec.consents.keys())
        )
        for uid in recipients:
            for note in self._store.list_notifications(uid, limit=200):
                if (
                    note.category == "swap_request"
                    and note.action_payload.get("swap_id") == swap_id
                    and note.status in {"unread", "read"}
                ):
                    self._store.update_notification_status(
                        note.message_id, status="acted", acted_at=now
                    )

    def _display_name_for(self, user_id: str) -> str:
        ref = self._identity.resolve_user_ref(user_id)
        if ref is not None:
            return ref.display_name
        return user_id

    def _to_job_summary(
        self, job: RawSlurmJob, *, queue_position: int
    ) -> SwapJobSummary:
        owner = self._identity.resolve(job.node_id, job.local_username)
        return SwapJobSummary(
            job_id=job.job_id,
            node_id=job.node_id,
            owner=owner,
            qos=job.qos,
            state=normalize_slurm_state(job.raw_state),
            gpu_count=job.gpu_count,
            walltime_limit_minutes=job.walltime_limit_minutes,
            elapsed_minutes=job.elapsed_minutes,
            queue_position=queue_position,
            priority=job.priority,
            nice=job.nice,
            submitted_at=job.submitted_at,
            reservation_name=job.reservation_name,
        )

    def _extract_bypassed_owners(
        self, rec: SwapRequestRecord
    ) -> List[JobOwnerRef]:
        owners: List[JobOwnerRef] = []
        seen: set[str] = set()
        for item in rec.bypassed_jobs:
            raw_owner = item.get("owner")
            if isinstance(raw_owner, dict) and raw_owner.get("user_id"):
                uid = str(raw_owner["user_id"])
                if uid == rec.requester_user_id or uid in seen:
                    continue
                seen.add(uid)
                owners.append(JobOwnerRef.model_validate(raw_owner))
        if not owners:
            for uid in rec.consents.keys():
                if uid == rec.requester_user_id or uid in seen:
                    continue
                seen.add(uid)
                ref = self._identity.resolve_user_ref(uid) or JobOwnerRef(
                    user_id=uid, display_name=uid, is_mapped=False
                )
                owners.append(ref)
        return owners

    def _to_swap_view(
        self,
        rec: SwapRequestRecord,
        *,
        requester_job: Optional[SwapJobSummary] = None,
        target_job: Optional[SwapJobSummary] = None,
        consent_tag: Optional[str] = None,
        audit_id: Optional[str] = None,
        handover_result: Optional[YieldRequeueResponse] = None,
    ) -> SwapRequestView:
        phase1_owners = self._extract_bypassed_owners(rec)
        running_target_owner: Optional[JobOwnerRef] = None
        if rec.running_target_owner_user_id:
            running_target_owner = self._identity.resolve_user_ref(
                rec.running_target_owner_user_id
            ) or JobOwnerRef(
                user_id=rec.running_target_owner_user_id,
                display_name=rec.running_target_owner_user_id,
                is_mapped=False,
            )

        bypassed_owners = list(phase1_owners)
        if running_target_owner is not None and all(
            o.user_id != running_target_owner.user_id for o in bypassed_owners
        ):
            bypassed_owners.append(running_target_owner)

        if target_job is None and rec.kind != "running_handover" and rec.bypassed_jobs:
            try:
                target_job = SwapJobSummary.model_validate(rec.bypassed_jobs[0])
            except Exception:
                target_job = None

        return SwapRequestView(
            swap_id=rec.swap_id,
            node_id=rec.node_id,
            kind=rec.kind,
            status=rec.status,
            stage=rec.stage,
            requester_user_id=rec.requester_user_id,
            requester_display_name=self._display_name_for(rec.requester_user_id),
            requester_job_id=rec.requester_job_id,
            target_job_id=rec.target_job_id,
            reason_chip=rec.reason_chip,
            note=rec.note,
            requester_job=requester_job,
            target_job=target_job,
            bypassed_jobs=list(rec.bypassed_jobs),
            bypassed_owners=bypassed_owners,
            consents=dict(rec.consents),
            phase1_owners=phase1_owners,
            phase1_consents=dict(rec.consents),
            running_target_owner=running_target_owner,
            running_owner_decision=rec.running_owner_decision,
            phase2_started_at=rec.phase2_started_at,
            requeued_job_id=rec.requeued_job_id,
            handover_result=handover_result,
            consent_tag=consent_tag,
            created_at=rec.created_at,
            expires_at=rec.expires_at,
            resolved_at=rec.resolved_at,
            audit_id=audit_id,
        )
