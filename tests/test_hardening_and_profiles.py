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
        items = await prov.search_anime("Re:Zero", limit=5)
        assert len(items) == 1
        assert items[0]["id"] == 31240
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
        _call_nonblocking_bounded(slow_sync_call, 0.15, timeout=2.0),
        heartbeat(),
    )
    assert res == "rezka_ok"
    assert ticks == 5

    # Verify hard timeout prevents hung upstream from wedging worker
    with pytest.raises(asyncio.TimeoutError):
        await _call_nonblocking_bounded(slow_sync_call, 0.5, timeout=0.05)
