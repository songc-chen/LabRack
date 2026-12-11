"""Gate 2 Challenger Shard 1: Auth, Privacy, Fairshare/Swap Races & Agent Isolation."""

from __future__ import annotations

import concurrent.futures
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest
from fastapi.testclient import TestClient

from lab_helper.adapters import (
    FakeIdentityVerifierAdapter,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
    Route2IdentityVerifier,
)
from lab_helper.adapters.auth_peercred import compute_peercred_hmac
from lab_helper.api import create_app
from lab_helper.config import HelperConfig, UserIdentityConfig, load_config
from lab_helper.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
)
from lab_helper.schemas.swaps import SwapCreateRequest
from lab_helper.services.auth import SESSION_COOKIE_NAME
from lab_helper.services.fairshare import FairshareService
from lab_helper.services.nice_reconciler import NiceReconciler
from lab_helper.store import OperationalStore

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
INITIAL_NOW = datetime(2026, 12, 10, 4, 0, 0, tzinfo=timezone.utc)

PRIVATE_SECRETS = (
    "TOP_SECRET_CMD_FLAG_9999",
    "/home/alice/private_dir/train.sh",
    "/home/alice/private_dir",
    "/home/alice/logs/job.out",
    "/home/alice/logs/job.err",
    "/home/bob/secret_work/run.py",
)


class MutableClock:
    def __init__(self, current: datetime = INITIAL_NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _baseline_nodes() -> List[RawSlurmNode]:
    return [
        RawSlurmNode(
            node_id="node-1",
            slurm_state="mixed",
            cpus_total=48,
            cpus_allocated=0,
            mem_total_gb=451,
            mem_allocated_gb=0,
            gpus_total=2,
            gpus_allocated=0,
        ),
        RawSlurmNode(
            node_id="node-2",
            slurm_state="idle",
            cpus_total=32,
            cpus_allocated=0,
            mem_total_gb=515,
            mem_allocated_gb=0,
            gpus_total=3,
            gpus_allocated=0,
        ),
        RawSlurmNode(
            node_id="node-3",
            slurm_state="mixed",
            cpus_total=128,
            cpus_allocated=0,
            mem_total_gb=257,
            mem_allocated_gb=0,
            gpus_total=4,
            gpus_allocated=0,
        ),
    ]


def _baseline_telemetry(now: datetime) -> FakeTelemetryAdapter:
    return FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-1",
                sampled_at=now - timedelta(seconds=5),
                mem_total_gb=451.0,
                gpus=[
                    RawGpuTelemetry(
                        index=i,
                        model="RTX 4090",
                        compute_utilization_pct=0.0,
                        vram_used_gb=0.1,
                        vram_total_gb=24.0,
                        power_watts=20.0,
                        power_limit_watts=450.0,
                    )
                    for i in range(2)
                ],
            ),
            RawNodeTelemetry(
                node_id="node-2",
                sampled_at=now - timedelta(seconds=5),
                mem_total_gb=515.0,
                gpus=[
                    RawGpuTelemetry(
                        index=i,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=0.0,
                        vram_used_gb=0.1,
                        vram_total_gb=48.0,
                        power_watts=22.0,
                        power_limit_watts=300.0,
                    )
                    for i in range(3)
                ],
            ),
            RawNodeTelemetry(
                node_id="node-3",
                sampled_at=now - timedelta(seconds=5),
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


def _build_harness(
    tmp_path: Path,
    *,
    jobs: Sequence[RawSlurmJob] = (),
    reservations: Sequence[RawSlurmReservation] = (),
    extra_users: Sequence[UserIdentityConfig] = (),
    use_route2_verifier: bool = False,
    allow_web_submit: bool = True,
):
    clock = MutableClock()
    config: HelperConfig = load_config(EXAMPLE_CONFIG_PATH)
    config.policy.allow_web_submit = allow_web_submit
    config.helper_hmac_secret_env = "CHALLENGER_HMAC_SECRET"
    if extra_users:
        config.users = list(config.users) + list(extra_users)

    slurm = FakeSlurmAdapter(
        nodes=_baseline_nodes(),
        jobs=list(jobs),
        reservations=list(reservations),
        allow_all_paths=True,
        max_submit_jobs_per_user=10,
        clock=clock,
    )
    telemetry = _baseline_telemetry(clock.current)
    notifier = InMemoryPrivateNotifier()
    store = OperationalStore(str(tmp_path / "challenger.db"), clock=clock)
    verifier = (
        Route2IdentityVerifier(
            config, store=store, hmac_secret="challenger-hmac-secret", clock=clock
        )
        if use_route2_verifier
        else FakeIdentityVerifierAdapter(store=store, clock=clock)
    )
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
    return app, clock, store, slurm, telemetry, notifier, config


def _assertion_payload(
    *,
    node_id: str,
    local_username: str,
    issued_at: datetime,
    nonce: str,
    uid: int = 1001,
    hmac_secret: Optional[str] = None,
) -> Dict[str, Any]:
    if hmac_secret is not None:
        proof = compute_peercred_hmac(
            hmac_secret,
            node_id=node_id,
            local_username=local_username,
            uid=uid,
            issued_at_iso=issued_at.isoformat(),
            nonce=nonce,
        )
    else:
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
        "mechanism": "so_peercred",
    }


def _mint_token(
    app,
    clock: MutableClock,
    *,
    node_id: str,
    local_username: str,
    scope: str,
    nonce: str,
    uid: int = 1001,
) -> Dict[str, Any]:
    client = TestClient(app)
    resp = client.post(
        "/api/v1/auth/tokens",
        json={
            "scope": scope,
            "label": f"{local_username}-{scope}",
            "assertion": _assertion_payload(
                node_id=node_id,
                local_username=local_username,
                issued_at=clock.current,
                nonce=nonce,
                uid=uid,
            ),
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# 1. Auth & Allowlist Bypass Probes
# ---------------------------------------------------------------------------


def test_auth_allowlist_uid_bounds_ttl_revocation_and_concurrent_exchange(
    tmp_path: Path,
) -> None:
    app, clock, store, _, _, _, _ = _build_harness(tmp_path, use_route2_verifier=True)
    try:
        client = TestClient(app)

        # Unmapped local Linux user rejected with 403 on both pairing and token minting.
        unmapped = _assertion_payload(
            node_id="node-3",
            local_username="guest_unmapped",
            issued_at=clock.current,
            nonce="unmapped-1",
            uid=1050,
            hmac_secret="challenger-hmac-secret",
        )
        assert client.post("/api/v1/auth/pair/mint", json=unmapped).status_code == 403
        assert (
            client.post(
                "/api/v1/auth/tokens",
                json={
                    "scope": "cli",
                    "label": "unmapped",
                    "assertion": _assertion_payload(
                        node_id="node-3",
                        local_username="guest_unmapped",
                        issued_at=clock.current,
                        nonce="unmapped-2",
                        uid=1050,
                        hmac_secret="challenger-hmac-secret",
                    ),
                },
            ).status_code
            == 403
        )

        # uid == 0 and uid == 999 rejected with 401.
        for bad_uid in (0, 999):
            bad_assert = _assertion_payload(
                node_id="node-1",
                local_username="alice_w1",
                issued_at=clock.current,
                nonce=f"bad-uid-{bad_uid}",
                uid=bad_uid,
                hmac_secret="challenger-hmac-secret",
            )
            assert client.post("/api/v1/auth/pair/mint", json=bad_assert).status_code == 401

        # Expired (>60s past) and too-far-future (>60s ahead) issued_at rejected with 401.
        for delta in (-61, 61):
            skewed = _assertion_payload(
                node_id="node-1",
                local_username="alice_w1",
                issued_at=clock.current + timedelta(seconds=delta),
                nonce=f"skew-{delta}",
                uid=1001,
                hmac_secret="challenger-hmac-secret",
            )
            assert client.post("/api/v1/auth/pair/mint", json=skewed).status_code == 401

        # Concurrent nonce replay: exactly 1 succeeds, 3 fail with 401.
        concurrent_assert = _assertion_payload(
            node_id="node-1",
            local_username="alice_w1",
            issued_at=clock.current,
            nonce="conc-nonce-1",
            uid=1001,
            hmac_secret="challenger-hmac-secret",
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            mint_results = list(
                pool.map(
                    lambda _: TestClient(app).post(
                        "/api/v1/auth/pair/mint", json=concurrent_assert
                    ),
                    range(4),
                )
            )
        assert sorted(r.status_code for r in mint_results) == [200, 401, 401, 401]
        code = next(
            r.json()["pairing_code"] for r in mint_results if r.status_code == 200
        )

        # Concurrent pairing code exchange: single-use enforced atomically.
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            ex_results = list(
                pool.map(
                    lambda _: TestClient(app).post(
                        "/api/v1/auth/pair/exchange", json={"code": code}
                    ),
                    range(4),
                )
            )
        assert sorted(r.status_code for r in ex_results) == [200, 401, 401, 401]
        ok_ex = next(r for r in ex_results if r.status_code == 200)
        alice_cookie = ok_ex.cookies.get(SESSION_COOKIE_NAME)
        assert alice_cookie

        # Expired 5m pairing code rejected.
        mint_exp = client.post(
            "/api/v1/auth/pair/mint",
            json=_assertion_payload(
                node_id="node-1",
                local_username="alice_w1",
                issued_at=clock.current,
                nonce="exp-5m",
                uid=1001,
                hmac_secret="challenger-hmac-secret",
            ),
        )
        assert mint_exp.status_code == 200
        clock.advance(minutes=5)
        assert (
            client.post(
                "/api/v1/auth/pair/exchange",
                json={"code": mint_exp.json()["pairing_code"]},
            ).status_code
            == 401
        )

        # Cross-user token revocation rejected with 403; revoked session cookie returns 401.
        bob_cli = client.post(
            "/api/v1/auth/tokens",
            json={
                "scope": "cli",
                "label": "bob-cli",
                "assertion": _assertion_payload(
                    node_id="node-3",
                    local_username="bob",
                    issued_at=clock.current,
                    nonce="bob-cli-rev",
                    uid=1002,
                    hmac_secret="challenger-hmac-secret",
                ),
            },
        )
        assert bob_cli.status_code == 200
        bob_token = bob_cli.json()["token"]
        alice_sess_id = ok_ex.json()["token_id"]
        assert (
            client.delete(
                f"/api/v1/auth/sessions/{alice_sess_id}",
                headers={"Authorization": f"Bearer {bob_token}"},
            ).status_code
            == 403
        )
        assert (
            client.delete(
                f"/api/v1/auth/sessions/{alice_sess_id}",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={alice_cookie}"},
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/v1/my/jobs",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={alice_cookie}"},
            ).status_code
            == 401
        )
    finally:
        store.close()


def test_future_skew_assertion_nonce_cannot_be_replayed_within_skew_window(
    tmp_path: Path,
) -> None:
    """BUG-1 Regression: A valid future-skewed assertion (+55s) must keep its nonce
    blocked for the full assertion validity window (issued_at + 60s), not now + 60s.
    """
    app, clock, store, _, _, _, _ = _build_harness(tmp_path, use_route2_verifier=True)
    try:
        client = TestClient(app)
        issued_at = clock.current + timedelta(seconds=55)
        assertion = _assertion_payload(
            node_id="node-1",
            local_username="alice_w1",
            issued_at=issued_at,
            nonce="future-skew-replay-1",
            uid=1001,
            hmac_secret="challenger-hmac-secret",
        )
        first = client.post("/api/v1/auth/pair/mint", json=assertion)
        assert first.status_code == 200

        # At t+61s, issued_at is only 6s in the past (still within 60s freshness window),
        # so the same nonce MUST still be rejected as a replay!
        clock.advance(seconds=61)
        replay = client.post("/api/v1/auth/pair/mint", json=assertion)
        assert replay.status_code == 401
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Agent Token Privilege Escalation Probes
# ---------------------------------------------------------------------------


def test_admin_agent_token_blocked_from_privileged_routes_cross_user_cancel_and_web_submit_off(
    tmp_path: Path,
) -> None:
    jobs = [
        RawSlurmJob(
            job_id="301",
            node_id="node-3",
            local_username="bob",
            qos="normal",
            raw_state="PENDING",
            gpu_count=1,
            cpus=30,
            mem_gb=58.0,
            walltime_limit_minutes=360,
            submitted_at=INITIAL_NOW - timedelta(minutes=20),
        ),
        RawSlurmJob(
            job_id="302",
            node_id="node-3",
            local_username="alice",
            qos="normal",
            raw_state="PENDING",
            gpu_count=1,
            cpus=30,
            mem_gb=58.0,
            walltime_limit_minutes=360,
            submitted_at=INITIAL_NOW - timedelta(minutes=10),
        ),
    ]
    app, clock, store, _, _, _, config = _build_harness(tmp_path, jobs=jobs)
    try:
        client = TestClient(app)
        alice_agt = _mint_token(
            app, clock, node_id="node-3", local_username="alice", scope="agent", nonce="agt-adm"
        )
        headers = {"Authorization": f"Bearer {alice_agt['token']}"}

        forbidden_calls = [
            ("GET", "/api/v1/admin/inbox", None),
            ("GET", "/api/v1/admin/audit", None),
            ("POST", "/api/v1/admin/nodes/node-1/drain", {"reason": "test"}),
            ("POST", "/api/v1/admin/nodes/node-1/resume", None),
            ("POST", "/api/v1/admin/jobs/node-3/301/terminate", {"confirm": True, "reason": "x"}),
            ("POST", "/api/v1/admin/requests/req_missing/approve", {}),
            ("GET", "/api/v1/swaps", None),
            ("POST", "/api/v1/swaps/preview", {"node_id": "node-3", "requester_job_id": "302", "target_job_id": "301"}),
            ("POST", "/api/v1/swaps", {"node_id": "node-3", "requester_job_id": "302", "target_job_id": "301"}),
            ("POST", "/api/v1/requests/priority", {"node_id": "node-3", "job_id": "302", "requested_qos": "priority", "reason": "urgent"}),
            ("POST", "/api/v1/requests/reservations", {"node_id": "node-3", "gpu_count": 1, "duration_hours": 4, "reason": "sprint"}),
            ("POST", "/api/v1/jobs/node-3/302/yield", {"undo": False}),
            ("GET", "/api/v1/auth/tokens", None),
            ("GET", "/api/v1/auth/sessions", None),
            ("POST", "/api/v1/auth/tokens", {"scope": "cli", "label": "escalate"}),
            ("DELETE", f"/api/v1/auth/tokens/{alice_agt['token_id']}", None),
            ("DELETE", f"/api/v1/auth/sessions/{alice_agt['token_id']}", None),
            # Cross-user job cancellation even by admin's agent token:
            ("DELETE", "/api/v1/agent/jobs/node-3/301", None),
            ("DELETE", "/api/v1/jobs/node-3/301", None),
        ]
        for method, path, body in forbidden_calls:
            resp = client.request(method, path, headers=headers, json=body)
            assert resp.status_code == 403, f"{method} {path} returned {resp.status_code}: {resp.text}"

        # allow_web_submit=False blocks agent submission on both /agent/jobs and /jobs.
        config.policy.allow_web_submit = False
        sub_payload = {
            "node_id": "node-3",
            "gpu_count": 1,
            "qos": "normal",
            "work_dir": "/home/alice/proj",
            "command": "python train.py",
        }
        assert client.post("/api/v1/agent/jobs", headers=headers, json=sub_payload).status_code == 403
        assert client.post("/api/v1/jobs", headers=headers, json=sub_payload).status_code == 403
    finally:
        store.close()


@pytest.mark.parametrize("endpoint", ["/api/v1/agent/jobs", "/api/v1/jobs"])
@pytest.mark.parametrize("restricted_qos", ["priority", "long"])
def test_admin_agent_token_cannot_bypass_qos_approval_for_priority_or_long(
    tmp_path: Path, endpoint: str, restricted_qos: str
) -> None:
    """BUG-4 Regression: Even when an admin owns an `agent`-scoped Bearer token,
    the agent MUST NOT bypass admin approval to submit `priority` or `long` QOS jobs directly.
    """
    app, clock, store, _, _, _, _ = _build_harness(tmp_path)
    try:
        client = TestClient(app)
        alice_agt = _mint_token(
            app,
            clock,
            node_id="node-3",
            local_username="alice",
            scope="agent",
            nonce=f"agt-qos-{restricted_qos}",
        )
        resp = client.post(
            endpoint,
            headers={"Authorization": f"Bearer {alice_agt['token']}"},
            json={
                "node_id": "node-3",
                "qos": restricted_qos,
                "gpu_count": 1,
                "walltime_minutes": 10080,
                "work_dir": "/home/alice/proj",
                "command": "python train.py",
            },
        )
        assert resp.status_code == 403
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Privacy & Failure-Safety Probes
# ---------------------------------------------------------------------------


def test_public_endpoints_privacy_and_stale_future_dup_offline_isolation(
    tmp_path: Path,
) -> None:
    jobs = [
        RawSlurmJob(
            job_id="101",
            node_id="node-1",
            local_username="alice_w1",
            qos="normal",
            raw_state="RUNNING",
            gpu_count=1,
            allocated_gpu_indices=[0],
            cpus=24,
            mem_gb=200.0,
            walltime_limit_minutes=720,
            elapsed_minutes=30,
            submitted_at=INITIAL_NOW - timedelta(hours=1),
            started_at=INITIAL_NOW - timedelta(minutes=30),
            command="bash train.sh --secret TOP_SECRET_CMD_FLAG_9999",
            script_path="/home/alice/private_dir/train.sh",
            work_dir="/home/alice/private_dir",
            stdout_path="/home/alice/logs/job.out",
            stderr_path="/home/alice/logs/job.err",
        ),
        RawSlurmJob(
            job_id="301",
            node_id="node-3",
            local_username="bob",
            qos="normal",
            raw_state="PENDING",
            raw_reason="Resources",
            gpu_count=1,
            cpus=30,
            mem_gb=58.0,
            walltime_limit_minutes=360,
            submitted_at=INITIAL_NOW - timedelta(minutes=15),
            work_dir="/home/bob/secret_work",
            script_path="/home/bob/secret_work/run.py",
        ),
    ]
    app, clock, store, slurm, telemetry, _, _ = _build_harness(tmp_path, jobs=jobs)
    try:
        # Update node-1 allocated counts to match job 101 so node-1 is cleanly online.
        n1 = slurm.get_node("node-1")
        n1.gpus_allocated = 1
        n1.cpus_allocated = 24
        n1.mem_allocated_gb = 200.0
        slurm.upsert_node(n1)

        client = TestClient(app)
        for path in (
            "/api/v1/fleet",
            "/api/v1/nodes/node-1",
            "/api/v1/nodes/node-3",
            "/api/v1/queue",
            "/api/v1/jobs/node-1/101",
            "/api/v1/jobs/node-3/301",
        ):
            r = client.get(path)
            assert r.status_code == 200
            for marker in PRIVATE_SECRETS:
                assert marker not in r.text
            for key in ('"command"', '"script_path"', '"work_dir"', '"stdout_path"', '"stderr_path"'):
                assert key not in r.text

        # Stale (>90s) on node-1, future timestamp on node-2, duplicate GPU index on node-3.
        snap1 = telemetry.get_node_telemetry("node-1")
        snap1.sampled_at = clock.current - timedelta(seconds=91)
        telemetry.put_snapshot(snap1)

        snap2 = telemetry.get_node_telemetry("node-2")
        snap2.sampled_at = clock.current + timedelta(seconds=5)
        telemetry.put_snapshot(snap2)

        snap3 = telemetry.get_node_telemetry("node-3")
        snap3.gpus.append(snap3.gpus[0])  # duplicate index=0
        telemetry.put_snapshot(snap3)

        fleet = client.get("/api/v1/fleet").json()
        nodes = {n["node_id"]: n for n in fleet["nodes"]}
        assert nodes["node-1"]["health"] == "stale"
        assert nodes["node-1"]["free_gpu_count"] == 0
        assert nodes["node-2"]["health"] == "offline"
        assert nodes["node-2"]["free_gpu_count"] == 0
        # Duplicated GPU 0 on node-3 must be "unknown", never counted as free.
        assert nodes["node-3"]["gpus"][0]["state"] == "unknown"
        assert nodes["node-3"]["free_gpu_count"] == 3

        # Offline Slurm node never counts as free capacity.
        slurm.set_node_unreachable("node-3", True)
        node3_off = client.get("/api/v1/nodes/node-3").json()
        assert node3_off["health"] == "offline"
        assert node3_off["free_gpu_count"] == 0
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. Fairshare + Swap + Yield + Reservation Races & Composition
# ---------------------------------------------------------------------------


def test_fairshare_decay_nice_scope_and_swap_preservation(tmp_path: Path) -> None:
    res = RawSlurmReservation(
        reservation_name="sprint-1",
        node_id="node-3",
        local_usernames=["alice"],
        gpu_count=1,
        gpu_indices=[3],
        whole_node=False,
        start_time=INITIAL_NOW - timedelta(hours=1),
        end_time=INITIAL_NOW + timedelta(hours=12),
        flags=["IGNORE_JOBS"],
        reason="Sprint",
    )
    jobs = [
        RawSlurmJob(job_id="301", node_id="node-3", local_username="alice", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=60)),
        RawSlurmJob(job_id="302", node_id="node-3", local_username="bob", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=50)),
        RawSlurmJob(job_id="303", node_id="node-3", local_username="alice", qos="long", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=40)),
        RawSlurmJob(job_id="304", node_id="node-3", local_username="bob", qos="dev", raw_state="PENDING", priority=2000, submitted_at=INITIAL_NOW - timedelta(minutes=30)),
        RawSlurmJob(job_id="305", node_id="node-3", local_username="bob", qos="priority", raw_state="PENDING", priority=5000, submitted_at=INITIAL_NOW - timedelta(minutes=25)),
        RawSlurmJob(job_id="306", node_id="node-3", local_username="alice", qos="normal", raw_state="PENDING", priority=1000, reservation_name="sprint-1", submitted_at=INITIAL_NOW - timedelta(minutes=20)),
        RawSlurmJob(job_id="307", node_id="node-3", local_username="bob", qos="normal", raw_state="RUNNING", gpu_count=1, allocated_gpu_indices=[0], priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=70), started_at=INITIAL_NOW - timedelta(minutes=65)),
    ]
    app, clock, store, slurm, _, _, _ = _build_harness(
        tmp_path, jobs=jobs, reservations=[res]
    )
    try:
        fs: FairshareService = app.state.fairshare_service
        reconciler: NiceReconciler = app.state.nice_reconciler
        swap_svc = app.state.swap_service

        # Alice has 0 running jobs, Bob has 1 running job (#307). Seed Alice with 48h usage.
        store.upsert_fairshare_accumulator(
            user_id="alice",
            decayed_gpu_minutes=48.0 * 60.0,
            last_updated_at=clock.current,
        )
        clock.advance(hours=72)
        fs.record_slice(now=clock.current)
        # Alice's accumulator decayed by half (48h -> 24h) despite 0 running jobs!
        assert fs.get_user_summary("alice").decayed_gpu_hours == pytest.approx(24.0, rel=1e-4)

        reconciler.reconcile_all(now=clock.current)
        # NiceReconciler touched ONLY normal (#301, #302) and long (#303) PENDING non-res jobs.
        assert slurm.get_job("node-3", "301").nice == 1000  # Alice 24h -> +1000
        assert slurm.get_job("node-3", "302").nice > 0     # Bob ran 1 slice -> >0
        assert slurm.get_job("node-3", "303").nice == 1000  # Alice long -> +1000
        assert slurm.get_job("node-3", "304").nice == 0     # dev untouched
        assert slurm.get_job("node-3", "305").nice == 0     # priority untouched
        assert slurm.get_job("node-3", "306").nice == 0     # reservation untouched
        assert slurm.get_job("node-3", "307").nice == 0     # RUNNING untouched

        # Alice (#301, behind Bob #302) swaps ahead of Bob (#302) with Bob's consent.
        created = swap_svc.create_swap(
            "alice",
            SwapCreateRequest(
                node_id="node-3", requester_job_id="301", target_job_id="302"
            ),
        )
        applied = swap_svc.respond_to_swap("bob", created.swap_id, "agree")
        assert applied.status == "applied"

        # Cancel Bob's running job so Fairshare ticks only decay without changing relative usage.
        slurm.cancel_job("node-3", "307")
        for _ in range(3):
            clock.advance(minutes=1)
            fs.record_slice(now=clock.current)
            reconciler.reconcile_all(now=clock.current)

        pending_ids = [
            j["job_id"] for j in TestClient(app).get("/api/v1/nodes/node-3").json()["queue"]
        ]
        assert pending_ids.index("301") < pending_ids.index("302")
    finally:
        store.close()


def test_multihop_swap_decline_expiry_and_running_or_cancelled_race_abort(
    tmp_path: Path,
) -> None:
    jobs = [
        RawSlurmJob(job_id="1", node_id="node-3", local_username="alice", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=60)),
        RawSlurmJob(job_id="2", node_id="node-3", local_username="bob", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=50)),
        RawSlurmJob(job_id="3", node_id="node-3", local_username="carol_c", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=40)),
    ]
    app, clock, store, slurm, _, _, _ = _build_harness(tmp_path, jobs=jobs)
    try:
        swap_svc = app.state.swap_service

        # 1. Decline by one bypassed owner leaves queue unchanged.
        s1 = swap_svc.create_swap(
            "carol",
            SwapCreateRequest(node_id="node-3", requester_job_id="3", target_job_id="1"),
        )
        assert swap_svc.respond_to_swap("alice", s1.swap_id, "agree").status == "pending"
        declined = swap_svc.respond_to_swap("bob", s1.swap_id, "not_now")
        assert declined.status == "declined"

        # 2. Expiry after 30 minutes invalidates pending swap.
        s2 = swap_svc.create_swap(
            "carol",
            SwapCreateRequest(node_id="node-3", requester_job_id="3", target_job_id="1"),
        )
        clock.advance(minutes=31)
        assert swap_svc.expire_stale_swaps(now=clock.current) == 1
        assert store.get_swap_request(s2.swap_id).status == "expired"

        # 3. Job transitions to RUNNING / CANCELLED mid-consent -> aborts safely.
        s3 = swap_svc.create_swap(
            "carol",
            SwapCreateRequest(node_id="node-3", requester_job_id="3", target_job_id="1"),
        )
        assert swap_svc.respond_to_swap("alice", s3.swap_id, "agree").status == "pending"
        slurm.cancel_job("node-3", "2")
        aborted_cancel = swap_svc.respond_to_swap("bob", s3.swap_id, "agree")
        assert aborted_cancel.status == "aborted"

        jobs_running = [
            RawSlurmJob(job_id="11", node_id="node-2", local_username="alicex", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=60)),
            RawSlurmJob(job_id="12", node_id="node-2", local_username="bob_lab", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=50)),
            RawSlurmJob(job_id="13", node_id="node-2", local_username="carol", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=40)),
        ]
        for j in jobs_running:
            slurm.add_job(j)
        s4 = swap_svc.create_swap(
            "carol",
            SwapCreateRequest(node_id="node-2", requester_job_id="13", target_job_id="11"),
        )
        assert swap_svc.respond_to_swap("alice", s4.swap_id, "agree").status == "pending"
        for j in slurm._jobs["node-2"]:
            if j.job_id == "11":
                j.raw_state = "RUNNING"
        aborted_run = swap_svc.respond_to_swap("bob", s4.swap_id, "agree")
        assert aborted_run.status == "aborted"
    finally:
        store.close()


def test_multihop_swap_concurrent_consent_has_no_lost_update_or_decline_resurrection(
    tmp_path: Path,
) -> None:
    """BUG-2 Regression: Concurrent `respond_to_swap` calls by multiple bypassed owners in a
    multi-hop swap MUST serialize cleanly without losing consents or resurrecting declined swaps.
    """
    jobs = [
        RawSlurmJob(job_id="1", node_id="node-3", local_username="alice", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=60)),
        RawSlurmJob(job_id="2", node_id="node-3", local_username="bob", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=50)),
        RawSlurmJob(job_id="3", node_id="node-3", local_username="carol_c", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=40)),
    ]
    app, _, store, _, _, _, _ = _build_harness(tmp_path, jobs=jobs)
    try:
        swap_svc = app.state.swap_service
        created = swap_svc.create_swap(
            "carol",
            SwapCreateRequest(
                node_id="node-3", requester_job_id="3", target_job_id="1"
            ),
        )
        swap_id = created.swap_id

        orig_get = store.get_swap_request
        barrier = threading.Barrier(2, timeout=2.0)

        def synced_get(sid: str):
            res = orig_get(sid)
            if sid == swap_id:
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
            return res

        store.get_swap_request = synced_get  # type: ignore[method-assign]
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(swap_svc.respond_to_swap, "alice", swap_id, "agree")
                f2 = pool.submit(swap_svc.respond_to_swap, "bob", swap_id, "agree")
                f1.result()
                f2.result()
        finally:
            store.get_swap_request = orig_get  # type: ignore[method-assign]

        final_rec = store.get_swap_request(swap_id)
        assert final_rec is not None
        assert final_rec.consents == {"alice": "agree", "bob": "agree"}
        assert final_rec.status == "applied"
    finally:
        store.close()


def test_swap_preapply_revalidation_aborts_if_third_party_entered_between_target_and_requester(
    tmp_path: Path,
) -> None:
    """BUG-3 Regression: If another user's pending job moves into the interval between
    `target_job_id` and `requester_job_id` before final consent, pre-apply revalidation
    MUST abort safely rather than silently bypassing the uninvolved third party.
    """
    jobs = [
        RawSlurmJob(job_id="1", node_id="node-3", local_username="alice", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=60)),
        RawSlurmJob(job_id="2", node_id="node-3", local_username="bob", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=50)),
        RawSlurmJob(job_id="3", node_id="node-3", local_username="carol_c", qos="normal", raw_state="PENDING", priority=1000, submitted_at=INITIAL_NOW - timedelta(minutes=40)),
    ]
    app, _, store, _, _, _, _ = _build_harness(tmp_path, jobs=jobs)
    try:
        swap_svc = app.state.swap_service
        # Bob steps back, so queue is [1 (Alice), 3 (Carol), 2 (Bob)].
        swap_svc.voluntary_yield("bob", "node-3", "2", undo=False)

        # Carol requests adjacent swap with Alice (bypassed=[Alice] only).
        created = swap_svc.create_swap(
            "carol",
            SwapCreateRequest(
                node_id="node-3", requester_job_id="3", target_job_id="1"
            ),
        )
        assert created.consents == {"alice": "pending"}

        # Bob undoes yield before Alice responds -> queue is [1 (Alice), 2 (Bob), 3 (Carol)].
        swap_svc.voluntary_yield("bob", "node-3", "2", undo=True)

        # Alice consents -> must abort safely instead of silently jumping Carol past Bob!
        res = swap_svc.respond_to_swap("alice", created.swap_id, "agree")
        assert res.status == "aborted"
    finally:
        store.close()


def test_reservation_non_overlapping_gpu_indices_and_early_release_restoration(
    tmp_path: Path,
) -> None:
    app, clock, store, slurm, _, _, _ = _build_harness(tmp_path)
    try:
        alice_cli = _mint_token(
            app, clock, node_id="node-3", local_username="alice", scope="cli", nonce="res-a"
        )["token"]
        bob_cli = _mint_token(
            app, clock, node_id="node-3", local_username="bob", scope="cli", nonce="res-b"
        )["token"]
        carol_cli = _mint_token(
            app, clock, node_id="node-3", local_username="carol_c", scope="cli", nonce="res-c"
        )["token"]

        client = TestClient(app)

        # Request & approve two 2-GPU partial reservations on 4-GPU node-3 -> non-overlapping indices.
        r1 = client.post(
            "/api/v1/requests/reservations",
            headers={"Authorization": f"Bearer {bob_cli}"},
            json={"node_id": "node-3", "gpu_count": 2, "duration_hours": 12, "reason": "Part 1"},
        )
        assert r1.status_code == 200
        a1 = client.post(
            f"/api/v1/admin/requests/{r1.json()['request_id']}/approve",
            headers={"Authorization": f"Bearer {alice_cli}"},
            json={},
        )
        assert a1.status_code == 200
        res1_name = a1.json()["created_reservation_name"]

        r2 = client.post(
            "/api/v1/requests/reservations",
            headers={"Authorization": f"Bearer {carol_cli}"},
            json={"node_id": "node-3", "gpu_count": 2, "duration_hours": 12, "reason": "Part 2"},
        )
        assert r2.status_code == 200
        a2 = client.post(
            f"/api/v1/admin/requests/{r2.json()['request_id']}/approve",
            headers={"Authorization": f"Bearer {alice_cli}"},
            json={},
        )
        assert a2.status_code == 200
        res2_name = a2.json()["created_reservation_name"]

        by_name = {r.reservation_name: r for r in slurm.list_reservations("node-3")}
        assert set(by_name[res1_name].gpu_indices).isdisjoint(
            set(by_name[res2_name].gpu_indices)
        )
        assert (
            set(by_name[res1_name].gpu_indices) | set(by_name[res2_name].gpu_indices)
            == {0, 1, 2, 3}
        )

        # Early release res1 -> GPUs return and can be reserved again without colliding with res2.
        rel = client.delete(
            f"/api/v1/reservations/node-3/{res1_name}",
            headers={"Authorization": f"Bearer {bob_cli}"},
        )
        assert rel.status_code == 200

        r3 = client.post(
            "/api/v1/requests/reservations",
            headers={"Authorization": f"Bearer {bob_cli}"},
            json={"node_id": "node-3", "gpu_count": 2, "duration_hours": 6, "reason": "Part 3"},
        )
        assert r3.status_code == 200
        a3 = client.post(
            f"/api/v1/admin/requests/{r3.json()['request_id']}/approve",
            headers={"Authorization": f"Bearer {alice_cli}"},
            json={},
        )
        assert a3.status_code == 200
        res3_name = a3.json()["created_reservation_name"]
        by_name_after = {r.reservation_name: r for r in slurm.list_reservations("node-3")}
        assert set(by_name_after[res3_name].gpu_indices).isdisjoint(
            set(by_name_after[res2_name].gpu_indices)
        )
    finally:
        store.close()
