"""Сервис выполнения SQL-запросов и сценариев с лимитами и отслеживанием query_id (P3.1)."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import ConnectionAdapter, ExecuteResult, QueryExecutionError, QueryResult
from app.services.pool import ConnectionPoolManager
from app.services.tables import json_safe

_ROW_RETURNING_HEADS = {
    "SELECT",
    "WITH",
    "SHOW",
    "PRAGMA",
    "EXPLAIN",
    "DESCRIBE",
    "DESC",
    "VALUES",
}


def strip_leading_sql_comments(sql: str) -> str:
    """Удаляет ведущие пробелы, построчные (--) и блочные (/* */) комментарии."""
    text = sql.lstrip()
    while text:
        if text.startswith("--"):
            nl = text.find("\n")
            text = "" if nl == -1 else text[nl + 1 :].lstrip()
        elif text.startswith("/*"):
            end = text.find("*/", 2)
            if end == -1:
                return ""
            text = text[end + 2 :].lstrip()
        else:
            break
    return text


def first_sql_keyword(sql: str) -> str:
    """Возвращает первое ключевое слово SQL-оператора в верхнем регистре."""
    cleaned = strip_leading_sql_comments(sql)
    match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)", cleaned)
    return match.group(1).upper() if match else ""


def is_row_returning_sql(sql: str) -> bool:
    """Определяет, возвращает ли оператор табличный результат."""
    head = first_sql_keyword(sql)
    if head in _ROW_RETURNING_HEADS:
        if head == "PRAGMA" and "=" in sql:
            return False
        return True
    return False


@dataclass(slots=True)
class ExecutedQuery:
    """Результат одиночного SQL-запроса."""

    query_id: str
    status: str
    kind: str
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    duration_ms: int
    message: str = ""
    warning: str | None = None


def _run_statement_on_adapter(
    adapter: ConnectionAdapter,
    sql: str,
    *,
    limit: int,
    timeout_ms: int,
) -> tuple[str, QueryResult | ExecuteResult]:
    if is_row_returning_sql(sql):
        res = adapter.select(sql, limit=limit, timeout_ms=timeout_ms)
        return "select", res
    res_exec = adapter.execute(sql, timeout_ms=timeout_ms)
    return "execute", res_exec


def execute_query(
    *,
    pool_manager: ConnectionPoolManager,
    connection_id: int,
    config: Any,
    sql: str,
    limit: int = 500,
    timeout_ms: int = 30000,
    query_id: str | None = None,
) -> ExecutedQuery:
    """Выполняет одиночный SQL-запрос через пул с регистрацией query_id для отмены."""
    clean_sql = sql.strip()
    if not clean_sql:
        raise AppError(code="empty_sql", message="Текст SQL-запроса пуст", http_status=400)

    qid = (query_id or "").strip() or uuid.uuid4().hex
    timeout_s = max(0.1, timeout_ms / 1000.0)

    started = monotonic()
    cancelled = False
    stmt_kind = "select" if is_row_returning_sql(clean_sql) else "execute"
    with pool_manager.checkout(connection_id, config) as adapter:
        with pool_manager.track_query(
            qid,
            connection_id,
            adapter,
            timeout_s=timeout_s,
            sql_preview=clean_sql,
        ):
            try:
                stmt_kind, raw = _run_statement_on_adapter(
                    adapter,
                    clean_sql,
                    limit=limit,
                    timeout_ms=timeout_ms,
                )
            except QueryExecutionError:
                if pool_manager.was_cancelled(qid):
                    cancelled = True
                    raw = None
                else:
                    raise
            if not cancelled and pool_manager.was_cancelled(qid):
                cancelled = True

    if cancelled:
        return ExecutedQuery(
            query_id=qid,
            status="cancelled",
            kind=stmt_kind,
            columns=[],
            rows=[],
            row_count=0,
            truncated=False,
            duration_ms=int((monotonic() - started) * 1000),
            message="Запрос отменен пользователем",
        )

    if stmt_kind == "select":
        assert isinstance(raw, QueryResult)
        safe_rows = [[json_safe(cell) for cell in row] for row in raw.rows]
        return ExecutedQuery(
            query_id=qid,
            status="ok",
            kind="select",
            columns=raw.columns,
            rows=safe_rows,
            row_count=raw.row_count,
            truncated=raw.truncated,
            duration_ms=raw.duration_ms,
        )

    assert isinstance(raw, ExecuteResult)
    return ExecutedQuery(
        query_id=qid,
        status="ok",
        kind="execute",
        columns=[],
        rows=[],
        row_count=raw.row_count,
        truncated=False,
        duration_ms=raw.duration_ms,
        message=raw.message or f"Затронуто строк: {raw.row_count}",
    )
