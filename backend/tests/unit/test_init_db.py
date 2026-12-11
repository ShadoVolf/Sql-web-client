"""Проверка автоинициализации служебной БД и миграций."""

import sqlite3

import pytest

from app.core.config import get_settings
from app.db.init_db import apply_schema

EXPECTED_TABLES = {
    "users",
    "connections",
    "operation_log",
    "error_log",
    "query_history",
    "jobs",
    "job_runs",
    "sync_tasks",
    "sync_runs",
    "sync_details",
    "server_status",
    "access_metrics",
}

# Базовая схема для имитации старой установки (без users и прочего - только
# таблицы, участвующие в миграциях)
_MIN_SCHEMA = """
CREATE TABLE sync_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    mode TEXT NOT NULL,
    key_columns TEXT NOT NULL DEFAULT '[]',
    column_map TEXT NOT NULL DEFAULT '{}',
    auto_add_columns INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def _apply_min_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_MIN_SCHEMA)


def test_apply_schema_creates_all_tables() -> None:
    conn = sqlite3.connect(":memory:")
    apply_schema(conn)
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    tables = {row[0] for row in rows}
    assert EXPECTED_TABLES <= tables


def test_apply_schema_is_idempotent() -> None:
    conn = sqlite3.connect(":memory:")
    apply_schema(conn)
    apply_schema(conn)  # повторный запуск не должен падать


def _sqlite_master_sql(conn: sqlite3.Connection, table: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return str(row[0] or "") if row else ""


class TestRepairSyncDetailsLegacyFk:
    """Ремонт висячей ссылки sync_details -> sync_runs_legacy (баг 1.9).

    Миграция 1.9 переименовывала sync_runs в sync_runs_legacy; SQLite
    переписывал FK sync_details на REFERENCES sync_runs_legacy, после чего
    DELETE/INSERT в sync_details падали с «no such table: main.sync_runs_legacy».
    """

    def _broken_db(self, conn: sqlite3.Connection) -> None:
        """Воспроизводит состояние БД после миграции 1.9."""
        _apply_min_schema(conn)
        conn.executescript(
            """
            CREATE TABLE sync_runs (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                sync_task_id  INTEGER NOT NULL REFERENCES sync_tasks (id) ON DELETE CASCADE,
                started_at    TEXT    NOT NULL DEFAULT (datetime('now')),
                finished_at   TEXT,
                mode          TEXT    NOT NULL,
                status        TEXT    NOT NULL DEFAULT 'running'
                              CHECK (status IN ('running', 'ok', 'error', 'dry_run', 'stopped')),
                message       TEXT,
                stats         TEXT
            );
            CREATE TABLE sync_details (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                sync_run_id INTEGER NOT NULL REFERENCES sync_runs_legacy (id) ON DELETE CASCADE,
                ts          TEXT    NOT NULL DEFAULT (datetime('now')),
                level       TEXT    NOT NULL DEFAULT 'info' CHECK (level IN ('info', 'warning', 'error')),
                row_key     TEXT,
                action      TEXT,
                message     TEXT
            );
            INSERT INTO sync_tasks (name, source, target, mode)
                VALUES ('task', '{}', '{}', 'replace');
            INSERT INTO sync_runs (sync_task_id, mode, status, message)
                VALUES (1, 'replace', 'ok', 'прошлый прогон');
            INSERT INTO sync_details (sync_run_id, level, row_key, action, message)
                VALUES (1, 'info', '1', 'insert', 'строка 1');
            """
        )
        conn.commit()

    def test_repair_restores_reference_and_data(self, tmp_path) -> None:
        db_path = tmp_path / "broken.db"
        conn = sqlite3.connect(db_path)
        try:
            self._broken_db(conn)
        finally:
            conn.close()

        monkeypatched = pytest.MonkeyPatch()
        monkeypatched.setenv("DATABASE_PATH", str(db_path))
        get_settings.cache_clear()
        try:
            conn = sqlite3.connect(db_path)
            conn.execute("PRAGMA foreign_keys=ON")
            apply_schema(conn)
            conn.commit()
            # ссылка восстановлена
            sql = _sqlite_master_sql(conn, "sync_details")
            assert "sync_runs_legacy" not in sql
            assert "REFERENCES sync_runs" in sql.replace("sync_runs_legacy", "")
            # данные сохранены
            rows = conn.execute("SELECT id, sync_run_id, message FROM sync_details").fetchall()
            assert len(rows) == 1
            assert rows[0][2] == "строка 1"
            # DELETE работает (раньше падал OperationalError)
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("DELETE FROM sync_details WHERE sync_run_id = 1")
            conn.commit()
            assert conn.execute("SELECT COUNT(*) FROM sync_details").fetchone()[0] == 0
            conn.close()
        finally:
            monkeypatched.undo()
            get_settings.cache_clear()

    def test_repair_preserves_indexes(self, tmp_path) -> None:
        db_path = tmp_path / "broken.db"
        conn = sqlite3.connect(db_path)
        try:
            self._broken_db(conn)
        finally:
            conn.close()

        monkeypatched = pytest.MonkeyPatch()
        monkeypatched.setenv("DATABASE_PATH", str(db_path))
        get_settings.cache_clear()
        try:
            conn = sqlite3.connect(db_path)
            conn.execute("PRAGMA foreign_keys=ON")
            apply_schema(conn)
            conn.commit()
            indexes = {
                row[1]
                for row in conn.execute("PRAGMA index_list('sync_details')").fetchall()
            }
            assert "idx_sync_details_run" in indexes
            assert "idx_sync_details_ts" in indexes
            conn.close()
        finally:
            monkeypatched.undo()
            get_settings.cache_clear()

    def test_leftover_legacy_table_is_merged(self, tmp_path) -> None:
        """sync_runs отсутствует, sync_runs_legacy осталась - данные переносятся."""
        db_path = tmp_path / "legacy.db"
        conn = sqlite3.connect(db_path)
        try:
            _apply_min_schema(conn)
            conn.executescript(
                """
                CREATE TABLE sync_runs_legacy (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    sync_task_id  INTEGER NOT NULL REFERENCES sync_tasks (id) ON DELETE CASCADE,
                    started_at    TEXT    NOT NULL DEFAULT (datetime('now')),
                    finished_at   TEXT,
                    mode          TEXT    NOT NULL,
                    status        TEXT    NOT NULL DEFAULT 'running',
                    message       TEXT,
                    stats         TEXT
                );
                INSERT INTO sync_tasks (name, source, target, mode)
                    VALUES ('task', '{}', '{}', 'replace');
                INSERT INTO sync_runs_legacy (sync_task_id, mode, status, message)
                    VALUES (1, 'replace', 'error', 'из legacy');
                """
            )
            conn.commit()
        finally:
            conn.close()

        monkeypatched = pytest.MonkeyPatch()
        monkeypatched.setenv("DATABASE_PATH", str(db_path))
        get_settings.cache_clear()
        try:
            conn = sqlite3.connect(db_path)
            conn.execute("PRAGMA foreign_keys=ON")
            apply_schema(conn)
            conn.commit()
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            assert "sync_runs_legacy" not in tables
            assert "sync_runs" in tables
            row = conn.execute(
                "SELECT status, message FROM sync_runs WHERE id = 1"
            ).fetchone()
            assert row == ("error", "из legacy")
            conn.close()
        finally:
            monkeypatched.undo()
            get_settings.cache_clear()


class TestJobsTypeCrossSync:
    """Миграция jobs: CHECK допускает тип cross_sync (Этап 14)."""

    def test_old_jobs_check_is_rebuilt(self, tmp_path) -> None:
        db_path = tmp_path / "jobs.db"
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE jobs (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    name           TEXT    NOT NULL UNIQUE,
                    enabled        INTEGER NOT NULL DEFAULT 1,
                    type           TEXT    NOT NULL CHECK (type IN ('query', 'script', 'sync')),
                    connection_id  INTEGER,
                    payload        TEXT    NOT NULL DEFAULT '{}',
                    schedule_type  TEXT    NOT NULL CHECK (schedule_type IN ('once', 'cron', 'interval')),
                    schedule_value TEXT    NOT NULL,
                    next_run       TEXT,
                    created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE job_runs (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id      INTEGER NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
                    started_at  TEXT    NOT NULL DEFAULT (datetime('now')),
                    finished_at TEXT,
                    status      TEXT    NOT NULL DEFAULT 'running'
                                CHECK (status IN ('running', 'ok', 'error', 'cancelled')),
                    message     TEXT,
                    stats       TEXT
                );
                INSERT INTO jobs (name, type, payload, schedule_type, schedule_value)
                    VALUES ('ночной запрос', 'query', '{"sql": "SELECT 1"}', 'cron', '0 3 * * *');
                INSERT INTO job_runs (job_id, status, message) VALUES (1, 'ok', 'прошлый запуск');
                """
            )
            conn.commit()
        finally:
            conn.close()

        monkeypatched = pytest.MonkeyPatch()
        monkeypatched.setenv("DATABASE_PATH", str(db_path))
        get_settings.cache_clear()
        try:
            conn = sqlite3.connect(db_path)
            conn.execute("PRAGMA foreign_keys=ON")
            apply_schema(conn)
            conn.commit()
            # данные сохранены, FK job_runs работает
            jobs = conn.execute("SELECT id, name, type FROM jobs").fetchall()
            assert jobs == [(1, "ночной запрос", "query")]
            runs = conn.execute("SELECT job_id, message FROM job_runs").fetchall()
            assert runs == [(1, "прошлый запуск")]
            # задание нового типа вставляется
            conn.execute(
                "INSERT INTO jobs (name, type, payload, schedule_type, schedule_value) "
                "VALUES ('кросс', 'cross_sync', '{}', 'cron', '0 4 * * *')"
            )
            conn.commit()
            assert (
                conn.execute("SELECT COUNT(*) FROM jobs WHERE type='cross_sync'").fetchone()[0]
                == 1
            )
            conn.close()
        finally:
            monkeypatched.undo()
            get_settings.cache_clear()

    def test_fresh_schema_accepts_cross_sync(self) -> None:
        conn = sqlite3.connect(":memory:")
        apply_schema(conn)
        conn.execute(
            "INSERT INTO jobs (name, type, payload, schedule_type, schedule_value) "
            "VALUES ('кросс', 'cross_sync', '{}', 'interval', '3600')"
        )
        conn.commit()
        assert (
            conn.execute("SELECT COUNT(*) FROM jobs WHERE type='cross_sync'").fetchone()[0] == 1
        )
