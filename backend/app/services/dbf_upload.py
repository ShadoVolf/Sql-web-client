"""Загрузка файлов .dbf/.mdt на сервер с контролем размера и свободного места.

Аналогично .mdb (P4.4): файл сохраняется в каталог загрузок и регистрируется
как подключение dbf в режиме одного файла (P11.2). Расширение .mdt (аналог
dBase IV) поддерживается наравне с .dbf.
"""

from __future__ import annotations

import re
import shutil
import uuid
from pathlib import Path
from time import monotonic
from typing import Any, BinaryIO

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.adapters.dbf_adapter import ALLOWED_DBF_ENCODINGS, DBF_FILE_EXTENSIONS
from app.services.connections import create_connection, list_connections

_CHUNK_SIZE = 1024 * 1024  # 1 MiB


def _unique_connection_name(base: str) -> str:
    existing = {c.name for c in list_connections()}
    if base not in existing:
        return base
    return f"{base} #{uuid.uuid4().hex[:6]}"


def save_dbf_upload(
    *,
    filename: str,
    stream: BinaryIO,
    content_length: int | None = None,
    connection_name: str | None = None,
    encoding: str = "cp866",
    read_only: bool = True,
) -> dict[str, Any]:
    """Сохраняет загруженный .dbf/.mdt файл и создает подключение dbf (один файл)."""
    started = monotonic()
    settings = get_settings()
    orig_name = Path(filename or "table.dbf").name
    ext = Path(orig_name).suffix.lower()
    if ext not in DBF_FILE_EXTENSIONS:
        raise AppError(
            code="invalid_file_extension",
            message=(
                f"Допустимы только файлы {', '.join(DBF_FILE_EXTENSIONS)} "
                f"(MDT - аналог dBase IV), получен '{ext or 'без расширения'}'"
            ),
            http_status=400,
        )

    upload_dir = get_settings().upload_dir
    upload_dir.mkdir(parents=True, exist_ok=True)
    max_bytes = max(1, settings.mdb_max_upload_mb) * 1024 * 1024
    min_free_bytes = max(0, settings.mdb_min_free_space_mb) * 1024 * 1024

    if content_length is not None and content_length > max_bytes:
        raise AppError(
            code="file_too_large",
            message=f"Размер файла превышает лимит {settings.mdb_max_upload_mb} МБ",
            http_status=413,
            details={"max_upload_mb": settings.mdb_max_upload_mb, "size_bytes": content_length},
        )

    free_before = shutil.disk_usage(upload_dir).free
    if free_before < min_free_bytes + (content_length or 0):
        raise AppError(
            code="insufficient_disk_space",
            message=(
                f"Недостаточно свободного места на диске "
                f"(требуется резерв минимум {settings.mdb_min_free_space_mb} МБ)"
            ),
            http_status=507,
            details={
                "free_bytes": free_before,
                "min_free_space_mb": settings.mdb_min_free_space_mb,
            },
        )

    safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(orig_name).stem).strip("._") or "dbf_table"
    target_name = f"{safe_stem}_{uuid.uuid4().hex[:8]}{ext}"
    temp_path = upload_dir / f".tmp_{target_name}"
    final_path = upload_dir / target_name

    written = 0
    try:
        with temp_path.open("wb") as out:
            while True:
                chunk = stream.read(_CHUNK_SIZE)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise AppError(
                        code="file_too_large",
                        message=f"Размер файла превышает лимит {settings.mdb_max_upload_mb} МБ",
                        http_status=413,
                        details={
                            "max_upload_mb": settings.mdb_max_upload_mb,
                            "size_bytes": written,
                        },
                    )
                out.write(chunk)
        temp_path.replace(final_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        final_path.unlink(missing_ok=True)
        raise

    if written == 0:
        final_path.unlink(missing_ok=True)
        raise AppError(
            code="empty_upload",
            message="Загруженный файл пуст",
            http_status=400,
        )

    conn_label = _unique_connection_name((connection_name or "").strip() or Path(orig_name).stem)
    stored = create_connection(
        name=conn_label,
        kind="dbf",
        params={
            "folder_path": str(final_path),
            "encoding": encoding,
            "original_filename": orig_name,
            "size_bytes": written,
        },
        read_only=read_only,
    )

    return {
        "connection_id": stored.id,
        "connection_name": stored.name,
        "filename": orig_name,
        "file_path": str(final_path),
        "size_bytes": written,
        "encoding": encoding,
        "allowed_encodings": list(ALLOWED_DBF_ENCODINGS),
        "duration_ms": int((monotonic() - started) * 1000),
    }
