"""Operational SQLite persistence store for the Thin Helper Layer.

Stores operational helper state only (pairing codes, hashed auth tokens,
nonce replay protection, owner-private templates, swap/yield/admin workflows,
audit log, 1-to-1 inbox notifications, patrol dedup state, and fairshare
accumulators). Never duplicates Slurm's resource-allocation ledger.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional

ClockFn = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_iso(dt: datetime) -> str:
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return aware.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _from_iso(value: Optional[str]) -> Optional[datetime]:
    if value is None:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _from_iso_req(value: str) -> datetime:
    dt = _from_iso(value)
    assert dt is not None
    return dt


# ---------------------------------------------------------------------------
# Typed store records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PairingCodeRecord:
    code_hash: str
    user_id: str
    node_id: str
    local_username: str
    created_at: datetime
    expires_at: datetime
    used_at: Optional[datetime] = None


@dataclass(frozen=True)
class AuthTokenRecord:
    token_id: str
    token_hash: str
    user_id: str
    kind: Literal["session", "bearer"]
    scope: Literal["web", "cli", "agent", "admin_agent"]
    label: str
    created_at: datetime
    last_used_at: datetime
    expires_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None


@dataclass(frozen=True)
class ManagedUserRecord:
    user_id: str
    display_name: str
    enabled: bool
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class JobTemplateRecord:
    template_id: str
    owner_user_id: str
    node_id: str
    local_username: str
    last_job_id: Optional[str]
    qos: str
    gpu_count: int
    cpus: int
    mem_gb: float
    walltime_minutes: int
    work_dir: str
    script_path: Optional[str]
    command: Optional[str]
    reservation_name: Optional[str]
    created_at: datetime
    updated_at: datetime
    partition: Optional[str] = None
    min_vram_gb: Optional[float] = None
    requested_cpus: Optional[int] = None
    requested_mem_gb: Optional[float] = None
    cpus_explicit: bool = True
    mem_explicit: bool = True


@dataclass(frozen=True)
class YieldResumeRecord:
    node_id: str
    job_id: str
    original_job_id: str
    owner_user_id: str
    after_job_id: Optional[str]
    yield_resume_offset: int
    remaining_walltime_minutes: int
    active: bool
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class YieldOverrideRecord:
    node_id: str
    job_id: str
    owner_user_id: str
    yield_offset: int
    active: bool
    updated_at: datetime


@dataclass(frozen=True)
class SwapAppliedOffsetRecord:
    node_id: str
    job_id: str
    swap_offset: int
    consent_tag: Optional[str]
    updated_at: datetime


@dataclass(frozen=True)
class SwapRequestRecord:
    swap_id: str
    node_id: str
    requester_user_id: str
    requester_job_id: str
    target_job_id: str
    kind: Literal["adjacent", "multihop", "running_handover"]
    reason_chip: Optional[str]
    note: Optional[str]
    bypassed_jobs: List[Dict[str, Any]]
    consents: Dict[str, str]
    status: Literal["pending", "applied", "declined", "expired", "aborted"]
    created_at: datetime
    expires_at: datetime
    resolved_at: Optional[datetime] = None
    requester_qos: str = "normal"
    target_qos: str = "normal"
    bypassed_job_qoses: Dict[str, str] = field(default_factory=dict)
    stage: Literal["pending_peers", "running_owner"] = "pending_peers"
    running_target_owner_user_id: Optional[str] = None
    running_owner_decision: Optional[Literal["pending", "yielded_requeued", "not_now"]] = None
    phase2_started_at: Optional[datetime] = None
    requeued_job_id: Optional[str] = None


@dataclass(frozen=True)
class AdminRequestRecord:
    request_id: str
    kind: Literal["priority", "walltime", "reservation"]
    requester_user_id: str
    node_id: str
    job_id: Optional[str]
    requested_qos: Optional[str]
    requested_walltime_minutes: Optional[int]
    collaborators: List[str]
    gpu_count: Optional[int]
    whole_node: bool
    start_time: Optional[datetime]
    end_time: Optional[datetime]
    duration_hours: Optional[int]
    reason: str
    status: Literal["pending", "approved", "declined", "cancelled"]
    reviewed_by: Optional[str]
    review_note: Optional[str]
    created_reservation_name: Optional[str]
    created_at: datetime
    reviewed_at: Optional[datetime] = None
    original_walltime_minutes: Optional[int] = None


@dataclass(frozen=True)
class AuditLogRecord:
    audit_id: str
    actor_user_id: str
    action: str
    node_id: Optional[str]
    target_id: str
    reason: Optional[str]
    details: Dict[str, Any]
    created_at: datetime


@dataclass(frozen=True)
class NotificationRecord:
    message_id: str
    recipient_user_id: str
    channel: str
    category: str
    title: str
    body: str
    deep_link: Optional[str]
    action_type: Optional[str]
    action_payload: Dict[str, Any]
    status: Literal["unread", "read", "acted", "dismissed"]
    created_at: datetime
    acted_at: Optional[datetime] = None


@dataclass(frozen=True)
class NotificationPrefsRecord:
    user_id: str
    inbox_enabled: bool
    wecom_user_id: Optional[str]
    wxpusher_uid: Optional[str]
    email: Optional[str]
    enabled_channels: List[str]
    updated_at: datetime


@dataclass(frozen=True)
class PatrolStateRecord:
    dedup_key: str
    category: str
    node_id: str
    target_id: str
    first_seen_at: datetime
    last_notified_at: Optional[datetime]
    snoozed_until: Optional[datetime]
    consecutive_samples: int
    updated_at: datetime


@dataclass(frozen=True)
class FairshareAccumulatorRecord:
    user_id: str
    decayed_gpu_minutes: float
    last_updated_at: datetime


@dataclass(frozen=True)
class JobGpuMetricsRecord:
    node_id: str
    job_id: str
    sample_count: int
    active_samples: int
    util_sum: float
    vram_sum_gb: float
    vram_total_gb: float
    power_sum_watts: float
    first_seen_at: datetime
    last_seen_at: datetime


@dataclass(frozen=True)
class WeChatBindingRecord:
    owner_user_id: str
    ilink_user_id: str
    bot_token: str
    bot_id: Optional[str]
    base_url: str
    context_token: Optional[str]
    context_updated_at: Optional[datetime]
    get_updates_buf: str
    created_at: datetime
    updated_at: datetime
    revoked_at: Optional[datetime] = None


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pairing_codes (
    code_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    local_username TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);

CREATE TABLE IF NOT EXISTS used_assertion_nonces (
    node_id TEXT NOT NULL,
    nonce TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY(node_id, nonce)
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    token_id TEXT PRIMARY KEY,
    token_hash TEXT UNIQUE NOT NULL,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('session','bearer')),
    scope TEXT NOT NULL CHECK(scope IN ('web','cli','agent')),
    label TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL,
    expires_at TEXT,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS ops_proposals (
    proposal_id TEXT PRIMARY KEY,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
);

CREATE TABLE IF NOT EXISTS job_templates (
    template_id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    local_username TEXT NOT NULL,
    last_job_id TEXT,
    qos TEXT NOT NULL,
    gpu_count INTEGER NOT NULL,
    cpus INTEGER NOT NULL,
    mem_gb REAL NOT NULL,
    walltime_minutes INTEGER NOT NULL,
    work_dir TEXT NOT NULL,
    script_path TEXT,
    command TEXT,
    reservation_name TEXT,
    partition TEXT,
    min_vram_gb REAL,
    requested_cpus INTEGER,
    requested_mem_gb REAL,
    cpus_explicit INTEGER NOT NULL DEFAULT 1,
    mem_explicit INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS yield_overrides (
    node_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    yield_offset INTEGER NOT NULL,
    active INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(node_id, job_id)
);

CREATE TABLE IF NOT EXISTS yield_resume_overrides (
    node_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    original_job_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    after_job_id TEXT,
    yield_resume_offset INTEGER NOT NULL,
    remaining_walltime_minutes INTEGER NOT NULL,
    active INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(node_id, job_id)
);

CREATE TABLE IF NOT EXISTS swap_applied_offsets (
    node_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    swap_offset INTEGER NOT NULL,
    consent_tag TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(node_id, job_id)
);

CREATE TABLE IF NOT EXISTS swap_requests (
    swap_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    requester_user_id TEXT NOT NULL,
    requester_job_id TEXT NOT NULL,
    target_job_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('adjacent','multihop','running_handover')),
    reason_chip TEXT,
    note TEXT,
    bypassed_jobs_json TEXT NOT NULL,
    consents_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','applied','declined','expired','aborted')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    resolved_at TEXT,
    requester_qos TEXT NOT NULL DEFAULT 'normal',
    target_qos TEXT NOT NULL DEFAULT 'normal',
    bypassed_job_qoses_json TEXT NOT NULL DEFAULT '{}',
    stage TEXT NOT NULL DEFAULT 'pending_peers',
    running_target_owner_user_id TEXT,
    running_owner_decision TEXT,
    phase2_started_at TEXT,
    requeued_job_id TEXT
);

CREATE TABLE IF NOT EXISTS admin_requests (
    request_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('priority','walltime','reservation')),
    requester_user_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    job_id TEXT,
    requested_qos TEXT,
    requested_walltime_minutes INTEGER,
    original_walltime_minutes INTEGER,
    collaborators_json TEXT NOT NULL,
    gpu_count INTEGER,
    whole_node INTEGER NOT NULL DEFAULT 0,
    start_time TEXT,
    end_time TEXT,
    duration_hours INTEGER,
    reason TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','approved','declined','cancelled')),
    reviewed_by TEXT,
    review_note TEXT,
    created_reservation_name TEXT,
    created_at TEXT NOT NULL,
    reviewed_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    audit_id TEXT PRIMARY KEY,
    actor_user_id TEXT NOT NULL,
    action TEXT NOT NULL,
    node_id TEXT,
    target_id TEXT NOT NULL,
    reason TEXT,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    message_id TEXT PRIMARY KEY,
    recipient_user_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    deep_link TEXT,
    action_type TEXT,
    action_payload_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('unread','read','acted','dismissed')),
    created_at TEXT NOT NULL,
    acted_at TEXT
);

CREATE TABLE IF NOT EXISTS notification_prefs (
    user_id TEXT PRIMARY KEY,
    inbox_enabled INTEGER NOT NULL DEFAULT 1,
    wecom_user_id TEXT,
    wxpusher_uid TEXT,
    email TEXT,
    enabled_channels_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS patrol_state (
    dedup_key TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    node_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_notified_at TEXT,
    snoozed_until TEXT,
    consecutive_samples INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fairshare_accumulators (
    user_id TEXT PRIMARY KEY,
    decayed_gpu_minutes REAL NOT NULL,
    last_updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS managed_users (
    user_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS managed_user_aliases (
    user_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    local_username TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, node_id),
    UNIQUE (node_id, local_username)
);

CREATE TABLE IF NOT EXISTS fairshare_recorded_slices (
    slice_minute TEXT NOT NULL,
    node_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    PRIMARY KEY(slice_minute, node_id, job_id)
);

CREATE TABLE IF NOT EXISTS wechat_bindings (
    owner_user_id TEXT PRIMARY KEY,
    ilink_user_id TEXT NOT NULL,
    bot_token TEXT NOT NULL,
    bot_id TEXT,
    base_url TEXT NOT NULL,
    context_token TEXT,
    context_updated_at TEXT,
    get_updates_buf TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_wechat_bindings_active_ilink
    ON wechat_bindings(ilink_user_id) WHERE revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS wechat_seen_messages (
    message_id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL,
    seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wechat_seen_messages_seen_at
    ON wechat_seen_messages(seen_at);

CREATE TABLE IF NOT EXISTS job_gpu_metrics (
    node_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    sample_count INTEGER NOT NULL DEFAULT 0,
    active_samples INTEGER NOT NULL DEFAULT 0,
    util_sum REAL NOT NULL DEFAULT 0.0,
    vram_sum_gb REAL NOT NULL DEFAULT 0.0,
    vram_total_gb REAL NOT NULL DEFAULT 0.0,
    power_sum_watts REAL NOT NULL DEFAULT 0.0,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY(node_id, job_id)
);
CREATE INDEX IF NOT EXISTS idx_job_gpu_metrics_last_seen_at
    ON job_gpu_metrics(last_seen_at);
"""


class OperationalStore:
    """Thread-safe stdlib SQLite store for Thin Helper operational state."""

    def __init__(
        self,
        sqlite_path: Optional[str] = None,
        *,
        clock: ClockFn = _utc_now,
    ) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._is_memory = sqlite_path is None or sqlite_path == ":memory:"
        if self._is_memory:
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        else:
            db_path = Path(sqlite_path)
            db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                str(db_path), timeout=10.0, check_same_thread=False
            )

        try:
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            if not self._is_memory:
                for attempt in range(5):
                    try:
                        self._conn.execute("PRAGMA journal_mode=WAL;")
                        break
                    except sqlite3.OperationalError as exc:
                        if "locked" not in str(exc).lower() or attempt == 4:
                            raise
                        time.sleep(0.05 * (attempt + 1))
            with self._lock:
                for attempt in range(5):
                    try:
                        with self._conn:
                            self._conn.executescript(_SCHEMA_SQL)
                            self._run_migrations()
                            self._resolve_admin_cards()
                        break
                    except sqlite3.OperationalError as exc:
                        if "locked" not in str(exc).lower() or attempt == 4:
                            raise
                        time.sleep(0.05 * (attempt + 1))
        except Exception:
            self._conn.close()
            raise

    def _run_migrations(self) -> None:
        if not any(
            row["name"] == "original_walltime_minutes"
            for row in self._conn.execute("PRAGMA table_info(admin_requests)")
        ):
            self._conn.execute("ALTER TABLE admin_requests ADD COLUMN original_walltime_minutes INTEGER")

        # Preserve legacy token and Inbox readers, including revoked and acted rows.
        self._conn.execute(
            "UPDATE auth_tokens SET scope='agent' WHERE scope='admin_agent' "
            "AND token_hash LIKE 'ops:%'"
        )
        self._conn.execute(
            "UPDATE notifications SET category='admin_request' WHERE category='ops_review'"
        )

        tpl_cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(job_templates)").fetchall()
        }
        for col_name, col_ddl in (
            ("partition", "TEXT"),
            ("min_vram_gb", "REAL"),
            ("requested_cpus", "INTEGER"),
            ("requested_mem_gb", "REAL"),
            ("cpus_explicit", "INTEGER NOT NULL DEFAULT 1"),
            ("mem_explicit", "INTEGER NOT NULL DEFAULT 1"),
        ):
            if col_name not in tpl_cols:
                self._conn.execute(
                    f"ALTER TABLE job_templates ADD COLUMN {col_name} {col_ddl};"
                )

        swap_cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(swap_requests)").fetchall()
        }
        for col_name, col_ddl in (
            ("requester_qos", "TEXT NOT NULL DEFAULT 'normal'"),
            ("target_qos", "TEXT NOT NULL DEFAULT 'normal'"),
            ("bypassed_job_qoses_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("stage", "TEXT NOT NULL DEFAULT 'pending_peers'"),
            ("running_target_owner_user_id", "TEXT"),
            ("running_owner_decision", "TEXT"),
            ("phase2_started_at", "TEXT"),
            ("requeued_job_id", "TEXT"),
        ):
            if col_name not in swap_cols:
                self._conn.execute(
                    f"ALTER TABLE swap_requests ADD COLUMN {col_name} {col_ddl};"
                )

        # Upgrade legacy CHECK(kind IN ('adjacent','multihop')) constraint atomically.
        tbl_row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='swap_requests'"
        ).fetchone()
        if tbl_row is not None and "running_handover" not in (tbl_row["sql"] or ""):
            self._conn.commit()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DROP TABLE IF EXISTS swap_requests_v2")
                self._conn.execute(
                    """
                    CREATE TABLE swap_requests_v2 (
                        swap_id TEXT PRIMARY KEY,
                        node_id TEXT NOT NULL,
                        requester_user_id TEXT NOT NULL,
                        requester_job_id TEXT NOT NULL,
                        target_job_id TEXT NOT NULL,
                        kind TEXT NOT NULL CHECK(kind IN ('adjacent','multihop','running_handover')),
                        reason_chip TEXT,
                        note TEXT,
                        bypassed_jobs_json TEXT NOT NULL,
                        consents_json TEXT NOT NULL,
                        status TEXT NOT NULL CHECK(status IN ('pending','applied','declined','expired','aborted')),
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        resolved_at TEXT,
                        requester_qos TEXT NOT NULL DEFAULT 'normal',
                        target_qos TEXT NOT NULL DEFAULT 'normal',
                        bypassed_job_qoses_json TEXT NOT NULL DEFAULT '{}',
                        stage TEXT NOT NULL DEFAULT 'pending_peers',
                        running_target_owner_user_id TEXT,
                        running_owner_decision TEXT,
                        phase2_started_at TEXT,
                        requeued_job_id TEXT
                    )
                    """
                )
                self._conn.execute(
                    """
                    INSERT INTO swap_requests_v2 (
                        swap_id, node_id, requester_user_id, requester_job_id,
                        target_job_id, kind, reason_chip, note,
                        bypassed_jobs_json, consents_json, status,
                        created_at, expires_at, resolved_at,
                        requester_qos, target_qos, bypassed_job_qoses_json,
                        stage, running_target_owner_user_id, running_owner_decision,
                        phase2_started_at, requeued_job_id
                    )
                    SELECT
                        swap_id, node_id, requester_user_id, requester_job_id,
                        target_job_id,
                        CASE
                            WHEN kind IN ('adjacent','multihop','running_handover') THEN kind
                            ELSE 'adjacent'
                        END,
                        reason_chip, note,
                        bypassed_jobs_json, consents_json,
                        CASE
                            WHEN status IN ('pending','applied','declined','expired','aborted') THEN status
                            ELSE 'expired'
                        END,
                        created_at, expires_at, resolved_at,
                        requester_qos, target_qos, bypassed_job_qoses_json,
                        stage, running_target_owner_user_id, running_owner_decision,
                        phase2_started_at, requeued_job_id
                    FROM swap_requests
                    """
                )
                self._conn.execute("DROP TABLE swap_requests")
                self._conn.execute(
                    "ALTER TABLE swap_requests_v2 RENAME TO swap_requests"
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # 1. Pairing codes
    # ------------------------------------------------------------------

    def create_pairing_code(
        self,
        *,
        code_hash: str,
        user_id: str,
        node_id: str,
        local_username: str,
        created_at: datetime,
        expires_at: datetime,
    ) -> PairingCodeRecord:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO pairing_codes (
                    code_hash, user_id, node_id, local_username,
                    created_at, expires_at, used_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    code_hash,
                    user_id,
                    node_id,
                    local_username,
                    _to_iso(created_at),
                    _to_iso(expires_at),
                ),
            )
        return PairingCodeRecord(
            code_hash=code_hash,
            user_id=user_id,
            node_id=node_id,
            local_username=local_username,
            created_at=created_at,
            expires_at=expires_at,
            used_at=None,
        )

    def consume_pairing_code(
        self, code_hash: str, *, now: Optional[datetime] = None
    ) -> Optional[PairingCodeRecord]:
        """Atomically mark a valid, unexpired, unused pairing code as used."""
        current = now or self._clock()
        now_iso = _to_iso(current)
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM pairing_codes WHERE code_hash = ?",
                (code_hash,),
            ).fetchone()
            if row is None:
                return None
            if row["used_at"] is not None:
                return None
            expires_at = _from_iso_req(row["expires_at"])
            if expires_at <= current:
                return None
            cur = self._conn.execute(
                """
                UPDATE pairing_codes
                SET used_at = ?
                WHERE code_hash = ? AND used_at IS NULL
                """,
                (now_iso, code_hash),
            )
            if cur.rowcount != 1:
                return None
        return PairingCodeRecord(
            code_hash=row["code_hash"],
            user_id=row["user_id"],
            node_id=row["node_id"],
            local_username=row["local_username"],
            created_at=_from_iso_req(row["created_at"]),
            expires_at=expires_at,
            used_at=current,
        )

    # ------------------------------------------------------------------
    # 2. Used assertion nonces (replay protection)
    # ------------------------------------------------------------------

    def record_assertion_nonce(
        self,
        *,
        node_id: str,
        nonce: str,
        expires_at: datetime,
        now: Optional[datetime] = None,
    ) -> bool:
        """Atomically record (node_id, nonce); return False if already seen."""
        current = now or self._clock()
        now_iso = _to_iso(current)
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM used_assertion_nonces WHERE expires_at <= ?",
                (now_iso,),
            )
            try:
                self._conn.execute(
                    """
                    INSERT INTO used_assertion_nonces (node_id, nonce, expires_at)
                    VALUES (?, ?, ?)
                    """,
                    (node_id, nonce, _to_iso(expires_at)),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    # ------------------------------------------------------------------
    # 3. Auth tokens (sessions & bearer tokens)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_token(row: sqlite3.Row) -> AuthTokenRecord:
        return AuthTokenRecord(
            token_id=row["token_id"],
            token_hash=row["token_hash"],
            user_id=row["user_id"],
            kind=row["kind"],
            scope="admin_agent" if row["scope"] == "agent" and row["token_hash"].startswith("ops:") else row["scope"],
            label=row["label"],
            created_at=_from_iso_req(row["created_at"]),
            last_used_at=_from_iso_req(row["last_used_at"]),
            expires_at=_from_iso(row["expires_at"]),
            revoked_at=_from_iso(row["revoked_at"]),
        )

    def create_auth_token(
        self,
        *,
        token_id: str,
        token_hash: str,
        user_id: str,
        kind: Literal["session", "bearer"],
        scope: Literal["web", "cli", "agent", "admin_agent"],
        label: str,
        created_at: datetime,
        expires_at: Optional[datetime] = None,
    ) -> AuthTokenRecord:
        created_iso = _to_iso(created_at)
        expires_iso = _to_iso(expires_at) if expires_at is not None else None
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO auth_tokens (
                    token_id, token_hash, user_id, kind, scope, label,
                    created_at, last_used_at, expires_at, revoked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    token_id,
                    token_hash,
                    user_id,
                    kind,
                    "agent" if scope == "admin_agent" else scope,
                    label,
                    created_iso,
                    created_iso,
                    expires_iso,
                ),
            )
        return AuthTokenRecord(
            token_id=token_id,
            token_hash=token_hash,
            user_id=user_id,
            kind=kind,
            scope=scope,
            label=label,
            created_at=created_at,
            last_used_at=created_at,
            expires_at=expires_at,
            revoked_at=None,
        )

    def get_auth_token_by_hash(self, token_hash: str) -> Optional[AuthTokenRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM auth_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        return self._row_to_token(row) if row is not None else None

    def get_auth_token_by_id(self, token_id: str) -> Optional[AuthTokenRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM auth_tokens WHERE token_id = ?",
                (token_id,),
            ).fetchone()
        return self._row_to_token(row) if row is not None else None

    def touch_auth_token(
        self,
        token_id: str,
        *,
        last_used_at: datetime,
        expires_at: Optional[datetime] = None,
    ) -> None:
        with self._lock, self._conn:
            if expires_at is not None:
                self._conn.execute(
                    """
                    UPDATE auth_tokens
                    SET last_used_at = ?, expires_at = ?
                    WHERE token_id = ?
                    """,
                    (_to_iso(last_used_at), _to_iso(expires_at), token_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE auth_tokens
                    SET last_used_at = ?
                    WHERE token_id = ?
                    """,
                    (_to_iso(last_used_at), token_id),
                )

    def list_auth_tokens(self, user_id: str) -> List[AuthTokenRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM auth_tokens
                WHERE user_id = ?
                ORDER BY created_at DESC
                """,
                (user_id,),
            ).fetchall()
        return [self._row_to_token(r) for r in rows]

    def revoke_auth_token(
        self,
        token_id: str,
        *,
        user_id: Optional[str] = None,
        revoked_at: Optional[datetime] = None,
    ) -> bool:
        when = _to_iso(revoked_at or self._clock())
        with self._lock, self._conn:
            if user_id is not None:
                cur = self._conn.execute(
                    """
                    UPDATE auth_tokens
                    SET revoked_at = COALESCE(revoked_at, ?)
                    WHERE token_id = ? AND user_id = ?
                    """,
                    (when, token_id, user_id),
                )
            else:
                cur = self._conn.execute(
                    """
                    UPDATE auth_tokens
                    SET revoked_at = COALESCE(revoked_at, ?)
                    WHERE token_id = ?
                    """,
                    (when, token_id),
                )
            return cur.rowcount > 0

    def revoke_all_user_auth_tokens(
        self,
        user_id: str,
        *,
        revoked_at: Optional[datetime] = None,
    ) -> int:
        when = _to_iso(revoked_at or self._clock())
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE auth_tokens
                SET revoked_at = ?
                WHERE user_id = ? AND revoked_at IS NULL
                """,
                (when, user_id),
            )
            return int(cur.rowcount or 0)

    # ------------------------------------------------------------------
    # 4. Job templates (owner-private Re-run history)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_template(row: sqlite3.Row) -> JobTemplateRecord:
        return JobTemplateRecord(
            template_id=row["template_id"],
            owner_user_id=row["owner_user_id"],
            node_id=row["node_id"],
            local_username=row["local_username"],
            last_job_id=row["last_job_id"],
            qos=row["qos"],
            gpu_count=int(row["gpu_count"]),
            cpus=int(row["cpus"]),
            mem_gb=float(row["mem_gb"]),
            walltime_minutes=int(row["walltime_minutes"]),
            work_dir=row["work_dir"],
            script_path=row["script_path"],
            command=row["command"],
            reservation_name=row["reservation_name"],
            created_at=_from_iso_req(row["created_at"]),
            updated_at=_from_iso_req(row["updated_at"]),
            partition=row["partition"],
            min_vram_gb=(
                float(row["min_vram_gb"])
                if row["min_vram_gb"] is not None
                else None
            ),
            requested_cpus=(
                int(row["requested_cpus"])
                if row["requested_cpus"] is not None
                else None
            ),
            requested_mem_gb=(
                float(row["requested_mem_gb"])
                if row["requested_mem_gb"] is not None
                else None
            ),
            cpus_explicit=bool(int(row["cpus_explicit"])),
            mem_explicit=bool(int(row["mem_explicit"])),
        )

    def upsert_job_template(self, record: JobTemplateRecord) -> JobTemplateRecord:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO job_templates (
                    template_id, owner_user_id, node_id, local_username,
                    last_job_id, qos, gpu_count, cpus, mem_gb,
                    walltime_minutes, work_dir, script_path, command,
                    reservation_name, partition, min_vram_gb,
                    requested_cpus, requested_mem_gb, cpus_explicit, mem_explicit,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(template_id) DO UPDATE SET
                    last_job_id = excluded.last_job_id,
                    qos = excluded.qos,
                    gpu_count = excluded.gpu_count,
                    cpus = excluded.cpus,
                    mem_gb = excluded.mem_gb,
                    walltime_minutes = excluded.walltime_minutes,
                    work_dir = excluded.work_dir,
                    script_path = excluded.script_path,
                    command = excluded.command,
                    reservation_name = excluded.reservation_name,
                    partition = excluded.partition,
                    min_vram_gb = excluded.min_vram_gb,
                    requested_cpus = excluded.requested_cpus,
                    requested_mem_gb = excluded.requested_mem_gb,
                    cpus_explicit = excluded.cpus_explicit,
                    mem_explicit = excluded.mem_explicit,
                    updated_at = excluded.updated_at
                """,
                (
                    record.template_id,
                    record.owner_user_id,
                    record.node_id,
                    record.local_username,
                    record.last_job_id,
                    record.qos,
                    record.gpu_count,
                    record.cpus,
                    record.mem_gb,
                    record.walltime_minutes,
                    record.work_dir,
                    record.script_path,
                    record.command,
                    record.reservation_name,
                    record.partition,
                    record.min_vram_gb,
                    record.requested_cpus,
                    record.requested_mem_gb,
                    1 if record.cpus_explicit else 0,
                    1 if record.mem_explicit else 0,
                    _to_iso(record.created_at),
                    _to_iso(record.updated_at),
                ),
            )
        return record

    def get_job_template(self, template_id: str) -> Optional[JobTemplateRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM job_templates WHERE template_id = ?",
                (template_id,),
            ).fetchone()
        return self._row_to_template(row) if row is not None else None

    def get_job_template_by_last_job(
        self,
        node_id: str,
        last_job_id: str,
        owner_user_id: Optional[str] = None,
    ) -> Optional[JobTemplateRecord]:
        with self._lock:
            if owner_user_id is not None:
                row = self._conn.execute(
                    """
                    SELECT * FROM job_templates
                    WHERE node_id = ? AND last_job_id = ? AND owner_user_id = ?
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (node_id, last_job_id, owner_user_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT * FROM job_templates
                    WHERE node_id = ? AND last_job_id = ?
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (node_id, last_job_id),
                ).fetchone()
        return self._row_to_template(row) if row is not None else None

    def list_job_templates(self, owner_user_id: str) -> List[JobTemplateRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM job_templates
                WHERE owner_user_id = ?
                ORDER BY updated_at DESC
                """,
                (owner_user_id,),
            ).fetchall()
        return [self._row_to_template(r) for r in rows]

    # ------------------------------------------------------------------
    # 5. Yield overrides
    # ------------------------------------------------------------------

    def set_yield_override(
        self,
        *,
        node_id: str,
        job_id: str,
        owner_user_id: str,
        yield_offset: int,
        active: bool,
        updated_at: Optional[datetime] = None,
    ) -> YieldOverrideRecord:
        when = updated_at or self._clock()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO yield_overrides (
                    node_id, job_id, owner_user_id, yield_offset, active, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id, job_id) DO UPDATE SET
                    owner_user_id = excluded.owner_user_id,
                    yield_offset = excluded.yield_offset,
                    active = excluded.active,
                    updated_at = excluded.updated_at
                """,
                (
                    node_id,
                    job_id,
                    owner_user_id,
                    yield_offset,
                    1 if active else 0,
                    _to_iso(when),
                ),
            )
        return YieldOverrideRecord(
            node_id=node_id,
            job_id=job_id,
            owner_user_id=owner_user_id,
            yield_offset=yield_offset,
            active=active,
            updated_at=when,
        )

    def get_yield_override(
        self, node_id: str, job_id: str
    ) -> Optional[YieldOverrideRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM yield_overrides WHERE node_id = ? AND job_id = ?",
                (node_id, job_id),
            ).fetchone()
        if row is None:
            return None
        return YieldOverrideRecord(
            node_id=row["node_id"],
            job_id=row["job_id"],
            owner_user_id=row["owner_user_id"],
            yield_offset=int(row["yield_offset"]),
            active=bool(row["active"]),
            updated_at=_from_iso_req(row["updated_at"]),
        )

    def list_active_yield_overrides(
        self, node_id: Optional[str] = None
    ) -> List[YieldOverrideRecord]:
        with self._lock:
            if node_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM yield_overrides WHERE node_id = ? AND active = 1",
                    (node_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM yield_overrides WHERE active = 1"
                ).fetchall()
        return [
            YieldOverrideRecord(
                node_id=r["node_id"],
                job_id=r["job_id"],
                owner_user_id=r["owner_user_id"],
                yield_offset=int(r["yield_offset"]),
                active=True,
                updated_at=_from_iso_req(r["updated_at"]),
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # 5b. Yield & re-queue resume overrides
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_yield_resume(row: sqlite3.Row) -> YieldResumeRecord:
        return YieldResumeRecord(
            node_id=row["node_id"],
            job_id=row["job_id"],
            original_job_id=row["original_job_id"],
            owner_user_id=row["owner_user_id"],
            after_job_id=row["after_job_id"],
            yield_resume_offset=int(row["yield_resume_offset"]),
            remaining_walltime_minutes=int(row["remaining_walltime_minutes"]),
            active=bool(row["active"]),
            created_at=_from_iso_req(row["created_at"]),
            updated_at=_from_iso_req(row["updated_at"]),
        )

    def upsert_yield_resume_override(
        self,
        *,
        node_id: str,
        job_id: str,
        original_job_id: str,
        owner_user_id: str,
        after_job_id: Optional[str],
        yield_resume_offset: int,
        remaining_walltime_minutes: int,
        active: bool,
        created_at: Optional[datetime] = None,
        updated_at: Optional[datetime] = None,
    ) -> YieldResumeRecord:
        now = self._clock()
        created = created_at or now
        updated = updated_at or now
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO yield_resume_overrides (
                    node_id, job_id, original_job_id, owner_user_id,
                    after_job_id, yield_resume_offset,
                    remaining_walltime_minutes, active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id, job_id) DO UPDATE SET
                    original_job_id = excluded.original_job_id,
                    owner_user_id = excluded.owner_user_id,
                    after_job_id = excluded.after_job_id,
                    yield_resume_offset = excluded.yield_resume_offset,
                    remaining_walltime_minutes = excluded.remaining_walltime_minutes,
                    active = excluded.active,
                    updated_at = excluded.updated_at
                """,
                (
                    node_id,
                    job_id,
                    original_job_id,
                    owner_user_id,
                    after_job_id,
                    yield_resume_offset,
                    remaining_walltime_minutes,
                    1 if active else 0,
                    _to_iso(created),
                    _to_iso(updated),
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM yield_resume_overrides WHERE node_id = ? AND job_id = ?",
                (node_id, job_id),
            ).fetchone()
        assert row is not None
        return self._row_to_yield_resume(row)

    def get_yield_resume_override(
        self, node_id: str, job_id: str
    ) -> Optional[YieldResumeRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM yield_resume_overrides WHERE node_id = ? AND job_id = ?",
                (node_id, job_id),
            ).fetchone()
        return self._row_to_yield_resume(row) if row is not None else None

    def list_active_yield_resume_overrides(
        self, node_id: Optional[str] = None
    ) -> List[YieldResumeRecord]:
        with self._lock:
            if node_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM yield_resume_overrides WHERE node_id = ? AND active = 1",
                    (node_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM yield_resume_overrides WHERE active = 1"
                ).fetchall()
        return [self._row_to_yield_resume(r) for r in rows]

    def clear_yield_resume_dependency(
        self,
        node_id: str,
        job_id: str,
        *,
        updated_at: Optional[datetime] = None,
    ) -> Optional[YieldResumeRecord]:
        when = _to_iso(updated_at or self._clock())
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE yield_resume_overrides
                SET after_job_id = NULL, updated_at = ?
                WHERE node_id = ? AND job_id = ?
                """,
                (when, node_id, job_id),
            )
            if cur.rowcount == 0:
                return None
        return self.get_yield_resume_override(node_id, job_id)

    def deactivate_yield_resume_override(
        self,
        node_id: str,
        job_id: str,
        *,
        updated_at: Optional[datetime] = None,
    ) -> Optional[YieldResumeRecord]:
        when = _to_iso(updated_at or self._clock())
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE yield_resume_overrides
                SET active = 0, updated_at = ?
                WHERE node_id = ? AND job_id = ?
                """,
                (when, node_id, job_id),
            )
            if cur.rowcount == 0:
                return None
        return self.get_yield_resume_override(node_id, job_id)

    # ------------------------------------------------------------------
    # 6. Swap applied offsets
    # ------------------------------------------------------------------

    def set_swap_applied_offset(
        self,
        *,
        node_id: str,
        job_id: str,
        swap_offset: int,
        consent_tag: Optional[str],
        updated_at: Optional[datetime] = None,
    ) -> SwapAppliedOffsetRecord:
        when = updated_at or self._clock()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO swap_applied_offsets (
                    node_id, job_id, swap_offset, consent_tag, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(node_id, job_id) DO UPDATE SET
                    swap_offset = excluded.swap_offset,
                    consent_tag = excluded.consent_tag,
                    updated_at = excluded.updated_at
                """,
                (node_id, job_id, swap_offset, consent_tag, _to_iso(when)),
            )
        return SwapAppliedOffsetRecord(
            node_id=node_id,
            job_id=job_id,
            swap_offset=swap_offset,
            consent_tag=consent_tag,
            updated_at=when,
        )

    def get_swap_applied_offset(
        self, node_id: str, job_id: str
    ) -> Optional[SwapAppliedOffsetRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM swap_applied_offsets WHERE node_id = ? AND job_id = ?",
                (node_id, job_id),
            ).fetchone()
        if row is None:
            return None
        return SwapAppliedOffsetRecord(
            node_id=row["node_id"],
            job_id=row["job_id"],
            swap_offset=int(row["swap_offset"]),
            consent_tag=row["consent_tag"],
            updated_at=_from_iso_req(row["updated_at"]),
        )

    def delete_swap_applied_offset(self, node_id: str, job_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM swap_applied_offsets WHERE node_id = ? AND job_id = ?",
                (node_id, job_id),
            )

    def delete_yield_override(self, node_id: str, job_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM yield_overrides WHERE node_id = ? AND job_id = ?",
                (node_id, job_id),
            )

    def delete_yield_resume_override(self, node_id: str, job_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM yield_resume_overrides WHERE node_id = ? AND job_id = ?",
                (node_id, job_id),
            )

    # ------------------------------------------------------------------
    # 7. Swap requests
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_swap_request(row: sqlite3.Row) -> SwapRequestRecord:
        bypassed_jobs = json.loads(row["bypassed_jobs_json"])
        raw_qoses = row["bypassed_job_qoses_json"]
        bypassed_job_qoses: Dict[str, str] = json.loads(raw_qoses) if raw_qoses else {}
        if not bypassed_job_qoses and bypassed_jobs:
            bypassed_job_qoses = {
                str(b["job_id"]): str(b.get("qos", "normal"))
                for b in bypassed_jobs
                if isinstance(b, dict) and b.get("job_id")
            }
        return SwapRequestRecord(
            swap_id=row["swap_id"],
            node_id=row["node_id"],
            requester_user_id=row["requester_user_id"],
            requester_job_id=row["requester_job_id"],
            target_job_id=row["target_job_id"],
            kind=row["kind"],
            reason_chip=row["reason_chip"],
            note=row["note"],
            bypassed_jobs=bypassed_jobs,
            consents=json.loads(row["consents_json"]),
            status=row["status"],
            created_at=_from_iso_req(row["created_at"]),
            expires_at=_from_iso_req(row["expires_at"]),
            resolved_at=_from_iso(row["resolved_at"]),
            requester_qos=row["requester_qos"],
            target_qos=row["target_qos"],
            bypassed_job_qoses=bypassed_job_qoses,
            stage=row["stage"] or "pending_peers",
            running_target_owner_user_id=row["running_target_owner_user_id"],
            running_owner_decision=row["running_owner_decision"],
            phase2_started_at=_from_iso(row["phase2_started_at"]),
            requeued_job_id=row["requeued_job_id"],
        )

    def create_swap_request(self, record: SwapRequestRecord) -> SwapRequestRecord:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO swap_requests (
                    swap_id, node_id, requester_user_id, requester_job_id,
                    target_job_id, kind, reason_chip, note,
                    bypassed_jobs_json, consents_json, status,
                    created_at, expires_at, resolved_at,
                    requester_qos, target_qos, bypassed_job_qoses_json,
                    stage, running_target_owner_user_id, running_owner_decision,
                    phase2_started_at, requeued_job_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.swap_id,
                    record.node_id,
                    record.requester_user_id,
                    record.requester_job_id,
                    record.target_job_id,
                    record.kind,
                    record.reason_chip,
                    record.note,
                    json.dumps(record.bypassed_jobs),
                    json.dumps(record.consents),
                    record.status,
                    _to_iso(record.created_at),
                    _to_iso(record.expires_at),
                    _to_iso(record.resolved_at) if record.resolved_at else None,
                    record.requester_qos,
                    record.target_qos,
                    json.dumps(record.bypassed_job_qoses),
                    record.stage,
                    record.running_target_owner_user_id,
                    record.running_owner_decision,
                    _to_iso(record.phase2_started_at) if record.phase2_started_at else None,
                    record.requeued_job_id,
                ),
            )
        return record

    def get_swap_request(self, swap_id: str) -> Optional[SwapRequestRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM swap_requests WHERE swap_id = ?",
                (swap_id,),
            ).fetchone()
        return self._row_to_swap_request(row) if row is not None else None

    def list_swap_requests(
        self, *, status: Optional[str] = None
    ) -> List[SwapRequestRecord]:
        with self._lock:
            if status is not None:
                rows = self._conn.execute(
                    "SELECT * FROM swap_requests WHERE status = ? ORDER BY created_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM swap_requests ORDER BY created_at DESC"
                ).fetchall()
        return [self._row_to_swap_request(r) for r in rows]

    def update_swap_request(
        self,
        swap_id: str,
        *,
        consents: Dict[str, str],
        status: Literal["pending", "applied", "declined", "expired", "aborted"],
        resolved_at: Optional[datetime] = None,
        expected_status: Optional[str] = None,
        stage: Optional[Literal["pending_peers", "running_owner"]] = None,
        expires_at: Optional[datetime] = None,
        running_owner_decision: Optional[
            Literal["pending", "yielded_requeued", "not_now"]
        ] = None,
        phase2_started_at: Optional[datetime] = None,
        requeued_job_id: Optional[str] = None,
    ) -> Optional[SwapRequestRecord]:
        with self._lock, self._conn:
            set_clauses = ["consents_json = ?", "status = ?", "resolved_at = ?"]
            params: List[Any] = [
                json.dumps(consents),
                status,
                _to_iso(resolved_at) if resolved_at else None,
            ]
            if stage is not None:
                set_clauses.append("stage = ?")
                params.append(stage)
            if expires_at is not None:
                set_clauses.append("expires_at = ?")
                params.append(_to_iso(expires_at))
            if running_owner_decision is not None:
                set_clauses.append("running_owner_decision = ?")
                params.append(running_owner_decision)
            if phase2_started_at is not None:
                set_clauses.append("phase2_started_at = ?")
                params.append(_to_iso(phase2_started_at))
            if requeued_job_id is not None:
                set_clauses.append("requeued_job_id = ?")
                params.append(requeued_job_id)

            params.append(swap_id)
            where_sql = "WHERE swap_id = ?"
            if expected_status is not None:
                where_sql += " AND status = ?"
                params.append(expected_status)

            cur = self._conn.execute(
                f"UPDATE swap_requests SET {', '.join(set_clauses)} {where_sql}",
                tuple(params),
            )
            if expected_status is not None and cur.rowcount != 1:
                return None
        return self.get_swap_request(swap_id)

    def mark_swap_notifications_status(
        self,
        swap_id: str,
        *,
        new_status: Literal["acted", "dismissed"],
        action_types: Optional[Sequence[str]] = None,
        recipient_user_id: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> int:
        """Mark unread/read inbox cards tied to `swap_id` as `acted` or `dismissed`."""
        current = now or self._clock()
        acted_iso = _to_iso(current)
        allowed_actions = set(action_types) if action_types is not None else None
        updated = 0
        with self._lock, self._conn:
            rows = self._conn.execute(
                """
                SELECT message_id, recipient_user_id, action_type, action_payload_json
                FROM notifications
                WHERE category = 'swap_request' AND status IN ('unread', 'read')
                """
            ).fetchall()
            for row in rows:
                if recipient_user_id and row["recipient_user_id"] != recipient_user_id:
                    continue
                if allowed_actions is not None and row["action_type"] not in allowed_actions:
                    continue
                try:
                    payload = json.loads(row["action_payload_json"])
                except Exception:
                    continue
                if payload.get("swap_id") != swap_id:
                    continue
                self._conn.execute(
                    """
                    UPDATE notifications
                    SET status = ?, acted_at = ?
                    WHERE message_id = ?
                    """,
                    (new_status, acted_iso, row["message_id"]),
                )
                updated += 1
        return updated

    def record_swap_consent(
        self,
        swap_id: str,
        *,
        actor_user_id: str,
        decision: Literal["agree", "not_now"],
        now: Optional[datetime] = None,
    ) -> tuple[Optional[SwapRequestRecord], str]:
        """Atomically record a peer's swap consent decision without lost updates.

        Returns `(record, outcome)` where `outcome` is one of:
        `"updated"`, `"not_found"`, `"not_consenter"`, `"not_pending"`, `"conflict"`.
        """
        current = now or self._clock()
        with self._lock:
            if not self._is_memory:
                self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM swap_requests WHERE swap_id = ?",
                    (swap_id,),
                ).fetchone()
                if row is None:
                    self._conn.rollback()
                    return None, "not_found"

                rec = self._row_to_swap_request(row)
                if actor_user_id not in rec.consents:
                    self._conn.rollback()
                    return rec, "not_consenter"
                if rec.status != "pending":
                    self._conn.rollback()
                    return rec, "not_pending"

                existing = rec.consents.get(actor_user_id)
                if existing not in {"pending", decision}:
                    self._conn.rollback()
                    return rec, "conflict"

                updated_consents = dict(rec.consents)
                updated_consents[actor_user_id] = decision
                new_status: Literal["pending", "declined"] = (
                    "declined" if decision == "not_now" else "pending"
                )
                resolved_at = current if decision == "not_now" else None
                cur = self._conn.execute(
                    """
                    UPDATE swap_requests
                    SET consents_json = ?, status = ?, resolved_at = ?
                    WHERE swap_id = ? AND status = 'pending'
                    """,
                    (
                        json.dumps(updated_consents),
                        new_status,
                        _to_iso(resolved_at) if resolved_at else None,
                        swap_id,
                    ),
                )
                if cur.rowcount != 1:
                    latest_row = self._conn.execute(
                        "SELECT * FROM swap_requests WHERE swap_id = ?",
                        (swap_id,),
                    ).fetchone()
                    self._conn.rollback()
                    latest = (
                        self._row_to_swap_request(latest_row)
                        if latest_row is not None
                        else None
                    )
                    return latest, "not_pending"

                updated_row = self._conn.execute(
                    "SELECT * FROM swap_requests WHERE swap_id = ?",
                    (swap_id,),
                ).fetchone()
                self._conn.commit()
                return (
                    self._row_to_swap_request(updated_row)
                    if updated_row is not None
                    else None
                ), "updated"
            except Exception:
                self._conn.rollback()
                raise

    # ------------------------------------------------------------------
    # 8. Admin requests
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_admin_request(row: sqlite3.Row) -> AdminRequestRecord:
        return AdminRequestRecord(
            request_id=row["request_id"],
            kind=row["kind"],
            requester_user_id=row["requester_user_id"],
            node_id=row["node_id"],
            job_id=row["job_id"],
            requested_qos=row["requested_qos"],
            requested_walltime_minutes=row["requested_walltime_minutes"],
            original_walltime_minutes=row["original_walltime_minutes"],
            collaborators=json.loads(row["collaborators_json"]),
            gpu_count=row["gpu_count"],
            whole_node=bool(row["whole_node"]),
            start_time=_from_iso(row["start_time"]),
            end_time=_from_iso(row["end_time"]),
            duration_hours=row["duration_hours"],
            reason=row["reason"],
            status=row["status"],
            reviewed_by=row["reviewed_by"],
            review_note=row["review_note"],
            created_reservation_name=row["created_reservation_name"],
            created_at=_from_iso_req(row["created_at"]),
            reviewed_at=_from_iso(row["reviewed_at"]),
        )

    def create_admin_request(self, record: AdminRequestRecord) -> AdminRequestRecord:
        with self._lock, self._conn:
            if record.kind == "walltime" and record.original_walltime_minutes is not None:
                pending = self._conn.execute(
                    """SELECT * FROM admin_requests WHERE status = 'pending'
                       AND kind = 'walltime' AND requester_user_id = ? AND node_id = ? AND job_id = ?
                       AND original_walltime_minutes = ? AND requested_walltime_minutes = ?
                       AND reason = ?""",
                    (record.requester_user_id, record.node_id, record.job_id,
                     record.original_walltime_minutes, record.requested_walltime_minutes,
                     record.reason),
                ).fetchone()
                if pending is not None:
                    return self._row_to_admin_request(pending)
            self._conn.execute(
                """
                INSERT INTO admin_requests (
                    request_id, kind, requester_user_id, node_id, job_id,
                    requested_qos, requested_walltime_minutes, collaborators_json,
                    gpu_count, whole_node, start_time, end_time, duration_hours,
                    reason, status, reviewed_by, review_note,
                    created_reservation_name, created_at, reviewed_at, original_walltime_minutes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.request_id,
                    record.kind,
                    record.requester_user_id,
                    record.node_id,
                    record.job_id,
                    record.requested_qos,
                    record.requested_walltime_minutes,
                    json.dumps(record.collaborators),
                    record.gpu_count,
                    1 if record.whole_node else 0,
                    _to_iso(record.start_time) if record.start_time else None,
                    _to_iso(record.end_time) if record.end_time else None,
                    record.duration_hours,
                    record.reason,
                    record.status,
                    record.reviewed_by,
                    record.review_note,
                    record.created_reservation_name,
                    _to_iso(record.created_at),
                    _to_iso(record.reviewed_at) if record.reviewed_at else None,
                    record.original_walltime_minutes,
                ),
            )
        return record

    def get_admin_request(self, request_id: str) -> Optional[AdminRequestRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM admin_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
        return self._row_to_admin_request(row) if row is not None else None

    def list_admin_requests(
        self, *, status: Optional[str] = None
    ) -> List[AdminRequestRecord]:
        with self._lock:
            if status is not None:
                rows = self._conn.execute(
                    "SELECT * FROM admin_requests WHERE status = ? ORDER BY created_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM admin_requests ORDER BY created_at DESC"
                ).fetchall()
        return [self._row_to_admin_request(r) for r in rows]

    def _resolve_admin_cards(self, request_id: Optional[str] = None) -> None:
        self._conn.execute(
            """
            UPDATE notifications AS n SET status='acted', acted_at=a.reviewed_at
            FROM admin_requests AS a
            WHERE n.category='admin_request' AND n.status IN ('unread','read')
              AND a.request_id=json_extract(n.action_payload_json,'$.request_id')
              AND a.status!='pending' AND (? IS NULL OR a.request_id=?)
            """,
            (request_id, request_id),
        )

    def update_admin_request(
        self,
        request_id: str,
        *,
        status: Literal["pending", "approved", "declined", "cancelled"],
        reviewed_by: Optional[str],
        review_note: Optional[str],
        created_reservation_name: Optional[str] = None,
        reviewed_at: Optional[datetime] = None,
    ) -> Optional[AdminRequestRecord]:
        when = reviewed_at or self._clock()
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE admin_requests
                SET status = ?, reviewed_by = ?, review_note = ?,
                    created_reservation_name = COALESCE(?, created_reservation_name),
                    reviewed_at = ?
                WHERE request_id = ?
                """,
                (
                    status,
                    reviewed_by,
                    review_note,
                    created_reservation_name,
                    _to_iso(when),
                    request_id,
                ),
            )
            if status != "pending":
                self._resolve_admin_cards(request_id)
        return self.get_admin_request(request_id)

    # ------------------------------------------------------------------
    # 9. Audit log (immutable)
    # ------------------------------------------------------------------

    def save_proposal(self, body: dict) -> None:
        pid = body["proposal_id"]
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO ops_proposals(proposal_id,body) VALUES (?,?)",
                (pid, json.dumps(body)),
            )
            self._conn.execute(
                "INSERT INTO notifications (message_id,recipient_user_id,channel,category,"
                "title,body,action_payload_json,status,created_at) "
                "VALUES (?,?,'inbox','admin_request',?,?,'{}','unread',?)",
                ("ops_" + pid, body["proposer"], "Administrator proposal awaiting review",
                 f"Inspect proposal {pid} with lab auth proposals. Expires in 30 minutes.",
                 _to_iso(self._clock())),
            )

    def _expire_proposals(self) -> None:
        now = self._clock()
        with self._lock, self._conn:
            if not self._conn.execute(
                "SELECT 1 FROM ops_proposals WHERE status='pending' "
                "AND json_extract(body,'$.exp')<=? LIMIT 1", (now.timestamp(),)
            ).fetchone():
                return
            expired = self._conn.execute(
                "UPDATE ops_proposals SET status='expired' WHERE status='pending' "
                "AND json_extract(body,'$.exp')<=? RETURNING proposal_id", (now.timestamp(),)
            ).fetchall()
            for row in expired:
                self._close_proposal_notice(row[0], "expired", now)

    def _close_proposal_notice(self, pid: str, status: str, now: datetime) -> None:
        self._conn.execute(
            "UPDATE notifications SET status=CASE WHEN status='dismissed' THEN status ELSE 'acted' END,"
            "acted_at=?,title=?,body=? WHERE message_id=?",
            (_to_iso(now), "Administrator review closed", f"Proposal {pid} was {status}.",
             "ops_" + pid),
        )

    def get_proposal(self, pid: str, status: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT body FROM ops_proposals WHERE proposal_id=? AND status=?", (pid, status)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def proposal_approval(self, pid: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT actor_user_id FROM audit_log WHERE target_id=? AND action='ops_approved'",
                (pid,),
            ).fetchone()
        return row[0] if row else None

    def pending_proposals(self) -> list[dict]:
        self._expire_proposals()
        with self._lock:
            return [json.loads(row[0]) for row in self._conn.execute(
                "SELECT body FROM ops_proposals WHERE status='pending'"
            )]

    def claim_proposal(self, proposal_id: str, status: str) -> bool:
        now = self._clock()
        with self._lock, self._conn:
            claimed = self._conn.execute(
                "UPDATE ops_proposals SET status=? WHERE proposal_id=? AND status='pending' "
                "AND json_extract(body,'$.exp')>?", (status, proposal_id, now.timestamp()),
            ).rowcount == 1
            if claimed:
                self._close_proposal_notice(proposal_id, "approved" if status == "consumed"
                                            else status, now)
            return claimed

    def append_audit_log(
        self,
        *,
        audit_id: str,
        actor_user_id: str,
        action: str,
        node_id: Optional[str],
        target_id: str,
        reason: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        created_at: Optional[datetime] = None,
    ) -> AuditLogRecord:
        when = created_at or self._clock()
        payload = details or {}
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO audit_log (
                    audit_id, actor_user_id, action, node_id,
                    target_id, reason, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_id,
                    actor_user_id,
                    action,
                    node_id,
                    target_id,
                    reason,
                    json.dumps(payload),
                    _to_iso(when),
                ),
            )
        return AuditLogRecord(
            audit_id=audit_id,
            actor_user_id=actor_user_id,
            action=action,
            node_id=node_id,
            target_id=target_id,
            reason=reason,
            details=payload,
            created_at=when,
        )

    def list_audit_log(self, *, limit: int = 100) -> List[AuditLogRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM audit_log ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            AuditLogRecord(
                audit_id=r["audit_id"],
                actor_user_id=r["actor_user_id"],
                action=r["action"],
                node_id=r["node_id"],
                target_id=r["target_id"],
                reason=r["reason"],
                details=json.loads(r["details_json"]),
                created_at=_from_iso_req(r["created_at"]),
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # 10. Notifications (1-to-1 inbox)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_notification(row: sqlite3.Row) -> NotificationRecord:
        return NotificationRecord(
            message_id=row["message_id"],
            recipient_user_id=row["recipient_user_id"],
            channel=row["channel"],
            category=row["category"],
            title=row["title"],
            body=row["body"],
            deep_link=row["deep_link"],
            action_type=row["action_type"],
            action_payload=json.loads(row["action_payload_json"]),
            status=row["status"],
            created_at=_from_iso_req(row["created_at"]),
            acted_at=_from_iso(row["acted_at"]),
        )

    def create_notification(self, record: NotificationRecord) -> NotificationRecord:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO notifications (
                    message_id, recipient_user_id, channel, category,
                    title, body, deep_link, action_type,
                    action_payload_json, status, created_at, acted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.message_id,
                    record.recipient_user_id,
                    record.channel,
                    record.category,
                    record.title,
                    record.body,
                    record.deep_link,
                    record.action_type,
                    json.dumps(record.action_payload),
                    record.status,
                    _to_iso(record.created_at),
                    _to_iso(record.acted_at) if record.acted_at else None,
                ),
            )
            if record.category == "admin_request" and record.action_payload.get("request_id"):
                self._resolve_admin_cards(record.action_payload["request_id"])
        return record

    def get_notification(self, message_id: str) -> Optional[NotificationRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM notifications WHERE message_id = ?",
                (message_id,),
            ).fetchone()
        return self._row_to_notification(row) if row is not None else None

    def review_card_owner(self, message_id: str, recipient: str) -> Optional[str]:
        """Read only the lease owner bound to this recipient's original review card."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT l.owner FROM notifications n
                JOIN lease_requests l ON l.id=json_extract(n.action_payload_json,'$.lease_id')
                  AND l.node=json_extract(n.action_payload_json,'$.node_id')
                WHERE n.message_id=? AND n.recipient_user_id=? AND n.category='admin_request'
                  AND json_extract(n.action_payload_json,'$.recipient_id')=n.recipient_user_id
                  AND json_extract(n.action_payload_json,'$.type')='lease.review_requested'
                """, (message_id, recipient),
            ).fetchone()
        return row[0] if row else None

    def count_unread(self, recipient_user_id: str) -> int:
        self._expire_proposals()
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) FROM notifications WHERE recipient_user_id=? AND status='unread'",
                (recipient_user_id,),
            ).fetchone()[0]

    def list_notifications(
        self, recipient_user_id: str, *, limit: int = 100, include_dismissed: bool = True
    ) -> List[NotificationRecord]:
        self._expire_proposals()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM notifications
                WHERE recipient_user_id = ? AND (? OR status != 'dismissed')
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (recipient_user_id, include_dismissed, limit),
            ).fetchall()
        return [self._row_to_notification(r) for r in rows]

    def update_notification_status(
        self,
        message_id: str,
        *,
        status: Literal["unread", "read", "acted", "dismissed"],
        acted_at: Optional[datetime] = None,
    ) -> Optional[NotificationRecord]:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE notifications
                SET status = ?, acted_at = COALESCE(?, acted_at)
                WHERE message_id = ? AND (? != 'read' OR status = 'unread')
                """,
                (status, _to_iso(acted_at) if acted_at else None, message_id, status),
            )
        return self.get_notification(message_id)

    # ------------------------------------------------------------------
    # 11. Notification preferences
    # ------------------------------------------------------------------

    def get_notification_prefs(
        self, user_id: str
    ) -> Optional[NotificationPrefsRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM notification_prefs WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None:
            return None
        return NotificationPrefsRecord(
            user_id=row["user_id"],
            inbox_enabled=bool(row["inbox_enabled"]),
            wecom_user_id=row["wecom_user_id"],
            wxpusher_uid=row["wxpusher_uid"],
            email=row["email"],
            enabled_channels=json.loads(row["enabled_channels_json"]),
            updated_at=_from_iso_req(row["updated_at"]),
        )

    def upsert_notification_prefs(
        self, record: NotificationPrefsRecord
    ) -> NotificationPrefsRecord:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO notification_prefs (
                    user_id, inbox_enabled, wecom_user_id, wxpusher_uid,
                    email, enabled_channels_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    inbox_enabled = excluded.inbox_enabled,
                    wecom_user_id = excluded.wecom_user_id,
                    wxpusher_uid = excluded.wxpusher_uid,
                    email = excluded.email,
                    enabled_channels_json = excluded.enabled_channels_json,
                    updated_at = excluded.updated_at
                """,
                (
                    record.user_id,
                    1 if record.inbox_enabled else 0,
                    record.wecom_user_id,
                    record.wxpusher_uid,
                    record.email,
                    json.dumps(record.enabled_channels),
                    _to_iso(record.updated_at),
                ),
            )
        return record

    # ------------------------------------------------------------------
    # 12. Patrol state (deduplication & snooze)
    # ------------------------------------------------------------------

    def get_patrol_state(self, dedup_key: str) -> Optional[PatrolStateRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM patrol_state WHERE dedup_key = ?",
                (dedup_key,),
            ).fetchone()
        if row is None:
            return None
        return PatrolStateRecord(
            dedup_key=row["dedup_key"],
            category=row["category"],
            node_id=row["node_id"],
            target_id=row["target_id"],
            first_seen_at=_from_iso_req(row["first_seen_at"]),
            last_notified_at=_from_iso(row["last_notified_at"]),
            snoozed_until=_from_iso(row["snoozed_until"]),
            consecutive_samples=int(row["consecutive_samples"]),
            updated_at=_from_iso_req(row["updated_at"]),
        )

    def upsert_patrol_state(self, record: PatrolStateRecord) -> PatrolStateRecord:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO patrol_state (
                    dedup_key, category, node_id, target_id, first_seen_at,
                    last_notified_at, snoozed_until, consecutive_samples, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dedup_key) DO UPDATE SET
                    first_seen_at = excluded.first_seen_at,
                    last_notified_at = excluded.last_notified_at,
                    snoozed_until = excluded.snoozed_until,
                    consecutive_samples = excluded.consecutive_samples,
                    updated_at = excluded.updated_at
                """,
                (
                    record.dedup_key,
                    record.category,
                    record.node_id,
                    record.target_id,
                    _to_iso(record.first_seen_at),
                    _to_iso(record.last_notified_at)
                    if record.last_notified_at
                    else None,
                    _to_iso(record.snoozed_until) if record.snoozed_until else None,
                    record.consecutive_samples,
                    _to_iso(record.updated_at),
                ),
            )
        return record

    def delete_patrol_state(self, dedup_key: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM patrol_state WHERE dedup_key = ?",
                (dedup_key,),
            )

    # ------------------------------------------------------------------
    # 13 & 14. Fairshare accumulators & recorded 1-minute slices
    # ------------------------------------------------------------------

    def get_fairshare_accumulator(
        self, user_id: str
    ) -> Optional[FairshareAccumulatorRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM fairshare_accumulators WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None:
            return None
        return FairshareAccumulatorRecord(
            user_id=row["user_id"],
            decayed_gpu_minutes=float(row["decayed_gpu_minutes"]),
            last_updated_at=_from_iso_req(row["last_updated_at"]),
        )

    def list_fairshare_accumulators(self) -> List[FairshareAccumulatorRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM fairshare_accumulators"
            ).fetchall()
        return [
            FairshareAccumulatorRecord(
                user_id=r["user_id"],
                decayed_gpu_minutes=float(r["decayed_gpu_minutes"]),
                last_updated_at=_from_iso_req(r["last_updated_at"]),
            )
            for r in rows
        ]

    def upsert_fairshare_accumulator(
        self, *, user_id: str, decayed_gpu_minutes: float, last_updated_at: datetime
    ) -> FairshareAccumulatorRecord:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO fairshare_accumulators (
                    user_id, decayed_gpu_minutes, last_updated_at
                ) VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    decayed_gpu_minutes = excluded.decayed_gpu_minutes,
                    last_updated_at = excluded.last_updated_at
                """,
                (user_id, decayed_gpu_minutes, _to_iso(last_updated_at)),
            )
        return FairshareAccumulatorRecord(
            user_id=user_id,
            decayed_gpu_minutes=decayed_gpu_minutes,
            last_updated_at=last_updated_at,
        )

    def record_fairshare_slice(
        self,
        *,
        slice_minute: datetime,
        node_id: str,
        job_id: str,
        now: Optional[datetime] = None,
    ) -> bool:
        """Record a 1-minute slice once; prune slices older than 2 hours."""
        current = now or self._clock()
        cutoff = _to_iso(current - timedelta(hours=2))
        slice_iso = _to_iso(slice_minute)
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM fairshare_recorded_slices WHERE slice_minute < ?",
                (cutoff,),
            )
            try:
                self._conn.execute(
                    """
                    INSERT INTO fairshare_recorded_slices (slice_minute, node_id, job_id)
                    VALUES (?, ?, ?)
                    """,
                    (slice_iso, node_id, job_id),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    # ------------------------------------------------------------------
    # 15. Cross-user notification target conflict lookup
    # ------------------------------------------------------------------

    def find_other_user_with_notification_target(
        self,
        *,
        exclude_user_id: str,
        field: Literal["wecom_user_id", "wxpusher_uid", "email"],
        value: str,
    ) -> Optional[str]:
        if field not in {"wecom_user_id", "wxpusher_uid", "email"}:
            raise ValueError(f"Unsupported notification target field: {field!r}")
        cleaned = value.strip()
        if not cleaned:
            return None
        with self._lock:
            row = self._conn.execute(
                f"SELECT user_id FROM notification_prefs WHERE user_id != ? AND {field} = ?",
                (exclude_user_id, cleaned),
            ).fetchone()
        return str(row["user_id"]) if row is not None else None

    # ------------------------------------------------------------------
    # 16. WeChat ClawBot 1-to-1 bindings & message deduplication
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_wechat_binding(row: sqlite3.Row) -> WeChatBindingRecord:
        return WeChatBindingRecord(
            owner_user_id=row["owner_user_id"],
            ilink_user_id=row["ilink_user_id"],
            bot_token=row["bot_token"],
            bot_id=row["bot_id"],
            base_url=row["base_url"],
            context_token=row["context_token"],
            context_updated_at=_from_iso(row["context_updated_at"]),
            get_updates_buf=row["get_updates_buf"] or "",
            created_at=_from_iso_req(row["created_at"]),
            updated_at=_from_iso_req(row["updated_at"]),
            revoked_at=_from_iso(row["revoked_at"]),
        )

    def get_wechat_binding(self, owner_user_id: str) -> Optional[WeChatBindingRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM wechat_bindings WHERE owner_user_id = ?",
                (owner_user_id,),
            ).fetchone()
        return self._row_to_wechat_binding(row) if row is not None else None

    def get_active_wechat_binding(
        self, owner_user_id: str
    ) -> Optional[WeChatBindingRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM wechat_bindings WHERE owner_user_id = ? AND revoked_at IS NULL",
                (owner_user_id,),
            ).fetchone()
        return self._row_to_wechat_binding(row) if row is not None else None

    def get_active_wechat_binding_by_ilink_user(
        self, ilink_user_id: str
    ) -> Optional[WeChatBindingRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM wechat_bindings WHERE ilink_user_id = ? AND revoked_at IS NULL",
                (ilink_user_id,),
            ).fetchone()
        return self._row_to_wechat_binding(row) if row is not None else None

    def list_active_wechat_bindings(self) -> List[WeChatBindingRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM wechat_bindings WHERE revoked_at IS NULL ORDER BY created_at ASC"
            ).fetchall()
        return [self._row_to_wechat_binding(r) for r in rows]

    def create_wechat_binding(
        self, record: WeChatBindingRecord
    ) -> WeChatBindingRecord:
        """Persist a strict 1-to-1 active binding; raises ValueError on conflict."""
        with self._lock, self._conn:
            existing_owner = self._conn.execute(
                "SELECT revoked_at FROM wechat_bindings WHERE owner_user_id = ?",
                (record.owner_user_id,),
            ).fetchone()
            if existing_owner is not None and existing_owner["revoked_at"] is None:
                raise ValueError(
                    f"Owner '{record.owner_user_id}' already has an active WeChat binding"
                )
            existing_ilink = self._conn.execute(
                "SELECT owner_user_id FROM wechat_bindings WHERE ilink_user_id = ? AND revoked_at IS NULL",
                (record.ilink_user_id,),
            ).fetchone()
            if existing_ilink is not None:
                raise ValueError(
                    "This WeChat account is already bound to another LabRack user"
                )
            try:
                self._conn.execute(
                    """
                    INSERT INTO wechat_bindings (
                        owner_user_id, ilink_user_id, bot_token, bot_id, base_url,
                        context_token, context_updated_at, get_updates_buf,
                        created_at, updated_at, revoked_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    ON CONFLICT(owner_user_id) DO UPDATE SET
                        ilink_user_id = excluded.ilink_user_id,
                        bot_token = excluded.bot_token,
                        bot_id = excluded.bot_id,
                        base_url = excluded.base_url,
                        context_token = excluded.context_token,
                        context_updated_at = excluded.context_updated_at,
                        get_updates_buf = excluded.get_updates_buf,
                        created_at = excluded.created_at,
                        updated_at = excluded.updated_at,
                        revoked_at = NULL
                    """,
                    (
                        record.owner_user_id,
                        record.ilink_user_id,
                        record.bot_token,
                        record.bot_id,
                        record.base_url,
                        record.context_token,
                        _to_iso(record.context_updated_at)
                        if record.context_updated_at
                        else None,
                        record.get_updates_buf,
                        _to_iso(record.created_at),
                        _to_iso(record.updated_at),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(
                    "WeChat binding uniqueness constraint violated"
                ) from exc
        return record

    def update_wechat_binding_context(
        self,
        owner_user_id: str,
        *,
        context_token: Optional[str] = None,
        context_updated_at: Optional[datetime] = None,
        get_updates_buf: Optional[str] = None,
        updated_at: Optional[datetime] = None,
    ) -> Optional[WeChatBindingRecord]:
        now = updated_at or self._clock()
        with self._lock, self._conn:
            current = self._conn.execute(
                "SELECT * FROM wechat_bindings WHERE owner_user_id = ? AND revoked_at IS NULL",
                (owner_user_id,),
            ).fetchone()
            if current is None:
                return None
            new_ctx = context_token if context_token is not None else current["context_token"]
            new_ctx_at = (
                _to_iso(context_updated_at)
                if context_updated_at is not None
                else current["context_updated_at"]
            )
            new_buf = (
                get_updates_buf
                if get_updates_buf is not None
                else (current["get_updates_buf"] or "")
            )
            self._conn.execute(
                """
                UPDATE wechat_bindings
                SET context_token = ?, context_updated_at = ?, get_updates_buf = ?, updated_at = ?
                WHERE owner_user_id = ? AND revoked_at IS NULL
                """,
                (new_ctx, new_ctx_at, new_buf, _to_iso(now), owner_user_id),
            )
            row = self._conn.execute(
                "SELECT * FROM wechat_bindings WHERE owner_user_id = ?",
                (owner_user_id,),
            ).fetchone()
        return self._row_to_wechat_binding(row) if row is not None else None

    def revoke_wechat_binding(
        self, owner_user_id: str, *, revoked_at: Optional[datetime] = None
    ) -> Optional[WeChatBindingRecord]:
        now = revoked_at or self._clock()
        now_iso = _to_iso(now)
        with self._lock, self._conn:
            current = self._conn.execute(
                "SELECT * FROM wechat_bindings WHERE owner_user_id = ? AND revoked_at IS NULL",
                (owner_user_id,),
            ).fetchone()
            if current is None:
                return None
            self._conn.execute(
                """
                UPDATE wechat_bindings
                SET bot_token = '', context_token = NULL, context_updated_at = NULL,
                    updated_at = ?, revoked_at = ?
                WHERE owner_user_id = ? AND revoked_at IS NULL
                """,
                (now_iso, now_iso, owner_user_id),
            )
            row = self._conn.execute(
                "SELECT * FROM wechat_bindings WHERE owner_user_id = ?",
                (owner_user_id,),
            ).fetchone()
        return self._row_to_wechat_binding(row) if row is not None else None

    def mark_wechat_message_seen(
        self,
        message_id: str,
        *,
        owner_user_id: str,
        seen_at: Optional[datetime] = None,
        max_rows: int = 5000,
    ) -> bool:
        """Record an inbound iLink message_id once; returns False on duplicate."""
        cleaned = message_id.strip()
        if not cleaned:
            return False
        now = seen_at or self._clock()
        with self._lock, self._conn:
            try:
                self._conn.execute(
                    """
                    INSERT INTO wechat_seen_messages (message_id, owner_user_id, seen_at)
                    VALUES (?, ?, ?)
                    """,
                    (cleaned, owner_user_id, _to_iso(now)),
                )
            except sqlite3.IntegrityError:
                return False
            self._conn.execute(
                """
                DELETE FROM wechat_seen_messages
                WHERE message_id NOT IN (
                    SELECT message_id FROM wechat_seen_messages
                    ORDER BY seen_at DESC LIMIT ?
                )
                """,
                (max(100, int(max_rows)),),
            )
            return True

    # ------------------------------------------------------------------
    # Single-row per-job GPU metrics accumulator (admin usage observability)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_job_gpu_metrics(row: sqlite3.Row) -> JobGpuMetricsRecord:
        return JobGpuMetricsRecord(
            node_id=row["node_id"],
            job_id=row["job_id"],
            sample_count=int(row["sample_count"]),
            active_samples=int(row["active_samples"]),
            util_sum=float(row["util_sum"]),
            vram_sum_gb=float(row["vram_sum_gb"]),
            vram_total_gb=float(row["vram_total_gb"]),
            power_sum_watts=float(row["power_sum_watts"]),
            first_seen_at=_from_iso_req(row["first_seen_at"]),
            last_seen_at=_from_iso_req(row["last_seen_at"]),
        )

    def record_job_gpu_sample(
        self,
        node_id: str,
        job_id: str,
        *,
        util_pct: float,
        vram_used_gb: float,
        vram_total_gb: float,
        power_watts: float,
        is_active: bool,
        sampled_at: Optional[datetime] = None,
    ) -> JobGpuMetricsRecord:
        """Atomically accumulate one NVML tick into the single-row job_gpu_metrics table."""
        now = sampled_at or self._clock()
        now_iso = _to_iso(now)
        active_inc = 1 if is_active else 0
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO job_gpu_metrics (
                    node_id, job_id, sample_count, active_samples,
                    util_sum, vram_sum_gb, vram_total_gb, power_sum_watts,
                    first_seen_at, last_seen_at
                )
                VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id, job_id) DO UPDATE SET
                    sample_count = sample_count + 1,
                    active_samples = active_samples + excluded.active_samples,
                    util_sum = util_sum + excluded.util_sum,
                    vram_sum_gb = vram_sum_gb + excluded.vram_sum_gb,
                    vram_total_gb = excluded.vram_total_gb,
                    power_sum_watts = power_sum_watts + excluded.power_sum_watts,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    node_id,
                    job_id,
                    active_inc,
                    float(util_pct),
                    float(vram_used_gb),
                    float(vram_total_gb),
                    float(power_watts),
                    now_iso,
                    now_iso,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM job_gpu_metrics WHERE node_id = ? AND job_id = ?",
                (node_id, job_id),
            ).fetchone()
        assert row is not None
        return self._row_to_job_gpu_metrics(row)

    def upsert_job_gpu_metrics(self, record: JobGpuMetricsRecord) -> None:
        """Insert or replace a full JobGpuMetricsRecord row (for seeding/tests)."""
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO job_gpu_metrics (
                    node_id, job_id, sample_count, active_samples,
                    util_sum, vram_sum_gb, vram_total_gb, power_sum_watts,
                    first_seen_at, last_seen_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id, job_id) DO UPDATE SET
                    sample_count = excluded.sample_count,
                    active_samples = excluded.active_samples,
                    util_sum = excluded.util_sum,
                    vram_sum_gb = excluded.vram_sum_gb,
                    vram_total_gb = excluded.vram_total_gb,
                    power_sum_watts = excluded.power_sum_watts,
                    first_seen_at = excluded.first_seen_at,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    record.node_id,
                    record.job_id,
                    int(record.sample_count),
                    int(record.active_samples),
                    float(record.util_sum),
                    float(record.vram_sum_gb),
                    float(record.vram_total_gb),
                    float(record.power_sum_watts),
                    _to_iso(record.first_seen_at),
                    _to_iso(record.last_seen_at),
                ),
            )

    def get_job_gpu_metrics(
        self, node_id: str, job_id: str
    ) -> Optional[JobGpuMetricsRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM job_gpu_metrics WHERE node_id = ? AND job_id = ?",
                (node_id, job_id),
            ).fetchone()
        return self._row_to_job_gpu_metrics(row) if row is not None else None

    def list_job_gpu_metrics(
        self,
        *,
        node_id: Optional[str] = None,
        since: Optional[datetime] = None,
    ) -> Dict[tuple[str, str], JobGpuMetricsRecord]:
        clauses: List[str] = []
        params: List[Any] = []
        if node_id is not None:
            clauses.append("node_id = ?")
            params.append(node_id)
        if since is not None:
            clauses.append("last_seen_at >= ?")
            params.append(_to_iso(since))
        sql = "SELECT * FROM job_gpu_metrics"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return {
            (row["node_id"], row["job_id"]): self._row_to_job_gpu_metrics(row)
            for row in rows
        }

    def prune_job_gpu_metrics(
        self,
        retention_days: int = 90,
        *,
        now: Optional[datetime] = None,
    ) -> int:
        """Delete job_gpu_metrics rows whose last_seen_at is older than retention_days."""
        ref_now = now or self._clock()
        cutoff = ref_now - timedelta(days=max(1, int(retention_days)))
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM job_gpu_metrics WHERE last_seen_at < ?",
                (_to_iso(cutoff),),
            )
            return int(cur.rowcount or 0)

    # ------------------------------------------------------------------
    # 13. Dynamically managed user allowlist overlay
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_managed_user(row: sqlite3.Row) -> ManagedUserRecord:
        return ManagedUserRecord(
            user_id=row["user_id"],
            display_name=row["display_name"],
            enabled=bool(row["enabled"]),
            created_at=_from_iso_req(row["created_at"]),
            updated_at=_from_iso_req(row["updated_at"]),
        )

    def list_managed_users(self) -> List[tuple[ManagedUserRecord, Dict[str, str]]]:
        with self._lock:
            user_rows = self._conn.execute(
                "SELECT * FROM managed_users ORDER BY user_id ASC"
            ).fetchall()
            alias_rows = self._conn.execute(
                "SELECT user_id, node_id, local_username FROM managed_user_aliases ORDER BY node_id ASC"
            ).fetchall()
        aliases_by_user: Dict[str, Dict[str, str]] = {}
        for row in alias_rows:
            aliases_by_user.setdefault(row["user_id"], {})[row["node_id"]] = row[
                "local_username"
            ]
        return [
            (self._row_to_managed_user(row), dict(aliases_by_user.get(row["user_id"], {})))
            for row in user_rows
        ]

    def get_managed_user(
        self, user_id: str
    ) -> Optional[tuple[ManagedUserRecord, Dict[str, str]]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM managed_users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if row is None:
                return None
            alias_rows = self._conn.execute(
                "SELECT node_id, local_username FROM managed_user_aliases WHERE user_id = ? ORDER BY node_id ASC",
                (user_id,),
            ).fetchall()
        aliases = {r["node_id"]: r["local_username"] for r in alias_rows}
        return self._row_to_managed_user(row), aliases

    def upsert_managed_user_alias(
        self,
        *,
        user_id: str,
        display_name: str,
        node_id: str,
        local_username: str,
        now: Optional[datetime] = None,
    ) -> tuple[ManagedUserRecord, Dict[str, str]]:
        ts = _to_iso(now or self._clock())
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO managed_users (user_id, display_name, enabled, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    enabled = 1,
                    updated_at = excluded.updated_at
                """,
                (user_id, display_name, ts, ts),
            )
            self._conn.execute(
                """
                INSERT INTO managed_user_aliases (user_id, node_id, local_username, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, node_id) DO UPDATE SET
                    local_username = excluded.local_username
                """,
                (user_id, node_id, local_username, ts),
            )
        result = self.get_managed_user(user_id)
        assert result is not None
        return result

    def set_managed_user_enabled(
        self,
        user_id: str,
        *,
        enabled: bool,
        now: Optional[datetime] = None,
    ) -> Optional[ManagedUserRecord]:
        ts = _to_iso(now or self._clock())
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE managed_users
                SET enabled = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (1 if enabled else 0, ts, user_id),
            )
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM managed_users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return self._row_to_managed_user(row) if row is not None else None
