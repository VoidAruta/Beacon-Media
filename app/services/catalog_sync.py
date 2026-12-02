"""Background/manual multi-source catalog synchronization, federated search & lazy persistence."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field, replace
import json
import logging
import re
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from app.core.content_filter import (
    VIDEO_FIRST_PROVIDER_KEYS,
    get_harvester_content_filter,
    infer_original_language,
    is_title_unreleased,
    matches_display_filters,
    should_ingest_title,
)
from app.core.errors import ApiError
from app.core.proxy_router import resolve_source_proxy_policy
from app.core.time_utils import now_iso
from app.db.connection import Database
from app.media.image_cache import ImageCacheService
from app.providers.base import (
    MAX_CATALOG_BATCH_LIMIT,
    EpisodeDTO,
    MediaTitleDTO,
    clamp_catalog_limit,
    count_released_episodes,
    released_episodes_count_sql,
)

_RELEASED_EPISODES_COUNT_SQL = released_episodes_count_sql("t")
from app.providers.metadata_catalog import upsert_catalog_titles
from app.providers.registry import ProviderRegistry
from app.services.catalog_harvester import is_db_over_soft_limit

logger = logging.getLogger("beacon.catalog_sync")

METADATA_ONLY_PROVIDERS = {
    "tmdb_catalog",
    "shikimori_catalog",
    "anilist_catalog",
    "tvmaze_catalog",
    "kinopoisk_catalog",
    "torznab",
    "jacred",
    "torrent_rss",
}
TORRENT_INDEXER_PROVIDERS = {"torznab", "jacred", "torrent_rss"}
_FTS_TOKEN_RE = re.compile(r"[0-9A-Za-zА-Яа-яЁё]+")


def build_fts5_query(raw_query: str) -> str:
    """Strictly sanitize arbitrary user text into a safe SQLite FTS5 MATCH expression.

    Strips all FTS5 syntax operators & punctuation (':', '/', '-', '"', '*', '^', '(', ')')
    so titles like 'Re:Zero', 'Fate/stay night', or 'Steins;Gate' never raise OperationalError.
    Each extracted alphanumeric token is individually double-quoted with prefix wildcard.
    """
    if not raw_query:
        return ""
    # Replace punctuation/delimiters before extracting pure alphanumeric tokens
    cleaned = str(raw_query).replace('"', " ").replace("'", " ")
    tokens = [t for t in _FTS_TOKEN_RE.findall(cleaned) if t]
    if not tokens:
        return ""
    # Deduplicate while preserving order; wrap every token in quotes so even AND/OR/NOT/NEAR stay literal
    unique_tokens = list(dict.fromkeys(tokens))[:8]
    return " ".join(f'"{t}"*' for t in unique_tokens)


async def search_local_fts_ids(
    db: Database, query: str, *, limit: int = 100
) -> list[str]:
    """Query SQLite titles_fts using BM25 ranking for < 5ms local search across 10k+ cards."""
    fts_expr = build_fts5_query(query)
    if not fts_expr:
        return []
    try:
        rows = await db.fetchall(
            """
            SELECT title_id
            FROM titles_fts
            WHERE titles_fts MATCH ?
            ORDER BY bm25(titles_fts) ASC
            LIMIT ?
            """,
            (fts_expr, max(1, min(int(limit), 250))),
        )
        return [str(r["title_id"]) for r in rows]
    except Exception as exc:
        logger.debug("FTS5 search fallback triggered for '%s': %s", query, exc)
        return []


def _escape_like_pattern(text: str) -> str:
    """Escape SQL LIKE wildcards so arbitrary user text is matched literally."""
    return str(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def search_local_like_ids(
    db: Database, query: str, *, limit: int = 100
) -> list[str]:
    """Bounded SQLite substring lookup (no full-table Python dump into RAM)."""
    cleaned = str(query or "").strip()
    if len(cleaned) < 2:
        return []
    pattern = f"%{_escape_like_pattern(cleaned.casefold())}%"
    try:
        rows = await db.fetchall(
            "SELECT title_id FROM titles WHERE search_text LIKE ? ESCAPE '\\' LIMIT ?",
            (pattern, max(1, min(int(limit), 250))),
        )
        return [str(r["title_id"]) for r in rows]
    except Exception as exc:
        logger.debug("LIKE search fallback failed for '%s': %s", query, exc)
        return []


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _parse_json_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip().upper() for x in raw if str(x).strip()]
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
        return (
            [str(x).strip().upper() for x in parsed if str(x).strip()]
            if isinstance(parsed, list)
            else []
        )
    except Exception:
        return []


def _norm_title(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"[^\wа-яё]+", "", str(text).casefold(), flags=re.UNICODE)


def _has_cyrillic(text: str | None) -> bool:
    return bool(text and re.search(r"[а-яё]", str(text), flags=re.IGNORECASE))


@dataclass
class TransientEntry:
    title_id: str
    primary_source_id: str
    primary_provider_key: str
    dto: MediaTitleDTO
    sources: list[dict[str, Any]] = field(default_factory=list)


class TransientCatalogStore:
    """In-memory LRU cache of unpersisted search and catalog browse results."""

    def __init__(self, max_items: int = 400) -> None:
        self.max_items = max(50, int(max_items))
        self._items: OrderedDict[str, TransientEntry] = OrderedDict()

    def put(self, entry: TransientEntry) -> None:
        tid = entry.title_id
        if tid in self._items:
            self._items.move_to_end(tid)
        self._items[tid] = entry
        while len(self._items) > self.max_items:
            self._items.popitem(last=False)

    def get(self, title_id: str) -> TransientEntry | None:
        entry = self._items.get(title_id)
        if entry is not None:
            self._items.move_to_end(title_id)
        return entry

    def __len__(self) -> int:
        return len(self._items)


def _extract_match_keys_from_ext(ext: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    if ext.get("imdb_id"):
        keys.append(f"imdb:{str(ext['imdb_id']).strip().lower()}")
    if ext.get("tmdb_id") is not None:
        mtype = str(ext.get("tmdb_media_type") or "").strip().lower()
        if mtype:
            keys.append(f"tmdb:{mtype}:{int(ext['tmdb_id'])}")
        keys.append(f"tmdb_raw:{int(ext['tmdb_id'])}")
    if ext.get("shikimori_id"):
        keys.append(f"shiki:{str(ext['shikimori_id']).strip()}")
    if ext.get("mal_id") is not None:
        keys.append(f"mal:{int(ext['mal_id'])}")
    if ext.get("anilist_id") is not None:
        keys.append(f"anilist:{int(ext['anilist_id'])}")
    if ext.get("thetvdb_id") is not None:
        keys.append(f"tvdb:{int(ext['thetvdb_id'])}")
    if ext.get("tvmaze_id") is not None:
        keys.append(f"tvmaze:{int(ext['tvmaze_id'])}")
    if ext.get("aniliberty_alias"):
        keys.append(f"al:{str(ext['aniliberty_alias']).strip().lower()}")
    if ext.get("kp_id") is not None:
        keys.append(f"kp:{int(ext['kp_id'])}")
    if ext.get("rezka_url"):
        keys.append(f"rezka:{str(ext['rezka_url']).strip()}")
    return keys


def _extract_match_keys(dto: MediaTitleDTO) -> list[str]:
    keys = _extract_match_keys_from_ext(dto.external_ids or {})
    year = int(dto.year or 0)
    for cand in (dto.title, dto.original_title, dto.romaji_title):
        norm = _norm_title(cand)
        if len(norm) >= 2:
            if year > 1900:
                keys.append(f"name:{norm}:{year}")
            elif year == 0:
                keys.append(f"name:{norm}:0")
    return keys


def _row_to_dto_summary(row: dict[str, Any], ext_row: dict[str, Any] | None) -> MediaTitleDTO:
    ext: dict[str, Any] = {}
    if ext_row:
        for k in (
            "tmdb_id",
            "tmdb_media_type",
            "imdb_id",
            "kp_id",
            "shikimori_id",
            "mal_id",
            "anilist_id",
            "thetvdb_id",
            "tvmaze_id",
            "aniliberty_alias",
            "rezka_url",
        ):
            if ext_row.get(k) is not None:
                ext[k] = ext_row[k]
    return MediaTitleDTO(
        title_id=str(row["title_id"]),
        external_id=str(row["external_id"]),
        type=str(row["type"]),  # type: ignore[arg-type]
        content_kind=str(row["content_kind"]),  # type: ignore[arg-type]
        title=str(row["title"]),
        original_title=row.get("original_title"),
        romaji_title=row.get("romaji_title"),
        year=int(row["year"]),
        duration_minutes=int(row["duration_minutes"]),
        seasons_count=int(row["seasons_count"]),
        country_label=str(row["country_label"]),
        genres_label=str(row["genres_label"]),
        rating=float(row["rating"]),
        short_tagline=str(row["short_tagline"]),
        short_description=str(row["short_description"]),
        cast_text=str(row.get("cast_text") or ""),
        series_status=str(row.get("series_status") or "COMPLETED"),  # type: ignore[arg-type]
        air_day_of_week=row.get("air_day_of_week"),
        next_episode_at=row.get("next_episode_at"),
        poster_source_url=row.get("poster_url"),
        backdrop_source_url=row.get("backdrop_url"),
        external_ids=ext,
        original_language=row.get("original_language"),
        release_date=row.get("release_date"),
        vote_count=int(row.get("vote_count") or 0),
        popularity=float(row.get("popularity") or 0.0),
        playable_status=str(row.get("playable_status") or "unknown"),  # type: ignore[arg-type]
    )


def _merge_two_dtos(primary: MediaTitleDTO, secondary: MediaTitleDTO, *, keep_title_id: str) -> MediaTitleDTO:
    merged_ext = dict(secondary.external_ids or {})
    for k, v in (primary.external_ids or {}).items():
        if v is not None:
            merged_ext[k] = v

    chosen_title = primary.title
    if not _has_cyrillic(chosen_title) and _has_cyrillic(secondary.title):
        chosen_title = secondary.title

    chosen_desc = primary.short_description
    if (not chosen_desc or len(chosen_desc) < 15) and secondary.short_description:
        chosen_desc = secondary.short_description
    elif not _has_cyrillic(chosen_desc) and _has_cyrillic(secondary.short_description):
        chosen_desc = secondary.short_description

    chosen_eps: list[EpisodeDTO] = (
        primary.episodes
        if len(primary.episodes) >= len(secondary.episodes)
        else secondary.episodes
    )
    chosen_tags = primary.tags or secondary.tags

    return replace(
        primary,
        title_id=keep_title_id,
        title=chosen_title,
        original_title=primary.original_title or secondary.original_title,
        romaji_title=primary.romaji_title or secondary.romaji_title,
        cast_text=primary.cast_text or secondary.cast_text,
        short_description=chosen_desc,
        short_tagline=primary.short_tagline or secondary.short_tagline,
        genres_label=primary.genres_label or secondary.genres_label,
        country_label=primary.country_label if primary.country_label != "Мир" else (secondary.country_label or primary.country_label),
        rating=max(float(primary.rating or 0.0), float(secondary.rating or 0.0)),
        poster_source_url=primary.poster_source_url or secondary.poster_source_url,
        backdrop_source_url=primary.backdrop_source_url or secondary.backdrop_source_url,
        seasons_count=max(int(primary.seasons_count or 0), int(secondary.seasons_count or 0)),
        air_day_of_week=primary.air_day_of_week or secondary.air_day_of_week,
        next_episode_at=primary.next_episode_at or secondary.next_episode_at,
        tags=chosen_tags,
        episodes=chosen_eps,
        external_ids=merged_ext,
    )


def _extract_voiceovers(dto: MediaTitleDTO) -> list[str]:
    seen: list[str] = []
    seen_low: set[str] = set()
    for ep in dto.episodes:
        for tr in ep.available_audio:
            name = (tr.studio_name or tr.audio_label or "").strip()
            low = name.casefold()
            if name and low not in seen_low:
                seen_low.add(low)
                seen.append(name)
    return seen


def serialize_federated_card(
    dto: MediaTitleDTO,
    *,
    sources: list[dict[str, Any]],
    sqlite_row: dict[str, Any] | None = None,
    cached_count: int = 0,
    is_materialized: bool = False,
) -> dict[str, Any]:
    s = sqlite_row or {}
    dto_eps_count = count_released_episodes(dto.episodes, content_type=dto.type)
    ep_count = int(
        s["episodes_count"]
        if "episodes_count" in s and s["episodes_count"] is not None
        else (dto_eps_count or (1 if dto.type == "MOVIE" else 0))
    )
    primary_source_id = str(s.get("source_id") or (sources[0]["source_id"] if sources else ""))
    primary_provider_key = str(s.get("provider_key") or (sources[0]["provider_key"] if sources else ""))
    orig_lang = infer_original_language(
        original_language=s.get("original_language") or dto.original_language,
        content_kind=dto.content_kind,
        country_label=dto.country_label,
    )
    rel_date = s.get("release_date") or dto.release_date
    p_status = str(s.get("playable_status") or dto.playable_status or "unknown")
    if p_status == "unknown" and cached_count > 0:
        p_status = "verified"
    is_upcoming = is_title_unreleased(
        series_status=dto.series_status,
        release_date=str(rel_date) if rel_date else None,
        year=int(dto.year or 0),
    )
    return {
        "title_id": dto.title_id,
        "source_id": primary_source_id,
        "provider_key": primary_provider_key,
        "external_id": str(s.get("external_id") or dto.external_id),
        "source": "local" if is_materialized else "remote",
        "type": dto.type,
        "content_kind": dto.content_kind,
        "title": dto.title,
        "original_title": dto.original_title,
        "romaji_title": dto.romaji_title,
        "year": int(dto.year),
        "duration_minutes": int(dto.duration_minutes),
        "seasons_count": int(dto.seasons_count),
        "country_label": dto.country_label,
        "genres_label": dto.genres_label,
        "rating": float(dto.rating),
        "short_tagline": dto.short_tagline,
        "series_status": dto.series_status,
        "air_day_of_week": dto.air_day_of_week,
        "poster_url": s.get("poster_url") or dto.poster_source_url,
        "backdrop_url": s.get("backdrop_url") or dto.backdrop_source_url or s.get("poster_url") or dto.poster_source_url,
        "watch_state": s.get("watch_state") or "UNWATCHED",
        "web_list_status": s.get("web_list_status") or "NONE",
        "current_episode_id": s.get("current_episode_id"),
        "new_episode_id": s.get("new_episode_id"),
        "episodes_count": ep_count,
        "sources": sources,
        "available_voiceovers": _extract_voiceovers(dto),
        "is_materialized": is_materialized,
        "is_cached": cached_count > 0,
        "cached_episodes_count": cached_count,
        "original_language": orig_lang,
        "release_date": rel_date,
        "playable_status": p_status,
        "is_upcoming": is_upcoming,
    }


_OVERLAY_MAX_IDS = 600
_OVERLAY_CHUNK_SIZE = 300
_SQLITE_SEED_MAX_ROWS = 400


def _chunked_ids(ids: list[str], size: int = _OVERLAY_CHUNK_SIZE) -> list[list[str]]:
    return [ids[i : i + size] for i in range(0, len(ids), size)]


def _dedupe_ids(raw_values: Any, *, limit: int = _OVERLAY_MAX_IDS) -> list[str]:
    """Ordered de-duplication with a hard ARM64-friendly cap."""
    out: list[str] = []
    seen: set[str] = set()
    if not raw_values:
        return out
    for raw in raw_values:
        val = str(raw or "").strip()
        if not val or val in seen:
            continue
        seen.add(val)
        out.append(val)
        if len(out) >= limit:
            break
    return out


def _sql_placeholders(count: int) -> str:
    return ",".join("?" * count)


async def _load_profile_filters(
    db: Database, profile_id: str | None
) -> tuple[set[str], set[str]]:
    """Load profile-scoped hidden title IDs and stop-filter codes (small, profile-bound tables)."""
    hidden_ids: set[str] = set()
    profile_stops: set[str] = set()
    if not profile_id:
        return hidden_ids, profile_stops
    try:
        hid_rows = await db.fetchall(
            """
            SELECT title_id FROM profile_title_state
            WHERE profile_id = ? AND watch_state IN ('DROPPED', 'HIDDEN')
            """,
            (profile_id,),
        )
        hidden_ids = {str(r["title_id"]) for r in hid_rows}
    except Exception:
        hidden_ids = set()
    try:
        ps_rows = await db.fetchall(
            "SELECT filter_code FROM profile_stop_filters WHERE profile_id = ?",
            (profile_id,),
        )
        profile_stops = {str(r["filter_code"]) for r in ps_rows}
    except Exception:
        profile_stops = set()
    return hidden_ids, profile_stops


def _sqlite_seed_order_clause(sort: str) -> str:
    if sort == "rating":
        return "t.rating DESC, t.year DESC, t.title ASC"
    if sort == "new":
        return (
            "CASE WHEN t.year >= 2010 THEN 0 ELSE 1 END ASC, "
            "t.year DESC, t.rating DESC, t.title ASC"
        )
    return (
        "CASE WHEN t.year >= 2010 THEN 0 ELSE 1 END ASC, "
        "CASE WHEN t.playable_status = 'verified' THEN 0 ELSE 1 END ASC, "
        "t.rating DESC, t.year DESC, t.title ASC"
    )


def _sqlite_seed_where(
    content_kind: str | None,
    profile_id: str | None,
) -> tuple[str, list[Any]]:
    where_sql = ""
    params: list[Any] = []
    if content_kind:
        where_sql += " AND t.content_kind = ?"
        params.append(content_kind)
    if profile_id:
        where_sql += (
            " AND NOT EXISTS (SELECT 1 FROM profile_title_state pts"
            " WHERE pts.profile_id = ? AND pts.title_id = t.title_id"
            " AND pts.watch_state IN ('DROPPED', 'HIDDEN'))"
            " AND NOT EXISTS (SELECT 1 FROM title_tags tt"
            " JOIN profile_stop_filters psf"
            " ON psf.filter_code = tt.tag_code AND psf.profile_id = ?"
            " WHERE tt.title_id = t.title_id AND tt.tag_type = 'STOP_FLAG')"
        )
        params.extend([profile_id, profile_id])
    return where_sql, params


async def _select_sqlite_seed_ids(
    db: Database,
    *,
    content_kind: str | None = None,
    profile_id: str | None = None,
    sort: str = "new",
    offset: int = 0,
    limit: int = 120,
) -> list[str]:
    """Return only the bounded page-sized slice of local title IDs (never the whole table)."""
    capped_limit = max(1, min(int(limit), _SQLITE_SEED_MAX_ROWS))
    capped_offset = max(0, int(offset))
    where_sql, params = _sqlite_seed_where(content_kind, profile_id)
    params.extend([capped_limit, capped_offset])
    try:
        rows = await db.fetchall(
            f"""
            SELECT t.title_id
            FROM titles t
            JOIN sources s ON s.source_id = t.source_id AND s.enabled = 1
            WHERE 1 = 1{where_sql}
            ORDER BY {_sqlite_seed_order_clause(sort)}
            LIMIT ? OFFSET ?
            """,
            params,
        )
    except Exception as exc:
        logger.debug("SQLite seed ID selection failed: %s", exc)
        return []
    return [str(r["title_id"]) for r in rows]


async def _count_sqlite_titles(
    db: Database,
    *,
    content_kind: str | None = None,
    profile_id: str | None = None,
) -> int:
    where_sql, params = _sqlite_seed_where(content_kind, profile_id)
    try:
        row = await db.fetchone(
            f"""
            SELECT COUNT(*) AS cnt
            FROM titles t
            JOIN sources s ON s.source_id = t.source_id AND s.enabled = 1
            WHERE 1 = 1{where_sql}
            """,
            params,
        )
        return int(row["cnt"]) if row is not None else 0
    except Exception as exc:
        logger.debug("SQLite title count failed: %s", exc)
        return 0


async def _load_sqlite_overlays(
    db: Database,
    profile_id: str | None,
    *,
    title_ids: list[str] | None = None,
    external_ids: list[str] | None = None,
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, str],
    dict[str, int],
    set[str],
    set[str],
]:
    """Load local persisted overlays for the current page only.

    All lookups are bounded `WHERE ... IN (...)` queries over an explicit ID set, so the
    `titles`, `title_external_ids` and `title_tags` tables are never fully dumped into RAM.
    """
    hidden_ids, profile_stops = await _load_profile_filters(db, profile_id)

    wanted = _dedupe_ids(title_ids)
    ext_wanted = _dedupe_ids(external_ids)

    if ext_wanted:
        for chunk in _chunked_ids(ext_wanted):
            try:
                ext_rows = await db.fetchall(
                    f"""
                    SELECT t.title_id
                    FROM titles t
                    JOIN sources s ON s.source_id = t.source_id
                    WHERE s.enabled = 1 AND t.external_id IN ({_sql_placeholders(len(chunk))})
                    """,
                    chunk,
                )
            except Exception as exc:
                logger.debug("SQLite external-id overlay lookup failed: %s", exc)
                break
            for r in ext_rows:
                tid = str(r["title_id"])
                if tid not in wanted:
                    if len(wanted) >= _OVERLAY_MAX_IDS:
                        break
                    wanted.append(tid)

    if not wanted:
        return {}, {}, {}, hidden_ids, profile_stops

    sqlite_by_tid: dict[str, dict[str, Any]] = {}
    for chunk in _chunked_ids(wanted):
        try:
            if profile_id:
                title_rows = await db.fetchall(
                    f"""
                    SELECT t.*, s.provider_key, s.name AS source_name,
                           pts.watch_state, pts.web_list_status, pts.current_episode_id, pts.new_episode_id,
                           {_RELEASED_EPISODES_COUNT_SQL} AS episodes_count
                    FROM titles t
                    JOIN sources s ON s.source_id = t.source_id
                    LEFT JOIN profile_title_state pts ON pts.profile_id = ? AND pts.title_id = t.title_id
                    WHERE s.enabled = 1 AND t.title_id IN ({_sql_placeholders(len(chunk))})
                    """,
                    (profile_id, *chunk),
                )
            else:
                title_rows = await db.fetchall(
                    f"""
                    SELECT t.*, s.provider_key, s.name AS source_name,
                           NULL AS watch_state, NULL AS web_list_status,
                           NULL AS current_episode_id, NULL AS new_episode_id,
                           {_RELEASED_EPISODES_COUNT_SQL} AS episodes_count
                    FROM titles t
                    JOIN sources s ON s.source_id = t.source_id
                    WHERE s.enabled = 1 AND t.title_id IN ({_sql_placeholders(len(chunk))})
                    """,
                    chunk,
                )
        except Exception as exc:
            logger.debug("SQLite title overlay lookup failed: %s", exc)
            continue
        for raw in title_rows:
            row = dict(raw)
            sqlite_by_tid[str(row["title_id"])] = row

    if not sqlite_by_tid:
        return {}, {}, {}, hidden_ids, profile_stops

    loaded_ids = list(sqlite_by_tid.keys())

    ext_by_tid: dict[str, dict[str, Any]] = {}
    for chunk in _chunked_ids(loaded_ids):
        try:
            ext_rows = await db.fetchall(
                f"SELECT * FROM title_external_ids WHERE title_id IN ({_sql_placeholders(len(chunk))})",
                chunk,
            )
        except Exception as exc:
            logger.debug("SQLite external-ids overlay lookup failed: %s", exc)
            continue
        for r in ext_rows:
            ext_by_tid[str(r["title_id"])] = dict(r)

    stops_by_title: dict[str, set[str]] = {}
    for chunk in _chunked_ids(loaded_ids):
        try:
            stop_rows = await db.fetchall(
                f"""
                SELECT title_id, tag_code FROM title_tags
                WHERE tag_type = 'STOP_FLAG' AND title_id IN ({_sql_placeholders(len(chunk))})
                """,
                chunk,
            )
        except Exception as exc:
            logger.debug("SQLite stop-flag overlay lookup failed: %s", exc)
            continue
        for sr in stop_rows:
            stops_by_title.setdefault(str(sr["title_id"]), set()).add(str(sr["tag_code"]))

    cached_by_title: dict[str, int] = {}
    for chunk in _chunked_ids(loaded_ids):
        try:
            cache_rows = await db.fetchall(
                f"""
                SELECT title_id, COUNT(*) AS cnt FROM cached_episodes
                WHERE status = 'READY' AND title_id IN ({_sql_placeholders(len(chunk))})
                GROUP BY title_id
                """,
                chunk,
            )
        except Exception:
            cached_by_title = {}
            break
        for cr in cache_rows:
            cached_by_title[str(cr["title_id"])] = int(cr["cnt"])

    key_to_tid: dict[str, str] = {}
    for tid, row in sqlite_by_tid.items():
        row["_ext"] = ext_by_tid.get(tid)
        row["_stop_flags"] = stops_by_title.get(tid, set())
        dto = _row_to_dto_summary(row, row["_ext"])
        for mk in _extract_match_keys(dto):
            key_to_tid.setdefault(mk, tid)

    return sqlite_by_tid, key_to_tid, cached_by_title, hidden_ids, profile_stops


def _merge_provider_batches(
    batches: list[tuple[dict[str, Any], list[MediaTitleDTO]]],
    sqlite_by_tid: dict[str, dict[str, Any]],
    key_to_tid: dict[str, str],
    cached_by_title: dict[str, int],
    *,
    transient_store: TransientCatalogStore | None,
    include_sqlite_seed: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Merge local SQLite items and live provider DTOs into deduplicated serialized cards."""
    merged_records: list[dict[str, Any]] = []
    match_idx: dict[str, int] = {}

    def _add_candidate(
        dto: MediaTitleDTO,
        source_info: dict[str, Any],
        sqlite_row: dict[str, Any] | None,
        is_materialized: bool,
    ) -> None:
        mkeys = _extract_match_keys(dto)
        hit_idx: int | None = None
        for mk in mkeys:
            if mk in match_idx:
                hit_idx = match_idx[mk]
                break

        if hit_idx is None:
            # Check if DTO matches an already materialized SQLite title even if seed list didn't prefill it
            matched_sqlite_tid: str | None = None
            for mk in mkeys:
                if mk in key_to_tid:
                    matched_sqlite_tid = key_to_tid[mk]
                    break
            if matched_sqlite_tid and matched_sqlite_tid in sqlite_by_tid:
                sr = sqlite_by_tid[matched_sqlite_tid]
                s_dto = _row_to_dto_summary(sr, sr.get("_ext"))
                merged_dto = _merge_two_dtos(s_dto, dto, keep_title_id=matched_sqlite_tid)
                rec = {
                    "dto": merged_dto,
                    "primary_source_id": str(sr["source_id"]),
                    "primary_provider_key": str(sr["provider_key"]),
                    "sources": [
                        {
                            "source_id": str(sr["source_id"]),
                            "provider_key": str(sr["provider_key"]),
                            "source_name": str(sr.get("source_name") or sr["provider_key"]),
                            "external_id": str(sr["external_id"]),
                        }
                    ],
                    "sqlite_row": sr,
                    "is_materialized": True,
                }
                if str(source_info["source_id"]) != str(sr["source_id"]):
                    rec["sources"].append(source_info)
                idx = len(merged_records)
                merged_records.append(rec)
                for mk in _extract_match_keys(merged_dto):
                    match_idx.setdefault(mk, idx)
                return

            idx = len(merged_records)
            merged_records.append(
                {
                    "dto": dto,
                    "primary_source_id": str(source_info["source_id"]),
                    "primary_provider_key": str(source_info["provider_key"]),
                    "sources": [source_info],
                    "sqlite_row": sqlite_row,
                    "is_materialized": is_materialized,
                }
            )
            for mk in mkeys:
                match_idx.setdefault(mk, idx)
            return

        rec = merged_records[hit_idx]
        if not any(s["source_id"] == source_info["source_id"] for s in rec["sources"]):
            rec["sources"].append(source_info)

        cur_dto: MediaTitleDTO = rec["dto"]
        cur_pkey = str(rec["primary_provider_key"])
        new_pkey = str(source_info["provider_key"])
        cur_mat = bool(rec["is_materialized"])

        # Prefer materialized card ID, otherwise prefer playable providers over metadata-only
        should_swap_primary = False
        if is_materialized and not cur_mat:
            should_swap_primary = True
        elif not cur_mat and cur_pkey in METADATA_ONLY_PROVIDERS and new_pkey not in METADATA_ONLY_PROVIDERS:
            should_swap_primary = True
        elif not cur_mat and len(dto.episodes) > len(cur_dto.episodes) and new_pkey not in METADATA_ONLY_PROVIDERS:
            should_swap_primary = True

        if should_swap_primary:
            keep_id = dto.title_id if is_materialized or cur_pkey in METADATA_ONLY_PROVIDERS else cur_dto.title_id
            rec["dto"] = _merge_two_dtos(dto, cur_dto, keep_title_id=keep_id)
            if not cur_mat:
                rec["primary_source_id"] = str(source_info["source_id"])
                rec["primary_provider_key"] = new_pkey
            if sqlite_row is not None:
                rec["sqlite_row"] = sqlite_row
                rec["is_materialized"] = True
        else:
            rec["dto"] = _merge_two_dtos(cur_dto, dto, keep_title_id=cur_dto.title_id)

        for mk in _extract_match_keys(rec["dto"]):
            match_idx.setdefault(mk, hit_idx)

    if include_sqlite_seed:
        for sr in include_sqlite_seed:
            dto = _row_to_dto_summary(sr, sr.get("_ext"))
            src_info = {
                "source_id": str(sr["source_id"]),
                "provider_key": str(sr["provider_key"]),
                "source_name": str(sr.get("source_name") or sr["provider_key"]),
                "external_id": str(sr["external_id"]),
            }
            _add_candidate(dto, src_info, sr, True)

    for src_meta, items in batches:
        src_info = {
            "source_id": str(src_meta["source_id"]),
            "provider_key": str(src_meta["provider_key"]),
            "source_name": str(src_meta["name"]),
        }
        for dto in items:
            _add_candidate(
                dto,
                {**src_info, "external_id": dto.external_id},
                None,
                False,
            )

    serialized: list[dict[str, Any]] = []
    for rec in merged_records:
        dto = rec["dto"]
        tid = dto.title_id
        if transient_store is not None:
            transient_store.put(
                TransientEntry(
                    title_id=tid,
                    primary_source_id=str(rec["primary_source_id"]),
                    primary_provider_key=str(rec["primary_provider_key"]),
                    dto=dto,
                    sources=rec["sources"],
                )
            )
        card = serialize_federated_card(
            dto,
            sources=rec["sources"],
            sqlite_row=rec["sqlite_row"],
            cached_count=cached_by_title.get(tid, 0),
            is_materialized=bool(rec["is_materialized"]),
        )
        card["_is_playable"] = any(
            s["provider_key"] not in METADATA_ONLY_PROVIDERS for s in rec["sources"]
        )
        card["_is_video_first"] = bool(
            cached_by_title.get(tid, 0) > 0
            or any(s["provider_key"] in VIDEO_FIRST_PROVIDER_KEYS for s in rec["sources"])
        )
        card["_stop_flags"] = (
            rec["sqlite_row"].get("_stop_flags", set())
            if rec["sqlite_row"]
            else {code for tt, code in dto.tags if tt == "STOP_FLAG"}
        )
        card["_short_description"] = dto.short_description
        serialized.append(card)
    return serialized


def _source_roles(src: dict[str, Any]) -> set[str]:
    """Parse `sources.roles_json` into a normalized role set (safe for legacy rows)."""
    raw = src.get("roles_json")
    if isinstance(raw, (list, tuple, set)):
        return {str(r).strip().lower() for r in raw if str(r).strip()}
    if not raw:
        return set()
    try:
        parsed = json.loads(str(raw))
    except Exception:
        return set()
    if isinstance(parsed, list):
        return {str(r).strip().lower() for r in parsed if str(r).strip()}
    return set()


def _stremio_addon_supports_catalog(src: dict[str, Any], cfg: dict[str, Any]) -> bool:
    """Stream-only Stremio addons must never be asked for catalogs."""
    flag = cfg.get("enable_catalog")
    if flag is not None:
        if isinstance(flag, str):
            if flag.strip().lower() in ("false", "0", "no", "off", "disabled"):
                return False
        elif not bool(flag):
            return False
    roles = _source_roles(src)
    if roles:
        return "catalog" in roles
    return bool(cfg.get("has_catalog"))


def _select_active_sources(
    src_rows: list[Any],
    registry: ProviderRegistry,
    *,
    content_kinds: set[str] | None,
    allow_network_providers: bool,
    for_catalog: bool = False,
) -> list[tuple[dict[str, Any], Any, dict[str, Any], list[str]]]:
    selected: list[tuple[dict[str, Any], Any, dict[str, Any], list[str]]] = []
    default_built_ins = {
        "src_seed_demo",
        "src_online_extractors",
        "src_shikimori_catalog",
        "src_tmdb_catalog",
    }
    has_custom_sources = any(str(r["source_id"]) not in default_built_ins for r in src_rows)

    for raw in src_rows:
        src = dict(raw)
        sid = str(src["source_id"])
        pkey = str(src["provider_key"])
        if pkey == "seed_demo" or pkey in TORRENT_INDEXER_PROVIDERS:
            continue
        if not allow_network_providers and not has_custom_sources:
            continue

        provider = registry.get(pkey)
        if provider is None:
            continue

        base_url = str(src["base_url"]) if src["base_url"] else None
        cfg = _parse_json_dict(src["config_json"])
        src_kinds = _parse_json_list(src["content_kinds_json"])

        if content_kinds is not None and src_kinds and not (content_kinds & set(src_kinds)):
            continue

        # Catalog browse must not spam stream-only Stremio addons (PenguPlay/WebStreamr/YaStream…)
        if for_catalog and pkey == "stremio_addon" and not _stremio_addon_supports_catalog(src, cfg):
            continue

        if pkey == "online_extractors" and content_kinds is not None and "ANIME" not in content_kinds:
            has_rezka = bool(
                getattr(provider, "_get_hdrezka", lambda: None)() is not None
                and (
                    cfg.get("rezka_url")
                    or cfg.get("rezka_mirror")
                    or (base_url and "anilib" not in base_url.lower())
                )
            )
            has_adl = getattr(provider, "_get_anime_dl", lambda: None)() is not None
            if not (has_rezka or has_adl):
                continue

        selected.append((src, provider, cfg, src_kinds))
    return selected


async def _persist_live_batches_to_sqlite(
    db: Database,
    provider_batches: list[tuple[dict[str, Any], list[MediaTitleDTO]]],
    *,
    db_path: Path | None,
    max_db_size_mb: int = 5120,
) -> int:
    """Write fetched live cards into Tier-2 SQLite index (deduped, no image fetch) if under 90% cap."""
    if not provider_batches:
        return 0
    if db_path is not None and is_db_over_soft_limit(db_path, max_db_size_mb):
        return 0
    total = 0
    for src_meta, items in provider_batches:
        if not items:
            continue
        try:
            total += await upsert_catalog_titles(
                db,
                None,
                items[:MAX_CATALOG_BATCH_LIMIT],
                source_id=str(src_meta["source_id"]),
                cache_images=False,
            )
        except Exception as exc:
            logger.debug("Write-through SQLite persistence skipped for %s: %s", src_meta.get("source_id"), exc)
    return total


async def federated_search_titles(
    db: Database,
    registry: ProviderRegistry,
    transient_store: TransientCatalogStore | None,
    *,
    query: str,
    profile_id: str | None = None,
    content_kinds: list[str] | set[str] | None = None,
    limit: int = 48,
    per_provider_limit: int = 12,
    timeout_sec: float = 3.8,
    allow_network_providers: bool = True,
    persist_to_db: bool = True,
    db_path: Path | None = None,
    max_db_size_mb: int = 5120,
    source_mode: str = "hybrid",
    selected_lang: str | None = None,
    allowed_languages: list[str] | None = None,
    excluded_languages: list[str] | None = None,
    require_ru_en_meta: bool = False,
    playable_only: bool = False,
    upcoming_only: bool = False,
    catalog_mode: str | None = None,
) -> dict[str, Any]:
    """Hybrid 3-tier search: instant SQLite FTS5 local results + parallel live fallback with write-through."""
    cleaned = query.strip()
    mode = (source_mode or "hybrid").strip().lower()
    if mode not in ("hybrid", "local", "remote"):
        mode = "hybrid"
    if len(cleaned) < 2:
        return {"items": [], "providers_queried": 0, "provider_statuses": [], "total": 0, "source_mode": mode}

    wanted_set = {k.upper() for k in content_kinds} if content_kinds else None
    norm_q = cleaned.casefold()

    # Tier 2: instant local ID lookup — FTS5 ranking first, then bounded LIKE fallback.
    # Only IDs are fetched here; full row overlays are loaded later for this page only.
    fts_ids = await search_local_fts_ids(db, cleaned, limit=max(limit * 2, 80))
    like_ids = await search_local_like_ids(db, cleaned, limit=max(limit * 2, 80))
    local_id_order = _dedupe_ids([*fts_ids, *like_ids])

    active: list[tuple[dict[str, Any], Any, dict[str, Any], list[str]]] = []
    provider_batches: list[tuple[dict[str, Any], list[MediaTitleDTO]]] = []
    provider_statuses: list[dict[str, Any]] = []

    if mode != "local":
        src_rows = await db.fetchall(
            """
            SELECT * FROM sources
            WHERE enabled = 1 AND provider_key != 'seed_demo'
            ORDER BY COALESCE(catalog_priority, priority) ASC, priority ASC, source_id ASC
            """
        )
        active = _select_active_sources(
            src_rows,
            registry,
            content_kinds=wanted_set,
            allow_network_providers=allow_network_providers,
        )
        cap = clamp_catalog_limit(per_provider_limit)
        search_kind = next(iter(wanted_set)) if (wanted_set is not None and len(wanted_set) == 1) else None
        content_filter = await get_harvester_content_filter(db)

        tasks = []
        for src, provider, cfg, _src_kinds in active:
            base_url = str(src["base_url"]) if src["base_url"] else None
            proxy_policy = await resolve_source_proxy_policy(db, src)
            tasks.append(
                asyncio.wait_for(
                    provider.search_catalog(
                        cleaned,
                        search_kind,
                        limit=cap,
                        base_url=base_url,
                        config={
                            **cfg,
                            "content_filter": content_filter,
                            "_proxy_policy": proxy_policy.to_config_dict(),
                        },
                    ),
                    timeout=timeout_sec,
                )
            )

        if tasks:
            raw_results = await asyncio.gather(*tasks, return_exceptions=True)
            for (src, _prov, _cfg, _sk), res in zip(active, raw_results):
                sid = str(src["source_id"])
                pkey = str(src["provider_key"])
                sname = str(src["name"])
                if isinstance(res, asyncio.TimeoutError):
                    provider_statuses.append(
                        {"source_id": sid, "provider_key": pkey, "name": sname, "status": "timeout", "count": 0}
                    )
                    continue
                if isinstance(res, Exception) or not isinstance(res, list):
                    provider_statuses.append(
                        {"source_id": sid, "provider_key": pkey, "name": sname, "status": "error", "count": 0}
                    )
                    continue
                filtered = [
                    item
                    for item in res
                    if (wanted_set is None or item.content_kind in wanted_set)
                ]
                provider_batches.append((src, filtered))
                provider_statuses.append(
                    {
                        "source_id": sid,
                        "provider_key": pkey,
                        "name": sname,
                        "status": "ok",
                        "count": len(filtered),
                    }
                )

    provider_external_ids = [
        dto.external_id for _src, items in provider_batches for dto in items if dto.external_id
    ]

    # Bounded overlays: only the IDs found locally + external IDs of this page's live cards.
    sqlite_by_tid, key_to_tid, cached_by_title, hidden_ids, profile_stops = (
        await _load_sqlite_overlays(
            db,
            profile_id,
            title_ids=local_id_order,
            external_ids=provider_external_ids,
        )
    )

    sqlite_matches: list[dict[str, Any]] = []
    for tid in local_id_order:
        sr = sqlite_by_tid.get(tid)
        if sr is None:
            continue
        if wanted_set is not None and str(sr["content_kind"]) not in wanted_set:
            continue
        if tid in hidden_ids:
            continue
        if profile_stops and (sr.get("_stop_flags", set()) & profile_stops):
            continue
        sqlite_matches.append(sr)

    if mode != "local" and persist_to_db and provider_batches:
        await _persist_live_batches_to_sqlite(
            db, provider_batches, db_path=db_path, max_db_size_mb=max_db_size_mb
        )

    merged = _merge_provider_batches(
        provider_batches,
        sqlite_by_tid,
        key_to_tid,
        cached_by_title,
        transient_store=transient_store,
        include_sqlite_seed=sqlite_matches,
    )

    apply_display_filter = bool(
        (selected_lang and selected_lang.strip().lower() not in ("", "all"))
        or allowed_languages
        or excluded_languages
        or require_ru_en_meta
        or playable_only
        or upcoming_only
        or catalog_mode
    )

    visible: list[dict[str, Any]] = []
    for card in merged:
        if card["title_id"] in hidden_ids:
            continue
        if profile_stops and (card["_stop_flags"] & profile_stops):
            continue
        if wanted_set is not None and card["content_kind"] not in wanted_set:
            continue
        if apply_display_filter and not matches_display_filters(
            original_language=card.get("original_language"),
            title=str(card.get("title") or ""),
            description=str(card.get("_short_description") or card.get("short_tagline") or ""),
            original_title=card.get("original_title"),
            content_kind=card.get("content_kind"),
            country_label=card.get("country_label"),
            series_status=card.get("series_status"),
            release_date=card.get("release_date"),
            year=int(card.get("year") or 0),
            playable_status=card.get("playable_status"),
            allowed_languages=allowed_languages,
            excluded_languages=excluded_languages,
            selected_lang=selected_lang,
            require_ru_en_meta=require_ru_en_meta,
            playable_only=playable_only,
            upcoming_only=upcoming_only,
            catalog_mode=catalog_mode,
            is_video_first=bool(card.get("_is_video_first")),
        ):
            continue
        title_cf = str(card["title"]).casefold()
        orig_cf = str(card.get("original_title") or "").casefold()
        if title_cf.startswith(norm_q):
            rel = 0
        elif norm_q in title_cf or orig_cf.startswith(norm_q):
            rel = 1
        else:
            rel = 2
        card["_rel"] = rel
        visible.append(card)

    visible.sort(
        key=lambda c: (
            int(c["_rel"]),
            0 if c.get("playable_status") == "verified" else 1,
            0 if c.get("_is_playable") else 1,
            0 if c.get("is_materialized") else 1,
            -float(c["rating"]),
            -int(c["year"]),
            str(c["title"]),
        )
    )
    for c in visible:
        c.pop("_rel", None)
        c.pop("_is_playable", None)
        c.pop("_is_video_first", None)
        c.pop("_stop_flags", None)
        c.pop("_short_description", None)

    sliced = visible[:limit]
    return {
        "items": sliced,
        "total": len(visible),
        "local_count": len(sqlite_matches),
        "providers_queried": len(active),
        "provider_statuses": provider_statuses,
        "source_mode": mode,
    }


async def federated_fetch_catalog_page(
    db: Database,
    registry: ProviderRegistry,
    transient_store: TransientCatalogStore | None,
    *,
    profile_id: str | None = None,
    kind: str = "ALL",
    page: int = 1,
    limit: int = 24,
    status_filter: str | None = None,
    year: int | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    sort: str = "new",
    timeout_sec: float = 3.8,
    allow_network_providers: bool = True,
    persist_to_db: bool = True,
    db_path: Path | None = None,
    max_db_size_mb: int = 5120,
    source_mode: str = "hybrid",
    selected_lang: str | None = None,
    allowed_languages: list[str] | None = None,
    excluded_languages: list[str] | None = None,
    require_ru_en_meta: bool = False,
    playable_only: bool = False,
    upcoming_only: bool = False,
    catalog_mode: str | None = None,
) -> dict[str, Any]:
    """Fetch one page across Tier-2 SQLite + live sources ordered by catalog_priority with fresh-year priority."""
    req_page = max(1, page)
    kind_up = kind.strip().upper()
    wanted_set = None if kind_up == "ALL" else {kind_up}
    mode = (source_mode or "hybrid").strip().lower()
    if mode not in ("hybrid", "local", "remote"):
        mode = "hybrid"

    offset = (req_page - 1) * limit
    # Bounded local seed window: page-sized, never the whole titles table.
    seed_limit = min(_SQLITE_SEED_MAX_ROWS, max(limit * 4, offset + limit))
    seed_kind = None if wanted_set is None else next(iter(wanted_set))
    sqlite_total = await _count_sqlite_titles(
        db, content_kind=seed_kind, profile_id=profile_id
    )
    sqlite_ids: list[str] = []
    if mode == "local":
        sqlite_ids = await _select_sqlite_seed_ids(
            db,
            content_kind=seed_kind,
            profile_id=profile_id,
            sort=sort,
            offset=offset,
            limit=limit,
        )
    elif req_page == 1:
        sqlite_ids = await _select_sqlite_seed_ids(
            db,
            content_kind=seed_kind,
            profile_id=profile_id,
            sort=sort,
            offset=0,
            limit=seed_limit,
        )

    active: list[tuple[dict[str, Any], Any, dict[str, Any], list[str]]] = []
    provider_batches: list[tuple[dict[str, Any], list[MediaTitleDTO]]] = []
    raw_batch_counts: list[int] = []
    per_provider_cap = clamp_catalog_limit(min(25, max(12, limit)))

    if mode != "local":
        src_rows = await db.fetchall(
            """
            SELECT * FROM sources
            WHERE enabled = 1 AND provider_key != 'seed_demo'
            ORDER BY COALESCE(catalog_priority, priority) ASC, priority ASC, source_id ASC
            """
        )
        active = _select_active_sources(
            src_rows,
            registry,
            content_kinds=wanted_set,
            allow_network_providers=allow_network_providers,
            for_catalog=True,
        )
        content_filter = await get_harvester_content_filter(db)
        tasks = []
        for src, provider, cfg, _sk in active:
            base_url = str(src["base_url"]) if src["base_url"] else None
            proxy_policy = await resolve_source_proxy_policy(db, src)
            tasks.append(
                asyncio.wait_for(
                    provider.fetch_catalog(
                        None if kind_up == "ALL" else kind_up,
                        per_provider_cap,
                        page=req_page,
                        base_url=base_url,
                        config={
                            **cfg,
                            "content_filter": content_filter,
                            "_proxy_policy": proxy_policy.to_config_dict(),
                        },
                    ),
                    timeout=timeout_sec,
                )
            )

        if tasks:
            raw_results = await asyncio.gather(*tasks, return_exceptions=True)
            for (src, _prov, _cfg, _sk), res in zip(active, raw_results):
                if isinstance(res, Exception) or not isinstance(res, list):
                    continue
                filtered = [
                    item
                    for item in res
                    if (wanted_set is None or item.content_kind in wanted_set)
                    and should_ingest_title(
                        original_language=item.original_language,
                        title=item.title,
                        description=item.short_description,
                        original_title=item.original_title,
                        vote_count=item.vote_count,
                        popularity=item.popularity,
                        content_kind=item.content_kind,
                        country_label=item.country_label,
                        series_status=item.series_status,
                        release_date=item.release_date,
                        year=item.year,
                        content_filter=content_filter,
                        enforce_thresholds=False,
                    )
                ]
                raw_batch_counts.append(len(filtered))
                if filtered:
                    provider_batches.append((src, filtered))

        if persist_to_db and provider_batches:
            await _persist_live_batches_to_sqlite(
                db, provider_batches, db_path=db_path, max_db_size_mb=max_db_size_mb
            )

    # Include Tier-2 SQLite cards in local mode, on page 1, or when the local library is populated
    include_sqlite_seed = (
        mode == "local" or req_page == 1 or not active or sqlite_total >= limit
    )
    if include_sqlite_seed and not sqlite_ids:
        sqlite_ids = await _select_sqlite_seed_ids(
            db,
            content_kind=seed_kind,
            profile_id=profile_id,
            sort=sort,
            offset=0,
            limit=seed_limit,
        )

    provider_external_ids = [
        dto.external_id for _src, items in provider_batches for dto in items if dto.external_id
    ]

    sqlite_by_tid, key_to_tid, cached_by_title, hidden_ids, profile_stops = (
        await _load_sqlite_overlays(
            db,
            profile_id,
            title_ids=sqlite_ids,
            external_ids=provider_external_ids,
        )
    )

    sqlite_seed: list[dict[str, Any]] | None = None
    if include_sqlite_seed:
        sqlite_seed = [sqlite_by_tid[tid] for tid in sqlite_ids if tid in sqlite_by_tid]

    merged = _merge_provider_batches(
        provider_batches,
        sqlite_by_tid,
        key_to_tid,
        cached_by_title,
        transient_store=transient_store,
        include_sqlite_seed=sqlite_seed,
    )

    apply_display_filter = bool(
        (selected_lang and selected_lang.strip().lower() not in ("", "all"))
        or allowed_languages
        or excluded_languages
        or require_ru_en_meta
        or playable_only
        or upcoming_only
        or catalog_mode
    )

    visible: list[dict[str, Any]] = []
    for card in merged:
        if card["title_id"] in hidden_ids:
            continue
        if profile_stops and (card["_stop_flags"] & profile_stops):
            continue
        if wanted_set is not None and card["content_kind"] not in wanted_set:
            continue
        if status_filter and str(card["series_status"]).upper() != status_filter.strip().upper():
            continue
        card_year = int(card["year"] or 0)
        if year is not None and card_year != year:
            continue
        if year_from is not None and card_year < year_from:
            continue
        if year_to is not None and card_year > year_to:
            continue
        if apply_display_filter and not matches_display_filters(
            original_language=card.get("original_language"),
            title=str(card.get("title") or ""),
            description=str(card.get("_short_description") or card.get("short_tagline") or ""),
            original_title=card.get("original_title"),
            content_kind=card.get("content_kind"),
            country_label=card.get("country_label"),
            series_status=card.get("series_status"),
            release_date=card.get("release_date"),
            year=card_year,
            playable_status=card.get("playable_status"),
            allowed_languages=allowed_languages,
            excluded_languages=excluded_languages,
            selected_lang=selected_lang,
            require_ru_en_meta=require_ru_en_meta,
            playable_only=playable_only,
            upcoming_only=upcoming_only,
            catalog_mode=catalog_mode,
            is_video_first=bool(card.get("_is_video_first")),
        ):
            continue
        visible.append(card)

    if sort == "new":
        # Fresh-wave priority: 2010+ descending first, then archive (<2010) descending
        visible.sort(
            key=lambda x: (
                0 if int(x["year"] or 0) >= 2010 else 1,
                -int(x["year"] or 0),
                -float(x["rating"] or 0.0),
                str(x["title"]),
            )
        )
    elif sort == "rating":
        visible.sort(key=lambda x: (-float(x["rating"]), -int(x["year"]), str(x["title"])))
    else:
        visible.sort(
            key=lambda x: (
                0 if int(x["year"] or 0) >= 2010 else 1,
                0 if x.get("playable_status") == "verified" else 1,
                0 if x.get("_is_playable") else 1,
                -float(x["rating"]),
                -int(x["year"]),
                str(x["title"]),
            )
        )

    for c in visible:
        c.pop("_is_playable", None)
        c.pop("_is_video_first", None)
        c.pop("_stop_flags", None)
        c.pop("_short_description", None)

    has_remote_more = any(cnt >= min(per_provider_cap, 8) for cnt in raw_batch_counts)
    if mode == "local":
        # The seed window is already offset-limited in SQL, so no double slicing here.
        page_items = visible[:limit]
        has_more = (offset + len(page_items)) < sqlite_total
        total_est = sqlite_total
    elif len(visible) > offset:
        page_items = visible[offset : offset + limit]
        has_more = (offset + limit) < len(visible) or has_remote_more
        total_est = max(len(visible), offset + len(page_items) + (limit if has_more else 0))
    elif req_page > 1 and active:
        page_items = visible[:limit]
        has_more = len(visible) > limit or has_remote_more
        total_est = offset + len(page_items) + (limit if has_more else 0)
    else:
        page_items = []
        has_more = False
        total_est = len(visible)

    return {
        "page": req_page,
        "limit": limit,
        "total": total_est,
        "has_more": has_more,
        "items": page_items,
        "providers_queried": len(active),
        "source_mode": mode,
    }


async def hydrate_title_by_ref(
    db: Database,
    registry: ProviderRegistry,
    image_cache: ImageCacheService | None,
    transient_store: TransientCatalogStore | None,
    *,
    source: str,
    external_id: str,
    allow_network: bool = True,
) -> str | None:
    """Resolve /title/:source/:externalId locally (titles / title_external_ids / transient),
    and if still missing from SQLite, hydrate it automatically from TMDB / Shikimori / AniLiberty."""
    src_raw = (source or "").strip()
    ext_raw = (external_id or "").strip()
    if not ext_raw:
        return None
    src_low = src_raw.lower()

    # 1. Exact match in titles table by source_id or provider_key + external_id
    row = await db.fetchone(
        """
        SELECT t.title_id
        FROM titles t
        JOIN sources s ON s.source_id = t.source_id
        WHERE t.external_id = ?
          AND (t.source_id = ? OR s.provider_key = ?)
        LIMIT 1
        """,
        (ext_raw, src_raw, src_raw),
    )
    if row is not None:
        return str(row["title_id"])

    # 2. Match via title_external_ids (e.g. /title/tmdb/998877, /title/shikimori/52991, /title/imdb/tt1234567)
    ext_num: int | None = None
    m_num = re.search(r"(\d+)$", ext_raw)
    if m_num:
        ext_num = int(m_num.group(1))

    if src_low in ("tmdb", "tmdb_catalog", "src_tmdb_catalog") and ext_num is not None:
        r2 = await db.fetchone(
            "SELECT title_id FROM title_external_ids WHERE tmdb_id = ? LIMIT 1",
            (ext_num,),
        )
        if r2 is not None:
            return str(r2["title_id"])
    elif src_low in ("shikimori", "shiki", "shikimori_catalog", "src_shikimori_catalog"):
        shiki_key = str(ext_num) if ext_num is not None else ext_raw
        r2 = await db.fetchone(
            "SELECT title_id FROM title_external_ids WHERE shikimori_id = ? LIMIT 1",
            (shiki_key,),
        )
        if r2 is not None:
            return str(r2["title_id"])
    elif src_low in ("aniliberty", "online_extractors", "src_online_extractors"):
        alias = ext_raw[3:] if ext_raw.startswith("al:") else ext_raw
        r2 = await db.fetchone(
            "SELECT title_id FROM title_external_ids WHERE aniliberty_alias = ? LIMIT 1",
            (alias,),
        )
        if r2 is not None:
            return str(r2["title_id"])
    elif src_low in ("anilist", "anilist_catalog", "src_anilist_catalog") and ext_num is not None:
        r2 = await db.fetchone(
            "SELECT title_id FROM title_external_ids WHERE anilist_id = ? LIMIT 1",
            (ext_num,),
        )
        if r2 is not None:
            return str(r2["title_id"])
    elif src_low in ("tvmaze", "tvmaze_catalog", "src_tvmaze_catalog") and ext_num is not None:
        r2 = await db.fetchone(
            "SELECT title_id FROM title_external_ids WHERE tvmaze_id = ? LIMIT 1",
            (ext_num,),
        )
        if r2 is not None:
            return str(r2["title_id"])
    elif src_low in ("kinopoisk", "kp", "kinopoisk_catalog", "src_kinopoisk_catalog") and ext_num is not None:
        r2 = await db.fetchone(
            "SELECT title_id FROM title_external_ids WHERE kp_id = ? LIMIT 1",
            (ext_num,),
        )
        if r2 is not None:
            return str(r2["title_id"])
    elif src_low == "imdb" or ext_raw.lower().startswith("tt"):
        r2 = await db.fetchone(
            "SELECT title_id FROM title_external_ids WHERE lower(imdb_id) = lower(?) LIMIT 1",
            (ext_raw,),
        )
        if r2 is not None:
            return str(r2["title_id"])

    # 3. Direct title_id match or fallback external_id match in titles
    if src_low == "local":
        r3 = await db.fetchone("SELECT title_id FROM titles WHERE title_id = ?", (ext_raw,))
        if r3 is not None:
            return str(r3["title_id"])

    r_any = await db.fetchone(
        "SELECT title_id FROM titles WHERE external_id = ? OR title_id = ? LIMIT 1",
        (ext_raw, ext_raw),
    )
    if r_any is not None:
        return str(r_any["title_id"])

    # 4. Check transient in-memory catalog store (e.g. from live search)
    if transient_store is not None:
        for entry in list(transient_store._items.values()):
            if entry.dto.external_id == ext_raw and (
                entry.primary_source_id == src_raw
                or entry.primary_provider_key == src_raw
                or src_low in entry.primary_provider_key.lower()
                or src_low == "local"
            ):
                mat = await materialize_title_if_needed(
                    db, registry, image_cache, transient_store, entry.title_id
                )
                if mat:
                    return mat

    # 5. Hydrate directly from external provider and persist to SQLite
    if not allow_network:
        return None

    target_provider_key: str | None = None
    default_source_id: str | None = None
    default_source_name: str = src_raw
    default_kinds: list[str] = ["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"]
    lookup_keys: list[str] = []

    if src_low in ("tmdb", "tmdb_catalog", "src_tmdb_catalog"):
        target_provider_key = "tmdb_catalog"
        default_source_id = "src_tmdb_catalog"
        default_source_name = "TMDB Catalog (Meta)"
        if ":" in ext_raw:
            lookup_keys = [ext_raw]
        elif "/" in ext_raw:
            parts = ext_raw.split("/", 1)
            lookup_keys = [f"{parts[0]}:{parts[1]}"]
        elif ext_num is not None:
            lookup_keys = [f"movie:{ext_num}", f"tv:{ext_num}"]
    elif src_low in ("shikimori", "shiki", "shikimori_catalog", "src_shikimori_catalog"):
        target_provider_key = "shikimori_catalog"
        default_source_id = "src_shikimori_catalog"
        default_source_name = "Shikimori Catalog (Anime)"
        default_kinds = ["ANIME", "DONGHUA", "MOVIE"]
        lookup_keys = [str(ext_num) if ext_num is not None else ext_raw]
    elif src_low in ("anilist", "anilist_catalog", "src_anilist_catalog"):
        target_provider_key = "anilist_catalog"
        default_source_id = "src_anilist_catalog"
        default_source_name = "AniList + Ani.zip"
        default_kinds = ["ANIME", "DONGHUA", "MOVIE"]
        lookup_keys = [str(ext_num) if ext_num is not None else ext_raw]
    elif src_low in ("tvmaze", "tvmaze_catalog", "src_tvmaze_catalog"):
        target_provider_key = "tvmaze_catalog"
        default_source_id = "src_tvmaze_catalog"
        default_source_name = "TVmaze (Сериалы)"
        default_kinds = ["SERIES", "DORAMA"]
        lookup_keys = [str(ext_num) if ext_num is not None else ext_raw]
    elif src_low in ("kinopoisk", "kp", "kinopoisk_catalog", "src_kinopoisk_catalog"):
        target_provider_key = "kinopoisk_catalog"
        default_source_id = "src_kinopoisk_catalog"
        default_source_name = "Kinopoisk Unofficial"
        default_kinds = ["MOVIE", "SERIES", "ANIME", "DORAMA"]
        lookup_keys = [str(ext_num) if ext_num is not None else ext_raw]
    elif src_low in ("aniliberty", "online_extractors", "src_online_extractors"):
        target_provider_key = "online_extractors"
        default_source_id = "src_online_extractors"
        default_source_name = "Online Extractors (AniLiberty / HDRezka)"
        default_kinds = ["ANIME", "MOVIE", "SERIES", "DORAMA"]
        lookup_keys = [ext_raw if ext_raw.startswith("al:") else f"al:{ext_raw}"]

    if not target_provider_key or not lookup_keys:
        return None

    provider = registry.get(target_provider_key)
    if provider is None:
        return None

    hydrated_dto: MediaTitleDTO | None = None
    for lk in lookup_keys:
        try:
            hydrated_dto = await asyncio.wait_for(
                provider.get_title_details(lk),
                timeout=6.0,
            )
            if hydrated_dto is not None:
                break
        except Exception as exc:
            logger.debug("External hydration failed for %s/%s: %s", target_provider_key, lk, exc)

    if hydrated_dto is None:
        return None

    # Ensure source row exists before inserting title (FK safety)
    src_row = await db.fetchone(
        "SELECT source_id FROM sources WHERE provider_key = ? ORDER BY enabled DESC, priority ASC LIMIT 1",
        (target_provider_key,),
    )
    if src_row is not None:
        target_source_id = str(src_row["source_id"])
    else:
        target_source_id = default_source_id or f"src_{target_provider_key}"
        now_str = now_iso()
        await db.execute(
            """
            INSERT OR IGNORE INTO sources (
                source_id, name, provider_key, base_url, content_kinds_json,
                enabled, priority, sync_interval_min, config_json, cookies_status,
                created_at, updated_at
            ) VALUES (?, ?, ?, NULL, ?, 1, 950, 720, '{}', 'OK', ?, ?)
            """,
            (target_source_id, default_source_name, target_provider_key, json.dumps(default_kinds), now_str, now_str),
        )

    await upsert_catalog_titles(
        db,
        image_cache,
        [hydrated_dto],
        source_id=target_source_id,
        cache_images=False,
    )
    saved = await db.fetchone("SELECT title_id FROM titles WHERE title_id = ?", (hydrated_dto.title_id,))
    if saved is not None:
        return str(saved["title_id"])
    fallback = await db.fetchone(
        "SELECT title_id FROM titles WHERE source_id = ? AND external_id = ? LIMIT 1",
        (target_source_id, hydrated_dto.external_id),
    )
    return str(fallback["title_id"]) if fallback is not None else None


async def materialize_title_if_needed(
    db: Database,
    registry: ProviderRegistry,
    image_cache: ImageCacheService | None,
    transient_store: TransientCatalogStore | None,
    title_id: str,
) -> str | None:
    """Persist a transient search/catalog card into SQLite lazily on user interaction."""
    existing = await db.fetchone(
        "SELECT title_id FROM titles WHERE title_id = ?",
        (title_id,),
    )
    if existing is not None:
        return str(existing["title_id"])

    if transient_store is None:
        return None
    entry = transient_store.get(title_id)
    if entry is None:
        return None

    dto = entry.dto
    src_row = await db.fetchone(
        "SELECT * FROM sources WHERE source_id = ?",
        (entry.primary_source_id,),
    )
    if src_row is None:
        return None

    # Enrich empty or placeholder single-episode series lists lazily on user click
    needs_enrich = (not dto.episodes) or (dto.type == "SERIES" and len(dto.episodes) <= 1)
    if needs_enrich:
        provider = registry.get(entry.primary_provider_key)
        if provider is not None:
            try:
                if entry.primary_provider_key == "stremio_addon" and hasattr(provider, "get_meta"):
                    cfg = _parse_json_dict(src_row["config_json"])
                    manifest_url = str(src_row["base_url"] or cfg.get("manifest_url") or "").strip()
                    if manifest_url:
                        media_t = "movie" if dto.type == "MOVIE" else "series"
                        meta_dto, _meta_eps = await asyncio.wait_for(
                            provider.get_meta(manifest_url, media_t, dto.external_id),
                            timeout=4.5,
                        )
                        if meta_dto is not None:
                            dto = _merge_two_dtos(dto, meta_dto, keep_title_id=dto.title_id)
                else:
                    detailed = await asyncio.wait_for(
                        provider.get_title_details(dto.external_id), timeout=4.5
                    )
                    if detailed is not None:
                        dto = _merge_two_dtos(dto, detailed, keep_title_id=dto.title_id)
            except Exception as exc:
                logger.debug("Lazy enrich get_title_details(%s) failed: %s", title_id, exc)

    await upsert_catalog_titles(
        db,
        image_cache,
        [dto],
        source_id=entry.primary_source_id,
        cache_images=True,
    )

    row = await db.fetchone("SELECT title_id FROM titles WHERE title_id = ?", (dto.title_id,))
    if row is not None:
        return str(row["title_id"])

    # Fallback lookup by external_id if _find_existing_title_id mapped to an existing SQLite record
    ext_row = await db.fetchone(
        "SELECT title_id FROM titles WHERE source_id = ? AND external_id = ?",
        (entry.primary_source_id, dto.external_id),
    )
    return str(ext_row["title_id"]) if ext_row else None


async def sync_source_catalog(
    db: Database,
    registry: ProviderRegistry,
    image_cache: ImageCacheService | None,
    source_id: str,
    *,
    limit: int = MAX_CATALOG_BATCH_LIMIT,
    content_kinds: list[str] | None = None,
) -> dict[str, Any]:
    """Fetch up to 25 catalog cards from a real source and sequentially persist + compress posters."""
    src_row = await db.fetchone("SELECT * FROM sources WHERE source_id = ?", (source_id,))
    if src_row is None:
        raise ApiError(404, "SOURCE_NOT_FOUND", f"Источник '{source_id}' не найден")

    pkey = str(src_row["provider_key"])
    if pkey == "seed_demo":
        return {
            "source_id": source_id,
            "provider_key": pkey,
            "synced": 0,
            "by_kind": {},
            "errors": [],
            "skipped": True,
        }

    provider = registry.get(pkey)
    if provider is None:
        raise ApiError(400, "UNKNOWN_PROVIDER", f"Провайдер '{pkey}' не зарегистрирован")

    base_url = str(src_row["base_url"]) if src_row["base_url"] else None
    cfg = _parse_json_dict(src_row["config_json"])
    proxy_policy = await resolve_source_proxy_policy(db, src_row)
    cfg = {**cfg, "_proxy_policy": proxy_policy.to_config_dict()}
    kinds = content_kinds or _parse_json_list(src_row["content_kinds_json"])
    batch_limit = clamp_catalog_limit(limit)

    target_kinds: list[str | None]
    if pkey == "online_extractors":
        has_adapters = bool(
            (getattr(provider, "_get_anime_dl", lambda: None)() is not None)
            or (
                getattr(provider, "_get_hdrezka", lambda: None)() is not None
                and (
                    cfg.get("rezka_url")
                    or cfg.get("rezka_mirror")
                    or (base_url and "anilib" not in base_url.lower())
                )
            )
        )
        if has_adapters and kinds:
            target_kinds = list(dict.fromkeys(kinds))
        else:
            target_kinds = ["ANIME"] if (not kinds or "ANIME" in kinds) else []
    elif pkey in (
        "stremio_addon",
        "tmdb_catalog",
        "shikimori_catalog",
        "anilist_catalog",
        "tvmaze_catalog",
        "kinopoisk_catalog",
        "playlist_provider",
        "custom_http",
    ):
        target_kinds = list(dict.fromkeys(kinds)) if kinds else [None]
    else:
        target_kinds = [None]

    collected: list[MediaTitleDTO] = []
    seen_ext: set[str] = set()
    by_kind: dict[str, int] = {}
    errors: list[str] = []

    if len(target_kinds) > 1:
        per_kind_cap = max(5, batch_limit // len(target_kinds))
    else:
        per_kind_cap = batch_limit

    for kind in target_kinds:
        if len(collected) >= batch_limit:
            break
        req_limit = min(per_kind_cap, batch_limit - len(collected))
        try:
            fetched = await asyncio.wait_for(
                provider.fetch_catalog(
                    kind,
                    req_limit,
                    page=1,
                    base_url=base_url,
                    config=cfg,
                ),
                timeout=18.0,
            )
        except Exception as exc:
            msg = f"{kind or 'ALL'}: {exc}"
            logger.warning("Source %s catalog sync failed (%s): %s", source_id, pkey, msg)
            errors.append(msg)
            continue

        added_here = 0
        for item in fetched:
            if item.external_id in seen_ext:
                continue
            seen_ext.add(item.external_id)
            collected.append(item)
            by_kind[item.content_kind] = by_kind.get(item.content_kind, 0) + 1
            added_here += 1
            if len(collected) >= batch_limit:
                break
        if added_here == 0 and kind is None:
            break

    synced = 0
    if collected:
        synced = await upsert_catalog_titles(
            db,
            image_cache,
            collected[:batch_limit],
            source_id=source_id,
            cache_images=True,
        )

    now_str = now_iso()
    err_str = "; ".join(errors)[:300] if (errors and synced == 0) else None
    await db.execute(
        "UPDATE sources SET last_sync_at = ?, last_error = ?, updated_at = ? WHERE source_id = ?",
        (now_str, err_str, now_str, source_id),
    )
    return {
        "source_id": source_id,
        "provider_key": pkey,
        "synced": synced,
        "by_kind": by_kind,
        "errors": errors,
    }


def schedule_source_sync(app: FastAPI, source_id: str) -> None:
    """Trigger background source catalog sync cleanly inside FastAPI lifespan bg_tasks."""
    async def _runner() -> None:
        try:
            db = app.state.db
            registry = app.state.provider_registry
            image_cache = app.state.image_cache
            await sync_source_catalog(db, registry, image_cache, source_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Background source sync failed for %s: %s", source_id, exc)

    task = asyncio.create_task(_runner(), name=f"beacon-src-sync-{source_id}")
    bg_tasks: list[asyncio.Task[Any]] | None = getattr(app.state, "bg_tasks", None)
    if isinstance(bg_tasks, list):
        bg_tasks[:] = [t for t in bg_tasks if not t.done()]
        bg_tasks.append(task)


async def live_search_and_import(
    db: Database,
    registry: ProviderRegistry,
    image_cache: ImageCacheService | None,
    *,
    query: str,
    content_kinds: list[str] | None = None,
    per_provider_limit: int = 10,
    timeout_sec: float = 3.8,
) -> dict[str, Any]:
    """Legacy wrapper retained for explicit maintenance tools (federated search no longer auto-inserts)."""
    res = await federated_search_titles(
        db,
        registry,
        None,
        query=query,
        content_kinds=content_kinds,
        per_provider_limit=per_provider_limit,
        timeout_sec=timeout_sec,
    )
    return {"imported": 0, "providers_queried": res["providers_queried"], "found": res["total"]}
