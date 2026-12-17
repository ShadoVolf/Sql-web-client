"""REST API системы: монитор ресурсов сервера (Этап 12).

Снимок метрик (CPU, память, диск, процесс) с историей для графиков
веб-интерфейса «Монитор ресурсов». Доступен любой вошедшей роли:
мониторинг - операционная информация без изменения данных.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Query

from app.services.resource_monitor import RESOURCE_MONITOR

router = APIRouter(prefix="/api/system", tags=["system"])


@router.get("/resources")
async def api_system_resources(
    points: int = Query(default=60, ge=1, le=300, description="Сколько последних точек вернуть"),
) -> dict:
    """Снимок ресурсов: текущая выборка, история и информация о хосте.

    История накапливается фоновым потоком (resource_monitor_interval_seconds);
    параметр points ограничивает объем передаваемой истории для графика.
    """
    snapshot = await asyncio.to_thread(RESOURCE_MONITOR.snapshot)
    history = snapshot.get("history", [])
    if points and len(history) > points:
        history = history[-points:]
    return {
        "current": snapshot.get("current", {}),
        "history": history,
        "host": snapshot.get("host", {}),
    }
