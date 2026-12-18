"""Application builders (`--demo` and `--config`) for the Thin Helper Layer.

Run demo with:
    uv run uvicorn labrack.main:app --reload --port 8000
Or production config with:
    LABRACK_CONFIG=/etc/labrack/fleet.yaml uv run uvicorn labrack.main:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence

from fastapi import FastAPI

from labrack.adapters import (
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    IdentityVerifierAdapter,
    InMemoryPrivateNotifier,
    PrivateNotifier,
    Route2IdentityVerifier,
    Route2PrivateNotifier,
    Route2SlurmAdapter,
    Route2TelemetryAdapter,
    SlurmAdapter,
    TelemetryAdapter,
)
from labrack.adapters.ilink_clawbot import ILinkClawBotTransport
from labrack.api import create_app
from labrack.config import HelperConfig, load_config
from labrack.logging_setup import ensure_logging_configured
from labrack.models import (
    EnforceableResourceLimit,
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
)
from labrack.services.fleet import FleetService
from labrack.store import OperationalStore

ClockFn = Callable[[], datetime]
logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EXAMPLE_CONFIG = Path(__file__).with_name("fleet.example.yaml")
if not _EXAMPLE_CONFIG.is_file():
    _EXAMPLE_CONFIG = _REPO_ROOT / "config" / "fleet.example.yaml"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _validate_route2_secrets(config: HelperConfig) -> None:
    """Fail-closed validation of required Route-2 secrets in environment."""
    if config.topology != "route2":
        return

    if not config.helper_hmac_secret_env:
        raise RuntimeError(
            "Fail-closed startup abort: helper_hmac_secret_env must be set when topology='route2'"
        )
    if not os.environ.get(config.helper_hmac_secret_env, "").strip():
        raise RuntimeError(
            f"Fail-closed startup abort: environment variable '{config.helper_hmac_secret_env}' "
            "for helper_hmac_secret_env is unset or empty"
        )

    for node in config.nodes:
        if node.agent_url and not node.agent_token_env:
            raise RuntimeError(
                f"Fail-closed startup abort: node '{node.node_id}' configures agent_url "
                "without agent_token_env"
            )
        if node.agent_token_env and not os.environ.get(node.agent_token_env, "").strip():
            raise RuntimeError(
                f"Fail-closed startup abort: environment variable '{node.agent_token_env}' "
                f"for node '{node.node_id}' is unset or empty"
            )


def run_background_tick(app: FastAPI) -> Dict[str, bool]:
    """Execute one exception-isolated background maintenance tick."""
    tick_start = time.monotonic()
    outcomes: Dict[str, bool] = {}
    failed_steps: list[str] = []

    leases = getattr(app.state, "lease_service", None)
    for step_name, fn in (
        *([("leases", leases.tick)] if leases else []),
        ("fairshare", lambda: app.state.fairshare_service.record_slice()),
        ("nice_reconciler", lambda: app.state.nice_reconciler.reconcile_all()),
        ("patrol", lambda: app.state.patrol_service.run_tick()),
        ("swaps_expiry", lambda: app.state.swap_service.expire_stale_swaps()),
    ):
        step_start = time.monotonic()
        try:
            fn()
            outcomes[step_name] = True
        except Exception as exc:  # noqa: BLE001 - isolated per step
            elapsed_ms = (time.monotonic() - step_start) * 1000.0
            logger.warning(
                "Background tick step '%s' failed after %.1fms: %s",
                step_name,
                elapsed_ms,
                exc,
            )
            outcomes[step_name] = False
            failed_steps.append(step_name)

    total_ms = (time.monotonic() - tick_start) * 1000.0
    if failed_steps:
        logger.warning(
            "Background tick completed with failures in %.1fms (failed=%s)",
            total_ms,
            ",".join(failed_steps),
        )
    else:
        logger.info(
            "Background tick completed in %.1fms (steps=%d)",
            total_ms,
            len(outcomes),
        )

    return outcomes


def build_app_from_config(
    config_path: str | Path,
    *,
    slurm: Optional[SlurmAdapter] = None,
    telemetry: Optional[TelemetryAdapter] = None,
    notifier: Optional[PrivateNotifier] = None,
    identity_verifier: Optional[IdentityVerifierAdapter] = None,
    store: Optional[OperationalStore] = None,
    clock: Optional[ClockFn] = None,
    static_dir: Optional[Path] = _REPO_ROOT / "frontend" / "dist",
    enable_background_loop: bool = True,
    tick_interval_seconds: Optional[float] = None,
    cors_origins: Sequence[str] = (),
    wechat_transport: Optional[ILinkClawBotTransport] = None,
) -> FastAPI:
    """Build a production FastAPI app from a HelperConfig YAML file."""
    ensure_logging_configured()
    config = load_config(config_path)
    _validate_route2_secrets(config)
    logger.info(
        "LabRack helper starting (topology=%s, nodes=%d: %s)",
        config.topology,
        len(config.nodes),
        ", ".join(n.node_id for n in config.nodes),
    )

    resolved_clock = clock or _utc_now
    owns_store = store is None
    resolved_store = store or OperationalStore(
        config.storage.sqlite_path, clock=resolved_clock
    )
    resolved_slurm = slurm or Route2SlurmAdapter(config, clock=resolved_clock)
    resolved_telemetry = telemetry or Route2TelemetryAdapter(config)
    resolved_verifier = identity_verifier or Route2IdentityVerifier(
        config, store=resolved_store, clock=resolved_clock
    )
    resolved_notifier = notifier or Route2PrivateNotifier(
        config, store=resolved_store
    )

    app = create_app(
        config=config,
        slurm=resolved_slurm,
        telemetry=resolved_telemetry,
        notifier=resolved_notifier,
        clock=resolved_clock,
        cors_origins=cors_origins,
        static_dir=static_dir,
        store=resolved_store,
        identity_verifier=resolved_verifier,
        wechat_transport=wechat_transport,
    )

    interval = float(
        tick_interval_seconds
        if tick_interval_seconds is not None
        else config.policy.fairshare_sync_interval_seconds
    )

    @asynccontextmanager
    async def lifespan(target_app: FastAPI):
        stop_event = asyncio.Event()
        worker_task: Optional[asyncio.Task[None]] = None
        wechat_task: Optional[asyncio.Task[None]] = None

        async def _background_worker() -> None:
            while not stop_event.is_set():
                await asyncio.to_thread(run_background_tick, target_app)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    continue

        if enable_background_loop:
            worker_task = asyncio.create_task(_background_worker())
            if config.wechat_clawbot.enabled:
                wechat_task = asyncio.create_task(
                    target_app.state.wechat_clawbot_service.run_forever(stop_event)
                )

        try:
            yield
        finally:
            stop_event.set()
            for task in (worker_task, wechat_task):
                if task is not None:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            if owns_store:
                resolved_store.close()
            for adapter in (resolved_slurm, resolved_telemetry, resolved_notifier):
                close_fn = getattr(adapter, "close", None)
                if callable(close_fn):
                    close_fn()
            wc_transport = getattr(target_app.state, "wechat_clawbot_transport", None)
            if wc_transport is not None and callable(getattr(wc_transport, "aclose", None)):
                await wc_transport.aclose()

    app.router.lifespan_context = lifespan
    return app


def build_demo_app():
    """Build a FastAPI app seeded with realistic 3-node / 9-GPU fake state."""
    ensure_logging_configured()
    config = load_config(_EXAMPLE_CONFIG)
    logger.info(
        "LabRack demo helper starting (nodes=%d: %s)",
        len(config.nodes),
        ", ".join(n.node_id for n in config.nodes),
    )
    now = datetime.now(timezone.utc)

    slurm = FakeSlurmAdapter(
        allow_all_paths=True,
        nodes=[
            RawSlurmNode(
                node_id="node-1",
                slurm_state="mixed",
                cpus_total=44,
                cpus_allocated=25,
                mem_total_gb=400,
                mem_allocated_gb=184,
                gpus_total=2,
                gpus_allocated=1,
                os_reserved_cpus=4,
                os_reserved_cpu_cores=list(range(44, 48)),
                os_reserved_mem_gb=51.0,
            ),
            RawSlurmNode(
                node_id="node-2",
                slurm_state="mixed",
                cpus_total=30,
                cpus_allocated=8,
                mem_total_gb=480,
                mem_allocated_gb=128,
                gpus_total=3,
                gpus_allocated=1,
                os_reserved_cpus=2,
                os_reserved_cpu_cores=[30, 31],
                os_reserved_mem_gb=35.0,
            ),
            RawSlurmNode(
                node_id="node-3",
                slurm_state="mixed",
                cpus_total=120,
                cpus_allocated=64,
                mem_total_gb=232,
                mem_allocated_gb=124,
                gpus_total=4,
                gpus_allocated=2,
                os_reserved_cpus=8,
                os_reserved_cpu_cores=list(range(120, 128)),
                os_reserved_mem_gb=25.0,
            ),
        ],
        jobs=[
            RawSlurmJob(
                job_id="1001",
                node_id="node-1",
                local_username="alice_w1",
                partition="main",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=1,
                allocated_gpu_indices=[0],
                allocated_cpu_cores=list(range(0, 17)),
                mem_observed_used_gb=96.2,
                enforced_limit=EnforceableResourceLimit(gpu_count=1, cpus=17, mem_gb=160),
                cpus=17,
                mem_gb=160,
                walltime_limit_minutes=720,
                elapsed_minutes=145,
                submitted_at=now - timedelta(hours=3),
                started_at=now - timedelta(minutes=145),
                command="python train_diffusion.py --secret-flag=demo",
                work_dir="/home/alice_w1/private_exp",
                stdout_path="/home/alice_w1/private_exp/slurm-1001.out",
            ),
            RawSlurmJob(
                job_id="1002",
                node_id="node-1",
                local_username="bob_w1",
                partition="cpu",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=0,
                allocated_gpu_indices=[],
                allocated_cpu_cores=list(range(17, 25)),
                mem_observed_used_gb=11.8,
                enforced_limit=EnforceableResourceLimit(gpu_count=0, cpus=8, mem_gb=24),
                cpus=8,
                mem_gb=24,
                walltime_limit_minutes=240,
                elapsed_minutes=42,
                submitted_at=now - timedelta(minutes=50),
                started_at=now - timedelta(minutes=42),
                command="python preprocess_dataset.py --workers 8",
                work_dir="/home/bob_w1/data_prep",
            ),
            RawSlurmJob(
                job_id="2001",
                node_id="node-2",
                local_username="alicex",
                partition="main",
                qos="dev",
                raw_state="RUNNING",
                gpu_count=1,
                allocated_gpu_indices=[0],
                allocated_cpu_cores=list(range(0, 8)),
                mem_observed_used_gb=42.0,
                enforced_limit=EnforceableResourceLimit(gpu_count=1, cpus=8, mem_gb=128),
                cpus=8,
                mem_gb=128,
                walltime_limit_minutes=60,
                elapsed_minutes=18,
                submitted_at=now - timedelta(minutes=20),
                started_at=now - timedelta(minutes=18),
            ),
            RawSlurmJob(
                job_id="3001",
                node_id="node-3",
                local_username="bob",
                partition="main",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=2,
                allocated_gpu_indices=[0, 1],
                allocated_cpu_cores=list(range(0, 48)),
                mem_observed_used_gb=74.5,
                enforced_limit=EnforceableResourceLimit(gpu_count=2, cpus=48, mem_gb=92),
                cpus=48,
                mem_gb=92,
                walltime_limit_minutes=1440,
                elapsed_minutes=320,
                submitted_at=now - timedelta(hours=6),
                started_at=now - timedelta(minutes=320),
                command="python train_v2.py --resume",
                work_dir="/home/bob/exp_v2",
                stdout_path="/home/bob/exp_v2/slurm-3001.out",
            ),
            RawSlurmJob(
                job_id="3002",
                node_id="node-3",
                local_username="carol_c",
                partition="main",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=2,
                cpus=48,
                mem_gb=92,
                walltime_limit_minutes=720,
                submitted_at=now - timedelta(minutes=40),
                estimated_start_at=now + timedelta(minutes=45),
                priority=1200,
            ),
            RawSlurmJob(
                job_id="3003",
                node_id="node-3",
                local_username="alice",
                partition="main",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Priority",
                gpu_count=1,
                cpus=24,
                mem_gb=46,
                walltime_limit_minutes=480,
                submitted_at=now - timedelta(minutes=25),
                estimated_start_at=None,
                priority=1050,
                swap_consent_tag="Swapped with Carol's consent",
            ),
            RawSlurmJob(
                job_id="3004",
                node_id="node-3",
                local_username="carol_c",
                partition="cpu",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=0,
                allocated_gpu_indices=[],
                allocated_cpu_cores=list(range(48, 64)),
                mem_observed_used_gb=18.4,
                enforced_limit=EnforceableResourceLimit(gpu_count=0, cpus=16, mem_gb=32),
                cpus=16,
                mem_gb=32,
                walltime_limit_minutes=360,
                elapsed_minutes=55,
                submitted_at=now - timedelta(hours=1),
                started_at=now - timedelta(minutes=55),
                command="python tokenize_corpus.py --procs 16",
                work_dir="/home/carol_c/corpus_prep",
            ),
            RawSlurmJob(
                job_id="3005",
                node_id="node-3",
                local_username="bob",
                partition="cpu",
                qos="normal",
                raw_state="PENDING",
                raw_reason="QOSGrpCpuLimit",
                gpu_count=0,
                cpus=16,
                mem_gb=32,
                walltime_limit_minutes=180,
                submitted_at=now - timedelta(minutes=12),
                estimated_start_at=now + timedelta(minutes=30),
                priority=1020,
            ),
        ],
    )

    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-1",
                sampled_at=now - timedelta(seconds=8),
                cpu_observed_pct=42.5,
                mem_observed_used_gb=138.0,
                mem_total_gb=451.0,
                gpus=[
                    RawGpuTelemetry(
                        index=0,
                        model="RTX 4090",
                        compute_utilization_pct=94.0,
                        memory_controller_pct=71.0,
                        vram_used_gb=19.4,
                        vram_total_gb=24.0,
                        power_watts=395.0,
                        power_limit_watts=450.0,
                        temperature_c=71,
                        active_pids=[12345],
                    ),
                    RawGpuTelemetry(
                        index=1,
                        model="RTX 4090",
                        compute_utilization_pct=0.0,
                        memory_controller_pct=0.0,
                        vram_used_gb=0.2,
                        vram_total_gb=24.0,
                        power_watts=22.0,
                        power_limit_watts=450.0,
                        temperature_c=34,
                    ),
                ],
            ),
            RawNodeTelemetry(
                node_id="node-2",
                sampled_at=now - timedelta(seconds=12),
                cpu_observed_pct=28.0,
                mem_observed_used_gb=96.0,
                mem_total_gb=515.0,
                gpus=[
                    RawGpuTelemetry(
                        index=0,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=62.0,
                        memory_controller_pct=45.0,
                        vram_used_gb=21.0,
                        vram_total_gb=48.0,
                        power_watts=210.0,
                        power_limit_watts=300.0,
                        temperature_c=63,
                        active_pids=[22334],
                    ),
                    RawGpuTelemetry(
                        index=1,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=48.0,
                        memory_controller_pct=30.0,
                        vram_used_gb=16.5,
                        vram_total_gb=48.0,
                        power_watts=165.0,
                        power_limit_watts=300.0,
                        temperature_c=58,
                        active_pids=[99881],
                        unmanaged_pids=[99881],
                    ),
                    RawGpuTelemetry(
                        index=2,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=0.0,
                        memory_controller_pct=0.0,
                        vram_used_gb=0.1,
                        vram_total_gb=48.0,
                        power_watts=24.0,
                        power_limit_watts=300.0,
                        temperature_c=33,
                    ),
                ],
            ),
            RawNodeTelemetry(
                node_id="node-3",
                sampled_at=now - timedelta(seconds=5),
                cpu_observed_pct=51.0,
                mem_observed_used_gb=112.0,
                mem_total_gb=257.0,
                gpus=[
                    RawGpuTelemetry(
                        index=0,
                        model="RTX 6000D",
                        compute_utilization_pct=96.0,
                        memory_controller_pct=82.0,
                        vram_used_gb=68.5,
                        vram_total_gb=86.0,
                        power_watts=510.0,
                        power_limit_watts=600.0,
                        temperature_c=74,
                        active_pids=[33101],
                    ),
                    RawGpuTelemetry(
                        index=1,
                        model="RTX 6000D",
                        compute_utilization_pct=1.0,
                        memory_controller_pct=1.0,
                        vram_used_gb=42.0,
                        vram_total_gb=86.0,
                        power_watts=48.0,
                        power_limit_watts=600.0,
                        temperature_c=41,
                        active_pids=[33102],
                        suspected_low_compute_minutes=45,
                    ),
                    RawGpuTelemetry(
                        index=2,
                        model="RTX 6000D",
                        compute_utilization_pct=0.0,
                        memory_controller_pct=0.0,
                        vram_used_gb=0.2,
                        vram_total_gb=86.0,
                        power_watts=35.0,
                        power_limit_watts=600.0,
                        temperature_c=35,
                    ),
                    RawGpuTelemetry(
                        index=3,
                        model="RTX 6000D",
                        compute_utilization_pct=0.0,
                        memory_controller_pct=0.0,
                        vram_used_gb=0.2,
                        vram_total_gb=86.0,
                        power_watts=34.0,
                        power_limit_watts=600.0,
                        temperature_c=34,
                    ),
                ],
            ),
        ]
    )

    stale_services = {}
    for node in config.nodes:
        snapshots = [telemetry.get_node_telemetry(n.node_id) for n in config.nodes]
        for snapshot in snapshots:
            if snapshot.node_id == node.node_id:
                snapshot.sampled_at = now - timedelta(seconds=config.policy.telemetry_staleness_seconds + 1)
        stale_services[node.node_id] = FleetService(
            config, slurm, FakeTelemetryAdapter(snapshots), clock=lambda: now
        )

    notifier = InMemoryPrivateNotifier()
    return create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=notifier,
        static_dir=_REPO_ROOT / "frontend" / "dist",
        demo_stale_services=stale_services,
        clock=lambda: now,
        cors_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    )


_ENV_CONFIG_PATH = (
    os.environ.get("LABRACK_CONFIG", "").strip()
    or os.environ.get("LAB_HELPER_CONFIG", "").strip()
)
app = build_app_from_config(_ENV_CONFIG_PATH) if _ENV_CONFIG_PATH else build_demo_app()
