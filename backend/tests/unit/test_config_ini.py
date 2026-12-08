"""Тесты загрузки config.ini из директории исполняемого файла (P5.12)."""

import os
from pathlib import Path

from app.core.config import (
    CONFIG_FILENAME,
    CONFIG_INI_TEMPLATE,
    apply_config_ini,
    ensure_default_config_ini,
)

_INI_KEYS = (
    "HOST",
    "PORT",
    "DATABASE_PATH",
    "MONITOR_INTERVAL_SECONDS",
    "SCHEDULER_TIMEZONE",
)


def _cleanup_env(monkeypatch, keys: tuple[str, ...] = _INI_KEYS) -> None:
    """Чистит переменные, применяемые из config.ini, чтобы не влиять на другие тесты."""
    for key in keys:
        monkeypatch.delenv(key, raising=False)


def test_apply_config_ini_sets_env_vars(tmp_path: Path, monkeypatch) -> None:
    ini = tmp_path / CONFIG_FILENAME
    ini.write_text(
        "[server]\nhost = 127.0.0.1\nport = 8123\n" "[database]\ndatabase_path = data/sqlweb.db\n",
        encoding="utf-8",
    )
    _cleanup_env(monkeypatch)
    try:
        applied = apply_config_ini(ini)
        assert applied == ini
        assert os.environ["HOST"] == "127.0.0.1"
        assert os.environ["PORT"] == "8123"
        # Относительный путь раскрылся от расположения config.ini
        assert os.environ["DATABASE_PATH"] == str((tmp_path / "data" / "sqlweb.db").resolve())
    finally:
        _cleanup_env(monkeypatch)


def test_apply_config_ini_keeps_existing_env(tmp_path: Path, monkeypatch) -> None:
    ini = tmp_path / CONFIG_FILENAME
    ini.write_text("[server]\nport = 8123\n", encoding="utf-8")
    monkeypatch.setenv("PORT", "9000")
    apply_config_ini(ini)
    assert os.environ["PORT"] == "9000"


def test_apply_config_ini_missing_file(tmp_path: Path) -> None:
    assert apply_config_ini(tmp_path / "missing.ini") is None


def test_ensure_default_config_ini_creates_file(tmp_path: Path, monkeypatch) -> None:
    _cleanup_env(monkeypatch)
    try:
        ini = ensure_default_config_ini(tmp_path / CONFIG_FILENAME)
        assert ini.is_file()
        assert CONFIG_INI_TEMPLATE in ini.read_text(encoding="utf-8")
        apply_config_ini(ini)
        assert os.environ["MONITOR_INTERVAL_SECONDS"] == "30"
        assert os.environ["SCHEDULER_TIMEZONE"] == "Europe/Moscow"
    finally:
        _cleanup_env(monkeypatch)


def test_ensure_default_config_ini_keeps_existing(tmp_path: Path) -> None:
    ini = tmp_path / CONFIG_FILENAME
    ini.write_text("[server]\nport = 7777\n", encoding="utf-8")
    same = ensure_default_config_ini(ini)
    assert same == ini
    content = ini.read_text(encoding="utf-8")
    assert "port = 7777" in content
    assert CONFIG_INI_TEMPLATE not in content
