"""Конфигурация интеграционных тестов адаптеров против Docker-контейнеров (P1.11)."""

from __future__ import annotations

import os

import pytest


def env_flag(name: str) -> bool:
    return bool(os.getenv(name, "").strip())


def has_driver(module_name: str) -> bool:
    try:
        __import__(module_name)
        return True
    except ImportError:
        return False


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "integration: тесты против реальных Docker-контейнеров СУБД",
    )
