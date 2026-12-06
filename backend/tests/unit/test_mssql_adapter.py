"""Юнит-тесты адаптера MSSQL с мок-драйвером pyodbc (P1.4)."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.db.adapters import (
    ConnectionConfig,
    ReadOnlyViolationError,
    UnsupportedDriverError,
    create_adapter,
)
from app.db.adapters.mssql import MSSQLAdapter, _split_mssql_batches


def test_split_mssql_batches_handles_go_and_semicolon() -> None:
    script = """
    CREATE TABLE a (id INT);
    INSERT INTO a VALUES (1);
    GO
    SELECT * FROM a
    go
    """
    assert _split_mssql_batches(script) == [
        "CREATE TABLE a (id INT)",
        "INSERT INTO a VALUES (1)",
        "SELECT * FROM a",
    ]


def test_mssql_missing_driver_raises_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise():
        raise UnsupportedDriverError("missing pyodbc")

    monkeypatch.setattr("app.db.adapters.mssql._import_pyodbc", _raise)
    adapter = create_adapter(ConnectionConfig(kind="mssql", host="localhost"))
    with pytest.raises(UnsupportedDriverError):
        adapter.connect()


def test_mssql_metadata_queries_and_transactions(monkeypatch: pytest.MonkeyPatch) -> None:
    rows_iter = iter(
        [
            ("Microsoft SQL Server 2022",),
            [("master",), ("sqlweb_test",)],
            [("orders", "dbo", "BASE TABLE")],
            [("id", "int", "NO", 1, None, None), ("title", "nvarchar", "YES", 0, None, 200)],
            [("PK_orders", "id", 1, 1)],
            [[10, "Order A"], [11, "Order B"]],
        ]
    )

    cur = MagicMock()
    cur.description = [("id",), ("title",)]
    cur.rowcount = 1
    cur.fetchone.side_effect = lambda: next(rows_iter)
    cur.fetchall.side_effect = lambda: next(rows_iter)
    cur.fetchmany.side_effect = lambda n=None: next(rows_iter)

    conn = MagicMock()
    conn.cursor.return_value = cur

    fake_pyodbc = SimpleNamespace(connect=MagicMock(return_value=conn))
    monkeypatch.setattr("app.db.adapters.mssql._import_pyodbc", lambda: fake_pyodbc)

    adapter = create_adapter(
        ConnectionConfig(
            kind="mssql",
            host="localhost",
            port=1433,
            database="sqlweb_test",
            username="sa",
            password="Secret!",
        )
    )
    assert isinstance(adapter, MSSQLAdapter)

    t_res = adapter.test_connection()
    assert t_res.ok is True
    assert "Microsoft SQL Server 2022" in (t_res.server_version or "")

    with adapter as db:
        assert db.ping() is True
        assert db.list_databases() == ["master", "sqlweb_test"]
        assert db.list_tables()[0].name == "orders"
        cols = db.list_columns("dbo.orders")
        assert cols[0].primary_key is True
        assert cols[1].max_length == 200
        indexes = db.get_indexes("dbo.orders")
        assert indexes[0].primary is True

        q = db.select("SELECT id, title FROM orders", limit=1)
        assert q.rows == [[10, "Order A"]]
        assert q.truncated is True

        db.begin()
        db.execute("INSERT INTO orders VALUES (12, 'New')")
        db.commit()
        db.begin()
        db.rollback()

    conn.commit.assert_called_once()
    conn.rollback.assert_called_once()

    ro = create_adapter(ConnectionConfig(kind="mssql", host="localhost", read_only=True))
    with pytest.raises(ReadOnlyViolationError):
        ro.execute("DROP TABLE orders")
