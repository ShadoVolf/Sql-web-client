"""REST API дашборда мониторинга: метрики серверов, доступа, заданий, синхронизаций (P7.3)."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter

from app.services.dashboard import get_dashboard_data

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


@router.get("")
async def api_dashboard() -> dict[str, Any]:
    """Все метрики дашборда одним ответом: статусы, время доступа, задания, ошибки."""
    return await asyncio.to_thread(get_dashboard_data)
