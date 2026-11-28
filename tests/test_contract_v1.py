"""Contract tests covering all REST endpoints in BACKEND_CONTRACT.md, ETag/304, and media."""
from __future__ import annotations

import io
from pathlib import Path

from PIL import Image

from app.core.beacon_bridge import beacon_bridge
from tests.conftest import register_tv_device


async def test_health_endpoints_and_pairing_flag(client):
    r1 = await client.get("/health")
    r2 = await client.get("/api/v1/health")
    assert r1.status_code == 200
    assert r2.status_code == 200
    for body in (r1.json(), r2.json()):
        assert body["status"] == "ok"
        assert body["service"] == "beacon"
        assert body["api_version"] == "1.0"
        assert body["healthcheck_url"] == "/api/v1/health"
        assert body["server_time"].endswith("Z")
        assert body["pairing_required"] is False

    # Enable pairing PIN via beacon_bridge
    beacon_bridge.set_secret_override("PAIRING_PIN", "4829")
    r3 = await client.get("/api/v1/health")
    assert r3.json()["pairing_required"] is True

    bad_reg = await client.post(
        "/api/v1/devices/register",
        json={
            "device_id": "tv-pin-test",
            "device_name": "TV",
            "profile_id": "prof_grandma_01",
            "pairing_pin": "0000",
        },
    )
    assert bad_reg.status_code == 401
    assert bad_reg.json()["error"]["code"] == "INVALID_PAIRING_PIN"

    ok_reg = await client.post(
        "/api/v1/devices/register",
        json={
            "device_id": "tv-pin-test",
            "device_name": "TV",
            "profile_id": "prof_grandma_01",
            "pairing_pin": "4829",
        },
    )
    assert ok_reg.status_code == 200
    assert ok_reg.json()["device_token"].startswith("bcn_dev_")


async def test_sqlite_pragmas_enforced(app_instance):
    db = app_instance.state.db
    jm = await db.fetchone("PRAGMA journal_mode;")
    fk = await db.fetchone("PRAGMA foreign_keys;")
    bt = await db.fetchone("PRAGMA busy_timeout;")
    assert str(jm[0]).lower() == "wal"
    assert int(fk[0]) == 1
    assert int(bt[0]) == 5000


async def test_profiles_and_auth_guards(client):
    resp = await client.get("/api/v1/profiles")
    assert resp.status_code == 200
    profiles = resp.json()["profiles"]
    ids = {p["profile_id"] for p in profiles}
    assert "prof_grandma_01" in ids
    assert "prof_main_web" in ids

    # Protected route without auth headers -> unified 401 envelope
    unauth = await client.get("/api/v1/home")
    assert unauth.status_code == 401
    err = unauth.json()["error"]
    assert {"code", "message", "retryable", "retry_after_sec"} <= set(err.keys())


async def test_home_etag_304_and_stop_filters(client):
    _reg, headers = await register_tv_device(client)
    resp = await client.get("/api/v1/home", headers=headers)
    assert resp.status_code == 200
    etag = resp.headers.get("etag")
    assert etag is not None

    body = resp.json()
    assert body["snapshot_version"]
    assert body["server_time"].endswith("Z")
    assert body["onboarding_required"] is True
    assert 2 <= len(body["shelves"]) <= 3

    all_home_ids: set[str] = set()
    for shelf in body["shelves"]:
        assert 1 <= len(shelf["items"]) <= 7
        for card in shelf["items"]:
            all_home_ids.add(card["title_id"])
            assert card["poster_url"].startswith("/media/posters/")

    # Horror/Gore stop-filtered title and web_full anime/donghua MUST NOT appear on senior_tv
    assert "ttl_8801" not in all_home_ids
    assert "ttl_9001" not in all_home_ids
    assert "ttl_9101" not in all_home_ids

    # Conditional ETag request -> 304 Not Modified
    cached = await client.get(
        "/api/v1/home",
        headers={**headers, "If-None-Match": etag},
    )
    assert cached.status_code == 304
    assert cached.headers.get("etag") == etag


async def test_movie_episode_id_invariant_and_title_details(client):
    _reg, headers = await register_tv_device(client)

    # Movie detail: strict ep_<title_id>_movie invariant
    movie_resp = await client.get("/api/v1/titles/ttl_5501", headers=headers)
    assert movie_resp.status_code == 200
    movie = movie_resp.json()
    assert movie["type"] == "MOVIE"
    assert movie["seasons"] == []
    assert movie["primary_action"]["episode_id"] == "ep_ttl_5501_movie"
    assert movie["primary_action"]["season_number"] == 0
    assert movie["primary_action"]["episode_number"] == 0
    assert movie["poster_url"].startswith("/media/posters/")
    assert movie["backdrop_url"].startswith("/media/backdrops/")

    # Series detail + season episodes
    series_resp = await client.get("/api/v1/titles/ttl_1042", headers=headers)
    assert series_resp.status_code == 200
    series = series_resp.json()
    assert series["type"] == "SERIES"
    assert len(series["seasons"]) == 2
    assert series["primary_action"]["episode_id"] == "ep_1042_s01_e01"

    eps_resp = await client.get(
        "/api/v1/titles/ttl_1042/seasons/2/episodes", headers=headers
    )
    assert eps_resp.status_code == 200
    eps_body = eps_resp.json()
    assert eps_body["season_number"] == 2
    assert eps_body["total_seasons"] == 2
    assert len(eps_body["episodes"]) == 5
    assert eps_body["episodes"][0]["episode_id"] == "ep_1042_s02_e01"


async def test_playback_resolve_and_cross_season_transition(client):
    _reg, headers = await register_tv_device(client)

    # 1. Movie resolve
    r_movie = await client.post(
        "/api/v1/playback/resolve",
        headers=headers,
        json={
            "title_id": "ttl_5501",
            "episode_id": "ep_ttl_5501_movie",
            "max_height": 1080,
            "preferred_format": "HLS",
            "force_refresh": False,
            "is_rewatch": False,
        },
    )
    assert r_movie.status_code == 200
    m = r_movie.json()
    assert m["episode_id"] == "ep_ttl_5501_movie"
    assert m["stream_url"].startswith("/proxy/hls/")
    assert m["fallback_url"].startswith("/proxy/hls/")
    assert m["resolution_height"] == 1080
    assert m["is_series_finale"] is True
    assert m["next_episode"] is None

    # 2. Cross-season transition S1E3 -> S2E1
    r_s1_end = await client.post(
        "/api/v1/playback/resolve",
        headers={**headers, "X-Client-Capabilities": "codec=avc;max_h=720;webp=1;audio=aac2"},
        json={
            "title_id": "ttl_1042",
            "episode_id": "ep_1042_s01_e03",
            "max_height": 1080,
            "preferred_format": "HLS",
            "force_refresh": False,
            "is_rewatch": False,
        },
    )
    assert r_s1_end.status_code == 200
    s1 = r_s1_end.json()
    # Capabilities capped height to 720p
    assert s1["resolution_height"] == 720
    assert s1["is_season_finale"] is True
    assert s1["is_series_finale"] is False
    assert s1["next_episode"]["episode_id"] == "ep_1042_s02_e01"
    assert s1["next_episode"]["is_new_season_transition"] is True


async def test_catalog_config_etag_items_and_cyrillic_search(client):
    _reg, tv_headers = await register_tv_device(client, profile_id="prof_grandma_01")
    _reg2, web_headers = await register_tv_device(
        client, device_id="web-pc-01", profile_id="prof_main_web"
    )

    cfg = await client.get("/api/v1/catalog/config", headers=tv_headers)
    assert cfg.status_code == 200
    cfg_etag = cfg.headers.get("etag")
    assert cfg_etag is not None
    cfg_body = cfg.json()
    assert 5 <= len(cfg_body["tabs"]) <= 6
    assert len(cfg_body["toggles"]) == 3

    cfg_304 = await client.get(
        "/api/v1/catalog/config",
        headers={**tv_headers, "If-None-Match": cfg_etag},
    )
    assert cfg_304.status_code == 304

    items_resp = await client.get(
        "/api/v1/catalog/items",
        params={"tab_id": "detectives", "completed_only": "true", "high_rating": "true", "limit": 24},
        headers=tv_headers,
    )
    assert items_resp.status_code == 200
    det_ids = {i["title_id"] for i in items_resp.json()["items"]}
    assert "ttl_3011" in det_ids  # Мисс Марпл (COMPLETED, 8.2)
    assert "ttl_1042" not in det_ids  # Тайны следствия (ONGOING)
    assert "ttl_8801" not in det_ids  # Horror stop-filter

    # Search < 2 chars -> 400
    short_q = await client.get("/api/v1/search", params={"q": "а"}, headers=tv_headers)
    assert short_q.status_code == 400
    assert short_q.json()["error"]["code"] == "QUERY_TOO_SHORT"

    # Cyrillic case-insensitive search (UPPERCASE query matches mixed-case Cyrillic)
    cyr = await client.get("/api/v1/search", params={"q": "СЛЕДСТВИЯ"}, headers=tv_headers)
    assert cyr.status_code == 200
    assert any(i["title_id"] == "ttl_1042" for i in cyr.json()["items"])

    # Stop-filtered title hidden from search on senior_tv
    stopped = await client.get("/api/v1/search", params={"q": "кошмар"}, headers=tv_headers)
    assert stopped.status_code == 200
    assert stopped.json()["items"] == []

    # Anime searchable on web_full via Romaji, NOT on senior_tv
    anime_tv = await client.get("/api/v1/search", params={"q": "Frieren"}, headers=tv_headers)
    assert anime_tv.json()["items"] == []
    anime_web = await client.get("/api/v1/search", params={"q": "Frieren"}, headers=web_headers)
    assert any(i["title_id"] == "ttl_9001" for i in anime_web.json()["items"])


async def test_tv_channels_etag_and_stats_sorting(client):
    _reg, headers = await register_tv_device(client)
    resp = await client.get("/api/v1/tv/channels", headers=headers)
    assert resp.status_code == 200
    etag = resp.headers.get("etag")
    assert etag is not None
    body = resp.json()
    assert len(body["categories"]) >= 4
    assert len(body["channels"]) >= 5
    first_ch = body["channels"][0]
    assert first_ch["logo_url"].startswith("/media/channels/")
    assert first_ch["stream_url"].startswith("/proxy/tv/")

    # 304 Not Modified
    r304 = await client.get(
        "/api/v1/tv/channels", headers={**headers, "If-None-Match": etag}
    )
    assert r304.status_code == 304

    # Watch ch_08 heavily -> ch_08 rises to top and busts ETag
    sync = await client.post(
        "/api/v1/sync/events",
        headers=headers,
        json={
            "batch_id": "bat_tv_1",
            "events": [
                {
                    "event_id": "evt_tv_01",
                    "event_type": "TV_CHANNEL_WATCHED",
                    "client_timestamp": "2026-11-26T19:00:00Z",
                    "payload": {"channel_id": "ch_08", "watched_sec": 3600},
                }
            ],
        },
    )
    assert sync.status_code == 200

    resp2 = await client.get(
        "/api/v1/tv/channels", headers={**headers, "If-None-Match": etag}
    )
    assert resp2.status_code == 200
    assert resp2.json()["channels"][0]["channel_id"] == "ch_08"


async def test_webp_image_dimensions_headers_and_lru_eviction(client, app_instance, tmp_path: Path):
    _reg, headers = await register_tv_device(client)
    detail = (await client.get("/api/v1/titles/ttl_5501", headers=headers)).json()
    tv_data = (await client.get("/api/v1/tv/channels", headers=headers)).json()

    poster_resp = await client.get(detail["poster_url"])
    assert poster_resp.status_code == 200
    assert "immutable" in poster_resp.headers["cache-control"]
    with Image.open(io.BytesIO(poster_resp.content)) as im:
        assert im.format == "WEBP"
        assert im.size == (240, 360)
        assert im.mode == "RGB"

    backdrop_resp = await client.get(detail["backdrop_url"])
    assert backdrop_resp.status_code == 200
    with Image.open(io.BytesIO(backdrop_resp.content)) as im:
        assert im.format == "WEBP"
        assert im.size == (640, 360)
        assert im.mode == "RGB"

    ch_logo_resp = await client.get(tv_data["channels"][0]["logo_url"])
    assert ch_logo_resp.status_code == 200
    with Image.open(io.BytesIO(ch_logo_resp.content)) as im:
        assert im.format == "WEBP"
        assert im.size == (160, 160)
        assert im.mode == "RGB"

    # Path traversal blocked
    trav = await client.get("/media/posters/..%2F..%2Fetc%2Fpasswd")
    assert trav.status_code in (400, 404)

    # Process an RGBA PNG source -> drops alpha and outputs exact 240x360 RGB WebP
    rgba_src = tmp_path / "src_rgba.png"
    Image.new("RGBA", (800, 1200), (200, 100, 50, 128)).save(rgba_src, format="PNG")
    image_cache = app_instance.state.image_cache
    db = app_instance.state.db
    rel_out = await image_cache.process_local_file(db, rgba_src, "test_rgba", "poster")
    out_resp = await client.get(rel_out)
    assert out_resp.status_code == 200
    with Image.open(io.BytesIO(out_resp.content)) as im:
        assert im.size == (240, 360)
        assert im.mode == "RGB"

    # LRU eviction with tiny quota evicts oldest files
    evicted = await image_cache.enforce_lru_quota(db, quota_bytes=1024)
    assert evicted > 0
