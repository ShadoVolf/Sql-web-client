"""Сервис метрик времени обращения к БД (access_metrics, P1.7)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from typing import Any

from app.db.service_db import service_db_session

logger = logging.getLogger(__name__)


def record_access_metric(
    connection_id: int | None,
    operation: str,
    latency_ms: int,
    db_path: Path | None = None,
) -> None:
    """Сохраняет длительность операции с БД в таблицу access_metrics."""
    try:
        with service_db_session(db_path) as conn:
            conn.execute(
                "INSERT INTO access_metrics (connection_id, operation, latency_ms) "
                "VALUES (?, ?, ?)",
                (connection_id, operation, max(0, int(latency_ms))),
            )
    except Exception:
        logger.warning(
            "Не удалось записать метрику доступа (connection_id=%s, operation=%s)",
            connection_id,
            operation,
            exc_info=True,
        )


@contextmanager
def measure_access(
    connection_id: int | None,
    operation: str,
    db_path: Path | None = None,
) -> Iterator[None]:
    """Измеряет время выполнения операции с БД и записывает в access_metrics."""
    started = monotonic()
    try:
        yield
    finally:
        latency_ms = int((monotonic() - started) * 1000)
        record_access_metric(connection_id, operation, latency_ms, db_path=db_path)


def list_access_metrics(
    connection_id: int | None = None,
    limit: int = 100,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Возвращает последние записи access_metrics."""
    safe_limit = max(1, min(limit, 1000))
    with service_db_session(db_path) as conn:
        if connection_id is not None:
            rows = conn.execute(
                "SELECT id, connection_id, ts, operation, latency_ms "
                "FROM access_metrics WHERE connection_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (connection_id, safe_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, connection_id, ts, operation, latency_ms "
                "FROM access_metrics ORDER BY id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
    return [dict(row) for row in rows]


def get_metrics_summary(
    connection_id: int | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Возвращает агрегированную статистику задержек доступа к БД."""
    with service_db_session(db_path) as conn:
        if connection_id is not None:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, AVG(latency_ms) AS avg_ms, "
                "MIN(latency_ms) AS min_ms, MAX(latency_ms) AS max_ms "
                "FROM access_metrics WHERE connection_id = ?",
                (connection_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, AVG(latency_ms) AS avg_ms, "
                "MIN(latency_ms) AS min_ms, MAX(latency_ms) AS max_ms "
                "FROM access_metrics"
            ).fetchone()
    assert row is not None
    return {
        "count": int(row["cnt"] or 0),
        "avg_latency_ms": round(float(row["avg_ms"]), 2) if row["avg_ms"] is not None else 0.0,
        "min_latency_ms": int(row["min_ms"]) if row["min_ms"] is not None else 0,
        "max_latency_ms": int(row["max_ms"]) if row["max_ms"] is not None else 0,
    }
