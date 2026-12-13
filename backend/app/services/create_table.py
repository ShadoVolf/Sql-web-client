"""Создание таблиц из визуального редактора колонок: генерация DDL под диалект СУБД.

Колонки приходят из редактора фронта как описания (имя, тип, флаги), здесь они
валидируются и превращаются в CREATE TABLE конкретного диалекта. Значения
DEFAULT пишутся литералами: это осознанное исключение из правила «все значения
параметрами», потому что параметр нельзя вписать в DEFAULT внутри CREATE TABLE
ни одного из поддерживаемых драйверов. Вместо этого литерал прогоняется через
семейную валидацию values.coerce_value (тип сверяется с выбранным типом колонки)
и экранируется по правилам диалекта, поэтому произвольный SQL через DEFAULT
внедрить нельзя.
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
from app.services.sql_dialect import qualify_table, quote_ident
from app.services.values import coerce_value, humanize_query_error

# Типы, которые редактор предлагает в списке; отображение на диалект СУБД.
COMMON_TYPES: dict[str, dict[str, str]] = {
    # логическое
    "boolean": {
        "sqlite": "INTEGER",
        "mysql": "TINYINT(1)",
        "mssql": "BIT",
        "db2": "SMALLINT",
        "dbf": "INTEGER",
        "mdb": "BIT",
    },
    # целые
    "int": {
        "sqlite": "INTEGER",
        "mysql": "INT",
        "mssql": "INT",
        "db2": "INTEGER",
        "dbf": "INTEGER",
        "mdb": "LONG",
    },
    "bigint": {
        "sqlite": "INTEGER",
        "mysql": "BIGINT",
        "mssql": "BIGINT",
        "db2": "BIGINT",
        "dbf": "INTEGER",
        "mdb": "LONG",
    },
    "smallint": {
        "sqlite": "INTEGER",
        "mysql": "SMALLINT",
        "mssql": "SMALLINT",
        "db2": "SMALLINT",
        "dbf": "INTEGER",
        "mdb": "INTEGER",
    },
    # точные числа
    "decimal": {
        "sqlite": "DECIMAL({p},{s})",
        "mysql": "DECIMAL({p},{s})",
        "mssql": "DECIMAL({p},{s})",
        "db2": "DECIMAL({p},{s})",
        "dbf": "NUMERIC({p},{s})",
        "mdb": "DECIMAL({p},{s})",
    },
    # приближенные числа
    "float": {
        "sqlite": "REAL",
        "mysql": "DOUBLE",
        "mssql": "FLOAT",
        "db2": "DOUBLE",
        "dbf": "FLOAT",
        "mdb": "DOUBLE",
    },
    # строки
    "varchar": {
        "sqlite": "TEXT",
        "mysql": "VARCHAR({p})",
        "mssql": "NVARCHAR({p})",
        "db2": "VARCHAR({p})",
        "dbf": "CHARACTER({p})",
        "mdb": "VARCHAR({p})",
    },
    "text": {
        "sqlite": "TEXT",
        "mysql": "TEXT",
        "mssql": "NVARCHAR(MAX)",
        "db2": "CLOB",
        "dbf": "MEMO",
        "mdb": "LONGTEXT",
    },
    # дата и время
    "date": {
        "sqlite": "TEXT",
        "mysql": "DATE",
        "mssql": "DATE",
        "db2": "DATE",
        "dbf": "DATE",
        "mdb": "DATE",
    },
    "time": {
        "sqlite": "TEXT",
        "mysql": "TIME",
        "mssql": "TIME",
        "db2": "TIME",
        "dbf": "CHARACTER(8)",
        "mdb": "TEXT",
    },
    "datetime": {
        "sqlite": "TEXT",
        "mysql": "DATETIME",
        "mssql": "DATETIME2",
        "db2": "TIMESTAMP",
        "dbf": "DATE",
        "mdb": "DATETIME",
    },
    # двоичные данные
    "blob": {
        "sqlite": "BLOB",
        "mysql": "BLOB",
        "mssql": "VARBINARY(MAX)",
        "db2": "BLOB",
        "dbf": "MEMO",
        "mdb": "LONGBINARY",
    },
}

# СУБД, где доступен автоинкремент, и его диалектная запись.
_AUTOINCREMENT: dict[str, str] = {
    "sqlite": "AUTOINCREMENT",
    "mysql": "AUTO_INCREMENT",
    "mssql": "IDENTITY(1,1)",
    "db2": "GENERATED ALWAYS AS IDENTITY",
}

_NAME_RE = re.compile(r"^[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_ $-]*$")
_IDENT_RE = re.compile(r"^[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*$")

_QUOTE_MAP = {"'": "''", '"': '""', "`": "``", "\\": "\\\\", ";": ""}


def _contains_placeholder(name: str) -> str | None:
    if ";" in name or "--" in name or "/*" in name:
        return "имя содержит запрещенные символы"
    if not _NAME_RE.match(name):
        return "имя должно начинаться с буквы и содержать только буквы, цифры, пробел, дефис и _"
    return None


def sql_literal(kind: str, text: str) -> str:
    """Экранирует строковый литерал под диалект СУБД."""
    if kind == "mysql":
        return "'" + text.replace("\\", "\\\\").replace("'", "''") + "'"
    return "'" + text.replace("'", "''") + "'"


def map_type(kind: str, base_type: str, length: int | None, precision: int, scale: int) -> str:
    """Переводит выбранный в редакторе тип в SQL-тип конкретной СУБД."""
    entry = COMMON_TYPES.get(base_type)
    if entry is None:
        raise AppError(
            code="invalid_column_type",
            message=f"Неизвестный тип колонки: {base_type}",
            http_status=400,
        )
    dialect_type = entry.get(kind)
    if dialect_type is None:
        dialect_type = entry.get("mysql", "TEXT")
    safe_len = length if length and length > 0 else 255
    return dialect_type.format(p=safe_len, s=scale if scale > 0 else 0, l=safe_len)


@dataclass(slots=True)
class CreateTableResult:
    """Итог создания таблицы."""

    table: str
    database: str | None
    ddl: str
    duration_ms: int


def _as_dict(item: Any) -> dict[str, Any]:
    """Приводит элемент списка колонок к dict (ColumnSpec или dict)."""
    if isinstance(item, dict):
        return item
    if hasattr(item, "model_dump"):
        return item.model_dump()
    return dict(item)


def validate_columns(
    columns: list[Any],
    *,
    require_primary_key: bool = True,
) -> list[dict[str, Any]]:
    """Проверяет набор колонок из редактора: имена, типы, флаги, DEFAULT.

    require_primary_key=False используется при изменении существующей таблицы
    без первичного ключа (Этап 29): требовать ключ нельзя, ведь добавить его
    к существующей таблице дизайнер всё равно не может.
    """
    if not columns:
        raise AppError(
            code="empty_columns",
            message="Нужна хотя бы одна колонка",
            http_status=400,
        )
    seen: set[str] = set()
    primary_count = 0
    for raw in columns:
        item = _as_dict(raw)
        name = (item.get("name") or "").strip()
        if not name:
            raise AppError(
                code="invalid_column_name",
                message="Имя колонки не может быть пустым",
                http_status=400,
            )
        problem = _contains_placeholder(name)
        if problem:
            raise AppError(
                code="invalid_column_name",
                message=f"Недопустимое имя колонки '{name}': {problem}",
                http_status=400,
            )
        folded = name.casefold()
        if folded in seen:
            raise AppError(
                code="duplicate_column",
                message=f"Колонка '{name}' встречается дважды",
                http_status=400,
            )
        seen.add(folded)
        if item.get("base_type") not in COMMON_TYPES:
            raise AppError(
                code="invalid_column_type",
                message=f"Неизвестный тип колонки '{name}': {item.get('base_type')}",
                http_status=400,
            )
        if item.get("autoincrement") and item.get("base_type") not in ("int", "bigint"):
            raise AppError(
                code="invalid_column_flags",
                message=(
                    f"Автоинкремент колонки '{name}' доступен только для целых типов "
                    "(int / bigint)"
                ),
                http_status=400,
            )
        if item.get("autoincrement") and not item.get("primary_key"):
            raise AppError(
                code="invalid_column_flags",
                message=f"Автоинкремент колонки '{name}' требует флажка первичного ключа",
                http_status=400,
            )
        if item.get("primary_key"):
            primary_count += 1
    if primary_count == 0 and require_primary_key:
        raise AppError(
            code="missing_primary_key",
            message="Хотя бы одна колонка должна быть первичным ключом",
            http_status=400,
        )
    return [
        {
            "name": (item.get("name") or "").strip(),
            "base_type": item["base_type"],
            "length": item.get("length"),
            "precision": item.get("precision") or 10,
            "scale": item.get("scale") or 0,
            "primary_key": bool(item.get("primary_key")),
            "nullable": bool(item.get("nullable")),
            "unique": bool(item.get("unique")),
            "autoincrement": bool(item.get("autoincrement")),
            "default": item.get("default"),
        }
        for item in (_as_dict(column) for column in columns)
    ]


def _default_literal(kind: str, column: dict[str, Any]) -> str | None:
    """Строит DEFAULT-литерал диалекта или None, если значения нет.

    Значение проверяется по типу колонки через coerce_value на семантическом
    ColumnInfo: раз тип выбран в редакторе, семантика известна. Это не пускает
    произвольный SQL внутрь DEFAULT: строка экранируется, число и дата
    проверяются парсером.
    """
    raw = column.get("default")
    if raw is None or raw == "":
        return None
    semantic = ColumnInfo(
        name=column["name"],
        data_type=(
            column["sql_type_unmapped"] if "sql_type_unmapped" in column else _semantic_type(column)
        ),
        nullable=True,
    )
    try:
        coerced = coerce_value(semantic, raw, for_insert=False, allow_null=True)
    except AppError as exc:
        raise AppError(
            code="value_validation",
            message=f"DEFAULT колонки '{column['name']}': {exc.message}",
            http_status=400,
        ) from exc
    if coerced is None:
        return None
    if isinstance(coerced, bool):
        if kind in ("sqlite", "dbf"):
            return "1" if coerced else "0"
        if kind in ("mysql", "mdb"):
            return "1" if coerced else "0"
        if kind == "mssql":
            return "1" if coerced else "0"
        if kind == "db2":
            return "1" if coerced else "0"
    if isinstance(coerced, int | float):
        return str(coerced)
    return sql_literal(kind, str(coerced))


def _semantic_type(column: dict[str, Any]) -> str:
    """Тип колонки для coerce_value: строка/число/дата по базовому типу."""
    base = column["base_type"]
    if base in ("boolean",):
        return "BOOLEAN"
    if base in ("int", "bigint", "smallint"):
        return "INTEGER"
    if base == "decimal":
        return f"DECIMAL({column['precision']},{column['scale']})"
    if base == "float":
        return "DOUBLE"
    if base in ("varchar", "text"):
        return "VARCHAR(255)" if base == "varchar" else "TEXT"
    if base == "date":
        return "DATE"
    if base == "time":
        return "TIME"
    if base == "datetime":
        return "DATETIME"
    return "TEXT"


def build_column_sql(
    kind: str,
    column: dict[str, Any],
) -> str:
    """Собирает описание одной колонки в DDL текущей СУБД."""
    name = quote_ident(kind, column["name"])
    sql_type = map_type(
        kind, column["base_type"], column["length"], column["precision"], column["scale"]
    )
    parts: list[str] = [name, sql_type]
    if column["autoincrement"]:
        marker = _AUTOINCREMENT.get(kind)
        if marker:
            if kind == "mssql":
                parts.append(marker)
            elif kind == "db2":
                parts.append(marker)
            elif kind == "sqlite":
                parts.append("PRIMARY KEY AUTOINCREMENT")
            else:  # mysql
                parts.append(marker)
    default = _default_literal(kind, column)
    if default is not None:
        parts.append(f"DEFAULT {default}")
    if column["unique"] and not column["primary_key"]:
        parts.append("UNIQUE")
    if not column["nullable"] and not column["primary_key"] and not column["autoincrement"]:
        parts.append("NOT NULL")
    return " ".join(parts)


def build_create_table_sql(
    kind: str,
    table: str,
    columns: list[dict[str, Any]],
    database: str | None = None,
) -> str:
    """Собирает полный CREATE TABLE под диалект СУБД."""
    column_sqls = []
    pk_columns = [column for column in columns if column["primary_key"]]
    autoincrement_names = {column["name"] for column in columns if column["autoincrement"]}
    for column in columns:
        column_sqls.append(build_column_sql(kind, column))
    if pk_columns and kind != "sqlite":
        pk_list = ", ".join(quote_ident(kind, column["name"]) for column in pk_columns)
        column_sqls.append(f"PRIMARY KEY ({pk_list})")
    elif pk_columns and kind == "sqlite" and not autoincrement_names:
        pk_list = ", ".join(quote_ident(kind, column["name"]) for column in pk_columns)
        column_sqls.append(f"PRIMARY KEY ({pk_list})")
    qualified = qualify_table(kind, table, database=database, schema=None)
    inner = ",\n    ".join(column_sqls)
    if kind == "mysql":
        suffix = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    else:
        suffix = ""
    return f"CREATE TABLE {qualified} (\n    {inner}\n){suffix};"


def create_table(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    columns: list[Any],
    database: str | None = None,
) -> CreateTableResult:
    """Создает таблицу в выбранной базе. DDL выполняется одним оператором."""
    if adapter.config.read_only:
        raise ReadOnlyViolationError()

    started = monotonic()
    name = (table or "").strip()
    if not name:
        raise AppError(
            code="invalid_table",
            message="Не указано имя таблицы",
            http_status=400,
        )
    problem = _contains_placeholder(name)
    if problem:
        raise AppError(
            code="invalid_table",
            message=f"Недопустимое имя таблицы '{name}': {problem}",
            http_status=400,
        )

    prepared = validate_columns(columns)

    listed = adapter.list_tables(database=database)
    folded = name.casefold()
    for item in listed:
        if item.name.casefold() == folded:
            raise AppError(
                code="table_already_exists",
                message=f"Таблица '{name}' уже существует",
                http_status=409,
            )

    ddl = build_create_table_sql(kind, name, prepared, database=database)
    try:
        adapter.execute(ddl)
        adapter.commit()
    except QueryExecutionError as exc:
        adapter.rollback()
        translated = humanize_query_error(exc)
        if translated is exc:
            raise
        raise translated from exc

    duration_ms = int((monotonic() - started) * 1000)
    return CreateTableResult(table=name, database=database, ddl=ddl, duration_ms=duration_ms)
