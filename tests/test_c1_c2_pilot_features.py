"""Unit and seam tests for C1 (native interactive allocations) and C2 (shared host RAM)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from labrack.adapters import lease
from labrack.adapters.fake_notifier import InMemoryPrivateNotifier
from labrack.adapters.fake_slurm import FakeSlurmAdapter
from labrack.adapters.fake_telemetry import FakeTelemetryAdapter
from labrack.adapters.ports import AdapterError
from labrack.adapters.slurm_route2 import Route2SlurmAdapter
from labrack.config import load_config
from labrack.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawPartitionDefaults,
    RawSlurmJob,
    RawSlurmNode,
)
from labrack.schemas.jobs import JobSubmitRequest
from labrack.services.fleet import FleetService
from labrack.services.jobs import JobsService, JobValidationError
from labrack.services.leases import LeaseService
from labrack.services.notifications import NotificationService
from labrack.services.patrol import PatrolService
from labrack.store import OperationalStore

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)


def test_slurm_lua_and_host_config_templates_match_pilot_contracts() -> None:
    job_submit = (REPO_ROOT / "config/slurm/job_submit.lua.example").read_text(encoding="utf-8")
    assert "ESLURM_INVALID_JOB_SUBMIT" not in job_submit or "is nil in Lua" in job_submit
    assert "return slurm.ERROR" in job_submit
    assert "mem_per_tres" in job_submit
    assert "DEBOUNCE_SECONDS = 2" in job_submit
    assert "slurm.jobs" in job_submit

    cli_filter = (REPO_ROOT / "config/slurm/cli_filter.lua.example").read_text(encoding="utf-8")
    assert "Submit on 'normal' first (up to 72h)" in cli_filter
    assert "lab dev --gpus" in cli_filter
    assert "dev, normal, long, priority" in cli_filter
    assert "main_shared_ram" in cli_filter

    cgroup = (REPO_ROOT / "config/slurm/cgroup.conf.example").read_text(encoding="utf-8")
    assert "MaxRAMPercent=100" in cgroup
    assert "AllowedSwapSpace=5" in cgroup

    scope = (REPO_ROOT / "scripts/systemd/slurmstepd.scope.d/lab-memory-pool.conf").read_text(encoding="utf-8")
    assert "MemoryHigh=" in scope and "MemoryMax=" in scope and "MemorySwapMax=" in scope

    alloc_c = (REPO_ROOT / "scripts/labrack_allocate.c").read_text(encoding="utf-8")
    assert "slurm_allocate_resources(" in alloc_c
    assert "desc.immediate = 0" in alloc_c
    assert "desc.alloc_resp_port = 0" in alloc_c


def test_c1_hold_promotion_failure_cancels_held_job_and_omits_mem_on_shared_ram(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    submitted = "2026-12-18T10:00:00+00:00"
    record = dict(
        node_id="node-1",
        local_username="owner",
        lease_id="L9",
        tag="labrack:lease:L9",
        job_id=None,
        submitted_at=None,
        qos="priority",
        gpu_count=2,
        duration_minutes=180,
        partition="main",
        mem_gb=32.0,
        shared_ram_mode=True,
        jupyter=False,
    )

    def command(args: list[str]) -> str:
        calls.append(args)
        if args[0] == "squeue":
            if len(calls) == 1:
                return ""
            return f"88|owner|labrack-interactive|{submitted}|PENDING|{submitted}|2:00:00|JobHeldUser|labrack:lease:L9"
        if any("labrack-allocate" in str(a) for a in args):
            return "88"
        if args[:2] == ["scontrol", "update"]:
            raise lease.SchedulerFailure("scontrol update", 1, "Update denied", "SLURM_UPDATE_FAILED")
        return ""

    monkeypatch.setattr(lease, "_run", command)
    monkeypatch.setattr(lease, "_account", lambda _: SimpleNamespace(pw_name="owner", pw_dir="/home/owner"))
    with pytest.raises(AdapterError):
        lease.local_action("submit", record)

    launch = calls[1]
    assert not any(a.startswith("--mem-mb=") for a in launch)
    assert "--hold" in launch
    assert ["scancel", "88"] in calls


def test_c2_parse_partition_select_type_parameters_auto_detection() -> None:
    main_line = (
        "PartitionName=main State=UP SelectTypeParameters=CR_CORE "
        "JobDefaults=DefCpuPerGPU=8 MaxTime=7-00:00:00"
    )
    cpu_line = (
        "PartitionName=cpu State=UP SelectTypeParameters=CR_CORE_MEMORY "
        "DefMemPerCPU=4096M MaxCPUsPerNode=32 MaxTime=1-00:00:00"
    )
    main_parsed = Route2SlurmAdapter._parse_partition_line(main_line)
    cpu_parsed = Route2SlurmAdapter._parse_partition_line(cpu_line)
    assert main_parsed is not None and main_parsed.is_shared_ram is True
    assert cpu_parsed is not None and cpu_parsed.is_shared_ram is False


def test_c2_jobs_reject_explicit_mem_and_strip_legacy_rerun_on_cr_core(
    tmp_path: Path,
) -> None:
    cfg = load_config(CONFIG_PATH)
    node_id = cfg.nodes[0].node_id
    slurm = FakeSlurmAdapter()
    slurm.set_allow_all_paths(True)
    slurm.upsert_node(
        RawSlurmNode(
            node_id=node_id,
            slurm_state="idle",
            cpus_total=cfg.nodes[0].total_cpus,
            mem_total_gb=float(cfg.nodes[0].total_mem_gb),
            gpus_total=cfg.nodes[0].gpu_count,
        )
    )
    slurm.set_partition_defaults(
        node_id,
        "main",
        RawPartitionDefaults(
            partition="main",
            def_cpu_per_gpu=8,
            select_type_parameters="CR_CORE",
        ),
    )
    slurm.set_partition_defaults(
        node_id,
        "cpu",
        RawPartitionDefaults(
            partition="cpu",
            def_mem_gb_per_cpu=4.0,
            select_type_parameters="CR_CORE_MEMORY",
        ),
    )
    store = OperationalStore(tmp_path / "ops.db")
    svc = JobsService(config=cfg, slurm=slurm, store=store, clock=lambda: NOW)

    # 1. Explicit RAM on CR_Core GPU job is rejected
    with pytest.raises(JobValidationError, match="shared host RAM"):
        svc.submit_job(
            "alice",
            JobSubmitRequest(
                node_id=node_id,
                gpu_count=1,
                mem_gb=16.0,
                walltime_minutes=60,
                work_dir="/home/alice/work",
                command="python train.py",
            ),
            source="cli",
        )

    # 2. Omitted RAM on CR_Core GPU job succeeds
    res = svc.submit_job(
        "alice",
        JobSubmitRequest(
            node_id=node_id,
            gpu_count=1,
            mem_gb=None,
            walltime_minutes=60,
            work_dir="/home/alice/work",
            command="python train.py",
        ),
        source="cli",
    )
    assert res.job.job_id

    # 3. CPU-only job still accepts explicit RAM
    cpu_res = svc.submit_job(
        "alice",
        JobSubmitRequest(
            node_id=node_id,
            gpu_count=0,
            cpus=2,
            mem_gb=8.0,
            walltime_minutes=60,
            work_dir="/home/alice/work",
            command="python prep.py",
        ),
        source="cli",
    )
    assert cpu_res.job.is_cpu_only is True

    # 4. Legacy GPU template with saved mem_explicit=True strips RAM on rerun with notice
    tpl = store.get_job_template(res.template_id)
    assert tpl is not None
    store.upsert_job_template(
        replace(tpl, mem_gb=32.0, requested_mem_gb=32.0, mem_explicit=True)
    )
    rerun_res = svc.rerun_template("alice", res.template_id, source="web")
    assert rerun_res.warning is not None
    assert "Removed saved RAM request" in rerun_res.warning


def test_c2_fleet_exposes_shared_pool_and_patrol_targets_high_ram_owners_only(
    tmp_path: Path,
) -> None:
    cfg = load_config(CONFIG_PATH)
    node = cfg.nodes[0]
    slurm = FakeSlurmAdapter()
    slurm.upsert_node(
        RawSlurmNode(
            node_id=node.node_id,
            slurm_state="mixed",
            cpus_total=node.total_cpus,
            cpus_allocated=8,
            mem_total_gb=float(node.total_mem_gb),
            mem_allocated_gb=8.0,
            gpus_total=node.gpu_count,
            gpus_allocated=1,
        )
    )
    slurm.set_partition_defaults(
        node.node_id,
        "main",
        RawPartitionDefaults(partition="main", def_cpu_per_gpu=8, select_type_parameters="CR_CORE"),
    )
    alice_local = cfg.users[0].aliases[node.node_id]
    bob_local = cfg.users[1].aliases[node.node_id]
    for job in (
        RawSlurmJob(
            job_id="501",
            node_id=node.node_id,
            local_username=alice_local,
            partition="main",
            qos="normal",
            raw_state="RUNNING",
            gpu_count=1,
            allocated_gpu_indices=[0],
            allocated_cpu_cores=[0, 1, 2, 3],
            cpus=4,
            mem_gb=226.0,
            mem_observed_used_gb=180.0,
            mem_limit_gb=226.0,
            mem_swap_used_gb=2.5,
            walltime_limit_minutes=120,
            elapsed_minutes=10,
            submitted_at=NOW,
            started_at=NOW,
        ),
        RawSlurmJob(
            job_id="502",
            node_id=node.node_id,
            local_username=bob_local,
            partition="cpu",
            qos="normal",
            raw_state="RUNNING",
            gpu_count=0,
            allocated_cpu_cores=[4, 5],
            cpus=2,
            mem_gb=8.0,
            mem_observed_used_gb=4.0,
            mem_limit_gb=8.0,
            mem_swap_used_gb=0.0,
            walltime_limit_minutes=120,
            elapsed_minutes=10,
            submitted_at=NOW,
            started_at=NOW,
        ),
    ):
        slurm.add_job(job)
    telemetry = FakeTelemetryAdapter()
    telemetry.put_snapshot(
        RawNodeTelemetry(
            node_id=node.node_id,
            sampled_at=NOW,
            cpu_observed_pct=35.0,
            mem_observed_used_gb=205.0,
            mem_total_gb=float(node.total_mem_gb),
            shared_pool_mem_live_gb=205.0,
            shared_pool_mem_high_gb=200.0,
            shared_pool_mem_max_gb=226.0,
            shared_pool_swap_used_gb=2.5,
            shared_pool_swap_max_gb=24.0,
            shared_pool_pressure_some_avg10=12.5,
            gpus=[
                RawGpuTelemetry(
                    index=i,
                    model=node.gpu_model,
                    compute_utilization_pct=50.0 if i == 0 else 0.0,
                    vram_used_gb=10.0 if i == 0 else 0.1,
                    vram_total_gb=float(node.gpu_vram_gb),
                    power_watts=120.0,
                    power_limit_watts=300.0,
                )
                for i in range(node.gpu_count)
            ],
        )
    )
    store = OperationalStore(tmp_path / "ops.db")
    fleet = FleetService(cfg, slurm, telemetry, clock=lambda: NOW, store=store)
    status = fleet.get_fleet_status()
    nv = status.nodes[0]
    assert nv.gpu_shared_ram_mode is True
    assert nv.host_resources.shared_pool_mem_high_gb == 200.0
    assert nv.host_resources.shared_pool_mem_max_gb == 226.0
    j501 = next(j for j in nv.running_jobs if j.job_id == "501")
    j502 = next(j for j in nv.running_jobs if j.job_id == "502")
    assert j501.mem_limit_gb == 226.0 and j501.mem_swap_used_gb == 2.5
    assert j502.mem_swap_used_gb is None  # 0.0 swap omitted

    # Patrol emits shared-pool pressure ONLY to high-RAM owner (alice), never low-RAM peer (bob)
    notifier = InMemoryPrivateNotifier()
    notifs = NotificationService(config=cfg, store=store, notifier=notifier, clock=lambda: NOW)
    patrol = PatrolService(
        config=cfg, slurm=slurm, telemetry=telemetry, store=store, notifications=notifs, clock=lambda: NOW
    )
    tick = patrol.run_tick()
    assert tick.alerts_by_category.get("memory_pressure", 0) == 1
    assert len(store.list_notifications(cfg.users[0].user_id)) == 1
    assert len(store.list_notifications(cfg.users[1].user_id)) == 0


def test_c2_shared_pool_cgroup_reader_and_graceful_degradation(tmp_path: Path) -> None:
    from labrack.adapters.telemetry_pynvml import collect_shared_pool_cgroup_metrics

    # Missing directory degrades cleanly to all-None
    empty = collect_shared_pool_cgroup_metrics(tmp_path / "missing")
    assert all(v is None for v in empty.values())

    scope = tmp_path / "system.slice" / "slurmstepd.scope"
    scope.mkdir(parents=True)
    gib = 1024 ** 3
    (scope / "memory.current").write_text(str(60 * gib), encoding="utf-8")
    (scope / "memory.stat").write_text(f"anon {50 * gib}\ninactive_file {10 * gib}\n", encoding="utf-8")
    (scope / "memory.high").write_text(str(200 * gib), encoding="utf-8")
    (scope / "memory.max").write_text(str(226 * gib), encoding="utf-8")
    (scope / "memory.swap.current").write_text(str(2 * gib), encoding="utf-8")
    (scope / "memory.swap.max").write_text(str(24 * gib), encoding="utf-8")
    (scope / "memory.pressure").write_text(
        "some avg10=4.75 avg60=1.20 avg300=0.30 total=999\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
        encoding="utf-8",
    )

    metrics = collect_shared_pool_cgroup_metrics(tmp_path)
    assert metrics["shared_pool_mem_live_gb"] == 50.0  # 60 - 10 inactive_file
    assert metrics["shared_pool_mem_high_gb"] == 200.0
    assert metrics["shared_pool_mem_max_gb"] == 226.0
    assert metrics["shared_pool_swap_used_gb"] == 2.0
    assert metrics["shared_pool_swap_max_gb"] == 24.0
    assert metrics["shared_pool_pressure_some_avg10"] == 4.75

    # 'max' values degrade cleanly to None
    (scope / "memory.max").write_text("max\n", encoding="utf-8")
    (scope / "memory.swap.max").write_text("max\n", encoding="utf-8")
    metrics2 = collect_shared_pool_cgroup_metrics(tmp_path)
    assert metrics2["shared_pool_mem_max_gb"] is None
    assert metrics2["shared_pool_swap_max_gb"] is None


def test_c2_job_cgroup_metrics_and_slurm_merge(tmp_path: Path) -> None:
    from labrack.adapters.slurm_route2 import Route2SlurmAdapter
    from labrack.node_agent import collect_job_cgroup_metrics

    gib = 1024 ** 3
    jdir = tmp_path / "system.slice" / "slurmstepd.scope" / "job_701"
    jdir.mkdir(parents=True)
    (jdir / "memory.current").write_text(str(24 * gib), encoding="utf-8")
    (jdir / "memory.stat").write_text(f"inactive_file {4 * gib}\n", encoding="utf-8")
    (jdir / "memory.max").write_text(str(226 * gib), encoding="utf-8")
    (jdir / "memory.swap.current").write_text(str(1 * gib), encoding="utf-8")

    collected = collect_job_cgroup_metrics(["701", "702"], cgroup_root=tmp_path)
    assert collected["701"]["mem_observed_used_gb"] == 20.0
    assert collected["701"]["mem_limit_gb"] == 226.0
    assert collected["701"]["mem_swap_used_gb"] == 1.0
    assert collected["702"]["mem_observed_used_gb"] is None
    assert collected["702"]["mem_limit_gb"] is None

    # Verify _merge_squeue_and_scontrol preserves mem_limit_gb and mem_swap_used_gb
    sq = RawSlurmJob(
        job_id="701",
        node_id="node-a",
        local_username="alice",
        raw_state="PENDING",
        submitted_at=NOW,
    )
    sc = sq.model_copy(update={"mem_limit_gb": 226.0, "mem_swap_used_gb": 1.0})
    merged = Route2SlurmAdapter._merge_squeue_and_scontrol(sq, sc)
    assert merged.mem_limit_gb == 226.0
    assert merged.mem_swap_used_gb == 1.0


def test_c2_lease_limits_sets_shared_ram_mode_and_rejects_explicit_mem(tmp_path: Path) -> None:
    from labrack.services.leases import LeaseService, Rejected

    cfg = load_config(CONFIG_PATH)
    node = cfg.nodes[0]
    slurm = FakeSlurmAdapter()
    slurm.set_partition_defaults(
        node.node_id,
        node.partition,
        RawPartitionDefaults(partition=node.partition, def_cpu_per_gpu=4, select_type_parameters="CR_CORE"),
    )
    store = OperationalStore(tmp_path / "lease_c2.db")
    svc = LeaseService(cfg, store, slurm, clock=lambda: NOW)

    # Valid C2 GPU lease with mem_gb=None must record shared_ram_mode=True
    rec_ok = {
        "node_id": node.node_id,
        "gpu_count": 1,
        "cpus": None,
        "mem_gb": None,
        "qos": "dev",
    }
    svc._limits(rec_ok, 60)
    assert rec_ok["shared_ram_mode"] is True

    # GPU lease with explicit mem_gb must be rejected with SHARED_RAM_NO_MEM
    rec_bad = {
        "node_id": node.node_id,
        "gpu_count": 1,
        "cpus": None,
        "mem_gb": 16.0,
        "qos": "dev",
    }
    with pytest.raises(Rejected) as exc_info:
        svc._limits(rec_bad, 60)
    status_code, payload = exc_info.value.result
    assert status_code == 422
    assert payload["error_code"] == "SHARED_RAM_NO_MEM"


def test_c1_jupyter_step_start_show_stop_seam(tmp_path: Path, monkeypatch) -> None:
    import io
    from types import SimpleNamespace
    from labrack import session_runtime
    from labrack.commands_dev import handle_dev

    # Track calls and simulate idempotent start -> show -> status -> stop
    state: dict[str, object] = {"running": False, "launches": 0}

    def fake_read_status(lease_id: str, job_id: str) -> dict:
        if state["running"]:
            return {"jupyter_status": "ready", "jupyter_url": "http://localhost:21000"}
        return {"jupyter_status": "unavailable", "jupyter_url": None}

    def fake_launcher(cmd):
        assert cmd[:4] == ["srun", "--jobid=777", "--overlap", "--nodes=1"]
        assert "labrack.session_runtime" in cmd
        state["launches"] = int(state["launches"]) + 1
        state["running"] = True
        return SimpleNamespace(poll=lambda: None)

    def fake_stop_jupyter(lease_id: str, job_id: str) -> dict:
        state["running"] = False
        return {"jupyter_status": "disabled", "jupyter_url": None}

    monkeypatch.setattr(session_runtime, "read_status", fake_read_status)
    monkeypatch.setattr(session_runtime, "stop_jupyter", fake_stop_jupyter)

    # 1. Start via ensure_jupyter_step
    r1 = session_runtime.ensure_jupyter_step("L1", "777", launcher=fake_launcher, wait_timeout=1.0)
    assert r1 == {"jupyter_status": "ready", "jupyter_url": "http://localhost:21000"}
    assert state["launches"] == 1

    # 2. Second call is idempotent (no duplicate srun launch)
    r2 = session_runtime.ensure_jupyter_step("L1", "777", launcher=fake_launcher, wait_timeout=1.0)
    assert r2 == r1
    assert state["launches"] == 1

    # 3. CLI seam: lab dev jupyter status (read-only) -> lab dev jupyter stop -> lab dev jupyter (start)
    class FakeClient:
        token = "tok"

        def get_fleet(self):
            return {"nodes": [{"node_id": "n1", "hostname": "testhost"}]}

        def get_auth_me(self):
            return {"authenticated": True, "user": {"user_id": "alice"}}

        def request(self, method, path, **kwargs):
            return [
                {
                    "lease_id": "L1",
                    "node_id": "n1",
                    "owner_id": "alice",
                    "state": "running",
                    "version": 1,
                    "job_id": "777",
                    "submitted_at": NOW.isoformat(),
                }
            ]

    import labrack.commands_dev as commands_dev

    monkeypatch.setattr(commands_dev.socket, "gethostname", lambda: "testhost")
    monkeypatch.setattr(commands_dev, "_check_binding", lambda lease: "777")
    monkeypatch.setattr(
        session_runtime,
        "ensure_jupyter_step",
        lambda lid, jid, **kw: fake_read_status(lid, jid)
        if state["running"]
        else (fake_launcher(session_runtime.jupyter_step_command(lid, jid)) and fake_read_status(lid, jid)),
    )

    def _run_dev_jupyter(cmd_args: list[str]) -> str:
        out, err = io.StringIO(), io.StringIO()
        ns = SimpleNamespace(
            node=None, gpus=None, cpu_only=False, time=None, cpus=None, mem=None,
            reason=None, earliest_start=None, jupyter=False, no_jupyter=False,
            dry_run=False, dev_action="jupyter", command=cmd_args,
        )
        rc = handle_dev(ns, FakeClient(), lambda c: 0, out, err, lambda t: 60)
        assert rc == 0, err.getvalue()
        return out.getvalue()

    assert "ready" in _run_dev_jupyter(["status"])
    assert "disabled" in _run_dev_jupyter(["stop"])
    assert "unavailable" in _run_dev_jupyter(["status"])
    assert state["launches"] == 1  # status is strictly read-only
    assert "ready" in _run_dev_jupyter([])
    assert state["launches"] == 2


def test_c1_job_submit_lua_and_allocate_c_contract_guards() -> None:
    root = Path(__file__).resolve().parents[1]
    lua = (root / "config" / "slurm" / "job_submit.lua.example").read_text(encoding="utf-8")
    assert 'job_desc.qos = "dev"' in lua
    assert 'qos ~= "dev"' in lua
    assert "slurm.ESLURM_INVALID_JOB_SUBMIT" not in lua.replace(
        "slurm.ESLURM_INVALID_JOB_SUBMIT is nil", ""
    )

    c_src = (root / "scripts" / "labrack_allocate.c").read_text(encoding="utf-8")
    assert "cpus > UINT16_MAX" in c_src
    assert "*work_dir == '\\0'" in c_src
    assert "desc.min_cpus = cpus > 0 ? cpus : 1" not in c_src
    assert "desc.min_cpus = cpus;" in c_src
