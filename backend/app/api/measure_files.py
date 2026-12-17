"""REST API просмотра файлов измерений с установок (Этап 20).

Выборка повторяет паттерн Temperature_Measure (DashBoard_New): список
установок (machines), журнал файлов (saunders) с фильтрами по
filename/file_id/machine_name/machine_type, карточка файла и строки его
таблицы данных; формирование файла CSV/XLSX по тем же фильтрам.

Этап 25: экспорт одного выбранного файла в формат его установки
(.dbf KH7700 / .mdt TTS100 / .mdb W2200) и удаление всех данных файла
из БД строго по File_ID (таблицы данных, MS_Files, files, saunders).
"""

from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response

from app.api.deps import require_editor, visible_connection
from app.api.sync import _get_pool_manager
from app.models.measure_files import (
    MachinesListResponse,
    MeasureFileDeleteResponse,
    MeasureFileDetail,
    MeasureFileExportRequest,
    MeasureFileListResponse,
    MeasureFileNativeExportRequest,
    MeasureFileRowsResponse,
)
from app.services.audit import log_error, log_operation, resolve_request_user
from app.services.connections import get_connection_config
from app.services.measure_files import (
    MeasureFileFilters,
    delete_file_data,
    ensure_measure_kind,
    export_file_native,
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
    sort_order: str = Query(default="desc", pattern="^(asc|desc)$"),
    machines_table: str | None = Query(default=None),
    file_log_table: str | None = Query(default=None),
    file_meta_table: str | None = Query(default=None),
) -> MeasureFileListResponse:
    """Журнал файлов установок с фильтрами и сортировкой по File_ID.

    sort_order=desc (по умолчанию) - обратная, новые файлы первыми, как в
    Temperature_Measure; sort_order=asc - прямая, по возрастанию File_ID
    (задача 7).
    """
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
                    sort_order=sort_order,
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


@router.post("/{connection_id}/files/{file_id}/export-native")
async def api_measure_export_native(
    connection_id: int,
    file_id: str,
    request: Request,
    payload: MeasureFileNativeExportRequest | None = None,
) -> Response:
    """Собирает файл выбранного файла измерений в желаемом формате (Этап 28).

    Формат задается payload.format: native (по умолчанию) - формат
    установки файла (KH7700 -> .dbf, TTS100 / CNA-300 -> .mdt,
    W2200 / Saunders -> .mdb (несколько таблиц файла), ТЧХ2200 -> .db -
    единый файл SQLite в структуре файла установки); dbf / mdt / mdb /
    sqlite / csv / xlsx / json - файл ЛЮБОЙ установки (включая ТЧХ2200)
    сохраняется в выбранном формате: DBF/MDT - основная таблица данных,
    MDB/SQLite - все таблицы, CSV/XLSX/JSON - все таблицы файла.
    Выгрузка - только данные одного выбранного файла (по File_ID из
    пути), без служебных полей, добавленных при записи в БД.
    """
    actor = resolve_request_user(request)
    payload = payload or MeasureFileNativeExportRequest()
    pool_manager = _get_pool_manager(request)

    def _run() -> Response:
        try:
            config = get_connection_config(connection_id)
            ensure_measure_kind(config.kind)
            with measure_access(connection_id, "measure_files_native_export"):
                with pool_manager.checkout(connection_id, config) as db:
                    exported = export_file_native(
                        db,
                        kind=config.kind,
                        database=payload.database,
                        file_id=file_id,
                        tables=payload.tables or None,
                        data_table=payload.data_table,
                        output_format=payload.format,
                    )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="measure_files_native_export",
                object_name=exported.filename,
                details={
                    "format": exported.fmt,
                    "output_format": payload.format,
                    "machine_type": exported.machine_type,
                    "file_id": exported.file_id,
                    "tables": exported.tables,
                    "rows": exported.row_count,
                    "excluded_columns": exported.excluded_columns,
                },
                rows_affected=exported.row_count,
                duration_ms=exported.duration_ms,
            )
            ascii_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", exported.filename).strip("_.") or "export"
            disposition = (
                f'attachment; filename="{ascii_name}"; '
                f"filename*=UTF-8''{quote(exported.filename)}"
            )
            return Response(
                content=exported.content,
                media_type=exported.media_type,
                headers={"Content-Disposition": disposition},
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="measure_files.export_native",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"file_id": file_id},
            )
            raise

    return await asyncio.to_thread(_run)


@router.delete(
    "/{connection_id}/files/{file_id}",
    response_model=MeasureFileDeleteResponse,
    dependencies=[Depends(require_editor)],
)
async def api_measure_delete_file_data(
    connection_id: int,
    file_id: str,
    request: Request,
    database: str | None = Query(default=None),
    machines_table: str | None = Query(default=None),
    file_log_table: str | None = Query(default=None),
    file_meta_table: str | None = Query(default=None),
) -> MeasureFileDeleteResponse:
    """Удаляет все данные выбранного файла из БД - жестко по File_ID.

    Удаляются строки файла в таблицах данных его типа установки (включая
    архивные и все таблицы Saunders для W2200), копия в MS_Files, строка
    метаданных files и строка журнала saunders. Совпадение имен файлов
    не влияет: привязка только по File_ID из пути.
    """
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)
    tables = _tables(machines_table, file_log_table, file_meta_table)

    def _run() -> MeasureFileDeleteResponse:
        try:
            config = get_connection_config(connection_id)
            ensure_measure_kind(config.kind)
            with measure_access(connection_id, "measure_files_delete"):
                with pool_manager.checkout(connection_id, config) as db:
                    result = delete_file_data(
                        db,
                        kind=config.kind,
                        database=database,
                        file_id=file_id,
                        tables=tables,
                    )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="measure_files_delete_data",
                object_name=f"{result.filename} (File_ID {result.file_id})",
                details={
                    "file_id": result.file_id,
                    "machine_type": result.machine_type,
                    "data_tables": result.data_tables,
                    "ms_files": result.ms_files_deleted,
                    "files": result.files_deleted,
                    "saunders": result.saunders_deleted,
                },
                rows_affected=result.total_deleted,
                duration_ms=result.duration_ms,
            )
            return MeasureFileDeleteResponse(
                file_id=result.file_id,
                filename=result.filename,
                machine_type=result.machine_type,
                data_tables=result.data_tables,
                ms_files_deleted=result.ms_files_deleted,
                files_deleted=result.files_deleted,
                saunders_deleted=result.saunders_deleted,
                total_deleted=result.total_deleted,
                duration_ms=result.duration_ms,
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="measure_files.delete",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"file_id": file_id},
            )
            raise

    return await asyncio.to_thread(_run)
