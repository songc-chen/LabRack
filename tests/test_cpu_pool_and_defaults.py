"""Seam 1 & adapter tests for Slurm 23.11 native defaults, asymmetric CPU-only pool,
--gpus=N dispatch, CPU-only Fairshare/Swap boundaries, CPU_IDs & cgroup memory telemetry,
and frozen API contract on --demo.
"""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi.testclient import TestClient

from labrack.adapters.fake_identity import FakeIdentityVerifierAdapter
from labrack.adapters.fake_notifier import InMemoryPrivateNotifier
from labrack.adapters.fake_slurm import FakeSlurmAdapter
from labrack.adapters.fake_telemetry import FakeTelemetryAdapter
from labrack.adapters.slurm_route2 import Route2SlurmAdapter, _parse_cpu_id_spec
from labrack.api import create_app
from labrack.config import HelperConfig, NodeConfig, PolicyConfig, UserIdentityConfig
from labrack.main import build_demo_app
from labrack.models import (
    OSIdentityAssertion,
    RawGpuTelemetry,
    RawJobSubmission,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
)
from labrack.node_agent import collect_job_cgroup_memory_gb
from labrack.store import OperationalStore
from labrack.cli import main as lab_cli_main

INITIAL_NOW = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)


class MutableClock:
    def __init__(self, current: datetime = INITIAL_NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: Any) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _make_config(
    *,
    fairshare_cpu_ram_weight: float = 0.1,
) -> HelperConfig:
    return HelperConfig(
        topology="route2",
        policy=PolicyConfig(
            fairshare_cpu_ram_weight=fairshare_cpu_ram_weight,
            allow_web_submit=True,
        ),
        nodes=[
            NodeConfig(
                node_id="node-3",
                display_name="Workstation 3 (4x RTX 6000D)",
                gpu_model="RTX 6000D",
                gpu_count=4,
                gpu_vram_gb=86,
                gpu_tdp_watts=600,
                allocatable_cpus=120,
                allocatable_mem_gb=232,
                total_cpus=128,
                total_mem_gb=257,
                slurm_version="23.11",
                reservation_scope="partial_or_whole_node",
            )
        ],
        users=[
            UserIdentityConfig(
                user_id="alice",
                display_name="Alice Zhang",
                aliases={"node-3": "alice"},
                is_admin=True,
            ),
            UserIdentityConfig(
                user_id="bob",
                display_name="Bob Li",
                aliases={"node-3": "bob"},
                is_admin=False,
            ),
            UserIdentityConfig(
                user_id="carol",
                display_name="Carol Chen",
                aliases={"node-3": "carol_c"},
                is_admin=False,
            ),
        ],
    )


def _mint_client(
    app: Any,
    clock: MutableClock,
    *,
    local_username: str,
    nonce: str,
) -> Tuple[TestClient, str]:
    client = TestClient(app)
    proof = FakeIdentityVerifierAdapter.make_proof(
        node_id="node-3",
        local_username=local_username,
        issued_at=clock.current,
        nonce=nonce,
    )
    assertion = OSIdentityAssertion(
        node_id="node-3",
        local_username=local_username,
        issued_at=clock.current,
        nonce=nonce,
        proof=proof,
        mechanism="fake",
    )
    tok = client.post(
        "/api/v1/auth/tokens",
        json={"assertion": assertion.model_dump(mode="json"), "scope": "cli", "label": f"cli-{nonce}"},
    )
    assert tok.status_code == 200, tok.text
    bearer = tok.json()["token"]
    return client, bearer


def _make_harness(
    tmp_path: Path,
    *,
    jobs: Optional[List[RawSlurmJob]] = None,
    fairshare_cpu_ram_weight: float = 0.1,
):
    clock = MutableClock()
    cfg = _make_config(fairshare_cpu_ram_weight=fairshare_cpu_ram_weight)
    slurm = FakeSlurmAdapter(
        allow_all_paths=True,
        nodes=[
            RawSlurmNode(
                node_id="node-3",
                slurm_state="mixed",
                cpus_total=120,
                cpus_allocated=0,
                mem_total_gb=232.0,
                mem_allocated_gb=0.0,
                gpus_total=4,
                gpus_allocated=0,
                os_reserved_cpus=8,
                os_reserved_cpu_cores=list(range(120, 128)),
                os_reserved_mem_gb=25.0,
            )
        ],
        jobs=jobs or [],
        clock=clock,
    )
    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-3",
                sampled_at=clock.current,
                cpu_observed_pct=35.0,
                mem_observed_used_gb=88.5,
                mem_total_gb=257.0,
                gpus=[
                    RawGpuTelemetry(
                        index=i,
                        model="RTX 6000D",
                        compute_utilization_pct=0.0,
                        memory_controller_pct=0.0,
                        vram_used_gb=0.2,
                        vram_total_gb=86.0,
                        power_watts=35.0,
                        power_limit_watts=600.0,
                        temperature_c=35,
                    )
                    for i in range(4)
                ],
            )
        ]
    )
    store = OperationalStore(str(tmp_path / "cpu_pool.db"), clock=clock)
    notifier = InMemoryPrivateNotifier()
    app = create_app(
        config=cfg,
        slurm=slurm,
        telemetry=telemetry,
        notifier=notifier,
        store=store,
        identity_verifier=FakeIdentityVerifierAdapter(clock=clock),
        clock=clock,
    )
    return app, clock, store, slurm


def test_demo_fleet_and_node_endpoints_satisfy_frozen_contract() -> None:
    app = build_demo_app()
    client = TestClient(app)

    fleet_resp = client.get("/api/v1/fleet")
    assert fleet_resp.status_code == 200
    fleet = fleet_resp.json()
    assert len(fleet["nodes"]) == 3

    node3 = next(n for n in fleet["nodes"] if n["node_id"] == "node-3")
    # Node-level frozen contract fields
    assert node3["cpus_total"] == 128
    assert node3["allocatable_cpus"] == 120
    assert node3["os_reserved_cpus"] == 8
    assert node3["os_reserved_cpu_cores"] == list(range(120, 128))
    assert node3["mem_total_gb"] == 257.0
    assert node3["allocatable_mem_gb"] == 232.0
    assert node3["os_reserved_mem_gb"] == 25.0
    assert node3["mem_observed_used_gb"] == 112.0
    assert node3["default_cpus_per_gpu"] == 24
    assert node3["default_mem_gb_per_gpu"] == 46.0
    assert node3["default_mem_gb_per_cpu"] == 1.93
    assert node3["cpu_partition_max_cpus"] == 54
    assert node3["cpu_partition_max_mem_gb"] == 104.4

    # Node detail matches fleet contract
    detail_resp = client.get("/api/v1/nodes/node-3")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["os_reserved_cpu_cores"] == list(range(120, 128))

    # Running GPU job (#3001) + Running CPU-only job (#3004)
    running_by_id = {j["job_id"]: j for j in detail["running_jobs"]}
    assert "3001" in running_by_id and "3004" in running_by_id
    j3001 = running_by_id["3001"]
    assert j3001["partition"] == "main"
    assert j3001["is_cpu_only"] is False
    assert j3001["allocated_cpu_cores"] == list(range(0, 48))
    assert j3001["mem_observed_used_gb"] == 74.5

    j3004 = running_by_id["3004"]
    assert j3004["partition"] == "cpu"
    assert j3004["is_cpu_only"] is True
    assert j3004["gpu_count"] == 0
    assert j3004["allocated_cpu_cores"] == list(range(48, 64))
    assert j3004["mem_observed_used_gb"] == 18.4

    # Pending GPU (#3002/#3003) + Pending CPU-only (#3005): no cores or observed mem
    queue_by_id = {j["job_id"]: j for j in detail["queue"]}
    assert "3005" in queue_by_id
    j3005 = queue_by_id["3005"]
    assert j3005["partition"] == "cpu"
    assert j3005["is_cpu_only"] is True
    assert j3005["allocated_cpu_cores"] == []
    assert j3005["mem_observed_used_gb"] is None

    # Privacy check: no private command/work_dir leaked in public node payload
    assert "tokenize_corpus.py" not in detail_resp.text
    assert "/home/carol_c/corpus_prep" not in detail_resp.text


def test_cpu_only_submission_routing_defaults_dev_qos_and_ceiling(tmp_path: Path) -> None:
    app, clock, store, slurm = _make_harness(tmp_path)
    try:
        client, bob_tok = _mint_client(app, clock, local_username="bob", nonce="sub-b")
        headers = {"Authorization": f"Bearer {bob_tok}"}

        # 1. gpu_count=0 auto-routes to partition='cpu' and computes DefMemPerCPU default
        r = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "walltime_minutes": 30,
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 0,
                "cpus": 8,
                "work_dir": "/home/bob/prep",
                "command": "python prep.py",
            },
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["job"]["partition"] == "cpu"
        assert data["job"]["is_cpu_only"] is True
        assert data["job"]["gpu_count"] == 0
        assert data["cpus"] == 8
        assert data["mem_gb"] == round(8 * 1.93, 1)

        # 2. Interactive dev QOS accepts gpu_count=0 (CPU-only interactive)
        r_dev = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "node_id": "node-3",
                "qos": "dev",
                "gpu_count": 0,
                "cpus": 4,
                "walltime_minutes": 60,
                "work_dir": "/home/bob/prep",
                "command": "bash",
            },
        )
        assert r_dev.status_code == 200, r_dev.text
        assert r_dev.json()["job"]["partition"] == "cpu"
        assert r_dev.json()["job"]["qos"] == "dev"

        # 3. Exceeding cpu partition ceiling (54 cores / 104.4 GB) is rejected (400)
        r_over_cpu = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "walltime_minutes": 30,
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 0,
                "cpus": 60,
                "mem_gb": 32.0,
                "work_dir": "/home/bob/prep",
                "command": "python heavy.py",
            },
        )
        assert r_over_cpu.status_code == 400
        assert "cpu" in r_over_cpu.json()["detail"].lower()

        r_over_mem = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "walltime_minutes": 30,
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 0,
                "cpus": 16,
                "mem_gb": 120.0,
                "work_dir": "/home/bob/prep",
                "command": "python heavy_mem.py",
            },
        )
        assert r_over_mem.status_code == 400
    finally:
        store.close()


def test_cpu_only_fairshare_weight_and_swap_boundaries(tmp_path: Path) -> None:
    jobs = [
        RawSlurmJob(
            job_id="401",
            node_id="node-3",
            local_username="alice",
            partition="cpu",
            qos="normal",
            raw_state="RUNNING",
            gpu_count=0,
            cpus=60,
            mem_gb=116.0,
            walltime_limit_minutes=300,
            elapsed_minutes=10,
            submitted_at=INITIAL_NOW - timedelta(minutes=20),
            started_at=INITIAL_NOW - timedelta(minutes=10),
        ),
        RawSlurmJob(
            job_id="402",
            node_id="node-3",
            local_username="bob",
            partition="cpu",
            qos="normal",
            raw_state="PENDING",
            gpu_count=0,
            cpus=16,
            mem_gb=32.0,
            walltime_limit_minutes=120,
            submitted_at=INITIAL_NOW - timedelta(minutes=15),
            priority=1200,
        ),
        RawSlurmJob(
            job_id="403",
            node_id="node-3",
            local_username="carol_c",
            partition="cpu",
            qos="normal",
            raw_state="PENDING",
            gpu_count=0,
            cpus=16,
            mem_gb=32.0,
            walltime_limit_minutes=120,
            submitted_at=INITIAL_NOW - timedelta(minutes=10),
            priority=1150,
        ),
        RawSlurmJob(
            job_id="501",
            node_id="node-3",
            local_username="alice",
            partition="main",
            qos="normal",
            raw_state="PENDING",
            gpu_count=1,
            cpus=24,
            mem_gb=46.0,
            walltime_limit_minutes=300,
            submitted_at=INITIAL_NOW - timedelta(minutes=30),
            priority=1500,
        ),
    ]
    app, clock, store, slurm = _make_harness(tmp_path, jobs=jobs, fairshare_cpu_ram_weight=0.2)
    try:
        # 1. CPU-only running job accrues lightweight Fairshare weight under contention (c_idle=1.0)
        # 60/120 CPU share = 0.5, weight = 0.2 -> 0.1 GPU-equivalent minutes per 1-minute slice
        recorded = app.state.fairshare_service.record_slice(now=clock.current)
        assert recorded == 1
        acc = store.get_fairshare_accumulator("alice")
        assert acc is not None
        assert abs(acc.decayed_gpu_minutes - 0.1) < 1e-6

        client, bob_tok = _mint_client(app, clock, local_username="bob", nonce="sw-b")
        _, carol_tok = _mint_client(app, clock, local_username="carol_c", nonce="sw-c")
        bob_h = {"Authorization": f"Bearer {bob_tok}"}
        carol_h = {"Authorization": f"Bearer {carol_tok}"}

        # 2. CPU-only job (#402) supports Voluntary Yield (Step Back) behind CPU-only peer (#403)
        y = client.post("/api/v1/jobs/node-3/402/yield", headers=bob_h, json={"undo": False})
        assert y.status_code == 200, y.text
        assert y.json()["yield_offset"] == 51  # 1200 - (1150 - 1) = 51
        assert slurm.get_job("node-3", "402").priority == 1149

        # Undo restores #402
        u = client.post("/api/v1/jobs/node-3/402/yield", headers=bob_h, json={"undo": True})
        assert u.status_code == 200
        assert slurm.get_job("node-3", "402").priority == 1200

        # 3. Cross-type CPU-only <-> GPU Peer Queue Swap rejected with clear 400
        cross = client.post(
            "/api/v1/swaps/preview",
            headers=bob_h,
            json={"node_id": "node-3", "requester_job_id": "402", "target_job_id": "501"},
        )
        assert cross.status_code == 400
        assert "cpu-only" in cross.json()["detail"].lower()

        # 4. CPU-only <-> CPU-only Peer Queue Swap also rejected (Step Back only)
        cpu_swap = client.post(
            "/api/v1/swaps/preview",
            headers=carol_h,
            json={"node_id": "node-3", "requester_job_id": "403", "target_job_id": "402"},
        )
        assert cpu_swap.status_code == 400
    finally:
        store.close()


def test_route2_gpus_flag_cpu_ids_node_spec_and_cgroup_memory_parsing(tmp_path: Path) -> None:
    # 1. CPU_IDs range parser
    assert _parse_cpu_id_spec("0-3,8-9") == [0, 1, 2, 3, 8, 9]
    assert _parse_cpu_id_spec("120-127") == list(range(120, 128))
    assert _parse_cpu_id_spec("N/A") == []

    # 2. Read-only cgroup v2 & v1 memory collector (missing returns None gracefully)
    cg_root = tmp_path / "cgroup"
    v2_job = cg_root / "system.slice" / "slurmstepd.scope" / "job_7001"
    v2_job.mkdir(parents=True)
    (v2_job / "memory.current").write_text(str(int(12.5 * (1024 ** 3))), encoding="utf-8")

    v1_job = cg_root / "memory" / "slurm" / "uid_1001" / "job_7002"
    v1_job.mkdir(parents=True)
    (v1_job / "memory.usage_in_bytes").write_text(str(int(4.0 * (1024 ** 3))), encoding="utf-8")

    mem_map = collect_job_cgroup_memory_gb(["7001", "7002", "7003"], cgroup_root=cg_root)
    assert mem_map == {"7001": 12.5, "7002": 4.0, "7003": None}

    # 3. Route2SlurmAdapter --gpus=N dispatch vs omitting --gpus for gpu_count=0,
    #    plus CPU_IDs and scontrol show node CoreSpecCount/CpuSpecList/MemSpecLimit parsing
    captured_argvs: List[List[str]] = []

    import subprocess

    def _fake_runner(
        argv: List[str], *, input_text: Optional[str] = None, timeout: float = 10.0
    ) -> subprocess.CompletedProcess[str]:
        captured_argvs.append(list(argv))
        cmd = Path(argv[0]).name
        if cmd == "sbatch":
            return subprocess.CompletedProcess(argv, 0, "8888\n", "")
        if cmd == "sinfo":
            return subprocess.CompletedProcess(
                argv, 0, "node-3|mixed|64/56/0/120|237568|gpu:rtx6000d:4|none\n", ""
            )
        if cmd == "squeue":
            return subprocess.CompletedProcess(
                argv,
                0,
                "8888|bob|cpu|normal|RUNNING|None|16|32G|2:00:00|0:10:00|2026-12-11T09:50:00|2026-12-11T09:50:00|0|1000|(null)\n",
                "",
            )
        if cmd == "scontrol" and "node" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                "NodeName=node-3 CPUTot=128 ThreadsPerCore=2 CoreSpecCount=4 CPUSpecList=60-63,124-127 RealMemory=263168 MemSpecLimit=25600 State=MIXED\n",
                "",
            )
        if cmd == "scontrol" and "job" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                "JobId=8888 UserId=bob(1001) Partition=cpu QOS=normal JobState=RUNNING Reason=None "
                "NumCPUs=16 AllocTRES=cpu=16,mem=32G CPU_IDs=48-63 SubmitTime=2026-12-11T09:50:00 "
                "StartTime=2026-12-11T09:50:00 TimeLimit=02:00:00 RunTime=00:10:00\n",
                "",
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    cfg = _make_config()
    adapter = Route2SlurmAdapter(cfg, runner=_fake_runner, clock=MutableClock())

    # GPU submit uses --gpus=2 (not --gres=gpu:2)
    adapter.submit_job(
        RawJobSubmission(
            node_id="node-3",
            local_username="bob",
            partition="main",
            qos="normal",
            gpu_count=2,
            cpus=48,
            mem_gb=92.0,
            walltime_limit_minutes=120,
            work_dir="/home/bob/exp",
            command="python train.py",
        )
    )
    gpu_sbatch = next(a for a in captured_argvs if Path(a[0]).name == "sbatch")
    assert "--gpus=2" in gpu_sbatch
    assert not any(tok.startswith("--gres=gpu:") for tok in gpu_sbatch)

    # CPU-only submit omits --gpus completely
    captured_argvs.clear()
    adapter.submit_job(
        RawJobSubmission(
            node_id="node-3",
            local_username="bob",
            partition="cpu",
            qos="normal",
            gpu_count=0,
            cpus=16,
            mem_gb=32.0,
            walltime_limit_minutes=120,
            work_dir="/home/bob/prep",
            command="python prep.py",
        )
    )
    cpu_sbatch = next(a for a in captured_argvs if Path(a[0]).name == "sbatch")
    assert "--partition=cpu" in cpu_sbatch
    assert not any(tok.startswith("--gpus") or tok.startswith("--gres") for tok in cpu_sbatch)

    # Node parsing extracts uppercase CPUSpecList (non-contiguous HT) & MemSpecLimit;
    # job parsing extracts CPU_IDs
    node = adapter.get_node("node-3")
    assert node.os_reserved_cpus == 8
    assert node.os_reserved_cpu_cores == [60, 61, 62, 63, 124, 125, 126, 127]
    assert node.os_reserved_mem_gb == 25.0

    jobs = adapter.list_jobs("node-3")
    assert len(jobs) == 1
    assert jobs[0].allocated_cpu_cores == list(range(48, 64))
    assert jobs[0].gpu_count == 0


def test_cli_cpu_only_run_and_dev_dry_run_use_cpu_partition_and_gpus_flag() -> None:
    app = build_demo_app()
    from labrack.client import LabApiClient

    def _make_client(_url: str, _token: Optional[str] = None) -> LabApiClient:
        return LabApiClient(base_url="http://testserver", app=app)

    # 1. lab run --gpus 0 --dry-run routes to cpu partition and omits --gpus
    out1, err1 = io.StringIO(), io.StringIO()
    rc1 = lab_cli_main(
        ["run", "--node", "node-3", "--time", "30m", "--gpus", "0", "--cpus", "8", "--dry-run", "--", "python", "prep.py"],
        client_factory=_make_client,
        stdout=out1,
        stderr=err1,
    )
    assert rc1 == 0, err1.getvalue()
    assert "--partition=cpu" in out1.getvalue()
    assert "--gpus" not in out1.getvalue()
    assert "--gres" not in out1.getvalue()

    # 2. Preview a CPU-only lease with explicit duration
    out2, err2 = io.StringIO(), io.StringIO()
    rc2 = lab_cli_main(
        ["dev", "--node", "node-3", "--gpus", "0", "--cpus", "4", "--time", "30m", "--dry-run"],
        client_factory=_make_client,
        stdout=out2,
        stderr=err2,
    )
    assert rc2 == 0, err2.getvalue()
    assert '"cpu_only": true' in out2.getvalue()
    assert "--gpus" not in out2.getvalue()

    # 3. lab run --gpus 2 --dry-run uses --gpus=2, previews ~80% elastic defaults,
    # and omits --cpus-per-task/--mem so Slurm applies DefCpuPerGPU/DefMemPerGPU natively
    out3, err3 = io.StringIO(), io.StringIO()
    rc3 = lab_cli_main(
        ["run", "--node", "node-3", "--time", "30m", "--gpus", "2", "--dry-run", "--", "python", "train.py"],
        client_factory=_make_client,
        stdout=out3,
        stderr=err3,
    )
    assert rc3 == 0, err3.getvalue()
    assert "48 vCPU, 92G RAM" in out3.getvalue()
    assert "--gpus=2" in out3.getvalue()
    assert "--cpus-per-task=" not in out3.getvalue()
    assert "--mem=" not in out3.getvalue()


def test_rerun_cross_pool_reroutes_partition_and_explicit_partition_mismatch_rejected(
    tmp_path: Path,
) -> None:
    app, clock, store, _slurm = _make_harness(tmp_path)
    try:
        client, bob_tok = _mint_client(app, clock, local_username="bob", nonce="rerun-b")
        headers = {"Authorization": f"Bearer {bob_tok}"}

        # 1. Explicit mismatched partition/gpu combinations are rejected (400)
        bad_gpu_in_cpu = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "walltime_minutes": 30,
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 1,
                "partition": "cpu",
                "work_dir": "/home/bob/exp",
                "command": "python train.py",
            },
        )
        assert bad_gpu_in_cpu.status_code == 400
        assert "cpu" in bad_gpu_in_cpu.json()["detail"].lower()

        bad_cpu_in_main = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "walltime_minutes": 30,
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 0,
                "cpus": 4,
                "partition": "main",
                "work_dir": "/home/bob/prep",
                "command": "python prep.py",
            },
        )
        assert bad_cpu_in_main.status_code == 400
        assert "cpu" in bad_cpu_in_main.json()["detail"].lower()

        # 2. Submit GPU job -> rerun with gpu_count=0 reroutes to 'cpu' and recomputes CPU defaults
        gpu_sub = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "walltime_minutes": 30,
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 2,
                "work_dir": "/home/bob/exp",
                "command": "python train.py",
            },
        )
        assert gpu_sub.status_code == 200, gpu_sub.text
        gpu_tpl_id = gpu_sub.json()["template_id"]
        assert gpu_sub.json()["job"]["partition"] == "main"
        assert gpu_sub.json()["cpus"] == 48

        rerun_to_cpu = client.post(
            f"/api/v1/my/history/{gpu_tpl_id}/rerun",
            headers=headers,
            json={"gpu_count": 0},
        )
        assert rerun_to_cpu.status_code == 200, rerun_to_cpu.text
        r_cpu_data = rerun_to_cpu.json()
        assert r_cpu_data["job"]["partition"] == "cpu"
        assert r_cpu_data["job"]["is_cpu_only"] is True
        assert r_cpu_data["cpus"] == 4
        assert r_cpu_data["mem_gb"] == round(4 * 1.93, 1)

        # 3. Submit CPU-only job -> rerun with gpu_count=2 reroutes to 'main' and recomputes GPU defaults
        cpu_sub = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "walltime_minutes": 30,
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 0,
                "cpus": 8,
                "work_dir": "/home/bob/prep",
                "command": "python prep.py",
            },
        )
        assert cpu_sub.status_code == 200, cpu_sub.text
        cpu_tpl_id = cpu_sub.json()["template_id"]
        assert cpu_sub.json()["job"]["partition"] == "cpu"

        rerun_to_gpu = client.post(
            f"/api/v1/my/history/{cpu_tpl_id}/rerun",
            headers=headers,
            json={"gpu_count": 2},
        )
        assert rerun_to_gpu.status_code == 200, rerun_to_gpu.text
        r_gpu_data = rerun_to_gpu.json()
        assert r_gpu_data["job"]["partition"] == "main"
        assert r_gpu_data["job"]["is_cpu_only"] is False
        assert r_gpu_data["cpus"] == 48
        assert r_gpu_data["mem_gb"] == 92.0
    finally:
        store.close()


def test_gpu_swaps_and_handover_ignore_interleaved_cpu_only_pending_jobs(
    tmp_path: Path,
) -> None:
    jobs = [
        RawSlurmJob(
            job_id="600",
            node_id="node-3",
            local_username="alice",
            partition="main",
            qos="normal",
            raw_state="RUNNING",
            gpu_count=1,
            allocated_gpu_indices=[0],
            cpus=24,
            mem_gb=46.0,
            walltime_limit_minutes=300,
            elapsed_minutes=30,
            submitted_at=INITIAL_NOW - timedelta(minutes=60),
            started_at=INITIAL_NOW - timedelta(minutes=30),
            work_dir="/home/alice/exp",
            command="python train.py",
        ),
        RawSlurmJob(
            job_id="601",
            node_id="node-3",
            local_username="alice",
            partition="main",
            qos="normal",
            raw_state="PENDING",
            gpu_count=1,
            cpus=24,
            mem_gb=46.0,
            walltime_limit_minutes=300,
            submitted_at=INITIAL_NOW - timedelta(minutes=25),
            priority=1400,
        ),
        RawSlurmJob(
            job_id="602",
            node_id="node-3",
            local_username="carol_c",
            partition="cpu",
            qos="normal",
            raw_state="PENDING",
            gpu_count=0,
            cpus=16,
            mem_gb=32.0,
            walltime_limit_minutes=120,
            submitted_at=INITIAL_NOW - timedelta(minutes=20),
            priority=1300,
        ),
        RawSlurmJob(
            job_id="603",
            node_id="node-3",
            local_username="bob",
            partition="main",
            qos="normal",
            raw_state="PENDING",
            gpu_count=1,
            cpus=24,
            mem_gb=46.0,
            walltime_limit_minutes=300,
            submitted_at=INITIAL_NOW - timedelta(minutes=15),
            priority=1200,
        ),
    ]
    app, clock, store, slurm = _make_harness(tmp_path, jobs=jobs)
    try:
        client, bob_tok = _mint_client(app, clock, local_username="bob", nonce="iso-b")
        _, alice_tok = _mint_client(app, clock, local_username="alice", nonce="iso-a")
        _, carol_tok = _mint_client(app, clock, local_username="carol_c", nonce="iso-c")
        bob_h = {"Authorization": f"Bearer {bob_tok}"}
        alice_h = {"Authorization": f"Bearer {alice_tok}"}
        carol_h = {"Authorization": f"Bearer {carol_tok}"}

        # 1. GPU swap 603 -> 601 ignores interleaved CPU-only #602 (adjacent, not multihop)
        prev = client.post(
            "/api/v1/swaps/preview",
            headers=bob_h,
            json={"node_id": "node-3", "requester_job_id": "603", "target_job_id": "601"},
        )
        assert prev.status_code == 200, prev.text
        pdata = prev.json()
        assert pdata["kind"] == "adjacent"
        assert [j["job_id"] for j in pdata["bypassed_jobs"]] == ["601"]
        assert [o["user_id"] for o in pdata["bypassed_owners"]] == ["alice"]

        created = client.post(
            "/api/v1/swaps",
            headers=bob_h,
            json={"node_id": "node-3", "requester_job_id": "603", "target_job_id": "601"},
        )
        assert created.status_code == 200, created.text
        swap_id = created.json()["swap_id"]

        # Carol (owner of CPU-only #602) receives zero swap notifications
        carol_inbox = client.get("/api/v1/inbox", headers=carol_h).json()["messages"]
        assert len(carol_inbox) == 0

        # Alice approves -> #603 overtakes #601 while CPU-only #602 Nice stays untouched (0)
        approved = client.post(
            f"/api/v1/swaps/{swap_id}/respond",
            headers=alice_h,
            json={"decision": "agree"},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "applied"
        assert slurm.get_job("node-3", "602").nice == 0
        assert slurm.get_job("node-3", "603").priority > slurm.get_job("node-3", "601").priority

        # 2. Running-job handover preview for #603 -> #600 also excludes CPU-only #602
        ho_prev = client.post(
            "/api/v1/swaps/preview",
            headers=bob_h,
            json={"node_id": "node-3", "requester_job_id": "603", "target_job_id": "600"},
        )
        assert ho_prev.status_code == 200, ho_prev.text
        hp = ho_prev.json()
        assert hp["kind"] == "running_handover"
        assert "602" not in [j["job_id"] for j in hp["bypassed_jobs"]]
        assert "carol" not in [o["user_id"] for o in hp["bypassed_owners"]]
    finally:
        store.close()


def test_golden_scontrol_edge_cases_cgroup_inactive_file_and_custom_runner_isolation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import subprocess
    import pytest
    from pydantic import ValidationError
    from labrack.node_agent import JobMemoryQueryRequest

    # 1. JobMemoryQueryRequest caps job_ids at 512
    with pytest.raises(ValidationError):
        JobMemoryQueryRequest(job_ids=[str(i) for i in range(513)])

    # 2. cgroup v2 & v1 memory collector subtracts reclaimable inactive_file page cache
    cg_root = tmp_path / "cgroup_stat"
    v2_job = cg_root / "system.slice" / "slurmstepd.scope" / "job_9001"
    v2_job.mkdir(parents=True)
    (v2_job / "memory.current").write_text(str(10 * (1024 ** 3)), encoding="utf-8")
    (v2_job / "memory.stat").write_text(
        f"anon {7 * (1024 ** 3)}\ninactive_file {3 * (1024 ** 3)}\n",
        encoding="utf-8",
    )
    v1_job = cg_root / "memory" / "slurm" / "uid_1001" / "job_9002"
    v1_job.mkdir(parents=True)
    (v1_job / "memory.usage_in_bytes").write_text(str(8 * (1024 ** 3)), encoding="utf-8")
    (v1_job / "memory.stat").write_text(
        f"total_inactive_file {2 * (1024 ** 3)}\n",
        encoding="utf-8",
    )
    mem_map = collect_job_cgroup_memory_gb(["9001", "9002"], cgroup_root=cg_root)
    assert mem_map == {"9001": 7.0, "9002": 6.0}

    # 3. Golden scontrol edge cases:
    #    - scontrol show node WITHOUT CPUSpecList -> os_reserved_cpu_cores == [] (never guessed!)
    #    - Pending GPU job with AllocTRES=(null) falls back to ReqTRES (gpu_count == 2)
    #    - Custom cpu_partition name respected in squeue parsing
    #    - Custom runner without agent_url never reads helper-local /sys/fs/cgroup
    local_cgroup_calls: List[Any] = []

    def _spy_cgroup(job_ids: Any, **kwargs: Any) -> Dict[str, Optional[float]]:
        local_cgroup_calls.append(list(job_ids))
        return {}

    monkeypatch.setattr("labrack.node_agent.collect_job_cgroup_memory_gb", _spy_cgroup)

    def _golden_runner(
        argv: List[str], *, input_text: Optional[str] = None, timeout: float = 10.0
    ) -> subprocess.CompletedProcess[str]:
        cmd = Path(argv[0]).name
        if cmd == "sinfo":
            return subprocess.CompletedProcess(
                argv, 0, "node-3|mixed|8/112/0/120|237568|gpu:rtx6000d:4|none\n", ""
            )
        if cmd == "squeue":
            return subprocess.CompletedProcess(
                argv,
                0,
                "9101|bob|main|normal|PENDING|Resources|8|32G|2:00:00|0:00:00|2026-12-11T09:50:00|N/A|0|1000|(null)\n"
                "9102|alice|cpu_batch|normal|RUNNING|None|8|16G|2:00:00|0:10:00|2026-12-11T09:40:00|2026-12-11T09:40:00|0|1000|(null)\n",
                "",
            )
        if cmd == "scontrol" and "node" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                "NodeName=node-3 CPUTot=128 ThreadsPerCore=2 CoreSpecCount=4 RealMemory=263168 MemSpecLimit=25600 State=MIXED\n",
                "",
            )
        if cmd == "scontrol" and "job" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                "JobId=9101 UserId=bob(1001) Partition=main QOS=normal JobState=PENDING Reason=Resources "
                "NumCPUs=8 AllocTRES=(null) ReqTRES=cpu=8,mem=32G,node=1,billing=8,gres/gpu=2 "
                "SubmitTime=2026-12-11T09:50:00 StartTime=Unknown TimeLimit=02:00:00 RunTime=00:00:00\n"
                "JobId=9102 UserId=alice(1000) Partition=cpu_batch QOS=normal JobState=RUNNING Reason=None "
                "NumCPUs=8 AllocTRES=cpu=8,mem=16G CPU_IDs=0-7 SubmitTime=2026-12-11T09:40:00 "
                "StartTime=2026-12-11T09:40:00 TimeLimit=02:00:00 RunTime=00:10:00\n",
                "",
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    cfg = _make_config()
    cfg.nodes[0].cpu_partition = "cpu_batch"
    adapter = Route2SlurmAdapter(cfg, runner=_golden_runner, clock=MutableClock())

    raw_node = adapter.get_node("node-3")
    assert raw_node.os_reserved_cpus == 8
    assert raw_node.os_reserved_cpu_cores == []

    jobs_by_id = {j.job_id: j for j in adapter.list_jobs("node-3")}
    assert jobs_by_id["9101"].gpu_count == 2
    assert jobs_by_id["9101"].mem_gb == 32.0
    assert jobs_by_id["9101"].allocated_cpu_cores == []
    assert jobs_by_id["9102"].gpu_count == 0
    assert jobs_by_id["9102"].partition == "cpu_batch"
    assert local_cgroup_calls == []

    # Verify FleetService also does NOT guess os_reserved_cpu_cores when adapter reports []
    clock = MutableClock()
    store = OperationalStore(str(tmp_path / "no_guess.db"), clock=clock)
    try:
        app = create_app(
            config=cfg,
            slurm=adapter,
            telemetry=FakeTelemetryAdapter(snapshots=[]),
            notifier=InMemoryPrivateNotifier(),
            store=store,
            identity_verifier=FakeIdentityVerifierAdapter(clock=clock),
            clock=clock,
        )
        client = TestClient(app)
        nd = client.get("/api/v1/nodes/node-3").json()
        assert nd["os_reserved_cpus"] == 8
        assert nd["os_reserved_cpu_cores"] == []
        assert nd["cpu_partition"] == "cpu_batch"
        assert nd["mem_observed_used_gb"] is None
    finally:
        store.close()


def test_cpu_only_walltime_limit_enforced_in_api_and_cli(tmp_path: Path) -> None:
    app, clock, store, _slurm = _make_harness(tmp_path)
    try:
        client, bob_tok = _mint_client(app, clock, local_username="bob", nonce="wall-b")
        headers = {"Authorization": f"Bearer {bob_tok}"}

        # API rejects CPU-only walltime > 1440m (24h)
        r = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "node_id": "node-3",
                "qos": "normal",
                "gpu_count": 0,
                "cpus": 8,
                "walltime_minutes": 1500,
                "work_dir": "/home/bob/prep",
                "command": "python long_prep.py",
            },
        )
        assert r.status_code == 400
        assert "1440m" in r.json()["detail"]

        # CLI also rejects --gpus 0 --time 2d before submission
        from labrack.client import LabApiClient

        def _make_client(_url: str, _token: Optional[str] = None) -> LabApiClient:
            return LabApiClient(base_url="http://testserver", app=app)

        out, err = io.StringIO(), io.StringIO()
        rc = lab_cli_main(
            [
                "run",
                "--node",
                "node-3",
                "--gpus",
                "0",
                "--cpus",
                "4",
                "--time",
                "2d",
                "--dry-run",
                "--",
                "python",
                "long_prep.py",
            ],
            client_factory=_make_client,
            stdout=out,
            stderr=err,
        )
        assert rc != 0
        assert "1440m" in err.getvalue()
    finally:
        store.close()


def test_stale_offline_node_mem_observed_is_null_and_fairshare_contention_is_per_pool(
    tmp_path: Path,
) -> None:
    # 1. Stale telemetry -> mem_observed_used_gb is None (never 0.0)
    clock = MutableClock()
    cfg = _make_config(fairshare_cpu_ram_weight=0.2)
    jobs = [
        RawSlurmJob(
            job_id="701",
            node_id="node-3",
            local_username="alice",
            partition="cpu",
            qos="normal",
            raw_state="RUNNING",
            gpu_count=0,
            cpus=60,
            mem_gb=116.0,
            walltime_limit_minutes=300,
            elapsed_minutes=5,
            submitted_at=clock.current - timedelta(minutes=10),
            started_at=clock.current - timedelta(minutes=5),
        ),
        # Only a GPU job is pending (different resource pool from Alice's CPU-only running job!)
        RawSlurmJob(
            job_id="702",
            node_id="node-3",
            local_username="bob",
            partition="main",
            qos="normal",
            raw_state="PENDING",
            gpu_count=1,
            cpus=24,
            mem_gb=46.0,
            walltime_limit_minutes=300,
            submitted_at=clock.current - timedelta(minutes=5),
            priority=1200,
        ),
    ]
    slurm = FakeSlurmAdapter(
        allow_all_paths=True,
        nodes=[
            RawSlurmNode(
                node_id="node-3",
                slurm_state="mixed",
                cpus_total=120,
                cpus_allocated=60,
                mem_total_gb=232.0,
                mem_allocated_gb=116.0,
                gpus_total=4,
                gpus_allocated=0,
                os_reserved_cpus=8,
                os_reserved_cpu_cores=[],
                os_reserved_mem_gb=25.0,
            )
        ],
        jobs=jobs,
        clock=clock,
    )
    stale_telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-3",
                sampled_at=clock.current - timedelta(minutes=10),
                cpu_observed_pct=20.0,
                mem_observed_used_gb=64.0,
                mem_total_gb=257.0,
                gpus=[],
            )
        ]
    )
    store = OperationalStore(str(tmp_path / "stale_fs.db"), clock=clock)
    try:
        app = create_app(
            config=cfg,
            slurm=slurm,
            telemetry=stale_telemetry,
            notifier=InMemoryPrivateNotifier(),
            store=store,
            identity_verifier=FakeIdentityVerifierAdapter(clock=clock),
            clock=clock,
        )
        client = TestClient(app)
        nd = client.get("/api/v1/nodes/node-3").json()
        assert nd["health"] == "stale"
        assert nd["mem_observed_used_gb"] is None

        # 2. Fairshare contention is per-pool:
        #    Alice's CPU-only running job sees NO pending CPU-only peers -> c_idle = 0.5 (uncontested)
        #    60/120 share = 0.5, weight = 0.2, c_idle = 0.5 -> 0.05 GPU-equivalent minutes
        recorded = app.state.fairshare_service.record_slice(now=clock.current)
        assert recorded == 1
        acc = store.get_fairshare_accumulator("alice")
        assert acc is not None
        assert abs(acc.decayed_gpu_minutes - 0.05) < 1e-6
    finally:
        store.close()
