"""Stage 3 & refinement tests: HLS/MP4 proxy, m3u8 MS_OMX filter, re-resolve, M3U/XMLTV, watcher, SDK & SAVEPOINT."""
from __future__ import annotations

import functools
import gzip
import io
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.core.beacon_bridge import beacon_bridge
from app.core.config import Settings
from app.core.errors import ApiError
from app.main import create_app
from app.media.stream_proxy import (
    rewrite_media_playlist,
    select_best_h264_variant,
    validate_upstream_url,
)
from app.providers.base import (
    AudioTrackDTO,
    BaseMediaProvider,
    EpisodeDTO,
    MediaTitleDTO,
    ResolvedStreamDTO,
)
from app.services.watcher import check_new_episodes_once, run_maintenance_once
from app.tv.epg_parser import update_epg_from_bytes
from app.tv.m3u_parser import import_m3u_text, normalize_group_title, parse_m3u_content
from tests.conftest import register_tv_device


SAMPLE_MASTER_M3U8 = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-STREAM-INF:BANDWIDTH=12000000,RESOLUTION=3840x2160,CODECS="hvc1.2.4.L153.B0,mp4a.40.2",VIDEO-RANGE=PQ
4k_hevc_hdr.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=6500000,RESOLUTION=1920x1080,CODECS="av01.0.08M.08,mp4a.40.2"
1080_av1.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5500000,RESOLUTION=1920x1080,CODECS="avc1.6e0028,mp4a.40.2"
1080_avc_10bit.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4200000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",FRAME-RATE=25.0
variants/1080p_sdr.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2",FRAME-RATE=25.0
variants/720p_sdr.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=854x480,CODECS="avc1.4d401e,mp4a.40.2",FRAME-RATE=25.0
variants/480p_sdr.m3u8
"""

SAMPLE_MEDIA_M3U8 = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:6
#EXT-X-KEY:METHOD=AES-128,URI="keys/enc.key",IV=0x00000001
#EXT-X-MAP:URI="init.mp4"
#EXTINF:6.0,
seg_001.ts
#EXTINF:6.0,
https://cdn.example.com/hls/seg_002.ts
#EXT-X-ENDLIST
"""


def test_master_m3u8_filters_4k_hevc_av1_10bit_and_selects_fixed_height():
    v1080 = select_best_h264_variant(
        SAMPLE_MASTER_M3U8, "https://cdn.example.com/vod/master.m3u8", max_height=1080
    )
    assert v1080.height == 1080
    assert v1080.url == "https://cdn.example.com/vod/variants/1080p_sdr.m3u8"
    assert "avc1.640028" in v1080.codecs

    v720 = select_best_h264_variant(
        SAMPLE_MASTER_M3U8, "https://cdn.example.com/vod/master.m3u8", max_height=720
    )
    assert v720.height == 720
    assert v720.url == "https://cdn.example.com/vod/variants/720p_sdr.m3u8"

    v480 = select_best_h264_variant(
        SAMPLE_MASTER_M3U8, "https://cdn.example.com/vod/master.m3u8", max_height=480
    )
    assert v480.height == 480
    assert v480.url == "https://cdn.example.com/vod/variants/480p_sdr.m3u8"

    # Master containing ONLY HEVC / 4K must raise UNSUPPORTED_CODEC
    hevc_only = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=8000000,RESOLUTION=1920x1080,CODECS="hvc1.2.4.L120.B0,mp4a.40.2"
hevc.m3u8
"""
    with pytest.raises(ApiError) as exc_info:
        select_best_h264_variant(hevc_only, "https://cdn.example.com/m.m3u8", max_height=1080)
    assert exc_info.value.code == "UNSUPPORTED_CODEC"


def test_media_m3u8_rewrites_segments_key_and_map():
    rewritten = rewrite_media_playlist(
        SAMPLE_MEDIA_M3U8,
        "https://cdn.example.com/vod/variants/720p_sdr.m3u8",
        "/proxy/hls/str_abc/seg",
        scope_id="str_abc",
    )
    assert 'URI="/proxy/hls/str_abc/seg?u=' in rewritten
    # Both #EXT-X-KEY and #EXT-X-MAP rewritten
    key_line = next(l for l in rewritten.splitlines() if l.startswith("#EXT-X-KEY:"))
    map_line = next(l for l in rewritten.splitlines() if l.startswith("#EXT-X-MAP:"))
    assert "/proxy/hls/str_abc/seg?u=" in key_line and "&sig=" in key_line
    assert "/proxy/hls/str_abc/seg?u=" in map_line and "&sig=" in map_line

    seg_lines = [l for l in rewritten.splitlines() if l and not l.startswith("#")]
    assert len(seg_lines) == 2
    assert all(l.startswith("/proxy/hls/str_abc/seg?u=") and "&sig=" in l for l in seg_lines)


def test_ssrf_blocks_loopback_and_private_ips():
    for bad_url in (
        "http://127.0.0.1:8080/secret.m3u8",
        "http://localhost/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal.m3u8",
        "http://192.168.1.1/router",
        "file:///etc/passwd",
    ):
        with pytest.raises(ApiError):
            validate_upstream_url(bad_url, allow_private=False)

    # Public URL passes (no DNS error for IP literal)
    validate_upstream_url("https://93.184.216.34/stream.m3u8", allow_private=False)


class _ReResolveMockProvider(BaseMediaProvider):
    provider_key = "mock_reresolve"
    display_name = "Mock ReResolve"

    def __init__(self) -> None:
        self.resolve_calls = 0

    async def fetch_collections(self) -> list[MediaTitleDTO]:
        return []

    async def search(self, query: str) -> list[MediaTitleDTO]:
        return []

    async def get_title_details(self, external_id: str) -> MediaTitleDTO | None:
        return None

    async def get_episodes(self, external_id: str, season: int) -> list[EpisodeDTO]:
        return []

    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        self.resolve_calls += 1
        # Fresh URL returned on re-resolve!
        return ResolvedStreamDTO(
            upstream_url="https://93.184.216.34/vod/master.m3u8",
            fallback_upstream_url="https://93.184.216.34/vod/variants/720p_sdr.m3u8",
            format="HLS",
            resolution_height=max_height,
            audio_label="Русская озвучка",
            studio_name="MockStudio",
            audio_type="DUB",
            http_headers={"Referer": "https://donor.example/", "User-Agent": "CustomUA/2.0"},
            use_proxy=True,
        )


async def test_proxy_hls_master_rewrite_segment_streaming_range_and_reresolve(tmp_path: Path):
    seen_headers: list[dict[str, str]] = []
    mp4_bytes = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ" * 100

    def mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_headers.append(dict(request.headers))
        if "expired.m3u8" in url:
            return httpx.Response(410, text="Gone")
        if url.endswith("/vod/master.m3u8"):
            return httpx.Response(
                200,
                text=SAMPLE_MASTER_M3U8,
                headers={"Content-Type": "application/vnd.apple.mpegurl"},
            )
        if url.endswith("/vod/variants/720p_sdr.m3u8"):
            return httpx.Response(
                200,
                text=SAMPLE_MEDIA_M3U8,
                headers={"Content-Type": "application/vnd.apple.mpegurl"},
            )
        if url.endswith("seg_001.ts"):
            return httpx.Response(
                200,
                content=b"TS_SEGMENT_DATA_12345",
                headers={"Content-Type": "video/mp2t"},
            )
        if url.endswith("keys/enc.key"):
            return httpx.Response(
                200,
                content=b"0123456789abcdef",
                headers={"Content-Type": "application/octet-stream"},
            )
        if url.endswith("/video.mp4"):
            rng = request.headers.get("range")
            if rng == "bytes=0-15":
                return httpx.Response(
                    206,
                    content=mp4_bytes[:16],
                    headers={
                        "Content-Type": "video/mp4",
                        "Accept-Ranges": "bytes",
                        "Content-Range": f"bytes 0-15/{len(mp4_bytes)}",
                        "Content-Length": "16",
                    },
                )
            return httpx.Response(200, content=mp4_bytes, headers={"Content-Type": "video/mp4"})
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))
    settings = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
        allow_private_upstream=False,
    )
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(settings, http_client=mock_http)

    async with app.router.lifespan_context(app):
        db = app.state.db
        mock_prov = _ReResolveMockProvider()
        app.state.provider_registry.register(mock_prov)

        # Register mock source + expired stream_cache entry
        await db.execute(
            """
            INSERT INTO sources (
                source_id, name, provider_key, content_kinds_json, enabled, priority,
                sync_interval_min, config_json, cookies_status, created_at, updated_at
            ) VALUES ('src_mock', 'Mock', 'mock_reresolve', '["MOVIE"]', 1, 50, 60, '{}', 'OK', '2026-11-26T00:00:00Z', '2026-11-26T00:00:00Z')
            """
        )
        await db.execute(
            """
            INSERT INTO stream_cache (
                stream_id, title_id, episode_id, profile_id, source_id, external_episode_id,
                audio_label, studio_name, audio_type, format, resolution_height,
                upstream_url, fallback_upstream_url, upstream_headers_json,
                expires_at, created_at, updated_at
            ) VALUES (
                'str_exp_1', 'ttl_5501', 'ep_ttl_5501_movie', 'prof_grandma_01', 'src_mock', 'ext_1',
                'Русская озвучка', 'MockStudio', 'DUB', 'HLS', 720,
                'https://93.184.216.34/expired.m3u8', NULL, '{"Referer":"https://old.example/"}',
                '2026-11-27T00:00:00Z', '2026-11-26T00:00:00Z', '2026-11-26T00:00:00Z'
            )
            """
        )
        # Also insert a progressive MP4 stream for Range passthrough test
        await db.execute(
            """
            INSERT INTO stream_cache (
                stream_id, title_id, episode_id, profile_id, source_id, external_episode_id,
                audio_label, studio_name, audio_type, format, resolution_height,
                upstream_url, fallback_upstream_url, upstream_headers_json,
                expires_at, created_at, updated_at
            ) VALUES (
                'str_mp4_1', 'ttl_5501', 'ep_ttl_5501_movie', 'prof_grandma_01', 'src_mock', 'ext_2',
                'Русская озвучка', 'MockStudio', 'DUB', 'MP4', 720,
                'https://93.184.216.34/video.mp4', NULL, '{"User-Agent":"BeaconTV/1.0"}',
                '2026-11-27T00:00:00Z', '2026-11-26T00:00:00Z', '2026-11-26T00:00:00Z'
            )
            """
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Request expired HLS -> transparent 410 re-resolve -> master filtered to 720p -> segments rewritten!
            r = await client.get("/proxy/hls/str_exp_1/720p.m3u8")
            assert r.status_code == 200, r.text
            assert mock_prov.resolve_calls == 1
            assert "#EXT-X-STREAM-INF" not in r.text  # Fixed media playlist returned, not master
            assert "#EXT-X-KEY:" in r.text
            assert "/proxy/hls/str_exp_1/seg?u=" in r.text

            # Verify stream_cache was updated with fresh URL
            row = await db.fetchone("SELECT upstream_url FROM stream_cache WHERE stream_id = 'str_exp_1'")
            assert row["upstream_url"] == "https://93.184.216.34/vod/master.m3u8"

            # 2. Fetch rewritten segment & key -> upstream Referer/UA forwarded!
            seg_urls = [l.strip() for l in r.text.splitlines() if l.strip().startswith("/proxy/hls/")]
            seg_resp = await client.get(seg_urls[0])
            assert seg_resp.status_code == 200
            assert seg_resp.content == b"TS_SEGMENT_DATA_12345"
            assert any(h.get("referer") == "https://donor.example/" for h in seen_headers)

            key_match = re.search(r'URI="([^"]+)"', r.text)
            assert key_match is not None
            key_resp = await client.get(key_match.group(1))
            assert key_resp.status_code == 200
            assert key_resp.content == b"0123456789abcdef"

            # 3. Tampered signature rejected with 403
            bad_seg = await client.get("/proxy/hls/str_exp_1/seg?u=aHR0cHM6Ly85My4xODQuMjE2LjM0L3gu&sig=deadbeefdeadbeef")
            assert bad_seg.status_code == 403

            # 4. Progressive MP4 Range passthrough
            mp4_resp = await client.get(
                "/proxy/hls/str_mp4_1/720p.mp4",
                headers={"Range": "bytes=0-15"},
            )
            assert mp4_resp.status_code == 206
            assert mp4_resp.content == mp4_bytes[:16]
            assert mp4_resp.headers["accept-ranges"] == "bytes"
            assert mp4_resp.headers["content-range"].startswith("bytes 0-15/")

    await mock_http.aclose()


async def test_m3u_import_normalization_and_streaming_xmltv_gzip(client, app_instance):
    _reg, headers = await register_tv_device(client)
    db = app_instance.state.db

    r_before = await client.get("/api/v1/tv/channels", headers=headers)
    etag_before = r_before.headers["etag"]

    m3u_sample = """#EXTM3U
#EXTINF:-1 tvg-id="pervy_m3u" tvg-name="Первый HD" tvg-logo="" group-title="Общероссийские",Первый HD
#EXTVLCOPT:http-user-agent=IPTVPlayer/3.0
#EXTVLCOPT:http-referrer=https://iptv.example/
https://93.184.216.34/live/pervy.m3u8
#EXTINF:-1 tvg-id="kino_m3u" group-title="Кино и Фильмы",Киносемья
https://93.184.216.34/live/kino.m3u8
#EXTINF:-1 tvg-id="doc_m3u" group-title="Наука и Природа",Дикая Природа
https://93.184.216.34/live/nature.m3u8
#EXTINF:-1 tvg-id="misc_m3u" group-title="Спорт и Развлечения",Спорт ТВ
https://93.184.216.34/live/sport.m3u8
"""
    parsed = parse_m3u_content(m3u_sample, playlist_id="pl_test")
    assert len(parsed) == 4
    assert parsed[0].category_id == "federal"
    assert parsed[0].http_headers == {
        "User-Agent": "IPTVPlayer/3.0",
        "Referer": "https://iptv.example/",
    }
    assert parsed[1].category_id == "movies"
    assert parsed[2].category_id == "educational"
    assert parsed[3].category_id == "other"
    assert normalize_group_title("Сериалы ТВ") == ("series", "Сериалы")

    res = await import_m3u_text(
        db,
        playlist_id="pl_test",
        playlist_name="Test IPTV",
        m3u_text=m3u_sample,
        image_cache=app_instance.state.image_cache,
        download_logos=False,
    )
    assert res["channels_imported"] == 4

    # ETag must be invalidated after M3U import!
    r_after = await client.get(
        "/api/v1/tv/channels", headers={**headers, "If-None-Match": etag_before}
    )
    assert r_after.status_code == 200
    assert r_after.headers["etag"] != etag_before

    # Streaming XMLTV (.xml.gz) updates ONLY channels present in DB
    xmltv_str = """<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="kino_m3u"><display-name>Киносемья</display-name></channel>
  <programme start="20261126180000 +0000" stop="20261126200000 +0000" channel="kino_m3u">
    <title lang="ru">Вечернее кино: Любовь и голуби</title>
  </programme>
  <programme start="20261126180000 +0000" stop="20261126200000 +0000" channel="unknown_channel_999">
    <title lang="ru">Несуществующий канал</title>
  </programme>
</tv>
"""
    gz_bytes = gzip.compress(xmltv_str.encode("utf-8"))
    ref_now = datetime(2026, 11, 26, 19, 0, 0, tzinfo=timezone.utc)
    updated = await update_epg_from_bytes(db, gz_bytes, now=ref_now)
    assert updated == 1

    ch_row = await db.fetchone("SELECT current_program FROM tv_channels WHERE tvg_id = 'kino_m3u'")
    assert ch_row["current_program"] == "Вечернее кино: Любовь и голуби"


def test_watcher_discovers_new_episode_and_pushes_sync_now_ws(tmp_path: Path):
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
                "device_id": "tv-watcher-01",
                "device_name": "Гостиная",
                "profile_id": "prof_grandma_01",
            },
        )
        token = reg.json()["device_token"]
        headers = {
            "X-Device-Id": "tv-watcher-01",
            "X-Device-Token": token,
            "X-Profile-Id": "prof_grandma_01",
            "X-Client-Version": "1.0.0",
        }

        db = app.state.db
        ws_manager = app.state.ws_manager
        registry = app.state.provider_registry
        seed_provider = registry.get("seed_demo")

        # Mark ttl_1190 (Метод Михайлова, ONGOING, 1 season of 3 eps) as WAITING_NEW_SEASON
        tc.portal.call(
            db.execute,
            """
            INSERT INTO profile_title_state (
                profile_id, title_id, watch_state, completed_at, updated_at
            ) VALUES ('prof_grandma_01', 'ttl_1190', 'WAITING_NEW_SEASON', '2026-11-20T21:00:00Z', '2026-11-20T21:00:00Z')
            """,
        )

        # Simulate upstream provider releasing Season 2 Episode 1
        target_title = seed_provider._by_external["demo_1190"]
        target_title.episodes.append(
            EpisodeDTO(
                episode_id="ep_1190_s02_e01",
                season_number=2,
                episode_number=1,
                title="Серия 1",
                subtitle="Новый вызов",
                duration_sec=2800,
                credits_start_sec=2730,
                external_episode_id="ext_ep_1190_s02_e01",
                available_audio=[AudioTrackDTO("Оригинал", "Русский оригинал", "ORIGINAL", "ru")],
            )
        )

        with tc.websocket_connect(
            "/ws/v1/device/tv-watcher-01?profile_id=prof_grandma_01",
            headers={"X-Device-Token": token},
        ) as ws:
            stats = tc.portal.call(
                functools.partial(check_new_episodes_once, db, registry, ws_manager)
            )
            assert stats["new_episodes_added"] == 1
            assert stats["profiles_notified"] == 1

            # Online TV immediately receives SYNC_NOW over WebSocket!
            msg = ws.receive_json()
            assert msg["type"] == "SYNC_NOW"
            assert "HOME" in msg["payload"]["scopes"]

        # Verify /api/v1/home lifts ttl_1190 into continue_watching with badge_type=NEW_EPISODE
        home = tc.get("/api/v1/home", headers=headers).json()
        cw = home["continue_watching"]
        assert any(
            c["title_id"] == "ttl_1190"
            and c["episode_id"] == "ep_1190_s02_e01"
            and c["badge_type"] == "NEW_EPISODE"
            for c in cw
        )


async def test_refinements_sdk_signatures_savepoint_isolation_and_24h_touch_throttle(
    client, app_instance
):
    _reg, headers = await register_tv_device(client)
    db = app_instance.state.db

    # 1. Exact Beacon SDK signatures: notify(text, level="warn") & cookies_expired(secret, note=...)
    captured: list[tuple] = []

    class FakeBeaconSDK:
        def notify(self, text: str, *, level: str = "info") -> None:
            captured.append(("notify", text, level))

        def cookies_expired(self, secret_name: str, *, note: str = "") -> None:
            captured.append(("cookies_expired", secret_name, note))

    beacon_bridge.set_sdk_override(FakeBeaconSDK())
    try:
        beacon_bridge.notify("Alert", "Stream broke", level="warning")
        assert captured[-1] == ("notify", "Alert: Stream broke", "warn")

        prov = app_instance.state.provider_registry.get("seed_demo")
        handled = await prov.handle_http_auth_error(
            db,
            source_id="src_seed_demo",
            secret_name="DONOR_COOKIES",
            status_code=403,
            detail="Cloudflare session expired",
        )
        assert handled is True
        assert captured[-1] == (
            "cookies_expired",
            "DONOR_COOKIES",
            "Cloudflare session expired",
        )
        src_row = await db.fetchone(
            "SELECT cookies_status FROM sources WHERE source_id = 'src_seed_demo'"
        )
        assert src_row["cookies_status"] == "EXPIRED"
    finally:
        beacon_bridge.set_sdk_override(None)

    # 2. Outbox SAVEPOINT isolation: one event targeting deleted/missing title goes to rejected_events,
    #    while valid events in the same batch still commit cleanly!
    sync_resp = await client.post(
        "/api/v1/sync/events",
        headers=headers,
        json={
            "batch_id": "bat_sp_iso",
            "events": [
                {
                    "event_id": "evt_sp_good_1",
                    "event_type": "PLAYBACK_PROGRESS",
                    "client_timestamp": "2026-11-26T20:00:00Z",
                    "payload": {
                        "title_id": "ttl_5501",
                        "episode_id": "ep_ttl_5501_movie",
                        "season_number": 0,
                        "episode_number": 0,
                        "position_sec": 500,
                        "duration_sec": 6420,
                    },
                },
                {
                    "event_id": "evt_sp_bad_fk",
                    "event_type": "DROPPED_EARLY",
                    "client_timestamp": "2026-11-26T20:00:05Z",
                    "payload": {
                        "title_id": "ttl_deleted_9999",
                        "episode_id": "ep_deleted_9999",
                        "watched_sec": 120,
                        "duration_sec": 3000,
                        "watched_percent": 4.0,
                    },
                },
                {
                    "event_id": "evt_sp_good_2",
                    "event_type": "TV_CHANNEL_WATCHED",
                    "client_timestamp": "2026-11-26T20:00:10Z",
                    "payload": {"channel_id": "ch_01", "watched_sec": 120},
                },
            ],
        },
    )
    assert sync_resp.status_code == 200
    body = sync_resp.json()
    assert body["accepted_event_ids"] == ["evt_sp_good_1", "evt_sp_good_2"]
    assert len(body["rejected_events"]) == 1
    assert body["rejected_events"][0]["event_id"] == "evt_sp_bad_fk"

    # 3. Media 24h touch_access flash-wear throttle
    detail = (await client.get("/api/v1/titles/ttl_5501", headers=headers)).json()
    poster_path = detail["poster_url"]
    img_cache = app_instance.state.image_cache
    # Freshly created -> touch within 24h returns False (no unnecessary SQLite write)
    touched_1 = await img_cache.touch_access(db, poster_path)
    assert touched_1 is False
    # Backdate last_accessed_at > 24h & clear memory throttle -> next touch writes once, second skips
    await db.execute(
        "UPDATE media_cache_entries SET last_accessed_at = '2026-11-20T00:00:00Z' WHERE rel_path = ?",
        (poster_path,),
    )
    img_cache._recent_touches.pop(poster_path, None)
    assert await img_cache.touch_access(db, poster_path) is True
    assert await img_cache.touch_access(db, poster_path) is False

    # 4. Maintenance prunes expired stream_cache entries
    await db.execute(
        """
        INSERT INTO stream_cache (
            stream_id, title_id, episode_id, profile_id, source_id, external_episode_id,
            audio_label, studio_name, audio_type, format, resolution_height,
            upstream_url, fallback_upstream_url, upstream_headers_json,
            expires_at, created_at, updated_at
        ) VALUES (
            'str_old_1', 'ttl_5501', 'ep_ttl_5501_movie', 'prof_grandma_01', 'src_seed_demo', 'ext_old',
            'Русская', 'Orig', 'ORIGINAL', 'HLS', 1080,
            'https://93.184.216.34/old.m3u8', NULL, '{}',
            '2020-01-01T00:00:00Z', '2020-01-01T00:00:00Z', '2020-01-01T00:00:00Z'
        )
        """
    )
    m_stats = await run_maintenance_once(db, img_cache, app_instance.state.settings)
    assert m_stats["streams_pruned"] >= 1


async def test_proxy_tv_failover_and_segment_streaming(tmp_path: Path):
    def mock_tv_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/primary/live.m3u8"):
            return httpx.Response(502, text="Bad Gateway")
        if url.endswith("/backup/live.m3u8"):
            return httpx.Response(
                200,
                text="#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\nchunk_1.ts\n",
                headers={"Content-Type": "application/vnd.apple.mpegurl"},
            )
        if url.endswith("/backup/chunk_1.ts"):
            return httpx.Response(
                200,
                content=b"LIVE_TV_CHUNK_DATA",
                headers={"Content-Type": "video/mp2t"},
            )
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(mock_tv_handler))
    settings = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
        allow_private_upstream=False,
    )
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(settings, http_client=mock_http)

    async with app.router.lifespan_context(app):
        db = app.state.db
        await db.execute(
            """
            UPDATE tv_channels
            SET stream_url_upstream = 'https://93.184.216.34/primary/live.m3u8',
                fallback_url_upstream = 'https://93.184.216.34/backup/live.m3u8',
                http_headers_json = '{"User-Agent":"BeaconIPTV/1.0"}'
            WHERE channel_id = 'ch_01'
            """
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.get("/proxy/tv/ch_01/index.m3u8")
            assert r.status_code == 200, r.text
            seg_lines = [l.strip() for l in r.text.splitlines() if l.strip().startswith("/proxy/tv/ch_01/seg")]
            assert len(seg_lines) == 1

            seg_r = await client.get(seg_lines[0])
            assert seg_r.status_code == 200
            assert seg_r.content == b"LIVE_TV_CHUNK_DATA"

            # Tampered signature on TV seg must return 403
            bad = await client.get("/proxy/tv/ch_01/seg?u=aHR0cHM6Ly85My4xODQuMjE2LjM0L3gu&sig=000000000000")
            assert bad.status_code == 403

    await mock_http.aclose()

