"""REST API серверов приложений HTTP (задача 17).

Серверы настраиваются на странице «Настройки» (карточка «Серверы приложений
(HTTP)»): адрес, опциональный токен, таймаут. Список файлов берется из
таблицы Files выбранной БД (как ArchiveFiles.jsp проекта Main), выбранный
файл скачивается с сервера по ссылке <base_url>/<Path>/<имя-до-точки>.zip
(без Path - <base_url>/Archive/<установка>/<имя-до-точки>.zip, задача 22),
распаковывается (zip) и подключается как источник данных; дополнительно
проверяется наличие файла в выбранной БД (журнал saunders + таблица files).
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.api.deps import current_role, require_admin, require_editor, visible_connection
from app.api.sync import _get_pool_manager
from app.models.http_servers import (
    HttpExtractedFile,
    HttpFileCheckPayload,
    HttpFileCheckResponse,
    HttpFileDownloadPayload,
    HttpFileDownloadResponse,
    HttpFileItem,
    HttpFilesListResponse,
    HttpServerAvailability,
    HttpServerCreate,
    HttpServerResponse,
    HttpServerTestPayload,
    HttpServerUpdate,
)
from app.services.audit import log_error, log_operation, resolve_request_user
from app.services.connections import ensure_connection_access, get_connection, get_connection_config
from app.services.http_servers import (
    DEFAULT_FILE_LOG_TABLE,
    DEFAULT_FILE_META_TABLE,
    check_file_in_db,
    check_http_availability,
    create_http_server,
    delete_http_server,
    download_and_register,
    get_http_download_limits,
    get_http_server,
    list_db_files,
    list_http_servers,
    update_http_server,
)
from app.services.metrics import measure_access

router = APIRouter(prefix="/api/http-servers", tags=["http-servers"])


def _ensure_visible(connection_id: int, request: Request) -> None:
    """Проверяет видимость подключения из тела запроса (не из пути)."""
    stored = get_connection(connection_id)
    ensure_connection_access(stored, current_role(request))


# --------------------------------------------------------------------------
# CRUD серверов приложений (панель «Настройки»)
# --------------------------------------------------------------------------


@router.get("", response_model=list[HttpServerResponse])
async def api_list_http_servers() -> list[HttpServerResponse]:
    """Список серверов приложений (токен не возвращается)."""
    servers = await asyncio.to_thread(list_http_servers)
    return [HttpServerResponse(**item) for item in servers]


@router.post(
    "", response_model=HttpServerResponse, status_code=201, dependencies=[Depends(require_admin)]
)
async def api_create_http_server(payload: HttpServerCreate, request: Request) -> HttpServerResponse:
    """Создание сервера приложений (администратор)."""
    actor = resolve_request_user(request)
    created = await asyncio.to_thread(
        create_http_server,
        name=payload.name,
        base_url=payload.base_url,
        token=payload.token,
        timeout_seconds=payload.timeout_seconds,
    )
    log_operation(
        user=actor,
        connection_id=None,
        action="http_server_create",
        object_name=created["name"],
        details={"base_url": created["base_url"], "has_token": created["has_token"]},
    )
    return HttpServerResponse(**created)


@router.put(
    "/{server_id}", response_model=HttpServerResponse, dependencies=[Depends(require_admin)]
)
async def api_update_http_server(
    server_id: int, payload: HttpServerUpdate, request: Request
) -> HttpServerResponse:
    """Изменение сервера; пустой token - удалить, отсутствие поля - не менять."""
    actor = resolve_request_user(request)
    updated = await asyncio.to_thread(
        update_http_server,
        server_id,
        name=payload.name,
        base_url=payload.base_url,
        token=payload.token,
        timeout_seconds=payload.timeout_seconds,
    )
    log_operation(
        user=actor,
        connection_id=None,
        action="http_server_update",
        object_name=updated["name"],
        details={"base_url": updated["base_url"], "has_token": updated["has_token"]},
    )
    return HttpServerResponse(**updated)


@router.delete(
    "/{server_id}", response_model=HttpServerResponse, dependencies=[Depends(require_admin)]
)
async def api_delete_http_server(server_id: int, request: Request) -> HttpServerResponse:
    """Удаление сервера приложений (скачанные файлы не затрагиваются)."""
    actor = resolve_request_user(request)
    deleted = await asyncio.to_thread(delete_http_server, server_id)
    log_operation(
        user=actor,
        connection_id=None,
        action="http_server_delete",
        object_name=deleted["name"],
        details={"base_url": deleted["base_url"]},
    )
    return HttpServerResponse(
        id=deleted["id"],
        name=deleted["name"],
        base_url=deleted["base_url"],
        has_token=False,
        timeout_seconds=0.0,
    )


@router.post("/test", response_model=HttpServerAvailability, dependencies=[Depends(require_admin)])
async def api_test_http_server_draft(
    payload: HttpServerTestPayload, request: Request
) -> HttpServerAvailability:
    """Проверка доступности адреса из формы (до сохранения)."""
    actor = resolve_request_user(request)
    result = await asyncio.to_thread(
        check_http_availability,
        payload.base_url,
        token=payload.token,
        timeout=payload.timeout_seconds,
    )
    log_operation(
        user=actor,
        connection_id=None,
        action="http_server_check",
        object_name=payload.base_url,
        details={"reachable": result.get("reachable"), "status": result.get("status")},
    )
    return HttpServerAvailability(**result)


@router.post(
    "/{server_id}/test",
    response_model=HttpServerAvailability,
    dependencies=[Depends(require_admin)],
)
async def api_test_http_server_saved(server_id: int, request: Request) -> HttpServerAvailability:
    """Проверка доступности сохраненного сервера приложений."""
    actor = resolve_request_user(request)
    server = await asyncio.to_thread(get_http_server, server_id)
    result = await asyncio.to_thread(
        check_http_availability,
        server.base_url,
        token=server.token,
        timeout=server.timeout_seconds,
    )
    log_operation(
        user=actor,
        connection_id=None,
        action="http_server_check",
        object_name=server.name,
        details={"reachable": result.get("reachable"), "status": result.get("status")},
    )
    return HttpServerAvailability(**result)


@router.get("/limits")
async def api_http_download_limits() -> dict[str, Any]:
    """Лимиты скачивания: каталог, максимальные размеры, свободное место."""
    return await asyncio.to_thread(get_http_download_limits)


# --------------------------------------------------------------------------
# Список файлов таблицы Files выбранной БД
# --------------------------------------------------------------------------


@router.get(
    "/files",
    response_model=HttpFilesListResponse,
    dependencies=[Depends(visible_connection)],
)
async def api_list_db_files(
    request: Request,
    connection_id: int = Query(...),
    server_id: int | None = Query(default=None),
    database: str | None = Query(default=None),
    file_meta_table: str = Query(default=DEFAULT_FILE_META_TABLE),
    search: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
    sort: str = Query(default="id", pattern="^(id|name|date|machine|size|path)$"),
    sort_order: str = Query(default="desc", pattern="^(asc|desc)$"),
) -> HttpFilesListResponse:
    """Файлы из таблицы Files выбранной БД - как таблица ArchiveFiles.jsp.

    Если задан server_id, каждая строка содержит готовую ссылку на
    скачивание <base_url>/<Path>/<имя-до-точки>.zip (построена по колонкам
    Path и Name; без Path - <base_url>/Archive/<Dir>/<имя-до-точки>.zip,
    папка архива - machines.Dir по числовому Machine: Dir - папка на
    сервере, Name - только подпись в machine_name) и имя установки в
    machine_name (machines.Name, как GetMachineByID в колонке «Установка»).
    """
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        config = get_connection_config(connection_id)
        base_url = ""
        if server_id is not None:
            base_url = get_http_server(server_id).base_url
        with measure_access(connection_id, "http_files_list"):
            with pool_manager.checkout(connection_id, config) as db:
                return list_db_files(
                    db,
                    kind=config.kind,
                    database=database,
                    file_meta_table=file_meta_table,
                    search=search,
                    page=page,
                    page_size=page_size,
                    sort=sort,
                    sort_order=sort_order,
                    base_url=base_url,
                )

    listing = await asyncio.to_thread(_run)
    return HttpFilesListResponse(
        items=[HttpFileItem(**item) for item in listing["items"]],
        total=listing["total"],
        page=listing["page"],
        page_size=listing["page_size"],
        file_meta_table=listing["file_meta_table"],
    )


# --------------------------------------------------------------------------
# Проверка наличия файла в выбранной БД
# --------------------------------------------------------------------------


@router.post("/check-file", response_model=HttpFileCheckResponse)
async def api_check_file_in_db(
    payload: HttpFileCheckPayload, request: Request
) -> HttpFileCheckResponse:
    """Проверка: есть ли файл в выбранной БД (saunders + files)."""
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        _ensure_visible(payload.connection_id, request)
        config = get_connection_config(payload.connection_id)
        with measure_access(payload.connection_id, "http_files_check"):
            with pool_manager.checkout(payload.connection_id, config) as db:
                return check_file_in_db(
                    db,
                    kind=config.kind,
                    database=payload.database,
                    name=payload.name,
                    file_id=payload.file_id,
                    file_log_table=payload.file_log_table or DEFAULT_FILE_LOG_TABLE,
                    file_meta_table=payload.file_meta_table or DEFAULT_FILE_META_TABLE,
                )

    try:
        result = await asyncio.to_thread(_run)
    except Exception as exc:
        log_error(
            user=actor,
            connection_id=payload.connection_id,
            source="http_servers.check_file",
            message=str(exc),
            error_code=getattr(exc, "code", None),
            exc=exc,
            context={"name": payload.name, "file_id": payload.file_id},
        )
        raise
    log_operation(
        user=actor,
        connection_id=payload.connection_id,
        action="http_file_check",
        object_name=payload.name,
        details={"exists": result.get("exists"), "file_id": payload.file_id},
    )
    return HttpFileCheckResponse(**result)


# --------------------------------------------------------------------------
# Скачивание архива, распаковка, подключение источников
# --------------------------------------------------------------------------


@router.post(
    "/{server_id}/download",
    response_model=HttpFileDownloadResponse,
    dependencies=[Depends(require_editor)],
)
async def api_download_file(
    server_id: int, payload: HttpFileDownloadPayload, request: Request
) -> HttpFileDownloadResponse:
    """Скачивает выбранный файл с сервера приложений, распаковывает zip
    и подключает распакованные файлы как источники данных.

    Ссылка строится как в списке файлов: <base_url>/<Path>/<Name>.zip,
    без Path - <base_url>/Archive/<Dir>/<Name>.zip, где папка архива -
    machines.Dir по числовому Machine (Name - только подпись «Установка»;
    при заданном connection_id машины читаются из выбранной БД).

    При заданном connection_id дополнительно проверяет наличие файла в
    выбранной БД (журнал saunders + таблица files) - итог в поле db_check.
    """
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        server = get_http_server(server_id)
        adapter_ctx: dict[str, Any] = {}
        if payload.connection_id is not None:
            _ensure_visible(payload.connection_id, request)
            config = get_connection_config(payload.connection_id)
            adapter_ctx["config"] = config
        with_adapter = adapter_ctx.get("config")
        if with_adapter is not None:
            # адаптер берется на время скачивания: проверка в БД выполняется
            # до распаковки, соединение возвращается в пул сразу после
            with measure_access(payload.connection_id, "http_file_download"):
                with pool_manager.checkout(payload.connection_id, with_adapter) as db:
                    return download_and_register(
                        server,
                        name=payload.name,
                        path=payload.path,
                        file_id=payload.file_id,
                        machine=payload.machine or "",
                        adapter=db,
                        kind=with_adapter.kind,
                        database=payload.database,
                        file_log_table=payload.file_log_table or DEFAULT_FILE_LOG_TABLE,
                        file_meta_table=payload.file_meta_table or DEFAULT_FILE_META_TABLE,
                        connect=payload.connect,
                    )
        return download_and_register(
            server,
            name=payload.name,
            path=payload.path,
            file_id=payload.file_id,
            machine=payload.machine or "",
            connect=payload.connect,
        )

    try:
        result = await asyncio.to_thread(_run)
    except Exception as exc:
        log_error(
            user=actor,
            connection_id=payload.connection_id,
            source="http_servers.download",
            message=str(exc),
            error_code=getattr(exc, "code", None),
            exc=exc,
            context={"server_id": server_id, "name": payload.name, "path": payload.path},
        )
        raise
    log_operation(
        user=actor,
        connection_id=None,
        action="http_file_download",
        object_name=payload.name,
        details={
            "server_id": server_id,
            "url": result["url"],
            "size_bytes": result["size_bytes"],
            "connections_created": result["connections_created"],
            "db_check_exists": (result.get("db_check") or {}).get("exists"),
        },
        duration_ms=result.get("duration_ms"),
    )
    return HttpFileDownloadResponse(
        server_id=result["server_id"],
        url=result["url"],
        filename=result["filename"],
        file_path=result["file_path"],
        size_bytes=result["size_bytes"],
        duration_ms=result["duration_ms"],
        extracted=[HttpExtractedFile(**entry) for entry in result["extracted"]],
        connections_created=result["connections_created"],
        db_check=HttpFileCheckResponse(**result["db_check"]) if result.get("db_check") else None,
    )
