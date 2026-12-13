"""Тесты интеграции с Rocket.Chat и настроек app_settings (Этап 12).

AlertClient: фильтрация по enabled/min_level/категориям, дедупликация,
лимит частоты, формат webhook-сообщения; REST /api/alerts/settings
(сохранение, маска токена, тест). app_settings: сохранение и чтение.
"""

from __future__ import annotations

import time
import urllib.error
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app
from app.services.alerts import (
    AlertClient,
    AlertSettings,
    check_server_availability,
)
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


# ---------- проверка доступности сервера (задача 9) ----------


class _FakeResponse:
    """Ответ сервера для monkeypatch urlopen."""

    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, n=-1):
        return b"ok"


def test_check_availability_reachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервер ответил 200 - доступен, есть статус и время отклика."""
    monkeypatch.setattr(
        "app.services.alerts.urllib.request.urlopen",
        lambda request, timeout=None: _FakeResponse(),
    )
    result = check_server_availability("https://chat.example.com/hooks/token")
    assert result["ok"] is True
    assert result["reachable"] is True
    assert result["status"] == 200
    assert result["latency_ms"] >= 0


def test_check_availability_http_error_is_reachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET на адрес вебхука обычно дает 405/404 - сервер жив, доступен."""

    def _raise(request, timeout=None):  # noqa: ANN001
        raise urllib.error.HTTPError(request.full_url, 405, "Method Not Allowed", {}, None)

    monkeypatch.setattr("app.services.alerts.urllib.request.urlopen", _raise)
    result = check_server_availability("https://chat.example.com/hooks/token")
    assert result["ok"] is True
    assert result["reachable"] is True
    assert result["status"] == 405


def test_check_availability_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка соединения (DNS/отказ) - сервер недоступен, есть подсказка."""

    def _raise(request, timeout=None):  # noqa: ANN001
        raise urllib.error.URLError(OSError("connection refused"))

    monkeypatch.setattr("app.services.alerts.urllib.request.urlopen", _raise)
    result = check_server_availability("https://chat.example.com/hooks/token")
    assert result["ok"] is False
    assert result["reachable"] is False
    assert result["status"] is None
    assert "connection refused" in result["error"]
    assert result["hint"]


def test_check_availability_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Таймаут ответа - недоступен с сообщением о таймауте."""

    def _raise(request, timeout=None):  # noqa: ANN001
        raise urllib.error.URLError(TimeoutError("timed out"))

    monkeypatch.setattr("app.services.alerts.urllib.request.urlopen", _raise)
    result = check_server_availability("https://chat.example.com/hooks/token", timeout=2)
    assert result["reachable"] is False
    assert "не ответил" in result["error"]


def test_check_availability_bad_urls() -> None:
    """Пустой и не-HTTP адрес - понятная ошибка без запроса."""
    empty = check_server_availability("")
    assert empty["reachable"] is False
    assert empty["error"] == "URL не задан"

    bad = check_server_availability("ftp://chat.example.com/alert")
    assert bad["reachable"] is False
    assert "Некорректный URL" in bad["error"]


def test_check_availability_refused_real_request() -> None:
    """Реальный отказ соединения на локальном порту без слушателя."""
    result = check_server_availability("http://127.0.0.1:9/alert", timeout=2)
    assert result["ok"] is False
    assert result["reachable"] is False
    assert result["status"] is None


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


def test_alerts_check_api(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """POST /api/alerts/check: адрес из формы проверяется до сохранения."""
    monkeypatch.setattr(
        "app.services.alerts.urllib.request.urlopen",
        lambda request, timeout=None: _FakeResponse(),
    )
    result = client.post(
        "/api/alerts/check",
        json={"mode": "webhook", "url": "https://chat.example.com/hooks/x"},
    ).json()
    assert result["reachable"] is True
    assert result["status"] == 200
    assert result["mode"] == "webhook"
    assert result["latency_ms"] >= 0

    # без URL в форме и без сохраненных настроек - понятная ошибка
    result = client.post("/api/alerts/check", json={}).json()
    assert result["reachable"] is False
    assert result["error"] == "URL не задан"


def test_alerts_stats_api(client: TestClient) -> None:
    stats = client.get("/api/alerts/stats").json()
    assert "sent" in stats and "failed" in stats
