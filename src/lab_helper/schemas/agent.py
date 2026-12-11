"""Pydantic schemas for authenticated AI Agent HTTP endpoints (#10)."""

from __future__ import annotations

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

from lab_helper.models import (
    FleetStatusResponse,
    JobOwnerRef,
    PlainLanguageExplanation,
    PublicJobView,
    RawSlurmDiagnostics,
)
from lab_helper.schemas.fairshare import FairshareUserSummary


class AgentStatusResponse(BaseModel):
    """Unified fleet visibility plus caller-scoped active/pending jobs (zero private fields)."""

    generated_at: datetime
    owner: JobOwnerRef
    auth_scope: Literal["web", "cli", "agent"]
    fleet: FleetStatusResponse
    my_jobs: List[PublicJobView] = Field(default_factory=list)
    my_running_jobs: List[PublicJobView] = Field(default_factory=list)
    my_pending_jobs: List[PublicJobView] = Field(default_factory=list)
    fairshare: Optional[FairshareUserSummary] = None
    unavailable_node_ids: List[str] = Field(default_factory=list)


class AgentJobExplanationResponse(BaseModel):
    """Plain-language job wait/state explanation and Fairshare context (zero private fields)."""

    generated_at: datetime
    job: PublicJobView
    raw_slurm: RawSlurmDiagnostics
    state_explanation: PlainLanguageExplanation
    fairshare_explanation: Optional[str] = None
    fairshare_summary: Optional[FairshareUserSummary] = None
    queue_position: Optional[int] = None
    estimated_start_at: Optional[datetime] = None
    estimated_window: Optional[str] = None
    plain_language_summary: str
