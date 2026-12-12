"""Тесты API выполнения одиночного SQL-запроса (P3.1)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


def _prepare_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
            INSERT INTO users (id, name) VALUES (1, 'Alice'), (2, 'Bob'), (3, 'Charlie');
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_execute_select_with_limit_and_dml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service_db = tmp_path / "service.db"
    target_db = tmp_path / "target.db"
    _prepare_db(target_db)

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            conn_id = client.post(
                "/api/connections",
                json={
                    "name": "query-sqlite",
                    "kind": "sqlite",
                    "params": {"file_path": str(target_db)},
                },
            ).json()["id"]

            resp = client.post(
                f"/api/connections/{conn_id}/query",
                json={
                    "sql": "SELECT id, name FROM users ORDER BY id",
                    "limit": 2,
                    "timeout_ms": 5000,
                    "query_id": "qid-test-1",
                },
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["query_id"] == "qid-test-1"
            assert body["kind"] == "select"
            assert body["columns"] == ["id", "name"]
            assert body["rows"] == [[1, "Alice"], [2, "Bob"]]
            assert body["truncated"] is True

            ins = client.post(
                f"/api/connections/{conn_id}/query",
                json={"sql": "INSERT INTO users (id, name) VALUES (4, 'Diana')"},
            )
            assert ins.status_code == 200
            assert ins.json()["kind"] == "execute"
            assert ins.json()["row_count"] == 1
    finally:
        get_settings.cache_clear()
