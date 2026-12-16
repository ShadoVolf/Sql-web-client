"""REST API архивации файлов установок (по образцу Transat_Archive).

Отправка файлов в архив (строки данных -> <таблица>_archive, флаг Archive = 1
в saunders/files) и возврат из архива; предпросмотр без изменений БД;
параметры автоматизации - старше N месяцев и/или оставить N свежих файлов
установки. Каждая операция журналируется (operation_log), ошибки пишутся в
error_log с отправкой в Rocket.Chat (category file_archive).
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Request

from app.api.deps import require_editor, visible_connection
from app.api.sync import _get_pool_manager
from app.models.file_archive import (
    FileArchivePreviewRequest,
    FileArchiveResponse,
    FileArchiveRestoreRequest,
    FileArchiveRunRequest,
)
from app.services.audit import log_error, resolve_request_user
from app.services.connections import get_connection_config
from app.services.file_archive import (
    FileArchiveParams,
    archive_files,
    preview_file_archive,
    restore_files,
)
from app.services.measure_files import ensure_measure_kind
from app.services.metrics import measure_access

router = APIRouter(
    prefix="/api/file-archive",
    tags=["file-archive"],
    dependencies=[Depends(visible_connection)],
)


def _params(
    payload: FileArchivePreviewRequest | FileArchiveRunRequest | FileArchiveRestoreRequest,
) -> FileArchiveParams:
    """FileArchiveParams из тела запроса."""
    return FileArchiveParams(
        older_than_months=payload.older_than_months,
        keep_last=payload.keep_last,
        machine_name=payload.machine_name,
        machine_type=payload.machine_type,
        file_ids=list(payload.file_ids or []),
        tables=payload.tables or None,
        auto_create=getattr(payload, "auto_create", False),
        stop_on_error=getattr(payload, "stop_on_error", False),
    )


def _error_context(payload: Any, direction: str) -> dict[str, Any]:
    return {
        "direction": direction,
        "older_than_months": payload.older_than_months,
        "keep_last": payload.keep_last,
        "machine_name": payload.machine_name,
        "machine_type": payload.machine_type,
        "file_ids": payload.file_ids,
    }


@router.post("/{connection_id}/preview", response_model=FileArchiveResponse)
async def api_file_archive_preview(
    connection_id: int,
    payload: FileArchivePreviewRequest,
    request: Request,
) -> FileArchiveResponse:
    """Предпросмотр файлов, попадающих под параметры перемещения.

    Ничего не изменяет: возвращает список кандидатов (archive - неархивные
    файлы старше N месяцев за пределами N свежих; restore - архивные).
    """
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        try:
            config = get_connection_config(connection_id)
            ensure_measure_kind(config.kind)
            with measure_access(connection_id, "file_archive_preview"):
                with pool_manager.checkout(connection_id, config) as db:
                    return preview_file_archive(
                        db,
                        kind=config.kind,
                        database=payload.database,
                        direction=payload.direction,
                        params=_params(payload),
                    )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="file_archive.preview",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context=_error_context(payload, payload.direction),
            )
            raise

    result = await asyncio.to_thread(_run)
    return FileArchiveResponse(**result)


@router.post(
    "/{connection_id}/archive",
    response_model=FileArchiveResponse,
    dependencies=[Depends(require_editor)],
)
async def api_file_archive_run(
    connection_id: int,
    payload: FileArchiveRunRequest,
    request: Request,
) -> FileArchiveResponse:
    """Отправляет файлы установок в архив.

    Строки данных файла копируются в таблицы <имя>_archive и удаляются из
    основных; журнал saunders и метаданные files получают Archive = 1 (как
    Move_To_Archive.py + Set_FIles_Archive_Attribute.py). file_ids - ручной
    выбор; иначе отбор по возрасту/keep_last. dry_run - только отчет.
    """
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        try:
            config = get_connection_config(connection_id)
            ensure_measure_kind(config.kind)
            with measure_access(connection_id, "file_archive_archive"):
                with pool_manager.checkout(connection_id, config) as db:
                    return archive_files(
                        db,
                        kind=config.kind,
                        database=payload.database,
                        params=_params(payload),
                        dry_run=payload.dry_run,
                        user=actor,
                        connection_id=connection_id,
                    )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="file_archive.archive",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context=_error_context(payload, "archive"),
            )
            raise

    result = await asyncio.to_thread(_run)
    return FileArchiveResponse(**result)


@router.post(
    "/{connection_id}/restore",
    response_model=FileArchiveResponse,
    dependencies=[Depends(require_editor)],
)
async def api_file_archive_restore(
    connection_id: int,
    payload: FileArchiveRestoreRequest,
    request: Request,
) -> FileArchiveResponse:
    """Возвращает архивные файлы в основную таблицу (перемещение обратно).

    Строки данных копируются из <имя>_archive в основные таблицы и
    удаляются из архива; saunders/files получают Archive = 0. file_ids -
    ручной выбор; иначе все архивные файлы под фильтрами установки.
    """
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        try:
            config = get_connection_config(connection_id)
            ensure_measure_kind(config.kind)
            with measure_access(connection_id, "file_archive_restore"):
                with pool_manager.checkout(connection_id, config) as db:
                    return restore_files(
                        db,
                        kind=config.kind,
                        database=payload.database,
                        params=_params(payload),
                        dry_run=payload.dry_run,
                        user=actor,
                        connection_id=connection_id,
                    )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="file_archive.restore",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context=_error_context(payload, "restore"),
            )
            raise

    result = await asyncio.to_thread(_run)
    return FileArchiveResponse(**result)
