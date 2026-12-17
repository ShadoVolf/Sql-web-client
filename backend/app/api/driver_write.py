"""REST API драйверной записи файлов установок в БД (Этап 19):
KH7700/TTS100/W2200/Saunders - таблицы как в Main, имена оператора,
автосоздание, запись в files/saunders/Run_files/MS_Files, живой лог
и журнал с очисткой. Machine/M_Type - установка оператора из справочника
machines (Machine = machines.IP, M_Type = machines.M_Type)."""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field

from app.api.deps import require_editor
from app.core.errors import AppError
from app.services.audit import log_operation, resolve_request_user
from app.services.connections import get_connection
from app.services.driver_write import (
    DRIVERS,
    clear_driver_runs,
    delete_driver_run,
    finish_driver_run,
    get_driver_run,
    list_driver_runs,
    list_machines_for_write,
    run_driver_write,
    try_start_driver_run,
)
from app.services.pool import ConnectionPoolManager
from app.services.sync_live_log import DEFAULT_ENTRY_LIMIT, LIVE_LOG_STORE

router = APIRouter(prefix="/api/driver-write", tags=["driver-write"])

logger = logging.getLogger(__name__)

# Фоновые прогоны этого воркера + события остановки
_background_runs: set[asyncio.Task[None]] = set()
_driver_run_registry: dict[int, threading.Event] = {}


def _get_pool_manager(request: Request) -> ConnectionPoolManager:
    mgr = getattr(request.app.state, "pool_manager", None)
    if mgr is None:
        mgr = ConnectionPoolManager()
        request.app.state.pool_manager = mgr
    return mgr


class DriverWriteRequest(BaseModel):
    driver: str = Field(..., description="kh7700 | tts100 | w2200 | saunders")
    file_connection_id: int = Field(..., description="Файловое подключение (.dbf/.mdt/.mdb)")
    file_table: str = Field(..., min_length=1, description="Имя файла/таблицы источника")
    db_connection_id: int = Field(..., description="Подключение MySQL (приемник)")
    table_overrides: dict[str, str] | None = Field(
        default=None,
        description="Переопределения имен таблиц драйвера (ключи из каталога)",
    )
    machine_name: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Установка из справочника machines (по Name), выбранная оператором: "
            "Machine = machines.IP, M_Type = machines.M_Type"
        ),
    )


def _fail_abandoned_run(run_id: int, task: asyncio.Task[None]) -> None:
    """Прогон не должен навсегда остаться running, если поток упал вне run_*."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is None:
        return
    logger.error("Фоновый прогон драйвера id=%s упал: %s: %s", run_id, type(exc).__name__, exc)
    try:
        current = get_driver_run(run_id)
        if current.get("status") == "running":
            finish_driver_run(
                run_id,
                status="error",
                message=f"Прервано из-за внутренней ошибки: {type(exc).__name__}: {exc}",
            )
    except Exception:
        logger.exception("Не удалось пометить упавший прогон id=%s", run_id)
    finally:
        _driver_run_registry.pop(run_id, None)


@router.get("/drivers")
async def api_list_drivers() -> dict[str, Any]:
    """Каталог драйверов: имена таблиц по умолчанию для переопределения."""
    items = []
    for key, spec in DRIVERS.items():
        items.append(
            {
                "key": key,
                "label": spec["label"],
                "file_kinds": list(spec["file_kinds"]),
                "file_extensions": list(spec["file_extensions"]),
                "tables": dict(spec["tables"]),
                "writes": list(spec["writes"]),
                "machine_columns": bool(spec.get("machine_columns")),
                "description": spec["description"],
            }
        )
    return {"items": items}


@router.get("/machines")
async def api_driver_machines(
    request: Request,
    db_connection_id: int = Query(description="Подключение-приемник (MySQL/sqlite)"),
    machines_table: str | None = Query(
        default=None, description="Имя таблицы установок (по умолчанию machines)"
    ),
) -> dict[str, Any]:
    """Справочник установок приемника для выбора оператором.

    Оператор выбирает по Name; Machine = machines.IP, M_Type = machines.M_Type.
    """
    pool_manager = _get_pool_manager(request)
    items = await asyncio.to_thread(
        list_machines_for_write, pool_manager, db_connection_id, machines_table
    )
    return {"items": items}


@router.get("/drivers/{driver}/tables")
async def api_driver_default_tables(driver: str) -> dict[str, Any]:
    """Таблицы драйвера по умолчанию (для полей оператора на вкладке)."""
    if driver not in DRIVERS:
        raise AppError(
            code="unknown_driver",
            message=f"Неизвестный драйвер: {driver!r}",
            http_status=404,
        )
    spec = DRIVERS[driver]
    return {"driver": driver, "tables": dict(spec["tables"])}


@router.post(
    "/run",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_editor)],
)
async def api_run_driver_write(payload: DriverWriteRequest, request: Request) -> dict[str, Any]:
    """Запускает драйверную запись файла в БД в фоне (живой лог + журнал)."""
    actor = resolve_request_user(request)
    if payload.driver not in DRIVERS:
        raise AppError(
            code="unknown_driver",
            message=(
                f"Неизвестный драйвер: {payload.driver!r} " f"(доступны: {', '.join(DRIVERS)})"
            ),
            http_status=400,
        )
    # Подключения проверяются до регистрации прогона (внешний ключ driver_runs)
    await asyncio.to_thread(get_connection, payload.file_connection_id)
    await asyncio.to_thread(get_connection, payload.db_connection_id)
    # Драйверы, пишущие Machine/M_Type: установка оператора обязательна
    machine_name = str(payload.machine_name or "").strip()
    if DRIVERS[payload.driver].get("machine_columns") and not machine_name:
        raise AppError(
            code="machine_not_selected",
            message=(
                "Не выбрана установка: значения Machine (IP) и M_Type берутся "
                "из справочника machines - выберите установку по Name"
            ),
            http_status=400,
        )
    run_id = try_start_driver_run(
        driver=payload.driver,
        file_connection_id=payload.file_connection_id,
        db_connection_id=payload.db_connection_id,
        file_table=payload.file_table,
        user=actor,
    )
    pool_manager = _get_pool_manager(request)
    stop_event = threading.Event()
    _driver_run_registry[run_id] = stop_event

    def _thread_run() -> None:
        try:
            run_driver_write(
                run_id=run_id,
                pool_manager=pool_manager,
                driver=payload.driver,
                file_connection_id=payload.file_connection_id,
                file_table=payload.file_table,
                db_connection_id=payload.db_connection_id,
                table_overrides=payload.table_overrides,
                machine_name=machine_name or None,
                user=actor,
                stop_event=stop_event,
            )
        finally:
            _driver_run_registry.pop(run_id, None)

    bg = asyncio.create_task(asyncio.to_thread(_thread_run))
    _background_runs.add(bg)
    bg.add_done_callback(_background_runs.discard)
    bg.add_done_callback(lambda finished, run_id=run_id: _fail_abandoned_run(run_id, finished))
    return {
        "run_id": run_id,
        "status": "running",
        "driver": payload.driver,
        "message": "Драйверная запись запущена; ход выполнения - в живом логе",
    }


@router.post("/runs/{run_id}/stop", dependencies=[Depends(require_editor)])
async def api_stop_driver_run(run_id: int) -> dict[str, Any]:
    """Останавливает выполняющийся прогон драйверной записи."""
    stop_event = _driver_run_registry.get(run_id)
    if stop_event is None:
        raise AppError(
            code="driver_run_not_running",
            message=(
                f"Прогон id={run_id} не выполняется (завершен, остановлен "
                "или запущен другим воркером)"
            ),
            http_status=404,
        )
    stop_event.set()
    return {"run_id": run_id, "stop_requested": True}


@router.get("/runs/running")
async def api_running_driver_runs() -> list[dict[str, Any]]:
    """Выполняющиеся прогоны драйверной записи этого воркера."""
    return [
        {"run_id": run_id, "stop_requested": event.is_set()}
        for run_id, event in _driver_run_registry.items()
    ]


# ---------- Журнал прогонов (с очисткой) ----------


@router.get("/runs")
async def api_list_driver_runs(
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    """Журнал драйверных прогонов (новые первыми)."""
    items = await asyncio.to_thread(list_driver_runs, limit=limit)
    return {"items": items}


@router.get("/runs/{run_id}")
async def api_get_driver_run(run_id: int) -> dict[str, Any]:
    """Один прогон журнала со статистикой."""
    return await asyncio.to_thread(get_driver_run, run_id)


@router.delete("/runs/{run_id}", dependencies=[Depends(require_editor)])
async def api_delete_driver_run(run_id: int, request: Request) -> dict[str, Any]:
    """Удаляет один завершенный прогон из журнала."""
    actor = resolve_request_user(request)
    removed = await asyncio.to_thread(delete_driver_run, run_id)
    if not removed:
        raise AppError(
            code="driver_run_not_found",
            message=f"Прогон id={run_id} не найден в журнале",
            http_status=404,
        )
    log_operation(
        user=actor,
        connection_id=None,
        action="driver_run_delete",
        object_name=f"driver_run:{run_id}",
        details={"run_id": run_id},
    )
    return {"deleted": True, "run_id": run_id}


@router.delete("/runs", dependencies=[Depends(require_editor)])
async def api_clear_driver_runs(request: Request) -> dict[str, Any]:
    """Очищает журнал драйверных прогонов (выполняющиеся сохраняются)."""
    actor = resolve_request_user(request)
    result = await asyncio.to_thread(clear_driver_runs)
    log_operation(
        user=actor,
        connection_id=None,
        action="driver_runs_clear",
        object_name="driver_runs",
        details={"removed": result["runs"], "kept_running": result["kept_running"]},
    )
    return result


# ---------- Живой лог (с очисткой) ----------


def _is_driver_task_name(task_name: Any) -> bool:
    return str(task_name or "").startswith("Драйверная запись")


@router.get("/live-logs")
async def api_list_live_log_runs() -> dict[str, Any]:
    """Сводки прогонов в живом буфере (только драйверные)."""
    runs = await asyncio.to_thread(LIVE_LOG_STORE.list_runs)
    items = [item for item in runs if _is_driver_task_name(item.get("task_name"))]
    return {"items": items}


@router.get("/live-logs/{run_id}")
async def api_get_live_log_entries(
    run_id: int,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=DEFAULT_ENTRY_LIMIT, ge=1, le=DEFAULT_ENTRY_LIMIT),
) -> dict[str, Any]:
    """Строки живого лога одного драйверного прогона (догрузка after_seq)."""
    try:
        summary, entries = await asyncio.to_thread(
            LIVE_LOG_STORE.get_entries, run_id, after_seq=after_seq, limit=limit
        )
    except KeyError:
        raise AppError(
            code="driver_live_log_not_found",
            message=(
                f"Живой лог прогона id={run_id} не найден (буфер очищен или " "сервер перезапущен)"
            ),
            http_status=404,
        ) from None
    return {"summary": summary, "items": entries}


@router.delete("/live-logs/{run_id}", dependencies=[Depends(require_editor)])
async def api_clear_live_log_run(run_id: int) -> dict[str, Any]:
    """Очищает живой лог одного прогона."""
    removed = await asyncio.to_thread(LIVE_LOG_STORE.clear_run, run_id)
    if not removed:
        raise AppError(
            code="driver_live_log_not_found",
            message=f"Живой лог прогона id={run_id} не найден",
            http_status=404,
        )
    return {"deleted": removed}


@router.delete("/live-logs", dependencies=[Depends(require_editor)])
async def api_clear_all_live_logs() -> dict[str, Any]:
    """Очищает живые логи завершенных драйверных прогонов (running пишут дальше)."""
    runs = await asyncio.to_thread(LIVE_LOG_STORE.list_runs)
    driver_runs = [item for item in runs if _is_driver_task_name(item.get("task_name"))]
    removed = 0
    for item in driver_runs:
        if item.get("status") == "running":
            continue
        if await asyncio.to_thread(LIVE_LOG_STORE.clear_run, item["run_id"]):
            removed += 1
    return {"deleted": removed, "kept_running": len(driver_runs) - removed}
