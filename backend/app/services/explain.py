"""Получение плана выполнения запроса (EXPLAIN) для SQLite, MySQL, MSSQL и IBM Db2 (P3.9)."""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import ConnectionAdapter, QueryExecutionError, UnsupportedDriverError
from app.services.queries import split_script_statements
from app.services.tables import json_safe


@dataclass(slots=True)
class ExplainResult:
    """Табличное представление плана выполнения SQL-запроса."""

    dialect: str
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    duration_ms: int


def explain_query(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    sql: str,
    timeout_ms: int = 30000,
) -> ExplainResult:
    """Строит план запроса EXPLAIN в диалекте конкретной СУБД."""
    statements = split_script_statements(sql)
    if not statements:
        raise AppError(code="empty_sql", message="Текст SQL-запроса пуст", http_status=400)
    if len(statements) > 1:
        raise AppError(
            code="multiple_statements_not_allowed",
            message="План EXPLAIN строится только для одного SQL-оператора",
            http_status=400,
        )

    target_sql = statements[0]
    started = monotonic()

    if kind == "sqlite":
        res = adapter.select(f"EXPLAIN QUERY PLAN {target_sql}", timeout_ms=timeout_ms)
        rows = [[json_safe(cell) for cell in row] for row in res.rows]
        return ExplainResult(
            dialect=kind,
            columns=res.columns,
            rows=rows,
            row_count=len(rows),
            duration_ms=int((monotonic() - started) * 1000),
        )

    if kind == "mysql":
        res = adapter.select(f"EXPLAIN {target_sql}", timeout_ms=timeout_ms)
        rows = [[json_safe(cell) for cell in row] for row in res.rows]
        return ExplainResult(
            dialect=kind,
            columns=res.columns,
            rows=rows,
            row_count=len(rows),
            duration_ms=int((monotonic() - started) * 1000),
        )

    if kind == "mssql":
        adapter.execute("SET SHOWPLAN_TEXT ON", timeout_ms=timeout_ms)
        try:
            res = adapter.select(target_sql, timeout_ms=timeout_ms)
        finally:
            try:
                adapter.execute("SET SHOWPLAN_TEXT OFF", timeout_ms=timeout_ms)
            except Exception:
                pass
        rows = [[json_safe(cell) for cell in row] for row in res.rows]
        return ExplainResult(
            dialect=kind,
            columns=res.columns or ["StmtText"],
            rows=rows,
            row_count=len(rows),
            duration_ms=int((monotonic() - started) * 1000),
        )

    if kind == "db2":
        adapter.execute(f"EXPLAIN PLAN FOR {target_sql}", timeout_ms=timeout_ms)
        try:
            res = adapter.select(
                "SELECT OPERATOR_ID, OPERATOR_TYPE, TOTAL_COST, CPU_COST, IO_COST "
                "FROM EXPLAIN_OPERATOR "
                "WHERE EXPLAIN_TIME = (SELECT MAX(EXPLAIN_TIME) FROM EXPLAIN_OPERATOR) "
                "ORDER BY OPERATOR_ID",
                timeout_ms=timeout_ms,
            )
            rows = [[json_safe(cell) for cell in row] for row in res.rows]
            cols = res.columns
        except QueryExecutionError:
            cols = ["STATUS"]
            rows = [["EXPLAIN PLAN выполнен; таблицы EXPLAIN_OPERATOR недоступны в схеме"]]
        return ExplainResult(
            dialect=kind,
            columns=cols,
            rows=rows,
            row_count=len(rows),
            duration_ms=int((monotonic() - started) * 1000),
        )

    raise UnsupportedDriverError(f"EXPLAIN не поддерживается для типа подключения: {kind}")
