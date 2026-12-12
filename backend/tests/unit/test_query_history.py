"""Тесты истории запросов в query_history и перезапуска из истории (P3.5)."""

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
            CREATE TABLE logs (id INTEGER PRIMARY KEY, msg TEXT);
            INSERT INTO logs (id, msg) VALUES (1, 'hello');
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_query_history_records_and_reruns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
                    "name": "hist-sqlite",
                    "kind": "sqlite",
                    "params": {"file_path": str(target_db)},
                },
            ).json()["id"]

            r_ok = client.post(
                f"/api/connections/{conn_id}/query",
                headers={"X-User": "analyst"},
                json={"sql": "SELECT id, msg FROM logs"},
            )
            assert r_ok.status_code == 200

            r_err = client.post(
                f"/api/connections/{conn_id}/query",
                headers={"X-User": "analyst"},
                json={"sql": "SELECT * FROM unknown_tbl"},
            )
            assert r_err.status_code == 400

            r_script = client.post(
                f"/api/connections/{conn_id}/script",
                headers={"X-User": "analyst"},
                json={"sql": "INSERT INTO logs VALUES (2, 'world'); SELECT COUNT(*) FROM logs;"},
            )
            assert r_script.status_code == 200

            history = client.get("/api/queries/history", params={"connection_id": conn_id}).json()
            assert len(history) == 3
            assert [item["status"] for item in history] == ["ok", "error", "ok"]
            assert history[0]["user"] == "analyst"

            # Перезапуск первого запроса из истории
            select_entry_id = history[2]["id"]
            rerun = client.post(f"/api/queries/history/{select_entry_id}/rerun")
            assert rerun.status_code == 200
            rerun_body = rerun.json()
            assert rerun_body["mode"] == "query"
            assert rerun_body["query"]["rows"] == [[1, "hello"], [2, "world"]]

            history_after = client.get(
                "/api/queries/history", params={"connection_id": conn_id}
            ).json()
            assert len(history_after) == 4
    finally:
        get_settings.cache_clear()
