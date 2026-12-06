"""Сервис выполнения SQL-запросов и сценариев с лимитами и отслеживанием query_id (P3.1)."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import (
    AdapterError,
    ConnectionAdapter,
    ExecuteResult,
    QueryExecutionError,
    QueryResult,
)
from app.db.adapters.sqlite import _split_sql_statements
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


_GO_LINE_RE = re.compile(r"^\s*GO(?:\s+\d+)?\s*;?\s*$", re.IGNORECASE)


def split_script_statements(script: str) -> list[str]:
    """Разбивает SQL-сценарий по разделителям GO (строка целиком) и ;."""
    batches: list[list[str]] = [[]]
    for line in script.splitlines():
        if _GO_LINE_RE.match(line):
            batches.append([])
        else:
            batches[-1].append(line)

    statements: list[str] = []
    for batch_lines in batches:
        batch_text = "\n".join(batch_lines).strip()
        if not batch_text:
            continue
        for stmt in _split_sql_statements(batch_text):
            if strip_leading_sql_comments(stmt):
                statements.append(stmt)
    return statements


@dataclass(slots=True)
class ExecutedStatementItem:
    statement_index: int
    sql: str
    status: str
    kind: str
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    duration_ms: int = 0
    message: str = ""
    error: str | None = None


@dataclass(slots=True)
class ExecutedScript:
    query_id: str
    status: str
    results: list[ExecutedStatementItem]
    total_statements: int
    executed_statements: int
    duration_ms: int
    warning: str | None = None


def execute_script(
    *,
    pool_manager: ConnectionPoolManager,
    connection_id: int,
    config: Any,
    sql: str,
    limit: int = 500,
    timeout_ms: int = 30000,
    query_id: str | None = None,
    stop_on_error: bool = True,
) -> ExecutedScript:
    """Выполняет сценарий из нескольких SQL-операторов."""
    statements = split_script_statements(sql)
    if not statements:
        raise AppError(
            code="empty_sql", message="Сценарий не содержит SQL-операторов", http_status=400
        )

    qid = (query_id or "").strip() or uuid.uuid4().hex
    timeout_s = max(0.1, timeout_ms / 1000.0)
    started = monotonic()
    results: list[ExecutedStatementItem] = []
    cancelled = False

    with pool_manager.checkout(connection_id, config) as adapter:
        with pool_manager.track_query(
            qid,
            connection_id,
            adapter,
            timeout_s=timeout_s,
            sql_preview=statements[0],
        ):
            for idx, stmt in enumerate(statements, start=1):
                if pool_manager.was_cancelled(qid):
                    cancelled = True
                    break
                stmt_kind = "select" if is_row_returning_sql(stmt) else "execute"
                try:
                    stmt_kind, raw = _run_statement_on_adapter(
                        adapter,
                        stmt,
                        limit=limit,
                        timeout_ms=timeout_ms,
                    )
                    if stmt_kind == "select":
                        assert isinstance(raw, QueryResult)
                        results.append(
                            ExecutedStatementItem(
                                statement_index=idx,
                                sql=stmt,
                                status="ok",
                                kind="select",
                                columns=raw.columns,
                                rows=[[json_safe(cell) for cell in row] for row in raw.rows],
                                row_count=raw.row_count,
                                truncated=raw.truncated,
                                duration_ms=raw.duration_ms,
                            )
                        )
                    else:
                        assert isinstance(raw, ExecuteResult)
                        results.append(
                            ExecutedStatementItem(
                                statement_index=idx,
                                sql=stmt,
                                status="ok",
                                kind="execute",
                                row_count=raw.row_count,
                                duration_ms=raw.duration_ms,
                                message=raw.message or f"Затронуто строк: {raw.row_count}",
                            )
                        )
                except AdapterError as exc:
                    if pool_manager.was_cancelled(qid):
                        cancelled = True
                        break
                    if stop_on_error:
                        raise AppError(
                            code="script_execution_error",
                            message=f"Ошибка в операторе #{idx}: {exc.message}",
                            http_status=exc.http_status,
                            details={"statement_index": idx, "sql": stmt},
                        ) from exc
                    results.append(
                        ExecutedStatementItem(
                            statement_index=idx,
                            sql=stmt,
                            status="error",
                            kind=stmt_kind,
                            error=exc.message,
                        )
                    )

    return ExecutedScript(
        query_id=qid,
        status="cancelled" if cancelled else "ok",
        results=results,
        total_statements=len(statements),
        executed_statements=len(results),
        duration_ms=int((monotonic() - started) * 1000),
    )
