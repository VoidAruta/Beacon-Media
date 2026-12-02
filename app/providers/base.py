"""Abstract BaseMediaProvider interface, normalized DTOs, and shared codec/audio helpers."""
from __future__ import annotations

import hashlib
import re
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

import httpx

MAX_CATALOG_BATCH_LIMIT = 25


def clamp_catalog_limit(limit: int | None, default: int = MAX_CATALOG_BATCH_LIMIT) -> int:
    """Strictly bound per-sync batch sizes to protect 384 MB RAM on ARM64."""
    try:
        val = int(limit) if limit is not None else default
    except (TypeError, ValueError):
        val = default
    return max(1, min(val, MAX_CATALOG_BATCH_LIMIT))


def make_safe_title_id(prefix: str, raw_key: str) -> str:
    """Build a deterministic URL/API-safe title_id strictly within 64 chars."""
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(raw_key or "").strip()).strip("_")
    if not slug:
        slug = hashlib.sha1(repr(raw_key).encode("utf-8")).hexdigest()[:12]
    candidate = f"{prefix}{slug}"
    if len(candidate) <= 56:
        return candidate
    digest = hashlib.sha1(f"{prefix}{raw_key}".encode("utf-8")).hexdigest()[:8]
    keep = max(8, 56 - len(prefix) - 9)
    return f"{prefix}{slug[:keep]}_{digest}"

_INCOMPATIBLE_CODEC_RE = re.compile(
    r"(?<![a-z0-9])(hevc|x265|h\.?265|10[\s._\-]?bit|10bit|hi10p?|hdr10?\+?|dolby[\s._\-]?vision|dovi|dv|av1|vp0?9)(?![a-z0-9])",
    re.IGNORECASE,
)
_RES_4K_RE = re.compile(r"(?<![a-z0-9])(2160p?|4k|uhd)(?![a-z0-9])", re.IGNORECASE)
_H264_RE = re.compile(r"(?<![a-z0-9])(h\.?264|x264|avc1?)(?![a-z0-9])", re.IGNORECASE)
_RU_AUDIO_RE = re.compile(
    r"(?<![a-zа-яё0-9])(rus|ru|dub|mvo|dvo|avo|lostfilm|hdrezka|rhs|anilibria|aniliberty|anidub|animedia|kodik|jaskier|newstudio|baibako|alexfilm|kubik)(?![a-zа-яё0-9])|"
    r"(рус|дубляж|многоголос|закадр|озвучк)",
    re.IGNORECASE,
)
_CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")


class ProviderError(Exception):
    """Base error raised by content/video providers."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "PROVIDER_ERROR",
        status_code: int | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.retryable = retryable


class StreamNotFoundError(ProviderError):
    def __init__(self, message: str = "No matching stream found", **kwargs: Any) -> None:
        super().__init__(message, code="STREAM_NOT_FOUND", retryable=False, **kwargs)


class IncompatibleCodecError(ProviderError):
    def __init__(
        self,
        message: str = "Only incompatible codecs (e.g. HEVC/HDR/4K) available for this device",
        **kwargs: Any,
    ) -> None:
        super().__init__(message, code="INCOMPATIBLE_CODEC", retryable=False, **kwargs)


def is_tv_incompatible_release(text: str, *, max_height: int = 1080) -> bool:
    """Reject HEVC/x265/10-bit/HDR/DolbyVision/AV1/VP9 and 4K when capped at <= 1080p."""
    if not text:
        return False
    if _INCOMPATIBLE_CODEC_RE.search(text):
        return True
    if max_height <= 1080 and _RES_4K_RE.search(text):
        return True
    return False


def extract_resolution_height(text: str, default: int = 720) -> int:
    from app.providers.audio_parser import extract_resolution_height as _parse_height

    return _parse_height(text, default=default)


def has_h264_codec_marker(text: str) -> bool:
    return bool(text and _H264_RE.search(text))


def has_russian_audio_marker(
    text: str, voices: list[str] | None = None
) -> bool:
    if voices:
        joined = " ".join(str(v) for v in voices if v)
        if _CYRILLIC_RE.search(joined) or _RU_AUDIO_RE.search(joined):
            return True
    return bool(text and _RU_AUDIO_RE.search(text))


def is_original_japanese_audio_label(text: str | None) -> bool:
    """Detect Japanese / Original / RAW audio tracks (without forced dubbing)."""
    from app.providers.audio_parser import is_original_japanese_audio

    return is_original_japanese_audio(text)


def detect_audio_metadata(
    text: str,
    *,
    voices: list[str] | None = None,
    preferred: list[str] | None = None,
    default_studio: str = "Русская озвучка",
) -> tuple[str, str, Literal["DUB", "SUB", "ORIGINAL"]]:
    from app.providers.audio_parser import parse_audio_and_codecs

    parsed = parse_audio_and_codecs(
        text,
        voices=voices,
        preferred=preferred,
        default_studio=default_studio,
    )
    return parsed.studio_name, parsed.studio_name, parsed.audio_type


@dataclass
class AudioTrackDTO:
    studio_name: str
    audio_label: str
    audio_type: Literal["DUB", "SUB", "ORIGINAL"] = "DUB"
    language: str = "ru"


@dataclass
class EpisodeDTO:
    episode_id: str
    season_number: int
    episode_number: int
    title: str
    subtitle: str | None
    duration_sec: int
    external_episode_id: str
    credits_start_sec: int | None = None
    intro_start_sec: int | None = None
    intro_end_sec: int | None = None
    air_date: str | None = None
    available_audio: list[AudioTrackDTO] = field(default_factory=list)
    subtitles: list[dict[str, str]] = field(default_factory=list)


_AIR_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def utc_today_iso() -> str:
    """Return today's UTC calendar date as YYYY-MM-DD."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def is_future_air_date(air_date: str | None, *, today_iso: str | None = None) -> bool:
    """Return True when air_date encodes a valid YYYY-MM-DD strictly in the future."""
    if not air_date:
        return False
    raw = str(air_date).strip()
    if not _AIR_DATE_RE.match(raw):
        return False
    ref = today_iso or utc_today_iso()
    return raw[:10] > ref


def release_episode_sort_key(season_number: int, episode_number: int) -> tuple[int, int, int]:
    """Numerical release-order sort key: regular seasons 1..N first, specials (season 0) last."""
    s_num = int(season_number)
    e_num = int(episode_number)
    return (1 if s_num == 0 else 0, s_num, e_num)


def count_released_episodes(
    episodes: Sequence[EpisodeDTO | Mapping[str, Any]],
    *,
    content_type: str = "SERIES",
    today_iso: str | None = None,
) -> int:
    """Count distinct released/actual episodes (excluding future air dates, duplicates, and specials when regular seasons exist)."""
    ref = today_iso or utc_today_iso()
    seen_all: set[tuple[int, int]] = set()
    seen_main: set[tuple[int, int]] = set()
    for ep in episodes:
        if isinstance(ep, Mapping):
            s_num = int(ep.get("season_number") or 0)
            e_num = int(ep.get("episode_number") or 0)
            air_d = ep.get("air_date")
        else:
            s_num = int(ep.season_number)
            e_num = int(ep.episode_number)
            air_d = ep.air_date
        if is_future_air_date(str(air_d) if air_d else None, today_iso=ref):
            continue
        key = (s_num, e_num)
        seen_all.add(key)
        if s_num > 0:
            seen_main.add(key)
    if str(content_type).upper() == "MOVIE":
        return 1 if (seen_all or episodes) else 0
    if seen_main:
        return len(seen_main)
    return len(seen_all)


def released_episodes_count_sql(title_alias: str = "t") -> str:
    """Correlated SQLite subquery counting distinct aired episodes (season > 0 preferred, no future dates)."""
    return (
        "(SELECT CASE "
        f"WHEN {title_alias}.type = 'MOVIE' THEN COUNT(DISTINCT ex.season_number || ':' || ex.episode_number) "
        "WHEN EXISTS ("
        "SELECT 1 FROM episodes ex2 "
        f"WHERE ex2.title_id = {title_alias}.title_id AND ex2.season_number > 0 "
        "AND (ex2.air_date IS NULL OR trim(ex2.air_date) = '' OR substr(trim(ex2.air_date), 1, 10) <= date('now'))"
        ") THEN COUNT(DISTINCT CASE "
        "WHEN ex.season_number > 0 "
        "AND (ex.air_date IS NULL OR trim(ex.air_date) = '' OR substr(trim(ex.air_date), 1, 10) <= date('now')) "
        "THEN ex.season_number || ':' || ex.episode_number END) "
        "ELSE COUNT(DISTINCT CASE "
        "WHEN ex.air_date IS NULL OR trim(ex.air_date) = '' OR substr(trim(ex.air_date), 1, 10) <= date('now') "
        "THEN ex.season_number || ':' || ex.episode_number END) "
        "END "
        f"FROM episodes ex WHERE ex.title_id = {title_alias}.title_id)"
    )


@dataclass
class MediaTitleDTO:
    title_id: str
    external_id: str
    type: Literal["MOVIE", "SERIES"]
    content_kind: Literal["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"]
    title: str
    year: int
    duration_minutes: int
    seasons_count: int
    country_label: str
    genres_label: str
    rating: float
    short_tagline: str
    short_description: str
    original_title: str | None = None
    romaji_title: str | None = None
    cast_text: str = ""
    series_status: Literal["RELEASED", "ONGOING", "COMPLETED", "ANNOUNCED"] = "COMPLETED"
    air_day_of_week: int | None = None
    next_episode_at: str | None = None
    poster_source_url: str | None = None
    backdrop_source_url: str | None = None
    palette_rgb: tuple[int, int, int] = (44, 62, 80)
    is_calibration_blitz: bool = False
    blitz_short_line: str | None = None
    tags: list[tuple[str, str]] = field(default_factory=list)
    episodes: list[EpisodeDTO] = field(default_factory=list)
    external_ids: dict[str, Any] = field(default_factory=dict)
    original_language: str | None = None
    release_date: str | None = None
    vote_count: int = 0
    popularity: float = 0.0
    playable_status: Literal["unknown", "verified", "unavailable"] = "unknown"


@dataclass
class TitleExternalIdsDTO:
    title_id: str = ""
    tmdb_id: int | None = None
    tmdb_media_type: str | None = None
    imdb_id: str | None = None
    kp_id: int | None = None
    shikimori_id: str | None = None
    mal_id: int | None = None
    anilist_id: int | None = None
    thetvdb_id: int | None = None
    tvmaze_id: int | None = None
    aniliberty_alias: str | None = None
    rezka_url: str | None = None
    match_source: str | None = None
    match_label: str | None = None
    match_confidence: float | None = None


@dataclass
class PlaybackContextDTO:
    title_id: str
    episode_id: str
    title: str
    original_title: str | None = None
    romaji_title: str | None = None
    year: int = 0
    content_type: Literal["MOVIE", "SERIES"] = "MOVIE"
    content_kind: str = "MOVIE"
    season_number: int = 0
    episode_number: int = 0
    episodes_count: int = 0
    title_source_id: str = ""
    external_id: str = ""
    external_episode_id: str = ""
    ui_mode: Literal["senior_tv", "web_full"] = "senior_tv"
    require_tv_compatible: bool = True
    max_height: int = 1080
    preferred_voiceovers: list[str] = field(default_factory=list)
    external_ids: TitleExternalIdsDTO | None = None
    source_id: str = ""
    source_base_url: str | None = None
    source_config: dict[str, Any] = field(default_factory=dict)


@dataclass
class ResolvedStreamDTO:
    upstream_url: str
    fallback_upstream_url: str | None
    format: Literal["HLS", "MP4"]
    resolution_height: int
    audio_label: str
    studio_name: str
    audio_type: Literal["DUB", "SUB", "ORIGINAL"]
    http_headers: dict[str, str] = field(default_factory=dict)
    use_proxy: bool = False
    needs_codec_filter: bool = False
    intro_start_sec: int | None = None
    intro_end_sec: int | None = None
    credits_start_sec: int | None = None
    external_id_updates: dict[str, Any] = field(default_factory=dict)
    subtitles: list[dict[str, str]] = field(default_factory=list)


class BaseMediaProvider(ABC):
    """Plugin interface for all Beacon Media sources."""

    provider_key: str
    display_name: str
    is_metadata_only: bool = False

    def __init__(
        self,
        http_client: httpx.AsyncClient | None = None,
        *,
        proxy_manager: Any | None = None,
    ) -> None:
        self.http_client = http_client
        self.proxy_manager = proxy_manager

    def set_http_client(self, http_client: httpx.AsyncClient | None) -> None:
        self.http_client = http_client

    def set_proxy_manager(self, proxy_manager: Any | None) -> None:
        self.proxy_manager = proxy_manager

    def _require_http_client(self, config: dict[str, Any] | None = None) -> Any:
        from app.core.proxy_router import (
            ProxyAwareHttpClient,
            ProxyRoutePolicy,
            create_http_client,
        )

        policy_raw = None
        if isinstance(config, dict):
            if isinstance(config.get("_proxy_policy"), dict):
                policy_raw = config["_proxy_policy"]
            elif config.get("proxy_mode") or config.get("proxy_url"):
                policy_raw = config
        policy = ProxyRoutePolicy.from_mapping(policy_raw) if policy_raw else None

        if policy and policy.proxy_mode in ("proxy", "auto_fallback") and policy.proxy_url:
            if self.proxy_manager is not None:
                return self.proxy_manager.get_routed_client(policy)
            direct_cl = self.http_client or create_http_client(
                timeout=httpx.Timeout(10.0, connect=3.0),
                follow_redirects=True,
            )
            proxy_cl = create_http_client(
                proxy_url=policy.proxy_url,
                timeout=httpx.Timeout(10.0, connect=3.0),
                follow_redirects=True,
            )
            return ProxyAwareHttpClient(
                direct_client=direct_cl,
                proxy_client=proxy_cl,
                policy=policy,
                owns_direct=self.http_client is None,
                owns_proxy=True,
            )

        if self.http_client is not None:
            return self.http_client
        return create_http_client(
            timeout=httpx.Timeout(10.0, connect=3.0),
            follow_redirects=True,
        )

    def _owns_http_client(self, client: Any) -> bool:
        """True only when _require_http_client allocated a standalone client that caller must close."""
        if client is self.http_client:
            return False
        if self.proxy_manager is not None and getattr(client, "_direct", None) is self.proxy_manager.direct_client:
            return False
        return True

    async def fetch_collections(self) -> list[MediaTitleDTO]:
        """Return titles and episodes for initial or periodic catalog sync."""
        return []

    async def search(self, query: str) -> list[MediaTitleDTO]:
        """Search provider catalog by query string."""
        return []

    async def get_title_details(self, external_id: str) -> MediaTitleDTO | None:
        """Fetch detailed metadata for a specific external title ID."""
        return None

    async def get_episodes(self, external_id: str, season: int) -> list[EpisodeDTO]:
        """Fetch episodes for a given external title ID and season number."""
        return []

    async def fetch_catalog(
        self,
        content_kind: str | None = None,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        *,
        page: int = 1,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        """Fetch up to 25 fresh catalog cards for the given content kind and page."""
        return []

    async def search_catalog(
        self,
        query: str,
        content_kind: str | None = None,
        *,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        """Search provider catalog live for cards matching query and optional kind."""
        return []

    @abstractmethod
    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        """Resolve an H.264 8-bit SDR + AAC 2.0 stream URL and fallback."""

    async def resolve_for_title(self, ctx: PlaybackContextDTO) -> ResolvedStreamDTO:
        """Extended resolution using full title/external_ids/source config context."""
        return await self.resolve_stream(
            external_episode_id=ctx.external_episode_id,
            max_height=ctx.max_height,
            preferred_voiceovers=ctx.preferred_voiceovers or None,
        )

    async def collect_variants(self, ctx: PlaybackContextDTO) -> list[Any]:
        """Collect all available HTTP/torrent StreamVariantDTO candidates for a title/episode."""
        return []

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Lightweight health/connectivity probe for the Curator Sources tab."""
        return {
            "ok": True,
            "provider_key": self.provider_key,
            "message": f"{self.display_name} готов к работе",
        }

    async def handle_http_auth_error(
        self,
        db: object,
        *,
        source_id: str,
        secret_name: str,
        status_code: int,
        detail: str = "",
    ) -> bool:
        """Mark source cookies EXPIRED and notify Beacon when upstream returns 401/403."""
        if status_code not in (401, 403):
            return False
        from app.core.beacon_bridge import beacon_bridge
        from app.core.time_utils import now_iso

        note = detail or f"Upstream returned HTTP {status_code} for {self.display_name}"
        beacon_bridge.cookies_expired(secret_name, note=note)
        if hasattr(db, "execute"):
            await db.execute(  # type: ignore[attr-defined]
                """
                UPDATE sources
                SET cookies_status = 'EXPIRED',
                    last_error = ?,
                    updated_at = ?
                WHERE source_id = ?
                """,
                (note, now_iso(), source_id),
            )
        return True
