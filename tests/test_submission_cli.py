"""Explicit inputs and private diagnostics for CLI and MCP submission."""

import io

import httpx
import pytest

from labrack.cli import main
from labrack.client import LabApiError, response_error
from labrack.mcp_server import submit_job


@pytest.mark.parametrize(
    ("args", "hint"),
    [(["--gpus", "1"], "Choose a time limit"), (["--time", "1h"], "Choose --gpus")],
)
def test_lab_run_requires_new_job_choices_before_network(args, hint):
    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    err = io.StringIO()
    assert main(
        ["run", *args, "--", "hostname"],
        client_factory=lambda *_: Client(),
        stderr=err,
    ) == 1
    assert hint in err.getvalue()


@pytest.mark.parametrize("options", [{}, {"gpu_count": 1}, {"walltime_minutes": 60}])
def test_mcp_does_not_invent_submission_inputs(options):
    def unexpected(request):
        pytest.fail(f"Unexpected request to {request.url}")

    with pytest.raises(LabApiError) as failure:
        submit_job(
            "node", "/tmp", command="hostname", **options,
            transport=httpx.MockTransport(unexpected),
        )
    assert failure.value.status_code == 422


def test_private_scheduler_diagnostics_preserve_lines():
    stderr = "invalid request\n  Choose a limit.\n"
    body = {"error_code": "SLURM_COMMAND_FAILED", "command": "sbatch",
            "exit_code": 17, "raw_stderr": stderr}
    error = response_error(httpx.Response(502, json=body))
    assert error.status_code == 502
    assert str(error).endswith(f"(sbatch exited 17)\n{stderr}")
    assert stderr not in str(response_error(httpx.Response(403, json=body)))
