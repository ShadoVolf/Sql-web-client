"""REST API просмотра содержимого файлов-источников MDB/MDT/DBF (Этап 21).

Вкладка «Файлы просмотр»: для подключений kind='dbf'/'mdb' выводит
содержимое файла в удобном виде по типу (W2200/KH7700/TTS100) с основными
параметрами Позиции | Temp | Freq (F) | R | Q | C0 | C1 | L | Rsp1 | Frsp1.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.api.deps import visible_connection
from app.api.sync import _get_pool_manager
from app.models.file_sources import (
    FileSourceDataResponse,
    FileSourceTablesResponse,
)
from app.services.audit import log_error, resolve_request_user
from app.services.connections import get_connection_config
from app.services.file_sources import (
    _detect_file_type,
    detect_file_type,
    ensure_file_source_kind,
    file_type_label,
    get_source_data,
    list_source_tables,
)
from app.services.metrics import measure_access

router = APIRouter(
    prefix="/api/file-sources",
    tags=["file-sources"],
    dependencies=[Depends(visible_connection)],
)


def _detect_file_type_ext(config: Any) -> str | None:
    """Тип файла измерений по расширению пути источника (файл или папка)."""
    return _detect_file_type(config.kind, config.params) or _detect_file_type(
        config.kind, {"file_path": config.file_path}
    )


@router.get("/{connection_id}/tables", response_model=FileSourceTablesResponse)
async def api_file_source_tables(
    connection_id: int,
    request: Request,
) -> FileSourceTablesResponse:
    """Таблицы файла-источника с количеством строк и типом файла."""
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        config = get_connection_config(connection_id)
        ensure_file_source_kind(config.kind)
        with measure_access(connection_id, "file_sources"):
            with pool_manager.checkout(connection_id, config) as db:
                tables = list_source_tables(db, file_type=None)
                # Тип файла: по расширению источника, иначе по сигнатуре
                # колонок первой таблицы (папка DBF с файлами разных систем)
                fallback_table = tables[0]["name"] if tables else None
                file_type = detect_file_type(
                    db, config.params, fallback_table
                ) or _detect_file_type_ext(config)
                for entry in tables:
                    entry["file_type"] = (
                        detect_file_type(db, config.params, entry["name"]) or file_type
                    )
        return {
            "connection_id": connection_id,
            "file_type": file_type,
            "file_type_label": file_type_label(file_type) if file_type else None,
            "tables": tables,
        }

    return await asyncio.to_thread(_run)


@router.get("/{connection_id}/data", response_model=FileSourceDataResponse)
async def api_file_source_data(
    connection_id: int,
    request: Request,
    table: str | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=10000),
) -> FileSourceDataResponse:
    """Содержимое таблицы файла-источника: исходные строки + основные параметры."""
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        try:
            config = get_connection_config(connection_id)
            ensure_file_source_kind(config.kind)
            # Тип файла: по расширению источника, иначе он определяется
            # внутри get_source_data по сигнатуре колонок таблицы
            file_type = _detect_file_type_ext(config)
            with measure_access(connection_id, "file_sources"):
                with pool_manager.checkout(connection_id, config) as db:
                    return get_source_data(db, table=table, file_type=file_type, limit=limit)
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="file_sources.data",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"table": table},
            )
            raise

    return await asyncio.to_thread(_run)
