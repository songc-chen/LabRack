"""Seam 1 black-box acceptance tests for Milestone 4 (#05 Ergonomic lab CLI, Proportional Defaults & Owner-Private Re-Run)."""

from __future__ import annotations

import io
import json
import shlex
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest
from fastapi.testclient import TestClient

from labrack.adapters import (
    FakeIdentityVerifierAdapter,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
)
from labrack.api import create_app
from labrack.api.routers.jobs import router as jobs_router
from labrack.config import UserIdentityConfig, load_config
from labrack.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
)
from labrack.store import OperationalStore
from labrack.cli import main as lab_cli_main
from labrack.client import (
    LabApiClient,
    LabCliError,
    acquire_os_assertion,
    fetch_peercred_assertion,
    load_cli_config,
    load_token,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
INITIAL_NOW = datetime(2026, 12, 10, 3, 0, 0, tzinfo=timezone.utc)

PRIVATE_MARKERS = (
    "SECRET_RUN_TOKEN_98765",
    "/home/alice/secret_exp/run_private.sh",
    "/home/alice/secret_exp",
    "/home/alice_w1/secret_w1/train_w1.sh",
    "/home/alice_w1/secret_w1",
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
    tmp_path: Path,
    *,
    allow_web_submit: bool = True,
    extra_users: Sequence[UserIdentityConfig] = (),
    allow_all_paths: bool = False,
    extra_jobs: Sequence[RawSlurmJob] = (),
    completed_jobs: Sequence[RawSlurmJob] = (),
    extra_reservations: Sequence[RawSlurmReservation] = (),
):
    clock = MutableClock()
    config = load_config(EXAMPLE_CONFIG_PATH)
    config.policy.allow_web_submit = allow_web_submit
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
            mem_gb=200,
            walltime_limit_minutes=720,
            elapsed_minutes=60,
            submitted_at=INITIAL_NOW - timedelta(hours=2),
            started_at=INITIAL_NOW - timedelta(hours=1),
            work_dir="/home/alice_w1/secret_w1",
            script_path="/home/alice_w1/secret_w1/train_w1.sh",
            command="bash train_w1.sh --key SECRET_RUN_TOKEN_98765",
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
            elapsed_minutes=120,
            submitted_at=INITIAL_NOW - timedelta(hours=3),
            started_at=INITIAL_NOW - timedelta(hours=2),
            work_dir="/home/bob/work",
            script_path="/home/bob/work/train.sh",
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
            mem_gb=58,
            walltime_limit_minutes=360,
            submitted_at=INITIAL_NOW - timedelta(minutes=20),
            priority=1200,
        ),
    ]
    all_jobs = base_jobs + list(extra_jobs)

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
                os_reserved_cpus=4,
                os_reserved_mem_gb=51.0,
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
                os_reserved_cpus=2,
                os_reserved_mem_gb=35.0,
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
                os_reserved_cpus=8,
                os_reserved_mem_gb=25.0,
            ),
        ],
        jobs=all_jobs,
        completed_jobs=completed_jobs,
        reservations=reservations,
        max_submit_jobs_per_user=10,
        allow_all_paths=allow_all_paths,
        clock=clock,
    )

    # Register valid default paths for alice, bob, carol across workstations.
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
                        power_watts=420.0,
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
                        for idx in (1, 2, 3)
                    ],
                ],
            ),
        ]
    )
    notifier = InMemoryPrivateNotifier()
    store = OperationalStore(str(tmp_path / "state.db"), clock=clock)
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
    app.include_router(jobs_router, prefix="/api/v1")
    app.include_router(jobs_router, prefix="/api")

    return app, clock, store, slurm, config


def _mint_web_client(
    app,
    clock: MutableClock,
    *,
    node_id: str,
    local_username: str,
    nonce: str,
) -> TestClient:
    client = TestClient(app)
    mint = client.post(
        "/api/v1/auth/pair/mint",
        json=_make_assertion(
            node_id=node_id,
            local_username=local_username,
            issued_at=clock.current,
            nonce=nonce,
        ),
    )
    assert mint.status_code == 200, mint.text
    ex = client.post(
        "/api/v1/auth/pair/exchange",
        json={"code": mint.json()["pairing_code"], "label": f"web-{local_username}"},
    )
    assert ex.status_code == 200, ex.text
    return client


def _mint_bearer_token(
    app,
    clock: MutableClock,
    *,
    node_id: str,
    local_username: str,
    scope: str,
    nonce: str,
    label: str = "test-token",
) -> str:
    client = TestClient(app)
    resp = client.post(
        "/api/v1/auth/tokens",
        json={
            "scope": scope,
            "label": label,
            "assertion": _make_assertion(
                node_id=node_id,
                local_username=local_username,
                issued_at=clock.current,
                nonce=nonce,
            ),
        },
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["token"])


def _run_cli(
    app,
    argv: Sequence[str],
    *,
    token: Optional[str] = None,
    assertion_provider=None,
    subprocess_runner=None,
) -> Tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()

    def factory(url_override: Optional[str], token_override: Optional[str]):
        resolved_token = token_override if token_override is not None else token
        return LabApiClient(
            base_url=url_override,
            token=resolved_token,
            app=app,
        )

    code = lab_cli_main(
        list(argv),
        client_factory=factory,
        assertion_provider=assertion_provider,
        subprocess_runner=subprocess_runner,
        stdout=out,
        stderr=err,
    )
    return code, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------------------
# 1. Auth & Scope enforcement on job/history routes
# ---------------------------------------------------------------------------


def test_job_endpoints_require_auth_and_enforce_agent_scope(tmp_path):
    app, clock, store, _, _ = _make_harness(tmp_path)
    try:
        anon = TestClient(app)
        assert (
            anon.post(
                "/api/v1/jobs",
                json={
                    "node_id": "node-1",
                    "work_dir": "/home/alice_w1/proj",
                    "script_path": "/home/alice_w1/proj/train.sh",
                },
            ).status_code
            == 401
        )
        assert anon.get("/api/v1/my/jobs").status_code == 401
        assert anon.get("/api/v1/my/history").status_code == 401
        assert anon.post("/api/v1/my/history/tpl_missing/rerun").status_code == 401
        assert anon.delete("/api/v1/jobs/node-1/101").status_code == 401

        # Agent-scoped token may submit and cancel jobs, but cannot access human-only /my/* routes.
        agent_tok = _mint_bearer_token(
            app,
            clock,
            node_id="node-1",
            local_username="alice_w1",
            scope="agent",
            nonce="agent-scope-1",
        )
        headers = {"Authorization": f"Bearer {agent_tok}"}
        assert anon.get("/api/v1/my/jobs", headers=headers).status_code == 403
        assert anon.get("/api/v1/my/history", headers=headers).status_code == 403
        assert (
            anon.post("/api/v1/my/history/tpl_missing/rerun", headers=headers).status_code
            == 403
        )

        sub = anon.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "node_id": "node-1",
                "qos": "normal",
                "gpu_count": 1,
                "work_dir": "/home/alice_w1/proj",
                "command": "python train.py",
            },
        )
        assert sub.status_code == 200, sub.text
        jid = sub.json()["job"]["job_id"]
        assert anon.delete(f"/api/v1/jobs/node-1/{jid}", headers=headers).status_code == 200
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Proportional per-GPU CPU/RAM defaults & explicit overrides
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("node_id", "local_user", "gpu_count", "expected_cpus", "expected_mem_gb"),
    [
        # node-1: ~80% of 44 alloc CPUs / 2 GPUs = 17, ~80% of 400 GB / 2 GPUs = 160
        ("node-1", "alice_w1", 2, 34, 320.0),
        # node-2: ~80% of 30 alloc CPUs / 3 GPUs = 8, ~80% of 480 GB / 3 GPUs = 128
        ("node-2", "alicex", 2, 16, 256.0),
        # node-3: ~80% of 120 alloc CPUs / 4 GPUs = 24, ~80% of 232 GB / 4 GPUs = 46
        ("node-3", "alice", 2, 48, 92.0),
    ],
)
def test_proportional_per_gpu_cpu_and_ram_defaults(
    tmp_path, node_id, local_user, gpu_count, expected_cpus, expected_mem_gb
):
    app, clock, store, slurm, _ = _make_harness(tmp_path)
    try:
        web = _mint_web_client(
            app, clock, node_id=node_id, local_username=local_user, nonce=f"prop-{node_id}"
        )
        resp = web.post(
            "/api/v1/jobs",
            json={
                "node_id": node_id,
                "qos": "normal",
                "gpu_count": gpu_count,
                "work_dir": f"/home/{local_user}/proj",
                "script_path": f"/home/{local_user}/proj/train.sh",
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["proportional_defaults_applied"] is True
        assert body["cpus"] == expected_cpus
        assert body["mem_gb"] == expected_mem_gb
        assert body["local_username"] == local_user

        raw = slurm.get_job(node_id, body["job"]["job_id"])
        assert raw is not None
        assert raw.cpus == expected_cpus
        assert raw.mem_gb == expected_mem_gb
    finally:
        store.close()


def test_explicit_cpu_and_ram_overrides_honored_and_partial_defaults_applied(tmp_path):
    app, clock, store, slurm, _ = _make_harness(tmp_path)
    try:
        web = _mint_web_client(
            app, clock, node_id="node-3", local_username="alice", nonce="override-1"
        )
        # Both overridden -> proportional_defaults_applied is False
        both = web.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 2,
                "cpus": 16,
                "mem_gb": 48.5,
                "work_dir": "/home/alice/proj",
                "script_path": "/home/alice/proj/train.sh",
            },
        )
        assert both.status_code == 200, both.text
        b = both.json()
        assert b["proportional_defaults_applied"] is False
        assert b["cpus"] == 16
        assert b["mem_gb"] == 48.5
        raw = slurm.get_job("node-3", b["job"]["job_id"])
        assert raw is not None
        assert raw.cpus == 16 and raw.mem_gb == 48.5

        # Partial override: cpus provided, mem_gb omitted -> mem_gb gets 58*2=116
        partial = web.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 2,
                "cpus": 12,
                "work_dir": "/home/alice/proj",
                "script_path": "/home/alice/proj/train.sh",
            },
        )
        assert partial.status_code == 200, partial.text
        p = partial.json()
        assert p["proportional_defaults_applied"] is True
        assert p["cpus"] == 12
        assert p["mem_gb"] == 92.0
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Immediate over-capacity, QOS bound, and unmapped-account rejections
# ---------------------------------------------------------------------------


def test_immediate_over_capacity_vram_and_qos_bounds_rejections(tmp_path):
    extra_user = UserIdentityConfig(
        user_id="dave",
        display_name="Dave",
        aliases={"node-1": "dave_w1"},  # No account on node-2 or node-3
        is_admin=False,
    )
    app, clock, store, slurm, _ = _make_harness(
        tmp_path, extra_users=[extra_user]
    )
    try:
        bob_web = _mint_web_client(
            app, clock, node_id="node-1", local_username="bob", nonce="bounds-bob"
        )
        base = {
            "node_id": "node-1",
            "qos": "normal",
            "gpu_count": 1,
            "work_dir": "/home/bob/proj",
            "script_path": "/home/bob/proj/train.sh",
        }

        # Exceeds GPU count (node-1 has 2 GPUs)
        r_gpu = bob_web.post("/api/v1/jobs", json={**base, "gpu_count": 3})
        assert r_gpu.status_code == 400
        assert "gpu" in r_gpu.json()["detail"].lower()

        # Exceeds per-GPU VRAM (node-1 has 24 GB)
        r_vram = bob_web.post("/api/v1/jobs", json={**base, "min_vram_gb": 32})
        assert r_vram.status_code == 400
        assert "vram" in r_vram.json()["detail"].lower()

        # Exact VRAM match succeeds
        r_vram_ok = bob_web.post("/api/v1/jobs", json={**base, "min_vram_gb": 24})
        assert r_vram_ok.status_code == 200

        # Exceeds allocatable_cpus (44) even though total_cpus=48
        r_cpu = bob_web.post("/api/v1/jobs", json={**base, "cpus": 45})
        assert r_cpu.status_code == 400
        assert "44" in r_cpu.json()["detail"]

        # Exceeds allocatable_mem_gb (400) even though total_mem_gb=451
        r_mem = bob_web.post("/api/v1/jobs", json={**base, "mem_gb": 401})
        assert r_mem.status_code == 400
        assert "400" in r_mem.json()["detail"]

        # dev QOS: gpu_count != 1 rejected
        r_dev_gpu = bob_web.post(
            "/api/v1/jobs", json={**base, "qos": "dev", "gpu_count": 2}
        )
        assert r_dev_gpu.status_code == 400

        # dev QOS: walltime > dev_qos_max_walltime_minutes (120) rejected
        r_dev_time = bob_web.post(
            "/api/v1/jobs", json={**base, "qos": "dev", "walltime_minutes": 121}
        )
        assert r_dev_time.status_code == 400

        # dev QOS at exact bound (1 GPU, 120m) accepted
        r_dev_ok = bob_web.post(
            "/api/v1/jobs", json={**base, "qos": "dev", "walltime_minutes": 120}
        )
        assert r_dev_ok.status_code == 200

        # normal QOS: walltime > normal_qos_max_walltime_minutes (4320) rejected
        r_norm_time = bob_web.post(
            "/api/v1/jobs", json={**base, "qos": "normal", "walltime_minutes": 4321}
        )
        assert r_norm_time.status_code == 400

        # Direct priority and long QOS submissions rejected for non-admin
        for restricted_qos in ("priority", "long"):
            r_qos = bob_web.post(
                "/api/v1/jobs", json={**base, "qos": restricted_qos}
            )
            assert r_qos.status_code == 403

        # Missing mapped local account on target_node -> 403
        dave_web = _mint_web_client(
            app, clock, node_id="node-1", local_username="dave_w1", nonce="bounds-dave"
        )
        r_unmapped = dave_web.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 1,
                "work_dir": "/home/dave/proj",
                "script_path": "/home/dave/proj/train.sh",
            },
        )
        assert r_unmapped.status_code == 403

        # Unknown node -> 404; unreachable node -> 503
        assert (
            bob_web.post("/api/v1/jobs", json={**base, "node_id": "node-99"}).status_code
            == 404
        )
        slurm.set_node_unreachable("node-2", True)
        assert (
            bob_web.post(
                "/api/v1/jobs",
                json={
                    "node_id": "node-2",
                    "qos": "normal",
                    "gpu_count": 1,
                    "work_dir": "/home/bob_lab/proj",
                    "script_path": "/home/bob_lab/proj/train.sh",
                },
            ).status_code
            == 503
        )
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. allow_web_submit = False enforcement
# ---------------------------------------------------------------------------


def test_allow_web_submit_false_blocks_web_agent_and_rerun_but_allows_cli(tmp_path):
    app, clock, store, _, config = _make_harness(tmp_path, allow_web_submit=True)
    try:
        web = _mint_web_client(
            app, clock, node_id="node-1", local_username="alice_w1", nonce="ws-1"
        )
        cli_tok = _mint_bearer_token(
            app,
            clock,
            node_id="node-1",
            local_username="alice_w1",
            scope="cli",
            nonce="ws-cli",
        )
        agent_tok = _mint_bearer_token(
            app,
            clock,
            node_id="node-1",
            local_username="alice_w1",
            scope="agent",
            nonce="ws-agent",
        )

        # Seed a template while allow_web_submit is True.
        seed = web.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-1",
                "qos": "normal",
                "gpu_count": 1,
                "work_dir": "/home/alice_w1/proj",
                "script_path": "/home/alice_w1/proj/train.sh",
            },
        )
        assert seed.status_code == 200
        tpl_id = seed.json()["template_id"]

        # Flip allow_web_submit = False dynamically.
        config.policy.allow_web_submit = False

        payload = {
            "node_id": "node-1",
            "qos": "normal",
            "gpu_count": 1,
            "work_dir": "/home/alice_w1/proj",
            "script_path": "/home/alice_w1/proj/train.sh",
        }
        assert web.post("/api/v1/jobs", json=payload).status_code == 403
        assert (
            TestClient(app)
            .post(
                "/api/v1/jobs",
                headers={"Authorization": f"Bearer {agent_tok}"},
                json=payload,
            )
            .status_code
            == 403
        )
        assert (
            web.post(f"/api/v1/my/history/{tpl_id}/rerun").status_code == 403
        )
        assert (
            TestClient(app)
            .post(
                f"/api/v1/my/history/{tpl_id}/rerun",
                headers={"Authorization": f"Bearer {cli_tok}"},
            )
            .status_code
            == 403
        )

        # CLI direct submit remains allowed when allow_web_submit=False.
        cli_sub = TestClient(app).post(
            "/api/v1/jobs",
            headers={"Authorization": f"Bearer {cli_tok}"},
            json={
                "node_id": "node-1",
                "qos": "normal",
                "gpu_count": 1,
                "work_dir": "/home/alice_w1/proj",
                "command": "python train.py",
            },
        )
        assert cli_sub.status_code == 200
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 5. Path validation, owner-private /my/jobs, /my/history, rerun & zero public leak
# ---------------------------------------------------------------------------


def test_path_validation_owner_private_history_rerun_and_zero_public_leakage(tmp_path):
    completed = [
        RawSlurmJob(
            job_id="199",
            node_id="node-1",
            local_username="alice_w1",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=22,
            mem_gb=200,
            walltime_limit_minutes=720,
            elapsed_minutes=180,
            submitted_at=INITIAL_NOW - timedelta(days=1),
            started_at=INITIAL_NOW - timedelta(days=1) + timedelta(minutes=5),
            work_dir="/home/alice_w1/secret_w1",
            script_path="/home/alice_w1/secret_w1/train_w1.sh",
            command="bash train_w1.sh --key SECRET_RUN_TOKEN_98765",
        ),
        RawSlurmJob(
            job_id="399",
            node_id="node-3",
            local_username="bob",
            qos="normal",
            raw_state="COMPLETED",
            gpu_count=1,
            cpus=30,
            mem_gb=58,
            walltime_limit_minutes=360,
            elapsed_minutes=90,
            submitted_at=INITIAL_NOW - timedelta(days=1),
            work_dir="/home/bob/private_bob",
            script_path="/home/bob/private_bob/bob_secret.sh",
        ),
    ]
    app, clock, store, slurm, _ = _make_harness(
        tmp_path, completed_jobs=completed
    )
    try:
        alice_web = _mint_web_client(
            app, clock, node_id="node-3", local_username="alice", nonce="priv-alice"
        )
        bob_web = _mint_web_client(
            app, clock, node_id="node-3", local_username="bob", nonce="priv-bob"
        )

        jobs_before = len(slurm.list_jobs("node-3"))

        # Missing work_dir -> 400 immediately
        r_bad_dir = alice_web.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-3",
                "work_dir": "/home/alice/does_not_exist",
                "script_path": "/home/alice/secret_exp/run_private.sh",
            },
        )
        assert r_bad_dir.status_code == 400

        # Missing script_path -> 400 immediately
        r_bad_script = alice_web.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-3",
                "work_dir": "/home/alice/secret_exp",
                "script_path": "/home/alice/secret_exp/missing.sh",
            },
        )
        assert r_bad_script.status_code == 400

        # Neither script_path nor command -> 400
        r_empty = alice_web.post(
            "/api/v1/jobs",
            json={"node_id": "node-3", "work_dir": "/home/alice/secret_exp"},
        )
        assert r_empty.status_code == 400

        # source="web" requires script_path (command-only rejected)
        r_web_cmd_only = alice_web.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-3",
                "work_dir": "/home/alice/secret_exp",
                "command": "python train.py",
            },
        )
        assert r_web_cmd_only.status_code == 400
        assert len(slurm.list_jobs("node-3")) == jobs_before

        # Valid web submit with script_path + command succeeds and saves owner-private template.
        r_ok = alice_web.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 1,
                "work_dir": "/home/alice/secret_exp",
                "script_path": "/home/alice/secret_exp/run_private.sh",
                "command": "bash run_private.sh --token SECRET_RUN_TOKEN_98765",
            },
        )
        assert r_ok.status_code == 200, r_ok.text
        alice_tpl_id = r_ok.json()["template_id"]
        alice_job_id = r_ok.json()["job"]["job_id"]

        # Public endpoints must NEVER leak private work_dir, script_path, or command.
        anon = TestClient(app)
        for pub_path in (
            "/api/v1/fleet",
            "/api/v1/nodes/node-1",
            "/api/v1/nodes/node-3",
            "/api/v1/queue",
            f"/api/v1/jobs/node-3/{alice_job_id}",
            "/api/v1/jobs/node-1/101",
        ):
            pub_resp = anon.get(pub_path)
            assert pub_resp.status_code == 200, pub_path
            serialized = json.dumps(pub_resp.json())
            for marker in PRIVATE_MARKERS:
                assert marker not in serialized, f"Leaked {marker!r} on {pub_path}"

        # /my/jobs: strictly isolated per canonical owner (merges alice_w1 + alice).
        alice_jobs = alice_web.get("/api/v1/my/jobs")
        assert alice_jobs.status_code == 200
        aj_body = alice_jobs.json()
        assert aj_body["owner"]["user_id"] == "alice"
        assert {j["job_id"] for j in aj_body["jobs"]} >= {"101", "302", alice_job_id}
        assert "301" not in {j["job_id"] for j in aj_body["jobs"]}
        assert [t["template_id"] for t in aj_body["templates"]] == [alice_tpl_id]

        bob_jobs = bob_web.get("/api/v1/my/jobs").json()
        assert bob_jobs["owner"]["user_id"] == "bob"
        assert bob_jobs["templates"] == []
        assert {j["job_id"] for j in bob_jobs["jobs"]} == {"301"}

        # /my/history: owner-private templates and completed jobs.
        alice_hist = alice_web.get("/api/v1/my/history")
        assert alice_hist.status_code == 200
        ah = alice_hist.json()
        assert [t["template_id"] for t in ah["templates"]] == [alice_tpl_id]
        assert ah["templates"][0]["script_path"] == "/home/alice/secret_exp/run_private.sh"
        assert [c["job_id"] for c in ah["completed_jobs"]] == ["199"]
        assert "399" not in json.dumps(ah)

        bob_hist = bob_web.get("/api/v1/my/history").json()
        assert bob_hist["templates"] == []
        assert [c["job_id"] for c in bob_hist["completed_jobs"]] == ["399"]
        assert "SECRET_RUN_TOKEN_98765" not in json.dumps(bob_hist)

        # Cross-user template rerun -> 403 Forbidden.
        assert (
            bob_web.post(f"/api/v1/my/history/{alice_tpl_id}/rerun").status_code == 403
        )
        assert (
            alice_web.post("/api/v1/my/history/tpl_nonexistent/rerun").status_code == 404
        )

        # Owner rerun without overrides succeeds and reuses template_id.
        clock.advance(minutes=1)
        rerun_same = alice_web.post(f"/api/v1/my/history/{alice_tpl_id}/rerun")
        assert rerun_same.status_code == 200, rerun_same.text
        assert rerun_same.json()["template_id"] == alice_tpl_id
        assert rerun_same.json()["job"]["job_id"] != alice_job_id

        # Owner rerun with overrides creates a new template with overridden GPU/CPU/RAM.
        clock.advance(minutes=1)
        rerun_over = alice_web.post(
            f"/api/v1/my/history/{alice_tpl_id}/rerun",
            json={"gpu_count": 2, "cpus": 40, "mem_gb": 80},
        )
        assert rerun_over.status_code == 200, rerun_over.text
        assert rerun_over.json()["template_id"] != alice_tpl_id
        assert rerun_over.json()["cpus"] == 40
        assert rerun_over.json()["mem_gb"] == 80.0

        # If script_path no longer exists on target node, rerun rejects with 400.
        slurm._existing_paths.discard(
            ("node-3", "alice", "/home/alice/secret_exp/run_private.sh")
        )
        rerun_missing_path = alice_web.post(
            f"/api/v1/my/history/{alice_tpl_id}/rerun"
        )
        assert rerun_missing_path.status_code == 400
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 6. Active Exclusive Reservation auto-attachment
# ---------------------------------------------------------------------------


def test_active_exclusive_reservation_auto_attachment_and_scope_rules(tmp_path):
    future_res = RawSlurmReservation(
        reservation_name="future-res",
        node_id="node-1",
        local_usernames=["alice_w1"],
        gpu_count=1,
        gpu_indices=[1],
        whole_node=False,
        start_time=INITIAL_NOW + timedelta(hours=2),
        end_time=INITIAL_NOW + timedelta(hours=6),
        flags=["IGNORE_JOBS"],
    )
    app, clock, store, slurm, _ = _make_harness(
        tmp_path, extra_reservations=[future_res]
    )
    try:
        alice_web = _mint_web_client(
            app, clock, node_id="node-3", local_username="alice", nonce="res-alice"
        )
        carol_web = _mint_web_client(
            app, clock, node_id="node-3", local_username="carol_c", nonce="res-carol"
        )

        # Alice holds active 1-GPU reservation "deadline-sprint" on node-3 -> auto-attached.
        r1 = alice_web.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 1,
                "work_dir": "/home/alice/proj",
                "script_path": "/home/alice/proj/train.sh",
            },
        )
        assert r1.status_code == 200, r1.text
        assert r1.json()["reservation_name"] == "deadline-sprint"
        assert r1.json()["job"]["reservation_name"] == "deadline-sprint"
        raw1 = slurm.get_job("node-3", r1.json()["job"]["job_id"])
        assert raw1 is not None and raw1.reservation_name == "deadline-sprint"

        # Requesting 2 GPUs > partial reservation's 1 GPU -> not attached.
        r2 = alice_web.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 2,
                "work_dir": "/home/alice/proj",
                "script_path": "/home/alice/proj/train.sh",
            },
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["reservation_name"] is None

        # Carol is not listed on "deadline-sprint" -> not attached.
        r3 = carol_web.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 1,
                "work_dir": "/home/carol_c/proj",
                "script_path": "/home/carol_c/proj/train.sh",
            },
        )
        assert r3.status_code == 200, r3.text
        assert r3.json()["reservation_name"] is None

        # Future reservation on node-1 is not yet active -> not attached.
        r4 = alice_web.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-1",
                "qos": "normal",
                "gpu_count": 1,
                "work_dir": "/home/alice_w1/proj",
                "script_path": "/home/alice_w1/proj/train.sh",
            },
        )
        assert r4.status_code == 200, r4.text
        assert r4.json()["reservation_name"] is None
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 7. Job cancellation & immutable audit log
# ---------------------------------------------------------------------------


def test_job_cancellation_ownership_errors_and_audit_log(tmp_path):
    app, clock, store, slurm, _ = _make_harness(tmp_path)
    try:
        alice_web = _mint_web_client(
            app, clock, node_id="node-1", local_username="alice_w1", nonce="can-alice"
        )
        bob_web = _mint_web_client(
            app, clock, node_id="node-3", local_username="bob", nonce="can-bob"
        )

        # Cross-user cancel -> 403, job stays unchanged, zero audit log entries.
        cross = bob_web.delete("/api/v1/jobs/node-1/101")
        assert cross.status_code == 403
        raw_101 = slurm.get_job("node-1", "101")
        assert raw_101 is not None and raw_101.raw_state == "RUNNING"
        assert store.list_audit_log() == []

        # Missing job / missing node -> 404
        assert alice_web.delete("/api/v1/jobs/node-1/99999").status_code == 404
        assert alice_web.delete("/api/v1/jobs/node-99/101").status_code == 404

        # Owner cancel succeeds and writes immutable audit_log entry.
        ok = alice_web.delete("/api/v1/jobs/node-1/101")
        assert ok.status_code == 200, ok.text
        ok_body = ok.json()
        assert ok_body["cancelled"] is True
        assert ok_body["node_id"] == "node-1"
        assert ok_body["job_id"] == "101"
        assert ok_body["audit_id"].startswith("aud_")

        raw_after = slurm.get_job("node-1", "101")
        assert raw_after is not None and raw_after.raw_state == "CANCELLED"

        audits = store.list_audit_log()
        assert len(audits) == 1
        assert audits[0].audit_id == ok_body["audit_id"]
        assert audits[0].actor_user_id == "alice"
        assert audits[0].action == "job_cancel"
        assert audits[0].node_id == "node-1"
        assert audits[0].target_id == "101"

        # Cancelling an already-terminal job -> 400
        assert alice_web.delete("/api/v1/jobs/node-1/101").status_code == 400

        # POST /cancel alias works identically for another owned job (#302).
        ok2 = alice_web.post("/api/v1/jobs/node-3/302/cancel")
        assert ok2.status_code == 200
        assert len(store.list_audit_log()) == 2
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 8. Dual route parity (/api/v1/* and /api/*)
# ---------------------------------------------------------------------------


def test_dual_route_parity_across_all_job_and_history_routes(tmp_path):
    app, clock, store, _, _ = _make_harness(tmp_path)
    try:
        alice_web = _mint_web_client(
            app, clock, node_id="node-1", local_username="alice_w1", nonce="parity-1"
        )

        sub_v1 = alice_web.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-1",
                "qos": "normal",
                "gpu_count": 1,
                "work_dir": "/home/alice_w1/proj",
                "script_path": "/home/alice_w1/proj/train.sh",
            },
        )
        sub_api = alice_web.post(
            "/api/jobs",
            json={
                "node_id": "node-1",
                "qos": "normal",
                "gpu_count": 1,
                "work_dir": "/home/alice_w1/proj",
                "script_path": "/home/alice_w1/proj/train.sh",
            },
        )
        assert sub_v1.status_code == 200 and sub_api.status_code == 200
        assert set(sub_v1.json().keys()) == set(sub_api.json().keys())

        jobs_v1 = alice_web.get("/api/v1/my/jobs")
        jobs_api = alice_web.get("/api/my/jobs")
        assert jobs_v1.status_code == 200 and jobs_api.status_code == 200
        assert jobs_v1.json() == jobs_api.json()

        hist_v1 = alice_web.get("/api/v1/my/history")
        hist_api = alice_web.get("/api/my/history")
        assert hist_v1.status_code == 200 and hist_api.status_code == 200
        assert hist_v1.json() == hist_api.json()

        tpl1 = sub_v1.json()["template_id"]
        tpl2 = sub_api.json()["template_id"]
        rerun_v1 = alice_web.post(f"/api/v1/my/history/{tpl1}/rerun")
        rerun_api = alice_web.post(f"/api/my/history/{tpl2}/rerun")
        assert rerun_v1.status_code == 200 and rerun_api.status_code == 200
        assert set(rerun_v1.json().keys()) == set(rerun_api.json().keys())

        jid1 = rerun_v1.json()["job"]["job_id"]
        jid2 = rerun_api.json()["job"]["job_id"]
        del_v1 = alice_web.delete(f"/api/v1/jobs/node-1/{jid1}")
        del_api = alice_web.delete(f"/api/jobs/node-1/{jid2}")
        assert del_v1.status_code == 200 and del_api.status_code == 200

        sub_cancel_v1 = alice_web.post(f"/api/v1/jobs/node-1/{sub_v1.json()['job']['job_id']}/cancel")
        sub_cancel_api = alice_web.post(f"/api/jobs/node-1/{sub_api.json()['job']['job_id']}/cancel")
        assert sub_cancel_v1.status_code == 200 and sub_cancel_api.status_code == 200
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 9. Ergonomic `lab` CLI (`status`/`ls`, `dev`, `run`, `cancel`, `auth`)
# ---------------------------------------------------------------------------


def test_cli_status_and_ls_output_and_json_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("LABGPU_TOKEN", raising=False)
    monkeypatch.setenv("LABGPU_CONFIG_DIR", str(tmp_path / "cfg"))
    app, clock, store, _, _ = _make_harness(tmp_path)
    try:
        alice_tok = _mint_bearer_token(
            app,
            clock,
            node_id="node-1",
            local_username="alice_w1",
            scope="cli",
            nonce="cli-status-1",
        )

        # Unauthenticated `lab ls` works cleanly.
        code_ls, out_ls, err_ls = _run_cli(app, ["ls"])
        assert code_ls == 0, err_ls
        assert "Lab GPU Fleet:" in out_ls
        assert "[node-1]" in out_ls and "[node-3]" in out_ls
        assert "[YOU]" not in out_ls

        # Authenticated `lab status` highlights caller's jobs with [YOU].
        code_st, out_st, err_st = _run_cli(
            app, ["status", "--node", "node-3", "--mine"], token=alice_tok
        )
        assert code_st == 0, err_st
        assert "#302 [YOU]" in out_st
        assert "#301" not in out_st

        # `--json` emits valid structured JSON.
        code_js, out_js, err_js = _run_cli(
            app, ["status", "--json"], token=alice_tok
        )
        assert code_js == 0, err_js
        parsed = json.loads(out_js)
        assert parsed["current_user_id"] == "alice"
        assert "fleet" in parsed and "queue" in parsed
    finally:
        store.close()


def test_cli_dev_dry_run_bounds_reservation_auto_attach_and_route2_cross_node_ssh(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("LABGPU_TOKEN", raising=False)
    monkeypatch.setenv("LABGPU_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("LABGPU_LOCAL_NODE", "node-1")
    app, clock, store, _, _ = _make_harness(tmp_path)
    try:
        alice_tok = _mint_bearer_token(
            app,
            clock,
            node_id="node-3",
            local_username="alice",
            scope="cli",
            nonce="cli-dev-1",
        )

        # Dry-run on node-3 auto-attaches active Exclusive Reservation and previews Slurm defaults
        # while omitting --cpus-per-task/--mem from srun so Slurm applies DefCpuPerGPU/DefMemPerGPU.
        code_dry, out_dry, err_dry = _run_cli(
            app,
            ["dev", "--node", "node-3", "--time", "30m", "--dry-run"],
            token=alice_tok,
        )
        assert code_dry == 0, err_dry
        assert "24 vCPU, 46G RAM (reservation=deadline-sprint)" in out_dry
        assert "--qos=dev" in out_dry
        assert "--cpus-per-task=" not in out_dry
        assert "--mem=" not in out_dry
        assert "--time=00:30:00" in out_dry
        assert "--reservation=deadline-sprint" in out_dry
        assert "--pty bash" in out_dry

        # Explicit --cpus and --mem override proportional defaults.
        code_ovr, out_ovr, _ = _run_cli(
            app,
            ["dev", "--node", "node-1", "--cpus", "8", "--mem", "16", "--dry-run"],
            token=alice_tok,
        )
        assert code_ovr == 0
        assert "--cpus-per-task=8" in out_ovr
        assert "--mem=16G" in out_ovr

        # Bounds checks reject locally before calling subprocess_runner.
        invoked: List[List[str]] = []

        def fake_runner(argv: List[str]) -> int:
            invoked.append(argv)
            return 0

        for bad_args in (
            ["dev", "--node", "node-1", "--gpus", "2"],
            ["dev", "--node", "node-1", "--time", "3h"],
            ["dev", "--node", "node-1", "--min-vram", "40"],
        ):
            bad_code, _, bad_err = _run_cli(
                app, bad_args, token=alice_tok, subprocess_runner=fake_runner
            )
            assert bad_code != 0
            assert "Error:" in bad_err
        assert invoked == []

        # Route-2 cross-node `lab dev` (local=node-1, target=node-3, without --dry-run)
        # MUST exit non-zero and print actionable `ssh node-3 'lab dev ...'` guidance.
        cross_code, _, cross_err = _run_cli(
            app,
            ["dev", "--node", "node-3", "--time", "45m"],
            token=alice_tok,
            subprocess_runner=fake_runner,
        )
        assert cross_code != 0
        assert "ssh node-3 'lab dev --node node-3 --gpus 1 --time 45m'" in cross_err
        assert invoked == []

        # Same-node `lab dev` (local=node-1, target auto-detected as node-1) executes srun
        # omitting --cpus-per-task and --mem so Slurm applies native partition defaults.
        same_code, _, same_err = _run_cli(
            app,
            ["dev", "--time", "1h"],
            token=alice_tok,
            subprocess_runner=fake_runner,
        )
        assert same_code == 0, same_err
        assert len(invoked) == 1
        assert invoked[0][0] == "srun"
        assert not any(tok.startswith("--cpus-per-task=") for tok in invoked[0])
        assert not any(tok.startswith("--mem=") for tok in invoked[0])
        assert "--pty" in invoked[0]
    finally:
        store.close()


def test_cli_run_api_submit_local_sbatch_and_cancel(tmp_path, monkeypatch):
    monkeypatch.delenv("LABGPU_TOKEN", raising=False)
    monkeypatch.setenv("LABGPU_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("LABGPU_LOCAL_NODE", "node-3")
    app, clock, store, slurm, _ = _make_harness(tmp_path)
    try:
        alice_tok = _mint_bearer_token(
            app,
            clock,
            node_id="node-3",
            local_username="alice",
            scope="cli",
            nonce="cli-run-1",
        )
        bob_tok = _mint_bearer_token(
            app,
            clock,
            node_id="node-3",
            local_username="bob",
            scope="cli",
            nonce="cli-run-bob",
        )

        # Auto-detects node-3 + active reservation "deadline-sprint" + proportional defaults.
        code_run, out_run, err_run = _run_cli(
            app,
            [
                "run",
                "--cwd",
                "/home/alice/proj",
                "--gpus",
                "1",
                "--time",
                "2h",
                "--",
                "python",
                "train.py",
                "--epochs",
                "5",
            ],
            token=alice_tok,
        )
        assert code_run == 0, err_run
        assert "Submitted #" in out_run
        assert "on node-3 as alice" in out_run
        assert "24 vCPU, 46 GB RAM" in out_run
        assert "reservation=deadline-sprint" in out_run

        # Extract submitted job ID and verify in Slurm, then cancel via `lab cancel` without --node.
        job_id = out_run.split("Submitted #", 1)[1].split(" ", 1)[0]
        raw = slurm.get_job("node-3", job_id)
        assert raw is not None
        assert raw.command == "python train.py --epochs 5"
        assert raw.work_dir == "/home/alice/proj"
        assert raw.reservation_name == "deadline-sprint"

        # Local bounds check rejects over-capacity before touching API.
        bad_code, _, bad_err = _run_cli(
            app,
            [
                "run",
                "--cwd",
                "/home/alice/proj",
                "--gpus",
                "8",
                "--",
                "python",
                "train.py",
            ],
            token=alice_tok,
        )
        assert bad_code != 0
        assert "exceeds node-3 physical capacity" in bad_err

        # `--dry-run` prints sbatch command without invoking subprocess or API submit.
        dry_code, dry_out, _ = _run_cli(
            app,
            [
                "run",
                "--node",
                "node-2",
                "--gpus",
                "2",
                "--cpus",
                "12",
                "--mem",
                "64",
                "--time",
                "1d",
                "--cwd",
                "/home/alicex/proj",
                "--script",
                "/home/alicex/proj/train.sh",
                "--dry-run",
            ],
            token=alice_tok,
        )
        assert dry_code == 0
        assert "sbatch" in dry_out
        assert "--gpus=2" in dry_out
        assert "--cpus-per-task=12" in dry_out
        assert "--mem=64G" in dry_out
        assert "--time=1-00:00:00" in dry_out
        assert "/home/alicex/proj/train.sh" in dry_out

        # `--local` invokes subprocess_runner with native `sbatch` argv.
        sbatch_calls: List[List[str]] = []

        def fake_sbatch(argv: List[str]) -> int:
            sbatch_calls.append(argv)
            return 0

        local_code, _, local_err = _run_cli(
            app,
            [
                "run",
                "--cwd",
                "/home/alice/proj",
                "--gpus",
                "1",
                "--local",
                "--",
                "python",
                "eval.py",
            ],
            token=alice_tok,
            subprocess_runner=fake_sbatch,
        )
        assert local_code == 0, local_err
        assert len(sbatch_calls) == 1
        assert sbatch_calls[0][0] == "sbatch"
        assert "--wrap=python eval.py" in sbatch_calls[0]
        assert "--reservation=deadline-sprint" in sbatch_calls[0]

        # `lab cancel` auto-discovers node_id and logs audit.
        cancel_code, cancel_out, cancel_err = _run_cli(
            app, ["cancel", job_id], token=alice_tok
        )
        assert cancel_code == 0, cancel_err
        assert f"Cancelled job #{job_id} on node-3" in cancel_out
        raw_after = slurm.get_job("node-3", job_id)
        assert raw_after is not None and raw_after.raw_state == "CANCELLED"

        # Missing job_id in `lab cancel` exits non-zero.
        miss_code, _, miss_err = _run_cli(
            app, ["cancel", "99999"], token=bob_tok
        )
        assert miss_code != 0
        assert "was not found" in miss_err
    finally:
        store.close()


def test_cli_auth_web_token_list_revoke_and_socket_seam(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "labgpu_cfg"
    monkeypatch.delenv("LABGPU_TOKEN", raising=False)
    monkeypatch.setenv("LABGPU_CONFIG_DIR", str(cfg_dir))

    app, clock, store, _, _ = _make_harness(tmp_path)
    try:
        nonce_counter = 0

        def fake_provider(node_id: Optional[str]) -> Dict[str, Any]:
            nonlocal nonce_counter
            nonce_counter += 1
            target = node_id or "node-1"
            return _make_assertion(
                node_id=target,
                local_username="alice_w1" if target == "node-1" else "alice",
                issued_at=clock.current,
                nonce=f"cli-auth-{nonce_counter}",
            )

        # 1. `lab auth set-url` persists url + node_id in temp LABGPU_CONFIG_DIR.
        c_url, out_url, err_url = _run_cli(
            app,
            ["auth", "set-url", "https://helper.lab.internal/", "--node", "node-1"],
        )
        assert c_url == 0, err_url
        assert "Saved CLI config" in out_url
        saved_cfg = load_cli_config()
        assert saved_cfg["url"] == "https://helper.lab.internal"
        assert saved_cfg["node_id"] == "node-1"

        # 2. `lab auth web` mints #bind= URL + 8-char code using assertion provider.
        c_web, out_web, err_web = _run_cli(
            app, ["auth", "web", "--node", "node-1"], assertion_provider=fake_provider
        )
        assert c_web == 0, err_web
        assert "#bind=" in out_web
        assert "Manual 8-character pairing code:" in out_web

        # 3. `lab auth token --scope cli --label laptop --save` saves token to credentials.json.
        c_tok, out_tok, err_tok = _run_cli(
            app,
            ["auth", "token", "--scope", "cli", "--label", "laptop", "--save"],
            assertion_provider=fake_provider,
        )
        assert c_tok == 0, err_tok
        assert "Minted cli token 'laptop'" in out_tok
        saved_tok = load_token()
        assert saved_tok is not None and saved_tok.startswith("lab_cli_")

        # 4. Subsequent `lab auth token --scope agent` uses saved CLI token (no assertion needed).
        c_agt, out_agt, err_agt = _run_cli(
            app,
            ["auth", "token", "--scope", "agent", "--label", "codex-agent"],
        )
        assert c_agt == 0, err_agt
        assert "Minted agent token 'codex-agent'" in out_agt
        agt_id = out_agt.split("(id=", 1)[1].split(")", 1)[0]

        # 5. `lab auth list` shows both tokens as [active].
        c_list, out_list, err_list = _run_cli(app, ["auth", "list"])
        assert c_list == 0, err_list
        assert "laptop" in out_list
        assert agt_id in out_list
        assert "[active]" in out_list

        # 6. `lab auth revoke <token_id>` revokes agent token immediately.
        c_rev, out_rev, err_rev = _run_cli(app, ["auth", "revoke", agt_id])
        assert c_rev == 0, err_rev
        assert f"Revoked token {agt_id}" in out_rev

        c_list2, out_list2, _ = _run_cli(app, ["auth", "list"])
        assert c_list2 == 0
        revoked_lines = [
            line for line in out_list2.splitlines() if agt_id in line
        ]
        assert len(revoked_lines) == 1
        assert "[revoked]" in revoked_lines[0]

        # 7. Missing SO_PEERCRED socket and unavailable munge raises actionable LabCliError.
        missing_sock = str(tmp_path / "nonexistent.sock")
        if hasattr(socket, "AF_UNIX"):
            with pytest.raises(LabCliError, match="Local identity socket not found"):
                fetch_peercred_assertion(missing_sock)
        else:
            with pytest.raises(
                LabCliError, match="AF_UNIX sockets are not supported on this platform"
            ):
                fetch_peercred_assertion(missing_sock)

        monkeypatch.setattr(
            "labrack.client.subprocess.run",
            lambda *a, **kw: type(
                "P", (), {"returncode": 1, "stdout": "", "stderr": "no munge"}
            )(),
        )
        with pytest.raises(
            LabCliError, match="Unable to acquire local OS identity assertion"
        ):
            acquire_os_assertion(node_id="node-1", socket_path=missing_sock)

        # 8. Test AF_UNIX peercred socket client round-trip (real AF_UNIX if supported, else fake socket seam).
        sock_path = tmp_path / "peercred.sock"
        expected_assertion = _make_assertion(
            node_id="node-1",
            local_username="alice_w1",
            issued_at=clock.current,
            nonce="af-unix-test-1",
        )
        if hasattr(socket, "AF_UNIX"):
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv.bind(str(sock_path))
                srv.listen(1)
                import threading

                def _serve_once():
                    conn, _ = srv.accept()
                    with conn:
                        conn.sendall(json.dumps(expected_assertion).encode("utf-8"))

                t = threading.Thread(target=_serve_once, daemon=True)
                t.start()
                got = fetch_peercred_assertion(str(sock_path), timeout=2.0)
                t.join(timeout=2.0)
                assert got["node_id"] == "node-1"
                assert got["proof"] == expected_assertion["proof"]
            finally:
                srv.close()
        else:
            sock_path.write_text("", encoding="utf-8")
            payload_bytes = json.dumps(expected_assertion).encode("utf-8")

            class _FakeUnixSocket:
                def __init__(self) -> None:
                    self._sent = False

                def __enter__(self):
                    return self

                def __exit__(self, *_: object) -> None:
                    return None

                def settimeout(self, _: float) -> None:
                    return None

                def connect(self, path: str) -> None:
                    assert path == str(sock_path)

                def recv(self, _: int) -> bytes:
                    if not self._sent:
                        self._sent = True
                        return payload_bytes
                    return b""

            monkeypatch.setattr(socket, "AF_UNIX", 1, raising=False)
            monkeypatch.setattr(socket, "socket", lambda *a, **kw: _FakeUnixSocket())
            got = fetch_peercred_assertion(str(sock_path), timeout=2.0)
            assert got["node_id"] == "node-1"
            assert got["proof"] == expected_assertion["proof"]
    finally:
        store.close()


def test_cli_run_preserves_shell_quoting_with_shlex_join(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`labrack run -- bash -c "sleep 30"` must preserve quotes via shlex.join."""
    monkeypatch.setenv("LABGPU_CONFIG_DIR", str(tmp_path / "cfg"))
    app, clock, store, slurm, _ = _make_harness(tmp_path)
    try:
        tok = _mint_bearer_token(
            app,
            clock,
            node_id="node-3",
            local_username="alice",
            scope="cli",
            nonce="shlex-1",
        )

        # 1. --local passes `--wrap=bash -c 'sleep 30'` cleanly to sbatch.
        captured_argv: List[List[str]] = []

        def fake_runner(argv: Sequence[str]) -> int:
            captured_argv.append(list(argv))
            return 0

        code, out, err = _run_cli(
            app,
            [
                "run",
                "--node",
                "node-3",
                "--gpus",
                "1",
                "--time",
                "10m",
                "--cwd",
                "/home/alice/proj",
                "--local",
                "--",
                "bash",
                "-c",
                "sleep 30",
            ],
            token=tok,
            subprocess_runner=fake_runner,
        )
        assert code == 0, err
        assert len(captured_argv) == 1
        wrap_arg = next(a for a in captured_argv[0] if a.startswith("--wrap="))
        assert wrap_arg == "--wrap=bash -c 'sleep 30'"
        assert shlex.split(wrap_arg.split("=", 1)[1]) == ["bash", "-c", "sleep 30"]

        # 2. API submission mode also preserves shell quoting in command & stored template.
        code_api, out_api, err_api = _run_cli(
            app,
            [
                "run",
                "--node",
                "node-3",
                "--gpus",
                "1",
                "--time",
                "10m",
                "--cwd",
                "/home/alice/proj",
                "--",
                "bash",
                "-c",
                "sleep 30",
            ],
            token=tok,
        )
        assert code_api == 0, err_api
        assert "Submitted #" in out_api
        new_job_id = out_api.split("Submitted #", 1)[1].split(" ", 1)[0]
        raw_job = slurm.get_job("node-3", new_job_id)
        assert raw_job is not None
        assert raw_job.command == "bash -c 'sleep 30'"
        assert shlex.split(raw_job.command) == ["bash", "-c", "sleep 30"]
    finally:
        store.close()
