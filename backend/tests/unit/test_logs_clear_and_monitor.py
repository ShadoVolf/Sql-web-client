"""Тесты очистки журналов и монитора ресурсов (Этап 12).

Очистка: REST DELETE /api/logs/{operations,errors,logins,all} и
DELETE /api/sync/runs. Монитор ресурсов: сбор выборки без psutil
(fallback /proc/meminfo + loadavg) и REST GET /api/system/resources.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app
from app.services.audit import log_error, log_operation
from app.services.auth import log_login_event
from app.services.resource_monitor import ResourceMonitor, collect_sample, host_info


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    service_db = tmp_path / "service.db"
    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    monkeypatch.setenv("RESOURCE_MONITOR_ENABLED", "false")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("LOGS_ENABLED", "false")
    monkeypatch.setenv("AUTH_REQUIRED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


def _seed(service_db: Path) -> None:
    log_operation(
        user="alice",
        connection_id=None,
        action="query_execute",
        db_path=service_db,
    )
    log_error(user="bob", connection_id=None, source="sync.run", message="сбой", db_path=service_db)
    log_login_event(user="alice", event="login", db_path=service_db)


# ---------- Очистка журналов ----------


def test_clear_journals_api(client: TestClient) -> None:
    from app.core.config import get_settings as _gs

    service_db = Path(_gs().database_path)
    _seed(service_db)

    assert client.get("/api/logs/operations").json()["total"] == 1
    assert client.get("/api/logs/errors").json()["total"] == 1
    assert client.get("/api/logs/logins").json()["total"] == 1

    result = client.delete("/api/logs/operations").json()
    assert result["removed"] == 1
    # Очистка сама пишет запись аудита в operation_log - других записей нет
    data = client.get("/api/logs/operations").json()
    assert data["total"] == 1
    assert data["items"][0]["action"] == "log_clear_operations"

    result = client.delete("/api/logs/errors").json()
    assert result["removed"] == 1

    result = client.delete("/api/logs/logins").json()
    assert result["removed"] == 1

    # Три записи аудита от трех очисток сами стали содержимым operation_log:
    # их удаляет следующая полная очистка
    result = client.delete("/api/logs/all").json()
    assert result["total_removed"] == 3


def test_clear_all_logs_api(client: TestClient) -> None:
    from app.core.config import get_settings as _gs

    service_db = Path(_gs().database_path)
    _seed(service_db)
    result = client.delete("/api/logs/all").json()
    assert result["total_removed"] == 3
    assert result["operations"] == 1
    assert result["errors"] == 1
    assert result["logins"] == 1


def test_clear_all_logs_before_date(client: TestClient) -> None:
    """Фильтр before='YYYY-MM-DD': записи сегодня не удаляются."""
    from app.core.config import get_settings as _gs

    service_db = Path(_gs().database_path)
    _seed(service_db)
    result = client.delete("/api/logs/all", params={"before": "2000-01-01"}).json()
    assert result["total_removed"] == 0
    # Сеянная запись осталась (плюс три записи аудита от самой очистки)
    data = client.get("/api/logs/operations", params={"user": "alice"}).json()
    assert data["total"] == 1
    assert data["items"][0]["action"] == "query_execute"


def test_sync_runs_journal_clear(client: TestClient) -> None:
    """Очистка журнала прогонов синхронизации: пустой журнал -> 0 удалений."""
    result = client.delete("/api/sync/runs").json()
    assert result == {"runs": 0, "details": 0}
    assert client.get("/api/sync/runs").json() == []


# ---------- Монитор ресурсов ----------


def test_collect_sample_without_psutil() -> None:
    sample = collect_sample()
    assert "ts" in sample
    assert "cpu_percent" in sample
    assert sample["cpu_percent"] >= 0
    assert "memory_percent" in sample


def test_host_info() -> None:
    info = host_info(boot_time=__import__("time").time() - 90)
    assert info["hostname"]
    assert info["server_uptime_sec"] >= 90


def test_resource_monitor_history() -> None:
    monitor = ResourceMonitor(interval_seconds=1, history_points=20, enabled=False)
    sample = collect_sample()
    with monitor._lock:
        monitor._history.append(sample)
    snapshot = monitor.snapshot()
    assert len(snapshot["history"]) == 1
    assert snapshot["current"]["ts"] == sample["ts"]


def test_system_resources_api(client: TestClient) -> None:
    data = client.get("/api/system/resources", params={"points": 10}).json()
    assert "current" in data
    assert "host" in data
    assert isinstance(data["history"], list)
    assert data["current"]["cpu_percent"] >= 0
