"""Проверка эндпоинта /api/health."""

from fastapi.testclient import TestClient

from app.main import app


def test_health_returns_version_status_uptime() -> None:
    client = TestClient(app)
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["app"] == "Sql-web-client"
    assert "version" in body
    assert "uptime_seconds" in body
