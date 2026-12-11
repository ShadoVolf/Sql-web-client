"""Загрузка файлов Access (.mdb/.accdb/.qcc/.run) на сервер с контролем размера и свободного места (P4.4, Этап 16)."""

from __future__ import annotations

import re
import shutil
import uuid
from pathlib import Path
from time import monotonic
from typing import Any, BinaryIO

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.adapters.mdb_adapter import MDB_FILE_EXTENSIONS
from app.services.connections import create_connection, unique_connection_name

# Допустимые расширения единны с адаптером: .mdb, .accdb, .qcc, .run (Этап 16)
ALLOWED_MDB_EXTENSIONS = set(MDB_FILE_EXTENSIONS)
_CHUNK_SIZE = 1024 * 1024  # 1 MiB


def ensure_upload_dir() -> Path:
    """Создает и возвращает каталог для загружаемых файлов .mdb."""
    upload_dir = get_settings().upload_dir
    upload_dir.mkdir(parents=True, exist_ok=True)
    return upload_dir


def get_mdb_upload_limits() -> dict[str, Any]:
    """Возвращает лимиты загрузки и текущее свободное место на диске."""
    settings = get_settings()
    upload_dir = ensure_upload_dir()
    free_bytes = shutil.disk_usage(upload_dir).free
    return {
        "upload_dir": str(upload_dir),
        "max_upload_mb": settings.mdb_max_upload_mb,
        "min_free_space_mb": settings.mdb_min_free_space_mb,
        "free_space_mb": round(free_bytes / (1024 * 1024), 2),
        "allowed_extensions": sorted(ALLOWED_MDB_EXTENSIONS),
    }


def _unique_mdb_name(base: str) -> str:
    # Числовой индекс при дубликате, как для .dbf/.mdt (Этап 15)
    return unique_connection_name(base)


def save_mdb_upload(
    *,
    filename: str,
    stream: BinaryIO,
    content_length: int | None = None,
    connection_name: str | None = None,
    read_only: bool = True,
) -> dict[str, Any]:
    """Сохраняет загруженный файл Access (.mdb/.accdb/.qcc/.run) с проверкой расширения, лимита размера и места на диске."""
    started = monotonic()
    settings = get_settings()
    orig_name = Path(filename or "database.mdb").name
    ext = Path(orig_name).suffix.lower()
    if ext not in ALLOWED_MDB_EXTENSIONS:
        raise AppError(
            code="invalid_file_extension",
            message=f"Допустимы только файлы {', '.join(sorted(ALLOWED_MDB_EXTENSIONS))}, получен '{ext or 'без расширения'}'",
            http_status=400,
        )

    upload_dir = ensure_upload_dir()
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
    needed_with_reserve = min_free_bytes + (content_length or 0)
    if free_before < needed_with_reserve:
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

    safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(orig_name).stem).strip("._") or "access_db"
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

        free_after = shutil.disk_usage(upload_dir).free
        if free_after < min_free_bytes:
            raise AppError(
                code="insufficient_disk_space",
                message=(
                    f"Недостаточно свободного места на диске после записи "
                    f"(резерв {settings.mdb_min_free_space_mb} МБ)"
                ),
                http_status=507,
                details={
                    "free_bytes": free_after,
                    "min_free_space_mb": settings.mdb_min_free_space_mb,
                },
            )
        temp_path.replace(final_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        final_path.unlink(missing_ok=True)
        raise

    if written == 0:
        final_path.unlink(missing_ok=True)
        raise AppError(
            code="empty_upload",
            message="Загруженный файл .mdb пуст",
            http_status=400,
        )

    conn_label = _unique_mdb_name((connection_name or "").strip() or Path(orig_name).stem)
    stored = create_connection(
        name=conn_label,
        kind="mdb",
        params={
            "file_path": str(final_path),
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
        "free_space_mb": round(free_after / (1024 * 1024), 2),
        "duration_ms": int((monotonic() - started) * 1000),
    }
