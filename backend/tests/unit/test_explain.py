"""Тесты построения плана выполнения запроса EXPLAIN для SQLite, MySQL, MSSQL и Db2 (P3.9)."""

import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.adapters.base import ExecuteResult, QueryResult
from app.main import create_app
from app.services.explain import explain_query


def test_explain_sqlite_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service_db = tmp_path / "service.db"
    target_db = tmp_path / "target.db"
    conn = sqlite3.connect(target_db)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT)")
    conn.execute("CREATE INDEX idx_users_email ON users (email)")
    conn.commit()
    conn.close()

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            conn_id = client.post(
                "/api/connections",
                json={
                    "name": "explain-sqlite",
                    "kind": "sqlite",
                    "params": {"file_path": str(target_db)},
                },
            ).json()["id"]

            resp = client.post(
                f"/api/connections/{conn_id}/explain",
                json={"sql": "SELECT * FROM users WHERE email = 'a@b.c'"},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["dialect"] == "sqlite"
            assert body["row_count"] >= 1
            assert "detail" in body["columns"]
    finally:
        get_settings.cache_clear()


def test_explain_mysql_mssql_and_db2_dialects() -> None:
    mysql_adapter = MagicMock()
    mysql_adapter.select.return_value = QueryResult(
        columns=["id", "select_type", "table", "type"],
        rows=[[1, "SIMPLE", "users", "ref"]],
        row_count=1,
        duration_ms=2,
    )
    res_mysql = explain_query(mysql_adapter, kind="mysql", sql="SELECT * FROM users")
    assert res_mysql.dialect == "mysql"
    mysql_adapter.select.assert_called_once_with("EXPLAIN SELECT * FROM users", timeout_ms=30000)

    mssql_adapter = MagicMock()
    mssql_adapter.execute.return_value = ExecuteResult(row_count=0, duration_ms=1)
    mssql_adapter.select.return_value = QueryResult(
        columns=["StmtText"],
        rows=[["|--Clustered Index Scan(OBJECT:([dbo].[users]))"]],
        row_count=1,
        duration_ms=2,
    )
    res_mssql = explain_query(mssql_adapter, kind="mssql", sql="SELECT * FROM users")
    assert res_mssql.dialect == "mssql"
    assert res_mssql.rows[0][0].startswith("|--")
    assert mssql_adapter.execute.call_args_list[0].args[0] == "SET SHOWPLAN_TEXT ON"
    assert mssql_adapter.execute.call_args_list[1].args[0] == "SET SHOWPLAN_TEXT OFF"

    db2_adapter = MagicMock()
    db2_adapter.execute.return_value = ExecuteResult(row_count=0, duration_ms=1)
    db2_adapter.select.return_value = QueryResult(
        columns=["OPERATOR_ID", "OPERATOR_TYPE", "TOTAL_COST", "CPU_COST", "IO_COST"],
        rows=[[1, "TBSCAN", 12.5, 1.0, 2.0]],
        row_count=1,
        duration_ms=3,
    )
    res_db2 = explain_query(db2_adapter, kind="db2", sql="SELECT * FROM USERS")
    assert res_db2.dialect == "db2"
    assert res_db2.rows == [[1, "TBSCAN", 12.5, 1.0, 2.0]]
    assert db2_adapter.execute.call_args.args[0] == "EXPLAIN PLAN FOR SELECT * FROM USERS"
