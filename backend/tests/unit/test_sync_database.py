"""Тесты синхронизации баз целиком: план, создание таблиц, задачи, прогоны (P6.15)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.adapters.base import ColumnInfo, ReadOnlyViolationError
from app.db.init_db import apply_schema
from app.services.connections import create_connection
from app.services.pool import ConnectionPoolManager
from app.services.sync_database import (
    apply_database_sync,
    build_create_table_sql,
    plan_database_sync,
)

SRC_DDL = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    score REAL
);
INSERT INTO users (id, name, score) VALUES (1, 'Анна', 10.5), (2, 'Борис', NULL);

CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    total REAL NOT NULL DEFAULT 0
);
INSERT INTO orders (id, user_id, total) VALUES (1, 1, 100.0), (2, 2, 50.0);

CREATE TABLE logs (message TEXT, ts TEXT);
"""

DST_DDL = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    name TEXT
);
"""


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

    src_db = tmp_path / "src.db"
    src = sqlite3.connect(src_db)
    src.executescript(SRC_DDL)
    src.commit()
    src.close()

    dst_db = tmp_path / "dst.db"
    dst = sqlite3.connect(dst_db)
    dst.executescript(DST_DDL)
    dst.commit()
    dst.close()

    src_conn = create_connection("src", "sqlite", {"file_path": str(src_db)}, db_path=db_path)
    dst_conn = create_connection("dst", "sqlite", {"file_path": str(dst_db)}, db_path=db_path)
    return {
        "db": db_path,
        "src_db": src_db,
        "dst_db": dst_db,
        "src": src_conn,
        "dst": dst_conn,
        "pool": ConnectionPoolManager(),
    }


def _src_spec(env: dict) -> dict:
    return {"connection_id": env["src"].id, "database": None}


def _dst_spec(env: dict) -> dict:
    return {"connection_id": env["dst"].id, "database": None}


def _dst_tables(env: dict) -> set[str]:
    conn = sqlite3.connect(env["dst_db"])
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {row[0] for row in rows}
    finally:
        conn.close()


# ---------- План (P6.15) ----------


def test_plan_reports_missing_and_existing(env: dict) -> None:
    plan = plan_database_sync(_src_spec(env), _dst_spec(env), env["pool"], db_path=env["db"])
    assert plan["summary"] == {
        "tables": 3,
        "missing": 2,
        "existing": 1,
        "skipped": 0,
        "with_issues": 0,
    }
    by_name = {entry["table"]: entry for entry in plan["tables"]}
    assert by_name["users"]["status"] == "exists"
    assert by_name["users"]["missing_in_target"] == ["score"]
    assert by_name["users"]["mode"] == "upsert"
    assert by_name["users"]["key_columns"] == ["id"]
    assert by_name["orders"]["status"] == "missing"
    assert "CREATE TABLE" in by_name["orders"]["ddl"]
    assert 'PRIMARY KEY ("id")' in by_name["orders"]["ddl"]


def test_plan_falls_back_to_replace_without_primary_key(env: dict) -> None:
    plan = plan_database_sync(_src_spec(env), _dst_spec(env), env["pool"], db_path=env["db"])
    by_name = {entry["table"]: entry for entry in plan["tables"]}
    assert by_name["logs"]["status"] == "missing"
    assert by_name["logs"]["mode"] == "replace"
    assert by_name["logs"]["key_columns"] == []
    assert by_name["logs"]["issues"] == []
    assert any("replace" in note for note in by_name["logs"]["notes"])


def test_build_create_table_sql_rejects_dbf() -> None:
    column = ColumnInfo(name="id", data_type="INTEGER", nullable=False, primary_key=True)
    with pytest.raises(AppError) as err:
        build_create_table_sql("dbf", "target", [column], ["id"])
    assert err.value.code == "sync_structure_unsupported"


# ---------- Применение (P6.15) ----------


def test_apply_creates_tables_tasks_and_runs(env: dict) -> None:
    report = apply_database_sync(
        _src_spec(env),
        _dst_spec(env),
        env["pool"],
        db_path=env["db"],
        run=True,
    )
    assert report["kind"] == "database_sync"
    assert report["dry_run"] is False
    assert report["created_tables"] == ["logs", "orders"]
    assert len(report["tasks_created"]) == 3
    assert all(item["status"] == "ok" for item in report["runs"])

    conn = sqlite3.connect(env["dst_db"])
    try:
        users = conn.execute("SELECT id, name, score FROM users ORDER BY id").fetchall()
        assert users == [(1, "Анна", 10.5), (2, "Борис", None)]
        orders_count = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        assert orders_count == 2
        logs_count = conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0]
        assert logs_count == 0
    finally:
        conn.close()


def test_apply_dry_run_changes_nothing(env: dict) -> None:
    report = apply_database_sync(
        _src_spec(env),
        _dst_spec(env),
        env["pool"],
        db_path=env["db"],
        dry_run=True,
        run=True,
    )
    assert report["created_tables"] == []
    assert report["runs"] == []
    assert [item["table"] for item in report["would_create_tables"]] == ["logs", "orders"]
    assert len(report["would_create_tasks"]) == 3
    assert _dst_tables(env) == {"users"}


def test_apply_is_idempotent_and_reuses_tasks(env: dict) -> None:
    first = apply_database_sync(
        _src_spec(env), _dst_spec(env), env["pool"], db_path=env["db"], run=True
    )
    assert first["created_tables"] == ["logs", "orders"]

    second = apply_database_sync(
        _src_spec(env),
        _dst_spec(env),
        env["pool"],
        db_path=env["db"],
        run=True,
    )
    assert second["created_tables"] == []
    assert second["tasks_created"] == []
    assert len(second["tasks_reused"]) == 3
    assert all(item["status"] == "ok" for item in second["runs"])


def test_apply_blocked_for_read_only_target(env: dict) -> None:
    ro = create_connection(
        "ro",
        "sqlite",
        {"file_path": str(env["dst_db"])},
        read_only=True,
        db_path=env["db"],
    )
    with pytest.raises(ReadOnlyViolationError):
        apply_database_sync(
            _src_spec(env),
            {"connection_id": ro.id, "database": None},
            env["pool"],
            db_path=env["db"],
        )
    assert _dst_tables(env) == {"users"}


# ---------- Выбор таблиц для синхронизации (задача 21) ----------


def _add_mismatch_tables(env: dict) -> None:
    """Создает пару таблиц без общих колонок: 'broken' в плане получает
    замечание «нет общих колонок» и считается заблокированной."""
    src = sqlite3.connect(env["src_db"])
    try:
        src.execute("CREATE TABLE broken (b INTEGER PRIMARY KEY)")
        src.commit()
    finally:
        src.close()
    dst = sqlite3.connect(env["dst_db"])
    try:
        dst.execute("CREATE TABLE broken (a TEXT)")
        dst.commit()
    finally:
        dst.close()


def test_plan_selected_tables_only(env: dict) -> None:
    plan = plan_database_sync(
        _src_spec(env),
        _dst_spec(env),
        env["pool"],
        table_selection={"mode": "selected", "tables": ["USERS"]},
        db_path=env["db"],
    )
    assert [entry["table"] for entry in plan["tables"]] == ["users"]
    assert plan["table_selection"] == {"mode": "selected", "tables": ["users"]}
    assert plan["excluded_tables"] == ["logs", "orders"]
    assert plan["summary"]["tables"] == 1
    assert plan["summary"]["existing"] == 1


def test_plan_selected_unknown_table_raises(env: dict) -> None:
    with pytest.raises(AppError) as err:
        plan_database_sync(
            _src_spec(env),
            _dst_spec(env),
            env["pool"],
            table_selection={"mode": "selected", "tables": ["nope"]},
            db_path=env["db"],
        )
    assert err.value.code == "table_selection_unknown_tables"


def test_plan_selected_empty_list_raises(env: dict) -> None:
    with pytest.raises(AppError) as err:
        plan_database_sync(
            _src_spec(env),
            _dst_spec(env),
            env["pool"],
            table_selection={"mode": "selected", "tables": []},
            db_path=env["db"],
        )
    assert err.value.code == "table_selection_empty"


def test_plan_invalid_selection_mode_raises(env: dict) -> None:
    with pytest.raises(AppError) as err:
        plan_database_sync(
            _src_spec(env),
            _dst_spec(env),
            env["pool"],
            table_selection={"mode": "only_good"},
            db_path=env["db"],
        )
    assert err.value.code == "invalid_table_selection_mode"


def test_plan_all_mode_echoes_defaults(env: dict) -> None:
    plan = plan_database_sync(
        _src_spec(env),
        _dst_spec(env),
        env["pool"],
        table_selection={"mode": "all"},
        db_path=env["db"],
    )
    assert plan["table_selection"] == {"mode": "all", "tables": []}
    assert plan["excluded_tables"] == []
    assert plan["summary"]["tables"] == 3


def test_plan_except_blocked_excludes_issue_tables(env: dict) -> None:
    _add_mismatch_tables(env)
    plan_all = plan_database_sync(
        _src_spec(env), _dst_spec(env), env["pool"], db_path=env["db"]
    )
    assert plan_all["summary"]["tables"] == 4
    assert plan_all["summary"]["with_issues"] == 1
    plan = plan_database_sync(
        _src_spec(env),
        _dst_spec(env),
        env["pool"],
        table_selection={"mode": "except_blocked"},
        db_path=env["db"],
    )
    assert [entry["table"] for entry in plan["tables"]] == ["logs", "orders", "users"]
    assert plan["excluded_tables"] == ["broken"]
    assert plan["table_selection"] == {"mode": "except_blocked", "tables": []}
    assert plan["summary"]["with_issues"] == 0


def test_apply_selected_tables_only(env: dict) -> None:
    report = apply_database_sync(
        _src_spec(env),
        _dst_spec(env),
        env["pool"],
        table_selection={"mode": "selected", "tables": ["orders"]},
        run=True,
        db_path=env["db"],
    )
    assert report["created_tables"] == ["orders"]
    assert [item["table"] for item in report["tasks_created"]] == ["orders"]
    assert report["excluded_tables"] == ["logs", "users"]
    assert [item["table"] for item in report["runs"]] == ["orders"]
    # Таблицы вне выбора не создаются
    assert _dst_tables(env) == {"users", "orders"}


def test_apply_except_blocked_skips_blocked_tables(env: dict) -> None:
    _add_mismatch_tables(env)
    report = apply_database_sync(
        _src_spec(env),
        _dst_spec(env),
        env["pool"],
        table_selection={"mode": "except_blocked"},
        run=True,
        db_path=env["db"],
    )
    assert report["created_tables"] == ["logs", "orders"]
    assert report["excluded_tables"] == ["broken"]
    assert all(item["table"] != "broken" for item in report["tasks_created"])
    assert all(item["status"] == "ok" for item in report["runs"])
    # broken уже была в приемнике (создана тестом); новых таблиц нет
    assert _dst_tables(env) == {"users", "logs", "orders", "broken"}


def test_apply_selected_blocked_table_reported_skipped(env: dict) -> None:
    _add_mismatch_tables(env)
    report = apply_database_sync(
        _src_spec(env),
        _dst_spec(env),
        env["pool"],
        table_selection={"mode": "selected", "tables": ["broken"]},
        run=True,
        db_path=env["db"],
    )
    assert report["created_tables"] == []
    assert [item["table"] for item in report["tasks_skipped"]] == ["broken"]
    assert report["runs"] == []


def test_apply_dry_run_respects_selection(env: dict) -> None:
    report = apply_database_sync(
        _src_spec(env),
        _dst_spec(env),
        env["pool"],
        table_selection={"mode": "selected", "tables": ["logs"]},
        dry_run=True,
        run=True,
        db_path=env["db"],
    )
    assert [item["table"] for item in report["would_create_tables"]] == ["logs"]
    assert len(report["would_create_tasks"]) == 1
    assert _dst_tables(env) == {"users"}


def test_table_selection_model_requires_tables_for_selected_mode() -> None:
    from pydantic import ValidationError

    from app.models.sync import DatabaseSyncTableSelection

    assert DatabaseSyncTableSelection(mode="all").model_dump() == {
        "mode": "all",
        "tables": [],
    }
    with pytest.raises(ValidationError):
        DatabaseSyncTableSelection(mode="selected", tables=[])
    with pytest.raises(ValidationError):
        DatabaseSyncTableSelection(mode="selected", tables=["   "])
