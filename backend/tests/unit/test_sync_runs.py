"""Тесты журнала прогонов sync_runs и sync_details (P6.10)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.init_db import apply_schema
from app.services.sync_runs import (
    add_sync_details,
    count_sync_details,
    fail_stale_sync_runs,
    fail_sync_run_if_running,
    finish_sync_run,
    get_sync_run,
    is_task_running,
    list_sync_details,
    list_sync_runs,
    try_start_sync_run,
)
from app.services.sync_tasks import create_sync_task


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

    from app.services.connections import create_connection

    src = create_connection(
        "src", "sqlite", {"file_path": str(tmp_path / "src.db")}, db_path=db_path
    )
    dst = create_connection(
        "dst", "sqlite", {"file_path": str(tmp_path / "dst.db")}, db_path=db_path
    )
    task = create_sync_task(
        name="runs-task",
        source={"connection_id": src.id, "database": None, "table": "s"},
        target={"connection_id": dst.id, "database": None, "table": "t"},
        mode="upsert",
        key_columns=["id"],
        db_path=db_path,
    )
    return {"db": db_path, "task": task}


def test_try_start_sync_run_guard(env: dict) -> None:
    first = try_start_sync_run(env["task"].id, mode="upsert", db_path=env["db"])
    assert first is not None
    # параллельный прогон той же задачи отклоняется
    assert try_start_sync_run(env["task"].id, mode="upsert", db_path=env["db"]) is None
    finish_sync_run(first, status="ok", message="готово", stats={"inserted": 1}, db_path=env["db"])
    # после завершения можно запускать снова
    second = try_start_sync_run(env["task"].id, mode="upsert", db_path=env["db"])
    assert second is not None and second != first
    finish_sync_run(second, status="error", message="сбой", db_path=env["db"])


def test_is_task_running(env: dict) -> None:
    assert is_task_running(env["task"].id, db_path=env["db"]) is False
    run_id = try_start_sync_run(env["task"].id, mode="upsert", db_path=env["db"])
    assert is_task_running(env["task"].id, db_path=env["db"]) is True
    finish_sync_run(run_id, status="ok", db_path=env["db"])
    assert is_task_running(env["task"].id, db_path=env["db"]) is False


def test_list_and_get_runs(env: dict) -> None:
    run_id = try_start_sync_run(env["task"].id, mode="upsert", db_path=env["db"])
    finish_sync_run(
        run_id,
        status="dry_run",
        message="план",
        stats={"to_insert": 3, "dry_run": True},
        db_path=env["db"],
    )
    runs = list_sync_runs(db_path=env["db"])
    assert len(runs) == 1
    assert runs[0]["task_name"] == "runs-task"
    assert runs[0]["mode"] == "upsert"
    assert runs[0]["status"] == "dry_run"
    assert runs[0]["dry_run"] is True
    assert runs[0]["stats"]["to_insert"] == 3
    assert runs[0]["duration_ms"] is not None

    single = get_sync_run(run_id, db_path=env["db"])
    assert single["message"] == "план"

    with pytest.raises(AppError) as err:
        get_sync_run(99999, db_path=env["db"])
    assert err.value.code == "sync_run_not_found"


def test_details_bulk_and_filters(env: dict) -> None:
    run_id = try_start_sync_run(env["task"].id, mode="track_changes", db_path=env["db"])
    entries = [
        {"level": "info", "row_key": "[1]", "action": "insert", "message": "вставлена"},
        {
            "level": "warning",
            "row_key": "[9]",
            "action": "target_only",
            "message": "нет в источнике",
        },
        {"level": "error", "row_key": "[5]", "action": "insert", "message": "ошибка записи"},
    ]
    assert add_sync_details(run_id, entries, db_path=env["db"]) == 3

    all_items = list_sync_details(run_id, db_path=env["db"])
    assert [item["action"] for item in all_items] == ["insert", "target_only", "insert"]

    errors = list_sync_details(run_id, level="error", db_path=env["db"])
    assert len(errors) == 1
    assert errors[0]["row_key"] == "[5]"

    inserts = list_sync_details(run_id, action="insert", db_path=env["db"])
    assert len(inserts) == 2
    assert count_sync_details(run_id, db_path=env["db"]) == 3
    assert count_sync_details(run_id, level="error", db_path=env["db"]) == 1

    # постраничная выдача
    page = list_sync_details(run_id, limit=2, offset=1, db_path=env["db"])
    assert [item["row_key"] for item in page] == ["[9]", "[5]"]


def test_fail_stale_sync_runs(env: dict) -> None:
    stale = try_start_sync_run(env["task"].id, mode="upsert", db_path=env["db"])
    assert fail_stale_sync_runs(env["db"]) == 1
    run = get_sync_run(stale, db_path=env["db"])
    assert run["status"] == "error"
    assert "Прервано" in (run["message"] or "")


def test_fail_sync_run_if_running(env: dict) -> None:
    # страховка фонового прогона: помечает только записи в статусе running
    run_id = try_start_sync_run(env["task"].id, mode="upsert", db_path=env["db"])
    assert fail_sync_run_if_running(run_id, message="сбой потока", db_path=env["db"]) is True
    run = get_sync_run(run_id, db_path=env["db"])
    assert run["status"] == "error"
    assert run["message"] == "сбой потока"

    # завершенный прогон второй раз не перезаписывается
    assert fail_sync_run_if_running(run_id, message="позже", db_path=env["db"]) is False
    assert get_sync_run(run_id, db_path=env["db"])["message"] == "сбой потока"

    # после страховки задача снова запускается, не 409 «уже выполняется»
    assert is_task_running(env["task"].id, db_path=env["db"]) is False
    assert try_start_sync_run(env["task"].id, mode="upsert", db_path=env["db"]) is not None
