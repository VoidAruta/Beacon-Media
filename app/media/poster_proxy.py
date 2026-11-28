"""Disk LRU poster cache & proxy (/api/web/v1/media/poster) with TMDB w342 thumbnails & proxy fallback."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response

from app.api.web_v1.auth import require_web_auth
from app.core.errors import ApiError
from app.core.proxy_router import ProxyRoutePolicy, resolve_default_proxy_url
from app.media.stream_proxy import validate_upstream_url

logger = logging.getLogger("beacon.poster_proxy")

router = APIRouter(
    prefix="/api/web/v1/media",
    tags=["web-media"],
    dependencies=[Depends(require_web_auth)],
)

MAX_POSTER_BYTES = 5 * 1024 * 1024  # 5 MB safety cap
POSTER_CACHE_CONTROL = "public, max-age=604800"
ALLOWED_TMDB_SIZES = {"w185", "w342", "w500", "w780", "original"}
_TMDB_SIZE_RE = re.compile(
    r"^(https?://image\.tmdb\.org/t/p/)(?:original|w\d+)(/.+)$",
    re.IGNORECASE,
)
_SHIKIMORI_ONE_RE = re.compile(
    r"^(https?://(?:[^/]+\.)?)shikimori\.one(?=(?::\d+)?(?:/|$))",
    re.IGNORECASE,
)

_EXT_BY_CONTENT_TYPE = {
    "image/webp": ".webp",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/avif": ".avif",
    "image/gif": ".gif",
}
_CONTENT_TYPE_BY_EXT = {
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".avif": "image/avif",
    ".gif": "image/gif",
}


def optimize_poster_url(url: str, size: str = "w342") -> str:
    """Rewrite legacy shikimori.one domain to shikimori.io and TMDB high-res posters to w342."""
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    cleaned = _SHIKIMORI_ONE_RE.sub(r"\1shikimori.io", cleaned)
    chosen = size.strip().lower() if size else "w342"
    if chosen not in ALLOWED_TMDB_SIZES:
        chosen = "w342"
    if chosen == "original":
        return cleaned
    m = _TMDB_SIZE_RE.match(cleaned)
    if m:
        return f"{m.group(1)}{chosen}{m.group(2)}"
    return cleaned


def _cache_key_for_url(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _find_cached_file(cache_dir: Path, key: str) -> Path | None:
    root = cache_dir.resolve()
    for ext in (".webp", ".jpg", ".png", ".avif", ".gif", ".img"):
        cand = (root / f"{key}{ext}").resolve()
        if str(cand).startswith(str(root) + os.sep) and cand.is_file():
            return cand
    return None


def _touch_file_mtime(path: Path, min_interval_sec: float = 3600.0) -> None:
    """Update file mtime for LRU tracking at most once per hour to avoid ARM64 flash wear."""
    try:
        st = path.stat()
        now = time.time()
        if (now - st.st_mtime) >= min_interval_sec:
            os.utime(path, (now, now))
    except OSError:
        pass


def enforce_poster_lru_quota(cache_dir: Path, max_bytes: int) -> int:
    """Evict least-recently-used poster files when total directory size exceeds max_bytes."""
    if max_bytes <= 0 or not cache_dir.is_dir():
        return 0
    root = cache_dir.resolve()
    entries: list[tuple[float, int, Path]] = []
    total = 0
    try:
        for entry in os.scandir(root):
            if not entry.is_file() or entry.name.endswith(".tmp"):
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            p = Path(entry.path).resolve()
            if not str(p).startswith(str(root) + os.sep):
                continue
            entries.append((st.st_mtime, st.st_size, p))
            total += st.st_size
    except OSError:
        return 0

    if total <= max_bytes:
        return 0

    # Oldest mtime first
    entries.sort(key=lambda item: item[0])
    evicted = 0
    for _mtime, sz, p in entries:
        if total <= max_bytes:
            break
        try:
            p.unlink(missing_ok=True)
            total -= sz
            evicted += 1
        except OSError:
            continue
    return evicted


async def _fetch_poster_bytes(
    client: Any,
    url: str,
    *,
    allow_private: bool,
    max_redirects: int = 3,
) -> tuple[bytes, str]:
    """Fetch remote image with SSRF checks on every redirect hop and strict 5 MB limit."""
    current = _SHIKIMORI_ONE_RE.sub(r"\1shikimori.io", url)
    for _ in range(max_redirects + 1):
        validate_upstream_url(current, allow_private=allow_private)
        resp = await client.get(
            current,
            headers={"Accept": "image/avif,image/webp,image/*,*/*;q=0.8", "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            follow_redirects=False,
            timeout=8.0,
        )
        if resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get("location")
            await resp.aclose()
            if not loc:
                raise ApiError(502, "POSTER_BAD_REDIRECT", "Redirect without Location")
            current = _SHIKIMORI_ONE_RE.sub(r"\1shikimori.io", urljoin(current, loc))
            continue
        if resp.status_code >= 400:
            code = resp.status_code
            await resp.aclose()
            raise ApiError(502, "POSTER_UPSTREAM_ERROR", f"Poster upstream HTTP {code}")

        content_type = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        body = resp.content
        if len(body) > MAX_POSTER_BYTES:
            raise ApiError(413, "POSTER_TOO_LARGE", "Poster exceeds 5 MB limit")
        if not body:
            raise ApiError(502, "POSTER_EMPTY", "Empty poster response")

        # Accept image/* or infer from magic bytes when CDN sends octet-stream
        if not content_type.startswith("image/"):
            if body.startswith(b"\xff\xd8\xff"):
                content_type = "image/jpeg"
            elif body.startswith(b"\x89PNG\r\n\x1a\n"):
                content_type = "image/png"
            elif body.startswith(b"RIFF") and b"WEBP" in body[:16]:
                content_type = "image/webp"
            elif body.startswith(b"GIF8"):
                content_type = "image/gif"
            else:
                raise ApiError(415, "POSTER_NOT_IMAGE", "Upstream resource is not an image")
        return body, content_type

    raise ApiError(502, "POSTER_TOO_MANY_REDIRECTS", "Too many redirects fetching poster")


@router.get("/poster")
async def get_cached_poster(
    request: Request,
    url: str = Query(..., min_length=8, max_length=2048),
    size: str = Query(default="w342"),
) -> Response:
    """Serve disk-cached poster with 300 MB LRU quota, w342 TMDB resize, and proxy fallback."""
    settings = request.app.state.settings
    db = request.app.state.db
    allow_priv = bool(getattr(settings, "allow_private_upstream", False))

    optimized_url = optimize_poster_url(url, size=size)
    validate_upstream_url(optimized_url, allow_private=allow_priv)

    cache_dir: Path = settings.posters_cache_dir
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = _cache_key_for_url(optimized_url)
    etag = f'"{key[:16]}"'

    if request.headers.get("if-none-match") == etag:
        cached_hit = _find_cached_file(cache_dir, key)
        if cached_hit is not None:
            _touch_file_mtime(cached_hit)
            return Response(
                status_code=304,
                headers={
                    "Cache-Control": POSTER_CACHE_CONTROL,
                    "ETag": etag,
                    "X-Poster-Cache": "HIT",
                },
            )

    cached = _find_cached_file(cache_dir, key)
    if cached is not None:
        _touch_file_mtime(cached)
        media_type = _CONTENT_TYPE_BY_EXT.get(cached.suffix.lower(), "image/jpeg")
        return Response(
            content=cached.read_bytes(),
            media_type=media_type,
            headers={
                "Cache-Control": POSTER_CACHE_CONTROL,
                "ETag": etag,
                "X-Poster-Cache": "HIT",
            },
        )

    # Resolve proxy policy for blocked poster CDNs (TMDB / Shikimori / etc.)
    proxy_manager = getattr(request.app.state, "proxy_manager", None)
    proxy_url = await _resolve_poster_proxy_url(db, optimized_url)
    if proxy_manager is not None and proxy_url:
        client: Any = proxy_manager.get_routed_client(
            ProxyRoutePolicy(proxy_mode="proxy", proxy_url=proxy_url)
        )
    else:
        client = request.app.state.http_client

    try:
        body, content_type = await _fetch_poster_bytes(
            client,
            optimized_url,
            allow_private=allow_priv,
        )
    except ApiError:
        raise
    except (httpx.HTTPError, OSError) as first_exc:
        try:
            async with httpx.AsyncClient(
                trust_env=True,
                verify=False,
                timeout=httpx.Timeout(12.0, connect=4.0),
                follow_redirects=False,
            ) as fb_client:
                body, content_type = await _fetch_poster_bytes(
                    fb_client,
                    optimized_url,
                    allow_private=allow_priv,
                )
        except ApiError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise ApiError(502, "POSTER_FETCH_FAILED", f"Failed to fetch poster: {type(exc).__name__}: {exc}") from first_exc

    ext = _EXT_BY_CONTENT_TYPE.get(content_type, ".jpg")
    root = cache_dir.resolve()
    dest = (root / f"{key}{ext}").resolve()
    tmp_dest = (root / f"{key}{ext}.{os.getpid()}.tmp").resolve()
    if str(dest).startswith(str(root) + os.sep):
        try:
            tmp_dest.write_bytes(body)
            os.replace(tmp_dest, dest)
            enforce_poster_lru_quota(cache_dir, settings.posters_cache_max_bytes)
        except OSError as exc:
            logger.debug("Failed to write poster cache file: %s", exc)
            try:
                tmp_dest.unlink(missing_ok=True)
            except OSError:
                pass

    return Response(
        content=body,
        media_type=content_type,
        headers={
            "Cache-Control": POSTER_CACHE_CONTROL,
            "ETag": etag,
            "X-Poster-Cache": "MISS",
        },
    )


async def _resolve_poster_proxy_url(db: Any, target_url: str) -> str | None:
    """Pick the source-specific proxy for TMDB/Shikimori posters or fall back to default proxy."""
    host = (urlparse(target_url).hostname or "").lower()
    provider_hint: str | None = None
    if "tmdb.org" in host:
        provider_hint = "tmdb_catalog"
    elif "shikimori" in host:
        provider_hint = "shikimori_catalog"
    elif "anilib" in host or "rezka" in host:
        provider_hint = "online_extractors"

    if provider_hint and db is not None:
        try:
            row = await db.fetchone(
                """
                SELECT s.proxy_mode, p.proxy_url
                FROM sources s
                LEFT JOIN proxy_profiles p ON p.id = s.proxy_profile_id
                WHERE s.provider_key = ? AND s.enabled = 1
                ORDER BY s.priority ASC
                LIMIT 1
                """,
                (provider_hint,),
            )
            if row is not None:
                mode = str(row["proxy_mode"] or "direct").lower()
                if mode in ("proxy", "auto_fallback") and row["proxy_url"]:
                    return str(row["proxy_url"]).strip() or None
        except Exception:
            pass
    return await resolve_default_proxy_url(db)
