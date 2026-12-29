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
        epilog="Examples: lab dev --gpus 1 --time 1h | lab dev list | lab dev --lease <id> | lab dev exec -- python train.py",
    )
    dev.add_argument("--node", help="Local workstation ID")
    dev.add_argument("--lease", dest="lease_id", help="Select a specific interactive lease ID")
    dev.add_argument(
        "--class", dest="lease_class", choices=["dev", "priority"],
        help="Select interactive lease class (dev or priority)",
    )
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
    dev.add_argument("dev_action", nargs="?", choices=["release", "jupyter", "exec", "auto-attach", "list"])
    dev.add_argument("command", nargs=argparse.REMAINDER)


def _payload(args, node, parse_walltime):
    count = 0 if args.cpu_only else args.gpus
    if count is None or count < 0 or not args.time:
        raise LabCliError("For a new lease specify --time and either --gpus N or --cpu-only.")
    minutes = parse_walltime(args.time)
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


def _row_class(row: dict) -> str:
    return row.get("lease_class") or ("priority" if row.get("qos") == "priority" else "dev")


def _format_lease_summary(row: dict) -> str:
    lclass = _row_class(row)
    res = "CPU-only" if row.get("gpu_count", 0) == 0 else f"{row['gpu_count']} GPU"
    dur = f"{row.get('duration_minutes')}m" if row.get("duration_minutes") else ""
    jid = f"Job #{row['job_id']}" if row.get("job_id") else "no job"
    state = row["state"]
    if row.get("stale") and state == "submitting":
        state = "submitting (verification pending)"
    elif row.get("stale"):
        state = f"{state} (stale)"
    wait = f" · {row['wait_reason']}" if row.get("wait_reason") else ""
    return f"{row['lease_id']} [{lclass}] {res} {dur} · {jid} · {state}{wait}".strip()


def _select_lease(matches: list[dict], *, lease_id: str | None, lease_class: str | None, action: str | None) -> dict:
    filtered = matches
    if lease_id:
        filtered = [row for row in filtered if row["lease_id"] == lease_id]
    if lease_class:
        filtered = [row for row in filtered if _row_class(row) == lease_class]
    if not filtered:
        raise LabCliError("No matching local interactive lease.")
    if len(filtered) == 1:
        return filtered[0]

    # Never choose the first record implicitly when multiple targets are eligible.
    if action in (None, "exec", "jupyter"):
        running = [row for row in filtered if row["state"] == "running" and not row.get("stale")]
        if len(running) == 1:
            return running[0]
    choices = "\n".join(f"  - {_format_lease_summary(row)}" for row in filtered)
    cmd = f"lab dev {action}" if action else "lab dev"
    raise LabCliError(
        "Multiple interactive leases match on this workstation. Select one explicitly with "
        f"`{cmd} --lease <id>` or `--class <dev|priority>`:\n{choices}"
    )


def _extract_post_action_selectors(
    action: str | None,
    raw_command: list[str],
    lease_id: str | None,
    lease_class: str | None,
) -> tuple[str | None, str | None, list[str]]:
    """Parse --lease / --class flags placed after dev_action (captured by REMAINDER)."""
    if not raw_command:
        return lease_id, lease_class, []
    remaining: list[str] = []
    i = 0
    stop_parsing = False
    while i < len(raw_command):
        token = raw_command[i]
        if stop_parsing:
            remaining.append(token)
            i += 1
            continue
        if token == "--":
            stop_parsing = True
            i += 1
            continue
        if token == "--lease":
            if i + 1 >= len(raw_command) or not raw_command[i + 1].strip():
                raise LabCliError("--lease requires a lease ID.")
            lease_id = raw_command[i + 1].strip()
            i += 2
            continue
        if token.startswith("--lease="):
            val = token.split("=", 1)[1].strip()
            if not val:
                raise LabCliError("--lease requires a lease ID.")
            lease_id = val
            i += 1
            continue
        if token == "--class":
            if i + 1 >= len(raw_command) or raw_command[i + 1] not in ("dev", "priority"):
                raise LabCliError("--class must be 'dev' or 'priority'.")
            lease_class = raw_command[i + 1]
            i += 2
            continue
        if token.startswith("--class="):
            val = token.split("=", 1)[1]
            if val not in ("dev", "priority"):
                raise LabCliError("--class must be 'dev' or 'priority'.")
            lease_class = val
            i += 1
            continue
        if action == "exec":
            # Once the command starts (without leading --), stop consuming flags.
            stop_parsing = True
        remaining.append(token)
        i += 1
    return lease_id, lease_class, remaining


def _session(args, client: LabApiClient, runner, out, parse_walltime):
    action = args.dev_action
    auto = action == "auto-attach"
    selected_lease_id, selected_class, command = _extract_post_action_selectors(
        action,
        list(args.command or []),
        getattr(args, "lease_id", None),
        getattr(args, "lease_class", None),
    )
    if command and action not in ("exec", "jupyter"):
        raise LabCliError("Use lab dev exec -- <command>.")
    if action == "jupyter" and command and command not in (["stop"], ["status"]):
        raise LabCliError(
            "Use 'lab dev jupyter' to start/show, 'lab dev jupyter status' to check, "
            "or 'lab dev jupyter stop' to stop Jupyter."
        )
    if action == "exec" and not command:
        raise LabCliError("Missing command after lab dev exec --")
    creating = any(v is not None for v in (
        args.gpus, args.time, args.cpus, args.mem, args.reason, args.earliest_start,
    )) or args.cpu_only or getattr(args, "jupyter", False) or args.no_jupyter or args.dry_run
    if creating and action:
        raise LabCliError("Creation options cannot be combined with a lease action.")
    if creating and (selected_lease_id or selected_class):
        raise LabCliError("Creation options cannot be combined with --lease or --class.")
    if args.dry_run:
        body = _payload(args, args.node or _local_node(client), parse_walltime)
        print(json.dumps(body), file=out)
        return 0
    if auto and (not client.token or os.getenv("LABRACK_NO_AUTO_ATTACH") == "1"
                 or not os.isatty(0) or not os.isatty(1) or os.getenv("SSH_ORIGINAL_COMMAND")):
        return 0
    if action not in ("release", "jupyter", "list") and any(os.getenv(k) for k in (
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

    if action == "list":
        if not matches:
            print(f"No active interactive leases on {node}.", file=out)
            return 0
        for row in matches:
            print(_format_lease_summary(row), file=out)
        return 0

    if auto:
        running_matches = [row for row in matches if row["state"] == "running" and not row.get("stale")]
        if len(running_matches) != 1:
            return 0
        lease = running_matches[0]
    elif creating and body:
        req_class = "priority" if (body["gpu_count"] > 1 or body["duration_minutes"] > 120) else "dev"
        same_class = [row for row in matches if _row_class(row) == req_class]
        if same_class:
            existing = same_class[0]
            if existing.get("stale") and existing["state"] == "submitting":
                raise LabCliError(
                    f"Lease {existing['lease_id']} ({req_class}) submission verification is pending. "
                    "Do not submit a duplicate request; ask an administrator to reconcile it."
                )
            raise LabCliError(
                f"A {req_class} lease already exists ({_format_lease_summary(existing)}). "
                f"Run `lab dev --lease {existing['lease_id']}` without creation options."
            )
        lease = client.request("POST", LEASES, json=body, idempotency_key=uuid4().hex)
    elif matches:
        lease = _select_lease(matches, lease_id=selected_lease_id, lease_class=selected_class, action=action)
    else:
        raise LabCliError("No local lease. Start one with lab dev --gpus 1 --time 1h or --cpu-only.")

    identity = lease["lease_id"]
    if not re.fullmatch("[a-zA-Z0-9_-]+", identity):
        raise LabCliError("Invalid lease identity.")
    target = LEASES + "/" + identity
    previous = None
    while True:
        if lease["lease_id"] != identity or lease["node_id"] != node or lease["owner_id"] != owner:
            raise LabCliError("Lease identity or state could not be verified.")
        if lease.get("stale"):
            if lease["state"] == "submitting":
                raise LabCliError(
                    f"Lease {identity} submission verification is pending. "
                    "Do not submit a duplicate request; ask an administrator to reconcile it."
                )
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
        message = f"{identity} [{_row_class(lease)}]: {state} {lease.get('wait_reason') or ''}".rstrip()
        if message != previous:
            print(message + " (Ctrl-C stops waiting only)", file=out, flush=True)
            previous = message
        time.sleep(3)
        lease = client.request("GET", target)

    job = _check_binding(lease)
    lease_class = _row_class(lease)
    if action == "jupyter":
        from labrack.session_runtime import ensure_jupyter_step, read_status, stop_jupyter

        if command == ["stop"]:
            info = stop_jupyter(identity, job)
            print("Jupyter:", info["jupyter_status"], file=out)
            return 0
        if command == ["status"]:
            info = read_status(identity, job)
        else:
            info = ensure_jupyter_step(identity, job, lease_class=lease_class)
        print("Jupyter:", info["jupyter_status"], info.get("jupyter_url") or info.get("reason", ""),
              file=out)
        return 0
    if creating and body and body.get("jupyter"):
        from labrack.session_runtime import ensure_jupyter_step

        info = ensure_jupyter_step(identity, job, lease_class=lease_class)
        print("Jupyter:", info["jupyter_status"], info.get("jupyter_url") or info.get("reason", ""),
              file=out)
    step = ["srun", "--jobid=" + job, "--overlap", "--nodes=1", "--ntasks=1"]
    if action == "exec":
        return runner(step + ["--", *command])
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
