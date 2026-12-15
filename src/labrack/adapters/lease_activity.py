"""Read cgroup v2 activity on the workstation that runs the allocation."""

from pathlib import Path


def _gpu_zero(expected_count):
    import pynvml

    try:
        pynvml.nvmlInit()
        try:
            count = pynvml.nvmlDeviceGetCount()
            if count <= 0 or count != expected_count:
                return None
            # Without a trusted index map, activity on any GPU vetoes an idle sample.
            return all(
                pynvml.nvmlDeviceGetUtilizationRates(pynvml.nvmlDeviceGetHandleByIndex(i)).gpu == 0
                for i in range(count)
            )
        finally:
            pynvml.nvmlShutdown()
    except pynvml.NVMLError:
        return None


def read_activity(job_id, gpu_count, node_gpu_count, root=Path("/sys/fs/cgroup")):
    if not job_id.isascii() or not job_id.isdecimal():
        return None
    try:
        jobs = [path for layout in (
            "system.slice/slurmstepd.scope", "slurm", "system.slice/slurmstepd.scope/uid_*",
        ) for path in root.glob(f"{layout}/job_{job_id}") if path.is_dir()]
        if len(jobs) != 1:
            return None
        job = jobs[0]
        stat = job.stat()
        cpu = int(dict(line.split() for line in (job / "cpu.stat").read_text().splitlines())["usage_usec"])
        steps = list(job.glob("step_*"))
        if cpu < 0 or job / "step_batch" not in steps:
            return None
        detached = True
        for step in steps:
            events = (step / "cgroup.events").read_text().splitlines()
            populated = dict(line.split() for line in events)["populated"]
            if populated not in {"0", "1"} or (step.name == "step_batch" and populated != "1"):
                return None
            if step.name not in {"step_batch", "step_extern"} and populated == "1":
                detached = False
        gpu_zero = _gpu_zero(node_gpu_count) if gpu_count else True
        if gpu_zero is None or job.stat().st_ino != stat.st_ino:
            return None
        return dict(cpu_usec=cpu, cgroup=f"{stat.st_dev}:{stat.st_ino}",
                    detached=detached, gpu_zero=gpu_zero)
    except (OSError, ValueError, KeyError, ImportError):
        return None
