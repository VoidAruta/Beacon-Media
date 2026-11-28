"""Stage 2 tests: 5 universal source drivers, Entity Resolution / TitleDeduplicator,
and Sources JSON Export/Import with secret masking.
"""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.api.web_v1.curator import (
    MASKED_SECRET_SENTINEL,
    _mask_source_config_secrets,
    _preserve_masked_secrets,
)
from app.providers.anilist_provider import AniListCatalogProvider
from app.providers.base import (
    MediaTitleDTO,
    PlaybackContextDTO,
    ProviderError,
    TitleExternalIdsDTO,
)
from app.providers.custom_http_provider import (
    CustomHttpProvider,
    extract_json_path,
    extract_xml_items,
    render_url_template,
)
from app.providers.kinopoisk_provider import KinopoiskCatalogProvider
from app.providers.metadata_catalog import get_title_external_ids, upsert_catalog_titles
from app.providers.playlist_provider import (
    PlaylistProvider,
    build_titles_from_m3u,
    parse_m3u_entries,
)
from app.providers.tvmaze_provider import TVmazeCatalogProvider
from app.services.deduplicator import TitleDeduplicator, normalize_dedup_title

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# 1. AniList + Ani.zip (GraphQL + cross-IDs + episode titles + relations)
# ---------------------------------------------------------------------------


async def test_anilist_graphql_and_anizip_cross_id_mapping():
    def _handler(request: httpx.Request) -> httpx.Response:
        if "graphql.anilist.co" in str(request.url):
            payload = json.loads(request.content.decode("utf-8"))
            query = payload.get("query", "")
            if "Media(id:" in query:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "Media": {
                                "id": 154587,
                                "idMal": 52991,
                                "format": "TV",
                                "status": "FINISHED",
                                "episodes": 28,
                                "duration": 24,
                                "seasonYear": 2023,
                                "startDate": {"year": 2023, "month": 9, "day": 29},
                                "countryOfOrigin": "JP",
                                "averageScore": 91,
                                "popularity": 250000,
                                "genres": ["Adventure", "Drama", "Fantasy"],
                                "description": "<i>Elf mage</i> journey.",
                                "title": {
                                    "romaji": "Sousou no Frieren",
                                    "english": "Frieren: Beyond Journey's End",
                                    "native": "葬送のフリーレン",
                                },
                                "coverImage": {"extraLarge": "https://img.anilist.co/frieren.jpg"},
                                "bannerImage": "https://img.anilist.co/frieren_banner.jpg",
                                "relations": {
                                    "edges": [
                                        {
                                            "relationType": "SEQUEL",
                                            "node": {
                                                "id": 182255,
                                                "idMal": 59978,
                                                "type": "ANIME",
                                                "format": "TV",
                                                "seasonYear": 2026,
                                                "title": {"romaji": "Sousou no Frieren 2nd Season"},
                                            },
                                        }
                                    ]
                                },
                            }
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "Page": {
                            "media": [
                                {
                                    "id": 154587,
                                    "idMal": 52991,
                                    "format": "TV",
                                    "status": "FINISHED",
                                    "episodes": 28,
                                    "duration": 24,
                                    "seasonYear": 2023,
                                    "startDate": {"year": 2023, "month": 9, "day": 29},
                                    "countryOfOrigin": "JP",
                                    "averageScore": 91,
                                    "popularity": 250000,
                                    "genres": ["Adventure", "Fantasy"],
                                    "description": "Elf mage journey.",
                                    "title": {
                                        "romaji": "Sousou no Frieren",
                                        "english": "Frieren: Beyond Journey's End",
                                        "native": "葬送のフリーレン",
                                    },
                                    "coverImage": {"large": "https://img.anilist.co/frieren.jpg"},
                                }
                            ]
                        }
                    }
                },
            )
        if "api.ani.zip/mappings" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "mappings": {
                        "anilist_id": 154587,
                        "mal_id": 52991,
                        "imdb_id": "tt22248376",
                        "themoviedb_id": 209867,
                        "thetvdb_id": 424536,
                    },
                    "episodes": {
                        "1": {
                            "episodeNumber": 1,
                            "title": {"en": "The Journey's End", "ja": "冒険の終わり"},
                            "airdate": "2023-09-29",
                            "length": 24,
                        },
                        "2": {
                            "episodeNumber": 2,
                            "title": {"en": "It Didn't Have to Be Magic..."},
                            "airdate": "2023-09-29",
                            "length": 24,
                        },
                    },
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as hc:
        prov = AniListCatalogProvider(http_client=hc)
        items = await prov.search_catalog("Frieren", kind="ANIME", limit=5)
        assert len(items) == 1
        assert items[0].external_ids["anilist_id"] == 154587
        assert items[0].external_ids["mal_id"] == 52991

        detail = await prov.get_title_details("154587")
        assert detail is not None
        assert detail.external_ids["imdb_id"] == "tt22248376"
        assert detail.external_ids["tmdb_id"] == 209867
        assert detail.external_ids["thetvdb_id"] == 424536
        assert len(detail.episodes) == 2
        assert detail.episodes[0].title == "The Journey's End"
        assert "182255" in str(detail.external_ids.get("relations", ""))


# ---------------------------------------------------------------------------
# 2. TVmaze (free REST series catalog, schedule & IMDb ID)
# ---------------------------------------------------------------------------


async def test_tvmaze_search_details_and_schedule():
    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/search/shows" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "score": 0.95,
                        "show": {
                            "id": 169,
                            "name": "Breaking Bad",
                            "language": "English",
                            "genres": ["Drama", "Crime", "Thriller"],
                            "status": "Ended",
                            "runtime": 60,
                            "premiered": "2008-01-20",
                            "rating": {"average": 9.2},
                            "network": {"country": {"name": "United States", "code": "US"}},
                            "externals": {"imdb": "tt0903747", "thetvdb": 81189},
                            "image": {"original": "https://static.tvmaze.com/bb.jpg"},
                            "summary": "<p>Chemistry teacher.</p>",
                        },
                    }
                ],
            )
        if "/shows/169" in url:
            return httpx.Response(
                200,
                json={
                    "id": 169,
                    "name": "Breaking Bad",
                    "language": "English",
                    "genres": ["Drama", "Crime"],
                    "status": "Ended",
                    "runtime": 60,
                    "premiered": "2008-01-20",
                    "rating": {"average": 9.2},
                    "externals": {"imdb": "tt0903747", "thetvdb": 81189},
                    "_embedded": {
                        "episodes": [
                            {
                                "id": 12192,
                                "season": 1,
                                "number": 1,
                                "name": "Pilot",
                                "airdate": "2008-01-20",
                                "runtime": 58,
                            }
                        ]
                    },
                },
            )
        if "/schedule" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 999,
                        "name": "New Ep",
                        "season": 2,
                        "number": 5,
                        "airdate": "2026-11-28",
                        "show": {"id": 169, "name": "Breaking Bad", "externals": {"imdb": "tt0903747"}},
                    }
                ],
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as hc:
        prov = TVmazeCatalogProvider(http_client=hc)
        results = await prov.search_catalog("Breaking Bad", limit=5)
        assert len(results) == 1
        assert results[0].external_ids["imdb_id"] == "tt0903747"
        assert results[0].external_ids["tvmaze_id"] == 169

        detail = await prov.get_title_details("169")
        assert detail is not None
        assert len(detail.episodes) == 1
        assert detail.episodes[0].title == "Pilot"
        assert detail.episodes[0].air_date == "2008-01-20"

        sched = await prov.fetch_schedule(country="US", date="2026-11-28")
        assert len(sched) == 1
        assert sched[0]["imdb_id"] == "tt0903747"


# ---------------------------------------------------------------------------
# 3. Kinopoisk Unofficial API (X-API-KEY + 500/day quota guard)
# ---------------------------------------------------------------------------


async def test_kinopoisk_api_header_and_daily_quota_guard():
    seen_headers: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("X-API-KEY", ""))
        url = str(request.url)
        if "/v2.1/films/search-by-keyword" in url:
            return httpx.Response(
                200,
                json={
                    "films": [
                        {
                            "filmId": 447301,
                            "nameRu": "Начало",
                            "nameEn": "Inception",
                            "type": "FILM",
                            "year": "2010",
                            "rating": "8.7",
                            "countries": [{"country": "США"}],
                            "genres": [{"genre": "фантастика"}],
                            "posterUrl": "https://kp.example/447301.jpg",
                        }
                    ]
                },
            )
        if "/v2.2/films/447301" in url:
            return httpx.Response(
                200,
                json={
                    "kinopoiskId": 447301,
                    "imdbId": "tt1375666",
                    "nameRu": "Начало",
                    "nameOriginal": "Inception",
                    "type": "FILM",
                    "year": 2010,
                    "filmLength": 148,
                    "ratingKinopoisk": 8.7,
                    "description": "Кобб — талантливый вор.",
                    "countries": [{"country": "США"}],
                    "genres": [{"genre": "фантастика"}],
                    "posterUrl": "https://kp.example/447301.jpg",
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as hc:
        prov = KinopoiskCatalogProvider(http_client=hc, daily_limit=2)
        cfg = {"api_key": "kp-secret-test-key"}
        items = await prov.search_catalog("Начало", config=cfg)
        assert len(items) == 1
        assert items[0].title == "Начало"
        assert items[0].external_ids["kp_id"] == 447301
        assert seen_headers[0] == "kp-secret-test-key"

        detail = await prov.get_title_details("447301", config=cfg)
        assert detail is not None
        assert detail.external_ids["imdb_id"] == "tt1375666"
        assert prov.get_quota_status()["remaining"] == 0

        # 3rd request must be blocked by daily quota guard without hitting network
        with pytest.raises(ProviderError, match="суточный лимит"):
            await prov.search_catalog("Дюна", config=cfg)
        assert len(seen_headers) == 2


# ---------------------------------------------------------------------------
# 4. M3U8 & Xtream Codes Playlist Provider
# ---------------------------------------------------------------------------


async def test_playlist_m3u_parsing_and_stream_resolve():
    sample_m3u = """#EXTM3U
#EXTINF:-1 tvg-logo="https://cdn.example.com/p1.jpg" group-title="Movies",Inception (2010)
https://cdn.example.com/movies/inception.mp4
#EXTINF:-1 tvg-logo="https://cdn.example.com/s1.jpg" group-title="Series",Arcane S01E01
https://cdn.example.com/series/arcane_s01e01.m3u8
#EXTINF:-1 tvg-logo="https://cdn.example.com/s1.jpg" group-title="Series",Arcane S01E02
https://cdn.example.com/series/arcane_s01e02.m3u8
#EXTINF:-1 tvg-id="ch1" group-title="TV Channels",News 24 Live
https://cdn.example.com/live/news24.m3u8
"""
    entries = parse_m3u_entries(sample_m3u)
    assert len(entries) == 4
    titles, live_channels = build_titles_from_m3u(sample_m3u)
    assert len(titles) == 2
    assert len(live_channels) == 1

    series_dto = next(t for t in titles if t.type == "SERIES")
    assert series_dto.title == "Arcane"
    assert len(series_dto.episodes) == 2

    prov = PlaylistProvider()
    ctx = PlaybackContextDTO(
        title_id=series_dto.title_id,
        episode_id=series_dto.episodes[1].episode_id,
        title="Arcane",
        content_type="SERIES",
        content_kind="SERIES",
        season_number=1,
        episode_number=2,
        source_config={"mode": "m3u", "m3u_text": sample_m3u},
    )
    resolved = await prov.resolve_stream(ctx)
    assert resolved.stream_url == "https://cdn.example.com/series/arcane_s01e02.m3u8"
    assert resolved.format == "HLS"


async def test_playlist_xtream_codes_catalog_and_stream():
    def _handler(request: httpx.Request) -> httpx.Response:
        action = request.url.params.get("action")
        if action == "get_vod_streams":
            return httpx.Response(
                200,
                json=[
                    {
                        "stream_id": 701,
                        "name": "Interstellar (2014)",
                        "stream_icon": "https://xtream.example.com/interstellar.jpg",
                        "container_extension": "mp4",
                        "rating_5based": 4.5,
                    }
                ],
            )
        if action == "get_series":
            return httpx.Response(
                200,
                json=[
                    {
                        "series_id": 88,
                        "name": "Severance",
                        "cover": "https://xtream.example.com/sev.jpg",
                        "releaseDate": "2022-02-18",
                        "rating": "8.7",
                    }
                ],
            )
        if action == "get_series_info":
            return httpx.Response(
                200,
                json={
                    "episodes": {
                        "1": [
                            {
                                "id": "5501",
                                "episode_num": 1,
                                "title": "Good News About Hell",
                                "container_extension": "mkv",
                            }
                        ]
                    }
                },
            )
        return httpx.Response(200, json={"user_info": {"auth": 1, "status": "Active"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as hc:
        prov = PlaylistProvider(http_client=hc)
        cfg = {
            "mode": "xtream",
            "xtream_url": "https://xtream.example.com",
            "xtream_username": "demo",
            "xtream_password": "secret",
        }
        vod = await prov.fetch_catalog(kind="MOVIE", limit=10, config=cfg)
        assert len(vod) == 1
        assert vod[0].title == "Interstellar"
        assert vod[0].year == 2014

        ctx = PlaybackContextDTO(
            title_id=vod[0].title_id,
            episode_id=vod[0].episodes[0].episode_id,
            title="Interstellar",
            content_type="MOVIE",
            content_kind="MOVIE",
            source_config=cfg,
        )
        stream = await prov.resolve_stream(ctx)
        assert stream.stream_url == "https://xtream.example.com/movie/demo/secret/701.mp4"


# ---------------------------------------------------------------------------
# 5. Generic No-Code HTTP JSON / RSS Driver (templates, paths, XXE block, fallback)
# ---------------------------------------------------------------------------


async def test_custom_http_json_rss_templates_xxe_and_fallback():
    rendered = render_url_template(
        "https://api.example.com/search?q={query}&imdb={imdb_id}&y={year}",
        {"query": "Dune Part Two", "imdb_id": "tt15239678", "year": 2024},
    )
    assert rendered == "https://api.example.com/search?q=Dune%20Part%20Two&imdb=tt15239678&y=2024"

    assert extract_json_path({"data": {"items": [{"title": "Dune"}]}}, "$.data.items[0].title") == "Dune"

    # XXE / DTD must be rejected
    with pytest.raises(ProviderError, match="DOCTYPE"):
        extract_xml_items('<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss/>')

    calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "primary.example.com" in url:
            return httpx.Response(503)
        if "mirror.example.com" in url:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "results": [
                            {
                                "id": "m1",
                                "name": "Dune: Part Two",
                                "year": 2024,
                                "imdb": "tt15239678",
                                "poster": "https://mirror.example.com/dune.jpg",
                                "video": "https://mirror.example.com/dune.m3u8",
                            }
                        ]
                    }
                },
            )
        if "rss.example.com" in url:
            return httpx.Response(
                200,
                text=(
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    "<rss><channel><item>"
                    "<title>Solaris (1972)</title>"
                    "<link>https://rss.example.com/solaris.mp4</link>"
                    '<enclosure url="https://rss.example.com/solaris.mp4" type="video/mp4"/>'
                    "</item></channel></rss>"
                ),
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as hc:
        prov = CustomHttpProvider(http_client=hc)
        json_cfg = {
            "format": "json",
            "search_url_template": "https://primary.example.com/search?q={query}",
            "fallback_urls": ["https://mirror.example.com"],
            "items_path": "data.results",
            "field_map": {
                "id": "id",
                "title": "name",
                "year": "year",
                "imdb_id": "imdb",
                "poster": "poster",
                "stream_url": "video",
            },
        }
        items = await prov.search_catalog("Dune", config=json_cfg)
        assert len(items) == 1
        assert items[0].title == "Dune: Part Two"
        assert items[0].external_ids["imdb_id"] == "tt15239678"
        assert any("primary.example.com" in u for u in calls)
        assert any("mirror.example.com" in u for u in calls)

        rss_cfg = {
            "format": "rss",
            "catalog_url_template": "https://rss.example.com/feed.xml",
            "items_path": "channel/item",
            "field_map": {"title": "title", "stream_url": "enclosure@url"},
        }
        rss_items = await prov.fetch_catalog(config=rss_cfg)
        assert len(rss_items) == 1
        assert rss_items[0].title == "Solaris (1972)"
        assert rss_items[0].year == 1972


# ---------------------------------------------------------------------------
# 6. TitleDeduplicator (Priority Upsert + Batch Merge Endpoint preserving progress)
# ---------------------------------------------------------------------------


async def test_deduplicator_priority_upsert_and_batch_merge_preserves_progress(
    app_instance,
    client: httpx.AsyncClient,
):
    assert normalize_dedup_title("Ёжик в тумане!") == "ежиквтумане"
    db = app_instance.state.db

    # Create two metadata sources with distinct catalog_priority (TMDB=10, Kinopoisk=30)
    r_tmdb = await client.post(
        "/api/web/v1/sources",
        json={
            "provider_key": "tmdb_catalog",
            "name": "TMDB Primary",
            "catalog_priority": 10,
            "stream_priority": 999,
        },
    )
    assert r_tmdb.status_code == 200, r_tmdb.text
    tmdb_sid = r_tmdb.json()["source_id"]

    r_kp = await client.post(
        "/api/web/v1/sources",
        json={
            "provider_key": "kinopoisk_catalog",
            "name": "KP Secondary",
            "catalog_priority": 30,
            "stream_priority": 999,
            "config": {"api_key": "kp-key-123"},
        },
    )
    assert r_kp.status_code == 200, r_kp.text
    kp_sid = r_kp.json()["source_id"]

    # Upsert movie from TMDB (higher priority)
    dto_tmdb = MediaTitleDTO(
        title_id="t_dedup_tmdb_inc",
        external_id="movie:27205",
        type="MOVIE",
        content_kind="MOVIE",
        title="Начало",
        original_title="Inception",
        year=2010,
        duration_minutes=148,
        seasons_count=0,
        country_label="США",
        genres_label="Фантастика",
        rating=8.4,
        short_tagline="",
        short_description="",
        external_ids={"tmdb_id": 27205, "tmdb_media_type": "movie", "imdb_id": "tt1375666"},
    )
    await upsert_catalog_titles(db, None, [dto_tmdb], source_id=tmdb_sid, cache_images=False)

    # Upsert same movie from Kinopoisk (lower priority): must NOT create a duplicate card,
    # must merge kp_id and fill missing description while preserving primary title/source
    dto_kp = MediaTitleDTO(
        title_id="t_dedup_kp_inc",
        external_id="kp:447301",
        type="MOVIE",
        content_kind="MOVIE",
        title="Начало (KP)",
        original_title="Inception",
        year=2010,
        duration_minutes=148,
        seasons_count=0,
        country_label="США",
        genres_label="Фантастика, Триллер",
        rating=8.7,
        short_tagline="Сон внутри сна",
        short_description="Кобб проникает в подсознание через сны.",
        external_ids={"kp_id": 447301, "imdb_id": "tt1375666"},
    )
    await upsert_catalog_titles(db, None, [dto_kp], source_id=kp_sid, cache_images=False)

    rows = await db.fetchall(
        "SELECT title_id, title, short_description FROM titles WHERE title_id IN (?, ?)",
        ("t_dedup_tmdb_inc", "t_dedup_kp_inc"),
    )
    assert len(rows) == 1
    assert rows[0]["title_id"] == "t_dedup_tmdb_inc"
    assert rows[0]["title"] == "Начало"
    assert "Кобб" in rows[0]["short_description"]

    ext = await get_title_external_ids(db, "t_dedup_tmdb_inc")
    assert ext is not None
    assert ext.tmdb_id == 27205
    assert ext.kp_id == 447301
    assert ext.imdb_id == "tt1375666"

    # Now manually insert a legacy duplicate card + episode + watch_progress to test batch merge
    await db.execute(
        """
        INSERT INTO titles (
            title_id, source_id, external_id, type, content_kind, title, original_title,
            search_text, year, duration_minutes, seasons_count, country_label, genres_label,
            rating, short_tagline, short_description, series_status, created_at, updated_at
        ) VALUES (
            't_legacy_dup_inc', ?, 'legacy:99', 'MOVIE', 'MOVIE', 'Начало', 'Inception',
            'начало inception', 2010, 148, 0, 'США', 'Фантастика', 8.5, '', 'Legacy desc',
            'RELEASED', '2025-01-01T00:00:00Z', '2025-01-01T00:00:00Z'
        )
        """,
        (kp_sid,),
    )
    await db.execute(
        """
        INSERT INTO episodes (
            episode_id, title_id, season_number, episode_number, title, duration_sec,
            external_episode_id, available_audio_json, created_at, updated_at
        ) VALUES (
            'ep_legacy_inc_1', 't_legacy_dup_inc', 1, 2, 'Bonus Feature', 600,
            'ext_legacy_1', '[]', '2025-01-01T00:00:00Z', '2025-01-01T00:00:00Z'
        )
        """
    )
    await db.execute(
        """
        INSERT INTO watch_progress (
            profile_id, title_id, episode_id, season_number, episode_number,
            position_sec, duration_sec, is_completed, is_rewatch, source,
            updated_at, server_received_at
        ) VALUES (
            'prof_grandma_01', 't_legacy_dup_inc', 'ep_legacy_inc_1', 1, 2,
            320, 600, 0, 0, 'WEB_CLIENT', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
        )
        """
    )

    # Dry run detects duplicate without deleting
    r_dry = await client.post("/api/web/v1/catalog/deduplicate", json={"dry_run": True})
    assert r_dry.status_code == 200, r_dry.text
    dry_data = r_dry.json()
    assert dry_data["dry_run"] is True
    assert dry_data["merged_titles"] >= 1

    # Real run merges duplicate and preserves episode + watch_progress on canonical title
    r_merge = await client.post("/api/web/v1/catalog/deduplicate", json={"dry_run": False})
    assert r_merge.status_code == 200, r_merge.text
    merge_data = r_merge.json()
    assert merge_data["merged_titles"] >= 1

    dup_check = await db.fetchone("SELECT 1 FROM titles WHERE title_id = 't_legacy_dup_inc'")
    assert dup_check is None

    prog_row = await db.fetchone(
        "SELECT title_id, position_sec FROM watch_progress WHERE profile_id = 'prof_grandma_01' AND episode_id = 'ep_legacy_inc_1'"
    )
    assert prog_row is not None
    assert prog_row["title_id"] == "t_dedup_tmdb_inc"
    assert int(prog_row["position_sec"]) == 320


# ---------------------------------------------------------------------------
# 7. Sources JSON Export / Import & Secret Masking
# ---------------------------------------------------------------------------


async def test_sources_export_import_masks_and_preserves_secrets(
    app_instance,
    client: httpx.AsyncClient,
):
    masked = _mask_source_config_secrets(
        {
            "api_key": "super-secret-kp",
            "headers": {"Authorization": "Bearer abc123", "Accept": "application/json"},
            "items_path": "data.items",
        }
    )
    assert masked["api_key"] == MASKED_SECRET_SENTINEL
    assert masked["headers"]["Authorization"] == MASKED_SECRET_SENTINEL
    assert masked["headers"]["Accept"] == "application/json"

    restored = _preserve_masked_secrets(
        masked,
        {
            "api_key": "super-secret-kp",
            "headers": {"Authorization": "Bearer abc123", "Accept": "application/json"},
        },
    )
    assert restored["api_key"] == "super-secret-kp"
    assert restored["headers"]["Authorization"] == "Bearer abc123"

    # Create Kinopoisk + Custom HTTP source with secrets via API
    r_kp = await client.post(
        "/api/web/v1/sources",
        json={
            "provider_key": "kinopoisk_catalog",
            "name": "KP Export Test",
            "roles": ["metadata", "catalog"],
            "config": {"api_key": "kp-real-secret-999"},
        },
    )
    assert r_kp.status_code == 200, r_kp.text
    kp_src = r_kp.json()
    assert kp_src["config"]["api_key"] == MASKED_SECRET_SENTINEL
    assert kp_src["roles"] == ["metadata", "catalog"]

    # Export JSON must NOT contain plaintext secret or seed_demo
    r_exp = await client.get("/api/web/v1/sources/export")
    assert r_exp.status_code == 200, r_exp.text
    bundle = r_exp.json()
    assert bundle["secrets_masked"] is True
    assert "kp-real-secret-999" not in json.dumps(bundle)
    assert all(s["provider_key"] != "seed_demo" for s in bundle["sources"])

    # Import back the exported bundle + a new AniList source + an invalid URL entry
    import_payload = list(bundle["sources"]) + [
        {
            "name": "AniList Imported",
            "provider_key": "anilist_catalog",
            "base_url": "https://graphql.anilist.co",
            "roles": ["metadata", "catalog", "schedule"],
            "priority": 18,
            "config": {},
        },
        {
            "name": "Bad Scheme Source",
            "provider_key": "custom_http",
            "base_url": "javascript:alert(1)",
            "config": {},
        },
    ]
    r_imp = await client.post(
        "/api/web/v1/sources/import",
        json={"sources": import_payload, "mode": "merge"},
    )
    assert r_imp.status_code == 200, r_imp.text
    imp_res = r_imp.json()
    assert imp_res["created"] >= 1
    assert imp_res["updated"] >= 1
    assert len(imp_res["errors"]) == 1

    # Verify original secret in SQLite was preserved (not overwritten with ***MASKED***)
    db = app_instance.state.db
    row = await db.fetchone(
        "SELECT config_json FROM sources WHERE source_id = ?",
        (kp_src["source_id"],),
    )
    assert row is not None
    stored_cfg = json.loads(str(row["config_json"]))
    assert stored_cfg["api_key"] == "kp-real-secret-999"
