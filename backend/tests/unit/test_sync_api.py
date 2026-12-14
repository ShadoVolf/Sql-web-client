"""Тесты REST API синхронизаций: задачи, сравнение, прогоны, детали (P6.1, P6.2, P6.12, P6.13)."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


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


SRC_DDL = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    score REAL,
    created_at TEXT
);
INSERT INTO users (id, name, active, score, created_at) VALUES
    (1, 'Анна', 1, 10.5, '2025-01-01T10:00:00'),
    (2, 'Борис', 0, 20.0, '2025-02-01 11:30:00');
"""

DST_DDL = """
CREATE TABLE clients (
    id INTEGER PRIMARY KEY,
    title TEXT,
    active INTEGER,
    score REAL,
    created_at TEXT
);
INSERT INTO clients (id, title) VALUES (2, 'Старое имя'), (99, 'Лишний');
"""


def _create_sqlite_pair(client: TestClient, tmp_path: Path) -> tuple[dict, dict]:
    src_db = tmp_path / "api_src.db"
    src = sqlite3.connect(src_db)
    src.executescript(SRC_DDL)
    src.commit()
    src.close()
    dst_db = tmp_path / "api_dst.db"
    dst = sqlite3.connect(dst_db)
    dst.executescript(DST_DDL)
    dst.commit()
    dst.close()

    def _register(name: str, path: Path) -> dict:
        resp = client.post(
            "/api/connections",
            json={"name": name, "kind": "sqlite", "params": {"file_path": str(path)}},
        )
        assert resp.status_code == 201, resp.text
        return resp.json()

    return _register("api-src", src_db), _register("api-dst", dst_db)


def _task_body(src: dict, dst: dict, **overrides) -> dict:
    body = {
        "name": "api-sync",
        "source": {"connection_id": src["id"], "database": None, "table": "users"},
        "target": {"connection_id": dst["id"], "database": None, "table": "clients"},
        "mode": "upsert",
        "key_columns": ["id"],
        "column_map": {
            "id": "id",
            "name": "title",
            "active": "active",
            "score": "score",
            "created_at": "created_at",
        },
        "auto_add_columns": True,
        "options": {"batch_size": 100},
        "enabled": True,
    }
    body.update(overrides)
    return body


def _wait_run_finished(client: TestClient, run_id: int, timeout_s: float = 30.0) -> dict:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        resp = client.get(f"/api/sync/runs/{run_id}")
        assert resp.status_code == 200, resp.text
        run = resp.json()
        if run["status"] != "running":
            return run
        time.sleep(0.1)
    raise AssertionError(f"Прогон {run_id} не завершился за {timeout_s} с")


# ---------- Задачи (P6.1) ----------


def test_task_crud_lifecycle(client: TestClient, tmp_path: Path) -> None:
    src, dst = _create_sqlite_pair(client, tmp_path)
    resp = client.post("/api/sync/tasks", json=_task_body(src, dst))
    assert resp.status_code == 201, resp.text
    task = resp.json()
    assert task["mode"] == "upsert"
    assert task["source_name"] == "api-src"
    assert task["target_name"] == "api-dst"
    assert task["options"]["batch_size"] == 100
    assert task["running"] is False

    assert client.get("/api/sync/tasks").json()[0]["id"] == task["id"]
    assert client.get(f"/api/sync/tasks/{task['id']}").json()["name"] == "api-sync"

    patched = client.patch(
        f"/api/sync/tasks/{task['id']}", json={"name": "renamed", "mode": "insert_missing"}
    )
    assert patched.status_code == 200
    assert patched.json()["mode"] == "insert_missing"

    deleted = client.delete(f"/api/sync/tasks/{task['id']}")
    assert deleted.status_code == 204
    assert client.get(f"/api/sync/tasks/{task['id']}").status_code == 404


def test_task_validation_errors(client: TestClient, tmp_path: Path) -> None:
    src, dst = _create_sqlite_pair(client, tmp_path)
    # режим с ключами без ключей
    resp = client.post("/api/sync/tasks", json=_task_body(src, dst, key_columns=[]))
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "sync_keys_required"

    # дубликат имени
    client.post("/api/sync/tasks", json=_task_body(src, dst))
    resp = client.post("/api/sync/tasks", json=_task_body(src, dst))
    assert resp.status_code == 409

    # неизвестное подключение
    resp = client.post(
        "/api/sync/tasks",
        json=_task_body(src, dst, source={"connection_id": 999, "table": "users"}),
    )
    assert resp.status_code == 404


# ---------- Сравнение структур (P6.2) ----------


def test_compare_endpoint_reports_mapping(client: TestClient, tmp_path: Path) -> None:
    src, dst = _create_sqlite_pair(client, tmp_path)
    resp = client.post(
        "/api/sync/compare",
        json={
            "source": {"connection_id": src["id"], "database": None, "table": "users"},
            "target": {"connection_id": dst["id"], "database": None, "table": "clients"},
            "mode": "upsert",
            "key_columns": ["id"],
            "column_map": {"id": "id", "name": "title"},
            "auto_add_columns": False,
        },
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["can_sync"] is True
    assert report["mapping"]["name"] == "title"
    assert report["source"]["table"] == "users"
    assert report["target"]["primary_key"] == ["id"]
    # колонки вне карты попадают в отчет
    assert {item["target_column"] for item in report["missing_in_source"]} >= {"active", "score"}


def test_compare_endpoint_unknown_table(client: TestClient, tmp_path: Path) -> None:
    src, dst = _create_sqlite_pair(client, tmp_path)
    resp = client.post(
        "/api/sync/compare",
        json={
            "source": {"connection_id": src["id"], "database": None, "table": "ghost"},
            "target": {"connection_id": dst["id"], "database": None, "table": "clients"},
            "mode": "upsert",
            "key_columns": ["id"],
        },
    )
    assert resp.status_code == 404


# ---------- Прогоны (P6.4-P6.7, P6.13) ----------


def test_run_endpoint_executes_sync(client: TestClient, tmp_path: Path) -> None:
    src, dst = _create_sqlite_pair(client, tmp_path)
    task = client.post("/api/sync/tasks", json=_task_body(src, dst)).json()

    resp = client.post(f"/api/sync/tasks/{task['id']}/run")
    assert resp.status_code == 202, resp.text
    started = resp.json()
    assert started["run_id"] > 0
    assert started["dry_run"] is False

    run = _wait_run_finished(client, started["run_id"])
    assert run["status"] == "ok", run
    assert run["stats"]["inserted"] == 1
    assert run["stats"]["updated"] == 1

    # данные реально перенесены
    import sqlite3 as sq

    check = sq.connect(tmp_path / "api_dst.db")
    try:
        rows = check.execute("SELECT id, title FROM clients ORDER BY id").fetchall()
    finally:
        check.close()
    assert rows == [(1, "Анна"), (2, "Борис"), (99, "Лишний")]


def test_dry_run_endpoint_reports_plan(client: TestClient, tmp_path: Path) -> None:
    src, dst = _create_sqlite_pair(client, tmp_path)
    task = client.post("/api/sync/tasks", json=_task_body(src, dst)).json()

    resp = client.post(f"/api/sync/tasks/{task['id']}/dry-run")
    assert resp.status_code == 202, resp.text
    assert resp.json()["dry_run"] is True

    run = _wait_run_finished(client, resp.json()["run_id"])
    assert run["status"] == "dry_run"
    assert run["dry_run"] is True
    assert run["stats"]["to_insert"] == 1
    assert run["stats"]["to_update"] == 1

    # приемник не изменился
    import sqlite3 as sq

    check = sq.connect(tmp_path / "api_dst.db")
    try:
        titles = check.execute("SELECT title FROM clients ORDER BY id").fetchall()
    finally:
        check.close()
    assert titles == [("Старое имя",), ("Лишний",)]


def test_run_conflict_when_already_running(client: TestClient, tmp_path: Path) -> None:
    from app.services.sync_runs import finish_sync_run, try_start_sync_run

    src, dst = _create_sqlite_pair(client, tmp_path)
    task = client.post("/api/sync/tasks", json=_task_body(src, dst)).json()
    run_id = try_start_sync_run(task["id"], mode=task["mode"])
    assert run_id is not None
    try:
        resp = client.post(f"/api/sync/tasks/{task['id']}/run")
        assert resp.status_code == 409
        assert resp.json()["error"]["code"] == "sync_task_already_running"
    finally:
        finish_sync_run(run_id, status="ok", message="закрыт тестом")


def test_run_unknown_task(client: TestClient) -> None:
    assert client.post("/api/sync/tasks/99999/run").status_code == 404


def test_crashed_background_run_marked_error(client: TestClient, tmp_path: Path) -> None:
    """Фоновый прогон, упавший вне run_sync, не остается навсегда running.

    Раньше исключение фоновой задачи молча проглатывалось: прогон висел в
    статусе running и блокировал задачу (409 «уже выполняется») до перезапуска
    сервера.
    """
    import app.api.sync as sync_api

    src, dst = _create_sqlite_pair(client, tmp_path)
    task = client.post("/api/sync/tasks", json=_task_body(src, dst)).json()

    def _boom(*args, **kwargs):
        raise RuntimeError("внезапный сбой потока")

    original = sync_api.run_sync
    sync_api.run_sync = _boom
    try:
        resp = client.post(f"/api/sync/tasks/{task['id']}/run")
        assert resp.status_code == 202, resp.text
        run_id = resp.json()["run_id"]
        run = _wait_run_finished(client, run_id)
    finally:
        sync_api.run_sync = original

    assert run["status"] == "error"
    assert "внезапный сбой потока" in (run["message"] or "")

    # задача не заблокирована: новый запуск возможен
    resp = client.post(f"/api/sync/tasks/{task['id']}/run")
    assert resp.status_code == 202, resp.text
    _wait_run_finished(client, resp.json()["run_id"])


# ---------- Журнал прогонов и детали (P6.10, P6.12) ----------


def test_runs_and_details_endpoints(client: TestClient, tmp_path: Path) -> None:
    src, dst = _create_sqlite_pair(client, tmp_path)
    task = client.post("/api/sync/tasks", json=_task_body(src, dst)).json()
    run_id = client.post(f"/api/sync/tasks/{task['id']}/run").json()["run_id"]
    _wait_run_finished(client, run_id)

    # журнал по всем задачам и по одной задаче
    all_runs = client.get("/api/sync/runs").json()
    assert [item["id"] for item in all_runs] == [run_id]
    task_runs = client.get(f"/api/sync/tasks/{task['id']}/runs").json()
    assert [item["id"] for item in task_runs] == [run_id]
    assert task_runs[0]["task_name"] == "api-sync"

    # детальный журнал по строкам с фильтрами
    details = client.get(f"/api/sync/runs/{run_id}/details").json()
    assert details["total"] == 2  # вставка + обновление
    actions = {item["action"] for item in details["items"]}
    assert actions == {"insert", "update"}

    only_updates = client.get(
        f"/api/sync/runs/{run_id}/details", params={"action": "update"}
    ).json()
    assert len(only_updates["items"]) == 1
    assert only_updates["counts"] == {"update": 1}

    # постраничная выдача
    paged = client.get(f"/api/sync/runs/{run_id}/details", params={"limit": 1, "offset": 1}).json()
    assert len(paged["items"]) == 1
    assert paged["total"] == 2

    assert client.get("/api/sync/runs/99999").status_code == 404
    assert client.get("/api/sync/runs/99999/details").status_code == 404


# ---------- Синхронизация баз целиком: выбор таблиц (задача 21) ----------


def test_database_plan_and_apply_with_table_selection(
    client: TestClient, tmp_path: Path
) -> None:
    src, dst = _create_sqlite_pair(client, tmp_path)

    # режим selected: план содержит только выбранную таблицу
    resp = client.post(
        "/api/sync/database/plan",
        json={
            "source": {"connection_id": src["id"], "database": None},
            "target": {"connection_id": dst["id"], "database": None},
            "mode": "upsert",
            "table_selection": {"mode": "selected", "tables": ["users"]},
        },
    )
    assert resp.status_code == 200, resp.text
    plan = resp.json()
    assert [item["table"] for item in plan["tables"]] == ["users"]
    assert plan["table_selection"] == {"mode": "selected", "tables": ["users"]}
    assert plan["excluded_tables"] == []

    # режим selected без списка отклоняется с понятной ошибкой
    resp = client.post(
        "/api/sync/database/plan",
        json={
            "source": {"connection_id": src["id"], "database": None},
            "target": {"connection_id": dst["id"], "database": None},
            "table_selection": {"mode": "selected", "tables": []},
        },
    )
    assert resp.status_code == 422  # валидация pydantic-модели

    # применение только выбранной таблицы
    resp = client.post(
        "/api/sync/database/apply",
        json={
            "source": {"connection_id": src["id"], "database": None},
            "target": {"connection_id": dst["id"], "database": None},
            "mode": "upsert",
            "table_selection": {"mode": "selected", "tables": ["users"]},
            "create_tasks": True,
            "run": True,
        },
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert [item["table"] for item in report["tasks_created"]] == ["users"]
    assert [item["table"] for item in report["runs"]] == ["users"]
    assert report["table_selection"] == {"mode": "selected", "tables": ["users"]}

    # неизвестный режим выбора отклоняется валидацией модели (Literal)
    resp = client.post(
        "/api/sync/database/plan",
        json={
            "source": {"connection_id": src["id"], "database": None},
            "target": {"connection_id": dst["id"], "database": None},
            "table_selection": {"mode": "only_good", "tables": []},
        },
    )
    assert resp.status_code == 422
