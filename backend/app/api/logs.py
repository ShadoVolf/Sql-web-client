"""REST API журналов операций и ошибок: просмотр, фильтры, экспорт, ротация (P7.4-P7.6)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response

from app.api.deps import require_admin
from app.services.audit import (
    clear_error_log,
    clear_operation_log,
    count_error_log,
    count_operation_log,
    distinct_log_values,
    list_error_log,
    list_operation_log,
    log_operation,
    resolve_request_user,
)
from app.services.auth import clear_login_log, count_login_log, list_login_log
from app.services.export import export_rows_to_csv
from app.services.log_rotation import rotate_logs

router = APIRouter(prefix="/api/logs", tags=["logs"])

_DATE_PATTERN = r"^\d{4}-\d{2}-\d{2}$"

# Порядок колонок CSV-экспорта журналов (P7.5)
_OPERATION_CSV_COLUMNS = (
    "id",
    "ts",
    "user",
    "connection_id",
    "action",
    "object",
    "details",
    "rows_affected",
    "duration_ms",
    "status",
)
_ERROR_CSV_COLUMNS = (
    "id",
    "ts",
    "user",
    "connection_id",
    "source",
    "error_code",
    "message",
    "stack",
    "context",
)
_LOGIN_CSV_COLUMNS = ("id", "ts", "user", "event", "ip", "user_agent", "details")


def _csv_response(columns: tuple[str, ...], items: list[dict[str, Any]], filename: str) -> Response:
    """CSV (UTF-8 с BOM) из словарей журнала; отсутствующие значения пустые."""
    rows = [[item.get(column) for column in columns] for item in items]
    content = export_rows_to_csv(list(columns), rows)
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _export_filename(prefix: str) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    return f"{prefix}_{stamp}.csv"


@router.get("/operations")
async def api_list_operation_log(
    user: str | None = Query(default=None),
    connection_id: int | None = Query(default=None, ge=1),
    action: str | None = Query(default=None),
    log_status: str | None = Query(default=None, alias="status", pattern="^(ok|error)$"),
    date_from: str | None = Query(default=None, pattern=_DATE_PATTERN),
    date_to: str | None = Query(default=None, pattern=_DATE_PATTERN),
    limit: int = Query(default=50, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Записи журнала операций с фильтрами по пользователю, подключению, типу, периоду."""
    items = await asyncio.to_thread(
        list_operation_log,
        connection_id=connection_id,
        action=action,
        user=user,
        status=log_status,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
    )
    total = await asyncio.to_thread(
        count_operation_log,
        connection_id=connection_id,
        action=action,
        user=user,
        status=log_status,
        date_from=date_from,
        date_to=date_to,
    )
    return {"items": items, "total": total}


@router.get("/operations/export")
async def api_export_operation_log(
    user: str | None = Query(default=None),
    connection_id: int | None = Query(default=None, ge=1),
    action: str | None = Query(default=None),
    log_status: str | None = Query(default=None, alias="status", pattern="^(ok|error)$"),
    date_from: str | None = Query(default=None, pattern=_DATE_PATTERN),
    date_to: str | None = Query(default=None, pattern=_DATE_PATTERN),
    limit: int = Query(default=10000, ge=1, le=50000),
) -> Response:
    """Экспорт журнала операций в CSV с теми же фильтрами (P7.5)."""
    items = await asyncio.to_thread(
        list_operation_log,
        connection_id=connection_id,
        action=action,
        user=user,
        status=log_status,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
    )
    return _csv_response(_OPERATION_CSV_COLUMNS, items, _export_filename("operation_log"))


@router.get("/errors")
async def api_list_error_log(
    user: str | None = Query(default=None),
    connection_id: int | None = Query(default=None, ge=1),
    source: str | None = Query(default=None),
    date_from: str | None = Query(default=None, pattern=_DATE_PATTERN),
    date_to: str | None = Query(default=None, pattern=_DATE_PATTERN),
    limit: int = Query(default=50, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Записи журнала ошибок с фильтрами по пользователю, подключению, источнику, периоду."""
    items = await asyncio.to_thread(
        list_error_log,
        connection_id=connection_id,
        user=user,
        source=source,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
    )
    total = await asyncio.to_thread(
        count_error_log,
        connection_id=connection_id,
        user=user,
        source=source,
        date_from=date_from,
        date_to=date_to,
    )
    return {"items": items, "total": total}


@router.get("/errors/export")
async def api_export_error_log(
    user: str | None = Query(default=None),
    connection_id: int | None = Query(default=None, ge=1),
    source: str | None = Query(default=None),
    date_from: str | None = Query(default=None, pattern=_DATE_PATTERN),
    date_to: str | None = Query(default=None, pattern=_DATE_PATTERN),
    limit: int = Query(default=10000, ge=1, le=50000),
) -> Response:
    """Экспорт журнала ошибок в CSV с теми же фильтрами (P7.5)."""
    items = await asyncio.to_thread(
        list_error_log,
        connection_id=connection_id,
        user=user,
        source=source,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
    )
    return _csv_response(_ERROR_CSV_COLUMNS, items, _export_filename("error_log"))


@router.get("/logins")
async def api_list_login_log(
    user: str | None = Query(default=None),
    event: str | None = Query(default=None, pattern="^(login|logout|refresh|login_failed)$"),
    date_from: str | None = Query(default=None, pattern=_DATE_PATTERN),
    date_to: str | None = Query(default=None, pattern=_DATE_PATTERN),
    limit: int = Query(default=50, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Журнал входов: кто, когда, откуда, события входа/выхода (P8.7)."""
    filters: dict[str, Any] = {
        "user": user,
        "event": event,
        "date_from": date_from,
        "date_to": date_to,
    }
    items = await asyncio.to_thread(list_login_log, limit=limit, offset=offset, **filters)
    total = await asyncio.to_thread(count_login_log, **filters)
    return {"items": items, "total": total}


@router.get("/logins/export")
async def api_export_login_log(
    user: str | None = Query(default=None),
    event: str | None = Query(default=None, pattern="^(login|logout|refresh|login_failed)$"),
    date_from: str | None = Query(default=None, pattern=_DATE_PATTERN),
    date_to: str | None = Query(default=None, pattern=_DATE_PATTERN),
    limit: int = Query(default=10000, ge=1, le=50000),
) -> Response:
    """Экспорт журнала входов в CSV с теми же фильтрами (P8.7)."""
    items = await asyncio.to_thread(
        list_login_log,
        user=user,
        event=event,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
    )
    return _csv_response(_LOGIN_CSV_COLUMNS, items, _export_filename("login_log"))


@router.get("/meta")
async def api_logs_meta() -> dict[str, Any]:
    """Значения для выпадающих списков фильтров: типы, статусы, источники, пользователи."""
    actions, sources, op_users, err_users = await asyncio.gather(
        asyncio.to_thread(distinct_log_values, "action", "operation_log"),
        asyncio.to_thread(distinct_log_values, "source", "error_log"),
        asyncio.to_thread(distinct_log_values, "user", "operation_log"),
        asyncio.to_thread(distinct_log_values, "user", "error_log"),
    )
    return {
        "actions": actions,
        "statuses": ["ok", "error"],
        "sources": sources,
        "users": sorted(set(op_users) | set(err_users)),
    }


@router.post("/rotate", dependencies=[Depends(require_admin)])
async def api_rotate_logs() -> dict[str, Any]:
    """Запускает ротацию журналов вручную: архивация по месяцам, лимит размера БД."""
    return await asyncio.to_thread(rotate_logs)


# ---------- Очистка журналов (Этап 12) ----------


async def _clear_journal(kind: str, before: str | None, actor: str) -> dict[str, Any]:
    """Общий сценарий очистки одного журнала: удаление + запись в operation_log."""
    if kind == "operations":
        removed = await asyncio.to_thread(clear_operation_log, before=before)
    elif kind == "errors":
        removed = await asyncio.to_thread(clear_error_log, before=before)
    elif kind == "logins":
        removed = await asyncio.to_thread(clear_login_log, before=before)
    else:  # pragma: no cover - вызывается только с корректными kind
        raise ValueError(kind)
    log_operation(
        user=actor,
        connection_id=None,
        action=f"log_clear_{kind}",
        object_name=kind,
        details={"before": before, "removed": removed},
    )
    return {"journal": kind, "removed": removed, "before": before}


@router.delete("/operations", dependencies=[Depends(require_admin)])
async def api_clear_operation_log(
    request: Request,
    before: str | None = Query(
        default=None, pattern=_DATE_PATTERN, description="Удалить записи старше даты YYYY-MM-DD"
    ),
) -> dict[str, Any]:
    """Очищает журнал операций, опционально только записи старше даты (Этап 12)."""
    return await _clear_journal("operations", before, resolve_request_user(request))


@router.delete("/errors", dependencies=[Depends(require_admin)])
async def api_clear_error_log(
    request: Request,
    before: str | None = Query(default=None, pattern=_DATE_PATTERN),
) -> dict[str, Any]:
    """Очищает журнал ошибок, опционально только записи старше даты (Этап 12)."""
    return await _clear_journal("errors", before, resolve_request_user(request))


@router.delete("/logins", dependencies=[Depends(require_admin)])
async def api_clear_login_log(
    request: Request,
    before: str | None = Query(default=None, pattern=_DATE_PATTERN),
) -> dict[str, Any]:
    """Очищает журнал входов, опционально только записи старше даты (Этап 12)."""
    return await _clear_journal("logins", before, resolve_request_user(request))


@router.delete("/all", dependencies=[Depends(require_admin)])
async def api_clear_all_logs(
    request: Request,
    before: str | None = Query(default=None, pattern=_DATE_PATTERN),
) -> dict[str, Any]:
    """Очищает все журналы (операции, ошибки, входы) одним действием (Этап 12)."""
    actor = resolve_request_user(request)
    result: dict[str, Any] = {}
    total = 0
    for kind in ("operations", "errors", "logins"):
        outcome = await _clear_journal(kind, before, actor)
        result[kind] = outcome["removed"]
        total += outcome["removed"]
    result["total_removed"] = total
    result["before"] = before
    return result
