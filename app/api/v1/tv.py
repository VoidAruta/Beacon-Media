"""Live TV channels endpoint (/api/v1/tv/channels) with ETag/304 and profile stats sorting."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from app.core.etag import etag_matches, format_etag, not_modified_response
from app.core.security import DeviceContext, get_db, require_device_context
from app.db.connection import Database
from app.schemas.tv_v1 import TvCategory, TvChannel, TvChannelsResponse

router = APIRouter(prefix="/api/v1", tags=["tv-v1"])


@router.get("/tv/channels", response_model=TvChannelsResponse)
async def get_tv_channels(
    request: Request,
    ctx: DeviceContext = Depends(require_device_context),
    db: Database = Depends(get_db),
) -> Response:
    tv_ver = int(ctx.profile.get("tv_version") or 1)
    version = f"tv-v{tv_ver}"

    if etag_matches(request, version):
        return not_modified_response(version)

    cat_rows = await db.fetchall(
        "SELECT category_id, label FROM tv_categories ORDER BY sort_order ASC, category_id ASC"
    )
    categories = [
        TvCategory(category_id=str(r["category_id"]), label=str(r["label"]))
        for r in cat_rows
    ]

    ch_rows = await db.fetchall(
        """
        SELECT
            c.*,
            COALESCE(s.total_watched_sec, 0) AS watched_sec,
            s.last_watched_at AS stats_last_watched_at
        FROM tv_channels c
        LEFT JOIN tv_channel_stats s
            ON s.channel_id = c.channel_id AND s.profile_id = ?
        WHERE c.enabled = 1
        ORDER BY
            COALESCE(s.total_watched_sec, 0) DESC,
            c.sort_order ASC,
            c.number ASC
        """,
        (ctx.profile_id,),
    )

    channels: list[TvChannel] = []
    for r in ch_rows:
        ch_id = str(r["channel_id"])
        use_proxy = bool(r["use_proxy"])
        if use_proxy:
            stream_url = f"/proxy/tv/{ch_id}/index.m3u8"
            fallback_url = (
                f"/proxy/tv/{ch_id}/fallback.m3u8"
                if r["fallback_url_upstream"]
                else None
            )
        else:
            stream_url = str(r["stream_url_upstream"])
            fallback_url = r["fallback_url_upstream"] or None

        try:
            headers = json.loads(str(r["http_headers_json"] or "{}"))
            if not isinstance(headers, dict):
                headers = {}
        except Exception:
            headers = {}

        channels.append(
            TvChannel(
                channel_id=ch_id,
                number=int(r["number"]),
                name=str(r["name"]),
                category_id=str(r["category_id"]),
                logo_url=r["logo_url"] or None,
                stream_url=stream_url,
                fallback_url=fallback_url,
                http_headers={str(k): str(v) for k, v in headers.items()},
                current_program=r["current_program"] or None,
            )
        )

    body = TvChannelsResponse(
        version=version,
        categories=categories,
        channels=channels,
    )
    return JSONResponse(
        content=body.model_dump(mode="json"),
        headers={
            "ETag": format_etag(version),
            "Cache-Control": "private, must-revalidate",
        },
    )
