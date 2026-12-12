"""Тесты копирования части данных в перекрестной синхронизации (Этап 20).

limit_rows переносит только первые N строк источника - для записи части
данных в другую таблицу при тестировании (MySQL/MSSQL -> MySQL, MySQL/MSSQL
-> SQLite). Движок универсален, unit-проверки идут на паре SQLite -> SQLite
(как в test_cross_sync.py); пары с реальными MySQL/MSSQL - в integration.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.init_db import apply_schema
from app.services.connections import create_connection
from app.services.cross_sync import (
    _parse_limit_rows,
    run_cross_sync,
    run_cross_sync_job,
    try_start_cross_run,
)
from app.services.pool import ConnectionPoolManager

SRC_DDL = """
CREATE TABLE items (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL
);
INSERT INTO items (id, title) VALUES
    (1, 'r01'), (2, 'r02'), (3, 'r03'), (4, 'r04'), (5, 'r05'),
    (6, 'r06'), (7, 'r07'), (8, 'r08'), (9, 'r09'), (10, 'r10'),
    (11, 'r11'), (12, 'r12'), (13, 'r13'), (14, 'r14'), (15, 'r15'),
    (16, 'r16'), (17, 'r17'), (18, 'r18'), (19, 'r19'), (20, 'r20');
"""


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    db_path = tmp_path / "service.db"
    conn = sqlite3.connect(db_path)
    try:
        apply_schema(conn)
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    get_settings.cache_clear()

    src_db = tmp_path / "src.db"
    src = sqlite3.connect(src_db)
    src.executescript(SRC_DDL)
    src.commit()
    src.close()

    dst_db = tmp_path / "dst.db"
    dst = sqlite3.connect(dst_db)
    dst.commit()
    dst.close()

    src_conn = create_connection("src", "sqlite", {"file_path": str(src_db)}, db_path=db_path)
    dst_conn = create_connection("dst", "sqlite", {"file_path": str(dst_db)}, db_path=db_path)
    return {
        "db": db_path,
        "dst_db": dst_db,
        "src": src_conn,
        "dst": dst_conn,
        "pool": ConnectionPoolManager(),
        "source": {"connection_id": src_conn.id, "database": None},
        "target": {"connection_id": dst_conn.id, "database": None},
    }


def _dst_rows(env: dict, table: str = "items") -> list[tuple]:
    conn = sqlite3.connect(env["dst_db"])
    try:
        rows = conn.execute(f"SELECT id, title FROM {table} ORDER BY id").fetchall()
    finally:
        conn.close()
    return rows


def test_parse_limit_rows() -> None:
    assert _parse_limit_rows({}) is None
    assert _parse_limit_rows({"limit_rows": None}) is None
    assert _parse_limit_rows({"limit_rows": 0}) is None
    assert _parse_limit_rows({"limit_rows": ""}) is None
    assert _parse_limit_rows({"limit_rows": "25"}) == 25
    assert _parse_limit_rows({"limit_rows": 7}) == 7
    for bad in (-1, "abc", 2.5):
        with pytest.raises(AppError) as exc_info:
            _parse_limit_rows({"limit_rows": bad})
        assert exc_info.value.code == "invalid_cross_sync_limit"


def test_full_mode_copies_only_first_rows(env: dict) -> None:
    """Полная перезаливка с лимитом: в приемнике только первые 5 строк."""
    run_id = try_start_cross_run(
        mode="full",
        source_connection_id=env["source"]["connection_id"],
        target_connection_id=env["target"]["connection_id"],
        source_table="items",
        target_table="items",
        user="tester",
        db_path=env["db"],
    )
    result = run_cross_sync(
        env["source"],
        env["target"],
        env["pool"],
        table="items",
        mode="full",
        run_id=run_id,
        user="tester",
        batch_size=3,
        limit_rows=5,
        db_path=env["db"],
    )
    assert result["status"] == "ok"
    assert result["processed"] == 5
    assert result["inserted"] == 5
    assert [row[0] for row in _dst_rows(env)] == [1, 2, 3, 4, 5]


def test_addrows_mode_with_limit(env: dict) -> None:
    """Дозаливка новых строк с лимитом: таблица приемника уже существует."""
    conn = sqlite3.connect(env["dst_db"])
    try:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
        conn.execute("INSERT INTO items (id, title) VALUES (1, 'r01'), (2, 'r02')")
        conn.commit()
    finally:
        conn.close()
    run_id = try_start_cross_run(
        mode="addrows",
        source_connection_id=env["source"]["connection_id"],
        target_connection_id=env["target"]["connection_id"],
        source_table="items",
        target_table="items",
        user="tester",
        db_path=env["db"],
    )
    result = run_cross_sync(
        env["source"],
        env["target"],
        env["pool"],
        table="items",
        mode="addrows",
        run_id=run_id,
        user="tester",
        batch_size=4,
        limit_rows=3,
        db_path=env["db"],
    )
    assert result["status"] == "ok"
    # ключи > максимума приемника (2), но не больше 3 строк
    assert [row[0] for row in _dst_rows(env)] == [1, 2, 3, 4, 5]


def test_upsert_mode_with_limit(env: dict) -> None:
    conn = sqlite3.connect(env["dst_db"])
    try:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
        conn.execute("INSERT INTO items (id, title) VALUES (1, 'old'), (2, 'old')")
        conn.commit()
    finally:
        conn.close()
    run_id = try_start_cross_run(
        mode="upsert",
        source_connection_id=env["source"]["connection_id"],
        target_connection_id=env["target"]["connection_id"],
        source_table="items",
        target_table="items",
        user="tester",
        db_path=env["db"],
    )
    result = run_cross_sync(
        env["source"],
        env["target"],
        env["pool"],
        table="items",
        mode="upsert",
        run_id=run_id,
        user="tester",
        batch_size=6,
        limit_rows=6,
        db_path=env["db"],
    )
    assert result["status"] == "ok"
    rows = _dst_rows(env)
    # 6 обработанных строк: 2 обновлены + 4 вставлены
    assert [row[0] for row in rows] == [1, 2, 3, 4, 5, 6]
    assert rows[0][1] == "r01"  # обновлено
    assert rows[1][1] == "r02"


def test_job_payload_passes_limit_rows(env: dict) -> None:
    """payload задания планировщика (совпадает с телом POST /api/cross-sync/run)."""
    summary = run_cross_sync_job(
        {
            "source": env["source"],
            "target": env["target"],
            "tables": ["items"],
            "mode": "full",
            "batch_size": 3,
            "limit_rows": 4,
        },
        env["pool"],
        db_path=env["db"],
        user="scheduler",
    )
    assert summary["status"] == "ok"
    assert [row[0] for row in _dst_rows(env)] == [1, 2, 3, 4]


def test_limit_larger_than_table_copies_everything(env: dict) -> None:
    run_id = try_start_cross_run(
        mode="full",
        source_connection_id=env["source"]["connection_id"],
        target_connection_id=env["target"]["connection_id"],
        source_table="items",
        target_table="items",
        user="tester",
        db_path=env["db"],
    )
    run_cross_sync(
        env["source"],
        env["target"],
        env["pool"],
        table="items",
        mode="full",
        run_id=run_id,
        user="tester",
        batch_size=5,
        limit_rows=100,
        db_path=env["db"],
    )
    assert len(_dst_rows(env)) == 20
