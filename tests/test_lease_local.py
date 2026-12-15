"""Operator adapter tests with a command boundary fake (no host operations)."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from labrack.adapters import lease
from labrack.adapters.ports import AdapterError


SUBMITTED = "2026-12-16T10:00:00+00:00"
TAG = "labrack:lease:L7"
BOUND = dict(
    node_id="node-1", local_username="owner", lease_id="L7", tag=TAG,
    job_id="47", submitted_at=SUBMITTED, duration_minutes=180,
)


def row(state="PENDING", time=SUBMITTED, tag=TAG, duration="3:00:00"):
    return f"47|owner|labrack-interactive|{time}|{state}|{time}|{duration}|None|{tag}"


@pytest.mark.parametrize("approved", [True, False])
def test_launch_as_owner_and_recheck_before_operator_release(monkeypatch, approved):
    calls = []
    record = dict(
        BOUND, submitted_at=None, job_id=None, qos="priority" if approved else "dev",
        gpu_count=2 if approved else 0, duration_minutes=180 if approved else 60,
        partition="main" if approved else "cpu", normal_max=120,
        earliest_start="2099-01-01T18:00:00+08:00", jupyter=approved,
    )

    def command(args):
        calls.append(args)
        if args[0] == "squeue":
            if len(calls) == 1:
                return ""
            return row(duration="3:00:00" if approved else "1:00:00")
        if "sbatch" in args:
            return "47;cluster"
        return ""

    monkeypatch.setattr(lease, "_run", command)
    monkeypatch.setattr(lease, "_account", lambda _: SimpleNamespace(pw_name="owner", pw_dir="/home/owner"))
    monkeypatch.setattr(lease.os, "geteuid", lambda: 998, raising=False)
    assert lease.local_action("submit", record)["job_id"] == "47"
    launch = calls[1]
    assert launch[:6] == ["sudo", "-n", "-H", "-u", "owner", "sbatch"]
    assert "--chdir=/home/owner" in launch
    assert f"--comment={TAG}" in launch
    start = datetime.fromisoformat(record["earliest_start"]).astimezone()
    assert f"--begin={start:%Y-%m-%dT%H:%M:%S}" in launch
    expected = "--wrap=exec /opt/labrack/.venv/bin/python -m labrack.session_runtime --lease-id L7"
    if approved:
        expected = expected.replace("session_runtime", "lease_readiness 998")
        assert {"--hold", "--qos=normal", "--time=120", "--gpus=2", expected} <= set(launch)
        assert calls[3] == ["scontrol", "update", "JobId=47", "QOS=priority", "TimeLimit=180"]
        assert calls[4][0] == "squeue"
        assert calls[5] == ["scontrol", "release", "47"]
    else:
        assert {"--partition=cpu", "--qos=dev", expected + " --no-jupyter"} <= set(launch)
        assert "--hold" not in launch and len(calls) == 3


@pytest.mark.parametrize("bad", [
    row(time="2026-12-17T10:00:00+00:00"), row(tag="labrack:lease:L8"),
    row().replace("owner", "other"), row().replace("47|", "48|"), "",
])
def test_recycled_or_missing_binding_never_cancelled(monkeypatch, bad):
    def command(args):
        assert args[0] in {"squeue", "sacct"}
        return bad

    monkeypatch.setattr(lease, "_run", command)
    with pytest.raises(AdapterError):
        lease.local_action("cancel", BOUND)


def test_bound_accounting_timeout_prevents_late_release(monkeypatch):
    def command(args):
        if args[0] == "squeue":
            return ""
        assert args[0] == "sacct"
        return row("TIMEOUT")

    monkeypatch.setattr(lease, "_run", command)
    assert lease.local_action("observe", BOUND)["state"] == "TIMEOUT"
    with pytest.raises(AdapterError):
        lease.local_action("cancel", BOUND)


def test_update_requires_live_matching_limit(monkeypatch):
    submitted = datetime.now(timezone.utc).isoformat()
    calls = []

    def command(args):
        calls.append(args)
        return row("RUNNING", time=submitted)

    monkeypatch.setattr(lease, "_run", command)
    bound = dict(BOUND, submitted_at=submitted)
    lease.local_action("update", bound, 240)
    assert calls[-1] == ["scontrol", "update", "JobId=47", "TimeLimit=240"]
    with pytest.raises(AdapterError):
        lease.local_action("update", dict(bound, duration_minutes=170), 240)
    assert calls[-1][0] == "squeue"
