"""Общая настройка unit-тестов: планировщик и ротация журналов выключены.

Проверка входа (auth_required, P8.1) в обычных тестах отключается: эндпоинты
ведут себя как до Этапа 8 (роль admin по умолчанию). Специальные тесты
авторизации включают auth_required обратно фикстурой auth_required.
"""

import pytest

from app.core.config import get_settings


@pytest.fixture(autouse=True)
def _background_services_off_by_default(monkeypatch: pytest.MonkeyPatch):
    """Тесты, не связанные с фоновыми службами, не стартуют их задачи."""
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("LOGS_ENABLED", "false")
    monkeypatch.setenv("AUTH_REQUIRED", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def auth_required(monkeypatch: pytest.MonkeyPatch):
    """Включает проверку JWT-сессий и ролей для тестов авторизации (P8.1, P8.2)."""
    monkeypatch.setenv("AUTH_REQUIRED", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
