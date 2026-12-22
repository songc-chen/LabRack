"""Seam 1 tests for /me history self-reflection metrics & Admin Node MAINT windows."""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone
from typing import Any, List, Sequence

import httpx
import pytest
from fastapi.testclient import TestClient

from labrack import mcp_server
from labrack.adapters.fake_identity import FakeIdentityVerifierAdapter
from labrack.adapters.fake_notifier import InMemoryPrivateNotifier
from labrack.adapters.fake_slurm import FakeSlurmAdapter
from labrack.adapters.fake_telemetry import FakeTelemetryAdapter
from labrack.adapters.ports import AdapterError, SlurmCommandError
from labrack.adapters.slurm_route2 import (
    Route2SlurmAdapter,
    parse_scontrol_reservations_output,
)
from labrack.api.app import create_app
from labrack.config import HelperConfig, NodeConfig, PolicyConfig, UserIdentityConfig
from labrack.main import build_demo_app
from labrack.models import (
    OSIdentityAssertion,
    RawAccountingJob,
    RawMaintenanceWindow,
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
                node_id="node-3",
                display_name="Node 3 (4x RTX 6000D)",
                gpu_model="RTX 6000D",
                gpu_count=4,
                gpu_vram_gb=86,
                gpu_tdp_watts=600,
                allocatable_cpus=120,
                allocatable_mem_gb=232,
                total_cpus=128,
                total_mem_gb=257,
            ),
        ],
        users=[
            UserIdentityConfig(
                user_id="alice",
                display_name="Alice",
                aliases={"node-1": "alice_w1", "node-3": "alice"},
                is_admin=True,
            ),
            UserIdentityConfig(
                user_id="bob",
                display_name="Bob",
                aliases={"node-1": "bob", "node-3": "bob"},
                is_admin=False,
            ),
        ],
    )


def _mint_token(
    app: Any, *, node_id: str, local_username: str, scope: str, now: datetime
) -> str:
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


def _make_app(
    *,
    now: datetime,
    completed_jobs: Sequence[RawSlurmJob] = (),
    accounting_jobs: Sequence[RawAccountingJob] = (),
    maintenance_windows: Sequence[RawMaintenanceWindow] = (),
    unreachable_nodes: Sequence[str] = (),
) -> tuple[Any, FakeSlurmAdapter, OperationalStore]:
    cfg = _base_config()
    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(
                node_id="node-1",
                slurm_state="idle",
                cpus_total=44,
                cpus_allocated=0,
                mem_total_gb=400,
                mem_allocated_gb=0,
                gpus_total=2,
                gpus_allocated=0,
            ),
            RawSlurmNode(
                node_id="node-3",
                slurm_state="mixed",
                cpus_total=120,
                cpus_allocated=24,
                mem_total_gb=232,
                mem_allocated_gb=46,
                gpus_total=4,
                gpus_allocated=1,
            ),
        ],
        completed_jobs=completed_jobs,
        accounting_jobs=accounting_jobs,
        maintenance_windows=maintenance_windows,
        unreachable_nodes=unreachable_nodes,
        allow_all_paths=True,
        clock=lambda: now,
    )
    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-1",
                sampled_at=now,
                mem_total_gb=451.0,
                gpus=[],
            ),
            RawNodeTelemetry(
                node_id="node-3",
                sampled_at=now,
                mem_total_gb=257.0,
                gpus=[],
            ),
        ]
    )
    store = OperationalStore(None, clock=lambda: now)
    app = create_app(
        config=cfg,
        slurm=slurm,
        telemetry=telemetry,
        notifier=InMemoryPrivateNotifier(),
        store=store,
        clock=lambda: now,
    )
    return app, slurm, store


# ===========================================================================
# Part 1: /api/v1/my/history Self-Reflection Metrics
# ===========================================================================


def test_my_history_metrics_parity_with_admin_usage_isolation_and_guards() -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)

    # Alice jobs:
    # 1) 277: severe over-request GPU job with metrics (matches frozen contract example)
    # 2) 278: pre-rollout GPU job without job_gpu_metrics (honest null)
    # 3) 279: CPU-only job (honest null GPU, real CPU/RSS)
    # 4) 280: Interactive Lease with 48h timelimit & 18m elapsed -> MUST NOT flag severe over-request
    # 5) 281: dev QOS interactive with 48h timelimit & 18m elapsed -> MUST NOT flag severe over-request
    # Bob job:
    # 6) 301: Bob's private GPU job (must never appear in Alice's history)
    completed = [
        RawSlurmJob(
            job_id="277",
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
            submitted_at=now - timedelta(hours=5, minutes=5),
            started_at=now - timedelta(hours=5),
            work_dir="/home/alice/exp",
            script_path="/home/alice/exp/train.sh",
            command="bash train.sh",
        ),
        RawSlurmJob(
            job_id="278",
            node_id="node-3",
            local_username="alice",
            partition="main",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=24,
            mem_gb=46.0,
            walltime_limit_minutes=720,
            elapsed_minutes=360,
            submitted_at=now - timedelta(days=4, hours=7),
            started_at=now - timedelta(days=4, hours=6),
            work_dir="/home/alice/legacy",
        ),
        RawSlurmJob(
            job_id="279",
            node_id="node-1",
            local_username="alice_w1",
            partition="cpu",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=0,
            cpus=8,
            mem_gb=32.0,
            walltime_limit_minutes=240,
            elapsed_minutes=120,
            submitted_at=now - timedelta(days=2, hours=3),
            started_at=now - timedelta(days=2, hours=2),
            work_dir="/home/alice_w1/cpu_prep",
        ),
        RawSlurmJob(
            lease_id="lease-alice-1",
            job_id="280",
            node_id="node-3",
            local_username="alice",
            partition="main",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=8,
            mem_gb=46.0,
            walltime_limit_minutes=2880,
            elapsed_minutes=18,
            submitted_at=now - timedelta(hours=4, minutes=5),
            started_at=now - timedelta(hours=4),
            work_dir="/home/alice",
        ),
        RawSlurmJob(
            job_id="281",
            node_id="node-1",
            local_username="alice_w1",
            partition="main",
            qos="dev",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=8,
            mem_gb=64.0,
            walltime_limit_minutes=2880,
            elapsed_minutes=18,
            submitted_at=now - timedelta(hours=3, minutes=5),
            started_at=now - timedelta(hours=3),
            work_dir="/home/alice_w1/dev",
        ),
        RawSlurmJob(
            job_id="301",
            node_id="node-3",
            local_username="bob",
            partition="main",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=2,
            cpus=32,
            mem_gb=92.0,
            walltime_limit_minutes=4320,
            elapsed_minutes=20,
            submitted_at=now - timedelta(hours=2),
            started_at=now - timedelta(hours=1, minutes=55),
            work_dir="/home/bob/secret_run",
            command="python bob_secret.py",
        ),
    ]
    accounting = [
        RawAccountingJob(
            node_id="node-3",
            job_id="277",
            local_username="alice",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=24,
            timelimit_minutes=4320,
            elapsed_seconds=1080,
            total_cpu_seconds=9072.0,  # 35.0% of 24 cores = 8.4 effective cores
            max_rss_gb=18.2,
            submit_line="sbatch --gpus=1 --time=3-00:00:00 train.sh",
            started_at=now - timedelta(hours=5),
            ended_at=now - timedelta(hours=4, minutes=42),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-3",
            job_id="278",
            local_username="alice",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=24,
            timelimit_minutes=720,
            elapsed_seconds=21600,
            total_cpu_seconds=259200.0,  # 50.0%
            max_rss_gb=30.4,
            started_at=now - timedelta(days=4, hours=6),
            ended_at=now - timedelta(days=4),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-1",
            job_id="279",
            local_username="alice_w1",
            partition="cpu",
            qos="normal",
            state="COMPLETED",
            gpu_count=0,
            cpus_allocated=8,
            timelimit_minutes=240,
            elapsed_seconds=7200,
            total_cpu_seconds=43200.0,  # 75.0%, 6.0 effective cores
            max_rss_gb=12.6,
            started_at=now - timedelta(days=2, hours=2),
            ended_at=now - timedelta(days=2),
            has_batch_step=True,
        ),
        RawAccountingJob(
            node_id="node-3",
            job_id="280",
            local_username="alice",
            partition="main",
            qos="normal",
            state="COMPLETED",
            job_name="labrack-interactive",
            comment="labrack:lease:lease-alice-1",
            gpu_count=1,
            cpus_allocated=8,
            timelimit_minutes=2880,
            elapsed_seconds=1080,
            started_at=now - timedelta(hours=4),
            ended_at=now - timedelta(hours=3, minutes=42),
            is_interactive=True,
        ),
        RawAccountingJob(
            node_id="node-1",
            job_id="281",
            local_username="alice_w1",
            partition="main",
            qos="dev",
            state="COMPLETED",
            gpu_count=1,
            cpus_allocated=8,
            timelimit_minutes=2880,
            elapsed_seconds=1080,
            started_at=now - timedelta(hours=3),
            ended_at=now - timedelta(hours=2, minutes=42),
            is_interactive=True,
        ),
        RawAccountingJob(
            node_id="node-3",
            job_id="301",
            local_username="bob",
            partition="main",
            qos="normal",
            state="COMPLETED",
            gpu_count=2,
            cpus_allocated=32,
            timelimit_minutes=4320,
            elapsed_seconds=1200,
            total_cpu_seconds=3840.0,
            max_rss_gb=9.1,
            started_at=now - timedelta(hours=1, minutes=55),
            ended_at=now - timedelta(hours=1, minutes=35),
            has_batch_step=True,
        ),
    ]

    app, _, store = _make_app(
        now=now, completed_jobs=completed, accounting_jobs=accounting
    )
    # Seed job_gpu_metrics for 277 and 301 ONLY (278 is intentionally pre-rollout null)
    store.upsert_job_gpu_metrics(
        JobGpuMetricsRecord(
            node_id="node-3",
            job_id="277",
            sample_count=20,
            active_samples=17,
            util_sum=1530.0,  # 76.5%
            vram_sum_gb=912.0,  # 45.6 GB avg / 86.0 GB -> 53.0%
            vram_total_gb=86.0,
            power_sum_watts=8000.0,
            first_seen_at=now - timedelta(hours=5),
            last_seen_at=now - timedelta(hours=4, minutes=42),
        )
    )
    store.upsert_job_gpu_metrics(
        JobGpuMetricsRecord(
            node_id="node-3",
            job_id="301",
            sample_count=10,
            active_samples=2,
            util_sum=150.0,
            vram_sum_gb=120.0,
            vram_total_gb=86.0,
            power_sum_watts=1000.0,
            first_seen_at=now - timedelta(hours=1, minutes=55),
            last_seen_at=now - timedelta(hours=1, minutes=35),
        )
    )

    alice_web = _mint_token(app, node_id="node-3", local_username="alice", scope="cli", now=now)
    alice_agent = _mint_token(app, node_id="node-3", local_username="alice", scope="agent", now=now)
    bob_web = _mint_token(app, node_id="node-3", local_username="bob", scope="cli", now=now)
    client = TestClient(app)

    # Fetch Alice's /api/v1/my/history and /api/v1/admin/usage/alice for parity comparison
    hist_res = client.get(
        "/api/v1/my/history", headers={"Authorization": f"Bearer {alice_web}"}
    )
    assert hist_res.status_code == 200
    hist_body = hist_res.json()
    by_id = {j["job_id"]: j for j in hist_body["completed_jobs"]}

    # Strict isolation: Alice sees ONLY her own jobs, never Bob's 301
    assert set(by_id.keys()) == {"277", "278", "279", "280", "281"}
    assert "bob_secret.py" not in str(hist_body)

    # Compare 277 against admin_usage/alice for exact calculation parity
    usage_res = client.get(
        "/api/v1/admin/usage/alice?days=14",
        headers={"Authorization": f"Bearer {alice_web}"},
    )
    assert usage_res.status_code == 200
    admin_by_id = {j["job_id"]: j for j in usage_res.json()["jobs"]}

    j277 = by_id["277"]
    a277 = admin_by_id["277"]
    for field in (
        "gpu_model",
        "walltime_fill_pct",
        "is_severe_over_request",
        "avg_gpu_util_pct",
        "active_gpu_ratio_pct",
        "avg_vram_used_gb",
        "vram_total_gb",
        "avg_vram_pct",
        "avg_cpu_util_pct",
        "effective_cpu_cores",
        "max_rss_gb",
        "ended_at",
    ):
        assert j277[field] == a277[field], f"Parity mismatch on {field}"

    assert j277["is_interactive"] is False
    assert j277["gpu_model"] == "RTX 6000D"
    assert j277["walltime_fill_pct"] == 0.4
    assert j277["is_severe_over_request"] is True
    assert j277["avg_gpu_util_pct"] == 76.5
    assert j277["active_gpu_ratio_pct"] == 85.0
    assert j277["avg_vram_used_gb"] == 45.6
    assert j277["vram_total_gb"] == 86.0
    assert j277["avg_vram_pct"] == 53.0
    assert j277["avg_cpu_util_pct"] == 35.0
    assert j277["effective_cpu_cores"] == 8.4
    assert j277["max_rss_gb"] == 18.2

    # Pre-rollout GPU job (278): GPU fields honestly null, CPU/RSS populated
    j278 = by_id["278"]
    assert j278["gpu_count"] == 1
    assert j278["gpu_model"] is None
    assert j278["avg_gpu_util_pct"] is None
    assert j278["active_gpu_ratio_pct"] is None
    assert j278["avg_vram_used_gb"] is None
    assert j278["vram_total_gb"] is None
    assert j278["avg_vram_pct"] is None
    assert j278["avg_cpu_util_pct"] == 50.0
    assert j278["max_rss_gb"] == 30.4
    assert j278["is_severe_over_request"] is False

    # CPU-only job (279): GPU fields honestly null, CPU/RSS populated
    j279 = by_id["279"]
    assert j279["gpu_count"] == 0
    assert j279["gpu_model"] is None
    assert j279["avg_gpu_util_pct"] is None
    assert j279["avg_cpu_util_pct"] == 75.0
    assert j279["effective_cpu_cores"] == 6.0
    assert j279["max_rss_gb"] == 12.6

    # Interactive Lease (280) and dev QOS (281): is_interactive=True & NEVER flagged over-request
    for jid in ("280", "281"):
        assert by_id[jid]["is_interactive"] is True
        assert by_id[jid]["is_severe_over_request"] is False

    # Bob sees ONLY Bob's job 301
    bob_hist = client.get(
        "/api/v1/my/history", headers={"Authorization": f"Bearer {bob_web}"}
    )
    assert bob_hist.status_code == 200
    assert {j["job_id"] for j in bob_hist.json()["completed_jobs"]} == {"301"}
    assert "/home/alice/exp" not in str(bob_hist.json())

    # MCP agent job_history() backward compatibility
    transport = httpx.ASGITransport(app=app)
    mcp_hist = mcp_server.job_history(
        base_url="http://testserver", token=alice_agent, transport=transport
    )
    assert mcp_hist["owner"]["user_id"] == "alice"
    mcp_by_id = {j["job_id"]: j for j in mcp_hist["completed_jobs"]}
    assert mcp_by_id["277"]["avg_gpu_util_pct"] == 76.5
    assert mcp_by_id["277"]["work_dir"] == "/home/alice/exp"


def test_my_history_fail_soft_when_sacct_usage_fails() -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    completed = [
        RawSlurmJob(
            job_id="701",
            node_id="node-3",
            local_username="alice",
            partition="main",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=16,
            mem_gb=46.0,
            walltime_limit_minutes=4320,
            elapsed_minutes=30,
            submitted_at=now - timedelta(hours=2),
            started_at=now - timedelta(hours=1, minutes=50),
        )
    ]
    app, slurm, _ = _make_app(now=now, completed_jobs=completed)

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AdapterError("sacct-usage unavailable")

    slurm.list_accounting_jobs = _boom  # type: ignore[method-assign]

    tok = _mint_token(app, node_id="node-3", local_username="alice", scope="cli", now=now)
    res = TestClient(app).get(
        "/api/v1/my/history", headers={"Authorization": f"Bearer {tok}"}
    )
    assert res.status_code == 200
    jobs = res.json()["completed_jobs"]
    assert len(jobs) == 1
    assert jobs[0]["job_id"] == "701"
    assert jobs[0]["walltime_fill_pct"] == 0.7
    assert jobs[0]["is_severe_over_request"] is True
    assert jobs[0]["avg_cpu_util_pct"] is None
    assert jobs[0]["avg_gpu_util_pct"] is None


def test_demo_app_seeds_my_history_metrics_for_alice_and_bob() -> None:
    app = build_demo_app()
    now = app.state.clock()
    client = TestClient(app)

    alice_tok = _mint_token(app, node_id="node-1", local_username="alice_w1", scope="cli", now=now)
    bob_tok = _mint_token(app, node_id="node-3", local_username="bob", scope="cli", now=now)

    alice_jobs = {
        j["job_id"]: j
        for j in client.get(
            "/api/v1/my/history", headers={"Authorization": f"Bearer {alice_tok}"}
        ).json()["completed_jobs"]
    }
    # Normal GPU with metrics (9101), severe over-request GPU (9105), CPU-only (9103),
    # pre-rollout null GPU (9104), and interactive dev (9502)
    assert alice_jobs["9101"]["avg_gpu_util_pct"] == 88.0
    assert alice_jobs["9101"]["is_severe_over_request"] is False
    assert alice_jobs["9105"]["is_severe_over_request"] is True
    assert alice_jobs["9105"]["avg_gpu_util_pct"] == 76.5
    assert alice_jobs["9103"]["gpu_count"] == 0
    assert alice_jobs["9103"]["avg_gpu_util_pct"] is None
    assert alice_jobs["9103"]["avg_cpu_util_pct"] == 75.0
    assert alice_jobs["9104"]["gpu_count"] == 1
    assert alice_jobs["9104"]["avg_gpu_util_pct"] is None
    assert alice_jobs["9502"]["is_interactive"] is True
    assert alice_jobs["9502"]["is_severe_over_request"] is False

    bob_jobs = {
        j["job_id"]: j
        for j in client.get(
            "/api/v1/my/history", headers={"Authorization": f"Bearer {bob_tok}"}
        ).json()["completed_jobs"]
    }
    assert bob_jobs["9201"]["is_severe_over_request"] is True
    assert bob_jobs["9204"]["gpu_count"] == 0
    assert bob_jobs["9204"]["avg_gpu_util_pct"] is None
    assert bob_jobs["9501"]["is_interactive"] is True
    assert bob_jobs["9501"]["is_severe_over_request"] is False
    # Isolation check
    assert "9101" not in bob_jobs
    assert "9201" not in alice_jobs


# ===========================================================================
# Part 2: Admin Node Maintenance (`MAINT`) Window Backend
# ===========================================================================


def test_node_agent_maintenance_routes_auth_argv_and_foreign_refusal() -> None:
    cfg = _base_config()
    captured: List[List[str]] = []

    def fake_runner(
        argv: Sequence[str], stdin_text: str | None, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        captured.append(list(argv))
        return subprocess.CompletedProcess(
            args=list(argv), returncode=0, stdout="", stderr=""
        )

    agent_app = create_node_agent_app(
        config=cfg,
        node_id="node-3",
        hmac_secret="test-hmac",
        agent_token="agent-secret-3",
        runner=fake_runner,
    )
    client = TestClient(agent_app)
    hdr = {"Authorization": "Bearer agent-secret-3"}

    # Auth required on all 3 routes
    for path, body in (
        ("/slurm/node/maintenance/list", {}),
        (
            "/slurm/node/maintenance/create",
            {
                "reservation_name": "labrack_maint_node3_202612240100",
                "start_time": "2026-12-24T01:00:00",
                "duration_minutes": 120,
                "slurm_node_name": "node3",
            },
        ),
        (
            "/slurm/node/maintenance/delete",
            {"reservation_name": "labrack_maint_node3_202612240100"},
        ),
    ):
        assert client.post(path, json=body).status_code == 401
        assert (
            client.post(
                path, json=body, headers={"Authorization": "Bearer wrong"}
            ).status_code
            == 403
        )

    # 1. List: exact env TZ=UTC scontrol show reservation -o (zero sudo)
    r_list = client.post("/slurm/node/maintenance/list", json={}, headers=hdr)
    assert r_list.status_code == 200
    assert captured[-1] == ["env", "TZ=UTC", "scontrol", "show", "reservation", "-o"]

    # 2. Create: exact env TZ=UTC scontrol create reservation ... Flags=MAINT,IGNORE_JOBS
    r_create = client.post(
        "/slurm/node/maintenance/create",
        json={
            "reservation_name": "labrack_maint_node3_202612240100",
            "start_time": "2026-12-24T01:00:00",
            "duration_minutes": 120,
            "slurm_node_name": "node3",
        },
        headers=hdr,
    )
    assert r_create.status_code == 200
    assert captured[-1] == [
        "env",
        "TZ=UTC",
        "scontrol",
        "create",
        "reservation",
        "ReservationName=labrack_maint_node3_202612240100",
        "StartTime=2026-12-24T01:00:00",
        "Duration=120",
        "Nodes=node3",
        "Users=root",
        "Flags=MAINT,IGNORE_JOBS",
    ]
    assert "sudo" not in captured[-1]

    # Reject shell injection / bad prefix on create
    r_bad_create = client.post(
        "/slurm/node/maintenance/create",
        json={
            "reservation_name": "foreign_res;rm -rf /",
            "start_time": "2026-12-24T01:00:00",
            "duration_minutes": 60,
        },
        headers=hdr,
    )
    assert r_bad_create.status_code == 400

    # 3. Delete: refuses foreign reservation with 403 and NEVER invokes runner
    before_count = len(captured)
    r_foreign = client.post(
        "/slurm/node/maintenance/delete",
        json={"reservation_name": "manual_ops_maint"},
        headers=hdr,
    )
    assert r_foreign.status_code == 403
    assert len(captured) == before_count

    # Valid LabRack delete
    r_del = client.post(
        "/slurm/node/maintenance/delete",
        json={"reservation_name": "labrack_maint_node3_202612240100"},
        headers=hdr,
    )
    assert r_del.status_code == 200
    assert captured[-1] == [
        "scontrol",
        "delete",
        "reservation",
        "ReservationName=labrack_maint_node3_202612240100",
    ]


def test_route2_adapter_maintenance_parsing_and_raw_error_preservation() -> None:
    cfg = _base_config()
    scontrol_out = "\n".join(
        [
            (
                "ReservationName=labrack_maint_node3_202612240100 "
                "StartTime=2026-12-24T01:00:00 EndTime=2026-12-24T03:00:00 "
                "Duration=02:00:00 Nodes=node-3 Flags=MAINT,IGNORE_JOBS,SPEC_NODES "
                "Users=root State=INACTIVE Comment=(null)"
            ),
            (
                "ReservationName=ops_manual_window "
                "StartTime=2026-12-23T00:00:00 EndTime=2026-12-23T01:00:00 "
                "Duration=01:00:00 Nodes=node-3 Flags=MAINT,SPEC_NODES "
                "Users=root State=ACTIVE Comment=Driver upgrade"
            ),
        ]
    )
    parsed = parse_scontrol_reservations_output("node-3", scontrol_out)
    assert len(parsed) == 2
    assert parsed[0].reservation_name == "ops_manual_window"
    assert parsed[0].state == "ACTIVE"
    assert parsed[0].is_labrack_managed is False
    assert parsed[0].reason == "Driver upgrade"
    assert parsed[1].reservation_name == "labrack_maint_node3_202612240100"
    assert parsed[1].state == "INACTIVE"
    assert parsed[1].is_labrack_managed is True
    assert parsed[1].duration_minutes == 120
    assert parsed[1].start_time == datetime(2026, 12, 24, 1, 0, 0, tzinfo=timezone.utc)
    assert parsed[1].end_time == datetime(2026, 12, 24, 3, 0, 0, tzinfo=timezone.utc)

    # Test "No reservations in the system" -> [] and raw exit_code/stderr on create failure
    calls: List[List[str]] = []

    def local_runner(
        _node_id: str, argv: Sequence[str], _timeout: float
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if "show" in argv:
            return subprocess.CompletedProcess(
                args=list(argv),
                returncode=0,
                stdout="No reservations in the system\n",
                stderr="",
            )
        return subprocess.CompletedProcess(
            args=list(argv),
            returncode=1,
            stdout="",
            stderr="Error creating the reservation: Access/permission denied",
        )

    adapter = Route2SlurmAdapter(cfg, runner=local_runner)
    assert adapter.list_maintenance_windows("node-3") == []
    assert calls[0][:2] == ["env", "TZ=UTC"]

    with pytest.raises(SlurmCommandError) as exc_info:
        adapter.create_maintenance_window(
            "node-3",
            reservation_name="labrack_maint_node3_202612240100",
            start_time=datetime(2026, 12, 24, 1, 0, 0, tzinfo=timezone.utc),
            duration_minutes=120,
            reason="C1/C2 cutover",
        )
    assert exc_info.value.exit_code == 1
    assert "Access/permission denied" in exc_info.value.raw_stderr
    assert "exit 1" in str(exc_info.value)


def test_admin_maintenance_lifecycle_guardrails_rbac_and_audit() -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    # Pre-seed a foreign read-only Slurm reservation on node-3
    foreign = RawMaintenanceWindow(
        reservation_name="manual_ops_check",
        node_id="node-3",
        start_time=now + timedelta(hours=10),
        end_time=now + timedelta(hours=11),
        duration_minutes=60,
        state="INACTIVE",
        flags=["MAINT", "SPEC_NODES"],
        reason="Manual ops check",
        is_labrack_managed=False,
    )
    app, _, store = _make_app(now=now, maintenance_windows=[foreign])
    client = TestClient(app)

    alice_web = _mint_token(app, node_id="node-3", local_username="alice", scope="cli", now=now)
    alice_agent = _mint_token(app, node_id="node-3", local_username="alice", scope="agent", now=now)
    alice_admin_agent = _mint_token(
        app, node_id="node-3", local_username="alice", scope="admin_agent", now=now
    )
    bob_web = _mint_token(app, node_id="node-3", local_username="bob", scope="cli", now=now)

    future_start = (now + timedelta(hours=4)).isoformat()
    valid_payload = {
        "start_time": future_start,
        "duration_minutes": 120,
        "reason": "C1/C2 Slurm cutover",
    }

    # 1. Strict RBAC across BOTH /api/v1/* and /api/*
    for prefix in ("/api/v1", "/api"):
        # Unauthenticated -> 401
        assert (
            client.post(f"{prefix}/admin/nodes/node-3/maintenance", json=valid_payload).status_code
            == 401
        )
        assert (
            client.delete(
                f"{prefix}/admin/nodes/node-3/maintenance/labrack_maint_node3_202612221600"
            ).status_code
            == 401
        )
        # Non-admin, agent, and admin_agent -> 403
        for tok in (bob_web, alice_agent, alice_admin_agent):
            hdr = {"Authorization": f"Bearer {tok}"}
            assert (
                client.post(
                    f"{prefix}/admin/nodes/node-3/maintenance",
                    json=valid_payload,
                    headers=hdr,
                ).status_code
                == 403
            )
            assert (
                client.delete(
                    f"{prefix}/admin/nodes/node-3/maintenance/labrack_maint_node3_202612221600",
                    headers=hdr,
                ).status_code
                == 403
            )

    admin_hdr = {"Authorization": f"Bearer {alice_web}"}

    # 2. Validation guardrails -> 422
    # Past start_time
    assert (
        client.post(
            "/api/v1/admin/nodes/node-3/maintenance",
            json={
                "start_time": (now - timedelta(minutes=5)).isoformat(),
                "duration_minutes": 60,
                "reason": "Past window",
            },
            headers=admin_hdr,
        ).status_code
        == 422
    )
    # Naive start_time (no tz)
    assert (
        client.post(
            "/api/v1/admin/nodes/node-3/maintenance",
            json={
                "start_time": "2026-12-24T01:00:00",
                "duration_minutes": 60,
                "reason": "Naive datetime",
            },
            headers=admin_hdr,
        ).status_code
        == 422
    )
    # Duration out of 15..10080
    for bad_dur in (14, 0, 10081):
        assert (
            client.post(
                "/api/v1/admin/nodes/node-3/maintenance",
                json={
                    "start_time": future_start,
                    "duration_minutes": bad_dur,
                    "reason": "Bad duration",
                },
                headers=admin_hdr,
            ).status_code
            == 422
        )
    # Invalid reason (empty, newline, >200 chars)
    for bad_reason in ("", "   ", "line1\nline2", "x" * 201):
        assert (
            client.post(
                "/api/v1/admin/nodes/node-3/maintenance",
                json={
                    "start_time": future_start,
                    "duration_minutes": 60,
                    "reason": bad_reason,
                },
                headers=admin_hdr,
            ).status_code
            == 422
        )

    # 3. Create LabRack MAINT window (succeeds even with foreign reservation present)
    create_res = client.post(
        "/api/v1/admin/nodes/node-3/maintenance",
        json=valid_payload,
        headers=admin_hdr,
    )
    assert create_res.status_code == 200
    created = create_res.json()
    assert created["node_id"] == "node-3"
    assert created["action"] == "create"
    res_name = created["maintenance_window"]["reservation_name"]
    assert res_name == "labrack_maint_node3_202612221600"
    assert created["maintenance_window"]["is_labrack_managed"] is True
    assert created["maintenance_window"]["flags"] == ["MAINT", "IGNORE_JOBS"]
    assert created["maintenance_window"]["reason"] == "C1/C2 Slurm cutover"
    assert created["audit_id"].startswith("aud_")

    # 4. Duplicate create on same node -> 409 Conflict (max 1 LabRack MAINT per node)
    dup_res = client.post(
        "/api/v1/admin/nodes/node-3/maintenance",
        json={
            "start_time": (now + timedelta(days=1)).isoformat(),
            "duration_minutes": 60,
            "reason": "Second window",
        },
        headers=admin_hdr,
    )
    assert dup_res.status_code == 409

    # 5. Appears in GET /api/v1/admin/inbox alongside read-only foreign reservation
    inbox = client.get("/api/v1/admin/inbox", headers=admin_hdr).json()
    preview_by_node = {p["node_id"]: p for p in inbox["drain_previews"]}
    node3_windows = {
        w["reservation_name"]: w for w in preview_by_node["node-3"]["maintenance_windows"]
    }
    assert res_name in node3_windows
    assert node3_windows[res_name]["is_labrack_managed"] is True
    assert node3_windows[res_name]["reason"] == "C1/C2 Slurm cutover"
    assert "manual_ops_check" in node3_windows
    assert node3_windows["manual_ops_check"]["is_labrack_managed"] is False

    # 6. Refuses deleting foreign non-LabRack reservation with 403
    foreign_del = client.delete(
        "/api/v1/admin/nodes/node-3/maintenance/manual_ops_check",
        headers=admin_hdr,
    )
    assert foreign_del.status_code == 403

    # 7. Cancel LabRack MAINT window via /api/* alias
    del_res = client.delete(
        f"/api/admin/nodes/node-3/maintenance/{res_name}",
        headers=admin_hdr,
    )
    assert del_res.status_code == 200
    del_body = del_res.json()
    assert del_body["action"] == "delete"
    assert del_body["reservation_name"] == res_name
    assert del_body["audit_id"].startswith("aud_")

    # Verify audit log recorded both actions (and not tagged as historical exclusive reservations)
    audit_rows = store.list_audit_log(limit=20)
    actions = [r.action for r in audit_rows]
    assert "node_maintenance_create" in actions
    assert "node_maintenance_delete" in actions
    audit_api = client.get("/api/v1/admin/audit", headers=admin_hdr).json()
    maint_entries = [
        e for e in audit_api["entries"] if e["action"].startswith("node_maintenance_")
    ]
    assert len(maint_entries) == 2
    assert all(e["historical"] is False for e in maint_entries)


def test_admin_inbox_maintenance_windows_fail_soft_on_offline_node() -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    win = RawMaintenanceWindow(
        reservation_name="labrack_maint_node3_202612240100",
        node_id="node-3",
        start_time=now + timedelta(days=2),
        end_time=now + timedelta(days=2, hours=2),
        duration_minutes=120,
        state="INACTIVE",
        flags=["MAINT", "IGNORE_JOBS"],
        reason="Healthy node maint",
        is_labrack_managed=True,
    )
    app, _, _ = _make_app(
        now=now,
        maintenance_windows=[win],
        unreachable_nodes=["node-1"],
    )
    alice_web = _mint_token(app, node_id="node-3", local_username="alice", scope="cli", now=now)
    res = TestClient(app).get(
        "/api/v1/admin/inbox", headers={"Authorization": f"Bearer {alice_web}"}
    )
    assert res.status_code == 200
    by_node = {p["node_id"]: p for p in res.json()["drain_previews"]}
    assert by_node["node-1"]["slurm_state"] == "unreachable"
    assert by_node["node-1"]["maintenance_windows"] == []
    assert len(by_node["node-3"]["maintenance_windows"]) == 1


def test_demo_app_preseeds_node3_maintenance_and_supports_live_create_cancel() -> None:
    app = build_demo_app()
    now = app.state.clock()
    alice_tok = _mint_token(app, node_id="node-1", local_username="alice_w1", scope="cli", now=now)
    hdr = {"Authorization": f"Bearer {alice_tok}"}
    client = TestClient(app)

    # Pre-seeded upcoming MAINT window on node-3
    inbox = client.get("/api/v1/admin/inbox", headers=hdr).json()
    by_node = {p["node_id"]: p for p in inbox["drain_previews"]}
    node3_wins = by_node["node-3"]["maintenance_windows"]
    assert len(node3_wins) == 1
    seeded = node3_wins[0]
    assert seeded["reservation_name"].startswith("labrack_maint_node3_")
    assert seeded["is_labrack_managed"] is True
    assert seeded["reason"] == "C1/C2 Slurm cutover"

    # Interactive create on node-1
    c_res = client.post(
        "/api/v1/admin/nodes/node-1/maintenance",
        json={
            "start_time": (now + timedelta(hours=6)).isoformat(),
            "duration_minutes": 90,
            "reason": "Demo driver update",
        },
        headers=hdr,
    )
    assert c_res.status_code == 200
    created_name = c_res.json()["maintenance_window"]["reservation_name"]

    # Interactive cancel of pre-seeded node-3 window
    d_res = client.delete(
        f"/api/v1/admin/nodes/node-3/maintenance/{seeded['reservation_name']}",
        headers=hdr,
    )
    assert d_res.status_code == 200

    # Verify inbox reflects live state
    inbox2 = client.get("/api/v1/admin/inbox", headers=hdr).json()
    by_node2 = {p["node_id"]: p for p in inbox2["drain_previews"]}
    assert by_node2["node-3"]["maintenance_windows"] == []
    assert [w["reservation_name"] for w in by_node2["node-1"]["maintenance_windows"]] == [
        created_name
    ]


def test_public_fleet_and_node_detail_expose_maintenance_windows_with_audit_reason() -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    win = RawMaintenanceWindow(
        reservation_name="labrack_maint_node3_202612241055",
        node_id="node-3",
        start_time=now + timedelta(hours=18),
        end_time=now + timedelta(hours=19, minutes=30),
        duration_minutes=90,
        state="INACTIVE",
        reason=None,
        is_labrack_managed=True,
    )
    app, _, store = _make_app(now=now, maintenance_windows=[win])
    store.append_audit_log(
        audit_id="aud-maint-pub-1",
        actor_user_id="u-alice",
        action="node_maintenance_create",
        node_id="node-3",
        target_id=win.reservation_name,
        reason="Update GPU shared memory pool",
        details={"node_id": "node-3"},
        created_at=now,
    )

    client = TestClient(app)
    fleet_res = client.get("/api/v1/fleet")
    assert fleet_res.status_code == 200
    nodes = {n["node_id"]: n for n in fleet_res.json()["nodes"]}
    assert nodes["node-1"]["maintenance_windows"] == []
    assert len(nodes["node-3"]["maintenance_windows"]) == 1
    pub_win = nodes["node-3"]["maintenance_windows"][0]
    assert set(pub_win.keys()) == {
        "reservation_name",
        "start_time",
        "end_time",
        "duration_minutes",
        "state",
        "reason",
    }
    assert pub_win["reservation_name"] == win.reservation_name
    assert pub_win["duration_minutes"] == 90
    assert pub_win["state"] == "INACTIVE"
    assert pub_win["reason"] == "Update GPU shared memory pool"

    node_res = client.get("/api/v1/nodes/node-3")
    assert node_res.status_code == 200
    assert node_res.json()["maintenance_windows"] == [pub_win]


def test_public_fleet_maintenance_query_failure_degrades_gracefully(monkeypatch) -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    app, slurm, _ = _make_app(now=now)

    def _boom(node_id: str):
        raise AdapterError(f"scontrol reservation timeout on {node_id}")

    monkeypatch.setattr(slurm, "list_maintenance_windows", _boom)

    res = TestClient(app).get("/api/v1/fleet")
    assert res.status_code == 200
    nodes = {n["node_id"]: n for n in res.json()["nodes"]}
    assert nodes["node-3"]["health"] == "online"
    assert nodes["node-3"]["maintenance_windows"] == []


def test_demo_app_exposes_preseeded_node3_maintenance_on_public_fleet() -> None:
    app = build_demo_app()
    res = TestClient(app).get("/api/v1/fleet")
    assert res.status_code == 200
    nodes = {n["node_id"]: n for n in res.json()["nodes"]}
    assert nodes["node-1"]["maintenance_windows"] == []
    assert len(nodes["node-3"]["maintenance_windows"]) == 1
    assert nodes["node-3"]["maintenance_windows"][0]["reason"] == "C1/C2 Slurm cutover"
