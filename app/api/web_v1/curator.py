"""Curator Remote Web API (/api/web/v1/*): devices, WS commands, mark-watched, IPTV, sources, SSE."""
from __future__ import annotations

import asyncio
import json
import re
import resource
import secrets
import time
from typing import Any, AsyncIterator, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.api.web_v1.auth import require_web_auth
from app.core.config import default_remote_config
from app.core.content_filter import (
    AVAILABLE_LANGUAGE_OPTIONS,
    DEFAULT_ALLOWED_LANGUAGES,
    ext_to_dict,
    get_harvester_content_filter,
    normalize_lang_codes,
    save_harvester_content_filter,
)
from app.core.errors import ApiError
from app.core.proxy_router import mask_proxy_url, resolve_source_proxy_policy
from app.core.security import get_recent_auth_failures
from app.core.time_utils import now_iso, utc_now
from app.media.stream_proxy import validate_upstream_url
from app.providers.base import PlaybackContextDTO, TitleExternalIdsDTO
from app.providers.custom_http_provider import render_url_template
from app.providers.metadata_catalog import (
    get_title_external_ids,
    sync_metadata_catalog,
    upsert_title_external_ids,
)
from app.providers.registry import PROVIDER_CATALOG_META
from app.providers.stremio_addon import StremioAddonProvider
from app.services.catalog_harvester import get_sqlite_db_size_bytes
from app.services.catalog_sync import (
    materialize_title_if_needed,
    schedule_source_sync,
    sync_source_catalog,
)
from app.services.deduplicator import TitleDeduplicator
from app.services.recommender import apply_title_event_delta
from app.tv.epg_parser import sync_xmltv_from_url, update_epg_from_bytes
from app.tv.m3u_parser import (
    NORMALIZED_CATEGORIES,
    import_m3u_text,
    import_m3u_url,
)

router = APIRouter(
    prefix="/api/web/v1",
    tags=["web-curator"],
    dependencies=[Depends(require_web_auth)],
)


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class RemotePlayRequest(BaseModel):
    title_id: str = Field(min_length=1, max_length=64)
    episode_id: str | None = None
    position_sec: int = Field(default=0, ge=0)
    force_interrupt: bool = True


class PinToTopRequest(BaseModel):
    title_id: str = Field(min_length=1, max_length=64)
    badge_text: str = Field(default="Совет от семьи", min_length=1, max_length=64)
    ttl_hours: int = Field(default=24, ge=1, le=168)


class SyncNowRequest(BaseModel):
    scopes: list[str] = Field(default_factory=lambda: ["HOME", "WATCHED", "CATALOG", "TV"])


class MarkWatchedRequest(BaseModel):
    title_id: str = Field(min_length=1, max_length=64)
    mark_full_title: bool = True
    up_to_season: int | None = Field(default=None, ge=0)
    up_to_episode: int | None = Field(default=None, ge=0)
    rating: Literal["LIKED", "NEUTRAL", "DISLIKED"] | None = None


ProviderKeyLiteral = Literal[
    "online_extractors",
    "stremio_addon",
    "lampac_bridge",
    "tmdb_catalog",
    "shikimori_catalog",
    "anilist_catalog",
    "tvmaze_catalog",
    "kinopoisk_catalog",
    "playlist_provider",
    "custom_http",
    "torznab",
    "jacred",
    "torrent_rss",
]

VALID_SOURCE_ROLES = ("metadata", "catalog", "streams", "schedule", "playlists")
MASKED_SECRET_SENTINEL = "***MASKED***"
_SECRET_CONFIG_KEYS = {
    "api_key",
    "token",
    "password",
    "xtream_password",
    "secret",
    "authorization",
    "cookie",
    "cookies",
    "access_token",
    "client_secret",
}
_SECRET_HEADER_NAMES = {
    "authorization",
    "x-api-key",
    "api-key",
    "apikey",
    "cookie",
    "x-auth-token",
    "x-token",
    "proxy-authorization",
}


class SourceCreateRequest(BaseModel):
    provider_key: ProviderKeyLiteral
    name: str = Field(min_length=1, max_length=120)
    base_url: str | None = None
    rezka_url: str | None = None
    fallback_urls: list[str] | None = None
    rezka_fallback_urls: list[str] | None = None
    priority: int = Field(default=50, ge=1, le=999)
    catalog_priority: int | None = Field(default=None, ge=1, le=999)
    stream_priority: int | None = Field(default=None, ge=1, le=999)
    enabled: bool = True
    content_kinds: list[str] | None = None
    roles: list[str] | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    proxy_mode: Literal["direct", "proxy", "auto_fallback"] = "auto_fallback"
    proxy_profile_id: str | None = Field(default=None, max_length=64)
    proxy_media: bool = False


class SourcePatchRequest(BaseModel):
    enabled: bool | None = None
    priority: int | None = Field(default=None, ge=1, le=999)
    catalog_priority: int | None = Field(default=None, ge=1, le=999)
    stream_priority: int | None = Field(default=None, ge=1, le=999)
    cookies_status: Literal["OK", "EXPIRED", "MISSING"] | None = None
    base_url: str | None = None
    rezka_url: str | None = None
    fallback_urls: list[str] | None = None
    rezka_fallback_urls: list[str] | None = None
    name: str | None = Field(default=None, min_length=1, max_length=120)
    content_kinds: list[str] | None = None
    roles: list[str] | None = None
    config: dict[str, Any] | None = None
    proxy_mode: Literal["direct", "proxy", "auto_fallback"] | None = None
    proxy_profile_id: str | None = Field(default=None, max_length=64)
    proxy_media: bool | None = None


class CatalogDeduplicateRequest(BaseModel):
    dry_run: bool = False


class SourcesImportRequest(BaseModel):
    sources: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    mode: Literal["merge", "skip_existing"] = "merge"


class StremioValidateRequest(BaseModel):
    manifest_url: str = Field(min_length=4, max_length=600)


class SourceTestSearchRequest(BaseModel):
    query: str = Field(min_length=2, max_length=120)
    kind: str | None = None


class MatchOverrideRequest(BaseModel):
    source: Literal["aniliberty", "hdrezka", "reset"]
    external_key: str | None = Field(default=None, max_length=600)
    label: str | None = Field(default=None, max_length=240)
    imdb_id: str | None = Field(default=None, max_length=32)
    tmdb_id: int | None = Field(default=None, ge=0)


class MetadataSyncRequest(BaseModel):
    catalog: Literal["all", "tmdb", "shikimori"] = "all"
    query: str | None = Field(default=None, max_length=120)
    limit: int = Field(default=10, ge=1, le=24)
    cache_images: bool = False


class TvChannelPatchRequest(BaseModel):
    enabled: bool | None = None
    category_id: str | None = None
    fallback_url_upstream: str | None = None
    name: str | None = Field(default=None, min_length=1, max_length=120)
    number: int | None = Field(default=None, ge=1, le=9999)


DeviceTypeLiteral = Literal["ANDROID_TV", "WEB_BROWSER", "MOBILE", "OTHER"]


class DeviceCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    device_type: DeviceTypeLiteral = "ANDROID_TV"
    endpoint_or_client_id: str | None = Field(default=None, max_length=256)
    profile_id: str | None = Field(default=None, max_length=64)
    allow_cast: bool = True


class DevicePatchRequest(BaseModel):
    device_name: str | None = Field(default=None, min_length=1, max_length=128)
    profile_id: str | None = Field(default=None, min_length=1, max_length=64)
    allow_cast: bool | None = None
    device_type: DeviceTypeLiteral | None = None
    endpoint_or_client_id: str | None = Field(default=None, max_length=256)


class ProfileCreateRequest(BaseModel):
    display_name: str = Field(min_length=1, max_length=80)
    ui_mode: Literal["senior_tv", "web_full"] = "senior_tv"


class ProfilePatchRequest(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=80)
    ui_mode: Literal["senior_tv", "web_full"] | None = None
    allowed_kinds: list[str] | None = None
    content_filters_summary: str | None = Field(default=None, max_length=200)
    preferred_languages: list[str] | None = None
    require_ru_en_metadata: bool | None = None
    prefer_anime_original_no_subs: bool | None = None
    catalog_mode: Literal["playable_only", "smart", "all"] | None = None


class ContentFilterSettingsRequest(BaseModel):
    allowed_languages: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_LANGUAGES))
    excluded_languages: list[str] = Field(default_factory=list)
    min_vote_count: int = Field(default=20, ge=0, le=50000)
    min_popularity: float = Field(default=5.0, ge=0.0, le=10000.0)
    require_ru_en_metadata: bool = True


class TitlePrefPutRequest(BaseModel):
    studio_name: str | None = Field(default=None, max_length=120)
    audio_type: Literal["DUB", "SUB", "ORIGINAL"] = "DUB"
    max_height: int = Field(default=1080, ge=360, le=2160)
    preferred_transport: Literal["torrent", "http"] | None = None
    preferred_source_id: str | None = Field(default=None, max_length=120)
    preferred_info_hash: str | None = Field(default=None, max_length=64)
    prefer_transcode: bool | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _require_device(request: Request, device_id: str) -> dict[str, Any]:
    db = request.app.state.db
    row = await db.fetchone("SELECT * FROM devices WHERE device_id = ?", (device_id,))
    if row is None:
        raise ApiError(404, "DEVICE_NOT_FOUND", f"Устройство '{device_id}' не найдено")
    return dict(row)


async def _require_profile(request: Request, profile_id: str) -> dict[str, Any]:
    db = request.app.state.db
    row = await db.fetchone("SELECT * FROM profiles WHERE profile_id = ?", (profile_id,))
    if row is None:
        raise ApiError(404, "PROFILE_NOT_FOUND", f"Профиль '{profile_id}' не найден")
    return dict(row)


# ---------------------------------------------------------------------------
# Devices & Real-time Commands
# ---------------------------------------------------------------------------


@router.get("/devices")
async def list_devices(
    request: Request,
    cast_only: bool = Query(default=False),
) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    rows = await db.fetchall(
        """
        SELECT d.*,
               pd.name AS paired_name,
               pd.device_type AS paired_device_type,
               pd.endpoint_or_client_id AS paired_endpoint,
               pd.allow_cast AS paired_allow_cast,
               p.display_name AS profile_name,
               p.ui_mode
        FROM devices d
        LEFT JOIN paired_devices pd ON pd.id = d.device_id
        JOIN profiles p ON p.profile_id = d.profile_id
        ORDER BY d.last_seen_at DESC
        """
    )
    seen_ids: set[str] = set()
    items: list[dict[str, Any]] = []
    for r in rows:
        dev_id = str(r["device_id"])
        seen_ids.add(dev_id)
        r_keys = r.keys()
        raw_allow_cast = (
            r["paired_allow_cast"]
            if ("paired_allow_cast" in r_keys and r["paired_allow_cast"] is not None)
            else (r["allow_cast"] if "allow_cast" in r_keys and r["allow_cast"] is not None else 1)
        )
        allow_cast = bool(int(raw_allow_cast))
        if cast_only and not allow_cast:
            continue
        dev_type = str(
            (r["paired_device_type"] if "paired_device_type" in r_keys and r["paired_device_type"] else None)
            or (r["device_type"] if "device_type" in r_keys and r["device_type"] else None)
            or "ANDROID_TV"
        )
        endpoint_val = str(
            (r["paired_endpoint"] if "paired_endpoint" in r_keys and r["paired_endpoint"] else None)
            or dev_id
        )
        live_state = ws_manager.get_live_state(dev_id)
        if live_state is None and r["live_state_json"]:
            try:
                live_state = json.loads(str(r["live_state_json"]))
            except Exception:
                live_state = None
        cmd_rows = await db.fetchall(
            """
            SELECT command_id, command_type, status, ack_reason, issued_at, acked_at
            FROM device_commands
            WHERE device_id = ?
            ORDER BY issued_at DESC
            LIMIT 5
            """,
            (dev_id,),
        )
        items.append(
            {
                "device_id": dev_id,
                "device_name": str(r["paired_name"] or r["device_name"]),
                "device_type": dev_type,
                "endpoint_or_client_id": endpoint_val,
                "allow_cast": allow_cast,
                "profile_id": str(r["profile_id"]),
                "profile_name": str(r["profile_name"]),
                "ui_mode": str(r["ui_mode"]),
                "client_version": r["client_version"],
                "ws_connected": ws_manager.is_online(dev_id),
                "live_state": live_state,
                "last_seen_at": str(r["last_seen_at"]),
                "recent_commands": [dict(c) for c in cmd_rows],
            }
        )

    # Also include any manually paired devices that do not yet have a row in devices
    paired_rows = await db.fetchall(
        """
        SELECT pd.*, p.display_name AS profile_name, p.ui_mode
        FROM paired_devices pd
        JOIN profiles p ON p.profile_id = pd.profile_id
        ORDER BY pd.updated_at DESC
        """
    )
    for pr in paired_rows:
        pid_id = str(pr["id"])
        if pid_id in seen_ids:
            continue
        allow_cast = bool(int(pr["allow_cast"]))
        if cast_only and not allow_cast:
            continue
        items.append(
            {
                "device_id": pid_id,
                "device_name": str(pr["name"]),
                "device_type": str(pr["device_type"]),
                "endpoint_or_client_id": str(pr["endpoint_or_client_id"]),
                "allow_cast": allow_cast,
                "profile_id": str(pr["profile_id"]),
                "profile_name": str(pr["profile_name"]),
                "ui_mode": str(pr["ui_mode"]),
                "client_version": None,
                "ws_connected": ws_manager.is_online(pid_id),
                "live_state": ws_manager.get_live_state(pid_id),
                "last_seen_at": str(pr["updated_at"]),
                "recent_commands": [],
            }
        )

    return {"devices": items, "auth_failures": get_recent_auth_failures(request.app)}


@router.post("/devices")
async def create_device(
    body: DeviceCreateRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    cleaned_name = body.name.strip()
    if not cleaned_name:
        raise ApiError(400, "INVALID_DEVICE_NAME", "Укажите название устройства")

    target_profile_id = body.profile_id
    if target_profile_id:
        prof = await _require_profile(request, target_profile_id)
    else:
        row_p = await db.fetchone(
            "SELECT * FROM profiles ORDER BY CASE WHEN ui_mode = 'senior_tv' THEN 0 ELSE 1 END, created_at ASC LIMIT 1"
        )
        if row_p is None:
            raise ApiError(404, "PROFILE_NOT_FOUND", "Профили не найдены")
        prof = dict(row_p)
        target_profile_id = str(prof["profile_id"])

    raw_endpoint = (body.endpoint_or_client_id or "").strip()
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", cleaned_name.casefold()).strip("_")[:18] or "tv"
    device_id = (
        raw_endpoint
        if raw_endpoint and re.fullmatch(r"[A-Za-z0-9._-]{3,64}", raw_endpoint)
        else f"dev_{slug}_{secrets.token_hex(3)}"
    )
    endpoint_val = raw_endpoint or device_id
    now = now_iso()

    existing_dev = await db.fetchone("SELECT device_id FROM devices WHERE device_id = ?", (device_id,))
    if existing_dev is not None:
        await db.execute(
            """
            UPDATE devices
            SET device_name = ?, profile_id = ?, allow_cast = ?, device_type = ?, updated_at = ?
            WHERE device_id = ?
            """,
            (
                cleaned_name,
                target_profile_id,
                1 if body.allow_cast else 0,
                body.device_type,
                now,
                device_id,
            ),
        )
    else:
        token = f"tok_{secrets.token_urlsafe(24)}"
        await db.execute(
            """
            INSERT INTO devices (
                device_id, device_name, device_token, profile_id, hardware_json,
                client_version, client_capabilities, ws_connected, live_state_json,
                allow_cast, device_type, last_seen_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, '{}', 'paired', NULL, 0, NULL, ?, ?, ?, ?, ?)
            """,
            (
                device_id,
                cleaned_name,
                token,
                target_profile_id,
                1 if body.allow_cast else 0,
                body.device_type,
                now,
                now,
                now,
            ),
        )

    await db.execute(
        """
        INSERT INTO paired_devices (
            id, name, device_type, endpoint_or_client_id, profile_id, allow_cast, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            device_type = excluded.device_type,
            endpoint_or_client_id = excluded.endpoint_or_client_id,
            profile_id = excluded.profile_id,
            allow_cast = excluded.allow_cast,
            updated_at = excluded.updated_at
        """,
        (
            device_id,
            cleaned_name,
            body.device_type,
            endpoint_val,
            target_profile_id,
            1 if body.allow_cast else 0,
            now,
            now,
        ),
    )

    ws_manager.publish_curator_event(
        "device_status",
        {"device_id": device_id, "ws_connected": ws_manager.is_online(device_id)},
    )
    return {
        "device_id": device_id,
        "device_name": cleaned_name,
        "device_type": body.device_type,
        "endpoint_or_client_id": endpoint_val,
        "allow_cast": body.allow_cast,
        "profile_id": target_profile_id,
        "profile_name": str(prof["display_name"]),
        "ui_mode": str(prof["ui_mode"]),
        "ws_connected": ws_manager.is_online(device_id),
        "last_seen_at": now,
    }


@router.patch("/devices/{device_id}")
async def patch_device(
    device_id: str,
    body: DevicePatchRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    existing = await _require_device(request, device_id)

    updates: list[str] = []
    params: list[Any] = []
    profile_changed = False

    new_name = str(existing["device_name"])
    new_profile_id = str(existing["profile_id"])
    new_allow_cast = bool(int(existing.get("allow_cast", 1) if existing.get("allow_cast") is not None else 1))
    new_device_type = str(existing.get("device_type") or "ANDROID_TV")

    if body.device_name is not None:
        cleaned_name = body.device_name.strip()
        if not cleaned_name:
            raise ApiError(400, "INVALID_DEVICE_NAME", "Укажите название устройства")
        updates.append("device_name = ?")
        params.append(cleaned_name)
        new_name = cleaned_name

    if body.profile_id is not None and body.profile_id != str(existing["profile_id"]):
        await _require_profile(request, body.profile_id)
        updates.append("profile_id = ?")
        params.append(body.profile_id)
        new_profile_id = body.profile_id
        profile_changed = True

    if body.allow_cast is not None:
        updates.append("allow_cast = ?")
        params.append(1 if body.allow_cast else 0)
        new_allow_cast = body.allow_cast

    if body.device_type is not None:
        updates.append("device_type = ?")
        params.append(body.device_type)
        new_device_type = body.device_type

    now = now_iso()
    if updates:
        updates.append("updated_at = ?")
        params.append(now)
        params.append(device_id)
        await db.execute(
            f"UPDATE devices SET {', '.join(updates)} WHERE device_id = ?",
            params,
        )

    existing_paired = await db.fetchone(
        "SELECT endpoint_or_client_id FROM paired_devices WHERE id = ?", (device_id,)
    )
    endpoint_val = (
        body.endpoint_or_client_id.strip()
        if body.endpoint_or_client_id is not None and body.endpoint_or_client_id.strip()
        else (str(existing_paired["endpoint_or_client_id"]) if existing_paired else device_id)
    )
    await db.execute(
        """
        INSERT INTO paired_devices (
            id, name, device_type, endpoint_or_client_id, profile_id, allow_cast, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            device_type = excluded.device_type,
            endpoint_or_client_id = excluded.endpoint_or_client_id,
            profile_id = excluded.profile_id,
            allow_cast = excluded.allow_cast,
            updated_at = excluded.updated_at
        """,
        (
            device_id,
            new_name,
            new_device_type,
            endpoint_val,
            new_profile_id,
            1 if new_allow_cast else 0,
            now,
            now,
        ),
    )

    row = await db.fetchone(
        """
        SELECT d.*, p.display_name AS profile_name
        FROM devices d
        JOIN profiles p ON p.profile_id = d.profile_id
        WHERE d.device_id = ?
        """,
        (device_id,),
    )
    assert row is not None
    if profile_changed:
        await ws_manager.send_sync_now(
            db, str(row["profile_id"]), scopes=["HOME", "WATCHED", "CATALOG"], device_id=device_id
        )
    ws_manager.publish_curator_event(
        "device_status",
        {"device_id": device_id, "ws_connected": ws_manager.is_online(device_id)},
    )
    return {
        "device_id": str(row["device_id"]),
        "device_name": str(row["device_name"]),
        "device_type": new_device_type,
        "endpoint_or_client_id": endpoint_val,
        "allow_cast": new_allow_cast,
        "profile_id": str(row["profile_id"]),
        "profile_name": str(row["profile_name"]),
    }


@router.delete("/devices/{device_id}")
async def delete_device(device_id: str, request: Request) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    dev_row = await db.fetchone("SELECT device_id FROM devices WHERE device_id = ?", (device_id,))
    paired_row = await db.fetchone("SELECT id FROM paired_devices WHERE id = ?", (device_id,))
    if dev_row is None and paired_row is None:
        raise ApiError(404, "DEVICE_NOT_FOUND", f"Устройство '{device_id}' не найдено")
    await ws_manager.disconnect_device(device_id)
    await db.execute("DELETE FROM paired_devices WHERE id = ?", (device_id,))
    await db.execute("DELETE FROM devices WHERE device_id = ?", (device_id,))
    ws_manager.publish_curator_event("device_status", {"device_id": device_id, "deleted": True})
    return {"deleted": True, "device_id": device_id}


@router.post("/devices/{device_id}/remote-play")
async def device_remote_play(
    device_id: str,
    body: RemotePlayRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    dev = await _require_device(request, device_id)
    paired = await db.fetchone("SELECT allow_cast FROM paired_devices WHERE id = ?", (device_id,))
    raw_allow_cast = (
        paired["allow_cast"]
        if (paired is not None and paired["allow_cast"] is not None)
        else (dev.get("allow_cast", 1) if dev.get("allow_cast") is not None else 1)
    )
    if not bool(int(raw_allow_cast)):
        raise ApiError(
            403,
            "CAST_DISABLED",
            "Передача видео на это устройство отключена в настройках «Устройства и ТВ»",
        )
    profile_id = str(dev["profile_id"])

    from app.services.catalog_sync import materialize_title_if_needed

    mat_id = await materialize_title_if_needed(
        db,
        request.app.state.provider_registry,
        request.app.state.image_cache,
        getattr(request.app.state, "transient_catalog", None),
        body.title_id,
    )
    resolved_title_id = mat_id or body.title_id

    title = await db.fetchone(
        "SELECT title_id, title, type FROM titles WHERE title_id = ?",
        (resolved_title_id,),
    )
    if title is None:
        raise ApiError(404, "TITLE_NOT_FOUND", f"Тайтл '{body.title_id}' не найден")

    episode_id = body.episode_id
    position_sec = body.position_sec
    if not episode_id:
        if str(title["type"]) == "MOVIE":
            episode_id = f"ep_{resolved_title_id}_movie"
        else:
            # Try active resume episode for this profile, else first episode
            pts = await db.fetchone(
                "SELECT current_episode_id FROM profile_title_state WHERE profile_id = ? AND title_id = ?",
                (profile_id, resolved_title_id),
            )
            if pts and pts["current_episode_id"]:
                episode_id = str(pts["current_episode_id"])
            else:
                first_ep = await db.fetchone(
                    """
                    SELECT episode_id FROM episodes
                    WHERE title_id = ?
                    ORDER BY season_number ASC, episode_number ASC
                    LIMIT 1
                    """,
                    (resolved_title_id,),
                )
                if first_ep is None:
                    raise ApiError(404, "EPISODE_NOT_FOUND", "У тайтла нет серий для запуска")
                episode_id = str(first_ep["episode_id"])
    else:
        ep_check = await db.fetchone(
            "SELECT 1 FROM episodes WHERE title_id = ? AND episode_id = ?",
            (resolved_title_id, episode_id),
        )
        if ep_check is None:
            raise ApiError(404, "EPISODE_NOT_FOUND", f"Серия '{episode_id}' не найдена")

    result = await ws_manager.send_remote_play(
        db,
        device_id,
        profile_id,
        title_id=resolved_title_id,
        title_name=str(title["title"]),
        episode_id=episode_id,
        position_sec=position_sec,
        force_interrupt=body.force_interrupt,
    )
    ws_manager.publish_curator_event(
        "command_sent",
        {
            "device_id": device_id,
            "command_id": result["command_id"],
            "command_type": "REMOTE_PLAY",
            "status": result["status"],
            "delivered": result["delivered"],
            "title_name": str(title["title"]),
        },
    )
    return {
        "command_id": result["command_id"],
        "delivered": result["delivered"],
        "status": result["status"],
        "episode_id": episode_id,
    }


@router.post("/devices/{device_id}/pin")
async def device_pin_to_top(
    device_id: str,
    body: PinToTopRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    dev = await _require_device(request, device_id)
    profile_id = str(dev["profile_id"])

    from app.services.catalog_sync import materialize_title_if_needed

    mat_id = await materialize_title_if_needed(
        db,
        request.app.state.provider_registry,
        request.app.state.image_cache,
        getattr(request.app.state, "transient_catalog", None),
        body.title_id,
    )
    resolved_title_id = mat_id or body.title_id

    title = await db.fetchone(
        "SELECT title_id, title FROM titles WHERE title_id = ?",
        (resolved_title_id,),
    )
    if title is None:
        raise ApiError(404, "TITLE_NOT_FOUND", f"Тайтл '{body.title_id}' не найден")

    result = await ws_manager.send_pin_to_top(
        db,
        profile_id,
        title_id=resolved_title_id,
        badge_text=body.badge_text,
        ttl_hours=body.ttl_hours,
        device_id=device_id,
    )
    ws_manager.publish_curator_event(
        "command_sent",
        {
            "device_id": device_id,
            "command_id": result["command_id"],
            "command_type": "PIN_TO_TOP",
            "delivered": result["delivered"],
            "title_name": str(title["title"]),
        },
    )
    return {
        "pin_id": result["pin_id"],
        "command_id": result["command_id"],
        "delivered": result["delivered"],
        "profile_id": profile_id,
    }


@router.post("/devices/{device_id}/sync")
async def device_sync_now(
    device_id: str,
    request: Request,
    body: SyncNowRequest | None = None,
) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    dev = await _require_device(request, device_id)
    profile_id = str(dev["profile_id"])

    scopes = body.scopes if body is not None else ["HOME", "WATCHED", "CATALOG", "TV"]
    result = await ws_manager.send_sync_now(
        db, profile_id, scopes=scopes, device_id=device_id
    )
    ws_manager.publish_curator_event(
        "command_sent",
        {
            "device_id": device_id,
            "command_id": result["command_id"],
            "command_type": "SYNC_NOW",
            "delivered": result["delivered"],
            "scopes": scopes,
        },
    )
    return {
        "command_id": result["command_id"],
        "delivered": result["delivered"],
        "scopes": scopes,
    }


# ---------------------------------------------------------------------------
# Profiles, History, Mark Watched & Onboarding Reset
# ---------------------------------------------------------------------------


def _parse_profile_languages(row: Any) -> list[str]:
    keys = row.keys()
    if "preferred_languages_json" in keys and row["preferred_languages_json"]:
        try:
            parsed = json.loads(str(row["preferred_languages_json"]))
            if isinstance(parsed, list) and parsed:
                return normalize_lang_codes(parsed)
        except Exception:
            pass
    return list(DEFAULT_ALLOWED_LANGUAGES)


@router.get("/profiles")
async def list_web_profiles(request: Request) -> dict[str, Any]:
    db = request.app.state.db
    rows = await db.fetchall(
        """
        SELECT *
        FROM profiles
        ORDER BY CASE WHEN ui_mode = 'senior_tv' THEN 0 ELSE 1 END, display_name
        """
    )
    items: list[dict[str, Any]] = []
    for r in rows:
        pid = str(r["profile_id"])
        keys = r.keys()
        pin = await db.fetchone(
            """
            SELECT p.pin_id, p.title_id, p.badge_text, p.expires_at, t.title
            FROM pinned_items p
            JOIN titles t ON t.title_id = p.title_id
            WHERE p.profile_id = ? AND p.is_active = 1
            ORDER BY p.created_at DESC
            LIMIT 1
            """,
            (pid,),
        )
        items.append(
            {
                "profile_id": pid,
                "display_name": str(r["display_name"]),
                "ui_mode": str(r["ui_mode"]),
                "allowed_kinds": json.loads(str(r["allowed_kinds_json"])),
                "preferred_languages": _parse_profile_languages(r),
                "require_ru_en_metadata": bool(int(r["require_ru_en_metadata"])) if "require_ru_en_metadata" in keys and r["require_ru_en_metadata"] is not None else True,
                "prefer_anime_original_no_subs": bool(int(r["prefer_anime_original_no_subs"])) if "prefer_anime_original_no_subs" in keys and r["prefer_anime_original_no_subs"] is not None else False,
                "catalog_mode": str(r["catalog_mode"]) if ("catalog_mode" in keys and r["catalog_mode"] in ("playable_only", "smart", "all")) else "smart",
                "onboarding_completed": bool(r["onboarding_completed"]),
                "profile_confidence": float(r["profile_confidence"]),
                "content_filters_summary": str(r["content_filters_summary"]),
                "home_version": int(r["home_version"]),
                "active_pin": dict(pin) if pin else None,
                "updated_at": str(r["updated_at"]),
            }
        )
    return {"profiles": items}


@router.post("/profiles")
async def create_web_profile(body: ProfileCreateRequest, request: Request) -> dict[str, Any]:
    db = request.app.state.db
    name = body.display_name.strip()
    if not name:
        raise ApiError(400, "INVALID_NAME", "Укажите название профиля")

    slug = re.sub(r"[^a-z0-9]+", "_", name.casefold()).strip("_")[:16] or "tv"
    profile_id = f"prof_{slug}_{secrets.token_hex(2)}"
    now = now_iso()
    allowed_kinds = (
        ["MOVIE", "SERIES"]
        if body.ui_mode == "senior_tv"
        else ["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"]
    )
    summary = (
        "Фильмы и сериалы, без аниме и ужасов"
        if body.ui_mode == "senior_tv"
        else "Все категории, включая аниме, донхуа и дорамы"
    )
    remote_cfg = json.dumps(default_remote_config(), ensure_ascii=False)

    await db.execute(
        """
        INSERT INTO profiles (
            profile_id, display_name, ui_mode, allowed_kinds_json,
            onboarding_completed, onboarding_version, profile_confidence,
            completed_since_last_survey, content_filters_summary,
            remote_config_json, home_version, catalog_version, tv_version,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 1, 1, 1, ?, ?)
        """,
        (
            profile_id,
            name,
            body.ui_mode,
            json.dumps(allowed_kinds),
            0 if body.ui_mode == "senior_tv" else 1,
            None if body.ui_mode == "senior_tv" else "onb-v1",
            0.20 if body.ui_mode == "senior_tv" else 0.65,
            summary,
            remote_cfg,
            now,
            now,
        ),
    )
    if body.ui_mode == "senior_tv":
        for code in ("GORE_VIOLENCE", "HORROR_MYSTIC"):
            await db.execute(
                "INSERT OR IGNORE INTO profile_stop_filters (profile_id, filter_code, created_at) VALUES (?, ?, ?)",
                (profile_id, code, now),
            )

    return {
        "profile_id": profile_id,
        "display_name": name,
        "ui_mode": body.ui_mode,
        "allowed_kinds": allowed_kinds,
    }


@router.patch("/profiles/{profile_id}")
async def patch_web_profile(
    profile_id: str,
    body: ProfilePatchRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    await _require_profile(request, profile_id)
    updates: list[str] = []
    params: list[Any] = []

    if body.display_name is not None:
        cleaned = body.display_name.strip()
        if not cleaned:
            raise ApiError(400, "INVALID_NAME", "Укажите название профиля")
        updates.append("display_name = ?")
        params.append(cleaned)

    if body.ui_mode is not None:
        updates.append("ui_mode = ?")
        params.append(body.ui_mode)
        if body.allowed_kinds is None:
            default_kinds = (
                ["MOVIE", "SERIES"]
                if body.ui_mode == "senior_tv"
                else ["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"]
            )
            updates.append("allowed_kinds_json = ?")
            params.append(json.dumps(default_kinds))

    if body.allowed_kinds is not None:
        valid_kinds = [
            k.strip().upper()
            for k in body.allowed_kinds
            if k.strip().upper() in ("MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA")
        ]
        if not valid_kinds:
            raise ApiError(400, "INVALID_KINDS", "Выберите хотя бы одну категорию")
        updates.append("allowed_kinds_json = ?")
        params.append(json.dumps(valid_kinds))

    if body.content_filters_summary is not None:
        updates.append("content_filters_summary = ?")
        params.append(body.content_filters_summary.strip())

    if body.preferred_languages is not None:
        cleaned_langs = normalize_lang_codes(body.preferred_languages)
        if not cleaned_langs:
            raise ApiError(400, "INVALID_LANGUAGES", "Выберите хотя бы один язык")
        updates.append("preferred_languages_json = ?")
        params.append(json.dumps(cleaned_langs, ensure_ascii=False))

    if body.require_ru_en_metadata is not None:
        updates.append("require_ru_en_metadata = ?")
        params.append(1 if body.require_ru_en_metadata else 0)

    if body.prefer_anime_original_no_subs is not None:
        updates.append("prefer_anime_original_no_subs = ?")
        params.append(1 if body.prefer_anime_original_no_subs else 0)

    if body.catalog_mode is not None:
        updates.append("catalog_mode = ?")
        params.append(body.catalog_mode)

    if updates:
        updates.append("updated_at = ?")
        params.append(now_iso())
        params.append(profile_id)
        await db.execute(
            f"UPDATE profiles SET {', '.join(updates)} WHERE profile_id = ?",
            params,
        )
        _invalidate_ram_cache(request)

    row = await db.fetchone("SELECT * FROM profiles WHERE profile_id = ?", (profile_id,))
    assert row is not None
    keys = row.keys()
    return {
        "profile_id": str(row["profile_id"]),
        "display_name": str(row["display_name"]),
        "ui_mode": str(row["ui_mode"]),
        "allowed_kinds": json.loads(str(row["allowed_kinds_json"])),
        "preferred_languages": _parse_profile_languages(row),
        "require_ru_en_metadata": bool(int(row["require_ru_en_metadata"])) if "require_ru_en_metadata" in keys and row["require_ru_en_metadata"] is not None else True,
        "prefer_anime_original_no_subs": bool(int(row["prefer_anime_original_no_subs"])) if "prefer_anime_original_no_subs" in keys and row["prefer_anime_original_no_subs"] is not None else False,
        "catalog_mode": str(row["catalog_mode"]) if ("catalog_mode" in keys and row["catalog_mode"] in ("playable_only", "smart", "all")) else "smart",
        "content_filters_summary": str(row["content_filters_summary"]),
        "updated_at": str(row["updated_at"]),
    }


@router.get("/settings/content-filter")
async def get_web_content_filter_settings(request: Request) -> dict[str, Any]:
    """Return global harvester language/popularity ingestion rules and available language options."""
    db = request.app.state.db
    cfg = await get_harvester_content_filter(db)
    return {
        **cfg,
        "available_languages": AVAILABLE_LANGUAGE_OPTIONS,
    }


@router.put("/settings/content-filter")
async def put_web_content_filter_settings(
    body: ContentFilterSettingsRequest,
    request: Request,
) -> dict[str, Any]:
    """Update global harvester language/popularity ingestion rules in app_settings."""
    db = request.app.state.db
    saved = await save_harvester_content_filter(
        db,
        {
            "allowed_languages": body.allowed_languages,
            "excluded_languages": body.excluded_languages,
            "min_vote_count": body.min_vote_count,
            "min_popularity": body.min_popularity,
            "require_ru_en_metadata": body.require_ru_en_metadata,
        },
        updated_at=now_iso(),
    )
    _invalidate_ram_cache(request)
    return {
        **saved,
        "available_languages": AVAILABLE_LANGUAGE_OPTIONS,
    }


@router.delete("/profiles/{profile_id}")
async def delete_web_profile(profile_id: str, request: Request) -> dict[str, Any]:
    db = request.app.state.db
    await _require_profile(request, profile_id)
    count_row = await db.fetchone("SELECT COUNT(*) AS cnt FROM profiles")
    if not count_row or int(count_row["cnt"]) <= 1:
        raise ApiError(400, "LAST_PROFILE", "Нельзя удалить последний оставшийся профиль")

    fallback = await db.fetchone(
        "SELECT profile_id FROM profiles WHERE profile_id != ? ORDER BY CASE WHEN ui_mode = 'web_full' THEN 0 ELSE 1 END, created_at ASC LIMIT 1",
        (profile_id,),
    )
    assert fallback is not None
    fallback_pid = str(fallback["profile_id"])
    now = now_iso()

    # Reassign devices & paired_devices to fallback profile before deleting (devices.profile_id is ON DELETE RESTRICT)
    await db.execute(
        "UPDATE devices SET profile_id = ?, updated_at = ? WHERE profile_id = ?",
        (fallback_pid, now, profile_id),
    )
    await db.execute(
        "UPDATE paired_devices SET profile_id = ?, updated_at = ? WHERE profile_id = ?",
        (fallback_pid, now, profile_id),
    )
    await db.execute("DELETE FROM profiles WHERE profile_id = ?", (profile_id,))
    return {
        "deleted": True,
        "profile_id": profile_id,
        "reassigned_to_profile_id": fallback_pid,
    }


@router.get("/profiles/{profile_id}/title-prefs/{title_id}")
async def get_profile_title_pref(
    profile_id: str,
    title_id: str,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    await _require_profile(request, profile_id)
    row = await db.fetchone(
        """
        SELECT *
        FROM profile_title_prefs
        WHERE profile_id = ? AND title_id = ?
        """,
        (profile_id, title_id),
    )
    if row is None:
        return {
            "profile_id": profile_id,
            "title_id": title_id,
            "studio_name": None,
            "audio_type": "DUB",
            "max_height": 1080,
            "preferred_transport": None,
            "preferred_source_id": None,
            "preferred_info_hash": None,
            "prefer_transcode": False,
            "updated_at": None,
        }
    keys = row.keys()
    return {
        "profile_id": profile_id,
        "title_id": title_id,
        "studio_name": row["studio_name"],
        "audio_type": str(row["audio_type"]),
        "max_height": int(row["max_height"]),
        "preferred_transport": row["preferred_transport"] if "preferred_transport" in keys else None,
        "preferred_source_id": row["preferred_source_id"] if "preferred_source_id" in keys else None,
        "preferred_info_hash": row["preferred_info_hash"] if "preferred_info_hash" in keys else None,
        "prefer_transcode": bool(int(row["prefer_transcode"] or 0)) if "prefer_transcode" in keys else False,
        "updated_at": str(row["updated_at"]),
    }


@router.put("/profiles/{profile_id}/title-prefs/{title_id}")
async def put_profile_title_pref(
    profile_id: str,
    title_id: str,
    body: TitlePrefPutRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    await _require_profile(request, profile_id)
    title_id = (
        await materialize_title_if_needed(
            db,
            request.app.state.provider_registry,
            request.app.state.image_cache,
            getattr(request.app.state, "transient_catalog", None),
            title_id,
        )
        or title_id
    )
    exists = await db.fetchone("SELECT 1 FROM titles WHERE title_id = ?", (title_id,))
    if exists is None:
        raise ApiError(404, "TITLE_NOT_FOUND", f"Тайтл '{title_id}' не найден")

    now = now_iso()
    cleaned_studio = body.studio_name.strip() if body.studio_name and body.studio_name.strip() else None
    cleaned_source_id = body.preferred_source_id.strip() if body.preferred_source_id and body.preferred_source_id.strip() else None
    cleaned_info_hash = body.preferred_info_hash.strip().lower() if body.preferred_info_hash and body.preferred_info_hash.strip() else None
    prefer_transcode_int = (1 if body.prefer_transcode else 0) if body.prefer_transcode is not None else None

    await db.execute(
        """
        INSERT INTO profile_title_prefs (
            profile_id, title_id, studio_name, audio_type, max_height,
            preferred_transport, preferred_source_id, preferred_info_hash, prefer_transcode,
            updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 0), ?)
        ON CONFLICT(profile_id, title_id) DO UPDATE SET
            studio_name = COALESCE(excluded.studio_name, profile_title_prefs.studio_name),
            audio_type = excluded.audio_type,
            max_height = excluded.max_height,
            preferred_transport = COALESCE(excluded.preferred_transport, profile_title_prefs.preferred_transport),
            preferred_source_id = COALESCE(excluded.preferred_source_id, profile_title_prefs.preferred_source_id),
            preferred_info_hash = COALESCE(excluded.preferred_info_hash, profile_title_prefs.preferred_info_hash),
            prefer_transcode = CASE WHEN ? IS NULL THEN profile_title_prefs.prefer_transcode ELSE ? END,
            updated_at = excluded.updated_at
        """,
        (
            profile_id,
            title_id,
            cleaned_studio,
            body.audio_type,
            body.max_height,
            body.preferred_transport,
            cleaned_source_id,
            cleaned_info_hash,
            prefer_transcode_int,
            now,
            prefer_transcode_int,
            prefer_transcode_int,
        ),
    )
    saved = await db.fetchone(
        "SELECT * FROM profile_title_prefs WHERE profile_id = ? AND title_id = ?",
        (profile_id, title_id),
    )
    keys = saved.keys() if saved is not None else ()
    return {
        "profile_id": profile_id,
        "title_id": title_id,
        "studio_name": saved["studio_name"] if saved is not None else cleaned_studio,
        "audio_type": str(saved["audio_type"]) if saved is not None else body.audio_type,
        "max_height": int(saved["max_height"]) if saved is not None else body.max_height,
        "preferred_transport": saved["preferred_transport"] if saved is not None and "preferred_transport" in keys else body.preferred_transport,
        "preferred_source_id": saved["preferred_source_id"] if saved is not None and "preferred_source_id" in keys else cleaned_source_id,
        "preferred_info_hash": saved["preferred_info_hash"] if saved is not None and "preferred_info_hash" in keys else cleaned_info_hash,
        "prefer_transcode": bool(int(saved["prefer_transcode"] or 0)) if saved is not None and "prefer_transcode" in keys else bool(body.prefer_transcode or False),
        "updated_at": now,
    }


@router.get("/profiles/{profile_id}/history")
async def get_profile_history(profile_id: str, request: Request) -> dict[str, Any]:
    db = request.app.state.db
    prof = await _require_profile(request, profile_id)
    rows = await db.fetchall(
        """
        SELECT pts.title_id, pts.watch_state, pts.web_list_status, pts.user_rating,
               pts.current_episode_id, pts.completed_at, pts.last_watched_at, pts.updated_at,
               t.title, t.type, t.content_kind, t.year, t.seasons_count, t.poster_url, t.genres_label
        FROM profile_title_state pts
        JOIN titles t ON t.title_id = pts.title_id
        WHERE pts.profile_id = ?
          AND pts.watch_state != 'UNWATCHED'
        ORDER BY pts.updated_at DESC
        LIMIT 80
        """,
        (profile_id,),
    )
    stop_rows = await db.fetchall(
        "SELECT filter_code FROM profile_stop_filters WHERE profile_id = ? ORDER BY filter_code",
        (profile_id,),
    )
    return {
        "profile_id": profile_id,
        "display_name": str(prof["display_name"]),
        "onboarding_completed": bool(prof["onboarding_completed"]),
        "profile_confidence": float(prof["profile_confidence"]),
        "content_filters_summary": str(prof["content_filters_summary"]),
        "stop_filters": [str(r["filter_code"]) for r in stop_rows],
        "items": [dict(r) for r in rows],
    }


@router.post("/profiles/{profile_id}/mark-watched")
async def curator_mark_watched(
    profile_id: str,
    body: MarkWatchedRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    settings = request.app.state.settings
    await _require_profile(request, profile_id)

    title = await db.fetchone(
        "SELECT title_id, type, series_status, title FROM titles WHERE title_id = ?",
        (body.title_id,),
    )
    if title is None:
        raise ApiError(404, "TITLE_NOT_FOUND", f"Тайтл '{body.title_id}' не найден")

    episodes = await db.fetchall(
        """
        SELECT episode_id, season_number, episode_number, duration_sec
        FROM episodes
        WHERE title_id = ?
        ORDER BY season_number ASC, episode_number ASC
        """,
        (body.title_id,),
    )
    if not episodes:
        raise ApiError(400, "NO_EPISODES", "У тайтла нет серий для разметки")

    now_dt = utc_now()
    now_str = now_iso()

    is_movie = str(title["type"]) == "MOVIE"
    to_mark: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []

    if is_movie or body.mark_full_title or (body.up_to_season is None and body.up_to_episode is None):
        to_mark = [dict(e) for e in episodes]
    else:
        target_s = body.up_to_season if body.up_to_season is not None else 1
        target_e = body.up_to_episode if body.up_to_episode is not None else 9999
        for e in episodes:
            s_num = int(e["season_number"])
            e_num = int(e["episode_number"])
            if s_num < target_s or (s_num == target_s and e_num <= target_e):
                to_mark.append(dict(e))
            else:
                remaining.append(dict(e))
        if not to_mark:
            raise ApiError(
                400,
                "INVALID_EPISODE_RANGE",
                "Указанный диапазон сезонов/серий не содержит ни одной серии",
            )

    marked_ids: list[str] = []
    for ep in to_mark:
        ep_id = str(ep["episode_id"])
        dur = int(ep["duration_sec"] or 0)
        await db.execute(
            """
            INSERT INTO watch_progress (
                profile_id, title_id, episode_id, season_number, episode_number,
                position_sec, duration_sec, is_completed, is_rewatch, source,
                updated_at, server_received_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, 'CURATOR_ADMIN', ?, ?)
            ON CONFLICT(profile_id, title_id, episode_id) DO UPDATE SET
                position_sec = excluded.position_sec,
                duration_sec = excluded.duration_sec,
                is_completed = 1,
                is_rewatch = 0,
                source = 'CURATOR_ADMIN',
                updated_at = excluded.updated_at,
                server_received_at = excluded.server_received_at
            """,
            (
                profile_id,
                body.title_id,
                ep_id,
                int(ep["season_number"]),
                int(ep["episode_number"]),
                dur,
                dur,
                now_str,
                now_str,
            ),
        )
        marked_ids.append(ep_id)

    if remaining:
        next_ep = remaining[0]
        next_ep_id = str(next_ep["episode_id"])
        new_watch_state = "IN_PROGRESS"
        new_web_list = "WATCHING"
        # Queue next episode at position 0 with CURATOR_ADMIN so TV progress_overrides receives it
        await db.execute(
            """
            INSERT INTO watch_progress (
                profile_id, title_id, episode_id, season_number, episode_number,
                position_sec, duration_sec, is_completed, is_rewatch, source,
                updated_at, server_received_at
            ) VALUES (?, ?, ?, ?, ?, 0, ?, 0, 0, 'CURATOR_ADMIN', ?, ?)
            ON CONFLICT(profile_id, title_id, episode_id) DO UPDATE SET
                position_sec = 0,
                is_completed = 0,
                source = 'CURATOR_ADMIN',
                updated_at = excluded.updated_at,
                server_received_at = excluded.server_received_at
            """,
            (
                profile_id,
                body.title_id,
                next_ep_id,
                int(next_ep["season_number"]),
                int(next_ep["episode_number"]),
                int(next_ep["duration_sec"] or 0),
                now_str,
                now_str,
            ),
        )
        completed_at = None
    else:
        next_ep_id = None
        new_watch_state = (
            "WAITING_NEW_SEASON"
            if (not is_movie and str(title["series_status"]) == "ONGOING")
            else "WATCHED"
        )
        new_web_list = "COMPLETED"
        completed_at = now_str

    await db.execute(
        """
        INSERT INTO profile_title_state (
            profile_id, title_id, watch_state, web_list_status,
            current_episode_id, new_episode_id, user_rating,
            completed_at, last_watched_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
        ON CONFLICT(profile_id, title_id) DO UPDATE SET
            watch_state = excluded.watch_state,
            web_list_status = excluded.web_list_status,
            current_episode_id = excluded.current_episode_id,
            new_episode_id = NULL,
            user_rating = COALESCE(excluded.user_rating, profile_title_state.user_rating),
            completed_at = COALESCE(excluded.completed_at, profile_title_state.completed_at),
            last_watched_at = excluded.last_watched_at,
            updated_at = excluded.updated_at
        """,
        (
            profile_id,
            body.title_id,
            new_watch_state,
            new_web_list,
            next_ep_id,
            body.rating,
            completed_at,
            now_str,
            now_str,
        ),
    )

    # Update recommendation taste weights
    if body.rating == "LIKED":
        delta = 3.0
    elif body.rating == "DISLIKED":
        delta = -3.5
    else:
        delta = 1.0
    await apply_title_event_delta(
        db,
        profile_id,
        body.title_id,
        delta,
        now=now_dt,
        half_life_days=settings.decay_half_life_days,
    )

    if body.rating in ("LIKED", "DISLIKED"):
        await db.execute(
            """
            INSERT INTO survey_responses (
                profile_id, title_id, trigger, step1_choice, step2_reason_code,
                studio_name, auto_dismissed, created_at
            ) VALUES (?, ?, 'CURATOR_MARK', ?, NULL, NULL, 0, ?)
            """,
            (profile_id, body.title_id, body.rating, now_str),
        )

    sync_res = await ws_manager.send_sync_now(
        db, profile_id, scopes=["HOME", "WATCHED"]
    )
    return {
        "profile_id": profile_id,
        "title_id": body.title_id,
        "watch_state": new_watch_state,
        "marked_episodes_count": len(marked_ids),
        "next_episode_id": next_ep_id,
        "rating": body.rating,
        "sync_command_id": sync_res["command_id"],
        "tv_notified": sync_res["delivered"],
    }


@router.post("/profiles/{profile_id}/onboarding/reset")
async def reset_profile_onboarding(profile_id: str, request: Request) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    await _require_profile(request, profile_id)
    now_str = now_iso()

    await db.execute(
        """
        UPDATE profiles
        SET onboarding_completed = 0,
            onboarding_version = NULL,
            profile_confidence = 0.15,
            completed_since_last_survey = 0,
            updated_at = ?
        WHERE profile_id = ?
        """,
        (now_str, profile_id),
    )
    await db.execute(
        "DELETE FROM onboarding_submissions WHERE profile_id = ?",
        (profile_id,),
    )
    sync_res = await ws_manager.send_sync_now(db, profile_id, scopes=["HOME"])
    return {
        "profile_id": profile_id,
        "onboarding_completed": False,
        "sync_command_id": sync_res["command_id"],
    }


# ---------------------------------------------------------------------------
# Diagnostics, Sources & IPTV Management
# ---------------------------------------------------------------------------


@router.get("/diagnostics")
async def get_diagnostics(
    request: Request,
    device_id: str | None = Query(default=None),
    event_type: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    db = request.app.state.db
    clauses: list[str] = []
    params: list[Any] = []
    if device_id:
        clauses.append("d.device_id = ?")
        params.append(device_id)
    if event_type in ("PLAYBACK_ERROR", "PLAYBACK_RECOVERY"):
        clauses.append("d.event_type = ?")
        params.append(event_type)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    rows = await db.fetchall(
        f"""
        SELECT d.id, d.device_id, d.profile_id, d.event_type, d.title_id,
               t.title AS title_name, d.episode_id, d.reason_or_code,
               d.http_status, d.attempt, d.resolution_height, d.created_at
        FROM playback_diagnostics d
        LEFT JOIN titles t ON t.title_id = d.title_id
        {where_sql}
        ORDER BY d.created_at DESC, d.id DESC
        LIMIT ?
        """,
        params,
    )
    return {"items": [dict(r) for r in rows]}


def _normalize_roles(raw_roles: list[str] | None, provider_key: str) -> list[str]:
    if raw_roles is not None:
        cleaned = [
            str(r).strip().lower()
            for r in raw_roles
            if str(r).strip().lower() in VALID_SOURCE_ROLES
        ]
        if cleaned:
            return list(dict.fromkeys(cleaned))
    meta = PROVIDER_CATALOG_META.get(provider_key, {})
    defaults = meta.get("default_roles")
    if isinstance(defaults, list) and defaults:
        return [str(r) for r in defaults if str(r) in VALID_SOURCE_ROLES]
    return ["catalog"]


def _mask_source_config_secrets(cfg: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of source config with API keys, tokens, passwords and auth headers masked."""
    out: dict[str, Any] = {}
    for k, v in (cfg or {}).items():
        if str(k).startswith("_"):
            continue
        k_low = str(k).strip().lower()
        if k_low in _SECRET_CONFIG_KEYS:
            out[k] = MASKED_SECRET_SENTINEL if (v is not None and str(v).strip()) else ""
        elif k_low == "headers" and isinstance(v, dict):
            masked_hdrs: dict[str, Any] = {}
            for hk, hv in v.items():
                if str(hk).strip().lower() in _SECRET_HEADER_NAMES and str(hv or "").strip():
                    masked_hdrs[str(hk)] = MASKED_SECRET_SENTINEL
                else:
                    masked_hdrs[str(hk)] = hv
            out[k] = masked_hdrs
        else:
            out[k] = v
    return out


def _preserve_masked_secrets(
    incoming: dict[str, Any],
    existing: dict[str, Any],
) -> dict[str, Any]:
    """If incoming config submits MASKED_SECRET_SENTINEL, preserve the existing stored secret."""
    merged = dict(incoming or {})
    for k in list(merged.keys()):
        k_low = str(k).strip().lower()
        val = merged[k]
        if k_low in _SECRET_CONFIG_KEYS and val == MASKED_SECRET_SENTINEL:
            if k in existing:
                merged[k] = existing[k]
            else:
                merged.pop(k, None)
        elif k_low == "headers" and isinstance(val, dict):
            old_hdrs = existing.get("headers") if isinstance(existing.get("headers"), dict) else {}
            restored_hdrs: dict[str, Any] = {}
            for hk, hv in val.items():
                if hv == MASKED_SECRET_SENTINEL and hk in old_hdrs:
                    restored_hdrs[hk] = old_hdrs[hk]
                elif hv != MASKED_SECRET_SENTINEL:
                    restored_hdrs[hk] = hv
            merged[k] = restored_hdrs
    return merged


def _validate_source_url(url: str, provider_key: str, *, allow_private_global: bool) -> str:
    cleaned = url.strip()
    if not cleaned:
        return ""
    # Self-hosted LAN bridges, playlists and custom endpoints explicitly configured by curator are allowed on private IPs
    allow_lan = allow_private_global or provider_key in (
        "lampac_bridge",
        "stremio_addon",
        "online_extractors",
        "playlist_provider",
        "custom_http",
        "torznab",
        "jacred",
        "torrent_rss",
    )
    validate_upstream_url(cleaned, allow_private=allow_lan)
    return cleaned


def _validate_template_url(template: str, provider_key: str, *, allow_private_global: bool) -> str:
    cleaned = template.strip()
    if not cleaned:
        return ""
    sample_rendered = render_url_template(
        cleaned,
        {
            "query": "test",
            "imdb_id": "tt0137523",
            "tmdb_id": 550,
            "year": 2024,
            "page": 1,
            "season": 1,
            "episode": 1,
            "external_id": "1",
        },
    )
    _validate_source_url(sample_rendered, provider_key, allow_private_global=allow_private_global)
    return cleaned


def _normalize_url_list(
    raw_urls: Any,
    provider_key: str,
    *,
    allow_private_global: bool,
) -> list[str]:
    if raw_urls is None:
        return []
    if isinstance(raw_urls, str):
        items = [u.strip() for u in re.split(r"[\n,;]+", raw_urls) if u.strip()]
    elif isinstance(raw_urls, list):
        items = [str(u).strip() for u in raw_urls if str(u).strip()]
    else:
        return []
    cleaned_list: list[str] = []
    seen: set[str] = set()
    for u in items[:10]:
        if provider_key == "custom_http" and "{" in u and "}" in u:
            valid = _validate_template_url(u, provider_key, allow_private_global=allow_private_global)
        else:
            valid = _validate_source_url(u, provider_key, allow_private_global=allow_private_global)
        if valid and valid not in seen:
            seen.add(valid)
            cleaned_list.append(valid)
    return cleaned_list


def _normalize_source_config(
    raw_cfg: dict[str, Any],
    provider_key: str,
    *,
    rezka_url: str | None = None,
    fallback_urls: list[str] | None = None,
    rezka_fallback_urls: list[str] | None = None,
    allow_private_global: bool,
) -> dict[str, Any]:
    cfg = {k: v for k, v in dict(raw_cfg).items() if not str(k).startswith("_")}
    if rezka_url is not None:
        cfg["rezka_url"] = rezka_url.strip()
    if fallback_urls is not None:
        cfg["fallback_urls"] = fallback_urls
    if rezka_fallback_urls is not None:
        cfg["rezka_fallback_urls"] = rezka_fallback_urls
    for url_key in (
        "lampac_url",
        "aniliberty_url",
        "rezka_url",
        "rezka_mirror",
        "manifest_url",
        "playlist_url",
        "xtream_url",
    ):
        val = cfg.get(url_key)
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned:
                cfg[url_key] = _validate_source_url(
                    cleaned, provider_key, allow_private_global=allow_private_global
                )
            elif url_key in ("rezka_url", "playlist_url", "xtream_url"):
                cfg[url_key] = ""
    for tpl_key in ("catalog_url_template", "search_url_template", "stream_url_template"):
        val = cfg.get(tpl_key)
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned:
                cfg[tpl_key] = _validate_template_url(
                    cleaned, provider_key, allow_private_global=allow_private_global
                )
            else:
                cfg[tpl_key] = ""
    for list_key in ("fallback_urls", "aniliberty_fallback_urls", "rezka_fallback_urls"):
        if list_key in cfg and cfg[list_key] is not None:
            cfg[list_key] = _normalize_url_list(
                cfg[list_key], provider_key, allow_private_global=allow_private_global
            )
    if "rezka_url" in cfg:
        cfg.pop("rezka_mirror", None)
    return cfg


def _serialize_source_row(r: Any, registry: Any, *, mask_secrets: bool = True) -> dict[str, Any]:
    pkey = str(r["provider_key"])
    keys = r.keys()
    try:
        cfg = json.loads(str(r["config_json"] or "{}"))
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}
    if pkey == "online_extractors":
        cfg.setdefault("aniliberty_url", "https://aniliberty.top/api/v1")
        cfg.setdefault("rezka_url", str(cfg.get("rezka_mirror") or "").strip())
        cfg.setdefault("fallback_urls", cfg.get("aniliberty_fallback_urls") or [])
        cfg.setdefault("rezka_fallback_urls", [])
    if mask_secrets:
        cfg = _mask_source_config_secrets(cfg)
    try:
        kinds = json.loads(str(r["content_kinds_json"] or "[]"))
    except Exception:
        kinds = []
    roles: list[str]
    if "roles_json" in keys and r["roles_json"]:
        try:
            parsed_roles = json.loads(str(r["roles_json"]))
            roles = _normalize_roles(parsed_roles if isinstance(parsed_roles, list) else None, pkey)
        except Exception:
            roles = _normalize_roles(None, pkey)
    else:
        roles = _normalize_roles(None, pkey)
    prov = registry.get(pkey)
    extra_caps: dict[str, Any] = {}
    if prov is not None and hasattr(prov, "capabilities_status"):
        try:
            extra_caps = dict(prov.capabilities_status())
        except Exception:
            extra_caps = {}
    prio = int(r["priority"])
    cat_prio = (
        int(r["catalog_priority"])
        if "catalog_priority" in keys and r["catalog_priority"] is not None
        else prio
    )
    stream_prio = (
        int(r["stream_priority"])
        if "stream_priority" in keys and r["stream_priority"] is not None
        else prio
    )
    return {
        "source_id": str(r["source_id"]),
        "name": str(r["name"]),
        "provider_key": pkey,
        "base_url": r["base_url"],
        "content_kinds": kinds,
        "roles": roles,
        "config": cfg,
        "enabled": bool(r["enabled"]),
        "priority": prio,
        "catalog_priority": cat_prio,
        "stream_priority": stream_prio,
        "cookies_status": str(r["cookies_status"]),
        "last_sync_at": r["last_sync_at"],
        "last_error": r["last_error"],
        "titles_count": int(r["titles_count"] or 0) if "titles_count" in keys else 0,
        "is_metadata_only": bool(prov.is_metadata_only) if prov is not None else False,
        "capabilities": extra_caps,
        "proxy_mode": (
            str(r["proxy_mode"])
            if "proxy_mode" in keys and r["proxy_mode"] in ("direct", "proxy", "auto_fallback")
            else "direct"
        ),
        "proxy_profile_id": (
            str(r["proxy_profile_id"])
            if "proxy_profile_id" in keys and r["proxy_profile_id"]
            else None
        ),
        "proxy_media": (
            bool(int(r["proxy_media"]))
            if "proxy_media" in keys and r["proxy_media"] is not None
            else False
        ),
    }


def _invalidate_ram_cache(request: Request, *, title_id: str | None = None) -> None:
    cache = getattr(request.app.state, "ram_cache", None)
    if cache is not None:
        try:
            cache.clear()
        except Exception:
            pass
    vcache = getattr(request.app.state, "variant_pool_cache", None)
    if vcache is not None:
        try:
            if title_id:
                vcache.invalidate_prefix(f"pool:{title_id}:")
            else:
                vcache.clear()
        except Exception:
            pass


@router.get("/sources")
async def list_sources(request: Request) -> dict[str, Any]:
    db = request.app.state.db
    registry = request.app.state.provider_registry
    rows = await db.fetchall(
        """
        SELECT s.*,
               (SELECT COUNT(*) FROM titles t WHERE t.source_id = s.source_id) AS titles_count
        FROM sources s
        ORDER BY COALESCE(s.catalog_priority, s.priority) ASC, s.priority ASC, s.name ASC
        """
    )
    return {
        "sources": [_serialize_source_row(r, registry) for r in rows],
        "provider_types": PROVIDER_CATALOG_META,
    }


@router.post("/sources")
async def create_source(
    body: SourceCreateRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    registry = request.app.state.provider_registry
    allow_priv = request.app.state.settings.allow_private_upstream

    provider = registry.get(body.provider_key)
    if provider is None:
        raise ApiError(400, "UNKNOWN_PROVIDER", f"Неизвестный провайдер '{body.provider_key}'")

    cleaned_url = _validate_source_url(
        body.base_url or "", body.provider_key, allow_private_global=allow_priv
    )
    cfg = _normalize_source_config(
        body.config or {},
        body.provider_key,
        rezka_url=body.rezka_url,
        fallback_urls=body.fallback_urls,
        rezka_fallback_urls=body.rezka_fallback_urls,
        allow_private_global=allow_priv,
    )

    meta = PROVIDER_CATALOG_META.get(body.provider_key, {})
    kinds = body.content_kinds or meta.get("default_kinds") or ["MOVIE", "SERIES"]
    roles = _normalize_roles(body.roles, body.provider_key)
    source_id = f"src_{body.provider_key}_{secrets.token_hex(3)}"
    now = now_iso()
    cat_prio = body.catalog_priority if body.catalog_priority is not None else body.priority
    stream_prio = body.stream_priority if body.stream_priority is not None else body.priority

    proxy_profile_id: str | None = None
    if body.proxy_profile_id and body.proxy_profile_id.strip():
        pid_clean = body.proxy_profile_id.strip()
        p_exists = await db.fetchone(
            "SELECT id FROM proxy_profiles WHERE id = ?", (pid_clean,)
        )
        if p_exists is None:
            raise ApiError(404, "PROXY_NOT_FOUND", f"Профиль прокси '{pid_clean}' не найден")
        proxy_profile_id = pid_clean

    await db.execute(
        """
        INSERT INTO sources (
            source_id, name, provider_key, base_url, content_kinds_json, roles_json,
            enabled, priority, catalog_priority, stream_priority,
            sync_interval_min, config_json, cookies_status,
            proxy_mode, proxy_profile_id, proxy_media,
            last_sync_at, last_error, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 720, ?, 'OK', ?, ?, ?, NULL, NULL, ?, ?)
        """,
        (
            source_id,
            body.name.strip(),
            body.provider_key,
            cleaned_url or None,
            json.dumps(kinds),
            json.dumps(roles),
            1 if body.enabled else 0,
            body.priority,
            cat_prio,
            stream_prio,
            json.dumps(cfg, ensure_ascii=False),
            body.proxy_mode,
            proxy_profile_id,
            1 if body.proxy_media else 0,
            now,
            now,
        ),
    )
    await db.execute("DELETE FROM stream_cache")
    _invalidate_ram_cache(request)
    row = await db.fetchone("SELECT * FROM sources WHERE source_id = ?", (source_id,))
    assert row is not None
    return _serialize_source_row(row, registry)


@router.get("/sources/export")
async def export_sources_config(
    request: Request,
    include_proxies: bool = Query(default=True),
) -> dict[str, Any]:
    """Export all configured non-demo sources as a sanitized JSON bundle (secrets masked)."""
    db = request.app.state.db
    registry = request.app.state.provider_registry
    rows = await db.fetchall(
        """
        SELECT * FROM sources
        WHERE provider_key != 'seed_demo'
        ORDER BY COALESCE(catalog_priority, priority) ASC, priority ASC, name ASC
        """
    )
    exported_sources: list[dict[str, Any]] = []
    for r in rows:
        item = _serialize_source_row(r, registry, mask_secrets=True)
        exported_sources.append(
            {
                "source_id": item["source_id"],
                "name": item["name"],
                "provider_key": item["provider_key"],
                "base_url": item["base_url"],
                "content_kinds": item["content_kinds"],
                "roles": item["roles"],
                "enabled": item["enabled"],
                "priority": item["priority"],
                "catalog_priority": item["catalog_priority"],
                "stream_priority": item["stream_priority"],
                "proxy_mode": item["proxy_mode"],
                "proxy_profile_id": item["proxy_profile_id"],
                "proxy_media": item["proxy_media"],
                "config": item["config"],
            }
        )

    proxy_profiles_out: list[dict[str, Any]] = []
    if include_proxies:
        try:
            p_rows = await db.fetchall(
                "SELECT id, name, proxy_url, enabled, is_default FROM proxy_profiles ORDER BY is_default DESC, name ASC"
            )
            for pr in p_rows:
                proxy_profiles_out.append(
                    {
                        "id": str(pr["id"]),
                        "name": str(pr["name"]),
                        "proxy_url_masked": mask_proxy_url(str(pr["proxy_url"] or "")),
                        "enabled": bool(int(pr["enabled"])),
                        "is_default": bool(int(pr["is_default"])),
                    }
                )
        except Exception:
            proxy_profiles_out = []

    return {
        "schema_version": 2,
        "exported_at": now_iso(),
        "secrets_masked": True,
        "sources": exported_sources,
        "proxy_profiles": proxy_profiles_out,
    }


@router.post("/sources/import")
async def import_sources_config(
    body: SourcesImportRequest,
    request: Request,
) -> dict[str, Any]:
    """Import sources from a JSON bundle, validating URLs/provider keys and preserving existing secrets."""
    db = request.app.state.db
    registry = request.app.state.provider_registry
    allow_priv = request.app.state.settings.allow_private_upstream

    created = 0
    updated = 0
    skipped = 0
    errors: list[str] = []
    imported_ids: list[str] = []
    now = now_iso()

    for idx, raw_item in enumerate(body.sources):
        if not isinstance(raw_item, dict):
            errors.append(f"Элемент #{idx + 1}: неверный формат объекта")
            continue
        pkey = str(raw_item.get("provider_key") or "").strip()
        if pkey == "seed_demo" or pkey not in PROVIDER_CATALOG_META or registry.get(pkey) is None:
            errors.append(f"Элемент #{idx + 1}: неподдерживаемый провайдер '{pkey}'")
            continue
        name = str(raw_item.get("name") or "").strip()[:120]
        if not name:
            errors.append(f"Элемент #{idx + 1}: пустое название источника")
            continue

        raw_sid = str(raw_item.get("source_id") or "").strip()
        existing = None
        if raw_sid:
            existing = await db.fetchone("SELECT * FROM sources WHERE source_id = ?", (raw_sid,))
        if existing is None:
            existing = await db.fetchone(
                "SELECT * FROM sources WHERE provider_key = ? AND lower(name) = lower(?) LIMIT 1",
                (pkey, name),
            )

        if existing is not None and body.mode == "skip_existing":
            skipped += 1
            continue

        try:
            raw_base = str(raw_item.get("base_url") or "").strip()
            cleaned_base = (
                _validate_source_url(raw_base, pkey, allow_private_global=allow_priv)
                if raw_base
                else ""
            )
            incoming_cfg = raw_item.get("config") if isinstance(raw_item.get("config"), dict) else {}
            if existing is not None:
                try:
                    existing_cfg = json.loads(str(existing["config_json"] or "{}"))
                    if not isinstance(existing_cfg, dict):
                        existing_cfg = {}
                except Exception:
                    existing_cfg = {}
                incoming_cfg = _preserve_masked_secrets(incoming_cfg, existing_cfg)
            else:
                # Strip literal masked placeholders on fresh insert
                incoming_cfg = _preserve_masked_secrets(incoming_cfg, {})

            cfg = _normalize_source_config(
                incoming_cfg,
                pkey,
                allow_private_global=allow_priv,
            )
        except Exception as exc:
            errors.append(f"'{name}': ошибка валидации URL/конфига ({exc})")
            continue

        meta = PROVIDER_CATALOG_META.get(pkey, {})
        raw_kinds = raw_item.get("content_kinds")
        kinds = (
            [str(k).strip().upper() for k in raw_kinds if str(k).strip()]
            if isinstance(raw_kinds, list) and raw_kinds
            else list(meta.get("default_kinds") or ["MOVIE", "SERIES"])
        )
        raw_roles = raw_item.get("roles")
        roles = _normalize_roles(raw_roles if isinstance(raw_roles, list) else None, pkey)

        try:
            prio = max(1, min(999, int(raw_item.get("priority", 50))))
        except Exception:
            prio = 50
        try:
            cat_prio = max(1, min(999, int(raw_item.get("catalog_priority", prio))))
        except Exception:
            cat_prio = prio
        try:
            stream_prio = max(1, min(999, int(raw_item.get("stream_priority", prio))))
        except Exception:
            stream_prio = prio

        enabled = bool(raw_item.get("enabled", True))
        proxy_mode = str(raw_item.get("proxy_mode") or "direct")
        if proxy_mode not in ("direct", "proxy", "auto_fallback"):
            proxy_mode = "direct"
        proxy_media = bool(raw_item.get("proxy_media", False))
        proxy_profile_id: str | None = None
        raw_ppid = str(raw_item.get("proxy_profile_id") or "").strip()
        if raw_ppid:
            p_exists = await db.fetchone("SELECT id FROM proxy_profiles WHERE id = ?", (raw_ppid,))
            if p_exists is not None:
                proxy_profile_id = raw_ppid

        if existing is not None:
            sid = str(existing["source_id"])
            await db.execute(
                """
                UPDATE sources
                SET name = ?, base_url = ?, content_kinds_json = ?, roles_json = ?,
                    enabled = ?, priority = ?, catalog_priority = ?, stream_priority = ?,
                    config_json = ?, proxy_mode = ?, proxy_profile_id = ?, proxy_media = ?,
                    updated_at = ?
                WHERE source_id = ?
                """,
                (
                    name,
                    cleaned_base or None,
                    json.dumps(kinds),
                    json.dumps(roles),
                    1 if enabled else 0,
                    prio,
                    cat_prio,
                    stream_prio,
                    json.dumps(cfg, ensure_ascii=False),
                    proxy_mode,
                    proxy_profile_id,
                    1 if proxy_media else 0,
                    now,
                    sid,
                ),
            )
            updated += 1
            imported_ids.append(sid)
        else:
            sid = (
                raw_sid
                if (raw_sid and re.fullmatch(r"[A-Za-z0-9._-]{3,64}", raw_sid) and raw_sid != "src_seed_demo")
                else f"src_{pkey}_{secrets.token_hex(3)}"
            )
            await db.execute(
                """
                INSERT INTO sources (
                    source_id, name, provider_key, base_url, content_kinds_json, roles_json,
                    enabled, priority, catalog_priority, stream_priority,
                    sync_interval_min, config_json, cookies_status,
                    proxy_mode, proxy_profile_id, proxy_media,
                    last_sync_at, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 720, ?, 'OK', ?, ?, ?, NULL, NULL, ?, ?)
                """,
                (
                    sid,
                    name,
                    pkey,
                    cleaned_base or None,
                    json.dumps(kinds),
                    json.dumps(roles),
                    1 if enabled else 0,
                    prio,
                    cat_prio,
                    stream_prio,
                    json.dumps(cfg, ensure_ascii=False),
                    proxy_mode,
                    proxy_profile_id,
                    1 if proxy_media else 0,
                    now,
                    now,
                ),
            )
            created += 1
            imported_ids.append(sid)

    if created or updated:
        await db.execute("DELETE FROM stream_cache")
        _invalidate_ram_cache(request)

    return {
        "ok": len(errors) == 0,
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "imported_source_ids": imported_ids,
        "errors": errors,
    }


@router.post("/catalog/deduplicate")
async def deduplicate_catalog_endpoint(
    request: Request,
    body: CatalogDeduplicateRequest | None = None,
) -> dict[str, Any]:
    """Find and merge duplicate titles in SQLite without losing watch progress, lists, or episodes."""
    db = request.app.state.db
    dry_run = bool(body.dry_run) if body is not None else False
    dedup = TitleDeduplicator()
    result = await dedup.deduplicate_database(db, dry_run=dry_run)
    if not dry_run and int(result.get("merged_titles") or 0) > 0:
        _invalidate_ram_cache(request)
    return {"ok": True, **result}


@router.patch("/sources/{source_id}")
async def patch_source(
    source_id: str,
    body: SourcePatchRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    registry = request.app.state.provider_registry
    allow_priv = request.app.state.settings.allow_private_upstream
    existing = await db.fetchone(
        "SELECT * FROM sources WHERE source_id = ?", (source_id,)
    )
    if existing is None:
        raise ApiError(404, "SOURCE_NOT_FOUND", f"Источник '{source_id}' не найден")

    pkey = str(existing["provider_key"])
    updates: list[str] = []
    params: list[Any] = []
    if body.name is not None:
        updates.append("name = ?")
        params.append(body.name.strip())
    if body.enabled is not None:
        updates.append("enabled = ?")
        params.append(1 if body.enabled else 0)
    if body.priority is not None:
        updates.append("priority = ?")
        params.append(body.priority)
    if body.catalog_priority is not None:
        updates.append("catalog_priority = ?")
        params.append(body.catalog_priority)
    if body.stream_priority is not None:
        updates.append("stream_priority = ?")
        params.append(body.stream_priority)
    if body.cookies_status is not None:
        updates.append("cookies_status = ?")
        params.append(body.cookies_status)
    if body.base_url is not None:
        cleaned_url = _validate_source_url(
            body.base_url, pkey, allow_private_global=allow_priv
        )
        updates.append("base_url = ?")
        params.append(cleaned_url or None)
    if body.content_kinds is not None:
        updates.append("content_kinds_json = ?")
        params.append(json.dumps(body.content_kinds))
    if body.roles is not None:
        roles = _normalize_roles(body.roles, pkey)
        updates.append("roles_json = ?")
        params.append(json.dumps(roles))
    if (
        body.config is not None
        or body.rezka_url is not None
        or body.fallback_urls is not None
        or body.rezka_fallback_urls is not None
    ):
        try:
            existing_cfg = json.loads(str(existing["config_json"] or "{}"))
            if not isinstance(existing_cfg, dict):
                existing_cfg = {}
        except Exception:
            existing_cfg = {}
        if body.config is not None:
            raw_cfg = _preserve_masked_secrets(dict(body.config), existing_cfg)
        else:
            raw_cfg = existing_cfg
        cfg = _normalize_source_config(
            raw_cfg,
            pkey,
            rezka_url=body.rezka_url,
            fallback_urls=body.fallback_urls,
            rezka_fallback_urls=body.rezka_fallback_urls,
            allow_private_global=allow_priv,
        )
        updates.append("config_json = ?")
        params.append(json.dumps(cfg, ensure_ascii=False))
    if body.proxy_mode is not None:
        updates.append("proxy_mode = ?")
        params.append(body.proxy_mode)
    if body.proxy_profile_id is not None:
        pid_clean = body.proxy_profile_id.strip()
        if pid_clean:
            p_exists = await db.fetchone(
                "SELECT id FROM proxy_profiles WHERE id = ?", (pid_clean,)
            )
            if p_exists is None:
                raise ApiError(404, "PROXY_NOT_FOUND", f"Профиль прокси '{pid_clean}' не найден")
            updates.append("proxy_profile_id = ?")
            params.append(pid_clean)
        else:
            updates.append("proxy_profile_id = NULL")
    if body.proxy_media is not None:
        updates.append("proxy_media = ?")
        params.append(1 if body.proxy_media else 0)

    if updates:
        updates.append("updated_at = ?")
        params.append(now_iso())
        params.append(source_id)
        await db.execute(
            f"UPDATE sources SET {', '.join(updates)} WHERE source_id = ?",
            params,
        )
        await db.execute("DELETE FROM stream_cache WHERE source_id = ?", (source_id,))
        _invalidate_ram_cache(request)

    row = await db.fetchone(
        """
        SELECT s.*,
               (SELECT COUNT(*) FROM titles t WHERE t.source_id = s.source_id) AS titles_count
        FROM sources s WHERE s.source_id = ?
        """,
        (source_id,),
    )
    assert row is not None
    if updates and bool(row["enabled"]) and pkey != "seed_demo":
        if (
            body.enabled is True
            or body.base_url is not None
            or body.config is not None
            or body.rezka_url is not None
            or body.fallback_urls is not None
            or body.rezka_fallback_urls is not None
            or body.content_kinds is not None
        ):
            schedule_source_sync(request.app, source_id)
    return _serialize_source_row(row, registry)


@router.delete("/sources/{source_id}")
async def delete_source(source_id: str, request: Request) -> dict[str, Any]:
    db = request.app.state.db
    existing = await db.fetchone(
        "SELECT source_id FROM sources WHERE source_id = ?", (source_id,)
    )
    if existing is None:
        raise ApiError(404, "SOURCE_NOT_FOUND", f"Источник '{source_id}' не найден")
    if source_id == "src_seed_demo":
        raise ApiError(409, "PROTECTED_SOURCE", "Демо-каталог нельзя удалить — его можно только отключить")
    titles_row = await db.fetchone(
        "SELECT COUNT(*) AS cnt FROM titles WHERE source_id = ?", (source_id,)
    )
    if titles_row and int(titles_row["cnt"]) > 0:
        raise ApiError(
            409,
            "SOURCE_IN_USE",
            "Источник используется сохранёнными тайтлами — отключите его вместо удаления",
        )
    await db.execute("DELETE FROM sources WHERE source_id = ?", (source_id,))
    _invalidate_ram_cache(request)
    return {"deleted": True, "source_id": source_id}


@router.post("/sources/{source_id}/test")
async def test_source_connection(source_id: str, request: Request) -> dict[str, Any]:
    db = request.app.state.db
    registry = request.app.state.provider_registry
    row = await db.fetchone("SELECT * FROM sources WHERE source_id = ?", (source_id,))
    if row is None:
        raise ApiError(404, "SOURCE_NOT_FOUND", f"Источник '{source_id}' не найден")
    provider = registry.get(str(row["provider_key"]))
    if provider is None:
        return {"ok": False, "source_id": source_id, "message": "Провайдер не зарегистрирован"}
    try:
        cfg = json.loads(str(row["config_json"] or "{}"))
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}

    proxy_policy = await resolve_source_proxy_policy(db, row)
    cfg["_proxy_policy"] = proxy_policy.to_config_dict()

    try:
        res = await asyncio.wait_for(
            provider.test_connection(base_url=row["base_url"], config=cfg),
            timeout=7.0,
        )
    except Exception as exc:
        res = {"ok": False, "message": f"Таймаут или ошибка: {exc}"}

    err_val = None if res.get("ok") else str(res.get("message") or "Ошибка проверки")[:300]
    await db.execute(
        "UPDATE sources SET last_error = ?, updated_at = ? WHERE source_id = ?",
        (err_val, now_iso(), source_id),
    )
    return {"source_id": source_id, "provider_key": str(row["provider_key"]), **res}


@router.post("/sources/metadata/sync")
async def sync_sources_metadata(
    body: MetadataSyncRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    registry = request.app.state.provider_registry
    image_cache = request.app.state.image_cache
    return await sync_metadata_catalog(
        db,
        registry,
        image_cache,
        catalog=body.catalog,
        query=body.query,
        limit=body.limit,
        cache_images=body.cache_images,
    )


class SourceSyncRequest(BaseModel):
    limit: int = Field(default=25, ge=1, le=25)
    content_kinds: list[str] | None = None


@router.post("/sources/{source_id}/sync")
async def sync_source_catalog_endpoint(
    source_id: str,
    request: Request,
    body: SourceSyncRequest | None = None,
) -> dict[str, Any]:
    db = request.app.state.db
    registry = request.app.state.provider_registry
    image_cache = request.app.state.image_cache
    limit = body.limit if body is not None else 25
    kinds = body.content_kinds if body is not None else None
    res = await sync_source_catalog(
        db,
        registry,
        image_cache,
        source_id,
        limit=limit,
        content_kinds=kinds,
    )
    _invalidate_ram_cache(request)
    return res


@router.post("/sources/stremio/validate")
async def validate_stremio_manifest_endpoint(
    body: StremioValidateRequest,
    request: Request,
) -> dict[str, Any]:
    """Validate a Stremio addon manifest.json, auto-detect name, stream support, and torrent warnings."""
    allow_priv = request.app.state.settings.allow_private_upstream
    cleaned_url = _validate_source_url(
        body.manifest_url, "stremio_addon", allow_private_global=allow_priv
    )
    if not cleaned_url:
        raise ApiError(400, "INVALID_URL", "Укажите URL манифеста manifest.json")
    registry = request.app.state.provider_registry
    prov = registry.get("stremio_addon")
    if not isinstance(prov, StremioAddonProvider):
        prov = StremioAddonProvider()
    try:
        return await asyncio.wait_for(prov.validate_manifest(cleaned_url), timeout=7.0)
    except asyncio.TimeoutError:
        return {
            "ok": False,
            "manifest_url": cleaned_url,
            "message": "Таймаут загрузки manifest.json",
        }


@router.post("/sources/{source_id}/test-search")
async def test_source_search_endpoint(
    source_id: str,
    body: SourceTestSearchRequest,
    request: Request,
) -> dict[str, Any]:
    """Run a quick inline test search against a single configured source."""
    db = request.app.state.db
    registry = request.app.state.provider_registry
    row = await db.fetchone("SELECT * FROM sources WHERE source_id = ?", (source_id,))
    if row is None:
        raise ApiError(404, "SOURCE_NOT_FOUND", f"Источник '{source_id}' не найден")
    provider = registry.get(str(row["provider_key"]))
    if provider is None:
        return {
            "ok": False,
            "source_id": source_id,
            "ping_ms": 0,
            "count": 0,
            "items": [],
            "message": "Провайдер не зарегистрирован",
        }
    try:
        cfg = json.loads(str(row["config_json"] or "{}"))
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}
    proxy_policy = await resolve_source_proxy_policy(db, row)
    cfg["_proxy_policy"] = proxy_policy.to_config_dict()
    t0 = time.perf_counter()
    try:
        items = await asyncio.wait_for(
            provider.search_catalog(
                body.query.strip(),
                body.kind,
                limit=8,
                base_url=row["base_url"],
                config=cfg,
            ),
            timeout=8.0,
        )
        ping_ms = int(round((time.perf_counter() - t0) * 1000))
        return {
            "ok": True,
            "source_id": source_id,
            "provider_key": str(row["provider_key"]),
            "ping_ms": ping_ms,
            "count": len(items),
            "items": [
                {
                    "title_id": it.title_id,
                    "title": it.title,
                    "original_title": it.original_title,
                    "year": int(it.year),
                    "content_kind": it.content_kind,
                    "type": it.type,
                    "rating": float(it.rating),
                    "poster_url": it.poster_source_url,
                    "episodes_count": len(it.episodes),
                }
                for it in items[:8]
            ],
        }
    except Exception as exc:
        ping_ms = int(round((time.perf_counter() - t0) * 1000))
        return {
            "ok": False,
            "source_id": source_id,
            "provider_key": str(row["provider_key"]),
            "ping_ms": ping_ms,
            "count": 0,
            "items": [],
            "message": str(exc),
        }


# ---------------------------------------------------------------------------
# Manual Title Release Match Candidates & Override ("Не тот тайтл?")
# ---------------------------------------------------------------------------


@router.get("/titles/{title_id}/match-candidates")
async def get_title_match_candidates(title_id: str, request: Request) -> dict[str, Any]:
    """Return top-10 scored release candidates across AniLiberty & HDRezka for manual rebinding."""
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

    title_row = await db.fetchone(
        """
        SELECT t.*,
               (SELECT COUNT(*) FROM episodes e WHERE e.title_id = t.title_id) AS episodes_count
        FROM titles t
        WHERE t.title_id = ?
        """,
        (tid,),
    )
    if title_row is None:
        raise ApiError(404, "TITLE_NOT_FOUND", f"Тайтл '{title_id}' не найден")

    ext = ext_to_dict(await get_title_external_ids(db, tid))
    src_row = await db.fetchone(
        """
        SELECT * FROM sources
        WHERE provider_key = 'online_extractors' AND enabled = 1
        ORDER BY COALESCE(stream_priority, priority) ASC, priority ASC
        LIMIT 1
        """
    )
    if src_row is None:
        src_row = await db.fetchone(
            "SELECT * FROM sources WHERE provider_key = 'online_extractors' LIMIT 1"
        )
    src_cfg: dict[str, Any] = {}
    src_base: str | None = None
    if src_row is not None:
        src_base = str(src_row["base_url"]) if src_row["base_url"] else None
        try:
            parsed = json.loads(str(src_row["config_json"] or "{}"))
            if isinstance(parsed, dict):
                src_cfg = parsed
        except Exception:
            src_cfg = {}
        proxy_policy = await resolve_source_proxy_policy(db, src_row)
        src_cfg["_proxy_policy"] = proxy_policy.to_config_dict()

    ctx = PlaybackContextDTO(
        title_id=tid,
        episode_id="",
        title=str(title_row["title"]),
        original_title=title_row["original_title"],
        romaji_title=title_row["romaji_title"],
        year=int(title_row["year"] or 0) or None,
        content_type=str(title_row["type"]),  # type: ignore[arg-type]
        content_kind=str(title_row["content_kind"]),  # type: ignore[arg-type]
        season_number=1,
        episode_number=1,
        episodes_count=int(title_row["episodes_count"] or 0) or None,
        external_ids=TitleExternalIdsDTO(
            title_id=tid,
            tmdb_id=ext.get("tmdb_id"),
            tmdb_media_type=ext.get("tmdb_media_type"),
            imdb_id=ext.get("imdb_id"),
            kp_id=ext.get("kp_id"),
            shikimori_id=ext.get("shikimori_id"),
            mal_id=ext.get("mal_id"),
            aniliberty_alias=ext.get("aniliberty_alias"),
            rezka_url=ext.get("rezka_url"),
            match_source=ext.get("match_source"),
            match_label=ext.get("match_label"),
            match_confidence=ext.get("match_confidence"),
        ),
        source_base_url=src_base,
        source_config=src_cfg,
    )

    provider = registry.get("online_extractors")
    candidates: list[dict[str, Any]] = []
    if provider is not None and hasattr(provider, "find_match_candidates"):
        try:
            candidates = await asyncio.wait_for(
                provider.find_match_candidates(ctx, limit=10),
                timeout=10.0,
            )
        except Exception:
            candidates = []

    return {
        "title_id": tid,
        "title": str(title_row["title"]),
        "year": int(title_row["year"] or 0),
        "content_kind": str(title_row["content_kind"]),
        "current_match": {
            "source": ext.get("match_source")
            or ("aniliberty" if ext.get("aniliberty_alias") else ("hdrezka" if ext.get("rezka_url") else None)),
            "label": ext.get("match_label") or ext.get("aniliberty_alias") or ext.get("rezka_url"),
            "confidence": ext.get("match_confidence"),
            "aniliberty_alias": ext.get("aniliberty_alias"),
            "rezka_url": ext.get("rezka_url"),
            "imdb_id": ext.get("imdb_id"),
            "tmdb_id": ext.get("tmdb_id"),
        },
        "candidates": candidates,
    }


@router.post("/titles/{title_id}/match-override")
async def override_title_match(
    title_id: str,
    body: MatchOverrideRequest,
    request: Request,
) -> dict[str, Any]:
    """Overwrite a title's matched release binding in title_external_ids and clear its stream_cache."""
    db = request.app.state.db
    registry = request.app.state.provider_registry
    allow_priv = request.app.state.settings.allow_private_upstream
    resolved_tid = await materialize_title_if_needed(
        db,
        registry,
        request.app.state.image_cache,
        getattr(request.app.state, "transient_catalog", None),
        title_id,
    )
    tid = resolved_tid or title_id
    exists = await db.fetchone("SELECT title_id FROM titles WHERE title_id = ?", (tid,))
    if exists is None:
        raise ApiError(404, "TITLE_NOT_FOUND", f"Тайтл '{title_id}' не найден")

    ext_payload: dict[str, Any]
    if body.source == "reset":
        ext_payload = {
            "aniliberty_alias": None,
            "rezka_url": None,
            "match_source": None,
            "match_label": None,
            "match_confidence": None,
        }
    else:
        # Independent overrides: keep the previously saved binding of the other provider
        # instead of nulling it, so aniliberty_alias and rezka_url can coexist.
        current_ext = ext_to_dict(await get_title_external_ids(db, tid))
        if body.source == "aniliberty":
            alias = str(body.external_key or "").strip()
            if not alias:
                raise ApiError(400, "INVALID_EXTERNAL_KEY", "Укажите alias релиза AniLiberty")
            ext_payload = {
                "aniliberty_alias": alias,
                "rezka_url": current_ext.get("rezka_url") or None,
                "match_source": "aniliberty",
                "match_label": (body.label or alias).strip()[:240],
                "match_confidence": 1.0,
            }
        else:
            rezka_raw = str(body.external_key or "").strip()
            if not rezka_raw:
                raise ApiError(400, "INVALID_EXTERNAL_KEY", "Укажите URL страницы HDRezka")
            valid_rezka = _validate_source_url(
                rezka_raw, "online_extractors", allow_private_global=allow_priv
            )
            ext_payload = {
                "rezka_url": valid_rezka,
                "aniliberty_alias": current_ext.get("aniliberty_alias") or None,
                "match_source": "hdrezka",
                "match_label": (body.label or valid_rezka).strip()[:240],
                "match_confidence": 1.0,
            }
        imdb_clean = str(body.imdb_id or "").strip()
        if imdb_clean:
            ext_payload["imdb_id"] = imdb_clean
        if body.tmdb_id is not None and int(body.tmdb_id) > 0:
            ext_payload["tmdb_id"] = int(body.tmdb_id)

    await upsert_title_external_ids(
        db,
        tid,
        **ext_payload,
        force_overwrite_match=True,
    )
    await db.execute("DELETE FROM stream_cache WHERE title_id = ?", (tid,))
    _invalidate_ram_cache(request, title_id=tid)
    updated_ext = ext_to_dict(await get_title_external_ids(db, tid))
    return {
        "ok": True,
        "title_id": tid,
        "external_ids": updated_ext,
    }


# ---------------------------------------------------------------------------
# Live System Telemetry (ARM64 1024 MB RAM & 5 GB SQLite Budget)
# ---------------------------------------------------------------------------


def _read_process_memory_mb() -> tuple[float, float]:
    """Read current RSS and peak RSS (HWM) in MB without external dependencies."""
    rss_kb = 0.0
    hwm_kb = 0.0
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        rss_kb = float(parts[1])
                elif line.startswith("VmHWM:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        hwm_kb = float(parts[1])
    except Exception:
        pass
    if hwm_kb <= 0:
        try:
            hwm_kb = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        except Exception:
            hwm_kb = 0.0
    if rss_kb <= 0:
        rss_kb = hwm_kb
    return round(rss_kb / 1024.0, 1), round(hwm_kb / 1024.0, 1)


@router.get("/system/metrics")
async def get_system_metrics(request: Request) -> dict[str, Any]:
    """Live telemetry for SQLite library size, ARM64 RAM budget, RAM cache, and CatalogHarvester."""
    db = request.app.state.db
    settings = request.app.state.settings

    titles_row = await db.fetchone("SELECT COUNT(*) AS cnt FROM titles")
    episodes_row = await db.fetchone("SELECT COUNT(*) AS cnt FROM episodes")
    titles_count = int(titles_row["cnt"]) if titles_row else 0
    episodes_count = int(episodes_row["cnt"]) if episodes_row else 0

    offline_active = False
    try:
        off_row = await db.fetchone(
            "SELECT COUNT(*) AS cnt FROM cached_episodes WHERE status IN ('QUEUED', 'DOWNLOADING')"
        )
        offline_active = bool(off_row and int(off_row["cnt"]) > 0)
    except Exception:
        offline_active = False

    db_bytes = get_sqlite_db_size_bytes(settings.db_path)
    db_mb = round(db_bytes / (1024.0 * 1024.0), 2)
    max_db_mb = int(getattr(settings, "max_db_size_mb", 5120))
    db_pct = round((db_mb / max(1, max_db_mb)) * 100.0, 2)

    rss_mb, peak_rss_mb = _read_process_memory_mb()
    ram_limit_mb = int(getattr(settings, "ram_limit_mb", 1024))

    ram_cache = getattr(request.app.state, "ram_cache", None)
    ram_cache_stats = ram_cache.stats() if ram_cache is not None else {"entries": 0, "max_entries": 100}

    harvester = getattr(request.app.state, "catalog_harvester", None)
    harvester_status = (
        harvester.get_status()
        if harvester is not None
        else {"running": False, "paused": False, "state": "disabled"}
    )

    stream_tracker = getattr(request.app.state, "stream_tracker", None)
    streaming_active = bool(stream_tracker.is_active()) if stream_tracker is not None else False

    return {
        "titles_count": titles_count,
        "episodes_count": episodes_count,
        "db_size_mb": db_mb,
        "max_db_size_mb": max_db_mb,
        "db_usage_percent": db_pct,
        "rss_mb": rss_mb,
        "peak_rss_mb": peak_rss_mb,
        "ram_limit_mb": ram_limit_mb,
        "ram_usage_percent": round((rss_mb / max(1, ram_limit_mb)) * 100.0, 1),
        "ram_cache": ram_cache_stats,
        "harvester": harvester_status,
        "streaming_active": streaming_active,
        "offline_cache_active": offline_active,
        "ts": now_iso(),
    }


@router.get("/tv/playlists")
async def list_tv_playlists(request: Request) -> dict[str, Any]:
    db = request.app.state.db
    rows = await db.fetchall(
        """
        SELECT p.*,
               (SELECT COUNT(*) FROM tv_channels c WHERE c.playlist_id = p.playlist_id) AS channels_count
        FROM tv_playlists p
        ORDER BY p.created_at DESC
        """
    )
    return {
        "playlists": [
            {
                "playlist_id": str(r["playlist_id"]),
                "name": str(r["name"]),
                "source_type": str(r["source_type"]),
                "source_url": r["source_url"],
                "epg_url": r["epg_url"],
                "enabled": bool(r["enabled"]),
                "sync_interval_min": int(r["sync_interval_min"]),
                "last_sync_at": r["last_sync_at"],
                "last_error": r["last_error"],
                "channels_count": int(r["channels_count"] or 0),
            }
            for r in rows
        ]
    }


@router.post("/tv/playlists")
async def create_tv_playlist(request: Request) -> dict[str, Any]:
    """Create & import an IPTV playlist via JSON (URL or m3u_text) or multipart file upload."""
    db = request.app.state.db
    settings = request.app.state.settings
    http_client = request.app.state.http_client
    image_cache = request.app.state.image_cache

    content_type = (request.headers.get("content-type") or "").lower()
    name = ""
    source_type = "UPLOAD"
    source_url: str | None = None
    epg_url: str | None = None
    m3u_text: str | None = None

    if "multipart/form-data" in content_type:
        form = await request.form()
        name = str(form.get("name") or "Загруженный плейлист").strip()
        epg_raw = str(form.get("epg_url") or "").strip()
        epg_url = epg_raw or None
        upload = form.get("file")
        if upload is not None and hasattr(upload, "read"):
            raw_bytes = await upload.read()
            if len(raw_bytes) > 10 * 1024 * 1024:
                raise ApiError(413, "PLAYLIST_TOO_LARGE", "Файл M3U превышает 10 МБ")
            m3u_text = raw_bytes.decode("utf-8", errors="replace")
        else:
            m3u_text = str(form.get("m3u_text") or "")
        source_type = "UPLOAD"
    else:
        try:
            payload = await request.json()
        except Exception as exc:
            raise ApiError(400, "INVALID_JSON", "Некорректный JSON-запрос") from exc
        name = str(payload.get("name") or "IPTV Плейлист").strip()
        source_url = (payload.get("source_url") or "").strip() or None
        epg_url = (payload.get("epg_url") or "").strip() or None
        m3u_text = (payload.get("m3u_text") or "").strip() or None
        source_type = "URL" if source_url else "UPLOAD"

    if not name:
        raise ApiError(400, "MISSING_NAME", "Укажите название плейлиста")

    if epg_url:
        validate_upstream_url(epg_url, allow_private=settings.allow_private_upstream)

    playlist_id = f"pl_{secrets.token_hex(4)}"

    if source_type == "URL" and source_url:
        stats = await import_m3u_url(
            db,
            playlist_id=playlist_id,
            playlist_name=name,
            url=source_url,
            http_client=http_client,
            settings=settings,
            image_cache=image_cache,
            epg_url=epg_url,
        )
    else:
        if not m3u_text:
            raise ApiError(400, "EMPTY_M3U", "Укажите URL плейлиста или вставьте содержимое M3U")
        stats = await import_m3u_text(
            db,
            playlist_id=playlist_id,
            playlist_name=name,
            m3u_text=m3u_text,
            image_cache=image_cache,
            source_type="UPLOAD",
            source_url=None,
            epg_url=epg_url,
            download_logos=False,
        )

    epg_updated = 0
    if epg_url:
        try:
            epg_updated = await sync_xmltv_from_url(db, epg_url, http_client, settings)
        except Exception:
            epg_updated = 0

    return {
        "playlist_id": playlist_id,
        "name": name,
        "source_type": source_type,
        "channels_imported": stats["channels_imported"],
        "logos_cached": stats["logos_cached"],
        "epg_updated": epg_updated,
    }


@router.post("/tv/playlists/{playlist_id}/sync")
async def sync_tv_playlist_now(playlist_id: str, request: Request) -> dict[str, Any]:
    """Manually refresh M3U URL and/or XMLTV EPG (or import inline XMLTV body)."""
    db = request.app.state.db
    settings = request.app.state.settings
    http_client = request.app.state.http_client
    image_cache = request.app.state.image_cache

    row = await db.fetchone(
        "SELECT * FROM tv_playlists WHERE playlist_id = ?", (playlist_id,)
    )
    if row is None:
        raise ApiError(404, "PLAYLIST_NOT_FOUND", f"Плейлист '{playlist_id}' не найден")

    body: dict[str, Any] = {}
    if request.headers.get("content-type", "").lower().startswith("application/json"):
        try:
            body = await request.json()
        except Exception:
            body = {}

    channels_imported = 0
    if row["source_type"] == "URL" and row["source_url"]:
        res = await import_m3u_url(
            db,
            playlist_id=playlist_id,
            playlist_name=str(row["name"]),
            url=str(row["source_url"]),
            http_client=http_client,
            settings=settings,
            image_cache=image_cache,
            epg_url=body.get("epg_url") or row["epg_url"],
        )
        channels_imported = res["channels_imported"]

    epg_updated = 0
    inline_xmltv = body.get("epg_xml")
    target_epg_url = (body.get("epg_url") or row["epg_url"] or "").strip() or None
    if inline_xmltv:
        epg_updated = await update_epg_from_bytes(
            db, str(inline_xmltv).encode("utf-8")
        )
    elif target_epg_url:
        epg_updated = await sync_xmltv_from_url(
            db, target_epg_url, http_client, settings
        )

    return {
        "playlist_id": playlist_id,
        "channels_imported": channels_imported,
        "epg_updated": epg_updated,
    }


@router.delete("/tv/playlists/{playlist_id}")
async def delete_tv_playlist(playlist_id: str, request: Request) -> dict[str, Any]:
    db = request.app.state.db
    row = await db.fetchone(
        "SELECT playlist_id FROM tv_playlists WHERE playlist_id = ?", (playlist_id,)
    )
    if row is None:
        raise ApiError(404, "PLAYLIST_NOT_FOUND", f"Плейлист '{playlist_id}' не найден")

    await db.execute("DELETE FROM tv_channels WHERE playlist_id = ?", (playlist_id,))
    await db.execute("DELETE FROM tv_playlists WHERE playlist_id = ?", (playlist_id,))
    await db.bump_all_profiles_tv_version()
    return {"deleted": True, "playlist_id": playlist_id}


@router.get("/tv/channels")
async def list_web_tv_channels(request: Request) -> dict[str, Any]:
    db = request.app.state.db
    cat_rows = await db.fetchall(
        "SELECT category_id, label, sort_order FROM tv_categories ORDER BY sort_order ASC"
    )
    ch_rows = await db.fetchall(
        """
        SELECT c.*, cat.label AS category_label
        FROM tv_channels c
        LEFT JOIN tv_categories cat ON cat.category_id = c.category_id
        ORDER BY c.sort_order ASC, c.number ASC
        """
    )
    return {
        "categories": [dict(c) for c in cat_rows],
        "channels": [
            {
                "channel_id": str(r["channel_id"]),
                "playlist_id": r["playlist_id"],
                "number": int(r["number"]),
                "name": str(r["name"]),
                "tvg_id": r["tvg_id"],
                "category_id": str(r["category_id"]),
                "category_label": str(r["category_label"] or r["category_id"]),
                "logo_url": r["logo_url"],
                "stream_url": (
                    f"/proxy/tv/{r['channel_id']}/index.m3u8"
                    if int(r["use_proxy"]) == 1
                    else str(r["stream_url_upstream"])
                ),
                "stream_url_upstream": str(r["stream_url_upstream"]),
                "fallback_url_upstream": r["fallback_url_upstream"],
                "current_program": r["current_program"],
                "enabled": bool(r["enabled"]),
            }
            for r in ch_rows
        ],
    }


@router.patch("/tv/channels/{channel_id}")
async def patch_tv_channel(
    channel_id: str,
    body: TvChannelPatchRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    existing = await db.fetchone(
        "SELECT * FROM tv_channels WHERE channel_id = ?", (channel_id,)
    )
    if existing is None:
        raise ApiError(404, "CHANNEL_NOT_FOUND", f"Канал '{channel_id}' не найден")

    updates: list[str] = []
    params: list[Any] = []
    if body.enabled is not None:
        updates.append("enabled = ?")
        params.append(1 if body.enabled else 0)
    if body.category_id is not None:
        cat_id = body.category_id.strip()
        if cat_id in NORMALIZED_CATEGORIES:
            label, order = NORMALIZED_CATEGORIES[cat_id]
            await db.execute(
                "INSERT OR IGNORE INTO tv_categories (category_id, label, sort_order) VALUES (?, ?, ?)",
                (cat_id, label, order),
            )
        cat_exists = await db.fetchone(
            "SELECT 1 FROM tv_categories WHERE category_id = ?", (cat_id,)
        )
        if cat_exists is None:
            raise ApiError(400, "INVALID_CATEGORY", f"Неизвестная категория '{cat_id}'")
        updates.append("category_id = ?")
        params.append(cat_id)
    if body.fallback_url_upstream is not None:
        fb = body.fallback_url_upstream.strip()
        if fb:
            validate_upstream_url(fb, allow_private=settings.allow_private_upstream)
        updates.append("fallback_url_upstream = ?")
        params.append(fb or None)
    if body.name is not None:
        updates.append("name = ?")
        params.append(body.name.strip())
    if body.number is not None:
        updates.append("number = ?")
        params.append(body.number)

    if updates:
        updates.append("updated_at = ?")
        params.append(now_iso())
        params.append(channel_id)
        await db.execute(
            f"UPDATE tv_channels SET {', '.join(updates)} WHERE channel_id = ?",
            params,
        )
        await db.bump_all_profiles_tv_version()

    updated = await db.fetchone(
        "SELECT * FROM tv_channels WHERE channel_id = ?", (channel_id,)
    )
    assert updated is not None
    return {
        "channel_id": str(updated["channel_id"]),
        "name": str(updated["name"]),
        "number": int(updated["number"]),
        "category_id": str(updated["category_id"]),
        "fallback_url_upstream": updated["fallback_url_upstream"],
        "enabled": bool(updated["enabled"]),
    }


# ---------------------------------------------------------------------------
# Lightweight Server-Sent Events (SSE) for Curator Live Status
# ---------------------------------------------------------------------------


@router.get("/events/stream")
async def curator_events_stream(request: Request) -> StreamingResponse:
    """Push live TV online/state/ACK updates to Curator Mobile UI with fast SIGTERM exit."""
    ws_manager = request.app.state.ws_manager
    queue = ws_manager.subscribe_curator()

    async def _gen() -> AsyncIterator[str]:
        try:
            yield f"event: connected\ndata: {json.dumps({'ts': now_iso()})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if msg is None:
                    # Server SIGTERM shutdown sentinel
                    break
                ev_name = msg.get("event", "update")
                yield f"event: {ev_name}\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            ws_manager.unsubscribe_curator(queue)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
