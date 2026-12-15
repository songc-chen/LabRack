"""Test caller-visible L4 submission behavior against fake schedulers."""

from fastapi.testclient import TestClient
import pytest

from labrack.adapters.ports import SlurmSubmitError
from labrack.api.deps import require_user
from labrack.main import build_demo_app
from labrack.models import JobOwnerRef
from labrack.services.auth import AuthContext


@pytest.fixture
def http():
    app = build_demo_app()
    app.dependency_overrides[require_user] = lambda: AuthContext(
        user=JobOwnerRef(user_id="bob", display_name="Bob"),
        is_admin=False, auth_kind="bearer", scope="cli", token_id="fixture",
    )
    with TestClient(app) as client:
        yield client
    app.state.store.close()


PAYLOAD = {
    "node_id": "node-1", "work_dir": "/tmp", "command": "hostname",
    "walltime_minutes": 30, "gpu_count": 1,
}
ROUTES = ["/api/v1/jobs", "/api/agent/jobs"]


@pytest.mark.parametrize("path", ROUTES)
@pytest.mark.parametrize("omitted,code", [
    ("walltime_minutes", "TIME_REQUIRED"),
    ("gpu_count", "GPU_CHOICE_REQUIRED"),
])
def test_new_submission_requires_explicit_choices(http, path, omitted, code):
    payload = dict(PAYLOAD)
    del payload[omitted]
    response = http.post(path, json=payload)
    assert response.status_code == 422, response.text
    assert response.json()["error_code"] == code
    assert "sbatch --gpus=1 --time=00:30:00 train.sh" in response.json()["detail"]


@pytest.mark.parametrize("path", ROUTES)
def test_cpu_partition_is_explicit_resource_choice(http, path):
    payload = dict(PAYLOAD, partition="cpu")
    del payload["gpu_count"]
    response = http.post(path, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["job"]["gpu_count"] == 0
    response = http.post(path, json=dict(payload, gpu_count=1))
    assert response.status_code == 400, response.text


@pytest.mark.parametrize("minutes,warns", [(1295, False), (1296, True), (1297, True)])
def test_cpu_near_limit_warns_without_rejecting(http, minutes, warns):
    response = http.post("/api/v1/jobs", json=dict(
        PAYLOAD, gpu_count=0, walltime_minutes=minutes,
    ))
    assert response.status_code == 200, response.text
    assert bool(response.json()["warning"]) is warns


@pytest.mark.parametrize("path", ROUTES)
def test_scheduler_error_preserves_exit_status_and_diagnostic(http, path, monkeypatch, caplog):
    raw = "sbatch: error: scheduler rejected request\n  additional detail\n"

    def fail(submission):
        raise SlurmSubmitError(17, raw)

    monkeypatch.setattr(http.app.state.slurm, "submit_job", fail)
    response = http.post(path, json=PAYLOAD)
    assert response.status_code == 502, response.text
    assert response.json() == {
        "status": 502, "error_code": "SLURM_COMMAND_FAILED", "detail": "sbatch exited 17",
        "command": "sbatch", "exit_code": 17, "raw_stderr": raw,
    }
    assert "additional detail" not in caplog.text
