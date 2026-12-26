"""FastAPI routes for OLT management, Sync Now, inventory, and targeted optical lookup."""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from olt_auto.api.schemas import (
    OltCreate,
    OltResponse,
    OnuResponse,
    PonPortResponse,
    SyncLogResponse,
    SyncResultResponse,
    SyncTriggerRequest,
    TargetOnuOpticalResponse,
)
from olt_auto.db.models import OLT, Onu, PonPort, SyncLog
from olt_auto.db.session import get_async_session
from olt_auto.services.lookup_service import (
    LookupNotFoundError,
    LookupService,
    LookupValidationError,
)
from olt_auto.services.sync_service import SyncService

router = APIRouter(prefix="/api/v1", tags=["olt-auto"])


def get_sync_service(request: Request) -> SyncService:
    """Resolve SyncService from app state (or instantiate default)."""
    svc = getattr(request.app.state, "sync_service", None)
    if svc is None:
        svc = SyncService()
        request.app.state.sync_service = svc
    return svc


def get_lookup_service(request: Request) -> LookupService:
    """Resolve LookupService from app state (or instantiate default)."""
    svc = getattr(request.app.state, "lookup_service", None)
    if svc is None:
        svc = LookupService()
        request.app.state.lookup_service = svc
    return svc


@router.get("/olts", response_model=list[OltResponse])
async def list_olts(
    session: Annotated[AsyncSession, Depends(get_async_session)],
) -> list[OLT]:
    """List all registered OLTs."""
    result = await session.execute(select(OLT).order_by(OLT.id))
    return list(result.scalars().all())


@router.post("/olts", response_model=OltResponse, status_code=status.HTTP_201_CREATED)
async def create_olt(
    payload: OltCreate,
    session: Annotated[AsyncSession, Depends(get_async_session)],
) -> OLT:
    """Register a new OLT device."""
    existing = (
        await session.execute(select(OLT).where(OLT.name == payload.name))
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"OLT with name {payload.name!r} already exists.",
        )

    olt = OLT(**payload.model_dump())
    session.add(olt)
    await session.flush()
    await session.refresh(olt)
    return olt


@router.post("/sync/now", response_model=list[SyncResultResponse])
async def trigger_sync_now(
    sync_service: Annotated[SyncService, Depends(get_sync_service)],
    payload: SyncTriggerRequest | None = None,
) -> list[SyncResultResponse]:
    """Manually trigger an immediate full OLT scrape for one OLT or all active OLTs."""
    olt_id = payload.olt_id if payload is not None else None
    if olt_id is not None:
        results = [await sync_service.sync_olt(olt_id, trigger_source="manual")]
    else:
        results = await sync_service.sync_all_active_olts(trigger_source="manual")
    return [SyncResultResponse(**asdict(r)) for r in results]


@router.get("/sync/logs", response_model=list[SyncLogResponse])
async def list_sync_logs(
    session: Annotated[AsyncSession, Depends(get_async_session)],
    olt_id: int | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=200),
) -> list[SyncLog]:
    """List recent OLT synchronization logs."""
    stmt = select(SyncLog).order_by(SyncLog.started_at.desc(), SyncLog.id.desc()).limit(limit)
    if olt_id is not None:
        stmt = stmt.where(SyncLog.olt_id == olt_id)
    result = await session.execute(stmt)
    return list(result.scalars().all())


@router.get("/ports", response_model=list[PonPortResponse])
async def list_pon_ports(
    session: Annotated[AsyncSession, Depends(get_async_session)],
    olt_id: int | None = Query(default=None),
) -> list[PonPort]:
    """List stored OLT PON optical ports."""
    stmt = select(PonPort).order_by(PonPort.olt_id, PonPort.card_index, PonPort.port_index)
    if olt_id is not None:
        stmt = stmt.where(PonPort.olt_id == olt_id)
    result = await session.execute(stmt)
    return list(result.scalars().all())


@router.get("/onus", response_model=list[OnuResponse])
async def list_onus(
    session: Annotated[AsyncSession, Depends(get_async_session)],
    olt_id: int | None = Query(default=None),
    pon_index: int | None = Query(default=None),
) -> list[Onu]:
    """List stored ONUs from the local database."""
    stmt = select(Onu).order_by(Onu.olt_id, Onu.card_index, Onu.pon_index, Onu.onu_num)
    if olt_id is not None:
        stmt = stmt.where(Onu.olt_id == olt_id)
    if pon_index is not None:
        stmt = stmt.where(Onu.pon_index == pon_index)
    result = await session.execute(stmt)
    return list(result.scalars().all())


@router.get("/lookup/optical", response_model=TargetOnuOpticalResponse)
async def lookup_target_onu_optical(
    lookup_service: Annotated[LookupService, Depends(get_lookup_service)],
    pppoe_user: str | None = Query(default=None, description="PPPoE username on MikroTik"),
    ppp_ip: str | None = Query(default=None, description="Active PPPoE IP address on MikroTik"),
    mac: str | None = Query(default=None, description="ONU or client MAC address"),
    olt_id: int | None = Query(default=None, description="Optional OLT ID filter"),
    force_refresh: bool = Query(default=False, description="Bypass cooldown and poll OLT live"),
) -> TargetOnuOpticalResponse:
    """Resolve PPPoE/IP/MAC to a single ONU and return only that target ONU's optical power."""
    try:
        result = await lookup_service.lookup_optical_power(
            pppoe_user=pppoe_user,
            ppp_ip=ppp_ip,
            mac=mac,
            olt_id=olt_id,
            force_refresh=force_refresh,
        )
    except LookupValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except LookupNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return TargetOnuOpticalResponse(**asdict(result))
