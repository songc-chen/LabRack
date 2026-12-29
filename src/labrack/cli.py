"""Ergonomic `lab` CLI entrypoint for researchers (#05)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

from labrack.client import (
    AssertionProvider,
    DEFAULT_PEERCRED_SOCKET,
    LabApiClient,
    LabApiError,
    LabCliError,
    LabHelperOfflineError,
    acquire_os_assertion,
    load_cli_config,
    save_cli_config,
    save_mcp_token,
    save_token,
)
from labrack.commands_coord import register_coord_commands
from labrack.commands_dev import add_dev_parser, handle_dev
from labrack.commands_mcp import add_mcp_parser, ensure_cli_auth, handle_mcp
from labrack.duration import format_minutes

ClientFactory = Callable[[Optional[str], Optional[str]], LabApiClient]
SubprocessRunner = Callable[[List[str]], int]
SubcommandRegistrar = Callable[[argparse._SubParsersAction], None]

_EXTRA_REGISTRARS: List[SubcommandRegistrar] = []
_COMPACT_DURATION = re.compile(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?", re.IGNORECASE)


def register_command_group(registrar: SubcommandRegistrar) -> None:
    """Allow extension modules (e.g. M5/M7b `yield`/`swap`) to register subcommands."""
    if registrar not in _EXTRA_REGISTRARS:
        _EXTRA_REGISTRARS.append(registrar)


def parse_walltime(raw: str) -> int:
    """Parse human walltime (`30m`, `1h`, `12h`, `2d`, `1h30m`, `HH:MM:SS`, `D-HH:MM:SS`) into minutes."""
    text = raw.strip().lower()
    if not text:
        raise ValueError("Walltime cannot be empty")

    if text.isdigit():
        mins = int(text)
        if mins < 1:
            raise ValueError("Walltime must be >= 1 minute")
        return mins

    # Slurm D-HH:MM:SS or HH:MM:SS
    slurm_match = re.fullmatch(
        r"(?:(\d+)-)?(\d{1,2}):(\d{2})(?::(\d{2}))?", text
    )
    if slurm_match:
        days = int(slurm_match.group(1) or 0)
        hours = int(slurm_match.group(2))
        minutes = int(slurm_match.group(3))
        seconds = int(slurm_match.group(4) or 0)
        total = days * 1440 + hours * 60 + minutes + (1 if seconds > 0 else 0)
        if total < 1:
            raise ValueError("Walltime must be >= 1 minute")
        return total

    # Compact duration tokens: e.g. 2d, 12h, 30m, 1h30m
    token_match = _COMPACT_DURATION.fullmatch(text)
    if token_match and any(token_match.groups()):
        days = int(token_match.group(1) or 0)
        hours = int(token_match.group(2) or 0)
        minutes = int(token_match.group(3) or 0)
        total = days * 1440 + hours * 60 + minutes
        if total < 1:
            raise ValueError("Walltime must be >= 1 minute")
        return total

    raise ValueError(
        f"Unrecognized walltime '{raw}'. Examples: 30m, 1h, 12h, 2d, 01:00:00"
    )


def format_slurm_time(minutes: int) -> str:
    """Format integer minutes into Slurm `HH:MM:SS` or `D-HH:MM:SS`."""
    days, rem = divmod(max(1, minutes), 1440)
    hours, mins = divmod(rem, 60)
    if days > 0:
        return f"{days}-{hours:02d}:{mins:02d}:00"
    return f"{hours:02d}:{mins:02d}:00"


def _node_matches_identifier(node: Dict[str, Any], candidate: str) -> bool:
    """Check whether a candidate hostname/node token matches a fleet node entry."""
    target = candidate.strip().lower()
    if not target:
        return False
    target_short = target.split(".")[0]
    for field in ("node_id", "hostname", "slurm_node"):
        raw_val = node.get(field)
        if not raw_val:
            continue
        val = str(raw_val).strip().lower()
        if not val:
            continue
        if val == target or val == target_short or val.split(".")[0] == target_short:
            return True
    return False


def detect_local_node(
    fleet_nodes: Sequence[Dict[str, Any]],
    *,
    configured_node: Optional[str] = None,
) -> Optional[str]:
    """Detect which configured workstation this CLI session is running on."""
    env_local = (
        os.environ.get("LABRACK_LOCAL_NODE")
        or os.environ.get("LABRACK_NODE")
        or os.environ.get("LABGPU_LOCAL_NODE")
        or os.environ.get("LABGPU_NODE")
    )
    if env_local:
        for node in fleet_nodes:
            if _node_matches_identifier(node, env_local):
                return str(node["node_id"])
        return env_local

    if configured_node:
        for node in fleet_nodes:
            if _node_matches_identifier(node, configured_node):
                return str(node["node_id"])

    full_host = socket.gethostname().strip().lower()
    for node in fleet_nodes:
        if _node_matches_identifier(node, full_host):
            return str(node["node_id"])

    if len(fleet_nodes) == 1:
        return str(fleet_nodes[0]["node_id"])

    return None


def compute_proportional_resources(
    node_view: Dict[str, Any],
    gpu_count: int,
    *,
    cpus: Optional[int] = None,
    mem_gb: Optional[float] = None,
) -> Tuple[int, float]:
    """Compute default CPU/RAM mirroring Slurm 23.11 slurm.conf with explicit override support."""
    host = node_view["host_resources"]
    alloc_cpus = int(host["allocatable_cpus"])
    alloc_mem_gb = float(host["allocatable_mem_gb"])
    total_gpus = max(1, int(node_view["gpu_count"]))

    default_cpus_per_gpu = int(
        node_view.get("default_cpus_per_gpu")
        or max(1, (alloc_cpus * 80 // 100) // total_gpus)
    )
    default_mem_per_gpu = float(
        node_view.get("default_mem_gb_per_gpu")
        or max(1, (int(alloc_mem_gb) * 80 // 100) // total_gpus)
    )
    default_mem_per_cpu = float(
        node_view.get("default_mem_gb_per_cpu")
        or round(max(0.5, alloc_mem_gb / max(1, alloc_cpus)), 2)
    )

    if gpu_count == 0:
        cpu_max = int(
            node_view.get("cpu_partition_max_cpus")
            or max(1, (alloc_cpus * 45) // 100)
        )
        mem_max = float(
            node_view.get("cpu_partition_max_mem_gb")
            or round(max(1.0, alloc_mem_gb * 0.45), 1)
        )
        resolved_cpus = cpus if cpus is not None else min(4, cpu_max)
        resolved_mem = (
            float(mem_gb)
            if mem_gb is not None
            else min(mem_max, round(resolved_cpus * default_mem_per_cpu, 1))
        )
        return resolved_cpus, resolved_mem

    resolved_cpus = cpus if cpus is not None else default_cpus_per_gpu * gpu_count
    resolved_mem = (
        float(mem_gb)
        if mem_gb is not None
        else float(default_mem_per_gpu * gpu_count)
    )
    return resolved_cpus, resolved_mem


def _extract_partition(node_view: Dict[str, Any]) -> str:
    for preset in node_view.get("debug_command_presets", []):
        cmd = str(preset.get("slurm_command", ""))
        m = re.search(r"--partition=([^\s]+)", cmd)
        if m:
            return m.group(1)
    return str(node_view.get("partition") or "main")


def _extract_cpu_partition(node_view: Dict[str, Any]) -> str:
    return str(node_view.get("cpu_partition") or "cpu")


def _validate_node_bounds(
    node_view: Dict[str, Any],
    *,
    qos: str,
    gpu_count: int,
    cpus: int,
    mem_gb: float,
    walltime_minutes: int,
    min_vram_gb: Optional[float] = None,
    dev_qos_max_walltime_minutes: Optional[int] = None,
) -> Optional[str]:
    node_id = node_view["node_id"]
    max_gpus = int(node_view["gpu_count"])
    max_vram = float(node_view["gpu_vram_gb"])
    host = node_view["host_resources"]
    alloc_cpus = int(host["allocatable_cpus"])
    alloc_mem = float(host["allocatable_mem_gb"])

    if gpu_count < 0:
        return "Requested --gpus must be >= 0 (use 0 for CPU-only)."
    if gpu_count > max_gpus:
        return (
            f"Requested {gpu_count} GPUs exceeds {node_id} physical capacity "
            f"({max_gpus} GPUs). Reduce --gpus to <= {max_gpus}."
        )
    if gpu_count > 0 and min_vram_gb is not None and min_vram_gb > max_vram:
        return (
            f"Requested --min-vram {min_vram_gb:g} GB exceeds {node_id} per-GPU VRAM "
            f"({max_vram:g} GB {node_view.get('gpu_model', '')})."
        )
    if cpus > alloc_cpus:
        return (
            f"Requested {cpus} CPUs exceeds {node_id} allocatable CPU capacity "
            f"({alloc_cpus} cores). Reduce --cpus to <= {alloc_cpus}."
        )
    if mem_gb > alloc_mem:
        return (
            f"Requested {mem_gb:g} GB RAM exceeds {node_id} allocatable memory "
            f"({alloc_mem:g} GB). Reduce --mem to <= {alloc_mem:g}."
        )
    if gpu_count == 0:
        cpu_part = _extract_cpu_partition(node_view)
        cpu_max = node_view.get("cpu_partition_max_cpus")
        mem_max = node_view.get("cpu_partition_max_mem_gb")
        wall_max = int(node_view.get("cpu_partition_max_walltime_minutes") or 1440)
        if cpu_max is not None and cpus > int(cpu_max):
            return (
                f"Requested {cpus} CPUs exceeds {node_id} '{cpu_part}' partition ceiling "
                f"({int(cpu_max)} cores). Reduce --cpus to <= {int(cpu_max)}."
            )
        if mem_max is not None and mem_gb > float(mem_max):
            return (
                f"Requested {mem_gb:g} GB RAM exceeds {node_id} '{cpu_part}' partition ceiling "
                f"({float(mem_max):g} GB). Reduce --mem to <= {float(mem_max):g}."
            )
        if walltime_minutes > wall_max:
            return (
                f"Requested walltime {walltime_minutes}m exceeds {node_id} '{cpu_part}' partition limit "
                f"({wall_max}m / {wall_max // 60}h). Reduce --time to <= {wall_max}m."
            )
    if qos == "dev":
        if gpu_count not in (0, 1):
            return "Interactive dev QOS allows at most 1 GPU per job (0 for CPU-only, 1 for GPU)."
        dev_max = int(
            node_view.get("dev_qos_max_walltime_minutes")
            or dev_qos_max_walltime_minutes
            or 120
        )
        if walltime_minutes > dev_max:
            return (
                f"Walltime {walltime_minutes}m exceeds dev QOS limit ({dev_max}m). "
                "Use `labrack run` for longer jobs."
            )
    return None


def _default_subprocess_runner(argv: List[str]) -> int:
    proc = subprocess.run(argv, check=False)
    return int(proc.returncode)


def _fmt_mem(mem_gb: float) -> str:
    if float(mem_gb).is_integer():
        return f"{int(mem_gb)}G"
    return f"{mem_gb:g}G"


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def _handle_status(
    args: argparse.Namespace,
    client: LabApiClient,
    out: TextIO,
    err: TextIO,
) -> int:
    fleet = client.get_fleet()
    queue = client.get_queue(node_id=getattr(args, "node", None))

    me_user_id: Optional[str] = None
    if client.token:
        try:
            me = client.get_auth_me()
            if me.get("authenticated") and me.get("user"):
                me_user_id = me["user"]["user_id"]
        except LabApiError:
            pass

    fairshare_summary: Optional[str] = None
    if client.token:
        try:
            fs = client.get_fairshare_me()
            fairshare_summary = (
                fs.get("plain_language_summary")
                or fs.get("summary")
                or fs.get("explanation")
            )
        except LabApiError:
            pass

    if getattr(args, "json", False):
        out.write(
            json.dumps(
                {
                    "fleet": fleet,
                    "queue": queue,
                    "current_user_id": me_user_id,
                    "fairshare_summary": fairshare_summary,
                },
                indent=2,
            )
            + "\n"
        )
        return 0

    summary = fleet["summary"]
    out.write(
        f"Lab GPU Fleet: {summary['online_nodes']}/{summary['total_nodes']} nodes online | "
        f"{summary['free_gpus']}/{summary['total_gpus']} GPUs free | "
        f"{summary['running_jobs']} running, {summary['queued_jobs']} queued\n"
    )
    if fairshare_summary:
        out.write(f"Fairshare: {fairshare_summary}\n")

    node_filter = getattr(args, "node", None)
    mine_only = getattr(args, "mine", False)
    for node in fleet["nodes"]:
        if node_filter and node["node_id"] != node_filter:
            continue
        out.write(
            f"\n[{node['node_id']}] {node['display_name']} — "
            f"{node['health']} ({node['free_gpu_count']}/{node['gpu_count']} GPUs free)\n"
        )
        for job in node.get("running_jobs", []):
            is_mine = me_user_id is not None and job["owner"]["user_id"] == me_user_id
            if mine_only and not is_mine:
                continue
            tag = " [YOU]" if is_mine else ""
            out.write(
                f"  RUN #{job['job_id']}{tag} {job['owner']['display_name']} "
                f"({job['qos']}, {job['gpu_count']} GPU, "
                f"{job['elapsed_minutes']}/{job['walltime_limit_minutes']}m)\n"
            )
        for job in node.get("queue", []):
            is_mine = me_user_id is not None and job["owner"]["user_id"] == me_user_id
            if mine_only and not is_mine:
                continue
            tag = " [YOU]" if is_mine else ""
            pos = f"#{job['queue_position']}" if job.get("queue_position") else "-"
            fs_note = (
                f" — {job['fairshare_explanation']}"
                if job.get("fairshare_explanation")
                else ""
            )
            out.write(
                f"  PD  #{job['job_id']}{tag} {job['owner']['display_name']} "
                f"({job['qos']}, {job['gpu_count']} GPU, pos {pos}, "
                f"{job['state_explanation']['headline']}){fs_note}\n"
            )
    return 0


def _handle_run(
    args: argparse.Namespace,
    client: LabApiClient,
    subprocess_runner: SubprocessRunner,
    out: TextIO,
    err: TextIO,
) -> int:
    if args.time is None:
        err.write("Choose a time limit. For example, lab run --time 4h --gpus 1 -- python train.py\n")
        return 1
    if args.cpu_only:
        args.gpus = 0
    if args.gpus is None or args.gpus < 0:
        err.write("Choose --gpus N or --cpu-only. For example, lab run --time 30m --cpu-only -- hostname\n")
        return 1
    try:
        walltime_minutes = parse_walltime(args.time)
    except ValueError as exc:
        err.write(f"Error: {exc}\n")
        return 1

    cmd_tokens = list(args.command or [])
    if cmd_tokens and cmd_tokens[0] == "--":
        cmd_tokens = cmd_tokens[1:]
    command_str = shlex.join(cmd_tokens).strip() or None
    script_path = args.script.strip() if args.script else None

    if not script_path and not command_str:
        err.write(
            "Error: Provide a script via --script <path> or a command after `--` "
            "(e.g. `lab run --time 4h --gpus 1 -- python train.py`).\n"
        )
        return 1

    fleet = client.get_fleet()
    cli_cfg = load_cli_config()
    target_node = args.node or detect_local_node(
        fleet["nodes"], configured_node=cli_cfg.get("node_id")
    )
    if not target_node:
        known = ", ".join(n["node_id"] for n in fleet["nodes"])
        err.write(
            f"Error: Unable to auto-detect workstation. Pass --node <id> ({known}).\n"
        )
        return 1

    node_view = next(
        (n for n in fleet["nodes"] if n["node_id"] == target_node), None
    )
    if node_view is None:
        err.write(f"Error: Unknown workstation '{target_node}'.\n")
        return 1

    cpus, mem_gb = compute_proportional_resources(
        node_view, args.gpus, cpus=args.cpus, mem_gb=args.mem
    )
    bounds_err = _validate_node_bounds(
        node_view,
        qos=args.qos,
        gpu_count=args.gpus,
        cpus=cpus,
        mem_gb=mem_gb,
        walltime_minutes=walltime_minutes,
        min_vram_gb=args.min_vram,
        dev_qos_max_walltime_minutes=fleet.get("dev_qos_max_walltime_minutes"),
    )
    if bounds_err:
        err.write(f"Error: {bounds_err}\n")
        return 1

    work_dir = args.cwd or os.getcwd()

    if args.local or args.dry_run:
        partition = (
        _extract_cpu_partition(node_view)
        if args.gpus == 0
        else _extract_partition(node_view)
    )
        sbatch_argv = [
            "sbatch",
            f"--partition={partition}",
            f"--qos={args.qos}",
        ]
        if args.gpus > 0:
            sbatch_argv.append(f"--gpus={args.gpus}")
            if args.cpus is not None:
                sbatch_argv.append(f"--cpus-per-task={args.cpus}")
        else:
            sbatch_argv.append(f"--cpus-per-task={cpus}")
        if args.mem is not None:
            sbatch_argv.append(f"--mem={_fmt_mem(args.mem)}")
        sbatch_argv.extend(
            [
                f"--time={format_slurm_time(walltime_minutes)}",
                f"--chdir={work_dir}",
            ]
        )
        if script_path:
            sbatch_argv.append(script_path)
            if command_str:
                sbatch_argv.extend(cmd_tokens)
        elif command_str:
            sbatch_argv.append(f"--wrap={command_str}")

        if args.dry_run:
            out.write(
                f"[dry-run] Target {target_node} ({args.qos}): {args.gpus} GPU, "
                f"{cpus} vCPU, {_fmt_mem(mem_gb)} RAM, cwd={work_dir}\n"
            )
            out.write(" ".join(shlex.quote(tok) for tok in sbatch_argv) + "\n")
            return 0
        out.write(f"Resources: {args.gpus} GPU, {cpus} vCPU, {_fmt_mem(mem_gb)} RAM\n")
        out.flush()
        return subprocess_runner(sbatch_argv)

    payload: Dict[str, Any] = {
        "node_id": target_node,
        "qos": args.qos,
        "gpu_count": args.gpus,
        "cpus": args.cpus,
        "mem_gb": args.mem,
        "min_vram_gb": args.min_vram,
        "walltime_minutes": walltime_minutes,
        "work_dir": work_dir,
        "script_path": script_path,
        "command": command_str,
    }
    res = client.submit_job(payload)
    if warning := res.get("warning"):
        err.write(warning.rstrip("\n") + "\n")
    job = res["job"]
    out.write(
        f"Submitted #{job['job_id']} on {job['node_id']} as {res['local_username']} "
        f"({job['gpu_count']} GPU, {res['cpus']} vCPU, {res['mem_gb']:g} GB RAM, "
        f"qos={job['qos']})\n"
    )
    return 0


def _handle_cancel(
    args: argparse.Namespace,
    client: LabApiClient,
    out: TextIO,
    err: TextIO,
) -> int:
    node_id = args.node
    if not node_id:
        matches: List[str] = []
        try:
            my_jobs = client.get_my_jobs()
            matches = [
                j["node_id"]
                for j in my_jobs.get("jobs", [])
                if j["job_id"] == args.job_id
            ]
        except LabApiError:
            matches = []
        if not matches:
            queue = client.get_queue()
            matches = [
                j["node_id"]
                for j in queue.get("jobs", [])
                if j["job_id"] == args.job_id
            ]
        unique_nodes = list(dict.fromkeys(matches))
        if not unique_nodes:
            err.write(
                f"Error: Job #{args.job_id} was not found. Specify --node <node_id>.\n"
            )
            return 1
        if len(unique_nodes) > 1:
            err.write(
                f"Error: Job #{args.job_id} exists on multiple nodes ({', '.join(unique_nodes)}). "
                "Pass --node <node_id>.\n"
            )
            return 1
        node_id = unique_nodes[0]

    res = client.cancel_job(node_id, args.job_id)
    out.write(
        f"Cancelled job #{res['job_id']} on {res['node_id']} (audit={res['audit_id']})\n"
    )
    return 0


def _handle_inbox(
    args: argparse.Namespace,
    client: LabApiClient,
    out: TextIO,
    err: TextIO,
) -> int:
    if args.ack:
        client.mark_inbox_read(args.ack)
        out.write(f"Marked notification {args.ack} as read.\n")
        return 0
    if args.snooze:
        client.snooze_inbox(args.snooze)
        out.write(f"Snoozed notification {args.snooze}.\n")
        return 0
    if args.dismiss:
        client.dismiss_inbox(args.dismiss)
        out.write(f"Dismissed notification {args.dismiss}.\n")
        return 0

    try:
        inbox = client.get_inbox(include_dismissed=args.all)
    except LabApiError as exc:
        if exc.status_code == 404:
            out.write("Inbox endpoint is not enabled on this server yet.\n")
            return 0
        raise

    if getattr(args, "json", False):
        out.write(json.dumps(inbox, indent=2) + "\n")
        return 0

    messages = inbox.get("messages", [])
    if not messages:
        out.write("Inbox is empty.\n")
        return 0
    for msg in messages:
        out.write(
            f"[{msg.get('status', 'unread')}] {msg['message_id']}: "
            f"{msg['title']} — {msg['body']}\n"
        )
    return 0


def _resolve_node_for_job_request(
    client: LabApiClient, job_id: str, explicit_node: Optional[str]
) -> str:
    if explicit_node:
        return explicit_node

    matches: List[str] = []
    if client.token:
        try:
            my_jobs = client.get_my_jobs()
            matches = [
                str(j["node_id"])
                for j in my_jobs.get("jobs", [])
                if str(j.get("job_id")) == job_id
            ]
        except LabApiError:
            matches = []

    if not matches:
        queue = client.get_queue()
        matches = [
            str(j["node_id"])
            for j in queue.get("jobs", [])
            if str(j.get("job_id")) == job_id
        ]

    unique_nodes = list(dict.fromkeys(matches))
    if not unique_nodes:
        raise LabCliError(
            f"Job #{job_id} was not found in active queues. Pass --node <node_id>."
        )
    if len(unique_nodes) > 1:
        raise LabCliError(
            f"Job #{job_id} exists on multiple workstations ({', '.join(unique_nodes)}). "
            "Pass --node <node_id>."
        )
    return unique_nodes[0]


def _handle_request(
    args: argparse.Namespace,
    client: LabApiClient,
    out: TextIO,
    err: TextIO,
) -> int:
    sub = getattr(args, "request_cmd", None)
    if sub in ("priority", "walltime", "long"):
        walltime_minutes: Optional[int] = None
        extra = getattr(args, "add", None)
        if extra is not None and not _COMPACT_DURATION.fullmatch(extra.strip()):
            err.write("Error: Specify extra time with units, e.g. --add 1h30m or --add 7d.\n")
            return 1
        if extra is not None or getattr(args, "walltime", None) is not None:
            try:
                walltime_minutes = parse_walltime(extra if extra is not None else args.walltime)
            except ValueError as exc:
                err.write(f"Error: {exc}\n")
                return 1

        node_id = _resolve_node_for_job_request(
            client, args.job_id, getattr(args, "node", None)
        )
        payload: Dict[str, Any] = {
            "node_id": node_id,
            "job_id": args.job_id,
            "requested_qos": "priority" if sub == "priority" else None,
            "requested_walltime_minutes": walltime_minutes,
            "reason": args.reason,
        }
        if extra is not None:
            job = client.get_job_detail(node_id, args.job_id)["job"]
            payload["additional_minutes"] = payload.pop("requested_walltime_minutes")
            payload["expected_walltime_minutes"] = job["walltime_limit_minutes"]
        res = client.submit_priority_request(payload)
        if getattr(args, "json", False):
            out.write(json.dumps(res, indent=2) + "\n")
            return 0
        wall_note = (
            f", walltime={res['requested_walltime_minutes']}m"
            if res.get("requested_walltime_minutes") is not None
            else ""
        )
        if extra is not None:
            total = format_minutes(res["requested_walltime_minutes"])
            wall_note = f", +{extra.strip()}, proposed total={total}"
        out.write(
            f"Submitted {sub} request {res['request_id']} for job #{res['job_id']} "
            f"on {res['node_id']} (status={res['status']}{wall_note}).\n"
        )
        return 0

    err.write(f"Unknown request subcommand: {sub}\n")
    return 1


def _handle_auth(
    args: argparse.Namespace,
    client: LabApiClient,
    assertion_provider: AssertionProvider,
    out: TextIO,
    err: TextIO,
) -> int:
    sub = args.auth_cmd
    if sub == "proposals":
        result = client.request("GET", "/api/v1/ops/proposals")
        out.write(json.dumps(result, indent=2) + "\n")
        return 0
    if sub == "receipt":
        if not re.fullmatch("[a-f0-9]{32}", args.proposal_id):
            raise LabCliError("Invalid proposal ID")
        result = client.request("GET", f"/api/v1/ops/proposals/{args.proposal_id}/receipt")
        out.write(json.dumps(result, indent=2) + "\n")
        return 0
    if sub == "review":
        if not re.fullmatch("[a-f0-9]{32}", args.proposal_id):
            raise LabCliError("Invalid proposal ID")
        result = client.request(
            "POST", f"/api/v1/ops/proposals/{args.proposal_id}/review",
            json={"decision": args.decision, "payload_sha256": args.sha256},
        )
        out.write(json.dumps(result) + "\n")
        return 0
    if sub == "web":
        assertion = assertion_provider(getattr(args, "node", None))
        res = client.mint_pairing_code(assertion)
        out.write(f"Open pairing URL (valid until {res['expires_at']}):\n")
        out.write(f"  {res['pairing_url']}\n")
        out.write(f"Manual 8-character pairing code: {res['pairing_code']}\n")
        return 0

    if sub == "token":
        assertion = None
        if not client.token:
            assertion = assertion_provider(getattr(args, "node", None))
        if args.scope == "admin_agent":
            if not args.save or not os.environ.get("LABRACK_CONFIG_DIR"):
                raise LabCliError("Use --save with a dedicated private LABRACK_CONFIG_DIR")
            directory = Path(os.environ["LABRACK_CONFIG_DIR"])
            if directory.exists() and any(directory.iterdir()):
                raise LabCliError("Choose an empty private configuration directory")
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if (os.name != "posix" or directory.is_symlink()
                    or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077):
                raise LabCliError("Use a private POSIX directory with mode 0700")
        res = client.mint_token(args.scope, args.label, assertion=assertion)
        if args.scope == "admin_agent":
            save_token(res["token"], base_url=client.base_url)
            out.write(f"Saved dedicated administrator agent credential (id={res['token_id']}).\n")
            return 0
        out.write(
            f"Minted {res['scope']} token '{res['label']}' (id={res['token_id']}):\n"
        )
        out.write(f"{res['token']}\n")
        if args.save:
            if args.scope == "agent":
                saved = save_mcp_token(
                    res["token"],
                    base_url=client.base_url,
                    token_id=res["token_id"],
                    label=res["label"],
                )
                out.write(
                    f"Saved isolated MCP token to {saved} (CLI login untouched)\n"
                )
            else:
                saved = save_token(res["token"], base_url=client.base_url)
                out.write(f"Saved token to {saved}\n")
        return 0

    if sub == "list":
        ensure_cli_auth(
            client,
            assertion_provider,
            node_id=getattr(args, "node", None),
            explicit_token=getattr(args, "token", None),
        )
        res = client.list_tokens()
        tokens = res.get("tokens", [])
        if not tokens:
            out.write("No active or revoked tokens found.\n")
            return 0
        for tok in tokens:
            status = "revoked" if tok.get("revoked_at") else "active"
            out.write(
                f"{tok['token_id']}  {tok['kind']}/{tok['scope']}  "
                f"[{status}]  {tok['label']}\n"
            )
        return 0

    if sub == "revoke":
        ensure_cli_auth(
            client,
            assertion_provider,
            node_id=getattr(args, "node", None),
            explicit_token=getattr(args, "token", None),
        )
        res = client.revoke_token(args.token_id)
        out.write(f"Revoked token {res['token_id']}\n")
        return 0

    if sub == "set-url":
        cfg = load_cli_config()
        cfg["url"] = args.api_url.rstrip("/")
        if args.node:
            cfg["node_id"] = args.node
        path = save_cli_config(cfg)
        out.write(f"Saved CLI config to {path}\n")
        return 0

    err.write(f"Unknown auth subcommand: {sub}\n")
    return 1


def _handle_wechat(
    args: argparse.Namespace,
    client: LabApiClient,
    out: TextIO,
    err: TextIO,
) -> int:
    sub = getattr(args, "wechat_cmd", None)
    if sub == "pair":
        import time
        from labrack._qr import render_terminal_qr

        explicit_wait = bool(getattr(args, "wait", False))
        no_wait = bool(getattr(args, "no_wait", False))
        as_json = bool(getattr(args, "json", False))
        timeout_s = max(1, int(getattr(args, "timeout", 180) or 180))

        res = client.wechat_pair(wait=False)
        if as_json and not explicit_wait:
            out.write(json.dumps(res, indent=2) + "\n")
            return 0
        if res.get("bound"):
            if as_json:
                out.write(json.dumps(res, indent=2) + "\n")
            else:
                out.write(
                    f"WeChat ClawBot paired for {res['owner_user_id']} "
                    f"({res.get('ilink_user_id_masked', '***')}).\n"
                )
            return 0

        qr_url = str(res.get("qrcode_url") or res.get("qrcode") or "")
        if not as_json:
            out.write(
                "Note: Personal WeChat supports 1 ClawBot per account. "
                "If you already use your own OpenClaw/ClawBot, use `labrack-mcp` "
                "instead to avoid replacing it.\n\n"
            )
            rendered = render_terminal_qr(qr_url) if qr_url else None
            if rendered:
                out.write(rendered + "\n\n")
            out.write("Scan the QR code above with personal WeChat (or open fallback URL):\n")
            out.write(f"  {qr_url}\n")
            out.flush()

        is_tty = bool(getattr(out, "isatty", lambda: False)())
        should_poll = (explicit_wait or (is_tty and not as_json)) and not no_wait
        if not should_poll:
            if not as_json:
                out.write("Then run `lab wechat status` (or `lab wechat pair --wait`) to confirm pairing.\n")
            return 0

        if not as_json:
            out.write("Waiting for confirmation on your phone (Ctrl+C to stop)...\n")
            out.flush()

        deadline = time.monotonic() + timeout_s
        while True:
            try:
                status_res = client.wechat_status(poll=True)
            except KeyboardInterrupt:
                if not as_json:
                    out.write("\nStopped waiting. Run `lab wechat status` to check later.\n")
                return 130
            if status_res.get("bound"):
                if as_json:
                    out.write(json.dumps(status_res, indent=2) + "\n")
                else:
                    out.write(
                        f"WeChat ClawBot paired for {status_res['owner_user_id']} "
                        f"({status_res.get('ilink_user_id_masked', '***')}).\n"
                    )
                return 0
            if status_res.get("pairing_status") != "pending":
                if as_json:
                    out.write(json.dumps(status_res, indent=2) + "\n")
                else:
                    err.write("QR code expired before confirmation. Run `lab wechat pair` again.\n")
                return 1
            if time.monotonic() >= deadline:
                if as_json:
                    out.write(json.dumps(status_res, indent=2) + "\n")
                else:
                    err.write("Timed out waiting for QR confirmation. Run `lab wechat status` or pair again.\n")
                return 1
            try:
                time.sleep(min(2.0, max(0.05, deadline - time.monotonic())))
            except KeyboardInterrupt:
                if not as_json:
                    out.write("\nStopped waiting. Run `lab wechat status` to check later.\n")
                return 130

    if sub == "status":
        poll = not bool(getattr(args, "no_poll", False))
        res = client.wechat_status(poll=poll)
        if getattr(args, "json", False):
            out.write(json.dumps(res, indent=2) + "\n")
            return 0
        state = res.get("pairing_status", "unbound")
        if res.get("bound"):
            window = "active" if res.get("active_window") else "idle (Inbox fallback)"
            out.write(
                f"WeChat ClawBot: bound ({res.get('ilink_user_id_masked', '***')}), "
                f"push window: {window}\n"
            )
        elif state == "pending":
            out.write(
                f"WeChat ClawBot: pending QR confirmation ({res.get('pending_qrcode_url')})\n"
            )
        else:
            out.write("WeChat ClawBot: unbound (run `lab wechat pair` to bind)\n")
        return 0

    if sub == "unbind":
        res = client.wechat_unbind(user_id=getattr(args, "target_user", None))
        if getattr(args, "json", False):
            out.write(json.dumps(res, indent=2) + "\n")
            return 0
        out.write(f"Revoked WeChat ClawBot binding for {res['owner_user_id']}.\n")
        return 0

    err.write(f"Unknown wechat subcommand: {sub}\n")
    return 1


# ---------------------------------------------------------------------------
# Parser & Entrypoint
# ---------------------------------------------------------------------------


def build_parser(
    extra_registrars: Sequence[SubcommandRegistrar] = (),
) -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--url",
        default=argparse.SUPPRESS,
        help="Thin Helper API base URL (overrides LABRACK_URL / ~/.config/labrack/config.json)",
    )
    common.add_argument(
        "--token",
        default=argparse.SUPPRESS,
        help="Personal CLI Bearer token (overrides LABRACK_TOKEN / saved credentials)",
    )

    parser = argparse.ArgumentParser(
        prog="lab",
        description="Ergonomic CLI for Lab GPU workstations over Standard Slurm.",
        parents=[common],
    )
    subparsers = parser.add_subparsers(dest="command_name", metavar="<command>")

    # status / ls
    status_p = subparsers.add_parser(
        "status",
        aliases=["ls"],
        parents=[common],
        help="Show unified multi-workstation GPU availability and queues",
    )
    status_p.add_argument("--node", help="Filter to a single workstation ID")
    status_p.add_argument(
        "--mine", action="store_true", help="Show only your own jobs"
    )
    status_p.add_argument(
        "--json", action="store_true", help="Emit JSON output"
    )

    add_dev_parser(subparsers, common)

    # run
    run_p = subparsers.add_parser(
        "run",
        parents=[common],
        help="Submit a batch training job with proportional CPU/RAM defaults",
    )
    run_p.add_argument("--node", help="Target workstation ID (auto-detected if omitted)")
    resources = run_p.add_mutually_exclusive_group()
    resources.add_argument("--gpus", type=int, help="GPU count (0 for CPU only)")
    resources.add_argument("--cpu-only", action="store_true", help="Use the CPU partition")
    run_p.add_argument(
        "--time", help="Required walltime limit (e.g. 4h, 12h, 2d)"
    )
    run_p.add_argument(
        "--cpus",
        type=int,
        help="Override default per-GPU CPUs (set lower on light jobs; CR_Core_Memory allocates whole physical cores, e.g. 2 logical CPUs/core under SMT)",
    )
    run_p.add_argument(
        "--mem",
        type=float,
        help="Override default per-GPU host RAM in GB (set lower on light jobs for faster backfill)",
    )
    run_p.add_argument("--min-vram", type=float, help="Minimum required VRAM (GB)")
    run_p.add_argument(
        "--qos",
        default="normal",
        help="Target QOS (default normal; do not pass cpu_pool — it is applied automatically on -p cpu)",
    )
    run_p.add_argument("--cwd", help="Working directory on target workstation (default cwd)")
    run_p.add_argument("--script", help="Path to existing script on target workstation")
    run_p.add_argument(
        "--local", action="store_true", help="Fallback to native local `sbatch`"
    )
    run_p.add_argument(
        "--dry-run", action="store_true", help="Print resolved sbatch command and exit"
    )
    run_p.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="Command to execute (prefix with `--`, e.g. `-- python train.py`)",
    )

    # cancel
    cancel_p = subparsers.add_parser(
        "cancel",
        parents=[common],
        help="Cancel one of your pending or running jobs",
    )
    cancel_p.add_argument("job_id", help="Slurm Job ID to cancel")
    cancel_p.add_argument("--node", help="Target workstation ID (auto-detected if omitted)")

    # inbox
    inbox_p = subparsers.add_parser(
        "inbox",
        parents=[common],
        help="View or acknowledge 1-to-1 private notifications",
    )
    inbox_p.add_argument("--all", action="store_true", help="Include dismissed notifications")
    inbox_p.add_argument("--ack", metavar="MESSAGE_ID", help="Mark message read")
    inbox_p.add_argument("--snooze", metavar="MESSAGE_ID", help="Snooze notification")
    inbox_p.add_argument("--dismiss", metavar="MESSAGE_ID", help="Dismiss notification")
    inbox_p.add_argument("--json", action="store_true", help="Emit JSON output")

    # request (priority / walltime / long)
    req_p = subparsers.add_parser(
        "request",
        parents=[common],
        help="Submit admin-approval requests (priority QOS or batch walltime)",
    )
    req_sub = req_p.add_subparsers(dest="request_cmd", metavar="<request-type>")

    for req_kind, req_help in (
        ("priority", "Request admin-approved priority QOS for a queued job"),
        ("walltime", "Request extra time or a new total for a pending or running job"),
        ("long", "Alias for walltime"),
    ):
        rp = req_sub.add_parser(req_kind, parents=[common], help=req_help)
        rp.add_argument("job_id", help="Slurm Job ID to elevate/extend")
        rp.add_argument("--node", help="Target workstation ID (auto-detected if omitted)")
        duration = rp.add_mutually_exclusive_group(required=req_kind != "priority")
        if req_kind != "priority":
            duration.add_argument("--add", help="Extra time beyond the current limit (e.g. 1h30m, 7d)")
        duration.add_argument(
            "--walltime",
            help="Requested total walltime (e.g. 24h, 4d, 5760m)",
        )
        rp.add_argument(
            "--reason", required=req_kind == "priority", default="",
            help="Note for the reviewer (required for priority only)",
        )
        rp.add_argument("--json", action="store_true", help="Emit JSON output")

    # auth
    auth_p = subparsers.add_parser(
        "auth",
        parents=[common],
        help="Zero-password browser pairing and revocable Bearer tokens",
    )
    auth_sub = auth_p.add_subparsers(dest="auth_cmd", metavar="<auth-action>")

    auth_web = auth_sub.add_parser(
        "web", parents=[common], help="Mint a single-use #bind= browser pairing URL"
    )
    auth_web.add_argument("--node", help="Local workstation ID")

    auth_tok = auth_sub.add_parser(
        "token", parents=[common], help="Mint a revocable CLI or AI Agent Bearer token"
    )
    auth_tok.add_argument(
        "--scope", choices=["cli", "agent", "admin_agent"], default="cli", help="Token scope"
    )
    auth_tok.add_argument("--label", required=True, help="Human-readable device/agent label")
    auth_tok.add_argument("--node", help="Local workstation ID")
    auth_tok.add_argument(
        "--save", action="store_true", help="Save minted token to local CLI credentials"
    )

    auth_sub.add_parser(
        "list", parents=[common], help="List your active and revoked sessions/tokens"
    )

    auth_sub.add_parser("proposals", parents=[common], help="Inspect pending administrator proposals")
    receipt = auth_sub.add_parser("receipt", parents=[common], help="Check a signed node result without retrying")
    receipt.add_argument("proposal_id")
    review = auth_sub.add_parser("review", parents=[common], help="Review a specific proposal digest")
    review.add_argument("proposal_id")
    review.add_argument("decision", choices=["approve", "reject"])
    review.add_argument("--sha256", required=True)

    auth_rev = auth_sub.add_parser(
        "revoke", parents=[common], help="Immediately revoke a session or Bearer token"
    )
    auth_rev.add_argument("token_id", help="Token ID to revoke (e.g. tok_...)")

    auth_url = auth_sub.add_parser(
        "set-url", parents=[common], help="Persist default Thin Helper API URL and node"
    )
    auth_url.add_argument("api_url", help="Thin Helper API base URL")
    auth_url.add_argument("--node", help="Default local workstation ID")

    add_mcp_parser(subparsers, common)

    # wechat (1-to-1 ClawBot iLink pairing)
    wc_p = subparsers.add_parser(
        "wechat",
        parents=[common],
        help="Pair, inspect, or unbind 1-to-1 personal WeChat ClawBot",
    )
    wc_sub = wc_p.add_subparsers(dest="wechat_cmd", metavar="<wechat-action>")

    wc_pair = wc_sub.add_parser(
        "pair", parents=[common], help="Start 1-to-1 WeChat ClawBot QR pairing"
    )
    wc_pair.add_argument(
        "--wait",
        action="store_true",
        help="Keep polling until QR confirmation or expiry (default on TTY)",
    )
    wc_pair.add_argument(
        "--no-wait",
        action="store_true",
        help="Print QR code and return immediately without polling",
    )
    wc_pair.add_argument(
        "--timeout",
        type=int,
        default=180,
        help="Max seconds to wait for QR confirmation when polling (default: 180)",
    )
    wc_pair.add_argument("--json", action="store_true", help="Emit JSON output")

    wc_status = wc_sub.add_parser(
        "status", parents=[common], help="Show 1-to-1 WeChat ClawBot binding status"
    )
    wc_status.add_argument(
        "--no-poll", action="store_true", help="Do not poll pending QR confirmation"
    )
    wc_status.add_argument("--json", action="store_true", help="Emit JSON output")

    wc_unbind = wc_sub.add_parser(
        "unbind", parents=[common], help="Revoke 1-to-1 WeChat ClawBot binding"
    )
    wc_unbind.add_argument(
        "--user", dest="target_user", help="Target user_id to unbind (admin only)"
    )
    wc_unbind.add_argument("--json", action="store_true", help="Emit JSON output")

    # admin (administrator-only governance tools)
    admin_p = subparsers.add_parser(
        "admin",
        parents=[common],
        help="Administrator-only fleet governance & usage audit commands",
    )
    admin_sub = admin_p.add_subparsers(dest="admin_cmd")

    admin_audit = admin_sub.add_parser(
        "audit",
        parents=[common],
        help="Inspect per-user batch GPU/CPU usage and walltime discipline",
    )
    admin_audit.add_argument(
        "--days",
        type=int,
        choices=[7, 14, 30],
        default=14,
        help="Rolling lookback window in days (default: 14)",
    )
    admin_audit.add_argument(
        "--user",
        dest="target_user",
        default=None,
        help="Drill down into a single user_id's batch jobs",
    )
    admin_audit.add_argument(
        "--show-cmd",
        action="store_true",
        help="Include private SubmitLine commands in --user drill-down output",
    )
    admin_audit.add_argument(
        "--workload",
        choices=["all", "gpu", "cpu"],
        default="all",
        help="Filter batch jobs by workload type (default: all)",
    )
    admin_audit.add_argument("--json", action="store_true", help="Emit JSON output")
    admin_audit.add_argument(
        "--markdown", action="store_true", help="Emit Markdown table output"
    )

    admin_user = admin_sub.add_parser(
        "user",
        parents=[common],
        help="Manage allowlisted lab users and per-node Slurm onboarding",
    )
    admin_user_sub = admin_user.add_subparsers(dest="admin_user_cmd")

    admin_user_list = admin_user_sub.add_parser(
        "list",
        parents=[common],
        help="List all configured and dynamically onboarded users",
    )
    admin_user_list.add_argument("--json", action="store_true", help="Emit JSON output")

    admin_user_add = admin_user_sub.add_parser(
        "add",
        parents=[common],
        help="Provision a local Linux user into Slurm and map them on the Hub",
    )
    admin_user_add.add_argument(
        "user_id",
        help="Canonical LabRack user_id (e.g. dave)",
    )
    admin_user_add.add_argument(
        "--node",
        dest="node_id",
        required=True,
        help="Target workstation node_id (e.g. node-1)",
    )
    admin_user_add.add_argument(
        "--local-user",
        dest="local_username",
        default=None,
        help="Local Linux username on the target workstation (default: same as user_id)",
    )
    admin_user_add.add_argument(
        "--display-name",
        dest="display_name",
        default=None,
        help="Human display name (default: existing display name or user_id)",
    )
    admin_user_add.add_argument("--json", action="store_true", help="Emit JSON output")

    admin_user_disable = admin_user_sub.add_parser(
        "disable",
        parents=[common],
        help="Disable a dynamically managed user and revoke active sessions/tokens",
    )
    admin_user_disable.add_argument(
        "user_id",
        help="Canonical LabRack user_id to disable",
    )
    admin_user_disable.add_argument(
        "--json", action="store_true", help="Emit JSON output"
    )

    register_coord_commands(subparsers)

    # Optional extension registrars
    for registrar in list(_EXTRA_REGISTRARS) + list(extra_registrars):
        registrar(subparsers)

    return parser


def _fmt_pct(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{value:.1f}%"


def _fmt_over_req(count: int, total: int, pct: Optional[float]) -> str:
    if pct is None or total == 0:
        return "—"
    return f"{count}/{total} ({pct:.1f}%)"


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def _handle_admin(
    args: argparse.Namespace,
    client: LabApiClient,
    out: TextIO,
    err: TextIO,
) -> int:
    admin_cmd = getattr(args, "admin_cmd", None)
    if admin_cmd == "user":
        return _handle_admin_user(args, client, out, err)
    if admin_cmd != "audit":
        err.write("Error: unknown admin subcommand.\n")
        return 2

    target_user: Optional[str] = getattr(args, "target_user", None)
    show_cmd = bool(getattr(args, "show_cmd", False))
    days = int(getattr(args, "days", 14))
    workload = str(getattr(args, "workload", "all"))
    as_json = bool(getattr(args, "json", False))
    as_markdown = bool(getattr(args, "markdown", False))

    if show_cmd and not target_user:
        err.write(
            "Error: --show-cmd requires --user <user_id> "
            "(submit lines are only returned in per-user drill-down).\n"
        )
        return 2

    if target_user:
        data = client.get_admin_usage_user(target_user, days=days, workload=workload)
        if as_json:
            out.write(json.dumps(data, indent=2) + "\n")
            return 0
        _render_admin_usage_detail(
            data, show_cmd=show_cmd, as_markdown=as_markdown, out=out
        )
        return 0

    data = client.get_admin_usage(days=days, workload=workload)
    if as_json:
        out.write(json.dumps(data, indent=2) + "\n")
        return 0
    _render_admin_usage_summary(data, as_markdown=as_markdown, out=out)
    return 0


def _handle_admin_user(
    args: argparse.Namespace,
    client: LabApiClient,
    out: TextIO,
    err: TextIO,
) -> int:
    sub = getattr(args, "admin_user_cmd", None)
    as_json = bool(getattr(args, "json", False))

    if sub == "list":
        data = client.list_admin_users()
        if as_json:
            out.write(json.dumps(data, indent=2) + "\n")
            return 0
        users = data.get("users") or []
        if not users:
            out.write("No users configured.\n")
            return 0
        header = f"{'USER_ID':<16} {'DISPLAY_NAME':<18} {'SOURCE':<9} {'ROLE':<8} {'STATUS':<9} ALIASES"
        out.write(header + "\n")
        out.write("-" * len(header) + "\n")
        for u in users:
            aliases = u.get("aliases") or {}
            alias_str = (
                ", ".join(f"{k}={v}" for k, v in sorted(aliases.items()))
                if aliases
                else "—"
            )
            role = "admin" if u.get("is_admin") else "member"
            status = "active" if u.get("enabled", True) else "disabled"
            out.write(
                f"{str(u.get('user_id', '')):<16} {str(u.get('display_name', '')):<18} "
                f"{str(u.get('source', 'config')):<9} {role:<8} {status:<9} {alias_str}\n"
            )
        return 0

    if sub == "add":
        data = client.provision_admin_user(
            user_id=str(args.user_id),
            node_id=str(args.node_id),
            local_username=getattr(args, "local_username", None),
            display_name=getattr(args, "display_name", None),
        )
        if as_json:
            out.write(json.dumps(data, indent=2) + "\n")
            return 0
        user = data.get("user") or {}
        aliases = user.get("aliases") or {}
        alias_str = ", ".join(f"{k}={v}" for k, v in sorted(aliases.items()))
        out.write(
            f"Provisioned {user.get('user_id')} ({user.get('display_name')}) "
            f"on {data.get('node_id')} as local user '{data.get('local_username')}'.\n"
        )
        out.write(f"  Aliases: {alias_str}\n")
        out.write(f"  Audit:   {data.get('audit_id')}\n")
        cmds = data.get("onboarding_commands") or []
        if cmds:
            out.write("  Newcomer activation commands (run on workstation):\n")
            for cmd in cmds:
                out.write(f"    {cmd}\n")
        return 0

    if sub == "disable":
        data = client.disable_admin_user(str(args.user_id))
        if as_json:
            out.write(json.dumps(data, indent=2) + "\n")
            return 0
        user = data.get("user") or {}
        out.write(
            f"Disabled managed user {user.get('user_id')} "
            f"(revoked {int(data.get('revoked_tokens', 0))} active token(s), "
            f"audit={data.get('audit_id')}).\n"
        )
        return 0

    err.write("Error: specify 'lab admin user list', 'add', or 'disable'.\n")
    return 2


def _render_admin_usage_summary(
    data: Dict[str, Any],
    *,
    as_markdown: bool,
    out: TextIO,
) -> None:
    window_days = data.get("window_days", 14)
    workload = data.get("workload", "all")
    unavailable = data.get("unavailable_node_ids") or []
    users = data.get("users") or []

    if as_markdown:
        out.write(
            f"### Batch Resource Usage Audit ({window_days}d · workload={workload})\n\n"
        )
        if unavailable:
            out.write(
                f"> Warning: unreachable nodes excluded: {', '.join(unavailable)}\n\n"
            )
        if not users:
            out.write("_No qualifying batch jobs (Elapsed >= 60s) in this window._\n")
            return
        out.write(
            "| User | Grade | Jobs (GPU/CPU) | GPU-h | Core-h | Avg GPU | Active GPU | Avg VRAM | Avg CPU | Med Fill | Severe Over-Req |\n"
        )
        out.write(
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |\n"
        )
        for u in users:
            label = f"{u.get('display_name') or u.get('user_id')} (`{u.get('user_id')}`)"
            jobs_col = f"{u.get('qualifying_job_count', 0)} ({u.get('gpu_job_count', 0)}/{u.get('cpu_job_count', 0)})"
            over_col = _fmt_over_req(
                int(u.get("severe_over_req_count", 0)),
                int(u.get("severe_over_req_total", 0)),
                u.get("severe_over_req_pct"),
            )
            out.write(
                f"| {_md_escape(label)} | {str(u.get('grade', 'gray')).upper()} | {jobs_col} "
                f"| {float(u.get('gpu_hours', 0.0)):.1f} | {float(u.get('cpu_core_hours', 0.0)):.1f} "
                f"| {_fmt_pct(u.get('avg_gpu_util_pct'))} | {_fmt_pct(u.get('active_gpu_ratio_pct'))} "
                f"| {_fmt_pct(u.get('avg_vram_pct'))} | {_fmt_pct(u.get('avg_cpu_util_pct'))} "
                f"| {_fmt_pct(u.get('median_walltime_fill_pct'))} | {over_col} |\n"
            )
        return

    out.write(
        f"Batch Resource Usage Audit (last {window_days}d, workload={workload})\n"
    )
    if unavailable:
        out.write(
            f"Warning: unreachable nodes excluded: {', '.join(unavailable)}\n"
        )
    if not users:
        out.write("No qualifying batch jobs (Elapsed >= 60s) in this window.\n")
        return

    header = (
        f"{'USER':<16} {'GRADE':<7} {'JOBS':>6} {'GPU-H':>7} {'CORE-H':>8} "
        f"{'GPU%':>7} {'ACT%':>7} {'VRAM%':>7} {'CPU%':>7} {'FILL%':>7} {'OVER-REQ':>14}"
    )
    out.write(header + "\n")
    out.write("-" * len(header) + "\n")
    for u in users:
        uid = str(u.get("user_id", ""))
        grade = str(u.get("grade", "gray")).upper()
        over_col = _fmt_over_req(
            int(u.get("severe_over_req_count", 0)),
            int(u.get("severe_over_req_total", 0)),
            u.get("severe_over_req_pct"),
        )
        out.write(
            f"{uid:<16} {grade:<7} {int(u.get('qualifying_job_count', 0)):>6} "
            f"{float(u.get('gpu_hours', 0.0)):>7.1f} {float(u.get('cpu_core_hours', 0.0)):>8.1f} "
            f"{_fmt_pct(u.get('avg_gpu_util_pct')):>7} {_fmt_pct(u.get('active_gpu_ratio_pct')):>7} "
            f"{_fmt_pct(u.get('avg_vram_pct')):>7} {_fmt_pct(u.get('avg_cpu_util_pct')):>7} "
            f"{_fmt_pct(u.get('median_walltime_fill_pct')):>7} {over_col:>14}\n"
        )


def _format_usage_job_cells(
    job: Dict[str, Any], *, as_markdown: bool
) -> Dict[str, str]:
    tl = job.get("timelimit_minutes")
    el_min = float(job.get("elapsed_minutes", 0.0))
    if as_markdown:
        el_lim = f"{el_min:.1f}m / {tl}m" if tl else f"{el_min:.1f}m / —"
    else:
        el_lim = f"{el_min:.1f}/{tl}m" if tl else f"{el_min:.1f}/—"

    fill = _fmt_pct(job.get("walltime_fill_pct"))
    if job.get("is_severe_over_request"):
        fill = f"**{fill}!**" if as_markdown else f"{fill}*"

    vram = (
        f"{job['avg_vram_used_gb']:.1f}/{job['vram_total_gb']:.0f}G"
        if job.get("avg_vram_used_gb") is not None
        and job.get("vram_total_gb") is not None
        else "—"
    )
    rss = f"{job['max_rss_gb']:.1f}G" if job.get("max_rss_gb") is not None else "—"
    if as_markdown:
        cpu = (
            f"{job['avg_cpu_util_pct']:.1f}% ({job['effective_cpu_cores']:.1f}/{job['cpus_allocated']})"
            if job.get("avg_cpu_util_pct") is not None
            and job.get("effective_cpu_cores") is not None
            else "—"
        )
    else:
        cpu = _fmt_pct(job.get("avg_cpu_util_pct"))
    return {
        "el_lim": el_lim,
        "fill": fill,
        "vram": vram,
        "rss": rss,
        "cpu": cpu,
        "gpu": _fmt_pct(job.get("avg_gpu_util_pct")),
        "act": _fmt_pct(job.get("active_gpu_ratio_pct")),
    }


def _render_admin_usage_detail(
    data: Dict[str, Any],
    *,
    show_cmd: bool,
    as_markdown: bool,
    out: TextIO,
) -> None:
    window_days = data.get("window_days", 14)
    workload = data.get("workload", "all")
    unavailable = data.get("unavailable_node_ids") or []
    summary = data.get("summary") or {}
    jobs = data.get("jobs") or []

    uid = str(summary.get("user_id", ""))
    display_name = str(summary.get("display_name") or uid)
    grade = str(summary.get("grade", "gray")).upper()
    reasons = summary.get("grade_reasons") or []
    reason_str = f" ({', '.join(reasons)})" if reasons else ""

    if as_markdown:
        out.write(
            f"### Usage Drill-Down: {display_name} (`{uid}`) — {grade}{reason_str} ({window_days}d · workload={workload})\n\n"
        )
        if unavailable:
            out.write(
                f"> Warning: unreachable nodes excluded: {', '.join(unavailable)}\n\n"
            )
        if not jobs:
            out.write("_No qualifying batch jobs in this window._\n")
            return
        cmd_hdr = " SubmitLine |" if show_cmd else ""
        cmd_sep = " :--- |" if show_cmd else ""
        out.write(
            f"| Node | Job | Type | State | GPUs | Elapsed/Limit | Fill | Avg GPU | Active | VRAM | CPU | MaxRSS |{cmd_hdr}\n"
        )
        out.write(
            f"| :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |{cmd_sep}\n"
        )
        for j in jobs:
            cells = _format_usage_job_cells(j, as_markdown=True)
            cmd_cell = f" `{_md_escape(str(j.get('submit_line') or '—'))}` |" if show_cmd else ""
            out.write(
                f"| {j.get('node_id')} | {j.get('job_id')} | {j.get('workload_type')} | {j.get('state')} "
                f"| {j.get('gpu_count', 0)} | {cells['el_lim']} | {cells['fill']} "
                f"| {cells['gpu']} | {cells['act']} "
                f"| {cells['vram']} | {cells['cpu']} | {cells['rss']} |{cmd_cell}\n"
            )
        return

    out.write(
        f"Usage Drill-Down: {display_name} ({uid}) — {grade}{reason_str} "
        f"(last {window_days}d, workload={workload})\n"
    )
    if unavailable:
        out.write(
            f"Warning: unreachable nodes excluded: {', '.join(unavailable)}\n"
        )
    out.write(
        f"Summary: jobs={summary.get('qualifying_job_count', 0)} "
        f"(gpu={summary.get('gpu_job_count', 0)}, cpu={summary.get('cpu_job_count', 0)}), "
        f"gpu_h={float(summary.get('gpu_hours', 0.0)):.1f}, "
        f"core_h={float(summary.get('cpu_core_hours', 0.0)):.1f}, "
        f"avg_gpu={_fmt_pct(summary.get('avg_gpu_util_pct'))}, "
        f"active_gpu={_fmt_pct(summary.get('active_gpu_ratio_pct'))}, "
        f"avg_vram={_fmt_pct(summary.get('avg_vram_pct'))}, "
        f"avg_cpu={_fmt_pct(summary.get('avg_cpu_util_pct'))}, "
        f"med_fill={_fmt_pct(summary.get('median_walltime_fill_pct'))}, "
        f"over_req={_fmt_over_req(int(summary.get('severe_over_req_count', 0)), int(summary.get('severe_over_req_total', 0)), summary.get('severe_over_req_pct'))}\n"
    )
    if not jobs:
        out.write("No qualifying batch jobs in this window.\n")
        return

    header = (
        f"{'NODE':<10} {'JOB':<8} {'TYPE':<5} {'STATE':<10} {'GPU':>3} "
        f"{'ELAPSED/LIM':>15} {'FILL%':>7} {'GPU%':>7} {'ACT%':>7} {'VRAM':>11} {'CPU%':>7} {'RSS':>7}"
    )
    out.write(header + "\n")
    out.write("-" * len(header) + "\n")
    for j in jobs:
        cells = _format_usage_job_cells(j, as_markdown=False)
        out.write(
            f"{str(j.get('node_id', '')):<10} {str(j.get('job_id', '')):<8} "
            f"{str(j.get('workload_type', '')):<5} {str(j.get('state', '')):<10} "
            f"{int(j.get('gpu_count', 0)):>3} {cells['el_lim']:>15} {cells['fill']:>7} "
            f"{cells['gpu']:>7} {cells['act']:>7} "
            f"{cells['vram']:>11} {cells['cpu']:>7} {cells['rss']:>7}\n"
        )
        if show_cmd:
            out.write(f"    cmd: {j.get('submit_line') or '—'}\n")


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    client_factory: Optional[ClientFactory] = None,
    assertion_provider: Optional[AssertionProvider] = None,
    subprocess_runner: Optional[SubprocessRunner] = None,
    stdout: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
    extra_registrars: Sequence[SubcommandRegistrar] = (),
) -> int:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    parser = build_parser(extra_registrars=extra_registrars)
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not args.command_name:
        parser.print_help(out)
        return 0

    if args.command_name == "auth" and not getattr(args, "auth_cmd", None):
        parser.parse_args(["auth", "--help"])
        return 0

    if args.command_name == "request" and not getattr(args, "request_cmd", None):
        parser.parse_args(["request", "--help"])
        return 0

    if args.command_name == "mcp" and not getattr(args, "mcp_cmd", None):
        parser.parse_args(["mcp", "--help"])
        return 0

    if args.command_name == "wechat" and not getattr(args, "wechat_cmd", None):
        parser.parse_args(["wechat", "--help"])
        return 0

    if args.command_name == "admin" and not getattr(args, "admin_cmd", None):
        parser.parse_args(["admin", "--help"])
        return 0

    if (
        args.command_name == "admin"
        and getattr(args, "admin_cmd", None) == "user"
        and not getattr(args, "admin_user_cmd", None)
    ):
        parser.parse_args(["admin", "user", "--help"])
        return 0

    url_override = getattr(args, "url", None)
    token_override = getattr(args, "token", None)

    auto = getattr(args, 'dev_action', None) == 'auto-attach'
    factory: ClientFactory = client_factory or (
        lambda u, t: LabApiClient(base_url=u, token=t, timeout=0.8 if auto else 15.0)
    )
    provider: AssertionProvider = assertion_provider or (
        lambda node_id: acquire_os_assertion(
            node_id=node_id,
            socket_path=str(
                load_cli_config().get("peercred_socket_path", DEFAULT_PEERCRED_SOCKET)
            ),
        )
    )
    runner = subprocess_runner or _default_subprocess_runner

    try:
        with factory(url_override, token_override) as client:
            # Support extension handlers attached via set_defaults(handler=...)
            custom_handler = getattr(args, "handler", None)
            if callable(custom_handler):
                return int(custom_handler(args, client, out, err))

            if args.command_name in ("status", "ls"):
                return _handle_status(args, client, out, err)
            if args.command_name == "dev":
                return handle_dev(args, client, runner, out, err, parse_walltime)
            if args.command_name == "run":
                return _handle_run(args, client, runner, out, err)
            if args.command_name == "cancel":
                return _handle_cancel(args, client, out, err)
            if args.command_name == "inbox":
                return _handle_inbox(args, client, out, err)
            if args.command_name == "auth":
                return _handle_auth(args, client, provider, out, err)
            if args.command_name == "mcp":
                return handle_mcp(
                    args,
                    client,
                    provider,
                    out,
                    err,
                    explicit_token=token_override,
                )
            if args.command_name == "request":
                return _handle_request(args, client, out, err)
            if args.command_name == "wechat":
                return _handle_wechat(args, client, out, err)
            if args.command_name == "admin":
                return _handle_admin(args, client, out, err)
    except LabHelperOfflineError as exc:
        err.write(
            f"Thin Helper Layer is offline or unreachable at {exc.base_url} ({exc.reason}).\n"
            "  Check services:  systemctl status labrack-helper labrack-agent\n"
            "  Change endpoint: lab auth set-url http://<helper-host>:8000  (or --url / LABRACK_URL)\n"
            "  Native Slurm fallback (works while helper is offline):\n"
            "    sinfo && squeue -a\n"
            "    sbatch --gres=gpu:1 --time=04:00:00 <script>\n"
            "    srun --qos=dev --gres=gpu:1 --time=00:30:00 --pty bash\n"
            "    scancel <job_id>\n"
        )
        return 1
    except LabApiError as exc:
        err.write(f"API error ({exc.status_code}): {exc.detail}\n")
        return 1
    except LabCliError as exc:
        err.write(f"Error: {exc}\n")
        return 1

    parser.print_help(out)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
