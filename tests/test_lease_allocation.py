"""Exercise the owner-local adapter against an independent Slurm command fake."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock

import pytest

from labrack.adapters.lease import Allocation, LeaseAllocator
from labrack.adapters.ports import AdapterError


class FakeSlurm:
    """One independent controller with a clock in minutes and owner-scoped clients."""

    def __init__(self):
        self.jobs = {}
        self.locks = {}
        self.now = 0
        self.offline = False
        self.drop_receipt = False

    def connect(self, owner):
        lock = self.locks.setdefault(owner, Lock())
        return LeaseAllocator(lambda args: self.run(owner, args), lambda: lock)

    def grant(self, job_id):
        job = self.jobs[job_id]
        job["state"] = "RUNNING"
        job["end"] = self.now + int(job["--time"])

    def advance(self, minutes):
        self.now += minutes
        for job in self.jobs.values():
            if job["state"] == "RUNNING" and job["end"] <= self.now:
                job["state"] = "TIMEOUT"

    def run(self, owner, args):
        cmd, *flags = args
        opts = dict(arg.split("=", 1) for arg in flags if "=" in arg)
        if cmd == "squeue":
            if self.offline:
                raise AdapterError("Controller unavailable")
            assert {"--me", "--local", "--noheader", "--states=all"} <= set(flags)
            assert opts["--format"] == "%i|%T|%k|%q"
            return "".join(
                f"{jid}|{j['state']}|{j['--comment']}|{j.get('--qos', 'dev')}\n"
                for jid, j in self.jobs.items()
                if j["owner"] == owner and j["--job-name"] == opts["--name"]
            )
        if cmd == "sbatch":
            assert "--parsable" in flags
            assert "--wait" not in flags
            jid = str(100 + len(self.jobs))
            self.jobs[jid] = dict(opts, owner=owner, state="PENDING")
            if self.drop_receipt:
                raise ConnectionError("Lost reply after acceptance")
            return f"{jid};cluster\n"
        assert cmd == "scancel"
        job = self.jobs[flags[0]]
        assert job["owner"] == owner
        job["state"] = "CANCELLED"
        return ""


@pytest.mark.parametrize("gpus", [0, 1])
def test_disconnect_rediscover_release_and_stale_retry(gpus):
    slurm = FakeSlurm()
    slurm.drop_receipt = True
    with pytest.raises(ConnectionError):
        slurm.connect("a").create(gpus=gpus, minutes=120)
    slurm.drop_receipt = False
    pending = slurm.connect("a").discover()
    assert pending == Allocation("100", "PENDING")
    job = slurm.jobs[pending.job_id]
    assert job["--comment"] == "labrack:interactive"
    assert job["--job-name"] == "labrack-interactive"
    assert job["--wrap"] == "exec sleep infinity"
    assert job["--qos"] == "dev"
    if gpus:
        assert job["--gpus"] == "1"
    else:
        assert job["--partition"] == "cpu" and "--gpus" not in job
    slurm.grant("100")
    assert slurm.connect("a").discover() == Allocation("100", "RUNNING")
    slurm.connect("a").release("100")
    assert slurm.connect("a").discover() is None
    replacement = slurm.connect("a").create(gpus=1, minutes=5)
    with pytest.raises(AdapterError):
        slurm.connect("a").release("100")
    assert slurm.jobs[replacement]["state"] == "PENDING"
    slurm.connect("a").release(replacement)
    assert slurm.connect("a").discover() is None


def test_racing_clients_and_grant_relative_expiry():
    slurm = FakeSlurm()
    start = Barrier(8)

    def submit(_):
        client = slurm.connect("a")
        start.wait()
        try:
            return client.create(gpus=1, minutes=10)
        except AdapterError as exc:
            assert "already exists" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(submit, range(8))).count("100") == 1
    assert len(slurm.jobs) == 1
    slurm.advance(60)
    assert slurm.connect("a").discover().state == "PENDING"
    slurm.grant("100")
    slurm.advance(9)
    with pytest.raises(AdapterError, match="already exists"):
        slurm.connect("a").create(gpus=0, minutes=1)
    slurm.advance(1)
    assert slurm.connect("a").discover() is None
    assert slurm.connect("a").create(gpus=1, minutes=1) == "101"


def test_node_owner_batch_and_approved_lease_isolation():
    first, second = FakeSlurm(), FakeSlurm()
    a = first.connect("a")
    first.run("a", ["sbatch", "--parsable", "--job-name=labrack-interactive",
                    "--comment=batch", "--qos=dev"])
    first.run("a", ["sbatch", "--parsable", "--job-name=batch",
                    "--comment=labrack:interactive", "--qos=priority"])
    assert a.discover() is None
    jid = a.create(gpus=1, minutes=5)
    first.jobs[jid]["--qos"] = "priority"
    # While priority is PENDING, self-service dev is admitted alongside it.
    dev_jid = a.create(gpus=0, minutes=10)
    assert len(a.discover_all()) == 2
    a.release(dev_jid)
    assert a.discover().job_id == jid
    # Once priority is RUNNING, a new self-service dev is refused.
    first.grant(jid)
    with pytest.raises(AdapterError, match="already running"):
        a.create(gpus=0, minutes=10)
    b = first.connect("b")
    other = b.create(gpus=1, minutes=10)
    with pytest.raises(AdapterError):
        b.release(jid)
    second.connect("a").create(gpus=1, minutes=10)
    a.release(jid)
    assert b.discover().job_id == other
    assert second.connect("a").discover().state == "PENDING"
    assert first.jobs[other]["state"] == "PENDING"


def test_unknown_and_ambiguous_states_block_mutation():
    slurm = FakeSlurm()
    client = slurm.connect("a")
    slurm.offline = True
    with pytest.raises(AdapterError, match="unavailable"):
        client.create(gpus=1, minutes=1)
    assert not slurm.jobs
    slurm.offline = False
    jid = client.create(gpus=1, minutes=1)
    slurm.jobs["101"] = slurm.jobs[jid].copy()
    with pytest.raises(AdapterError, match="Multiple"):
        client.discover()
    with pytest.raises(AdapterError, match="already exists"):
        client.create(gpus=0, minutes=5)
    assert slurm.jobs[jid]["state"] == "PENDING"


@pytest.mark.parametrize("gpus, minutes", [(2, 1), (-1, 1), (1, 121), (1, 0)])
def test_no_implicit_approval(gpus, minutes):
    slurm = FakeSlurm()
    with pytest.raises(AdapterError):
        slurm.connect("a").create(gpus=gpus, minutes=minutes)
    assert not slurm.jobs


def test_inherited_filters_cannot_hide_or_redirect_work(monkeypatch):
    import subprocess

    filters = ("SQUEUE_PARTITION", "SCANCEL_USER", "SLURM_CLUSTERS", "SBATCH_WAIT")
    for key in filters:
        monkeypatch.setenv(key, "unwanted")

    def run(args, **options):
        assert not set(filters).intersection(options["env"])
        assert options["stdin"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(args, 1, "", "controller unavailable")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(AdapterError, match="controller unavailable"):
        LeaseAllocator().discover()
