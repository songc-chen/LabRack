"""Peer Queue Swap and Voluntary Yield HTTP routes (#07)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from lab_helper.api.deps import require_non_agent_user
from lab_helper.schemas.swaps import (
    SwapCreateRequest,
    SwapHandoverPreviewResponse,
    SwapListResponse,
    SwapPreviewRequest,
    SwapPreviewResponse,
    SwapRequestView,
    SwapRespondRequest,
    VoluntaryYieldRequest,
    VoluntaryYieldResponse,
)
from lab_helper.services.auth import AuthContext
from lab_helper.services.fairshare import FairshareService
from lab_helper.services.nice_reconciler import NiceReconciler
from lab_helper.services.notifications import NotificationService
from lab_helper.services.swaps import (
    SwapBadGatewayError,
    SwapConflictError,
    SwapForbiddenError,
    SwapNotFoundError,
    SwapService,
    SwapUnavailableError,
    SwapValidationError,
)

router = APIRouter(tags=["swaps"])


def get_swap_service(request: Request) -> SwapService:
    """Resolve or lazily construct SwapService from shared app.state adapters."""
    existing = getattr(request.app.state, "swap_service", None)
    if existing is not None:
        return existing  # type: ignore[return-value]

    config = request.app.state.config
    slurm = request.app.state.slurm
    store = request.app.state.store
    identity = request.app.state.identity
    clock = request.app.state.clock

    notifications = getattr(request.app.state, "notification_service", None)
    if notifications is None:
        notifications = NotificationService(
            config=config,
            store=store,
            notifier=request.app.state.notifier,
            slurm=slurm,
            identity=identity,
            clock=clock,
        )
        request.app.state.notification_service = notifications

    fairshare = getattr(request.app.state, "fairshare_service", None)
    if fairshare is None:
        fairshare = FairshareService(
            config=config,
            slurm=slurm,
            store=store,
            identity=identity,
            clock=clock,
        )
        request.app.state.fairshare_service = fairshare

    reconciler = getattr(request.app.state, "nice_reconciler", None)
    if reconciler is None:
        reconciler = NiceReconciler(
            config=config,
            slurm=slurm,
            store=store,
            fairshare_service=fairshare,
            identity=identity,
            clock=clock,
        )
        request.app.state.nice_reconciler = reconciler

    service = SwapService(
        config=config,
        slurm=slurm,
        store=store,
        notifications=notifications,
        nice_reconciler=reconciler,
        fairshare_service=fairshare,
        identity=identity,
        clock=clock,
    )
    request.app.state.swap_service = service
    return service


def _raise_http(exc: Exception) -> None:
    if isinstance(exc, SwapValidationError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, SwapForbiddenError):
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if isinstance(exc, SwapNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, SwapConflictError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, SwapBadGatewayError):
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if isinstance(exc, SwapUnavailableError):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    raise exc


@router.post("/jobs/{node_id}/{job_id}/yield", response_model=VoluntaryYieldResponse)
def voluntary_yield_job(
    node_id: str,
    job_id: str,
    payload: Optional[VoluntaryYieldRequest] = Body(default=None),
    auth: AuthContext = Depends(require_non_agent_user),
    swap_service: SwapService = Depends(get_swap_service),
) -> VoluntaryYieldResponse:
    """Unilaterally step back (or undo while pending) on a pending batch job."""
    undo = bool(payload.undo) if payload is not None else False
    try:
        return swap_service.voluntary_yield(
            auth.user.user_id, node_id, job_id, undo=undo
        )
    except (
        SwapValidationError,
        SwapForbiddenError,
        SwapNotFoundError,
        SwapConflictError,
        SwapUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.post("/swaps/preview", response_model=SwapPreviewResponse)
def preview_swap(
    payload: SwapPreviewRequest,
    auth: AuthContext = Depends(require_non_agent_user),
    swap_service: SwapService = Depends(get_swap_service),
) -> SwapPreviewResponse:
    """Preview objective GPU/Walltime comparison and bypassed owners before requesting a swap."""
    try:
        return swap_service.preview_swap(
            auth.user.user_id,
            payload.node_id,
            payload.requester_job_id,
            payload.target_job_id,
        )
    except (
        SwapValidationError,
        SwapForbiddenError,
        SwapNotFoundError,
        SwapConflictError,
        SwapUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.post("/swaps", response_model=SwapRequestView)
def create_swap(
    payload: SwapCreateRequest,
    auth: AuthContext = Depends(require_non_agent_user),
    swap_service: SwapService = Depends(get_swap_service),
) -> SwapRequestView:
    """Create an adjacent or multi-hop swap request and notify bypassed owners 1-to-1."""
    try:
        return swap_service.create_swap(auth.user.user_id, payload)
    except (
        SwapValidationError,
        SwapForbiddenError,
        SwapNotFoundError,
        SwapConflictError,
        SwapUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.get("/swaps", response_model=SwapListResponse)
def list_swaps(
    auth: AuthContext = Depends(require_non_agent_user),
    swap_service: SwapService = Depends(get_swap_service),
) -> SwapListResponse:
    """List swap requests involving the authenticated caller (expiring stale ones first)."""
    return swap_service.list_swaps(auth.user.user_id)


@router.get(
    "/swaps/{swap_id}/handover-preview",
    response_model=SwapHandoverPreviewResponse,
)
def preview_swap_handover(
    swap_id: str,
    auth: AuthContext = Depends(require_non_agent_user),
    swap_service: SwapService = Depends(get_swap_service),
) -> SwapHandoverPreviewResponse:
    """Owner-only Phase 2 handover preview locked to the swap requester job."""
    try:
        return swap_service.preview_swap_handover(
            auth.user.user_id,
            swap_id,
            source=auth.scope,
        )
    except (
        SwapValidationError,
        SwapForbiddenError,
        SwapNotFoundError,
        SwapConflictError,
        SwapBadGatewayError,
        SwapUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover


@router.post("/swaps/{swap_id}/respond", response_model=SwapRequestView)
def respond_to_swap(
    swap_id: str,
    payload: SwapRespondRequest,
    auth: AuthContext = Depends(require_non_agent_user),
    swap_service: SwapService = Depends(get_swap_service),
) -> SwapRequestView:
    """Record a peer's Phase 1 (agree/not_now) or Phase 2 (yield_requeue/not_now) decision."""
    try:
        return swap_service.respond_to_swap(
            auth.user.user_id,
            swap_id,
            payload.decision,
            checkpoint_confirmed=payload.checkpoint_confirmed,
            work_dir=payload.work_dir,
            script_path=payload.script_path,
            command=payload.command,
            source=auth.scope,
        )
    except (
        SwapValidationError,
        SwapForbiddenError,
        SwapNotFoundError,
        SwapConflictError,
        SwapBadGatewayError,
        SwapUnavailableError,
    ) as exc:
        _raise_http(exc)
        raise  # pragma: no cover
