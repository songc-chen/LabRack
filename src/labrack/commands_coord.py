"""Queue coordination CLI subcommands (`lab yield` and `lab swap`) (#07)."""

from __future__ import annotations

import argparse
import json
from typing import Any, Dict, List, Optional, TextIO

from labrack.client import LabApiClient, LabApiError, LabCliError


def _common_parent() -> argparse.ArgumentParser:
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
    return common


def _resolve_node_for_job(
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


def _handle_yield(
    args: argparse.Namespace,
    client: LabApiClient,
    out: TextIO,
    err: TextIO,
) -> int:
    undo = bool(getattr(args, "undo", False))
    node_id = _resolve_node_for_job(client, args.job_id, getattr(args, "node", None))

    res: Dict[str, Any] = client.request(
        "POST",
        f"/api/v1/jobs/{node_id}/{args.job_id}/yield",
        json={"undo": undo},
    )
    if getattr(args, "json", False):
        out.write(json.dumps(res, indent=2) + "\n")
        return 0

    pos = res.get("new_queue_position")
    pos_str = f"#{pos}" if pos is not None else "-"
    action_label = "Undid yield" if res.get("undo") else "Stepped back"
    out.write(
        f"{action_label} on job #{res['job_id']} ({res['node_id']}): "
        f"Nice={res['applied_nice']}, queue position={pos_str} "
        f"(audit={res['audit_id']})\n"
    )
    return 0


def _handle_swap_respond(
    args: argparse.Namespace,
    client: LabApiClient,
    out: TextIO,
    err: TextIO,
) -> int:
    swap_id: str = args.respond
    want_preview = bool(getattr(args, "preview", False))
    want_agree = bool(getattr(args, "agree", False))
    want_not_now = bool(getattr(args, "not_now", False))
    want_yield_requeue = bool(getattr(args, "yield_requeue", False))
    checkpoint_saved = bool(getattr(args, "checkpoint_saved", False))
    work_dir = getattr(args, "work_dir", None)
    command = getattr(args, "command", None)
    script_path = getattr(args, "script", None)

    if getattr(args, "job_id", None) or getattr(args, "target_job_id", None):
        err.write(
            "Error: --respond cannot be combined with positional <job_id> <target_job_id> arguments.\n"
        )
        return 2

    chosen = sum(
        1
        for flag in (want_preview, want_agree, want_not_now, want_yield_requeue)
        if flag
    )
    if chosen == 0:
        err.write(
            "Error: --respond requires one of --agree, --not-now, "
            "--yield-requeue --checkpoint-saved, or --preview.\n"
        )
        return 2
    if chosen > 1:
        err.write(
            "Error: specify only one of --agree, --not-now, --yield-requeue, or --preview.\n"
        )
        return 2
    if not want_yield_requeue and (
        checkpoint_saved
        or work_dir is not None
        or command is not None
        or script_path is not None
    ):
        err.write(
            "Error: --checkpoint-saved, --work-dir, --command, and --script can only be used with --yield-requeue.\n"
        )
        return 2

    if want_preview:
        preview_res = client.preview_swap_handover(swap_id)
        if getattr(args, "json", False):
            out.write(json.dumps(preview_res, indent=2) + "\n")
            return 0
        status_label = "ELIGIBLE" if preview_res.get("eligible") else "ACTION_NEEDED"
        req_job = preview_res.get("requester_job") or {}
        req_owner = preview_res.get("requester_owner") or {}
        req_owner_name = (
            req_owner.get("display_name") or req_owner.get("user_id") or "peer"
        )
        out.write(
            f"Phase 2 Handover Preview ({status_label}) for swap {preview_res['swap_id']} "
            f"on {preview_res['node_id']}:\n"
        )
        out.write(
            f"  Your running job: #{preview_res['original_job_id']} (qos={preview_res['qos']}, "
            f"remaining={preview_res['remaining_walltime_minutes']}m / "
            f"{preview_res['original_walltime_minutes']}m)\n"
        )
        out.write(
            f"  Locked requester: #{req_job.get('job_id', '-')} ({req_owner_name}, "
            f"qos={req_job.get('qos', '-')}, pos=#{req_job.get('queue_position', '-')})\n"
        )
        if preview_res.get("recoverable"):
            launch_spec = (
                preview_res.get("script_path")
                or preview_res.get("command")
                or "-"
            )
            out.write(
                f"  Pre-filled launch: work_dir={preview_res.get('work_dir')} "
                f"| launch={launch_spec}\n"
            )
        else:
            out.write(
                "  Pre-filled launch: not recovered (supply --work-dir and --command or --script)\n"
            )
        if preview_res.get("path_error"):
            out.write(f"  Path check: {preview_res['path_error']}\n")
        if preview_res.get("blocker_message"):
            out.write(f"  Blocker: {preview_res['blocker_message']}\n")
        return 0

    if want_yield_requeue and not checkpoint_saved:
        err.write(
            "Error: --yield-requeue requires --checkpoint-saved to confirm your running "
            "job saved its checkpoint (or pass --preview first).\n"
        )
        return 2

    decision = (
        "agree"
        if want_agree
        else "not_now"
        if want_not_now
        else "yield_requeue"
    )
    res = client.respond_swap(
        swap_id,
        decision=decision,
        checkpoint_confirmed=checkpoint_saved,
        work_dir=work_dir,
        script_path=script_path,
        command=command,
    )
    if getattr(args, "json", False):
        out.write(json.dumps(res, indent=2) + "\n")
        return 0

    handover = res.get("handover_result")
    if isinstance(handover, dict):
        new_job = handover.get("new_job") or {}
        new_job_id = new_job.get("job_id", "-")
        pos = handover.get("new_queue_position")
        pos_str = f"#{pos}" if pos is not None else "-"
        dep_str = handover.get("dependency") or "none"
        target_owner = handover.get("target_owner") or {}
        target_owner_name = (
            target_owner.get("display_name")
            or target_owner.get("user_id")
            or "peer"
        )
        out.write(
            f"Yielded & re-queued #{handover['original_job_id']} -> #{new_job_id} "
            f"on {handover['node_id']} "
            f"(swap={res['swap_id']}, qos={handover['qos']}, "
            f"remaining_walltime={handover['remaining_walltime_minutes']}m, "
            f"requester=#{handover['target_job_id']} [{target_owner_name}], "
            f"dependency={dep_str}, queue_position={pos_str}, "
            f"Nice={handover['applied_nice']}, audit={handover['audit_id']})\n"
        )
        return 0

    out.write(
        f"Swap {res['swap_id']} on {res['node_id']}: status={res['status']}, "
        f"stage={res.get('stage', 'pending_peers')}"
        + (f" (audit={res['audit_id']})" if res.get("audit_id") else "")
        + "\n"
    )
    return 0


def _handle_swap(
    args: argparse.Namespace,
    client: LabApiClient,
    out: TextIO,
    err: TextIO,
) -> int:
    if getattr(args, "respond", None):
        return _handle_swap_respond(args, client, out, err)

    if any(
        (
            bool(getattr(args, "agree", False)),
            bool(getattr(args, "not_now", False)),
            bool(getattr(args, "yield_requeue", False)),
            bool(getattr(args, "checkpoint_saved", False)),
            getattr(args, "work_dir", None) is not None,
            getattr(args, "command", None) is not None,
            getattr(args, "script", None) is not None,
        )
    ):
        err.write(
            "Error: response flags (--agree, --not-now, --yield-requeue, --checkpoint-saved, "
            "--work-dir, --command, --script) require --respond <swap_id>.\n"
        )
        return 2

    if not args.job_id or not args.target_job_id:
        err.write(
            "Error: provide <job_id> <target_job_id> to request a swap, "
            "or --respond <swap_id> to respond to an existing request.\n"
        )
        return 2

    node_id = _resolve_node_for_job(client, args.job_id, getattr(args, "node", None))

    if getattr(args, "preview", False):
        preview: Dict[str, Any] = client.request(
            "POST",
            "/api/v1/swaps/preview",
            json={
                "node_id": node_id,
                "requester_job_id": args.job_id,
                "target_job_id": args.target_job_id,
            },
        )
        if getattr(args, "json", False):
            out.write(json.dumps(preview, indent=2) + "\n")
            return 0

        owners = ", ".join(
            o["display_name"] for o in preview.get("bypassed_owners", [])
        )
        out.write(
            f"Swap Preview ({preview['kind']} on {preview['node_id']}): "
            f"{preview['comparison_summary']}\n"
        )
        if preview.get("two_phase"):
            p1 = ", ".join(
                o["display_name"]
                for o in preview.get("phase1_bypassed_owners", [])
            )
            p2 = (preview.get("running_target_owner") or {}).get(
                "display_name", "running owner"
            )
            out.write(f"Two-phase handover: Phase 1 ({p1}) -> Phase 2 ({p2})\n")
        else:
            out.write(
                f"Consent required from ({preview['consent_required_count']}): {owners}\n"
            )
        return 0

    payload: Dict[str, Any] = {
        "node_id": node_id,
        "requester_job_id": args.job_id,
        "target_job_id": args.target_job_id,
    }
    if getattr(args, "reason", None):
        payload["reason_chip"] = args.reason
    if getattr(args, "note", None):
        payload["note"] = args.note

    swap: Dict[str, Any] = client.request("POST", "/api/v1/swaps", json=payload)
    if getattr(args, "json", False):
        out.write(json.dumps(swap, indent=2) + "\n")
        return 0

    stage = swap.get("stage", "pending_peers")
    if stage == "running_owner":
        target_owner = (swap.get("running_target_owner") or {}).get(
            "display_name", "running owner"
        )
        recipients_str = target_owner
    else:
        recipients_str = ", ".join(
            o["display_name"] for o in swap.get("phase1_owners", [])
        ) or ", ".join(
            o["display_name"] for o in swap.get("bypassed_owners", [])
        )

    out.write(
        f"Created {swap['kind']} swap request {swap['swap_id']} on {swap['node_id']} "
        f"(#{swap['requester_job_id']} ahead of #{swap['target_job_id']}, stage={stage}).\n"
    )
    out.write(
        f"Sent 1-to-1 consent card(s) to: {recipients_str} (expires {swap['expires_at']}).\n"
    )
    return 0


def register_coord_commands(subparsers: argparse._SubParsersAction) -> None:
    """Register `lab yield` and `lab swap` coordination subcommands."""
    common = _common_parent()

    yield_p = subparsers.add_parser(
        "yield",
        parents=[common],
        help="Voluntarily step back (or undo) on a pending batch job",
    )
    yield_p.add_argument(
        "job_id",
        help="Pending batch Slurm Job ID (normal/long/priority)",
    )
    yield_p.add_argument(
        "--node", help="Target workstation ID (auto-detected if omitted)"
    )
    yield_p.add_argument(
        "--undo",
        action="store_true",
        help="Restore original queue priority while the job is still pending",
    )
    yield_p.add_argument("--json", action="store_true", help="Emit JSON output")
    yield_p.set_defaults(handler=_handle_yield)

    swap_p = subparsers.add_parser(
        "swap",
        parents=[common],
        help="Request or respond to a peer queue swap / running-job handover",
    )
    swap_p.add_argument(
        "job_id",
        nargs="?",
        default=None,
        help="Your pending batch Slurm Job ID (normal/long/priority)",
    )
    swap_p.add_argument(
        "target_job_id",
        nargs="?",
        default=None,
        help="Target teammate's running [0] or preceding pending batch Job ID",
    )
    swap_p.add_argument(
        "--node", help="Target workstation ID (auto-detected if omitted)"
    )
    swap_p.add_argument(
        "--reason", help="Optional quick-pick reason chip (may be left blank)"
    )
    swap_p.add_argument(
        "--note", help="Optional one-line context note for peers (may be left blank)"
    )
    swap_p.add_argument(
        "--preview",
        action="store_true",
        help="Preview swap or Phase 2 handover details without mutating state",
    )
    swap_p.add_argument(
        "--respond",
        metavar="SWAP_ID",
        default=None,
        help="Respond to an existing swap or Phase 2 running-job handover request",
    )
    swap_p.add_argument(
        "--agree",
        action="store_true",
        help="Agree to a Phase 1 pending peer swap request",
    )
    swap_p.add_argument(
        "--not-now",
        dest="not_now",
        action="store_true",
        help="Calmly decline a Phase 1 or Phase 2 swap request",
    )
    swap_p.add_argument(
        "--yield-requeue",
        dest="yield_requeue",
        action="store_true",
        help="Execute Phase 2 Yield & Re-queue on your running job (requires --checkpoint-saved)",
    )
    swap_p.add_argument(
        "--checkpoint-saved",
        dest="checkpoint_saved",
        action="store_true",
        help="Confirm your running job saved its checkpoint before cancelling and re-queuing",
    )
    swap_p.add_argument(
        "--work-dir",
        dest="work_dir",
        default=None,
        help="Optional working directory override for Phase 2 re-queueing",
    )
    swap_p.add_argument(
        "--command",
        dest="command",
        default=None,
        help="Optional launch command override for Phase 2 re-queueing",
    )
    swap_p.add_argument(
        "--script",
        dest="script",
        default=None,
        help="Optional batch script path override for Phase 2 re-queueing",
    )
    swap_p.add_argument("--json", action="store_true", help="Emit JSON output")
    swap_p.set_defaults(handler=_handle_swap)


# Alias expected by cli.py auto-registration hook.
register_commands = register_coord_commands
