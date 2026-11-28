"""Aggregated /api/web/v1/* router."""
from __future__ import annotations

from fastapi import APIRouter

from app.api.web_v1.auth import router as auth_router
from app.api.web_v1.cache import router as cache_router
from app.api.web_v1.cinema import router as cinema_router
from app.api.web_v1.curator import router as curator_router

web_v1_router = APIRouter()
web_v1_router.include_router(auth_router)
web_v1_router.include_router(cache_router)
web_v1_router.include_router(curator_router)
web_v1_router.include_router(cinema_router)
