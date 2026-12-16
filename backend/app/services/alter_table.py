"""Изменение структуры существующей таблицы: diff структуры и ALTER-операторы.

Редактор на вкладке «Создание таблиц» (Этап 29) загружает текущую структуру
таблицы, пользователь правит её целиком и отправляет целевое описание. Сервис
сравнивает целевое описание с метаданными СУБД и собирает минимальный набор
ALTER-операторов под диалект выбранного подключения:

- переименование таблицы;
- добавление колонок (ALTER TABLE ... ADD COLUMN);
- удаление колонок (ALTER TABLE ... DROP COLUMN);
- изменение типа/NULL существующих колонок там, где диалект это умеет
  (MySQL MODIFY COLUMN, MSSQL ALTER COLUMN, DB2 ALTER COLUMN SET DATA TYPE).

Ограничения платформ честно проверяются до отправки в СУБД: SQLite не умеет
менять тип колонки через ALTER (нужно пересоздание таблицы), автоинкремент
нельзя добавить в существующую таблицу, колонку первичного ключа нельзя
удалить. dry_run возвращает операторы без выполнения - для предпросмотра.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import (
    ColumnInfo,
    ConnectionAdapter,
    QueryExecutionError,
    ReadOnlyViolationError,
)
from app.services.create_table import build_create_table_sql, validate_columns
from app.services.sql_dialect import qualify_table, quote_ident
from app.services.tables import resolve_table
from app.services.values import humanize_query_error


@dataclass(slots=True)
class AlterTableResult:
    """Итог изменения структуры таблицы."""

    table: str
    new_table: str | None
    statements: list[str]
    dry_run: bool
    duration_ms: int


def _normalize_type(sql_type: str) -> str:
    """Нормализует SQL-тип для сравнения: регистр, пробелы, запятые."""
    lowered = re.sub(r"\s+", " ", (sql_type or "").strip().lower())
    return lowered.replace(",", ",")


def _current_columns(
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


def _rename_statement(kind: str, qualified: str, new_name: str) -> str:
    """Переименование таблицы под диалект СУБД."""
    if kind == "mssql":
        # qualified здесь вида [db].[schema].[table] или [schema].[table]
        return f"EXEC sp_rename N'{qualified}', N'{new_name}';"
    if kind == "db2":
        return f"RENAME TABLE {qualified} TO {quote_ident(kind, new_name)};"
    return f"ALTER TABLE {qualified} RENAME TO {quote_ident(kind, new_name)};"


def _add_column_statement(kind: str, qualified: str, column: dict[str, Any]) -> str:
    """Добавление колонки в существующую таблицу."""
    parts = [quote_ident(kind, column["name"]), _mapped_sql_type(kind, column)]
    if column.get("default") is not None and column.get("default_literal"):
        parts.append(f"DEFAULT {column['default_literal']}")
    if not column["nullable"] and not column["primary_key"]:
        parts.append("NOT NULL")
    if column.get("unique") and not column["primary_key"] and kind in ("mysql", "sqlite"):
        parts.append("UNIQUE")
    return f"ALTER TABLE {qualified} ADD COLUMN {' '.join(parts)};"


def _mapped_sql_type(kind: str, column: dict[str, Any]) -> str:
    """SQL-тип колонки из описания редактора (map_type из create_table)."""
    from app.services.create_table import map_type

    return map_type(
        kind,
        column["base_type"],
        column.get("length"),
        column.get("precision") or 10,
        column.get("scale") or 0,
    )


def _column_definition_sql(kind: str, column: dict[str, Any]) -> str:
    """Полное определение колонки для MODIFY (тип + NULL/NOT NULL + DEFAULT)."""
    parts = [quote_ident(kind, column["name"]), _mapped_sql_type(kind, column)]
    if column.get("default") is not None and column.get("default_literal"):
        parts.append(f"DEFAULT {column['default_literal']}")
    if not column["nullable"] and not column["primary_key"]:
        parts.append("NOT NULL")
    elif column["nullable"]:
        parts.append("NULL")
    return " ".join(parts)


def _modify_column_statement(kind: str, qualified: str, column: dict[str, Any]) -> str:
    """Изменение типа/NULL существующей колонки под диалект СУБД."""
    if kind == "mysql":
        definition = _column_definition_sql(kind, column)
        return f"ALTER TABLE {qualified} MODIFY COLUMN {definition};"
    if kind == "mssql":
        # ALTER COLUMN в MSSQL меняет только тип и NULL; DEFAULT отдельным
        # оператором не собираем (меняется вместе с типом через определение).
        sql_type = _mapped_sql_type(kind, column)
        null_sql = "NULL" if column["nullable"] else "NOT NULL"
        return (
            f"ALTER TABLE {qualified} ALTER COLUMN "
            f"{quote_ident(kind, column['name'])} {sql_type} {null_sql};"
        )
    if kind == "db2":
        sql_type = _mapped_sql_type(kind, column)
        return (
            f"ALTER TABLE {qualified} ALTER COLUMN "
            f"{quote_ident(kind, column['name'])} SET DATA TYPE {sql_type};"
        )
    raise AppError(
        code="alter_not_supported",
        message=(
            "SQLite не поддерживает изменение типа существующей колонки через "
            "ALTER TABLE. Пересоздайте таблицу (создайте новую и перенесите "
            "данные) либо выполните нужные операторы на вкладке «SQL-запросы»."
        ),
        http_status=400,
    )


def plan_alter_table(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    database: str | None = None,
    new_name: str | None = None,
    columns: list[Any],
) -> tuple[str, str | None, list[str]]:
    """Сравнивает целевую структуру с текущей и возвращает ALTER-операторы.

    Возвращает (каноническое имя текущей таблицы, новое имя или None,
    список операторов). Операторы НЕ выполняются.
    """
    canonical_table, schema = resolve_table(adapter, table, database)
    current = _current_columns(adapter, canonical_table, database)
    current_map = {column.name.casefold(): column for column in current}

    # Таблица без первичного ключа: не требуем ключ в целевой структуре,
    # ведь добавить его к существующей таблице дизайнер не может.
    has_primary_key = any(column.primary_key for column in current)
    desired = validate_columns(columns, require_primary_key=has_primary_key)
    desired_map = {column["name"].casefold(): column for column in desired}

    qualified = qualify_table(kind, canonical_table, database=database, schema=schema)
    statements: list[str] = []
    rename_statement: str | None = None

    # Целевое имя таблицы: переименование выполняется последним оператором,
    # чтобы правки колонок шли по прежнему имени таблицы.
    target_name = canonical_table
    clean_new_name = (new_name or "").strip()
    if clean_new_name and clean_new_name.casefold() != canonical_table.casefold():
        if kind == "dbf":
            raise AppError(
                code="alter_not_supported",
                message="Переименование таблиц в DBF-зеркале не поддерживается",
                http_status=400,
            )
        target_name = clean_new_name
        rename_statement = _rename_statement(kind, qualified, clean_new_name)

    # Идентичность структуры: тип + NULL/NOT NULL + флаг PK.
    def _same_structure(current_column: ColumnInfo, desired_column: dict[str, Any]) -> bool:
        # Флаг первичного ключа существующей колонки не меняется через дизайнер.
        if desired_column["primary_key"] != current_column.primary_key:
            raise AppError(
                code="alter_not_supported",
                message=(
                    f"Колонка '{current_column.name}': первичный ключ добавляется/убирается "
                    "только при создании таблицы, изменить его для существующей "
                    "колонки дизайнер не может"
                ),
                http_status=400,
            )
        desired_type = _mapped_sql_type(kind, desired_column)
        if _normalize_type(desired_type) != _normalize_type(current_column.data_type):
            return False
        # PK-колонки всегда NOT NULL в метаданных - NULL-флаг не сравниваем.
        if current_column.primary_key:
            return True
        return bool(desired_column["nullable"]) == bool(current_column.nullable)

    # Удаление колонок, которых нет в целевой структуре.
    for current_column in current:
        if current_column.name.casefold() not in desired_map:
            if current_column.primary_key:
                raise AppError(
                    code="alter_not_supported",
                    message=(
                        f"Колонка '{current_column.name}' входит в первичный ключ - "
                        "удалить её через дизайнер нельзя"
                    ),
                    http_status=400,
                )
            statements.append(
                f"ALTER TABLE {qualified} DROP COLUMN {quote_ident(kind, current_column.name)};"
            )

    # Добавление и изменение колонок.
    for desired_column in desired:
        folded = desired_column["name"].casefold()
        current_column = current_map.get(folded)
        if current_column is None:
            # Новая колонка: NOT NULL требует DEFAULT, автоинкремент запрещен.
            if desired_column["autoincrement"]:
                raise AppError(
                    code="alter_not_supported",
                    message=(
                        f"Колонка '{desired_column['name']}': добавить автоинкремент в "
                        "существующую таблицу нельзя"
                    ),
                    http_status=400,
                )
            if desired_column["primary_key"]:
                raise AppError(
                    code="alter_not_supported",
                    message=(
                        f"Колонка '{desired_column['name']}': добавить первичный ключ к "
                        "существующей таблице через дизайнер нельзя"
                    ),
                    http_status=400,
                )
            if not desired_column["nullable"] and desired_column.get("default") in (None, ""):
                raise AppError(
                    code="invalid_column_flags",
                    message=(
                        f"Колонка '{desired_column['name']}': добавление NOT NULL колонки "
                        "требует значения DEFAULT"
                    ),
                    http_status=400,
                )
            prepared = dict(desired_column)
            raw_default = desired_column.get("default")
            prepared["default_literal"] = (
                _default_literal_for(kind, desired_column)
                if raw_default not in (None, "")
                else None
            )
            statements.append(_add_column_statement(kind, qualified, prepared))
            continue
        if not _same_structure(current_column, desired_column):
            prepared = dict(desired_column)
            prepared["default_literal"] = _default_literal_for(kind, desired_column)
            statements.append(_modify_column_statement(kind, qualified, prepared))

    # Переименование таблицы - последним оператором (после правок колонок).
    if rename_statement is not None:
        statements.append(rename_statement)

    return canonical_table, target_name, statements


def _default_literal_for(kind: str, column: dict[str, Any]) -> str | None:
    """DEFAULT-литерал для ALTER (значение уже проверено validate_columns).

    Здесь повторно используется логика create_table: словарь колонки не содержит
    sql_type_unmapped, поэтому тип для проверки берется семантический.
    """
    from app.services.create_table import _default_literal

    return _default_literal(kind, column)


def alter_table(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    database: str | None = None,
    new_name: str | None = None,
    columns: list[Any],
    dry_run: bool = False,
) -> AlterTableResult:
    """Применяет изменения структуры таблицы одним пакетом операторов."""
    if adapter.config.read_only:
        raise ReadOnlyViolationError()

    started = monotonic()
    canonical_table, target_name, statements = plan_alter_table(
        adapter,
        kind=kind,
        table=table,
        database=database,
        new_name=new_name,
        columns=columns,
    )

    if not dry_run and statements:
        try:
            adapter.begin()
            for statement in statements:
                adapter.execute(statement)
            adapter.commit()
        except QueryExecutionError as exc:
            adapter.rollback()
            translated = humanize_query_error(exc)
            if translated is exc:
                raise
            raise translated from exc
        except Exception:
            adapter.rollback()
            raise

    duration_ms = int((monotonic() - started) * 1000)
    return AlterTableResult(
        table=canonical_table,
        new_table=target_name if target_name != canonical_table else None,
        statements=statements,
        dry_run=dry_run,
        duration_ms=duration_ms,
    )


def preview_create_table_ddl(
    *,
    kind: str,
    table: str,
    database: str | None,
    columns: list[Any],
) -> str:
    """Собирает CREATE TABLE для целевой структуры без выполнения.

    Валидация и сборка переиспользуют сервис создания таблиц (Этап 23),
    но оператор не отправляется в СУБД - только возвращается текстом.
    """
    clean_name = (table or "").strip()
    if not clean_name:
        raise AppError(
            code="invalid_table",
            message="Не указано имя таблицы",
            http_status=400,
        )
    prepared = validate_columns(columns)
    return build_create_table_sql(kind, clean_name, prepared, database=database)


__all__ = [
    "AlterTableResult",
    "alter_table",
    "plan_alter_table",
    "preview_create_table_ddl",
]
