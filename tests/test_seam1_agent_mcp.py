"""Seam 1 black-box acceptance tests for Milestone 7 (#10 AI Agent HTTP API & Optional MCP Wrapper)."""

from __future__ import annotations

import builtins
import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import httpx
import pytest
from fastapi.testclient import TestClient

from labrack.adapters import (
    AdapterError,
    FakeIdentityVerifierAdapter,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
)
from labrack.api import create_app
from labrack.api.routers.agent import router as agent_router
from labrack.config import UserIdentityConfig, load_config
from labrack.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
)
from labrack.services.fairshare import FairshareService
from labrack.services.nice_reconciler import NiceReconciler
from labrack.store import NotificationRecord, OperationalStore
from labrack.cli import main as lab_cli_main
from labrack.client import LabApiClient, LabApiError

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
INITIAL_NOW = datetime(2026, 12, 10, 4, 0, 0, tzinfo=timezone.utc)

PRIVATE_MARKERS = (
    "SECRET_AGENT_RUN_KEY_4242",
    "SECRET_BOB_PRIVATE_KEY_9911",
    "/home/alice/secret_exp/run_private.sh",
    "/home/alice/secret_exp",
    "/home/alice_w1/secret_w1/train_w1.sh",
    "/home/alice_w1/secret_w1",
    "/home/alice_w1/logs/job101.out",
    "/home/alice_w1/logs/job101.err",
    "/home/bob/private_proj/secret_cmd.py",
    "/home/bob/private_proj",
    "/home/bob/logs/job301.out",
    "/home/bob/logs/job301.err",
)


class MutableClock:
    """Deterministic controllable UTC clock for Seam 1 acceptance tests."""

    def __init__(self, current: datetime = INITIAL_NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _make_assertion(
    *,
    node_id: str,
    local_username: str,
    issued_at: datetime,
    nonce: str,
    uid: int = 1001,
    mechanism: str = "so_peercred",
) -> Dict[str, Any]:
    proof = FakeIdentityVerifierAdapter.make_proof(
        node_id=node_id,
        local_username=local_username,
        nonce=nonce,
        issued_at=issued_at,
        uid=uid,
    )
    return {
        "node_id": node_id,
        "local_username": local_username,
        "uid": uid,
        "issued_at": issued_at.isoformat(),
        "nonce": nonce,
        "proof": proof,
        "mechanism": mechanism,
    }


def _make_harness(
    *,
    allow_web_submit: bool = True,
    max_submit_jobs_per_user: int = 5,
    extra_users: Sequence[UserIdentityConfig] = (),
    extra_jobs: Sequence[RawSlurmJob] = (),
    extra_reservations: Sequence[RawSlurmReservation] = (),
    allow_all_paths: bool = False,
):
    clock = MutableClock()
    config = load_config(EXAMPLE_CONFIG_PATH)
    config.policy.allow_web_submit = allow_web_submit
    config.policy.max_submit_jobs_per_user = max_submit_jobs_per_user
    if extra_users:
        config.users = list(config.users) + list(extra_users)

    base_jobs = [
        RawSlurmJob(
            job_id="101",
            node_id="node-1",
            local_username="alice_w1",
            qos="normal",
            raw_state="RUNNING",
            gpu_count=1,
            allocated_gpu_indices=[0],
            cpus=22,
            mem_gb=200.0,
            walltime_limit_minutes=720,
            elapsed_minutes=60,
            submitted_at=INITIAL_NOW - timedelta(hours=2),
            started_at=INITIAL_NOW - timedelta(hours=1),
            work_dir="/home/alice_w1/secret_w1",
            script_path="/home/alice_w1/secret_w1/train_w1.sh",
            command="bash train_w1.sh --token SECRET_AGENT_RUN_KEY_4242",
            stdout_path="/home/alice_w1/logs/job101.out",
            stderr_path="/home/alice_w1/logs/job101.err",
        ),
        RawSlurmJob(
            job_id="201",
            node_id="node-2",
            local_username="alicex",
            qos="normal",
            raw_state="PENDING",
            raw_reason="Priority",
            gpu_count=1,
            cpus=10,
            mem_gb=160.0,
            walltime_limit_minutes=360,
            submitted_at=INITIAL_NOW - timedelta(minutes=25),
            estimated_start_at=INITIAL_NOW + timedelta(minutes=45),
            priority=1000,
            work_dir="/home/alice/secret_exp",
            script_path="/home/alice/secret_exp/run_private.sh",
            command="python train.py --secret SECRET_AGENT_RUN_KEY_4242",
        ),
        RawSlurmJob(
            job_id="301",
            node_id="node-3",
            local_username="bob",
            qos="normal",
            raw_state="RUNNING",
            gpu_count=1,
            allocated_gpu_indices=[0],
            cpus=30,
            mem_gb=58.0,
            walltime_limit_minutes=1440,
            elapsed_minutes=120,
            submitted_at=INITIAL_NOW - timedelta(hours=3),
            started_at=INITIAL_NOW - timedelta(hours=2),
            work_dir="/home/bob/private_proj",
            script_path="/home/bob/private_proj/secret_cmd.py",
            command="python secret_cmd.py --key SECRET_BOB_PRIVATE_KEY_9911",
            stdout_path="/home/bob/logs/job301.out",
            stderr_path="/home/bob/logs/job301.err",
        ),
        RawSlurmJob(
            job_id="302",
            node_id="node-3",
            local_username="alice",
            qos="normal",
            raw_state="PENDING",
            raw_reason="Resources",
            gpu_count=1,
            cpus=30,
            mem_gb=58.0,
            walltime_limit_minutes=360,
            submitted_at=INITIAL_NOW - timedelta(minutes=20),
            estimated_start_at=INITIAL_NOW + timedelta(minutes=30),
            priority=1200,
            work_dir="/home/alice/secret_exp",
            script_path="/home/alice/secret_exp/run_private.sh",
        ),
        RawSlurmJob(
            job_id="303",
            node_id="node-3",
            local_username="carol_c",
            qos="normal",
            raw_state="PENDING",
            raw_reason="Priority",
            gpu_count=1,
            cpus=30,
            mem_gb=58.0,
            walltime_limit_minutes=180,
            submitted_at=INITIAL_NOW - timedelta(minutes=10),
            priority=900,
        ),
    ]

    reservations = [
        RawSlurmReservation(
            reservation_name="deadline-sprint",
            node_id="node-3",
            local_usernames=["alice", "bob"],
            gpu_count=1,
            gpu_indices=[2],
            whole_node=False,
            start_time=INITIAL_NOW - timedelta(hours=1),
            end_time=INITIAL_NOW + timedelta(days=1),
            flags=["IGNORE_JOBS"],
            reason="Camera-ready run",
        ),
        *extra_reservations,
    ]

    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(
                node_id="node-1",
                slurm_state="mixed",
                cpus_total=44,
                cpus_allocated=22,
                mem_total_gb=400,
                mem_allocated_gb=200,
                gpus_total=2,
                gpus_allocated=1,
            ),
            RawSlurmNode(
                node_id="node-2",
                slurm_state="idle",
                cpus_total=30,
                cpus_allocated=0,
                mem_total_gb=480,
                mem_allocated_gb=0,
                gpus_total=3,
                gpus_allocated=0,
            ),
            RawSlurmNode(
                node_id="node-3",
                slurm_state="mixed",
                cpus_total=120,
                cpus_allocated=30,
                mem_total_gb=232,
                mem_allocated_gb=58,
                gpus_total=4,
                gpus_allocated=1,
            ),
        ],
        jobs=base_jobs + list(extra_jobs),
        reservations=reservations,
        max_submit_jobs_per_user=max_submit_jobs_per_user,
        allow_all_paths=allow_all_paths,
        clock=clock,
    )

    for node_id, local_user in (
        ("node-1", "alice_w1"),
        ("node-2", "alicex"),
        ("node-3", "alice"),
        ("node-1", "bob"),
        ("node-2", "bob_lab"),
        ("node-3", "bob"),
        ("node-1", "carol"),
        ("node-2", "carol"),
        ("node-3", "carol_c"),
    ):
        slurm.register_path(node_id, local_user, f"/home/{local_user}/proj")
        slurm.register_path(
            node_id, local_user, f"/home/{local_user}/proj/train.sh"
        )
    slurm.register_path("node-3", "alice", "/home/alice/secret_exp")
    slurm.register_path(
        "node-3", "alice", "/home/alice/secret_exp/run_private.sh"
    )

    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-1",
                sampled_at=INITIAL_NOW - timedelta(seconds=10),
                cpu_observed_pct=30.0,
                mem_observed_used_gb=100.0,
                mem_total_gb=451.0,
                gpus=[
                    RawGpuTelemetry(
                        index=0,
                        model="RTX 4090",
                        compute_utilization_pct=85.0,
                        vram_used_gb=18.0,
                        vram_total_gb=24.0,
                        power_watts=350.0,
                        power_limit_watts=450.0,
                    ),
                    RawGpuTelemetry(
                        index=1,
                        model="RTX 4090",
                        compute_utilization_pct=0.0,
                        vram_used_gb=0.1,
                        vram_total_gb=24.0,
                        power_watts=20.0,
                        power_limit_watts=450.0,
                    ),
                ],
            ),
            RawNodeTelemetry(
                node_id="node-2",
                sampled_at=INITIAL_NOW - timedelta(seconds=10),
                cpu_observed_pct=5.0,
                mem_observed_used_gb=20.0,
                mem_total_gb=515.0,
                gpus=[
                    RawGpuTelemetry(
                        index=idx,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=0.0,
                        vram_used_gb=0.1,
                        vram_total_gb=48.0,
                        power_watts=22.0,
                        power_limit_watts=300.0,
                    )
                    for idx in range(3)
                ],
            ),
            RawNodeTelemetry(
                node_id="node-3",
                sampled_at=INITIAL_NOW - timedelta(seconds=5),
                cpu_observed_pct=25.0,
                mem_observed_used_gb=64.0,
                mem_total_gb=257.0,
                gpus=[
                    RawGpuTelemetry(
                        index=0,
                        model="RTX 6000D",
                        compute_utilization_pct=80.0,
                        vram_used_gb=40.0,
                        vram_total_gb=86.0,
                        power_watts=410.0,
                        power_limit_watts=600.0,
                    ),
                    *[
                        RawGpuTelemetry(
                            index=idx,
                            model="RTX 6000D",
                            compute_utilization_pct=0.0,
                            vram_used_gb=0.2,
                            vram_total_gb=86.0,
                            power_watts=30.0,
                            power_limit_watts=600.0,
                        )
                        for idx in range(1, 4)
                    ],
                ],
            ),
        ]
    )

    notifier = InMemoryPrivateNotifier()
    store = OperationalStore(sqlite_path=None, clock=clock)
    app = create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=notifier,
        clock=clock,
        store=store,
        static_dir=None,
    )
    app.include_router(agent_router, prefix="/api/v1")
    app.include_router(agent_router, prefix="/api")

    client = TestClient(app)
    return {
        "app": app,
        "client": client,
        "config": config,
        "slurm": slurm,
        "telemetry": telemetry,
        "notifier": notifier,
        "store": store,
        "clock": clock,
    }


def _mint_bearer_token(
    client: TestClient,
    clock: MutableClock,
    *,
    node_id: str,
    local_username: str,
    scope: str,
    label: str,
    nonce: str,
    uid: int = 1001,
) -> Dict[str, Any]:
    resp = client.post(
        "/api/v1/auth/tokens",
        json={
            "scope": scope,
            "label": label,
            "assertion": _make_assertion(
                node_id=node_id,
                local_username=local_username,
                issued_at=clock(),
                nonce=nonce,
                uid=uid,
            ),
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _assert_no_private_leak(payload: Any) -> None:
    serialized = json.dumps(payload, sort_keys=True)
    for marker in PRIVATE_MARKERS:
        assert marker not in serialized, f"Private marker leaked in payload: {marker}"
    for key in ('"command"', '"script_path"', '"work_dir"', '"stdout_path"', '"stderr_path"'):
        assert key not in serialized, f"Private key leaked in payload: {key}"


# ---------------------------------------------------------------------------
# 1. Owner scoping, cross-node alias merging & identical human quotas
# ---------------------------------------------------------------------------


def test_agent_endpoints_require_auth_and_merge_cross_node_aliases() -> None:
    h = _make_harness()
    client: TestClient = h["client"]
    clock: MutableClock = h["clock"]

    # Unauthenticated calls must return 401.
    assert client.get("/api/v1/agent/status").status_code == 401
    assert client.get("/api/v1/agent/explain/node-3/302").status_code == 401
    assert (
        client.post(
            "/api/v1/agent/jobs",
            json={"node_id": "node-1", "work_dir": "/home/alice_w1/proj", "command": "python t.py"},
        ).status_code
        == 401
    )
    assert client.delete("/api/v1/agent/jobs/node-3/302").status_code == 401

    # Invalid / malformed Bearer tokens return 401.
    assert (
        client.get(
            "/api/v1/agent/status",
            headers={"Authorization": "Bearer lab_agt_nonexistent"},
        ).status_code
        == 401
    )

    # Mint scope="agent" token for alice via node-3 OS identity assertion.
    tok = _mint_bearer_token(
        client,
        clock,
        node_id="node-3",
        local_username="alice",
        scope="agent",
        label="alice-research-agent",
        nonce="agt-alice-1",
        uid=1001,
    )
    assert tok["token"].startswith("lab_agt_")
    assert tok["scope"] == "agent"
    assert tok["user"]["user_id"] == "alice"

    alice_headers = {"Authorization": f"Bearer {tok['token']}"}

    # Verify /auth/me reflects owner & agent scope.
    me = client.get("/api/v1/auth/me", headers=alice_headers)
    assert me.status_code == 200
    me_body = me.json()
    assert me_body["authenticated"] is True
    assert me_body["user"]["user_id"] == "alice"
    assert me_body["scope"] == "agent"
    assert me_body["auth_kind"] == "bearer"

    # /agent/status merges alice's cross-node aliases (alice_w1, alicex, alice) and excludes bob/carol.
    status_resp = client.get("/api/v1/agent/status", headers=alice_headers)
    assert status_resp.status_code == 200
    status_body = status_resp.json()
    _assert_no_private_leak(status_body)

    assert status_body["owner"]["user_id"] == "alice"
    assert status_body["auth_scope"] == "agent"
    assert {j["job_id"] for j in status_body["my_running_jobs"]} == {"101"}
    assert {j["job_id"] for j in status_body["my_pending_jobs"]} == {"201", "302"}
    assert {j["job_id"] for j in status_body["my_jobs"]} == {"101", "201", "302"}
    assert status_body["fairshare"]["user_id"] == "alice"
    assert len(status_body["fleet"]["nodes"]) == 3

    # Revoking the token via alice's CLI token immediately invalidates agent access.
    cli_tok = _mint_bearer_token(
        client,
        clock,
        node_id="node-3",
        local_username="alice",
        scope="cli",
        label="alice-cli",
        nonce="cli-alice-1",
        uid=1001,
    )
    rev = client.delete(
        f"/api/v1/auth/tokens/{tok['token_id']}",
        headers={"Authorization": f"Bearer {cli_tok['token']}"},
    )
    assert rev.status_code == 200
    assert client.get("/api/v1/agent/status", headers=alice_headers).status_code == 401


def test_agent_job_submission_enforces_identical_quotas_defaults_vram_and_reservation() -> None:
    # Bob starts with 1 active normal job on node-3 (job 301). Set MaxSubmitJobsPerUser = 2.
    h = _make_harness(max_submit_jobs_per_user=2)
    client: TestClient = h["client"]
    clock: MutableClock = h["clock"]
    slurm: FakeSlurmAdapter = h["slurm"]

    bob_tok = _mint_bearer_token(
        client,
        clock,
        node_id="node-3",
        local_username="bob",
        scope="agent",
        label="bob-agent",
        nonce="agt-bob-1",
        uid=1002,
    )
    carol_tok = _mint_bearer_token(
        client,
        clock,
        node_id="node-3",
        local_username="carol_c",
        scope="agent",
        label="carol-agent",
        nonce="agt-carol-1",
        uid=1003,
    )
    bob_headers = {"Authorization": f"Bearer {bob_tok['token']}"}
    carol_headers = {"Authorization": f"Bearer {carol_tok['token']}"}

    # 1. Proportional per-GPU CPU/RAM defaults + active Exclusive Reservation auto-attach on node-3.
    # node-3: allocatable_cpus=120 / 4 = 30 cpus/gpu; allocatable_mem_gb=232 / 4 = 58.0 GB/gpu.
    # Bob is listed on active reservation "deadline-sprint" (1 GPU on node-3).
    sub1 = client.post(
        "/api/v1/agent/jobs",
        headers=bob_headers,
        json={
            "walltime_minutes": 30,
            "node_id": "node-3",
            "gpu_count": 1,
            "qos": "normal",
            "work_dir": "/home/bob/proj",
            "command": "python train.py --epochs 10",
            "min_vram_gb": 80,
        },
    )
    assert sub1.status_code == 200, sub1.text
    body1 = sub1.json()
    assert body1["local_username"] == "bob"
    assert body1["cpus"] == 24
    assert body1["mem_gb"] == 46.0
    assert body1["proportional_defaults_applied"] is True
    assert body1["reservation_name"] == "deadline-sprint"
    assert body1["job"]["owner"]["user_id"] == "bob"
    assert body1["job"]["reservation_name"] == "deadline-sprint"

    # 2. MaxSubmitJobsPerUser (2) now reached for bob in normal QOS on node-3 (301 + sub1).
    quota_exceeded = client.post(
        "/api/v1/agent/jobs",
        headers=bob_headers,
        json={
            "walltime_minutes": 30,
            "node_id": "node-3",
            "gpu_count": 1,
            "qos": "normal",
            "work_dir": "/home/bob/proj",
            "command": "python train2.py",
        },
    )
    assert quota_exceeded.status_code == 400
    assert "QOSMaxJobsPerUserLimit" in quota_exceeded.json()["detail"]

    # 3. Carol is NOT on deadline-sprint -> no reservation auto-attach; explicit node-2 alias bob_lab works.
    carol_sub = client.post(
        "/api/v1/agent/jobs",
        headers=carol_headers,
        json={
            "walltime_minutes": 30,
            "node_id": "node-3",
            "gpu_count": 1,
            "qos": "normal",
            "work_dir": "/home/carol_c/proj",
            "script_path": "/home/carol_c/proj/train.sh",
        },
    )
    assert carol_sub.status_code == 200, carol_sub.text
    assert carol_sub.json()["local_username"] == "carol_c"
    assert carol_sub.json()["reservation_name"] is None

    # 4. Cross-node alias resolution on node-2 (bob -> bob_lab) + explicit CPU/RAM overrides.
    bob_n2 = client.post(
        "/api/v1/agent/jobs",
        headers=bob_headers,
        json={
            "walltime_minutes": 30,
            "node_id": "node-2",
            "gpu_count": 2,
            "cpus": 16,
            "mem_gb": 128.0,
            "qos": "normal",
            "work_dir": "/home/bob_lab/proj",
            "command": "torchrun --nproc_per_node=2 train.py",
        },
    )
    assert bob_n2.status_code == 200, bob_n2.text
    assert bob_n2.json()["local_username"] == "bob_lab"
    assert bob_n2.json()["cpus"] == 16
    assert bob_n2.json()["mem_gb"] == 128.0
    assert bob_n2.json()["proportional_defaults_applied"] is False

    # 5. min_vram_gb exceeding workstation physical per-GPU VRAM (node-1 has 24 GB) -> 400 immediately.
    vram_err = client.post(
        "/api/v1/agent/jobs",
        headers=bob_headers,
        json={
            "walltime_minutes": 30,
            "node_id": "node-1",
            "gpu_count": 1,
            "min_vram_gb": 48.0,
            "qos": "normal",
            "work_dir": "/home/bob/proj",
            "command": "python big_model.py",
        },
    )
    assert vram_err.status_code == 400
    assert "VRAM" in vram_err.json()["detail"]

    # 6. Walltime bounds & dev QOS bounds.
    dev_wall_err = client.post(
        "/api/v1/agent/jobs",
        headers=bob_headers,
        json={
            "node_id": "node-1",
            "gpu_count": 1,
            "qos": "dev",
            "walltime_minutes": 180,
            "work_dir": "/home/bob/proj",
            "command": "python debug.py",
        },
    )
    assert dev_wall_err.status_code == 400

    dev_gpu_err = client.post(
        "/api/v1/agent/jobs",
        headers=bob_headers,
        json={
            "node_id": "node-1",
            "gpu_count": 2,
            "qos": "dev",
            "walltime_minutes": 30,
            "work_dir": "/home/bob/proj",
            "command": "python debug.py",
        },
    )
    assert dev_gpu_err.status_code == 400

    normal_wall_err = client.post(
        "/api/v1/agent/jobs",
        headers=bob_headers,
        json={
            "node_id": "node-1",
            "gpu_count": 1,
            "qos": "normal",
            "walltime_minutes": 5000,
            "work_dir": "/home/bob/proj",
            "command": "python long_run.py",
        },
    )
    assert normal_wall_err.status_code == 400

    # 7. Non-admin bob cannot submit priority or long QOS directly -> 403.
    for restricted_qos in ("priority", "long"):
        qos_err = client.post(
            "/api/v1/agent/jobs",
            headers=bob_headers,
            json={
                "walltime_minutes": 30,
                "node_id": "node-1",
                "gpu_count": 1,
                "qos": restricted_qos,
                "work_dir": "/home/bob/proj",
                "command": "python run.py",
            },
        )
        assert qos_err.status_code == 403

    # 8. Invalid work_dir -> 400; unknown node -> 404.
    bad_path = client.post(
        "/api/v1/agent/jobs",
        headers=bob_headers,
        json={
            "walltime_minutes": 30,
            "node_id": "node-1",
            "gpu_count": 1,
            "qos": "normal",
            "work_dir": "/home/bob/nonexistent",
            "command": "python run.py",
        },
    )
    assert bad_path.status_code == 400

    unknown_node = client.post(
        "/api/v1/agent/jobs",
        headers=bob_headers,
        json={
            "walltime_minutes": 30,
            "node_id": "node-99",
            "gpu_count": 1,
            "qos": "normal",
            "work_dir": "/tmp",
            "command": "python run.py",
        },
    )
    assert unknown_node.status_code == 404

    # Confirm Slurm adapter received the exact bob submissions.
    assert any(
        j.job_id == body1["job"]["job_id"] and j.local_username == "bob"
        for j in slurm.list_jobs("node-3")
    )


def test_agent_allow_web_submit_false_and_unmapped_node_account_rejected_403() -> None:
    # allow_web_submit=False must return 403 on POST /agent/jobs while read-only & cancel still work.
    h = _make_harness(allow_web_submit=False)
    client: TestClient = h["client"]
    clock: MutableClock = h["clock"]

    alice_tok = _mint_bearer_token(
        client,
        clock,
        node_id="node-3",
        local_username="alice",
        scope="agent",
        label="alice-agent",
        nonce="agt-alice-policy",
        uid=1001,
    )
    headers = {"Authorization": f"Bearer {alice_tok['token']}"}

    blocked = client.post(
        "/api/v1/agent/jobs",
        headers=headers,
        json={
            "walltime_minutes": 30,
            "node_id": "node-3",
            "gpu_count": 1,
            "qos": "normal",
            "work_dir": "/home/alice/secret_exp",
            "command": "python train.py",
        },
    )
    assert blocked.status_code == 403
    assert "allow_web_submit" in blocked.json()["detail"]

    # Read-only status & explain remain available.
    assert client.get("/api/v1/agent/status", headers=headers).status_code == 200
    assert client.get("/api/v1/agent/explain/node-3/302", headers=headers).status_code == 200

    # User mapped only on node-1 cannot submit via agent on node-3 -> 403.
    h2 = _make_harness(
        extra_users=[
            UserIdentityConfig(
                user_id="dave",
                display_name="Dave",
                aliases={"node-1": "dave_w1"},
                is_admin=False,
            )
        ]
    )
    dave_tok = _mint_bearer_token(
        h2["client"],
        h2["clock"],
        node_id="node-1",
        local_username="dave_w1",
        scope="agent",
        label="dave-agent",
        nonce="agt-dave-1",
        uid=1004,
    )
    dave_resp = h2["client"].post(
        "/api/v1/agent/jobs",
        headers={"Authorization": f"Bearer {dave_tok['token']}"},
        json={
            "walltime_minutes": 30,
            "node_id": "node-3",
            "gpu_count": 1,
            "qos": "normal",
            "work_dir": "/home/dave/proj",
            "command": "python train.py",
        },
    )
    assert dave_resp.status_code == 403


# ---------------------------------------------------------------------------
# 2. Cross-user & Admin/privileged endpoint rejection (even for admin users!)
# ---------------------------------------------------------------------------


def test_agent_scope_rejected_403_on_privileged_and_cross_user_endpoints_even_for_admin() -> None:
    h = _make_harness()
    client: TestClient = h["client"]
    clock: MutableClock = h["clock"]
    store: OperationalStore = h["store"]

    # Seed a private inbox notification and a job template for alice.
    store.create_notification(
        NotificationRecord(
            message_id="msg_alice_1",
            recipient_user_id="alice",
            channel="inbox",
            category="walltime_warning",
            title="Job approaching walltime",
            body="Job 101 has 10m remaining.",
            deep_link="/jobs/node-1/101",
            action_type=None,
            action_payload={},
            status="unread",
            created_at=INITIAL_NOW,
        )
    )

    # Mint CLI token first to create a template via /api/v1/jobs, plus an agent token for ADMIN alice.
    alice_cli = _mint_bearer_token(
        client,
        clock,
        node_id="node-3",
        local_username="alice",
        scope="cli",
        label="alice-cli",
        nonce="cli-alice-tpl",
        uid=1001,
    )
    cli_headers = {"Authorization": f"Bearer {alice_cli['token']}"}
    sub_tpl = client.post(
        "/api/v1/jobs",
        headers=cli_headers,
        json={
            "walltime_minutes": 30,
            "node_id": "node-3",
            "gpu_count": 1,
            "qos": "normal",
            "work_dir": "/home/alice/secret_exp",
            "script_path": "/home/alice/secret_exp/run_private.sh",
        },
    )
    assert sub_tpl.status_code == 200
    template_id = sub_tpl.json()["template_id"]

    # Admin alice's scope="agent" token!
    alice_agent = _mint_bearer_token(
        client,
        clock,
        node_id="node-3",
        local_username="alice",
        scope="agent",
        label="alice-admin-agent",
        nonce="agt-alice-admin",
        uid=1001,
    )
    alice_agt_headers = {"Authorization": f"Bearer {alice_agent['token']}"}

    # Bob's scope="agent" token.
    bob_agent = _mint_bearer_token(
        client,
        clock,
        node_id="node-3",
        local_username="bob",
        scope="agent",
        label="bob-agent",
        nonce="agt-bob-priv",
        uid=1002,
    )
    bob_agt_headers = {"Authorization": f"Bearer {bob_agent['token']}"}

    # EVEN admin user's agent token must receive 403 on token/session/inbox/my-history endpoints.
    forbidden_for_admin_agent = [
        ("GET", "/api/v1/auth/tokens", None),
        ("GET", "/api/v1/auth/sessions", None),
        (
            "POST",
            "/api/v1/auth/tokens",
            {"scope": "cli", "label": "escalated-cli"},
        ),
        ("DELETE", f"/api/v1/auth/tokens/{alice_cli['token_id']}", None),
        ("DELETE", f"/api/v1/auth/sessions/{alice_cli['token_id']}", None),
        ("GET", "/api/v1/inbox", None),
        ("POST", "/api/v1/inbox/msg_alice_1/read", None),
        ("POST", "/api/v1/inbox/msg_alice_1/snooze", {"minutes": 30}),
        ("POST", "/api/v1/inbox/msg_alice_1/dismiss", None),
        ("POST", "/api/v1/inbox/msg_alice_1/action", {"confirm": True}),
        ("GET", "/api/v1/me/notifications", None),
        ("PUT", "/api/v1/me/notifications", {"inbox_enabled": True, "enabled_channels": ["inbox"]}),
        ("GET", "/api/v1/my/jobs", None),
        ("GET", "/api/v1/my/history", None),
        ("POST", f"/api/v1/my/history/{template_id}/rerun", None),
    ]
    for method, path, body in forbidden_for_admin_agent:
        resp = client.request(method, path, headers=alice_agt_headers, json=body)
        assert resp.status_code == 403, f"Expected 403 on {method} {path}, got {resp.status_code}: {resp.text}"

    # Cross-user cancel via agent endpoint is 403 for BOTH non-admin bob and admin alice's agent token!
    bob_cancel_alice = client.delete("/api/v1/agent/jobs/node-3/302", headers=bob_agt_headers)
    assert bob_cancel_alice.status_code == 403

    alice_cancel_bob = client.delete("/api/v1/agent/jobs/node-3/301", headers=alice_agt_headers)
    assert alice_cancel_bob.status_code == 403


# ---------------------------------------------------------------------------
# 3. Owner cancel & immutable audit log
# ---------------------------------------------------------------------------


def test_agent_owner_cancel_writes_immutable_audit_log_and_updates_slurm() -> None:
    h = _make_harness()
    client: TestClient = h["client"]
    clock: MutableClock = h["clock"]
    slurm: FakeSlurmAdapter = h["slurm"]
    store: OperationalStore = h["store"]

    alice_tok = _mint_bearer_token(
        client,
        clock,
        node_id="node-1",
        local_username="alice_w1",
        scope="agent",
        label="alice-agent",
        nonce="agt-alice-cancel",
        uid=1001,
    )
    headers = {"Authorization": f"Bearer {alice_tok['token']}"}

    # Cancel alice's cross-node running job 101 on node-1 (local_username=alice_w1).
    resp = client.delete("/api/v1/agent/jobs/node-1/101", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["cancelled"] is True
    assert body["node_id"] == "node-1"
    assert body["job_id"] == "101"
    assert body["audit_id"].startswith("aud_")

    job_after = slurm.get_job("node-1", "101")
    assert job_after is not None
    assert job_after.raw_state == "CANCELLED"

    audits = store.list_audit_log(limit=20)
    matching = [a for a in audits if a.audit_id == body["audit_id"]]
    assert len(matching) == 1
    entry = matching[0]
    assert entry.actor_user_id == "alice"
    assert entry.action == "job_cancel"
    assert entry.node_id == "node-1"
    assert entry.target_id == "101"

    # Second cancel on already terminal job returns 400; missing job returns 404.
    assert client.delete("/api/v1/agent/jobs/node-1/101", headers=headers).status_code == 400
    assert client.delete("/api/v1/agent/jobs/node-1/99999", headers=headers).status_code == 404


# ---------------------------------------------------------------------------
# 4. Read-only status, wait-explanation, 404/503 & zero private leakage
# ---------------------------------------------------------------------------


def test_agent_explain_plain_language_fairshare_zero_leak_404_and_503() -> None:
    h = _make_harness()
    client: TestClient = h["client"]
    clock: MutableClock = h["clock"]
    slurm: FakeSlurmAdapter = h["slurm"]
    store: OperationalStore = h["store"]

    # Give alice some decayed Fairshare GPU-hours so Fairshare explanation is populated.
    store.upsert_fairshare_accumulator(
        user_id="alice",
        decayed_gpu_minutes=24.0 * 60.0,
        last_updated_at=clock(),
    )

    alice_tok = _mint_bearer_token(
        client,
        clock,
        node_id="node-3",
        local_username="alice",
        scope="agent",
        label="alice-agent",
        nonce="agt-alice-exp",
        uid=1001,
    )
    bob_tok = _mint_bearer_token(
        client,
        clock,
        node_id="node-3",
        local_username="bob",
        scope="agent",
        label="bob-agent",
        nonce="agt-bob-exp",
        uid=1002,
    )
    alice_headers = {"Authorization": f"Bearer {alice_tok['token']}"}
    bob_headers = {"Authorization": f"Bearer {bob_tok['token']}"}

    # Owner explains pending job 302 -> includes plain-language explanation, Fairshare summary, and zero private fields.
    own_exp = client.get("/api/v1/agent/explain/node-3/302", headers=alice_headers)
    assert own_exp.status_code == 200, own_exp.text
    own_body = own_exp.json()
    _assert_no_private_leak(own_body)
    assert own_body["job"]["job_id"] == "302"
    assert own_body["queue_position"] == 1
    assert own_body["estimated_window"] == "in ~30m"
    assert own_body["state_explanation"]["headline"]
    assert own_body["fairshare_explanation"]
    assert own_body["fairshare_summary"]["user_id"] == "alice"
    assert "302" in own_body["plain_language_summary"]
    assert "Queue position: #1." in own_body["plain_language_summary"]

    # Bob explains Alice's job 302 -> zero private fields AND Bob must NOT receive Alice's fairshare_summary.
    other_exp = client.get("/api/v1/agent/explain/node-3/302", headers=bob_headers)
    assert other_exp.status_code == 200, other_exp.text
    other_body = other_exp.json()
    _assert_no_private_leak(other_body)
    assert other_body["fairshare_summary"] is None
    assert other_body["fairshare_explanation"]

    # Bob explains Bob's own running job 301 -> zero private command/script/stdout/stderr fields leaked.
    bob_own_exp = client.get("/api/v1/agent/explain/node-3/301", headers=bob_headers)
    assert bob_own_exp.status_code == 200
    _assert_no_private_leak(bob_own_exp.json())
    assert bob_own_exp.json()["fairshare_summary"]["user_id"] == "bob"

    # Missing job or unknown workstation -> 404.
    assert client.get("/api/v1/agent/explain/node-3/99999", headers=alice_headers).status_code == 404
    assert client.get("/api/v1/agent/explain/node-unknown/302", headers=alice_headers).status_code == 404

    # Slurm outage -> 503 without leaking internal exception diagnostics, and /agent/status degrades cleanly.
    slurm.set_node_unreachable("node-3", True)
    try:
        outage_exp = client.get("/api/v1/agent/explain/node-3/302", headers=alice_headers)
        assert outage_exp.status_code == 503
        assert outage_exp.json()["detail"] == "Job status temporarily unavailable"
        assert "Slurm controller unreachable" not in outage_exp.text

        outage_status = client.get("/api/v1/agent/status", headers=alice_headers)
        assert outage_status.status_code == 200
        st_body = outage_status.json()
        assert "node-3" in st_body["unavailable_node_ids"]

        outage_submit = client.post(
            "/api/v1/agent/jobs",
            headers=alice_headers,
            json={
                "walltime_minutes": 30,
                "node_id": "node-3",
                "gpu_count": 1,
                "work_dir": "/home/alice/secret_exp",
                "command": "python train.py",
            },
        )
        assert outage_submit.status_code == 503
    finally:
        slurm.set_node_unreachable("node-3", False)

    # Explicit AdapterError with internal IP/secret message also returns sanitized 503.
    class _DiagnosticErrorSlurm:
        def __init__(self, inner: FakeSlurmAdapter) -> None:
            self._inner = inner

        def get_job(self, node_id: str, job_id: str):
            raise AdapterError("INTERNAL_HOST_10.42.99.7_SECRET_DIAGNOSTIC")

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    h["app"].state.fleet_service._slurm = _DiagnosticErrorSlurm(slurm)
    err_resp = client.get("/api/v1/agent/explain/node-3/302", headers=alice_headers)
    assert err_resp.status_code == 503
    assert "INTERNAL_HOST_10.42.99.7_SECRET_DIAGNOSTIC" not in err_resp.text


# ---------------------------------------------------------------------------
# 5. Dual route parity (/api/v1/agent/* and /api/agent/*)
# ---------------------------------------------------------------------------


def test_agent_dual_route_parity() -> None:
    h = _make_harness()
    client: TestClient = h["client"]
    clock: MutableClock = h["clock"]

    bob_tok = _mint_bearer_token(
        client,
        clock,
        node_id="node-3",
        local_username="bob",
        scope="agent",
        label="bob-parity",
        nonce="agt-bob-parity",
        uid=1002,
    )
    headers = {"Authorization": f"Bearer {bob_tok['token']}"}

    # GET /status parity
    s_v1 = client.get("/api/v1/agent/status", headers=headers)
    s_unv = client.get("/api/agent/status", headers=headers)
    assert s_v1.status_code == s_unv.status_code == 200
    assert s_v1.json() == s_unv.json()

    # GET /explain/{node}/{id} parity
    e_v1 = client.get("/api/v1/agent/explain/node-3/302", headers=headers)
    e_unv = client.get("/api/agent/explain/node-3/302", headers=headers)
    assert e_v1.status_code == e_unv.status_code == 200
    assert e_v1.json() == e_unv.json()

    # POST /jobs via /api/agent/jobs -> DELETE /jobs via /api/v1/agent/jobs/...
    sub_unv = client.post(
        "/api/agent/jobs",
        headers=headers,
        json={
            "walltime_minutes": 30,
            "node_id": "node-1",
            "gpu_count": 1,
            "qos": "normal",
            "work_dir": "/home/bob/proj",
            "command": "python parity.py",
        },
    )
    assert sub_unv.status_code == 200, sub_unv.text
    job_id_1 = sub_unv.json()["job"]["job_id"]

    # POST /jobs via /api/v1/agent/jobs -> DELETE /jobs via /api/agent/jobs/...
    sub_v1 = client.post(
        "/api/v1/agent/jobs",
        headers=headers,
        json={
            "walltime_minutes": 30,
            "node_id": "node-1",
            "gpu_count": 1,
            "qos": "normal",
            "work_dir": "/home/bob/proj",
            "command": "python parity2.py",
        },
    )
    assert sub_v1.status_code == 200, sub_v1.text
    job_id_2 = sub_v1.json()["job"]["job_id"]

    del_v1 = client.delete(f"/api/v1/agent/jobs/node-1/{job_id_1}", headers=headers)
    del_unv = client.delete(f"/api/agent/jobs/node-1/{job_id_2}", headers=headers)
    assert del_v1.status_code == del_unv.status_code == 200
    assert del_v1.json()["cancelled"] is True
    assert del_unv.json()["cancelled"] is True


# ---------------------------------------------------------------------------
# 6. Thin MCP wrapper (src/labrack/mcp_server.py)
# ---------------------------------------------------------------------------


def test_mcp_server_imports_without_mcp_package_and_delegates_over_asgi_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Block `mcp` import to guarantee lazy import inside serve() only.
    real_import = builtins.__import__

    def _blocking_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "mcp" or name.startswith("mcp."):
            raise ModuleNotFoundError("No module named 'mcp'")
        return real_import(name, globals, locals, fromlist, level)

    for key in list(sys.modules):
        if key == "mcp" or key.startswith("mcp."):
            monkeypatch.delitem(sys.modules, key, raising=False)

    monkeypatch.delitem(sys.modules, "labrack.mcp_server", raising=False)
    monkeypatch.setattr(builtins, "__import__", _blocking_import)

    import labrack.mcp_server as mcp_server

    assert "mcp" not in sys.modules
    monkeypatch.setattr(builtins, "__import__", real_import)

    h = _make_harness()
    app = h["app"]
    client: TestClient = h["client"]
    clock: MutableClock = h["clock"]

    bob_tok = _mint_bearer_token(
        client,
        clock,
        node_id="node-3",
        local_username="bob",
        scope="agent",
        label="bob-mcp",
        nonce="agt-bob-mcp",
        uid=1002,
    )
    token = bob_tok["token"]

    # Delegate via httpx.ASGITransport (async ASGI transport) AND LabApiClient (sync ASGI transport).
    asgi_transport = httpx.ASGITransport(app=app)
    status_res = mcp_server.fleet_status(
        base_url="http://testserver",
        token=token,
        transport=asgi_transport,
    )
    assert status_res["owner"]["user_id"] == "bob"
    assert status_res["auth_scope"] == "agent"

    explain_res = mcp_server.explain_job(
        "node-3",
        "302",
        base_url="http://testserver",
        token=token,
        transport=asgi_transport,
    )
    assert explain_res["job"]["job_id"] == "302"
    assert explain_res["fairshare_summary"] is None
    _assert_no_private_leak(explain_res)

    submit_res = mcp_server.submit_job(
        "node-1",
        "/home/bob/proj",
        command="python mcp_train.py",
        walltime_minutes=30,
        gpu_count=1,
        qos="normal",
        base_url="http://testserver",
        token=token,
        transport=asgi_transport,
    )
    new_job_id = submit_res["job"]["job_id"]
    assert submit_res["cpus"] == 17
    assert submit_res["mem_gb"] == 160.0

    # Cross-user cancel via MCP wrapper propagates HTTP 403 cleanly.
    with pytest.raises(LabApiError) as exc_info:
        mcp_server.cancel_job(
            "node-3",
            "302",
            base_url="http://testserver",
            token=token,
            transport=asgi_transport,
        )
    assert exc_info.value.status_code == 403

    # Owner cancel via LabApiClient transport succeeds.
    with LabApiClient(base_url="http://testserver", token=token, app=app) as api_client:
        cancel_res = mcp_server.cancel_job(
            "node-1",
            new_job_id,
            client=api_client,
        )
    assert cancel_res["cancelled"] is True
    assert cancel_res["job_id"] == new_job_id


def test_mcp_serve_registers_four_tools_via_fake_fastmcp_and_invokes_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import labrack.mcp_server as mcp_server

    registered_tools: Dict[str, Any] = {}
    run_calls: List[Optional[str]] = []

    class FakeFastMCP:
        def __init__(self, name: str) -> None:
            self.name = name

        def tool(self):
            def _decorator(fn):
                registered_tools[fn.__name__] = fn
                return fn

            return _decorator

        def run(self, transport: str = "stdio") -> None:
            run_calls.append(transport)

    fake_mcp = types.ModuleType("mcp")
    fake_mcp_server = types.ModuleType("mcp.server")
    fake_fastmcp_mod = types.ModuleType("mcp.server.fastmcp")
    fake_fastmcp_mod.FastMCP = FakeFastMCP  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "mcp", fake_mcp)
    monkeypatch.setitem(sys.modules, "mcp.server", fake_mcp_server)
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fake_fastmcp_mod)

    h = _make_harness()
    alice_tok = _mint_bearer_token(
        h["client"],
        h["clock"],
        node_id="node-3",
        local_username="alice",
        scope="agent",
        label="alice-mcp-serve",
        nonce="agt-alice-serve",
        uid=1001,
    )

    server = mcp_server.serve(
        base_url="http://testserver",
        token=alice_tok["token"],
        transport=httpx.ASGITransport(app=h["app"]),
        run=True,
    )
    assert server.name == "lab-gpu-helper"
    assert run_calls == ["stdio"]
    assert set(registered_tools.keys()) == {
        "fleet_status",
        "explain_job",
        "submit_job",
        "cancel_job",
    }

    # Invoke every registered MCP tool end-to-end against the FastAPI app.
    st = registered_tools["fleet_status"]()
    assert st["owner"]["user_id"] == "alice"

    ex = registered_tools["explain_job"]("node-3", "302")
    assert ex["job"]["job_id"] == "302"

    sub = registered_tools["submit_job"](
        node_id="node-3",
        work_dir="/home/alice/secret_exp",
        command="python run_via_mcp.py",
        walltime_minutes=30,
        gpu_count=1,
    )
    created_id = sub["job"]["job_id"]
    assert sub["reservation_name"] == "deadline-sprint"

    can = registered_tools["cancel_job"]("node-3", created_id)
    assert can["cancelled"] is True


# ---------------------------------------------------------------------------
# 7. Zero LLM / MCP / AI Agent dependency for core CLI, Web, and Slurm
# ---------------------------------------------------------------------------


def test_core_cli_web_and_fairshare_operate_100pct_without_mcp_or_llm_services(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Block optional AI/MCP/LLM modules completely in sys.modules.
    real_import = builtins.__import__
    blocked_prefixes = ("mcp", "openai", "anthropic", "litellm", "langchain")

    def _block_ai_imports(name, globals=None, locals=None, fromlist=(), level=0):
        if any(name == p or name.startswith(p + ".") for p in blocked_prefixes):
            raise ModuleNotFoundError(f"Blocked optional AI/MCP module: {name}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _block_ai_imports)

    h = _make_harness()
    app = h["app"]
    client: TestClient = h["client"]
    clock: MutableClock = h["clock"]
    slurm: FakeSlurmAdapter = h["slurm"]
    store: OperationalStore = h["store"]
    config = h["config"]

    # 1. Public Web status & queue work without any agent/MCP/LLM process.
    fleet_resp = client.get("/api/v1/fleet")
    assert fleet_resp.status_code == 200
    assert fleet_resp.json()["summary"]["total_nodes"] == 3
    assert client.get("/api/v1/queue").status_code == 200
    assert client.get("/api/v1/jobs/node-3/302").status_code == 200

    # 2. Fairshare + NiceReconciler scheduling works deterministically with zero LLM dependency.
    fairshare = FairshareService(
        config=config, slurm=slurm, store=store, clock=clock
    )
    reconciler = NiceReconciler(
        config=config,
        slurm=slurm,
        store=store,
        fairshare_service=fairshare,
        clock=clock,
    )
    fairshare.record_slice(clock())
    reconciler.reconcile_all()

    # 3. Core `lab` CLI (`lab status`, `lab run`, `lab cancel`) works 100% with zero LLM/MCP.
    bob_cli_tok = _mint_bearer_token(
        client,
        clock,
        node_id="node-3",
        local_username="bob",
        scope="cli",
        label="bob-cli",
        nonce="cli-bob-nollm",
        uid=1002,
    )
    cfg_dir = tmp_path / "labgpu_cfg"
    monkeypatch.setenv("LABGPU_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("LABGPU_TOKEN", bob_cli_tok["token"])
    monkeypatch.setenv("LABGPU_URL", "http://testserver")

    def _client_factory(base_url: Optional[str] = None, token: Optional[str] = None) -> LabApiClient:
        return LabApiClient(
            base_url=base_url or "http://testserver",
            token=token or bob_cli_tok["token"],
            app=app,
        )

    import io

    out_status = io.StringIO()
    err_status = io.StringIO()
    rc_status = lab_cli_main(
        ["status", "--json"],
        stdout=out_status,
        stderr=err_status,
        client_factory=_client_factory,
    )
    assert rc_status == 0, err_status.getvalue()
    assert len(json.loads(out_status.getvalue())["fleet"]["nodes"]) == 3

    out_run = io.StringIO()
    err_run = io.StringIO()
    rc_run = lab_cli_main(
        [
            "run",
            "--time",
            "30m",
            "--node",
            "node-1",
            "--gpus",
            "1",
            "--cwd",
            "/home/bob/proj",
            "--",
            "python",
            "train.py",
        ],
        stdout=out_run,
        stderr=err_run,
        client_factory=_client_factory,
    )
    assert rc_run == 0, err_run.getvalue()
    run_line = out_run.getvalue().strip()
    assert run_line.startswith("Submitted #")
    cli_job_id = run_line.split("#", 1)[1].split(" ", 1)[0]

    out_cancel = io.StringIO()
    err_cancel = io.StringIO()
    rc_cancel = lab_cli_main(
        ["cancel", cli_job_id, "--node", "node-1"],
        stdout=out_cancel,
        stderr=err_cancel,
        client_factory=_client_factory,
    )
    assert rc_cancel == 0, err_cancel.getvalue()
    assert f"Cancelled job #{cli_job_id} on node-1" in out_cancel.getvalue()
