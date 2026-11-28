"""Comprehensive tests for seed_demo cleanup, real provider catalog sync, and live search."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx
from app.core.beacon_bridge import beacon_bridge
from app.core.config import Settings
from app.main import create_app
from tests.conftest import register_tv_device

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_cfg(tmp_path: Path, *, seed_demo: bool = False) -> Settings:
    data_dir = tmp_path / "data"
    tmp_dir = tmp_path / "tmp"
    data_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        base_dir=PROJECT_ROOT,
        data_dir=data_dir,
        tmp_dir=tmp_dir,
        seed_demo_on_startup=seed_demo,
        live_search_timeout_sec=3.0,
        catalog_sync_batch_limit=25,
        shikimori_min_interval_sec=0.0,
        harvester_enabled=False,
    )


def _db_path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "beacon_media.db"


async def test_seed_demo_cleanup_when_disabled(tmp_path: Path) -> None:
    """When seed_demo_on_startup=False, legacy src_seed_demo rows are purged and source disabled."""
    # 1. Seed a database first (simulating legacy pre-existing DB with src_seed_demo rows).
    seeded_app = create_app(_make_cfg(tmp_path, seed_demo=True))
    async with seeded_app.router.lifespan_context(seeded_app):
        with sqlite3.connect(_db_path(tmp_path)) as conn:
            demo_titles = conn.execute(
                "SELECT COUNT(*) FROM titles WHERE source_id = 'src_seed_demo'"
            ).fetchone()[0]
            demo_eps = conn.execute(
                "SELECT COUNT(*) FROM episodes WHERE title_id IN "
                "(SELECT title_id FROM titles WHERE source_id = 'src_seed_demo')"
            ).fetchone()[0]
            assert demo_titles > 0
            assert demo_eps > 0

    # 2. Restart with production default (seed_demo_on_startup=False).
    prod_app = create_app(_make_cfg(tmp_path, seed_demo=False))
    async with prod_app.router.lifespan_context(prod_app):
        with sqlite3.connect(_db_path(tmp_path)) as conn:
            conn.row_factory = sqlite3.Row
            demo_titles_after = conn.execute(
                "SELECT COUNT(*) FROM titles WHERE source_id = 'src_seed_demo'"
            ).fetchone()[0]
            demo_eps_after = conn.execute(
                "SELECT COUNT(*) FROM episodes WHERE title_id LIKE 'seed_%'"
            ).fetchone()[0]
            seed_source = conn.execute(
                "SELECT enabled FROM sources WHERE source_id = 'src_seed_demo'"
            ).fetchone()
            assert demo_titles_after == 0
            assert demo_eps_after == 0
            assert seed_source is not None
            assert int(seed_source["enabled"]) == 0

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=prod_app), base_url="http://test"
        ) as client:
            home_resp = await client.get("/api/web/v1/cinema/home")
            assert home_resp.status_code == 200
            home_data = home_resp.json()
            assert home_data.get("spotlight") is None
            for sec in home_data.get("sections", []):
                for item in sec.get("items", []):
                    assert item.get("source_id") != "src_seed_demo"


async def test_online_extractors_aniliberty_sync_populates_anime_and_intro(tmp_path: Path) -> None:
    """POST /sources/src_online_extractors/sync fetches AniLiberty catalog and episode intro marks."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/anime/releases/latest"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 9001,
                        "alias": "frieren-beyond",
                        "name": {
                            "main": "Провожающая в последний путь Фрирен",
                            "english": "Frieren: Beyond Journey's End",
                            "alternative": "Sousou no Frieren",
                        },
                        "type": {"value": "TV", "description": "ТВ"},
                        "year": 2023,
                        "poster": {"src": "http://127.0.0.1/frieren.jpg"},
                        "description": "Путешествие эльфийки Фрирен.",
                        "rating": {"average": 9.2},
                        "publish_day": {"value": 5},
                    }
                ],
            )
        if path.endswith("/anime/releases/frieren-beyond"):
            return httpx.Response(
                200,
                json={
                    "id": 9001,
                    "alias": "frieren-beyond",
                    "name": {
                        "main": "Провожающая в последний путь Фрирен",
                        "english": "Frieren: Beyond Journey's End",
                    },
                    "type": {"value": "TV"},
                    "year": 2023,
                    "publish_day": {"value": 5},
                    "episodes": [
                        {
                            "id": "ep_frieren_1",
                            "ordinal": 1,
                            "name": "Конец приключения",
                            "duration": 1440,
                            "opening": {"start": 85, "stop": 175},
                            "ending": {"start": 1320, "stop": 1410},
                            "hls_720": "https://cdn.example.invalid/frieren_1_720.m3u8",
                            "hls_1080": "https://cdn.example.invalid/frieren_1_1080.m3u8",
                        }
                    ],
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        app = create_app(_make_cfg(tmp_path, seed_demo=False), http_client=mock_http)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                sync_resp = await client.post(
                    "/api/web/v1/sources/src_online_extractors/sync",
                    json={"limit": 25, "content_kinds": ["ANIME"]},
                )
                assert sync_resp.status_code == 200, sync_resp.text
                body = sync_resp.json()
                assert body["source_id"] == "src_online_extractors"
                assert body["synced"] >= 1
                assert body["by_kind"].get("ANIME", 0) >= 1

                with sqlite3.connect(_db_path(tmp_path)) as conn:
                    conn.row_factory = sqlite3.Row
                    ext = conn.execute(
                        "SELECT title_id, aniliberty_alias FROM title_external_ids "
                        "WHERE aniliberty_alias = 'frieren-beyond'"
                    ).fetchone()
                    assert ext is not None
                    title_row = conn.execute(
                        "SELECT content_kind, type, title, air_day_of_week FROM titles WHERE title_id = ?",
                        (ext["title_id"],),
                    ).fetchone()
                    assert title_row is not None
                    assert title_row["content_kind"] == "ANIME"
                    assert title_row["air_day_of_week"] == 5

                    ep_row = conn.execute(
                        "SELECT episode_number, intro_start_sec, intro_end_sec, credits_start_sec "
                        "FROM episodes WHERE title_id = ?",
                        (ext["title_id"],),
                    ).fetchone()
                    assert ep_row is not None
                    assert ep_row["intro_start_sec"] == 85
                    assert ep_row["intro_end_sec"] == 175
                    assert ep_row["credits_start_sec"] == 1320
    finally:
        await mock_http.aclose()


async def test_stremio_sync_respects_batch_limit_and_merges_external_ids(tmp_path: Path) -> None:
    """Stremio sync imports up to 25 items per kind, creates MOVIE/DORAMA, and deduplicates by imdb_id."""
    movie_metas = [
        {
            "id": f"tt100{i:04d}",
            "type": "movie",
            "name": f"Тестовый Фильм {i}",
            "releaseInfo": "2024",
            "poster": f"http://127.0.0.1/m{i}.jpg",
            "description": f"Описание фильма {i}",
            "imdbRating": "8.1",
        }
        for i in range(35)
    ]
    # Shared IMDb ID for cross-provider merge verification
    movie_metas[0]["id"] = "tt1375666"
    movie_metas[0]["name"] = "Начало (Stremio)"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "stremio.example.invalid" in url:
            if url.endswith("/manifest.json"):
                return httpx.Response(
                    200,
                    json={
                        "id": "org.example.addon",
                        "name": "Example Stremio",
                        "catalogs": [
                            {
                                "type": "movie",
                                "id": "top_movies",
                                "name": "Top Movies",
                                "extra": [{"name": "search"}],
                            },
                            {
                                "type": "series",
                                "id": "korean_dorama",
                                "name": "Korean Dorama",
                                "extra": [{"name": "search"}],
                            },
                        ],
                    },
                )
            if "/catalog/movie/top_movies" in url:
                return httpx.Response(200, json={"metas": movie_metas})
            if "/catalog/series/korean_dorama" in url:
                return httpx.Response(
                    200,
                    json={
                        "metas": [
                            {
                                "id": "tt9900011",
                                "type": "series",
                                "name": "Корейская Дорама Тест",
                                "releaseInfo": "2023",
                                "poster": "http://127.0.0.1/dorama.jpg",
                                "genres": ["Drama", "Dorama", "Romance"],
                            }
                        ]
                    },
                )
        if "api.themoviedb.org" in url:
            if "/3/movie/popular" in url:
                return httpx.Response(200, json={"results": [{"id": 27205}]})
            if "/3/tv/on_the_air" in url:
                return httpx.Response(200, json={"results": []})
            if "/3/movie/27205" in url:
                return httpx.Response(
                    200,
                    json={
                        "id": 27205,
                        "title": "Начало",
                        "original_title": "Inception",
                        "release_date": "2010-07-16",
                        "runtime": 148,
                        "vote_average": 8.8,
                        "overview": "Фильм Кристофера Нолана",
                        "genres": [{"id": 28, "name": "Боевик"}],
                        "origin_country": ["US"],
                        "external_ids": {"imdb_id": "tt1375666"},
                    },
                )
        return httpx.Response(404, json={"error": "not mocked"})

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    beacon_bridge.set_secret_override("TMDB_API_KEY", "test_tmdb_merge_key")
    try:
        app = create_app(_make_cfg(tmp_path, seed_demo=False), http_client=mock_http)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                create_stremio = await client.post(
                    "/api/web/v1/sources",
                    json={
                        "provider_key": "stremio_addon",
                        "name": "Stremio Test Addon",
                        "base_url": "https://stremio.example.invalid/manifest.json",
                        "priority": 10,
                        "enabled": True,
                        "content_kinds": ["MOVIE", "SERIES", "DORAMA"],
                        "config": {},
                    },
                )
                assert create_stremio.status_code in (200, 201), create_stremio.text
                stremio_id = create_stremio.json()["source_id"]

                # Oversized batch (>25) is rejected cleanly by API validation
                bad_limit = await client.post(
                    f"/api/web/v1/sources/{stremio_id}/sync",
                    json={"limit": 50, "content_kinds": ["MOVIE"]},
                )
                assert bad_limit.status_code == 422

                # Even when upstream returns 35 items, backend stores <= 25
                sync_stremio = await client.post(
                    f"/api/web/v1/sources/{stremio_id}/sync",
                    json={"limit": 25, "content_kinds": ["MOVIE"]},
                )
                assert sync_stremio.status_code == 200, sync_stremio.text
                assert 1 <= sync_stremio.json()["by_kind"].get("MOVIE", 0) <= 25

                # Also sync DORAMA from Stremio
                sync_dorama = await client.post(
                    f"/api/web/v1/sources/{stremio_id}/sync",
                    json={"limit": 25, "content_kinds": ["DORAMA"]},
                )
                assert sync_dorama.status_code == 200, sync_dorama.text
                assert sync_dorama.json()["by_kind"].get("DORAMA", 0) >= 1

                # Sync TMDB metadata returning the same tt1375666 -> must merge without duplicating
                sync_tmdb = await client.post(
                    "/api/web/v1/sources/metadata/sync",
                    json={"catalog": "tmdb", "limit": 2},
                )
                assert sync_tmdb.status_code == 200, sync_tmdb.text
                assert sync_tmdb.json()["tmdb_synced"] == 1

                with sqlite3.connect(_db_path(tmp_path)) as conn:
                    conn.row_factory = sqlite3.Row
                    imdb_rows = conn.execute(
                        "SELECT title_id, tmdb_id, imdb_id FROM title_external_ids WHERE imdb_id = 'tt1375666'"
                    ).fetchall()
                    assert len(imdb_rows) == 1
                    assert int(imdb_rows[0]["tmdb_id"]) == 27205

                    movie_cnt = conn.execute(
                        "SELECT COUNT(*) FROM titles WHERE content_kind = 'MOVIE'"
                    ).fetchone()[0]
                    assert 1 <= movie_cnt <= 25
                    dorama_cnt = conn.execute(
                        "SELECT COUNT(*) FROM titles WHERE content_kind = 'DORAMA'"
                    ).fetchone()[0]
                    assert dorama_cnt >= 1
    finally:
        beacon_bridge.clear_secret_overrides()
        await mock_http.aclose()


async def test_live_search_fallback_across_providers_and_tv_filtering(tmp_path: Path) -> None:
    """Live search triggers provider search when SQLite < 5 matches, persists cards, and filters for TV."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = request.url.path
        if "anime/catalog/releases" in url or "app/search/releases" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 7701,
                        "alias": "vinland-live",
                        "name": {"main": "Сага о Винланде Live", "english": "Vinland Saga Live"},
                        "type": {"value": "TV"},
                        "year": 2023,
                        "poster": {"src": "http://127.0.0.1/vinland.jpg"},
                    }
                ],
            )
        if "stremio-live.example.invalid" in url:
            if path.endswith("/manifest.json"):
                return httpx.Response(
                    200,
                    json={
                        "id": "org.live.stremio",
                        "name": "Stremio Live",
                        "catalogs": [
                            {
                                "type": "movie",
                                "id": "live_movies",
                                "name": "Live Movies",
                                "extra": [{"name": "search"}],
                            }
                        ],
                    },
                )
            if "/catalog/movie/live_movies/search=" in url:
                return httpx.Response(
                    200,
                    json={
                        "metas": [
                            {
                                "id": "tt0816692",
                                "type": "movie",
                                "name": "Интерстеллар Live",
                                "releaseInfo": "2014",
                                "poster": "http://127.0.0.1/interstellar.jpg",
                            }
                        ]
                    },
                )
            if "/catalog/movie/live_movies.json" in url:
                return httpx.Response(200, json={"metas": []})
        if "lampac-live.example.invalid" in url:
            if "rezka" in path and ("title=" in url or "search=" in url):
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "title": "Дорама Императрица Live",
                                "original_title": "Empress Live",
                                "year": 2022,
                                "serial": True,
                                "country": "Южная Корея",
                                "genre": "Драма",
                                "kp_id": 554433,
                                "poster": "http://127.0.0.1/empress.jpg",
                            }
                        ]
                    },
                )
        return httpx.Response(404, json={"error": "not found"})

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        app = create_app(_make_cfg(tmp_path, seed_demo=False), http_client=mock_http)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                r_stremio = await client.post(
                    "/api/web/v1/sources",
                    json={
                        "provider_key": "stremio_addon",
                        "name": "Live Stremio",
                        "base_url": "https://stremio-live.example.invalid/manifest.json",
                        "priority": 20,
                        "enabled": True,
                        "content_kinds": ["MOVIE", "SERIES"],
                        "config": {},
                    },
                )
                assert r_stremio.status_code in (200, 201), r_stremio.text

                r_lampac = await client.post(
                    "/api/web/v1/sources",
                    json={
                        "provider_key": "lampac_bridge",
                        "name": "Live Lampac",
                        "base_url": "https://lampac-live.example.invalid",
                        "priority": 30,
                        "enabled": True,
                        "content_kinds": ["MOVIE", "SERIES", "DORAMA"],
                        "config": {"endpoint": "/lite/rezka"},
                    },
                )
                assert r_lampac.status_code in (200, 201), r_lampac.text

                _reg, tv_headers = await register_tv_device(
                    client,
                    device_id="tv_live_search_01",
                    profile_id="prof_grandma_01",
                )

                # Web Cinema live search federates across enabled providers WITHOUT writing to SQLite
                web_search = await client.get("/api/web/v1/cinema/catalog", params={"q": "Live"})
                assert web_search.status_code == 200, web_search.text
                web_items = web_search.json().get("items", [])
                web_titles = {item["title"] for item in web_items}
                assert "Интерстеллар Live" in web_titles
                assert "Сага о Винланде Live" in web_titles
                assert "Дорама Императрица Live" in web_titles

                # Lazy persistence: search MUST NOT write unclicked titles into SQLite
                with sqlite3.connect(_db_path(tmp_path)) as conn:
                    persisted = conn.execute(
                        "SELECT title FROM titles WHERE title LIKE '%Live%'"
                    ).fetchall()
                    assert len(persisted) == 0

                # Frozen /api/v1/search respects TV profile allowed_kinds (senior profile skips ANIME)
                tv_search = await client.get(
                    "/api/v1/search", params={"q": "Live"}, headers=tv_headers
                )
                assert tv_search.status_code == 200, tv_search.text
                tv_payload = tv_search.json()
                assert "items" in tv_payload
                tv_titles = {item["title"] for item in tv_payload["items"]}
                assert "Сага о Винланде Live" not in tv_titles
                assert "Интерстеллар Live" in tv_titles

                # Clicking a single card lazily materializes ONLY that item into SQLite
                interstellar_card = next(
                    item for item in tv_payload["items"] if item["title"] == "Интерстеллар Live"
                )
                detail_resp = await client.get(
                    f"/api/v1/titles/{interstellar_card['title_id']}",
                    headers=tv_headers,
                )
                assert detail_resp.status_code == 200, detail_resp.text
                with sqlite3.connect(_db_path(tmp_path)) as conn:
                    persisted_after = conn.execute(
                        "SELECT title FROM titles WHERE title LIKE '%Live%'"
                    ).fetchall()
                    assert [r[0] for r in persisted_after] == ["Интерстеллар Live"]
    finally:
        await mock_http.aclose()
