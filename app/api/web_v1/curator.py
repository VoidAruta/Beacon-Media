"""Curator Remote Web API (/api/web/v1/*): devices, WS commands, mark-watched, IPTV, sources, SSE."""
from __future__ import annotations

import asyncio
import json
import re
import secrets
from typing import Any, AsyncIterator, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.api.web_v1.auth import require_web_auth
from app.core.config import default_remote_config
from app.core.errors import ApiError
from app.core.security import get_recent_auth_failures
from app.core.time_utils import now_iso, utc_now
from app.media.stream_proxy import validate_upstream_url
from app.providers.metadata_catalog import sync_metadata_catalog
from app.providers.registry import PROVIDER_CATALOG_META
from app.services.catalog_sync import schedule_source_sync, sync_source_catalog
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


class SourceCreateRequest(BaseModel):
    provider_key: Literal[
        "online_extractors",
        "stremio_addon",
        "lampac_bridge",
    ]
    name: str = Field(min_length=1, max_length=120)
    base_url: str | None = None
    priority: int = Field(default=50, ge=1, le=999)
    enabled: bool = True
    content_kinds: list[str] | None = None
    config: dict[str, Any] = Field(default_factory=dict)


class SourcePatchRequest(BaseModel):
    enabled: bool | None = None
    priority: int | None = Field(default=None, ge=1, le=999)
    cookies_status: Literal["OK", "EXPIRED", "MISSING"] | None = None
    base_url: str | None = None
    name: str | None = Field(default=None, min_length=1, max_length=120)
    content_kinds: list[str] | None = None
    config: dict[str, Any] | None = None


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


class DevicePatchRequest(BaseModel):
    device_name: str | None = Field(default=None, min_length=1, max_length=128)
    profile_id: str | None = Field(default=None, min_length=1, max_length=64)


class ProfileCreateRequest(BaseModel):
    display_name: str = Field(min_length=1, max_length=80)
    ui_mode: Literal["senior_tv", "web_full"] = "senior_tv"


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
async def list_devices(request: Request) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    rows = await db.fetchall(
        """
        SELECT d.*, p.display_name AS profile_name, p.ui_mode
        FROM devices d
        JOIN profiles p ON p.profile_id = d.profile_id
        ORDER BY d.last_seen_at DESC
        """
    )
    items: list[dict[str, Any]] = []
    for r in rows:
        dev_id = str(r["device_id"])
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
                "device_name": str(r["device_name"]),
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
    return {"devices": items, "auth_failures": get_recent_auth_failures(request.app)}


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

    if body.device_name is not None:
        cleaned_name = body.device_name.strip()
        if not cleaned_name:
            raise ApiError(400, "INVALID_DEVICE_NAME", "Укажите название устройства")
        updates.append("device_name = ?")
        params.append(cleaned_name)

    if body.profile_id is not None and body.profile_id != str(existing["profile_id"]):
        await _require_profile(request, body.profile_id)
        updates.append("profile_id = ?")
        params.append(body.profile_id)
        profile_changed = True

    if updates:
        now = now_iso()
        updates.append("updated_at = ?")
        params.append(now)
        params.append(device_id)
        await db.execute(
            f"UPDATE devices SET {', '.join(updates)} WHERE device_id = ?",
            params,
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
        "profile_id": str(row["profile_id"]),
        "profile_name": str(row["profile_name"]),
    }


@router.delete("/devices/{device_id}")
async def delete_device(device_id: str, request: Request) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    await _require_device(request, device_id)
    await ws_manager.disconnect_device(device_id)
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


@router.get("/profiles")
async def list_web_profiles(request: Request) -> dict[str, Any]:
    db = request.app.state.db
    rows = await db.fetchall(
        """
        SELECT profile_id, display_name, ui_mode, allowed_kinds_json,
               onboarding_completed, profile_confidence, content_filters_summary,
               home_version, catalog_version, tv_version, updated_at
        FROM profiles
        ORDER BY CASE WHEN ui_mode = 'senior_tv' THEN 0 ELSE 1 END, display_name
        """
    )
    items: list[dict[str, Any]] = []
    for r in rows:
        pid = str(r["profile_id"])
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


def _validate_source_url(url: str, provider_key: str, *, allow_private_global: bool) -> str:
    cleaned = url.strip()
    if not cleaned:
        return ""
    # Self-hosted LAN bridges explicitly configured by curator are allowed on private IPs
    allow_lan = allow_private_global or provider_key in (
        "lampac_bridge",
        "stremio_addon",
        "online_extractors",
    )
    validate_upstream_url(cleaned, allow_private=allow_lan)
    return cleaned


def _serialize_source_row(r: Any, registry: Any) -> dict[str, Any]:
    pkey = str(r["provider_key"])
    try:
        cfg = json.loads(str(r["config_json"] or "{}"))
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}
    try:
        kinds = json.loads(str(r["content_kinds_json"] or "[]"))
    except Exception:
        kinds = []
    prov = registry.get(pkey)
    extra_caps: dict[str, Any] = {}
    if prov is not None and hasattr(prov, "capabilities_status"):
        try:
            extra_caps = dict(prov.capabilities_status())
        except Exception:
            extra_caps = {}
    return {
        "source_id": str(r["source_id"]),
        "name": str(r["name"]),
        "provider_key": pkey,
        "base_url": r["base_url"],
        "content_kinds": kinds,
        "config": cfg,
        "enabled": bool(r["enabled"]),
        "priority": int(r["priority"]),
        "cookies_status": str(r["cookies_status"]),
        "last_sync_at": r["last_sync_at"],
        "last_error": r["last_error"],
        "titles_count": int(r["titles_count"] or 0) if "titles_count" in r.keys() else 0,
        "is_metadata_only": bool(prov.is_metadata_only) if prov is not None else False,
        "capabilities": extra_caps,
    }


@router.get("/sources")
async def list_sources(request: Request) -> dict[str, Any]:
    db = request.app.state.db
    registry = request.app.state.provider_registry
    rows = await db.fetchall(
        """
        SELECT s.*,
               (SELECT COUNT(*) FROM titles t WHERE t.source_id = s.source_id) AS titles_count
        FROM sources s
        ORDER BY s.priority ASC, s.name ASC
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
    cfg = dict(body.config or {})
    for url_key in ("lampac_url", "aniliberty_url", "rezka_mirror", "manifest_url"):
        if isinstance(cfg.get(url_key), str) and cfg[url_key].strip():
            cfg[url_key] = _validate_source_url(
                cfg[url_key], body.provider_key, allow_private_global=allow_priv
            )

    meta = PROVIDER_CATALOG_META.get(body.provider_key, {})
    kinds = body.content_kinds or meta.get("default_kinds") or ["MOVIE", "SERIES"]
    source_id = f"src_{body.provider_key}_{secrets.token_hex(3)}"
    now = now_iso()

    await db.execute(
        """
        INSERT INTO sources (
            source_id, name, provider_key, base_url, content_kinds_json,
            enabled, priority, sync_interval_min, config_json, cookies_status,
            last_sync_at, last_error, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 720, ?, 'OK', NULL, NULL, ?, ?)
        """,
        (
            source_id,
            body.name.strip(),
            body.provider_key,
            cleaned_url or None,
            json.dumps(kinds),
            1 if body.enabled else 0,
            body.priority,
            json.dumps(cfg, ensure_ascii=False),
            now,
            now,
        ),
    )
    await db.execute("DELETE FROM stream_cache")
    if body.enabled:
        schedule_source_sync(request.app, source_id)
    row = await db.fetchone("SELECT * FROM sources WHERE source_id = ?", (source_id,))
    assert row is not None
    return _serialize_source_row(row, registry)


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
    if body.config is not None:
        cfg = dict(body.config)
        for url_key in ("lampac_url", "aniliberty_url", "rezka_mirror", "manifest_url"):
            if isinstance(cfg.get(url_key), str) and cfg[url_key].strip():
                cfg[url_key] = _validate_source_url(
                    cfg[url_key], pkey, allow_private_global=allow_priv
                )
        updates.append("config_json = ?")
        params.append(json.dumps(cfg, ensure_ascii=False))

    if updates:
        updates.append("updated_at = ?")
        params.append(now_iso())
        params.append(source_id)
        await db.execute(
            f"UPDATE sources SET {', '.join(updates)} WHERE source_id = ?",
            params,
        )
        await db.execute("DELETE FROM stream_cache WHERE source_id = ?", (source_id,))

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
    return await sync_source_catalog(
        db,
        registry,
        image_cache,
        source_id,
        limit=limit,
        content_kinds=kinds,
    )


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
