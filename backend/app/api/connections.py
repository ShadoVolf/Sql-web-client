"""REST API управления подключениями, проверки связи и дерева метаданных (P1.10)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from time import monotonic
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status

from app.api.deps import current_role, require_admin
from app.api.ws import ws_manager
from app.db.adapters import create_adapter
from app.db.adapters.base import AdapterError
from app.models.connections import (
    ColumnItemResponse,
    ConnectionCreate,
    ConnectionDeleteResponse,
    ConnectionResponse,
    ConnectionTestPayload,
    ConnectionTreeResponse,
    ConnectionUpdate,
    DatabaseTreeNode,
    IndexItemResponse,
    ServerStatusInfo,
    TableItemResponse,
    TableMetadataResponse,
    TableTreeNode,
    TestConnectionResponse,
)
from app.services.audit import log_error, log_operation, resolve_request_user
from app.services.connections import (
    StoredConnection,
    build_connection_config,
    create_connection,
    delete_connection,
    ensure_connection_access,
    get_connection,
    get_connection_config,
    list_connections,
    update_connection,
)
from app.services.metrics import get_metrics_summary, list_access_metrics, measure_access
from app.services.monitor import (
    check_connection_status,
    get_latest_statuses,
    get_status_history,
)
from app.services.pool import ConnectionPoolManager

router = APIRouter(prefix="/api/connections", tags=["connections"])


def _get_pool_manager(request: Request) -> ConnectionPoolManager:
    mgr = getattr(request.app.state, "pool_manager", None)
    if mgr is None:
        mgr = ConnectionPoolManager()
        request.app.state.pool_manager = mgr
    return mgr


def _to_connection_response(
    stored: StoredConnection,
    latest_statuses: dict[int, dict[str, Any]],
) -> ConnectionResponse:
    st = latest_statuses.get(stored.id)
    status_obj = (
        ServerStatusInfo(
            checked_at=str(st["checked_at"]),
            status=str(st["status"]),
            latency_ms=st["latency_ms"],
            error=st["error"],
        )
        if st
        else None
    )
    return ConnectionResponse(
        id=stored.id,
        name=stored.name,
        kind=stored.kind,
        params=stored.params,
        has_password=stored.has_password,
        read_only=stored.read_only,
        min_role=stored.min_role,
        created_at=stored.created_at,
        updated_at=stored.updated_at,
        latest_status=status_obj,
    )


@router.get("", response_model=list[ConnectionResponse])
async def api_list_connections(request: Request) -> list[ConnectionResponse]:
    """Список подключений, видимых текущей роли (P8.6)."""
    role = current_role(request)
    items, statuses = await asyncio.gather(
        asyncio.to_thread(list_connections, None, role=role),
        asyncio.to_thread(get_latest_statuses),
    )
    return [_to_connection_response(item, statuses) for item in items]


@router.post(
    "",
    response_model=ConnectionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
async def api_create_connection(payload: ConnectionCreate, request: Request) -> ConnectionResponse:
    """Создает подключение; факт и ошибки пишутся в operation_log/error_log (P7.1)."""
    actor = resolve_request_user(request)
    started = monotonic()

    def _run() -> ConnectionResponse:
        try:
            created = create_connection(
                name=payload.name,
                kind=payload.kind,
                params=payload.params,
                password=payload.password,
                read_only=payload.read_only,
                min_role=payload.min_role,
            )
            log_operation(
                user=actor,
                connection_id=created.id,
                action="connection_create",
                object_name=created.name,
                details={
                    "kind": created.kind,
                    "read_only": created.read_only,
                    "min_role": created.min_role,
                },
                duration_ms=int((monotonic() - started) * 1000),
            )
            return _to_connection_response(created, {})
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=None,
                source="connections",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"name": payload.name, "kind": payload.kind},
            )
            raise

    return await asyncio.to_thread(_run)


@router.post("/test", response_model=TestConnectionResponse, dependencies=[Depends(require_admin)])
async def api_test_unsaved_connection(
    payload: ConnectionTestPayload,
    request: Request,
) -> TestConnectionResponse:
    """Проверка связи для еще не сохраненного подключения; пишется в журнал (P7.1)."""
    actor = resolve_request_user(request)
    started = monotonic()

    def _run() -> TestConnectionResponse:
        try:
            config = build_connection_config(
                kind=payload.kind,
                params=payload.params,
                password=payload.password,
                read_only=payload.read_only,
            )
            adapter = create_adapter(config)
            result = adapter.test_connection()
            log_operation(
                user=actor,
                connection_id=None,
                action="connection_test",
                object_name=None,
                details={"kind": payload.kind, "ok": result.ok},
                duration_ms=int((monotonic() - started) * 1000),
            )
            return TestConnectionResponse(**asdict(result))
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=None,
                source="connections",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"kind": payload.kind, "unsaved": True},
            )
            raise

    return await asyncio.to_thread(_run)


@router.get("/{connection_id}", response_model=ConnectionResponse)
async def api_get_connection(connection_id: int, request: Request) -> ConnectionResponse:
    role = current_role(request)

    def _run() -> StoredConnection:
        stored = get_connection(connection_id)
        ensure_connection_access(stored, role)  # видимость по ролям (P8.6)
        return stored

    item, statuses = await asyncio.gather(
        asyncio.to_thread(_run),
        asyncio.to_thread(get_latest_statuses),
    )
    return _to_connection_response(item, statuses)


@router.put(
    "/{connection_id}",
    response_model=ConnectionResponse,
    dependencies=[Depends(require_admin)],
)
async def api_update_connection(
    connection_id: int,
    payload: ConnectionUpdate,
    request: Request,
) -> ConnectionResponse:
    """Обновляет подключение; факт и ошибки пишутся в журналы (P7.1)."""
    actor = resolve_request_user(request)
    started = monotonic()

    def _run() -> ConnectionResponse:
        try:
            updated = update_connection(
                connection_id,
                name=payload.name,
                kind=payload.kind,
                params=payload.params,
                password=payload.password,
                read_only=payload.read_only,
                min_role=payload.min_role,
            )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="connection_update",
                object_name=updated.name,
                details={
                    "kind": updated.kind,
                    "read_only": updated.read_only,
                    "min_role": updated.min_role,
                },
                duration_ms=int((monotonic() - started) * 1000),
            )
            return updated
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="connections",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"name": payload.name, "kind": payload.kind},
            )
            raise

    updated = await asyncio.to_thread(_run)
    _get_pool_manager(request).invalidate(connection_id)
    statuses = await asyncio.to_thread(get_latest_statuses)
    return _to_connection_response(updated, statuses)


@router.delete(
    "/{connection_id}",
    response_model=ConnectionDeleteResponse,
    dependencies=[Depends(require_admin)],
)
async def api_delete_connection(connection_id: int, request: Request) -> ConnectionDeleteResponse:
    """Удаляет подключение вместе с загруженным на сервер файлом (upload_dir);
    факт и ошибки пишутся в журналы (P7.1, Этап 17)."""
    actor = resolve_request_user(request)

    def _run() -> ConnectionDeleteResponse:
        try:
            stored = get_connection(connection_id)
            deleted = delete_connection(connection_id)
            # Журнал после удаления, но без связи по внешнему ключу:
            # operation_log.connection_id ссылается на connections, и вставка
            # события с id уже удаленного подключения нарушала внешний ключ
            # (событие connection_delete терялось молча). id передаем в details.
            log_operation(
                user=actor,
                connection_id=None,
                action="connection_delete",
                object_name=stored.name,
                details={
                    "kind": stored.kind,
                    "connection_id": connection_id,
                    "file_path": deleted["file_path"],
                    "file_deleted": deleted["file_deleted"],
                    "freed_bytes": deleted["freed_bytes"],
                },
            )
            return ConnectionDeleteResponse(**deleted)
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="connections",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
            )
            raise

    result = await asyncio.to_thread(_run)
    _get_pool_manager(request).invalidate(connection_id)
    return result


@router.post("/{connection_id}/test", response_model=TestConnectionResponse)
async def api_test_saved_connection(
    connection_id: int,
    request: Request,
) -> TestConnectionResponse:
    """Проверка связи сохраненного подключения; результат пишется в журнал (P7.1)."""
    actor = resolve_request_user(request)
    started = monotonic()

    def _run() -> tuple[TestConnectionResponse, dict[str, Any]]:
        stored = get_connection(connection_id)
        try:
            status_row = check_connection_status(
                stored.id,
                stored.name,
                stored.kind,
            )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="connection_test",
                object_name=stored.name,
                details={
                    "ok": status_row["status"] == "up",
                    "latency_ms": status_row["latency_ms"],
                },
                duration_ms=int((monotonic() - started) * 1000),
            )
            response = TestConnectionResponse(
                ok=status_row["status"] == "up",
                latency_ms=int(status_row["latency_ms"] or 0),
                server_version=status_row.get("server_version"),
                error=status_row.get("error"),
            )
            return response, status_row
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="connections",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
            )
            raise

    result, status_row = await asyncio.to_thread(_run)
    await ws_manager.broadcast({"type": "server_status", "data": status_row})
    return result


@router.get("/{connection_id}/databases", response_model=list[str])
async def api_list_databases(connection_id: int, request: Request) -> list[str]:
    pool_mgr = _get_pool_manager(request)

    def _run() -> list[str]:
        config = get_connection_config(connection_id)
        with measure_access(connection_id, "list_databases"):
            with pool_mgr.checkout(connection_id, config) as db:
                return db.list_databases()

    return await asyncio.to_thread(_run)


@router.get("/{connection_id}/tables", response_model=list[TableItemResponse])
async def api_list_tables(
    connection_id: int,
    request: Request,
    database: str | None = Query(default=None),
) -> list[TableItemResponse]:
    pool_mgr = _get_pool_manager(request)

    def _run() -> list[TableItemResponse]:
        config = get_connection_config(connection_id)
        with measure_access(connection_id, "list_tables"):
            with pool_mgr.checkout(connection_id, config) as db:
                tables = db.list_tables(database=database)
                return [TableItemResponse(**asdict(t)) for t in tables]

    return await asyncio.to_thread(_run)


@router.get(
    "/{connection_id}/tables/{table}/columns",
    response_model=TableMetadataResponse,
)
async def api_list_table_columns(
    connection_id: int,
    table: str,
    request: Request,
    database: str | None = Query(default=None),
) -> TableMetadataResponse:
    pool_mgr = _get_pool_manager(request)

    def _run() -> TableMetadataResponse:
        config = get_connection_config(connection_id)
        with measure_access(connection_id, "list_columns"):
            with pool_mgr.checkout(connection_id, config) as db:
                cols = [
                    ColumnItemResponse(**asdict(c))
                    for c in db.list_columns(table, database=database)
                ]
                indexes = [
                    IndexItemResponse(**asdict(idx))
                    for idx in db.get_indexes(table, database=database)
                ]
                return TableMetadataResponse(
                    table=table,
                    database=database,
                    columns=cols,
                    indexes=indexes,
                )

    return await asyncio.to_thread(_run)


@router.get("/{connection_id}/tree", response_model=ConnectionTreeResponse)
async def api_connection_tree(
    connection_id: int,
    request: Request,
    include_columns: bool = Query(default=True),
) -> ConnectionTreeResponse:
    pool_mgr = _get_pool_manager(request)

    def _run() -> ConnectionTreeResponse:
        config = get_connection_config(connection_id)
        with measure_access(connection_id, "tree"):
            with pool_mgr.checkout(connection_id, config) as db:
                databases = db.list_databases()
                db_nodes: list[DatabaseTreeNode] = []
                for db_name in databases:
                    try:
                        tables = db.list_tables(database=db_name)
                    except AdapterError as exc:
                        # База может быть недоступна текущему логину (например,
                        # HAS_DBACCESS = 0 либо OFFLINE): дерево показывает
                        # остальные базы, а недоступную помечает как ошибку,
                        # вместо падения всего дерева с HTTP 500.
                        db_nodes.append(
                            DatabaseTreeNode(
                                database=db_name,
                                tables=[],
                                error=exc.message,
                            )
                        )
                        continue
                    table_nodes: list[TableTreeNode] = []
                    for tbl in tables:
                        cols: list[ColumnItemResponse] = []
                        if include_columns:
                            full_name = (
                                f"{tbl.schema}.{tbl.name}"
                                if tbl.schema and tbl.schema != db_name
                                else tbl.name
                            )
                            try:
                                cols = [
                                    ColumnItemResponse(**asdict(c))
                                    for c in db.list_columns(full_name, database=db_name)
                                ]
                            except AdapterError:
                                # Одна «битая» таблица (нет прав на колонки,
                                # спецтаблица СУБД и т.п.) не должна ронять
                                # все дерево с HTTP 500 (задача 6.2): таблица
                                # показывается без колонок, остальные - целиком.
                                cols = []
                        table_nodes.append(
                            TableTreeNode(
                                name=tbl.name,
                                schema=tbl.schema,
                                table_type=tbl.table_type,
                                columns=cols,
                            )
                        )
                    db_nodes.append(DatabaseTreeNode(database=db_name, tables=table_nodes))
                return ConnectionTreeResponse(
                    connection_id=connection_id,
                    databases=db_nodes,
                )

    return await asyncio.to_thread(_run)


@router.get("/{connection_id}/metrics")
async def api_connection_metrics(
    connection_id: int,
    limit: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    await asyncio.to_thread(get_connection, connection_id)
    summary, items = await asyncio.gather(
        asyncio.to_thread(get_metrics_summary, connection_id),
        asyncio.to_thread(list_access_metrics, connection_id, limit),
    )
    return {"summary": summary, "items": items}


@router.get("/{connection_id}/status-history")
async def api_connection_status_history(
    connection_id: int,
    limit: int = Query(default=50, ge=1, le=500),
) -> list[dict[str, Any]]:
    await asyncio.to_thread(get_connection, connection_id)
    return await asyncio.to_thread(get_status_history, connection_id, limit)
