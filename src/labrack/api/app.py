"""FastAPI application factory for the Thin Helper Layer (Seam 1 HTTP boundary)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from labrack.adapters.fake_identity import FakeIdentityVerifierAdapter
from labrack.adapters.ilink_clawbot import (
    HttpILinkClawBotTransport,
    ILinkClawBotTransport,
)
from labrack.adapters.ports import (
    AdapterError,
    IdentityVerifierAdapter,
    PrivateNotifier,
    SlurmAdapter,
    TelemetryAdapter,
)
from labrack.api.routers import auth_router
from labrack.api.routers.admin import router as admin_router
from labrack.api.routers.agent import router as agent_router
from labrack.api.routers.ops import router as ops_router
from labrack.api.routers.fairshare import router as fairshare_router
from labrack.api.routers.inbox import router as inbox_router
from labrack.api.routers.jobs import router as jobs_router
from labrack.api.routers.leases import router as leases_router
from labrack.api.routers.swaps import router as swaps_router
from labrack.api.routers.wechat import router as wechat_router
from labrack.config import HelperConfig
from labrack.identity import IdentityResolver
from labrack.models import (
    FleetStatusResponse,
    HealthResponse,
    JobDetailResponse,
    NodeStatusView,
    OnboardingGuideResponse,
    QueueResponse,
)
from labrack.services.admin import AdminService
from labrack.services.admin_usage import AdminUsageService
from labrack.services.auth import AuthService
from labrack.services.fairshare import FairshareService
from labrack.services.fleet import FleetService
from labrack.services.jobs import JobsService
from labrack.services.leases import LeaseService
from labrack.services.nice_reconciler import NiceReconciler
from labrack.services.notifications import NotificationService
from labrack.services.patrol import PatrolService
from labrack.services.swaps import SwapService
from labrack.services.wechat_clawbot import WeChatClawBotService
from labrack.store import OperationalStore
from labrack.update_relay import register_update_relay

ClockFn = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def create_app(
    *,
    config: HelperConfig,
    slurm: SlurmAdapter,
    telemetry: TelemetryAdapter,
    notifier: PrivateNotifier,
    clock: ClockFn = _utc_now,
    cors_origins: Sequence[str] = (),
    static_dir: Optional[Path] = None,
    demo_stale_services: Optional[dict[str, FleetService]] = None,
    store: Optional[OperationalStore] = None,
    identity_verifier: Optional[IdentityVerifierAdapter] = None,
    auth_service: Optional[AuthService] = None,
    notification_service: Optional[NotificationService] = None,
    patrol_service: Optional[PatrolService] = None,
    fairshare_service: Optional[FairshareService] = None,
    nice_reconciler: Optional[NiceReconciler] = None,
    jobs_service: Optional[JobsService] = None,
    swap_service: Optional[SwapService] = None,
    admin_service: Optional[AdminService] = None,
    admin_usage_service: Optional[AdminUsageService] = None,
    wechat_transport: Optional[ILinkClawBotTransport] = None,
    wechat_clawbot_service: Optional[WeChatClawBotService] = None,
) -> FastAPI:
    """Create the Thin Helper Layer FastAPI app wired to injected Seam 1 adapters."""
    app = FastAPI(
        title="Lab GPU Resource Helper",
        version="0.1.0",
        description=(
            "Thin Stateless Helper Layer over Standard Slurm for heterogeneous "
            "intranet GPU workstations."
        ),
    )

    register_update_relay(app, config)

    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cors_origins),
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["*"],
        )

    resolved_store = store or OperationalStore(config.storage.sqlite_path, clock=clock)
    identity = IdentityResolver(config.users, store=resolved_store)
    resolved_verifier = identity_verifier or FakeIdentityVerifierAdapter(
        store=resolved_store, clock=clock
    )
    resolved_auth = auth_service or AuthService(
        config=config,
        store=resolved_store,
        identity=identity,
        verifier=resolved_verifier,
        clock=clock,
    )
    resolved_notifications = notification_service or NotificationService(
        config=config,
        store=resolved_store,
        notifier=notifier,
        slurm=slurm,
        identity=identity,
        clock=clock,
    )
    resolved_patrol = patrol_service or PatrolService(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        store=resolved_store,
        notifications=resolved_notifications,
        identity=identity,
        clock=clock,
    )
    resolved_fairshare = fairshare_service or FairshareService(
        config=config,
        slurm=slurm,
        store=resolved_store,
        identity=identity,
        clock=clock,
    )
    resolved_reconciler = nice_reconciler or NiceReconciler(
        config=config,
        slurm=slurm,
        store=resolved_store,
        fairshare_service=resolved_fairshare,
        identity=identity,
        clock=clock,
    )
    resolved_jobs = jobs_service or JobsService(
        config=config,
        slurm=slurm,
        store=resolved_store,
        identity=identity,
        clock=clock,
        nice_reconciler=resolved_reconciler,
    )
    resolved_swaps = swap_service or SwapService(
        config=config,
        slurm=slurm,
        store=resolved_store,
        notifications=resolved_notifications,
        nice_reconciler=resolved_reconciler,
        fairshare_service=resolved_fairshare,
        identity=identity,
        clock=clock,
    )
    resolved_admin = admin_service or AdminService(
        config=config,
        slurm=slurm,
        store=resolved_store,
        notifications=resolved_notifications,
        identity=identity,
        clock=clock,
    )
    resolved_admin_usage = admin_usage_service or AdminUsageService(
        config=config,
        slurm=slurm,
        store=resolved_store,
        identity=identity,
        clock=clock,
    )
    fleet_service = FleetService(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        identity=identity,
        clock=clock,
        fairshare_service=resolved_fairshare,
        store=resolved_store,
    )
    resolved_leases = LeaseService(
        config, resolved_store, slurm, clock, identity=identity
    )
    resolved_wechat_transport = wechat_transport or HttpILinkClawBotTransport()
    resolved_wechat = wechat_clawbot_service or WeChatClawBotService(
        config=config,
        store=resolved_store,
        transport=resolved_wechat_transport,
        fleet_service=fleet_service,
        jobs_service=resolved_jobs,
        lease_service=resolved_leases,
        swap_service=resolved_swaps,
        admin_service=resolved_admin,
        notifications=resolved_notifications,
        identity=identity,
        clock=clock,
    )
    resolved_notifications.set_wechat_push_hook(resolved_wechat.push_active_window_sync)
    resolved_leases.set_wechat_push_hook(resolved_wechat.push_active_window_sync)

    if demo_stale_services is not None and patrol_service is None:
        resolved_patrol.run_tick()

    # Expose wired dependencies on app.state for downstream feature routers (#04-#10).
    app.state.config = config
    app.state.slurm = slurm
    app.state.telemetry = telemetry
    app.state.notifier = notifier
    app.state.identity = identity
    app.state.store = resolved_store
    app.state.identity_verifier = resolved_verifier
    app.state.auth_service = resolved_auth
    app.state.notification_service = resolved_notifications
    app.state.patrol_service = resolved_patrol
    app.state.fairshare_service = resolved_fairshare
    app.state.nice_reconciler = resolved_reconciler
    app.state.jobs_service = resolved_jobs
    app.state.lease_service = resolved_leases
    app.state.swap_service = resolved_swaps
    app.state.admin_service = resolved_admin
    app.state.admin_usage_service = resolved_admin_usage
    app.state.fleet_service = fleet_service
    app.state.wechat_clawbot_transport = resolved_wechat_transport
    app.state.wechat_clawbot_service = resolved_wechat
    app.state.clock = clock

    def snapshot_service(stale_node: Optional[str]) -> FleetService:
        if stale_node is None:
            return fleet_service
        if not demo_stale_services or stale_node not in demo_stale_services:
            raise HTTPException(status_code=400, detail="Unknown demo scenario")
        return demo_stale_services[stale_node]

    @app.get("/api/v1/health", response_model=HealthResponse)
    @app.get("/api/health", response_model=HealthResponse, tags=["system"])
    def get_health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            topology=config.topology,
            configured_nodes=len(config.nodes),
            generated_at=clock(),
        )

    @app.get("/api/v1/fleet", response_model=FleetStatusResponse)
    @app.get("/api/fleet", response_model=FleetStatusResponse, tags=["fleet"])
    def get_fleet(stale_node: Optional[str] = None) -> FleetStatusResponse:
        """Read-only unified multi-workstation status (no authentication required)."""
        return snapshot_service(stale_node).get_fleet_status()

    @app.get("/api/v1/nodes/{node_id}", response_model=NodeStatusView)
    @app.get("/api/nodes/{node_id}", response_model=NodeStatusView, tags=["fleet"])
    def get_node(node_id: str, stale_node: Optional[str] = None) -> NodeStatusView:
        """Read-only single-workstation detail view (no authentication required)."""
        node = snapshot_service(stale_node).get_node_status(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail=f"Unknown workstation: {node_id}")
        return node

    @app.get("/api/v1/queue", response_model=QueueResponse, tags=["queue"])
    @app.get("/api/queue", response_model=QueueResponse, tags=["queue"])
    def get_queue(
        node_id: Optional[str] = Query(default=None),
        owner: Optional[str] = Query(default=None),
        qos: Optional[str] = Query(default=None),
        state: Optional[str] = Query(default=None),
    ) -> QueueResponse:
        """Read-only unified cross-node queue (strictly public fields only)."""
        return fleet_service.get_queue(
            node_id=node_id,
            owner=owner,
            qos=qos,
            state=state,
        )

    @app.get(
        "/api/v1/jobs/{node_id}/{job_id}",
        response_model=JobDetailResponse,
        tags=["queue"],
    )
    @app.get(
        "/api/jobs/{node_id}/{job_id}",
        response_model=JobDetailResponse,
        tags=["queue"],
    )
    def get_job_detail(node_id: str, job_id: str) -> JobDetailResponse:
        """Public job detail for the slide-over drawer (no private commands/logs)."""
        try:
            detail = fleet_service.get_job_detail(node_id, job_id)
        except AdapterError:
            raise HTTPException(status_code=503, detail="Job status temporarily unavailable") from None
        if detail is None:
            raise HTTPException(
                status_code=404,
                detail=f"Job {job_id} not found on workstation {node_id}",
            )
        return detail

    @app.get(
        "/api/v1/onboarding",
        response_model=OnboardingGuideResponse,
        tags=["onboarding"],
    )
    @app.get(
        "/api/onboarding",
        response_model=OnboardingGuideResponse,
        tags=["onboarding"],
    )
    def get_onboarding() -> OnboardingGuideResponse:
        """Structured 3-step 60-second newcomer quick-start guide."""
        return fleet_service.get_onboarding_guide()

    for feature_router in (
        auth_router,
        inbox_router,
        fairshare_router,
        jobs_router,
        leases_router,
        swaps_router,
        admin_router,
        agent_router,
        ops_router,
        wechat_router,
    ):
        app.include_router(feature_router, prefix="/api/v1")
        app.include_router(feature_router, prefix="/api")

    if static_dir is not None and static_dir.is_dir():
        static_root = static_dir.resolve()
        assets = static_root / "assets"
        if assets.is_dir():
            app.mount("/assets", StaticFiles(directory=assets), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def dashboard(path: str):
            first_segment = path.split("/", 1)[0]
            if first_segment in {"api", "assets"}:
                raise HTTPException(status_code=404)
            if path and "." in Path(path).name:
                candidate = (static_root / path).resolve()
                if candidate.is_relative_to(static_root) and candidate.is_file():
                    return FileResponse(candidate)
                raise HTTPException(status_code=404)
            return FileResponse(static_root / "index.html")

    return app
