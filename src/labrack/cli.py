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
    save_token,
)
from labrack.commands_coord import register_coord_commands

ClientFactory = Callable[[Optional[str], Optional[str]], LabApiClient]
SubprocessRunner = Callable[[List[str]], int]
SubcommandRegistrar = Callable[[argparse._SubParsersAction], None]

_EXTRA_REGISTRARS: List[SubcommandRegistrar] = []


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
    token_match = re.fullmatch(
        r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?", text
    )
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


def build_dev_subshell_launcher(gpu_count: int) -> str:
    """Build an interactive bash launcher for `labrack dev` with visual boundary and exit guard.

    All interactive overrides (`PS1`, `IGNOREEOF=1`, `labrack()`, `lab()`, and bare `exit()`)
    are strictly scoped inside `[[ $- == *i* ]]` with zero `export -f` so child scripts and
    non-interactive subshells are never polluted.
    """
    rc_body = f"""if [ -r "$HOME/.bashrc" ]; then
  . "$HOME/.bashrc"
fi
if [[ $- == *i* ]]; then
  export LABRACK_DEV_LEASE=1
  IGNOREEOF=1
  _labrack_dev_tag="[dev #${{SLURM_JOB_ID:-dev}} | {int(gpu_count)} GPU]"
  PS1="${{_labrack_dev_tag}} ${{PS1:-\\u@\\h:\\w\\$ }}"
  labrack() {{
    if [[ $# -eq 1 && "$1" == "exit" ]]; then
      builtin exit 0
    fi
    command labrack "$@"
  }}
  lab() {{
    if [[ $# -eq 1 && "$1" == "exit" ]]; then
      builtin exit 0
    fi
    command lab "$@"
  }}
  exit() {{
    printf '%s\\n' "Inside active labrack dev lease #${{SLURM_JOB_ID:-dev}}. Use 'labrack exit' to end this lease cleanly (without closing SSH)." >&2
    return 1
  }}
  unset _labrack_dev_tag
fi
rm -f "${{LABRACK_DEV_RC:-}}"
unset LABRACK_DEV_RC"""
    return (
        '_rc=$(mktemp "${TMPDIR:-/tmp}/labrack-dev-rc.XXXXXX") || exit 1\n'
        "cat <<'__LABRACK_DEV_RC__' > \"$_rc\"\n"
        f"{rc_body}\n"
        "__LABRACK_DEV_RC__\n"
        'LABRACK_DEV_RC="$_rc" exec bash --rcfile "$_rc" -i'
    )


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


def detect_active_reservation(
    node_view: Dict[str, Any],
    user_id: Optional[str],
    *,
    gpu_count: int = 1,
) -> Optional[str]:
    """Find an active Exclusive Reservation on `node_view` held by `user_id`."""
    if not user_id:
        return None
    for res in node_view.get("active_reservations", []):
        owners = res.get("owners", [])
        is_owner = any(o.get("user_id") == user_id for o in owners)
        if not is_owner:
            continue
        if res.get("whole_node") or gpu_count <= int(res.get("gpu_count", 0)):
            return str(res["reservation_name"])
    return None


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
        for res in node.get("active_reservations", []):
            owners = ", ".join(o["display_name"] for o in res.get("owners", []))
            out.write(
                f"  RES {res['reservation_name']}: {res['gpu_count']} GPU(s) "
                f"({owners}, {res['remaining_minutes']}m left)\n"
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


def _handle_dev(
    args: argparse.Namespace,
    client: LabApiClient,
    subprocess_runner: SubprocessRunner,
    out: TextIO,
    err: TextIO,
) -> int:
    try:
        walltime_minutes = parse_walltime(args.time)
    except ValueError as exc:
        err.write(f"Error: {exc}\n")
        return 1

    fleet = client.get_fleet()
    cli_cfg = load_cli_config()
    local_node = detect_local_node(
        fleet["nodes"], configured_node=cli_cfg.get("node_id")
    )
    target_node = args.node or local_node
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
        qos="dev",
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

    reservation_name = args.reservation
    if not reservation_name and args.gpus > 0 and client.token:
        try:
            me = client.get_auth_me()
            if me.get("authenticated") and me.get("user"):
                reservation_name = detect_active_reservation(
                    node_view, me["user"]["user_id"], gpu_count=args.gpus
                )
        except LabApiError:
            pass

    partition = (
        _extract_cpu_partition(node_view)
        if args.gpus == 0
        else _extract_partition(node_view)
    )
    srun_argv = [
        "srun",
        f"--partition={partition}",
        "--qos=dev",
    ]
    if args.gpus > 0:
        srun_argv.append(f"--gpus={args.gpus}")
        if args.cpus is not None:
            srun_argv.append(f"--cpus-per-task={args.cpus}")
    else:
        srun_argv.append(f"--cpus-per-task={cpus}")
    if args.mem is not None:
        srun_argv.append(f"--mem={_fmt_mem(args.mem)}")
    srun_argv.append(f"--time={format_slurm_time(walltime_minutes)}")
    if reservation_name:
        srun_argv.append(f"--reservation={reservation_name}")

    if args.dry_run:
        dry_argv = [*srun_argv, "--pty", "bash"]
        res_note = f" (reservation={reservation_name})" if reservation_name else ""
        out.write(
            f"[dry-run] Target {target_node}: {cpus} vCPU, {_fmt_mem(mem_gb)} RAM{res_note}\n"
        )
        out.write(" ".join(shlex.quote(tok) for tok in dry_argv) + "\n")
        return 0

    srun_argv.extend(["--pty", "bash", "-c", build_dev_subshell_launcher(args.gpus)])

    if local_node is not None and local_node != target_node:
        topology = "route2"
        try:
            topology = str(client.get_health().get("topology") or "route2")
        except LabApiError:
            pass
        if topology == "route2":
            extra_flags = ""
            if args.cpus is not None:
                extra_flags += f" --cpus {args.cpus}"
            if args.mem is not None:
                extra_flags += f" --mem {args.mem:g}"
            if args.reservation:
                extra_flags += f" --reservation {shlex.quote(args.reservation)}"
            err.write(
                f"Workstation '{target_node}' runs independent per-node Slurm (Route 2); "
                f"cannot open an interactive srun PTY from '{local_node}'.\n"
                f"Run on {target_node}:\n"
                f"  ssh {target_node} 'lab dev --node {target_node} --gpus {args.gpus} --time {args.time}{extra_flags}'\n"
            )
            return 2

    return subprocess_runner(srun_argv)


def _handle_run(
    args: argparse.Namespace,
    client: LabApiClient,
    subprocess_runner: SubprocessRunner,
    out: TextIO,
    err: TextIO,
) -> int:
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
            "(e.g. `lab run --gpus 1 -- python train.py`).\n"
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

    reservation_name = args.reservation
    if not reservation_name and client.token:
        try:
            me = client.get_auth_me()
            if me.get("authenticated") and me.get("user"):
                reservation_name = detect_active_reservation(
                    node_view, me["user"]["user_id"], gpu_count=args.gpus
                )
        except LabApiError:
            pass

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
        if reservation_name:
            sbatch_argv.append(f"--reservation={reservation_name}")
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
        "reservation_name": reservation_name,
    }
    res = client.submit_job(payload)
    job = res["job"]
    res_note = (
        f", reservation={res['reservation_name']}"
        if res.get("reservation_name")
        else ""
    )
    out.write(
        f"Submitted #{job['job_id']} on {job['node_id']} as {res['local_username']} "
        f"({job['gpu_count']} GPU, {res['cpus']} vCPU, {res['mem_gb']:g} GB RAM, "
        f"qos={job['qos']}{res_note})\n"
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
        inbox = client.get_inbox()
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


def _handle_exit(out: TextIO) -> int:
    if os.environ.get("LABRACK_DEV_LEASE") == "1":
        out.write(
            "You are in a subprocess of a labrack dev lease. "
            "Run `labrack exit` directly at the interactive dev prompt to end the lease.\n"
        )
        return 0
    out.write(
        "Not inside an active labrack dev lease. Nothing was exited (your SSH session is untouched).\n"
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
    if sub in ("priority", "long"):
        walltime_minutes: Optional[int] = None
        if getattr(args, "walltime", None):
            try:
                walltime_minutes = parse_walltime(args.walltime)
            except ValueError as exc:
                err.write(f"Error: {exc}\n")
                return 1

        node_id = _resolve_node_for_job_request(
            client, args.job_id, getattr(args, "node", None)
        )
        payload: Dict[str, Any] = {
            "node_id": node_id,
            "job_id": args.job_id,
            "requested_qos": sub,
            "requested_walltime_minutes": walltime_minutes,
            "reason": args.reason,
        }
        res = client.submit_priority_request(payload)
        if getattr(args, "json", False):
            out.write(json.dumps(res, indent=2) + "\n")
            return 0
        wall_note = (
            f", walltime={res['requested_walltime_minutes']}m"
            if res.get("requested_walltime_minutes") is not None
            else ""
        )
        out.write(
            f"Submitted {sub} request {res['request_id']} for job #{res['job_id']} "
            f"on {res['node_id']} (status={res['status']}{wall_note}).\n"
        )
        return 0

    if sub == "reservation":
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

        collaborators: List[str] = []
        for raw_item in getattr(args, "collaborators", None) or []:
            for token in str(raw_item).split(","):
                cleaned = token.strip()
                if cleaned and cleaned not in collaborators:
                    collaborators.append(cleaned)

        payload = {
            "node_id": target_node,
            "gpu_count": int(args.gpus),
            "whole_node": bool(args.whole_node),
            "collaborators": collaborators,
            "start_time": args.start,
            "duration_hours": int(args.hours),
            "permanent": False,
            "reason": args.reason,
        }
        res = client.submit_reservation_request(payload)
        if getattr(args, "json", False):
            out.write(json.dumps(res, indent=2) + "\n")
            return 0
        scope_note = "whole node" if res.get("whole_node") else f"{res.get('gpu_count')} GPU(s)"
        out.write(
            f"Submitted reservation request {res['request_id']} on {res['node_id']} "
            f"({scope_note}, {res.get('duration_hours')}h, status={res['status']}).\n"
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
        res = client.mint_token(args.scope, args.label, assertion=assertion)
        out.write(
            f"Minted {res['scope']} token '{res['label']}' (id={res['token_id']}):\n"
        )
        out.write(f"{res['token']}\n")
        if args.save:
            saved = save_token(res["token"], base_url=client.base_url)
            out.write(f"Saved token to {saved}\n")
        return 0

    if sub == "list":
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
        help="Thin Helper API base URL (overrides LABGPU_URL / ~/.config/labgpu/config.json)",
    )
    common.add_argument(
        "--token",
        default=argparse.SUPPRESS,
        help="Personal CLI Bearer token (overrides LABGPU_TOKEN / saved credentials)",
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

    # dev
    dev_p = subparsers.add_parser(
        "dev",
        parents=[common],
        help="Start a short-TTL interactive GPU lease (srun --pty)",
    )
    dev_p.add_argument("--node", help="Target workstation ID (auto-detected if omitted)")
    dev_p.add_argument(
        "--gpus", type=int, default=1, help="GPU count (dev QOS allows 1)"
    )
    dev_p.add_argument(
        "--time", default="1h", help="Walltime limit (e.g. 30m, 1h, 2h; default 1h)"
    )
    dev_p.add_argument(
        "--cpus",
        type=int,
        help="Override default per-GPU CPUs (set lower on light jobs; CR_Core_Memory allocates whole physical cores, e.g. 2 logical CPUs/core under SMT)",
    )
    dev_p.add_argument(
        "--mem",
        type=float,
        help="Override default per-GPU host RAM in GB (set lower on light jobs for faster backfill)",
    )
    dev_p.add_argument("--min-vram", type=float, help="Minimum required VRAM (GB)")
    dev_p.add_argument("--reservation", help="Explicit Slurm reservation name")
    dev_p.add_argument(
        "--dry-run", action="store_true", help="Print resolved srun command and exit"
    )

    # run
    run_p = subparsers.add_parser(
        "run",
        parents=[common],
        help="Submit a batch training job with proportional CPU/RAM defaults",
    )
    run_p.add_argument("--node", help="Target workstation ID (auto-detected if omitted)")
    run_p.add_argument("--gpus", type=int, default=1, help="GPU count (default 1)")
    run_p.add_argument(
        "--time", default="12h", help="Walltime limit (e.g. 4h, 12h, 2d; default 12h)"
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
    run_p.add_argument("--reservation", help="Explicit Slurm reservation name")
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
    inbox_p.add_argument("--ack", metavar="MESSAGE_ID", help="Mark message read")
    inbox_p.add_argument("--snooze", metavar="MESSAGE_ID", help="Snooze notification")
    inbox_p.add_argument("--dismiss", metavar="MESSAGE_ID", help="Dismiss notification")
    inbox_p.add_argument("--json", action="store_true", help="Emit JSON output")

    # exit (safe outside dev lease; inside dev lease intercepted by interactive shell function)
    subparsers.add_parser(
        "exit",
        parents=[common],
        help="Exit an active `labrack dev` interactive lease cleanly without closing SSH",
    )

    # request (priority / long / reservation)
    req_p = subparsers.add_parser(
        "request",
        parents=[common],
        help="Submit admin-approval requests (priority QOS, long walltime, or Exclusive Reservation)",
    )
    req_sub = req_p.add_subparsers(dest="request_cmd", metavar="<request-type>")

    for req_kind, req_help in (
        ("priority", "Request admin-approved priority QOS for a queued job"),
        ("long", "Request extended (>72h) walltime via long QOS for a job"),
    ):
        rp = req_sub.add_parser(req_kind, parents=[common], help=req_help)
        rp.add_argument("job_id", help="Slurm Job ID to elevate/extend")
        rp.add_argument("--node", help="Target workstation ID (auto-detected if omitted)")
        rp.add_argument(
            "--walltime",
            help="Requested walltime (e.g. 4d, 96h, 5760m)",
        )
        rp.add_argument(
            "--reason", required=True, help="Concise justification for administrator review"
        )
        rp.add_argument("--json", action="store_true", help="Emit JSON output")

    res_p = req_sub.add_parser(
        "reservation",
        parents=[common],
        help="Request a strictly time-bounded Exclusive Reservation",
    )
    res_p.add_argument("--node", help="Target workstation ID (auto-detected if omitted)")
    res_p.add_argument(
        "--gpus", type=int, default=1, help="Number of GPUs to reserve (default 1)"
    )
    res_p.add_argument(
        "--whole-node",
        action="store_true",
        help="Reserve the entire workstation instead of partial GPUs",
    )
    res_p.add_argument(
        "--hours",
        type=int,
        required=True,
        help="Bounded reservation duration in hours (e.g. 24, 48)",
    )
    res_p.add_argument(
        "--start",
        help="Optional ISO-8601 start timestamp (e.g. 2026-12-12T09:00:00Z)",
    )
    res_p.add_argument(
        "--collaborators",
        action="append",
        help="Optional collaborator user_id(s), comma-separated or repeatable",
    )
    res_p.add_argument(
        "--reason", required=True, help="Justification for administrator review"
    )
    res_p.add_argument("--json", action="store_true", help="Emit JSON output")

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
        "--scope", choices=["cli", "agent"], default="cli", help="Token scope"
    )
    auth_tok.add_argument("--label", required=True, help="Human-readable device/agent label")
    auth_tok.add_argument("--node", help="Local workstation ID")
    auth_tok.add_argument(
        "--save", action="store_true", help="Save minted token to local CLI credentials"
    )

    auth_sub.add_parser(
        "list", parents=[common], help="List your active and revoked sessions/tokens"
    )

    auth_rev = auth_sub.add_parser(
        "revoke", parents=[common], help="Immediately revoke a session or Bearer token"
    )
    auth_rev.add_argument("token_id", help="Token ID to revoke (e.g. tok_...)")

    auth_url = auth_sub.add_parser(
        "set-url", parents=[common], help="Persist default Thin Helper API URL and node"
    )
    auth_url.add_argument("api_url", help="Thin Helper API base URL")
    auth_url.add_argument("--node", help="Default local workstation ID")

    register_coord_commands(subparsers)

    # Optional extension registrars
    for registrar in list(_EXTRA_REGISTRARS) + list(extra_registrars):
        registrar(subparsers)

    return parser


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

    if args.command_name == "exit":
        return _handle_exit(out)

    if args.command_name == "auth" and not getattr(args, "auth_cmd", None):
        parser.parse_args(["auth", "--help"])
        return 0

    if args.command_name == "request" and not getattr(args, "request_cmd", None):
        parser.parse_args(["request", "--help"])
        return 0

    url_override = getattr(args, "url", None)
    token_override = getattr(args, "token", None)

    factory: ClientFactory = client_factory or (
        lambda u, t: LabApiClient(base_url=u, token=t)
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
                return _handle_dev(args, client, runner, out, err)
            if args.command_name == "run":
                return _handle_run(args, client, runner, out, err)
            if args.command_name == "cancel":
                return _handle_cancel(args, client, out, err)
            if args.command_name == "inbox":
                return _handle_inbox(args, client, out, err)
            if args.command_name == "auth":
                return _handle_auth(args, client, provider, out, err)
            if args.command_name == "request":
                return _handle_request(args, client, out, err)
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
