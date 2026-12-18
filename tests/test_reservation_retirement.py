"""Regression tests for F2 legacy Exclusive Reservation retirement."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from labrack.adapters import lease as lease_adapter
from labrack.adapters.fake_identity import FakeIdentityVerifierAdapter
from labrack.adapters.fake_notifier import InMemoryPrivateNotifier
from labrack.adapters.fake_slurm import FakeSlurmAdapter
from labrack.adapters.fake_telemetry import FakeTelemetryAdapter
from labrack.api import create_app
from labrack.config import load_config
from labrack.models import RawGpuTelemetry, RawNodeTelemetry, RawSlurmNode
from labrack.node_agent import create_node_agent_app
from labrack.store import AdminRequestRecord, OperationalStore
from labrack.translator import translate_job_state

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
FIXED_NOW = datetime(2026, 12, 18, 6, 0, 0, tzinfo=timezone.utc)


def _mint_admin_token(client: TestClient) -> str:
    proof = FakeIdentityVerifierAdapter.make_proof(
        node_id="node-3",
        local_username="alice",
        nonce="retire-admin-nonce",
        issued_at=FIXED_NOW,
        uid=1001,
    )
    resp = client.post(
        "/api/v1/auth/tokens",
        json={
            "assertion": {
                "node_id": "node-3",
                "local_username": "alice",
                "uid": 1001,
                "issued_at": FIXED_NOW.isoformat(),
                "nonce": "retire-admin-nonce",
                "proof": proof,
                "mechanism": "so_peercred",
            },
            "scope": "cli",
            "label": "retire-admin",
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


def _build_app(tmp_path: Path):
    config = load_config(EXAMPLE_CONFIG_PATH)
    store = OperationalStore(str(tmp_path / "retire.db"), clock=lambda: FIXED_NOW)
    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(
                node_id="node-3",
                slurm_state="idle",
                cpus_total=120,
                cpus_allocated=0,
                mem_total_gb=232.0,
                mem_allocated_gb=0.0,
                gpus_total=4,
                gpus_allocated=0,
            ),
        ],
        clock=lambda: FIXED_NOW,
    )
    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-3",
                sampled_at=FIXED_NOW - timedelta(seconds=5),
                cpu_observed_pct=5.0,
                mem_observed_used_gb=12.0,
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
            )
        ]
    )
    app = create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=InMemoryPrivateNotifier(),
        store=store,
        identity_verifier=FakeIdentityVerifierAdapter(store=store, clock=lambda: FIXED_NOW),
        clock=lambda: FIXED_NOW,
        static_dir=None,
    )
    return app, store


def test_stale_clients_and_agent_reservation_routes_are_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import labrack.node_agent as node_agent_mod

    assert not hasattr(node_agent_mod, "format_reservation_time_args")
    assert not hasattr(node_agent_mod, "validate_reservation_name")

    app, store = _build_app(tmp_path)
    try:
        client = TestClient(app)
        token = _mint_admin_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        for prefix in ("/api/v1", "/api"):
            r_post = client.post(
                f"{prefix}/requests/reservations",
                headers=headers,
                json={"node_id": "node-3", "gpu_count": 1, "duration_hours": 4, "reason": "stale"},
            )
            assert r_post.status_code == 404

            r_del = client.delete(
                f"{prefix}/reservations/node-3/res-old",
                headers=headers,
            )
            assert r_del.status_code == 404

        fleet = client.get("/api/v1/fleet").json()
        node3 = next(n for n in fleet["nodes"] if n["node_id"] == "node-3")
        assert "active_reservations" not in node3
        assert "upcoming_reservations" not in node3
        assert "reservation_scope" not in node3
    finally:
        store.close()

    # Node agent reservation endpoints also return 404.
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    cfg.nodes[0].agent_token_env = "TEST_RETIRE_AGENT_TOKEN"
    monkeypatch.setenv("TEST_RETIRE_AGENT_TOKEN", "tok-retire")
    agent_app = create_node_agent_app(
        config=cfg, node_id=cfg.nodes[0].node_id, hmac_secret="test-hmac"
    )
    with TestClient(agent_app) as agent_client:
        agent_headers = {"Authorization": "Bearer tok-retire"}
        assert agent_client.post("/slurm/scontrol-reservations", headers=agent_headers, json={}).status_code == 404
        assert agent_client.post("/slurm/reservation/create", headers=agent_headers, json={}).status_code == 404
        assert agent_client.post("/slurm/reservation/delete", headers=agent_headers, json={}).status_code == 404


def test_historical_reservation_audits_and_requests_remain_readable(tmp_path: Path) -> None:
    app, store = _build_app(tmp_path)
    try:
        # Seed historical reservation audit rows and a legacy reservation request row in SQLite.
        for idx, action in enumerate(
            ("reservation_approved", "reservation_request_declined", "reservation_early_release")
        ):
            store.append_audit_log(
                audit_id=f"aud_hist_{idx}",
                actor_user_id="alice",
                action=action,
                node_id="node-3",
                target_id=f"res-node-3-hist{idx}",
                reason="Historical sprint",
                details={"gpu_count": 1},
                created_at=FIXED_NOW - timedelta(days=3 - idx),
            )
        store.create_admin_request(
            AdminRequestRecord(
                request_id="req_legacy_res_1",
                kind="reservation",
                requester_user_id="bob",
                node_id="node-3",
                job_id=None,
                requested_qos=None,
                requested_walltime_minutes=None,
                collaborators=["bob"],
                gpu_count=1,
                whole_node=False,
                start_time=None,
                end_time=None,
                duration_hours=12,
                reason="Pre-cutoff request",
                status="pending",
                reviewed_by=None,
                review_note=None,
                created_reservation_name=None,
                created_at=FIXED_NOW - timedelta(days=2),
                reviewed_at=None,
            )
        )

        client = TestClient(app)
        token = _mint_admin_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        audit = client.get("/api/v1/admin/audit", headers=headers)
        assert audit.status_code == 200
        entries = audit.json()["entries"]
        assert len(entries) == 3
        assert all(e["historical"] is True and e["kind"] == "reservation" for e in entries)

        inbox = client.get("/api/v1/admin/inbox", headers=headers)
        assert inbox.status_code == 200
        assert any(r["request_id"] == "req_legacy_res_1" and r["kind"] == "reservation" for r in inbox.json()["requests"])

        # Legacy pending reservation cannot be approved (400 retired), but can still be declined cleanly.
        app_resp = client.post("/api/v1/admin/requests/req_legacy_res_1/approve", headers=headers, json={})
        assert app_resp.status_code == 400
        assert "retired" in app_resp.json()["detail"].lower()

        dec_resp = client.post(
            "/api/v1/admin/requests/req_legacy_res_1/decline",
            headers=headers,
            json={"note": "Use Interactive Lease instead"},
        )
        assert dec_resp.status_code == 200
        assert dec_resp.json()["status"] == "declined"
    finally:
        store.close()


def test_legacy_fleet_yaml_with_reservation_keys_loads_cleanly(tmp_path: Path) -> None:
    raw = yaml.safe_load(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
    raw["policy"]["max_exclusive_reservation_days"] = 7
    raw["policy"]["unused_reservation_nudge_hours"] = 6
    for node in raw["nodes"]:
        node["reservation_scope"] = "partial_or_whole_node"
    cfg_path = tmp_path / "legacy_fleet.yaml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    loaded = load_config(cfg_path)
    assert len(loaded.nodes) == 3


def test_scheduled_lease_starts_handle_utc_local_and_immediate_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not hasattr(time, "tzset"):
        pytest.skip("requires POSIX tzset")

    captured_argvs: list[list[str]] = []

    def fake_account(_record):
        return SimpleNamespace(pw_name="alice", pw_uid=1001, pw_dir="/home/alice")

    def fake_run(argv: list[str]) -> str:
        captured_argvs.append(list(argv))
        if argv[0] == "sudo" and any("labrack-allocate" in tok for tok in argv):
            return "8801\n"
        return ""

    monkeypatch.setattr(lease_adapter, "_account", fake_account)
    monkeypatch.setattr(lease_adapter, "_run", fake_run)

    monkeypatch.setenv("TZ", "Asia/Shanghai")
    time.tzset()
    try:
        future_utc = datetime.now(timezone.utc) + timedelta(hours=3)
        future_utc = future_utc.replace(microsecond=0)
        future_shanghai = future_utc.astimezone(timezone(timedelta(hours=8)))
        expected_begin = f"--begin={int(future_shanghai.timestamp())}"

        for earliest_str in (
            future_utc.isoformat().replace("+00:00", "Z"),
            future_shanghai.isoformat(),
        ):
            captured_argvs.clear()
            record = {
                "lease_id": "lease-tz-1",
                "tag": "labrack:lease:lease-tz-1",
                "node_id": "node-3",
                "local_username": "alice",
                "partition": "main",
                "qos": "priority",
                "gpu_count": 2,
                "duration_minutes": 480,
                "normal_max": 4320,
                "jupyter": False,
                "earliest_start": earliest_str,
            }
            calls = {"n": 0}

            def fake_observe(_rec):
                calls["n"] += 1
                if calls["n"] == 1:
                    return None
                return {
                    "node_id": "node-3",
                    "lease_id": "lease-tz-1",
                    "tag": "labrack:lease:lease-tz-1",
                    "job_id": "8801",
                    "local_username": "alice",
                    "submitted_at": FIXED_NOW.isoformat(),
                    "state": "PENDING",
                    "wait_reason": "BeginTime",
                    "started_at": None,
                    "duration_minutes": 480,
                }

            monkeypatch.setattr(lease_adapter, "_observe", fake_observe)
            lease_adapter._submit(record)
            alloc_cmd = next(
                a for a in captured_argvs if any("labrack-allocate" in tok for tok in a)
            )
            assert expected_begin in alloc_cmd
            assert "--hold" in alloc_cmd
            assert "--time=120" in alloc_cmd
            update_cmd = next(
                a for a in captured_argvs if "scontrol" in a and "update" in a
            )
            assert "QOS=priority" in update_cmd
            assert "TimeLimit=480" in update_cmd
            assert any("scontrol" in a and "release" in a for a in captured_argvs)

        # Past/immediate earliest_start omits --begin so Slurm grants immediately.
        captured_argvs.clear()
        past_utc = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(microsecond=0)
        record_now = {
            "lease_id": "lease-tz-2",
            "tag": "labrack:lease:lease-tz-2",
            "node_id": "node-3",
            "local_username": "alice",
            "partition": "main",
            "qos": "dev",
            "gpu_count": 1,
            "duration_minutes": 60,
            "normal_max": 4320,
            "jupyter": False,
            "earliest_start": past_utc.isoformat(),
        }
        calls2 = {"n": 0}

        def fake_observe2(_rec):
            calls2["n"] += 1
            if calls2["n"] == 1:
                return None
            return {
                "node_id": "node-3",
                "lease_id": "lease-tz-2",
                "tag": "labrack:lease:lease-tz-2",
                "job_id": "8801",
                "local_username": "alice",
                "submitted_at": FIXED_NOW.isoformat(),
                "state": "PENDING",
                "wait_reason": "Resources",
                "started_at": None,
                "duration_minutes": 60,
            }

        monkeypatch.setattr(lease_adapter, "_observe", fake_observe2)
        lease_adapter._submit(record_now)
        alloc_cmd_now = next(
            a for a in captured_argvs if any("labrack-allocate" in tok for tok in a)
        )
        assert not any(tok.startswith("--begin=") for tok in alloc_cmd_now)
        assert "--time=60" in alloc_cmd_now
    finally:
        monkeypatch.undo()
        time.tzset()


def test_legitimate_slurm_reservation_reason_translation_preserved() -> None:
    exp = translate_job_state("PENDING", "Reservation")
    assert "Slurm reservation" in exp.headline
    assert "Exclusive Reservation" not in exp.headline
