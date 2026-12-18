"""Owner-only lease actions and local, non-owning Slurm steps."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
import re
import socket
import subprocess
import time
from uuid import uuid4

from labrack.client import LabApiClient, LabCliError

LEASES = "/api/v1/leases"
PENDING = {"queued", "submitting", "awaiting_approval"}
ACTIVE = PENDING | {"running", "releasing"}


def add_dev_parser(subparsers, common):
    dev = subparsers.add_parser(
        "dev", parents=[common], help="Reconnect or request a persistent interactive lease",
        description="Exit detaches. Only 'lab dev release' ends the lease early.",
        epilog="Examples: lab dev --gpus 1 --time 1h | lab dev exec -- python train.py",
    )
    dev.add_argument("--node", help="Local workstation ID")
    mode = dev.add_mutually_exclusive_group()
    mode.add_argument("--gpus", type=int, help="GPU count (0 for CPU only)")
    mode.add_argument("--cpu-only", action="store_true")
    dev.add_argument("--time", help="Requested duration, e.g. 30m or 2h")
    dev.add_argument("--cpus", type=int, help="CPU cores")
    dev.add_argument("--mem", type=int, help="Host RAM in GB")
    dev.add_argument("--reason", help="Required above one GPU or two hours")
    dev.add_argument("--earliest-start", help="ISO timestamp with UTC offset")
    jup = dev.add_mutually_exclusive_group()
    jup.add_argument("--jupyter", action="store_true", help="Start Jupyter on creation (off by default)")
    jup.add_argument("--no-jupyter", action="store_true", help="Skip Jupyter on creation (default)")
    dev.add_argument("--dry-run", action="store_true", help="Preview a request without submitting")
    dev.add_argument("dev_action", nargs="?", choices=["release", "jupyter", "exec", "auto-attach"])
    dev.add_argument("command", nargs=argparse.REMAINDER)


def _payload(args, node, parse_walltime):
    count = 0 if args.cpu_only else args.gpus
    if count is None or count < 0 or not args.time:
        raise LabCliError("For a new lease specify --time and either --gpus N or --cpu-only.")
    minutes = parse_walltime(args.time)
    if minutes > 10080:
        raise LabCliError("Lease duration cannot exceed seven days.")
    if (minutes > 120 or count > 1) and not (args.reason or "").strip():
        raise LabCliError("Above one GPU or two hours, supply --reason for approval.")
    body = dict(node_id=node, gpu_count=count, cpu_only=count == 0,
                duration_minutes=minutes, jupyter=bool(getattr(args, "jupyter", False)) and not args.no_jupyter)
    for key, value in (("cpus", args.cpus), ("mem_gb", args.mem)):
        if value is not None:
            if value <= 0:
                raise LabCliError(f"{key} must be positive.")
            body[key] = value
    if args.reason:
        body["reason"] = args.reason
    if args.earliest_start:
        if datetime.fromisoformat(args.earliest_start).tzinfo is None:
            raise LabCliError("Include a UTC offset in --earliest-start.")
        body["earliest_start"] = args.earliest_start
    return body


def _local_node(client):
    # Never infer locality from a saved submission target or a one-node fleet.
    host = socket.gethostname().lower().split(".")[0]
    matches = [
        node["node_id"] for node in client.get_fleet()["nodes"]
        if any((node.get(k) or "").lower().split(".")[0] == host
               for k in ("hostname", "slurm_node", "node_id"))
    ]
    if len(matches) != 1:
        raise LabCliError("Cannot identify a unique local workstation. Check the fleet hostname.")
    return matches[0]


def _check_binding(lease):
    """Match the local Unix owner, live job, tag and original scheduler submission."""
    job = str(lease["job_id"])
    if os.environ.get("SLURM_CLUSTERS"):
        raise LabCliError("Unset SLURM_CLUSTERS before attaching to a local job.")
    if not re.fullmatch("[0-9]+", job):
        raise LabCliError("Invalid job ID.")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("SQUEUE_") and k not in ("SLURM_CLUSTERS", "SLURM_TIME_FORMAT")}
    result = subprocess.run(
        ["squeue", "--local", "--me", "--noheader", "--jobs=" + job, "--format=%i|%U|%T|%j|%k|%V"],
        env=env, capture_output=True, text=True, timeout=2,
    )
    if result.returncode:
        raise LabCliError(f"squeue exited {result.returncode}: {result.stderr.strip()}")
    prefix = f"{job}|{os.getuid()}|RUNNING|labrack-interactive|labrack:lease:{lease['lease_id']}|"
    line = result.stdout.strip()
    if not line.startswith(prefix) or "\n" in line:
        raise LabCliError("No matching local running interactive allocation.")
    submitted = datetime.fromisoformat(lease["submitted_at"])
    observed = datetime.fromisoformat(line[len(prefix):])
    if submitted.timestamp() != observed.timestamp():
        raise LabCliError("The job submission time changed. Recheck the lease.")
    return job


def _session(args, client: LabApiClient, runner, out, parse_walltime):
    action = args.dev_action
    auto = action == "auto-attach"
    if args.command and action not in ("exec", "jupyter"):
        raise LabCliError("Use lab dev exec -- <command>.")
    if action == "jupyter" and args.command and args.command not in (["stop"], ["status"]):
        raise LabCliError(
            "Use 'lab dev jupyter' to start/show, 'lab dev jupyter status' to check, "
            "or 'lab dev jupyter stop' to stop Jupyter."
        )
    if action == "exec" and not args.command:
        raise LabCliError("Missing command after lab dev exec --")
    creating = any(v is not None for v in (
        args.gpus, args.time, args.cpus, args.mem, args.reason, args.earliest_start,
    )) or args.cpu_only or getattr(args, "jupyter", False) or args.no_jupyter or args.dry_run
    if creating and action:
        raise LabCliError("Creation options cannot be combined with a lease action.")
    if args.dry_run:
        body = _payload(args, args.node or _local_node(client), parse_walltime)
        print(json.dumps(body), file=out)
        return 0
    if auto and (not client.token or os.getenv("LABRACK_NO_AUTO_ATTACH") == "1"
                 or not os.isatty(0) or not os.isatty(1) or os.getenv("SSH_ORIGINAL_COMMAND")):
        return 0
    if action not in ("release", "jupyter") and any(os.getenv(k) for k in (
        "SLURM_JOB_ID", "SLURM_JOBID", "LABRACK_DEV_ATTACHED",
    )):
        raise LabCliError("Already inside an allocation. Exit before reconnecting.")
    node = _local_node(client)
    if args.node and args.node != node:
        raise LabCliError(f"Run lab dev on the target workstation: ssh {args.node}")
    body = _payload(args, node, parse_walltime) if creating else None
    me = client.get_auth_me()
    owner = (me.get("user") or {}).get("user_id")
    if not me.get("authenticated") or not owner:
        raise LabCliError("Sign in with a personal CLI token before using lab dev.")
    rows = client.request("GET", LEASES)
    if isinstance(rows, dict):
        rows = rows["leases"]
    matches = [row for row in rows if row["owner_id"] == owner
               and row["node_id"] == node and row["state"] in ACTIVE]
    if len(matches) > 1:
        raise LabCliError("Multiple leases match. Ask an administrator to reconcile them.")
    if matches:
        lease = matches[0]
        if creating:
            raise LabCliError("Lease already exists. Run lab dev without creation options.")
    elif body:
        lease = client.request("POST", LEASES, json=body, idempotency_key=uuid4().hex)
    else:
        raise LabCliError("No local lease. Start one with lab dev --gpus 1 --time 1h or --cpu-only.")

    identity = lease["lease_id"]
    if not re.fullmatch("[a-zA-Z0-9_-]+", identity):
        raise LabCliError("Invalid lease identity.")
    target = LEASES + "/" + identity
    previous = None
    while True:
        if (lease["lease_id"] != identity or lease["node_id"] != node
                or lease["owner_id"] != owner or lease.get("stale")):
            raise LabCliError("Lease identity or state could not be verified.")
        state = lease["state"]
        if action == "release":
            result = client.request("POST", target + "/release",
                                    json={"expected_version": lease["version"]},
                                    idempotency_key=uuid4().hex)
            print(f"Lease {identity}: {result['state']}", file=out)
            return 0
        if state == "running":
            break
        if state not in PENDING or action:
            raise LabCliError(f"Lease {identity}: {state}.")
        message = f"{identity}: {state} {lease.get('wait_reason') or ''}".rstrip()
        if message != previous:
            print(message + " (Ctrl-C stops waiting only)", file=out, flush=True)
            previous = message
        time.sleep(3)
        lease = client.request("GET", target)

    job = _check_binding(lease)
    if action == "jupyter":
        from labrack.session_runtime import ensure_jupyter_step, read_status, stop_jupyter

        if args.command == ["stop"]:
            info = stop_jupyter(identity, job)
            print("Jupyter:", info["jupyter_status"], file=out)
            return 0
        if args.command == ["status"]:
            info = read_status(identity, job)
        else:
            info = ensure_jupyter_step(identity, job)
        print("Jupyter:", info["jupyter_status"], info.get("jupyter_url") or info.get("reason", ""),
              file=out)
        return 0
    if creating and body and body.get("jupyter"):
        from labrack.session_runtime import ensure_jupyter_step

        info = ensure_jupyter_step(identity, job)
        print("Jupyter:", info["jupyter_status"], info.get("jupyter_url") or info.get("reason", ""),
              file=out)
    step = ["srun", "--jobid=" + job, "--overlap", "--nodes=1", "--ntasks=1"]
    if action == "exec":
        return runner(step + ["--", *args.command])
    return runner(step + ["--immediate=1", "--pty", "env", "LABRACK_DEV_ATTACHED=1", "bash", "-i"])


def handle_dev(args, client, runner, out, err, parse_walltime):
    try:
        return _session(args, client, runner, out, parse_walltime)
    except KeyboardInterrupt:
        print("Disconnected. Run lab dev to check the lease.", file=err)
        return 130
    except (LabCliError, OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
        if args.dev_action == "auto-attach":
            return 0
        message = f"Cannot use interactive lease: {exc}"
        print(message, file=err, end="" if message.endswith("\n") else "\n")
        return 1
