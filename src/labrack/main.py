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
    RawAccountingJob,
    RawGpuTelemetry,
    RawMaintenanceWindow,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
)
from labrack.services.fleet import FleetService
from labrack.store import JobGpuMetricsRecord, OperationalStore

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
    demo_store = OperationalStore(None, clock=lambda: now)
    _seed_demo_admin_usage(slurm=slurm, store=demo_store, now=now)
    _seed_demo_maintenance_windows(slurm=slurm, store=demo_store, now=now)
    return create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=notifier,
        store=demo_store,
        static_dir=_REPO_ROOT / "frontend" / "dist",
        demo_stale_services=stale_services,
        clock=lambda: now,
        cors_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    )


def _seed_demo_admin_usage(
    *,
    slurm: FakeSlurmAdapter,
    store: OperationalStore,
    now: datetime,
) -> None:
    """Seed realistic batch accounting + job_gpu_metrics fixtures for --demo.

    Covers all four visual grades (red, amber, green, gray), GPU + CPU-only
    batch jobs, pre-rollout null GPU metrics, and excluded interactive sessions.
    """
    demo_acct_jobs = [
        # ---- Alice (GREEN): high GPU util, low over-request, GPU + CPU + 1 pre-rollout null ----
        RawAccountingJob(
            node_id="node-3",
            job_id="9101",
            local_username="alice",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=2,
            cpus_allocated=32,
            timelimit_minutes=720,
            elapsed_seconds=36000,  # 10h / 12h (83.3%)
            total_cpu_seconds=748800.0,  # ~65% CPU util (20.8 effective cores)
            max_rss_gb=64.2,
            submit_line="sbatch --gpus=2 --time=12:00:00 scripts/train_vit_large.sh",
            started_at=now - timedelta(days=2, hours=12),
            ended_at=now - timedelta(days=2, hours=2),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-1",
            job_id="9102",
            local_username="alice_w1",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=16,
            timelimit_minutes=480,
            elapsed_seconds=21600,  # 6h / 8h (75.0%)
            total_cpu_seconds=207360.0,  # 60% CPU util
            max_rss_gb=28.4,
            submit_line="sbatch --gpus=1 --time=08:00:00 scripts/eval_checkpoint.sh",
            started_at=now - timedelta(days=5, hours=8),
            ended_at=now - timedelta(days=5, hours=2),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-2",
            job_id="9103",
            local_username="alicex",
            partition="cpu",
            qos="normal",
            state="COMPLETED",
            gpu_count=0,
            cpus_allocated=12,
            timelimit_minutes=240,
            elapsed_seconds=10800,  # 3h / 4h (75.0%)
            total_cpu_seconds=97200.0,  # 75% CPU util
            max_rss_gb=19.6,
            submit_line="sbatch --partition=cpu --cpus-per-task=12 --time=04:00:00 scripts/build_shards.sh",
            started_at=now - timedelta(days=3, hours=5),
            ended_at=now - timedelta(days=3, hours=2),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-3",
            job_id="9104",
            local_username="alice",
            partition="main",
            qos="long",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=24,
            timelimit_minutes=2880,
            elapsed_seconds=64800,  # 18h / 48h (37.5%, not severe over-req)
            total_cpu_seconds=870912.0,  # 56% CPU util
            max_rss_gb=41.5,
            submit_line="sbatch --qos=long --gpus=1 --time=2-00:00:00 scripts/pre_rollout_ablation.sh",
            started_at=now - timedelta(days=11, hours=20),
            ended_at=now - timedelta(days=11, hours=2),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-3",
            job_id="9105",
            local_username="alice",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=24,
            timelimit_minutes=4320,  # 72h
            elapsed_seconds=1080,  # 18m (0.4% fill -> severe over-request for self-reflection)
            total_cpu_seconds=9072.0,  # 35.0% CPU util (8.4 effective cores)
            max_rss_gb=18.2,
            submit_line="sbatch --gpus=1 --time=3-00:00:00 scripts/quick_probe.sh",
            started_at=now - timedelta(days=10, hours=3),
            ended_at=now - timedelta(days=10, hours=2, minutes=42),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-1",
            job_id="9106",
            local_username="alice_w1",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=16,
            timelimit_minutes=360,
            elapsed_seconds=18000,  # 5h / 6h (83.3%)
            total_cpu_seconds=178560.0,  # 62.0% CPU util
            max_rss_gb=24.6,
            submit_line="sbatch --gpus=1 --time=06:00:00 scripts/distill_epoch.sh",
            started_at=now - timedelta(days=9, hours=7),
            ended_at=now - timedelta(days=9, hours=2),
            has_batch_step=True,
        ),
        # ---- Bob (RED): low GPU util (<20%) AND severe over-request rate (>=50%) ----
        RawAccountingJob(
            node_id="node-3",
            job_id="9201",
            local_username="bob",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=2,
            cpus_allocated=32,
            timelimit_minutes=4320,  # 72h
            elapsed_seconds=1080,  # 18m (0.4% fill -> severe over-request)
            total_cpu_seconds=3456.0,  # 10% CPU util
            max_rss_gb=11.4,
            submit_line="sbatch --gpus=2 --time=3-00:00:00 --wrap='python debug_loader.py --epochs 1'",
            started_at=now - timedelta(days=1, hours=6),
            ended_at=now - timedelta(days=1, hours=5, minutes=42),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-2",
            job_id="9202",
            local_username="bob_lab",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=8,
            timelimit_minutes=2880,  # 48h
            elapsed_seconds=1800,  # 30m (1.0% fill -> severe over-request)
            total_cpu_seconds=2160.0,  # 15% CPU util
            max_rss_gb=6.8,
            submit_line="sbatch --gpus=1 --time=2-00:00:00 --wrap='sleep 1800'",
            started_at=now - timedelta(days=3, hours=9),
            ended_at=now - timedelta(days=3, hours=8, minutes=30),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-1",
            job_id="9203",
            local_username="bob",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=16,
            timelimit_minutes=4320,  # 72h
            elapsed_seconds=3600,  # 60m (1.4% fill -> severe over-request)
            total_cpu_seconds=11520.0,  # 20% CPU util
            max_rss_gb=9.2,
            submit_line="sbatch --gpus=1 --time=3-00:00:00 experiments/quick_smoke.sh",
            started_at=now - timedelta(days=4, hours=4),
            ended_at=now - timedelta(days=4, hours=3),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-1",
            job_id="9204",
            local_username="bob",
            partition="cpu",
            qos="normal",
            state="COMPLETED",
            gpu_count=0,
            cpus_allocated=8,
            timelimit_minutes=240,
            elapsed_seconds=7200,  # 2h / 4h (50%)
            total_cpu_seconds=17280.0,  # 30% CPU util
            max_rss_gb=4.5,
            submit_line="sbatch --partition=cpu --cpus-per-task=8 --time=04:00:00 scripts/prep.sh",
            started_at=now - timedelta(days=6, hours=3),
            ended_at=now - timedelta(days=6, hours=1),
            has_batch_step=True,
        ),
        # ---- Carol (AMBER): watch GPU util (20-50%) + 1/3 severe over-request (33.3%) ----
        RawAccountingJob(
            node_id="node-3",
            job_id="9301",
            local_username="carol_c",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=24,
            timelimit_minutes=4320,  # 72h
            elapsed_seconds=10800,  # 3h (4.2% fill -> severe over-request)
            total_cpu_seconds=116640.0,  # 45% CPU util
            max_rss_gb=31.0,
            submit_line="sbatch --gpus=1 --time=3-00:00:00 scripts/sweep_lr.sh",
            started_at=now - timedelta(days=2, hours=15),
            ended_at=now - timedelta(days=2, hours=12),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-2",
            job_id="9302",
            local_username="carol",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=10,
            timelimit_minutes=720,
            elapsed_seconds=21600,  # 6h / 12h (50.0%)
            total_cpu_seconds=97200.0,  # 45% CPU util
            max_rss_gb=22.5,
            submit_line="sbatch --gpus=1 --time=12:00:00 scripts/finetune_lora.sh",
            started_at=now - timedelta(days=4, hours=10),
            ended_at=now - timedelta(days=4, hours=4),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-1",
            job_id="9303",
            local_username="carol",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=16,
            timelimit_minutes=480,
            elapsed_seconds=14400,  # 4h / 8h (50.0%, pre-rollout: no job_gpu_metrics)
            total_cpu_seconds=110592.0,  # 48% CPU util
            max_rss_gb=18.0,
            submit_line="sbatch --gpus=1 --time=08:00:00 scripts/legacy_eval.sh",
            started_at=now - timedelta(days=12, hours=6),
            ended_at=now - timedelta(days=12, hours=2),
            has_batch_step=True,
        ),
        # ---- Dave (GRAY): < 3 qualifying batch jobs (insufficient_sample) ----
        RawAccountingJob(
            node_id="node-3",
            job_id="9401",
            local_username="dave",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=16,
            timelimit_minutes=360,
            elapsed_seconds=10800,  # 3h / 6h (50.0%)
            total_cpu_seconds=95040.0,  # 55% CPU util
            max_rss_gb=16.0,
            submit_line="sbatch --gpus=1 --time=06:00:00 scripts/baseline.sh",
            started_at=now - timedelta(days=1, hours=10),
            ended_at=now - timedelta(days=1, hours=7),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-3",
            job_id="9402",
            local_username="dave",
            partition="cpu",
            qos="normal",
            state="COMPLETED",
            gpu_count=0,
            cpus_allocated=8,
            timelimit_minutes=120,
            elapsed_seconds=3600,  # 1h / 2h (50.0%)
            total_cpu_seconds=17280.0,  # 60% CPU util
            max_rss_gb=5.2,
            submit_line="sbatch --partition=cpu --cpus-per-task=8 --time=02:00:00 scripts/tokenize.sh",
            started_at=now - timedelta(days=2, hours=4),
            ended_at=now - timedelta(days=2, hours=3),
            has_batch_step=True,
        ),
        # ---- Excluded interactive lease & dev srun (must never appear in metrics) ----
        RawAccountingJob(
            node_id="node-2",
            job_id="9501",
            local_username="bob_lab",
            partition="main",
            qos="normal",
            state="COMPLETED",
            job_name="labrack-interactive",
            comment="labrack:lease:lease-demo-1",
            gpu_count=1,
            cpus_allocated=8,
            timelimit_minutes=120,
            elapsed_seconds=3600,
            submit_line="sbatch --comment=labrack:lease:lease-demo-1",
            started_at=now - timedelta(days=1, hours=3),
            ended_at=now - timedelta(days=1, hours=2),
            is_interactive=True,
        ),
        RawAccountingJob(
            node_id="node-1",
            job_id="9502",
            local_username="alice_w1",
            partition="main",
            qos="dev",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=8,
            timelimit_minutes=120,
            elapsed_seconds=900,
            submit_line="srun --qos=dev --gpus=1 --pty bash",
            started_at=now - timedelta(days=1, hours=2),
            ended_at=now - timedelta(days=1, hours=1, minutes=45),
            is_interactive=True,
        ),
    ]
    for acct in demo_acct_jobs:
        slurm.add_accounting_job(acct)

    # Seed job_gpu_metrics (intentionally omitting 9104 & 9303 to demonstrate pre-rollout null)
    demo_gpu_metrics = [
        JobGpuMetricsRecord(
            node_id="node-3",
            job_id="9101",
            sample_count=120,
            active_samples=114,
            util_sum=10560.0,  # 88.0%
            vram_sum_gb=7812.0,  # 65.1 / 86.0 GB (75.7%)
            vram_total_gb=86.0,
            power_sum_watts=57600.0,
            first_seen_at=now - timedelta(days=2, hours=12),
            last_seen_at=now - timedelta(days=2, hours=2),
        ),
        JobGpuMetricsRecord(
            node_id="node-1",
            job_id="9102",
            sample_count=80,
            active_samples=72,
            util_sum=6400.0,  # 80.0%
            vram_sum_gb=1440.0,  # 18.0 / 24.0 GB (75.0%)
            vram_total_gb=24.0,
            power_sum_watts=28000.0,
            first_seen_at=now - timedelta(days=5, hours=8),
            last_seen_at=now - timedelta(days=5, hours=2),
        ),
        JobGpuMetricsRecord(
            node_id="node-3",
            job_id="9105",
            sample_count=20,
            active_samples=17,
            util_sum=1530.0,  # 76.5%
            vram_sum_gb=912.0,  # 45.6 / 86.0 GB (53.0%)
            vram_total_gb=86.0,
            power_sum_watts=8400.0,
            first_seen_at=now - timedelta(days=10, hours=3),
            last_seen_at=now - timedelta(days=10, hours=2, minutes=42),
        ),
        JobGpuMetricsRecord(
            node_id="node-1",
            job_id="9106",
            sample_count=60,
            active_samples=54,
            util_sum=5040.0,  # 84.0%
            vram_sum_gb=1152.0,  # 19.2 / 24.0 GB (80.0%)
            vram_total_gb=24.0,
            power_sum_watts=22800.0,
            first_seen_at=now - timedelta(days=9, hours=7),
            last_seen_at=now - timedelta(days=9, hours=2),
        ),
        JobGpuMetricsRecord(
            node_id="node-3",
            job_id="9201",
            sample_count=20,
            active_samples=4,
            util_sum=280.0,  # 14.0%
            vram_sum_gb=240.0,  # 12.0 / 86.0 GB
            vram_total_gb=86.0,
            power_sum_watts=1600.0,
            first_seen_at=now - timedelta(days=1, hours=6),
            last_seen_at=now - timedelta(days=1, hours=5, minutes=42),
        ),
        JobGpuMetricsRecord(
            node_id="node-2",
            job_id="9202",
            sample_count=30,
            active_samples=1,
            util_sum=60.0,  # 2.0% (sleep)
            vram_sum_gb=15.0,  # 0.5 / 48.0 GB
            vram_total_gb=48.0,
            power_sum_watts=900.0,
            first_seen_at=now - timedelta(days=3, hours=9),
            last_seen_at=now - timedelta(days=3, hours=8, minutes=30),
        ),
        JobGpuMetricsRecord(
            node_id="node-1",
            job_id="9203",
            sample_count=40,
            active_samples=12,
            util_sum=680.0,  # 17.0%
            vram_sum_gb=320.0,  # 8.0 / 24.0 GB
            vram_total_gb=24.0,
            power_sum_watts=4800.0,
            first_seen_at=now - timedelta(days=4, hours=4),
            last_seen_at=now - timedelta(days=4, hours=3),
        ),
        JobGpuMetricsRecord(
            node_id="node-3",
            job_id="9301",
            sample_count=60,
            active_samples=33,
            util_sum=2160.0,  # 36.0% (watch)
            vram_sum_gb=2460.0,  # 41.0 / 86.0 GB
            vram_total_gb=86.0,
            power_sum_watts=16800.0,
            first_seen_at=now - timedelta(days=2, hours=15),
            last_seen_at=now - timedelta(days=2, hours=12),
        ),
        JobGpuMetricsRecord(
            node_id="node-2",
            job_id="9302",
            sample_count=80,
            active_samples=48,
            util_sum=3360.0,  # 42.0% (watch)
            vram_sum_gb=2080.0,  # 26.0 / 48.0 GB
            vram_total_gb=48.0,
            power_sum_watts=15200.0,
            first_seen_at=now - timedelta(days=4, hours=10),
            last_seen_at=now - timedelta(days=4, hours=4),
        ),
        JobGpuMetricsRecord(
            node_id="node-3",
            job_id="9401",
            sample_count=50,
            active_samples=44,
            util_sum=3900.0,  # 78.0%
            vram_sum_gb=2850.0,  # 57.0 / 86.0 GB
            vram_total_gb=86.0,
            power_sum_watts=21000.0,
            first_seen_at=now - timedelta(days=1, hours=10),
            last_seen_at=now - timedelta(days=1, hours=7),
        ),
    ]
    for rec in demo_gpu_metrics:
        store.upsert_job_gpu_metrics(rec)

    # Mirror Alice & Bob completed runs into FakeSlurmAdapter.completed_jobs so
    # GET /api/v1/my/history showcases normal GPU, severe over-request GPU, CPU-only,
    # pre-rollout null GPU, and interactive sessions in --demo mode.
    demo_completed_jobs = [
        RawSlurmJob(
            job_id="9101",
            node_id="node-3",
            local_username="alice",
            partition="main",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=2,
            cpus=32,
            mem_gb=92.0,
            walltime_limit_minutes=720,
            elapsed_minutes=600,
            submitted_at=now - timedelta(days=2, hours=12, minutes=5),
            started_at=now - timedelta(days=2, hours=12),
            work_dir="/home/alice/vit_large",
            script_path="/home/alice/vit_large/scripts/train_vit_large.sh",
            command="bash scripts/train_vit_large.sh",
        ),
        RawSlurmJob(
            job_id="9102",
            node_id="node-1",
            local_username="alice_w1",
            partition="main",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=16,
            mem_gb=160.0,
            walltime_limit_minutes=480,
            elapsed_minutes=360,
            submitted_at=now - timedelta(days=5, hours=8, minutes=3),
            started_at=now - timedelta(days=5, hours=8),
            work_dir="/home/alice_w1/evals",
            script_path="/home/alice_w1/evals/scripts/eval_checkpoint.sh",
            command="bash scripts/eval_checkpoint.sh",
        ),
        RawSlurmJob(
            job_id="9103",
            node_id="node-2",
            local_username="alicex",
            partition="cpu",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=0,
            cpus=12,
            mem_gb=48.0,
            walltime_limit_minutes=240,
            elapsed_minutes=180,
            submitted_at=now - timedelta(days=3, hours=5, minutes=2),
            started_at=now - timedelta(days=3, hours=5),
            work_dir="/home/alicex/data",
            script_path="/home/alicex/data/scripts/build_shards.sh",
            command="bash scripts/build_shards.sh",
        ),
        RawSlurmJob(
            job_id="9104",
            node_id="node-3",
            local_username="alice",
            partition="main",
            qos="long",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=24,
            mem_gb=46.0,
            walltime_limit_minutes=2880,
            elapsed_minutes=1080,
            submitted_at=now - timedelta(days=11, hours=20, minutes=10),
            started_at=now - timedelta(days=11, hours=20),
            work_dir="/home/alice/ablation",
            script_path="/home/alice/ablation/scripts/pre_rollout_ablation.sh",
            command="bash scripts/pre_rollout_ablation.sh",
        ),
        RawSlurmJob(
            job_id="9105",
            node_id="node-3",
            local_username="alice",
            partition="main",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=24,
            mem_gb=46.0,
            walltime_limit_minutes=4320,
            elapsed_minutes=18,
            submitted_at=now - timedelta(days=10, hours=3, minutes=5),
            started_at=now - timedelta(days=10, hours=3),
            work_dir="/home/alice/exp",
            script_path="/home/alice/exp/scripts/quick_probe.sh",
            command="bash scripts/quick_probe.sh",
        ),
        RawSlurmJob(
            job_id="9106",
            node_id="node-1",
            local_username="alice_w1",
            partition="main",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=16,
            mem_gb=160.0,
            walltime_limit_minutes=360,
            elapsed_minutes=300,
            submitted_at=now - timedelta(days=9, hours=7, minutes=2),
            started_at=now - timedelta(days=9, hours=7),
            work_dir="/home/alice_w1/distill",
            script_path="/home/alice_w1/distill/scripts/distill_epoch.sh",
            command="bash scripts/distill_epoch.sh",
        ),
        RawSlurmJob(
            job_id="9502",
            node_id="node-1",
            local_username="alice_w1",
            partition="main",
            qos="dev",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=8,
            mem_gb=64.0,
            walltime_limit_minutes=120,
            elapsed_minutes=15,
            submitted_at=now - timedelta(days=1, hours=2, minutes=1),
            started_at=now - timedelta(days=1, hours=2),
            work_dir="/home/alice_w1/debug",
            command="srun --qos=dev --gpus=1 --pty bash",
        ),
        RawSlurmJob(
            job_id="9201",
            node_id="node-3",
            local_username="bob",
            partition="main",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=2,
            cpus=32,
            mem_gb=92.0,
            walltime_limit_minutes=4320,
            elapsed_minutes=18,
            submitted_at=now - timedelta(days=1, hours=6, minutes=5),
            started_at=now - timedelta(days=1, hours=6),
            work_dir="/home/bob/loader",
            command="python debug_loader.py --epochs 1",
        ),
        RawSlurmJob(
            job_id="9202",
            node_id="node-2",
            local_username="bob_lab",
            partition="main",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=8,
            mem_gb=128.0,
            walltime_limit_minutes=2880,
            elapsed_minutes=30,
            submitted_at=now - timedelta(days=3, hours=9, minutes=2),
            started_at=now - timedelta(days=3, hours=9),
            work_dir="/home/bob_lab/bench",
            command="sleep 1800",
        ),
        RawSlurmJob(
            job_id="9203",
            node_id="node-1",
            local_username="bob",
            partition="main",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=16,
            mem_gb=160.0,
            walltime_limit_minutes=4320,
            elapsed_minutes=60,
            submitted_at=now - timedelta(days=4, hours=4, minutes=3),
            started_at=now - timedelta(days=4, hours=4),
            work_dir="/home/bob/experiments",
            script_path="/home/bob/experiments/quick_smoke.sh",
            command="bash experiments/quick_smoke.sh",
        ),
        RawSlurmJob(
            job_id="9204",
            node_id="node-1",
            local_username="bob",
            partition="cpu",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=0,
            cpus=8,
            mem_gb=32.0,
            walltime_limit_minutes=240,
            elapsed_minutes=120,
            submitted_at=now - timedelta(days=6, hours=3, minutes=2),
            started_at=now - timedelta(days=6, hours=3),
            work_dir="/home/bob/prep",
            script_path="/home/bob/prep/scripts/prep.sh",
            command="bash scripts/prep.sh",
        ),
        RawSlurmJob(
            lease_id="lease-demo-1",
            job_id="9501",
            node_id="node-2",
            local_username="bob_lab",
            partition="main",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=8,
            mem_gb=128.0,
            walltime_limit_minutes=120,
            elapsed_minutes=60,
            submitted_at=now - timedelta(days=1, hours=3, minutes=1),
            started_at=now - timedelta(days=1, hours=3),
            work_dir="/home/bob_lab",
            command="lab dev --gpus 1 --time 2h",
        ),
    ]
    for completed in demo_completed_jobs:
        slurm.add_completed_job(completed)


def _seed_demo_maintenance_windows(
    *,
    slurm: FakeSlurmAdapter,
    store: OperationalStore,
    now: datetime,
) -> None:
    """Pre-seed 1 upcoming LabRack-managed MAINT window on node-3 for --demo."""
    start_utc = (now + timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
    end_utc = start_utc + timedelta(minutes=120)
    reservation_name = f"labrack_maint_node3_{start_utc.strftime('%Y%m%d%H%M')}"
    reason = "C1/C2 Slurm cutover"
    slurm.add_maintenance_window(
        RawMaintenanceWindow(
            reservation_name=reservation_name,
            node_id="node-3",
            start_time=start_utc,
            end_time=end_utc,
            duration_minutes=120,
            state="INACTIVE",
            flags=["MAINT", "IGNORE_JOBS"],
            reason=reason,
            is_labrack_managed=True,
        )
    )
    store.append_audit_log(
        audit_id="aud_demo_maint_node3",
        actor_user_id="alice",
        action="node_maintenance_create",
        node_id="node-3",
        target_id=reservation_name,
        reason=reason,
        details={
            "reservation_name": reservation_name,
            "start_time": start_utc.isoformat(),
            "end_time": end_utc.isoformat(),
            "duration_minutes": 120,
            "flags": ["MAINT", "IGNORE_JOBS"],
        },
        created_at=now - timedelta(minutes=10),
    )


_ENV_CONFIG_PATH = (
    os.environ.get("LABRACK_CONFIG", "").strip()
    or os.environ.get("LAB_HELPER_CONFIG", "").strip()
)
app = build_app_from_config(_ENV_CONFIG_PATH) if _ENV_CONFIG_PATH else build_demo_app()
