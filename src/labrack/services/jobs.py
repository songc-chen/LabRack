"""Authenticated job submission, cancellation, and owner-private history service (#05)."""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Tuple

from labrack.adapters.ports import (
    AdapterError,
    NodePrivilegeError,
    NodeUnreachableError,
    SlurmAdapter,
    SlurmSubmitError,
)
from labrack.adapters.slurm_route2 import is_interactive_accounting_job

if TYPE_CHECKING:
    from labrack.services.nice_reconciler import NiceReconciler
from labrack.config import HelperConfig, NodeConfig
from labrack.identity import IdentityResolver
from labrack.models import (
    JobOwnerRef,
    PublicJobView,
    QosName,
    RawAccountingJob,
    RawJobSubmission,
    RawSlurmJob,
)
from labrack.ranking import pending_pool_ranks
from labrack.schemas.jobs import (
    CompletedJobView,
    JobCancelResponse,
    JobRerunRequest,
    JobSubmitRequest,
    JobSubmitResponse,
    JobTemplateView,
    MyHistoryResponse,
    MyJobsResponse,
    PrivateJobView,
)
from labrack.services.admin_usage import compute_job_efficiency_metrics
from labrack.services.partition_defaults import (
    fetch_node_partition_defaults,
    is_gpu_shared_ram_mode,
    resolve_partition_preview_defaults,
)
from labrack.store import JobTemplateRecord, OperationalStore
from labrack.translator import normalize_slurm_state, translate_job_state

ClockFn = Callable[[], datetime]
logger = logging.getLogger(__name__)

_ACTIVE_RUNNING_STATES = {"running", "starting", "suspended", "completing"}
_TERMINAL_STATES = {"completed", "cancelled", "timeout", "failed"}
_SCHEDULABLE_NODE_STATES = {
    "idle",
    "mixed",
    "mix",
    "allocated",
    "alloc",
    "completing",
    "comp",
}
_SUBMIT_INFRA_ERROR_MARKERS = (
    "unable to contact slurm controller",
    "slurm_receive_msg",
    "socket timed out",
    "timed out",
    "timeout expired",
    "connection refused",
    "transport endpoint",
    "munge",
    "node agent privilege",
    "node agent unreachable",
)
_SUBMIT_PERMISSION_ERROR_MARKERS = (
    "access/permission denied",
    "not authorized for reservation",
    "invalid account or account/partition",
    "permission denied",
)
_EXPLICIT_CONFIG_CONSTRAINT_CUES = (
    "invalid gres",
    "requested tres",
    "exceeds",
    "invalid feature",
    "invalid partition",
    "memory specification",
    "requested cpu",
    "requested memory",
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class JobValidationError(ValueError):
    """Raised when a job request violates node capacity, QOS, or path rules (HTTP 400)."""


class JobChoiceError(JobValidationError):
    """A new submission lacks an explicit duration or resource choice."""

    def __init__(self, error_code: str, message: str):
        super().__init__(message)
        self.error_code = error_code


class JobForbiddenError(PermissionError):
    """Raised when policy, account mapping, or ownership forbids an action (HTTP 403)."""


class JobNotFoundError(LookupError):
    """Raised when a workstation, job, or template is not found (HTTP 404)."""


class JobUnavailableError(RuntimeError):
    """Raised when the target workstation's Slurm adapter is unreachable (HTTP 503)."""


def _format_estimated_window(
    now: datetime, estimated: Optional[datetime]
) -> Optional[str]:
    if estimated is None:
        return None
    delta_minutes = max(0, int((estimated - now).total_seconds() // 60))
    if delta_minutes < 1:
        return "in <1 min"
    if delta_minutes < 60:
        return f"in ~{delta_minutes}m"
    hours, mins = divmod(delta_minutes, 60)
    if mins == 0:
        return f"in ~{hours}h"
    return f"in ~{hours}h {mins}m"


def _strip_sbatch_prefix(message: str, node_id: str) -> str:
    prefix = f"sbatch failed on {node_id}:"
    cleaned = message.strip()
    if cleaned.lower().startswith(prefix.lower()):
        return cleaned[len(prefix) :].strip()
    return cleaned


def _is_submit_infra_error(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _SUBMIT_INFRA_ERROR_MARKERS)


def _is_submit_permission_error(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _SUBMIT_PERMISSION_ERROR_MARKERS)


def _translate_submit_adapter_error(
    message: str,
    *,
    node_id: str,
    qos: str,
    max_submit_jobs: int,
    partition: str = "main",
    gpu_count: int = 1,
    walltime_minutes: Optional[int] = None,
    corroborated_config_mismatch: bool = False,
) -> str:
    """Translate raw Slurm sbatch policy rejections into actionable user guidance."""
    lowered = message.lower()
    if any(
        token in lowered
        for token in (
            "qosmaxsubmitjobperuserlimit",
            "qosmaxjobsperuserlimit",
            "maxsubmitjobsperuser",
            "job submit limit",
        )
    ):
        code = (
            "QOSMaxJobsPerUserLimit"
            if "qosmaxjobsperuserlimit" in lowered
            else "QOSMaxSubmitJobPerUserLimit"
        )
        limit_phrase = (
            f"active job limit ({max_submit_jobs} jobs)"
            if qos == "normal"
            else "active job limit"
        )
        return (
            f"You have reached the {limit_phrase} for QOS '{qos}' on {node_id}. "
            "Wait for a running job to finish or cancel a queued job in My Jobs "
            f"(or run `labrack cancel <job_id>`) before submitting again ({code})."
        )
    if any(
        token in lowered
        for token in (
            "qosmaxwalldurationperjoblimit",
            "maxwalldurationperjoblimit",
        )
    ):
        wall_label = f" ({walltime_minutes}m)" if walltime_minutes is not None else ""
        return (
            f"Requested walltime{wall_label} exceeds the walltime limit for QOS '{qos}' "
            f"on {node_id}. Reduce --time or request an extended walltime exception "
            "(QOSMaxWallDurationPerJobLimit)."
        )
    if any(
        token in lowered
        for token in (
            "qosmaxtresperjob",
            "maxtresperjob",
        )
    ):
        return (
            f"Requested resources ({gpu_count} GPU(s)) exceed the per-job TRES limit "
            f"for QOS '{qos}' on {node_id}. Reduce requested GPUs/CPUs/memory or switch QOS "
            "(QOSMaxTRESPerJob)."
        )
    if "requested node configuration is not available" in lowered and corroborated_config_mismatch:
        return (
            f"The requested resources or partition '{partition}' are not available on {node_id}. "
            "Verify GPU count, CPU/RAM overrides, and target partition before retrying "
            "(Requested node configuration is not available)."
        )
    return message


class JobsService:
    """Handles proportional defaults, validation, and private history."""

    def __init__(
        self,
        *,
        config: HelperConfig,
        slurm: SlurmAdapter,
        store: OperationalStore,
        identity: Optional[IdentityResolver] = None,
        clock: ClockFn = _utc_now,
        nice_reconciler: Optional["NiceReconciler"] = None,
    ) -> None:
        self._config = config
        self._slurm = slurm
        self._store = store
        self._identity = identity or IdentityResolver(config.users)
        self._clock = clock
        self._nice_reconciler = nice_reconciler

    def submit_job(
        self,
        owner_user_id: str,
        req: JobSubmitRequest,
        *,
        source: str = "web",
        from_rerun: bool = False,
        existing_template_id: Optional[str] = None,
        existing_created_at: Optional[datetime] = None,
        mem_explicit_override: bool = False,
    ) -> JobSubmitResponse:
        policy = self._config.policy
        if not policy.allow_web_submit and source in {"web", "agent"}:
            raise JobForbiddenError(
                "Web and Agent job submission is disabled by policy (allow_web_submit=False). "
                "Use the lab CLI or native Slurm commands."
            )

        node = self._config.get_node(req.node_id)
        if node is None:
            raise JobNotFoundError(f"Unknown workstation: {req.node_id}")

        local_username = self._identity.local_username_for(owner_user_id, req.node_id)
        if not local_username:
            raise JobForbiddenError(
                f"User '{owner_user_id}' has no mapped local Linux account on workstation '{req.node_id}'."
            )

        walltime_minutes = req.walltime_minutes
        if walltime_minutes is None:
            raise JobChoiceError(
                "TIME_REQUIRED",
                "Set --time to your best estimate so Slurm can backfill shorter jobs. "
                "Example: sbatch --gpus=1 --time=00:30:00 train.sh",
            )
        if req.gpu_count is None:
            if (req.partition or "").strip() != node.cpu_partition:
                raise JobChoiceError(
                    "GPU_CHOICE_REQUIRED",
                    "Select GPUs or use -p cpu for CPU-only work. "
                    "Example: sbatch --gpus=1 --time=00:30:00 train.sh",
                )
            req = req.model_copy(update={"gpu_count": 0})

        is_cpu_only = req.gpu_count == 0
        partition = (
            req.partition.strip()
            if req.partition and req.partition.strip()
            else (node.cpu_partition if is_cpu_only else node.partition)
        )
        part_map = fetch_node_partition_defaults(
            self._slurm, node, extra_partitions=(partition,)
        )
        gpu_shared_ram = not is_cpu_only and is_gpu_shared_ram_mode(
            node, part_map, gpu_partition=partition
        )
        stripped_ram_warning: Optional[str] = None
        if gpu_shared_ram and req.mem_gb is not None:
            if from_rerun and not mem_explicit_override:
                stripped_ram_warning = (
                    f"Removed saved RAM request ({req.mem_gb:g} GB) because {node.node_id} "
                    f"uses shared host RAM on '{partition}'."
                )
                req = req.model_copy(update={"mem_gb": None})
            else:
                raise JobValidationError(
                    f"GPU jobs on {node.node_id} ('{partition}') use shared host RAM and do not "
                    "accept explicit memory requests (--mem / --mem-per-cpu / --mem-per-gpu). "
                    "Remove the RAM option and retry."
                )

        proportional_defaults_applied = req.cpus is None or (
            not gpu_shared_ram and req.mem_gb is None
        )
        def_cpus_per_gpu, def_mem_gb_per_gpu, def_mem_gb_per_cpu = (
            resolve_partition_preview_defaults(
                node,
                part_map,
                gpu_partition=node.partition if is_cpu_only else partition,
                cpu_partition=partition if is_cpu_only else node.cpu_partition,
            )
        )
        est_cpus, est_mem_gb = node.estimate_job_resources(
            gpu_count=req.gpu_count,
            cpus=req.cpus,
            mem_gb=req.mem_gb,
            def_cpus_per_gpu=def_cpus_per_gpu,
            def_mem_gb_per_gpu=def_mem_gb_per_gpu,
            def_mem_gb_per_cpu=def_mem_gb_per_cpu,
        )
        submit_cpus: Optional[int] = est_cpus if is_cpu_only else req.cpus
        submit_mem_gb: Optional[float] = (
            None
            if gpu_shared_ram
            else (float(req.mem_gb) if req.mem_gb is not None else None)
        )

        # Immediate over-capacity checks against physical / allocatable node bounds.
        if req.gpu_count > node.gpu_count:
            raise JobValidationError(
                f"Requested {req.gpu_count} GPUs exceeds {node.node_id} physical capacity "
                f"({node.gpu_count} GPUs). Reduce --gpus to <= {node.gpu_count}."
            )
        if not is_cpu_only and req.min_vram_gb is not None and req.min_vram_gb > node.gpu_vram_gb:
            raise JobValidationError(
                f"Requested minimum VRAM ({req.min_vram_gb:g} GB) exceeds {node.node_id} "
                f"per-GPU VRAM ({node.gpu_vram_gb} GB {node.gpu_model}). Choose a workstation with larger VRAM."
            )
        if est_cpus > node.allocatable_cpus:
            raise JobValidationError(
                f"Requested {est_cpus} CPUs exceeds {node.node_id} allocatable CPU capacity "
                f"({node.allocatable_cpus} cores; {node.total_cpus - node.allocatable_cpus} reserved for OS/SSH). "
                f"Reduce --cpus to <= {node.allocatable_cpus}."
            )
        if not gpu_shared_ram and est_mem_gb > node.allocatable_mem_gb:
            raise JobValidationError(
                f"Requested {est_mem_gb:g} GB RAM exceeds {node.node_id} allocatable memory "
                f"({node.allocatable_mem_gb} GB). Reduce --mem to <= {node.allocatable_mem_gb} GB."
            )

        if not is_cpu_only and partition == node.cpu_partition:
            raise JobValidationError(
                f"GPU jobs (--gpus {req.gpu_count}) cannot target the CPU-only '{node.cpu_partition}' "
                f"partition on {node.node_id}. Submit to '{node.partition}' or omit partition."
            )
        if is_cpu_only and partition != node.cpu_partition:
            raise JobValidationError(
                f"CPU-only jobs (--gpus 0) must target the '{node.cpu_partition}' partition on "
                f"{node.node_id} (cannot target '{partition}')."
            )
        if is_cpu_only:
            if est_cpus > node.resolved_cpu_partition_max_cpus:
                raise JobValidationError(
                    f"Requested {est_cpus} CPUs exceeds {node.node_id} '{node.cpu_partition}' partition ceiling "
                    f"({node.resolved_cpu_partition_max_cpus} cores). Reduce --cpus to <= {node.resolved_cpu_partition_max_cpus}."
                )
            if est_mem_gb > node.resolved_cpu_partition_max_mem_gb:
                raise JobValidationError(
                    f"Requested {est_mem_gb:g} GB RAM exceeds {node.node_id} '{node.cpu_partition}' partition ceiling "
                    f"({node.resolved_cpu_partition_max_mem_gb:g} GB). Reduce --mem to <= {node.resolved_cpu_partition_max_mem_gb:g} GB."
                )

        # QOS gating: agent tokens cannot submit priority/long directly (even for admins);
        # regular users submit dev or normal directly; priority/long require admin approval.
        if req.qos in {"priority", "long"} and (
            source == "agent" or not self._identity.is_admin(owner_user_id)
        ):
            raise JobForbiddenError(
                f"Direct submission with qos='{req.qos}' is restricted"
                + (" for agent tokens" if source == "agent" else "")
                + ". Submit with qos='normal' and use Priority Request to ask for elevated priority or extended walltime."
            )

        if req.qos == "dev":
            if req.gpu_count not in (0, 1):
                raise JobValidationError(
                    "Interactive dev QOS allows at most 1 GPU per job (0 for CPU-only, 1 for GPU). Use qos='normal' for multi-GPU jobs."
                )
            if walltime_minutes > policy.dev_qos_max_walltime_minutes:
                raise JobValidationError(
                    f"Requested walltime {walltime_minutes}m exceeds dev QOS limit "
                    f"({policy.dev_qos_max_walltime_minutes}m). Use qos='normal' for longer runs."
                )
        elif req.qos == "normal":
            if walltime_minutes > policy.normal_qos_max_walltime_minutes:
                raise JobValidationError(
                    f"Requested walltime {walltime_minutes}m exceeds normal QOS limit "
                    f"({policy.normal_qos_max_walltime_minutes}m). Submit with <= {policy.normal_qos_max_walltime_minutes}m "
                    "and request an extended walltime exception."
                )
        elif req.qos == "long":
            if (
                policy.long_qos_max_walltime_minutes is not None
                and walltime_minutes > policy.long_qos_max_walltime_minutes
            ):
                raise JobValidationError(
                    f"Requested walltime {walltime_minutes}m exceeds long QOS limit "
                    f"({policy.long_qos_max_walltime_minutes}m)."
                )
        elif req.qos == "priority":
            if (
                policy.priority_qos_max_walltime_minutes is not None
                and walltime_minutes > policy.priority_qos_max_walltime_minutes
            ):
                raise JobValidationError(
                    f"Requested walltime {walltime_minutes}m exceeds priority QOS limit "
                    f"({policy.priority_qos_max_walltime_minutes}m)."
                )

        if is_cpu_only and walltime_minutes > node.cpu_partition_max_walltime_minutes:
            raise JobValidationError(
                f"Requested walltime {walltime_minutes}m exceeds {node.node_id} '{node.cpu_partition}' "
                f"partition limit ({node.cpu_partition_max_walltime_minutes}m / "
                f"{node.cpu_partition_max_walltime_minutes // 60}h). "
                f"Reduce --time to <= {node.cpu_partition_max_walltime_minutes}m."
            )

        ceiling = getattr(policy, f"{req.qos}_qos_max_walltime_minutes")
        if is_cpu_only:
            ceiling = (
                node.cpu_partition_max_walltime_minutes
                if ceiling is None
                else min(ceiling, node.cpu_partition_max_walltime_minutes)
            )
        walltime_warning = (
            "This time limit is near the maximum. Finishing or releasing early returns resources immediately."
            if ceiling is not None and walltime_minutes * 10 >= ceiling * 9
            else None
        )
        warning_parts = [w for w in (stripped_ram_warning, walltime_warning) if w]
        warning = " ".join(warning_parts) if warning_parts else None

        work_dir = req.work_dir.strip()
        if not work_dir:
            raise JobValidationError(
                "work_dir must be a non-empty directory path on the target workstation."
            )

        script_path = (
            req.script_path.strip()
            if req.script_path and req.script_path.strip()
            else None
        )
        command = (
            req.command.strip() if req.command and req.command.strip() else None
        )
        if not command and req.args and req.args.strip():
            command = req.args.strip()

        if not script_path and not command:
            raise JobValidationError(
                "Provide at least one of script_path or command."
            )
        if source == "web" and not from_rerun and not script_path:
            raise JobValidationError(
                "Web submission requires an existing local script_path on the target workstation."
            )

        # Verify work_dir and script_path exist on target workstation.
        try:
            if not self._slurm.validate_path(req.node_id, local_username, work_dir):
                raise JobValidationError(
                    f"Working directory '{work_dir}' does not exist or is not accessible to '{local_username}' on {req.node_id}."
                )
            if script_path is not None and not self._slurm.validate_path(
                req.node_id, local_username, script_path
            ):
                raise JobValidationError(
                    f"Script path '{script_path}' does not exist or is not accessible to '{local_username}' on {req.node_id}."
                )
        except (NodeUnreachableError, NodePrivilegeError) as exc:
            raise JobUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise JobValidationError(str(exc)) from exc

        now = self._clock()
        submission = RawJobSubmission(
            node_id=req.node_id,
            local_username=local_username,
            partition=partition,
            qos=req.qos,
            gpu_count=req.gpu_count,
            cpus=submit_cpus,
            mem_gb=submit_mem_gb,
            min_vram_gb=req.min_vram_gb,
            walltime_limit_minutes=walltime_minutes,
            work_dir=work_dir,
            script_path=script_path,
            command=command,
        )

        try:
            raw_job = self._slurm.submit_job(submission)
        except SlurmSubmitError:
            raise
        except (NodeUnreachableError, NodePrivilegeError) as exc:
            logger.warning(
                "Job submit unavailable: node_id=%s user_id=%s qos=%s partition=%s gpus=%d error=%s",
                req.node_id,
                owner_user_id,
                req.qos,
                partition,
                req.gpu_count,
                exc,
            )
            raise JobUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            logger.warning(
                "Job submit rejected: node_id=%s user_id=%s qos=%s partition=%s gpus=%d error=%s",
                req.node_id,
                owner_user_id,
                req.qos,
                partition,
                req.gpu_count,
                exc,
            )
            err_msg = str(exc)
            raw_err = _strip_sbatch_prefix(err_msg, req.node_id)
            if _is_submit_infra_error(raw_err):
                raise JobUnavailableError(err_msg) from exc
            if _is_submit_permission_error(raw_err):
                raise JobForbiddenError(err_msg) from exc
            lowered_raw = raw_err.lower()
            corroborated = False
            if "requested node configuration is not available" in lowered_raw:
                has_explicit_cue = any(
                    cue in lowered_raw for cue in _EXPLICIT_CONFIG_CONSTRAINT_CUES
                )
                node_is_schedulable = False
                try:
                    live_node = self._slurm.get_node(req.node_id)
                    live_state = live_node.slurm_state.strip().lower()
                    node_is_schedulable = (
                        not live_state.endswith("*")
                        and live_state in _SCHEDULABLE_NODE_STATES
                    )
                except AdapterError:
                    node_is_schedulable = False
                corroborated = node_is_schedulable or has_explicit_cue
                if not corroborated:
                    raise JobUnavailableError(
                        f"Workstation {req.node_id} is currently unavailable or draining "
                        "and cannot accept jobs right now "
                        "(Requested node configuration is not available)."
                    ) from exc
            raise JobValidationError(
                _translate_submit_adapter_error(
                    err_msg,
                    node_id=req.node_id,
                    qos=req.qos,
                    max_submit_jobs=policy.max_submit_jobs_per_user,
                    partition=partition,
                    gpu_count=req.gpu_count,
                    walltime_minutes=walltime_minutes,
                    corroborated_config_mismatch=corroborated,
                )
            ) from exc

        # Reconcile pending Nice immediately so newly submitted jobs start with
        # their settled fairshare Nice rather than waiting for the periodic tick.
        if self._nice_reconciler is not None:
            try:
                self._nice_reconciler.reconcile_node(req.node_id, now=now)
            except Exception as exc:
                logger.warning(
                    "Post-submit Nice reconcile failed for job %s on %s: %s",
                    raw_job.job_id,
                    req.node_id,
                    exc,
                )

        resolved_cpus = raw_job.cpus
        resolved_mem_gb = raw_job.mem_gb

        template_id = existing_template_id or f"tpl_{secrets.token_hex(8)}"
        created_at = existing_created_at or now
        self._store.upsert_job_template(
            JobTemplateRecord(
                template_id=template_id,
                owner_user_id=owner_user_id,
                node_id=req.node_id,
                local_username=local_username,
                last_job_id=raw_job.job_id,
                qos=req.qos,
                gpu_count=req.gpu_count,
                cpus=resolved_cpus,
                mem_gb=resolved_mem_gb,
                walltime_minutes=walltime_minutes,
                work_dir=work_dir,
                script_path=script_path,
                command=command,
                reservation_name=None,
                partition=partition,
                min_vram_gb=req.min_vram_gb,
                requested_cpus=req.cpus,
                requested_mem_gb=float(req.mem_gb) if req.mem_gb is not None else None,
                cpus_explicit=(req.cpus is not None),
                mem_explicit=(req.mem_gb is not None),
                created_at=created_at,
                updated_at=now,
            )
        )

        queue_position: Optional[int] = None
        if normalize_slurm_state(raw_job.raw_state) == "pending":
            try:
                node_jobs = self._slurm.list_jobs(req.node_id)
                queue_position = pending_pool_ranks(node_jobs).get(raw_job.job_id)
            except Exception as exc:
                logger.warning(
                    "Post-submit queue rank lookup failed for job %s on %s: %s",
                    raw_job.job_id,
                    req.node_id,
                    exc,
                )
                queue_position = None

        public_job = self._to_public_job(raw_job, now, queue_position=queue_position)
        logger.info(
            "Job submitted: job_id=%s node_id=%s user_id=%s qos=%s partition=%s gpus=%d",
            raw_job.job_id,
            req.node_id,
            owner_user_id,
            req.qos,
            partition,
            req.gpu_count,
        )
        return JobSubmitResponse(
            job=public_job,
            template_id=template_id,
            local_username=local_username,
            cpus=resolved_cpus,
            mem_gb=resolved_mem_gb,
            proportional_defaults_applied=proportional_defaults_applied,
            warning=warning,
        )

    def cancel_job(
        self, actor_user_id: str, node_id: str, job_id: str
    ) -> JobCancelResponse:
        if self._config.get_node(node_id) is None:
            raise JobNotFoundError(f"Unknown workstation: {node_id}")

        try:
            raw_job = self._slurm.get_job(node_id, job_id)
        except (NodeUnreachableError, NodePrivilegeError) as exc:
            raise JobUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise JobValidationError(str(exc)) from exc

        if raw_job is None:
            raise JobNotFoundError(
                f"Job {job_id} not found on workstation {node_id}"
            )

        owner = self._identity.resolve(node_id, raw_job.local_username)
        if owner.user_id != actor_user_id:
            raise JobForbiddenError("You can only cancel your own jobs")
        if raw_job.lease_id:
            raise JobValidationError("Use lease release for interactive allocations")

        normalized = normalize_slurm_state(raw_job.raw_state)
        if normalized in _TERMINAL_STATES:
            raise JobValidationError(
                f"Job {job_id} is already in terminal state ({raw_job.raw_state})"
            )

        try:
            self._slurm.cancel_job(node_id, job_id)
        except (NodeUnreachableError, NodePrivilegeError) as exc:
            raise JobUnavailableError(str(exc)) from exc
        except AdapterError as exc:
            raise JobValidationError(str(exc)) from exc

        audit_id = f"aud_{secrets.token_hex(8)}"
        self._store.append_audit_log(
            audit_id=audit_id,
            actor_user_id=actor_user_id,
            action="job_cancel",
            node_id=node_id,
            target_id=job_id,
            reason="Owner requested cancellation",
            details={
                "local_username": raw_job.local_username,
                "qos": raw_job.qos,
                "prior_state": raw_job.raw_state,
            },
            created_at=self._clock(),
        )
        logger.info(
            "Job cancelled: job_id=%s node_id=%s user_id=%s qos=%s prior_state=%s",
            job_id,
            node_id,
            actor_user_id,
            raw_job.qos,
            raw_job.raw_state,
        )
        return JobCancelResponse(
            cancelled=True,
            node_id=node_id,
            job_id=job_id,
            audit_id=audit_id,
        )

    def get_my_jobs(self, owner_user_id: str) -> MyJobsResponse:
        now = self._clock()
        owner_ref = self._resolve_owner_ref(owner_user_id)
        template_records = self._store.list_job_templates(owner_user_id)
        template_by_node_job: dict[Tuple[str, str], JobTemplateRecord] = {}
        for tpl in template_records:
            if tpl.last_job_id:
                template_by_node_job[(tpl.node_id, tpl.last_job_id)] = tpl

        running_jobs: List[PrivateJobView] = []
        pending_jobs: List[PrivateJobView] = []
        unavailable: List[str] = []

        for node in self._config.nodes:
            try:
                raw_jobs = self._slurm.list_jobs(node.node_id)
            except AdapterError:
                unavailable.append(node.node_id)
                continue

            queue_rank_by_id = pending_pool_ranks(raw_jobs)

            for raw_job in raw_jobs:
                job_owner = self._identity.resolve(
                    raw_job.node_id, raw_job.local_username
                )
                if job_owner.user_id != owner_user_id:
                    continue
                normalized = normalize_slurm_state(raw_job.raw_state)
                fallback_tpl = template_by_node_job.get(
                    (raw_job.node_id, raw_job.job_id)
                )
                if normalized in _ACTIVE_RUNNING_STATES:
                    running_jobs.append(
                        self._to_private_job(
                            raw_job,
                            now,
                            fallback_template=fallback_tpl,
                        )
                    )
                elif normalized == "pending":
                    pending_jobs.append(
                        self._to_private_job(
                            raw_job,
                            now,
                            queue_position=queue_rank_by_id.get(raw_job.job_id),
                            fallback_template=fallback_tpl,
                        )
                    )

        templates = [self._to_template_view(tpl) for tpl in template_records]
        return MyJobsResponse(
            generated_at=now,
            owner=owner_ref,
            jobs=running_jobs + pending_jobs,
            running_jobs=running_jobs,
            pending_jobs=pending_jobs,
            templates=templates,
            unavailable_node_ids=unavailable,
        )

    def get_my_history(self, owner_user_id: str) -> MyHistoryResponse:
        now = self._clock()
        owner_ref = self._resolve_owner_ref(owner_user_id)
        template_records = self._store.list_job_templates(owner_user_id)
        templates = [self._to_template_view(tpl) for tpl in template_records]
        policy = self._config.policy
        metrics_map = self._store.list_job_gpu_metrics()

        template_by_node_job: dict[Tuple[str, str], JobTemplateRecord] = {}
        for tpl in template_records:
            if tpl.last_job_id:
                template_by_node_job[(tpl.node_id, tpl.last_job_id)] = tpl

        completed_jobs: List[CompletedJobView] = []
        unavailable: List[str] = []

        for node in self._config.nodes:
            local_username = self._identity.local_username_for(
                owner_user_id, node.node_id
            )
            if not local_username:
                continue
            try:
                raw_completed = self._slurm.list_completed_jobs(
                    node.node_id, local_username=local_username, limit=50
                )
            except AdapterError:
                unavailable.append(node.node_id)
                continue

            # Enrich with non-`-X` sacct accounting (filtered to this user's local account).
            # Fail-soft if an older agent or test double raises AdapterError on sacct-usage.
            acct_since = now - timedelta(days=30)
            for rj in raw_completed:
                ref_dt = rj.started_at or rj.submitted_at
                if ref_dt.tzinfo is None:
                    ref_dt = ref_dt.replace(tzinfo=timezone.utc)
                else:
                    ref_dt = ref_dt.astimezone(timezone.utc)
                if ref_dt < acct_since:
                    acct_since = ref_dt - timedelta(hours=1)

            acct_by_job_id: Dict[str, RawAccountingJob] = {}
            try:
                raw_acct = self._slurm.list_accounting_jobs(
                    node.node_id,
                    since=acct_since,
                    local_username=local_username,
                )
                for acct in raw_acct:
                    if (
                        self._identity.resolve(node.node_id, acct.local_username).user_id
                        != owner_user_id
                    ):
                        continue
                    acct_by_job_id[acct.job_id] = acct
            except AdapterError as exc:
                logger.debug(
                    "Non--X sacct enrichment skipped for %s/%s (fail-soft): %s",
                    node.node_id,
                    local_username,
                    exc,
                )

            node_entries: List[CompletedJobView] = []
            seen_ids: set[str] = set()

            for raw_job in raw_completed:
                if (
                    self._identity.resolve(
                        raw_job.node_id, raw_job.local_username
                    ).user_id
                    != owner_user_id
                ):
                    continue
                seen_ids.add(raw_job.job_id)
                acct = acct_by_job_id.get(raw_job.job_id)
                gpu_metrics = metrics_map.get((raw_job.node_id, raw_job.job_id))
                normalized_state = normalize_slurm_state(raw_job.raw_state)
                is_interactive = bool(
                    raw_job.lease_id
                    or raw_job.qos == "dev"
                    or (
                        acct is not None
                        and (
                            acct.is_interactive
                            or is_interactive_accounting_job(
                                qos=acct.qos,
                                job_name=acct.job_name,
                                comment=acct.comment,
                                submit_line=acct.submit_line,
                            )
                        )
                    )
                )
                elapsed_seconds = (
                    acct.elapsed_seconds
                    if (
                        acct is not None
                        and (acct.elapsed_seconds > 0 or raw_job.elapsed_minutes == 0)
                    )
                    else raw_job.elapsed_minutes * 60
                )
                timelimit_minutes = (
                    acct.timelimit_minutes
                    if acct is not None and acct.timelimit_minutes is not None
                    else raw_job.walltime_limit_minutes
                )
                cpus_allocated = (
                    acct.cpus_allocated
                    if acct is not None and acct.cpus_allocated > 0
                    else raw_job.cpus
                )
                eff = compute_job_efficiency_metrics(
                    state=normalized_state,
                    is_interactive=is_interactive,
                    gpu_count=raw_job.gpu_count,
                    cpus_allocated=cpus_allocated,
                    timelimit_minutes=timelimit_minutes,
                    elapsed_seconds=elapsed_seconds,
                    total_cpu_seconds=acct.total_cpu_seconds if acct is not None else None,
                    max_rss_gb=acct.max_rss_gb if acct is not None else None,
                    node_gpu_model=node.gpu_model,
                    gpu_metrics=gpu_metrics,
                    over_req_min_walltime_hours=policy.usage_over_req_min_walltime_hours,
                    over_req_max_fill_pct=policy.usage_over_req_max_fill_pct,
                )
                tpl_rec = template_by_node_job.get((raw_job.node_id, raw_job.job_id))
                node_entries.append(
                    CompletedJobView(
                        job_id=raw_job.job_id,
                        node_id=raw_job.node_id,
                        local_username=raw_job.local_username,
                        state=normalized_state,
                        qos=raw_job.qos,
                        gpu_count=raw_job.gpu_count,
                        cpus=raw_job.cpus,
                        mem_gb=raw_job.mem_gb,
                        walltime_limit_minutes=raw_job.walltime_limit_minutes,
                        elapsed_minutes=raw_job.elapsed_minutes,
                        submitted_at=raw_job.submitted_at,
                        started_at=raw_job.started_at,
                        ended_at=acct.ended_at if acct is not None else None,
                        reservation_name=raw_job.reservation_name,
                        work_dir=raw_job.work_dir,
                        script_path=raw_job.script_path,
                        command=raw_job.command,
                        template_id=tpl_rec.template_id if tpl_rec is not None else None,
                        is_interactive=is_interactive,
                        gpu_model=eff.gpu_model,
                        walltime_fill_pct=eff.walltime_fill_pct,
                        is_severe_over_request=eff.is_severe_over_request,
                        avg_gpu_util_pct=eff.avg_gpu_util_pct,
                        active_gpu_ratio_pct=eff.active_gpu_ratio_pct,
                        avg_vram_used_gb=eff.avg_vram_used_gb,
                        vram_total_gb=eff.vram_total_gb,
                        avg_vram_pct=eff.avg_vram_pct,
                        avg_cpu_util_pct=eff.avg_cpu_util_pct,
                        effective_cpu_cores=eff.effective_cpu_cores,
                        max_rss_gb=eff.max_rss_gb,
                    )
                )

            # Include terminal jobs from 30d non-`-X` accounting that fell outside `sacct -X`'s
            # default same-day window, strictly scoped to the authenticated owner.
            for job_id, acct in acct_by_job_id.items():
                if job_id in seen_ids:
                    continue
                normalized_state = normalize_slurm_state(acct.state)
                if normalized_state not in _TERMINAL_STATES:
                    continue
                is_interactive = bool(
                    acct.is_interactive
                    or is_interactive_accounting_job(
                        qos=acct.qos,
                        job_name=acct.job_name,
                        comment=acct.comment,
                        submit_line=acct.submit_line,
                    )
                )
                gpu_metrics = metrics_map.get((node.node_id, job_id))
                eff = compute_job_efficiency_metrics(
                    state=normalized_state,
                    is_interactive=is_interactive,
                    gpu_count=acct.gpu_count,
                    cpus_allocated=acct.cpus_allocated,
                    timelimit_minutes=acct.timelimit_minutes,
                    elapsed_seconds=acct.elapsed_seconds,
                    total_cpu_seconds=acct.total_cpu_seconds,
                    max_rss_gb=acct.max_rss_gb,
                    node_gpu_model=node.gpu_model,
                    gpu_metrics=gpu_metrics,
                    over_req_min_walltime_hours=policy.usage_over_req_min_walltime_hours,
                    over_req_max_fill_pct=policy.usage_over_req_max_fill_pct,
                )
                tpl_rec = template_by_node_job.get((node.node_id, job_id))
                resolved_qos: QosName = (
                    acct.qos  # type: ignore[assignment]
                    if acct.qos in {"dev", "normal", "long", "priority"}
                    else "normal"
                )
                node_entries.append(
                    CompletedJobView(
                        job_id=job_id,
                        node_id=node.node_id,
                        local_username=acct.local_username,
                        state=normalized_state,
                        qos=resolved_qos,
                        gpu_count=acct.gpu_count,
                        cpus=acct.cpus_allocated,
                        mem_gb=tpl_rec.mem_gb if tpl_rec is not None else 0.0,
                        walltime_limit_minutes=acct.timelimit_minutes or 0,
                        elapsed_minutes=int(round(acct.elapsed_seconds / 60.0)),
                        submitted_at=acct.started_at or acct.ended_at or now,
                        started_at=acct.started_at,
                        ended_at=acct.ended_at,
                        work_dir=tpl_rec.work_dir if tpl_rec is not None else None,
                        script_path=tpl_rec.script_path if tpl_rec is not None else None,
                        command=tpl_rec.command if tpl_rec is not None else acct.submit_line,
                        template_id=tpl_rec.template_id if tpl_rec is not None else None,
                        is_interactive=is_interactive,
                        gpu_model=eff.gpu_model,
                        walltime_fill_pct=eff.walltime_fill_pct,
                        is_severe_over_request=eff.is_severe_over_request,
                        avg_gpu_util_pct=eff.avg_gpu_util_pct,
                        active_gpu_ratio_pct=eff.active_gpu_ratio_pct,
                        avg_vram_used_gb=eff.avg_vram_used_gb,
                        vram_total_gb=eff.vram_total_gb,
                        avg_vram_pct=eff.avg_vram_pct,
                        avg_cpu_util_pct=eff.avg_cpu_util_pct,
                        effective_cpu_cores=eff.effective_cpu_cores,
                        max_rss_gb=eff.max_rss_gb,
                    )
                )

            node_entries.sort(key=lambda j: j.submitted_at, reverse=True)
            completed_jobs.extend(node_entries[:50])

        completed_jobs.sort(key=lambda j: j.submitted_at, reverse=True)
        return MyHistoryResponse(
            generated_at=now,
            owner=owner_ref,
            templates=templates,
            completed_jobs=completed_jobs,
            unavailable_node_ids=unavailable,
        )

    def rerun_template(
        self,
        owner_user_id: str,
        template_id: str,
        overrides: Optional[JobRerunRequest] = None,
        *,
        source: str = "web",
    ) -> JobSubmitResponse:
        if not self._config.policy.allow_web_submit:
            raise JobForbiddenError(
                "Web and Agent job submission is disabled by policy (allow_web_submit=False)."
            )

        tpl = self._store.get_job_template(template_id)
        if tpl is None:
            raise JobNotFoundError(f"Job template '{template_id}' not found")
        if tpl.owner_user_id != owner_user_id:
            raise JobForbiddenError("Job templates are strictly owner-private")

        has_overrides = overrides is not None and any(
            v is not None
            for v in (
                overrides.node_id,
                overrides.qos,
                overrides.gpu_count,
                overrides.cpus,
                overrides.mem_gb,
                overrides.min_vram_gb,
                overrides.walltime_minutes,
                overrides.work_dir,
                overrides.script_path,
                overrides.command,
                overrides.partition,
            )
        )

        if overrides and overrides.node_id is not None:
            new_node_id = overrides.node_id.strip()
            if not new_node_id:
                raise JobValidationError(
                    "node_id must be a non-empty workstation identifier."
                )
        else:
            new_node_id = tpl.node_id
        node_changed = new_node_id != tpl.node_id

        if overrides and overrides.work_dir is not None:
            new_work_dir = overrides.work_dir.strip()
            if not new_work_dir:
                raise JobValidationError(
                    "work_dir must be a non-empty directory path on the target workstation."
                )
        else:
            new_work_dir = tpl.work_dir

        # Mutually-exclusive script_path / command override handling:
        # - Both non-empty -> reject with 400.
        # - One non-empty -> switch cleanly to that launch mode (clearing the other).
        # - One explicitly passed as empty string -> clear that field.
        # - Both None -> inherit template's original launch fields.
        raw_sp = overrides.script_path if overrides is not None else None
        raw_cmd = overrides.command if overrides is not None else None
        sp_clean = raw_sp.strip() if raw_sp is not None else None
        cmd_clean = raw_cmd.strip() if raw_cmd is not None else None
        if sp_clean and cmd_clean:
            raise JobValidationError(
                "Provide either script_path or command in rerun overrides, not both."
            )
        if sp_clean:
            final_script_path: Optional[str] = sp_clean
            final_command: Optional[str] = None
        elif cmd_clean:
            final_script_path = None
            final_command = cmd_clean
        elif raw_sp is not None or raw_cmd is not None:
            final_script_path = None if raw_sp is not None else tpl.script_path
            final_command = None if raw_cmd is not None else tpl.command
        else:
            final_script_path = tpl.script_path
            final_command = tpl.command

        new_gpu_count = (
            overrides.gpu_count
            if overrides and overrides.gpu_count is not None
            else tpl.gpu_count
        )
        pool_changed = (new_gpu_count == 0) != (tpl.gpu_count == 0)
        recompute_defaults = pool_changed or node_changed or (new_gpu_count != tpl.gpu_count)

        if overrides and overrides.partition is not None and overrides.partition.strip():
            final_partition: Optional[str] = overrides.partition.strip()
        elif pool_changed or node_changed:
            final_partition = None
        else:
            final_partition = tpl.partition

        if overrides and overrides.cpus is not None:
            rerun_cpus: Optional[int] = overrides.cpus
        elif recompute_defaults:
            rerun_cpus = None
        elif tpl.cpus_explicit:
            rerun_cpus = (
                tpl.requested_cpus if tpl.requested_cpus is not None else tpl.cpus
            )
        else:
            rerun_cpus = None

        if overrides and overrides.mem_gb is not None:
            rerun_mem_gb: Optional[float] = overrides.mem_gb
        elif recompute_defaults:
            rerun_mem_gb = None
        elif tpl.mem_explicit:
            rerun_mem_gb = (
                tpl.requested_mem_gb
                if tpl.requested_mem_gb is not None
                else tpl.mem_gb
            )
        else:
            rerun_mem_gb = None

        req = JobSubmitRequest(
            node_id=new_node_id,
            qos=(overrides.qos if overrides and overrides.qos else tpl.qos),  # type: ignore[arg-type]
            gpu_count=new_gpu_count,
            cpus=rerun_cpus,
            mem_gb=rerun_mem_gb,
            min_vram_gb=(
                overrides.min_vram_gb
                if overrides and overrides.min_vram_gb is not None
                else (None if new_gpu_count == 0 else tpl.min_vram_gb)
            ),
            walltime_minutes=(
                overrides.walltime_minutes
                if overrides and overrides.walltime_minutes is not None
                else tpl.walltime_minutes
            ),
            work_dir=new_work_dir,
            script_path=final_script_path,
            command=final_command,
            partition=final_partition,
        )
        return self.submit_job(
            owner_user_id,
            req,
            source=source,
            from_rerun=True,
            existing_template_id=None if has_overrides else tpl.template_id,
            existing_created_at=None if has_overrides else tpl.created_at,
            mem_explicit_override=bool(overrides and overrides.mem_gb is not None),
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _resolve_partition_defaults(
        self, node: NodeConfig, partition: str, *, is_cpu_only: bool = False
    ) -> Tuple[int, float, float]:
        """Prefer cached live Slurm partition defaults, falling back to NodeConfig estimates."""
        part_map = fetch_node_partition_defaults(
            self._slurm, node, extra_partitions=(partition,)
        )
        return resolve_partition_preview_defaults(
            node,
            part_map,
            gpu_partition=(node.partition if is_cpu_only else partition),
            cpu_partition=(partition if is_cpu_only else node.cpu_partition),
        )

    def _resolve_owner_ref(self, user_id: str) -> JobOwnerRef:
        resolved = self._identity.resolve_user_ref(user_id)
        if resolved is not None:
            return resolved
        return JobOwnerRef(user_id=user_id, display_name=user_id, is_mapped=False)

    @staticmethod
    def _to_template_view(tpl: JobTemplateRecord) -> JobTemplateView:
        return JobTemplateView(
            template_id=tpl.template_id,
            owner_user_id=tpl.owner_user_id,
            node_id=tpl.node_id,
            local_username=tpl.local_username,
            last_job_id=tpl.last_job_id,
            qos=tpl.qos,  # type: ignore[arg-type]
            gpu_count=tpl.gpu_count,
            cpus=tpl.cpus,
            mem_gb=tpl.mem_gb,
            walltime_minutes=tpl.walltime_minutes,
            work_dir=tpl.work_dir,
            script_path=tpl.script_path,
            command=tpl.command,
            reservation_name=tpl.reservation_name,
            created_at=tpl.created_at,
            updated_at=tpl.updated_at,
        )

    def _to_private_job(
        self,
        raw: RawSlurmJob,
        now: datetime,
        *,
        queue_position: Optional[int] = None,
        fallback_template: Optional[JobTemplateRecord] = None,
    ) -> PrivateJobView:
        public = self._to_public_job(raw, now, queue_position=queue_position)
        return PrivateJobView(
            **public.model_dump(),
            command=raw.command or (fallback_template.command if fallback_template else None),
            script_path=raw.script_path
            or (fallback_template.script_path if fallback_template else None),
            work_dir=raw.work_dir
            or (fallback_template.work_dir if fallback_template else None),
        )

    def _to_public_job(
        self,
        raw: RawSlurmJob,
        now: datetime,
        *,
        queue_position: Optional[int] = None,
    ) -> PublicJobView:
        owner = self._identity.resolve(raw.node_id, raw.local_username)
        normalized = normalize_slurm_state(raw.raw_state)
        estimated_window = _format_estimated_window(now, raw.estimated_start_at)
        yield_rec = self._store.get_yield_override(raw.node_id, raw.job_id)
        voluntary_yield_active = (
            yield_rec.active if yield_rec is not None else raw.voluntary_yield_active
        )
        swap_rec = self._store.get_swap_applied_offset(raw.node_id, raw.job_id)
        swap_consent_tag = (
            swap_rec.consent_tag
            if swap_rec is not None and swap_rec.consent_tag
            else raw.swap_consent_tag
        )
        explanation = translate_job_state(
            raw.raw_state,
            raw.raw_reason,
            qos=raw.qos,
            gpu_count=raw.gpu_count,
            is_cpu_only=(raw.gpu_count == 0),
            requested_cpus=raw.cpus,
            requested_mem_gb=raw.mem_gb,
            voluntary_yield_active=voluntary_yield_active,
            estimated_start_window=estimated_window,
        )

        remaining_minutes: Optional[int] = None
        if normalized in {"running", "completing"}:
            remaining_minutes = max(
                0, raw.walltime_limit_minutes - raw.elapsed_minutes
            )

        badges: List[str] = []
        if raw.lease_id:
            badges.append("Interactive Lease")
        elif raw.qos == "dev":
            badges.append("Interactive dev")
        elif raw.qos == "priority":
            badges.append("Admin priority")
        if raw.reservation_name:
            badges.append(f"Reservation: {raw.reservation_name}")
        if swap_consent_tag:
            badges.append(swap_consent_tag)
        if voluntary_yield_active:
            badges.append("Stepped back")
        yield_resume_rec = self._store.get_yield_resume_override(
            raw.node_id, raw.job_id
        )
        if (
            yield_resume_rec is not None
            and yield_resume_rec.active
            and normalized == "pending"
        ):
            badges.append("Yielded & re-queued")

        return PublicJobView(
            job_id=raw.job_id,
            node_id=raw.node_id,
            owner=owner,
            state=normalized,
            qos=raw.qos,
            partition=raw.partition,
            is_cpu_only=(raw.gpu_count == 0),
            gpu_count=raw.gpu_count,
            allocated_gpu_indices=list(raw.allocated_gpu_indices),
            allocated_cpu_cores=(
                list(raw.allocated_cpu_cores)
                if normalized in _ACTIVE_RUNNING_STATES
                else []
            ),
            mem_observed_used_gb=(
                raw.mem_observed_used_gb
                if normalized in _ACTIVE_RUNNING_STATES
                else None
            ),
            mem_limit_gb=raw.mem_limit_gb,
            mem_swap_used_gb=(
                raw.mem_swap_used_gb
                if normalized in _ACTIVE_RUNNING_STATES
                and raw.mem_swap_used_gb is not None
                and raw.mem_swap_used_gb > 0
                else None
            ),
            requested_cpus=raw.cpus,
            requested_mem_gb=raw.mem_gb,
            enforceable_limit=(
                raw.enforced_limit if normalized in _ACTIVE_RUNNING_STATES else None
            ),
            walltime_limit_minutes=raw.walltime_limit_minutes,
            walltime_limit_is_finite=raw.walltime_limit_is_finite,
            elapsed_minutes=raw.elapsed_minutes,
            remaining_minutes=remaining_minutes,
            submitted_at=raw.submitted_at,
            started_at=raw.started_at,
            estimated_start_at=raw.estimated_start_at,
            queue_position=queue_position,
            reservation_name=raw.reservation_name,
            state_explanation=explanation,
            badges=badges,
        )
