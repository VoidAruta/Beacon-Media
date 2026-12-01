"""Compact ARM64-friendly data models for Unified Playback & Source Aggregator."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import re
import time
from typing import Any, Literal


def make_variant_id(transport: str, source_id: str, unique_key: str) -> str:
    """Deterministic compact variant_id (e.g. 'v_a1b2c3d4e5f6')."""
    raw = f"{transport}:{source_id}:{unique_key}".encode("utf-8", errors="ignore")
    return f"v_{hashlib.sha1(raw).hexdigest()[:12]}"


@dataclass(slots=True)
class StreamVariantDTO:
    """Unified playable candidate across HTTP extractors, Stremio addons, and torrent indexers."""

    variant_id: str
    transport: Literal["http", "torrent"]
    source_id: str
    source_name: str
    provider_key: str

    # Normalized audio / voiceover metadata
    studio_key: str
    studio_name: str
    audio_type: Literal["DUB", "SUB", "ORIGINAL"] = "DUB"
    language: str = "ru"

    # Video resolution & codec metadata (strictly separated from studio_name)
    resolution_height: int = 1080
    quality_label: str = "1080p"
    video_codecs: tuple[str, ...] = ()
    container: str = "unknown"  # hls | mp4 | mkv | webm | unknown
    source_type: str = "UNKNOWN"  # REMUX | BLURAY | BDRIP | WEB-DL | WEBRIP | HDTV | DVDRIP | CAM | UNKNOWN
    video_codec: str = "UNKNOWN"  # H264 | HEVC | AV1 | VP9 | UNKNOWN
    bit_depth: int = 8  # 8 | 10
    hdr_formats: tuple[str, ...] = ()  # ("DV", "HDR10+", "HDR10", "HLG", "HDR")
    audio_mode: str = "DUB"  # DUB | MVO | DVO | AVO | SUB | ORIGINAL
    is_hi10p: bool = False
    is_dv_p5: bool = False
    tracker: str = ""

    # Activation payload
    stream_url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    magnet_or_link: str | None = None
    info_hash: str | None = None
    file_idx: int | None = None
    file_idx_base: Literal[0, 1] = 0
    seeders: int = 0
    size_bytes: int = 0
    raw_title: str = ""
    subtitles: list[dict[str, str]] = field(default_factory=list)
    # Optional lazy HTTP resolution descriptor (e.g. HDRezka non-primary translator)
    lazy_resolve: dict[str, Any] | None = None
    url_expires_mono: float | None = None
    # Timing hints (e.g. AniLiberty OP/ED skips) & external ID discoveries
    intro_start_sec: int | None = None
    intro_end_sec: int | None = None
    credits_start_sec: int | None = None
    external_id_updates: dict[str, Any] = field(default_factory=dict)
    use_proxy: bool = False
    needs_codec_filter: bool = False
    score: float = 0.0

    @property
    def audio_id(self) -> str:
        return f"{self.studio_key}::{self.audio_type}::{self.language}"

    def is_url_expired(self, now_mono: float | None = None) -> bool:
        if self.url_expires_mono is None:
            return False
        cur = time.monotonic() if now_mono is None else now_mono
        return cur >= self.url_expires_mono

    def to_dict(self, *, is_active: bool = False) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "transport": self.transport,
            "source_id": self.source_id,
            "source_name": self.source_name,
            "provider_key": self.provider_key,
            "tracker": self.tracker,
            "audio_id": self.audio_id,
            "studio_key": self.studio_key,
            "studio_name": self.studio_name,
            "audio_type": self.audio_type,
            "audio_mode": self.audio_mode,
            "language": self.language,
            "resolution_height": self.resolution_height,
            "quality": self.quality_label,
            "source_type": self.source_type,
            "video_codec": self.video_codec,
            "bit_depth": self.bit_depth,
            "hdr_formats": list(self.hdr_formats),
            "video_codecs": list(self.video_codecs),
            "is_hi10p": self.is_hi10p,
            "is_dv_p5": self.is_dv_p5,
            "container": self.container,
            "info_hash": self.info_hash,
            "file_idx": self.file_idx,
            "file_idx_base": self.file_idx_base,
            "seeders": self.seeders,
            "size_bytes": self.size_bytes,
            "raw_title": self.raw_title,
            "is_lazy": bool(self.lazy_resolve and not self.stream_url),
            "score": round(self.score, 2),
            "is_active": is_active,
        }


@dataclass(slots=True)
class AudioGroupDTO:
    """Aggregated voiceover row exposed in the player's unified audio selector."""

    audio_id: str
    studio_key: str
    studio_name: str
    audio_type: Literal["DUB", "SUB", "ORIGINAL"]
    language: str
    label: str
    transports: list[Literal["http", "torrent"]] | tuple[str, ...]
    qualities: list[int] | tuple[int, ...]
    best_variant_id: str
    best_score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "audio_id": self.audio_id,
            "studio_key": self.studio_key,
            "studio_name": self.studio_name,
            "audio_label": self.label,
            "audio_type": self.audio_type,
            "lang": self.language,
            "transports": list(self.transports),
            "qualities": list(self.qualities),
            "best_variant_id": self.best_variant_id,
        }


@dataclass(slots=True)
class PlaybackQualityNodeDTO:
    """Resolution node inside a voiceover branch of PlaybackOptionsTree."""

    height: int
    quality_label: str
    is_selected: bool
    best_variant_id: str
    releases: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "height": self.height,
            "quality_label": self.quality_label,
            "is_selected": self.is_selected,
            "best_variant_id": self.best_variant_id,
            "releases": list(self.releases),
        }


@dataclass(slots=True)
class PlaybackVoiceoverNodeDTO:
    """Voiceover / studio branch inside PlaybackOptionsTree."""

    audio_id: str
    studio_key: str
    studio_name: str
    audio_label: str
    audio_type: Literal["DUB", "SUB", "ORIGINAL"]
    audio_mode: str
    language: str
    is_selected: bool
    best_variant_id: str
    best_score: float
    transports: tuple[str, ...]
    max_height: int
    qualities: list[PlaybackQualityNodeDTO]

    def to_dict(self) -> dict[str, Any]:
        return {
            "audio_id": self.audio_id,
            "studio_key": self.studio_key,
            "studio_name": self.studio_name,
            "audio_label": self.audio_label,
            "audio_type": self.audio_type,
            "audio_mode": self.audio_mode,
            "language": self.language,
            "is_selected": self.is_selected,
            "best_variant_id": self.best_variant_id,
            "transports": list(self.transports),
            "max_height": self.max_height,
            "qualities": [q.to_dict() for q in self.qualities],
        }


@dataclass(slots=True)
class PlaybackOptionsTreeDTO:
    """Hierarchical PlaybackOptionsTree (Voiceover -> Quality -> Release) for the web/TV player."""

    strategy: Literal["torrent_first", "hybrid", "direct_first"]
    torrents_enabled: bool
    torrents_searched: bool
    can_search_torrents: bool
    selected_variant_id: str
    selected_audio_id: str
    selected_studio_key: str
    selected_transport: Literal["http", "torrent"]
    selected_resolution: int
    total_variants: int
    transports_summary: dict[str, dict[str, Any]]
    voiceovers: list[PlaybackVoiceoverNodeDTO]
    source_stats: dict[str, dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "torrents_enabled": self.torrents_enabled,
            "torrents_searched": self.torrents_searched,
            "can_search_torrents": self.can_search_torrents,
            "selected_variant_id": self.selected_variant_id,
            "selected_audio_id": self.selected_audio_id,
            "selected_studio_key": self.selected_studio_key,
            "selected_transport": self.selected_transport,
            "selected_resolution": self.selected_resolution,
            "total_variants": self.total_variants,
            "transports_summary": self.transports_summary,
            "voiceovers": [v.to_dict() for v in self.voiceovers],
            "source_stats": self.source_stats,
        }


@dataclass(slots=True)
class EpisodeCandidatePool:
    """Tier-1 RAM cache entry holding all discovered variants for one (title_id, episode_id)."""

    title_id: str
    episode_id: str
    season_number: int
    episode_number: int
    variants: list[StreamVariantDTO]
    source_stats: dict[str, dict[str, Any]]
    created_mono: float
    expires_mono: float
    strategy: str = "torrent_first"
    torrents_searched: bool = True

    def is_expired(self, now_mono: float | None = None) -> bool:
        cur = time.monotonic() if now_mono is None else now_mono
        return cur >= self.expires_mono

    def find_variant(self, variant_id: str) -> StreamVariantDTO | None:
        for v in self.variants:
            if v.variant_id == variant_id:
                return v
        return None


_NON_LATIN_ASIAN_SCRIPT_RE = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af\u1100-\u11ff\u0e00-\u0e7f\u0600-\u06ff]"
)
_CYRILLIC_SCRIPT_RE = re.compile(r"[а-яА-ЯёЁ]")
_LATIN_SCRIPT_RE = re.compile(r"[a-zA-Z]")

_RU_INDEXER_TOKENS: tuple[str, ...] = (
    "jacred",
    "rutracker",
    "rutor",
    "kinozal",
    "nnmclub",
    "nnm-club",
    "megapeer",
    "selezen",
    "bitru",
    "toloka",
    "bluebird",
    "lostfilm",
    "baibako",
    "anilibria",
    "aniliberty",
    "korsar",
    "underverse",
)
_INTL_INDEXER_TOKENS: tuple[str, ...] = (
    "nyaa",
    "animetosho",
    "tosho",
    "subsplease",
    "erai-raws",
    "1337x",
    "rarbg",
    "therarbg",
    "yts",
    "piratebay",
    "tpb",
    "torrentgalaxy",
    "tgx",
    "eztv",
    "limetorrents",
    "torrentio",
    "mediafusion",
    "stremio",
    "bitsearch",
    "solidtorrents",
    "anidex",
    "tokyotosho",
)


def _contains_non_latin_asian(text: str | None) -> bool:
    return bool(text and _NON_LATIN_ASIAN_SCRIPT_RE.search(text))


def _contains_cyrillic(text: str | None) -> bool:
    return bool(text and _CYRILLIC_SCRIPT_RE.search(text))


def _is_clean_latin(text: str | None) -> bool:
    raw = (text or "").strip()
    if not raw:
        return False
    return bool(_LATIN_SCRIPT_RE.search(raw)) and not _contains_non_latin_asian(raw) and not _contains_cyrillic(raw)


def classify_indexer_script_target(
    source_name: str | None = None,
    base_url: str | None = None,
    provider_key: str | None = None,
) -> Literal["ru", "international", "auto"]:
    """Classify an indexer's expected query script ('ru' | 'international' | 'auto')."""
    pkey = (provider_key or "").strip().lower()
    if pkey == "jacred":
        return "ru"
    if pkey == "stremio_addon":
        return "international"
    blob = f"{source_name or ''} {base_url or ''}".casefold()
    if any(tok in blob for tok in _RU_INDEXER_TOKENS):
        return "ru"
    if any(tok in blob for tok in _INTL_INDEXER_TOKENS):
        return "international"
    if pkey == "torrent_rss":
        # Default torrent RSS feeds (e.g. Nyaa/AnimeTosho mirrors) are international
        return "international"
    return "auto"


@dataclass(slots=True)
class SearchQuerySet:
    """Clean, script-aware search terms & cross-platform IDs for torrent and stream providers."""

    ru_title: str = ""
    en_title: str = ""
    romaji_title: str = ""
    raw_original_title: str = ""
    custom_query: str = ""
    imdb_id: str | None = None
    tmdb_id: int | None = None
    kp_id: int | None = None
    mal_id: int | None = None
    anilist_id: int | None = None
    shikimori_id: str | None = None
    tvmaze_id: int | None = None
    thetvdb_id: int | None = None
    year: int | None = None
    content_type: Literal["MOVIE", "SERIES"] = "MOVIE"
    content_kind: str = "MOVIE"
    season: int | None = None
    episode: int | None = None
    absolute_episode: int | None = None

    def best_latin_query(self) -> str:
        """Return best strictly Latin/ASCII query (never CJK/Hangul, never Cyrillic)."""
        for cand in (self.custom_query, self.en_title, self.romaji_title):
            cleaned = (cand or "").strip()
            if cleaned and not _contains_non_latin_asian(cleaned) and not _contains_cyrillic(cleaned):
                return cleaned
        return ""

    def international_query(self, *, prefer_romaji: bool = False) -> str:
        """Strictly Latin/Romaji query for international trackers (Nyaa / AnimeTosho / Stremio).

        Returns '' when only Cyrillic/CJK titles exist so callers skip wasted requests.
        """
        cq = self.custom_query.strip()
        if cq and not _contains_non_latin_asian(cq) and not _contains_cyrillic(cq):
            return cq
        order = (self.romaji_title, self.en_title) if prefer_romaji else (self.en_title, self.romaji_title)
        for cand in order:
            cleaned = (cand or "").strip()
            if cleaned and not _contains_non_latin_asian(cleaned) and not _contains_cyrillic(cleaned):
                return cleaned
        return ""

    def torznab_query(self, *, target: Literal["auto", "ru", "international"] = "auto") -> str:
        """Script-matched query for Torznab/Jackett/Prowlarr indexers."""
        if target == "international":
            return self.international_query(prefer_romaji=(self.content_kind in ("ANIME", "DONGHUA")))
        if target == "ru":
            cq = self.custom_query.strip()
            if cq and not _contains_non_latin_asian(cq):
                return cq
            for cand in (self.ru_title, self.en_title, self.romaji_title):
                cleaned = (cand or "").strip()
                if cleaned and not _contains_non_latin_asian(cleaned):
                    return cleaned
            return ""
        # 'auto' (e.g. Jackett /all multi-tracker endpoint): prefer Latin, fall back to clean Cyrillic
        latin = self.international_query(prefer_romaji=(self.content_kind in ("ANIME", "DONGHUA")))
        if latin:
            return latin
        for cand in (self.custom_query, self.ru_title):
            cleaned = (cand or "").strip()
            if cleaned and not _contains_non_latin_asian(cleaned):
                return cleaned
        return ""

    def rss_query(
        self,
        *,
        raw_only: bool = False,
        target: Literal["international", "ru"] = "international",
    ) -> str:
        """Best query for Nyaa / AnimeTosho / Torrent RSS (never sends Cyrillic/CJK to international feeds)."""
        if target == "ru":
            cq = self.custom_query.strip()
            if cq and not _contains_non_latin_asian(cq):
                return cq
            for cand in (self.ru_title, self.en_title, self.romaji_title):
                cleaned = (cand or "").strip()
                if cleaned and not _contains_non_latin_asian(cleaned):
                    return cleaned
            return ""
        # International feeds (Nyaa, AnimeTosho, SubsPlease): strictly Romaji / English Latin only
        return self.international_query(prefer_romaji=(raw_only or self.content_kind in ("ANIME", "DONGHUA")))

    def jacred_queries(self) -> tuple[str, str | None]:
        """Return (primary_ru_or_custom, secondary_latin_or_romaji) for Russian trackers / JacRed.

        Never returns raw CJK/Hangul strings.
        """
        cq = self.custom_query.strip()
        if cq and not _contains_non_latin_asian(cq):
            return cq, None
        ru_clean = self.ru_title.strip() if not _contains_non_latin_asian(self.ru_title) else ""
        en_clean = self.en_title.strip() if not _contains_non_latin_asian(self.en_title) else ""
        romaji_clean = self.romaji_title.strip() if not _contains_non_latin_asian(self.romaji_title) else ""

        primary = ru_clean or en_clean or romaji_clean
        secondary: str | None = None
        for cand in (en_clean, romaji_clean):
            if cand and cand.casefold() != primary.casefold():
                secondary = cand
                break
        return primary, secondary
