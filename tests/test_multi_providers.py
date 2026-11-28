"""Tests for multi-provider architecture, metadata sync, direct-link priority, mixed-codec fallback, and prefetch cache."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx

from app.core.beacon_bridge import beacon_bridge
from app.core.config import Settings
from app.main import create_app
from tests.conftest import register_tv_device

MIXED_MASTER_M3U8 = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=9000000,RESOLUTION=3840x2160,CODECS="hvc1.2.4.L153.B0,mp4a.40.2",VIDEO-RANGE=PQ
4k_hevc.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4200000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2"
1080p_h264.m3u8
"""

HEVC_ONLY_MASTER_M3U8 = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=8000000,RESOLUTION=1920x1080,CODECS="hvc1.2.4.L120.B0,mp4a.40.2"
1080p_hevc.m3u8
"""

CLEAN_MEDIA_M3U8 = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:6
#EXTINF:6.0,
seg_001.ts
#EXT-X-ENDLIST
"""


async def test_migration_002_external_ids_and_tmdb_shikimori_sync(tmp_path: Path):
    seen_shiki_ua: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.themoviedb.org/3/movie/popular" in url:
            return httpx.Response(200, json={"results": [{"id": 603}]})
        if "api.themoviedb.org/3/tv/on_the_air" in url:
            return httpx.Response(200, json={"results": []})
        if "api.themoviedb.org/3/movie/603" in url:
            return httpx.Response(
                200,
                json={
                    "id": 603,
                    "title": "Матрица",
                    "original_title": "The Matrix",
                    "release_date": "1999-03-30",
                    "runtime": 136,
                    "vote_average": 8.7,
                    "overview": "Классика киберпанка",
                    "tagline": "Добро пожаловать в реальный мир",
                    "genres": [{"id": 28, "name": "Боевик"}],
                    "origin_country": ["US"],
                    "external_ids": {"imdb_id": "tt0133093"},
                    "credits": {"cast": [{"name": "Киану Ривз"}]},
                },
            )
        if "shikimori.io/api/calendar" in url:
            seen_shiki_ua.append(request.headers.get("user-agent", ""))
            return httpx.Response(
                200,
                json=[
                    {
                        "next_episode_at": "2026-11-27T18:00:00Z",
                        "anime": {
                            "id": 52991,
                            "name": "Sousou no Frieren",
                            "russian": "Провожающая в последний путь Фрирен",
                            "kind": "tv",
                            "score": "9.1",
                            "status": "ongoing",
                            "episodes": 28,
                            "episodes_aired": 4,
                            "aired_on": "2023-09-29",
                            "genres": [{"russian": "Фэнтези"}],
                        },
                    }
                ],
            )
        if "shikimori.io/api/animes" in url:
            seen_shiki_ua.append(request.headers.get("user-agent", ""))
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
        shikimori_min_interval_sec=0.0,
    )
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    beacon_bridge.set_secret_override("TMDB_API_KEY", "test_tmdb_v3_key")

    try:
        app = create_app(cfg, http_client=mock_http)
        async with app.router.lifespan_context(app):
            db = app.state.db
            ext_cols = await db.fetchall("PRAGMA table_info(title_external_ids)")
            col_names = {str(r["name"]) for r in ext_cols}
            assert {
                "title_id",
                "tmdb_id",
                "imdb_id",
                "kp_id",
                "shikimori_id",
                "aniliberty_alias",
                "rezka_url",
            } <= col_names

            sc_cols = {str(r["name"]) for r in await db.fetchall("PRAGMA table_info(stream_cache)")}
            assert "use_proxy" in sc_cols

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                sync_resp = await client.post(
                    "/api/web/v1/sources/metadata/sync",
                    json={"catalog": "all", "limit": 4},
                )
                assert sync_resp.status_code == 200, sync_resp.text
                body = sync_resp.json()
                assert body["tmdb_synced"] == 1
                assert body["shikimori_synced"] == 1
                assert body["errors"] == []
                assert all(ua.startswith("BeaconMedia/") for ua in seen_shiki_ua)

                # Verify external IDs stored cleanly
                tmdb_ext = await db.fetchone(
                    "SELECT * FROM title_external_ids WHERE imdb_id = 'tt0133093'"
                )
                assert tmdb_ext is not None
                assert int(tmdb_ext["tmdb_id"]) == 603

                shiki_ext = await db.fetchone(
                    "SELECT * FROM title_external_ids WHERE shikimori_id = '52991'"
                )
                assert shiki_ext is not None

                # Verify ongoing calendar contains Shikimori Friday ongoing (2026-11-27 is Friday = 5)
                cal = (await client.get("/api/web/v1/cinema/calendar")).json()
                fri = next(d for d in cal["days"] if d["day_of_week"] == 5)
                assert any(i["title_id"] == "ttl_shiki_52991" for i in fri["items"])
    finally:
        beacon_bridge.clear_secret_overrides()
        await mock_http.aclose()


async def test_online_extractors_aniliberty_timings_direct_link_and_graceful_fallback(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "aniliberty.top/api/v1/app/search/releases" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 9100,
                        "alias": "frieren-beyond-journeys-end",
                        "name": {
                            "main": "Провожающая в последний путь Фрирен",
                            "english": "Frieren",
                        },
                        "year": 2023,
                        "type": {"value": "TV"},
                        "episodes_total": 1,
                        "episodes": [
                            {
                                "ordinal": 1,
                                "name": "Конец путешествия",
                                "duration": 1440,
                                "hls_480": "https://cdn.aniliberty.test/frieren/480p.m3u8",
                                "hls_720": "https://cdn.aniliberty.test/frieren/720p.m3u8",
                                "hls_1080": "https://cdn.aniliberty.test/frieren/1080p.m3u8",
                                "opening": {"start": 85, "stop": 175},
                                "ending": {"start": 1340, "stop": 1430},
                            }
                        ],
                    }
                ],
            )
        if "shikimori.io/api/calendar" in url:
            return httpx.Response(200, json=[])
        if "shikimori.io/api/animes" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 52991,
                        "name": "Frieren",
                        "russian": "Провожающая в последний путь Фрирен",
                        "kind": "tv",
                        "status": "ongoing",
                        "episodes_aired": 1,
                        "aired_on": "2023-09-29",
                    }
                ],
            )
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
        shikimori_min_interval_sec=0.0,
    )
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(cfg, http_client=mock_http)

    async with app.router.lifespan_context(app):
        db = app.state.db
        ext_prov = app.state.provider_registry.get("online_extractors")
        assert ext_prov is not None
        caps = ext_prov.capabilities_status()
        assert caps["aniliberty"] is True
        # Optional packages gracefully report False without crashing
        assert isinstance(caps["anime_dl_core"], bool)
        assert isinstance(caps["hdrezka_api"], bool)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post(
                "/api/web/v1/sources/metadata/sync",
                json={"catalog": "shikimori", "limit": 2},
            )
            _reg, tv_headers = await register_tv_device(
                client, device_id="tv-anime-test", profile_id="prof_main_web"
            )
            # Direct playback resolve via AniLiberty without proxying
            res = await client.post(
                "/api/v1/playback/resolve",
                headers=tv_headers,
                json={
                    "title_id": "ttl_shiki_52991",
                    "episode_id": "ep_ttl_shiki_52991_s01_e01",
                    "max_height": 720,
                },
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["stream_url"] == "https://cdn.aniliberty.test/frieren/720p.m3u8"
            assert body["fallback_url"] == "https://cdn.aniliberty.test/frieren/480p.m3u8"
            assert body["http_headers"]["User-Agent"] == "BeaconMedia/1.0"
            assert body["credits_start_sec"] == 1340

            # Opening timings intro_start_sec / intro_end_sec + alias persisted to DB & web API
            ep_row = await db.fetchone(
                "SELECT intro_start_sec, intro_end_sec, credits_start_sec FROM episodes WHERE title_id = 'ttl_shiki_52991'"
            )
            assert int(ep_row["intro_start_sec"]) == 85
            assert int(ep_row["intro_end_sec"]) == 175
            assert int(ep_row["credits_start_sec"]) == 1340

            ext_row = await db.fetchone(
                "SELECT aniliberty_alias FROM title_external_ids WHERE title_id = 'ttl_shiki_52991'"
            )
            assert ext_row["aniliberty_alias"] == "frieren-beyond-journeys-end"

    await mock_http.aclose()


async def test_stremio_mixed_codec_fallback_lampac_waterfall_and_prefetch_cache(tmp_path: Path):
    hits = {"stremio_master": 0, "lampac": 0}
    stremio_mode = {"mode": "mixed_master"}  # toggled across sub-scenarios

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "addon-stremio.example/manifest.json" in url:
            return httpx.Response(200, json={"id": "org.test.stremio", "name": "Test Stremio", "version": "1.0.0"})
        if "addon-stremio.example/stream/movie/tt0133093.json" in url:
            if stremio_mode["mode"] == "error_403":
                return httpx.Response(403, text="Forbidden")
            if stremio_mode["mode"] == "hevc_only":
                return httpx.Response(
                    200,
                    json={
                        "streams": [
                            {
                                "name": "Torrentio 4K",
                                "title": "The Matrix 2160p x265 HEVC HDR10",
                                "url": "https://93.184.216.34/matrix_hevc.mp4",
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "streams": [
                        {
                            "name": "4K HEVC",
                            "title": "Matrix 2160p HEVC DoVi",
                            "url": "https://93.184.216.34/hevc.m3u8",
                        },
                        {
                            "name": "HD AVC",
                            "title": "Matrix 1080p x264 LostFilm RUS",
                            "url": "https://93.184.216.34/vod/master.m3u8",
                            "behaviorHints": {
                                "proxyHeaders": {"request": {"Referer": "https://ref.stremio.example/"}}
                            },
                        },
                    ]
                },
            )
        if url == "https://93.184.216.34/vod/master.m3u8":
            hits["stremio_master"] += 1
            return httpx.Response(
                200,
                text=MIXED_MASTER_M3U8,
                headers={"Content-Type": "application/vnd.apple.mpegurl"},
            )
        if url == "https://93.184.216.34/vod/1080p_h264.m3u8":
            return httpx.Response(
                200,
                text=CLEAN_MEDIA_M3U8,
                headers={"Content-Type": "application/vnd.apple.mpegurl"},
            )
        if "lampac.local:9118/lite/rezka" in url:
            hits["lampac"] += 1
            return httpx.Response(
                200,
                json=[
                    {
                        "translate": "Дубляж x265 HDR",
                        "quality": "2160p",
                        "codec": "hevc",
                        "url": "https://cdn.lampac.test/4k_hevc.m3u8",
                    },
                    {
                        "translate": "Дубляж",
                        "quality": "1080p",
                        "codec": "avc1",
                        "url": "https://cdn.lampac.test/matrix_1080p_h264.m3u8",
                        "headers": {"Referer": "https://lampac-cdn.test/"},
                    },
                    {
                        "translate": "Дубляж",
                        "quality": "720p",
                        "codec": "avc1",
                        "url": "https://cdn.lampac.test/matrix_720p_h264.m3u8",
                    },
                ],
            )
        if "api.themoviedb.org/3/movie/603" in url:
            return httpx.Response(
                200,
                json={
                    "id": 603,
                    "title": "Матрица",
                    "original_title": "The Matrix",
                    "release_date": "1999-03-30",
                    "runtime": 136,
                    "vote_average": 8.7,
                    "overview": "Киберпанк",
                    "genres": [{"id": 28, "name": "Боевик"}],
                    "origin_country": ["US"],
                    "external_ids": {"imdb_id": "tt0133093"},
                },
            )
        if "api.themoviedb.org/3/movie/popular" in url:
            return httpx.Response(200, json={"results": [{"id": 603}]})
        if "api.themoviedb.org/3/tv/on_the_air" in url:
            return httpx.Response(200, json={"results": []})
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
    )
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    beacon_bridge.set_secret_override("TMDB_API_KEY", "test_key")

    try:
        app = create_app(cfg, http_client=mock_http)
        async with app.router.lifespan_context(app):
            db = app.state.db
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                await client.post(
                    "/api/web/v1/sources/metadata/sync",
                    json={"catalog": "tmdb", "limit": 1},
                )

                # Reject removed provider_key torrserver_jacred cleanly
                bad_src = await client.post(
                    "/api/web/v1/sources",
                    json={
                        "provider_key": "torrserver_jacred",
                        "name": "Removed",
                        "base_url": "http://127.0.0.1:9117",
                    },
                )
                assert bad_src.status_code == 422

                # 1. Create Stremio (priority=10) and Lampac (priority=20)
                st_create = await client.post(
                    "/api/web/v1/sources",
                    json={
                        "provider_key": "stremio_addon",
                        "name": "Stremio HD",
                        "base_url": "https://addon-stremio.example/manifest.json",
                        "priority": 10,
                    },
                )
                assert st_create.status_code == 200, st_create.text
                st_id = st_create.json()["source_id"]

                # Test connection endpoint
                st_test = await client.post(f"/api/web/v1/sources/{st_id}/test")
                assert st_test.status_code == 200
                assert st_test.json()["ok"] is True

                lm_create = await client.post(
                    "/api/web/v1/sources",
                    json={
                        "provider_key": "lampac_bridge",
                        "name": "Lampac Local",
                        "base_url": "http://lampac.local:9118",
                        "priority": 20,
                        "config": {"endpoint": "/lite/rezka"},
                    },
                )
                assert lm_create.status_code == 200, lm_create.text

                _reg, tv_headers = await register_tv_device(
                    client, device_id="tv-waterfall-1", profile_id="prof_grandma_01"
                )

                # Case A: Stremio returns mixed-codec master (4K HEVC + 1080p AVC) ->
                # PlaybackService triggers targeted /proxy/hls/... fallback & filters out 4K HEVC!
                res_mixed = await client.post(
                    "/api/v1/playback/resolve",
                    headers=tv_headers,
                    json={
                        "title_id": "ttl_tmdb_movie_603",
                        "episode_id": "ep_ttl_tmdb_movie_603_movie",
                        "max_height": 1080,
                    },
                )
                assert res_mixed.status_code == 200, res_mixed.text
                m_body = res_mixed.json()
                assert m_body["stream_url"].startswith("/proxy/hls/")
                assert hits["stremio_master"] == 1
                assert hits["lampac"] == 0

                # Case B: Stremio returns HTTP 403 -> waterfall marks EXPIRED & falls back to Lampac DIRECT URL!
                stremio_mode["mode"] = "error_403"
                res_fb = await client.post(
                    "/api/v1/playback/resolve",
                    headers=tv_headers,
                    json={
                        "title_id": "ttl_tmdb_movie_603",
                        "episode_id": "ep_ttl_tmdb_movie_603_movie",
                        "max_height": 1080,
                        "force_refresh": True,
                    },
                )
                assert res_fb.status_code == 200, res_fb.text
                fb_body = res_fb.json()
                assert fb_body["stream_url"] == "https://cdn.lampac.test/matrix_1080p_h264.m3u8"
                assert fb_body["http_headers"]["Referer"] == "https://lampac-cdn.test/"
                assert hits["lampac"] == 1

                # Case C: Repeated background prefetch (force_refresh=False) returns idempotent stream_id
                # directly from stream_cache WITHOUT querying Lampac again!
                res_prefetch = await client.post(
                    "/api/v1/playback/resolve",
                    headers=tv_headers,
                    json={
                        "title_id": "ttl_tmdb_movie_603",
                        "episode_id": "ep_ttl_tmdb_movie_603_movie",
                        "max_height": 1080,
                        "force_refresh": False,
                    },
                )
                assert res_prefetch.status_code == 200
                assert res_prefetch.json()["stream_id"] == fb_body["stream_id"]
                assert res_prefetch.json()["stream_url"] == fb_body["stream_url"]
                assert hits["lampac"] == 1  # No extra upstream HTTP call!

                # Expired cache -> next resolve refreshes from Lampac
                await db.execute(
                    "UPDATE stream_cache SET expires_at = '2020-01-01T00:00:00Z' WHERE stream_id = ?",
                    (fb_body["stream_id"],),
                )
                res_expired = await client.post(
                    "/api/v1/playback/resolve",
                    headers=tv_headers,
                    json={
                        "title_id": "ttl_tmdb_movie_603",
                        "episode_id": "ep_ttl_tmdb_movie_603_movie",
                        "max_height": 1080,
                        "force_refresh": False,
                    },
                )
                assert res_expired.status_code == 200
                assert hits["lampac"] == 2

                # Case D: Delete custom Lampac source cleanly
                del_r = await client.delete(f"/api/web/v1/sources/{lm_create.json()['source_id']}")
                assert del_r.status_code == 200
                assert del_r.json()["deleted"] is True
    finally:
        beacon_bridge.clear_secret_overrides()
        await mock_http.aclose()


async def test_online_extractors_optional_adapters_with_mocks(tmp_path: Path):
    cfg = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
    )
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(cfg)

    async with app.router.lifespan_context(app):
        prov = app.state.provider_registry.get("online_extractors")
        assert prov is not None

        # Inject fake anime_dl_core module cleanly
        prov._anime_dl_override = SimpleNamespace(
            resolve_stream=lambda **kw: {
                "url": "https://kodik.test/video_720.m3u8",
                "height": 720,
                "studio": "Kodik Studio",
                "headers": {"Referer": "https://kodik.info/"},
            }
        )
        # Force AniLiberty off in source config via Context -> hits anime_dl_core adapter directly
        from app.providers.base import PlaybackContextDTO

        ctx = PlaybackContextDTO(
            title_id="ttl_test",
            episode_id="ep_1",
            title="Test Anime",
            year=2024,
            content_type="SERIES",
            content_kind="ANIME",
            season_number=1,
            episode_number=1,
            source_config={"enable_aniliberty": False, "enable_anime_dl_core": True},
        )
        res = await prov.resolve_for_title(ctx)
        assert res.upstream_url == "https://kodik.test/video_720.m3u8"
        assert res.use_proxy is False
        assert res.http_headers["Referer"] == "https://kodik.info/"


async def test_online_extractors_tmdb_movie_and_dorama_resolve_via_rezka_url(tmp_path: Path):
    """TMDB MOVIE and DORAMA/SERIES resolve via src_online_extractors rezka_url and cache URL in title_external_ids."""

    def tmdb_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.themoviedb.org/3/movie/popular" in url:
            return httpx.Response(200, json={"results": [{"id": 603}]})
        if "api.themoviedb.org/3/tv/on_the_air" in url:
            return httpx.Response(200, json={"results": [{"id": 93405}]})
        if "api.themoviedb.org/3/movie/603" in url:
            return httpx.Response(
                200,
                json={
                    "id": 603,
                    "title": "Матрица",
                    "original_title": "The Matrix",
                    "release_date": "1999-03-30",
                    "runtime": 136,
                    "vote_average": 8.7,
                    "overview": "Классика киберпанка",
                    "genres": [{"id": 28, "name": "Боевик"}],
                    "origin_country": ["US"],
                    "external_ids": {"imdb_id": "tt0133093"},
                },
            )
        if "api.themoviedb.org/3/tv/93405" in url:
            return httpx.Response(
                200,
                json={
                    "id": 93405,
                    "name": "Игра в кальмара",
                    "original_name": "Squid Game",
                    "first_air_date": "2021-09-17",
                    "episode_run_time": [55],
                    "number_of_seasons": 1,
                    "last_episode_to_air": {"season_number": 1, "episode_number": 2},
                    "vote_average": 8.2,
                    "overview": "Корейская дорама о выживании",
                    "genres": [{"id": 18, "name": "Драма"}],
                    "origin_country": ["KR"],
                    "external_ids": {"imdb_id": "tt10919420"},
                },
            )
        return httpx.Response(404)

    search_calls: list[tuple[str, str]] = []
    stream_calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    class FakeHdRezkaSearch:
        def __init__(self, origin: str) -> None:
            self.origin = origin

        def __call__(self, query: str) -> list[dict[str, object]]:
            search_calls.append((self.origin, query))
            q_low = query.casefold()
            if "матриц" in q_low or "matrix" in q_low or "tt0133093" in q_low:
                return [
                    {
                        "title": "Матрица",
                        "url": "/films/fiction/9999-matrica-2021.html",
                        "info": "2021, США, Фантастика",
                    },
                    {
                        "title": "Матрица",
                        "original_title": "The Matrix",
                        "url": "/films/fiction/1234-matrica-1999.html",
                        "info": "1999, США, Фантастика",
                    },
                ]
            if "кальмар" in q_low or "squid game" in q_low or "tt10919420" in q_low:
                return [
                    {
                        "title": "Игра в кальмара",
                        "original_title": "Squid Game",
                        "url": "/series/drama/4567-igra-v-kalmara-2021.html",
                        "info": "2021, Южная Корея, Драмы",
                        "imdb_id": "tt10919420",
                    }
                ]
            return []

    class FakeHdRezkaApi:
        def __init__(self, url: str) -> None:
            self.url = url
            self.translators = {"Дубляж": 56, "HDrezka Studio": 111}
            if "1234-matrica-1999" in url:
                self.origName = "The Matrix"
                self.page = SimpleNamespace(
                    text='<a href="https://www.imdb.com/title/tt0133093/">IMDb</a>'
                )
            elif "9999-matrica-2021" in url:
                self.origName = "The Matrix Resurrections"
                self.page = SimpleNamespace(
                    text='<a href="https://www.imdb.com/title/tt10838180/">IMDb</a>'
                )
            else:
                self.origName = "Squid Game"
                self.page = SimpleNamespace(
                    text='<a href="https://www.imdb.com/title/tt10919420/">IMDb</a>'
                )

        def getStream(self, *args: object, **kwargs: object) -> SimpleNamespace:
            stream_calls.append((self.url, args, kwargs))
            if "1234-matrica-1999" in self.url:
                return SimpleNamespace(
                    videos={
                        "720p": ["https://cdn.rezka.test/matrix/720p.m3u8"],
                        "1080p": [
                            "https://cdn.rezka.test/matrix/1080p.m3u8",
                            "https://cdn.rezka.test/matrix/1080p.mp4",
                        ],
                    }
                )
            ep_num = int(args[1]) if len(args) >= 2 else 1
            return SimpleNamespace(
                videos={
                    "720p": [f"https://cdn.rezka.test/squid/s01e0{ep_num}_720p.m3u8"],
                    "1080p": [f"https://cdn.rezka.test/squid/s01e0{ep_num}_1080p.m3u8"],
                }
            )

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(tmdb_handler))
    cfg = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
    )
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    beacon_bridge.set_secret_override("TMDB_API_KEY", "test_tmdb_key")

    try:
        app = create_app(cfg, http_client=mock_http)
        async with app.router.lifespan_context(app):
            db = app.state.db
            prov = app.state.provider_registry.get("online_extractors")
            assert prov is not None
            prov._hdrezka_override = SimpleNamespace(
                HdRezkaApi=FakeHdRezkaApi,
                HdRezkaSearch=FakeHdRezkaSearch,
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                # 1. Configure separate rezka_url mirror while preserving AniLiberty URL
                patch_res = await client.patch(
                    "/api/web/v1/sources/src_online_extractors",
                    json={
                        "config": {
                            "aniliberty_url": "https://aniliberty.top/api/v1",
                            "rezka_url": "https://hdrezka.example",
                            "enable_aniliberty": True,
                            "enable_anime_dl_core": True,
                            "enable_rezka": True,
                        }
                    },
                )
                assert patch_res.status_code == 200, patch_res.text
                patched_src = patch_res.json()
                assert patched_src["config"]["rezka_url"] == "https://hdrezka.example"
                assert patched_src["config"]["aniliberty_url"] == "https://aniliberty.top/api/v1"
                assert patched_src["base_url"] == "https://aniliberty.top/api/v1"

                # 2. Sync TMDB MOVIE + DORAMA cards
                sync_r = await client.post(
                    "/api/web/v1/sources/metadata/sync",
                    json={"catalog": "tmdb", "limit": 2},
                )
                assert sync_r.status_code == 200, sync_r.text
                assert sync_r.json()["tmdb_synced"] == 2

                _reg, tv_headers = await register_tv_device(
                    client, device_id="tv-tmdb-rezka", profile_id="prof_main_web"
                )

                # 3. Resolve TMDB MOVIE ("Матрица", 1999, tt0133093) -> picks 1999 match via rezka_url
                movie_res = await client.post(
                    "/api/v1/playback/resolve",
                    headers=tv_headers,
                    json={
                        "title_id": "ttl_tmdb_movie_603",
                        "episode_id": "ep_ttl_tmdb_movie_603_movie",
                        "max_height": 1080,
                    },
                )
                assert movie_res.status_code == 200, movie_res.text
                m_body = movie_res.json()
                assert m_body["stream_url"] == "https://cdn.rezka.test/matrix/1080p.m3u8"
                assert m_body["fallback_url"] == "https://cdn.rezka.test/matrix/720p.m3u8"
                assert m_body["http_headers"]["Referer"] == "https://hdrezka.example/"
                assert any(origin == "https://hdrezka.example" for origin, _q in search_calls)

                # Verify found rezka_url is saved in title_external_ids alongside tmdb_id & imdb_id
                movie_ext = await db.fetchone(
                    "SELECT tmdb_id, imdb_id, rezka_url FROM title_external_ids WHERE title_id = 'ttl_tmdb_movie_603'"
                )
                assert movie_ext is not None
                assert int(movie_ext["tmdb_id"]) == 603
                assert movie_ext["imdb_id"] == "tt0133093"
                assert (
                    movie_ext["rezka_url"]
                    == "https://hdrezka.example/films/fiction/1234-matrica-1999.html"
                )

                # 4. Resolve TMDB DORAMA episode 1 -> searches & caches rezka_url
                ep1_res = await client.post(
                    "/api/v1/playback/resolve",
                    headers=tv_headers,
                    json={
                        "title_id": "ttl_tmdb_tv_93405",
                        "episode_id": "ep_ttl_tmdb_tv_93405_s01_e01",
                        "max_height": 1080,
                    },
                )
                assert ep1_res.status_code == 200, ep1_res.text
                assert ep1_res.json()["stream_url"] == "https://cdn.rezka.test/squid/s01e01_1080p.m3u8"

                searches_after_ep1 = len(search_calls)

                # 5. Resolve TMDB DORAMA episode 2 -> reuses cached title_external_ids.rezka_url with ZERO new searches
                ep2_res = await client.post(
                    "/api/v1/playback/resolve",
                    headers=tv_headers,
                    json={
                        "title_id": "ttl_tmdb_tv_93405",
                        "episode_id": "ep_ttl_tmdb_tv_93405_s01_e02",
                        "max_height": 1080,
                    },
                )
                assert ep2_res.status_code == 200, ep2_res.text
                assert ep2_res.json()["stream_url"] == "https://cdn.rezka.test/squid/s01e02_1080p.m3u8"
                assert len(search_calls) == searches_after_ep1

                dorama_ext = await db.fetchone(
                    "SELECT rezka_url FROM title_external_ids WHERE title_id = 'ttl_tmdb_tv_93405'"
                )
                assert (
                    dorama_ext["rezka_url"]
                    == "https://hdrezka.example/series/drama/4567-igra-v-kalmara-2021.html"
                )
    finally:
        beacon_bridge.clear_secret_overrides()
        await mock_http.aclose()

