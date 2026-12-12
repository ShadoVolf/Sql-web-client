"""Интеграционный тест адаптера SQLite на реальном файле БД (P9.2).

В отличие от unit-тестов адаптера проверяет полный путь через службу
подключений и движок синхронизации: создание источника через службу
подключений, перенос данных SQLite -> SQLite в трёх режимах, работа
с типами (десятичные дроби), блокировка записи в read_only.
Требует только стандартную библиотеку, поэтому выполняется без Docker.
"""

from __future__ import annotations

import sqlite3
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.db.adapters import ConnectionConfig, ReadOnlyViolationError, create_adapter
from app.db.init_db import apply_schema
from app.services.connections import create_connection
from app.services.pool import ConnectionPoolManager
from app.services.sync_engine import run_sync
from app.services.sync_tasks import create_sync_task

pytestmark = [pytest.mark.integration]


@pytest.fixture
def service_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Служебная БД приложения с настроенным окружением."""
    db_path = tmp_path / "service.db"
    conn = sqlite3.connect(db_path)
    try:
        apply_schema(conn)
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    get_settings.cache_clear()
    yield db_path
    get_settings.cache_clear()


@pytest.fixture
def source_db(tmp_path: Path) -> Path:
    """Файл исходной БД с типовым набором данных (числа, строки, даты)."""
    db_file = tmp_path / f"it_src_{uuid.uuid4().hex[:8]}.db"
    conn = sqlite3.connect(db_file)
    try:
        conn.executescript(
            """
            -- INT (не INTEGER) у ключа: НЕ rowid-алиас, PRIMARY KEY получает реальный индекс
            CREATE TABLE parts (
                id INT NOT NULL,
                title TEXT NOT NULL,
                price NUMERIC(12, 2) NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (id)
            );
            CREATE INDEX idx_parts_title ON parts (title);
            INSERT INTO parts (id, title, price, updated_at) VALUES
                (1, 'РК507-98.415М-220', 1250.50, '2026-12-01 10:00:00'),
                (2, 'РК457-96.320М-110', 980.00, '2026-12-02 11:30:00'),
                (3, 'РК452-96.310М-050', 762.25, '2026-12-03 12:45:00');
            """
        )
        conn.commit()
    finally:
        conn.close()
    return db_file


def _adapter(db_file: Path, read_only: bool = False) -> ConnectionConfig:
    return ConnectionConfig(kind="sqlite", file_path=str(db_file), read_only=read_only)


def _create_target(target_file: Path) -> None:
    """Пустая таблица-приёмник: синхронизация требует существующую структуру."""
    conn = sqlite3.connect(target_file)
    try:
        conn.execute(
            """
            CREATE TABLE parts (
                id INT NOT NULL,
                title TEXT NOT NULL,
                price NUMERIC(12, 2) NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (id)
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_sqlite_file_full_roundtrip(source_db: Path) -> None:
    """Полный цикл: метаданные, транзакции, маппинг типов Decimal."""
    with create_adapter(_adapter(source_db)) as db:
        t_res = db.test_connection()
        assert t_res.ok is True

        assert "main" in db.list_databases()
        assert "parts" in {t.name for t in db.list_tables()}

        cols = db.list_columns("parts")
        assert [c.name for c in cols] == ["id", "title", "price", "updated_at"]
        assert cols[0].primary_key is True

        assert any(idx.primary for idx in db.get_indexes("parts"))

        db.begin()
        db.execute(
            "INSERT INTO parts (id, title, price, updated_at) VALUES (?, ?, ?, ?)",
            (4, "РК457-96.320М-030", Decimal("310.00"), "2026-12-04 09:15:00"),
        )
        db.commit()

        db.begin()
        db.execute(
            "INSERT INTO parts (id, title, price, updated_at) VALUES (?, ?, ?, ?)",
            (5, "откат", 0, "2026-12-05 00:00:00"),
        )
        db.rollback()

        res = db.select("SELECT id, title, price FROM parts ORDER BY id")
        assert len(res.rows) == 4
        assert float(res.rows[0][2]) == pytest.approx(1250.50)
        assert res.rows[3][1] == "РК457-96.320М-030"


def test_sqlite_to_sqlite_sync_replace_upsert(
    service_db: Path, source_db: Path, tmp_path: Path
) -> None:
    """Синхронизация SQLite -> SQLite через службы приложения: replace, upsert."""
    target_file = tmp_path / f"it_dst_{uuid.uuid4().hex[:8]}.db"
    _create_target(target_file)
    src_conn = create_connection(
        "it-src", "sqlite", {"file_path": str(source_db)}, db_path=service_db
    )
    dst_conn = create_connection(
        "it-dst", "sqlite", {"file_path": str(target_file)}, db_path=service_db
    )
    pool = ConnectionPoolManager()

    task = create_sync_task(
        name="it-sync-parts",
        source={"connection_id": src_conn.id, "database": None, "table": "parts"},
        target={"connection_id": dst_conn.id, "database": None, "table": "parts"},
        mode="replace",
        key_columns=["id"],
        db_path=service_db,
    )
    stats = run_sync(task, pool, db_path=service_db, user="it-test")
    assert stats["status"] == "ok"
    assert stats["inserted"] == 3
    assert stats["failed"] == 0

    # upsert: одна строка изменена, одна добавлена — целевая БД обновляется
    conn = sqlite3.connect(source_db)
    try:
        conn.execute("UPDATE parts SET price = 1450.00 WHERE id = 1")
        conn.execute(
            "INSERT INTO parts (id, title, price, updated_at) VALUES (?, ?, ?, ?)",
            (5, "РК450-96.310М-010", 500.00, "2026-12-05 08:00:00"),
        )
        conn.commit()
    finally:
        conn.close()

    task = create_sync_task(
        name="it-sync-parts-upsert",
        source={"connection_id": src_conn.id, "database": None, "table": "parts"},
        target={"connection_id": dst_conn.id, "database": None, "table": "parts"},
        mode="upsert",
        key_columns=["id"],
        db_path=service_db,
    )
    stats = run_sync(task, pool, db_path=service_db, user="it-test")
    assert stats["status"] == "ok"
    # совпавшие строки перезаписываются: 3 совпавших (id 1-3) + 1 вставленная (id 5)
    assert stats["updated"] == 3
    assert stats["inserted"] == 1

    check = sqlite3.connect(target_file)
    try:
        rows = check.execute("SELECT id, price FROM parts ORDER BY id").fetchall()
    finally:
        check.close()
    assert len(rows) == 4
    assert rows[0][1] == pytest.approx(1450.00)
    assert rows[3][0] == 5


def test_sqlite_read_only_blocks_writes(source_db: Path) -> None:
    """Подключение read_only к файлу SQLite запрещает запись (P8.4)."""
    with create_adapter(_adapter(source_db, read_only=True)) as db:
        assert db.select("SELECT COUNT(*) FROM parts").rows == [[3]]
        with pytest.raises(ReadOnlyViolationError):
            db.execute("DELETE FROM parts")
