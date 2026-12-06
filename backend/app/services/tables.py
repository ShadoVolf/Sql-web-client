"""Чтение таблиц источника: пагинация, сортировка, фильтры, поиск (P2.1)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import ColumnInfo, ConnectionAdapter
from app.models.tables import ColumnFilter, SortSpec
from app.services.sql_dialect import (
    build_count_sql,
    build_filter_clause,
    build_select_sql,
    escape_like,
    like_escape_clause,
    placeholder,
    qualify_table,
    quote_ident,
    text_expr,
)


@dataclass(slots=True)
class TablePage:
    """Страница строк таблицы вместе с метаданными колонок."""

    table: str
    database: str | None
    schema: str | None
    columns: list[ColumnInfo]
    primary_key: list[str]
    rows: list[dict[str, Any]]
    total: int
    page: int
    page_size: int
    duration_ms: int


def json_safe(value: Any) -> Any:
    """Приводит значение ячейки к типу, который умеет JSON."""
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, memoryview):
        return bytes(value).hex()
    if isinstance(value, bytes):
        return value.hex()
    return value


def _canonical_column(columns: list[ColumnInfo], name: str) -> ColumnInfo:
    folded = name.casefold()
    for column in columns:
        if column.name.casefold() == folded:
            return column
    raise AppError(
        code="invalid_column",
        message=f"Колонка '{name}' не найдена в таблице",
        http_status=400,
    )


def resolve_table(
    adapter: ConnectionAdapter,
    table: str,
    database: str | None,
) -> tuple[str, str | None]:
    """Проверяет, что таблица есть в источнике, и возвращает каноническое имя."""
    raw = table.strip()
    schema_hint: str | None = None
    name = raw
    if "." in raw:
        schema_hint, name = raw.split(".", 1)
        schema_hint = schema_hint.strip() or None
        name = name.strip()
    if not name:
        raise AppError(
            code="invalid_table",
            message="Не указано имя таблицы",
            http_status=400,
        )
    listed = adapter.list_tables(database=database or schema_hint)
    folded = name.casefold()
    hint_folded = schema_hint.casefold() if schema_hint else None
    for item in listed:
        if item.name.casefold() != folded:
            continue
        item_schema = (item.schema or "").casefold()
        if hint_folded and item_schema and item_schema != hint_folded:
            continue
        return item.name, item.schema or database
    raise AppError(
        code="table_not_found",
        message=f"Таблица '{table}' не найдена",
        http_status=404,
    )


def _load_columns(
    adapter: ConnectionAdapter,
    table: str,
    database: str | None,
) -> list[ColumnInfo]:
    columns = adapter.list_columns(table, database=database)
    if not columns:
        raise AppError(
            code="table_not_found",
            message=f"Таблица '{table}' не найдена или не содержит колонок",
            http_status=404,
        )
    return columns


def _compile_where(
    kind: str,
    columns: list[ColumnInfo],
    filters: list[ColumnFilter],
    search: str,
) -> tuple[list[str], list[Any]]:
    parts: list[str] = []
    params: list[Any] = []
    for item in filters:
        column = _canonical_column(columns, item.column)
        needs_value = item.op not in {"isnull", "notnull"}
        if needs_value and item.value is None:
            raise AppError(
                code="invalid_filter",
                message=f"Фильтр колонки '{column.name}' требует значение",
                http_status=400,
            )
        clause, clause_params = build_filter_clause(
            kind,
            quote_ident(kind, column.name),
            item.op,
            item.value,
        )
        parts.append(clause)
        params.extend(clause_params)

    needle = search.strip()
    if needle:
        pattern = f"%{escape_like(needle.lower())}%"
        ors: list[str] = []
        search_params: list[Any] = []
        for column in columns:
            ors.append(
                f"{text_expr(kind, quote_ident(kind, column.name))} "
                f"LIKE {placeholder(kind)} {like_escape_clause()}"
            )
            search_params.append(pattern)
        if ors:
            parts.append("(" + " OR ".join(ors) + ")")
            params.extend(search_params)
    return parts, params


def _compile_sorts(
    columns: list[ColumnInfo],
    sorts: list[SortSpec],
) -> list[tuple[str, str]]:
    compiled: list[tuple[str, str]] = []
    for item in sorts:
        column = _canonical_column(columns, item.column)
        direction = "desc" if item.direction == "desc" else "asc"
        compiled.append((column.name, direction))
    if compiled:
        return compiled
    pk = [column.name for column in columns if column.primary_key]
    if pk:
        return [(name, "asc") for name in pk]
    return [(columns[0].name, "asc")]


def read_table(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    database: str | None = None,
    page: int = 1,
    page_size: int = 50,
    sorts: list[SortSpec] | None = None,
    filters: list[ColumnFilter] | None = None,
    search: str = "",
) -> TablePage:
    """Читает одну страницу таблицы и общее число строк с учетом фильтров."""
    started = monotonic()
    canonical_table, schema = resolve_table(adapter, table, database)
    columns = _load_columns(adapter, canonical_table, database)
    where_parts, where_params = _compile_where(kind, columns, filters or [], search)
    order = _compile_sorts(columns, sorts or [])
    qualified = qualify_table(kind, canonical_table, database=database, schema=schema)
    count_stmt = build_count_sql(kind, qualified, where_parts, where_params)
    count_result = adapter.select(count_stmt.sql, count_stmt.params)
    total = int(count_result.rows[0][0]) if count_result.rows else 0
    offset = (page - 1) * page_size
    select_stmt = build_select_sql(
        kind,
        qualified,
        [column.name for column in columns],
        where_parts,
        where_params,
        order,
        limit=page_size,
        offset=offset,
    )
    page_result = adapter.select(select_stmt.sql, select_stmt.params)
    names = page_result.columns or [column.name for column in columns]
    rows = [
        {names[index]: json_safe(value) for index, value in enumerate(row)}
        for row in page_result.rows
    ]
    duration_ms = int((monotonic() - started) * 1000)
    return TablePage(
        table=canonical_table,
        database=database,
        schema=schema,
        columns=columns,
        primary_key=[column.name for column in columns if column.primary_key],
        rows=rows,
        total=total,
        page=page,
        page_size=page_size,
        duration_ms=max(duration_ms, page_result.duration_ms),
    )
