"""REST API синхронизации данных: задачи, сравнение структур, прогоны (Этап 6)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status

from app.api.deps import require_editor
from app.core.errors import AppError
from app.models.sync import (
    DatabaseSyncApplyRequest,
    DatabaseSyncPlanRequest,
    SyncCompareRequest,
    SyncDetailResponse,
    SyncDetailsPage,
    SyncRunningRunResponse,
    SyncRunResponse,
    SyncRunStartRequest,
    SyncRunStartResponse,
    SyncRunStopResponse,
    SyncTaskBatchCreate,
    SyncTaskCreate,
    SyncTaskResponse,
    SyncTaskUpdate,
)
from app.services.audit import log_error, log_operation, resolve_request_user
from app.services.pool import ConnectionPoolManager
from app.services.sync_batch import create_sync_tasks_batch
from app.services.sync_control import SYNC_RUN_REGISTRY
from app.services.sync_database import apply_database_sync, plan_database_sync
from app.services.sync_engine import compare_sync_task, run_sync
from app.services.sync_live_log import DEFAULT_ENTRY_LIMIT, LIVE_LOG_STORE
from app.services.sync_runs import (
    clear_sync_runs,
    count_sync_details,
    delete_sync_run,
    fail_sync_run_if_running,
    get_sync_run,
    is_task_running,
    list_sync_details,
    list_sync_runs,
    try_start_sync_run,
)
from app.services.sync_tasks import (
    SyncTaskRecord,
    connection_names,
    create_sync_task,
    delete_sync_task,
    get_sync_task,
    list_sync_tasks,
    update_sync_task,
)

router = APIRouter(prefix="/api/sync", tags=["sync"])

logger = logging.getLogger(__name__)

# Ссылки на фоновые прогоны, чтобы сборщик мусора их не убил
_background_runs: set[asyncio.Task[None]] = set()


def _fail_abandoned_run(run_id: int, task: asyncio.Task[None]) -> None:
    """Страховка фонового прогона: исключение вне run_sync не должно молча
    оставить прогон в статусе running навсегда (иначе задача заблокируется).
    """
    if task.cancelled():
        return  # задачу отменили при остановке: поток сам завершит прогон
    exc = task.exception()
    if exc is None:
        return
    logger.error(
        "Фоновый прогон синхронизации id=%s упал: %s: %s",
        run_id,
        type(exc).__name__,
        exc,
        exc_info=exc,
    )
    try:
        fail_sync_run_if_running(
            run_id,
            message=f"Прервано из-за внутренней ошибки: {type(exc).__name__}: {exc}",
        )
    except Exception:
        logger.warning("Не удалось пометить сбойный прогон id=%s", run_id, exc_info=True)


def _get_pool_manager(request: Request) -> ConnectionPoolManager:
    mgr = getattr(request.app.state, "pool_manager", None)
    if mgr is None:
        mgr = ConnectionPoolManager()
        request.app.state.pool_manager = mgr
    return mgr


def _to_response(task: SyncTaskRecord) -> SyncTaskResponse:
    source_name, target_name = connection_names(task)
    return SyncTaskResponse(
        id=task.id,
        name=task.name,
        source=task.source,
        target=task.target,
        mode=task.mode,
        key_columns=task.key_columns,
        column_map=task.column_map,
        auto_add_columns=task.auto_add_columns,
        options=task.options,
        enabled=task.enabled,
        source_name=source_name,
        target_name=target_name,
        running=is_task_running(task.id),
        created_at=task.created_at,
    )


def _start_run(
    request: Request,
    task: SyncTaskRecord,
    *,
    dry_run: bool,
    user: str,
    stop_on_error: bool | None = None,
) -> SyncRunStartResponse:
    """Регистрирует прогон и запускает его в фоне (P6.4-P6.7, Этап 12).

    stop_on_error - переопределение опции задачи для этого прогона
    (галочка «остановка при ошибке»); None - брать опцию задачи.
    """
    run_id = try_start_sync_run(task.id, mode=task.mode, dry_run=dry_run)
    if run_id is None:
        raise AppError(
            code="sync_task_already_running",
            message=f"Задача синхронизации '{task.name}' уже выполняется",
            http_status=409,
        )
    pool_manager = _get_pool_manager(request)
    bg = asyncio.create_task(
        asyncio.to_thread(
            run_sync,
            task,
            pool_manager,
            run_id=run_id,
            dry_run=dry_run,
            user=user,
            stop_on_error=stop_on_error,
        )
    )
    _background_runs.add(bg)
    bg.add_done_callback(_background_runs.discard)
    bg.add_done_callback(lambda finished, run_id=run_id: _fail_abandoned_run(run_id, finished))
    if dry_run:
        message = "Пробный прогон запущен; отчет - в журнале прогонов"
    else:
        message = "Синхронизация запущена; ход выполнения - в журнале прогонов"
    return SyncRunStartResponse(
        sync_task_id=task.id,
        run_id=run_id,
        status="running",
        message=message,
        dry_run=dry_run,
    )


# ---------- Задачи синхронизации (P6.1) ----------


@router.get("/tasks", response_model=list[SyncTaskResponse])
async def api_list_sync_tasks() -> list[SyncTaskResponse]:
    tasks = await asyncio.to_thread(list_sync_tasks)
    return [await asyncio.to_thread(_to_response, task) for task in tasks]


@router.post(
    "/tasks",
    response_model=SyncTaskResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_editor)],
)
async def api_create_sync_task(payload: SyncTaskCreate, request: Request) -> SyncTaskResponse:
    actor = resolve_request_user(request)

    def _run() -> SyncTaskResponse:
        try:
            task = create_sync_task(
                name=payload.name,
                source=payload.source.model_dump(),
                target=payload.target.model_dump(),
                mode=payload.mode,
                key_columns=payload.key_columns,
                column_map=payload.column_map,
                auto_add_columns=payload.auto_add_columns,
                options=payload.options.model_dump(),
                enabled=payload.enabled,
            )
        except AppError:
            raise
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=payload.target.connection_id,
                source="sync.create",
                message=str(exc),
                exc=exc,
            )
            raise
        log_operation(
            user=actor,
            connection_id=payload.target.connection_id,
            action="sync_task_create",
            object_name=task.name,
            details={
                "sync_task_id": task.id,
                "mode": task.mode,
                "source": task.source,
                "target": task.target,
            },
        )
        return _to_response(task)

    return await asyncio.to_thread(_run)


@router.post(
    "/tasks/batch",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_editor)],
)
async def api_create_sync_tasks_batch(
    payload: SyncTaskBatchCreate, request: Request
) -> dict[str, Any]:
    """Пакетное создание задач по нескольким таблицам (мультивыбор).

    Для каждой пары источник -> приемник создается отдельная задача; пустая
    таблица приемника подбирается автоматически по совпадению имени базы и
    таблицы. При run=True созданные задачи сразу прогоняются.
    """
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        try:
            report = create_sync_tasks_batch(payload, pool_manager, user=actor)
        except AppError:
            raise
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=payload.pairs[0].target.connection_id,
                source="sync.batch_create",
                message=str(exc),
                exc=exc,
            )
            raise
        log_operation(
            user=actor,
            connection_id=payload.pairs[0].target.connection_id,
            action="sync_task_batch_create",
            object_name=payload.name_prefix,
            details={
                "pairs": len(payload.pairs),
                "tasks_created": len(report["created"]),
                "tasks_skipped": len(report["skipped"]),
                "runs": len(report["runs"]),
            },
        )
        return report

    return await asyncio.to_thread(_run)


@router.get("/tasks/{task_id}", response_model=SyncTaskResponse)
async def api_get_sync_task(task_id: int) -> SyncTaskResponse:
    task = await asyncio.to_thread(get_sync_task, task_id)
    return await asyncio.to_thread(_to_response, task)


@router.patch("/tasks/{task_id}", response_model=SyncTaskResponse)
async def api_update_sync_task(
    task_id: int, payload: SyncTaskUpdate, request: Request
) -> SyncTaskResponse:
    actor = resolve_request_user(request)

    def _run() -> SyncTaskResponse:
        try:
            task = update_sync_task(
                task_id,
                name=payload.name,
                source=payload.source.model_dump() if payload.source is not None else None,
                target=payload.target.model_dump() if payload.target is not None else None,
                mode=payload.mode,
                key_columns=payload.key_columns,
                column_map=payload.column_map,
                auto_add_columns=payload.auto_add_columns,
                options=payload.options.model_dump() if payload.options is not None else None,
                enabled=payload.enabled,
            )
        except AppError:
            raise
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=payload.target.connection_id if payload.target is not None else None,
                source="sync.update",
                message=str(exc),
                exc=exc,
            )
            raise
        log_operation(
            user=actor,
            connection_id=int(task.target["connection_id"]),
            action="sync_task_update",
            object_name=task.name,
            details={"sync_task_id": task.id, "enabled": task.enabled},
        )
        return _to_response(task)

    return await asyncio.to_thread(_run)


@router.delete(
    "/tasks/{task_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_editor)],
)
async def api_delete_sync_task(task_id: int, request: Request) -> None:
    actor = resolve_request_user(request)

    def _run() -> None:
        task = get_sync_task(task_id)
        delete_sync_task(task_id)
        log_operation(
            user=actor,
            connection_id=int(task.target["connection_id"]),
            action="sync_task_delete",
            object_name=task.name,
            details={"sync_task_id": task.id},
        )

    await asyncio.to_thread(_run)


# ---------- Сравнение структур (P6.2) ----------


@router.post("/compare")
async def api_compare_structures(payload: SyncCompareRequest, request: Request) -> dict[str, Any]:
    """Сравнение структур таблиц источник -> приемник до сохранения задачи."""
    pool_manager = _get_pool_manager(request)
    task = SyncTaskRecord(
        id=0,
        name="compare",
        source=payload.source.model_dump(),
        target=payload.target.model_dump(),
        mode=payload.mode,
        key_columns=list(payload.key_columns),
        column_map=dict(payload.column_map),
        auto_add_columns=payload.auto_add_columns,
        # Этап 24: сравнение с еще не существующей таблицей приемника
        options={"create_target_table": payload.create_target_table},
        enabled=True,
        created_at=None,
    )
    return await asyncio.to_thread(compare_sync_task, task, pool_manager)


@router.post("/tasks/{task_id}/compare")
async def api_compare_task_structures(task_id: int, request: Request) -> dict[str, Any]:
    """Сравнение структур таблиц сохраненной задачи синхронизации."""
    pool_manager = _get_pool_manager(request)
    task = await asyncio.to_thread(get_sync_task, task_id)
    return await asyncio.to_thread(compare_sync_task, task, pool_manager)


# ---------- Прогоны (P6.4-P6.7, P6.13) ----------


@router.post(
    "/tasks/{task_id}/run",
    response_model=SyncRunStartResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_editor)],
)
async def api_run_sync_task(
    task_id: int,
    request: Request,
    options: SyncRunStartRequest | None = None,
) -> SyncRunStartResponse:
    """Ручной запуск синхронизации в фоне (P6.4-P6.7).

    Тело запроса необязательно; stop_on_error переопределяет для этого
    прогона опцию задачи «остановка при ошибке» (Этап 12).
    """
    actor = resolve_request_user(request)
    task = await asyncio.to_thread(get_sync_task, task_id)
    return _start_run(
        request,
        task,
        dry_run=False,
        user=actor,
        stop_on_error=options.stop_on_error if options is not None else None,
    )


@router.post(
    "/tasks/{task_id}/dry-run",
    response_model=SyncRunStartResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_editor)],
)
async def api_dry_run_sync_task(
    task_id: int,
    request: Request,
    options: SyncRunStartRequest | None = None,
) -> SyncRunStartResponse:
    """Пробный прогон: отчет о планируемых изменениях без записи (P6.13)."""
    actor = resolve_request_user(request)
    task = await asyncio.to_thread(get_sync_task, task_id)
    return _start_run(
        request,
        task,
        dry_run=True,
        user=actor,
        stop_on_error=options.stop_on_error if options is not None else None,
    )


# ---------- Остановка в процессе и активные прогоны (Этап 12) ----------


@router.get("/runs/running", response_model=list[SyncRunningRunResponse])
async def api_list_running_sync_runs() -> list[SyncRunningRunResponse]:
    """Активные прогоны этого воркера (для кнопки «Остановить»)."""
    return [
        SyncRunningRunResponse(**item)
        for item in await asyncio.to_thread(SYNC_RUN_REGISTRY.list_running)
    ]


@router.post(
    "/runs/{run_id}/stop",
    response_model=SyncRunStopResponse,
    dependencies=[Depends(require_editor)],
)
async def api_stop_sync_run(run_id: int, request: Request) -> SyncRunStopResponse:
    """Останавливает прогон в процессе: сигнал проверяется движком между
    пакетами чтения/записи; перенесенные до остановки транзакции остаются
    (Этап 12)."""
    actor = resolve_request_user(request)
    summary = await asyncio.to_thread(SYNC_RUN_REGISTRY.request_stop, run_id)
    if summary is None:
        raise AppError(
            code="sync_run_not_running",
            message=(
                f"Прогон id={run_id} не выполняется (завершен, остановлен "
                "или запущен другим воркером)"
            ),
            http_status=404,
        )
    log_operation(
        user=actor,
        connection_id=None,
        action="sync_run_stop_requested",
        object_name=summary.get("task_name"),
        details={"sync_run_id": run_id, "sync_task_id": summary.get("sync_task_id")},
    )
    return SyncRunStopResponse(run_id=run_id, summary=summary)


@router.get("/runs", response_model=list[SyncRunResponse])
async def api_list_sync_runs(
    sync_task_id: int | None = Query(default=None, description="Фильтр по задаче"),
    limit: int = Query(default=50, ge=1, le=500),
) -> list[SyncRunResponse]:
    """Журнал прогонов всех задач или одной задачи (P6.10, P6.12)."""
    runs = await asyncio.to_thread(list_sync_runs, sync_task_id=sync_task_id, limit=limit)
    return [SyncRunResponse(**run) for run in runs]


@router.get("/runs/{run_id}", response_model=SyncRunResponse)
async def api_get_sync_run(run_id: int) -> SyncRunResponse:
    """Один прогон со статистикой (P6.12)."""
    run = await asyncio.to_thread(get_sync_run, run_id)
    return SyncRunResponse(**run)


@router.delete(
    "/runs/{run_id}",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_editor)],
)
async def api_delete_sync_run(run_id: int, request: Request) -> dict[str, Any]:
    """Удаляет один прогон из журнала вместе со строками sync_details (Этап 12)."""
    actor = resolve_request_user(request)
    run = await asyncio.to_thread(get_sync_run, run_id)  # 404, если прогона нет
    deleted = await asyncio.to_thread(delete_sync_run, run_id)
    if deleted:
        log_operation(
            user=actor,
            connection_id=None,
            action="sync_run_delete",
            object_name=run.get("task_name"),
            details={"sync_run_id": run_id, "sync_task_id": run.get("sync_task_id")},
        )
    return {"deleted": deleted, "run_id": run_id}


@router.delete("/runs", dependencies=[Depends(require_editor)])
async def api_clear_sync_runs(
    request: Request,
    sync_task_id: int | None = Query(default=None, description="Очистить только задачу"),
) -> dict[str, int]:
    """Очищает журнал прогонов синхронизации (sync_runs + sync_details).

    Выполняющиеся прогоны сохраняются: их сначала нужно остановить (Этап 12).
    """
    actor = resolve_request_user(request)
    counts = await asyncio.to_thread(clear_sync_runs, sync_task_id=sync_task_id)
    log_operation(
        user=actor,
        connection_id=None,
        action="sync_runs_clear",
        object_name=None,
        details={"sync_task_id": sync_task_id, **counts},
    )
    return counts


@router.get("/runs/{run_id}/details", response_model=SyncDetailsPage)
async def api_get_sync_run_details(
    run_id: int,
    level: str | None = Query(default=None, description="Фильтр по уровню"),
    action: str | None = Query(default=None, description="Фильтр по действию"),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> SyncDetailsPage:
    """Детальный журнал прогона по строкам и операциям (P6.10, P6.12)."""
    await asyncio.to_thread(get_sync_run, run_id)  # 404, если прогона нет

    def _run() -> SyncDetailsPage:
        items = list_sync_details(run_id, level=level, action=action, limit=limit, offset=offset)
        total = count_sync_details(run_id, level=level, action=action)
        counts: dict[str, int] = {}
        for item in items:
            action_name = str(item.get("action") or "?")
            counts[action_name] = counts.get(action_name, 0) + 1
        return SyncDetailsPage(
            items=[SyncDetailResponse(**item) for item in items],
            total=total,
            counts=counts,
        )

    return await asyncio.to_thread(_run)


@router.get("/tasks/{task_id}/runs", response_model=list[SyncRunResponse])
async def api_list_runs_for_task(
    task_id: int,
    limit: int = Query(default=50, ge=1, le=500),
) -> list[SyncRunResponse]:
    """Журнал прогонов одной задачи (P6.12)."""
    await asyncio.to_thread(get_sync_task, task_id)  # 404, если задачи нет
    runs = await asyncio.to_thread(list_sync_runs, sync_task_id=task_id, limit=limit)
    return [SyncRunResponse(**run) for run in runs]


# ---------- Живой лог процессов синхронизации ----------


@router.get("/live-logs")
async def api_list_live_log_runs(
    sync_task_id: int | None = Query(default=None, description="Фильтр по задаче"),
) -> dict[str, Any]:
    """Сводки прогонов в живом журнале (для под-вкладок по задачам).

    Активные прогоны идут первыми; заполнение буфера происходит во время
    выполнения синхронизации, строки также транслируются по WebSocket
    (события sync_log).
    """
    runs = await asyncio.to_thread(LIVE_LOG_STORE.list_runs, sync_task_id)
    return {"items": runs, "task_ids": await asyncio.to_thread(LIVE_LOG_STORE.task_ids)}


@router.get("/live-logs/{run_id}")
async def api_get_live_log_entries(
    run_id: int,
    after_seq: int = Query(default=0, ge=0, description="Возвращать строки с seq больше этого"),
    limit: int = Query(default=DEFAULT_ENTRY_LIMIT, ge=1, le=DEFAULT_ENTRY_LIMIT),
) -> dict[str, Any]:
    """Строки живого лога одного прогона (история при открытии вкладки или обрыве WS)."""
    try:
        summary, entries = await asyncio.to_thread(
            LIVE_LOG_STORE.get_entries, run_id, after_seq=after_seq, limit=limit
        )
    except KeyError:
        raise AppError(
            code="sync_live_log_not_found",
            message=f"Живой лог прогона id={run_id} не найден (буфер очищен или сервер перезапущен)",
            http_status=404,
        ) from None
    return {"summary": summary, "items": entries}


@router.delete(
    "/live-logs/{run_id}",
    dependencies=[Depends(require_editor)],
)
async def api_clear_live_log_run(run_id: int) -> dict[str, Any]:
    """Очищает живой лог одного прогона."""
    removed = await asyncio.to_thread(LIVE_LOG_STORE.clear_run, run_id)
    if not removed:
        raise AppError(
            code="sync_live_log_not_found",
            message=f"Живой лог прогона id={run_id} не найден",
            http_status=404,
        )
    return {"deleted": removed}


@router.delete(
    "/live-logs/task/{task_id}",
    dependencies=[Depends(require_editor)],
)
async def api_clear_live_log_task(task_id: int) -> dict[str, Any]:
    """Очищает живые логи всех прогонов задачи."""
    removed = await asyncio.to_thread(LIVE_LOG_STORE.clear_task, task_id)
    return {"deleted": removed}


# ---------- Синхронизация баз целиком (P6.15) ----------


@router.post("/database/plan")
async def api_plan_database_sync(
    payload: DatabaseSyncPlanRequest, request: Request
) -> dict[str, Any]:
    """Сравнение списков таблиц двух подключений без изменений (P6.15)."""
    pool_manager = _get_pool_manager(request)
    return await asyncio.to_thread(
        plan_database_sync,
        payload.source.model_dump(),
        payload.target.model_dump(),
        pool_manager,
        mode=payload.mode,
        auto_add_columns=payload.auto_add_columns,
        table_selection=payload.table_selection.model_dump(),
    )


@router.post("/database/apply", dependencies=[Depends(require_editor)])
async def api_apply_database_sync(
    payload: DatabaseSyncApplyRequest, request: Request
) -> dict[str, Any]:
    """Создание недостающих таблиц, задач синхронизации и их прогон (P6.15)."""
    actor = resolve_request_user(request)
    pool_manager = _get_pool_manager(request)

    def _run() -> dict[str, Any]:
        try:
            report = apply_database_sync(
                payload.source.model_dump(),
                payload.target.model_dump(),
                pool_manager,
                mode=payload.mode,
                auto_add_columns=payload.auto_add_columns,
                table_selection=payload.table_selection.model_dump(),
                create_tasks=payload.create_tasks,
                run=payload.run,
                dry_run=payload.dry_run,
                user=actor,
            )
        except AppError:
            raise
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=payload.target.connection_id,
                source="sync.database_apply",
                message=str(exc),
                exc=exc,
            )
            raise
        log_operation(
            user=actor,
            connection_id=payload.target.connection_id,
            action="sync_database_apply",
            object_name=f"{report['source']['name']} -> {report['target']['name']}",
            details={
                "dry_run": report["dry_run"],
                "table_selection": report["table_selection"],
                "excluded_tables": report["excluded_tables"],
                "created_tables": report["created_tables"],
                "tasks_created": len(report["tasks_created"]),
                "tasks_reused": len(report["tasks_reused"]),
                "runs": len(report["runs"]),
            },
        )
        return report

    return await asyncio.to_thread(_run)
