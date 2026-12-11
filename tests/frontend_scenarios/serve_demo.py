"""Serve disposable browser scenarios with the project's fake fleet and filesystem."""

import argparse
import os
import secrets
import socket
from datetime import timedelta
from pathlib import Path

import uvicorn


def handover_app(base):
    from lab_helper.api.app import create_app
    from lab_helper.config import UserIdentityConfig
    from lab_helper.models import RawSlurmJob

    state = base.state
    config = state.config.model_copy(deep=True)
    config.users.append(UserIdentityConfig(
        user_id="dan", display_name="Dan", aliases={"node-1": "dan", "node-2": "dan"},
    ))
    app = create_app(config=config, slurm=state.slurm, telemetry=state.telemetry,
                     notifier=state.notifier, clock=state.clock,
                     static_dir=Path(__file__).resolve().parents[2] / "frontend/dist")
    now = state.clock()
    for uid, minutes in [("alice", 60), ("bob", 90), ("carol", 120)]:
        app.state.store.upsert_fairshare_accumulator(
            user_id=uid, decayed_gpu_minutes=minutes, last_updated_at=now,
        )
    for index, (login, base_priority) in enumerate(
        [("bob", 1300), ("carol", 1200), ("alice_w1", 1000), ("carol", 1000)], 1
    ):
        state.slurm.add_job(RawSlurmJob(
            job_id=str(1100 + index), node_id="node-1", local_username=login,
            raw_reason="Resources", submitted_at=now - timedelta(minutes=5-index),
            priority=base_priority,
        ))
    app.state.nice_reconciler.reconcile_node("node-1", now=now)
    state.slurm.register_path("node-1", "alice_w1", "/home/alice_w1/private_exp")
    for path in ("/home/dan/experiment", "/home/dan/experiment/train.sh"):
        state.slurm.register_path("node-1", "dan", path)
    return app


def main() -> None:
    if os.environ.get("LAB_HELPER_CONFIG"):
        raise SystemExit("Unset LAB_HELPER_CONFIG to run the disposable demo.")
    if not (Path(__file__).resolve().parents[2] / "frontend/dist/index.html").is_file():
        raise SystemExit("Build frontend/dist with npm run build in frontend/ first.")

    from lab_helper.main import app
    from lab_helper.services.auth import hash_secret

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--handover", action="store_true", help="Seed the four-person C7 queue")
    if parser.parse_args().handover:
        app = handover_app(app)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        print(f"Guest: http://localhost:{port}/", flush=True)
        now = app.state.clock()
        for user in app.state.config.users:
            local = user.aliases["node-2"]
            work_dir = f"/home/{local}/experiment"
            for path in (work_dir, f"{work_dir}/train.sh"):
                app.state.slurm.register_path("node-2", local, path)
            code = secrets.token_hex(4).upper()
            app.state.store.create_pairing_code(
                code_hash=hash_secret(code),
                user_id=user.user_id,
                node_id="node-2",
                local_username=local,
                created_at=now,
                expires_at=now + timedelta(minutes=app.state.config.policy.pairing_code_ttl_minutes),
            )
            print(f"{user.user_id}: http://{user.user_id}.localhost:{port}/#bind={code}", flush=True)
        uvicorn.Server(uvicorn.Config(app, access_log=False)).run(sockets=[listener])


if __name__ == "__main__":
    main()
