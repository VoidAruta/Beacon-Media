"""Playback stream resolution endpoint (/api/v1/playback/resolve)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.core.security import DeviceContext, get_db, require_device_context
from app.db.connection import Database
from app.schemas.tv_v1 import PlaybackResolveRequest, PlaybackResolveResponse
from app.services.catalog_sync import materialize_title_if_needed
from app.services.playback_service import resolve_playback

router = APIRouter(prefix="/api/v1", tags=["playback-v1"])


@router.post("/playback/resolve", response_model=PlaybackResolveResponse)
async def playback_resolve(
    payload: PlaybackResolveRequest,
    request: Request,
    ctx: DeviceContext = Depends(require_device_context),
    db: Database = Depends(get_db),
) -> PlaybackResolveResponse:
    mat_id = await materialize_title_if_needed(
        db,
        request.app.state.provider_registry,
        request.app.state.image_cache,
        getattr(request.app.state, "transient_catalog", None),
        payload.title_id,
    )
    effective_req = (
        payload.model_copy(update={"title_id": mat_id})
        if mat_id and mat_id != payload.title_id
        else payload
    )
    return await resolve_playback(
        db=db,
        registry=request.app.state.provider_registry,
        settings=request.app.state.settings,
        profile_id=ctx.profile_id,
        capabilities=ctx.capabilities,
        req=effective_req,
        variant_pool_cache=getattr(request.app.state, "variant_pool_cache", None),
    )
