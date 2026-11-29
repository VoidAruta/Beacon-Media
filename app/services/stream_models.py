"""Compact ARM64-friendly data models for Unified Playback & Source Aggregator."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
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
            "audio_id": self.audio_id,
            "studio_key": self.studio_key,
            "studio_name": self.studio_name,
            "audio_type": self.audio_type,
            "language": self.language,
            "resolution_height": self.resolution_height,
            "quality": self.quality_label,
            "video_codecs": list(self.video_codecs),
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
    transports: list[Literal["http", "torrent"]]
    qualities: list[int]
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
class EpisodeCandidatePool:
    """Tier-1 RAM cache entry holding all discovered variants for one (title_id, episode_id)."""

    title_id: str
    episode_id: str
    season_number: int
    episode_number: int
    variants: list[StreamVariantDTO]
    source_stats: list[dict[str, Any]]
    created_mono: float
    expires_mono: float

    def is_expired(self, now_mono: float | None = None) -> bool:
        cur = time.monotonic() if now_mono is None else now_mono
        return cur >= self.expires_mono

    def find_variant(self, variant_id: str) -> StreamVariantDTO | None:
        for v in self.variants:
            if v.variant_id == variant_id:
                return v
        return None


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

    def best_latin_query(self) -> str:
        """Return best ASCII/Latin query (never raw CJK/Hangul)."""
        for cand in (self.custom_query, self.en_title, self.romaji_title):
            if cand and cand.strip():
                return cand.strip()
        return self.ru_title.strip()

    def torznab_query(self) -> str:
        """Best query for Torznab/Jackett/Prowlarr (English/Romaji preferred over CJK)."""
        return self.best_latin_query()

    def rss_query(self, *, raw_only: bool = False) -> str:
        """Best query for Nyaa / Torrent RSS (Romaji preferred for anime/raw)."""
        if self.custom_query.strip():
            return self.custom_query.strip()
        if raw_only and self.romaji_title.strip():
            return self.romaji_title.strip()
        for cand in (self.romaji_title, self.en_title, self.ru_title):
            if cand and cand.strip():
                return cand.strip()
        return ""

    def jacred_queries(self) -> tuple[str, str | None]:
        """Return (primary_ru_or_custom, secondary_latin_or_romaji) for JacRed."""
        if self.custom_query.strip():
            return self.custom_query.strip(), None
        primary = self.ru_title.strip() or self.en_title.strip() or self.romaji_title.strip()
        secondary: str | None = None
        for cand in (self.en_title, self.romaji_title):
            c = cand.strip()
            if c and c.casefold() != primary.casefold():
                secondary = c
                break
        return primary, secondary
