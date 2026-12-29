"""Deterministic in-memory Fake Slurm Adapter for Seam 1 testing and local dev."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from labrack.adapters.ports import AdapterError, NodeUnreachableError
from labrack.models import (
    RawAccountingJob,
    RawJobSubmission,
    RawMaintenanceWindow,
    RawPartitionDefaults,
    RawSlurmJob,
    RawSlurmNode,
)
from labrack.node_agent import (
    validate_dependency,
    validate_maintenance_duration_minutes,
    validate_maintenance_reservation_name,
)
from labrack.translator import normalize_slurm_state

ClockFn = Callable[[], datetime]

_QOS_TIER_PRIORITY: Dict[str, int] = {
    "normal": 1000,
    "long": 1000,
    "dev": 2000,
    "priority": 5000,
}
_TERMINAL_STATES = {"COMPLETED", "CANCELLED", "TIMEOUT", "FAILED"}
_ALLOCATED_STATES = {"RUNNING", "CF", "CONFIGURING", "CG", "COMPLETING", "SUSPENDED"}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class FakeSlurmAdapter:
    """In-memory simulation of independent per-node (Route 2) or single-cluster Slurm."""

    def __init__(
        self,
        nodes: Iterable[RawSlurmNode] = (),
        jobs: Iterable[RawSlurmJob] = (),
        unreachable_nodes: Iterable[str] = (),
        *,
        completed_jobs: Iterable[RawSlurmJob] = (),
        accounting_jobs: Iterable[RawAccountingJob] = (),
        maintenance_windows: Iterable[RawMaintenanceWindow] = (),
        partition_defaults: Optional[Dict[Tuple[str, str], RawPartitionDefaults]] = None,
        max_submit_jobs_per_user: int = 5,
        allow_all_paths: bool = False,
        clock: ClockFn = _utc_now,
    ) -> None:
        self._nodes: Dict[str, RawSlurmNode] = {
            node.node_id: node.model_copy(deep=True) for node in nodes
        }
        self._jobs: Dict[str, List[RawSlurmJob]] = {}
        for job in jobs:
            self._jobs.setdefault(job.node_id, []).append(job.model_copy(deep=True))
        self._completed_jobs: Dict[str, List[RawSlurmJob]] = {}
        for job in completed_jobs:
            self._completed_jobs.setdefault(job.node_id, []).append(
                job.model_copy(deep=True)
            )
        self._accounting_jobs: Dict[str, List[RawAccountingJob]] = {}
        for acct_job in accounting_jobs:
            self._accounting_jobs.setdefault(acct_job.node_id, []).append(
                acct_job.model_copy(deep=True)
            )
        self._maintenance_windows: Dict[str, List[RawMaintenanceWindow]] = {}
        for win in maintenance_windows:
            self._maintenance_windows.setdefault(win.node_id, []).append(
                win.model_copy(deep=True)
            )
        self._unreachable_nodes: Set[str] = set(unreachable_nodes)
        self._base_priorities: Dict[Tuple[str, str], int] = {}
        self._existing_paths: Set[Tuple[str, str, str]] = set()
        self._allow_all_paths = allow_all_paths
        self._max_submit_jobs_per_user = max_submit_jobs_per_user
        self._qos_max_walltime: Dict[str, Optional[int]] = {
            "dev": 120,
            "normal": 4320,
            "long": None,
            "priority": None,
        }
        self._clock = clock
        self._next_job_seq = 5000
        self._partition_defaults: Dict[Tuple[str, str], RawPartitionDefaults] = (
            {k: v.model_copy(deep=True) for k, v in partition_defaults.items()}
            if partition_defaults
            else {}
        )
        self.submitted_requests: List[RawJobSubmission] = []
        self.provisioned_users: Set[Tuple[str, str]] = set()
        self.missing_os_users: Set[Tuple[str, str]] = set()
        self.provision_failures: Dict[Tuple[str, str], Tuple[int, str]] = {}
        self._interactive_coexistence: Dict[str, bool] = {}

    def set_interactive_coexistence(self, node_id: str, enabled: bool) -> None:
        self._interactive_coexistence[node_id] = bool(enabled)

    def supports_interactive_coexistence(self, node_id: str) -> bool:
        return self._interactive_coexistence.get(node_id, True)

    # ---- Test & simulation helpers ----

    def set_node_unreachable(self, node_id: str, unreachable: bool = True) -> None:
        if unreachable:
            self._unreachable_nodes.add(node_id)
        else:
            self._unreachable_nodes.discard(node_id)

    def upsert_node(self, node: RawSlurmNode) -> None:
        self._nodes[node.node_id] = node.model_copy(deep=True)

    def add_job(self, job: RawSlurmJob) -> None:
        self._jobs.setdefault(job.node_id, []).append(job.model_copy(deep=True))

    def add_completed_job(self, job: RawSlurmJob) -> None:
        self._completed_jobs.setdefault(job.node_id, []).append(
            job.model_copy(deep=True)
        )

    def add_accounting_job(self, job: RawAccountingJob) -> None:
        self._accounting_jobs.setdefault(job.node_id, []).append(
            job.model_copy(deep=True)
        )

    def add_maintenance_window(self, window: RawMaintenanceWindow) -> None:
        self._maintenance_windows.setdefault(window.node_id, []).append(
            window.model_copy(deep=True)
        )

    def register_path(self, node_id: str, local_username: str, path: str) -> None:
        self._existing_paths.add((node_id, local_username, path))

    def set_allow_all_paths(self, allow: bool) -> None:
        self._allow_all_paths = allow

    def set_max_submit_jobs_per_user(self, limit: int) -> None:
        self._max_submit_jobs_per_user = limit

    def set_partition_defaults(
        self, node_id: str, partition: str, defaults: RawPartitionDefaults
    ) -> None:
        self._partition_defaults[(node_id, partition)] = defaults.model_copy(deep=True)

    def get_partition_defaults(
        self, node_id: str, partition: str
    ) -> Optional[RawPartitionDefaults]:
        self._ensure_reachable(node_id)
        found = self._partition_defaults.get((node_id, partition))
        return found.model_copy(deep=True) if found is not None else None

    def get_node_partition_defaults(
        self, node_id: str
    ) -> Dict[str, RawPartitionDefaults]:
        self._ensure_reachable(node_id)
        return {
            part: defs.model_copy(deep=True)
            for (nid, part), defs in self._partition_defaults.items()
            if nid == node_id
        }

    def start_job(
        self,
        node_id: str,
        job_id: str,
        *,
        allocated_gpu_indices: Optional[List[int]] = None,
    ) -> RawSlurmJob:
        self._ensure_reachable(node_id)
        target_job: Optional[RawSlurmJob] = None
        for job in self._jobs.get(node_id, []):
            if job.job_id == job_id:
                target_job = job
                break
        if target_job is None:
            raise AdapterError(f"Job {job_id} not found on {node_id}")

        if target_job.lease_id:
            if target_job.raw_state != "PENDING":
                raise AdapterError("Only a pending lease can start")
            if target_job.estimated_start_at and target_job.estimated_start_at > self._clock():
                raise AdapterError("Lease is not yet eligible")
            if allocated_gpu_indices is not None and len(set(allocated_gpu_indices)) != target_job.gpu_count:
                raise AdapterError("Lease requires a full GPU grant")
        target_job.raw_state = "RUNNING"
        target_job.raw_reason = "None"
        if target_job.started_at is None:
            target_job.started_at = self._clock()
        if allocated_gpu_indices is not None:
            target_job.allocated_gpu_indices = list(allocated_gpu_indices)

        dep_tag = f"after:{job_id}"
        for j in self._jobs.get(node_id, []):
            if (
                j.job_id != job_id
                and normalize_slurm_state(j.raw_state) == "pending"
                and j.dependency == dep_tag
            ):
                j.dependency = None
                if j.raw_reason != "JobHeldUser":
                    j.raw_reason = "Resources"

        return target_job.model_copy(deep=True)

    # ---- Internal helpers ----

    def _ensure_reachable(self, node_id: str) -> None:
        if node_id in self._unreachable_nodes:
            raise NodeUnreachableError(f"Slurm controller unreachable for {node_id}")

    def _get_base_priority(self, job: RawSlurmJob) -> int:
        key = (job.node_id, job.job_id)
        if key not in self._base_priorities:
            self._base_priorities[key] = job.priority + job.nice
        return self._base_priorities[key]

    def _alloc_job_id(self) -> str:
        existing = {
            job.job_id
            for jobs in list(self._jobs.values()) + list(self._completed_jobs.values())
            for job in jobs
        }
        while str(self._next_job_seq) in existing:
            self._next_job_seq += 1
        jid = str(self._next_job_seq)
        self._next_job_seq += 1
        return jid

    # ---- SlurmAdapter protocol ----

    def get_node(self, node_id: str) -> RawSlurmNode:
        self._ensure_reachable(node_id)
        node = self._nodes.get(node_id)
        if node is None:
            raise NodeUnreachableError(f"Unknown Slurm node: {node_id}")
        return node.model_copy(deep=True)

    def list_jobs(self, node_id: str) -> List[RawSlurmJob]:
        self._ensure_reachable(node_id)
        return [job.model_copy(deep=True) for job in self._jobs.get(node_id, [])]

    def list_completed_jobs(
        self,
        node_id: str,
        *,
        local_username: Optional[str] = None,
        limit: int = 50,
    ) -> List[RawSlurmJob]:
        self._ensure_reachable(node_id)
        seen: Set[str] = set()
        results: List[RawSlurmJob] = []
        candidates = list(self._completed_jobs.get(node_id, [])) + [
            j
            for j in self._jobs.get(node_id, [])
            if j.raw_state.strip().upper().split("+")[0] in _TERMINAL_STATES
        ]
        for job in sorted(candidates, key=lambda j: j.submitted_at, reverse=True):
            if job.job_id in seen:
                continue
            if local_username is not None and job.local_username != local_username:
                continue
            seen.add(job.job_id)
            results.append(job.model_copy(deep=True))
            if len(results) >= limit:
                break
        return results

    def list_accounting_jobs(
        self,
        node_id: str,
        *,
        since: datetime,
        local_username: Optional[str] = None,
    ) -> List[RawAccountingJob]:
        self._ensure_reachable(node_id)
        since_utc = since if since.tzinfo is not None else since.replace(tzinfo=timezone.utc)
        results: List[RawAccountingJob] = []
        for job in self._accounting_jobs.get(node_id, []):
            if local_username is not None and job.local_username != local_username:
                continue
            ref_ts = job.started_at or job.ended_at
            if ref_ts is not None:
                ref_utc = (
                    ref_ts if ref_ts.tzinfo is not None else ref_ts.replace(tzinfo=timezone.utc)
                )
                if ref_utc < since_utc:
                    continue
            results.append(job.model_copy(deep=True))
        return results

    def get_job(self, node_id: str, job_id: str) -> Optional[RawSlurmJob]:
        self._ensure_reachable(node_id)
        for job in self._jobs.get(node_id, []):
            if job.job_id == job_id:
                return job.model_copy(deep=True)
        return None

    def submit_job(self, submission: RawJobSubmission) -> RawSlurmJob:
        self._ensure_reachable(submission.node_id)
        node = self._nodes.get(submission.node_id)
        if node is None:
            raise NodeUnreachableError(f"Unknown Slurm node: {submission.node_id}")

        if submission.qos not in _QOS_TIER_PRIORITY:
            raise AdapterError(f"Unsupported QOS: {submission.qos}")
        if submission.qos == "dev" and submission.gpu_count > 1:
            raise AdapterError("dev QOS allows at most 1 GPU per job")
        max_wall = self._qos_max_walltime[submission.qos]
        if max_wall is not None and submission.walltime_limit_minutes > max_wall:
            raise AdapterError(
                f"Walltime {submission.walltime_limit_minutes}m exceeds {submission.qos} QOS limit ({max_wall}m)"
            )
        if submission.gpu_count > node.gpus_total:
            raise AdapterError(
                f"Requested {submission.gpu_count} GPUs exceeds node capacity ({node.gpus_total})"
            )

        part_defs = self._partition_defaults.get((submission.node_id, submission.partition))
        if submission.cpus is not None:
            resolved_cpus = submission.cpus
        elif submission.gpu_count == 0:
            cpu_cap = max(1, (node.cpus_total * 45) // 100)
            resolved_cpus = max(1, min(4, cpu_cap))
        else:
            def_cpg = (
                part_defs.def_cpu_per_gpu
                if part_defs and part_defs.def_cpu_per_gpu and part_defs.def_cpu_per_gpu > 0
                else max(1, (node.cpus_total * 80 // 100) // max(1, node.gpus_total))
            )
            resolved_cpus = max(1, def_cpg * submission.gpu_count)

        if submission.mem_gb is not None:
            resolved_mem_gb = float(submission.mem_gb)
        elif submission.gpu_count == 0:
            def_mpc = (
                part_defs.def_mem_gb_per_cpu
                if part_defs and part_defs.def_mem_gb_per_cpu and part_defs.def_mem_gb_per_cpu > 0
                else round(max(0.5, float(node.mem_total_gb) / max(1, node.cpus_total)), 2)
            )
            mem_cap = round(max(1.0, float(node.mem_total_gb) * 0.45), 1)
            resolved_mem_gb = min(mem_cap, round(resolved_cpus * def_mpc, 1))
        else:
            def_mpg = (
                part_defs.def_mem_gb_per_gpu
                if part_defs and part_defs.def_mem_gb_per_gpu and part_defs.def_mem_gb_per_gpu > 0
                else float(max(1, (int(node.mem_total_gb) * 80 // 100) // max(1, node.gpus_total)))
            )
            resolved_mem_gb = round(def_mpg * submission.gpu_count, 2)

        if resolved_cpus > node.cpus_total:
            raise AdapterError(
                f"Requested {resolved_cpus} CPUs exceeds node capacity ({node.cpus_total})"
            )
        if resolved_mem_gb > node.mem_total_gb:
            raise AdapterError(
                f"Requested {resolved_mem_gb} GB RAM exceeds node capacity ({node.mem_total_gb} GB)"
            )

        active_in_qos = sum(
            1
            for j in self._jobs.get(submission.node_id, [])
            if j.local_username == submission.local_username
            and j.qos == submission.qos
            and j.raw_state.strip().upper().split("+")[0] not in _TERMINAL_STATES
        )
        if active_in_qos >= self._max_submit_jobs_per_user:
            raise AdapterError(
                f"QOSMaxJobsPerUserLimit reached ({self._max_submit_jobs_per_user})"
            )

        new_dependency: Optional[str] = None
        new_raw_reason = "Resources"
        if submission.dependency is not None:
            try:
                cleaned_dep = validate_dependency(submission.dependency)
            except ValueError as exc:
                raise AdapterError(str(exc)) from exc
            dep_job_id = cleaned_dep.split(":", 1)[1]
            dep_job = next(
                (
                    j
                    for j in self._jobs.get(submission.node_id, [])
                    if j.job_id == dep_job_id
                ),
                None,
            )
            if dep_job is None:
                raise AdapterError(
                    f"Batch job submission failed: Invalid job id specified / invalid dependency ({cleaned_dep})"
                )
            dep_state = normalize_slurm_state(dep_job.raw_state)
            if (
                dep_state == "completed"
                or dep_job.started_at is not None
                or dep_state in {"running", "starting", "completing", "suspended"}
            ):
                new_dependency = None
                new_raw_reason = "Resources"
            elif dep_state == "pending":
                new_dependency = cleaned_dep
                new_raw_reason = "Dependency"
            else:
                new_dependency = cleaned_dep
                new_raw_reason = "DependencyNeverSatisfied"

        if submission.hold:
            new_raw_reason = "JobHeldUser"

        job_id = self._alloc_job_id()
        base_priority = _QOS_TIER_PRIORITY[submission.qos]
        self.submitted_requests.append(submission.model_copy(deep=True))
        job = RawSlurmJob(
            job_id=job_id,
            node_id=submission.node_id,
            local_username=submission.local_username,
            partition=submission.partition,
            qos=submission.qos,
            raw_state="PENDING",
            raw_reason=new_raw_reason,
            gpu_count=submission.gpu_count,
            allocated_gpu_indices=[],
            cpus=resolved_cpus,
            mem_gb=resolved_mem_gb,
            walltime_limit_minutes=submission.walltime_limit_minutes,
            elapsed_minutes=0,
            submitted_at=self._clock(),
            nice=0,
            priority=base_priority,
            dependency=new_dependency,
            command=submission.command,
            script_path=submission.script_path,
            work_dir=submission.work_dir,
        )
        self._jobs.setdefault(submission.node_id, []).append(job)
        self._base_priorities[(submission.node_id, job_id)] = base_priority
        return job.model_copy(deep=True)

    def lease_submit(self, record: dict) -> dict:
        from labrack.adapters.lease import SchedulerFailure

        node = record["node_id"]
        owner = record["local_username"]
        if record["tag"] != f"labrack:lease:{record['lease_id']}":
            raise AdapterError("Invalid allocation tag")
        coexist = self.supports_interactive_coexistence(node)
        incoming_class = "priority" if record["qos"] == "priority" else "dev"
        active_leases = [
            j for j in self.list_jobs(node)
            if j.lease_id and j.local_username == owner and j.raw_state not in _TERMINAL_STATES
        ]
        if not coexist and active_leases:
            existing = active_leases[0]
            raise SchedulerFailure(
                "labrack-allocate",
                1,
                f"labrack-allocate: error: [LabRack] You already have an active or pending "
                f"interactive allocation (Job {existing.job_id}, QOS {existing.qos}). "
                f"Release it or rejoin with `lab dev`.\n"
                f"labrack-allocate: error: Unspecified error\n",
            )
        for existing in active_leases:
            existing_class = "priority" if existing.qos == "priority" else "dev"
            if existing_class == incoming_class:
                raise SchedulerFailure(
                    "labrack-allocate",
                    1,
                    f"labrack-allocate: error: [LabRack] You already have an active or pending "
                    f"{incoming_class} interactive allocation (Job {existing.job_id}, QOS {existing.qos}). "
                    f"Release it or rejoin with `lab dev`.\n"
                    f"labrack-allocate: error: Unspecified error\n",
                )
            if incoming_class == "dev" and existing_class == "priority" and existing.raw_state == "RUNNING":
                raise SchedulerFailure(
                    "labrack-allocate",
                    1,
                    f"labrack-allocate: error: [LabRack] Your priority interactive allocation "
                    f"(Job {existing.job_id}, QOS priority) is already running. "
                    f"Reconnect with `lab dev` or release it before starting a new dev allocation.\n"
                    f"labrack-allocate: error: Unspecified error\n",
                )
        eligibility = datetime.fromisoformat(record["earliest_start"])
        job = self.submit_job(RawJobSubmission(
            node_id=node, local_username=owner, qos=record["qos"],
            partition=record.get("partition") or ("main" if record["gpu_count"] else "cpu"),
            gpu_count=record["gpu_count"], cpus=record.get("cpus"), mem_gb=record.get("mem_gb"),
            walltime_limit_minutes=record["duration_minutes"], work_dir="/",
        ))
        stored = next(j for j in self._jobs[node] if j.job_id == job.job_id)
        stored.lease_id = record["lease_id"]
        stored.estimated_start_at = eligibility
        return self._lease_snapshot(stored)

    def lease_reconcile(self, record: dict) -> list[dict]:
        node = record["node_id"]
        self._ensure_reachable(node)
        seen: dict[str, dict] = {}
        for pool in (self._jobs.get(node, []), self._completed_jobs.get(node, [])):
            for job in pool:
                if (
                    job.lease_id == record["lease_id"]
                    and job.local_username == record["local_username"]
                    and job.node_id == node
                ):
                    if record.get("job_id") and record["job_id"] != job.job_id:
                        continue
                    if job.raw_state == "RUNNING" and job.started_at:
                        if job.started_at + timedelta(minutes=job.walltime_limit_minutes) <= self._clock():
                            job.raw_state = "TIMEOUT"
                    if job.job_id not in seen:
                        seen[job.job_id] = self._lease_snapshot(job)
        return list(seen.values())

    @staticmethod
    def _lease_snapshot(job: RawSlurmJob) -> dict:
        return {
            "node_id": job.node_id, "job_id": job.job_id, "lease_id": job.lease_id,
            "local_username": job.local_username, "tag": f"labrack:lease:{job.lease_id}",
            "submitted_at": job.submitted_at.astimezone(timezone.utc).isoformat(),
            "started_at": job.started_at.astimezone(timezone.utc).isoformat() if job.started_at else None,
            "state": job.raw_state, "wait_reason": job.raw_reason,
            "duration_minutes": job.walltime_limit_minutes,
        }

    def lease_observe(self, record: dict) -> Optional[dict]:
        node = record["node_id"]
        self._ensure_reachable(node)
        matches = [
            j for j in self._jobs.get(node, [])
            if j.lease_id == record["lease_id"] or j.job_id == record.get("job_id")
        ]
        if not matches:
            matches = [j for j in self._completed_jobs.get(node, []) if j.lease_id == record["lease_id"]]
        if not matches:
            return None
        job = matches[0]
        if (
            len(matches) != 1 or job.lease_id != record["lease_id"]
            or record["tag"] != f"labrack:lease:{job.lease_id}"
            or job.node_id != node or job.local_username != record["local_username"]
            or (record.get("job_id") and record["job_id"] != job.job_id)
            or (record.get("submitted_at") and datetime.fromisoformat(record["submitted_at"]) != job.submitted_at)
        ):
            raise AdapterError("Lease allocation binding changed")
        if job.raw_state == "RUNNING" and job.started_at:
            if job.started_at + timedelta(minutes=job.walltime_limit_minutes) <= self._clock():
                job.raw_state = "TIMEOUT"
        return self._lease_snapshot(job)

    def _require_active_lease(self, record: dict, states: set[str]) -> None:
        if not record.get("job_id") or not record.get("submitted_at"):
            raise AdapterError("Incomplete allocation binding")
        observation = self.lease_observe(record)
        if not observation or observation["state"] not in states:
            raise AdapterError("Lease is no longer active")

    def lease_cancel(self, record: dict) -> None:
        self._require_active_lease(record, {"PENDING", "RUNNING"})
        self.cancel_job(record["node_id"], record["job_id"])

    def lease_update(self, record: dict, minutes: int) -> None:
        self._require_active_lease(record, {"RUNNING"})
        self.update_job_walltime(record["node_id"], record["job_id"], minutes)

    def lease_contested(self, record: dict) -> bool:
        node = self.get_node(record["node_id"])
        if not node.allocation_data_known or node.allocation_conflict:
            return True
        return any(
            j.job_id != record["job_id"] and j.raw_state == "PENDING"
            and j.raw_reason not in {"JobHeldUser", "JobHeldAdmin", "DependencyNeverSatisfied"}
            for j in self.list_jobs(record["node_id"])
        )

    def update_job_nice(self, node_id: str, job_id: str, nice: int) -> None:
        self._ensure_reachable(node_id)
        for job in self._jobs.get(node_id, []):
            if job.job_id == job_id:
                base = self._get_base_priority(job)
                job.nice = nice
                job.priority = max(1, base - nice)
                return
        raise AdapterError(f"Job {job_id} not found on {node_id}")

    def update_job_qos(self, node_id: str, job_id: str, qos: str) -> None:
        self._ensure_reachable(node_id)
        if qos not in _QOS_TIER_PRIORITY:
            raise AdapterError(f"Unsupported QOS: {qos}")
        for job in self._jobs.get(node_id, []):
            if job.job_id == job_id:
                old_tier = _QOS_TIER_PRIORITY.get(job.qos, 1000)
                new_tier = _QOS_TIER_PRIORITY[qos]
                base = self._get_base_priority(job) + (new_tier - old_tier)
                self._base_priorities[(node_id, job_id)] = base
                job.qos = qos  # type: ignore[assignment]
                job.priority = max(1, base - job.nice)
                return
        raise AdapterError(f"Job {job_id} not found on {node_id}")

    def update_job_walltime(
        self, node_id: str, job_id: str, walltime_minutes: int
    ) -> None:
        self._ensure_reachable(node_id)
        if walltime_minutes < 1:
            raise AdapterError("Walltime must be >= 1 minute")
        for job in self._jobs.get(node_id, []):
            if job.job_id == job_id:
                job.walltime_limit_minutes = walltime_minutes
                return
        raise AdapterError(f"Job {job_id} not found on {node_id}")

    def clear_job_dependency(self, node_id: str, job_id: str) -> None:
        self._ensure_reachable(node_id)
        for job in self._jobs.get(node_id, []):
            if job.job_id == job_id:
                job.dependency = None
                if job.raw_reason in {"Dependency", "DependencyNeverSatisfied"}:
                    job.raw_reason = "Resources"
                return
        raise AdapterError(f"Job {job_id} not found on {node_id}")

    def release_job(self, node_id: str, job_id: str) -> None:
        self._ensure_reachable(node_id)
        for job in self._jobs.get(node_id, []):
            if job.job_id == job_id:
                if job.raw_reason == "JobHeldUser":
                    if job.dependency:
                        dep_job_id = job.dependency.split(":", 1)[1]
                        dep_job = next(
                            (
                                j
                                for j in self._jobs.get(node_id, [])
                                if j.job_id == dep_job_id
                            ),
                            None,
                        )
                        if dep_job is None:
                            completed_match = any(
                                j.job_id == dep_job_id
                                for j in self._completed_jobs.get(node_id, [])
                            )
                            if completed_match:
                                job.dependency = None
                                job.raw_reason = "Resources"
                            else:
                                job.raw_reason = "DependencyNeverSatisfied"
                        else:
                            dep_state = normalize_slurm_state(dep_job.raw_state)
                            if (
                                dep_state == "completed"
                                or dep_job.started_at is not None
                                or dep_state
                                in {"running", "starting", "completing", "suspended"}
                            ):
                                job.dependency = None
                                job.raw_reason = "Resources"
                            elif dep_state == "pending":
                                job.raw_reason = "Dependency"
                            else:
                                job.raw_reason = "DependencyNeverSatisfied"
                    else:
                        job.raw_reason = "Resources"
                return
        raise AdapterError(f"Job {job_id} not found on {node_id}")

    def cancel_job(self, node_id: str, job_id: str) -> None:
        self._ensure_reachable(node_id)
        for job in self._jobs.get(node_id, []):
            if job.job_id == job_id:
                was_unstarted_pending = (
                    job.started_at is None
                    and normalize_slurm_state(job.raw_state) == "pending"
                )
                job.raw_state = "CANCELLED"
                job.raw_reason = "None"
                if was_unstarted_pending:
                    dep_tag = f"after:{job_id}"
                    for j in self._jobs.get(node_id, []):
                        if (
                            normalize_slurm_state(j.raw_state) == "pending"
                            and j.dependency == dep_tag
                        ):
                            if j.raw_reason != "JobHeldUser":
                                j.raw_reason = "DependencyNeverSatisfied"
                return
        raise AdapterError(f"Job {job_id} not found on {node_id}")

    def drain_node(self, node_id: str, reason: str) -> None:
        self._ensure_reachable(node_id)
        node = self._nodes.get(node_id)
        if node is None:
            raise NodeUnreachableError(f"Unknown Slurm node: {node_id}")
        node.slurm_state = "draining" if node.gpus_allocated > 0 else "drained"
        node.reason = reason

    def resume_node(self, node_id: str) -> None:
        self._ensure_reachable(node_id)
        node = self._nodes.get(node_id)
        if node is None:
            raise NodeUnreachableError(f"Unknown Slurm node: {node_id}")
        node.slurm_state = "mixed" if node.gpus_allocated > 0 else "idle"
        node.reason = None

    def list_maintenance_windows(self, node_id: str) -> List[RawMaintenanceWindow]:
        self._ensure_reachable(node_id)
        now = self._clock()
        results: List[RawMaintenanceWindow] = []
        for win in self._maintenance_windows.get(node_id, []):
            start_utc = (
                win.start_time.astimezone(timezone.utc)
                if win.start_time.tzinfo is not None
                else win.start_time.replace(tzinfo=timezone.utc)
            )
            end_utc = (
                win.end_time.astimezone(timezone.utc)
                if win.end_time.tzinfo is not None
                else win.end_time.replace(tzinfo=timezone.utc)
            )
            if end_utc <= now:
                continue
            live_state = "ACTIVE" if start_utc <= now < end_utc else "INACTIVE"
            results.append(
                win.model_copy(
                    deep=True,
                    update={
                        "start_time": start_utc,
                        "end_time": end_utc,
                        "state": live_state,
                        "is_labrack_managed": win.reservation_name.startswith("labrack_maint_"),
                    },
                )
            )
        results.sort(key=lambda w: (w.start_time, w.reservation_name))
        return results

    def create_maintenance_window(
        self,
        node_id: str,
        *,
        reservation_name: str,
        start_time: datetime,
        duration_minutes: int,
        reason: Optional[str] = None,
    ) -> RawMaintenanceWindow:
        self._ensure_reachable(node_id)
        if node_id not in self._nodes:
            raise NodeUnreachableError(f"Unknown Slurm node: {node_id}")
        try:
            cleaned_name = validate_maintenance_reservation_name(reservation_name)
            cleaned_duration = validate_maintenance_duration_minutes(duration_minutes)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc

        start_utc = (
            start_time.astimezone(timezone.utc)
            if start_time.tzinfo is not None
            else start_time.replace(tzinfo=timezone.utc)
        ).replace(microsecond=0)
        end_utc = start_utc + timedelta(minutes=cleaned_duration)
        now = self._clock()

        existing = self._maintenance_windows.get(node_id, [])
        if any(w.reservation_name == cleaned_name and w.end_time > now for w in existing):
            raise AdapterError(
                f"Reservation {cleaned_name} already exists on {node_id}"
            )
        live_state = "ACTIVE" if start_utc <= now < end_utc else "INACTIVE"
        window = RawMaintenanceWindow(
            reservation_name=cleaned_name,
            node_id=node_id,
            start_time=start_utc,
            end_time=end_utc,
            duration_minutes=cleaned_duration,
            state=live_state,  # type: ignore[arg-type]
            flags=["MAINT", "IGNORE_JOBS"],
            reason=reason,
            is_labrack_managed=cleaned_name.startswith("labrack_maint_"),
        )
        self._maintenance_windows.setdefault(node_id, []).append(window)
        return window.model_copy(deep=True)

    def delete_maintenance_window(
        self, node_id: str, reservation_name: str
    ) -> None:
        self._ensure_reachable(node_id)
        try:
            cleaned_name = validate_maintenance_reservation_name(reservation_name)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        windows = self._maintenance_windows.get(node_id, [])
        for idx, win in enumerate(windows):
            if win.reservation_name == cleaned_name:
                del windows[idx]
                return
        raise AdapterError(f"Reservation {cleaned_name} not found on {node_id}")

    def validate_path(self, node_id: str, local_username: str, path: str) -> bool:
        self._ensure_reachable(node_id)
        if (node_id, local_username, path) in self._existing_paths:
            return True
        if self._allow_all_paths:
            normalized = path.strip()
            if not normalized:
                return False
            # Reject obvious non-existent sentinel paths in demo mode unless explicitly registered
            if normalized.startswith(("/missing", "/nonexistent", "/does-not-exist")):
                return False
            return True
        return False

    def provision_user(self, node_id: str, local_username: str) -> None:
        from labrack.adapters.ports import SlurmCommandError
        from labrack.node_agent import validate_username

        self._ensure_reachable(node_id)
        try:
            cleaned_user = validate_username(local_username)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        if (node_id, cleaned_user) in self.missing_os_users:
            raise AdapterError(
                f"Local user '{cleaned_user}' does not exist on {node_id}"
            )
        if (node_id, cleaned_user) in self.provision_failures:
            rc, stderr = self.provision_failures[(node_id, cleaned_user)]
            raise SlurmCommandError(
                "sacctmgr provision user",
                rc,
                stderr,
                detail=(
                    f"sacctmgr provision user failed on {node_id} (exit {rc}): "
                    f"{stderr.strip() or f'exit {rc}'}"
                ),
            )
        self.provisioned_users.add((node_id, cleaned_user))

