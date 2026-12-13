"""Tests for CLI node auto-detection, interactive `labrack dev` exit guard,
`labrack request` subcommands, and unified `labrack` inbox/notification copy.
"""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import subprocess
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
from labrack.config import load_config
from labrack.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
)
from labrack.services.notifications import NotificationService
from labrack.services.patrol import PatrolService
from labrack.store import OperationalStore
from labrack.cli import (
    build_dev_subshell_launcher,
    detect_local_node,
    main as lab_cli_main,
)
from labrack.client import LabApiClient

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
INITIAL_NOW = datetime(2026, 12, 11, 9, 0, 0, tzinfo=timezone.utc)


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


requires_bash = pytest.mark.skipif(
    not _can_run_bash(),
    reason="bash (or wsl bash on Windows) is required to test interactive dev subshell",
)


def _run_bash_stdin(script_body: str, *, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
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


def _mint_bearer_token(
    app,
    *,
    node_id: str,
    local_username: str,
    scope: str,
    nonce: str,
    now: datetime = INITIAL_NOW,
) -> str:
    client = TestClient(app)
    resp = client.post(
        "/api/v1/auth/tokens",
        json={
            "scope": scope,
            "label": f"{scope}-{local_username}",
            "assertion": _make_assertion(
                node_id=node_id,
                local_username=local_username,
                issued_at=now,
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
    subprocess_runner=None,
) -> Tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()

    def factory(url_override: Optional[str], token_override: Optional[str]):
        resolved = token_override if token_override is not None else token
        return LabApiClient(base_url=url_override, token=resolved, app=app)

    code = lab_cli_main(
        list(argv),
        client_factory=factory,
        subprocess_runner=subprocess_runner,
        stdout=out,
        stderr=err,
    )
    return code, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------------------
# 1. detect_local_node(): hostname, slurm_node, and single-node fallback
# ---------------------------------------------------------------------------


def test_detect_local_node_matches_hostname_slurm_node_and_single_node_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("LABRACK_LOCAL_NODE", "LABRACK_NODE", "LABGPU_LOCAL_NODE", "LABGPU_NODE"):
        monkeypatch.delenv(var, raising=False)

    multi_nodes = [
        {"node_id": "node-1", "hostname": "ws-4090.lab.internal", "slurm_node": "ws-4090"},
        {"node_id": "node-2", "hostname": "ubuntu", "slurm_node": "ubuntu"},
        {"node_id": "node-3", "hostname": None, "slurm_node": "rtx6000d-host"},
    ]

    # Match via hostname short name
    monkeypatch.setattr("labrack.cli.socket.gethostname", lambda: "ubuntu")
    assert detect_local_node(multi_nodes) == "node-2"

    # Match via FQDN hostname
    monkeypatch.setattr("labrack.cli.socket.gethostname", lambda: "ws-4090")
    assert detect_local_node(multi_nodes) == "node-1"

    # Match via slurm_node when hostname is unset
    monkeypatch.setattr("labrack.cli.socket.gethostname", lambda: "rtx6000d-host.local")
    assert detect_local_node(multi_nodes) == "node-3"

    # Unmatched multi-node fleet -> None (forces explicit --node)
    monkeypatch.setattr("labrack.cli.socket.gethostname", lambda: "random-laptop")
    assert detect_local_node(multi_nodes) is None

    # Unmatched single-node fleet -> automatic fallback to sole node
    single_node = [{"node_id": "node-2", "hostname": "ubuntu", "slurm_node": "ubuntu"}]
    assert detect_local_node(single_node) == "node-2"


# ---------------------------------------------------------------------------
# 2. `labrack dev` visual boundary, bare `exit` guard, and `labrack exit`
# ---------------------------------------------------------------------------


def test_cli_exit_outside_dev_lease_is_safe_and_dev_launcher_has_no_export_f(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LABRACK_DEV_LEASE", raising=False)

    out = io.StringIO()
    err = io.StringIO()
    code = lab_cli_main(["exit"], stdout=out, stderr=err)
    assert code == 0
    assert err.getvalue() == ""
    assert "Not inside an active labrack dev lease" in out.getvalue()

    launcher = build_dev_subshell_launcher(1)
    assert "[[ $- == *i* ]]" in launcher
    assert "IGNOREEOF=1" in launcher
    assert "[dev #${SLURM_JOB_ID:-dev} | 1 GPU]" in launcher
    assert "builtin exit 0" in launcher
    assert "command labrack" in launcher
    assert "export -f" not in launcher


@requires_bash
def test_dev_subshell_interactive_prompt_exit_guard_and_child_script_isolation() -> None:
    launcher = build_dev_subshell_launcher(1)
    harness = f"""
set -euo pipefail
WORK_TMP="$(mktemp -d /tmp/labrack_dev_test.XXXXXX)"
trap 'rm -rf "$WORK_TMP"' EXIT
mkdir -p "$WORK_TMP/bin" "$WORK_TMP/home" "$WORK_TMP/tmp"
cat <<'EOF' > "$WORK_TMP/bin/labrack"
#!/usr/bin/env bash
printf 'STUB_LABRACK:%s\\n' "$*"
EOF
chmod +x "$WORK_TMP/bin/labrack"

export HOME="$WORK_TMP/home"
export TMPDIR="$WORK_TMP/tmp"
export PATH="$WORK_TMP/bin:/usr/bin:/bin"
export SLURM_JOB_ID=26
export PS1='user@host:~$ '

set +e
bash -c {shlex.quote(launcher)} <<'CMDS'
printf 'PROMPT=%s\\n' "$PS1"
printf 'EOF_VAL=%s\\n' "$IGNOREEOF"
exit
printf 'AFTER_BARE_EXIT=still_alive\\n'
bash -c 'exit 42'
printf 'CHILD_SCRIPT_RC=%d\\n' "$?"
labrack status --mine
labrack exit
printf 'SHOULD_NOT_RUN=1\\n'
CMDS
rc=$?
set -e
printf 'SHELL_RC=%d\\n' "$rc"
printf 'LEFTOVER_RC=%d\\n' "$(find "$WORK_TMP/tmp" -maxdepth 1 -name 'labrack-dev-rc.*' | wc -l)"
"""
    proc = _run_bash_stdin(harness)
    combined_out = proc.stdout
    combined_err = proc.stderr

    assert proc.returncode == 0, combined_err
    assert "PROMPT=[dev #26 | 1 GPU] " in combined_out
    assert "EOF_VAL=1" in combined_out
    assert "AFTER_BARE_EXIT=still_alive" in combined_out
    assert "CHILD_SCRIPT_RC=42" in combined_out
    assert "STUB_LABRACK:status --mine" in combined_out
    assert "SHOULD_NOT_RUN=1" not in combined_out
    assert "SHELL_RC=0" in combined_out
    assert "LEFTOVER_RC=0" in combined_out
    assert "labrack exit" in combined_err


# ---------------------------------------------------------------------------
# 3. `labrack request` (priority / long / reservation)
# ---------------------------------------------------------------------------


def test_cli_request_priority_long_and_reservation_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LABRACK_CONFIG_DIR", str(tmp_path / "cfg"))
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(
                node_id="node-2",
                slurm_node="ubuntu",
                slurm_state="mixed",
                cpus_total=32,
                cpus_allocated=8,
                mem_total_gb=515,
                mem_allocated_gb=120,
                gpus_total=3,
                gpus_allocated=1,
            ),
            RawSlurmNode(
                node_id="node-3",
                slurm_node="node-3",
                slurm_state="mixed",
                cpus_total=128,
                cpus_allocated=30,
                mem_total_gb=257,
                mem_allocated_gb=58,
                gpus_total=4,
                gpus_allocated=1,
            ),
        ],
        jobs=[
            RawSlurmJob(
                job_id="501",
                node_id="node-2",
                local_username="bob_lab",
                partition="main",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Priority",
                gpu_count=1,
                cpus=8,
                mem_gb=120.0,
                walltime_limit_minutes=720,
                submitted_at=INITIAL_NOW - timedelta(minutes=10),
                priority=1000,
            ),
            RawSlurmJob(
                job_id="502",
                node_id="node-3",
                local_username="bob",
                partition="main",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=1,
                allocated_gpu_indices=[0],
                cpus=30,
                mem_gb=58.0,
                walltime_limit_minutes=1440,
                elapsed_minutes=60,
                submitted_at=INITIAL_NOW - timedelta(hours=2),
                started_at=INITIAL_NOW - timedelta(hours=1),
            ),
        ],
        clock=lambda: INITIAL_NOW,
    )
    store = OperationalStore(str(tmp_path / "state.db"), clock=lambda: INITIAL_NOW)
    verifier = FakeIdentityVerifierAdapter(store=store, clock=lambda: INITIAL_NOW)
    app = create_app(
        config=cfg,
        slurm=slurm,
        telemetry=FakeTelemetryAdapter(snapshots=[]),
        notifier=InMemoryPrivateNotifier(),
        clock=lambda: INITIAL_NOW,
        store=store,
        identity_verifier=verifier,
        static_dir=None,
    )
    try:
        bob_cli = _mint_bearer_token(
            app, node_id="node-2", local_username="bob_lab", scope="cli", nonce="req-cli"
        )
        bob_agent = _mint_bearer_token(
            app, node_id="node-2", local_username="bob_lab", scope="agent", nonce="req-agt"
        )

        # 1. `labrack request priority 501` auto-detects node-2 from /my/jobs
        c1, out1, err1 = _run_cli(
            app,
            ["request", "priority", "501", "--reason", "Camera-ready ablation deadline"],
            token=bob_cli,
        )
        assert c1 == 0, err1
        assert "Submitted priority request req_" in out1
        assert "job #501 on node-2" in out1

        # 2. `labrack request long 502 --walltime 5d --reason ... --json`
        c2, out2, err2 = _run_cli(
            app,
            [
                "request",
                "long",
                "502",
                "--walltime",
                "5d",
                "--reason",
                "Pretraining needs 120h",
                "--json",
            ],
            token=bob_cli,
        )
        assert c2 == 0, err2
        long_data = json.loads(out2)
        assert long_data["kind"] == "walltime"
        assert long_data["requested_qos"] == "long"
        assert long_data["requested_walltime_minutes"] == 7200
        assert long_data["node_id"] == "node-3"

        # 3. `labrack request reservation --node node-3 --gpus 2 --hours 24 --collaborators alice,carol ...`
        start_iso = (INITIAL_NOW + timedelta(hours=2)).isoformat()
        c3, out3, err3 = _run_cli(
            app,
            [
                "request",
                "reservation",
                "--node",
                "node-3",
                "--gpus",
                "2",
                "--hours",
                "24",
                "--start",
                start_iso,
                "--collaborators",
                "alice,carol",
                "--reason",
                "CVPR final evaluation sprint",
                "--json",
            ],
            token=bob_cli,
        )
        assert c3 == 0, err3
        res_data = json.loads(out3)
        assert res_data["kind"] == "reservation"
        assert res_data["node_id"] == "node-3"
        assert res_data["gpu_count"] == 2
        assert res_data["duration_hours"] == 24
        assert set(res_data["collaborators"]) == {"bob", "alice", "carol"}

        # 4. `--whole-node` reservation human-readable output
        c4, out4, err4 = _run_cli(
            app,
            [
                "request",
                "reservation",
                "--node",
                "node-2",
                "--whole-node",
                "--hours",
                "12",
                "--reason",
                "Benchmarking full workstation",
            ],
            token=bob_cli,
        )
        assert c4 == 0, err4
        assert "whole node, 12h" in out4

        # 5. Agent tokens cannot submit admin requests (403)
        c5, _, err5 = _run_cli(
            app,
            ["request", "priority", "501", "--reason", "Agent trying priority"],
            token=bob_agent,
        )
        assert c5 == 1
        assert "API error (403)" in err5
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. Unified `labrack dev` / `labrack run` notification copy
# ---------------------------------------------------------------------------


def test_patrol_unmanaged_gpu_notification_uses_labrack_commands(tmp_path: Path) -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(
                node_id="node-2",
                slurm_state="idle",
                cpus_total=32,
                cpus_allocated=0,
                mem_total_gb=515,
                mem_allocated_gb=0,
                gpus_total=3,
                gpus_allocated=0,
            )
        ],
        clock=lambda: INITIAL_NOW,
    )
    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-2",
                sampled_at=INITIAL_NOW - timedelta(seconds=5),
                cpu_observed_pct=10.0,
                mem_observed_used_gb=20.0,
                mem_total_gb=515.0,
                gpus=[
                    RawGpuTelemetry(
                        index=0,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=50.0,
                        vram_used_gb=12.0,
                        vram_total_gb=48.0,
                        power_watts=180.0,
                        power_limit_watts=300.0,
                        active_pids=[9999],
                        unmanaged_pids=[9999],
                        unmanaged_pid_owners={9999: "bob_lab"},
                    ),
                    RawGpuTelemetry(
                        index=1,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=0.0,
                        vram_used_gb=0.1,
                        vram_total_gb=48.0,
                        power_watts=25.0,
                        power_limit_watts=300.0,
                    ),
                    RawGpuTelemetry(
                        index=2,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=0.0,
                        vram_used_gb=0.1,
                        vram_total_gb=48.0,
                        power_watts=25.0,
                        power_limit_watts=300.0,
                    ),
                ],
            )
        ]
    )
    store = OperationalStore(str(tmp_path / "state.db"), clock=lambda: INITIAL_NOW)
    notifier = InMemoryPrivateNotifier()
    notif_svc = NotificationService(
        config=cfg,
        store=store,
        notifier=notifier,
        slurm=slurm,
        clock=lambda: INITIAL_NOW,
    )
    patrol = PatrolService(
        config=cfg,
        slurm=slurm,
        telemetry=telemetry,
        store=store,
        notifications=notif_svc,
        clock=lambda: INITIAL_NOW,
    )
    try:
        patrol.run_tick()
        inbox = store.list_notifications("bob")
        ext_msgs = [m for m in inbox if m.category == "externally_occupied"]
        assert len(ext_msgs) == 1
        assert "`labrack dev`" in ext_msgs[0].body
        assert "`labrack run`" in ext_msgs[0].body
        assert "`lab dev`" not in ext_msgs[0].body
        assert "`lab run`" not in ext_msgs[0].body
    finally:
        store.close()


def test_cli_offline_helper_reports_actionable_diagnostics_and_slurm_fallback() -> None:
    import httpx

    def _refuse(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 111] Connection refused")

    transport = httpx.MockTransport(_refuse)

    for argv in (
        ["status"],
        ["run", "--local", "--gpus", "1", "--", "python", "train.py"],
    ):
        stdout = io.StringIO()
        stderr = io.StringIO()
        rc = lab_cli_main(
            argv,
            client_factory=lambda u, t: LabApiClient(
                base_url=u or "http://127.0.0.1:8000",
                token=t,
                transport=transport,
            ),
            stdout=stdout,
            stderr=stderr,
        )
        assert rc == 1
        err_text = stderr.getvalue()
        assert "Thin Helper Layer is offline or unreachable" in err_text
        assert "http://127.0.0.1:8000" in err_text
        assert "systemctl status labrack-helper labrack-agent" in err_text
        assert "squeue" in err_text
        assert "sbatch" in err_text
        assert "API error (0)" not in err_text

