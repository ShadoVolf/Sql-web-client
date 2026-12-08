"""Тесты модели заданий, CRUD-сервиса и REST API планировщика (P5.1, P5.7)."""

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.errors import AppError
from app.main import create_app
from app.services.jobs import (
    create_job,
    delete_job,
    get_job,
    list_jobs,
    set_job_enabled,
    update_job,
    validate_job_payload,
)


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


def _create_sqlite_connection(client: TestClient, tmp_path: Path) -> int:
    target_db = tmp_path / "target.db"
    target_db.write_text("")  # sqlite создаст файл при подключении
    resp = client.post(
        "/api/connections",
        json={"name": "jobs-test", "kind": "sqlite", "params": {"file_path": str(target_db)}},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _make_job(
    client: TestClient,
    connection_id: int,
    name: str,
    payload: dict,
    schedule_type: str = "interval",
    schedule_value: str = "3600",
) -> dict:
    resp = client.post(
        "/api/jobs",
        json={
            "name": name,
            "type": "query",
            "connection_id": connection_id,
            "payload": payload,
            "schedule_type": schedule_type,
            "schedule_value": schedule_value,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


# ---------- Валидация payload ----------


def test_validate_payload_query_ok() -> None:
    payload = validate_job_payload("query", {"sql": "SELECT 1", "limit": 10, "timeout_ms": 5000})
    assert payload == {"sql": "SELECT 1", "limit": 10, "timeout_ms": 5000}


def test_validate_payload_query_requires_sql() -> None:
    with pytest.raises(Exception) as err:
        validate_job_payload("query", {"limit": 10})
    assert "payload.sql" in str(err.value)


def test_validate_payload_query_rejects_unknown_keys() -> None:
    with pytest.raises(Exception) as err:
        validate_job_payload("query", {"sql": "SELECT 1", "wrong_key": 1})
    assert "wrong_key" in str(err.value)


def test_validate_payload_query_rejects_bad_limit() -> None:
    with pytest.raises(AppError):
        validate_job_payload("query", {"sql": "SELECT 1", "limit": -5})


def test_validate_payload_script_ok() -> None:
    payload = validate_job_payload(
        "script", {"script": "INSERT INTO t VALUES (1);", "timeout_ms": 1000}
    )
    assert payload["script"].startswith("INSERT")
    assert payload["timeout_ms"] == 1000


def test_validate_payload_sync_ok() -> None:
    assert validate_job_payload("sync", {"sync_task_id": 3}) == {"sync_task_id": 3}


def test_validate_payload_sync_requires_positive_id() -> None:
    with pytest.raises(AppError):
        validate_job_payload("sync", {"sync_task_id": 0})


def test_validate_payload_unknown_type() -> None:
    with pytest.raises(AppError):
        validate_job_payload("wrong", {"sql": "SELECT 1"})


# ---------- Сервис CRUD ----------


def test_service_crud_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    from app.db.init_db import apply_schema
    from app.services.connections import create_connection

    db_path = tmp_path / "service.db"
    setup_conn = sqlite3.connect(db_path)
    try:
        apply_schema(setup_conn)
        setup_conn.commit()
    finally:
        setup_conn.close()

    stored = create_connection(
        "svc-sqlite", "sqlite", {"file_path": str(tmp_path / "target.db")}, db_path=db_path
    )

    job = create_job(
        name="nightly-cleanup",
        type="query",
        connection_id=stored.id,
        payload={"sql": "DELETE FROM logs WHERE ts < '2020-01-01'"},
        schedule_type="interval",
        schedule_value="3600",
        db_path=db_path,
    )
    assert job.id > 0
    assert job.enabled is True
    assert job.payload["sql"].startswith("DELETE FROM logs")
    assert job.connection_id == stored.id

    # Дубликат имени -> 409
    with pytest.raises(AppError):
        create_job(
            name="nightly-cleanup",
            type="query",
            connection_id=stored.id,
            payload={"sql": "SELECT 1"},
            schedule_type="interval",
            schedule_value="60",
            db_path=db_path,
        )

    # Обновление
    updated = update_job(
        job.id,
        payload={"sql": "SELECT 2"},
        enabled=False,
        db_path=db_path,
    )
    assert updated.payload == {"sql": "SELECT 2"}
    assert updated.enabled is False

    # Выключение/включение
    enabled = set_job_enabled(job.id, True, db_path=db_path)
    assert enabled.enabled is True

    # Список и удаление
    assert [item.id for item in list_jobs(db_path=db_path)] == [job.id]
    delete_job(job.id, db_path=db_path)
    with pytest.raises(AppError):
        get_job(job.id, db_path=db_path)


# ---------- REST API ----------


def test_api_job_crud(client: TestClient, tmp_path: Path) -> None:
    connection_id = _create_sqlite_connection(client, tmp_path)

    # Создание
    create_resp = client.post(
        "/api/jobs",
        json={
            "name": "insert-row",
            "type": "query",
            "connection_id": connection_id,
            "payload": {"sql": "INSERT INTO t VALUES (1)"},
            "schedule_type": "interval",
            "schedule_value": "60",
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    job = create_resp.json()
    assert job["name"] == "insert-row"
    assert job["enabled"] is True
    assert job["type"] == "query"
    assert job["connection_id"] == connection_id
    assert job["connection_name"] == "jobs-test"
    assert job["payload"]["sql"].startswith("INSERT")

    # Дубликат имени
    dup_resp = client.post(
        "/api/jobs",
        json={
            "name": "insert-row",
            "type": "query",
            "connection_id": connection_id,
            "payload": {"sql": "SELECT 1"},
            "schedule_type": "interval",
            "schedule_value": "60",
        },
    )
    assert dup_resp.status_code == 409

    # Список
    list_resp = client.get("/api/jobs")
    assert list_resp.status_code == 200
    assert [item["id"] for item in list_resp.json()] == [job["id"]]

    # Детали
    detail_resp = client.get(f"/api/jobs/{job['id']}")
    assert detail_resp.status_code == 200
    assert detail_resp.json()["name"] == "insert-row"

    # Нет такого задания
    assert client.get("/api/jobs/99999").status_code == 404

    # Частичное обновление
    patch_resp = client.patch(
        f"/api/jobs/{job['id']}",
        json={"enabled": False, "payload": {"sql": "SELECT 42", "limit": 5}},
    )
    assert patch_resp.status_code == 200
    patched = patch_resp.json()
    assert patched["enabled"] is False
    assert patched["payload"] == {"sql": "SELECT 42", "limit": 5}

    # Некорректный payload -> 400
    bad_patch = client.patch(
        f"/api/jobs/{job['id']}",
        json={"payload": {"sql": ""}},
    )
    assert bad_patch.status_code == 400

    # Сценарий
    script_resp = client.post(
        "/api/jobs",
        json={
            "name": "daily-script",
            "type": "script",
            "connection_id": connection_id,
            "payload": {"script": "CREATE TABLE t (id INT);\nINSERT INTO t VALUES (1);"},
            "schedule_type": "cron",
            "schedule_value": "0 3 * * *",
        },
    )
    assert script_resp.status_code == 201
    assert script_resp.json()["type"] == "script"

    # Задание sync без подключения допустимо (выполнение - Этап 6)
    sync_resp = client.post(
        "/api/jobs",
        json={
            "name": "sync-job",
            "type": "sync",
            "payload": {"sync_task_id": 1},
            "schedule_type": "once",
            "schedule_value": "2030-01-01T00:00:00",
        },
    )
    assert sync_resp.status_code == 201

    # Удаление
    del_resp = client.delete(f"/api/jobs/{job['id']}")
    assert del_resp.status_code == 204
    assert client.get(f"/api/jobs/{job['id']}").status_code == 404


def test_api_job_validation_errors(client: TestClient, tmp_path: Path) -> None:
    connection_id = _create_sqlite_connection(client, tmp_path)

    # query без подключения
    resp = client.post(
        "/api/jobs",
        json={
            "name": "no-conn",
            "type": "query",
            "payload": {"sql": "SELECT 1"},
            "schedule_type": "interval",
            "schedule_value": "60",
        },
    )
    assert resp.status_code == 400

    # Несуществующее подключение
    resp = client.post(
        "/api/jobs",
        json={
            "name": "bad-conn",
            "type": "query",
            "connection_id": 99999,
            "payload": {"sql": "SELECT 1"},
            "schedule_type": "interval",
            "schedule_value": "60",
        },
    )
    assert resp.status_code == 404

    # Некорректный тип расписания отклоняется Pydantic
    resp = client.post(
        "/api/jobs",
        json={
            "name": "bad-schedule",
            "type": "query",
            "connection_id": connection_id,
            "payload": {"sql": "SELECT 1"},
            "schedule_type": "weekly",
            "schedule_value": "60",
        },
    )
    assert resp.status_code == 422

    # Пустое имя
    resp = client.post(
        "/api/jobs",
        json={
            "name": "",
            "type": "query",
            "connection_id": connection_id,
            "payload": {"sql": "SELECT 1"},
            "schedule_type": "interval",
            "schedule_value": "60",
        },
    )
    assert resp.status_code == 422

    # Обновление несуществующего задания
    resp = client.patch("/api/jobs/99999", json={"enabled": True})
    assert resp.status_code == 404


# ---------- Ручной запуск и переключение (P5.7) ----------


def test_api_run_job_now_records_run(client: TestClient, tmp_path: Path) -> None:
    connection_id = _create_sqlite_connection(client, tmp_path)
    setup = client.post(
        f"/api/connections/{connection_id}/script",
        json={"sql": "CREATE TABLE logs (id INTEGER PRIMARY KEY, msg TEXT)"},
    )
    assert setup.status_code == 200, setup.text

    job = _make_job(
        client,
        connection_id,
        "manual-run",
        {"sql": "INSERT INTO logs (msg) VALUES ('manual')"},
    )

    run_resp = client.post(f"/api/jobs/{job['id']}/run")
    assert run_resp.status_code == 202, run_resp.text
    run = run_resp.json()
    assert run["job_id"] == job["id"]
    assert run["run_id"] > 0

    # Фоновое выполнение завершается быстро: ждем записи в журнале
    deadline = time.monotonic() + 10
    runs = []
    while time.monotonic() < deadline:
        runs = client.get(f"/api/jobs/{job['id']}/runs").json()
        if runs and runs[0]["status"] in ("ok", "error", "cancelled"):
            break
        time.sleep(0.1)
    assert runs, "запуск должен появиться в журнале"
    assert runs[0]["status"] == "ok", runs[0]
    assert runs[0]["stats"]["manual"] is True
    assert runs[0]["id"] == run["run_id"]


def test_api_run_job_now_conflict_when_running(client: TestClient, tmp_path: Path) -> None:
    from app.services.job_runner import finish_job_run, try_start_job_run

    connection_id = _create_sqlite_connection(client, tmp_path)
    job = _make_job(client, connection_id, "busy-manual", {"sql": "SELECT 1"})

    run_id = try_start_job_run(job["id"])
    assert run_id is not None
    try:
        resp = client.post(f"/api/jobs/{job['id']}/run")
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "job_already_running"
    finally:
        finish_job_run(run_id, status="ok", message="закрыт тестом")


def test_api_run_job_now_unknown_job(client: TestClient) -> None:
    resp = client.post("/api/jobs/99999/run")
    assert resp.status_code == 404


def test_api_enable_disable_job(client: TestClient, tmp_path: Path) -> None:
    connection_id = _create_sqlite_connection(client, tmp_path)
    job = _make_job(client, connection_id, "toggle-job", {"sql": "SELECT 1"})

    off = client.patch(f"/api/jobs/{job['id']}", json={"enabled": False})
    assert off.status_code == 200
    assert off.json()["enabled"] is False
    assert off.json()["next_run"] is None

    on = client.patch(f"/api/jobs/{job['id']}", json={"enabled": True})
    assert on.status_code == 200
    assert on.json()["enabled"] is True
    assert on.json()["next_run"] is not None


# ---------- Ближайшие запуски (P5.8) ----------


def test_api_next_runs_sorted_and_filtered(client: TestClient, tmp_path: Path) -> None:
    connection_id = _create_sqlite_connection(client, tmp_path)
    fast = _make_job(client, connection_id, "next-fast", {"sql": "SELECT 1"}, "interval", "60")
    cron = _make_job(
        client,
        connection_id,
        "next-cron",
        {"sql": "SELECT 2"},
        "cron",
        "30 4 * * *",
    )
    off = _make_job(client, connection_id, "next-off", {"sql": "SELECT 3"}, "interval", "90")
    disable = client.patch(f"/api/jobs/{off['id']}", json={"enabled": False})
    assert disable.status_code == 200

    resp = client.get("/api/jobs/next-runs")
    assert resp.status_code == 200, resp.text
    items = resp.json()
    ids = [item["job_id"] for item in items]
    assert fast["id"] in ids
    assert cron["id"] in ids
    assert off["id"] not in ids, "выключенное задание не попадает в список"
    times = [item["next_run"] for item in items]
    assert times == sorted(times), "список отсортирован по времени запуска"
    assert items[0]["job_name"]
    assert items[0]["schedule_type"]

    # Ограничение размера списка
    resp = client.get("/api/jobs/next-runs", params={"limit": 1})
    assert resp.status_code == 200
    assert len(resp.json()) == 1
