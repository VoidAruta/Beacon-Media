"""Web API endpoints for manual episode caching settings, queue & HTTP Range streaming."""
from __future__ import annotations

import asyncio
import mimetypes
import os
from pathlib import Path
import re
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.api.web_v1.auth import is_media_request_authorized, require_web_auth
from app.core.errors import ApiError
from app.media.offline_cache import OfflineCacheService, check_cache_dir_writable
from app.services.catalog_sync import materialize_title_if_needed

router = APIRouter(prefix="/api/web/v1", tags=["web-cache"])

RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


class CacheSettingsPatchRequest(BaseModel):
    media_cache_dir: str | None = Field(default=None, min_length=1, max_length=512)
    min_free_gb: float | None = Field(default=None, ge=0.1, le=500.0)
    min_free_bytes: int | None = Field(default=None, ge=104857600)
    auto_cleanup_24h: bool | None = None


class CacheDirCheckRequest(BaseModel):
    media_cache_dir: str = Field(min_length=1, max_length=512)


class CacheEpisodeRequest(BaseModel):
    title_id: str = Field(min_length=1, max_length=64)
    episode_id: str = Field(min_length=1, max_length=96)
    voiceover: str | None = None
    profile_id: str = "prof_main_web"


class CacheSeasonRequest(BaseModel):
    title_id: str = Field(min_length=1, max_length=64)
    season_number: int = Field(ge=0, le=999)
    voiceover: str | None = None
    profile_id: str = "prof_main_web"


def _require_offline_cache(request: Request) -> OfflineCacheService:
    svc = getattr(request.app.state, "offline_cache", None)
    if svc is None:
        raise ApiError(503, "CACHE_SERVICE_UNAVAILABLE", "Сервис кэширования не инициализирован")
    return svc


@router.get("/cache/settings", dependencies=[Depends(require_web_auth)])
async def get_cache_settings(request: Request) -> dict[str, Any]:
    svc = _require_offline_cache(request)
    return await svc.get_settings()


@router.put("/cache/settings", dependencies=[Depends(require_web_auth)])
async def put_cache_settings(
    body: CacheSettingsPatchRequest, request: Request
) -> dict[str, Any]:
    svc = _require_offline_cache(request)
    return await svc.update_settings(
        media_cache_dir=body.media_cache_dir,
        min_free_gb=body.min_free_gb,
        min_free_bytes=body.min_free_bytes,
        auto_cleanup_24h=body.auto_cleanup_24h,
    )


@router.post("/cache/settings/check", dependencies=[Depends(require_web_auth)])
async def check_cache_settings_dir(body: CacheDirCheckRequest) -> dict[str, Any]:
    return check_cache_dir_writable(body.media_cache_dir)


@router.post("/cache/scan", dependencies=[Depends(require_web_auth)])
async def scan_cache_directory_route(request: Request) -> dict[str, Any]:
    svc = _require_offline_cache(request)
    return await svc.scan_cache_directory()


@router.get("/cache/status", dependencies=[Depends(require_web_auth)])
async def get_cache_status(
    request: Request,
    title_id: str | None = Query(default=None),
) -> dict[str, Any]:
    db = request.app.state.db
    if title_id:
        rows = await db.fetchall(
            """
            SELECT ce.*, t.title AS title_name
            FROM cached_episodes ce
            LEFT JOIN titles t ON t.title_id = ce.title_id
            WHERE ce.title_id = ?
            ORDER BY ce.season_number ASC, ce.episode_number ASC
            """,
            (title_id,),
        )
    else:
        rows = await db.fetchall(
            """
            SELECT ce.*, t.title AS title_name
            FROM cached_episodes ce
            LEFT JOIN titles t ON t.title_id = ce.title_id
            ORDER BY CASE ce.status
                WHEN 'DOWNLOADING' THEN 0
                WHEN 'QUEUED' THEN 1
                WHEN 'ERROR' THEN 2
                ELSE 3 END, ce.updated_at DESC
            LIMIT 200
            """
        )

    items = []
    for raw in rows:
        r = dict(raw)
        sz = int(r.get("size_bytes") or 0)
        tot = int(r.get("total_bytes") or 0)
        pct = 100 if r["status"] == "READY" else (min(99, int((sz * 100) / tot)) if tot > 0 else 0)
        r["progress_percent"] = pct
        items.append(r)
    return {"items": items}


@router.post("/cache/episodes", dependencies=[Depends(require_web_auth)])
async def queue_episode_cache(
    body: CacheEpisodeRequest, request: Request
) -> dict[str, Any]:
    db = request.app.state.db
    svc = _require_offline_cache(request)
    mat_id = await materialize_title_if_needed(
        db,
        request.app.state.provider_registry,
        request.app.state.image_cache,
        getattr(request.app.state, "transient_catalog", None),
        body.title_id,
    )
    resolved_tid = mat_id or body.title_id
    item = await svc.enqueue_episode(
        resolved_tid,
        body.episode_id,
        profile_id=body.profile_id,
        voiceover=body.voiceover,
    )
    return {"queued": True, "item": item}


@router.post("/cache/season", dependencies=[Depends(require_web_auth)])
async def queue_season_cache(
    body: CacheSeasonRequest, request: Request
) -> dict[str, Any]:
    db = request.app.state.db
    svc = _require_offline_cache(request)
    mat_id = await materialize_title_if_needed(
        db,
        request.app.state.provider_registry,
        request.app.state.image_cache,
        getattr(request.app.state, "transient_catalog", None),
        body.title_id,
    )
    resolved_tid = mat_id or body.title_id
    items = await svc.enqueue_season(
        resolved_tid,
        body.season_number,
        profile_id=body.profile_id,
        voiceover=body.voiceover,
    )
    return {"queued_count": len(items), "items": items}


@router.delete("/cache/episodes/{episode_id}", dependencies=[Depends(require_web_auth)])
async def delete_cached_episode_route(
    episode_id: str, request: Request
) -> dict[str, Any]:
    svc = _require_offline_cache(request)
    deleted = await svc.delete_episode(episode_id)
    if not deleted:
        raise ApiError(404, "CACHE_ENTRY_NOT_FOUND", f"Кэш серии '{episode_id}' не найден")
    return {"deleted": True, "episode_id": episode_id}


def _guess_video_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".mp4":
        return "video/mp4"
    if ext == ".mkv":
        return "video/x-matroska"
    if ext == ".ts":
        return "video/mp2t"
    guessed, _enc = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


async def _iter_file_range(
    file_path: Path, start: int, length: int, chunk_size: int = 65536
) -> AsyncIterator[bytes]:
    remaining = length

    def _read_next(fp: Any, count: int) -> bytes:
        return fp.read(count)

    with open(file_path, "rb") as fp:
        fp.seek(start)
        while remaining > 0:
            to_read = min(chunk_size, remaining)
            chunk = await asyncio.to_thread(_read_next, fp, to_read)
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


@router.get("/cached-media/{episode_id}")
async def stream_cached_media(episode_id: str, request: Request) -> Response:
    if not await is_media_request_authorized(request):
        raise ApiError(401, "WEB_AUTH_REQUIRED", "Требуется авторизация для доступа к медиафайлу")

    db = request.app.state.db
    row = await db.fetchone(
        "SELECT file_path, status FROM cached_episodes WHERE episode_id = ?",
        (episode_id,),
    )
    if row is None or str(row["status"]) != "READY":
        raise ApiError(404, "CACHED_MEDIA_NOT_FOUND", "Локально кэшированный файл серии не найден")

    file_path = Path(str(row["file_path"]))
    if not file_path.is_file():
        raise ApiError(404, "CACHED_MEDIA_MISSING_ON_DISK", "Файл кэша отсутствует на диске")

    file_size = file_path.stat().st_size
    media_type = _guess_video_mime(file_path)
    range_hdr = (request.headers.get("range") or "").strip()

    if range_hdr:
        m = RANGE_RE.match(range_hdr)
        if not m:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}"},
            )
        start_s, end_s = m.group(1), m.group(2)
        if not start_s and not end_s:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}"},
            )
        if start_s and end_s:
            start = int(start_s)
            end = min(int(end_s), file_size - 1)
        elif start_s:
            start = int(start_s)
            end = file_size - 1
        else:
            suffix_len = int(end_s)
            start = max(0, file_size - suffix_len)
            end = file_size - 1

        if file_size == 0 or start < 0 or start >= file_size or end < start:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}"},
            )

        content_len = (end - start) + 1
        return StreamingResponse(
            _iter_file_range(file_path, start, content_len),
            status_code=206,
            media_type=media_type,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Content-Length": str(content_len),
                "Cache-Control": "no-store",
            },
        )

    return StreamingResponse(
        _iter_file_range(file_path, 0, file_size),
        status_code=200,
        media_type=media_type,
        headers={
            "Accept-Ranges": "bytes",
            "Content-Length": str(file_size),
            "Cache-Control": "no-store",
        },
    )
