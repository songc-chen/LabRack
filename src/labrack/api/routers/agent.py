"""Authenticated owner-scoped AI Agent HTTP endpoints (#10)."""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from labrack.adapters.ports import AdapterError, SlurmSubmitError
from labrack.api.deps import require_user
from labrack.api.routers.jobs import submission_error_response
from labrack.models import PublicJobView
from labrack.schemas.agent import AgentJobExplanationResponse, AgentStatusResponse
from labrack.schemas.fairshare import FairshareUserSummary
from labrack.schemas.jobs import (
    JobCancelResponse,
    JobSubmitRequest,
    JobSubmitResponse,
)
from labrack.services.auth import AuthContext
from labrack.services.fairshare import FairshareService
from labrack.services.fleet import FleetService, _format_estimated_window
from labrack.services.jobs import (
    JobChoiceError,
    JobForbiddenError,
    JobNotFoundError,
    JobsService,
    JobUnavailableError,
    JobValidationError,
)

router = APIRouter(prefix="/agent", tags=["agent"])


def get_fleet_service(request: Request) -> FleetService:
    """Resolve FleetService from app.state or lazily construct from shared adapters."""
    svc = getattr(request.app.state, "fleet_service", None)
    if svc is None:
        svc = FleetService(
            config=request.app.state.config,
            slurm=request.app.state.slurm,
            telemetry=request.app.state.telemetry,
            identity=request.app.state.identity,
            clock=request.app.state.clock,
            fairshare_service=get_fairshare_service(request),
        )
        request.app.state.fleet_service = svc
    return svc


def get_fairshare_service(request: Request) -> FairshareService:
    """Resolve FairshareService from app.state or lazily construct from shared state."""
    svc = getattr(request.app.state, "fairshare_service", None)
    if svc is None:
        svc = FairshareService(
            config=request.app.state.config,
            slurm=request.app.state.slurm,
            store=request.app.state.store,
            identity=request.app.state.identity,
            clock=request.app.state.clock,
        )
        request.app.state.fairshare_service = svc
    return svc


def get_jobs_service(request: Request) -> JobsService:
    """Resolve JobsService from app.state or lazily construct from shared state."""
    svc = getattr(request.app.state, "jobs_service", None)
    if svc is None:
        svc = JobsService(
            config=request.app.state.config,
            slurm=request.app.state.slurm,
            store=request.app.state.store,
            identity=request.app.state.identity,
            clock=request.app.state.clock,
        )
        request.app.state.jobs_service = svc
    return svc


def _raise_http(exc: Exception) -> None:
    if isinstance(exc, JobValidationError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, JobForbiddenError):
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if isinstance(exc, JobNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, JobUnavailableError):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    raise exc


def _build_plain_language_summary(
    job: PublicJobView,
    *,
    estimated_window: Optional[str],
    fairshare_explanation: Optional[str],
) -> str:
    parts: List[str] = [
        (
            f"Job {job.job_id} on {job.node_id} "
            f"({job.state}, qos={job.qos}, {job.gpu_count} GPU(s)): "
            f"{job.state_explanation.headline}. {job.state_explanation.detail}"
        )
    ]
    if job.queue_position is not None:
        parts.append(f"Queue position: #{job.queue_position}.")
    if estimated_window:
        parts.append(f"Estimated start: {estimated_window}.")
    if fairshare_explanation:
        parts.append(f"Fairshare: {fairshare_explanation}")
    parts.append(f"Next step: {job.state_explanation.next_step}")
    return " ".join(parts)


@router.get("/status", response_model=AgentStatusResponse)
def get_agent_status(
    auth: AuthContext = Depends(require_user),
    fleet_service: FleetService = Depends(get_fleet_service),
    fairshare_service: FairshareService = Depends(get_fairshare_service),
) -> AgentStatusResponse:
    """Return unified fleet status plus the authenticated owner's active/pending jobs."""
    fleet = fleet_service.get_fleet_status()
    my_running: List[PublicJobView] = []
    my_pending: List[PublicJobView] = []
    unavailable: List[str] = []

    for node in fleet.nodes:
        if node.health == "offline":
            unavailable.append(node.node_id)
        for job in node.running_jobs:
            if job.owner.user_id == auth.user.user_id:
                my_running.append(job)
        for job in node.queue:
            if job.owner.user_id == auth.user.user_id:
                my_pending.append(job)

    fairshare_summary = fairshare_service.get_user_summary(auth.user.user_id)
    return AgentStatusResponse(
        generated_at=fleet.generated_at,
        owner=auth.user,
        auth_scope=auth.scope,
        fleet=fleet,
        my_jobs=my_running + my_pending,
        my_running_jobs=my_running,
        my_pending_jobs=my_pending,
        fairshare=fairshare_summary,
        unavailable_node_ids=unavailable,
    )


@router.get(
    "/explain/{node_id}/{job_id}",
    response_model=AgentJobExplanationResponse,
)
def explain_agent_job(
    node_id: str,
    job_id: str,
    auth: AuthContext = Depends(require_user),
    fleet_service: FleetService = Depends(get_fleet_service),
    fairshare_service: FairshareService = Depends(get_fairshare_service),
) -> AgentJobExplanationResponse:
    """Return plain-language wait/state explanation and Fairshare context (zero private fields)."""
    try:
        detail = fleet_service.get_job_detail(node_id, job_id)
    except AdapterError:
        raise HTTPException(
            status_code=503, detail="Job status temporarily unavailable"
        ) from None
    if detail is None:
        raise HTTPException(
            status_code=404,
            detail=f"Job {job_id} not found on workstation {node_id}",
        )

    now: datetime = detail.generated_at
    estimated_window = _format_estimated_window(now, detail.job.estimated_start_at)
    fairshare_summary: Optional[FairshareUserSummary] = None
    if detail.job.owner.user_id == auth.user.user_id:
        fairshare_summary = fairshare_service.get_user_summary(auth.user.user_id)

    summary = _build_plain_language_summary(
        detail.job,
        estimated_window=estimated_window,
        fairshare_explanation=detail.fairshare_explanation,
    )
    return AgentJobExplanationResponse(
        generated_at=now,
        job=detail.job,
        raw_slurm=detail.raw_slurm,
        state_explanation=detail.job.state_explanation,
        fairshare_explanation=detail.fairshare_explanation,
        fairshare_summary=fairshare_summary,
        queue_position=detail.job.queue_position,
        estimated_start_at=detail.job.estimated_start_at,
        estimated_window=estimated_window,
        plain_language_summary=summary,
    )


@router.post("/jobs", response_model=JobSubmitResponse)
def submit_agent_job(
    payload: JobSubmitRequest,
    auth: AuthContext = Depends(require_user),
    jobs_service: JobsService = Depends(get_jobs_service),
) -> JobSubmitResponse:
    """Submit a job strictly scoped to the authenticated token owner and Slurm quotas."""
    try:
        return jobs_service.submit_job(
            auth.user.user_id,
            payload,
            source="agent",
        )
    except (JobChoiceError, SlurmSubmitError) as exc:
        return submission_error_response(exc)
    except (
        JobValidationError,
        JobForbiddenError,
        JobNotFoundError,
        JobUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.delete("/jobs/{node_id}/{job_id}", response_model=JobCancelResponse)
def cancel_agent_job(
    node_id: str,
    job_id: str,
    auth: AuthContext = Depends(require_user),
    jobs_service: JobsService = Depends(get_jobs_service),
) -> JobCancelResponse:
    """Cancel the authenticated owner's pending or running job and write an audit entry."""
    try:
        return jobs_service.cancel_job(auth.user.user_id, node_id, job_id)
    except (
        JobValidationError,
        JobForbiddenError,
        JobNotFoundError,
        JobUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover
