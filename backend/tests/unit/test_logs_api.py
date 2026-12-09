"""Тесты REST API журналов: фильтры, пагинация, экспорт CSV, meta, ротация (P7.4-P7.6)."""

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.errors import install_error_handlers
from app.db.init_db import init_db
from app.main import create_app
from app.services.audit import log_error, log_operation


@pytest.fixture
def service_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Отдельная служебная БД на время теста."""
    service_db = tmp_path / "service.db"
    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    init_db()
    yield service_db
    get_settings.cache_clear()


def _seed_logs(service_db: Path) -> None:
    """Сеет записи журналов: три операции и две ошибки с разными полями."""
    log_operation(
        user="alice",
        connection_id=None,
        action="query_execute",
        object_name="main.items",
        details={"sql": "SELECT 1"},
        duration_ms=12,
        db_path=service_db,
    )
    log_operation(
        user="bob",
        connection_id=None,
        action="table_write",
        object_name="main.items",
        rows_affected=5,
        status="error",
        duration_ms=30,
        db_path=service_db,
    )
    log_operation(
        user="alice",
        connection_id=None,
        action="table_read",
        object_name="main.journal",
        duration_ms=4,
        db_path=service_db,
    )
    log_error(
        user="bob",
        connection_id=None,
        source="tables.changes",
        message="constraint violation",
        error_code="constraint_violation",
        context={"table": "items"},
        db_path=service_db,
    )
    log_error(
        user="monitor",
        connection_id=None,
        source="monitor",
        message="server down",
        error_code="server_down",
        db_path=service_db,
    )


def test_operation_log_filters_and_pagination(service_env: Path) -> None:
    _seed_logs(service_env)
    app = create_app()
    with TestClient(app) as client:
        # Без фильтров: все три операции, total для пагинации
        data = client.get("/api/logs/operations").json()
        assert data["total"] == 3
        assert [item["action"] for item in data["items"]] == [
            "table_read",
            "table_write",
            "query_execute",
        ]

        # Фильтр по пользователю
        data = client.get("/api/logs/operations", params={"user": "alice"}).json()
        assert data["total"] == 2
        assert all(item["user"] == "alice" for item in data["items"])

        # Фильтр по типу действия
        data = client.get("/api/logs/operations", params={"action": "table_write"}).json()
        assert data["total"] == 1
        assert data["items"][0]["status"] == "error"

        # Фильтр по статусу
        data = client.get("/api/logs/operations", params={"status": "error"}).json()
        assert data["total"] == 1
        assert data["items"][0]["action"] == "table_write"

        # Фильтр по периоду: только сегодня (записи сеются с текущим ts)
        from datetime import date

        today = date.today().isoformat()
        data = client.get(
            "/api/logs/operations", params={"date_from": today, "date_to": today}
        ).json()
        assert data["total"] == 3
        empty = client.get(
            "/api/logs/operations",
            params={"date_from": "2000-01-01", "date_to": "2000-01-02"},
        ).json()
        assert empty["total"] == 0

        # Пагинация
        page = client.get("/api/logs/operations", params={"limit": 2, "offset": 2}).json()
        assert page["total"] == 3
        assert len(page["items"]) == 1
        assert page["items"][0]["action"] == "query_execute"

        # Некорректный период -> 422
        assert (
            client.get("/api/logs/operations", params={"date_from": "2026/01/01"}).status_code
            == 422
        )
        assert client.get("/api/logs/operations", params={"status": "weird"}).status_code == 422


def test_error_log_filters(service_env: Path) -> None:
    _seed_logs(service_env)
    app = create_app()
    with TestClient(app) as client:
        data = client.get("/api/logs/errors").json()
        assert data["total"] == 2

        data = client.get("/api/logs/errors", params={"source": "monitor"}).json()
        assert data["total"] == 1
        assert data["items"][0]["error_code"] == "server_down"

        data = client.get("/api/logs/errors", params={"user": "bob"}).json()
        assert data["total"] == 1
        assert data["items"][0]["source"] == "tables.changes"

        from datetime import date

        today = date.today().isoformat()
        data = client.get("/api/logs/errors", params={"date_from": today}).json()
        assert data["total"] == 2


def test_logs_meta_endpoint(service_env: Path) -> None:
    _seed_logs(service_env)
    app = create_app()
    with TestClient(app) as client:
        meta = client.get("/api/logs/meta").json()
        assert set(meta["actions"]) == {"query_execute", "table_read", "table_write"}
        assert set(meta["sources"]) == {"tables.changes", "monitor"}
        assert set(meta["statuses"]) == {"ok", "error"}
        assert "alice" in meta["users"] and "bob" in meta["users"] and "monitor" in meta["users"]


def test_csv_export_operations_and_errors(service_env: Path) -> None:
    _seed_logs(service_env)
    app = create_app()
    with TestClient(app) as client:
        resp = client.get("/api/logs/operations/export")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/csv")
        assert "attachment" in resp.headers["content-disposition"]
        text = resp.content.decode("utf-8-sig")
        lines = text.strip().split("\r\n")
        assert lines[0].startswith("id,ts,user,connection_id,action")
        assert len(lines) == 4  # заголовок + три операции
        assert "table_write" in text

        resp = client.get("/api/logs/errors/export", params={"source": "monitor"})
        assert resp.status_code == 200
        text = resp.content.decode("utf-8-sig")
        assert "server_down" in text
        assert "constraint_violation" not in text


def test_rotate_endpoint_reports_summary(service_env: Path) -> None:
    _seed_logs(service_env)
    app = create_app()
    with TestClient(app) as client:
        data = client.post("/api/logs/rotate").json()
        assert data["archived_total"] == 0  # все записи свежие
        assert data["dropped_archives"] == []
        assert isinstance(data["db_size_mb"], float)


def test_unhandled_api_error_written_to_error_log(service_env: Path) -> None:
    """Необработанное исключение -> 500 и запись в error_log (P7.2)."""
    probe = FastAPI()
    install_error_handlers(probe)

    @probe.get("/boom")
    async def boom() -> dict:
        raise RuntimeError("взрыв теста")

    with TestClient(probe, raise_server_exceptions=False) as client:
        resp = client.get("/boom", headers={"X-User": "carol"})
        assert resp.status_code == 500

    from app.services.audit import list_error_log

    errors = list_error_log(user="carol", db_path=service_env)
    assert len(errors) == 1
    entry = errors[0]
    assert entry["source"] == "api"
    assert entry["error_code"] == "internal_error"
    assert "взрыв теста" in entry["message"]
    assert entry["stack"] is not None and "RuntimeError" in entry["stack"]
    assert '"path": "/boom"' in (entry["context"] or "")
