"""Тесты создания новой БД SQLite и защиты служебной БД (Этап 20).

Создание файла БД по флагу params.create_new при добавлении подключения,
ошибки существующего файла/каталога и запрет открывать служебную БД
сервера как пользовательское подключение.
"""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


def test_create_new_sqlite_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    new_db = tmp_path / "measurements" / "new.db"
    new_db.parent.mkdir()
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            resp = client.post(
                "/api/connections",
                json={
                    "name": "test-db",
                    "kind": "sqlite",
                    "params": {"file_path": str(new_db), "create_new": True},
                },
            )
            assert resp.status_code == 201, resp.text
            created = resp.json()
            # флаг create_new - разовое действие, в params не сохраняется
            assert "create_new" not in created["params"]

            # файл БД создан
            assert new_db.is_file()

            # новая БД отвечает через адаптер: список таблиц пуст, но без ошибок
            tables_resp = client.get(f"/api/connections/{created['id']}/tables")
            assert tables_resp.status_code == 200
            assert tables_resp.json() == []

            # в новую БД можно создать таблицу (SQL-запросы) и увидеть ее в списке
            exec_resp = client.post(
                f"/api/connections/{created['id']}/query",
                json={"sql": "CREATE TABLE demo (id INTEGER PRIMARY KEY, note TEXT)"},
            )
            assert exec_resp.status_code == 200, exec_resp.text
            tables_resp = client.get(f"/api/connections/{created['id']}/tables")
            assert tables_resp.status_code == 200
            assert [item["name"] for item in tables_resp.json()] == ["demo"]
    finally:
        get_settings.cache_clear()


def test_create_new_sqlite_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    existing = tmp_path / "existing.db"
    conn = sqlite3.connect(existing)
    conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            # файл уже существует
            resp = client.post(
                "/api/connections",
                json={
                    "name": "dup",
                    "kind": "sqlite",
                    "params": {"file_path": str(existing), "create_new": True},
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "sqlite_file_exists"

            # каталог не существует
            resp = client.post(
                "/api/connections",
                json={
                    "name": "no-dir",
                    "kind": "sqlite",
                    "params": {"file_path": str(tmp_path / "missing" / "x.db"), "create_new": True},
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "sqlite_folder_missing"

            # create_new в режиме папки недоступен
            resp = client.post(
                "/api/connections",
                json={
                    "name": "folder-mode",
                    "kind": "sqlite",
                    "params": {"folder_path": str(tmp_path), "create_new": True},
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "invalid_sqlite_target"
    finally:
        get_settings.cache_clear()


def test_service_db_is_forbidden_as_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            # прямое указание файла служебной БД
            resp = client.post(
                "/api/connections",
                json={
                    "name": "service-hijack",
                    "kind": "sqlite",
                    "params": {"file_path": str(service_db)},
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "sqlite_service_db_forbidden"

            # то же с флагом создания
            resp = client.post(
                "/api/connections",
                json={
                    "name": "service-hijack-2",
                    "kind": "sqlite",
                    "params": {
                        "file_path": str(service_db.resolve()),
                        "create_new": True,
                    },
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "sqlite_service_db_forbidden"
    finally:
        get_settings.cache_clear()
