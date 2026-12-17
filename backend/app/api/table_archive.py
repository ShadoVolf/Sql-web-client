"""REST API записи структуры выбранных таблиц в таблицу БД (Этап 30)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Request

from app.api.deps import current_role, require_editor
from app.core.config import get_settings
from app.db.adapters.base import ReadOnlyViolationError
from app.models.table_archive import (
    TableArchiveRequest,
    TableArchiveResponse,
)
from app.services.audit import format_object_name, log_error, log_operation, resolve_request_user
from app.services.connections import ensure_connection_access, get_connection, get_connection_config
from app.services.metrics import measure_access
from app.services.pool import ConnectionPoolManager
from app.services.table_archive import collect_archived_table, write_archive

router = APIRouter(prefix="/api/table-archive", tags=["table-archive"])


def _get_pool_manager(request: Request) -> ConnectionPoolManager:
    mgr = getattr(request.app.state, "pool_manager", None)
    if mgr is None:
        mgr = ConnectionPoolManager()
        request.app.state.pool_manager = mgr
    return mgr


def _ensure_visible(connection_id: int, request: Request) -> None:
    """Проверяет видимость подключения из тела запроса (не из пути)."""
    if not get_settings().auth_required:
        return
    stored = get_connection(connection_id)
    ensure_connection_access(stored, current_role(request))


def _run_archive(
    request: Request, payload: TableArchiveRequest, actor: str
) -> TableArchiveResponse:
    pool_mgr = _get_pool_manager(request)
    try:
        # Источники: чтение DDL и (при запросе) данных.
        archived = []
        for spec in payload.sources:
            _ensure_visible(spec.connection_id, request)
            config = get_connection_config(spec.connection_id)
            with measure_access(spec.connection_id, "archive_read"):
                with pool_mgr.checkout(spec.connection_id, config) as db:
                    archived.append(
                        collect_archived_table(
                            db,
                            kind=config.kind,
                            connection_id=spec.connection_id,
                            database=spec.database,
                            table=spec.table,
                            include_data=spec.include_data,
                            max_rows=spec.max_rows,
                        )
                    )

        # Приёмник: запись собранного в целевую таблицу одной транзакцией.
        _ensure_visible(payload.target.connection_id, request)
        target_config = get_connection_config(payload.target.connection_id)
        if target_config.read_only:
            raise ReadOnlyViolationError()
        with measure_access(payload.target.connection_id, "archive_write"):
            with pool_mgr.checkout(payload.target.connection_id, target_config) as db:
                result = write_archive(
                    db,
                    kind=target_config.kind,
                    connection_id=payload.target.connection_id,
                    database=payload.target.database,
                    table=payload.target.table,
                    mode=payload.target.mode,
                    auto_create=payload.target.auto_create,
                    archived=archived,
                )

        log_operation(
            user=actor,
            connection_id=payload.target.connection_id,
            action="table_archive_write",
            object_name=format_object_name(result.target_table, result.target_database),
            details={
                "sources": [
                    {
                        "connection_id": item.connection_id,
                        "database": item.database,
                        "table": item.table,
                        "data_rows": item.data_rows,
                    }
                    for item in result.archived
                ],
                "mode": payload.target.mode,
                "auto_create": payload.target.auto_create,
                "inserted": result.inserted,
                "deleted": result.deleted,
            },
            rows_affected=result.inserted,
            duration_ms=result.duration_ms,
        )
        return TableArchiveResponse(
            target_table=result.target_table,
            target_database=result.target_database,
            target_connection_id=result.target_connection_id,
            archived=[
                {
                    "connection_id": item.connection_id,
                    "database": item.database,
                    "table": item.table,
                    "ddl_length": len(item.ddl),
                    "data_rows": item.data_rows,
                    "data_length": len(item.data_sql),
                }
                for item in result.archived
            ],
            inserted=result.inserted,
            deleted=result.deleted,
            duration_ms=result.duration_ms,
        )
    except Exception as exc:
        log_error(
            user=actor,
            connection_id=payload.target.connection_id,
            source="table_archive.save",
            message=str(exc),
            error_code=getattr(exc, "code", None),
            exc=exc,
            context={
                "sources": [spec.table for spec in payload.sources],
                "target": payload.target.table,
            },
        )
        raise


@router.post(
    "/save",
    response_model=TableArchiveResponse,
    dependencies=[Depends(require_editor)],
)
async def api_save_table_archive(
    payload: TableArchiveRequest,
    request: Request,
) -> TableArchiveResponse:
    """Записывает структуру выбранных таблиц (с данными или без) в таблицу БД.

    Источники и таблица-приёмник могут находиться в разных подключениях и БД.
    """
    actor = resolve_request_user(request)
    return await asyncio.to_thread(_run_archive, request, payload, actor)
