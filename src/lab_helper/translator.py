"""Deterministic plain-language translator for Slurm job states and wait reasons."""

from __future__ import annotations

from typing import Literal, Optional, Tuple

from lab_helper.models import PlainLanguageExplanation

NormalizedJobState = Literal[
    "pending",
    "starting",
    "suspended",
    "running",
    "completing",
    "completed",
    "cancelled",
    "timeout",
    "failed",
    "unknown",
]

_STATE_MAP = {
    "PENDING": "pending",
    "PD": "pending",
    "CONFIGURING": "starting",
    "CF": "starting",
    "SUSPENDED": "suspended",
    "S": "suspended",
    "STOPPED": "suspended",
    "ST": "suspended",
    "RUNNING": "running",
    "R": "running",
    "COMPLETING": "completing",
    "CG": "completing",
    "COMPLETED": "completed",
    "CD": "completed",
    "CANCELLED": "cancelled",
    "CA": "cancelled",
    "TIMEOUT": "timeout",
    "TO": "timeout",
    "FAILED": "failed",
    "F": "failed",
    "OUT_OF_MEMORY": "failed",
    "OOM": "failed",
    "NODE_FAIL": "failed",
    "NF": "failed",
}

# Mapping of normalized raw reason -> (headline, detail, next_step)
_PENDING_REASON_MAP: dict[str, Tuple[str, str, str]] = {
    "Resources": (
        "Waiting for GPUs to become free",
        "All requested GPUs or companion CPU/RAM on this workstation are currently in use by running jobs.",
        "Your job will start automatically as soon as enough GPUs finish, or you can request a peer swap.",
    ),
    "Priority": (
        "Queued behind higher-priority jobs",
        "Other waiting jobs currently rank ahead in Fairshare or queue order on this workstation.",
        "Your wait-age boost increases continuously so you will move forward; if urgent, ask a teammate to swap or request admin priority.",
    ),
    "QOSMaxJobsPerUserLimit": (
        "Paused by your active job cap",
        "You have reached the per-user limit of concurrently running jobs for this QOS tier.",
        "This job will start automatically once one of your running jobs finishes or is cancelled.",
    ),
    "QOSMaxSubmitJobPerUserLimit": (
        "Submission limit reached",
        "You have reached the maximum number of submitted jobs allowed per person.",
        "Wait for an existing job to finish or cancel one before submitting another.",
    ),
    "QOSMaxGRESPerUser": (
        "Paused by your active GPU cap",
        "You are already using the maximum number of GPUs permitted for this QOS tier.",
        "This job will start once one of your current GPU allocations finishes.",
    ),
    "AssocGrpGRES": (
        "Waiting for lab GPU quota",
        "Current running workloads have reached the configured GPU allocation limit for this group.",
        "Your job will start automatically as running jobs release GPUs.",
    ),
    "QOSGrpCpuLimit": (
        "Waiting for CPU pool core quota",
        "Running CPU-only jobs have reached this workstation's CPU partition core ceiling.",
        "Your job will start automatically as running CPU jobs release cores, or consider another workstation.",
    ),
    "QOSGrpMemLimit": (
        "Waiting for CPU pool memory quota",
        "Running CPU-only jobs have reached this workstation's CPU partition memory ceiling.",
        "Your job will start automatically as running CPU jobs release memory, or consider another workstation.",
    ),
    "ReqNodeNotAvail": (
        "Target workstation currently unavailable",
        "The requested workstation is offline, draining, or under maintenance.",
        "Check workstation health on the dashboard or consider submitting to another workstation where your data is ready.",
    ),
    "Reservation": (
        "Held by an active Exclusive Reservation",
        "GPUs on this workstation are temporarily reserved for a time-bounded sprint or deadline.",
        "Your job will start once the reservation ends or is released early, or when unreserved GPUs free up.",
    ),
    "Dependency": (
        "Waiting for a prerequisite job",
        "This job depends on an earlier job finishing before it can start.",
        "Once the prerequisite job completes, this job will enter normal scheduling automatically.",
    ),
    "DependencyNeverSatisfied": (
        "Prerequisite job ended before starting",
        "The prerequisite job this job depended on was cancelled or failed before starting.",
        "This dependency will be cleared automatically on the next scheduler reconcile tick, or you can cancel and resubmit.",
    ),
    "BeginTime": (
        "Scheduled for a future start time",
        "This job was submitted with a deferred start time.",
        "It will become eligible to run automatically at the scheduled time.",
    ),
    "JobHeldUser": (
        "Held by you",
        "You placed this pending job on hold.",
        "Release the hold when you are ready for it to resume queuing.",
    ),
    "JobHeldAdmin": (
        "Held by a lab administrator",
        "An administrator temporarily paused this job.",
        "Check your private inbox or contact a lab administrator for details.",
    ),
    "None": (
        "Queued and ready to schedule",
        "Slurm is evaluating the next available slot on this workstation.",
        "No action needed; status will update on the next scheduling cycle.",
    ),
}


def normalize_slurm_state(raw_state: str) -> NormalizedJobState:
    """Normalize a Slurm state string into a stable API enum value."""
    token = raw_state.strip().upper().split()[0] if raw_state.strip() else ""
    return _STATE_MAP.get(token, "unknown")  # type: ignore[return-value]


def _normalize_raw_reason(raw_reason: Optional[str]) -> str:
    clean = (raw_reason or "None").strip()
    if clean.startswith("(") and clean.endswith(")") and len(clean) > 2:
        clean = clean[1:-1].strip()
    if clean in _PENDING_REASON_MAP:
        return clean
    base = clean.split(",", 1)[0].split("(", 1)[0].split()[0] if clean else ""
    if base in _PENDING_REASON_MAP:
        return base
    return "Unknown"


def _format_cpu_ram_summary(
    requested_cpus: Optional[int], requested_mem_gb: Optional[float]
) -> str:
    parts = []
    if requested_cpus is not None:
        parts.append(f"{requested_cpus} vCPU")
    if requested_mem_gb is not None:
        parts.append(f"{requested_mem_gb:g} GB RAM")
    return ", ".join(parts) if parts else "CPU/RAM resources"


def _explain_resources_wait(
    *,
    cpu_only: bool,
    gpu_count: int,
    requested_cpus: Optional[int],
    requested_mem_gb: Optional[float],
    free_gpus: Optional[int],
    free_cpus: Optional[int],
    free_mem_gb: Optional[float],
) -> Tuple[str, str, str]:
    short_cpu = (
        free_cpus is not None
        and requested_cpus is not None
        and requested_cpus > free_cpus
    )
    short_mem = (
        free_mem_gb is not None
        and requested_mem_gb is not None
        and requested_mem_gb > free_mem_gb
    )

    if cpu_only:
        if short_cpu and short_mem:
            return (
                "Waiting for CPU and RAM to become free",
                f"This CPU-only job requests {requested_cpus} vCPU and {requested_mem_gb:g} GB RAM, "
                f"while {free_cpus} vCPU and {free_mem_gb:g} GB RAM are currently free on this workstation.",
                "Your job will start automatically once enough CPU cores and memory finish, or consider another workstation.",
            )
        if short_mem:
            return (
                "Waiting for RAM to become free",
                f"This CPU-only job requests {requested_mem_gb:g} GB RAM, while {free_mem_gb:g} GB RAM "
                f"is currently free on this workstation.",
                "Your job will start automatically once enough memory finishes, or resubmit with a smaller --mem.",
            )
        if short_cpu:
            return (
                "Waiting for CPU cores to become free",
                f"This CPU-only job requests {requested_cpus} vCPU, while {free_cpus} vCPU "
                f"is currently free on this workstation.",
                "Your job will start automatically once enough CPU cores finish, or resubmit with fewer --cpus.",
            )
        return (
            "Waiting for CPU/RAM capacity to become free",
            "Available CPU cores or memory within this workstation's CPU pool are currently in use by running jobs.",
            "Your job will start automatically once enough CPU and RAM finish, or consider another workstation.",
        )

    if free_gpus is not None and free_gpus >= gpu_count:
        if short_cpu and short_mem:
            return (
                "Waiting for companion CPU and RAM",
                f"{free_gpus} GPU(s) are free, but this job requests {requested_cpus} vCPU and "
                f"{requested_mem_gb:g} GB RAM (currently {free_cpus} vCPU and {free_mem_gb:g} GB RAM free).",
                "Wait for running jobs to release CPU/RAM, or resubmit with smaller --cpus/--mem.",
            )
        if short_mem:
            return (
                "Waiting for companion RAM to become free",
                f"{free_gpus} GPU(s) are free, but this job requests {requested_mem_gb:g} GB RAM "
                f"(currently {free_mem_gb:g} GB RAM free).",
                "Wait for running jobs to release memory, or resubmit with a smaller --mem request.",
            )
        if short_cpu:
            return (
                "Waiting for companion CPU cores to become free",
                f"{free_gpus} GPU(s) are free, but this job requests {requested_cpus} vCPU "
                f"(currently {free_cpus} vCPU free).",
                "Wait for running jobs to release CPU cores, or resubmit with fewer --cpus.",
            )
        return _PENDING_REASON_MAP["Resources"]

    if free_gpus is not None and (short_cpu or short_mem):
        return (
            "Waiting for GPUs and companion CPU/RAM",
            f"Requested {gpu_count} GPU(s) ({free_gpus} free) and companion CPU/RAM are currently in use by running jobs.",
            "Your job will start automatically as soon as resources free up, or you can request a peer swap.",
        )

    return _PENDING_REASON_MAP["Resources"]


def translate_job_state(
    raw_state: str,
    raw_reason: str = "None",
    *,
    qos: str = "normal",
    gpu_count: int = 1,
    is_cpu_only: Optional[bool] = None,
    requested_cpus: Optional[int] = None,
    requested_mem_gb: Optional[float] = None,
    free_gpus: Optional[int] = None,
    free_cpus: Optional[int] = None,
    free_mem_gb: Optional[float] = None,
    voluntary_yield_active: bool = False,
    estimated_start_window: Optional[str] = None,
) -> PlainLanguageExplanation:
    """Translate raw Slurm state and wait reason into plain human language."""
    normalized = normalize_slurm_state(raw_state)
    clean_reason = _normalize_raw_reason(raw_reason)
    cpu_only = is_cpu_only if is_cpu_only is not None else (gpu_count == 0)
    raw_state = raw_state.strip().upper().partition(" ")[0]
    if raw_state not in _STATE_MAP:
        raw_state = "UNKNOWN"
    if normalized in {"starting", "suspended"}:
        starting = normalized == "starting"
        return PlainLanguageExplanation(
            headline="Preparing allocated resources" if starting else "Job paused",
            detail="The workstation is preparing the job." if starting else "Execution is paused.",
            next_step="Wait for the next scheduler update.",
            raw_state=raw_state,
            raw_reason=clean_reason,
        )

    if normalized == "running":
        if cpu_only:
            res_summary = _format_cpu_ram_summary(requested_cpus, requested_mem_gb)
            if qos == "dev":
                return PlainLanguageExplanation(
                    headline="Interactive CPU debug session active",
                    detail=f"Running CPU-only ({res_summary}) under the short-TTL dev QOS.",
                    next_step="Exit your interactive shell when finished so the CPU and RAM return to the pool immediately.",
                    raw_state=raw_state,
                    raw_reason=clean_reason,
                )
            return PlainLanguageExplanation(
                headline="Running on CPU pool",
                detail=f"Actively executing CPU-only ({res_summary}).",
                next_step="Monitor progress or cancel anytime if you want to free CPU and RAM early.",
                raw_state=raw_state,
                raw_reason=clean_reason,
            )
        if qos == "dev":
            return PlainLanguageExplanation(
                headline="Interactive debug session active",
                detail=f"Running with {gpu_count} exclusive GPU(s) under the short-TTL dev QOS.",
                next_step="Exit your interactive shell when finished so the GPU returns to the pool immediately.",
                raw_state=raw_state,
                raw_reason=clean_reason,
            )
        return PlainLanguageExplanation(
            headline="Running on exclusive GPUs",
            detail=f"Actively executing on {gpu_count} exclusively allocated GPU(s).",
            next_step="Monitor progress or cancel anytime if you want to free the GPU early.",
            raw_state=raw_state,
            raw_reason=clean_reason,
        )

    if normalized == "completing":
        if cpu_only:
            return PlainLanguageExplanation(
                headline="Cleaning up processes",
                detail="Slurm is terminating the job cgroup and releasing allocated CPU and RAM.",
                next_step="CPU and RAM will return to free capacity automatically once cleanup finishes.",
                raw_state=raw_state,
                raw_reason=clean_reason,
            )
        return PlainLanguageExplanation(
            headline="Cleaning up processes",
            detail="Slurm is terminating the job cgroup and verifying GPU processes have exited.",
            next_step="GPUs will return to free capacity automatically once cleanup finishes.",
            raw_state=raw_state,
            raw_reason=clean_reason,
        )

    if normalized == "completed":
        return PlainLanguageExplanation(
            headline="Finished cleanly",
            detail="The job exited normally and released all GPU, CPU, and RAM allocations.",
            next_step="No action needed.",
            raw_state=raw_state,
            raw_reason=clean_reason,
        )

    if normalized == "cancelled":
        return PlainLanguageExplanation(
            headline="Cancelled",
            detail="The job was cancelled and its process tree has been cleaned up.",
            next_step="Resubmit when ready.",
            raw_state=raw_state,
            raw_reason=clean_reason,
        )

    if normalized == "timeout":
        return PlainLanguageExplanation(
            headline="Stopped at walltime limit",
            detail="The job reached its declared walltime and was stopped after the grace period.",
            next_step="Resume from your latest checkpoint with a suitable walltime.",
            raw_state=raw_state,
            raw_reason=clean_reason,
        )

    if normalized == "failed":
        return PlainLanguageExplanation(
            headline="Exited with an error",
            detail="The job terminated abnormally or hit a resource/node error.",
            next_step="Inspect your local job log on the workstation before re-running.",
            raw_state=raw_state,
            raw_reason=clean_reason,
        )

    if normalized == "pending":
        if voluntary_yield_active and clean_reason in {"Priority", "Resources", "None"}:
            headline = "Stepped back voluntarily in queue"
            detail = (
                "You voluntarily yielded queue position so teammates behind you can start first."
            )
            next_step = "You can undo your step-back anytime while the job is still pending."
        elif clean_reason == "Resources":
            headline, detail, next_step = _explain_resources_wait(
                cpu_only=cpu_only,
                gpu_count=gpu_count,
                requested_cpus=requested_cpus,
                requested_mem_gb=requested_mem_gb,
                free_gpus=free_gpus,
                free_cpus=free_cpus,
                free_mem_gb=free_mem_gb,
            )
        elif clean_reason in _PENDING_REASON_MAP:
            headline, detail, next_step = _PENDING_REASON_MAP[clean_reason]
        else:
            headline = "Waiting in queue"
            detail = f"Slurm reported wait condition '{clean_reason}' on this workstation."
            next_step = "Expand raw Slurm details for diagnostics or check workstation status."

        if estimated_start_window:
            detail = f"{detail} Estimated start: {estimated_start_window}."

        return PlainLanguageExplanation(
            headline=headline,
            detail=detail,
            next_step=next_step,
            raw_state=raw_state,
            raw_reason=clean_reason,
        )

    return PlainLanguageExplanation(
        headline="Status temporarily unknown",
        detail=f"Slurm reported an unrecognized state '{raw_state}'.",
        next_step="Wait for the next refresh cycle or check workstation connectivity.",
        raw_state=raw_state,
        raw_reason=clean_reason,
    )
