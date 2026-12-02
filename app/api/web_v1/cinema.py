"""PC Cinema Web API (/api/web/v1/cinema/*): worlds, calendar, lists, voiceover resolve & progress."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import secrets
import time
from datetime import timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from app.api.web_v1.auth import require_web_auth
from app.core.content_filter import (
    DEFAULT_ALLOWED_LANGUAGES,
    DEFAULT_EXCLUDED_LANGUAGES,
    VIDEO_FIRST_PROVIDER_KEYS,
    ext_to_dict,
    get_harvester_content_filter,
    infer_original_language,
    is_title_unreleased,
    matches_display_filters,
)
from app.core.errors import ApiError
from app.core.proxy_router import resolve_source_proxy_policy
from app.core.time_utils import now_iso, to_iso_utc, utc_now
from app.providers.base import (
    count_released_episodes,
    is_future_air_date,
    released_episodes_count_sql,
    utc_today_iso,
)
from app.providers.metadata_catalog import (
    get_title_external_ids,
    upsert_catalog_titles,
)
from app.services.catalog_sync import (
    federated_fetch_catalog_page,
    federated_search_titles,
    hydrate_title_by_ref,
    materialize_title_if_needed,
)
from app.services.playback_service import PlaybackService, find_adjacent_episodes

_RELEASED_EPISODES_COUNT_SQL = released_episodes_count_sql("t")
_LATEST_AIRED_EPISODE_SQL = """(
    SELECT e2.episode_id FROM episodes e2
    WHERE e2.title_id = t.title_id
      AND (e2.air_date IS NULL OR trim(e2.air_date) = '' OR substr(trim(e2.air_date), 1, 10) <= date('now'))
    ORDER BY CASE WHEN e2.season_number = 0 THEN 1 ELSE 0 END ASC,
             e2.season_number DESC, e2.episode_number DESC
    LIMIT 1
)"""
from app.services.recommender import apply_title_event_delta
from app.services.torrserver import TorrentResolverService
from app.services.watcher import check_new_episodes_once

logger = logging.getLogger("beacon.web.cinema")

LAZY_HYDRATION_BLOCKING_TIMEOUT_SEC = 2.2
LAZY_HYDRATION_UPSTREAM_TIMEOUT_SEC = 6.0
LAZY_HYDRATION_COOLDOWN_SEC = 120.0
_HYDRATION_COOLDOWN_MAX = 256
_HYDRATION_IN_FLIGHT: dict[str, asyncio.Task[bool]] = {}
_HYDRATION_COOLDOWN: dict[str, float] = {}

router = APIRouter(
    prefix="/api/web/v1/cinema",
    tags=["web-cinema"],
    dependencies=[Depends(require_web_auth)],
)

DEFAULT_WEB_PROFILE = "prof_main_web"
VALID_KINDS = {"ALL", "MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"}
VALID_LIST_STATUSES = {"NONE", "WATCHING", "PLANNED", "COMPLETED", "ON_HOLD", "DROPPED"}

WEEKDAY_LABELS = {
    1: "Понедельник",
    2: "Вторник",
    3: "Среда",
    4: "Четверг",
    5: "Пятница",
    6: "Суббота",
    7: "Воскресенье",
}


class ListStatusPatchRequest(BaseModel):
    list_status: Literal["NONE", "WATCHING", "PLANNED", "COMPLETED", "ON_HOLD", "DROPPED"]
    profile_id: str | None = None


class CinemaPlaybackResolveRequest(BaseModel):
    title_id: str = Field(min_length=1, max_length=64)
    episode_id: str = Field(min_length=1, max_length=96)
    studio_name: str | None = Field(default=None, max_length=120)
    studio_key: str | None = Field(default=None, max_length=80)
    variant_id: str | None = Field(default=None, max_length=120)
    audio_type: Literal["DUB", "SUB", "ORIGINAL"] | None = None
    preferred_transport: Literal["torrent", "http"] | None = None
    include_torrents: bool | None = None
    max_height: int = Field(default=1080, ge=360, le=2160)
    prefer_remux: bool = False
    prefer_transcode: bool | None = None
    force_refresh: bool = False
    profile_id: str | None = None


def _serialize_title_pref_row(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    keys = row.keys()
    return {
        "studio_name": row["studio_name"],
        "audio_type": str(row["audio_type"]),
        "max_height": int(row["max_height"]),
        "preferred_transport": row["preferred_transport"] if "preferred_transport" in keys else None,
        "preferred_source_id": row["preferred_source_id"] if "preferred_source_id" in keys else None,
        "preferred_info_hash": row["preferred_info_hash"] if "preferred_info_hash" in keys else None,
        "prefer_transcode": bool(int(row["prefer_transcode"] or 0)) if "prefer_transcode" in keys else False,
        "updated_at": str(row["updated_at"]),
    }


class CinemaProgressRequest(BaseModel):
    title_id: str = Field(min_length=1, max_length=64)
    episode_id: str = Field(min_length=1, max_length=96)
    position_sec: int = Field(ge=0)
    duration_sec: int = Field(default=0, ge=0)
    is_completed: bool = False
    profile_id: str | None = None


class PlayableProbeRequest(BaseModel):
    title_ids: list[str] = Field(default_factory=list, max_length=60)


async def _resolve_profile_id(request: Request, profile_id: str | None) -> str:
    db = request.app.state.db
    header_pid = (request.headers.get("X-Profile-Id") or "").strip() or None
    candidate = (profile_id.strip() if isinstance(profile_id, str) and profile_id.strip() else None) or header_pid or DEFAULT_WEB_PROFILE
    row = await db.fetchone(
        "SELECT profile_id FROM profiles WHERE profile_id = ?", (candidate,)
    )
    if row is not None:
        return str(row["profile_id"])
    fallback = await db.fetchone(
        "SELECT profile_id FROM profiles WHERE ui_mode = 'web_full' LIMIT 1"
    )
    if fallback is not None:
        return str(fallback["profile_id"])
    any_prof = await db.fetchone("SELECT profile_id FROM profiles LIMIT 1")
    if any_prof is None:
        raise ApiError(404, "PROFILE_NOT_FOUND", "РџСЂРѕС„РёР»Рё РЅРµ РЅР°Р№РґРµРЅС‹")
    return str(any_prof["profile_id"])


def _allow_network_providers(request: Request) -> bool:
    settings = getattr(request.app.state, "settings", None)
    return (not getattr(settings, "seed_demo_on_startup", False)) or bool(
        getattr(request.app.state, "has_injected_http_client", False)
    )


async def _materialize_or_404(request: Request, title_id: str) -> str:
    db = request.app.state.db
    mat_id = await materialize_title_if_needed(
        db,
        request.app.state.provider_registry,
        request.app.state.image_cache,
        getattr(request.app.state, "transient_catalog", None),
        title_id,
    )
    if not mat_id:
        raise ApiError(404, "TITLE_NOT_FOUND", f"Тайтл '{title_id}' не найден")
    return mat_id


async def _load_profile_display_prefs(db: Any, profile_id: str) -> dict[str, Any]:
    global_filter = await get_harvester_content_filter(db)
    preferred_languages: list[str] = list(global_filter.get("allowed_languages") or DEFAULT_ALLOWED_LANGUAGES)
    excluded_languages: list[str] = list(global_filter.get("excluded_languages") or DEFAULT_EXCLUDED_LANGUAGES)
    require_ru_en_meta = bool(global_filter.get("require_ru_en_metadata", True))
    prefer_anime_original_no_subs = False
    catalog_mode = "smart"
    try:
        row = await db.fetchone(
            """
            SELECT *
            FROM profiles
            WHERE profile_id = ?
            """,
            (profile_id,),
        )
        if row is not None:
            keys = row.keys()
            raw_langs = row["preferred_languages_json"] if "preferred_languages_json" in keys else None
            if raw_langs:
                parsed = json.loads(str(raw_langs))
                if isinstance(parsed, list) and parsed:
                    preferred_languages = [str(x).strip().lower() for x in parsed if str(x).strip()]
            if "require_ru_en_metadata" in keys and row["require_ru_en_metadata"] is not None:
                require_ru_en_meta = bool(int(row["require_ru_en_metadata"]))
            if "prefer_anime_original_no_subs" in keys and row["prefer_anime_original_no_subs"] is not None:
                prefer_anime_original_no_subs = bool(int(row["prefer_anime_original_no_subs"]))
            if "catalog_mode" in keys and row["catalog_mode"] in ("playable_only", "smart", "all"):
                catalog_mode = str(row["catalog_mode"])
    except Exception:
        pass
    return {
        "preferred_languages": preferred_languages,
        "excluded_languages": excluded_languages,
        "require_ru_en_metadata": require_ru_en_meta,
        "prefer_anime_original_no_subs": prefer_anime_original_no_subs,
        "catalog_mode": catalog_mode,
    }


def _serialize_title_card(row: Any) -> dict[str, Any]:
    keys = row.keys()
    cached_cnt = (
        int(row["cached_episodes_count"])
        if "cached_episodes_count" in keys and row["cached_episodes_count"] is not None
        else 0
    )
    raw_lang = row["original_language"] if "original_language" in keys else None
    orig_lang = infer_original_language(
        original_language=str(raw_lang).strip().lower() if raw_lang else None,
        content_kind=str(row["content_kind"]),
        country_label=str(row["country_label"]),
    )
    release_date = str(row["release_date"]) if "release_date" in keys and row["release_date"] else None
    playable_status = (
        str(row["playable_status"])
        if "playable_status" in keys and row["playable_status"]
        else "unknown"
    )
    upcoming = is_title_unreleased(
        year=int(row["year"]),
        release_date=release_date,
        series_status=str(row["series_status"]),
    )
    return {
        "title_id": str(row["title_id"]),
        "source_id": str(row["source_id"]) if "source_id" in keys and row["source_id"] else "",
        "provider_key": str(row["provider_key"]) if "provider_key" in keys and row["provider_key"] else "",
        "external_id": str(row["external_id"]) if "external_id" in keys and row["external_id"] else str(row["title_id"]),
        "source": "local",
        "type": str(row["type"]),
        "content_kind": str(row["content_kind"]),
        "title": str(row["title"]),
        "original_title": row["original_title"],
        "romaji_title": row["romaji_title"],
        "year": int(row["year"]),
        "release_date": release_date,
        "original_language": orig_lang,
        "duration_minutes": int(row["duration_minutes"]),
        "seasons_count": int(row["seasons_count"]),
        "country_label": str(row["country_label"]),
        "genres_label": str(row["genres_label"]),
        "rating": float(row["rating"]),
        "short_tagline": str(row["short_tagline"]),
        "series_status": str(row["series_status"]),
        "air_day_of_week": row["air_day_of_week"],
        "next_episode_at": (
            row["next_episode_at"] if "next_episode_at" in keys and row["next_episode_at"] else None
        ),
        "poster_url": row["poster_url"],
        "backdrop_url": row["backdrop_url"],
        "playable_status": playable_status,
        "is_upcoming": upcoming,
        "watch_state": row["watch_state"] if "watch_state" in keys and row["watch_state"] else "UNWATCHED",
        "web_list_status": (
            row["web_list_status"]
            if "web_list_status" in keys and row["web_list_status"]
            else "NONE"
        ),
        "current_episode_id": (
            row["current_episode_id"] if "current_episode_id" in keys else None
        ),
        "new_episode_id": (
            row["new_episode_id"] if "new_episode_id" in keys else None
        ),
        "episodes_count": int(row["episodes_count"]) if "episodes_count" in keys and row["episodes_count"] is not None else 0,
        "cached_episodes_count": cached_cnt,
        "is_cached": cached_cnt > 0,
        "is_materialized": True,
    }


@router.get("/home")
async def cinema_home(
    request: Request,
    profile_id: str | None = Query(default=None),
    lang: str | None = Query(default=None),
    playable_only: bool | None = Query(default=None),
    catalog_mode: Literal["playable_only", "smart", "all"] | None = Query(default=None),
) -> dict[str, Any]:
    db = request.app.state.db
    pid = await _resolve_profile_id(request, profile_id)
    prefs = await _load_profile_display_prefs(db, pid)
    eff_mode = catalog_mode or (
        "all" if playable_only is False else str(prefs.get("catalog_mode") or "smart")
    )

    # New episodes shelf: ONLY titles actively followed/watched by this user that received a new episode
    new_ep_rows = await db.fetchall(
        f"""
        SELECT t.*, s.provider_key, pts.watch_state, pts.web_list_status, pts.current_episode_id, pts.new_episode_id,
               e.episode_id AS latest_episode_id, e.season_number AS latest_season,
               e.episode_number AS latest_episode, e.title AS latest_episode_title,
               {_RELEASED_EPISODES_COUNT_SQL} AS episodes_count,
               (SELECT COUNT(*) FROM cached_episodes ce WHERE ce.title_id = t.title_id AND ce.status = 'READY') AS cached_episodes_count
        FROM profile_title_state pts
        JOIN titles t ON t.title_id = pts.title_id
        JOIN sources s ON s.source_id = t.source_id AND s.enabled = 1
        JOIN episodes e ON e.title_id = t.title_id
          AND e.episode_id = COALESCE(
              pts.new_episode_id,
              {_LATEST_AIRED_EPISODE_SQL}
          )
        WHERE pts.profile_id = ?
          AND pts.watch_state = 'NEW_EPISODE_AVAILABLE'
        ORDER BY pts.updated_at DESC, e.updated_at DESC
        LIMIT 12
        """,
        (pid,),
    )
    new_episodes_shelf = []
    for r in new_ep_rows:
        card = _serialize_title_card(r)
        card.update(
            {
                "latest_episode_id": str(r["latest_episode_id"]),
                "latest_season": int(r["latest_season"]),
                "latest_episode": int(r["latest_episode"]),
                "latest_episode_title": str(r["latest_episode_title"]),
                "is_unseen_new": True,
            }
        )
        new_episodes_shelf.append(card)

    # Continue watching for web profile
    cw_rows = await db.fetchall(
        f"""
        SELECT t.*, s.provider_key, pts.watch_state, pts.web_list_status, pts.current_episode_id, pts.new_episode_id,
               wp.position_sec, wp.duration_sec AS ep_duration_sec,
               e.season_number, e.episode_number, e.title AS episode_title,
               {_RELEASED_EPISODES_COUNT_SQL} AS episodes_count,
               (SELECT COUNT(*) FROM cached_episodes ce WHERE ce.title_id = t.title_id AND ce.status = 'READY') AS cached_episodes_count
        FROM profile_title_state pts
        JOIN titles t ON t.title_id = pts.title_id
        LEFT JOIN sources s ON s.source_id = t.source_id
        LEFT JOIN episodes e ON e.title_id = t.title_id AND e.episode_id = COALESCE(pts.new_episode_id, pts.current_episode_id)
        LEFT JOIN watch_progress wp ON wp.profile_id = pts.profile_id AND wp.title_id = t.title_id AND wp.episode_id = e.episode_id
        WHERE pts.profile_id = ?
          AND (pts.watch_state IN ('IN_PROGRESS', 'NEW_EPISODE_AVAILABLE') OR pts.web_list_status = 'WATCHING')
        ORDER BY COALESCE(pts.last_watched_at, pts.updated_at) DESC
        LIMIT 12
        """,
        (pid,),
    )
    continue_watching = []
    for r in cw_rows:
        card = _serialize_title_card(r)
        dur = int(r["ep_duration_sec"] or 0)
        pos = int(r["position_sec"] or 0)
        card.update(
            {
                "position_sec": pos,
                "duration_sec": dur,
                "progress_percent": round((pos / dur) * 100, 1) if dur > 0 else 0.0,
                "season_number": r["season_number"],
                "episode_number": r["episode_number"],
                "episode_title": r["episode_title"],
            }
        )
        continue_watching.append(card)

    # Featured spotlight + world rows
    all_rows = await db.fetchall(
        f"""
        SELECT t.*, s.provider_key, pts.watch_state, pts.web_list_status, pts.current_episode_id, pts.new_episode_id,
               {_RELEASED_EPISODES_COUNT_SQL} AS episodes_count,
               (SELECT COUNT(*) FROM cached_episodes ce WHERE ce.title_id = t.title_id AND ce.status = 'READY') AS cached_episodes_count
        FROM titles t
        JOIN sources s ON s.source_id = t.source_id AND s.enabled = 1
        LEFT JOIN profile_title_state pts ON pts.profile_id = ? AND pts.title_id = t.title_id
        ORDER BY CASE WHEN t.year >= 2010 THEN 0 ELSE 1 END, t.year DESC, t.rating DESC
        LIMIT 120
        """,
        (pid,),
    )
    raw_cards = [_serialize_title_card(r) for r in all_rows]
    all_cards = [
        c
        for c in raw_cards
        if matches_display_filters(
            original_language=c.get("original_language"),
            title=str(c.get("title") or ""),
            description=str(c.get("short_tagline") or ""),
            original_title=c.get("original_title"),
            content_kind=c.get("content_kind"),
            country_label=c.get("country_label"),
            series_status=c.get("series_status"),
            release_date=c.get("release_date"),
            year=int(c.get("year") or 0),
            playable_status=c.get("playable_status"),
            selected_lang=lang,
            allowed_languages=None if lang else prefs["preferred_languages"],
            excluded_languages=prefs["excluded_languages"],
            require_ru_en_meta=prefs["require_ru_en_metadata"],
            catalog_mode=eff_mode,
            is_video_first=bool(
                c.get("is_cached") or str(c.get("provider_key") or "") in VIDEO_FIRST_PROVIDER_KEYS
            ),
            upcoming_only=False,
        )
    ]

    # Video-First shelf: "РќРѕРІРёРЅРєРё РІ РґРѕСЃС‚СѓРїРµ РїСЂСЏРјРѕ СЃРµР№С‡Р°СЃ" (verified / cached / Video-First + fresh torrent matches)
    ready_releases: list[dict[str, Any]] = []
    seen_ready_ids: set[str] = set()
    if _allow_network_providers(request):
        try:
            fresh_torrents = await TorrentResolverService.fetch_fresh_torrent_releases(
                db,
                request.app.state.provider_registry,
                timeout_sec=2.5,
                limit=10,
            )
            for ft in fresh_torrents:
                matched_card: dict[str, Any] | None = None
                if ft.imdb_id:
                    ext_row = await db.fetchone(
                        "SELECT title_id FROM title_external_ids WHERE lower(imdb_id) = lower(?) LIMIT 1",
                        (ft.imdb_id,),
                    )
                    if ext_row is not None:
                        matched_card = next(
                            (c for c in raw_cards if c["title_id"] == str(ext_row["title_id"])),
                            None,
                        )
                if matched_card is None:
                    ft_low = re.sub(r"[^\wР°-СЏС‘]+", "", ft.title.casefold(), flags=re.UNICODE)
                    for c in raw_cards:
                        if c["is_upcoming"]:
                            continue
                        t_norm = re.sub(r"[^\wР°-СЏС‘]+", "", str(c["title"] or "").casefold(), flags=re.UNICODE)
                        o_norm = re.sub(r"[^\wР°-СЏС‘]+", "", str(c.get("original_title") or "").casefold(), flags=re.UNICODE)
                        if (len(t_norm) >= 4 and t_norm in ft_low) or (len(o_norm) >= 4 and o_norm in ft_low):
                            matched_card = c
                            break
                if matched_card is not None and matched_card["title_id"] not in seen_ready_ids:
                    seen_ready_ids.add(matched_card["title_id"])
                    ready_item = {
                        **matched_card,
                        "playable_status": "verified",
                        "release_badge": f"{ft.quality} · {ft.seeders} сид.",
                    }
                    ready_releases.append(ready_item)
        except Exception:
            pass

    for c in raw_cards:
        if len(ready_releases) >= 12:
            break
        if c["title_id"] in seen_ready_ids or c["is_upcoming"]:
            continue
        is_vf = bool(
            c.get("is_cached")
            or c.get("playable_status") == "verified"
            or str(c.get("provider_key") or "") in VIDEO_FIRST_PROVIDER_KEYS
        )
        if is_vf and matches_display_filters(
            original_language=c.get("original_language"),
            title=str(c.get("title") or ""),
            description=str(c.get("short_tagline") or ""),
            original_title=c.get("original_title"),
            content_kind=c.get("content_kind"),
            country_label=c.get("country_label"),
            series_status=c.get("series_status"),
            release_date=c.get("release_date"),
            year=int(c.get("year") or 0),
            playable_status="verified",
            selected_lang=lang,
            allowed_languages=None if lang else prefs["preferred_languages"],
            excluded_languages=prefs["excluded_languages"],
            require_ru_en_meta=prefs["require_ru_en_metadata"],
            catalog_mode="playable_only",
            is_video_first=True,
        ):
            seen_ready_ids.add(c["title_id"])
            ready_releases.append(c)

    spotlight = next(
        (c for c in all_cards if c["content_kind"] in ("ANIME", "DONGHUA", "DORAMA")),
        all_cards[0] if all_cards else None,
    )

    # List counts
    count_rows = await db.fetchall(
        """
        SELECT web_list_status, COUNT(*) AS cnt
        FROM profile_title_state
        WHERE profile_id = ? AND web_list_status != 'NONE'
        GROUP BY web_list_status
        """,
        (pid,),
    )
    list_counts = {st: 0 for st in ("WATCHING", "PLANNED", "COMPLETED", "ON_HOLD", "DROPPED")}
    for cr in count_rows:
        st = str(cr["web_list_status"])
        if st in list_counts:
            list_counts[st] = int(cr["cnt"])

    worlds = [
        {
            "kind": "ANIME",
            "title": "Аниме",
            "items": [c for c in all_cards if c["content_kind"] == "ANIME"][:8],
        },
        {
            "kind": "DONGHUA",
            "title": "Донхуа",
            "items": [c for c in all_cards if c["content_kind"] == "DONGHUA"][:8],
        },
        {
            "kind": "DORAMA",
            "title": "Дорамы",
            "items": [c for c in all_cards if c["content_kind"] == "DORAMA"][:8],
        },
        {
            "kind": "SERIES",
            "title": "Сериалы",
            "items": [c for c in all_cards if c["content_kind"] == "SERIES"][:8],
        },
        {
            "kind": "MOVIE",
            "title": "Фильмы",
            "items": [c for c in all_cards if c["content_kind"] == "MOVIE"][:8],
        },
    ]

    return {
        "profile_id": pid,
        "catalog_mode": eff_mode,
        "spotlight": spotlight,
        "ready_releases": ready_releases[:12],
        "new_episodes": new_episodes_shelf,
        "continue_watching": continue_watching,
        "list_counts": list_counts,
        "worlds": [w for w in worlds if w["items"]],
    }


@router.post("/new-episodes/refresh")
async def refresh_new_episodes_for_watching(request: Request) -> dict[str, Any]:
    """On-demand check for new episodes strictly across user's actively watched series."""
    stats = await check_new_episodes_once(
        request.app.state.db,
        request.app.state.provider_registry,
        request.app.state.ws_manager,
    )
    return stats


@router.get("/search")
async def cinema_federated_search(
    request: Request,
    q: str = Query(..., min_length=2),
    kind: str = Query(default="ALL"),
    limit: int = Query(default=48, ge=1, le=120),
    profile_id: str | None = Query(default=None),
    source: Literal["hybrid", "local", "remote"] = Query(default="hybrid"),
    lang: str | None = Query(default=None),
    playable_only: bool = Query(default=False),
    upcoming_only: bool = Query(default=False),
    catalog_mode: Literal["playable_only", "smart", "all"] | None = Query(default=None),
    require_ru_en: bool | None = Query(default=None),
) -> dict[str, Any]:
    """Hybrid 3-tier search: instant SQLite FTS5 local results + parallel live fallback with write-through."""
    db = request.app.state.db
    pid = await _resolve_profile_id(request, profile_id)
    prefs = await _load_profile_display_prefs(db, pid)
    kind_up = kind.strip().upper()
    if kind_up not in VALID_KINDS:
        raise ApiError(400, "INVALID_KIND", f"РќРµРїРѕРґРґРµСЂР¶РёРІР°РµРјС‹Р№ РјРёСЂ РєРѕРЅС‚РµРЅС‚Р° '{kind}'")

    settings = request.app.state.settings
    persist_flag = bool(getattr(settings, "harvester_enabled", True))
    res = await federated_search_titles(
        db,
        request.app.state.provider_registry,
        getattr(request.app.state, "transient_catalog", None),
        query=q.strip(),
        profile_id=pid,
        content_kinds=[kind_up] if kind_up != "ALL" else None,
        limit=limit,
        per_provider_limit=12,
        timeout_sec=getattr(settings, "federated_search_timeout_sec", 3.8),
        allow_network_providers=_allow_network_providers(request),
        persist_to_db=persist_flag,
        db_path=getattr(settings, "db_path", None),
        max_db_size_mb=int(getattr(settings, "max_db_size_mb", 5120)),
        source_mode=source,
        selected_lang=lang,
        allowed_languages=None if lang else prefs["preferred_languages"],
        excluded_languages=prefs["excluded_languages"],
        require_ru_en_meta=prefs["require_ru_en_metadata"] if require_ru_en is None else require_ru_en,
        playable_only=playable_only,
        upcoming_only=upcoming_only,
        catalog_mode=catalog_mode,
    )
    return {
        "profile_id": pid,
        "query": q.strip(),
        "source": source,
        "total": res["total"],
        "local_count": res.get("local_count", 0),
        "providers_queried": res["providers_queried"],
        "provider_statuses": res["provider_statuses"],
        "items": res["items"],
    }


@router.get("/catalog")
async def cinema_catalog(
    request: Request,
    profile_id: str | None = Query(default=None),
    kind: str = Query(default="ALL"),
    status: str | None = Query(default=None),
    year: int | None = Query(default=None),
    year_from: int | None = Query(default=None),
    year_to: int | None = Query(default=None),
    tag: str | None = Query(default=None),
    list_status: str | None = Query(default=None),
    q: str | None = Query(default=None),
    sort: Literal["new", "popular", "rating"] = Query(default="new"),
    source: Literal["hybrid", "local", "remote"] = Query(default="hybrid"),
    lang: str | None = Query(default=None),
    playable_only: bool = Query(default=False),
    upcoming_only: bool = Query(default=False),
    catalog_mode: Literal["playable_only", "smart", "all"] | None = Query(default=None),
    require_ru_en: bool | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=24, ge=1, le=120),
    offset: int | None = Query(default=None, ge=0),
) -> dict[str, Any]:
    db = request.app.state.db
    pid = await _resolve_profile_id(request, profile_id)
    prefs = await _load_profile_display_prefs(db, pid)
    eff_require_ru_en = prefs["require_ru_en_metadata"] if require_ru_en is None else require_ru_en

    kind_up = kind.strip().upper()
    if kind_up not in VALID_KINDS:
        raise ApiError(400, "INVALID_KIND", f"РќРµРїРѕРґРґРµСЂР¶РёРІР°РµРјС‹Р№ РјРёСЂ РєРѕРЅС‚РµРЅС‚Р° '{kind}'")

    effective_page = page
    if offset is not None and page == 1 and offset > 0:
        effective_page = (offset // max(1, limit)) + 1

    settings = request.app.state.settings
    harvester = getattr(request.app.state, "catalog_harvester", None)
    ram_cache = getattr(request.app.state, "ram_cache", None)
    persist_flag = bool(getattr(settings, "harvester_enabled", True))

    year_rows = await db.fetchall("SELECT DISTINCT year FROM titles ORDER BY year DESC")
    tag_rows = await db.fetchall(
        "SELECT DISTINCT tag_code FROM title_tags WHERE tag_type = 'TOPIC' ORDER BY tag_code ASC"
    )
    db_years = {int(r["year"]) for r in year_rows}

    # Hybrid 3-tier search (FTS5 local + live remote fallback + write-through)
    if q and len(q.strip()) >= 2 and not list_status:
        fed = await federated_search_titles(
            db,
            request.app.state.provider_registry,
            getattr(request.app.state, "transient_catalog", None),
            query=q.strip(),
            profile_id=pid,
            content_kinds=[kind_up] if kind_up != "ALL" else None,
            limit=max(limit, 48),
            per_provider_limit=12,
            timeout_sec=getattr(settings, "federated_search_timeout_sec", 3.8),
            allow_network_providers=_allow_network_providers(request),
            persist_to_db=persist_flag,
            db_path=getattr(settings, "db_path", None),
            max_db_size_mb=int(getattr(settings, "max_db_size_mb", 5120)),
            source_mode=source,
            selected_lang=lang,
            allowed_languages=None if lang else prefs["preferred_languages"],
            excluded_languages=prefs["excluded_languages"],
            require_ru_en_meta=eff_require_ru_en,
            playable_only=playable_only,
            upcoming_only=upcoming_only,
            catalog_mode=catalog_mode,
        )
        items = fed["items"]
        if status:
            st_up = status.strip().upper()
            items = [c for c in items if str(c["series_status"]).upper() == st_up]
        if year is not None:
            items = [c for c in items if int(c["year"]) == year]
        if year_from is not None:
            items = [c for c in items if int(c["year"] or 0) >= year_from]
        if year_to is not None:
            items = [c for c in items if int(c["year"] or 0) <= year_to]
        start_idx = (effective_page - 1) * limit
        page_items = items[start_idx : start_idx + limit]
        has_more = (start_idx + limit) < len(items)
        all_years = sorted(db_years | {int(c["year"]) for c in items if c.get("year")}, reverse=True)
        return {
            "profile_id": pid,
            "source": source,
            "page": effective_page,
            "limit": limit,
            "total": len(items),
            "has_more": has_more,
            "items": page_items,
            "available_years": all_years,
            "available_tags": [str(r["tag_code"]) for r in tag_rows],
            "provider_statuses": fed["provider_statuses"],
        }

    # User personal lists and topic-filtered views read directly from materialized SQLite
    if (list_status and list_status.strip().upper() in VALID_LIST_STATUSES and list_status.strip().upper() != "NONE") or tag:
        clauses: list[str] = ["s.enabled = 1"]
        params: list[Any] = [pid]
        if kind_up != "ALL":
            clauses.append("t.content_kind = ?")
            params.append(kind_up)
        if status and status.strip().upper() in ("ONGOING", "COMPLETED", "RELEASED", "ANNOUNCED"):
            clauses.append("t.series_status = ?")
            params.append(status.strip().upper())
        if year is not None:
            clauses.append("t.year = ?")
            params.append(year)
        if year_from is not None:
            clauses.append("t.year >= ?")
            params.append(year_from)
        if year_to is not None:
            clauses.append("t.year <= ?")
            params.append(year_to)
        if tag:
            clauses.append(
                "EXISTS (SELECT 1 FROM title_tags tt WHERE tt.title_id = t.title_id AND tt.tag_code = ?)"
            )
            params.append(tag.strip().upper())
        if list_status and list_status.strip().upper() in VALID_LIST_STATUSES and list_status.strip().upper() != "NONE":
            clauses.append("pts.web_list_status = ?")
            params.append(list_status.strip().upper())
        if q and q.strip():
            clauses.append("t.search_text LIKE ?")
            params.append(f"%{q.strip().casefold()}%")

        where_sql = f"WHERE {' AND '.join(clauses)}"
        order_sql = {
            "popular": "CASE WHEN t.year >= 2010 THEN 0 ELSE 1 END, t.rating DESC, t.year DESC, t.title ASC",
            "new": "CASE WHEN t.year >= 2010 THEN 0 ELSE 1 END, t.year DESC, t.rating DESC, t.title ASC",
            "rating": "t.rating DESC, t.title ASC",
        }[sort]

        count_row = await db.fetchone(
            f"""
            SELECT COUNT(*) AS cnt
            FROM titles t
            JOIN sources s ON s.source_id = t.source_id
            LEFT JOIN profile_title_state pts ON pts.profile_id = ? AND pts.title_id = t.title_id
            {where_sql}
            """,
            params,
        )
        total = int(count_row["cnt"]) if count_row else 0
        sql_offset = offset if offset is not None else (effective_page - 1) * limit
        rows = await db.fetchall(
            f"""
            SELECT t.*, s.provider_key, pts.watch_state, pts.web_list_status, pts.current_episode_id, pts.new_episode_id,
                   {_RELEASED_EPISODES_COUNT_SQL} AS episodes_count,
                   (SELECT COUNT(*) FROM cached_episodes ce WHERE ce.title_id = t.title_id AND ce.status = 'READY') AS cached_episodes_count
            FROM titles t
            JOIN sources s ON s.source_id = t.source_id
            LEFT JOIN profile_title_state pts ON pts.profile_id = ? AND pts.title_id = t.title_id
            {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """,
            [*params, limit, sql_offset],
        )
        return {
            "profile_id": pid,
            "page": effective_page,
            "limit": limit,
            "total": total,
            "has_more": (sql_offset + limit) < total,
            "items": [_serialize_title_card(r) for r in rows],
            "available_years": sorted(db_years, reverse=True),
            "available_tags": [str(r["tag_code"]) for r in tag_rows],
        }

    # Tier-1 RAM LRU Cache lookup for hot catalog pages (skip for live remote revalidation)
    cache_key = (
        f"catalog:{pid}:{source}:{kind_up}:{status or ''}:{year or ''}:"
        f"{year_from or ''}:{year_to or ''}:{lang or ''}:{int(playable_only)}:"
        f"{int(upcoming_only)}:{catalog_mode or ''}:{int(eff_require_ru_en)}:{sort}:{effective_page}:{limit}"
    )
    if ram_cache is not None and not q and source != "remote":
        cached_resp = ram_cache.get(cache_key)
        if cached_resp is not None:
            if harvester is not None:
                harvester.enqueue_prefetch(kind_up, effective_page)
            return cached_resp

    # Paged hybrid / local-first / remote-revalidate catalog
    live_page = await federated_fetch_catalog_page(
        db,
        request.app.state.provider_registry,
        getattr(request.app.state, "transient_catalog", None),
        profile_id=pid,
        kind=kind_up,
        page=effective_page,
        limit=limit,
        status_filter=status,
        year=year,
        year_from=year_from,
        year_to=year_to,
        sort=sort,
        timeout_sec=getattr(settings, "federated_search_timeout_sec", 3.8),
        allow_network_providers=_allow_network_providers(request),
        persist_to_db=persist_flag,
        db_path=getattr(settings, "db_path", None),
        max_db_size_mb=int(getattr(settings, "max_db_size_mb", 5120)),
        source_mode=source,
        selected_lang=lang,
        allowed_languages=None if lang else prefs["preferred_languages"],
        excluded_languages=prefs["excluded_languages"],
        require_ru_en_meta=eff_require_ru_en,
        playable_only=playable_only,
        upcoming_only=upcoming_only,
        catalog_mode=catalog_mode,
    )
    all_years = sorted(
        db_years | {int(c["year"]) for c in live_page["items"] if c.get("year")},
        reverse=True,
    )
    response_payload = {
        "profile_id": pid,
        "source": source,
        "page": live_page["page"],
        "limit": live_page["limit"],
        "total": live_page["total"],
        "has_more": live_page["has_more"],
        "items": live_page["items"],
        "available_years": all_years,
        "available_tags": [str(r["tag_code"]) for r in tag_rows],
        "providers_queried": live_page["providers_queried"],
    }
    if ram_cache is not None and not q and source != "remote" and live_page["items"]:
        ram_cache.set(cache_key, response_payload)
    if harvester is not None:
        harvester.enqueue_prefetch(kind_up, effective_page)
    return response_payload


@router.post("/playable-probe")
async def enqueue_playable_probe(
    body: PlayableProbeRequest,
    request: Request,
) -> dict[str, Any]:
    """Silently queue background availability probes for unknown visible cards and return known statuses."""
    db = request.app.state.db
    cleaned = [str(tid).strip() for tid in body.title_ids if str(tid).strip()][:60]
    if not cleaned:
        return {"queued": 0, "statuses": {}}

    placeholders = ",".join("?" for _ in cleaned)
    rows = await db.fetchall(
        f"SELECT title_id, playable_status FROM titles WHERE title_id IN ({placeholders})",
        cleaned,
    )
    statuses: dict[str, str] = {}
    unknown_ids: list[str] = []
    for r in rows:
        tid = str(r["title_id"])
        st = str(r["playable_status"] or "unknown")
        statuses[tid] = st
        if st == "unknown":
            unknown_ids.append(tid)

    harvester = getattr(request.app.state, "catalog_harvester", None)
    queued = 0
    if harvester is not None and unknown_ids and hasattr(harvester, "enqueue_playable_checks"):
        queued = harvester.enqueue_playable_checks(unknown_ids)
    return {"queued": queued, "statuses": statuses}


@router.get("/calendar")
async def cinema_calendar(
    request: Request,
    profile_id: str | None = Query(default=None),
    kinds: str | None = Query(default=None),
) -> dict[str, Any]:
    db = request.app.state.db
    pid = await _resolve_profile_id(request, profile_id)

    valid_kinds = {"MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"}
    wanted_kinds = [
        k
        for k in dict.fromkeys(
            str(k or "").strip().upper() for k in (kinds or "").split(",")
        )
        if k in valid_kinds
    ]
    kind_sql = ""
    kind_params: list[Any] = []
    if wanted_kinds:
        kind_sql = f" AND t.content_kind IN ({','.join('?' * len(wanted_kinds))})"
        kind_params = list(wanted_kinds)

    ongoing_rows = await db.fetchall(
        f"""
        SELECT t.*, pts.watch_state, pts.web_list_status, pts.current_episode_id, pts.new_episode_id,
               {_RELEASED_EPISODES_COUNT_SQL} AS episodes_count
        FROM titles t
        JOIN sources s ON s.source_id = t.source_id AND s.enabled = 1
        LEFT JOIN profile_title_state pts ON pts.profile_id = ? AND pts.title_id = t.title_id
        WHERE t.series_status = 'ONGOING'{kind_sql}
        ORDER BY COALESCE(t.air_day_of_week, 99) ASC, t.rating DESC
        """,
        (pid, *kind_params),
    )

    days_map: dict[int, list[dict[str, Any]]] = {d: [] for d in range(1, 8)}
    unscheduled: list[dict[str, Any]] = []
    for r in ongoing_rows:
        card = _serialize_title_card(r)
        dow = r["air_day_of_week"]
        if dow is not None and 1 <= int(dow) <= 7:
            days_map[int(dow)].append(card)
        else:
            unscheduled.append(card)

    new_ep_rows = await db.fetchall(
        f"""
        SELECT t.*, pts.watch_state, pts.web_list_status, pts.current_episode_id, pts.new_episode_id,
               e.episode_id AS latest_episode_id, e.season_number AS latest_season,
               e.episode_number AS latest_episode, e.title AS latest_episode_title,
               e.air_date AS latest_episode_air_date,
               {_RELEASED_EPISODES_COUNT_SQL} AS episodes_count
        FROM titles t
        JOIN sources s ON s.source_id = t.source_id AND s.enabled = 1
        LEFT JOIN profile_title_state pts ON pts.profile_id = ? AND pts.title_id = t.title_id
        JOIN episodes e ON e.title_id = t.title_id
          AND e.episode_id = COALESCE(
              pts.new_episode_id,
              {_LATEST_AIRED_EPISODE_SQL}
          )
        WHERE (pts.watch_state = 'NEW_EPISODE_AVAILABLE' OR t.series_status = 'ONGOING'){kind_sql}
        ORDER BY CASE WHEN pts.watch_state = 'NEW_EPISODE_AVAILABLE' THEN 0 ELSE 1 END,
                 e.updated_at DESC
        LIMIT 12
        """,
        (pid, *kind_params),
    )
    new_episodes = []
    for r in new_ep_rows:
        card = _serialize_title_card(r)
        card.update(
            {
                "latest_episode_id": str(r["latest_episode_id"]),
                "latest_season": int(r["latest_season"]),
                "latest_episode": int(r["latest_episode"]),
                "latest_episode_title": str(r["latest_episode_title"]),
                "latest_episode_air_date": r["latest_episode_air_date"],
                "is_unseen_new": str(r["watch_state"] or "") == "NEW_EPISODE_AVAILABLE",
            }
        )
        new_episodes.append(card)

    return {
        "profile_id": pid,
        "kinds": wanted_kinds,
        "days": [
            {
                "day_of_week": d,
                "label": WEEKDAY_LABELS[d],
                "items": days_map[d],
            }
            for d in range(1, 8)
        ],
        "unscheduled": unscheduled,
        "new_episodes": new_episodes,
    }


@router.get("/titles/by-ref/{source}/{external_id:path}")
async def cinema_title_detail_by_ref(
    source: str,
    external_id: str,
    request: Request,
    profile_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """Resolve routed title page URL /title/:source/:externalId directly on reload (F5)."""
    db = request.app.state.db
    src_clean = source.strip()
    ext_clean = external_id.strip()

    hydrated_tid = await hydrate_title_by_ref(
        db,
        request.app.state.provider_registry,
        request.app.state.image_cache,
        getattr(request.app.state, "transient_catalog", None),
        source=src_clean,
        external_id=ext_clean,
        allow_network=_allow_network_providers(request),
    )
    if hydrated_tid:
        return await cinema_title_detail(hydrated_tid, request, profile_id=profile_id)

    raise ApiError(404, "TITLE_NOT_FOUND", f"РўР°Р№С‚Р» '{src_clean}/{ext_clean}' РЅРµ РЅР°Р№РґРµРЅ")


def _extract_franchise_prefix(title_text: str | None) -> str:
    if not title_text:
        return ""
    cleaned = re.sub(
        r"(?:\bСЃРµР·РѕРЅ\s*\d+|\bseason\s*\d+|\bС‡Р°СЃС‚СЊ\s*\d+|\bpart\s*\d+|\bova\b|\bСЃРїРµС€Р»\b|[:\-вЂ“вЂ”].*$)",
        "",
        str(title_text).casefold(),
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[^\wР°-СЏС‘\s]+", " ", cleaned, flags=re.UNICODE)
    words = [w for w in cleaned.split() if len(w) >= 3]
    return " ".join(words[:3]).strip()


def _has_partial_card_metadata(title_row: Any) -> bool:
    """Return True when card already has poster and episodes (or description for MOVIE)."""
    has_poster = bool(
        str(title_row["poster_url"] or "").strip()
        or str(title_row["poster_source_url"] or "").strip()
    )
    if not has_poster:
        return False
    is_series = str(title_row["type"] or "").upper() == "SERIES"
    if is_series:
        return int(title_row["episodes_count"] or 0) > 0
    return bool(str(title_row["short_description"] or "").strip())


def _is_hydration_in_cooldown(title_id: str) -> bool:
    exp = _HYDRATION_COOLDOWN.get(title_id)
    if exp is None:
        return False
    if exp < time.monotonic():
        _HYDRATION_COOLDOWN.pop(title_id, None)
        return False
    return True


def _mark_hydration_cooldown(title_id: str) -> None:
    if len(_HYDRATION_COOLDOWN) >= _HYDRATION_COOLDOWN_MAX:
        try:
            oldest = next(iter(_HYDRATION_COOLDOWN))
            _HYDRATION_COOLDOWN.pop(oldest, None)
        except StopIteration:
            pass
    _HYDRATION_COOLDOWN[title_id] = time.monotonic() + LAZY_HYDRATION_COOLDOWN_SEC


async def _run_title_hydration(
    db: Any,
    registry: Any,
    *,
    title_id: str,
    source_id: str,
    provider_key: str,
    external_id: str,
) -> bool:
    """Fetch fresh title details & episodes from upstream provider and persist to SQLite."""
    if not provider_key or provider_key == "seed_demo" or not external_id:
        return False
    provider = registry.get(provider_key) if registry is not None else None
    if provider is None or not hasattr(provider, "get_title_details"):
        return False

    cfg: dict[str, Any] = {}
    try:
        src_row = await db.fetchone(
            "SELECT config_json, proxy_mode, proxy_profile_id, proxy_media FROM sources WHERE source_id = ?",
            (source_id,),
        )
        if src_row is not None:
            raw_cfg = src_row["config_json"]
            if raw_cfg:
                parsed_cfg = json.loads(str(raw_cfg))
                if isinstance(parsed_cfg, dict):
                    cfg.update(parsed_cfg)
            proxy_policy = await resolve_source_proxy_policy(db, src_row)
            cfg["_proxy_policy"] = proxy_policy.to_config_dict()
    except Exception:
        pass

    try:
        sig = inspect.signature(provider.get_title_details)
        accepts_cfg = "config" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        coro = (
            provider.get_title_details(external_id, config=cfg)
            if accepts_cfg
            else provider.get_title_details(external_id)
        )
        detail = await asyncio.wait_for(coro, timeout=LAZY_HYDRATION_UPSTREAM_TIMEOUT_SEC)
        if detail is None:
            return False
        cnt = await upsert_catalog_titles(
            db,
            None,
            [detail],
            source_id=source_id,
            cache_images=False,
        )
        if cnt > 0:
            await db.execute(
                """
                UPDATE titles
                SET poster_url = poster_source_url
                WHERE title_id = ?
                  AND (poster_url IS NULL OR trim(poster_url) = '')
                  AND poster_source_url IS NOT NULL
                  AND trim(poster_source_url) != ''
                """,
                (title_id,),
            )
            return True
    except Exception as exc:
        logger.debug("Lazy hydration skipped for %s (%s): %s", title_id, provider_key, exc)
    return False


async def _hydrate_title_singleflight(
    db: Any,
    registry: Any,
    title_row: Any,
    *,
    block_timeout: float,
) -> bool:
    """Per-title single-flight lazy hydration with strict blocking timeout (<= 2.5s)."""
    title_id = str(title_row["title_id"])
    task = _HYDRATION_IN_FLIGHT.get(title_id)
    if task is None or task.done():
        if _is_hydration_in_cooldown(title_id):
            return False
        source_id = str(title_row["source_id"] or "")
        provider_key = str(title_row["provider_key"] or "")
        external_id = str(title_row["external_id"] or "")
        if not provider_key or provider_key == "seed_demo" or not external_id:
            return False

        task = asyncio.create_task(
            _run_title_hydration(
                db,
                registry,
                title_id=title_id,
                source_id=source_id,
                provider_key=provider_key,
                external_id=external_id,
            )
        )
        _HYDRATION_IN_FLIGHT[title_id] = task

        def _cleanup(done_task: asyncio.Task[bool], tid: str = title_id) -> None:
            if _HYDRATION_IN_FLIGHT.get(tid) is done_task:
                _HYDRATION_IN_FLIGHT.pop(tid, None)
            _mark_hydration_cooldown(tid)
            try:
                done_task.exception()
            except BaseException:
                pass

        task.add_done_callback(_cleanup)

    if block_timeout <= 0:
        return False

    clamped_timeout = min(float(block_timeout), 2.5)
    try:
        return bool(await asyncio.wait_for(asyncio.shield(task), timeout=clamped_timeout))
    except asyncio.TimeoutError:
        return False
    except Exception:
        return False


async def _fetch_cinema_title_row(db: Any, pid: str, title_id: str) -> Any:
    return await db.fetchone(
        f"""
        SELECT t.*, s.provider_key, s.name AS source_name,
               pts.watch_state, pts.web_list_status, pts.user_rating,
               pts.current_episode_id, pts.new_episode_id,
               {_RELEASED_EPISODES_COUNT_SQL} AS episodes_count,
               (SELECT COUNT(*) FROM cached_episodes ce WHERE ce.title_id = t.title_id AND ce.status = 'READY') AS cached_episodes_count
        FROM titles t
        LEFT JOIN sources s ON s.source_id = t.source_id
        LEFT JOIN profile_title_state pts ON pts.profile_id = ? AND pts.title_id = t.title_id
        WHERE t.title_id = ?
        """,
        (pid, title_id),
    )


@router.get("/titles/{title_id}")
async def cinema_title_detail(
    title_id: str,
    request: Request,
    profile_id: str | None = Query(default=None),
) -> dict[str, Any]:
    db = request.app.state.db
    pid = await _resolve_profile_id(request, profile_id)
    title_id = await _materialize_or_404(request, title_id)

    title_row = await _fetch_cinema_title_row(db, pid, title_id)
    if title_row is None:
        raise ApiError(404, "TITLE_NOT_FOUND", f"РўР°Р№С‚Р» '{title_id}' РЅРµ РЅР°Р№РґРµРЅ")

    harvester = getattr(request.app.state, "catalog_harvester", None)
    if _has_partial_card_metadata(title_row):
        # Card already has poster + episodes/description: refresh strictly in background (0ms delay)
        if harvester is not None:
            harvester.enqueue_realtime(title_id)
    elif _allow_network_providers(request):
        # Missing poster or episodes: single-flight lazy hydration capped at <= 2.5s
        hydrated = await _hydrate_title_singleflight(
            db,
            request.app.state.provider_registry,
            title_row,
            block_timeout=LAZY_HYDRATION_BLOCKING_TIMEOUT_SEC,
        )
        if hydrated:
            refreshed_row = await _fetch_cinema_title_row(db, pid, title_id)
            if refreshed_row is not None:
                title_row = refreshed_row
        elif harvester is not None:
            harvester.enqueue_realtime(title_id)

    ep_rows = await db.fetchall(
        """
        SELECT e.*, wp.position_sec, wp.is_completed,
               ce.status AS cache_status, ce.size_bytes AS cache_size_bytes,
               ce.total_bytes AS cache_total_bytes, ce.error_message AS cache_error
        FROM episodes e
        LEFT JOIN watch_progress wp
          ON wp.profile_id = ? AND wp.title_id = e.title_id AND wp.episode_id = e.episode_id
        LEFT JOIN cached_episodes ce ON ce.episode_id = e.episode_id
        WHERE e.title_id = ?
        ORDER BY e.season_number ASC, e.episode_number ASC
        """,
        (pid, title_id),
    )

    pref_row = await db.fetchone(
        """
        SELECT studio_name, audio_type, priority_score
        FROM profile_voiceover_prefs
        WHERE profile_id = ? AND content_kind = ?
        ORDER BY priority_score DESC, updated_at DESC
        LIMIT 1
        """,
        (pid, str(title_row["content_kind"])),
    )

    title_pref_row = await db.fetchone(
        """
        SELECT *
        FROM profile_title_prefs
        WHERE profile_id = ? AND title_id = ?
        """,
        (pid, title_id),
    )

    tag_rows = await db.fetchall(
        "SELECT tag_type, tag_code FROM title_tags WHERE title_id = ? ORDER BY tag_type, tag_code",
        (title_id,),
    )

    ext = ext_to_dict(await get_title_external_ids(db, title_id))

    # Related seasons / sequels shelf (same franchise prefix or matching original title root)
    related_cards: list[dict[str, Any]] = []
    prefix_ru = _extract_franchise_prefix(title_row["title"])
    prefix_orig = _extract_franchise_prefix(title_row["original_title"])
    rel_clauses: list[str] = []
    rel_params: list[Any] = [pid, title_id, str(title_row["content_kind"])]
    if len(prefix_ru) >= 4:
        rel_clauses.append("t.search_text LIKE ?")
        rel_params.append(f"%{prefix_ru}%")
    if len(prefix_orig) >= 4 and prefix_orig != prefix_ru:
        rel_clauses.append("t.search_text LIKE ?")
        rel_params.append(f"%{prefix_orig}%")
    if rel_clauses:
        rel_rows = await db.fetchall(
            f"""
            SELECT t.*, s.provider_key, pts.watch_state, pts.web_list_status,
                   pts.current_episode_id, pts.new_episode_id,
                   {_RELEASED_EPISODES_COUNT_SQL} AS episodes_count,
                   (SELECT COUNT(*) FROM cached_episodes ce WHERE ce.title_id = t.title_id AND ce.status = 'READY') AS cached_episodes_count
            FROM titles t
            JOIN sources s ON s.source_id = t.source_id AND s.enabled = 1
            LEFT JOIN profile_title_state pts ON pts.profile_id = ? AND pts.title_id = t.title_id
            WHERE t.title_id != ?
              AND t.content_kind = ?
              AND ({' OR '.join(rel_clauses)})
            ORDER BY t.year ASC, t.title ASC
            LIMIT 10
            """,
            rel_params,
        )
        related_cards = [_serialize_title_card(rr) for rr in rel_rows]

    today_iso = utc_today_iso()
    best_by_key: dict[tuple[int, int], tuple[int, Any]] = {}
    for er in ep_rows:
        has_activity = bool(er["position_sec"] or er["is_completed"] or er["cache_status"])
        air_raw = er["air_date"] if "air_date" in er.keys() else None
        if not has_activity and str(title_row["type"] or "SERIES") != "MOVIE":
            if is_future_air_date(str(air_raw) if air_raw else None, today_iso=today_iso):
                continue
        try:
            _at = json.loads(str(er["available_audio_json"]))
        except Exception:
            _at = []
        score = 0
        if er["position_sec"]:
            score += 10
        if er["is_completed"]:
            score += 20
        if er["cache_status"]:
            score += 5
        score += len(_at) if isinstance(_at, list) else 0
        _key = (int(er["season_number"]), int(er["episode_number"]))
        _prev = best_by_key.get(_key)
        if _prev is None or score > _prev[0]:
            best_by_key[_key] = (score, er)
    ep_rows = [v[1] for v in best_by_key.values()]

    seasons_map: dict[int, list[dict[str, Any]]] = {}
    all_studios: list[dict[str, str]] = []
    seen_studios: set[tuple[str, str]] = set()

    for er in ep_rows:
        try:
            audio_tracks = json.loads(str(er["available_audio_json"]))
        except Exception:
            audio_tracks = []
        for tr in audio_tracks:
            key = (str(tr.get("studio_name") or ""), str(tr.get("audio_type") or "DUB"))
            if key[0] and key not in seen_studios:
                seen_studios.add(key)
                all_studios.append(
                    {
                        "studio_name": key[0],
                        "audio_label": str(tr.get("audio_label") or key[0]),
                        "audio_type": key[1],
                        "lang": str(tr.get("lang") or "ru"),
                    }
                )
        s_num = int(er["season_number"])
        c_status = str(er["cache_status"]) if er["cache_status"] else "NONE"
        c_sz = int(er["cache_size_bytes"] or 0)
        c_tot = int(er["cache_total_bytes"] or 0)
        c_pct = 100 if c_status == "READY" else (min(99, int((c_sz * 100) / c_tot)) if c_tot > 0 else 0)
        seasons_map.setdefault(s_num, []).append(
            {
                "episode_id": str(er["episode_id"]),
                "season_number": s_num,
                "episode_number": int(er["episode_number"]),
                "title": str(er["title"]),
                "subtitle": er["subtitle"],
                "duration_sec": int(er["duration_sec"] or 0),
                "intro_start_sec": er["intro_start_sec"],
                "intro_end_sec": er["intro_end_sec"],
                "credits_start_sec": er["credits_start_sec"],
                "air_date": er["air_date"],
                "position_sec": int(er["position_sec"] or 0),
                "is_completed": bool(er["is_completed"] or 0),
                "available_audio": audio_tracks,
                "cache_status": c_status,
                "cache_progress_percent": c_pct,
                "cache_size_bytes": c_sz,
                "cache_error": er["cache_error"],
            }
        )

    card = _serialize_title_card(title_row)
    card["episodes_count"] = count_released_episodes(
        [
            {
                "season_number": int(er["season_number"]),
                "episode_number": int(er["episode_number"]),
                "air_date": er["air_date"] if "air_date" in er.keys() else None,
            }
            for er in ep_rows
        ],
        content_type=str(title_row["type"] or "SERIES"),
        today_iso=today_iso,
    )
    card.update(
        {
            "source_name": title_row["source_name"],
            "short_description": str(title_row["short_description"]),
            "cast_text": str(title_row["cast_text"]),
            "user_rating": title_row["user_rating"],
            "tags": [{"type": str(t["tag_type"]), "code": str(t["tag_code"])} for t in tag_rows],
            "external_ids": ext,
            "match_info": {
                "source": ext.get("match_source")
                or ("aniliberty" if ext.get("aniliberty_alias") else ("hdrezka" if ext.get("rezka_url") else None)),
                "label": ext.get("match_label") or ext.get("aniliberty_alias") or ext.get("rezka_url"),
                "confidence": ext.get("match_confidence"),
                "aniliberty_alias": ext.get("aniliberty_alias"),
                "rezka_url": ext.get("rezka_url"),
                "imdb_id": ext.get("imdb_id"),
                "tmdb_id": ext.get("tmdb_id"),
                "shikimori_id": ext.get("shikimori_id"),
                "mal_id": ext.get("mal_id"),
            },
            "related_titles": related_cards,
            "available_studios": all_studios,
            "preferred_studio": (
                {
                    "studio_name": str(title_pref_row["studio_name"]),
                    "audio_type": str(title_pref_row["audio_type"]),
                }
                if (title_pref_row and title_pref_row["studio_name"])
                else (
                    {
                        "studio_name": str(pref_row["studio_name"]),
                        "audio_type": str(pref_row["audio_type"]),
                    }
                    if pref_row
                    else None
                )
            ),
            "title_pref": _serialize_title_pref_row(title_pref_row),
            "seasons": [
                {"season_number": s, "episodes": sorted(eps, key=lambda e: int(e["episode_number"]))}
                for s, eps in sorted(seasons_map.items(), key=lambda kv: (1 if kv[0] == 0 else 0, kv[0]))
            ],
        }
    )
    return card


@router.get("/titles/{title_id}/streams")
async def cinema_title_streams(
    title_id: str,
    request: Request,
    profile_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """Independent fast endpoint for title voiceovers, stream status & release match metadata."""
    db = request.app.state.db
    pid = await _resolve_profile_id(request, profile_id)
    resolved_tid = await _materialize_or_404(request, title_id)

    title_row = await db.fetchone(
        "SELECT title_id, content_kind, playable_status FROM titles WHERE title_id = ?",
        (resolved_tid,),
    )
    if title_row is None:
        raise ApiError(404, "TITLE_NOT_FOUND", f"РўР°Р№С‚Р» '{title_id}' РЅРµ РЅР°Р№РґРµРЅ")

    ep_rows = await db.fetchall(
        """
        SELECT episode_id, available_audio_json
        FROM episodes
        WHERE title_id = ?
        ORDER BY season_number ASC, episode_number ASC
        """,
        (resolved_tid,),
    )

    available_studios_map: dict[str, dict[str, str]] = {}
    episodes_audio: dict[str, list[dict[str, Any]]] = {}
    for ep in ep_rows:
        try:
            tracks = json.loads(str(ep["available_audio_json"] or "[]"))
            if not isinstance(tracks, list):
                tracks = []
        except Exception:
            tracks = []
        ep_id = str(ep["episode_id"])
        episodes_audio[ep_id] = tracks
        for tr in tracks:
            if not isinstance(tr, dict):
                continue
            st = str(tr.get("studio_name") or tr.get("audio_label") or "").strip()
            if st and st not in available_studios_map:
                available_studios_map[st] = {
                    "studio_name": st,
                    "audio_type": str(tr.get("audio_type") or "DUB"),
                    "audio_label": str(tr.get("audio_label") or st),
                }

    pref_row = await db.fetchone(
        """
        SELECT studio_name, audio_type
        FROM profile_voiceover_prefs
        WHERE profile_id = ? AND content_kind = ?
        ORDER BY priority_score DESC, updated_at DESC
        LIMIT 1
        """,
        (pid, str(title_row["content_kind"])),
    )
    title_pref_row = await db.fetchone(
        """
        SELECT *
        FROM profile_title_prefs
        WHERE profile_id = ? AND title_id = ?
        """,
        (pid, resolved_tid),
    )
    ext = ext_to_dict(await get_title_external_ids(db, resolved_tid))

    playable_status = (
        str(title_row["playable_status"])
        if "playable_status" in title_row.keys() and title_row["playable_status"]
        else "unknown"
    )
    if playable_status == "unknown":
        harvester = getattr(request.app.state, "catalog_harvester", None)
        if harvester is not None:
            harvester.enqueue_playable_checks([resolved_tid])

    return {
        "title_id": resolved_tid,
        "playable_status": playable_status,
        "available_studios": list(available_studios_map.values()),
        "preferred_studio": (
            str(title_pref_row["studio_name"])
            if (title_pref_row and title_pref_row["studio_name"])
            else (str(pref_row["studio_name"]) if pref_row else None)
        ),
        "title_pref": _serialize_title_pref_row(title_pref_row),
        "match_info": {
            "source": ext.get("match_source")
            or (
                "aniliberty"
                if ext.get("aniliberty_alias")
                else ("hdrezka" if ext.get("rezka_url") else None)
            ),
            "label": ext.get("match_label")
            or ext.get("aniliberty_alias")
            or ext.get("rezka_url"),
            "confidence": ext.get("match_confidence"),
            "aniliberty_alias": ext.get("aniliberty_alias"),
            "rezka_url": ext.get("rezka_url"),
        },
        "episodes_audio": episodes_audio,
    }


@router.patch("/titles/{title_id}/list")
async def update_title_list_status(
    title_id: str,
    body: ListStatusPatchRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    pid = await _resolve_profile_id(request, body.profile_id)
    title_id = await _materialize_or_404(request, title_id)

    title = await db.fetchone(
        "SELECT title_id FROM titles WHERE title_id = ?", (title_id,)
    )
    if title is None:
        raise ApiError(404, "TITLE_NOT_FOUND", f"РўР°Р№С‚Р» '{title_id}' РЅРµ РЅР°Р№РґРµРЅ")

    now_str = now_iso()
    mapped_watch_state = {
        "NONE": "UNWATCHED",
        "PLANNED": "UNWATCHED",
        "WATCHING": "IN_PROGRESS",
        "ON_HOLD": "IN_PROGRESS",
        "COMPLETED": "WATCHED",
        "DROPPED": "DROPPED",
    }[body.list_status]

    await db.execute(
        """
        INSERT INTO profile_title_state (
            profile_id, title_id, watch_state, web_list_status, updated_at
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(profile_id, title_id) DO UPDATE SET
            web_list_status = excluded.web_list_status,
            watch_state = CASE
                WHEN excluded.web_list_status IN ('COMPLETED', 'DROPPED') THEN excluded.watch_state
                WHEN profile_title_state.watch_state = 'UNWATCHED' AND excluded.web_list_status = 'WATCHING' THEN 'IN_PROGRESS'
                ELSE profile_title_state.watch_state
            END,
            updated_at = excluded.updated_at
        """,
        (pid, title_id, mapped_watch_state, body.list_status, now_str),
    )

    return {
        "profile_id": pid,
        "title_id": title_id,
        "web_list_status": body.list_status,
    }


@router.post("/playback/resolve")
async def cinema_resolve_playback(
    body: CinemaPlaybackResolveRequest,
    request: Request,
) -> dict[str, Any]:
    """Resolve stream via PlaybackService waterfall with studio/audio_type persistence."""
    db = request.app.state.db
    registry = request.app.state.provider_registry
    settings = request.app.state.settings
    pid = await _resolve_profile_id(request, body.profile_id)
    resolved_title_id = await _materialize_or_404(request, body.title_id)
    body = body.model_copy(update={"title_id": resolved_title_id})

    title_row = await db.fetchone(
        "SELECT title_id, content_kind FROM titles WHERE title_id = ?",
        (body.title_id,),
    )
    if title_row is None:
        raise ApiError(404, "TITLE_NOT_FOUND", f"Тайтл '{body.title_id}' не найден")

    ep_check = await db.fetchone(
        "SELECT available_audio_json FROM episodes WHERE title_id = ? AND episode_id = ?",
        (body.title_id, body.episode_id),
    )
    if ep_check is None:
        raise ApiError(404, "EPISODE_NOT_FOUND", f"Серия '{body.episode_id}' не найдена")

    content_kind = str(title_row["content_kind"])
    now = utc_now()
    now_str = to_iso_utc(now)
    assert now_str is not None

    try:
        available_audio = json.loads(str(ep_check["available_audio_json"]))
    except Exception:
        available_audio = []

    preferred_override: list[str] | None = None
    chosen_audio_type = body.audio_type
    effective_studio = body.studio_name.strip() if body.studio_name and body.studio_name.strip() else None
    requested_studio_key = body.studio_key.strip() if body.studio_key and body.studio_key.strip() else None
    requested_variant_id = body.variant_id.strip() if body.variant_id and body.variant_id.strip() else None

    saved_pref = await db.fetchone(
        "SELECT * FROM profile_title_prefs WHERE profile_id = ? AND title_id = ?",
        (pid, body.title_id),
    )
    saved_pref_keys = saved_pref.keys() if saved_pref is not None else ()
    saved_transport = (
        str(saved_pref["preferred_transport"])
        if saved_pref is not None and "preferred_transport" in saved_pref_keys and saved_pref["preferred_transport"]
        else None
    )
    saved_source_id = (
        str(saved_pref["preferred_source_id"])
        if saved_pref is not None and "preferred_source_id" in saved_pref_keys and saved_pref["preferred_source_id"]
        else None
    )
    saved_info_hash = (
        str(saved_pref["preferred_info_hash"])
        if saved_pref is not None and "preferred_info_hash" in saved_pref_keys and saved_pref["preferred_info_hash"]
        else None
    )
    saved_prefer_transcode = (
        bool(int(saved_pref["prefer_transcode"] or 0))
        if saved_pref is not None and "prefer_transcode" in saved_pref_keys
        else False
    )

    if not effective_studio and not requested_studio_key and not requested_variant_id:
        if saved_pref and saved_pref["studio_name"]:
            effective_studio = str(saved_pref["studio_name"])
            if not chosen_audio_type and saved_pref["audio_type"]:
                chosen_audio_type = str(saved_pref["audio_type"])  # type: ignore[assignment]

    if effective_studio:
        if not chosen_audio_type:
            match_tr = next(
                (t for t in available_audio if str(t.get("studio_name")) == effective_studio),
                None,
            )
            chosen_audio_type = str(match_tr.get("audio_type") or "DUB") if match_tr else "DUB"
        if body.studio_name:
            max_row = await db.fetchone(
                """
                SELECT MAX(priority_score) AS mx
                FROM profile_voiceover_prefs
                WHERE profile_id = ? AND content_kind = ?
                """,
                (pid, content_kind),
            )
            new_score = max(10.0, float(max_row["mx"] or 0.0) + 5.0)
            await db.execute(
                """
                INSERT INTO profile_voiceover_prefs (
                    profile_id, content_kind, studio_name, audio_type, priority_score, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, content_kind, studio_name, audio_type) DO UPDATE SET
                    priority_score = excluded.priority_score,
                    updated_at = excluded.updated_at
                """,
                (pid, content_kind, effective_studio, chosen_audio_type, new_score, now_str),
            )
        preferred_override = [effective_studio]

    effective_transport = body.preferred_transport or (None if requested_variant_id else saved_transport)
    effective_source_id = (
        None
        if (requested_variant_id or (body.preferred_transport and body.preferred_transport != saved_transport))
        else saved_source_id
    )
    effective_info_hash = (
        None
        if (requested_variant_id or body.preferred_transport == "http")
        else saved_info_hash
    )
    if body.prefer_remux:
        effective_prefer_remux = True
    elif body.prefer_transcode is not None:
        effective_prefer_remux = bool(body.prefer_transcode)
    else:
        effective_prefer_remux = saved_prefer_transcode

    stream_tracker = getattr(request.app.state, "stream_tracker", None)
    if stream_tracker is not None:
        stream_tracker.mark_active(body.title_id)

    bundle = await PlaybackService.resolve_stream_chain(
        db,
        registry,
        settings,
        profile_id=pid,
        title_id=body.title_id,
        episode_id=body.episode_id,
        max_height=body.max_height,
        capabilities={},
        preferred_voiceovers=preferred_override,
        force_refresh=body.force_refresh,
        variant_pool_cache=getattr(request.app.state, "variant_pool_cache", None),
        variant_id=requested_variant_id,
        studio_key=requested_studio_key,
        audio_type=chosen_audio_type,
        preferred_transport=effective_transport,
        preferred_source_id=effective_source_id,
        preferred_info_hash=effective_info_hash,
        include_torrents=body.include_torrents,
        prefer_remux=effective_prefer_remux,
    )
    title_full = bundle["title_row"]
    ep_row = bundle["ep_row"]
    resolved = bundle["resolved"]
    stream_id = bundle["stream_id"]

    # Persist per-profile per-title sticky preferences (migration 011 schema) for cross-episode continuity
    saved_studio = (
        resolved.studio_name
        if (requested_variant_id or requested_studio_key)
        else (effective_studio or resolved.studio_name)
    )
    saved_audio_type = (
        resolved.audio_type
        if (requested_variant_id or requested_studio_key)
        else (chosen_audio_type or resolved.audio_type or "DUB")
    )
    if saved_audio_type not in ("DUB", "SUB", "ORIGINAL"):
        saved_audio_type = "DUB"

    resolved_transport = str(bundle.get("transport") or "http")
    explicit_switch = bool(requested_variant_id or body.preferred_transport)
    persisted_transport = (
        resolved_transport
        if explicit_switch and resolved_transport in ("torrent", "http")
        else (saved_transport or (resolved_transport if resolved_transport in ("torrent", "http") else None))
    )
    persisted_source_id = (
        str(bundle.get("winning_source_id") or "") or None
        if explicit_switch or not saved_source_id
        else saved_source_id
    )
    if resolved_transport == "torrent":
        persisted_info_hash = (
            str(bundle.get("selected_info_hash") or "") or saved_info_hash
            if explicit_switch or not saved_info_hash
            else saved_info_hash
        )
    elif explicit_switch:
        persisted_info_hash = None
    else:
        persisted_info_hash = saved_info_hash

    if body.prefer_transcode is not None:
        persisted_prefer_transcode = 1 if body.prefer_transcode else 0
    elif body.prefer_remux:
        persisted_prefer_transcode = 1
    else:
        persisted_prefer_transcode = 1 if saved_prefer_transcode else 0

    await db.execute(
        """
        INSERT INTO profile_title_prefs (
            profile_id, title_id, studio_name, audio_type, max_height,
            preferred_transport, preferred_source_id, preferred_info_hash, prefer_transcode,
            updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(profile_id, title_id) DO UPDATE SET
            studio_name = COALESCE(excluded.studio_name, profile_title_prefs.studio_name),
            audio_type = excluded.audio_type,
            max_height = excluded.max_height,
            preferred_transport = excluded.preferred_transport,
            preferred_source_id = excluded.preferred_source_id,
            preferred_info_hash = excluded.preferred_info_hash,
            prefer_transcode = excluded.prefer_transcode,
            updated_at = excluded.updated_at
        """,
        (
            pid,
            body.title_id,
            saved_studio,
            saved_audio_type,
            body.max_height,
            persisted_transport,
            persisted_source_id,
            persisted_info_hash,
            persisted_prefer_transcode,
            now_str,
        ),
    )

    prog = await db.fetchone(
        """
        SELECT position_sec, is_completed
        FROM watch_progress
        WHERE profile_id = ? AND title_id = ? AND episode_id = ?
        """,
        (pid, body.title_id, body.episode_id),
    )
    resume_sec = int(prog["position_sec"]) if (prog and int(prog["is_completed"]) == 0) else 0

    s_num = int(ep_row["season_number"])
    e_num = int(ep_row["episode_number"])
    prev_ep, next_ep = await find_adjacent_episodes(db, body.title_id, s_num, e_num)

    real_available_audio = bundle.get("available_audio")
    effective_available_audio = real_available_audio if real_available_audio else available_audio

    return {
        "stream_id": stream_id,
        "title_id": body.title_id,
        "episode_id": body.episode_id,
        "display_title": str(title_full["title"]),
        "display_subtitle": (
            str(title_full["year"])
            if str(title_full["type"]) == "MOVIE"
            else f"Сезон {s_num} · Серия {e_num}"
        ),
        "stream_url": bundle["stream_url"],
        "fallback_url": bundle["fallback_url"],
        "remux_url": bundle.get("remux_url"),
        "transport": str(bundle.get("transport") or "http"),
        "selected_variant_id": bundle.get("selected_variant_id"),
        "selected_studio_key": bundle.get("selected_studio_key"),
        "format": resolved.format,
        "resolution_height": resolved.resolution_height,
        "audio_label": resolved.audio_label,
        "selected_studio": resolved.studio_name,
        "selected_audio_type": resolved.audio_type,
        "available_audio": effective_available_audio,
        "subtitles": getattr(resolved, "subtitles", []) or [],
        "prefer_anime_original_no_subs": bool(bundle.get("prefer_anime_original_no_subs", False)),
        "disable_subtitles_default": bool(
            bundle.get("prefer_anime_original_no_subs", False)
            and str(title_full["content_kind"]) == "ANIME"
        ),
        "is_cached": bool(bundle.get("is_cached", False)),
        "duration_sec": int(bundle.get("duration_sec") or ep_row["duration_sec"] or 0),
        "quality_variants": bundle.get("quality_variants") or [],
        "alternative_streams": bundle.get("alternative_streams") or [],
        "playback_options": bundle.get("playback_options"),
        "torrent_meta": bundle.get("torrent_meta"),
        "resume_position_sec": resume_sec,
        "intro_start_sec": ep_row["intro_start_sec"],
        "intro_end_sec": ep_row["intro_end_sec"],
        "credits_start_sec": ep_row["credits_start_sec"],
        "next_episode": dict(next_ep) if next_ep else None,
        "prev_episode": dict(prev_ep) if prev_ep else None,
        "expires_at": bundle["expires_str"],
    }


@router.post("/progress")
async def cinema_save_progress(
    body: CinemaProgressRequest,
    request: Request,
) -> dict[str, Any]:
    """Save web player playback progress to shared watch_progress table (source='WEB_CLIENT')."""
    db = request.app.state.db
    settings = request.app.state.settings
    pid = await _resolve_profile_id(request, body.profile_id)

    ep = await db.fetchone(
        "SELECT season_number, episode_number, duration_sec FROM episodes WHERE title_id = ? AND episode_id = ?",
        (body.title_id, body.episode_id),
    )
    if ep is None:
        raise ApiError(404, "EPISODE_NOT_FOUND", "Серия или тайтл не найдены")

    prev_prog = await db.fetchone(
        "SELECT is_completed FROM watch_progress WHERE profile_id = ? AND title_id = ? AND episode_id = ?",
        (pid, body.title_id, body.episode_id),
    )
    was_completed = bool(prev_prog and int(prev_prog["is_completed"]) == 1)

    now_str = now_iso()
    dur = body.duration_sec or int(ep["duration_sec"] or 0)
    threshold_ratio = max(0.5, min(0.99, getattr(settings, "web_completion_threshold_percent", 85) / 100.0))
    completed = body.is_completed or (dur > 0 and body.position_sec >= int(dur * threshold_ratio))

    await db.execute(
        """
        INSERT INTO watch_progress (
            profile_id, title_id, episode_id, season_number, episode_number,
            position_sec, duration_sec, is_completed, is_rewatch, source,
            updated_at, server_received_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'WEB_CLIENT', ?, ?)
        ON CONFLICT(profile_id, title_id, episode_id) DO UPDATE SET
            position_sec = excluded.position_sec,
            duration_sec = excluded.duration_sec,
            is_completed = CASE WHEN watch_progress.is_completed = 1 THEN 1 ELSE excluded.is_completed END,
            source = 'WEB_CLIENT',
            updated_at = excluded.updated_at,
            server_received_at = excluded.server_received_at
        """,
        (
            pid,
            body.title_id,
            body.episode_id,
            int(ep["season_number"]),
            int(ep["episode_number"]),
            body.position_sec,
            dur,
            1 if (completed or was_completed) else 0,
            now_str,
            now_str,
        ),
    )

    if completed and not was_completed:
        await apply_title_event_delta(
            db,
            pid,
            body.title_id,
            1.0,
            half_life_days=getattr(settings, "decay_half_life_days", 35.0),
        )

    if completed or was_completed:
        try:
            await db.execute(
                """
                UPDATE cached_episodes
                SET watched_at = COALESCE(watched_at, ?), updated_at = ?
                WHERE episode_id = ? AND status = 'READY'
                """,
                (now_str, now_str, body.episode_id),
            )
        except Exception:
            pass

    await db.execute(
        """
        INSERT INTO profile_title_state (
            profile_id, title_id, watch_state, web_list_status,
            current_episode_id, last_watched_at, updated_at
        ) VALUES (?, ?, 'IN_PROGRESS', 'WATCHING', ?, ?, ?)
        ON CONFLICT(profile_id, title_id) DO UPDATE SET
            watch_state = CASE WHEN profile_title_state.watch_state = 'UNWATCHED' THEN 'IN_PROGRESS' ELSE profile_title_state.watch_state END,
            web_list_status = CASE WHEN profile_title_state.web_list_status = 'NONE' THEN 'WATCHING' ELSE profile_title_state.web_list_status END,
            current_episode_id = excluded.current_episode_id,
            last_watched_at = excluded.last_watched_at,
            updated_at = excluded.updated_at
        """,
        (pid, body.title_id, body.episode_id, now_str, now_str),
    )

    return {
        "saved": True,
        "profile_id": pid,
        "title_id": body.title_id,
        "episode_id": body.episode_id,
        "position_sec": body.position_sec,
        "is_completed": completed,
        "source": "WEB_CLIENT",
    }
