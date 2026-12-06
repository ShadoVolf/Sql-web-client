"""Эндпоинт /api/health: версия, состояние, время работы (P0.9).

Используется внешним мониторингом и HEALTHCHECK контейнера.
"""

from time import monotonic

from fastapi import APIRouter, Request

from app.core.config import get_settings

router = APIRouter(prefix="/api", tags=["service"])


@router.get("/health")
async def health(request: Request) -> dict:
    """Состояние сервера: версия, статус, время работы в секундах."""
    settings = get_settings()
    started_at = getattr(request.app.state, "started_at", None)
    uptime_seconds = round(monotonic() - started_at, 1) if started_at else 0.0

    return {
        "status": "ok",
        "app": settings.app_name,
        "version": settings.app_version,
        "app_env": settings.app_env,
        "uptime_seconds": uptime_seconds,
    }
