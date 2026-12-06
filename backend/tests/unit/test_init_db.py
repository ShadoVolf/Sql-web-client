"""Проверка автоинициализации служебной БД."""

import sqlite3

from app.db.init_db import apply_schema

EXPECTED_TABLES = {
    "users",
    "connections",
    "operation_log",
    "error_log",
    "query_history",
    "jobs",
    "job_runs",
    "sync_tasks",
    "sync_runs",
    "sync_details",
    "server_status",
    "access_metrics",
}


def test_apply_schema_creates_all_tables() -> None:
    conn = sqlite3.connect(":memory:")
    apply_schema(conn)
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    tables = {row[0] for row in rows}
    assert EXPECTED_TABLES <= tables


def test_apply_schema_is_idempotent() -> None:
    conn = sqlite3.connect(":memory:")
    apply_schema(conn)
    apply_schema(conn)  # повторный запуск не должен падать
