"""Тесты журнала запусков заданий job_runs и его REST API (P5.4)."""

import asyncio
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app
from app.services.job_runner import (
    finish_job_run,
    get_job_run,
    list_job_runs,
    run_job_once,
    try_start_job_run,
)
from app.services.pool import ConnectionPoolManager


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    service_db = tmp_path / "service.db"
    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


@pytest.fixture()
def running_env(tmp_path: Path):
    """Служебная БД + целевая SQLite + задание, выполняемое напрямую."""
    from app.db.init_db import apply_schema
    from app.services.connections import create_connection
    from app.services.jobs import create_job

    db_path = tmp_path / "service.db"
    conn = sqlite3.connect(db_path)
    try:
        apply_schema(conn)
        conn.commit()
    finally:
        conn.close()

    target = tmp_path / "target.db"
    tc = sqlite3.connect(target)
    tc.executescript("CREATE TABLE logs (id INTEGER PRIMARY KEY, msg TEXT);")
    tc.commit()
    tc.close()

    stored = create_connection("runs-sqlite", "sqlite", {"file_path": str(target)}, db_path=db_path)
    job = create_job(
        name="insert-log",
        type="query",
        connection_id=stored.id,
        payload={"sql": "INSERT INTO logs (msg) VALUES ('job')"},
        schedule_type="interval",
        schedule_value="3600",
        db_path=db_path,
    )
    return {
        "db": db_path,
        "conn_id": stored.id,
        "job": job,
        "pool": ConnectionPoolManager(),
    }


def test_run_job_once_records_full_journal(running_env) -> None:
    async def scenario() -> dict:
        return await run_job_once(
            job_id=running_env["job"].id,
            pool_manager=running_env["pool"],
            db_path=running_env["db"],
        )

    result = asyncio.run(scenario())
    assert result["status"] == "ok"

    runs = list_job_runs(job_id=running_env["job"].id, db_path=running_env["db"])
    assert len(runs) == 1
    run = runs[0]
    assert run["job_name"] == "insert-log"
    assert run["status"] == "ok"
    assert run["started_at"] is not None
    assert run["finished_at"] is not None
    assert run["duration_ms"] is not None and run["duration_ms"] >= 0
    assert run["stats"]["kind"] == "query"
    assert run["stats"]["row_count"] == 1
    assert run["stats"]["manual"] is False

    single = get_job_run(result["run_id"], db_path=running_env["db"])
    assert single["id"] == result["run_id"]


def test_running_record_has_no_finish(running_env) -> None:
    run_id = try_start_job_run(running_env["job"].id, running_env["db"])
    assert run_id is not None
    run = get_job_run(run_id, db_path=running_env["db"])
    assert run["status"] == "running"
    assert run["finished_at"] is None
    assert run["duration_ms"] is None
    finish_job_run(run_id, status="ok", message="закрыт тестом", db_path=running_env["db"])


def test_api_job_runs_endpoints(client: TestClient, running_env) -> None:
    # Переносим подготовленное окружение в API-приложение невозможно напрямую:
    # API читает ту же БД через DATABASE_PATH, поэтому запускаем задание
    # с тем же пулом, а затем дергаем эндпоинты.
    async def scenario() -> dict:
        return await run_job_once(
            job_id=running_env["job"].id,
            pool_manager=running_env["pool"],
            db_path=running_env["db"],
        )

    asyncio.run(scenario())

    # Журнал одного задания
    resp = client.get(f"/api/jobs/{running_env['job'].id}/runs")
    assert resp.status_code == 200, resp.text
    runs = resp.json()
    assert len(runs) == 1
    assert runs[0]["job_name"] == "insert-log"
    assert runs[0]["status"] == "ok"
    assert runs[0]["stats"]["row_count"] == 1
    assert runs[0]["duration_ms"] is not None

    # Общий журнал с фильтром
    resp = client.get("/api/jobs/runs", params={"job_id": running_env["job"].id})
    assert resp.status_code == 200
    assert len(resp.json()) == 1

    # Общий журнал без фильтра
    resp = client.get("/api/jobs/runs")
    assert resp.status_code == 200
    assert len(resp.json()) == 1

    # Пустой журнал несуществующего задания -> 404
    resp = client.get("/api/jobs/99999/runs")
    assert resp.status_code == 404


def test_api_job_runs_error_status(client: TestClient, running_env) -> None:
    from app.services.jobs import update_job

    update_job(
        running_env["job"].id,
        payload={"sql": "INSERT INTO no_such_table VALUES (1)"},
        db_path=running_env["db"],
    )

    async def scenario() -> dict:
        return await run_job_once(
            job_id=running_env["job"].id,
            pool_manager=running_env["pool"],
            db_path=running_env["db"],
        )

    result = asyncio.run(scenario())
    assert result["status"] == "error"

    resp = client.get(f"/api/jobs/{running_env['job'].id}/runs")
    assert resp.status_code == 200
    runs = resp.json()
    assert runs[0]["status"] == "error"
    assert runs[0]["message"]
    assert runs[0]["stats"]["manual"] is False


# ---------- Журналы запусков: operation_log и error_log (P5.10) ----------


def test_run_writes_operation_and_error_logs(running_env) -> None:
    from app.services.audit import list_error_log, list_operation_log
    from app.services.jobs import update_job

    # Успешный запуск: факт запуска фиксируется в operation_log
    async def ok_scenario() -> dict:
        return await run_job_once(
            job_id=running_env["job"].id,
            pool_manager=running_env["pool"],
            db_path=running_env["db"],
        )

    asyncio.run(ok_scenario())
    ops = list_operation_log(action="job_run", db_path=running_env["db"])
    assert ops
    entry = ops[0]
    assert entry["action"] == "job_run"
    assert entry["user"] == "scheduler"
    assert entry["object"] == "insert-log"
    assert entry["status"] == "ok"

    # Ошибочный запуск: ошибка пишется в error_log
    update_job(
        running_env["job"].id,
        payload={"sql": "INSERT INTO no_such_table VALUES (1)"},
        db_path=running_env["db"],
    )

    async def err_scenario() -> dict:
        return await run_job_once(
            job_id=running_env["job"].id,
            pool_manager=running_env["pool"],
            db_path=running_env["db"],
        )

    result = asyncio.run(err_scenario())
    assert result["status"] == "error"
    errors = list_error_log(db_path=running_env["db"])
    assert any(err["source"] == "jobs.run" for err in errors), "ошибка задания - в error_log"
