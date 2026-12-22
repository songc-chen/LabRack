"""Seam 1 tests for Admin Resource Usage Observability & Governance Audit."""

from __future__ import annotations

import io
import json
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Any, List, Sequence

import pytest
from fastapi.testclient import TestClient

from labrack.adapters.fake_identity import FakeIdentityVerifierAdapter
from labrack.adapters.fake_notifier import InMemoryPrivateNotifier
from labrack.adapters.fake_slurm import FakeSlurmAdapter
from labrack.adapters.fake_telemetry import FakeTelemetryAdapter
from labrack.adapters.slurm_route2 import Route2SlurmAdapter, parse_sacct_usage_output
from labrack.api.app import create_app
from labrack.cli import main as cli_main
from labrack.client import LabApiClient
from labrack.config import HelperConfig, NodeConfig, PolicyConfig, UserIdentityConfig
from labrack.main import build_demo_app
from labrack.models import (
    OSIdentityAssertion,
    RawAccountingJob,
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
)
from labrack.node_agent import create_node_agent_app
from labrack.schemas.auth import TokenCreateRequest
from labrack.store import JobGpuMetricsRecord, OperationalStore


def _base_config(*, policy: PolicyConfig | None = None) -> HelperConfig:
    return HelperConfig(
        policy=policy or PolicyConfig(),
        nodes=[
            NodeConfig(
                node_id="node-1",
                display_name="Node 1 (2x RTX 4090)",
                gpu_model="RTX 4090",
                gpu_count=2,
                gpu_vram_gb=24,
                gpu_tdp_watts=450,
                allocatable_cpus=44,
                allocatable_mem_gb=400,
                total_cpus=48,
                total_mem_gb=451,
            ),
            NodeConfig(
                node_id="node-2",
                display_name="Node 2 (2x RTX 6000D)",
                gpu_model="RTX 6000D",
                gpu_count=2,
                gpu_vram_gb=86,
                gpu_tdp_watts=600,
                allocatable_cpus=64,
                allocatable_mem_gb=256,
                total_cpus=64,
                total_mem_gb=256,
            ),
        ],
        users=[
            UserIdentityConfig(
                user_id="alice",
                display_name="Alice",
                aliases={"node-1": "alice_w1", "node-2": "alice"},
                is_admin=True,
            ),
            UserIdentityConfig(
                user_id="bob",
                display_name="Bob",
                aliases={"node-1": "bob", "node-2": "bob"},
                is_admin=False,
            ),
            UserIdentityConfig(
                user_id="carol",
                display_name="Carol",
                aliases={"node-1": "carol", "node-2": "carol"},
                is_admin=False,
            ),
            UserIdentityConfig(
                user_id="dave",
                display_name="Dave",
                aliases={"node-1": "dave", "node-2": "dave"},
                is_admin=False,
            ),
        ],
    )


def _mint_token(app: Any, *, node_id: str, local_username: str, scope: str, now: datetime) -> str:
    nonce = f"nonce-{local_username}-{scope}-{now.timestamp()}"
    proof = FakeIdentityVerifierAdapter.make_proof(
        node_id=node_id,
        local_username=local_username,
        nonce=nonce,
        issued_at=now,
    )
    assertion = OSIdentityAssertion(
        node_id=node_id,
        local_username=local_username,
        issued_at=now,
        nonce=nonce,
        proof=proof,
        mechanism="fake",
    )
    res = app.state.auth_service.mint_bearer_token(
        TokenCreateRequest(scope=scope, label=f"test-{scope}", assertion=assertion)  # type: ignore[arg-type]
    )
    return res.token


# ---------------------------------------------------------------------------
# 1. Non-`-X` sacct parsing & Node Agent /slurm/sacct-usage
# ---------------------------------------------------------------------------


def test_parse_sacct_usage_non_x_steps_and_interactive_filtering() -> None:
    stdout = "\n".join(
        [
            # Batch GPU job: Slurm 23.11 parent has 00:00:00 TotalCPU & blank MaxRSS; .batch has real stats; SubmitLine has '|'
            "277|alice|main|normal|COMPLETED|billing=1,cpu=24,gres/gpu=1,mem=64G|24|3-00:00:00|1080|00:00:00||train.sh||2026-12-20T01:00:00Z|2026-12-20T01:18:00Z|sbatch --wrap=\"python train.py | tee run.log\"",
            "277.batch||||COMPLETED|cpu=24,mem=64G|24||1080|02:31:12|19084083K|batch||2026-12-20T01:00:00Z|2026-12-20T01:18:00Z|",
            "277.extern||||COMPLETED|cpu=24,mem=64G|24||1080|00:00:01|1024K|extern||2026-12-20T01:00:00Z|2026-12-20T01:18:00Z|",
            # Interactive lease job (comment + job_name)
            "278|bob|main|normal|COMPLETED|cpu=8,gres/gpu=1|8|02:00:00|3600|00:10:00||labrack-interactive|labrack:lease:lease-abc|2026-12-20T02:00:00Z|2026-12-20T03:00:00Z|sbatch --comment=labrack:lease:lease-abc",
            # dev QOS job
            "279|bob|main|dev|COMPLETED|cpu=8,gres/gpu=1|8|01:00:00|600|00:05:00||debug||2026-12-20T03:00:00Z|2026-12-20T03:10:00Z|sbatch debug.sh",
            # Native srun interactive job
            "280|carol|main|normal|COMPLETED|cpu=8,gres/gpu=1|8|01:00:00|900|00:04:00||bash||2026-12-20T04:00:00Z|2026-12-20T04:15:00Z|/usr/bin/srun --pty bash",
            "280.interactive||||COMPLETED|cpu=8|8||900|00:04:00|512M|interactive||2026-12-20T04:00:00Z|2026-12-20T04:15:00Z|",
            # Native salloc interactive job
            "281|carol|main|normal|COMPLETED|cpu=8,gres/gpu=1|8|01:00:00|900|00:02:00||sh||2026-12-20T05:00:00Z|2026-12-20T05:15:00Z|salloc --gpus=1",
        ]
    )
    jobs = parse_sacct_usage_output("node-2", stdout)
    by_id = {j.job_id: j for j in jobs}

    batch = by_id["277"]
    assert batch.is_interactive is False
    assert batch.has_batch_step is True
    assert batch.gpu_count == 1
    assert batch.cpus_allocated == 24
    assert batch.timelimit_minutes == 4320
    assert batch.elapsed_seconds == 1080
    # 02:31:12 = 9072.0s from .batch step (NOT zeroed by parent row!)
    assert batch.total_cpu_seconds == pytest.approx(9072.0)
    # 19084083K / (1024*1024) ~= 18.2 GB
    assert batch.max_rss_gb == pytest.approx(18.2, abs=0.1)
    assert batch.submit_line == 'sbatch --wrap="python train.py | tee run.log"'

    assert by_id["278"].is_interactive is True
    assert by_id["279"].is_interactive is True
    assert by_id["280"].is_interactive is True
    assert by_id["281"].is_interactive is True


def test_node_agent_sacct_usage_route_auth_and_non_x_argv() -> None:
    cfg = _base_config()
    captured_argvs: List[List[str]] = []

    def fake_runner(
        argv: Sequence[str], stdin_text: str | None, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        captured_argvs.append(list(argv))
        return subprocess.CompletedProcess(
            args=list(argv), returncode=0, stdout="", stderr=""
        )

    agent_app = create_node_agent_app(
        config=cfg,
        node_id="node-1",
        hmac_secret="test-hmac",
        agent_token="agent-secret-1",
        runner=fake_runner,
    )
    client = TestClient(agent_app)

    # Missing/wrong auth rejected
    r_unauth = client.post("/slurm/sacct-usage", json={"start_time": "2026-12-01T00:00:00"})
    assert r_unauth.status_code == 401
    r_wrong = client.post(
        "/slurm/sacct-usage",
        json={"start_time": "2026-12-01T00:00:00"},
        headers={"Authorization": "Bearer wrong"},
    )
    assert r_wrong.status_code == 403

    # Valid call without local_username uses -a and NEVER passes -X
    r_ok = client.post(
        "/slurm/sacct-usage",
        json={"start_time": "2026-12-01T00:00:00"},
        headers={"Authorization": "Bearer agent-secret-1"},
    )
    assert r_ok.status_code == 200
    assert "-X" not in captured_argvs[0]
    assert "-a" in captured_argvs[0]
    assert "-S" in captured_argvs[0]
    assert captured_argvs[0][captured_argvs[0].index("-S") + 1] == "2026-12-01T00:00:00"

    # Rejects malformed start_time
    r_bad = client.post(
        "/slurm/sacct-usage",
        json={"start_time": "2026-12-01; rm -rf /"},
        headers={"Authorization": "Bearer agent-secret-1"},
    )
    assert r_bad.status_code == 400


def test_route2_slurm_adapter_list_accounting_jobs_local_runner() -> None:
    cfg = _base_config()
    captured: List[List[str]] = []

    def local_runner(node_id: str, argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        captured.append(list(argv))
        out = (
            "501|alice_w1|main|normal|COMPLETED|cpu=16,gres/gpu=2|16|12:00:00|7200|00:00:00||run.sh||2026-12-20T00:00:00Z|2026-12-20T02:00:00Z|sbatch run.sh\n"
            "501.batch||||COMPLETED|cpu=16|16||7200|16:00:00|10485760K|batch||2026-12-20T00:00:00Z|2026-12-20T02:00:00Z|\n"
        )
        return subprocess.CompletedProcess(args=list(argv), returncode=0, stdout=out, stderr="")

    adapter = Route2SlurmAdapter(cfg, runner=local_runner)
    jobs = adapter.list_accounting_jobs(
        "node-1", since=datetime(2026, 12, 8, tzinfo=timezone.utc)
    )
    assert len(jobs) == 1
    assert jobs[0].job_id == "501"
    assert jobs[0].gpu_count == 2
    assert jobs[0].total_cpu_seconds == pytest.approx(16 * 3600.0)
    assert jobs[0].max_rss_gb == pytest.approx(10.0, abs=0.05)
    assert "-X" not in captured[0]
    assert "-a" in captured[0]


# ---------------------------------------------------------------------------
# 2. SQLite job_gpu_metrics accumulator & PatrolService multi-GPU averaging + 90d pruning
# ---------------------------------------------------------------------------


def test_patrol_service_accumulates_multi_gpu_metrics_and_prunes_90d() -> None:
    t0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    now_ref = [t0]
    cfg = _base_config()
    store = OperationalStore(None, clock=lambda: now_ref[0])

    # Pre-seed an old row (>90 days ago) and a recent row (89 days ago)
    store.upsert_job_gpu_metrics(
        JobGpuMetricsRecord(
            node_id="node-1",
            job_id="old-job",
            sample_count=10,
            active_samples=5,
            util_sum=500.0,
            vram_sum_gb=100.0,
            vram_total_gb=24.0,
            power_sum_watts=2000.0,
            first_seen_at=t0 - timedelta(days=95),
            last_seen_at=t0 - timedelta(days=91),
        )
    )
    store.upsert_job_gpu_metrics(
        JobGpuMetricsRecord(
            node_id="node-1",
            job_id="recent-job",
            sample_count=10,
            active_samples=5,
            util_sum=500.0,
            vram_sum_gb=100.0,
            vram_total_gb=24.0,
            power_sum_watts=2000.0,
            first_seen_at=t0 - timedelta(days=89),
            last_seen_at=t0 - timedelta(days=89),
        )
    )

    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(node_id="node-1", slurm_state="mixed", cpus_total=44, mem_total_gb=400, gpus_total=2, gpus_allocated=2),
            RawSlurmNode(node_id="node-2", slurm_state="idle", cpus_total=64, mem_total_gb=256, gpus_total=2, gpus_allocated=0),
        ],
        jobs=[
            RawSlurmJob(
                job_id="777",
                node_id="node-1",
                local_username="alice_w1",
                partition="main",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=2,
                allocated_gpu_indices=[0, 1],
                cpus=32,
                mem_gb=128,
                walltime_limit_minutes=720,
                elapsed_minutes=30,
                submitted_at=t0 - timedelta(minutes=35),
                started_at=t0 - timedelta(minutes=30),
            )
        ],
        clock=lambda: now_ref[0],
    )

    # Tick 1: GPU 0 = 80%, 16 GB, 300W; GPU 1 = 40%, 8 GB, 200W -> avg util 60%, avg vram 12 GB, active=True
    telemetry = FakeTelemetryAdapter(
        [
            RawNodeTelemetry(
                node_id="node-1",
                sampled_at=t0 - timedelta(seconds=2),
                mem_total_gb=451.0,
                gpus=[
                    RawGpuTelemetry(
                        index=0, model="RTX 4090", compute_utilization_pct=80.0,
                        memory_controller_pct=50.0, vram_used_gb=16.0, vram_total_gb=24.0,
                        power_watts=300.0, power_limit_watts=450.0,
                    ),
                    RawGpuTelemetry(
                        index=1, model="RTX 4090", compute_utilization_pct=40.0,
                        memory_controller_pct=20.0, vram_used_gb=8.0, vram_total_gb=24.0,
                        power_watts=200.0, power_limit_watts=450.0,
                    ),
                ],
            ),
            RawNodeTelemetry(
                node_id="node-2",
                sampled_at=t0 - timedelta(seconds=2),
                mem_total_gb=256.0,
                gpus=[
                    RawGpuTelemetry(
                        index=0, model="RTX 6000D", compute_utilization_pct=0.0,
                        memory_controller_pct=0.0, vram_used_gb=0.1, vram_total_gb=86.0,
                        power_watts=30.0, power_limit_watts=600.0,
                    ),
                    RawGpuTelemetry(
                        index=1, model="RTX 6000D", compute_utilization_pct=0.0,
                        memory_controller_pct=0.0, vram_used_gb=0.1, vram_total_gb=86.0,
                        power_watts=30.0, power_limit_watts=600.0,
                    ),
                ],
            ),
        ]
    )

    app = create_app(
        config=cfg,
        slurm=slurm,
        telemetry=telemetry,
        notifier=InMemoryPrivateNotifier(),
        store=store,
        clock=lambda: now_ref[0],
    )
    app.state.patrol_service.run_tick()

    # 90-day old row pruned, 89-day row retained
    assert store.get_job_gpu_metrics("node-1", "old-job") is None
    assert store.get_job_gpu_metrics("node-1", "recent-job") is not None

    rec1 = store.get_job_gpu_metrics("node-1", "777")
    assert rec1 is not None
    assert rec1.sample_count == 1
    assert rec1.active_samples == 1
    assert rec1.util_sum == pytest.approx(60.0)
    assert rec1.vram_sum_gb == pytest.approx(12.0)
    assert rec1.vram_total_gb == pytest.approx(24.0)
    assert rec1.power_sum_watts == pytest.approx(250.0)

    # Tick 2: both GPUs idle (util=2%, mem_ctrl=1%, power=50W <= 30% of 450W) -> active=False
    t1 = t0 + timedelta(minutes=1)
    now_ref[0] = t1
    telemetry.put_snapshot(
        RawNodeTelemetry(
            node_id="node-1",
            sampled_at=t1 - timedelta(seconds=2),
            mem_total_gb=451.0,
            gpus=[
                RawGpuTelemetry(
                    index=0, model="RTX 4090", compute_utilization_pct=2.0,
                    memory_controller_pct=1.0, vram_used_gb=12.0, vram_total_gb=24.0,
                    power_watts=50.0, power_limit_watts=450.0,
                ),
                RawGpuTelemetry(
                    index=1, model="RTX 4090", compute_utilization_pct=2.0,
                    memory_controller_pct=1.0, vram_used_gb=12.0, vram_total_gb=24.0,
                    power_watts=50.0, power_limit_watts=450.0,
                ),
            ],
        )
    )
    app.state.patrol_service.run_tick()

    rec2 = store.get_job_gpu_metrics("node-1", "777")
    assert rec2 is not None
    assert rec2.sample_count == 2
    assert rec2.active_samples == 1
    assert rec2.util_sum == pytest.approx(62.0)
    assert rec2.vram_sum_gb == pytest.approx(24.0)
    assert rec2.first_seen_at == t0
    assert rec2.last_seen_at == t1


# ---------------------------------------------------------------------------
# 3. Grading, pre-rollout null GPU metrics, RBAC 401/403, zero submit_line leak, fail-soft
# ---------------------------------------------------------------------------


def _build_usage_test_app(
    *,
    now: datetime,
    unreachable_nodes: Sequence[str] = (),
) -> tuple[Any, FakeSlurmAdapter, OperationalStore]:
    cfg = _base_config()
    store = OperationalStore(None, clock=lambda: now)

    acct_jobs = [
        # Alice: GREEN (3 jobs, avg GPU util 80%, 0% severe over-req, 1 pre-rollout null GPU job)
        RawAccountingJob(
            node_id="node-1", job_id="101", local_username="alice_w1", partition="main",
            qos="normal", state="COMPLETED", gpu_count=1, cpus_allocated=16,
            timelimit_minutes=720, elapsed_seconds=36000, total_cpu_seconds=345600.0,
            max_rss_gb=20.0, submit_line="sbatch secret_alice_train.sh",
            started_at=now - timedelta(days=2), ended_at=now - timedelta(days=2) + timedelta(hours=10),
        ),
        RawAccountingJob(
            node_id="node-2", job_id="102", local_username="alice", partition="main",
            qos="normal", state="COMPLETED", gpu_count=2, cpus_allocated=32,
            timelimit_minutes=720, elapsed_seconds=28800, total_cpu_seconds=552960.0,
            max_rss_gb=48.0, submit_line="sbatch secret_alice_pre_rollout.sh",
            started_at=now - timedelta(days=5), ended_at=now - timedelta(days=5) + timedelta(hours=8),
        ),
        RawAccountingJob(
            node_id="node-1", job_id="103", local_username="alice_w1", partition="cpu",
            qos="normal", state="COMPLETED", gpu_count=0, cpus_allocated=8,
            timelimit_minutes=240, elapsed_seconds=7200, total_cpu_seconds=43200.0,
            max_rss_gb=6.0, submit_line="sbatch secret_alice_cpu.sh",
            started_at=now - timedelta(days=1), ended_at=now - timedelta(days=1) + timedelta(hours=2),
        ),
        # Bob: RED (3 jobs, 2/3 severe over-request = 66.7%, avg GPU util 12%)
        RawAccountingJob(
            node_id="node-1", job_id="201", local_username="bob", partition="main",
            qos="normal", state="COMPLETED", gpu_count=1, cpus_allocated=16,
            timelimit_minutes=4320, elapsed_seconds=1200, total_cpu_seconds=1920.0,
            max_rss_gb=4.0, submit_line="sbatch --time=3-00:00:00 bob_sleep.sh",
            started_at=now - timedelta(days=1), ended_at=now - timedelta(days=1) + timedelta(minutes=20),
        ),
        RawAccountingJob(
            node_id="node-1", job_id="202", local_username="bob", partition="main",
            qos="normal", state="COMPLETED", gpu_count=1, cpus_allocated=16,
            timelimit_minutes=2880, elapsed_seconds=1800, total_cpu_seconds=2880.0,
            max_rss_gb=5.0, submit_line="sbatch --time=2-00:00:00 bob_quick.sh",
            started_at=now - timedelta(days=2), ended_at=now - timedelta(days=2) + timedelta(minutes=30),
        ),
        RawAccountingJob(
            node_id="node-1", job_id="203", local_username="bob", partition="main",
            qos="normal", state="COMPLETED", gpu_count=1, cpus_allocated=16,
            timelimit_minutes=240, elapsed_seconds=7200, total_cpu_seconds=17280.0,
            max_rss_gb=8.0, submit_line="sbatch bob_normal.sh",
            started_at=now - timedelta(days=3), ended_at=now - timedelta(days=3) + timedelta(hours=2),
        ),
        # Sub-minute crash for Bob (<60s -> excluded!)
        RawAccountingJob(
            node_id="node-1", job_id="204", local_username="bob", partition="main",
            qos="normal", state="FAILED", gpu_count=1, cpus_allocated=16,
            timelimit_minutes=4320, elapsed_seconds=30, total_cpu_seconds=10.0,
            submit_line="sbatch bob_crash.sh",
            started_at=now - timedelta(days=1), ended_at=now - timedelta(days=1) + timedelta(seconds=30),
        ),
        # Interactive lease for Bob (excluded!)
        RawAccountingJob(
            node_id="node-1", job_id="205", local_username="bob", partition="main",
            qos="normal", state="COMPLETED", job_name="labrack-interactive",
            comment="labrack:lease:lease-99", gpu_count=1, cpus_allocated=8,
            timelimit_minutes=120, elapsed_seconds=3600, submit_line="sbatch lease",
            started_at=now - timedelta(days=1), is_interactive=True,
        ),
        # Carol: AMBER (3 jobs, avg GPU util 35%, 1/3 severe over-request = 33.3%)
        RawAccountingJob(
            node_id="node-1", job_id="301", local_username="carol", partition="main",
            qos="normal", state="COMPLETED", gpu_count=1, cpus_allocated=16,
            timelimit_minutes=4320, elapsed_seconds=3600, total_cpu_seconds=28800.0,
            max_rss_gb=12.0, submit_line="sbatch carol_overreq.sh",
            started_at=now - timedelta(days=1), ended_at=now - timedelta(days=1) + timedelta(hours=1),
        ),
        RawAccountingJob(
            node_id="node-1", job_id="302", local_username="carol", partition="main",
            qos="normal", state="COMPLETED", gpu_count=1, cpus_allocated=16,
            timelimit_minutes=480, elapsed_seconds=14400, total_cpu_seconds=115200.0,
            max_rss_gb=14.0, submit_line="sbatch carol_ok1.sh",
            started_at=now - timedelta(days=2), ended_at=now - timedelta(days=2) + timedelta(hours=4),
        ),
        RawAccountingJob(
            node_id="node-1", job_id="303", local_username="carol", partition="main",
            qos="normal", state="COMPLETED", gpu_count=1, cpus_allocated=16,
            timelimit_minutes=480, elapsed_seconds=14400, total_cpu_seconds=115200.0,
            max_rss_gb=14.0, submit_line="sbatch carol_ok2.sh",
            started_at=now - timedelta(days=3), ended_at=now - timedelta(days=3) + timedelta(hours=4),
        ),
        # Dave: GRAY (<3 jobs -> insufficient_sample)
        RawAccountingJob(
            node_id="node-1", job_id="401", local_username="dave", partition="main",
            qos="normal", state="COMPLETED", gpu_count=1, cpus_allocated=16,
            timelimit_minutes=240, elapsed_seconds=3600, total_cpu_seconds=28800.0,
            max_rss_gb=9.0, submit_line="sbatch dave_1.sh",
            started_at=now - timedelta(days=1), ended_at=now - timedelta(days=1) + timedelta(hours=1),
        ),
    ]

    # Seed GPU metrics (intentionally omit Alice job 102 -> pre-rollout null)
    for rec in [
        JobGpuMetricsRecord("node-1", "101", 100, 92, 8000.0, 1800.0, 24.0, 35000.0, now - timedelta(days=2), now - timedelta(days=2)),
        JobGpuMetricsRecord("node-1", "201", 20, 2, 200.0, 120.0, 24.0, 1200.0, now - timedelta(days=1), now - timedelta(days=1)),
        JobGpuMetricsRecord("node-1", "202", 20, 2, 240.0, 120.0, 24.0, 1200.0, now - timedelta(days=2), now - timedelta(days=2)),
        JobGpuMetricsRecord("node-1", "203", 20, 4, 280.0, 160.0, 24.0, 1600.0, now - timedelta(days=3), now - timedelta(days=3)),
        JobGpuMetricsRecord("node-1", "301", 40, 20, 1400.0, 480.0, 24.0, 8000.0, now - timedelta(days=1), now - timedelta(days=1)),
        JobGpuMetricsRecord("node-1", "302", 40, 20, 1400.0, 480.0, 24.0, 8000.0, now - timedelta(days=2), now - timedelta(days=2)),
        JobGpuMetricsRecord("node-1", "303", 40, 20, 1400.0, 480.0, 24.0, 8000.0, now - timedelta(days=3), now - timedelta(days=3)),
        JobGpuMetricsRecord("node-1", "401", 30, 27, 2400.0, 360.0, 24.0, 9000.0, now - timedelta(days=1), now - timedelta(days=1)),
    ]:
        store.upsert_job_gpu_metrics(rec)

    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(node_id="node-1", slurm_state="idle", cpus_total=44, mem_total_gb=400, gpus_total=2),
            RawSlurmNode(node_id="node-2", slurm_state="idle", cpus_total=64, mem_total_gb=256, gpus_total=2),
        ],
        accounting_jobs=acct_jobs,
        unreachable_nodes=unreachable_nodes,
        clock=lambda: now,
    )
    telemetry = FakeTelemetryAdapter(
        [
            RawNodeTelemetry(node_id="node-1", sampled_at=now, mem_total_gb=451.0, gpus=[]),
            RawNodeTelemetry(node_id="node-2", sampled_at=now, mem_total_gb=256.0, gpus=[]),
        ]
    )
    app = create_app(
        config=cfg,
        slurm=slurm,
        telemetry=telemetry,
        notifier=InMemoryPrivateNotifier(),
        store=store,
        clock=lambda: now,
    )
    return app, slurm, store


def test_admin_usage_rbac_dual_prefix_and_validation() -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    app, _, _ = _build_usage_test_app(now=now)
    client = TestClient(app)

    admin_cli_token = _mint_token(app, node_id="node-1", local_username="alice_w1", scope="cli", now=now)
    admin_agent_token = _mint_token(app, node_id="node-1", local_username="alice_w1", scope="agent", now=now)
    admin_ops_agent_token = _mint_token(app, node_id="node-1", local_username="alice_w1", scope="admin_agent", now=now)
    regular_cli_token = _mint_token(app, node_id="node-1", local_username="bob", scope="cli", now=now)

    for prefix in ("/api/v1", "/api"):
        for path in (f"{prefix}/admin/usage", f"{prefix}/admin/usage/alice"):
            # Unauthenticated -> 401
            assert client.get(path).status_code == 401
            # Regular human user -> 403
            assert client.get(path, headers={"Authorization": f"Bearer {regular_cli_token}"}).status_code == 403
            # Admin's agent token -> 403
            assert client.get(path, headers={"Authorization": f"Bearer {admin_agent_token}"}).status_code == 403
            # Admin's admin_agent token -> 403
            assert client.get(path, headers={"Authorization": f"Bearer {admin_ops_agent_token}"}).status_code == 403
            # Admin human CLI token -> 200
            assert client.get(path, headers={"Authorization": f"Bearer {admin_cli_token}"}).status_code == 200

    # Invalid query params -> 422
    assert client.get(
        "/api/v1/admin/usage?days=10",
        headers={"Authorization": f"Bearer {admin_cli_token}"},
    ).status_code == 422
    assert client.get(
        "/api/v1/admin/usage?workload=tpu",
        headers={"Authorization": f"Bearer {admin_cli_token}"},
    ).status_code == 422


def test_admin_usage_grading_pre_rollout_null_and_zero_submit_line_leak() -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    app, _, _ = _build_usage_test_app(now=now)
    client = TestClient(app)
    admin_token = _mint_token(app, node_id="node-1", local_username="alice_w1", scope="cli", now=now)
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Summary endpoint
    res = client.get("/api/v1/admin/usage?days=14&workload=all", headers=headers)
    assert res.status_code == 200
    body = res.json()
    raw_text = res.text

    # Zero submit_line leakage in summary response
    assert "submit_line" not in raw_text
    assert "secret_alice_train.sh" not in raw_text
    assert "bob_sleep.sh" not in raw_text

    # Zero submit_line leakage in public endpoints
    for public_path in ("/api/v1/fleet", "/api/v1/queue"):
        pub_res = client.get(public_path)
        assert pub_res.status_code == 200
        assert "secret_alice_train.sh" not in pub_res.text
        assert "bob_sleep.sh" not in pub_res.text

    assert body["window_days"] == 14
    assert body["workload"] == "all"
    assert body["unavailable_node_ids"] == []
    assert body["thresholds"] == {
        "min_sample_jobs": 3,
        "gpu_util_healthy_pct": 50.0,
        "gpu_util_watch_pct": 20.0,
        "over_req_healthy_pct": 20.0,
        "over_req_watch_pct": 50.0,
        "over_req_min_walltime_hours": 24.0,
        "over_req_max_fill_pct": 20.0,
    }

    # Sorted by severity: red (bob) -> amber (carol) -> green (alice) -> gray (dave)
    users = body["users"]
    assert [u["user_id"] for u in users] == ["bob", "carol", "alice", "dave"]
    assert [u["grade"] for u in users] == ["red", "amber", "green", "gray"]

    by_uid = {u["user_id"]: u for u in users}
    assert set(by_uid["bob"]["grade_reasons"]) == {"low_gpu_util", "high_over_request"}
    assert by_uid["bob"]["qualifying_job_count"] == 3  # excludes <60s crash & interactive lease
    assert by_uid["bob"]["severe_over_req_count"] == 2
    assert by_uid["bob"]["severe_over_req_total"] == 3
    assert by_uid["bob"]["severe_over_req_pct"] == pytest.approx(66.7)

    assert set(by_uid["carol"]["grade_reasons"]) == {"watch_gpu_util", "watch_over_request"}
    assert by_uid["alice"]["grade_reasons"] == []
    assert by_uid["alice"]["gpu_job_count"] == 2
    assert by_uid["alice"]["cpu_job_count"] == 1
    assert by_uid["alice"]["gpu_metrics_job_count"] == 1  # job 102 is pre-rollout null
    assert by_uid["alice"]["avg_gpu_util_pct"] == pytest.approx(80.0)
    assert by_uid["dave"]["grade_reasons"] == ["insufficient_sample"]

    # Drill-down for Alice verifies submit_line + pre-rollout null GPU metrics
    detail_res = client.get("/api/v1/admin/usage/alice?days=14&workload=all", headers=headers)
    assert detail_res.status_code == 200
    detail = detail_res.json()
    jobs_by_id = {j["job_id"]: j for j in detail["jobs"]}
    assert jobs_by_id["101"]["submit_line"] == "sbatch secret_alice_train.sh"
    assert jobs_by_id["101"]["avg_gpu_util_pct"] == pytest.approx(80.0)
    assert jobs_by_id["101"]["gpu_model"] == "RTX 4090"

    # Pre-rollout GPU job 102 has null GPU metrics (never fabricated 0)
    assert jobs_by_id["102"]["workload_type"] == "gpu"
    assert jobs_by_id["102"]["avg_gpu_util_pct"] is None
    assert jobs_by_id["102"]["active_gpu_ratio_pct"] is None
    assert jobs_by_id["102"]["avg_vram_pct"] is None
    assert jobs_by_id["102"]["avg_vram_used_gb"] is None
    assert jobs_by_id["102"]["vram_total_gb"] is None
    assert jobs_by_id["102"]["gpu_model"] is None
    assert jobs_by_id["102"]["avg_cpu_util_pct"] is not None

    # CPU-only job 103 has null GPU metrics and valid CPU metrics
    assert jobs_by_id["103"]["workload_type"] == "cpu"
    assert jobs_by_id["103"]["avg_gpu_util_pct"] is None
    assert jobs_by_id["103"]["avg_cpu_util_pct"] == pytest.approx(75.0)
    assert jobs_by_id["103"]["effective_cpu_cores"] == pytest.approx(6.0)


def test_admin_usage_partial_node_outage_fail_soft() -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    app, _, _ = _build_usage_test_app(now=now, unreachable_nodes=["node-2"])
    client = TestClient(app)
    admin_token = _mint_token(app, node_id="node-1", local_username="alice_w1", scope="cli", now=now)

    res = client.get(
        "/api/v1/admin/usage?days=14",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["unavailable_node_ids"] == ["node-2"]
    # node-1 jobs still returned; node-2 job 102 omitted (not fabricated)
    alice = next(u for u in body["users"] if u["user_id"] == "alice")
    assert alice["qualifying_job_count"] == 2
    assert alice["gpu_job_count"] == 1


# ---------------------------------------------------------------------------
# 4. lab admin audit CLI + --demo smoke check
# ---------------------------------------------------------------------------


def test_cli_lab_admin_audit_outputs() -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    app, _, _ = _build_usage_test_app(now=now)
    admin_token = _mint_token(app, node_id="node-1", local_username="alice_w1", scope="cli", now=now)

    def factory(_u: Any, _t: Any) -> LabApiClient:
        return LabApiClient(app=app, token=admin_token)

    # 1. Default summary table
    out, err = io.StringIO(), io.StringIO()
    rc = cli_main(["admin", "audit", "--days", "14"], client_factory=factory, stdout=out, stderr=err)
    assert rc == 0
    assert "bob" in out.getvalue()
    assert "RED" in out.getvalue()
    assert "secret_alice_train.sh" not in out.getvalue()

    # 2. Markdown summary
    out, err = io.StringIO(), io.StringIO()
    rc = cli_main(["admin", "audit", "--markdown"], client_factory=factory, stdout=out, stderr=err)
    assert rc == 0
    assert "| User | Grade |" in out.getvalue()

    # 3. JSON summary
    out, err = io.StringIO(), io.StringIO()
    rc = cli_main(["admin", "audit", "--days", "30", "--workload", "gpu", "--json"], client_factory=factory, stdout=out, stderr=err)
    assert rc == 0
    parsed = json.loads(out.getvalue())
    assert parsed["window_days"] == 30
    assert parsed["workload"] == "gpu"

    # 4. --show-cmd without --user fails cleanly (exit 2)
    out, err = io.StringIO(), io.StringIO()
    rc = cli_main(["admin", "audit", "--show-cmd"], client_factory=factory, stdout=out, stderr=err)
    assert rc == 2
    assert "--show-cmd requires --user" in err.getvalue()

    # 5. --user drill-down with --show-cmd (plain + markdown)
    out, err = io.StringIO(), io.StringIO()
    rc = cli_main(["admin", "audit", "--user", "alice", "--show-cmd"], client_factory=factory, stdout=out, stderr=err)
    assert rc == 0
    assert "sbatch secret_alice_train.sh" in out.getvalue()
    assert "—" in out.getvalue()  # pre-rollout null GPU metrics rendered as em-dash

    out, err = io.StringIO(), io.StringIO()
    rc = cli_main(["admin", "audit", "--user", "alice", "--show-cmd", "--markdown"], client_factory=factory, stdout=out, stderr=err)
    assert rc == 0
    assert "SubmitLine" in out.getvalue()
    assert "sbatch secret_alice_train.sh" in out.getvalue()


def test_demo_app_seeds_all_four_grades_and_pre_rollout_null() -> None:
    app = build_demo_app()
    now = app.state.clock()
    admin_token = _mint_token(app, node_id="node-1", local_username="alice_w1", scope="cli", now=now)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {admin_token}"}

    res = client.get("/api/v1/admin/usage?days=14", headers=headers)
    assert res.status_code == 200
    body = res.json()
    grades = {u["grade"] for u in body["users"]}
    assert grades == {"red", "amber", "green", "gray"}

    # Verify Alice has a pre-rollout job (9104) with null GPU metrics and a CPU-only job (9103)
    detail = client.get("/api/v1/admin/usage/alice?days=14", headers=headers).json()
    jobs_by_id = {j["job_id"]: j for j in detail["jobs"]}
    assert jobs_by_id["9104"]["avg_gpu_util_pct"] is None
    assert jobs_by_id["9103"]["workload_type"] == "cpu"


def test_review_edge_cases_null_cpu_tz_utc_srun_fallback_gray_grade_and_unrounded_fill() -> None:
    # 1. Parent TotalCPU=00:00:00 without step CPU -> null (not 0.0); naive Start/End parsed as UTC;
    #    non-`--pty` srun without SubmitLine (has .0 step, no .batch) -> interactive.
    stdout = "\n".join(
        [
            "601|alice|main|normal|RUNNING|cpu=16,gres/gpu=1|16|1-00:00:00|3600|00:00:00||train.sh||2026-12-20T01:00:00|Unknown|sbatch train.sh",
            "602|bob|main|normal|COMPLETED|cpu=8,gres/gpu=1|8|02:00:00|600|00:05:00||python||2026-12-20T02:00:00|2026-12-20T02:10:00|",
            "602.0||||COMPLETED|cpu=8|8||600|00:05:00|512M|python||2026-12-20T02:00:00|2026-12-20T02:10:00|",
        ]
    )
    parsed = {j.job_id: j for j in parse_sacct_usage_output("node-1", stdout)}
    assert parsed["601"].total_cpu_seconds is None
    assert parsed["601"].started_at == datetime(2026, 12, 20, 1, 0, 0, tzinfo=timezone.utc)
    assert parsed["601"].is_interactive is False
    assert parsed["602"].is_interactive is True

    # 2. Node Agent /slurm/sacct-usage prefixes TZ=UTC
    cfg = _base_config()
    captured: List[List[str]] = []

    def fake_runner(
        argv: Sequence[str], stdin_text: str | None, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        captured.append(list(argv))
        return subprocess.CompletedProcess(args=list(argv), returncode=0, stdout="", stderr="")

    agent_app = create_node_agent_app(
        config=cfg, node_id="node-1", hmac_secret="h", agent_token="tok", runner=fake_runner
    )
    r = TestClient(agent_app).post(
        "/slurm/sacct-usage",
        json={"start_time": "2026-12-08T00:00:00"},
        headers={"Authorization": "Bearer tok"},
    )
    assert r.status_code == 200
    assert captured[0][:2] == ["env", "TZ=UTC"]

    # 3. Unverifiable >=3 pre-rollout FAILED jobs -> gray (not green);
    #    19.96% fill on 24h job -> flagged severe over-request despite 20.0% rounded display.
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    store = OperationalStore(None, clock=lambda: now)
    acct_jobs = [
        # Carol: 3 FAILED pre-rollout GPU jobs (no GPU metrics, no COMPLETED jobs) -> gray
        RawAccountingJob(
            node_id="node-1", job_id=f"70{i}", local_username="carol", partition="main",
            qos="normal", state="FAILED", gpu_count=1, cpus_allocated=8,
            timelimit_minutes=1440, elapsed_seconds=600, total_cpu_seconds=None,
            started_at=now - timedelta(days=i),
        )
        for i in (1, 2, 3)
    ] + [
        # Bob: 24h (1440m = 86400s) job finishing in 17245s -> 19.959% (<20%, rounds to 20.0%)
        RawAccountingJob(
            node_id="node-1", job_id="710", local_username="bob", partition="main",
            qos="normal", state="COMPLETED", gpu_count=1, cpus_allocated=8,
            timelimit_minutes=1440, elapsed_seconds=17245, total_cpu_seconds=None,
            started_at=now - timedelta(days=1),
        )
    ]
    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(node_id="node-1", slurm_state="idle", cpus_total=44, mem_total_gb=400, gpus_total=2),
            RawSlurmNode(node_id="node-2", slurm_state="idle", cpus_total=64, mem_total_gb=256, gpus_total=2),
        ],
        accounting_jobs=acct_jobs,
        clock=lambda: now,
    )
    app = create_app(
        config=cfg,
        slurm=slurm,
        telemetry=FakeTelemetryAdapter([]),
        notifier=InMemoryPrivateNotifier(),
        store=store,
        clock=lambda: now,
    )
    admin_token = _mint_token(app, node_id="node-1", local_username="alice_w1", scope="cli", now=now)
    headers = {"Authorization": f"Bearer {admin_token}"}
    client = TestClient(app)

    summary = client.get("/api/v1/admin/usage?days=14", headers=headers).json()
    by_uid = {u["user_id"]: u for u in summary["users"]}
    assert by_uid["carol"]["grade"] == "gray"
    assert by_uid["carol"]["grade_reasons"] == ["insufficient_sample"]

    bob_detail = client.get("/api/v1/admin/usage/bob?days=14", headers=headers).json()
    assert bob_detail["jobs"][0]["walltime_fill_pct"] == 20.0
    assert bob_detail["jobs"][0]["is_severe_over_request"] is True
    assert bob_detail["jobs"][0]["avg_cpu_util_pct"] is None
