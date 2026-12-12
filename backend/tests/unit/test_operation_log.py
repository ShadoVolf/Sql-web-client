"""Тесты журналирования чтения и изменений таблиц в operation_log и error_log (P2.8)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app
from app.services.audit import list_error_log, list_operation_log


def _prepare_target_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL UNIQUE
            );
            INSERT INTO items (title) VALUES ('first'), ('second');
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_table_read_write_and_errors_are_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    target_db = tmp_path / "target.db"
    _prepare_target_db(target_db)

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            created = client.post(
                "/api/connections",
                json={
                    "name": "audit-sqlite",
                    "kind": "sqlite",
                    "params": {"file_path": str(target_db)},
                },
            )
            assert created.status_code == 201
            conn_id = created.json()["id"]

            # 1. Чтение таблицы с пользователем в заголовке X-User
            read_resp = client.post(
                f"/api/connections/{conn_id}/rows",
                headers={"X-User": "alice"},
                json={"database": "main", "table": "items", "page": 1, "page_size": 10},
            )
            assert read_resp.status_code == 200

            # 2. Изменение таблицы (insert + update)
            chg_resp = client.post(
                f"/api/connections/{conn_id}/changes",
                headers={"X-User": "bob"},
                json={
                    "database": "main",
                    "table": "items",
                    "inserts": [{"values": {"title": "third"}}],
                    "updates": [{"key": {"id": 1}, "values": {"title": "first-updated"}}],
                },
            )
            assert chg_resp.status_code == 200

            # 3. Ошибка (дубликат UNIQUE) должна попасть в error_log, а не в operation_log
            err_resp = client.post(
                f"/api/connections/{conn_id}/changes",
                headers={"X-User": "bob"},
                json={
                    "database": "main",
                    "table": "items",
                    "inserts": [{"values": {"title": "second"}}],
                },
            )
            assert err_resp.status_code == 409

            ops = list_operation_log(connection_id=conn_id, db_path=service_db)
            # Создание подключения тоже журналируется (P7.1): create + read + write
            assert len(ops) == 3
            write_entry = ops[0]
            read_entry = ops[1]
            create_entry = ops[2]

            assert write_entry["action"] == "table_write"
            assert write_entry["user"] == "bob"
            assert write_entry["object"] == "main.items"
            assert write_entry["rows_affected"] == 2
            assert write_entry["duration_ms"] >= 0
            assert write_entry["status"] == "ok"

            assert read_entry["action"] == "table_read"
            assert read_entry["user"] == "alice"
            assert read_entry["object"] == "main.items"
            assert read_entry["rows_affected"] == 2
            assert read_entry["duration_ms"] >= 0

            assert create_entry["action"] == "connection_create"
            assert create_entry["user"] == "anonymous"
            assert create_entry["object"] == "audit-sqlite"
            assert create_entry["status"] == "ok"

            errors = list_error_log(connection_id=conn_id, db_path=service_db)
            assert len(errors) == 1
            assert errors[0]["user"] == "bob"
            assert errors[0]["source"] == "tables.changes"
            assert errors[0]["error_code"] == "constraint_violation"
    finally:
        get_settings.cache_clear()
