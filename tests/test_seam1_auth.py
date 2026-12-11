"""Seam 1 black-box acceptance tests for Milestone 1 (#04 Auth, Store & FakeSlurm fixes)."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List

import pytest
from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient

from lab_helper.adapters import (
    AdapterError,
    FakeIdentityVerifierAdapter,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
)
from lab_helper.api import create_app
from lab_helper.api.deps import require_admin, require_non_agent_user, require_user
from lab_helper.config import load_config
from lab_helper.identity import IdentityResolver
from lab_helper.models import (
    OSIdentityAssertion,
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
)
from lab_helper.services.auth import AuthContext, SESSION_COOKIE_NAME
from lab_helper.store import OperationalStore

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
INITIAL_NOW = datetime(2026, 12, 10, 2, 0, 0, tzinfo=timezone.utc)
_UNAMBIGUOUS_ALPHABET = set("ABCDEFGHJKLMNPQRSTUVWXYZ23456789")


class MutableClock:
    """Deterministic controllable UTC clock for TTL and sliding-window tests."""

    def __init__(self, current: datetime = INITIAL_NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _make_baseline_adapters(clock: MutableClock):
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
                cpus=22,
                mem_gb=200,
                walltime_limit_minutes=720,
                elapsed_minutes=60,
                submitted_at=INITIAL_NOW - timedelta(hours=2),
                started_at=INITIAL_NOW - timedelta(hours=1),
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
                submitted_at=INITIAL_NOW - timedelta(minutes=30),
                priority=1500,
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
                mem_gb=58,
                walltime_limit_minutes=360,
                submitted_at=INITIAL_NOW - timedelta(minutes=15),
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
                submitted_at=INITIAL_NOW - timedelta(minutes=10),
                priority=900,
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
                start_time=INITIAL_NOW - timedelta(hours=1),
                end_time=INITIAL_NOW + timedelta(days=2),
                flags=["IGNORE_JOBS"],
                reason="Camera-ready run",
            )
        ],
        clock=clock,
    )
    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-1",
                sampled_at=INITIAL_NOW - timedelta(seconds=10),
                cpu_observed_pct=35.0,
                mem_observed_used_gb=110.0,
                mem_total_gb=451.0,
                gpus=[
                    RawGpuTelemetry(
                        index=0,
                        model="RTX 4090",
                        compute_utilization_pct=85.0,
                        vram_used_gb=18.0,
                        vram_total_gb=24.0,
                        power_watts=360.0,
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
                cpu_observed_pct=10.0,
                mem_observed_used_gb=40.0,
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
                            power_watts=34.0,
                            power_limit_watts=600.0,
                        )
                        for idx in (1, 2, 3)
                    ],
                ],
            ),
        ]
    )
    notifier = InMemoryPrivateNotifier()
    return config, slurm, telemetry, notifier


def _build_auth_harness(
    tmp_path: Path | None = None,
    *,
    cookie_secure: bool = False,
    public_base_url: str | None = None,
    static_dir: Path | None = None,
):
    clock = MutableClock()
    config, slurm, telemetry, notifier = _make_baseline_adapters(clock)
    config.policy.cookie_secure = cookie_secure
    if public_base_url is not None:
        config.notifications.public_base_url = public_base_url

    db_path = str(tmp_path / "state.db") if tmp_path is not None else None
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
        static_dir=static_dir,
    )

    # Probe endpoints to test deps.py auth/scope/admin guardrails over HTTP.
    probe = APIRouter(prefix="/_probe")

    @probe.get("/user")
    def probe_user(auth: AuthContext = Depends(require_user)):
        return {
            "user_id": auth.user.user_id,
            "scope": auth.scope,
            "auth_kind": auth.auth_kind,
            "is_admin": auth.is_admin,
        }

    @probe.get("/human")
    def probe_human(auth: AuthContext = Depends(require_non_agent_user)):
        return {"user_id": auth.user.user_id, "scope": auth.scope}

    @probe.get("/admin")
    def probe_admin(auth: AuthContext = Depends(require_admin)):
        return {"user_id": auth.user.user_id, "is_admin": auth.is_admin}

    app.include_router(probe, prefix="/api/v1")
    app.include_router(probe, prefix="/api")

    client = TestClient(app)
    return client, clock, store, verifier, slurm, config, db_path


def _make_assertion(
    *,
    node_id: str,
    local_username: str,
    issued_at: datetime,
    nonce: str,
    uid: int | None = 1001,
    mechanism: str = "so_peercred",
) -> dict:
    proof = FakeIdentityVerifierAdapter.make_proof(
        node_id=node_id,
        local_username=local_username,
        nonce=nonce,
        issued_at=issued_at,
        uid=uid,
    )
    payload: dict = {
        "node_id": node_id,
        "local_username": local_username,
        "issued_at": issued_at.isoformat(),
        "nonce": nonce,
        "proof": proof,
        "mechanism": mechanism,
    }
    if uid is not None:
        payload["uid"] = uid
    return payload


def _parse_set_cookie_headers(response) -> List[str]:
    return response.headers.get_list("set-cookie")


# ---------------------------------------------------------------------------
# 1. Unauthenticated read-only endpoints & /auth/me anonymous state
# ---------------------------------------------------------------------------


def test_unauthenticated_read_only_endpoints_and_auth_me_remain_open(tmp_path):
    client, _, store, _, _, _, _ = _build_auth_harness(tmp_path)
    try:
        for path in (
            "/api/v1/health",
            "/api/v1/fleet",
            "/api/v1/nodes/node-1",
            "/api/v1/queue",
            "/api/v1/jobs/node-1/101",
            "/api/v1/onboarding",
        ):
            resp = client.get(path)
            assert resp.status_code == 200, path

        me = client.get("/api/v1/auth/me")
        assert me.status_code == 200
        assert me.json() == {
            "authenticated": False,
            "user": None,
            "is_admin": False,
            "auth_kind": None,
            "scope": None,
        }
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. #bind=<CODE> pairing mint, single-use exchange, TTL, cookies & 90d rolling expiry
# ---------------------------------------------------------------------------


def test_pairing_mint_exchange_single_use_and_replay_rejection(tmp_path):
    client, clock, store, _, _, _, _ = _build_auth_harness(
        tmp_path, public_base_url="https://gpu.lab.internal/"
    )
    try:
        mint_resp = client.post(
            "/api/v1/auth/pair/mint",
            json=_make_assertion(
                node_id="node-1",
                local_username="alice_w1",
                issued_at=clock.current,
                nonce="nonce-mint-1",
            ),
        )
        assert mint_resp.status_code == 200
        minted = mint_resp.json()
        code = minted["pairing_code"]
        assert len(code) == 8
        assert set(code).issubset(_UNAMBIGUOUS_ALPHABET)
        assert minted["pairing_url"] == f"https://gpu.lab.internal/#bind={code}"
        assert minted["user"] == {
            "user_id": "alice",
            "display_name": "Alice",
            "is_mapped": True,
        }
        expires_at = datetime.fromisoformat(minted["expires_at"])
        assert expires_at == clock.current + timedelta(minutes=5)

        # Exchange once using formatted lowercase/hyphenated code to verify normalization.
        formatted_code = f"{code[:4].lower()}-{code[4:].lower()}"
        ex_resp = client.post(
            "/api/v1/auth/pair/exchange",
            json={"code": formatted_code, "label": "Workstation Laptop"},
        )
        assert ex_resp.status_code == 200
        ex_body = ex_resp.json()
        assert ex_body["authenticated"] is True
        assert ex_body["user"]["user_id"] == "alice"
        assert ex_body["is_admin"] is True
        assert ex_body["token_id"].startswith("tok_")
        assert datetime.fromisoformat(ex_body["expires_at"]) == clock.current + timedelta(
            days=90
        )

        # Immediate replay of the same pairing code must fail.
        replay_resp = client.post(
            "/api/v1/auth/pair/exchange",
            json={"code": code, "label": "Attacker Replay"},
        )
        assert replay_resp.status_code in (400, 401)

        # Unknown pairing code also fails.
        unknown_resp = client.post(
            "/api/v1/auth/pair/exchange",
            json={"code": "ZZZZ9999", "label": "Invalid"},
        )
        assert unknown_resp.status_code in (400, 401)
    finally:
        store.close()


def test_pairing_code_five_minute_ttl_expiry(tmp_path):
    client, clock, store, _, _, _, _ = _build_auth_harness(tmp_path)
    try:
        # Mint first code and test exact boundary (5 minutes elapsed -> expired).
        r1 = client.post(
            "/api/v1/auth/pair/mint",
            json=_make_assertion(
                node_id="node-1",
                local_username="alice_w1",
                issued_at=clock.current,
                nonce="nonce-ttl-1",
            ),
        )
        assert r1.status_code == 200
        code1 = r1.json()["pairing_code"]

        clock.advance(minutes=4, seconds=59)
        ok_resp = client.post("/api/v1/auth/pair/exchange", json={"code": code1})
        assert ok_resp.status_code == 200

        # Mint second code and advance past the 5-minute TTL.
        r2 = client.post(
            "/api/v1/auth/pair/mint",
            json=_make_assertion(
                node_id="node-1",
                local_username="alice_w1",
                issued_at=clock.current,
                nonce="nonce-ttl-2",
            ),
        )
        assert r2.status_code == 200
        code2 = r2.json()["pairing_code"]

        clock.advance(minutes=5)
        expired_resp = client.post("/api/v1/auth/pair/exchange", json={"code": code2})
        assert expired_resp.status_code in (400, 401)
    finally:
        store.close()


@pytest.mark.parametrize("cookie_secure", [False, True])
def test_pairing_cookie_security_attributes(tmp_path, cookie_secure):
    client, clock, store, _, _, _, _ = _build_auth_harness(
        tmp_path, cookie_secure=cookie_secure
    )
    try:
        mint = client.post(
            "/api/v1/auth/pair/mint",
            json=_make_assertion(
                node_id="node-3",
                local_username="bob",
                issued_at=clock.current,
                nonce="nonce-cookie-1",
            ),
        )
        assert mint.status_code == 200
        ex = client.post(
            "/api/v1/auth/pair/exchange",
            json={"code": mint.json()["pairing_code"], "label": "Bob Browser"},
        )
        assert ex.status_code == 200

        set_cookies = _parse_set_cookie_headers(ex)
        assert len(set_cookies) == 1
        header = set_cookies[0]
        lower_parts = [part.strip().lower() for part in header.split(";")]
        assert lower_parts[0].startswith(f"{SESSION_COOKIE_NAME}=")
        assert "httponly" in lower_parts
        assert "samesite=lax" in lower_parts
        assert "path=/" in lower_parts
        assert f"max-age={90 * 86400}" in lower_parts
        if cookie_secure:
            assert "secure" in lower_parts
        else:
            assert "secure" not in lower_parts
    finally:
        store.close()


def test_session_90_day_rolling_inactivity_and_expiration(tmp_path):
    client, clock, store, _, _, _, _ = _build_auth_harness(tmp_path)
    try:
        mint = client.post(
            "/api/v1/auth/pair/mint",
            json=_make_assertion(
                node_id="node-3",
                local_username="bob",
                issued_at=clock.current,
                nonce="nonce-rolling-1",
            ),
        )
        ex = client.post(
            "/api/v1/auth/pair/exchange",
            json={"code": mint.json()["pairing_code"], "label": "Bob Rolling"},
        )
        assert ex.status_code == 200
        token_id = ex.json()["token_id"]

        # Active at day 60 -> extends inactivity window by another 90 days.
        clock.advance(days=60)
        me_60 = client.get("/api/v1/auth/me")
        assert me_60.status_code == 200
        assert me_60.json()["authenticated"] is True
        assert me_60.json()["user"]["user_id"] == "bob"

        # Active at day 120 (60 days after day-60 touch, >90 days since initial mint) -> still valid!
        clock.advance(days=60)
        me_120 = client.get("/api/v1/auth/me")
        assert me_120.status_code == 200
        assert me_120.json()["authenticated"] is True

        sessions = client.get("/api/v1/auth/sessions").json()["tokens"]
        matching = [t for t in sessions if t["token_id"] == token_id]
        assert len(matching) == 1
        assert datetime.fromisoformat(matching[0]["expires_at"]) == (
            clock.current + timedelta(days=90)
        )

        # Idle for >90 days -> session must expire.
        clock.advance(days=90, seconds=1)
        me_expired = client.get("/api/v1/auth/me")
        assert me_expired.status_code == 200
        assert me_expired.json()["authenticated"] is False
        assert client.get("/api/v1/_probe/user").status_code == 401
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. SHA-256 non-plaintext SQLite persistence check
# ---------------------------------------------------------------------------


def test_sqlite_persists_only_sha256_hashes_never_plaintext_secrets(tmp_path):
    client, clock, store, _, _, _, db_path = _build_auth_harness(tmp_path)
    assert db_path is not None
    try:
        mint = client.post(
            "/api/v1/auth/pair/mint",
            json=_make_assertion(
                node_id="node-1",
                local_username="alice_w1",
                issued_at=clock.current,
                nonce="nonce-hash-1",
            ),
        )
        pairing_code = mint.json()["pairing_code"]

        ex = client.post(
            "/api/v1/auth/pair/exchange",
            json={"code": pairing_code, "label": "Browser Hash Check"},
        )
        assert ex.status_code == 200
        session_cookie = client.cookies.get(SESSION_COOKIE_NAME)
        assert session_cookie

        cli_tok_resp = client.post(
            "/api/v1/auth/tokens",
            json={"scope": "cli", "label": "CLI Hash Check"},
        )
        assert cli_tok_resp.status_code == 200
        cli_token = cli_tok_resp.json()["token"]

        agent_tok_resp = client.post(
            "/api/v1/auth/tokens",
            json={"scope": "agent", "label": "Agent Hash Check"},
        )
        assert agent_tok_resp.status_code == 200
        agent_token = agent_tok_resp.json()["token"]

        secrets_plaintext = [pairing_code, session_cookie, cli_token, agent_token]

        # Open an independent sqlite3 connection to inspect actual persisted rows.
        conn = sqlite3.connect(db_path)
        try:
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
            dumped_values: List[str] = []
            for table in tables:
                rows = conn.execute(f"SELECT * FROM {table}").fetchall()  # noqa: S608
                for row in rows:
                    for cell in row:
                        if cell is not None:
                            dumped_values.append(str(cell))

            full_dump = "\n".join(dumped_values)
            for secret in secrets_plaintext:
                assert secret not in full_dump

            code_hashes = {
                r[0]
                for r in conn.execute("SELECT code_hash FROM pairing_codes").fetchall()
            }
            assert hashlib.sha256(pairing_code.encode("utf-8")).hexdigest() in code_hashes

            token_hashes = {
                r[0] for r in conn.execute("SELECT token_hash FROM auth_tokens").fetchall()
            }
            for tok in (session_cookie, cli_token, agent_token):
                assert hashlib.sha256(tok.encode("utf-8")).hexdigest() in token_hashes
        finally:
            conn.close()
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. OSIdentityAssertion security invariants
# ---------------------------------------------------------------------------


def test_os_identity_assertion_security_checks(tmp_path):
    client, clock, store, verifier, _, _, _ = _build_auth_harness(tmp_path)
    try:
        # 1. Tampered proof rejected (401).
        tampered = _make_assertion(
            node_id="node-1",
            local_username="alice_w1",
            issued_at=clock.current,
            nonce="nonce-tamper",
        )
        tampered["proof"] = tampered["proof"][:-4] + "XXXX"
        assert client.post("/api/v1/auth/pair/mint", json=tampered).status_code == 401

        # 2. Expired (>60s in past) and future-skewed (>60s ahead) assertions rejected (401).
        for delta_seconds in (-61, 61):
            skewed = _make_assertion(
                node_id="node-1",
                local_username="alice_w1",
                issued_at=clock.current + timedelta(seconds=delta_seconds),
                nonce=f"nonce-skew-{delta_seconds}",
            )
            assert client.post("/api/v1/auth/pair/mint", json=skewed).status_code == 401

        # Boundary: exact 60s skew still accepted.
        boundary_ok = _make_assertion(
            node_id="node-1",
            local_username="alice_w1",
            issued_at=clock.current - timedelta(seconds=60),
            nonce="nonce-skew-60-ok",
        )
        assert client.post("/api/v1/auth/pair/mint", json=boundary_ok).status_code == 200

        # 3. Privileged/system UIDs (uid == 0 and uid < 1000) rejected (401).
        for bad_uid in (0, 500, 999):
            bad_uid_payload = _make_assertion(
                node_id="node-1",
                local_username="alice_w1",
                issued_at=clock.current,
                nonce=f"nonce-uid-{bad_uid}",
                uid=bad_uid,
            )
            assert (
                client.post("/api/v1/auth/pair/mint", json=bad_uid_payload).status_code
                == 401
            )

        # Boundary: uid == 1000 accepted.
        ok_uid = _make_assertion(
            node_id="node-1",
            local_username="alice_w1",
            issued_at=clock.current,
            nonce="nonce-uid-1000-ok",
            uid=1000,
        )
        assert client.post("/api/v1/auth/pair/mint", json=ok_uid).status_code == 200

        # 4. Naive timestamp (no tzinfo) rejected.
        naive_dt = clock.current.replace(tzinfo=None)
        naive_payload = {
            "node_id": "node-1",
            "local_username": "alice_w1",
            "uid": 1001,
            "issued_at": naive_dt.isoformat(),
            "nonce": "nonce-naive",
            "proof": FakeIdentityVerifierAdapter.make_proof(
                node_id="node-1",
                local_username="alice_w1",
                nonce="nonce-naive",
                issued_at=clock.current,
            ),
            "mechanism": "fake",
        }
        assert client.post("/api/v1/auth/pair/mint", json=naive_payload).status_code == 401

        # 5. Replay of (node_id, nonce) rejected on both /pair/mint and /tokens.
        shared_nonce = "nonce-replay-shared"
        first = _make_assertion(
            node_id="node-1",
            local_username="alice_w1",
            issued_at=clock.current,
            nonce=shared_nonce,
        )
        assert client.post("/api/v1/auth/pair/mint", json=first).status_code == 200
        assert client.post("/api/v1/auth/pair/mint", json=first).status_code == 401
        assert (
            client.post(
                "/api/v1/auth/tokens",
                json={"scope": "cli", "label": "Replay", "assertion": first},
            ).status_code
            == 401
        )

        # Same nonce on a *different* node_id (node-2) is independent and succeeds.
        diff_node = _make_assertion(
            node_id="node-2",
            local_username="alicex",
            issued_at=clock.current,
            nonce=shared_nonce,
        )
        assert client.post("/api/v1/auth/pair/mint", json=diff_node).status_code == 200

        # 6. Registered proof tied to specific (node_id, local_username) rejects mismatch.
        reg_proof = "registered-proof-bob-node1"
        verifier.register_proof(reg_proof, "node-1", "bob")
        mismatch = {
            "node_id": "node-1",
            "local_username": "alice_w1",
            "uid": 1001,
            "issued_at": clock.current.isoformat(),
            "nonce": "nonce-reg-mismatch",
            "proof": reg_proof,
            "mechanism": "munge",
        }
        assert client.post("/api/v1/auth/pair/mint", json=mismatch).status_code == 401

        # Direct adapter sanity: OSIdentityAssertion model validates cleanly.
        OSIdentityAssertion.model_validate(diff_node)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 5. Strict allowlist pairing vs public read-only unmapped resolution
# ---------------------------------------------------------------------------


def test_strict_allowlist_pairing_and_token_mint_rejects_unmapped_users(tmp_path):
    client, clock, store, _, _, config, _ = _build_auth_harness(tmp_path)
    try:
        # Unconfigured local user (guest_unmapped on node-3) -> 403 on /pair/mint & /tokens.
        guest_mint = _make_assertion(
            node_id="node-3",
            local_username="guest_unmapped",
            issued_at=clock.current,
            nonce="nonce-guest-1",
        )
        assert client.post("/api/v1/auth/pair/mint", json=guest_mint).status_code == 403

        guest_tok = _make_assertion(
            node_id="node-3",
            local_username="guest_unmapped",
            issued_at=clock.current,
            nonce="nonce-guest-2",
        )
        assert (
            client.post(
                "/api/v1/auth/tokens",
                json={"scope": "cli", "label": "Unmapped", "assertion": guest_tok},
            ).status_code
            == 403
        )

        # Wrong-node username ("alice" is only mapped on node-3; on node-2 Alice is "alicex") -> 403.
        wrong_node_mint = _make_assertion(
            node_id="node-2",
            local_username="alice",
            issued_at=clock.current,
            nonce="nonce-wrong-node-1",
        )
        assert (
            client.post("/api/v1/auth/pair/mint", json=wrong_node_mint).status_code
            == 403
        )

        # IdentityResolver.resolve() and public read-only endpoints still expose local:<node>:<user>.
        resolver = IdentityResolver(config.users)
        resolved = resolver.resolve("node-3", "guest_unmapped")
        assert resolved.user_id == "local:node-3:guest_unmapped"
        assert resolved.is_mapped is False

        public_job = client.get("/api/v1/jobs/node-3/304")
        assert public_job.status_code == 200
        assert public_job.json()["job"]["owner"] == {
            "user_id": "local:node-3:guest_unmapped",
            "display_name": "guest_unmapped",
            "is_mapped": False,
        }
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 6. Bearer tokens (cli vs agent), listing, scoping, revocation & logout
# ---------------------------------------------------------------------------


def test_bearer_tokens_scoping_listing_revocation_and_logout(tmp_path):
    client, clock, store, _, _, _, _ = _build_auth_harness(tmp_path)
    try:
        # Mint CLI token directly via OSIdentityAssertion (admin Alice).
        cli_resp = client.post(
            "/api/v1/auth/tokens",
            json={
                "scope": "cli",
                "label": "Alice Laptop CLI",
                "assertion": _make_assertion(
                    node_id="node-1",
                    local_username="alice_w1",
                    issued_at=clock.current,
                    nonce="nonce-alice-cli",
                ),
            },
        )
        assert cli_resp.status_code == 200
        cli_data = cli_resp.json()
        cli_token = cli_data["token"]
        cli_token_id = cli_data["token_id"]
        assert cli_token.startswith("lab_cli_")
        assert cli_data["scope"] == "cli"
        assert cli_data["user"]["user_id"] == "alice"

        # Mint Agent token using the CLI Bearer token.
        agent_resp = client.post(
            "/api/v1/auth/tokens",
            headers={"Authorization": f"Bearer {cli_token}"},
            json={"scope": "agent", "label": "Alice Coding Agent"},
        )
        assert agent_resp.status_code == 200
        agent_data = agent_resp.json()
        agent_token = agent_data["token"]
        agent_token_id = agent_data["token_id"]
        assert agent_token.startswith("lab_agt_")
        assert agent_data["scope"] == "agent"

        # /auth/me reports exact auth_kind and scope for CLI vs Agent tokens.
        me_cli = client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {cli_token}"}
        )
        assert me_cli.json() == {
            "authenticated": True,
            "user": {"user_id": "alice", "display_name": "Alice", "is_mapped": True},
            "is_admin": True,
            "auth_kind": "bearer",
            "scope": "cli",
        }
        me_agent = client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {agent_token}"}
        )
        assert me_agent.json()["auth_kind"] == "bearer"
        assert me_agent.json()["scope"] == "agent"

        # Agent token allowed on require_user, REJECTED (403) on human-only / admin / token-mgmt endpoints.
        assert (
            client.get(
                "/api/v1/_probe/user",
                headers={"Authorization": f"Bearer {agent_token}"},
            ).status_code
            == 200
        )
        for forbidden_path in (
            "/api/v1/_probe/human",
            "/api/v1/_probe/admin",
            "/api/v1/auth/sessions",
            "/api/v1/auth/tokens",
        ):
            assert (
                client.get(
                    forbidden_path,
                    headers={"Authorization": f"Bearer {agent_token}"},
                ).status_code
                == 403
            )
        assert (
            client.post(
                "/api/v1/auth/tokens",
                headers={"Authorization": f"Bearer {agent_token}"},
                json={"scope": "cli", "label": "Privilege Escalation"},
            ).status_code
            == 403
        )
        assert (
            client.delete(
                f"/api/v1/auth/tokens/{cli_token_id}",
                headers={"Authorization": f"Bearer {agent_token}"},
            ).status_code
            == 403
        )

        # CLI token for Alice (admin) passes human & admin checks.
        assert (
            client.get(
                "/api/v1/_probe/human",
                headers={"Authorization": f"Bearer {cli_token}"},
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/v1/_probe/admin",
                headers={"Authorization": f"Bearer {cli_token}"},
            ).status_code
            == 200
        )

        # Listing endpoint never reveals plaintext tokens or hashes.
        list_resp = client.get(
            "/api/v1/auth/tokens",
            headers={"Authorization": f"Bearer {cli_token}"},
        )
        assert list_resp.status_code == 200
        assert cli_token not in list_resp.text
        assert agent_token not in list_resp.text
        assert "token_hash" not in list_resp.text
        items = {item["token_id"]: item for item in list_resp.json()["tokens"]}
        assert set(items.keys()) == {cli_token_id, agent_token_id}
        assert items[cli_token_id]["is_current"] is True
        assert items[agent_token_id]["is_current"] is False
        assert items[cli_token_id]["revoked_at"] is None

        # Non-admin Bob mints a CLI token: cannot access admin endpoint, cannot revoke Alice's token.
        bob_cli_resp = client.post(
            "/api/v1/auth/tokens",
            json={
                "scope": "cli",
                "label": "Bob CLI",
                "assertion": _make_assertion(
                    node_id="node-3",
                    local_username="bob",
                    issued_at=clock.current,
                    nonce="nonce-bob-cli",
                ),
            },
        )
        assert bob_cli_resp.status_code == 200
        bob_token = bob_cli_resp.json()["token"]
        assert (
            client.get(
                "/api/v1/_probe/human",
                headers={"Authorization": f"Bearer {bob_token}"},
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/v1/_probe/admin",
                headers={"Authorization": f"Bearer {bob_token}"},
            ).status_code
            == 403
        )

        # Cross-user revocation must return 403 and leave Alice's token active.
        cross_del = client.delete(
            f"/api/v1/auth/tokens/{agent_token_id}",
            headers={"Authorization": f"Bearer {bob_token}"},
        )
        assert cross_del.status_code == 403
        assert (
            client.get(
                "/api/v1/_probe/user",
                headers={"Authorization": f"Bearer {agent_token}"},
            ).status_code
            == 200
        )

        # Cross-user OSIdentityAssertion mismatch when caller is authenticated as Bob -> 403.
        mismatch_mint = client.post(
            "/api/v1/auth/tokens",
            headers={"Authorization": f"Bearer {bob_token}"},
            json={
                "scope": "cli",
                "label": "Cross User",
                "assertion": _make_assertion(
                    node_id="node-1",
                    local_username="alice_w1",
                    issued_at=clock.current,
                    nonce="nonce-cross-user-assert",
                ),
            },
        )
        assert mismatch_mint.status_code == 403

        # Revoking non-existent token returns 404.
        assert (
            client.delete(
                "/api/v1/auth/tokens/tok_does_not_exist",
                headers={"Authorization": f"Bearer {cli_token}"},
            ).status_code
            == 404
        )

        # Alice revokes her agent token -> immediately invalidates access.
        del_resp = client.delete(
            f"/api/v1/auth/tokens/{agent_token_id}",
            headers={"Authorization": f"Bearer {cli_token}"},
        )
        assert del_resp.status_code == 200
        assert del_resp.json() == {"revoked": True, "token_id": agent_token_id}
        assert (
            client.get(
                "/api/v1/_probe/user",
                headers={"Authorization": f"Bearer {agent_token}"},
            ).status_code
            == 401
        )
        assert (
            client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {agent_token}"},
            ).json()["authenticated"]
            is False
        )

        # Revoked status reflected in listing.
        updated_items = {
            item["token_id"]: item
            for item in client.get(
                "/api/v1/auth/sessions",
                headers={"Authorization": f"Bearer {cli_token}"},
            ).json()["tokens"]
        }
        assert updated_items[agent_token_id]["revoked_at"] is not None

        # Browser session cookie + logout revokes session immediately.
        mint_web = client.post(
            "/api/v1/auth/pair/mint",
            json=_make_assertion(
                node_id="node-1",
                local_username="alice_w1",
                issued_at=clock.current,
                nonce="nonce-web-logout",
            ),
        )
        ex_web = client.post(
            "/api/v1/auth/pair/exchange",
            json={"code": mint_web.json()["pairing_code"], "label": "Web Logout"},
        )
        assert ex_web.status_code == 200
        captured_cookie = client.cookies.get(SESSION_COOKIE_NAME)
        assert captured_cookie
        assert client.get("/api/v1/auth/me").json()["authenticated"] is True

        logout_resp = client.post("/api/v1/auth/logout")
        assert logout_resp.status_code == 200
        assert logout_resp.json() == {"ok": True}
        assert client.get("/api/v1/auth/me").json()["authenticated"] is False
        # Even if client manually replays the old cookie value, server has revoked it.
        assert (
            client.get(
                "/api/v1/_probe/user",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={captured_cookie}"},
            ).status_code
            == 401
        )

        # Malformed Authorization headers return 401 on protected routes.
        assert (
            client.get(
                "/api/v1/_probe/user", headers={"Authorization": "Basic abc"}
            ).status_code
            == 401
        )
        assert (
            client.get(
                "/api/v1/_probe/user", headers={"Authorization": "Bearer   "}
            ).status_code
            == 401
        )
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 7. Dual route parity (/api/v1/auth/* and /api/auth/*) + SPA ordering
# ---------------------------------------------------------------------------


def test_dual_route_parity_with_static_spa_catchall(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")

    client, clock, store, _, _, _, _ = _build_auth_harness(
        tmp_path, static_dir=dist
    )
    try:
        # Anonymous /auth/me matches across /api/v1 and /api.
        assert client.get("/api/v1/auth/me").json() == client.get("/api/auth/me").json()

        # Mint via /api/auth/pair/mint, exchange via /api/auth/pair/exchange.
        mint = client.post(
            "/api/auth/pair/mint",
            json=_make_assertion(
                node_id="node-1",
                local_username="alice_w1",
                issued_at=clock.current,
                nonce="nonce-parity-1",
            ),
        )
        assert mint.status_code == 200
        ex = client.post(
            "/api/auth/pair/exchange",
            json={"code": mint.json()["pairing_code"], "label": "Parity Web"},
        )
        assert ex.status_code == 200

        assert (
            client.get("/api/v1/auth/me").json() == client.get("/api/auth/me").json()
        )
        assert (
            client.get("/api/v1/auth/sessions").json()
            == client.get("/api/auth/sessions").json()
        )
        assert (
            client.get("/api/v1/auth/tokens").json()
            == client.get("/api/auth/tokens").json()
        )

        # Mint via /api/auth/tokens, list & revoke via /api/auth/sessions/{id}.
        tok = client.post(
            "/api/auth/tokens",
            json={"scope": "cli", "label": "Parity CLI"},
        )
        assert tok.status_code == 200
        tok_id = tok.json()["token_id"]

        rev = client.delete(f"/api/auth/sessions/{tok_id}")
        assert rev.status_code == 200
        assert rev.json() == {"revoked": True, "token_id": tok_id}

        logout = client.post("/api/auth/logout")
        assert logout.status_code == 200
        assert client.get("/api/v1/auth/me").json()["authenticated"] is False
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 8. FakeSlurmAdapter Milestone 1 Seam 1 fixes
# ---------------------------------------------------------------------------


def test_fake_slurm_update_job_nice_reorders_pending_jobs_with_different_base_priorities(
    tmp_path,
):
    client, _, store, _, slurm, _, _ = _build_auth_harness(tmp_path)
    try:
        # Initially on node-3: 302 (priority=1500) -> 303 (priority=1200) -> 304 (priority=900).
        initial_queue = [j["job_id"] for j in client.get("/api/v1/nodes/node-3").json()["queue"]]
        assert initial_queue == ["302", "303", "304"]

        # Lower 302 via nice=+500 -> priority becomes max(1, 1500 - 500) = 1000 < 1200 (303).
        slurm.update_job_nice("node-3", "302", 500)
        reordered = [j["job_id"] for j in client.get("/api/v1/nodes/node-3").json()["queue"]]
        assert reordered == ["303", "302", "304"]
        assert client.get("/api/v1/jobs/node-3/302").json()["raw_slurm"]["priority"] == 1000

        # Negative nice=-100 boosts 302 back to 1500 - (-100) = 1600, restoring first place.
        slurm.update_job_nice("node-3", "302", -100)
        restored = [j["job_id"] for j in client.get("/api/v1/nodes/node-3").json()["queue"]]
        assert restored == ["302", "303", "304"]
        assert client.get("/api/v1/jobs/node-3/302").json()["raw_slurm"]["priority"] == 1600
    finally:
        store.close()


def test_fake_slurm_update_job_qos_long_preserves_1000_tier_and_priority_adds_4000(
    tmp_path,
):
    client, _, store, _, slurm, _, _ = _build_auth_harness(tmp_path)
    try:
        # Add a normal job with default priority=1000 and nice=150 -> base=1150, effective=1000?
        # Use explicit normal job at priority=1000, nice=0 and a second job with priority=900, nice=100.
        slurm.add_job(
            RawSlurmJob(
                job_id="305",
                node_id="node-3",
                local_username="bob",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=1,
                cpus=30,
                mem_gb=58,
                walltime_limit_minutes=720,
                submitted_at=INITIAL_NOW - timedelta(minutes=5),
                nice=100,
                priority=900,
            )
        )

        # normal -> long keeps Priority=1000 tier (+0 delta) while preserving nice=100 -> priority=900.
        slurm.update_job_qos("node-3", "305", "long")
        job_long = slurm.get_job("node-3", "305")
        assert job_long is not None
        assert job_long.qos == "long"
        assert job_long.priority == 900
        assert job_long.nice == 100

        # long -> priority adds +4000 (1000 -> 5000 tier), preserving nice=100 -> 4900.
        slurm.update_job_qos("node-3", "305", "priority")
        job_prio = slurm.get_job("node-3", "305")
        assert job_prio is not None
        assert job_prio.qos == "priority"
        assert job_prio.priority == 4900
        assert job_prio.nice == 100

        # Invalid QOS rejected.
        with pytest.raises(AdapterError):
            slurm.update_job_qos("node-3", "305", "ultra")
    finally:
        store.close()


def test_fake_slurm_create_reservation_deterministic_non_overlapping_indices_and_overbooking(
    tmp_path,
):
    client, _, store, _, slurm, _, _ = _build_auth_harness(tmp_path)
    try:
        # On node-3 (4 GPUs): GPU 0 is busy (job 301), GPU 2 is already reserved ("deadline-sprint").
        # Create a 1-GPU partial reservation with empty gpu_indices -> must pick idle unreserved GPU [1].
        res1 = slurm.create_reservation(
            RawSlurmReservation(
                reservation_name="sprint-2",
                node_id="node-3",
                local_usernames=["carol_c"],
                gpu_count=1,
                gpu_indices=[],
                whole_node=False,
                start_time=INITIAL_NOW - timedelta(minutes=10),
                end_time=INITIAL_NOW + timedelta(hours=6),
                reason="Eval sweep",
            )
        )
        assert res1.gpu_indices == [1]

        # Next 1-GPU reservation picks remaining unreserved GPU [3] (or [0], non-overlapping with {1, 2}).
        # Since 0 is busy and 3 is idle, idle_first picks [3].
        res2 = slurm.create_reservation(
            RawSlurmReservation(
                reservation_name="sprint-3",
                node_id="node-3",
                local_usernames=["alice"],
                gpu_count=1,
                gpu_indices=[],
                whole_node=False,
                start_time=INITIAL_NOW - timedelta(minutes=10),
                end_time=INITIAL_NOW + timedelta(hours=6),
                reason="Ablation",
            )
        )
        assert res2.gpu_indices == [3]

        # Only 1 unreserved GPU (index 0) remains; requesting 2 GPUs must reject overbooking.
        with pytest.raises(AdapterError):
            slurm.create_reservation(
                RawSlurmReservation(
                    reservation_name="overbook-fail",
                    node_id="node-3",
                    local_usernames=["bob"],
                    gpu_count=2,
                    gpu_indices=[],
                    whole_node=False,
                    start_time=INITIAL_NOW,
                    end_time=INITIAL_NOW + timedelta(hours=4),
                    reason="Should fail",
                )
            )

        # FleetService renders all deterministic partial reservations without degrading node-3 to unknown.
        node3 = client.get("/api/v1/nodes/node-3").json()
        assert node3["health"] == "online"
        assert node3["reserved_gpu_count"] == 3
        assert node3["free_gpu_count"] == 0
        assert node3["unavailable_gpu_count"] == 0
        assert all(g["state"] != "unknown" for g in node3["gpus"])
    finally:
        store.close()
