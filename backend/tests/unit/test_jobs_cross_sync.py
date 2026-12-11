"""Тесты задания планировщика типа cross_sync (Этап 14).

Валидация payload, создание задания через API и выполнение по расписанию
на паре SQLite -> SQLite (движок универсален, как в test_cross_sync.py).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.init_db import apply_schema
from app.services.connections import create_connection
from app.services.jobs import create_job, validate_job_payload
from app.services.pool import ConnectionPoolManager

CROSS_PAYLOAD = {
    "source": {"connection_id": 1},
    "target": {"connection_id": 2},
    "tables": ["items"],
    "mode": "addrows",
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

    src_db = tmp_path / "src.db"
    src = sqlite3.connect(src_db)
    src.executescript(
        "CREATE TABLE items (id INTEGER PRIMARY KEY, title TEXT);"
        "INSERT INTO items VALUES (1, 'a'), (2, 'b');"
    )
    src.commit()
    src.close()

    dst_db = tmp_path / "dst.db"
    dst = sqlite3.connect(dst_db)
    dst.close()

    src_conn = create_connection("src", "sqlite", {"file_path": str(src_db)}, db_path=db_path)
    dst_conn = create_connection("dst", "sqlite", {"file_path": str(dst_db)}, db_path=db_path)
    return {
        "db": db_path,
        "dst_db": str(dst_db),
        "src": src_conn,
        "dst": dst_conn,
        "pool": ConnectionPoolManager(),
        "payload": {
            "source": {"connection_id": src_conn.id},
            "target": {"connection_id": dst_conn.id},
            "tables": ["items"],
            "mode": "full",
        },
    }


# ---------- validate_job_payload ----------


def test_cross_sync_payload_accepted(env: dict) -> None:
    normalized = validate_job_payload("cross_sync", env["payload"])
    assert normalized["mode"] == "full"
    assert normalized["tables"] == ["items"]
    assert normalized["stop_on_error"] is False


def test_cross_sync_payload_requires_connections() -> None:
    with pytest.raises(AppError) as exc_info:
        validate_job_payload("cross_sync", {"tables": ["t"]})
    assert exc_info.value.code == "invalid_job_payload"


def test_cross_sync_payload_requires_tables(env: dict) -> None:
    payload = {**env["payload"], "tables": []}
    with pytest.raises(AppError):
        validate_job_payload("cross_sync", payload)


def test_cross_sync_payload_rejects_unknown_keys(env: dict) -> None:
    payload = {**env["payload"], "extra": 1}
    with pytest.raises(AppError) as exc_info:
        validate_job_payload("cross_sync", payload)
    assert "extra" in exc_info.value.message


def test_cross_sync_payload_rejects_unknown_mode(env: dict) -> None:
    payload = {**env["payload"], "mode": "wrong"}
    with pytest.raises(AppError):
        validate_job_payload("cross_sync", payload)


def test_cross_sync_payload_lot_rk_only_for_lotrk(env: dict) -> None:
    payload = {**env["payload"], "mode": "lot_rk", "tables": ["items"]}
    with pytest.raises(AppError) as exc_info:
        validate_job_payload("cross_sync", payload)
    assert "LotRK" in exc_info.value.message

    pair_payload = {
        **env["payload"],
        "mode": "lot_rk",
        "tables": [{"source": "LotRK", "target": "ИзвещенияЗаказыНомераИзделий"}],
    }
    normalized = validate_job_payload("cross_sync", pair_payload)
    assert normalized["mode"] == "lot_rk"


# ---------- create_job + журнал ----------


def test_create_cross_sync_job(env: dict) -> None:
    job = create_job(
        name="ночной перенос MSSQL-MySQL",
        type="cross_sync",
        connection_id=None,
        payload=env["payload"],
        schedule_type="cron",
        schedule_value="0 3 * * *",
        db_path=env["db"],
    )
    assert job.type == "cross_sync"
    assert job.payload["source"]["connection_id"] == env["src"].id
    assert job.next_run  # вычислен по cron


# ---------- выполнение по расписанию ----------


def test_execute_job_payload_cross_sync(env: dict) -> None:
    from app.services.job_runner import execute_job_payload
    from app.services.jobs import get_job

    create_job(
        name="кросс-синхронизация",
        type="cross_sync",
        connection_id=None,
        payload=env["payload"],
        schedule_type="interval",
        schedule_value="3600",
        db_path=env["db"],
    )
    job = get_job(1, env["db"])
    stats = execute_job_payload(job, env["pool"], env["db"])
    assert stats["kind"] == "cross_sync_job"
    assert stats["status"] == "ok"
    assert stats["tables_ok"] == 1

    # данные перенесены в приемник
    dst = sqlite3.connect(env["dst_db"])
    try:
        rows = dst.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    finally:
        dst.close()
    assert rows == 2

    # прогон каждой таблицы - отдельная запись cross_sync_runs
    from app.services.cross_sync import list_cross_runs

    runs = list_cross_runs(limit=10, db_path=env["db"])
    assert len(runs) == 1
    assert runs[0]["mode"] == "full"
    assert runs[0]["source_table"] == "items"
