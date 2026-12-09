"""Общая настройка unit-тестов: планировщик и ротация журналов выключены."""

import pytest

from app.core.config import get_settings


@pytest.fixture(autouse=True)
def _background_services_off_by_default(monkeypatch: pytest.MonkeyPatch):
    """Тесты, не связанные с фоновыми службами, не стартуют их задачи."""
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("LOGS_ENABLED", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
