"""Юнит-тесты адаптера MySQL с мок-соединением PyMySQL (P1.3)."""

from unittest.mock import MagicMock

import pytest

from app.db.adapters import (
    ConnectionConfig,
    ConnectionFailedError,
    ReadOnlyViolationError,
    create_adapter,
)
from app.db.adapters.mysql import MySQLAdapter


def _make_mock_conn(rows_sequence=None, description=None, rowcount=1):
    conn = MagicMock()
    conn.open = True
    conn.thread_id.return_value = 42

    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    cursor.__exit__.return_value = None
    cursor.description = description
    cursor.execute.return_value = rowcount
    if rows_sequence is not None:
        it = iter(rows_sequence)
        cursor.fetchall.side_effect = lambda: next(it)
        cursor.fetchmany.side_effect = lambda n=None: next(it)
        cursor.fetchone.side_effect = lambda: next(it)
    conn.cursor.return_value = cursor
    return conn, cursor


def test_mysql_metadata_and_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, cursor = _make_mock_conn(
        rows_sequence=[
            ("8.4.0",),
            [("information_schema",), ("sqlweb_test",)],
            [("users", "sqlweb_test", "BASE TABLE"), ("v_users", "sqlweb_test", "VIEW")],
            [
                ("id", "int", "NO", "PRI", None, None),
                ("name", "varchar(100)", "YES", "", None, 100),
            ],
            [("PRIMARY", "id", 0), ("idx_name", "name", 1)],
            [[1, "Alice"], [2, "Bob"]],
        ],
        description=[("id",), ("name",)],
    )
    monkeypatch.setattr("app.db.adapters.mysql.pymysql.connect", lambda **kwargs: conn)

    adapter = create_adapter(
        ConnectionConfig(
            kind="mysql",
            host="localhost",
            port=3306,
            database="sqlweb_test",
            username="sqlweb",
            password="secret",
        )
    )
    assert isinstance(adapter, MySQLAdapter)

    res = adapter.test_connection()
    assert res.ok is True
    assert res.server_version == "MySQL 8.4.0"

    with adapter as db:
        assert db.ping() is True
        assert db.list_databases() == ["information_schema", "sqlweb_test"]
        tables = db.list_tables()
        assert [(t.name, t.table_type) for t in tables] == [("users", "table"), ("v_users", "view")]

        cols = db.list_columns("users")
        assert cols[0].primary_key is True
        assert cols[1].max_length == 100

        indexes = db.get_indexes("users")
        assert indexes[0].primary is True
        assert indexes[1].unique is False

        qres = db.select("SELECT id, name FROM users", limit=1)
        assert qres.columns == ["id", "name"]
        assert qres.rows == [[1, "Alice"]]
        assert qres.truncated is True


def test_mysql_transactions_and_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, cursor = _make_mock_conn()
    monkeypatch.setattr("app.db.adapters.mysql.pymysql.connect", lambda **kwargs: conn)

    adapter = create_adapter(ConnectionConfig(kind="mysql", host="localhost", database="db"))
    with adapter as db:
        db.begin()
        db.execute("INSERT INTO t VALUES (1)")
        db.commit()
        db.begin()
        db.rollback()
        assert db.cancel() is True

    assert conn.begin.call_count == 2
    conn.commit.assert_called_once()
    conn.rollback.assert_called_once()

    ro = create_adapter(ConnectionConfig(kind="mysql", host="localhost", read_only=True))
    with pytest.raises(ReadOnlyViolationError):
        ro.execute("DELETE FROM t")


def test_mysql_connect_error_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    import pymysql

    def _fail(**kwargs):
        raise pymysql.OperationalError(2003, "Can't connect")

    monkeypatch.setattr("app.db.adapters.mysql.pymysql.connect", _fail)
    adapter = create_adapter(ConnectionConfig(kind="mysql", host="bad-host"))
    with pytest.raises(ConnectionFailedError):
        adapter.connect()
