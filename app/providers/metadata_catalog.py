"""Metadata catalog providers (TMDB API + Shikimori API) and external ID persistence."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import asdict
from typing import Any, Literal

import httpx

from app.core.beacon_bridge import beacon_bridge
from app.core.content_filter import (
    infer_original_language,
    is_title_unreleased,
    should_ingest_title,
)
from app.core.time_utils import now_iso, parse_iso_utc
from app.db.connection import Database
from app.media.image_cache import ImageCacheService
from app.providers.base import (
    AudioTrackDTO,
    BaseMediaProvider,
    EpisodeDTO,
    MAX_CATALOG_BATCH_LIMIT,
    MediaTitleDTO,
    ProviderError,
    ResolvedStreamDTO,
    StreamNotFoundError,
    TitleExternalIdsDTO,
    clamp_catalog_limit,
    is_future_air_date,
    release_episode_sort_key,
    utc_today_iso,
)

logger = logging.getLogger("beacon.metadata_catalog")

_BBCODE_RE = re.compile(r"\[/?[a-zA-Z0-9_=\-]+[^\]]*\]")
_MULTISPACE_RE = re.compile(r"\s+")

TMDB_IMAGE_POSTER_BASE = "https://image.tmdb.org/t/p/w500"
TMDB_IMAGE_BACKDROP_BASE = "https://image.tmdb.org/t/p/w780"
SHIKIMORI_BASE_SITE = "https://shikimori.io"
# ARM64 RSS guard: never materialize an unbounded episode list for a single TMDB card.
TMDB_MAX_EPISODES_PER_TITLE = 400

TMDB_GENRE_TOPIC_MAP: dict[int, tuple[str, str]] = {
    9648: ("TOPIC", "DETECTIVE_MYSTERY"),
    80: ("TOPIC", "DETECTIVE_MYSTERY"),
    35: ("TOPIC", "LIGHT_COMEDY"),
    10751: ("TOPIC", "FAMILY_STORIES"),
    18: ("TOPIC", "FAMILY_STORIES"),
    36: ("TOPIC", "HISTORY"),
    99: ("TOPIC", "NATURE_TRAVEL"),
    12: ("TOPIC", "NATURE_TRAVEL"),
    27: ("STOP_FLAG", "HORROR_MYSTIC"),
}


def _clean_bbcode(text: str | None) -> str:
    if not text:
        return ""
    cleaned = _BBCODE_RE.sub("", text)
    return _MULTISPACE_RE.sub(" ", cleaned).strip()


def _parse_year(date_str: str | None, fallback: int = 2024) -> int:
    if not date_str:
        return fallback
    m = re.match(r"(\d{4})", str(date_str))
    return int(m.group(1)) if m else fallback


def _build_search_text_local(t: MediaTitleDTO) -> str:
    parts = [
        t.title,
        t.original_title or "",
        t.romaji_title or "",
        t.cast_text or "",
        t.short_tagline or "",
        t.short_description or "",
        t.genres_label or "",
    ]
    return " ".join(p.strip() for p in parts if p and p.strip()).casefold()


async def get_title_external_ids(
    db: Database, title_id: str
) -> TitleExternalIdsDTO | None:
    row = await db.fetchone(
        "SELECT * FROM title_external_ids WHERE title_id = ?",
        (title_id,),
    )
    if row is None:
        return None
    keys = set(row.keys())
    return TitleExternalIdsDTO(
        title_id=str(row["title_id"]),
        tmdb_id=int(row["tmdb_id"]) if row["tmdb_id"] is not None else None,
        tmdb_media_type=str(row["tmdb_media_type"]) if row["tmdb_media_type"] else None,
        imdb_id=str(row["imdb_id"]) if row["imdb_id"] else None,
        kp_id=int(row["kp_id"]) if row["kp_id"] is not None else None,
        shikimori_id=str(row["shikimori_id"]) if row["shikimori_id"] else None,
        mal_id=int(row["mal_id"]) if ("mal_id" in keys and row["mal_id"] is not None) else None,
        anilist_id=int(row["anilist_id"]) if ("anilist_id" in keys and row["anilist_id"] is not None) else None,
        thetvdb_id=int(row["thetvdb_id"]) if ("thetvdb_id" in keys and row["thetvdb_id"] is not None) else None,
        tvmaze_id=int(row["tvmaze_id"]) if ("tvmaze_id" in keys and row["tvmaze_id"] is not None) else None,
        aniliberty_alias=str(row["aniliberty_alias"]) if row["aniliberty_alias"] else None,
        rezka_url=str(row["rezka_url"]) if row["rezka_url"] else None,
        match_source=str(row["match_source"]) if ("match_source" in keys and row["match_source"]) else None,
        match_label=str(row["match_label"]) if ("match_label" in keys and row["match_label"]) else None,
        match_confidence=(
            float(row["match_confidence"])
            if ("match_confidence" in keys and row["match_confidence"] is not None)
            else None
        ),
    )


async def upsert_title_external_ids(
    db: Database,
    title_id: str,
    *,
    tmdb_id: int | None = None,
    tmdb_media_type: str | None = None,
    imdb_id: str | None = None,
    kp_id: int | None = None,
    shikimori_id: str | None = None,
    mal_id: int | None = None,
    anilist_id: int | None = None,
    thetvdb_id: int | None = None,
    tvmaze_id: int | None = None,
    aniliberty_alias: str | None = None,
    rezka_url: str | None = None,
    match_source: str | None = None,
    match_label: str | None = None,
    match_confidence: float | None = None,
    force_overwrite_match: bool = False,
) -> None:
    if not force_overwrite_match and all(
        v is None
        for v in (
            tmdb_id,
            tmdb_media_type,
            imdb_id,
            kp_id,
            shikimori_id,
            mal_id,
            anilist_id,
            thetvdb_id,
            tvmaze_id,
            aniliberty_alias,
            rezka_url,
            match_source,
            match_label,
            match_confidence,
        )
    ):
        return
    now_str = now_iso()
    if force_overwrite_match:
        await db.execute(
            """
            INSERT INTO title_external_ids (
                title_id, tmdb_id, tmdb_media_type, imdb_id, kp_id,
                shikimori_id, mal_id, anilist_id, thetvdb_id, tvmaze_id,
                aniliberty_alias, rezka_url,
                match_source, match_label, match_confidence, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(title_id) DO UPDATE SET
                tmdb_id = COALESCE(excluded.tmdb_id, title_external_ids.tmdb_id),
                tmdb_media_type = COALESCE(excluded.tmdb_media_type, title_external_ids.tmdb_media_type),
                imdb_id = COALESCE(excluded.imdb_id, title_external_ids.imdb_id),
                kp_id = COALESCE(excluded.kp_id, title_external_ids.kp_id),
                shikimori_id = COALESCE(excluded.shikimori_id, title_external_ids.shikimori_id),
                mal_id = COALESCE(excluded.mal_id, title_external_ids.mal_id),
                anilist_id = COALESCE(excluded.anilist_id, title_external_ids.anilist_id),
                thetvdb_id = COALESCE(excluded.thetvdb_id, title_external_ids.thetvdb_id),
                tvmaze_id = COALESCE(excluded.tvmaze_id, title_external_ids.tvmaze_id),
                aniliberty_alias = excluded.aniliberty_alias,
                rezka_url = excluded.rezka_url,
                match_source = excluded.match_source,
                match_label = excluded.match_label,
                match_confidence = excluded.match_confidence,
                updated_at = excluded.updated_at
            """,
            (
                title_id,
                tmdb_id,
                tmdb_media_type,
                imdb_id,
                kp_id,
                shikimori_id,
                mal_id,
                anilist_id,
                thetvdb_id,
                tvmaze_id,
                aniliberty_alias,
                rezka_url,
                match_source,
                match_label,
                match_confidence,
                now_str,
            ),
        )
        return

    await db.execute(
        """
        INSERT INTO title_external_ids (
            title_id, tmdb_id, tmdb_media_type, imdb_id, kp_id,
            shikimori_id, mal_id, anilist_id, thetvdb_id, tvmaze_id,
            aniliberty_alias, rezka_url,
            match_source, match_label, match_confidence, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(title_id) DO UPDATE SET
            tmdb_id = COALESCE(excluded.tmdb_id, title_external_ids.tmdb_id),
            tmdb_media_type = COALESCE(excluded.tmdb_media_type, title_external_ids.tmdb_media_type),
            imdb_id = COALESCE(excluded.imdb_id, title_external_ids.imdb_id),
            kp_id = COALESCE(excluded.kp_id, title_external_ids.kp_id),
            shikimori_id = COALESCE(excluded.shikimori_id, title_external_ids.shikimori_id),
            mal_id = COALESCE(excluded.mal_id, title_external_ids.mal_id),
            anilist_id = COALESCE(excluded.anilist_id, title_external_ids.anilist_id),
            thetvdb_id = COALESCE(excluded.thetvdb_id, title_external_ids.thetvdb_id),
            tvmaze_id = COALESCE(excluded.tvmaze_id, title_external_ids.tvmaze_id),
            aniliberty_alias = COALESCE(excluded.aniliberty_alias, title_external_ids.aniliberty_alias),
            rezka_url = COALESCE(excluded.rezka_url, title_external_ids.rezka_url),
            match_source = COALESCE(excluded.match_source, title_external_ids.match_source),
            match_label = COALESCE(excluded.match_label, title_external_ids.match_label),
            match_confidence = COALESCE(excluded.match_confidence, title_external_ids.match_confidence),
            updated_at = excluded.updated_at
        """,
        (
            title_id,
            tmdb_id,
            tmdb_media_type,
            imdb_id,
            kp_id,
            shikimori_id,
            mal_id,
            anilist_id,
            thetvdb_id,
            tvmaze_id,
            aniliberty_alias,
            rezka_url,
            match_source,
            match_label,
            match_confidence,
            now_str,
        ),
    )


def _norm_dedup_name(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"[^a-zа-я0-9]+", "", str(text).casefold().replace("ё", "е"))


async def _find_existing_title_id(
    db: Database,
    t: MediaTitleDTO,
    source_id: str,
) -> str:
    from app.services.deduplicator import TitleDeduplicator

    resolved, _matched, _reason = await TitleDeduplicator.find_canonical_title_id(
        db, t, source_id
    )
    return resolved


async def upsert_catalog_titles(
    db: Database,
    image_cache: ImageCacheService | None,
    titles: list[MediaTitleDTO],
    *,
    source_id: str,
    cache_images: bool = False,
) -> int:
    """Persist up to 25 MediaTitleDTO cards sequentially with unified entity resolution & priority merge."""
    if not titles:
        return 0
    from app.services.deduplicator import TitleDeduplicator

    now_str = now_iso()
    count = 0

    for t in titles[:MAX_CATALOG_BATCH_LIMIT]:
        resolved_title_id, matched_existing, _reason = await TitleDeduplicator.find_canonical_title_id(
            db, t, source_id
        )
        incoming_wins = True
        if matched_existing:
            incoming_wins = await TitleDeduplicator.should_incoming_override_metadata(
                db, resolved_title_id, source_id
            )
        poster_url: str | None = None
        backdrop_url: str | None = None

        if image_cache is not None:
            if cache_images and t.poster_source_url:
                try:
                    poster_url = await image_cache.download_and_cache(
                        db, t.poster_source_url, resolved_title_id, "poster"
                    )
                except Exception:
                    poster_url = None
            if poster_url is None:
                poster_url = await image_cache.ensure_seed_asset(
                    db, resolved_title_id, "poster", t.palette_rgb
                )

            if (
                cache_images
                and t.backdrop_source_url
                and t.backdrop_source_url != t.poster_source_url
            ):
                try:
                    backdrop_url = await image_cache.download_and_cache(
                        db, t.backdrop_source_url, resolved_title_id, "backdrop"
                    )
                except Exception:
                    backdrop_url = None
            if backdrop_url is None:
                if t.backdrop_source_url and t.backdrop_source_url == t.poster_source_url:
                    backdrop_url = poster_url
                else:
                    backdrop_url = await image_cache.ensure_seed_asset(
                        db, resolved_title_id, "backdrop", t.palette_rgb
                    )

        search_text = _build_search_text_local(t)
        orig_lang = infer_original_language(
            original_language=t.original_language,
            content_kind=t.content_kind,
            country_label=t.country_label,
        )
        p_stat = t.playable_status if t.playable_status in ("unknown", "verified", "unavailable") else "unknown"

        if incoming_wins:
            conflict_sql = """
                title = CASE WHEN length(trim(excluded.title)) > 0 THEN excluded.title ELSE titles.title END,
                original_title = COALESCE(excluded.original_title, titles.original_title),
                romaji_title = COALESCE(excluded.romaji_title, titles.romaji_title),
                search_text = excluded.search_text,
                seasons_count = MAX(titles.seasons_count, excluded.seasons_count),
                rating = CASE WHEN excluded.rating > 0 THEN excluded.rating ELSE titles.rating END,
                short_tagline = CASE WHEN length(excluded.short_tagline) > 0 THEN excluded.short_tagline ELSE titles.short_tagline END,
                short_description = CASE WHEN length(excluded.short_description) > 0 THEN excluded.short_description ELSE titles.short_description END,
                series_status = excluded.series_status,
                air_day_of_week = COALESCE(excluded.air_day_of_week, titles.air_day_of_week),
                next_episode_at = COALESCE(excluded.next_episode_at, titles.next_episode_at),
                poster_url = COALESCE(excluded.poster_url, titles.poster_url),
                backdrop_url = COALESCE(excluded.backdrop_url, titles.backdrop_url),
                poster_source_url = COALESCE(excluded.poster_source_url, titles.poster_source_url),
                backdrop_source_url = COALESCE(excluded.backdrop_source_url, titles.backdrop_source_url),
                original_language = COALESCE(excluded.original_language, titles.original_language),
                release_date = COALESCE(excluded.release_date, titles.release_date),
                vote_count = MAX(titles.vote_count, excluded.vote_count),
                popularity = MAX(titles.popularity, excluded.popularity),
                playable_status = CASE
                    WHEN titles.playable_status = 'verified' THEN 'verified'
                    WHEN excluded.playable_status != 'unknown' THEN excluded.playable_status
                    ELSE titles.playable_status
                END,
                source_id = excluded.source_id,
                updated_at = excluded.updated_at
            """
        else:
            # Lower-priority source: enrich ONLY missing fields without overwriting canonical metadata
            conflict_sql = """
                original_title = COALESCE(titles.original_title, excluded.original_title),
                romaji_title = COALESCE(titles.romaji_title, excluded.romaji_title),
                seasons_count = MAX(titles.seasons_count, excluded.seasons_count),
                rating = CASE WHEN titles.rating > 0 THEN titles.rating ELSE excluded.rating END,
                short_tagline = CASE WHEN length(titles.short_tagline) > 0 THEN titles.short_tagline ELSE excluded.short_tagline END,
                short_description = CASE WHEN length(titles.short_description) > 0 THEN titles.short_description ELSE excluded.short_description END,
                air_day_of_week = COALESCE(titles.air_day_of_week, excluded.air_day_of_week),
                next_episode_at = COALESCE(titles.next_episode_at, excluded.next_episode_at),
                poster_url = COALESCE(titles.poster_url, excluded.poster_url),
                backdrop_url = COALESCE(titles.backdrop_url, excluded.backdrop_url),
                poster_source_url = COALESCE(titles.poster_source_url, excluded.poster_source_url),
                backdrop_source_url = COALESCE(titles.backdrop_source_url, excluded.backdrop_source_url),
                original_language = COALESCE(titles.original_language, excluded.original_language),
                release_date = COALESCE(titles.release_date, excluded.release_date),
                vote_count = MAX(titles.vote_count, excluded.vote_count),
                popularity = MAX(titles.popularity, excluded.popularity),
                playable_status = CASE
                    WHEN titles.playable_status = 'verified' THEN 'verified'
                    WHEN excluded.playable_status != 'unknown' THEN excluded.playable_status
                    ELSE titles.playable_status
                END,
                updated_at = excluded.updated_at
            """

        await db.execute(
            f"""
            INSERT INTO titles (
                title_id, type, content_kind, title, original_title, romaji_title,
                search_text, year, duration_minutes, seasons_count, country_label,
                genres_label, rating, short_tagline, short_description, cast_text,
                series_status, air_day_of_week, next_episode_at,
                poster_url, backdrop_url, poster_source_url, backdrop_source_url,
                is_calibration_blitz, blitz_short_line, source_id, external_id,
                original_language, release_date, vote_count, popularity, playable_status,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(title_id) DO UPDATE SET
            {conflict_sql}
            """,
            (
                resolved_title_id,
                t.type,
                t.content_kind,
                t.title,
                t.original_title,
                t.romaji_title,
                search_text,
                t.year,
                t.duration_minutes,
                t.seasons_count,
                t.country_label,
                t.genres_label,
                t.rating,
                t.short_tagline,
                t.short_description,
                t.cast_text,
                t.series_status,
                t.air_day_of_week,
                t.next_episode_at,
                poster_url,
                backdrop_url,
                t.poster_source_url,
                t.backdrop_source_url,
                1 if t.is_calibration_blitz else 0,
                t.blitz_short_line,
                source_id,
                t.external_id,
                orig_lang,
                t.release_date,
                int(t.vote_count or 0),
                float(t.popularity or 0.0),
                p_stat,
                now_str,
                now_str,
            ),
        )

        ext = t.external_ids or {}
        await upsert_title_external_ids(
            db,
            resolved_title_id,
            tmdb_id=int(ext["tmdb_id"]) if ext.get("tmdb_id") is not None and str(ext["tmdb_id"]).isdigit() else None,
            tmdb_media_type=str(ext["tmdb_media_type"]) if ext.get("tmdb_media_type") else None,
            imdb_id=str(ext["imdb_id"]) if ext.get("imdb_id") else None,
            kp_id=int(ext["kp_id"]) if ext.get("kp_id") is not None and str(ext["kp_id"]).isdigit() else None,
            shikimori_id=str(ext["shikimori_id"]) if ext.get("shikimori_id") else None,
            mal_id=int(ext["mal_id"]) if ext.get("mal_id") is not None and str(ext["mal_id"]).isdigit() else None,
            anilist_id=int(ext["anilist_id"]) if ext.get("anilist_id") is not None and str(ext["anilist_id"]).isdigit() else None,
            thetvdb_id=int(ext["thetvdb_id"]) if ext.get("thetvdb_id") is not None and str(ext["thetvdb_id"]).isdigit() else None,
            tvmaze_id=int(ext["tvmaze_id"]) if ext.get("tvmaze_id") is not None and str(ext["tvmaze_id"]).isdigit() else None,
            aniliberty_alias=str(ext["aniliberty_alias"]) if ext.get("aniliberty_alias") else None,
            rezka_url=str(ext["rezka_url"]) if ext.get("rezka_url") else None,
            match_source=str(ext["match_source"]) if ext.get("match_source") else None,
            match_label=str(ext["match_label"]) if ext.get("match_label") else None,
            match_confidence=float(ext["match_confidence"]) if ext.get("match_confidence") is not None else None,
        )

        for tag_type, tag_code in t.tags:
            await db.execute(
                "INSERT OR IGNORE INTO title_tags (title_id, tag_type, tag_code) VALUES (?, ?, ?)",
                (resolved_title_id, tag_type, tag_code),
            )

        episodes = list(t.episodes)
        if t.type == "MOVIE" and not episodes:
            episodes = [
                EpisodeDTO(
                    episode_id=f"ep_{resolved_title_id}_movie",
                    season_number=0,
                    episode_number=0,
                    title=t.title,
                    subtitle=None,
                    duration_sec=max(1, t.duration_minutes) * 60,
                    external_episode_id=f"ext_{resolved_title_id}_movie",
                    available_audio=[AudioTrackDTO("Русская озвучка", "Русская озвучка", "DUB", "ru")],
                )
            ]

        today_iso = utc_today_iso()
        if t.type != "MOVIE":
            dedup_eps: dict[tuple[int, int], EpisodeDTO] = {}
            for ep in episodes:
                if is_future_air_date(ep.air_date, today_iso=today_iso):
                    continue
                se_key = (int(ep.season_number), int(ep.episode_number))
                if se_key not in dedup_eps:
                    dedup_eps[se_key] = ep
            episodes = sorted(
                dedup_eps.values(),
                key=lambda ep: release_episode_sort_key(ep.season_number, ep.episode_number),
            )

        for ep in episodes:
            expected_ep_id = (
                f"ep_{resolved_title_id}_movie"
                if t.type == "MOVIE"
                else f"ep_{resolved_title_id}_s{ep.season_number:02d}_e{ep.episode_number:02d}"
            )
            audio_json = json.dumps(
                [asdict(a) for a in (ep.available_audio or [AudioTrackDTO("Русская озвучка", "Русская озвучка", "DUB", "ru")])],
                ensure_ascii=False,
            )
            await db.execute(
                """
                INSERT INTO episodes (
                    title_id, episode_id, season_number, episode_number,
                    title, subtitle, duration_sec, intro_start_sec, intro_end_sec,
                    credits_start_sec, air_date, external_episode_id,
                    available_audio_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(title_id, episode_id) DO UPDATE SET
                    season_number = excluded.season_number,
                    episode_number = excluded.episode_number,
                    title = CASE WHEN COALESCE(excluded.title, '') != '' THEN excluded.title ELSE episodes.title END,
                    duration_sec = CASE WHEN excluded.duration_sec > 0 THEN excluded.duration_sec ELSE episodes.duration_sec END,
                    air_date = COALESCE(excluded.air_date, episodes.air_date),
                    intro_start_sec = COALESCE(excluded.intro_start_sec, episodes.intro_start_sec),
                    intro_end_sec = COALESCE(excluded.intro_end_sec, episodes.intro_end_sec),
                    credits_start_sec = COALESCE(excluded.credits_start_sec, episodes.credits_start_sec),
                    updated_at = excluded.updated_at
                """,
                (
                    resolved_title_id,
                    expected_ep_id,
                    0 if t.type == "MOVIE" else ep.season_number,
                    0 if t.type == "MOVIE" else ep.episode_number,
                    ep.title,
                    ep.subtitle,
                    ep.duration_sec,
                    ep.intro_start_sec,
                    ep.intro_end_sec,
                    ep.credits_start_sec,
                    ep.air_date,
                    ep.external_episode_id,
                    audio_json,
                    now_str,
                    now_str,
                ),
            )
        count += 1

    await db.execute(
        "UPDATE profiles SET home_version = home_version + 1, catalog_version = catalog_version + 1"
    )
    return count


class TmdbCatalogProvider(BaseMediaProvider):
    """Official TMDB REST v3/v4 metadata catalog provider using TMDB_API_KEY secret."""

    provider_key = "tmdb_catalog"
    display_name = "TMDB Catalog (Meta)"
    is_metadata_only = True

    def __init__(
        self,
        http_client: httpx.AsyncClient | None = None,
        *,
        api_base: str = "https://api.themoviedb.org/3",
    ) -> None:
        super().__init__(http_client=http_client)
        self.api_base = api_base.rstrip("/")

    def _get_api_key(self) -> str | None:
        key = beacon_bridge.get_secret("TMDB_API_KEY")
        return key.strip() if key and key.strip() else None

    async def _request_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        api_key = self._get_api_key()
        if not api_key:
            raise ProviderError(
                "Секрет TMDB_API_KEY не настроен",
                code="TMDB_KEY_MISSING",
                retryable=False,
            )

        url = f"{self.api_base}/{path.lstrip('/')}"
        req_params: dict[str, Any] = {"language": "ru-RU"}
        if params:
            req_params.update(params)

        headers: dict[str, str] = {"Accept": "application/json"}
        if api_key.startswith("eyJ") or len(api_key) > 45:
            headers["Authorization"] = f"Bearer {api_key}"
        else:
            req_params["api_key"] = api_key

        client = self._require_http_client(config)
        owns = self._owns_http_client(client)
        try:
            resp = await client.get(url, params=req_params, headers=headers)
            if resp.status_code in (401, 403):
                raise ProviderError(
                    f"TMDB API отклонил ключ (HTTP {resp.status_code})",
                    code="TMDB_AUTH_ERROR",
                    status_code=resp.status_code,
                    retryable=False,
                )
            resp.raise_for_status()
            return dict(resp.json())
        finally:
            if owns:
                await client.aclose()

    _DORAMA_ORIGIN_COUNTRIES: frozenset[str] = frozenset({"KR", "JP", "CN", "TW", "HK", "TH"})
    _DORAMA_ORIGIN_LANGS: frozenset[str] = frozenset({"ko", "ja", "zh", "th"})
    # Exclude Animation (16), Documentary (99), News (10763), Reality (10764), Talk (10767)
    _NON_DORAMA_TV_GENRES: frozenset[int] = frozenset({16, 99, 10763, 10764, 10767})

    def _classify_tmdb_kind(
        self,
        media_type: str,
        genres: list[dict[str, Any]],
        origin_countries: list[str],
        *,
        original_language: str | None = None,
    ) -> Literal["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"]:
        content_type: Literal["MOVIE", "SERIES"] = "MOVIE" if media_type == "movie" else "SERIES"
        if content_type != "SERIES":
            # Strictly keep Asian feature films (KR/JP/CN/TW/HK/TH) as MOVIE
            return "MOVIE"
        genre_ids = {int(g.get("id", 0)) for g in genres if g.get("id") is not None}
        countries = {str(c).upper() for c in origin_countries}
        lang = (original_language or "").strip().lower()
        if "-" in lang:
            lang = lang.split("-", 1)[0]
        if 16 in genre_ids:
            if (countries & {"CN", "TW", "HK"}) or lang == "zh":
                return "DONGHUA"
            if "JP" in countries or lang == "ja":
                return "ANIME"
        # Apply DORAMA rule strictly for content_type == "SERIES" (live-action Asian series)
        if (countries & self._DORAMA_ORIGIN_COUNTRIES or lang in self._DORAMA_ORIGIN_LANGS) and not (
            genre_ids & self._NON_DORAMA_TV_GENRES
        ):
            return "DORAMA"
        return "SERIES"

    def _dto_from_tmdb_detail(
        self, data: dict[str, Any], media_type: Literal["movie", "tv"]
    ) -> MediaTitleDTO:
        tmdb_id = int(data["id"])
        genres = data.get("genres") or []
        genre_ids = [int(g.get("id", 0)) for g in genres if g.get("id") is not None]
        genres_label = " • ".join(str(g.get("name")) for g in genres[:3] if g.get("name")) or (
            "Кино" if media_type == "movie" else "Сериал"
        )

        origin_countries = [str(c) for c in (data.get("origin_country") or [])]
        if not origin_countries and data.get("production_countries"):
            origin_countries = [
                str(c.get("iso_3166_1") or c.get("name") or "")
                for c in data["production_countries"]
                if c.get("iso_3166_1") or c.get("name")
            ]
        country_label = ", ".join(origin_countries[:2]) or "Мир"

        orig_lang_raw = str(data.get("original_language") or "").strip().lower() or None
        kind = self._classify_tmdb_kind(
            media_type, genres, origin_countries, original_language=orig_lang_raw
        )
        title_str = str(
            data.get("title")
            or data.get("name")
            or data.get("original_title")
            or data.get("original_name")
            or f"TMDB #{tmdb_id}"
        )
        orig_str = data.get("original_title") or data.get("original_name")
        release_date_raw = data.get("release_date") or data.get("first_air_date")
        release_date_str = str(release_date_raw).strip() if release_date_raw else None
        year = _parse_year(release_date_str, 2024)
        vote_count = int(data.get("vote_count") or 0)
        popularity = float(data.get("popularity") or 0.0)

        runtime_raw = data.get("runtime")
        if not runtime_raw and data.get("episode_run_time"):
            runtime_raw = data["episode_run_time"][0]
        duration_min = int(runtime_raw or (110 if media_type == "movie" else 45))

        status_raw = str(data.get("status") or "").lower()
        if is_title_unreleased(tmdb_status=status_raw, release_date=release_date_str, year=year):
            series_status: Literal["RELEASED", "ONGOING", "COMPLETED", "ANNOUNCED"] = "ANNOUNCED"
        elif media_type == "movie":
            series_status = "RELEASED"
        elif "returning" in status_raw or "production" in status_raw:
            series_status = "ONGOING"
        elif "planned" in status_raw or "rumored" in status_raw:
            series_status = "ANNOUNCED"
        else:
            series_status = "COMPLETED"

        next_ep = data.get("next_episode_to_air") or {}
        next_ep_at = next_ep.get("air_date")
        air_dow: int | None = None
        if next_ep_at:
            dt = parse_iso_utc(f"{next_ep_at}T12:00:00Z")
            if dt is not None:
                air_dow = dt.isoweekday()

        ext_ids_obj = data.get("external_ids") or {}
        imdb_id = data.get("imdb_id") or ext_ids_obj.get("imdb_id")

        credits = data.get("credits") or {}
        cast_names = [str(c.get("name")) for c in (credits.get("cast") or [])[:4] if c.get("name")]

        poster_path = data.get("poster_path")
        backdrop_path = data.get("backdrop_path")
        overview = str(data.get("overview") or "").strip()
        tagline = str(data.get("tagline") or "").strip() or (overview[:110] + "..." if len(overview) > 110 else overview)

        tags: list[tuple[str, str]] = []
        for gid in genre_ids:
            if gid in TMDB_GENRE_TOPIC_MAP:
                tags.append(TMDB_GENRE_TOPIC_MAP[gid])
        if not any(tt == "TOPIC" for tt, _ in tags):
            tags.append(("TOPIC", "FAMILY_STORIES"))
        tags.append(("ERA", "MODERN" if year >= 2005 else "CLASSIC"))

        title_id = f"ttl_tmdb_{media_type}_{tmdb_id}"
        seasons_count = 0 if media_type == "movie" else int(data.get("number_of_seasons") or 1)

        default_audio_tracks = [AudioTrackDTO("Дубляж", "Русский дубляж", "DUB", "ru")]
        if kind == "ANIME":
            default_audio_tracks.append(
                AudioTrackDTO("Оригинал (Японский)", "Оригинал (Японский, без субтитров)", "ORIGINAL", "ja")
            )

        episodes: list[EpisodeDTO] = []
        if media_type == "movie":
            episodes.append(
                EpisodeDTO(
                    episode_id=f"ep_{title_id}_movie",
                    season_number=0,
                    episode_number=0,
                    title=title_str,
                    subtitle=None,
                    duration_sec=duration_min * 60,
                    external_episode_id=f"tmdb:{media_type}:{tmdb_id}:0:0",
                    available_audio=list(default_audio_tracks),
                )
            )
        elif series_status != "ANNOUNCED":
            # Multi-season: materialize aired regular seasons (season_number >= 1) in release order
            today_iso = utc_today_iso()
            seasons_raw = [
                s for s in (data.get("seasons") if isinstance(data.get("seasons"), list) else [])
                if isinstance(s, dict)
            ]
            seasons_raw.sort(key=lambda s: int(s.get("season_number") or 0))
            last_ep = data.get("last_episode_to_air") or {}
            try:
                last_s = int(last_ep.get("season_number") or 0)
            except (TypeError, ValueError):
                last_s = 0
            try:
                last_e = int(last_ep.get("episode_number") or 0)
            except (TypeError, ValueError):
                last_e = 0
            generated = 0
            for season in seasons_raw:
                try:
                    s_num = int(season.get("season_number") or 0)
                    ep_total = int(season.get("episode_count") or 0)
                except (TypeError, ValueError):
                    continue
                if s_num < 1 or ep_total <= 0:
                    continue
                if is_future_air_date(season.get("air_date"), today_iso=today_iso):
                    continue
                if last_s >= 1:
                    if s_num > last_s:
                        continue
                    if s_num == last_s and last_e > 0:
                        ep_total = min(ep_total, last_e)
                for ep_n in range(1, ep_total + 1):
                    if generated >= TMDB_MAX_EPISODES_PER_TITLE:
                        break
                    episodes.append(
                        EpisodeDTO(
                            episode_id=f"ep_{title_id}_s{s_num:02d}_e{ep_n:02d}",
                            season_number=s_num,
                            episode_number=ep_n,
                            title=f"Серия {ep_n}",
                            subtitle=None,
                            duration_sec=duration_min * 60,
                            external_episode_id=f"tmdb:{media_type}:{tmdb_id}:{s_num}:{ep_n}",
                            available_audio=list(default_audio_tracks),
                        )
                    )
                    generated += 1
                if generated >= TMDB_MAX_EPISODES_PER_TITLE:
                    break
            if not episodes and last_e > 0:
                # Fallback for listings without a seasons array: infer from last_episode_to_air
                s_num = max(1, last_s or 1)
                e_cnt = max(1, min(last_e, TMDB_MAX_EPISODES_PER_TITLE))
                for ep_n in range(1, e_cnt + 1):
                    episodes.append(
                        EpisodeDTO(
                            episode_id=f"ep_{title_id}_s{s_num:02d}_e{ep_n:02d}",
                            season_number=s_num,
                            episode_number=ep_n,
                            title=f"Серия {ep_n}",
                            subtitle=None,
                            duration_sec=duration_min * 60,
                            external_episode_id=f"tmdb:{media_type}:{tmdb_id}:{s_num}:{ep_n}",
                            available_audio=list(default_audio_tracks),
                        )
                    )

        return MediaTitleDTO(
            title_id=title_id,
            external_id=f"{media_type}:{tmdb_id}",
            type="MOVIE" if media_type == "movie" else "SERIES",
            content_kind=kind,
            title=title_str,
            original_title=str(orig_str) if orig_str else None,
            year=year,
            duration_minutes=duration_min,
            seasons_count=seasons_count,
            country_label=country_label,
            genres_label=genres_label,
            rating=round(float(data.get("vote_average") or 7.0), 1),
            short_tagline=tagline or genres_label,
            short_description=overview or f"{title_str} ({year})",
            cast_text=", ".join(cast_names),
            series_status=series_status,
            air_day_of_week=air_dow,
            next_episode_at=f"{next_ep_at}T12:00:00Z" if next_ep_at else None,
            poster_source_url=f"{TMDB_IMAGE_POSTER_BASE}{poster_path}" if poster_path else None,
            backdrop_source_url=f"{TMDB_IMAGE_BACKDROP_BASE}{backdrop_path}" if backdrop_path else None,
            tags=list(dict.fromkeys(tags)),
            episodes=episodes,
            external_ids={
                "tmdb_id": tmdb_id,
                "tmdb_media_type": media_type,
                "imdb_id": str(imdb_id) if imdb_id else None,
            },
            original_language=orig_lang_raw,
            release_date=release_date_str,
            vote_count=vote_count,
            popularity=popularity,
        )

    async def fetch_collections(
        self,
        limit: int = 12,
        *,
        page: int = 1,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        capped = clamp_catalog_limit(limit)
        req_page = max(1, page)
        movies_raw = await self._request_json("movie/popular", {"page": req_page}, config=config)
        tv_raw = await self._request_json("tv/on_the_air", {"page": req_page}, config=config)

        results: list[MediaTitleDTO] = []
        half = max(1, capped // 2)
        for m in (movies_raw.get("results") or [])[:half]:
            detail = await self.get_title_details(f"movie:{m['id']}", config=config)
            if detail is not None:
                results.append(detail)
        for tv in (tv_raw.get("results") or [])[:half]:
            detail = await self.get_title_details(f"tv:{tv['id']}", config=config)
            if detail is not None:
                results.append(detail)
        return results

    async def fetch_catalog(
        self,
        content_kind: str | None = None,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        *,
        page: int = 1,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        if not self._get_api_key():
            return []
        capped = clamp_catalog_limit(limit)
        req_page = max(1, page)
        cfg = config or {}
        target_year = cfg.get("harvester_year")
        kind_up = (content_kind or "ALL").strip().upper()
        if kind_up == "ALL" and not target_year:
            return await self.fetch_collections(limit=capped, page=req_page, config=cfg)

        media_type: Literal["movie", "tv"] = "movie" if kind_up == "MOVIE" else "tv"
        if kind_up == "MOVIE":
            if target_year:
                listing = await self._request_json(
                    "discover/movie",
                    {
                        "primary_release_year": int(target_year),
                        "sort_by": "popularity.desc",
                        "page": req_page,
                    },
                    config=cfg,
                )
            else:
                listing = await self._request_json("movie/popular", {"page": req_page}, config=cfg)
        elif kind_up == "SERIES":
            if target_year:
                listing = await self._request_json(
                    "discover/tv",
                    {
                        "first_air_date_year": int(target_year),
                        "sort_by": "popularity.desc",
                        "page": req_page,
                    },
                    config=cfg,
                )
            else:
                listing = await self._request_json("tv/on_the_air", {"page": req_page}, config=cfg)
        elif kind_up == "DORAMA":
            params_d: dict[str, Any] = {
                "with_origin_country": "KR|JP|CN|TW",
                "without_genres": "16,99,10763,10764,10767",
                "sort_by": "popularity.desc",
                "page": req_page,
            }
            if target_year:
                params_d["first_air_date_year"] = int(target_year)
            listing = await self._request_json("discover/tv", params_d, config=cfg)
        elif kind_up == "ANIME":
            params_a: dict[str, Any] = {
                "with_origin_country": "JP",
                "with_genres": "16",
                "sort_by": "popularity.desc",
                "page": req_page,
            }
            if target_year:
                params_a["first_air_date_year"] = int(target_year)
            listing = await self._request_json("discover/tv", params_a, config=cfg)
        elif kind_up == "DONGHUA":
            params_c: dict[str, Any] = {
                "with_origin_country": "CN",
                "with_genres": "16",
                "sort_by": "popularity.desc",
                "page": req_page,
            }
            if target_year:
                params_c["first_air_date_year"] = int(target_year)
            listing = await self._request_json("discover/tv", params_c, config=cfg)
        elif kind_up == "ALL" and target_year:
            media_type = "movie"
            listing = await self._request_json(
                "discover/movie",
                {
                    "primary_release_year": int(target_year),
                    "sort_by": "popularity.desc",
                    "page": req_page,
                },
                config=cfg,
            )
        else:
            return []

        content_filter = cfg.get("content_filter") if isinstance(cfg.get("content_filter"), dict) else None
        results: list[MediaTitleDTO] = []
        for entry in (listing.get("results") or []):
            if len(results) >= capped:
                break
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            if content_filter is not None:
                e_lang = entry.get("original_language")
                e_title = str(entry.get("title") or entry.get("name") or entry.get("original_title") or entry.get("original_name") or "")
                e_orig = entry.get("original_title") or entry.get("original_name")
                e_rel = entry.get("release_date") or entry.get("first_air_date")
                if not should_ingest_title(
                    original_language=str(e_lang) if e_lang else None,
                    title=e_title,
                    description=str(entry.get("overview") or ""),
                    original_title=str(e_orig) if e_orig else None,
                    vote_count=int(entry.get("vote_count") or 0) if entry.get("vote_count") is not None else None,
                    popularity=float(entry.get("popularity") or 0.0) if entry.get("popularity") is not None else None,
                    content_kind=kind_up if kind_up != "ALL" else None,
                    release_date=str(e_rel) if e_rel else None,
                    content_filter=content_filter,
                ):
                    continue
            detail = await self.get_title_details(f"{media_type}:{entry['id']}", config=cfg)
            if detail is None:
                continue
            if content_filter is not None and not should_ingest_title(
                original_language=detail.original_language,
                title=detail.title,
                description=detail.short_description,
                original_title=detail.original_title,
                vote_count=detail.vote_count,
                popularity=detail.popularity,
                content_kind=detail.content_kind,
                country_label=detail.country_label,
                series_status=detail.series_status,
                release_date=detail.release_date,
                year=detail.year,
                content_filter=content_filter,
            ):
                continue
            results.append(detail)
        return results

    async def search_catalog(
        self,
        query: str,
        content_kind: str | None = None,
        *,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        if not self._get_api_key() or len(query.strip()) < 2:
            return []
        capped = clamp_catalog_limit(limit)
        items = await self.search(query, config=config)
        kind_up = (content_kind or "ALL").strip().upper()
        if kind_up != "ALL":
            items = [i for i in items if i.content_kind == kind_up]
        return items[:capped]

    async def search(
        self,
        query: str,
        *,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        if not query.strip():
            return []
        data = await self._request_json(
            "search/multi",
            {"query": query.strip(), "page": 1},
            config=config,
        )
        out: list[MediaTitleDTO] = []
        for item in (data.get("results") or [])[:8]:
            mtype = item.get("media_type")
            if mtype not in ("movie", "tv"):
                continue
            detail = await self.get_title_details(f"{mtype}:{item['id']}", config=config)
            if detail is not None:
                out.append(detail)
        return out

    async def get_title_details(
        self,
        external_id: str,
        *,
        config: dict[str, Any] | None = None,
    ) -> MediaTitleDTO | None:
        if ":" in external_id:
            raw_type, raw_id = external_id.split(":", 1)
            media_type: Literal["movie", "tv"] = "tv" if raw_type == "tv" else "movie"
        else:
            media_type = "movie"
            raw_id = external_id
        data = await self._request_json(
            f"{media_type}/{raw_id}",
            {"append_to_response": "external_ids,credits"},
            config=config,
        )
        return self._dto_from_tmdb_detail(data, media_type)

    async def get_episodes(self, external_id: str, season: int) -> list[EpisodeDTO]:
        if ":" in external_id:
            raw_type, raw_id = external_id.split(":", 1)
            if raw_type == "movie":
                return []
        else:
            raw_id = external_id
        data = await self._request_json(f"tv/{raw_id}/season/{season}")
        title_id = f"ttl_tmdb_tv_{raw_id}"
        today_iso = utc_today_iso()
        raw_eps = [ep for ep in (data.get("episodes") or []) if isinstance(ep, dict)]
        raw_eps.sort(key=lambda ep: int(ep.get("episode_number") or 0))
        eps: list[EpisodeDTO] = []
        seen_ep_nums: set[int] = set()
        for ep in raw_eps:
            ep_num = int(ep.get("episode_number") or 0)
            if ep_num <= 0 or ep_num in seen_ep_nums:
                continue
            ep_air = str(ep.get("air_date") or "").strip() or None
            if is_future_air_date(ep_air, today_iso=today_iso):
                continue
            seen_ep_nums.add(ep_num)
            dur_min = int(ep.get("runtime") or 45)
            eps.append(
                EpisodeDTO(
                    episode_id=f"ep_{title_id}_s{season:02d}_e{ep_num:02d}",
                    season_number=season,
                    episode_number=ep_num,
                    title=str(ep.get("name") or f"Серия {ep_num}"),
                    subtitle=None,
                    duration_sec=dur_min * 60,
                    air_date=ep_air,
                    external_episode_id=f"tmdb:tv:{raw_id}:{season}:{ep_num}",
                    available_audio=[AudioTrackDTO("Дубляж", "Русский дубляж", "DUB", "ru")],
                )
            )
        return eps

    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        raise StreamNotFoundError("TmdbCatalogProvider supplies metadata only")

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self._get_api_key():
            return {"ok": False, "ping_ms": None, "message": "Не задан секрет TMDB_API_KEY в Beacon"}
        started = time.perf_counter()
        data = await self._request_json("configuration", config=config)
        ping_ms = int(round((time.perf_counter() - started) * 1000))
        return {
            "ok": bool(data.get("images")),
            "ping_ms": ping_ms,
            "message": f"TMDB API доступен и авторизован ({ping_ms} мс)",
        }


class ShikimoriCatalogProvider(BaseMediaProvider):
    """Keyless Shikimori API v1 catalog + ongoing calendar client with polite rate limiting."""

    provider_key = "shikimori_catalog"
    display_name = "Shikimori Catalog (Anime)"
    is_metadata_only = True

    def __init__(
        self,
        http_client: httpx.AsyncClient | None = None,
        *,
        api_base: str = "https://shikimori.io/api",
        min_interval_sec: float = 0.35,
        user_agent: str = "BeaconMedia/1.0",
    ) -> None:
        super().__init__(http_client=http_client)
        cleaned_base = (api_base or "https://shikimori.io/api").strip().rstrip("/")
        if "shikimori.one" in cleaned_base:
            cleaned_base = cleaned_base.replace("shikimori.one", "shikimori.io")
        self.api_base = cleaned_base
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self.user_agent = user_agent
        self._rate_lock = asyncio.Lock()
        self._last_request_mono = 0.0

    async def _request_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        config: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.api_base}/{path.lstrip('/')}"
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        client = self._require_http_client(config)
        owns = self._owns_http_client(client)
        try:
            for attempt in range(2):
                async with self._rate_lock:
                    now_mono = time.monotonic()
                    wait_for = self.min_interval_sec - (now_mono - self._last_request_mono)
                    if wait_for > 0:
                        await asyncio.sleep(wait_for)
                    self._last_request_mono = time.monotonic()

                resp = await client.get(
                    url,
                    params=params,
                    headers=headers,
                    follow_redirects=True,
                )
                if resp.status_code == 429 and attempt == 0:
                    retry_after = float(resp.headers.get("Retry-After", "1.0") or "1.0")
                    await asyncio.sleep(min(retry_after, 2.0))
                    continue
                resp.raise_for_status()
                return resp.json()
        finally:
            if owns:
                await client.aclose()

    def _abs_image_url(self, rel_or_abs: str | None) -> str | None:
        if not rel_or_abs:
            return None
        val = str(rel_or_abs).strip()
        if val.startswith("http://") or val.startswith("https://"):
            return val
        if "missing_" in val:
            return None
        return f"{SHIKIMORI_BASE_SITE}{val if val.startswith('/') else '/' + val}"

    def _dto_from_shikimori(
        self,
        item: dict[str, Any],
        *,
        next_episode_at: str | None = None,
    ) -> MediaTitleDTO:
        shiki_id = str(item["id"])
        raw_kind = str(item.get("kind") or "tv").lower()
        is_movie = raw_kind == "movie"
        title_ru = str(item.get("russian") or "").strip()
        romaji = str(item.get("name") or "").strip()
        english = str(item.get("english") or "").strip()
        display_title = title_ru or romaji or english or f"Anime #{shiki_id}"

        release_date_raw = item.get("aired_on") or item.get("released_on")
        release_date_str = str(release_date_raw).strip() if release_date_raw else None
        year = _parse_year(release_date_str, 2024)
        status_raw = str(item.get("status") or "released").lower()
        if status_raw == "ongoing":
            series_status: Literal["RELEASED", "ONGOING", "COMPLETED", "ANNOUNCED"] = "ONGOING"
        elif status_raw == "anons" or is_title_unreleased(release_date=release_date_str, year=year):
            series_status = "ANNOUNCED"
        else:
            series_status = "RELEASED" if is_movie else "COMPLETED"

        air_dow: int | None = None
        if next_episode_at:
            dt = parse_iso_utc(next_episode_at)
            if dt is not None:
                air_dow = dt.isoweekday()

        genres_raw = item.get("genres") or []
        genre_names = [
            str(g.get("russian") or g.get("name") or "")
            for g in genres_raw
            if g.get("russian") or g.get("name")
        ]
        genre_low = " ".join(genre_names).casefold()
        tags: list[tuple[str, str]] = [("ORIGIN", "ASIAN"), ("ERA", "MODERN")]
        if any(w in genre_low for w in ("ужас", "horror")):
            tags.append(("STOP_FLAG", "HORROR_MYSTIC"))
        if any(w in genre_low for w in ("комеди", "comedy")):
            tags.append(("TOPIC", "LIGHT_COMEDY"))
        elif any(w in genre_low for w in ("детектив", "mystery")):
            tags.append(("TOPIC", "DETECTIVE_MYSTERY"))
        else:
            tags.append(("TOPIC", "FAMILY_STORIES"))

        is_donghua = "китай" in genre_low or "donghua" in genre_low
        content_kind: Literal["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"] = (
            "MOVIE" if is_movie else ("DONGHUA" if is_donghua else "ANIME")
        )
        orig_lang = "zh" if is_donghua else "ja"

        img_obj = item.get("image") or {}
        poster_src = self._abs_image_url(img_obj.get("original") or img_obj.get("preview"))
        desc = _clean_bbcode(item.get("description"))
        duration_min = int(item.get("duration") or (100 if is_movie else 24))
        score_raw = item.get("score") or "7.5"
        try:
            rating = round(float(score_raw), 1)
        except Exception:
            rating = 7.5

        if series_status == "ONGOING" and item.get("episodes_aired") is not None:
            total_eps = max(0, int(item.get("episodes_aired") or 0))
        elif series_status == "ANNOUNCED":
            total_eps = 0
        else:
            total_eps = int(item.get("episodes_aired") or item.get("episodes") or 1)
            if total_eps <= 0:
                total_eps = 12 if series_status != "ONGOING" else 1
        title_id = f"ttl_shiki_{shiki_id}"

        anime_audio_tracks = [
            AudioTrackDTO("AniLiberty", "AniLiberty (RUS)", "DUB", "ru"),
            AudioTrackDTO("Субтитры", "Японский + субтитры", "SUB", "ja"),
            AudioTrackDTO("Оригинал (Японский)", "Оригинал (Японский, без субтитров)", "ORIGINAL", "ja"),
        ]

        episodes: list[EpisodeDTO] = []
        if is_movie:
            episodes.append(
                EpisodeDTO(
                    episode_id=f"ep_{title_id}_movie",
                    season_number=0,
                    episode_number=0,
                    title=display_title,
                    subtitle=None,
                    duration_sec=duration_min * 60,
                    external_episode_id=f"shiki:{shiki_id}:0:0",
                    available_audio=list(anime_audio_tracks),
                )
            )
        else:
            capped_eps = min(total_eps, 500)
            for ep_n in range(1, capped_eps + 1):
                episodes.append(
                    EpisodeDTO(
                        episode_id=f"ep_{title_id}_s01_e{ep_n:02d}",
                        season_number=1,
                        episode_number=ep_n,
                        title=f"Серия {ep_n}",
                        subtitle=None,
                        duration_sec=duration_min * 60,
                        external_episode_id=f"shiki:{shiki_id}:1:{ep_n}",
                        available_audio=list(anime_audio_tracks),
                    )
                )

        return MediaTitleDTO(
            title_id=title_id,
            external_id=shiki_id,
            type="MOVIE" if is_movie else "SERIES",
            content_kind=content_kind,
            title=display_title,
            original_title=english or romaji or None,
            romaji_title=romaji or None,
            year=year,
            duration_minutes=duration_min,
            seasons_count=0 if is_movie else 1,
            country_label="Япония" if content_kind == "ANIME" else "Китай",
            genres_label=" • ".join(genre_names[:3]) or ("Аниме" if not is_movie else "Аниме-фильм"),
            rating=rating,
            short_tagline=f"{display_title} · {'Онгоинг' if series_status == 'ONGOING' else year}",
            short_description=desc or f"{display_title} ({year})",
            series_status=series_status,
            air_day_of_week=air_dow,
            next_episode_at=next_episode_at,
            poster_source_url=poster_src,
            backdrop_source_url=poster_src,
            palette_rgb=(42, 48, 86),
            tags=list(dict.fromkeys(tags)),
            episodes=episodes,
            external_ids={
                "shikimori_id": shiki_id,
                "mal_id": int(shiki_id) if shiki_id.isdigit() else None,
            },
            original_language=orig_lang,
            release_date=release_date_str,
            popularity=round(rating * 10.0, 1),
        )

    async def fetch_calendar(
        self,
        limit: int = 12,
        *,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        cal_items = await self._request_json("calendar", config=config)
        if not isinstance(cal_items, list):
            return []
        out: list[MediaTitleDTO] = []
        seen: set[str] = set()
        for entry in cal_items:
            anime = entry.get("anime")
            if not isinstance(anime, dict) or not anime.get("id"):
                continue
            sid = str(anime["id"])
            if sid in seen:
                continue
            seen.add(sid)
            out.append(
                self._dto_from_shikimori(
                    anime, next_episode_at=entry.get("next_episode_at")
                )
            )
            if len(out) >= limit:
                break
        return out

    async def fetch_collections(
        self,
        limit: int = 12,
        *,
        page: int = 1,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        capped = clamp_catalog_limit(limit)
        req_page = max(1, page)
        calendar_items = (
            await self.fetch_calendar(limit=max(1, capped // 2), config=config) if req_page == 1 else []
        )
        seen = {t.external_id for t in calendar_items}

        popular = await self._request_json(
            "animes", {"order": "popularity", "limit": capped, "page": req_page}, config=config
        )
        out = list(calendar_items)
        if isinstance(popular, list):
            for entry in popular:
                if not isinstance(entry, dict) or not entry.get("id"):
                    continue
                sid = str(entry["id"])
                if sid in seen:
                    continue
                seen.add(sid)
                out.append(self._dto_from_shikimori(entry))
                if len(out) >= capped:
                    break
        return out

    async def fetch_catalog(
        self,
        content_kind: str | None = None,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        *,
        page: int = 1,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        kind_up = (content_kind or "ALL").strip().upper()
        if kind_up not in ("ALL", "ANIME", "DONGHUA", "MOVIE"):
            return []
        capped = clamp_catalog_limit(limit)
        cfg = config or {}
        target_year = cfg.get("harvester_year")
        if target_year:
            raw = await self._request_json(
                "animes",
                {
                    "order": "popularity",
                    "season": str(int(target_year)),
                    "limit": capped,
                    "page": max(1, page),
                },
                config=cfg,
            )
            items = [
                self._dto_from_shikimori(entry)
                for entry in (raw if isinstance(raw, list) else [])
                if isinstance(entry, dict) and entry.get("id")
            ]
        else:
            items = await self.fetch_collections(limit=capped, page=max(1, page), config=cfg)
        content_filter = cfg.get("content_filter") if isinstance(cfg.get("content_filter"), dict) else None
        if kind_up != "ALL":
            items = [i for i in items if i.content_kind == kind_up]
        if content_filter is not None:
            items = [
                i
                for i in items
                if should_ingest_title(
                    original_language=i.original_language,
                    title=i.title,
                    description=i.short_description,
                    original_title=i.original_title,
                    content_kind=i.content_kind,
                    country_label=i.country_label,
                    series_status=i.series_status,
                    release_date=i.release_date,
                    year=i.year,
                    content_filter=content_filter,
                    enforce_thresholds=False,
                )
            ]
        return items[:capped]

    async def search_catalog(
        self,
        query: str,
        content_kind: str | None = None,
        *,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        if len(query.strip()) < 2:
            return []
        kind_up = (content_kind or "ALL").strip().upper()
        if kind_up not in ("ALL", "ANIME", "DONGHUA", "MOVIE"):
            return []
        capped = clamp_catalog_limit(limit)
        items = await self.search(query, config=config)
        if kind_up != "ALL":
            items = [i for i in items if i.content_kind == kind_up]
        return items[:capped]

    async def search(
        self,
        query: str,
        *,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        if not query.strip():
            return []
        data = await self._request_json(
            "animes", {"search": query.strip(), "limit": 10}, config=config
        )
        if not isinstance(data, list):
            return []
        return [
            self._dto_from_shikimori(entry)
            for entry in data
            if isinstance(entry, dict) and entry.get("id")
        ]

    async def get_title_details(
        self,
        external_id: str,
        *,
        config: dict[str, Any] | None = None,
    ) -> MediaTitleDTO | None:
        data = await self._request_json(f"animes/{external_id}", config=config)
        if not isinstance(data, dict) or not data.get("id"):
            return None
        return self._dto_from_shikimori(data)

    async def get_episodes(self, external_id: str, season: int) -> list[EpisodeDTO]:
        if season != 1:
            return []
        detail = await self.get_title_details(external_id)
        if detail is None:
            return []
        return detail.episodes

    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        raise StreamNotFoundError("ShikimoriCatalogProvider supplies metadata only")

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        data = await self._request_json("animes", {"limit": 1}, config=config)
        ping_ms = int(round((time.perf_counter() - started) * 1000))
        return {
            "ok": isinstance(data, list),
            "ping_ms": ping_ms,
            "message": f"Shikimori API доступен ({ping_ms} мс)",
        }


async def sync_metadata_catalog(
    db: Database,
    registry: Any,
    image_cache: ImageCacheService | None,
    *,
    catalog: Literal["all", "tmdb", "shikimori"] = "all",
    query: str | None = None,
    limit: int = 10,
    cache_images: bool = False,
) -> dict[str, Any]:
    """Manually or periodically sync TMDB and/or Shikimori catalogs into titles + title_external_ids."""
    now_str = now_iso()
    report: dict[str, Any] = {
        "tmdb_synced": 0,
        "shikimori_synced": 0,
        "errors": [],
    }

    async def _ensure_meta_source(source_id: str, name: str, provider_key: str, kinds: list[str]) -> None:
        await db.execute(
            """
            INSERT OR IGNORE INTO sources (
                source_id, name, provider_key, base_url, content_kinds_json,
                enabled, priority, sync_interval_min, config_json, cookies_status,
                last_sync_at, created_at, updated_at
            ) VALUES (?, ?, ?, NULL, ?, 1, 950, 720, '{}', 'OK', ?, ?, ?)
            """,
            (source_id, name, provider_key, json.dumps(kinds), now_str, now_str, now_str),
        )

    if catalog in ("all", "tmdb"):
        tmdb: TmdbCatalogProvider | None = registry.get("tmdb_catalog")
        if tmdb is not None:
            await _ensure_meta_source(
                "src_tmdb_catalog",
                tmdb.display_name,
                tmdb.provider_key,
                ["MOVIE", "SERIES", "DORAMA", "ANIME"],
            )
            try:
                items = await (tmdb.search(query) if query else tmdb.fetch_collections(limit=limit))
                synced = await upsert_catalog_titles(
                    db,
                    image_cache,
                    items,
                    source_id="src_tmdb_catalog",
                    cache_images=cache_images,
                )
                report["tmdb_synced"] = synced
                await db.execute(
                    "UPDATE sources SET last_sync_at = ?, last_error = NULL, updated_at = ? WHERE source_id = 'src_tmdb_catalog'",
                    (now_iso(), now_iso()),
                )
            except Exception as exc:
                msg = f"TMDB: {exc}"
                report["errors"].append(msg)
                await db.execute(
                    "UPDATE sources SET last_error = ?, updated_at = ? WHERE source_id = 'src_tmdb_catalog'",
                    (str(exc)[:300], now_iso()),
                )

    if catalog in ("all", "shikimori"):
        shiki: ShikimoriCatalogProvider | None = registry.get("shikimori_catalog")
        if shiki is not None:
            await _ensure_meta_source(
                "src_shikimori_catalog",
                shiki.display_name,
                shiki.provider_key,
                ["ANIME", "DONGHUA", "MOVIE"],
            )
            try:
                items = await (shiki.search(query) if query else shiki.fetch_collections(limit=limit))
                synced = await upsert_catalog_titles(
                    db,
                    image_cache,
                    items,
                    source_id="src_shikimori_catalog",
                    cache_images=cache_images,
                )
                report["shikimori_synced"] = synced
                await db.execute(
                    "UPDATE sources SET last_sync_at = ?, last_error = NULL, updated_at = ? WHERE source_id = 'src_shikimori_catalog'",
                    (now_iso(), now_iso()),
                )
            except Exception as exc:
                msg = f"Shikimori: {exc}"
                report["errors"].append(msg)
                await db.execute(
                    "UPDATE sources SET last_error = ?, updated_at = ? WHERE source_id = 'src_shikimori_catalog'",
                    (str(exc)[:300], now_iso()),
                )

    return report
