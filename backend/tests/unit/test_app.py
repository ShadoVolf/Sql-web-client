"""Проверка каркаса приложения: старт, ответ, обработка ошибок."""

from fastapi.testclient import TestClient

from app.main import app


def test_root_returns_app_info() -> None:
    client = TestClient(app)
    response = client.get("/")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["app"] == "Sql-web-client"


def test_unknown_route_returns_json_404() -> None:
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/api/nonexistent")
    assert response.status_code == 404
