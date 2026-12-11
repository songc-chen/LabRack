"""Production Route-2 / Route-1 OS identity verifier (SO_PEERCRED HMAC & MUNGE)."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Optional, Sequence, Tuple

from lab_helper.adapters.ports import IdentityVerificationError
from lab_helper.config import HelperConfig
from lab_helper.models import OSIdentityAssertion
from lab_helper.store import OperationalStore

ClockFn = Callable[[], datetime]
# Runner signature: (argv, input_text, timeout) -> CompletedProcess-like
MungeRunner = Callable[[Sequence[str], str, float], subprocess.CompletedProcess[str]]

_FRESHNESS_SECONDS = 60.0
_MIN_NON_SYSTEM_UID = 1000
_UNMUNGE_UID_RE = re.compile(r"^\s*([^\s(]+)\s*\((\d+)\)\s*$")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_peercred_hmac(
    secret: str,
    *,
    node_id: str,
    local_username: str,
    uid: int,
    issued_at_iso: str,
    nonce: str,
) -> str:
    """Compute canonical HMAC-SHA256 hex digest for an SO_PEERCRED assertion."""
    payload = f"{node_id}|{local_username}|{uid}|{issued_at_iso}|{nonce}"
    return hmac.new(
        secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _default_munge_runner(
    argv: Sequence[str], input_text: str, timeout: float
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        input=input_text,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
        timeout=timeout,
    )


def _parse_unmunge_output(stdout: str) -> Tuple[Optional[str], Optional[int], Optional[datetime], bool]:
    """Parse key-value metadata lines emitted by `unmunge`."""
    username: Optional[str] = None
    uid: Optional[int] = None
    encode_time: Optional[datetime] = None
    status_ok = False

    for raw_line in stdout.splitlines():
        if ":" not in raw_line:
            continue
        key, value = raw_line.split(":", 1)
        key_clean = key.strip().upper()
        val_clean = value.strip()

        if key_clean == "STATUS":
            status_ok = "success" in val_clean.lower() and "(0)" in val_clean
        elif key_clean == "UID":
            match = _UNMUNGE_UID_RE.match(val_clean)
            if match:
                username = match.group(1)
                uid = int(match.group(2))
            elif val_clean.isdigit():
                uid = int(val_clean)
        elif key_clean == "ENCODE_TIME":
            # Format example: "2026-12-10 03:00:00 +0000 (1796871600)" or ISO
            paren_idx = val_clean.rfind("(")
            if paren_idx != -1 and val_clean.endswith(")"):
                epoch_str = val_clean[paren_idx + 1 : -1].strip()
                if epoch_str.isdigit():
                    encode_time = datetime.fromtimestamp(int(epoch_str), tz=timezone.utc)
            if encode_time is None:
                try:
                    parsed = datetime.fromisoformat(val_clean)
                    encode_time = _to_utc(parsed)
                except ValueError:
                    encode_time = None

    return username, uid, encode_time, status_ok


class Route2IdentityVerifier:
    """Verifies SO_PEERCRED HMAC-SHA256 assertions and MUNGE credentials."""

    def __init__(
        self,
        config: HelperConfig,
        store: Optional[OperationalStore] = None,
        *,
        hmac_secret: Optional[str] = None,
        munge_runner: Optional[MungeRunner] = None,
        clock: ClockFn = _utc_now,
        timeout: float = 5.0,
    ) -> None:
        self._config = config
        self._store = store
        if hmac_secret is not None:
            self._hmac_secret: Optional[str] = hmac_secret.strip() or None
        elif config.helper_hmac_secret_env:
            env_val = os.environ.get(config.helper_hmac_secret_env, "").strip()
            self._hmac_secret = env_val or None
        else:
            self._hmac_secret = None

        self._munge_runner = munge_runner or _default_munge_runner
        self._clock = clock
        self._timeout = timeout
        self._nonce_lock = threading.Lock()
        self._seen_nonces: Dict[Tuple[str, str], datetime] = {}

    def verify(self, assertion: OSIdentityAssertion) -> Tuple[str, str]:
        if not assertion.node_id:
            raise IdentityVerificationError("OS identity assertion missing node_id")
        if not assertion.nonce or not assertion.proof:
            raise IdentityVerificationError(
                "OS identity assertion missing nonce or proof"
            )
        if assertion.issued_at.tzinfo is None:
            raise IdentityVerificationError(
                "OS identity assertion issued_at must be timezone-aware"
            )
        if assertion.uid is not None and assertion.uid < _MIN_NON_SYSTEM_UID:
            raise IdentityVerificationError(
                "OS identity assertion rejected for privileged or system UID (<1000)"
            )

        now = _to_utc(self._clock())
        issued_utc = _to_utc(assertion.issued_at)
        if abs((now - issued_utc).total_seconds()) > _FRESHNESS_SECONDS:
            raise IdentityVerificationError(
                "OS identity assertion expired or exceeded 60s clock skew limit"
            )

        if assertion.mechanism == "so_peercred":
            resolved_username = self._verify_peercred(assertion, issued_utc)
        elif assertion.mechanism == "munge":
            resolved_username = self._verify_munge(assertion, now)
        else:
            raise IdentityVerificationError(
                f"Unsupported OS identity assertion mechanism: {assertion.mechanism}"
            )

        self._record_nonce_or_raise(assertion.node_id, assertion.nonce, now, issued_utc)
        return (assertion.node_id, resolved_username)

    def _verify_peercred(
        self, assertion: OSIdentityAssertion, issued_utc: datetime
    ) -> str:
        if not self._hmac_secret:
            raise IdentityVerificationError(
                "SO_PEERCRED verification unavailable: helper_hmac_secret is not configured"
            )
        if not assertion.local_username:
            raise IdentityVerificationError(
                "SO_PEERCRED assertion missing local_username"
            )
        if assertion.uid is None:
            raise IdentityVerificationError("SO_PEERCRED assertion missing uid")
        if assertion.uid < _MIN_NON_SYSTEM_UID:
            raise IdentityVerificationError(
                "SO_PEERCRED assertion rejected for UID < 1000"
            )

        iso_candidates = [
            issued_utc.isoformat(),
            issued_utc.isoformat().replace("+00:00", "Z"),
            assertion.issued_at.isoformat(),
        ]
        matched = False
        for iso_str in dict.fromkeys(iso_candidates):
            expected = compute_peercred_hmac(
                self._hmac_secret,
                node_id=assertion.node_id,
                local_username=assertion.local_username,
                uid=assertion.uid,
                issued_at_iso=iso_str,
                nonce=assertion.nonce,
            )
            if hmac.compare_digest(assertion.proof, expected):
                matched = True
                break

        if not matched:
            raise IdentityVerificationError(
                "Invalid or tampered SO_PEERCRED HMAC proof"
            )
        return assertion.local_username

    def _verify_munge(self, assertion: OSIdentityAssertion, now: datetime) -> str:
        try:
            proc = self._munge_runner(["unmunge"], assertion.proof, self._timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise IdentityVerificationError(
                f"Failed executing unmunge verification: {exc}"
            ) from exc

        if proc.returncode != 0:
            raise IdentityVerificationError(
                f"MUNGE credential verification failed (exit {proc.returncode})"
            )

        munge_user, munge_uid, encode_time, status_ok = _parse_unmunge_output(
            proc.stdout
        )
        if not status_ok:
            raise IdentityVerificationError(
                "MUNGE credential status was not Success (0)"
            )
        if munge_uid is None or munge_uid < _MIN_NON_SYSTEM_UID:
            raise IdentityVerificationError(
                "MUNGE credential rejected for missing or system UID (<1000)"
            )
        if assertion.uid is not None and assertion.uid != munge_uid:
            raise IdentityVerificationError(
                "MUNGE credential UID does not match assertion UID"
            )
        if encode_time is not None:
            if abs((now - encode_time).total_seconds()) > _FRESHNESS_SECONDS:
                raise IdentityVerificationError(
                    "MUNGE credential exceeded 60s freshness window"
                )
        if assertion.local_username and munge_user:
            if assertion.local_username != munge_user:
                raise IdentityVerificationError(
                    "MUNGE credential user does not match assertion local_username"
                )

        resolved = munge_user or assertion.local_username
        if not resolved:
            raise IdentityVerificationError(
                "MUNGE credential missing local_username"
            )
        return resolved

    def _record_nonce_or_raise(
        self,
        node_id: str,
        nonce: str,
        now: datetime,
        issued_utc: Optional[datetime] = None,
    ) -> None:
        anchor = max(now, issued_utc) if issued_utc is not None else now
        expires_at = anchor + timedelta(seconds=_FRESHNESS_SECONDS)
        if self._store is not None:
            fresh = self._store.record_assertion_nonce(
                node_id=node_id,
                nonce=nonce,
                expires_at=expires_at,
                now=now,
            )
        else:
            with self._nonce_lock:
                self._seen_nonces = {
                    k: exp for k, exp in self._seen_nonces.items() if exp > now
                }
                key = (node_id, nonce)
                fresh = key not in self._seen_nonces
                if fresh:
                    self._seen_nonces[key] = expires_at

        if not fresh:
            raise IdentityVerificationError(
                "OS identity assertion nonce already used (replay rejected)"
            )
