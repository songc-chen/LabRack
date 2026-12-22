"""FastAPI dependency helpers for auth, store, and role/scope enforcement.

Explicit Hub ``agent``-scope allowlist (M3):
- Permitted (via ``require_user``): ``/agent/*``, ``/jobs``, ``/jobs/{node}/{job}``,
  ``/jobs/{node}/{job}/cancel``, ``/jobs/{node}/{job}/yield``, ``/leases`` (owner
  list/get/create/extensions/release only), ``/requests/priority``, ``/my/history``,
  ``/my/history/{template_id}/rerun``, ``/inbox`` (list/read/snooze/dismiss),
  ``/me/notifications``, ``/swaps*``, ``/fairshare/me``, plus ``GET /auth/me``.
- Fail-closed HTTP 403 (via ``require_non_agent_user``, ``reject_agent_scope``,
  ``require_admin``, or ``require_operator``): ``/auth/tokens*``, ``/auth/sessions*``,
  ``/auth/pair/*``, ``/auth/logout``, ``/admin/*``, ``/ops/*``, ``/wechat/*``,
  ``/leases/{id}/{decisions,adjustments}``, ``/inbox/{id}/action``, and ``/my/jobs``.
"""

from __future__ import annotations

from typing import Optional

from fastapi import Depends, HTTPException, Request

from labrack.services.auth import AuthContext, AuthService, SESSION_COOKIE_NAME
from labrack.store import OperationalStore


def get_store(request: Request) -> OperationalStore:
    return request.app.state.store


def get_auth_service(request: Request) -> AuthService:
    return request.app.state.auth_service


def _extract_bearer_token(request: Request) -> tuple[bool, Optional[str]]:
    auth_header = request.headers.get("authorization")
    if auth_header is None:
        return (False, None)
    parts = auth_header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        return (True, None)
    return (True, parts[1].strip())


def get_optional_auth(
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> Optional[AuthContext]:
    """Resolve authenticated caller from Bearer header or HttpOnly session cookie."""
    has_header, bearer = _extract_bearer_token(request)
    if has_header:
        if not bearer:
            return None
        return auth_service.authenticate_token(bearer)

    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token:
        return auth_service.authenticate_token(cookie_token)
    return None


def require_authenticated(
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> AuthContext:
    """Require any valid authenticated caller (web session, CLI, or agent token)."""
    has_header, bearer = _extract_bearer_token(request)
    if has_header:
        if not bearer:
            raise HTTPException(
                status_code=401, detail="Invalid Authorization Bearer header"
            )
        ctx = auth_service.authenticate_token(bearer)
        if ctx is None:
            raise HTTPException(
                status_code=401, detail="Invalid, expired, or revoked Bearer token"
            )
        return ctx

    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token:
        ctx = auth_service.authenticate_token(cookie_token)
        if ctx is not None:
            return ctx
        raise HTTPException(
            status_code=401, detail="Invalid, expired, or revoked session cookie"
        )

    raise HTTPException(status_code=401, detail="Authentication required")


def require_user(auth: AuthContext = Depends(require_authenticated)) -> AuthContext:
    """Allow standard user scopes (`web`, `cli`, `agent`); reject `admin_agent`."""
    if auth.scope not in {"web", "cli", "agent"}:
        raise HTTPException(status_code=403, detail="Use the administrator proposal API")
    return auth


def reject_agent_scope(
    auth: Optional[AuthContext] = Depends(get_optional_auth),
) -> Optional[AuthContext]:
    """Fail closed with HTTP 403 whenever an `agent` or `admin_agent` token is presented."""
    if auth is not None and auth.scope not in {"web", "cli"}:
        raise HTTPException(
            status_code=403,
            detail="Agent-scoped tokens are not permitted on this endpoint",
        )
    return auth


def require_non_agent_user(
    auth: AuthContext = Depends(require_user),
) -> AuthContext:
    """Require an authenticated human caller (`web` or `cli` scope; rejects `agent`)."""
    if auth.scope not in {"web", "cli"}:
        raise HTTPException(
            status_code=403,
            detail="Agent-scoped tokens are not permitted on this endpoint",
        )
    return auth


def require_admin(
    auth: AuthContext = Depends(require_non_agent_user),
) -> AuthContext:
    """Require an allowlisted administrator (`web` or `cli` scope)."""
    if not auth.is_admin:
        raise HTTPException(
            status_code=403, detail="Administrator allowlist privileges required"
        )
    return auth
