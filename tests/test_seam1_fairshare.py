"""Seam 1 black-box acceptance tests for Milestone 3 (#08 Cross-Node Global Fairshare & Nice)."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from lab_helper.adapters import (
    AdapterError,
    FakeIdentityVerifierAdapter,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
)
from lab_helper.api import create_app
from lab_helper.api.routers import fairshare as fairshare_router_mod
from lab_helper.config import HelperConfig, load_config
from lab_helper.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
)
from lab_helper.services.auth import SESSION_COOKIE_NAME
from lab_helper.services.fairshare import FairshareService
from lab_helper.services.nice_reconciler import NiceReconciler
from lab_helper.store import OperationalStore

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
INITIAL_NOW = datetime(2026, 12, 10, 4, 0, 0, tzinfo=timezone.utc)


class MutableClock:
    """Deterministic controllable UTC clock for slice recording and decay tests."""

    def __init__(self, current: datetime = INITIAL_NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


class SpySlurmAdapter(FakeSlurmAdapter):
    """FakeSlurmAdapter wrapper that records update_job_nice calls and optional faults."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.update_nice_calls: List[tuple[str, str, int]] = []
        self.fail_update_nice_for: set[tuple[str, str]] = set()

    def update_job_nice(self, node_id: str, job_id: str, nice: int) -> None:
        if (node_id, job_id) in self.fail_update_nice_for:
            raise AdapterError(f"Simulated scontrol nice update failure for {node_id}/{job_id}")
        self.update_nice_calls.append((node_id, job_id, nice))
        super().update_job_nice(node_id, job_id, nice)


def _make_baseline_nodes() -> List[RawSlurmNode]:
    return [
        RawSlurmNode(
            node_id="node-1",
            slurm_state="mixed",
            cpus_total=44,
            cpus_allocated=0,
            mem_total_gb=400,
            mem_allocated_gb=0,
            gpus_total=2,
            gpus_allocated=0,
        ),
        RawSlurmNode(
            node_id="node-2",
            slurm_state="mixed",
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
            cpus_allocated=0,
            mem_total_gb=232,
            mem_allocated_gb=0,
            gpus_total=4,
            gpus_allocated=0,
        ),
    ]


def _make_baseline_telemetry(now: datetime) -> FakeTelemetryAdapter:
    return FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-1",
                sampled_at=now - timedelta(seconds=5),
                cpu_observed_pct=10.0,
                mem_observed_used_gb=32.0,
                mem_total_gb=451.0,
                gpus=[
                    RawGpuTelemetry(
                        index=idx,
                        model="RTX 4090",
                        compute_utilization_pct=0.0,
                        vram_used_gb=0.1,
                        vram_total_gb=24.0,
                        power_watts=20.0,
                        power_limit_watts=450.0,
                    )
                    for idx in range(2)
                ],
            ),
            RawNodeTelemetry(
                node_id="node-2",
                sampled_at=now - timedelta(seconds=5),
                cpu_observed_pct=10.0,
                mem_observed_used_gb=32.0,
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
                sampled_at=now - timedelta(seconds=5),
                cpu_observed_pct=10.0,
                mem_observed_used_gb=32.0,
                mem_total_gb=257.0,
                gpus=[
                    RawGpuTelemetry(
                        index=idx,
                        model="RTX 6000D",
                        compute_utilization_pct=0.0,
                        vram_used_gb=0.2,
                        vram_total_gb=86.0,
                        power_watts=34.0,
                        power_limit_watts=600.0,
                    )
                    for idx in range(4)
                ],
            ),
        ]
    )


def _job(
    *,
    job_id: str,
    node_id: str,
    local_username: str,
    qos: str = "normal",
    raw_state: str = "PENDING",
    gpu_count: int = 1,
    nice: int = 0,
    priority: int = 1000,
    reservation_name: Optional[str] = None,
    submitted_at: datetime = INITIAL_NOW - timedelta(minutes=10),
    started_at: Optional[datetime] = None,
    allocated_gpu_indices: Optional[List[int]] = None,
    voluntary_yield_active: bool = False,
    swap_consent_tag: Optional[str] = None,
) -> RawSlurmJob:
    return RawSlurmJob(
        job_id=job_id,
        node_id=node_id,
        local_username=local_username,
        qos=qos,  # type: ignore[arg-type]
        raw_state=raw_state,
        raw_reason="None" if raw_state == "RUNNING" else "Priority",
        gpu_count=gpu_count,
        allocated_gpu_indices=(
            allocated_gpu_indices
            if allocated_gpu_indices is not None
            else (list(range(gpu_count)) if raw_state == "RUNNING" else [])
        ),
        cpus=8,
        mem_gb=32.0,
        walltime_limit_minutes=120 if qos == "dev" else 720,
        elapsed_minutes=5 if raw_state == "RUNNING" else 0,
        submitted_at=submitted_at,
        started_at=started_at if started_at is not None else (submitted_at if raw_state == "RUNNING" else None),
        nice=nice,
        priority=priority,
        reservation_name=reservation_name,
        voluntary_yield_active=voluntary_yield_active,
        swap_consent_tag=swap_consent_tag,
    )


def _build_fairshare_harness(
    tmp_path: Optional[Path] = None,
    *,
    jobs: Optional[List[RawSlurmJob]] = None,
    reservations: Optional[List[RawSlurmReservation]] = None,
    weights: Optional[Dict[str, float]] = None,
    config_override: Optional[HelperConfig] = None,
):
    clock = MutableClock()
    config = config_override or load_config(EXAMPLE_CONFIG_PATH)
    if weights:
        for node_cfg in config.nodes:
            if node_cfg.node_id in weights:
                node_cfg.gpu_billing_weight = weights[node_cfg.node_id]

    slurm = SpySlurmAdapter(
        nodes=_make_baseline_nodes(),
        jobs=jobs or [],
        reservations=reservations or [],
        clock=clock,
    )
    telemetry = _make_baseline_telemetry(clock.current)
    notifier = InMemoryPrivateNotifier()
    db_path = str(tmp_path / "fairshare.db") if tmp_path is not None else None
    store = OperationalStore(db_path, clock=clock)
    verifier = FakeIdentityVerifierAdapter(store=store, clock=clock)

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
    app.include_router(fairshare_router_mod.router, prefix="/api/v1")
    app.include_router(fairshare_router_mod.router, prefix="/api")

    fairshare_service = FairshareService(
        config=config,
        slurm=slurm,
        store=store,
        clock=clock,
    )
    app.state.fairshare_service = fairshare_service
    reconciler = NiceReconciler(
        config=config,
        slurm=slurm,
        store=store,
        fairshare_service=fairshare_service,
        clock=clock,
    )
    client = TestClient(app)
    return client, clock, store, slurm, config, fairshare_service, reconciler


def _mint_bearer_token(
    client: TestClient,
    clock: MutableClock,
    *,
    node_id: str,
    local_username: str,
    scope: str = "cli",
    nonce: str = "nonce-fs",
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


# ---------------------------------------------------------------------------
# 1. Cross-node alias merging & same-minute slice deduplication
# ---------------------------------------------------------------------------


def test_cross_node_alias_merging_and_same_minute_slice_deduplication(tmp_path):
    jobs = [
        _job(job_id="101", node_id="node-1", local_username="alice_w1", raw_state="RUNNING", gpu_count=1),
        _job(job_id="201", node_id="node-2", local_username="alicex", raw_state="RUNNING", gpu_count=2),
        _job(job_id="301", node_id="node-3", local_username="alice", raw_state="RUNNING", gpu_count=1),
    ]
    _, clock, store, _, _, fs, _ = _build_fairshare_harness(tmp_path, jobs=jobs)
    try:
        # All 3 nodes are uncontested (0.5x) with 1:1:1 weights:
        # node-1: 1 * 1.0 * 0.5 = 0.5
        # node-2: 2 * 1.0 * 0.5 = 1.0
        # node-3: 1 * 1.0 * 0.5 = 0.5
        # Total = 2.0 GPU-minutes merged into canonical user_id="alice".
        recorded_first = fs.record_slice()
        assert recorded_first == 3

        # Calling again within the same minute (+30s later) decays by 0.5m but must deduplicate (0 slices added).
        clock.advance(seconds=30)
        recorded_dup = fs.record_slice()
        assert recorded_dup == 0

        acc = store.get_fairshare_accumulator("alice")
        assert acc is not None
        expected_after_30s = 2.0 * (2.0 ** (-0.5 / (72.0 * 60.0)))
        assert acc.decayed_gpu_minutes == pytest.approx(expected_after_30s, rel=1e-6)
        assert store.get_fairshare_accumulator("alice_w1") is None
        assert store.get_fairshare_accumulator("alicex") is None

        # Advancing to the next minute records a fresh slice after decaying to 1.0m total.
        clock.advance(seconds=30)
        recorded_next_min = fs.record_slice()
        assert recorded_next_min == 3

        expected_after_1m = 2.0 * (2.0 ** (-1.0 / (72.0 * 60.0))) + 2.0
        summary = fs.get_user_summary("alice")
        assert summary.decayed_gpu_minutes == pytest.approx(expected_after_1m, rel=1e-6)
        assert summary.decayed_gpu_hours == pytest.approx(expected_after_1m / 60.0, rel=1e-6)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Configurable heterogeneous gpu_billing_weight
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("weights", "expected_minutes"),
    [
        (None, 0.5 + 0.5 + 0.5),  # Default 1:1:1
        ({"node-1": 1.0, "node-2": 1.5, "node-3": 2.5}, 0.5 + 0.75 + 1.25),
    ],
)
def test_heterogeneous_gpu_billing_weights(tmp_path, weights, expected_minutes):
    jobs = [
        _job(job_id="101", node_id="node-1", local_username="alice_w1", raw_state="RUNNING", gpu_count=1),
        _job(job_id="201", node_id="node-2", local_username="alicex", raw_state="RUNNING", gpu_count=1),
        _job(job_id="301", node_id="node-3", local_username="alice", raw_state="RUNNING", gpu_count=1),
    ]
    _, _, store, _, _, fs, _ = _build_fairshare_harness(
        tmp_path, jobs=jobs, weights=weights
    )
    try:
        recorded = fs.record_slice()
        assert recorded == 3
        summary = fs.get_user_summary("alice")
        assert summary.decayed_gpu_minutes == pytest.approx(expected_minutes, rel=1e-6)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Dynamic 0.5x uncontested vs 1.0x contested multiplier transition
# ---------------------------------------------------------------------------


def test_dynamic_uncontested_vs_contested_multiplier_transitions(tmp_path):
    jobs = [
        # Alice runs on node-1 and node-3, and also has her OWN pending job on node-1.
        _job(job_id="101", node_id="node-1", local_username="alice_w1", raw_state="RUNNING", gpu_count=2),
        _job(job_id="102", node_id="node-1", local_username="alice_w1", raw_state="PENDING", gpu_count=1),
        _job(job_id="301", node_id="node-3", local_username="alice", raw_state="RUNNING", gpu_count=1),
    ]
    _, clock, store, slurm, _, fs, _ = _build_fairshare_harness(tmp_path, jobs=jobs)
    try:
        # Minute 0: Only Alice is pending on node-1 -> still 0.5x uncontested on both nodes.
        # node-1: 2 * 0.5 = 1.0; node-3: 1 * 0.5 = 0.5 -> total 1.5 GPU-minutes.
        assert fs.record_slice() == 3 - 1  # 2 running jobs
        assert fs.get_user_summary("alice").decayed_gpu_minutes == pytest.approx(1.5, rel=1e-6)

        # Minute 1: Bob queues PENDING on node-1 only -> node-1 transitions to 1.0x, node-3 stays 0.5x!
        clock.advance(minutes=1)
        slurm.add_job(_job(job_id="103", node_id="node-1", local_username="bob", raw_state="PENDING", gpu_count=1))
        fs.record_slice()
        # Previous 1.5 decayed by 1m + node-1 (2 * 1.0 = 2.0) + node-3 (1 * 0.5 = 0.5)
        decay_1m = 2.0 ** (-1.0 / (72.0 * 60.0))
        expected_m1 = 1.5 * decay_1m + 2.5
        assert fs.get_user_summary("alice").decayed_gpu_minutes == pytest.approx(expected_m1, rel=1e-6)

        # Minute 2: Bob's pending job on node-1 is cancelled -> node-1 transitions back to 0.5x!
        clock.advance(minutes=1)
        slurm.cancel_job("node-1", "103")
        fs.record_slice()
        expected_m2 = expected_m1 * decay_1m + 1.5
        assert fs.get_user_summary("alice").decayed_gpu_minutes == pytest.approx(expected_m2, rel=1e-6)

        # Minute 3: Unmapped local user queues PENDING on node-3 -> counts as a different owner -> node-3 becomes 1.0x.
        clock.advance(minutes=1)
        slurm.add_job(
            _job(job_id="302", node_id="node-3", local_username="guest_unmapped", raw_state="PENDING", gpu_count=1)
        )
        fs.record_slice()
        expected_m3 = expected_m2 * decay_1m + (1.0 + 1.0)  # node-1: 2*0.5=1.0, node-3: 1*1.0=1.0
        assert fs.get_user_summary("alice").decayed_gpu_minutes == pytest.approx(expected_m3, rel=1e-6)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. 72-hour exponential half-life decay (including idle / pending-only users)
# ---------------------------------------------------------------------------


def test_exponential_72h_half_life_decay_and_idle_pending_user_decay(tmp_path):
    jobs = [
        _job(job_id="101", node_id="node-1", local_username="alice_w1", raw_state="RUNNING", gpu_count=1),
        _job(job_id="301", node_id="node-3", local_username="bob", raw_state="PENDING", gpu_count=1),
    ]
    _, clock, store, slurm, _, fs, reconciler = _build_fairshare_harness(tmp_path, jobs=jobs)
    try:
        # Seed Bob with 48.0 GPU-hours (2880 GPU-minutes) even though Bob currently has 0 RUNNING jobs (only PENDING).
        store.upsert_fairshare_accumulator(
            user_id="bob",
            decayed_gpu_minutes=48.0 * 60.0,
            last_updated_at=clock.current,
        )
        # Seed Carol with 24.0 GPU-hours (1440 GPU-minutes) and ZERO jobs anywhere (completely idle).
        store.upsert_fairshare_accumulator(
            user_id="carol",
            decayed_gpu_minutes=24.0 * 60.0,
            last_updated_at=clock.current,
        )

        assert fs.get_fairshare_nice("bob") == 2000
        assert fs.get_fairshare_nice("carol") == 1000

        # Advance 36 hours (half of 72h -> factor 2^(-0.5) = 1/sqrt(2)) and record slice (Alice runs, Bob/Carol do not).
        clock.advance(hours=36)
        fs.record_slice()
        factor_36h = 2.0 ** (-36.0 / 72.0)
        assert fs.get_user_summary("bob").decayed_gpu_hours == pytest.approx(48.0 * factor_36h, rel=1e-6)
        assert fs.get_user_summary("carol").decayed_gpu_hours == pytest.approx(24.0 * factor_36h, rel=1e-6)

        # Advance another 36 hours (72 hours total -> exact 0.5x half-life), without calling record_slice yet (read-decay check).
        clock.advance(hours=36)
        assert fs.get_user_summary("bob").decayed_gpu_hours == pytest.approx(24.0, rel=1e-6)
        assert fs.get_fairshare_nice("bob") == 1000
        assert fs.get_user_summary("carol").decayed_gpu_hours == pytest.approx(12.0, rel=1e-6)
        assert fs.get_fairshare_nice("carol") == 500

        # Reconciler updates Bob's pending job Nice using the decayed value even with zero running jobs.
        updated = reconciler.reconcile_node("node-3")
        assert updated == 1
        bob_job = slurm.get_job("node-3", "301")
        assert bob_job is not None
        assert bob_job.nice == 1000

        # Advance another 72 hours (144 hours total -> 0.25x).
        clock.advance(hours=72)
        fs.record_slice()
        assert store.get_fairshare_accumulator("bob").decayed_gpu_minutes == pytest.approx(12.0 * 60.0, rel=1e-6)
        assert store.get_fairshare_accumulator("carol").decayed_gpu_minutes == pytest.approx(6.0 * 60.0, rel=1e-6)
        assert fs.get_fairshare_nice("bob") == 500
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 5. Usage recorded for ALL running jobs, Nice applied ONLY to pending normal/long non-res
# ---------------------------------------------------------------------------


def test_records_all_qos_and_res_usage_but_reconciles_only_pending_normal_and_long(tmp_path):
    reservations = [
        RawSlurmReservation(
            reservation_name="sprint-res",
            node_id="node-3",
            local_usernames=["alice"],
            gpu_count=1,
            gpu_indices=[3],
            whole_node=False,
            start_time=INITIAL_NOW - timedelta(hours=1),
            end_time=INITIAL_NOW + timedelta(hours=12),
        )
    ]
    jobs = [
        # Alice running dev, priority, and reservation jobs -> ALL must count toward Fairshare usage!
        _job(job_id="101", node_id="node-1", local_username="alice_w1", qos="dev", raw_state="RUNNING", gpu_count=1),
        _job(job_id="201", node_id="node-2", local_username="alicex", qos="priority", raw_state="RUNNING", gpu_count=1),
        _job(
            job_id="301",
            node_id="node-3",
            local_username="alice",
            qos="normal",
            raw_state="RUNNING",
            gpu_count=1,
            allocated_gpu_indices=[3],
            reservation_name="sprint-res",
        ),
        # Pending jobs on node-3 belonging to Alice (normal, long, dev, priority, reservation) + running normal job:
        _job(job_id="302", node_id="node-3", local_username="alice", qos="normal", raw_state="PENDING", nice=0, priority=1000),
        _job(job_id="303", node_id="node-3", local_username="alice", qos="long", raw_state="PENDING", nice=0, priority=1000),
        _job(job_id="304", node_id="node-3", local_username="alice", qos="dev", raw_state="PENDING", nice=0, priority=2000),
        _job(job_id="305", node_id="node-3", local_username="alice", qos="priority", raw_state="PENDING", nice=0, priority=5000),
        _job(
            job_id="306",
            node_id="node-3",
            local_username="alice",
            qos="normal",
            raw_state="PENDING",
            nice=0,
            priority=1000,
            reservation_name="sprint-res",
        ),
        _job(job_id="307", node_id="node-3", local_username="alice", qos="normal", raw_state="RUNNING", nice=0, priority=1000),
    ]
    _, clock, store, slurm, _, fs, reconciler = _build_fairshare_harness(
        tmp_path, jobs=jobs, reservations=reservations
    )
    try:
        # Record slice: 4 running jobs across nodes (only Alice owns jobs -> 0.5x on all nodes -> 2.0 GPU-minutes).
        assert fs.record_slice() == 4
        assert fs.get_user_summary("alice").decayed_gpu_minutes == pytest.approx(2.0, rel=1e-6)

        # Give Alice 24.0 GPU-hours (1440 GPU-minutes) so target Fairshare Nice == +1000.
        store.upsert_fairshare_accumulator(
            user_id="alice",
            decayed_gpu_minutes=24.0 * 60.0,
            last_updated_at=clock.current,
        )

        # Also add Bob (0 GPU-hours -> Nice +0) with pending normal job at base priority 1000.
        slurm.add_job(
            _job(job_id="308", node_id="node-3", local_username="bob", qos="normal", raw_state="PENDING", nice=0, priority=1000)
        )

        results = reconciler.reconcile_all()
        assert results == {"node-1": 0, "node-2": 0, "node-3": 2}

        # Pending normal and long non-reservation jobs get Nice +1000 (and priority drops to 1).
        j302 = slurm.get_job("node-3", "302")
        j303 = slurm.get_job("node-3", "303")
        assert j302 is not None and j302.nice == 1000 and j302.priority == 1
        assert j303 is not None and j303.nice == 1000 and j303.priority == 1

        # Bob's pending normal job stays at Nice 0, priority 1000 -> ahead of Alice's normal AND long jobs.
        j308 = slurm.get_job("node-3", "308")
        assert j308 is not None and j308.nice == 0 and j308.priority == 1000

        # dev, priority, reservation, and RUNNING jobs remain completely untouched!
        for jid, expected_prio in [("304", 2000), ("305", 5000), ("306", 1000), ("307", 1000), ("101", 1000), ("201", 1000), ("301", 1000)]:
            untouched = slurm.get_job("node-3" if jid.startswith("3") else ("node-1" if jid.startswith("1") else "node-2"), jid)
            assert untouched is not None
            assert untouched.nice == 0
            assert untouched.priority == expected_prio

        # Confirm zero update_job_nice calls were made for untouched jobs.
        touched_ids = {jid for _, jid, _ in slurm.update_nice_calls}
        assert touched_ids == {"302", "303"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 6. Nice capping, wait-age anti-starvation, & idempotency
# ---------------------------------------------------------------------------


def test_nice_capping_wait_age_anti_starvation_and_idempotency(tmp_path):
    jobs = [
        _job(
            job_id="301",
            node_id="node-3",
            local_username="alice",
            qos="normal",
            raw_state="PENDING",
            priority=1000,
            submitted_at=INITIAL_NOW - timedelta(hours=1),
        ),
        _job(
            job_id="302",
            node_id="node-3",
            local_username="bob",
            qos="normal",
            raw_state="PENDING",
            priority=1000,
            submitted_at=INITIAL_NOW - timedelta(minutes=5),
        ),
    ]
    _, clock, store, slurm, config, fs, reconciler = _build_fairshare_harness(
        tmp_path, jobs=jobs
    )
    try:
        # Alice has massive usage (500 GPU-hours >> 48h reference) -> must cap strictly at 2000.
        store.upsert_fairshare_accumulator(
            user_id="alice",
            decayed_gpu_minutes=500.0 * 60.0,
            last_updated_at=clock.current,
        )
        assert fs.get_fairshare_nice("alice") == config.policy.fairshare_max_nice_offset == 2000

        # Reconcile first time -> updates Alice's job to Nice=2000, leaves Bob at Nice=0.
        assert reconciler.reconcile_node("node-3") == 1
        assert len(slurm.update_nice_calls) == 1
        assert slurm.update_nice_calls[0] == ("node-3", "301", 2000)

        # Idempotency: reconciling again with unchanged state performs ZERO update_job_nice calls.
        slurm.update_nice_calls.clear()
        assert reconciler.reconcile_all() == {"node-1": 0, "node-2": 0, "node-3": 0}
        assert slurm.update_nice_calls == []

        # Anti-starvation: as Slurm's Wait-Age boost raises Alice's base priority above 2000 + Bob's priority
        # (e.g. wait-age adds +2500 so base=3500, effective=3500 - 2000 = 1500 > Bob's 1000),
        # reconciler keeps Alice's Nice capped at 2000 so she eventually overtakes newer arrivals!
        alice_job = slurm._jobs["node-3"][0]
        slurm._base_priorities[("node-3", "301")] = 3500
        alice_job.priority = 3500 - alice_job.nice  # 1500 > 1000
        assert reconciler.reconcile_node("node-3") == 0
        assert slurm.get_job("node-3", "301").priority == 1500
        assert slurm.get_job("node-3", "301").priority > slurm.get_job("node-3", "302").priority
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 7. Composition with yield_overrides & swap_applied_offsets (+ clamping)
# ---------------------------------------------------------------------------


def test_nice_composition_with_yield_and_swap_offsets_and_clamping(tmp_path):
    jobs = [
        _job(job_id="301", node_id="node-3", local_username="alice", qos="normal", raw_state="PENDING", priority=1000),
        _job(job_id="302", node_id="node-3", local_username="bob", qos="normal", raw_state="PENDING", priority=1000),
        _job(job_id="303", node_id="node-3", local_username="carol_c", qos="normal", raw_state="PENDING", priority=1000),
    ]
    _, clock, store, slurm, _, fs, reconciler = _build_fairshare_harness(
        tmp_path, jobs=jobs
    )
    try:
        # Alice: Fairshare Nice = +1000 (24h).
        store.upsert_fairshare_accumulator(
            user_id="alice",
            decayed_gpu_minutes=24.0 * 60.0,
            last_updated_at=clock.current,
        )
        # Bob: Fairshare Nice = +500 (12h).
        store.upsert_fairshare_accumulator(
            user_id="bob",
            decayed_gpu_minutes=12.0 * 60.0,
            last_updated_at=clock.current,
        )
        # Carol: Fairshare Nice = +2000 (100h).
        store.upsert_fairshare_accumulator(
            user_id="carol",
            decayed_gpu_minutes=100.0 * 60.0,
            last_updated_at=clock.current,
        )

        # Alice has active Voluntary Yield (+300) AND consented swap offset (-1500):
        # target_nice = 1000 + 300 - 1500 = -200.
        store.set_yield_override(
            node_id="node-3",
            job_id="301",
            owner_user_id="alice",
            yield_offset=300,
            active=True,
        )
        store.set_swap_applied_offset(
            node_id="node-3",
            job_id="301",
            swap_offset=-1500,
            consent_tag="Swapped with Bob's consent",
        )

        # Bob has an INACTIVE yield override (+500) -> must be ignored! target_nice = 500.
        store.set_yield_override(
            node_id="node-3",
            job_id="302",
            owner_user_id="bob",
            yield_offset=500,
            active=False,
        )

        # Carol has an extreme positive yield (+9500) -> 2000 + 9500 = 11500 -> clamped to +10000.
        store.set_yield_override(
            node_id="node-3",
            job_id="303",
            owner_user_id="carol",
            yield_offset=9500,
            active=True,
        )

        assert reconciler.reconcile_node("node-3") == 3
        assert slurm.get_job("node-3", "301").nice == -200
        assert slurm.get_job("node-3", "302").nice == 500
        assert slurm.get_job("node-3", "303").nice == 10000

        # Extreme negative swap offset (-12000) clamps cleanly at -10000.
        store.set_yield_override(
            node_id="node-3",
            job_id="301",
            owner_user_id="alice",
            yield_offset=0,
            active=False,
        )
        store.set_swap_applied_offset(
            node_id="node-3",
            job_id="301",
            swap_offset=-12000,
            consent_tag="Extreme boost",
        )
        assert reconciler.reconcile_node("node-3") == 1
        assert slurm.get_job("node-3", "301").nice == -10000

        # Simulate a Fairshare tick (time passes, record_slice decays Alice's usage slightly):
        # Swap offset MUST remain preserved rather than overwritten.
        clock.advance(hours=12)
        fs.record_slice()
        store.set_swap_applied_offset(
            node_id="node-3",
            job_id="301",
            swap_offset=-1500,
            consent_tag="Swapped with Bob's consent",
        )
        reconciler.reconcile_node("node-3")
        expected_alice_fs = fs.get_fairshare_nice("alice")
        assert slurm.get_job("node-3", "301").nice == expected_alice_fs - 1500
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 8. Node outage isolation & helper-stopped graceful fallback
# ---------------------------------------------------------------------------


def test_node_outage_isolation_and_helper_stopped_fallback(tmp_path):
    jobs = [
        _job(job_id="101", node_id="node-1", local_username="alice_w1", raw_state="RUNNING", gpu_count=1),
        _job(job_id="201", node_id="node-2", local_username="alicex", raw_state="RUNNING", gpu_count=1),
        _job(job_id="202", node_id="node-2", local_username="bob_lab", raw_state="PENDING", gpu_count=1),
        _job(job_id="301", node_id="node-3", local_username="alice", raw_state="PENDING", gpu_count=1),
    ]
    _, clock, store, slurm, _, fs, reconciler = _build_fairshare_harness(
        tmp_path, jobs=jobs
    )
    try:
        store.upsert_fairshare_accumulator(
            user_id="alice",
            decayed_gpu_minutes=24.0 * 60.0,
            last_updated_at=clock.current,
        )

        # Take node-2 offline (Slurm unreachable).
        slurm.set_node_unreachable("node-2", True)

        # record_slice skips node-2 without raising and still records node-1!
        recorded = fs.record_slice()
        assert recorded == 1

        # reconcile_all skips node-2 cleanly (returns 0 for node-2) and reconciles node-3.
        reconcile_counts = reconciler.reconcile_all()
        assert reconcile_counts == {"node-1": 0, "node-2": 0, "node-3": 1}
        assert slurm.get_job("node-3", "301").nice == 1000

        # Even if update_job_nice raises AdapterError for a single job, sibling jobs still reconcile.
        slurm.add_job(_job(job_id="302", node_id="node-3", local_username="alice", raw_state="PENDING"))
        slurm.add_job(_job(job_id="303", node_id="node-3", local_username="alice", raw_state="PENDING"))
        slurm.fail_update_nice_for.add(("node-3", "302"))
        assert reconciler.reconcile_node("node-3") == 1
        assert slurm.get_job("node-3", "302").nice == 0
        assert slurm.get_job("node-3", "303").nice == 1000

        # Recover node-2 and verify Slurm jobs on node-2 remain intact & become reconcilable again.
        slurm.set_node_unreachable("node-2", False)
        assert slurm.get_job("node-2", "201").raw_state == "RUNNING"
        assert slurm.get_job("node-2", "202").raw_state == "PENDING"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 9. /api/v1/fairshare/me & /api/fairshare/me parity, auth, & zero peer leakage
# ---------------------------------------------------------------------------


def test_fairshare_me_endpoints_auth_parity_and_no_public_leaderboard(tmp_path):
    jobs = [
        _job(job_id="101", node_id="node-1", local_username="alice_w1", raw_state="RUNNING", gpu_count=1),
        _job(job_id="301", node_id="node-3", local_username="bob", raw_state="RUNNING", gpu_count=2),
    ]
    client, clock, store, _, _, fs, _ = _build_fairshare_harness(tmp_path, jobs=jobs)
    try:
        # 1. Unauthenticated requests rejected with 401 on both /api/v1 and /api.
        assert client.get("/api/v1/fairshare/me").status_code == 401
        assert client.get("/api/fairshare/me").status_code == 401

        # 2. Zero public consumer leaderboard endpoints exist.
        assert client.get("/api/v1/fairshare").status_code == 404
        assert client.get("/api/v1/fairshare/leaderboard").status_code == 404

        # Seed distinct usage for Alice (12h) and Bob (36h).
        store.upsert_fairshare_accumulator(
            user_id="alice",
            decayed_gpu_minutes=12.0 * 60.0,
            last_updated_at=clock.current,
        )
        store.upsert_fairshare_accumulator(
            user_id="bob",
            decayed_gpu_minutes=36.0 * 60.0,
            last_updated_at=clock.current,
        )

        # Mint web session for Alice (via pairing) and CLI + Agent tokens for Bob.
        alice_proof = FakeIdentityVerifierAdapter.make_proof(
            node_id="node-1",
            local_username="alice_w1",
            nonce="nonce-alice-pair",
            issued_at=clock.current,
            uid=1001,
        )
        mint = client.post(
            "/api/v1/auth/pair/mint",
            json={
                "node_id": "node-1",
                "local_username": "alice_w1",
                "uid": 1001,
                "issued_at": clock.current.isoformat(),
                "nonce": "nonce-alice-pair",
                "proof": alice_proof,
                "mechanism": "so_peercred",
            },
        )
        assert mint.status_code == 200
        ex = client.post(
            "/api/v1/auth/pair/exchange",
            json={"code": mint.json()["pairing_code"], "label": "Alice Web"},
        )
        assert ex.status_code == 200
        assert client.cookies.get(SESSION_COOKIE_NAME)

        # Alice checks /api/v1/fairshare/me and /api/fairshare/me -> identical payloads, zero Bob leakage.
        r_v1 = client.get("/api/v1/fairshare/me")
        r_alias = client.get("/api/fairshare/me")
        assert r_v1.status_code == 200
        assert r_alias.status_code == 200
        body_v1 = r_v1.json()
        assert body_v1 == r_alias.json()
        assert body_v1["user_id"] == "alice"
        assert body_v1["display_name"] == "Alice"
        assert body_v1["user"] == {"user_id": "alice", "display_name": "Alice", "is_mapped": True}
        assert body_v1["decayed_gpu_hours"] == pytest.approx(12.0, rel=1e-6)
        assert body_v1["decayed_gpu_minutes"] == pytest.approx(720.0, rel=1e-6)
        assert body_v1["fairshare_nice"] == 500
        assert body_v1["half_life_hours"] == 72
        assert body_v1["max_nice_offset"] == 2000
        assert body_v1["reference_gpu_hours"] == pytest.approx(48.0, rel=1e-6)
        assert "12.0 GPU-hours" in body_v1["plain_language_summary"]
        assert "bob" not in r_v1.text.lower()
        assert "36.0" not in r_v1.text

        # Bob authenticates via CLI bearer token and Agent bearer token (clear Alice's cookie first).
        client.cookies.clear()
        bob_cli = _mint_bearer_token(client, clock, node_id="node-3", local_username="bob", scope="cli", nonce="bob-cli-1")
        bob_agent = _mint_bearer_token(client, clock, node_id="node-3", local_username="bob", scope="agent", nonce="bob-agt-1")

        # Advance 72h and confirm /fairshare/me applies live exponential decay on read.
        clock.advance(hours=72)
        bob_v1 = client.get("/api/v1/fairshare/me", headers={"Authorization": f"Bearer {bob_cli}"})
        bob_alias = client.get("/api/fairshare/me", headers={"Authorization": f"Bearer {bob_agent}"})
        assert bob_v1.status_code == 200
        assert bob_alias.status_code == 200
        bob_body = bob_v1.json()
        assert bob_body == bob_alias.json()
        assert bob_body["user_id"] == "bob"
        assert bob_body["decayed_gpu_hours"] == pytest.approx(18.0, rel=1e-6)
        assert bob_body["fairshare_nice"] == 750
        assert "alice" not in bob_v1.text.lower()

        # Carol has zero recorded usage -> clean 0.0 GPU-hours baseline summary.
        carol_cli = _mint_bearer_token(client, clock, node_id="node-3", local_username="carol_c", scope="cli", nonce="carol-cli-1")
        carol_resp = client.get("/api/v1/fairshare/me", headers={"Authorization": f"Bearer {carol_cli}"})
        assert carol_resp.status_code == 200
        carol_body = carol_resp.json()
        assert carol_body["decayed_gpu_hours"] == 0.0
        assert carol_body["fairshare_nice"] == 0
        assert "0.0 decayed GPU-hours" in carol_body["plain_language_summary"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 10. Plain-language explain_job_priority across QOS, states, yield & swap
# ---------------------------------------------------------------------------


def test_explain_job_priority_plain_language_and_zero_peer_leakage(tmp_path):
    _, clock, store, _, _, fs, _ = _build_fairshare_harness(tmp_path)
    try:
        store.upsert_fairshare_accumulator(
            user_id="alice",
            decayed_gpu_minutes=24.0 * 60.0,
            last_updated_at=clock.current,
        )
        store.upsert_fairshare_accumulator(
            user_id="bob",
            decayed_gpu_minutes=40.0 * 60.0,
            last_updated_at=clock.current,
        )

        pending_normal = _job(
            job_id="301",
            node_id="node-3",
            local_username="alice",
            qos="normal",
            raw_state="PENDING",
            submitted_at=clock.current - timedelta(minutes=95),
        )
        store.set_yield_override(
            node_id="node-3",
            job_id="301",
            owner_user_id="alice",
            yield_offset=200,
            active=True,
        )
        store.set_swap_applied_offset(
            node_id="node-3",
            job_id="301",
            swap_offset=-500,
            consent_tag="Swapped with Carol's consent",
        )
        exp_normal = fs.explain_job_priority(pending_normal)
        assert "24.0 GPU-hours" in exp_normal
        assert "Fairshare Nice +1000" in exp_normal
        assert "1h 35m" in exp_normal
        assert "wait-age" in exp_normal.lower()
        assert "voluntary step-back is active" in exp_normal
        assert "Swapped with Carol's consent" in exp_normal
        assert "40.0" not in exp_normal
        assert "bob" not in exp_normal.lower()

        pending_long = _job(
            job_id="302",
            node_id="node-3",
            local_username="alice",
            qos="long",
            raw_state="PENDING",
            submitted_at=clock.current - timedelta(minutes=12),
        )
        exp_long = fs.explain_job_priority(pending_long)
        assert "24.0 GPU-hours" in exp_long
        assert "12m" in exp_long
        assert "starve" in exp_long.lower()

        dev_job = _job(job_id="303", node_id="node-3", local_username="alice", qos="dev", raw_state="PENDING")
        assert "without Fairshare Nice" in fs.explain_job_priority(dev_job)

        prio_job = _job(job_id="304", node_id="node-3", local_username="alice", qos="priority", raw_state="PENDING")
        assert "without Fairshare Nice" in fs.explain_job_priority(prio_job)

        res_job = _job(
            job_id="305",
            node_id="node-3",
            local_username="alice",
            qos="normal",
            raw_state="PENDING",
            reservation_name="sprint-res",
        )
        exp_res = fs.explain_job_priority(res_job)
        assert "Exclusive Reservation 'sprint-res'" in exp_res
        assert "24.0 GPU-hours" in exp_res

        running_job = _job(job_id="306", node_id="node-3", local_username="alice", qos="normal", raw_state="RUNNING")
        exp_run = fs.explain_job_priority(running_job)
        assert "running" in exp_run.lower()
        assert "24.0 GPU-hours" in exp_run
    finally:
        store.close()
