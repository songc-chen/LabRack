"""Pydantic schemas for cross-node global Fairshare & Nice reconciliation (#08)."""

from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Optional

from pydantic import BaseModel, Field

from lab_helper.models import JobOwnerRef


class FairshareUserSummary(BaseModel):
    """Per-user global decayed GPU consumption and resulting Fairshare Nice offset."""

    user_id: str
    display_name: Optional[str] = None
    decayed_gpu_hours: float = Field(ge=0.0)
    decayed_gpu_minutes: float = Field(default=0.0, ge=0.0)
    fairshare_nice: int = Field(ge=0, le=10000)
    half_life_hours: int = Field(ge=1)
    max_nice_offset: int = Field(default=2000, ge=100, le=10000)
    reference_gpu_hours: float = Field(default=48.0, gt=0.0)
    plain_language_summary: str
    last_updated_at: Optional[datetime] = None


class FairshareMeResponse(FairshareUserSummary):
    """Authenticated caller's private Fairshare summary (no public leaderboard)."""

    user: Optional[JobOwnerRef] = None
    generated_at: datetime


class FairshareReconcileResult(BaseModel):
    """Summary of a Fairshare usage-slice and Nice reconciliation tick."""

    recorded_slices: int = 0
    updated_jobs_by_node: Dict[str, int] = Field(default_factory=dict)
    total_updated_jobs: int = 0
    skipped_nodes: List[str] = Field(default_factory=list)
    generated_at: datetime
