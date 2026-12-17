"""Юнит-тесты живого лога синхронизации (store, движок, REST API)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.db.adapters.base import QueryExecutionError
from app.db.init_db import apply_schema
from app.services.connections import create_connection
from app.services.pool import ConnectionPoolManager
from app.services.sync_engine import run_sync
from app.services.sync_live_log import LIVE_LOG_STORE, SyncLiveLogStore
from app.services.sync_tasks import create_sync_task


@pytest.fixture(autouse=True)
def _clean_store():
    """Изоляция: каждый тест получает пустое хранилище живых логов."""
    for run in list(LIVE_LOG_STORE):
        LIVE_LOG_STORE.clear_run(run.run_id)
    yield
    for run in list(LIVE_LOG_STORE):
        LIVE_LOG_STORE.clear_run(run.run_id)


# ---------- Хранилище ----------


def test_store_append_and_read() -> None:
    store = SyncLiveLogStore()
    entry = store.append(
        run_id=1,
        task_id=10,
        task_name="Задача A",
        dry_run=False,
        level="info",
        message="Прогон запущен",
        phase="start",
        status="running",
    )
    assert entry["seq"] == 1
    entry2 = store.append(
        run_id=1,
        task_id=10,
        task_name="Задача A",
        dry_run=False,
        level="error",
        message="Ошибка записи строки",
    )
    assert entry2["seq"] == 2

    summary, entries = store.get_entries(1, after_seq=0)
    assert summary["sync_task_id"] == 10
    assert summary["status"] == "running"
    assert len(entries) == 2
    assert entries[0]["message"] == "Прогон запущен"
    assert entries[1]["level"] == "error"

    # инкрементальная дозагрузка: только новые строки
    _, fresh = store.get_entries(1, after_seq=1)
    assert [e["seq"] for e in fresh] == [2]

    # несуществующий прогон
    with pytest.raises(KeyError):
        store.get_entries(999)


def test_store_unknown_level_is_info() -> None:
    store = SyncLiveLogStore()
    entry = store.append(
        run_id=5, task_id=1, task_name="t", dry_run=True, level="мусор", message="x"
    )
    assert entry["level"] == "info"


def test_store_ring_buffer_limit() -> None:
    store = SyncLiveLogStore(max_entries_per_run=100, max_runs_kept=10)
    for i in range(150):
        store.append(run_id=1, task_id=1, task_name="t", dry_run=False, message=f"line {i}")
    _, entries = store.get_entries(1, after_seq=0)
    assert len(entries) == 100  # deque обрезает старые
    assert entries[-1]["message"] == "line 149"
    assert entries[-1]["seq"] == 150


def test_store_list_and_clear() -> None:
    store = SyncLiveLogStore()
    store.append(run_id=1, task_id=10, task_name="A", dry_run=False, message="x", status="ok")
    store.append(run_id=2, task_id=20, task_name="B", dry_run=False, message="y")
    store.append(run_id=3, task_id=10, task_name="A", dry_run=False, message="z")

    runs = store.list_runs()
    assert len(runs) == 3
    assert {r["sync_task_id"] for r in runs} == {10, 20}

    only_a = store.list_runs(task_id=10)
    assert len(only_a) == 2

    assert store.clear_task(10) == 2
    assert len(store.list_runs()) == 1
    assert store.clear_run(2) is True
    assert store.list_runs() == []


# ---------- Движок: строки живого лога во время прогона ----------

SRC_DDL = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
INSERT INTO users (id, name) VALUES (1, 'Анна'), (2, 'Борис');
"""

DST_DDL = "CREATE TABLE clients (id INTEGER PRIMARY KEY, name TEXT);"


@pytest.fixture()
def sync_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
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
    dst.executescript(DST_DDL)
    dst.commit()
    dst.close()

    src_conn = create_connection("src", "sqlite", {"file_path": str(src_db)}, db_path=db_path)
    dst_conn = create_connection("dst", "sqlite", {"file_path": str(dst_db)}, db_path=db_path)
    task = create_sync_task(
        name="Копирование пользователей",
        source={"connection_id": src_conn.id, "table": "users"},
        target={"connection_id": dst_conn.id, "table": "clients"},
        mode="upsert",
        key_columns=["id"],
        column_map={"id": "id", "name": "name"},
        auto_add_columns=False,
        options={"batch_size": 1},
        enabled=True,
        db_path=db_path,
    )
    return {"db_path": db_path, "task": task}


def test_run_sync_writes_live_log(sync_env: dict) -> None:
    pool = ConnectionPoolManager()
    result = run_sync(sync_env["task"], pool, db_path=sync_env["db_path"], dry_run=False)
    assert result["status"] == "ok"

    runs = LIVE_LOG_STORE.list_runs()
    assert len(runs) == 1
    summary = runs[0]
    assert summary["sync_task_id"] == sync_env["task"].id
    assert summary["status"] == "ok"

    _, entries = LIVE_LOG_STORE.get_entries(summary["run_id"], after_seq=0)
    messages = [e["message"] for e in entries]
    phases = [e["phase"] for e in entries]

    # запуск, подготовка, запись по пакетам (batch_size=1), завершение
    assert any("запущен" in m for m in messages)
    assert any("Источник" in m for m in messages)
    assert any("Карта колонок" in m for m in messages)
    assert any("Строк в источнике: 2" in m for m in messages)
    assert any("Обработано" in m for m in messages)
    assert any("завершен" in m and "мс" in m for m in messages)
    assert "start" in phases and "finish" in phases and "writing" in phases

    # статусы финальных строк
    assert entries[-1]["level"] == "info"
    stats = summary["stats"]
    assert stats["inserted"] == 2


def test_run_sync_error_logged(sync_env: dict) -> None:
    # ломаем приемник: таблица удалена после создания задачи
    dst_path = str(sync_env["db_path"].parent / "dst.db")
    conn = sqlite3.connect(dst_path)
    conn.execute("DROP TABLE clients")
    conn.commit()
    conn.close()

    pool = ConnectionPoolManager()
    # AppError: приемник не резолвится (таблица удалена) - общий базовый класс
    from app.core.errors import AppError

    with pytest.raises((AppError, QueryExecutionError)):
        run_sync(sync_env["task"], pool, db_path=sync_env["db_path"], dry_run=False)

    runs = LIVE_LOG_STORE.list_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "error"
    _, entries = LIVE_LOG_STORE.get_entries(runs[0]["run_id"], after_seq=0)
    assert entries[-1]["level"] == "error"
    assert "аварийно завершен" in entries[-1]["message"]
