"""Автоинициализация служебной БД при первом старте сервера (P0.7).

DDL хранится в docs/schema.sql; скрипт идемпотентен (CREATE IF NOT EXISTS),
поэтому запуск повторяется безопасно.
"""

import logging
import sqlite3
from pathlib import Path

from app.core.config import get_settings

logger = logging.getLogger(__name__)


def apply_schema(conn: sqlite3.Connection) -> None:
    """Создает служебные таблицы и индексы, если их еще нет."""
    settings = get_settings()
    schema_path = Path(settings.schema_path)
    if not schema_path.is_file():
        raise FileNotFoundError(f"Не найден файл схемы: {schema_path}")
    conn.executescript(schema_path.read_text(encoding="utf-8"))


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
