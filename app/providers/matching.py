"""Strict release candidate scoring and cross-ID matching to prevent wrong-title stream resolution."""
from __future__ import annotations

from dataclasses import dataclass, field
import difflib
import re
from typing import Any

_NON_ALNUM_RE = re.compile(r"[^a-zа-я0-9]+", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_SEASON_HINT_RE = re.compile(
    r"(?:\b(?:season|s|сезон|часть|part)\s*(\d{1,2})\b|\b(\d{1,2})\s*(?:nd|rd|th)?\s*(?:season|сезон)\b)",
    re.IGNORECASE,
)

# Minimum score required to automatically accept a text-matched candidate (never blindly take results[0])
MIN_AUTO_MATCH_SCORE = 65
# Minimum confidence (0.0-1.0) required before persisting a binding into title_external_ids
MIN_PERSIST_CONFIDENCE = 0.68


def normalize_match_text(text: str | None) -> str:
    if not text:
        return ""
    cleaned = str(text).casefold().replace("ё", "е")
    return _NON_ALNUM_RE.sub(" ", cleaned).strip()


def extract_year_from_text(text: str | None) -> int | None:
    if not text:
        return None
    m = _YEAR_RE.search(str(text))
    return int(m.group(1)) if m else None


def normalize_release_type(raw_type: str | None, *, fallback_content_type: str = "") -> str:
    """Normalize diverse provider release types into TV / MOVIE / OVA / SPECIAL."""
    val = str(raw_type or "").strip().upper()
    if not val:
        fb = str(fallback_content_type or "").strip().upper()
        if fb == "MOVIE":
            return "MOVIE"
        if fb == "SERIES":
            return "TV"
        return ""
    if any(k in val for k in ("OVA", "OAD", "ONA")):
        return "OVA"
    if any(k in val for k in ("SPECIAL", "СПЕШЛ", "СПЕЦ", "SHORT", "CLIP", "PROMO", "CM", "PV", "TRAILER")):
        return "SPECIAL"
    if any(k in val for k in ("MOVIE", "FILM", "ФИЛЬМ", "ПОЛНОМЕТРАЖ")):
        return "MOVIE"
    if any(k in val for k in ("TV", "SERIES", "SERIAL", "СЕРИАЛ", "DORAMA", "ДОРАМА", "WEB")):
        return "TV"
    return val


@dataclass
class MatchCandidate:
    source: str  # "aniliberty" | "hdrezka" | "kodik"
    external_key: str  # alias, rezka_url, or kodik/shikimori id
    title: str
    original_title: str | None = None
    year: int | None = None
    content_type: str = "TV"  # TV | MOVIE | OVA | SPECIAL
    episodes_count: int | None = None
    url: str | None = None
    score: int = 0
    confidence: float = 0.0
    matched_by: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "external_key": self.external_key,
            "title": self.title,
            "original_title": self.original_title,
            "year": self.year,
            "content_type": self.content_type,
            "episodes_count": self.episodes_count,
            "url": self.url,
            "score": self.score,
            "confidence": round(self.confidence, 3),
            "matched_by": list(self.matched_by),
        }


def _extract_season_number(text: str | None) -> int | None:
    if not text:
        return None
    m = _SEASON_HINT_RE.search(str(text))
    if not m:
        return None
    val = m.group(1) or m.group(2)
    return int(val) if val and val.isdigit() else None


def _best_title_similarity(targets: list[str], cand_names: list[str]) -> tuple[int, str | None]:
    """Compare Russian/original/romaji target names against candidate names strictly."""
    if not targets or not cand_names:
        return 0, None

    best_pts = 0
    best_reason: str | None = None

    for t in targets:
        t_tokens = set(t.split())
        for c in cand_names:
            if t == c:
                return 115, "exact_title"

            c_tokens = set(c.split())
            if not t_tokens or not c_tokens:
                continue

            overlap_count = len(t_tokens & c_tokens)
            union_count = len(t_tokens | c_tokens)
            jaccard = overlap_count / union_count if union_count else 0.0
            seq_ratio = difflib.SequenceMatcher(None, t, c).ratio()

            # Substring match only gets high score when length ratio is close (avoids "One" matching "One Piece")
            shorter, longer = (t, c) if len(t) <= len(c) else (c, t)
            len_ratio = len(shorter) / max(1, len(longer))
            if len(shorter) >= 4 and shorter in longer and len_ratio >= 0.62:
                pts = int(68 + 27 * len_ratio)
                if pts > best_pts:
                    best_pts = pts
                    best_reason = "strong_substring_title"
            elif jaccard >= 0.75 or seq_ratio >= 0.86:
                pts = int(75 + 25 * max(jaccard, seq_ratio))
                if pts > best_pts:
                    best_pts = pts
                    best_reason = "high_similarity_title"
            elif jaccard >= 0.50 or seq_ratio >= 0.72:
                pts = int(42 + 28 * max(jaccard, seq_ratio))
                if pts > best_pts:
                    best_pts = pts
                    best_reason = "partial_title"
            elif overlap_count > 0 and len_ratio >= 0.45:
                pts = int(30 * jaccard)
                if pts > best_pts:
                    best_pts = pts
                    best_reason = "weak_token_overlap"

    return best_pts, best_reason


def score_release_candidate(
    *,
    target_title: str,
    target_original: str | None = None,
    target_romaji: str | None = None,
    target_year: int | None = None,
    target_content_type: str = "SERIES",  # MOVIE | SERIES
    target_content_kind: str = "ANIME",
    target_episodes_count: int | None = None,
    target_season_number: int | None = None,
    target_external_ids: dict[str, Any] | None = None,
    cand_title: str = "",
    cand_original: str | None = None,
    cand_alt_names: list[str] | None = None,
    cand_year: int | None = None,
    cand_type: str | None = None,
    cand_episodes_count: int | None = None,
    cand_external_ids: dict[str, Any] | None = None,
    cand_info: str | None = None,
) -> tuple[int, float, list[str]]:
    """Compute a deterministic match score & confidence [0..1] for a provider release candidate.

    Returns (score, confidence, matched_by_reasons).
    A negative or low score (< MIN_AUTO_MATCH_SCORE) means the candidate MUST NOT be auto-selected.
    """
    score = 0
    reasons: list[str] = []
    t_ext = target_external_ids or {}
    c_ext = cand_external_ids or {}

    # 1. Cross-ID exact verification (highest authority)
    strong_id_hit = False
    strong_id_conflict = False
    for id_key, bonus in (
        ("imdb_id", 240),
        ("shikimori_id", 240),
        ("mal_id", 230),
        ("tmdb_id", 220),
        ("kp_id", 220),
    ):
        tv = t_ext.get(id_key)
        cv = c_ext.get(id_key)
        if tv is not None and cv is not None and str(tv).strip() and str(cv).strip():
            if str(tv).strip().casefold() == str(cv).strip().casefold():
                score += bonus
                reasons.append(f"id:{id_key}")
                strong_id_hit = True
            else:
                score -= 220
                reasons.append(f"id_mismatch:{id_key}")
                strong_id_conflict = True

    if strong_id_conflict and not strong_id_hit:
        return score, 0.0, reasons

    # 2. Normalized title similarity (Russian + Original + Romaji)
    targets = [
        normalize_match_text(t)
        for t in (target_title, target_original, target_romaji)
        if t and str(t).strip()
    ]
    targets = [t for t in dict.fromkeys(targets) if t]

    raw_cands = [cand_title, cand_original or "", *(cand_alt_names or [])]
    cand_names = [normalize_match_text(n) for n in raw_cands if n and str(n).strip()]
    cand_names = [n for n in dict.fromkeys(cand_names) if n]

    title_pts, title_reason = _best_title_similarity(targets, cand_names)
    if title_pts < 50 and cand_info:
        norm_info = normalize_match_text(cand_info)
        for t_norm in targets:
            if len(t_norm) >= 4 and t_norm in norm_info:
                title_pts = max(title_pts, 48)
                title_reason = title_reason or "info_substring"

    score += title_pts
    if title_reason:
        reasons.append(title_reason)

    # Penalize completely unrelated titles unless cross-ID matched
    if not strong_id_hit and title_pts < 30:
        score -= 75
        reasons.append("title_mismatch")

    # 3. Release year check (±1 year allowed; distant years heavily penalized)
    eff_cand_year = cand_year
    if eff_cand_year is None:
        eff_cand_year = extract_year_from_text(cand_info) or extract_year_from_text(cand_title)
    if target_year and target_year > 1800 and eff_cand_year and eff_cand_year > 1800:
        diff = abs(int(eff_cand_year) - int(target_year))
        if diff == 0:
            score += 55
            reasons.append("exact_year")
        elif diff == 1:
            score += 25
            reasons.append("year_plus_minus_1")
        elif diff == 2:
            score -= 20
            reasons.append("year_off_2")
        else:
            score -= 70
            reasons.append(f"year_mismatch_{diff}y")

    # 4. Content type match (TV vs MOVIE vs OVA vs SPECIAL)
    target_norm_type = normalize_release_type(None, fallback_content_type=target_content_type)
    cand_norm_type = normalize_release_type(cand_type)
    if target_norm_type and cand_norm_type:
        if target_norm_type == cand_norm_type:
            score += 30
            reasons.append(f"type:{cand_norm_type}")
        elif cand_norm_type in ("OVA", "SPECIAL") and target_norm_type in ("TV", "MOVIE"):
            # Prevent OVA/Special/Recap stealing main TV/Movie release
            score -= 55
            reasons.append(f"type_mismatch:{cand_norm_type}")
        else:
            score -= 45
            reasons.append(f"type_mismatch:{cand_norm_type}")

    # 5. Season number sanity check (prevents Season 1 card matching Season 2 release or vice versa)
    target_season_hint = _extract_season_number(target_title) or _extract_season_number(target_original)
    if target_season_hint is None and target_season_number and target_season_number > 1:
        target_season_hint = target_season_number
    cand_season_hint = _extract_season_number(cand_title) or _extract_season_number(cand_original)
    if target_season_hint is not None and cand_season_hint is not None:
        if target_season_hint == cand_season_hint:
            score += 20
            reasons.append(f"season:{cand_season_hint}")
        else:
            score -= 45
            reasons.append(f"season_mismatch:{cand_season_hint}")
    elif target_season_hint is None and cand_season_hint is not None and cand_season_hint > 1:
        # Target appears to be base/S1 title, candidate explicitly says Season 2/3
        score -= 25
        reasons.append(f"unexpected_season:{cand_season_hint}")

    # 6. Episode count comparison (helps distinguish Movies/OVAs/short specials vs 12/24-ep seasons)
    if (
        target_episodes_count is not None
        and target_episodes_count > 1
        and cand_episodes_count is not None
        and cand_episodes_count > 0
    ):
        ep_diff = abs(int(cand_episodes_count) - int(target_episodes_count))
        ep_ratio = min(cand_episodes_count, target_episodes_count) / max(
            cand_episodes_count, target_episodes_count
        )
        if ep_diff == 0:
            score += 25
            reasons.append("exact_episodes")
        elif ep_ratio >= 0.75 or ep_diff <= 2:
            score += 12
            reasons.append("close_episodes")
        elif cand_episodes_count <= 2 and target_episodes_count >= 10:
            score -= 35
            reasons.append("episodes_too_few")

    # 7. Dorama region bonus when looking for Asian drama
    if target_content_kind == "DORAMA" and cand_info:
        low_info = cand_info.casefold()
        if any(k in low_info for k in ("корея", "япония", "китай", "тайланд", "дорам", "dorama")):
            score += 12
            reasons.append("dorama_origin")

    # Compute normalized confidence in [0.0, 1.0]
    if strong_id_hit:
        confidence = min(1.0, 0.88 + max(0, title_pts) / 1000.0)
    else:
        # Max non-ID score is ~245 (115 title + 55 year + 30 type + 25 eps + 20 season)
        confidence = max(0.0, min(1.0, score / 200.0))
        if title_pts < 45:
            confidence = min(confidence, 0.45)

    return score, round(confidence, 3), reasons
