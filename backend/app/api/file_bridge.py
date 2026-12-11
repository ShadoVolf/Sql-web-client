"""REST API моста «файл <-> БД» (Этап 18): запись открытого файла в MySQL,
преобразование таблицы MySQL в файл, живой лог и журнал с очисткой."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field

from app.api.deps import require_editor
from app.services.audit import log_error, log_operation, resolve_request_user
from app.services.connections import get_connection
from app.services.events import publish_event
from app.services.file_bridge import (
    BRIDGE_BATCH_SIZE,
    clear_bridge_runs,
    delete_bridge_run,
    get_bridge_run,
    list_bridge_runs,
    run_db_to_file,
    run_file_to_db,
    try_start_bridge_run,
)
from app.services.pool import ConnectionPoolManager
from app.services.sync_live_log import DEFAULT_ENTRY_LIMIT, LIVE_LOG_STORE
from app.core.errors import AppError
import threading

router = APIRouter(prefix="/api/file-bridge", tags=["file-bridge"])

logger = logging.getLogger(__name__)

# Фоновые прогоны моста этого воркера + их события остановки (как у синхронизации)
_background_runs: set[asyncio.Task[None]] = set()
_bridge_run_registry: dict[int, threading.Event] = {}


def _get_pool_manager(request: Request) -> ConnectionPoolManager:
    mgr = getattr(request.app.state, "pool_manager", None)
    if mgr is None:
        mgr = ConnectionPoolManager()
        request.app.state.pool_manager = mgr
    return mgr


class FileToDbRequest(BaseModel):
    file_connection_id: int = Field(..., description="Подключение файла (.dbf/.mdt или staging)")
    file_table: str = Field(..., min_length=1, description="Таблица/файл источника")
    db_connection_id: int = Field(..., description="Подключение MySQL")
    db_table: str = Field(..., min_length=1, description="Таблица приемника в MySQL")
    mode: str = Field(default="replace", description="replace - очистить таблицу, append - дописать")
    create_table: bool = Field(default=True, description="Создать таблицу, если ее нет")


class DbToFileRequest(BaseModel):
    db_connection_id: int = Field(..., description="Подключение MySQL")
    db_table: str = Field(..., min_length=1, description="Таблица MySQL")
    file_table: str | None = Field(
        default=None, description="Имя для файла и dbf-подключения (по умолчанию - имя таблицы)"
    )


def _run_bg(request: Request, run_id: int, coro_factory) -> None:
    """Запускает прогон моста в фоновом потоке со страховкой статуса running."""
    bg = asyncio.create_task(coro_factory())
    _background_runs.add(bg)
    bg.add_done_callback(_background_runs.discard)
    bg.add_done_callback(lambda finished, run_id=run_id: _fail_abandoned_run(run_id, finished))


def _fail_abandoned_run(run_id: int, task: asyncio.Task[None]) -> None:
    """Прогон не должен навсегда остаться running, если поток упал вне run_*."""
    from app.services.file_bridge import finish_bridge_run, get_bridge_run

    if task.cancelled():
        return
    exc = task.exception()
    if exc is None:
        return
    logger.error("Фоновый прогон моста id=%s упал: %s: %s", run_id, type(exc).__name__, exc)
    try:
        # Перезаписываем только зависший running: финальный статус, который
        # run_file_to_db/run_db_to_file уже записали сами, не трогаем
        current = get_bridge_run(run_id)
        if current.get("status") == "running":
            finish_bridge_run(
                run_id,
                status="error",
                message=f"Прервано из-за внутренней ошибки: {type(exc).__name__}: {exc}",
            )
    except Exception:
        logger.exception("Не удалось пометить упавший прогон моста id=%s", run_id)
    finally:
        _bridge_run_registry.pop(run_id, None)


@router.post(
    "/file-to-db",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_editor)],
)
async def api_file_to_db(payload: FileToDbRequest, request: Request) -> dict[str, Any]:
    """Записывает открытый файл в таблицу MySQL (в фоне, живой лог + журнал)."""
    actor = resolve_request_user(request)
    if payload.mode not in ("replace", "append"):
        raise AppError(
            code="invalid_bridge_mode",
            message=f"Неизвестный режим: {payload.mode!r} (допустимы replace, append)",
            http_status=400,
        )
    # Подключения проверяются до регистрации прогона: несуществующий
    # connection_id упал бы на внешнем ключе bridge_runs
    await asyncio.to_thread(get_connection, payload.file_connection_id)
    await asyncio.to_thread(get_connection, payload.db_connection_id)
    run_id = try_start_bridge_run(
        direction="file_to_db",
        mode=payload.mode,
        file_connection_id=payload.file_connection_id,
        db_connection_id=payload.db_connection_id,
        file_table=payload.file_table,
        db_table=payload.db_table,
        file_path=None,
        user=actor,
    )
    pool_manager = _get_pool_manager(request)
    stop_event = threading.Event()
    _bridge_run_registry[run_id] = stop_event

    def _thread_run() -> None:
        try:
            run_file_to_db(
                run_id=run_id,
                pool_manager=pool_manager,
                file_connection_id=payload.file_connection_id,
                file_table=payload.file_table,
                db_connection_id=payload.db_connection_id,
                db_table=payload.db_table,
                mode=payload.mode,
                create_table=payload.create_table,
                user=actor,
                stop_event=stop_event,
            )
        finally:
            _bridge_run_registry.pop(run_id, None)

    _run_bg(request, run_id, lambda: asyncio.to_thread(_thread_run))
    return {
        "run_id": run_id,
        "status": "running",
        "direction": "file_to_db",
        "message": "Запись файла в БД запущена; ход выполнения - в живом логе",
    }


@router.post(
    "/db-to-file",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_editor)],
)
async def api_db_to_file(payload: DbToFileRequest, request: Request) -> dict[str, Any]:
    """Преобразует таблицу MySQL в файл .dbf на сервере (в фоне, живой лог)."""
    actor = resolve_request_user(request)
    # Подключение проверяется до регистрации прогона (внешний ключ bridge_runs)
    await asyncio.to_thread(get_connection, payload.db_connection_id)
    run_id = try_start_bridge_run(
        direction="db_to_file",
        mode="replace",
        file_connection_id=None,
        db_connection_id=payload.db_connection_id,
        file_table=payload.file_table or payload.db_table,
        db_table=payload.db_table,
        file_path=None,
        user=actor,
    )
    pool_manager = _get_pool_manager(request)
    stop_event = threading.Event()
    _bridge_run_registry[run_id] = stop_event

    def _thread_run() -> None:
        try:
            run_db_to_file(
                run_id=run_id,
                pool_manager=pool_manager,
                db_connection_id=payload.db_connection_id,
                db_table=payload.db_table,
                file_table=payload.file_table,
                mode="replace",
                user=actor,
                stop_event=stop_event,
            )
        finally:
            _bridge_run_registry.pop(run_id, None)

    _run_bg(request, run_id, lambda: asyncio.to_thread(_thread_run))
    return {
        "run_id": run_id,
        "status": "running",
        "direction": "db_to_file",
        "message": "Выгрузка таблицы в файл запущена; ход выполнения - в живом логе",
    }


# ---------- Остановка в процессе ----------

@router.post("/runs/{run_id}/stop", dependencies=[Depends(require_editor)])
async def api_stop_bridge_run(run_id: int) -> dict[str, Any]:
    """Останавливает выполняющийся прогон моста (между пакетами)."""
    stop_event = _bridge_run_registry.get(run_id)
    if stop_event is None:
        raise AppError(
            code="bridge_run_not_running",
            message=(
                f"Прогон id={run_id} не выполняется (завершен, остановлен "
                "или запущен другим воркером)"
            ),
            http_status=404,
        )
    stop_event.set()
    return {"run_id": run_id, "stop_requested": True}


@router.get("/runs/running")
async def api_running_bridge_runs() -> list[dict[str, Any]]:
    """Выполняющиеся прогоны моста этого воркера (для кнопки «Остановить»)."""
    return [
        {"run_id": run_id, "stop_requested": event.is_set()}
        for run_id, event in _bridge_run_registry.items()
    ]


# ---------- Журнал прогонов (с очисткой) ----------

@router.get("/runs")
async def api_list_bridge_runs(
    direction: str | None = Query(default=None, pattern="^(file_to_db|db_to_file)$"),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    """Журнал прогонов моста (новые первыми)."""
    items = await asyncio.to_thread(list_bridge_runs, direction=direction, limit=limit)
    return {"items": items}


@router.get("/runs/{run_id}")
async def api_get_bridge_run(run_id: int) -> dict[str, Any]:
    """Один прогон журнала со статистикой."""
    return await asyncio.to_thread(get_bridge_run, run_id)


@router.delete("/runs/{run_id}", dependencies=[Depends(require_editor)])
async def api_delete_bridge_run(run_id: int, request: Request) -> dict[str, Any]:
    """Удаляет один завершенный прогон из журнала."""
    actor = resolve_request_user(request)
    removed = await asyncio.to_thread(delete_bridge_run, run_id)
    if not removed:
        raise AppError(
            code="bridge_run_not_found",
            message=f"Прогон моста id={run_id} не найден в журнале",
            http_status=404,
        )
    log_operation(
        user=actor,
        connection_id=None,
        action="bridge_run_delete",
        object_name=f"bridge_run:{run_id}",
        details={"run_id": run_id},
    )
    return {"deleted": True, "run_id": run_id}


@router.delete("/runs", dependencies=[Depends(require_editor)])
async def api_clear_bridge_runs(request: Request) -> dict[str, Any]:
    """Очищает журнал прогонов моста (выполняющиеся сохраняются)."""
    actor = resolve_request_user(request)
    result = await asyncio.to_thread(clear_bridge_runs)
    log_operation(
        user=actor,
        connection_id=None,
        action="bridge_runs_clear",
        object_name="bridge_runs",
        details={"removed": result["runs"], "kept_running": result["kept_running"]},
    )
    return result


# ---------- Живой лог моста (с очисткой) ----------

@router.get("/live-logs")
async def api_list_live_log_runs() -> dict[str, Any]:
    """Сводки прогонов в живом буфере (только мост - фильтр по префиксу задачи)."""
    runs = await asyncio.to_thread(LIVE_LOG_STORE.list_runs)
    bridge_runs = [
        item
        for item in runs
        if str(item.get("task_name", "")).startswith("Мост файл↔БД")
    ]
    return {"items": bridge_runs}


@router.get("/live-logs/{run_id}")
async def api_get_live_log_entries(
    run_id: int,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=DEFAULT_ENTRY_LIMIT, ge=1, le=DEFAULT_ENTRY_LIMIT),
) -> dict[str, Any]:
    """Строки живого лога одного прогона моста (догрузка по after_seq)."""
    try:
        summary, entries = await asyncio.to_thread(
            LIVE_LOG_STORE.get_entries, run_id, after_seq=after_seq, limit=limit
        )
    except KeyError:
        raise AppError(
            code="bridge_live_log_not_found",
            message=(
                f"Живой лог прогона id={run_id} не найден (буфер очищен или "
                "сервер перезапущен)"
            ),
            http_status=404,
        ) from None
    return {"summary": summary, "items": entries}


@router.delete("/live-logs/{run_id}", dependencies=[Depends(require_editor)])
async def api_clear_live_log_run(run_id: int) -> dict[str, Any]:
    """Очищает живой лог одного прогона моста."""
    removed = await asyncio.to_thread(LIVE_LOG_STORE.clear_run, run_id)
    if not removed:
        raise AppError(
            code="bridge_live_log_not_found",
            message=f"Живой лог прогона id={run_id} не найден",
            http_status=404,
        )
    return {"deleted": removed}


@router.delete("/live-logs", dependencies=[Depends(require_editor)])
async def api_clear_all_live_logs() -> dict[str, Any]:
    """Очищает живые логи всех прогонов моста (выполняющиеся прогоны сохраняются)."""
    runs = await asyncio.to_thread(LIVE_LOG_STORE.list_runs)
    bridge_run_ids = [
        item["run_id"]
        for item in runs
        if str(item.get("task_name", "")).startswith("Мост файл↔БД")
    ]
    removed = 0
    for run_id in bridge_run_ids:
        summary = None
        for item in runs:
            if item["run_id"] == run_id:
                summary = item
                break
        if summary is not None and summary.get("status") == "running":
            continue  # выполняющийся прогон продолжает писать лог
        if await asyncio.to_thread(LIVE_LOG_STORE.clear_run, run_id):
            removed += 1
    return {"deleted": removed, "kept_running": len(bridge_run_ids) - removed}
