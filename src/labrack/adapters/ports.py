"""Narrow external adapter Protocols defining Seam 1 boundaries."""

from __future__ import annotations

from typing import Dict, List, Optional, Protocol, Sequence, Tuple

from labrack.models import (
    NotificationMessage,
    OSIdentityAssertion,
    RawJobSubmission,
    RawNodeTelemetry,
    RawPartitionDefaults,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
)


class AdapterError(RuntimeError):
    """Base error raised by external OS/Slurm/telemetry adapters."""


class SlurmSubmitError(AdapterError):
    """A failed scheduler command with private operator diagnostics."""

    def __init__(self, exit_code: int, raw_stderr: str):
        self.exit_code = exit_code
        self.raw_stderr = raw_stderr
        super().__init__(f"sbatch exited {exit_code}")


class NodeUnreachableError(AdapterError):
    """Raised when a workstation's Slurm daemon or telemetry endpoint cannot be reached."""


class NodePrivilegeError(AdapterError):
    """Raised when a node agent fails due to host sudo/privilege misconfiguration."""


class NotificationDeliveryError(AdapterError):
    """Raised when a 1-to-1 private notification channel fails to deliver."""


class IdentityVerificationError(AdapterError):
    """Raised when an OS identity assertion fails cryptographic or freshness checks."""


class IdentityVerifierAdapter(Protocol):
    """Verifies unforgeable OS-level user identity assertions (SO_PEERCRED / MUNGE)."""

    def verify(self, assertion: OSIdentityAssertion) -> Tuple[str, str]:
        """Verify an OS identity assertion and return (node_id, local_username)."""


class SlurmAdapter(Protocol):
    """Narrow interface wrapping Standard Slurm read queries and audited updates."""

    def get_node(self, node_id: str) -> RawSlurmNode:
        """Fetch raw Slurm state for a single workstation."""

    def get_partition_defaults(
        self, node_id: str, partition: str
    ) -> Optional[RawPartitionDefaults]:
        """Return cached live Slurm partition defaults, or None if unavailable."""

    def get_node_partition_defaults(
        self, node_id: str
    ) -> Dict[str, RawPartitionDefaults]:
        """Return cached live Slurm partition defaults for all partitions on a node."""

    def list_jobs(self, node_id: str) -> List[RawSlurmJob]:
        """List active and queued Slurm jobs on a workstation."""

    def list_completed_jobs(
        self,
        node_id: str,
        *,
        local_username: Optional[str] = None,
        limit: int = 50,
    ) -> List[RawSlurmJob]:
        """List completed/terminated historical Slurm jobs (e.g. via sacct)."""

    def get_job(self, node_id: str, job_id: str) -> Optional[RawSlurmJob]:
        """Fetch a single Slurm job by node and job_id, or None if not found."""

    def submit_job(self, submission: RawJobSubmission) -> RawSlurmJob:
        """Submit a batch job via sbatch under the caller's local identity."""

    def list_reservations(
        self,
        node_id: str,
        *,
        jobs: Optional[Sequence[RawSlurmJob]] = None,
    ) -> List[RawSlurmReservation]:
        """List native Slurm reservations on a workstation."""

    def update_job_nice(self, node_id: str, job_id: str, nice: int) -> None:
        """Apply a Slurm Nice adjustment to a pending job."""

    def update_job_qos(self, node_id: str, job_id: str, qos: str) -> None:
        """Update a job's QOS (e.g. admin-approved priority or long)."""

    def update_job_walltime(
        self, node_id: str, job_id: str, walltime_minutes: int
    ) -> None:
        """Update a pending/running job's walltime limit."""

    def clear_job_dependency(self, node_id: str, job_id: str) -> None:
        """Clear a pending job's Slurm dependency (`scontrol update JobId=<id> Dependency=`)."""

    def release_job(self, node_id: str, job_id: str) -> None:
        """Release a held pending job (`scontrol release <id>`)."""

    def cancel_job(self, node_id: str, job_id: str) -> None:
        """Cancel a job via scancel."""

    def create_reservation(
        self, reservation: RawSlurmReservation
    ) -> RawSlurmReservation:
        """Create a native Slurm reservation (Flags=IGNORE_JOBS)."""

    def delete_reservation(self, node_id: str, reservation_name: str) -> None:
        """Delete/early-release a native Slurm reservation."""

    def drain_node(self, node_id: str, reason: str) -> None:
        """Gently drain a workstation without killing running jobs."""

    def resume_node(self, node_id: str) -> None:
        """Resume a drained workstation."""

    def validate_path(self, node_id: str, local_username: str, path: str) -> bool:
        """Verify that a target directory or script path exists on the workstation."""


class TelemetryAdapter(Protocol):
    """Narrow interface wrapping per-node read-only pynvml/cgroup telemetry."""

    def get_node_telemetry(self, node_id: str) -> RawNodeTelemetry:
        """Fetch the latest point-in-time telemetry snapshot for a workstation."""


class PrivateNotifier(Protocol):
    """Strict 1-to-1 private notification adapter (never group-chat broadcasts)."""

    def send(self, message: NotificationMessage) -> None:
        """Deliver a single 1-to-1 private notification."""
