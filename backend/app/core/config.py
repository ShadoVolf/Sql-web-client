"""Конфигурация приложения: config.ini рядом с исполняемым файлом, окружение и .env (P5.12).

Приоритет параметров: переменные окружения -> config.ini -> файл .env -> значения
по умолчанию. config.ini ищется в директории исполняемого файла (exe при сборке
PyInstaller или backend/ при запуске из репозитория) и создается автоматически
со значениями по умолчанию при первом запуске через run.py.
"""

from __future__ import annotations

import configparser
import os
import sys
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

FROZEN = bool(getattr(sys, "frozen", False))  # True внутри exe, собранного PyInstaller

CONFIG_FILENAME = "config.ini"

# Ключи, значения которых трактуются как пути относительно файла config.ini
_PATH_KEYS = frozenset(
    {
        "database_path",
        "schema_path",
        "static_dir",
        "staging_dir",
        "upload_dir",
        "bridge_dir",
        "downloads_dir",
    }
)


def _base_dir() -> Path:
    """Директория исполняемого файла: exe при сборке, backend/ при запуске из репозитория."""
    if FROZEN:
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


BASE_DIR = _base_dir()

CONFIG_INI_TEMPLATE = """\
# Настройки сервера Sql-web-client. Файл читается при каждом запуске и должен
# лежать рядом с исполняемым файлом (exe) сервера (P5.12).
# Приоритет: переменные окружения -> этот файл -> .env -> значения по умолчанию.
# Пути можно задавать абсолютные или относительные от расположения этого файла.

[server]
# Адрес и порт веб-интерфейса и REST API
host = 0.0.0.0
port = 8000
app_env = production
log_level = INFO
workers = 2
# HTTPS (P8.5): пути к сертификату и ключу PEM - и uvicorn/run.py, и
# gunicorn обслуживают TLS сами. Пусто - HTTP (TLS терминирует reverse proxy).
# ssl_certfile = /etc/ssl/sqlweb/server.crt
# ssl_keyfile = /etc/ssl/sqlweb/server.key

[database]
# Служебная SQLite: пользователи, подключения, задания, журналы
database_path = data/sqlweb.db

[web]
# Каталог собранного фронтенда раздается самим Python-сервером (P5.11).
# По умолчанию при запуске из репозитория используется ../frontend/dist
# static_dir = ../frontend/dist

[security]
# Смените перед продуктивным использованием; ключи должны быть разными
# (P8.3): secret_key подписывает JWT-сессии, fernet_key шифрует пароли
# подключений к БД
secret_key = change-me-jwt
fernet_key = change-me-fernet
# Пароль администратора admin, создаваемого при первом старте с пустой
# таблицей users (P8.1); смените пароль при первом входе
admin_initial_password = admin
# Проверка JWT-сессий на всех /api-эндпоинтах (P8.1). Отключать можно только
# для локальной разработки и тестов: без входа доступа нет.
auth_required = true
# Срок жизни access-токена (минуты) и refresh-токена (дни)
access_token_minutes = 30
refresh_token_days = 7

[pool]
pool_max_size = 5
pool_acquire_timeout = 5.0
pool_idle_timeout = 300.0
pool_query_timeout = 30.0

[queries]
query_default_limit = 500
query_max_rows = 5000
query_default_timeout_ms = 30000
query_max_timeout_ms = 120000

[files]
staging_dir = data/staging
upload_dir = data/uploads
staging_ttl_hours = 24
staging_cleanup_interval_seconds = 3600
mdb_max_upload_mb = 200
mdb_min_free_space_mb = 100
# Скачивание архивов с серверов приложений HTTP (задача 17): каталог для
# zip-архивов и распакованных файлов, лимиты размера и свободного места
downloads_dir = data/downloads
http_download_max_mb = 200
http_download_min_free_space_mb = 100
http_extract_max_mb = 1024

[monitor]
monitor_enabled = true
monitor_interval_seconds = 30

[scheduler]
scheduler_timezone = Europe/Moscow
scheduler_enabled = true
scheduler_resync_seconds = 15
scheduler_misfire_grace_seconds = 300

[logs]
# Ротация журналов (Этап 7): записи старше logs_retention_months месяцев
# переносятся в архивные таблицы <table>_YYYYMM, архивы старше
# logs_archive_retention_months месяцев удаляются.
logs_enabled = true
logs_rotation_interval_seconds = 3600
logs_retention_months = 6
logs_archive_retention_months = 12
# Ограничение размера служебной БД, МБ (0 - без ограничения):
# при превышении сначала удаляются самые старые архивы, затем старые записи журналов.
logs_max_db_size_mb = 500

[alerts]
# Интеграция с Rocket.Chat (Этап 12): уведомления об ошибках по типам.
# Настройки можно менять во время работы на странице «Настройки»
# (раздел «Rocket.Chat»); значения из config.ini - база по умолчанию.
# Отключается в настройках (alerts_enabled = false) - по умолчанию выключено.
alerts_enabled = false
# webhook: Incoming Webhook Rocket.Chat (alerts_url = https://<host>/hooks/<token>)
# alert_server: alert-сервер RoketBot (alerts_url = http://<host>:8085/alert,
# alerts_token = ALERT_HTTP_TOKEN из .env бота)
alerts_mode = webhook
alerts_url =
alerts_token =
alerts_channel =
alerts_source = sql-web-client
# Порог уровня: info | warning | error | critical
alerts_min_level = error
# Типы ошибок для отправки: 'all' или список через запятую
# (sync, cross_sync, job, query, connection, system, alerts)
alerts_categories = all
# Защита от потока сообщений: дедупликация одинаковых текстов и лимит частоты
alerts_dedup_seconds = 60
alerts_rate_limit_per_minute = 30
alerts_timeout_seconds = 5
alerts_retries = 2

[resource_monitor]
# Монитор ресурсов сервера (Этап 12): CPU, память, диск, процесс (как в RoketBot)
resource_monitor_enabled = true
resource_monitor_interval_seconds = 5
resource_monitor_history_points = 300
"""


def apply_config_ini(path: Path | None = None) -> Path | None:
    """Загружает параметры из config.ini в переменные окружения (P5.12).

    Уже заданные переменные окружения не переопределяются: явное окружение
    (например, Docker) выигрывает у файла. Относительные пути ключей из
    _PATH_KEYS раскрываются от каталога с config.ini.
    """
    ini_path = Path(path) if path is not None else BASE_DIR / CONFIG_FILENAME
    if not ini_path.is_file():
        return None
    parser = configparser.ConfigParser()
    try:
        parser.read(ini_path, encoding="utf-8")
    except configparser.Error:
        return None
    for section in parser.sections():
        for key, raw_value in parser.items(section):
            env_key = key.strip().upper()
            value = raw_value.strip()
            if not value or env_key in os.environ:
                continue
            if key.strip().lower() in _PATH_KEYS and not Path(value).is_absolute():
                value = str((ini_path.parent / value).resolve())
            os.environ[env_key] = value
    return ini_path


def ensure_default_config_ini(path: Path | None = None) -> Path:
    """Создает config.ini с настройками по умолчанию при первом запуске (P5.12).

    Вызывается запускателем run.py; конфигурация модуля файл только читает,
    поэтому импорт в тестах и воркерах gunicorn не создает побочных файлов.
    """
    ini_path = Path(path) if path is not None else BASE_DIR / CONFIG_FILENAME
    if not ini_path.exists():
        try:
            ini_path.write_text(CONFIG_INI_TEMPLATE, encoding="utf-8")
        except OSError:
            pass  # каталог недоступен для записи: работаем на встроенных значениях
    apply_config_ini(ini_path)
    return ini_path


# Значения применяются до первого обращения к get_settings() (P5.12)
apply_config_ini()


class Settings(BaseSettings):
    """Все параметры сервера: окружение -> config.ini -> .env -> значения по умолчанию."""

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Sql-web-client"
    # 1.2.5 - исправление регрессии v1.0.4: таблицы не открывались в
    # режиме редактора (пустое окно при выборе из дерева) - buildColumnDefs
    # использовала удаленный из сигнатуры параметр editable (ReferenceError
    # при рендере TableEditor). Параметр возвращен, PK-колонки («ID»)
    # остались редактируемыми; в проект добавлен ESLint (no-undef) и
    # frontend-задача CI. Версию видно в GET /api/health - по ней можно
    # проверить, что сервер перезапущен на исправленном коде.
    app_version: str = "1.2.5"
    app_env: str = "development"  # development | production
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"

    # HTTPS (P8.5): сертификат и ключ PEM; пусто - HTTP без TLS
    ssl_certfile: str = ""
    ssl_keyfile: str = ""

    # Служебная БД SQLite (пользователи, подключения, задания, журналы)
    database_path: Path = BASE_DIR / "data" / "sqlweb.db"
    # DDL служебных таблиц (P0.7)
    schema_path: Path = (
        BASE_DIR / "docs" / "schema.sql" if FROZEN else BASE_DIR.parent / "docs" / "schema.sql"
    )
    # Каталог собранного фронтенда: раздается Python-сервером без nginx и Node.js (P5.11)
    static_dir: Path = (
        BASE_DIR / "frontend-dist" if FROZEN else BASE_DIR.parent / "frontend" / "dist"
    )

    # Ключи безопасности (заполняются до релиза; разные по назначению)
    secret_key: str = "change-me-jwt"
    fernet_key: str = "change-me-fernet"

    # Авторизация (P8.1): JWT-сессии. auth_required=false - только локальная
    # разработка и тесты; в prod без входа доступа нет.
    auth_required: bool = True
    access_token_minutes: int = 30
    refresh_token_days: int = 7
    admin_initial_password: str = "admin"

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

    # Редактор BLOB-полей (Этап 36): максимум одного значения BLOB,
    # которое сервер читает из БД и принимает на запись. Лимит проверяется
    # по исходным байтам (base64 в JSON раздувается ~4/3).
    blob_max_bytes: int = 64 * 1024 * 1024

    # Файловые источники и staging SQLite (Этап 4)
    staging_dir: Path = BASE_DIR / "data" / "staging"
    staging_ttl_hours: int = 24
    staging_cleanup_interval_seconds: int = 3600
    upload_dir: Path = BASE_DIR / "data" / "uploads"
    mdb_max_upload_mb: int = 200
    mdb_min_free_space_mb: int = 100

    # Серверы приложений HTTP (задача 17): скачивание zip-архивов файлов
    # измерений, распаковка и подключение распакованных файлов как источников
    downloads_dir: Path = BASE_DIR / "data" / "downloads"
    http_download_max_mb: int = 200
    http_download_min_free_space_mb: int = 100
    http_extract_max_mb: int = 1024

    # Мост «файл <-> БД» (Этап 18): каталог файлов, выгруженных из MySQL
    bridge_dir: Path = BASE_DIR / "data" / "bridge"

    # Фоновый мониторинг статусов подключений (P1.8)
    monitor_enabled: bool = True
    monitor_interval_seconds: int = 30

    # Планировщик заданий (Этап 5)
    scheduler_timezone: str = "Europe/Moscow"
    scheduler_enabled: bool = True
    scheduler_resync_seconds: int = 15
    scheduler_misfire_grace_seconds: int = 300

    # Ротация и архивация журналов (Этап 7)
    logs_enabled: bool = True
    logs_rotation_interval_seconds: int = 3600
    logs_retention_months: int = 6
    logs_archive_retention_months: int = 12
    logs_max_db_size_mb: int = 500

    # Интеграция с Rocket.Chat (Этап 12): базовые значения, изменяются
    # во время работы через страницу «Настройки» (таблица app_settings)
    alerts_enabled: bool = False
    alerts_mode: str = "webhook"  # webhook | alert_server
    alerts_url: str = ""
    alerts_token: str = ""
    alerts_channel: str = ""
    alerts_source: str = "sql-web-client"
    alerts_min_level: str = "error"  # info | warning | error | critical
    alerts_categories: str = "all"  # типы ошибок: 'all' или список через запятую
    alerts_dedup_seconds: int = 60
    alerts_rate_limit_per_minute: int = 30
    alerts_timeout_seconds: float = 5.0
    alerts_retries: int = 2

    # Монитор ресурсов сервера (Этап 12, как в RoketBot)
    resource_monitor_enabled: bool = True
    resource_monitor_interval_seconds: int = 5
    resource_monitor_history_points: int = 300

    # Плановая перезагрузка воркеров gunicorn (P0.4)
    workers: int = 2
    max_requests: int = 10000
    max_requests_jitter: int = 500


@lru_cache
def get_settings() -> Settings:
    """Единственный экземпляр настроек на процесс."""
    return Settings()
