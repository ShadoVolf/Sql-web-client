"""REST API просмотра файлов QCC (Настройки + Спецификации).

Источники файла: путь на сервере (обозреватель), загрузка с компьютера
(data/uploads/qcc) и подключение mdb с file_path на .qcc. Чтение - бэкендами
mdb-адаптера (pyodbc / mdbtools / access-parser), просмотр только на чтение.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile

from app.api.deps import require_editor, visible_connection
from app.api.sync import _get_pool_manager
from app.core.errors import AppError
from app.models.qcc_viewer import QccListResponse, QccViewResponse
from app.services.audit import log_error, log_operation, resolve_request_user
from app.services.connections import get_connection_config
from app.services.metrics import measure_access
from app.services.qcc_viewer import (
    QCC_EXTENSION,
    list_qcc_uploads,
    qcc_upload_limits,
    save_qcc_upload,
    view_qcc_connection,
    view_qcc_file,
)

router = APIRouter(prefix="/api/qcc-viewer", tags=["qcc-viewer"])


@router.get("/list", response_model=QccListResponse)
async def api_qcc_list() -> QccListResponse:
    """Загруженные .qcc (страница «Файлы» и просмотрщик) + лимиты загрузки."""

    def _run() -> dict[str, Any]:
        return {
            "files": list_qcc_uploads(),
            "limits": qcc_upload_limits(),
        }

    data = await asyncio.to_thread(_run)
    return QccListResponse(**data)


@router.get("/view", response_model=QccViewResponse)
async def api_qcc_view(
    request: Request,
    path: str = Query(..., min_length=1, description="Путь к файлу .qcc на сервере"),
) -> QccViewResponse:
    """Просмотр QCC по пути на сервере: настройки и спецификации файла."""

    actor = resolve_request_user(request)

    def _run() -> dict[str, Any]:
        try:
            return view_qcc_file(Path(path))
        except AppError:
            raise
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=None,
                source="qcc_viewer.view",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"path": path},
            )
            raise

    view = await asyncio.to_thread(_run)
    log_operation(
        user=actor,
        connection_id=None,
        action="qcc_viewer_view",
        object_name=view["file"]["name"],
        details={
            "path": view["file"]["path"],
            "size_bytes": view["file"]["size_bytes"],
            "settings_total": view["settings"]["total"],
            "spec_rows": len(view["specifications"]["rows"]),
        },
        duration_ms=view["duration_ms"],
    )
    return QccViewResponse(**view)


@router.post("/upload", response_model=QccViewResponse, dependencies=[Depends(require_editor)])
async def api_qcc_upload(
    request: Request,
    file: Annotated[UploadFile, File(description="Файл .qcc с компьютера")],
) -> QccViewResponse:
    """Загружает .qcc в data/uploads/qcc (без подключения в БД) и возвращает представление."""

    actor = resolve_request_user(request)
    content_length_raw = request.headers.get("content-length")
    content_length = (
        int(content_length_raw) if content_length_raw and content_length_raw.isdigit() else None
    )

    def _run() -> dict[str, Any]:
        try:
            saved = save_qcc_upload(
                filename=file.filename or "",
                stream=file.file,
                content_length=content_length,
            )
            log_operation(
                user=actor,
                connection_id=None,
                action="qcc_viewer_upload",
                object_name=saved["filename"],
                details={
                    "path": saved["path"],
                    "size_bytes": saved["size_bytes"],
                },
                duration_ms=saved["duration_ms"],
            )
            return view_qcc_file(Path(saved["path"]), display_name=saved["filename"])
        except AppError:
            raise
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=None,
                source="qcc_viewer.upload",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"filename": file.filename},
            )
            raise

    view = await asyncio.to_thread(_run)
    return QccViewResponse(**view)


@router.get(
    "/view-connection/{connection_id}",
    response_model=QccViewResponse,
    dependencies=[Depends(visible_connection)],
)
async def api_qcc_view_connection(connection_id: int, request: Request) -> QccViewResponse:
    """Просмотр QCC через подключение mdb, чей file_path указывает на .qcc."""

    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        try:
            config = get_connection_config(connection_id)
            if config.kind != "mdb":
                raise AppError(
                    code="qcc_connection_kind",
                    message=f"Ожидается подключение mdb, получен {config.kind}",
                    http_status=400,
                )
            file_path = str(config.file_path or config.params.get("file_path") or "")
            if not file_path.lower().endswith(QCC_EXTENSION):
                raise AppError(
                    code="qcc_connection_not_qcc",
                    message="Подключение mdb указывает не на файл .qcc",
                    http_status=400,
                )
            path = Path(file_path)
            if not path.exists() or not path.is_file():
                raise AppError(
                    code="qcc_file_not_found",
                    message=f"Файл QCC не найден: {path}",
                    http_status=404,
                )
            with measure_access(connection_id, "qcc_viewer"):
                with pool_manager.checkout(connection_id, config) as db:
                    return view_qcc_connection(db, file_path=path)
        except AppError:
            raise
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="qcc_viewer.view_connection",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"connection_id": connection_id},
            )
            raise

    view = await asyncio.to_thread(_run)
    log_operation(
        user=actor,
        connection_id=connection_id,
        action="qcc_viewer_view",
        object_name=view["file"]["name"],
        details={
            "path": view["file"]["path"],
            "settings_total": view["settings"]["total"],
            "spec_rows": len(view["specifications"]["rows"]),
        },
        duration_ms=view["duration_ms"],
    )
    return QccViewResponse(**view)
