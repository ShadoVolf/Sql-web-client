"""Тесты моста «файл <-> БД» (Этап 18): журнал прогонов bridge_runs
с очисткой, живой лог с очисткой и прогон файл -> sqlite (движок моста
проверяется на sqlite-приемнике, MySQL-адаптер имеет тот же интерфейс
select/execute/begin/commit, что и sqlite)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import dbf
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.errors import AppError
from app.main import create_app
from app.services.file_bridge import (
    clear_bridge_runs,
    delete_bridge_run,
    get_bridge_run,
    list_bridge_runs,
    try_start_bridge_run,
)


def _seed_dbf(folder: Path) -> None:
    tbl = dbf.Table(
        str(folder / "people.dbf"),
        "ID N(8,0); NAME C(30); AMOUNT N(10,2); DT D",
        codepage="cp1251",
    )
    tbl.open(mode=dbf.READ_WRITE)
    tbl.append((1, "Иван", 100.5, date(2025, 2, 1)))
    tbl.append((2, "Ольга", 250.0, date(2025, 2, 2)))
    tbl.close()


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    service_db = tmp_path / "service.db"
    dbf_dir = tmp_path / "dbf_src"
    dbf_dir.mkdir()
    _seed_dbf(dbf_dir)
    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("STAGING_DIR", str(tmp_path / "staging"))
    monkeypatch.setenv("BRIDGE_DIR", str(tmp_path / "bridge"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("LOGS_ENABLED", "false")
    monkeypatch.setenv("AUTH_REQUIRED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


def _create_dbf_connection(client: TestClient, dbf_dir: Path) -> int:
    resp = client.post(
        "/api/connections",
        json={
            "name": "people",
            "kind": "dbf",
            "params": {"folder_path": str(dbf_dir), "encoding": "cp1251"},
            "read_only": True,
        },
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["id"]


def _create_sqlite_connection(client: TestClient, db_file: Path) -> int:
    import sqlite3

    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE target (id INTEGER, name TEXT, amount REAL, dt TEXT)")
    conn.commit()
    conn.close()
    resp = client.post(
        "/api/connections",
        json={
            "name": "sqlite_target",
            "kind": "sqlite",
            "params": {"file_path": str(db_file)},
            "read_only": False,
        },
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["id"]


# ---------- Журнал прогонов: старт/финиш/очистка ----------


def test_bridge_run_journal_lifecycle(tmp_path: Path) -> None:
    service_db = tmp_path / "service.db"
    monkey = pytest.MonkeyPatch()
    monkey.setenv("DATABASE_PATH", str(service_db))
    monkey.setenv("SCHEDULER_ENABLED", "false")
    monkey.setenv("LOGS_ENABLED", "false")
    get_settings.cache_clear()
    from app.db.init_db import init_db

    init_db()
    try:
        run_id = try_start_bridge_run(
            direction="file_to_db",
            mode="replace",
            file_connection_id=None,
            db_connection_id=None,
            file_table="people",
            db_table="transat",
            file_path="/tmp/people.dbf",
            user="alice",
        )
        runs = list_bridge_runs()
        assert len(runs) == 1
        assert runs[0]["id"] == run_id
        assert runs[0]["status"] == "running"
        assert runs[0]["direction"] == "file_to_db"
        assert runs[0]["user"] == "alice"

        from app.services.file_bridge import finish_bridge_run

        finish_bridge_run(
            run_id,
            status="ok",
            message="готово",
            stats={"inserted": 2, "failed": 0},
            output_path=None,
        )
        one = get_bridge_run(run_id)
        assert one["status"] == "ok"
        assert one["stats"]["inserted"] == 2
        assert one["finished_at"] is not None
    finally:
        monkey.undo()
        get_settings.cache_clear()


def test_clear_bridge_runs_keeps_running(client: TestClient, tmp_path: Path) -> None:
    service_db = Path(get_settings().database_path)
    monkey = pytest.MonkeyPatch()
    monkey.setenv("DATABASE_PATH", str(service_db))
    monkey.setenv("SCHEDULER_ENABLED", "false")
    monkey.setenv("LOGS_ENABLED", "false")
    get_settings.cache_clear()
    try:
        # завершенный прогон + выполняющийся
        done_id = try_start_bridge_run(
            direction="db_to_file",
            mode="replace",
            file_connection_id=None,
            db_connection_id=None,
            file_table="t",
            db_table="t",
            file_path=None,
            user="bob",
        )
        from app.services.file_bridge import finish_bridge_run

        finish_bridge_run(done_id, status="ok", message="ok")
        running_id = try_start_bridge_run(
            direction="file_to_db",
            mode="append",
            file_connection_id=None,
            db_connection_id=None,
            file_table="t",
            db_table="t",
            file_path=None,
            user="bob",
        )
        result = clear_bridge_runs()
        assert result["runs"] == 1  # удален только завершенный
        assert result["kept_running"] == 1
        assert get_bridge_run(running_id)["status"] == "running"

        # удаление одного: выполняющийся нельзя, завершенный - можно
        with pytest.raises(AppError):
            delete_bridge_run(running_id)
        assert delete_bridge_run(done_id) is False  # уже удален очисткой
        from app.services.file_bridge import finish_bridge_run as fin

        fin(running_id, status="stopped", message="остановлен")
        assert delete_bridge_run(running_id) is True
        assert list_bridge_runs() == []
    finally:
        monkey.undo()
        get_settings.cache_clear()


# ---------- REST API: журнал и живой лог ----------


def test_bridge_runs_api_and_clear(client: TestClient, tmp_path: Path) -> None:
    service_db = Path(get_settings().database_path)
    monkey = pytest.MonkeyPatch()
    monkey.setenv("DATABASE_PATH", str(service_db))
    monkey.setenv("SCHEDULER_ENABLED", "false")
    monkey.setenv("LOGS_ENABLED", "false")
    get_settings.cache_clear()
    try:
        run_id = try_start_bridge_run(
            direction="file_to_db",
            mode="replace",
            file_connection_id=None,
            db_connection_id=None,
            file_table="f",
            db_table="t",
            file_path=None,
            user="carol",
        )
        resp = client.get("/api/file-bridge/runs")
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert len(items) == 1 and items[0]["id"] == run_id

        resp = client.get(f"/api/file-bridge/runs/{run_id}")
        assert resp.status_code == 200
        assert resp.json()["status"] == "running"

        # Прогон «выполняется» - очистка журнала его сохраняет
        resp = client.delete("/api/file-bridge/runs")
        assert resp.status_code == 200
        assert resp.json()["kept_running"] == 1

        from app.services.file_bridge import finish_bridge_run

        finish_bridge_run(run_id, status="ok", message="готово")
        resp = client.delete("/api/file-bridge/runs")
        assert resp.status_code == 200
        assert resp.json()["runs"] == 1

        assert client.get("/api/file-bridge/runs").json()["items"] == []

        # Удаление несуществующего прогона - 404
        resp = client.delete("/api/file-bridge/runs/999")
        assert resp.status_code == 404
    finally:
        monkey.undo()
        get_settings.cache_clear()


def test_bridge_live_log_clear_endpoints(client: TestClient, tmp_path: Path) -> None:
    from app.services.file_bridge import bridge_log
    from app.services.sync_live_log import LIVE_LOG_STORE

    monkey = pytest.MonkeyPatch()
    monkey.setenv("SCHEDULER_ENABLED", "false")
    monkey.setenv("LOGS_ENABLED", "false")
    get_settings.cache_clear()
    try:
        run_id = 101
        bridge_log(run_id, "строка 1", phase="start", status="running")
        bridge_log(run_id, "строка 2", level="warning", phase="writing")
        bridge_log(run_id, "прогон завершен", phase="finish", status="ok")

        resp = client.get("/api/file-bridge/live-logs")
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert len(items) == 1 and items[0]["run_id"] == run_id

        resp = client.get(f"/api/file-bridge/live-logs/{run_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["items"]) == 3
        assert data["summary"]["status"] == "ok"

        # Инкрементальная догрузка: after_seq
        resp = client.get(f"/api/file-bridge/live-logs/{run_id}?after_seq=2")
        assert [e["seq"] for e in resp.json()["items"]] == [3]

        # Очистка одного живого лога
        resp = client.delete(f"/api/file-bridge/live-logs/{run_id}")
        assert resp.status_code == 200 and resp.json()["deleted"] is True
        assert client.get("/api/file-bridge/live-logs").json()["items"] == []

        # 404 после очистки
        resp = client.get(f"/api/file-bridge/live-logs/{run_id}")
        assert resp.status_code == 404
    finally:
        LIVE_LOG_STORE.clear_run(102)
        monkey.undo()
        get_settings.cache_clear()


# ---------- Полный прогон file_to_db: dbf -> sqlite (движок моста) ----------


def test_file_to_db_run_creates_table_and_rows(client: TestClient, tmp_path: Path) -> None:
    import app.services.file_bridge as fb
    from app.services.file_bridge import run_file_to_db
    from app.services.pool import ConnectionPoolManager

    # Движок моста не зависит от СУБД приемника (интерфейс адаптеров общий):
    # проверяем полный прогон на sqlite-приемнике
    fb.BRIDGE_DB_TARGETS = ("mysql", "sqlite")

    dbf_dir = tmp_path / "dbf_src"
    target_db = tmp_path / "target.db"
    file_conn_id = _create_dbf_connection(client, dbf_dir)
    db_conn_id = _create_sqlite_connection(client, target_db)

    run_id = try_start_bridge_run(
        direction="file_to_db",
        mode="replace",
        file_connection_id=file_conn_id,
        db_connection_id=db_conn_id,
        file_table="people",
        db_table="bridge_people",
        file_path=None,
        user="dave",
    )
    result = run_file_to_db(
        run_id=run_id,
        pool_manager=ConnectionPoolManager(),
        file_connection_id=file_conn_id,
        file_table="people",
        db_connection_id=db_conn_id,
        db_table="bridge_people",
        mode="replace",
        create_table=True,
        user="dave",
    )
    assert result["status"] == "ok", result
    assert result["stats"]["inserted"] == 2
    assert result["stats"]["table_created"] is True

    # Данные в приемнике (таблица создана по колонкам DBF)
    import sqlite3

    conn = sqlite3.connect(target_db)
    rows = conn.execute("SELECT ID, NAME, AMOUNT, DT FROM bridge_people ORDER BY ID").fetchall()
    conn.close()
    assert rows == [(1, "Иван", 100.5, "2025-02-01"), (2, "Ольга", 250.0, "2025-02-02")]

    # Журнал прогона завершен со статистикой
    run = get_bridge_run(run_id)
    assert run["status"] == "ok"
    assert run["stats"]["inserted"] == 2

    # Режим append: строки дописываются, replace: очищаются
    run_id2 = try_start_bridge_run(
        direction="file_to_db",
        mode="append",
        file_connection_id=file_conn_id,
        db_connection_id=db_conn_id,
        file_table="people",
        db_table="bridge_people",
        file_path=None,
        user="dave",
    )
    result2 = run_file_to_db(
        run_id=run_id2,
        pool_manager=ConnectionPoolManager(),
        file_connection_id=file_conn_id,
        file_table="people",
        db_connection_id=db_conn_id,
        db_table="bridge_people",
        mode="append",
        create_table=True,
        user="dave",
    )
    assert result2["stats"]["inserted"] == 2
    conn = sqlite3.connect(target_db)
    assert conn.execute("SELECT COUNT(*) FROM bridge_people").fetchone()[0] == 4
    conn.close()
    clear_bridge_runs()


def test_file_to_db_rejects_non_mysql_target(client: TestClient, tmp_path: Path) -> None:
    from app.services.file_bridge import finish_bridge_run, run_file_to_db
    from app.services.pool import ConnectionPoolManager

    dbf_dir = tmp_path / "dbf_src"
    dbf_conn = _create_dbf_connection(client, dbf_dir)
    # dbf как «приемник» - недопустимый вид для БД-стороны
    run_id = try_start_bridge_run(
        direction="file_to_db",
        mode="replace",
        file_connection_id=dbf_conn,
        db_connection_id=dbf_conn,
        file_table="people",
        db_table="x",
        file_path=None,
        user="eve",
    )
    with pytest.raises(AppError):
        run_file_to_db(
            run_id=run_id,
            pool_manager=ConnectionPoolManager(),
            file_connection_id=dbf_conn,
            file_table="people",
            db_connection_id=dbf_conn,
            db_table="x",
            user="eve",
        )
    # Прогон помечен ошибкой в журнале
    assert get_bridge_run(run_id)["status"] == "error"
    finish_bridge_run(run_id, status="error", message="cleanup")
    clear_bridge_runs()


# ---------- REST-запуск: статус 202 и фоновый поток завершается ----------


def test_file_to_db_api_background(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    import sqlite3
    import time

    import app.services.file_bridge as fb

    monkeypatch.setattr(fb, "BRIDGE_DB_TARGETS", ("mysql", "sqlite"))

    dbf_dir = tmp_path / "dbf_src"
    target_db = tmp_path / "target2.db"
    file_conn_id = _create_dbf_connection(client, dbf_dir)
    db_conn_id = _create_sqlite_connection(client, target_db)

    resp = client.post(
        "/api/file-bridge/file-to-db",
        json={
            "file_connection_id": file_conn_id,
            "file_table": "people",
            "db_connection_id": db_conn_id,
            "db_table": "api_people",
            "mode": "replace",
            "create_table": True,
        },
    )
    assert resp.status_code == 202, resp.text
    run_id = resp.json()["run_id"]

    # Ждем завершения фонового прогона (как настоящий клиент: опрос журнала)
    deadline = time.time() + 15
    status = "running"
    while time.time() < deadline:
        data = client.get(f"/api/file-bridge/runs/{run_id}").json()
        status = data["status"]
        if status != "running":
            break
        time.sleep(0.1)
    assert status == "ok", data

    conn = sqlite3.connect(target_db)
    rows = conn.execute("SELECT COUNT(*) FROM api_people").fetchall()
    conn.close()
    assert rows[0][0] == 2

    # Живой лог прогона доступен REST-запросом
    live = client.get(f"/api/file-bridge/live-logs/{run_id}").json()
    assert live["summary"]["status"] == "ok"
    assert any("запущен" in e["message"] for e in live["items"])
