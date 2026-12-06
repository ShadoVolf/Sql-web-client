"""Интеграционные тесты адаптера IBM Db2 в Docker-контейнере (P1.11)."""

from __future__ import annotations

import os
import uuid

import pytest

from app.db.adapters import ConnectionConfig, create_adapter
from tests.integration.conftest import has_driver

DB2_HOST = os.getenv("TEST_DB2_HOST", "").strip()

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not DB2_HOST or not has_driver("ibm_db"),
        reason="TEST_DB2_HOST не задан или не установлен ibm_db",
    ),
]


def test_db2_container_roundtrip() -> None:
    cfg = ConnectionConfig(
        kind="db2",
        host=DB2_HOST,
        port=int(os.getenv("TEST_DB2_PORT", "50000")),
        database=os.getenv("TEST_DB2_DB", "SQLWEB"),
        username=os.getenv("TEST_DB2_USER", "db2inst1"),
        password=os.getenv("TEST_DB2_PASSWORD", "SqlWebPassword123"),
    )
    table = f"IT_DB2_{uuid.uuid4().hex[:8].upper()}"

    with create_adapter(cfg) as db:
        t_res = db.test_connection()
        assert t_res.ok is True
        assert db.list_databases() == [cfg.database]

        db.execute(
            f"CREATE TABLE {table} (ID INT NOT NULL PRIMARY KEY, TITLE VARCHAR(100) NOT NULL)"
        )
        try:
            tables = {t.name for t in db.list_tables()}
            assert table in tables

            cols = db.list_columns(table)
            assert [c.name for c in cols] == ["ID", "TITLE"]
            assert cols[0].primary_key is True

            indexes = db.get_indexes(table)
            assert any(idx.primary for idx in indexes)

            db.begin()
            db.execute(f"INSERT INTO {table} (ID, TITLE) VALUES (?, ?)", (1, "committed"))
            db.commit()

            db.begin()
            db.execute(f"INSERT INTO {table} (ID, TITLE) VALUES (?, ?)", (2, "rolled_back"))
            db.rollback()

            res = db.select(f"SELECT ID, TITLE FROM {table} ORDER BY ID")
            assert res.rows == [[1, "committed"]]
        finally:
            db.execute(f"DROP TABLE {table}")
