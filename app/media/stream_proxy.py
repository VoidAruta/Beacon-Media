"""Lightweight HLS/MP4 & IPTV streaming proxy (64KB chunks, MS_OMX m3u8 filter, auto re-resolve)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, AsyncIterator, Callable
from urllib.parse import quote, urljoin, urlparse

import httpx
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response, StreamingResponse

from app.api.web_v1.auth import require_web_auth
from app.core.errors import ApiError
from app.core.proxy_router import ProxyRoutePolicy, resolve_source_proxy_policy
from app.core.time_utils import to_iso_utc, utc_now

logger = logging.getLogger("beacon.proxy")
router = APIRouter(tags=["proxy"])

# Per-process HMAC key binding proxy segment URLs to playlists rewritten by Beacon
_PROXY_HMAC_KEY = secrets.token_bytes(32)

# Video/audio codec families incompatible with MT5867 MS_OMX (H.264 8-bit SDR + AAC-LC 2.0)
FORBIDDEN_VIDEO_CODECS = ("hvc1", "hev1", "dvh1", "dvhe", "av01", "vp09", "vp9")
FORBIDDEN_AVC_10BIT_PREFIXES = ("avc1.6e", "avc1.7a", "avc1.f4")
FORBIDDEN_AUDIO_CODECS = ("ec-3", "ac-3", "dtsc", "dtse", "dtsx", "opus", "mlpa")

URI_ATTR_RE = re.compile(r'URI="([^"]+)"')
ATTR_PAIR_RE = re.compile(r'([A-Z0-9-]+)=("([^"]*)"|([^,]*))')
HEIGHT_FROM_PATH_RE = re.compile(r"(\d{3,4})p\.m3u8$", re.IGNORECASE)


def sign_proxy_target(scope_id: str, target_url: str) -> str:
    mac = hmac.new(
        _PROXY_HMAC_KEY,
        f"{scope_id}:{target_url}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return mac[:20]


def verify_proxy_target(scope_id: str, target_url: str, sig: str) -> bool:
    if not sig:
        return False
    expected = sign_proxy_target(scope_id, target_url)
    return hmac.compare_digest(expected, sig)


def encode_proxy_url(target_url: str) -> str:
    return base64.urlsafe_b64encode(target_url.encode("utf-8")).decode("ascii")


def decode_proxy_url(encoded: str) -> str:
    try:
        raw = base64.urlsafe_b64decode(encoded.encode("ascii"))
        return raw.decode("utf-8")
    except Exception as exc:
        raise ApiError(400, "INVALID_PROXY_TARGET", "Malformed proxy target URL") from exc


def validate_upstream_url(url: str, *, allow_private: bool = False) -> None:
    """Block non-HTTP(S) schemes and loopback/private/link-local SSRF targets."""
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise ApiError(400, "INVALID_UPSTREAM_URL", "Invalid upstream URL") from exc

    if parsed.scheme not in ("http", "https"):
        raise ApiError(403, "DISALLOWED_SCHEME", "Only http and https upstream URLs are allowed")

    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ApiError(400, "INVALID_UPSTREAM_URL", "Missing upstream host")

    if allow_private:
        return

    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise ApiError(403, "UPSTREAM_BLOCKED", "Private or loopback upstream host blocked")

    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise ApiError(403, "UPSTREAM_BLOCKED", "Private or loopback upstream IP blocked")
        return
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(
            host, parsed.port or (443 if parsed.scheme == "https" else 80)
        )
    except OSError:
        # Unresolvable host will fail cleanly on httpx request; do not leak internal errors
        return

    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise ApiError(403, "UPSTREAM_BLOCKED", "Upstream resolved to private/loopback IP")


def _parse_m3u8_attributes(attr_str: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in ATTR_PAIR_RE.finditer(attr_str):
        key = match.group(1).upper()
        val = match.group(3) if match.group(3) is not None else match.group(4)
        attrs[key] = val.strip()
    return attrs


@dataclass
class HlsVariant:
    url: str
    bandwidth: int
    width: int | None
    height: int | None
    codecs: str
    frame_rate: float | None
    video_range: str


def _is_variant_ms_omx_compatible(variant: HlsVariant) -> bool:
    """Reject 4K, HEVC, AV1, VP9, 10-bit AVC, HDR (PQ/HLG), and surround audio."""
    if variant.height is not None and variant.height > 1080:
        return False

    vr = variant.video_range.upper()
    if vr and vr not in ("SDR",):
        return False

    codecs_low = variant.codecs.lower()
    if codecs_low:
        parts = [c.strip() for c in codecs_low.split(",") if c.strip()]
        for c in parts:
            if any(c.startswith(bad) for bad in FORBIDDEN_VIDEO_CODECS):
                return False
            if any(c.startswith(bad10) for bad10 in FORBIDDEN_AVC_10BIT_PREFIXES):
                return False
            if any(c.startswith(bad_a) for bad_a in FORBIDDEN_AUDIO_CODECS):
                return False
    return True


def is_master_playlist(m3u8_text: str) -> bool:
    return "#EXT-X-STREAM-INF" in m3u8_text


def select_best_h264_variant(
    master_text: str,
    base_url: str,
    max_height: int = 1080,
) -> HlsVariant:
    """Pick ONE fixed MS_OMX-compatible H.264 8-bit SDR + AAC variant <= max_height."""
    lines = [line.strip() for line in master_text.splitlines()]
    variants: list[HlsVariant] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = _parse_m3u8_attributes(line[len("#EXT-X-STREAM-INF:") :])
            # Find next non-empty, non-comment URI line
            uri_line = None
            j = idx + 1
            while j < len(lines):
                if lines[j] and not lines[j].startswith("#"):
                    uri_line = lines[j]
                    break
                j += 1
            if uri_line:
                width: int | None = None
                height: int | None = None
                res = attrs.get("RESOLUTION", "")
                if "x" in res.lower():
                    try:
                        w_s, h_s = res.lower().split("x", 1)
                        width, height = int(w_s), int(h_s)
                    except ValueError:
                        pass
                try:
                    bw = int(attrs.get("BANDWIDTH", "0"))
                except ValueError:
                    bw = 0
                fps: float | None = None
                if "FRAME-RATE" in attrs:
                    try:
                        fps = float(attrs["FRAME-RATE"])
                    except ValueError:
                        fps = None
                variants.append(
                    HlsVariant(
                        url=urljoin(base_url, uri_line),
                        bandwidth=bw,
                        width=width,
                        height=height,
                        codecs=attrs.get("CODECS", ""),
                        frame_rate=fps,
                        video_range=attrs.get("VIDEO-RANGE", ""),
                    )
                )
            idx = j + 1
        else:
            idx += 1

    if not variants:
        raise ApiError(502, "EMPTY_MASTER_PLAYLIST", "Master playlist contains no variants", retryable=True)

    compatible = [v for v in variants if _is_variant_ms_omx_compatible(v)]
    if not compatible:
        raise ApiError(
            422,
            "UNSUPPORTED_CODEC",
            "No MS_OMX compatible H.264 8-bit SDR variant found in master playlist",
            retryable=False,
        )

    capped = [v for v in compatible if (v.height is None or v.height <= max_height)]
    has_capped = bool(capped)
    pool = list(capped) if has_capped else list(compatible)

    def _sort_key(v: HlsVariant) -> tuple[int, int, int, int]:
        # Prefer explicit avc1 + mp4a, fps <= 30.5, highest height <= max_height, highest bandwidth
        codecs_low = v.codecs.lower()
        has_avc = 1 if ("avc1" in codecs_low or not codecs_low) else 0
        ok_fps = 1 if (v.frame_rate is None or v.frame_rate <= 30.5) else 0
        h = v.height or 0
        if has_capped:
            return (has_avc, ok_fps, h, v.bandwidth)
        # If all compatible exceeded max_height, prefer lowest height closest to max_height
        return (has_avc, ok_fps, -h, -v.bandwidth)

    pool.sort(key=_sort_key, reverse=True)
    return pool[0]


def rewrite_media_playlist(
    playlist_text: str,
    base_url: str,
    seg_endpoint_path: str,
    scope_id: str,
    sign_fn: Callable[[str, str], str] = sign_proxy_target,
) -> str:
    """Rewrite segment URIs and #EXT-X-KEY / #EXT-X-MAP URI attributes to signed local proxy paths."""

    def _make_proxy_ref(raw_uri: str) -> str:
        abs_url = urljoin(base_url, raw_uri.strip())
        u_enc = quote(encode_proxy_url(abs_url), safe="")
        sig = sign_fn(scope_id, abs_url)
        return f"{seg_endpoint_path}?u={u_enc}&sig={sig}"

    out_lines: list[str] = []
    for raw_line in playlist_text.splitlines():
        line = raw_line.strip()
        if not line:
            out_lines.append("")
            continue
        if line.startswith("#"):
            if (
                line.startswith("#EXT-X-KEY:")
                or line.startswith("#EXT-X-MAP:")
                or line.startswith("#EXT-X-MEDIA:")
                or line.startswith("#EXT-X-I-FRAME-STREAM-INF:")
            ):
                rewritten = URI_ATTR_RE.sub(
                    lambda m: f'URI="{_make_proxy_ref(m.group(1))}"',
                    line,
                )
                out_lines.append(rewritten)
            else:
                out_lines.append(line)
        else:
            out_lines.append(_make_proxy_ref(line))

    return "\n".join(out_lines) + "\n"


async def _safe_fetch_text(
    http_client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    *,
    allow_private: bool,
    max_redirects: int = 3,
) -> tuple[httpx.Response, str]:
    """Fetch a text/playlist upstream with SSRF validation on every redirect hop."""
    current_url = url
    for _ in range(max_redirects + 1):
        validate_upstream_url(current_url, allow_private=allow_private)
        resp = await http_client.get(current_url, headers=headers, follow_redirects=False)
        if resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get("location")
            if not loc:
                return resp, current_url
            current_url = urljoin(current_url, loc)
            continue
        return resp, current_url
    raise ApiError(502, "TOO_MANY_REDIRECTS", "Upstream exceeded redirect limit", retryable=True)


async def _open_safe_stream(
    http_client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    *,
    allow_private: bool,
    max_redirects: int = 3,
) -> tuple[httpx.Response, str]:
    """Open a streaming upstream response without buffering body, validating every redirect."""
    current_url = url
    for _ in range(max_redirects + 1):
        validate_upstream_url(current_url, allow_private=allow_private)
        req = http_client.build_request("GET", current_url, headers=headers)
        resp = await http_client.send(req, stream=True, follow_redirects=False)
        if resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get("location")
            await resp.aclose()
            if not loc:
                raise ApiError(502, "BAD_REDIRECT", "Redirect without Location header", retryable=True)
            current_url = urljoin(current_url, loc)
            continue
        return resp, current_url
    raise ApiError(502, "TOO_MANY_REDIRECTS", "Upstream exceeded redirect limit", retryable=True)


MAX_PLAYLIST_BYTES = 2 * 1024 * 1024  # 2 MB safety cap for .m3u8 text


async def _read_bounded_playlist(resp: httpx.Response) -> str:
    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in resp.aiter_bytes(chunk_size=16384):
            total += len(chunk)
            if total > MAX_PLAYLIST_BYTES:
                raise ApiError(
                    502,
                    "PLAYLIST_TOO_LARGE",
                    "Upstream HLS playlist exceeded 2 MB limit",
                    retryable=False,
                )
            chunks.append(chunk)
    finally:
        await resp.aclose()
    return b"".join(chunks).decode("utf-8", errors="replace")


def _streaming_response_from_upstream(
    resp: httpx.Response,
    chunk_size: int = 65536,
) -> StreamingResponse:
    """Stream upstream body strictly in 64KB chunks with Range/Content-Range headers."""

    async def _body_iter() -> AsyncIterator[bytes]:
        try:
            async for chunk in resp.aiter_bytes(chunk_size=chunk_size):
                if chunk:
                    yield chunk
        finally:
            await resp.aclose()

    out_headers: dict[str, str] = {}
    for hdr in ("content-type", "content-length", "content-range", "accept-ranges", "etag"):
        val = resp.headers.get(hdr)
        if val is not None:
            out_headers[hdr] = val
    media_type = resp.headers.get("content-type") or "application/octet-stream"
    return StreamingResponse(
        _body_iter(),
        status_code=resp.status_code,
        media_type=media_type,
        headers=out_headers,
    )


def _is_hls_response(url: str, content_type: str | None) -> bool:
    ct = (content_type or "").lower()
    if "mpegurl" in ct or "x-mpegurl" in ct:
        return True
    path_low = urlparse(url).path.lower()
    return path_low.endswith(".m3u8") or path_low.endswith(".m3u")


async def _is_trusted_source_origin(
    db: Any, source_id: str | None, target_url: str
) -> bool:
    """Allow local/LAN bridge origin only when explicitly configured on that trusted source row."""
    if not source_id:
        return False
    src_row = await db.fetchone(
        "SELECT provider_key, base_url, config_json FROM sources WHERE source_id = ?",
        (source_id,),
    )
    if src_row is None:
        return False
    if str(src_row["provider_key"]) not in ("lampac_bridge", "stremio_addon"):
        return False
    try:
        target_parsed = urlparse(target_url)
    except ValueError:
        return False
    target_origin = (
        target_parsed.scheme,
        (target_parsed.hostname or "").lower(),
        target_parsed.port or (443 if target_parsed.scheme == "https" else 80),
    )

    candidate_urls: list[str] = []
    if src_row["base_url"]:
        candidate_urls.append(str(src_row["base_url"]))
    try:
        cfg = json.loads(str(src_row["config_json"] or "{}"))
        if isinstance(cfg, dict):
            for k in ("lampac_url", "manifest_url"):
                if cfg.get(k):
                    candidate_urls.append(str(cfg[k]))
    except Exception:
        pass

    for cu in candidate_urls:
        try:
            cp = urlparse(cu)
        except ValueError:
            continue
        origin = (
            cp.scheme,
            (cp.hostname or "").lower(),
            cp.port or (443 if cp.scheme == "https" else 80),
        )
        if origin == target_origin and origin[1]:
            return True
    return False


async def _re_resolve_stream_cache(
    request: Request,
    cache_row: dict[str, Any],
    requested_height: int,
) -> dict[str, Any] | None:
    """Transparently re-resolve an expired upstream stream (403/410) via its provider."""
    from app.providers.base import PlaybackContextDTO
    from app.providers.metadata_catalog import get_title_external_ids

    db = request.app.state.db
    registry = request.app.state.provider_registry
    settings = request.app.state.settings

    src_row = await db.fetchone(
        "SELECT * FROM sources WHERE source_id = ?",
        (cache_row["source_id"],),
    )
    if src_row is None:
        return None
    provider = registry.get(str(src_row["provider_key"]))
    if provider is None:
        return None

    studio = str(cache_row.get("studio_name") or "")
    preferred = [studio] if studio else []
    try:
        cfg = json.loads(str(src_row["config_json"] or "{}"))
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}

    title_row = await db.fetchone(
        "SELECT * FROM titles WHERE title_id = ?", (cache_row["title_id"],)
    )
    ep_row = await db.fetchone(
        "SELECT * FROM episodes WHERE title_id = ? AND episode_id = ?",
        (cache_row["title_id"], cache_row["episode_id"]),
    )
    ext_ids = await get_title_external_ids(db, str(cache_row["title_id"]))

    proxy_policy = await resolve_source_proxy_policy(db, src_row)
    cfg["_proxy_policy"] = proxy_policy.to_config_dict()

    try:
        if title_row is not None and ep_row is not None:
            ctx = PlaybackContextDTO(
                title_id=str(title_row["title_id"]),
                episode_id=str(ep_row["episode_id"]),
                title=str(title_row["title"]),
                original_title=title_row["original_title"],
                romaji_title=title_row["romaji_title"],
                year=int(title_row["year"] or 0),
                content_type=str(title_row["type"]),  # type: ignore[arg-type]
                content_kind=str(title_row["content_kind"]),
                season_number=int(ep_row["season_number"] or 0),
                episode_number=int(ep_row["episode_number"] or 0),
                title_source_id=str(title_row["source_id"]),
                external_id=str(title_row["external_id"]),
                external_episode_id=str(cache_row["external_episode_id"]),
                max_height=requested_height,
                preferred_voiceovers=preferred,
                external_ids=ext_ids,
                source_id=str(src_row["source_id"]),
                source_base_url=src_row["base_url"],
                source_config=cfg,
            )
            resolved = await provider.resolve_for_title(ctx)
        else:
            resolved = await provider.resolve_stream(
                external_episode_id=str(cache_row["external_episode_id"]),
                max_height=requested_height,
                preferred_voiceovers=preferred or None,
            )
    except Exception as exc:
        logger.warning("Re-resolve failed for stream %s: %s", cache_row["stream_id"], exc)
        return None

    now = utc_now()
    now_str = to_iso_utc(now)
    expires_str = to_iso_utc(now + timedelta(seconds=settings.stream_ttl_seconds))
    headers_json = json.dumps(resolved.http_headers, ensure_ascii=False)

    await db.execute(
        """
        UPDATE stream_cache
        SET upstream_url = ?,
            fallback_upstream_url = ?,
            upstream_headers_json = ?,
            resolution_height = ?,
            expires_at = ?,
            updated_at = ?
        WHERE stream_id = ?
        """,
        (
            resolved.upstream_url,
            resolved.fallback_upstream_url,
            headers_json,
            resolved.resolution_height,
            expires_str,
            now_str,
            cache_row["stream_id"],
        ),
    )
    updated = dict(cache_row)
    updated["upstream_url"] = resolved.upstream_url
    updated["fallback_upstream_url"] = resolved.fallback_upstream_url
    updated["upstream_headers_json"] = headers_json
    updated["resolution_height"] = resolved.resolution_height
    updated["expires_at"] = expires_str
    return updated


def _extract_headers(headers_json: str | None, client_range: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if headers_json:
        try:
            raw = json.loads(headers_json)
            if isinstance(raw, dict):
                headers = {str(k): str(v) for k, v in raw.items()}
        except Exception:
            pass
    if client_range:
        headers["Range"] = client_range
    return headers


async def _get_stream_http_client(
    request: Request,
    source_id: str | None,
) -> tuple[Any, ProxyRoutePolicy]:
    """Use proxy for video traffic ONLY when source.proxy_media is explicitly enabled."""
    db = request.app.state.db
    direct_client: httpx.AsyncClient = request.app.state.http_client
    proxy_manager = getattr(request.app.state, "proxy_manager", None)
    policy = await resolve_source_proxy_policy(db, source_id)
    if (
        proxy_manager is not None
        and policy.proxy_media
        and policy.proxy_url
    ):
        effective_mode = policy.proxy_mode if policy.proxy_mode in ("proxy", "auto_fallback") else "proxy"
        media_policy = ProxyRoutePolicy(
            proxy_mode=effective_mode,
            proxy_url=policy.proxy_url,
            proxy_profile_id=policy.proxy_profile_id,
            proxy_media=True,
        )
        return proxy_manager.get_routed_client(media_policy), media_policy
    return direct_client, ProxyRoutePolicy(proxy_mode="direct", proxy_media=False)


@router.get("/proxy/hls/{stream_id}/seg")
async def proxy_hls_segment(
    stream_id: str,
    request: Request,
    u: str = Query(..., min_length=4),
    sig: str = Query(..., min_length=8),
) -> StreamingResponse:
    target_url = decode_proxy_url(u)
    if not verify_proxy_target(stream_id, target_url, sig):
        raise ApiError(403, "INVALID_PROXY_SIGNATURE", "Invalid or tampered segment signature")

    db = request.app.state.db
    settings = request.app.state.settings

    cache_row = await db.fetchone(
        "SELECT * FROM stream_cache WHERE stream_id = ?",
        (stream_id,),
    )
    if cache_row is None:
        raise ApiError(404, "STREAM_NOT_FOUND", f"Stream '{stream_id}' not found")

    http_client, _media_policy = await _get_stream_http_client(request, cache_row["source_id"])

    upstream_headers = _extract_headers(
        cache_row["upstream_headers_json"],
        request.headers.get("range"),
    )
    allow_priv = settings.allow_private_upstream or await _is_trusted_source_origin(
        db, cache_row["source_id"], target_url
    )
    resp, _final_url = await _open_safe_stream(
        http_client,
        target_url,
        upstream_headers,
        allow_private=allow_priv,
    )
    if resp.status_code >= 400:
        status = resp.status_code
        await resp.aclose()
        if status in (403, 410):
            raise ApiError(
                410,
                "STREAM_EXPIRED",
                "Upstream segment expired, request refresh=true",
                retryable=True,
                retry_after_sec=2,
            )
        raise ApiError(
            502,
            "UPSTREAM_SEGMENT_ERROR",
            f"Upstream segment returned HTTP {status}",
            retryable=True,
            retry_after_sec=2,
        )

    return _streaming_response_from_upstream(resp, chunk_size=settings.proxy_chunk_size)


@router.get("/proxy/hls/{stream_id}/{path:path}")
async def proxy_hls_entry(
    stream_id: str,
    path: str,
    request: Request,
) -> Response:
    db = request.app.state.db
    settings = request.app.state.settings

    row = await db.fetchone(
        "SELECT * FROM stream_cache WHERE stream_id = ?",
        (stream_id,),
    )
    if row is None:
        raise ApiError(404, "STREAM_NOT_FOUND", f"Stream '{stream_id}' not found")
    cache = dict(row)
    http_client, _media_policy = await _get_stream_http_client(request, cache.get("source_id"))

    # Determine requested height from path (e.g. 1080p.m3u8, 720p.m3u8, 480p.m3u8)
    m = HEIGHT_FROM_PATH_RE.search(path)
    requested_height = int(m.group(1)) if m else int(cache["resolution_height"])
    use_fallback = (
        bool(cache.get("fallback_upstream_url"))
        and requested_height < int(cache["resolution_height"])
    )

    client_range = request.headers.get("range")
    seg_prefix = f"/proxy/hls/{stream_id}/seg"

    # At most 1 automatic re-resolve attempt on 403/410
    for attempt in range(2):
        target_url = (
            str(cache["fallback_upstream_url"])
            if (use_fallback and cache.get("fallback_upstream_url"))
            else str(cache["upstream_url"])
        )
        upstream_headers = _extract_headers(cache.get("upstream_headers_json"), client_range)

        # Open streaming connection first so MP4 is never buffered into RAM
        allow_priv = settings.allow_private_upstream or await _is_trusted_source_origin(
            db, cache.get("source_id"), target_url
        )
        resp, final_url = await _open_safe_stream(
            http_client,
            target_url,
            upstream_headers,
            allow_private=allow_priv,
        )
        if resp.status_code in (403, 410):
            await resp.aclose()
            if attempt == 0:
                refreshed = await _re_resolve_stream_cache(request, cache, requested_height)
                if refreshed is not None:
                    cache = refreshed
                    continue
            raise ApiError(
                410,
                "STREAM_EXPIRED",
                "Upstream HLS URL expired, request refresh=true",
                retryable=True,
                retry_after_sec=3,
            )

        if resp.status_code >= 400:
            status = resp.status_code
            await resp.aclose()
            raise ApiError(
                502,
                "UPSTREAM_ERROR",
                f"Upstream stream returned HTTP {status}",
                retryable=True,
                retry_after_sec=3,
            )

        if not _is_hls_response(final_url, resp.headers.get("content-type")):
            # Progressive MP4 or binary media -> stream strictly in 64KB chunks
            return _streaming_response_from_upstream(resp, chunk_size=settings.proxy_chunk_size)

        # Read small HLS playlist text (strict 2 MB cap)
        try:
            playlist_text = await _read_bounded_playlist(resp)
        except httpx.HTTPError as exc:
            await resp.aclose()
            raise ApiError(
                502,
                "UPSTREAM_TIMEOUT",
                f"Upstream playlist read failed: {type(exc).__name__}",
                retryable=True,
                retry_after_sec=3,
            ) from exc

        if is_master_playlist(playlist_text):
            variant = select_best_h264_variant(
                playlist_text, final_url, max_height=requested_height
            )
            allow_var_priv = settings.allow_private_upstream or await _is_trusted_source_origin(
                db, cache.get("source_id"), variant.url
            )
            try:
                media_resp, media_final_url = await _safe_fetch_text(
                    http_client,
                    variant.url,
                    _extract_headers(cache.get("upstream_headers_json")),
                    allow_private=allow_var_priv,
                )
            except httpx.HTTPError as exc:
                raise ApiError(
                    502,
                    "UPSTREAM_MEDIA_PLAYLIST_TIMEOUT",
                    f"Variant playlist fetch failed: {type(exc).__name__}",
                    retryable=True,
                    retry_after_sec=3,
                ) from exc
            if media_resp.status_code in (403, 410) and attempt == 0:
                refreshed = await _re_resolve_stream_cache(request, cache, requested_height)
                if refreshed is not None:
                    cache = refreshed
                    continue
            if media_resp.status_code >= 400:
                raise ApiError(
                    502,
                    "UPSTREAM_MEDIA_PLAYLIST_ERROR",
                    f"Variant playlist returned HTTP {media_resp.status_code}",
                    retryable=True,
                    retry_after_sec=3,
                )
            playlist_text = media_resp.text
            final_url = media_final_url

        rewritten = rewrite_media_playlist(
            playlist_text,
            final_url,
            seg_prefix,
            scope_id=stream_id,
        )
        return Response(
            content=rewritten,
            status_code=200,
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-store"},
        )

    raise ApiError(410, "STREAM_EXPIRED", "Upstream stream expired", retryable=True, retry_after_sec=3)


@router.get("/api/web/v1/stream/proxy", dependencies=[Depends(require_web_auth)])
async def web_stream_proxy(
    request: Request,
    stream_id: str = Query(..., min_length=2),
    path: str = Query(default="1080p.m3u8"),
    u: str | None = Query(default=None),
    sig: str | None = Query(default=None),
) -> Response:
    """Web stream proxy wrapper enforcing source.proxy_media routing without altering /proxy/hls/*."""
    if u is not None or sig is not None:
        if not u or not sig:
            raise ApiError(400, "INVALID_PROXY_TARGET", "Both 'u' and 'sig' are required for segment proxy")
        return await proxy_hls_segment(stream_id=stream_id, request=request, u=u, sig=sig)
    return await proxy_hls_entry(stream_id=stream_id, path=path, request=request)


@router.get("/proxy/tv/{channel_id}/seg")
async def proxy_tv_segment(
    channel_id: str,
    request: Request,
    u: str = Query(..., min_length=4),
    sig: str = Query(..., min_length=8),
) -> StreamingResponse:
    target_url = decode_proxy_url(u)
    if not verify_proxy_target(channel_id, target_url, sig):
        raise ApiError(403, "INVALID_PROXY_SIGNATURE", "Invalid or tampered TV segment signature")

    db = request.app.state.db
    settings = request.app.state.settings
    http_client: httpx.AsyncClient = request.app.state.http_client

    ch = await db.fetchone(
        "SELECT http_headers_json FROM tv_channels WHERE channel_id = ? AND enabled = 1",
        (channel_id,),
    )
    if ch is None:
        raise ApiError(404, "CHANNEL_NOT_FOUND", f"Channel '{channel_id}' not found")

    upstream_headers = _extract_headers(
        ch["http_headers_json"], request.headers.get("range")
    )
    resp, _final_url = await _open_safe_stream(
        http_client,
        target_url,
        upstream_headers,
        allow_private=settings.allow_private_upstream,
    )
    if resp.status_code >= 400:
        status = resp.status_code
        await resp.aclose()
        raise ApiError(
            502,
            "UPSTREAM_TV_ERROR",
            f"TV segment returned HTTP {status}",
            retryable=True,
            retry_after_sec=2,
        )
    return _streaming_response_from_upstream(resp, chunk_size=settings.proxy_chunk_size)


@router.get("/proxy/tv/{channel_id}/{path:path}")
async def proxy_tv_channel(
    channel_id: str,
    path: str,
    request: Request,
) -> Response:
    db = request.app.state.db
    settings = request.app.state.settings
    http_client: httpx.AsyncClient = request.app.state.http_client

    row = await db.fetchone(
        "SELECT * FROM tv_channels WHERE channel_id = ? AND enabled = 1",
        (channel_id,),
    )
    if row is None:
        raise ApiError(404, "CHANNEL_NOT_FOUND", f"Channel '{channel_id}' not found")
    ch = dict(row)

    wants_fallback = "fallback" in path.lower()
    urls_to_try: list[str] = []
    if wants_fallback:
        if ch.get("fallback_url_upstream"):
            urls_to_try.append(str(ch["fallback_url_upstream"]))
        else:
            raise ApiError(404, "FALLBACK_NOT_CONFIGURED", "Channel has no fallback stream")
    else:
        urls_to_try.append(str(ch["stream_url_upstream"]))
        if ch.get("fallback_url_upstream"):
            urls_to_try.append(str(ch["fallback_url_upstream"]))

    upstream_headers = _extract_headers(ch.get("http_headers_json"), request.headers.get("range"))
    seg_prefix = f"/proxy/tv/{channel_id}/seg"
    last_status = 502

    for target_url in urls_to_try:
        try:
            resp, final_url = await _open_safe_stream(
                http_client,
                target_url,
                upstream_headers,
                allow_private=settings.allow_private_upstream,
            )
        except httpx.HTTPError:
            last_status = 502
            continue

        if resp.status_code >= 400:
            last_status = resp.status_code
            await resp.aclose()
            continue

        if not _is_hls_response(final_url, resp.headers.get("content-type")):
            return _streaming_response_from_upstream(resp, chunk_size=settings.proxy_chunk_size)

        playlist_text = await _read_bounded_playlist(resp)

        if is_master_playlist(playlist_text):
            variant = select_best_h264_variant(playlist_text, final_url, max_height=1080)
            media_resp, media_final_url = await _safe_fetch_text(
                http_client,
                variant.url,
                _extract_headers(ch.get("http_headers_json")),
                allow_private=settings.allow_private_upstream,
            )
            if media_resp.status_code >= 400:
                last_status = media_resp.status_code
                continue
            playlist_text = media_resp.text
            final_url = media_final_url

        rewritten = rewrite_media_playlist(
            playlist_text,
            final_url,
            seg_prefix,
            scope_id=channel_id,
        )
        return Response(
            content=rewritten,
            status_code=200,
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-store"},
        )

    raise ApiError(
        502,
        "TV_UPSTREAM_UNAVAILABLE",
        f"TV channel stream unavailable (last HTTP {last_status})",
        retryable=True,
        retry_after_sec=3,
    )
