"""Production Route-2 Standard Slurm CLI adapter (Slurm 19.05 / 21.08 / 23.11).

Uses classic delimited Slurm commands (zero ``--json`` flags) either locally via
``subprocess.run(..., shell=False)`` or remotely via authenticated HTTP requests
to each workstation's ``node_agent``.
"""

from __future__ import annotations

import inspect
import logging
import os
import posixpath
import re
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import httpx

from labrack.adapters.lease_scheduler import LeaseCommand
from labrack.adapters.ports import (
    AdapterError,
    NodePrivilegeError,
    NodeUnreachableError,
    SlurmCommandError,
    SlurmSubmitError,
)
from labrack.config import HelperConfig, NodeConfig
from labrack.models import (
    EnforceableResourceLimit,
    QosName,
    RawAccountingJob,
    RawJobSubmission,
    RawMaintenanceWindow,
    RawPartitionDefaults,
    RawSlurmJob,
    RawSlurmNode,
)
from labrack.node_agent import (
    ALLOWED_QOS,
    build_sacct_usage_argv,
    build_sacctmgr_provision_user_argvs,
    build_scontrol_create_maintenance_argv,
    build_scontrol_delete_maintenance_argv,
    build_scontrol_list_reservations_argv,
    format_slurm_minutes,
    is_absolute_path,
    validate_command,
    validate_dependency,
    validate_job_id,
    validate_maintenance_duration_minutes,
    validate_maintenance_reservation_name,
    validate_maintenance_start_time,
    validate_partition,
    validate_qos,
    validate_sacct_start_time,
    validate_single_line_reason,
    validate_username,
)
from labrack.translator import normalize_slurm_state

ClockFn = Callable[[], datetime]

logger = logging.getLogger(__name__)

NODE_AGENT_PRIVILEGE_ERROR_MSG = (
    "Node agent privilege configuration error; please contact an administrator."
)
_SUDO_PRIVILEGE_ERROR_MARKERS = (
    "nonewprivs",
    "no new privileges",
    "effective uid is not 0",
    "password is required",
    "sudo:",
    "sudoers",
    "not allowed to execute",
    "must be owned by uid 0",
    "setuid",
)


def _is_sudo_privilege_error(stderr: str) -> bool:
    lowered = stderr.lower()
    return any(marker in lowered for marker in _SUDO_PRIVILEGE_ERROR_MARKERS)


def _extract_scontrol_array_display_id(kv: Dict[str, str]) -> Optional[str]:
    """Build squeue-compatible array job ID (e.g. '44_1' or '44_[2-3]') from scontrol kv."""
    array_job_id = _clean_nullable(kv.get("ArrayJobId"))
    array_task_id = _clean_nullable(kv.get("ArrayTaskId"))
    if not array_job_id or not array_task_id or array_task_id.upper() == "N/A":
        return None
    if array_task_id.isdigit():
        return f"{array_job_id}_{array_task_id}"
    return f"{array_job_id}_[{array_task_id}]"

_KNOWN_SLURM_KEYS = frozenset(
    {
        "QOS",
        "TRES",
        "GRES",
        "GRES_IDX",
        "UID",
        "GID",
        "ID",
    }
)
_KEY_EQ_RE = re.compile(r"(?:^|\s)([A-Z][A-Za-z0-9_/+:-]*)=")
_IDX_RE = re.compile(r"IDX:([0-9,-]+)")
_USERID_RE = re.compile(r"^([^\s(]+)(?:\(\d+\))?$")
_MEM_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?)[nc]?$", re.IGNORECASE)
_ALLOCATED_STATES = {"running", "starting", "suspended", "completing"}
_TERMINAL_STATES = {"completed", "cancelled", "timeout", "failed"}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _default_local_runner(
    _node_id: str, argv: Sequence[str], timeout: float
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        shell=False,
        check=False,
        timeout=timeout,
    )


def _wrap_runner(runner: Any, timeout: float) -> Callable[[str, Sequence[str]], subprocess.CompletedProcess[str]]:
    sig = inspect.signature(runner)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(
        p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()
    )
    if has_varargs or len(positional) >= 3:
        return lambda node_id, argv: runner(node_id, argv, timeout)
    if len(positional) == 2:
        return lambda node_id, argv: runner(node_id, argv)
    return lambda _node_id, argv: runner(argv)


def _is_slurm_field_key(key: str) -> bool:
    return key in _KNOWN_SLURM_KEYS or any(ch.islower() for ch in key)


def _parse_key_value_line(line: str) -> Dict[str, str]:
    matches = [
        m for m in _KEY_EQ_RE.finditer(line) if _is_slurm_field_key(m.group(1))
    ]
    if not matches:
        return {}
    fields: Dict[str, str] = {}
    for idx, match in enumerate(matches):
        key = match.group(1)
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(line)
        fields[key] = line[start:end].strip()
    return fields


def _parse_cpu_id_spec(spec: str) -> List[int]:
    """Parse Slurm CPU ID range lists (e.g. ``0-15,32-47`` or ``0-3,8``) into sorted core IDs."""
    cleaned = (spec or "").strip()
    if not cleaned or cleaned.upper() in {"N/A", "NONE", "(NULL)"}:
        return []
    cores: List[int] = []
    seen: Set[int] = set()
    for part in cleaned.split(","):
        token = part.strip().split("(")[0].strip()
        if not token:
            continue
        if "-" in token:
            lo_s, hi_s = token.split("-", 1)
            if lo_s.isdigit() and hi_s.isdigit():
                lo, hi = int(lo_s), int(hi_s)
                if abs(hi - lo) <= 4096:
                    for val in range(min(lo, hi), max(lo, hi) + 1):
                        if val not in seen:
                            seen.add(val)
                            cores.append(val)
        elif token.isdigit():
            val = int(token)
            if val not in seen:
                seen.add(val)
                cores.append(val)
    return sorted(cores)


def _parse_idx_spec(text: str) -> List[int]:
    match = _IDX_RE.search(text)
    if not match:
        return []
    indices: List[int] = []
    seen: Set[int] = set()
    for part in match.group(1).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            if lo_s.isdigit() and hi_s.isdigit():
                lo, hi = int(lo_s), int(hi_s)
                for val in range(min(lo, hi), max(lo, hi) + 1):
                    if val not in seen:
                        seen.add(val)
                        indices.append(val)
        elif part.isdigit():
            val = int(part)
            if val not in seen:
                seen.add(val)
                indices.append(val)
    return sorted(indices)


def _parse_slurm_mem_gb(raw: str) -> float:
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in {"n/a", "none", "(null)"}:
        return 0.0
    match = _MEM_RE.match(cleaned)
    if not match:
        return 0.0
    num = float(match.group(1))
    if num <= 0.0:
        return 0.0
    unit = (match.group(2) or "M").upper()
    divisor = {"T": 1.0 / 1024.0, "G": 1.0, "M": 1024.0, "K": 1024.0 * 1024.0}.get(
        unit, 1024.0
    )
    val = num / divisor
    decimals = 4 if unit == "K" else 3
    return round(val, decimals) if val >= 10 ** (-decimals) else val


def _parse_slurm_duration_minutes(raw: str, *, minimum: int = 0) -> int:
    cleaned = raw.strip()
    if not cleaned or cleaned.upper() in {"N/A", "NONE", "(NULL)", "INVALID"}:
        return minimum
    if cleaned.upper() == "UNLIMITED":
        return max(minimum, 10080)
    days = 0
    rest = cleaned
    if "-" in cleaned:
        day_part, rest = cleaned.split("-", 1)
        if day_part.isdigit():
            days = int(day_part)
    parts = rest.split(":")
    try:
        if len(parts) == 3:
            hours, mins, secs = int(parts[0]), int(parts[1]), int(parts[2])
            total = days * 1440 + hours * 60 + mins + (1 if secs >= 30 and minimum > 0 else 0)
        elif len(parts) == 2:
            mins, secs = int(parts[0]), int(parts[1])
            total = days * 1440 + mins + (1 if secs >= 30 and minimum > 0 else 0)
        elif len(parts) == 1 and parts[0].isdigit():
            total = days * 1440 + int(parts[0])
        else:
            return minimum
    except ValueError:
        return minimum
    return max(minimum, total)


def _has_finite_limit(raw: str) -> bool:
    """Only measured limits can be extended, never legacy display fallbacks."""
    text = raw.strip()
    return bool(
        re.fullmatch(r"(?:\d+-)?\d+(?::[0-5]\d){0,2}", text)
        and _parse_slurm_duration_minutes(text) > 0
    )


def _parse_slurm_datetime(raw: str) -> Optional[datetime]:
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in {"unknown", "n/a", "none", "(null)"}:
        return None
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc)


def _parse_slurm_utc_datetime(raw: str) -> Optional[datetime]:
    """Parse Slurm datetime emitted under ``TZ=UTC`` (naive strings are UTC)."""
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in {"unknown", "n/a", "none", "(null)"}:
        return None
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_slurm_cpu_seconds(raw: str) -> Optional[float]:
    """Parse Slurm ``TotalCPU`` or ``Elapsed`` strings (``D-HH:MM:SS``, ``HH:MM:SS``, ``MM:SS.mmm``) to seconds."""
    cleaned = raw.strip()
    if not cleaned or cleaned.upper() in {"N/A", "NONE", "(NULL)", "INVALID"}:
        return None
    days = 0
    rest = cleaned
    if "-" in cleaned:
        day_part, rest = cleaned.split("-", 1)
        if not day_part.isdigit():
            return None
        days = int(day_part)
    parts = rest.split(":")
    try:
        if len(parts) == 3:
            hours, mins, secs = int(parts[0]), int(parts[1]), float(parts[2])
            total = days * 86400.0 + hours * 3600.0 + mins * 60.0 + secs
        elif len(parts) == 2:
            mins, secs = int(parts[0]), float(parts[1])
            total = days * 86400.0 + mins * 60.0 + secs
        elif len(parts) == 1:
            total = days * 86400.0 + float(parts[0])
        else:
            return None
    except ValueError:
        return None
    return max(0.0, total)


_RSS_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([BKMGT]?)$", re.IGNORECASE)


def _parse_slurm_rss_gb(raw: str) -> Optional[float]:
    """Parse Slurm ``MaxRSS`` (e.g. ``18636800K``, ``18.2G``, ``512M``, or raw bytes) to GB."""
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in {"n/a", "none", "(null)"}:
        return None
    match = _RSS_RE.match(cleaned)
    if not match:
        return None
    num = float(match.group(1))
    if num <= 0.0:
        return None
    unit = (match.group(2) or "B").upper()
    divisor = {
        "T": 1.0 / 1024.0,
        "G": 1.0,
        "M": 1024.0,
        "K": 1024.0 * 1024.0,
        "B": 1024.0 * 1024.0 * 1024.0,
    }.get(unit, 1024.0 * 1024.0 * 1024.0)
    return round(num / divisor, 3)


def is_interactive_accounting_job(
    *,
    qos: str,
    job_name: Optional[str],
    comment: Optional[str],
    submit_line: Optional[str],
    has_interactive_step: bool = False,
) -> bool:
    """Return True if an accounting record belongs to an interactive lease/session."""
    if qos.strip().lower() == "dev":
        return True
    if has_interactive_step:
        return True
    if comment and "labrack:lease:" in comment.lower():
        return True
    if job_name and job_name.strip().lower() == "labrack-interactive":
        return True
    if submit_line:
        first_tok = submit_line.strip().split(None, 1)[0].strip("'\"") if submit_line.strip() else ""
        if posixpath.basename(first_tok).lower() in {"srun", "salloc"}:
            return True
    return False


def parse_sacct_usage_output(
    node_id: str,
    stdout: str,
    *,
    default_partition: str = "main",
    local_username_filter: Optional[str] = None,
) -> List[RawAccountingJob]:
    """Parse non-`-X` ``sacct`` output (parent + step rows) into RawAccountingJob records.

    Expected 16 pipe-delimited fields with ``SubmitLine`` last so embedded pipes stay intact:
    ``JobID|User|Partition|QOS|State|AllocTRES|AllocCPUS|Timelimit|ElapsedRaw|TotalCPU|MaxRSS|JobName|Comment|Start|End|SubmitLine``
    """
    parents: Dict[str, Dict[str, Any]] = {}
    steps: Dict[str, List[Dict[str, Any]]] = {}
    order: List[str] = []

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("|", 15)
        if len(parts) < 15:
            continue
        while len(parts) < 16:
            parts.append("")
        raw_job_id = parts[0].strip()
        if not raw_job_id:
            continue
        if "." in raw_job_id:
            base_id, step_suffix = raw_job_id.split(".", 1)
            steps.setdefault(base_id, []).append(
                {
                    "suffix": step_suffix.strip().lower(),
                    "total_cpu": _parse_slurm_cpu_seconds(parts[9]),
                    "max_rss_gb": _parse_slurm_rss_gb(parts[10]),
                }
            )
            continue

        if raw_job_id in parents:
            continue
        user = parts[1].strip() or local_username_filter or "unknown"
        if local_username_filter and user != local_username_filter:
            continue
        order.append(raw_job_id)

        elapsed_raw_str = parts[8].strip()
        if elapsed_raw_str.isdigit():
            elapsed_seconds = int(elapsed_raw_str)
        else:
            parsed_elapsed = _parse_slurm_cpu_seconds(elapsed_raw_str)
            elapsed_seconds = int(round(parsed_elapsed)) if parsed_elapsed is not None else 0

        timelimit_raw = parts[7].strip()
        if not timelimit_raw or timelimit_raw.upper() in {
            "UNLIMITED",
            "PARTITION_LIMIT",
            "N/A",
            "NONE",
            "(NULL)",
            "INVALID",
        }:
            timelimit_minutes: Optional[int] = None
        else:
            parsed_tl = _parse_slurm_duration_minutes(timelimit_raw, minimum=0)
            timelimit_minutes = parsed_tl if parsed_tl > 0 else None

        alloc_tres = parts[5].strip()
        tres_map = _parse_tres_dict(alloc_tres)
        gpu_count = _extract_gpu_count_from_tres(alloc_tres) or 0
        alloc_cpus_raw = parts[6].strip()
        if alloc_cpus_raw.isdigit() and int(alloc_cpus_raw) > 0:
            cpus_allocated = int(alloc_cpus_raw)
        elif tres_map.get("cpu", "").isdigit() and int(tres_map["cpu"]) > 0:
            cpus_allocated = int(tres_map["cpu"])
        else:
            cpus_allocated = 1

        parents[raw_job_id] = {
            "user": user,
            "partition": parts[2].strip() or default_partition,
            "qos": parts[3].strip().lower() or "normal",
            "state": parts[4].strip().split()[0].rstrip("+").upper() or "UNKNOWN",
            "gpu_count": gpu_count,
            "cpus_allocated": cpus_allocated,
            "timelimit_minutes": timelimit_minutes,
            "elapsed_seconds": max(0, elapsed_seconds),
            "parent_total_cpu": _parse_slurm_cpu_seconds(parts[9]),
            "parent_max_rss_gb": _parse_slurm_rss_gb(parts[10]),
            "job_name": _clean_nullable(parts[11]),
            "comment": _clean_nullable(parts[12]),
            "started_at": _parse_slurm_utc_datetime(parts[13]),
            "ended_at": _parse_slurm_utc_datetime(parts[14]),
            "submit_line": _clean_nullable(parts[15]),
        }

    results: List[RawAccountingJob] = []
    for job_id in order:
        p = parents[job_id]
        job_steps = steps.get(job_id, [])
        has_batch_step = any(s["suffix"] == "batch" for s in job_steps)
        has_interactive_step = any(s["suffix"] == "interactive" for s in job_steps)

        non_extern_cpus = [
            s["total_cpu"]
            for s in job_steps
            if s["suffix"] != "extern" and s["total_cpu"] is not None
        ]
        all_step_cpus = [
            s["total_cpu"] for s in job_steps if s["total_cpu"] is not None
        ]
        step_cpu_sum: Optional[float] = None
        if non_extern_cpus:
            step_cpu_sum = sum(non_extern_cpus)
        elif all_step_cpus:
            step_cpu_sum = sum(all_step_cpus)

        parent_cpu = p["parent_total_cpu"]
        # Treat parent 00:00:00 with no positive step CPU as unavailable (null)
        # per contract.md so RUNNING or jobacct_gather/none jobs never emit fake 0.0%.
        candidate_cpu: Optional[float] = None
        if step_cpu_sum is not None and step_cpu_sum > 0.0:
            candidate_cpu = (
                max(parent_cpu, step_cpu_sum)
                if parent_cpu is not None and parent_cpu > 0.0
                else step_cpu_sum
            )
        elif parent_cpu is not None and parent_cpu > 0.0:
            candidate_cpu = parent_cpu
        total_cpu_seconds: Optional[float] = candidate_cpu

        rss_candidates = [
            v
            for v in [p["parent_max_rss_gb"], *(s["max_rss_gb"] for s in job_steps)]
            if v is not None and v > 0.0
        ]
        max_rss_gb = max(rss_candidates) if rss_candidates else None

        submit_line = p["submit_line"]
        first_cmd = (
            posixpath.basename(submit_line.strip().split(None, 1)[0].strip("'\"")).lower()
            if submit_line and submit_line.strip()
            else ""
        )
        # Fallback for non-`--pty` srun/salloc when SubmitLine is omitted by Slurm:
        # sbatch jobs always produce a `.batch` step once started, whereas srun jobs
        # produce `.0`/`.extern` without `.batch`.
        missing_batch_step_without_sbatch = (
            bool(job_steps) and not has_batch_step and first_cmd != "sbatch"
        )
        interactive = (
            is_interactive_accounting_job(
                qos=p["qos"],
                job_name=p["job_name"],
                comment=p["comment"],
                submit_line=submit_line,
                has_interactive_step=has_interactive_step,
            )
            or missing_batch_step_without_sbatch
        )

        results.append(
            RawAccountingJob(
                node_id=node_id,
                job_id=job_id,
                local_username=p["user"],
                partition=p["partition"],
                qos=p["qos"],
                state=p["state"],
                job_name=p["job_name"],
                comment=p["comment"],
                gpu_count=p["gpu_count"],
                cpus_allocated=p["cpus_allocated"],
                timelimit_minutes=p["timelimit_minutes"],
                elapsed_seconds=p["elapsed_seconds"],
                total_cpu_seconds=total_cpu_seconds,
                max_rss_gb=max_rss_gb,
                submit_line=p["submit_line"],
                started_at=p["started_at"],
                ended_at=p["ended_at"],
                has_batch_step=has_batch_step,
                is_interactive=interactive,
            )
        )
    return results


def parse_scontrol_reservations_output(
    node_id: str,
    stdout: str,
    *,
    belongs_to_other_node: Optional[Callable[[str], bool]] = None,
) -> List[RawMaintenanceWindow]:
    """Parse ``env TZ=UTC scontrol show reservation -o`` output into RawMaintenanceWindow list."""
    windows: List[RawMaintenanceWindow] = []
    seen: Set[str] = set()
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or "ReservationName=" not in line:
            continue
        kv = _parse_key_value_line(line)
        name = _clean_nullable(kv.get("ReservationName"))
        if not name or name in seen:
            continue
        raw_nodes = _clean_nullable(kv.get("Nodes"))
        if raw_nodes is not None and belongs_to_other_node is not None:
            if belongs_to_other_node(raw_nodes):
                continue

        start_dt = _parse_slurm_utc_datetime(kv.get("StartTime", ""))
        end_dt = _parse_slurm_utc_datetime(kv.get("EndTime", ""))
        if start_dt is None or end_dt is None:
            continue

        parsed_dur = _parse_slurm_duration_minutes(kv.get("Duration", ""), minimum=0)
        if parsed_dur <= 0:
            parsed_dur = max(0, int(round((end_dt - start_dt).total_seconds() / 60.0)))

        raw_flags = _clean_nullable(kv.get("Flags")) or ""
        flags = [f.strip() for f in raw_flags.split(",") if f.strip()]

        raw_state = (kv.get("State") or "").strip().upper()
        state: str = "ACTIVE" if raw_state == "ACTIVE" else "INACTIVE"

        seen.add(name)
        windows.append(
            RawMaintenanceWindow(
                reservation_name=name,
                node_id=node_id,
                start_time=start_dt,
                end_time=end_dt,
                duration_minutes=parsed_dur,
                state=state,  # type: ignore[arg-type]
                flags=flags,
                reason=_clean_nullable(kv.get("Comment")),
                is_labrack_managed=name.startswith("labrack_maint_"),
            )
        )
    windows.sort(key=lambda w: (w.start_time, w.reservation_name))
    return windows


def _parse_tres_dict(tres_str: str) -> Dict[str, str]:
    result: Dict[str, str] = {}
    if not tres_str or tres_str.lower() in {"(null)", "none", "n/a"}:
        return result
    for item in tres_str.split(","):
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        result[k.strip().lower()] = v.strip()
    return result


def _node_identity_aliases(name: str) -> Set[str]:
    cleaned = (name or "").strip().lower()
    if not cleaned:
        return set()
    aliases = {cleaned}
    short = cleaned.split(".", 1)[0]
    if short:
        aliases.add(short)
    return aliases


def _parse_node_alloc_tres(
    nd_kv_lower: Dict[str, str],
    *,
    sinfo_cpus_allocated: Optional[int] = None,
) -> Tuple[bool, int, float, bool]:
    """Parse ``AllocTRES`` from ``scontrol show node -o`` with strict consistency checks.

    Returns ``(allocation_data_known, gpus_allocated, mem_allocated_gb, has_conflict)``.
    Any missing, malformed, duplicate, or contradictory data yields ``known=False`` so
    callers never infer free GPU capacity from unreliable state. ``has_conflict`` is
    set whenever positive allocation evidence or cross-field mismatches contradict
    an empty/idle interpretation (or ``sinfo`` CPU parsing failed).
    """
    alloc_mem_raw = nd_kv_lower.get("allocmem", "").strip()
    alloc_mem_gb: Optional[float] = None
    alloc_mem_invalid = False
    if alloc_mem_raw and alloc_mem_raw.lower() not in {"(null)", "none", "n/a"}:
        if alloc_mem_raw.isdigit():
            alloc_mem_gb = round(int(alloc_mem_raw) / 1024.0, 2)
        else:
            alloc_mem_invalid = True

    cpu_alloc_raw = nd_kv_lower.get("cpualloc", "").strip()
    scontrol_cpu_alloc: Optional[int] = None
    cpu_alloc_invalid = False
    if cpu_alloc_raw and cpu_alloc_raw.lower() not in {"(null)", "none", "n/a"}:
        if cpu_alloc_raw.isdigit():
            scontrol_cpu_alloc = int(cpu_alloc_raw)
        else:
            cpu_alloc_invalid = True

    has_alloctres_key = "alloctres" in nd_kv_lower
    raw_alloc = nd_kv_lower.get("alloctres", "").strip() if has_alloctres_key else ""
    raw_alloc_empty = not raw_alloc or raw_alloc.lower() in {"(null)", "none"}

    seen_keys: Set[str] = set()
    agg_gpu: Optional[int] = None
    typed_gpu_sum = 0
    has_typed_gpu = False
    tres_mem_gb: Optional[float] = None
    tres_cpu: Optional[int] = None
    tres_malformed = False
    duplicate_key = False
    saw_positive_tres = False

    if has_alloctres_key and not raw_alloc_empty:
        for item in raw_alloc.split(","):
            token = item.strip()
            if not token:
                continue
            if "=" not in token:
                tres_malformed = True
                continue
            k, v = token.split("=", 1)
            k_l = k.strip().lower()
            v_clean = v.strip().split("(")[0].strip()
            if not k_l:
                tres_malformed = True
                continue
            is_dup = k_l in seen_keys
            if is_dup:
                duplicate_key = True
            seen_keys.add(k_l)
            if k_l == "gres/gpu":
                if not v_clean.isdigit():
                    tres_malformed = True
                else:
                    val = int(v_clean)
                    saw_positive_tres = saw_positive_tres or val > 0
                    if not is_dup:
                        agg_gpu = val
            elif k_l.startswith("gres/gpu:"):
                if not v_clean.isdigit():
                    tres_malformed = True
                else:
                    val = int(v_clean)
                    saw_positive_tres = saw_positive_tres or val > 0
                    if not is_dup:
                        typed_gpu_sum += val
                        has_typed_gpu = True
            elif k_l == "mem":
                if v_clean.lower() in {"0", "0k", "0m", "0g", "0t"}:
                    if not is_dup:
                        tres_mem_gb = 0.0
                elif not _MEM_RE.match(v_clean):
                    tres_malformed = True
                else:
                    parsed_mem = round(_parse_slurm_mem_gb(v_clean), 2)
                    saw_positive_tres = saw_positive_tres or parsed_mem > 0.0
                    if not is_dup:
                        tres_mem_gb = parsed_mem
            elif k_l == "cpu":
                if not v_clean.isdigit():
                    tres_malformed = True
                else:
                    val = int(v_clean)
                    saw_positive_tres = saw_positive_tres or val > 0
                    if not is_dup:
                        tres_cpu = val

    has_positive_evidence = (
        (scontrol_cpu_alloc is not None and scontrol_cpu_alloc > 0)
        or (alloc_mem_gb is not None and alloc_mem_gb > 0.0)
        or saw_positive_tres
    )

    cpu_mismatch = (
        (
            sinfo_cpus_allocated is not None
            and scontrol_cpu_alloc is not None
            and scontrol_cpu_alloc != sinfo_cpus_allocated
        )
        or (
            sinfo_cpus_allocated is not None
            and tres_cpu is not None
            and tres_cpu != sinfo_cpus_allocated
        )
        or (
            scontrol_cpu_alloc is not None
            and tres_cpu is not None
            and tres_cpu != scontrol_cpu_alloc
        )
    )
    gpu_mismatch = (
        agg_gpu is not None and has_typed_gpu and typed_gpu_sum != agg_gpu
    )
    mem_mismatch = False
    if tres_mem_gb is not None and alloc_mem_gb is not None:
        if (tres_mem_gb == 0.0) != (alloc_mem_gb == 0.0):
            mem_mismatch = True
        else:
            mem_tol = max(1.0, 0.05 * max(tres_mem_gb, alloc_mem_gb))
            if abs(tres_mem_gb - alloc_mem_gb) > mem_tol:
                mem_mismatch = True

    has_conflict = (
        sinfo_cpus_allocated is None
        or (sinfo_cpus_allocated == 0 and has_positive_evidence)
        or cpu_mismatch
        or gpu_mismatch
        or mem_mismatch
        or duplicate_key
    )

    if not has_alloctres_key or alloc_mem_invalid or cpu_alloc_invalid or has_conflict or tres_malformed:
        return False, 0, 0.0, has_conflict

    if raw_alloc_empty:
        if (
            sinfo_cpus_allocated > 0
            or (scontrol_cpu_alloc is not None and scontrol_cpu_alloc > 0)
            or (alloc_mem_gb is not None and alloc_mem_gb > 0.0)
        ):
            return False, 0, 0.0, has_conflict
        return True, 0, 0.0, False

    gpus_allocated = (
        agg_gpu if agg_gpu is not None else (typed_gpu_sum if has_typed_gpu else 0)
    )
    if tres_mem_gb is not None:
        mem_gb = tres_mem_gb
    elif alloc_mem_gb is not None:
        mem_gb = alloc_mem_gb
    else:
        mem_gb = 0.0
    return True, gpus_allocated, mem_gb, False


def _extract_gpu_count_from_tres(tres_str: str) -> Optional[int]:
    tres = _parse_tres_dict(tres_str)
    agg: Optional[int] = None
    if "gres/gpu" in tres:
        val = tres["gres/gpu"].split("(")[0].strip()
        if val.isdigit():
            agg = int(val)
    total = 0
    found_typed = False
    for key, val in tres.items():
        if key.startswith("gres/gpu:"):
            num_str = val.split("(")[0].strip()
            if num_str.isdigit():
                total += int(num_str)
                found_typed = True
    if agg is not None and found_typed and total != agg:
        return None
    if agg is not None:
        return agg
    return total if found_typed else None


def _extract_gpu_count_from_tres_per(tres_str: str) -> Optional[int]:
    """Parse Slurm TresPerJob/TresPerNode specs like `gres/gpu:2` or `gres/gpu:rtx_4090:2`."""
    cleaned = tres_str.strip()
    if not cleaned or cleaned.lower() in {"(null)", "none", "n/a"}:
        return None
    total = 0
    found = False
    for item in cleaned.split(","):
        token = item.strip().split("(")[0].strip()
        if not token:
            continue
        if "=" in token:
            key, val = token.split("=", 1)
            key_l = key.strip().lower()
            val_s = val.strip()
            if (key_l == "gres/gpu" or key_l.startswith("gres/gpu:")) and val_s.isdigit():
                total += int(val_s)
                found = True
            continue
        if token.lower().startswith("gres/gpu:"):
            parts = token.split(":")
            if len(parts) >= 2 and parts[-1].isdigit():
                total += int(parts[-1])
                found = True
    return total if found else None


def _extract_gpu_count_from_gres_opt(gres_str: str) -> Optional[int]:
    cleaned = gres_str.strip()
    if not cleaned or cleaned.lower() in {"(null)", "none", "n/a"}:
        return None
    total = 0
    found = False
    for item in cleaned.split(","):
        token = item.strip().split("(")[0]
        if not token.lower().startswith("gpu"):
            continue
        parts = token.split(":")
        if len(parts) >= 2 and parts[-1].isdigit():
            total += int(parts[-1])
            found = True
    return total if found else None


def _extract_gpu_count_from_gres(gres_str: str) -> int:
    return _extract_gpu_count_from_gres_opt(gres_str) or 0


def _normalize_qos(raw_qos: str) -> QosName:
    cleaned = raw_qos.strip().lower()
    if cleaned in ALLOWED_QOS:
        return cleaned  # type: ignore[return-value]
    return "normal"


def _clean_nullable(val: Optional[str]) -> Optional[str]:
    if val is None:
        return None
    cleaned = val.strip()
    if not cleaned or cleaned.lower() in {"(null)", "none", "n/a"}:
        return None
    return cleaned


def _parse_scontrol_dependency(raw: Optional[str]) -> Optional[str]:
    cleaned = _clean_nullable(raw)
    if cleaned is None:
        return None
    stripped = re.sub(r"\([^)]*\)", "", cleaned).strip()
    return _clean_nullable(stripped)


class Route2SlurmAdapter:
    """Route-2 SlurmAdapter over classic delimited CLI commands (local or HTTP agent)."""

    def __init__(
        self,
        config: HelperConfig,
        *,
        runner: Optional[Any] = None,
        http_client: Optional[httpx.Client] = None,
        transport: Optional[httpx.BaseTransport] = None,
        clock: ClockFn = _utc_now,
        timeout: float = 15.0,
        partition_cache_ttl_seconds: float = 300.0,
        partition_negative_cache_ttl_seconds: float = 30.0,
    ) -> None:
        self._config = config
        self._clock = clock
        self._timeout = timeout
        self._partition_cache_ttl_seconds = max(0.0, float(partition_cache_ttl_seconds))
        self._partition_negative_cache_ttl_seconds = max(
            0.0, float(partition_negative_cache_ttl_seconds)
        )
        self._partition_cache: Dict[str, Tuple[datetime, Dict[str, RawPartitionDefaults]]] = {}
        self._partition_negative_cache: Dict[str, datetime] = {}
        self._partition_locks_guard = threading.Lock()
        self._partition_node_locks: Dict[str, threading.Lock] = {}
        self._is_custom_runner = runner is not None
        self._local_runner = (
            _wrap_runner(runner, timeout)
            if runner is not None
            else (lambda node_id, argv: _default_local_runner(node_id, argv, timeout))
        )
        self._discovered_slurm_nodes: Dict[str, str] = {}
        self._coexistence_cache: Dict[str, Tuple[datetime, bool]] = {}
        if http_client is not None:
            self._client = http_client
            self._owns_client = False
        else:
            self._client = httpx.Client(transport=transport, timeout=timeout)
            self._owns_client = True

    def _lease_action(self, action: str, record: dict, minutes: int | None = None):
        from labrack.adapters.lease import SchedulerFailure, cancel_not_sent, local_action

        node = self._require_node(record["node_id"])
        command = LeaseCommand(**{
            key: record[key] for key in LeaseCommand.model_fields if key in record
        })
        checked = command.checked(self._config, node.node_id)
        if not node.agent_url:
            return local_action(action, checked, minutes)
        payload = {"command": command.model_dump(), "minutes": minutes}
        try:
            data = self._post_agent(node, f"/slurm/lease/{action}", payload)
        except NodeUnreachableError as exc:
            # A read timeout, like a lost reply, cannot prove non-delivery.
            if action == "cancel" and isinstance(
                exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
            ):
                raise cancel_not_sent() from exc
            raise
        if "failure" in data:
            raise SchedulerFailure(**data["failure"])
        if "result" not in data:
            raise AdapterError("Missing lease operation result")
        return data["result"]

    def lease_submit(self, record: dict) -> dict:
        return self._lease_action("submit", record)

    def lease_observe(self, record: dict) -> dict | None:
        return self._lease_action("observe", record)

    def lease_reconcile(self, record: dict) -> list[dict]:
        result = self._lease_action("reconcile", record)
        if not isinstance(result, list):
            raise AdapterError("Invalid lease reconcile response")
        return result

    def supports_interactive_coexistence(self, node_id: str) -> bool:
        """Fail-closed mixed-version gate for interactive coexistence on a target node."""
        from labrack.node_agent import detect_interactive_coexistence

        node = self._require_node(node_id)
        if node.interactive_coexistence is not None:
            return bool(node.interactive_coexistence)
        if not node.agent_url:
            return detect_interactive_coexistence(node)
        now = self._clock()
        cached = self._coexistence_cache.get(node_id)
        if cached is not None and 0.0 <= (now - cached[0]).total_seconds() < 30.0:
            return cached[1]
        url = node.agent_url.rstrip("/") + "/slurm/lease/capabilities"
        headers: Dict[str, str] = {"Accept": "application/json"}
        token = self._resolve_agent_token(node)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        supported = False
        try:
            resp = self._client.get(url, headers=headers)
            if resp.status_code == 200:
                payload = resp.json()
                supported = isinstance(payload, dict) and payload.get("interactive_coexistence") is True
        except (httpx.HTTPError, ValueError):
            supported = False
        self._coexistence_cache[node_id] = (now, supported)
        return supported

    def lease_activity(self, record: dict) -> dict | None:
        return self._lease_action("activity", record)

    def lease_cancel(self, record: dict) -> None:
        self._lease_action("cancel", record)

    def lease_update(self, record: dict, minutes: int) -> None:
        self._lease_action("update", record, minutes)

    def lease_contested(self, record: dict) -> bool:
        return self._lease_action("contested", record) is not False

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def invalidate_partition_cache(self, node_id: Optional[str] = None) -> None:
        """Invalidate positive and negative ``scontrol show partition -o`` cache entries.

        In production, configuration reloads either rebuild ``Route2SlurmAdapter``
        (starting with empty caches) or invoke this method explicitly.
        """
        if node_id is None:
            self._partition_cache.clear()
            self._partition_negative_cache.clear()
        else:
            self._partition_cache.pop(node_id, None)
            self._partition_negative_cache.pop(node_id, None)

    def _get_partition_lock(self, node_id: str) -> threading.Lock:
        with self._partition_locks_guard:
            lock = self._partition_node_locks.get(node_id)
            if lock is None:
                lock = threading.Lock()
                self._partition_node_locks[node_id] = lock
            return lock

    def _get_fresh_cached_partition_map(
        self, node_id: str, now: datetime
    ) -> Optional[Dict[str, RawPartitionDefaults]]:
        cached = self._partition_cache.get(node_id)
        if cached is None:
            return None
        fetched_at, part_map = cached
        age = (now - fetched_at).total_seconds()
        if 0.0 <= age < self._partition_cache_ttl_seconds:
            return part_map
        return None

    def _get_fresh_cached_partition_default(
        self, node_id: str, partition: str, now: datetime
    ) -> Optional[RawPartitionDefaults]:
        part_map = self._get_fresh_cached_partition_map(node_id, now)
        if part_map is None:
            return None
        found = part_map.get(partition)
        return found.model_copy(deep=True) if found is not None else None

    @staticmethod
    def _parse_partition_line(line: str) -> Optional[RawPartitionDefaults]:
        kv = _parse_key_value_line(line)
        kv_lower = {k.lower(): v for k, v in kv.items()}
        name = kv_lower.get("partitionname", "").strip()
        if not name:
            return None

        nested_kv: Dict[str, str] = {}
        job_defaults_raw = kv_lower.get("jobdefaults", "").strip()
        if job_defaults_raw and job_defaults_raw.lower() not in {"(null)", "none", "n/a"}:
            for item in job_defaults_raw.split(","):
                token = item.strip()
                if not token or "=" not in token:
                    continue
                k, v = token.split("=", 1)
                k_l = k.strip().lower()
                v_s = v.strip()
                if k_l and v_s and v_s.lower() not in {"(null)", "none", "n/a"}:
                    nested_kv[k_l] = v_s

        def _pos_int(raw: str) -> Optional[int]:
            cleaned = raw.strip()
            if cleaned.isdigit():
                val = int(cleaned)
                return val if val > 0 else None
            return None

        def _pos_mem_gb(raw: str) -> Optional[float]:
            cleaned = raw.strip()
            if not cleaned or cleaned.upper() in {"UNLIMITED", "INFINITE", "NONE", "N/A", "(NULL)"}:
                return None
            gb = _parse_slurm_mem_gb(cleaned)
            return gb if gb > 0.0 else None

        def _merge_int(key: str) -> Optional[int]:
            return _pos_int(nested_kv.get(key, "")) or _pos_int(kv_lower.get(key, ""))

        def _merge_mem_gb(key: str) -> Optional[float]:
            val = _pos_mem_gb(nested_kv.get(key, ""))
            if val is not None:
                return val
            return _pos_mem_gb(kv_lower.get(key, ""))

        max_time_raw = kv_lower.get("maxtime", "").strip()
        max_time_minutes: Optional[int] = None
        if max_time_raw and max_time_raw.upper() not in {"UNLIMITED", "INFINITE", "NONE", "N/A", "(NULL)"}:
            parsed_time = _parse_slurm_duration_minutes(max_time_raw, minimum=0)
            if parsed_time > 0:
                max_time_minutes = parsed_time

        select_type_params_raw = kv_lower.get("selecttypeparameters", "").strip()
        select_type_parameters = (
            select_type_params_raw
            if select_type_params_raw
            and select_type_params_raw.lower() not in {"(null)", "none", "n/a"}
            else None
        )

        return RawPartitionDefaults(
            partition=name,
            def_cpu_per_gpu=_merge_int("defcpupergpu"),
            def_mem_gb_per_gpu=_merge_mem_gb("defmempergpu"),
            def_mem_gb_per_cpu=_merge_mem_gb("defmempercpu"),
            max_cpus_per_node=_pos_int(kv_lower.get("maxcpuspernode", "")),
            max_time_minutes=max_time_minutes,
            select_type_parameters=select_type_parameters,
        )

    def get_node_partition_defaults(
        self, node_id: str
    ) -> Dict[str, RawPartitionDefaults]:
        """Query and cache ``scontrol show partition -o`` for a node with single-flight locking."""
        node_cfg = self._require_node(node_id)
        node_lock = self._get_partition_lock(node_id)
        with node_lock:
            now = self._clock()
            fresh = self._get_fresh_cached_partition_map(node_id, now)
            if fresh is not None:
                return {k: v.model_copy(deep=True) for k, v in fresh.items()}

            neg_at = self._partition_negative_cache.get(node_id)
            if neg_at is not None:
                neg_age = (now - neg_at).total_seconds()
                if 0.0 <= neg_age < self._partition_negative_cache_ttl_seconds:
                    return {}

            parsed_map: Optional[Dict[str, RawPartitionDefaults]] = None
            try:
                rc, stdout, _ = self._dispatch_command(
                    node_cfg,
                    agent_path="/slurm/scontrol-partitions",
                    agent_payload={},
                    local_argv=[
                        self._bin_cmd(node_cfg, "scontrol"),
                        "show",
                        "partition",
                        "-o",
                    ],
                )
                if rc == 0 and stdout.strip():
                    candidate: Dict[str, RawPartitionDefaults] = {}
                    for line in stdout.splitlines():
                        line = line.strip()
                        if not line or "PartitionName=" not in line:
                            continue
                        parsed = self._parse_partition_line(line)
                        if parsed is not None:
                            candidate[parsed.partition] = parsed
                    if candidate:
                        parsed_map = candidate
            except AdapterError:
                parsed_map = None

            done_at = self._clock()
            if parsed_map is None:
                self._partition_cache.pop(node_id, None)
                if self._partition_negative_cache_ttl_seconds > 0.0:
                    self._partition_negative_cache[node_id] = done_at
                return {}

            self._partition_negative_cache.pop(node_id, None)
            self._partition_cache[node_id] = (done_at, parsed_map)
            return {k: v.model_copy(deep=True) for k, v in parsed_map.items()}

    def get_partition_defaults(
        self, node_id: str, partition: str
    ) -> Optional[RawPartitionDefaults]:
        """Query and cache ``scontrol show partition -o`` defaults per node with bounded TTL."""
        part_map = self.get_node_partition_defaults(node_id)
        found = part_map.get(partition)
        return found.model_copy(deep=True) if found is not None else None

    def _require_node(self, node_id: str) -> NodeConfig:
        node_cfg = self._config.get_node(node_id)
        if node_cfg is None:
            raise NodeUnreachableError(f"Unknown Slurm node: {node_id}")
        return node_cfg

    def _bin_cmd(self, node_cfg: NodeConfig, cmd: str) -> str:
        if node_cfg.slurm_bin_dir:
            return f"{node_cfg.slurm_bin_dir.rstrip('/')}/{cmd}"
        return cmd

    def _agent_headers(self, node_cfg: NodeConfig) -> Dict[str, str]:
        headers: Dict[str, str] = {"Accept": "application/json"}
        if node_cfg.agent_token_env:
            token = os.environ.get(node_cfg.agent_token_env, "").strip()
            if not token:
                raise AdapterError(
                    f"Agent token env var '{node_cfg.agent_token_env}' is empty for {node_cfg.node_id}"
                )
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def ops_call(self, node_id: str, action: str, payload: dict) -> dict:
        node = self._require_node(node_id)
        if not node.agent_url or action not in {"inspect", "preview", "apply", "receipt"}:
            raise ValueError("Authenticated node agent required")
        return self._post_agent(node, "/ops/" + action, payload)

    def _post_agent(
        self, node_cfg: NodeConfig, path: str, payload: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        assert node_cfg.agent_url is not None
        url = f"{node_cfg.agent_url.rstrip('/')}{path}"
        try:
            resp = self._client.post(
                url,
                json=payload or {},
                headers=self._agent_headers(node_cfg),
            )
        except httpx.RequestError as exc:
            raise NodeUnreachableError(
                f"Slurm node agent unreachable for {node_cfg.node_id}: {exc}"
            ) from exc

        if resp.status_code >= 500:
            raise NodeUnreachableError(
                f"Slurm node agent error on {node_cfg.node_id} (HTTP {resp.status_code})"
            )
        if resp.status_code >= 400:
            detail = resp.text
            try:
                body = resp.json()
                if isinstance(body, dict) and body.get("detail"):
                    detail = str(body["detail"])
            except ValueError:
                pass
            raise AdapterError(f"Slurm node agent rejected request: {detail}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise AdapterError(f"Invalid JSON from node agent on {node_cfg.node_id}: {exc}") from exc
        if not isinstance(data, dict):
            raise AdapterError(f"Unexpected payload from node agent on {node_cfg.node_id}")
        return data

    def _run_local(
        self, node_cfg: NodeConfig, argv: Sequence[str]
    ) -> subprocess.CompletedProcess[str]:
        try:
            return self._local_runner(node_cfg.node_id, argv)
        except subprocess.TimeoutExpired as exc:
            raise NodeUnreachableError(
                f"Slurm command timed out on {node_cfg.node_id}: {argv[0]}"
            ) from exc
        except OSError as exc:
            raise NodeUnreachableError(
                f"Failed executing Slurm command on {node_cfg.node_id}: {exc}"
            ) from exc

    def _dispatch_command(
        self,
        node_cfg: NodeConfig,
        *,
        agent_path: str,
        agent_payload: Optional[Dict[str, Any]],
        local_argv: Sequence[str],
    ) -> tuple[int, str, str]:
        if node_cfg.agent_url:
            data = self._post_agent(node_cfg, agent_path, agent_payload)
            return (
                int(data.get("returncode", 0)),
                str(data.get("stdout", "")),
                str(data.get("stderr", "")),
            )
        proc = self._run_local(node_cfg, local_argv)
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""

    def _slurm_node_name(self, node_id: str) -> str:
        return self._discovered_slurm_nodes.get(node_id, node_id)

    # ------------------------------------------------------------------
    # SlurmAdapter read queries
    # ------------------------------------------------------------------

    def get_node(self, node_id: str) -> RawSlurmNode:
        node_cfg = self._require_node(node_id)
        rc, stdout, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/sinfo",
            agent_payload={},
            local_argv=[
                self._bin_cmd(node_cfg, "sinfo"),
                "-h",
                "-N",
                "-o",
                "%N|%T|%C|%m|%G|%E",
            ],
        )
        if rc != 0:
            raise AdapterError(
                f"sinfo failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
            )

        lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
        if not lines:
            raise NodeUnreachableError(f"sinfo returned no nodes for {node_id}")

        parsed_rows = [ln.split("|") for ln in lines]
        unique_rows: List[List[str]] = []
        seen_names: set[str] = set()
        for row in parsed_rows:
            name = row[0].strip() if row else ""
            if name and name in seen_names:
                continue
            if name:
                seen_names.add(name)
            unique_rows.append(row)

        matched_row: Optional[List[str]] = None
        for row in unique_rows:
            if row and row[0].strip() == node_id:
                matched_row = row
                break
        if matched_row is None and len(unique_rows) == 1:
            matched_row = unique_rows[0]
        if matched_row is None:
            raise NodeUnreachableError(f"Node {node_id} not reported by sinfo")

        if len(matched_row) < 5:
            raise AdapterError(f"Malformed sinfo output on {node_id}: {matched_row!r}")

        slurm_name = matched_row[0].strip() or node_id
        self._discovered_slurm_nodes[node_id] = slurm_name
        slurm_state = matched_row[1].strip().lower() or "unknown"

        cpu_parts = [p.strip() for p in matched_row[2].strip().split("/")]
        sinfo_cpus_alloc_parsed: Optional[int] = (
            int(cpu_parts[0])
            if len(cpu_parts) >= 1 and cpu_parts[0].isdigit()
            else None
        )
        cpus_allocated = (
            sinfo_cpus_alloc_parsed if sinfo_cpus_alloc_parsed is not None else 0
        )
        cpus_total = (
            int(cpu_parts[3])
            if len(cpu_parts) >= 4 and cpu_parts[3].isdigit()
            else node_cfg.allocatable_cpus
        )

        mem_raw = matched_row[3].strip()
        if mem_raw.isdigit():
            mem_total_gb = round(int(mem_raw) / 1024.0, 2)
        else:
            mem_total_gb = _parse_slurm_mem_gb(mem_raw) or float(node_cfg.allocatable_mem_gb)

        gpus_total = _extract_gpu_count_from_gres(matched_row[4])
        reason = _clean_nullable(matched_row[5]) if len(matched_row) > 5 else None

        gpus_allocated = 0
        mem_allocated_gb = 0.0
        allocation_data_known = False
        allocation_conflict = sinfo_cpus_alloc_parsed is None
        os_reserved_cpus: Optional[int] = None
        os_reserved_cpu_cores: List[int] = []
        os_reserved_mem_gb: Optional[float] = None
        try:
            rc_nd, stdout_nd, _ = self._dispatch_command(
                node_cfg,
                agent_path="/slurm/scontrol-nodes",
                agent_payload={},
                local_argv=[self._bin_cmd(node_cfg, "scontrol"), "show", "node", "-o"],
            )
            if rc_nd == 0 and stdout_nd.strip():
                node_rows: List[Dict[str, str]] = []
                for nd_line in stdout_nd.splitlines():
                    nd_line = nd_line.strip()
                    if not nd_line or "NodeName=" not in nd_line:
                        continue
                    node_rows.append(_parse_key_value_line(nd_line))

                expected_aliases = _node_identity_aliases(
                    slurm_name
                ) | _node_identity_aliases(node_id)
                matched_nd_kv: Optional[Dict[str, str]] = None
                for row_kv in node_rows:
                    row_name = row_kv.get("NodeName", "").strip()
                    if _node_identity_aliases(row_name) & expected_aliases:
                        matched_nd_kv = row_kv
                        break

                if matched_nd_kv is not None:
                    nd_kv_lower = {k.lower(): v for k, v in matched_nd_kv.items()}
                    spec_list = nd_kv_lower.get("cpuspeclist", "").strip()
                    if spec_list and spec_list.upper() != "N/A":
                        os_reserved_cpu_cores = _parse_cpu_id_spec(spec_list)
                    core_spec_raw = nd_kv_lower.get("corespeccount", "").strip()
                    threads_raw = nd_kv_lower.get("threadspercore", "1").strip()
                    threads_per_core = int(threads_raw) if threads_raw.isdigit() else 1
                    if os_reserved_cpu_cores:
                        os_reserved_cpus = len(os_reserved_cpu_cores)
                    elif core_spec_raw.isdigit():
                        os_reserved_cpus = int(core_spec_raw) * max(1, threads_per_core)
                    mem_spec_raw = nd_kv_lower.get("memspeclimit", "").strip()
                    if mem_spec_raw.isdigit():
                        os_reserved_mem_gb = round(int(mem_spec_raw) / 1024.0, 2)
                    (
                        allocation_data_known,
                        gpus_allocated,
                        mem_allocated_gb,
                        node_alloc_conflict,
                    ) = _parse_node_alloc_tres(
                        nd_kv_lower, sinfo_cpus_allocated=sinfo_cpus_alloc_parsed
                    )
                    if node_alloc_conflict:
                        allocation_conflict = True
        except AdapterError:
            pass

        return RawSlurmNode(
            node_id=node_id,
            slurm_node=slurm_name,
            slurm_state=slurm_state,
            reason=reason,
            cpus_total=cpus_total,
            cpus_allocated=cpus_allocated,
            mem_total_gb=mem_total_gb,
            mem_allocated_gb=mem_allocated_gb,
            gpus_total=gpus_total,
            gpus_allocated=gpus_allocated,
            allocation_data_known=allocation_data_known,
            allocation_conflict=allocation_conflict,
            os_reserved_cpus=os_reserved_cpus,
            os_reserved_cpu_cores=os_reserved_cpu_cores,
            os_reserved_mem_gb=os_reserved_mem_gb,
        )

    def list_jobs(self, node_id: str) -> List[RawSlurmJob]:
        node_cfg = self._require_node(node_id)
        rc_sq, stdout_sq, stderr_sq = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/squeue",
            agent_payload={},
            local_argv=[
                self._bin_cmd(node_cfg, "squeue"),
                "-h",
                "-o",
                "%i|%u|%P|%q|%T|%r|%C|%m|%l|%M|%V|%S|%y|%Q|%v|%b|%k",
            ],
        )
        if rc_sq != 0:
            raise AdapterError(
                f"squeue failed on {node_id}: {stderr_sq.strip() or f'exit {rc_sq}'}"
            )

        jobs_by_id: Dict[str, RawSlurmJob] = {}
        for line in stdout_sq.splitlines():
            line = line.strip()
            if not line:
                continue
            job = self._parse_squeue_line(
                node_id, line, cpu_partition=node_cfg.cpu_partition
            )
            if job is not None:
                jobs_by_id[job.job_id] = job

        rc_sc, stdout_sc, _ = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/scontrol-jobs",
            agent_payload={"job_id": None},
            local_argv=[self._bin_cmd(node_cfg, "scontrol"), "show", "job", "-d", "-o"],
        )
        cgroup_lookup_id_by_key: Dict[str, str] = {}
        seen_scontrol_keys: Set[Tuple[str, Optional[str]]] = set()
        if rc_sc == 0 and stdout_sc.strip():
            for line in stdout_sc.splitlines():
                line = line.strip()
                if not line or "JobId=" not in line:
                    continue
                kv = _parse_key_value_line(line)
                raw_underlying_id = kv.get("JobId", "").strip()
                array_display_id = _extract_scontrol_array_display_id(kv)
                parsed = self._parse_scontrol_job_line_with_presence(
                    node_id, line, cpu_partition=node_cfg.cpu_partition
                )
                if parsed is None:
                    continue
                sc_job, sc_present = parsed

                # Deduplicate scontrol entries by (underlying JobId, array display ID)
                # so array tasks (e.g. 44_1/44_2/44_3 with underlying 44/45/46) merge
                # cleanly into their squeue entries instead of double-counting.
                dedup_sig = (raw_underlying_id or sc_job.job_id, array_display_id)
                if dedup_sig in seen_scontrol_keys:
                    continue
                seen_scontrol_keys.add(dedup_sig)

                matched_key: Optional[str] = None
                if array_display_id and array_display_id in jobs_by_id:
                    matched_key = array_display_id
                elif array_display_id:
                    # Handle squeue range with throttle suffix like '44_[2-3%2]' vs scontrol '44_[2-3]'
                    array_job_id = _clean_nullable(kv.get("ArrayJobId"))
                    array_task_id = _clean_nullable(kv.get("ArrayTaskId"))
                    if array_job_id and array_task_id:
                        alt_plain = f"{array_job_id}_{array_task_id}"
                        prefix_bracket = f"{array_job_id}_[{array_task_id}%"
                        if alt_plain in jobs_by_id:
                            matched_key = alt_plain
                        else:
                            for candidate_key in jobs_by_id:
                                if candidate_key.startswith(prefix_bracket):
                                    matched_key = candidate_key
                                    break
                if matched_key is None and raw_underlying_id in jobs_by_id:
                    matched_key = raw_underlying_id
                if matched_key is None and sc_job.job_id in jobs_by_id:
                    matched_key = sc_job.job_id

                if matched_key is not None:
                    jobs_by_id[matched_key] = self._merge_squeue_and_scontrol(
                        jobs_by_id[matched_key], sc_job, sc_present=sc_present
                    )
                    if raw_underlying_id:
                        cgroup_lookup_id_by_key[matched_key] = raw_underlying_id
                else:
                    norm = normalize_slurm_state(sc_job.raw_state)
                    if norm not in _TERMINAL_STATES:
                        jobs_by_id[sc_job.job_id] = sc_job
                        if raw_underlying_id:
                            cgroup_lookup_id_by_key[sc_job.job_id] = raw_underlying_id

        # Best-effort read-only per-job cgroup metrics (live RAM, memory.max, swap) for running jobs
        running_keys = [
            jid
            for jid, j in jobs_by_id.items()
            if normalize_slurm_state(j.raw_state) in _ALLOCATED_STATES
        ]
        if running_keys:
            lookup_ids: List[str] = []
            keys_by_lookup_id: Dict[str, List[str]] = {}
            for key in running_keys:
                lookup_id = cgroup_lookup_id_by_key.get(key, key)
                if lookup_id not in keys_by_lookup_id:
                    lookup_ids.append(lookup_id)
                    keys_by_lookup_id[lookup_id] = []
                keys_by_lookup_id[lookup_id].append(key)
            metrics_by_jid = self._fetch_running_job_cgroup_metrics(node_cfg, lookup_ids)
            for lookup_id, metrics in metrics_by_jid.items():
                updates: Dict[str, Any] = {}
                if metrics.get("mem_observed_used_gb") is not None:
                    updates["mem_observed_used_gb"] = metrics["mem_observed_used_gb"]
                if metrics.get("mem_limit_gb") is not None:
                    updates["mem_limit_gb"] = metrics["mem_limit_gb"]
                if metrics.get("mem_swap_used_gb") is not None:
                    updates["mem_swap_used_gb"] = metrics["mem_swap_used_gb"]
                if not updates:
                    continue
                for key in keys_by_lookup_id.get(lookup_id, ()):
                    if key in jobs_by_id:
                        jobs_by_id[key] = jobs_by_id[key].model_copy(update=updates)

        return list(jobs_by_id.values())

    def _fetch_running_job_cgroup_metrics(
        self, node_cfg: NodeConfig, job_ids: List[str]
    ) -> Dict[str, Dict[str, Optional[float]]]:
        """Best-effort read-only per-job cgroup memory/limit/swap fetch; never fails job listing."""
        if not job_ids:
            return {}
        if node_cfg.agent_url:
            try:
                url = node_cfg.agent_url.rstrip("/") + "/slurm/job-memory"
                resp = self._client.post(
                    url,
                    json={"job_ids": job_ids[:512]},
                    headers=self._agent_headers(node_cfg),
                    timeout=min(5.0, self._timeout),
                )
                if resp.status_code == 200:
                    data = resp.json()
                    obs_map = data.get("mem_gb_by_job_id")
                    lim_map = data.get("mem_limit_gb_by_job_id")
                    swap_map = data.get("mem_swap_used_gb_by_job_id")
                    obs_dict = obs_map if isinstance(obs_map, dict) else {}
                    lim_dict = lim_map if isinstance(lim_map, dict) else {}
                    swap_dict = swap_map if isinstance(swap_map, dict) else {}
                    all_keys = set(obs_dict) | set(lim_dict) | set(swap_dict)
                    return {
                        str(k): {
                            "mem_observed_used_gb": (
                                float(obs_dict[k]) if obs_dict.get(k) is not None else None
                            ),
                            "mem_limit_gb": (
                                float(lim_dict[k]) if lim_dict.get(k) is not None else None
                            ),
                            "mem_swap_used_gb": (
                                float(swap_dict[k]) if swap_dict.get(k) is not None else None
                            ),
                        }
                        for k in all_keys
                    }
            except Exception:
                return {}
            return {}
        if self._is_custom_runner:
            # A custom runner (e.g., SSH or test double) does not necessarily execute on
            # the helper host; never read the helper host's local /sys/fs/cgroup for it.
            return {}
        try:
            from labrack.node_agent import collect_job_cgroup_metrics

            return collect_job_cgroup_metrics(job_ids)
        except Exception:
            return {}

    def _fetch_running_job_memory_gb(
        self, node_cfg: NodeConfig, job_ids: List[str]
    ) -> Dict[str, Optional[float]]:
        """Backwards-compatible wrapper returning observed cgroup memory (GB) per job."""
        return {
            jid: vals.get("mem_observed_used_gb")
            for jid, vals in self._fetch_running_job_cgroup_metrics(
                node_cfg, job_ids
            ).items()
        }

    def _get_job_with_presence(
        self, node_id: str, job_id: str
    ) -> Optional[Tuple[RawSlurmJob, Set[str]]]:
        node_cfg = self._require_node(node_id)
        try:
            cleaned_id = validate_job_id(job_id)
        except ValueError:
            return None

        rc, stdout, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/scontrol-jobs",
            agent_payload={"job_id": cleaned_id},
            local_argv=[
                self._bin_cmd(node_cfg, "scontrol"),
                "show",
                "job",
                "-d",
                "-o",
                cleaned_id,
            ],
        )
        if rc != 0:
            lowered = (stderr + "\n" + stdout).lower()
            if "invalid job id" in lowered or "not found" in lowered:
                return None
            raise AdapterError(
                f"scontrol show job failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
            )

        for line in stdout.splitlines():
            line = line.strip()
            if "JobId=" not in line:
                continue
            kv = _parse_key_value_line(line)
            raw_underlying_id = kv.get("JobId", "").strip()
            raw_node_list = _clean_nullable(kv.get("NodeList"))
            if raw_node_list is not None and self._node_list_belongs_to_other_node(
                node_cfg, raw_node_list
            ):
                continue
            parsed = self._parse_scontrol_job_line_with_presence(
                node_id, line, cpu_partition=node_cfg.cpu_partition
            )
            if parsed is None:
                continue
            job, present = parsed
            if raw_underlying_id != cleaned_id and job.job_id != cleaned_id:
                continue
            return job, present
        return None

    def _node_list_belongs_to_other_node(
        self, node_cfg: NodeConfig, raw_node_list: str
    ) -> bool:
        expected = (
            _node_identity_aliases(node_cfg.node_id)
            | _node_identity_aliases(node_cfg.hostname or "")
            | _node_identity_aliases(self._discovered_slurm_nodes.get(node_cfg.node_id, ""))
        )
        row_aliases = _node_identity_aliases(raw_node_list)
        if row_aliases & expected:
            return False
        for other in self._config.nodes:
            if other.node_id == node_cfg.node_id:
                continue
            other_aliases = (
                _node_identity_aliases(other.node_id)
                | _node_identity_aliases(other.hostname or "")
                | _node_identity_aliases(self._discovered_slurm_nodes.get(other.node_id, ""))
            )
            if row_aliases & other_aliases:
                return True
        return False

    def get_job(self, node_id: str, job_id: str) -> Optional[RawSlurmJob]:
        parsed = self._get_job_with_presence(node_id, job_id)
        return parsed[0] if parsed is not None else None

    def list_completed_jobs(
        self,
        node_id: str,
        *,
        local_username: Optional[str] = None,
        limit: int = 50,
    ) -> List[RawSlurmJob]:
        node_cfg = self._require_node(node_id)
        argv = [
            self._bin_cmd(node_cfg, "sacct"),
            "-P",
            "-n",
            "-X",
            "-o",
            "JobID,User,Partition,QOS,State,AllocTRES,ReqMem,Timelimit,Elapsed,Submit,Start,WorkDir",
        ]
        cleaned_user: Optional[str] = None
        if local_username is not None:
            try:
                cleaned_user = validate_username(local_username)
            except ValueError as exc:
                raise AdapterError(str(exc)) from exc
            argv.extend(["-u", cleaned_user])

        rc, stdout, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/sacct",
            agent_payload={"local_username": cleaned_user, "limit": limit},
            local_argv=argv,
        )
        if rc != 0:
            raise AdapterError(
                f"sacct failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
            )

        jobs: List[RawSlurmJob] = []
        seen_ids: Set[str] = set()
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split("|")
            if len(parts) < 11:
                continue
            job_id = parts[0].strip()
            if not job_id or "." in job_id or job_id in seen_ids:
                continue
            user = parts[1].strip() or cleaned_user or "unknown"
            if cleaned_user and user != cleaned_user:
                continue

            partition = parts[2].strip() or node_cfg.partition
            qos = _normalize_qos(parts[3])
            raw_state = parts[4].strip().split()[0].rstrip("+") or "COMPLETED"
            alloc_tres = parts[5].strip()
            req_mem = parts[6].strip()
            timelimit = parts[7].strip()
            elapsed = parts[8].strip()
            submit_raw = parts[9].strip()
            start_raw = parts[10].strip()
            work_dir = _clean_nullable(parts[11]) if len(parts) > 11 else None

            tres_map = _parse_tres_dict(alloc_tres)
            gpu_count = _extract_gpu_count_from_tres(alloc_tres)
            if gpu_count is None:
                gpu_count = 0
            cpus = int(tres_map["cpu"]) if tres_map.get("cpu", "").isdigit() else 1
            mem_gb = _parse_slurm_mem_gb(tres_map.get("mem", ""))
            if mem_gb <= 0.0:
                mem_gb = _parse_slurm_mem_gb(req_mem) or 1.0

            submitted_at = _parse_slurm_datetime(submit_raw) or self._clock()
            started_at = _parse_slurm_datetime(start_raw)

            seen_ids.add(job_id)
            jobs.append(
                RawSlurmJob(
                    job_id=job_id,
                    node_id=node_id,
                    local_username=user,
                    partition=partition,
                    qos=qos,
                    raw_state=raw_state,
                    raw_reason="None",
                    gpu_count=gpu_count,
                    allocated_gpu_indices=[],
                    cpus=max(1, cpus),
                    mem_gb=max(0.1, mem_gb),
                    walltime_limit_minutes=_parse_slurm_duration_minutes(
                        timelimit, minimum=1
                    ),
                    walltime_limit_is_finite=_has_finite_limit(timelimit),
                    elapsed_minutes=_parse_slurm_duration_minutes(elapsed, minimum=0),
                    submitted_at=submitted_at,
                    started_at=started_at,
                    work_dir=work_dir,
                )
            )

        jobs.sort(key=lambda j: j.submitted_at, reverse=True)
        return jobs[:limit]

    def list_accounting_jobs(
        self,
        node_id: str,
        *,
        since: datetime,
        local_username: Optional[str] = None,
    ) -> List[RawAccountingJob]:
        node_cfg = self._require_node(node_id)
        since_utc = since if since.tzinfo is not None else since.replace(tzinfo=timezone.utc)
        start_time = validate_sacct_start_time(
            since_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        )
        cleaned_user: Optional[str] = None
        if local_username is not None:
            try:
                cleaned_user = validate_username(local_username)
            except ValueError as exc:
                raise AdapterError(str(exc)) from exc
        argv = build_sacct_usage_argv(
            self._bin_cmd(node_cfg, "sacct"),
            start_time=start_time,
            local_username=cleaned_user,
        )

        rc, stdout, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/sacct-usage",
            agent_payload={"start_time": start_time, "local_username": cleaned_user},
            local_argv=argv,
        )
        if rc != 0:
            raise AdapterError(
                f"sacct usage query failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
            )
        return parse_sacct_usage_output(
            node_id,
            stdout,
            default_partition=node_cfg.partition,
            local_username_filter=cleaned_user,
        )

    # ------------------------------------------------------------------
    # SlurmAdapter write mutations
    # ------------------------------------------------------------------

    def submit_job(self, submission: RawJobSubmission) -> RawSlurmJob:
        node_cfg = self._require_node(submission.node_id)
        try:
            user = validate_username(submission.local_username)
            partition = validate_partition(submission.partition)
            qos = validate_qos(submission.qos)
            cleaned_dep = (
                validate_dependency(submission.dependency)
                if submission.dependency is not None
                else None
            )
            normal_max = self._config.policy.normal_qos_max_walltime_minutes
            needs_operator_promotion = (
                qos in {"long", "priority"}
                or submission.walltime_limit_minutes > normal_max
            )
            sbatch_qos = "normal" if needs_operator_promotion else qos
            sbatch_walltime = (
                min(submission.walltime_limit_minutes, normal_max)
                if needs_operator_promotion
                else submission.walltime_limit_minutes
            )
            sbatch_hold = bool(submission.hold or needs_operator_promotion)
            sbatch_time_str = format_slurm_minutes(sbatch_walltime)
            format_slurm_minutes(submission.walltime_limit_minutes)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc

        if not is_absolute_path(submission.work_dir):
            raise AdapterError(f"work_dir must be absolute: {submission.work_dir!r}")
        if submission.script_path is not None and not is_absolute_path(
            submission.script_path
        ):
            raise AdapterError(
                f"script_path must be absolute: {submission.script_path!r}"
            )
        if submission.command is not None and "\x00" in submission.command:
            raise AdapterError("command must not contain null bytes")
        cleaned_command: Optional[str] = None
        if not submission.script_path:
            try:
                cleaned_command = validate_command(submission.command or "")
            except ValueError as exc:
                raise AdapterError(
                    "Either script_path or command is required for sbatch"
                    if not (submission.command and submission.command.strip())
                    else str(exc)
                ) from exc

        argv: List[str] = [
            self._bin_cmd(node_cfg, "sbatch"),
            "--parsable",
            f"--partition={partition}",
            f"--qos={sbatch_qos}",
        ]
        if submission.gpu_count > 0:
            argv.append(f"--gpus={submission.gpu_count}")
        if submission.cpus is not None:
            argv.append(f"--cpus-per-task={submission.cpus}")
        if submission.mem_gb is not None:
            mem_mb = max(1, int(round(submission.mem_gb * 1024)))
            argv.append(f"--mem={mem_mb}M")
        argv.extend(
            [
                f"--time={sbatch_time_str}",
                f"--chdir={submission.work_dir}",
            ]
        )
        if cleaned_dep:
            argv.append(f"--dependency={cleaned_dep}")
        if sbatch_hold:
            argv.append("--hold")
        if submission.script_path:
            argv.append(submission.script_path)
        else:
            assert cleaned_command is not None
            argv.append(f"--wrap={cleaned_command}")

        agent_payload = submission.model_copy(
            update={
                "qos": sbatch_qos,
                "walltime_limit_minutes": sbatch_walltime,
                "dependency": cleaned_dep,
                "hold": sbatch_hold,
            }
        ).model_dump(mode="json")

        rc, stdout, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/sbatch",
            agent_payload=agent_payload,
            local_argv=argv,
        )
        if rc != 0:
            err_text = stderr.strip()
            if err_text and _is_sudo_privilege_error(err_text):
                logger.error(
                    "sbatch privilege error on %s for user %s (exit %s)",
                    submission.node_id,
                    user,
                    rc,
                )
                raise NodePrivilegeError(NODE_AGENT_PRIVILEGE_ERROR_MSG)
            raise SlurmSubmitError(rc, stderr)

        stdout_lines = [ln.strip() for ln in stdout.strip().splitlines() if ln.strip()]
        if not stdout_lines:
            raise AdapterError(
                f"sbatch returned empty output on {submission.node_id}"
            )
        raw_job_id = stdout_lines[-1].split(";")[0].strip()
        try:
            job_id = validate_job_id(raw_job_id)
        except ValueError as exc:
            raise AdapterError(
                f"Unexpected sbatch --parsable output on {submission.node_id}: {stdout!r}"
            ) from exc

        if needs_operator_promotion:
            try:
                if qos != "normal":
                    self.update_job_qos(submission.node_id, job_id, qos)
                if submission.walltime_limit_minutes > normal_max:
                    self.update_job_walltime(
                        submission.node_id, job_id, submission.walltime_limit_minutes
                    )
                if not submission.hold:
                    self.release_job(submission.node_id, job_id)
            except Exception:
                try:
                    self.cancel_job(submission.node_id, job_id)
                except AdapterError:
                    pass
                raise

        fallback_cpus, fallback_mem_gb = self._estimate_submission_fallback_resources(
            node_cfg, submission, partition
        )
        default_pending_reason = (
            "JobHeldUser"
            if submission.hold
            else ("Dependency" if cleaned_dep else "Resources")
        )

        # Explicit "Slurm accepted job" boundary: once sbatch returns a valid job_id,
        # readback/parse hiccups must never raise or trigger duplicate submission.
        try:
            parsed = self._get_job_with_presence(submission.node_id, job_id)
            if parsed is not None:
                fetched, present = parsed
                if fetched.node_id == submission.node_id and fetched.job_id == job_id:
                    updates: Dict[str, Any] = {}
                    if "local_username" not in present:
                        updates["local_username"] = user
                    if "partition" not in present:
                        updates["partition"] = partition
                    if "qos" not in present:
                        updates["qos"] = qos
                    if "raw_state" not in present:
                        updates["raw_state"] = "PENDING"
                    merged_state = updates.get("raw_state", fetched.raw_state)
                    if "raw_reason" not in present and merged_state == "PENDING":
                        updates["raw_reason"] = default_pending_reason
                    if "gpu_count" not in present:
                        updates["gpu_count"] = submission.gpu_count
                    if "cpus" not in present:
                        updates["cpus"] = fallback_cpus
                    if "mem_gb" not in present:
                        updates["mem_gb"] = fallback_mem_gb
                    if "walltime_limit_minutes" not in present:
                        updates["walltime_limit_minutes"] = (
                            submission.walltime_limit_minutes
                        )
                    if fetched.work_dir is None and submission.work_dir:
                        updates["work_dir"] = submission.work_dir
                    if fetched.command is None and submission.command:
                        updates["command"] = submission.command
                    if fetched.script_path is None and submission.script_path:
                        updates["script_path"] = submission.script_path
                    if fetched.dependency is None and cleaned_dep:
                        updates["dependency"] = cleaned_dep
                    return fetched.model_copy(update=updates) if updates else fetched
        except Exception as exc:
            logger.warning(
                "Slurm readback after sbatch failed for job %s on %s (%s); "
                "retaining job_id and using validated resource estimates.",
                job_id,
                submission.node_id,
                exc,
            )
        else:
            logger.info(
                "Slurm readback after sbatch returned no matching row for job %s on %s; "
                "retaining job_id and using validated resource estimates.",
                job_id,
                submission.node_id,
            )

        return RawSlurmJob(
            job_id=job_id,
            node_id=submission.node_id,
            local_username=user,
            partition=partition,
            qos=qos,  # type: ignore[arg-type]
            raw_state="PENDING",
            raw_reason=default_pending_reason,
            gpu_count=submission.gpu_count,
            allocated_gpu_indices=[],
            cpus=fallback_cpus,
            mem_gb=fallback_mem_gb,
            walltime_limit_minutes=submission.walltime_limit_minutes,
            elapsed_minutes=0,
            submitted_at=self._clock(),
            dependency=cleaned_dep,
            command=submission.command,
            script_path=submission.script_path,
            work_dir=submission.work_dir,
        )

    def _estimate_submission_fallback_resources(
        self,
        node_cfg: NodeConfig,
        submission: RawJobSubmission,
        partition: str,
    ) -> Tuple[int, float]:
        """Estimate (cpus, mem_gb) from validated submission and fresh-TTL cache only."""
        cached_part = self._get_fresh_cached_partition_default(
            submission.node_id, partition, self._clock()
        )
        return node_cfg.estimate_job_resources(
            gpu_count=submission.gpu_count,
            cpus=submission.cpus,
            mem_gb=submission.mem_gb,
            def_cpus_per_gpu=cached_part.def_cpu_per_gpu if cached_part else None,
            def_mem_gb_per_gpu=cached_part.def_mem_gb_per_gpu if cached_part else None,
            def_mem_gb_per_cpu=cached_part.def_mem_gb_per_cpu if cached_part else None,
        )

    def update_job_nice(self, node_id: str, job_id: str, nice: int) -> None:
        node_cfg = self._require_node(node_id)
        try:
            cleaned_id = validate_job_id(job_id)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        clamped = max(-10000, min(10000, int(nice)))
        rc, _, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/scontrol-update",
            agent_payload={"job_id": cleaned_id, "nice": clamped},
            local_argv=[
                self._bin_cmd(node_cfg, "scontrol"),
                "update",
                f"JobId={cleaned_id}",
                f"Nice={clamped}",
            ],
        )
        if rc != 0:
            raise AdapterError(
                f"scontrol update Nice failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
            )

    def update_job_qos(self, node_id: str, job_id: str, qos: str) -> None:
        node_cfg = self._require_node(node_id)
        try:
            cleaned_id = validate_job_id(job_id)
            cleaned_qos = validate_qos(qos)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        rc, _, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/scontrol-update",
            agent_payload={"job_id": cleaned_id, "qos": cleaned_qos},
            local_argv=[
                self._bin_cmd(node_cfg, "scontrol"),
                "update",
                f"JobId={cleaned_id}",
                f"QOS={cleaned_qos}",
            ],
        )
        if rc != 0:
            raise AdapterError(
                f"scontrol update QOS failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
            )

    def update_job_walltime(
        self, node_id: str, job_id: str, walltime_minutes: int
    ) -> None:
        node_cfg = self._require_node(node_id)
        try:
            cleaned_id = validate_job_id(job_id)
            time_str = format_slurm_minutes(walltime_minutes)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        rc, _, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/scontrol-update",
            agent_payload={
                "job_id": cleaned_id,
                "walltime_minutes": int(walltime_minutes),
            },
            local_argv=[
                self._bin_cmd(node_cfg, "scontrol"),
                "update",
                f"JobId={cleaned_id}",
                f"TimeLimit={time_str}",
            ],
        )
        if rc != 0:
            raise AdapterError(
                f"scontrol update TimeLimit failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
            )

    def clear_job_dependency(self, node_id: str, job_id: str) -> None:
        node_cfg = self._require_node(node_id)
        try:
            cleaned_id = validate_job_id(job_id)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        rc, _, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/scontrol-update",
            agent_payload={"job_id": cleaned_id, "dependency": ""},
            local_argv=[
                self._bin_cmd(node_cfg, "scontrol"),
                "update",
                f"JobId={cleaned_id}",
                "Dependency=",
            ],
        )
        if rc != 0:
            raise AdapterError(
                f"scontrol update Dependency= failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
            )

    def release_job(self, node_id: str, job_id: str) -> None:
        node_cfg = self._require_node(node_id)
        try:
            cleaned_id = validate_job_id(job_id)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        rc, _, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/scontrol-release",
            agent_payload={"job_id": cleaned_id},
            local_argv=[
                self._bin_cmd(node_cfg, "scontrol"),
                "release",
                cleaned_id,
            ],
        )
        if rc != 0:
            raise AdapterError(
                f"scontrol release failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
            )

    def cancel_job(self, node_id: str, job_id: str) -> None:
        node_cfg = self._require_node(node_id)
        try:
            cleaned_id = validate_job_id(job_id)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        rc, _, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/scancel",
            agent_payload={"job_id": cleaned_id},
            local_argv=[self._bin_cmd(node_cfg, "scancel"), cleaned_id],
        )
        if rc != 0:
            raise AdapterError(
                f"scancel failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
            )

    def drain_node(self, node_id: str, reason: str) -> None:
        node_cfg = self._require_node(node_id)
        try:
            cleaned_reason = validate_single_line_reason(reason)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        slurm_node = self._slurm_node_name(node_id)
        rc, _, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/node/drain",
            agent_payload={"reason": cleaned_reason, "slurm_node_name": slurm_node},
            local_argv=[
                self._bin_cmd(node_cfg, "scontrol"),
                "update",
                f"NodeName={slurm_node}",
                "State=DRAIN",
                f"Reason={cleaned_reason}",
            ],
        )
        if rc != 0:
            raise AdapterError(
                f"scontrol drain failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
            )

    def resume_node(self, node_id: str) -> None:
        node_cfg = self._require_node(node_id)
        slurm_node = self._slurm_node_name(node_id)
        rc, _, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/node/resume",
            agent_payload={"slurm_node_name": slurm_node},
            local_argv=[
                self._bin_cmd(node_cfg, "scontrol"),
                "update",
                f"NodeName={slurm_node}",
                "State=RESUME",
            ],
        )
        if rc != 0:
            raise AdapterError(
                f"scontrol resume failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
            )

    def provision_user(self, node_id: str, local_username: str) -> None:
        node_cfg = self._require_node(node_id)
        try:
            cleaned_user = validate_username(local_username)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc

        if node_cfg.agent_url:
            data = self._post_agent(
                node_cfg,
                "/slurm/provision-user",
                {"local_username": cleaned_user},
            )
            rc = int(data.get("returncode", 0))
            stderr = str(data.get("stderr", ""))
            if rc != 0:
                raise SlurmCommandError(
                    "sacctmgr provision user",
                    rc,
                    stderr,
                    detail=(
                        f"sacctmgr provision user failed on {node_id} (exit {rc}): "
                        f"{stderr.strip() or f'exit {rc}'}"
                    ),
                )
            return

        add_argv, modify_argv = build_sacctmgr_provision_user_argvs(
            self._bin_cmd(node_cfg, "sacctmgr"),
            local_username=cleaned_user,
        )
        for argv in (add_argv, modify_argv):
            proc = self._run_local(node_cfg, argv)
            rc = int(proc.returncode)
            stderr = proc.stderr or ""
            if rc != 0:
                raise SlurmCommandError(
                    "sacctmgr provision user",
                    rc,
                    stderr,
                    detail=(
                        f"sacctmgr provision user failed on {node_id} (exit {rc}): "
                        f"{stderr.strip() or f'exit {rc}'}"
                    ),
                )

    def list_maintenance_windows(self, node_id: str) -> List[RawMaintenanceWindow]:
        node_cfg = self._require_node(node_id)
        local_argv = build_scontrol_list_reservations_argv(
            self._bin_cmd(node_cfg, "scontrol")
        )
        rc, stdout, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/node/maintenance/list",
            agent_payload={},
            local_argv=local_argv,
        )
        combined = f"{stdout}\n{stderr}".lower()
        if "no reservations in the system" in combined:
            return []
        if rc != 0:
            raise SlurmCommandError(
                "scontrol show reservation",
                rc,
                stderr,
                detail=f"scontrol show reservation failed on {node_id} (exit {rc}): {stderr.strip() or f'exit {rc}'}",
            )
        return parse_scontrol_reservations_output(
            node_id,
            stdout,
            belongs_to_other_node=lambda raw_nodes: self._node_list_belongs_to_other_node(
                node_cfg, raw_nodes
            ),
        )

    def create_maintenance_window(
        self,
        node_id: str,
        *,
        reservation_name: str,
        start_time: datetime,
        duration_minutes: int,
        reason: Optional[str] = None,
    ) -> RawMaintenanceWindow:
        node_cfg = self._require_node(node_id)
        start_utc = (
            start_time.astimezone(timezone.utc)
            if start_time.tzinfo is not None
            else start_time.replace(tzinfo=timezone.utc)
        ).replace(microsecond=0)
        start_str = start_utc.strftime("%Y-%m-%dT%H:%M:%S")
        slurm_node = self._slurm_node_name(node_id)
        try:
            cleaned_name = validate_maintenance_reservation_name(reservation_name)
            cleaned_start = validate_maintenance_start_time(start_str)
            cleaned_duration = validate_maintenance_duration_minutes(duration_minutes)
            local_argv = build_scontrol_create_maintenance_argv(
                self._bin_cmd(node_cfg, "scontrol"),
                reservation_name=cleaned_name,
                start_time=cleaned_start,
                duration_minutes=cleaned_duration,
                slurm_node_name=slurm_node,
            )
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc

        rc, _, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/node/maintenance/create",
            agent_payload={
                "reservation_name": cleaned_name,
                "start_time": cleaned_start,
                "duration_minutes": cleaned_duration,
                "slurm_node_name": slurm_node,
            },
            local_argv=local_argv,
        )
        if rc != 0:
            raise SlurmCommandError(
                "scontrol create reservation",
                rc,
                stderr,
                detail=f"scontrol create reservation failed on {node_id} (exit {rc}): {stderr.strip() or f'exit {rc}'}",
            )

        end_utc = start_utc + timedelta(minutes=cleaned_duration)
        now = self._clock()
        state: str = "ACTIVE" if start_utc <= now < end_utc else "INACTIVE"
        return RawMaintenanceWindow(
            reservation_name=cleaned_name,
            node_id=node_id,
            start_time=start_utc,
            end_time=end_utc,
            duration_minutes=cleaned_duration,
            state=state,  # type: ignore[arg-type]
            flags=["MAINT", "IGNORE_JOBS"],
            reason=reason,
            is_labrack_managed=cleaned_name.startswith("labrack_maint_"),
        )

    def delete_maintenance_window(
        self, node_id: str, reservation_name: str
    ) -> None:
        node_cfg = self._require_node(node_id)
        try:
            cleaned_name = validate_maintenance_reservation_name(reservation_name)
            local_argv = build_scontrol_delete_maintenance_argv(
                self._bin_cmd(node_cfg, "scontrol"),
                reservation_name=cleaned_name,
            )
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc

        rc, _, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/node/maintenance/delete",
            agent_payload={"reservation_name": cleaned_name},
            local_argv=local_argv,
        )
        if rc != 0:
            raise SlurmCommandError(
                "scontrol delete reservation",
                rc,
                stderr,
                detail=f"scontrol delete reservation failed on {node_id} (exit {rc}): {stderr.strip() or f'exit {rc}'}",
            )

    def validate_path(self, node_id: str, local_username: str, path: str) -> bool:
        node_cfg = self._require_node(node_id)
        try:
            user = validate_username(local_username)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        if not is_absolute_path(path):
            raise AdapterError(f"Path must be absolute: {path!r}")

        if node_cfg.agent_url:
            data = self._post_agent(
                node_cfg,
                "/slurm/validate-path",
                {"local_username": user, "path": path},
            )
            exists = bool(data.get("exists", False))
            returncode = data.get("returncode")
            stderr = str(data.get("stderr") or "").strip()
            if not exists and returncode not in (None, 0) and stderr:
                logger.error(
                    "validate_path failed on %s for user %s (exit %s): %s",
                    node_id,
                    user,
                    returncode,
                    stderr,
                )
                if _is_sudo_privilege_error(stderr):
                    raise NodePrivilegeError(NODE_AGENT_PRIVILEGE_ERROR_MSG)
                raise AdapterError(
                    f"Path validation failed on {node_id} (exit {returncode}): {stderr}"
                )
            return exists

        proc = self._run_local(node_cfg, ["test", "-e", path])
        stderr_local = proc.stderr.strip()
        if proc.returncode != 0 and stderr_local:
            logger.error(
                "local validate_path failed on %s for user %s (exit %s): %s",
                node_id,
                user,
                proc.returncode,
                stderr_local,
            )
            if _is_sudo_privilege_error(stderr_local):
                raise NodePrivilegeError(NODE_AGENT_PRIVILEGE_ERROR_MSG)
            raise AdapterError(
                f"Path validation failed on {node_id} (exit {proc.returncode}): {stderr_local}"
            )
        return proc.returncode == 0

    # ------------------------------------------------------------------
    # Parsers & deterministic reservation index fallback
    # ------------------------------------------------------------------

    def _parse_squeue_line(
        self, node_id: str, line: str, *, cpu_partition: str = "cpu"
    ) -> Optional[RawSlurmJob]:
        parts = line.split("|")
        if len(parts) < 12:
            return None
        job_id = parts[0].strip()
        if not job_id:
            return None
        local_username = parts[1].strip() or "unknown"
        partition = parts[2].strip() or "main"
        qos = _normalize_qos(parts[3])
        raw_state = parts[4].strip() or "PENDING"
        raw_reason = parts[5].strip().strip("()") or "None"
        cpus = int(parts[6]) if parts[6].strip().isdigit() else 1
        mem_gb = _parse_slurm_mem_gb(parts[7]) or 1.0
        walltime_minutes = _parse_slurm_duration_minutes(parts[8], minimum=1)
        elapsed_minutes = _parse_slurm_duration_minutes(parts[9], minimum=0)
        submitted_at = _parse_slurm_datetime(parts[10]) or self._clock()
        start_dt = _parse_slurm_datetime(parts[11])
        nice = int(parts[12]) if len(parts) > 12 and parts[12].strip().lstrip("-").isdigit() else 0
        priority = (
            int(parts[13])
            if len(parts) > 13 and parts[13].strip().lstrip("-").isdigit()
            else 1000
        )
        tag = parts[16] if len(parts) == 17 else ""
        lease_id = tag.removeprefix("labrack:lease:") if tag.startswith("labrack:lease:") else None
        reservation_name = _clean_nullable(parts[14]) if len(parts) > 14 else None
        gpu_count = 0 if partition == cpu_partition else 1
        if len(parts) > 15:
            parsed_gpus = _extract_gpu_count_from_gres(parts[15])
            if parsed_gpus > 0:
                gpu_count = parsed_gpus

        norm = normalize_slurm_state(raw_state)
        started_at = start_dt if norm in _ALLOCATED_STATES else None
        estimated_start_at = start_dt if norm == "pending" else None

        return RawSlurmJob(
            lease_id=lease_id or None,
            job_id=job_id,
            node_id=node_id,
            local_username=local_username,
            partition=partition,
            qos=qos,
            raw_state=raw_state,
            raw_reason=raw_reason,
            gpu_count=gpu_count,
            allocated_gpu_indices=[],
            cpus=max(1, cpus),
            mem_gb=mem_gb if mem_gb > 0.0 else 1.0,
            walltime_limit_minutes=walltime_minutes,
            walltime_limit_is_finite=_has_finite_limit(parts[8]),
            elapsed_minutes=elapsed_minutes,
            submitted_at=submitted_at,
            started_at=started_at,
            estimated_start_at=estimated_start_at,
            nice=nice,
            priority=priority,
            reservation_name=reservation_name,
        )

    def _parse_scontrol_job_line_with_presence(
        self,
        node_id: str,
        line: str,
        *,
        cpu_partition: Optional[str] = None,
    ) -> Optional[Tuple[RawSlurmJob, Set[str]]]:
        kv = _parse_key_value_line(line)
        raw_job_id = kv.get("JobId", "").strip()
        if not raw_job_id:
            return None
        job_id = _extract_scontrol_array_display_id(kv) or raw_job_id
        present: Set[str] = set()

        if cpu_partition is None:
            node_cfg = self._config.get_node(node_id)
            cpu_partition = node_cfg.cpu_partition if node_cfg is not None else "cpu"

        user_clean = _clean_nullable(kv.get("UserId"))
        if user_clean is not None:
            user_match = _USERID_RE.match(user_clean)
            local_username = (
                user_match.group(1) if user_match else user_clean.split("(")[0]
            )
            present.add("local_username")
        else:
            local_username = "unknown"

        part_clean = _clean_nullable(kv.get("Partition"))
        if part_clean is not None:
            partition = part_clean
            present.add("partition")
        else:
            partition = "main"

        qos_clean = _clean_nullable(kv.get("QOS"))
        if qos_clean is not None:
            qos = _normalize_qos(qos_clean)
            present.add("qos")
        else:
            qos = "normal"

        state_tokens = (kv.get("JobState") or "").strip().split()
        if state_tokens:
            raw_state = state_tokens[0]
            present.add("raw_state")
        else:
            raw_state = "UNKNOWN"

        reason_clean = (kv.get("Reason") or "").strip().strip("()")
        if reason_clean:
            raw_reason = reason_clean
            present.add("raw_reason")
        else:
            raw_reason = "None"

        nice_raw = kv.get("Nice", "0").strip()
        nice = int(nice_raw) if nice_raw.lstrip("-").isdigit() else 0
        prio_raw = kv.get("Priority", "1000").strip()
        priority = int(prio_raw) if prio_raw.lstrip("-").isdigit() else 1000

        alloc_tres_str = _clean_nullable(kv.get("AllocTRES")) or ""
        legacy_tres_str = _clean_nullable(kv.get("TRES")) or ""
        req_tres_str = _clean_nullable(kv.get("ReqTRES")) or ""
        alloc_tres_map = _parse_tres_dict(alloc_tres_str)
        legacy_tres_map = _parse_tres_dict(legacy_tres_str)
        req_tres_map = _parse_tres_dict(req_tres_str)

        # 1. Resolve CPUs independently (NumCPUs -> AllocTRES -> TRES -> ReqTRES).
        def _pos_int(raw: Optional[str]) -> Optional[int]:
            s = (raw or "").strip()
            return int(s) if s.isdigit() and int(s) > 0 else None

        num_cpus_val = _pos_int(kv.get("NumCPUs"))
        alloc_tres_cpu = _pos_int(alloc_tres_map.get("cpu"))
        legacy_tres_cpu = _pos_int(legacy_tres_map.get("cpu"))
        req_tres_cpu = _pos_int(req_tres_map.get("cpu"))
        cpus = next(
            (c for c in (num_cpus_val, alloc_tres_cpu, legacy_tres_cpu, req_tres_cpu) if c is not None),
            None,
        )
        if cpus is not None:
            present.add("cpus")
        else:
            cpus = 1

        # 2. Resolve memory independently (AllocTRES -> TRES -> ReqTRES -> MinMemory*).
        alloc_mem_gb = _parse_slurm_mem_gb(alloc_tres_map.get("mem", ""))
        legacy_mem_gb = _parse_slurm_mem_gb(legacy_tres_map.get("mem", ""))
        req_mem_gb = _parse_slurm_mem_gb(req_tres_map.get("mem", ""))
        mem_gb = 0.0
        for cand_mem in (
            alloc_mem_gb,
            legacy_mem_gb,
            req_mem_gb,
            _parse_slurm_mem_gb(kv.get("MinMemoryNode", "") or kv.get("Mem", "")),
        ):
            if cand_mem > 0.0:
                mem_gb = cand_mem
                break
        if mem_gb <= 0.0:
            per_cpu_mem = _parse_slurm_mem_gb(kv.get("MinMemoryCPU", ""))
            if per_cpu_mem > 0.0:
                raw_per_cpu = per_cpu_mem * max(1, cpus)
                mem_gb = round(raw_per_cpu, 3) if raw_per_cpu >= 0.001 else raw_per_cpu
        if mem_gb > 0.0:
            present.add("mem_gb")
        else:
            mem_gb = 1.0

        # 3. Resolve GPU indices & counts independently across actual and requested sources.
        norm = normalize_slurm_state(raw_state)
        raw_indices: List[int] = []
        for idx_source in (
            kv.get("GRES_IDX", ""),
            kv.get("GRES", ""),
            alloc_tres_str,
            legacy_tres_str,
        ):
            if "IDX:" in idx_source:
                raw_indices = _parse_idx_spec(idx_source)
                if raw_indices:
                    break
        allocated_indices = raw_indices if norm in _ALLOCATED_STATES else []
        allocated_cpu_cores = (
            _parse_cpu_id_spec(kv.get("CPU_IDs", ""))
            if norm in _ALLOCATED_STATES
            else []
        )

        alloc_tres_gpu = _extract_gpu_count_from_tres(alloc_tres_str)
        legacy_tres_gpu = _extract_gpu_count_from_tres(legacy_tres_str)
        req_tres_gpu = _extract_gpu_count_from_tres(req_tres_str)
        gres_gpu_opt = _extract_gpu_count_from_gres_opt(kv.get("GRES", ""))
        tres_per_job_gpu = _extract_gpu_count_from_tres_per(kv.get("TresPerJob", ""))
        tres_per_node_gpu = _extract_gpu_count_from_tres_per(kv.get("TresPerNode", ""))

        gpu_count_opt: Optional[int] = None
        for cand_gpu in (
            alloc_tres_gpu,
            legacy_tres_gpu,
            len(raw_indices) if raw_indices else None,
            req_tres_gpu,
            gres_gpu_opt,
            tres_per_job_gpu,
            tres_per_node_gpu,
        ):
            if cand_gpu is not None:
                gpu_count_opt = cand_gpu
                break

        has_any_tres = bool(alloc_tres_str or legacy_tres_str or req_tres_str)
        is_explicit_cpu_part = "partition" in present and partition == cpu_partition
        if gpu_count_opt is not None:
            gpu_count = gpu_count_opt
            present.add("gpu_count")
        elif is_explicit_cpu_part and has_any_tres:
            gpu_count = 0
            present.add("gpu_count")
        else:
            gpu_count = 0

        # Pending Slurm jobs can report one CPU and DefMemPerCPU in ReqTRES
        # until allocation. Expand each GPU default independently for display.
        if norm == "pending" and not alloc_tres_str and gpu_count > 0:
            def gpu_default(field: str) -> str:
                for token in kv.get(field, "").split(","):
                    name, _, value = token.partition(":")
                    if name in {"gpu", "gres/gpu"}:
                        return value
                return ""

            per_gpu_cpus = _pos_int(gpu_default("CpusPerTres"))
            explicit_cpu = re.search(r"(?:^|,)cpu:(\d+)(?:,|$)", kv.get("TresPerTask", ""))
            min_cpus = _pos_int(kv.get("MinCPUsNode")) or 1
            if per_gpu_cpus and cpus == 1:
                if explicit_cpu or min_cpus > 1:
                    cpus = max(min_cpus, int(explicit_cpu[1]) if explicit_cpu else 1)
                else:
                    cpus = per_gpu_cpus * gpu_count
                present.add("cpus")

            per_gpu_mem = _parse_slurm_mem_gb(gpu_default("MemPerTres"))
            if per_gpu_mem > 0:
                node_mem = _parse_slurm_mem_gb(kv.get("MinMemoryNode", ""))
                mem_gb = node_mem or per_gpu_mem * gpu_count
                present.add("mem_gb")

        submitted_at = _parse_slurm_datetime(kv.get("SubmitTime", "")) or self._clock()
        start_dt = _parse_slurm_datetime(kv.get("StartTime", ""))
        started_at = start_dt if norm in _ALLOCATED_STATES else None
        estimated_start_at = start_dt if norm == "pending" else None

        if _clean_nullable(kv.get("TimeLimit")) is not None:
            present.add("walltime_limit_minutes")

        # 4. Enforceable limits require actual allocation evidence (AllocTRES or legacy TRES),
        # never requests, partition estimates, or parser placeholders.
        enforced_limit = None
        if norm in _ALLOCATED_STATES:
            actual_cpus = (
                alloc_tres_cpu
                or legacy_tres_cpu
                or (num_cpus_val if (alloc_tres_str or legacy_tres_str) else None)
            )
            actual_mem_gb = (
                alloc_mem_gb
                if alloc_mem_gb > 0.0
                else (legacy_mem_gb if legacy_mem_gb > 0.0 else None)
            )
            actual_gpu_count: Optional[int] = None
            for cand_alloc_gpu in (
                alloc_tres_gpu,
                legacy_tres_gpu,
                len(allocated_indices) if allocated_indices else None,
            ):
                if cand_alloc_gpu is not None:
                    actual_gpu_count = cand_alloc_gpu
                    break
            if (
                actual_gpu_count is None
                and is_explicit_cpu_part
                and (alloc_tres_str or legacy_tres_str)
            ):
                actual_gpu_count = 0
            if (
                actual_cpus is not None
                and actual_mem_gb is not None
                and actual_gpu_count is not None
            ):
                enforced_limit = EnforceableResourceLimit(
                    gpu_count=actual_gpu_count,
                    gpu_exclusive=True,
                    cpus=actual_cpus,
                    mem_gb=actual_mem_gb,
                )

        # 5. Effective per-job RAM ceiling fallback for PENDING jobs (C2 SPEC):
        #    RUNNING jobs populate mem_limit_gb from cgroup memory.max in list_jobs();
        #    PENDING jobs fall back to MinMemoryNode (or node shared pool cap for CR_Core GPU jobs).
        mem_limit_gb: Optional[float] = None
        if norm == "pending":
            min_mem_node_gb = _parse_slurm_mem_gb(kv.get("MinMemoryNode", ""))
            if min_mem_node_gb > 0.0:
                mem_limit_gb = min_mem_node_gb
            elif gpu_count > 0:
                cached_part = self._get_fresh_cached_partition_default(
                    node_id, partition, self._clock()
                )
                if cached_part is not None and cached_part.is_shared_ram:
                    node_cfg_for_cap = self._config.get_node(node_id)
                    if node_cfg_for_cap is not None and node_cfg_for_cap.allocatable_mem_gb > 0:
                        mem_limit_gb = float(node_cfg_for_cap.allocatable_mem_gb)
                elif "mem_gb" in present:
                    mem_limit_gb = mem_gb
            elif "mem_gb" in present:
                mem_limit_gb = mem_gb

        comment = kv.get("Comment", "")
        lease_id = comment.removeprefix("labrack:lease:") if comment.startswith("labrack:lease:") else None
        job = RawSlurmJob(
            lease_id=lease_id or None,
            job_id=job_id,
            node_id=node_id,
            local_username=local_username,
            partition=partition,
            qos=qos,
            raw_state=raw_state,
            raw_reason=raw_reason,
            gpu_count=gpu_count,
            allocated_gpu_indices=allocated_indices,
            allocated_cpu_cores=allocated_cpu_cores,
            mem_limit_gb=mem_limit_gb,
            cpus=max(1, cpus),
            mem_gb=mem_gb if mem_gb > 0.0 else 1.0,
            walltime_limit_minutes=_parse_slurm_duration_minutes(
                kv.get("TimeLimit", ""), minimum=1
            ),
            walltime_limit_is_finite=_has_finite_limit(kv.get("TimeLimit", "")),
            elapsed_minutes=_parse_slurm_duration_minutes(
                kv.get("RunTime", ""), minimum=0
            ),
            submitted_at=submitted_at,
            started_at=started_at,
            estimated_start_at=estimated_start_at,
            nice=nice,
            priority=priority,
            reservation_name=_clean_nullable(kv.get("ReservationName")),
            enforced_limit=enforced_limit,
            dependency=_parse_scontrol_dependency(kv.get("Dependency")),
            command=_clean_nullable(kv.get("Command")),
            work_dir=_clean_nullable(kv.get("WorkDir")),
            stdout_path=_clean_nullable(kv.get("StdOut")),
            stderr_path=_clean_nullable(kv.get("StdErr")),
        )
        return job, present

    @staticmethod
    def _merge_squeue_and_scontrol(
        sq: RawSlurmJob,
        sc: RawSlurmJob,
        *,
        sc_present: Optional[Set[str]] = None,
    ) -> RawSlurmJob:
        norm = normalize_slurm_state(sc.raw_state or sq.raw_state)
        use_sc_gpu = sc_present is None or "gpu_count" in sc_present
        use_sc_cpus = sc_present is None or "cpus" in sc_present
        use_sc_mem = sc_present is None or "mem_gb" in sc_present
        return sq.model_copy(
            update={
                "lease_id": sc.lease_id or sq.lease_id,
                "gpu_count": sc.gpu_count if use_sc_gpu else sq.gpu_count,
                "allocated_gpu_indices": sc.allocated_gpu_indices,
                "allocated_cpu_cores": (
                    sc.allocated_cpu_cores
                    if norm in _ALLOCATED_STATES
                    else []
                ),
                "mem_observed_used_gb": (
                    sc.mem_observed_used_gb
                    if sc.mem_observed_used_gb is not None
                    else sq.mem_observed_used_gb
                ),
                "mem_limit_gb": (
                    sc.mem_limit_gb
                    if sc.mem_limit_gb is not None
                    else sq.mem_limit_gb
                ),
                "mem_swap_used_gb": (
                    sc.mem_swap_used_gb
                    if sc.mem_swap_used_gb is not None
                    else sq.mem_swap_used_gb
                ),
                "cpus": sc.cpus if use_sc_cpus else sq.cpus,
                "mem_gb": sc.mem_gb if use_sc_mem else sq.mem_gb,
                "reservation_name": sc.reservation_name or sq.reservation_name,
                "enforced_limit": sc.enforced_limit if norm in _ALLOCATED_STATES else None,
                "dependency": sc.dependency or sq.dependency,
                "command": sc.command or sq.command,
                "script_path": sc.script_path or sq.script_path,
                "work_dir": sc.work_dir or sq.work_dir,
                "stdout_path": sc.stdout_path or sq.stdout_path,
                "stderr_path": sc.stderr_path or sq.stderr_path,
                "started_at": sc.started_at or sq.started_at,
                "estimated_start_at": sc.estimated_start_at or sq.estimated_start_at,
            }
        )
