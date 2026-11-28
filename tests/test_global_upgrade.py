"""Comprehensive tests for Beacon Media global upgrade:
- Strict candidate scoring & cross-ID matching (no blind results[0])
- Manual match candidates & override with stream_cache invalidation
- Mirror failover (fallback_urls / rezka_fallback_urls)
- Stremio manifest.json auto-validator (including torrent-only warning)
- Separate catalog_priority / stream_priority & source test-search
- Hybrid 3-tier library (RAM LRU, SQLite FTS5 triggers, year_from/year_to, by-ref route)
- CatalogHarvester year waves & auto-pause rules
- System telemetry endpoint (/api/web/v1/system/metrics)
"""
from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.cache import ActiveStreamTracker, TTLLRUCache
from app.providers.base import PlaybackContextDTO, TitleExternalIdsDTO
from app.providers.matching import (
    MIN_AUTO_MATCH_SCORE,
    MIN_PERSIST_CONFIDENCE,
    score_release_candidate,
)
from app.providers.online_extractors import OnlineExtractorsProvider
from app.providers.stremio_addon import StremioAddonProvider
from app.services.catalog_harvester import (
    CatalogHarvester,
    build_year_waves,
    is_db_over_soft_limit,
)
from app.services.catalog_sync import build_fts5_query, search_local_fts_ids


# ---------------------------------------------------------------------------
# 1. Strict Candidate Scoring (no blind results[0])
# ---------------------------------------------------------------------------


def test_candidate_scoring_rejects_decoy_and_picks_exact_match():
    decoy_score, decoy_conf, decoy_reasons = score_release_candidate(
        target_title="Провожающая в последний путь Фрирен",
        target_original="Sousou no Frieren",
        target_year=2023,
        target_content_type="SERIES",
        target_content_kind="ANIME",
        target_episodes_count=28,
        cand_title="Другое аниме про магию",
        cand_original="Some Unrelated OVA",
        cand_year=2018,
        cand_type="OVA",
        cand_episodes_count=2,
    )
    assert decoy_score < MIN_AUTO_MATCH_SCORE
    assert decoy_conf < MIN_PERSIST_CONFIDENCE
    assert "title_mismatch" in decoy_reasons

    exact_score, exact_conf, exact_reasons = score_release_candidate(
        target_title="Провожающая в последний путь Фрирен",
        target_original="Sousou no Frieren",
        target_year=2023,
        target_content_type="SERIES",
        target_content_kind="ANIME",
        target_episodes_count=28,
        cand_title="Провожающая в последний путь Фрирен",
        cand_original="Sousou no Frieren",
        cand_year=2023,
        cand_type="TV",
        cand_episodes_count=28,
    )
    assert exact_score >= MIN_AUTO_MATCH_SCORE
    assert exact_conf >= MIN_PERSIST_CONFIDENCE
    assert "exact_title" in exact_reasons
    assert "exact_year" in exact_reasons
    assert exact_score > decoy_score + 100


def test_candidate_scoring_cross_id_conflict_rejected():
    score, conf, reasons = score_release_candidate(
        target_title="Дюна",
        target_original="Dune",
        target_year=2021,
        target_content_type="MOVIE",
        target_content_kind="MOVIE",
        target_external_ids={"imdb_id": "tt1160419"},
        cand_title="Дюна",
        cand_original="Dune",
        cand_year=1984,
        cand_type="MOVIE",
        cand_external_ids={"imdb_id": "tt0087182"},
    )
    assert score < 0
    assert conf == 0.0
    assert "id_mismatch:imdb_id" in reasons


def test_candidate_scoring_penalizes_movie_vs_tv_and_wrong_season():
    tv_score, _, _ = score_release_candidate(
        target_title="Атака титанов",
        target_original="Shingeki no Kyojin",
        target_year=2013,
        target_content_type="SERIES",
        target_content_kind="ANIME",
        target_episodes_count=25,
        cand_title="Атака титанов",
        cand_original="Shingeki no Kyojin",
        cand_year=2013,
        cand_type="TV",
        cand_episodes_count=25,
    )
    ova_score, _, _ = score_release_candidate(
        target_title="Атака титанов",
        target_original="Shingeki no Kyojin",
        target_year=2013,
        target_content_type="SERIES",
        target_content_kind="ANIME",
        target_episodes_count=25,
        cand_title="Атака титанов OVA",
        cand_original="Shingeki no Kyojin OVA",
        cand_year=2013,
        cand_type="OVA",
        cand_episodes_count=3,
    )
    assert tv_score > ova_score


# ---------------------------------------------------------------------------
# 2. Mirror Failover & Strict Search inside OnlineExtractorsProvider
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_online_extractors_aniliberty_mirror_failover_and_scoring():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "primary-down.example" in url:
            return httpx.Response(503, text="Service Unavailable")
        if "/app/search/releases" in url:
            # Put an unrelated decoy at index 0, and the real match at index 1
            return httpx.Response(
                200,
                json=[
                    {
                        "alias": "wrong-decoy-2016",
                        "name": {"main": "Чужой тайтл", "english": "Completely Wrong"},
                        "year": 2016,
                        "type": {"value": "OVA"},
                        "episodes_total": 1,
                    },
                    {
                        "alias": "frieren-2023",
                        "name": {
                            "main": "Провожающая в последний путь Фрирен",
                            "english": "Sousou no Frieren",
                        },
                        "year": 2023,
                        "type": {"value": "TV"},
                        "episodes_total": 28,
                    },
                ],
            )
        if "/anime/releases/frieren-2023" in url:
            return httpx.Response(
                200,
                json={
                    "alias": "frieren-2023",
                    "name": {
                        "main": "Провожающая в последний путь Фрирен",
                        "english": "Sousou no Frieren",
                    },
                    "year": 2023,
                    "type": {"value": "TV"},
                    "episodes_total": 28,
                    "episodes": [
                        {
                            "ordinal": 1,
                            "hls_1080": "https://cdn.mirror-ok.example/frieren/ep1_1080.m3u8",
                            "hls_720": "https://cdn.mirror-ok.example/frieren/ep1_720.m3u8",
                        }
                    ],
                },
            )
        return httpx.Response(404, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        provider = OnlineExtractorsProvider(
            http_client=mock_http,
            aniliberty_base="https://primary-down.example/api/v1",
        )
        ctx = PlaybackContextDTO(
            title_id="ttl_frieren",
            episode_id="ep_frieren_1",
            title="Провожающая в последний путь Фрирен",
            original_title="Sousou no Frieren",
            year=2023,
            content_kind="ANIME",
            content_type="SERIES",
            season_number=1,
            episode_number=1,
            episodes_count=28,
            external_ids=TitleExternalIdsDTO(title_id="ttl_frieren"),
            source_base_url="https://primary-down.example/api/v1",
            source_config={
                "aniliberty_url": "https://primary-down.example/api/v1",
                "fallback_urls": ["https://mirror-ok.example/api/v1"],
                "enable_aniliberty": True,
                "enable_rezka": False,
            },
        )
        resolved = await provider.resolve_for_title(ctx)
        assert resolved is not None, "Expected fallback mirror to resolve stream"
        assert resolved.upstream_url == "https://cdn.mirror-ok.example/frieren/ep1_1080.m3u8"
        assert resolved.external_id_updates.get("aniliberty_alias") == "frieren-2023"
        assert float(resolved.external_id_updates.get("match_confidence") or 0.0) >= MIN_PERSIST_CONFIDENCE
        assert any("primary-down.example" in c for c in calls)
        assert any("mirror-ok.example" in c for c in calls)


# ---------------------------------------------------------------------------
# 3. Manual Match Candidates & Override + Stream Cache Invalidation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_match_candidates_and_override_clears_stream_cache(client, app_instance, monkeypatch):
    db = app_instance.state.db
    # Seed a title & cached stream entry
    title_row = await db.fetchone("SELECT title_id FROM titles LIMIT 1")
    assert title_row is not None
    title_id = title_row["title_id"]

    ep_row = await db.fetchone(
        "SELECT episode_id FROM episodes WHERE title_id = ? LIMIT 1", (title_id,)
    )
    if ep_row:
        await db.execute(
            """
            INSERT OR REPLACE INTO stream_cache (
                stream_id, title_id, episode_id, source_id, external_episode_id,
                audio_label, studio_name, audio_type, format, resolution_height,
                upstream_url, upstream_headers_json, expires_at, created_at, updated_at
            ) VALUES (
                'stm_stale_1', ?, ?, 'src_seed_demo', 'ext_ep_1',
                'AniLiberty (DUB)', 'AniLiberty', 'DUB', 'HLS', 1080,
                'https://stale.example/video.m3u8', '{}', '2099-01-01T00:00:00Z',
                '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
            )
            """,
            (title_id, ep_row["episode_id"]),
        )

    # Mock find_match_candidates on OnlineExtractorsProvider
    fake_candidates = [
        {
            "source": "aniliberty",
            "external_key": "verified-release-2024",
            "title": "Проверенный релиз",
            "original_title": "Verified Release",
            "year": 2024,
            "content_type": "TV",
            "episodes_count": 12,
            "url": None,
            "score": 165,
            "confidence": 0.94,
            "matched_by": ["exact_title", "year_exact"],
        }
    ]
    monkeypatch.setattr(
        OnlineExtractorsProvider,
        "find_match_candidates",
        AsyncMock(return_value=fake_candidates),
    )

    r_cand = await client.get(f"/api/web/v1/titles/{title_id}/match-candidates")
    assert r_cand.status_code == 200, r_cand.text
    cand_data = r_cand.json()
    assert cand_data["title_id"] == title_id
    assert len(cand_data["candidates"]) == 1
    assert cand_data["candidates"][0]["external_key"] == "verified-release-2024"

    # Reject invalid scheme for hdrezka override
    r_bad = await client.post(
        f"/api/web/v1/titles/{title_id}/match-override",
        json={"source": "hdrezka", "external_key": "javascript:alert(1)"},
    )
    assert r_bad.status_code in (400, 403)

    # Apply valid override -> updates title_external_ids and purges stream_cache
    r_ovr = await client.post(
        f"/api/web/v1/titles/{title_id}/match-override",
        json={
            "source": "aniliberty",
            "external_key": "verified-release-2024",
            "label": "Проверенный релиз (2024)",
        },
    )
    assert r_ovr.status_code == 200, r_ovr.text
    ovr_body = r_ovr.json()
    assert ovr_body["ok"] is True
    assert ovr_body["external_ids"]["aniliberty_alias"] == "verified-release-2024"
    assert ovr_body["external_ids"]["match_source"] == "aniliberty"
    assert ovr_body["external_ids"]["match_confidence"] == 1.0

    if ep_row:
        cached = await db.fetchone(
            "SELECT * FROM stream_cache WHERE episode_id = ?", (ep_row["episode_id"],)
        )
        assert cached is None, "stream_cache must be purged on match-override"


# ---------------------------------------------------------------------------
# 4. Stremio Manifest Auto-Validator & Separate Priorities / Test Search
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stremio_manifest_validator_http_and_torrent_warning(client, app_instance, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "torrentio" in url:
            return httpx.Response(
                200,
                json={
                    "id": "com.stremio.torrentio.addon",
                    "name": "Torrentio",
                    "version": "0.0.14",
                    "resources": ["stream"],
                    "types": ["movie", "series"],
                    "description": "Torrent streams from providers",
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "org.http.cinema",
                "name": "HTTP Cinema Direct",
                "version": "1.2.0",
                "resources": ["catalog", "stream"],
                "types": ["movie", "series"],
                "description": "Direct HLS streams",
            },
        )

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def patched_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched_async_client)
    stremio_prov = app_instance.state.provider_registry.get("stremio_addon")
    if stremio_prov is not None:
        monkeypatch.setattr(stremio_prov, "http_client", None)
        monkeypatch.setattr(stremio_prov, "proxy_manager", None)

    r_ok = await client.post(
        "/api/web/v1/sources/stremio/validate",
        json={"manifest_url": "https://http-cinema.example/manifest.json"},
    )
    assert r_ok.status_code == 200, r_ok.text
    d_ok = r_ok.json()
    assert d_ok["ok"] is True
    assert d_ok["name"] == "HTTP Cinema Direct"
    assert d_ok["has_stream"] is True
    assert d_ok["is_torrent_only_suspect"] is False
    assert isinstance(d_ok["ping_ms"], int)

    r_tor = await client.post(
        "/api/web/v1/sources/stremio/validate",
        json={"manifest_url": "https://torrentio.example/manifest.json"},
    )
    assert r_tor.status_code == 200
    d_tor = r_tor.json()
    assert d_tor["ok"] is True
    assert d_tor["is_torrent_only_suspect"] is True
    assert d_tor["warning"]


@pytest.mark.asyncio
async def test_sources_separate_priorities_and_mirrors_crud(client):
    r_create = await client.post(
        "/api/web/v1/sources",
        json={
            "provider_key": "online_extractors",
            "name": "Резервный Экстрактор",
            "base_url": "https://aniliberty.top/api/v1",
            "rezka_url": "https://hdrezka.ag",
            "fallback_urls": ["https://anilibria.top/api/v1"],
            "rezka_fallback_urls": ["https://rezka.ag"],
            "catalog_priority": 18,
            "stream_priority": 12,
        },
    )
    assert r_create.status_code == 200, r_create.text
    src = r_create.json()
    assert src["catalog_priority"] == 18
    assert src["stream_priority"] == 12
    assert src["config"]["rezka_url"] == "https://hdrezka.ag"
    assert src["config"]["fallback_urls"] == ["https://anilibria.top/api/v1"]
    assert src["config"]["rezka_fallback_urls"] == ["https://rezka.ag"]

    r_patch = await client.patch(
        f"/api/web/v1/sources/{src['source_id']}",
        json={"catalog_priority": 22, "stream_priority": 9},
    )
    assert r_patch.status_code == 200, r_patch.text
    patched = r_patch.json()
    assert patched["catalog_priority"] == 22
    assert patched["stream_priority"] == 9


# ---------------------------------------------------------------------------
# 5. Hybrid 3-Tier Library: FTS5, RAM LRU, Year Filters, By-Ref Route & Metrics
# ---------------------------------------------------------------------------


def test_fts5_query_sanitization():
    assert build_fts5_query("Провожающая Фрирен") == '"Провожающая"* "Фрирен"*'
    assert build_fts5_query('foo"bar:baz* (OR) --') == '"foo"* "bar"* "baz"* "OR"*'
    assert build_fts5_query("   ") == ""


def test_ttl_lru_cache_eviction_and_active_stream_tracker():
    cache = TTLLRUCache(max_size=10, ttl_sec=60)
    for i in range(10):
        cache.set(f"k{i}", {"v": i})
    # Touch k0 so k1 becomes least recently used
    assert cache.get("k0") == {"v": 0}
    cache.set("k10", {"v": 10})
    assert cache.get("k1") is None
    assert cache.get("k0") == {"v": 0}
    assert cache.get("k10") == {"v": 10}

    tracker = ActiveStreamTracker(hold_sec=120)
    assert tracker.is_active() is False
    tracker.mark_active("ttl_1")
    assert tracker.is_active() is True


@pytest.mark.asyncio
async def test_fts5_triggers_and_cinema_year_range_and_by_ref(client, app_instance):
    db = app_instance.state.db
    await db.execute(
        """
        INSERT INTO titles (
            title_id, type, content_kind, title, original_title, search_text,
            year, duration_minutes, seasons_count, country_label, genres_label,
            rating, short_tagline, short_description, series_status,
            source_id, external_id, created_at, updated_at
        ) VALUES (
            'ttl_fts_2025', 'MOVIE', 'MOVIE',
            'Звёздный Рубеж Альфа', 'Star Frontier Alpha',
            'звёздный рубеж альфа star frontier alpha космическая экспедиция',
            2025, 118, 0, 'США', 'Фантастика',
            8.4, 'Космическая экспедиция', 'Космическая экспедиция к дальним звёздам',
            'COMPLETED', 'src_seed_demo', 'tmdb_998877',
            '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
        )
        """
    )
    await db.execute(
        """
        INSERT OR REPLACE INTO title_external_ids (title_id, tmdb_id, imdb_id, updated_at)
        VALUES ('ttl_fts_2025', 998877, 'tt9988770', '2026-01-01T00:00:00Z')
        """
    )

    fts_ids = await search_local_fts_ids(db, "Рубеж Альфа", limit=10)
    assert "ttl_fts_2025" in fts_ids

    # Year range filter
    r_cat = await client.get(
        "/api/web/v1/cinema/catalog",
        params={"year_from": 2024, "year_to": 2026, "limit": 20},
    )
    assert r_cat.status_code == 200, r_cat.text
    items = r_cat.json()["items"]
    assert any(it["title_id"] == "ttl_fts_2025" for it in items)
    assert all(2024 <= it["year"] <= 2026 for it in items if it["year"])

    # Direct routed lookup by /by-ref/{source}/{external_id}
    r_ref = await client.get("/api/web/v1/cinema/titles/by-ref/tmdb/998877")
    assert r_ref.status_code == 200, r_ref.text
    detail = r_ref.json()
    assert detail["title_id"] == "ttl_fts_2025"
    assert detail["external_ids"]["tmdb_id"] == 998877

    # System metrics endpoint
    r_met = await client.get("/api/web/v1/system/metrics")
    assert r_met.status_code == 200, r_met.text
    m = r_met.json()
    assert m["titles_count"] >= 1
    assert m["max_db_size_mb"] == 5120
    assert m["ram_limit_mb"] == 1024
    assert "harvester" in m and "ram_cache" in m


# ---------------------------------------------------------------------------
# 6. CatalogHarvester Year Waves & Auto-Pause Rules
# ---------------------------------------------------------------------------


def test_harvester_year_waves_and_db_soft_limit(tmp_path: Path):
    waves = build_year_waves(current_year=2026)
    assert waves[0] == ("FRESH", 2026)
    fresh_years = [y for w, y in waves if w == "FRESH"]
    archive_years = [y for w, y in waves if w == "ARCHIVE"]
    assert fresh_years == list(range(2026, 2009, -1))
    assert archive_years == list(range(2009, 1969, -1))
    assert waves[-1] == ("ARCHIVE", 1970)

    fake_db = tmp_path / "beacon.db"
    fake_db.write_bytes(b"\x00" * (1024 * 1024))  # 1 MB
    assert is_db_over_soft_limit(fake_db, max_db_size_mb=1, ratio=0.90) is True
    assert is_db_over_soft_limit(fake_db, max_db_size_mb=10, ratio=0.90) is False


@pytest.mark.asyncio
async def test_harvester_pauses_during_active_stream(app_instance):
    harvester: CatalogHarvester = app_instance.state.catalog_harvester
    tracker: ActiveStreamTracker = app_instance.state.stream_tracker

    tracker.mark_active("ttl_live_test")
    reason = harvester.check_pause_reason()
    assert reason == "ACTIVE_STREAMING"
