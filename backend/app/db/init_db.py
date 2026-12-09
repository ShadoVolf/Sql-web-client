"""Автоинициализация служебной БД при первом старте сервера (P0.7).

DDL хранится в docs/schema.sql; скрипт идемпотентен (CREATE IF NOT EXISTS),
поэтому запуск повторяется безопасно.
"""

import logging
import sqlite3
from pathlib import Path

from app.core.config import get_settings

logger = logging.getLogger(__name__)


def _migrate_service_db(conn: sqlite3.Connection) -> None:
    """Досыпает колонки, добавленные в schema.sql после первого релиза.

    CREATE TABLE IF NOT EXISTS не трогает существующие таблицы, поэтому новые
    колонки добавляются явными ALTER TABLE (идемпотентно, по списку колонок).
    """
    migrations: dict[str, list[tuple[str, str]]] = {
        # таблица: [(колонка, DDL-описание)]
        "sync_tasks": [("options", "TEXT NOT NULL DEFAULT '{}'")],
        "sync_runs": [("message", "TEXT")],
        # видимость подключений по ролям (P8.6): минимальная роль для доступа
        "connections": [("min_role", "TEXT NOT NULL DEFAULT 'viewer'")],
    }
    for table, columns in migrations.items():
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if not existing:
            continue  # таблицы еще нет - ее создаст schema.sql целиком
        for column, ddl in columns:
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                logger.info("Миграция служебной БД: %s.%s добавлена", table, column)


def apply_schema(conn: sqlite3.Connection) -> None:
    """Создает служебные таблицы и индексы, если их еще нет."""
    settings = get_settings()
    schema_path = Path(settings.schema_path)
    if not schema_path.is_file():
        raise FileNotFoundError(f"Не найден файл схемы: {schema_path}")
    conn.executescript(schema_path.read_text(encoding="utf-8"))
    _migrate_service_db(conn)


def init_db() -> None:
    """Открывает служебную SQLite и применяет схему."""
    settings = get_settings()
    db_path = Path(settings.database_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        apply_schema(conn)
        conn.commit()
        logger.info("Служебная БД готова: %s", db_path)
    finally:
        conn.close()
