"""Seam 1 automated HTTP tests for Ticket #03 (Thin Helper Core & Read-Only Fleet API)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from labrack.adapters import (
    AdapterError,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
    NotificationDeliveryError,
)
from labrack.api import create_app
from labrack.config import HelperConfig, load_config
from labrack.models import (
    EnforceableResourceLimit,
    NotificationMessage,
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
FIXED_NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)

PRIVATE_SECRET_MARKERS = (
    "SUPER_SECRET_API_KEY_12345",
    "/home/alice_w1/confidential_paper/train.py",
    "/home/alice_w1/confidential_paper",
    "/home/alice_w1/confidential_paper/slurm-101.out",
    "/home/alice_w1/confidential_paper/slurm-101.err",
)


def _make_baseline_adapters():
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
                slurm_state="mixed",
                cpus_total=30,
                cpus_allocated=10,
                mem_total_gb=480,
                mem_allocated_gb=160,
                gpus_total=3,
                gpus_allocated=1,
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
        jobs=[
            RawSlurmJob(
                job_id="101",
                node_id="node-1",
                local_username="alice_w1",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=1,
                allocated_gpu_indices=[0],
                enforced_limit=EnforceableResourceLimit(gpu_count=1, cpus=22, mem_gb=200),
                cpus=22,
                mem_gb=200,
                walltime_limit_minutes=720,
                elapsed_minutes=120,
                submitted_at=FIXED_NOW - timedelta(hours=3),
                started_at=FIXED_NOW - timedelta(hours=2),
                command="python train.py --token SUPER_SECRET_API_KEY_12345",
                script_path="/home/alice_w1/confidential_paper/train.py",
                work_dir="/home/alice_w1/confidential_paper",
                stdout_path="/home/alice_w1/confidential_paper/slurm-101.out",
                stderr_path="/home/alice_w1/confidential_paper/slurm-101.err",
            ),
            RawSlurmJob(
                job_id="201",
                node_id="node-2",
                local_username="alicex",
                qos="dev",
                raw_state="RUNNING",
                gpu_count=1,
                allocated_gpu_indices=[0],
                cpus=10,
                mem_gb=160,
                walltime_limit_minutes=60,
                elapsed_minutes=15,
                submitted_at=FIXED_NOW - timedelta(minutes=20),
                started_at=FIXED_NOW - timedelta(minutes=15),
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
                mem_gb=58,
                walltime_limit_minutes=1440,
                elapsed_minutes=240,
                submitted_at=FIXED_NOW - timedelta(hours=5),
                started_at=FIXED_NOW - timedelta(hours=4),
            ),
            RawSlurmJob(
                job_id="302",
                node_id="node-3",
                local_username="alice",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=2,
                cpus=60,
                mem_gb=116,
                walltime_limit_minutes=720,
                submitted_at=FIXED_NOW - timedelta(minutes=30),
                estimated_start_at=FIXED_NOW + timedelta(minutes=45),
                priority=1500,
            ),
            RawSlurmJob(
                job_id="303",
                node_id="node-3",
                local_username="carol_c",
                qos="normal",
                raw_state="PENDING",
                raw_reason="QOSMaxJobsPerUserLimit",
                gpu_count=1,
                cpus=30,
                mem_gb=58,
                walltime_limit_minutes=360,
                submitted_at=FIXED_NOW - timedelta(minutes=15),
                priority=1200,
            ),
            RawSlurmJob(
                job_id="304",
                node_id="node-3",
                local_username="guest_unmapped",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Priority",
                gpu_count=1,
                cpus=30,
                mem_gb=58,
                walltime_limit_minutes=180,
                submitted_at=FIXED_NOW - timedelta(minutes=10),
                priority=900,
                voluntary_yield_active=True,
                swap_consent_tag="Swapped with Bob's consent",
            ),
        ],
        reservations=[
            RawSlurmReservation(
                reservation_name="deadline-sprint",
                node_id="node-3",
                local_usernames=["alice", "bob"],
                gpu_count=1,
                gpu_indices=[2],
                whole_node=False,
                start_time=FIXED_NOW - timedelta(hours=1),
                end_time=FIXED_NOW + timedelta(days=2),
                flags=["IGNORE_JOBS"],
                reason="Camera-ready ablation run",
            )
        ],
    )

    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-1",
                sampled_at=FIXED_NOW - timedelta(seconds=10),
                cpu_observed_pct=41.0,
                mem_observed_used_gb=120.5,
                mem_total_gb=451.0,
                gpus=[
                    RawGpuTelemetry(
                        index=0,
                        model="RTX 4090",
                        compute_utilization_pct=92.0,
                        memory_controller_pct=70.0,
                        vram_used_gb=20.1,
                        vram_total_gb=24.0,
                        power_watts=390.0,
                        power_limit_watts=450.0,
                        temperature_c=72,
                        active_pids=[1001],
                    ),
                    RawGpuTelemetry(
                        index=1,
                        model="RTX 4090",
                        compute_utilization_pct=0.0,
                        memory_controller_pct=0.0,
                        vram_used_gb=0.2,
                        vram_total_gb=24.0,
                        power_watts=21.0,
                        power_limit_watts=450.0,
                        temperature_c=33,
                    ),
                ],
            ),
            RawNodeTelemetry(
                node_id="node-2",
                sampled_at=FIXED_NOW - timedelta(seconds=15),
                cpu_observed_pct=30.0,
                mem_observed_used_gb=95.0,
                mem_total_gb=515.0,
                gpus=[
                    RawGpuTelemetry(
                        index=0,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=55.0,
                        memory_controller_pct=40.0,
                        vram_used_gb=18.0,
                        vram_total_gb=48.0,
                        power_watts=195.0,
                        power_limit_watts=300.0,
                        temperature_c=60,
                        active_pids=[2001],
                    ),
                    RawGpuTelemetry(
                        index=1,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=44.0,
                        memory_controller_pct=25.0,
                        vram_used_gb=14.0,
                        vram_total_gb=48.0,
                        power_watts=160.0,
                        power_limit_watts=300.0,
                        temperature_c=57,
                        active_pids=[8888],
                        unmanaged_pids=[8888],
                    ),
                    RawGpuTelemetry(
                        index=2,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=0.0,
                        memory_controller_pct=0.0,
                        vram_used_gb=0.1,
                        vram_total_gb=48.0,
                        power_watts=23.0,
                        power_limit_watts=300.0,
                        temperature_c=32,
                    ),
                ],
            ),
            RawNodeTelemetry(
                node_id="node-3",
                sampled_at=FIXED_NOW - timedelta(seconds=5),
                cpu_observed_pct=25.0,
                mem_observed_used_gb=64.0,
                mem_total_gb=257.0,
                gpus=[
                    RawGpuTelemetry(
                        index=0,
                        model="RTX 6000D",
                        compute_utilization_pct=2.0,
                        memory_controller_pct=1.0,
                        vram_used_gb=40.0,
                        vram_total_gb=86.0,
                        power_watts=45.0,
                        power_limit_watts=600.0,
                        temperature_c=40,
                        active_pids=[3001],
                        suspected_low_compute_minutes=45,
                    ),
                    RawGpuTelemetry(
                        index=1,
                        model="RTX 6000D",
                        compute_utilization_pct=0.0,
                        memory_controller_pct=0.0,
                        vram_used_gb=0.2,
                        vram_total_gb=86.0,
                        power_watts=34.0,
                        power_limit_watts=600.0,
                        temperature_c=34,
                    ),
                    RawGpuTelemetry(
                        index=2,
                        model="RTX 6000D",
                        compute_utilization_pct=0.0,
                        memory_controller_pct=0.0,
                        vram_used_gb=0.2,
                        vram_total_gb=86.0,
                        power_watts=34.0,
                        power_limit_watts=600.0,
                        temperature_c=34,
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

    notifier = InMemoryPrivateNotifier()
    return config, slurm, telemetry, notifier


def _build_client():
    config, slurm, telemetry, notifier = _make_baseline_adapters()
    app = create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=notifier,
        clock=lambda: FIXED_NOW,
    )
    return TestClient(app), slurm, telemetry, notifier


def test_unauthenticated_read_only_endpoints_and_public_field_filtering():
    client, _, _, _ = _build_client()

    health_resp = client.get("/api/health")
    assert health_resp.status_code == 200
    assert health_resp.json()["topology"] == "route2"
    assert health_resp.json()["configured_nodes"] == 3

    fleet_resp = client.get("/api/fleet")
    assert fleet_resp.status_code == 200
    node1_resp = client.get("/api/nodes/node-1")
    assert node1_resp.status_code == 200
    queue_resp = client.get("/api/queue")
    assert queue_resp.status_code == 200
    detail_resp = client.get("/api/jobs/node-1/101")
    assert detail_resp.status_code == 200
    onboarding_resp = client.get("/api/onboarding")
    assert onboarding_resp.status_code == 200
    assert len(onboarding_resp.json()["steps"]) == 3

    # Verify zero private job fields (command, script_path, work_dir, stdout/stderr) leak.
    for response in (fleet_resp, node1_resp, queue_resp, detail_resp):
        body = response.text
        for secret in PRIVATE_SECRET_MARKERS:
            assert secret not in body
        assert '"command"' not in body
        assert '"script_path"' not in body
        assert '"work_dir"' not in body
        assert '"stdout_path"' not in body
        assert '"stderr_path"' not in body


def test_cross_node_username_alias_merging_into_canonical_job_owner():
    client, _, _, _ = _build_client()

    alice_queue = client.get("/api/queue", params={"owner": "alice"})
    assert alice_queue.status_code == 200
    payload = alice_queue.json()

    # Alice has jobs on node-1 (alice_w1), node-2 (alicex), and node-3 (alice).
    job_ids = {(j["node_id"], j["job_id"]) for j in payload["jobs"]}
    assert job_ids == {("node-1", "101"), ("node-2", "201"), ("node-3", "302")}
    for job in payload["jobs"]:
        assert job["owner"] == {
            "user_id": "alice",
            "display_name": "Alice",
            "is_mapped": True,
        }

    # Unmapped local username falls back cleanly with is_mapped=False.
    guest_detail = client.get("/api/jobs/node-3/304").json()
    assert guest_detail["job"]["owner"] == {
        "user_id": "local:node-3:guest_unmapped",
        "display_name": "guest_unmapped",
        "is_mapped": False,
    }


def test_telemetry_timestamp_and_three_way_resource_distinction():
    client, _, _, _ = _build_client()
    fleet = client.get("/api/fleet").json()

    # Fleet totals: 9 GPUs = 4 free (n1:1, n2:1, n3:2) + 3 busy + 1 reserved + 1 ext occupied
    summary = fleet["summary"]
    assert summary["total_gpus"] == 9
    assert summary["free_gpus"] == 4
    assert summary["busy_gpus"] == 3
    assert summary["reserved_gpus"] == 1
    assert summary["externally_occupied_gpus"] == 1
    assert summary["unavailable_gpus"] == 0

    nodes_by_id = {n["node_id"]: n for n in fleet["nodes"]}
    node1 = nodes_by_id["node-1"]
    assert node1["telemetry_sampled_at"] is not None
    assert node1["telemetry_age_seconds"] == 10
    assert node1["is_stale"] is False

    # Host resources explicitly separate observed, reserved, and configured allocatable capacity.
    host_res = node1["host_resources"]
    assert host_res["sampled_at"] is not None
    assert host_res["observed_cpu_pct"] == 41.0
    assert host_res["observed_mem_used_gb"] == 120.5
    assert host_res["reserved_cpus"] == 22
    assert host_res["reserved_mem_gb"] == 200.0
    assert host_res["allocatable_cpus"] == 44
    assert host_res["allocatable_mem_gb"] == 400.0

    # GPU 0 on node-1 distinguishes observed usage, reservation, and enforceable limits.
    gpu0 = node1["gpus"][0]
    assert gpu0["state"] == "busy_batch"
    assert gpu0["sampled_at"] is not None
    assert gpu0["observed_usage"]["vram_used_gb"] == 20.1
    assert gpu0["reservation"]["job_id"] == "101"
    assert gpu0["enforceable_limit"]["gpu_exclusive"] is True
    assert gpu0["enforceable_limit"]["cpus"] == 22
    assert gpu0["enforceable_limit"]["mem_gb"] == 200.0
    assert gpu0["enforceable_limit"]["vram_policy"] == "whole_gpu_observed_not_sliced"

    # Externally occupied GPU on node-2 is excluded from free capacity.
    node2 = nodes_by_id["node-2"]
    assert node2["gpus"][1]["state"] == "externally_occupied"
    assert node2["gpus"][1]["attention_flag"] == "externally_occupied"
    assert node2["free_gpu_count"] == 1

    # Low-compute GPU on node-3 shows calm, neutral attention pill (non-shaming).
    node3 = nodes_by_id["node-3"]
    assert node3["gpus"][0]["attention_flag"] == "low_compute"
    assert "Low compute (45m)" in node3["gpus"][0]["attention_label"]
    # Reserved GPU 2 on node-3 shows Exclusive Reservation details.
    assert node3["gpus"][2]["state"] == "reserved"
    assert node3["gpus"][2]["reservation_name"] == "deadline-sprint"
    assert node3["gpus"][2]["reservation"]["reason"] == "Camera-ready ablation run"


def test_stale_telemetry_and_unreachable_nodes_never_shown_as_free():
    client, slurm, telemetry, _ = _build_client()

    # Make node-1 telemetry stale (91s > 90s limit).
    stale_snap = telemetry.get_node_telemetry("node-1")
    stale_snap.sampled_at = FIXED_NOW - timedelta(seconds=91)
    telemetry.put_snapshot(stale_snap)

    # Make node-2 Slurm daemon unreachable.
    slurm.set_node_unreachable("node-2", True)

    fleet = client.get("/api/fleet").json()
    nodes_by_id = {n["node_id"]: n for n in fleet["nodes"]}

    node1 = nodes_by_id["node-1"]
    assert node1["health"] == "stale"
    assert node1["is_stale"] is True
    assert node1["free_gpu_count"] == 0
    assert node1["unavailable_gpu_count"] == 2
    assert all(g["state"] == "unknown" for g in node1["gpus"])
    assert node1["debug_command_presets"] == []

    node2 = nodes_by_id["node-2"]
    assert node2["health"] == "offline"
    assert node2["free_gpu_count"] == 0
    assert node2["unavailable_gpu_count"] == 3
    assert all(g["state"] == "offline" for g in node2["gpus"])

    # Only node-3's 2 free GPUs remain counted as free across the fleet.
    assert fleet["summary"]["online_nodes"] == 1
    assert fleet["summary"]["stale_or_offline_nodes"] == 2
    assert fleet["summary"]["free_gpus"] == 2
    assert fleet["summary"]["unavailable_gpus"] == 5


def test_plain_language_wait_reason_translation_and_expandable_raw_details():
    client, _, _, _ = _build_client()

    job_302 = client.get("/api/jobs/node-3/302").json()
    expl_302 = job_302["job"]["state_explanation"]
    assert expl_302["headline"] == "Waiting for GPUs to become free"
    assert "Estimated start: in ~45m" in expl_302["detail"]
    assert expl_302["raw_state"] == "PENDING"
    assert expl_302["raw_reason"] == "Resources"
    assert job_302["raw_slurm"]["priority"] == 1500
    assert job_302["job"]["queue_position"] == 1

    job_303 = client.get("/api/jobs/node-3/303").json()
    assert job_303["job"]["state_explanation"]["headline"] == "Paused by your active job cap"
    assert job_303["job"]["state_explanation"]["raw_reason"] == "QOSMaxJobsPerUserLimit"
    assert job_303["job"]["queue_position"] == 2

    job_304 = client.get("/api/jobs/node-3/304").json()
    assert (
        job_304["job"]["state_explanation"]["headline"]
        == "Stepped back voluntarily in queue"
    )
    assert "Swapped with Bob's consent" in job_304["job"]["badges"]
    assert "Stepped back" in job_304["job"]["badges"]
    assert job_304["job"]["queue_position"] == 3


def test_debug_command_presets_use_proportional_per_gpu_defaults():
    client, _, _, _ = _build_client()

    node3 = client.get("/api/nodes/node-3").json()
    presets = {p["label"]: p for p in node3["debug_command_presets"]}
    assert set(presets.keys()) == {"30m", "1h", "2h"}
    assert presets["1h"]["lab_command"] == "lab dev --node node-3 --gpus 1 --time 1h"
    assert "--gpus=1" in presets["1h"]["slurm_command"]
    assert "--cpus-per-task=" not in presets["1h"]["slurm_command"]
    assert "--mem=" not in presets["1h"]["slurm_command"]
    assert "--qos=dev" in presets["1h"]["slurm_command"]


def test_unknown_node_or_job_returns_404():
    client, _, _, _ = _build_client()
    assert client.get("/api/nodes/node-99").status_code == 404
    assert client.get("/api/jobs/node-3/999999").status_code == 404


def test_in_memory_private_notifier_enforces_1_to_1_delivery():
    notifier = InMemoryPrivateNotifier()
    msg = NotificationMessage(
        recipient_user_id="alice",
        channel="inbox",
        category="idle_nudge",
        title="Low GPU compute detected",
        body="GPU 0 on node-3 has been at low compute for 45 minutes.",
        deep_link="/jobs/node-3/301",
        created_at=FIXED_NOW,
    )
    notifier.send(msg)
    assert len(notifier.messages_for("alice")) == 1
    assert len(notifier.messages_for("bob")) == 0

    # Broadcast / group targets must be rejected.
    with pytest.raises(ValueError, match="disallowed"):
        notifier.send(msg.model_copy(update={"recipient_user_id": "@all"}))

    # Offline simulation raises NotificationDeliveryError so callers can degrade silently.
    notifier.offline = True
    with pytest.raises(NotificationDeliveryError):
        notifier.send(msg)


def test_demo_app_serves_valid_fleet_payload():
    from labrack.main import build_demo_app

    client = TestClient(build_demo_app())
    resp = client.get("/api/fleet")
    assert resp.status_code == 200
    payload = resp.json()
    assert client.get("/api/fleet").json()["generated_at"] == payload["generated_at"]
    assert payload["summary"]["total_nodes"] == 3
    assert payload["summary"]["total_gpus"] == 9
    assert "secret-flag" not in resp.text



@pytest.mark.parametrize(("age", "expected"), [(90, "online"), (90.5, "stale"), (-1, "offline")])
def test_telemetry_age_boundary(age, expected):
    client, _, telemetry, _ = _build_client()
    snap = telemetry.get_node_telemetry("node-1")
    snap.sampled_at = FIXED_NOW - timedelta(seconds=age)
    telemetry.put_snapshot(snap)
    node = client.get("/api/nodes/node-1").json()
    assert node["health"] == expected
    assert node["free_gpu_count"] == (1 if expected == "online" else 0)


@pytest.mark.parametrize("failure", ["missing", "duplicate", "naive", "unreachable", "pid"])
def test_incomplete_gpu_evidence_isolated_to_affected_capacity(failure):
    client, _, telemetry, _ = _build_client()
    snap = telemetry.get_node_telemetry("node-1")
    if failure == "missing":
        snap.gpus = snap.gpus[:1]
    elif failure == "duplicate":
        snap.gpus.append(snap.gpus[1])
    elif failure == "naive":
        snap.sampled_at = FIXED_NOW.replace(tzinfo=None)
    elif failure == "unreachable":
        telemetry.set_node_unreachable("node-1")
    else:
        snap.gpus[1].active_pids = [123]
    telemetry.put_snapshot(snap)
    affected, healthy, _ = client.get("/api/fleet").json()["nodes"]
    assert affected["free_gpu_count"] == 0
    assert healthy["free_gpu_count"] == 1


@pytest.mark.parametrize("state", ["IDLE*", "drain*", "drng", "DRAINING", "MIXED+DRAIN", "maint", "future"])
def test_node_states_block_new_capacity(state):
    client, slurm, _, _ = _build_client()
    node = slurm.get_node("node-1")
    node.slurm_state = state
    slurm.upsert_node(node)
    view = client.get("/api/nodes/node-1").json()
    assert view["free_gpu_count"] == 0
    assert view["debug_command_presets"] == []


@pytest.mark.parametrize("state", ["CF", "CONFIGURING", "SUSPENDED"])
def test_allocated_jobs_remain_visible_while_starting_or_paused(state):
    client, slurm, _, _ = _build_client()
    original = slurm.get_job("node-1", "101")
    slurm.cancel_job("node-1", "101")
    slurm.add_job(original.model_copy(update={"job_id": "102", "raw_state": state}))
    view = client.get("/api/nodes/node-1").json()
    assert view["gpus"][0]["job_id"] == "102"
    assert view["running_jobs"][0]["state"] == ("suspended" if state == "SUSPENDED" else "starting")
    assert view["queue"] == []


@pytest.mark.parametrize("indices", [[], [0], [1, 1], [2]])
@pytest.mark.parametrize("reverse_order", [True, False])
def test_ambiguous_gpu_assignment_never_invents_free_slots(indices, reverse_order):
    config, original, telemetry, notifier = _make_baseline_adapters()
    node = original.get_node("node-1")
    node.gpus_allocated = 2
    job = original.get_job("node-1", "101")
    jobs = [job, job.model_copy(update={"job_id": "102", "allocated_gpu_indices": indices})]
    slurm = FakeSlurmAdapter(nodes=[node], jobs=reversed(jobs) if reverse_order else jobs)
    client = TestClient(create_app(config=config, slurm=slurm, telemetry=telemetry,
                                   notifier=notifier, clock=lambda: FIXED_NOW))
    view = client.get("/api/nodes/node-1").json()
    assert view["free_gpu_count"] == 0
    assert len(view["running_jobs"]) == 2


def test_scheduler_total_disagreement_prevents_free_slot():
    client, slurm, _, _ = _build_client()
    node = slurm.get_node("node-1")
    node.gpus_allocated = 2
    slurm.upsert_node(node)
    assert client.get("/api/nodes/node-1").json()["gpus"][1]["state"] == "unknown"


def test_reservation_lifetime_overlap_and_enforcement():
    client, slurm, telemetry, _ = _build_client()
    res = slurm.list_reservations("node-3")[0].model_copy(update={
        "node_id": "node-1", "gpu_indices": [0], "local_usernames": ["bob"],
        "start_time": FIXED_NOW, "end_time": FIXED_NOW + timedelta(hours=1),
    })
    slurm.create_reservation(res)
    snap = telemetry.get_node_telemetry("node-1")
    snap.gpus[0].unmanaged_pids = [123]
    telemetry.put_snapshot(snap)
    slot, free = client.get("/api/nodes/node-1").json()["gpus"]
    assert slot["state"] == "busy_batch" and slot["owner"]["user_id"] == "alice"
    assert slot["reservation"]["owners"][0]["user_id"] == "bob"
    assert slot["attention_flag"] == "externally_occupied"
    assert free["enforceable_limit"] is None
    pending = client.get("/api/jobs/node-3/302").json()["job"]
    assert pending["enforceable_limit"] is None and pending["requested_cpus"] == 60
    assert client.get("/api/nodes/node-3").json()["gpus"][2]["enforceable_limit"] is None
    for start, end in [(1, 2), (-1, 0)]:
        slurm.create_reservation(res.model_copy(update={
            "reservation_name": f"window-{start}", "whole_node": True,
            "start_time": FIXED_NOW + timedelta(hours=start),
            "end_time": FIXED_NOW + timedelta(hours=end),
        }))
    view = client.get("/api/nodes/node-1").json()
    assert len(view["active_reservations"]) == 1
    assert view["free_gpu_count"] == 1


@pytest.mark.parametrize(("node", "indices"), [("node-1", []), ("node-2", [0])])
def test_unknown_or_unsupported_reservation_scope(node, indices):
    client, slurm, _, _ = _build_client()
    if node == "node-2":
        client.app.state.config.get_node("node-2").reservation_scope = "whole_node_only"
    res = slurm.list_reservations("node-3")[0]
    slurm.create_reservation(res.model_copy(update={"node_id": node, "gpu_indices": indices}))
    assert client.get(f"/api/nodes/{node}").json()["free_gpu_count"] == 0


def test_job_lookup_distinguishes_outage_from_absence_and_queue_is_partial():
    client, slurm, _, _ = _build_client()
    slurm.set_node_unreachable("node-1")
    assert client.get("/api/jobs/node-1/101").status_code == 503
    assert client.get("/api/jobs/node-2/absent").status_code == 404
    queue = client.get("/api/queue").json()
    assert queue["unavailable_node_ids"] == ["node-1"]
    assert {j["node_id"] for j in queue["jobs"]} == {"node-2", "node-3"}


@pytest.mark.parametrize("source", ["slurm", "telemetry"])
def test_public_faults_do_not_echo_adapter_diagnostics(source, monkeypatch):
    client, slurm, telemetry, _ = _build_client()
    def unavailable(node_id):
        raise AdapterError(PRIVATE_SECRET_MARKERS[1])
    if source == "slurm":
        monkeypatch.setattr(slurm, "get_node", unavailable)
    else:
        monkeypatch.setattr(telemetry, "get_node_telemetry", unavailable)
    for path in ["/api/fleet", "/api/nodes/node-1"]:
        response = client.get(path)
        assert response.status_code == 200 and PRIVATE_SECRET_MARKERS[1] not in response.text
    assert client.get("/api/nodes/node-1").json()["free_gpu_count"] == 0


def test_private_diagnostics_and_unmapped_owner_on_public_routes():
    client, slurm, _, _ = _build_client()
    job = slurm.get_job("node-1", "101").model_copy(update={
        "job_id": "102", "raw_state": "PENDING", "raw_reason": PRIVATE_SECRET_MARKERS[1],
        "local_username": "alice",
    })
    slurm.add_job(job)
    for path in ["/api/fleet", "/api/nodes/node-1", "/api/queue", "/api/jobs/node-1/102"]:
        assert PRIVATE_SECRET_MARKERS[1] not in client.get(path).text
    detail = client.get("/api/jobs/node-1/102").json()
    assert detail["job"]["owner"]["user_id"] == "local:node-1:alice"
    assert detail["raw_slurm"]["raw_reason"] == "Unknown"


def test_duplicate_local_aliases_rejected_at_startup():
    config = load_config(EXAMPLE_CONFIG_PATH).model_dump()
    config["users"][1]["aliases"]["node-1"] = config["users"][0]["aliases"]["node-1"]
    with pytest.raises(ValueError, match="Duplicate workstation-local"):
        HelperConfig.model_validate(config)


def test_api_v1_routes_match_unversioned_aliases():
    client, _, _, _ = _build_client()
    for suffix in [
        "/health",
        "/fleet",
        "/nodes/node-3",
        "/queue?node_id=node-3",
        "/jobs/node-1/101",
        "/onboarding",
    ]:
        v1 = client.get(f"/api/v1{suffix}")
        legacy = client.get(f"/api{suffix}")
        assert v1.status_code == 200
        assert v1.json() == legacy.json()


def test_demo_app_includes_unscheduled_pending_job_for_timeline_overflow():
    from labrack.main import build_demo_app

    client = TestClient(build_demo_app())
    node3 = client.get("/api/v1/nodes/node-3").json()
    assert any(job["estimated_start_at"] is None for job in node3["queue"])


def test_static_dashboard_serving_and_spa_fallback(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id='root'>ok</div>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")
    (dist / "favicon.ico").write_bytes(b"ico")

    config, slurm, telemetry, notifier = _make_baseline_adapters()
    app = create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=notifier,
        clock=lambda: FIXED_NOW,
        static_dir=dist,
    )
    client = TestClient(app)

    assert client.get("/").status_code == 200
    assert "id='root'" in client.get("/nodes/node-3").text
    assert "id='root'" in client.get("/my-jobs").text
    assert client.get("/assets/app.js").text == "console.log('ok');"
    assert client.get("/favicon.ico").content == b"ico"
    assert client.get("/api/v1/does-not-exist").status_code == 404
    assert client.get("/assets/missing.js").status_code == 404
    assert client.get("/missing.txt").status_code == 404


def test_telemetry_tolerates_minor_rpc_and_ntp_skew_but_rejects_far_future():
    client, _, telemetry, _ = _build_client()

    # Minor NTP skew (+250ms) stays online with non-negative age
    snap1 = telemetry.get_node_telemetry("node-1")
    snap1.sampled_at = FIXED_NOW + timedelta(milliseconds=250)
    telemetry.put_snapshot(snap1)

    # Genuinely invalid far-future timestamp (+5s) still fails closed as offline
    snap2 = telemetry.get_node_telemetry("node-2")
    snap2.sampled_at = FIXED_NOW + timedelta(seconds=5)
    telemetry.put_snapshot(snap2)

    nodes = {n["node_id"]: n for n in client.get("/api/v1/fleet").json()["nodes"]}
    assert nodes["node-1"]["health"] == "online"
    assert nodes["node-1"]["telemetry_age_seconds"] == 0.0
    assert nodes["node-2"]["health"] == "offline"
    assert nodes["node-2"]["free_gpu_count"] == 0

    # Advancing wall clock during live Route-2 RPCs: telemetry sampled after request start
    # must be compared against post-fetch clock, not pre-Slurm request-start clock.
    config, slurm, live_tel, notifier = _make_baseline_adapters()
    clock_state = {"t": FIXED_NOW}

    class LiveSamplingTelemetry:
        def get_node_telemetry(self, node_id: str):
            clock_state["t"] = clock_state["t"] + timedelta(seconds=1.5)
            snap = live_tel.get_node_telemetry(node_id)
            return snap.model_copy(update={"sampled_at": clock_state["t"]})

    live_client = TestClient(
        create_app(
            config=config,
            slurm=slurm,
            telemetry=LiveSamplingTelemetry(),
            notifier=notifier,
            clock=lambda: clock_state["t"],
        )
    )
    node1 = live_client.get("/api/nodes/node-1").json()
    assert node1["health"] == "online"
    assert node1["telemetry_age_seconds"] == 0.0



@pytest.mark.parametrize(
    "state",
    [
        "maint",
        "idle+maint",
        "mixed+maint",
        "allocated+maint",
        "idle$",
        "mixed$",
        "allocated$",
        "idle+maintenance+reserved",
        "mixed+maintenance+reserved",
        "allocated+maintenance+reserved",
    ],
)
def test_maintenance_state_preserves_jobs_without_free_capacity(state):
    client, slurm, _, _ = _build_client()
    node = slurm.get_node("node-1")
    node.slurm_state = state
    slurm.upsert_node(node)
    view = client.get("/api/nodes/node-1").json()
    assert view["health"] == "online"
    assert "maintenance" in view["health_note"].lower()
    assert view["gpus"][0]["job_id"] == "101"
    assert view["gpus"][0]["state"] == "busy_batch"
    assert view["gpus"][0]["owner"]["user_id"] == "alice"
    assert view["gpus"][1]["state"] == "unknown"
    assert view["running_jobs"][0]["job_id"] == "101"
    assert view["free_gpu_count"] == 0
    assert view["debug_command_presets"] == []


@pytest.mark.parametrize("state", ["down+maint", "drained+maint", "mixed$*", "down$"])
def test_maintenance_fail_closed_for_offline_or_drained_states(state):
    client, slurm, _, _ = _build_client()
    node = slurm.get_node("node-1")
    node.slurm_state = state
    slurm.upsert_node(node)
    view = client.get("/api/nodes/node-1").json()
    assert view["health"] in {"offline", "unknown"}
    assert view["health"] != "online"
    if state.endswith("*"):
        assert view["health"] == "offline"
    assert view["free_gpu_count"] == 0
    assert view["debug_command_presets"] == []


def test_maintenance_with_stale_telemetry_never_shows_free_capacity():
    client, slurm, telemetry, _ = _build_client()
    node = slurm.get_node("node-1")
    node.slurm_state = "mixed+maint"
    slurm.upsert_node(node)
    snapshot = telemetry.get_node_telemetry("node-1")
    snapshot.sampled_at = FIXED_NOW - timedelta(hours=1)
    telemetry.put_snapshot(snapshot)
    view = client.get("/api/nodes/node-1").json()
    assert view["health"] == "stale"
    assert view["free_gpu_count"] == 0
