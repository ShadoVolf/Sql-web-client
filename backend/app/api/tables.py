"""REST API чтения, изменения и структуры таблиц с журналированием (P2.1-P2.4, P2.8)."""

from __future__ import annotations

import asyncio
import base64
import re
from dataclasses import asdict
from time import monotonic

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response

from app.api.deps import require_editor, visible_connection
from app.models.connections import ColumnItemResponse, IndexItemResponse
from app.models.create_table import CreateTableRequest, CreateTableResponse
from app.models.table_designer import (
    AlterTableRequest,
    AlterTableResponse,
    DdlPreviewRequest,
    DdlPreviewResponse,
    DropTableRequest,
    DropTableResponse,
    TruncateTableRequest,
    TruncateTableResponse,
)
from app.models.tables import (
    SortSpec,
    TableChangeRequest,
    TableChangeResponse,
    TableExportRequest,
    TableReadRequest,
    TableRowsResponse,
    TableStructureResponse,
)
from app.services.alter_table import alter_table, preview_create_table_ddl
from app.services.audit import format_object_name, log_error, log_operation, resolve_request_user
from app.services.connections import get_connection_config
from app.services.create_table import create_table
from app.services.metrics import measure_access
from app.services.pool import ConnectionPoolManager
from app.services.table_maintenance import drop_table, truncate_table
from app.services.tables import (
    apply_changes,
    decode_base64_or_error,
    describe_table,
    export_table_csv,
    export_table_xlsx,
    read_blob_cell,
    read_table,
    write_blob_cell,
)
from app.models.tables import BlobCellRequest, BlobCellResponse, BlobWriteRequest, BlobWriteResponse

router = APIRouter(
    prefix="/api/connections",
    tags=["tables"],
    dependencies=[Depends(visible_connection)],  # видимость подключений (P8.6)
)


def _get_pool_manager(request: Request) -> ConnectionPoolManager:
    mgr = getattr(request.app.state, "pool_manager", None)
    if mgr is None:
        mgr = ConnectionPoolManager()
        request.app.state.pool_manager = mgr
    return mgr


def _to_response(page: object) -> TableRowsResponse:
    return TableRowsResponse(
        table=page.table,
        database=page.database,
        columns=[ColumnItemResponse(**asdict(column)) for column in page.columns],
        primary_key=list(page.primary_key),
        blob_columns=list(page.blob_columns),
        rows=page.rows,
        total=page.total,
        page=page.page,
        page_size=page.page_size,
        duration_ms=page.duration_ms,
    )


def _read(
    request: Request,
    connection_id: int,
    payload: TableReadRequest,
    actor: str,
) -> TableRowsResponse:
    pool_mgr = _get_pool_manager(request)
    object_name = format_object_name(payload.table, payload.database)

    def _run() -> TableRowsResponse:
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "read_table"):
                with pool_mgr.checkout(connection_id, config) as db:
                    page = read_table(
                        db,
                        kind=config.kind,
                        table=payload.table,
                        database=payload.database,
                        page=payload.page,
                        page_size=payload.page_size,
                        sorts=payload.sort,
                        filters=payload.filters,
                        search=payload.search,
                    )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="table_read",
                object_name=format_object_name(page.table, page.database),
                details={
                    "page": page.page,
                    "page_size": page.page_size,
                    "filters": len(payload.filters),
                    "search": payload.search,
                },
                rows_affected=len(page.rows),
                duration_ms=page.duration_ms,
            )
            return _to_response(page)
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="tables.read",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"object": object_name, "page": payload.page},
            )
            raise

    return _run()


@router.post("/{connection_id}/rows", response_model=TableRowsResponse)
async def api_read_rows(
    connection_id: int,
    payload: TableReadRequest,
    request: Request,
) -> TableRowsResponse:
    actor = resolve_request_user(request)
    return await asyncio.to_thread(_read, request, connection_id, payload, actor)


@router.get("/{connection_id}/rows", response_model=TableRowsResponse)
async def api_read_rows_get(
    connection_id: int,
    request: Request,
    table: str = Query(..., min_length=1),
    database: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
    search: str = Query(default=""),
    sort: str | None = Query(default=None, description="column:asc или column:desc"),
) -> TableRowsResponse:
    sorts: list[SortSpec] = []
    if sort:
        column, _, direction = sort.partition(":")
        sorts.append(SortSpec(column=column, direction="desc" if direction == "desc" else "asc"))
    payload = TableReadRequest(
        database=database,
        table=table,
        page=page,
        page_size=page_size,
        sort=sorts,
        filters=[],
        search=search,
    )
    actor = resolve_request_user(request)
    return await asyncio.to_thread(_read, request, connection_id, payload, actor)


@router.post(
    "/{connection_id}/changes",
    response_model=TableChangeResponse,
    dependencies=[Depends(require_editor)],
)
async def api_apply_changes(
    connection_id: int,
    payload: TableChangeRequest,
    request: Request,
) -> TableChangeResponse:
    actor = resolve_request_user(request)
    object_name = format_object_name(payload.table, payload.database)

    def _run() -> TableChangeResponse:
        pool_mgr = _get_pool_manager(request)
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "change_table"):
                with pool_mgr.checkout(connection_id, config) as db:
                    result = apply_changes(
                        db,
                        kind=config.kind,
                        table=payload.table,
                        database=payload.database,
                        updates=payload.updates,
                        inserts=payload.inserts,
                        deletes=payload.deletes,
                    )
            total_affected = result.updated + result.inserted + result.deleted
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="table_write",
                object_name=format_object_name(result.table, payload.database),
                details={
                    "updated": result.updated,
                    "inserted": result.inserted,
                    "deleted": result.deleted,
                },
                rows_affected=total_affected,
                duration_ms=result.duration_ms,
            )
            return TableChangeResponse(
                table=result.table,
                updated=result.updated,
                inserted=result.inserted,
                deleted=result.deleted,
                duration_ms=result.duration_ms,
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="tables.changes",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"object": object_name},
            )
            raise

    return await asyncio.to_thread(_run)


@router.post(
    "/{connection_id}/blob",
    response_model=BlobCellResponse,
)
async def api_read_blob_cell(
    connection_id: int,
    payload: BlobCellRequest,
    request: Request,
) -> BlobCellResponse:
    """Читает одну BLOB-ячейку по ключу строки (Этап 36: редактор BLOB).

    Страница строк не читает BLOB-колонки (заглушка вместо содержимого);
    этот эндпоинт подгружает значение точечно, когда оператор открыл
    редактор BLOB. Доступен любой роли: чтение, как и строки таблицы.
    """
    actor = resolve_request_user(request)
    object_name = format_object_name(payload.table, payload.database)

    def _run() -> BlobCellResponse:
        pool_mgr = _get_pool_manager(request)
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "read_blob"):
                with pool_mgr.checkout(connection_id, config) as db:
                    cell = read_blob_cell(
                        db,
                        kind=config.kind,
                        table=payload.table,
                        column=payload.column,
                        key=payload.key,
                        database=payload.database,
                    )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="blob_read",
                object_name=format_object_name(cell.table, payload.database),
                details={
                    "column": cell.column,
                    "is_null": cell.is_null,
                    "size_bytes": len(cell.data),
                },
                duration_ms=cell.duration_ms,
            )
            return BlobCellResponse(
                table=cell.table,
                column=cell.column,
                is_null=cell.is_null,
                data_base64=base64.b64encode(cell.data).decode("ascii"),
                size_bytes=len(cell.data),
                duration_ms=cell.duration_ms,
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="tables.blob_read",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"object": object_name, "column": payload.column},
            )
            raise

    return await asyncio.to_thread(_run)


@router.post(
    "/{connection_id}/blob/write",
    response_model=BlobWriteResponse,
    dependencies=[Depends(require_editor)],
)
async def api_write_blob_cell(
    connection_id: int,
    payload: BlobWriteRequest,
    request: Request,
) -> BlobWriteResponse:
    """Записывает одну BLOB-ячейку (base64 или NULL) из редактора BLOB.

    Одна ячейка - одна транзакция. Требуется роль editor: как и любые
    другие правки данных таблицы.
    """
    actor = resolve_request_user(request)
    object_name = format_object_name(payload.table, payload.database)

    def _run() -> BlobWriteResponse:
        pool_mgr = _get_pool_manager(request)
        try:
            config = get_connection_config(connection_id)
            value: bytes | None
            if payload.is_null:
                value = None
            else:
                value = decode_base64_or_error(payload.data_base64)
            with measure_access(connection_id, "write_blob"):
                with pool_mgr.checkout(connection_id, config) as db:
                    cell = write_blob_cell(
                        db,
                        kind=config.kind,
                        table=payload.table,
                        column=payload.column,
                        key=payload.key,
                        value=value,
                        database=payload.database,
                    )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="blob_write",
                object_name=format_object_name(cell.table, payload.database),
                details={
                    "column": cell.column,
                    "is_null": cell.is_null,
                    "size_bytes": len(cell.data),
                },
                duration_ms=cell.duration_ms,
            )
            return BlobWriteResponse(
                table=cell.table,
                column=cell.column,
                is_null=cell.is_null,
                size_bytes=len(cell.data),
                duration_ms=cell.duration_ms,
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="tables.blob_write",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"object": object_name, "column": payload.column},
            )
            raise

    return await asyncio.to_thread(_run)


@router.get("/{connection_id}/structure", response_model=TableStructureResponse)
async def api_table_structure(
    connection_id: int,
    request: Request,
    table: str = Query(..., min_length=1),
    database: str | None = Query(default=None),
) -> TableStructureResponse:
    actor = resolve_request_user(request)
    object_name = format_object_name(table, database)

    def _run() -> TableStructureResponse:
        pool_mgr = _get_pool_manager(request)
        started = monotonic()
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "table_structure"):
                with pool_mgr.checkout(connection_id, config) as db:
                    info = describe_table(
                        db,
                        kind=config.kind,
                        table=table,
                        database=database,
                    )
            duration_ms = int((monotonic() - started) * 1000)
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="table_structure",
                object_name=format_object_name(info.table, info.database),
                rows_affected=len(info.columns),
                duration_ms=duration_ms,
            )
            return TableStructureResponse(
                table=info.table,
                database=info.database,
                schema_name=info.schema,
                columns=[ColumnItemResponse(**asdict(column)) for column in info.columns],
                primary_key=list(info.primary_key),
                indexes=[IndexItemResponse(**asdict(index)) for index in info.indexes],
                ddl=info.ddl,
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="tables.structure",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"object": object_name},
            )
            raise

    return await asyncio.to_thread(_run)


@router.post(
    "/{connection_id}/create-table",
    response_model=CreateTableResponse,
    dependencies=[Depends(require_editor)],
)
async def api_create_table(
    connection_id: int,
    payload: CreateTableRequest,
    request: Request,
) -> CreateTableResponse:
    """Создает таблицу из визуального редактора колонок (Этап 23)."""
    actor = resolve_request_user(request)
    object_name = format_object_name(payload.table, payload.database)

    def _run() -> CreateTableResponse:
        pool_mgr = _get_pool_manager(request)
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "create_table"):
                with pool_mgr.checkout(connection_id, config) as db:
                    result = create_table(
                        db,
                        kind=config.kind,
                        table=payload.table,
                        columns=payload.columns,
                        database=payload.database,
                    )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="table_create",
                object_name=format_object_name(result.table, payload.database),
                details={
                    "columns": len(payload.columns),
                    "ddl_length": len(result.ddl),
                },
                rows_affected=len(payload.columns),
                duration_ms=result.duration_ms,
            )
            return CreateTableResponse(
                table=result.table,
                database=result.database,
                ddl=result.ddl,
                duration_ms=result.duration_ms,
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="tables.create_table",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"object": object_name},
            )
            raise

    return await asyncio.to_thread(_run)


@router.post(
    "/{connection_id}/alter-table",
    response_model=AlterTableResponse,
    dependencies=[Depends(require_editor)],
)
async def api_alter_table(
    connection_id: int,
    payload: AlterTableRequest,
    request: Request,
) -> AlterTableResponse:
    """Изменяет структуру существующей таблицы (Этап 29: дизайнер таблиц).

    Целевая структура сравнивается с текущей метаданными СУБД, собираются
    только нужные ALTER-операторы (добавление/удаление/изменение колонок,
    переименование). dry_run=true возвращает операторы без выполнения.
    """
    actor = resolve_request_user(request)
    object_name = format_object_name(payload.table, payload.database)

    def _run() -> AlterTableResponse:
        pool_mgr = _get_pool_manager(request)
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "alter_table"):
                with pool_mgr.checkout(connection_id, config) as db:
                    result = alter_table(
                        db,
                        kind=config.kind,
                        table=payload.table,
                        database=payload.database,
                        new_name=payload.new_name,
                        columns=payload.columns,
                        dry_run=payload.dry_run,
                    )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="table_alter",
                object_name=format_object_name(result.new_table or result.table, payload.database),
                details={
                    "statements": len(result.statements),
                    "dry_run": payload.dry_run,
                    "renamed": result.new_table is not None,
                },
                rows_affected=len(result.statements),
                duration_ms=result.duration_ms,
            )
            return AlterTableResponse(
                table=result.table,
                new_table=result.new_table,
                statements=result.statements,
                dry_run=result.dry_run,
                duration_ms=result.duration_ms,
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="tables.alter_table",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"object": object_name, "dry_run": payload.dry_run},
            )
            raise

    return await asyncio.to_thread(_run)


@router.post(
    "/{connection_id}/truncate-table",
    response_model=TruncateTableResponse,
    dependencies=[Depends(require_editor)],
)
async def api_truncate_table(
    connection_id: int,
    payload: TruncateTableRequest,
    request: Request,
) -> TruncateTableResponse:
    """Опустошает таблицу: все строки удаляются, структура сохраняется.

    MySQL/MSSQL используют нативный TRUNCATE TABLE; остальные СУБД (и
    принудительный use_delete=true) - DELETE FROM. dry_run=true возвращает
    оператор и число строк без выполнения.
    """
    actor = resolve_request_user(request)
    object_name = format_object_name(payload.table, payload.database)

    def _run() -> TruncateTableResponse:
        pool_mgr = _get_pool_manager(request)
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "truncate_table"):
                with pool_mgr.checkout(connection_id, config) as db:
                    result = truncate_table(
                        db,
                        kind=config.kind,
                        table=payload.table,
                        database=payload.database,
                        use_delete=payload.use_delete,
                        dry_run=payload.dry_run,
                    )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="table_truncate",
                object_name=format_object_name(result.table, payload.database),
                details={
                    "statements": len(result.statements),
                    "dry_run": payload.dry_run,
                    "use_delete": payload.use_delete,
                    "used_truncate": result.used_truncate,
                },
                rows_affected=result.deleted_rows if not payload.dry_run else 0,
                duration_ms=result.duration_ms,
            )
            return TruncateTableResponse(
                table=result.table,
                statements=result.statements,
                deleted_rows=result.deleted_rows,
                used_truncate=result.used_truncate,
                dry_run=result.dry_run,
                duration_ms=result.duration_ms,
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="tables.truncate_table",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"object": object_name, "dry_run": payload.dry_run},
            )
            raise

    return await asyncio.to_thread(_run)


@router.post(
    "/{connection_id}/drop-table",
    response_model=DropTableResponse,
    dependencies=[Depends(require_editor)],
)
async def api_drop_table(
    connection_id: int,
    payload: DropTableRequest,
    request: Request,
) -> DropTableResponse:
    """Удаляет таблицу целиком вместе со структурой и данными.

    Операция необратима; для подтверждения интерфейс требует ввода имени
    таблицы. dry_run=true возвращает оператор без выполнения.
    """
    actor = resolve_request_user(request)
    object_name = format_object_name(payload.table, payload.database)

    def _run() -> DropTableResponse:
        pool_mgr = _get_pool_manager(request)
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "drop_table"):
                with pool_mgr.checkout(connection_id, config) as db:
                    result = drop_table(
                        db,
                        kind=config.kind,
                        table=payload.table,
                        database=payload.database,
                        dry_run=payload.dry_run,
                    )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="table_drop",
                object_name=format_object_name(result.table, payload.database),
                details={
                    "statements": len(result.statements),
                    "dry_run": payload.dry_run,
                },
                duration_ms=result.duration_ms,
            )
            return DropTableResponse(
                table=result.table,
                statements=result.statements,
                dry_run=result.dry_run,
                duration_ms=result.duration_ms,
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="tables.drop_table",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"object": object_name, "dry_run": payload.dry_run},
            )
            raise

    return await asyncio.to_thread(_run)


@router.post("/{connection_id}/ddl-preview", response_model=DdlPreviewResponse)
async def api_ddl_preview(
    connection_id: int,
    payload: DdlPreviewRequest,
    request: Request,
) -> DdlPreviewResponse:
    """Собирает CREATE TABLE под диалект подключения без выполнения (Этап 29).

    Доступен любой роли: оператор только строится, ничего не меняет.
    """
    actor = resolve_request_user(request)
    object_name = format_object_name(payload.table, payload.database)

    def _run() -> DdlPreviewResponse:
        started = monotonic()
        try:
            config = get_connection_config(connection_id)
            ddl = preview_create_table_ddl(
                kind=config.kind,
                table=payload.table,
                database=payload.database,
                columns=payload.columns,
            )
            duration_ms = int((monotonic() - started) * 1000)
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="table_ddl_preview",
                object_name=object_name,
                details={"columns": len(payload.columns), "ddl_length": len(ddl)},
                duration_ms=duration_ms,
            )
            return DdlPreviewResponse(
                table=(payload.table or "").strip(),
                database=payload.database,
                ddl=ddl,
                duration_ms=duration_ms,
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="tables.ddl_preview",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"object": object_name},
            )
            raise

    return await asyncio.to_thread(_run)


@router.post("/{connection_id}/export/csv")
async def api_export_table_csv(
    connection_id: int,
    payload: TableExportRequest,
    request: Request,
) -> Response:
    actor = resolve_request_user(request)
    object_name = format_object_name(payload.table, payload.database)

    def _run() -> Response:
        pool_mgr = _get_pool_manager(request)
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "export_csv"):
                with pool_mgr.checkout(connection_id, config) as db:
                    exported = export_table_csv(
                        db,
                        kind=config.kind,
                        table=payload.table,
                        database=payload.database,
                        sorts=payload.sort,
                        filters=payload.filters,
                        search=payload.search,
                        max_rows=payload.max_rows,
                    )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="table_export_csv",
                object_name=format_object_name(exported.table, exported.database),
                details={"filters": len(payload.filters), "search": payload.search},
                rows_affected=exported.row_count,
                duration_ms=exported.duration_ms,
            )
            safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", exported.table).strip("_") or "export"
            return Response(
                content=exported.content,
                media_type="text/csv; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="{safe_name}.csv"',
                },
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="tables.export_csv",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"object": object_name},
            )
            raise

    return await asyncio.to_thread(_run)


@router.post("/{connection_id}/export/xlsx")
async def api_export_table_xlsx(
    connection_id: int,
    payload: TableExportRequest,
    request: Request,
) -> Response:
    """Выгружает текущую выборку таблицы в Excel .xlsx (Этап 25)."""
    actor = resolve_request_user(request)
    object_name = format_object_name(payload.table, payload.database)

    def _run() -> Response:
        pool_mgr = _get_pool_manager(request)
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "export_xlsx"):
                with pool_mgr.checkout(connection_id, config) as db:
                    exported = export_table_xlsx(
                        db,
                        kind=config.kind,
                        table=payload.table,
                        database=payload.database,
                        sorts=payload.sort,
                        filters=payload.filters,
                        search=payload.search,
                        max_rows=payload.max_rows,
                    )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="table_export_xlsx",
                object_name=format_object_name(exported.table, exported.database),
                details={"filters": len(payload.filters), "search": payload.search},
                rows_affected=exported.row_count,
                duration_ms=exported.duration_ms,
            )
            safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", exported.table).strip("_") or "export"
            return Response(
                content=exported.content,
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={
                    "Content-Disposition": f'attachment; filename="{safe_name}.xlsx"',
                },
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="tables.export_xlsx",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"object": object_name},
            )
            raise

    return await asyncio.to_thread(_run)
