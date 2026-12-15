"""Точка входа сервера Sql-web-client."""

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.alerts import router as alerts_router
from app.api.auth import router as auth_router
from app.api.connections import router as connections_router
from app.api.cross_sync import router as cross_sync_router
from app.api.dashboard import router as dashboard_router
from app.api.driver_write import router as driver_write_router
from app.api.file_archive import router as file_archive_router
from app.api.file_bridge import router as file_bridge_router
from app.api.file_convert import router as file_convert_router
from app.api.file_sources import router as file_sources_router
from app.api.files import router as files_router
from app.api.health import router as health_router
from app.api.http_servers import router as http_servers_router
from app.api.jobs import router as jobs_router
from app.api.logs import router as logs_router
from app.api.measure_files import router as measure_files_router
from app.api.queries import router as queries_router
from app.api.psi_archive import router as psi_archive_router
from app.api.qcc_viewer import router as qcc_viewer_router
from app.api.sync import router as sync_router
from app.api.spec_archive import router as spec_archive_router
from app.api.system import router as system_router
from app.api.table_archive import router as table_archive_router
from app.api.tables import router as tables_router
from app.api.users import router as users_router
from app.api.ws import router as ws_router
from app.api.ws import ws_manager
from app.core.auth import decode_access_token
from app.core.config import get_settings
from app.core.errors import AppError, install_error_handlers
from app.core.logging import setup_logging
from app.db.init_db import init_db
from app.services.alerts import ALERT_CLIENT, AlertSettings
from app.services.app_settings import load_alert_settings
from app.services.events import ws_events_bridge
from app.services.log_rotation import LogRotationService
from app.services.monitor import StatusMonitor
from app.services.pool import ConnectionPoolManager, PoolSettings
from app.services.resource_monitor import RESOURCE_MONITOR
from app.services.scheduler import JobSchedulerService
from app.services.staging import StagingCleanupScheduler
from app.services.users import bootstrap_admin

logger = logging.getLogger(__name__)

# Эндпоинты, доступные без входа (P8.1): здоровье для мониторинга, вход и
# обновление токена сами по себе являются началом сессии
PUBLIC_API_PATHS = {"/api/health", "/api/auth/login", "/api/auth/refresh"}

# Стандартные значения ключей из config.ini: в production их использование -
# повод для предупреждения в журнале (P8.3)
DEFAULT_JWT_KEY = "change-me-jwt"
DEFAULT_FERNET_KEY = "change-me-fernet"


def _audit_security_keys(settings) -> None:  # type: ignore[no-untyped-def]
    """Предупреждения о ключах безопасности при старте сервера (P8.3).

    Ключ JWT-сессий (secret_key) и ключ шифрования паролей подключений
    (fernet_key) должны быть разными и не стандартными в production.
    """
    if settings.secret_key == settings.fernet_key:
        logger.warning(
            "SECURITY: secret_key и fernet_key совпадают - задайте разные ключи "
            "в config.ini ([security]); JWT и шифрование паролей раздельны (P8.3)"
        )
    if settings.app_env == "production":
        if settings.secret_key == DEFAULT_JWT_KEY:
            logger.warning(
                "SECURITY: используется стандартный secret_key - замените его в "
                "config.ini ([security]) перед продуктивной эксплуатацией"
            )
        if settings.fernet_key == DEFAULT_FERNET_KEY:
            logger.warning(
                "SECURITY: используется стандартный fernet_key - замените его в "
                "config.ini ([security]); после смены ключа пароли подключений "
                "нужно сохранить заново"
            )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Старт и остановка приложения."""
    settings = get_settings()
    app.state.started_at = monotonic()
    _audit_security_keys(settings)  # предупреждения о ключах (P8.3)
    init_db()  # автоинициализация служебной БД при первом старте (P0.7)
    bootstrap_admin()  # первый администратор при пустой таблице users (P8.1)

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

    # Монитор ресурсов сервера (Этап 12, как в RoketBot)
    app.state.resource_monitor = RESOURCE_MONITOR
    RESOURCE_MONITOR.interval_seconds = settings.resource_monitor_interval_seconds
    RESOURCE_MONITOR.history_points = settings.resource_monitor_history_points
    RESOURCE_MONITOR.enabled = settings.resource_monitor_enabled
    if settings.resource_monitor_enabled:
        RESOURCE_MONITOR.start()

    # Интеграция с Rocket.Chat (Этап 12): базовые значения из config.ini,
    # переопределяются настройками app_settings; отключается в настройках
    app.state.alert_client = ALERT_CLIENT
    ALERT_CLIENT.reload(
        AlertSettings(
            load_alert_settings(
                {
                    "alerts.enabled": "true" if settings.alerts_enabled else "false",
                    "alerts.mode": settings.alerts_mode,
                    "alerts.url": settings.alerts_url,
                    "alerts.token": settings.alerts_token,
                    "alerts.channel": settings.alerts_channel,
                    "alerts.source": settings.alerts_source,
                    "alerts.min_level": settings.alerts_min_level,
                    "alerts.categories": settings.alerts_categories,
                    "alerts.dedup_seconds": str(settings.alerts_dedup_seconds),
                    "alerts.rate_limit_per_minute": str(settings.alerts_rate_limit_per_minute),
                    "alerts.timeout_seconds": str(settings.alerts_timeout_seconds),
                    "alerts.retries": str(settings.alerts_retries),
                }
            )
        )
    )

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
        await RESOURCE_MONITOR.stop()
        ALERT_CLIENT.stop()
        pool_manager.close_all()
        logger.info("Остановка %s", settings.app_name)


def _unauthorized(code: str, message: str) -> JSONResponse:
    """Ответ 401 в едином формате ошибок приложения."""
    return JSONResponse(
        status_code=401,
        content={"error": {"code": code, "message": message}},
    )


def install_auth_middleware(app: FastAPI) -> None:
    """Проверка JWT-сессии на всех /api-эндпоинтах, кроме публичных (P8.1, P8.2).

    Данные токена кладутся в request.state (user, user_id, role) - их читают
    журналирование (resolve_request_user) и проверки ролей (api/deps.py).
    auth_required=false (локальная разработка, тесты) полностью снимает проверку.
    """

    @app.middleware("http")
    async def auth_middleware(request, call_next):  # type: ignore[no-untyped-def]
        settings = get_settings()
        path = request.url.path
        if settings.auth_required and path.startswith("/api") and path not in PUBLIC_API_PATHS:
            authorization = request.headers.get("Authorization", "")
            token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
            if not token:
                return _unauthorized(
                    "unauthorized", "Требуется вход: выполните POST /api/auth/login"
                )
            try:
                payload = decode_access_token(token)
            except AppError as exc:
                return _unauthorized(exc.code, exc.message)
            request.state.user = str(payload.get("sub", "anonymous"))
            request.state.user_id = int(payload.get("uid", 0) or 0)
            request.state.role = str(payload.get("role", "viewer"))
        return await call_next(request)


class SPAStaticFiles(StaticFiles):
    """Раздача статики фронтенда с fallback на index.html для маршрутов SPA.

    React-приложение использует BrowserRouter: страницы вроде /dashboard или
    /tables существуют только на клиенте, файла в dist для них нет. Такой запрос
    (без расширения файла) отдает index.html, поэтому обновление страницы и
    прямые ссылки работают. Отсутствующие ассеты (.js, .css, .png) по-прежнему
    возвращают 404 - молча отдать им HTML нельзя.
    """

    async def get_response(self, path: str, scope):  # type: ignore[no-untyped-def]
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code == 404 and not self._looks_like_asset(path):
                return await super().get_response("index.html", scope)
            raise
        if response.status_code == 404 and not self._looks_like_asset(path):
            return await super().get_response("index.html", scope)
        return response

    @staticmethod
    def _looks_like_asset(path: str) -> bool:
        """Похоже на ассет (последний сегмент содержит расширение файла)."""
        last_segment = path.rsplit("/", 1)[-1]
        return "." in last_segment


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
    install_auth_middleware(app)
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(users_router)
    app.include_router(queries_router)
    app.include_router(connections_router)
    app.include_router(files_router)
    app.include_router(http_servers_router)
    app.include_router(file_bridge_router)
    app.include_router(driver_write_router)
    app.include_router(jobs_router)
    app.include_router(sync_router)
    app.include_router(cross_sync_router)
    app.include_router(alerts_router)
    app.include_router(system_router)
    app.include_router(tables_router)
    app.include_router(table_archive_router)
    app.include_router(file_archive_router)
    app.include_router(spec_archive_router)
    app.include_router(psi_archive_router)
    app.include_router(measure_files_router)
    app.include_router(file_convert_router)
    app.include_router(file_sources_router)
    app.include_router(qcc_viewer_router)
    app.include_router(logs_router)
    app.include_router(dashboard_router)
    app.include_router(ws_router)

    # Рантайм без Node.js и nginx: собранный фронтенд раздает сам Python-сервер (P5.11).
    # Mount регистрируется последним, поэтому маршруты REST API и WebSocket срабатывают первыми.
    # SPAStaticFiles отдает index.html для клиентских маршрутов (обновление страницы,
    # прямые ссылки вроде /dashboard не дают 404).
    static_dir = Path(settings.static_dir)
    if static_dir.is_dir():
        app.mount("/", SPAStaticFiles(directory=static_dir, html=True), name="frontend")
    else:

        @app.get("/", tags=["service"])
        async def root() -> dict:
            """Страница-заглушка: сервер работает, статика фронтенда не найдена."""
            return {
                "app": settings.app_name,
                "version": settings.app_version,
                "status": "ok",
                "hint": "Каталог статики фронтенда не найден: frontend/dist входит "
                "в состав репозитория - обновите рабочую копию (git pull) или "
                "задайте static_dir в config.ini ([web]) / переменную STATIC_DIR",
            }

    return app


app = create_app()
