"""REST API архива ПСИ | Протоколы (перенос выбранных протоколов в архив).

Предпросмотр карточек протоколов, отправка выбранных протоколов в архив
(psidata/psidatatemp -> psidata_archive/psidatatemp_archive) и возврат
обратно. Каждая операция журналируется (operation_log), ошибки пишутся
в error_log (источник psi_archive.*) с отправкой в Rocket.Chat.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Request

from app.api.deps import require_editor, visible_connection
from app.api.sync import _get_pool_manager
from app.models.psi_archive import (
    PsiArchivePreviewRequest,
    PsiArchiveResponse,
    PsiArchiveRunRequest,
    PsiRowCandidateItem,
    PsiRowMoveOutcomeItem,
)
from app.services.audit import log_error, resolve_request_user
from app.services.connections import get_connection_config
from app.services.metrics import measure_access
from app.services.psi_archive import (
    archive_protocols,
    preview_psi_archive,
    restore_protocols,
)

router = APIRouter(
    prefix="/api/psi-archive",
    tags=["psi-archive"],
    dependencies=[Depends(visible_connection)],
)


def _error_context(payload: Any, direction: str) -> dict[str, Any]:
    return {
        "direction": direction,
        "tables": payload.tables,
        "key_column": payload.key_column,
        "row_ids": getattr(payload, "row_ids", None),
    }


def _response(result: dict[str, Any]) -> PsiArchiveResponse:
    return PsiArchiveResponse(
        direction=result["direction"],
        dry_run=result["dry_run"],
        tables=result["tables"],
        key_column=result["key_column"],
        candidates=[PsiRowCandidateItem(**item) for item in result["candidates"]],
        outcomes=[PsiRowMoveOutcomeItem(**item) for item in result["outcomes"]],
        moved=result["moved"],
        failed=result["failed"],
        rows=result["rows"],
        duration_ms=result["duration_ms"],
    )


@router.post("/{connection_id}/preview", response_model=PsiArchiveResponse)
async def api_psi_archive_preview(
    connection_id: int,
    payload: PsiArchivePreviewRequest,
    request: Request,
) -> PsiArchiveResponse:
    """Предпросмотр протоколов (или архивных строк) без изменений БД.

    direction=archive - строки psidata (что можно отправить), restore -
    строки psidata_archive (что можно вернуть).
    """
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "psi_archive_preview"):
                with pool_manager.checkout(connection_id, config) as db:
                    return preview_psi_archive(
                        db,
                        kind=config.kind,
                        database=payload.database,
                        direction=payload.direction,
                        tables=payload.tables or None,
                        key_column=payload.key_column,
                        limit=payload.limit,
                    )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="psi_archive.preview",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context=_error_context(payload, payload.direction),
            )
            raise

    result = await asyncio.to_thread(_run)
    return _response(result)


@router.post(
    "/{connection_id}/archive",
    response_model=PsiArchiveResponse,
    dependencies=[Depends(require_editor)],
)
async def api_psi_archive_run(
    connection_id: int,
    payload: PsiArchiveRunRequest,
    request: Request,
) -> PsiArchiveResponse:
    """Отправляет выбранные протоколы ПСИ в архив.

    Строки выбранных протоколов копируются в psidata_archive и
    psidatatemp_archive и удаляются из основных таблиц (как add_to_Archie
    в Transat_Archive, но только для выбранных row_ids). dry_run - только
    отчет.
    """
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "psi_archive_archive"):
                with pool_manager.checkout(connection_id, config) as db:
                    return archive_protocols(
                        db,
                        kind=config.kind,
                        database=payload.database,
                        tables=payload.tables or None,
                        key_column=payload.key_column,
                        row_ids=payload.row_ids,
                        dry_run=payload.dry_run,
                        auto_create=payload.auto_create,
                        stop_on_error=payload.stop_on_error,
                        user=actor,
                        connection_id=connection_id,
                    )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="psi_archive.archive",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context=_error_context(payload, "archive"),
            )
            raise

    result = await asyncio.to_thread(_run)
    return _response(result)


@router.post(
    "/{connection_id}/restore",
    response_model=PsiArchiveResponse,
    dependencies=[Depends(require_editor)],
)
async def api_psi_archive_restore(
    connection_id: int,
    payload: PsiArchiveRunRequest,
    request: Request,
) -> PsiArchiveResponse:
    """Возвращает выбранные протоколы ПСИ из архива (перемещение обратно).

    Строки копируются из psidata_archive/psidatatemp_archive в основные
    таблицы и удаляются из архива. dry_run - только отчет.
    """
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        try:
            config = get_connection_config(connection_id)
            with measure_access(connection_id, "psi_archive_restore"):
                with pool_manager.checkout(connection_id, config) as db:
                    return restore_protocols(
                        db,
                        kind=config.kind,
                        database=payload.database,
                        tables=payload.tables or None,
                        key_column=payload.key_column,
                        row_ids=payload.row_ids,
                        dry_run=payload.dry_run,
                        stop_on_error=payload.stop_on_error,
                        user=actor,
                        connection_id=connection_id,
                    )
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="psi_archive.restore",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context=_error_context(payload, "restore"),
            )
            raise

    result = await asyncio.to_thread(_run)
    return _response(result)
