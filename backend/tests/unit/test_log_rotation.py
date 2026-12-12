"""Тесты ротации журналов: архивация по месяцам, удаление архивов, лимит размера (P7.6)."""

import sqlite3
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.db.init_db import init_db
from app.services.audit import list_operation_log
from app.services.log_rotation import (
    enforce_db_size_limit,
    rotate_logs,
)


@pytest.fixture
def service_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Служебная БД со схемой на время теста."""
    db = tmp_path / "service.db"
    monkeypatch.setenv("DATABASE_PATH", str(db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    init_db()
    yield db
    get_settings.cache_clear()


def _seed_old_and_new(service_db: Path) -> None:
    """Старые записи января 2026 и свежие записи - в двух журналах."""
    with sqlite3.connect(service_db) as conn:
        conn.executescript(
            """
            INSERT INTO operation_log (ts, user, action, object) VALUES
                ('2026-01-15 10:00:00', 'alice', 'table_read', 'old.items'),
                ('2026-12-01 09:00:00', 'bob', 'table_write', 'main.items');
            INSERT INTO error_log (ts, user, source, message) VALUES
                ('2026-01-20 11:30:00', 'bob', 'tables.changes', 'старая ошибка'),
                ('2026-12-02 12:00:00', 'bob', 'monitor', 'свежая ошибка');
            """
        )
        conn.commit()


def test_rotate_archives_old_months(service_db: Path) -> None:
    _seed_old_and_new(service_db)
    result = rotate_logs(db_path=service_db)

    # Январь 2026 старше cutoff (сегодня 2026-12, retention 6 мес -> 2026-07-01)
    assert result["archived"]["operation_log"] == {"2026-01": 1}
    assert result["archived"]["error_log"] == {"2026-01": 1}
    assert result["archived_total"] == 2

    with sqlite3.connect(service_db) as conn:
        conn.row_factory = sqlite3.Row
        # Основные таблицы содержат только свежие записи
        assert conn.execute("SELECT COUNT(*) FROM operation_log").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM error_log").fetchone()[0] == 1
        # Архивные таблицы созданы по месяцу с той же структурой
        assert conn.execute("SELECT COUNT(*) FROM operation_log_202601").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM error_log_202601").fetchone()[0] == 1
        archived = conn.execute("SELECT user, action, object FROM operation_log_202601").fetchone()
        assert (archived["user"], archived["action"], archived["object"]) == (
            "alice",
            "table_read",
            "old.items",
        )

    # Свежие записи по-прежнему доступны через список журнала
    ops = list_operation_log(db_path=service_db)
    assert len(ops) == 1
    assert ops[0]["action"] == "table_write"


def test_rotate_drops_archives_older_than_retention(service_db: Path) -> None:
    _seed_old_and_new(service_db)
    with sqlite3.connect(service_db) as conn:
        # Готовые архивы: старый (под удаление) и свежий (остается)
        conn.execute("CREATE TABLE operation_log_202412 AS SELECT * FROM operation_log WHERE 0")
        conn.execute(
            "INSERT INTO operation_log_202412 (ts, action) VALUES ('2024-12-05 00:00:00', 'x')"
        )
        conn.execute("CREATE TABLE error_log_202605 AS SELECT * FROM error_log WHERE 0")
        conn.commit()

    result = rotate_logs(db_path=service_db)
    assert "operation_log_202412" in result["dropped_archives"]
    assert "error_log_202605" not in result["dropped_archives"]

    with sqlite3.connect(service_db) as conn:
        names = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert "operation_log_202412" not in names
        assert "error_log_202605" in names


def test_enforce_size_limit_drops_archives_first(service_db: Path) -> None:
    """При превышении лимита сначала удаляются архивы, основные журналы не трогаются."""
    payload = "x" * 700  # ~0.7 КБ на строку
    with sqlite3.connect(service_db) as conn:
        # Архив ~1.5 МБ и основной журнал ~0.3 МБ: суммарно больше лимита 1 МБ
        conn.execute("CREATE TABLE operation_log_202501 AS SELECT * FROM operation_log WHERE 0")
        conn.executemany(
            "INSERT INTO operation_log_202501 (ts, user, action, details) "
            "VALUES ('2025-01-01 00:00:00', 'load', 'bulk', ?)",
            [(payload,)] * 2200,
        )
        conn.executemany(
            "INSERT INTO operation_log (ts, user, action, details) "
            "VALUES ('2026-12-01 00:00:00', 'load', 'bulk', ?)",
            [(payload,)] * 450,
        )
        conn.commit()

    result = enforce_db_size_limit(db_path=service_db, max_db_size_mb=1)
    assert result["dropped_archives"] == ["operation_log_202501"]
    assert result["deleted_rows"] == 0  # основному журналу хватает места после архива
    assert result["vacuumed"] is True
    assert result["over_limit"] is False

    with sqlite3.connect(service_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM operation_log").fetchone()[0] == 450


def test_enforce_size_limit_deletes_oldest_months(service_db: Path) -> None:
    """Когда архивов нет, удаляются самые старые месяцы самих журналов."""
    payload = "x" * 700
    with sqlite3.connect(service_db) as conn:
        conn.executemany(
            "INSERT INTO operation_log (ts, user, action, details) "
            "VALUES ('2026-12-01 00:00:00', 'load', 'bulk', ?)",
            [(payload,)] * 2500,
        )
        conn.commit()

    result = enforce_db_size_limit(db_path=service_db, max_db_size_mb=1)
    assert result["deleted_rows"] > 0
    assert result["vacuumed"] is True

    with sqlite3.connect(service_db) as conn:
        # Все записи были в одном месяце - лимит нельзя выдержать без их удаления
        assert conn.execute("SELECT COUNT(*) FROM operation_log").fetchone()[0] == 0


def test_enforce_size_limit_disabled(service_db: Path) -> None:
    """Лимит 0 отключает контроль размера."""
    with sqlite3.connect(service_db) as conn:
        conn.execute(
            "INSERT INTO operation_log (ts, user, action) "
            "VALUES ('2026-12-01 00:00:00', 'a', 'bulk')"
        )
        conn.commit()
    result = enforce_db_size_limit(db_path=service_db, max_db_size_mb=0)
    assert result["over_limit"] is False
    assert result["vacuumed"] is False


def test_log_rotation_service_run_once(service_db: Path) -> None:
    """Фоновая служба выполняет ротацию через run_once (asyncio.to_thread)."""
    import asyncio

    _seed_old_and_new(service_db)
    from app.services.log_rotation import LogRotationService

    service = LogRotationService(interval_seconds=3600)
    result = asyncio.run(service.run_once())
    assert result["archived_total"] == 2
    with sqlite3.connect(service_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM operation_log").fetchone()[0] == 1


def test_rotation_covers_all_log_tables(service_db: Path) -> None:
    """Ротация затрагивает журналы с колонками времени из списка LOG_TABLES."""
    old_ts = "2026-01-15 00:00:00"
    with sqlite3.connect(service_db) as conn:
        conn.execute(
            "INSERT INTO query_history (ts, user, sql_text) VALUES (?, 'u', 'SELECT 1')",
            (old_ts,),
        )
        conn.execute("INSERT INTO ws_events (ts, payload) VALUES (?, '{}')", (old_ts,))
        conn.execute("INSERT INTO connections (name, kind, params) VALUES ('c1', 'sqlite', '{}')")
        conn.execute(
            "INSERT INTO access_metrics (ts, connection_id, operation, latency_ms) "
            "VALUES (?, 1, 'ping', 5)",
            (old_ts,),
        )
        conn.execute(
            "INSERT INTO server_status (connection_id, checked_at, status) " "VALUES (1, ?, 'up')",
            (old_ts,),
        )
        conn.commit()

    result = rotate_logs(db_path=service_db)
    # В этом тесте посеяны четыре журнала; operation_log/error_log проверяются
    # в test_rotate_archives_old_months
    seeded = ("query_history", "ws_events", "access_metrics", "server_status")
    for table in seeded:
        assert result["archived"].get(table), f"{table} не архивирован"
    # server_status хранит время в checked_at, архив создан по месяцу этой колонки
    with sqlite3.connect(service_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM server_status_202601").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM server_status").fetchone()[0] == 0
