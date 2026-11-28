"""Tests for Proxy Profiles, Split-Routing (direct/proxy/auto_fallback, proxy_media),
Poster Disk LRU Cache (/api/web/v1/media/poster), Independent Streams Endpoint, and Startup Warmup.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.config import Settings
from app.core.proxy_router import (
    ProxyAwareHttpClient,
    ProxyClientManager,
    ProxyRoutePolicy,
    create_http_client,
    mask_proxy_url,
    validate_proxy_url,
)
from app.main import create_app
from app.media.poster_proxy import enforce_poster_lru_quota, optimize_poster_url
from app.providers.base import MediaTitleDTO
from app.services.catalog_harvester import CatalogHarvester

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# 1. Proxy Profiles CRUD, Masking & Test Endpoint
# ---------------------------------------------------------------------------


async def test_proxy_profiles_crud_masking_and_validation(client: httpx.AsyncClient, monkeypatch):
    # Invalid scheme rejected with 400
    r_bad = await client.post(
        "/api/web/v1/network/proxies",
        json={"name": "Bad Proxy", "proxy_url": "ftp://proxy.example:21"},
    )
    assert r_bad.status_code == 400

    # Create proxy with auth credentials -> response masks password
    r_create = await client.post(
        "/api/web/v1/network/proxies",
        json={
            "name": "NL SOCKS5",
            "proxy_url": "socks5://alice:s3cr3tPass@nl.proxy.example:1080",
            "is_default": True,
        },
    )
    assert r_create.status_code == 201, r_create.text
    created = r_create.json()["proxy"]
    proxy_id = created["id"]
    assert created["name"] == "NL SOCKS5"
    assert created["scheme"] == "socks5"
    assert created["has_auth"] is True
    assert created["is_default"] is True
    assert "s3cr3tPass" not in created["proxy_url"]
    assert "s3cr3tPass" not in created["proxy_url_masked"]
    assert "alice:***@nl.proxy.example:1080" in created["proxy_url_masked"]

    # List returns created proxy with masked credentials
    r_list = await client.get("/api/web/v1/network/proxies")
    assert r_list.status_code == 200
    items = r_list.json()["items"]
    assert any(p["id"] == proxy_id for p in items)
    assert all("s3cr3tPass" not in p["proxy_url"] for p in items)

    # Create second default proxy -> demotes first
    r_create2 = await client.post(
        "/api/web/v1/network/proxies",
        json={
            "name": "DE HTTP",
            "proxy_url": "http://127.0.0.1:8080",
            "is_default": True,
        },
    )
    assert r_create2.status_code == 201
    proxy_id2 = r_create2.json()["proxy"]["id"]

    items_after = (await client.get("/api/web/v1/network/proxies")).json()["items"]
    by_id = {p["id"]: p for p in items_after}
    assert by_id[proxy_id2]["is_default"] is True
    assert by_id[proxy_id]["is_default"] is False

    # PATCH proxy name & default
    r_patch = await client.patch(
        f"/api/web/v1/network/proxies/{proxy_id}",
        json={"name": "NL SOCKS5 Updated", "is_default": True},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["proxy"]["name"] == "NL SOCKS5 Updated"
    assert r_patch.json()["proxy"]["is_default"] is True

    # Test proxy endpoint with mocked connectivity check
    monkeypatch.setattr(
        "app.api.web_v1.network.test_proxy_connection",
        AsyncMock(
            return_value={
                "ok": True,
                "latency_ms": 84,
                "exit_ip": "185.220.101.5",
                "proxy_url_masked": "socks5://alice:***@nl.proxy.example:1080",
                "error": None,
            }
        ),
    )
    r_test = await client.post(
        "/api/web/v1/network/proxies/test",
        json={"proxy_id": proxy_id},
    )
    assert r_test.status_code == 200, r_test.text
    t_body = r_test.json()
    assert t_body["ok"] is True
    assert t_body["latency_ms"] == 84
    assert t_body["exit_ip"] == "185.220.101.5"

    # Delete proxy clears reference cleanly
    r_del = await client.delete(f"/api/web/v1/network/proxies/{proxy_id}")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True


# ---------------------------------------------------------------------------
# 2. ProxyAwareHttpClient & Split-Routing (trust_env=False, direct/proxy/auto_fallback)
# ---------------------------------------------------------------------------


async def test_proxy_aware_client_modes_and_auto_fallback():
    # Ensure create_http_client explicitly disables ambient OS/env proxy variables
    default_client = create_http_client()
    try:
        assert getattr(default_client, "_trust_env", False) is False
    finally:
        await default_client.aclose()

    direct_hits: list[str] = []
    proxy_hits: list[str] = []

    def direct_handler(req: httpx.Request) -> httpx.Response:
        direct_hits.append(str(req.url))
        if "blocked" in str(req.url):
            return httpx.Response(403, text="Geo-blocked")
        if "timeout" in str(req.url):
            raise httpx.ConnectTimeout("Direct connect timed out")
        return httpx.Response(200, json={"via": "direct"})

    def proxy_handler(req: httpx.Request) -> httpx.Response:
        proxy_hits.append(str(req.url))
        return httpx.Response(200, json={"via": "proxy"})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(direct_handler), trust_env=False) as d_cl,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_handler), trust_env=False) as p_cl,
    ):
        # direct mode -> never touches proxy
        c_direct = ProxyAwareHttpClient(
            direct_client=d_cl,
            proxy_client=p_cl,
            policy=ProxyRoutePolicy(proxy_mode="direct", proxy_url="socks5://127.0.0.1:1080"),
        )
        r1 = await c_direct.get("https://api.example/ok")
        assert r1.json() == {"via": "direct"}
        assert c_direct.last_route == "direct"
        assert len(proxy_hits) == 0

        # proxy mode -> always uses proxy
        c_proxy = ProxyAwareHttpClient(
            direct_client=d_cl,
            proxy_client=p_cl,
            policy=ProxyRoutePolicy(proxy_mode="proxy", proxy_url="socks5://127.0.0.1:1080"),
        )
        r2 = await c_proxy.get("https://api.example/ok")
        assert r2.json() == {"via": "proxy"}
        assert c_proxy.last_route == "proxy"

        # auto_fallback -> 200 direct stays direct, 403 or timeout falls back to proxy
        c_auto = ProxyAwareHttpClient(
            direct_client=d_cl,
            proxy_client=p_cl,
            policy=ProxyRoutePolicy(proxy_mode="auto_fallback", proxy_url="socks5://127.0.0.1:1080"),
        )
        r3 = await c_auto.get("https://api.example/ok")
        assert r3.json() == {"via": "direct"}
        assert c_auto.last_route == "direct"

        r4 = await c_auto.get("https://api.example/blocked")
        assert r4.json() == {"via": "proxy"}
        assert c_auto.last_route == "proxy"

        r5 = await c_auto.get("https://api.example/timeout")
        assert r5.json() == {"via": "proxy"}
        assert c_auto.last_route == "proxy"


# ---------------------------------------------------------------------------
# 3. Source Split-Routing & proxy_media Enforcement on /api/web/v1/stream/proxy
# ---------------------------------------------------------------------------


async def test_source_split_routing_and_proxy_media_on_stream_proxy(tmp_path: Path):
    direct_calls: list[str] = []
    proxy_calls: list[str] = []

    playlist_body = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nseg1.ts\n#EXT-X-ENDLIST\n"

    def direct_handler(req: httpx.Request) -> httpx.Response:
        direct_calls.append(str(req.url))
        return httpx.Response(
            200,
            text=playlist_body,
            headers={"content-type": "application/vnd.apple.mpegurl"},
        )

    def proxy_handler(req: httpx.Request) -> httpx.Response:
        proxy_calls.append(str(req.url))
        return httpx.Response(
            200,
            text=playlist_body,
            headers={"content-type": "application/vnd.apple.mpegurl"},
        )

    direct_http = httpx.AsyncClient(transport=httpx.MockTransport(direct_handler), trust_env=False)
    proxy_http = httpx.AsyncClient(transport=httpx.MockTransport(proxy_handler), trust_env=False)

    cfg = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
        harvester_enabled=False,
    )
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(cfg, http_client=direct_http)
    try:
        async with app.router.lifespan_context(app):
            app.state.proxy_manager = ProxyClientManager(
                direct_http,
                client_factory=lambda _url: proxy_http,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as ac:
                # 1. Create a proxy profile
                px = (
                    await ac.post(
                        "/api/web/v1/network/proxies",
                        json={"name": "Split Proxy", "proxy_url": "socks5://127.0.0.1:1080"},
                    )
                ).json()["proxy"]

                # 2. Pick a source and configure proxy_mode='proxy', proxy_media=False
                sources = (await ac.get("/api/web/v1/sources")).json()["sources"]
                source_id = sources[0]["source_id"]

                r_p1 = await ac.patch(
                    f"/api/web/v1/sources/{source_id}",
                    json={
                        "proxy_mode": "proxy",
                        "proxy_profile_id": px["id"],
                        "proxy_media": False,
                    },
                )
                assert r_p1.status_code == 200, r_p1.text
                assert r_p1.json()["proxy_mode"] == "proxy"
                assert r_p1.json()["proxy_profile_id"] == px["id"]
                assert r_p1.json()["proxy_media"] is False

                # Insert a cached HLS stream tied to that source
                db = app.state.db
                title_row = await db.fetchone("SELECT title_id FROM titles LIMIT 1")
                ep_row = await db.fetchone(
                    "SELECT episode_id FROM episodes WHERE title_id = ? LIMIT 1",
                    (title_row["title_id"],),
                )
                await db.execute(
                    """
                    INSERT OR REPLACE INTO stream_cache (
                        stream_id, title_id, episode_id, source_id, external_episode_id,
                        audio_label, studio_name, audio_type, format, resolution_height,
                        upstream_url, upstream_headers_json, expires_at, created_at, updated_at
                    ) VALUES (
                        'stm_split_1', ?, ?, ?, 'ext_ep_split',
                        'Дубляж', 'TestStudio', 'DUB', 'HLS', 1080,
                        'https://cdn.stream-test.example/master.m3u8', '{}', '2099-01-01T00:00:00Z',
                        '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
                    )
                    """,
                    (title_row["title_id"], ep_row["episode_id"], source_id),
                )

                # With proxy_media=False, video playlist MUST go directly (not via proxy)
                r_s1 = await ac.get(
                    "/api/web/v1/stream/proxy",
                    params={"stream_id": "stm_split_1", "path": "1080p.m3u8"},
                )
                assert r_s1.status_code == 200, r_s1.text
                assert len(direct_calls) == 1
                assert len(proxy_calls) == 0

                # Flip proxy_media=True -> video playlist MUST now route via proxy
                r_p2 = await ac.patch(
                    f"/api/web/v1/sources/{source_id}",
                    json={"proxy_media": True},
                )
                assert r_p2.status_code == 200
                assert r_p2.json()["proxy_media"] is True

                r_s2 = await ac.get(
                    "/api/web/v1/stream/proxy",
                    params={"stream_id": "stm_split_1", "path": "1080p.m3u8"},
                )
                assert r_s2.status_code == 200, r_s2.text
                assert len(proxy_calls) == 1
    finally:
        await direct_http.aclose()
        await proxy_http.aclose()


# ---------------------------------------------------------------------------
# 4. Poster Disk LRU Cache (/api/web/v1/media/poster) & Quota Eviction
# ---------------------------------------------------------------------------


async def test_poster_disk_cache_w342_ssrf_proxy_fallback_and_lru(tmp_path: Path):
    # Pure URL optimization & LRU eviction checks
    assert (
        optimize_poster_url("https://image.tmdb.org/t/p/original/abc123.jpg")
        == "https://image.tmdb.org/t/p/w342/abc123.jpg"
    )
    assert (
        optimize_poster_url("https://image.tmdb.org/t/p/w780/abc123.jpg", size="w500")
        == "https://image.tmdb.org/t/p/w500/abc123.jpg"
    )
    assert (
        optimize_poster_url("https://shikimori.io/system/animes/original/1.jpg")
        == "https://shikimori.io/system/animes/original/1.jpg"
    )

    lru_dir = tmp_path / "lru_test"
    lru_dir.mkdir()
    now = time.time()
    for idx, age in enumerate((300, 200, 100)):
        f = lru_dir / f"p{idx}.jpg"
        f.write_bytes(b"\xff\xd8\xff" + b"x" * 997)  # 1000 bytes each
        os.utime(f, (now - age, now - age))
    evicted = enforce_poster_lru_quota(lru_dir, max_bytes=2000)
    assert evicted == 1
    assert not (lru_dir / "p0.jpg").exists()
    assert (lru_dir / "p1.jpg").exists()
    assert (lru_dir / "p2.jpg").exists()

    # End-to-end /api/web/v1/media/poster test: MISS -> HIT, w342 rewrite, SSRF block, proxy fallback
    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 64
    direct_seen: list[str] = []
    proxy_seen: list[str] = []

    def direct_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        direct_seen.append(url)
        if "blocked-cdn.example" in url:
            return httpx.Response(403, text="Blocked")
        return httpx.Response(200, content=jpeg_bytes, headers={"content-type": "image/jpeg"})

    def proxy_handler(req: httpx.Request) -> httpx.Response:
        proxy_seen.append(str(req.url))
        return httpx.Response(200, content=jpeg_bytes, headers={"content-type": "image/jpeg"})

    direct_http = httpx.AsyncClient(transport=httpx.MockTransport(direct_handler), trust_env=False)
    proxy_http = httpx.AsyncClient(transport=httpx.MockTransport(proxy_handler), trust_env=False)

    cfg = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
        harvester_enabled=False,
    )
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(cfg, http_client=direct_http)
    try:
        async with app.router.lifespan_context(app):
            app.state.proxy_manager = ProxyClientManager(
                direct_http,
                client_factory=lambda _url: proxy_http,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as ac:
                # SSRF loopback URL must be blocked with 403
                r_ssrf = await ac.get(
                    "/api/web/v1/media/poster",
                    params={"url": "http://127.0.0.1/secret.jpg"},
                )
                assert r_ssrf.status_code == 403

                # TMDB original URL is rewritten to w342, cached on disk (MISS -> HIT)
                tmdb_url = "https://image.tmdb.org/t/p/original/poster_frieren.jpg"
                r1 = await ac.get("/api/web/v1/media/poster", params={"url": tmdb_url})
                assert r1.status_code == 200, r1.text
                assert r1.headers.get("x-poster-cache") == "MISS"
                assert "max-age=604800" in (r1.headers.get("cache-control") or "")
                assert r1.content == jpeg_bytes
                assert direct_seen[-1] == "https://image.tmdb.org/t/p/w342/poster_frieren.jpg"

                # Second request hits disk cache without calling upstream again
                prev_calls = len(direct_seen)
                r2 = await ac.get("/api/web/v1/media/poster", params={"url": tmdb_url})
                assert r2.status_code == 200
                assert r2.headers.get("x-poster-cache") == "HIT"
                assert len(direct_seen) == prev_calls

                # Register default proxy -> blocked CDN falls back to proxy automatically
                await ac.post(
                    "/api/web/v1/network/proxies",
                    json={
                        "name": "Poster Fallback",
                        "proxy_url": "socks5://127.0.0.1:1080",
                        "is_default": True,
                    },
                )
                r3 = await ac.get(
                    "/api/web/v1/media/poster",
                    params={"url": "https://blocked-cdn.example/cover.jpg"},
                )
                assert r3.status_code == 200, r3.text
                assert r3.content == jpeg_bytes
                assert len(proxy_seen) == 1
    finally:
        await direct_http.aclose()
        await proxy_http.aclose()


# ---------------------------------------------------------------------------
# 5. Independent Streams Endpoint & Startup Warmup (<300 titles)
# ---------------------------------------------------------------------------


async def test_title_streams_endpoint_and_startup_warmup(client: httpx.AsyncClient, app_instance, monkeypatch):
    db = app_instance.state.db
    title_row = await db.fetchone("SELECT title_id FROM titles LIMIT 1")
    assert title_row is not None
    tid = str(title_row["title_id"])

    r_streams = await client.get(f"/api/web/v1/cinema/titles/{tid}/streams")
    assert r_streams.status_code == 200, r_streams.text
    s_body = r_streams.json()
    assert s_body["title_id"] == tid
    assert isinstance(s_body["available_studios"], list)
    assert isinstance(s_body["seasons"], list)
    assert "match_info" in s_body

    # Test startup warmup runs when title count < threshold and skips when >= threshold
    harvester: CatalogHarvester = app_instance.state.catalog_harvester
    harvester.settings.startup_warmup_threshold = 300
    harvester.settings.startup_warmup_pages = 2

    # Ensure a non-seed_demo catalog source exists
    await db.execute(
        """
        INSERT OR IGNORE INTO sources (
            source_id, name, provider_key, base_url, content_kinds_json,
            enabled, priority, sync_interval_min, config_json, cookies_status,
            created_at, updated_at
        ) VALUES (
            'src_warmup_tmdb', 'TMDB Warmup', 'tmdb_catalog', NULL,
            '["MOVIE","SERIES"]', 1, 10, 360, '{}', 'OK',
            '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
        )
        """
    )
    tmdb_prov = app_instance.state.provider_registry.get("tmdb_catalog")
    assert tmdb_prov is not None

    warmup_dto = MediaTitleDTO(
        title_id="ttl_warmup_fresh_1",
        type="MOVIE",
        content_kind="MOVIE",
        title="Свежий Фильм Разогрева",
        original_title="Fresh Warmup Movie",
        year=2025,
        duration_minutes=110,
        seasons_count=0,
        country_label="США",
        genres_label="Фантастика",
        rating=8.2,
        short_tagline="Старт",
        short_description="Фильм из стартового прогрева каталога",
        series_status="RELEASED",
        external_id="movie:777001",
        original_language="en",
        release_date="2025-02-01",
        vote_count=500,
        popularity=40.0,
    )
    fetch_mock = AsyncMock(return_value=[warmup_dto])
    monkeypatch.setattr(tmdb_prov, "fetch_catalog", fetch_mock)

    indexed = await harvester.run_startup_warmup()
    assert indexed >= 1
    assert fetch_mock.await_count >= 1
    saved = await db.fetchone("SELECT title_id FROM titles WHERE title_id = 'ttl_warmup_fresh_1'")
    assert saved is not None

    # When threshold is already satisfied, warmup skips completely
    fetch_mock.reset_mock()
    harvester.settings.startup_warmup_threshold = 1
    skipped = await harvester.run_startup_warmup()
    assert skipped == 0
    assert fetch_mock.await_count == 0
