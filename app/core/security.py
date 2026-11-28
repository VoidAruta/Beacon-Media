"""Device & profile header verification for /api/v1/ and /ws/v1/."""
from __future__ import annotations

import hmac
import logging
import secrets
from collections import deque
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, Header, Request

from app.core.beacon_bridge import beacon_bridge
from app.core.errors import ApiError
from app.core.time_utils import now_iso
from app.db.connection import Database

logger = logging.getLogger("beacon.auth")


def record_auth_failure(
    app: Any,
    *,
    client_ip: str,
    path: str,
    code: str,
    device_id: str | None = None,
    has_token: bool = False,
    profile_id: str | None = None,
    client_version: str | None = None,
) -> None:
    """Log and remember recent unpaired/invalid device attempts without leaking tokens."""
    state = getattr(app, "state", None)
    if state is None:
        return
    buf = getattr(state, "recent_auth_failures", None)
    if buf is None:
        buf = deque(maxlen=15)
        state.recent_auth_failures = buf

    entry = {
        "ts": now_iso(),
        "client_ip": client_ip,
        "path": path,
        "code": code,
        "device_id": device_id,
        "has_token": has_token,
        "profile_id": profile_id,
        "client_version": client_version,
    }
    buf.appendleft(entry)
    logger.info(
        "Device auth rejected (%s) from %s on %s: device_id=%s has_token=%s profile_id=%s client_version=%s",
        code,
        client_ip,
        path,
        device_id or "-",
        has_token,
        profile_id or "-",
        client_version or "-",
    )
    ws_manager = getattr(state, "ws_manager", None)
    if ws_manager is not None and hasattr(ws_manager, "publish_curator_event"):
        ws_manager.publish_curator_event("auth_failure", entry)


def clear_auth_failures(app: Any, *, device_id: str | None = None, client_ip: str | None = None) -> None:
    state = getattr(app, "state", None)
    if state is None:
        return
    buf = getattr(state, "recent_auth_failures", None)
    if not buf:
        return
    kept = [
        item
        for item in buf
        if not (
            (device_id and item.get("device_id") == device_id)
            or (client_ip and item.get("client_ip") == client_ip)
        )
    ]
    buf.clear()
    buf.extend(kept)


def get_recent_auth_failures(app: Any) -> list[dict[str, Any]]:
    state = getattr(app, "state", None)
    if state is None:
        return []
    buf = getattr(state, "recent_auth_failures", None)
    return list(buf) if buf else []


def generate_device_token() -> str:
    return f"bcn_dev_{secrets.token_hex(16)}"


def is_pairing_required() -> bool:
    pin = beacon_bridge.secret("PAIRING_PIN")
    return bool(pin and pin.strip())


def verify_pairing_pin(supplied_pin: str | None) -> bool:
    expected = beacon_bridge.secret("PAIRING_PIN")
    if not expected or not expected.strip():
        return True
    if not supplied_pin:
        return False
    return hmac.compare_digest(expected.strip(), supplied_pin.strip())


def parse_capabilities(header_value: str | None) -> dict[str, str]:
    """Parse X-Client-Capabilities like 'codec=avc;max_h=1080;webp=1;audio=aac2'."""
    result: dict[str, str] = {}
    if not header_value:
        return result
    for chunk in header_value.split(";"):
        chunk = chunk.strip()
        if "=" in chunk:
            k, v = chunk.split("=", 1)
            k = k.strip().lower()
            v = v.strip().lower()
            if k:
                result[k] = v
    return result


@dataclass
class DeviceContext:
    device_id: str
    profile_id: str
    client_version: str
    capabilities: dict[str, str]
    profile: dict[str, Any]


def get_db(request: Request) -> Database:
    return request.app.state.db


async def verify_device_token(
    db: Database,
    device_id: str,
    device_token: str | None,
) -> dict[str, Any] | None:
    if not device_id or not device_token:
        return None
    row = await db.fetchone(
        "SELECT device_id, device_token, profile_id, device_name FROM devices WHERE device_id = ?",
        (device_id,),
    )
    if row is None:
        return None
    stored_token = str(row["device_token"])
    if not hmac.compare_digest(stored_token, device_token):
        return None
    return dict(row)


async def require_device_context(
    request: Request,
    x_device_id: str | None = Header(default=None, alias="X-Device-Id"),
    x_device_token: str | None = Header(default=None, alias="X-Device-Token"),
    x_profile_id: str | None = Header(default=None, alias="X-Profile-Id"),
    x_client_version: str | None = Header(default=None, alias="X-Client-Version"),
    x_client_capabilities: str | None = Header(
        default=None, alias="X-Client-Capabilities"
    ),
    db: Database = Depends(get_db),
) -> DeviceContext:
    client_ip = request.client.host if request.client else "unknown"
    req_path = request.url.path

    if not x_device_id or not x_device_token:
        record_auth_failure(
            request.app,
            client_ip=client_ip,
            path=req_path,
            code="UNAUTHORIZED",
            device_id=x_device_id,
            has_token=bool(x_device_token),
            profile_id=x_profile_id,
            client_version=x_client_version,
        )
        raise ApiError(
            status_code=401,
            code="UNAUTHORIZED",
            message="Missing X-Device-Id or X-Device-Token header",
            retryable=False,
        )
    if not x_profile_id:
        record_auth_failure(
            request.app,
            client_ip=client_ip,
            path=req_path,
            code="MISSING_PROFILE_HEADER",
            device_id=x_device_id,
            has_token=True,
            profile_id=None,
            client_version=x_client_version,
        )
        raise ApiError(
            status_code=400,
            code="MISSING_PROFILE_HEADER",
            message="Missing required X-Profile-Id header",
            retryable=False,
        )
    if not x_client_version:
        record_auth_failure(
            request.app,
            client_ip=client_ip,
            path=req_path,
            code="MISSING_VERSION_HEADER",
            device_id=x_device_id,
            has_token=True,
            profile_id=x_profile_id,
            client_version=None,
        )
        raise ApiError(
            status_code=400,
            code="MISSING_VERSION_HEADER",
            message="Missing required X-Client-Version header",
            retryable=False,
        )

    device = await verify_device_token(db, x_device_id, x_device_token)
    if device is None:
        record_auth_failure(
            request.app,
            client_ip=client_ip,
            path=req_path,
            code="INVALID_DEVICE_TOKEN",
            device_id=x_device_id,
            has_token=True,
            profile_id=x_profile_id,
            client_version=x_client_version,
        )
        raise ApiError(
            status_code=401,
            code="INVALID_DEVICE_TOKEN",
            message="Invalid X-Device-Id or X-Device-Token",
            retryable=False,
        )

    profile_row = await db.fetchone(
        "SELECT * FROM profiles WHERE profile_id = ?",
        (x_profile_id,),
    )
    if profile_row is None:
        record_auth_failure(
            request.app,
            client_ip=client_ip,
            path=req_path,
            code="PROFILE_NOT_FOUND",
            device_id=x_device_id,
            has_token=True,
            profile_id=x_profile_id,
            client_version=x_client_version,
        )
        raise ApiError(
            status_code=404,
            code="PROFILE_NOT_FOUND",
            message=f"Profile '{x_profile_id}' not found",
            retryable=False,
        )

    # Touch device metadata asynchronously on active request
    now = now_iso()
    await db.execute(
        """
        UPDATE devices
        SET client_version = ?,
            client_capabilities = COALESCE(?, client_capabilities),
            last_seen_at = ?,
            updated_at = ?
        WHERE device_id = ?
        """,
        (x_client_version, x_client_capabilities, now, now, x_device_id),
    )

    return DeviceContext(
        device_id=x_device_id,
        profile_id=x_profile_id,
        client_version=x_client_version,
        capabilities=parse_capabilities(x_client_capabilities),
        profile=dict(profile_row),
    )
