"""Интеграционные тесты синхронизации на матрице пар источников (P6.14).

Запускаются против Docker-контейнеров СУБД (см. scripts/run_integration_tests.sh).
Без переменных TEST_* тесты пропускаются. Матрица пар: каждая доступная
серверная СУБД синхронизируется в SQLite, режимы upsert и replace.
Пары SQLite -> SQLite и DBF -> SQLite покрыты unit-тестами (test_sync_engine.py).
"""

from __future__ import annotations

import os
import sqlite3
import uuid
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.db.adapters.base import ConnectionConfig, create_adapter
from app.db.init_db import apply_schema
from app.services.connections import create_connection
from app.services.pool import ConnectionPoolManager
from app.services.sync_engine import run_sync
from app.services.sync_tasks import create_sync_task, get_sync_task

pytestmark = [pytest.mark.integration]

# kind: (название, параметры адаптера, DDL колонок и вставки)
SERVER_SETUP: dict[str, dict] = {}

_mysql_host = os.getenv("TEST_MYSQL_HOST", "").strip()
if _mysql_host:
    SERVER_SETUP["mysql"] = {
        "params": {
            "host": _mysql_host,
            "port": os.getenv("TEST_MYSQL_PORT", "3306"),
            "database": os.getenv("TEST_MYSQL_DB", "sqlweb_test"),
            "username": os.getenv("TEST_MYSQL_USER", "sqlweb"),
            "password": os.getenv("TEST_MYSQL_PASSWORD", "sqlweb-secret"),
        },
        "create": (
            "CREATE TABLE {table} ("
            "id INT PRIMARY KEY, name VARCHAR(100) NOT NULL, score DECIMAL(10,2))"
        ),
        "insert": ("INSERT INTO {table} (id, name, score) VALUES (1, 'one', 1.5), (2, 'two', 2.5)"),
    }

_mssql_host = os.getenv("TEST_MSSQL_HOST", "").strip()
if _mssql_host:
    SERVER_SETUP["mssql"] = {
        "params": {
            "host": _mssql_host,
            "port": os.getenv("TEST_MSSQL_PORT", "1433"),
            "database": os.getenv("TEST_MSSQL_DB", "tempdb"),
            "username": os.getenv("TEST_MSSQL_USER", "sa"),
            "password": os.getenv("TEST_MSSQL_PASSWORD", "Sqlw3b-Test"),
        },
        "create": (
            "CREATE TABLE {table} ("
            "id INT PRIMARY KEY, name NVARCHAR(100) NOT NULL, score DECIMAL(10,2))"
        ),
        "insert": (
            "INSERT INTO {table} (id, name, score) VALUES (1, N'one', 1.5), (2, N'two', 2.5)"
        ),
    }

_db2_host = os.getenv("TEST_DB2_HOST", "").strip()
if _db2_host:
    SERVER_SETUP["db2"] = {
        "params": {
            "host": _db2_host,
            "port": os.getenv("TEST_DB2_PORT", "50000"),
            "database": os.getenv("TEST_DB2_DB", "testdb"),
            "username": os.getenv("TEST_DB2_USER", "db2inst1"),
            "password": os.getenv("TEST_DB2_PASSWORD", "db2inst1"),
        },
        "create": (
            "CREATE TABLE {table} ("
            "id INT NOT NULL PRIMARY KEY, name VARCHAR(100) NOT NULL, score DECIMAL(10,2))"
        ),
        "insert": ("INSERT INTO {table} (id, name, score) VALUES (1, 'one', 1.5), (2, 'two', 2.5)"),
    }


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    db_path = tmp_path / "service.db"
    conn = sqlite3.connect(db_path)
    try:
        apply_schema(conn)
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    get_settings.cache_clear()
    return {"db": db_path, "pool": ConnectionPoolManager(), "tmp": tmp_path}


@pytest.mark.parametrize("kind", sorted(SERVER_SETUP) or ["none"])
def test_server_to_sqlite_upsert_and_replace(env: dict, kind: str) -> None:
    """Серверная СУБД -> SQLite: upsert по ключу, затем полная замена (P6.14)."""
    if kind not in SERVER_SETUP:
        pytest.skip("Ни один серверный контейнер СУБД не задан (TEST_*_HOST)")
    setup = SERVER_SETUP[kind]
    suffix = uuid.uuid4().hex[:8]
    src_table = f"sync_src_{suffix}"
    dst_db = env["tmp"] / f"sync_dst_{suffix}.db"
    params = setup["params"]
    cfg = ConnectionConfig(kind=kind, **params)

    with create_adapter(cfg) as db:
        db.execute(setup["create"].format(table=src_table))
        db.begin()
        db.execute(setup["insert"].format(table=src_table))
        db.commit()

    try:
        src_conn = create_connection(
            f"it-src-{kind}",
            kind,
            {key: value for key, value in params.items() if key != "password"},
            password=params["password"],
            db_path=env["db"],
        )
        dst_conn = create_connection(
            f"it-dst-{kind}", "sqlite", {"file_path": str(dst_db)}, db_path=env["db"]
        )
        task = create_sync_task(
            name=f"it-{kind}-{suffix}",
            source={
                "connection_id": src_conn.id,
                "database": params.get("database"),
                "table": src_table,
            },
            target={"connection_id": dst_conn.id, "database": None, "table": "dst"},
            mode="upsert",
            key_columns=["id"],
            column_map={"id": "id", "name": "name", "score": "score"},
            db_path=env["db"],
        )

        # первый прогон: обе строки вставлены (P6.5)
        stats = run_sync(get_sync_task(task.id, db_path=env["db"]), env["pool"], db_path=env["db"])
        assert stats["status"] == "ok", stats
        assert stats["inserted"] == 2
        assert stats["failed"] == 0

        # второй прогон идемпотентен: обновление по ключу
        stats2 = run_sync(get_sync_task(task.id, db_path=env["db"]), env["pool"], db_path=env["db"])
        assert stats2["inserted"] == 0
        assert stats2["updated"] == 2

        check = sqlite3.connect(dst_db)
        try:
            rows = check.execute("SELECT id, name, score FROM dst ORDER BY id").fetchall()
        finally:
            check.close()
        assert len(rows) == 2
        assert rows[0][0] == 1 and rows[1][0] == 2

        # режим полной замены (P6.4)
        replace_task = create_sync_task(
            name=f"it-replace-{kind}-{suffix}",
            source={
                "connection_id": src_conn.id,
                "database": params.get("database"),
                "table": src_table,
            },
            target={"connection_id": dst_conn.id, "database": None, "table": "dst"},
            mode="replace",
            column_map={"id": "id", "name": "name", "score": "score"},
            db_path=env["db"],
        )
        stats3 = run_sync(
            get_sync_task(replace_task.id, db_path=env["db"]), env["pool"], db_path=env["db"]
        )
        assert stats3["status"] == "ok", stats3
        assert stats3["deleted"] == 2
        assert stats3["inserted"] == 2
    finally:
        try:
            with create_adapter(cfg) as db:
                db.execute(f"DROP TABLE {src_table}")
        except Exception:
            pass  # чистим по максимуму, сбой удаления не роняет тест
