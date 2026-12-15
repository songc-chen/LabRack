"""Unit tests for stdlib structured logging, rotation, fallback, and secret redaction."""

from __future__ import annotations

import io
import logging
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from labrack.adapters.fake_slurm import FakeSlurmAdapter
from labrack.adapters.fake_telemetry import FakeTelemetryAdapter
from labrack.adapters.ports import AdapterError
from labrack.config import load_config
from labrack.logging_setup import configure_logging
from labrack.main import run_background_tick
from labrack.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmNode,
)
from labrack.node_agent import create_node_agent_app
from labrack.schemas.jobs import JobSubmitRequest
from labrack.services.fleet import FleetService
from labrack.services.jobs import JobsService
from labrack.store import OperationalStore

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = REPO_ROOT / "config" / "fleet.example.yaml"

_FORMAT_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} (DEBUG|INFO|WARNING|ERROR|CRITICAL) labrack\S* .+"
)


def _reset_logging_to_stderr() -> None:
    configure_logging(level="INFO", log_file="", stream=io.StringIO())


def test_configure_logging_rotates_file_and_formats_records(tmp_path: Path) -> None:
    log_path = tmp_path / "logs" / "helper.log"
    stderr_buf = io.StringIO()
    try:
        configure_logging(
            level="INFO",
            log_file=log_path,
            max_bytes=256,
            backup_count=2,
            stream=stderr_buf,
        )
        child = logging.getLogger("labrack.test.rotation")
        for idx in range(12):
            child.info("operational event #%d payload=%s", idx, "x" * 40)

        # Flush and close handlers before inspecting files on Windows
        _reset_logging_to_stderr()

        assert log_path.exists()
        backup_1 = tmp_path / "logs" / "helper.log.1"
        assert backup_1.exists(), "Expected RotatingFileHandler to create .1 backup"
        assert not (tmp_path / "logs" / "helper.log.3").exists()

        combined = (
            log_path.read_text(encoding="utf-8")
            + "\n"
            + backup_1.read_text(encoding="utf-8")
        )
        non_empty = [ln for ln in combined.splitlines() if ln.strip()]
        assert non_empty
        assert all(_FORMAT_RE.match(ln) for ln in non_empty)
        assert "operational event #11" in stderr_buf.getvalue()
    finally:
        _reset_logging_to_stderr()


def test_configure_logging_degrades_gracefully_on_unwritable_path(
    tmp_path: Path,
) -> None:
    # A regular file used as a parent directory reliably raises OSError on all OSes.
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("occupied", encoding="utf-8")
    unwritable = blocker / "helper.log"
    stderr_buf = io.StringIO()
    try:
        logger = configure_logging(
            level="INFO",
            log_file=unwritable,
            stream=stderr_buf,
        )
        assert logger.name == "labrack"
        logging.getLogger("labrack.test.degrade").info("still logging to stderr")
        output = stderr_buf.getvalue()
        assert "not writable" in output
        assert "still logging to stderr" in output
    finally:
        _reset_logging_to_stderr()


def test_configure_logging_redacts_bearer_cookies_and_hmac_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hmac_secret = "super_hmac_secret_value_9911"
    agent_token = "agent_bearer_secret_7722"
    session_val = "sess_private_cookie_4455"
    monkeypatch.setenv("LABRACK_HMAC_SECRET", hmac_secret)
    monkeypatch.setenv("LABRACK_AGENT_TOKEN_NODE1", agent_token)

    log_path = tmp_path / "redacted.log"
    stderr_buf = io.StringIO()
    try:
        configure_logging(
            level="INFO",
            log_file=log_path,
            stream=stderr_buf,
        )
        child = logging.getLogger("labrack.test.redaction")
        child.warning(
            "Headers: Authorization: Bearer raw-bearer-token-xyz "
            "Cookie: labrack_session=%s hmac_secret=%s token=%s",
            session_val,
            hmac_secret,
            agent_token,
        )
        try:
            raise RuntimeError(f"leaked secret {hmac_secret} Bearer another-tok-123")
        except RuntimeError:
            child.exception("unexpected failure")

        _reset_logging_to_stderr()

        for text in (stderr_buf.getvalue(), log_path.read_text(encoding="utf-8")):
            assert hmac_secret not in text
            assert agent_token not in text
            assert session_val not in text
            assert "raw-bearer-token-xyz" not in text
            assert "another-tok-123" not in text
            assert "[REDACTED]" in text
    finally:
        _reset_logging_to_stderr()


def test_operational_logs_cover_health_transitions_jobs_ticks_and_agent_without_private_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hmac_secret = "test-hmac-secret-5566"
    agent_token = "test-agent-token-7788"
    monkeypatch.setenv("LABRACK_HMAC_SECRET", hmac_secret)
    monkeypatch.setenv("LABRACK_AGENT_TOKEN_NODE1", agent_token)

    stderr_buf = io.StringIO()
    try:
        configure_logging(level="INFO", log_file="", stream=stderr_buf)

        cfg = load_config(EXAMPLE_CONFIG)
        now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
        clock_box = {"now": now}

        slurm = FakeSlurmAdapter(
            allow_all_paths=True,
            nodes=[
                RawSlurmNode(
                    node_id="node-1",
                    slurm_state="idle",
                    cpus_total=44,
                    cpus_allocated=0,
                    mem_total_gb=400,
                    mem_allocated_gb=0,
                    gpus_total=2,
                    gpus_allocated=0,
                )
            ],
        )
        telemetry = FakeTelemetryAdapter(
            snapshots=[
                RawNodeTelemetry(
                    node_id="node-1",
                    sampled_at=now,
                    cpu_observed_pct=10.0,
                    mem_observed_used_gb=20.0,
                    mem_total_gb=400.0,
                    gpus=[
                        RawGpuTelemetry(
                            index=0,
                            model="RTX 4090",
                            compute_utilization_pct=0.0,
                            memory_controller_pct=0.0,
                            vram_used_gb=0.2,
                            vram_total_gb=24.0,
                            power_watts=22.0,
                            power_limit_watts=450.0,
                            temperature_c=35,
                        ),
                        RawGpuTelemetry(
                            index=1,
                            model="RTX 4090",
                            compute_utilization_pct=0.0,
                            memory_controller_pct=0.0,
                            vram_used_gb=0.2,
                            vram_total_gb=24.0,
                            power_watts=22.0,
                            power_limit_watts=450.0,
                            temperature_c=35,
                        ),
                    ],
                )
            ]
        )

        # 1. Fleet health transition: online -> stale -> online
        fleet = FleetService(
            cfg, slurm, telemetry, clock=lambda: clock_box["now"]
        )
        assert fleet.get_node_status("node-1").health == "online"
        # Steady-state poll should not log transition
        assert fleet.get_node_status("node-1").health == "online"
        clock_box["now"] = now + timedelta(
            seconds=cfg.policy.telemetry_staleness_seconds + 5
        )
        assert fleet.get_node_status("node-1").health == "stale"
        telemetry._snapshots["node-1"].sampled_at = clock_box["now"]
        assert fleet.get_node_status("node-1").health == "online"

        # 2. Job submit + cancel logs omit private command and work_dir
        store = OperationalStore(tmp_path / "ops.db", clock=lambda: clock_box["now"])
        jobs = JobsService(
            config=cfg,
            slurm=slurm,
            store=store,
            clock=lambda: clock_box["now"],
        )
        secret_cmd = "python train_secret.py --api-key=MY_PRIVATE_ARG_999"
        secret_dir = "/home/alice_w1/super_secret_project_dir"
        submitted = jobs.submit_job(
            "alice",
            JobSubmitRequest(
                node_id="node-1",
                qos="normal",
                gpu_count=1,
                walltime_minutes=60,
                work_dir=secret_dir,
                command=secret_cmd,
            ),
            source="cli",
        )
        jobs.cancel_job("alice", "node-1", submitted.job.job_id)
        store.close()

        # 3. Background tick logs failure and duration
        dummy_app = FastAPI()
        dummy_app.state.fairshare_service = SimpleNamespace(
            record_slice=lambda: None
        )
        dummy_app.state.nice_reconciler = SimpleNamespace(
            reconcile_all=lambda: (_ for _ in ()).throw(AdapterError("boom"))
        )
        dummy_app.state.patrol_service = SimpleNamespace(run_tick=lambda: None)
        dummy_app.state.swap_service = SimpleNamespace(
            expire_stale_swaps=lambda: 0
        )
        outcomes = run_background_tick(dummy_app)
        assert outcomes["nice_reconciler"] is False
        assert outcomes["fairshare"] is True

        # 4. Node agent logs validate_path / sbatch failures without leaking private paths or tokens
        def fake_runner(argv, stdin_text, timeout):
            if "test" in argv:
                return subprocess.CompletedProcess(
                    argv, 1, "", "sudo: a password is required"
                )
            return subprocess.CompletedProcess(
                argv, 1, "", "sbatch: error: QOSMaxSubmitJobPerUserLimit"
            )

        agent_app = create_node_agent_app(
            config=cfg,
            node_id="node-1",
            hmac_secret=hmac_secret,
            agent_token=agent_token,
            runner=fake_runner,
            username_to_uid=lambda u: 1001,
        )
        client = TestClient(agent_app)
        headers = {"Authorization": f"Bearer {agent_token}"}
        vp_resp = client.post(
            "/slurm/validate-path",
            json={"local_username": "alice_w1", "path": secret_dir},
            headers=headers,
        )
        assert vp_resp.status_code == 200
        assert vp_resp.json()["exists"] is False

        sb_resp = client.post(
            "/slurm/sbatch",
            json={
                "node_id": "node-1",
                "local_username": "alice_w1",
                "partition": "main",
                "qos": "normal",
                "gpu_count": 1,
                "walltime_limit_minutes": 60,
                "work_dir": secret_dir,
                "command": secret_cmd,
            },
            headers=headers,
        )
        assert sb_resp.status_code == 200
        assert sb_resp.json()["returncode"] == 1

        logs = stderr_buf.getvalue()
        assert "online->stale" in logs
        assert "stale->online" in logs
        assert f"Job submitted: job_id={submitted.job.job_id}" in logs
        assert f"Job cancelled: job_id={submitted.job.job_id}" in logs
        assert "Background tick step 'nice_reconciler' failed" in logs
        assert "Background tick completed with failures" in logs
        assert "Agent validate_path failed: node_id=node-1" in logs
        assert "sudo: a password is required" in logs
        assert "Agent sbatch failed: node_id=node-1" in logs
        assert "QOSMaxSubmitJobPerUserLimit" not in logs

        # Privacy & secret assertions
        assert secret_cmd not in logs
        assert "MY_PRIVATE_ARG_999" not in logs
        assert secret_dir not in logs
        assert hmac_secret not in logs
        assert agent_token not in logs
    finally:
        _reset_logging_to_stderr()
