"""Агрегированные метрики дашборда мониторинга (P7.3).

Собирает в один ответ: статусы серверов БД, среднее и максимальное время
доступа по подключениям (за сутки и всего), статистику заданий и синхронизаций,
последние ошибки. Источники - таблицы server_status, access_metrics, jobs,
job_runs, sync_tasks, sync_runs, error_log служебной БД.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.db.service_db import service_db_session

_RECENT_ERRORS_LIMIT = 10


def _server_rows(conn: Any) -> list[dict[str, Any]]:
    """Последний статус каждого подключения вместе с его именем и типом."""
    rows = conn.execute(
        """
        SELECT c.id AS connection_id, c.name, c.kind, c.read_only,
               s.checked_at, s.status, s.latency_ms, s.error
        FROM connections c
        LEFT JOIN (
            SELECT connection_id, MAX(id) AS max_id
            FROM server_status
            GROUP BY connection_id
        ) latest ON latest.connection_id = c.id
        LEFT JOIN server_status s ON s.id = latest.max_id
        ORDER BY c.name
        """
    ).fetchall()
    return [dict(row) for row in rows]


def _access_time_rows(conn: Any) -> list[dict[str, Any]]:
    """Среднее и максимальное время доступа по подключениям: за сутки и всего."""
    rows = conn.execute(
        """
        SELECT c.id AS connection_id, c.name, c.kind,
               COALESCE(d24.cnt, 0) AS cnt_24h,
               COALESCE(d24.avg_ms, 0) AS avg_ms_24h,
               COALESCE(d24.max_ms, 0) AS max_ms_24h,
               COALESCE(total.cnt, 0) AS cnt_total,
               COALESCE(total.avg_ms, 0) AS avg_ms_total,
               COALESCE(total.max_ms, 0) AS max_ms_total
        FROM connections c
        LEFT JOIN (
            SELECT connection_id, COUNT(*) AS cnt,
                   ROUND(AVG(latency_ms), 1) AS avg_ms, MAX(latency_ms) AS max_ms
            FROM access_metrics
            WHERE ts >= datetime('now', '-24 hours')
            GROUP BY connection_id
        ) d24 ON d24.connection_id = c.id
        LEFT JOIN (
            SELECT connection_id, COUNT(*) AS cnt,
                   ROUND(AVG(latency_ms), 1) AS avg_ms, MAX(latency_ms) AS max_ms
            FROM access_metrics
            GROUP BY connection_id
        ) total ON total.connection_id = c.id
        ORDER BY c.name
        """
    ).fetchall()
    return [dict(row) for row in rows]


def _status_counts(conn: Any, table: str, ts_column: str, window: bool = False) -> dict[str, int]:
    """Число записей таблицы прогонов по статусу (все время / за сутки)."""
    where = f"WHERE {ts_column} >= datetime('now', '-24 hours')" if window else ""
    rows = conn.execute(
        f"SELECT status, COUNT(*) AS cnt FROM {table} {where} GROUP BY status"
    ).fetchall()
    return {str(row["status"]): int(row["cnt"]) for row in rows}


def _jobs_stats(conn: Any) -> dict[str, Any]:
    """Статистика заданий: всего, по расписанию включено, прогоны за сутки и всего."""
    total_row = conn.execute(
        "SELECT COUNT(*) AS cnt, "
        "SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS enabled_cnt, "
        "SUM(CASE WHEN type = 'sync' THEN 1 ELSE 0 END) AS sync_cnt "
        "FROM jobs"
    ).fetchone()
    assert total_row is not None
    return {
        "jobs_total": int(total_row["cnt"] or 0),
        "jobs_enabled": int(total_row["enabled_cnt"] or 0),
        "jobs_sync_type": int(total_row["sync_cnt"] or 0),
        "runs_24h": _status_counts(conn, "job_runs", "started_at", window=True),
        "runs_total": _status_counts(conn, "job_runs", "started_at"),
    }


def _sync_stats(conn: Any) -> dict[str, Any]:
    """Статистика синхронизаций: задачи, прогоны за сутки и всего, средняя длительность."""
    total_row = conn.execute(
        "SELECT COUNT(*) AS cnt, "
        "SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS enabled_cnt "
        "FROM sync_tasks"
    ).fetchone()
    assert total_row is not None
    duration_row = conn.execute(
        "SELECT ROUND(AVG((julianday(finished_at) - julianday(started_at)) * 86400), 1) AS avg_sec "
        "FROM sync_runs WHERE finished_at IS NOT NULL AND started_at IS NOT NULL"
    ).fetchone()
    assert duration_row is not None
    return {
        "tasks_total": int(total_row["cnt"] or 0),
        "tasks_enabled": int(total_row["enabled_cnt"] or 0),
        "runs_24h": _status_counts(conn, "sync_runs", "started_at", window=True),
        "runs_total": _status_counts(conn, "sync_runs", "started_at"),
        "avg_duration_sec": float(duration_row["avg_sec"] or 0),
    }


def _recent_errors(conn: Any) -> list[dict[str, Any]]:
    """Последние ошибки из error_log с именами подключений."""
    rows = conn.execute(
        """
        SELECT e.id, e.ts, e.user, e.connection_id, c.name AS connection_name,
               e.source, e.error_code, e.message
        FROM error_log e
        LEFT JOIN connections c ON c.id = e.connection_id
        ORDER BY e.id DESC LIMIT ?
        """,
        (_RECENT_ERRORS_LIMIT,),
    ).fetchall()
    return [dict(row) for row in rows]


def _operations_summary(conn: Any) -> dict[str, Any]:
    """Сводка операций за сутки: всего и топ действий."""
    total_row = conn.execute(
        "SELECT COUNT(*) AS cnt, "
        "SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS errors_cnt "
        "FROM operation_log WHERE ts >= datetime('now', '-24 hours')"
    ).fetchone()
    assert total_row is not None
    top_rows = conn.execute(
        "SELECT action, COUNT(*) AS cnt FROM operation_log "
        "WHERE ts >= datetime('now', '-24 hours') "
        "GROUP BY action ORDER BY cnt DESC LIMIT 8"
    ).fetchall()
    return {
        "operations_24h": int(total_row["cnt"] or 0),
        "operations_24h_errors": int(total_row["errors_cnt"] or 0),
        "top_actions_24h": [
            {"action": str(row["action"]), "count": int(row["cnt"])} for row in top_rows
        ],
    }


def get_dashboard_data(db_path: Path | None = None) -> dict[str, Any]:
    """Собирает все метрики дашборда одним запросом к служебной БД."""
    with service_db_session(db_path) as conn:
        servers = _server_rows(conn)
        access_time = _access_time_rows(conn)
        jobs = _jobs_stats(conn)
        syncs = _sync_stats(conn)
        recent_errors = _recent_errors(conn)
        operations = _operations_summary(conn)
        servers_up = sum(1 for s in servers if s["status"] == "up")
        servers_down = sum(1 for s in servers if s["status"] == "down")
        servers_unknown = sum(1 for s in servers if s["status"] is None)
    return {
        "servers": {
            "total": len(servers),
            "up": servers_up,
            "down": servers_down,
            "unknown": servers_unknown,
            "items": servers,
        },
        "access_time": access_time,
        "jobs": jobs,
        "syncs": syncs,
        "recent_errors": recent_errors,
        "operations": operations,
    }
