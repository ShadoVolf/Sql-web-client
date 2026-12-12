"""Тесты выполнения SQL-сценариев с разделителями GO и ; (P3.3)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app
from app.services.queries import split_script_statements


def test_split_script_supports_go_and_semicolon() -> None:
    script = """
    -- комментарий
    CREATE TABLE t1 (id INT);
    INSERT INTO t1 VALUES (1);
    GO
    SELECT * FROM t1;
    SELECT COUNT(*) FROM t1
    go
    """
    stmts = split_script_statements(script)
    assert len(stmts) == 4
    assert stmts[0].endswith("CREATE TABLE t1 (id INT)")
    assert stmts[1] == "INSERT INTO t1 VALUES (1)"
    assert stmts[2] == "SELECT * FROM t1"
    assert stmts[3] == "SELECT COUNT(*) FROM t1"


def test_execute_script_multiple_results_and_error_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    target_db = tmp_path / "target.db"
    sqlite3.connect(target_db).close()

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            conn_id = client.post(
                "/api/connections",
                json={
                    "name": "script-sqlite",
                    "kind": "sqlite",
                    "params": {"file_path": str(target_db)},
                },
            ).json()["id"]

            resp = client.post(
                f"/api/connections/{conn_id}/script",
                json={
                    "sql": """
                        CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT);
                        INSERT INTO notes (id, body) VALUES (1, 'one'), (2, 'two');
                        GO
                        SELECT id, body FROM notes ORDER BY id;
                        SELECT COUNT(*) AS total FROM notes;
                    """
                },
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["total_statements"] == 4
            assert body["executed_statements"] == 4
            assert body["results"][0]["kind"] == "execute"
            assert body["results"][1]["row_count"] == 2
            assert body["results"][2]["rows"] == [[1, "one"], [2, "two"]]
            assert body["results"][3]["rows"] == [[2]]

            err_resp = client.post(
                f"/api/connections/{conn_id}/script",
                json={
                    "sql": """
                        SELECT 1;
                        SELECT * FROM nonexistent_table;
                        SELECT 3;
                    """
                },
            )
            assert err_resp.status_code == 400
            err = err_resp.json()["error"]
            assert "операторе #2" in err["message"]
            assert err["details"]["statement_index"] == 2
    finally:
        get_settings.cache_clear()
