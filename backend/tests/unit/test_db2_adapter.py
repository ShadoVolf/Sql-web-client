"""Юнит-тесты адаптера IBM Db2 с мок-драйвером ibm_db (P1.5)."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.db.adapters import (
    ConnectionConfig,
    ReadOnlyViolationError,
    UnsupportedDriverError,
    create_adapter,
)
from app.db.adapters.db2 import Db2Adapter


def test_db2_missing_driver_raises_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise():
        raise UnsupportedDriverError("missing ibm_db")

    monkeypatch.setattr("app.db.adapters.db2._import_ibm_db", _raise)
    adapter = create_adapter(ConnectionConfig(kind="db2", host="localhost", database="TESTDB"))
    with pytest.raises(UnsupportedDriverError):
        adapter.connect()


def test_db2_metadata_queries_and_transactions(monkeypatch: pytest.MonkeyPatch) -> None:
    rows_iter = iter(
        [
            ("DB2 v11.5.9.0",),
            (1,),
            [("EMPLOYEES ", "DB2INST1 ", "T")],
            [("ID ", "INTEGER ", "N", 1, None, 4), ("NAME ", "VARCHAR ", "Y", None, None, 100)],
            [("PK_EMP ", "ID ", "P")],
            [[1, "Alice"], [2, "Bob"]],
        ]
    )

    cur = MagicMock()
    cur.description = [("ID",), ("NAME",)]
    cur.rowcount = 1
    cur.fetchone.side_effect = lambda: next(rows_iter)
    cur.fetchall.side_effect = lambda: next(rows_iter)
    cur.fetchmany.side_effect = lambda n=None: next(rows_iter)

    conn = MagicMock()
    conn.cursor.return_value = cur

    fake_ibm_db = SimpleNamespace(
        SQL_AUTOCOMMIT_ON=1,
        SQL_AUTOCOMMIT_OFF=0,
        connect=MagicMock(return_value="RAW_CONN"),
        autocommit=MagicMock(),
    )
    fake_ibm_db_dbi = SimpleNamespace(Connection=MagicMock(return_value=conn))
    monkeypatch.setattr(
        "app.db.adapters.db2._import_ibm_db", lambda: (fake_ibm_db, fake_ibm_db_dbi)
    )

    adapter = create_adapter(
        ConnectionConfig(
            kind="db2",
            host="localhost",
            port=50000,
            database="SAMPLE",
            username="db2inst1",
            password="secret",
        )
    )
    assert isinstance(adapter, Db2Adapter)

    t_res = adapter.test_connection()
    assert t_res.ok is True
    assert t_res.server_version == "DB2 v11.5.9.0"

    with adapter as db:
        assert db.ping() is True
        assert db.list_databases() == ["SAMPLE"]
        tables = db.list_tables()
        assert tables[0].name == "EMPLOYEES"
        cols = db.list_columns("DB2INST1.EMPLOYEES")
        assert cols[0].primary_key is True
        assert cols[0].nullable is False
        indexes = db.get_indexes("DB2INST1.EMPLOYEES")
        assert indexes[0].primary is True

        q = db.select("SELECT ID, NAME FROM EMPLOYEES", limit=1)
        assert q.rows == [[1, "Alice"]]
        assert q.truncated is True

        db.begin()
        db.execute("INSERT INTO EMPLOYEES VALUES (3, 'Eve')")
        db.commit()
        db.begin()
        db.rollback()

    conn.commit.assert_called_once()
    conn.rollback.assert_called_once()

    ro = create_adapter(
        ConnectionConfig(kind="db2", host="localhost", database="SAMPLE", read_only=True)
    )
    with pytest.raises(ReadOnlyViolationError):
        ro.execute("DELETE FROM EMPLOYEES")
