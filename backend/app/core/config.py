"""Конфигурация приложения из переменных окружения (.env)."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent.parent  # backend/


class Settings(BaseSettings):
    """Все параметры сервера читаются из окружения или файла .env."""

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Sql-web-client"
    app_version: str = "0.1.0"
    app_env: str = "development"  # development | production
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"

    # Служебная БД SQLite (пользователи, подключения, задания, журналы)
    database_path: Path = BASE_DIR / "data" / "sqlweb.db"
    # DDL служебных таблиц (P0.7)
    schema_path: Path = BASE_DIR.parent / "docs" / "schema.sql"
    # Каталог собранного фронтенда: раздается Python-сервером без nginx и Node.js (P5.11)
    static_dir: Path = BASE_DIR.parent / "frontend" / "dist"

    # Ключи безопасности (заполняются до релиза; разные по назначению)
    secret_key: str = "change-me-jwt"
    fernet_key: str = "change-me-fernet"

    # Пул соединений к целевым БД (P1.6)
    pool_max_size: int = 5
    pool_acquire_timeout: float = 5.0
    pool_idle_timeout: float = 300.0
    pool_query_timeout: float = 30.0

    # Защита при выполнении SQL-запросов (P3.11)
    query_default_limit: int = 500
    query_max_rows: int = 5000
    query_default_timeout_ms: int = 30000
    query_max_timeout_ms: int = 120000

    # Файловые источники и staging SQLite (Этап 4)
    staging_dir: Path = BASE_DIR / "data" / "staging"
    staging_ttl_hours: int = 24
    staging_cleanup_interval_seconds: int = 3600
    upload_dir: Path = BASE_DIR / "data" / "uploads"
    mdb_max_upload_mb: int = 200
    mdb_min_free_space_mb: int = 100

    # Фоновый мониторинг статусов подключений (P1.8)
    monitor_enabled: bool = True
    monitor_interval_seconds: int = 30

    # Планировщик заданий (Этап 5)
    scheduler_timezone: str = "Europe/Moscow"
    scheduler_enabled: bool = True
    scheduler_resync_seconds: int = 15
    scheduler_misfire_grace_seconds: int = 300

    # Плановая перезагрузка воркеров gunicorn (P0.4)
    workers: int = 2
    max_requests: int = 10000
    max_requests_jitter: int = 500


@lru_cache
def get_settings() -> Settings:
    """Единственный экземпляр настроек на процесс."""
    return Settings()
