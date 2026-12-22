"""Unit tests for owner-private job fields on /api/v1/my/jobs vs public /api/v1/fleet."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

from fastapi.testclient import TestClient

from labrack.adapters import (
    FakeIdentityVerifierAdapter,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
)
from labrack.api import create_app
from labrack.config import load_config
from labrack.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
)
from labrack.store import JobTemplateRecord, OperationalStore

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
NOW = datetime(2026, 12, 21, 8, 0, 0, tzinfo=timezone.utc)

ALICE_SECRET_CMD = "bash scripts/train_lora.sh --token SECRET_ALICE_CMD_42"
ALICE_SECRET_SCRIPT = "/home/alice_w1/private_exp/train_lora.sh"
ALICE_SECRET_WORKDIR = "/home/alice_w1/private_exp"
ALICE_TPL_CMD = "python eval_private.py --ckpt SECRET_FALLBACK_99"
ALICE_TPL_SCRIPT = "/home/alice/fallback_exp/eval_private.py"
ALICE_TPL_WORKDIR = "/home/alice/fallback_exp"
BOB_SECRET_CMD = "python bob_secret_train.py --api-key BOB_PRIVATE_77"
BOB_SECRET_WORKDIR = "/home/bob/secret_proj"


def _make_client(tmp_path: Path):
    config = load_config(EXAMPLE_CONFIG_PATH)
    store = OperationalStore(str(tmp_path / "state.db"), clock=lambda: NOW)

    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(
                node_id="node-1",
                slurm_state="mixed",
                cpus_total=44,
                cpus_allocated=12,
                mem_total_gb=400,
                mem_allocated_gb=64,
                gpus_total=2,
                gpus_allocated=1,
            ),
            RawSlurmNode(
                node_id="node-3",
                slurm_state="mixed",
                cpus_total=120,
                cpus_allocated=24,
                mem_total_gb=232,
                mem_allocated_gb=64,
                gpus_total=4,
                gpus_allocated=1,
            ),
        ],
        jobs=[
            RawSlurmJob(
                job_id="501",
                node_id="node-1",
                local_username="alice_w1",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=1,
                allocated_gpu_indices=[0],
                cpus=12,
                mem_gb=64,
                walltime_limit_minutes=720,
                elapsed_minutes=90,
                submitted_at=NOW - timedelta(hours=2),
                started_at=NOW - timedelta(minutes=90),
                command=ALICE_SECRET_CMD,
                script_path=ALICE_SECRET_SCRIPT,
                work_dir=ALICE_SECRET_WORKDIR,
            ),
            # Pending job without direct RawSlurmJob command/script/work_dir -> falls back to template
            RawSlurmJob(
                job_id="502",
                node_id="node-3",
                local_username="alice",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=2,
                cpus=24,
                mem_gb=96,
                walltime_limit_minutes=360,
                submitted_at=NOW - timedelta(minutes=15),
                estimated_start_at=NOW + timedelta(hours=2),
            ),
            RawSlurmJob(
                job_id="503",
                node_id="node-3",
                local_username="bob",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=1,
                allocated_gpu_indices=[0],
                cpus=24,
                mem_gb=64,
                walltime_limit_minutes=480,
                elapsed_minutes=30,
                submitted_at=NOW - timedelta(hours=1),
                started_at=NOW - timedelta(minutes=30),
                command=BOB_SECRET_CMD,
                work_dir=BOB_SECRET_WORKDIR,
            ),
        ],
        clock=lambda: NOW,
    )

    store.upsert_job_template(
        JobTemplateRecord(
            template_id="tpl_alice_502",
            owner_user_id="alice",
            node_id="node-3",
            local_username="alice",
            last_job_id="502",
            qos="normal",
            gpu_count=2,
            cpus=24,
            mem_gb=96.0,
            walltime_minutes=360,
            work_dir=ALICE_TPL_WORKDIR,
            script_path=ALICE_TPL_SCRIPT,
            command=ALICE_TPL_CMD,
            reservation_name=None,
            created_at=NOW - timedelta(minutes=20),
            updated_at=NOW - timedelta(minutes=15),
        )
    )

    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-1",
                sampled_at=NOW - timedelta(seconds=5),
                cpu_observed_pct=30.0,
                mem_observed_used_gb=80.0,
                mem_total_gb=451.0,
                gpus=[
                    RawGpuTelemetry(
                        index=0,
                        model="RTX 4090",
                        compute_utilization_pct=88.0,
                        vram_used_gb=18.5,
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
                node_id="node-3",
                sampled_at=NOW - timedelta(seconds=5),
                cpu_observed_pct=25.0,
                mem_observed_used_gb=70.0,
                mem_total_gb=257.0,
                gpus=[
                    RawGpuTelemetry(
                        index=idx,
                        model="RTX 6000D",
                        compute_utilization_pct=75.0 if idx == 0 else 0.0,
                        vram_used_gb=32.0 if idx == 0 else 0.2,
                        vram_total_gb=86.0,
                        power_watts=380.0 if idx == 0 else 28.0,
                        power_limit_watts=600.0,
                    )
                    for idx in range(4)
                ],
            ),
        ]
    )

    app = create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=InMemoryPrivateNotifier(),
        clock=lambda: NOW,
        store=store,
    )
    return TestClient(app)


def _pair_headers(client: TestClient, *, node_id: str, local_username: str, nonce: str) -> Dict[str, str]:
    proof = FakeIdentityVerifierAdapter.make_proof(
        node_id=node_id,
        local_username=local_username,
        nonce=nonce,
        issued_at=NOW,
        uid=1001,
    )
    resp = client.post(
        "/api/v1/auth/tokens",
        json={
            "scope": "cli",
            "label": f"test-{local_username}",
            "assertion": {
                "node_id": node_id,
                "local_username": local_username,
                "uid": 1001,
                "issued_at": NOW.isoformat(),
                "nonce": nonce,
                "proof": proof,
                "mechanism": "so_peercred",
            },
        },
    )
    assert resp.status_code == 200, resp.text
    token = resp.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_my_jobs_exposes_owner_private_fields_with_template_fallback(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    # Unauthenticated callers are rejected
    assert client.get("/api/v1/my/jobs").status_code == 401

    alice_headers = _pair_headers(
        client, node_id="node-1", local_username="alice_w1", nonce="nonce-alice-1"
    )
    resp = client.get("/api/v1/my/jobs", headers=alice_headers)
    assert resp.status_code == 200, resp.text
    data: Dict[str, Any] = resp.json()

    running = {j["job_id"]: j for j in data["running_jobs"]}
    pending = {j["job_id"]: j for j in data["pending_jobs"]}
    all_jobs = {j["job_id"]: j for j in data["jobs"]}

    assert set(running) == {"501"}
    assert set(pending) == {"502"}
    assert "503" not in all_jobs  # Bob's job is never returned to Alice

    # Direct RawSlurmJob private fields
    assert running["501"]["command"] == ALICE_SECRET_CMD
    assert running["501"]["script_path"] == ALICE_SECRET_SCRIPT
    assert running["501"]["work_dir"] == ALICE_SECRET_WORKDIR

    # Template fallback private fields for pending job #502
    assert pending["502"]["command"] == ALICE_TPL_CMD
    assert pending["502"]["script_path"] == ALICE_TPL_SCRIPT
    assert pending["502"]["work_dir"] == ALICE_TPL_WORKDIR

    # Bob only sees his own job's private fields, never Alice's
    bob_headers = _pair_headers(
        client, node_id="node-3", local_username="bob", nonce="nonce-bob-1"
    )
    bob_resp = client.get("/api/v1/my/jobs", headers=bob_headers)
    assert bob_resp.status_code == 200, bob_resp.text
    bob_text = bob_resp.text
    assert BOB_SECRET_CMD in bob_text
    assert BOB_SECRET_WORKDIR in bob_text
    assert ALICE_SECRET_CMD not in bob_text
    assert ALICE_SECRET_WORKDIR not in bob_text
    assert ALICE_TPL_CMD not in bob_text


def test_public_fleet_and_job_endpoints_never_leak_private_fields(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    public_urls = [
        "/api/v1/fleet",
        "/api/v1/nodes/node-1",
        "/api/v1/nodes/node-3",
        "/api/v1/queue",
        "/api/v1/jobs/node-1/501",
        "/api/v1/jobs/node-3/502",
        "/api/v1/jobs/node-3/503",
    ]
    private_secrets = (
        ALICE_SECRET_CMD,
        ALICE_SECRET_SCRIPT,
        ALICE_SECRET_WORKDIR,
        ALICE_TPL_CMD,
        ALICE_TPL_SCRIPT,
        ALICE_TPL_WORKDIR,
        BOB_SECRET_CMD,
        BOB_SECRET_WORKDIR,
    )

    for url in public_urls:
        resp = client.get(url)
        assert resp.status_code == 200, f"{url}: {resp.text}"
        body = resp.text
        for secret in private_secrets:
            assert secret not in body, f"Leaked private value {secret!r} on {url}"

    # Verify serialized public job objects on /api/v1/fleet omit command/script_path/work_dir keys
    fleet = client.get("/api/v1/fleet").json()
    for node in fleet["nodes"]:
        for job in node["running_jobs"] + node["queue"]:
            assert "command" not in job
            assert "script_path" not in job
            assert "work_dir" not in job
