"""Authentication, browser pairing, and revocable token endpoints (#04)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from labrack.api.deps import (
    get_auth_service,
    get_optional_auth,
    reject_agent_scope,
    require_non_agent_user,
)
from labrack.schemas.auth import (
    AuthMeResponse,
    LogoutResponse,
    PairExchangeRequest,
    PairExchangeResponse,
    PairMintRequest,
    PairMintResponse,
    RevokeTokenResponse,
    TokenCreateRequest,
    TokenCreateResponse,
    TokenListResponse,
)
from labrack.services.auth import (
    AuthContext,
    AuthForbiddenError,
    AuthNotFoundError,
    AuthService,
    AuthUnauthorizedError,
    SESSION_COOKIE_NAME,
)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/pair/mint",
    response_model=PairMintResponse,
    dependencies=[Depends(reject_agent_scope)],
)
def mint_pairing_code(
    payload: PairMintRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> PairMintResponse:
    """Verify OS identity assertion and mint a single-use `#bind=` link & 8-char code."""
    try:
        return auth_service.mint_pairing_code(
            payload, request_base_url=str(request.base_url).rstrip("/")
        )
    except AuthUnauthorizedError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except AuthForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post(
    "/pair/exchange",
    response_model=PairExchangeResponse,
    dependencies=[Depends(reject_agent_scope)],
)
def exchange_pairing_code(
    payload: PairExchangeRequest,
    request: Request,
    response: Response,
    auth_service: AuthService = Depends(get_auth_service),
) -> PairExchangeResponse:
    """Exchange a one-time pairing code for an HttpOnly; SameSite=Lax browser session."""
    try:
        plaintext_token, result = auth_service.exchange_pairing_code(
            code=payload.code, label=payload.label
        )
    except AuthUnauthorizedError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except AuthForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    policy = request.app.state.config.policy
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=plaintext_token,
        httponly=True,
        samesite="lax",
        secure=policy.cookie_secure,
        path="/",
        max_age=policy.session_inactivity_days * 86400,
    )
    return result


@router.get("/me", response_model=AuthMeResponse)
def get_me(
    auth: Optional[AuthContext] = Depends(get_optional_auth),
    auth_service: AuthService = Depends(get_auth_service),
) -> AuthMeResponse:
    """Return current authenticated user identity, role, and token scope."""
    return auth_service.get_me(auth)


@router.post(
    "/logout",
    response_model=LogoutResponse,
    dependencies=[Depends(reject_agent_scope)],
)
def logout(
    request: Request,
    response: Response,
    auth_service: AuthService = Depends(get_auth_service),
) -> LogoutResponse:
    """Revoke the active browser cookie session and clear the cookie."""
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    auth_service.logout_session(cookie_token)
    policy = request.app.state.config.policy
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=policy.cookie_secure,
    )
    return LogoutResponse(ok=True)


@router.get("/sessions", response_model=TokenListResponse)
@router.get("/tokens", response_model=TokenListResponse)
def list_sessions_and_tokens(
    auth: AuthContext = Depends(require_non_agent_user),
    auth_service: AuthService = Depends(get_auth_service),
) -> TokenListResponse:
    """List the caller's active and revoked sessions and Bearer tokens."""
    tokens = auth_service.list_tokens(
        user_id=auth.user.user_id, current_token_id=auth.token_id
    )
    return TokenListResponse(tokens=tokens)


@router.post("/tokens", response_model=TokenCreateResponse)
def create_bearer_token(
    payload: TokenCreateRequest,
    auth: Optional[AuthContext] = Depends(reject_agent_scope),
    auth_service: AuthService = Depends(get_auth_service),
) -> TokenCreateResponse:
    """Mint a revocable CLI or AI Agent Bearer token (plaintext returned once)."""
    try:
        return auth_service.mint_bearer_token(payload, caller=auth)
    except AuthUnauthorizedError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except AuthForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.delete("/sessions/{token_id}", response_model=RevokeTokenResponse)
@router.delete("/tokens/{token_id}", response_model=RevokeTokenResponse)
def revoke_session_or_token(
    token_id: str,
    auth: AuthContext = Depends(require_non_agent_user),
    auth_service: AuthService = Depends(get_auth_service),
) -> RevokeTokenResponse:
    """Immediately revoke one of the caller's sessions or Bearer tokens."""
    try:
        auth_service.revoke_token(user_id=auth.user.user_id, token_id=token_id)
    except AuthNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AuthForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return RevokeTokenResponse(revoked=True, token_id=token_id)
