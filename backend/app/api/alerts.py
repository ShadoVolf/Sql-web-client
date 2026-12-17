"""REST API интеграции с Rocket.Chat: настройки, тест, статистика (Этап 12).

Настройки хранятся в app_settings (служебная БД) и действуют сразу во всех
воркерах; токен в ответах маскируется, а при сохранении пустого значения -
удаляется (возвращая хранилище к значению по умолчанию). Изменение настроек
и тест доставки доступны только администратору.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.api.deps import require_admin
from app.core.config import get_settings
from app.services.alerts import ALERT_CLIENT, AlertSettings, check_server_availability
from app.services.app_settings import (
    ALERT_SETTING_KEYS,
    load_alert_settings,
    masked_view,
    set_settings,
)
from app.services.audit import log_operation, resolve_request_user

router = APIRouter(prefix="/api/alerts", tags=["alerts"])


class AlertSettingsPayload(BaseModel):
    """Форма настроек Rocket.Chat (страница «Настройки»)."""

    enabled: bool = Field(default=False)
    mode: str = Field(default="webhook", description="webhook | alert_server")
    url: str = Field(default="", max_length=1000)
    token: str = Field(default="", max_length=500)
    channel: str = Field(default="", max_length=200)
    source: str = Field(default="sql-web-client", max_length=200)
    min_level: str = Field(default="error", description="info | warning | error | critical")
    categories: str = Field(
        default="all",
        description="Типы ошибок для отправки: 'all' или список через запятую",
    )
    dedup_seconds: int = Field(default=60, ge=0, le=86400)
    rate_limit_per_minute: int = Field(default=30, ge=0, le=600)
    timeout_seconds: float = Field(default=5.0, ge=1.0, le=60.0)
    retries: int = Field(default=2, ge=0, le=5)


class AlertTestRequest(BaseModel):
    """Параметры тестового сообщения."""

    level: str = Field(default="info", description="info | warning | error | critical")


class AlertCheckRequest(BaseModel):
    """Параметры проверки доступности сервера чата (задача 9).

    Пустые поля берутся из сохраненных настроек - так можно проверить
    уже настроенный сервер; заполненные (из формы, до сохранения) -
    проверяют новый адрес.
    """

    mode: str = Field(default="", description="webhook | alert_server; пусто - из настроек")
    url: str = Field(default="", max_length=1000, description="пусто - URL из настроек")
    token: str = Field(default="", max_length=500)
    timeout_seconds: float = Field(default=5.0, ge=1.0, le=60.0)


def _defaults_from_config() -> dict[str, str]:
    """Значения config.ini [alerts] как база для app_settings."""
    settings = get_settings()
    return {
        "alerts.enabled": "true" if getattr(settings, "alerts_enabled", False) else "false",
        "alerts.mode": getattr(settings, "alerts_mode", "webhook"),
        "alerts.url": getattr(settings, "alerts_url", ""),
        "alerts.token": getattr(settings, "alerts_token", ""),
        "alerts.source": getattr(settings, "alerts_source", "sql-web-client"),
        "alerts.min_level": getattr(settings, "alerts_min_level", "error"),
        "alerts.categories": getattr(settings, "alerts_categories", "all"),
        "alerts.channel": getattr(settings, "alerts_channel", ""),
        "alerts.dedup_seconds": str(getattr(settings, "alerts_dedup_seconds", 60)),
        "alerts.rate_limit_per_minute": str(getattr(settings, "alerts_rate_limit_per_minute", 30)),
        "alerts.timeout_seconds": str(getattr(settings, "alerts_timeout_seconds", 5)),
        "alerts.retries": str(getattr(settings, "alerts_retries", 2)),
    }


def _apply_to_client() -> None:
    """Пересобирает снимок настроек клиента после сохранения формы."""
    values = load_alert_settings(_defaults_from_config())
    ALERT_CLIENT.reload(AlertSettings(values))


@router.get("/settings")
async def api_get_alert_settings() -> dict[str, Any]:
    """Настройки интеграции (токен маскируется)."""
    values = load_alert_settings(_defaults_from_config())
    masked = masked_view(values)
    return {
        "enabled": str(masked.get("alerts.enabled", "false")).lower() in ("1", "true", "yes", "on"),
        "mode": masked.get("alerts.mode", "webhook"),
        "url": masked.get("alerts.url", ""),
        "token_set": bool(values.get("alerts.token")),
        "channel": masked.get("alerts.channel", ""),
        "source": masked.get("alerts.source", ""),
        "min_level": masked.get("alerts.min_level", "error"),
        "categories": masked.get("alerts.categories", "all"),
        "dedup_seconds": int(float(masked.get("alerts.dedup_seconds", 60) or 0)),
        "rate_limit_per_minute": int(float(masked.get("alerts.rate_limit_per_minute", 30) or 0)),
        "timeout_seconds": float(masked.get("alerts.timeout_seconds", 5) or 5),
        "retries": int(float(masked.get("alerts.retries", 2) or 0)),
        "known_keys": sorted(ALERT_SETTING_KEYS),
    }


@router.put("/settings", dependencies=[Depends(require_admin)])
async def api_update_alert_settings(
    payload: AlertSettingsPayload, request: Request
) -> dict[str, Any]:
    """Сохраняет настройки; действует сразу, перезапуск не нужен (Этап 12)."""
    actor = resolve_request_user(request)
    token_value = payload.token.strip()
    token_unchanged = token_value == "******"
    updates: dict[str, str] = {
        "alerts.enabled": "true" if payload.enabled else "false",
        "alerts.mode": payload.mode if payload.mode in ("webhook", "alert_server") else "webhook",
        "alerts.url": payload.url.strip(),
        "alerts.channel": payload.channel.strip(),
        "alerts.source": payload.source.strip() or "sql-web-client",
        "alerts.min_level": (
            payload.min_level
            if payload.min_level in ("info", "warning", "error", "critical")
            else "error"
        ),
        "alerts.categories": payload.categories.strip() or "all",
        "alerts.dedup_seconds": str(payload.dedup_seconds),
        "alerts.rate_limit_per_minute": str(payload.rate_limit_per_minute),
        "alerts.timeout_seconds": str(payload.timeout_seconds),
        "alerts.retries": str(payload.retries),
    }
    # Маска «******» означает «токен не меняли»: пустое значение удалило бы
    # сохраненный токен, поэтому ключ пропускается
    if token_value and not token_unchanged:
        updates["alerts.token"] = token_value
    await asyncio.to_thread(set_settings, updates, user=actor)
    _apply_to_client()
    log_operation(
        user=actor,
        connection_id=None,
        action="alert_settings_update",
        object_name="rocket.chat",
        details={"enabled": payload.enabled, "mode": payload.mode},
    )
    return await api_get_alert_settings()


@router.post("/test", dependencies=[Depends(require_admin)])
async def api_test_alert(
    request: Request, payload: AlertTestRequest | None = None
) -> dict[str, Any]:
    """Синхронное тестовое сообщение в Rocket.Chat (кнопка «Проверить»)."""
    actor = resolve_request_user(request)
    level = (
        payload.level
        if payload is not None and payload.level in ("info", "warning", "error", "critical")
        else "info"
    )
    result = await asyncio.to_thread(ALERT_CLIENT.send_test, level)
    log_operation(
        user=actor,
        connection_id=None,
        action="alert_test",
        object_name="rocket.chat",
        details={"level": level, "ok": result.get("ok")},
    )
    return result


@router.post("/check", dependencies=[Depends(require_admin)])
async def api_check_alert_server(
    request: Request, payload: AlertCheckRequest | None = None
) -> dict[str, Any]:
    """Проверка доступности сервера чата (задача 9, «Проверить доступность»).

    Проверяет адрес из формы (до сохранения) либо сохраненные настройки.
    Доступность = любой HTTP-ответ (включая 4xx/5xx); сообщение в чат
    не отправляется.
    """
    actor = resolve_request_user(request)
    payload = payload or AlertCheckRequest()
    values = load_alert_settings(_defaults_from_config())
    mode = (
        payload.mode
        if payload.mode in ("webhook", "alert_server")
        else str(values.get("alerts.mode", "webhook"))
    )
    url = payload.url.strip() or str(values.get("alerts.url", "")).strip()
    token = payload.token.strip()
    if not token or token == "******":
        token = str(values.get("alerts.token", "")).strip()
    result = await asyncio.to_thread(
        check_server_availability,
        url,
        mode=mode,
        timeout=payload.timeout_seconds,
        token=token,
    )
    log_operation(
        user=actor,
        connection_id=None,
        action="alert_server_check",
        object_name="rocket.chat",
        details={
            "mode": mode,
            "reachable": result.get("reachable"),
            "status": result.get("status"),
        },
    )
    return result


@router.get("/stats", dependencies=[Depends(require_admin)])
async def api_alert_stats() -> dict[str, Any]:
    """Счетчики доставки: отправлено, сбои, дедуп, лимит, очередь."""
    return await asyncio.to_thread(ALERT_CLIENT.stats)
