"""Тесты прав ролей viewer, editor и admin при выполнении SQL (P3.4)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


def _setup_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE items (id INTEGER PRIMARY KEY, title TEXT NOT NULL);
            INSERT INTO items (id, title) VALUES (1, 'init');
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_role_permissions_viewer_editor_admin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    target_db = tmp_path / "target.db"
    _setup_db(target_db)

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            conn_id = client.post(
                "/api/connections",
                json={
                    "name": "rbac-sqlite",
                    "kind": "sqlite",
                    "params": {"file_path": str(target_db)},
                },
            ).json()["id"]

            # viewer: SELECT и WITH...SELECT разрешены
            r_sel = client.post(
                f"/api/connections/{conn_id}/query",
                headers={"X-Role": "viewer"},
                json={"sql": "WITH cte AS (SELECT id, title FROM items) SELECT * FROM cte"},
            )
            assert r_sel.status_code == 200

            # viewer: INSERT, UPDATE, CREATE запрещены
            for forbidden_sql in (
                "INSERT INTO items (id, title) VALUES (2, 'x')",
                "CREATE TABLE extra (id INT)",
                "SELECT 1 INTO extra",
            ):
                r_bad = client.post(
                    f"/api/connections/{conn_id}/query",
                    headers={"X-Role": "viewer"},
                    json={"sql": forbidden_sql},
                )
                assert r_bad.status_code == 403
                assert r_bad.json()["error"]["code"] == "permission_denied"

            # editor: DML разрешен, DDL запрещен (в том числе внутри сценария)
            r_ins = client.post(
                f"/api/connections/{conn_id}/query",
                headers={"X-Role": "editor"},
                json={"sql": "INSERT INTO items (id, title) VALUES (2, 'edited')"},
            )
            assert r_ins.status_code == 200

            r_ddl = client.post(
                f"/api/connections/{conn_id}/script",
                headers={"X-Role": "editor"},
                json={"sql": "SELECT * FROM items; DROP TABLE items;"},
            )
            assert r_ddl.status_code == 403
            assert r_ddl.json()["error"]["code"] == "permission_denied"

            # admin: DDL разрешен
            r_adm = client.post(
                f"/api/connections/{conn_id}/script",
                headers={"X-Role": "admin"},
                json={"sql": "CREATE TABLE extra (id INT); INSERT INTO extra VALUES (10);"},
            )
            assert r_adm.status_code == 200
            assert r_adm.json()["executed_statements"] == 2
    finally:
        get_settings.cache_clear()
