"""Настройки приложения в служебной БД: таблица app_settings (Этап 12).

Часть настроек должна меняться из веб-интерфейса без правки config.ini и без
перезапуска сервера - например, интеграция с Rocket.Chat (адрес вебхука,
токен, пороги уровней). Настройки хранятся парами ключ/значение в служебной
SQLite, читаются при каждом обращении (изменения действуют сразу во всех
воркерах), значения по умолчанию берутся из config.ini [alerts].

Приоритет: значение из app_settings -> config.ini -> значение по умолчанию.
Токен при чтении API маскируется; полный вид возвращается только серверному
коду. Изменение настроек журналируется как обычная операция (operation_log).
"""

from __future__ import annotations

import logging
from typing import Any

from app.db.service_db import service_db_session
from app.services.audit import log_operation

logger = logging.getLogger(__name__)

# Ключи настроек и их значения по умолчанию (config.ini [alerts] перекрывает
# дефолт в коде через get_settings; здесь - последний рубеж)
ALERT_SETTING_KEYS: dict[str, str] = {
    "alerts.enabled": "false",
    "alerts.mode": "webhook",
    "alerts.url": "",
    "alerts.token": "",
    "alerts.source": "sql-web-client",
    "alerts.min_level": "error",
    "alerts.categories": "all",
    "alerts.dedup_seconds": "60",
    "alerts.rate_limit_per_minute": "30",
    "alerts.timeout_seconds": "5",
    "alerts.retries": "2",
    "alerts.channel": "",
}

# Ключи, значения которых хранятся в JSON (списки, булевы, числа)
_JSON_KEYS: frozenset[str] = frozenset()

SECRET_KEYS: frozenset[str] = frozenset({"alerts.token"})
MASK = "******"


def get_setting(key: str, db_path: Any = None) -> str | None:
    """Значение настройки из app_settings или None, если не задана."""
    with service_db_session(db_path) as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row is not None else None


def set_setting(key: str, value: str, *, user: str = "admin", db_path: Any = None) -> None:
    """Сохраняет настройку (upsert); пустое значение удаляет ключ (дефолт)."""
    if key not in ALERT_SETTING_KEYS:
        raise ValueError(f"Неизвестный ключ настройки: {key}")
    with service_db_session(db_path) as conn:
        if value == "" or value is None:
            conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))
        else:
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
    log_operation(
        user=user,
        connection_id=None,
        action="app_setting_update",
        object_name=key,
        details={"masked": key in SECRET_KEYS},
    )


def set_settings(values: dict[str, Any], *, user: str = "admin", db_path: Any = None) -> None:
    """Массовое сохранение настроек; неизвестные ключи игнорируются с логом."""
    for key, value in values.items():
        if key not in ALERT_SETTING_KEYS:
            logger.warning("Пропущен неизвестный ключ настройки: %s", key)
            continue
        set_setting(key, "" if value is None else str(value), user=user, db_path=db_path)


def load_alert_settings(
    defaults: dict[str, str] | None = None, db_path: Any = None
) -> dict[str, str]:
    """Словарь всех настроек alerts: app_settings перекрывает defaults."""
    merged: dict[str, str] = dict(ALERT_SETTING_KEYS)
    if defaults:
        merged.update({k: v for k, v in defaults.items() if k in ALERT_SETTING_KEYS})
    with service_db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT key, value FROM app_settings WHERE key LIKE 'alerts.%'"
        ).fetchall()
    for row in rows:
        merged[str(row["key"])] = str(row["value"])
    return merged


def masked_view(values: dict[str, str]) -> dict[str, str]:
    """Значения для ответа API: токен скрыт, но факт его наличия виден."""
    view = dict(values)
    for key in SECRET_KEYS:
        if view.get(key):
            view[key] = MASK
    return view


def is_secret_set(key: str, db_path: Any = None) -> bool:
    """Задан ли секретный ключ (без возврата самого значения)."""
    return bool(get_setting(key, db_path))
