"""Static WebP media serving with strict path confinement and immutable caching."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse

from app.core.errors import ApiError

router = APIRouter(tags=["media"])

ALLOWED_SUBDIRS = {"posters", "backdrops", "channels"}


@router.get("/media/{kind}/{filename}")
async def serve_media_file(kind: str, filename: str, request: Request) -> FileResponse:
    if kind not in ALLOWED_SUBDIRS:
        raise ApiError(404, "MEDIA_NOT_FOUND", "Unknown media category")

    if (
        not filename
        or "/" in filename
        or "\\" in filename
        or ".." in filename
        or "\x00" in filename
    ):
        raise ApiError(400, "INVALID_FILENAME", "Invalid media filename")

    settings = request.app.state.settings
    base_dir = (settings.media_dir / kind).resolve()
    target = (base_dir / filename).resolve()

    if not target.is_relative_to(base_dir) or not target.is_file():
        raise ApiError(404, "MEDIA_NOT_FOUND", "Media asset not found")

    rel_path = f"/media/{kind}/{filename}"
    image_cache = getattr(request.app.state, "image_cache", None)
    if image_cache is not None:
        try:
            await image_cache.touch_access(request.app.state.db, rel_path)
        except Exception:
            pass

    media_type = "image/webp" if target.suffix.lower() == ".webp" else "application/octet-stream"
    return FileResponse(
        path=str(target),
        media_type=media_type,
        headers={
            "Cache-Control": "public, max-age=604800, immutable",
        },
    )
