"""Recovery through a reopened SQLite store and a surviving scheduler."""

import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace

import httpx
import pytest

from labrack.adapters import lease
from labrack.adapters.slurm_route2 import Route2SlurmAdapter
from labrack.services.leases import LeaseService
from labrack.store import OperationalStore
from test_lease_lifecycle import Scenario


@pytest.fixture
def restart(tmp_path):
    case = Scenario()

    def reopen():
        case.store.close()
        case.store = OperationalStore(str(tmp_path / "helper.db"), clock=case.clock)
        case.service = LeaseService(case.config, case.store, case.slurm, case.clock)
        return case

    yield reopen
    case.store.close()


@pytest.mark.parametrize("review", [False, True])
def test_restart_preserves_admission_during_racing_retries(restart, monkeypatch, review):
    case = restart()
    submit = case.slurm.lease_submit
    accepted = []

    def interrupt_after_acceptance(record):
        accepted.append(submit(record))
        raise SystemExit("Helper stopped before recording the scheduler response")

    monkeypatch.setattr(case.slurm, "lease_submit", interrupt_after_acceptance)
    terms = {"gpu_count": 2, "reason": "Demo"} if review else {}
    if review:
        original = case.call("create", key="original", status=202, **terms)
    else:
        with pytest.raises(SystemExit):
            case.call("create", key="original")

    case = restart()
    gate = Barrier(3)

    def retry(key):
        gate.wait()
        status = (202 if review else 503) if key == "original" else 409
        return case.call("create", key=key, status=status, **terms)

    with ThreadPoolExecutor(max_workers=3) as pool:
        replay, *conflicts = pool.map(retry, ["original", "second", "third"])
    assert all(item["error_code"] == "LEASE_EXISTS" for item in conflicts)
    assert len(accepted) == (0 if review else 1)
    current = case.call("get", replay)
    if review:
        assert replay == original == current
        assert len(case.store.list_notifications("alice")) == 1
    else:
        assert replay["error_code"] == "UNCERTAIN_OUTCOME"
        assert current["job_id"] == accepted[0]["job_id"]
        assert current["state"] == "queued" and not current["stale"]


@pytest.mark.parametrize("terminal, outcome", [("CANCELLED", "released"), ("TIMEOUT", "expired")])
def test_release_requires_bound_terminal_evidence_after_restart(
    restart, monkeypatch, terminal, outcome,
):
    case = restart()
    active = case.grant(case.call("create", status=202))
    observe = case.slurm.lease_observe
    snapshot = observe(dict(active, local_username="bob"))
    cancellations = []
    accounting = None

    def poll(record):
        return accounting if cancellations else observe(record)

    monkeypatch.setattr(case.slurm, "lease_observe", poll)
    monkeypatch.setattr(case.slurm, "lease_cancel", lambda record: cancellations.append(record["job_id"]))
    receipt = case.call("release", active, key="release", status=503)
    case = restart()
    assert case.call("release", active, key="release", status=503) == receipt
    waiting = case.call("get", active)
    assert waiting["state"] == "releasing" and waiting["stale"]
    case.call("release", waiting, status=409)
    assert case.call("create", status=409)["error_code"] == "LEASE_EXISTS"

    # Even terminal evidence with the same job number and tag can refer to a later job.
    accounting = dict(snapshot, state=terminal, submitted_at=(case.now + timedelta(seconds=1)).isoformat())
    assert case.call("get", active)["stale"]
    assert case.call("create", status=409)["error_code"] == "LEASE_EXISTS"
    accounting = dict(snapshot, state=terminal)
    assert case.call("get", active)["state"] == outcome
    assert case.call("get", active)["state"] == outcome
    assert cancellations == [active["job_id"]]
    events = [n.action_payload["type"] for n in case.store.list_notifications("bob")]
    assert sorted(events) == sorted(["lease.started", "lease." + outcome])



@pytest.fixture
def commands(restart, monkeypatch):
    """Real local adapter with no duplicate guard in the command substitute."""
    case = restart()
    case.config.nodes[0].agent_url = None
    state = SimpleNamespace(jobs=[], visible=True, submissions=0, cancels=[], error=None,
                            phase="PENDING", fail_exec=False)
    monkeypatch.setattr(lease.os, "geteuid", lambda: 998, raising=False)
    monkeypatch.setattr(lease, "_account", lambda r: SimpleNamespace(
        pw_name="bob", pw_dir="/home/bob", pw_uid=1001,
    ))

    def run(args, **kwargs):
        output = ""
        if "sbatch" in args or any("labrack-allocate" in str(a) for a in args):
            state.submissions += 1
            tag = next(a.split("=", 1)[1] for a in args if a.startswith("--comment="))
            jid = str(40 + state.submissions)
            if state.error != REJECTED:
                state.jobs.append((jid, tag, case.now.isoformat()))
            if state.error:
                return subprocess.CompletedProcess(args, 1, "", state.error)
            output = jid
        elif args[0] in {"squeue", "sacct"}:
            if state.visible:
                output = "\n".join(
                    f"{jid}|bob|labrack-interactive|{ts}|{state.phase}|{ts}|1:30:00|None|{tag}"
                    for jid, tag, ts in state.jobs
                )
        elif args[0] == "scancel":
            if state.fail_exec:
                raise FileNotFoundError("scancel")
            state.cancels.append(args[1])
        elif args[:3] == ["scontrol", "show", "partition"]:
            output = "PartitionName=main SelectTypeParameters=CR_CORE_MEMORY\n"
        else:
            pytest.fail(str(args))
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(lease.subprocess, "run", run)
    case.slurm = Route2SlurmAdapter(case.config)
    case.service.slurm = case.slurm
    yield case, state
    case.slurm.close()


TIMEOUT = "sbatch: error: Batch job submission failed: Socket timed out on send/recv operation\n"
REJECTED = "sbatch: error: Batch job submission failed: Requested node configuration is not available\n"


def create(case, key):
    return case.service.execute("bob", False, "create", None, dict(
        node_id="node-1", gpu_count=1, duration_minutes=90, jupyter=False,
    ), key)


@pytest.mark.parametrize("delayed", [False, True])
def test_nonzero_after_pending_acceptance(commands, restart, delayed):
    case, state = commands
    state.error = TIMEOUT
    first = create(case, "first")
    case = restart()
    state.error = None
    state.visible = not delayed
    assert create(case, "first") == first
    retry = create(case, "second")
    evidence = (first[0], retry[0], state.submissions, len(state.jobs))
    assert evidence == (503, 409, 1, 1)
    assert first[1]["raw_stderr"] == TIMEOUT and first[1]["exit_code"] == 1
    assert first[1]["stale"] and first[1]["error_code"] == "UNCERTAIN_OUTCOME"
    assert retry[1]["error_code"] == "LEASE_EXISTS"
    if delayed:
        pending = case.call("get", first[1])
        assert pending["state"] == "submitting" and pending["stale"]
    state.visible = True
    current = case.call("get", first[1])
    assert current["state"] == "queued" and current["job_id"] == state.jobs[0][0]
    assert create(case, "first") == first and not case.store.list_notifications("bob")


def test_proven_rejection_allows_new_submission(commands, restart):
    case, state = commands
    state.error = REJECTED
    code, failure = create(case, "first")
    assert code == 502 and failure["raw_stderr"] == REJECTED
    case = restart()
    state.error = None
    assert create(case, "second")[0] == 202
    assert state.submissions == 2 and len(state.jobs) == 1
    event, = case.store.list_notifications("bob")
    assert event.action_payload["type"] == "lease.failed"


@pytest.mark.parametrize("interrupt", ["intent", "exec"])
def test_release_interrupted_before_delivery(commands, restart, monkeypatch, interrupt):
    case, state = commands
    state.phase = "RUNNING"
    active = case.call("create", jupyter=False)
    persist = case.service._intent

    def stop(record):
        persist(record)
        assert case.service._load(record["lease_id"])["state"] == "releasing"
        raise OSError("Stopped before dispatch")

    if interrupt == "intent":
        monkeypatch.setattr(case.service, "_intent", stop)
    else:
        state.fail_exec = True
    first = case.call("release", active, key="first", status=503)
    assert not state.cancels
    case = restart()
    state.fail_exec = False
    assert case.call("release", active, key="first", status=503) == first
    current = case.call("get", active)
    assert not state.cancels
    code, retry = case.service.execute("bob", False, "release", active["lease_id"],
                                       {"expected_version": current["version"]}, "second")
    assert (first["status"], current["state"], current["stale"], code) == (503, "running", False, 202)
    assert "release" in current["actions"]
    assert retry["state"] == "releasing" and retry["stale"]
    case = restart()
    pending = case.call("get", active)
    assert pending["stale"] and pending["state"] == "releasing"
    case.call("release", pending, status=409)
    case.call("create", status=409)
    state.phase = "CANCELLED"
    assert case.call("get", active)["state"] == "released"
    assert state.cancels == [active["job_id"]]
    assert sorted(n.action_payload["type"] for n in case.store.list_notifications("bob")) == [
        "lease.released", "lease.started",
    ]


@pytest.mark.parametrize("error, retryable", [(httpx.ConnectError, True), (httpx.ReadTimeout, False)])
def test_agent_cancel_delivery_evidence(commands, restart, monkeypatch, error, retryable):
    case, state = commands
    state.phase = "RUNNING"
    active = case.call("create", jupyter=False)
    node = case.config.nodes[0]
    node.agent_url = "http://testserver"
    node.agent_token_env = None
    attempts = []

    def post(url, **kwargs):
        assert url.endswith("/slurm/lease/cancel")
        attempts.append(url)
        raise error("Agent unavailable")

    monkeypatch.setattr(case.slurm._client, "post", post)
    monkeypatch.setattr(case.slurm, "lease_observe", lambda r: lease.local_action("observe", r))
    case.call("release", active, status=503)
    case = restart()
    current = case.call("get", active)
    assert current["stale"] is not retryable
    assert ("release" in current["actions"]) == retryable
    if not retryable:
        assert current["state"] == "releasing"
        case.call("release", current, status=409)
        state.phase = "TIMEOUT"
        assert case.call("get", current)["state"] == "expired"
    assert len(attempts) == 1


def test_undelivered_cancel_never_targets_recycled_job(commands, restart):
    case, state = commands
    state.phase = "RUNNING"
    active = case.call("create", jupyter=False)
    state.fail_exec = True
    case.call("release", active, status=503)
    case = restart()
    state.fail_exec = False
    jid, tag, submitted = state.jobs[0]
    state.jobs[0] = (jid, tag, (case.now + timedelta(seconds=1)).isoformat())
    mismatched = case.call("get", active)
    assert mismatched["stale"] and not mismatched["actions"]
    case.call("release", mismatched, status=409)
    case.call("create", status=409)
    assert not state.cancels
    state.jobs[0] = (jid, tag, submitted)
    state.phase = "TIMEOUT"
    assert case.call("get", active)["state"] == "expired"
    assert case.call("get", active)["state"] == "expired"
    assert sorted(n.action_payload["type"] for n in case.store.list_notifications("bob")) == [
        "lease.expired", "lease.started",
    ]
