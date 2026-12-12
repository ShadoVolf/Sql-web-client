"""Тесты дашборда мониторинга: статусы, время доступа, задания, синхронизации (P7.3)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.init_db import init_db
from app.main import create_app
from app.services.audit import log_error
from app.services.metrics import record_access_metric
from app.services.monitor import record_server_status


@pytest.fixture
def service_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / "service.db"
    monkeypatch.setenv("DATABASE_PATH", str(db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    init_db()
    yield db
    get_settings.cache_clear()


def _seed_dashboard_data(service_db: Path) -> None:
    with sqlite3.connect(service_db) as conn:
        conn.executescript(
            """
            INSERT INTO connections (id, name, kind, params) VALUES
                (1, 'pg-main', 'sqlite', '{}'),
                (2, 'legacy-dbf', 'dbf', '{}'),
                (3, 'never-checked', 'mysql', '{}');
            INSERT INTO jobs (id, name, type, connection_id, schedule_type, schedule_value, enabled)
                VALUES (1, 'nightly-sync', 'sync', 1, 'interval', '3600', 1),
                       (2, 'disabled-report', 'query', 1, 'cron', '0 3 * * *', 0);
            INSERT INTO job_runs (job_id, started_at, finished_at, status) VALUES
                (1, datetime('now', '-1 hour'), datetime('now', '-50 minute'), 'ok'),
                (1, datetime('now', '-3 hour'), datetime('now', '-2 hour'), 'error'),
                (2, datetime('now', '-9 day'), datetime('now', '-9 day'), 'ok');
            INSERT INTO sync_tasks (id, name, source, target, mode) VALUES
                (1, 'main copy', '{}', '{}', 'replace');
            INSERT INTO sync_runs (sync_task_id, started_at, finished_at, mode, status) VALUES
                (1, datetime('now', '-2 hour'), datetime('now', '-110 minute'), 'replace', 'ok'),
                (1, datetime('now', '-4 hour'), datetime('now', '-3 hour'), 'upsert', 'error');
            """
        )
        conn.commit()
    record_server_status(1, "up", latency_ms=7, db_path=service_db)
    record_server_status(2, "down", latency_ms=None, error="connection refused", db_path=service_db)
    record_access_metric(1, "query", 120, db_path=service_db)
    record_access_metric(1, "ping", 8, db_path=service_db)
    record_access_metric(2, "tree", 340, db_path=service_db)
    log_error(
        user="bob",
        connection_id=2,
        source="monitor",
        message="connection refused",
        error_code="server_down",
        db_path=service_db,
    )


def test_dashboard_api_aggregates(service_db: Path) -> None:
    _seed_dashboard_data(service_db)
    app = create_app()
    with TestClient(app) as client:
        data = client.get("/api/dashboard").json()

        # Статусы серверов: последний статус каждого подключения
        servers = data["servers"]
        assert servers["total"] == 3
        assert servers["up"] == 1
        assert servers["down"] == 1
        assert servers["unknown"] == 1
        by_name = {item["name"]: item for item in servers["items"]}
        assert by_name["pg-main"]["status"] == "up"
        assert by_name["pg-main"]["latency_ms"] == 7
        assert by_name["legacy-dbf"]["status"] == "down"
        assert by_name["legacy-dbf"]["error"] == "connection refused"
        assert by_name["never-checked"]["status"] is None

        # Время доступа по подключениям: среднее и максимум за сутки и всего
        access = {item["name"]: item for item in data["access_time"]}
        assert access["pg-main"]["cnt_24h"] == 2
        assert access["pg-main"]["avg_ms_24h"] == 64.0  # (120 + 8) / 2
        assert access["pg-main"]["max_ms_24h"] == 120
        assert access["legacy-dbf"]["max_ms_total"] == 340
        assert access["never-checked"]["cnt_total"] == 0

        # Задания
        jobs = data["jobs"]
        assert jobs["jobs_total"] == 2
        assert jobs["jobs_enabled"] == 1
        assert jobs["jobs_sync_type"] == 1
        assert jobs["runs_24h"] == {"ok": 1, "error": 1}
        assert jobs["runs_total"] == {"ok": 2, "error": 1}

        # Синхронизации
        syncs = data["syncs"]
        assert syncs["tasks_total"] == 1
        assert syncs["tasks_enabled"] == 1
        assert syncs["runs_24h"] == {"ok": 1, "error": 1}
        assert syncs["avg_duration_sec"] > 0

        # Последние ошибки
        errors = data["recent_errors"]
        assert len(errors) == 1
        assert errors[0]["source"] == "monitor"
        assert errors[0]["connection_name"] == "legacy-dbf"
        assert errors[0]["message"] == "connection refused"

        # Сводка операций
        ops = data["operations"]
        assert "operations_24h" in ops
        assert "top_actions_24h" in ops


def test_dashboard_api_empty_db(service_db: Path) -> None:
    """На пустой служебной БД дашборд отвечает нулями, а не ошибкой."""
    app = create_app()
    with TestClient(app) as client:
        data = client.get("/api/dashboard").json()
        assert data["servers"]["total"] == 0
        assert data["servers"]["items"] == []
        assert data["jobs"]["jobs_total"] == 0
        assert data["jobs"]["runs_24h"] == {}
        assert data["syncs"]["runs_total"] == {}
        assert data["recent_errors"] == []
        assert data["operations"]["operations_24h"] == 0
