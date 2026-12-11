"""Authenticated personal Fairshare summary endpoint (#08)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from lab_helper.api.deps import require_user
from lab_helper.schemas.fairshare import FairshareMeResponse
from lab_helper.services.auth import AuthContext
from lab_helper.services.fairshare import FairshareService

router = APIRouter(prefix="/fairshare", tags=["fairshare"])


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


@router.get("/me", response_model=FairshareMeResponse)
def get_my_fairshare(
    auth: AuthContext = Depends(require_user),
    fairshare_service: FairshareService = Depends(get_fairshare_service),
) -> FairshareMeResponse:
    """Return the authenticated caller's own decayed GPU usage and Fairshare Nice offset."""
    return fairshare_service.get_user_summary(auth.user.user_id)
