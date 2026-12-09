"""Точка входа сервера Sql-web-client."""

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.connections import router as connections_router
from app.api.dashboard import router as dashboard_router
from app.api.files import router as files_router
from app.api.health import router as health_router
from app.api.jobs import router as jobs_router
from app.api.logs import router as logs_router
from app.api.queries import router as queries_router
from app.api.sync import router as sync_router
from app.api.tables import router as tables_router
from app.api.ws import router as ws_router
from app.api.ws import ws_manager
from app.core.config import get_settings
from app.core.errors import install_error_handlers
from app.core.logging import setup_logging
from app.db.init_db import init_db
from app.services.events import ws_events_bridge
from app.services.log_rotation import LogRotationService
from app.services.monitor import StatusMonitor
from app.services.pool import ConnectionPoolManager, PoolSettings
from app.services.scheduler import JobSchedulerService
from app.services.staging import StagingCleanupScheduler

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Старт и остановка приложения."""
    settings = get_settings()
    app.state.started_at = monotonic()
    init_db()  # автоинициализация служебной БД при первом старте (P0.7)

    pool_manager = ConnectionPoolManager(
        PoolSettings(
            max_size=settings.pool_max_size,
            acquire_timeout=settings.pool_acquire_timeout,
            idle_timeout=settings.pool_idle_timeout,
            query_timeout=settings.pool_query_timeout,
        )
    )
    app.state.pool_manager = pool_manager

    monitor = StatusMonitor(interval_seconds=settings.monitor_interval_seconds)
    app.state.status_monitor = monitor
    staging_cleanup = StagingCleanupScheduler(
        interval_seconds=settings.staging_cleanup_interval_seconds,
        ttl_hours=settings.staging_ttl_hours,
        pool_manager=pool_manager,
    )
    app.state.staging_cleanup = staging_cleanup
    if settings.monitor_enabled:
        monitor.start()
        staging_cleanup.start()

    # Планировщик заданий: лидер выбирается локом, остальные воркеры его не дублируют
    job_scheduler = JobSchedulerService(
        pool_manager=pool_manager,
        broadcaster=ws_manager,
    )
    app.state.job_scheduler = job_scheduler
    if settings.scheduler_enabled:
        job_scheduler.start()

    # Ротация журналов служебной БД: архивация по месяцам, лимит размера (P7.6)
    log_rotation = LogRotationService(
        interval_seconds=settings.logs_rotation_interval_seconds,
    )
    app.state.log_rotation = log_rotation
    if settings.logs_enabled:
        log_rotation.start()

    # Мост событий ws_events: каждый воркер рассылает события своим клиентам (P5.9)
    events_task = asyncio.create_task(ws_events_bridge(ws_manager))
    app.state.events_bridge_task = events_task

    logger.info(
        "Старт %s v%s (env=%s, port=%s)",
        settings.app_name,
        settings.app_version,
        settings.app_env,
        settings.port,
    )
    try:
        yield
    finally:
        events_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await events_task
        await job_scheduler.stop()
        await staging_cleanup.stop()
        await log_rotation.stop()
        await monitor.stop()
        pool_manager.close_all()
        logger.info("Остановка %s", settings.app_name)


def create_app() -> FastAPI:
    """Фабрика приложения: удобно для тестов и gunicorn."""
    setup_logging()
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        lifespan=lifespan,
    )
    install_error_handlers(app)
    app.include_router(health_router)
    app.include_router(queries_router)
    app.include_router(connections_router)
    app.include_router(files_router)
    app.include_router(jobs_router)
    app.include_router(sync_router)
    app.include_router(tables_router)
    app.include_router(logs_router)
    app.include_router(dashboard_router)
    app.include_router(ws_router)

    # Рантайм без Node.js и nginx: собранный фронтенд раздает сам Python-сервер (P5.11).
    # Mount регистрируется последним, поэтому маршруты REST API и WebSocket срабатывают первыми.
    static_dir = Path(settings.static_dir)
    if static_dir.is_dir():
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="frontend")
    else:

        @app.get("/", tags=["service"])
        async def root() -> dict:
            """Страница-заглушка: сервер работает, фронтенд не собран."""
            return {
                "app": settings.app_name,
                "version": settings.app_version,
                "status": "ok",
                "hint": "Фронтенд не собран: выполните npm run build в frontend/ "
                "или задайте STATIC_DIR",
            }

    return app


app = create_app()
