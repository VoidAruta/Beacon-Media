"""M3U / M3U8 IPTV playlist parser with Russian category normalization and WebP logo caching."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field

import httpx

from app.core.config import Settings
from app.core.time_utils import now_iso
from app.db.connection import Database
from app.media.image_cache import ImageCacheService
from app.media.stream_proxy import validate_upstream_url

logger = logging.getLogger("beacon.tv.m3u")

EXTINF_ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')

NORMALIZED_CATEGORIES: dict[str, tuple[str, int]] = {
    "federal": ("Федеральные", 1),
    "movies": ("Фильмы", 2),
    "series": ("Сериалы", 3),
    "educational": ("Познавательные", 4),
    "other": ("Другое", 99),
}

CATEGORY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    (
        "federal",
        ("федеральн", "общероссий", "основн", "новости", "общие", "general", "news", "эфир"),
    ),
    (
        "series",
        ("сериал", "series", "драм", "детектив"),
    ),
    (
        "movies",
        ("кино", "фильм", "movie", "cinema", "film"),
    ),
    (
        "educational",
        ("познават", "документал", "наук", "природ", "путешеств", "культур", "истор", "documentary", "discovery", "science", "nature"),
    ),
]


def normalize_group_title(raw_group: str | None) -> tuple[str, str]:
    """Map raw group-title string to normalized (category_id, Russian label)."""
    if not raw_group or not raw_group.strip():
        return "other", NORMALIZED_CATEGORIES["other"][0]
    low = raw_group.strip().casefold()
    for cat_id, keywords in CATEGORY_KEYWORDS:
        if any(kw in low for kw in keywords):
            return cat_id, NORMALIZED_CATEGORIES[cat_id][0]
    return "other", NORMALIZED_CATEGORIES["other"][0]


@dataclass
class ParsedM3uChannel:
    channel_id: str
    number: int
    name: str
    tvg_id: str | None
    category_id: str
    category_label: str
    logo_source_url: str | None
    stream_url: str
    http_headers: dict[str, str] = field(default_factory=dict)


def parse_m3u_content(m3u_text: str, *, playlist_id: str = "pl_default") -> list[ParsedM3uChannel]:
    """Parse M3U/M3U8 playlist text extracting tvg-* attributes and #EXTVLCOPT headers."""
    channels: list[ParsedM3uChannel] = []
    pending_meta: dict[str, str] | None = None
    pending_name: str = ""
    pending_headers: dict[str, str] = {}
    seq_number = 0

    for raw_line in m3u_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("#EXTINF:"):
            # Split attributes part and channel display name after last unquoted comma
            attrs_part = line[len("#EXTINF:") :]
            # Locate comma outside quotes
            in_quotes = False
            comma_idx = -1
            for idx, ch in enumerate(attrs_part):
                if ch == '"':
                    in_quotes = not in_quotes
                elif ch == "," and not in_quotes:
                    comma_idx = idx
                    break
            if comma_idx >= 0:
                meta_str = attrs_part[:comma_idx]
                display_name = attrs_part[comma_idx + 1 :].strip()
            else:
                meta_str = attrs_part
                display_name = ""

            attrs = {m.group(1).lower(): m.group(2).strip() for m in EXTINF_ATTR_RE.finditer(meta_str)}
            pending_meta = attrs
            pending_name = display_name or attrs.get("tvg-name") or ""
            pending_headers = {}
            continue

        if line.startswith("#EXTVLCOPT:"):
            opt = line[len("#EXTVLCOPT:") :].strip()
            if "=" in opt:
                k, v = opt.split("=", 1)
                k_low = k.strip().lower()
                v_val = v.strip()
                if k_low == "http-user-agent" and v_val:
                    pending_headers["User-Agent"] = v_val
                elif k_low in ("http-referrer", "http-referer") and v_val:
                    pending_headers["Referer"] = v_val
            continue

        if line.startswith("#"):
            continue

        # Stream URL line
        if pending_meta is None:
            continue

        stream_url = line
        if not stream_url.startswith(("http://", "https://")):
            pending_meta = None
            pending_headers = {}
            continue

        seq_number += 1
        tvg_id = pending_meta.get("tvg-id") or None
        name = pending_name or pending_meta.get("tvg-name") or f"Канал {seq_number}"
        logo_url = pending_meta.get("tvg-logo") or None
        cat_id, cat_label = normalize_group_title(pending_meta.get("group-title"))

        # Stable deterministic channel_id per playlist
        id_seed = f"{playlist_id}:{tvg_id or name}:{seq_number}"
        ch_hash = hashlib.sha256(id_seed.encode("utf-8")).hexdigest()[:8]
        channel_id = f"ch_{ch_hash}"

        channels.append(
            ParsedM3uChannel(
                channel_id=channel_id,
                number=seq_number,
                name=name,
                tvg_id=tvg_id,
                category_id=cat_id,
                category_label=cat_label,
                logo_source_url=logo_url,
                stream_url=stream_url,
                http_headers=dict(pending_headers),
            )
        )
        pending_meta = None
        pending_headers = {}

    return channels


async def import_m3u_text(
    db: Database,
    *,
    playlist_id: str,
    playlist_name: str,
    m3u_text: str,
    image_cache: ImageCacheService | None = None,
    source_type: str = "UPLOAD",
    source_url: str | None = None,
    epg_url: str | None = None,
    download_logos: bool = True,
) -> dict[str, int]:
    """Import M3U text into tv_playlists/tv_categories/tv_channels and bump tv_version."""
    now = now_iso()
    parsed = parse_m3u_content(m3u_text, playlist_id=playlist_id)

    await db.execute(
        """
        INSERT INTO tv_playlists (
            playlist_id, name, source_type, source_url, epg_url,
            enabled, sync_interval_min, last_sync_at, last_error, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 1, 360, ?, NULL, ?, ?)
        ON CONFLICT(playlist_id) DO UPDATE SET
            name = excluded.name,
            source_url = COALESCE(excluded.source_url, tv_playlists.source_url),
            epg_url = COALESCE(excluded.epg_url, tv_playlists.epg_url),
            last_sync_at = excluded.last_sync_at,
            last_error = NULL,
            updated_at = excluded.updated_at
        """,
        (playlist_id, playlist_name, source_type, source_url, epg_url, now, now, now),
    )

    # Ensure normalized categories exist
    seen_cats: set[str] = set()
    for ch in parsed:
        if ch.category_id not in seen_cats:
            seen_cats.add(ch.category_id)
            label, order = NORMALIZED_CATEGORIES.get(ch.category_id, (ch.category_label, 50))
            await db.execute(
                """
                INSERT OR IGNORE INTO tv_categories (category_id, label, sort_order)
                VALUES (?, ?, ?)
                """,
                (ch.category_id, label, order),
            )

    logos_cached = 0
    for ch in parsed:
        cached_logo_url: str | None = None
        if download_logos and image_cache is not None and ch.logo_source_url:
            try:
                cached_logo_url = await image_cache.download_and_cache(
                    db, ch.logo_source_url, ch.channel_id, "channel"
                )
                logos_cached += 1
            except Exception as exc:
                logger.debug("Skipping logo download for %s: %s", ch.name, exc)

        await db.execute(
            """
            INSERT INTO tv_channels (
                channel_id, playlist_id, number, name, tvg_id, category_id,
                logo_source_url, logo_url, stream_url_upstream, fallback_url_upstream,
                use_proxy, http_headers_json, current_program, enabled, sort_order, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 1, ?, NULL, 1, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET
                number = excluded.number,
                name = excluded.name,
                tvg_id = excluded.tvg_id,
                category_id = excluded.category_id,
                logo_source_url = excluded.logo_source_url,
                logo_url = COALESCE(excluded.logo_url, tv_channels.logo_url),
                stream_url_upstream = excluded.stream_url_upstream,
                http_headers_json = excluded.http_headers_json,
                updated_at = excluded.updated_at
            """,
            (
                ch.channel_id,
                playlist_id,
                ch.number,
                ch.name,
                ch.tvg_id,
                ch.category_id,
                ch.logo_source_url,
                cached_logo_url,
                ch.stream_url,
                json.dumps(ch.http_headers, ensure_ascii=False),
                ch.number,
                now,
            ),
        )

    await db.bump_all_profiles_tv_version()
    return {"channels_imported": len(parsed), "logos_cached": logos_cached}


async def import_m3u_url(
    db: Database,
    *,
    playlist_id: str,
    playlist_name: str,
    url: str,
    http_client: httpx.AsyncClient,
    settings: Settings,
    image_cache: ImageCacheService | None = None,
    epg_url: str | None = None,
) -> dict[str, int]:
    """Fetch remote M3U playlist with SSRF validation and import into SQLite."""
    validate_upstream_url(url, allow_private=settings.allow_private_upstream)
    resp = await http_client.get(url, follow_redirects=False)
    resp.raise_for_status()
    return await import_m3u_text(
        db,
        playlist_id=playlist_id,
        playlist_name=playlist_name,
        m3u_text=resp.text,
        image_cache=image_cache,
        source_type="URL",
        source_url=url,
        epg_url=epg_url,
        download_logos=True,
    )
