"""Сервис истории SQL-запросов (query_history, P3.5)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from app.core.errors import AppError
from app.db.service_db import service_db_session

logger = logging.getLogger(__name__)
_ALLOWED_STATUSES = {"ok", "error", "cancelled"}


def record_query_history(
    *,
    user: str | None,
    connection_id: int | None,
    sql_text: str,
    duration_ms: int | None,
    row_count: int | None,
    status: str = "ok",
    db_path: Path | None = None,
) -> int | None:
    """Записывает выполненный запрос или сценарий в таблицу query_history."""
    safe_status = status if status in _ALLOWED_STATUSES else "error"
    try:
        with service_db_session(db_path) as conn:
            cur = conn.execute(
                "INSERT INTO query_history "
                "(user, connection_id, sql_text, duration_ms, row_count, status) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    user or "anonymous",
                    connection_id,
                    sql_text,
                    max(0, int(duration_ms)) if duration_ms is not None else None,
                    int(row_count) if row_count is not None else None,
                    safe_status,
                ),
            )
            return int(cur.lastrowid) if cur.lastrowid is not None else None
    except Exception:
        logger.warning(
            "Не удалось записать запрос в query_history (connection_id=%s)",
            connection_id,
            exc_info=True,
        )
        return None


def list_query_history(
    *,
    connection_id: int | None = None,
    user: str | None = None,
    status: str | None = None,
    limit: int = 100,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Возвращает последние записи истории запросов."""
    clauses: list[str] = []
    params: list[Any] = []
    if connection_id is not None:
        clauses.append("qh.connection_id = ?")
        params.append(connection_id)
    if user:
        clauses.append("qh.user = ?")
        params.append(user)
    if status:
        clauses.append("qh.status = ?")
        params.append(status)
    where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    safe_limit = max(1, min(limit, 500))
    params.append(safe_limit)
    with service_db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT qh.id, qh.ts, qh.user, qh.connection_id, "
            "c.name AS connection_name, qh.sql_text, qh.duration_ms, qh.row_count, qh.status "
            "FROM query_history qh "
            "LEFT JOIN connections c ON c.id = qh.connection_id "
            f"{where_sql}"
            "ORDER BY qh.id DESC LIMIT ?",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def get_query_history_entry(history_id: int, db_path: Path | None = None) -> dict[str, Any]:
    """Возвращает запись query_history по id или 404."""
    with service_db_session(db_path) as conn:
        row = conn.execute(
            "SELECT id, ts, user, connection_id, sql_text, duration_ms, row_count, status "
            "FROM query_history WHERE id = ?",
            (history_id,),
        ).fetchone()
    if row is None:
        raise AppError(
            code="history_not_found",
            message=f"Запись истории запросов id={history_id} не найдена",
            http_status=404,
        )
    return dict(row)
