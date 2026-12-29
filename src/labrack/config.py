"""Configuration schema and YAML loader for the Thin Helper Layer."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Literal, Optional, Tuple

import yaml
from pydantic import BaseModel, Field, model_validator


class PolicyConfig(BaseModel):
    """Pilot-tunable operational thresholds and scheduling defaults."""

    telemetry_staleness_seconds: int = Field(default=90, ge=5)
    dashboard_refresh_seconds: int = Field(default=5, ge=1)
    dev_qos_max_walltime_minutes: int = Field(default=120, ge=15)
    normal_qos_max_walltime_minutes: int = Field(default=4320, ge=60)
    long_qos_max_walltime_minutes: Optional[int] = Field(default=None, ge=60)
    priority_qos_max_walltime_minutes: Optional[int] = Field(default=None, ge=60)
    max_submit_jobs_per_user: int = Field(default=5, ge=1)
    fairshare_half_life_hours: int = Field(default=72, ge=1)
    idle_squatting_window_minutes: int = Field(default=30, ge=5)
    pairing_code_ttl_minutes: int = Field(default=5, ge=1)
    session_inactivity_days: int = Field(default=90, ge=1)
    cookie_secure: bool = False
    allow_web_submit: bool = True
    walltime_warning_minutes: int = Field(default=15, ge=1)
    idle_compute_pct_threshold: float = Field(default=5.0, ge=0.0, le=100.0)
    idle_mem_ctrl_pct_threshold: float = Field(default=5.0, ge=0.0, le=100.0)
    idle_power_tdp_ratio_threshold: float = Field(default=0.25, gt=0.0, le=1.0)
    idle_vram_min_gb: float = Field(default=2.0, ge=0.0)
    idle_snooze_minutes: int = Field(default=120, ge=5)
    swap_expiry_minutes: int = Field(default=30, ge=1)
    fairshare_uncontested_multiplier: float = Field(default=0.5, ge=0.0, le=1.0)
    fairshare_contested_multiplier: float = Field(default=1.0, ge=0.0, le=2.0)
    fairshare_max_nice_offset: int = Field(default=2000, ge=100, le=10000)
    fairshare_sync_interval_seconds: int = Field(default=45, ge=10)
    fairshare_reference_gpu_hours: float = Field(default=48.0, gt=0.0)
    fairshare_cpu_ram_weight: float = Field(default=0.1, ge=0.0, le=2.0)
    # Admin usage observability & read-only grading thresholds
    usage_min_sample_jobs: int = Field(default=3, ge=1)
    usage_gpu_util_healthy_pct: float = Field(default=50.0, ge=0.0, le=100.0)
    usage_gpu_util_watch_pct: float = Field(default=20.0, ge=0.0, le=100.0)
    usage_over_req_healthy_pct: float = Field(default=20.0, ge=0.0, le=100.0)
    usage_over_req_watch_pct: float = Field(default=50.0, ge=0.0, le=100.0)
    usage_over_req_min_walltime_hours: float = Field(default=24.0, gt=0.0)
    usage_over_req_max_fill_pct: float = Field(default=20.0, ge=0.0, le=100.0)
    usage_metrics_retention_days: int = Field(default=90, ge=1)


class NodeConfig(BaseModel):
    """Configuration for a single managed heterogeneous GPU workstation."""

    node_id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    hostname: Optional[str] = None
    gpu_model: str = Field(min_length=1)
    gpu_count: int = Field(ge=1)
    gpu_vram_gb: int = Field(ge=1)
    gpu_tdp_watts: int = Field(ge=1)
    allocatable_cpus: int = Field(ge=1)
    allocatable_mem_gb: int = Field(ge=1)
    total_cpus: int = Field(ge=1)
    total_mem_gb: int = Field(ge=1)
    threads_per_core: int = Field(default=1, ge=1)
    slurm_version: str = Field(default="23.11")
    partition: str = Field(default="main", min_length=1)
    cpu_partition: str = Field(default="cpu", min_length=1)
    cpu_partition_max_cpus: Optional[int] = Field(default=None, ge=1)
    cpu_partition_max_mem_gb: Optional[float] = Field(default=None, gt=0.0)
    cpu_partition_max_walltime_minutes: int = Field(default=1440, ge=15)
    gpu_billing_weight: float = Field(default=1.0, gt=0.0)
    agent_url: Optional[str] = None
    agent_token_env: Optional[str] = None
    peercred_socket_path: str = "/run/labrack/peercred.sock"
    slurm_bin_dir: Optional[str] = None
    interactive_coexistence: Optional[bool] = None

    @model_validator(mode="after")
    def _validate_allocatable_bounds(self) -> "NodeConfig":
        if self.allocatable_cpus > self.total_cpus:
            raise ValueError("allocatable_cpus cannot exceed total_cpus")
        if self.allocatable_mem_gb > self.total_mem_gb:
            raise ValueError("allocatable_mem_gb cannot exceed total_mem_gb")
        return self

    @property
    def os_reserved_cpus(self) -> int:
        """Host CPU cores reserved outside Slurm's allocatable pool (CoreSpecCount)."""
        return max(0, self.total_cpus - self.allocatable_cpus)

    @property
    def os_reserved_mem_gb(self) -> float:
        """Host RAM (GB) reserved outside Slurm's allocatable pool (MemSpecLimit)."""
        return round(max(0.0, float(self.total_mem_gb) - float(self.allocatable_mem_gb)), 2)

    @property
    def default_cpus_per_gpu(self) -> int:
        """Slurm 23.11 DefCpuPerGPU mirror (~80% of allocatable CPUs / GPU count, aligned to ThreadsPerCore)."""
        raw = (self.allocatable_cpus * 80 // 100) // self.gpu_count
        if self.threads_per_core > 1 and raw >= self.threads_per_core:
            raw = (raw // self.threads_per_core) * self.threads_per_core
        return max(1, raw)

    @property
    def default_mem_gb_per_gpu(self) -> float:
        """Slurm 23.11 DefMemPerGPU mirror (~80% of allocatable RAM / GPU count, GB)."""
        return float(max(1, (self.allocatable_mem_gb * 80 // 100) // self.gpu_count))

    @property
    def default_mem_gb_per_cpu(self) -> float:
        """Slurm 23.11 DefMemPerCPU mirror (allocatable RAM / allocatable CPUs, GB)."""
        return round(max(0.5, float(self.allocatable_mem_gb) / float(self.allocatable_cpus)), 2)

    @property
    def resolved_cpu_partition_max_cpus(self) -> int:
        """Asymmetric cpu partition CPU ceiling (~45% of allocatable CPUs if unset)."""
        if self.cpu_partition_max_cpus is not None:
            return min(self.allocatable_cpus, self.cpu_partition_max_cpus)
        return max(1, (self.allocatable_cpus * 45) // 100)

    @property
    def resolved_cpu_partition_max_mem_gb(self) -> float:
        """Asymmetric cpu partition RAM ceiling (~45% of allocatable RAM if unset, GB)."""
        if self.cpu_partition_max_mem_gb is not None:
            return min(float(self.allocatable_mem_gb), float(self.cpu_partition_max_mem_gb))
        return round(max(1.0, float(self.allocatable_mem_gb) * 0.45), 1)

    def estimate_job_resources(
        self,
        *,
        gpu_count: int,
        cpus: Optional[int] = None,
        mem_gb: Optional[float] = None,
        def_cpus_per_gpu: Optional[int] = None,
        def_mem_gb_per_gpu: Optional[float] = None,
        def_mem_gb_per_cpu: Optional[float] = None,
    ) -> Tuple[int, float]:
        """Compute validated default ``(cpus, mem_gb)`` consistently across callers.

        Explicit caller values are preserved verbatim without clamping, and positive
        memory estimates remain strictly positive (never rounded down to ``0.0``).
        """
        if gpu_count == 0:
            est_cpus = (
                cpus
                if cpus is not None
                else max(1, min(4, self.resolved_cpu_partition_max_cpus))
            )
            if mem_gb is not None:
                return est_cpus, float(mem_gb)
            mpc = (
                float(def_mem_gb_per_cpu)
                if def_mem_gb_per_cpu is not None and def_mem_gb_per_cpu > 0
                else float(self.default_mem_gb_per_cpu)
            )
            raw_mem = min(float(self.resolved_cpu_partition_max_mem_gb), est_cpus * mpc)
        else:
            cpg = (
                int(def_cpus_per_gpu)
                if def_cpus_per_gpu is not None and def_cpus_per_gpu > 0
                else self.default_cpus_per_gpu
            )
            est_cpus = cpus if cpus is not None else max(1, cpg * gpu_count)
            if mem_gb is not None:
                return est_cpus, float(mem_gb)
            mpg = (
                float(def_mem_gb_per_gpu)
                if def_mem_gb_per_gpu is not None and def_mem_gb_per_gpu > 0
                else float(self.default_mem_gb_per_gpu)
            )
            raw_mem = mpg * gpu_count
        est_mem_gb = round(raw_mem, 6) if raw_mem >= 1e-6 else float(raw_mem)
        return est_cpus, est_mem_gb


class UserIdentityConfig(BaseModel):
    """Canonical human Job Owner mapped to per-node local Linux usernames."""

    user_id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    aliases: Dict[str, str] = Field(
        default_factory=dict,
        description="Mapping of node_id -> local Linux username on that workstation.",
    )
    is_admin: bool = False
    wecom_user_id: Optional[str] = None
    wxpusher_uid: Optional[str] = None
    email: Optional[str] = None


class StorageConfig(BaseModel):
    """Operational persistence configuration (never a Slurm scheduling ledger)."""

    sqlite_path: Optional[str] = None


class NotificationChannelsConfig(BaseModel):
    """Optional 1-to-1 private notification channel configuration."""

    wecom_corp_id: Optional[str] = None
    wecom_agent_id: Optional[str] = None
    wecom_secret_env: Optional[str] = None
    wxpusher_app_token_env: Optional[str] = None
    smtp_host: Optional[str] = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_from: Optional[str] = None
    public_base_url: Optional[str] = None


class WeChatClawBotConfig(BaseModel):
    """Optional outbound WeChat ClawBot (iLink HTTPS long-polling) settings.

    Per-user bot tokens and iLink user IDs are never stored in YAML; they live
    exclusively in protected SQLite operational state.
    """

    enabled: bool = False
    base_url: str = Field(default="https://ilinkai.weixin.qq.com", min_length=1)
    poll_timeout_seconds: int = Field(default=35, ge=1, le=120)
    context_window_seconds: int = Field(default=3600, ge=60, le=604800)


class HelperConfig(BaseModel):
    """Top-level configuration for the Thin Helper Layer."""

    topology: Literal["route1", "route2"] = "route2"
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    nodes: List[NodeConfig] = Field(min_length=1)
    users: List[UserIdentityConfig] = Field(default_factory=list)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    notifications: NotificationChannelsConfig = Field(
        default_factory=NotificationChannelsConfig
    )
    wechat_clawbot: WeChatClawBotConfig = Field(default_factory=WeChatClawBotConfig)
    helper_hmac_secret_env: Optional[str] = None

    @model_validator(mode="after")
    def _validate_unique_ids(self) -> "HelperConfig":
        node_ids = [node.node_id for node in self.nodes]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("Duplicate node_id entries in HelperConfig.nodes")
        user_ids = [user.user_id for user in self.users]
        if len(user_ids) != len(set(user_ids)):
            raise ValueError("Duplicate user_id entries in HelperConfig.users")
        aliases = [(node_id, login) for user in self.users for node_id, login in user.aliases.items()]
        if len(aliases) != len(set(aliases)):
            raise ValueError("Duplicate workstation-local username mapping")
        if any(node_id not in node_ids for node_id, _ in aliases):
            raise ValueError("Unknown workstation in username mapping")
        if any(user_id.startswith("local:") for user_id in user_ids):
            raise ValueError("Canonical user IDs cannot use the local: namespace")
        return self

    def get_node(self, node_id: str) -> NodeConfig | None:
        for node in self.nodes:
            if node.node_id == node_id:
                return node
        return None


def load_config(path: str | Path) -> HelperConfig:
    """Load and validate a HelperConfig YAML file."""
    config_path = Path(path)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping in {config_path}")
    return HelperConfig.model_validate(raw)
