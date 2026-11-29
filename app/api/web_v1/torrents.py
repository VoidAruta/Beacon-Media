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
    get_torrserver_config,
    mask_torrserver_config,
    resolve_torrent_with_torrserver,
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
    vcache = getattr(request.app.state, "variant_pool_cache", None)
    if vcache is not None:
        vcache.clear()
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
    """Add magnet/infoHash to TorrServer, pick episode file, probe duration & return stream URLs."""
    return await resolve_torrent_with_torrserver(
        request.app.state.db,
        link=body.link,
        title=body.title,
        poster=body.poster,
        season=body.season,
        episode=body.episode,
        file_idx=body.file_idx,
        selected_file_id=body.selected_file_id,
        http_client=getattr(request.app.state, "http_client", None),
        probe_duration=True,
    )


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

    stream_timeout = httpx.Timeout(20.0, connect=5.0, read=None)
    shared_hc = getattr(request.app.state, "http_client", None)
    owns_hc = shared_hc is None
    hc = shared_hc or httpx.AsyncClient(
        timeout=stream_timeout,
        follow_redirects=True,
        trust_env=False,
    )

    async def _send_once(extra_headers: dict[str, str] | None = None) -> httpx.Response:
        hdrs = dict(fwd_headers)
        if extra_headers:
            hdrs.update(extra_headers)
        req = hc.build_request("GET", target, headers=hdrs, timeout=stream_timeout)
        return await hc.send(req, stream=True, auth=client_helper._auth())

    try:
        try:
            upstream = await _send_once()
        except (httpx.RemoteProtocolError, httpx.TransportError) as first_exc:
            logger.warning(
                "TorrServer stream connection dropped for %s/%s (%s); retrying once with fresh connection",
                ih,
                index,
                first_exc,
            )
            await asyncio.sleep(0.3)
            try:
                upstream = await _send_once({"Connection": "close"})
            except (httpx.RemoteProtocolError, httpx.TransportError) as retry_exc:
                logger.warning(
                    "TorrServer stream retry failed for %s/%s: %s",
                    ih,
                    index,
                    retry_exc,
                )
                raise ApiError(
                    502,
                    "TORRSERVER_DISCONNECTED",
                    f"Соединение с TorrServer оборвалось: {retry_exc}",
                ) from retry_exc
    except Exception:
        if owns_hc:
            await hc.aclose()
        raise

    if upstream.status_code >= 400:
        st = upstream.status_code
        await upstream.aclose()
        if owns_hc:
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
        except (httpx.RemoteProtocolError, httpx.TransportError) as stream_exc:
            logger.warning("TorrServer mid-stream disconnect for %s/%s: %s", ih, index, stream_exc)
        finally:
            await upstream.aclose()
            if owns_hc:
                await hc.aclose()

    return StreamingResponse(_iter(), status_code=upstream.status_code, media_type=ctype, headers=resp_headers)


@router.get("/torrents/remux")
async def remux_torrserver_audio_aac(
    request: Request,
    hash: str = Query(..., min_length=8, max_length=128),
    index: int = Query(default=1, ge=1, le=5000),
    start: float = Query(default=0.0, ge=0.0, le=86400.0),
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

    ffmpeg_args: list[str] = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-fflags",
        "+genpts+discardcorrupt",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_on_network_error",
        "1",
        "-reconnect_delay_max",
        "5",
        "-rw_timeout",
        "20000000",
    ]
    if start > 0.5:
        ffmpeg_args.extend(["-ss", f"{start:.3f}"])
    ffmpeg_args.extend(
        [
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
            "-threads",
            "2",
            "-ac",
            "2",
            "-b:a",
            "192k",
            "-movflags",
            "frag_keyframe+empty_moov+default_base_moof",
            "-f",
            "mp4",
            "pipe:1",
        ]
    )

    proc = await asyncio.create_subprocess_exec(
        *ffmpeg_args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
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
            if proc.returncode not in (None, 0, -15) and proc.stderr is not None:
                try:
                    err_bytes = await proc.stderr.read(1024)
                    if err_bytes:
                        logger.warning(
                            "FFmpeg remux exited with rc=%s for %s/%s: %s",
                            proc.returncode,
                            ih,
                            index,
                            err_bytes.decode("utf-8", errors="replace").strip(),
                        )
                except Exception:
                    pass

    return StreamingResponse(
        _stream_ffmpeg(),
        media_type="video/mp4",
        headers={"Cache-Control": "no-store"},
    )
