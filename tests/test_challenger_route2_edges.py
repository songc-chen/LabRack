"""Gate 2 challenger edge-case, injection, parser, /proc race, ACL, and SQLite concurrency tests."""

from __future__ import annotations

import concurrent.futures
import os
import shlex
import shutil
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

import pytest
from fastapi.testclient import TestClient

from labrack.adapters.ports import AdapterError
from labrack.adapters.slurm_route2 import Route2SlurmAdapter
from labrack.adapters.telemetry_pynvml import (
    PynvmlTelemetryAdapter,
    is_slurm_managed_cgroup,
)
from labrack.config import HelperConfig, load_config
from labrack.models import RawJobSubmission, RawSlurmReservation
from labrack.node_agent import create_node_agent_app
from labrack.store import OperationalStore
from labrack.translator import translate_job_state

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
SCRIPTS_DIR = REPO_ROOT / "scripts"
NOW = datetime(2026, 12, 10, 4, 0, 0, tzinfo=timezone.utc)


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


def _base_config(*, with_agent_urls: bool = False) -> HelperConfig:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    if not with_agent_urls:
        return cfg
    nodes = [
        node.model_copy(
            update={
                "agent_url": "http://testserver",
                "agent_token_env": f"TEST_CHALLENGER_TOKEN_{idx}",
            }
        )
        for idx, node in enumerate(cfg.nodes, start=1)
    ]
    return cfg.model_copy(
        update={
            "nodes": nodes,
            "helper_hmac_secret_env": "TEST_CHALLENGER_HMAC",
        }
    )


def _can_run_bash() -> bool:
    if os.name != "nt":
        return shutil.which("bash") is not None
    if shutil.which("wsl") is None:
        return False
    probe = subprocess.run(
        ["wsl", "bash", "-lc", "command -v bash"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    return probe.returncode == 0


def _to_bash_path(path: Path) -> str:
    if os.name != "nt":
        return str(path)
    resolved = path.resolve()
    drive = resolved.drive.rstrip(":").lower()
    if drive:
        tail = resolved.as_posix().split(":", 1)[1].lstrip("/")
        return f"/mnt/{drive}/{tail}"
    return resolved.as_posix()


def _run_acl_script(
    script_path: Path,
    *,
    env: Dict[str, str],
    squeue_stdout: str = "",
    squeue_exit: int = 0,
    scontrol_by_jid: Optional[Dict[str, str]] = None,
    include_squeue_in_path: bool = True,
    gpu_minors: tuple[int, ...] = (0, 1, 2, 3),
) -> tuple[subprocess.CompletedProcess[str], List[str]]:
    bash_script_path = _to_bash_path(script_path)
    scontrol_cases = "\n".join(
        f'  {shlex.quote(jid)}) printf "%s\\n" {shlex.quote(info)} ;;'
        for jid, info in (scontrol_by_jid or {}).items()
    )
    env_exports = "\n".join(f"export {k}={shlex.quote(v)}" for k, v in env.items())

    squeue_stub = ""
    if include_squeue_in_path:
        squeue_stub = f"""
cat <<'EOF' > "$WORK_TMP/bin/squeue"
#!/usr/bin/env bash
printf '%s' {shlex.quote(squeue_stdout)}
exit {squeue_exit}
EOF
chmod +x "$WORK_TMP/bin/squeue"
"""

    mapping = " ".join(str(n) for n in gpu_minors)
    harness = f"""
set -euo pipefail
WORK_TMP="$(mktemp -d /tmp/labgpu_chal.XXXXXX)"
trap 'rm -rf "$WORK_TMP"' EXIT
mkdir -p "$WORK_TMP/bin" "$WORK_TMP/dev"
touch "$WORK_TMP/setfacl.log"
mkdir -p "$WORK_TMP/proc"
minors=({mapping})
for i in "${{!minors[@]}}"; do
    bus=$(printf '0000:%02x:00.0' "$i")
    mkdir -p "$WORK_TMP/proc/$bus"
    printf 'Device Minor: %s\n' "${{minors[$i]}}" > "$WORK_TMP/proc/$bus/information"
done
cat <<'EOF' > "$WORK_TMP/bin/nvidia-smi"
#!/usr/bin/env bash
for i in 0 1 2 3; do printf '%s, 00000000:%02x:00.0\n' "$i" "$i"; done
EOF
chmod +x "$WORK_TMP/bin/nvidia-smi"
export LABRACK_GPU_MAP_COMMAND="$WORK_TMP/bin/nvidia-smi"
export LABRACK_PROC_GPU_DIR="$WORK_TMP/proc"
for i in 0 1 2 3; do
    touch "$WORK_TMP/dev/nvidia$i"
done

cat <<'EOF' > "$WORK_TMP/bin/setfacl"
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$LABGPU_TEST_LOG"
EOF
chmod +x "$WORK_TMP/bin/setfacl"

{squeue_stub}

cat <<'EOF' > "$WORK_TMP/bin/scontrol"
#!/usr/bin/env bash
jid="${{@: -1}}"
case "$jid" in
{scontrol_cases}
  *) exit 1 ;;
esac
EOF
chmod +x "$WORK_TMP/bin/scontrol"

export LABGPU_DEV_DIR="$WORK_TMP/dev"
export LABGPU_TEST_LOG="$WORK_TMP/setfacl.log"
export PATH="$WORK_TMP/bin:/usr/bin:/bin"
{env_exports}

set +e
bash {shlex.quote(bash_script_path)}
rc=$?
set -e
printf '__LOG_START__\\n'
cat "$WORK_TMP/setfacl.log"
exit "$rc"
"""
    cmd = ["bash", "-s"] if os.name != "nt" else ["wsl", "bash", "-s"]
    proc = subprocess.run(
        cmd,
        input=harness.replace("\r\n", "\n").encode("utf-8"),
        capture_output=True,
        check=False,
        timeout=20.0,
    )
    stdout_all = proc.stdout.decode("utf-8", errors="replace")
    stderr_all = proc.stderr.decode("utf-8", errors="replace")
    stdout, _, log_part = stdout_all.partition("__LOG_START__\n")
    log_lines = [ln.strip() for ln in log_part.splitlines() if ln.strip()]
    return (
        subprocess.CompletedProcess(
            args=proc.args,
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr_all,
        ),
        log_lines,
    )


requires_bash = pytest.mark.skipif(
    not _can_run_bash(),
    reason="bash (or wsl bash on Windows) is required to run Prolog/Epilog tests",
)


# ---------------------------------------------------------------------------
# 1. Route2SlurmAdapter & node_agent.py parser and injection probes
# ---------------------------------------------------------------------------


def test_route2_parses_gres_idx_range_unknown_starttime_and_parenthesized_reasons() -> None:
    cfg = _base_config()

    def handler(_node_id: str, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        cmd = Path(argv[0]).name
        if cmd == "sinfo":
            return _cp(argv, stdout="node-1|mixed|22/22/0/44|409600|gpu:rtx_4090:2|(null)\n")
        if cmd == "squeue":
            return _cp(
                argv,
                stdout=(
                    "101|alice_w1|main|normal|RUNNING|None|22|200G|12:00:00|01:00:00|2026-12-10T03:00:00|2026-12-10T03:01:00|0|1000|(null)\n"
                    "102|bob|main|normal|PENDING|(Priority)|22|200G|12:00:00|00:00|2026-12-10T03:50:00|Unknown|0|900|N/A\n"
                ),
            )
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(
                argv,
                stdout=(
                    "JobId=101 UserId=alice_w1(1001) Partition=main QOS=normal JobState=RUNNING "
                    "Reason=None NumCPUs=22 TRES=cpu=22,mem=200G,gres/gpu=2 "
                    "GRES=gpu:rtx_4090:2(IDX:0-1) SubmitTime=2026-12-10T03:00:00 "
                    "StartTime=2026-12-10T03:01:00 TimeLimit=12:00:00 RunTime=01:00:00\n"
                    "JobId=102 UserId=bob(1002) Partition=main QOS=normal JobState=PENDING "
                    "Reason=(Priority) NumCPUs=22 ReqTRES=cpu=22,mem=200G,gres/gpu=1 "
                    "SubmitTime=2026-12-10T03:50:00 StartTime=Unknown TimeLimit=12:00:00 RunTime=00:00:00\n"
                ),
            )
        return _cp(argv)

    adapter = Route2SlurmAdapter(cfg, runner=handler, clock=lambda: NOW)
    jobs = {j.job_id: j for j in adapter.list_jobs("node-1")}
    assert jobs["101"].gpu_count == 2
    assert jobs["101"].allocated_gpu_indices == [0, 1]
    assert jobs["102"].raw_reason == "Priority"
    assert jobs["102"].estimated_start_at is None


def test_route2_parses_tres_per_job_and_tres_per_node_when_reqtres_lacks_gpu() -> None:
    """Slurm 21.08/23.11 pending jobs can report TresPerJob=gres/gpu:2 without gres/gpu in ReqTRES."""
    cfg = _base_config()

    def handler(_node_id: str, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        cmd = Path(argv[0]).name
        if cmd == "squeue":
            return _cp(
                argv,
                stdout="4001|bob|main|normal|PENDING|Resources|60|116G|12:00:00|00:00|2026-12-10T03:50:00|N/A|0|1000|(null)\n",
            )
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(
                argv,
                stdout=(
                    "JobId=4001 UserId=bob(1002) Partition=main QOS=normal JobState=PENDING "
                    "Reason=Resources NumCPUs=60 MinMemoryNode=116G "
                    "ReqTRES=cpu=60,mem=116G,node=1,billing=60 TresPerJob=gres/gpu:2 "
                    "SubmitTime=2026-12-10T03:50:00 StartTime=N/A TimeLimit=12:00:00 RunTime=00:00:00\n"
                ),
            )
        return _cp(argv)

    adapter = Route2SlurmAdapter(cfg, runner=handler, clock=lambda: NOW)
    job = adapter.get_job("node-3", "4001")
    assert job is not None
    assert job.gpu_count == 2
    listed = adapter.list_jobs("node-3")
    assert listed[0].gpu_count == 2


def test_translator_recognizes_req_node_not_avail_with_unavailable_nodes_suffix() -> None:
    expl = translate_job_state("PENDING", "ReqNodeNotAvail, UnavailableNodes:node-3")
    assert "unavailable" in expl.headline.lower()
    assert expl.raw_reason == "ReqNodeNotAvail"


def test_route2_partial_reservation_without_idx_respects_running_job_gpu_index() -> None:
    """An earlier idle reservation without IDX: must not steal the GPU index actively held by a running reservation job."""
    cfg = _base_config()

    def handler(_node_id: str, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        cmd = Path(argv[0]).name
        if cmd == "scontrol" and argv[1:3] == ["show", "reservation"]:
            return _cp(
                argv,
                stdout=(
                    "ReservationName=res-idle-earlier StartTime=2026-12-10T02:00:00 "
                    "EndTime=2026-12-11T02:00:00 Users=alice Flags=IGNORE_JOBS TRES=gres/gpu=1\n"
                    "ReservationName=res-running-later StartTime=2026-12-10T03:00:00 "
                    "EndTime=2026-12-11T03:00:00 Users=bob Flags=IGNORE_JOBS TRES=gres/gpu=1\n"
                ),
            )
        if cmd == "squeue":
            return _cp(
                argv,
                stdout="4001|bob|main|normal|RUNNING|None|30|58G|12:00:00|00:30:00|2026-12-10T03:00:00|2026-12-10T03:01:00|0|1000|res-running-later\n",
            )
        if cmd == "scontrol" and argv[1:3] == ["show", "job"]:
            return _cp(
                argv,
                stdout=(
                    "JobId=4001 UserId=bob(1002) Partition=main QOS=normal JobState=RUNNING Reason=None "
                    "NumCPUs=30 AllocTRES=cpu=30,mem=58G,gres/gpu=1 GRES_IDX=gpu:rtx6000d:1(IDX:0) "
                    "ReservationName=res-running-later TimeLimit=12:00:00 RunTime=00:30:00 "
                    "SubmitTime=2026-12-10T03:00:00 StartTime=2026-12-10T03:01:00\n"
                ),
            )
        return _cp(argv)

    adapter = Route2SlurmAdapter(cfg, runner=handler, clock=lambda: NOW)
    by_name = {r.reservation_name: r for r in adapter.list_reservations("node-3")}
    assert by_name["res-running-later"].gpu_indices == [0]
    assert by_name["res-idle-earlier"].gpu_indices == [1]


def test_node_agent_and_route2_reject_injections_relative_paths_and_low_uids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _base_config(with_agent_urls=True)
    monkeypatch.setenv("TEST_CHALLENGER_HMAC", "hmac-secret")
    monkeypatch.setenv("TEST_CHALLENGER_TOKEN_1", "tok-1")

    captured: List[List[str]] = []

    def runner(argv: Sequence[str], _stdin: Optional[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        captured.append(list(argv))
        return _cp(argv, stdout="9001;node-1\n")

    app = create_node_agent_app(
        config=cfg,
        node_id="node-1",
        runner=runner,
        username_to_uid=lambda u: {"alice_w1": 1001, "sys": 999, "root": 0}[u],
    )
    headers = {"Authorization": "Bearer tok-1"}

    with TestClient(app) as client:
        # uid < 1000 and root rejected
        for uname in ("root", "sys"):
            resp = client.post(
                "/slurm/sbatch",
                headers=headers,
                json=RawJobSubmission(
                    node_id="node-1",
                    local_username=uname,
                    work_dir="/home/alice_w1",
                    command="echo hi",
                ).model_dump(mode="json"),
            )
            assert resp.status_code in (400, 403)

        # Injection in job_id, reservation_name, relative paths
        assert client.post("/slurm/scancel", headers=headers, json={"job_id": "101; rm -rf /"}).status_code == 400
        assert client.post("/slurm/scancel", headers=headers, json={"job_id": "$(id)"}).status_code == 400
        assert client.post("/slurm/reservation/delete", headers=headers, json={"reservation_name": "res\nrm"}).status_code == 400
        assert (
            client.post(
                "/slurm/validate-path",
                headers=headers,
                json={"local_username": "alice_w1", "path": "../etc/passwd"},
            ).status_code
            == 400
        )

        # Newlines in reason flattened to single line
        r_drain = client.post(
            "/slurm/node/drain",
            headers=headers,
            json={"reason": "line1\nState=RESUME"},
        )
        assert r_drain.status_code == 200
        assert "Reason=line1 State=RESUME" in captured[-1]


def test_node_agent_and_route2_reject_null_bytes_cleanly_without_500_or_raw_valueerror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _base_config(with_agent_urls=True)
    monkeypatch.setenv("TEST_CHALLENGER_HMAC", "hmac-secret")
    monkeypatch.setenv("TEST_CHALLENGER_TOKEN_1", "tok-1")

    app = create_node_agent_app(
        config=cfg,
        node_id="node-1",
        username_to_uid=lambda u: {"alice_w1": 1001}[u],
    )
    headers = {"Authorization": "Bearer tok-1"}

    with TestClient(app, raise_server_exceptions=False) as client:
        r_null_cmd = client.post(
            "/slurm/sbatch",
            headers=headers,
            json=RawJobSubmission(
                node_id="node-1",
                local_username="alice_w1",
                work_dir="/home/alice_w1",
                command="echo hi\x00evil",
            ).model_dump(mode="json"),
        )
        assert r_null_cmd.status_code == 400

        r_null_res = client.post(
            "/slurm/reservation/create",
            headers=headers,
            json={
                "reservation_name": "sprint-1",
                "local_usernames": ["alice_w1"],
                "gpu_count": 1,
                "whole_node": False,
                "start_time": NOW.isoformat(),
                "end_time": (NOW + timedelta(hours=1)).isoformat(),
                "reason": "sprint\x00bad",
            },
        )
        assert r_null_res.status_code == 400

    local_adapter = Route2SlurmAdapter(
        _base_config(), runner=lambda _n, argv, _t: _cp(argv), clock=lambda: NOW
    )
    with pytest.raises(AdapterError):
        local_adapter.create_reservation(
            RawSlurmReservation(
                reservation_name="sprint-1",
                node_id="node-1",
                local_usernames=["alice_w1"],
                gpu_count=1,
                start_time=NOW,
                end_time=NOW + timedelta(hours=1),
                reason="sprint\x00bad",
            )
        )


# ---------------------------------------------------------------------------
# 2. PynvmlTelemetryAdapter /proc race, cgroup v1/v2, multi-GPU & passwd KeyError
# ---------------------------------------------------------------------------


def test_pynvml_proc_races_cgroup_formats_and_multi_gpu_shared_pid() -> None:
    cfg = _base_config()

    assert is_slurm_managed_cgroup("11:memory:/slurm/uid_1001/job_1001/step_0\n") is True
    assert is_slurm_managed_cgroup("6:devices:/slurm/uid_1001/job_1001\n") is True
    assert is_slurm_managed_cgroup("0::/system.slice/slurmstepd.scope/job_2002/step_extern\n") is True
    assert is_slurm_managed_cgroup("0::/user.slice/user-1001.slice/session-1.scope\n") is False
    assert is_slurm_managed_cgroup("0::/user.slice/user-1001.slice/app.slice/job_999.scope\n") is False

    class MultiGpuNvml:
        NVML_TEMPERATURE_GPU = 0

        def nvmlInit(self) -> None:
            pass

        def nvmlDeviceGetCount(self) -> int:
            return 2

        def nvmlDeviceGetHandleByIndex(self, idx: int) -> int:
            return idx

        def nvmlDeviceGetName(self, _idx: int) -> str:
            return "RTX 4090"

        def nvmlDeviceGetUtilizationRates(self, _idx: int) -> Any:
            return SimpleNamespace(gpu=40.0, memory=20.0)

        def nvmlDeviceGetMemoryInfo(self, _idx: int) -> Any:
            return SimpleNamespace(used=4 * 1024**3, total=24 * 1024**3)

        def nvmlDeviceGetPowerUsage(self, _idx: int) -> int:
            return 200_000

        def nvmlDeviceGetEnforcedPowerLimit(self, _idx: int) -> int:
            return 450_000

        def nvmlDeviceGetTemperature(self, _idx: int, _sensor: int) -> int:
            return 60

        def nvmlDeviceGetComputeRunningProcesses(self, _idx: int) -> List[Any]:
            # 1001 vanishes before cgroup, 1002 vanishes before status, 1003 spans both GPUs
            return [SimpleNamespace(pid=1001), SimpleNamespace(pid=1002), SimpleNamespace(pid=1003)]

        def nvmlDeviceGetGraphicsRunningProcesses(self, _idx: int) -> List[Any]:
            return [SimpleNamespace(pid=1003)]

    def proc_reader(rel: str) -> str:
        if rel == "1001/cgroup":
            raise FileNotFoundError(rel)
        if rel == "1002/cgroup":
            return "0::/user.slice/user-1002.slice/session-1.scope\n"
        if rel == "1002/status":
            raise ProcessLookupError(rel)
        if rel == "1003/cgroup":
            return "0::/user.slice/user-1003.slice/session-2.scope\n"
        if rel == "1003/status":
            return "Uid:\t1003\t1003\t1003\t1003\n"
        if rel == "stat":
            return "cpu  100 0 50 850 0 0 0 0 0 0\n"
        if rel == "meminfo":
            return "MemTotal: 1048576 kB\nMemAvailable: 524288 kB\n"
        raise FileNotFoundError(rel)

    adapter = PynvmlTelemetryAdapter(
        cfg,
        nvml=MultiGpuNvml(),
        proc_reader=proc_reader,
        passwd_lookup=lambda uid: {1003: "carol"}[uid],
        clock=lambda: NOW,
    )
    snap = adapter.get_node_telemetry("node-1")
    assert len(snap.gpus) == 2
    for gpu in snap.gpus:
        assert gpu.active_pids == [1001, 1002, 1003]
        assert gpu.unmanaged_pids == [1002, 1003]
        assert gpu.unmanaged_pid_owners == {1003: "carol"}


def test_pynvml_unmapped_uid_in_custom_passwd_lookup_does_not_crash_telemetry() -> None:
    """If an unmanaged GPU process UID has no /etc/passwd entry (KeyError), fallback cleanly to str(uid)."""
    cfg = _base_config()

    class SingleGpuNvml:
        NVML_TEMPERATURE_GPU = 0

        def nvmlInit(self) -> None:
            pass

        def nvmlDeviceGetCount(self) -> int:
            return 1

        def nvmlDeviceGetHandleByIndex(self, idx: int) -> int:
            return idx

        def nvmlDeviceGetName(self, _idx: int) -> str:
            return "RTX 4090"

        def nvmlDeviceGetUtilizationRates(self, _idx: int) -> Any:
            return SimpleNamespace(gpu=40.0, memory=20.0)

        def nvmlDeviceGetMemoryInfo(self, _idx: int) -> Any:
            return SimpleNamespace(used=4 * 1024**3, total=24 * 1024**3)

        def nvmlDeviceGetPowerUsage(self, _idx: int) -> int:
            return 200_000

        def nvmlDeviceGetEnforcedPowerLimit(self, _idx: int) -> int:
            return 450_000

        def nvmlDeviceGetTemperature(self, _idx: int, _sensor: int) -> int:
            return 60

        def nvmlDeviceGetComputeRunningProcesses(self, _idx: int) -> List[Any]:
            return [SimpleNamespace(pid=9999)]

        def nvmlDeviceGetGraphicsRunningProcesses(self, _idx: int) -> List[Any]:
            return []

    proc_files = {
        "9999/cgroup": "0::/user.slice/user-1099.slice/session-1.scope\n",
        "9999/status": "Uid:\t1099\t1099\t1099\t1099\n",
        "stat": "cpu  100 0 50 850 0 0 0 0 0 0\n",
        "meminfo": "MemTotal: 1048576 kB\nMemAvailable: 524288 kB\n",
    }
    adapter = PynvmlTelemetryAdapter(
        cfg,
        nvml=SingleGpuNvml(),
        proc_reader=lambda rel: proc_files[rel],
        passwd_lookup=lambda uid: {1001: "alice_w1"}[uid],
        clock=lambda: NOW,
    )
    snap = adapter.get_node_telemetry("node-1")
    assert snap.gpus[0].unmanaged_pids == [9999]
    assert snap.gpus[0].unmanaged_pid_owners == {9999: "1099"}


# ---------------------------------------------------------------------------
# 3. Prolog / Epilog GPU ACL probes (ranges, array jobs, missing squeue)
# ---------------------------------------------------------------------------


@requires_bash
def test_prolog_and_epilog_support_gpu_index_ranges_like_0_comma_2_dash_3() -> None:
    prolog = SCRIPTS_DIR / "slurm" / "prolog_gpu_acl.sh"
    epilog = SCRIPTS_DIR / "slurm" / "epilog_gpu_acl.sh"

    proc_p, logs_p = _run_acl_script(
        prolog,
        env={"SLURM_JOB_USER": "alice", "SLURM_JOB_GPUS": "0,2-3"},
    )
    assert proc_p.returncode == 0, proc_p.stderr
    assert len(logs_p) == 3
    assert logs_p[0].endswith("/dev/nvidia0")
    assert logs_p[1].endswith("/dev/nvidia2")
    assert logs_p[2].endswith("/dev/nvidia3")

    proc_e, logs_e = _run_acl_script(
        epilog,
        env={"SLURM_JOB_USER": "alice", "SLURM_JOB_ID": "101", "SLURM_JOB_GPUS": "0-1"},
        include_squeue_in_path=False,
    )
    assert proc_e.returncode == 0, proc_e.stderr
    assert len(logs_e) == 2
    assert logs_e[0].endswith("/dev/nvidia0")
    assert logs_e[1].endswith("/dev/nvidia1")


@requires_bash
def test_epilog_preserves_acl_held_by_concurrent_slurm_array_job() -> None:
    epilog = SCRIPTS_DIR / "slurm" / "epilog_gpu_acl.sh"
    proc, logs = _run_acl_script(
        epilog,
        env={"SLURM_JOB_USER": "alice", "SLURM_JOB_ID": "101", "SLURM_JOB_GPUS": "0,2"},
        squeue_stdout="101\n102_1\n",
        scontrol_by_jid={
            "102_1": "JobId=102_1 UserId=alice(1001) JobState=RUNNING GRES_IDX=gpu:rtx6000d:1(IDX:0)",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert len(logs) == 1
    assert logs[0].startswith("-x u:alice ") and logs[0].endswith("/dev/nvidia2")


# ---------------------------------------------------------------------------
# 4. OperationalStore concurrent SQLite WAL & :memory: probes
# ---------------------------------------------------------------------------


def test_operational_store_concurrent_shared_wal_memory_and_atomic_races(
    tmp_path: Path,
) -> None:
    for db_target in (None, str(tmp_path / "shared_wal.db")):
        store = OperationalStore(db_target, clock=lambda: NOW)
        store.create_pairing_code(
            code_hash="pair-race",
            user_id="alice",
            node_id="node-1",
            local_username="alice_w1",
            created_at=NOW,
            expires_at=NOW + timedelta(minutes=5),
        )

        def rw_worker(tid: int) -> None:
            for idx in range(25):
                store.create_auth_token(
                    token_id=f"tok-{tid}-{idx}",
                    token_hash=f"hash-{tid}-{idx}",
                    user_id="alice",
                    kind="bearer",
                    scope="agent",
                    label="probe",
                    created_at=NOW,
                )
                store.get_auth_token_by_hash(f"hash-{tid}-{idx}")
                store.append_audit_log(
                    audit_id=f"aud-{tid}-{idx}",
                    actor_user_id="alice",
                    action="probe",
                    node_id="node-1",
                    target_id=f"{idx}",
                )
                store.list_audit_log(limit=10)

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(rw_worker, range(8)))
            pair_wins = [
                r
                for r in pool.map(
                    lambda _: store.consume_pairing_code("pair-race", now=NOW), range(16)
                )
                if r is not None
            ]
            nonce_wins = [
                r
                for r in pool.map(
                    lambda _: store.record_assertion_nonce(
                        node_id="node-1",
                        nonce="nonce-race",
                        expires_at=NOW + timedelta(minutes=1),
                        now=NOW,
                    ),
                    range(16),
                )
                if r
            ]
            slice_wins = [
                r
                for r in pool.map(
                    lambda _: store.record_fairshare_slice(
                        slice_minute=NOW, node_id="node-1", job_id="101", now=NOW
                    ),
                    range(16),
                )
                if r
            ]

        assert len(pair_wins) == 1
        assert len(nonce_wins) == 1
        assert len(slice_wins) == 1
        assert len(store.list_auth_tokens("alice")) == 200
        store.close()


def test_operational_store_concurrent_wal_initialization_does_not_fail_with_db_locked(
    tmp_path: Path,
) -> None:
    """Multiple processes/threads opening a fresh WAL OperationalStore concurrently must not raise database is locked."""
    db_path = str(tmp_path / "concurrent_init_wal.db")
    stores: List[OperationalStore] = []
    lock = threading.Lock()
    barrier = threading.Barrier(10)

    def init_worker(tid: int) -> None:
        barrier.wait()
        st = OperationalStore(db_path, clock=lambda: NOW)
        with lock:
            stores.append(st)
        st.append_audit_log(
            audit_id=f"init-{tid}",
            actor_user_id="alice",
            action="init",
            node_id="node-1",
            target_id=f"{tid}",
        )

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(init_worker, range(10)))
    finally:
        for st in stores:
            st.close()
