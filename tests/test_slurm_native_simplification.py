"""Regression tests for Slurm-first defaults, partition caching, poll deduplication, and pool ranking."""

from __future__ import annotations

import io
import logging
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest
from fastapi.testclient import TestClient

from labrack.adapters.fake_notifier import InMemoryPrivateNotifier
from labrack.adapters.fake_slurm import FakeSlurmAdapter
from labrack.adapters.fake_telemetry import FakeTelemetryAdapter
from labrack.adapters.slurm_route2 import Route2SlurmAdapter
from labrack.api.app import create_app
from labrack.cli import main as lab_cli_main
from labrack.client import LabApiClient
from labrack.config import HelperConfig, load_config
from labrack.models import (
    RawGpuTelemetry,
    RawJobSubmission,
    RawNodeTelemetry,
    RawPartitionDefaults,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
)
from labrack.node_agent import create_node_agent_app
from labrack.services.fleet import FleetService
from labrack.services.jobs import JobsService
from labrack.store import OperationalStore

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
INITIAL_NOW = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)


class MutableClock:
    def __init__(self, current: datetime = INITIAL_NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: Any) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _cp(
    argv: Sequence[str], *, returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=list(argv), returncode=returncode, stdout=stdout, stderr=stderr
    )


def _fresh_telemetry(node_id: str, now: datetime, gpu_count: int = 3) -> RawNodeTelemetry:
    return RawNodeTelemetry(
        node_id=node_id,
        sampled_at=now,
        cpu_observed_pct=15.0,
        mem_observed_used_gb=32.0,
        mem_total_gb=480.0,
        gpus=[
            RawGpuTelemetry(
                index=i,
                model="RTX 6000 Ada",
                compute_utilization_pct=0.0,
                memory_controller_pct=0.0,
                vram_used_gb=0.1,
                vram_total_gb=48.0,
                power_watts=25.0,
                power_limit_watts=300.0,
            )
            for i in range(gpu_count)
        ],
    )


# ---------------------------------------------------------------------------
# Slurm-first default dispatch & partition cache preview
# ---------------------------------------------------------------------------


def test_slurm_first_gpu_and_cpu_only_flag_omission_local_and_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    node_cfg = cfg.get_node("node-2")
    assert node_cfg is not None
    clock = MutableClock()

    # 1. Local Route2SlurmAdapter sbatch argv checks
    captured_local: List[List[str]] = []

    def local_runner(_node_id: str, argv: Sequence[str], _timeout: float):
        captured_local.append(list(argv))
        cmd = Path(argv[0]).name
        if cmd == "sbatch":
            return _cp(argv, stdout="9001\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(
                argv,
                stdout=(
                    "JobId=9001 UserId=bob_lab(1002) Partition=main QOS=normal "
                    "JobState=PENDING Reason=Resources NumCPUs=6 "
                    "ReqTRES=cpu=6,mem=46080M,node=1,gres/gpu=1 "
                    "SubmitTime=2026-12-12T12:00:00 TimeLimit=04:00:00 RunTime=00:00:00\n"
                ),
            )
        return _cp(argv)

    local_adapter = Route2SlurmAdapter(cfg, runner=local_runner, clock=clock)

    # GPU job omitting cpus & mem_gb -> neither flag emitted, Slurm readback honored (6 CPU, 45 GB)
    job_gpu = local_adapter.submit_job(
        RawJobSubmission(
            node_id="node-2",
            local_username="bob_lab",
            partition="main",
            qos="normal",
            gpu_count=1,
            cpus=None,
            mem_gb=None,
            walltime_limit_minutes=240,
            work_dir="/home/bob_lab/work",
            script_path="/home/bob_lab/work/train_with_directives.sh",
        )
    )
    sbatch_gpu = [c for c in captured_local if Path(c[0]).name == "sbatch"][0]
    assert "--gpus=1" in sbatch_gpu
    assert not any(tok.startswith("--cpus-per-task=") for tok in sbatch_gpu)
    assert not any(tok.startswith("--mem=") for tok in sbatch_gpu)
    assert sbatch_gpu[-1] == "/home/bob_lab/work/train_with_directives.sh"
    assert job_gpu.cpus == 6
    assert job_gpu.mem_gb == 45.0

    # GPU job with single override (cpus only, mem omitted)
    captured_local.clear()
    local_adapter.submit_job(
        RawJobSubmission(
            node_id="node-2",
            local_username="bob_lab",
            partition="main",
            qos="normal",
            gpu_count=1,
            cpus=12,
            mem_gb=None,
            walltime_limit_minutes=240,
            work_dir="/home/bob_lab/work",
            command="python train.py",
        )
    )
    sbatch_partial = [c for c in captured_local if Path(c[0]).name == "sbatch"][0]
    assert "--cpus-per-task=12" in sbatch_partial
    assert not any(tok.startswith("--mem=") for tok in sbatch_partial)

    # CPU-only job with helpful default cpus=4 and omitted mem_gb -> emits --cpus-per-task=4, omits --mem & --gpus
    captured_local.clear()
    local_adapter.submit_job(
        RawJobSubmission(
            node_id="node-2",
            local_username="bob_lab",
            partition="cpu",
            qos="normal",
            gpu_count=0,
            cpus=4,
            mem_gb=None,
            walltime_limit_minutes=120,
            work_dir="/home/bob_lab/work",
            command="python prep.py",
        )
    )
    sbatch_cpu = [c for c in captured_local if Path(c[0]).name == "sbatch"][0]
    assert "--partition=cpu" in sbatch_cpu
    assert not any(tok.startswith("--gpus=") for tok in sbatch_cpu)
    assert "--cpus-per-task=4" in sbatch_cpu
    assert not any(tok.startswith("--mem=") for tok in sbatch_cpu)

    # CPU-only job with explicit mem override -> emits both --cpus-per-task and --mem
    captured_local.clear()
    local_adapter.submit_job(
        RawJobSubmission(
            node_id="node-2",
            local_username="bob_lab",
            partition="cpu",
            qos="normal",
            gpu_count=0,
            cpus=4,
            mem_gb=16.0,
            walltime_limit_minutes=120,
            work_dir="/home/bob_lab/work",
            command="python prep.py",
        )
    )
    sbatch_cpu_mem = [c for c in captured_local if Path(c[0]).name == "sbatch"][0]
    assert "--cpus-per-task=4" in sbatch_cpu_mem
    assert "--mem=16384M" in sbatch_cpu_mem

    # 2. Agent /slurm/sbatch path omits --cpus-per-task and --mem when unset
    captured_agent: List[List[str]] = []

    def agent_runner(argv: Sequence[str], _stdin: Optional[str], _timeout: float):
        captured_agent.append(list(argv))
        if "sbatch" in argv:
            return _cp(argv, stdout="9010\n")
        return _cp(argv, stdout="")

    agent_app = create_node_agent_app(
        config=cfg,
        node_id="node-2",
        hmac_secret="test-hmac",
        agent_token="agent-tok",
        runner=agent_runner,
        username_to_uid=lambda u: 1002 if u == "bob_lab" else 1001,
    )
    node_cfg.agent_url = "http://agent-node2.test"
    node_cfg.agent_token_env = "TEST_AGENT_SLURM_FIRST_TOK"
    monkeypatch.setenv("TEST_AGENT_SLURM_FIRST_TOK", "agent-tok")
    agent_client = TestClient(agent_app)
    remote_adapter = Route2SlurmAdapter(cfg, http_client=agent_client, clock=clock)

    remote_adapter.submit_job(
        RawJobSubmission(
            node_id="node-2",
            local_username="bob_lab",
            partition="main",
            qos="normal",
            gpu_count=2,
            cpus=None,
            mem_gb=None,
            walltime_limit_minutes=180,
            work_dir="/home/bob_lab/work",
            command="python train.py",
        )
    )
    agent_sbatch = [c for c in captured_agent if "sbatch" in c][0]
    assert "--gpus=2" in agent_sbatch
    assert not any(tok.startswith("--cpus-per-task=") for tok in agent_sbatch)
    assert not any(tok.startswith("--mem=") for tok in agent_sbatch)


def test_delayed_readback_and_fast_completion_never_resubmit_and_retain_job_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    clock = MutableClock()
    sbatch_calls = 0

    def delayed_runner(_node_id: str, argv: Sequence[str], _timeout: float):
        nonlocal sbatch_calls
        cmd = Path(argv[0]).name
        if cmd == "sbatch":
            sbatch_calls += 1
            return _cp(argv, stdout="7777\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(argv, returncode=1, stderr="Invalid job id specified")
        if cmd == "scontrol" and argv[1:3] == ["show", "partition"]:
            return _cp(
                argv,
                stdout=(
                    "PartitionName=main DefCpuPerGPU=6 DefMemPerGPU=46080 MaxTime=7-00:00:00\n"
                    "PartitionName=cpu DefMemPerCPU=2048 MaxCPUsPerNode=12 MaxTime=1-00:00:00\n"
                ),
            )
        return _cp(argv)

    adapter = Route2SlurmAdapter(cfg, runner=delayed_runner, clock=clock)
    # Prime partition cache first
    assert adapter.get_partition_defaults("node-2", "main") is not None

    with caplog.at_level(logging.INFO):
        job = adapter.submit_job(
            RawJobSubmission(
                node_id="node-2",
                local_username="bob_lab",
                partition="main",
                qos="normal",
                gpu_count=2,
                cpus=None,
                mem_gb=None,
                walltime_limit_minutes=120,
                work_dir="/home/bob_lab/work",
                command="python quick.py",
            )
        )
    assert sbatch_calls == 1
    assert job.job_id == "7777"
    assert job.cpus == 12
    assert job.mem_gb == 90.0
    assert any("7777" in rec.message and "validated resource estimates" in rec.message for rec in caplog.records)

    # Readback raising AdapterError (transient scontrol error) also retains job_id and does not resubmit
    def error_readback_runner(_node_id: str, argv: Sequence[str], _timeout: float):
        nonlocal sbatch_calls
        cmd = Path(argv[0]).name
        if cmd == "sbatch":
            sbatch_calls += 1
            return _cp(argv, stdout="7778\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(argv, returncode=1, stderr="slurm_load_jobs error: Socket timed out")
        return _cp(argv)

    adapter2 = Route2SlurmAdapter(cfg, runner=error_readback_runner, clock=clock)
    job2 = adapter2.submit_job(
        RawJobSubmission(
            node_id="node-2",
            local_username="bob_lab",
            partition="main",
            qos="normal",
            gpu_count=1,
            cpus=None,
            mem_gb=None,
            walltime_limit_minutes=60,
            work_dir="/home/bob_lab/work",
            command="python quick2.py",
        )
    )
    assert sbatch_calls == 2
    assert job2.job_id == "7778"
    assert job2.cpus == cfg.get_node("node-2").default_cpus_per_gpu
    assert job2.mem_gb == float(cfg.get_node("node-2").default_mem_gb_per_gpu)


def test_partition_defaults_cache_preview_ttl_invalidation_and_agent_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    node2 = cfg.get_node("node-2")
    assert node2 is not None
    clock = MutableClock()
    part_queries = 0
    def_cpu_val = 6

    def runner(_node_id: str, argv: Sequence[str], _timeout: float):
        nonlocal part_queries
        cmd = Path(argv[0]).name
        if cmd == "sinfo":
            return _cp(argv, stdout="node-2|idle|0/30/0/30|491520|gpu:rtx6000ada:3|none\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "node"]:
            return _cp(
                argv,
                stdout=(
                    "NodeName=node-2 State=IDLE CPUTot=32 CPUAlloc=0 CoreSpecCount=1 "
                    "ThreadsPerCore=2 MemSpecLimit=35840 AllocTRES=\n"
                ),
            )
        if cmd == "scontrol" and argv[1:3] == ["show", "partition"]:
            part_queries += 1
            return _cp(
                argv,
                stdout=(
                    f"PartitionName=main DefCpuPerGPU={def_cpu_val} DefMemPerGPU=46080 "
                    "DefMemPerCPU=UNLIMITED MaxTime=7-00:00:00\n"
                    "PartitionName=cpu DefMemPerCPU=2048 MaxCPUsPerNode=12 MaxTime=1-00:00:00\n"
                ),
            )
        if cmd == "squeue":
            return _cp(argv, stdout="")
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(argv, stdout="")
        if cmd == "scontrol" and argv[1:3] == ["show", "reservation"]:
            return _cp(argv, stdout="No reservations in the system\n")
        return _cp(argv)

    adapter = Route2SlurmAdapter(
        cfg, runner=runner, clock=clock, partition_cache_ttl_seconds=300.0
    )
    telemetry = FakeTelemetryAdapter(
        snapshots=[_fresh_telemetry("node-2", clock.current, gpu_count=3)]
    )
    fleet_svc = FleetService(cfg, adapter, telemetry, clock=clock)

    # First poll queries scontrol show partition -o once and caches both main & cpu
    view1 = fleet_svc.get_node_status("node-2")
    assert view1 is not None
    assert view1.default_cpus_per_gpu == 6
    assert view1.default_mem_gb_per_gpu == 45.0
    assert view1.default_mem_gb_per_cpu == 2.0
    assert part_queries == 1

    # Subsequent dashboard polls within TTL hit cache -> 0 extra partition queries
    clock.advance(seconds=10)
    telemetry.put_snapshot(_fresh_telemetry("node-2", clock.current, gpu_count=3))
    view2 = fleet_svc.get_node_status("node-2")
    assert view2 is not None
    assert view2.default_cpus_per_gpu == 6
    assert part_queries == 1

    # Explicit invalidation (e.g. reload) triggers fresh query
    def_cpu_val = 10
    adapter.invalidate_partition_cache("node-2")
    view3 = fleet_svc.get_node_status("node-2")
    assert view3 is not None
    assert view3.default_cpus_per_gpu == 10
    assert part_queries == 2

    # TTL expiry refreshes automatically
    def_cpu_val = 8
    clock.advance(seconds=301)
    telemetry.put_snapshot(_fresh_telemetry("node-2", clock.current, gpu_count=3))
    view4 = fleet_svc.get_node_status("node-2")
    assert view4 is not None
    assert view4.default_cpus_per_gpu == 8
    assert part_queries == 3

    # Agent /slurm/scontrol-partitions endpoint works end-to-end
    def agent_cmd_runner(argv: Sequence[str], _stdin: Optional[str], _timeout: float):
        if argv[1:3] == ["show", "partition"]:
            return _cp(
                argv,
                stdout="PartitionName=main DefCpuPerGPU=6 DefMemPerGPU=49152\n",
            )
        return _cp(argv)

    agent_app = create_node_agent_app(
        config=cfg,
        node_id="node-2",
        hmac_secret="test-hmac",
        agent_token="agent-part-tok",
        runner=agent_cmd_runner,
        username_to_uid=lambda _u: 1002,
    )
    node2.agent_url = "http://agent-node2.test"
    node2.agent_token_env = "TEST_AGENT_PART_TOK"
    monkeypatch.setenv("TEST_AGENT_PART_TOK", "agent-part-tok")
    remote_adapter = Route2SlurmAdapter(
        cfg, http_client=TestClient(agent_app), clock=clock
    )
    remote_defs = remote_adapter.get_partition_defaults("node-2", "main")
    assert remote_defs is not None
    assert remote_defs.def_cpu_per_gpu == 6
    assert remote_defs.def_mem_gb_per_gpu == 48.0


def test_jobs_service_keeps_omitted_fields_unset_and_preserves_explicit_template_replay(
    tmp_path: Path,
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    clock = MutableClock()
    store = OperationalStore(tmp_path / "state.db", clock=clock)
    try:
        slurm = FakeSlurmAdapter(
            nodes=[
                RawSlurmNode(
                    node_id="node-2",
                    slurm_state="idle",
                    cpus_total=30,
                    cpus_allocated=0,
                    mem_total_gb=480.0,
                    mem_allocated_gb=0.0,
                    gpus_total=3,
                    gpus_allocated=0,
                )
            ],
            partition_defaults={
                ("node-2", "main"): RawPartitionDefaults(
                    partition="main",
                    def_cpu_per_gpu=6,
                    def_mem_gb_per_gpu=128.0,
                ),
                ("node-2", "cpu"): RawPartitionDefaults(
                    partition="cpu",
                    def_mem_gb_per_cpu=2.0,
                ),
            },
            allow_all_paths=True,
            clock=clock,
        )
        svc = JobsService(config=cfg, slurm=slurm, store=store, clock=clock)

        from labrack.schemas.jobs import JobRerunRequest, JobSubmitRequest

        # 1. GPU job with omitted cpus/mem -> dispatched with cpus=None, mem_gb=None;
        # Slurm applies DefCpuPerGPU=6 -> 12 CPUs for 2 GPUs
        res_gpu = svc.submit_job(
            "bob",
            JobSubmitRequest(
                node_id="node-2",
                gpu_count=2,
                work_dir="/home/bob_lab/work",
                command="python train.py",
            ),
            source="cli",
        )
        assert slurm.submitted_requests[-1].cpus is None
        assert slurm.submitted_requests[-1].mem_gb is None
        assert res_gpu.cpus == 12
        assert res_gpu.mem_gb == 256.0
        assert res_gpu.proportional_defaults_applied is True

        # 2. CPU-only job with omitted cpus/mem -> cpus=4 dispatched, mem_gb=None dispatched
        res_cpu = svc.submit_job(
            "bob",
            JobSubmitRequest(
                node_id="node-2",
                gpu_count=0,
                work_dir="/home/bob_lab/work",
                command="python prep.py",
            ),
            source="cli",
        )
        assert slurm.submitted_requests[-1].cpus == 4
        assert slurm.submitted_requests[-1].mem_gb is None
        assert res_cpu.cpus == 4
        assert res_cpu.mem_gb == 8.0

        # 3. Explicit template values preserved on replay without overrides
        res_exp = svc.submit_job(
            "bob",
            JobSubmitRequest(
                node_id="node-2",
                gpu_count=1,
                cpus=10,
                mem_gb=64.0,
                work_dir="/home/bob_lab/work",
                command="python custom.py",
            ),
            source="cli",
        )
        assert slurm.submitted_requests[-1].cpus == 10
        assert slurm.submitted_requests[-1].mem_gb == 64.0

        replay = svc.rerun_template("bob", res_exp.template_id, JobRerunRequest(), source="cli")
        assert slurm.submitted_requests[-1].cpus == 10
        assert slurm.submitted_requests[-1].mem_gb == 64.0
        assert replay.cpus == 10
        assert replay.mem_gb == 64.0

        # Changing gpu_count in rerun clears explicit defaults so Slurm applies new GPU defaults
        replay_2gpu = svc.rerun_template(
            "bob", res_exp.template_id, JobRerunRequest(gpu_count=2), source="cli"
        )
        assert slurm.submitted_requests[-1].cpus is None
        assert slurm.submitted_requests[-1].mem_gb is None
        assert replay_2gpu.cpus == 12
        assert replay_2gpu.mem_gb == 256.0
    finally:
        store.close()


# ---------------------------------------------------------------------------
# AllocTRES parsing, 1x list_jobs() per poll, and reservation copy
# ---------------------------------------------------------------------------


def test_alloc_tres_parsing_dedups_typed_gpus_and_reuses_same_poll_snapshot() -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    clock = MutableClock()
    dispatch_counts: Dict[str, int] = {"squeue": 0, "sinfo": 0, "node": 0, "res": 0}
    node_stdout = (
        "NodeName=other-host State=IDLE AllocTRES=cpu=99,mem=999G,gres/gpu=8\n"
        "NodeName=node-2 State=MIXED CPUTot=32 CPUAlloc=12 CoreSpecCount=1 "
        "ThreadsPerCore=2 MemSpecLimit=35840 "
        "AllocTRES=cpu=12,mem=92160M,gres/gpu=2,gres/gpu:rtx6000ada=2\n"
    )
    res_stdout = (
        "ReservationName=partial-res StartTime=2026-12-12T11:00:00 "
        "EndTime=2026-12-12T20:00:00 Users=bob_lab Nodes=node-2 "
        "Flags=IGNORE_JOBS TRES=gres/gpu=1\n"
    )
    squeue_stdout = (
        "401|alice|main|normal|RUNNING|None|12|90G|04:00:00|00:30:00|2026-12-12T11:00:00|2026-12-12T11:30:00|0|1000|(null)\n"
    )
    scontrol_job_stdout = (
        "JobId=401 UserId=alice(1001) Partition=main QOS=normal JobState=RUNNING Reason=None "
        "NumCPUs=12 AllocTRES=cpu=12,mem=90G,gres/gpu=2 GRES_IDX=gpu:rtx6000ada:2(IDX:0-1) "
        "SubmitTime=2026-12-12T11:00:00 StartTime=2026-12-12T11:30:00 TimeLimit=04:00:00 RunTime=00:30:00\n"
    )

    def runner(_node_id: str, argv: Sequence[str], _timeout: float):
        cmd = Path(argv[0]).name
        if cmd == "sinfo":
            dispatch_counts["sinfo"] += 1
            return _cp(argv, stdout="node-2|mixed|12/18/0/30|491520|gpu:rtx6000ada:3|none\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "node"]:
            dispatch_counts["node"] += 1
            return _cp(argv, stdout=node_stdout)
        if cmd == "squeue":
            dispatch_counts["squeue"] += 1
            return _cp(argv, stdout=squeue_stdout)
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(argv, stdout=scontrol_job_stdout)
        if cmd == "scontrol" and argv[1:3] == ["show", "reservation"]:
            dispatch_counts["res"] += 1
            return _cp(argv, stdout=res_stdout)
        if cmd == "scontrol" and argv[1:3] == ["show", "partition"]:
            return _cp(argv, stdout="PartitionName=main DefCpuPerGPU=6 DefMemPerGPU=131072\n")
        return _cp(argv)

    adapter = Route2SlurmAdapter(cfg, runner=runner, clock=clock)

    # 1. Direct get_node() parses matching row AllocTRES without double counting and makes 0 squeue calls
    raw_node = adapter.get_node("node-2")
    assert raw_node.allocation_data_known is True
    assert raw_node.gpus_allocated == 2
    assert raw_node.mem_allocated_gb == 90.0
    assert raw_node.os_reserved_cpus == 2
    assert raw_node.os_reserved_mem_gb == 35.0
    assert dispatch_counts["squeue"] == 0

    # 2. FleetService poll with partial reservation executes squeue (list_jobs) EXACTLY ONCE
    dispatch_counts["squeue"] = 0
    telemetry = FakeTelemetryAdapter(
        snapshots=[_fresh_telemetry("node-2", clock.current, gpu_count=3)]
    )
    fleet_svc = FleetService(cfg, adapter, telemetry, clock=clock)
    view = fleet_svc.get_node_status("node-2")
    assert view is not None
    assert view.health == "online"
    assert dispatch_counts["squeue"] == 1
    assert view.busy_gpu_count == 2
    assert view.reserved_gpu_count == 1
    assert view.free_gpu_count == 0

    # 3. list_reservations with explicit empty snapshot jobs=[] does NOT call list_jobs()
    dispatch_counts["squeue"] = 0
    res_empty = adapter.list_reservations("node-2", jobs=[])
    assert len(res_empty) == 1
    assert res_empty[0].gpu_indices == [0]
    assert dispatch_counts["squeue"] == 0

    # 4. Standalone list_reservations(node_id) (jobs=None) still reads jobs to honor running indices
    dispatch_counts["squeue"] = 0
    res_standalone = adapter.list_reservations("node-2")
    assert len(res_standalone) == 1
    assert dispatch_counts["squeue"] == 1

    # 5. Missing/malformed AllocTRES falls back to same poll's allocated jobs (including COMPLETING)
    node_stdout = "NodeName=node-2 State=MIXED CPUTot=32 CPUAlloc=12 AllocTRES=gres/gpu=BAD_INT\n"
    squeue_stdout = (
        "402|alice|main|normal|COMPLETING|None|12|90G|04:00:00|00:30:00|2026-12-12T11:00:00|2026-12-12T11:30:00|0|1000|(null)\n"
    )
    scontrol_job_stdout = (
        "JobId=402 UserId=alice(1001) Partition=main QOS=normal JobState=COMPLETING Reason=None "
        "NumCPUs=12 AllocTRES=cpu=12,mem=90G,gres/gpu=2 GRES_IDX=gpu:rtx6000ada:2(IDX:0-1) "
        "SubmitTime=2026-12-12T11:00:00 StartTime=2026-12-12T11:30:00 TimeLimit=04:00:00 RunTime=00:30:00\n"
    )
    res_stdout = "No reservations in the system\n"
    dispatch_counts["squeue"] = 0
    view_fallback = fleet_svc.get_node_status("node-2")
    assert view_fallback is not None
    assert view_fallback.health == "online"
    assert dispatch_counts["squeue"] == 1
    assert view_fallback.busy_gpu_count == 2
    assert view_fallback.free_gpu_count == 1
    assert view_fallback.host_resources.reserved_mem_gb == 90.0
    assert view_fallback.running_jobs[0].enforceable_limit is not None
    assert view_fallback.running_jobs[0].enforceable_limit.gpu_count == 2
    assert view_fallback.running_jobs[0].enforceable_limit.cpus == 12
    assert view_fallback.running_jobs[0].enforceable_limit.mem_gb == 90.0

    # 5b. Under malformed node TRES, a complete CPU-only allocation in the configured cpu partition
    # is valid without a GPU TRES key, while an incomplete main-partition row without GPU TRES is not.
    squeue_stdout = (
        "403|alice|cpu|normal|RUNNING|None|12|24G|04:00:00|00:10:00|2026-12-12T11:50:00|2026-12-12T11:50:00|0|1000|(null)\n"
    )
    scontrol_job_stdout = (
        "JobId=403 UserId=alice(1001) Partition=cpu QOS=normal JobState=RUNNING Reason=None "
        "NumCPUs=12 AllocTRES=cpu=12,mem=24G CPU_IDs=0-11 "
        "SubmitTime=2026-12-12T11:50:00 StartTime=2026-12-12T11:50:00 TimeLimit=04:00:00 RunTime=00:10:00\n"
    )
    dispatch_counts["squeue"] = 0
    view_cpu_ok = fleet_svc.get_node_status("node-2")
    assert view_cpu_ok is not None
    assert dispatch_counts["squeue"] == 1
    assert view_cpu_ok.free_gpu_count == 3
    assert view_cpu_ok.host_resources.reserved_mem_gb == 24.0
    assert view_cpu_ok.running_jobs[0].enforceable_limit is not None
    assert view_cpu_ok.running_jobs[0].enforceable_limit.gpu_count == 0

    squeue_stdout = (
        "404|alice|main|normal|RUNNING|None|12|24G|04:00:00|00:10:00|2026-12-12T11:50:00|2026-12-12T11:50:00|0|1000|(null)\n"
    )
    scontrol_job_stdout = (
        "JobId=404 UserId=alice(1001) Partition=main QOS=normal JobState=RUNNING Reason=None "
        "NumCPUs=12 AllocTRES=cpu=12,mem=24G "
        "SubmitTime=2026-12-12T11:50:00 StartTime=2026-12-12T11:50:00 TimeLimit=04:00:00 RunTime=00:10:00\n"
    )
    view_main_incomplete = fleet_svc.get_node_status("node-2")
    assert view_main_incomplete is not None
    assert view_main_incomplete.free_gpu_count == 0
    assert view_main_incomplete.host_resources.reserved_mem_gb is None
    assert view_main_incomplete.running_jobs[0].enforceable_limit is None

    # 6. Contradictory/unreliable allocation data (malformed AllocTRES + sinfo CPUAlloc>0 + empty jobs)
    # marks capacity unknown and NEVER infers free GPUs
    squeue_stdout = ""
    scontrol_job_stdout = ""
    dispatch_counts["squeue"] = 0
    view_unknown = fleet_svc.get_node_status("node-2")
    assert view_unknown is not None
    assert dispatch_counts["squeue"] == 1
    assert view_unknown.free_gpu_count == 0
    assert view_unknown.unavailable_gpu_count == 3
    assert view_unknown.host_resources.reserved_mem_gb is None


def test_partial_and_whole_node_reservation_approval_notification_copy(
    tmp_path: Path,
) -> None:
    from labrack.schemas.admin import ReservationRequestCreate
    from labrack.services.admin import AdminService
    from labrack.services.notifications import NotificationService

    cfg = load_config(EXAMPLE_CONFIG_PATH)
    clock = MutableClock()
    store = OperationalStore(tmp_path / "admin.db", clock=clock)
    notifier = InMemoryPrivateNotifier()
    try:
        slurm = FakeSlurmAdapter(
            nodes=[
                RawSlurmNode(
                    node_id="node-2",
                    slurm_state="idle",
                    cpus_total=30,
                    cpus_allocated=0,
                    mem_total_gb=480.0,
                    mem_allocated_gb=0.0,
                    gpus_total=3,
                    gpus_allocated=0,
                ),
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
            clock=clock,
        )
        notifs = NotificationService(
            config=cfg, store=store, notifier=notifier, slurm=slurm, clock=clock
        )
        admin_svc = AdminService(
            config=cfg, slurm=slurm, store=store, notifications=notifs, clock=clock
        )

        # Partial reservation (2 GPUs on node-2) -> copy reports "for 2 GPU(s)", never synthetic indices
        req_partial = admin_svc.submit_reservation_request(
            "bob",
            ReservationRequestCreate(
                node_id="node-2",
                gpu_count=2,
                whole_node=False,
                duration_hours=6,
                reason="Ablation sprint",
            ),
        )
        notifier.clear()
        admin_svc.approve_request("alice", req_partial.request_id)
        bob_msgs = notifier.messages_for("bob")
        assert len(bob_msgs) == 1
        assert "for 2 GPU(s)" in bob_msgs[0].body
        assert "GPUs [" not in bob_msgs[0].body

        # Whole-node reservation on node-3 -> copy reports "for the whole workstation"
        req_whole = admin_svc.submit_reservation_request(
            "bob",
            ReservationRequestCreate(
                node_id="node-3",
                gpu_count=4,
                whole_node=True,
                duration_hours=12,
                reason="Full-node benchmark",
            ),
        )
        notifier.clear()
        admin_svc.approve_request("alice", req_whole.request_id)
        bob_whole = notifier.messages_for("bob")
        assert len(bob_whole) == 1
        assert "for the whole workstation" in bob_whole[0].body
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Dev lease policy limit, error translation, same-pool ranking, cleanup
# ---------------------------------------------------------------------------


def test_cli_dev_lease_limit_uses_configured_policy_on_dry_run_and_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LABRACK_LOCAL_NODE", "node-2")
    monkeypatch.setenv("LABGPU_CONFIG_DIR", str(tmp_path / "cfg"))
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    cfg.policy.dev_qos_max_walltime_minutes = 90
    clock = MutableClock()
    store = OperationalStore(tmp_path / "dev_limit.db", clock=clock)
    try:
        slurm = FakeSlurmAdapter(
            nodes=[
                RawSlurmNode(
                    node_id="node-2",
                    slurm_state="idle",
                    cpus_total=30,
                    cpus_allocated=0,
                    mem_total_gb=480.0,
                    mem_allocated_gb=0.0,
                    gpus_total=3,
                    gpus_allocated=0,
                )
            ],
            clock=clock,
        )
        telemetry = FakeTelemetryAdapter(
            snapshots=[_fresh_telemetry("node-2", clock.current, gpu_count=3)]
        )
        app = create_app(
            config=cfg,
            slurm=slurm,
            telemetry=telemetry,
            notifier=InMemoryPrivateNotifier(),
            clock=clock,
            store=store,
            static_dir=None,
        )

        def _make_client(_u: Optional[str], _t: Optional[str]) -> LabApiClient:
            return LabApiClient(base_url="http://testserver", app=app)

        invoked: List[List[str]] = []

        def _fake_runner(argv: List[str]) -> int:
            invoked.append(argv)
            return 0

        # At limit (90m): passes on both --dry-run and live path
        out_ok, err_ok = io.StringIO(), io.StringIO()
        rc_ok_dry = lab_cli_main(
            ["dev", "--node", "node-2", "--time", "90m", "--dry-run"],
            client_factory=_make_client,
            subprocess_runner=_fake_runner,
            stdout=out_ok,
            stderr=err_ok,
        )
        assert rc_ok_dry == 0, err_ok.getvalue()
        assert "--time=01:30:00" in out_ok.getvalue()

        rc_ok_live = lab_cli_main(
            ["dev", "--node", "node-2", "--time", "90m"],
            client_factory=_make_client,
            subprocess_runner=_fake_runner,
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )
        assert rc_ok_live == 0
        assert len(invoked) == 1

        # One minute over (91m): rejected on BOTH --dry-run and live path
        for extra_flags in (["--dry-run"], []):
            err_over = io.StringIO()
            rc_over = lab_cli_main(
                ["dev", "--node", "node-2", "--time", "91m", *extra_flags],
                client_factory=_make_client,
                subprocess_runner=_fake_runner,
                stdout=io.StringIO(),
                stderr=err_over,
            )
            assert rc_over != 0
            assert "90m" in err_over.getvalue()
        assert len(invoked) == 1
    finally:
        store.close()


def test_submit_adapter_error_translation_and_status_code_separation(
    tmp_path: Path,
) -> None:
    from labrack.adapters.ports import AdapterError, NodePrivilegeError
    from labrack.schemas.jobs import JobSubmitRequest
    from labrack.services.jobs import (
        JobForbiddenError,
        JobUnavailableError,
        JobValidationError,
    )

    cfg = load_config(EXAMPLE_CONFIG_PATH)
    clock = MutableClock()
    store = OperationalStore(tmp_path / "err_trans.db", clock=clock)

    class FailingSubmitSlurm(FakeSlurmAdapter):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.next_error: Optional[Exception] = None

        def submit_job(self, submission: RawJobSubmission) -> RawSlurmJob:
            if self.next_error is not None:
                err = self.next_error
                self.next_error = None
                raise err
            return super().submit_job(submission)

    try:
        node_state = RawSlurmNode(
            node_id="node-2",
            slurm_state="idle",
            cpus_total=30,
            cpus_allocated=0,
            mem_total_gb=480.0,
            mem_allocated_gb=0.0,
            gpus_total=3,
            gpus_allocated=0,
        )
        slurm = FailingSubmitSlurm(nodes=[node_state], allow_all_paths=True, clock=clock)
        svc = JobsService(config=cfg, slurm=slurm, store=store, clock=clock)

        base_req = JobSubmitRequest(
            node_id="node-2",
            gpu_count=1,
            walltime_minutes=120,
            work_dir="/home/bob_lab/work",
            command="python train.py",
        )

        # 1. QOSMaxSubmitJobPerUserLimit -> preserved 400 guidance
        slurm.next_error = AdapterError(
            "sbatch: error: Batch job submission failed: Job violates accounting/QOS policy (QOSMaxSubmitJobPerUserLimit)"
        )
        with pytest.raises(JobValidationError) as exc_sub:
            svc.submit_job("bob", base_req, source="cli")
        assert "active job limit" in str(exc_sub.value)
        assert "(QOSMaxSubmitJobPerUserLimit)" in str(exc_sub.value)

        # 2. QOSMaxWallDurationPerJobLimit -> plain-language 400
        slurm.next_error = AdapterError(
            "sbatch: error: Batch job submission failed: Job violates accounting/QOS policy (QOSMaxWallDurationPerJobLimit)"
        )
        with pytest.raises(JobValidationError) as exc_wall:
            svc.submit_job("bob", base_req, source="cli")
        assert "walltime limit" in str(exc_wall.value).lower()
        assert "(QOSMaxWallDurationPerJobLimit)" in str(exc_wall.value)

        # 3. QOSMaxTRESPerJob -> plain-language 400
        slurm.next_error = AdapterError(
            "sbatch: error: Batch job submission failed: QOSMaxTRESPerJob"
        )
        with pytest.raises(JobValidationError) as exc_tres:
            svc.submit_job("bob", base_req, source="cli")
        assert "per-job TRES limit" in str(exc_tres.value)
        assert "(QOSMaxTRESPerJob)" in str(exc_tres.value)

        # 4. Requested node configuration is not available WITH corroborating online node -> 400
        slurm.next_error = AdapterError(
            "sbatch: error: Batch job submission failed: Requested node configuration is not available"
        )
        with pytest.raises(JobValidationError) as exc_cfg400:
            svc.submit_job("bob", base_req, source="cli")
        assert "(Requested node configuration is not available)" in str(exc_cfg400.value)

        # 5. Requested node configuration is not available when node is DRAIN/DOWN (no mismatch cues) -> 503
        slurm.upsert_node(node_state.model_copy(update={"slurm_state": "drain"}))
        slurm.next_error = AdapterError(
            "sbatch: error: Batch job submission failed: Requested node configuration is not available"
        )
        with pytest.raises(JobUnavailableError) as exc_cfg503:
            svc.submit_job("bob", base_req, source="cli")
        assert "unavailable or draining" in str(exc_cfg503.value)

        # 6. Infrastructure / controller error -> 503 (never 400)
        slurm.upsert_node(node_state)
        slurm.next_error = AdapterError(
            "sbatch: error: Unable to contact slurm controller (connect failure)"
        )
        with pytest.raises(JobUnavailableError):
            svc.submit_job("bob", base_req, source="cli")

        # 7. Permission error -> 403 (never 400)
        slurm.next_error = AdapterError("sbatch: error: Access/permission denied")
        with pytest.raises(JobForbiddenError):
            svc.submit_job("bob", base_req, source="cli")

        # 8. NodePrivilegeError -> 503
        slurm.next_error = NodePrivilegeError(
            "Node agent privilege configuration error; please contact an administrator."
        )
        with pytest.raises(JobUnavailableError):
            svc.submit_job("bob", base_req, source="cli")
    finally:
        store.close()


def test_same_pool_queue_ranking_across_fleet_detail_my_jobs_submit_and_handover(
    tmp_path: Path,
) -> None:
    from labrack.schemas.jobs import JobSubmitRequest
    from labrack.services.notifications import NotificationService
    from labrack.services.swaps import SwapService

    cfg = load_config(EXAMPLE_CONFIG_PATH)
    clock = MutableClock()
    store = OperationalStore(tmp_path / "pool_rank.db", clock=clock)
    try:
        # Interleaved GPU (main) and CPU-only (cpu) pending jobs with equal priority=1000
        jobs = [
            RawSlurmJob(
                job_id="100",
                node_id="node-2",
                local_username="bob_lab",
                partition="main",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=1,
                allocated_gpu_indices=[0],
                cpus=6,
                mem_gb=64.0,
                walltime_limit_minutes=240,
                elapsed_minutes=30,
                submitted_at=INITIAL_NOW - timedelta(minutes=60),
                started_at=INITIAL_NOW - timedelta(minutes=30),
                work_dir="/home/bob_lab/work",
                command="python run_a.py",
            ),
            RawSlurmJob(
                job_id="101",
                node_id="node-2",
                local_username="alicex",
                partition="main",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=1,
                cpus=6,
                mem_gb=64.0,
                walltime_limit_minutes=120,
                submitted_at=INITIAL_NOW - timedelta(minutes=40),
                priority=1000,
            ),
            RawSlurmJob(
                job_id="102",
                node_id="node-2",
                local_username="bob_lab",
                partition="cpu",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=0,
                cpus=4,
                mem_gb=8.0,
                walltime_limit_minutes=120,
                submitted_at=INITIAL_NOW - timedelta(minutes=35),
                priority=1500,  # Higher priority CPU job must NOT affect GPU ranks
            ),
            RawSlurmJob(
                job_id="103",
                node_id="node-2",
                local_username="carol",
                partition="main",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=1,
                cpus=6,
                mem_gb=64.0,
                walltime_limit_minutes=120,
                submitted_at=INITIAL_NOW - timedelta(minutes=30),
                priority=1000,
            ),
            RawSlurmJob(
                job_id="104",
                node_id="node-2",
                local_username="alicex",
                partition="cpu",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=0,
                cpus=4,
                mem_gb=8.0,
                walltime_limit_minutes=120,
                submitted_at=INITIAL_NOW - timedelta(minutes=25),
                priority=1000,
            ),
        ]
        slurm = FakeSlurmAdapter(
            nodes=[
                RawSlurmNode(
                    node_id="node-2",
                    slurm_state="mixed",
                    cpus_total=30,
                    cpus_allocated=6,
                    mem_total_gb=480.0,
                    mem_allocated_gb=64.0,
                    gpus_total=3,
                    gpus_allocated=1,
                )
            ],
            jobs=jobs,
            allow_all_paths=True,
            clock=clock,
        )
        telemetry = FakeTelemetryAdapter(
            snapshots=[_fresh_telemetry("node-2", clock.current, gpu_count=3)]
        )
        fleet_svc = FleetService(cfg, slurm, telemetry, clock=clock, store=store)
        jobs_svc = JobsService(config=cfg, slurm=slurm, store=store, clock=clock)

        # 1. Fleet & node detail: GPU jobs ranked 1,2 and CPU jobs independently ranked 1,2
        node_view = fleet_svc.get_node_status("node-2")
        assert node_view is not None
        ranks = {j.job_id: j.queue_position for j in node_view.queue}
        assert ranks == {"101": 1, "103": 2, "102": 1, "104": 2}

        # 2. Job detail agrees per pool
        assert fleet_svc.get_job_detail("node-2", "101").job.queue_position == 1
        assert fleet_svc.get_job_detail("node-2", "103").job.queue_position == 2
        assert fleet_svc.get_job_detail("node-2", "102").job.queue_position == 1
        assert fleet_svc.get_job_detail("node-2", "104").job.queue_position == 2

        # 3. My Jobs agrees per pool
        alice_my = jobs_svc.get_my_jobs("alice")
        alice_ranks = {j.job_id: j.queue_position for j in alice_my.pending_jobs}
        assert alice_ranks == {"101": 1, "104": 2}

        # 4. Submission response assigns same-pool queue_position
        sub_gpu = jobs_svc.submit_job(
            "bob",
            JobSubmitRequest(
                node_id="node-2",
                gpu_count=1,
                work_dir="/home/bob_lab/work",
                command="python gpu3.py",
            ),
            source="cli",
        )
        assert sub_gpu.job.queue_position == 3

        sub_cpu = jobs_svc.submit_job(
            "bob",
            JobSubmitRequest(
                node_id="node-2",
                gpu_count=0,
                work_dir="/home/bob_lab/work",
                command="python cpu3.py",
            ),
            source="cli",
        )
        assert sub_cpu.job.queue_position == 3

        # 5. Cross-pool CPU-only jobs (including one at priority=1199 between #101 and #103,
        # and one at priority=1500) cannot change GPU running-handover resume position or Nice.
        # Add an aged GPU job #106 at priority=1200 and a CPU-only job #105 at priority=1199.
        slurm.add_job(
            RawSlurmJob(
                job_id="106",
                node_id="node-2",
                local_username="alicex",
                partition="main",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=1,
                cpus=6,
                mem_gb=64.0,
                walltime_limit_minutes=120,
                submitted_at=INITIAL_NOW - timedelta(minutes=50),
                priority=1200,
            )
        )
        slurm.add_job(
            RawSlurmJob(
                job_id="105",
                node_id="node-2",
                local_username="carol",
                partition="cpu",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=0,
                cpus=4,
                mem_gb=8.0,
                walltime_limit_minutes=120,
                submitted_at=INITIAL_NOW - timedelta(minutes=20),
                priority=1199,
            )
        )
        from labrack.services.fairshare import FairshareService
        from labrack.services.nice_reconciler import NiceReconciler

        notifs = NotificationService(
            config=cfg,
            store=store,
            notifier=InMemoryPrivateNotifier(),
            slurm=slurm,
            clock=clock,
        )
        fairshare = FairshareService(config=cfg, slurm=slurm, store=store, clock=clock)
        reconciler = NiceReconciler(
            config=cfg,
            slurm=slurm,
            store=store,
            fairshare_service=fairshare,
            clock=clock,
        )
        swaps = SwapService(
            config=cfg,
            slurm=slurm,
            store=store,
            notifications=notifs,
            nice_reconciler=reconciler,
            fairshare_service=fairshare,
            clock=clock,
        )
        from labrack.schemas.swaps import SwapCreateRequest

        created_swap = swaps.create_swap(
            "alice",
            SwapCreateRequest(
                node_id="node-2",
                requester_job_id="106",
                target_job_id="100",
            ),
        )
        res_handover = swaps.respond_to_swap(
            "bob",
            created_swap.swap_id,
            decision="yield_requeue",
            checkpoint_confirmed=True,
            work_dir="/home/bob_lab/work",
            command="python run_a.py",
        )
        assert res_handover.handover_result is not None
        assert res_handover.handover_result.new_queue_position == 2
        # Priority lands at 1150 (b_job.priority - 50), unaffected by CPU #105 (1199) or #102 (1500)
        assert res_handover.handover_result.applied_nice == -150

        # Once #106 starts (Subcase B), A' moves to GPU pool #1 with priority 1050 (not 1550 from CPU #102)
        slurm.start_job("node-2", "106", allocated_gpu_indices=[0])
        reconciler.reconcile_node("node-2", now=clock.current)
        requeued_id = res_handover.handover_result.new_job.job_id
        requeued_after = slurm.get_job("node-2", requeued_id)
        assert requeued_after is not None
        assert requeued_after.priority == 1050
        assert fleet_svc.get_job_detail("node-2", requeued_id).job.queue_position == 1
    finally:
        store.close()


def test_legacy_policy_yaml_loads_after_removing_voluntary_yield_nice_step(
    tmp_path: Path,
) -> None:
    from labrack.config import PolicyConfig

    assert "voluntary_yield_nice_step" not in PolicyConfig.model_fields

    raw_text = EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8")
    legacy_yaml = raw_text.replace(
        "swap_expiry_minutes: 30",
        "swap_expiry_minutes: 30\n  voluntary_yield_nice_step: 200",
    )
    legacy_path = tmp_path / "legacy_fleet.yaml"
    legacy_path.write_text(legacy_yaml, encoding="utf-8")
    loaded = load_config(legacy_path)
    assert loaded.policy.swap_expiry_minutes == 30

    # Verify stale labgpu copy removed from slurm.conf.example, node_agent docstring, and commands_coord help
    slurm_ex = (REPO_ROOT / "config" / "slurm" / "slurm.conf.example").read_text(
        encoding="utf-8"
    )
    assert "99-labrack-permissions.rules" in slurm_ex
    assert "99-labgpu-permissions.rules" not in slurm_ex

    import labrack.node_agent as node_agent_mod

    assert node_agent_mod.__doc__ is not None
    assert "labgpu" not in node_agent_mod.__doc__
    assert "/run/labrack/peercred.sock" in node_agent_mod.__doc__

    coord_src = (REPO_ROOT / "src" / "labrack" / "commands_coord.py").read_text(
        encoding="utf-8"
    )
    assert "LABGPU_URL" not in coord_src
    assert "LABGPU_TOKEN" not in coord_src
    assert "LABRACK_URL" in coord_src


# ---------------------------------------------------------------------------
# Focused regressions: Slurm 23.11 JobDefaults, fail-safe capacity, readback,
# template preservation, HTTP error triage, cache concurrency, staleness,
# fallback parity, and HTTP same-pool ranking
# ---------------------------------------------------------------------------


def _mint_http_bearer_headers(
    client: TestClient,
    clock: MutableClock,
    *,
    node_id: str,
    local_username: str,
    nonce: str,
    scope: str = "cli",
) -> Dict[str, str]:
    from labrack.adapters.fake_identity import FakeIdentityVerifierAdapter

    proof = FakeIdentityVerifierAdapter.make_proof(
        node_id=node_id,
        local_username=local_username,
        nonce=nonce,
        issued_at=clock.current,
    )
    resp = client.post(
        "/api/v1/auth/tokens",
        json={
            "scope": scope,
            "label": f"test-{nonce}",
            "assertion": {
                "node_id": node_id,
                "local_username": local_username,
                "method": "peercred",
                "proof": proof,
                "issued_at": clock.current.isoformat(),
                "nonce": nonce,
            },
        },
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


def test_slurm_2311_job_defaults_parsing_local_and_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    clock = MutableClock()

    slurm_2311_stdout = (
        "PartitionName=main AllowGroups=ALL Default=YES "
        "JobDefaults=DefCpuPerGPU=6,DefMemPerGPU=46080 "
        "DefMemPerCPU=16384 MaxTime=3-00:00:00\n"
        "PartitionName=swapped JobDefaults=DefMemPerGPU=32768,DefCpuPerGPU=4 "
        "MaxTime=12:00:00\n"
        "PartitionName=single JobDefaults=DefCpuPerGPU=10 MaxTime=UNLIMITED\n"
        "PartitionName=nullpart JobDefaults=(null) DefMemPerCPU=8192 "
        "MaxCPUsPerNode=20 MaxTime=1-00:00:00\n"
        "PartitionName=cpu JobDefaults=(null) DefMemPerCPU=12288 "
        "MaxCPUsPerNode=14 MaxTime=1-00:00:00\n"
    )

    def local_runner(_node_id: str, argv: Sequence[str], _timeout: float):
        cmd = Path(argv[0]).name
        if cmd == "scontrol" and argv[1:3] == ["show", "partition"]:
            return _cp(argv, stdout=slurm_2311_stdout)
        if cmd == "sbatch":
            return _cp(argv, stdout="9101\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(argv, returncode=1, stderr="slurm_load_jobs error: Invalid job id specified")
        return _cp(argv)

    adapter = Route2SlurmAdapter(cfg, runner=local_runner, clock=clock)
    part_map = adapter.get_node_partition_defaults("node-2")

    main_p = part_map["main"]
    assert main_p.def_cpu_per_gpu == 6
    assert main_p.def_mem_gb_per_gpu == 45.0
    assert main_p.def_mem_gb_per_cpu == 16.0
    assert main_p.max_time_minutes == 4320

    swapped_p = part_map["swapped"]
    assert swapped_p.def_cpu_per_gpu == 4
    assert swapped_p.def_mem_gb_per_gpu == 32.0

    single_p = part_map["single"]
    assert single_p.def_cpu_per_gpu == 10
    assert single_p.def_mem_gb_per_gpu is None
    assert single_p.max_time_minutes is None

    null_p = part_map["nullpart"]
    assert null_p.def_cpu_per_gpu is None
    assert null_p.def_mem_gb_per_gpu is None
    assert null_p.def_mem_gb_per_cpu == 8.0
    assert null_p.max_cpus_per_node == 20

    cpu_p = part_map["cpu"]
    assert cpu_p.def_mem_gb_per_cpu == 12.0
    assert cpu_p.max_cpus_per_node == 14

    # Delayed readback uses freshly cached nested JobDefaults (6 CPU / 45 GiB), not fallback 8 / 128
    delayed = adapter.submit_job(
        RawJobSubmission(
            node_id="node-2",
            local_username="bob_lab",
            partition="main",
            qos="normal",
            gpu_count=1,
            cpus=None,
            mem_gb=None,
            walltime_limit_minutes=120,
            work_dir="/home/bob_lab/work",
            command="python train.py",
        )
    )
    assert delayed.job_id == "9101"
    assert delayed.cpus == 6
    assert delayed.mem_gb == 45.0

    # Agent mode (/slurm/scontrol-partitions) parses identical nested JobDefaults
    monkeypatch.setenv("LABRACK_AGENT_TOK_2311", "tok-2311")
    agent_app = create_node_agent_app(
        config=cfg,
        node_id="node-2",
        hmac_secret="test-hmac",
        agent_token="tok-2311",
        runner=lambda argv, _stdin, _timeout: (
            _cp(argv, stdout=slurm_2311_stdout)
            if Path(argv[0]).name == "scontrol" and argv[1:3] == ["show", "partition"]
            else _cp(argv)
        ),
    )
    node2 = cfg.get_node("node-2")
    assert node2 is not None
    agent_cfg = cfg.model_copy(
        update={
            "nodes": [
                node2.model_copy(
                    update={
                        "agent_url": "http://agent.local",
                        "agent_token_env": "LABRACK_AGENT_TOK_2311",
                    }
                )
            ]
        }
    )
    http_client = TestClient(agent_app, base_url="http://agent.local")
    try:
        agent_adapter = Route2SlurmAdapter(
            agent_cfg, http_client=http_client, clock=clock
        )
        agent_main = agent_adapter.get_partition_defaults("node-2", "main")
        assert agent_main is not None
        assert agent_main.def_cpu_per_gpu == 6
        assert agent_main.def_mem_gb_per_gpu == 45.0
        assert agent_main.def_mem_gb_per_cpu == 16.0
    finally:
        http_client.close()


@pytest.mark.parametrize(
    "case_name,sinfo_stdout,node_stdout,squeue_stdout,scontrol_job_stdout",
    [
        (
            "null_alloc_tres_with_sinfo_cpus_allocated",
            "node-2|mixed|12/20/0/32|491520|gpu:rtx6000ada:3|none\n",
            "NodeName=node-2 State=MIXED CPUTot=32 CPUAlloc=12 AllocTRES=(null) AllocMem=0\n",
            "",
            "",
        ),
        (
            "agg_gpu_zero_contradicts_typed_gpu_and_allocmem",
            "node-2|mixed|12/20/0/32|491520|gpu:rtx6000ada:3|none\n",
            "NodeName=node-2 State=MIXED CPUTot=32 CPUAlloc=12 "
            "AllocTRES=cpu=12,mem=0,gres/gpu=0,gres/gpu:a=2 AllocMem=92160\n",
            "",
            "",
        ),
        (
            "duplicate_gres_gpu_keys",
            "node-2|mixed|12/20/0/32|491520|gpu:rtx6000ada:3|none\n",
            "NodeName=node-2 State=MIXED CPUTot=32 CPUAlloc=12 "
            "AllocTRES=cpu=12,mem=90G,gres/gpu=1,gres/gpu=0 AllocMem=92160\n",
            "",
            "",
        ),
        (
            "single_row_for_different_node",
            "node-2|mixed|12/20/0/32|491520|gpu:rtx6000ada:3|none\n",
            "NodeName=other-host State=IDLE CPUTot=32 CPUAlloc=0 AllocTRES= AllocMem=0\n",
            "",
            "",
        ),
        (
            "under_explained_one_cpu_job_snapshot",
            "node-2|mixed|12/20/0/32|491520|gpu:rtx6000ada:3|none\n",
            "NodeName=node-2 State=MIXED CPUTot=32 CPUAlloc=12\n",
            "410|alice|cpu|normal|RUNNING|None|1|4G|01:00:00|00:05:00|"
            "2026-12-12T11:55:00|2026-12-12T11:55:00|0|1000|N/A\n",
            "JobId=410 UserId=alice(1001) Partition=cpu QOS=normal JobState=RUNNING "
            "Reason=None NumCPUs=1 AllocTRES=cpu=1,mem=4G CPU_IDs=0 "
            "SubmitTime=2026-12-12T11:55:00 StartTime=2026-12-12T11:55:00 "
            "TimeLimit=01:00:00 RunTime=00:05:00\n",
        ),
        (
            "sinfo_zero_contradicts_positive_node_tres",
            "node-2|idle|0/32/0/32|491520|gpu:rtx6000ada:3|none\n",
            "NodeName=node-2 State=MIXED CPUTot=32 CPUAlloc=12 AllocMem=92160 "
            "AllocTRES=cpu=12,mem=90G,gres/gpu=2\n",
            "415|bob_lab|main|normal|PENDING|Resources|6|45G|02:00:00|00:00:00|"
            "2026-12-12T11:58:00|N/A|0|1000|(null)\n",
            "JobId=415 UserId=bob_lab(1002) Partition=main QOS=normal JobState=PENDING "
            "Reason=Resources NumCPUs=6 ReqTRES=cpu=6,mem=45G,gres/gpu=1 "
            "SubmitTime=2026-12-12T11:58:00 TimeLimit=02:00:00 RunTime=00:00:00\n",
        ),
        (
            "sinfo_invalid_cpu_count_contradicts_positive_node_tres",
            "node-2|idle|bad/32/0/32|491520|gpu:rtx6000ada:3|none\n",
            "NodeName=node-2 State=MIXED CPUTot=32 CPUAlloc=12 AllocMem=92160 "
            "AllocTRES=cpu=12,mem=90G,gres/gpu=2\n",
            "",
            "",
        ),
        (
            "incomplete_running_main_job_alloc_tres_cpu_only",
            "node-2|mixed|12/20/0/32|491520|gpu:rtx6000ada:3|none\n",
            "NodeName=node-2 State=MIXED CPUTot=32 CPUAlloc=12\n",
            "412|alice|main|normal|RUNNING|None|12|90G|04:00:00|00:10:00|"
            "2026-12-12T11:50:00|2026-12-12T11:50:00|0|1000|(null)\n",
            "JobId=412 UserId=alice(1001) Partition=main QOS=normal JobState=RUNNING "
            "Reason=None NumCPUs=12 AllocTRES=cpu=12 ReqTRES=cpu=12,mem=90G,gres/gpu=2 "
            "SubmitTime=2026-12-12T11:50:00 StartTime=2026-12-12T11:50:00 "
            "TimeLimit=04:00:00 RunTime=00:10:00\n",
        ),
    ],
)
def test_alloc_tres_contradictions_and_wrong_node_never_infer_free_gpu(
    tmp_path: Path,
    case_name: str,
    sinfo_stdout: str,
    node_stdout: str,
    squeue_stdout: str,
    scontrol_job_stdout: str,
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    node2 = cfg.get_node("node-2")
    assert node2 is not None
    single_cfg = cfg.model_copy(update={"nodes": [node2]})
    clock = MutableClock()
    state = {
        "sinfo": sinfo_stdout,
        "node": node_stdout,
        "squeue": squeue_stdout,
        "job": scontrol_job_stdout,
    }

    def runner(_node_id: str, argv: Sequence[str], _timeout: float):
        cmd = Path(argv[0]).name
        if cmd == "sinfo":
            return _cp(argv, stdout=state["sinfo"])
        if cmd == "scontrol" and argv[1:3] == ["show", "node"]:
            return _cp(argv, stdout=state["node"])
        if cmd == "scontrol" and argv[1:3] == ["show", "partition"]:
            return _cp(argv, stdout="PartitionName=main JobDefaults=DefCpuPerGPU=6,DefMemPerGPU=46080\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "reservation"]:
            return _cp(argv, stdout="No reservations in the system\n")
        if cmd == "squeue":
            return _cp(argv, stdout=state["squeue"])
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(argv, stdout=state["job"])
        return _cp(argv)

    adapter = Route2SlurmAdapter(single_cfg, runner=runner, clock=clock)
    telemetry = FakeTelemetryAdapter(
        snapshots=[_fresh_telemetry("node-2", clock.current, gpu_count=3)]
    )
    store = OperationalStore(tmp_path / f"fail_safe_{case_name}.db")
    try:
        app = create_app(
            config=single_cfg,
            slurm=adapter,
            telemetry=telemetry,
            notifier=InMemoryPrivateNotifier(),
            clock=clock,
            store=store,
        )
        client = TestClient(app)
        resp = client.get("/api/v1/fleet")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["summary"]["free_gpus"] == 0, case_name
        node_view = data["nodes"][0]
        assert node_view["health"] == "online", case_name
        assert node_view["free_gpu_count"] == 0, case_name
        assert node_view["host_resources"]["reserved_mem_gb"] is None, case_name
        assert all(g["state"] != "free" for g in node_view["gpus"]), case_name

        node_resp = client.get("/api/v1/nodes/node-2")
        assert node_resp.status_code == 200, node_resp.text
        node_detail = node_resp.json()
        assert node_detail["free_gpu_count"] == 0, case_name
        assert node_detail["host_resources"]["reserved_mem_gb"] is None, case_name

        if case_name == "sinfo_zero_contradicts_positive_node_tres":
            assert node_view["host_resources"]["reserved_cpus"] is None
            wait_detail = node_detail["queue"][0]["state_explanation"]["detail"]
            assert "3 GPU" not in wait_detail and "free" not in wait_detail.lower()
            job_detail_resp = client.get("/api/v1/jobs/node-2/415")
            assert job_detail_resp.status_code == 200, job_detail_resp.text
            job_detail = job_detail_resp.json()
            assert "3 GPU" not in job_detail["job"]["state_explanation"]["detail"]
            # Next consistent idle poll restores all three free cards without sticky state.
            state["sinfo"] = "node-2|idle|0/32/0/32|491520|gpu:rtx6000ada:3|none\n"
            state["node"] = "NodeName=node-2 State=IDLE CPUTot=32 CPUAlloc=0 AllocMem=0 AllocTRES=\n"
            state["squeue"] = ""
            state["job"] = ""
            recovered = client.get("/api/v1/fleet").json()
            assert recovered["summary"]["free_gpus"] == 3
            assert recovered["nodes"][0]["free_gpu_count"] == 3
            assert recovered["nodes"][0]["host_resources"]["reserved_mem_gb"] == 0.0

        if case_name == "incomplete_running_main_job_alloc_tres_cpu_only":
            running = node_detail["running_jobs"]
            assert len(running) == 1
            assert running[0]["gpu_count"] == 2
            assert running[0]["requested_cpus"] == 12
            assert running[0]["requested_mem_gb"] == 90.0
            assert running[0]["enforceable_limit"] is None
    finally:
        store.close()


def test_sbatch_success_malformed_and_partial_readback_retains_job_id(
    tmp_path: Path,
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    node2 = cfg.get_node("node-2")
    assert node2 is not None
    single_cfg = cfg.model_copy(update={"nodes": [node2]})
    clock = MutableClock()

    main_part = "PartitionName=main JobDefaults=DefCpuPerGPU=6,DefMemPerGPU=46080\n"
    scenarios = [
        # (label, req_gpu, part_stdout, readback_rc, readback_line,
        #  exp_state, exp_cpus, exp_mem, exp_gpus, exp_cpu_only, exp_has_limit)
        ("empty_job_state", 1, main_part, 0, "JobId=7777 JobState= Reason=None\n", "pending", 6, 45.0, 1, False, False),
        (
            "pending_reqtres_cpu_without_numcpus", 1, main_part, 0,
            "JobId=7777 UserId=bob_lab(1002) Partition=main QOS=normal JobState=PENDING Reason=Resources "
            "ReqTRES=cpu=6,mem=46G,gres/gpu=1 SubmitTime=2026-12-12T12:00:00 TimeLimit=04:00:00 RunTime=00:00:00\n",
            "pending", 6, 46.0, 1, False, False,
        ),
        (
            "pending_reqtres_without_gpu_key_preserves_requested_gpu", 1, main_part, 0,
            "JobId=7777 UserId=bob_lab(1002) Partition=main QOS=normal JobState=PENDING Reason=Resources "
            "ReqTRES=cpu=6,mem=46G SubmitTime=2026-12-12T12:00:00 TimeLimit=04:00:00 RunTime=00:00:00\n",
            "pending", 6, 46.0, 1, False, False,
        ),
        (
            "running_alloc_cpu_only_uses_reqtres_display_with_null_limit", 1, main_part, 0,
            "JobId=7777 UserId=bob_lab(1002) Partition=main QOS=normal JobState=RUNNING Reason=None "
            "AllocTRES=cpu=6 ReqTRES=cpu=6,mem=46G,gres/gpu=1 SubmitTime=2026-12-12T12:00:00 TimeLimit=04:00:00 RunTime=00:00:00\n",
            "running", 6, 46.0, 1, False, False,
        ),
        ("minimal_running_row_keeps_null_limit", 1, main_part, 0, "JobId=7777 JobState=RUNNING\n", "running", 6, 45.0, 1, False, False),
        (
            "complete_running_row_exposes_enforced_limit", 1, main_part, 0,
            "JobId=7777 UserId=bob_lab(1002) Partition=main QOS=normal JobState=RUNNING Reason=None "
            "NumCPUs=6 AllocTRES=cpu=6,mem=45G,gres/gpu=1 GRES_IDX=gpu:rtx6000ada:1(IDX:0) "
            "SubmitTime=2026-12-12T12:00:00 StartTime=2026-12-12T12:00:00 TimeLimit=04:00:00 RunTime=00:00:00\n",
            "running", 6, 45.0, 1, False, True,
        ),
        (
            "cpu_only_explicit_zero_and_cpu_partition_control", 0, "PartitionName=cpu DefMemPerCPU=4096\n", 0,
            "JobId=7777 UserId=bob_lab(1002) Partition=cpu QOS=normal JobState=PENDING Reason=Resources "
            "ReqTRES=cpu=4,mem=16G,gres/gpu=0 SubmitTime=2026-12-12T12:00:00 TimeLimit=04:00:00 RunTime=00:00:00\n",
            "pending", 4, 16.0, 0, True, False,
        ),
        ("minimal_completed_row", 1, main_part, 0, "JobId=7777 JobState=COMPLETED\n", "completed", 6, 45.0, 1, False, False),
        (
            "wrong_identity_readback_falls_back_to_accepted_id", 1, main_part, 0,
            "JobId=8888 UserId=alice(1001) Partition=main QOS=normal JobState=RUNNING NumCPUs=1 AllocTRES=cpu=1,mem=1G,gres/gpu=0\n",
            "pending", 6, 45.0, 1, False, False,
        ),
        ("readback_error_retains_accepted_id", 1, main_part, 1, "slurm_load_jobs error: Socket timed out\n", "pending", 6, 45.0, 1, False, False),
        ("empty_readback_with_1mib_default_stays_positive", 1, "PartitionName=main JobDefaults=DefCpuPerGPU=6,DefMemPerGPU=1M\n", 0, "", "pending", 6, None, 1, False, False),
    ]

    for idx, (
        label,
        req_gpu,
        part_stdout,
        readback_rc,
        readback_line,
        exp_state,
        exp_cpus,
        exp_mem,
        exp_gpus,
        exp_cpu_only,
        exp_has_limit,
    ) in enumerate(scenarios):
        sbatch_calls = 0

        def make_runner(p_out: str, rb_rc: int, sc_line: str):
            def _runner(_node_id: str, argv: Sequence[str], _timeout: float):
                nonlocal sbatch_calls
                cmd = Path(argv[0]).name
                if cmd == "sudo" and "test" in argv:
                    return _cp(argv, returncode=0)
                if cmd == "scontrol" and argv[1:3] == ["show", "partition"]:
                    return _cp(argv, stdout=p_out)
                if cmd == "scontrol" and argv[1:3] == ["show", "reservation"]:
                    return _cp(argv, stdout="No reservations in the system\n")
                if cmd == "sbatch" or (cmd == "sudo" and "sbatch" in " ".join(argv)):
                    sbatch_calls += 1
                    return _cp(argv, stdout="7777\n")
                if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
                    return _cp(argv, returncode=rb_rc, stdout=sc_line, stderr=sc_line if rb_rc else "")
                if cmd == "squeue":
                    return _cp(argv, stdout="")
                return _cp(argv)

            return _runner

        adapter = Route2SlurmAdapter(
            single_cfg,
            runner=make_runner(part_stdout, readback_rc, readback_line),
            clock=clock,
        )
        # Prime fresh partition cache for the target partition
        target_part = "cpu" if req_gpu == 0 else "main"
        assert adapter.get_partition_defaults("node-2", target_part) is not None

        store = OperationalStore(tmp_path / f"readback_{label}.db")
        try:
            app = create_app(
                config=single_cfg,
                slurm=adapter,
                telemetry=FakeTelemetryAdapter(
                    snapshots=[_fresh_telemetry("node-2", clock.current)]
                ),
                notifier=InMemoryPrivateNotifier(),
                clock=clock,
                store=store,
            )
            client = TestClient(app)
            headers = _mint_http_bearer_headers(
                client,
                clock,
                node_id="node-2",
                local_username="bob_lab",
                nonce=f"rb-{idx}",
            )
            resp = client.post(
                "/api/v1/jobs",
                headers=headers,
                json={
                    "node_id": "node-2",
                    "qos": "normal",
                    "gpu_count": req_gpu,
                    "walltime_minutes": 240,
                    "work_dir": "/home/bob_lab/work",
                    "command": "python train.py",
                },
            )
            assert resp.status_code == 200, f"{label}: {resp.text}"
            assert sbatch_calls == 1, label
            body = resp.json()
            assert body["job"]["job_id"] == "7777", label
            assert body["job"]["state"] == exp_state, label
            assert body["cpus"] == exp_cpus, label
            if exp_mem is None:
                assert body["mem_gb"] > 0.0, label
            else:
                assert body["mem_gb"] == exp_mem, label
            assert body["job"]["gpu_count"] == exp_gpus, label
            assert body["job"]["is_cpu_only"] is exp_cpu_only, label
            if exp_has_limit:
                assert body["job"]["enforceable_limit"] is not None, label
                assert body["job"]["enforceable_limit"]["cpus"] == exp_cpus, label
                assert body["job"]["enforceable_limit"]["mem_gb"] == exp_mem, label
                assert body["job"]["enforceable_limit"]["gpu_count"] == exp_gpus, label
            else:
                assert body["job"]["enforceable_limit"] is None, label
        finally:
            store.close()

    # Merged-list view check for minimal RUNNING scontrol row: keeps squeue resources & null limit.
    def _merged_runner(_node_id: str, argv: Sequence[str], _timeout: float):
        cmd = Path(argv[0]).name
        if cmd == "sinfo":
            return _cp(argv, stdout="node-2|mixed|6/26/0/32|491520|gpu:rtx6000ada:3|none\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "node"]:
            return _cp(argv, stdout="NodeName=node-2 State=MIXED CPUTot=32 CPUAlloc=6 AllocTRES=cpu=6,mem=45G,gres/gpu=1\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "partition"]:
            return _cp(argv, stdout="PartitionName=main JobDefaults=DefCpuPerGPU=6,DefMemPerGPU=46080\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "reservation"]:
            return _cp(argv, stdout="No reservations in the system\n")
        if cmd == "squeue":
            return _cp(
                argv,
                stdout="7777|bob_lab|main|normal|RUNNING|None|6|45G|04:00:00|00:05:00|2026-12-12T12:00:00|2026-12-12T12:00:00|0|1000|(null)\n",
            )
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(argv, stdout="JobId=7777 JobState=RUNNING\n")
        return _cp(argv)

    merged_adapter = Route2SlurmAdapter(single_cfg, runner=_merged_runner, clock=clock)
    merged_jobs = merged_adapter.list_jobs("node-2")
    assert len(merged_jobs) == 1
    assert merged_jobs[0].cpus == 6
    assert merged_jobs[0].mem_gb == 45.0
    assert merged_jobs[0].gpu_count == 1
    assert merged_jobs[0].enforced_limit is None

    # B3: Post-submit Nice reconciliation updates another job without issuing a redundant second get_job().
    point_read_calls = 0
    nice_updates: List[Tuple[str, int]] = []

    def _b3_runner(_node_id: str, argv: Sequence[str], _timeout: float):
        nonlocal point_read_calls
        cmd = Path(argv[0]).name
        if cmd == "sudo" and "test" in argv:
            return _cp(argv, returncode=0)
        if cmd == "scontrol" and argv[1:3] == ["show", "partition"]:
            return _cp(argv, stdout="PartitionName=main JobDefaults=DefCpuPerGPU=6,DefMemPerGPU=46080\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "reservation"]:
            return _cp(argv, stdout="No reservations in the system\n")
        if cmd == "sbatch" or (cmd == "sudo" and "sbatch" in " ".join(argv)):
            return _cp(argv, stdout="7777\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "job"] and len(argv) >= 6:
            point_read_calls += 1
            if point_read_calls == 1:
                return _cp(
                    argv,
                    stdout=(
                        "JobId=7777 UserId=bob_lab(1002) Partition=main QOS=normal "
                        "JobState=PENDING Reason=Resources NumCPUs=6 ReqTRES=cpu=6,mem=46G,gres/gpu=1 "
                        "SubmitTime=2026-12-12T12:00:00 TimeLimit=04:00:00 RunTime=00:00:00\n"
                    ),
                )
            return _cp(argv, stdout="JobId=8888 JobState=PENDING\n")
        if cmd == "scontrol" and argv[1:2] == ["update"]:
            jid = next(a.split("=", 1)[1] for a in argv if a.startswith("JobId="))
            nice_val = int(next(a.split("=", 1)[1] for a in argv if a.startswith("Nice=")))
            nice_updates.append((jid, nice_val))
            return _cp(argv)
        if cmd == "squeue":
            # After reconcile penalizes alice's #7001, bob's #7777 ranks ahead (#1).
            alice_prio = 900 if nice_updates else 1100
            return _cp(
                argv,
                stdout=(
                    f"7001|alicex|main|normal|PENDING|Resources|6|46G|04:00:00|00:00:00|2026-12-12T11:50:00|N/A|0|{alice_prio}|(null)\n"
                    "7777|bob_lab|main|normal|PENDING|Resources|6|46G|04:00:00|00:00:00|2026-12-12T12:00:00|N/A|0|1000|(null)\n"
                ),
            )
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(
                argv,
                stdout=(
                    "JobId=7001 UserId=alicex(1001) Partition=main QOS=normal JobState=PENDING "
                    "Reason=Resources NumCPUs=6 ReqTRES=cpu=6,mem=46G,gres/gpu=1 "
                    "SubmitTime=2026-12-12T11:50:00 TimeLimit=04:00:00 RunTime=00:00:00\n"
                    "JobId=7777 UserId=bob_lab(1002) Partition=main QOS=normal JobState=PENDING "
                    "Reason=Resources NumCPUs=6 ReqTRES=cpu=6,mem=46G,gres/gpu=1 "
                    "SubmitTime=2026-12-12T12:00:00 TimeLimit=04:00:00 RunTime=00:00:00\n"
                ),
            )
        return _cp(argv)

    b3_store = OperationalStore(tmp_path / "b3_no_redundant_refresh.db", clock=clock)
    try:
        # Record prior usage for alice so real Fairshare + NiceReconciler updates #7001.
        b3_store.upsert_fairshare_accumulator(
            user_id="alice",
            decayed_gpu_minutes=1200.0,
            last_updated_at=clock.current,
        )
        b3_adapter = Route2SlurmAdapter(single_cfg, runner=_b3_runner, clock=clock)
        app = create_app(
            config=single_cfg,
            slurm=b3_adapter,
            telemetry=FakeTelemetryAdapter(
                snapshots=[_fresh_telemetry("node-2", clock.current)]
            ),
            notifier=InMemoryPrivateNotifier(),
            clock=clock,
            store=b3_store,
        )
        client = TestClient(app)
        headers = _mint_http_bearer_headers(
            client, clock, node_id="node-2", local_username="bob_lab", nonce="b3-1"
        )
        resp = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "node_id": "node-2",
                "qos": "normal",
                "gpu_count": 1,
                "walltime_minutes": 240,
                "work_dir": "/home/bob_lab/work",
                "command": "python train.py",
            },
        )
        assert resp.status_code == 200, resp.text
        assert nice_updates and nice_updates[0][0] == "7001"
        assert point_read_calls == 1
        body = resp.json()
        assert body["job"]["job_id"] == "7777"
        assert body["cpus"] == 6
        assert body["mem_gb"] == 46.0
        assert body["job"]["queue_position"] == 1
        history = client.get("/api/v1/my/history", headers=headers).json()
        assert history["templates"][0]["last_job_id"] == "7777"
        assert history["templates"][0]["cpus"] == 6
        assert history["templates"][0]["mem_gb"] == 46.0
    finally:
        b3_store.close()


def test_rerun_template_preserves_explicit_request_and_omitted_defaults(
    tmp_path: Path,
) -> None:
    import sqlite3

    cfg = load_config(EXAMPLE_CONFIG_PATH)
    node2 = cfg.get_node("node-2")
    assert node2 is not None
    single_cfg = cfg.model_copy(update={"nodes": [node2]})
    clock = MutableClock()

    class RoundingFakeSlurm(FakeSlurmAdapter):
        def submit_job(self, submission: RawJobSubmission) -> RawSlurmJob:
            job = super().submit_job(submission)
            # Simulate Slurm rounding allocation to 6 CPU / 45.0 GiB regardless of request
            rounded = job.model_copy(update={"cpus": 6, "mem_gb": 45.0})
            for i, existing in enumerate(self._jobs.get(submission.node_id, [])):
                if existing.job_id == rounded.job_id:
                    self._jobs[submission.node_id][i] = rounded
                    break
            return rounded

    slurm = RoundingFakeSlurm(
        nodes=[
            RawSlurmNode(
                node_id="node-2",
                slurm_state="idle",
                cpus_total=30,
                cpus_allocated=0,
                mem_total_gb=480.0,
                mem_allocated_gb=0.0,
                gpus_total=3,
                gpus_allocated=0,
            )
        ],
        clock=clock,
        allow_all_paths=True,
    )
    store = OperationalStore(tmp_path / "rerun_preserve.db")
    try:
        app = create_app(
            config=single_cfg,
            slurm=slurm,
            telemetry=FakeTelemetryAdapter(
                snapshots=[_fresh_telemetry("node-2", clock.current)]
            ),
            notifier=InMemoryPrivateNotifier(),
            clock=clock,
            store=store,
        )
        client = TestClient(app)
        headers = _mint_http_bearer_headers(
            client, clock, node_id="node-2", local_username="bob_lab", nonce="rr-1"
        )

        # 1. Explicit cpus=5, mem_gb=45.001 rounded by Slurm to 6 / 45 -> rerun replays 5 / 45.001
        r_exp = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "node_id": "node-2",
                "qos": "normal",
                "gpu_count": 1,
                "cpus": 5,
                "mem_gb": 45.001,
                "walltime_minutes": 120,
                "work_dir": "/home/bob_lab/work",
                "command": "python exp.py",
            },
        )
        assert r_exp.status_code == 200, r_exp.text
        assert r_exp.json()["cpus"] == 6
        assert r_exp.json()["mem_gb"] == 45.0
        tpl_explicit = r_exp.json()["template_id"]

        r_exp_rerun = client.post(
            f"/api/v1/my/history/{tpl_explicit}/rerun",
            headers=headers,
            json={},
        )
        assert r_exp_rerun.status_code == 200, r_exp_rerun.text
        assert slurm.submitted_requests[-1].cpus == 5
        assert slurm.submitted_requests[-1].mem_gb == 45.001

        # 2. Omitted cpus=None, mem_gb=None -> rerun keeps None / None (does not freeze 6 / 45)
        r_omit = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "node_id": "node-2",
                "qos": "normal",
                "gpu_count": 1,
                "walltime_minutes": 120,
                "work_dir": "/home/bob_lab/work",
                "command": "python omit.py",
            },
        )
        assert r_omit.status_code == 200, r_omit.text
        tpl_omit = r_omit.json()["template_id"]
        assert slurm.submitted_requests[-1].cpus is None
        assert slurm.submitted_requests[-1].mem_gb is None

        r_omit_rerun = client.post(
            f"/api/v1/my/history/{tpl_omit}/rerun",
            headers=headers,
            json={},
        )
        assert r_omit_rerun.status_code == 200, r_omit_rerun.text
        assert slurm.submitted_requests[-1].cpus is None
        assert slurm.submitted_requests[-1].mem_gb is None
    finally:
        store.close()

    # 3. Legacy SQLite DB without requested_cpus / cpus_explicit migrates cleanly and replays numeric values
    legacy_db = tmp_path / "legacy_templates.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """
        CREATE TABLE job_templates (
            template_id TEXT PRIMARY KEY,
            owner_user_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            local_username TEXT NOT NULL,
            last_job_id TEXT,
            qos TEXT NOT NULL,
            gpu_count INTEGER NOT NULL,
            cpus INTEGER NOT NULL,
            mem_gb REAL NOT NULL,
            walltime_minutes INTEGER NOT NULL,
            work_dir TEXT NOT NULL,
            script_path TEXT,
            command TEXT,
            reservation_name TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        INSERT INTO job_templates VALUES (
            'tpl_legacy_1', 'bob', 'node-2', 'bob_lab', '888', 'normal',
            1, 8, 64.0, 120, '/home/bob_lab/work', NULL, 'python old.py',
            NULL, '2026-12-10T00:00:00+00:00', '2026-12-10T00:00:00+00:00'
        );
        """
    )
    conn.commit()
    conn.close()

    migrated_store = OperationalStore(legacy_db)
    try:
        loaded = migrated_store.get_job_template("tpl_legacy_1")
        assert loaded is not None
        assert loaded.cpus_explicit is True
        assert loaded.mem_explicit is True
        assert loaded.requested_cpus is None
        assert loaded.requested_mem_gb is None

        slurm2 = FakeSlurmAdapter(
            nodes=[
                RawSlurmNode(
                    node_id="node-2",
                    slurm_state="idle",
                    cpus_total=30,
                    cpus_allocated=0,
                    mem_total_gb=480.0,
                    mem_allocated_gb=0.0,
                    gpus_total=3,
                    gpus_allocated=0,
                )
            ],
            clock=clock,
            allow_all_paths=True,
        )
        app2 = create_app(
            config=single_cfg,
            slurm=slurm2,
            telemetry=FakeTelemetryAdapter(
                snapshots=[_fresh_telemetry("node-2", clock.current)]
            ),
            notifier=InMemoryPrivateNotifier(),
            clock=clock,
            store=migrated_store,
        )
        client2 = TestClient(app2)
        headers2 = _mint_http_bearer_headers(
            client2, clock, node_id="node-2", local_username="bob_lab", nonce="rr-leg"
        )
        resp_leg = client2.post(
            "/api/v1/my/history/tpl_legacy_1/rerun",
            headers=headers2,
            json={},
        )
        assert resp_leg.status_code == 200, resp_leg.text
        assert slurm2.submitted_requests[-1].cpus == 8
        assert slurm2.submitted_requests[-1].mem_gb == 64.0
    finally:
        migrated_store.close()


@pytest.mark.parametrize(
    "case_name,node_id,node_state,extra_payload,exc_kind,err_text,expected_status",
    [
        (
            "drain_node_with_legal_cpu_override_is_503",
            "node-2",
            "drain",
            {"cpus": 4},
            "adapter",
            "sbatch failed on node-2: Requested node configuration is not available",
            503,
        ),
        (
            "gpu_named_drain_node_is_503",
            "gpu-01",
            "drain",
            {},
            "adapter",
            "sbatch failed on gpu-01: Requested node configuration is not available",
            503,
        ),
        (
            "access_permission_denied_is_403",
            "node-2",
            "idle",
            {},
            "adapter",
            "sbatch failed on node-2: sbatch: error: Batch job submission failed: Access/permission denied",
            403,
        ),
        (
            "reservation_permission_denied_is_403",
            "node-2",
            "idle",
            {},
            "adapter",
            "sbatch failed on node-2: sbatch: error: Access/permission denied for reservation res_alice",
            403,
        ),
        (
            "invalid_reservation_remains_400",
            "node-2",
            "idle",
            {},
            "adapter",
            "sbatch failed on node-2: sbatch: error: Invalid reservation name",
            400,
        ),
        (
            "qos_wall_limit_is_400",
            "node-2",
            "idle",
            {},
            "adapter",
            "sbatch failed on node-2: QOSMaxWallDurationPerJobLimit",
            400,
        ),
        (
            "qos_tres_limit_is_400",
            "node-2",
            "idle",
            {},
            "adapter",
            "sbatch failed on node-2: QOSMaxTRESPerJob",
            400,
        ),
        (
            "qos_submit_limit_is_400",
            "node-2",
            "idle",
            {},
            "adapter",
            "sbatch failed on node-2: QOSMaxSubmitJobPerUserLimit",
            400,
        ),
        (
            "online_node_config_mismatch_is_400",
            "node-2",
            "idle",
            {},
            "adapter",
            "sbatch failed on node-2: Requested node configuration is not available",
            400,
        ),
        (
            "typed_unreachable_error_is_503",
            "node-2",
            "idle",
            {},
            "unreachable",
            "Slurm controller unreachable for node-2",
            503,
        ),
        (
            "timeout_adapter_error_is_503",
            "node-2",
            "idle",
            {},
            "adapter",
            "sbatch failed on node-2: Command timed out after 15s",
            503,
        ),
    ],
)
def test_http_submit_error_classification_400_403_503(
    tmp_path: Path,
    case_name: str,
    node_id: str,
    node_state: str,
    extra_payload: Dict[str, Any],
    exc_kind: str,
    err_text: str,
    expected_status: int,
) -> None:
    from labrack.adapters.ports import AdapterError, NodeUnreachableError

    cfg = load_config(EXAMPLE_CONFIG_PATH)
    base_node = cfg.get_node("node-2")
    assert base_node is not None
    target_node = base_node.model_copy(update={"node_id": node_id})
    users = [
        u.model_copy(
            update={
                "aliases": {**u.aliases, node_id: u.aliases["node-2"]}
            }
        )
        if "node-2" in u.aliases
        else u
        for u in cfg.users
    ]
    custom_cfg = cfg.model_copy(update={"nodes": [target_node], "users": users})
    clock = MutableClock()

    class InjectingSlurm(FakeSlurmAdapter):
        def submit_job(self, submission: RawJobSubmission) -> RawSlurmJob:
            if exc_kind == "unreachable":
                raise NodeUnreachableError(err_text)
            raise AdapterError(err_text)

    slurm = InjectingSlurm(
        nodes=[
            RawSlurmNode(
                node_id=node_id,
                slurm_state=node_state,
                cpus_total=30,
                cpus_allocated=0,
                mem_total_gb=480.0,
                mem_allocated_gb=0.0,
                gpus_total=3,
                gpus_allocated=0,
            )
        ],
        clock=clock,
        allow_all_paths=True,
    )
    store = OperationalStore(tmp_path / f"err_{case_name}.db")
    try:
        app = create_app(
            config=custom_cfg,
            slurm=slurm,
            telemetry=FakeTelemetryAdapter(
                snapshots=[_fresh_telemetry(node_id, clock.current)]
            ),
            notifier=InMemoryPrivateNotifier(),
            clock=clock,
            store=store,
        )
        client = TestClient(app)
        headers = _mint_http_bearer_headers(
            client, clock, node_id=node_id, local_username="bob_lab", nonce=f"e-{case_name}"
        )
        payload: Dict[str, Any] = {
            "node_id": node_id,
            "qos": "normal",
            "gpu_count": 1,
            "walltime_minutes": 120,
            "work_dir": "/home/bob_lab/work",
            "command": "python run.py",
        }
        payload.update(extra_payload)
        resp = client.post("/api/v1/jobs", headers=headers, json=payload)
        assert resp.status_code == expected_status, f"{case_name}: {resp.status_code} {resp.text}"
    finally:
        store.close()


def test_partition_cache_negative_ttl_single_flight_and_no_expired_leak() -> None:
    import threading
    import time

    cfg = load_config(EXAMPLE_CONFIG_PATH)
    node2 = cfg.get_node("node-2")
    assert node2 is not None
    single_cfg = cfg.model_copy(update={"nodes": [node2]})
    clock = MutableClock()

    # 1. Negative cache prevents repeated failure RPCs within a single Fleet poll (main + cpu -> 1 call)
    fail_calls = 0

    def failing_runner(_node_id: str, argv: Sequence[str], _timeout: float):
        nonlocal fail_calls
        cmd = Path(argv[0]).name
        if cmd == "scontrol" and argv[1:3] == ["show", "partition"]:
            fail_calls += 1
            return _cp(argv, returncode=1, stderr="scontrol unavailable")
        if cmd == "sinfo":
            return _cp(argv, stdout="node-2|idle|0/30/0/30|491520|gpu:rtx6000ada:3|none\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "node"]:
            return _cp(argv, stdout="NodeName=node-2 State=IDLE CPUTot=30 CPUAlloc=0 AllocTRES=\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "reservation"]:
            return _cp(argv, stdout="No reservations in the system\n")
        if cmd == "squeue":
            return _cp(argv, stdout="")
        return _cp(argv)

    neg_adapter = Route2SlurmAdapter(
        single_cfg,
        runner=failing_runner,
        clock=clock,
        partition_cache_ttl_seconds=300.0,
        partition_negative_cache_ttl_seconds=30.0,
    )
    fleet = FleetService(
        config=single_cfg,
        slurm=neg_adapter,
        telemetry=FakeTelemetryAdapter(
            snapshots=[_fresh_telemetry("node-2", clock.current)]
        ),
        clock=clock,
    )
    fleet.get_fleet_status()
    assert fail_calls == 1
    # Still within negative TTL -> second poll makes 0 extra calls
    clock.advance(seconds=10)
    fleet.get_fleet_status()
    assert fail_calls == 1
    # Explicit invalidation clears negative cache too
    neg_adapter.invalidate_partition_cache("node-2")
    fleet.get_fleet_status()
    assert fail_calls == 2

    # 2. Single-flight: 6 concurrent cold threads coalesce into 1 partition query
    cold_calls = 0
    cold_lock = threading.Lock()
    barrier = threading.Barrier(6)

    def slow_cold_runner(_node_id: str, argv: Sequence[str], _timeout: float):
        nonlocal cold_calls
        cmd = Path(argv[0]).name
        if cmd == "scontrol" and argv[1:3] == ["show", "partition"]:
            with cold_lock:
                cold_calls += 1
            time.sleep(0.05)
            return _cp(
                argv,
                stdout="PartitionName=main JobDefaults=DefCpuPerGPU=6,DefMemPerGPU=46080\n",
            )
        return _cp(argv)

    sf_adapter = Route2SlurmAdapter(
        single_cfg, runner=slow_cold_runner, clock=clock, partition_cache_ttl_seconds=60.0
    )
    results: List[Optional[RawPartitionDefaults]] = [None] * 6

    def worker(slot: int) -> None:
        barrier.wait()
        results[slot] = sf_adapter.get_partition_defaults("node-2", "main")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert cold_calls == 1
    assert all(r is not None and r.def_cpu_per_gpu == 6 for r in results)

    # 3. Expired cache + refresh failure never leaks stale 6 CPU into getter OR delayed readback
    fail_after_expire = False

    def expiring_runner(_node_id: str, argv: Sequence[str], _timeout: float):
        cmd = Path(argv[0]).name
        if cmd == "scontrol" and argv[1:3] == ["show", "partition"]:
            if fail_after_expire:
                return _cp(argv, returncode=1, stderr="controller busy")
            return _cp(
                argv,
                stdout="PartitionName=main JobDefaults=DefCpuPerGPU=6,DefMemPerGPU=46080\n",
            )
        if cmd == "sbatch":
            return _cp(argv, stdout="9202\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(argv, returncode=1, stderr="Invalid job id specified")
        return _cp(argv)

    exp_adapter = Route2SlurmAdapter(
        single_cfg, runner=expiring_runner, clock=clock, partition_cache_ttl_seconds=60.0
    )
    primed = exp_adapter.get_partition_defaults("node-2", "main")
    assert primed is not None and primed.def_cpu_per_gpu == 6

    clock.advance(seconds=61)
    fail_after_expire = True
    assert exp_adapter.get_partition_defaults("node-2", "main") is None

    # Delayed submit_job readback falls back to NodeConfig (default_cpus_per_gpu), NOT expired 6
    delayed_job = exp_adapter.submit_job(
        RawJobSubmission(
            node_id="node-2",
            local_username="bob_lab",
            partition="main",
            qos="normal",
            gpu_count=1,
            cpus=None,
            mem_gb=None,
            walltime_limit_minutes=60,
            work_dir="/home/bob_lab/work",
            command="python run.py",
        )
    )
    assert delayed_job.job_id == "9202"
    assert delayed_job.cpus == node2.default_cpus_per_gpu
    assert delayed_job.cpus != 6


def test_fleet_revalidates_telemetry_staleness_after_slow_partition_query(
    tmp_path: Path,
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    node2 = cfg.get_node("node-2")
    assert node2 is not None
    single_cfg = cfg.model_copy(update={"nodes": [node2]})
    clock = MutableClock()
    # 80s old sample against 90s staleness threshold
    sample_time = clock.current - timedelta(seconds=80)

    class SlowPartitionSlurm(FakeSlurmAdapter):
        def get_node_partition_defaults(
            self, node_id: str
        ) -> Dict[str, RawPartitionDefaults]:
            # Simulate a 14-second slow query pushing telemetry age from 80s -> 94s (> 90s)
            clock.advance(seconds=14)
            return {}

    slurm = SlowPartitionSlurm(
        nodes=[
            RawSlurmNode(
                node_id="node-2",
                slurm_state="idle",
                cpus_total=30,
                cpus_allocated=0,
                mem_total_gb=480.0,
                mem_allocated_gb=0.0,
                gpus_total=3,
                gpus_allocated=0,
            )
        ],
        clock=clock,
    )
    store = OperationalStore(tmp_path / "stale_after_slow_query.db")
    try:
        app = create_app(
            config=single_cfg,
            slurm=slurm,
            telemetry=FakeTelemetryAdapter(
                snapshots=[_fresh_telemetry("node-2", sample_time, gpu_count=3)]
            ),
            notifier=InMemoryPrivateNotifier(),
            clock=clock,
            store=store,
        )
        client = TestClient(app)
        resp = client.get("/api/v1/fleet")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        node_view = data["nodes"][0]
        assert node_view["health"] == "stale"
        assert node_view["is_stale"] is True
        assert node_view["free_gpu_count"] == 0
        assert node_view["mem_observed_used_gb"] is None
        assert data["summary"]["free_gpus"] == 0
        assert data["summary"]["online_nodes"] == 0

        # Also verify multi-node re-validation: node-1 is fresh during its own build,
        # then node-2's slow partition query ages node-1 past the 90s staleness threshold.
        node1 = cfg.get_node("node-1")
        assert node1 is not None
        two_node_cfg = cfg.model_copy(update={"nodes": [node1, node2]})
        clock2 = MutableClock()
        sample_time2 = clock2.current - timedelta(seconds=80)

        class SlowSecondNodeSlurm(FakeSlurmAdapter):
            def get_node_partition_defaults(
                self, node_id: str
            ) -> Dict[str, RawPartitionDefaults]:
                if node_id == "node-2":
                    clock2.advance(seconds=15)
                return {}

        slurm2 = SlowSecondNodeSlurm(
            nodes=[
                RawSlurmNode(
                    node_id="node-1",
                    slurm_state="idle",
                    cpus_total=44,
                    cpus_allocated=0,
                    mem_total_gb=400.0,
                    mem_allocated_gb=0.0,
                    gpus_total=2,
                    gpus_allocated=0,
                ),
                RawSlurmNode(
                    node_id="node-2",
                    slurm_state="idle",
                    cpus_total=30,
                    cpus_allocated=0,
                    mem_total_gb=480.0,
                    mem_allocated_gb=0.0,
                    gpus_total=3,
                    gpus_allocated=0,
                ),
            ],
            clock=clock2,
        )
        app2 = create_app(
            config=two_node_cfg,
            slurm=slurm2,
            telemetry=FakeTelemetryAdapter(
                snapshots=[
                    _fresh_telemetry("node-1", sample_time2, gpu_count=2),
                    _fresh_telemetry("node-2", sample_time2, gpu_count=3),
                ]
            ),
            notifier=InMemoryPrivateNotifier(),
            clock=clock2,
            store=store,
        )
        resp2 = TestClient(app2).get("/api/v1/fleet")
        assert resp2.status_code == 200, resp2.text
        data2 = resp2.json()
        assert data2["summary"]["free_gpus"] == 0
        assert data2["summary"]["online_nodes"] == 0
        for nv in data2["nodes"]:
            assert nv["health"] == "stale"
            assert nv["free_gpu_count"] == 0
            assert nv["mem_observed_used_gb"] is None
    finally:
        store.close()


def test_cpu_partition_fallback_consistent_between_fleet_and_jobs(
    tmp_path: Path,
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    node2 = cfg.get_node("node-2")
    assert node2 is not None
    single_cfg = cfg.model_copy(update={"nodes": [node2]})
    clock = MutableClock()

    # main defines DefMemPerCPU=2G, while cpu omits DefMemPerCPU -> both must use NodeConfig fallback
    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(
                node_id="node-2",
                slurm_state="idle",
                cpus_total=30,
                cpus_allocated=0,
                mem_total_gb=480.0,
                mem_allocated_gb=0.0,
                gpus_total=3,
                gpus_allocated=0,
            )
        ],
        partition_defaults={
            ("node-2", "main"): RawPartitionDefaults(
                partition="main",
                def_cpu_per_gpu=6,
                def_mem_gb_per_gpu=45.0,
                def_mem_gb_per_cpu=2.0,
            ),
            ("node-2", "cpu"): RawPartitionDefaults(
                partition="cpu",
                def_mem_gb_per_cpu=None,
            ),
        },
        clock=clock,
        allow_all_paths=True,
    )
    store = OperationalStore(tmp_path / "fallback_parity.db")
    try:
        fleet = FleetService(
            config=single_cfg,
            slurm=slurm,
            telemetry=FakeTelemetryAdapter(
                snapshots=[_fresh_telemetry("node-2", clock.current)]
            ),
            clock=clock,
            store=store,
        )
        jobs = JobsService(
            config=single_cfg,
            slurm=slurm,
            store=store,
            clock=clock,
        )
        node_view = fleet.get_node_status("node-2")
        assert node_view is not None
        assert node_view.default_mem_gb_per_cpu == float(node2.default_mem_gb_per_cpu)
        assert node_view.default_mem_gb_per_cpu != 2.0

        svc_defaults = jobs._resolve_partition_defaults(
            node2, node2.cpu_partition, is_cpu_only=True
        )
        assert svc_defaults[2] == node_view.default_mem_gb_per_cpu
    finally:
        store.close()


def test_http_same_pool_ranking_with_reservations_dev_and_interleaved_queues(
    tmp_path: Path,
) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    node2 = cfg.get_node("node-2")
    assert node2 is not None
    single_cfg = cfg.model_copy(update={"nodes": [node2]})
    clock = MutableClock()

    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(
                node_id="node-2",
                slurm_state="allocated",
                cpus_total=30,
                cpus_allocated=30,
                mem_total_gb=480.0,
                mem_allocated_gb=400.0,
                gpus_total=3,
                gpus_allocated=3,
            )
        ],
        jobs=[
            RawSlurmJob(
                job_id="700",
                node_id="node-2",
                local_username="bob_lab",
                partition="main",
                qos="normal",
                raw_state="RUNNING",
                raw_reason="None",
                gpu_count=3,
                allocated_gpu_indices=[0, 1, 2],
                cpus=24,
                mem_gb=360.0,
                walltime_limit_minutes=240,
                submitted_at=clock.current - timedelta(minutes=30),
                started_at=clock.current - timedelta(minutes=25),
            ),
            # CPU-only priority job (CPU rank #1, highest overall priority)
            RawSlurmJob(
                job_id="701",
                node_id="node-2",
                local_username="carol",
                partition="cpu",
                qos="priority",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=0,
                cpus=4,
                mem_gb=16.0,
                walltime_limit_minutes=120,
                submitted_at=clock.current - timedelta(minutes=20),
                priority=15000,
                nice=0,
            ),
            # GPU priority + reservation job (GPU rank #1)
            RawSlurmJob(
                job_id="702",
                node_id="node-2",
                local_username="alice",
                partition="main",
                qos="priority",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=1,
                cpus=8,
                mem_gb=64.0,
                walltime_limit_minutes=120,
                submitted_at=clock.current - timedelta(minutes=18),
                priority=12000,
                nice=0,
                reservation_name="sprint-res",
            ),
            # GPU dev job (GPU rank #2)
            RawSlurmJob(
                job_id="703",
                node_id="node-2",
                local_username="bob_lab",
                partition="main",
                qos="dev",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=1,
                cpus=8,
                mem_gb=64.0,
                walltime_limit_minutes=60,
                submitted_at=clock.current - timedelta(minutes=15),
                priority=4000,
                nice=0,
            ),
            # CPU-only normal job (CPU rank #2)
            RawSlurmJob(
                job_id="704",
                node_id="node-2",
                local_username="bob_lab",
                partition="cpu",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=0,
                cpus=4,
                mem_gb=16.0,
                walltime_limit_minutes=120,
                submitted_at=clock.current - timedelta(minutes=12),
                priority=1000,
                nice=0,
            ),
        ],
        reservations=[
            RawSlurmReservation(
                reservation_name="sprint-res",
                node_id="node-2",
                local_usernames=["alice"],
                gpu_count=1,
                gpu_indices=[0],
                whole_node=False,
                start_time=clock.current - timedelta(minutes=10),
                end_time=clock.current + timedelta(hours=2),
            )
        ],
        clock=clock,
        allow_all_paths=True,
    )
    store = OperationalStore(tmp_path / "http_pool_ranks.db")
    try:
        app = create_app(
            config=single_cfg,
            slurm=slurm,
            telemetry=FakeTelemetryAdapter(
                snapshots=[_fresh_telemetry("node-2", clock.current)]
            ),
            notifier=InMemoryPrivateNotifier(),
            clock=clock,
            store=store,
        )
        client = TestClient(app)
        bob_headers = _mint_http_bearer_headers(
            client, clock, node_id="node-2", local_username="bob_lab", nonce="rk-bob"
        )

        # Submit a new GPU normal job for Bob (priority 1000 -> GPU rank #3, behind 702 and 703)
        r_sub = client.post(
            "/api/v1/jobs",
            headers=bob_headers,
            json={
                "node_id": "node-2",
                "qos": "normal",
                "gpu_count": 1,
                "walltime_minutes": 120,
                "work_dir": "/home/bob_lab/work",
                "command": "python rank_test.py",
            },
        )
        assert r_sub.status_code == 200, r_sub.text
        new_gpu_id = r_sub.json()["job"]["job_id"]
        assert r_sub.json()["job"]["queue_position"] == 3

        expected_ranks = {
            "701": 1,
            "702": 1,
            "703": 2,
            "704": 2,
            new_gpu_id: 3,
        }

        # 1. /api/v1/fleet
        fleet_q = {
            j["job_id"]: j["queue_position"]
            for j in client.get("/api/v1/fleet").json()["nodes"][0]["queue"]
        }
        assert fleet_q == expected_ranks

        # 2. /api/v1/nodes/{id}
        node_q = {
            j["job_id"]: j["queue_position"]
            for j in client.get("/api/v1/nodes/node-2").json()["queue"]
        }
        assert node_q == expected_ranks

        # 3. /api/v1/jobs/{id}/{jid}
        for jid, exp_rank in expected_ranks.items():
            detail = client.get(f"/api/v1/jobs/node-2/{jid}")
            assert detail.status_code == 200
            assert detail.json()["job"]["queue_position"] == exp_rank

        # 4. /api/v1/my/jobs
        my_jobs = client.get("/api/v1/my/jobs", headers=bob_headers)
        assert my_jobs.status_code == 200
        my_pending = {
            j["job_id"]: j["queue_position"] for j in my_jobs.json()["pending_jobs"]
        }
        assert my_pending == {"703": 2, "704": 2, new_gpu_id: 3}
    finally:
        store.close()


def test_fake_slurm_injected_smt_and_custom_partition_defaults() -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    node2 = cfg.get_node("node-2")
    assert node2 is not None
    # Non-standard SMT node: 40 total CPUs, 4 OS-reserved -> 36 allocatable, custom cpu cap 12 / 96 GiB
    smt_node = node2.model_copy(
        update={
            "total_cpus": 40,
            "allocatable_cpus": 36,
            "total_mem_gb": 300,
            "allocatable_mem_gb": 270,
            "gpu_count": 3,
            "cpu_partition_max_cpus": 12,
            "cpu_partition_max_mem_gb": 96.0,
        }
    )
    clock = MutableClock()
    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(
                node_id="node-2",
                slurm_state="idle",
                cpus_total=36,
                cpus_allocated=0,
                mem_total_gb=270.0,
                mem_allocated_gb=0.0,
                gpus_total=3,
                gpus_allocated=0,
                os_reserved_cpus=4,
                os_reserved_cpu_cores=[18, 19, 38, 39],
                os_reserved_mem_gb=30.0,
                cpu_partition_max_cpus=12,
                cpu_partition_max_mem_gb=96.0,
            )
        ],
        partition_defaults={
            ("node-2", "main"): RawPartitionDefaults(
                partition="main",
                def_cpu_per_gpu=6,
                def_mem_gb_per_gpu=60.0,
            ),
            ("node-2", "cpu"): RawPartitionDefaults(
                partition="cpu",
                def_mem_gb_per_cpu=6.5,
                max_cpus_per_node=12,
                max_time_minutes=720,
            ),
        },
        clock=clock,
        allow_all_paths=True,
    )

    part_map = slurm.get_node_partition_defaults("node-2")
    assert set(part_map.keys()) == {"main", "cpu"}
    assert part_map["main"].def_cpu_per_gpu == 6
    assert part_map["cpu"].def_mem_gb_per_cpu == 6.5

    # GPU submission omitting CPU/RAM uses injected SMT DefCpuPerGPU=6 & DefMemPerGPU=60
    gpu_job = slurm.submit_job(
        RawJobSubmission(
            node_id="node-2",
            local_username="bob_lab",
            partition="main",
            qos="normal",
            gpu_count=2,
            cpus=None,
            mem_gb=None,
            walltime_limit_minutes=120,
            work_dir="/home/bob_lab/work",
            command="python smt.py",
        )
    )
    assert gpu_job.cpus == 12
    assert gpu_job.mem_gb == 120.0

    # CPU-only submission omitting RAM uses injected DefMemPerCPU=6.5
    cpu_job = slurm.submit_job(
        RawJobSubmission(
            node_id="node-2",
            local_username="bob_lab",
            partition="cpu",
            qos="normal",
            gpu_count=0,
            cpus=4,
            mem_gb=None,
            walltime_limit_minutes=120,
            work_dir="/home/bob_lab/work",
            command="python prep.py",
        )
    )
    assert cpu_job.cpus == 4
    assert cpu_job.mem_gb == 26.0
    assert smt_node.resolved_cpu_partition_max_cpus == 12
    assert smt_node.resolved_cpu_partition_max_mem_gb == 96.0
