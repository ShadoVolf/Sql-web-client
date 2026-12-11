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
    status: str = "ok",
    db_path: Path | None = None,
) -> None:
    """Записывает успешную операцию в operation_log.

    status='error' используется для операций, завершившихся известной ошибкой,
    но не попавших в error_log (например, проверка связи с недоступным сервером).
    """
    details_text = json.dumps(details, ensure_ascii=False) if isinstance(details, dict) else details
    try:
        with service_db_session(db_path) as conn:
            conn.execute(
                "INSERT INTO operation_log "
                "(user, connection_id, action, object, details, rows_affected, duration_ms, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    user or "anonymous",
                    connection_id,
                    action,
                    object_name,
                    details_text,
                    rows_affected,
                    max(0, int(duration_ms)) if duration_ms is not None else None,
                    status if status in ("ok", "error") else "ok",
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
    # Rocket.Chat (Этап 12): сообщение об ошибке по типу (категории). Тип
    # берется из source (sync.run -> 'sync'), интеграция сама фильтрует по
    # enabled/min_level/categories и никогда не поднимает исключений.
    _notify_alert(source, message, error_code=error_code, context=context)


def _notify_alert(
    source: str,
    message: str,
    *,
    error_code: str | None = None,
    context: dict[str, Any] | str | None = None,
) -> None:
    """Пересылает ошибку в Rocket.Chat (fire-and-forget, без исключений)."""
    try:
        from app.services.alerts import ALERT_CLIENT

        category = str(source or "system").split(".", 1)[0].split(":", 1)[0] or "system"
        body = message or ""
        if error_code:
            body = f"[{error_code}] {body}"
        alert_context: dict[str, Any] = {}
        if context is not None:
            alert_context["context"] = context
        ALERT_CLIENT.notify_error(category, body, level="error", context=alert_context or None)
    except Exception:  # noqa: BLE001 - сбой алерта не должен мешать журналированию
        logger.debug("Не удалось отправить alert в Rocket.Chat", exc_info=True)


def _log_where(
    *,
    connection_id: int | None,
    user: str | None,
    date_from: str | None,
    date_to: str | None,
) -> tuple[list[str], list[Any]]:
    """Общие условия фильтрации журналов: подключение, пользователь, период.

    Период задается датами "YYYY-MM-DD"; date_to включительно (сравнение
    по ts < date_to + 1 день, ts хранится в формате datetime('now')).
    """
    clauses: list[str] = []
    params: list[Any] = []
    if connection_id is not None:
        clauses.append("connection_id = ?")
        params.append(connection_id)
    if user:
        clauses.append("user = ?")
        params.append(user)
    if date_from:
        clauses.append("ts >= ?")
        params.append(f"{date_from} 00:00:00")
    if date_to:
        clauses.append("ts < ?")
        params.append(f"{date_to} 23:59:59.999999")
    return clauses, params


def _operation_where(
    *,
    connection_id: int | None,
    user: str | None,
    action: str | None,
    status: str | None,
    date_from: str | None,
    date_to: str | None,
) -> tuple[str, list[Any]]:
    clauses, params = _log_where(
        connection_id=connection_id,
        user=user,
        date_from=date_from,
        date_to=date_to,
    )
    if action:
        clauses.append("action = ?")
        params.append(action)
    if status:
        clauses.append("status = ?")
        params.append(status)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where_sql, params


def _error_where(
    *,
    connection_id: int | None,
    user: str | None,
    source: str | None,
    date_from: str | None,
    date_to: str | None,
) -> tuple[str, list[Any]]:
    clauses, params = _log_where(
        connection_id=connection_id,
        user=user,
        date_from=date_from,
        date_to=date_to,
    )
    if source:
        clauses.append("source = ?")
        params.append(source)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where_sql, params


def list_operation_log(
    *,
    connection_id: int | None = None,
    action: str | None = None,
    user: str | None = None,
    status: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 100,
    offset: int = 0,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Возвращает записи журнала операций с фильтрами (P7.4)."""
    where_sql, params = _operation_where(
        connection_id=connection_id,
        user=user,
        action=action,
        status=status,
        date_from=date_from,
        date_to=date_to,
    )
    safe_limit = max(1, min(limit, 1000))
    safe_offset = max(0, offset)
    params.extend((safe_limit, safe_offset))
    with service_db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT id, ts, user, connection_id, action, object, details, "
            "rows_affected, duration_ms, status "
            f"FROM operation_log {where_sql} "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def count_operation_log(
    *,
    connection_id: int | None = None,
    action: str | None = None,
    user: str | None = None,
    status: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    db_path: Path | None = None,
) -> int:
    """Число записей журнала операций по фильтрам (для пагинации UI)."""
    where_sql, params = _operation_where(
        connection_id=connection_id,
        user=user,
        action=action,
        status=status,
        date_from=date_from,
        date_to=date_to,
    )
    with service_db_session(db_path) as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM operation_log {where_sql}", params
        ).fetchone()
    assert row is not None
    return int(row["cnt"])


def list_error_log(
    *,
    connection_id: int | None = None,
    user: str | None = None,
    source: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 100,
    offset: int = 0,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Возвращает записи журнала ошибок с фильтрами (P7.2, P7.4)."""
    where_sql, params = _error_where(
        connection_id=connection_id,
        user=user,
        source=source,
        date_from=date_from,
        date_to=date_to,
    )
    safe_limit = max(1, min(limit, 1000))
    safe_offset = max(0, offset)
    params.extend((safe_limit, safe_offset))
    with service_db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT id, ts, user, connection_id, source, error_code, message, stack, context "
            f"FROM error_log {where_sql} "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def count_error_log(
    *,
    connection_id: int | None = None,
    user: str | None = None,
    source: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    db_path: Path | None = None,
) -> int:
    """Число записей журнала ошибок по фильтрам (для пагинации UI)."""
    where_sql, params = _error_where(
        connection_id=connection_id,
        user=user,
        source=source,
        date_from=date_from,
        date_to=date_to,
    )
    with service_db_session(db_path) as conn:
        row = conn.execute(f"SELECT COUNT(*) AS cnt FROM error_log {where_sql}", params).fetchone()
    assert row is not None
    return int(row["cnt"])


def distinct_log_values(column: str, table: str, db_path: Path | None = None) -> list[str]:
    """Различные значения колонки журнала для выпадающих списков фильтров UI."""
    allowed = {"operation_log": ("action", "user", "status"), "error_log": ("source", "user")}
    if table not in allowed or column not in allowed[table]:
        raise ValueError(f"Недопустимый запрос DISTINCT: {table}.{column}")
    with service_db_session(db_path) as conn:
        rows = conn.execute(
            f"SELECT DISTINCT {column} AS value FROM {table} "
            f"WHERE {column} IS NOT NULL AND {column} != '' ORDER BY {column} LIMIT 200"
        ).fetchall()
    return [str(row["value"]) for row in rows]


# ---------- Очистка журналов (Этап 12) ----------


def clear_operation_log(
    *,
    before: str | None = None,
    db_path: Path | None = None,
) -> int:
    """Удаляет записи журнала операций; before='YYYY-MM-DD' - только старше даты.

    Выполняется после архивации (rotate_logs) по кнопке «Очистить» на
    странице «Журналы»; возвращает число удаленных строк.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if before:
        clauses.append("ts < ?")
        params.append(f"{before} 00:00:00")
    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with service_db_session(db_path) as conn:
        cur = conn.execute(f"DELETE FROM operation_log{where_sql}", params)
        return int(cur.rowcount)


def clear_error_log(
    *,
    before: str | None = None,
    db_path: Path | None = None,
) -> int:
    """Удаляет записи журнала ошибок; before='YYYY-MM-DD' - только старше даты."""
    clauses: list[str] = []
    params: list[Any] = []
    if before:
        clauses.append("ts < ?")
        params.append(f"{before} 00:00:00")
    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with service_db_session(db_path) as conn:
        cur = conn.execute(f"DELETE FROM error_log{where_sql}", params)
        return int(cur.rowcount)
