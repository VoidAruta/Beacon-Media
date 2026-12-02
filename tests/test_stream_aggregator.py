"""Unit tests for Stages 3–4: UnifiedStreamAggregator, scoring matrix, Tier-1 RAM cache, smart MKV remux & streaming resilience."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.core.cache import TTLLRUCache
from app.services.stream_aggregator import (
    UnifiedStreamAggregator,
    build_audio_groups,
    deduplicate_and_cap_variants,
    pool_cache_key,
    score_variant,
)
from app.services.stream_models import StreamVariantDTO, make_variant_id


# ---------------------------------------------------------------------------
# Lightweight in-memory DB & Registry fakes (no real network / SQLite WAL)
# ---------------------------------------------------------------------------


class _FakeRow(dict):
    """Dict with sqlite3.Row-compatible .keys() and item access."""


class _FakeDB:
    def __init__(
        self,
        sources: list[dict[str, Any]],
        *,
        torrserver_cfg: dict[str, Any] | None = None,
    ) -> None:
        self.sources = [_FakeRow(s) for s in sources]
        self.torrserver_cfg = torrserver_cfg or {
            "enabled": True,
            "url": "http://127.0.0.1:8090",
            "username": "",
            "password": "",
            "prefer_remux_for_mkv": False,
        }
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
        low = sql.lower()
        if "from sources" in low:
            return [s for s in self.sources if int(s.get("enabled", 1)) == 1]
        return []

    async def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> Any | None:
        low = sql.lower()
        if "from sources" in low and params:
            sid = str(params[0])
            for s in self.sources:
                if str(s["source_id"]) == sid:
                    return s
        if "from app_settings" in low:
            return _FakeRow({"value_json": json.dumps(self.torrserver_cfg)})
        if "from title_external_ids" in low:
            return _FakeRow(
                {
                    "title_id": "ttl_1",
                    "tmdb_id": 123,
                    "tmdb_media_type": "tv",
                    "imdb_id": "tt0944947",
                    "kp_id": None,
                    "shikimori_id": None,
                    "mal_id": None,
                    "anilist_id": None,
                    "thetvdb_id": None,
                    "tvmaze_id": None,
                    "aniliberty_alias": None,
                    "rezka_url": None,
                    "match_source": None,
                    "match_label": None,
                    "match_confidence": None,
                }
            )
        return None

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.executed.append((sql, params))


class _FakeRegistry:
    def __init__(self, providers: dict[str, Any]) -> None:
        self._providers = providers
        self.http_client = object()
        self.proxy_manager = None

    def get(self, key: str) -> Any | None:
        return self._providers.get(key)


def _sample_title_and_ep() -> tuple[dict[str, Any], dict[str, Any]]:
    title_row = {
        "title_id": "ttl_1",
        "source_id": "src_tmdb",
        "external_id": "tmdb_123",
        "type": "SERIES",
        "content_kind": "SERIES",
        "title": "Игра престолов",
        "original_title": "Game of Thrones",
        "romaji_title": None,
        "year": 2011,
        "poster_url": "https://img.example/got.jpg",
        "episodes_count": 10,
    }
    ep_row = {
        "episode_id": "ep_s01_e01",
        "season_number": 1,
        "episode_number": 1,
        "external_episode_id": "tt0944947:1:1",
        "duration_sec": 3600,
    }
    return title_row, ep_row


def _make_variant(
    *,
    vid: str,
    transport: str = "http",
    source_id: str = "src_1",
    source_name: str = "HDRezka",
    provider_key: str = "online_extractors",
    studio_key: str = "lostfilm",
    studio_name: str = "LostFilm",
    audio_type: str = "DUB",
    language: str = "ru",
    resolution_height: int = 1080,
    container: str = "hls",
    video_codecs: tuple[str, ...] = ("H264",),
    stream_url: str | None = "https://cdn.example/stream.m3u8",
    magnet_or_link: str | None = None,
    info_hash: str | None = None,
    seeders: int = 0,
    size_bytes: int = 0,
    lazy_resolve: dict[str, Any] | None = None,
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
        language=language,
        resolution_height=resolution_height,
        quality_label=f"{resolution_height}p",
        video_codecs=video_codecs,
        container=container,  # type: ignore[arg-type]
        stream_url=stream_url if transport == "http" else None,
        magnet_or_link=magnet_or_link if transport == "torrent" else None,
        info_hash=info_hash if transport == "torrent" else None,
        seeders=seeders,
        size_bytes=size_bytes,
        raw_title=f"Game of Thrones S01E01 {resolution_height}p {studio_name}",
        lazy_resolve=lazy_resolve,
    )


# ---------------------------------------------------------------------------
# 1. Scoring Matrix Tests (score_variant)
# ---------------------------------------------------------------------------


def test_score_variant_exact_studio_vs_language_and_http_vs_torrent() -> None:
    priorities = {"src_http": 20, "src_tor": 20}

    http_lostfilm_1080 = _make_variant(
        vid="v_http_lf_1080",
        transport="http",
        source_id="src_http",
        studio_key="lostfilm",
        studio_name="LostFilm",
        resolution_height=1080,
        container="hls",
    )
    tor_lostfilm_1080 = _make_variant(
        vid="v_tor_lf_1080",
        transport="torrent",
        source_id="src_tor",
        studio_key="lostfilm",
        studio_name="LostFilm",
        resolution_height=1080,
        container="mkv",
        seeders=60,
        size_bytes=2 * 1024**3,
    )
    http_other_1080 = _make_variant(
        vid="v_http_other_1080",
        transport="http",
        source_id="src_http",
        studio_key="hdrezka",
        studio_name="HDRezka Studio",
        resolution_height=1080,
        container="hls",
    )
    http_lostfilm_480 = _make_variant(
        vid="v_http_lf_480",
        transport="http",
        source_id="src_http",
        studio_key="lostfilm",
        studio_name="LostFilm",
        resolution_height=480,
        container="hls",
    )
    tor_dead_seeders = _make_variant(
        vid="v_tor_dead",
        transport="torrent",
        source_id="src_tor",
        studio_key="lostfilm",
        studio_name="LostFilm",
        resolution_height=1080,
        container="mkv",
        seeders=0,
    )

    s_http_lf = score_variant(
        http_lostfilm_1080,
        preferred_voiceovers=["LostFilm"],
        target_height=1080,
        ui_mode="web_full",
        source_priorities=priorities,
    )
    s_tor_lf = score_variant(
        tor_lostfilm_1080,
        preferred_voiceovers=["LostFilm"],
        target_height=1080,
        ui_mode="web_full",
        source_priorities=priorities,
    )
    s_http_other = score_variant(
        http_other_1080,
        preferred_voiceovers=["LostFilm"],
        target_height=1080,
        ui_mode="web_full",
        source_priorities=priorities,
    )
    s_http_480 = score_variant(
        http_lostfilm_480,
        preferred_voiceovers=["LostFilm"],
        target_height=1080,
        ui_mode="web_full",
        source_priorities=priorities,
    )
    s_tor_dead = score_variant(
        tor_dead_seeders,
        preferred_voiceovers=["LostFilm"],
        target_height=1080,
        ui_mode="web_full",
        source_priorities=priorities,
    )

    # Hybrid Torrent-First for MOVIE/SERIES: live torrent (seeders >= 3) beats HTTP at equal voiceover+1080p
    assert s_tor_lf > s_http_lf
    # Direct-First for ANIME: HTTP beats torrent at equal voiceover+1080p
    s_http_anime = score_variant(
        http_lostfilm_1080,
        preferred_voiceovers=["LostFilm"],
        target_height=1080,
        ui_mode="web_full",
        content_kind="ANIME",
        source_priorities=priorities,
    )
    s_tor_anime = score_variant(
        tor_lostfilm_1080,
        preferred_voiceovers=["LostFilm"],
        target_height=1080,
        ui_mode="web_full",
        content_kind="ANIME",
        source_priorities=priorities,
    )
    assert s_http_anime > s_tor_anime
    # Desired voiceover 1080p torrent beats wrong voiceover HTTP 1080p
    assert s_tor_lf > s_http_other
    # Desired voiceover 1080p torrent beats desired voiceover HTTP 480p
    assert s_tor_lf > s_http_480
    # Zero seeders gets -300 penalty and drops way below live torrent
    assert s_tor_lf - s_tor_dead >= 350.0


def test_score_variant_heavy_mkv_hevc_and_2160p_target_and_anime_original() -> None:
    light_mp4 = _make_variant(
        vid="v_mp4",
        transport="torrent",
        resolution_height=1080,
        container="mp4",
        video_codecs=("H264",),
        seeders=30,
        size_bytes=2 * 1024**3,
    )
    heavy_hevc_mkv = _make_variant(
        vid="v_hevc_mkv",
        transport="torrent",
        resolution_height=1080,
        container="mkv",
        video_codecs=("HEVC",),
        seeders=30,
        size_bytes=6 * 1024**3,  # > 4GB episode limit
    )
    s_mp4 = score_variant(light_mp4, ui_mode="web_full", content_type="SERIES")
    s_heavy = score_variant(heavy_hevc_mkv, ui_mode="web_full", content_type="SERIES")
    # +30 mp4 vs (-60 HEVC - 25 heavy mkv) = 115 pt difference
    assert s_mp4 - s_heavy == pytest.approx(115.0, abs=0.5)

    # 2160p target should prefer 2160p over 1080p
    v_4k = _make_variant(vid="v4k", resolution_height=2160, container="hls")
    v_1080 = _make_variant(vid="v1080", resolution_height=1080, container="hls")
    assert score_variant(v_4k, target_height=2160) > score_variant(v_1080, target_height=2160)
    assert score_variant(v_1080, target_height=1080) > score_variant(v_4k, target_height=1080)

    # Anime prefer_anime_original_no_subs=True prefers ORIGINAL ja torrent over Russian DUB HTTP
    anime_dub_http = _make_variant(
        vid="v_anilib",
        transport="http",
        studio_key="anilibria",
        studio_name="AniLibria",
        audio_type="DUB",
        language="ru",
        resolution_height=1080,
    )
    anime_raw_tor = _make_variant(
        vid="v_raw",
        transport="torrent",
        studio_key="original",
        studio_name="Оригинал (Японский)",
        audio_type="ORIGINAL",
        language="ja",
        resolution_height=1080,
        seeders=25,
    )
    assert score_variant(
        anime_raw_tor,
        content_kind="ANIME",
        prefer_anime_original_no_subs=True,
    ) > score_variant(
        anime_dub_http,
        content_kind="ANIME",
        prefer_anime_original_no_subs=True,
    )


def test_deduplicate_and_cap_variants_and_audio_groups() -> None:
    many = [
        _make_variant(
            vid=f"v_{i}",
            transport="torrent",
            info_hash=f"{i:040x}",
            magnet_or_link=f"magnet:?xt=urn:btih:{i:040x}",
            seeders=100 - i,
            studio_key="lostfilm" if i % 2 == 0 else "kubik_v_kube",
            studio_name="LostFilm" if i % 2 == 0 else "Кубик в Кубе",
        )
        for i in range(85)
    ]
    # Add duplicate info_hash with lower seeders
    many.append(
        _make_variant(
            vid="v_dup_low",
            transport="torrent",
            info_hash=f"{0:040x}",
            magnet_or_link=f"magnet:?xt=urn:btih:{0:040x}",
            seeders=1,
            studio_key="lostfilm",
            studio_name="LostFilm",
        )
    )
    # Add an HTTP variant for LostFilm too
    many.append(
        _make_variant(
            vid="v_http_lf",
            transport="http",
            studio_key="lostfilm",
            studio_name="LostFilm",
            resolution_height=720,
            stream_url="https://cdn.example/lf_720.m3u8",
        )
    )
    capped = deduplicate_and_cap_variants(many, max_variants=60)
    assert len(capped) == 60
    assert all(v.variant_id != "v_dup_low" for v in capped)

    groups = build_audio_groups(capped)
    lf_group = next(g for g in groups if g.studio_key == "lostfilm")
    assert set(lf_group.transports) == {"http", "torrent"}
    assert 1080 in lf_group.qualities and 720 in lf_group.qualities


# ---------------------------------------------------------------------------
# 2. Parallel Fan-Out + Single-Pass Stremio + Timeout Cancellation
# ---------------------------------------------------------------------------


def test_parallel_fanout_combines_http_and_torrents_and_cancels_slow_source() -> None:
    async def _run() -> None:
        stremio_calls = 0
        slow_cancelled = False

        class _MockOnline:
            async def collect_variants(self, ctx: Any) -> list[StreamVariantDTO]:
                await asyncio.sleep(0.02)
                return [
                    _make_variant(
                        vid="v_rezka_1080",
                        transport="http",
                        source_id="src_online",
                        source_name="HDRezka",
                        studio_key="hdrezka",
                        studio_name="HDRezka Studio",
                        resolution_height=1080,
                        stream_url="https://rezka.example/1080.m3u8",
                    )
                ]

        class _MockStremio:
            async def collect_variants(
                self, ctx: Any, *, source_name: str | None = None, include_torrents: bool = True
            ) -> list[StreamVariantDTO]:
                nonlocal stremio_calls
                stremio_calls += 1
                await asyncio.sleep(0.02)
                out = [
                    _make_variant(
                        vid="v_stremio_http",
                        transport="http",
                        source_id="src_stremio",
                        source_name=source_name or "Stremio",
                        provider_key="stremio_addon",
                        studio_key="dub",
                        studio_name="Дубляж",
                        resolution_height=720,
                        stream_url="https://stremio.example/720.m3u8",
                    )
                ]
                if include_torrents:
                    out.append(
                        _make_variant(
                            vid="v_stremio_tor",
                            transport="torrent",
                            source_id="src_stremio",
                            source_name="Torrentio",
                            provider_key="stremio_addon",
                            studio_key="lostfilm",
                            studio_name="LostFilm",
                            resolution_height=1080,
                            info_hash="a" * 40,
                            magnet_or_link=f"magnet:?xt=urn:btih:{'a' * 40}",
                            seeders=45,
                        )
                    )
                return out

        class _MockJacRed:
            async def collect_variants(self, ctx: Any) -> list[StreamVariantDTO]:
                await asyncio.sleep(0.02)
                return [
                    _make_variant(
                        vid="v_jacred_2160",
                        transport="torrent",
                        source_id="src_jacred",
                        source_name="JacRed (RuTracker)",
                        provider_key="jacred",
                        studio_key="kubik_v_kube",
                        studio_name="Кубик в Кубе",
                        resolution_height=2160,
                        info_hash="b" * 40,
                        magnet_or_link=f"magnet:?xt=urn:btih:{'b' * 40}",
                        seeders=80,
                    )
                ]

        class _MockSlowTorznab:
            async def collect_variants(self, ctx: Any) -> list[StreamVariantDTO]:
                nonlocal slow_cancelled
                try:
                    await asyncio.sleep(5.0)
                    return []
                except asyncio.CancelledError:
                    slow_cancelled = True
                    raise

        sources = [
            {"source_id": "src_online", "name": "Online", "provider_key": "online_extractors", "enabled": 1, "priority": 10, "stream_priority": 10},
            {"source_id": "src_stremio", "name": "Torrentio", "provider_key": "stremio_addon", "enabled": 1, "priority": 20, "stream_priority": 20},
            {"source_id": "src_jacred", "name": "JacRed", "provider_key": "jacred", "enabled": 1, "priority": 30, "stream_priority": 30},
            {"source_id": "src_slow", "name": "SlowTorznab", "provider_key": "torznab", "enabled": 1, "priority": 40, "stream_priority": 40},
        ]
        db = _FakeDB(sources)
        registry = _FakeRegistry(
            {
                "online_extractors": _MockOnline(),
                "stremio_addon": _MockStremio(),
                "jacred": _MockJacRed(),
                "torznab": _MockSlowTorznab(),
            }
        )
        cache = TTLLRUCache(max_size=128, ttl_sec=900.0, copy_values=False)
        title_row, ep_row = _sample_title_and_ep()

        pool, from_cache, _prios, _ext = await UnifiedStreamAggregator.collect_pool(
            db,
            registry,
            title_row=title_row,
            ep_row=ep_row,
            variant_pool_cache=cache,
            fanout_timeout_sec=0.25,
            max_concurrency=4,
        )

        assert from_cache is False
        assert stremio_calls == 1, "Stremio must be queried strictly once per pass"
        assert slow_cancelled is True, "Pending slow tasks must be explicitly cancelled on deadline"
        assert pool.source_stats["src_slow"]["status"] == "timeout"
        vids = {v.variant_id for v in pool.variants}
        assert {"v_rezka_1080", "v_stremio_http", "v_stremio_tor", "v_jacred_2160"}.issubset(vids)
        # Pool must be stored in Tier-1 RAM cache
        assert cache.get(pool_cache_key("ttl_1", "ep_s01_e01")) is pool

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Tier-1 RAM Cache Hit on variant_id Switch & Cache Invalidation
# ---------------------------------------------------------------------------


def test_ram_cache_hit_on_variant_switch_avoids_requery() -> None:
    async def _run() -> None:
        calls = 0

        class _CountingOnline:
            async def collect_variants(self, ctx: Any) -> list[StreamVariantDTO]:
                nonlocal calls
                calls += 1
                return [
                    _make_variant(
                        vid="v_lf_1080",
                        transport="http",
                        source_id="src_online",
                        studio_key="lostfilm",
                        studio_name="LostFilm",
                        resolution_height=1080,
                        stream_url="https://cdn.example/lf_1080.m3u8",
                    ),
                    _make_variant(
                        vid="v_kvk_720",
                        transport="http",
                        source_id="src_online",
                        studio_key="kubik_v_kube",
                        studio_name="Кубик в Кубе",
                        resolution_height=720,
                        stream_url="https://cdn.example/kvk_720.m3u8",
                    ),
                ]

        db = _FakeDB(
            [{"source_id": "src_online", "name": "HDRezka", "provider_key": "online_extractors", "enabled": 1, "priority": 10, "stream_priority": 10}],
            torrserver_cfg={"enabled": False, "url": ""},
        )
        registry = _FakeRegistry({"online_extractors": _CountingOnline()})
        cache = TTLLRUCache(max_size=128, ttl_sec=900.0, copy_values=False)
        title_row, ep_row = _sample_title_and_ep()

        # 1st call: cold cache -> queries provider
        r1 = await UnifiedStreamAggregator.resolve(
            db,
            registry,
            title_row=title_row,
            ep_row=ep_row,
            variant_pool_cache=cache,
        )
        assert r1 is not None
        assert r1.from_cache is False
        assert r1.selected_variant.variant_id == "v_lf_1080"
        assert calls == 1

        # 2nd call: switch to v_kvk_720 -> RAM cache hit, NO provider re-query!
        r2 = await UnifiedStreamAggregator.resolve(
            db,
            registry,
            title_row=title_row,
            ep_row=ep_row,
            variant_id="v_kvk_720",
            force_refresh=False,
            variant_pool_cache=cache,
        )
        assert r2 is not None
        assert r2.from_cache is True
        assert r2.selected_variant.variant_id == "v_kvk_720"
        assert r2.stream_url == "https://cdn.example/kvk_720.m3u8"
        assert calls == 1

        # 3rd call: force_refresh=True -> bypasses cache and re-queries
        r3 = await UnifiedStreamAggregator.resolve(
            db,
            registry,
            title_row=title_row,
            ep_row=ep_row,
            force_refresh=True,
            variant_pool_cache=cache,
        )
        assert r3 is not None
        assert r3.from_cache is False
        assert calls == 2

        # 4th call: prefix invalidation (e.g., match-override) -> triggers fresh query
        cache.invalidate_prefix("pool:ttl_1:")
        r4 = await UnifiedStreamAggregator.resolve(
            db,
            registry,
            title_row=title_row,
            ep_row=ep_row,
            variant_pool_cache=cache,
        )
        assert r4 is not None
        assert r4.from_cache is False
        assert calls == 3

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Lazy HDRezka Translator Materialization Mutates Cached Pool
# ---------------------------------------------------------------------------


def test_lazy_hdrezka_translator_materialized_on_demand_and_cached() -> None:
    async def _run() -> None:
        lazy_calls = 0

        class _LazyOnline:
            async def collect_variants(self, ctx: Any) -> list[StreamVariantDTO]:
                return [
                    _make_variant(
                        vid="v_rezka_primary",
                        transport="http",
                        source_id="src_online",
                        studio_key="dub",
                        studio_name="Дубляж",
                        resolution_height=1080,
                        stream_url="https://rezka.example/dub_1080.m3u8",
                    ),
                    _make_variant(
                        vid="v_rezka_lazy_kvk",
                        transport="http",
                        source_id="src_online",
                        studio_key="kubik_v_kube",
                        studio_name="Кубик в Кубе",
                        resolution_height=1080,
                        stream_url=None,
                        lazy_resolve={
                            "provider": "hdrezka",
                            "rezka_url": "https://rezka.ag/series/got.html",
                            "translator_id": "238",
                            "translator_name": "Кубик в Кубе",
                        },
                    ),
                ]

            async def resolve_hdrezka_lazy_variant(
                self, ctx: Any, lazy_info: dict[str, Any]
            ) -> list[StreamVariantDTO]:
                nonlocal lazy_calls
                lazy_calls += 1
                return [
                    _make_variant(
                        vid="v_kvk_mat_1080",
                        transport="http",
                        source_id="src_online",
                        studio_key="kubik_v_kube",
                        studio_name="Кубик в Кубе",
                        resolution_height=1080,
                        stream_url="https://rezka.example/kvk_1080.m3u8",
                    ),
                    _make_variant(
                        vid="v_kvk_mat_720",
                        transport="http",
                        source_id="src_online",
                        studio_key="kubik_v_kube",
                        studio_name="Кубик в Кубе",
                        resolution_height=720,
                        stream_url="https://rezka.example/kvk_720.m3u8",
                    ),
                ]

        db = _FakeDB(
            [{"source_id": "src_online", "name": "HDRezka", "provider_key": "online_extractors", "enabled": 1, "priority": 10, "stream_priority": 10}],
            torrserver_cfg={"enabled": False, "url": ""},
        )
        registry = _FakeRegistry({"online_extractors": _LazyOnline()})
        cache = TTLLRUCache(max_size=128, ttl_sec=900.0, copy_values=False)
        title_row, ep_row = _sample_title_and_ep()

        # First call picks primary already-resolved Dub (lazy NOT called)
        r1 = await UnifiedStreamAggregator.resolve(
            db,
            registry,
            title_row=title_row,
            ep_row=ep_row,
            variant_pool_cache=cache,
        )
        assert r1 is not None
        assert r1.selected_variant.variant_id == "v_rezka_primary"
        assert lazy_calls == 0

        # User switches to Кубик в Кубе -> materializes lazily once and updates cached pool
        r2 = await UnifiedStreamAggregator.resolve(
            db,
            registry,
            title_row=title_row,
            ep_row=ep_row,
            variant_id="v_rezka_lazy_kvk",
            variant_pool_cache=cache,
        )
        assert r2 is not None
        assert r2.selected_variant.variant_id == "v_kvk_mat_1080"
        assert r2.stream_url == "https://rezka.example/kvk_1080.m3u8"
        assert lazy_calls == 1

        # Subsequent switch to 720p of Кубик в Кубе hits materialized variant in pool (0 extra calls)
        r3 = await UnifiedStreamAggregator.resolve(
            db,
            registry,
            title_row=title_row,
            ep_row=ep_row,
            variant_id="v_kvk_mat_720",
            variant_pool_cache=cache,
        )
        assert r3 is not None
        assert r3.stream_url == "https://rezka.example/kvk_720.m3u8"
        assert lazy_calls == 1

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. TorrServer Failover (1st dead -> 2nd succeeds) & ARM64 MKV Remux Rule
# ---------------------------------------------------------------------------


def test_torrserver_failover_and_arm64_no_forced_mkv_remux() -> None:
    async def _run() -> None:
        h1 = "1" * 40
        h2 = "2" * 40

        class _MockJacRedTwoTorrents:
            async def collect_variants(self, ctx: Any) -> list[StreamVariantDTO]:
                return [
                    _make_variant(
                        vid="v_tor_1_dead",
                        transport="torrent",
                        source_id="src_jacred",
                        source_name="JacRed",
                        provider_key="jacred",
                        studio_key="lostfilm",
                        studio_name="LostFilm",
                        resolution_height=1080,
                        container="mkv",
                        info_hash=h1,
                        magnet_or_link=f"magnet:?xt=urn:btih:{h1}",
                        seeders=120,
                    ),
                    _make_variant(
                        vid="v_tor_2_ok",
                        transport="torrent",
                        source_id="src_jacred",
                        source_name="JacRed",
                        provider_key="jacred",
                        studio_key="lostfilm",
                        studio_name="LostFilm",
                        resolution_height=1080,
                        container="mkv",
                        info_hash=h2,
                        magnet_or_link=f"magnet:?xt=urn:btih:{h2}",
                        seeders=60,
                    ),
                ]

        attempted_links: list[str] = []

        async def _fake_resolve_ts(db: Any, *, link: str, **kwargs: Any) -> dict[str, Any]:
            attempted_links.append(link)
            if h1 in link:
                raise RuntimeError("TorrServer timeout / 0 peers")
            return {
                "ok": True,
                "info_hash": h2,
                "selected_file_id": 1,
                "selected_file": {"id": 1, "name": "S01E01.mkv", "length": 1_800_000_000},
                "files": [{"id": 1, "name": "S01E01.mkv", "length": 1_800_000_000, "is_video": True}],
                "stream_url": f"http://127.0.0.1:8090/stream?link={h2}&index=1&play",
                "torrserver_url": f"http://127.0.0.1:8090/stream?link={h2}&index=1&play",
                "proxy_stream_url": f"/api/web/v1/torrents/stream?hash={h2}&index=1",
                "remux_url": f"/api/web/v1/torrents/remux?hash={h2}&index=1",
                "ffmpeg_available": True,
                "is_mkv": True,
                "duration_sec": 3540,
                "external_links": {"vlc": "vlc://example"},
            }

        db = _FakeDB(
            [{"source_id": "src_jacred", "name": "JacRed", "provider_key": "jacred", "enabled": 1, "priority": 20, "stream_priority": 20}],
            torrserver_cfg={
                "enabled": True,
                "url": "http://127.0.0.1:8090",
                "username": "",
                "password": "",
                "prefer_remux_for_mkv": False,
            },
        )
        registry = _FakeRegistry({"jacred": _MockJacRedTwoTorrents()})
        cache = TTLLRUCache(max_size=128, ttl_sec=900.0, copy_values=False)
        title_row, ep_row = _sample_title_and_ep()

        with patch(
            "app.services.stream_aggregator.resolve_torrent_with_torrserver",
            new=AsyncMock(side_effect=_fake_resolve_ts),
        ):
            # Case A: Default web_full MKV -> failover to 2nd torrent, direct /stream (NO forced remux!)
            res_default = await UnifiedStreamAggregator.resolve(
                db,
                registry,
                title_row=title_row,
                ep_row=ep_row,
                ui_mode="web_full",
                prefer_remux=False,
                variant_pool_cache=cache,
            )
            assert res_default is not None
            assert len(attempted_links) == 2
            assert h1 in attempted_links[0] and h2 in attempted_links[1]
            assert res_default.selected_variant.variant_id == "v_tor_2_ok"
            assert res_default.stream_url == f"/api/web/v1/torrents/stream?hash={h2}&index=1"
            assert res_default.remux_url == f"/api/web/v1/torrents/remux?hash={h2}&index=1"
            assert res_default.duration_sec == 3540
            assert res_default.torrent_meta is not None
            assert res_default.torrent_meta["remux_active"] is False
            assert res_default.torrent_meta["is_mkv"] is True

            # Case B: Explicit prefer_remux=True -> primary stream_url switches to /remux
            res_remux = await UnifiedStreamAggregator.resolve(
                db,
                registry,
                title_row=title_row,
                ep_row=ep_row,
                ui_mode="web_full",
                variant_id="v_tor_2_ok",
                prefer_remux=True,
                variant_pool_cache=cache,
            )
            assert res_remux is not None
            assert res_remux.from_cache is True
            assert res_remux.stream_url == f"/api/web/v1/torrents/remux?hash={h2}&index=1"
            assert res_remux.torrent_meta is not None
            assert res_remux.torrent_meta["remux_active"] is True

            # Case C: Global setting prefer_remux_for_mkv=True -> primary switches to /remux automatically
            db.torrserver_cfg["prefer_remux_for_mkv"] = True
            res_cfg_remux = await UnifiedStreamAggregator.resolve(
                db,
                registry,
                title_row=title_row,
                ep_row=ep_row,
                ui_mode="web_full",
                variant_id="v_tor_2_ok",
                prefer_remux=False,
                variant_pool_cache=cache,
            )
            assert res_cfg_remux is not None
            assert res_cfg_remux.stream_url == f"/api/web/v1/torrents/remux?hash={h2}&index=1"
            assert res_cfg_remux.torrent_meta is not None
            assert res_cfg_remux.torrent_meta["remux_active"] is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. Stage 4 — Backend Streaming Stabilization Tests
# ---------------------------------------------------------------------------


def test_probe_ffprobe_info_parses_duration_video_10bit_and_audio_codecs() -> None:
    from app.services.torrserver import TorrServerClient

    async def _run() -> None:
        ffp_payload = {
            "format": {"duration": "3542.6"},
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "pix_fmt": "yuv420p10le",
                    "profile": "Main 10",
                },
                {
                    "codec_type": "video",
                    "codec_name": "mjpeg",
                    "disposition": {"attached_pic": 1},
                },
                {"codec_type": "audio", "codec_name": "AC3"},
                {"codec_type": "audio", "codec_name": "aac"},
                {"codec_type": "subtitle", "codec_name": "subrip"},
            ],
        }

        class _MockResp:
            status_code = 200

            def json(self) -> dict[str, Any]:
                return ffp_payload

        class _MockHTTPClient:
            def __init__(self) -> None:
                self.urls: list[str] = []

            async def get(self, url: str, **kwargs: Any) -> _MockResp:
                self.urls.append(url)
                return _MockResp()

        hc = _MockHTTPClient()
        ts = TorrServerClient("http://127.0.0.1:8090", http_client=hc)  # type: ignore[arg-type]
        ih = "a" * 40
        info = await ts.probe_ffprobe_info(ih, file_index=2, timeout=4.0)

        assert hc.urls == [f"http://127.0.0.1:8090/ffp/{ih}/2"]
        assert info["duration_sec"] == 3543
        assert "hevc" in info["video_codecs"]
        assert "10bit" in info["video_codecs"]
        assert "mjpeg" not in info["video_codecs"]
        assert info["audio_codecs"] == ["ac3", "aac"]

        # Backward-compatible wrapper must return same integer duration
        dur = await ts.probe_ffprobe_duration(ih, file_index=2, timeout=4.0)
        assert dur == 3543

    asyncio.run(_run())


def test_mkv_ac3_auto_remux_vs_mkv_aac_direct_stream() -> None:
    from app.services.stream_aggregator import needs_browser_audio_remux

    assert needs_browser_audio_remux(True, ["ac3"]) is True
    assert needs_browser_audio_remux(True, ["ac3", "aac"]) is True  # primary track is AC3
    assert needs_browser_audio_remux(True, ["dts"]) is True
    assert needs_browser_audio_remux(True, ["eac3"]) is True
    assert needs_browser_audio_remux(True, ["aac"]) is False
    assert needs_browser_audio_remux(True, ["opus", "ac3"]) is False  # primary track is Opus
    assert needs_browser_audio_remux(True, []) is False  # probe failed -> keep zero-CPU direct
    assert needs_browser_audio_remux(False, ["ac3"]) is False  # non-MKV

    async def _run() -> None:
        h_ac3 = "c" * 40
        h_aac = "d" * 40

        class _MockJacRed:
            async def collect_variants(self, ctx: Any) -> list[StreamVariantDTO]:
                return [
                    _make_variant(
                        vid="v_mkv_ac3",
                        transport="torrent",
                        source_id="src_jacred",
                        source_name="JacRed",
                        provider_key="jacred",
                        studio_key="lostfilm",
                        studio_name="LostFilm",
                        resolution_height=1080,
                        container="mkv",
                        info_hash=h_ac3,
                        magnet_or_link=f"magnet:?xt=urn:btih:{h_ac3}",
                        seeders=80,
                    ),
                    _make_variant(
                        vid="v_mkv_aac",
                        transport="torrent",
                        source_id="src_jacred",
                        source_name="JacRed",
                        provider_key="jacred",
                        studio_key="dub",
                        studio_name="Дубляж",
                        resolution_height=1080,
                        container="mkv",
                        info_hash=h_aac,
                        magnet_or_link=f"magnet:?xt=urn:btih:{h_aac}",
                        seeders=70,
                    ),
                ]

        async def _fake_resolve_ts(db: Any, *, link: str, **kwargs: Any) -> dict[str, Any]:
            if h_ac3 in link:
                return {
                    "ok": True,
                    "info_hash": h_ac3,
                    "selected_file_id": 1,
                    "selected_file": {"id": 1, "name": "S01E01.ac3.mkv", "length": 1_500_000_000},
                    "files": [{"id": 1, "name": "S01E01.ac3.mkv", "length": 1_500_000_000, "is_video": True}],
                    "stream_url": f"http://127.0.0.1:8090/stream?link={h_ac3}&index=1&play",
                    "torrserver_url": f"http://127.0.0.1:8090/stream?link={h_ac3}&index=1&play",
                    "proxy_stream_url": f"/api/web/v1/torrents/stream?hash={h_ac3}&index=1",
                    "remux_url": f"/api/web/v1/torrents/remux?hash={h_ac3}&index=1",
                    "ffmpeg_available": True,
                    "is_mkv": True,
                    "duration_sec": 3400,
                    "video_codecs": ["h264"],
                    "audio_codecs": ["ac3"],
                    "external_links": {},
                }
            return {
                "ok": True,
                "info_hash": h_aac,
                "selected_file_id": 1,
                "selected_file": {"id": 1, "name": "S01E01.aac.mkv", "length": 1_500_000_000},
                "files": [{"id": 1, "name": "S01E01.aac.mkv", "length": 1_500_000_000, "is_video": True}],
                "stream_url": f"http://127.0.0.1:8090/stream?link={h_aac}&index=1&play",
                "torrserver_url": f"http://127.0.0.1:8090/stream?link={h_aac}&index=1&play",
                "proxy_stream_url": f"/api/web/v1/torrents/stream?hash={h_aac}&index=1",
                "remux_url": f"/api/web/v1/torrents/remux?hash={h_aac}&index=1",
                "ffmpeg_available": True,
                "is_mkv": True,
                "duration_sec": 3400,
                "video_codecs": ["h264"],
                "audio_codecs": ["aac"],
                "external_links": {},
            }

        db = _FakeDB(
            [{"source_id": "src_jacred", "name": "JacRed", "provider_key": "jacred", "enabled": 1, "priority": 20, "stream_priority": 20}],
            torrserver_cfg={
                "enabled": True,
                "url": "http://127.0.0.1:8090",
                "username": "",
                "password": "",
                "prefer_remux_for_mkv": False,
            },
        )
        registry = _FakeRegistry({"jacred": _MockJacRed()})
        cache = TTLLRUCache(max_size=128, ttl_sec=900.0, copy_values=False)
        title_row, ep_row = _sample_title_and_ep()

        with patch(
            "app.services.stream_aggregator.resolve_torrent_with_torrserver",
            new=AsyncMock(side_effect=_fake_resolve_ts),
        ):
            # MKV with AC3 -> auto-switches to remux_url even when prefer_remux_for_mkv=False
            r_ac3 = await UnifiedStreamAggregator.resolve(
                db,
                registry,
                title_row=title_row,
                ep_row=ep_row,
                ui_mode="web_full",
                variant_id="v_mkv_ac3",
                prefer_remux=False,
                variant_pool_cache=cache,
            )
            assert r_ac3 is not None
            assert r_ac3.stream_url == f"/api/web/v1/torrents/remux?hash={h_ac3}&index=1"
            assert r_ac3.torrent_meta is not None
            assert r_ac3.torrent_meta["remux_active"] is True
            assert r_ac3.torrent_meta["auto_remux_reason"] == "incompatible_audio"
            assert r_ac3.torrent_meta["audio_codecs"] == ["ac3"]

            # MKV with AAC -> stays on direct zero-CPU /api/web/v1/torrents/stream
            r_aac = await UnifiedStreamAggregator.resolve(
                db,
                registry,
                title_row=title_row,
                ep_row=ep_row,
                ui_mode="web_full",
                variant_id="v_mkv_aac",
                prefer_remux=False,
                variant_pool_cache=cache,
            )
            assert r_aac is not None
            assert r_aac.stream_url == f"/api/web/v1/torrents/stream?hash={h_aac}&index=1"
            assert r_aac.torrent_meta is not None
            assert r_aac.torrent_meta["remux_active"] is False
            assert r_aac.torrent_meta["auto_remux_reason"] is None
            assert r_aac.torrent_meta["audio_codecs"] == ["aac"]

    asyncio.run(_run())


def test_score_variant_web_full_prefers_avc_over_hevc_10bit() -> None:
    avc_1080 = _make_variant(
        vid="v_avc_1080",
        transport="torrent",
        resolution_height=1080,
        container="mkv",
        video_codecs=("H264",),
        seeders=50,
        size_bytes=2 * 1024**3,
    )
    hevc_10bit_1080 = _make_variant(
        vid="v_hevc_10bit_1080",
        transport="torrent",
        resolution_height=1080,
        container="mkv",
        video_codecs=("HEVC", "10bit"),
        seeders=50,
        size_bytes=2 * 1024**3,
    )
    from dataclasses import replace

    dv_title_1080 = replace(
        avc_1080,
        variant_id="v_dv_1080",
        video_codecs=(),
        raw_title="Game of Thrones S01E01 1080p WEB-DL Dolby Vision LostFilm",
    )

    s_avc = score_variant(avc_1080, ui_mode="web_full", content_type="SERIES")
    s_hevc = score_variant(hevc_10bit_1080, ui_mode="web_full", content_type="SERIES")
    s_dv = score_variant(dv_title_1080, ui_mode="web_full", content_type="SERIES")

    assert s_avc - s_hevc == pytest.approx(60.0, abs=0.5)
    # Standalone Dolby Vision (Profile 5, no HDR10 fallback) gets -110 web_full penalty (+12 WEB-DL = -98 net vs unknown AVC)
    assert s_avc - s_dv == pytest.approx(98.0, abs=0.5)
    assert s_hevc > s_dv

    # In android_tv (hardware HEVC/DV decoder), no codec penalty applies
    s_avc_tv = score_variant(avc_1080, ui_mode="android_tv", content_type="SERIES")
    s_hevc_tv = score_variant(hevc_10bit_1080, ui_mode="android_tv", content_type="SERIES")
    assert s_avc_tv == pytest.approx(s_hevc_tv, abs=0.5)


def test_proxy_torrserver_stream_retry_on_remote_protocol_error_and_502_on_double_fail() -> None:
    import httpx
    from types import SimpleNamespace
    from app.api.web_v1.torrents import proxy_torrserver_stream
    from app.core.errors import ApiError

    async def _run() -> None:
        ih = "e" * 40
        db = _FakeDB(
            [],
            torrserver_cfg={"enabled": True, "url": "http://127.0.0.1:8090", "username": "", "password": ""},
        )

        class _FakeUpstreamResp:
            status_code = 206
            headers = {
                "content-type": "video/x-matroska",
                "content-length": "10",
                "content-range": "bytes 0-9/100",
                "accept-ranges": "bytes",
            }

            async def aiter_bytes(self, chunk_size: int = 65536):
                yield b"0123456789"

            async def aclose(self) -> None:
                return None

        class _FlakyHTTPClient:
            def __init__(self, fail_times: int) -> None:
                self.fail_times = fail_times
                self.calls: list[dict[str, Any]] = []

            def build_request(self, method: str, url: str, *, headers: dict[str, str], timeout: Any) -> dict[str, Any]:
                return {"method": method, "url": url, "headers": dict(headers)}

            async def send(self, req: dict[str, Any], *, stream: bool = False, auth: Any = None) -> _FakeUpstreamResp:
                self.calls.append(req)
                if len(self.calls) <= self.fail_times:
                    raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
                return _FakeUpstreamResp()

        async def _not_disconnected() -> bool:
            return False

        # Case 1: 1st send drops (stale keep-alive) -> retries once with Connection: close and succeeds
        hc_ok = _FlakyHTTPClient(fail_times=1)
        req_ok = SimpleNamespace(
            headers={"range": "bytes=0-9"},
            app=SimpleNamespace(state=SimpleNamespace(db=db, http_client=hc_ok)),
            is_disconnected=_not_disconnected,
        )
        with patch("app.api.web_v1.torrents.asyncio.sleep", new=AsyncMock()):
            resp = await proxy_torrserver_stream(req_ok, hash=ih, index=1)  # type: ignore[arg-type]

        assert len(hc_ok.calls) == 2
        assert "Connection" not in hc_ok.calls[0]["headers"]
        assert hc_ok.calls[1]["headers"].get("Connection") == "close"
        assert resp.status_code == 206
        chunks = [chunk async for chunk in resp.body_iterator]
        assert chunks == [b"0123456789"]

        # Case 2: both sends fail -> raises clean ApiError(502, "TORRSERVER_DISCONNECTED") instead of 500
        hc_fail = _FlakyHTTPClient(fail_times=2)
        req_fail = SimpleNamespace(
            headers={},
            app=SimpleNamespace(state=SimpleNamespace(db=db, http_client=hc_fail)),
            is_disconnected=_not_disconnected,
        )
        with patch("app.api.web_v1.torrents.asyncio.sleep", new=AsyncMock()):
            try:
                await proxy_torrserver_stream(req_fail, hash=ih, index=1)  # type: ignore[arg-type]
                raise AssertionError("Expected ApiError(502, 'TORRSERVER_DISCONNECTED')")
            except ApiError as err:
                assert err.status_code == 502
                assert err.code == "TORRSERVER_DISCONNECTED"
        assert len(hc_fail.calls) == 2

    asyncio.run(_run())


def test_hdrezka_broken_html_attribute_error_handled_cleanly() -> None:
    from app.providers.base import PlaybackContextDTO, StreamNotFoundError, TitleExternalIdsDTO
    from app.providers.online_extractors import OnlineExtractorsProvider

    provider = OnlineExtractorsProvider()
    ctx = PlaybackContextDTO(
        title_id="ttl_1",
        episode_id="ep_s01_e01",
        title="Игра престолов",
        original_title="Game of Thrones",
        content_type="SERIES",
        content_kind="SERIES",
        year=2011,
        season_number=1,
        episode_number=1,
        source_id="src_online",
        external_ids=TitleExternalIdsDTO(
            title_id="ttl_1",
            imdb_id="tt0944947",
            rezka_url="https://rezka.ag/series/got.html",
        ),
        source_config={"enable_aniliberty": False, "enable_hdrezka": True},
    )

    class _BrokenRezkaApi:
        @property
        def translators(self) -> dict[str, Any]:
            raise AttributeError("'NoneType' object has no attribute 'attrs'")

        def getStream(self, *args: Any, **kwargs: Any) -> Any:
            raise AttributeError("'NoneType' object has no attribute 'attrs'")

    # 1. Sync extractor converts AttributeError into StreamNotFoundError
    try:
        provider._extract_hdrezka_stream_sync(
            _BrokenRezkaApi(), "https://rezka.ag/series/got.html", ctx
        )
        raise AssertionError("Expected StreamNotFoundError on broken HDRezka HTML")
    except StreamNotFoundError:
        pass

    # 2. _collect_hdrezka_variants gracefully logs warning and returns [] without crashing
    async def _run() -> None:
        with patch.object(
            provider,
            "_fetch_hdrezka_extraction",
            new=AsyncMock(side_effect=AttributeError("'NoneType' object has no attribute 'attrs'")),
        ):
            variants = await provider._collect_hdrezka_variants(
                object(),  # type: ignore[arg-type]
                ctx,
                ["https://rezka.ag"],
            )
        assert variants == []

    asyncio.run(_run())


def test_stremio_yastream_uses_proxy_and_pixeldrain_not_hls() -> None:
    from app.providers.base import PlaybackContextDTO, TitleExternalIdsDTO
    from app.providers.stremio_addon import StremioAddonProvider

    class _FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "streams": [
                    {
                        "name": "yastream\nkisskh",
                        "description": "True Education S01E01",
                        "url": "https://hls.cdnvideo11.shop/hls07/12864/Ep1.v713_index.m3u8",
                        "behaviorHints": {"notWebReady": True},
                    },
                    {
                        "name": "4KHDHub 1080p",
                        "description": "Breaking Bad S01E01",
                        "url": "https://pixeldrain.dev/api/file/XbpCggSq?download",
                        "behaviorHints": {"filename": "Breaking.Bad.S01E01.1080p.mkv"},
                    },
                ]
            }

    class _FakeClient:
        async def get(self, url: str, **_kwargs: Any) -> _FakeResp:
            return _FakeResp()

    provider = StremioAddonProvider(http_client=_FakeClient())  # type: ignore[arg-type]
    ctx = PlaybackContextDTO(
        title_id="ttl_dorama_1",
        episode_id="ep_1",
        title="Истинное образование",
        original_title="True Education",
        content_type="SERIES",
        content_kind="DORAMA",
        season_number=1,
        episode_number=1,
        external_ids=TitleExternalIdsDTO(imdb_id="tt1234567"),
        source_id="src_yastream_http",
        source_base_url="https://yastream.tamthai.de/manifest.json",
    )
    variants = asyncio.run(provider.collect_variants(ctx, source_name="YaStream (Doramas & Series HTTP)"))
    assert len(variants) == 2
    ya_v = variants[0]
    px_v = variants[1]
    assert ya_v.use_proxy is True
    assert ya_v.container == "hls"
    assert ya_v.audio_type == "ORIGINAL"
    assert ya_v.language == "en"
    assert px_v.container == "mkv"


def test_auto_torrent_fallback_accepts_sqlite_row() -> None:
    import sqlite3
    from app.services.playback_service import _try_auto_torrent_fallback

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE titles (title_id TEXT, title TEXT, original_title TEXT, romaji_title TEXT, year INTEGER, type TEXT, content_kind TEXT, external_id TEXT, poster_url TEXT)"
    )
    conn.execute(
        "INSERT INTO titles VALUES ('ttl_1', 'Тест', 'Test', NULL, 2024, 'SERIES', 'DONGHUA', 'tmdb_1', NULL)"
    )
    conn.execute(
        "CREATE TABLE episodes (episode_id TEXT, season_number INTEGER, episode_number INTEGER)"
    )
    conn.execute("INSERT INTO episodes VALUES ('ep_1', 1, 1)")
    title_row = conn.execute("SELECT * FROM titles").fetchone()
    ep_row = conn.execute("SELECT * FROM episodes").fetchone()

    db = _FakeDB([], torrserver_cfg={"enabled": True, "url": "http://127.0.0.1:8099"})
    registry = _FakeRegistry({})

    async def _run() -> None:
        with patch(
            "app.services.torrserver.TorrentResolverService.search_for_title",
            new=AsyncMock(return_value={"items": []}),
        ) as mock_search:
            res = await _try_auto_torrent_fallback(
                db,  # type: ignore[arg-type]
                registry,  # type: ignore[arg-type]
                title_row=title_row,
                ep_row=ep_row,
                ui_mode="web_full",
                require_tv_compat=False,
                effective_height=1080,
                studios=[],
                prefer_anime_orig=False,
            )
            assert res is None
            passed_row = mock_search.call_args.kwargs["title_row"]
            assert isinstance(passed_row, dict)

    asyncio.run(_run())
    conn.close()


def test_requested_studioband_beats_aniliberty_wave1_in_direct_first() -> None:
    aniliberty_1080 = StreamVariantDTO(
        variant_id="v_aniliberty_1080",
        transport="http",
        source_id="src_aniliberty",
        source_name="AniLiberty",
        provider_key="aniliberty",
        studio_key="anilibria",
        studio_name="AniLiberty",
        audio_type="DUB",
        language="ru",
        resolution_height=1080,
        quality_label="1080p",
        video_codecs=("h264",),
        container="hls",
        stream_url="https://cdn.example/ani.m3u8",
    )
    studioband_720_tor = StreamVariantDTO(
        variant_id="v_sb_720_tor",
        transport="torrent",
        source_id="src_jacred",
        source_name="JacRed",
        provider_key="jacred",
        studio_key="studioband",
        studio_name="StudioBand",
        audio_type="DUB",
        language="ru",
        resolution_height=720,
        quality_label="720p",
        video_codecs=("hevc",),
        video_codec="HEVC",
        container="mkv",
        seeders=2,
        info_hash="1111111111111111111111111111111111111111",
    )

    assert not UnifiedStreamAggregator._wave1_satisfies_preferences(
        [aniliberty_1080],
        preferred_voiceovers=["StudioBand", "AniLibria"],
        requested_audio_type="DUB",
    )

    s_ani = score_variant(
        aniliberty_1080,
        preferred_voiceovers=["StudioBand", "AniLibria"],
        requested_audio_type="DUB",
        target_height=1080,
        ui_mode="web_full",
        content_type="SERIES",
        content_kind="ANIME",
    )
    s_sb = score_variant(
        studioband_720_tor,
        preferred_voiceovers=["StudioBand", "AniLibria"],
        requested_audio_type="DUB",
        target_height=1080,
        ui_mode="web_full",
        content_type="SERIES",
        content_kind="ANIME",
    )
    assert s_sb > s_ani


def test_tmdb_anilist_episode_bounds_and_torrserver_absolute_season2() -> None:
    from app.providers.anilist_provider import AniListCatalogProvider
    from app.providers.metadata_catalog import TmdbCatalogProvider
    from app.services.torrserver import TorrServerClient, TorrServerFileDTO

    tmdb = TmdbCatalogProvider()
    tmdb_dto = tmdb._dto_from_tmdb_detail(
        {
            "id": 220850,
            "name": "Практикуя ци",
            "status": "Returning Series",
            "first_air_date": "2023-01-01",
            "seasons": [
                {"season_number": 0, "episode_count": 5},
                {"season_number": 1, "episode_count": 420},
                {"season_number": 2, "episode_count": 12, "air_date": "2099-01-01"},
            ],
            "last_episode_to_air": {"season_number": 1, "episode_number": 280, "air_date": "2026-01-01"},
        },
        "tv",
    )
    assert tmdb_dto is not None
    assert len(tmdb_dto.episodes) == 280
    assert all(ep.season_number == 1 for ep in tmdb_dto.episodes)

    anilist = AniListCatalogProvider()
    al_dto = anilist._dto_from_media(
        {
            "id": 154587,
            "format": "TV",
            "countryOfOrigin": "JP",
            "title": {"romaji": "Sousou no Frieren"},
            "startDate": {"year": 2023},
        },
        anizip={
            "episodes": {
                "S1": {"seasonNumber": 0, "episodeNumber": 1, "title": {"en": "Special 1"}, "airDate": "2023-10-01"},
                "10": {"seasonNumber": 1, "episodeNumber": 10, "title": {"en": "Ep 10"}, "airDate": "2023-11-10"},
                "1": {"seasonNumber": 1, "episodeNumber": 1, "title": {"en": "Ep 1"}, "airDate": "2023-09-29"},
                "2": {"seasonNumber": 1, "episodeNumber": 2, "title": {"en": "Ep 2"}, "airDate": "2023-10-06"},
                "99": {"seasonNumber": 1, "episodeNumber": 99, "title": {"en": "Future"}, "airDate": "2099-05-01"},
            }
        },
    )
    assert al_dto is not None
    assert [(ep.season_number, ep.episode_number) for ep in al_dto.episodes] == [
        (1, 1),
        (1, 2),
        (1, 10),
        (0, 1),
    ]

    pack_files = [
        TorrServerFileDTO(
            id=i,
            path=f"Show/{i:02d}.mkv",
            name=f"{i:02d}.mkv",
            length=500_000_000,
            season=None,
            episode=i,
            is_video=True,
        )
        for i in range(1, 25)
    ]
    picked = TorrServerClient.pick_episode_file(
        pack_files,
        season=2,
        episode=1,
        absolute_episode=13,
    )
    assert picked is not None
    assert picked.id == 13



