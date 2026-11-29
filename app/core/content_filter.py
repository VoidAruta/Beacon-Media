"""Global Harvester & per-profile language, release-date, and playability filtering helpers."""
from __future__ import annotations

import dataclasses
import json
import re
from datetime import date
from typing import Any, Mapping

from app.core.time_utils import now_iso

DEFAULT_ALLOWED_LANGUAGES: list[str] = ["ru", "en", "ja", "ko", "fr", "de", "es", "it"]
DEFAULT_EXCLUDED_LANGUAGES: list[str] = ["ar", "hi", "fa", "ur", "bn", "ta", "te", "ml", "pa", "gu", "mr"]
EUROPEAN_LANGUAGE_GROUP: list[str] = ["fr", "de", "es", "it", "pt", "pl", "sv", "da", "no", "nl", "cs"]
VALID_CATALOG_MODES: tuple[str, ...] = ("playable_only", "smart", "all")
# Providers that expose real, resolvable stream URLs. Stremio addons are intentionally
# excluded: an enabled addon alone does not prove a title is actually playable.
VIDEO_FIRST_PROVIDER_KEYS: frozenset[str] = frozenset(
    {"online_extractors", "lampac_bridge", "playlist_provider", "custom_http"}
)

AVAILABLE_LANGUAGE_OPTIONS: list[dict[str, str]] = [
    {"code": "ru", "label": "Русский (ru)"},
    {"code": "en", "label": "Английский (en)"},
    {"code": "ja", "label": "Японский (ja)"},
    {"code": "ko", "label": "Корейский (ko)"},
    {"code": "zh", "label": "Китайский (zh)"},
    {"code": "fr", "label": "Французский (fr)"},
    {"code": "de", "label": "Немецкий (de)"},
    {"code": "es", "label": "Испанский (es)"},
    {"code": "it", "label": "Итальянский (it)"},
    {"code": "tr", "label": "Турецкий (tr)"},
    {"code": "ar", "label": "Арабский (ar)"},
    {"code": "hi", "label": "Хинди (hi)"},
]

HARVESTER_FILTER_SETTINGS_KEY = "harvester_content_filter"

_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_ARABIC_DEVANAGARI_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u0900-\u097F]")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_UNRELEASED_TMDB_STATUSES = {"rumored", "planned", "in production", "post production"}


def ext_to_dict(ext: Any) -> dict[str, Any]:
    """Safely convert TitleExternalIdsDTO, Pydantic model, mapping, or None into a plain dict."""
    if ext is None:
        return {}
    if isinstance(ext, dict):
        return dict(ext)
    model_dump = getattr(ext, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump()
        return dict(dumped) if isinstance(dumped, Mapping) else {}
    if dataclasses.is_dataclass(ext) and not isinstance(ext, type):
        return dataclasses.asdict(ext)
    if isinstance(ext, Mapping):
        return dict(ext)
    return {}


def normalize_lang_codes(codes: list[str] | tuple[str, ...] | None) -> list[str]:
    if not codes:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in codes:
        c = str(raw or "").strip().lower()
        if not c:
            continue
        if "-" in c:
            c = c.split("-", 1)[0]
        if len(c) > 5 or not c.isalpha():
            continue
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def default_harvester_content_filter() -> dict[str, Any]:
    return {
        "allowed_languages": list(DEFAULT_ALLOWED_LANGUAGES),
        "excluded_languages": list(DEFAULT_EXCLUDED_LANGUAGES),
        "min_vote_count": 20,
        "min_popularity": 5.0,
        "require_ru_en_metadata": False,
        "skip_unreleased": True,
    }


def sanitize_harvester_content_filter(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    base = default_harvester_content_filter()
    if not raw or not isinstance(raw, Mapping):
        return base
    if "allowed_languages" in raw and isinstance(raw["allowed_languages"], list):
        base["allowed_languages"] = normalize_lang_codes(raw["allowed_languages"])
    if "excluded_languages" in raw and isinstance(raw["excluded_languages"], list):
        base["excluded_languages"] = normalize_lang_codes(raw["excluded_languages"])
    if "min_vote_count" in raw and raw["min_vote_count"] is not None:
        try:
            base["min_vote_count"] = max(0, min(10000, int(raw["min_vote_count"])))
        except (TypeError, ValueError):
            pass
    if "min_popularity" in raw and raw["min_popularity"] is not None:
        try:
            base["min_popularity"] = max(0.0, min(1000.0, float(raw["min_popularity"])))
        except (TypeError, ValueError):
            pass
    if "require_ru_en_metadata" in raw:
        base["require_ru_en_metadata"] = bool(raw["require_ru_en_metadata"])
    if "skip_unreleased" in raw:
        base["skip_unreleased"] = bool(raw["skip_unreleased"])
    return base


async def get_harvester_content_filter(db: Any) -> dict[str, Any]:
    """Read global harvester language/popularity rules from app_settings (with safe fallback)."""
    try:
        row = await db.fetchone(
            "SELECT value_json FROM app_settings WHERE key = ?",
            (HARVESTER_FILTER_SETTINGS_KEY,),
        )
        if row and row["value_json"]:
            parsed = json.loads(str(row["value_json"]))
            return sanitize_harvester_content_filter(parsed)
    except Exception:
        pass
    return default_harvester_content_filter()


async def save_harvester_content_filter(
    db: Any,
    payload: Mapping[str, Any],
    *,
    updated_at: str | None = None,
) -> dict[str, Any]:
    clean = sanitize_harvester_content_filter(payload)
    now = updated_at or now_iso()
    await db.execute(
        """
        INSERT INTO app_settings (key, value_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value_json = excluded.value_json,
            updated_at = excluded.updated_at
        """,
        (HARVESTER_FILTER_SETTINGS_KEY, json.dumps(clean, ensure_ascii=False), now),
    )
    return clean


def has_ru_or_en_metadata(
    title: str | None,
    description: str | None = None,
    original_title: str | None = None,
) -> bool:
    """Return True if the title (and description if present) contains Russian Cyrillic or Latin letters,
    and is not predominantly Arabic/Devanagari script."""
    t = (title or "").strip()
    if not t:
        return False
    if _ARABIC_DEVANAGARI_RE.search(t) and not _CYRILLIC_RE.search(t):
        return False
    has_title_ru_en = bool(_CYRILLIC_RE.search(t) or _LATIN_RE.search(t))
    if not has_title_ru_en:
        orig = (original_title or "").strip()
        if not (orig and (_CYRILLIC_RE.search(orig) or _LATIN_RE.search(orig))):
            return False
    desc = (description or "").strip()
    if desc and _ARABIC_DEVANAGARI_RE.search(desc) and not _CYRILLIC_RE.search(desc) and not _LATIN_RE.search(desc):
        return False
    return True


def is_title_unreleased(
    *,
    series_status: str | None = None,
    tmdb_status: str | None = None,
    release_date: str | None = None,
    year: int | None = None,
    today: date | None = None,
) -> bool:
    """Detect announced/unreleased titles (ANNOUNCED status, TMDB Rumored/Planned/In Production, or future date)."""
    st = (series_status or "").strip().upper()
    if st == "ANNOUNCED":
        return True
    t_st = (tmdb_status or "").strip().lower()
    if t_st in _UNRELEASED_TMDB_STATUSES:
        return True
    ref_today = today or date.today()
    if release_date:
        m = _ISO_DATE_RE.match(str(release_date).strip())
        if m:
            try:
                rel_dt = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                if rel_dt > ref_today:
                    return True
            except ValueError:
                pass
    if year is not None and int(year) > ref_today.year:
        return True
    return False


def infer_original_language(
    original_language: str | None = None,
    *,
    content_kind: str | None = None,
    country_label: str | None = None,
) -> str | None:
    """Return normalized ISO-639-1 language code, inferring safely from kind/country when absent."""
    if original_language:
        cleaned = str(original_language).strip().lower()
        if "-" in cleaned:
            cleaned = cleaned.split("-", 1)[0]
        if cleaned:
            return cleaned
    kind = (content_kind or "").strip().upper()
    if kind == "ANIME":
        return "ja"
    if kind == "DONGHUA":
        return "zh"
    country = (country_label or "").strip().lower()
    if "япон" in country or "japan" in country:
        return "ja"
    if "коре" in country or "korea" in country:
        return "ko"
    if "росси" in country or "ссср" in country or "russia" in country:
        return "ru"
    if "китай" in country or "china" in country:
        return "zh"
    if "франц" in country or "france" in country:
        return "fr"
    if "герман" in country or "germany" in country:
        return "de"
    if "испан" in country or "spain" in country:
        return "es"
    if "итал" in country or "italy" in country:
        return "it"
    if "сша" in country or "великобрит" in country or "usa" in country or "uk" in country:
        return "en"
    return None


def should_ingest_title(
    *,
    original_language: str | None,
    title: str,
    description: str | None = None,
    original_title: str | None = None,
    vote_count: int | None = None,
    popularity: float | None = None,
    content_kind: str | None = None,
    country_label: str | None = None,
    series_status: str | None = None,
    tmdb_status: str | None = None,
    release_date: str | None = None,
    year: int | None = None,
    content_filter: Mapping[str, Any] | None = None,
    enforce_thresholds: bool = True,
) -> bool:
    """Evaluate whether a title fetched from TMDB/Shikimori passes ingestion quality & language rules."""
    cfg = sanitize_harvester_content_filter(content_filter)
    allowed = set(cfg.get("allowed_languages") or [])
    excluded = set(cfg.get("excluded_languages") or [])
    lang = infer_original_language(
        original_language,
        content_kind=content_kind,
        country_label=country_label,
    )

    if lang and lang in excluded:
        return False
    if allowed and lang and lang not in allowed:
        # Always allow Chinese donghua when explicitly in DONGHUA world unless zh is excluded
        if not ((content_kind or "").upper() == "DONGHUA" and lang == "zh" and "zh" not in excluded):
            return False

    if cfg.get("require_ru_en_metadata") and not has_ru_or_en_metadata(title, description, original_title):
        return False

    if enforce_thresholds and cfg.get("skip_unreleased") and is_title_unreleased(
        series_status=series_status,
        tmdb_status=tmdb_status,
        release_date=release_date,
        year=year,
    ):
        return False

    if enforce_thresholds:
        min_votes = int(cfg.get("min_vote_count") or 0)
        min_pop = float(cfg.get("min_popularity") or 0.0)
        vc = int(vote_count or 0)
        pop = float(popularity or 0.0)
        # Only apply thresholds if the upstream source actually provides vote_count or popularity
        if (vote_count is not None and vote_count > 0) or (popularity is not None and popularity > 0.0):
            if min_votes > 0 and vc < min_votes and (min_pop <= 0 or pop < min_pop * 3.0):
                return False
            if min_pop > 0 and pop < min_pop and (min_votes <= 0 or vc < min_votes * 3):
                return False

    return True


def matches_display_filters(
    *,
    original_language: str | None,
    title: str,
    description: str | None = None,
    original_title: str | None = None,
    content_kind: str | None = None,
    country_label: str | None = None,
    series_status: str | None = None,
    release_date: str | None = None,
    year: int | None = None,
    playable_status: str | None = None,
    allowed_languages: list[str] | None = None,
    excluded_languages: list[str] | None = None,
    selected_lang: str | None = None,
    require_ru_en_meta: bool = False,
    playable_only: bool = False,
    upcoming_only: bool = False,
    catalog_mode: str | None = None,
    is_video_first: bool = False,
) -> bool:
    """Filter catalog/home cards by language, RU/EN metadata presence, 3-mode playability, and release status."""
    unreleased = is_title_unreleased(
        series_status=series_status,
        release_date=release_date,
        year=year,
    )
    eff_mode = (catalog_mode or "").strip().lower()
    if eff_mode not in VALID_CATALOG_MODES:
        eff_mode = ""

    p_stat = (playable_status or "unknown").strip().lower()
    if upcoming_only:
        if not unreleased:
            return False
    elif eff_mode == "all":
        pass
    elif eff_mode == "playable_only":
        if unreleased:
            return False
        if not (p_stat == "verified" or is_video_first):
            return False
    elif eff_mode == "smart":
        if unreleased:
            return False
        if p_stat == "unavailable":
            return False
    else:
        if playable_only and unreleased:
            return False
        if playable_only and p_stat == "unavailable":
            return False

    lang = infer_original_language(
        original_language,
        content_kind=content_kind,
        country_label=country_label,
    )

    if selected_lang and selected_lang.strip().lower() not in ("", "all"):
        sel = selected_lang.strip().lower()
        if sel == "eu":
            if lang not in set(EUROPEAN_LANGUAGE_GROUP):
                return False
        elif lang != sel:
            return False
    else:
        excl = set(normalize_lang_codes(excluded_languages))
        if lang and lang in excl:
            return False
        allow = set(normalize_lang_codes(allowed_languages))
        if allow and lang and lang not in allow:
            if not ((content_kind or "").upper() == "DONGHUA" and lang == "zh" and "zh" not in excl):
                return False

    if require_ru_en_meta and not has_ru_or_en_metadata(title, description, original_title):
        return False

    return True
