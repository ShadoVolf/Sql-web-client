"""Интеграционные тесты адаптера MSSQL в Docker-контейнере (P1.11, Этап 22).

Драйвер по умолчанию - pymssql (TDS, без Microsoft ODBC Driver); при
params.driver_backend = "pyodbc" контейнер проверяется и через pyodbc
(требует установленный ODBC Driver 18 в окружении прогона).
"""

from __future__ import annotations

import os
import uuid

import pytest

from app.db.adapters import ConnectionConfig, create_adapter
from tests.integration.conftest import has_driver

MSSQL_HOST = os.getenv("TEST_MSSQL_HOST", "").strip()
MSSQL_DRIVER = os.getenv("TEST_MSSQL_DRIVER", "pymssql").strip().lower()

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not MSSQL_HOST or not has_driver(MSSQL_DRIVER),
        reason=f"TEST_MSSQL_HOST не задан или не установлен {MSSQL_DRIVER}",
    ),
]


def test_mssql_container_roundtrip() -> None:
    cfg = ConnectionConfig(
        kind="mssql",
        host=MSSQL_HOST,
        port=int(os.getenv("TEST_MSSQL_PORT", "1433")),
        database=os.getenv("TEST_MSSQL_DB", "master"),
        username=os.getenv("TEST_MSSQL_USER", "sa"),
        password=os.getenv("TEST_MSSQL_PASSWORD", "SqlWeb!Password123"),
    )
    table = f"it_mssql_{uuid.uuid4().hex[:8]}"

    with create_adapter(cfg) as db:
        t_res = db.test_connection()
        assert t_res.ok is True
        assert "master" in db.list_databases()

        db.execute(f"CREATE TABLE {table} (id INT PRIMARY KEY, title NVARCHAR(100) NOT NULL)")
        try:
            tables = {t.name for t in db.list_tables()}
            assert table in tables

            cols = db.list_columns(table)
            assert [c.name for c in cols] == ["id", "title"]
            assert cols[0].primary_key is True

            indexes = db.get_indexes(table)
            assert any(idx.primary for idx in indexes)

            db.begin()
            db.execute(f"INSERT INTO {table} (id, title) VALUES (?, ?)", (1, "committed"))
            db.commit()

            db.begin()
            db.execute(f"INSERT INTO {table} (id, title) VALUES (?, ?)", (2, "rolled_back"))
            db.rollback()

            res = db.select(f"SELECT id, title FROM {table} ORDER BY id")
            assert res.rows == [[1, "committed"]]

            # qmark-параметры с спецсимволами: O'Brien, %, кириллица (Этап 22)
            db.execute(
                f"INSERT INTO {table} (id, title) VALUES (?, ?)",
                (3, "O'Brien 100% кириллица"),
            )
            res = db.select(f"SELECT title FROM {table} WHERE id = ?", (3,))
            assert res.rows == [["O'Brien 100% кириллица"]]
        finally:
            db.execute(f"DROP TABLE IF EXISTS {table}")
