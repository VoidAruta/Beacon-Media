"""Stage 1 & Stage 2 tests: SQLite PRAGMAs, migration 011, DORAMA classification,
script-aware SearchQuerySet, bidirectional episode mappings, and single-flight lazy hydration.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from app.api.web_v1 import cinema as cinema_mod
from app.core.proxy_router import DIRECT_CONNECT_TIMEOUT_SEC, create_http_client
from app.db.connection import Database, REQUIRED_PRAGMAS
from app.db.migrations import run_migrations
from app.providers.base import EpisodeDTO, MediaTitleDTO
from app.providers.metadata_catalog import TmdbCatalogProvider
from app.providers.stremio_addon import StremioAddonProvider
from app.services.metadata_enricher import (
    _parse_anizip_payload,
    build_search_query_set,
    resolve_absolute_episode,
    resolve_season_episode_from_absolute,
    upsert_episode_mappings,
)
from app.services.stream_models import classify_indexer_script_target


# ---------------------------------------------------------------------------
# Stage 1: ARM64 SQLite PRAGMAs, Migration 011, Proxy 2.5s connect timeout
# ---------------------------------------------------------------------------


def test_arm64_sqlite_pragmas_and_proxy_connect_timeout() -> None:
    joined = " ".join(REQUIRED_PRAGMAS)
    assert "PRAGMA cache_size=-12000;" in joined
    assert "PRAGMA mmap_size=16777216;" in joined
    assert "PRAGMA temp_store=MEMORY;" in joined
    assert "PRAGMA synchronous=NORMAL;" in joined
    assert "PRAGMA busy_timeout=5000;" in joined
    assert "PRAGMA wal_autocheckpoint=1000;" in joined

    assert DIRECT_CONNECT_TIMEOUT_SEC == 2.5
    client = create_http_client()
    try:
        assert client.timeout.connect == 2.5
    finally:
        asyncio.run(client.aclose())


@pytest.mark.asyncio
async def test_migration_011_episode_mappings_and_profile_prefs(tmp_path: Path) -> None:
    db = Database(tmp_path / "stage1.db")
    await db.connect()
    try:
        applied = await run_migrations(db)
        assert 11 in applied

        # Verify profile_title_prefs new columns
        pref_cols = {
            str(r["name"])
            for r in await db.fetchall("PRAGMA table_info(profile_title_prefs)")
        }
        assert {
            "preferred_transport",
            "preferred_source_id",
            "preferred_info_hash",
            "prefer_transcode",
        }.issubset(pref_cols)

        # Verify title_episode_mappings index on (title_id, absolute_episode)
        idx_names = {
            str(r["name"])
            for r in await db.fetchall("PRAGMA index_list(title_episode_mappings)")
        }
        assert "idx_title_episode_mappings_abs" in idx_names

        # Seed minimal source + title to test FK + UNIQUE UPSERT + bidirectional lookup
        await db.execute(
            """
            INSERT INTO sources (
                source_id, name, provider_key, content_kinds_json,
                enabled, priority, sync_interval_min, config_json, cookies_status,
                created_at, updated_at
            ) VALUES ('src_test', 'Test', 'tmdb_catalog', '["ANIME"]', 1, 10, 240, '{}', 'OK', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """
        )
        await db.execute(
            """
            INSERT INTO titles (
                title_id, type, content_kind, title, search_text, year, duration_minutes,
                seasons_count, country_label, genres_label, rating, short_tagline,
                short_description, source_id, external_id, created_at, updated_at
            ) VALUES (
                'ttl_ep_map', 'SERIES', 'ANIME', 'One Piece', 'one piece', 1999, 24,
                20, 'JP', 'Anime', 8.7, 'tag', 'desc', 'src_test', 'tv:37854',
                '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
            )
            """
        )

        # UPSERT mapping twice for same (title_id, season_number, episode_number)
        await upsert_episode_mappings(
            db,
            "ttl_ep_map",
            [
                {"season_number": 2, "episode_number": 1, "absolute_episode": 62, "tvdb_episode_id": 1001},
                {"season_number": 2, "episode_number": 2, "absolute_episode": 63, "tvdb_episode_id": 1002},
            ],
        )
        await upsert_episode_mappings(
            db,
            "ttl_ep_map",
            [
                {"season_number": 2, "episode_number": 1, "absolute_episode": 62, "anidb_episode_id": "ep62"},
            ],
        )

        count_row = await db.fetchone(
            "SELECT COUNT(*) AS cnt FROM title_episode_mappings WHERE title_id = 'ttl_ep_map'"
        )
        assert count_row is not None and int(count_row["cnt"]) == 2
        assert await resolve_absolute_episode(db, "ttl_ep_map", 2, 1) == 62
        assert await resolve_season_episode_from_absolute(db, "ttl_ep_map", 63) == (2, 2)
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Stage 2: DORAMA classification (strictly SERIES), script-aware queries, Ani.zip
# ---------------------------------------------------------------------------


def test_tmdb_and_stremio_dorama_classification_strictly_series_only() -> None:
    tmdb = TmdbCatalogProvider()

    # Asian feature films MUST remain MOVIE
    assert tmdb._classify_tmdb_kind("movie", [{"id": 18}], ["KR"], original_language="ko") == "MOVIE"
    assert tmdb._classify_tmdb_kind("movie", [{"id": 18}], ["JP"], original_language="ja") == "MOVIE"
    assert tmdb._classify_tmdb_kind("movie", [{"id": 18}], ["CN"], original_language="zh") == "MOVIE"
    assert tmdb._classify_tmdb_kind("movie", [{"id": 35}], ["TW"], original_language="zh") == "MOVIE"

    # Asian live-action TV series -> DORAMA (including KR/JP/CN/TW/HK/TH and rom-coms without genre 18)
    assert tmdb._classify_tmdb_kind("tv", [{"id": 18}], ["KR"], original_language="ko") == "DORAMA"
    assert tmdb._classify_tmdb_kind("tv", [{"id": 35}, {"id": 10765}], ["KR"], original_language="ko") == "DORAMA"
    assert tmdb._classify_tmdb_kind("tv", [{"id": 10759}], ["CN"], original_language="zh") == "DORAMA"
    assert tmdb._classify_tmdb_kind("tv", [{"id": 35}], ["TW"], original_language="zh") == "DORAMA"
    assert tmdb._classify_tmdb_kind("tv", [{"id": 9648}], ["JP"], original_language="ja") == "DORAMA"

    # Animation / Reality / Documentary stay ANIME / DONGHUA / SERIES
    assert tmdb._classify_tmdb_kind("tv", [{"id": 16}, {"id": 18}], ["JP"], original_language="ja") == "ANIME"
    assert tmdb._classify_tmdb_kind("tv", [{"id": 16}], ["CN"], original_language="zh") == "DONGHUA"
    assert tmdb._classify_tmdb_kind("tv", [{"id": 10764}], ["KR"], original_language="ko") == "SERIES"
    assert tmdb._classify_tmdb_kind("tv", [{"id": 99}], ["JP"], original_language="ja") == "SERIES"

    # Stremio: Korean movie must stay MOVIE, Korean series -> DORAMA
    assert (
        StremioAddonProvider._classify_stremio_kind(
            {"type": "movie"},
            {"type": "movie", "country": "South Korea", "genres": ["Drama"]},
            "movie",
        )
        == "MOVIE"
    )
    assert (
        StremioAddonProvider._classify_stremio_kind(
            {"type": "series"},
            {"type": "series", "country": "Taiwan", "genres": ["Romance", "Comedy"]},
            "series",
        )
        == "DORAMA"
    )


def test_script_aware_indexer_query_routing() -> None:
    assert classify_indexer_script_target("JacRed", "https://jacred.xyz", "jacred") == "ru"
    assert classify_indexer_script_target("RuTracker (Jackett)", "http://127.0.0.1:9117/api/v2.0/indexers/rutracker", "torznab") == "ru"
    assert classify_indexer_script_target("Nyaa RSS", "https://nyaa.si", "torrent_rss") == "international"
    assert classify_indexer_script_target("AnimeTosho", "https://feed.animetosho.org/api", "torznab") == "international"

    # Purely Russian title (no English/Romaji alias): JacRed/RU gets Cyrillic, Nyaa/international skips (returns '')
    qs_ru_only = build_search_query_set(
        {
            "title": "Слово пацана",
            "original_title": "Слово пацана",
            "year": 2023,
            "type": "SERIES",
            "content_kind": "SERIES",
        }
    )
    assert qs_ru_only.jacred_queries() == ("Слово пацана", None)
    assert qs_ru_only.torznab_query(target="ru") == "Слово пацана"
    assert qs_ru_only.torznab_query(target="international") == ""
    assert qs_ru_only.rss_query(target="international") == ""

    # Purely CJK title with no RU/EN alias: NEVER leaks Hangul/Kanji into any tracker query
    qs_cjk_only = build_search_query_set(
        {
            "title": "오징어 게임",
            "original_title": "오징어 게임",
            "year": 2021,
            "type": "SERIES",
            "content_kind": "DORAMA",
        }
    )
    assert qs_cjk_only.jacred_queries() == ("", None)
    assert qs_cjk_only.torznab_query(target="international") == ""
    assert qs_cjk_only.rss_query(target="international") == ""

    # Anime with RU + EN + Romaji: RU tracker gets RU+EN, Nyaa gets Romaji
    qs_anime = build_search_query_set(
        {
            "title": "Магическая битва",
            "original_title": "呪術廻戦",
            "romaji_title": "Jujutsu Kaisen",
            "year": 2020,
            "type": "SERIES",
            "content_kind": "ANIME",
        },
        en_title_override="Jujutsu Kaisen",
    )
    assert qs_anime.jacred_queries() == ("Магическая битва", "Jujutsu Kaisen")
    assert qs_anime.rss_query(target="international") == "Jujutsu Kaisen"


def test_parse_anizip_extracts_episode_mappings() -> None:
    payload = {
        "titles": {"en": "Frieren", "x-jat": "Sousou no Frieren"},
        "mappings": {"imdb_id": "tt22248376", "themoviedb_id": 209867, "mal_id": 52991},
        "episodes": {
            "1": {
                "seasonNumber": 1,
                "episodeNumber": 1,
                "absoluteEpisodeNumber": 1,
                "anidbEid": 270001,
                "tvdbId": 990001,
                "airDate": "2023-09-29",
            },
            "29": {
                "seasonNumber": 2,
                "episodeNumber": 1,
                "absoluteEpisodeNumber": 29,
                "tvdbId": 990029,
            },
        },
    }
    parsed = _parse_anizip_payload(payload)
    maps = parsed.get("episode_mappings") or []
    assert len(maps) == 2
    by_se = {(m["season_number"], m["episode_number"]): m for m in maps}
    assert by_se[(2, 1)]["absolute_episode"] == 29
    assert by_se[(1, 1)]["tvdb_episode_id"] == 990001


# ---------------------------------------------------------------------------
# Stage 2: Single-flight lazy hydration (dedup + <=2.5s timeout + partial skip)
# ---------------------------------------------------------------------------


def test_has_partial_card_metadata() -> None:
    assert cinema_mod._has_partial_card_metadata(
        {"poster_url": "https://img/p.jpg", "poster_source_url": None, "type": "SERIES", "episodes_count": 12, "short_description": ""}
    ) is True
    assert cinema_mod._has_partial_card_metadata(
        {"poster_url": "https://img/p.jpg", "poster_source_url": None, "type": "SERIES", "episodes_count": 0, "short_description": "desc"}
    ) is False
    assert cinema_mod._has_partial_card_metadata(
        {"poster_url": None, "poster_source_url": None, "type": "MOVIE", "episodes_count": 1, "short_description": "desc"}
    ) is False


@pytest.mark.asyncio
async def test_singleflight_hydration_deduplicates_and_enforces_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cinema_mod._HYDRATION_IN_FLIGHT.clear()
    cinema_mod._HYDRATION_COOLDOWN.clear()

    calls = 0

    async def _fake_run_hydration(*args: Any, **kwargs: Any) -> bool:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.15)
        return True

    monkeypatch.setattr(cinema_mod, "_run_title_hydration", _fake_run_hydration)

    title_row = {
        "title_id": "ttl_sf_1",
        "source_id": "src_tmdb",
        "provider_key": "tmdb_catalog",
        "external_id": "tv:100",
    }
    # 3 concurrent calls must trigger only ONE upstream hydration task
    r1, r2, r3 = await asyncio.gather(
        cinema_mod._hydrate_title_singleflight(None, None, title_row, block_timeout=2.0),
        cinema_mod._hydrate_title_singleflight(None, None, title_row, block_timeout=2.0),
        cinema_mod._hydrate_title_singleflight(None, None, title_row, block_timeout=2.0),
    )
    assert calls == 1
    assert (r1, r2, r3) == (True, True, True)

    # Timeout test: slow upstream must not block caller past block_timeout
    cinema_mod._HYDRATION_IN_FLIGHT.clear()
    cinema_mod._HYDRATION_COOLDOWN.clear()

    async def _slow_hydration(*args: Any, **kwargs: Any) -> bool:
        await asyncio.sleep(1.5)
        return True

    monkeypatch.setattr(cinema_mod, "_run_title_hydration", _slow_hydration)
    started = time.monotonic()
    res_timeout = await cinema_mod._hydrate_title_singleflight(
        None, None, {**title_row, "title_id": "ttl_sf_slow"}, block_timeout=0.1
    )
    elapsed = time.monotonic() - started
    assert res_timeout is False
    assert elapsed < 0.4
    # Cancel lingering background task cleanly
    bg = cinema_mod._HYDRATION_IN_FLIGHT.pop("ttl_sf_slow", None)
    if bg is not None and not bg.done():
        bg.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bg
