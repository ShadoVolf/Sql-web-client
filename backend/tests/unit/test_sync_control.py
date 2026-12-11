"""Тесты остановки синхронизации и опции «остановка при ошибке» (Этап 12).

Остановка: реестр активных прогонов (sync_control), корректное завершение
прогона со статусом stopped, REST-эндпоинты остановки и списка активных.
«Остановка при ошибке»: опция задачи stop_on_error и параметр запуска
прерывают прогон на первой ошибке строки.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.db.init_db import apply_schema
from app.services.connections import create_connection
from app.services.pool import ConnectionPoolManager
from app.services.sync_control import SYNC_RUN_REGISTRY
from app.services.sync_engine import run_sync
from app.services.sync_runs import get_sync_run, list_sync_runs
from app.services.sync_tasks import SyncTaskRecord, create_sync_task, update_sync_task

SRC_DDL = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
INSERT INTO users (id, name) VALUES (1, 'Анна'), (2, 'Борис'), (3, 'Вера'), (4, 'Глеб');
"""

# Приемник: та же таблица, пустая (upsert по ключу id)
DST_DDL = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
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
    dst.executescript(DST_DDL)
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
    }


def _make_task(env: dict, *, stop_on_error: bool = False) -> SyncTaskRecord:
    return create_sync_task(
        name="stop-test",
        source={"connection_id": env["src"].id, "database": None, "table": "users"},
        target={"connection_id": env["dst"].id, "database": None, "table": "users"},
        mode="upsert",
        key_columns=["id"],
        options={"batch_size": 1, "stop_on_error": stop_on_error},
        db_path=env["db"],
    )


# ---------- Реестр активных прогонов ----------


def test_registry_register_and_stop() -> None:
    event = SYNC_RUN_REGISTRY.register(
        run_id=1, sync_task_id=0, task_name="t", dry_run=False, user="tester"
    )
    assert not event.is_set()
    summary = SYNC_RUN_REGISTRY.request_stop(1)
    assert summary is not None
    assert summary["stop_requested"] is True
    assert event.is_set()
    assert SYNC_RUN_REGISTRY.request_stop(999) is None
    SYNC_RUN_REGISTRY.unregister(1)
    assert SYNC_RUN_REGISTRY.request_stop(1) is None


def test_registry_get_missing_raises() -> None:
    from app.core.errors import AppError

    with pytest.raises(AppError) as exc_info:
        SYNC_RUN_REGISTRY.get(424242)
    assert exc_info.value.code == "sync_run_not_running"


# ---------- Остановка прогона в процессе ----------


def test_run_sync_stop_between_rows(env: dict) -> None:
    """Остановка между строками: прогон завершается статусом stopped."""
    task = _make_task(env)
    stop_event = threading.Event()
    stop_event.set()  # сигнал уже подан: движок должен остановиться сразу

    stats = run_sync(
        task,
        env["pool"],
        db_path=env["db"],
        stop_event=stop_event,
        user="tester",
    )
    assert stats["status"] == "stopped"
    run = get_sync_run(stats["run_id"], db_path=env["db"])
    assert run["status"] == "stopped"
    assert "остановлен" in (run["message"] or "").lower()
    # прогон снят с учета: кнопка «Остановить» больше его не находит
    with pytest.raises(Exception):
        SYNC_RUN_REGISTRY.get(stats["run_id"])


def test_run_sync_normal_run_unregisters(env: dict) -> None:
    task = _make_task(env)
    stats = run_sync(task, env["pool"], db_path=env["db"], user="tester")
    assert stats["status"] == "ok"
    runs = list_sync_runs(db_path=env["db"])
    assert runs[0]["status"] == "ok"


# ---------- «Остановка при ошибке» ----------


def test_run_sync_stop_on_error_option(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """Опция задачи stop_on_error прерывает прогон на первой ошибке строки."""
    task = _make_task(env, stop_on_error=True)
    from app.services import sync_engine

    def _failing_apply(ctx, dst, ops):  # noqa: ANN001
        for op in ops:
            ctx.stats.failed += 1
            ctx.detail(level="error", row_key=op.key, action=op.action, message="boom")
            ctx.check_error_stop()

    monkeypatch.setattr(sync_engine, "_apply_ops", _failing_apply)

    stats = run_sync(task, env["pool"], db_path=env["db"], user="tester")
    assert stats["status"] == "error"
    assert stats["stop_on_error"] is True
    assert stats["processed"] >= 1
    # Ошибка остановила прогон раньше конца источника
    assert stats["processed"] < 4
    run = get_sync_run(stats["run_id"], db_path=env["db"])
    assert run["status"] == "error"


def test_run_sync_without_stop_on_error_continues(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Без опции прогон продолжает работу после ошибок строк (P6.10)."""
    task = _make_task(env, stop_on_error=False)
    from app.services import sync_engine

    def _failing_apply(ctx, dst, ops):  # noqa: ANN001
        for op in ops:
            ctx.stats.failed += 1
            ctx.detail(level="error", row_key=op.key, action=op.action, message="boom")

    monkeypatch.setattr(sync_engine, "_apply_ops", _failing_apply)

    stats = run_sync(task, env["pool"], db_path=env["db"], user="tester")
    assert stats["status"] == "error"
    assert stats["failed"] == 4
    assert stats["processed"] == 4
