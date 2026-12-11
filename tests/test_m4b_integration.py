"""Integration wiring tests for Milestone 4b (Wave-2 Integration Wiring)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from lab_helper.adapters import (
    FakeIdentityVerifierAdapter,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
)
from lab_helper.api import create_app
from lab_helper.config import load_config
from lab_helper.main import build_demo_app
from lab_helper.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
)
from lab_helper.services.fairshare import FairshareService
from lab_helper.services.fleet import FleetService
from lab_helper.services.jobs import JobsService
from lab_helper.services.nice_reconciler import NiceReconciler
from lab_helper.services.notifications import NotificationService
from lab_helper.services.patrol import PatrolService
from lab_helper.store import OperationalStore, PatrolStateRecord

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
FIXED_NOW = datetime(2026, 12, 10, 5, 0, 0, tzinfo=timezone.utc)


def _make_setup(tmp_path: Path):
    config = load_config(EXAMPLE_CONFIG_PATH)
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
                slurm_state="idle",
                cpus_total=120,
                cpus_allocated=0,
                mem_total_gb=232,
                mem_allocated_gb=0,
                gpus_total=4,
                gpus_allocated=0,
            ),
        ],
        jobs=[
            RawSlurmJob(
                job_id="101",
                node_id="node-1",
                local_username="alice_w1",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=1,
                allocated_gpu_indices=[0],
                cpus=22,
                mem_gb=200,
                walltime_limit_minutes=720,
                elapsed_minutes=60,
                submitted_at=FIXED_NOW - timedelta(hours=2),
                started_at=FIXED_NOW - timedelta(hours=1),
            ),
            RawSlurmJob(
                job_id="102",
                node_id="node-1",
                local_username="bob",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=1,
                cpus=22,
                mem_gb=200,
                walltime_limit_minutes=360,
                submitted_at=FIXED_NOW - timedelta(minutes=30),
                priority=1000,
            ),
        ],
        clock=lambda: FIXED_NOW,
    )
    slurm.register_path("node-1", "alice_w1", "/home/alice_w1/exp")
    slurm.register_path("node-1", "alice_w1", "/home/alice_w1/exp/run.sh")
    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-1",
                sampled_at=FIXED_NOW - timedelta(seconds=5),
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
                        active_pids=[101],
                    ),
                    RawGpuTelemetry(
                        index=1,
                        model="RTX 4090",
                        compute_utilization_pct=0.0,
                        vram_used_gb=0.2,
                        vram_total_gb=24.0,
                        power_watts=20.0,
                        power_limit_watts=450.0,
                    ),
                ],
            ),
            RawNodeTelemetry(
                node_id="node-2",
                sampled_at=FIXED_NOW - timedelta(seconds=5),
                mem_total_gb=515.0,
                gpus=[
                    RawGpuTelemetry(
                        index=i,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=0.0,
                        vram_used_gb=0.2,
                        vram_total_gb=48.0,
                        power_watts=20.0,
                        power_limit_watts=300.0,
                    )
                    for i in range(3)
                ],
            ),
            RawNodeTelemetry(
                node_id="node-3",
                sampled_at=FIXED_NOW - timedelta(seconds=5),
                mem_total_gb=257.0,
                gpus=[
                    RawGpuTelemetry(
                        index=i,
                        model="RTX 6000D",
                        compute_utilization_pct=0.0,
                        vram_used_gb=0.2,
                        vram_total_gb=86.0,
                        power_watts=30.0,
                        power_limit_watts=600.0,
                    )
                    for i in range(4)
                ],
            ),
        ]
    )
    notifier = InMemoryPrivateNotifier()
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<html><body>spa</body></html>", encoding="utf-8")
    return config, slurm, telemetry, notifier, dist


def _mint_cli_token(client: TestClient, *, node_id: str, local_username: str, nonce: str) -> str:
    proof = FakeIdentityVerifierAdapter.make_proof(
        node_id=node_id,
        local_username=local_username,
        nonce=nonce,
        issued_at=FIXED_NOW,
        uid=1001,
    )
    resp = client.post(
        "/api/v1/auth/tokens",
        json={
            "scope": "cli",
            "label": f"{local_username}-cli",
            "assertion": {
                "node_id": node_id,
                "local_username": local_username,
                "uid": 1001,
                "issued_at": FIXED_NOW.isoformat(),
                "nonce": nonce,
                "proof": proof,
                "mechanism": "so_peercred",
            },
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


def test_store_upsert_patrol_state_updates_first_seen_at_on_conflict():
    store = OperationalStore(None, clock=lambda: FIXED_NOW)
    try:
        t0 = FIXED_NOW
        t1 = FIXED_NOW + timedelta(minutes=25)
        store.upsert_patrol_state(
            PatrolStateRecord(
                dedup_key="idle_nudge:node-1:101",
                category="idle_nudge",
                node_id="node-1",
                target_id="101",
                first_seen_at=t0,
                last_notified_at=None,
                snoozed_until=None,
                consecutive_samples=1,
                updated_at=t0,
            )
        )
        store.upsert_patrol_state(
            PatrolStateRecord(
                dedup_key="idle_nudge:node-1:101",
                category="idle_nudge",
                node_id="node-1",
                target_id="101",
                first_seen_at=t1,
                last_notified_at=None,
                snoozed_until=None,
                consecutive_samples=2,
                updated_at=t1,
            )
        )
        loaded = store.get_patrol_state("idle_nudge:node-1:101")
        assert loaded is not None
        assert loaded.first_seen_at == t1
        assert loaded.consecutive_samples == 2
    finally:
        store.close()


def test_create_app_natively_wires_wave2_services_and_routes_before_spa(tmp_path: Path):
    config, slurm, telemetry, notifier, dist = _make_setup(tmp_path)
    app = create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=notifier,
        clock=lambda: FIXED_NOW,
        static_dir=dist,
    )
    assert isinstance(app.state.notification_service, NotificationService)
    assert isinstance(app.state.patrol_service, PatrolService)
    assert isinstance(app.state.fairshare_service, FairshareService)
    assert isinstance(app.state.nice_reconciler, NiceReconciler)
    assert isinstance(app.state.jobs_service, JobsService)

    # Seed distinct Fairshare totals for Alice (12h) and Bob (30h).
    app.state.store.upsert_fairshare_accumulator(
        user_id="alice",
        decayed_gpu_minutes=12.0 * 60.0,
        last_updated_at=FIXED_NOW,
    )
    app.state.store.upsert_fairshare_accumulator(
        user_id="bob",
        decayed_gpu_minutes=30.0 * 60.0,
        last_updated_at=FIXED_NOW,
    )

    client = TestClient(app)
    alice_token = _mint_cli_token(
        client, node_id="node-1", local_username="alice_w1", nonce="m4b-alice-1"
    )
    headers = {"Authorization": f"Bearer {alice_token}"}

    # SPA catch-all must NOT intercept any Wave-2 /api/v1 or /api endpoints.
    for prefix in ("/api/v1", "/api"):
        inbox_resp = client.get(f"{prefix}/inbox", headers=headers)
        assert inbox_resp.status_code == 200
        assert "messages" in inbox_resp.json()

        fs_resp = client.get(f"{prefix}/fairshare/me", headers=headers)
        assert fs_resp.status_code == 200
        assert fs_resp.json()["user_id"] == "alice"
        assert fs_resp.json()["fairshare_nice"] == 500

        my_jobs_resp = client.get(f"{prefix}/my/jobs", headers=headers)
        assert my_jobs_resp.status_code == 200
        assert len(my_jobs_resp.json()["running_jobs"]) == 1

    # Direct job submit via /api/v1/jobs without manual router mounting.
    submit_resp = client.post(
        "/api/v1/jobs",
        headers=headers,
        json={
            "node_id": "node-1",
            "qos": "normal",
            "gpu_count": 1,
            "walltime_minutes": 120,
            "work_dir": "/home/alice_w1/exp",
            "script_path": "/home/alice_w1/exp/run.sh",
        },
    )
    assert submit_resp.status_code == 200, submit_resp.text

    # PublicJobView and JobDetailResponse populate fairshare_explanation without peer leakage.
    detail_resp = client.get("/api/v1/jobs/node-1/102")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["fairshare_explanation"] is not None
    assert detail["job"]["fairshare_explanation"] == detail["fairshare_explanation"]
    assert "30.0 GPU-hours" in detail["fairshare_explanation"]
    assert "alice" not in detail["fairshare_explanation"].lower()
    assert "12.0" not in detail["fairshare_explanation"]

    # SPA fallback still serves index.html for frontend routes.
    assert "spa" in client.get("/my-jobs").text


def test_fleet_service_backward_compatible_without_fairshare_service(tmp_path: Path):
    config, slurm, telemetry, _, _ = _make_setup(tmp_path)
    fleet = FleetService(config, slurm, telemetry, clock=lambda: FIXED_NOW)
    detail = fleet.get_job_detail("node-1", "102")
    assert detail is not None
    assert detail.fairshare_explanation is None
    assert detail.job.fairshare_explanation is None


def test_build_demo_app_wires_native_endpoints_and_frozen_clock():
    client = TestClient(build_demo_app())
    fleet_1 = client.get("/api/v1/fleet").json()
    fleet_2 = client.get("/api/v1/fleet").json()
    assert fleet_1["generated_at"] == fleet_2["generated_at"]
    assert client.get("/api/v1/inbox").status_code == 401
    assert client.get("/api/v1/fairshare/me").status_code == 401
    assert client.get("/api/v1/my/jobs").status_code == 401
