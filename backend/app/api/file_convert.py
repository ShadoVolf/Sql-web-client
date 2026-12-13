"""REST API универсальной конвертации форматов файлов (Этап 28).

Открыть один файл и преобразовать его в другой формат: файл загружается
через POST /api/file-convert (multipart), сервер читает его, переводит
в промежуточное представление таблиц и собирает файл желаемого формата.
Форматы: вход - .dbf/.mdt/.mdb/.accdb/.qcc/.run/.db/.sqlite/.csv/.xlsx/.json,
выход - csv/xlsx/json/sqlite(.db)/dbf/mdt/mdb (services/file_convert.py).

Отдельный сценарий - сохранение файла измерений из БД в желаемом
формате - реализован на эндпоинте export-native measure_files
(MeasureFileNativeExportRequest.format, файл любой установки, включая
ТЧХ2200).
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response

from app.api.deps import require_viewer
from app.core.config import get_settings
from app.core.errors import AppError
from app.services.audit import log_error, log_operation, resolve_request_user
from app.services.file_convert import DBF_ENCODINGS, convert_file, formats_report
from urllib.parse import quote

router = APIRouter(prefix="/api/file-convert", tags=["file-convert"])


@router.get("/formats", dependencies=[Depends(require_viewer)])
async def api_convert_formats() -> dict[str, Any]:
    """Каталог форматов конвертера: вход, выход, кодировки DBF/MDT.

    mdb_writer_available сообщает, собран ли MDB-писатель (JRE +
    tools/mdb-writer) - при false экспорт в .mdb недоступен.
    """
    return formats_report()


@router.post("", dependencies=[Depends(require_viewer)])
async def api_convert_file(
    request: Request,
    file: Annotated[UploadFile, File()],
    target_format: Annotated[str, Form()],
    encoding: Annotated[str, Form()] = "cp866",
) -> Response:
    """Преобразует загруженный файл в целевой формат.

    file - исходный файл (.dbf/.mdt/.mdb/.accdb/.qcc/.run/.db/.sqlite/
    .csv/.xlsx/.json); target_format - один из выходных форматов каталога
    (csv/xlsx/json/sqlite/dbf/mdt/mdb); encoding - кодировка чтения
    DBF/MDT (cp866/cp1251, по умолчанию cp866). Ответ - файл-приемник
    с именем источника и новым расширением.
    """
    actor = resolve_request_user(request)
    original_name = Path(file.filename or "").name or "source"
    settings = get_settings()
    max_bytes = max(1, settings.mdb_max_upload_mb) * 1024 * 1024

    content_length_raw = request.headers.get("content-length")
    content_length = (
        int(content_length_raw) if content_length_raw and content_length_raw.isdigit() else None
    )
    if content_length is not None and content_length > max_bytes:
        raise AppError(
            code="file_too_large",
            message=(
                f"Файл больше лимита ({settings.mdb_max_upload_mb} МБ): "
                f"{content_length} байт"
            ),
            http_status=413,
        )

    def _run() -> Response:
        try:
            if encoding not in DBF_ENCODINGS:
                raise AppError(
                    code="convert_bad_encoding",
                    message=(
                        f"Неподдерживаемая кодировка '{encoding}'. Доступны: "
                        + ", ".join(DBF_ENCODINGS)
                    ),
                    http_status=400,
                )
            with TemporaryDirectory(prefix="file_convert_") as work_dir:
                source_path = Path(work_dir) / original_name
                size = 0
                with source_path.open("wb") as sink:
                    while True:
                        chunk = file.file.read(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > max_bytes:
                            raise AppError(
                                code="file_too_large",
                                message=(
                                    f"Файл больше лимита ({settings.mdb_max_upload_mb} МБ)"
                                ),
                                http_status=413,
                            )
                        sink.write(chunk)
                result = convert_file(
                    source_path,
                    original_name,
                    target_format=target_format,
                    encoding=encoding,
                )
            log_operation(
                user=actor,
                connection_id=None,
                action="file_convert",
                object_name=original_name,
                details={
                    "source_format": result.source_format,
                    "target_format": result.target_format,
                    "encoding": encoding,
                    "tables": result.tables,
                    "rows": result.row_count,
                    "result_name": result.filename,
                    "size_bytes": len(result.content),
                },
                rows_affected=result.row_count,
            )
            ascii_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", result.filename).strip("_.") or "converted"
            disposition = (
                f'attachment; filename="{ascii_name}"; '
                f"filename*=UTF-8''{quote(result.filename)}"
            )
            return Response(
                content=result.content,
                media_type=result.media_type,
                headers={"Content-Disposition": disposition},
            )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=None,
                source="file_convert",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"filename": original_name, "target_format": target_format},
            )
            raise

    try:
        return await asyncio.to_thread(_run)
    finally:
        await file.close()
