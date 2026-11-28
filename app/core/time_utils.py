"""UTC ISO-8601 time formatting and Android TV clock-skew normalization."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


MIN_VALID_CLIENT_DT = datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return to_iso_utc(utc_now())  # type: ignore[return-value]


def parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_client_timestamp(
    client_ts: str | None,
    server_now: datetime | None = None,
) -> tuple[datetime, bool]:
    """Apply BACKEND_CONTRACT.md §6.3 clock-skew rule.

    If client_timestamp is missing, unparseable, or < 2025-01-01T00:00:00Z
    (typical Android TV without RTC battery after power loss), substitute server_time.
    Returns (normalized_datetime, was_corrected).
    """
    now = server_now or utc_now()
    parsed = parse_iso_utc(client_ts)
    if parsed is None or parsed < MIN_VALID_CLIENT_DT:
        return now, True
    # Also guard against extreme future drift (> 24h ahead of server)
    if parsed > now + timedelta(hours=24):
        return now, True
    return parsed, False


def format_mmss(seconds: int) -> str:
    secs = max(0, int(seconds))
    hours, rem = divmod(secs, 3600)
    minutes, sec = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{sec:02d}"
    return f"{minutes:02d}:{sec:02d}"
