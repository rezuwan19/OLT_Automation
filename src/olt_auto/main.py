"""FastAPI application entrypoint with DB initialization and 07:00 AM scheduler lifespan."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from olt_auto import __version__
from olt_auto.api.routes import router as api_router
from olt_auto.db.session import init_db_async
from olt_auto.services.lookup_service import LookupService
from olt_auto.services.scheduler import SyncScheduler
from olt_auto.services.sync_service import SyncService


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize database tables and run the daily 07:00 AM sync scheduler."""
    await init_db_async()

    sync_service = getattr(app.state, "sync_service", None) or SyncService()
    lookup_service = getattr(app.state, "lookup_service", None) or LookupService()
    app.state.sync_service = sync_service
    app.state.lookup_service = lookup_service

    scheduler = SyncScheduler(sync_service)
    app.state.scheduler = scheduler
    scheduler.start()
    try:
        yield
    finally:
        scheduler.shutdown()


app = FastAPI(
    title="OLT Auto",
    description="Multi-brand OLT & MikroTik PPPoE automation platform",
    version=__version__,
    lifespan=lifespan,
)

app.include_router(api_router)


@app.get("/health", tags=["system"])
def health_check() -> dict[str, str]:
    """Basic health check endpoint."""
    return {"status": "ok", "version": __version__}
