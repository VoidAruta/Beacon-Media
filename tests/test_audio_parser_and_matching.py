"""Unit tests for Stage 1 & Stage 2: audio_parser, TorrServer episode matching, metadata enricher, stream models, and variant collectors."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.cache import TTLLRUCache
from app.providers.audio_parser import (
    extract_resolution_height,
    extract_video_codecs,
    parse_audio_and_codecs,
    quality_label_for_height,
)
from app.providers.base import TitleExternalIdsDTO, PlaybackContextDTO, StreamNotFoundError
from app.providers.online_extractors import OnlineExtractorsProvider
from app.providers.stremio_addon import StremioAddonProvider
from app.providers.torrents.models import parse_torrent_metadata
from app.services.metadata_enricher import (
    _extract_english_from_tmdb_translations,
    _parse_anizip_payload,
    build_search_query_set,
    has_non_latin_script,
)
from app.services.playback_service import _clamp_height
from app.services.stream_models import AudioGroupDTO, EpisodeCandidatePool, StreamVariantDTO
from app.services.torrserver import TorrServerClient, TorrServerFileDTO, _parse_file_season_episode


# ---------------------------------------------------------------------------
# 1. Audio studio parsing, false-positive safety, resolution & video codecs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected_studio", "expected_type", "expected_lang"),
    [
        ("The.Boys.S04E01.1080p.WEB-DL.LostFilm.mkv", "LostFilm", "DUB", "ru"),
        ("Dune.Part.Two.2024.2160p.HDR10.HEVC.RHS.mkv", "Red Head Sound", "DUB", "ru"),
        ("Breaking.Bad.S01E01.Кубик в Кубе.1080p.mkv", "Кубик в Кубе", "DUB", "ru"),
        ("Severance.S02E01.HDRezka.Studio.1080p.mkv", "HDRezka Studio", "DUB", "ru"),
        ("Squid.Game.S02E01.SoftBox.1080p.WEB-DL.mkv", "SoftBox", "DUB", "ru"),
        ("Queen.of.Tears.01.из.16.StepOnee.1080p.mkv", "StepOnee", "DUB", "ru"),
        ("Frieren.S01E01.StudioBand.1080p.mkv", "Студийная Банда", "DUB", "ru"),
        ("Solo.Leveling.S01E01.AniLiberty.1080p.mkv", "AniLiberty", "DUB", "ru"),
        ("Jujutsu.Kaisen.S02E01.SHIZA.Project.1080p.mkv", "SHIZA Project", "DUB", "ru"),
        ("Chainsaw.Man.E01.DreamCast.1080p.mkv", "DreamCast", "DUB", "ru"),
        ("Oppenheimer.2023.2160p.Дубляж.Пифагор.mkv", "Пифагор", "DUB", "ru"),
        ("Interstellar.2014.1080p.BDRip.Дубляж.mkv", "Дубляж", "DUB", "ru"),
        ("Frieren.S01E01.1080p.Eng.Rus.Sub.mkv", "Субтитры", "SUB", "ru"),
        ("Anime.E01.Original.Japanese.1080p.mkv", "Оригинал (Японский)", "ORIGINAL", "ja"),
    ],
)
def test_audio_parser_known_studios(
    raw: str,
    expected_studio: str,
    expected_type: str,
    expected_lang: str,
) -> None:
    parsed = parse_audio_and_codecs(raw)
    assert parsed.studio_name == expected_studio
    assert parsed.audio_type == expected_type
    assert parsed.language == expected_lang


@pytest.mark.parametrize(
    "title",
    [
        "The.Cubic.Adventure.2024.1080p.WEB-DL.mkv",
        "Yellow.Submarine.1968.1080p.BluRay.mkv",
        "The.Substance.2024.2160p.WEB-DL.mkv",
        "The.Avengers.2012.1080p.BluRay.mkv",
        "Revenge.S01E01.1080p.WEB-DL.mkv",
        "Virus.2020.1080p.WEB-DL.mkv",
        "A.Chorus.Line.1985.1080p.mkv",
        "Scuba.Diver.2023.1080p.mkv",
        "Bravo.Two.Zero.1999.1080p.mkv",
    ],
)
def test_audio_parser_no_false_positives(title: str) -> None:
    parsed = parse_audio_and_codecs(title)
    assert parsed.studio_name not in ("Кубик в Кубе", "Субтитры", "Русский", "Дубляж")
    assert "Кубик в Кубе" not in parsed.audio_tags
    assert "Субтитры" not in parsed.audio_tags
    assert "RU" not in parsed.audio_tags


def test_resolution_height_parsing_no_false_positives() -> None:
    # HDRezka / HDHub / WEBRip must NOT trigger 720p or 480p
    assert extract_resolution_height("Movie.2024.HDRezka.mkv", default=0) == 0
    assert extract_resolution_height("Show.S01E01.HDHub.mkv", default=0) == 0
    assert extract_resolution_height("Movie.2024.WEBRip.x264.mkv", default=0) == 0
    assert extract_resolution_height("Show.S01E01.WEB-DL.mkv", default=0) == 0

    # Valid resolutions
    assert extract_resolution_height("Dune.2024.2160p.HDR10.HEVC.mkv") == 2160
    assert extract_resolution_height("Dune.2024.4K.UHD.mkv") == 2160
    assert extract_resolution_height("Show.S01E01.1080p.WEB-DL.mkv") == 1080
    assert extract_resolution_height("Show.S01E01.FullHD.mkv") == 1080
    assert extract_resolution_height("[Ohys-Raws] Frieren - 01 (AT-X 1280x720 x264 AAC)") == 720
    assert extract_resolution_height("Movie.720p.HDRezka.mkv") == 720
    assert extract_resolution_height("Old.Clip.480p.DVDRip.mkv") == 480
    assert quality_label_for_height(2160) == "4K"
    assert quality_label_for_height(1080) == "1080p"


def test_video_codecs_strictly_separated_from_audio_tags() -> None:
    raw = "Dune.Part.Two.2024.2160p.WEB-DL.HEVC.x265.HDR10.Dolby.Vision.10bit.RHS.mkv"
    parsed = parse_audio_and_codecs(raw)
    assert "HEVC" in parsed.video_codecs
    assert "HDR10" in parsed.video_codecs
    assert "Dolby Vision" in parsed.video_codecs
    assert "10bit" in parsed.video_codecs

    assert parsed.studio_name == "Red Head Sound"
    assert "Red Head Sound" in parsed.audio_tags
    for forbidden in ("HEVC", "HDR", "HDR10", "Dolby Vision", "DV", "10bit", "AV1"):
        assert forbidden not in parsed.audio_tags

    meta = parse_torrent_metadata(raw)
    assert meta["quality"] == "4K"
    assert meta["resolution_height"] == 2160
    assert "HEVC" in meta["video_codecs"]
    assert "HDR10" in meta["video_codecs"]
    assert "Dolby Vision" in meta["video_codecs"]
    assert "Red Head Sound" in meta["audio_tags"]
    assert "HEVC" not in meta["audio_tags"]
    assert "HDR" not in meta["audio_tags"]
    assert meta["language"] == "ru"
    assert meta["is_raw_original"] is False


def test_torrent_metadata_raw_original_preserved() -> None:
    meta = parse_torrent_metadata("[Ohys-Raws] Sousou no Frieren - 01 (AT-X 1280x720 x264 AAC)")
    assert meta["resolution_height"] == 720
    assert meta["is_raw_original"] is True
    assert "RAW / Original" in meta["audio_tags"]
    assert meta["language"] == "ja"


def test_extract_video_codecs_standalone() -> None:
    codecs = extract_video_codecs("Film.2024.2160p.UHD.AV1.HDR10+.DV.10-bit.mkv")
    assert "AV1" in codecs
    assert "HDR10+" in codecs
    assert "Dolby Vision" in codecs
    assert "10bit" in codecs


# ---------------------------------------------------------------------------
# 2. TorrServer pick_episode_file & _parse_file_season_episode
# ---------------------------------------------------------------------------


def _make_ts_file(file_id: int, path: str, length: int = 1_500_000_000) -> TorrServerFileDTO:
    season, ep = _parse_file_season_episode(path)
    return TorrServerFileDTO(
        id=file_id,
        path=path,
        name=path.rsplit("/", 1)[-1],
        length=length,
        is_video=True,
        season=season,
        episode=ep,
    )


def test_pick_episode_file_zero_based_stremio_file_idx() -> None:
    files = [
        _make_ts_file(1, "Season 1/Show.S01E01.mkv", 1_500_000_000),
        _make_ts_file(2, "Season 1/Show.S01E02.mkv", 1_600_000_000),
        _make_ts_file(3, "Season 1/Show.S01E03.mkv", 1_550_000_000),
    ]
    # Stremio 0-based fileIdx: 0 -> id=1, 1 -> id=2, 2 -> id=3 (no off-by-one!)
    p0 = TorrServerClient.pick_episode_file(files, season=1, episode=1, preferred_file_idx=0, file_idx_base=0)
    p1 = TorrServerClient.pick_episode_file(files, season=1, episode=1, preferred_file_idx=1, file_idx_base=0)
    p2 = TorrServerClient.pick_episode_file(files, season=1, episode=1, preferred_file_idx=2, file_idx_base=0)
    assert p0 is not None and p0.id == 1
    assert p1 is not None and p1.id == 2
    assert p2 is not None and p2.id == 3

    # 1-based TorrServer file_id: 2 -> id=2
    p_one = TorrServerClient.pick_episode_file(files, season=1, episode=1, preferred_file_idx=2, file_idx_base=1)
    assert p_one is not None and p_one.id == 2


def test_parse_file_season_episode_boundaries_and_noise() -> None:
    # Word boundary before S: "Boys 01" and "Princess 12" must NOT parse season=1 or season=12 from trailing 's'
    s_boys, e_boys = _parse_file_season_episode("The Boys 01.mkv")
    assert s_boys is None and e_boys == 1

    s_prin, e_prin = _parse_file_season_episode("Princess 12.mkv")
    assert s_prin is None and e_prin == 12

    # Technical bracket tokens [720], [264], [10bit] must NOT be parsed as episode numbers
    s_tech, e_tech = _parse_file_season_episode("[SubGroup] Frieren [720][264][10bit] - 05.mkv")
    assert s_tech is None and e_tech == 5

    # Dorama / RuTracker patterns
    assert _parse_file_season_episode("Squid Game 01 из 16 (SoftBox).mkv") == (None, 1)
    assert _parse_file_season_episode("Queen of Tears 05 of 16.mkv") == (None, 5)
    assert _parse_file_season_episode("Dorama [07/16] 1080p.mkv") == (None, 7)
    assert _parse_file_season_episode("Серия 03 - Дорама.mkv") == (None, 3)
    assert _parse_file_season_episode("Season 2/Show.S02E04-E05.1080p.mkv") == (2, 4)


def test_pick_episode_file_natural_sort_and_doramas() -> None:
    # Unparsed filenames sorted naturally: "pack/ch1.mkv", "pack/ch2.mkv", "pack/ch3.mkv", "pack/ch10.mkv"
    # Lexicographical sort would put ch10 before ch2; natural sort must pick ch2 for episode 2!
    unnumbered_style_files = [
        TorrServerFileDTO(id=1, path="pack/ch1_part.mkv", name="ch1_part.mkv", length=800_000_000, is_video=True),
        TorrServerFileDTO(id=2, path="pack/ch10_part.mkv", name="ch10_part.mkv", length=800_000_000, is_video=True),
        TorrServerFileDTO(id=3, path="pack/ch2_part.mkv", name="ch2_part.mkv", length=800_000_000, is_video=True),
        TorrServerFileDTO(id=4, path="pack/ch3_part.mkv", name="ch3_part.mkv", length=800_000_000, is_video=True),
    ]
    picked = TorrServerClient.pick_episode_file(unnumbered_style_files, season=1, episode=2)
    assert picked is not None
    assert picked.path == "pack/ch2_part.mkv"

    # Dorama pack with "01 из 16" naming
    dorama_files = [
        _make_ts_file(1, "Goblin/Goblin 01 из 16 [SoftBox][1080p].mkv", 1_200_000_000),
        _make_ts_file(2, "Goblin/Goblin 02 из 16 [SoftBox][1080p].mkv", 1_200_000_000),
        _make_ts_file(3, "Goblin/Goblin 10 из 16 [SoftBox][1080p].mkv", 1_200_000_000),
    ]
    picked_dorama = TorrServerClient.pick_episode_file(dorama_files, season=1, episode=2)
    assert picked_dorama is not None
    assert picked_dorama.id == 2


# ---------------------------------------------------------------------------
# 3. Metadata enricher & SearchQuerySet (CJK/Hangul filtering + Ani.zip)
# ---------------------------------------------------------------------------


def test_search_query_set_excludes_raw_cjk_hangul() -> None:
    assert has_non_latin_script("葬送のフリーレン") is True
    assert has_non_latin_script("오징어 게임") is True
    assert has_non_latin_script("Sousou no Frieren") is False
    assert has_non_latin_script("Фрирен") is False

    qs = build_search_query_set(
        {
            "title": "Провожающая в последний путь Фрирен",
            "original_title": "葬送のフリーレン",
            "romaji_title": "Sousou no Frieren",
            "year": 2023,
            "type": "SERIES",
            "content_kind": "ANIME",
        },
        en_title_override="Frieren: Beyond Journey's End",
        season=1,
        episode=5,
    )
    jq_primary, jq_secondary = qs.jacred_queries()
    assert not has_non_latin_script(jq_primary)
    assert jq_secondary is not None and not has_non_latin_script(jq_secondary)
    assert not has_non_latin_script(qs.torznab_query())
    assert "Frieren" in qs.best_latin_query()

    # Korean dorama with Hangul original_title
    qs_kr = build_search_query_set(
        {
            "title": "Игра в кальмара",
            "original_title": "오징어 게임",
            "year": 2021,
            "type": "SERIES",
            "content_kind": "DORAMA",
        },
        en_title_override="Squid Game",
        season=2,
        episode=1,
    )
    kr_p, kr_s = qs_kr.jacred_queries()
    assert not has_non_latin_script(kr_p)
    assert kr_s == "Squid Game"
    assert qs_kr.best_latin_query() == "Squid Game"


def test_parse_anizip_and_tmdb_translations() -> None:
    anizip_data = {
        "titles": {"en": "Frieren: Beyond Journey's End", "x-jat": "Sousou no Frieren", "ja": "葬送のフリーレン"},
        "mappings": {
            "imdb_id": "tt22248376",
            "themoviedb_id": 209867,
            "mal_id": 52991,
            "anilist_id": 154587,
            "type": "TV",
        },
    }
    parsed = _parse_anizip_payload(anizip_data)
    assert parsed["imdb_id"] == "tt22248376"
    assert parsed["tmdb_id"] == 209867
    assert parsed["mal_id"] == 52991
    assert parsed["anilist_id"] == 154587
    assert parsed["en_title"] == "Frieren: Beyond Journey's End"
    assert parsed["romaji_title"] == "Sousou no Frieren"

    tmdb_translations = {
        "translations": {
            "translations": [
                {"iso_639_1": "ko", "iso_3166_1": "KR", "data": {"name": "오징어 게임"}},
                {"iso_639_1": "en", "iso_3166_1": "US", "data": {"name": "Squid Game"}},
            ]
        }
    }
    assert _extract_english_from_tmdb_translations(tmdb_translations) == "Squid Game"


# ---------------------------------------------------------------------------
# 4. Stream models, RAM cache (copy_values=False), and _clamp_height (4K)
# ---------------------------------------------------------------------------


def test_stream_models_and_nocopy_ttl_cache() -> None:
    v1 = StreamVariantDTO(
        variant_id="v1",
        transport="http",
        source_id="src_al",
        source_name="AniLiberty",
        provider_key="online_extractors",
        studio_key="aniliberty",
        studio_name="AniLiberty",
        audio_type="DUB",
        language="ru",
        resolution_height=1080,
        quality_label="1080p",
        container="hls",
        stream_url="https://cdn.example/1080.m3u8",
    )
    assert hasattr(StreamVariantDTO, "__slots__")
    assert v1.audio_id == "aniliberty::DUB::ru"
    assert v1.to_dict()["quality"] == "1080p"

    grp = AudioGroupDTO(
        audio_id=v1.audio_id,
        studio_key=v1.studio_key,
        studio_name=v1.studio_name,
        audio_type=v1.audio_type,
        language=v1.language,
        label="AniLiberty",
        transports=["http"],
        qualities=[1080],
        best_variant_id=v1.variant_id,
    )
    assert grp.to_dict()["audio_label"] == "AniLiberty"
    pool = EpisodeCandidatePool(
        title_id="t1",
        episode_id="e1",
        season_number=1,
        episode_number=1,
        variants=[v1],
        source_stats=[{"source": "AniLiberty", "count": 1}],
        created_mono=100.0,
        expires_mono=1000.0,
    )
    assert pool.find_variant("v1") is v1
    cache = TTLLRUCache(max_size=16, ttl_sec=60, copy_values=False)
    cache.set("k1", pool)
    fetched = cache.get("k1")
    # Tier-1 RAM cache without deepcopy returns exact same pool instance
    assert fetched is pool


def test_clamp_height_allows_4k_except_senior_or_1080_cap() -> None:
    assert _clamp_height(2160, "2160", ui_mode="web_full") == 2160
    assert _clamp_height(2160, None, ui_mode="web_full") == 2160
    assert _clamp_height(2160, "1080", ui_mode="web_full") == 1080
    assert _clamp_height(2160, "2160", ui_mode="senior_tv") == 1080
    assert _clamp_height(1080, "2160", ui_mode="web_full") == 1080


# ---------------------------------------------------------------------------
# 5. OnlineExtractorsProvider & StremioAddonProvider Stage 1/2 behavior
# ---------------------------------------------------------------------------


def test_aniliberty_missing_episode_does_not_fallback_to_ep1() -> None:
    provider = OnlineExtractorsProvider()

    async def _fake_fetch(*_args: Any, **_kwargs: Any) -> tuple[dict[str, Any], float, str]:
        return (
            {
                "alias": "frieren",
                "episodes": [
                    {"ordinal": 1, "hls_1080": "https://cdn.example/ep1_1080.m3u8"},
                    {"ordinal": 2, "hls_1080": "https://cdn.example/ep2_1080.m3u8"},
                ],
            },
            0.95,
            "Frieren",
        )

    provider._fetch_aniliberty_release = _fake_fetch  # type: ignore[method-assign]
    ctx = PlaybackContextDTO(
        title_id="t1",
        episode_id="e5",
        title="Frieren",
        content_type="SERIES",
        content_kind="ANIME",
        season_number=1,
        episode_number=5,
    )
    with pytest.raises(StreamNotFoundError):
        asyncio.run(provider._resolve_aniliberty(None, ctx, "https://aniliberty.top/api/v1"))  # type: ignore[arg-type]

    # And _collect_aniliberty_variants returns [] for missing episode, all qualities for ep 2
    assert asyncio.run(provider._collect_aniliberty_variants(None, ctx, ["https://aniliberty.top/api/v1"])) == []  # type: ignore[arg-type]


def test_hdrezka_translators_dict_unpacking_and_lazy_variants() -> None:
    class _FakeStream:
        videos = {
            "1080p Ultra": "https://cdn.rezka.example/1080.m3u8",
            "720p": "https://cdn.rezka.example/720.m3u8",
        }
        subtitles = None

    class _FakeRezkaApi:
        def __init__(self, url: str) -> None:
            self.url = url
            # HdRezkaApi exposes translators as {translator_name: translator_id}
            self.translators = {
                "LostFilm": 111,
                "HDRezka Studio": 222,
                "Original (+субтитры)": 238,
            }

        def getStream(self, season: int = 1, episode: int = 1, translation: Any = None) -> _FakeStream:
            self.last_translation = translation
            return _FakeStream()

    fake_mod = SimpleNamespace(HdRezkaApi=_FakeRezkaApi)
    provider = OnlineExtractorsProvider(hdrezka_module=fake_mod)
    ctx = PlaybackContextDTO(
        title_id="t_boys",
        episode_id="e1",
        title="Пацаны",
        original_title="The Boys",
        content_type="SERIES",
        content_kind="SERIES",
        season_number=1,
        episode_number=1,
        preferred_voiceovers=["LostFilm"],
        external_ids=TitleExternalIdsDTO(rezka_url="https://hdrezka.ag/series/fiction/31090-pacany.html"),
    )

    variants = asyncio.run(provider._collect_hdrezka_variants(None, ctx, ["https://hdrezka.ag"]))  # type: ignore[arg-type]
    ready = [v for v in variants if v.stream_url is not None]
    lazy = [v for v in variants if v.lazy_resolve is not None]
    assert len(ready) == 2
    assert {v.resolution_height for v in ready} == {1080, 720}
    assert all(v.studio_name == "LostFilm" for v in ready)
    assert len(lazy) == 2
    assert {v.lazy_resolve["translator_id"] for v in lazy if v.lazy_resolve} == {"222", "238"}


def test_stremio_collect_variants_single_pass_http_and_torrent() -> None:
    class _FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "streams": [
                    {
                        "name": "YaStream\n1080p",
                        "title": "Dune Part Two | Red Head Sound | 1080p",
                        "url": "https://yastream.example/dune_1080.m3u8",
                    },
                    {
                        "name": "Torrentio\n4K HDR",
                        "title": "Dune.Part.Two.2024.2160p.HDR10.HEVC.LostFilm\n👤 142 💾 18.5 GB",
                        "infoHash": "a" * 40,
                        "fileIdx": 0,
                    },
                ]
            }

    class _FakeClient:
        def __init__(self) -> None:
            self.calls = 0

        async def get(self, url: str, **_kwargs: Any) -> _FakeResp:
            self.calls += 1
            return _FakeResp()

    fake_client = _FakeClient()
    provider = StremioAddonProvider(http_client=fake_client)  # type: ignore[arg-type]
    ctx = PlaybackContextDTO(
        title_id="t_dune",
        episode_id="ep_dune",
        title="Дюна: Часть вторая",
        original_title="Dune: Part Two",
        content_type="MOVIE",
        content_kind="MOVIE",
        external_ids=TitleExternalIdsDTO(imdb_id="tt15239678"),
        source_base_url="https://addon.example/manifest.json",
    )
    variants = asyncio.run(provider.collect_variants(ctx, source_name="HybridAddon"))
    assert fake_client.calls == 1
    http_v = [v for v in variants if v.transport == "http"]
    tor_v = [v for v in variants if v.transport == "torrent"]
    assert len(http_v) == 1
    assert http_v[0].studio_name == "Red Head Sound"
    assert http_v[0].resolution_height == 1080

    assert len(tor_v) == 1
    assert tor_v[0].studio_name == "LostFilm"
    assert tor_v[0].resolution_height == 2160
    assert tor_v[0].file_idx == 0
    assert tor_v[0].file_idx_base == 0
    assert tor_v[0].seeders == 142
    assert "HDR10" in tor_v[0].video_codecs
    assert "HEVC" in tor_v[0].video_codecs
