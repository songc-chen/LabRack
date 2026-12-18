"""Internal helper-to-agent transport for bound Slurm lease operations."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from labrack.adapters.ports import AdapterError
from labrack.config import HelperConfig


class LeaseCommand(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)

    node_id: str
    local_username: str
    lease_id: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    tag: str
    job_id: str | None = Field(default=None, pattern=r"^[0-9]+$")
    submitted_at: str | None = None
    earliest_start: str | None = None
    gpu_count: int = Field(ge=0)
    duration_minutes: int = Field(ge=1, le=10080)
    qos: Literal["dev", "priority"]
    cpus: int | None = Field(default=None, ge=1)
    mem_gb: float | None = Field(default=None, gt=0)
    jupyter: bool = False
    shared_ram_mode: bool = False

    def checked(self, config: HelperConfig, node_id: str) -> dict:
        node = config.get_node(node_id)
        if node is None or node_id != self.node_id or not any(
            user.aliases.get(node_id) == self.local_username for user in config.users
        ):
            raise AdapterError("Unknown lease node or owner")
        if self.tag != f"labrack:lease:{self.lease_id}":
            raise AdapterError("Invalid lease identity")
        return dict(
            self.model_dump(),
            node_gpu_count=node.gpu_count,
            normal_max=config.policy.normal_qos_max_walltime_minutes,
            partition=node.partition if self.gpu_count else node.cpu_partition,
        )
