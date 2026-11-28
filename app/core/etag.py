"""ETag / If-None-Match helpers for 304 Not Modified responses."""
from __future__ import annotations

from fastapi import Request, Response


def format_etag(version_tag: str) -> str:
    clean = version_tag.strip().strip('"')
    return f'"{clean}"'


def etag_matches(request: Request, version_tag: str) -> bool:
    raw = request.headers.get("if-none-match")
    if not raw:
        return False
    expected = format_etag(version_tag)
    candidates = [part.strip() for part in raw.split(",")]
    for candidate in candidates:
        if candidate == "*":
            return True
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        if candidate == expected or candidate.strip('"') == version_tag.strip('"'):
            return True
    return False


def not_modified_response(version_tag: str) -> Response:
    return Response(
        status_code=304,
        headers={
            "ETag": format_etag(version_tag),
            "Cache-Control": "private, must-revalidate",
        },
    )
