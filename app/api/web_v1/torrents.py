"""Torrent search, TorrServer playback & optional FFmpeg audio remux Web API routes."""
from __future__ import annotations

import asyncio
import logging
import shutil
from typing import Any, AsyncIterator
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.api.web_v1.auth import require_web_auth
from app.core.errors import ApiError
from app.providers.torrents.models import extract_info_hash
from app.services.catalog_sync import materialize_title_if_needed
from app.services.torrserver import (
    TorrentResolverService,
    TorrServerClient,
    build_external_player_links,
    get_torrserver_config,
    mask_torrserver_config,
    save_torrserver_config,
)

logger = logging.getLogger("beacon.web.torrents")

router = APIRouter(
    prefix="/api/web/v1",
    tags=["web-torrents"],
    dependencies=[Depends(require_web_auth)],
)


class TorrServerSettingsRequest(BaseModel):
    enabled: bool = True
    url: str = Field(default="", max_length=320)
    username: str = Field(default="", max_length=120)
    password: str | None = Field(default=None, max_length=200)
    max_torrents: int = Field(default=10, ge=1, le=200)
    auto_cleanup: bool = True
    prefer_remux_for_mkv: bool = False


class TorrServerTestRequest(BaseModel):
    url: str | None = Field(default=None, max_length=320)
    username: str | None = Field(default=None, max_length=120)
    password: str | None = Field(default=None, max_length=200)


class TorrentResolveRequest(BaseModel):
    link: str = Field(min_length=6, max_length=2500)
    title_id: str | None = Field(default=None, max_length=64)
    title: str | None = Field(default=None, max_length=240)
    poster: str | None = Field(default=None, max_length=600)
    season: int | None = Field(default=None, ge=0, le=99)
    episode: int | None = Field(default=None, ge=0, le=5000)
    file_idx: int | None = Field(default=None, ge=0, le=5000)
    selected_file_id: int | None = Field(default=None, ge=1, le=5000)


@router.get("/torrents/settings")
async def get_torrents_engine_settings(request: Request) -> dict[str, Any]:
    db = request.app.state.db
    cfg = await get_torrserver_config(db)
    return mask_torrserver_config(cfg)


@router.put("/torrents/settings")
async def put_torrents_engine_settings(
    body: TorrServerSettingsRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    payload = body.model_dump(exclude_none=True)
    saved = await save_torrserver_config(db, payload)
    return mask_torrserver_config(saved)


@router.post("/torrents/torrserver/test")
async def test_torrserver_connection(
    request: Request,
    body: TorrServerTestRequest | None = None,
) -> dict[str, Any]:
    db = request.app.state.db
    saved = await get_torrserver_config(db)
    url = (body.url.strip() if body and body.url else str(saved.get("url") or "")).strip()
    if not url:
        return {"ok": False, "ping_ms": None, "message": "Укажите URL TorrServer"}
    username = body.username if (body and body.username is not None) else str(saved.get("username") or "")
    raw_pw = body.password if (body and body.password is not None) else str(saved.get("password") or "")
    if raw_pw == "***MASKED***":
        raw_pw = str(saved.get("password") or "")

    ts = TorrServerClient(
        url,
        username=username,
        password=raw_pw,
        http_client=getattr(request.app.state, "http_client", None),
    )
    return await ts.ping_echo()


@router.get("/cinema/titles/{title_id}/torrents")
async def search_title_torrents(
    title_id: str,
    request: Request,
    season: int | None = Query(default=None, ge=0, le=99),
    episode: int | None = Query(default=None, ge=0, le=5000),
    q: str | None = Query(default=None, max_length=160),
    raw_only: bool = Query(default=False),
    limit: int = Query(default=60, ge=1, le=120),
) -> dict[str, Any]:
    """Search Torznab, JacRed, Torrent/Nyaa RSS and Stremio infoHash sources for a title."""
    db = request.app.state.db
    registry = request.app.state.provider_registry
    resolved_tid = await materialize_title_if_needed(
        db,
        registry,
        request.app.state.image_cache,
        getattr(request.app.state, "transient_catalog", None),
        title_id,
    )
    tid = resolved_tid or title_id
    title_row = await db.fetchone("SELECT * FROM titles WHERE title_id = ?", (tid,))
    if title_row is None:
        raise ApiError(404, "TITLE_NOT_FOUND", f"Тайтл '{title_id}' не найден")

    return await TorrentResolverService.search_for_title(
        db,
        registry,
        title_row=dict(title_row),
        season=season,
        episode=episode,
        custom_query=q,
        raw_only=raw_only,
        limit=limit,
    )


@router.post("/torrents/resolve")
async def resolve_torrent_playback(
    body: TorrentResolveRequest,
    request: Request,
) -> dict[str, Any]:
    """Add magnet/infoHash to TorrServer, pick episode file, cleanup old torrents, and return stream URLs."""
    db = request.app.state.db
    ts_cfg = await get_torrserver_config(db)
    ts_url = str(ts_cfg.get("url") or "").strip()
    if not ts_url:
        raise ApiError(
            400,
            "TORRSERVER_NOT_CONFIGURED",
            "TorrServer не настроен. Укажите адрес TorrServer в Настройках → Торрент-движок.",
        )

    client = TorrServerClient(
        ts_url,
        username=str(ts_cfg.get("username") or ""),
        password=str(ts_cfg.get("password") or ""),
        http_client=getattr(request.app.state, "http_client", None),
    )

    added = await client.add_torrent(
        body.link,
        title=body.title,
        poster=body.poster,
        save_to_db=True,
    )
    ih = (
        extract_info_hash(str(added.get("hash") or ""))
        or extract_info_hash(body.link)
        or str(added.get("hash") or "").strip().lower()
    )
    if not ih:
        raise ApiError(502, "TORRSERVER_NO_HASH", "TorrServer не вернул infoHash раздачи")

    files = TorrServerClient.parse_file_stats(added)
    if not files:
        # Poll briefly while TorrServer fetches torrent metadata
        for _ in range(3):
            await asyncio.sleep(0.5)
            info = await client.get_torrent_info(ih)
            files = TorrServerClient.parse_file_stats(info)
            if files:
                break

    if body.selected_file_id is not None:
        picked = next((f for f in files if f.id == body.selected_file_id), None)
        if picked is None:
            picked = TorrServerClient.pick_episode_file(
                files,
                season=body.season,
                episode=body.episode,
                preferred_file_idx=body.file_idx,
            )
    else:
        picked = TorrServerClient.pick_episode_file(
            files,
            season=body.season,
            episode=body.episode,
            preferred_file_idx=body.file_idx,
        )

    file_index = picked.id if picked is not None else max(1, (body.file_idx or 0) + 1)
    file_name = picked.name if picked is not None else (body.title or f"{ih}.mkv")

    if bool(ts_cfg.get("auto_cleanup", True)):
        await client.cleanup_old_torrents(
            int(ts_cfg.get("max_torrents") or 10),
            keep_hash=ih,
        )

    direct_url = client.build_stream_url(ih, file_index=file_index, play=True)
    has_auth = bool(str(ts_cfg.get("username") or "").strip() or str(ts_cfg.get("password") or "").strip())
    proxy_url = f"/api/web/v1/torrents/stream?hash={quote(ih)}&index={file_index}"
    ffmpeg_ok = bool(shutil.which("ffmpeg"))
    remux_url = f"/api/web/v1/torrents/remux?hash={quote(ih)}&index={file_index}" if ffmpeg_ok else None

    is_mkv = file_name.lower().endswith((".mkv", ".avi", ".ts", ".m2ts"))
    # Prefer authenticated Beacon stream wrapper when Basic Auth is set or browser plays MKV remux
    player_url = proxy_url if has_auth else direct_url
    if is_mkv and ffmpeg_ok and bool(ts_cfg.get("prefer_remux_for_mkv", False)):
        player_url = remux_url or player_url

    ext_links = build_external_player_links(direct_url, title=file_name)
    return {
        "ok": True,
        "info_hash": ih,
        "selected_file_id": file_index,
        "selected_file": picked.to_dict() if picked else None,
        "files": [f.to_dict() for f in files if f.is_video] or [f.to_dict() for f in files],
        "stream_url": player_url,
        "torrserver_url": direct_url,
        "proxy_stream_url": proxy_url,
        "remux_url": remux_url,
        "ffmpeg_available": ffmpeg_ok,
        "is_mkv": is_mkv,
        "external_links": ext_links,
    }


@router.get("/torrents/stream")
async def proxy_torrserver_stream(
    request: Request,
    hash: str = Query(..., min_length=8, max_length=128),
    index: int = Query(default=1, ge=1, le=5000),
) -> StreamingResponse:
    """Stream TorrServer file through Beacon with Basic Auth & HTTP Range forwarding."""
    ih = extract_info_hash(hash) or hash.strip()
    db = request.app.state.db
    ts_cfg = await get_torrserver_config(db)
    ts_url = str(ts_cfg.get("url") or "").strip()
    if not ts_url:
        raise ApiError(400, "TORRSERVER_NOT_CONFIGURED", "TorrServer не настроен")

    client_helper = TorrServerClient(
        ts_url,
        username=str(ts_cfg.get("username") or ""),
        password=str(ts_cfg.get("password") or ""),
    )
    target = client_helper.build_stream_url(ih, file_index=index, play=True)
    fwd_headers: dict[str, str] = {}
    if request.headers.get("range"):
        fwd_headers["Range"] = str(request.headers["range"])

    hc = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0, read=None), follow_redirects=True, trust_env=False)
    req = hc.build_request("GET", target, headers=fwd_headers)
    upstream = await hc.send(req, stream=True, auth=client_helper._auth())
    if upstream.status_code >= 400:
        st = upstream.status_code
        await upstream.aclose()
        await hc.aclose()
        raise ApiError(502, "TORRSERVER_STREAM_ERROR", f"TorrServer вернул HTTP {st}")

    resp_headers: dict[str, str] = {}
    for h in ("content-length", "content-range", "accept-ranges"):
        if h in upstream.headers:
            resp_headers[h] = upstream.headers[h]
    ctype = upstream.headers.get("content-type") or "video/mp4"

    async def _iter() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream.aiter_bytes(65536):
                if await request.is_disconnected():
                    break
                yield chunk
        finally:
            await upstream.aclose()
            await hc.aclose()

    return StreamingResponse(_iter(), status_code=upstream.status_code, media_type=ctype, headers=resp_headers)


@router.get("/torrents/remux")
async def remux_torrserver_audio_aac(
    request: Request,
    hash: str = Query(..., min_length=8, max_length=128),
    index: int = Query(default=1, ge=1, le=5000),
) -> StreamingResponse:
    """On-the-fly FFmpeg remux (copy video, transcode audio AC3/DTS/Opus -> stereo AAC) for browser playback."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise ApiError(501, "FFMPEG_NOT_AVAILABLE", "FFmpeg не установлен в системе")

    ih = extract_info_hash(hash) or hash.strip()
    db = request.app.state.db
    ts_cfg = await get_torrserver_config(db)
    ts_url = str(ts_cfg.get("url") or "").strip()
    if not ts_url:
        raise ApiError(400, "TORRSERVER_NOT_CONFIGURED", "TorrServer не настроен")

    client_helper = TorrServerClient(
        ts_url,
        username=str(ts_cfg.get("username") or ""),
        password=str(ts_cfg.get("password") or ""),
    )
    src_url = client_helper.build_stream_url(ih, file_index=index, play=True)
    # Only embed Basic Auth for local ffmpeg input if configured (never returned to browser)
    if client_helper.username or client_helper.password:
        from urllib.parse import urlparse, urlunparse

        p = urlparse(src_url)
        creds = f"{quote(client_helper.username, safe='')}:{quote(client_helper.password, safe='')}@"
        src_url = urlunparse((p.scheme, f"{creds}{p.netloc}", p.path, p.params, p.query, p.fragment))

    proc = await asyncio.create_subprocess_exec(
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        src_url,
        "-map",
        "0:v:0?",
        "-map",
        "0:a:0?",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-ac",
        "2",
        "-b:a",
        "192k",
        "-movflags",
        "frag_keyframe+empty_moov+default_base_moof",
        "-f",
        "mp4",
        "pipe:1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    async def _stream_ffmpeg() -> AsyncIterator[bytes]:
        try:
            assert proc.stdout is not None
            while True:
                if await request.is_disconnected():
                    break
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    proc.kill()

    return StreamingResponse(
        _stream_ffmpeg(),
        media_type="video/mp4",
        headers={"Cache-Control": "no-store"},
    )
