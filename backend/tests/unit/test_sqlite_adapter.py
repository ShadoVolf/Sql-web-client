"""Тесты адаптера SQLite (P1.2)."""

from pathlib import Path

import pytest

from app.db.adapters import (
    ConnectionConfig,
    QueryExecutionError,
    ReadOnlyViolationError,
    create_adapter,
)
from app.db.adapters.sqlite import SQLiteAdapter


def test_sqlite_schema_inspection_and_queries(tmp_path: Path) -> None:
    db_file = tmp_path / "sample.db"
    adapter = create_adapter(ConnectionConfig(kind="sqlite", file_path=str(db_file)))
    assert isinstance(adapter, SQLiteAdapter)

    with adapter as db:
        test_res = db.test_connection()
        assert test_res.ok is True
        assert test_res.server_version is not None

        db.execute_script(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                name TEXT DEFAULT 'guest'
            );
            CREATE INDEX idx_users_name ON users (name);
            INSERT INTO users (email, name) VALUES ('a@example.com', 'Alice');
            INSERT INTO users (email, name) VALUES ('b@example.com', 'Bob');
            """
        )

        assert "main" in db.list_databases()
        tables = db.list_tables()
        assert [t.name for t in tables] == ["users"]

        cols = db.list_columns("users")
        assert [c.name for c in cols] == ["id", "email", "name"]
        assert cols[0].primary_key is True
        assert cols[1].nullable is False

        indexes = db.get_indexes("users")
        idx_names = {idx.name for idx in indexes}
        assert "idx_users_name" in idx_names

        res = db.select("SELECT id, email, name FROM users ORDER BY id", limit=1)
        assert res.columns == ["id", "email", "name"]
        assert res.rows == [[1, "a@example.com", "Alice"]]
        assert res.truncated is True


def test_sqlite_transactions_commit_and_rollback(tmp_path: Path) -> None:
    db_file = tmp_path / "tx.db"
    with create_adapter(ConnectionConfig(kind="sqlite", file_path=str(db_file))) as db:
        db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")

        db.begin()
        db.execute("INSERT INTO items (id, val) VALUES (1, 'keep')")
        db.commit()

        db.begin()
        db.execute("INSERT INTO items (id, val) VALUES (2, 'discard')")
        db.rollback()

        rows = db.select("SELECT id, val FROM items ORDER BY id").rows
        assert rows == [[1, "keep"]]


def test_sqlite_read_only_mode(tmp_path: Path) -> None:
    db_file = tmp_path / "ro.db"
    with create_adapter(ConnectionConfig(kind="sqlite", file_path=str(db_file))) as db:
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO t (id) VALUES (1)")

    with create_adapter(
        ConnectionConfig(kind="sqlite", file_path=str(db_file), read_only=True)
    ) as ro:
        assert ro.select("SELECT id FROM t").rows == [[1]]
        with pytest.raises(ReadOnlyViolationError):
            ro.execute("INSERT INTO t (id) VALUES (2)")


def test_sqlite_invalid_sql_raises_query_error() -> None:
    with create_adapter(ConnectionConfig(kind="sqlite", database=":memory:")) as db:
        with pytest.raises(QueryExecutionError):
            db.select("SELECT * FROM missing_table")
