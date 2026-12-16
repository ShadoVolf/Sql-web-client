"""Запись структуры выбранных таблиц (с данными или без) в таблицу БД (Этап 30).

Сценарий: пользователь открыл несколько таблиц (возможно, в разных БД) и хочет
сохранить их описание в специальную таблицу-архив - например, sql_db_tables:

    CREATE TABLE sql_db_tables (
        ID INTEGER NOT NULL AUTO_INCREMENT,
        Name VARCHAR(100),
        Create LONGTEXT,   -- скрипт CREATE TABLE
        Data LONGTEXT      -- INSERT-операторы данных (если запрошены)
    );

Источник и приёмник могут находиться в разных БД и разных подключениях: для
каждого источника читается DDL (как на вкладке структуры таблицы), при
include_data дополнительно читаются все строки и собираются в INSERT-операторы
диалекта источника. Затем все записи вставляются в таблицу приёмника одной
транзакцией через параметры (значения не интерполируются в SQL).

Режим replace удаляет из приёмника строки с тем же Name перед вставкой,
append добавляет к существующим. При отсутствии таблицы приёмника и
auto_create=True она создается по структуре выше (ID - целочисленный
автоинкрементный первичный ключ, Name - строка(100), Create/Data - длинный
текст).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import (
    ConnectionAdapter,
    QueryExecutionError,
    ReadOnlyViolationError,
)
from app.services.create_table import create_table as create_table_service
from app.services.sql_dialect import (
    build_select_sql,
    placeholder,
    qualify_table,
    quote_ident,
)
from app.services.tables import describe_table, resolve_table
from app.services.values import humanize_query_error

# Структура архивной таблицы при автосоздании: соответствует sql_db_tables.
ARCHIVE_COLUMNS: list[dict[str, Any]] = [
    {"name": "ID", "base_type": "int", "primary_key": True, "autoincrement": True},
    {"name": "Name", "base_type": "varchar", "length": 100, "nullable": True},
    {"name": "Create", "base_type": "text", "nullable": True},
    {"name": "Data", "base_type": "text", "nullable": True},
]


@dataclass(slots=True)
class ArchivedTable:
    """Собранная запись одной таблицы-источника."""

    connection_id: int
    database: str | None
    table: str
    ddl: str
    data_sql: str = ""
    data_rows: int = 0


@dataclass(slots=True)
class ArchiveResult:
    """Итог записи архива."""

    target_table: str
    target_database: str | None
    target_connection_id: int
    archived: list[ArchivedTable] = field(default_factory=list)
    inserted: int = 0
    deleted: int = 0
    duration_ms: int = 0


def _sql_literal(value: Any) -> str:
    """Литерал значения для текста INSERT-оператора архива."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int | float | Decimal):
        return str(value)
    if isinstance(value, datetime | date | time):
        return "'" + value.isoformat() + "'"
    if isinstance(value, memoryview | bytes):
        return "X'" + bytes(value).hex() + "'"
    text = str(value)
    return "'" + text.replace("\\", "\\\\").replace("'", "''") + "'"


def _insert_statements(
    kind: str,
    table: str,
    column_names: list[str],
    rows: list[list[Any]],
) -> str:
    """Собирает INSERT-операторы данных таблицы-источника."""
    quoted = [quote_ident(kind, name) for name in column_names]
    lines: list[str] = []
    for row in rows:
        values = ", ".join(_sql_literal(value) for value in row)
        lines.append(f"INSERT INTO {table} ({', '.join(quoted)}) VALUES ({values});")
    return "\n".join(lines)


def collect_archived_table(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    connection_id: int,
    database: str | None,
    table: str,
    include_data: bool,
    max_rows: int,
) -> ArchivedTable:
    """Читает DDL (и при необходимости данные) одной таблицы-источника."""
    structure = describe_table(adapter, kind=kind, table=table, database=database)
    archived = ArchivedTable(
        connection_id=connection_id,
        database=database,
        table=structure.table,
        ddl=structure.ddl,
    )
    if include_data:
        column_names = [column.name for column in structure.columns]
        qualified = qualify_table(kind, structure.table, database=database, schema=structure.schema)
        select_stmt = build_select_sql(
            kind,
            qualified,
            column_names,
            [],
            [],
            [],
            limit=max_rows,
            offset=0,
        )
        result = adapter.select(select_stmt.sql, select_stmt.params)
        archived.data_rows = len(result.rows)
        archived.data_sql = _insert_statements(
            kind,
            structure.table,
            result.columns or column_names,
            result.rows,
        )
    return archived


def _ensure_archive_table(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None,
    table: str,
    auto_create: bool,
) -> str:
    """Проверяет наличие таблицы-приёмника, при необходимости создает её."""
    try:
        canonical, _schema = resolve_table(adapter, table, database)
    except AppError as exc:
        if exc.code != "table_not_found" or not auto_create:
            raise
        create_table_service(
            adapter,
            kind=kind,
            table=table,
            columns=ARCHIVE_COLUMNS,
            database=database,
        )
        canonical, _schema = resolve_table(adapter, table, database)
    return canonical


def _target_column_map(
    adapter: ConnectionAdapter,
    table: str,
    database: str | None,
) -> dict[str, str]:
    return {
        column.name.casefold(): column.name
        for column in adapter.list_columns(table, database=database)
    }


def write_archive(
    target_adapter: ConnectionAdapter,
    *,
    kind: str,
    connection_id: int,
    database: str | None,
    table: str,
    mode: str,
    auto_create: bool,
    archived: list[ArchivedTable],
) -> ArchiveResult:
    """Записывает собранные описания таблиц в таблицу-приёмник одной транзакцией."""
    started = monotonic()
    if target_adapter.config.read_only:
        raise ReadOnlyViolationError()

    canonical_target = _ensure_archive_table(
        target_adapter,
        kind=kind,
        database=database,
        table=table,
        auto_create=auto_create,
    )
    column_map = _target_column_map(target_adapter, canonical_target, database)
    required = ("Name", "Create", "Data")
    missing = [name for name in required if name.casefold() not in column_map]
    if missing:
        joined = ", ".join(missing)
        raise AppError(
            code="invalid_archive_table",
            message=(
                f"Таблица '{table}' не подходит под архив: нет колонок {joined}. "
                "Ожидается структура sql_db_tables (ID, Name, Create, Data)."
            ),
            http_status=400,
        )
    name_column = quote_ident(kind, column_map["name"])
    create_column = quote_ident(kind, column_map["create"])
    data_column = quote_ident(kind, column_map["data"])

    inserted = 0
    deleted = 0
    try:
        target_adapter.begin()
        if mode == "replace":
            ph = placeholder(kind)
            for item in archived:
                result = target_adapter.execute(
                    f"DELETE FROM {canonical_target} WHERE {name_column} = {ph}",
                    [item.table],
                )
                deleted += max(result.row_count, 0)
        ph = placeholder(kind)
        for item in archived:
            target_adapter.execute(
                f"INSERT INTO {canonical_target} "
                f"({name_column}, {create_column}, {data_column}) VALUES ({ph}, {ph}, {ph})",
                [item.table, item.ddl, item.data_sql],
            )
            inserted += 1
        target_adapter.commit()
    except QueryExecutionError as exc:
        target_adapter.rollback()
        translated = humanize_query_error(exc)
        if translated is exc:
            raise
        raise translated from exc
    except Exception:
        target_adapter.rollback()
        raise

    duration_ms = int((monotonic() - started) * 1000)
    return ArchiveResult(
        target_table=canonical_target,
        target_database=database,
        target_connection_id=connection_id,
        archived=archived,
        inserted=inserted,
        deleted=deleted,
        duration_ms=duration_ms,
    )


__all__ = [
    "ARCHIVE_COLUMNS",
    "ArchiveResult",
    "ArchivedTable",
    "collect_archived_table",
    "write_archive",
]
