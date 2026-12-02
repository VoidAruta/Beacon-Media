"""UnifiedStreamAggregator — parallel multi-source playback engine with Tier-1 RAM cache.

Architecture (ARM64-optimized, Snapdragon 730G / 1 GB RAM):
- Phase 0: Enrich missing external IDs (IMDb / TVDB / EN & Romaji titles) via `ensure_playback_ids()`
  and build a normalized `SearchQuerySet`.
- Phase 1: Parallel fan-out across all eligible enabled sources (`online_extractors`, `stremio_addon`,
  `jacred`, `torznab`, `torrent_rss`, plus legacy HTTP providers) bounded by `asyncio.Semaphore(4)`
  and a strict global deadline `asyncio.wait(..., timeout=6.5)` with explicit task cancellation.
  Strictly one pass per source (Stremio returns both HTTP and P2P torrent variants in a single request).
- Phase 2: Deduplicate & cap to 60 variants per episode (`EpisodeCandidatePool`), store ONLY in Tier-1
  RAM cache (`app.state.variant_pool_cache`, max_size=128, ttl_sec=900, no SQLite WAL writes), and
  construct real `available_audio` (`AudioGroupDTO`) + `quality_variants` matrices.
- Phase 3: Unified scoring (`score_variant()`) balancing user voiceover preference, resolution target,
  instant HTTP vs torrent transport, live seeders, web browser codec/container compatibility, and
  source priority.
- Lazy Activation: Materialize ONLY the single chosen variant (HDRezka secondary translator on demand
  or TorrServer activation with up to 4-candidate failover). Never force FFmpeg remux by default for
  MKV in `web_full`: return direct `/api/web/v1/torrents/stream` (Range/seek, 0 CPU) and expose
  `/api/web/v1/torrents/remux` in `remux_url`, switching primary URL only on `prefer_remux=True` or
  `prefer_remux_for_mkv=True`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from dataclasses import dataclass
from typing import Any, Literal, Mapping
from urllib.parse import urlparse

from app.core.cache import TTLLRUCache
from app.core.proxy_router import resolve_source_proxy_policy
from app.providers.audio_parser import (
    extract_resolution_height,
    extract_video_release_details,
    parse_audio_and_codecs,
    quality_label_for_height,
)
from app.providers.base import (
    BaseMediaProvider,
    PlaybackContextDTO,
    TitleExternalIdsDTO,
    is_tv_incompatible_release,
)
from app.providers.metadata_catalog import get_title_external_ids, upsert_title_external_ids
from app.services.metadata_enricher import SearchQuerySet, build_search_query_set, ensure_playback_ids
from app.services.stream_models import (
    AudioGroupDTO,
    EpisodeCandidatePool,
    PlaybackOptionsTreeDTO,
    PlaybackQualityNodeDTO,
    PlaybackVoiceoverNodeDTO,
    StreamVariantDTO,
    make_variant_id,
)
from app.services.torrserver import get_torrserver_config, resolve_torrent_with_torrserver

logger = logging.getLogger(__name__)

# Providers that are pure catalog/metadata indexers and never serve streams or torrents
METADATA_ONLY_CATALOG_PROVIDERS: frozenset[str] = frozenset(
    {
        "tmdb_catalog",
        "shikimori_catalog",
        "anilist_catalog",
        "tvmaze_catalog",
        "kinopoisk_catalog",
    }
)

TORRENT_PROVIDER_KEYS: frozenset[str] = frozenset({"jacred", "torznab", "torrent_rss"})

DEFAULT_MAX_VARIANTS_PER_POOL = 60
DEFAULT_FANOUT_TIMEOUT_SEC = 4.5
DEFAULT_EARLY_RETURN_GRACE_SEC = 0.7
ANIME_WAVE1_TIMEOUT_SEC = 2.0
MIN_LIVE_TORRENT_SEEDERS = 3
DEFAULT_FANOUT_CONCURRENCY = 8
DEFAULT_POOL_TTL_SEC = 900.0
MAX_TORRENT_FAILOVER_ATTEMPTS = 4

# Single-flight in-flight deduplication registry keyed by (title_id, episode_id, torrents_scope)
_IN_FLIGHT_POOLS: dict[str, asyncio.Task[Any]] = {}

HEAVY_MOVIE_BYTES = 15 * 1024 * 1024 * 1024  # 15 GiB
HEAVY_EPISODE_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB

HEVC_CODEC_TOKENS: frozenset[str] = frozenset(
    {"HEVC", "H265", "H.265", "X265", "AV1", "10BIT", "10-BIT", "HI10P", "DV", "DOVI", "DOLBY VISION", "DOLBY_VISION"}
)
_WEB_UNFRIENDLY_VIDEO_RE = re.compile(
    r"(?:^|[\s._\-\[\(\|/])(?:hevc|h\.?265|x265|10[- ]?bit|hi10p?|dolby[\s._-]?vision|dovi|dv)(?=$|[\s._\-\]\)\|/])",
    re.IGNORECASE,
)


def strategy_for_content_kind(content_kind: str | None) -> Literal["torrent_first", "hybrid", "direct_first"]:
    """Return the hybrid aggregation strategy for a content_kind."""
    ck = (content_kind or "MOVIE").strip().upper()
    if ck in ("ANIME", "DONGHUA"):
        return "direct_first"
    if ck == "DORAMA":
        return "hybrid"
    return "torrent_first"


def detect_web_compat_profile(variant: StreamVariantDTO) -> tuple[bool, bool, bool, str | None]:
    """Return (is_dv_p5, is_hi10p, is_hevc_or_hdr, warning_code) for a StreamVariantDTO."""
    probe = f"{variant.raw_title} {variant.quality_label}"
    details = extract_video_release_details(probe, video_codecs=variant.video_codecs)
    upper_codecs = {c.upper() for c in (variant.video_codecs or ())}
    hdr_set = {h.upper() for h in (variant.hdr_formats or ())} | {
        str(h).upper() for h in (details["hdr_formats"] or ())  # type: ignore[union-attr]
    }
    vcodec = (
        variant.video_codec
        if variant.video_codec and variant.video_codec != "UNKNOWN"
        else str(details["video_codec"])
    )
    bit_depth = max(int(variant.bit_depth or 8), int(details["bit_depth"]))  # type: ignore[arg-type]

    is_dv_p5 = bool(variant.is_dv_p5 or details["is_dv_p5"])
    is_hi10p = bool(
        variant.is_hi10p
        or details["is_hi10p"]
        or (vcodec == "H264" and bit_depth >= 10)
    )
    is_hevc_or_hdr = bool(
        is_dv_p5
        or is_hi10p
        or vcodec in ("HEVC", "AV1")
        or bit_depth >= 10
        or bool(hdr_set)
        or bool(upper_codecs & HEVC_CODEC_TOKENS)
        or bool(_WEB_UNFRIENDLY_VIDEO_RE.search(probe))
    )

    if is_dv_p5:
        warning: str | None = "dolby_vision_p5"
    elif is_hi10p:
        warning = "hi10p"
    elif is_hevc_or_hdr:
        warning = "hevc"
    else:
        warning = None
    return is_dv_p5, is_hi10p, is_hevc_or_hdr, warning

BROWSER_NATIVE_AUDIO_CODECS: frozenset[str] = frozenset({"aac", "mp3", "opus", "vorbis", "flac"})
BROWSER_INCOMPATIBLE_AUDIO_CODECS: frozenset[str] = frozenset(
    {"ac3", "eac3", "dts", "dca", "truehd", "mlp"}
)


def needs_browser_audio_remux(
    is_mkv: bool,
    audio_codecs: list[str] | tuple[str, ...] | None,
) -> bool:
    """Return True when an MKV file has browser-incompatible audio (AC3/EAC3/DTS/TrueHD) in web_full.

    If `audio_codecs` is empty (e.g., /ffp probe timed out), returns False to avoid unnecessary CPU load.
    If there are NO browser-native audio tracks (aac/mp3/opus/vorbis/flac) OR the primary/default track
    (index 0, which HTML5 <video> always selects) is AC3/EAC3/DTS/DCA/TrueHD/MLP, returns True.
    """
    if not is_mkv:
        return False
    codecs = [str(c).strip().lower() for c in (audio_codecs or ()) if str(c).strip()]
    if not codecs:
        return False
    if codecs[0] in BROWSER_INCOMPATIBLE_AUDIO_CODECS:
        return True
    has_native = any(c in BROWSER_NATIVE_AUDIO_CODECS for c in codecs)
    return not has_native


def pool_cache_key(title_id: str, episode_id: str) -> str:
    return f"pool:{title_id}:{episode_id}"


def format_size_label(size_bytes: int | None) -> str:
    """Format byte size into compact Russian human-readable label."""
    if not size_bytes or size_bytes <= 0:
        return ""
    gb = size_bytes / (1024**3)
    if gb >= 1.0:
        return f"{gb:.2f} ГБ" if gb < 10.0 else f"{gb:.1f} ГБ"
    mb = size_bytes / (1024**2)
    if mb >= 1.0:
        return f"{int(round(mb))} МБ"
    kb = max(1, int(round(size_bytes / 1024)))
    return f"{kb} КБ"


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _parse_json_list(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except Exception:
        pass
    return []


def _normalize_studio_token(raw: str | None) -> str:
    """Normalize a studio name or studio_key for fuzzy & exact matching."""
    txt = (raw or "").strip().casefold()
    if not txt:
        return ""
    return "".join(ch for ch in txt if ch.isalnum())


def _canonical_studio_key_for_pref(pref: str) -> str:
    """Resolve a user-supplied preference label (e.g. 'Кубик в Кубе') to its canonical studio_key."""
    cleaned = (pref or "").strip()
    if not cleaned:
        return ""
    parsed = parse_audio_and_codecs(cleaned, voices=[cleaned], default_studio=cleaned)
    return parsed.studio_key


def _source_supports_content(source_row: Mapping[str, Any], content_kind: str, content_type: str) -> bool:
    """Return True if a source row's content_kinds_json allows this title's kind/type."""
    kinds_raw = _parse_json_list(source_row.get("content_kinds_json"))
    if not kinds_raw:
        return True
    upper = {k.upper() for k in kinds_raw}
    if "ALL" in upper:
        return True
    ck = (content_kind or content_type or "MOVIE").strip().upper()
    ct = (content_type or "MOVIE").strip().upper()
    if ck in upper or ct in upper:
        return True
    if ck in ("ANIME", "DONGHUA") and ("ANIME" in upper or "DONGHUA" in upper):
        return True
    if ck == "DORAMA" and ("DORAMA" in upper or "SERIES" in upper):
        return True
    return False


def is_variant_tv_compatible(variant: StreamVariantDTO, max_height: int) -> bool:
    """Check whether a variant can play safely on AVC-only TV hardware (e.g. Hisense VIDAA)."""
    if variant.resolution_height and variant.resolution_height > max_height:
        return False
    upper_codecs = {c.upper() for c in (variant.video_codecs or ())}
    if upper_codecs & HEVC_CODEC_TOKENS:
        return False
    probe = f"{variant.raw_title} {variant.quality_label} {variant.stream_url or ''}"
    if is_tv_incompatible_release(probe, max_height=max_height):
        return False
    return True


def score_variant(
    variant: StreamVariantDTO,
    *,
    preferred_voiceovers: list[str] | None = None,
    requested_studio_key: str | None = None,
    requested_audio_type: str | None = None,
    target_height: int = 1080,
    ui_mode: str = "web_full",
    content_type: str = "MOVIE",
    content_kind: str = "MOVIE",
    prefer_anime_original_no_subs: bool = False,
    source_priorities: Mapping[str, int] | None = None,
    preferred_transport: str | None = None,
    preferred_source_id: str | None = None,
    preferred_info_hash: str | None = None,
) -> float:
    """Compute content-aware Hybrid Torrent-First ranking score for a StreamVariantDTO.

    Strategies by content_kind:
    - MOVIE / SERIES (`torrent_first`): live torrents (seeders >= 3) outrank HTTP balancers;
      weak (1-2 seeders) or dead (0 seeders) torrents stay below healthy HTTP.
    - DORAMA (`hybrid`): true parity between torrents and HTTP balancers — voiceover/FSG and
      resolution decide the winner.
    - ANIME / DONGHUA (`direct_first`): instant HTTP outranks torrents on equal studio/height,
      while desired voiceover/ORIGINAL only on torrent still wins.

    Web client (`web_full`) codec penalties (soft penalties — variants remain selectable in tree):
    - DV Profile 5 (purple/green tint risk): -110
    - Hi10P (10-bit H.264, unplayable in browsers): -95
    - HEVC / AV1 / HDR10 / 10-bit: -60
    - Heavy MKV (>15 GiB movie / >4 GiB episode): -25
    """
    score = 0.0

    ck = (content_kind or content_type or "MOVIE").strip().upper()
    ct = (content_type or "MOVIE").strip().upper()
    strategy = strategy_for_content_kind(ck)
    v_studio_key = (variant.studio_key or "").strip().casefold()
    v_studio_norm = _normalize_studio_token(variant.studio_name)
    v_audio_type = (variant.audio_type or "DUB").strip().upper()
    v_lang = (variant.language or "ru").strip().casefold()

    # 1. Voiceover / Audio match (+500 exact studio, +300 language + audio_type)
    audio_matched_exact = False
    audio_matched_lang_type = False

    req_sk = (requested_studio_key or "").strip().casefold()
    req_at = (requested_audio_type or "").strip().upper() or None

    if req_sk:
        req_sk_norm = _normalize_studio_token(req_sk)
        if v_studio_key == req_sk or (req_sk_norm and v_studio_norm == req_sk_norm):
            score += 1100.0
            audio_matched_exact = True
            if req_at and v_audio_type == req_at:
                score += 20.0
        elif req_at and v_audio_type == req_at:
            score += 300.0
            audio_matched_lang_type = True
    else:
        prefs = [p.strip() for p in (preferred_voiceovers or []) if p and p.strip()]
        for idx, pref in enumerate(prefs):
            pref_low = pref.casefold()
            pref_norm = _normalize_studio_token(pref)
            pref_canon = _canonical_studio_key_for_pref(pref).casefold()
            exact_bonus = 1000.0 if idx == 0 else (450.0 - min(idx * 10.0, 60.0))
            if pref_low in ("original", "оригинал", "raw", "ja", "japanese"):
                if v_audio_type == "ORIGINAL":
                    score += exact_bonus
                    audio_matched_exact = True
                    break
                continue
            if (
                v_studio_key == pref_low
                or (pref_canon and v_studio_key == pref_canon)
                or (pref_norm and v_studio_norm and (pref_norm == v_studio_norm or pref_norm in v_studio_norm))
            ):
                score += exact_bonus
                audio_matched_exact = True
                break

        if not audio_matched_exact and prefer_anime_original_no_subs and ck in ("ANIME", "DONGHUA"):
            if v_audio_type == "ORIGINAL" and v_lang in ("ja", "zh", "ko"):
                score += 500.0
                audio_matched_exact = True

        if not audio_matched_exact and req_at:
            if v_audio_type == req_at:
                if req_at in ("DUB", "SUB") and v_lang == "ru":
                    score += 300.0
                    audio_matched_lang_type = True
                elif req_at == "ORIGINAL":
                    score += 300.0
                    audio_matched_lang_type = True
                else:
                    score += 240.0
                    audio_matched_lang_type = True

        if not audio_matched_exact and not audio_matched_lang_type:
            if prefer_anime_original_no_subs and ck in ("ANIME", "DONGHUA"):
                if v_audio_type == "ORIGINAL":
                    score += 300.0
            elif v_lang == "ru" and v_audio_type == "DUB":
                score += 300.0
            elif v_lang == "ru" and v_audio_type == "SUB":
                score += 180.0

    # 1b. Sticky per-title preferences (migration 011: profile_title_prefs)
    seeders = max(0, int(variant.seeders or 0))
    if preferred_info_hash and variant.transport == "torrent" and variant.info_hash:
        if variant.info_hash.strip().lower() == preferred_info_hash.strip().lower() and seeders > 0:
            score += 180.0
    if preferred_transport and variant.transport == preferred_transport.strip().lower():
        if variant.transport == "http" or seeders > 0:
            score += 140.0
    if preferred_source_id and variant.source_id == preferred_source_id.strip():
        score += 60.0

    # 2. Target resolution (+220 exact target, +180 720p, -120 480p)
    h = int(variant.resolution_height or 0)
    tgt = max(480, int(target_height or 1080))
    if h == tgt:
        score += 220.0
    elif h == 720:
        score += 180.0
    elif 0 < h <= 480:
        score -= 120.0
    elif h == 1080 and tgt > 1080:
        score += 190.0
    elif h > tgt:
        score += 110.0
    elif 480 < h < 720:
        score += 40.0
    elif 720 < h < tgt:
        score += 195.0

    # 3. Content-dependent Transport & Torrent Seeder scoring
    if strategy == "torrent_first":
        if variant.transport == "torrent":
            if seeders == 0:
                score -= 300.0
            elif seeders < MIN_LIVE_TORRENT_SEEDERS:
                score += 20.0 + min(25.0, math.log2(seeders + 1) * 14.0)
            else:
                score += 120.0 + min(85.0, math.log2(seeders + 1) * 16.0)
        else:
            score += 75.0
            if variant.lazy_resolve and not variant.stream_url:
                score -= 5.0
    elif strategy == "hybrid":
        # DORAMA: parity between live torrents (seeders >= 3) and direct HTTP balancers
        if variant.transport == "torrent":
            if seeders == 0:
                score -= 300.0
            elif seeders < MIN_LIVE_TORRENT_SEEDERS:
                score += 20.0 + min(20.0, math.log2(seeders + 1) * 12.0)
            else:
                score += 95.0 + min(45.0, math.log2(seeders + 1) * 9.0)
        else:
            score += 95.0
            if variant.lazy_resolve and not variant.stream_url:
                score -= 5.0
    else:
        # ANIME / DONGHUA: Direct-First
        if variant.transport == "http":
            score += 140.0
            if variant.lazy_resolve and not variant.stream_url:
                score -= 5.0
        else:
            if seeders == 0:
                score -= 300.0
            elif seeders < MIN_LIVE_TORRENT_SEEDERS:
                score += 10.0
            else:
                score += 30.0 + min(70.0, math.log2(seeders + 1) * 14.0)

    # 4. Release source quality bonus / CAM penalty
    src_type = (variant.source_type or "UNKNOWN").strip().upper()
    if src_type == "UNKNOWN" and variant.raw_title:
        src_type = str(extract_video_release_details(variant.raw_title, video_codecs=variant.video_codecs)["source_type"])
    if src_type == "CAM":
        score -= 150.0
    elif src_type in ("WEB-DL", "BLURAY"):
        score += 12.0
    elif src_type in ("BDRIP", "WEBRIP"):
        score += 5.0

    # 5. Browser compatibility in web_full (soft penalties only; HEVC/HDR/DV stay in tree)
    if ui_mode == "web_full":
        container = (variant.container or "unknown").strip().lower()
        if container in ("hls", "mp4"):
            score += 30.0
        size_b = int(variant.size_bytes or 0)
        size_limit = HEAVY_MOVIE_BYTES if ct == "MOVIE" else HEAVY_EPISODE_BYTES
        is_heavy = size_b > size_limit
        is_dv_p5, is_hi10p, is_hevc_or_hdr, _warn = detect_web_compat_profile(variant)
        if is_dv_p5:
            score -= 110.0
        elif is_hi10p:
            score -= 95.0
        elif is_hevc_or_hdr:
            score -= 60.0
        if is_heavy and container in ("mkv", "unknown", "avi"):
            score -= 25.0
        elif src_type == "REMUX" and not is_heavy:
            score += 8.0
    elif src_type == "REMUX":
        score += 12.0

    # 6. Source stream_priority bonus: max(0, 40 - stream_priority // 10)
    prio = 100
    if source_priorities is not None:
        prio = int(source_priorities.get(variant.source_id, 100))
    score += max(0.0, 40.0 - (prio // 10))

    return round(score, 2)


def deduplicate_and_cap_variants(
    variants: list[StreamVariantDTO],
    *,
    max_variants: int = DEFAULT_MAX_VARIANTS_PER_POOL,
    strategy: str = "torrent_first",
) -> list[StreamVariantDTO]:
    """Deduplicate variants by identity/hash/URL and keep up to `max_variants` best entries."""
    by_key: dict[str, StreamVariantDTO] = {}

    def _dedup_key(v: StreamVariantDTO) -> str:
        if v.transport == "torrent":
            if v.info_hash:
                return f"tor:{v.info_hash.strip().lower()}:{v.file_idx if v.file_idx is not None else -1}"
            if v.magnet_or_link:
                return f"torlink:{v.magnet_or_link.strip()}:{v.file_idx if v.file_idx is not None else -1}"
            return f"vid:{v.variant_id}"
        if v.stream_url:
            return f"http:{v.stream_url.strip()}"
        if v.lazy_resolve:
            tr_id = str(
                v.lazy_resolve.get("translator_id")
                or v.lazy_resolve.get("translator_name")
                or v.studio_key
            ).strip()
            return f"lazy:{v.source_id}:{v.studio_key}:{tr_id}"
        return f"vid:{v.variant_id}"

    def _is_better(cand: StreamVariantDTO, existing: StreamVariantDTO) -> bool:
        cand_ready = bool(cand.stream_url) or cand.transport == "torrent"
        ex_ready = bool(existing.stream_url) or existing.transport == "torrent"
        if cand_ready != ex_ready:
            return cand_ready
        if cand.score != existing.score:
            return cand.score > existing.score
        if cand.seeders != existing.seeders:
            return cand.seeders > existing.seeders
        return cand.resolution_height > existing.resolution_height

    for v in variants:
        k = _dedup_key(v)
        prev = by_key.get(k)
        if prev is None or _is_better(v, prev):
            by_key[k] = v

    def _sort_key(v: StreamVariantDTO) -> tuple[float, int, int, int]:
        if strategy == "torrent_first":
            transport_tie = 1 if (v.transport == "torrent" and v.seeders >= MIN_LIVE_TORRENT_SEEDERS) else 0
        else:
            transport_tie = 1 if v.transport == "http" else 0
        return (v.score, transport_tie, v.resolution_height, v.seeders)

    deduped = list(by_key.values())
    deduped.sort(key=_sort_key, reverse=True)

    limit = max(1, int(max_variants))
    if len(deduped) <= limit:
        return deduped

    # Preserve transport diversity so neither HTTP backup streams nor live torrents are evicted
    # when one side returns >60 raw releases.
    http_items = [v for v in deduped if v.transport == "http"]
    tor_items = [v for v in deduped if v.transport == "torrent"]
    if http_items and tor_items and limit >= 2:
        reserve_each = min(12, max(1, limit // 4))
        kept: list[StreamVariantDTO] = []
        seen_ids: set[str] = set()
        for bucket in (http_items[:reserve_each], tor_items[:reserve_each]):
            for v in bucket:
                if v.variant_id not in seen_ids and len(kept) < limit:
                    seen_ids.add(v.variant_id)
                    kept.append(v)
        for v in deduped:
            if len(kept) >= limit:
                break
            if v.variant_id not in seen_ids:
                seen_ids.add(v.variant_id)
                kept.append(v)
        kept.sort(key=_sort_key, reverse=True)
        return kept

    return deduped[:limit]


def _audio_group_label(studio_name: str, audio_type: str, language: str) -> str:
    base = (studio_name or "").strip() or "Русская озвучка"
    low = base.casefold()
    at = (audio_type or "DUB").upper()
    if at == "SUB" and "суб" not in low and "sub" not in low:
        return f"{base} (Субтитры)"
    if at == "ORIGINAL" and "ориг" not in low and "orig" not in low and "raw" not in low:
        lang_tag = {"ja": "Японский", "en": "English", "ko": "Корейский", "zh": "Китайский"}.get(
            (language or "").lower(), "Оригинал"
        )
        return f"{base} ({lang_tag})"
    return base


def build_audio_groups(variants: list[StreamVariantDTO]) -> list[AudioGroupDTO]:
    """Build grouped unique `available_audio` tracks from all HTTP + torrent variants."""
    buckets: dict[str, list[StreamVariantDTO]] = {}
    for v in variants:
        buckets.setdefault(v.audio_id, []).append(v)

    groups: list[AudioGroupDTO] = []
    for audio_id, items in buckets.items():
        items_sorted = sorted(
            items,
            key=lambda x: (x.score, x.resolution_height, x.seeders),
            reverse=True,
        )
        best = items_sorted[0]
        transports_seen: list[str] = []
        for tr in ("http", "torrent"):
            if any(x.transport == tr for x in items_sorted):
                transports_seen.append(tr)
        qualities_seen = sorted(
            {int(x.resolution_height) for x in items_sorted if int(x.resolution_height or 0) > 0},
            reverse=True,
        )
        groups.append(
            AudioGroupDTO(
                audio_id=audio_id,
                studio_key=best.studio_key,
                studio_name=best.studio_name,
                audio_type=best.audio_type,
                language=best.language,
                label=_audio_group_label(best.studio_name, best.audio_type, best.language),
                transports=tuple(transports_seen),
                qualities=tuple(qualities_seen),
                best_variant_id=best.variant_id,
                best_score=best.score,
            )
        )

    groups.sort(key=lambda g: (g.best_score, max(g.qualities, default=0)), reverse=True)
    return groups


def serialize_audio_groups(groups: list[AudioGroupDTO]) -> list[dict[str, Any]]:
    """Serialize AudioGroupDTO list into API response dicts (backward-compatible with studio/label/type/lang)."""
    out: list[dict[str, Any]] = []
    for g in groups:
        d = g.to_dict()
        # Keep backward-compatible legacy keys expected by older clients (studio, type, lang)
        d["studio"] = g.studio_name
        d["type"] = g.audio_type
        d["lang"] = g.language
        out.append(d)
    return out


def build_quality_variants_matrix(
    variants: list[StreamVariantDTO],
    *,
    active_variant_id: str | None = None,
    season: int | None = None,
    episode: int | None = None,
) -> list[dict[str, Any]]:
    """Serialize variants into the extended `quality_variants` list for the player UI."""
    sorted_vars = sorted(
        variants,
        key=lambda v: (
            1 if active_variant_id and v.variant_id == active_variant_id else 0,
            v.score,
            v.resolution_height,
            v.seeders,
        ),
        reverse=True,
    )
    out: list[dict[str, Any]] = []
    for v in sorted_vars:
        height = int(v.resolution_height or 0)
        q_label = v.quality_label or quality_label_for_height(height)
        size_label = format_size_label(v.size_bytes)
        parts = [q_label]
        if v.studio_name:
            parts.append(v.studio_name)
        if v.transport == "torrent":
            tor_meta = f"Торрент · {v.seeders} сид."
            if size_label:
                tor_meta = f"{tor_meta} · {size_label}"
            parts.append(tor_meta)
        else:
            parts.append(v.source_name or "HTTP")
        item: dict[str, Any] = {
            "variant_id": v.variant_id,
            "audio_id": v.audio_id,
            "label": " · ".join(parts),
            "quality": q_label,
            "height": height,
            "resolution_height": height,
            "studio_key": v.studio_key,
            "studio_name": v.studio_name,
            "audio_type": v.audio_type,
            "audio_mode": v.audio_mode,
            "language": v.language,
            "transport": v.transport,
            "seeders": v.seeders,
            "size_bytes": v.size_bytes,
            "size_label": size_label,
            "source_type": v.source_type,
            "video_codec": v.video_codec,
            "bit_depth": v.bit_depth,
            "hdr_formats": list(v.hdr_formats),
            "video_codecs": list(v.video_codecs),
            "is_hi10p": v.is_hi10p,
            "is_dv_p5": v.is_dv_p5,
            "tracker": v.tracker,
            "container": v.container,
            "source_id": v.source_id,
            "source_name": v.source_name,
            "provider_key": v.provider_key,
            "info_hash": v.info_hash,
            "file_idx": v.file_idx,
            "score": v.score,
            "is_active": bool(active_variant_id and v.variant_id == active_variant_id),
            "is_lazy": bool(v.lazy_resolve and not v.stream_url),
        }
        if v.stream_url:
            item["url"] = v.stream_url
        if season is not None:
            item["season"] = season
        if episode is not None:
            item["episode"] = episode
        out.append(item)
    return out


def build_playback_options_tree(
    variants: list[StreamVariantDTO],
    *,
    active_variant: StreamVariantDTO,
    strategy: Literal["torrent_first", "hybrid", "direct_first"],
    torrents_enabled: bool,
    torrents_searched: bool,
    source_stats: dict[str, dict[str, Any]],
    ui_mode: str = "web_full",
) -> dict[str, Any]:
    """Build hierarchical PlaybackOptionsTree (Voiceover -> Quality -> Releases) for player UI."""
    voiceover_buckets: dict[str, list[StreamVariantDTO]] = {}
    for v in variants:
        voiceover_buckets.setdefault(v.audio_id, []).append(v)

    # Transport summary
    tor_variants = [v for v in variants if v.transport == "torrent"]
    http_variants = [v for v in variants if v.transport == "http"]
    tor_sorted = sorted(tor_variants, key=lambda x: (x.score, x.seeders, x.resolution_height), reverse=True)
    http_sorted = sorted(http_variants, key=lambda x: (x.score, x.resolution_height), reverse=True)
    transports_summary: dict[str, dict[str, Any]] = {
        "torrent": {
            "count": len(tor_variants),
            "best_variant_id": tor_sorted[0].variant_id if tor_sorted else None,
            "max_height": max((int(v.resolution_height or 0) for v in tor_variants), default=0),
            "max_seeders": max((int(v.seeders or 0) for v in tor_variants), default=0),
        },
        "http": {
            "count": len(http_variants),
            "best_variant_id": http_sorted[0].variant_id if http_sorted else None,
            "max_height": max((int(v.resolution_height or 0) for v in http_variants), default=0),
        },
    }

    voiceover_nodes: list[PlaybackVoiceoverNodeDTO] = []
    for audio_id, items in voiceover_buckets.items():
        items_sorted = sorted(
            items,
            key=lambda x: (
                1 if x.variant_id == active_variant.variant_id else 0,
                x.score,
                x.resolution_height,
                x.seeders,
            ),
            reverse=True,
        )
        best = items_sorted[0]
        transports_seen = tuple(
            tr for tr in ("torrent", "http") if any(x.transport == tr for x in items_sorted)
        )
        max_h = max((int(x.resolution_height or 0) for x in items_sorted), default=0)

        # Group inside voiceover by resolution_height descending
        by_height: dict[int, list[StreamVariantDTO]] = {}
        for x in items_sorted:
            by_height.setdefault(int(x.resolution_height or 720), []).append(x)

        quality_nodes: list[PlaybackQualityNodeDTO] = []
        for h_val in sorted(by_height.keys(), reverse=True):
            rels = sorted(
                by_height[h_val],
                key=lambda x: (
                    1 if x.variant_id == active_variant.variant_id else 0,
                    x.score,
                    x.seeders,
                ),
                reverse=True,
            )
            rel_dicts: list[dict[str, Any]] = []
            for r in rels:
                is_dv_p5, is_hi10p, _is_hevc, warn_code = detect_web_compat_profile(r)
                q_lbl = r.quality_label or quality_label_for_height(int(r.resolution_height or h_val))
                details = extract_video_release_details(
                    f"{r.raw_title} {q_lbl}",
                    video_codecs=r.video_codecs,
                )
                eff_src_type = r.source_type if r.source_type != "UNKNOWN" else str(details["source_type"])
                eff_vcodec = r.video_codec if r.video_codec != "UNKNOWN" else str(details["video_codec"])
                eff_hdr = list(r.hdr_formats) if r.hdr_formats else list(details["hdr_formats"])  # type: ignore[arg-type]
                eff_bit = max(int(r.bit_depth or 8), int(details["bit_depth"]))  # type: ignore[arg-type]
                rel_dicts.append(
                    {
                        "variant_id": r.variant_id,
                        "transport": r.transport,
                        "source_id": r.source_id,
                        "source_name": r.source_name,
                        "provider_key": r.provider_key,
                        "tracker": r.tracker or (r.source_name if r.transport == "torrent" else ""),
                        "quality": q_lbl,
                        "resolution_height": int(r.resolution_height or h_val),
                        "source_type": eff_src_type,
                        "video_codec": eff_vcodec,
                        "bit_depth": eff_bit,
                        "hdr_formats": eff_hdr,
                        "hdr": eff_hdr,
                        "video_codecs": list(r.video_codecs),
                        "audio_mode": r.audio_mode,
                        "is_hi10p": is_hi10p,
                        "is_dv_p5": is_dv_p5,
                        "browser_compatible": not is_dv_p5 and not is_hi10p and not _is_hevc,
                        "needs_audio_remux": bool(r.transport == "torrent" and str(r.container or "").lower() == "mkv"),
                        "web_compat_warning": warn_code if ui_mode == "web_full" else None,
                        "container": r.container,
                        "seeders": int(r.seeders or 0),
                        "size_bytes": int(r.size_bytes or 0),
                        "size_label": format_size_label(r.size_bytes),
                        "info_hash": r.info_hash,
                        "file_idx": r.file_idx,
                        "raw_title": r.raw_title,
                        "is_active": r.variant_id == active_variant.variant_id,
                        "is_lazy": bool(r.lazy_resolve and not r.stream_url),
                        "score": round(r.score, 2),
                    }
                )
            quality_nodes.append(
                PlaybackQualityNodeDTO(
                    height=h_val,
                    quality_label=quality_label_for_height(h_val),
                    is_selected=(
                        audio_id == active_variant.audio_id
                        and int(active_variant.resolution_height or 0) == h_val
                    ),
                    best_variant_id=rels[0].variant_id,
                    releases=rel_dicts,
                )
            )

        voiceover_nodes.append(
            PlaybackVoiceoverNodeDTO(
                audio_id=audio_id,
                studio_key=best.studio_key,
                studio_name=best.studio_name,
                audio_label=_audio_group_label(best.studio_name, best.audio_type, best.language),
                audio_type=best.audio_type,
                audio_mode=best.audio_mode,
                language=best.language,
                is_selected=(audio_id == active_variant.audio_id),
                best_variant_id=best.variant_id,
                best_score=max(x.score for x in items_sorted),
                transports=transports_seen,
                max_height=max_h,
                qualities=quality_nodes,
            )
        )

    voiceover_nodes.sort(
        key=lambda vn: (vn.best_score, vn.max_height),
        reverse=True,
    )

    tree = PlaybackOptionsTreeDTO(
        strategy=strategy,
        torrents_enabled=torrents_enabled,
        torrents_searched=torrents_searched,
        can_search_torrents=bool(strategy == "direct_first" and torrents_enabled and not torrents_searched),
        selected_variant_id=active_variant.variant_id,
        selected_audio_id=active_variant.audio_id,
        selected_studio_key=active_variant.studio_key,
        selected_transport=active_variant.transport,
        selected_resolution=int(active_variant.resolution_height or 0),
        total_variants=len(variants),
        transports_summary=transports_summary,
        voiceovers=voiceover_nodes,
        source_stats=dict(source_stats),
    )
    return tree.to_dict()


@dataclass(slots=True)
class AggregatedPlaybackResult:
    """Output of UnifiedStreamAggregator.resolve()."""

    selected_variant: StreamVariantDTO
    stream_url: str
    fallback_url: str | None
    remux_url: str | None
    stream_format: str
    resolution_height: int
    headers: dict[str, str]
    use_proxy: bool
    needs_codec_filter: bool
    subtitles: list[dict[str, str]]
    intro_start_sec: int | None
    intro_end_sec: int | None
    credits_start_sec: int | None
    duration_sec: int
    available_audio: list[dict[str, Any]]
    quality_variants: list[dict[str, Any]]
    torrent_meta: dict[str, Any] | None
    source_stats: dict[str, dict[str, Any]]
    from_cache: bool
    provider_label: str
    playback_options: dict[str, Any] | None = None


class UnifiedStreamAggregator:
    """Orchestrates Phase 0 -> Phase 1 -> Phase 2 -> Phase 3 -> Lazy Activation."""

    @staticmethod
    def _build_legacy_http_variant(
        *,
        res: Any,
        source_id: str,
        source_name: str,
        provider_key: str,
        preferred_voiceovers: list[str],
    ) -> list[StreamVariantDTO]:
        """Adapt a legacy ResolvedStreamDTO (from custom_http/playlist/seed_demo/lampac) into StreamVariantDTOs."""
        out: list[StreamVariantDTO] = []
        raw_url = str(getattr(res, "upstream_url", "") or getattr(res, "stream_url", "") or "").strip()
        if not raw_url:
            return out
        res_studio = str(getattr(res, "studio_name", "") or "").strip()
        studio_raw = res_studio or source_name or "Русская озвучка"
        parsed = parse_audio_and_codecs(
            f"{studio_raw} {getattr(res, 'audio_label', '') or ''}",
            voices=[studio_raw],
            preferred=preferred_voiceovers,
            default_studio=studio_raw,
        )
        display_studio = (
            res_studio
            if res_studio and res_studio.casefold() not in ("русская озвучка", "unknown")
            else parsed.studio_name
        )
        fmt = str(getattr(res, "format", "HLS") or "HLS").upper()
        container = "mp4" if fmt == "MP4" or ".mp4" in raw_url.lower().split("?")[0] else "hls"
        height = int(getattr(res, "resolution_height", 720) or 720)
        headers = dict(getattr(res, "http_headers", None) or {})
        subtitles = list(getattr(res, "subtitles", None) or [])
        ext_updates = dict(getattr(res, "external_id_updates", None) or {})
        resolved_audio_type = str(getattr(res, "audio_type", None) or parsed.audio_type)
        if resolved_audio_type not in ("DUB", "SUB", "ORIGINAL"):
            resolved_audio_type = parsed.audio_type
        out.append(
            StreamVariantDTO(
                variant_id=make_variant_id("http", source_id, f"{raw_url}:{height}"),
                transport="http",
                source_id=source_id,
                source_name=source_name,
                provider_key=provider_key,
                studio_key=parsed.studio_key,
                studio_name=display_studio,
                audio_type=resolved_audio_type,  # type: ignore[arg-type]
                language=parsed.language,
                resolution_height=height,
                quality_label=quality_label_for_height(height),
                video_codecs=parsed.video_codecs,
                container=container,
                stream_url=raw_url,
                headers=headers,
                raw_title=f"{source_name} {studio_raw} {height}p",
                subtitles=subtitles,
                intro_start_sec=getattr(res, "intro_start_sec", None),
                intro_end_sec=getattr(res, "intro_end_sec", None),
                credits_start_sec=getattr(res, "credits_start_sec", None),
                external_id_updates=ext_updates,
                use_proxy=bool(getattr(res, "use_proxy", False)),
                needs_codec_filter=bool(getattr(res, "needs_codec_filter", False)),
            )
        )
        # Also include fallback_upstream_url if distinct
        fb_url = str(getattr(res, "fallback_upstream_url", "") or "").strip()
        if fb_url and fb_url != raw_url:
            fb_h = extract_resolution_height(fb_url, default=min(720, height))
            out.append(
                StreamVariantDTO(
                    variant_id=make_variant_id("http", source_id, f"{fb_url}:{fb_h}"),
                    transport="http",
                    source_id=source_id,
                    source_name=source_name,
                    provider_key=provider_key,
                    studio_key=parsed.studio_key,
                    studio_name=parsed.studio_name,
                    audio_type=resolved_audio_type,  # type: ignore[arg-type]
                    language=parsed.language,
                    resolution_height=fb_h,
                    quality_label=quality_label_for_height(fb_h),
                    video_codecs=parsed.video_codecs,
                    container="mp4" if ".mp4" in fb_url.lower().split("?")[0] else "hls",
                    stream_url=fb_url,
                    headers=headers,
                    raw_title=f"{source_name} {studio_raw} {fb_h}p",
                    subtitles=subtitles,
                    use_proxy=bool(getattr(res, "use_proxy", False)),
                    needs_codec_filter=bool(getattr(res, "needs_codec_filter", False)),
                )
            )
        return out

    @staticmethod
    def _wave1_satisfies_preferences(
        variants: list[StreamVariantDTO],
        *,
        preferred_voiceovers: list[str],
        requested_studio_key: str | None = None,
        requested_audio_type: str | None = None,
        prefer_anime_original_no_subs: bool = False,
    ) -> bool:
        """Return True if Wave 1 (direct HTTP) found a satisfactory stream for ANIME/DONGHUA."""
        if not variants:
            return False
        if requested_studio_key:
            sk_low = requested_studio_key.strip().casefold()
            sk_norm = _normalize_studio_token(requested_studio_key)
            if not any(
                v.studio_key.casefold() == sk_low
                or (sk_norm and _normalize_studio_token(v.studio_name) == sk_norm)
                for v in variants
            ):
                return False
        if requested_audio_type:
            req_at = requested_audio_type.strip().upper()
            if not any(v.audio_type == req_at for v in variants):
                return False
        if prefer_anime_original_no_subs:
            return any(v.audio_type == "ORIGINAL" for v in variants)
        if preferred_voiceovers:
            top_pref = str(preferred_voiceovers[0] or "").strip()
            top_norm = _normalize_studio_token(top_pref)
            top_canon = _normalize_studio_token(_canonical_studio_key_for_pref(top_pref)) if top_pref else ""
            top_tokens = [t for t in (top_norm, top_canon) if t]
            if top_tokens:
                for v in variants:
                    vn = _normalize_studio_token(v.studio_name)
                    vk = _normalize_studio_token(v.studio_key)
                    for pn in top_tokens:
                        if pn == vn or pn == vk or (len(pn) >= 4 and (pn in vn or vn in pn)):
                            return True
                return False
        return True

    @classmethod
    def _has_good_early_return_candidate(
        cls,
        variants: list[StreamVariantDTO],
        *,
        strategy: Literal["torrent_first", "hybrid", "direct_first"],
        max_height: int,
        wave_has_http: bool,
        wave_has_torrent: bool,
        preferred_voiceovers: list[str],
        requested_studio_key: str | None = None,
        requested_audio_type: str | None = None,
        prefer_anime_original_no_subs: bool = False,
    ) -> bool:
        """Return True when collected variants justify starting the early-return grace countdown."""
        if not variants:
            return False
        min_good_h = min(720, max(360, int(max_height or 720)))
        has_live_torrent = any(
            v.transport == "torrent"
            and int(v.seeders or 0) >= MIN_LIVE_TORRENT_SEEDERS
            and int(v.resolution_height or 0) >= min_good_h
            for v in variants
        )
        has_good_http = any(
            v.transport == "http" and int(v.resolution_height or 0) >= min_good_h
            for v in variants
        )

        if strategy == "torrent_first":
            if wave_has_torrent:
                return has_live_torrent
            return has_good_http
        if strategy == "hybrid":
            if wave_has_torrent and wave_has_http:
                return has_live_torrent and has_good_http
            if wave_has_torrent:
                return has_live_torrent
            return has_good_http
        # direct_first (Wave 1 HTTP or Wave 2 torrent fallback)
        if wave_has_torrent and not wave_has_http:
            return has_live_torrent
        return has_good_http and cls._wave1_satisfies_preferences(
            variants,
            preferred_voiceovers=preferred_voiceovers,
            requested_studio_key=requested_studio_key,
            requested_audio_type=requested_audio_type,
            prefer_anime_original_no_subs=prefer_anime_original_no_subs,
        )

    @classmethod
    async def _execute_fanout_wave(
        cls,
        sources: list[dict[str, Any]],
        *,
        query_fn: Any,
        source_stats: dict[str, dict[str, Any]],
        wave_timeout_sec: float,
        early_return_grace_sec: float,
        strategy: Literal["torrent_first", "hybrid", "direct_first"],
        max_height: int,
        wave_has_http: bool,
        wave_has_torrent: bool,
        preferred_voiceovers: list[str],
        requested_studio_key: str | None = None,
        requested_audio_type: str | None = None,
        prefer_anime_original_no_subs: bool = False,
    ) -> list[StreamVariantDTO]:
        """Run one fan-out wave with global deadline + safe early-return grace window."""
        if not sources:
            return []

        wave_started = time.monotonic()
        global_deadline = wave_started + max(0.05, float(wave_timeout_sec))
        grace_deadline: float | None = None
        collected: list[StreamVariantDTO] = []

        tasks: dict[asyncio.Task[tuple[str, list[StreamVariantDTO]]], dict[str, Any]] = {
            asyncio.create_task(query_fn(sdict), name=f"fanout-{sdict['source_id']}"): sdict
            for sdict in sources
        }
        pending: set[asyncio.Task[tuple[str, list[StreamVariantDTO]]]] = set(tasks.keys())

        try:
            while pending:
                now_m = time.monotonic()
                effective_deadline = (
                    min(global_deadline, grace_deadline)
                    if grace_deadline is not None
                    else global_deadline
                )
                remaining = effective_deadline - now_m
                if remaining <= 0.0:
                    break

                done, pending = await asyncio.wait(
                    pending,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    break

                for dtask in done:
                    try:
                        _sid, items = dtask.result()
                        collected.extend(items)
                    except Exception as exc:
                        logger.debug("Fan-out task exception: %s", exc)

                if (
                    pending
                    and grace_deadline is None
                    and early_return_grace_sec > 0.0
                    and cls._has_good_early_return_candidate(
                        collected,
                        strategy=strategy,
                        max_height=max_height,
                        wave_has_http=wave_has_http,
                        wave_has_torrent=wave_has_torrent,
                        preferred_voiceovers=preferred_voiceovers,
                        requested_studio_key=requested_studio_key,
                        requested_audio_type=requested_audio_type,
                        prefer_anime_original_no_subs=prefer_anime_original_no_subs,
                    )
                ):
                    grace_deadline = min(
                        global_deadline,
                        time.monotonic() + float(early_return_grace_sec),
                    )
        finally:
            if pending:
                elapsed_ms = int(round((time.monotonic() - wave_started) * 1000))
                for ptask in pending:
                    sdict = tasks[ptask]
                    sid = str(sdict["source_id"])
                    if sid not in source_stats:
                        source_stats[sid] = {
                            "source_id": sid,
                            "source_name": str(sdict.get("name") or sid),
                            "provider_key": str(sdict.get("provider_key") or ""),
                            "status": "timeout",
                            "count": 0,
                            "latency_ms": elapsed_ms,
                        }
                    ptask.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

        return collected

    @classmethod
    async def collect_pool(
        cls,
        db: Any,
        registry: Any,
        *,
        title_row: Mapping[str, Any],
        ep_row: Mapping[str, Any],
        ui_mode: str = "web_full",
        max_height: int = 1080,
        require_tv_compat: bool = False,
        preferred_voiceovers: list[str] | None = None,
        prefer_anime_original_no_subs: bool = False,
        requested_studio_key: str | None = None,
        requested_audio_type: str | None = None,
        variant_pool_cache: TTLLRUCache | None = None,
        force_refresh: bool = False,
        include_torrents: bool | None = None,
        fanout_timeout_sec: float = DEFAULT_FANOUT_TIMEOUT_SEC,
        early_return_grace_sec: float = DEFAULT_EARLY_RETURN_GRACE_SEC,
        anime_wave1_timeout_sec: float = ANIME_WAVE1_TIMEOUT_SEC,
        max_concurrency: int = DEFAULT_FANOUT_CONCURRENCY,
        max_variants: int = DEFAULT_MAX_VARIANTS_PER_POOL,
    ) -> tuple[EpisodeCandidatePool, bool, dict[str, int], TitleExternalIdsDTO]:
        """Collect (or retrieve from Tier-1 RAM cache) the EpisodeCandidatePool with single-flight & two-wave."""
        title_id = str(title_row["title_id"])
        episode_id = str(ep_row["episode_id"])
        season_num = int(ep_row.get("season_number") or 1)
        episode_num = int(ep_row.get("episode_number") or 1)
        content_type = str(title_row.get("type") or "MOVIE").upper()
        content_kind = str(title_row.get("content_kind") or content_type or "MOVIE").upper()
        strategy = strategy_for_content_kind(content_kind)
        prefs = list(preferred_voiceovers or [])

        # Load enabled sources & priority map (fast local SQLite read)
        source_rows = await db.fetchall(
            """
            SELECT * FROM sources
            WHERE enabled = 1
            ORDER BY COALESCE(stream_priority, priority) ASC, priority ASC, source_id ASC
            """
        )
        source_priorities: dict[str, int] = {}
        for sr in source_rows:
            sid = str(sr["source_id"])
            sp = sr["stream_priority"] if "stream_priority" in sr.keys() and sr["stream_priority"] is not None else sr["priority"]
            source_priorities[sid] = int(sp if sp is not None else 100)

        ext_ids = await get_title_external_ids(db, title_id)

        # Determine whether TorrServer / torrent sources are available & requested
        explicit_include_torrents = include_torrents is True
        explicit_exclude_torrents = include_torrents is False
        if explicit_exclude_torrents:
            torrents_available = False
        elif explicit_include_torrents:
            torrents_available = True
        else:
            ts_cfg = await get_torrserver_config(db)
            torrents_available = bool(ts_cfg.get("enabled") and str(ts_cfg.get("url") or "").strip())

        # Tier-1 RAM cache check (< 5 ms hit on variant/studio/quality switch)
        cache_key = pool_cache_key(title_id, episode_id)
        cached_pool_for_wave2: EpisodeCandidatePool | None = None
        if not force_refresh and variant_pool_cache is not None:
            cached = variant_pool_cache.get(cache_key)
            if isinstance(cached, EpisodeCandidatePool) and cached.variants:
                # If anime pool was cached from Wave 1 only and caller now explicitly requests torrents,
                # upgrade the cached pool in-place with Wave 2 torrent search!
                if explicit_include_torrents and torrents_available and not cached.torrents_searched:
                    cached_pool_for_wave2 = cached
                else:
                    return cached, True, source_priorities, ext_ids

        # Single-flight deduplication for concurrent requests targeting the same episode
        flight_scope = (
            f"{cache_key}:{strategy}:tor={int(torrents_available)}:"
            f"force_tor={int(explicit_include_torrents)}:"
            f"upgrade={int(cached_pool_for_wave2 is not None)}"
        )
        if not force_refresh:
            existing_task = _IN_FLIGHT_POOLS.get(flight_scope)
            if existing_task is not None and not existing_task.done():
                return await asyncio.shield(existing_task)

        async def _run_collect() -> tuple[EpisodeCandidatePool, bool, dict[str, int], TitleExternalIdsDTO]:
            nonlocal ext_ids
            overall_started = time.monotonic()

            # Phase 0: Enrich missing external IDs (IMDb / TVDB / Latin EN & Romaji titles)
            shared_hc = getattr(registry, "http_client", None)
            ext_ids, query_set = await ensure_playback_ids(
                db,
                registry,
                title_id=title_id,
                title_row=title_row,
                ext_ids=ext_ids,
                season=season_num if content_type == "SERIES" else None,
                episode=episode_num if content_type == "SERIES" else None,
                http_client=shared_hc,
            )

            eff_orig_title = (
                query_set.en_title
                or query_set.raw_original_title
                or (str(title_row.get("original_title") or "").strip() or None)
            )
            eff_romaji_title = (
                query_set.romaji_title
                or (str(title_row.get("romaji_title") or "").strip() or None)
            )

            sem = asyncio.Semaphore(max(1, int(max_concurrency)))
            source_stats: dict[str, dict[str, Any]] = (
                dict(cached_pool_for_wave2.source_stats) if cached_pool_for_wave2 is not None else {}
            )

            http_sources: list[dict[str, Any]] = []
            torrent_sources: list[dict[str, Any]] = []
            stremio_sources: list[dict[str, Any]] = []
            all_eligible_sources: list[dict[str, Any]] = []

            for sr in source_rows:
                sdict = dict(sr)
                pkey = str(sdict.get("provider_key") or "").strip()
                if not pkey or pkey in METADATA_ONLY_CATALOG_PROVIDERS:
                    continue
                provider = registry.get(pkey)
                if provider is None:
                    continue
                if pkey in TORRENT_PROVIDER_KEYS and not torrents_available:
                    continue
                if getattr(provider, "is_metadata_only", False) and pkey not in TORRENT_PROVIDER_KEYS:
                    continue
                if not _source_supports_content(sdict, content_kind, content_type):
                    continue
                all_eligible_sources.append(sdict)
                if pkey in TORRENT_PROVIDER_KEYS:
                    torrent_sources.append(sdict)
                elif pkey == "stremio_addon":
                    stremio_sources.append(sdict)
                else:
                    http_sources.append(sdict)

            def _make_query_fn(*, stremio_include_torrents: bool):
                async def _query_one_source(sdict: dict[str, Any]) -> tuple[str, list[StreamVariantDTO]]:
                    sid = str(sdict["source_id"])
                    sname = str(sdict.get("name") or sid)
                    pkey = str(sdict["provider_key"])
                    provider = registry.get(pkey)
                    started = time.perf_counter()

                    async with sem:
                        try:
                            cfg = _parse_json_dict(sdict.get("config_json"))
                            cfg.setdefault("source_name", sname)
                            try:
                                policy = await resolve_source_proxy_policy(db, sdict)
                                if policy.proxy_mode != "direct" and policy.proxy_url:
                                    cfg["_proxy_policy"] = policy
                            except Exception:
                                pass

                            ctx = PlaybackContextDTO(
                                title_id=title_id,
                                episode_id=episode_id,
                                title=str(title_row.get("title") or ""),
                                original_title=eff_orig_title,
                                romaji_title=eff_romaji_title,
                                year=int(title_row.get("year") or 0),
                                content_type=content_type,  # type: ignore[arg-type]
                                content_kind=content_kind,
                                season_number=season_num,
                                episode_number=episode_num,
                                episodes_count=int(title_row.get("episodes_count") or 0),
                                title_source_id=str(title_row.get("source_id") or ""),
                                external_id=str(title_row.get("external_id") or ""),
                                external_episode_id=str(ep_row.get("external_episode_id") or ""),
                                ui_mode="web_full" if ui_mode == "web_full" else "senior_tv",
                                external_ids=ext_ids,
                                max_height=max_height,
                                preferred_voiceovers=prefs,
                                require_tv_compatible=require_tv_compat,
                                source_id=sid,
                                source_base_url=str(sdict.get("base_url") or "") or None,
                                source_config=cfg,
                            )

                            found: list[StreamVariantDTO] = []
                            has_custom_collect = (
                                type(provider).collect_variants is not BaseMediaProvider.collect_variants
                            )
                            if pkey == "stremio_addon" and has_custom_collect:
                                found = await provider.collect_variants(
                                    ctx,
                                    source_name=sname,
                                    include_torrents=stremio_include_torrents,
                                )
                            elif has_custom_collect:
                                found = await provider.collect_variants(ctx)
                            else:
                                if hasattr(provider, "resolve_for_title"):
                                    res = await provider.resolve_for_title(ctx)
                                else:
                                    res = await provider.resolve_stream(
                                        str(ep_row.get("external_episode_id") or ""),
                                        max_height=max_height,
                                        preferred_voiceovers=prefs,
                                    )
                                found = cls._build_legacy_http_variant(
                                    res=res,
                                    source_id=sid,
                                    source_name=sname,
                                    provider_key=pkey,
                                    preferred_voiceovers=prefs,
                                )

                            for v in found:
                                if not v.source_id or v.source_id in ("online_extractors", "hdrezka", "aniliberty"):
                                    v.source_id = sid
                                if not v.provider_key:
                                    v.provider_key = pkey

                            elapsed_ms = int(round((time.perf_counter() - started) * 1000))
                            source_stats[sid] = {
                                "source_id": sid,
                                "source_name": sname,
                                "provider_key": pkey,
                                "status": "ok" if found else "empty",
                                "count": len(found),
                                "latency_ms": elapsed_ms,
                            }
                            return sid, found
                        except asyncio.CancelledError:
                            elapsed_ms = int(round((time.perf_counter() - started) * 1000))
                            source_stats[sid] = {
                                "source_id": sid,
                                "source_name": sname,
                                "provider_key": pkey,
                                "status": "timeout",
                                "count": 0,
                                "latency_ms": elapsed_ms,
                            }
                            raise
                        except Exception as exc:
                            elapsed_ms = int(round((time.perf_counter() - started) * 1000))
                            source_stats[sid] = {
                                "source_id": sid,
                                "source_name": sname,
                                "provider_key": pkey,
                                "status": "error",
                                "count": 0,
                                "latency_ms": elapsed_ms,
                                "error": str(exc)[:180],
                            }
                            logger.debug("Fan-out source %s (%s) failed: %s", sid, pkey, exc)
                            return sid, []

                return _query_one_source

            all_variants: list[StreamVariantDTO] = []
            torrents_searched = False

            if cached_pool_for_wave2 is not None:
                # Upgrade an existing Wave-1-only anime pool with Wave 2 torrent search
                all_variants.extend(cached_pool_for_wave2.variants)
                wave2_sources = list(torrent_sources) + list(stremio_sources)
                if wave2_sources and torrents_available:
                    torrents_searched = True
                    wave2_items = await cls._execute_fanout_wave(
                        wave2_sources,
                        query_fn=_make_query_fn(stremio_include_torrents=True),
                        source_stats=source_stats,
                        wave_timeout_sec=float(fanout_timeout_sec),
                        early_return_grace_sec=float(early_return_grace_sec),
                        strategy=strategy,
                        max_height=max_height,
                        wave_has_http=False,
                        wave_has_torrent=True,
                        preferred_voiceovers=prefs,
                        requested_studio_key=requested_studio_key,
                        requested_audio_type=requested_audio_type,
                        prefer_anime_original_no_subs=prefer_anime_original_no_subs,
                    )
                    all_variants.extend(wave2_items)
                else:
                    torrents_searched = True
            elif strategy == "direct_first" and not explicit_include_torrents:
                # Two-Wave for ANIME / DONGHUA:
                # Wave 1: fast direct HTTP sources within anime_wave1_timeout_sec (2.0s)
                wave1_sources = list(http_sources) + list(stremio_sources)
                wave1_budget = min(float(anime_wave1_timeout_sec), float(fanout_timeout_sec))
                wave1_items = await cls._execute_fanout_wave(
                    wave1_sources,
                    query_fn=_make_query_fn(stremio_include_torrents=False),
                    source_stats=source_stats,
                    wave_timeout_sec=wave1_budget,
                    early_return_grace_sec=min(float(early_return_grace_sec), 0.5),
                    strategy="direct_first",
                    max_height=max_height,
                    wave_has_http=True,
                    wave_has_torrent=False,
                    preferred_voiceovers=prefs,
                    requested_studio_key=requested_studio_key,
                    requested_audio_type=requested_audio_type,
                    prefer_anime_original_no_subs=prefer_anime_original_no_subs,
                )
                all_variants.extend(wave1_items)

                wave1_ok = cls._wave1_satisfies_preferences(
                    wave1_items,
                    preferred_voiceovers=prefs,
                    requested_studio_key=requested_studio_key,
                    requested_audio_type=requested_audio_type,
                    prefer_anime_original_no_subs=prefer_anime_original_no_subs,
                )

                # Wave 2: automatic Torrent-Fallback if Wave 1 didn't satisfy user preference or found nothing
                responsive_stremio = (
                    [
                        s
                        for s in stremio_sources
                        if source_stats.get(str(s["source_id"]), {}).get("status") != "timeout"
                    ]
                    if not wave1_ok
                    else []
                )
                wave2_sources = list(torrent_sources) + responsive_stremio
                if not wave1_ok and torrents_available and wave2_sources:
                    torrents_searched = True
                    elapsed = time.monotonic() - overall_started
                    remaining_budget = max(
                        min(1.5, float(fanout_timeout_sec)),
                        float(fanout_timeout_sec) - elapsed,
                    )
                    wave2_items = await cls._execute_fanout_wave(
                        wave2_sources,
                        query_fn=_make_query_fn(stremio_include_torrents=True),
                        source_stats=source_stats,
                        wave_timeout_sec=remaining_budget,
                        early_return_grace_sec=float(early_return_grace_sec),
                        strategy="direct_first",
                        max_height=max_height,
                        wave_has_http=False,
                        wave_has_torrent=True,
                        preferred_voiceovers=prefs,
                        requested_studio_key=requested_studio_key,
                        requested_audio_type=requested_audio_type,
                        prefer_anime_original_no_subs=prefer_anime_original_no_subs,
                    )
                    all_variants.extend(wave2_items)
            else:
                # Single parallel wave for MOVIE/SERIES (Torrent-First), DORAMA (Hybrid),
                # or ANIME/DONGHUA with explicit include_torrents=True
                torrents_searched = bool(torrents_available and (torrent_sources or stremio_sources))
                all_variants = await cls._execute_fanout_wave(
                    all_eligible_sources,
                    query_fn=_make_query_fn(stremio_include_torrents=torrents_available),
                    source_stats=source_stats,
                    wave_timeout_sec=float(fanout_timeout_sec),
                    early_return_grace_sec=float(early_return_grace_sec),
                    strategy=strategy,
                    max_height=max_height,
                    wave_has_http=bool(http_sources or stremio_sources),
                    wave_has_torrent=bool(torrents_available and (torrent_sources or stremio_sources)),
                    preferred_voiceovers=prefs,
                    requested_studio_key=requested_studio_key,
                    requested_audio_type=requested_audio_type,
                    prefer_anime_original_no_subs=prefer_anime_original_no_subs,
                )

            # Phase 2: Baseline scoring + deduplication + cap at 60 variants
            for v in all_variants:
                v.score = score_variant(
                    v,
                    preferred_voiceovers=prefs,
                    target_height=max_height,
                    ui_mode=ui_mode,
                    content_type=content_type,
                    content_kind=content_kind,
                    prefer_anime_original_no_subs=prefer_anime_original_no_subs,
                    source_priorities=source_priorities,
                )

            deduped = deduplicate_and_cap_variants(all_variants, max_variants=max_variants)
            now_mono = time.monotonic()
            pool = EpisodeCandidatePool(
                title_id=title_id,
                episode_id=episode_id,
                season_number=season_num,
                episode_number=episode_num,
                variants=deduped,
                source_stats=source_stats,
                created_mono=now_mono,
                expires_mono=now_mono + DEFAULT_POOL_TTL_SEC,
                strategy=strategy,
                torrents_searched=torrents_searched,
            )

            # Persist ONLY in Tier-1 RAM cache (never SQLite)
            if variant_pool_cache is not None and pool.variants:
                variant_pool_cache.set(cache_key, pool, ttl_sec=DEFAULT_POOL_TTL_SEC)

            return pool, False, source_priorities, ext_ids

        if force_refresh:
            return await _run_collect()

        task = asyncio.create_task(_run_collect(), name=f"pool-{title_id}-{episode_id}")
        _IN_FLIGHT_POOLS[flight_scope] = task
        try:
            return await asyncio.shield(task)
        finally:
            if _IN_FLIGHT_POOLS.get(flight_scope) is task:
                _IN_FLIGHT_POOLS.pop(flight_scope, None)

    @classmethod
    async def _materialize_lazy_http(
        cls,
        db: Any,
        registry: Any,
        *,
        pool: EpisodeCandidatePool,
        lazy_variant: StreamVariantDTO,
        title_row: Mapping[str, Any],
        ep_row: Mapping[str, Any],
        ext_ids: TitleExternalIdsDTO,
        max_height: int,
        require_tv_compat: bool,
    ) -> list[StreamVariantDTO]:
        """Materialize a lazy HDRezka translator variant and update the cached pool in place."""
        lazy_info = lazy_variant.lazy_resolve or {}
        if lazy_info.get("provider") != "hdrezka":
            return []
        provider = registry.get("online_extractors")
        if provider is None or not hasattr(provider, "resolve_hdrezka_lazy_variant"):
            return []

        srow = await db.fetchone(
            "SELECT * FROM sources WHERE source_id = ? LIMIT 1",
            (lazy_variant.source_id,),
        )
        sdict = dict(srow) if srow is not None else {}
        cfg = _parse_json_dict(sdict.get("config_json"))
        base_url = str(sdict.get("base_url") or "") or None
        if sdict:
            try:
                pol = await resolve_source_proxy_policy(db, sdict)
                if pol.proxy_mode != "direct" and pol.proxy_url:
                    cfg["_proxy_policy"] = pol
            except Exception:
                pass

        ctx = PlaybackContextDTO(
            title_id=str(title_row["title_id"]),
            episode_id=str(ep_row["episode_id"]),
            title=str(title_row.get("title") or ""),
            original_title=str(title_row.get("original_title") or "") or None,
            romaji_title=str(title_row.get("romaji_title") or "") or None,
            year=int(title_row.get("year") or 0),
            content_type=str(title_row.get("type") or "MOVIE").upper(),
            content_kind=str(title_row.get("content_kind") or title_row.get("type") or "MOVIE").upper(),
            season_number=int(ep_row.get("season_number") or 1),
            episode_number=int(ep_row.get("episode_number") or 1),
            external_episode_id=str(ep_row.get("external_episode_id") or ""),
            external_ids=ext_ids,
            max_height=max_height,
            preferred_voiceovers=[str(lazy_info.get("translator_name") or lazy_variant.studio_name)],
            require_tv_compatible=require_tv_compat,
            source_id=lazy_variant.source_id,
            source_base_url=base_url or None,
            source_config=cfg,
        )

        resolved_list: list[StreamVariantDTO] = await provider.resolve_hdrezka_lazy_variant(
            ctx, lazy_info
        )
        if not resolved_list:
            return []

        for rv in resolved_list:
            rv.source_id = lazy_variant.source_id
            rv.provider_key = lazy_variant.provider_key

        # Update pool in place: replace the lazy stub with materialized height variants
        existing_ids = {rv.variant_id for rv in resolved_list}
        updated_pool_variants = [
            v
            for v in pool.variants
            if v.variant_id != lazy_variant.variant_id and v.variant_id not in existing_ids
        ]
        updated_pool_variants.extend(resolved_list)
        pool.variants = updated_pool_variants[:DEFAULT_MAX_VARIANTS_PER_POOL]
        return resolved_list

    @classmethod
    async def resolve(
        cls,
        db: Any,
        registry: Any,
        *,
        title_row: Mapping[str, Any],
        ep_row: Mapping[str, Any],
        ui_mode: str = "web_full",
        max_height: int = 1080,
        require_tv_compat: bool = False,
        preferred_voiceovers: list[str] | None = None,
        prefer_anime_original_no_subs: bool = False,
        variant_id: str | None = None,
        studio_key: str | None = None,
        audio_type: str | None = None,
        preferred_transport: str | None = None,
        preferred_source_id: str | None = None,
        preferred_info_hash: str | None = None,
        include_torrents: bool | None = None,
        prefer_remux: bool = False,
        force_refresh: bool = False,
        variant_pool_cache: TTLLRUCache | None = None,
        fanout_timeout_sec: float = DEFAULT_FANOUT_TIMEOUT_SEC,
        early_return_grace_sec: float = DEFAULT_EARLY_RETURN_GRACE_SEC,
        max_concurrency: int = DEFAULT_FANOUT_CONCURRENCY,
    ) -> AggregatedPlaybackResult | None:
        """Full unified resolve: collect/cache pool, score variants, lazily activate winner & build PlaybackOptionsTree."""
        content_type = str(title_row.get("type") or "MOVIE").upper()
        content_kind = str(title_row.get("content_kind") or content_type or "MOVIE").upper()
        strategy = strategy_for_content_kind(content_kind)
        season_num = int(ep_row.get("season_number") or 1)
        episode_num = int(ep_row.get("episode_number") or 1)
        title_id = str(title_row["title_id"])
        prefs = list(preferred_voiceovers or [])

        ts_cfg = await get_torrserver_config(db)
        ts_enabled = bool(ts_cfg.get("enabled") and str(ts_cfg.get("url") or "").strip())

        # Determine collect_pool torrent mode:
        # - For ANIME/DONGHUA (direct_first): keep include_torrents=None so Wave 1 runs first unless
        #   explicitly requested (include_torrents=True) or user pinned a torrent/info_hash.
        # - For MOVIE/SERIES/DORAMA: search torrents whenever TorrServer is enabled (unless explicitly disabled).
        if not ts_enabled:
            effective_include_torrents: bool | None = False
        elif include_torrents is not None:
            effective_include_torrents = bool(include_torrents)
        elif strategy == "direct_first":
            if preferred_transport == "torrent" or preferred_info_hash:
                effective_include_torrents = True
            else:
                effective_include_torrents = None
        else:
            effective_include_torrents = True

        pool, from_cache, source_priorities, ext_ids = await cls.collect_pool(
            db,
            registry,
            title_row=title_row,
            ep_row=ep_row,
            ui_mode=ui_mode,
            max_height=max_height,
            require_tv_compat=require_tv_compat,
            preferred_voiceovers=prefs,
            prefer_anime_original_no_subs=prefer_anime_original_no_subs,
            requested_studio_key=studio_key,
            requested_audio_type=audio_type,
            variant_pool_cache=variant_pool_cache,
            force_refresh=force_refresh,
            include_torrents=effective_include_torrents,
            fanout_timeout_sec=fanout_timeout_sec,
            early_return_grace_sec=early_return_grace_sec,
            max_concurrency=max_concurrency,
        )

        if not pool.variants:
            return None

        # Filter pool for TV compatibility & TorrServer availability
        eligible: list[StreamVariantDTO] = []
        for v in pool.variants:
            if v.transport == "torrent" and not ts_enabled:
                continue
            if require_tv_compat and not is_variant_tv_compatible(v, max_height=max_height):
                continue
            eligible.append(v)

        if not eligible:
            return None

        # Phase 3: Score every eligible variant for THIS request's preferences
        for v in eligible:
            v.score = score_variant(
                v,
                preferred_voiceovers=prefs,
                requested_studio_key=studio_key,
                requested_audio_type=audio_type,
                target_height=max_height,
                ui_mode=ui_mode,
                content_type=content_type,
                content_kind=content_kind,
                prefer_anime_original_no_subs=prefer_anime_original_no_subs,
                preferred_transport=preferred_transport,
                preferred_source_id=preferred_source_id,
                preferred_info_hash=preferred_info_hash,
                source_priorities=source_priorities,
            )

        def _rank_key(v: StreamVariantDTO) -> tuple[float, int, int, int]:
            if strategy == "torrent_first":
                transport_tie = (
                    1
                    if (v.transport == "torrent" and int(v.seeders or 0) >= MIN_LIVE_TORRENT_SEEDERS)
                    else 0
                )
            else:
                transport_tie = 1 if v.transport == "http" else 0
            return (v.score, transport_tie, int(v.resolution_height or 0), int(v.seeders or 0))

        ranked = sorted(eligible, key=_rank_key, reverse=True)

        # Build activation candidate order
        explicit_variant: StreamVariantDTO | None = None
        if variant_id:
            for v in ranked:
                if v.variant_id == variant_id:
                    explicit_variant = v
                    break

        ordered_candidates: list[StreamVariantDTO] = []
        if explicit_variant is not None:
            ordered_candidates.append(explicit_variant)
        if studio_key:
            sk_low = studio_key.strip().casefold()
            sk_norm = _normalize_studio_token(studio_key)
            same_studio = [
                v
                for v in ranked
                if v is not explicit_variant
                and (
                    v.studio_key.casefold() == sk_low
                    or (sk_norm and _normalize_studio_token(v.studio_name) == sk_norm)
                )
            ]
            ordered_candidates.extend(same_studio)
        for v in ranked:
            if v not in ordered_candidates:
                ordered_candidates.append(v)

        # Lazy Activation loop: activate ONLY the winning variant (failover up to 4 torrents if dead)
        shared_hc = getattr(registry, "http_client", None)
        torrent_attempts = 0
        tried_torrent_keys: set[str] = set()
        now_mono = time.monotonic()

        activated_variant: StreamVariantDTO | None = None
        activated_stream_url = ""
        activated_fallback_url: str | None = None
        activated_remux_url: str | None = None
        activated_format = "HLS"
        activated_headers: dict[str, str] = {}
        activated_use_proxy = False
        activated_needs_codec_filter = False
        activated_duration_sec = int(ep_row.get("duration_sec") or 0)
        activated_torrent_meta: dict[str, Any] | None = None
        activated_provider_label = ""

        for cand in ordered_candidates:
            if cand.transport == "http":
                if cand.lazy_resolve and not cand.stream_url:
                    materialized = await cls._materialize_lazy_http(
                        db,
                        registry,
                        pool=pool,
                        lazy_variant=cand,
                        title_row=title_row,
                        ep_row=ep_row,
                        ext_ids=ext_ids,
                        max_height=max_height,
                        require_tv_compat=require_tv_compat,
                    )
                    if not materialized:
                        continue
                    for mv in materialized:
                        mv.score = score_variant(
                            mv,
                            preferred_voiceovers=prefs,
                            requested_studio_key=studio_key or cand.studio_key,
                            requested_audio_type=audio_type,
                            target_height=max_height,
                            ui_mode=ui_mode,
                            content_type=content_type,
                            content_kind=content_kind,
                            prefer_anime_original_no_subs=prefer_anime_original_no_subs,
                            preferred_transport=preferred_transport,
                            preferred_source_id=preferred_source_id,
                            preferred_info_hash=preferred_info_hash,
                            source_priorities=source_priorities,
                        )
                    materialized.sort(key=lambda x: (x.score, x.resolution_height), reverse=True)
                    chosen_http = materialized[0]
                    eligible = [
                        v
                        for v in pool.variants
                        if (v.transport != "torrent" or ts_enabled)
                        and (not require_tv_compat or is_variant_tv_compatible(v, max_height))
                    ]
                else:
                    if not cand.stream_url:
                        continue
                    if cand.url_expires_mono is not None and now_mono >= cand.url_expires_mono:
                        continue
                    chosen_http = cand

                activated_variant = chosen_http
                activated_stream_url = str(chosen_http.stream_url or "")
                siblings = [
                    v
                    for v in eligible
                    if v.transport == "http"
                    and v.stream_url
                    and v.variant_id != chosen_http.variant_id
                    and v.audio_id == chosen_http.audio_id
                    and v.resolution_height <= chosen_http.resolution_height
                ]
                siblings.sort(key=lambda x: x.resolution_height, reverse=True)
                activated_fallback_url = siblings[0].stream_url if siblings else None
                activated_remux_url = None
                low_url = activated_stream_url.lower().split("?")[0]
                activated_format = (
                    "MP4"
                    if (chosen_http.container == "mp4" or low_url.endswith(".mp4"))
                    else "HLS"
                )
                activated_headers = dict(chosen_http.headers or {})
                activated_use_proxy = bool(chosen_http.use_proxy)
                activated_needs_codec_filter = bool(chosen_http.needs_codec_filter)
                activated_torrent_meta = None
                activated_provider_label = chosen_http.source_name or chosen_http.provider_key

                if chosen_http.external_id_updates:
                    try:
                        await upsert_title_external_ids(db, title_id, **chosen_http.external_id_updates)
                    except Exception:
                        pass
                break

            if cand.transport == "torrent":
                if not ts_enabled:
                    continue
                if torrent_attempts >= MAX_TORRENT_FAILOVER_ATTEMPTS:
                    continue
                link = str(cand.magnet_or_link or cand.info_hash or "").strip()
                if not link:
                    continue
                t_dedup = f"{(cand.info_hash or link).lower()}:{cand.file_idx}"
                if t_dedup in tried_torrent_keys:
                    continue
                tried_torrent_keys.add(t_dedup)
                torrent_attempts += 1

                abs_ep = (
                    await resolve_absolute_episode(db, title_id, season_num, episode_num)
                    if content_type == "SERIES" and season_num > 1
                    else None
                )
                try:
                    resolved_ts = await resolve_torrent_with_torrserver(
                        db,
                        link=link,
                        title=str(title_row.get("title") or ""),
                        poster=str(title_row.get("poster_url") or "") or None,
                        season=season_num if content_type == "SERIES" else None,
                        episode=episode_num if content_type == "SERIES" else None,
                        absolute_episode=abs_ep,
                        file_idx=cand.file_idx if cand.file_idx_base == 0 else None,
                        selected_file_id=cand.file_idx if cand.file_idx_base == 1 else None,
                        http_client=shared_hc,
                        probe_duration=True,
                    )
                except Exception as exc:
                    logger.warning(
                        "TorrServer activation attempt %d/%d failed for '%s' (%s): %s",
                        torrent_attempts,
                        MAX_TORRENT_FAILOVER_ATTEMPTS,
                        cand.raw_title[:80],
                        cand.info_hash or "link",
                        exc,
                    )
                    continue

                proxy_stream_url = str(resolved_ts.get("proxy_stream_url") or "")
                remux_url = resolved_ts.get("remux_url")
                ffmpeg_ok = bool(resolved_ts.get("ffmpeg_available"))
                is_mkv = bool(resolved_ts.get("is_mkv"))
                cfg_prefer_remux = bool(ts_cfg.get("prefer_remux_for_mkv", False))
                ffp_audio_codecs = [
                    str(c).strip().lower()
                    for c in (resolved_ts.get("audio_codecs") or [])
                    if str(c).strip()
                ]
                ffp_video_codecs = [
                    str(c).strip().lower()
                    for c in (resolved_ts.get("video_codecs") or [])
                    if str(c).strip()
                ]

                auto_audio_remux = (
                    ui_mode == "web_full"
                    and needs_browser_audio_remux(is_mkv, ffp_audio_codecs)
                )
                use_remux = bool(
                    remux_url
                    and ffmpeg_ok
                    and (prefer_remux or auto_audio_remux or (is_mkv and cfg_prefer_remux))
                )

                if ui_mode == "web_full":
                    primary_url = str(remux_url) if use_remux else (
                        proxy_stream_url or str(resolved_ts.get("stream_url") or "")
                    )
                else:
                    if use_remux:
                        primary_url = str(remux_url)
                    else:
                        has_auth = bool(
                            str(ts_cfg.get("username") or "").strip()
                            or str(ts_cfg.get("password") or "").strip()
                        )
                        primary_url = (
                            proxy_stream_url
                            if has_auth
                            else str(resolved_ts.get("torrserver_url") or proxy_stream_url)
                        )

                if not primary_url:
                    continue

                probed_dur = int(resolved_ts.get("duration_sec") or 0)
                if probed_dur > 0:
                    activated_duration_sec = probed_dur

                activated_variant = cand
                activated_stream_url = primary_url
                activated_fallback_url = proxy_stream_url if primary_url != proxy_stream_url else None
                activated_remux_url = str(remux_url) if remux_url else None
                activated_format = "MP4"
                activated_headers = {}
                activated_use_proxy = False
                activated_needs_codec_filter = False
                activated_provider_label = f"TorrServer · {cand.source_name}"
                activated_torrent_meta = {
                    "info_hash": resolved_ts.get("info_hash") or cand.info_hash,
                    "selected_file_id": resolved_ts.get("selected_file_id"),
                    "selected_file": resolved_ts.get("selected_file"),
                    "files": resolved_ts.get("files") or [],
                    "ffmpeg_available": ffmpeg_ok,
                    "is_mkv": is_mkv,
                    "remux_active": use_remux,
                    "auto_remux_reason": "incompatible_audio" if auto_audio_remux else None,
                    "audio_codecs": ffp_audio_codecs,
                    "video_codecs": ffp_video_codecs,
                    "external_links": resolved_ts.get("external_links") or {},
                    "torrserver_url": resolved_ts.get("torrserver_url"),
                    "proxy_stream_url": proxy_stream_url,
                    "remux_url": activated_remux_url,
                    "seeders": cand.seeders,
                    "size_bytes": cand.size_bytes,
                    "size_label": format_size_label(cand.size_bytes),
                    "raw_title": cand.raw_title,
                }
                break

        if activated_variant is None or not activated_stream_url:
            return None

        audio_groups = build_audio_groups(eligible)
        available_audio = serialize_audio_groups(audio_groups)
        quality_variants = build_quality_variants_matrix(
            eligible,
            active_variant_id=activated_variant.variant_id,
            season=season_num if content_type == "SERIES" else None,
            episode=episode_num if content_type == "SERIES" else None,
        )
        playback_options = build_playback_options_tree(
            eligible,
            active_variant=activated_variant,
            strategy=strategy,
            torrents_enabled=ts_enabled,
            torrents_searched=bool(pool.torrents_searched),
            source_stats=dict(pool.source_stats),
            ui_mode=ui_mode,
        )

        parsed_u = urlparse(activated_stream_url)
        if (
            activated_variant.transport == "http"
            and parsed_u.scheme in ("http", "https")
            and activated_headers
            and any(k.lower() in ("referer", "authorization", "cookie", "origin") for k in activated_headers)
        ):
            activated_use_proxy = True

        return AggregatedPlaybackResult(
            selected_variant=activated_variant,
            stream_url=activated_stream_url,
            fallback_url=activated_fallback_url,
            remux_url=activated_remux_url,
            stream_format=activated_format,
            resolution_height=int(activated_variant.resolution_height or max_height),
            headers=activated_headers,
            use_proxy=activated_use_proxy,
            needs_codec_filter=activated_needs_codec_filter,
            subtitles=list(activated_variant.subtitles or []),
            intro_start_sec=activated_variant.intro_start_sec,
            intro_end_sec=activated_variant.intro_end_sec,
            credits_start_sec=activated_variant.credits_start_sec,
            duration_sec=activated_duration_sec,
            available_audio=available_audio,
            quality_variants=quality_variants,
            torrent_meta=activated_torrent_meta,
            source_stats=dict(pool.source_stats),
            from_cache=from_cache,
            provider_label=activated_provider_label,
            playback_options=playback_options,
        )
