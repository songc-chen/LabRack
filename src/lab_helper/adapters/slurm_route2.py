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
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import httpx

from lab_helper.adapters.ports import (
    AdapterError,
    NodePrivilegeError,
    NodeUnreachableError,
)
from lab_helper.config import HelperConfig, NodeConfig
from lab_helper.models import (
    EnforceableResourceLimit,
    QosName,
    RawJobSubmission,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
)
from lab_helper.node_agent import (
    ALLOWED_QOS,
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
from lab_helper.translator import normalize_slurm_state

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
    unit = (match.group(2) or "M").upper()
    if unit == "T":
        return round(num * 1024.0, 3)
    if unit == "G":
        return round(num, 3)
    if unit == "M":
        return round(num / 1024.0, 3)
    if unit == "K":
        return round(num / (1024.0 * 1024.0), 4)
    return round(num / 1024.0, 3)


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
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_tres_dict(tres_str: str) -> Dict[str, str]:
    result: Dict[str, str] = {}
    if not tres_str or tres_str.lower() in {"(null)", "none", "n/a"}:
        return result
    for item in tres_str.split(","):
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        result[k.strip()] = v.strip()
    return result


def _extract_gpu_count_from_tres(tres_str: str) -> Optional[int]:
    tres = _parse_tres_dict(tres_str)
    if "gres/gpu" in tres:
        val = tres["gres/gpu"].split("(")[0].strip()
        if val.isdigit():
            return int(val)
    total = 0
    found = False
    for key, val in tres.items():
        if key.startswith("gres/gpu:"):
            num_str = val.split("(")[0].strip()
            if num_str.isdigit():
                total += int(num_str)
                found = True
    return total if found else None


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


def _extract_gpu_count_from_gres(gres_str: str) -> int:
    cleaned = gres_str.strip()
    if not cleaned or cleaned.lower() in {"(null)", "none", "n/a"}:
        return 0
    total = 0
    for item in cleaned.split(","):
        token = item.strip().split("(")[0]
        if not token.lower().startswith("gpu"):
            continue
        parts = token.split(":")
        if len(parts) >= 2 and parts[-1].isdigit():
            total += int(parts[-1])
    return total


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
    ) -> None:
        self._config = config
        self._clock = clock
        self._timeout = timeout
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

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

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
        cpus_allocated = (
            int(cpu_parts[0])
            if len(cpu_parts) >= 1 and cpu_parts[0].isdigit()
            else 0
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
        try:
            jobs = self.list_jobs(node_id)
            allocated_jobs = [
                j
                for j in jobs
                if normalize_slurm_state(j.raw_state) in _ALLOCATED_STATES
            ]
            gpus_allocated = sum(j.gpu_count for j in allocated_jobs)
            mem_allocated_gb = round(sum(j.mem_gb for j in allocated_jobs), 2)
        except AdapterError:
            # Keep sinfo-only node queries functional if squeue is unavailable in minimal mocks.
            pass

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
                for nd_line in stdout_nd.splitlines():
                    nd_line = nd_line.strip()
                    if not nd_line or "NodeName=" not in nd_line:
                        continue
                    nd_kv = _parse_key_value_line(nd_line)
                    nd_kv_lower = {k.lower(): v for k, v in nd_kv.items()}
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
                    break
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
                "%i|%u|%P|%q|%T|%r|%C|%m|%l|%M|%V|%S|%y|%Q|%v",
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
                sc_job = self._parse_scontrol_job_line(node_id, line)
                if sc_job is None:
                    continue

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
                        jobs_by_id[matched_key], sc_job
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
            from lab_helper.node_agent import collect_job_cgroup_memory_gb

            return collect_job_cgroup_memory_gb(job_ids)
        except Exception:
            return {}

    def get_job(self, node_id: str, job_id: str) -> Optional[RawSlurmJob]:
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
            if "JobId=" in line:
                return self._parse_scontrol_job_line(node_id, line)
        return None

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

    def list_reservations(self, node_id: str) -> List[RawSlurmReservation]:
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
            self._populate_missing_gpu_indices(node_cfg, reservations)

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

        mem_mb = max(1, int(round(submission.mem_gb * 1024)))
        argv: List[str] = [
            self._bin_cmd(node_cfg, "sbatch"),
            "--parsable",
            f"--partition={partition}",
            f"--qos={sbatch_qos}",
        ]
        if submission.gpu_count > 0:
            argv.append(f"--gpus={submission.gpu_count}")
        argv.extend(
            [
                f"--cpus-per-task={submission.cpus}",
                f"--mem={mem_mb}M",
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
            raise AdapterError(
                f"sbatch failed on {submission.node_id}: {stderr.strip() or stdout.strip() or f'exit {rc}'}"
            )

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

        try:
            fetched = self.get_job(submission.node_id, job_id)
            if fetched is not None and fetched.job_id == job_id:
                return fetched
        except AdapterError:
            pass

        return RawSlurmJob(
            job_id=job_id,
            node_id=submission.node_id,
            local_username=user,
            partition=partition,
            qos=qos,  # type: ignore[arg-type]
            raw_state="PENDING",
            raw_reason=(
                "JobHeldUser"
                if submission.hold
                else ("Dependency" if cleaned_dep else "Resources")
            ),
            gpu_count=submission.gpu_count,
            allocated_gpu_indices=[],
            cpus=submission.cpus,
            mem_gb=submission.mem_gb,
            walltime_limit_minutes=submission.walltime_limit_minutes,
            elapsed_minutes=0,
            submitted_at=self._clock(),
            reservation_name=res_name,
            dependency=cleaned_dep,
            command=submission.command,
            script_path=submission.script_path,
            work_dir=submission.work_dir,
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
            f"StartTime={start_utc.strftime('%Y-%m-%dT%H:%M:%S')}",
            f"EndTime={end_utc.strftime('%Y-%m-%dT%H:%M:%S')}",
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
            mem_gb=max(0.1, mem_gb),
            walltime_limit_minutes=walltime_minutes,
            elapsed_minutes=elapsed_minutes,
            submitted_at=submitted_at,
            started_at=started_at,
            estimated_start_at=estimated_start_at,
            nice=nice,
            priority=priority,
            reservation_name=reservation_name,
        )

    def _parse_scontrol_job_line(
        self, node_id: str, line: str
    ) -> Optional[RawSlurmJob]:
        kv = _parse_key_value_line(line)
        raw_job_id = kv.get("JobId", "").strip()
        if not raw_job_id:
            return None
        job_id = _extract_scontrol_array_display_id(kv) or raw_job_id

        user_raw = kv.get("UserId", "unknown")
        user_match = _USERID_RE.match(user_raw)
        local_username = user_match.group(1) if user_match else user_raw.split("(")[0]
        partition = kv.get("Partition", "main").strip() or "main"
        qos = _normalize_qos(kv.get("QOS", "normal"))
        raw_state = kv.get("JobState", "PENDING").strip().split()[0]
        raw_reason = (kv.get("Reason") or "None").strip().strip("()") or "None"

        nice_raw = kv.get("Nice", "0").strip()
        nice = int(nice_raw) if nice_raw.lstrip("-").isdigit() else 0
        prio_raw = kv.get("Priority", "1000").strip()
        priority = int(prio_raw) if prio_raw.lstrip("-").isdigit() else 1000

        cpus_raw = kv.get("NumCPUs", "1").strip()
        cpus = int(cpus_raw) if cpus_raw.isdigit() else 1

        tres_str = (
            _clean_nullable(kv.get("AllocTRES"))
            or _clean_nullable(kv.get("TRES"))
            or _clean_nullable(kv.get("ReqTRES"))
            or ""
        )
        tres_map = _parse_tres_dict(tres_str)
        mem_gb = _parse_slurm_mem_gb(tres_map.get("mem", ""))
        if mem_gb <= 0.0:
            mem_gb = _parse_slurm_mem_gb(kv.get("MinMemoryNode", "") or kv.get("Mem", ""))
        if mem_gb <= 0.0:
            mem_gb = 1.0

        gpu_count = _extract_gpu_count_from_tres(tres_str)
        if gpu_count is None:
            gres_count = _extract_gpu_count_from_gres(kv.get("GRES", ""))
            if gres_count > 0:
                gpu_count = gres_count
            else:
                tres_per_job = _extract_gpu_count_from_tres_per(kv.get("TresPerJob", ""))
                tres_per_node = _extract_gpu_count_from_tres_per(kv.get("TresPerNode", ""))
                if tres_per_job is not None:
                    gpu_count = tres_per_job
                elif tres_per_node is not None:
                    gpu_count = tres_per_node
                else:
                    gpu_count = 0
        if gpu_count == 0 and kv.get("GRES_IDX"):
            gpu_count = len(_parse_idx_spec(kv["GRES_IDX"]))

        allocated_indices: List[int] = []
        for idx_source in (kv.get("GRES_IDX", ""), kv.get("GRES", ""), tres_str):
            if "IDX:" in idx_source:
                allocated_indices = _parse_idx_spec(idx_source)
                if allocated_indices:
                    break

        norm = normalize_slurm_state(raw_state)
        if norm not in _ALLOCATED_STATES:
            allocated_indices = []
            allocated_cpu_cores: List[int] = []
        else:
            allocated_cpu_cores = _parse_cpu_id_spec(kv.get("CPU_IDs", ""))

        submitted_at = _parse_slurm_datetime(kv.get("SubmitTime", "")) or self._clock()
        start_dt = _parse_slurm_datetime(kv.get("StartTime", ""))
        started_at = start_dt if norm in _ALLOCATED_STATES else None
        estimated_start_at = start_dt if norm == "pending" else None

        enforced_limit = None
        if norm in _ALLOCATED_STATES:
            enforced_limit = EnforceableResourceLimit(
                gpu_count=gpu_count,
                gpu_exclusive=True,
                cpus=max(1, cpus),
                mem_gb=max(0.1, mem_gb),
            )

        return RawSlurmJob(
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
            mem_gb=max(0.1, mem_gb),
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

    @staticmethod
    def _merge_squeue_and_scontrol(
        sq: RawSlurmJob, sc: RawSlurmJob
    ) -> RawSlurmJob:
        gpu_count = sc.gpu_count
        norm = normalize_slurm_state(sc.raw_state or sq.raw_state)
        enforced = sc.enforced_limit
        if enforced is None and norm in _ALLOCATED_STATES:
            enforced = EnforceableResourceLimit(
                gpu_count=gpu_count,
                gpu_exclusive=True,
                cpus=sc.cpus or sq.cpus,
                mem_gb=sc.mem_gb or sq.mem_gb,
            )
        return sq.model_copy(
            update={
                "gpu_count": gpu_count,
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
                "cpus": sc.cpus or sq.cpus,
                "mem_gb": sc.mem_gb if sc.mem_gb > 0 else sq.mem_gb,
                "reservation_name": sc.reservation_name or sq.reservation_name,
                "enforced_limit": enforced,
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
        self, node_cfg: NodeConfig, reservations: List[RawSlurmReservation]
    ) -> None:
        """Deterministically assign gpu_indices when Slurm omits IDX: on TRES=gres/gpu=N."""
        jobs: List[RawSlurmJob] = []
        try:
            jobs = self.list_jobs(node_cfg.node_id)
        except AdapterError:
            jobs = []

        running_by_res: Dict[str, List[int]] = {}
        for job in jobs:
            if (
                job.reservation_name
                and normalize_slurm_state(job.raw_state) in _ALLOCATED_STATES
            ):
                bucket = running_by_res.setdefault(job.reservation_name, [])
                for idx in sorted(job.allocated_gpu_indices):
                    if 0 <= idx < node_cfg.gpu_count and idx not in bucket:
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

        # Pass 2: Assign lowest remaining unreserved indices to idle reservations.
        for res in idle_reservations:
            chosen = []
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
