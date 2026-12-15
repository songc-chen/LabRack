"""Tagged leases keep their accounting but cannot take batch-only actions."""

import pytest

from labrack.main import build_demo_app
from labrack.models import RawSlurmJob
from labrack.schemas.admin import PriorityRequestCreate
from labrack.services.admin import AdminValidationError
from labrack.services.jobs import JobValidationError
from labrack.services.swaps import SwapValidationError


@pytest.mark.parametrize("qos", ["dev", "priority"])
def test_lease_is_private_nontransferable_and_billed(qos):
    state = build_demo_app().state
    node = "node-1"
    jid = "9001"
    state.slurm.add_job(RawSlurmJob(
        node_id=node, job_id=jid, local_username="bob", lease_id="private-binding",
        qos=qos, submitted_at=state.clock(), gpu_count=1,
    ))
    state.slurm.add_job(RawSlurmJob(
        node_id=node, job_id="9002", local_username="carol",
        qos="normal", submitted_at=state.clock(), gpu_count=1,
    ))
    with pytest.raises(SwapValidationError):
        state.swap_service.voluntary_yield("bob", node, jid)
    with pytest.raises(SwapValidationError):
        state.swap_service.preview_swap("bob", node, jid, "1001")
    with pytest.raises(SwapValidationError):
        state.swap_service.preview_swap("carol", node, "9002", jid)
    with pytest.raises(JobValidationError):
        state.jobs_service.cancel_job("bob", node, jid)
    with pytest.raises(AdminValidationError):
        state.admin_service.submit_priority_request(
            "bob", PriorityRequestCreate(node_id=node, job_id=jid, reason="Extend")
        )
    state.nice_reconciler.reconcile_all()
    assert state.slurm.get_job(node, jid).nice == 0
    state.fairshare_service.record_slice()
    before = state.store.get_fairshare_accumulator("bob")
    state.slurm.start_job(node, jid, allocated_gpu_indices=[1])
    with pytest.raises(SwapValidationError):
        state.swap_service.preview_swap("carol", node, "9002", jid)
    state.fairshare_service.record_slice()
    after = state.store.get_fairshare_accumulator("bob")
    assert after.decayed_gpu_minutes > (before.decayed_gpu_minutes if before else 0)
    view = next(job for job in state.jobs_service.get_my_jobs("bob").jobs if job.job_id == jid)
    assert "Interactive Lease" in view.badges
    assert "private-binding" not in view.model_dump_json()
