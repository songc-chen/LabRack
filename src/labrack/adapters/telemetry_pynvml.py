"""Production Route-2 NVML + /proc cgroup telemetry collector and HTTP dispatcher."""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from labrack.adapters.ports import AdapterError, NodeUnreachableError
from labrack.config import HelperConfig, NodeConfig
from labrack.models import RawGpuTelemetry, RawNodeTelemetry

try:
    import pwd
except ImportError:  # pragma: no cover - Windows dev host
    pwd = None  # type: ignore[assignment]

ClockFn = Callable[[], datetime]
ProcReader = Callable[[str], str]
PasswdLookup = Callable[[int], str]

_SLURM_JOB_CGROUP_RE = re.compile(r"(?:^|/)job_(\d+)(?:/|$)")
_PROC_UID_RE = re.compile(r"^Uid:\s*(\d+)", re.MULTILINE)
_PROC_NAME_RE = re.compile(r"^Name:\s*(\S+)", re.MULTILINE)
_MIB_TO_GIB = 1024.0 * 1024.0 * 1024.0
_KIB_TO_GIB = 1024.0 * 1024.0
_PSI_SOME_AVG10_RE = re.compile(r"^some\b.*?\bavg10=([0-9]+(?:\.[0-9]+)?)", re.MULTILINE)
# Idle OS desktop display servers / compositors that hold a tiny graphics context
# on every GPU of a workstation without consuming compute capacity.
_SYSTEM_DISPLAY_PROCESS_NAMES = frozenset(
    {
        "xorg",
        "x",
        "xwayland",
        "gnome-shell",
        "gdm",
        "gdm3",
        "gdm-x-session",
        "gdm-wayland-session",
        "lightdm",
        "sddm",
        "mutter",
        "kwin_x11",
        "kwin_wayland",
        "compiz",
        "weston",
        "xfwm4",
        "marco",
        "openbox",
        "plymouthd",
    }
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _default_passwd_lookup(uid: int) -> str:
    if pwd is not None:
        try:
            return pwd.getpwuid(uid).pw_name
        except KeyError:
            return str(uid)
    return str(uid)


def is_slurm_managed_cgroup(cgroup_text: str) -> bool:
    """Return True if `/proc/<pid>/cgroup` belongs to a Slurm job cgroup (v1 or v2)."""
    for line in cgroup_text.splitlines():
        parts = line.split(":", 2)
        path = parts[2] if len(parts) == 3 else line
        if _SLURM_JOB_CGROUP_RE.search(path.strip()):
            return True
    return False


def parse_proc_status_uid(status_text: str) -> Optional[int]:
    """Extract the real UID from `/proc/<pid>/status`."""
    match = _PROC_UID_RE.search(status_text)
    if not match:
        return None
    return int(match.group(1))


def parse_proc_meminfo(meminfo_text: str) -> Tuple[float, float]:
    """Parse `/proc/meminfo` returning `(mem_observed_used_gb, mem_total_gb)`."""
    values_kb: Dict[str, int] = {}
    for line in meminfo_text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        tokens = rest.strip().split()
        if not tokens:
            continue
        try:
            values_kb[key.strip()] = int(tokens[0])
        except ValueError:
            continue

    total_kb = values_kb.get("MemTotal", 0)
    if total_kb <= 0:
        return 0.0, 0.0

    if "MemAvailable" in values_kb:
        avail_kb = values_kb["MemAvailable"]
    else:
        avail_kb = (
            values_kb.get("MemFree", 0)
            + values_kb.get("Buffers", 0)
            + values_kb.get("Cached", 0)
        )
    used_kb = max(0, total_kb - avail_kb)
    return round(used_kb / _KIB_TO_GIB, 2), round(total_kb / _KIB_TO_GIB, 2)


def parse_proc_stat_cpu_totals(stat_text: str) -> Optional[Tuple[int, int]]:
    """Parse aggregate `cpu` line from `/proc/stat` returning `(idle_ticks, total_ticks)`."""
    for line in stat_text.splitlines():
        if line.startswith("cpu "):
            parts = line.split()[1:]
            nums: List[int] = []
            for p in parts:
                try:
                    nums.append(int(p))
                except ValueError:
                    break
            if len(nums) < 4:
                return None
            idle_ticks = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total_ticks = sum(nums)
            return idle_ticks, total_ticks
    return None


def parse_cgroup_memory_pressure_some_avg10(pressure_text: str) -> Optional[float]:
    """Parse ``some avg10=<val>`` from cgroup v2 ``memory.pressure``."""
    match = _PSI_SOME_AVG10_RE.search(pressure_text)
    if not match:
        return None
    try:
        return round(max(0.0, float(match.group(1))), 2)
    except ValueError:
        return None


def _read_cgroup_int(path: Path) -> Optional[int]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not raw or raw.lower() == "max" or not raw.isdigit():
        return None
    return int(raw)


def _read_cgroup_inactive_file_bytes(scope_dir: Path) -> int:
    try:
        stat_text = (scope_dir / "memory.stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    for line in stat_text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "inactive_file" and parts[1].isdigit():
            return int(parts[1])
    return 0


def collect_shared_pool_cgroup_metrics(
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> Dict[str, Optional[float]]:
    """Read cgroup v2 ``slurmstepd.scope`` shared-pool RAM/swap/PSI metrics.

    Live RAM uses ``max(0, memory.current - inactive_file)`` per D-010/C2 SPEC.
    Missing or unreadable files degrade gracefully to ``None``.
    """
    scope_dir = cgroup_root / "system.slice" / "slurmstepd.scope"
    current_bytes = _read_cgroup_int(scope_dir / "memory.current")
    live_gb: Optional[float] = None
    if current_bytes is not None:
        reclaimable = _read_cgroup_inactive_file_bytes(scope_dir)
        live_gb = round(max(0, current_bytes - reclaimable) / _MIB_TO_GIB, 2)

    high_bytes = _read_cgroup_int(scope_dir / "memory.high")
    max_bytes = _read_cgroup_int(scope_dir / "memory.max")
    swap_used_bytes = _read_cgroup_int(scope_dir / "memory.swap.current")
    swap_max_bytes = _read_cgroup_int(scope_dir / "memory.swap.max")

    pressure_avg10: Optional[float] = None
    try:
        pressure_text = (scope_dir / "memory.pressure").read_text(
            encoding="utf-8", errors="replace"
        )
        pressure_avg10 = parse_cgroup_memory_pressure_some_avg10(pressure_text)
    except OSError:
        pressure_avg10 = None

    return {
        "shared_pool_mem_live_gb": live_gb,
        "shared_pool_mem_high_gb": (
            round(high_bytes / _MIB_TO_GIB, 2) if high_bytes is not None else None
        ),
        "shared_pool_mem_max_gb": (
            round(max_bytes / _MIB_TO_GIB, 2) if max_bytes is not None else None
        ),
        "shared_pool_swap_used_gb": (
            round(swap_used_bytes / _MIB_TO_GIB, 2) if swap_used_bytes is not None else None
        ),
        "shared_pool_swap_max_gb": (
            round(swap_max_bytes / _MIB_TO_GIB, 2) if swap_max_bytes is not None else None
        ),
        "shared_pool_pressure_some_avg10": pressure_avg10,
    }


class PynvmlTelemetryAdapter:
    """Local workstation telemetry collector using `pynvml` and `/proc`."""

    def __init__(
        self,
        config: HelperConfig,
        *,
        nvml: Optional[Any] = None,
        proc_root: Path = Path("/proc"),
        cgroup_root: Path = Path("/sys/fs/cgroup"),
        proc_reader: Optional[ProcReader] = None,
        passwd_lookup: Optional[PasswdLookup] = None,
        clock: ClockFn = _utc_now,
    ) -> None:
        self._config = config
        self._nvml = nvml
        self._nvml_initialized = False
        self._proc_root = proc_root
        self._cgroup_root = cgroup_root
        self._proc_reader = proc_reader or self._read_proc_file
        self._passwd_lookup = passwd_lookup or _default_passwd_lookup
        self._clock = clock
        self._low_compute_since: Dict[Tuple[str, int], datetime] = {}
        self._prev_cpu_ticks: Dict[str, Tuple[int, int]] = {}

    def _read_proc_file(self, relative_path: str) -> str:
        target = self._proc_root / relative_path
        return target.read_text(encoding="utf-8", errors="replace")

    def _get_nvml(self) -> Any:
        if self._nvml is None:
            try:
                import pynvml  # type: ignore[import-not-found]
            except ImportError as exc:
                raise AdapterError(
                    "pynvml (nvidia-ml-py) is required for Route-2 GPU telemetry. "
                    "Install with `uv sync --extra route2`."
                ) from exc
            self._nvml = pynvml

        if not self._nvml_initialized:
            try:
                self._nvml.nvmlInit()
                self._nvml_initialized = True
            except Exception as exc:
                raise AdapterError(f"Failed to initialize NVML: {exc}") from exc
        return self._nvml

    def get_node_telemetry(self, node_id: str) -> RawNodeTelemetry:
        node_cfg = self._config.get_node(node_id)
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        else:
            now = now.astimezone(timezone.utc)

        nvml = self._get_nvml()
        try:
            device_count = int(nvml.nvmlDeviceGetCount())
        except Exception as exc:
            raise AdapterError(f"NVML device enumeration failed on {node_id}: {exc}") from exc

        gpus: List[RawGpuTelemetry] = []
        for idx in range(device_count):
            gpus.append(self._collect_gpu(nvml, node_id, idx, node_cfg, now))

        cpu_pct = self._sample_cpu_pct(node_id)
        mem_used_gb, mem_total_gb = self._sample_mem_gb(node_cfg)
        if mem_total_gb <= 0.0:
            mem_total_gb = float(node_cfg.total_mem_gb) if node_cfg else 1.0
        pool_metrics = collect_shared_pool_cgroup_metrics(self._cgroup_root)

        return RawNodeTelemetry(
            node_id=node_id,
            sampled_at=now,
            cpu_observed_pct=cpu_pct,
            mem_observed_used_gb=mem_used_gb,
            mem_total_gb=mem_total_gb,
            shared_pool_mem_live_gb=pool_metrics["shared_pool_mem_live_gb"],
            shared_pool_mem_high_gb=pool_metrics["shared_pool_mem_high_gb"],
            shared_pool_mem_max_gb=pool_metrics["shared_pool_mem_max_gb"],
            shared_pool_swap_used_gb=pool_metrics["shared_pool_swap_used_gb"],
            shared_pool_swap_max_gb=pool_metrics["shared_pool_swap_max_gb"],
            shared_pool_pressure_some_avg10=pool_metrics["shared_pool_pressure_some_avg10"],
            gpus=gpus,
        )

    def _collect_gpu(
        self,
        nvml: Any,
        node_id: str,
        idx: int,
        node_cfg: Optional[NodeConfig],
        now: datetime,
    ) -> RawGpuTelemetry:
        try:
            handle = nvml.nvmlDeviceGetHandleByIndex(idx)
            raw_name = nvml.nvmlDeviceGetName(handle)
            model = (
                raw_name.decode("utf-8", errors="replace")
                if isinstance(raw_name, bytes)
                else str(raw_name)
            )
            util = nvml.nvmlDeviceGetUtilizationRates(handle)
            compute_pct = float(max(0.0, min(100.0, getattr(util, "gpu", 0.0))))
            mem_ctrl_pct = float(max(0.0, min(100.0, getattr(util, "memory", 0.0))))
            mem_info = nvml.nvmlDeviceGetMemoryInfo(handle)
            vram_used_gb = round(float(mem_info.used) / _MIB_TO_GIB, 3)
            vram_total_gb = max(0.001, round(float(mem_info.total) / _MIB_TO_GIB, 3))
        except Exception as exc:
            raise AdapterError(
                f"Failed reading NVML metrics for GPU {idx} on {node_id}: {exc}"
            ) from exc

        try:
            power_watts = round(float(nvml.nvmlDeviceGetPowerUsage(handle)) / 1000.0, 2)
        except Exception:
            power_watts = 0.0

        fallback_tdp = float(node_cfg.gpu_tdp_watts) if node_cfg else 300.0
        try:
            power_limit_watts = max(
                1.0,
                round(float(nvml.nvmlDeviceGetEnforcedPowerLimit(handle)) / 1000.0, 2),
            )
        except Exception:
            power_limit_watts = fallback_tdp

        temperature_c: Optional[int] = None
        try:
            temp_sensor = getattr(nvml, "NVML_TEMPERATURE_GPU", 0)
            temperature_c = int(nvml.nvmlDeviceGetTemperature(handle, temp_sensor))
        except Exception:
            temperature_c = None

        active_pids = self._collect_gpu_pids(nvml, handle)
        unmanaged_pids: List[int] = []
        unmanaged_pid_owners: Dict[int, str] = {}
        for pid in active_pids:
            if not self._is_pid_slurm_managed(pid):
                unmanaged_pids.append(pid)
                owner = self._resolve_pid_owner(pid)
                if owner:
                    unmanaged_pid_owners[pid] = owner

        low_compute_minutes = self._update_low_compute_minutes(
            node_id=node_id,
            gpu_idx=idx,
            vram_used_gb=vram_used_gb,
            compute_pct=compute_pct,
            mem_ctrl_pct=mem_ctrl_pct,
            power_watts=power_watts,
            power_limit_watts=power_limit_watts,
            has_active_pids=bool(active_pids),
            now=now,
        )

        return RawGpuTelemetry(
            index=idx,
            model=model,
            compute_utilization_pct=compute_pct,
            memory_controller_pct=mem_ctrl_pct,
            vram_used_gb=vram_used_gb,
            vram_total_gb=vram_total_gb,
            power_watts=power_watts,
            power_limit_watts=power_limit_watts,
            temperature_c=temperature_c,
            active_pids=active_pids,
            unmanaged_pids=unmanaged_pids,
            unmanaged_pid_owners=unmanaged_pid_owners,
            suspected_low_compute_minutes=low_compute_minutes,
        )

    def _collect_gpu_pids(self, nvml: Any, handle: Any) -> List[int]:
        pids: List[int] = []
        seen: set[int] = set()
        for fn_name in (
            "nvmlDeviceGetComputeRunningProcesses",
            "nvmlDeviceGetGraphicsRunningProcesses",
        ):
            fn = getattr(nvml, fn_name, None)
            if fn is None:
                continue
            try:
                procs = fn(handle) or []
            except Exception:
                continue
            is_graphics_only = fn_name == "nvmlDeviceGetGraphicsRunningProcesses"
            for proc in procs:
                pid_val = getattr(proc, "pid", proc)
                try:
                    pid = int(pid_val)
                except (TypeError, ValueError):
                    continue
                if pid <= 0 or pid in seen:
                    continue
                if is_graphics_only and self._is_system_display_process(pid):
                    continue
                seen.add(pid)
                pids.append(pid)
        return pids

    def _is_system_display_process(self, pid: int) -> bool:
        """Return True if a graphics-only PID is an OS display server (e.g. Xorg)."""
        name: Optional[str] = None
        try:
            comm = self._proc_reader(f"{pid}/comm").strip()
            if comm:
                name = comm.splitlines()[0].strip()
        except (OSError, KeyError):
            name = None
        if not name:
            try:
                status_text = self._proc_reader(f"{pid}/status")
                match = _PROC_NAME_RE.search(status_text)
                if match:
                    name = match.group(1).strip()
            except (OSError, KeyError):
                return False
        if not name:
            return False
        return name.lower() in _SYSTEM_DISPLAY_PROCESS_NAMES

    def _is_pid_slurm_managed(self, pid: int) -> bool:
        try:
            cgroup_text = self._proc_reader(f"{pid}/cgroup")
        except OSError:
            # Process exited or unreadable; treat conservatively as unmanaged unless vanished?
            # If `/proc/<pid>/cgroup` does not exist because the process just exited,
            # do not falsely flag as unmanaged; check existence via status.
            return True
        return is_slurm_managed_cgroup(cgroup_text)

    def _resolve_pid_owner(self, pid: int) -> Optional[str]:
        try:
            status_text = self._proc_reader(f"{pid}/status")
        except OSError:
            return None
        uid = parse_proc_status_uid(status_text)
        if uid is None:
            return None
        try:
            return self._passwd_lookup(uid)
        except (KeyError, LookupError):
            return str(uid)

    def _update_low_compute_minutes(
        self,
        *,
        node_id: str,
        gpu_idx: int,
        vram_used_gb: float,
        compute_pct: float,
        mem_ctrl_pct: float,
        power_watts: float,
        power_limit_watts: float,
        has_active_pids: bool,
        now: datetime,
    ) -> int:
        policy = self._config.policy
        meets_idle = (
            has_active_pids
            and vram_used_gb >= policy.idle_vram_min_gb
            and compute_pct <= policy.idle_compute_pct_threshold
            and mem_ctrl_pct <= policy.idle_mem_ctrl_pct_threshold
            and power_watts <= power_limit_watts * policy.idle_power_tdp_ratio_threshold
        )
        key = (node_id, gpu_idx)
        if not meets_idle:
            self._low_compute_since.pop(key, None)
            return 0
        since = self._low_compute_since.get(key)
        if since is None:
            self._low_compute_since[key] = now
            return 0
        return max(0, int((now - since).total_seconds() // 60))

    def _sample_cpu_pct(self, node_id: str) -> float:
        try:
            stat_text = self._proc_reader("stat")
        except OSError:
            return 0.0
        parsed = parse_proc_stat_cpu_totals(stat_text)
        if parsed is None:
            return 0.0
        idle_ticks, total_ticks = parsed
        prev = self._prev_cpu_ticks.get(node_id)
        self._prev_cpu_ticks[node_id] = (idle_ticks, total_ticks)
        if prev is not None:
            prev_idle, prev_total = prev
            total_delta = total_ticks - prev_total
            idle_delta = idle_ticks - prev_idle
            if total_delta > 0:
                busy = max(0.0, 1.0 - (idle_delta / total_delta))
                return round(min(100.0, busy * 100.0), 2)
        if total_ticks > 0:
            busy = max(0.0, 1.0 - (idle_ticks / total_ticks))
            return round(min(100.0, busy * 100.0), 2)
        return 0.0

    def _sample_mem_gb(self, node_cfg: Optional[NodeConfig]) -> Tuple[float, float]:
        try:
            meminfo_text = self._proc_reader("meminfo")
        except OSError:
            return 0.0, float(node_cfg.total_mem_gb) if node_cfg else 0.0
        return parse_proc_meminfo(meminfo_text)


class Route2TelemetryAdapter:
    """Multi-workstation Route-2 TelemetryAdapter dispatching over HTTP or local NVML."""

    def __init__(
        self,
        config: HelperConfig,
        *,
        local_collector: Optional[PynvmlTelemetryAdapter] = None,
        http_client: Optional[httpx.Client] = None,
        transport: Optional[httpx.BaseTransport] = None,
        timeout: float = 5.0,
    ) -> None:
        self._config = config
        self._local_collector = local_collector or PynvmlTelemetryAdapter(config)
        self._timeout = timeout
        if http_client is not None:
            self._client = http_client
            self._owns_client = False
        else:
            self._client = httpx.Client(transport=transport, timeout=timeout)
            self._owns_client = True

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def get_node_telemetry(self, node_id: str) -> RawNodeTelemetry:
        node_cfg = self._config.get_node(node_id)
        if node_cfg is None:
            raise NodeUnreachableError(f"Unknown workstation: {node_id}")

        if not node_cfg.agent_url:
            return self._local_collector.get_node_telemetry(node_id)

        headers: Dict[str, str] = {"Accept": "application/json"}
        if node_cfg.agent_token_env:
            token = os.environ.get(node_cfg.agent_token_env, "").strip()
            if not token:
                raise AdapterError(
                    f"Agent token env var '{node_cfg.agent_token_env}' is empty for {node_id}"
                )
            headers["Authorization"] = f"Bearer {token}"

        url = f"{node_cfg.agent_url.rstrip('/')}/telemetry"
        try:
            resp = self._client.get(url, headers=headers)
        except httpx.RequestError as exc:
            raise NodeUnreachableError(
                f"Unable to reach telemetry agent on {node_id}: {exc}"
            ) from exc

        if resp.status_code >= 500:
            raise NodeUnreachableError(
                f"Telemetry agent on {node_id} returned HTTP {resp.status_code}"
            )
        if resp.status_code >= 400:
            raise AdapterError(
                f"Telemetry agent on {node_id} rejected request (HTTP {resp.status_code})"
            )

        try:
            payload = resp.json()
            snapshot = RawNodeTelemetry.model_validate(payload)
        except Exception as exc:
            raise AdapterError(
                f"Invalid telemetry payload returned by {node_id}: {exc}"
            ) from exc

        if snapshot.node_id != node_id:
            snapshot = snapshot.model_copy(update={"node_id": node_id})
        return snapshot
