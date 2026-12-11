"""REST API перекрестной синхронизации MSSQL <-> MySQL (Этап 12).

Статусы таблиц (сравнение числа строк), запуск прогона с живым логом,
остановка в процессе, журнал прогонов и его очистка. Логика сервисного слоя
- services/cross_sync.py (перенос Admin/DB/Sync из Java-проекта Main).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status

from app.api.deps import require_editor
from app.api.sync import _get_pool_manager
from app.core.errors import AppError
from app.services.audit import log_operation, resolve_request_user
from app.services.cross_sync import (
    CROSS_LOG_STORE,
    CROSS_RUN_REGISTRY,
    CROSS_SYNC_KINDS,
    clear_cross_runs,
    cross_status,
    list_cross_runs,
    run_cross_sync,
    try_start_cross_run,
)
from app.services.sync_live_log import DEFAULT_ENTRY_LIMIT

router = APIRouter(prefix="/api/cross-sync", tags=["cross-sync"])

logger = logging.getLogger(__name__)

# Фоновые пакетные прогоны (несколько таблиц), чтобы GC их не убил
_background_runs: set[asyncio.Task[None]] = set()

DEFAULT_ENTRY_LIMIT_CROSS = DEFAULT_ENTRY_LIMIT


@router.post("/status")
async def api_cross_status(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    """Статус синхронизации таблиц: строки источника/приемника, процент, режим.

    Тело: {"source": {"connection_id", "database"?}, "target": {...},
    "tables": ["..."]}. Пустой список tables означает все таблицы источника.
    """
    pool_manager = _get_pool_manager(request)
    source = payload.get("source") or {}
    target = payload.get("target") or {}
    tables = payload.get("tables")
    if "connection_id" not in source or "connection_id" not in target:
        raise AppError(
            code="invalid_cross_sync_request",
            message="Укажите source.connection_id и target.connection_id",
            http_status=400,
        )
    if not tables:
        # все таблицы источника: достаточно для быстрого старта из UI
        from app.services.connections import get_connection, get_connection_config

        src_id = int(source["connection_id"])
        config = get_connection_config(src_id)
        stored = get_connection(src_id)
        with pool_manager.checkout(src_id, config) as adapter:
            tables = [
                item.name
                for item in adapter.list_tables(database=source.get("database"))
                if (item.table_type or "table") == "table"
            ]
        tables = sorted(tables)

    def _run() -> dict[str, Any]:
        return cross_status(source, target, pool_manager, tables=[str(t) for t in tables])

    return await asyncio.to_thread(_run)


@router.post("/run", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_editor)])
async def api_cross_run(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    """Запускает перекрестную синхронизацию списка таблиц (фоновый прогон).

    Тело: {"source": {...}, "target": {...}, "tables": [...], "mode":
    "addrows" | "full" | "upsert", "stop_on_error": bool, "batch_size": int,
    "column_map": {"src": "dst"}}. Прогон каждой таблицы - отдельная запись
    журнала cross_sync_runs; остановка - POST /runs/{run_id}/stop.
    """
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)
    source = payload.get("source") or {}
    target = payload.get("target") or {}
    tables = [str(t).strip() for t in (payload.get("tables") or []) if str(t).strip()]
    mode = str(payload.get("mode") or "addrows")
    stop_on_error = bool(payload.get("stop_on_error", False))
    batch_size = int(payload.get("batch_size") or 2000)
    column_map = payload.get("column_map") or None
    if "connection_id" not in source or "connection_id" not in target:
        raise AppError(
            code="invalid_cross_sync_request",
            message="Укажите source.connection_id и target.connection_id",
            http_status=400,
        )
    if not tables:
        raise AppError(
            code="invalid_cross_sync_request",
            message="Список таблиц пуст: выберите хотя бы одну таблицу",
            http_status=400,
        )
    src_stored = await asyncio.to_thread(get_connection_for_view, int(source["connection_id"]))
    dst_stored = await asyncio.to_thread(get_connection_for_view, int(target["connection_id"]))
    for kind in (src_stored.kind, dst_stored.kind):
        if kind not in CROSS_SYNC_KINDS:
            raise AppError(
                code="cross_sync_kind_unsupported",
                message=(
                    "Перекрестная синхронизация поддерживает типы "
                    f"{', '.join(CROSS_SYNC_KINDS)}; получен {kind}"
                ),
                http_status=400,
            )

    # Регистрируем прогоны сразу: пользователь получает идентификаторы
    # для остановки и перехода к живому логу; таблицы, которые уже
    # синхронизируются, пропускаются
    runs: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for table in tables:
        try:
            run_id = await asyncio.to_thread(
                try_start_cross_run,
                mode=mode,
                source_connection_id=int(source["connection_id"]),
                target_connection_id=int(target["connection_id"]),
                source_table=table,
                target_table=table,
                user=actor,
            )
        except AppError as exc:
            if exc.code == "cross_sync_already_running":
                skipped.append({"table": table, "reason": exc.message})
                continue
            raise
        runs.append({"run_id": run_id, "table": table})

    if runs:

        async def _runner() -> None:
            for item in runs:
                try:
                    await asyncio.to_thread(
                        run_cross_sync,
                        source,
                        target,
                        pool_manager,
                        table=item["table"],
                        mode=mode,
                        run_id=item["run_id"],
                        user=actor,
                        dry_run=False,
                        stop_on_error=stop_on_error,
                        batch_size=batch_size,
                        column_map=column_map,
                    )
                except Exception as exc:  # noqa: BLE001 - остальные таблицы продолжают
                    logger.error(
                        "Перекрестная синхронизация таблицы %s (run %s) упала: %s",
                        item["table"],
                        item["run_id"],
                        exc,
                        exc_info=True,
                    )

        task = asyncio.create_task(_runner())
        _background_runs.add(task)
        task.add_done_callback(_background_runs.discard)

    return {
        "status": "running" if runs else "skipped",
        "mode": mode,
        "runs": runs,
        "skipped": skipped,
        "message": (
            "Перекрестная синхронизация запущена; процесс - на вкладке "
            "«MSSQL ↔ MySQL», журнал - там же"
            if runs
            else "Все выбранные таблицы уже синхронизируются"
        ),
    }


@router.post("/runs/{run_id}/stop", dependencies=[Depends(require_editor)])
async def api_cross_stop(run_id: int, request: Request) -> dict[str, Any]:
    """Останавливает активный прогон перекрестной синхронизации (Этап 12)."""
    actor = resolve_request_user(request)
    summary = await asyncio.to_thread(CROSS_RUN_REGISTRY.request_stop, run_id)
    if summary is None:
        raise AppError(
            code="cross_run_not_running",
            message=f"Прогон перекрестной синхронизации id={run_id} не выполняется",
            http_status=404,
        )
    log_operation(
        user=actor,
        connection_id=None,
        action="cross_sync_stop_requested",
        object_name=summary.get("task_name"),
        details={"cross_run_id": run_id},
    )
    return {"run_id": run_id, "stop_requested": True, "summary": summary}


@router.get("/runs")
async def api_cross_runs(
    limit: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    """Журнал прогонов перекрестной синхронизации (новые первыми)."""
    items = await asyncio.to_thread(list_cross_runs, limit=limit)
    return {"items": items}


@router.delete("/runs", dependencies=[Depends(require_editor)])
async def api_cross_clear_runs(request: Request) -> dict[str, int]:
    """Очищает журнал прогонов перекрестной синхронизации (Этап 12).

    Выполняющиеся прогоны сохраняются: сначала остановите их.
    """
    actor = resolve_request_user(request)
    counts = await asyncio.to_thread(clear_cross_runs)
    log_operation(
        user=actor,
        connection_id=None,
        action="cross_sync_runs_clear",
        object_name=None,
        details=counts,
    )
    return counts


@router.get("/live-logs")
async def api_cross_live_logs() -> dict[str, Any]:
    """Сводки прогонов в живом буфере перекрестной синхронизации."""
    runs = await asyncio.to_thread(CROSS_LOG_STORE.list_runs, None)
    return {"items": runs}


@router.get("/live-logs/{run_id}")
async def api_cross_live_log_entries(
    run_id: int,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=DEFAULT_ENTRY_LIMIT, ge=1, le=DEFAULT_ENTRY_LIMIT),
) -> dict[str, Any]:
    """Строки живого лога прогона (история при открытии вкладки или обрыве WS)."""
    try:
        summary, entries = await asyncio.to_thread(
            CROSS_LOG_STORE.get_entries, run_id, after_seq=after_seq, limit=limit
        )
    except KeyError:
        raise AppError(
            code="cross_live_log_not_found",
            message=f"Живой лог прогона id={run_id} не найден (буфер очищен или сервер перезапущен)",
            http_status=404,
        ) from None
    return {"summary": summary, "items": entries}


@router.delete("/live-logs/{run_id}", dependencies=[Depends(require_editor)])
async def api_cross_clear_live_log(run_id: int) -> dict[str, Any]:
    """Очищает живой лог одного прогона перекрестной синхронизации."""
    removed = await asyncio.to_thread(CROSS_LOG_STORE.clear_run, run_id)
    if not removed:
        raise AppError(
            code="cross_live_log_not_found",
            message=f"Живой лог прогона id={run_id} не найден",
            http_status=404,
        )
    return {"deleted": removed}


def get_connection_for_view(connection_id: int):  # noqa: ANN201 - тонкая обертка
    """Доступ к сохраненному подключению для проверки kind (импорт-хелпер)."""
    from app.services.connections import get_connection

    return get_connection(connection_id)
