"""Deployment script, Prolog/Epilog ACL, udev/systemd/Slurm config, and doc tests (#11)."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Dict, Optional

import pytest
import yaml

from labrack.config import load_config

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
CONFIG_DIR = REPO_ROOT / "config"
DOCS_DIR = REPO_ROOT / "docs"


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


def _run_bash(script_body: str, *, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    cmd = ["bash", "-s"] if os.name != "nt" else ["wsl", "bash", "-s"]
    proc = subprocess.run(
        cmd,
        input=script_body.replace("\r\n", "\n").encode("utf-8"),
        capture_output=True,
        check=False,
        timeout=timeout,
    )
    return subprocess.CompletedProcess(
        args=proc.args,
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


def _run_acl_script(
    script_path: Path,
    *,
    env: Dict[str, str],
    squeue_stdout: str = "",
    squeue_exit: int = 0,
    scontrol_by_jid: Optional[Dict[str, str]] = None,
    include_squeue_in_path: bool = True,
    include_ctrl_devs: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Execute prolog_gpu_acl.sh or epilog_gpu_acl.sh in an isolated temp harness."""
    bash_script_path = _to_bash_path(script_path)
    scontrol_cases = []
    for jid, info in (scontrol_by_jid or {}).items():
        scontrol_cases.append(
            f'  {shlex.quote(jid)}) printf "%s\\n" {shlex.quote(info)} ;;'
        )
    scontrol_case_block = "\n".join(scontrol_cases)

    env_exports = "\n".join(
        f"export {k}={shlex.quote(v)}" for k, v in env.items()
    )

    squeue_stub = ""
    if include_squeue_in_path:
        squeue_stub = f"""
cat <<'EOF' > "$TMP/bin/squeue"
#!/usr/bin/env bash
printf '%s' {shlex.quote(squeue_stdout)}
exit {squeue_exit}
EOF
chmod +x "$TMP/bin/squeue"
"""

    harness = f"""
set -euo pipefail
WORK_TMP="$(mktemp -d /tmp/labgpu_test.XXXXXX)"
trap 'rm -rf "$WORK_TMP"' EXIT
mkdir -p "$WORK_TMP/bin" "$WORK_TMP/dev"
touch "$WORK_TMP/setfacl.log"
for i in 0 1 2 3; do
    touch "$WORK_TMP/dev/nvidia$i"
done
{("touch \"$WORK_TMP/dev/nvidiactl\" \"$WORK_TMP/dev/nvidia-uvm\" \"$WORK_TMP/dev/nvidia-uvm-tools\" \"$WORK_TMP/dev/nvidia-modeset\"" if include_ctrl_devs else "")}

cat <<'EOF' > "$WORK_TMP/bin/setfacl"
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$LABGPU_TEST_LOG"
EOF
chmod +x "$WORK_TMP/bin/setfacl"

{squeue_stub.replace("$TMP/", "$WORK_TMP/")}

cat <<'EOF' > "$WORK_TMP/bin/scontrol"
#!/usr/bin/env bash
jid="${{@: -1}}"
case "$jid" in
{scontrol_case_block}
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
    proc = _run_bash(harness)
    stdout, _, log_part = proc.stdout.partition("__LOG_START__\n")
    log_lines = [ln.strip() for ln in log_part.splitlines() if ln.strip()]
    cleaned_proc = subprocess.CompletedProcess(
        args=proc.args,
        returncode=proc.returncode,
        stdout=stdout,
        stderr=proc.stderr,
    )
    return cleaned_proc, log_lines


requires_bash = pytest.mark.skipif(
    not _can_run_bash(),
    reason="bash (or wsl bash on Windows) is required to execute shell deployment tests",
)


# ---------------------------------------------------------------------------
# 1. setup_pilot_node.sh --dry-run execution
# ---------------------------------------------------------------------------


@requires_bash
def test_setup_pilot_node_dry_run_rtx6000d_4gpu() -> None:
    setup_path = _to_bash_path(SCRIPTS_DIR / "setup_pilot_node.sh")
    proc = _run_bash(
        f"bash {shlex.quote(setup_path)} --dry-run --gpu-count 4 --gpu-type rtx6000d"
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout

    # 4th long QOS + dev/normal/priority QOS + cpu_pool Partition QOS plan
    assert "long (Prio=1000, 7d" in out
    assert "dev (Prio=2000" in out
    assert "normal (Prio=1000" in out
    assert "priority (Prio=5000" in out
    assert "cpu_pool (Partition QOS on 'cpu'" in out
    assert "Flags=DenyOnLimit" in out

    # Slurm 23.11 native defaults & asymmetric cpu partition
    assert "EnforcePartLimits=ALL" in out
    assert "PriorityWeightFairshare=0" in out
    assert "PriorityWeightFairshare=1000" not in out
    assert "DefMemPerCPU=" in out
    assert "DefMemPerNode=" not in out
    assert "DefCpuPerGPU=" in out
    assert "DefMemPerGPU=" in out
    assert "PartitionName=main" in out
    assert "PartitionName=cpu" in out
    assert "MaxTime=1-00:00:00" in out
    assert "QOS=cpu_pool" in out
    assert "MaxCPUsPerNode=" in out
    assert "GrpTRES=cpu=" in out

    # cgroup job accounting & swap isolation (Tickets 03 & 04)
    assert "JobAcctGatherType=jobacct_gather/cgroup" in out
    assert "JobAcctGatherFrequency=task=10" in out
    assert "ConstrainSwapSpace=yes" in out
    assert "AllowedSwapSpace=0" in out
    assert "ConstrainSwapSpace=no" not in out

    # Prolog / Epilog hooks
    assert "Prolog=/etc/slurm/prolog_gpu_acl.sh" in out
    assert "Epilog=/etc/slurm/epilog_gpu_acl.sh" in out

    # AdminLevel=Operator for labhelper
    assert "AdminLevel=Operator" in out

    # Proactive GPU 0660 udev, NVIDIA modprobe persistence, CLI symlinks & 4-GPU GRES
    assert 'MODE="0660"' in out
    assert 'GROUP="gpu-monitor"' in out
    assert "/etc/modprobe.d/nvidia-labrack.conf" in out
    assert "options nvidia NVreg_DeviceFileGID=" in out
    assert "NVreg_DeviceFileMode=0660" in out
    assert "/usr/local/bin/labrack" in out
    assert "/usr/local/bin/lab" in out
    assert "Gres=gpu:rtx6000d:4" in out
    assert "File=/dev/nvidia[0-3]" in out

    # systemd user-.slice SSH headroom cap
    assert "/etc/systemd/system/user-.slice.d/lab-headroom.conf" in out
    assert "CPUQuota=" in out
    assert ("MemoryMax=" in out) or ("MemoryLimit=" in out)
    assert "Dry-run complete." in out


@requires_bash
def test_setup_pilot_node_rejects_invalid_arguments() -> None:
    setup_path = _to_bash_path(SCRIPTS_DIR / "setup_pilot_node.sh")
    bad_count = _run_bash(f"bash {shlex.quote(setup_path)} --dry-run --gpu-count 0")
    assert bad_count.returncode != 0

    bad_flag = _run_bash(f"bash {shlex.quote(setup_path)} --unknown-flag")
    assert bad_flag.returncode != 0


# ---------------------------------------------------------------------------
# 2. prolog_gpu_acl.sh & epilog_gpu_acl.sh behavioral tests
# ---------------------------------------------------------------------------


@requires_bash
def test_prolog_gpu_acl_grants_multi_gpu_and_handles_edge_cases() -> None:
    prolog = SCRIPTS_DIR / "slurm" / "prolog_gpu_acl.sh"

    # Multi-GPU grant via SLURM_JOB_GPUS
    proc, logs = _run_acl_script(
        prolog,
        env={"SLURM_JOB_USER": "alice", "SLURM_JOB_GPUS": "0,2"},
    )
    assert proc.returncode == 0, proc.stderr
    assert len(logs) == 2
    assert logs[0].startswith("-m u:alice:rw ") and logs[0].endswith("/dev/nvidia0")
    assert logs[1].startswith("-m u:alice:rw ") and logs[1].endswith("/dev/nvidia2")

    # Fallback to CUDA_VISIBLE_DEVICES when SLURM_JOB_GPUS is unset
    proc_cuda, logs_cuda = _run_acl_script(
        prolog,
        env={"SLURM_JOB_USER": "bob", "CUDA_VISIBLE_DEVICES": "1,3"},
    )
    assert proc_cuda.returncode == 0, proc_cuda.stderr
    assert len(logs_cuda) == 2
    assert logs_cuda[0].startswith("-m u:bob:rw ") and logs_cuda[0].endswith("/dev/nvidia1")
    assert logs_cuda[1].startswith("-m u:bob:rw ") and logs_cuda[1].endswith("/dev/nvidia3")

    # NoDevFiles / Void / empty -> no-op exit 0
    for sentinel in ("NoDevFiles", "Void", "-1", ""):
        proc_noop, logs_noop = _run_acl_script(
            prolog,
            env={"SLURM_JOB_USER": "alice", "SLURM_JOB_GPUS": sentinel},
        )
        assert proc_noop.returncode == 0
        assert logs_noop == []

    # Invalid/missing user or invalid GPU index -> non-zero rejection, zero setfacl calls
    for bad_env in (
        {"SLURM_JOB_GPUS": "0"},
        {"SLURM_JOB_USER": "alice;rm", "SLURM_JOB_GPUS": "0"},
        {"SLURM_JOB_USER": "../root", "SLURM_JOB_GPUS": "0"},
        {"SLURM_JOB_USER": "alice", "SLURM_JOB_GPUS": "0,notanidx"},
    ):
        proc_bad, logs_bad = _run_acl_script(prolog, env=bad_env)
        assert proc_bad.returncode != 0
        assert logs_bad == []


@requires_bash
def test_epilog_gpu_acl_preserves_other_running_jobs_including_ranges_and_fails_closed() -> None:
    epilog = SCRIPTS_DIR / "slurm" / "epilog_gpu_acl.sh"

    # Another RUNNING job (102) holds IDX:0-1 -> Epilog for job 101 (GPUs 0,2)
    # MUST preserve nvidia0 and revoke ONLY nvidia2.
    proc_preserve, logs_preserve = _run_acl_script(
        epilog,
        env={
            "SLURM_JOB_USER": "alice",
            "SLURM_JOB_ID": "101",
            "SLURM_JOB_GPUS": "0,2",
        },
        squeue_stdout="101\n102\n",
        scontrol_by_jid={
            "102": "JobId=102 UserId=alice(1001) JobState=RUNNING GRES_IDX=gpu:rtx6000d:2(IDX:0-1)",
        },
    )
    assert proc_preserve.returncode == 0, proc_preserve.stderr
    assert len(logs_preserve) == 1
    assert logs_preserve[0].startswith("-x u:alice ") and logs_preserve[0].endswith("/dev/nvidia2")

    # Also test comma-separated IDX:1,3 preservation
    proc_comma, logs_comma = _run_acl_script(
        epilog,
        env={
            "SLURM_JOB_USER": "alice",
            "SLURM_JOB_ID": "101",
            "SLURM_JOB_GPUS": "0,1,3",
        },
        squeue_stdout="101\n103\n",
        scontrol_by_jid={
            "103": "JobId=103 UserId=alice(1001) JobState=RUNNING GRES_IDX=gpu:rtx6000d:2(IDX:1,3)",
        },
    )
    assert proc_comma.returncode == 0, proc_comma.stderr
    assert len(logs_comma) == 1
    assert logs_comma[0].startswith("-x u:alice ") and logs_comma[0].endswith("/dev/nvidia0")

    # Fail-closed revoke when no other running job exists (or squeue absent/empty)
    proc_revoke, logs_revoke = _run_acl_script(
        epilog,
        env={
            "SLURM_JOB_USER": "alice",
            "SLURM_JOB_ID": "101",
            "SLURM_JOB_GPUS": "0,1",
        },
        squeue_stdout="101\n",
    )
    assert proc_revoke.returncode == 0, proc_revoke.stderr
    assert len(logs_revoke) == 2
    assert logs_revoke[0].startswith("-x u:alice ") and logs_revoke[0].endswith("/dev/nvidia0")
    assert logs_revoke[1].startswith("-x u:alice ") and logs_revoke[1].endswith("/dev/nvidia1")

    proc_nosqueue, logs_nosqueue = _run_acl_script(
        epilog,
        env={
            "SLURM_JOB_USER": "alice",
            "SLURM_JOB_ID": "101",
            "SLURM_JOB_GPUS": "0",
        },
        include_squeue_in_path=False,
    )
    assert proc_nosqueue.returncode == 0
    assert len(logs_nosqueue) == 1
    assert logs_nosqueue[0].startswith("-x u:alice ") and logs_nosqueue[0].endswith("/dev/nvidia0")

    # NoDevFiles -> no-op; invalid user/GPU -> non-zero
    proc_noop, logs_noop = _run_acl_script(
        epilog,
        env={"SLURM_JOB_USER": "alice", "SLURM_JOB_GPUS": "NoDevFiles"},
    )
    assert proc_noop.returncode == 0
    assert logs_noop == []

    proc_bad, logs_bad = _run_acl_script(
        epilog,
        env={"SLURM_JOB_USER": "bad user", "SLURM_JOB_GPUS": "0"},
    )
    assert proc_bad.returncode != 0
    assert logs_bad == []


@requires_bash
def test_prolog_and_epilog_manage_nvidia_control_device_acls() -> None:
    prolog = SCRIPTS_DIR / "slurm" / "prolog_gpu_acl.sh"
    epilog = SCRIPTS_DIR / "slurm" / "epilog_gpu_acl.sh"

    # Prolog grants allocated GPU + existing NVIDIA control devices
    proc_grant, logs_grant = _run_acl_script(
        prolog,
        env={"SLURM_JOB_USER": "alice", "SLURM_JOB_GPUS": "1"},
        include_ctrl_devs=True,
    )
    assert proc_grant.returncode == 0, proc_grant.stderr
    granted_devs = [ln.rsplit("/", 1)[-1] for ln in logs_grant]
    assert granted_devs == ["nvidia1", "nvidiactl", "nvidia-uvm", "nvidia-uvm-tools", "nvidia-modeset"]
    assert all(ln.startswith("-m u:alice:rw ") for ln in logs_grant)

    # Epilog preserves control devices while another RUNNING GPU job of alice exists
    proc_keep, logs_keep = _run_acl_script(
        epilog,
        env={"SLURM_JOB_USER": "alice", "SLURM_JOB_ID": "201", "SLURM_JOB_GPUS": "1"},
        squeue_stdout="201\n202\n",
        scontrol_by_jid={
            "202": "JobId=202 UserId=alice(1001) JobState=RUNNING GRES_IDX=gpu:rtx6000ada:1(IDX:0)",
        },
        include_ctrl_devs=True,
    )
    assert proc_keep.returncode == 0, proc_keep.stderr
    kept_revoked = [ln.rsplit("/", 1)[-1] for ln in logs_keep]
    assert kept_revoked == ["nvidia1"]

    # Epilog revokes control devices once alice holds no other active GPU job
    proc_clear, logs_clear = _run_acl_script(
        epilog,
        env={"SLURM_JOB_USER": "alice", "SLURM_JOB_ID": "202", "SLURM_JOB_GPUS": "0"},
        squeue_stdout="202\n",
        include_ctrl_devs=True,
    )
    assert proc_clear.returncode == 0, proc_clear.stderr
    cleared_devs = [ln.rsplit("/", 1)[-1] for ln in logs_clear]
    assert cleared_devs == ["nvidia0", "nvidiactl", "nvidia-uvm", "nvidia-uvm-tools", "nvidia-modeset"]
    assert all(ln.startswith("-x u:alice ") for ln in logs_clear)


# ---------------------------------------------------------------------------
# 3. Static/config validation of templates, examples, and documentation
# ---------------------------------------------------------------------------


def test_udev_and_systemd_templates_static_validation() -> None:
    udev_text = (SCRIPTS_DIR / "udev" / "99-labrack-permissions.rules").read_text(
        encoding="utf-8"
    )
    assert 'KERNEL=="nvidia[0-9]*"' in udev_text
    assert 'OWNER="root"' in udev_text
    assert 'GROUP="gpu-monitor"' in udev_text
    assert 'MODE="0660"' in udev_text
    # Must not lock down nvidiactl in the rule itself
    assert 'KERNEL=="nvidiactl"' not in udev_text

    headroom_text = (
        SCRIPTS_DIR / "systemd" / "user-.slice.d" / "lab-headroom.conf"
    ).read_text(encoding="utf-8")
    assert "[Slice]" in headroom_text
    assert "CPUAccounting=yes" in headroom_text
    assert "MemoryAccounting=yes" in headroom_text
    assert "CPUQuota=" in headroom_text
    assert "MemoryMax=" in headroom_text
    assert "MemoryLimit=" in headroom_text

    helper_svc = (SCRIPTS_DIR / "systemd" / "labrack-helper.service").read_text(
        encoding="utf-8"
    )
    assert "User=labrack" in helper_svc
    assert "Group=labrack" in helper_svc
    assert "LogsDirectory=labrack" in helper_svc
    assert "Environment=LABRACK_LOG_FILE=/var/log/labrack/helper.log" in helper_svc
    assert "ReadWritePaths=/var/lib/labrack /var/log/labrack" in helper_svc
    assert "NoNewPrivileges=yes" in helper_svc
    assert "EnvironmentFile=" in helper_svc
    assert "--config" in helper_svc

    agent_svc = (SCRIPTS_DIR / "systemd" / "labrack-agent.service").read_text(
        encoding="utf-8"
    )
    assert "User=labrack" in agent_svc
    assert "SupplementaryGroups=gpu-monitor" in agent_svc
    assert "RuntimeDirectory=labrack" in agent_svc
    assert "LogsDirectory=labrack" in agent_svc
    assert "Environment=LABRACK_LOG_FILE=/var/log/labrack/agent.log" in agent_svc
    assert "EnvironmentFile=" in agent_svc
    assert "labrack.node_agent" in agent_svc
    # Path A requires setuid sudo -> NoNewPrivileges=yes and any systemd seccomp/
    # privilege-restriction directives that implicitly enable NoNewPrivs=1 on
    # non-root services MUST NOT be active.
    active_agent_lines = [
        ln.strip()
        for ln in agent_svc.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    forbidden_agent_prefixes = (
        "NoNewPrivileges=yes",
        "LockPersonality=",
        "RestrictRealtime=",
        "SystemCallFilter=",
        "SystemCallArchitectures=",
        "RestrictAddressFamilies=",
        "RestrictNamespaces=",
        "MemoryDenyWriteExecute=",
    )
    for prefix in forbidden_agent_prefixes:
        assert not any(
            ln.startswith(prefix) for ln in active_agent_lines
        ), f"labrack-agent.service must not set {prefix} (breaks setuid sudo via NoNewPrivs=1)"


def test_slurm_and_fleet_example_configs_validate() -> None:
    slurm_conf = (CONFIG_DIR / "slurm" / "slurm.conf.example").read_text(
        encoding="utf-8"
    )
    for required in (
        "Prolog=/etc/slurm/prolog_gpu_acl.sh",
        "Epilog=/etc/slurm/epilog_gpu_acl.sh",
        "ProctrackType=proctrack/cgroup",
        "TaskPlugin=task/cgroup,task/affinity",
        "SelectType=select/cons_tres",
        "PreemptMode=OFF",
        "AccountingStorageEnforce=limits,qos",
        "PrivateData=none",
        "CoreSpecCount=",
        "MemSpecLimit=",
        "AdminLevel=Operator",
        "PriorityWeightQOS=10000",
        "PriorityWeightFairshare=0",
        "PriorityWeightAge=5000",
        "PriorityDecayHalfLife=3-0",
        "PriorityMaxAge=7-0",
        "long:",
    ):
        assert required in slurm_conf

    setup_sh = (SCRIPTS_DIR / "setup_pilot_node.sh").read_text(encoding="utf-8")
    assert "sacctmgr -i add qos long" in setup_sh
    assert "Priority=1000" in setup_sh
    assert "MaxWall=7-00:00:00" in setup_sh
    assert "AdminLevel=Operator" in setup_sh
    assert "PriorityWeightQOS=10000" in setup_sh
    assert "apt-mark hold" in setup_sh

    fleet_path = CONFIG_DIR / "fleet.example.yaml"
    raw_yaml = yaml.safe_load(fleet_path.read_text(encoding="utf-8"))
    assert isinstance(raw_yaml, dict)
    cfg = load_config(fleet_path)
    assert cfg.topology == "route2"
    assert len(cfg.nodes) == 3
    assert cfg.policy.long_qos_max_walltime_minutes == 10080
    assert cfg.get_node("node-1") is not None
    assert cfg.get_node("node-1").slurm_version == "23.11"
    assert cfg.get_node("node-1").reservation_scope == "partial_or_whole_node"
    assert cfg.get_node("node-2") is not None
    assert cfg.get_node("node-2").reservation_scope == "partial_or_whole_node"
    assert cfg.get_node("node-2").slurm_version == "23.11"
    assert cfg.get_node("node-3").slurm_version == "23.11"
    assert cfg.get_node("node-3").reservation_scope == "partial_or_whole_node"

    # Public-safe: no unredacted private LAN IPs active in YAML nodes
    for node in cfg.nodes:
        assert node.agent_url is None


def test_docs_spec_runbook_and_readme_completeness_and_public_hygiene() -> None:
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert len(readme_text.strip()) > 500
    assert "10.0.0." not in readme_text or "10.0.0.x" in readme_text
    for token in ("labrack status", "labrack dev", "labrack run", "sbatch", "--demo"):
        assert token in readme_text

    readme_zh = REPO_ROOT / "README.zh-CN.md"
    assert readme_zh.exists()
    readme_zh_text = readme_zh.read_text(encoding="utf-8")
    assert len(readme_zh_text.strip()) > 500
    assert "10.0.0." not in readme_zh_text or "10.0.0.x" in readme_zh_text
    assert "labrack status" in readme_zh_text

    smoke_src = (SCRIPTS_DIR / "smoke_test_pilot.sh").read_text(encoding="utf-8")
    for token in ("T8:", "T9:", "T10:", "660:root:gpu-monitor", "NoNewPrivs:0", "/usr/local/bin/labrack", "--array="):
        assert token in smoke_src

    # Internal docs are omitted in public exports; validate doc consistency when present.
    if not (DOCS_DIR / "SPEC.md").exists():
        return

    dev_guide_text = (DOCS_DIR / "DEVELOPMENT.md").read_text(encoding="utf-8")
    for token in (
        "uv run --extra dev pytest -v",
        "setup_pilot_node.sh --dry-run",
        "prolog_gpu_acl.sh",
        "epilog_gpu_acl.sh",
    ):
        assert token in dev_guide_text

    spec_text = (DOCS_DIR / "SPEC.md").read_text(encoding="utf-8")
    runbook_text = (DOCS_DIR / "RUNBOOK.md").read_text(encoding="utf-8")

    for doc_text in (spec_text, runbook_text):
        assert len(doc_text.strip()) > 500
        assert "10.0.0." not in doc_text or "10.0.0.x" in doc_text

    for required_topic in (
        "Route 2",
        "long",
        "0660",
        "user-.slice",
        "AdminLevel=Operator",
    ):
        assert required_topic in spec_text
        assert required_topic in runbook_text

    assert "uv sync --extra route2" in runbook_text
    assert "NoNewPrivileges=yes" in runbook_text
    assert "grep NoNewPrivs /proc/$PID/status" in runbook_text
    assert "/etc/modprobe.d/nvidia-labrack.conf" in runbook_text
    assert "/usr/local/bin/labrack" in runbook_text
    assert "/usr/local/bin/lab" in runbook_text

    user_guide_text = (DOCS_DIR / "USER_GUIDE.md").read_text(encoding="utf-8")
    qa_guide_text = (DOCS_DIR / "QA_LIVE_TEST_GUIDE.md").read_text(encoding="utf-8")
    ops_checklist_text = (DOCS_DIR / "OPS_SMOKE_CHECKLIST.md").read_text(encoding="utf-8")
    assert "labrack dev" in user_guide_text
    assert "labrack run" in user_guide_text
    assert "QA-101" in qa_guide_text
    assert "QA-201" in qa_guide_text
    assert "QA-301" in qa_guide_text
    assert "NoNewPrivs: 0" in ops_checklist_text
    assert "docs/USER_GUIDE.md" in readme_text
    assert "docs/DEVELOPMENT.md" in readme_text
    assert "QA_LIVE_TEST_GUIDE.md" in dev_guide_text
    assert "OPS_SMOKE_CHECKLIST.md" in dev_guide_text


@requires_bash
def test_build_slurm_2311_dry_run_and_skip_slurm_apt() -> None:
    build_sh = _to_bash_path(SCRIPTS_DIR / "build_slurm_2311.sh")
    setup_sh = _to_bash_path(SCRIPTS_DIR / "setup_pilot_node.sh")

    build_proc = _run_bash(f"bash {shlex.quote(build_sh)} --dry-run --version 23.11.10 --jobs 4")
    assert build_proc.returncode == 0, build_proc.stderr
    assert "Slurm 23.11.10 native build plan:" in build_proc.stdout
    assert "--prefix=/usr" in build_proc.stdout
    assert "--sysconfdir=/etc/slurm" in build_proc.stdout
    assert "libmariadb-dev" in build_proc.stdout
    assert "libmunge-dev" in build_proc.stdout

    setup_proc = _run_bash(
        f"bash {shlex.quote(setup_sh)} --dry-run --skip-slurm-apt --gpu-count 3 --gpu-type rtx6000ada"
    )
    assert setup_proc.returncode == 0, setup_proc.stderr
    assert "--skip-slurm-apt" in setup_proc.stdout
    assert "Gres=gpu:rtx6000ada:3" in setup_proc.stdout
    assert "File=/dev/nvidia[0-2]" in setup_proc.stdout
    assert "labrack-gpu-perms.service" in setup_proc.stdout
    assert "nvidia-modprobe" in setup_proc.stdout
    assert "/usr/bin/nvidia-smi -L >/dev/null 2>&1 || true" in setup_proc.stdout
    assert setup_proc.stdout.index(
        "/usr/bin/nvidia-smi -L >/dev/null 2>&1 || true"
    ) < setup_proc.stdout.index("/usr/bin/nvidia-modprobe")

    setup_src = (SCRIPTS_DIR / "setup_pilot_node.sh").read_text(encoding="utf-8")
    assert "(anaconda|miniconda|mambaforge|miniforge|conda)" in setup_src
    assert "unset LD_LIBRARY_PATH" in setup_src
    assert "CONDA_PREFIX" in setup_src
    # Conda PATH sanitization must run before hardware/mysql steps
    assert setup_src.index("(anaconda|miniconda|mambaforge|miniforge|conda)") < setup_src.index(
        "mysql -u root"
    )
    assert "dpkg-statoverride" in setup_src
    assert "/etc/modprobe.d/nvidia-labrack.conf" in setup_src
    assert "NVreg_DeviceFileGID=" in setup_src
    assert "NVreg_DeviceFileMode=0660" in setup_src
    assert "update-initramfs -u" in setup_src
    assert "/proc/driver/nvidia/params" in setup_src
    assert "systemctl enable --now labrack-gpu-perms.service" in setup_src
    assert "ln -sf /opt/labrack/.venv/bin/labrack /usr/local/bin/labrack" in setup_src
    assert "ln -sf /opt/labrack/.venv/bin/lab /usr/local/bin/lab" in setup_src
    assert "--sysname-match='nvidia[0-9]*'" in setup_src
    assert setup_src.index("systemctl enable --now slurmctld") < setup_src.index(
        "sacctmgr -i modify qos dev set MaxTRESPerJob=gres/gpu=1"
    )
    assert "gres/gpu=0 Flags=DenyOnLimit" in setup_src

    slurm_example = (CONFIG_DIR / "slurm" / "slurm.conf.example").read_text(encoding="utf-8")
    assert "Flags=DenyOnLimit" in slurm_example
    assert "never pass `--qos=cpu_pool`" in slurm_example
    assert "JobAcctGatherType=jobacct_gather/cgroup" in slurm_example
    assert "JobAcctGatherFrequency=task=10" in slurm_example

    cgroup_example = (CONFIG_DIR / "slurm" / "cgroup.conf.example").read_text(encoding="utf-8")
    assert "ConstrainSwapSpace=yes" in cgroup_example
    assert "AllowedSwapSpace=0" in cgroup_example
    assert "ConstrainSwapSpace=no" not in cgroup_example

    smoke_src = (SCRIPTS_DIR / "smoke_test_pilot.sh").read_text(encoding="utf-8")
    assert "T11a:" in smoke_src
    assert "T11b:" in smoke_src
    assert "sbatch --parsable -p cpu --gres=gpu:1" in smoke_src
    assert "T12:" in smoke_src
    assert "T13:" in smoke_src

    smoke_sh = _to_bash_path(SCRIPTS_DIR / "smoke_test_pilot.sh")
    smoke_help = _run_bash(f"bash {shlex.quote(smoke_sh)} --help")
    assert smoke_help.returncode == 0
    assert "--as-user" in smoke_help.stdout
    smoke_bad = _run_bash(f"bash {shlex.quote(smoke_sh)} --as-user")
    assert smoke_bad.returncode == 2


def _upgrade_sandbox(args: str, setup: str = "") -> subprocess.CompletedProcess[str]:
    # Redirect every host path to a disposable tree and stub privileged commands.
    script = (SCRIPTS_DIR / "upgrade_labrack.sh").read_text(encoding="utf-8")
    script = script.replace("$EUID == 0", "1 == 1")
    for prefix in ("/opt/", "/etc/", "/var/", "/run/", "/usr/", " /lib/"):
        script = script.replace(prefix, (" " if prefix.startswith(" ") else "") + "$root" + prefix.strip())
    template = shlex.quote(_to_bash_path(SCRIPTS_DIR / "setup_pilot_node.sh"))
    return _run_bash(
        f"""
set -eu
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
cd "$root"
mkdir -p opt/labrack/scripts etc/systemd/system etc/slurm etc/labrack var/lib/mysql var/lib/labrack dist
cp {template} opt/labrack/scripts/
touch dist/index.html
systemctl() {{ echo "systemctl $*"; [[ "$*" != "start ${{failed:-}}" ]]; }}
sinfo() {{ echo "sinfo"; }}
install() {{ if [[ "$7" == /dev/stdin ]]; then cat > "$8"; fi; }}
git() {{
    if [[ "$3" == branch ]]; then echo main; fi
    if [[ "$3" == diff && "$4" == --quiet ]]; then return "${{dirty:-0}}"; fi
}}
uv() {{ :; }}
rsync() {{ :; }}
{setup}
set -- {args}
{script}
grep -q 'Before=slurmd.service' etc/systemd/system/labrack-gpu-perms.service
"""
    )


@requires_bash
@pytest.mark.parametrize("helper", [True, False])
def test_upgrade_and_restore_service_scope(helper: bool) -> None:
    setup = "touch etc/systemd/system/labrack-helper.service" if helper else ""
    apps = ["labrack-agent.service"] + (["labrack-helper.service"] if helper else [])
    online = _upgrade_sandbox("--dist dist", setup)
    assert online.returncode == 0, online.stderr
    assert "restore --worktree -- uv.lock" in online.stdout
    assert "pull --ff-only origin main" in online.stdout
    assert "sync --frozen --extra route2 --inexact" in online.stdout
    assert "--chown=root:root --chmod=D755,F644" in online.stdout.replace("\\,", ",")
    assert "slurm" not in online.stdout and "mariadb" not in online.stdout
    assert [line.split()[-1] for line in online.stdout.splitlines()
            if line.startswith("systemctl restart ")] == ["labrack-gpu-perms.service", *apps]

    recovery = _upgrade_sandbox("--restore-services", setup)
    assert recovery.returncode == 0, recovery.stderr
    assert "git " not in recovery.stdout and "rsync " not in recovery.stdout
    assert [line.split()[-1] for line in recovery.stdout.splitlines()
            if line.startswith("systemctl start ")] == [
        "mariadb", "slurmdbd", "slurmctld", "labrack-gpu-perms.service", "slurmd", *apps
    ]
    assert recovery.stdout.endswith("sinfo\n")


@requires_bash
def test_upgrade_stops_before_unsafe_changes() -> None:
    for setup in ("dirty=1", "mv dist/index.html dist/file; ln -s file dist/index.html"):
        result = _upgrade_sandbox("--dist dist", setup)
        assert result.returncode != 0
        assert "restore --worktree" not in result.stdout
    missing = _upgrade_sandbox("--restore-services", "rmdir var/lib/mysql")
    assert missing.returncode != 0 and "systemctl" not in missing.stdout
    failed = _upgrade_sandbox("--restore-services", "failed=slurmdbd")
    assert failed.returncode != 0 and "slurmctld" not in failed.stdout


def test_fake_slurm_demo_rejects_missing_sentinel_paths() -> None:
    from labrack.adapters.fake_slurm import FakeSlurmAdapter

    adapter = FakeSlurmAdapter(allow_all_paths=True)
    assert adapter.validate_path("node-1", "alice", "/home/alice/project") is True
    assert adapter.validate_path("node-1", "alice", "/missing/l3") is False
    assert adapter.validate_path("node-1", "alice", "/nonexistent/work") is False
    adapter.register_path("node-1", "alice", "/missing/l3")
    assert adapter.validate_path("node-1", "alice", "/missing/l3") is True


