"""Тесты CRUD задач синхронизации и валидации параметров (P6.1)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.init_db import apply_schema
from app.services.connections import create_connection
from app.services.sync_tasks import (
    create_sync_task,
    delete_sync_task,
    get_sync_task,
    list_sync_tasks,
    set_sync_task_enabled,
    update_sync_task,
)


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
    src = create_connection(
        "src", "sqlite", {"file_path": str(tmp_path / "src.db")}, db_path=db_path
    )
    dst = create_connection(
        "dst", "sqlite", {"file_path": str(tmp_path / "dst.db")}, db_path=db_path
    )
    return {"db": db_path, "src": src, "dst": dst}


def _spec(connection_id: int, table: str = "users", database: str | None = None) -> dict:
    return {"connection_id": connection_id, "database": database, "table": table}


def _make_task(env: dict, **overrides) -> object:
    params = {
        "name": "test-sync",
        "source": _spec(env["src"].id),
        "target": _spec(env["dst"].id, table="clients"),
        "mode": "upsert",
        "key_columns": ["id"],
        "db_path": env["db"],
    }
    params.update(overrides)
    return create_sync_task(**params)


def test_create_and_get_roundtrip(env: dict) -> None:
    task = _make_task(
        env,
        options={"batch_size": 100, "change_detection": "mod_column", "mod_column": "updated_at"},
    )
    assert task.id > 0
    assert task.source == {"connection_id": env["src"].id, "database": None, "table": "users"}
    assert task.mode == "upsert"
    assert task.key_columns == ["id"]
    assert task.options["batch_size"] == 100
    assert task.options["change_detection"] == "mod_column"
    assert task.options["mod_column"] == "updated_at"

    loaded = get_sync_task(task.id, db_path=env["db"])
    assert loaded.name == "test-sync"
    assert loaded.target["table"] == "clients"


def test_duplicate_name_conflict(env: dict) -> None:
    _make_task(env)
    with pytest.raises(AppError) as err:
        _make_task(env)
    assert err.value.code == "sync_task_already_exists"


@pytest.mark.parametrize("mode", ["upsert", "insert_missing", "track_changes"])
def test_keyed_modes_require_keys(env: dict, mode: str) -> None:
    with pytest.raises(AppError) as err:
        _make_task(env, mode=mode, key_columns=[])
    assert err.value.code == "sync_keys_required"


def test_replace_mode_allows_no_keys(env: dict) -> None:
    task = _make_task(env, mode="replace", key_columns=[])
    assert task.mode == "replace"


def test_invalid_mode_rejected(env: dict) -> None:
    with pytest.raises(AppError) as err:
        _make_task(env, mode="mirror")
    assert err.value.code == "invalid_sync_mode"


def test_same_table_rejected(env: dict) -> None:
    with pytest.raises(AppError) as err:
        _make_task(env, source=_spec(env["src"].id), target=_spec(env["src"].id))
    assert err.value.code == "invalid_sync_endpoints"


def test_unknown_connection_rejected(env: dict) -> None:
    with pytest.raises(AppError) as err:
        _make_task(env, source=_spec(99999))
    assert err.value.code == "connection_not_found"


def test_bad_options_rejected(env: dict) -> None:
    with pytest.raises(AppError):
        _make_task(env, options={"batch_size": 0})
    with pytest.raises(AppError):
        _make_task(env, options={"change_detection": "mod_column", "mod_column": None})
    with pytest.raises(AppError):
        _make_task(env, options={"change_detection": "wrong"})


def test_update_partial_and_enabled(env: dict) -> None:
    task = _make_task(env)
    updated = update_sync_task(task.id, name="renamed", mode="insert_missing", db_path=env["db"])
    assert updated.name == "renamed"
    assert updated.mode == "insert_missing"

    off = set_sync_task_enabled(task.id, False, db_path=env["db"])
    assert off.enabled is False
    on = set_sync_task_enabled(task.id, True, db_path=env["db"])
    assert on.enabled is True


def test_update_validates_new_fields(env: dict) -> None:
    task = _make_task(env)
    with pytest.raises(AppError) as err:
        update_sync_task(task.id, mode="insert_missing", key_columns=[], db_path=env["db"])
    assert err.value.code == "sync_keys_required"


def test_delete_removes_task(env: dict) -> None:
    task = _make_task(env)
    delete_sync_task(task.id, db_path=env["db"])
    with pytest.raises(AppError) as err:
        get_sync_task(task.id, db_path=env["db"])
    assert err.value.code == "sync_task_not_found"


def test_list_orders_by_id(env: dict) -> None:
    first = _make_task(env, name="one")
    second = _make_task(env, name="two")
    names = [task.name for task in list_sync_tasks(db_path=env["db"])]
    assert names[:2] == [first.name, second.name]


def test_column_map_validation(env: dict) -> None:
    with pytest.raises(AppError) as err:
        _make_task(env, column_map={"id": "id", "": "x"})
    assert err.value.code == "invalid_column_map"
    with pytest.raises(AppError):
        _make_task(env, column_map={"id": "  "})
