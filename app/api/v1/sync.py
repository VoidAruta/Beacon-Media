"""Outbox batch synchronization endpoint (/api/v1/sync/events)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.core.security import DeviceContext, get_db, require_device_context
from app.db.connection import Database
from app.schemas.tv_v1 import SyncEventsRequest, SyncEventsResponse
from app.services.sync_service import process_sync_batch

router = APIRouter(prefix="/api/v1", tags=["sync-v1"])


@router.post("/sync/events", response_model=SyncEventsResponse)
async def sync_events(
    payload: SyncEventsRequest,
    request: Request,
    ctx: DeviceContext = Depends(require_device_context),
    db: Database = Depends(get_db),
) -> SyncEventsResponse:
    settings = request.app.state.settings
    return await process_sync_batch(
        db=db,
        device_id=ctx.device_id,
        profile_id=ctx.profile_id,
        request=payload,
        half_life_days=settings.decay_half_life_days,
        dismiss_cooldown_days=settings.dismiss_cooldown_days,
    )
