"""Feature HTTP routers mounted under both /api/v1 and /api."""

from lab_helper.api.routers.auth import router as auth_router

__all__ = ["auth_router"]
