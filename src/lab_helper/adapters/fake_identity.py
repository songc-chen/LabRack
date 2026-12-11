"""Deterministic in-memory Fake OS Identity Verifier for Seam 1 testing."""

from __future__ import annotations

import hmac
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Optional, Tuple

from lab_helper.adapters.ports import IdentityVerificationError
from lab_helper.models import OSIdentityAssertion
from lab_helper.store import OperationalStore

ClockFn = Callable[[], datetime]
_FRESHNESS_SECONDS = 60.0


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class FakeIdentityVerifierAdapter:
    """Seam 1 deterministic OS identity verifier simulating SO_PEERCRED / MUNGE."""

    def __init__(
        self,
        store: Optional[OperationalStore] = None,
        *,
        clock: ClockFn = _utc_now,
    ) -> None:
        self._store = store
        self._clock = clock
        self._registered_proofs: Dict[str, Tuple[str, str]] = {}
        self._nonce_lock = threading.Lock()
        self._seen_nonces: Dict[Tuple[str, str], datetime] = {}

    @staticmethod
    def make_proof(
        *,
        node_id: str,
        local_username: str,
        nonce: str,
        issued_at: datetime,
        uid: Optional[int] = None,
    ) -> str:
        """Build a deterministic fake proof matching FakeIdentityVerifierAdapter."""
        if uid is not None:
            return (
                f"fake-peercred:{node_id}:{local_username}:{uid}:"
                f"{nonce}:{issued_at.isoformat()}"
            )
        ts = int(_to_utc(issued_at).timestamp())
        return f"fake-peercred:{node_id}:{local_username}:{ts}:{nonce}"

    def register_proof(self, proof: str, node_id: str, local_username: str) -> None:
        """Register an explicit deterministic proof -> (node_id, local_username)."""
        self._registered_proofs[proof] = (node_id, local_username)

    def verify(self, assertion: OSIdentityAssertion) -> Tuple[str, str]:
        if not assertion.node_id or not assertion.local_username:
            raise IdentityVerificationError(
                "OS identity assertion missing node_id or local_username"
            )
        if not assertion.nonce or not assertion.proof:
            raise IdentityVerificationError(
                "OS identity assertion missing nonce or proof"
            )
        if assertion.uid is not None and assertion.uid < 1000:
            raise IdentityVerificationError(
                "OS identity assertion rejected for privileged or system UID (<1000)"
            )
        if assertion.issued_at.tzinfo is None:
            raise IdentityVerificationError(
                "OS identity assertion issued_at must be timezone-aware"
            )

        now = _to_utc(self._clock())
        issued_utc = _to_utc(assertion.issued_at)
        if abs((now - issued_utc).total_seconds()) > _FRESHNESS_SECONDS:
            raise IdentityVerificationError(
                "OS identity assertion expired or exceeded 60s clock skew limit"
            )

        if not self._matches_proof(assertion, issued_utc):
            raise IdentityVerificationError("Invalid or tampered OS identity proof")

        expires_at = max(now, issued_utc) + timedelta(seconds=_FRESHNESS_SECONDS)
        if self._store is not None:
            fresh = self._store.record_assertion_nonce(
                node_id=assertion.node_id,
                nonce=assertion.nonce,
                expires_at=expires_at,
                now=now,
            )
        else:
            with self._nonce_lock:
                self._seen_nonces = {
                    k: exp for k, exp in self._seen_nonces.items() if exp > now
                }
                key = (assertion.node_id, assertion.nonce)
                fresh = key not in self._seen_nonces
                if fresh:
                    self._seen_nonces[key] = expires_at

        if not fresh:
            raise IdentityVerificationError(
                "OS identity assertion nonce already used (replay rejected)"
            )

        return (assertion.node_id, assertion.local_username)

    def _matches_proof(
        self, assertion: OSIdentityAssertion, issued_utc: datetime
    ) -> bool:
        assert assertion.local_username is not None

        for reg_proof, (reg_node, reg_user) in self._registered_proofs.items():
            if hmac.compare_digest(assertion.proof, reg_proof):
                return (
                    reg_node == assertion.node_id
                    and reg_user == assertion.local_username
                )

        ts_proof = (
            f"fake-peercred:{assertion.node_id}:{assertion.local_username}:"
            f"{int(issued_utc.timestamp())}:{assertion.nonce}"
        )
        if hmac.compare_digest(assertion.proof, ts_proof):
            return True

        if assertion.uid is not None:
            iso_candidates = {
                assertion.issued_at.isoformat(),
                issued_utc.isoformat(),
                issued_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            for iso_val in iso_candidates:
                uid_proof = (
                    f"fake-peercred:{assertion.node_id}:{assertion.local_username}:"
                    f"{assertion.uid}:{assertion.nonce}:{iso_val}"
                )
                if hmac.compare_digest(assertion.proof, uid_proof):
                    return True

        return False
