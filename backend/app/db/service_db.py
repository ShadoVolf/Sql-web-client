"""Подключение к служебной базе данных SQLite (sqlweb.db)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.core.config import get_settings


def open_service_db(db_path: Path | None = None) -> sqlite3.Connection:
    """Открывает соединение со служебной SQLite с включенными внешними ключами."""
    path = Path(db_path) if db_path is not None else Path(get_settings().database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def service_db_session(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Контекстный менеджер транзакции для служебной БД."""
    conn = open_service_db(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
