"""Stage 4 tests: Web API (/api/web/v1/*), CURATOR_PIN auth, Curator Remote, PC Cinema & SPA fallback."""
from __future__ import annotations

from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from app.core.beacon_bridge import beacon_bridge
from app.core.config import Settings
from app.main import create_app
from tests.conftest import register_tv_device


async def test_curator_pin_optional_auth_cookie_and_logout(client):
    # Without CURATOR_PIN secret -> open in LAN mode
    beacon_bridge.clear_secret_overrides()
    r = await client.get("/api/web/v1/auth/status")
    assert r.status_code == 200
    assert r.json() == {"pin_required": False, "authenticated": True}

    r_dev = await client.get("/api/web/v1/devices")
    assert r_dev.status_code == 200

    # With CURATOR_PIN configured -> gates all /api/web/v1/* routes behind signed HttpOnly cookie
    beacon_bridge.set_secret_override("CURATOR_PIN", "4829")
    try:
        r_status = await client.get("/api/web/v1/auth/status")
        assert r_status.json() == {"pin_required": True, "authenticated": False}

        r_blocked = await client.get("/api/web/v1/devices")
        assert r_blocked.status_code == 401
        assert r_blocked.json()["error"]["code"] == "WEB_AUTH_REQUIRED"

        r_wrong = await client.post("/api/web/v1/auth/login", json={"pin": "0000"})
        assert r_wrong.status_code == 401
        assert r_wrong.json()["error"]["code"] == "INVALID_PIN"

        r_ok = await client.post("/api/web/v1/auth/login", json={"pin": "4829"})
        assert r_ok.status_code == 200
        assert r_ok.json() == {"pin_required": True, "authenticated": True}
        set_cookie = r_ok.headers.get("set-cookie", "").lower()
        assert "beacon_web_session=" in set_cookie
        assert "httponly" in set_cookie

        # Authenticated session can access protected endpoints
        r_after = await client.get("/api/web/v1/devices")
        assert r_after.status_code == 200

        r_out = await client.post("/api/web/v1/auth/logout")
        assert r_out.status_code == 200
        r_blocked_again = await client.get("/api/web/v1/devices")
        assert r_blocked_again.status_code == 401
    finally:
        beacon_bridge.clear_secret_overrides()


def test_curator_ws_remote_play_pin_sync_and_live_state(tmp_path: Path):
    settings = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
    )
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(settings)

    with TestClient(app) as tc:
        reg = tc.post(
            "/api/v1/devices/register",
            json={
                "device_id": "tv-living-room",
                "device_name": "Гостиная ТВ",
                "profile_id": "prof_grandma_01",
            },
        )
        assert reg.status_code == 200
        token = reg.json()["device_token"]
        tv_headers = {
            "X-Device-Id": "tv-living-room",
            "X-Device-Token": token,
            "X-Profile-Id": "prof_grandma_01",
            "X-Client-Version": "1.0.0",
        }

        with tc.websocket_connect(
            "/ws/v1/device/tv-living-room?profile_id=prof_grandma_01",
            headers={"X-Device-Token": token},
        ) as ws:
            # TV pushes live state
            ws.send_json(
                {
                    "type": "DEVICE_STATE",
                    "ts": "2026-11-26T20:00:00Z",
                    "payload": {
                        "state": "NOW_PLAYING",
                        "title_id": "ttl_1042",
                        "title_name": "Тайны следствия",
                        "season_number": 1,
                        "episode_number": 2,
                        "position_sec": 620,
                        "duration_sec": 2880,
                    },
                }
            )
            ws.send_json({"type": "PING", "ts": "2026-11-26T20:00:01Z"})
            assert ws.receive_json()["type"] == "PONG"

            # 1. GET /api/web/v1/devices shows online + live_state
            devs = tc.get("/api/web/v1/devices").json()["devices"]
            assert len(devs) == 1
            assert devs[0]["ws_connected"] is True
            assert devs[0]["live_state"]["title_name"] == "Тайны следствия"
            assert devs[0]["live_state"]["position_sec"] == 620

            # 2. POST remote-play -> TV receives REMOTE_PLAY over WS
            rp = tc.post(
                "/api/web/v1/devices/tv-living-room/remote-play",
                json={"title_id": "ttl_5501", "force_interrupt": True},
            )
            assert rp.status_code == 200
            rp_body = rp.json()
            assert rp_body["delivered"] is True
            assert rp_body["episode_id"] == "ep_ttl_5501_movie"
            ws_msg = ws.receive_json()
            assert ws_msg["type"] == "REMOTE_PLAY"
            assert ws_msg["payload"]["title_id"] == "ttl_5501"

            # 3. POST pin -> persists in pinned_items, pushes PIN_TO_TOP, shows on /api/v1/home
            pin_resp = tc.post(
                "/api/web/v1/devices/tv-living-room/pin",
                json={"title_id": "ttl_5501", "badge_text": "Посмотри вечером", "ttl_hours": 12},
            )
            assert pin_resp.status_code == 200
            assert pin_resp.json()["delivered"] is True
            ws_pin = ws.receive_json()
            assert ws_pin["type"] == "PIN_TO_TOP"

            home = tc.get("/api/v1/home", headers=tv_headers).json()
            assert home["pinned_item"]["card"]["title_id"] == "ttl_5501"
            assert home["pinned_item"]["badge_text"] == "Посмотри вечером"

            # 4. POST sync -> pushes SYNC_NOW
            sync_r = tc.post("/api/web/v1/devices/tv-living-room/sync", json={"scopes": ["HOME"]})
            assert sync_r.status_code == 200
            assert sync_r.json()["delivered"] is True
            assert ws.receive_json()["type"] == "SYNC_NOW"


async def test_curator_mark_watched_onboarding_reset_sources_and_iptv(client, app_instance):
    _reg, tv_headers = await register_tv_device(client)
    db = app_instance.state.db

    # 1. Partial mark-watched (Season 1 Episode 2 of ttl_1042) with LIKED rating
    mw = await client.post(
        "/api/web/v1/profiles/prof_grandma_01/mark-watched",
        json={
            "title_id": "ttl_1042",
            "mark_full_title": False,
            "up_to_season": 1,
            "up_to_episode": 2,
            "rating": "LIKED",
        },
    )
    assert mw.status_code == 200, mw.text
    mw_body = mw.json()
    assert mw_body["marked_episodes_count"] == 2
    assert mw_body["watch_state"] == "IN_PROGRESS"
    assert mw_body["next_episode_id"] == "ep_1042_s01_e03"

    # Verify CURATOR_ADMIN progress_overrides returned to TV outbox sync
    sync_r = await client.post(
        "/api/v1/sync/events",
        headers=tv_headers,
        json={"batch_id": "bat_chk_ovr", "events": []},
    )
    assert sync_r.status_code == 200
    overrides = sync_r.json()["progress_overrides"]
    assert any(
        o["title_id"] == "ttl_1042" and o["source"] == "CURATOR_ADMIN" for o in overrides
    )

    # 2. Onboarding reset
    await db.execute(
        "UPDATE profiles SET onboarding_completed = 1 WHERE profile_id = 'prof_grandma_01'"
    )
    rst = await client.post("/api/web/v1/profiles/prof_grandma_01/onboarding/reset")
    assert rst.status_code == 200
    assert rst.json()["onboarding_completed"] is False

    # 3. Sources list & patch
    srcs = (await client.get("/api/web/v1/sources")).json()["sources"]
    assert len(srcs) >= 1
    src_id = srcs[0]["source_id"]
    patched = await client.patch(
        f"/api/web/v1/sources/{src_id}",
        json={"priority": 42, "cookies_status": "EXPIRED"},
    )
    assert patched.status_code == 200
    assert patched.json()["priority"] == 42
    assert patched.json()["cookies_status"] == "EXPIRED"

    # 4. IPTV M3U playlist upload via text + multipart file + channel patch + delete
    m3u_sample = (
        "#EXTM3U\n"
        '#EXTINF:-1 tvg-id="test_ch_1" group-title="Кино",Тест Кино HD\n'
        "https://93.184.216.34/live/test_kino.m3u8\n"
    )
    pl_create = await client.post(
        "/api/web/v1/tv/playlists",
        json={"name": "Домашний M3U", "m3u_text": m3u_sample},
    )
    assert pl_create.status_code == 200, pl_create.text
    pl_id = pl_create.json()["playlist_id"]
    assert pl_create.json()["channels_imported"] == 1

    # Multipart file upload also works
    pl_file = await client.post(
        "/api/web/v1/tv/playlists",
        data={"name": "Загруженный файл"},
        files={"file": ("list.m3u8", m3u_sample.encode("utf-8"), "audio/x-mpegurl")},
    )
    assert pl_file.status_code == 200
    pl_file_id = pl_file.json()["playlist_id"]

    # Patch channel category & fallback_url
    ch_list = (await client.get("/api/web/v1/tv/channels")).json()["channels"]
    target_ch = next(c for c in ch_list if c["playlist_id"] == pl_id)
    ch_patch = await client.patch(
        f"/api/web/v1/tv/channels/{target_ch['channel_id']}",
        json={
            "enabled": False,
            "category_id": "educational",
            "fallback_url_upstream": "https://93.184.216.34/live/backup.m3u8",
        },
    )
    assert ch_patch.status_code == 200
    assert ch_patch.json()["enabled"] is False
    assert ch_patch.json()["category_id"] == "educational"

    # Delete playlists
    assert (await client.delete(f"/api/web/v1/tv/playlists/{pl_id}")).status_code == 200
    assert (await client.delete(f"/api/web/v1/tv/playlists/{pl_file_id}")).status_code == 200


async def test_pc_cinema_worlds_calendar_lists_studio_preference_and_progress(client, app_instance):
    # 1. Home & Worlds
    home = (await client.get("/api/web/v1/cinema/home")).json()
    assert home["profile_id"] == "prof_main_web"
    world_kinds = {w["kind"] for w in home["worlds"]}
    assert {"ANIME", "DONGHUA", "DORAMA", "MOVIE", "SERIES"}.issubset(world_kinds)

    # 2. Catalog world filtering + Cyrillic/romaji search
    anime_cat = (await client.get("/api/web/v1/cinema/catalog?kind=ANIME")).json()
    assert anime_cat["total"] >= 1
    assert all(item["content_kind"] == "ANIME" for item in anime_cat["items"])
    anime_item = anime_cat["items"][0]

    donghua_cat = (await client.get("/api/web/v1/cinema/catalog?kind=DONGHUA&status=ONGOING")).json()
    assert donghua_cat["total"] >= 1
    assert all(
        i["content_kind"] == "DONGHUA" and i["series_status"] == "ONGOING"
        for i in donghua_cat["items"]
    )

    # Search by Cyrillic substring (case-insensitive)
    search_ru = (await client.get("/api/web/v1/cinema/catalog?q=фрирен")).json()
    assert search_ru["total"] >= 1

    # 3. Ongoing calendar (days 1..7 + new_episodes)
    cal = (await client.get("/api/web/v1/cinema/calendar")).json()
    assert len(cal["days"]) == 7
    scheduled_total = sum(len(d["items"]) for d in cal["days"])
    assert scheduled_total >= 1
    assert len(cal["new_episodes"]) >= 1

    # 4. User list status update + filtering by list_status
    list_upd = await client.patch(
        f"/api/web/v1/cinema/titles/{anime_item['title_id']}/list",
        json={"list_status": "PLANNED"},
    )
    assert list_upd.status_code == 200
    assert list_upd.json()["web_list_status"] == "PLANNED"

    planned_cat = (await client.get("/api/web/v1/cinema/catalog?list_status=PLANNED")).json()
    assert any(i["title_id"] == anime_item["title_id"] for i in planned_cat["items"])

    # 5. Title detail & playback resolve with explicit studio preference persistence
    detail = (await client.get(f"/api/web/v1/cinema/titles/{anime_item['title_id']}")).json()
    first_ep = detail["seasons"][0]["episodes"][0]
    assert len(detail["available_studios"]) >= 2
    chosen_studio = detail["available_studios"][1]

    res1 = await client.post(
        "/api/web/v1/cinema/playback/resolve",
        json={
            "title_id": anime_item["title_id"],
            "episode_id": first_ep["episode_id"],
            "studio_name": chosen_studio["studio_name"],
            "audio_type": chosen_studio["audio_type"],
            "max_height": 720,
        },
    )
    assert res1.status_code == 200, res1.text
    b1 = res1.json()
    assert b1["selected_studio"] == chosen_studio["studio_name"]
    assert b1["resolution_height"] == 720

    # Subsequent resolve WITHOUT explicit studio_name remembers preferred studio for ANIME!
    res2 = await client.post(
        "/api/web/v1/cinema/playback/resolve",
        json={
            "title_id": anime_item["title_id"],
            "episode_id": first_ep["episode_id"],
            "max_height": 1080,
        },
    )
    assert res2.status_code == 200
    assert res2.json()["selected_studio"] == chosen_studio["studio_name"]

    # 6. Save web progress -> stored in shared watch_progress with source='WEB_CLIENT'
    prog = await client.post(
        "/api/web/v1/cinema/progress",
        json={
            "title_id": anime_item["title_id"],
            "episode_id": first_ep["episode_id"],
            "position_sec": 345,
            "duration_sec": 1440,
        },
    )
    assert prog.status_code == 200
    assert prog.json()["source"] == "WEB_CLIENT"

    db_row = await app_instance.state.db.fetchone(
        """
        SELECT position_sec, source FROM watch_progress
        WHERE profile_id = 'prof_main_web' AND title_id = ? AND episode_id = ?
        """,
        (anime_item["title_id"], first_ep["episode_id"]),
    )
    assert db_row is not None
    assert int(db_row["position_sec"]) == 345
    assert str(db_row["source"]) == "WEB_CLIENT"


async def test_spa_static_serving_fallback_and_reserved_api_404(tmp_path: Path):
    # 1. Server starts cleanly even when web/dist does NOT exist
    missing_dist = tmp_path / "nonexistent_dist"
    cfg_no_dist = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data_nodist",
        tmp_dir=tmp_path / "tmp_nodist",
        web_dist_dir=missing_dist,
        seed_demo_on_startup=False,
    )
    cfg_no_dist.tmp_dir.mkdir(parents=True, exist_ok=True)
    app_nodist = create_app(cfg_no_dist)
    async with app_nodist.router.lifespan_context(app_nodist):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_nodist), base_url="http://test"
        ) as c:
            assert (await c.get("/health")).status_code == 200
            r_miss = await c.get("/api/v1/does-not-exist")
            assert r_miss.status_code == 404
            assert r_miss.headers["content-type"].startswith("application/json")

    # 2. When web/dist exists -> serves index.html on SPA routes, real files on /assets/*,
    #    and ALWAYS returns JSON 404 on unknown /api/*, /ws/*, /media/*, /proxy/* paths!
    dist_dir = tmp_path / "web_dist"
    (dist_dir / "assets").mkdir(parents=True, exist_ok=True)
    (dist_dir / "index.html").write_text("<!doctype html><html><body>BEACON_SPA_OK</body></html>", encoding="utf-8")
    (dist_dir / "assets" / "app.js").write_text("console.log('beacon');", encoding="utf-8")

    cfg_dist = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data_dist",
        tmp_dir=tmp_path / "tmp_dist",
        web_dist_dir=dist_dir,
        seed_demo_on_startup=False,
    )
    cfg_dist.tmp_dir.mkdir(parents=True, exist_ok=True)
    app_dist = create_app(cfg_dist)
    async with app_dist.router.lifespan_context(app_dist):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_dist), base_url="http://test"
        ) as c:
            r_root = await c.get("/")
            assert r_root.status_code == 200
            assert "BEACON_SPA_OK" in r_root.text

            r_spa = await c.get("/cinema/anime/123")
            assert r_spa.status_code == 200
            assert "BEACON_SPA_OK" in r_spa.text

            r_asset = await c.get("/assets/app.js")
            assert r_asset.status_code == 200
            assert "console.log('beacon')" in r_asset.text

            # Reserved prefixes MUST return JSON 404, never index.html!
            for bad_path in (
                "/api/v1/unknown",
                "/api/web/v1/unknown",
                "/ws/v1/unknown",
                "/media/unknown/file.webp",
                "/proxy/unknown/stream.m3u8",
            ):
                r_bad = await c.get(bad_path)
                assert r_bad.status_code == 404, f"{bad_path} returned {r_bad.status_code}"
                assert "application/json" in r_bad.headers.get("content-type", "")
                assert "BEACON_SPA_OK" not in r_bad.text


async def test_episode_release_order_count_filtering_and_next_prev(
    app_instance,
    client: httpx.AsyncClient,
) -> None:
    db = app_instance.state.db
    now_str = "2026-01-01T00:00:00Z"
    tid = "ttl_ep_order_test"
    await db.execute(
        """
        INSERT INTO titles (
            title_id, source_id, external_id, type, content_kind,
            title, year, duration_minutes, seasons_count, country_label,
            genres_label, rating, short_tagline, short_description,
            series_status, search_text, playable_status, created_at, updated_at
        ) VALUES (?, ?, ?, 'SERIES', 'ANIME', ?, 2025, 24, 2, 'Япония', 'Аниме', 8.5, 't', 'd', 'ONGOING', 'test', 'verified', ?, ?)
        """,
        (tid, "src_seed_demo", "ep_order_999", "Тест порядка серий", now_str, now_str),
    )

    # Seed Season 0 special, numeric episodes 1, 2, 10, Season 2 Ep 1, and future 2099 ep
    rows = [
        ("ep_ttl_ep_order_test_s00_e01", 0, 1, "Спешл", "2025-01-05", "9001:1:1"),
        ("ep_ttl_ep_order_test_s01_e10", 1, 10, "Серия 10", "2025-03-10", "9001:1:1"),
        ("ep_ttl_ep_order_test_s01_e02", 1, 2, "Серия 2", "2025-01-17", "9001:1:1"),
        ("ep_ttl_ep_order_test_s01_e01", 1, 1, "Серия 1", "2025-01-10", "9001:1:1"),
        ("ep_ttl_ep_order_test_s02_e01", 2, 1, "Сезон 2 Серия 1", "2026-01-01", "9001:1:1"),
        ("ep_ttl_ep_order_test_s02_e02", 2, 2, "Будущая серия", "2099-02-13", "9001:1:1"),
    ]
    for eid, s_n, e_n, e_title, air_d, ext_ep in rows:
        await db.execute(
            """
            INSERT INTO episodes (
                title_id, episode_id, season_number, episode_number,
                title, duration_sec, air_date, external_episode_id,
                available_audio_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 1440, ?, ?, ?, ?, ?)
            """,
            (
                tid,
                eid,
                s_n,
                e_n,
                e_title,
                air_d,
                ext_ep,
                '[{"studio_name": "AniLibria", "audio_label": "AniLibria", "audio_type": "DUB", "language": "ru"}]',
                now_str,
                now_str,
            ),
        )

    detail_resp = await client.get(f"/api/web/v1/cinema/titles/{tid}?profile_id=prof_main_web")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    # Count excludes duplicate (1, 2), future 2099-02-13, and Season 0 special
    assert detail["episodes_count"] == 4
    # Seasons ordered strictly [1, 2, 0] with specials (0) last
    assert [s["season_number"] for s in detail["seasons"]] == [1, 2, 0]
    # Episodes sorted numerically: [1, 2, 10], never [1, 10, 2]
    assert [e["episode_number"] for e in detail["seasons"][0]["episodes"]] == [1, 2, 10]
    assert [e["episode_number"] for e in detail["seasons"][1]["episodes"]] == [1]
    assert [e["episode_number"] for e in detail["seasons"][2]["episodes"]] == [1]

    # S01E01 -> prev=None (not S00E01!), next=S01E02
    r1 = await client.post(
        "/api/web/v1/cinema/playback/resolve",
        json={"profile_id": "prof_main_web", "title_id": tid, "episode_id": "ep_ttl_ep_order_test_s01_e01"},
    )
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["prev_episode"] is None
    assert b1["next_episode"]["season_number"] == 1
    assert b1["next_episode"]["episode_number"] == 2

    # S01E02 -> next=S01E10 (no stall on duplicate)
    r2 = await client.post(
        "/api/web/v1/cinema/playback/resolve",
        json={"profile_id": "prof_main_web", "title_id": tid, "episode_id": b1["next_episode"]["episode_id"]},
    )
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["next_episode"]["season_number"] == 1
    assert b2["next_episode"]["episode_number"] == 10

    # S01E10 -> next=S02E01
    r3 = await client.post(
        "/api/web/v1/cinema/playback/resolve",
        json={"profile_id": "prof_main_web", "title_id": tid, "episode_id": "ep_ttl_ep_order_test_s01_e10"},
    )
    assert r3.status_code == 200
    b3 = r3.json()
    assert b3["next_episode"]["season_number"] == 2
    assert b3["next_episode"]["episode_number"] == 1

    # S02E01 -> next=S00E01 (specials at end), NOT unreleased 2099-02-13 S02E02
    r4 = await client.post(
        "/api/web/v1/cinema/playback/resolve",
        json={"profile_id": "prof_main_web", "title_id": tid, "episode_id": "ep_ttl_ep_order_test_s02_e01"},
    )
    assert r4.status_code == 200
    b4 = r4.json()
    assert b4["next_episode"]["season_number"] == 0
    assert b4["next_episode"]["episode_number"] == 1

