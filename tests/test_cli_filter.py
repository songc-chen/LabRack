"""Exercise the native Slurm 23.11 Lua callback without a running scheduler."""

from pathlib import Path

import pytest


TEMPLATE = Path(__file__).resolve().parents[1] / "config/slurm/cli_filter.lua.example"


@pytest.fixture
def load_filter():
    lua53 = pytest.importorskip("lupa.lua53")

    def load(site_policy=False):
        runtime = lua53.LuaRuntime()
        errors, warnings = [], []
        runtime.globals().slurm = runtime.table(
            SUCCESS=0, ERROR=-1, log_error=errors.append, log_info=warnings.append,
        )
        source = TEMPLATE.read_text()
        if site_policy:
            source = source.replace("qos_limits = {}", "qos_limits = {dev = 120, normal = 4320}")
            source = source.replace("default_qos = nil", 'default_qos = "normal"')
            source = source.replace("partition_limits = {}", "partition_limits = {main = 10080, cpu = 1440}")
            source = source.replace("default_partition = nil", 'default_partition = "main"')
        assert runtime.execute(source) == 0
        assert runtime.globals().slurm_cli_setup_defaults(runtime.table(), True) == 0

        def submit(**options):
            return runtime.globals().slurm_cli_pre_submit(runtime.table_from(options), 0)

        return submit, errors, warnings

    return load


@pytest.mark.parametrize("kind", ["sbatch", "srun", "salloc"])
def test_new_allocations_require_time_and_resource_choice(load_filter, kind):
    submit, errors, _ = load_filter()
    assert submit(type=kind, gpus="1", time="unset") == -1
    assert "Set --time" in errors[-1]
    assert submit(type=kind, time="30") == -1
    assert "Select GPUs" in errors[-1]
    assert submit(type=kind, time="30", gpus="1") == 0


@pytest.mark.parametrize("options", [
    {"gpus": "a100:2"},
    {"gpus-per-task": "1"},
    {"gpus-per-socket": "1"},
    {"gres": "scratch:2,gpu:2"},
    {"gres": "gpu:a100:1"},
    {"gres": "gres/gpu:1"},
    {"gres": "gres/gpu:a100:1"},
    {"tres-per-task": "gres/gpu:1"},
])
def test_gpu_equivalents_and_cpu_conflict(load_filter, options):
    submit, _, _ = load_filter()
    assert submit(type="sbatch", time="00:30:00", **options) == 0
    assert submit(type="sbatch", partition="cpu", time="30", **options) == -1


def test_cpu_only_and_job_steps(load_filter):
    submit, _, _ = load_filter()
    assert submit(type="sbatch", time="40", partition="cpu") == 0
    assert submit(type="sbatch", partition="cpu") == -1
    assert submit(type="sbatch", time="40", gres="gpu:a100:0") == -1
    assert submit(type="sbatch", time="40", gres="license:2") == -1
    assert submit(type="srun", jobid="22") == 0
    assert submit(type="srun", jobid="unset") == -1
    assert submit(type="sbatch", jobid="22") == -1


def test_near_limit_only_warns_once_and_skips_unknown_limits(load_filter):
    submit, _, warnings = load_filter()
    assert submit(type="sbatch", time="108", qos="dev", gpus="1") == 0
    assert warnings == []
    submit, _, warnings = load_filter(site_policy=True)
    assert submit(type="sbatch", time="1:47:00", qos="dev", gpus="1") == 0
    assert submit(type="sbatch", time="108", qos="custom", gpus="1") == 0
    assert submit(type="sbatch", time="108", partition="custom", qos="dev", gpus="1") == 0
    assert warnings == []
    assert submit(type="sbatch", time="1:48:00", qos="dev", gpus="1") == 0
    assert submit(type="sbatch", time="2:00:00", qos="dev", gpus="1") == 0
    assert warnings == [
        "This time limit is near the maximum. Finishing or releasing early returns resources immediately.",
    ]


def test_cpu_uses_the_smaller_partition_and_qos_ceiling(load_filter):
    submit, _, warnings = load_filter(site_policy=True)
    assert submit(type="sbatch", partition="cpu", time="21:35:00") == 0
    assert warnings == []
    assert submit(type="sbatch", partition="cpu", time="21:36:00") == 0
    assert len(warnings) == 1
