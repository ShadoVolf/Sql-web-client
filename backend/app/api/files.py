"""REST API для файловых источников .dbf и .mdb (Этап 4)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from pydantic import BaseModel, Field

from app.api.deps import require_admin, require_editor, visible_connection
from app.core.config import get_settings
from app.core.errors import AppError
from app.db.adapters.base import ConnectionConfig
from app.db.adapters.dbf_adapter import ALLOWED_DBF_ENCODINGS, DbfAdapter, normalize_dbf_encoding
from app.db.adapters.mdb_adapter import get_mdb_capabilities
from app.services.audit import log_error, log_operation, resolve_request_user
from app.services.mdb_upload import get_mdb_upload_limits, save_mdb_upload
from app.services.staging import (
    cleanup_staging,
    import_dbf_to_staging,
    import_mdb_to_staging,
    list_staging_connections,
)

router = APIRouter(prefix="/api/files", tags=["files"])


class DbfStagingImportRequest(BaseModel):
    tables: list[str] | None = None
    name: str | None = Field(default=None, max_length=120)


@router.get("/dbf/inspect")
async def api_inspect_dbf_folder(
    folder_path: str = Query(..., min_length=1),
    encoding: str = Query(default="cp866"),
) -> dict[str, Any]:
    """Проверяет папку с файлами .dbf и возвращает список таблиц (файлов) и их колонок."""

    def _run() -> dict[str, Any]:
        enc = normalize_dbf_encoding(encoding)
        folder = Path(folder_path.strip())
        if not folder.exists() or not folder.is_dir():
            raise AppError(
                code="dbf_folder_not_found",
                message=f"Папка DBF не найдена: {folder}",
                http_status=404,
            )
        adapter = DbfAdapter(
            ConnectionConfig(
                kind="dbf",
                file_path=str(folder),
                params={"folder_path": str(folder), "encoding": enc},
            )
        )
        adapter.connect()
        try:
            tables = adapter.list_tables()
            preview = []
            for tbl in tables:
                cols = adapter.list_columns(tbl.name)
                preview.append(
                    {
                        "name": tbl.name,
                        "file": f"{tbl.name}.dbf",
                        "columns": [asdict(c) for c in cols],
                    }
                )
            return {
                "folder_path": str(folder),
                "encoding": enc,
                "allowed_encodings": list(ALLOWED_DBF_ENCODINGS),
                "tables": preview,
            }
        finally:
            adapter.close()

    return await asyncio.to_thread(_run)


@router.post(
    "/dbf/{connection_id}/import-staging",
    dependencies=[Depends(require_editor), Depends(visible_connection)],
)
async def api_import_dbf_staging(
    connection_id: int,
    request: Request,
    payload: DbfStagingImportRequest | None = None,
) -> dict[str, Any]:
    """Импортирует таблицы DBF-подключения в staging SQLite (P4.3)."""
    actor = resolve_request_user(request)
    opts = payload or DbfStagingImportRequest()

    def _run() -> dict[str, Any]:
        try:
            res = import_dbf_to_staging(
                connection_id,
                tables=opts.tables,
                staging_name=opts.name,
            )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="dbf_staging_import",
                object_name=str(res["staging_connection_name"]),
                details={
                    "staging_connection_id": res["staging_connection_id"],
                    "tables": res["tables"],
                },
                rows_affected=int(res["total_rows"]),
                duration_ms=int(res["duration_ms"]),
            )
            return res
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="files.dbf_staging",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
            )
            raise

    return await asyncio.to_thread(_run)


@router.get("/mdb/limits")
async def api_mdb_upload_limits() -> dict[str, Any]:
    """Возвращает лимит размера загрузки .mdb и свободное место на диске (P4.4)."""
    return await asyncio.to_thread(get_mdb_upload_limits)


@router.post("/mdb/upload", dependencies=[Depends(require_editor)])
async def api_upload_mdb(
    request: Request,
    file: Annotated[UploadFile, File()],
    name: Annotated[str | None, Form()] = None,
    read_only: Annotated[bool, Form()] = True,
) -> dict[str, Any]:
    """Загружает файл .mdb/.accdb на сервер и регистрирует подключение mdb (P4.4)."""
    actor = resolve_request_user(request)
    content_length_raw = request.headers.get("content-length")
    content_length = (
        int(content_length_raw) if content_length_raw and content_length_raw.isdigit() else None
    )

    def _run() -> dict[str, Any]:
        try:
            res = save_mdb_upload(
                filename=file.filename or "database.mdb",
                stream=file.file,
                content_length=content_length,
                connection_name=name,
                read_only=read_only,
            )
            log_operation(
                user=actor,
                connection_id=int(res["connection_id"]),
                action="mdb_upload",
                object_name=str(res["filename"]),
                details={"size_bytes": res["size_bytes"], "file_path": res["file_path"]},
                rows_affected=0,
                duration_ms=int(res["duration_ms"]),
            )
            return res
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=None,
                source="files.mdb_upload",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"filename": file.filename},
            )
            raise

    try:
        return await asyncio.to_thread(_run)
    finally:
        await file.close()


@router.post(
    "/mdb/{connection_id}/import-staging",
    dependencies=[Depends(require_editor), Depends(visible_connection)],
)
async def api_import_mdb_staging(
    connection_id: int,
    request: Request,
    payload: DbfStagingImportRequest | None = None,
) -> dict[str, Any]:
    """Импортирует структуру и данные .mdb в staging SQLite (P4.6)."""
    actor = resolve_request_user(request)
    opts = payload or DbfStagingImportRequest()

    def _run() -> dict[str, Any]:
        try:
            res = import_mdb_to_staging(
                connection_id,
                tables=opts.tables,
                staging_name=opts.name,
            )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="mdb_staging_import",
                object_name=str(res["staging_connection_name"]),
                details={
                    "staging_connection_id": res["staging_connection_id"],
                    "tables": res["tables"],
                },
                rows_affected=int(res["total_rows"]),
                duration_ms=int(res["duration_ms"]),
            )
            return res
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="files.mdb_staging",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
            )
            raise

    return await asyncio.to_thread(_run)


@router.get("/mdb/capabilities")
async def api_mdb_capabilities() -> dict[str, Any]:
    """Определяет платформу сервера и доступный режим работы с .mdb (mdbtools / Windows pyodbc) (P4.7)."""
    return await asyncio.to_thread(get_mdb_capabilities)


class StagingCleanupRequest(BaseModel):
    connection_id: int | None = None
    expired_only: bool = False


@router.get("/staging")
async def api_list_staging() -> dict[str, Any]:
    """Возвращает список staging-подключений из таблицы connections и настройки TTL (P4.8)."""
    settings = get_settings()
    items = await asyncio.to_thread(list_staging_connections)
    return {
        "items": items,
        "ttl_hours": settings.staging_ttl_hours,
        "cleanup_interval_seconds": settings.staging_cleanup_interval_seconds,
    }


@router.post("/staging/cleanup", dependencies=[Depends(require_admin)])
async def api_cleanup_staging(
    request: Request,
    payload: StagingCleanupRequest | None = None,
) -> dict[str, Any]:
    """Очищает выбранный, устаревший или весь staging по кнопке и удаляет записи из connections (P4.8)."""
    actor = resolve_request_user(request)
    opts = payload or StagingCleanupRequest()
    pool_mgr = getattr(request.app.state, "pool_manager", None)
    settings = get_settings()

    def _run() -> dict[str, Any]:
        try:
            older = settings.staging_ttl_hours if opts.expired_only else 0
            res = cleanup_staging(
                connection_id=opts.connection_id,
                older_than_hours=None if opts.connection_id is not None else older,
                pool_manager=pool_mgr,
            )
            log_operation(
                user=actor,
                connection_id=opts.connection_id,
                action="staging_cleanup",
                object_name="staging",
                details={
                    "expired_only": opts.expired_only,
                    "deleted_count": res["deleted_count"],
                    "freed_bytes": res["freed_bytes"],
                },
                rows_affected=int(res["deleted_count"]),
                duration_ms=0,
            )
            return res
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=opts.connection_id,
                source="files.staging_cleanup",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
            )
            raise

    return await asyncio.to_thread(_run)
