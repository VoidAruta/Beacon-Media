"""Optional CURATOR_PIN authentication with constant-time compare & signed HttpOnly cookies."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field

from app.core.beacon_bridge import beacon_bridge
from app.core.errors import ApiError

router = APIRouter(prefix="/api/web/v1/auth", tags=["web-auth"])

COOKIE_NAME = "beacon_web_session"
SESSION_TTL_SEC = 30 * 24 * 3600  # 30 days
_SESSION_SIGNING_KEY = secrets.token_bytes(32)


def _configured_pin() -> str | None:
    pin = beacon_bridge.get_secret("CURATOR_PIN")
    if pin is None:
        return None
    cleaned = pin.strip()
    return cleaned if cleaned else None


def _sign_session(pin: str, issued_ts: int) -> str:
    # Bind signature to current PIN hash so changing CURATOR_PIN immediately invalidates old cookies
    pin_digest = hashlib.sha256(pin.encode("utf-8")).hexdigest()[:16]
    payload = f"{issued_ts}.{pin_digest}"
    mac = hmac.new(_SESSION_SIGNING_KEY, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{mac}"


def _verify_session_cookie(cookie_val: str | None, expected_pin: str) -> bool:
    if not cookie_val:
        return False
    parts = cookie_val.split(".")
    if len(parts) != 3:
        return False
    ts_str, _pin_hash, _mac = parts
    try:
        issued_ts = int(ts_str)
    except ValueError:
        return False
    now_ts = int(time.time())
    if issued_ts > now_ts + 60 or (now_ts - issued_ts) > SESSION_TTL_SEC:
        return False
    expected = _sign_session(expected_pin, issued_ts)
    return hmac.compare_digest(cookie_val.encode("utf-8"), expected.encode("utf-8"))


def _verify_csrf_for_cookie_mutation(request: Request) -> None:
    """When cookie-authenticated, verify Origin/Host match or X-Requested-With on mutations."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    if request.headers.get("x-requested-with"):
        return
    origin = request.headers.get("origin")
    if not origin:
        # Same-origin non-browser / test client requests without Origin are permitted
        return
    req_host = (
        request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    ).strip().lower()
    origin_host = (urlparse(origin).netloc or "").strip().lower()
    if req_host and origin_host and req_host != origin_host:
        raise ApiError(403, "CSRF_ORIGIN_MISMATCH", "Cross-origin mutation rejected")


async def require_web_auth(request: Request) -> None:
    """FastAPI dependency: no-op when CURATOR_PIN is unset; enforces signed cookie when set."""
    pin = _configured_pin()
    if not pin:
        return
    cookie_val = request.cookies.get(COOKIE_NAME)
    if not _verify_session_cookie(cookie_val, pin):
        raise ApiError(
            401,
            "WEB_AUTH_REQUIRED",
            "Требуется PIN-код куратора для доступа к веб-интерфейсу",
        )
    _verify_csrf_for_cookie_mutation(request)


def sign_media_access_token(episode_id: str, ttl_sec: int = 12 * 3600) -> str:
    """Create a short-lived HMAC token allowing TV/HTML5 players to stream cached episodes safely."""
    exp = int(time.time()) + max(60, ttl_sec)
    payload = f"cache:{episode_id}:{exp}"
    mac = hmac.new(_SESSION_SIGNING_KEY, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{exp}.{mac}"


def verify_media_access_token(episode_id: str, token: str | None) -> bool:
    if not token or "." not in token:
        return False
    exp_str, mac = token.split(".", 1)
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if int(time.time()) > exp:
        return False
    payload = f"cache:{episode_id}:{exp}"
    expected = hmac.new(_SESSION_SIGNING_KEY, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac.encode("utf-8"), expected.encode("utf-8"))


async def is_media_request_authorized(request: Request) -> bool:
    """Allow cached media playback for valid web session, signed media token, or registered TV device."""
    pin = _configured_pin()
    if not pin:
        return True
    if _verify_session_cookie(request.cookies.get(COOKIE_NAME), pin):
        return True
    episode_id = str(request.path_params.get("episode_id") or "")
    token = request.query_params.get("token")
    if episode_id and verify_media_access_token(episode_id, token):
        return True
    dev_id = (request.headers.get("x-device-id") or "").strip()
    dev_tok = (request.headers.get("x-device-token") or "").strip()
    if dev_id and dev_tok and hasattr(request.app.state, "db"):
        row = await request.app.state.db.fetchone(
            "SELECT token_hash FROM devices WHERE device_id = ?",
            (dev_id,),
        )
        if row is not None:
            digest = hashlib.sha256(dev_tok.encode("utf-8")).hexdigest()
            if hmac.compare_digest(digest.encode("utf-8"), str(row["token_hash"]).encode("utf-8")):
                return True
    return False


class PinLoginRequest(BaseModel):
    pin: str = Field(min_length=1, max_length=64)


@router.get("/status")
async def auth_status(request: Request) -> dict[str, Any]:
    pin = _configured_pin()
    if not pin:
        return {"pin_required": False, "authenticated": True}
    authenticated = _verify_session_cookie(request.cookies.get(COOKIE_NAME), pin)
    return {"pin_required": True, "authenticated": authenticated}


@router.post("/login")
async def auth_login(
    body: PinLoginRequest, request: Request, response: Response
) -> dict[str, Any]:
    pin = _configured_pin()
    if not pin:
        return {"pin_required": False, "authenticated": True}

    if not hmac.compare_digest(body.pin.strip().encode("utf-8"), pin.encode("utf-8")):
        raise ApiError(401, "INVALID_PIN", "Неверный PIN-код")

    token = _sign_session(pin, int(time.time()))
    is_https = (
        request.url.scheme == "https"
        or (request.headers.get("x-forwarded-proto") or "").lower() == "https"
    )
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SEC,
        httponly=True,
        secure=is_https,
        samesite="none" if is_https else "lax",
        path="/",
    )
    return {"pin_required": True, "authenticated": True}


@router.post("/logout")
async def auth_logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return {"authenticated": False, "pin_required": _configured_pin() is not None}
