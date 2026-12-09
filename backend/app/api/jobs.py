"""REST API управления заданиями планировщика (P5.1, P5.7)."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status

from app.api.deps import require_editor
from app.core.errors import AppError
from app.models.jobs import (
    JobCreate,
    JobManualRunResponse,
    JobNextRunResponse,
    JobResponse,
    JobRunResponse,
    JobUpdate,
)
from app.services.audit import log_error, log_operation, resolve_request_user
from app.services.job_runner import list_job_runs, run_job_once, try_start_job_run
from app.services.jobs import (
    connection_name_map,
    create_job,
    delete_job,
    get_job,
    list_jobs,
    list_upcoming_runs,
    update_job,
)
from app.services.pool import ConnectionPoolManager

router = APIRouter(prefix="/api/jobs", tags=["jobs"])

# Ссылки на фоновые задачи ручных запусков, чтобы сборщик мусора их не убил
_background_runs: set[asyncio.Task[None]] = set()


def _to_response(job: Any) -> JobResponse:  # noqa: ANN401 - JobRecord из сервиса
    return JobResponse(
        id=job.id,
        name=job.name,
        enabled=job.enabled,
        type=job.type,
        connection_id=job.connection_id,
        connection_name=connection_name_map(job),
        payload=job.payload,
        schedule_type=job.schedule_type,
        schedule_value=job.schedule_value,
        next_run=job.next_run,
        created_at=job.created_at,
    )


def _get_pool_manager(request: Request) -> ConnectionPoolManager:
    mgr = getattr(request.app.state, "pool_manager", None)
    if mgr is None:
        mgr = ConnectionPoolManager()
        request.app.state.pool_manager = mgr
    return mgr


@router.get("", response_model=list[JobResponse])
async def api_list_jobs() -> list[JobResponse]:
    jobs = await asyncio.to_thread(list_jobs)
    return [_to_response(job) for job in jobs]


@router.get("/runs", response_model=list[JobRunResponse])
async def api_list_job_runs(
    job_id: int | None = Query(default=None, description="Фильтр по заданию"),
    limit: int = Query(default=50, ge=1, le=500),
) -> list[JobRunResponse]:
    """Журнал запусков всех заданий или одного задания (P5.4)."""
    runs = await asyncio.to_thread(list_job_runs, job_id=job_id, limit=limit)
    return [JobRunResponse(**run) for run in runs]


@router.get("/next-runs", response_model=list[JobNextRunResponse])
async def api_next_runs(
    limit: int = Query(default=20, ge=1, le=100),
) -> list[JobNextRunResponse]:
    """Ближайшие запуски по всем включенным заданиям, по времени (P5.8)."""
    items = await asyncio.to_thread(list_upcoming_runs, limit=limit)
    return [JobNextRunResponse(**item) for item in items]


@router.post(
    "",
    response_model=JobResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_editor)],
)
async def api_create_job(payload: JobCreate, request: Request) -> JobResponse:
    actor = resolve_request_user(request)

    def _run() -> JobResponse:
        try:
            job = create_job(
                name=payload.name,
                type=payload.type,
                connection_id=payload.connection_id,
                payload=payload.payload,
                schedule_type=payload.schedule_type,
                schedule_value=payload.schedule_value,
                enabled=payload.enabled,
            )
        except AppError:
            raise
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=payload.connection_id,
                source="jobs.create",
                message=str(exc),
                exc=exc,
            )
            raise
        log_operation(
            user=actor,
            connection_id=job.connection_id,
            action="job_create",
            object_name=job.name,
            details={"job_id": job.id, "type": job.type, "schedule_type": job.schedule_type},
        )
        return _to_response(job)

    return await asyncio.to_thread(_run)


@router.get("/{job_id}", response_model=JobResponse)
async def api_get_job(job_id: int) -> JobResponse:
    job = await asyncio.to_thread(get_job, job_id)
    return _to_response(job)


@router.get("/{job_id}/runs", response_model=list[JobRunResponse])
async def api_list_runs_for_job(
    job_id: int,
    limit: int = Query(default=50, ge=1, le=500),
) -> list[JobRunResponse]:
    """Журнал запусков одного задания (P5.4)."""
    await asyncio.to_thread(get_job, job_id)  # 404, если задания нет
    runs = await asyncio.to_thread(list_job_runs, job_id=job_id, limit=limit)
    return [JobRunResponse(**run) for run in runs]


@router.post(
    "/{job_id}/run",
    response_model=JobManualRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_editor)],
)
async def api_run_job_now(job_id: int, request: Request) -> JobManualRunResponse:
    """Ручной запуск задания (P5.7).

    Запуск регистрируется сразу (409, если задание уже выполняется), выполнение
    идет в фоне: ход и результат видны в журнале запусков и уведомлениях.
    """
    actor = resolve_request_user(request)
    job = await asyncio.to_thread(get_job, job_id)

    run_id = await asyncio.to_thread(try_start_job_run, job.id)
    if run_id is None:
        raise AppError(
            code="job_already_running",
            message=f"Задание '{job.name}' уже выполняется, повторный запуск отклонен",
            http_status=409,
        )

    pool_manager = _get_pool_manager(request)
    task = asyncio.create_task(
        run_job_once(
            job_id=job.id,
            pool_manager=pool_manager,
            manual=True,
            pre_run_id=run_id,
            user=actor,
        )
    )
    _background_runs.add(task)
    task.add_done_callback(_background_runs.discard)
    return JobManualRunResponse(job_id=job.id, run_id=run_id)


@router.patch("/{job_id}", response_model=JobResponse)
async def api_update_job(job_id: int, payload: JobUpdate, request: Request) -> JobResponse:
    actor = resolve_request_user(request)

    def _run() -> JobResponse:
        try:
            job = update_job(
                job_id,
                name=payload.name,
                type=payload.type,
                connection_id=payload.connection_id,
                payload=payload.payload,
                schedule_type=payload.schedule_type,
                schedule_value=payload.schedule_value,
                enabled=payload.enabled,
            )
        except AppError:
            raise
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=payload.connection_id,
                source="jobs.update",
                message=str(exc),
                exc=exc,
            )
            raise
        log_operation(
            user=actor,
            connection_id=job.connection_id,
            action="job_update",
            object_name=job.name,
            details={"job_id": job.id, "enabled": job.enabled},
        )
        return _to_response(job)

    return await asyncio.to_thread(_run)


@router.delete(
    "/{job_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_editor)]
)
async def api_delete_job(job_id: int, request: Request) -> None:
    actor = resolve_request_user(request)

    def _run() -> None:
        job = get_job(job_id)
        delete_job(job_id)
        log_operation(
            user=actor,
            connection_id=job.connection_id,
            action="job_delete",
            object_name=job.name,
            details={"job_id": job.id},
        )

    await asyncio.to_thread(_run)
