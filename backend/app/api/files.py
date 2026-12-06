"""REST API для файловых источников .dbf и .mdb (Этап 4)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from app.core.errors import AppError
from app.db.adapters.base import ConnectionConfig
from app.db.adapters.dbf_adapter import ALLOWED_DBF_ENCODINGS, DbfAdapter, normalize_dbf_encoding
from app.services.audit import log_error, log_operation, resolve_request_user
from app.services.staging import import_dbf_to_staging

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


@router.post("/dbf/{connection_id}/import-staging")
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
