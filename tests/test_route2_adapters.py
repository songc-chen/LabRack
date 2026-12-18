"""Route-2 adapter, node agent, telemetry, SO_PEERCRED, notifier, and entrypoint tests (#11)."""

from __future__ import annotations

import builtins
import email
import io
import json
import os
import smtplib
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from labrack.adapters import (
    AdapterError,
    IdentityVerificationError,
    NodeUnreachableError,
    NotificationDeliveryError,
    PynvmlTelemetryAdapter,
    Route2IdentityVerifier,
    Route2PrivateNotifier,
    Route2SlurmAdapter,
    Route2TelemetryAdapter,
)
from labrack.adapters.auth_peercred import compute_peercred_hmac
from labrack.config import HelperConfig, NotificationChannelsConfig, load_config
from labrack.main import build_app_from_config, run_background_tick
from labrack.models import (
    NotificationMessage,
    OSIdentityAssertion,
    RawJobSubmission,
    RawNodeTelemetry,
    RawSlurmReservation,
)
from labrack import node_agent
from labrack.node_agent import (
    build_peercred_assertion,
    create_node_agent_app,
    handle_peercred_connection,
    resolve_node_agent_secrets,
    validate_dependency,
)
from labrack.services.notifications import NotificationService
from labrack.store import NotificationPrefsRecord, OperationalStore
from labrack import __main__ as labgpu_main

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
INITIAL_NOW = datetime(2026, 12, 10, 4, 0, 0, tzinfo=timezone.utc)


class MutableClock:
    def __init__(self, current: datetime = INITIAL_NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _cp(
    argv: Sequence[str],
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=list(argv),
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _route2_config(
    *,
    with_agent_urls: bool = False,
    notifications: Optional[NotificationChannelsConfig] = None,
) -> HelperConfig:
    base = load_config(EXAMPLE_CONFIG_PATH)
    nodes = []
    for idx, node in enumerate(base.nodes, start=1):
        if with_agent_urls:
            nodes.append(
                node.model_copy(
                    update={
                        "agent_url": "http://testserver",
                        "agent_token_env": f"TEST_AGENT_TOKEN_{idx}",
                    }
                )
            )
        else:
            nodes.append(node)
    return base.model_copy(
        update={
            "nodes": nodes,
            "helper_hmac_secret_env": "TEST_HELPER_HMAC_SECRET",
            "notifications": notifications or base.notifications,
        }
    )


class RecordingRunner:
    """Deterministic fake subprocess runner asserting zero `--json` flags."""

    def __init__(
        self,
        handler: Callable[[Sequence[str], Optional[str]], subprocess.CompletedProcess[str]],
    ) -> None:
        self._handler = handler
        self.calls: List[Tuple[List[str], Optional[str]]] = []

    def __call__(
        self,
        *args: Any,
    ) -> subprocess.CompletedProcess[str]:
        if len(args) == 3 and isinstance(args[0], str):
            # Route2SlurmAdapter local runner: (node_id, argv, timeout)
            argv = list(args[1])
            stdin_text = None
        elif len(args) == 3:
            # node_agent runner: (argv, stdin_text, timeout)
            argv = list(args[0])
            stdin_text = args[1]
        elif len(args) == 2:
            argv = list(args[1])
            stdin_text = None
        else:
            argv = list(args[0])
            stdin_text = None

        assert "--json" not in argv, f"Forbidden --json flag in Slurm argv: {argv}"
        self.calls.append((argv, stdin_text))
        return self._handler(argv, stdin_text)


# ---------------------------------------------------------------------------
# 1. Route2SlurmAdapter: Slurm 19.05 / 21.08 / 23.11 parsing & write actions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("slurm_version", "node_id", "sinfo_line", "squeue_lines", "scontrol_job_lines", "expected_cpus_total", "expected_gpus", "expected_indices"),
    [
        (
            "19.05",
            "node-2",
            "node-2|mix|10/20/0/30|491520|gpu:rtx6000ada:3|(null)",
            "2001|alicex|main|dev|RUNNING|None|10|163840M|01:00:00|18:00|2026-12-10T03:40:00|2026-12-10T03:42:00|0|2000|(null)",
            (
                "JobId=2001 JobName=dbg UserId=alicex(1001) Priority=2000 Nice=0 "
                "Account=lab QOS=dev JobState=RUNNING Reason=None Partition=main "
                "TimeLimit=01:00:00 RunTime=00:18:00 SubmitTime=2026-12-10T03:40:00 "
                "StartTime=2026-12-10T03:42:00 NumCPUs=10 MinMemoryNode=160G "
                "TRES=cpu=10,mem=160G,node=1,gres/gpu=1 GRES=gpu:rtx6000ada:1(IDX:1) "
                "WorkDir=/home/alicex/dbg Command=/home/alicex/dbg/run.sh"
            ),
            30,
            3,
            [1],
        ),
        (
            "21.08",
            "node-1",
            "node-1|mixed|22/22/0/44|409600|gpu:rtx4090:2|none",
            "1001|alice_w1|main|normal|RUNNING|None|22|200G|12:00:00|02:25:00|2026-12-10T01:00:00|2026-12-10T01:05:00|100|900|(null)",
            (
                "JobId=1001 JobName=train UserId=alice_w1(1001) Priority=900 Nice=100 "
                "Account=lab QOS=normal JobState=RUNNING Reason=None Partition=main "
                "TimeLimit=12:00:00 RunTime=02:25:00 SubmitTime=2026-12-10T01:00:00 "
                "StartTime=2026-12-10T01:05:00 NumCPUs=22 AllocTRES=cpu=22,mem=200G,node=1,gres/gpu=1 "
                "GRES_IDX=gpu:rtx4090:1(IDX:0) WorkDir=/home/alice_w1/exp "
                "Command=/home/alice_w1/exp/train.sh StdOut=/home/alice_w1/exp/slurm-1001.out"
            ),
            44,
            2,
            [0],
        ),
        (
            "23.11",
            "node-3",
            "node-3|mixed|60/60/0/120|237568|gpu:rtx6000d:4(S:0-1)|none",
            (
                "3001|bob|main|long|RUNNING|None|60|116G|7-00:00:00|05:20:00|2026-12-09T20:00:00|2026-12-09T20:02:00|0|1000|sprint-01\n"
                "3002|carol_c|main|normal|PENDING|Resources|30|58G|12:00:00|00:00|2026-12-10T03:50:00|2026-12-10T05:00:00|50|950|N/A"
            ),
            (
                "JobId=3001 JobName=ablation UserId=bob(1002) Priority=1000 Nice=0 "
                "Account=lab QOS=long JobState=RUNNING Reason=None Partition=main "
                "TimeLimit=7-00:00:00 RunTime=05:20:00 SubmitTime=2026-12-09T20:00:00 "
                "StartTime=2026-12-09T20:02:00 NumCPUs=60 AllocTRES=cpu=60,mem=116G,node=1,gres/gpu:rtx6000d=2 "
                "GRES_IDX=gpu:rtx6000d:2(IDX:0-1) ReservationName=sprint-01 WorkDir=/home/bob/run\n"
                "JobId=3002 JobName=eval UserId=carol_c(1003) Priority=950 Nice=50 "
                "Account=lab QOS=normal JobState=PENDING Reason=Resources Partition=main "
                "TimeLimit=12:00:00 RunTime=00:00:00 SubmitTime=2026-12-10T03:50:00 "
                "StartTime=2026-12-10T05:00:00 NumCPUs=30 MinMemoryNode=58G "
                "ReqTRES=cpu=30,mem=58G,node=1,gres/gpu=1"
            ),
            120,
            4,
            [0, 1],
        ),
    ],
)
def test_route2_slurm_parses_classic_outputs_across_1905_2108_2311_without_json(
    slurm_version: str,
    node_id: str,
    sinfo_line: str,
    squeue_lines: str,
    scontrol_job_lines: str,
    expected_cpus_total: int,
    expected_gpus: int,
    expected_indices: List[int],
) -> None:
    cfg = _route2_config(with_agent_urls=False)
    clock = MutableClock()

    def handler(argv: Sequence[str], _stdin: Optional[str]) -> subprocess.CompletedProcess[str]:
        cmd = Path(argv[0]).name
        if cmd == "sinfo":
            return _cp(argv, stdout=sinfo_line + "\n")
        if cmd == "squeue":
            return _cp(argv, stdout=squeue_lines + "\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            if len(argv) == 6 and argv[5] == "999999":
                return _cp(argv, returncode=1, stderr="slurm_load_jobs error: Invalid job id specified")
            return _cp(argv, stdout=scontrol_job_lines + "\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "node"]:
            sinfo_cpus_alloc = sinfo_line.split("|")[2].split("/")[0]
            return _cp(
                argv,
                stdout=(
                    f"NodeName={node_id} State=MIXED "
                    f"AllocTRES=cpu={sinfo_cpus_alloc},mem=160G,gres/gpu={len(expected_indices)}\n"
                ),
            )
        raise AssertionError(f"Unexpected Slurm command for {slurm_version}: {argv}")

    runner = RecordingRunner(handler)
    adapter = Route2SlurmAdapter(cfg, runner=runner, clock=clock)

    node = adapter.get_node(node_id)
    assert node.node_id == node_id
    assert node.cpus_total == expected_cpus_total
    assert node.gpus_total == expected_gpus
    assert node.gpus_allocated == len(expected_indices)

    jobs = adapter.list_jobs(node_id)
    running = [j for j in jobs if j.raw_state == "RUNNING"]
    assert len(running) == 1
    assert running[0].allocated_gpu_indices == expected_indices
    assert running[0].enforced_limit is not None
    assert running[0].enforced_limit.gpu_count == len(expected_indices)

    fetched = adapter.get_job(node_id, running[0].job_id)
    assert fetched is not None
    assert fetched.job_id == running[0].job_id
    assert fetched.allocated_gpu_indices == expected_indices

    assert adapter.get_job(node_id, "999999") is None
    assert adapter.get_job(node_id, "bad;id") is None

    assert runner.calls
    for argv, _ in runner.calls:
        assert "--json" not in argv


def test_route2_slurm_sacct_completed_jobs_and_deterministic_reservation_fallback() -> None:
    cfg = _route2_config(with_agent_urls=False)
    clock = MutableClock()

    sacct_stdout = "\n".join(
        [
            "3001|bob|main|normal|COMPLETED|cpu=30,mem=58G,node=1,gres/gpu=1|58Gn|12:00:00|03:10:00|2026-12-09T10:00:00|2026-12-09T10:02:00|/home/bob/exp1",
            "3001.batch|bob|main|normal|COMPLETED|cpu=30,mem=58G|58Gn|12:00:00|03:10:00|2026-12-09T10:02:00|2026-12-09T10:02:00|/home/bob/exp1",
            "3001.extern|bob|main|normal|COMPLETED|cpu=30,mem=58G|58Gn|12:00:00|03:10:00|2026-12-09T10:02:00|2026-12-09T10:02:00|/home/bob/exp1",
            "3002|bob|main|long|CANCELLED by 1002|cpu=60,mem=116000M,gres/gpu:rtx6000d=2|116Gn|5-00:00:00|01:00:00|2026-12-10T01:00:00|2026-12-10T01:05:00|/home/bob/exp2",
            "3003|carol_c|main|normal|FAILED|cpu=30,mem=58G,gres/gpu=1|58Gn|06:00:00|00:15:00|2026-12-10T02:00:00|2026-12-10T02:01:00|/home/carol_c/fail",
        ]
    )

    reservations_stdout = "\n".join(
        [
            "ReservationName=res-explicit StartTime=2026-12-10T02:00:00 EndTime=2026-12-11T02:00:00 Users=alice Flags=IGNORE_JOBS TRES=gres/gpu=1(IDX:3) Comment=ExplicitIdx",
            "ReservationName=res-running StartTime=2026-12-10T03:00:00 EndTime=2026-12-11T03:00:00 Users=bob,carol_c Flags=IGNORE_JOBS TRES=gres/gpu=2 Comment=RunningSprint",
            "ReservationName=res-idle StartTime=2026-12-10T03:30:00 EndTime=2026-12-11T03:30:00 Users=alice Flags=IGNORE_JOBS TRES=gres/gpu=1 Comment=IdleSprint",
        ]
    )
    squeue_stdout = "4001|bob|main|normal|RUNNING|None|30|58G|12:00:00|00:30:00|2026-12-10T03:00:00|2026-12-10T03:01:00|0|1000|res-running\n"
    scontrol_jobs_stdout = (
        "JobId=4001 UserId=bob(1002) Partition=main QOS=normal JobState=RUNNING Reason=None "
        "NumCPUs=30 AllocTRES=cpu=30,mem=58G,gres/gpu=1 GRES_IDX=gpu:rtx6000d:1(IDX:2) "
        "ReservationName=res-running TimeLimit=12:00:00 RunTime=00:30:00 "
        "SubmitTime=2026-12-10T03:00:00 StartTime=2026-12-10T03:01:00\n"
    )

    def handler(argv: Sequence[str], _stdin: Optional[str]) -> subprocess.CompletedProcess[str]:
        cmd = Path(argv[0]).name
        if cmd == "sacct":
            return _cp(argv, stdout=sacct_stdout + "\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "reservation"]:
            return _cp(argv, stdout=reservations_stdout + "\n")
        if cmd == "squeue":
            return _cp(argv, stdout=squeue_stdout)
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(argv, stdout=scontrol_jobs_stdout)
        raise AssertionError(f"Unexpected argv: {argv}")

    runner = RecordingRunner(handler)
    adapter = Route2SlurmAdapter(cfg, runner=runner, clock=clock)

    completed = adapter.list_completed_jobs("node-3", local_username="bob", limit=10)
    assert [j.job_id for j in completed] == ["3002", "3001"]
    assert completed[0].qos == "long"
    assert completed[0].gpu_count == 2
    assert completed[0].raw_state == "CANCELLED"
    assert completed[1].work_dir == "/home/bob/exp1"

    # Limit parameter honored
    assert len(adapter.list_completed_jobs("node-3", local_username="bob", limit=1)) == 1

    # Deterministic partial-GPU reservation gpu_indices fallback on 4-GPU node-3:
    # res-explicit claims [3]; res-running prefers its running job's IDX:2 then lowest free [0] -> [0, 2];
    # res-idle gets remaining free index [1].
    reservations = adapter.list_reservations("node-3")
    by_name = {r.reservation_name: r for r in reservations}
    assert by_name["res-explicit"].gpu_indices == [3]
    assert by_name["res-running"].gpu_indices == [0, 2]
    assert by_name["res-idle"].gpu_indices == [1]

    # node-2 whole_node_only reservation infers whole_node=True and all 3 indices
    def node2_handler(argv: Sequence[str], _stdin: Optional[str]) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["show", "reservation"]:
            return _cp(
                argv,
                stdout="ReservationName=n2-whole StartTime=2026-12-10T02:00:00 EndTime=2026-12-11T02:00:00 Users=alicex Flags=IGNORE_JOBS CoreCnt=30\n",
            )
        return _cp(argv, stdout="")

    n2_adapter = Route2SlurmAdapter(cfg, runner=RecordingRunner(node2_handler), clock=clock)
    n2_res = n2_adapter.list_reservations("node-2")
    assert len(n2_res) == 1
    assert n2_res[0].whole_node is True
    assert n2_res[0].gpu_indices == [0, 1, 2]


def test_route2_slurm_write_methods_via_local_runner_and_remote_node_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = MutableClock()
    monkeypatch.setenv("TEST_HELPER_HMAC_SECRET", "super-secret-hmac-key")
    monkeypatch.setenv("TEST_AGENT_TOKEN_1", "agent-token-node1")

    local_cfg = _route2_config(with_agent_urls=False)
    local_commands: List[List[str]] = []

    def local_handler(argv: Sequence[str], _stdin: Optional[str]) -> subprocess.CompletedProcess[str]:
        local_commands.append(list(argv))
        cmd = Path(argv[0]).name
        if cmd == "sbatch":
            return _cp(argv, stdout="5501;lab-node-1\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(
                argv,
                stdout=(
                    "JobId=5501 UserId=alice_w1(1001) Partition=main QOS=normal JobState=PENDING "
                    "Reason=Resources NumCPUs=22 ReqTRES=cpu=22,mem=200G,gres/gpu=1 "
                    "TimeLimit=12:00:00 SubmitTime=2026-12-10T04:00:00 WorkDir=/home/alice_w1/exp"
                ),
            )
        if cmd == "test":
            return _cp(argv, returncode=0 if argv[2] == "/home/alice_w1/exp" else 1)
        return _cp(argv, returncode=0)

    local_adapter = Route2SlurmAdapter(
        local_cfg, runner=RecordingRunner(local_handler), clock=clock
    )
    _exercise_all_write_methods(local_adapter, is_remote=False, captured_argvs=local_commands)

    # Now exercise the exact same write methods over HTTP via TestClient(create_node_agent_app(...))
    remote_cfg = _route2_config(with_agent_urls=True)
    agent_commands: List[List[str]] = []

    def agent_handler(argv: Sequence[str], _stdin: Optional[str]) -> subprocess.CompletedProcess[str]:
        agent_commands.append(list(argv))
        # Remote agent uses sudo -n -u <user> test|sbatch
        if argv[0] == "sudo":
            if "sbatch" in argv:
                return _cp(argv, stdout="5501;lab-node-1\n")
            if "test" in argv:
                target_path = argv[-1]
                return _cp(argv, returncode=0 if target_path == "/home/alice_w1/exp" else 1)
        if Path(argv[0]).name == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(
                argv,
                stdout=(
                    "JobId=5501 UserId=alice_w1(1001) Partition=main QOS=normal JobState=PENDING "
                    "Reason=Resources NumCPUs=22 ReqTRES=cpu=22,mem=200G,gres/gpu=1 "
                    "TimeLimit=12:00:00 SubmitTime=2026-12-10T04:00:00 WorkDir=/home/alice_w1/exp"
                ),
            )
        return _cp(argv, returncode=0)

    agent_runner = RecordingRunner(agent_handler)
    uid_map = {"alice_w1": 1001, "bob": 1002, "sysuser": 500, "root": 0}
    agent_app = create_node_agent_app(
        config=remote_cfg,
        node_id="node-1",
        runner=agent_runner,
        username_to_uid=lambda u: uid_map[u],
    )
    with TestClient(agent_app) as test_http:
        remote_adapter = Route2SlurmAdapter(
            remote_cfg, http_client=test_http, clock=clock
        )
        _exercise_all_write_methods(
            remote_adapter, is_remote=True, captured_argvs=agent_commands
        )


def _exercise_all_write_methods(
    adapter: Route2SlurmAdapter,
    *,
    is_remote: bool,
    captured_argvs: List[List[str]],
) -> None:
    sub = RawJobSubmission(
        node_id="node-1",
        local_username="alice_w1",
        partition="main",
        qos="normal",
        gpu_count=1,
        cpus=22,
        mem_gb=200.0,
        walltime_limit_minutes=720,
        work_dir="/home/alice_w1/exp",
        script_path="/home/alice_w1/exp/run.sh",
    )
    job = adapter.submit_job(sub)
    assert job.job_id == "5501"
    sbatch_argv = next(a for a in captured_argvs if any("sbatch" in tok for tok in a))
    assert "--parsable" in sbatch_argv
    assert "--chdir=/home/alice_w1/exp" in sbatch_argv
    if is_remote:
        assert sbatch_argv[:4] == ["sudo", "-n", "-u", "alice_w1"]

    # Negative Nice (Peer Queue Swap) + clamping
    adapter.update_job_nice("node-1", "5501", -500)
    assert any("Nice=-500" in a for a in captured_argvs)

    # long QOS promotion
    adapter.update_job_qos("node-1", "5501", "long")
    assert any("QOS=long" in a for a in captured_argvs)

    # Walltime > 24h formatted as D-HH:MM:SS
    adapter.update_job_walltime("node-1", "5501", 2880)
    assert any("TimeLimit=2-00:00:00" in a for a in captured_argvs)

    # Cancel
    adapter.cancel_job("node-1", "5501")
    assert any(Path(a[0]).name == "scancel" and a[1] == "5501" for a in captured_argvs)

    # Reservation create & delete
    res = RawSlurmReservation(
        reservation_name="sprint-cvpr",
        node_id="node-1",
        local_usernames=["alice_w1", "bob"],
        gpu_count=1,
        whole_node=False,
        start_time=INITIAL_NOW,
        end_time=INITIAL_NOW + timedelta(hours=24),
        reason="Paper deadline",
    )
    created = adapter.create_reservation(res)
    assert created.gpu_indices == [0]
    assert "IGNORE_JOBS" in created.flags
    assert any(
        "create" in a and "Flags=IGNORE_JOBS" in a and "TRES=gres/gpu=1" in a
        for a in captured_argvs
    )

    adapter.delete_reservation("node-1", "sprint-cvpr")
    assert any("delete" in a and "ReservationName=sprint-cvpr" in a for a in captured_argvs)

    # Drain & Resume
    adapter.drain_node("node-1", "Fan check\nline2")
    assert any(
        "State=DRAIN" in a and "Reason=Fan check line2" in a for a in captured_argvs
    )
    adapter.resume_node("node-1")
    assert any("State=RESUME" in a for a in captured_argvs)

    # Path validation
    assert adapter.validate_path("node-1", "alice_w1", "/home/alice_w1/exp") is True
    assert adapter.validate_path("node-1", "alice_w1", "/home/alice_w1/missing") is False


def test_route2_slurm_strict_input_validation_and_error_handling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _route2_config(with_agent_urls=False)
    adapter = Route2SlurmAdapter(
        cfg, runner=RecordingRunner(lambda argv, _in: _cp(argv, returncode=0))
    )

    # Unknown node -> NodeUnreachableError
    with pytest.raises(NodeUnreachableError):
        adapter.get_node("node-999")

    # Strict input / path / UID validation -> AdapterError
    with pytest.raises(AdapterError):
        adapter.update_job_nice("node-1", "101;rm -rf /", 10)
    with pytest.raises(AdapterError):
        adapter.update_job_qos("node-1", "101", "admin_super")
    with pytest.raises(AdapterError):
        adapter.update_job_walltime("node-1", "101", 0)
    with pytest.raises(AdapterError):
        adapter.cancel_job("node-1", "not-a-job")
    with pytest.raises(AdapterError):
        adapter.delete_reservation("node-1", "bad res!")
    with pytest.raises(AdapterError):
        adapter.drain_node("node-1", "   ")
    with pytest.raises(AdapterError):
        adapter.validate_path("node-1", "root", "/etc/shadow")
    with pytest.raises(AdapterError):
        adapter.validate_path("node-1", "alice_w1", "relative/path")
    with pytest.raises(AdapterError):
        adapter.validate_path("node-1", "alice_w1", "/tmp/bad\x00path")
    with pytest.raises(AdapterError):
        adapter.submit_job(
            RawJobSubmission(
                node_id="node-1",
                local_username="root",
                work_dir="/tmp",
                command="echo hi",
            )
        )
    with pytest.raises(AdapterError):
        adapter.submit_job(
            RawJobSubmission(
                node_id="node-1",
                local_username="alice_w1",
                work_dir="relative/dir",
                command="echo hi",
            )
        )
    with pytest.raises(AdapterError):
        adapter.submit_job(
            RawJobSubmission(
                node_id="node-1",
                local_username="alice_w1",
                work_dir="/home/alice_w1",
                script_path="relative.sh",
            )
        )
    with pytest.raises(AdapterError):
        adapter.submit_job(
            RawJobSubmission(
                node_id="node-1",
                local_username="alice_w1",
                work_dir="/home/alice_w1",
                command="   ",
            )
        )

    # TimeoutExpired & OSError in local runner -> NodeUnreachableError
    def timeout_runner(*_args: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd="sinfo", timeout=5)

    with pytest.raises(NodeUnreachableError):
        Route2SlurmAdapter(cfg, runner=timeout_runner).get_node("node-1")

    def oserror_runner(*_args: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("binary not found")

    with pytest.raises(NodeUnreachableError):
        Route2SlurmAdapter(cfg, runner=oserror_runner).get_node("node-1")

    # Empty sinfo -> NodeUnreachableError; non-zero sinfo -> AdapterError
    with pytest.raises(NodeUnreachableError):
        Route2SlurmAdapter(
            cfg, runner=RecordingRunner(lambda argv, _in: _cp(argv, stdout=""))
        ).get_node("node-1")
    with pytest.raises(AdapterError):
        Route2SlurmAdapter(
            cfg,
            runner=RecordingRunner(
                lambda argv, _in: _cp(argv, returncode=1, stderr="slurmctld down")
            ),
        ).get_node("node-1")

    # Remote HTTP error handling: missing env token, RequestError, HTTP 503, HTTP 403
    remote_cfg = _route2_config(with_agent_urls=True)
    monkeypatch.delenv("TEST_AGENT_TOKEN_1", raising=False)
    with pytest.raises(AdapterError):
        Route2SlurmAdapter(remote_cfg).get_node("node-1")

    monkeypatch.setenv("TEST_AGENT_TOKEN_1", "tok-1")

    def raise_connect(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(NodeUnreachableError):
        Route2SlurmAdapter(
            remote_cfg, transport=httpx.MockTransport(raise_connect)
        ).get_node("node-1")

    with pytest.raises(NodeUnreachableError):
        Route2SlurmAdapter(
            remote_cfg,
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(503, json={"detail": "down"})
            ),
        ).get_node("node-1")

    with pytest.raises(AdapterError):
        Route2SlurmAdapter(
            remote_cfg,
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(403, json={"detail": "Refusing sudo for UID (500)"})
            ),
        ).validate_path("node-1", "sysuser", "/tmp")

    # node_agent rejects UID < 1000 and non-matching node_id over HTTP
    monkeypatch.setenv("TEST_HELPER_HMAC_SECRET", "hmac-secret")
    agent_app = create_node_agent_app(
        config=remote_cfg,
        node_id="node-1",
        runner=RecordingRunner(lambda argv, _in: _cp(argv, returncode=0)),
        username_to_uid=lambda u: {"sysuser": 500, "alice_w1": 1001}[u],
    )
    with TestClient(agent_app) as test_http:
        headers = {"Authorization": "Bearer tok-1"}
        r_uid = test_http.post(
            "/slurm/validate-path",
            json={"local_username": "sysuser", "path": "/tmp/x"},
            headers=headers,
        )
        assert r_uid.status_code == 403
        r_mismatch = test_http.post(
            "/slurm/sbatch",
            json=RawJobSubmission(
                node_id="node-2",
                local_username="alice_w1",
                work_dir="/home/alice_w1",
                command="echo hi",
            ).model_dump(mode="json"),
            headers=headers,
        )
        assert r_mismatch.status_code == 400


# ---------------------------------------------------------------------------
# 2. PynvmlTelemetryAdapter & Route2TelemetryAdapter
# ---------------------------------------------------------------------------


def test_pynvml_imports_cleanly_without_nvidia_ml_py_and_fails_cleanly_on_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _route2_config(with_agent_urls=False)
    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "pynvml":
            raise ImportError("No module named 'pynvml'")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "pynvml", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)

    adapter = PynvmlTelemetryAdapter(cfg)
    with pytest.raises(AdapterError, match="nvidia-ml-py"):
        adapter.get_node_telemetry("node-1")


def test_pynvml_telemetry_cgroup_v1_v2_unmanaged_owners_low_compute_and_proc_parsing() -> None:
    cfg = _route2_config(with_agent_urls=False)
    clock = MutableClock()

    # Fake NVML state updated across ticks
    gpu_metrics: Dict[int, Dict[str, Any]] = {
        0: {
            "name": b"RTX 4090",
            "gpu_util": 1.0,
            "mem_util": 1.0,
            "vram_used": 18 * 1024**3,
            "vram_total": 24 * 1024**3,
            "power_mw": 40_000,
            "power_limit_mw": 450_000,
            "temp": 42,
            "compute_pids": [1111, 2222],
            "graphics_pids": [3333],
        },
        1: {
            "name": "RTX 4090",
            "gpu_util": 88.0,
            "mem_util": 60.0,
            "vram_used": 16 * 1024**3,
            "vram_total": 24 * 1024**3,
            "power_mw": 360_000,
            "power_limit_mw": 450_000,
            "temp": 73,
            "compute_pids": [4444],
            "graphics_pids": [],
        },
    }

    class FakeNvml:
        NVML_TEMPERATURE_GPU = 0

        def nvmlInit(self) -> None:
            pass

        def nvmlDeviceGetCount(self) -> int:
            return 2

        def nvmlDeviceGetHandleByIndex(self, idx: int) -> int:
            return idx

        def nvmlDeviceGetName(self, idx: int) -> Any:
            return gpu_metrics[idx]["name"]

        def nvmlDeviceGetUtilizationRates(self, idx: int) -> Any:
            return SimpleNamespace(
                gpu=gpu_metrics[idx]["gpu_util"],
                memory=gpu_metrics[idx]["mem_util"],
            )

        def nvmlDeviceGetMemoryInfo(self, idx: int) -> Any:
            return SimpleNamespace(
                used=gpu_metrics[idx]["vram_used"],
                total=gpu_metrics[idx]["vram_total"],
            )

        def nvmlDeviceGetPowerUsage(self, idx: int) -> int:
            return gpu_metrics[idx]["power_mw"]

        def nvmlDeviceGetEnforcedPowerLimit(self, idx: int) -> int:
            return gpu_metrics[idx]["power_limit_mw"]

        def nvmlDeviceGetTemperature(self, idx: int, _sensor: int) -> int:
            return gpu_metrics[idx]["temp"]

        def nvmlDeviceGetComputeRunningProcesses(self, idx: int) -> List[Any]:
            return [SimpleNamespace(pid=p) for p in gpu_metrics[idx]["compute_pids"]]

        def nvmlDeviceGetGraphicsRunningProcesses(self, idx: int) -> List[Any]:
            return [SimpleNamespace(pid=p) for p in gpu_metrics[idx]["graphics_pids"]]

    proc_files: Dict[str, str] = {
        # cgroup v1 Slurm job
        "1111/cgroup": "11:memory:/slurm/uid_1001/job_1001/step_0\n6:devices:/slurm/uid_1001/job_1001\n",
        # cgroup v2 Slurm job
        "2222/cgroup": "0::/system.slice/slurmstepd.scope/job_2002/step_batch\n",
        # Unmanaged raw SSH process
        "3333/cgroup": "0::/user.slice/user-1002.slice/session-14.scope\n",
        "3333/status": "Name:\tpython3\nState:\tS (sleeping)\nUid:\t1002\t1002\t1002\t1002\n",
        # Managed Slurm job on GPU 1
        "4444/cgroup": "0::/system.slice/slurmstepd.scope/job_1005/step_0\n",
        "stat": "cpu  1000 0 500 8500 0 0 0 0 0 0\ncpu0 500 0 250 4250 0 0 0 0 0 0\n",
        "meminfo": "MemTotal:       472907776 kB\nMemFree:         20000000 kB\nMemAvailable:   314572800 kB\n",
    }

    uid_names = {1001: "alice_w1", 1002: "bob"}
    adapter = PynvmlTelemetryAdapter(
        cfg,
        nvml=FakeNvml(),
        proc_reader=lambda rel: proc_files[rel],
        passwd_lookup=lambda uid: uid_names[uid],
        clock=clock,
    )

    snap1 = adapter.get_node_telemetry("node-1")
    assert snap1.node_id == "node-1"
    assert snap1.cpu_observed_pct == 15.0
    assert snap1.mem_total_gb == pytest.approx(451.0, rel=1e-2)
    assert snap1.mem_observed_used_gb == pytest.approx(151.0, rel=1e-2)

    g0, g1 = snap1.gpus
    assert g0.model == "RTX 4090"
    assert g0.active_pids == [1111, 2222, 3333]
    assert g0.unmanaged_pids == [3333]
    assert g0.unmanaged_pid_owners == {3333: "bob"}
    assert g0.suspected_low_compute_minutes == 0  # first idle sample starts clock
    assert g1.unmanaged_pids == []

    # Second sample 35 minutes later with updated /proc/stat & fallback /proc/meminfo (no MemAvailable)
    clock.advance(minutes=35)
    proc_files["stat"] = "cpu  1600 0 700 8700 0 0 0 0 0 0\n"  # delta busy=800, idle=200 -> 80%
    proc_files["meminfo"] = "MemTotal:       104857600 kB\nMemFree:        10485760 kB\nBuffers:         5242880 kB\nCached:         15728640 kB\n"

    snap2 = adapter.get_node_telemetry("node-1")
    assert snap2.cpu_observed_pct == 80.0
    assert snap2.mem_total_gb == 100.0
    assert snap2.mem_observed_used_gb == 70.0
    assert snap2.gpus[0].suspected_low_compute_minutes == 35
    assert snap2.gpus[1].suspected_low_compute_minutes == 0

    # Activity resumes on GPU 0 -> consecutive low-compute counter resets to 0
    clock.advance(minutes=5)
    gpu_metrics[0]["gpu_util"] = 75.0
    gpu_metrics[0]["power_mw"] = 350_000
    snap3 = adapter.get_node_telemetry("node-1")
    assert snap3.gpus[0].suspected_low_compute_minutes == 0

    # Idle OS display server (Xorg) in graphics_pids must NOT mark an idle GPU as occupied
    gpu_metrics[1]["compute_pids"] = []
    gpu_metrics[1]["graphics_pids"] = [5555]
    proc_files["5555/comm"] = "Xorg\n"
    proc_files["5555/cgroup"] = "0::/system.slice/gdm.service\n"
    proc_files["5555/status"] = "Name:\tXorg\nUid:\t0\t0\t0\t0\n"
    snap4 = adapter.get_node_telemetry("node-1")
    assert snap4.gpus[1].active_pids == []
    assert snap4.gpus[1].unmanaged_pids == []


def test_route2_telemetry_adapter_remote_http_and_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _route2_config(with_agent_urls=True)
    monkeypatch.setenv("TEST_HELPER_HMAC_SECRET", "hmac-secret")
    monkeypatch.setenv("TEST_AGENT_TOKEN_1", "agent-token-node1")

    fake_snapshot = RawNodeTelemetry(
        node_id="node-1",
        sampled_at=INITIAL_NOW,
        cpu_observed_pct=33.5,
        mem_observed_used_gb=120.0,
        mem_total_gb=451.0,
        gpus=[],
    )

    class StubCollector(PynvmlTelemetryAdapter):
        def get_node_telemetry(self, node_id: str) -> RawNodeTelemetry:
            return fake_snapshot

    agent_app = create_node_agent_app(
        config=cfg,
        node_id="node-1",
        telemetry_collector=StubCollector(cfg),
        runner=RecordingRunner(lambda argv, _in: _cp(argv)),
    )
    with TestClient(agent_app) as test_http:
        adapter = Route2TelemetryAdapter(cfg, http_client=test_http)
        snap = adapter.get_node_telemetry("node-1")
        assert snap.node_id == "node-1"
        assert snap.cpu_observed_pct == 33.5

    # Unknown node -> NodeUnreachableError
    with pytest.raises(NodeUnreachableError):
        Route2TelemetryAdapter(cfg).get_node_telemetry("node-404")

    # RequestError -> NodeUnreachableError
    def raise_err(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out")

    with pytest.raises(NodeUnreachableError):
        Route2TelemetryAdapter(
            cfg, transport=httpx.MockTransport(raise_err)
        ).get_node_telemetry("node-1")

    # HTTP 500 -> NodeUnreachableError; HTTP 401 -> AdapterError
    with pytest.raises(NodeUnreachableError):
        Route2TelemetryAdapter(
            cfg,
            transport=httpx.MockTransport(lambda _r: httpx.Response(503, json={"detail": "err"})),
        ).get_node_telemetry("node-1")

    with pytest.raises(AdapterError):
        Route2TelemetryAdapter(
            cfg,
            transport=httpx.MockTransport(lambda _r: httpx.Response(401, json={"detail": "denied"})),
        ).get_node_telemetry("node-1")


# ---------------------------------------------------------------------------
# 3. node_agent.py & Route2IdentityVerifier
# ---------------------------------------------------------------------------


def test_node_agent_secrets_fail_closed_and_http_bearer_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _route2_config(with_agent_urls=True)
    monkeypatch.delenv("TEST_HELPER_HMAC_SECRET", raising=False)
    monkeypatch.delenv("TEST_AGENT_TOKEN_1", raising=False)

    with pytest.raises(RuntimeError, match="helper_hmac_secret"):
        resolve_node_agent_secrets(cfg, "node-1")

    monkeypatch.setenv("TEST_HELPER_HMAC_SECRET", "hmac-ok")
    with pytest.raises(RuntimeError, match="agent_token"):
        resolve_node_agent_secrets(cfg, "node-1")

    with pytest.raises(RuntimeError, match="Unknown node_id"):
        resolve_node_agent_secrets(cfg, "node-missing")

    monkeypatch.setenv("TEST_AGENT_TOKEN_1", "secret-token-1")
    app = create_node_agent_app(
        config=cfg,
        node_id="node-1",
        runner=RecordingRunner(lambda argv, _in: _cp(argv)),
    )
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.post("/slurm/sinfo").status_code == 401
        assert (
            client.post("/slurm/sinfo", headers={"Authorization": "Basic abc"}).status_code
            == 401
        )
        assert (
            client.post("/slurm/sinfo", headers={"Authorization": "Bearer wrong"}).status_code
            == 403
        )
        assert (
            client.post(
                "/slurm/sinfo", headers={"Authorization": "Bearer secret-token-1"}
            ).status_code
            == 200
        )


def test_so_peercred_minting_and_route2_identity_verifier_security_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = MutableClock()
    cfg = _route2_config(with_agent_urls=False)
    secret = "shared-hmac-secret-value"
    monkeypatch.setenv("TEST_HELPER_HMAC_SECRET", secret)

    # Reject uid == 0 and uid < 1000
    for privileged_uid in (0, 500, 999):
        with pytest.raises(PermissionError):
            build_peercred_assertion(
                node_id="node-1",
                uid=privileged_uid,
                hmac_secret=secret,
                username_resolver=lambda _u: "nobody",
                clock=clock,
            )

    # handle_peercred_connection rejects uid < 1000 and closes socket without writing
    class FakeConn:
        def __init__(self) -> None:
            self.sent = bytearray()
            self.closed = False

        def sendall(self, data: bytes) -> None:
            self.sent.extend(data)

        def close(self) -> None:
            self.closed = True

    bad_conn = FakeConn()
    assert (
        handle_peercred_connection(
            bad_conn,  # type: ignore[arg-type]
            node_id="node-1",
            hmac_secret=secret,
            peercred_getter=lambda _s: (123, 0, 0),
            username_resolver=lambda _u: "root",
            clock=clock,
        )
        is None
    )
    assert bad_conn.closed is True
    assert bad_conn.sent == b""

    # Valid uid >= 1000 mints HMAC-signed OSIdentityAssertion over socket
    good_conn = FakeConn()
    minted = handle_peercred_connection(
        good_conn,  # type: ignore[arg-type]
        node_id="node-1",
        hmac_secret=secret,
        peercred_getter=lambda _s: (456, 1001, 1001),
        username_resolver=lambda _u: "alice_w1",
        clock=clock,
    )
    assert good_conn.closed is True
    assert minted is not None
    decoded = json.loads(good_conn.sent.decode("utf-8"))
    assert decoded == minted
    assert decoded["mechanism"] == "so_peercred"
    assert decoded["uid"] == 1001
    assert decoded["local_username"] == "alice_w1"

    store = OperationalStore(None, clock=clock)
    verifier = Route2IdentityVerifier(cfg, store=store, clock=clock)

    assertion = OSIdentityAssertion.model_validate(decoded)
    assert verifier.verify(assertion) == ("node-1", "alice_w1")

    # Replay of same (node_id, nonce) rejected
    with pytest.raises(IdentityVerificationError, match="replay"):
        verifier.verify(assertion)

    # Tampered HMAC proof rejected
    tampered = assertion.model_copy(
        update={"nonce": "fresh-nonce-1", "proof": "0" * 64}
    )
    with pytest.raises(IdentityVerificationError, match="HMAC"):
        verifier.verify(tampered)

    # uid < 1000 rejected even with matching HMAC
    low_uid_iso = clock().isoformat()
    low_uid_proof = compute_peercred_hmac(
        secret,
        node_id="node-1",
        local_username="daemon",
        uid=999,
        issued_at_iso=low_uid_iso,
        nonce="low-uid-nonce",
    )
    with pytest.raises(IdentityVerificationError, match="<1000"):
        verifier.verify(
            OSIdentityAssertion(
                node_id="node-1",
                local_username="daemon",
                uid=999,
                issued_at=clock(),
                nonce="low-uid-nonce",
                proof=low_uid_proof,
                mechanism="so_peercred",
            )
        )

    # Expired (> 60s old) and future (> 60s ahead) rejected
    old_ts = clock() - timedelta(seconds=61)
    old_proof = compute_peercred_hmac(
        secret,
        node_id="node-1",
        local_username="alice_w1",
        uid=1001,
        issued_at_iso=old_ts.isoformat(),
        nonce="old-nonce",
    )
    with pytest.raises(IdentityVerificationError, match="60s"):
        verifier.verify(
            OSIdentityAssertion(
                node_id="node-1",
                local_username="alice_w1",
                uid=1001,
                issued_at=old_ts,
                nonce="old-nonce",
                proof=old_proof,
                mechanism="so_peercred",
            )
        )

    future_ts = clock() + timedelta(seconds=65)
    future_proof = compute_peercred_hmac(
        secret,
        node_id="node-1",
        local_username="alice_w1",
        uid=1001,
        issued_at_iso=future_ts.isoformat(),
        nonce="future-nonce",
    )
    with pytest.raises(IdentityVerificationError, match="60s"):
        verifier.verify(
            OSIdentityAssertion(
                node_id="node-1",
                local_username="alice_w1",
                uid=1001,
                issued_at=future_ts,
                nonce="future-nonce",
                proof=future_proof,
                mechanism="so_peercred",
            )
        )


def test_route2_identity_verifier_munge_mock_verification() -> None:
    clock = MutableClock()
    cfg = _route2_config(with_agent_urls=False)
    epoch = int(clock().timestamp())

    valid_unmunge = (
        "STATUS:           Success (0)\n"
        f"ENCODE_TIME:      2026-12-10 04:00:00 +0000 ({epoch})\n"
        "UID:              alice_w1 (1001)\n"
        "GID:              alice_w1 (1001)\n"
    )
    verifier = Route2IdentityVerifier(
        cfg,
        hmac_secret="unused",
        munge_runner=lambda argv, text, _t: _cp(argv, stdout=valid_unmunge),
        clock=clock,
    )
    assert verifier.verify(
        OSIdentityAssertion(
            node_id="node-1",
            local_username="alice_w1",
            uid=1001,
            issued_at=clock(),
            nonce="munge-n1",
            proof="MUNGE:fake-cred",
            mechanism="munge",
        )
    ) == ("node-1", "alice_w1")

    # Non-zero unmunge exit
    bad_exit = Route2IdentityVerifier(
        cfg,
        munge_runner=lambda argv, _t, _to: _cp(argv, returncode=15, stderr="Expired"),
        clock=clock,
    )
    with pytest.raises(IdentityVerificationError, match="exit 15"):
        bad_exit.verify(
            OSIdentityAssertion(
                node_id="node-1",
                issued_at=clock(),
                nonce="munge-n2",
                proof="MUNGE:bad",
                mechanism="munge",
            )
        )

    # System UID in unmunge output rejected
    sys_uid_out = (
        "STATUS:           Success (0)\n"
        f"ENCODE_TIME:      2026-12-10 04:00:00 +0000 ({epoch})\n"
        "UID:              root (0)\n"
    )
    sys_verifier = Route2IdentityVerifier(
        cfg,
        munge_runner=lambda argv, _t, _to: _cp(argv, stdout=sys_uid_out),
        clock=clock,
    )
    with pytest.raises(IdentityVerificationError, match="<1000"):
        sys_verifier.verify(
            OSIdentityAssertion(
                node_id="node-1",
                issued_at=clock(),
                nonce="munge-n3",
                proof="MUNGE:root",
                mechanism="munge",
            )
        )

    # Expired ENCODE_TIME rejected
    stale_epoch = int((clock() - timedelta(seconds=120)).timestamp())
    stale_out = (
        "STATUS:           Success (0)\n"
        f"ENCODE_TIME:      2026-12-10 03:58:00 +0000 ({stale_epoch})\n"
        "UID:              alice_w1 (1001)\n"
    )
    stale_verifier = Route2IdentityVerifier(
        cfg,
        munge_runner=lambda argv, _t, _to: _cp(argv, stdout=stale_out),
        clock=clock,
    )
    with pytest.raises(IdentityVerificationError, match="60s"):
        stale_verifier.verify(
            OSIdentityAssertion(
                node_id="node-1",
                issued_at=clock(),
                nonce="munge-n4",
                proof="MUNGE:stale",
                mechanism="munge",
            )
        )


# ---------------------------------------------------------------------------
# 4. Route2PrivateNotifier: 1-to-1 channels, broadcast rejection, silent failure
# ---------------------------------------------------------------------------


def test_route2_private_notifier_channels_broadcast_rejection_and_silent_degradation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = MutableClock()
    monkeypatch.setenv("TEST_WECOM_SECRET", "wecom-sec")
    monkeypatch.setenv("TEST_WXPUSHER_TOKEN", "wxp-tok")

    notif_cfg = NotificationChannelsConfig(
        public_base_url="http://lab.example.local:8000",
        wecom_corp_id="ww123456",
        wecom_agent_id="1000001",
        wecom_secret_env="TEST_WECOM_SECRET",
        wxpusher_app_token_env="TEST_WXPUSHER_TOKEN",
        smtp_host="smtp.example.local",
        smtp_port=587,
        smtp_from="labgpu@example.local",
    )
    cfg = _route2_config(notifications=notif_cfg)
    store = OperationalStore(None, clock=clock)
    store.upsert_notification_prefs(
        NotificationPrefsRecord(
            user_id="alice",
            inbox_enabled=True,
            wecom_user_id="alice.chan",
            wxpusher_uid="UID_alice_1",
            email="alice@example.local",
            enabled_channels=["inbox", "wecom", "wxpusher", "email"],
            updated_at=clock(),
        )
    )

    http_calls: List[Tuple[str, str, Any]] = []

    def http_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "qyapi.weixin.qq.com" and req.url.path.endswith("/gettoken"):
            http_calls.append(("wecom_token", str(req.url), None))
            return httpx.Response(200, json={"errcode": 0, "access_token": "tok-abc"})
        if req.url.host == "qyapi.weixin.qq.com" and req.url.path.endswith("/message/send"):
            body = json.loads(req.content.decode("utf-8"))
            http_calls.append(("wecom_send", str(req.url), body))
            return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})
        if req.url.host == "wxpusher.zjiecode.com":
            body = json.loads(req.content.decode("utf-8"))
            http_calls.append(("wxpusher", str(req.url), body))
            return httpx.Response(200, json={"code": 1000, "success": True})
        raise AssertionError(f"Unexpected URL: {req.url}")

    sent_emails: List[email.message.Message] = []

    class FakeSmtp:
        def __init__(self, host: str, port: int, timeout: float) -> None:
            self.host = host
            self.port = port

        def __enter__(self) -> "FakeSmtp":
            return self

        def __exit__(self, *_args: Any) -> None:
            pass

        def send_message(self, msg: email.message.Message) -> None:
            sent_emails.append(msg)

    notifier = Route2PrivateNotifier(
        cfg,
        store=store,
        transport=httpx.MockTransport(http_handler),
        smtp_factory=FakeSmtp,
    )

    for ch in ("inbox", "wecom", "wxpusher", "email"):
        notifier.send(
            NotificationMessage(
                recipient_user_id="alice",
                channel=ch,  # type: ignore[arg-type]
                category="walltime_warning",
                title="Job #101 ending soon",
                body="15 minutes left on node-1",
                deep_link="/inbox",
                created_at=clock(),
            )
        )

    assert len(http_calls) == 3
    wecom_payload = http_calls[1][2]
    assert wecom_payload["touser"] == "alice.chan"
    assert "http://lab.example.local:8000/inbox" in wecom_payload["text"]["content"]

    wx_payload = http_calls[2][2]
    assert wx_payload["uids"] == ["UID_alice_1"]

    assert len(sent_emails) == 1
    assert sent_emails[0]["To"] == "alice@example.local"
    assert sent_emails[0]["From"] == "labgpu@example.local"

    # Broadcast / multi-recipient rejection
    for bad_recipient in ("@all", "all", "everyone", "alice,bob", "alice;bob", "@here"):
        with pytest.raises(ValueError, match="Broadcast"):
            notifier.send(
                NotificationMessage(
                    recipient_user_id=bad_recipient,
                    channel="inbox",
                    category="idle_nudge",
                    title="Test",
                    body="Body",
                    created_at=clock(),
                )
            )

    # Silent degradation via NotificationService when HTTP/SMTP backends fail
    def failing_http(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down")

    def failing_smtp(_h: str, _p: int, _t: float) -> Any:
        raise smtplib.SMTPException("smtp down")

    failing_notifier = Route2PrivateNotifier(
        cfg,
        store=store,
        transport=httpx.MockTransport(failing_http),
        smtp_factory=failing_smtp,
    )
    with pytest.raises(NotificationDeliveryError):
        failing_notifier.send(
            NotificationMessage(
                recipient_user_id="alice",
                channel="wecom",
                category="idle_nudge",
                title="Idle",
                body="Check GPU",
                created_at=clock(),
            )
        )

    svc = NotificationService(
        config=cfg,
        store=store,
        notifier=failing_notifier,
        clock=clock,
    )
    view = svc.send_private_notification(
        recipient_user_id="alice",
        category="idle_nudge",
        title="Idle nudge",
        body="Low compute for 30m",
    )
    assert view.recipient_user_id == "alice"
    assert store.get_notification(view.message_id) is not None


# ---------------------------------------------------------------------------
# 5. main.py (--config fail-closed, background loop) & labrack.__main__ CLI
# ---------------------------------------------------------------------------


def test_build_app_from_config_fail_closed_secrets_and_lifespan_startup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = yaml.safe_load(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
    raw["helper_hmac_secret_env"] = "TEST_PROD_HMAC"
    raw["storage"] = {"sqlite_path": str(tmp_path / "helper_state.db")}
    raw["nodes"][0]["agent_url"] = "http://10.0.0.11:8420"
    raw["nodes"][0]["agent_token_env"] = "TEST_NODE1_TOKEN"

    cfg_path = tmp_path / "fleet.prod.yaml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    # Missing HMAC secret -> abort
    monkeypatch.delenv("TEST_PROD_HMAC", raising=False)
    monkeypatch.setenv("TEST_NODE1_TOKEN", "tok-n1")
    with pytest.raises(RuntimeError, match="TEST_PROD_HMAC"):
        build_app_from_config(cfg_path, static_dir=None, enable_background_loop=False)

    # Missing node agent token -> abort
    monkeypatch.setenv("TEST_PROD_HMAC", "hmac-ok")
    monkeypatch.delenv("TEST_NODE1_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="TEST_NODE1_TOKEN"):
        build_app_from_config(cfg_path, static_dir=None, enable_background_loop=False)

    # agent_url without agent_token_env -> abort
    bad_raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    del bad_raw["nodes"][0]["agent_token_env"]
    bad_cfg_path = tmp_path / "fleet.bad.yaml"
    bad_cfg_path.write_text(yaml.safe_dump(bad_raw), encoding="utf-8")
    with pytest.raises(RuntimeError, match="agent_token_env"):
        build_app_from_config(bad_cfg_path, static_dir=None, enable_background_loop=False)

    # Valid secrets -> starts cleanly and runs lifespan background tick
    monkeypatch.setenv("TEST_NODE1_TOKEN", "tok-n1")
    app = build_app_from_config(
        cfg_path,
        static_dir=None,
        enable_background_loop=True,
        tick_interval_seconds=60.0,
    )
    with TestClient(app) as client:
        res_v1 = client.get("/api/v1/health")
        res_alias = client.get("/api/health")
        assert res_v1.status_code == 200
        assert res_alias.status_code == 200
        assert res_v1.json()["topology"] == "route2"
        assert res_v1.json()["configured_nodes"] == 3


def test_run_background_tick_isolates_step_failures() -> None:
    calls: List[str] = []

    class FakeStep:
        def __init__(self, name: str, should_fail: bool = False) -> None:
            self.name = name
            self.should_fail = should_fail

        def run(self) -> None:
            calls.append(self.name)
            if self.should_fail:
                raise RuntimeError(f"{self.name} boom")

    state = SimpleNamespace(
        fairshare_service=SimpleNamespace(record_slice=FakeStep("fairshare").run),
        nice_reconciler=SimpleNamespace(reconcile_all=FakeStep("nice", should_fail=True).run),
        patrol_service=SimpleNamespace(run_tick=FakeStep("patrol").run),
        swap_service=SimpleNamespace(expire_stale_swaps=FakeStep("swaps").run),
    )
    fake_app = SimpleNamespace(state=state)

    outcomes = run_background_tick(fake_app)  # type: ignore[arg-type]
    assert outcomes == {
        "fairshare": True,
        "nice_reconciler": False,
        "patrol": True,
        "swaps_expiry": True,
    }
    assert calls == ["fairshare", "nice", "patrol", "swaps"]


def test_labgpu_main_cli_demo_and_config_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LAB_HELPER_CONFIG", raising=False)
    monkeypatch.delenv("LABGPU_DEMO", raising=False)

    # Neither --demo nor --config -> SystemExit(2)
    with pytest.raises(SystemExit) as exc_none:
        labgpu_main.main([])
    assert exc_none.value.code == 2

    # Combining --demo and --config -> SystemExit(2)
    with pytest.raises(SystemExit) as exc_both:
        labgpu_main.main(["--demo", "--config", str(EXAMPLE_CONFIG_PATH)])
    assert exc_both.value.code == 2

    # --demo invokes uvicorn on labrack.main:app
    uvicorn_calls: List[Tuple[Any, str, int]] = []
    monkeypatch.setattr(
        labgpu_main.uvicorn,
        "run",
        lambda target, host, port: uvicorn_calls.append((target, host, port)),
    )
    labgpu_main.main(["--demo", "--port", "9001"])
    assert uvicorn_calls == [("labrack.main:app", "127.0.0.1", 9001)]

    # --config builds production app and sets LAB_HELPER_CONFIG
    raw = yaml.safe_load(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
    raw["helper_hmac_secret_env"] = "TEST_CLI_HMAC"
    cfg_path = tmp_path / "cli_fleet.yaml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.setenv("TEST_CLI_HMAC", "cli-hmac-secret")

    uvicorn_calls.clear()
    labgpu_main.main(["--config", str(cfg_path), "--host", "127.0.0.1", "--port", "9002"])
    assert os.environ.get("LAB_HELPER_CONFIG") == str(cfg_path.resolve())
    assert len(uvicorn_calls) == 1
    assert uvicorn_calls[0][1:] == ("127.0.0.1", 9002)


def test_node_agent_main_env_fallback_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "LABRACK_CONFIG",
        "LABRACK_NODE_ID",
        "LABRACK_AGENT_HOST",
        "LABRACK_AGENT_PORT",
        "LABRACK_PEERCRED_SOCKET",
        "LAB_HELPER_CONFIG",
        "LABGPU_CONFIG",
        "LABGPU_NODE_ID",
        "LABGPU_AGENT_HOST",
        "LABGPU_AGENT_PORT",
        "LABGPU_PEERCRED_SOCKET",
    ):
        monkeypatch.delenv(var, raising=False)

    # Missing config -> fail closed (SystemExit(2))
    with pytest.raises(SystemExit) as exc_missing_cfg:
        node_agent.main([])
    assert exc_missing_cfg.value.code == 2

    raw = yaml.safe_load(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
    raw["helper_hmac_secret_env"] = "TEST_AGENT_MAIN_HMAC"
    raw["nodes"][0]["agent_token_env"] = "TEST_AGENT_MAIN_TOKEN"
    cfg_path = tmp_path / "agent_fleet.yaml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    monkeypatch.setenv("LAB_HELPER_CONFIG", str(cfg_path))
    monkeypatch.setenv("TEST_AGENT_MAIN_HMAC", "agent-hmac-secret")
    monkeypatch.setenv("TEST_AGENT_MAIN_TOKEN", "agent-bearer-token")

    # Missing node_id -> fail closed (SystemExit(2))
    with pytest.raises(SystemExit) as exc_missing_node:
        node_agent.main([])
    assert exc_missing_node.value.code == 2

    # Invalid LABGPU_AGENT_PORT -> fail closed (SystemExit(2))
    monkeypatch.setenv("LABGPU_NODE_ID", "node-1")
    monkeypatch.setenv("LABGPU_AGENT_PORT", "not-a-port")
    with pytest.raises(SystemExit) as exc_bad_port:
        node_agent.main([])
    assert exc_bad_port.value.code == 2

    # Full env-var fallback launches uvicorn with configured host/port/socket
    monkeypatch.setenv("LABGPU_AGENT_HOST", "127.0.0.1")
    monkeypatch.setenv("LABGPU_AGENT_PORT", "9420")
    monkeypatch.setenv("LABGPU_PEERCRED_SOCKET", str(tmp_path / "peercred.sock"))

    uvicorn_calls: List[Tuple[Any, str, int]] = []
    peercred_calls: List[Tuple[str, str]] = []

    class FakePeercredServer:
        def __init__(self, *, socket_path: str | Path, node_id: str, hmac_secret: str) -> None:
            peercred_calls.append((str(socket_path), node_id))

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    monkeypatch.setattr(node_agent, "PeercredSocketServer", FakePeercredServer)
    monkeypatch.setattr(
        node_agent.uvicorn,
        "run",
        lambda app, host, port: uvicorn_calls.append((app, host, port)),
    )

    rc = node_agent.main([])
    assert rc == 0
    assert len(uvicorn_calls) == 1
    assert uvicorn_calls[0][1:] == ("127.0.0.1", 9420)
    if hasattr(socket, "AF_UNIX"):
        assert peercred_calls == [(str(tmp_path / "peercred.sock"), "node-1")]

    # LABGPU_CONFIG fallback when LAB_HELPER_CONFIG is unset
    monkeypatch.delenv("LAB_HELPER_CONFIG")
    monkeypatch.setenv("LABGPU_CONFIG", str(cfg_path))
    uvicorn_calls.clear()
    assert node_agent.main([]) == 0
    assert len(uvicorn_calls) == 1
    assert uvicorn_calls[0][1:] == ("127.0.0.1", 9420)


def test_auth_peercred_future_skewed_nonce_cannot_be_replayed_later() -> None:
    clock = MutableClock()
    cfg = _route2_config(with_agent_urls=False)
    secret = "shared-hmac-secret-value"
    store = OperationalStore(None, clock=clock)
    verifier = Route2IdentityVerifier(cfg, store=store, hmac_secret=secret, clock=clock)

    issued_future = clock() + timedelta(seconds=50)
    proof = compute_peercred_hmac(
        secret,
        node_id="node-1",
        local_username="alice_w1",
        uid=1001,
        issued_at_iso=issued_future.isoformat(),
        nonce="future-skew-nonce",
    )
    assertion = OSIdentityAssertion(
        node_id="node-1",
        local_username="alice_w1",
        uid=1001,
        issued_at=issued_future,
        nonce="future-skew-nonce",
        proof=proof,
        mechanism="so_peercred",
    )
    assert verifier.verify(assertion) == ("node-1", "alice_w1")

    # Advance 65s: still within 60s of issued_future, so replay MUST still be rejected
    clock.advance(seconds=65)
    with pytest.raises(IdentityVerificationError, match="replay"):
        verifier.verify(assertion)


def test_route2_command_equals_sinfo_na_sbatch_empty_and_tres_per_node() -> None:
    cfg = _route2_config(with_agent_urls=False)

    def handler(argv: Sequence[str], _stdin: Optional[str]) -> subprocess.CompletedProcess[str]:
        cmd = Path(argv[0]).name
        if cmd == "sinfo":
            return _cp(argv, stdout="node-3|idle|N/A|237568|gpu:rtx6000d:4|N/A\n")
        if cmd == "squeue":
            return _cp(
                argv,
                stdout="5001|bob|main|normal|PENDING|Resources|30|58G|12:00:00|00:00|2026-12-10T03:50:00|N/A|0|1000|N/A\n",
            )
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(
                argv,
                stdout=(
                    "JobId=5001 UserId=bob(1002) Partition=main QOS=normal JobState=PENDING "
                    "Reason=Resources NumCPUs=30 MinMemoryNode=58G "
                    "ReqTRES=cpu=30,mem=58G,node=1 TresPerNode=gres/gpu:rtx6000d:2 "
                    "Command=python train.py lr=1e-4 WANDB_MODE=disabled WorkDir=/home/bob/exp "
                    "SubmitTime=2026-12-10T03:50:00 StartTime=N/A TimeLimit=12:00:00 RunTime=00:00:00\n"
                ),
            )
        if cmd == "sbatch":
            return _cp(argv, returncode=0, stdout="")
        return _cp(argv)

    adapter = Route2SlurmAdapter(cfg, runner=RecordingRunner(handler), clock=MutableClock())

    node = adapter.get_node("node-3")
    assert node.cpus_allocated == 0
    assert node.cpus_total == cfg.get_node("node-3").allocatable_cpus

    jobs = adapter.list_jobs("node-3")
    assert len(jobs) == 1
    assert jobs[0].gpu_count == 2
    assert jobs[0].command == "python train.py lr=1e-4 WANDB_MODE=disabled"
    assert jobs[0].work_dir == "/home/bob/exp"

    with pytest.raises(AdapterError, match="empty output"):
        adapter.submit_job(
            RawJobSubmission(
                node_id="node-3",
                local_username="bob",
                work_dir="/home/bob/exp",
                command="echo hi",
            )
        )


def test_validate_dependency_and_scontrol_dependency_parsing() -> None:
    assert validate_dependency("after:123") == "after:123"
    assert validate_dependency("after:123_4") == "after:123_4"
    assert validate_dependency("  after:98765  ") == "after:98765"
    assert validate_dependency("after:123\n") == "after:123"

    for bad_dep in (
        "",
        "   ",
        "-after:123",
        "after:123;rm -rf /",
        "after:123&&id",
        "after:123|cat",
        "afterok:123",
        "afterany:123",
        "after:123\nid",
        "after:123\r\nrm",
        "after:123\x00",
        "\x00after:123",
        "after:abc",
    ):
        with pytest.raises(ValueError):
            validate_dependency(bad_dep)

    # _parse_scontrol_job_line and _merge_squeue_and_scontrol parse WorkDir, Command, and Dependency
    cfg = _route2_config(with_agent_urls=False)
    squeue_out = "\n".join(
        [
            "3003|bob|main|normal|PENDING|Dependency|30|58G|12:00:00|00:00|2026-12-10T03:50:00|N/A|0|1000|N/A",
            "3004|carol_c|main|normal|PENDING|DependencyNeverSatisfied|30|58G|12:00:00|00:00|2026-12-10T03:51:00|N/A|0|1000|N/A",
            "3005|alice|main|normal|PENDING|Resources|30|58G|12:00:00|00:00|2026-12-10T03:52:00|N/A|0|1000|N/A",
        ]
    )
    scontrol_out = "\n".join(
        [
            (
                "JobId=3003 UserId=bob(1002) Partition=main QOS=normal JobState=PENDING "
                "Reason=Dependency Dependency=after:3002(unfulfilled) NumCPUs=30 MinMemoryNode=58G "
                "Command=/home/bob/exp/resume.sh WorkDir=/home/bob/exp "
                "SubmitTime=2026-12-10T03:50:00 StartTime=N/A TimeLimit=12:00:00 RunTime=00:00:00"
            ),
            (
                "JobId=3004 UserId=carol_c(1003) Partition=main QOS=normal JobState=PENDING "
                "Reason=DependencyNeverSatisfied Dependency=after:3002(failed) NumCPUs=30 MinMemoryNode=58G "
                "Command=python eval.py WorkDir=/home/carol_c/eval "
                "SubmitTime=2026-12-10T03:51:00 StartTime=N/A TimeLimit=12:00:00 RunTime=00:00:00"
            ),
            (
                "JobId=3005 UserId=alice(1001) Partition=main QOS=normal JobState=PENDING "
                "Reason=Resources Dependency=(null) NumCPUs=30 MinMemoryNode=58G "
                "Command=/home/alice/train.sh WorkDir=/home/alice/train "
                "SubmitTime=2026-12-10T03:52:00 StartTime=N/A TimeLimit=12:00:00 RunTime=00:00:00"
            ),
        ]
    )

    def handler(argv: Sequence[str], _stdin: Optional[str]) -> subprocess.CompletedProcess[str]:
        cmd = Path(argv[0]).name
        if cmd == "squeue":
            return _cp(argv, stdout=squeue_out + "\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(argv, stdout=scontrol_out + "\n")
        return _cp(argv)

    adapter = Route2SlurmAdapter(cfg, runner=RecordingRunner(handler), clock=MutableClock())
    jobs = {j.job_id: j for j in adapter.list_jobs("node-3")}

    assert jobs["3003"].dependency == "after:3002"
    assert jobs["3003"].work_dir == "/home/bob/exp"
    assert jobs["3003"].command == "/home/bob/exp/resume.sh"

    assert jobs["3004"].dependency == "after:3002"
    assert jobs["3004"].work_dir == "/home/carol_c/eval"
    assert jobs["3004"].command == "python eval.py"

    assert jobs["3005"].dependency is None
    assert jobs["3005"].work_dir == "/home/alice/train"
    assert jobs["3005"].command == "/home/alice/train.sh"


def test_route2_submit_dependency_hold_promotion_rollback_and_clear_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = MutableClock()
    monkeypatch.setenv("TEST_HELPER_HMAC_SECRET", "super-secret-hmac-key")
    monkeypatch.setenv("TEST_AGENT_TOKEN_1", "agent-token-node1")

    local_cfg = _route2_config(with_agent_urls=False)
    local_calls: List[List[str]] = []

    def local_handler(argv: Sequence[str], _stdin: Optional[str]) -> subprocess.CompletedProcess[str]:
        local_calls.append(list(argv))
        cmd = Path(argv[0]).name
        if cmd == "sbatch":
            return _cp(argv, stdout="6601;lab-node-1\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(
                argv,
                stdout=(
                    "JobId=6601 UserId=alice_w1(1001) Partition=main QOS=long JobState=PENDING "
                    "Reason=Dependency Dependency=after:3001(unfulfilled) NumCPUs=22 "
                    "ReqTRES=cpu=22,mem=200G,gres/gpu=1 TimeLimit=3-11:20:00 "
                    "SubmitTime=2026-12-10T04:00:00 WorkDir=/home/alice_w1/exp"
                ),
            )
        return _cp(argv, returncode=0)

    local_adapter = Route2SlurmAdapter(
        local_cfg, runner=RecordingRunner(local_handler), clock=clock
    )

    # 1. Operator hold-submit-update-release for long QOS with extended walltime & dependency
    submitted = local_adapter.submit_job(
        RawJobSubmission(
            node_id="node-1",
            local_username="alice_w1",
            partition="main",
            qos="long",
            gpu_count=1,
            cpus=22,
            mem_gb=200.0,
            walltime_limit_minutes=5000,
            work_dir="/home/alice_w1/exp",
            script_path="/home/alice_w1/exp/run.sh",
            dependency="after:3001",
        )
    )
    assert submitted.job_id == "6601"
    assert submitted.qos == "long"
    assert submitted.dependency == "after:3001"

    sbatch_argv = next(a for a in local_calls if Path(a[0]).name == "sbatch")
    assert "--qos=normal" in sbatch_argv
    assert "--time=3-00:00:00" in sbatch_argv
    assert "--dependency=after:3001" in sbatch_argv
    assert "--hold" in sbatch_argv

    scontrol_updates = [a for a in local_calls if Path(a[0]).name == "scontrol" and a[1] == "update"]
    assert any("QOS=long" in a for a in scontrol_updates)
    assert any("TimeLimit=3-11:20:00" in a for a in scontrol_updates)
    assert any(Path(a[0]).name == "scontrol" and a[1:3] == ["release", "6601"] for a in local_calls)

    # 2. clear_job_dependency & release_job locally (shell=False verified via default runner / RecordingRunner argv list)
    local_calls.clear()
    local_adapter.clear_job_dependency("node-1", "6601")
    assert any(
        Path(a[0]).name == "scontrol" and a[1:] == ["update", "JobId=6601", "Dependency="]
        for a in local_calls
    )
    local_adapter.release_job("node-1", "6601")
    assert any(
        Path(a[0]).name == "scontrol" and a[1:] == ["release", "6601"]
        for a in local_calls
    )

    # Verify invalid job_id / dependency rejected cleanly with AdapterError
    with pytest.raises(AdapterError):
        local_adapter.clear_job_dependency("node-1", "6601;rm")
    with pytest.raises(AdapterError):
        local_adapter.release_job("node-1", "bad_id")
    with pytest.raises(AdapterError):
        local_adapter.submit_job(
            RawJobSubmission(
                node_id="node-1",
                local_username="alice_w1",
                work_dir="/home/alice_w1/exp",
                command="echo hi",
                dependency="afterok:3001",
            )
        )

    # 3. Rollback cancel_job when operator promotion fails (priority QOS update fails)
    rollback_calls: List[List[str]] = []

    def fail_promote_handler(argv: Sequence[str], _stdin: Optional[str]) -> subprocess.CompletedProcess[str]:
        rollback_calls.append(list(argv))
        cmd = Path(argv[0]).name
        if cmd == "sbatch":
            return _cp(argv, stdout="6602;lab-node-1\n")
        if cmd == "scontrol" and "QOS=priority" in argv:
            return _cp(argv, returncode=1, stderr="Invalid qos specification")
        return _cp(argv, returncode=0)

    rollback_adapter = Route2SlurmAdapter(
        local_cfg, runner=RecordingRunner(fail_promote_handler), clock=clock
    )
    with pytest.raises(AdapterError, match="scontrol update QOS failed"):
        rollback_adapter.submit_job(
            RawJobSubmission(
                node_id="node-1",
                local_username="alice_w1",
                qos="priority",
                walltime_limit_minutes=720,
                work_dir="/home/alice_w1/exp",
                command="python train.py",
                dependency="after:3001",
            )
        )
    assert any(Path(a[0]).name == "scancel" and a[1] == "6602" for a in rollback_calls)

    # 4. Remote node_agent HTTP checks for /slurm/sbatch, /slurm/scontrol-update, /slurm/scontrol-release
    remote_cfg = _route2_config(with_agent_urls=True)
    agent_calls: List[List[str]] = []

    def agent_handler(argv: Sequence[str], _stdin: Optional[str]) -> subprocess.CompletedProcess[str]:
        agent_calls.append(list(argv))
        if argv[0] == "sudo" and "sbatch" in argv:
            return _cp(argv, stdout="6603;lab-node-1\n")
        if Path(argv[0]).name == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(
                argv,
                stdout=(
                    "JobId=6603 UserId=alice_w1(1001) Partition=main QOS=priority JobState=PENDING "
                    "Reason=Dependency Dependency=after:3001(unfulfilled) NumCPUs=22 "
                    "ReqTRES=cpu=22,mem=200G,gres/gpu=1 TimeLimit=12:00:00 "
                    "SubmitTime=2026-12-10T04:00:00 WorkDir=/home/alice_w1/exp"
                ),
            )
        return _cp(argv, returncode=0)

    agent_app = create_node_agent_app(
        config=remote_cfg,
        node_id="node-1",
        runner=RecordingRunner(agent_handler),
        username_to_uid=lambda u: {"alice_w1": 1001}[u],
    )
    with TestClient(agent_app) as test_http:
        headers = {"Authorization": "Bearer agent-token-node1"}

        # Injection rejected (400) on /slurm/sbatch, /slurm/scontrol-update, /slurm/scontrol-release
        for bad_dep in ("afterok:12", "after:12;id", "after:12&&whoami", "after:12\nid", "after:12\x00"):
            r_sb = test_http.post(
                "/slurm/sbatch",
                json=RawJobSubmission(
                    node_id="node-1",
                    local_username="alice_w1",
                    work_dir="/home/alice_w1/exp",
                    command="echo hi",
                    dependency=bad_dep,
                ).model_dump(mode="json"),
                headers=headers,
            )
            assert r_sb.status_code == 400, f"sbatch accepted bad dependency {bad_dep!r}"

            r_up = test_http.post(
                "/slurm/scontrol-update",
                json={"job_id": "6603", "dependency": bad_dep},
                headers=headers,
            )
            assert r_up.status_code == 400, f"scontrol-update accepted bad dependency {bad_dep!r}"

        assert (
            test_http.post(
                "/slurm/scontrol-release",
                json={"job_id": "6603;id"},
                headers=headers,
            ).status_code
            == 400
        )

        # Remote Route2SlurmAdapter exercises submit (hold+promote+release), clear_job_dependency, release_job
        remote_adapter = Route2SlurmAdapter(remote_cfg, http_client=test_http, clock=clock)
        r_sub = remote_adapter.submit_job(
            RawJobSubmission(
                node_id="node-1",
                local_username="alice_w1",
                qos="priority",
                walltime_limit_minutes=720,
                work_dir="/home/alice_w1/exp",
                command="python train.py",
                dependency="after:3001",
            )
        )
        assert r_sub.job_id == "6603"
        assert r_sub.dependency == "after:3001"
        assert any(
            "--hold" in a and "--dependency=after:3001" in a and "--qos=normal" in a
            for a in agent_calls
        )
        assert any(a[1:] == ["update", "JobId=6603", "QOS=priority"] for a in agent_calls)
        assert any(a[1:] == ["release", "6603"] for a in agent_calls)

        agent_calls.clear()
        remote_adapter.clear_job_dependency("node-1", "6603")
        assert any(a[1:] == ["update", "JobId=6603", "Dependency="] for a in agent_calls)

        remote_adapter.release_job("node-1", "6603")
        assert any(a[1:] == ["release", "6603"] for a in agent_calls)

        # Whitespace-only dependency on /slurm/scontrol-update must be rejected (400), not treated as ""
        r_ws = test_http.post(
            "/slurm/scontrol-update",
            json={"job_id": "6603", "dependency": "   "},
            headers=headers,
        )
        assert r_ws.status_code == 400

    # 5. Rollback cancel_job when release_job fails after hold+QOS promotion
    rel_calls: List[List[str]] = []

    def fail_release_handler(argv: Sequence[str], _stdin: Optional[str]) -> subprocess.CompletedProcess[str]:
        rel_calls.append(list(argv))
        cmd = Path(argv[0]).name
        if cmd == "sbatch":
            return _cp(argv, stdout="6604;lab-node-1\n")
        if cmd == "scontrol" and argv[1] == "release":
            return _cp(argv, returncode=1, stderr="slurm_release error")
        return _cp(argv, returncode=0)

    rel_adapter = Route2SlurmAdapter(
        local_cfg, runner=RecordingRunner(fail_release_handler), clock=clock
    )
    with pytest.raises(AdapterError, match="scontrol release failed"):
        rel_adapter.submit_job(
            RawJobSubmission(
                node_id="node-1",
                local_username="alice_w1",
                qos="priority",
                walltime_limit_minutes=720,
                work_dir="/home/alice_w1/exp",
                command="python train.py",
                dependency="after:3001",
            )
        )
    assert any(Path(a[0]).name == "scancel" and a[1] == "6604" for a in rel_calls)


def test_route2_sinfo_deduplicates_multi_partition_single_node() -> None:
    """Nodes belonging to multiple partitions (e.g. main + cpu) emit duplicate sinfo -N rows.

    When Slurm NodeName (e.g. 'ubuntu') differs from config node_id ('node-1'),
    deduplication by Slurm node name must resolve the single host instead of raising
    NodeUnreachableError.
    """
    cfg = _route2_config()

    def handler(argv: Sequence[str], _stdin: Optional[str]) -> subprocess.CompletedProcess[str]:
        cmd = Path(argv[0]).name
        if cmd == "sinfo":
            return _cp(
                argv,
                stdout=(
                    "ubuntu|idle|0/28/0/28|515292|gpu:rtx6000ada:3|none\n"
                    "ubuntu|idle|0/28/0/28|515292|gpu:rtx6000ada:3|none\n"
                ),
            )
        if cmd == "squeue":
            return _cp(argv, stdout="")
        if cmd == "scontrol":
            return _cp(argv, stdout="")
        return _cp(argv, stdout="")

    adapter = Route2SlurmAdapter(cfg, runner=RecordingRunner(handler))
    node = adapter.get_node("node-1")
    assert node.node_id == "node-1"
    assert node.slurm_node == "ubuntu"
    assert node.slurm_state == "idle"
    assert node.gpus_total == 3
    assert node.cpus_total == 28


def test_format_reservation_time_args_immediate_and_future() -> None:
    from labrack.node_agent import format_reservation_time_args

    now = datetime(2026, 12, 15, 2, 16, 0, tzinfo=timezone.utc)
    # Immediate (start <= now + 5s) uses StartTime=now + Duration=<minutes>
    assert format_reservation_time_args(
        now, now + timedelta(hours=168), now=now
    ) == ["StartTime=now", "Duration=10080"]
    assert format_reservation_time_args(
        now - timedelta(minutes=30), now + timedelta(hours=24), now=now
    ) == ["StartTime=now", "Duration=1470"]

    # Future reservation formats in host local timezone for scontrol
    future_start = now + timedelta(hours=2)
    future_end = future_start + timedelta(hours=4)
    assert format_reservation_time_args(future_start, future_end, now=now) == [
        f"StartTime={future_start.astimezone().strftime('%Y-%m-%dT%H:%M:%S')}",
        f"EndTime={future_end.astimezone().strftime('%Y-%m-%dT%H:%M:%S')}",
    ]


def test_slurm_local_timestamps_in_shanghai(monkeypatch):
    import time
    from labrack.adapters.slurm_route2 import _parse_slurm_datetime
    from labrack.services.fairshare import _format_wait_age
    from labrack.services.fleet import FleetService

    if not hasattr(time, "tzset"):
        pytest.skip("requires POSIX tzset")
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    time.tzset()
    try:
        now = datetime(2026, 12, 10, 4, 0, tzinfo=timezone.utc)
        adapter = Route2SlurmAdapter(_route2_config(), clock=lambda: now)
        node = _route2_config().get_node("node-1")
        reservation = adapter._parse_reservation_line(node, "ReservationName=active StartTime=2026-12-10T11:00:00 EndTime=2026-12-10T13:00:00 Users=alice Flags=IGNORE_JOBS TRES=gres/gpu=1")
        assert reservation.start_time == datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)
        assert reservation.end_time == datetime(2026, 12, 10, 5, 0, tzinfo=timezone.utc)
        assert reservation.start_time <= now < reservation.end_time
        assert FleetService._build_upcoming_reservations(None, [reservation], now) == []
        job = adapter._parse_squeue_line("node-1", "1001|alice|main|normal|RUNNING|None|2|4G|01:00:00|00:30:00|2026-12-10T11:00:00|2026-12-10T11:10:00|0|1000|(null)")
        assert job.submitted_at == datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)
        assert job.started_at == datetime(2026, 12, 10, 3, 10, tzinfo=timezone.utc)
        assert _format_wait_age(now, job.submitted_at) == "1h"
        detail = adapter._parse_scontrol_job_line_with_presence("node-1", "JobId=1001 UserId=alice(1001) Partition=main QOS=normal JobState=RUNNING SubmitTime=2026-12-10T11:00:00 StartTime=2026-12-10T11:10:00")
        assert detail[0].submitted_at == job.submitted_at
        assert detail[0].started_at == job.started_at
        assert _parse_slurm_datetime("2026-12-10T11:00:00+08:00") == job.submitted_at
        def sacct_runner(argv, _stdin):
            return _cp(argv, stdout="1001|alice|main|normal|COMPLETED|cpu=2,mem=4G,gres/gpu=1|4G|01:00:00|00:30:00|2026-12-10T11:00:00|2026-12-10T11:10:00|/tmp/work\n")

        completed = Route2SlurmAdapter(
            _route2_config(), runner=RecordingRunner(sacct_runner), clock=lambda: now
        ).list_completed_jobs("node-1", local_username="alice", limit=10)
        assert completed[0].submitted_at == job.submitted_at
        assert completed[0].started_at == job.started_at
    finally:
        monkeypatch.undo()
        time.tzset()


@pytest.mark.parametrize(
    "raw_state",
    [
        "maint",
        "idle+maint",
        "mixed+maint",
        "allocated+maint",
        "idle$",
        "mixed$",
        "allocated$",
        "IDLE+MAINTENANCE+RESERVED",
        "MIXED+MAINTENANCE+RESERVED",
        "ALLOCATED+MAINTENANCE+RESERVED",
    ],
)
def test_route2_sinfo_preserves_maintenance_state(raw_state):
    def handler(argv, _stdin):
        if Path(argv[0]).name == "sinfo":
            return _cp(argv, stdout=f"node-1|{raw_state}|0/44/0/44|409600|gpu:rtx4090:2|none\n")
        return _cp(argv, stdout="")

    adapter = Route2SlurmAdapter(_route2_config(), runner=RecordingRunner(handler))
    assert adapter.get_node("node-1").slurm_state == raw_state.lower()


def test_route2_maint_reservation_without_gpu_tres_parses_as_whole_node():
    config = _route2_config()
    node_cfg = config.get_node("node-3")
    assert node_cfg is not None and node_cfg.gpu_count == 4

    def handler(argv, _stdin):
        if Path(argv[0]).name == "scontrol" and argv[1:3] == ["show", "reservation"]:
            return _cp(
                argv,
                stdout=(
                    "ReservationName=maint-window "
                    "StartTime=2026-12-10T02:00:00 EndTime=2026-12-11T02:00:00 "
                    "Users=root Flags=MAINT,IGNORE_JOBS,SPEC_NODES TRES=cpu=48 "
                    "Comment=PlannedMaintenance\n"
                ),
            )
        return _cp(argv, stdout="")

    adapter = Route2SlurmAdapter(config, runner=RecordingRunner(handler))
    reservations = adapter.list_reservations("node-3")
    assert len(reservations) == 1
    res = reservations[0]
    assert res.whole_node is True
    assert res.gpu_count == node_cfg.gpu_count
    assert res.gpu_indices == list(range(node_cfg.gpu_count))

    # Explicit GPU TRES on a MAINT reservation still respects partial-GPU scope.
    partial = adapter._parse_reservation_line(
        node_cfg,
        "ReservationName=maint-gpu0 StartTime=2026-12-10T02:00:00 EndTime=2026-12-11T02:00:00 "
        "Users=root Flags=MAINT,IGNORE_JOBS TRES=gres/gpu=1(IDX:0)",
    )
    assert partial is not None
    assert partial.whole_node is False
    assert partial.gpu_count == 1
    assert partial.gpu_indices == [0]


@pytest.mark.parametrize("gpus", [1, 2])
@pytest.mark.parametrize("explicit", [False, True])
def test_pending_gpu_resources_follow_slurm_per_gpu_defaults(gpus, explicit):
    def handler(argv, _stdin):
        cmd = Path(argv[0]).name
        if cmd == "squeue":
            return _cp(argv, stdout="5001|bob|main|normal|PENDING|Resources|1|1930M|12:00:00|00:00|2026-12-10T03:50:00|N/A|0|1000|(null)\n")
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            explicit_fields = "NumCPUs=8 MinCPUsNode=8 TresPerTask=cpu:8 MinMemoryNode=16G" if explicit else "NumCPUs=1 MinMemoryNode=0"
            return _cp(argv, stdout=(
                f"JobId=5001 UserId=bob(1002) Partition=main QOS=normal JobState=PENDING Reason=Resources "
                f"{explicit_fields} ReqTRES=cpu=1,mem=1930M,gres/gpu={gpus} AllocTRES=(null) "
                f"CpusPerTres=gpu:24 MemPerTres=gpu:46321 TresPerJob=gres/gpu:{gpus} "
                "SubmitTime=2026-12-10T03:50:00 StartTime=N/A TimeLimit=12:00:00 RunTime=00:00:00\n"
            ))
        return _cp(argv)
    adapter = Route2SlurmAdapter(_route2_config(), runner=RecordingRunner(handler), clock=MutableClock())
    job = adapter.list_jobs("node-3")[0]
    assert job.gpu_count == gpus
    assert job.cpus == (8 if explicit else 24 * gpus)
    assert job.mem_gb == pytest.approx(16 if explicit else 46321 * gpus / 1024, abs=0.002)


def test_running_gpu_resources_ignore_pending_per_gpu_defaults():
    adapter = Route2SlurmAdapter(_route2_config(), clock=MutableClock())
    result = adapter._parse_scontrol_job_line_with_presence(
        "node-3", "JobId=5001 UserId=bob(1002) Partition=main JobState=RUNNING "
        "NumCPUs=8 AllocTRES=cpu=8,mem=16G,gres/gpu=1 "
        "CpusPerTres=gpu:24 MemPerTres=gpu:46321"
    )
    job, _ = result
    assert (job.cpus, job.mem_gb) == (8, 16)


@pytest.mark.parametrize(
    "overrides, expected",
    [
        ("TresPerTask=cpu:1", (1, 32)),
        ("MinCPUsNode=6", (6, 32)),
        ("MinMemoryNode=8G", (48, 8)),
        ("AllocTRES=cpu=1,mem=4G,gres/gpu=2", (1, 4)),
    ],
)
def test_pending_gpu_overrides_are_independent(overrides, expected):
    adapter = Route2SlurmAdapter(_route2_config(), clock=MutableClock())
    job, _ = adapter._parse_scontrol_job_line_with_presence(
        "node-3", "JobId=5001 UserId=bob(1002) Partition=main JobState=PENDING "
        "NumCPUs=1 ReqTRES=cpu=1,mem=1930M,gres/gpu=2 "
        f"CpusPerTres=gpu:24 MemPerTres=gpu:16G {overrides}"
    )
    assert (job.cpus, job.mem_gb) == expected
    assert job.enforced_limit is None
