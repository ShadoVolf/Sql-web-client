"""REST API для файловых источников .dbf и .mdb (Этап 4)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query

from app.core.errors import AppError
from app.db.adapters.base import ConnectionConfig
from app.db.adapters.dbf_adapter import ALLOWED_DBF_ENCODINGS, DbfAdapter, normalize_dbf_encoding

router = APIRouter(prefix="/api/files", tags=["files"])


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
