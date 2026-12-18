"""Production Route-2 Standard Slurm CLI adapter (Slurm 19.05 / 21.08 / 23.11).

Uses classic delimited Slurm commands (zero ``--json`` flags) either locally via
``subprocess.run(..., shell=False)`` or remotely via authenticated HTTP requests
to each workstation's ``node_agent``.
"""

from __future__ import annotations

import inspect
import logging
import os
import re
import subprocess
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import httpx

from labrack.adapters.lease_scheduler import LeaseCommand
from labrack.adapters.ports import (
    AdapterError,
    NodePrivilegeError,
    NodeUnreachableError,
    SlurmSubmitError,
)
from labrack.config import HelperConfig, NodeConfig
from labrack.models import (
    EnforceableResourceLimit,
    QosName,
    RawJobSubmission,
    RawPartitionDefaults,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
)
from labrack.node_agent import (
    ALLOWED_QOS,
    format_reservation_time_args,
    format_slurm_minutes,
    is_absolute_path,
    validate_command,
    validate_dependency,
    validate_job_id,
    validate_partition,
    validate_qos,
    validate_reservation_name,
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


def _parse_slurm_datetime(raw: str) -> Optional[datetime]:
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in {"unknown", "n/a", "none", "(null)"}:
        return None
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc)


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

        return RawPartitionDefaults(
            partition=name,
            def_cpu_per_gpu=_merge_int("defcpupergpu"),
            def_mem_gb_per_gpu=_merge_mem_gb("defmempergpu"),
            def_mem_gb_per_cpu=_merge_mem_gb("defmempercpu"),
            max_cpus_per_node=_pos_int(kv_lower.get("maxcpuspernode", "")),
            max_time_minutes=max_time_minutes,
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

        # Best-effort read-only per-job observed cgroup memory for running jobs (gracefully None if unreadable)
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
            mem_by_jid = self._fetch_running_job_memory_gb(node_cfg, lookup_ids)
            for lookup_id, obs_gb in mem_by_jid.items():
                if obs_gb is None:
                    continue
                for key in keys_by_lookup_id.get(lookup_id, ()):
                    if key in jobs_by_id:
                        jobs_by_id[key] = jobs_by_id[key].model_copy(
                            update={"mem_observed_used_gb": obs_gb}
                        )

        return list(jobs_by_id.values())

    def _fetch_running_job_memory_gb(
        self, node_cfg: NodeConfig, job_ids: List[str]
    ) -> Dict[str, Optional[float]]:
        """Best-effort read-only per-job cgroup memory fetch; never fails job listing."""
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
                    mapping = data.get("mem_gb_by_job_id")
                    if isinstance(mapping, dict):
                        return {
                            str(k): (float(v) if v is not None else None)
                            for k, v in mapping.items()
                        }
            except Exception:
                return {}
            return {}
        if self._is_custom_runner:
            # A custom runner (e.g., SSH or test double) does not necessarily execute on
            # the helper host; never read the helper host's local /sys/fs/cgroup for it.
            return {}
        try:
            from labrack.node_agent import collect_job_cgroup_memory_gb

            return collect_job_cgroup_memory_gb(job_ids)
        except Exception:
            return {}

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
                    elapsed_minutes=_parse_slurm_duration_minutes(elapsed, minimum=0),
                    submitted_at=submitted_at,
                    started_at=started_at,
                    work_dir=work_dir,
                )
            )

        jobs.sort(key=lambda j: j.submitted_at, reverse=True)
        return jobs[:limit]

    def list_reservations(
        self,
        node_id: str,
        *,
        jobs: Optional[Sequence[RawSlurmJob]] = None,
    ) -> List[RawSlurmReservation]:
        node_cfg = self._require_node(node_id)
        rc, stdout, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/scontrol-reservations",
            agent_payload={},
            local_argv=[
                self._bin_cmd(node_cfg, "scontrol"),
                "show",
                "reservation",
                "-o",
            ],
        )
        if rc != 0:
            raise AdapterError(
                f"scontrol show reservation failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
            )

        text = stdout.strip()
        if not text or "no reservations in the system" in text.lower():
            return []

        reservations: List[RawSlurmReservation] = []
        for line in text.splitlines():
            line = line.strip()
            if not line or "ReservationName=" not in line:
                continue
            res = self._parse_reservation_line(node_cfg, line)
            if res is not None:
                reservations.append(res)

        if any(not r.whole_node and not r.gpu_indices for r in reservations):
            self._populate_missing_gpu_indices(node_cfg, reservations, jobs=jobs)

        return reservations

    # ------------------------------------------------------------------
    # SlurmAdapter write mutations
    # ------------------------------------------------------------------

    def submit_job(self, submission: RawJobSubmission) -> RawSlurmJob:
        node_cfg = self._require_node(submission.node_id)
        try:
            user = validate_username(submission.local_username)
            partition = validate_partition(submission.partition)
            qos = validate_qos(submission.qos)
            res_name = (
                validate_reservation_name(submission.reservation_name)
                if submission.reservation_name
                else None
            )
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
        if res_name:
            argv.append(f"--reservation={res_name}")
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
                    if fetched.reservation_name is None and res_name:
                        updates["reservation_name"] = res_name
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
            reservation_name=res_name,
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

    def create_reservation(
        self, reservation: RawSlurmReservation
    ) -> RawSlurmReservation:
        node_cfg = self._require_node(reservation.node_id)
        try:
            res_name = validate_reservation_name(reservation.reservation_name)
            users = [validate_username(u) for u in reservation.local_usernames]
            if reservation.reason is not None and "\x00" in reservation.reason:
                raise ValueError("reason must not contain null bytes")
            reason_comment = (
                validate_single_line_reason(reservation.reason)
                if reservation.reason and reservation.reason.strip()
                else None
            )
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        if not users:
            raise AdapterError("Reservation requires at least one local_username")

        start_utc = (
            reservation.start_time.astimezone(timezone.utc)
            if reservation.start_time.tzinfo
            else reservation.start_time.replace(tzinfo=timezone.utc)
        )
        end_utc = (
            reservation.end_time.astimezone(timezone.utc)
            if reservation.end_time.tzinfo
            else reservation.end_time.replace(tzinfo=timezone.utc)
        )
        slurm_node = self._slurm_node_name(reservation.node_id)

        argv = [
            self._bin_cmd(node_cfg, "scontrol"),
            "create",
            "reservation",
            f"ReservationName={res_name}",
            *format_reservation_time_args(start_utc, end_utc, now=self._clock()),
            f"Users={','.join(users)}",
            f"Nodes={slurm_node}",
            "Flags=IGNORE_JOBS",
        ]
        if (
            not reservation.whole_node
            and node_cfg.reservation_scope != "whole_node_only"
        ):
            argv.append(f"TRES=gres/gpu={reservation.gpu_count}")
        if reason_comment is not None:
            argv.append(f"Comment={reason_comment}")

        rc, _, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/reservation/create",
            agent_payload={
                "reservation_name": res_name,
                "local_usernames": users,
                "gpu_count": reservation.gpu_count,
                "whole_node": reservation.whole_node,
                "start_time": start_utc.isoformat(),
                "end_time": end_utc.isoformat(),
                "reason": reason_comment,
                "slurm_node_name": slurm_node,
            },
            local_argv=argv,
        )
        if rc != 0:
            raise AdapterError(
                f"scontrol create reservation failed on {reservation.node_id}: {stderr.strip() or f'exit {rc}'}"
            )

        created = reservation.model_copy(deep=True)
        if "IGNORE_JOBS" not in created.flags:
            created.flags.append("IGNORE_JOBS")
        if created.whole_node and not created.gpu_indices:
            created.gpu_indices = list(range(node_cfg.gpu_count))
        elif not created.whole_node and not created.gpu_indices:
            created.gpu_indices = list(range(created.gpu_count))
        return created

    def delete_reservation(self, node_id: str, reservation_name: str) -> None:
        node_cfg = self._require_node(node_id)
        try:
            res_name = validate_reservation_name(reservation_name)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        rc, _, stderr = self._dispatch_command(
            node_cfg,
            agent_path="/slurm/reservation/delete",
            agent_payload={"reservation_name": res_name},
            local_argv=[
                self._bin_cmd(node_cfg, "scontrol"),
                "delete",
                f"ReservationName={res_name}",
            ],
        )
        if rc != 0:
            raise AdapterError(
                f"scontrol delete reservation failed on {node_id}: {stderr.strip() or f'exit {rc}'}"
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
            cpus=max(1, cpus),
            mem_gb=mem_gb if mem_gb > 0.0 else 1.0,
            walltime_limit_minutes=_parse_slurm_duration_minutes(
                kv.get("TimeLimit", ""), minimum=1
            ),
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

    def _parse_reservation_line(
        self, node_cfg: NodeConfig, line: str
    ) -> Optional[RawSlurmReservation]:
        kv = _parse_key_value_line(line)
        name = kv.get("ReservationName", "").strip()
        if not name:
            return None

        start_time = _parse_slurm_datetime(kv.get("StartTime", "")) or self._clock()
        end_time = _parse_slurm_datetime(kv.get("EndTime", "")) or start_time

        users_raw = _clean_nullable(kv.get("Users")) or ""
        local_usernames = [
            u.strip().split("(")[0]
            for u in users_raw.split(",")
            if u.strip() and u.strip().lower() not in {"(null)", "none"}
        ]

        flags_raw = _clean_nullable(kv.get("Flags")) or ""
        flags = [f.strip() for f in flags_raw.split(",") if f.strip()]

        tres_str = kv.get("TRES", "")
        gres_str = kv.get("GRES", "")
        gpu_count = _extract_gpu_count_from_tres(tres_str)
        if gpu_count is None:
            gpu_count = _extract_gpu_count_from_gres(gres_str)

        gpu_indices: List[int] = []
        for source in (tres_str, gres_str, kv.get("GRES_IDX", "")):
            if "IDX:" in source:
                gpu_indices = _parse_idx_spec(source)
                if gpu_indices:
                    break

        whole_node = (
            "ALL_NODES" in flags
            or "WHOLE_NODE" in flags
            or (
                "MAINT" in flags
                and (gpu_count is None or gpu_count == 0)
                and not gpu_indices
            )
            or (
                node_cfg.reservation_scope == "whole_node_only"
                and not gpu_indices
            )
            or (
                (gpu_count is None or gpu_count == 0)
                and kv.get("CoreCnt", "").isdigit()
                and int(kv["CoreCnt"]) >= node_cfg.allocatable_cpus
            )
        )

        if whole_node:
            resolved_gpu_count = max(1, gpu_count or node_cfg.gpu_count)
            resolved_gpu_indices = list(range(min(resolved_gpu_count, node_cfg.gpu_count)))
        else:
            resolved_gpu_count = max(1, gpu_count or len(gpu_indices) or 1)
            resolved_gpu_indices = gpu_indices

        return RawSlurmReservation(
            reservation_name=name,
            node_id=node_cfg.node_id,
            local_usernames=local_usernames,
            gpu_count=resolved_gpu_count,
            gpu_indices=resolved_gpu_indices,
            whole_node=whole_node,
            start_time=start_time,
            end_time=end_time,
            flags=flags or ["IGNORE_JOBS"],
            reason=_clean_nullable(kv.get("Comment")),
        )

    def _populate_missing_gpu_indices(
        self,
        node_cfg: NodeConfig,
        reservations: List[RawSlurmReservation],
        *,
        jobs: Optional[Sequence[RawSlurmJob]] = None,
    ) -> None:
        """Deterministically assign synthetic gpu_indices when Slurm omits IDX: on TRES=gres/gpu=N."""
        resolved_jobs: List[RawSlurmJob]
        if jobs is not None:
            resolved_jobs = list(jobs)
        else:
            try:
                resolved_jobs = self.list_jobs(node_cfg.node_id)
            except AdapterError:
                resolved_jobs = []

        running_by_res: Dict[str, List[int]] = {}
        busy_all: Set[int] = set()
        for job in resolved_jobs:
            if normalize_slurm_state(job.raw_state) in _ALLOCATED_STATES:
                for idx in sorted(job.allocated_gpu_indices):
                    if 0 <= idx < node_cfg.gpu_count:
                        busy_all.add(idx)
                        if job.reservation_name:
                            bucket = running_by_res.setdefault(job.reservation_name, [])
                            if idx not in bucket:
                                bucket.append(idx)

        claimed: Set[int] = set()
        for res in reservations:
            if res.whole_node:
                claimed.update(range(node_cfg.gpu_count))
            elif res.gpu_indices:
                claimed.update(res.gpu_indices)

        pending_fill = [
            r for r in reservations if not r.whole_node and not r.gpu_indices
        ]
        pending_fill.sort(key=lambda r: (r.start_time, r.reservation_name))

        # Pass 1: Bind actual allocated GPU indices from active running jobs first
        # so later-starting running reservations are never stolen by earlier idle ones,
        # and then complete any remaining GPU slots for those active reservations.
        running_reservations = [
            r for r in pending_fill if running_by_res.get(r.reservation_name)
        ]
        idle_reservations = [
            r for r in pending_fill if not running_by_res.get(r.reservation_name)
        ]

        seeded_by_name: Dict[str, List[int]] = {}
        for res in running_reservations:
            chosen: List[int] = []
            for idx in running_by_res.get(res.reservation_name, []):
                if idx not in chosen and idx not in claimed:
                    chosen.append(idx)
                    claimed.add(idx)
                    if len(chosen) >= res.gpu_count:
                        break
            seeded_by_name[res.reservation_name] = chosen

        for res in running_reservations:
            chosen = seeded_by_name[res.reservation_name]
            if len(chosen) < res.gpu_count:
                for idx in range(node_cfg.gpu_count):
                    if idx not in claimed and idx not in chosen:
                        chosen.append(idx)
                        if len(chosen) >= res.gpu_count:
                            break
            if len(chosen) < res.gpu_count:
                for idx in range(node_cfg.gpu_count):
                    if idx not in chosen:
                        chosen.append(idx)
                        if len(chosen) >= res.gpu_count:
                            break
            res.gpu_indices = sorted(chosen[: res.gpu_count])
            claimed.update(res.gpu_indices)

        # Pass 2: Assign lowest remaining idle unreserved indices to idle reservations
        # first (so synthetic hints do not mask non-reservation busy GPUs as free),
        # then fall back to remaining unreserved indices when IGNORE_JOBS overlaps busy GPUs.
        for res in idle_reservations:
            chosen = []
            for idx in range(node_cfg.gpu_count):
                if idx not in claimed and idx not in busy_all and idx not in chosen:
                    chosen.append(idx)
                    if len(chosen) >= res.gpu_count:
                        break
            if len(chosen) < res.gpu_count:
                for idx in range(node_cfg.gpu_count):
                    if idx not in claimed and idx not in chosen:
                        chosen.append(idx)
                        if len(chosen) >= res.gpu_count:
                            break
            if len(chosen) < res.gpu_count:
                for idx in range(node_cfg.gpu_count):
                    if idx not in chosen:
                        chosen.append(idx)
                        if len(chosen) >= res.gpu_count:
                            break
            res.gpu_indices = sorted(chosen[: res.gpu_count])
            claimed.update(res.gpu_indices)
