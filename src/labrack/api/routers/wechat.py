"""Owner-authenticated 1-to-1 WeChat ClawBot pairing, status, and unbind routes.

Zero inbound webhook/callback routes exist by design (D-013 Option A: outbound
iLink HTTPS long-polling only).
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from labrack.api.deps import require_non_agent_user
from labrack.services.auth import AuthContext
from labrack.services.wechat_clawbot import (
    WeChatClawBotService,
    WeChatConflictError,
    WeChatForbiddenError,
    WeChatNotFoundError,
    WeChatUnavailableError,
    WeChatValidationError,
)

router = APIRouter(prefix="/wechat", tags=["wechat"])


class WeChatPairRequest(BaseModel):
    wait: bool = False


def get_wechat_service(request: Request) -> WeChatClawBotService:
    svc = getattr(request.app.state, "wechat_clawbot_service", None)
    if svc is None:
        raise HTTPException(
            status_code=503, detail="WeChat ClawBot service is unavailable"
        )
    return svc


def _raise_http(exc: Exception) -> None:
    if isinstance(exc, WeChatValidationError):
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if isinstance(exc, WeChatForbiddenError):
        raise HTTPException(status_code=403, detail=str(exc)) from None
    if isinstance(exc, WeChatNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from None
    if isinstance(exc, WeChatConflictError):
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if isinstance(exc, WeChatUnavailableError):
        raise HTTPException(status_code=503, detail=str(exc)) from None
    raise exc


@router.post("/pair")
async def start_wechat_pair(
    body: Optional[WeChatPairRequest] = None,
    wait: bool = Query(default=False),
    auth: AuthContext = Depends(require_non_agent_user),
    svc: WeChatClawBotService = Depends(get_wechat_service),
) -> Dict[str, Any]:
    """Start (or poll-wait) 1-to-1 WeChat ClawBot QR pairing for the authenticated owner."""
    should_wait = wait or (body.wait if body is not None else False)
    try:
        return await svc.start_pairing(auth.user.user_id, wait=should_wait)
    except Exception as exc:  # noqa: BLE001
        _raise_http(exc)
        raise


@router.get("/status")
async def get_wechat_status(
    poll: bool = Query(default=True),
    auth: AuthContext = Depends(require_non_agent_user),
    svc: WeChatClawBotService = Depends(get_wechat_service),
) -> Dict[str, Any]:
    """Return the authenticated owner's sanitized 1-to-1 WeChat binding status."""
    try:
        return await svc.get_status(auth.user.user_id, poll_pending=poll)
    except Exception as exc:  # noqa: BLE001
        _raise_http(exc)
        raise


@router.delete("/binding")
def delete_wechat_binding(
    user_id: Optional[str] = Query(default=None),
    auth: AuthContext = Depends(require_non_agent_user),
    svc: WeChatClawBotService = Depends(get_wechat_service),
) -> Dict[str, Any]:
    """Revoke the caller's own (or, for admins, a target user's) 1-to-1 WeChat binding."""
    try:
        return svc.unbind(auth.user.user_id, target_user_id=user_id)
    except Exception as exc:  # noqa: BLE001
        _raise_http(exc)
        raise
