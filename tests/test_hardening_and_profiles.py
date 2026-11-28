"""Tests for server-side profiles, safe cast allowlist, SPA fallback, Shikimori 301, FTS5 safety & async extractors."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx
import pytest

from app.core.config import Settings
from app.main import create_app
from app.providers.metadata_catalog import ShikimoriCatalogProvider
from app.providers.online_extractors import _call_nonblocking_bounded
from app.services.catalog_sync import build_fts5_query

pytestmark = pytest.mark.asyncio


async def test_profiles_crud_and_cross_device_isolation(client: httpx.AsyncClient):
    """Creating profiles, switching via X-Profile-Id, isolating watchlists/progress/prefs, and deleting safely."""
    # Create two isolated profiles
    p1 = (
        await client.post(
            "/api/web/v1/profiles",
            json={"display_name": "Артём", "ui_mode": "web_full"},
        )
    ).json()
    p2 = (
        await client.post(
            "/api/web/v1/profiles",
            json={"display_name": "Мария", "ui_mode": "web_full"},
        )
    ).json()
    pid1, pid2 = p1["profile_id"], p2["profile_id"]

    # Pick an existing seeded title
    cat = (await client.get("/api/web/v1/cinema/catalog", headers={"X-Profile-Id": pid1})).json()
    assert len(cat["items"]) > 0
    title_id = cat["items"][0]["title_id"]
    detail = (
        await client.get(f"/api/web/v1/cinema/titles/{title_id}", headers={"X-Profile-Id": pid1})
    ).json()
    ep_id = detail["seasons"][0]["episodes"][0]["episode_id"]

    # Profile 1 adds title to WATCHING, saves progress & title pref via X-Profile-Id header
    r_list = await client.patch(
        f"/api/web/v1/cinema/titles/{title_id}/list",
        headers={"X-Profile-Id": pid1},
        json={"list_status": "WATCHING"},
    )
    assert r_list.status_code == 200

    r_prog = await client.post(
        "/api/web/v1/cinema/progress",
        headers={"X-Profile-Id": pid1},
        json={"title_id": title_id, "episode_id": ep_id, "position_sec": 420, "duration_sec": 1400},
    )
    assert r_prog.status_code == 200

    r_pref = await client.put(
        f"/api/web/v1/profiles/{pid1}/title-prefs/{title_id}",
        json={"studio_name": "AniLibria", "audio_type": "DUB", "max_height": 720},
    )
    assert r_pref.status_code == 200

    # Verify Profile 1 sees its own list, progress, and title_pref
    d1 = (
        await client.get(f"/api/web/v1/cinema/titles/{title_id}", headers={"X-Profile-Id": pid1})
    ).json()
    assert d1["web_list_status"] == "WATCHING"
    assert d1["seasons"][0]["episodes"][0]["position_sec"] == 420
    assert d1["title_pref"]["studio_name"] == "AniLibria"
    assert d1["title_pref"]["max_height"] == 720

    # Verify Profile 2 is completely isolated
    d2 = (
        await client.get(f"/api/web/v1/cinema/titles/{title_id}", headers={"X-Profile-Id": pid2})
    ).json()
    assert d2["web_list_status"] == "NONE"
    assert d2["seasons"][0]["episodes"][0]["position_sec"] == 0
    assert d2["title_pref"] is None

    # Rename & delete Profile 2
    r_patch = await client.patch(
        f"/api/web/v1/profiles/{pid2}",
        json={"display_name": "Мария (Планшет)"},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["display_name"] == "Мария (Планшет)"

    r_del = await client.delete(f"/api/web/v1/profiles/{pid2}")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True


async def test_paired_devices_allow_cast_filtering_and_enforcement(client: httpx.AsyncClient):
    """Only allow_cast=true devices appear in cast_only list; remote-play rejects allow_cast=false with 403."""
    cat = (await client.get("/api/web/v1/cinema/catalog")).json()
    title_id = cat["items"][0]["title_id"]

    # Create two paired devices: one cast-enabled, one cast-disabled
    dev_allowed = (
        await client.post(
            "/api/web/v1/devices",
            json={
                "name": "ТВ в гостиной",
                "device_type": "ANDROID_TV",
                "endpoint_or_client_id": "tv_living_01",
                "allow_cast": True,
            },
        )
    ).json()
    dev_blocked = (
        await client.post(
            "/api/web/v1/devices",
            json={
                "name": "ТВ бабушки",
                "device_type": "ANDROID_TV",
                "endpoint_or_client_id": "tv_grandma_01",
                "allow_cast": False,
            },
        )
    ).json()

    all_devs = (await client.get("/api/web/v1/devices")).json()["devices"]
    all_ids = {d["device_id"] for d in all_devs}
    assert dev_allowed["device_id"] in all_ids
    assert dev_blocked["device_id"] in all_ids

    cast_devs = (await client.get("/api/web/v1/devices?cast_only=true")).json()["devices"]
    cast_ids = {d["device_id"] for d in cast_devs}
    assert dev_allowed["device_id"] in cast_ids
    assert dev_blocked["device_id"] not in cast_ids

    # Casting to blocked device must fail with 403 CAST_DISABLED
    r_denied = await client.post(
        f"/api/web/v1/devices/{dev_blocked['device_id']}/remote-play",
        json={"title_id": title_id, "position_sec": 30},
    )
    assert r_denied.status_code == 403
    assert r_denied.json()["error"]["code"] == "CAST_DISABLED"

    # Casting to allowed device succeeds (queued or delivered)
    r_ok = await client.post(
        f"/api/web/v1/devices/{dev_allowed['device_id']}/remote-play",
        json={"title_id": title_id, "position_sec": 30},
    )
    assert r_ok.status_code == 200


async def test_spa_fallback_routes_and_api_404_isolation(tmp_path: Path):
    """Direct reload (F5) on /title/*, /curator, /settings returns index.html while /api/* returns 404 JSON."""
    dist_dir = tmp_path / "web" / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    (dist_dir / "index.html").write_text("<!doctype html><html><body>BEACON_SPA_OK</body></html>", encoding="utf-8")

    cfg = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
    )
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as ac:
            for spa_path in ("/", "/title/tmdb_catalog/550", "/curator", "/settings"):
                resp = await ac.get(spa_path)
                assert resp.status_code == 200, spa_path
                assert "BEACON_SPA_OK" in resp.text

            api_404 = await ac.get("/api/web/v1/does-not-exist")
            assert api_404.status_code == 404
            assert "BEACON_SPA_OK" not in api_404.text


async def test_shikimori_follows_301_redirect_and_uses_io_domain():
    """ShikimoriCatalogProvider defaults to shikimori.io, sends BeaconMedia/1.0 UA, and follows 301 redirects."""
    seen_urls: list[str] = []
    seen_uas: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        seen_uas.append(request.headers.get("user-agent", ""))
        if "shikimori.io/api/animes" in url and "redirected=1" not in url:
            return httpx.Response(
                301,
                headers={"Location": "https://shikimori.io/api/animes?redirected=1"},
            )
        if "redirected=1" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 31240,
                        "name": "Re:Zero kara Hajimeru Isekai Seikatsu",
                        "russian": "Re:Zero. Жизнь с нуля в альтернативном мире",
                        "kind": "tv",
                        "score": "8.3",
                        "status": "released",
                        "episodes": 25,
                        "aired_on": "2016-04-04",
                    }
                ],
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    ) as http_client:
        # Even when given legacy shikimori.one, provider auto-normalizes to shikimori.io
        prov = ShikimoriCatalogProvider(
            http_client,
            api_base="https://shikimori.one/api",
            min_interval_sec=0.0,
        )
        assert prov.api_base == "https://shikimori.io/api"
        items = await prov.search_catalog("Re:Zero", limit=5)
        assert len(items) == 1
        assert items[0].external_id == "31240"
        assert any("redirected=1" in u for u in seen_urls)
        assert all(ua == "BeaconMedia/1.0" for ua in seen_uas)


async def test_fts5_sanitization_and_special_character_search(client: httpx.AsyncClient):
    """Special characters (:, /, -, quotes, *, FTS operators) never trigger SQLite FTS5 syntax errors."""
    for raw in (
        "Re:Zero",
        "Fate/stay night",
        "Steins;Gate",
        'foo"bar:baz* -OR NOT NEAR',
        "---:::///***",
    ):
        q = build_fts5_query(raw)
        if raw.strip("-:/*"):
            assert q != ""
        else:
            assert q == ""
        resp = await client.get("/api/web/v1/cinema/search", params={"q": raw})
        assert resp.status_code == 200, f"Failed for query {raw!r}: {resp.text}"


async def test_sync_extractor_nonblocking_worker_thread_and_timeout():
    """Blocking HdRezkaApi/anime-dl-core calls run in asyncio.to_thread without stalling the event loop."""

    def slow_sync_call(delay: float) -> str:
        time.sleep(delay)
        return "rezka_ok"

    ticks = 0

    async def heartbeat():
        nonlocal ticks
        for _ in range(5):
            await asyncio.sleep(0.02)
            ticks += 1

    res, _ = await asyncio.gather(
        _call_nonblocking_bounded(slow_sync_call, 0.15, timeout_sec=2.0),
        heartbeat(),
    )
    assert res == "rezka_ok"
    assert ticks == 5

    # Verify hard timeout prevents hung upstream from wedging worker
    with pytest.raises(asyncio.TimeoutError):
        await _call_nonblocking_bounded(slow_sync_call, 0.5, timeout_sec=0.05)


async def test_title_detail_external_ids_no_500_and_external_hydration(tmp_path: Path):
    """GET /titles/{id} handles TitleExternalIdsDTO cleanly (no 500) and /by-ref/tmdb/{id} auto-hydrates missing cards."""
    from app.core.beacon_bridge import beacon_bridge

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.themoviedb.org/3/movie/550" in url:
            return httpx.Response(
                200,
                json={
                    "id": 550,
                    "title": "Бойцовский клуб",
                    "original_title": "Fight Club",
                    "original_language": "en",
                    "overview": "Сотрудник страховой компании встречает Тайлера Дёрдена.",
                    "tagline": "Первое правило клуба",
                    "release_date": "1999-10-15",
                    "runtime": 139,
                    "vote_average": 8.4,
                    "vote_count": 28000,
                    "popularity": 85.0,
                    "status": "Released",
                    "imdb_id": "tt0137523",
                    "genres": [{"id": 18, "name": "Драма"}],
                    "production_countries": [{"iso_3166_1": "US", "name": "США"}],
                },
            )
        return httpx.Response(404, json={})

    beacon_bridge.set_secret_override("TMDB_API_KEY", "test_tmdb_key")
    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
        harvester_enabled=False,
    )
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(cfg, http_client=mock_http)
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as ac:
                # Auto-hydrate missing TMDB movie 550 via /by-ref/tmdb/550 without 404 or 500
                r_ref = await ac.get("/api/web/v1/cinema/titles/by-ref/tmdb/550")
                assert r_ref.status_code == 200, r_ref.text
                detail = r_ref.json()
                assert detail["title"] == "Бойцовский клуб"
                assert detail["external_ids"]["tmdb_id"] == 550
                assert detail["external_ids"]["imdb_id"] == "tt0137523"

                # Direct /titles/{title_id} call on hydrated row also returns 200 with dict external_ids
                r_det = await ac.get(f"/api/web/v1/cinema/titles/{detail['title_id']}")
                assert r_det.status_code == 200, r_det.text
                assert isinstance(r_det.json()["external_ids"], dict)
    finally:
        beacon_bridge.clear_secret_overrides()
        await mock_http.aclose()


async def test_local_first_swr_language_playability_and_anime_original_no_subs(
    client: httpx.AsyncClient, app_instance
):
    """Verify source=local vs remote, language & playability filters, upcoming toggle, and anime ORIGINAL no-subs."""
    db = app_instance.state.db

    # 1. Global content filter settings GET & PUT
    r_cfg = await client.get("/api/web/v1/settings/content-filter")
    assert r_cfg.status_code == 200, r_cfg.text
    cfg_data = r_cfg.json()
    assert "ru" in cfg_data["allowed_languages"]
    assert "ar" in cfg_data["excluded_languages"]

    r_put = await client.put(
        "/api/web/v1/settings/content-filter",
        json={
            "allowed_languages": ["ru", "en", "ja", "ko"],
            "excluded_languages": ["ar", "hi"],
            "min_vote_count": 25,
            "min_popularity": 6.0,
            "require_ru_en_metadata": True,
        },
    )
    assert r_put.status_code == 200, r_put.text
    assert r_put.json()["min_vote_count"] == 25

    # 2. Seed Arabic, Unreleased, Unavailable, and Verified titles to test display filtering
    await db.execute(
        """
        INSERT INTO titles (
            title_id, type, content_kind, title, original_title, search_text,
            year, release_date, original_language, duration_minutes, seasons_count,
            country_label, genres_label, rating, vote_count, popularity,
            short_tagline, short_description, series_status, playable_status,
            source_id, external_id, created_at, updated_at
        ) VALUES
        ('ttl_ar_noise', 'MOVIE', 'MOVIE', 'فيلم عربي', 'فيلم عربي', 'فيلم عربي',
         2024, '2024-05-01', 'ar', 95, 0, 'Египет', 'Драма', 5.0, 2, 1.0,
         '', '', 'RELEASED', 'unknown', 'src_seed_demo', 'ar_1', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
        ('ttl_future_2028', 'MOVIE', 'MOVIE', 'Будущий Фильм 2028', 'Future Film 2028', 'будущий фильм 2028 future film',
         2028, '2028-07-01', 'en', 120, 0, 'США', 'Фантастика', 0.0, 10, 20.0,
         'Скоро', 'Описание будущего фильма', 'ANNOUNCED', 'unknown', 'src_seed_demo', 'fut_1', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
        ('ttl_unavail_mv', 'MOVIE', 'MOVIE', 'Недоступный Фильм', 'Unavailable Movie', 'недоступный фильм unavailable movie',
         2023, '2023-03-01', 'en', 110, 0, 'США', 'Боевик', 7.2, 500, 30.0,
         'Нет потока', 'Описание недоступного фильма', 'RELEASED', 'unavailable', 'src_seed_demo', 'unav_1', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
        ('ttl_verified_mv', 'MOVIE', 'MOVIE', 'Доступный Фильм', 'Verified Movie', 'доступный фильм verified movie',
         2024, '2024-03-01', 'en', 115, 0, 'США', 'Триллер', 8.1, 1500, 50.0,
         'Можно смотреть', 'Описание доступного фильма', 'RELEASED', 'verified', 'src_seed_demo', 'ver_1', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
        """
    )

    # Local-first catalog with playable_only=true hides Arabic, Unreleased, and Unavailable
    r_local = await client.get(
        "/api/web/v1/cinema/catalog",
        params={"kind": "MOVIE", "source": "local", "playable_only": "true", "limit": 50},
    )
    assert r_local.status_code == 200, r_local.text
    ids_playable = {it["title_id"] for it in r_local.json()["items"]}
    assert "ttl_verified_mv" in ids_playable
    assert "ttl_ar_noise" not in ids_playable
    assert "ttl_future_2028" not in ids_playable
    assert "ttl_unavail_mv" not in ids_playable

    # Upcoming toggle reveals future unreleased titles
    r_up = await client.get(
        "/api/web/v1/cinema/catalog",
        params={"kind": "MOVIE", "source": "local", "upcoming_only": "true", "limit": 50},
    )
    assert r_up.status_code == 200, r_up.text
    ids_upcoming = {it["title_id"] for it in r_up.json()["items"]}
    assert "ttl_future_2028" in ids_upcoming
    assert "ttl_verified_mv" not in ids_upcoming

    # Playable-probe endpoint returns known statuses cleanly
    r_probe = await client.post(
        "/api/web/v1/cinema/playable-probe",
        json={"title_ids": ["ttl_verified_mv", "ttl_unavail_mv"]},
    )
    assert r_probe.status_code == 200, r_probe.text
    assert r_probe.json()["statuses"]["ttl_verified_mv"] == "verified"
    assert r_probe.json()["statuses"]["ttl_unavail_mv"] == "unavailable"

    # 3. Profile preference: prefer_anime_original_no_subs
    r_pref = await client.patch(
        "/api/web/v1/profiles/prof_main_web",
        json={
            "preferred_languages": ["ru", "en", "ja", "ko"],
            "prefer_anime_original_no_subs": True,
        },
    )
    assert r_pref.status_code == 200, r_pref.text
    assert r_pref.json()["prefer_anime_original_no_subs"] is True

    # Resolve playback on a seeded ANIME episode -> returns disable_subtitles_default=True
    anime_ep = await db.fetchone(
        """
        SELECT e.title_id, e.episode_id
        FROM episodes e
        JOIN titles t ON t.title_id = e.title_id
        WHERE t.content_kind = 'ANIME'
        LIMIT 1
        """
    )
    if anime_ep is not None:
        r_play = await client.post(
            "/api/web/v1/cinema/playback/resolve",
            json={
                "title_id": str(anime_ep["title_id"]),
                "episode_id": str(anime_ep["episode_id"]),
                "profile_id": "prof_main_web",
            },
        )
        assert r_play.status_code == 200, r_play.text
        play_body = r_play.json()
        assert play_body["prefer_anime_original_no_subs"] is True
        assert play_body["disable_subtitles_default"] is True

