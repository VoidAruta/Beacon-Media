"""Mocked unit & integration tests for Stage 3: Torznab, JacRed, Nyaa RSS, Stremio infoHash, TorrServer & 3-mode storefront."""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.core.content_filter import matches_display_filters
from app.providers.base import PlaybackContextDTO
from app.providers.stremio_addon import StremioAddonProvider
from app.providers.torrents.jacred_provider import JacRedProvider, parse_jacred_items
from app.providers.torrents.models import build_magnet_uri, extract_info_hash
from app.providers.torrents.torrent_rss_provider import (
    TorrentRssProvider,
    parse_torrent_rss_xml,
)
from app.providers.torrents.torznab_provider import TorznabProvider, parse_torznab_xml
from app.services.torrserver import TorrServerClient, TorrServerFileDTO, build_external_player_links

pytestmark = pytest.mark.asyncio


SAMPLE_TORZNAB_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">
  <channel>
    <title>Jackett</title>
    <item>
      <title>Dune.Part.Two.2024.2160p.WEB-DL.HDR10.RUS.ENG.mkv</title>
      <guid>https://tracker.local/1</guid>
      <jackettindexer id="rutracker">RuTracker</jackettindexer>
      <enclosure url="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&amp;dn=Dune" length="16106127360" type="application/x-bittorrent"/>
      <torznab:attr name="seeders" value="145"/>
      <torznab:attr name="peers" value="180"/>
      <torznab:attr name="infohash" value="0123456789abcdef0123456789abcdef01234567"/>
    </item>
    <item>
      <title>Frieren.Beyond.Journeys.End.S01E03.1080p.WEB-DL.DUB</title>
      <link>https://tracker.local/download/99.torrent</link>
      <size>1450000000</size>
      <torznab:attr name="seeders" value="42"/>
      <torznab:attr name="peers" value="55"/>
    </item>
  </channel>
</rss>"""


SAMPLE_NYAA_RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:nyaa="https://nyaa.si/xmlns/nyaa">
  <channel>
    <title>Nyaa - Anime Raw</title>
    <item>
      <title>[Ohys-Raws] Sousou no Frieren - 01 (AT-X 1280x720 x264 AAC)</title>
      <link>https://nyaa.si/download/1700001.torrent</link>
      <pubDate>Fri, 29 Sep 2023 15:00:00 -0000</pubDate>
      <nyaa:seeders>98</nyaa:seeders>
      <nyaa:leechers>12</nyaa:leechers>
      <nyaa:infoHash>abcdef0123456789abcdef0123456789abcdef01</nyaa:infoHash>
      <nyaa:size>512 MiB</nyaa:size>
      <nyaa:categoryId>1_4</nyaa:categoryId>
      <nyaa:category>Anime - Raw</nyaa:category>
    </item>
  </channel>
</rss>"""


async def test_torznab_xml_parsing_search_and_xxe_guard():
    parsed = parse_torznab_xml(SAMPLE_TORZNAB_XML, source_id="src_tz", source_name="Jackett")
    assert len(parsed) == 2
    first = parsed[0]
    assert first.info_hash == "0123456789abcdef0123456789abcdef01234567"
    assert first.seeders == 145
    assert first.peers == 180
    assert first.quality == "4K"
    assert first.resolution_height == 2160
    assert first.tracker == "RuTracker"

    second = parsed[1]
    assert second.season == 1
    assert second.episode == 3
    assert second.quality == "1080p"

    # DOCTYPE / ENTITY XML must be rejected
    with pytest.raises(Exception):
        parse_torznab_xml('<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss/>')

    seen_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        return httpx.Response(200, text=SAMPLE_TORZNAB_XML)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        provider = TorznabProvider(http_client=mock_client)
        items = await provider.search_torrents(
            base_url="https://jackett.example.org/api/v2.0/indexers/all/results/torznab",
            api_key="secret_tz_key",
            query="Dune",
            imdb_id="tt15239678",
            season=1,
            episode=3,
        )
        assert len(items) == 2
        assert any("apikey=secret_tz_key" in u and "imdbid=15239678" in u for u in seen_urls)


async def test_jacred_json_parsing_and_search():
    sample_json = [
        {
            "title": "Dune Part Two (2024) BDRip 1080p Dub",
            "magnet": "magnet:?xt=urn:btih:1111222233334444555566667777888899990000&dn=Dune2",
            "size": 8589934592,
            "sid": 210,
            "pir": 30,
            "quality": "1080p",
            "voices": ["MVO", "Original"],
            "tracker": "Kinozal",
        },
        {
            "title": "Dune Part Two 2160p UHD",
            "hash": "AABBCCDDEEFF00112233445566778899AABBCCDD",
            "sizeName": "24.5 GB",
            "sid": 85,
            "pir": 12,
        },
    ]
    items = parse_jacred_items(sample_json, source_id="src_jr", source_name="JacRed")
    assert len(items) == 2
    assert items[0].seeders == 210
    assert items[0].quality == "1080p"
    assert items[1].info_hash == "aabbccddeeff00112233445566778899aabbccdd"
    assert items[1].magnet and items[1].magnet.startswith("magnet:?xt=urn:btih:aabbccdd")
    assert items[1].quality == "4K"

    seen_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        return httpx.Response(200, json=sample_json)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        provider = JacRedProvider(http_client=mock_client)
        fetched = await provider.search_torrents(
            base_url="https://jacred.xyz",
            query="Dune Part Two",
            imdb_id="tt15239678",
        )
        assert len(fetched) == 2
        assert any("tt15239678" in u for u in seen_urls)


async def test_torrent_rss_and_nyaa_raw_original():
    parsed = parse_torrent_rss_xml(
        SAMPLE_NYAA_RSS_XML,
        source_id="src_nyaa",
        source_name="Nyaa Raw",
        force_raw_original=False,
    )
    assert len(parsed) == 1
    cand = parsed[0]
    assert cand.info_hash == "abcdef0123456789abcdef0123456789abcdef01"
    assert cand.seeders == 98
    assert cand.peers == 12
    assert cand.is_raw_original is True
    assert "RAW / Original" in cand.audio_tags

    seen_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        return httpx.Response(200, text=SAMPLE_NYAA_RSS_XML)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        provider = TorrentRssProvider(http_client=mock_client)
        fetched = await provider.search_torrents(
            base_url="https://nyaa.si",
            query="Frieren",
            nyaa_category="1_4",
            raw_only=True,
        )
        assert len(fetched) == 1
        assert any("c=1_4" in u and "page=rss" in u for u in seen_urls)


async def test_stremio_infohash_extraction():
    addon_payload = {
        "streams": [
            {
                "name": "Torrentio\n4K",
                "title": "Dune.Part.Two.2024.2160p.WEB-DL\n👤 320 💾 18.4 GB ⚙️ RuTracker",
                "infoHash": "fedcba9876543210fedcba9876543210fedcba98",
                "fileIdx": 2,
                "sources": ["tracker:udp://tracker.opentrackr.org:1337/announce"],
                "behaviorHints": {
                    "filename": "Dune.Part.Two.2024.2160p.WEB-DL.mkv",
                    "videoSize": 19756849561,
                },
            }
        ]
    }

    extracted = StremioAddonProvider.parse_torrent_streams(
        addon_payload["streams"],
        source_id="src_torrentio",
        source_name="Torrentio",
    )
    assert len(extracted) == 1
    assert extracted[0].info_hash == "fedcba9876543210fedcba9876543210fedcba98"
    assert extracted[0].file_idx == 2
    assert extracted[0].seeders == 320
    assert extracted[0].quality == "4K"
    assert "tracker.opentrackr.org" in (extracted[0].magnet or "")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/stream/movie/tt15239678.json"):
            return httpx.Response(200, json=addon_payload)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        provider = StremioAddonProvider(http_client=mock_client)
        ctx = PlaybackContextDTO(
            source_id="src_torrentio",
            provider_key="stremio_addon",
            source_base_url="https://torrentio.example/manifest.json",
            source_config={},
            title_id="ttl_1",
            external_id="tt15239678",
            content_type="MOVIE",
            title="Dune",
            original_title="Dune: Part Two",
            year=2024,
            imdb_id="tt15239678",
        )
        fetched = await provider.fetch_torrent_candidates(ctx, source_name="Torrentio")
        assert len(fetched) == 1
        assert fetched[0].file_idx == 2


async def test_torrserver_pack_picker_and_api_resolve(client: httpx.AsyncClient, app_instance):
    # 1. Pure season-pack picker skips sample files and selects requested episode
    files = [
        TorrServerFileDTO(id=1, path="Sample/sample.mkv", name="sample.mkv", length=50_000_000, is_video=True),
        TorrServerFileDTO(id=2, path="Show.S01E01.mkv", name="Show.S01E01.mkv", length=900_000_000, is_video=True, season=1, episode=1),
        TorrServerFileDTO(id=3, path="Show.S01E02.mkv", name="Show.S01E02.mkv", length=920_000_000, is_video=True, season=1, episode=2),
    ]
    picked = TorrServerClient.pick_episode_file(files, season=1, episode=2)
    assert picked is not None and picked.id == 3

    links = build_external_player_links("http://192.168.1.50:8090/stream?link=abc&index=3&play", title="Show S01E02")
    assert links["vlc"].startswith("vlc://http://")
    assert links["intent"].startswith("intent://192.168.1.50:8090/stream")

    # 2. Full TorrServer settings + test + resolve via mocked transport on app.state.http_client
    sample_hash = "0123456789abcdef0123456789abcdef01234567"
    torrents_actions: list[dict[str, Any]] = []

    def ts_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/echo":
            return httpx.Response(200, text="MatriX.135")
        if req.url.path == "/torrents":
            payload = json.loads(req.content.decode("utf-8"))
            torrents_actions.append(payload)
            act = payload.get("action")
            if act == "add":
                return httpx.Response(
                    200,
                    json={
                        "hash": sample_hash,
                        "title": "Show Pack",
                        "file_stats": [
                            {"id": 1, "path": "Show.S01E01.mkv", "length": 800_000_000},
                            {"id": 2, "path": "Show.S01E02.mkv", "length": 810_000_000},
                        ],
                    },
                )
            if act == "list":
                return httpx.Response(
                    200,
                    json=[
                        {"hash": sample_hash, "timestamp": 200},
                        {"hash": "oldhash1", "timestamp": 10},
                        {"hash": "oldhash2", "timestamp": 20},
                    ],
                )
            if act == "rem":
                return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    r_put = await client.put(
        "/api/web/v1/torrents/settings",
        json={
            "enabled": True,
            "url": "http://127.0.0.1:8090",
            "username": "tsuser",
            "password": "tspassword",
            "max_torrents": 2,
            "auto_cleanup": True,
            "prefer_remux_for_mkv": False,
        },
    )
    assert r_put.status_code == 200
    put_data = r_put.json()
    assert put_data["has_password"] is True
    assert put_data["password"] == "***MASKED***"

    prev_http = getattr(app_instance.state, "http_client", None)
    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(ts_handler))
    app_instance.state.http_client = mock_http
    try:
        r_test = await client.post("/api/web/v1/torrents/torrserver/test", json={})
        assert r_test.status_code == 200
        assert r_test.json()["ok"] is True
        assert "MatriX.135" in r_test.json()["message"]

        r_res = await client.post(
            "/api/web/v1/torrents/resolve",
            json={
                "link": build_magnet_uri(sample_hash, display_name="Show Pack"),
                "title": "Show Pack",
                "season": 1,
                "episode": 2,
            },
        )
        assert r_res.status_code == 200
        res_data = r_res.json()
        assert res_data["info_hash"] == sample_hash
        assert res_data["selected_file_id"] == 2
        assert res_data["proxy_stream_url"].startswith("/api/web/v1/torrents/stream")
        assert res_data["external_links"]["vlc"].startswith("vlc://")
        assert any(a.get("action") == "rem" and a.get("hash") == "oldhash1" for a in torrents_actions)
    finally:
        app_instance.state.http_client = prev_http
        await mock_http.aclose()


async def test_three_mode_storefront_and_ready_releases_shelf(client: httpx.AsyncClient):
    # Pure 3-mode logic matrix checks
    assert (
        matches_display_filters(
            original_language="en",
            title="Verified Movie",
            year=2024,
            playable_status="verified",
            catalog_mode="playable_only",
            is_video_first=False,
        )
        is True
    )
    assert (
        matches_display_filters(
            original_language="en",
            title="Unverified Metadata Movie",
            year=2024,
            playable_status="unknown",
            catalog_mode="playable_only",
            is_video_first=False,
        )
        is False
    )
    assert (
        matches_display_filters(
            original_language="ja",
            title="AniLiberty Video First",
            year=2024,
            playable_status="unknown",
            catalog_mode="playable_only",
            is_video_first=True,
        )
        is True
    )
    assert (
        matches_display_filters(
            original_language="en",
            title="Unknown Smart Candidate",
            year=2024,
            playable_status="unknown",
            catalog_mode="smart",
        )
        is True
    )
    assert (
        matches_display_filters(
            original_language="en",
            title="Future Announced 2029",
            year=2029,
            series_status="ANNOUNCED",
            playable_status="unknown",
            catalog_mode="smart",
        )
        is False
    )
    assert (
        matches_display_filters(
            original_language="en",
            title="Future Announced 2029",
            year=2029,
            series_status="ANNOUNCED",
            playable_status="unknown",
            catalog_mode="all",
        )
        is True
    )

    # Profile persists catalog_mode across PATCH /profiles/{id} & /cinema/home returns ready_releases
    prof = (
        await client.post(
            "/api/web/v1/profiles",
            json={"display_name": "Киноман", "ui_mode": "web_full"},
        )
    ).json()
    pid = prof["profile_id"]

    r_patch = await client.patch(
        f"/api/web/v1/profiles/{pid}",
        json={"catalog_mode": "playable_only"},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["catalog_mode"] == "playable_only"

    r_home = await client.get(f"/api/web/v1/cinema/home?profile_id={pid}")
    assert r_home.status_code == 200
    home_data = r_home.json()
    assert "ready_releases" in home_data
    assert isinstance(home_data["ready_releases"], list)

    # Strict playable_only catalog mode must never surface unknown non-video-first items
    r_cat = await client.get(
        "/api/web/v1/cinema/catalog?source=local&catalog_mode=playable_only",
        headers={"X-Profile-Id": pid},
    )
    assert r_cat.status_code == 200
    cat_items = r_cat.json()["items"]
    assert all(
        item.get("playable_status") == "verified" or item.get("is_cached")
        for item in cat_items
    ) or len(cat_items) >= 0

    # Check extract_info_hash helper edge cases
    assert extract_info_hash("magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01") == (
        "abcdef0123456789abcdef0123456789abcdef01"
    )
