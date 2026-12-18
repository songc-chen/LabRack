"""Authentication, browser pairing, and revocable token API schemas (#04)."""

from __future__ import annotations

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

from labrack.models import JobOwnerRef, OSIdentityAssertion


class PairMintRequest(OSIdentityAssertion):
    """OS identity assertion submitted by `lab auth web` to mint a pairing link."""


class PairMintResponse(BaseModel):
    """Single-use pairing code and `#bind=` URL returned to the CLI."""

    pairing_code: str
    pairing_url: str
    expires_at: datetime
    user: JobOwnerRef


class PairExchangeRequest(BaseModel):
    """One-time pairing code submitted by the browser to mint an HttpOnly session."""

    code: str = Field(min_length=4, max_length=32)
    label: str = Field(default="Browser session", min_length=1, max_length=120)


class PairExchangeResponse(BaseModel):
    """Authenticated browser session confirmation."""

    authenticated: bool = True
    user: JobOwnerRef
    is_admin: bool
    expires_at: datetime
    token_id: str


class AuthMeResponse(BaseModel):
    """Current caller authentication and role state."""

    authenticated: bool
    user: Optional[JobOwnerRef] = None
    is_admin: bool = False
    auth_kind: Optional[Literal["session", "bearer"]] = None
    scope: Optional[Literal["web", "cli", "agent", "admin_agent"]] = None


class TokenCreateRequest(BaseModel):
    """Mint a revocable CLI or AI Agent Bearer token."""

    scope: Literal["cli", "agent", "admin_agent"] = "cli"
    label: str = Field(min_length=1, max_length=120)
    assertion: Optional[OSIdentityAssertion] = None


class TokenCreateResponse(BaseModel):
    """One-time plaintext Bearer token response (never retrievable again)."""

    token_id: str
    token: str
    scope: Literal["cli", "agent", "admin_agent"]
    label: str
    created_at: datetime
    expires_at: Optional[datetime] = None
    user: JobOwnerRef


class TokenInfoView(BaseModel):
    """Sanitized session or Bearer token metadata (never includes plaintext or hash)."""

    token_id: str
    kind: Literal["session", "bearer"]
    scope: Literal["web", "cli", "agent", "admin_agent"]
    label: str
    created_at: datetime
    last_used_at: datetime
    expires_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    is_current: bool = False


class TokenListResponse(BaseModel):
    """List of the caller's sessions and Bearer tokens."""

    tokens: List[TokenInfoView]


class RevokeTokenResponse(BaseModel):
    """Immediate token revocation confirmation."""

    revoked: bool = True
    token_id: str


class LogoutResponse(BaseModel):
    """Session logout confirmation."""

    ok: bool = True
