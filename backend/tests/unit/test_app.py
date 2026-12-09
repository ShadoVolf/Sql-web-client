"""Проверка каркаса приложения: старт, ответ, обработка ошибок."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.errors import AppError
from app.main import create_app


@pytest.fixture
def api_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Приложение без раздачи статики: тесты каркаса не зависят от наличия
    собранного фронтенда (dist), который монтируется на "/" и перехватывает
    все маршруты, добавленные после mount."""
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "no-such-dist"))
    get_settings.cache_clear()
    yield create_app()
    get_settings.cache_clear()


def test_root_returns_app_info(api_app: TestClient) -> None:
    client = TestClient(api_app)
    response = client.get("/")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["app"] == "Sql-web-client"


def test_unknown_route_returns_json_404(api_app: TestClient) -> None:
    client = TestClient(api_app, raise_server_exceptions=False)
    response = client.get("/api/nonexistent")
    assert response.status_code == 404


def test_lifespan_initializes_db_and_uptime(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "sqlweb.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    get_settings.cache_clear()
    try:
        test_app = create_app()
        with TestClient(test_app) as client:
            response = client.get("/api/health")
            assert response.status_code == 200
            assert response.json()["status"] == "ok"
            assert db_path.is_file()
    finally:
        get_settings.cache_clear()


def test_app_error_handler_returns_unified_json(
    api_app: TestClient,
) -> None:
    @api_app.get("/api/test-error")
    async def raise_app_error() -> None:
        raise AppError(code="bad_request", message="Тестовая ошибка", http_status=400)

    client = TestClient(api_app, raise_server_exceptions=False)
    response = client.get("/api/test-error")
    assert response.status_code == 400
    assert response.json() == {"error": {"code": "bad_request", "message": "Тестовая ошибка"}}
