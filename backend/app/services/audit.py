"""Единый сервис журналирования операций и ошибок (operation_log, error_log, P2.8)."""

from __future__ import annotations

import json
import logging
import traceback
from pathlib import Path
from typing import Any

from fastapi import Request

from app.db.service_db import service_db_session

logger = logging.getLogger(__name__)


def resolve_request_user(request: Request) -> str:
    """Определяет имя пользователя из состояния запроса (Этап 8) или заголовка X-User."""
    state_user = getattr(request.state, "user", None)
    if isinstance(state_user, str) and state_user.strip():
        return state_user.strip()
    if hasattr(state_user, "login") and getattr(state_user, "login", ""):
        return str(state_user.login)
    header_user = request.headers.get("X-User", "").strip()
    return header_user or "anonymous"


def format_object_name(table: str, database: str | None = None) -> str:
    return f"{database}.{table}" if database else table


def log_operation(
    *,
    user: str | None,
    connection_id: int | None,
    action: str,
    object_name: str | None = None,
    details: dict[str, Any] | str | None = None,
    rows_affected: int | None = None,
    duration_ms: int | None = None,
    db_path: Path | None = None,
) -> None:
    """Записывает успешную операцию в operation_log."""
    details_text = json.dumps(details, ensure_ascii=False) if isinstance(details, dict) else details
    try:
        with service_db_session(db_path) as conn:
            conn.execute(
                "INSERT INTO operation_log "
                "(user, connection_id, action, object, details, rows_affected, duration_ms, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'ok')",
                (
                    user or "anonymous",
                    connection_id,
                    action,
                    object_name,
                    details_text,
                    rows_affected,
                    max(0, int(duration_ms)) if duration_ms is not None else None,
                ),
            )
    except Exception:
        logger.warning(
            "Не удалось записать событие в operation_log (action=%s, connection_id=%s)",
            action,
            connection_id,
            exc_info=True,
        )


def log_error(
    *,
    user: str | None,
    connection_id: int | None,
    source: str,
    message: str,
    error_code: str | None = None,
    exc: BaseException | None = None,
    context: dict[str, Any] | str | None = None,
    db_path: Path | None = None,
) -> None:
    """Записывает ошибку только в error_log."""
    stack = (
        "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        if exc is not None
        else None
    )
    context_text = json.dumps(context, ensure_ascii=False) if isinstance(context, dict) else context
    try:
        with service_db_session(db_path) as conn:
            conn.execute(
                "INSERT INTO error_log "
                "(user, connection_id, source, error_code, message, stack, context) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    user or "anonymous",
                    connection_id,
                    source,
                    error_code,
                    message,
                    stack,
                    context_text,
                ),
            )
    except Exception:
        logger.warning(
            "Не удалось записать ошибку в error_log (source=%s, connection_id=%s)",
            source,
            connection_id,
            exc_info=True,
        )


def list_operation_log(
    *,
    connection_id: int | None = None,
    action: str | None = None,
    limit: int = 100,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Возвращает последние записи журнала операций."""
    clauses: list[str] = []
    params: list[Any] = []
    if connection_id is not None:
        clauses.append("connection_id = ?")
        params.append(connection_id)
    if action:
        clauses.append("action = ?")
        params.append(action)
    where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    safe_limit = max(1, min(limit, 500))
    params.append(safe_limit)
    with service_db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT id, ts, user, connection_id, action, object, details, "
            "rows_affected, duration_ms, status "
            f"FROM operation_log {where_sql}"
            "ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def list_error_log(
    *,
    connection_id: int | None = None,
    limit: int = 100,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Возвращает последние записи журнала ошибок."""
    safe_limit = max(1, min(limit, 500))
    with service_db_session(db_path) as conn:
        if connection_id is not None:
            rows = conn.execute(
                "SELECT id, ts, user, connection_id, source, error_code, message, stack, context "
                "FROM error_log WHERE connection_id = ? ORDER BY id DESC LIMIT ?",
                (connection_id, safe_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, ts, user, connection_id, source, error_code, message, stack, context "
                "FROM error_log ORDER BY id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
    return [dict(row) for row in rows]
