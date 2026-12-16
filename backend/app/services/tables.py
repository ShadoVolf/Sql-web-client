"""Чтение таблиц источника: пагинация, сортировка, фильтры, поиск (P2.1)."""

from __future__ import annotations

import base64
import binascii
import csv
import io
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.core.config import get_settings
from app.db.adapters.base import (
    ColumnInfo,
    ConnectionAdapter,
    IndexInfo,
    QueryExecutionError,
    ReadOnlyViolationError,
)
from app.models.tables import ColumnFilter, RowDelete, RowInsert, RowUpdate, SortSpec
from app.services.sql_dialect import (
    build_count_sql,
    build_delete_sql,
    build_filter_clause,
    build_insert_sql,
    build_select_sql,
    build_update_sql,
    escape_like,
    like_escape_clause,
    placeholder,
    qualify_table,
    quote_ident,
    text_expr,
)
from app.services.values import coerce_value, family_of, humanize_query_error


@dataclass(slots=True)
class TablePage:
    """Страница строк таблицы вместе с метаданными колонок."""

    table: str
    database: str | None
    schema: str | None
    columns: list[ColumnInfo]
    primary_key: list[str]
    # BLOB-колонки страницы: их значения не читались из БД (Этап 36)
    blob_columns: list[str]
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


# Заглушка вместо содержимого BLOB в строках таблицы (Этап 36). Двоичные
# поля бывают мегабайтными, и их чтение вместе со страницей строк делало
# загрузку таблиц с BLOB-полями недопустимо долгой. Теперь сервер не
# читает BLOB-колонки вовсе (SELECT ... NULL AS <blob>), а фронтенд по
# строке-заглушке понимает, что значение не загружено, и рисует кнопку
# «Открыть» - содержимое подгружается точечным запросом только для
# одной ячейки (см. read_blob_cell / write_blob_cell ниже).
BLOB_PLACEHOLDER = "__blob__"

# Признак NULL в заглушке: NULL BLOB и нечитанный BLOB выглядят одинаково
# в гриде, но редактору важно показать разницу (NULL = пусто в БД,
# нечитанный = надо запросить с сервера). Заглушки различаются значением.
BLOB_NULL_PLACEHOLDER = "__blob_null__"

# Служебный алиас колонки-флага «BLOB IS NULL» в SELECT страницы строк:
# (col IS NULL) AS "__blob_isnull__<col>" - дешевая проверка на уровне СУБД
# без чтения самого BLOB; отличает NULL-поле от заполненного нечитанного.
BLOB_ISNULL_PREFIX = "__blob_isnull__"


def blob_isnull_alias(kind: str, column: str) -> str:
    """Экранированный алиас флага NULL для BLOB-колонки."""
    return quote_ident(kind, BLOB_ISNULL_PREFIX + column)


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
            # Полнотекстовый поиск не читает BLOB-колонки (Этап 36): их
            # значения не загружаются страницей, CAST большого BLOB к тексту
            # лишь замедляет запрос, а осмысленного совпадения не дает.
            if family_of(column.data_type) == "binary":
                continue
            ors.append(
                f"{text_expr(kind, quote_ident(kind, column.name))} "
                f"LIKE {placeholder(kind)} {like_escape_clause(kind)}"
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
    blob_columns = _blob_column_names(columns)
    where_parts, where_params = _compile_where(kind, columns, filters or [], search)
    order = _compile_sorts(columns, sorts or [])
    qualified = qualify_table(kind, canonical_table, database=database, schema=schema)
    count_stmt = build_count_sql(kind, qualified, where_parts, where_params)
    count_result = adapter.select(count_stmt.sql, count_stmt.params)
    total = int(count_result.rows[0][0]) if count_result.rows else 0
    offset = (page - 1) * page_size
    # Этап 36 (задача 1): BLOB-колонки не читаются из БД - вместо них
    # SELECT возвращает NULL, который ниже превращается в заглушку. Это
    # убирает главную причину медленной загрузки таблиц с BLOB-полями.
    select_stmt = build_select_sql(
        kind,
        qualified,
        _select_list_with_blob_placeholders(kind, columns, blob_columns),
        where_parts,
        where_params,
        order,
        limit=page_size,
        offset=offset,
        quote_columns=False,
    )
    page_result = adapter.select(select_stmt.sql, select_stmt.params)
    names = page_result.columns or [column.name for column in columns]
    blob_set = set(blob_columns)
    rows = []
    for row in page_result.rows:
        item: dict[str, Any] = {}
        isnull_flags: dict[str, bool] = {}
        # Первый проход: собрать служебные флаги "BLOB IS NULL"
        for index, value in enumerate(row):
            name = names[index] if index < len(names) else f"col{index}"
            if name.startswith(BLOB_ISNULL_PREFIX):
                isnull_flags[name[len(BLOB_ISNULL_PREFIX) :]] = bool(value)
        # Второй проход: собрать строку (без служебных флагов)
        for index, value in enumerate(row):
            name = names[index] if index < len(names) else f"col{index}"
            if name.startswith(BLOB_ISNULL_PREFIX):
                continue
            if name in blob_set:
                # нечитаемое BLOB-поле; NULL BLOB отличается по флагу
                item[name] = (
                    BLOB_NULL_PLACEHOLDER
                    if isnull_flags.get(name, False)
                    else BLOB_PLACEHOLDER
                )
            else:
                item[name] = json_safe(value)
        rows.append(item)
    duration_ms = int((monotonic() - started) * 1000)
    return TablePage(
        table=canonical_table,
        database=database,
        schema=schema,
        columns=columns,
        primary_key=[column.name for column in columns if column.primary_key],
        blob_columns=blob_columns,
        rows=rows,
        total=total,
        page=page,
        page_size=page_size,
        duration_ms=max(duration_ms, page_result.duration_ms),
    )


@dataclass(slots=True)
class ChangeBatchResult:
    """Итог пакетного изменения таблицы в одной транзакции."""

    table: str
    updated: int
    inserted: int
    deleted: int
    duration_ms: int


def _blob_column_names(columns: list[ColumnInfo]) -> list[str]:
    """Имена BLOB-колонок таблицы (семейство binary из values.py)."""
    return [column.name for column in columns if family_of(column.data_type) == "binary"]


def _select_list_with_blob_placeholders(
    kind: str,
    columns: list[ColumnInfo],
    blob_columns: list[str],
    *,
    with_null_flag: bool = True,
) -> list[str]:
    """Список SELECT для страницы строк: BLOB-колонки заменены на NULL.

    Задача 1 (Этап 36): BLOB-поля не читаются из БД при загрузке таблиц -
    вместо двоичного содержимого СУБД возвращает NULL. Чтобы отличить
    NULL BLOB от заполненного, рядом добавляется служебный флаг
    (col IS NULL) AS "__blob_isnull__col" - чтения BLOB он не требует.
    with_null_flag=False (экспорт CSV/XLSX) флаг не добавляет.
    """
    blobs = set(blob_columns)
    parts: list[str] = []
    for column in columns:
        quoted = quote_ident(kind, column.name)
        if column.name in blobs:
            parts.append(f"NULL AS {quoted}")
            if with_null_flag:
                parts.append(
                    f"({quoted} IS NULL) AS {blob_isnull_alias(kind, column.name)}"
                )
        else:
            parts.append(quoted)
    return parts


def _key_clause(
    kind: str,
    columns: list[ColumnInfo],
    key: dict[str, Any],
    primary_key: list[str],
) -> tuple[str, list[Any]]:
    if not key:
        raise AppError(
            code="invalid_key",
            message="Не указан ключ строки",
            http_status=400,
        )
    canonical: dict[str, Any] = {}
    for name, value in key.items():
        column = _canonical_column(columns, name)
        canonical[column.name] = value
    if primary_key:
        missing = [name for name in primary_key if name not in canonical]
        if missing:
            joined = ", ".join(missing)
            raise AppError(
                code="invalid_key",
                message=f"Для изменения строки нужны колонки первичного ключа: {joined}",
                http_status=400,
            )
    parts: list[str] = []
    params: list[Any] = []
    ph = placeholder(kind)
    for name, value in canonical.items():
        quoted = quote_ident(kind, name)
        if value is None:
            parts.append(f"{quoted} IS NULL")
        else:
            parts.append(f"{quoted} = {ph}")
            params.append(value)
    return " AND ".join(parts), params


def _count_where(
    adapter: ConnectionAdapter, qualified: str, where_sql: str, params: list[Any]
) -> int:
    result = adapter.select(f"SELECT COUNT(*) FROM {qualified} WHERE {where_sql}", params)
    if not result.rows:
        return 0
    return int(result.rows[0][0])


def _coerce_mapping(
    columns: list[ColumnInfo],
    mapping: dict[str, Any],
    *,
    for_insert: bool,
    allow_null: bool,
) -> dict[str, Any]:
    """Проверяет имена и типы значений до обращения к СУБД."""
    prepared: dict[str, Any] = {}
    problems: list[str] = []
    for name, value in mapping.items():
        column = _canonical_column(columns, name)
        # Заглушки BLOB (Этап 36) не должны попадать в INSERT/UPDATE: это
        # служебные строки «значение не загружено», а не данные. BLOB-поля
        # редактируются отдельным точечным запросом (редактор BLOB).
        if (
            family_of(column.data_type) == "binary"
            and isinstance(value, str)
            and value in (BLOB_PLACEHOLDER, BLOB_NULL_PLACEHOLDER)
        ):
            raise AppError(
                code="value_validation",
                message=(
                    f"Колонка '{column.name}' содержит BLOB и редактируется "
                    "кнопкой «Открыть» (редактор BLOB), а не ячейкой таблицы"
                ),
                http_status=400,
            )
        try:
            prepared[column.name] = coerce_value(
                column,
                value,
                for_insert=for_insert,
                allow_null=allow_null,
            )
        except AppError as exc:
            problems.append(exc.message)
    if problems:
        raise AppError(
            code="value_validation",
            message="; ".join(problems),
            http_status=400,
        )
    return prepared


def apply_changes(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    database: str | None = None,
    updates: list[RowUpdate] | None = None,
    inserts: list[RowInsert] | None = None,
    deletes: list[RowDelete] | None = None,
) -> ChangeBatchResult:
    """Применяет удаления, обновления и вставки одним коммитом. Ошибка откатывает пакет."""
    if adapter.config.read_only:
        raise ReadOnlyViolationError()

    started = monotonic()
    canonical_table, schema = resolve_table(adapter, table, database)
    columns = _load_columns(adapter, canonical_table, database)
    primary_key = [column.name for column in columns if column.primary_key]
    qualified = qualify_table(kind, canonical_table, database=database, schema=schema)
    update_items = list(updates or [])
    insert_items = list(inserts or [])
    delete_items = list(deletes or [])

    if not update_items and not insert_items and not delete_items:
        return ChangeBatchResult(
            table=canonical_table,
            updated=0,
            inserted=0,
            deleted=0,
            duration_ms=int((monotonic() - started) * 1000),
        )

    updated = 0
    inserted = 0
    deleted = 0
    prepared_deletes = [
        _coerce_mapping(columns, item.key, for_insert=False, allow_null=True)
        for item in delete_items
    ]
    prepared_updates = [
        (
            _coerce_mapping(columns, item.key, for_insert=False, allow_null=True),
            _coerce_mapping(columns, item.values, for_insert=False, allow_null=False),
        )
        for item in update_items
    ]
    prepared_inserts = [
        _coerce_mapping(columns, item.values, for_insert=True, allow_null=False)
        for item in insert_items
    ]
    adapter.begin()
    try:
        for key in prepared_deletes:
            where_sql, where_params = _key_clause(kind, columns, key, primary_key)
            matched = _count_where(adapter, qualified, where_sql, where_params)
            if matched == 0:
                raise AppError(
                    code="row_not_found",
                    message="Строка для удаления не найдена",
                    http_status=404,
                )
            adapter.execute(build_delete_sql(kind, qualified, where_sql), where_params)
            deleted += matched

        for key, values in prepared_updates:
            if not values:
                raise AppError(
                    code="empty_update",
                    message="В обновлении строки нет изменяемых колонок",
                    http_status=400,
                )
            assignments = list(values)
            where_sql, where_params = _key_clause(kind, columns, key, primary_key)
            matched = _count_where(adapter, qualified, where_sql, where_params)
            if matched == 0:
                raise AppError(
                    code="row_not_found",
                    message="Строка для обновления не найдена",
                    http_status=404,
                )
            adapter.execute(
                build_update_sql(kind, qualified, assignments, where_sql),
                [*values.values(), *where_params],
            )
            updated += matched

        for values in prepared_inserts:
            adapter.execute(build_insert_sql(kind, qualified, list(values)), list(values.values()))
            inserted += 1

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

    return ChangeBatchResult(
        table=canonical_table,
        updated=updated,
        inserted=inserted,
        deleted=deleted,
        duration_ms=int((monotonic() - started) * 1000),
    )


@dataclass(slots=True)
class TableStructure:
    """Колонки, ключ, индексы и DDL таблицы."""

    table: str
    database: str | None
    schema: str | None
    columns: list[ColumnInfo]
    primary_key: list[str]
    indexes: list[IndexInfo]
    ddl: str


def _generated_ddl(
    kind: str,
    qualified: str,
    columns: list[ColumnInfo],
    indexes: list[IndexInfo],
    primary_key: list[str],
) -> str:
    """Собирает DDL по метаданным, если СУБД не отдает исходный текст."""
    lines: list[str] = []
    pk_names = set(primary_key)
    for column in columns:
        null_sql = "NULL" if column.nullable and column.name not in pk_names else "NOT NULL"
        default_sql = f" DEFAULT {column.default}" if column.default not in (None, "") else ""
        data_type = column.data_type or "TEXT"
        lines.append(f"    {quote_ident(kind, column.name)} {data_type} {null_sql}{default_sql}")
    if primary_key:
        pk_sql = ", ".join(quote_ident(kind, name) for name in primary_key)
        lines.append(f"    PRIMARY KEY ({pk_sql})")
    ddl = f"CREATE TABLE {qualified} (\n" + ",\n".join(lines) + "\n);"
    for index in indexes:
        if index.primary or not index.columns:
            continue
        unique = "UNIQUE " if index.unique else ""
        cols = ", ".join(quote_ident(kind, name) for name in index.columns)
        ddl += f"\nCREATE {unique}INDEX {quote_ident(kind, index.name)} ON {qualified} ({cols});"
    return ddl


def _native_ddl(
    adapter: ConnectionAdapter,
    kind: str,
    table: str,
    schema: str | None,
    database: str | None,
) -> str | None:
    """Исходный DDL, если драйвер умеет его вернуть. Иначе None."""
    try:
        if kind == "sqlite":
            schema_name = schema or database or "main"
            master = f"{quote_ident(kind, schema_name)}.sqlite_master"
            table_row = adapter.select(
                f"SELECT sql FROM {master} WHERE name = ? AND type IN ('table', 'view')",
                [table],
            )
            if not table_row.rows or not table_row.rows[0][0]:
                return None
            parts = [str(table_row.rows[0][0]).strip().rstrip(";")]
            index_rows = adapter.select(
                f"SELECT sql FROM {master} WHERE tbl_name = ? AND type = 'index' AND sql IS NOT NULL",
                [table],
            )
            for row in index_rows.rows:
                if row[0]:
                    parts.append(str(row[0]).strip().rstrip(";"))
            return ";\n".join(parts) + ";"
        if kind == "mysql":
            qualified = qualify_table(kind, table, database=database, schema=schema)
            created = adapter.select(f"SHOW CREATE TABLE {qualified}")
            if created.rows and len(created.rows[0]) > 1 and created.rows[0][1]:
                text = str(created.rows[0][1]).strip()
                return text if text.endswith(";") else text + ";"
        if kind == "mssql":
            schema_name = schema or "dbo"
            full_name = f"{schema_name}.{table}"
            if database:
                full_name = f"{database}.{full_name}"
            defined = adapter.select("SELECT OBJECT_DEFINITION(OBJECT_ID(?))", [full_name])
            if defined.rows and defined.rows[0][0]:
                text = str(defined.rows[0][0]).strip()
                return text if text.endswith(";") else text + ";"
    except QueryExecutionError:
        return None
    return None


def describe_table(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    database: str | None = None,
) -> TableStructure:
    """Возвращает колонки, первичный ключ, индексы и DDL таблицы."""
    canonical_table, schema = resolve_table(adapter, table, database)
    columns = _load_columns(adapter, canonical_table, database)
    indexes = adapter.get_indexes(canonical_table, database=database)
    primary_key = [column.name for column in columns if column.primary_key]
    if not primary_key:
        for index in indexes:
            if index.primary and index.columns:
                primary_key = list(index.columns)
                break
    qualified = qualify_table(kind, canonical_table, database=database, schema=schema)
    ddl = _native_ddl(adapter, kind, canonical_table, schema, database) or _generated_ddl(
        kind, qualified, columns, indexes, primary_key
    )
    return TableStructure(
        table=canonical_table,
        database=database,
        schema=schema,
        columns=columns,
        primary_key=primary_key,
        indexes=indexes,
        ddl=ddl,
    )


@dataclass(slots=True)
class CsvExportResult:
    """Результат выгрузки текущей выборки таблицы в CSV."""

    table: str
    database: str | None
    row_count: int
    duration_ms: int
    content: bytes


@dataclass(slots=True)
class XlsxExportResult:
    """Результат выгрузки текущей выборки таблицы в XLSX (Этап 25)."""

    table: str
    database: str | None
    row_count: int
    duration_ms: int
    content: bytes


def export_table_csv(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    database: str | None = None,
    sorts: list[SortSpec] | None = None,
    filters: list[ColumnFilter] | None = None,
    search: str = "",
    max_rows: int = 50000,
) -> CsvExportResult:
    """Формирует CSV (UTF-8 с BOM) для текущей выборки с учетом сортировки, фильтров и поиска."""
    started = monotonic()
    canonical_table, schema = resolve_table(adapter, table, database)
    columns = _load_columns(adapter, canonical_table, database)
    blob_columns = _blob_column_names(columns)
    where_parts, where_params = _compile_where(kind, columns, filters or [], search)
    order = _compile_sorts(columns, sorts or [])
    qualified = qualify_table(kind, canonical_table, database=database, schema=schema)
    select_stmt = build_select_sql(
        kind,
        qualified,
        _select_list_with_blob_placeholders(
            kind, columns, blob_columns, with_null_flag=False
        ),
        where_parts,
        where_params,
        order,
        limit=max_rows,
        offset=0,
        quote_columns=False,
    )
    result = adapter.select(select_stmt.sql, select_stmt.params)
    headers = result.columns or [column.name for column in columns]

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(headers)
    blob_set = set(blob_columns)
    for row in result.rows:
        writer.writerow(
            [
                "<BLOB>" if name in blob_set else ("" if value is None else json_safe(value))
                for name, value in zip(headers, row, strict=False)
            ]
        )

    duration_ms = int((monotonic() - started) * 1000)
    return CsvExportResult(
        table=canonical_table,
        database=database,
        row_count=len(result.rows),
        duration_ms=max(duration_ms, result.duration_ms),
        content=buffer.getvalue().encode("utf-8-sig"),
    )


def export_table_xlsx(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    database: str | None = None,
    sorts: list[SortSpec] | None = None,
    filters: list[ColumnFilter] | None = None,
    search: str = "",
    max_rows: int = 50000,
) -> XlsxExportResult:
    """Формирует XLSX для текущей выборки с учетом сортировки, фильтров и
    поиска (Этап 25: экспорт из редактора таблиц не только в CSV)."""
    started = monotonic()
    canonical_table, schema = resolve_table(adapter, table, database)
    columns = _load_columns(adapter, canonical_table, database)
    blob_columns = _blob_column_names(columns)
    where_parts, where_params = _compile_where(kind, columns, filters or [], search)
    order = _compile_sorts(columns, sorts or [])
    qualified = qualify_table(kind, canonical_table, database=database, schema=schema)
    select_stmt = build_select_sql(
        kind,
        qualified,
        _select_list_with_blob_placeholders(
            kind, columns, blob_columns, with_null_flag=False
        ),
        where_parts,
        where_params,
        order,
        limit=max_rows,
        offset=0,
        quote_columns=False,
    )
    result = adapter.select(select_stmt.sql, select_stmt.params)
    headers = result.columns or [column.name for column in columns]
    blob_set = set(blob_columns)
    rows = [
        [
            "<BLOB>" if name in blob_set else (None if value is None else json_safe(value))
            for name, value in zip(headers, row, strict=False)
        ]
        for row in result.rows
    ]

    from app.services.export import export_rows_to_xlsx

    content = export_rows_to_xlsx(headers, rows, sheet_name=canonical_table[:31] or "Result")
    duration_ms = int((monotonic() - started) * 1000)
    return XlsxExportResult(
        table=canonical_table,
        database=database,
        row_count=len(rows),
        duration_ms=max(duration_ms, result.duration_ms),
        content=content,
    )


# --- Редактор BLOB-полей (Этап 36, задача 2) ---------------------------


@dataclass(slots=True)
class BlobCell:
    """Значение одной BLOB-ячейки таблицы."""

    table: str
    column: str
    is_null: bool
    data: bytes
    duration_ms: int


def decode_base64_or_error(value: str) -> bytes:
    """Декодирует base64-значение BLOB или поднимает понятную ошибку."""
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AppError(
            code="value_validation",
            message="Значение BLOB не является корректным base64",
            http_status=400,
        ) from exc


def read_blob_cell(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    column: str,
    key: dict[str, Any],
    database: str | None = None,
) -> BlobCell:
    """Читает содержимое одной BLOB-ячейки по ключу строки (редактор BLOB).

    Точечный запрос SELECT <column> FROM <table> WHERE <key>: в отличие от
    страницы строк, здесь читается именно двоичное содержимое. Значения
    ключа проходят тот же контроль, что и в apply_changes (имена сверяются
    с метаданными, placeholders - параметрами).
    """
    started = monotonic()
    canonical_table, schema = resolve_table(adapter, table, database)
    columns = _load_columns(adapter, canonical_table, database)
    target = _canonical_column(columns, column)
    if family_of(target.data_type) != "binary":
        raise AppError(
            code="invalid_column",
            message=f"Колонка '{target.name}' не является BLOB-полем",
            http_status=400,
        )
    primary_key = [column.name for column in columns if column.primary_key]
    where_sql, where_params = _key_clause(kind, columns, key, primary_key)
    qualified = qualify_table(kind, canonical_table, database=database, schema=schema)
    stmt = adapter.select(
        f"SELECT {quote_ident(kind, target.name)} FROM {qualified} WHERE {where_sql}",
        where_params,
    )
    if not stmt.rows:
        raise AppError(
            code="row_not_found",
            message="Строка не найдена",
            http_status=404,
        )
    value = stmt.rows[0][0]
    if isinstance(value, memoryview):
        value = bytes(value)
    elif isinstance(value, bytearray):
        value = bytes(value)
    elif value is not None and not isinstance(value, bytes):
        # нечеткие драйверы могут вернуть строку
        value = str(value).encode("utf-8", "replace")
    if value is None:
        duration_ms = int((monotonic() - started) * 1000)
        return BlobCell(
            table=canonical_table,
            column=target.name,
            is_null=True,
            data=b"",
            duration_ms=max(duration_ms, stmt.duration_ms),
        )
    limit = get_settings().blob_max_bytes
    if len(value) > limit:
        raise AppError(
            code="blob_too_large",
            message=(
                f"Значение BLOB ({len(value)} байт) больше лимита редактора "
                f"({limit} байт); увеличьте настройку BLOB_MAX_BYTES"
            ),
            http_status=413,
        )
    duration_ms = int((monotonic() - started) * 1000)
    return BlobCell(
        table=canonical_table,
        column=target.name,
        is_null=False,
        data=value,
        duration_ms=max(duration_ms, stmt.duration_ms),
    )


def write_blob_cell(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    column: str,
    key: dict[str, Any],
    value: bytes | None,
    database: str | None = None,
) -> BlobCell:
    """Записывает содержимое одной BLOB-ячейки (bytes или NULL) по ключу строки.

    Одна ячейка - одна транзакция. Значение ключа сверяется с метаданными
    так же, как в apply_changes; колонка обязана быть BLOB-полем.
    """
    if adapter.config.read_only:
        raise ReadOnlyViolationError()
    started = monotonic()
    canonical_table, schema = resolve_table(adapter, table, database)
    columns = _load_columns(adapter, canonical_table, database)
    target = _canonical_column(columns, column)
    if family_of(target.data_type) != "binary":
        raise AppError(
            code="invalid_column",
            message=f"Колонка '{target.name}' не является BLOB-полем",
            http_status=400,
        )
    if value is not None:
        limit = get_settings().blob_max_bytes
        if len(value) > limit:
            raise AppError(
                code="blob_too_large",
                message=(
                    f"Записываемое значение BLOB ({len(value)} байт) больше лимита "
                    f"редактора ({limit} байт); увеличьте настройку BLOB_MAX_BYTES"
                ),
                http_status=413,
            )
    primary_key = [column.name for column in columns if column.primary_key]
    prepared_key = _coerce_mapping(columns, key, for_insert=False, allow_null=True)
    where_sql, where_params = _key_clause(kind, columns, prepared_key, primary_key)
    qualified = qualify_table(kind, canonical_table, database=database, schema=schema)
    matched = _count_where(adapter, qualified, where_sql, where_params)
    if matched == 0:
        raise AppError(
            code="row_not_found",
            message="Строка не найдена",
            http_status=404,
        )
    if matched > 1:
        raise AppError(
            code="ambiguous_row",
            message=(
                f"Ключ строки соответствует {matched} строкам; уточните ключ "
                "(добавьте колонки первичного ключа)"
            ),
            http_status=400,
        )
    adapter.begin()
    try:
        adapter.execute(
            f"UPDATE {qualified} SET {quote_ident(kind, target.name)} = "
            f"{placeholder(kind)} WHERE {where_sql}",
            [value, *where_params],
        )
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
    return BlobCell(
        table=canonical_table,
        column=target.name,
        is_null=value is None,
        data=value or b"",
        duration_ms=duration_ms,
    )
