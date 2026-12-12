"""REST API просмотра файлов измерений с установок (Этап 20).

Выборка повторяет паттерн Temperature_Measure (DashBoard_New): список
установок (machines), журнал файлов (saunders) с фильтрами по
filename/file_id/machine_name/machine_type, карточка файла и строки его
таблицы данных; формирование файла CSV/XLSX по тем же фильтрам.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response

from app.api.deps import visible_connection
from app.api.sync import _get_pool_manager
from app.models.measure_files import (
    MachinesListResponse,
    MeasureFileDetail,
    MeasureFileExportRequest,
    MeasureFileListResponse,
    MeasureFileRowsResponse,
)
from app.services.audit import log_error, log_operation, resolve_request_user
from app.services.connections import get_connection_config
from app.services.measure_files import (
    MeasureFileFilters,
    ensure_measure_kind,
    export_measure_data,
    get_file_detail,
    list_file_rows,
    list_files,
    list_machines,
)
from app.services.metrics import measure_access

router = APIRouter(
    prefix="/api/measure-files",
    tags=["measure-files"],
    dependencies=[Depends(visible_connection)],
)


def _tables(
    machines_table: str | None,
    file_log_table: str | None,
    file_meta_table: str | None,
) -> dict[str, str]:
    tables: dict[str, str] = {}
    if machines_table:
        tables["machines"] = machines_table
    if file_log_table:
        tables["file_log"] = file_log_table
    if file_meta_table:
        tables["file_meta"] = file_meta_table
    return tables


@router.get("/{connection_id}/machines", response_model=MachinesListResponse)
async def api_measure_machines(
    connection_id: int,
    request: Request,
    database: str | None = Query(default=None),
    machines_table: str | None = Query(default=None),
) -> MachinesListResponse:
    """Установки для выбора файла: как combobox «Установка» Temperature_Measure."""
    pool_manager = _get_pool_manager(request)

    def _run() -> list[dict[str, Any]]:
        config = get_connection_config(connection_id)
        ensure_measure_kind(config.kind)
        with measure_access(connection_id, "measure_files"):
            with pool_manager.checkout(connection_id, config) as db:
                return list_machines(
                    db,
                    kind=config.kind,
                    database=database,
                    tables=_tables(machines_table, None, None),
                )

    items = await asyncio.to_thread(_run)
    return MachinesListResponse(items=items)


@router.get("/{connection_id}/files", response_model=MeasureFileListResponse)
async def api_measure_files(
    connection_id: int,
    request: Request,
    database: str | None = Query(default=None),
    machine_name: str = Query(default=""),
    machine_type: str = Query(default=""),
    filename: str = Query(default=""),
    file_id: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
    machines_table: str | None = Query(default=None),
    file_log_table: str | None = Query(default=None),
    file_meta_table: str | None = Query(default=None),
) -> MeasureFileListResponse:
    """Журнал файлов установок с фильтрами (File_ID DESC, новые первыми)."""
    pool_manager = _get_pool_manager(request)
    filters = MeasureFileFilters(
        filename=filename,
        file_id=file_id,
        machine_name=machine_name,
        machine_type=machine_type,
    )

    def _run() -> dict[str, Any]:
        config = get_connection_config(connection_id)
        ensure_measure_kind(config.kind)
        with measure_access(connection_id, "measure_files"):
            with pool_manager.checkout(connection_id, config) as db:
                return list_files(
                    db,
                    kind=config.kind,
                    database=database,
                    filters=filters,
                    page=page,
                    page_size=page_size,
                    tables=_tables(machines_table, file_log_table, file_meta_table),
                )

    listing = await asyncio.to_thread(_run)
    return MeasureFileListResponse(**listing)


@router.get("/{connection_id}/files/{file_id}", response_model=MeasureFileDetail)
async def api_measure_file_detail(
    connection_id: int,
    file_id: str,
    request: Request,
    database: str | None = Query(default=None),
    data_table: str | None = Query(default=None),
    machines_table: str | None = Query(default=None),
    file_log_table: str | None = Query(default=None),
    file_meta_table: str | None = Query(default=None),
) -> MeasureFileDetail:
    """Карточка файла: метаданные, установка, таблица данных и счетчик строк."""
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        config = get_connection_config(connection_id)
        ensure_measure_kind(config.kind)
        with measure_access(connection_id, "measure_files"):
            with pool_manager.checkout(connection_id, config) as db:
                return get_file_detail(
                    db,
                    kind=config.kind,
                    database=database,
                    file_id=file_id,
                    tables=_tables(machines_table, file_log_table, file_meta_table),
                    data_table=data_table,
                )

    detail = await asyncio.to_thread(_run)
    return MeasureFileDetail(**detail)


@router.get("/{connection_id}/files/{file_id}/rows", response_model=MeasureFileRowsResponse)
async def api_measure_file_rows(
    connection_id: int,
    file_id: str,
    request: Request,
    database: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=500),
    data_table: str | None = Query(default=None),
    machines_table: str | None = Query(default=None),
    file_log_table: str | None = Query(default=None),
    file_meta_table: str | None = Query(default=None),
) -> MeasureFileRowsResponse:
    """Строки данных файла из таблицы его типа установки (пагинация)."""
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        config = get_connection_config(connection_id)
        ensure_measure_kind(config.kind)
        with measure_access(connection_id, "measure_files"):
            with pool_manager.checkout(connection_id, config) as db:
                return list_file_rows(
                    db,
                    kind=config.kind,
                    database=database,
                    file_id=file_id,
                    page=page,
                    page_size=page_size,
                    tables=_tables(machines_table, file_log_table, file_meta_table),
                    data_table=data_table,
                )

    rows = await asyncio.to_thread(_run)
    return MeasureFileRowsResponse(**rows)


@router.post("/{connection_id}/export")
async def api_measure_export(
    connection_id: int,
    payload: MeasureFileExportRequest,
    request: Request,
) -> Response:
    """Формирует файл CSV/XLSX по данным БД.

    Выборка данных: filename (часть имени), file_id, machine_name,
    machine_type; include_rows - выгружать строки данных каждого файла
    или только список файлов.
    """
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)
    filters = MeasureFileFilters(
        filename=payload.filename,
        file_id=payload.file_id,
        machine_name=payload.machine_name,
        machine_type=payload.machine_type,
    )

    def _run() -> Response:
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "measure_files_export"):
                with pool_manager.checkout(connection_id, config) as db:
                    exported = export_measure_data(
                        db,
                        kind=config.kind,
                        database=payload.database,
                        filters=filters,
                        include_rows=payload.include_rows,
                        fmt=payload.format,
                        max_rows=payload.max_rows,
                        max_files=payload.max_files,
                        tables=payload.tables,
                    )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="measure_files_export",
                object_name=exported.filename,
                details={
                    "format": payload.format,
                    "include_rows": payload.include_rows,
                    "machine_name": payload.machine_name,
                    "machine_type": payload.machine_type,
                    "filename": payload.filename,
                    "file_id": payload.file_id,
                    "files": exported.files_count,
                },
                rows_affected=exported.row_count,
                duration_ms=exported.duration_ms,
            )
            safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", exported.filename).strip("_")
            return Response(
                content=exported.content,
                media_type=exported.media_type,
                headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="measure_files.export",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"format": payload.format, "machine_name": payload.machine_name},
            )
            raise

    return await asyncio.to_thread(_run)
