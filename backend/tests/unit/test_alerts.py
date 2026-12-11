"""Тесты интеграции с Rocket.Chat и настроек app_settings (Этап 12).

AlertClient: фильтрация по enabled/min_level/категориям, дедупликация,
лимит частоты, формат webhook-сообщения; REST /api/alerts/settings
(сохранение, маска токена, тест). app_settings: сохранение и чтение.
"""

from __future__ import annotations

from pathlib import Path

import time

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app
from app.services.alerts import AlertClient, AlertSettings
from app.services.app_settings import load_alert_settings, set_setting


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    service_db = tmp_path / "service.db"
    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("LOGS_ENABLED", "false")
    monkeypatch.setenv("AUTH_REQUIRED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


# ---------- AlertClient ----------


def _client(**overrides) -> AlertClient:
    values = {
        "alerts.enabled": "true",
        "alerts.mode": "webhook",
        "alerts.url": "http://localhost:1/hooks/token",
        "alerts.min_level": "warning",
        "alerts.categories": "all",
        "alerts.dedup_seconds": "60",
        "alerts.rate_limit_per_minute": "0",
        "alerts.retries": "0",
    }
    values.update(overrides)
    return AlertClient(AlertSettings(values))


def test_send_disabled_by_default() -> None:
    client = AlertClient(AlertSettings({"alerts.enabled": "false"}))
    assert client.send("error", "boom", category="sync") is False


def test_min_level_filter() -> None:
    client = _client()
    # min_level=warning: info отсекается, warning проходит
    assert client.send("info", "низкое", category="sync") is False
    assert client.send("warning", "среднее", category="sync") is True


def test_category_filter() -> None:
    client = _client(**{"alerts.categories": "sync,cross_sync"})
    assert client.send("error", "ошибка задачи", category="job") is False
    assert client.send("error", "ошибка синхронизации", category="cross_sync") is True


def test_dedup_suppresses_repeats() -> None:
    client = _client()
    assert client.send("error", "одинаковое", category="sync") is True
    assert client.send("error", "одинаковое", category="sync") is False
    assert client.suppressed == 1
    # другой уровень - другое сообщение
    assert client.send("critical", "одинаковое", category="sync") is True


def test_stats_counters() -> None:
    client = _client()
    client.send("error", "x", category="sync")
    # Поток-отправитель забирает сообщение из очереди асинхронно: дожидаемся
    # любого счетчика (в очереди / доставляется-неудачно / доставлено)
    stats = client.stats()
    for _ in range(40):
        if stats["queued"] + stats["failed"] + stats["sent"] >= 1:
            break
        time.sleep(0.05)
        stats = client.stats()
    assert stats["enabled"] is True
    assert stats["queued"] + stats["failed"] + stats["sent"] >= 1
    client.stop()


def test_webhook_payload_format(monkeypatch: pytest.MonkeyPatch) -> None:
    """Webhook-режим: POST JSON с полем text, эмодзи уровня и source/category."""
    client = _client()
    captured: dict = {}

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b"ok"

    def _fake_urlopen(request, timeout=None):  # noqa: ANN001
        captured["url"] = request.full_url
        captured["data"] = request.data.decode("utf-8")
        return _Response()

    monkeypatch.setattr("app.services.alerts.urllib.request.urlopen", _fake_urlopen)
    client._post("error", "sync", "sql-web-client", "что-то сломалось")
    assert "/hooks/token" in captured["url"]
    assert '"text"' in captured["data"]
    assert "ERROR" in captured["data"]
    assert "sql-web-client/sync" in captured["data"]
    client.stop()


def test_alert_server_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Alert-сервер RoketBot: POST {level, source, text} + X-Alert-Token."""
    client = _client(**{"alerts.mode": "alert_server", "alerts.token": "secret123"})
    captured: dict = {}

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b"ok"

    def _fake_urlopen(request, timeout=None):  # noqa: ANN001
        captured["headers"] = dict(request.header_items())
        captured["data"] = request.data.decode("utf-8")
        return _Response()

    monkeypatch.setattr("app.services.alerts.urllib.request.urlopen", _fake_urlopen)
    client._post("warning", "sync", "sql-web-client", "предупреждение")
    assert '"level": "warning"' in captured["data"]
    headers = {k.lower(): v for k, v in captured["headers"].items()}
    assert headers.get("x-alert-token") == "secret123"
    client.stop()


def test_test_disabled_message() -> None:
    client = AlertClient(AlertSettings({"alerts.enabled": "false"}))
    result = client.send_test()
    assert result["ok"] is False
    assert "отключена" in result["error"]


# ---------- app_settings ----------


def test_app_settings_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "service.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    get_settings.cache_clear()
    from app.db.init_db import init_db

    init_db()
    set_setting("alerts.url", "http://example.com/hooks/x", db_path=db_path)
    values = load_alert_settings(db_path=db_path)
    assert values["alerts.url"] == "http://example.com/hooks/x"
    assert values["alerts.enabled"] == "false"  # дефолт
    # пустое значение возвращает ключ к дефолту
    set_setting("alerts.url", "", db_path=db_path)
    values = load_alert_settings(db_path=db_path)
    assert values["alerts.url"] == ""


# ---------- REST API ----------


def test_alerts_settings_api(client: TestClient) -> None:
    data = client.get("/api/alerts/settings").json()
    assert data["enabled"] is False
    assert data["token_set"] is False

    saved = client.put(
        "/api/alerts/settings",
        json={
            "enabled": True,
            "mode": "webhook",
            "url": "http://chat/hooks/x",
            "token": "secret",
            "min_level": "error",
            "categories": "sync,cross_sync",
        },
    )
    assert saved.status_code == 200
    body = saved.json()
    assert body["enabled"] is True
    assert body["token_set"] is True

    # токен маскируется в GET
    data = client.get("/api/alerts/settings").json()
    assert data["token_set"] is True
    assert data.get("token", "") in ("", "******")


def test_alerts_test_api_disabled(client: TestClient) -> None:
    result = client.post("/api/alerts/test", json={"level": "info"}).json()
    assert result["ok"] is False


def test_alerts_stats_api(client: TestClient) -> None:
    stats = client.get("/api/alerts/stats").json()
    assert "sent" in stats and "failed" in stats
