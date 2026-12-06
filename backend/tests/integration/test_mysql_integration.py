"""Интеграционные тесты адаптера MySQL в Docker-контейнере (P1.11)."""

from __future__ import annotations

import os
import uuid

import pytest

from app.db.adapters import ConnectionConfig, create_adapter

MYSQL_HOST = os.getenv("TEST_MYSQL_HOST", "").strip()

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not MYSQL_HOST, reason="TEST_MYSQL_HOST не задан"),
]


def test_mysql_container_roundtrip() -> None:
    cfg = ConnectionConfig(
        kind="mysql",
        host=MYSQL_HOST,
        port=int(os.getenv("TEST_MYSQL_PORT", "3306")),
        database=os.getenv("TEST_MYSQL_DB", "sqlweb_test"),
        username=os.getenv("TEST_MYSQL_USER", "sqlweb"),
        password=os.getenv("TEST_MYSQL_PASSWORD", "sqlweb-secret"),
    )
    table = f"it_mysql_{uuid.uuid4().hex[:8]}"

    with create_adapter(cfg) as db:
        t_res = db.test_connection()
        assert t_res.ok is True
        assert cfg.database in db.list_databases()

        db.execute(f"CREATE TABLE {table} (id INT PRIMARY KEY, title VARCHAR(100) NOT NULL)")
        try:
            tables = {t.name for t in db.list_tables()}
            assert table in tables

            cols = db.list_columns(table)
            assert [c.name for c in cols] == ["id", "title"]
            assert cols[0].primary_key is True

            indexes = db.get_indexes(table)
            assert any(idx.primary for idx in indexes)

            db.begin()
            db.execute(f"INSERT INTO {table} (id, title) VALUES (%s, %s)", (1, "committed"))
            db.commit()

            db.begin()
            db.execute(f"INSERT INTO {table} (id, title) VALUES (%s, %s)", (2, "rolled_back"))
            db.rollback()

            res = db.select(f"SELECT id, title FROM {table} ORDER BY id")
            assert res.rows == [[1, "committed"]]
        finally:
            db.execute(f"DROP TABLE IF EXISTS {table}")
