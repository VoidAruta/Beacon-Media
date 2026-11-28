"""Web Curator API for proxy profiles CRUD and live connectivity testing."""
from __future__ import annotations

import secrets
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.api.web_v1.auth import require_web_auth
from app.core.errors import ApiError
from app.core.proxy_router import (
    mask_proxy_url,
    test_proxy_connection,
    validate_proxy_url,
)
from app.core.time_utils import now_iso

router = APIRouter(
    prefix="/api/web/v1/network",
    tags=["web-network"],
    dependencies=[Depends(require_web_auth)],
)


class ProxyProfileCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    proxy_url: str = Field(min_length=8, max_length=512)
    is_default: bool = False


class ProxyProfileUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    proxy_url: str | None = Field(default=None, min_length=8, max_length=512)
    is_default: bool | None = None


class ProxyTestRequest(BaseModel):
    proxy_id: str | None = None
    proxy_url: str | None = None
    timeout_sec: float = Field(default=6.0, ge=1.0, le=20.0)


def _serialize_proxy_row(row: Any) -> dict[str, Any]:
    raw_url = str(row["proxy_url"] or "")
    parsed = urlparse(raw_url)
    has_auth = bool(parsed.username or parsed.password)
    masked = mask_proxy_url(raw_url)
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "proxy_url": masked,
        "proxy_url_masked": masked,
        "scheme": (parsed.scheme or "").lower(),
        "has_auth": has_auth,
        "is_default": bool(int(row["is_default"] or 0)),
        "created_at": str(row["created_at"]),
    }


async def _invalidate_proxy_pool(request: Request) -> None:
    manager = getattr(request.app.state, "proxy_manager", None)
    if manager is not None:
        await manager.invalidate_all()


@router.get("/proxies")
async def list_proxy_profiles(request: Request) -> dict[str, Any]:
    db = request.app.state.db
    rows = await db.fetchall(
        """
        SELECT id, name, proxy_url, is_default, created_at
        FROM proxy_profiles
        ORDER BY is_default DESC, created_at ASC
        """
    )
    return {"items": [_serialize_proxy_row(r) for r in rows]}


@router.post("/proxies", status_code=201)
async def create_proxy_profile(
    body: ProxyProfileCreateRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    cleaned_url = validate_proxy_url(body.proxy_url)
    name = body.name.strip()
    if not name:
        raise ApiError(400, "INVALID_PROXY_NAME", "Укажите название прокси-профиля")

    proxy_id = f"px_{secrets.token_hex(6)}"
    now = now_iso()

    if body.is_default:
        await db.execute("UPDATE proxy_profiles SET is_default = 0 WHERE is_default = 1")

    await db.execute(
        """
        INSERT INTO proxy_profiles (id, name, proxy_url, is_default, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (proxy_id, name, cleaned_url, 1 if body.is_default else 0, now),
    )
    await _invalidate_proxy_pool(request)
    row = await db.fetchone("SELECT * FROM proxy_profiles WHERE id = ?", (proxy_id,))
    return {"proxy": _serialize_proxy_row(row)}


@router.patch("/proxies/{proxy_id}")
async def update_proxy_profile(
    proxy_id: str,
    body: ProxyProfileUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    existing = await db.fetchone("SELECT * FROM proxy_profiles WHERE id = ?", (proxy_id,))
    if existing is None:
        raise ApiError(404, "PROXY_NOT_FOUND", f"Прокси-профиль '{proxy_id}' не найден")

    new_name = str(existing["name"])
    if body.name is not None:
        cleaned_name = body.name.strip()
        if not cleaned_name:
            raise ApiError(400, "INVALID_PROXY_NAME", "Название прокси-профиля не может быть пустым")
        new_name = cleaned_name

    new_url = str(existing["proxy_url"])
    if body.proxy_url is not None:
        new_url = validate_proxy_url(body.proxy_url)

    new_default = bool(int(existing["is_default"] or 0))
    if body.is_default is not None:
        new_default = bool(body.is_default)
        if new_default:
            await db.execute(
                "UPDATE proxy_profiles SET is_default = 0 WHERE id != ?",
                (proxy_id,),
            )

    await db.execute(
        """
        UPDATE proxy_profiles
        SET name = ?, proxy_url = ?, is_default = ?
        WHERE id = ?
        """,
        (new_name, new_url, 1 if new_default else 0, proxy_id),
    )
    await _invalidate_proxy_pool(request)
    row = await db.fetchone("SELECT * FROM proxy_profiles WHERE id = ?", (proxy_id,))
    return {"proxy": _serialize_proxy_row(row)}


@router.delete("/proxies/{proxy_id}")
async def delete_proxy_profile(proxy_id: str, request: Request) -> dict[str, Any]:
    db = request.app.state.db
    existing = await db.fetchone("SELECT id FROM proxy_profiles WHERE id = ?", (proxy_id,))
    if existing is None:
        raise ApiError(404, "PROXY_NOT_FOUND", f"Прокси-профиль '{proxy_id}' не найден")

    await db.execute(
        "UPDATE sources SET proxy_profile_id = NULL WHERE proxy_profile_id = ?",
        (proxy_id,),
    )
    await db.execute("DELETE FROM proxy_profiles WHERE id = ?", (proxy_id,))
    await _invalidate_proxy_pool(request)
    return {"deleted": True, "id": proxy_id}


@router.post("/proxies/test")
async def test_proxy_profile_endpoint(
    body: ProxyTestRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.db
    target_url = (body.proxy_url or "").strip()
    if not target_url and body.proxy_id:
        row = await db.fetchone(
            "SELECT proxy_url FROM proxy_profiles WHERE id = ?",
            (body.proxy_id.strip(),),
        )
        if row is None:
            raise ApiError(404, "PROXY_NOT_FOUND", f"Прокси-профиль '{body.proxy_id}' не найден")
        target_url = str(row["proxy_url"] or "").strip()

    if not target_url:
        raise ApiError(400, "INVALID_PROXY_URL", "Передайте proxy_id или proxy_url для проверки")

    result = await test_proxy_connection(target_url, timeout_sec=body.timeout_sec)
    return result
