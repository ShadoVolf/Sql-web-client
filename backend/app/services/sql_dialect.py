"""Построение безопасного SQL чтения таблиц для разных СУБД (P2.1).

Имена объектов только экранируются после сверки с метаданными.
Значения фильтров всегда уходят параметрами, не интерполяцией.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.db.adapters.mdb_adapter import MDB_FILE_EXTENSIONS

# Экранирование LIKE в один проход: цепочка replace("\\").replace("%")...
# повторно экранировала вставленные бэкслеши (дефект найден тестом P9.6).
_LIKE_SPECIAL = re.compile(r"([\\%_])")


@dataclass(slots=True, frozen=True)
class SqlStatement:
    """SQL-текст и параметры к нему."""

    sql: str
    params: list[Any]


@dataclass(slots=True, frozen=True)
class RawOrder:
    """Готовое выражение ORDER BY (например, CAST колонки к числу).

    Используется в списке sorts вместо имени колонки, когда сортировать
    нужно по выражению, а не по самой колонке (задача 7.1: числовой
    порядок File_ID, даже если колонка в БД строковая). Значение уже
    собрано по диалекту и экранированием не оборачивается.
    """

    sql: str


def quote_ident(kind: str, name: str) -> str:
    """Экранирует идентификатор в синтаксисе конкретной СУБД.

    mdb (MS Access через ODBC) использует квадратные скобки, как MSSQL (P8.4).
    """
    if kind == "mysql":
        return "`" + name.replace("`", "``") + "`"
    if kind in ("mssql", "mdb"):
        return "[" + name.replace("]", "]]") + "]"
    return '"' + name.replace('"', '""') + '"'


def placeholder(kind: str) -> str:
    """Плейсхолдер параметра: PyMySQL использует %s, остальные драйверы — ?."""
    return "%s" if kind == "mysql" else "?"


def like_escape_clause(kind: str) -> str:
    """Единое экранирование спецсимволов LIKE для конкретной СУБД.

    Escape-символ везде - бэкслеш. Разница только в записи литерала:
    в MySQL бэкслеш внутри строкового литерала сам экранирует следующий
    символ, поэтому одинарный '\' рвал литерал и давал синтаксическую
    ошибку SQL (1064) на всех LIKE-фильтрах «содержит»/«начинается с» и
    полнотекстовом поиске. MySQL требует '\\', остальные СУБД (SQLite,
    MSSQL, Db2, Access) - '\', потому что бэкслеш в литерале у них
    не обрабатывается.
    """
    if kind == "mysql":
        return "ESCAPE '\\\\'"
    return "ESCAPE '\\'"


def escape_like(value: str) -> str:
    """Экранирует \\, % и _ в пользовательском фрагменте LIKE (один проход)."""
    return _LIKE_SPECIAL.sub(lambda match: "\\" + match.group(1), value)


def qualify_table(
    kind: str,
    table: str,
    *,
    database: str | None = None,
    schema: str | None = None,
) -> str:
    """Возвращает квалифицированное и экранированное имя таблицы.

    Для dbf псевдобаза "dbf" (list_databases) и схема не участвуют в имени:
    таблицы лежат в единственной SQLite-зеркале без схем, и префикс "dbf".
    приводил к ошибке «no such table: dbf.<имя>» (дефект Этапа 15).

    Для mdb без схемы (загруженный одиночный файл) псевдобаза "mdb" из
    list_databases также не участвует в имени (тот же дефект); в режиме
    папки схема - имя файла Access (.mdb/.accdb/.qcc/.run), и префикс
    обязателен: зеркало хранит каждый файл как отдельную ATTACH-схему.
    """
    quoted_table = quote_ident(kind, table)
    if kind == "mysql":
        if database:
            return f"{quote_ident(kind, database)}.{quoted_table}"
        return quoted_table
    if kind == "mssql":
        schema_name = schema or "dbo"
        quoted_schema = quote_ident(kind, schema_name)
        if database:
            return f"{quote_ident(kind, database)}.{quoted_schema}.{quoted_table}"
        return f"{quoted_schema}.{quoted_table}"
    if kind == "sqlite":
        schema_name = schema or database or "main"
        return f"{quote_ident(kind, schema_name)}.{quoted_table}"
    if kind == "dbf":
        # Зеркало SQLite DBF-адаптера не содержит схем: псевдобаза "dbf"
        # нужна только дереву источников, в SQL ее быть не должно.
        return quoted_table
    if kind == "mdb":
        # Зеркало SQLite MdbAdapter в режиме одного файла (загруженный .mdb)
        # не содержит схем: псевдобаза "mdb" из list_databases нужна только
        # дереву источников, и префикс [mdb]. приводил к ошибке
        # «no such table: mdb.<имя>» (как у dbf в Этапе 15). В режиме папки
        # схема - имя файла Access, тогда префикс обязателен.
        schema_name = (schema or database or "").strip()
        if schema_name.lower().endswith(tuple(MDB_FILE_EXTENSIONS)):
            return f"{quote_ident(kind, schema_name)}.{quoted_table}"
        return quoted_table
    if schema or database:
        return f"{quote_ident(kind, schema or database or '')}.{quoted_table}"
    return quoted_table


def numeric_order_expr(kind: str, quoted_column: str) -> str | None:
    """Выражение числовой сортировки строковой колонки по диалекту СУБД.

    Задача 7.1: колонка File_ID в базе может быть строковой (TEXT/VARCHAR/
    NVARCHAR - как в исходной базе Saunders после переноса). ORDER BY по
    такой колонке сортирует лексикографически: при убывании первыми идут
    короткие номера ("40", "37", "27"), а длинные ("112225", "112226")
    оказываются после них - в журнале появляются «строки-артефакты» из
    начала БД. Приведение к числу восстанавливает настоящий порядок.

    Нечисловые значения при приведении: SQLite -> 0, MySQL -> 0,
    MSSQL TRY_CAST -> NULL; для стабильной пагинации сортировку по
    выражению дополняют сортировкой по самой колонке (см. build_order_by).

    Возвращает None, если диалект не поддерживает безопасного приведения
    (db2, dbf, mdb): сортировка остается по колонке как есть.
    """
    if kind == "sqlite":
        return f"CAST({quoted_column} AS INTEGER)"
    if kind == "mysql":
        return f"CAST({quoted_column} AS SIGNED)"
    if kind == "mssql":
        # TRY_CAST: нечисловое значение -> NULL (без ошибки запроса)
        return f"TRY_CAST({quoted_column} AS BIGINT)"
    return None


def text_expr(kind: str, quoted_column: str) -> str:
    """Выражение приведения колонки к тексту для полнотекстового поиска."""
    if kind == "mssql":
        return f"LOWER(CAST({quoted_column} AS NVARCHAR(MAX)))"
    if kind == "mysql":
        return f"LOWER(CAST({quoted_column} AS CHAR))"
    if kind == "db2":
        return f"LOWER(CAST({quoted_column} AS VARCHAR(4000)))"
    return f"LOWER(CAST({quoted_column} AS TEXT))"


def _where(
    kind: str,
    filters_sql: list[str],
) -> str:
    if not filters_sql:
        return ""
    return " WHERE " + " AND ".join(filters_sql)


def build_filter_clause(
    kind: str,
    quoted_column: str,
    op: str,
    value: Any,
) -> tuple[str, list[Any]]:
    """Фрагмент WHERE для одного фильтра колонки."""
    ph = placeholder(kind)
    if op == "isnull":
        return f"{quoted_column} IS NULL", []
    if op == "notnull":
        return f"{quoted_column} IS NOT NULL", []
    if op == "eq":
        return f"{quoted_column} = {ph}", [value]
    if op == "neq":
        return f"{quoted_column} <> {ph}", [value]
    if op == "gt":
        return f"{quoted_column} > {ph}", [value]
    if op == "gte":
        return f"{quoted_column} >= {ph}", [value]
    if op == "lt":
        return f"{quoted_column} < {ph}", [value]
    if op == "lte":
        return f"{quoted_column} <= {ph}", [value]
    if op == "contains":
        pattern = f"%{escape_like(str(value))}%"
        return f"{text_expr(kind, quoted_column)} LIKE {ph} {like_escape_clause(kind)}", [
            pattern.lower()
        ]
    if op == "starts":
        pattern = f"{escape_like(str(value))}%"
        return f"{text_expr(kind, quoted_column)} LIKE {ph} {like_escape_clause(kind)}", [
            pattern.lower()
        ]
    raise ValueError(f"Неизвестный оператор фильтра: {op}")


def build_order_by(kind: str, sorts: list[tuple[Any, str]]) -> str:
    """ORDER BY из пар (колонка|RawOrder, asc|desc).

    Колонка экранируется по диалекту; RawOrder - уже готовое выражение
    (например, CAST к числу для числовой сортировки строковой колонки).
    """
    if not sorts:
        return ""
    parts: list[str] = []
    for column, direction in sorts:
        expr = column.sql if isinstance(column, RawOrder) else quote_ident(kind, column)
        parts.append(f"{expr} {'DESC' if direction == 'desc' else 'ASC'}")
    return " ORDER BY " + ", ".join(parts)


def build_limit(kind: str, *, limit: int, offset: int) -> tuple[str, list[Any]]:
    """Фрагмент ограничения страницы. Для MSSQL и Db2 нужен предшествующий ORDER BY."""
    ph = placeholder(kind)
    if kind in {"mssql", "db2"}:
        return f" OFFSET {ph} ROWS FETCH NEXT {ph} ROWS ONLY", [offset, limit]
    return f" LIMIT {ph} OFFSET {ph}", [limit, offset]


def build_count_sql(
    kind: str,
    qualified_table: str,
    where_parts: list[str],
    where_params: list[Any],
) -> SqlStatement:
    """SELECT COUNT(*) с теми же фильтрами, что и выборка страницы."""
    sql = f"SELECT COUNT(*) AS total FROM {qualified_table}{_where(kind, where_parts)}"
    return SqlStatement(sql=sql, params=list(where_params))


def build_select_sql(
    kind: str,
    qualified_table: str,
    columns: list[str],
    where_parts: list[str],
    where_params: list[Any],
    sorts: list[tuple[str, str]],
    *,
    limit: int,
    offset: int,
    quote_columns: bool = True,
) -> SqlStatement:
    """SELECT страницы строк.

    quote_columns=False - элементы columns уже собраны как SQL-выражения
    (например, 'NULL AS "blob"' для пропуска BLOB-колонок, Этап 36) и
    используются как есть, без экранирования.
    """
    if columns:
        if quote_columns:
            select_list = ", ".join(quote_ident(kind, name) for name in columns)
        else:
            select_list = ", ".join(columns)
    else:
        select_list = "*"
    order = build_order_by(kind, sorts)
    if kind in {"mssql", "db2"} and not order:
        order = " ORDER BY (SELECT 1)" if kind == "mssql" else " ORDER BY 1"
    limit_sql, limit_params = build_limit(kind, limit=limit, offset=offset)
    sql = (
        f"SELECT {select_list} FROM {qualified_table}"
        f"{_where(kind, where_parts)}{order}{limit_sql}"
    )
    return SqlStatement(sql=sql, params=[*where_params, *limit_params])


def build_insert_sql(
    kind: str,
    qualified_table: str,
    columns: list[str],
) -> str:
    """INSERT одной строки. Пустой список колонок вставляет значения по умолчанию."""
    if not columns:
        if kind == "mysql":
            return f"INSERT INTO {qualified_table} () VALUES ()"
        return f"INSERT INTO {qualified_table} DEFAULT VALUES"
    col_sql = ", ".join(quote_ident(kind, name) for name in columns)
    values_sql = ", ".join(placeholder(kind) for _ in columns)
    return f"INSERT INTO {qualified_table} ({col_sql}) VALUES ({values_sql})"


def build_update_sql(kind: str, qualified_table: str, columns: list[str], where_sql: str) -> str:
    """UPDATE с уже собранным условием ключа."""
    assignments = ", ".join(f"{quote_ident(kind, name)} = {placeholder(kind)}" for name in columns)
    return f"UPDATE {qualified_table} SET {assignments} WHERE {where_sql}"


def build_delete_sql(kind: str, qualified_table: str, where_sql: str) -> str:
    """DELETE по условию ключа."""
    return f"DELETE FROM {qualified_table} WHERE {where_sql}"
