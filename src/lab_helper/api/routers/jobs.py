"""Authenticated job submission, cancellation, and owner-private history routes (#05)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from lab_helper.api.deps import require_non_agent_user, require_user
from lab_helper.schemas.jobs import (
    JobCancelResponse,
    JobRerunRequest,
    JobSubmitRequest,
    JobSubmitResponse,
    MyHistoryResponse,
    MyJobsResponse,
)
from lab_helper.services.auth import AuthContext
from lab_helper.services.jobs import (
    JobForbiddenError,
    JobNotFoundError,
    JobsService,
    JobUnavailableError,
    JobValidationError,
)

router = APIRouter(tags=["jobs"])


def get_jobs_service(request: Request) -> JobsService:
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


@router.post("/jobs", response_model=JobSubmitResponse)
def submit_job(
    payload: JobSubmitRequest,
    auth: AuthContext = Depends(require_user),
    jobs_service: JobsService = Depends(get_jobs_service),
) -> JobSubmitResponse:
    """Submit a job with proportional defaults and immediate capacity validation."""
    try:
        return jobs_service.submit_job(
            auth.user.user_id,
            payload,
            source=auth.scope,
        )
    except (
        JobValidationError,
        JobForbiddenError,
        JobNotFoundError,
        JobUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.delete("/jobs/{node_id}/{job_id}", response_model=JobCancelResponse)
@router.post("/jobs/{node_id}/{job_id}/cancel", response_model=JobCancelResponse)
def cancel_job(
    node_id: str,
    job_id: str,
    auth: AuthContext = Depends(require_user),
    jobs_service: JobsService = Depends(get_jobs_service),
) -> JobCancelResponse:
    """Cancel the caller's own pending or running job and append an audit log."""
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


@router.get("/my/jobs", response_model=MyJobsResponse)
def get_my_jobs(
    auth: AuthContext = Depends(require_non_agent_user),
    jobs_service: JobsService = Depends(get_jobs_service),
) -> MyJobsResponse:
    """List the caller's active and queued jobs across all workstations plus templates."""
    return jobs_service.get_my_jobs(auth.user.user_id)


@router.get("/my/history", response_model=MyHistoryResponse)
def get_my_history(
    auth: AuthContext = Depends(require_non_agent_user),
    jobs_service: JobsService = Depends(get_jobs_service),
) -> MyHistoryResponse:
    """List strictly owner-private job templates and completed Slurm jobs."""
    return jobs_service.get_my_history(auth.user.user_id)


@router.post("/my/history/{template_id}/rerun", response_model=JobSubmitResponse)
def rerun_template(
    template_id: str,
    payload: Optional[JobRerunRequest] = Body(default=None),
    auth: AuthContext = Depends(require_non_agent_user),
    jobs_service: JobsService = Depends(get_jobs_service),
) -> JobSubmitResponse:
    """Re-submit an owner-private template under the caller's real Linux identity."""
    try:
        return jobs_service.rerun_template(
            auth.user.user_id,
            template_id,
            overrides=payload,
            source="web",
        )
    except (
        JobValidationError,
        JobForbiddenError,
        JobNotFoundError,
        JobUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover
