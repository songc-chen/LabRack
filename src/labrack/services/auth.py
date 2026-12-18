"""Authentication, browser pairing, and revocable token service (#04)."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Literal, Optional, Tuple

from labrack.adapters.ports import IdentityVerificationError, IdentityVerifierAdapter
from labrack.config import HelperConfig
from labrack.identity import IdentityResolver
from labrack.models import JobOwnerRef, OSIdentityAssertion
from labrack.schemas.auth import (
    AuthMeResponse,
    PairExchangeResponse,
    PairMintResponse,
    TokenCreateRequest,
    TokenCreateResponse,
    TokenInfoView,
)
from labrack.store import AuthTokenRecord, OperationalStore

ClockFn = Callable[[], datetime]

SESSION_COOKIE_NAME = "lab_session"
# Crockford-inspired unambiguous alphabet (omits 0, O, 1, I, l)
_PAIR_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_PAIR_CODE_LENGTH = 8


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def hash_secret(secret: str) -> str:
    """Return lowercase hex SHA-256 digest of a pairing code or auth token."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _bearer_hash(token: str) -> str:
    # Older servers reject only the literal "agent" scope. Keep these records
    # unreachable by their plain hex lookups during a rollback or rolling upgrade.
    return ("ops:" if token.startswith("lab_ops_") else "") + hash_secret(token)


def normalize_pairing_code(raw_code: str) -> str:
    return raw_code.strip().upper().replace("-", "").replace(" ", "")


class AuthUnauthorizedError(PermissionError):
    """Raised on missing, invalid, expired, or revoked credentials (HTTP 401)."""


class AuthForbiddenError(PermissionError):
    """Raised on unmapped local accounts or insufficient scope/role (HTTP 403)."""


class AuthNotFoundError(LookupError):
    """Raised when a target token/session does not exist (HTTP 404)."""


@dataclass(frozen=True)
class AuthContext:
    """Verified caller identity and token scope attached to an authenticated request."""

    user: JobOwnerRef
    is_admin: bool
    auth_kind: Literal["session", "bearer"]
    scope: Literal["web", "cli", "agent", "admin_agent"]
    token_id: str


class AuthService:
    """Manages zero-password #bind= browser pairing, HttpOnly sessions, and Bearer tokens."""

    def __init__(
        self,
        *,
        config: HelperConfig,
        store: OperationalStore,
        identity: IdentityResolver,
        verifier: IdentityVerifierAdapter,
        clock: ClockFn = _utc_now,
    ) -> None:
        self._config = config
        self._store = store
        self._identity = identity
        self._verifier = verifier
        self._clock = clock

    def mint_pairing_code(
        self,
        assertion: OSIdentityAssertion,
        *,
        request_base_url: Optional[str] = None,
    ) -> PairMintResponse:
        try:
            node_id, local_username = self._verifier.verify(assertion)
        except IdentityVerificationError as exc:
            raise AuthUnauthorizedError(str(exc)) from exc

        owner = self._identity.resolve(node_id, local_username)
        if not owner.is_mapped:
            raise AuthForbiddenError(
                "Local workstation account is not mapped in the configured user allowlist"
            )

        now = self._clock()
        ttl = timedelta(minutes=self._config.policy.pairing_code_ttl_minutes)
        expires_at = now + ttl
        code = "".join(
            secrets.choice(_PAIR_CODE_ALPHABET) for _ in range(_PAIR_CODE_LENGTH)
        )
        self._store.create_pairing_code(
            code_hash=hash_secret(code),
            user_id=owner.user_id,
            node_id=node_id,
            local_username=local_username,
            created_at=now,
            expires_at=expires_at,
        )

        configured_base = self._config.notifications.public_base_url
        base = (configured_base or request_base_url or "http://localhost:8000").rstrip(
            "/"
        )
        pairing_url = f"{base}/#bind={code}"
        return PairMintResponse(
            pairing_code=code,
            pairing_url=pairing_url,
            expires_at=expires_at,
            user=owner,
        )

    def exchange_pairing_code(
        self, *, code: str, label: str = "Browser session"
    ) -> Tuple[str, PairExchangeResponse]:
        normalized = normalize_pairing_code(code)
        if not normalized:
            raise AuthUnauthorizedError("Pairing code cannot be empty")

        now = self._clock()
        consumed = self._store.consume_pairing_code(hash_secret(normalized), now=now)
        if consumed is None:
            raise AuthUnauthorizedError("Invalid, expired, or already used pairing code")

        owner = self._identity.resolve_user_ref(consumed.user_id)
        if owner is None:
            raise AuthForbiddenError("User is not on the configured allowlist")

        plaintext_token = f"lab_sess_{secrets.token_urlsafe(32)}"
        token_id = f"tok_{secrets.token_hex(10)}"
        expires_at = now + timedelta(days=self._config.policy.session_inactivity_days)
        self._store.create_auth_token(
            token_id=token_id,
            token_hash=hash_secret(plaintext_token),
            user_id=owner.user_id,
            kind="session",
            scope="web",
            label=label.strip() or "Browser session",
            created_at=now,
            expires_at=expires_at,
        )
        response = PairExchangeResponse(
            authenticated=True,
            user=owner,
            is_admin=self._identity.is_admin(owner.user_id),
            expires_at=expires_at,
            token_id=token_id,
        )
        return plaintext_token, response

    def authenticate_token(self, plaintext_token: str) -> Optional[AuthContext]:
        if not plaintext_token:
            return None
        record = self._store.get_auth_token_by_hash(_bearer_hash(plaintext_token))
        if record is None:
            return None
        now = self._clock()
        if record.revoked_at is not None:
            return None
        if record.expires_at is not None and record.expires_at <= now:
            return None

        owner = self._identity.resolve_user_ref(record.user_id)
        if owner is None or (
            record.scope == "admin_agent" and not self._identity.is_admin(owner.user_id)
        ):
            return None

        next_expiry: Optional[datetime] = None
        if record.kind == "session":
            next_expiry = now + timedelta(
                days=self._config.policy.session_inactivity_days
            )
        self._store.touch_auth_token(
            record.token_id, last_used_at=now, expires_at=next_expiry
        )
        return AuthContext(
            user=owner,
            is_admin=self._identity.is_admin(owner.user_id),
            auth_kind=record.kind,
            scope=record.scope,
            token_id=record.token_id,
        )

    def get_me(self, auth: Optional[AuthContext]) -> AuthMeResponse:
        if auth is None:
            return AuthMeResponse(authenticated=False)
        return AuthMeResponse(
            authenticated=True,
            user=auth.user,
            is_admin=auth.is_admin,
            auth_kind=auth.auth_kind,
            scope=auth.scope,
        )

    def mint_bearer_token(
        self,
        request: TokenCreateRequest,
        *,
        caller: Optional[AuthContext] = None,
    ) -> TokenCreateResponse:
        if caller is not None and caller.scope not in {"web", "cli"}:
            raise AuthForbiddenError("Agent tokens cannot mint or manage auth tokens")

        owner: Optional[JobOwnerRef] = None
        if request.assertion is not None:
            try:
                node_id, local_username = self._verifier.verify(request.assertion)
            except IdentityVerificationError as exc:
                raise AuthUnauthorizedError(str(exc)) from exc
            resolved = self._identity.resolve(node_id, local_username)
            if not resolved.is_mapped:
                raise AuthForbiddenError(
                    "Local workstation account is not mapped in the configured user allowlist"
                )
            if caller is not None and caller.user.user_id != resolved.user_id:
                raise AuthForbiddenError(
                    "Authenticated caller does not match OS identity assertion owner"
                )
            owner = resolved
        elif caller is not None:
            owner = caller.user
        else:
            raise AuthUnauthorizedError(
                "Authentication or OS identity assertion required to mint a token"
            )

        now = self._clock()
        if request.scope == "admin_agent" and not self._identity.is_admin(owner.user_id):
            raise AuthForbiddenError("Administrator allowlist privileges required")
        prefix = {"cli": "lab_cli_", "agent": "lab_agt_", "admin_agent": "lab_ops_"}[request.scope]
        plaintext_token = f"{prefix}{secrets.token_urlsafe(32)}"
        token_id = f"tok_{secrets.token_hex(10)}"
        self._store.create_auth_token(
            token_id=token_id,
            token_hash=_bearer_hash(plaintext_token),
            user_id=owner.user_id,
            kind="bearer",
            scope=request.scope,
            label=request.label.strip(),
            created_at=now,
            expires_at=None,
        )
        return TokenCreateResponse(
            token_id=token_id,
            token=plaintext_token,
            scope=request.scope,
            label=request.label.strip(),
            created_at=now,
            expires_at=None,
            user=owner,
        )

    def list_tokens(
        self, *, user_id: str, current_token_id: Optional[str] = None
    ) -> List[TokenInfoView]:
        records = self._store.list_auth_tokens(user_id)
        return [
            self._to_token_view(record, current_token_id=current_token_id)
            for record in records
        ]

    def revoke_token(self, *, user_id: str, token_id: str) -> None:
        existing = self._store.get_auth_token_by_id(token_id)
        if existing is None:
            raise AuthNotFoundError(f"Token {token_id} not found")
        if existing.user_id != user_id:
            raise AuthForbiddenError("Cannot revoke another user's token or session")
        self._store.revoke_auth_token(
            token_id, user_id=user_id, revoked_at=self._clock()
        )

    def logout_session(self, cookie_token: Optional[str]) -> None:
        if not cookie_token:
            return
        record = self._store.get_auth_token_by_hash(hash_secret(cookie_token))
        if record is not None and record.kind == "session":
            self._store.revoke_auth_token(
                record.token_id, revoked_at=self._clock()
            )

    @staticmethod
    def _to_token_view(
        record: AuthTokenRecord, *, current_token_id: Optional[str]
    ) -> TokenInfoView:
        return TokenInfoView(
            token_id=record.token_id,
            kind=record.kind,
            scope=record.scope,
            label=record.label,
            created_at=record.created_at,
            last_used_at=record.last_used_at,
            expires_at=record.expires_at,
            revoked_at=record.revoked_at,
            is_current=(record.token_id == current_token_id),
        )
