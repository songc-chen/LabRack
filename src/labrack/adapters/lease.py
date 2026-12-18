"""Internal owner-local Slurm allocation primitive. No terminal owns the job."""

from __future__ import annotations

import math
import os
import shlex
import sys
from datetime import datetime, timedelta, timezone
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import ContextManager

from labrack.adapters.lease_activity import read_activity
from labrack.adapters.ports import AdapterError
from labrack.lease_readiness import ready_port

_NAME = "labrack-interactive"
_TAG = "labrack:interactive"


@dataclass(frozen=True)
class Allocation:
    job_id: str
    state: str


def _run(argv: list[str]) -> str:
    # Inherited filters can hide an existing allocation or redirect cancellation.
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("SBATCH_", "SQUEUE_", "SCANCEL_", "SACCT_"))
        and k not in {"SLURM_CLUSTERS", "SLURM_TIME_FORMAT", "TZ"}
    }
    result = subprocess.run(
        argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=30
    )
    if result.returncode:
        if argv[0] == "sudo":
            command = Path(argv[5]).name if len(argv) > 5 else "sbatch"
        else:
            command = Path(argv[0]).name
        code = "SLURM_COMMAND_FAILED"
        if command == "scontrol":
            command += " " + argv[1]
            code = "SLURM_UPDATE_FAILED"
        raise SchedulerFailure(command, result.returncode, result.stderr, code)
    return result.stdout


@contextmanager
def _owner_lock() -> Iterator[None]:
    """Serialize all cooperating processes for this Linux user on this node."""
    import fcntl
    import pwd

    directory = Path(pwd.getpwuid(os.geteuid()).pw_dir) / ".config" / "labrack"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "allocation.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


class LeaseAllocator:
    """Run on the target workstation as the mapped owner, never as the helper.

    The caller must bind command execution and locking to the same owner/node.
    Slurm owns queue position, walltime, expiry and process cleanup.
    """

    def __init__(
        self,
        run: Callable[[list[str]], str] = _run,
        lock: Callable[[], ContextManager[None]] = _owner_lock,
    ) -> None:
        self._run = run
        self._lock = lock

    def discover(self) -> Allocation | None:
        output = self._run([
            "squeue", "--local", "--me", "--noheader", "--states=all",
            f"--name={_NAME}", "--format=%i|%T|%k",
        ])
        found = None
        for line in output.splitlines():
            fields = line.split("|", 2)
            if len(fields) != 3:
                raise AdapterError("Incomplete Slurm allocation response")
            job_id, state, comment = fields
            if comment != _TAG:
                continue
            if state in {
                "COMPLETED", "CANCELLED", "FAILED", "TIMEOUT", "OUT_OF_MEMORY",
                "NODE_FAIL", "DEADLINE", "BOOT_FAIL", "PREEMPTED",
            }:
                continue
            if not job_id.isascii() or not job_id.isdecimal() or not state:
                raise AdapterError("Invalid Slurm allocation response")
            if found is not None:
                raise AdapterError("Multiple interactive allocations require reconciliation")
            found = Allocation(job_id, state)
        return found

    def create(self, *, gpus: int, minutes: int) -> str:
        """Submit only self-service work. Return the receipt, even before grant."""
        if (
            type(gpus) is not int or gpus not in (0, 1)
            or type(minutes) is not int or not 1 <= minutes <= 120
        ):
            raise AdapterError("Expected a self-service lease of 0–1 GPU and 1–120 minutes")
        with self._lock():
            if self.discover() is not None:
                raise AdapterError("An interactive allocation already exists")
            receipt = self._run([
                "sbatch", "--parsable", f"--job-name={_NAME}", f"--comment={_TAG}",
                "--qos=dev", "--gpus=1" if gpus else "--partition=cpu",
                f"--time={minutes}", "--output=/dev/null", "--wrap=exec sleep infinity",
            ])
            job_id = receipt.strip().partition(";")[0]
            if not job_id.isascii() or not job_id.isdecimal():
                raise AdapterError("Unknown submission outcome. Rediscover before retrying.")
            return job_id

    def release(self, job_id: str) -> None:
        with self._lock():
            current = self.discover()
            if current is None or current.job_id != job_id:
                raise AdapterError("No matching interactive allocation")
            self._run(["scancel", current.job_id])


class SchedulerFailure(AdapterError):
    """A command rejection with diagnostics for the authenticated caller."""

    def __init__(self, command, exit_code, raw_stderr, error_code="SLURM_COMMAND_FAILED", status=502):
        super().__init__(f"{command} exited {exit_code}: {raw_stderr}")
        self.command = command
        self.exit_code = exit_code
        self.raw_stderr = raw_stderr
        self.error_code = error_code
        self.status = status


def submission_rejected(failure: SchedulerFailure) -> bool:
    """Only explicit scheduler refusals establish that no job was accepted."""
    raw = (failure.raw_stderr or "").strip()
    reason = raw.removeprefix("sbatch: error: Batch job submission failed: ").removeprefix(
        "labrack-allocate: error: "
    )
    return failure.command in {"sbatch", "labrack-allocate"} and failure.exit_code == 1 and reason in {
        "Requested node configuration is not available",
        "Invalid qos specification",
        "Invalid account or account/partition combination specified",
        "Invalid partition name specified",
        "Job violates accounting/QOS policy (QOSMaxSubmitJobPerUserLimit)",
        "Job violates accounting/QOS policy (QOSMaxWallDurationPerJobLimit)",
    }


def cancel_not_sent() -> SchedulerFailure:
    # Use the existing agent failure envelope. No scheduler process exited.
    return SchedulerFailure("scancel", None, None, "CANCEL_NOT_SENT", 503)


def _utc(value: str) -> str:
    # Slurm timestamps without offsets are local to this node.
    return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat()


def _account(record):
    import pwd

    account = pwd.getpwnam(record["local_username"])
    if account.pw_uid < 1000 or account.pw_name != record["local_username"]:
        raise AdapterError("Invalid allocation owner")
    return account


def _minutes(value: str) -> int:
    days, _, clock = value.rpartition("-")
    fields = [int(x) for x in clock.split(":")]
    if len(fields) == 2:
        fields.insert(0, 0)
    hours, minutes, seconds = fields
    return int(days or 0) * 1440 + hours * 60 + minutes + int(seconds > 0)


def _snapshot(record, line):
    jid, user, name, submitted, state, started, limit, reason, tag = line.split("|", 8)
    if user != record["local_username"] or name != _NAME or tag != record["tag"]:
        return None
    if not jid.isascii() or not jid.isdecimal():
        raise AdapterError("Invalid allocation number")
    if record.get("job_id") and (
        record["job_id"] != jid or _utc(submitted) != _utc(record["submitted_at"])
    ):
        raise AdapterError("Allocation identity changed")
    return {
        "node_id": record["node_id"], "lease_id": record["lease_id"], "tag": tag,
        "job_id": jid, "local_username": user, "submitted_at": _utc(submitted),
        "state": state.split()[0], "wait_reason": reason,
        "started_at": _utc(started) if state == "RUNNING" else None,
        "duration_minutes": _minutes(limit),
    }


def _observe(record):
    rows = _run([
        "squeue", "--local", "--noheader", "--states=all", f"--name={_NAME}",
        f"--user={record['local_username']}", "--format=%i|%u|%j|%V|%T|%S|%l|%r|%k",
    ])
    matches = [obs for line in rows.splitlines() if (obs := _snapshot(record, line))]
    if not matches and record.get("job_id"):
        # Queue absence alone is never terminal. Accept only bound accounting evidence.
        rows = _run([
            "sacct", "-X", "-n", "-P", "-j", record["job_id"], "-o",
            "JobIDRaw,User,JobName,Submit,State,Start,Timelimit,Reason,Comment",
        ])
        for line in rows.splitlines():
            obs = _snapshot(record, line)
            if obs and obs["state"] in {
                "COMPLETED", "CANCELLED", "FAILED", "TIMEOUT", "OUT_OF_MEMORY",
                "NODE_FAIL", "BOOT_FAIL", "DEADLINE", "PREEMPTED",
            }:
                matches.append(obs)
    if len(matches) > 1:
        raise AdapterError("Ambiguous allocation binding")
    return matches[0] if matches else None


def _allocate_binary() -> str:
    return os.environ.get("LABRACK_ALLOCATE_BIN", "/usr/local/bin/labrack-allocate")


def _submit(record):
    account = _account(record)
    if record.get("job_id") or record.get("submitted_at") or _observe(record):
        raise AdapterError("Submission already bound")
    priority = record["qos"] == "priority"
    duration = record["duration_minutes"]
    gpu_count = int(record.get("gpu_count") or 0)
    # Post-approval hold -> scontrol update -> release:
    # Regular users never hold 'priority' QOS in slurmdbd, so approved leases
    # submit held (priority=0) on 'dev' within self-service bounds and are
    # promoted immediately by admin scontrol update before release.
    initial_duration = min(duration, 120) if priority else duration
    initial_gpus = min(gpu_count, 1) if priority else gpu_count
    args = [
        "sudo", "-n", "-H", "-u", account.pw_name, _allocate_binary(),
        f"--job-name={_NAME}", f"--comment={record['tag']}",
        f"--work-dir={account.pw_dir}",
        f"--partition={record['partition']}",
        "--qos=dev",
        f"--time={initial_duration}",
    ]
    if record.get("earliest_start"):
        start = datetime.fromisoformat(record["earliest_start"]).astimezone()
        if start > datetime.now().astimezone():
            if start.microsecond:
                start += timedelta(seconds=1)
            args.append(f"--begin={int(start.timestamp())}")
    if priority:
        args.append("--hold")
    if initial_gpus:
        args.append(f"--gpus={initial_gpus}")
    if record.get("cpus"):
        args.append(f"--cpus={record['cpus']}")
    if record.get("mem_gb") and not (record.get("shared_ram_mode") and gpu_count > 0):
        args.append(f"--mem-mb={math.ceil(record['mem_gb'] * 1024)}")
    jid = _run(args).strip().partition(";")[0]
    try:
        obs = _observe(record)
        if not obs or jid != obs["job_id"]:
            raise AdapterError("Submission requires reconciliation")
        if priority:
            if obs["state"] != "PENDING":
                raise AdapterError("Expected a held allocation")
            bound = dict(record, job_id=jid, submitted_at=obs["submitted_at"])
            update_cmd = [
                "scontrol", "update", f"JobId={jid}",
                "QOS=priority", f"TimeLimit={duration}",
            ]
            if gpu_count > initial_gpus:
                update_cmd.append(f"Partition={record['partition']}")
                update_cmd.append(f"TresPerNode=gres/gpu:{gpu_count}")
            try:
                _run(update_cmd)
                promoted = _observe(bound)
                if not promoted or promoted["state"] != "PENDING" or promoted["duration_minutes"] != duration:
                    raise AdapterError("Unconfirmed held allocation")
                _run(["scontrol", "release", jid])
            except (SchedulerFailure, AdapterError):
                # Best-effort cleanup of the held job so failed promotion never strands a slot.
                try:
                    _run(["scancel", jid])
                except Exception:
                    pass
                raise
            obs = _observe(bound)
        if obs and obs["state"] == "RUNNING" and record.get("jupyter"):
            _ensure_jupyter_step(account, obs["lease_id"], obs["job_id"])
        return obs
    except SchedulerFailure as exc:
        # Submission already succeeded. Do not mark the slot free on promotion failure.
        raise AdapterError("Accepted job requires reconciliation") from exc


def _launch_jupyter_step(account, lease_id: str, job_id: str) -> None:
    """Launch a detached overlapping Slurm step to run the lease's Jupyter server."""
    subprocess.Popen(
        [
            "sudo", "-n", "-H", "-u", account.pw_name,
            "srun", f"--jobid={job_id}", "--overlap", "--nodes=1", "--ntasks=1",
            "--immediate=5", sys.executable, "-m", "labrack.session_runtime",
            "--lease-id", lease_id,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _ensure_jupyter_step(account, lease_id: str, job_id: str) -> None:
    """Idempotently start Jupyter inside a running allocation if not already ready."""
    try:
        if ready_port(account.pw_uid, lease_id, job_id) is not None:
            return
        _launch_jupyter_step(account, lease_id, job_id)
    except (AdapterError, OSError, KeyError, ImportError):
        pass  # Optional Jupyter launch cannot invalidate scheduler evidence.


def _with_readiness(record, obs):
    if obs and obs["state"] == "RUNNING" and record.get("jupyter"):
        try:
            uid = _account(record).pw_uid
            obs["jupyter_port"] = ready_port(uid, obs["lease_id"], obs["job_id"])
        except (AdapterError, OSError, KeyError, ImportError):
            pass  # Optional readiness cannot invalidate scheduler evidence.
    return obs


def local_action(action: str, record: dict, minutes: int | None = None):
    """Operator-side dispatch after node, mapping and agent authentication."""
    if record["tag"] != "labrack:lease:" + record["lease_id"]:
        raise AdapterError("Invalid lease tag")
    try:
        if action == "submit":
            return _with_readiness(record, _submit(record))
        if action == "contested":
            # Both partitions share host CPU and memory. Unknown demand requires review.
            return bool(_run(["squeue", "--local", "-h", "-t", "PENDING", "-o", "%i"]).strip())
        try:
            obs = _observe(record)
        except SchedulerFailure:
            raise  # Preserve the original query diagnostics.
        except (AdapterError, KeyError, TypeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
            if action == "cancel":
                raise cancel_not_sent() from exc
            raise
        if action == "observe":
            return _with_readiness(record, obs)
        if action == "activity":
            if not obs or obs["state"] != "RUNNING" or not record.get("job_id"):
                return None
            sample = read_activity(obs["job_id"], record["gpu_count"], record["node_gpu_count"])
            if sample is not None and _observe(record) == obs:
                return dict(obs, activity=sample)
            return None
        if not obs or not record.get("job_id") or not record.get("submitted_at"):
            if action == "cancel":
                raise cancel_not_sent()
            raise AdapterError("Missing allocation binding")
        jid = obs["job_id"]
        if action == "cancel" and obs["state"] in {"RUNNING", "PENDING"}:
            try:
                _run(["scancel", jid])
            except (FileNotFoundError, PermissionError) as exc:
                raise cancel_not_sent() from exc
        elif action == "update" and obs["state"] == "RUNNING":
            if type(minutes) is not int or not 1 <= minutes <= 10080:
                raise AdapterError("Invalid allocation duration")
            end = datetime.fromisoformat(obs["started_at"]) + timedelta(minutes=minutes)
            if end <= datetime.now(timezone.utc) or obs["duration_minutes"] != record["duration_minutes"]:
                raise AdapterError("Allocation deadline changed or elapsed")
            _run(["scontrol", "update", f"JobId={jid}", f"TimeLimit={minutes}"])
        else:
            raise AdapterError("Allocation is no longer actionable")
    except (KeyError, TypeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        raise AdapterError("Missing or invalid scheduler evidence") from exc
