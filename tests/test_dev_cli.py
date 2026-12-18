"""Exercise C-01 HTTP requests and local step selection without a scheduler."""

import io
import json
import os
import subprocess
from types import SimpleNamespace

import httpx
import pytest

from labrack import cli, commands_dev, session_runtime
from labrack.client import LabApiClient

BASE = "/api/v1/leases"
RUNNING = dict(lease_id="L7", owner_id="owner-A", job_id="42", state="running",
               node_id="worker", version=3, submitted_at="2026-12-15T00:00:00Z")


@pytest.fixture
def session(monkeypatch, tmp_path):
    for name in ("SLURM_CLUSTERS", "SLURM_JOB_ID", "SLURM_JOBID", "LABRACK_DEV_ATTACHED", "SSH_ORIGINAL_COMMAND",
                 "LABRACK_NO_AUTO_ATTACH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LABRACK_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(commands_dev.socket, "gethostname", lambda: "worker.example.test")
    monkeypatch.setattr(os, "isatty", lambda fd: True)
    monkeypatch.setattr(os, "getuid", lambda: 1001, raising=False)
    ctx = SimpleNamespace(rows=[RUNNING], polls=[], steps=[], calls=[], writes=[], probes=[],
                          line="42|1001|RUNNING|labrack-interactive|labrack:lease:L7|2026-12-15T00:00:00+00:00")

    def request(req):
        path = req.url.path
        ctx.calls.append((req.method, path))
        if path == BASE and hasattr(ctx, "error"):
            return httpx.Response(ctx.error, json={
                "error_code": "SLURM_QUERY_FAILED", "command": "squeue",
                "exit_code": 3, "raw_stderr": "scheduler diagnostic\n",
            })
        if path == "/api/v1/fleet":
            data = {"nodes": [{"node_id": "worker"}, {"node_id": "hub"}]}
        elif path == "/api/v1/auth/me":
            data = {"authenticated": True, "user": {"user_id": "owner-A"}}
        elif req.method == "POST":
            assert req.headers["Idempotency-Key"]
            ctx.writes.append((path, json.loads(req.content)))
            if path == BASE:
                data = dict(RUNNING, state="queued", wait_reason="future_start", job_id=None)
            else:
                assert path == BASE + "/L7/release"
                data = dict(RUNNING, state="releasing")
        elif path == BASE:
            data = {"leases": ctx.rows}
        else:
            assert path == BASE + "/L7"
            data = ctx.polls.pop(0)
        return httpx.Response(200, json=data)

    def probe(argv, **kwargs):
        assert argv[0] == "squeue" and "--me" in argv and "--local" in argv
        ctx.probes.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=ctx.line, stderr="")

    def invoke(*args):
        out, err = io.StringIO(), io.StringIO()
        code = cli.main(
            ["dev", *args], stdout=out, stderr=err,
            client_factory=lambda u, t: LabApiClient(token="fixture", transport=httpx.MockTransport(request)),
            subprocess_runner=lambda argv: ctx.steps.append(argv) or 0,
        )
        return code, out.getvalue(), err.getvalue()

    monkeypatch.setattr(commands_dev.subprocess, "run", probe)
    monkeypatch.setattr(commands_dev.time, "sleep", lambda delay: None)
    ctx.invoke = invoke
    return ctx


def test_grant_detach_reconnect_exec_and_release(session):
    session.rows = []
    session.polls = [RUNNING]
    code, out, err = session.invoke("--time", "4h", "--gpus", "2", "--reason", "analysis",
                                    "--no-jupyter", "--cpus", "8", "--mem", "16")
    assert code == 0, err
    assert "future_start" in out
    assert session.writes == [(BASE, dict(
        node_id="worker", duration_minutes=240, gpu_count=2, cpu_only=False,
        jupyter=False, reason="analysis", cpus=8, mem_gb=16,
    ))]
    session.rows = [RUNNING]
    assert session.invoke()[0] == 0
    assert session.steps[0] == session.steps[1]
    assert "--pty" in session.steps[0] and "--jobid=42" in session.steps[0]
    assert session.steps[0][-2:] == ["bash", "-i"]
    assert session.invoke("exec", "--", "python", "-c", "print('a b')")[0] == 0
    assert session.steps[-1][-4:] == ["--", "python", "-c", "print('a b')"]
    assert "--pty" not in session.steps[-1]
    assert len(session.writes) == 1
    assert session.invoke("release")[0] == 0
    assert session.writes[-1] == (BASE + "/L7/release", {"expected_version": 3})


def test_interrupt_wait_only(session, monkeypatch):
    session.rows = [dict(RUNNING, state="awaiting_approval", job_id=None)]

    def interrupt(delay):
        raise KeyboardInterrupt

    monkeypatch.setattr(commands_dev.time, "sleep", interrupt)
    code, out, _ = session.invoke()
    assert code == 130 and "awaiting_approval" in out
    assert not session.steps and not session.writes


@pytest.mark.parametrize("args", [
    [], ["--time", "30m"], ["--gpus", "1"], ["--time", "8d", "--cpu-only"],
    ["--gpus", "2", "--time", "1h"], ["--cpu-only", "--time", "121"],
    ["--node", "hub"], ["--time", "0", "--gpus", "1"], ["exec"],
])
def test_no_implicit_creation(session, args):
    session.rows = []
    assert session.invoke(*args)[0] != 0
    assert not session.steps and not session.writes


def test_preview_and_auto_attach(session):
    code, out, _ = session.invoke("--cpu-only", "--time", "120", "--dry-run")
    assert code == 0 and json.loads(out) == dict(
        node_id="worker", gpu_count=0, cpu_only=True, duration_minutes=120, jupyter=False,
    )
    assert session.invoke("auto-attach") == (0, "", "")
    assert len(session.steps) == 1 and not session.writes


@pytest.mark.parametrize("rows", [
    [], [RUNNING, RUNNING], [dict(RUNNING, owner_id="other")], [dict(RUNNING, node_id="hub")],
    [dict(RUNNING, state="queued")], [dict(RUNNING, stale=True)], [dict(RUNNING, state="failed")],
])
def test_auto_attach_never_waits_or_writes(session, rows):
    session.rows = rows
    assert session.invoke("auto-attach") == (0, "", "")
    assert not session.steps and not session.writes and not session.probes


@pytest.mark.parametrize("field,replacement", [
    ("42", "43"), ("1001", "1002"), ("RUNNING", "PENDING"),
    ("labrack:lease:L7", "batch"), ("labrack-interactive", "train"), ("L7", "L8"), ("2026", "2025"),
])
def test_never_enter_an_unverified_allocation(session, field, replacement):
    session.line = session.line.replace(field, replacement)
    assert session.invoke("auto-attach") == (0, "", "")
    assert not session.steps and not session.writes


def test_jupyter_read_only(session, monkeypatch):
    monkeypatch.setattr(session_runtime, "read_status", lambda lease, job: {
        "jupyter_status": "ready", "jupyter_url": "http://localhost:21001",
    })
    assert session.invoke("jupyter") == (0, "Jupyter: ready http://localhost:21001\n", "")
    assert not session.steps and not session.writes


def test_skip_inside_job_before_network(session, monkeypatch):
    monkeypatch.setenv("SLURM_JOB_ID", "100")
    assert session.invoke("auto-attach") == (0, "", "")
    assert not session.calls


def test_private_diagnostics_and_quiet_login(session):
    session.error = 502
    assert session.invoke("auto-attach") == (0, "", "")
    code, _, err = session.invoke()
    assert code and "502 SLURM_QUERY_FAILED" in err
    assert err.endswith("(squeue exited 3)\nscheduler diagnostic\n")
    session.error = 403
    code, _, err = session.invoke()
    assert code and "403" in err and "scheduler diagnostic" not in err
