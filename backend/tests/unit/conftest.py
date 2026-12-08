"""Общая настройка unit-тестов: планировщик выключен, если тест его не включает."""

import pytest

from app.core.config import get_settings


@pytest.fixture(autouse=True)
def _scheduler_off_by_default(monkeypatch: pytest.MonkeyPatch):
    """Тесты, не связанные с планировщиком, не стартуют его фоновые задачи."""
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
