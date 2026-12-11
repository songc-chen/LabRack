"""Integration wiring tests for Milestone 7b (Wave-3 Integration Wiring)."""

from __future__ import annotations

import io
import tomllib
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
    RawSlurmReservation,
)
from lab_helper.services.admin import AdminService
from lab_helper.services.swaps import SwapService
from labgpu.cli import main as lab_cli_main

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
FIXED_NOW = datetime(2026, 12, 10, 5, 0, 0, tzinfo=timezone.utc)


def _make_setup(tmp_path: Path, *, reservations: list[RawSlurmReservation] | None = None):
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
                slurm_state="mixed",
                cpus_total=120,
                cpus_allocated=60,
                mem_total_gb=232,
                mem_allocated_gb=116,
                gpus_total=4,
                gpus_allocated=2,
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
                job_id="301",
                node_id="node-3",
                local_username="alice",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Priority",
                gpu_count=1,
                cpus=30,
                mem_gb=58,
                walltime_limit_minutes=360,
                submitted_at=FIXED_NOW - timedelta(minutes=45),
                priority=1000,
            ),
            RawSlurmJob(
                job_id="302",
                node_id="node-3",
                local_username="bob",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=1,
                cpus=30,
                mem_gb=58,
                walltime_limit_minutes=240,
                submitted_at=FIXED_NOW - timedelta(minutes=30),
                priority=1000,
            ),
        ],
        reservations=reservations or [],
        allow_all_paths=True,
        clock=lambda: FIXED_NOW,
    )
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


def _mint_token(
    client: TestClient,
    *,
    node_id: str,
    local_username: str,
    scope: str,
    nonce: str,
) -> str:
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
            "scope": scope,
            "label": f"{local_username}-{scope}",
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


def test_create_app_natively_wires_wave3_services_and_routes_before_spa(tmp_path: Path):
    config, slurm, telemetry, notifier, dist = _make_setup(tmp_path)
    app = create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=notifier,
        clock=lambda: FIXED_NOW,
        static_dir=dist,
    )
    assert isinstance(app.state.swap_service, SwapService)
    assert isinstance(app.state.admin_service, AdminService)

    client = TestClient(app)
    alice_tok = _mint_token(
        client, node_id="node-3", local_username="alice", scope="cli", nonce="m7b-a1"
    )
    bob_tok = _mint_token(
        client, node_id="node-3", local_username="bob", scope="cli", nonce="m7b-b1"
    )
    bob_agent_tok = _mint_token(
        client, node_id="node-3", local_username="bob", scope="agent", nonce="m7b-b-agt"
    )
    alice_headers = {"Authorization": f"Bearer {alice_tok}"}
    bob_headers = {"Authorization": f"Bearer {bob_tok}"}
    bob_agent_headers = {"Authorization": f"Bearer {bob_agent_tok}"}

    # 1. Swaps & yield mounted before SPA with /api/v1 and /api parity
    for prefix in ("/api/v1", "/api"):
        preview = client.post(
            f"{prefix}/swaps/preview",
            headers=bob_headers,
            json={"node_id": "node-3", "requester_job_id": "302", "target_job_id": "301"},
        )
        assert preview.status_code == 200, preview.text
        assert preview.json()["kind"] == "adjacent"

        swaps_list = client.get(f"{prefix}/swaps", headers=bob_headers)
        assert swaps_list.status_code == 200
        assert "swaps" in swaps_list.json()

    swap_create = client.post(
        "/api/swaps",
        headers=bob_headers,
        json={
            "node_id": "node-3",
            "requester_job_id": "302",
            "target_job_id": "301",
            "reason_chip": "Short quick test",
        },
    )
    assert swap_create.status_code == 200, swap_create.text
    swap_id = swap_create.json()["swap_id"]

    swap_agree = client.post(
        f"/api/v1/swaps/{swap_id}/respond",
        headers=alice_headers,
        json={"decision": "agree"},
    )
    assert swap_agree.status_code == 200, swap_agree.text
    assert swap_agree.json()["status"] == "applied"

    yield_resp = client.post(
        "/api/jobs/node-3/302/yield",
        headers=bob_headers,
        json={"undo": False},
    )
    assert yield_resp.status_code == 200, yield_resp.text
    assert yield_resp.json()["voluntary_yield_active"] is True

    # 2. Requests, Exclusive Reservations & Admin routes mounted before SPA with /api parity
    prio_req = client.post(
        "/api/requests/priority",
        headers=bob_headers,
        json={
            "node_id": "node-3",
            "job_id": "302",
            "requested_qos": "priority",
            "reason": "Deadline tomorrow",
        },
    )
    assert prio_req.status_code == 200, prio_req.text

    res_req = client.post(
        "/api/v1/requests/reservations",
        headers=bob_headers,
        json={
            "node_id": "node-3",
            "gpu_count": 1,
            "whole_node": False,
            "collaborators": ["bob"],
            "duration_hours": 12,
            "reason": "Integration sprint",
        },
    )
    assert res_req.status_code == 200, res_req.text
    res_req_id = res_req.json()["request_id"]

    for prefix in ("/api/v1", "/api"):
        inbox_resp = client.get(f"{prefix}/admin/inbox", headers=alice_headers)
        assert inbox_resp.status_code == 200, inbox_resp.text
        assert inbox_resp.json()["pending_count"] >= 2

        audit_resp = client.get(f"{prefix}/admin/audit", headers=alice_headers)
        assert audit_resp.status_code == 200, audit_resp.text
        assert "entries" in audit_resp.json()

    approved = client.post(
        f"/api/admin/requests/{res_req_id}/approve",
        headers=alice_headers,
    )
    assert approved.status_code == 200, approved.text
    created_res_name = approved.json()["created_reservation_name"]
    assert created_res_name

    released = client.delete(
        f"/api/reservations/node-3/{created_res_name}",
        headers=bob_headers,
    )
    assert released.status_code == 200, released.text
    assert released.json()["released"] is True

    # 3. Agent HTTP API mounted before SPA with /api parity
    for prefix in ("/api/v1", "/api"):
        st = client.get(f"{prefix}/agent/status", headers=bob_agent_headers)
        assert st.status_code == 200, st.text
        assert st.json()["auth_scope"] == "agent"

        exp = client.get(f"{prefix}/agent/explain/node-3/302", headers=bob_agent_headers)
        assert exp.status_code == 200, exp.text
        assert "plain_language_summary" in exp.json()

    agent_submit = client.post(
        "/api/agent/jobs",
        headers=bob_agent_headers,
        json={
            "node_id": "node-3",
            "qos": "normal",
            "gpu_count": 1,
            "walltime_minutes": 60,
            "work_dir": "/home/bob/exp",
            "script_path": "/home/bob/exp/train.sh",
        },
    )
    assert agent_submit.status_code == 200, agent_submit.text
    new_job_id = agent_submit.json()["job"]["job_id"]

    agent_cancel = client.delete(
        f"/api/v1/agent/jobs/node-3/{new_job_id}",
        headers=bob_agent_headers,
    )
    assert agent_cancel.status_code == 200, agent_cancel.text
    assert agent_cancel.json()["cancelled"] is True

    # 4. SPA fallback still serves index.html for frontend routes
    assert "spa" in client.get("/admin").text
    assert "spa" in client.get("/nodes/node-3").text


def test_node_status_populates_upcoming_reservations_for_future_schedules(tmp_path: Path):
    reservations = [
        RawSlurmReservation(
            reservation_name="past-res",
            node_id="node-3",
            local_usernames=["alice"],
            gpu_count=1,
            gpu_indices=[0],
            whole_node=False,
            start_time=FIXED_NOW - timedelta(hours=5),
            end_time=FIXED_NOW - timedelta(hours=1),
            flags=["IGNORE_JOBS"],
            reason="Expired",
        ),
        RawSlurmReservation(
            reservation_name="active-res",
            node_id="node-3",
            local_usernames=["alice"],
            gpu_count=1,
            gpu_indices=[2],
            whole_node=False,
            start_time=FIXED_NOW - timedelta(hours=1),
            end_time=FIXED_NOW + timedelta(hours=5),
            flags=["IGNORE_JOBS"],
            reason="Active sprint",
        ),
        RawSlurmReservation(
            reservation_name="future-later",
            node_id="node-3",
            local_usernames=["carol_c"],
            gpu_count=2,
            gpu_indices=[0, 1],
            whole_node=False,
            start_time=FIXED_NOW + timedelta(hours=10),
            end_time=FIXED_NOW + timedelta(hours=20),
            flags=["IGNORE_JOBS"],
            reason="Later run",
        ),
        RawSlurmReservation(
            reservation_name="future-sooner",
            node_id="node-3",
            local_usernames=["bob", "alice"],
            gpu_count=1,
            gpu_indices=[3],
            whole_node=False,
            start_time=FIXED_NOW + timedelta(hours=3),
            end_time=FIXED_NOW + timedelta(hours=9),
            flags=["IGNORE_JOBS"],
            reason="Upcoming ablation",
        ),
    ]
    config, slurm, telemetry, notifier, _ = _make_setup(tmp_path, reservations=reservations)
    app = create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=notifier,
        clock=lambda: FIXED_NOW,
        static_dir=None,
    )
    client = TestClient(app)

    node3 = client.get("/api/v1/nodes/node-3").json()
    assert [r["reservation_name"] for r in node3["active_reservations"]] == ["active-res"]
    assert [r["reservation_name"] for r in node3["upcoming_reservations"]] == [
        "future-sooner",
        "future-later",
    ]
    first_upcoming = node3["upcoming_reservations"][0]
    assert [o["user_id"] for o in first_upcoming["owners"]] == ["bob", "alice"]
    assert first_upcoming["non_preemptive"] is True
    assert first_upcoming["gpu_indices"] == [3]
    assert first_upcoming["reason"] == "Upcoming ablation"
    assert first_upcoming["remaining_minutes"] == 9 * 60


def test_lab_cli_help_registers_yield_and_swap_and_pyproject_has_mcp_extra():
    out = io.StringIO()
    err = io.StringIO()
    code = lab_cli_main([], stdout=out, stderr=err)
    assert code == 0
    help_text = out.getvalue()
    assert "yield" in help_text
    assert "swap" in help_text

    # Direct subcommand --help succeeds cleanly via labgpu.cli:main
    for subcmd in ("yield", "swap"):
        with io.StringIO() as sub_out, io.StringIO() as sub_err:
            try:
                lab_cli_main([subcmd, "--help"], stdout=sub_out, stderr=sub_err)
            except SystemExit as exc:
                assert exc.code == 0

    pyproject_data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "mcp" in pyproject_data["project"]["optional-dependencies"]
    assert any(
        dep.startswith("mcp>=")
        for dep in pyproject_data["project"]["optional-dependencies"]["mcp"]
    )
    assert pyproject_data["project"]["scripts"]["labgpu-mcp"] == "labgpu.mcp_server:serve"


def test_build_demo_app_frozen_clock_determinism_and_wave3_routes():
    demo_app = build_demo_app()
    assert isinstance(demo_app.state.swap_service, SwapService)
    assert isinstance(demo_app.state.admin_service, AdminService)

    client = TestClient(demo_app)
    fleet_1 = client.get("/api/v1/fleet").json()
    fleet_2 = client.get("/api/v1/fleet").json()
    assert fleet_1["generated_at"] == fleet_2["generated_at"]

    node3 = client.get("/api/v1/nodes/node-3").json()
    assert any(job["estimated_start_at"] is None for job in node3["queue"])

    # Wave-3 endpoints are wired natively (401 unauthenticated, never 404 or SPA HTML)
    assert client.get("/api/v1/swaps").status_code == 401
    assert client.get("/api/swaps").status_code == 401
    assert client.get("/api/v1/admin/inbox").status_code == 401
    assert client.get("/api/admin/inbox").status_code == 401
    assert client.get("/api/v1/agent/status").status_code == 401
    assert client.get("/api/agent/status").status_code == 401
