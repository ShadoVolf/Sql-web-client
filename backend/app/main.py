"""Точка входа сервера Sql-web-client."""

import logging
from contextlib import asynccontextmanager
from time import monotonic

from fastapi import FastAPI

from app.api.health import router as health_router
from app.core.config import get_settings
from app.core.errors import install_error_handlers
from app.core.logging import setup_logging
from app.db.init_db import init_db

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Старт и остановка приложения."""
    settings = get_settings()
    app.state.started_at = monotonic()
    init_db()  # автоинициализация служебной БД при первом старте (P0.7)
    logger.info(
        "Старт %s v%s (env=%s, port=%s)",
        settings.app_name,
        settings.app_version,
        settings.app_env,
        settings.port,
    )
    # Здесь позже подключается инициализация служебной БД (P0.7) и планировщик.
    yield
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

    @app.get("/", tags=["service"])
    async def root() -> dict:
        """Страница-заглушка: сервер работает."""
        return {
            "app": settings.app_name,
            "version": settings.app_version,
            "status": "ok",
        }

    return app


app = create_app()
