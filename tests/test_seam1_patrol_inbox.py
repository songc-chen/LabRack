"""Seam 1 black-box acceptance tests for Milestone 2 (#06 Patrol & 1-to-1 Inbox)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

import pytest
from fastapi.testclient import TestClient

from labrack.adapters import (
    FakeIdentityVerifierAdapter,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
)
from labrack.api import create_app
from labrack.api.routers.inbox import router as inbox_router
from labrack.config import HelperConfig, UserIdentityConfig, load_config
from labrack.identity import IdentityResolver
from labrack.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
)
from labrack.services.auth import SESSION_COOKIE_NAME
from labrack.services.notifications import (
    NotificationService,
    NotificationValidationError,
)
from labrack.services.patrol import PatrolService
from labrack.store import OperationalStore

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
INITIAL_NOW = datetime(2026, 12, 10, 2, 0, 0, tzinfo=timezone.utc)


class MutableClock:
    """Deterministic controllable UTC clock for patrol windows, snoozes, and TTLs."""

    def __init__(self, current: datetime = INITIAL_NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


class SpyFakeSlurmAdapter(FakeSlurmAdapter):
    """FakeSlurmAdapter recording cancel_job / delete_reservation calls for invariants."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.cancel_calls: List[tuple[str, str]] = []
        self.delete_reservation_calls: List[tuple[str, str]] = []

    def cancel_job(self, node_id: str, job_id: str) -> None:
        self.cancel_calls.append((node_id, job_id))
        super().cancel_job(node_id, job_id)

    def delete_reservation(self, node_id: str, reservation_name: str) -> None:
        self.delete_reservation_calls.append((node_id, reservation_name))
        super().delete_reservation(node_id, reservation_name)


def _gpu(
    index: int,
    *,
    model: str = "RTX 6000D",
    vram_total_gb: float = 86.0,
    power_limit_watts: float = 600.0,
    compute_pct: float = 0.0,
    mem_ctrl_pct: float = 0.0,
    vram_used_gb: float = 0.2,
    power_watts: float = 30.0,
    active_pids: Optional[List[int]] = None,
    unmanaged_pids: Optional[List[int]] = None,
    unmanaged_pid_owners: Optional[dict[int, str]] = None,
    suspected_low_compute_minutes: int = 0,
) -> RawGpuTelemetry:
    return RawGpuTelemetry(
        index=index,
        model=model,
        compute_utilization_pct=compute_pct,
        memory_controller_pct=mem_ctrl_pct,
        vram_used_gb=vram_used_gb,
        vram_total_gb=vram_total_gb,
        power_watts=power_watts,
        power_limit_watts=power_limit_watts,
        active_pids=active_pids or [],
        unmanaged_pids=unmanaged_pids or [],
        unmanaged_pid_owners=unmanaged_pid_owners or {},
        suspected_low_compute_minutes=suspected_low_compute_minutes,
    )


def _build_m2_harness(
    tmp_path: Optional[Path] = None,
    *,
    extra_users: Optional[List[UserIdentityConfig]] = None,
    offline_notifier: bool = False,
    jobs: Optional[List[RawSlurmJob]] = None,
    reservations: Optional[List[RawSlurmReservation]] = None,
    node_1_gpus: Optional[List[RawGpuTelemetry]] = None,
    node_2_gpus: Optional[List[RawGpuTelemetry]] = None,
    node_3_gpus: Optional[List[RawGpuTelemetry]] = None,
):
    clock = MutableClock()
    config: HelperConfig = load_config(EXAMPLE_CONFIG_PATH)
    if extra_users:
        config = config.model_copy(update={"users": [*config.users, *extra_users]})

    all_jobs = list(jobs or [])
    node_job_gpus = {
        nid: sum(j.gpu_count for j in all_jobs if j.node_id == nid and j.raw_state == "RUNNING")
        for nid in ("node-1", "node-2", "node-3")
    }
    node_job_cpus = {
        nid: sum(j.cpus for j in all_jobs if j.node_id == nid and j.raw_state == "RUNNING")
        for nid in ("node-1", "node-2", "node-3")
    }
    node_job_mem = {
        nid: sum(j.mem_gb for j in all_jobs if j.node_id == nid and j.raw_state == "RUNNING")
        for nid in ("node-1", "node-2", "node-3")
    }

    slurm = SpyFakeSlurmAdapter(
        nodes=[
            RawSlurmNode(
                node_id="node-1",
                slurm_state="mixed" if node_job_gpus["node-1"] else "idle",
                cpus_total=44,
                cpus_allocated=node_job_cpus["node-1"],
                mem_total_gb=400,
                mem_allocated_gb=node_job_mem["node-1"],
                gpus_total=2,
                gpus_allocated=node_job_gpus["node-1"],
            ),
            RawSlurmNode(
                node_id="node-2",
                slurm_state="mixed" if node_job_gpus["node-2"] else "idle",
                cpus_total=30,
                cpus_allocated=node_job_cpus["node-2"],
                mem_total_gb=480,
                mem_allocated_gb=node_job_mem["node-2"],
                gpus_total=3,
                gpus_allocated=node_job_gpus["node-2"],
            ),
            RawSlurmNode(
                node_id="node-3",
                slurm_state="mixed" if node_job_gpus["node-3"] else "idle",
                cpus_total=120,
                cpus_allocated=node_job_cpus["node-3"],
                mem_total_gb=232,
                mem_allocated_gb=node_job_mem["node-3"],
                gpus_total=4,
                gpus_allocated=node_job_gpus["node-3"],
            ),
        ],
        jobs=all_jobs,
        reservations=list(reservations or []),
        clock=clock,
    )

    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-1",
                sampled_at=clock.current - timedelta(seconds=5),
                cpu_observed_pct=15.0,
                mem_observed_used_gb=32.0,
                mem_total_gb=451.0,
                gpus=node_1_gpus
                or [
                    _gpu(i, model="RTX 4090", vram_total_gb=24.0, power_limit_watts=450.0)
                    for i in range(2)
                ],
            ),
            RawNodeTelemetry(
                node_id="node-2",
                sampled_at=clock.current - timedelta(seconds=5),
                cpu_observed_pct=10.0,
                mem_observed_used_gb=24.0,
                mem_total_gb=515.0,
                gpus=node_2_gpus
                or [
                    _gpu(i, model="RTX 6000 Ada", vram_total_gb=48.0, power_limit_watts=300.0)
                    for i in range(3)
                ],
            ),
            RawNodeTelemetry(
                node_id="node-3",
                sampled_at=clock.current - timedelta(seconds=5),
                cpu_observed_pct=12.0,
                mem_observed_used_gb=40.0,
                mem_total_gb=257.0,
                gpus=node_3_gpus
                or [
                    _gpu(i, model="RTX 6000D", vram_total_gb=86.0, power_limit_watts=600.0)
                    for i in range(4)
                ],
            ),
        ]
    )

    notifier = InMemoryPrivateNotifier(offline=offline_notifier)
    db_path = str(tmp_path / "state.db") if tmp_path is not None else None
    store = OperationalStore(db_path, clock=clock)
    verifier = FakeIdentityVerifierAdapter(store=store, clock=clock)
    identity = IdentityResolver(config.users)

    app = create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=notifier,
        clock=clock,
        store=store,
        identity_verifier=verifier,
        static_dir=None,
    )
    # Wave 2 isolation: mount inbox router under both /api/v1 and /api.
    app.include_router(inbox_router, prefix="/api/v1")
    app.include_router(inbox_router, prefix="/api")

    notification_service = NotificationService(
        config=config,
        store=store,
        notifier=notifier,
        slurm=slurm,
        identity=identity,
        clock=clock,
    )
    app.state.notification_service = notification_service
    patrol = PatrolService(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        store=store,
        notifications=notification_service,
        identity=identity,
        clock=clock,
    )
    client = TestClient(app)
    return {
        "app": app,
        "client": client,
        "clock": clock,
        "config": config,
        "slurm": slurm,
        "telemetry": telemetry,
        "notifier": notifier,
        "store": store,
        "notifications": notification_service,
        "patrol": patrol,
    }


def _mint_bearer_token(
    client: TestClient,
    clock: MutableClock,
    *,
    node_id: str,
    local_username: str,
    scope: str = "cli",
    nonce: str,
) -> str:
    proof = FakeIdentityVerifierAdapter.make_proof(
        node_id=node_id,
        local_username=local_username,
        nonce=nonce,
        issued_at=clock.current,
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
                "issued_at": clock.current.isoformat(),
                "nonce": nonce,
                "proof": proof,
                "mechanism": "so_peercred",
            },
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _refresh_fresh_telemetry(h: dict, **overrides: List[RawGpuTelemetry]) -> None:
    """Refresh sampled_at timestamps on all nodes (optionally replacing GPU snapshots)."""
    clock: MutableClock = h["clock"]
    telemetry: FakeTelemetryAdapter = h["telemetry"]
    for nid in ("node-1", "node-2", "node-3"):
        snap = telemetry.get_node_telemetry(nid)
        snap.sampled_at = clock.current - timedelta(seconds=5)
        if nid in overrides:
            snap.gpus = overrides[nid]
        telemetry.put_snapshot(snap)


# ---------------------------------------------------------------------------
# 1. Externally Occupied GPU Detection & 1-to-1 Routing
# ---------------------------------------------------------------------------


def test_externally_occupied_gpu_unallocated_mapped_pid_routes_1_to_1_and_excludes_free_capacity(
    tmp_path,
):
    h = _build_m2_harness(
        tmp_path,
        node_2_gpus=[
            _gpu(
                0,
                model="RTX 6000 Ada",
                vram_total_gb=48.0,
                power_limit_watts=300.0,
                compute_pct=72.0,
                vram_used_gb=20.0,
                power_watts=230.0,
                active_pids=[9101],
                unmanaged_pids=[9101],
                unmanaged_pid_owners={9101: "bob_lab"},
            ),
            _gpu(1, model="RTX 6000 Ada", vram_total_gb=48.0, power_limit_watts=300.0),
            _gpu(2, model="RTX 6000 Ada", vram_total_gb=48.0, power_limit_watts=300.0),
        ],
    )
    try:
        res1 = h["patrol"].run_tick()
        assert res1.inspected_nodes == 3
        assert res1.skipped_nodes == []
        assert res1.alerts_by_category == {"externally_occupied": 1}

        # Strictly 1-to-1 to bob (mapped from bob_lab on node-2), zero to alice/carol.
        notifier: InMemoryPrivateNotifier = h["notifier"]
        assert len(notifier.messages) == 1
        assert len(notifier.messages_for("bob")) == 1
        assert notifier.messages_for("alice") == []
        assert notifier.messages_for("carol") == []
        msg = notifier.messages_for("bob")[0]
        assert msg.category == "externally_occupied"
        assert "node-2" in msg.title
        assert "9101" in msg.body

        # Public fleet excludes externally occupied GPU from free_gpu_count.
        fleet = h["client"].get("/api/v1/fleet").json()
        node2 = next(n for n in fleet["nodes"] if n["node_id"] == "node-2")
        assert node2["externally_occupied_gpu_count"] == 1
        assert node2["free_gpu_count"] == 2
        assert node2["gpus"][0]["state"] == "externally_occupied"
        assert node2["gpus"][0]["attention_flag"] == "externally_occupied"

        # Repeated ticks deduplicate and never auto-kill.
        h["clock"].advance(minutes=2)
        _refresh_fresh_telemetry(h)
        res2 = h["patrol"].run_tick()
        assert res2.notifications_sent == 0
        assert len(notifier.messages) == 1
        assert h["slurm"].cancel_calls == []
    finally:
        h["store"].close()


def test_externally_occupied_gpu_unmapped_uid_falls_back_1_to_1_to_admins_without_broadcast(
    tmp_path,
):
    extra_admin = UserIdentityConfig(
        user_id="dave",
        display_name="Dave",
        aliases={"node-1": "dave", "node-3": "dave"},
        is_admin=True,
    )
    h = _build_m2_harness(
        tmp_path,
        extra_users=[extra_admin],
        node_3_gpus=[
            _gpu(
                0,
                compute_pct=65.0,
                vram_used_gb=30.0,
                power_watts=400.0,
                active_pids=[9202],
                unmanaged_pids=[9202],
                unmanaged_pid_owners={9202: "unmapped_ssh_user"},
            ),
            _gpu(1),
            _gpu(2),
            _gpu(3),
        ],
    )
    try:
        res = h["patrol"].run_tick()
        assert res.alerts_by_category == {"externally_occupied": 2}

        notifier: InMemoryPrivateNotifier = h["notifier"]
        # One 1-to-1 message per allowlisted admin (alice & dave), zero broadcasts, zero non-admins.
        assert {m.recipient_user_id for m in notifier.messages} == {"alice", "dave"}
        assert len(notifier.messages_for("alice")) == 1
        assert len(notifier.messages_for("dave")) == 1
        assert notifier.messages_for("bob") == []
        assert notifier.messages_for("carol") == []
        for m in notifier.messages:
            assert "@" not in m.recipient_user_id
    finally:
        h["store"].close()


def test_externally_occupied_allocated_gpu_routes_to_job_owner_and_never_auto_kills(
    tmp_path,
):
    running_job = RawSlurmJob(
        job_id="101",
        node_id="node-1",
        local_username="carol",
        qos="normal",
        raw_state="RUNNING",
        gpu_count=1,
        allocated_gpu_indices=[0],
        cpus=22,
        mem_gb=200.0,
        walltime_limit_minutes=720,
        elapsed_minutes=30,
        submitted_at=INITIAL_NOW - timedelta(hours=1),
        started_at=INITIAL_NOW - timedelta(minutes=30),
    )
    h = _build_m2_harness(
        tmp_path,
        jobs=[running_job],
        node_1_gpus=[
            _gpu(
                0,
                model="RTX 4090",
                vram_total_gb=24.0,
                power_limit_watts=450.0,
                compute_pct=80.0,
                vram_used_gb=16.0,
                power_watts=350.0,
                active_pids=[1001, 9303],
                unmanaged_pids=[9303],
                unmanaged_pid_owners={},  # Even without PID owner lookup, job owner gets the alert.
            ),
            _gpu(1, model="RTX 4090", vram_total_gb=24.0, power_limit_watts=450.0),
        ],
    )
    try:
        res = h["patrol"].run_tick()
        assert res.alerts_by_category == {"externally_occupied": 1}
        assert len(h["notifier"].messages_for("carol")) == 1
        assert h["notifier"].messages_for("alice") == []
        assert h["slurm"].cancel_calls == []
        assert h["slurm"].get_job("node-1", "101").raw_state == "RUNNING"
    finally:
        h["store"].close()


# ---------------------------------------------------------------------------
# 2. Suspected Idle Squatting (Raw Counter + Multi-Tick + Dedup + Snooze + Non-Shaming)
# ---------------------------------------------------------------------------


def test_idle_squatting_raw_low_compute_minutes_triggers_calm_flag_and_private_nudge(
    tmp_path,
):
    running_job = RawSlurmJob(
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
        elapsed_minutes=90,
        submitted_at=INITIAL_NOW - timedelta(hours=2),
        started_at=INITIAL_NOW - timedelta(minutes=90),
    )
    h = _build_m2_harness(
        tmp_path,
        jobs=[running_job],
        node_3_gpus=[
            _gpu(
                0,
                compute_pct=1.0,
                mem_ctrl_pct=2.0,
                vram_used_gb=24.0,
                power_watts=45.0,
                active_pids=[4401],
                suspected_low_compute_minutes=35,
            ),
            _gpu(1),
            _gpu(2),
            _gpu(3),
        ],
    )
    try:
        res = h["patrol"].run_tick()
        assert res.alerts_by_category == {"idle_nudge": 1}
        assert h["slurm"].cancel_calls == []
        assert h["slurm"].get_job("node-3", "301").raw_state == "RUNNING"

        # Public fleet displays neutral calm amber flag without shaming language.
        fleet_resp = h["client"].get("/api/v1/fleet")
        assert fleet_resp.status_code == 200
        node3 = next(n for n in fleet_resp.json()["nodes"] if n["node_id"] == "node-3")
        gpu0 = node3["gpus"][0]
        assert gpu0["attention_flag"] == "low_compute"
        assert gpu0["attention_label"] == "Low compute (35m)"
        fleet_text = fleet_resp.text.lower()
        for shaming_term in ("squat", "hog", "abuser", "waste", "punish", "kill"):
            assert shaming_term not in fleet_text

        # Only job owner (bob) sees the private nudge in inbox; alice and carol do not.
        bob_tok = _mint_bearer_token(
            h["client"], h["clock"], node_id="node-3", local_username="bob", nonce="n-bob-1"
        )
        alice_tok = _mint_bearer_token(
            h["client"], h["clock"], node_id="node-3", local_username="alice", nonce="n-alice-1"
        )
        bob_inbox = h["client"].get("/api/v1/inbox", headers=_auth_headers(bob_tok)).json()
        alice_inbox = h["client"].get("/api/v1/inbox", headers=_auth_headers(alice_tok)).json()
        assert bob_inbox["unread_count"] == 1
        assert len(bob_inbox["messages"]) == 1
        card = bob_inbox["messages"][0]
        assert card["category"] == "idle_nudge"
        assert card["action_type"] == "cancel_job"
        assert "snooze_idle" in card["action_payload"]["available_actions"]
        assert alice_inbox["messages"] == []
    finally:
        h["store"].close()


def test_idle_squatting_multi_tick_sustained_thresholds_dedup_and_snooze_window(
    tmp_path,
):
    running_job = RawSlurmJob(
        job_id="302",
        node_id="node-3",
        local_username="bob",
        qos="normal",
        raw_state="RUNNING",
        gpu_count=2,
        allocated_gpu_indices=[0, 1],
        cpus=60,
        mem_gb=116.0,
        walltime_limit_minutes=1440,
        elapsed_minutes=45,
        submitted_at=INITIAL_NOW - timedelta(hours=1),
        started_at=INITIAL_NOW - timedelta(minutes=45),
    )
    idle_gpus = [
        _gpu(
            0,
            compute_pct=4.5,
            mem_ctrl_pct=5.0,
            vram_used_gb=2.5,
            power_watts=150.0,  # exact 0.25 * 600W TDP boundary
            active_pids=[5100],
            suspected_low_compute_minutes=0,
        ),
        _gpu(
            1,
            compute_pct=2.0,
            mem_ctrl_pct=3.0,
            vram_used_gb=10.0,
            power_watts=90.0,
            active_pids=[5101],
            suspected_low_compute_minutes=0,
        ),
        _gpu(2),
        _gpu(3),
    ]
    h = _build_m2_harness(tmp_path, jobs=[running_job], node_3_gpus=idle_gpus)
    try:
        # Tick 1 at t=0: first idle sample -> no alert yet.
        assert h["patrol"].run_tick().notifications_sent == 0

        # Tick 2 at t=29m: still below 30m window -> no alert yet.
        h["clock"].advance(minutes=29)
        _refresh_fresh_telemetry(h)
        assert h["patrol"].run_tick().notifications_sent == 0

        # Tick 3 at t=30m: sustained >= 30m across >=2 samples -> emits 1 nudge.
        h["clock"].advance(minutes=1)
        _refresh_fresh_telemetry(h)
        res3 = h["patrol"].run_tick()
        assert res3.alerts_by_category == {"idle_nudge": 1}
        assert len(h["notifier"].messages_for("bob")) == 1

        # Tick 4 at t=35m: deduplicated -> zero spam.
        h["clock"].advance(minutes=5)
        _refresh_fresh_telemetry(h)
        assert h["patrol"].run_tick().notifications_sent == 0

        # Bob snoozes the nudge card via HTTP (default idle_snooze_minutes = 120).
        bob_tok = _mint_bearer_token(
            h["client"], h["clock"], node_id="node-3", local_username="bob", nonce="n-bob-snz"
        )
        msg_id = h["notifier"].messages_for("bob")[0].message_id
        assert msg_id is not None
        snooze_resp = h["client"].post(
            f"/api/v1/inbox/{msg_id}/snooze",
            headers=_auth_headers(bob_tok),
        )
        assert snooze_resp.status_code == 200
        snooze_body = snooze_resp.json()
        assert snooze_body["status"] == "acted"
        assert snooze_body["action_executed"] == "snooze_idle"
        assert datetime.fromisoformat(snooze_body["snoozed_until"]) == (
            h["clock"].current + timedelta(minutes=120)
        )

        # Repeated patrol ticks during snooze window (at +60m and +119m) suppress re-alerting.
        h["clock"].advance(minutes=60)
        _refresh_fresh_telemetry(h)
        assert h["patrol"].run_tick().notifications_sent == 0

        h["clock"].advance(minutes=59)
        _refresh_fresh_telemetry(h)
        assert h["patrol"].run_tick().notifications_sent == 0

        # Once snooze window expires (+1m -> 120m elapsed) while still idle, re-alerts once.
        h["clock"].advance(minutes=1)
        _refresh_fresh_telemetry(h)
        res_after = h["patrol"].run_tick()
        assert res_after.alerts_by_category == {"idle_nudge": 1}
        assert len(h["notifier"].messages_for("bob")) == 2
        assert h["slurm"].cancel_calls == []
    finally:
        h["store"].close()


def test_idle_squatting_ignores_active_or_partial_multi_gpu_jobs(tmp_path):
    multi_gpu_job = RawSlurmJob(
        job_id="305",
        node_id="node-3",
        local_username="bob",
        qos="normal",
        raw_state="RUNNING",
        gpu_count=2,
        allocated_gpu_indices=[0, 1],
        cpus=60,
        mem_gb=116.0,
        walltime_limit_minutes=1440,
        elapsed_minutes=60,
        submitted_at=INITIAL_NOW - timedelta(hours=2),
        started_at=INITIAL_NOW - timedelta(hours=1),
    )
    h = _build_m2_harness(
        tmp_path,
        jobs=[multi_gpu_job],
        node_3_gpus=[
            # GPU 0 looks idle, but GPU 1 is actively computing -> must NOT trigger idle nudge.
            _gpu(0, compute_pct=0.0, mem_ctrl_pct=0.0, vram_used_gb=20.0, power_watts=40.0),
            _gpu(1, compute_pct=85.0, mem_ctrl_pct=60.0, vram_used_gb=40.0, power_watts=420.0),
            _gpu(2),
            _gpu(3),
        ],
    )
    try:
        assert h["patrol"].run_tick().notifications_sent == 0
        h["clock"].advance(minutes=45)
        _refresh_fresh_telemetry(h)
        assert h["patrol"].run_tick().notifications_sent == 0
        assert h["notifier"].messages == []
    finally:
        h["store"].close()


# ---------------------------------------------------------------------------
# 3. Expiring Walltime (Capped at Half of Short Job Walltime)
# ---------------------------------------------------------------------------


def test_expiring_walltime_respects_half_cap_for_short_dev_job_and_deduplicates(
    tmp_path,
):
    short_dev_job = RawSlurmJob(
        job_id="105",
        node_id="node-1",
        local_username="alice_w1",
        qos="dev",
        raw_state="RUNNING",
        gpu_count=1,
        allocated_gpu_indices=[0],
        cpus=22,
        mem_gb=200.0,
        walltime_limit_minutes=15,
        elapsed_minutes=0,
        submitted_at=INITIAL_NOW,
        started_at=INITIAL_NOW,
    )
    long_batch_job = RawSlurmJob(
        job_id="306",
        node_id="node-3",
        local_username="carol_c",
        qos="normal",
        raw_state="RUNNING",
        gpu_count=1,
        allocated_gpu_indices=[0],
        cpus=30,
        mem_gb=58.0,
        walltime_limit_minutes=120,
        elapsed_minutes=104,  # 16m remaining > 15m warning_cap
        submitted_at=INITIAL_NOW - timedelta(hours=2),
        started_at=INITIAL_NOW - timedelta(minutes=104),
    )
    h = _build_m2_harness(
        tmp_path,
        jobs=[short_dev_job, long_batch_job],
        node_1_gpus=[
            _gpu(0, model="RTX 4090", vram_total_gb=24.0, power_limit_watts=450.0, compute_pct=70.0, vram_used_gb=12.0, power_watts=300.0, active_pids=[111]),
            _gpu(1, model="RTX 4090", vram_total_gb=24.0, power_limit_watts=450.0),
        ],
        node_3_gpus=[
            _gpu(0, compute_pct=70.0, vram_used_gb=30.0, power_watts=380.0, active_pids=[222]),
            _gpu(1),
            _gpu(2),
            _gpu(3),
        ],
    )
    try:
        # t=0: 15-min dev job has 15m left (threshold=7m); 120-min job has 16m left (threshold=15m).
        res0 = h["patrol"].run_tick()
        assert res0.notifications_sent == 0

        # Advance 7m -> dev job has 8m left (> 7m), batch job has 9m left (<= 15m -> fires!).
        h["clock"].advance(minutes=7)
        for j in h["slurm"]._jobs["node-1"]:
            j.elapsed_minutes = 7
        for j in h["slurm"]._jobs["node-3"]:
            j.elapsed_minutes = 111
        _refresh_fresh_telemetry(h)

        res1 = h["patrol"].run_tick()
        assert res1.alerts_by_category == {"walltime_warning": 1}
        assert len(h["notifier"].messages_for("carol")) == 1
        assert h["notifier"].messages_for("alice") == []

        # Advance 1 more minute -> dev job now at 7m remaining (<= 7m) -> fires ONCE for alice!
        h["clock"].advance(minutes=1)
        for j in h["slurm"]._jobs["node-1"]:
            j.elapsed_minutes = 8
        for j in h["slurm"]._jobs["node-3"]:
            j.elapsed_minutes = 112
        _refresh_fresh_telemetry(h)

        res2 = h["patrol"].run_tick()
        assert res2.alerts_by_category == {"walltime_warning": 1}
        assert len(h["notifier"].messages_for("alice")) == 1
        assert "7m" in h["notifier"].messages_for("alice")[0].title
        assert len(h["notifier"].messages_for("carol")) == 1

        # Further tick near expiration -> both deduplicated, zero repeats.
        h["clock"].advance(minutes=5)
        for j in h["slurm"]._jobs["node-1"]:
            j.elapsed_minutes = 13
        for j in h["slurm"]._jobs["node-3"]:
            j.elapsed_minutes = 117
        _refresh_fresh_telemetry(h)
        assert h["patrol"].run_tick().notifications_sent == 0
    finally:
        h["store"].close()


# ---------------------------------------------------------------------------
# 4. Extended Unused Exclusive Reservation (Timer Paused While Draining)
# ---------------------------------------------------------------------------


def test_unused_reservation_timer_pauses_while_draining_and_nudges_collaborators_1_to_1(
    tmp_path,
):
    draining_non_res_job = RawSlurmJob(
        job_id="399",
        node_id="node-3",
        local_username="carol_c",
        qos="normal",
        raw_state="RUNNING",
        gpu_count=1,
        allocated_gpu_indices=[2],  # Overlapping reserved GPU 2 while draining!
        cpus=30,
        mem_gb=58.0,
        walltime_limit_minutes=1440,
        elapsed_minutes=60,
        submitted_at=INITIAL_NOW - timedelta(hours=2),
        started_at=INITIAL_NOW - timedelta(hours=1),
        reservation_name=None,
    )
    reservation = RawSlurmReservation(
        reservation_name="sprint-gpu2",
        node_id="node-3",
        local_usernames=["alice", "bob"],
        gpu_count=1,
        gpu_indices=[2],
        whole_node=False,
        start_time=INITIAL_NOW - timedelta(minutes=30),
        end_time=INITIAL_NOW + timedelta(days=2),
        flags=["IGNORE_JOBS"],
        reason="Joint ablation sprint",
    )
    h = _build_m2_harness(
        tmp_path,
        jobs=[draining_non_res_job],
        reservations=[reservation],
        node_3_gpus=[
            _gpu(0),
            _gpu(1),
            _gpu(2, compute_pct=75.0, vram_used_gb=32.0, power_watts=400.0, active_pids=[777]),
            _gpu(3),
        ],
    )
    try:
        # Draining non-reservation job runs for 4h: timer must NOT accumulate during drain.
        for _ in range(4):
            assert h["patrol"].run_tick().notifications_sent == 0
            h["clock"].advance(hours=1)
            _refresh_fresh_telemetry(h)

        # At t=4h, draining job finishes; GPU 2 is now clear.
        h["slurm"]._jobs["node-3"][0].raw_state = "COMPLETED"
        _refresh_fresh_telemetry(
            h,
            **{
                "node-3": [_gpu(0), _gpu(1), _gpu(2), _gpu(3)],
            },
        )
        # First clear tick at t=4h starts the 6h unused timer.
        assert h["patrol"].run_tick().notifications_sent == 0

        # At t=9h59m (5h59m continuous clear time, even though reservation started 10h29m ago): no alert!
        h["clock"].advance(hours=5, minutes=59)
        _refresh_fresh_telemetry(h)
        assert h["patrol"].run_tick().notifications_sent == 0

        # At t=10h00m (6h00m continuous clear time): nudges alice and bob 1-to-1 with release_reservation.
        h["clock"].advance(minutes=1)
        _refresh_fresh_telemetry(h)
        res = h["patrol"].run_tick()
        assert res.alerts_by_category == {"unused_reservation": 2}
        assert len(h["notifier"].messages_for("alice")) == 1
        assert len(h["notifier"].messages_for("bob")) == 1
        assert h["notifier"].messages_for("carol") == []
        for owner_id in ("alice", "bob"):
            card = h["notifier"].messages_for(owner_id)[0]
            assert card.action_type == "release_reservation"
            assert card.action_payload["reservation_name"] == "sprint-gpu2"

        # Repeated tick at t=11h deduplicates cleanly.
        h["clock"].advance(hours=1)
        _refresh_fresh_telemetry(h)
        assert h["patrol"].run_tick().notifications_sent == 0
    finally:
        h["store"].close()


# ---------------------------------------------------------------------------
# 5. Stale / Unreachable / Offline Node Isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fault_mode",
    ["stale_91s", "future_ts", "naive_ts", "slurm_unreachable", "telemetry_unreachable", "slurm_down"],
)
def test_stale_or_unreachable_nodes_are_skipped_without_false_alerts(tmp_path, fault_mode):
    # Job on node-1 would trigger BOTH walltime_warning and idle_nudge if node-1 were trusted,
    # while node-1 GPU 1 has unmanaged_pids=[888] that would trigger externally_occupied.
    faulty_node_job = RawSlurmJob(
        job_id="199",
        node_id="node-1",
        local_username="bob",
        qos="normal",
        raw_state="RUNNING",
        gpu_count=1,
        allocated_gpu_indices=[0],
        cpus=22,
        mem_gb=200.0,
        walltime_limit_minutes=60,
        elapsed_minutes=58,
        submitted_at=INITIAL_NOW - timedelta(hours=1),
        started_at=INITIAL_NOW - timedelta(minutes=58),
    )
    # Healthy node-3 job triggers walltime_warning to prove healthy nodes still run.
    healthy_node_job = RawSlurmJob(
        job_id="399",
        node_id="node-3",
        local_username="carol_c",
        qos="normal",
        raw_state="RUNNING",
        gpu_count=1,
        allocated_gpu_indices=[0],
        cpus=30,
        mem_gb=58.0,
        walltime_limit_minutes=60,
        elapsed_minutes=55,
        submitted_at=INITIAL_NOW - timedelta(hours=1),
        started_at=INITIAL_NOW - timedelta(minutes=55),
    )
    h = _build_m2_harness(
        tmp_path,
        jobs=[faulty_node_job, healthy_node_job],
        node_1_gpus=[
            _gpu(0, model="RTX 4090", vram_total_gb=24.0, power_limit_watts=450.0, suspected_low_compute_minutes=45),
            _gpu(1, model="RTX 4090", vram_total_gb=24.0, power_limit_watts=450.0, unmanaged_pids=[888], unmanaged_pid_owners={888: "alice_w1"}),
        ],
        node_3_gpus=[
            _gpu(0, compute_pct=80.0, vram_used_gb=30.0, power_watts=400.0, active_pids=[333]),
            _gpu(1),
            _gpu(2),
            _gpu(3),
        ],
    )
    try:
        snap1 = h["telemetry"].get_node_telemetry("node-1")
        if fault_mode == "stale_91s":
            snap1.sampled_at = h["clock"].current - timedelta(seconds=91)
            h["telemetry"].put_snapshot(snap1)
        elif fault_mode == "future_ts":
            snap1.sampled_at = h["clock"].current + timedelta(seconds=5)
            h["telemetry"].put_snapshot(snap1)
        elif fault_mode == "naive_ts":
            snap1.sampled_at = h["clock"].current.replace(tzinfo=None)
            h["telemetry"].put_snapshot(snap1)
        elif fault_mode == "slurm_unreachable":
            h["slurm"].set_node_unreachable("node-1", True)
        elif fault_mode == "telemetry_unreachable":
            h["telemetry"].set_node_unreachable("node-1", True)
        elif fault_mode == "slurm_down":
            n1 = h["slurm"].get_node("node-1")
            n1.slurm_state = "DOWN*"
            h["slurm"].upsert_node(n1)

        res = h["patrol"].run_tick()
        assert res.skipped_nodes == ["node-1"]
        assert res.inspected_nodes == 2
        # Zero alerts from node-1 (bob and alice untouched); healthy node-3 still alerts carol.
        assert h["notifier"].messages_for("bob") == []
        assert h["notifier"].messages_for("alice") == []
        assert len(h["notifier"].messages_for("carol")) == 1
    finally:
        h["store"].close()


# ---------------------------------------------------------------------------
# 6. Strict 1-to-1 Routing & Silent Failure Degradation
# ---------------------------------------------------------------------------


def test_broadcast_targets_rejected_and_offline_notifier_degrades_silently(tmp_path):
    running_job = RawSlurmJob(
        job_id="308",
        node_id="node-3",
        local_username="bob",
        qos="normal",
        raw_state="RUNNING",
        gpu_count=1,
        allocated_gpu_indices=[0],
        cpus=30,
        mem_gb=58.0,
        walltime_limit_minutes=60,
        elapsed_minutes=55,
        submitted_at=INITIAL_NOW - timedelta(hours=1),
        started_at=INITIAL_NOW - timedelta(minutes=55),
    )
    h = _build_m2_harness(
        tmp_path,
        offline_notifier=True,
        jobs=[running_job],
        node_3_gpus=[
            _gpu(0, compute_pct=70.0, vram_used_gb=25.0, power_watts=350.0, active_pids=[666]),
            _gpu(1),
            _gpu(2),
            _gpu(3),
        ],
    )
    try:
        # 1. Broadcast / group targets must always be rejected at NotificationService boundary.
        for bad_target in ("@all", "all", "@everyone", "everyone", "group", "broadcast", "@here", "alice,bob", "alice;bob"):
            with pytest.raises(NotificationValidationError):
                h["notifications"].send_private_notification(
                    recipient_user_id=bad_target,
                    category="walltime_warning",
                    title="Should fail",
                    body="No broadcasts allowed",
                )

        # 2. With InMemoryPrivateNotifier(offline=True), patrol ticks succeed and persist inbox cards!
        res = h["patrol"].run_tick()
        assert res.alerts_by_category == {"walltime_warning": 1}
        assert len(res.emitted_message_ids) == 1

        # 3. Bob's Web/CLI inbox still contains the persisted card and HTTP actions work normally.
        bob_tok = _mint_bearer_token(
            h["client"], h["clock"], node_id="node-3", local_username="bob", nonce="n-bob-off"
        )
        inbox = h["client"].get("/api/v1/inbox", headers=_auth_headers(bob_tok))
        assert inbox.status_code == 200
        assert inbox.json()["unread_count"] == 1
        assert inbox.json()["messages"][0]["category"] == "walltime_warning"
    finally:
        h["store"].close()


# ---------------------------------------------------------------------------
# 7. Inbox HTTP API, Dual-Route Parity, Scope Enforcement, Actions & Prefs
# ---------------------------------------------------------------------------


def test_inbox_http_api_dual_route_parity_isolation_agent_rejection_and_actions(
    tmp_path,
):
    bob_job = RawSlurmJob(
        job_id="310",
        node_id="node-3",
        local_username="bob",
        qos="normal",
        raw_state="RUNNING",
        gpu_count=1,
        allocated_gpu_indices=[0],
        cpus=30,
        mem_gb=58.0,
        walltime_limit_minutes=720,
        elapsed_minutes=60,
        submitted_at=INITIAL_NOW - timedelta(hours=2),
        started_at=INITIAL_NOW - timedelta(hours=1),
    )
    alice_res = RawSlurmReservation(
        reservation_name="alice-sprint",
        node_id="node-3",
        local_usernames=["alice"],
        gpu_count=1,
        gpu_indices=[2],
        whole_node=False,
        start_time=INITIAL_NOW - timedelta(hours=8),
        end_time=INITIAL_NOW + timedelta(days=1),
        flags=["IGNORE_JOBS"],
        reason="Sprint",
    )
    h = _build_m2_harness(
        tmp_path,
        jobs=[bob_job],
        reservations=[alice_res],
        node_3_gpus=[
            _gpu(0, suspected_low_compute_minutes=35, vram_used_gb=12.0, power_watts=40.0, active_pids=[701]),
            _gpu(1),
            _gpu(2),
            _gpu(3),
        ],
    )
    try:
        # Unauthenticated requests rejected (401) on both /api/v1 and /api.
        for prefix in ("/api/v1", "/api"):
            assert h["client"].get(f"{prefix}/inbox").status_code == 401
            assert h["client"].get(f"{prefix}/me/notifications").status_code == 401

        bob_cli = _mint_bearer_token(
            h["client"], h["clock"], node_id="node-3", local_username="bob", scope="cli", nonce="n-b-cli"
        )
        alice_cli = _mint_bearer_token(
            h["client"], h["clock"], node_id="node-3", local_username="alice", scope="cli", nonce="n-a-cli"
        )
        bob_agent = _mint_bearer_token(
            h["client"], h["clock"], node_id="node-3", local_username="bob", scope="agent", nonce="n-b-agt"
        )

        # Tick patrol to generate bob's idle_nudge and start alice's unused-reservation timer,
        # then advance 6h so alice gets an unused_reservation card too.
        h["patrol"].run_tick()
        h["clock"].advance(hours=6)
        _refresh_fresh_telemetry(h)
        h["patrol"].run_tick()

        # Dual-route parity for GET /inbox.
        bob_v1 = h["client"].get("/api/v1/inbox", headers=_auth_headers(bob_cli))
        bob_alias = h["client"].get("/api/inbox", headers=_auth_headers(bob_cli))
        assert bob_v1.status_code == 200
        assert bob_alias.status_code == 200
        assert bob_v1.json() == bob_alias.json()
        bob_msg_id = bob_v1.json()["messages"][0]["message_id"]

        alice_inbox = h["client"].get("/api/v1/inbox", headers=_auth_headers(alice_cli)).json()
        alice_msg_id = alice_inbox["messages"][0]["message_id"]

        # Agent-scoped Bearer tokens MUST be rejected (403) across all inbox & pref endpoints.
        for prefix in ("/api/v1", "/api"):
            assert h["client"].get(f"{prefix}/inbox", headers=_auth_headers(bob_agent)).status_code == 403
            assert h["client"].post(f"{prefix}/inbox/{bob_msg_id}/read", headers=_auth_headers(bob_agent)).status_code == 403
            assert h["client"].post(f"{prefix}/inbox/{bob_msg_id}/snooze", headers=_auth_headers(bob_agent)).status_code == 403
            assert h["client"].post(f"{prefix}/inbox/{bob_msg_id}/dismiss", headers=_auth_headers(bob_agent)).status_code == 403
            assert h["client"].post(f"{prefix}/inbox/{bob_msg_id}/action", headers=_auth_headers(bob_agent), json={"action": "cancel_job"}).status_code == 403
            assert h["client"].get(f"{prefix}/me/notifications", headers=_auth_headers(bob_agent)).status_code == 403
            assert h["client"].put(f"{prefix}/me/notifications", headers=_auth_headers(bob_agent), json={"inbox_enabled": True}).status_code == 403

        # Owner-only isolation: Bob cannot read/snooze/dismiss/act on Alice's card (403); unknown ID -> 404.
        for suffix in ("read", "snooze", "dismiss", "action"):
            assert (
                h["client"].post(
                    f"/api/v1/inbox/{alice_msg_id}/{suffix}",
                    headers=_auth_headers(bob_cli),
                ).status_code
                == 403
            )
            assert (
                h["client"].post(
                    f"/api/v1/inbox/msg_does_not_exist/{suffix}",
                    headers=_auth_headers(bob_cli),
                ).status_code
                == 404
            )

        # Mark read -> unread_count drops to 0.
        read_resp = h["client"].post(f"/api/inbox/{bob_msg_id}/read", headers=_auth_headers(bob_cli))
        assert read_resp.status_code == 200
        assert read_resp.json()["status"] == "read"
        assert h["client"].get("/api/v1/inbox", headers=_auth_headers(bob_cli)).json()["unread_count"] == 0

        # Confirm=false rejected with 400.
        no_confirm = h["client"].post(
            f"/api/v1/inbox/{bob_msg_id}/action",
            headers=_auth_headers(bob_cli),
            json={"action": "cancel_job", "confirm": False},
        )
        assert no_confirm.status_code == 400

        # Execute cancel_job action on Bob's idle_nudge card -> cancels Slurm job, writes audit_log, marks acted.
        act_bob = h["client"].post(
            f"/api/v1/inbox/{bob_msg_id}/action",
            headers=_auth_headers(bob_cli),
            json={"action": "cancel_job", "confirm": True, "reason": "Finished debugging"},
        )
        assert act_bob.status_code == 200, act_bob.text
        assert act_bob.json()["status"] == "acted"
        assert act_bob.json()["action_executed"] == "cancel_job"
        assert h["slurm"].get_job("node-3", "310").raw_state == "CANCELLED"

        # Repeat action on already-acted card -> 409 Conflict.
        replay_act = h["client"].post(
            f"/api/v1/inbox/{bob_msg_id}/action",
            headers=_auth_headers(bob_cli),
            json={"action": "cancel_job"},
        )
        assert replay_act.status_code == 409

        # Execute release_reservation action on Alice's card -> deletes reservation, logs audit, marks acted.
        act_alice = h["client"].post(
            f"/api/inbox/{alice_msg_id}/action",
            headers=_auth_headers(alice_cli),
            json={"action": "release_reservation", "confirm": True},
        )
        assert act_alice.status_code == 200, act_alice.text
        assert act_alice.json()["status"] == "acted"
        assert act_alice.json()["action_executed"] == "release_reservation"
        assert h["slurm"].list_reservations("node-3") == []

        # Verify immutable audit log entries for both actions.
        audits = h["store"].list_audit_log()
        audit_pairs = {(a.actor_user_id, a.action, a.target_id) for a in audits}
        assert ("bob", "cancel_job", "310") in audit_pairs
        assert ("alice", "release_reservation", "alice-sprint") in audit_pairs

        # Dismiss a newly sent card -> hidden by default, visible with ?include_dismissed=true.
        extra_card = h["notifications"].send_private_notification(
            recipient_user_id="bob",
            category="walltime_warning",
            title="Test dismiss",
            body="Dismiss me",
        )
        dis_resp = h["client"].post(
            f"/api/v1/inbox/{extra_card.message_id}/dismiss",
            headers=_auth_headers(bob_cli),
        )
        assert dis_resp.status_code == 200
        assert dis_resp.json()["status"] == "dismissed"
        default_ids = {
            m["message_id"]
            for m in h["client"].get("/api/v1/inbox", headers=_auth_headers(bob_cli)).json()["messages"]
        }
        all_ids = {
            m["message_id"]
            for m in h["client"]
            .get("/api/v1/inbox?include_dismissed=true", headers=_auth_headers(bob_cli))
            .json()["messages"]
        }
        assert extra_card.message_id not in default_ids
        assert extra_card.message_id in all_ids

        # Dismissed rows never consume active slots or change the global unread count.
        service = h["notifications"]
        before = service.list_inbox("bob").unread_count
        for title in ("First", "Second", "Hidden"):
            latest = service.send_private_notification(
                recipient_user_id="bob", category="swap_update", title=title, body="Update",
            )
        service.dismiss_message("bob", latest.message_id)
        active = service.list_inbox("bob", limit=1)
        history = service.list_inbox("bob", include_dismissed=True, limit=1)
        assert active.messages[0].title == "Second"
        assert history.messages[0].title == "Hidden"
        assert active.unread_count == history.unread_count == before + 2
    finally:
        h["store"].close()


def test_notification_prefs_get_put_validation_and_1_to_1_channel_dispatch(tmp_path):
    h = _build_m2_harness(tmp_path)
    try:
        # Pair a web session cookie to also verify cookie auth works on /inbox and /me/notifications.
        proof = FakeIdentityVerifierAdapter.make_proof(
            node_id="node-1",
            local_username="alice_w1",
            nonce="nonce-web-pair",
            issued_at=h["clock"].current,
            uid=1001,
        )
        mint = h["client"].post(
            "/api/v1/auth/pair/mint",
            json={
                "node_id": "node-1",
                "local_username": "alice_w1",
                "uid": 1001,
                "issued_at": h["clock"].current.isoformat(),
                "nonce": "nonce-web-pair",
                "proof": proof,
                "mechanism": "so_peercred",
            },
        )
        assert mint.status_code == 200
        ex = h["client"].post(
            "/api/v1/auth/pair/exchange",
            json={"code": mint.json()["pairing_code"], "label": "Alice Web"},
        )
        assert ex.status_code == 200
        assert h["client"].cookies.get(SESSION_COOKIE_NAME)

        # GET defaults via /api/me/notifications.
        prefs_get = h["client"].get("/api/me/notifications")
        assert prefs_get.status_code == 200
        assert prefs_get.json()["user_id"] == "alice"
        assert prefs_get.json()["enabled_channels"] == ["inbox"]

        # Reject broadcast target in personal channel update (400).
        bad_put = h["client"].put(
            "/api/v1/me/notifications",
            json={"wecom_user_id": "@all", "enabled_channels": ["inbox", "wecom"]},
        )
        assert bad_put.status_code == 400

        # Valid 1-to-1 channel preferences saved and persisted.
        ok_put = h["client"].put(
            "/api/v1/me/notifications",
            json={
                "inbox_enabled": True,
                "wecom_user_id": "alice_wecom_uid",
                "wxpusher_uid": "UID_alice_123",
                "email": "alice@lab.example",
                "enabled_channels": ["inbox", "wecom", "wxpusher", "email"],
            },
        )
        assert ok_put.status_code == 200
        body = ok_put.json()
        assert body["wecom_user_id"] == "alice_wecom_uid"
        assert body["wxpusher_uid"] == "UID_alice_123"
        assert body["email"] == "alice@lab.example"
        assert body["enabled_channels"] == ["inbox", "wecom", "wxpusher", "email"]

        # GET reflects persisted prefs.
        prefs_after = h["client"].get("/api/v1/me/notifications")
        assert prefs_after.status_code == 200
        assert prefs_after.json()["wecom_user_id"] == "alice_wecom_uid"

        # Sending a private notification dispatches 1-to-1 across all 4 enabled channels.
        h["notifications"].send_private_notification(
            recipient_user_id="alice",
            category="walltime_warning",
            title="Channel fanout check",
            body="Only to Alice across her personal channels",
        )
        alice_dispatches = h["notifier"].messages_for("alice")
        assert [m.channel for m in alice_dispatches] == [
            "inbox",
            "wecom",
            "wxpusher",
            "email",
        ]
        assert all(m.recipient_user_id == "alice" for m in alice_dispatches)
    finally:
        h["store"].close()


def test_inbox_action_snooze_idle_and_lazy_router_initialization(tmp_path):
    bob_job = RawSlurmJob(
        job_id="315",
        node_id="node-3",
        local_username="bob",
        qos="normal",
        raw_state="RUNNING",
        gpu_count=1,
        allocated_gpu_indices=[0],
        cpus=30,
        mem_gb=58.0,
        walltime_limit_minutes=720,
        elapsed_minutes=60,
        submitted_at=INITIAL_NOW - timedelta(hours=2),
        started_at=INITIAL_NOW - timedelta(hours=1),
    )
    h = _build_m2_harness(
        tmp_path,
        jobs=[bob_job],
        node_3_gpus=[
            _gpu(0, suspected_low_compute_minutes=35, vram_used_gb=12.0, power_watts=40.0, active_pids=[715]),
            _gpu(1),
            _gpu(2),
            _gpu(3),
        ],
    )
    try:
        # Force inbox.router to lazily construct NotificationService from app.state.
        delattr(h["app"].state, "notification_service")

        res = h["patrol"].run_tick()
        assert res.alerts_by_category == {"idle_nudge": 1}
        msg_id = h["notifier"].messages_for("bob")[0].message_id

        bob_cli = _mint_bearer_token(
            h["client"], h["clock"], node_id="node-3", local_username="bob", scope="cli", nonce="n-lazy"
        )
        act_snooze = h["client"].post(
            f"/api/v1/inbox/{msg_id}/action",
            headers=_auth_headers(bob_cli),
            json={"action": "snooze_idle", "confirm": True},
        )
        assert act_snooze.status_code == 200
        body = act_snooze.json()
        assert body["status"] == "acted"
        assert body["action_executed"] == "snooze_idle"
        assert body["snoozed_until"] is not None

        # Snooze suppresses re-alerting on subsequent patrol ticks.
        h["clock"].advance(minutes=30)
        _refresh_fresh_telemetry(h)
        assert h["patrol"].run_tick().notifications_sent == 0
    finally:
        h["store"].close()


def test_idle_squatting_after_snooze_and_activity_recovery_requires_full_window(
    tmp_path,
):
    bob_job = RawSlurmJob(
        job_id="318",
        node_id="node-3",
        local_username="bob",
        qos="normal",
        raw_state="RUNNING",
        gpu_count=1,
        allocated_gpu_indices=[0],
        cpus=30,
        mem_gb=58.0,
        walltime_limit_minutes=1440,
        elapsed_minutes=30,
        submitted_at=INITIAL_NOW - timedelta(hours=1),
        started_at=INITIAL_NOW - timedelta(minutes=30),
    )
    idle_gpu = _gpu(
        0,
        compute_pct=1.0,
        mem_ctrl_pct=1.0,
        vram_used_gb=16.0,
        power_watts=50.0,
        active_pids=[818],
    )
    active_gpu = _gpu(
        0,
        compute_pct=90.0,
        mem_ctrl_pct=70.0,
        vram_used_gb=40.0,
        power_watts=450.0,
        active_pids=[818],
    )
    h = _build_m2_harness(
        tmp_path,
        jobs=[bob_job],
        node_3_gpus=[idle_gpu, _gpu(1), _gpu(2), _gpu(3)],
    )
    try:
        # 1. Idle for 30m -> emits 1 nudge.
        assert h["patrol"].run_tick().notifications_sent == 0
        h["clock"].advance(minutes=30)
        _refresh_fresh_telemetry(h)
        assert h["patrol"].run_tick().alerts_by_category == {"idle_nudge": 1}

        # 2. Bob snoozes for 120m.
        bob_cli = _mint_bearer_token(
            h["client"], h["clock"], node_id="node-3", local_username="bob", scope="cli", nonce="n-rec"
        )
        msg_id = h["notifier"].messages_for("bob")[0].message_id
        assert (
            h["client"]
            .post(f"/api/v1/inbox/{msg_id}/snooze", headers=_auth_headers(bob_cli))
            .status_code
            == 200
        )

        # 3. Job resumes active compute at +10m (while still inside snooze window).
        h["clock"].advance(minutes=10)
        _refresh_fresh_telemetry(h, **{"node-3": [active_gpu, _gpu(1), _gpu(2), _gpu(3)]})
        assert h["patrol"].run_tick().notifications_sent == 0

        # 4. Snooze expires (+115m), job becomes idle again at t_idle_start.
        h["clock"].advance(minutes=115)
        _refresh_fresh_telemetry(h, **{"node-3": [idle_gpu, _gpu(1), _gpu(2), _gpu(3)]})
        assert h["patrol"].run_tick().notifications_sent == 0

        # 5. Only 1 minute of idle has elapsed since recovery -> MUST NOT re-alert yet!
        h["clock"].advance(minutes=1)
        _refresh_fresh_telemetry(h)
        assert h["patrol"].run_tick().notifications_sent == 0
    finally:
        h["store"].close()
