"""Stage 3 tests: PTT/RTN release parser, Hybrid Torrent-First scoring, Single-Flight, Two-Wave, Early-Return, PlaybackOptionsTree & FFmpegRemuxGuard."""
from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import patch

import pytest

from app.core.cache import TTLLRUCache
from app.providers.audio_parser import (
    extract_source_type,
    extract_video_release_details,
    parse_audio_and_codecs,
)
from app.providers.torrents.models import parse_torrent_metadata
from app.services.remux_guard import (
    FFmpegRemuxGuard,
    RemuxBusyError,
    build_ffmpeg_remux_args,
    scrub_url_credentials,
    validate_http_url,
    validate_strict_info_hash,
)
from app.services.stream_aggregator import (
    UnifiedStreamAggregator,
    build_playback_options_tree,
    score_variant,
    strategy_for_content_kind,
)
from app.services.stream_models import StreamVariantDTO


def _mk_variant(
    *,
    vid: str,
    transport: str = "http",
    source_id: str = "src_1",
    source_name: str = "Source",
    provider_key: str = "online_extractors",
    studio_key: str = "lostfilm",
    studio_name: str = "LostFilm",
    audio_type: str = "DUB",
    audio_mode: str = "MVO",
    language: str = "ru",
    height: int = 1080,
    container: str = "hls",
    video_codecs: tuple[str, ...] = ("H264",),
    video_codec: str = "H264",
    source_type: str = "WEB-DL",
    bit_depth: int = 8,
    hdr_formats: tuple[str, ...] = (),
    is_hi10p: bool = False,
    is_dv_p5: bool = False,
    seeders: int = 0,
    size_bytes: int = 0,
    stream_url: str | None = "https://cdn.example/stream.m3u8",
    info_hash: str | None = None,
    raw_title: str = "",
) -> StreamVariantDTO:
    return StreamVariantDTO(
        variant_id=vid,
        transport=transport,  # type: ignore[arg-type]
        source_id=source_id,
        source_name=source_name,
        provider_key=provider_key,
        studio_key=studio_key,
        studio_name=studio_name,
        audio_type=audio_type,  # type: ignore[arg-type]
        audio_mode=audio_mode,
        language=language,
        resolution_height=height,
        quality_label=f"{height}p",
        video_codecs=video_codecs,
        video_codec=video_codec,
        source_type=source_type,
        bit_depth=bit_depth,
        hdr_formats=hdr_formats,
        is_hi10p=is_hi10p,
        is_dv_p5=is_dv_p5,
        container=container,
        stream_url=stream_url if transport == "http" else None,
        info_hash=info_hash,
        magnet_or_link=f"magnet:?xt=urn:btih:{info_hash}" if info_hash else None,
        seeders=seeders,
        size_bytes=size_bytes,
        raw_title=raw_title or f"Release {height}p {studio_name}",
    )


class _StubDB:
    def __init__(self, sources: list[dict[str, Any]], ts_enabled: bool = True) -> None:
        self._sources = sources
        self._ts_enabled = ts_enabled

    async def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if "FROM sources" in query:
            return list(self._sources)
        return []

    async def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        if "FROM app_settings" in query:
            if self._ts_enabled:
                return {"value_json": '{"enabled": true, "url": "http://127.0.0.1:8090"}'}
            return {"value_json": '{"enabled": false, "url": ""}'}
        if "FROM title_external_ids" in query:
            return {
                "title_id": str(params[0]) if params else "t_1",
                "imdb_id": "tt1234567",
                "tmdb_id": 100,
                "tmdb_media_type": "tv",
                "kp_id": None,
                "thetvdb_id": None,
                "tvmaze_id": None,
                "mal_id": None,
                "anilist_id": None,
                "shikimori_id": None,
                "aniliberty_alias": None,
                "rezka_url": None,
            }
        return None

    async def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        return None


class _StubRegistry:
    def __init__(self, providers: dict[str, Any]) -> None:
        self._providers = providers
        self.http_client = None

    def get(self, key: str) -> Any:
        return self._providers.get(key)


# ---------------------------------------------------------------------------
# 1. PTT/RTN Release Parser & Dorama/Anime Studios
# ---------------------------------------------------------------------------


def test_ptt_parser_separates_fields_and_detects_dorama_fsgs() -> None:
    # Dorama FSG Mania + WEB-DL + H264
    p_mania = parse_audio_and_codecs(
        "Goblin S01E01 1080p WEB-DL H.264 [ФСГ Мания / Sub]",
    )
    assert p_mania.audio_studio_key == "mania_sub"
    assert p_mania.audio_type == "SUB"
    assert p_mania.resolution_height == 1080
    assert p_mania.source_type == "WEB-DL"
    assert p_mania.video_codec == "H264"
    assert p_mania.bit_depth == 8
    assert p_mania.is_hi10p is False
    assert p_mania.is_dv_p5 is False

    # SoftBox dorama dub
    p_softbox = parse_audio_and_codecs("Vincenzo S01E01-20 1080p WEBRip SoftBox")
    assert p_softbox.audio_studio_key == "softbox"
    assert p_softbox.audio_type == "DUB"
    assert p_softbox.source_type == "WEBRIP"

    # DubLik TV, STEPonee, HighHopes, FSG Cardinals/Bears/Zipper/Альянс
    assert parse_audio_and_codecs("Drama E01 1080p DubLik TV").studio_key == "dublik"
    assert parse_audio_and_codecs("Drama E01 1080p STEPonee").studio_key == "steponee"
    assert parse_audio_and_codecs("Drama E01 1080p HighHopes").studio_key == "highhopes"
    assert parse_audio_and_codecs("Drama E01 [FSG Cardinals]").studio_key == "cardinals_sub"
    assert parse_audio_and_codecs("Drama E01 [ФСГ Bears]").studio_key == "bears_sub"
    assert parse_audio_and_codecs("Drama E01 [ФСГ Zipper]").studio_key == "zipper_sub"
    assert parse_audio_and_codecs("Drama E01 [ФСГ Альянс]").studio_key == "alliance_sub"

    # No false positives on ordinary movie titles containing substrings like "Bears" or "Mania"
    fp_bears = parse_audio_and_codecs("Brother Bear and The Bears 2003 1080p BDRip LostFilm")
    assert fp_bears.studio_key == "lostfilm"
    fp_mania = parse_audio_and_codecs("WrestleMania 2024 1080p WEB-DL RHS")
    assert fp_mania.studio_key == "rhs"


def test_video_release_details_dv_p5_vs_dv_hdr10_and_hi10p() -> None:
    # Standalone DV -> Profile 5 (is_dv_p5=True)
    dv_only = extract_video_release_details("Dune Part Two 2024 2160p WEB-DL DV H.265")
    assert dv_only["video_codec"] == "HEVC"
    assert dv_only["is_dv_p5"] is True
    assert "DV" in dv_only["hdr_formats"]

    # DV + HDR10 hybrid (Profile 8.1) -> is_dv_p5=False
    dv_hdr = extract_video_release_details("Dune Part Two 2024 2160p BluRay Remux DV HDR10 HEVC")
    assert dv_hdr["source_type"] == "REMUX"
    assert dv_hdr["is_dv_p5"] is False
    assert "DV" in dv_hdr["hdr_formats"] and "HDR10" in dv_hdr["hdr_formats"]

    # Hi10P 10-bit H.264 anime fansub
    hi10 = extract_video_release_details("[SubsPlease] Frieren - 01 (1080p Hi10P x264) [ABC12345].mkv")
    assert hi10["video_codec"] == "H264"
    assert hi10["bit_depth"] == 10
    assert hi10["is_hi10p"] is True

    # CAMRip source type
    assert extract_source_type("Movie 2025 1080p TS CAMRip Dub") == "CAM"

    # parse_torrent_metadata carries all structured PTT/RTN fields
    tm = parse_torrent_metadata("Breaking Bad S01E01 2160p BDRemux HDR10+ HEVC 10bit LostFilm")
    assert tm["source_type"] == "REMUX"
    assert tm["video_codec"] == "HEVC"
    assert tm["bit_depth"] == 10
    assert "HDR10+" in tm["hdr_formats"]
    assert tm["audio_studio_key"] == "lostfilm"


# ---------------------------------------------------------------------------
# 2. Content-Dependent Hybrid Scoring & Web Codec Penalties
# ---------------------------------------------------------------------------


def test_content_dependent_scoring_movie_dorama_anime_and_sticky_prefs() -> None:
    assert strategy_for_content_kind("MOVIE") == "torrent_first"
    assert strategy_for_content_kind("SERIES") == "torrent_first"
    assert strategy_for_content_kind("DORAMA") == "hybrid"
    assert strategy_for_content_kind("ANIME") == "direct_first"
    assert strategy_for_content_kind("DONGHUA") == "direct_first"

    http_1080 = _mk_variant(
        vid="v_http",
        transport="http",
        source_id="src_http",
        studio_key="softbox",
        studio_name="SoftBox",
        height=1080,
        container="hls",
    )
    tor_live = _mk_variant(
        vid="v_tor_live",
        transport="torrent",
        source_id="src_tor",
        studio_key="softbox",
        studio_name="SoftBox",
        height=1080,
        container="mkv",
        seeders=25,
        info_hash="a" * 40,
    )
    tor_weak = _mk_variant(
        vid="v_tor_weak",
        transport="torrent",
        source_id="src_tor",
        studio_key="softbox",
        studio_name="SoftBox",
        height=1080,
        container="mkv",
        seeders=1,
        info_hash="b" * 40,
    )

    # MOVIE / SERIES: live torrent >= 3 seeders beats HTTP; weak 1-seeder torrent loses to HTTP
    assert score_variant(tor_live, content_kind="MOVIE") > score_variant(http_1080, content_kind="MOVIE")
    assert score_variant(http_1080, content_kind="MOVIE") > score_variant(tor_weak, content_kind="MOVIE")

    # ANIME / DONGHUA: direct HTTP beats live torrent
    assert score_variant(http_1080, content_kind="ANIME") > score_variant(tor_live, content_kind="ANIME")
    assert score_variant(http_1080, content_kind="DONGHUA") > score_variant(tor_live, content_kind="DONGHUA")

    # DORAMA: parity — 1080p torrent beats 720p HTTP, and matching studio HTTP beats non-matching torrent
    http_720 = _mk_variant(
        vid="v_http_720",
        transport="http",
        studio_key="softbox",
        studio_name="SoftBox",
        height=720,
    )
    assert score_variant(tor_live, content_kind="DORAMA", preferred_voiceovers=["SoftBox"]) > score_variant(
        http_720, content_kind="DORAMA", preferred_voiceovers=["SoftBox"]
    )

    # Sticky preferences boost preferred_transport / preferred_info_hash cleanly
    s_sticky = score_variant(
        tor_live,
        content_kind="ANIME",
        preferred_transport="torrent",
        preferred_info_hash="a" * 40,
    )
    s_http_anime = score_variant(
        http_1080,
        content_kind="ANIME",
        preferred_transport="torrent",
        preferred_info_hash="a" * 40,
    )
    assert s_sticky > s_http_anime


def test_web_full_penalties_dv_p5_hi10p_hevc_and_android_tv_exempt() -> None:
    h264_8 = _mk_variant(vid="v_h264", transport="torrent", video_codec="H264", bit_depth=8, seeders=40)
    hevc_10 = _mk_variant(
        vid="v_hevc",
        transport="torrent",
        video_codecs=("HEVC", "10bit"),
        video_codec="HEVC",
        bit_depth=10,
        seeders=40,
    )
    hi10p = _mk_variant(
        vid="v_hi10p",
        transport="torrent",
        video_codecs=("H264", "10bit"),
        video_codec="H264",
        bit_depth=10,
        is_hi10p=True,
        seeders=40,
    )
    dv_p5 = _mk_variant(
        vid="v_dv5",
        transport="torrent",
        video_codecs=("HEVC", "DV"),
        video_codec="HEVC",
        hdr_formats=("DV",),
        is_dv_p5=True,
        seeders=40,
    )

    s_h264 = score_variant(h264_8, ui_mode="web_full")
    s_hevc = score_variant(hevc_10, ui_mode="web_full")
    s_hi10p = score_variant(hi10p, ui_mode="web_full")
    s_dv5 = score_variant(dv_p5, ui_mode="web_full")

    assert s_h264 > s_hevc > s_hi10p > s_dv5
    assert s_h264 - s_hi10p == pytest.approx(95.0, abs=0.5)
    assert s_h264 - s_dv5 == pytest.approx(110.0, abs=0.5)

    # Android TV has hardware decoding -> no penalties
    assert score_variant(h264_8, ui_mode="android_tv") == pytest.approx(
        score_variant(dv_p5, ui_mode="android_tv"), abs=0.5
    )

    # All variants (including DV P5 / Hi10P / HEVC) remain present in PlaybackOptionsTree with warnings
    tree = build_playback_options_tree(
        [h264_8, hevc_10, hi10p, dv_p5],
        active_variant=h264_8,
        strategy="torrent_first",
        torrents_enabled=True,
        torrents_searched=True,
        source_stats={},
        ui_mode="web_full",
    )
    releases = tree["voiceovers"][0]["qualities"][0]["releases"]
    by_id = {r["variant_id"]: r for r in releases}
    assert len(by_id) == 4
    assert by_id["v_h264"]["web_compat_warning"] is None
    assert by_id["v_hevc"]["web_compat_warning"] == "hevc"
    assert by_id["v_hi10p"]["web_compat_warning"] == "hi10p"
    assert by_id["v_dv5"]["web_compat_warning"] == "dolby_vision_p5"


# ---------------------------------------------------------------------------
# 3. Single-Flight, Two-Wave Anime Fallback & Safe Early-Return
# ---------------------------------------------------------------------------


def test_single_flight_deduplicates_concurrent_collect_pool() -> None:
    async def _run() -> None:
        provider_calls = 0

        class _SlowOnceProvider:
            async def collect_variants(self, ctx: Any) -> list[StreamVariantDTO]:
                nonlocal provider_calls
                provider_calls += 1
                await asyncio.sleep(0.08)
                return [
                    _mk_variant(
                        vid="v_sf_1",
                        transport="torrent",
                        source_id="src_jac",
                        provider_key="jacred",
                        seeders=40,
                        info_hash="c" * 40,
                    )
                ]

        db = _StubDB(
            [{"source_id": "src_jac", "name": "JacRed", "provider_key": "jacred", "enabled": 1, "priority": 10, "stream_priority": 10}],
            ts_enabled=True,
        )
        reg = _StubRegistry({"jacred": _SlowOnceProvider()})
        cache = TTLLRUCache(max_size=32, ttl_sec=60.0, copy_values=False)
        title_row = {"title_id": "t_sf", "type": "MOVIE", "content_kind": "MOVIE", "title": "Test", "year": 2024}
        ep_row = {"episode_id": "ep_sf", "season_number": 1, "episode_number": 1, "external_episode_id": "1"}

        res1, res2 = await asyncio.gather(
            UnifiedStreamAggregator.collect_pool(db, reg, title_row=title_row, ep_row=ep_row, variant_pool_cache=cache),
            UnifiedStreamAggregator.collect_pool(db, reg, title_row=title_row, ep_row=ep_row, variant_pool_cache=cache),
        )
        assert provider_calls == 1
        assert len(res1[0].variants) == 1
        assert len(res2[0].variants) == 1

    asyncio.run(_run())


def test_anime_two_wave_skips_torrents_on_wave1_hit_and_falls_back_on_miss_or_explicit_request() -> None:
    async def _run() -> None:
        torrent_calls = 0
        http_variants_to_return: list[StreamVariantDTO] = [
            _mk_variant(
                vid="v_al_1080",
                transport="http",
                source_id="src_online",
                provider_key="online_extractors",
                studio_key="anilibria",
                studio_name="AniLibria",
                height=1080,
                stream_url="https://aniliberty.example/ep1.m3u8",
            )
        ]

        class _MockOnline:
            async def collect_variants(self, ctx: Any) -> list[StreamVariantDTO]:
                return list(http_variants_to_return)

        class _MockJacRed:
            async def collect_variants(self, ctx: Any) -> list[StreamVariantDTO]:
                nonlocal torrent_calls
                torrent_calls += 1
                return [
                    _mk_variant(
                        vid="v_nyaa_dub",
                        transport="torrent",
                        source_id="src_jac",
                        provider_key="jacred",
                        studio_key="anidub",
                        studio_name="AniDUB",
                        height=1080,
                        seeders=35,
                        info_hash="d" * 40,
                    )
                ]

        db = _StubDB(
            [
                {"source_id": "src_online", "name": "AniLiberty", "provider_key": "online_extractors", "enabled": 1, "priority": 10, "stream_priority": 10},
                {"source_id": "src_jac", "name": "JacRed", "provider_key": "jacred", "enabled": 1, "priority": 20, "stream_priority": 20},
            ],
            ts_enabled=True,
        )
        reg = _StubRegistry({"online_extractors": _MockOnline(), "jacred": _MockJacRed()})
        cache = TTLLRUCache(max_size=32, ttl_sec=60.0, copy_values=False)
        title_row = {"title_id": "t_anime", "type": "SERIES", "content_kind": "ANIME", "title": "Frieren", "year": 2023}
        ep_row = {"episode_id": "ep_a1", "season_number": 1, "episode_number": 1, "external_episode_id": "1"}

        # Case A: Wave 1 satisfies preferred studio AniLibria -> Wave 2 NOT called, torrents_searched=False
        pool1, _cached, _, _ = await UnifiedStreamAggregator.collect_pool(
            db,
            reg,
            title_row=title_row,
            ep_row=ep_row,
            preferred_voiceovers=["AniLibria"],
            variant_pool_cache=cache,
        )
        assert torrent_calls == 0
        assert pool1.strategy == "direct_first"
        assert pool1.torrents_searched is False
        assert len(pool1.variants) == 1

        # Case B: User clicks "Найти на торрентах" (include_torrents=True) -> upgrades cached pool with Wave 2!
        pool2, _cached2, _, _ = await UnifiedStreamAggregator.collect_pool(
            db,
            reg,
            title_row=title_row,
            ep_row=ep_row,
            preferred_voiceovers=["AniLibria"],
            include_torrents=True,
            variant_pool_cache=cache,
        )
        assert torrent_calls == 1
        assert pool2.torrents_searched is True
        assert {v.transport for v in pool2.variants} == {"http", "torrent"}

        # Case C: Preferred studio AniDUB missing in Wave 1 -> automatic Wave 2 fallback!
        cache.clear()
        pool3, _, _, _ = await UnifiedStreamAggregator.collect_pool(
            db,
            reg,
            title_row=title_row,
            ep_row=ep_row,
            preferred_voiceovers=["AniDUB"],
            variant_pool_cache=cache,
        )
        assert torrent_calls == 2
        assert pool3.torrents_searched is True
        assert any(v.studio_key == "anidub" and v.transport == "torrent" for v in pool3.variants)

    asyncio.run(_run())


def test_safe_early_return_cancels_slow_source_after_grace_window() -> None:
    async def _run() -> None:
        slow_cancelled = False

        class _FastJacRed:
            async def collect_variants(self, ctx: Any) -> list[StreamVariantDTO]:
                await asyncio.sleep(0.02)
                return [
                    _mk_variant(
                        vid="v_fast_tor",
                        transport="torrent",
                        source_id="src_fast",
                        provider_key="jacred",
                        height=1080,
                        seeders=50,
                        info_hash="e" * 40,
                    )
                ]

        class _VerySlowTorznab:
            async def collect_variants(self, ctx: Any) -> list[StreamVariantDTO]:
                nonlocal slow_cancelled
                try:
                    await asyncio.sleep(5.0)
                    return []
                except asyncio.CancelledError:
                    slow_cancelled = True
                    raise

        db = _StubDB(
            [
                {"source_id": "src_fast", "name": "FastJacRed", "provider_key": "jacred", "enabled": 1, "priority": 10, "stream_priority": 10},
                {"source_id": "src_slow", "name": "SlowTorznab", "provider_key": "torznab", "enabled": 1, "priority": 20, "stream_priority": 20},
            ],
            ts_enabled=True,
        )
        reg = _StubRegistry({"jacred": _FastJacRed(), "torznab": _VerySlowTorznab()})
        title_row = {"title_id": "t_er", "type": "MOVIE", "content_kind": "MOVIE", "title": "Dune", "year": 2024}
        ep_row = {"episode_id": "ep_er", "season_number": 1, "episode_number": 1, "external_episode_id": "1"}

        started = time.monotonic()
        pool, _, _, _ = await UnifiedStreamAggregator.collect_pool(
            db,
            reg,
            title_row=title_row,
            ep_row=ep_row,
            fanout_timeout_sec=3.0,
            early_return_grace_sec=0.15,
        )
        elapsed = time.monotonic() - started
        assert elapsed < 1.0  # returned well before the 3.0s global deadline!
        assert slow_cancelled is True
        assert pool.source_stats["src_slow"]["status"] == "timeout"
        assert len(pool.variants) == 1

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. FFmpegRemuxGuard (Concurrency Cap, Seek Replacement, Shutdown & Validation)
# ---------------------------------------------------------------------------


class _MockSubprocess:
    def __init__(self, pid: int = 0) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self._done = asyncio.Event()

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15
        self._done.set()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self._done.set()

    async def wait(self) -> int:
        await self._done.wait()
        return int(self.returncode or 0)


def test_ffmpeg_remux_guard_cap_seek_replacement_and_shutdown() -> None:
    async def _run() -> None:
        guard = FFmpegRemuxGuard(max_concurrent=2, acquire_timeout_sec=0.12, terminate_grace_sec=0.2)

        # Acquire 2 slots on 2 distinct streams
        s1 = await guard.acquire("127.0.0.1:" + "a" * 40 + ":1")
        p1 = _MockSubprocess()
        assert guard.attach_process(s1, p1) is True

        s2 = await guard.acquire("127.0.0.1:" + "b" * 40 + ":1")
        p2 = _MockSubprocess()
        assert guard.attach_process(s2, p2) is True
        assert guard.active_count == 2

        # 3rd distinct stream hits concurrency cap -> RemuxBusyError (HTTP 503 REMUX_BUSY)
        with pytest.raises(RemuxBusyError):
            await guard.acquire("127.0.0.1:" + "c" * 40 + ":1")

        # Seeking on stream 1 (same client+hash+index) replaces p1 cleanly without hitting 503!
        s1_seek = await guard.acquire("127.0.0.1:" + "a" * 40 + ":1")
        p1_seek = _MockSubprocess()
        assert guard.attach_process(s1_seek, p1_seek) is True
        assert p1.terminated is True
        assert guard.active_count == 2

        # Lifespan shutdown kills all remaining active processes
        killed_count = await guard.shutdown_all()
        assert killed_count == 2
        assert p1_seek.terminated is True
        assert p2.terminated is True
        assert guard.active_count == 0

    asyncio.run(_run())


def test_ffmpeg_remux_validation_args_and_credential_scrubbing() -> None:
    # Strict 40-char SHA1 validation
    assert validate_strict_info_hash("A" * 40) == "a" * 40
    assert validate_strict_info_hash("magnet:?xt=urn:btih:" + "f" * 40) == "f" * 40
    assert validate_strict_info_hash("short12345") is None
    assert validate_strict_info_hash("z" * 40) is None
    assert validate_strict_info_hash("http://evil.local/x") is None

    # URL validation & credential scrubbing
    assert validate_http_url("http://127.0.0.1:8090") is True
    assert validate_http_url("file:///etc/passwd") is False
    assert validate_http_url("javascript:alert(1)") is False
    assert scrub_url_credentials("error opening http://admin:s3cr3t@127.0.0.1:8090/stream") == (
        "error opening http://***@127.0.0.1:8090/stream"
    )

    # Safe FFmpeg argv includes ARM64 bounds & audio_index mapping
    args = build_ffmpeg_remux_args("/usr/bin/ffmpeg", "http://127.0.0.1:8090/stream", start=120.5, audio_index=2)
    assert "-nostdin" in args
    assert "-probesize" in args and "5M" in args
    assert "-analyzeduration" in args and "5000000" in args
    assert "-max_muxing_queue_size" in args and "1024" in args
    assert "-ss" in args and "120.500" in args
    assert "0:a:2?" in args
