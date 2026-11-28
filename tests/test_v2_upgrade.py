"""Comprehensive verification suite for the 4-part Beacon Media v2 upgrade."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
import sqlite3
import time

import httpx
from app.core.config import Settings
from app.core.time_utils import to_iso_utc, utc_now
from app.main import create_app
from app.providers.base import AudioTrackDTO, EpisodeDTO
from app.services.watcher import check_new_episodes_once, run_maintenance_once

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_cfg(tmp_path: Path, **overrides) -> Settings:
    data_dir = tmp_path / "data"
    tmp_dir = tmp_path / "tmp"
    cache_dir = tmp_path / "sd_cache"
    data_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    kwargs = dict(
        base_dir=PROJECT_ROOT,
        data_dir=data_dir,
        tmp_dir=tmp_dir,
        seed_demo_on_startup=False,
        federated_search_timeout_sec=0.8,
        live_search_timeout_sec=0.8,
        catalog_sync_batch_limit=25,
        shikimori_min_interval_sec=0.0,
        media_cache_dir=cache_dir,
        media_cache_min_free_bytes=100 * 1024 * 1024,
        harvester_enabled=False,
    )
    kwargs.update(overrides)
    return Settings(**kwargs)


def _db_path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "beacon_media.db"


def test_memory_limit_1024mb_config() -> None:
    yaml_text = (PROJECT_ROOT / "project.yaml").read_text(encoding="utf-8")
    assert "ram_limit_mb: 1024" in yaml_text
    ui_builder_text = (PROJECT_ROOT / "app" / "services" / "ui_builder.py").read_text(encoding="utf-8")
    assert "--max-old-space-size=512" in ui_builder_text
    s = Settings()
    assert s.ram_limit_mb == 1024
    assert 3.5 <= s.federated_search_timeout_sec <= 4.0
    assert s.web_completion_threshold_percent == 85


async def test_federated_search_timeout_cutoff_dedup_and_lazy_sqlite(tmp_path: Path) -> None:
    """Slow providers time out cleanly; duplicate titles merge into one card; zero SQLite rows written on browse/search."""

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = request.url.host or ""
        path = request.url.path

        if "aniliberty" in host:
            if path.endswith("/anime/catalog/releases"):
                page = int(request.url.params.get("page", "1"))
                if "f[search]" in request.url.params:
                    return httpx.Response(
                        200,
                        json=[
                            {
                                "id": 7701,
                                "alias": "frieren-beyond",
                                "name": {
                                    "main": "Провожающая в последний путь Фрирен",
                                    "english": "Frieren: Beyond Journey's End",
                                    "alternative": "Sousou no Frieren",
                                },
                                "year": 2023,
                                "is_ongoing": False,
                                "poster": {"src": "http://127.0.0.1/al_frieren.jpg"},
                                "episodes": [
                                    {
                                        "id": "ep_al_1",
                                        "ordinal": 1,
                                        "name": "Конец пути",
                                        "duration": 1440,
                                        "hls_1080": "http://127.0.0.1/frieren_1080.m3u8",
                                    }
                                ],
                            }
                        ],
                    )
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 8000 + page,
                            "alias": f"anime-page-{page}",
                            "name": {"main": f"Аниме Страница {page}", "english": f"Page {page}"},
                            "year": 2025,
                            "poster": {"src": "http://127.0.0.1/p.jpg"},
                        }
                    ],
                )
            if path.endswith("/anime/releases/latest"):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 8001,
                            "alias": "anime-page-1",
                            "name": {"main": "Аниме Страница 1", "english": "Page 1"},
                            "year": 2025,
                            "poster": {"src": "http://127.0.0.1/p1.jpg"},
                        }
                    ],
                )

        if "shikimori" in host:
            if path.endswith("/api/animes") and "search=" in url:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 52991,
                            "name": "Sousou no Frieren",
                            "russian": "Провожающая в последний путь Фрирен",
                            "kind": "tv",
                            "score": "9.3",
                            "status": "released",
                            "aired_on": "2023-09-29",
                            "episodes": 28,
                            "image": {"original": "/system/animes/original/52991.jpg"},
                        },
                        {
                            "id": 99902,
                            "name": "Unique Shiki Title",
                            "russian": "Уникальный Шики Тайтл",
                            "kind": "tv",
                            "score": "8.1",
                            "status": "ongoing",
                            "aired_on": "2024-04-01",
                            "episodes": 12,
                        },
                    ],
                )
            return httpx.Response(200, json=[])

        if "slow-stremio.example.invalid" in host:
            await asyncio.sleep(2.5)
            return httpx.Response(200, json={"metas": []})

        return httpx.Response(200, json={})

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        app = create_app(_make_cfg(tmp_path), http_client=mock_http)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                # Register slow source to verify 0.8s cutoff keeps response fast
                r_src = await client.post(
                    "/api/web/v1/sources",
                    json={
                        "provider_key": "stremio_addon",
                        "name": "Slow Addon",
                        "base_url": "https://slow-stremio.example.invalid/manifest.json",
                        "priority": 40,
                        "enabled": True,
                        "content_kinds": ["ANIME", "MOVIE"],
                        "config": {},
                    },
                )
                assert r_src.status_code in (200, 201)

                t0 = time.monotonic()
                s_resp = await client.get(
                    "/api/web/v1/cinema/search", params={"q": "Фрирен"}
                )
                elapsed = time.monotonic() - t0
                assert s_resp.status_code == 200, s_resp.text
                assert elapsed < 1.8, f"Slow provider blocked federated search: {elapsed:.2f}s"

                s_data = s_resp.json()
                frieren_cards = [
                    c for c in s_data["items"] if "Фрирен" in c["title"]
                ]
                assert len(frieren_cards) == 1, "AniLiberty + Shikimori duplicates must merge into ONE card"
                merged_sources = {s["provider_key"] for s in frieren_cards[0]["sources"]}
                assert "online_extractors" in merged_sources
                assert "shikimori_catalog" in merged_sources

                slow_status = next(
                    (st for st in s_data["provider_statuses"] if st["provider_key"] == "stremio_addon"),
                    None,
                )
                assert slow_status is not None
                assert slow_status["status"] == "timeout"

                # Browse pages 1 and 2 via /cinema/catalog?page=1,2
                p1 = await client.get("/api/web/v1/cinema/catalog", params={"kind": "ANIME", "page": 1})
                assert p1.status_code == 200
                assert any("Страница 1" in c["title"] for c in p1.json()["items"])

                p2 = await client.get("/api/web/v1/cinema/catalog", params={"kind": "ANIME", "page": 2})
                assert p2.status_code == 200
                assert any("Страница 2" in c["title"] for c in p2.json()["items"])

                # Zero SQLite writes after search + catalog browsing
                with sqlite3.connect(_db_path(tmp_path)) as conn:
                    assert conn.execute("SELECT COUNT(*) FROM titles").fetchone()[0] == 0

                # Lazy materialization on opening title detail or adding to list
                target_id = frieren_cards[0]["title_id"]
                det = await client.get(f"/api/web/v1/cinema/titles/{target_id}")
                assert det.status_code == 200, det.text
                with sqlite3.connect(_db_path(tmp_path)) as conn:
                    assert conn.execute("SELECT COUNT(*) FROM titles").fetchone()[0] == 1

                list_target_id = next(c["title_id"] for c in p2.json()["items"] if "Страница 2" in c["title"])
                patch_list = await client.patch(
                    f"/api/web/v1/cinema/titles/{list_target_id}/list",
                    json={"list_status": "WATCHING"},
                )
                assert patch_list.status_code == 200
                with sqlite3.connect(_db_path(tmp_path)) as conn:
                    assert conn.execute("SELECT COUNT(*) FROM titles").fetchone()[0] == 2
    finally:
        await mock_http.aclose()


async def test_new_episodes_watcher_only_tracks_user_watching_list(tmp_path: Path) -> None:
    """Watcher checks new episodes ONLY for series in user's WATCHING / IN_PROGRESS / WAITING list."""
    app = create_app(_make_cfg(tmp_path, seed_demo_on_startup=True))
    async with app.router.lifespan_context(app):
        db = app.state.db
        registry = app.state.provider_registry
        ws_manager = app.state.ws_manager
        seed_prov = registry.get("seed_demo")
        assert seed_prov is not None

        # Watch ttl_1190 in web profile WATCHING, leave any other ONGOING series untracked
        await db.execute(
            """
            INSERT INTO profile_title_state (
                profile_id, title_id, watch_state, web_list_status, updated_at
            ) VALUES ('prof_main_web', 'ttl_1190', 'IN_PROGRESS', 'WATCHING', '2026-11-28T00:00:00Z')
            """
        )

        # Simulate upstream releasing new episodes on both watched ttl_1190 and unwatched ttl_1010 (if ONGOING)
        seed_prov._by_external["demo_1190"].episodes.append(
            EpisodeDTO(
                episode_id="ep_1190_s02_e99",
                season_number=2,
                episode_number=99,
                title="Серия 99",
                subtitle="Финал",
                duration_sec=2400,
                external_episode_id="ext_1190_99",
                available_audio=[AudioTrackDTO("Русская", "Русская", "DUB", "ru")],
            )
        )
        # Pick another ongoing series not in WATCHING
        other = await db.fetchone(
            "SELECT title_id, external_id FROM titles WHERE type = 'SERIES' AND series_status = 'ONGOING' AND title_id != 'ttl_1190' LIMIT 1"
        )
        if other:
            seed_prov._by_external[str(other["external_id"])].episodes.append(
                EpisodeDTO(
                    episode_id="ep_untracked_s09_e01",
                    season_number=9,
                    episode_number=1,
                    title="Игнор",
                    subtitle=None,
                    duration_sec=1800,
                    external_episode_id="ext_untracked_99",
                    available_audio=[AudioTrackDTO("Русская", "Русская", "DUB", "ru")],
                )
            )

        stats = await check_new_episodes_once(db, registry, ws_manager)
        assert stats["new_episodes_added"] == 1

        if other:
            ignored = await db.fetchone(
                "SELECT 1 FROM episodes WHERE episode_id = 'ep_untracked_s09_e01'"
            )
            assert ignored is None

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            home = await client.get("/api/web/v1/cinema/home")
            assert home.status_code == 200
            new_shelf = home.json()["new_episodes"]
            assert any(item["title_id"] == "ttl_1190" for item in new_shelf)


async def test_offline_cache_atomic_download_range_scan_and_24h_cleanup(tmp_path: Path) -> None:
    """Verify cache dir checks, low-disk guard, atomic MP4 caching, Priority #1 playback, Range 206, scan & 24h eviction."""
    sample_mp4_bytes = b"FTYPMP4_" + (b"A1B2C3D4" * 8000)  # ~64 KB deterministic payload

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("manifest.json"):
            return httpx.Response(
                200,
                json={
                    "id": "cache.test",
                    "name": "Cache Test Stremio",
                    "types": ["series"],
                    "catalogs": [{"type": "series", "id": "top", "name": "Top Series"}],
                    "resources": ["catalog", "meta", "stream"],
                },
            )
        if "/catalog/series/top.json" in url:
            return httpx.Response(
                200,
                json={
                    "metas": [
                        {
                            "id": "tt991100",
                            "type": "series",
                            "name": "Тест Кэш Сериал",
                            "releaseInfo": "2024",
                            "poster": "http://127.0.0.1/cache_poster.jpg",
                        }
                    ]
                },
            )
        if "/meta/series/tt991100.json" in url:
            return httpx.Response(
                200,
                json={
                    "meta": {
                        "id": "tt991100",
                        "type": "series",
                        "name": "Тест Кэш Сериал",
                        "videos": [
                            {"id": "tt991100:1:1", "season": 1, "episode": 1, "title": "Пилот"},
                            {"id": "tt991100:1:2", "season": 1, "episode": 2, "title": "Вторая"},
                        ],
                    }
                },
            )
        if "/stream/series/tt991100" in url:
            return httpx.Response(
                200,
                json={
                    "streams": [
                        {
                            "name": "Direct 1080p",
                            "title": "1080p Дубляж",
                            "url": "https://cdn-cache.example.invalid/ep1.mp4",
                        }
                    ]
                },
            )
        if url == "https://cdn-cache.example.invalid/ep1.mp4":
            return httpx.Response(
                200,
                content=sample_mp4_bytes,
                headers={"Content-Length": str(len(sample_mp4_bytes))},
            )
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        app = create_app(_make_cfg(tmp_path), http_client=mock_http)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                custom_dir = tmp_path / "sdcard_custom"
                chk = await client.post(
                    "/api/web/v1/cache/settings/check",
                    json={"media_cache_dir": str(custom_dir)},
                )
                assert chk.status_code == 200
                assert chk.json()["ok"] is True

                upd = await client.put(
                    "/api/web/v1/cache/settings",
                    json={"media_cache_dir": str(custom_dir), "min_free_gb": 0.1, "auto_cleanup_24h": True},
                )
                assert upd.status_code == 200
                assert upd.json()["media_cache_dir"] == str(custom_dir)

                # Add source and search -> open detail lazily
                await client.post(
                    "/api/web/v1/sources",
                    json={
                        "provider_key": "stremio_addon",
                        "name": "Cache Stremio",
                        "base_url": "https://cache-stremio.example.invalid/manifest.json",
                        "priority": 10,
                        "enabled": True,
                        "content_kinds": ["SERIES"],
                        "config": {},
                    },
                )
                search_res = await client.get("/api/web/v1/cinema/search", params={"q": "Тест"})
                # Also catalog browse fallback ensures card exists in transient store
                cat_res = await client.get("/api/web/v1/cinema/catalog", params={"kind": "SERIES", "page": 1})
                assert len(cat_res.json()["items"]) >= 1
                tid = cat_res.json()["items"][0]["title_id"]
                det = await client.get(f"/api/web/v1/cinema/titles/{tid}")
                assert det.status_code == 200
                eps = det.json()["seasons"][0]["episodes"]
                ep1_id = eps[0]["episode_id"]
                ep2_id = eps[1]["episode_id"]

                # Low disk space guard check: temporarily raise threshold absurdly high
                await app.state.offline_cache.update_settings(min_free_bytes=999 * 1024**3)
                fail_q = await client.post(
                    "/api/web/v1/cache/episodes",
                    json={"title_id": tid, "episode_id": ep1_id},
                )
                assert fail_q.status_code == 507

                # Restore safe 100 MB threshold and enqueue Episode 1 download
                await app.state.offline_cache.update_settings(min_free_bytes=100 * 1024 * 1024)
                q_resp = await client.post(
                    "/api/web/v1/cache/episodes",
                    json={"title_id": tid, "episode_id": ep1_id},
                )
                assert q_resp.status_code == 200

                # Wait briefly for single background worker to finish atomic rename
                for _ in range(30):
                    st_resp = await client.get("/api/web/v1/cache/status", params={"title_id": tid})
                    items = st_resp.json()["items"]
                    if items and items[0]["status"] == "READY":
                        break
                    await asyncio.sleep(0.05)

                assert items and items[0]["status"] == "READY"
                assert items[0]["size_bytes"] == len(sample_mp4_bytes)
                assert Path(items[0]["file_path"]).is_file()
                assert not Path(items[0]["file_path"] + ".part").exists()

                # Priority #1 playback resolves directly to /api/web/v1/cached-media/...
                play = await client.post(
                    "/api/web/v1/cinema/playback/resolve",
                    json={"title_id": tid, "episode_id": ep1_id},
                )
                assert play.status_code == 200
                pdata = play.json()
                assert pdata["is_cached"] is True
                assert f"/api/web/v1/cached-media/{ep1_id}" in pdata["stream_url"]

                # Test HTTP Range 206 partial content and 416 out-of-bounds
                rng = await client.get(
                    pdata["stream_url"], headers={"Range": "bytes=10-109"}
                )
                assert rng.status_code == 206
                assert rng.headers["accept-ranges"] == "bytes"
                assert rng.headers["content-range"] == f"bytes 10-109/{len(sample_mp4_bytes)}"
                assert rng.content == sample_mp4_bytes[10:110]

                bad_rng = await client.get(
                    pdata["stream_url"], headers={"Range": f"bytes={len(sample_mp4_bytes) + 10}-"}
                )
                assert bad_rng.status_code == 416

                # Manual SD card file adoption via scan
                manual_file = custom_dir / "Тест Кэш Сериал S01E02.mp4"
                manual_file.write_bytes(b"MANUAL_S01E02_DATA")
                scan_resp = await client.post("/api/web/v1/cache/scan")
                assert scan_resp.status_code == 200
                assert scan_resp.json()["adopted"] >= 1
                assert scan_resp.json()["ready_count"] >= 2

                # 85% completion stamps watched_at
                prog_resp = await client.post(
                    "/api/web/v1/cinema/progress",
                    json={
                        "title_id": tid,
                        "episode_id": ep1_id,
                        "position_sec": 860,
                        "duration_sec": 1000,
                    },
                )
                assert prog_resp.status_code == 200
                assert prog_resp.json()["is_completed"] is True

                row_after_85 = await app.state.db.fetchone(
                    "SELECT watched_at FROM cached_episodes WHERE episode_id = ?",
                    (ep1_id,),
                )
                assert row_after_85 is not None and row_after_85["watched_at"] is not None

                # Simulate >24h elapsed and trigger maintenance -> deletes file + DB row
                old_ts = to_iso_utc(utc_now() - timedelta(hours=25))
                await app.state.db.execute(
                    "UPDATE cached_episodes SET watched_at = ? WHERE episode_id = ?",
                    (old_ts, ep1_id),
                )
                maint = await run_maintenance_once(
                    app.state.db,
                    app.state.image_cache,
                    app.state.settings,
                    offline_cache=app.state.offline_cache,
                )
                assert maint["disk_evicted"] == 1
                assert not Path(items[0]["file_path"]).exists()
                # Ep 2 (unwatched manual file) remains intact
                assert manual_file.exists()
    finally:
        await mock_http.aclose()
