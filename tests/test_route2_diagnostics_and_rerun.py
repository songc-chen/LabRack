"""Unit and Seam-1 tests for Route-2 array dedup, validate_path 400/503 layering,
context-aware Resources/CPU-only translations, completing node mapping, and rerun overrides.
"""

from __future__ import annotations

import logging
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx
import pytest
from fastapi.testclient import TestClient

from labrack.adapters import (
    AdapterError,
    FakeIdentityVerifierAdapter,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
    NodePrivilegeError,
    Route2SlurmAdapter,
)
from labrack.adapters.slurm_route2 import NODE_AGENT_PRIVILEGE_ERROR_MSG
from labrack.api import create_app
from labrack.config import load_config
from labrack.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
)
from labrack.node_agent import create_node_agent_app
from labrack.store import OperationalStore
from labrack.translator import translate_job_state

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
INITIAL_NOW = datetime(2026, 12, 11, 8, 0, 0, tzinfo=timezone.utc)


def _make_clock(now: datetime = INITIAL_NOW):
    return lambda: now


def _make_assertion(
    *,
    node_id: str,
    local_username: str,
    issued_at: datetime,
    nonce: str,
    uid: int = 1001,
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
        "mechanism": "so_peercred",
    }


def _mint_web_client(
    app,
    *,
    node_id: str,
    local_username: str,
    nonce: str,
    now: datetime = INITIAL_NOW,
) -> TestClient:
    client = TestClient(app)
    mint = client.post(
        "/api/v1/auth/pair/mint",
        json=_make_assertion(
            node_id=node_id,
            local_username=local_username,
            issued_at=now,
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


# ---------------------------------------------------------------------------
# 1. Slurm Job Array deduplication in Route2SlurmAdapter
# ---------------------------------------------------------------------------


def test_route2_job_array_deduplicates_squeue_and_scontrol_without_double_counting() -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)

    squeue_out = "\n".join(
        [
            "44_1|bob_lab|main|normal|RUNNING|None|18|320G|04:00:00|00:10:00|2026-12-11T07:45:00|2026-12-11T07:50:00|0|1000|(null)",
            "44_2|bob_lab|main|normal|RUNNING|None|18|320G|04:00:00|00:10:00|2026-12-11T07:45:00|2026-12-11T07:50:00|0|1000|(null)",
            "44_3|bob_lab|main|normal|RUNNING|None|18|320G|04:00:00|00:10:00|2026-12-11T07:45:00|2026-12-11T07:50:00|0|1000|(null)",
            "44_[4-5%2]|bob_lab|main|normal|PENDING|Resources|18|320G|04:00:00|00:00:00|2026-12-11T07:45:00|N/A|0|1000|(null)",
        ]
    )
    scontrol_out = "\n".join(
        [
            "JobId=44 ArrayJobId=44 ArrayTaskId=1 UserId=bob_lab(1002) Partition=main QOS=normal JobState=RUNNING Reason=None NumCPUs=18 AllocTRES=cpu=18,mem=320G,gres/gpu=1 GRES_IDX=gpu:rtx6000ada:1(IDX:0) CPU_IDs=0-17 SubmitTime=2026-12-11T07:45:00 StartTime=2026-12-11T07:50:00 TimeLimit=04:00:00 RunTime=00:10:00 Nice=0 Priority=1000 WorkDir=/home/bob_lab/work",
            "JobId=45 ArrayJobId=44 ArrayTaskId=2 UserId=bob_lab(1002) Partition=main QOS=normal JobState=RUNNING Reason=None NumCPUs=18 AllocTRES=cpu=18,mem=320G,gres/gpu=1 GRES_IDX=gpu:rtx6000ada:1(IDX:1) CPU_IDs=18-35 SubmitTime=2026-12-11T07:45:00 StartTime=2026-12-11T07:50:00 TimeLimit=04:00:00 RunTime=00:10:00 Nice=0 Priority=1000 WorkDir=/home/bob_lab/work",
            "JobId=46 ArrayJobId=44 ArrayTaskId=3 UserId=bob_lab(1002) Partition=main QOS=normal JobState=RUNNING Reason=None NumCPUs=18 AllocTRES=cpu=18,mem=320G,gres/gpu=1 GRES_IDX=gpu:rtx6000ada:1(IDX:2) CPU_IDs=36-53 SubmitTime=2026-12-11T07:45:00 StartTime=2026-12-11T07:50:00 TimeLimit=04:00:00 RunTime=00:10:00 Nice=0 Priority=1000 WorkDir=/home/bob_lab/work",
            "JobId=44 ArrayJobId=44 ArrayTaskId=4-5 UserId=bob_lab(1002) Partition=main QOS=normal JobState=PENDING Reason=Resources NumCPUs=18 AllocTRES=(null) ReqTRES=cpu=18,mem=320G,gres/gpu=1 SubmitTime=2026-12-11T07:45:00 StartTime=Unknown TimeLimit=04:00:00 RunTime=00:00:00 Nice=0 Priority=1000 WorkDir=/home/bob_lab/work",
        ]
    )
    sinfo_out = "node-2|allocated|54/10/0/64|527360|gpu:rtx6000ada:3|none"

    def fake_runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        cmd = Path(argv[0]).name
        if cmd == "squeue":
            return subprocess.CompletedProcess(argv, 0, squeue_out, "")
        if cmd == "scontrol" and "job" in argv:
            if argv[-1] == "44_2":
                return subprocess.CompletedProcess(
                    argv, 0, scontrol_out.splitlines()[1], ""
                )
            return subprocess.CompletedProcess(argv, 0, scontrol_out, "")
        if cmd == "sinfo":
            return subprocess.CompletedProcess(argv, 0, sinfo_out, "")
        if cmd == "scontrol" and "node" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                "NodeName=node-2 State=ALLOCATED CPUTot=64 CPUAlloc=54 AllocTRES=cpu=54,mem=960G,gres/gpu=3,gres/gpu:rtx6000ada=3\n",
                "",
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    adapter = Route2SlurmAdapter(cfg, runner=fake_runner, clock=_make_clock())
    jobs = adapter.list_jobs("node-2")
    running = [j for j in jobs if j.raw_state == "RUNNING"]
    pending = [j for j in jobs if j.raw_state == "PENDING"]

    assert [j.job_id for j in running] == ["44_1", "44_2", "44_3"]
    assert len(pending) == 1
    assert pending[0].job_id == "44_[4-5%2]"
    assert pending[0].gpu_count == 1
    assert {j.job_id: j.allocated_gpu_indices for j in running} == {
        "44_1": [0],
        "44_2": [1],
        "44_3": [2],
    }
    assert {j.job_id: len(j.allocated_cpu_cores) for j in running} == {
        "44_1": 18,
        "44_2": 18,
        "44_3": 18,
    }

    node = adapter.get_node("node-2")
    assert node.gpus_allocated == 3

    single = adapter.get_job("node-2", "44_2")
    assert single is not None
    assert single.job_id == "44_2"
    assert single.allocated_gpu_indices == [1]


# ---------------------------------------------------------------------------
# 2. validate_path() 400 vs 503 layering and stderr sanitization
# ---------------------------------------------------------------------------


def test_validate_path_layers_400_missing_vs_503_sanitized_sudo_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    node_cfg = cfg.get_node("node-2")
    assert node_cfg is not None
    node_cfg.agent_url = "http://agent-node2.test"
    node_cfg.agent_token_env = "TEST_AGENT_TOKEN_NODE2"
    monkeypatch.setenv("TEST_AGENT_TOKEN_NODE2", "agent-secret-token")

    sudo_responses: Dict[str, Tuple[int, str]] = {
        "/home/bob_lab/missing": (1, ""),
        "/home/bob_lab/work": (
            1,
            'sudo: The "no new privileges" flag is set, which prevents sudo from running as root.',
        ),
        "/home/bob_lab/uid0": (
            1,
            "sudo: effective uid is not 0, is /usr/bin/sudo on a file system with the 'nosuid' option set",
        ),
        "/home/bob_lab/pw": (1, "sudo: a password is required"),
        "/home/bob_lab/ok": (0, ""),
    }

    def fake_agent_runner(
        argv: Sequence[str], stdin_text: Optional[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["sudo", "-n"] and "test" in argv:
            target_path = argv[-1]
            rc, stderr = sudo_responses.get(target_path, (1, ""))
            return subprocess.CompletedProcess(argv, rc, "", stderr)
        return subprocess.CompletedProcess(argv, 0, "", "")

    agent_app = create_node_agent_app(
        config=cfg,
        node_id="node-2",
        hmac_secret="test-hmac-secret",
        agent_token="agent-secret-token",
        runner=fake_agent_runner,
        username_to_uid=lambda _: 1002,
    )
    agent_client = TestClient(agent_app)
    adapter = Route2SlurmAdapter(cfg, http_client=agent_client, clock=_make_clock())

    try:
        # Existing path -> True
        assert adapter.validate_path("node-2", "bob_lab", "/home/bob_lab/ok") is True

        # Missing path (rc=1, empty stderr) -> False (maps to 400 in API)
        assert adapter.validate_path("node-2", "bob_lab", "/home/bob_lab/missing") is False

        # Sudo failures -> log raw stderr server-side, raise sanitized NodePrivilegeError (AdapterError)
        for bad_path, expected_log_fragment in (
            ("/home/bob_lab/work", "no new privileges"),
            ("/home/bob_lab/uid0", "effective uid is not 0"),
            ("/home/bob_lab/pw", "password is required"),
        ):
            caplog.clear()
            with caplog.at_level(logging.ERROR):
                with pytest.raises(NodePrivilegeError) as exc_info:
                    adapter.validate_path("node-2", "bob_lab", bad_path)
            assert isinstance(exc_info.value, AdapterError)
            assert str(exc_info.value) == NODE_AGENT_PRIVILEGE_ERROR_MSG
            assert "sudo" not in str(exc_info.value).lower()
            assert "new privileges" not in str(exc_info.value).lower()
            assert any(expected_log_fragment in rec.message for rec in caplog.records)
    finally:
        agent_client.close()


def test_jobs_api_returns_400_for_missing_path_and_503_sanitized_for_sudo_privilege_error(
    tmp_path: Path,
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(
                node_id="node-2",
                slurm_state="idle",
                cpus_total=64,
                cpus_allocated=0,
                mem_total_gb=515,
                mem_allocated_gb=0,
                gpus_total=3,
                gpus_allocated=0,
            )
        ],
        clock=_make_clock(),
    )
    slurm.register_path("node-2", "bob_lab", "/home/bob_lab/proj")
    slurm.register_path("node-2", "bob_lab", "/home/bob_lab/proj/train.sh")

    telemetry = FakeTelemetryAdapter(snapshots=[])
    store = OperationalStore(str(tmp_path / "state.db"), clock=_make_clock())
    verifier = FakeIdentityVerifierAdapter(store=store, clock=_make_clock())
    app = create_app(
        config=cfg,
        slurm=slurm,
        telemetry=telemetry,
        notifier=InMemoryPrivateNotifier(),
        clock=_make_clock(),
        store=store,
        identity_verifier=verifier,
        static_dir=None,
    )
    try:
        client = _mint_web_client(
            app, node_id="node-2", local_username="bob_lab", nonce="priv-1"
        )

        # Missing directory -> 400
        resp_missing = client.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-2",
                "gpu_count": 1,
                "walltime_minutes": 30,
                "work_dir": "/home/bob_lab/does_not_exist",
                "script_path": "/home/bob_lab/proj/train.sh",
            },
        )
        assert resp_missing.status_code == 400
        assert "does not exist or is not accessible" in resp_missing.json()["detail"]

        # Valid submission succeeds and creates a template
        resp_ok = client.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-2",
                "gpu_count": 1,
                "walltime_minutes": 30,
                "work_dir": "/home/bob_lab/proj",
                "script_path": "/home/bob_lab/proj/train.sh",
            },
        )
        assert resp_ok.status_code == 200, resp_ok.text
        tpl_id = resp_ok.json()["template_id"]

        # Inject NodePrivilegeError on validate_path -> 503 with sanitized detail
        def broken_validate_path(node_id: str, local_username: str, path: str) -> bool:
            raise NodePrivilegeError(NODE_AGENT_PRIVILEGE_ERROR_MSG)

        slurm.validate_path = broken_validate_path  # type: ignore[method-assign]

        resp_503 = client.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-2",
                "gpu_count": 1,
                "walltime_minutes": 30,
                "work_dir": "/home/bob_lab/proj",
                "script_path": "/home/bob_lab/proj/train.sh",
            },
        )
        assert resp_503.status_code == 503
        assert resp_503.json()["detail"] == NODE_AGENT_PRIVILEGE_ERROR_MSG

        resp_rerun_503 = client.post(f"/api/v1/my/history/{tpl_id}/rerun")
        assert resp_rerun_503.status_code == 503
        assert resp_rerun_503.json()["detail"] == NODE_AGENT_PRIVILEGE_ERROR_MSG
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Context-aware Resources & CPU-only translation + completing node mapping
# ---------------------------------------------------------------------------


def test_translator_cpu_only_and_companion_resource_wait_explanations() -> None:
    # Running CPU-only batch job never claims "0 exclusively allocated GPU(s)"
    cpu_run = translate_job_state(
        "RUNNING",
        "None",
        qos="normal",
        gpu_count=0,
        is_cpu_only=True,
        requested_cpus=8,
        requested_mem_gb=32.0,
    )
    assert cpu_run.headline == "Running on CPU pool"
    assert "8 vCPU, 32 GB RAM" in cpu_run.detail
    assert "GPU" not in cpu_run.detail

    # Running CPU-only dev job
    cpu_dev = translate_job_state(
        "RUNNING",
        "None",
        qos="dev",
        gpu_count=0,
        is_cpu_only=True,
        requested_cpus=4,
        requested_mem_gb=16.0,
    )
    assert cpu_dev.headline == "Interactive CPU debug session active"
    assert "GPU" not in cpu_dev.detail

    # Pending CPU-only job with Resources never claims "Waiting for GPUs"
    cpu_wait_ram = translate_job_state(
        "PENDING",
        "Resources",
        gpu_count=0,
        is_cpu_only=True,
        requested_cpus=8,
        requested_mem_gb=128.0,
        free_gpus=2,
        free_cpus=32,
        free_mem_gb=40.0,
    )
    assert cpu_wait_ram.headline == "Waiting for RAM to become free"
    assert "GPU" not in cpu_wait_ram.headline
    assert "GPU" not in cpu_wait_ram.detail

    # Pending GPU job with GPUs free but RAM tight -> companion RAM message
    gpu_wait_ram = translate_job_state(
        "PENDING",
        "Resources",
        gpu_count=1,
        is_cpu_only=False,
        requested_cpus=16,
        requested_mem_gb=300.0,
        free_gpus=2,
        free_cpus=40,
        free_mem_gb=120.0,
    )
    assert gpu_wait_ram.headline == "Waiting for companion RAM to become free"
    assert "2 GPU(s) are free" in gpu_wait_ram.detail

    # Pending GPU job with 0 free GPUs -> classic GPU wait message
    gpu_wait_gpu = translate_job_state(
        "PENDING",
        "Resources",
        gpu_count=1,
        is_cpu_only=False,
        requested_cpus=16,
        requested_mem_gb=100.0,
        free_gpus=0,
        free_cpus=32,
        free_mem_gb=200.0,
    )
    assert gpu_wait_gpu.headline == "Waiting for GPUs to become free"


def test_fleet_completing_node_is_online_and_resources_explanations_use_free_capacity(
    tmp_path: Path,
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    # Node 2 has 3 GPUs (2 free), 32 allocatable CPUs (16 free), 500 GB allocatable RAM (100 GB free)
    # Node 1 is in transient `completing` state with 2/2 GPUs free
    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(
                node_id="node-1",
                slurm_state="completing",
                cpus_total=48,
                cpus_allocated=0,
                mem_total_gb=451,
                mem_allocated_gb=0,
                gpus_total=2,
                gpus_allocated=0,
            ),
            RawSlurmNode(
                node_id="node-2",
                slurm_state="mixed",
                cpus_total=32,
                cpus_allocated=16,
                mem_total_gb=515,
                mem_allocated_gb=400,
                gpus_total=3,
                gpus_allocated=1,
            ),
            RawSlurmNode(
                node_id="node-3",
                slurm_state="completing*",
                cpus_total=128,
                cpus_allocated=0,
                mem_total_gb=257,
                mem_allocated_gb=0,
                gpus_total=4,
                gpus_allocated=0,
            ),
        ],
        jobs=[
            RawSlurmJob(
                job_id="201",
                node_id="node-2",
                local_username="bob_lab",
                partition="main",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=1,
                allocated_gpu_indices=[0],
                cpus=16,
                mem_gb=400.0,
                walltime_limit_minutes=720,
                elapsed_minutes=30,
                submitted_at=INITIAL_NOW - timedelta(minutes=35),
                started_at=INITIAL_NOW - timedelta(minutes=30),
            ),
            RawSlurmJob(
                job_id="202",
                node_id="node-2",
                local_username="alicex",
                partition="main",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=1,
                cpus=8,
                mem_gb=200.0,
                walltime_limit_minutes=720,
                submitted_at=INITIAL_NOW - timedelta(minutes=5),
                priority=1000,
            ),
            RawSlurmJob(
                job_id="203",
                node_id="node-2",
                local_username="carol",
                partition="cpu",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=0,
                cpus=8,
                mem_gb=150.0,
                walltime_limit_minutes=120,
                submitted_at=INITIAL_NOW - timedelta(minutes=4),
                priority=900,
            ),
        ],
        clock=_make_clock(),
    )
    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-1",
                sampled_at=INITIAL_NOW - timedelta(seconds=5),
                cpu_observed_pct=5.0,
                mem_observed_used_gb=10.0,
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
                sampled_at=INITIAL_NOW - timedelta(seconds=5),
                cpu_observed_pct=30.0,
                mem_observed_used_gb=350.0,
                mem_total_gb=515.0,
                gpus=[
                    RawGpuTelemetry(
                        index=i,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=80.0 if i == 0 else 0.0,
                        vram_used_gb=20.0 if i == 0 else 0.1,
                        vram_total_gb=48.0,
                        power_watts=200.0 if i == 0 else 25.0,
                        power_limit_watts=300.0,
                    )
                    for i in range(3)
                ],
            ),
            RawNodeTelemetry(
                node_id="node-3",
                sampled_at=INITIAL_NOW - timedelta(seconds=5),
                cpu_observed_pct=5.0,
                mem_observed_used_gb=10.0,
                mem_total_gb=257.0,
                gpus=[
                    RawGpuTelemetry(
                        index=i,
                        model="RTX 6000D",
                        compute_utilization_pct=0.0,
                        vram_used_gb=0.1,
                        vram_total_gb=86.0,
                        power_watts=30.0,
                        power_limit_watts=600.0,
                    )
                    for i in range(4)
                ],
            ),
        ]
    )
    store = OperationalStore(str(tmp_path / "state.db"), clock=_make_clock())
    app = create_app(
        config=cfg,
        slurm=slurm,
        telemetry=telemetry,
        notifier=InMemoryPrivateNotifier(),
        clock=_make_clock(),
        store=store,
        identity_verifier=FakeIdentityVerifierAdapter(store=store, clock=_make_clock()),
        static_dir=None,
    )
    try:
        client = TestClient(app)
        fleet = client.get("/api/v1/fleet").json()
        by_id = {n["node_id"]: n for n in fleet["nodes"]}

        # `completing` maps to `online` with 2 free GPUs (no flash to unknown)
        assert by_id["node-1"]["health"] == "online"
        assert by_id["node-1"]["free_gpu_count"] == 2
        assert len(by_id["node-1"]["debug_command_presets"]) > 0

        # `completing*` (unresponsive) remains `offline`
        assert by_id["node-3"]["health"] == "offline"

        # Node 2 pending jobs reflect companion RAM wait vs CPU-only RAM wait
        q_by_id = {j["job_id"]: j for j in by_id["node-2"]["queue"]}
        assert (
            q_by_id["202"]["state_explanation"]["headline"]
            == "Waiting for companion RAM to become free"
        )
        assert "2 GPU(s) are free" in q_by_id["202"]["state_explanation"]["detail"]
        assert (
            q_by_id["203"]["state_explanation"]["headline"]
            == "Waiting for RAM to become free"
        )
        assert "GPU" not in q_by_id["203"]["state_explanation"]["detail"]

        # Job detail endpoint returns the same context-aware explanation
        detail_202 = client.get("/api/v1/jobs/node-2/202").json()
        assert (
            detail_202["job"]["state_explanation"]["headline"]
            == "Waiting for companion RAM to become free"
        )
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. Extended JobRerunRequest contract & full validation chain reuse
# ---------------------------------------------------------------------------


def test_rerun_extended_overrides_mutually_exclusive_cross_node_and_validation_chain(
    tmp_path: Path,
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    slurm = FakeSlurmAdapter(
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
        clock=_make_clock(),
    )
    slurm.register_path("node-3", "bob", "/home/bob/exp1")
    slurm.register_path("node-3", "bob", "/home/bob/exp1/train.sh")
    slurm.register_path("node-3", "bob", "/home/bob/exp2")
    slurm.register_path("node-3", "bob", "/home/bob/exp2/eval.sh")
    slurm.register_path("node-1", "bob", "/home/bob/n1_exp")
    slurm.register_path("node-1", "bob", "/home/bob/n1_exp/train.sh")

    store = OperationalStore(str(tmp_path / "state.db"), clock=_make_clock())
    verifier = FakeIdentityVerifierAdapter(store=store, clock=_make_clock())
    app = create_app(
        config=cfg,
        slurm=slurm,
        telemetry=FakeTelemetryAdapter(snapshots=[]),
        notifier=InMemoryPrivateNotifier(),
        clock=_make_clock(),
        store=store,
        identity_verifier=verifier,
        static_dir=None,
    )
    try:
        bob = _mint_web_client(app, node_id="node-3", local_username="bob", nonce="rr-bob")
        carol = _mint_web_client(
            app, node_id="node-3", local_username="carol_c", nonce="rr-carol"
        )

        # Create initial script-based GPU template on node-3
        sub = bob.post(
            "/api/v1/jobs",
            json={
                "node_id": "node-3",
                "gpu_count": 1,
                "walltime_minutes": 180,
                "work_dir": "/home/bob/exp1",
                "script_path": "/home/bob/exp1/train.sh",
            },
        )
        assert sub.status_code == 200, sub.text
        tpl_id = sub.json()["template_id"]

        # 1. Owner-private enforced even with new override fields
        assert (
            carol.post(
                f"/api/v1/my/history/{tpl_id}/rerun",
                json={"command": "python steal.py"},
            ).status_code
            == 403
        )

        # 2. Mutually exclusive: providing BOTH script_path and command -> 400
        both_resp = bob.post(
            f"/api/v1/my/history/{tpl_id}/rerun",
            json={
                "script_path": "/home/bob/exp2/eval.sh",
                "command": "python eval.py",
            },
        )
        assert both_resp.status_code == 400
        assert "not both" in both_resp.json()["detail"].lower()

        # 3. Switch script -> command + override work_dir (clears script_path)
        to_cmd = bob.post(
            f"/api/v1/my/history/{tpl_id}/rerun",
            json={
                "work_dir": "/home/bob/exp2",
                "command": "python eval.py --ckpt latest",
            },
        )
        assert to_cmd.status_code == 200, to_cmd.text
        cmd_tpl_id = to_cmd.json()["template_id"]
        assert cmd_tpl_id != tpl_id
        cmd_job = slurm.get_job("node-3", to_cmd.json()["job"]["job_id"])
        assert cmd_job is not None
        assert cmd_job.script_path is None
        assert cmd_job.command == "python eval.py --ckpt latest"
        assert cmd_job.work_dir == "/home/bob/exp2"

        # 4. Switch command -> script_path (clears command, validates script_path)
        bad_script = bob.post(
            f"/api/v1/my/history/{cmd_tpl_id}/rerun",
            json={"script_path": "/home/bob/exp2/nonexistent.sh"},
        )
        assert bad_script.status_code == 400

        to_script = bob.post(
            f"/api/v1/my/history/{cmd_tpl_id}/rerun",
            json={"script_path": "/home/bob/exp2/eval.sh"},
        )
        assert to_script.status_code == 200, to_script.text
        script_job = slurm.get_job("node-3", to_script.json()["job"]["job_id"])
        assert script_job is not None
        assert script_job.script_path == "/home/bob/exp2/eval.sh"
        assert script_job.command is None

        # 5. Cross-node override (node-3 -> node-1) validates target work_dir & recomputes node-1 defaults
        bad_node_dir = bob.post(
            f"/api/v1/my/history/{tpl_id}/rerun",
            json={"node_id": "node-1"},  # /home/bob/exp1 does not exist on node-1
        )
        assert bad_node_dir.status_code == 400

        cross_node = bob.post(
            f"/api/v1/my/history/{tpl_id}/rerun",
            json={
                "node_id": "node-1",
                "work_dir": "/home/bob/n1_exp",
                "script_path": "/home/bob/n1_exp/train.sh",
            },
        )
        assert cross_node.status_code == 200, cross_node.text
        node1_cfg = cfg.get_node("node-1")
        assert node1_cfg is not None
        assert cross_node.json()["job"]["node_id"] == "node-1"
        assert cross_node.json()["cpus"] == node1_cfg.default_cpus_per_gpu
        assert cross_node.json()["mem_gb"] == float(node1_cfg.default_mem_gb_per_gpu)

        # 6. Cross-pool GPU -> CPU-only rerun reuses full validation chain (partition mismatch / walltime / QOS)
        assert (
            bob.post(
                f"/api/v1/my/history/{tpl_id}/rerun",
                json={"gpu_count": 0, "partition": "main"},
            ).status_code
            == 400
        )
        assert (
            bob.post(
                f"/api/v1/my/history/{tpl_id}/rerun",
                json={"gpu_count": 0, "walltime_minutes": 2000},
            ).status_code
            == 400
        )
        assert (
            bob.post(
                f"/api/v1/my/history/{tpl_id}/rerun",
                json={"qos": "priority"},
            ).status_code
            == 403
        )
        cpu_rerun = bob.post(
            f"/api/v1/my/history/{tpl_id}/rerun",
            json={"gpu_count": 0, "partition": "cpu", "command": "python prep.py"},
        )
        assert cpu_rerun.status_code == 200, cpu_rerun.text
        assert cpu_rerun.json()["job"]["partition"] == "cpu"
        assert cpu_rerun.json()["job"]["is_cpu_only"] is True
        assert cpu_rerun.json()["cpus"] == 4
    finally:
        store.close()


# =====================================================================
# Wave 6.2 regressions: C6 submit-limit guidance, D3 unsettled fairshare
# yield/undo, and ThreadsPerCore default_cpus_per_gpu alignment
# =====================================================================


def test_submit_job_translates_qos_submit_limit_with_recovery_guidance() -> None:
    """L3-C6: QOS submit-limit errors return plain-language recovery guidance."""
    from labrack.services.jobs import _translate_submit_adapter_error

    raw_sbatch_err = (
        "sbatch failed on node-2: sbatch: error: Batch job submission failed: "
        "Job violates accounting/QOS policy (job submit limit, user's size and/or time limits) "
        "QOSMaxSubmitJobPerUserLimit"
    )
    translated = _translate_submit_adapter_error(
        raw_sbatch_err, node_id="node-2", qos="normal", max_submit_jobs=5
    )
    assert "active job limit (5 jobs)" in translated
    assert "Wait for a running job to finish or cancel a queued job" in translated
    assert "QOSMaxSubmitJobPerUserLimit" in translated

    demo_err = "QOSMaxJobsPerUserLimit reached (5)"
    translated_demo = _translate_submit_adapter_error(
        demo_err, node_id="node-2", qos="normal", max_submit_jobs=5
    )
    assert "Wait for a running job to finish or cancel a queued job" in translated_demo
    assert "QOSMaxJobsPerUserLimit" in translated_demo


def test_voluntary_yield_reconciles_unsettled_fairshare_peer_first() -> None:
    """L3-D3: Step Back against a freshly submitted peer settles fairshare first."""
    from labrack.services.fairshare import FairshareService
    from labrack.services.nice_reconciler import NiceReconciler
    from labrack.services.notifications import NotificationService
    from labrack.services.swaps import SwapService
    from labrack.adapters.fake_notifier import InMemoryPrivateNotifier

    now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    store = OperationalStore(None, clock=lambda: now)
    try:
        node_state = RawSlurmNode(
            node_id="node-2",
            raw_state="allocated",
            cpus_total=28,
            cpus_allocated=28,
            mem_total_gb=480.0,
            mem_allocated_gb=384.0,
            gpus_total=3,
            gpus_allocated=3,
        )
        # Peer #148 is freshly submitted with unsettled Nice=0, priority=2062;
        # Priority job #149 has Nice=0, priority=10062.
        jobs = [
            RawSlurmJob(
                job_id="148",
                node_id="node-2",
                local_username="bob_lab",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=1,
                cpus=6,
                mem_gb=128.0,
                priority=2062,
                nice=0,
                submitted_at=now - timedelta(seconds=10),
                walltime_limit_minutes=60,
            ),
            RawSlurmJob(
                job_id="149",
                node_id="node-2",
                local_username="alicex",
                qos="priority",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=1,
                cpus=6,
                mem_gb=128.0,
                priority=10062,
                nice=0,
                submitted_at=now - timedelta(seconds=5),
                walltime_limit_minutes=60,
            ),
        ]
        slurm = FakeSlurmAdapter(
            nodes=[node_state],
            jobs=jobs,
            clock=lambda: now,
        )
        # Seed bob's decayed GPU usage so FairshareService computes a positive fairshare Nice (> 0).
        store.upsert_fairshare_accumulator(
            user_id="bob",
            decayed_gpu_minutes=600.0,
            last_updated_at=now,
        )
        fs = FairshareService(config=cfg, slurm=slurm, store=store, clock=lambda: now)
        assert fs.get_fairshare_nice("bob", now=now) > 0

        reconciler = NiceReconciler(
            config=cfg, slurm=slurm, store=store, fairshare_service=fs, clock=lambda: now
        )
        notifier = InMemoryPrivateNotifier()
        notifications = NotificationService(
            config=cfg, store=store, notifier=notifier, slurm=slurm, clock=lambda: now
        )
        swaps = SwapService(
            config=cfg,
            slurm=slurm,
            store=store,
            notifications=notifications,
            nice_reconciler=reconciler,
            fairshare_service=fs,
            clock=lambda: now,
        )

        # First Step Back on #149 must move #149 strictly behind #148 (position 2) on the first try!
        res = swaps.voluntary_yield("alice", "node-2", "149", undo=False)
        assert res.new_queue_position == 2
        j148 = slurm.get_job("node-2", "148")
        j149 = slurm.get_job("node-2", "149")
        assert j148 is not None and j149 is not None
        assert j148.nice > 0
        assert j149.priority < j148.priority

        # Undo restores #149 to position 1 with Nice=0.
        undo_res = swaps.voluntary_yield("alice", "node-2", "149", undo=True)
        assert undo_res.new_queue_position == 1
        assert undo_res.applied_nice == 0
    finally:
        store.close()


def test_node_config_default_cpus_per_gpu_aligns_to_threads_per_core() -> None:
    """NodeConfig.default_cpus_per_gpu mirrors setup_pilot_node.sh ThreadsPerCore alignment."""
    from labrack.config import NodeConfig

    node2_smt = NodeConfig(
        node_id="node-2",
        display_name="Node 2",
        gpu_model="RTX 6000 Ada",
        gpu_count=3,
        gpu_vram_gb=48,
        gpu_tdp_watts=300,
        allocatable_cpus=28,
        allocatable_mem_gb=480,
        total_cpus=32,
        total_mem_gb=515,
        threads_per_core=2,
    )
    assert node2_smt.default_cpus_per_gpu == 6

    node2_nosmt = node2_smt.model_copy(update={"threads_per_core": 1})
    assert node2_nosmt.default_cpus_per_gpu == 7
