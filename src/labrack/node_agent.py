"""Non-root per-workstation Route-2 agent (`labrack`, Path A).

Exposes:
1. Local Unix domain socket (`/run/labrack/peercred.sock`) using kernel
   `SO_PEERCRED` (`SOL_SOCKET`) to mint HMAC-SHA256 signed `OSIdentityAssertion`
   JSON payloads for local non-system users (`uid >= 1000`).
2. Bearer-authenticated FastAPI HTTP endpoints for `pynvml` telemetry and
   structured, `shell=False` Slurm CLI execution.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import math
import os
import posixpath
import secrets
import socket
import struct
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from labrack.adapters.auth_peercred import compute_peercred_hmac
from labrack.adapters.lease_scheduler import LeaseCommand
from labrack.adapters.ports import AdapterError
from labrack.adapters.telemetry_pynvml import PynvmlTelemetryAdapter
from labrack.config import HelperConfig, NodeConfig, load_config
from labrack.logging_setup import configure_logging, ensure_logging_configured
from labrack.models import QosName, RawJobSubmission, RawNodeTelemetry
from labrack.update_relay import agent_update

logger = logging.getLogger(__name__)

try:
    import pwd
except ImportError:  # pragma: no cover - Windows dev host
    pwd = None  # type: ignore[assignment]

ClockFn = Callable[[], datetime]
CommandRunner = Callable[[Sequence[str], Optional[str], float], subprocess.CompletedProcess[str]]
PeercredGetter = Callable[[socket.socket], Tuple[int, int, int]]
UidToUsernameFn = Callable[[int], str]
UsernameToUidFn = Callable[[str], int]

_MIN_NON_SYSTEM_UID = 1000
_JOB_ID_RE_STR = r"^[0-9]+(?:_[0-9]+)?$"
_USERNAME_RE_STR = r"^[a-z_][a-z0-9_.-]{0,31}$"
_PARTITION_RE_STR = r"^[A-Za-z0-9_.-]{1,64}$"
_DEPENDENCY_RE_STR = r"^after:[0-9]+(?:_[0-9]+)?$"
_SACCT_START_RE_STR = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?)?$"
_MAINT_RESERVATION_NAME_RE_STR = r"^labrack_maint_[A-Za-z0-9_-]{1,100}$"
_MAINT_START_TIME_RE_STR = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}$"
SACCT_USAGE_FORMAT = (
    "JobID,User,Partition,QOS,State,AllocTRES,AllocCPUS,Timelimit,"
    "ElapsedRaw,TotalCPU,MaxRSS,JobName,Comment,Start,End,SubmitLine"
)

import re

JOB_ID_RE = re.compile(_JOB_ID_RE_STR)
USERNAME_RE = re.compile(_USERNAME_RE_STR)
PARTITION_RE = re.compile(_PARTITION_RE_STR)
DEPENDENCY_RE = re.compile(_DEPENDENCY_RE_STR)
SACCT_START_RE = re.compile(_SACCT_START_RE_STR)
MAINT_RESERVATION_NAME_RE = re.compile(_MAINT_RESERVATION_NAME_RE_STR)
MAINT_START_TIME_RE = re.compile(_MAINT_START_TIME_RE_STR)
ALLOWED_QOS = {"dev", "normal", "long", "priority"}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def is_absolute_path(path: str) -> bool:
    """Validate absolute path without allowing null bytes or control characters."""
    if not path or "\x00" in path or "\n" in path or "\r" in path:
        return False
    return os.path.isabs(path) or posixpath.isabs(path)


def validate_job_id(job_id: str) -> str:
    if "\x00" in job_id:
        raise ValueError("Invalid Slurm job_id: null byte not allowed")
    cleaned = job_id.strip()
    if not JOB_ID_RE.match(cleaned):
        raise ValueError(f"Invalid Slurm job_id: {job_id!r}")
    return cleaned


def validate_username(username: str) -> str:
    if "\x00" in username:
        raise ValueError("Invalid local_username: null byte not allowed")
    cleaned = username.strip()
    if cleaned == "root" or not USERNAME_RE.match(cleaned):
        raise ValueError(f"Invalid or disallowed local_username: {username!r}")
    return cleaned


def validate_partition(partition: str) -> str:
    if "\x00" in partition:
        raise ValueError("Invalid Slurm partition: null byte not allowed")
    cleaned = partition.strip()
    if not PARTITION_RE.match(cleaned):
        raise ValueError(f"Invalid Slurm partition: {partition!r}")
    return cleaned


def validate_qos(qos: str) -> str:
    if "\x00" in qos:
        raise ValueError("Invalid Slurm QOS: null byte not allowed")
    cleaned = qos.strip()
    if cleaned not in ALLOWED_QOS:
        raise ValueError(f"Unsupported Slurm QOS: {qos!r}")
    return cleaned


def validate_dependency(dependency: str) -> str:
    if "\x00" in dependency:
        raise ValueError("Invalid Slurm dependency: null byte not allowed")
    cleaned = dependency.strip()
    if not DEPENDENCY_RE.match(cleaned):
        raise ValueError(f"Invalid Slurm dependency: {dependency!r}")
    return cleaned


def validate_sacct_start_time(start_time: str) -> str:
    if "\x00" in start_time:
        raise ValueError("Invalid sacct start_time: null byte not allowed")
    cleaned = start_time.strip()
    if not SACCT_START_RE.match(cleaned):
        raise ValueError(f"Invalid sacct start_time: {start_time!r}")
    return cleaned


def validate_maintenance_reservation_name(reservation_name: str) -> str:
    if "\x00" in reservation_name:
        raise ValueError("Invalid maintenance reservation_name: null byte not allowed")
    cleaned = reservation_name.strip()
    if not MAINT_RESERVATION_NAME_RE.match(cleaned):
        raise ValueError(
            f"Invalid or non-LabRack maintenance reservation_name: {reservation_name!r}"
        )
    return cleaned


def validate_maintenance_start_time(start_time: str) -> str:
    if "\x00" in start_time:
        raise ValueError("Invalid maintenance start_time: null byte not allowed")
    cleaned = start_time.strip()
    if not MAINT_START_TIME_RE.match(cleaned):
        raise ValueError(
            f"Invalid maintenance start_time (expected YYYY-MM-DDTHH:MM:SS UTC): {start_time!r}"
        )
    try:
        datetime.strptime(cleaned, "%Y-%m-%dT%H:%M:%S")
    except ValueError as exc:
        raise ValueError(f"Invalid maintenance start_time calendar value: {start_time!r}") from exc
    return cleaned


def validate_maintenance_duration_minutes(duration_minutes: int) -> int:
    if isinstance(duration_minutes, bool) or not isinstance(duration_minutes, int):
        raise ValueError("duration_minutes must be an integer")
    if duration_minutes < 15 or duration_minutes > 10080:
        raise ValueError("duration_minutes must be between 15 and 10080 (7 days)")
    return duration_minutes


def build_scontrol_list_reservations_argv(scontrol_bin: str) -> List[str]:
    """Build the canonical UTC ``scontrol show reservation -o`` argv."""
    return ["env", "TZ=UTC", scontrol_bin, "show", "reservation", "-o"]


def build_scontrol_create_maintenance_argv(
    scontrol_bin: str,
    *,
    reservation_name: str,
    start_time: str,
    duration_minutes: int,
    slurm_node_name: str,
) -> List[str]:
    """Build the canonical UTC ``scontrol create reservation`` argv for LabRack MAINT windows."""
    cleaned_name = validate_maintenance_reservation_name(reservation_name)
    cleaned_start = validate_maintenance_start_time(start_time)
    cleaned_duration = validate_maintenance_duration_minutes(duration_minutes)
    cleaned_node = validate_partition(slurm_node_name)
    return [
        "env",
        "TZ=UTC",
        scontrol_bin,
        "create",
        "reservation",
        f"ReservationName={cleaned_name}",
        f"StartTime={cleaned_start}",
        f"Duration={cleaned_duration}",
        f"Nodes={cleaned_node}",
        "Users=root",
        "Flags=MAINT,IGNORE_JOBS",
    ]


def build_scontrol_delete_maintenance_argv(
    scontrol_bin: str,
    *,
    reservation_name: str,
) -> List[str]:
    """Build the canonical ``scontrol delete reservation`` argv (strictly LabRack-managed)."""
    cleaned_name = validate_maintenance_reservation_name(reservation_name)
    return [
        scontrol_bin,
        "delete",
        "reservation",
        f"ReservationName={cleaned_name}",
    ]


def build_sacctmgr_provision_user_argvs(
    sacctmgr_bin: str,
    *,
    local_username: str,
) -> Tuple[List[str], List[str]]:
    """Build strictly hardcoded ``sacctmgr`` add+modify argvs for standard lab users.

    Never grants ``priority``, ``long``, or ``AdminLevel=Operator``.
    """
    user = validate_username(local_username)
    add_argv = [
        sacctmgr_bin,
        "-i",
        "add",
        "user",
        user,
        "Account=lab",
        "DefaultAccount=lab",
    ]
    modify_argv = [
        sacctmgr_bin,
        "-i",
        "modify",
        "user",
        user,
        "set",
        "QOS=dev,normal",
        "DefaultQOS=normal",
    ]
    return add_argv, modify_argv


def build_sacct_usage_argv(
    sacct_bin: str,
    *,
    start_time: str,
    local_username: Optional[str] = None,
) -> List[str]:
    """Build the canonical non-`-X` UTC ``sacct`` argv shared by Node Agent and local runner."""
    cleaned_start = validate_sacct_start_time(start_time)
    argv = [
        "env",
        "TZ=UTC",
        sacct_bin,
        "-P",
        "-n",
        "-S",
        cleaned_start,
        "-o",
        SACCT_USAGE_FORMAT,
    ]
    if local_username is not None:
        user = validate_username(local_username)
        argv.extend(["-u", user])
    else:
        argv.append("-a")
    return argv


def validate_single_line_reason(reason: str, *, field_name: str = "reason") -> str:
    if "\x00" in reason:
        raise ValueError(f"{field_name} must not contain null bytes")
    cleaned = " ".join(reason.splitlines()).strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be a non-empty string")
    return cleaned


def validate_command(command: str) -> str:
    if "\x00" in command:
        raise ValueError("command must not contain null bytes")
    cleaned = command.strip()
    if not cleaned:
        raise ValueError("command must be a non-empty string")
    return cleaned


def format_slurm_minutes(minutes: int) -> str:
    if minutes < 1:
        raise ValueError("Duration minutes must be >= 1")
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    if days > 0:
        return f"{days}-{hours:02d}:{mins:02d}:00"
    return f"{hours:02d}:{mins:02d}:00"


def _default_runner(
    argv: Sequence[str], stdin_text: Optional[str], timeout: float
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        input=stdin_text,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
        timeout=timeout,
    )


def _default_uid_to_username(uid: int) -> str:
    if pwd is None:
        raise KeyError("pwd module unavailable on this platform")
    return pwd.getpwuid(uid).pw_name


def _default_username_to_uid(username: str) -> int:
    if pwd is None:
        raise KeyError("pwd module unavailable on this platform")
    return pwd.getpwnam(username).pw_uid


def _default_peercred_getter(sock: socket.socket) -> Tuple[int, int, int]:
    if not hasattr(socket, "SO_PEERCRED"):
        raise RuntimeError("SO_PEERCRED is only supported on Linux AF_UNIX sockets")
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, gid = struct.unpack("3i", raw)
    return int(pid), int(uid), int(gid)


def resolve_node_agent_secrets(
    config: HelperConfig,
    node_id: str,
    *,
    hmac_secret: Optional[str] = None,
    agent_token: Optional[str] = None,
) -> Tuple[NodeConfig, str, str]:
    """Resolve and fail-closed validate secrets required to run a Route-2 node agent."""
    node_cfg = config.get_node(node_id)
    if node_cfg is None:
        raise RuntimeError(f"Unknown node_id '{node_id}' in configuration")

    resolved_hmac = hmac_secret
    if resolved_hmac is None:
        if not config.helper_hmac_secret_env:
            raise RuntimeError(
                "Fail-closed startup abort: helper_hmac_secret_env is not configured"
            )
        resolved_hmac = os.environ.get(config.helper_hmac_secret_env, "")
    resolved_hmac = resolved_hmac.strip()
    if not resolved_hmac:
        raise RuntimeError(
            "Fail-closed startup abort: helper_hmac_secret is unset or empty"
        )

    resolved_token = agent_token
    if resolved_token is None:
        if not node_cfg.agent_token_env:
            raise RuntimeError(
                f"Fail-closed startup abort: agent_token_env is not configured for {node_id}"
            )
        resolved_token = os.environ.get(node_cfg.agent_token_env, "")
    resolved_token = resolved_token.strip()
    if not resolved_token:
        raise RuntimeError(
            f"Fail-closed startup abort: agent_token is unset or empty for {node_id}"
        )

    return node_cfg, resolved_hmac, resolved_token


# ---------------------------------------------------------------------------
# SO_PEERCRED Unix domain socket server
# ---------------------------------------------------------------------------


def build_peercred_assertion(
    *,
    node_id: str,
    uid: int,
    hmac_secret: str,
    username_resolver: UidToUsernameFn = _default_uid_to_username,
    clock: ClockFn = _utc_now,
    nonce: Optional[str] = None,
) -> Dict[str, Any]:
    """Mint an HMAC-signed OSIdentityAssertion dict for a verified kernel UID."""
    if not hmac_secret or not hmac_secret.strip():
        raise ValueError("helper_hmac_secret must be non-empty")
    if uid == 0 or uid < _MIN_NON_SYSTEM_UID:
        raise PermissionError(
            f"Rejected SO_PEERCRED request from privileged or system UID ({uid})"
        )
    local_username = username_resolver(uid)
    validate_username(local_username)

    now = clock()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    issued_at_iso = now.isoformat()
    resolved_nonce = nonce or secrets.token_hex(16)
    proof = compute_peercred_hmac(
        hmac_secret,
        node_id=node_id,
        local_username=local_username,
        uid=uid,
        issued_at_iso=issued_at_iso,
        nonce=resolved_nonce,
    )
    return {
        "node_id": node_id,
        "local_username": local_username,
        "uid": uid,
        "issued_at": issued_at_iso,
        "nonce": resolved_nonce,
        "proof": proof,
        "mechanism": "so_peercred",
    }


def handle_peercred_connection(
    conn: socket.socket,
    *,
    node_id: str,
    hmac_secret: str,
    peercred_getter: PeercredGetter = _default_peercred_getter,
    username_resolver: UidToUsernameFn = _default_uid_to_username,
    clock: ClockFn = _utc_now,
) -> Optional[Dict[str, Any]]:
    """Verify peer UID via SO_PEERCRED, write assertion JSON, and close without reading."""
    try:
        _, uid, _ = peercred_getter(conn)
        payload = build_peercred_assertion(
            node_id=node_id,
            uid=uid,
            hmac_secret=hmac_secret,
            username_resolver=username_resolver,
            clock=clock,
        )
        encoded = (json.dumps(payload) + "\n").encode("utf-8")
        conn.sendall(encoded)
        return payload
    except (PermissionError, ValueError, KeyError, OSError, RuntimeError):
        return None
    finally:
        try:
            conn.close()
        except OSError:
            pass


class PeercredSocketServer:
    """Background AF_UNIX listener minting SO_PEERCRED OSIdentityAssertions."""

    def __init__(
        self,
        *,
        socket_path: str | Path,
        node_id: str,
        hmac_secret: str,
        peercred_getter: PeercredGetter = _default_peercred_getter,
        username_resolver: UidToUsernameFn = _default_uid_to_username,
        clock: ClockFn = _utc_now,
    ) -> None:
        if not hmac_secret or not hmac_secret.strip():
            raise RuntimeError("helper_hmac_secret must be non-empty")
        self._socket_path = Path(socket_path)
        self._node_id = node_id
        self._hmac_secret = hmac_secret
        self._peercred_getter = peercred_getter
        self._username_resolver = username_resolver
        self._clock = clock
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    def start(self) -> None:
        if not hasattr(socket, "AF_UNIX"):
            raise RuntimeError("AF_UNIX sockets are not supported on this platform")
        self._socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self._socket_path.exists():
            self._socket_path.unlink()

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(self._socket_path))
        if os.name == "posix":
            os.chmod(self._socket_path, 0o666)
        sock.listen(32)
        sock.settimeout(0.5)
        self._sock = sock
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._serve_loop,
            name=f"peercred-{self._node_id}",
            daemon=True,
        )
        self._thread.start()

    def _serve_loop(self) -> None:
        assert self._sock is not None
        while not self._stop_event.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            handle_peercred_connection(
                conn,
                node_id=self._node_id,
                hmac_secret=self._hmac_secret,
                peercred_getter=self._peercred_getter,
                username_resolver=self._username_resolver,
                clock=self._clock,
            )

    def stop(self) -> None:
        self._stop_event.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._socket_path.exists():
            try:
                self._socket_path.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Authenticated Node Agent HTTP API
# ---------------------------------------------------------------------------


class CommandResultResponse(BaseModel):
    returncode: int
    stdout: str
    stderr: str


class JobQueryRequest(BaseModel):
    job_id: Optional[str] = None


class JobMemoryQueryRequest(BaseModel):
    job_ids: List[str] = Field(default_factory=list, max_length=512)


class JobMemoryResponse(BaseModel):
    mem_gb_by_job_id: Dict[str, Optional[float]] = Field(default_factory=dict)
    mem_limit_gb_by_job_id: Dict[str, Optional[float]] = Field(default_factory=dict)
    mem_swap_used_gb_by_job_id: Dict[str, Optional[float]] = Field(default_factory=dict)


def _read_cgroup_limit_gb(cgroup_dir: Path, *, is_v2: bool) -> Optional[float]:
    """Read per-job cgroup memory limit (GB) from ``memory.max`` (v2) or ``memory.limit_in_bytes`` (v1)."""
    limit_file = cgroup_dir / ("memory.max" if is_v2 else "memory.limit_in_bytes")
    try:
        raw_txt = limit_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw_txt or raw_txt.lower() == "max" or not raw_txt.isdigit():
        return None
    raw_bytes = int(raw_txt)
    # cgroup v1 reports PAGE_COUNTER_MAX (~2^63) for unlimited; treat >= 2^60 as unlimited.
    if not is_v2 and raw_bytes >= (1 << 60):
        return None
    return round(raw_bytes / (1024.0 ** 3), 2)


def _read_cgroup_swap_used_gb(cgroup_dir: Path, *, is_v2: bool) -> Optional[float]:
    """Read per-job cgroup swap usage (GB) from ``memory.swap.current`` (v2)."""
    if not is_v2:
        return None
    swap_file = cgroup_dir / "memory.swap.current"
    try:
        raw_txt = swap_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw_txt or not raw_txt.isdigit():
        return None
    return round(int(raw_txt) / (1024.0 ** 3), 2)


def _read_inactive_file_bytes(cgroup_dir: Path, *, is_v2: bool) -> int:
    """Return reclaimable inactive page cache bytes from memory.stat, or 0 if unavailable."""
    stat_path = cgroup_dir / "memory.stat"
    try:
        stat_txt = stat_path.read_text(encoding="utf-8")
    except OSError:
        return 0
    preferred_key = "inactive_file" if is_v2 else "total_inactive_file"
    fallback_val = 0
    for line in stat_txt.splitlines():
        parts = line.split()
        if len(parts) != 2 or not parts[1].isdigit():
            continue
        if parts[0] == preferred_key:
            return int(parts[1])
        if not is_v2 and parts[0] == "inactive_file":
            fallback_val = int(parts[1])
    return fallback_val


def collect_job_cgroup_metrics(
    job_ids: Sequence[str],
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> Dict[str, Dict[str, Optional[float]]]:
    """Best-effort, least-privilege read-only per-job cgroup memory/limit/swap lookup (GB).

    Checks standard Slurm cgroup v2 (``memory.current``, ``memory.max``,
    ``memory.swap.current``) and cgroup v1 (``memory.usage_in_bytes``,
    ``memory.limit_in_bytes``) paths without requiring elevated privileges,
    subtracting reclaimable ``inactive_file`` page cache from sibling
    ``memory.stat`` when readable. Unreadable or missing files return ``None``.
    """
    results: Dict[str, Dict[str, Optional[float]]] = {}
    for raw_jid in job_ids:
        jid = str(raw_jid).strip()
        if not jid or not jid.isdigit():
            continue
        metrics: Dict[str, Optional[float]] = {
            "mem_observed_used_gb": None,
            "mem_limit_gb": None,
            "mem_swap_used_gb": None,
        }
        v2_candidates = [
            cgroup_root / "system.slice" / "slurmstepd.scope" / f"job_{jid}" / "memory.current",
            cgroup_root / "slurm" / f"job_{jid}" / "memory.current",
        ]
        glob_candidates = [
            *cgroup_root.glob(f"system.slice/slurmstepd.scope/uid_*/job_{jid}/memory.current"),
            *cgroup_root.glob(f"memory/slurm/uid_*/job_{jid}/memory.usage_in_bytes"),
        ]
        for candidate in [*v2_candidates, *glob_candidates]:
            try:
                raw_txt = candidate.read_text(encoding="utf-8").strip()
                if raw_txt.isdigit():
                    raw_bytes = int(raw_txt)
                    is_v2 = candidate.name == "memory.current"
                    reclaimable = _read_inactive_file_bytes(
                        candidate.parent, is_v2=is_v2
                    )
                    effective_bytes = max(0, raw_bytes - reclaimable)
                    metrics["mem_observed_used_gb"] = round(
                        effective_bytes / (1024.0 ** 3), 2
                    )
                    metrics["mem_limit_gb"] = _read_cgroup_limit_gb(
                        candidate.parent, is_v2=is_v2
                    )
                    metrics["mem_swap_used_gb"] = _read_cgroup_swap_used_gb(
                        candidate.parent, is_v2=is_v2
                    )
                    break
            except (OSError, ValueError):
                continue
        results[jid] = metrics
    return results


def collect_job_cgroup_memory_gb(
    job_ids: Sequence[str],
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> Dict[str, Optional[float]]:
    """Backwards-compatible wrapper returning per-job observed cgroup memory (GB)."""
    return {
        jid: vals["mem_observed_used_gb"]
        for jid, vals in collect_job_cgroup_metrics(
            job_ids, cgroup_root=cgroup_root
        ).items()
    }


class SacctQueryRequest(BaseModel):
    local_username: Optional[str] = None
    limit: int = Field(default=50, ge=1, le=500)


class SacctUsageQueryRequest(BaseModel):
    start_time: str = Field(min_length=10, max_length=32)
    local_username: Optional[str] = None


class ValidatePathRequest(BaseModel):
    local_username: str
    path: str


class ValidatePathResponse(BaseModel):
    exists: bool
    returncode: int
    stderr: str = ""


class LeaseActionRequest(BaseModel):
    command: LeaseCommand
    minutes: Optional[int] = Field(default=None, strict=True, ge=1)


class ScancelRequest(BaseModel):
    job_id: str


class ScontrolUpdateRequest(BaseModel):
    job_id: str
    nice: Optional[int] = Field(default=None, ge=-10000, le=10000)
    qos: Optional[QosName] = None
    walltime_minutes: Optional[int] = Field(default=None, ge=1)
    dependency: Optional[str] = None


class DrainNodeRequest(BaseModel):
    reason: str
    slurm_node_name: Optional[str] = None


class ResumeNodeRequest(BaseModel):
    slurm_node_name: Optional[str] = None


class MaintenanceCreateAgentRequest(BaseModel):
    reservation_name: str
    start_time: str
    duration_minutes: int = Field(ge=15, le=10080)
    slurm_node_name: Optional[str] = None


class MaintenanceDeleteAgentRequest(BaseModel):
    reservation_name: str


class ProvisionUserAgentRequest(BaseModel):
    local_username: str


def detect_interactive_coexistence(
    node_cfg: NodeConfig,
    *,
    lua_path: Path = Path("/etc/slurm/job_submit.lua"),
) -> bool:
    """Report whether this node's controller enforces the interactive coexistence policy.

    Fails closed (False) unless explicitly enabled in node config or the installed
    job_submit.lua carries the ``coexist-v1`` policy marker.
    """
    if node_cfg.interactive_coexistence is not None:
        return bool(node_cfg.interactive_coexistence)
    try:
        if lua_path.is_file():
            content = lua_path.read_text(encoding="utf-8", errors="ignore")
            return "coexist-v1" in content
    except OSError:
        return False
    return False


def create_node_agent_app(
    *,
    config: HelperConfig,
    node_id: str,
    hmac_secret: Optional[str] = None,
    agent_token: Optional[str] = None,
    telemetry_collector: Optional[PynvmlTelemetryAdapter] = None,
    runner: Optional[CommandRunner] = None,
    username_to_uid: Optional[UsernameToUidFn] = None,
    command_timeout: float = 15.0,
) -> FastAPI:
    """Create the authenticated FastAPI app for a single Route-2 node agent."""
    ensure_logging_configured()
    node_cfg, _, resolved_token = resolve_node_agent_secrets(
        config,
        node_id,
        hmac_secret=hmac_secret,
        agent_token=agent_token,
    )
    collector = telemetry_collector or PynvmlTelemetryAdapter(config)
    cmd_runner = runner or _default_runner
    uid_lookup = username_to_uid or _default_username_to_uid

    def bin_path(cmd: str) -> str:
        if node_cfg.slurm_bin_dir:
            return posixpath.join(node_cfg.slurm_bin_dir.rstrip("/"), cmd)
        return cmd

    def require_agent_bearer(request: Request) -> None:
        auth_header = request.headers.get("authorization")
        if not auth_header:
            raise HTTPException(status_code=401, detail="Missing Bearer token")
        parts = auth_header.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            raise HTTPException(status_code=401, detail="Invalid Authorization header")
        presented = parts[1].strip()
        if not hmac.compare_digest(presented, resolved_token):
            raise HTTPException(status_code=403, detail="Invalid node agent Bearer token")

    def run_argv(
        argv: Sequence[str], *, stdin_text: Optional[str] = None
    ) -> CommandResultResponse:
        if any("\x00" in arg for arg in argv) or (
            stdin_text is not None and "\x00" in stdin_text
        ):
            raise HTTPException(
                status_code=400, detail="Command arguments must not contain null bytes"
            )
        try:
            proc = cmd_runner(argv, stdin_text, command_timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error(
                "Agent command execution failed: node_id=%s cmd=%s error=%s",
                node_id,
                argv[0] if argv else "",
                exc,
            )
            raise HTTPException(
                status_code=503, detail=f"Failed running Slurm command: {exc}"
            ) from exc
        return CommandResultResponse(
            returncode=int(proc.returncode),
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
        )

    def ensure_nonroot_sudo_user(local_username: str) -> str:
        try:
            cleaned = validate_username(local_username)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            uid = int(uid_lookup(cleaned))
        except KeyError as exc:
            raise HTTPException(
                status_code=403,
                detail=f"Local user '{cleaned}' does not exist on {node_id}",
            ) from exc
        if uid == 0 or uid < _MIN_NON_SYSTEM_UID:
            raise HTTPException(
                status_code=403,
                detail=f"Refusing sudo for privileged or system UID ({uid})",
            )
        return cleaned

    app = FastAPI(
        title=f"Lab GPU Node Agent ({node_id})",
        version="0.1.0",
    )

    app.add_api_route(
        "/internal/update",
        agent_update,
        methods=["GET"],
        dependencies=[Depends(require_agent_bearer)],
        include_in_schema=False,
    )

    @app.post("/slurm/lease/{action}", dependencies=[Depends(require_agent_bearer)])
    def slurm_lease(action: str, request: LeaseActionRequest) -> dict:
        from labrack.adapters.lease import SchedulerFailure, local_action

        if action not in {"submit", "observe", "reconcile", "activity", "cancel", "update", "contested"}:
            raise HTTPException(status_code=404, detail="Unknown lease action")
        if (action == "update") != (request.minutes is not None):
            raise HTTPException(status_code=422, detail="Invalid lease update")
        ensure_nonroot_sudo_user(request.command.local_username)
        try:
            record = request.command.checked(config, node_id)
            return {"result": local_action(action, record, request.minutes)}
        except SchedulerFailure as exc:
            return {"failure": {
                "command": exc.command, "exit_code": exc.exit_code,
                "raw_stderr": exc.raw_stderr, "error_code": exc.error_code, "status": exc.status,
            }}
        except AdapterError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/slurm/lease/capabilities", dependencies=[Depends(require_agent_bearer)])
    def slurm_lease_capabilities() -> Dict[str, Any]:
        return {
            "node_id": node_id,
            "interactive_coexistence": detect_interactive_coexistence(node_cfg),
            "reconcile": True,
        }

    @app.post("/ops/{action}", dependencies=[Depends(require_agent_bearer)])
    def node_operations(action: str, payload: dict) -> dict:
        from labrack.services.ops import handle_node_operation

        try:
            return handle_node_operation(node_id, action, payload)
        except Exception:
            raise HTTPException(503, "Node operation rejected or unavailable") from None

    @app.get("/health")
    def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "node_id": node_id,
            "interactive_coexistence": detect_interactive_coexistence(node_cfg),
        }

    @app.get(
        "/telemetry",
        response_model=RawNodeTelemetry,
        dependencies=[Depends(require_agent_bearer)],
    )
    def get_telemetry() -> RawNodeTelemetry:
        try:
            return collector.get_node_telemetry(node_id)
        except AdapterError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post(
        "/slurm/sinfo",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_sinfo() -> CommandResultResponse:
        return run_argv(
            [bin_path("sinfo"), "-h", "-N", "-o", "%N|%T|%C|%m|%G|%E"]
        )

    @app.post(
        "/slurm/squeue",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_squeue() -> CommandResultResponse:
        return run_argv(
            [
                bin_path("squeue"),
                "-h",
                "-o",
                "%i|%u|%P|%q|%T|%r|%C|%m|%l|%M|%V|%S|%y|%Q|%v|%b|%k",
            ]
        )

    @app.post(
        "/slurm/scontrol-jobs",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_scontrol_jobs(req: JobQueryRequest) -> CommandResultResponse:
        argv = [bin_path("scontrol"), "show", "job", "-d", "-o"]
        if req.job_id is not None:
            try:
                argv.append(validate_job_id(req.job_id))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return run_argv(argv)

    @app.post(
        "/slurm/scontrol-nodes",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_scontrol_nodes() -> CommandResultResponse:
        return run_argv([bin_path("scontrol"), "show", "node", "-o"])

    @app.post(
        "/slurm/scontrol-partitions",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_scontrol_partitions() -> CommandResultResponse:
        return run_argv([bin_path("scontrol"), "show", "partition", "-o"])

    @app.post(
        "/slurm/job-memory",
        response_model=JobMemoryResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_job_memory(req: JobMemoryQueryRequest) -> JobMemoryResponse:
        valid_ids: List[str] = []
        for raw_id in req.job_ids:
            try:
                valid_ids.append(validate_job_id(raw_id))
            except ValueError:
                continue
        metrics = collect_job_cgroup_metrics(valid_ids)
        return JobMemoryResponse(
            mem_gb_by_job_id={k: v["mem_observed_used_gb"] for k, v in metrics.items()},
            mem_limit_gb_by_job_id={k: v["mem_limit_gb"] for k, v in metrics.items()},
            mem_swap_used_gb_by_job_id={k: v["mem_swap_used_gb"] for k, v in metrics.items()},
        )

    @app.post(
        "/slurm/sacct",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_sacct(req: SacctQueryRequest) -> CommandResultResponse:
        argv = [
            bin_path("sacct"),
            "-P",
            "-n",
            "-X",
            "-o",
            "JobID,User,Partition,QOS,State,AllocTRES,ReqMem,Timelimit,Elapsed,Submit,Start,WorkDir",
        ]
        if req.local_username is not None:
            try:
                user = validate_username(req.local_username)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            argv.extend(["-u", user])
        return run_argv(argv)

    @app.post(
        "/slurm/sacct-usage",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_sacct_usage(req: SacctUsageQueryRequest) -> CommandResultResponse:
        """Read-only non-`-X` UTC sacct query returning parent + step rows for accurate TotalCPU/MaxRSS."""
        try:
            argv = build_sacct_usage_argv(
                bin_path("sacct"),
                start_time=req.start_time,
                local_username=req.local_username,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return run_argv(argv)

    @app.post(
        "/slurm/validate-path",
        response_model=ValidatePathResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_validate_path(req: ValidatePathRequest) -> ValidatePathResponse:
        user = ensure_nonroot_sudo_user(req.local_username)
        if not is_absolute_path(req.path):
            raise HTTPException(
                status_code=400, detail=f"Path must be absolute: {req.path!r}"
            )
        res = run_argv(["sudo", "-n", "-u", user, "test", "-e", req.path])
        if res.returncode != 0:
            err_detail = res.stderr.strip()
            if err_detail:
                logger.warning(
                    "Agent validate_path failed: node_id=%s local_user=%s rc=%d stderr=%s",
                    node_id,
                    user,
                    res.returncode,
                    err_detail,
                )
            else:
                logger.debug(
                    "Agent validate_path not found: node_id=%s local_user=%s rc=%d",
                    node_id,
                    user,
                    res.returncode,
                )
        return ValidatePathResponse(
            exists=(res.returncode == 0),
            returncode=res.returncode,
            stderr=res.stderr,
        )

    @app.post(
        "/slurm/sbatch",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_sbatch(sub: RawJobSubmission) -> CommandResultResponse:
        if sub.node_id != node_id:
            raise HTTPException(
                status_code=400,
                detail=f"Submission node_id {sub.node_id!r} does not match agent {node_id!r}",
            )
        user = ensure_nonroot_sudo_user(sub.local_username)
        try:
            partition = validate_partition(sub.partition)
            qos = validate_qos(sub.qos)
            time_str = format_slurm_minutes(sub.walltime_limit_minutes)
            cleaned_dep = (
                validate_dependency(sub.dependency)
                if sub.dependency is not None
                else None
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if not is_absolute_path(sub.work_dir):
            raise HTTPException(
                status_code=400, detail=f"work_dir must be absolute: {sub.work_dir!r}"
            )
        if sub.script_path is not None and not is_absolute_path(sub.script_path):
            raise HTTPException(
                status_code=400,
                detail=f"script_path must be absolute: {sub.script_path!r}",
            )
        if sub.command is not None and "\x00" in sub.command:
            raise HTTPException(
                status_code=400, detail="command must not contain null bytes"
            )
        cleaned_command: Optional[str] = None
        if not sub.script_path:
            try:
                cleaned_command = validate_command(sub.command or "")
            except ValueError as exc:
                raise HTTPException(
                    status_code=400,
                    detail="Either script_path or command is required"
                    if not (sub.command and sub.command.strip())
                    else str(exc),
                ) from exc

        argv: List[str] = [
            "sudo",
            "-n",
            "-u",
            user,
            bin_path("sbatch"),
            "--parsable",
            f"--partition={partition}",
            f"--qos={qos}",
        ]
        if sub.gpu_count > 0:
            argv.append(f"--gpus={sub.gpu_count}")
        if sub.cpus is not None:
            argv.append(f"--cpus-per-task={sub.cpus}")
        if sub.mem_gb is not None:
            mem_mb = max(1, int(round(sub.mem_gb * 1024)))
            argv.append(f"--mem={mem_mb}M")
        argv.extend(
            [
                f"--time={time_str}",
                f"--chdir={sub.work_dir}",
            ]
        )
        if cleaned_dep:
            argv.append(f"--dependency={cleaned_dep}")
        if sub.hold:
            argv.append("--hold")
        if sub.script_path:
            argv.append(sub.script_path)
        else:
            assert cleaned_command is not None
            argv.append(f"--wrap={cleaned_command}")
        res = run_argv(argv)
        if res.returncode != 0:
            logger.warning(
                "Agent sbatch failed: node_id=%s local_user=%s partition=%s qos=%s gpus=%d rc=%d",
                node_id,
                user,
                partition,
                qos,
                sub.gpu_count,
                res.returncode,
            )
        else:
            submitted_id = res.stdout.strip().split(";", 1)[0]
            logger.info(
                "Agent sbatch succeeded: node_id=%s local_user=%s partition=%s qos=%s gpus=%d job_id=%s",
                node_id,
                user,
                partition,
                qos,
                sub.gpu_count,
                submitted_id,
            )
        return res

    @app.post(
        "/slurm/scancel",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_scancel(req: ScancelRequest) -> CommandResultResponse:
        try:
            job_id = validate_job_id(req.job_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return run_argv([bin_path("scancel"), job_id])

    @app.post(
        "/slurm/scontrol-update",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_scontrol_update(req: ScontrolUpdateRequest) -> CommandResultResponse:
        updates: List[str] = []
        try:
            job_id = validate_job_id(req.job_id)
            if req.nice is not None:
                updates.append(f"Nice={req.nice}")
            if req.qos is not None:
                updates.append(f"QOS={validate_qos(req.qos)}")
            if req.walltime_minutes is not None:
                updates.append(f"TimeLimit={format_slurm_minutes(req.walltime_minutes)}")
            if req.dependency is not None:
                if req.dependency == "":
                    updates.append("Dependency=")
                else:
                    updates.append(f"Dependency={validate_dependency(req.dependency)}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not updates:
            raise HTTPException(status_code=400, detail="No scontrol update fields given")

        argv = [bin_path("scontrol"), "update", f"JobId={job_id}", *updates]
        return run_argv(argv)

    @app.post(
        "/slurm/scontrol-release",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_scontrol_release(req: ScancelRequest) -> CommandResultResponse:
        try:
            job_id = validate_job_id(req.job_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return run_argv([bin_path("scontrol"), "release", job_id])

    @app.post(
        "/slurm/node/drain",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_drain_node(req: DrainNodeRequest) -> CommandResultResponse:
        try:
            reason = validate_single_line_reason(req.reason)
            slurm_node = (
                validate_partition(req.slurm_node_name)
                if req.slurm_node_name
                else node_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return run_argv(
            [
                bin_path("scontrol"),
                "update",
                f"NodeName={slurm_node}",
                "State=DRAIN",
                f"Reason={reason}",
            ]
        )

    @app.post(
        "/slurm/node/resume",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_resume_node(req: ResumeNodeRequest) -> CommandResultResponse:
        try:
            slurm_node = (
                validate_partition(req.slurm_node_name)
                if req.slurm_node_name
                else node_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return run_argv(
            [
                bin_path("scontrol"),
                "update",
                f"NodeName={slurm_node}",
                "State=RESUME",
            ]
        )

    @app.post(
        "/slurm/node/maintenance/list",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_list_maintenance_windows() -> CommandResultResponse:
        return run_argv(build_scontrol_list_reservations_argv(bin_path("scontrol")))

    @app.post(
        "/slurm/node/maintenance/create",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_create_maintenance_window(
        req: MaintenanceCreateAgentRequest,
    ) -> CommandResultResponse:
        try:
            slurm_node = (
                validate_partition(req.slurm_node_name)
                if req.slurm_node_name
                else node_id
            )
            argv = build_scontrol_create_maintenance_argv(
                bin_path("scontrol"),
                reservation_name=req.reservation_name,
                start_time=req.start_time,
                duration_minutes=req.duration_minutes,
                slurm_node_name=slurm_node,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return run_argv(argv)

    @app.post(
        "/slurm/node/maintenance/delete",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_delete_maintenance_window(
        req: MaintenanceDeleteAgentRequest,
    ) -> CommandResultResponse:
        cleaned = req.reservation_name.strip()
        if "\x00" in req.reservation_name:
            raise HTTPException(
                status_code=400, detail="reservation_name must not contain null bytes"
            )
        if not cleaned.startswith("labrack_maint_"):
            raise HTTPException(
                status_code=403,
                detail="Refusing to delete non-LabRack Slurm reservation.",
            )
        try:
            argv = build_scontrol_delete_maintenance_argv(
                bin_path("scontrol"),
                reservation_name=cleaned,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return run_argv(argv)

    @app.post(
        "/slurm/provision-user",
        response_model=CommandResultResponse,
        dependencies=[Depends(require_agent_bearer)],
    )
    def slurm_provision_user(
        req: ProvisionUserAgentRequest,
    ) -> CommandResultResponse:
        user = ensure_nonroot_sudo_user(req.local_username)
        add_argv, modify_argv = build_sacctmgr_provision_user_argvs(
            bin_path("sacctmgr"),
            local_username=user,
        )
        add_res = run_argv(add_argv)
        if add_res.returncode != 0:
            return add_res
        modify_res = run_argv(modify_argv)
        if modify_res.returncode != 0:
            return modify_res
        stdout_parts = [p for p in (add_res.stdout.strip(), modify_res.stdout.strip()) if p]
        stderr_parts = [p for p in (add_res.stderr.strip(), modify_res.stderr.strip()) if p]
        return CommandResultResponse(
            returncode=0,
            stdout="\n".join(stdout_parts),
            stderr="\n".join(stderr_parts),
        )

    return app


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint for launching the Route-2 per-workstation `lab-node-agent`."""
    parser = argparse.ArgumentParser(
        description="Run the non-root Route-2 Lab GPU Node Agent"
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to HelperConfig YAML (fallback: LABRACK_CONFIG, LAB_HELPER_CONFIG, or LABGPU_CONFIG)",
    )
    parser.add_argument(
        "--node-id",
        default=None,
        help="Configured node_id (fallback: LABRACK_NODE_ID or LABGPU_NODE_ID)",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="HTTP bind host (fallback: LABRACK_AGENT_HOST or LABGPU_AGENT_HOST, default: 0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="HTTP bind port (fallback: LABRACK_AGENT_PORT or LABGPU_AGENT_PORT, default: 8420)",
    )
    parser.add_argument(
        "--socket-path",
        default=None,
        help="Override Unix SO_PEERCRED socket path (fallback: LABRACK_PEERCRED_SOCKET or LABGPU_PEERCRED_SOCKET)",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate fleet config and node secrets, then exit without starting the agent",
    )
    args = parser.parse_args(argv)

    config_path = (
        args.config
        if args.config is not None
        else (
            os.environ.get("LABRACK_CONFIG", "").strip()
            or os.environ.get("LAB_HELPER_CONFIG", "").strip()
            or os.environ.get("LABGPU_CONFIG", "").strip()
        )
    ).strip()
    if not config_path:
        parser.error(
            "--config is required (or set LABRACK_CONFIG / LAB_HELPER_CONFIG / LABGPU_CONFIG)"
        )

    node_id = (
        args.node_id
        if args.node_id is not None
        else (
            os.environ.get("LABRACK_NODE_ID", "").strip()
            or os.environ.get("LABGPU_NODE_ID", "")
        )
    ).strip()
    if not node_id:
        parser.error("--node-id is required (or set LABRACK_NODE_ID)")

    host = (
        args.host
        if args.host is not None
        else (
            os.environ.get("LABRACK_AGENT_HOST", "").strip()
            or os.environ.get("LABGPU_AGENT_HOST", "")
        )
    ).strip() or "0.0.0.0"

    if args.port is not None:
        port = args.port
    else:
        raw_port = (
            os.environ.get("LABRACK_AGENT_PORT", "").strip()
            or os.environ.get("LABGPU_AGENT_PORT", "").strip()
        )
        if raw_port:
            try:
                port = int(raw_port)
            except ValueError:
                parser.error(f"Invalid LABRACK_AGENT_PORT value: {raw_port!r}")
        else:
            port = 8420
    if port < 1 or port > 65535:
        parser.error(f"Invalid HTTP bind port: {port}")

    if args.check_config:
        config = load_config(config_path)
        resolve_node_agent_secrets(config, node_id)
        return 0

    configure_logging()
    config = load_config(config_path)
    node_cfg, hmac_secret, agent_token = resolve_node_agent_secrets(
        config, node_id
    )
    app = create_node_agent_app(
        config=config,
        node_id=node_id,
        hmac_secret=hmac_secret,
        agent_token=agent_token,
    )

    env_socket = (
        os.environ.get("LABRACK_PEERCRED_SOCKET", "").strip()
        or os.environ.get("LABGPU_PEERCRED_SOCKET", "").strip()
    )
    socket_path = (
        (args.socket_path.strip() if args.socket_path is not None else "")
        or env_socket
        or node_cfg.peercred_socket_path
    )
    peercred_server: Optional[PeercredSocketServer] = None
    if hasattr(socket, "AF_UNIX"):
        peercred_server = PeercredSocketServer(
            socket_path=socket_path,
            node_id=node_id,
            hmac_secret=hmac_secret,
        )
        peercred_server.start()
        logger.info(
            "Peercred socket listening: node_id=%s socket=%s", node_id, socket_path
        )

    logger.info(
        "LabRack node agent starting: node_id=%s bind=%s:%d", node_id, host, port
    )

    try:
        uvicorn.run(app, host=host, port=port)
    finally:
        if peercred_server is not None:
            peercred_server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
