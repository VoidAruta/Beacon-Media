"""Compact catalog (/api/v1/catalog/*) and Cyrillic/Latin search (/api/v1/search)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse

from app.core.errors import ApiError
from app.core.etag import etag_matches, format_etag, not_modified_response
from app.core.security import DeviceContext, get_db, require_device_context
from app.db.connection import Database
from app.schemas.tv_v1 import (
    CatalogConfigResponse,
    CatalogItemsResponse,
    SearchResponse,
    TitleCard,
)
from app.services.catalog_sync import federated_search_titles
from app.services.recommender import (
    build_catalog_config,
    get_allowed_kinds,
    query_catalog_items,
    search_titles,
)

router = APIRouter(prefix="/api/v1", tags=["catalog-v1"])


@router.get("/catalog/config", response_model=CatalogConfigResponse)
async def get_catalog_config(
    request: Request,
    ctx: DeviceContext = Depends(require_device_context),
    db: Database = Depends(get_db),
) -> Response:
    settings = request.app.state.settings
    version, tabs, toggles = await build_catalog_config(
        db, ctx.profile, half_life_days=settings.decay_half_life_days
    )
    if etag_matches(request, version):
        return not_modified_response(version)

    body = CatalogConfigResponse(version=version, tabs=tabs, toggles=toggles)
    return JSONResponse(
        content=body.model_dump(mode="json"),
        headers={
            "ETag": format_etag(version),
            "Cache-Control": "private, must-revalidate",
        },
    )


@router.get("/catalog/items", response_model=CatalogItemsResponse)
async def get_catalog_items(
    request: Request,
    tab_id: str = Query(..., min_length=1),
    completed_only: bool = Query(default=False),
    fresh: bool = Query(default=False),
    high_rating: bool = Query(default=False),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=24, ge=20, le=30),
    ctx: DeviceContext = Depends(require_device_context),
    db: Database = Depends(get_db),
) -> CatalogItemsResponse:
    settings = request.app.state.settings
    items, next_cursor, has_more, total = await query_catalog_items(
        db,
        ctx.profile,
        tab_id=tab_id,
        completed_only=completed_only,
        fresh=fresh,
        high_rating=high_rating,
        cursor=cursor,
        limit=limit,
        half_life_days=settings.decay_half_life_days,
    )
    return CatalogItemsResponse(
        tab_id=tab_id,
        items=items,
        next_cursor=next_cursor,
        has_more=has_more,
        total_estimated=total,
    )


@router.get("/search", response_model=SearchResponse)
async def search_catalog(
    request: Request,
    q: str = Query(...),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=24, ge=10, le=30),
    ctx: DeviceContext = Depends(require_device_context),
    db: Database = Depends(get_db),
) -> SearchResponse:
    cleaned = q.strip()
    if len(cleaned) < 2:
        raise ApiError(
            status_code=400,
            code="QUERY_TOO_SHORT",
            message="Search query 'q' must be at least 2 characters long",
            retryable=False,
        )

    registry = getattr(request.app.state, "provider_registry", None)
    transient_store = getattr(request.app.state, "transient_catalog", None)
    settings = getattr(request.app.state, "settings", None)

    if registry is not None:
        allow_network = (not getattr(settings, "seed_demo_on_startup", False)) or bool(
            getattr(request.app.state, "has_injected_http_client", False)
        )
        fed = await federated_search_titles(
            db,
            registry,
            transient_store,
            query=cleaned,
            profile_id=ctx.profile_id,
            content_kinds=get_allowed_kinds(ctx.profile),
            limit=limit + 24,
            per_provider_limit=12,
            timeout_sec=getattr(settings, "federated_search_timeout_sec", 3.8),
            allow_network_providers=allow_network,
        )
        raw_items = fed["items"]
        offset = int(cursor or 0) if (cursor and str(cursor).isdigit()) else 0
        # Normalize base64 cursor compatibility if search_titles cursor used
        if cursor and not str(cursor).isdigit():
            from app.core.cursor import decode_cursor
            offset = decode_cursor(cursor)
        total = len(raw_items)
        page = raw_items[offset : offset + limit]
        has_more = (offset + limit) < total
        from app.core.cursor import encode_cursor
        next_cursor = encode_cursor(offset + limit) if has_more else None
        cards = [
            TitleCard(
                title_id=str(c["title_id"]),
                type=str(c["type"]),  # type: ignore[arg-type]
                title=str(c["title"]),
                year=int(c["year"]),
                duration_minutes=int(c["duration_minutes"]),
                seasons_count=int(c["seasons_count"]) if str(c["type"]) == "SERIES" else None,
                poster_url=c.get("poster_url"),
                short_tagline=str(c.get("short_tagline") or ""),
                badge_type="NONE",
                badge_text=None,
            )
            for c in page
        ]
        return SearchResponse(
            query=cleaned,
            items=cards,
            next_cursor=next_cursor,
            has_more=has_more,
            total_estimated=total,
        )

    items, next_cursor, has_more, total = await search_titles(
        db,
        ctx.profile,
        query=cleaned,
        cursor=cursor,
        limit=limit,
    )
    return SearchResponse(
        query=cleaned,
        items=items,
        next_cursor=next_cursor,
        has_more=has_more,
        total_estimated=total,
    )
