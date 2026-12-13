"""Движок синхронизации данных между источниками (Этап 6).

Четыре режима (P6.4-P6.7):
- replace:         транзакционная замена всех данных приемника данными источника;
- upsert:          обновление существующих строк по ключу, вставка отсутствующих;
- insert_missing:  вставка только строк, отсутствующих в приемнике по ключу;
- track_changes:   поиск измененных строк (контрольная сумма или колонка
                   модификации) и журнал изменений по строкам.

Движок читает источник страницами по batch_size строк (P6.9), приводит
значения к типам приемника (P6.8), применяет изменения пакетами в отдельных
транзакциях и пишет детальный журнал sync_details по каждой строке и
операции (P6.10). Пробный прогон (dry run, P6.13) выполняет всю логику
обнаружения изменений, но не пишет в приемник.

Пагинация страниц построена на OFFSET по стабильной сортировке (ключи,
затем первичный ключ источника), поэтому корректна, пока источник не
меняется во время прогона.
"""

from __future__ import annotations

import json
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import ColumnInfo, ConnectionAdapter, ReadOnlyViolationError
from app.services.audit import log_error, log_operation
from app.services.connections import get_connection, get_connection_config
from app.services.events import publish_event
from app.services.sql_dialect import (
    build_insert_sql,
    build_limit,
    build_update_sql,
    placeholder,
    qualify_table,
    quote_ident,
)
from app.services.sync_control import (
    SYNC_RUN_REGISTRY,
    SyncCancelledError,
    SyncStopOnError,
)
from app.services.sync_convert import (
    NO_DDL_KINDS,
    build_create_table_sql,
    convert_value,
    family_of,
    map_type_for_create,
    mod_value_changed,
    row_checksum,
)
from app.services.sync_live_log import LIVE_LOG_STORE
from app.services.sync_runs import add_sync_details, finish_sync_run, try_start_sync_run
from app.services.sync_tasks import KEYED_SYNC_MODES, SyncTaskRecord, get_sync_task
from app.services.tables import resolve_table

logger = logging.getLogger(__name__)

SYNC_MODES: tuple[str, ...] = ("replace", "upsert", "insert_missing", "track_changes")

# Сколько образцов планируемых изменений писать в журнал при пробном прогоне
MAX_DRY_RUN_SAMPLES = 50

DEFAULT_BATCH_SIZE = 500


# ---------- Точки синхронизации ----------


@dataclass(slots=True)
class ResolvedEndpoint:
    """Подключенный конец синхронизации с метаданными таблицы."""

    connection_id: int
    connection_name: str
    kind: str
    database: str | None
    table: str
    schema: str | None
    qualified: str
    columns: list[ColumnInfo]
    adapter: ConnectionAdapter
    read_only: bool
    # Таблицы приемника еще нет: в пробном прогоне/сравнении структур вместо
    # реальных колонок используются предложенные (как будут созданы), а при
    # боевом прогоне таблица создается до начала переноса (Этап 24)
    would_create: bool = False

    def column(self, name: str) -> ColumnInfo | None:
        folded = name.casefold()
        for column in self.columns:
            if column.name.casefold() == folded:
                return column
        return None

    @property
    def primary_key(self) -> list[str]:
        return [column.name for column in self.columns if column.primary_key]


def _resolve_endpoint(
    spec: dict[str, Any],
    adapter: ConnectionAdapter,
    kind: str,
    connection_name: str,
    read_only: bool,
) -> ResolvedEndpoint:
    """Проверяет таблицу точки синхронизации и собирает метаданные."""
    database = spec.get("database") or None
    table_name = str(spec.get("table") or "").strip()
    canonical, schema = resolve_table(adapter, table_name, database)
    columns = adapter.list_columns(canonical, database=database)
    if not columns:
        raise AppError(
            code="table_not_found",
            message=f"Таблица '{table_name}' не найдена или не содержит колонок",
            http_status=404,
        )
    qualified = qualify_table(kind, canonical, database=database, schema=schema)
    return ResolvedEndpoint(
        connection_id=int(spec["connection_id"]),
        connection_name=connection_name,
        kind=kind,
        database=database,
        table=canonical,
        schema=schema,
        qualified=qualified,
        columns=columns,
        adapter=adapter,
        read_only=read_only,
    )


def _resolve_target_endpoint(
    task: SyncTaskRecord,
    src: ResolvedEndpoint,
    adapter: ConnectionAdapter,
    kind: str,
    connection_name: str,
    read_only: bool,
    *,
    dry_run: bool = False,
) -> ResolvedEndpoint:
    """Разрешает таблицу приемника; при опции create_target_table создает ее.

    Этап 24: если таблицы приемника нет и включена опция
    options.create_target_table, таблица создается по структуре источника
    (те же колонки с отображением типов и первичный ключ) до начала переноса.
    Пустое имя таблицы приемника означает «как у источника». В пробном прогоне
    и сравнении структур таблица не создается: вместо реальных колонок
    возвращаются предложенные, endpoint помечается would_create=True.

    Возвращает (endpoint, created) - created=True, если таблица была создана
    этим вызовом в боевом режиме.
    """
    spec = dict(task.target)
    database = spec.get("database") or None
    requested = str(spec.get("table") or "").strip()
    table_name = requested or src.table
    columns: list[ColumnInfo] = []
    canonical = table_name
    schema: str | None = None
    try:
        canonical, schema = resolve_table(adapter, table_name, database)
        columns = adapter.list_columns(canonical, database=database)
    except AppError as exc:
        if exc.code != "table_not_found":
            raise
        # Таблицы нет: разделяем префикс схемы вручную ("dbo.new" -> схема dbo,
        # имя new), иначе qualify_table экранирует имя с точкой целиком
        if "." in table_name:
            schema_hint, bare = table_name.split(".", 1)
            if schema_hint.strip() and bare.strip():
                canonical = bare.strip()
                schema = schema_hint.strip()

    if columns:
        endpoint = _resolve_endpoint(
            spec | {"table": canonical}, adapter, kind, connection_name, read_only
        )
        return endpoint, False

    if not task.options.get("create_target_table"):
        raise AppError(
            code="table_not_found",
            message=(
                f"Таблица '{table_name}' не найдена в приемнике или не содержит колонок. "
                "Включите опцию «Создавать таблицу приемника», чтобы таблица была "
                "создана автоматически по структуре источника"
            ),
            http_status=404,
        )
    if kind in NO_DDL_KINDS:
        raise AppError(
            code="sync_structure_unsupported",
            message=f"Формат {kind} не поддерживает создание таблиц",
            http_status=400,
        )
    if read_only:
        raise ReadOnlyViolationError("Подключение приемника открыто в режиме только для чтения")

    qualified = qualify_table(kind, canonical, database=database, schema=schema)
    if dry_run:
        # Пробный прогон и сравнение структур: предлагаем колонки, которые
        # появятся в приемнике (типы - по правилам отображения для этой СУБД)
        proposed = [
            ColumnInfo(
                name=column.name,
                data_type=map_type_for_create(column, kind),
                nullable=column.nullable,
                primary_key=column.primary_key,
            )
            for column in src.columns
        ]
        endpoint = ResolvedEndpoint(
            connection_id=int(spec["connection_id"]),
            connection_name=connection_name,
            kind=kind,
            database=database,
            table=canonical,
            schema=schema,
            qualified=qualified,
            columns=proposed,
            adapter=adapter,
            read_only=read_only,
            would_create=True,
        )
        return endpoint, False

    ddl = build_create_table_sql(kind, qualified, src.columns, src.primary_key)
    adapter.execute(ddl)
    try:
        # После создания перечитываем метаданные штатным резолвером:
        # resolve_table сам учтет префикс схемы и вернет каноническое имя
        endpoint = _resolve_endpoint(
            spec | {"table": table_name}, adapter, kind, connection_name, read_only
        )
    except AppError as exc:
        raise AppError(
            code="sync_create_table_failed",
            message=(f"Таблица приемника '{table_name}' создана, но не читается: {exc.message}"),
            http_status=400,
        ) from exc
    return endpoint, True


@dataclass(slots=True)
class ColumnPair:
    """Связка колонок источник -> приемник."""

    source: ColumnInfo
    target: ColumnInfo
    to_create: bool = False  # колонки приемника нет, будет создана (P6.3)


@dataclass(slots=True)
class SyncMapping:
    """Разобранная карта колонок и ключей задачи синхронизации."""

    pairs: list[ColumnPair]
    missing_target: list[ColumnInfo]  # колонки источника без колонки приемника
    unmapped_target: list[ColumnInfo]  # колонки приемника вне карты
    key_pairs: list[ColumnPair]
    issues: list[str] = field(default_factory=list)

    @property
    def source_columns(self) -> list[str]:
        return [pair.source.name for pair in self.pairs]

    @property
    def source_key_names(self) -> list[str]:
        return [pair.source.name for pair in self.key_pairs]

    @property
    def target_key_names(self) -> list[str]:
        return [pair.target.name for pair in self.key_pairs]

    def index_by_source(self, name: str) -> int | None:
        folded = name.casefold()
        for index, pair in enumerate(self.pairs):
            if pair.source.name.casefold() == folded:
                return index
        return None

    def index_by_target(self, name: str) -> int | None:
        folded = name.casefold()
        for index, pair in enumerate(self.pairs):
            if pair.target.name.casefold() == folded:
                return index
        return None


def _require_column(endpoint: ResolvedEndpoint, name: str, what: str) -> ColumnInfo:
    column = endpoint.column(name)
    if column is None:
        raise AppError(
            code="sync_column_not_found",
            message=f"Колонка {name!r} не найдена в таблице {what} '{endpoint.table}'",
            http_status=400,
        )
    return column


def build_mapping(
    task: SyncTaskRecord,
    src: ResolvedEndpoint,
    dst: ResolvedEndpoint,
) -> SyncMapping:
    """Строит карту колонок источник -> приемник и ключи (P6.2)."""
    issues: list[str] = []
    explicit = task.column_map or {}
    pairs: list[ColumnPair] = []
    used_target: set[str] = set()
    missing_target: list[ColumnInfo] = []

    def _synthetic(src_column: ColumnInfo, name: str) -> ColumnPair:
        # тип колонки приемника вычисляется сразу: нужен для преобразования
        # значений и контрольных сумм, в том числе при пробном прогоне
        target = ColumnInfo(
            name=name,
            data_type=map_type_for_create(src_column, dst.kind),
            nullable=True,
        )
        return ColumnPair(source=src_column, target=target, to_create=True)

    if explicit:
        for src_name, dst_name in explicit.items():
            src_column = _require_column(src, src_name, "источника")
            if dst_name.casefold() in used_target:
                issues.append(f"несколько колонок источника отображены в {dst_name!r}")
                continue
            target = dst.column(dst_name)
            if target is not None:
                pairs.append(ColumnPair(source=src_column, target=target))
                used_target.add(dst_name.casefold())
            elif task.auto_add_columns:
                pairs.append(_synthetic(src_column, dst_name))
                used_target.add(dst_name.casefold())
                missing_target.append(src_column)
            else:
                issues.append(f"колонка приемника {dst_name!r} не найдена (автосоздание выключено)")
    else:
        # автокарта: совпадающие имена плюс недостающие колонки приемника
        for src_column in src.columns:
            target = dst.column(src_column.name)
            if target is not None:
                pairs.append(ColumnPair(source=src_column, target=target))
                used_target.add(target.name.casefold())
            elif task.auto_add_columns:
                pairs.append(_synthetic(src_column, src_column.name))
                used_target.add(src_column.name.casefold())
                missing_target.append(src_column)
            # без автосоздания колонка просто не попадает в карту

    if not pairs:
        issues.append("карта колонок пуста: нет совпадающих колонок источник -> приемник")

    key_pairs: list[ColumnPair] = []
    for key_name in task.key_columns:
        index = next(
            (
                i
                for i, pair in enumerate(pairs)
                if pair.source.name.casefold() == key_name.casefold()
            ),
            None,
        )
        if index is None:
            issues.append(f"ключевая колонка {key_name!r} отсутствует в карте колонок")
            continue
        pair = pairs[index]
        if pair.to_create:
            issues.append(f"ключевая колонка {key_name!r} не существует в приемнике")
            continue
        key_pairs.append(pair)

    if task.mode in KEYED_SYNC_MODES and task.key_columns and not key_pairs:
        issues.append("ключевые колонки не разрешены")

    unmapped_target = [
        column for column in dst.columns if column.name.casefold() not in used_target
    ]
    return SyncMapping(
        pairs=pairs,
        missing_target=missing_target,
        unmapped_target=unmapped_target,
        key_pairs=key_pairs,
        issues=issues,
    )


# ---------- Сравнение структур (P6.2) ----------


def _column_view(column: ColumnInfo) -> dict[str, Any]:
    return {
        "name": column.name,
        "type": column.data_type or "TEXT",
        "family": family_of(column.data_type or "TEXT"),
        "nullable": column.nullable,
        "primary_key": column.primary_key,
    }


def _endpoint_view(endpoint: ResolvedEndpoint) -> dict[str, Any]:
    return {
        "connection_id": endpoint.connection_id,
        "connection_name": endpoint.connection_name,
        "kind": endpoint.kind,
        "database": endpoint.database,
        "table": endpoint.table,
        "columns": [_column_view(column) for column in endpoint.columns],
        "primary_key": endpoint.primary_key,
        # Этап 24: таблицы приемника нет, она будет создана при синхронизации
        "would_create": endpoint.would_create,
    }


def compare_endpoint_structures(
    task: SyncTaskRecord,
    src: ResolvedEndpoint,
    dst: ResolvedEndpoint,
) -> dict[str, Any]:
    """Отчет о сравнении структур таблиц источника и приемника (P6.2)."""
    mapping = build_mapping(task, src, dst)

    missing_in_target: list[dict[str, Any]] = []
    for column in mapping.missing_target:
        target_name = task.column_map.get(column.name, column.name)
        missing_in_target.append(
            {
                "source_column": column.name,
                "target_column": target_name,
                "source_type": column.data_type or "TEXT",
                "target_type": None,
                "suggested_type": map_type_for_create(column, dst.kind),
                "family": family_of(column.data_type or "TEXT"),
            }
        )

    type_mismatches: list[dict[str, Any]] = []
    for pair in mapping.pairs:
        if pair.to_create:
            continue
        src_family = family_of(pair.source.data_type or "TEXT")
        dst_family = family_of(pair.target.data_type or "TEXT")
        if src_family != dst_family:
            type_mismatches.append(
                {
                    "source_column": pair.source.name,
                    "target_column": pair.target.name,
                    "source_type": pair.source.data_type or "TEXT",
                    "target_type": pair.target.data_type or "TEXT",
                    "suggested_type": map_type_for_create(pair.source, dst.kind),
                    "family": dst_family,
                }
            )

    key_issues: list[str] = []
    if task.mode in KEYED_SYNC_MODES:
        for key_name in task.key_columns:
            if src.column(key_name) is None:
                key_issues.append(f"ключевой колонки {key_name!r} нет в источнике")
    key_issues.extend(mapping.issues)

    can_sync = (
        not key_issues and bool(mapping.pairs) and (not missing_in_target or task.auto_add_columns)
    )
    if dst.would_create and not key_issues and mapping.pairs:
        # Таблицы приемника нет, но будет создана целиком - синхронизация возможна
        can_sync = True

    # Этап 26: колонки, тип которых будет автоматически исправлен при
    # следующем прогоне (бинарный источник в не-бинарную колонку приемника)
    type_fixes = (
        column_type_fixes(dst, mapping) if bool(task.options.get("auto_fix_types", True)) else []
    )
    would_fix_report = [
        {key: value for key, value in fix.items() if key != "sql"} for fix in type_fixes
    ]

    return {
        "source": _endpoint_view(src),
        "target": _endpoint_view(dst),
        "mapping": {pair.source.name: pair.target.name for pair in mapping.pairs},
        "missing_in_target": missing_in_target,
        "missing_in_source": [
            {"target_column": column.name, "target_type": column.data_type or "TEXT"}
            for column in mapping.unmapped_target
        ],
        "type_mismatches": type_mismatches,
        "would_fix_columns": would_fix_report,
        "auto_fix_types": bool(task.options.get("auto_fix_types", True)),
        "key_issues": key_issues,
        "can_sync": can_sync,
        "auto_add_columns": task.auto_add_columns,
        "columns_to_add": missing_in_target if task.auto_add_columns else [],
        "create_target_table": bool(task.options.get("create_target_table")),
    }


# ---------- Автосоздание колонок (P6.3) ----------


def build_add_column_sql(dst_kind: str, qualified: str, column_name: str, ddl_type: str) -> str:
    """ALTER TABLE ADD COLUMN в синтаксисе конкретной СУБД (P6.3).

    MSSQL не использует ключевое слово COLUMN, остальные СУБД его требуют.
    """
    quoted = quote_ident(dst_kind, column_name)
    if dst_kind == "mssql":
        return f"ALTER TABLE {qualified} ADD {quoted} {ddl_type}"
    return f"ALTER TABLE {qualified} ADD COLUMN {quoted} {ddl_type}"


def build_modify_column_sql(
    dst_kind: str,
    qualified: str,
    column_name: str,
    ddl_type: str,
    *,
    not_null: bool = False,
) -> str | None:
    """ALTER TABLE ... изменение типа существующей колонки приемника.

    Синтаксис смены типа колонки в диалекте конкретной СУБД. None - СУБД
    не умеет менять тип через ALTER (SQLite): там аффинити типов мягкие,
    любые значения хранятся как есть, смена типа не нужна.
    """
    quoted = quote_ident(dst_kind, column_name)
    if dst_kind == "mysql":
        null_sql = " NOT NULL" if not_null else " NULL"
        return f"ALTER TABLE {qualified} MODIFY COLUMN {quoted} {ddl_type}{null_sql}"
    if dst_kind == "mssql":
        null_sql = " NOT NULL" if not_null else " NULL"
        return f"ALTER TABLE {qualified} ALTER COLUMN {quoted} {ddl_type}{null_sql}"
    if dst_kind == "db2":
        return f"ALTER TABLE {qualified} ALTER COLUMN {quoted} SET DATA TYPE {ddl_type}"
    return None


def auto_add_missing_columns(
    dst: ResolvedEndpoint,
    mapping: SyncMapping,
) -> list[str]:
    """Создает недостающие колонки приемника с маппингом типов (P6.3).

    Возвращает список имен созданных колонок. Для файлового приемника DBF
    автосоздание невозможно - формат не поддерживает ALTER TABLE.
    """
    created: list[str] = []
    if not mapping.missing_target:
        return created
    if dst.kind == "dbf":
        raise AppError(
            code="sync_auto_add_unsupported",
            message="Формат DBF не позволяет добавлять колонки: "
            "создайте их в файле или отключите автосоздание",
            http_status=400,
        )
    for pair in mapping.pairs:
        if not pair.to_create:
            continue
        sql = build_add_column_sql(dst.kind, dst.qualified, pair.target.name, pair.target.data_type)
        dst.adapter.execute(sql)
        pair.to_create = False
        created.append(pair.target.name)
    return created


# ---------- Автокоррекция типов колонок (Этап 26) ----------


def _incompatible_binary_pairs(mapping: SyncMapping) -> list[ColumnPair]:
    """Колонки, чьи двоичные данные не помещаются в приемник.

    Источник бинарного семейства (rowversion, varbinary, binary, image) в
    не-бинарную колонку приемника (дату, текст, число): такие данные
    невозможно сохранить без потерь - колонку приемника нужно менять.
    Типичный случай: MSSQL TIMESTAMP (rowversion, 0x00000000036922C3) в
    MySQL TIMESTAMP/DATETIME/VARCHAR - ошибки 1292/1366.
    """
    return [
        pair
        for pair in mapping.pairs
        if not pair.to_create
        and family_of(pair.source.data_type or "TEXT") == "binary"
        and family_of(pair.target.data_type or "TEXT") != "binary"
    ]


def column_type_fixes(dst: ResolvedEndpoint, mapping: SyncMapping) -> list[dict[str, str]]:
    """Плановые исправления типов колонок приемника (без выполнения DDL).

    Для каждой несовместимой пары «бинарный источник -> не-бинарный
    приемник» вычисляется новый тип по правилам map_type_for_create и
    ALTER под диалект приемника. SQLite и файловые форматы не участвуют:
    аффинити SQLite хранит любые значения, файлам DDL недоступен.
    """
    if dst.kind in NO_DDL_KINDS or dst.kind == "sqlite":
        return []
    fixes: list[dict[str, str]] = []
    for pair in _incompatible_binary_pairs(mapping):
        new_type = map_type_for_create(pair.source, dst.kind)
        sql = build_modify_column_sql(
            dst.kind,
            dst.qualified,
            pair.target.name,
            new_type,
            not_null=not pair.target.nullable,
        )
        if sql is None:
            continue
        fixes.append(
            {
                "column": pair.target.name,
                "source_type": pair.source.data_type or "TEXT",
                "target_type": pair.target.data_type or "TEXT",
                "new_type": new_type,
                "sql": sql,
            }
        )
    return fixes


def apply_column_type_fixes(
    dst: ResolvedEndpoint,
    mapping: SyncMapping,
    fixes: list[dict[str, str]],
) -> list[str]:
    """Выполняет ALTER-ы автокоррекции и обновляет метаданные карты.

    Типы меняются до начала переноса данных. Метаданные колонки в карте
    обновляются по месту: объект ColumnInfo один и тот же в паре карты,
    списке колонок приемника и колонках сканирования, поэтому дальнейшие
    преобразования convert_value сразу видят новый бинарный тип.
    Возвращает список имен измененных колонок.
    """
    changed: list[str] = []
    for fix in fixes:
        dst.adapter.execute(fix["sql"])
        changed.append(fix["column"])
    for fix in fixes:
        for pair in mapping.pairs:
            if pair.to_create:
                continue
            if pair.target.name.casefold() == fix["column"].casefold():
                pair.target.data_type = fix["new_type"]
                if pair.source.max_length:
                    pair.target.max_length = pair.source.max_length
                break
    return changed


# ---------- Чтение страниц (P6.9) ----------


def _page_select(
    kind: str,
    qualified: str,
    columns: list[str],
    order_columns: list[str],
    limit: int,
    offset: int,
) -> tuple[str, list[Any]]:
    """SELECT страницы строк со стабильной сортировкой."""
    select_list = ", ".join(quote_ident(kind, name) for name in columns) or "*"
    order_sql = ", ".join(quote_ident(kind, name) for name in order_columns)
    limit_sql, limit_params = build_limit(kind, limit=limit, offset=offset)
    sql = f"SELECT {select_list} FROM {qualified} ORDER BY {order_sql}{limit_sql}"
    return sql, limit_params


def _iter_pages(
    adapter: ConnectionAdapter,
    kind: str,
    qualified: str,
    columns: list[str],
    order_columns: list[str],
    batch_size: int,
):
    """Генератор страниц строк по batch_size (P6.9)."""
    offset = 0
    while True:
        sql, params = _page_select(kind, qualified, columns, order_columns, batch_size, offset)
        result = adapter.select(sql, params)
        rows = result.rows
        if not rows:
            return
        yield rows
        if len(rows) < batch_size:
            return
        offset += batch_size


def _order_columns(endpoint: ResolvedEndpoint, base: list[str]) -> list[str]:
    """Колонки стабильной сортировки: базовые, затем первичный ключ."""
    ordered: list[str] = []
    folded: set[str] = set()
    for name in [*base, *endpoint.primary_key]:
        key = name.casefold()
        if key not in folded:
            folded.add(key)
            ordered.append(name)
    return ordered


def _count_rows(endpoint: ResolvedEndpoint) -> int:
    result = endpoint.adapter.select(f"SELECT COUNT(*) FROM {endpoint.qualified}")
    return int(result.rows[0][0]) if result.rows else 0


# ---------- Счетчики и журнал прогона ----------


@dataclass(slots=True)
class RunStats:
    """Счетчики одного прогона синхронизации."""

    processed: int = 0
    inserted: int = 0
    updated: int = 0
    deleted: int = 0
    unchanged: int = 0
    failed: int = 0
    scanned_target: int = 0
    target_only: int = 0
    to_insert: int = 0
    to_update: int = 0
    to_delete: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "processed": self.processed,
            "inserted": self.inserted,
            "updated": self.updated,
            "deleted": self.deleted,
            "unchanged": self.unchanged,
            "failed": self.failed,
            "scanned_target": self.scanned_target,
            "target_only": self.target_only,
            "to_insert": self.to_insert,
            "to_update": self.to_update,
            "to_delete": self.to_delete,
        }


def _key_display(key_values: list[Any]) -> str:
    return json.dumps(key_values, ensure_ascii=False, default=str)


def _hashable(value: Any) -> Any:
    if isinstance(value, memoryview):
        return bytes(value)
    if isinstance(value, bool):
        return int(value)
    return value


@dataclass(slots=True)
class _Op:
    """Одна запланированная операция записи в приемник."""

    action: str  # insert | update
    key: str  # отображение ключа строки для журнала
    sql: str
    params: list[Any]
    message: str


class _RunContext:
    """Состояние одного прогона: счетчики, журнал, прогресс."""

    def __init__(
        self,
        task: SyncTaskRecord,
        run_id: int,
        dry_run: bool,
        db_path: Any,
        stats: RunStats,
        *,
        stop_event: Any = None,
        stop_on_error: bool = False,
    ) -> None:
        self.task = task
        self.run_id = run_id
        self.dry_run = dry_run
        self.db_path = db_path
        self.stats = stats
        self.details: list[dict[str, Any]] = []
        self.samples = 0
        self.total_rows = 0
        # Остановка в процессе (Этап 12): событие ставит REST-эндпоинт,
        # движок проверяет его между пакетами и строками
        self.stop_event = stop_event
        # Опция «остановка при ошибке»: первая ошибка записи/преобразования
        # прерывает прогон со статусом error
        self.stop_on_error = bool(stop_on_error)

    def check_stop(self) -> None:
        """Бросает SyncCancelledError, если пользователь запросил остановку."""
        if self.stop_event is not None and self.stop_event.is_set():
            raise SyncCancelledError(f"Прогон #{self.run_id} остановлен пользователем")

    def check_error_stop(self) -> None:
        """Прерывает прогон при включенной опции «остановка при ошибке».

        Вызывается сразу после инкремента stats.failed: первая же ошибка
        преобразования или записи строк останавливает прогон (Этап 12).
        """
        if self.stop_on_error and self.stats.failed > 0:
            raise SyncStopOnError(
                f"Прогон #{self.run_id} остановлен по опции «остановка при ошибке»: "
                f"ошибок строк: {self.stats.failed}"
            )

    def detail(
        self,
        *,
        level: str,
        row_key: str | None,
        action: str,
        message: str,
    ) -> None:
        self.details.append(
            {"level": level, "row_key": row_key, "action": action, "message": message}
        )

    def log(
        self,
        message: str,
        *,
        level: str = "info",
        phase: str | None = None,
        status: str | None = None,
    ) -> None:
        """Строка живого лога: в память (REST-история) и в ws_events (WebSocket)."""
        entry = LIVE_LOG_STORE.append(
            run_id=self.run_id,
            task_id=self.task.id,
            task_name=self.task.name,
            dry_run=self.dry_run,
            level=level,
            message=message,
            phase=phase,
            status=status,
            stats=self.stats.as_dict(),
        )
        publish_event(
            {
                "type": "sync_log",
                "sync_task_id": self.task.id,
                "task_name": self.task.name,
                "sync_run_id": self.run_id,
                "mode": self.task.mode,
                "dry_run": self.dry_run,
                "phase": phase,
                "status": status,
                "entry": entry,
            },
            self.db_path,
        )

    def flush_details(self) -> None:
        add_sync_details(self.run_id, self.details, db_path=self.db_path)
        self.details = []

    def publish_progress(self, phase: str) -> None:
        publish_event(
            {
                "type": "sync_progress",
                "sync_task_id": self.task.id,
                "task_name": self.task.name,
                "sync_run_id": self.run_id,
                "mode": self.task.mode,
                "dry_run": self.dry_run,
                "phase": phase,
                "processed": self.stats.processed,
                "inserted": self.stats.inserted,
                "updated": self.stats.updated,
                "deleted": self.stats.deleted,
                "failed": self.stats.failed,
                "unchanged": self.stats.unchanged,
                "total": self.total_rows,
            },
            self.db_path,
        )


# ---------- Преобразование строк (P6.8) ----------


def _convert_row(mapping: SyncMapping, row: list[Any], dst: ResolvedEndpoint) -> list[Any]:
    """Приводит значения строки источника к типам колонок приемника (P6.8)."""
    return [
        convert_value(value, pair.target, dst.kind)
        for value, pair in zip(row, mapping.pairs, strict=True)
    ]


def _row_key_values(mapping: SyncMapping, row: list[Any]) -> list[Any]:
    """Значения ключевых колонок источника для отображения в журнале."""
    values: list[Any] = []
    for pair in mapping.key_pairs:
        index = mapping.index_by_source(pair.source.name)
        if index is not None:
            values.append(row[index])
    return values


def _key_of(mapping: SyncMapping, converted: list[Any]) -> tuple[Any, ...] | None:
    """Ключ строки в терминах колонок приемника; None при NULL в ключе."""
    key: list[Any] = []
    for pair in mapping.key_pairs:
        index = mapping.index_by_target(pair.target.name)
        if index is None:
            return None
        key.append(_hashable(converted[index]))
    if any(value is None for value in key):
        return None
    return tuple(key)


def _update_parts(
    dst: ResolvedEndpoint,
    mapping: SyncMapping,
) -> tuple[str, list[str]]:
    """SQL UPDATE и список изменяемых колонок (все, кроме ключевых)."""
    key_folded = {name.casefold() for name in mapping.target_key_names}
    set_names = [
        pair.target.name for pair in mapping.pairs if pair.target.name.casefold() not in key_folded
    ]
    ph = placeholder(dst.kind)
    where_sql = " AND ".join(
        f"{quote_ident(dst.kind, name)} = {ph}" for name in mapping.target_key_names
    )
    return build_update_sql(dst.kind, dst.qualified, set_names, where_sql), set_names


def _update_params(mapping: SyncMapping, converted: list[Any], set_names: list[str]) -> list[Any]:
    """Параметры UPDATE: значения изменяемых колонок, затем значения ключа."""
    params: list[Any] = []
    for name in set_names:
        index = mapping.index_by_target(name)
        if index is not None:
            params.append(converted[index])
    for pair in mapping.key_pairs:
        index = mapping.index_by_target(pair.target.name)
        if index is not None:
            params.append(converted[index])
    return params


# ---------- Применение операций ----------


def _apply_ops(ctx: _RunContext, dst: ResolvedEndpoint, ops: list[_Op]) -> None:
    """Применяет пакет операций в одной транзакции (P6.9).

    При сбое пакет откатывается целиком, затем строки повторяются по одной:
    сбой изолируется в конкретной строке и попадает в журнал (P6.10),
    остальные строки пакета применяются.
    """

    def _count_ok(op: _Op) -> None:
        if op.action == "insert":
            ctx.stats.inserted += 1
        else:
            ctx.stats.updated += 1
        ctx.detail(level="info", row_key=op.key, action=op.action, message=op.message)

    if not ops:
        return

    dst.adapter.begin()
    try:
        for op in ops:
            dst.adapter.execute(op.sql, op.params)
        dst.adapter.commit()
    except Exception:
        with suppress(Exception):
            dst.adapter.rollback()
        # повтор по одной строке: сбой изолируется в конкретной строке
        for op in ops:
            try:
                dst.adapter.begin()
                dst.adapter.execute(op.sql, op.params)
                dst.adapter.commit()
            except Exception as exc:
                with suppress(Exception):
                    dst.adapter.rollback()
                ctx.stats.failed += 1
                ctx.detail(
                    level="error",
                    row_key=op.key,
                    action=op.action,
                    message=f"Ошибка записи строки: {exc}",
                )
                ctx.log(
                    f"Строка {op.key}: ошибка записи ({op.action}): {exc}",
                    level="error",
                    phase="writing",
                )
                # «Остановка при ошибке»: прерываем сразу, не пробуя
                # оставшиеся строки пакета (Этап 12)
                ctx.check_error_stop()
            else:
                _count_ok(op)
        return

    for op in ops:
        _count_ok(op)


# ---------- Режимы синхронизации ----------


def _dry_sample(ctx: _RunContext, key_display: str, action: str) -> None:
    """Образец планируемого изменения для отчета пробного прогона (P6.13)."""
    if ctx.samples < MAX_DRY_RUN_SAMPLES:
        ctx.samples += 1
        ctx.detail(
            level="info",
            row_key=key_display,
            action=action,
            message="Планируемое изменение (пробный прогон)",
        )


def _run_replace(
    ctx: _RunContext,
    task: SyncTaskRecord,
    src: ResolvedEndpoint,
    dst: ResolvedEndpoint,
    mapping: SyncMapping,
) -> None:
    """Режим полной замены: транзакционная замена всех данных (P6.4)."""
    stats = ctx.stats
    batch_size = int(task.options.get("batch_size", DEFAULT_BATCH_SIZE))

    if ctx.dry_run:
        stats.to_delete = 0 if dst.would_create else _count_rows(dst)
        stats.to_insert = _count_rows(src)
        ctx.detail(
            level="info",
            row_key=None,
            action="dry_run",
            message=(
                f"Пробный прогон: будет удалено {stats.to_delete} строк приемника, "
                f"вставлено {stats.to_insert} строк источника"
            ),
        )
        ctx.flush_details()
        return

    insert_sql = build_insert_sql(
        dst.kind, dst.qualified, [pair.target.name for pair in mapping.pairs]
    )
    base_order = [name for name in task.key_columns if src.column(name) is not None]
    order = _order_columns(src, base_order or src.primary_key) or [
        pair.source.name for pair in mapping.pairs
    ]

    # Вся замена выполняется в одной транзакции: сбой откатывает все (P6.4)
    dst.adapter.begin()
    try:
        delete_result = dst.adapter.execute(f"DELETE FROM {dst.qualified}")
        stats.deleted = max(delete_result.row_count, 0)
        ctx.log(
            f"Полная замена: удалено {stats.deleted} строк приемника, начинаю вставку",
            phase="writing",
        )
        for page in _iter_pages(
            src.adapter, src.kind, src.qualified, mapping.source_columns, order, batch_size
        ):
            ctx.check_stop()
            for row in page:
                ctx.check_stop()
                stats.processed += 1
                key_values = _row_key_values(mapping, row)
                key_display = _key_display(key_values) if key_values else str(stats.processed)
                try:
                    values = _convert_row(mapping, row, dst)
                except (ValueError, TypeError, OverflowError, ArithmeticError) as exc:
                    stats.failed += 1
                    ctx.detail(
                        level="error",
                        row_key=key_display,
                        action="insert",
                        message=f"Ошибка преобразования строки: {exc}",
                    )
                    ctx.log(
                        f"Строка {key_display}: ошибка преобразования: {exc}",
                        level="error",
                        phase="writing",
                    )
                    ctx.check_error_stop()
                    # Замена атомарна (P6.4): если строку не удается привести к
                    # типам приемника, откатываем все целиком. Иначе DELETE
                    # зафиксируется, а упавшие вставки пропустятся - приемник
                    # потеряет данные.
                    raise AppError(
                        code="sync_row_conversion_failed",
                        message=(
                            f"Полная замена отменена: строка {key_display} не приводится "
                            f"к типам приемника ({exc}). Приемник не изменен."
                        ),
                        http_status=400,
                    ) from exc
                dst.adapter.execute(insert_sql, values)
                stats.inserted += 1
                ctx.detail(
                    level="info",
                    row_key=key_display,
                    action="insert",
                    message="Строка вставлена (полная замена)",
                )
            ctx.flush_details()
            ctx.publish_progress("writing")
            ctx.log(
                f"Записано {stats.inserted} из {ctx.total_rows} строк (пакет {batch_size})",
                phase="writing",
            )
        dst.adapter.commit()
    except Exception:
        with suppress(Exception):
            dst.adapter.rollback()
        raise


def _scan_target_keys(
    ctx: _RunContext,
    dst: ResolvedEndpoint,
    mapping: SyncMapping,
    extra_columns: list[str],
    mode: str,
) -> dict[tuple[Any, ...], Any]:
    """Индекс ключей приемника: ключ -> контрольная сумма, значение колонки
    модификации или факт наличия (P6.7).

    Значения приемника приводятся к типам колонок тем же convert_value, что
    и значения источника: иначе одни и те же данные в разных представлениях
    (bytes из MySQL BIT против bool, int из YEAR против str) дают разные
    ключи и контрольные суммы, и строки не находят себя в приемнике.
    """
    index: dict[tuple[Any, ...], Any] = {}
    if dst.would_create:
        # Пробный прогон с созданием таблицы (Этап 24): строк в приемнике нет,
        # читать из несуществующей таблицы не нужно - все строки источника
        # будут вставлены
        return index
    key_columns = mapping.target_key_names
    key_folded = {name.casefold() for name in key_columns}
    scan_columns = key_columns + [
        name for name in extra_columns if name.casefold() not in key_folded
    ]
    scan_column_infos = [dst.column(name) for name in scan_columns]
    order = _order_columns(dst, key_columns)
    batch_size = int(ctx.task.options.get("batch_size", DEFAULT_BATCH_SIZE))
    with_checksum = mode == "checksum"
    with_mod_column = mode == "mod_column"

    def _converted(value: Any, column: ColumnInfo | None) -> Any:
        if column is None:
            return value
        try:
            return convert_value(value, column, dst.kind)
        except (ValueError, TypeError, OverflowError, ArithmeticError):
            return value

    for page in _iter_pages(dst.adapter, dst.kind, dst.qualified, scan_columns, order, batch_size):
        for row in page:
            ctx.stats.scanned_target += 1
            values = [
                _converted(value, column)
                for value, column in zip(row, scan_column_infos, strict=False)
            ]
            key = tuple(_hashable(value) for value in values[: len(key_columns)])
            if with_checksum:
                index[key] = row_checksum(values)
            elif with_mod_column and len(values) > len(key_columns):
                # сырое значение: колонка модификации сравнивается с сырым значением источника
                index[key] = row[len(key_columns)]
            else:
                index[key] = None
        ctx.publish_progress("reading_target")
    ctx.log(f"Индекс приемника прочитан: {ctx.stats.scanned_target} строк", phase="reading_target")
    return index


def _changed_columns(
    mapping: SyncMapping,
    converted: list[Any],
    dst: ResolvedEndpoint,
) -> list[str]:
    """Имена колонок, изменившихся относительно строки приемника (P6.7).

    Строка приемника читается по ключу; если прочитать не удалось,
    возвращается пустой список (изменение уже зафиксировано суммой).
    """
    ph = placeholder(dst.kind)
    where_sql = " AND ".join(
        f"{quote_ident(dst.kind, name)} = {ph}" for name in mapping.target_key_names
    )
    key_params: list[Any] = []
    for pair in mapping.key_pairs:
        index = mapping.index_by_target(pair.target.name)
        if index is not None:
            key_params.append(converted[index])
    select_list = ", ".join(quote_ident(dst.kind, pair.target.name) for pair in mapping.pairs)
    try:
        result = dst.adapter.select(
            f"SELECT {select_list} FROM {dst.qualified} WHERE {where_sql}", key_params
        )
    except Exception:
        return []
    if not result.rows:
        return []
    target_row = list(result.rows[0])
    changed: list[str] = []
    for index, pair in enumerate(mapping.pairs):
        target_value = target_row[index]
        try:
            target_value = convert_value(target_value, pair.target, dst.kind)
        except (ValueError, TypeError, OverflowError, ArithmeticError):
            pass  # сырое значение: контрольная сумма посчитается по нему как есть
        if row_checksum([converted[index]]) != row_checksum([target_value]):
            changed.append(pair.target.name)
    return changed


def _run_keyed_mode(
    ctx: _RunContext,
    task: SyncTaskRecord,
    src: ResolvedEndpoint,
    dst: ResolvedEndpoint,
    mapping: SyncMapping,
) -> None:
    """Общая реализация режимов upsert, insert_missing и track_changes (P6.5-P6.7)."""
    stats = ctx.stats
    mode = task.mode
    options = task.options
    batch_size = int(options.get("batch_size", DEFAULT_BATCH_SIZE))

    detection = str(options.get("change_detection") or "checksum")
    mod_column = options.get("mod_column")
    mod_pair: ColumnPair | None = None
    if mode == "track_changes" and detection == "mod_column":
        mod_pair = next(
            (
                pair
                for pair in mapping.pairs
                if pair.source.name.casefold() == str(mod_column).casefold()
            ),
            None,
        )
        if mod_pair is None:
            raise AppError(
                code="invalid_sync_options",
                message=f"Колонка модификации {mod_column!r} отсутствует в карте колонок",
                http_status=400,
            )

    scan_mode = "plain"
    extra_columns: list[str] = []
    if mode == "track_changes" and detection == "checksum":
        scan_mode = "checksum"
        key_target_folded = {name.casefold() for name in mapping.target_key_names}
        # контрольная сумма считается по колонкам, существующим в приемнике:
        # колонки, которые только предстоит создать автосозданием (пробный
        # прогон), читать из приемника нельзя
        extra_columns = [
            pair.target.name
            for pair in mapping.pairs
            if not pair.to_create and pair.target.name.casefold() not in key_target_folded
        ]
    elif mod_pair is not None and not mod_pair.to_create:
        scan_mode = "mod_column"
        extra_columns = [mod_pair.target.name]
    elif mod_pair is not None:
        # пробный прогон: колонки модификации в приемнике еще нет, у всех
        # существующих строк она NULL, то есть источник всегда новее
        scan_mode = "mod_column"

    target_index = _scan_target_keys(ctx, dst, mapping, extra_columns, scan_mode)

    # порядок колонок контрольной суммы источника строго совпадает с порядком
    # сканирования приемника (ключи, затем остальные колонки), иначе суммы
    # одних и тех же строк не равны, если ключ стоит в карте не первым
    checksum_source_indexes: list[int] = [
        index
        for index in [
            mapping.index_by_target(name) for name in [*mapping.target_key_names, *extra_columns]
        ]
        if index is not None
    ]

    insert_sql = build_insert_sql(
        dst.kind, dst.qualified, [pair.target.name for pair in mapping.pairs]
    )
    update_sql, set_names = _update_parts(dst, mapping)
    mod_source_index = (
        mapping.index_by_source(mod_pair.source.name) if mod_pair is not None else None
    )
    order = _order_columns(src, mapping.source_key_names)

    ops: list[_Op] = []
    seen_keys: set[tuple[Any, ...]] = set()

    for page in _iter_pages(
        src.adapter, src.kind, src.qualified, mapping.source_columns, order, batch_size
    ):
        ctx.check_stop()
        for row in page:
            ctx.check_stop()
            stats.processed += 1
            raw_key = _row_key_values(mapping, row)
            key_display = _key_display(raw_key) if raw_key else str(stats.processed)
            try:
                converted = _convert_row(mapping, row, dst)
            except (ValueError, TypeError, OverflowError, ArithmeticError) as exc:
                stats.failed += 1
                ctx.detail(
                    level="error",
                    row_key=key_display,
                    action="convert",
                    message=f"Ошибка преобразования строки: {exc}",
                )
                ctx.log(
                    f"Строка {key_display}: ошибка преобразования: {exc}",
                    level="error",
                    phase="writing",
                )
                ctx.check_error_stop()
                continue

            key = _key_of(mapping, converted)
            if key is None:
                stats.failed += 1
                ctx.detail(
                    level="error",
                    row_key=key_display,
                    action="skip",
                    message="Строка пропущена: NULL в ключевой колонке",
                )
                ctx.log(
                    f"Строка {key_display} пропущена: NULL в ключевой колонке",
                    level="error",
                    phase="writing",
                )
                ctx.check_error_stop()
                continue

            exists_now = key in target_index or key in seen_keys
            seen_keys.add(key)  # все ключи источника: для target_only и дублей

            if mode == "insert_missing":
                if exists_now:
                    stats.unchanged += 1
                    if not ctx.dry_run:
                        ctx.detail(
                            level="info",
                            row_key=key_display,
                            action="skip",
                            message="Строка уже есть в приемнике",
                        )
                else:
                    if ctx.dry_run:
                        stats.to_insert += 1
                        _dry_sample(ctx, key_display, "would_insert")
                    else:
                        ops.append(
                            _Op(
                                action="insert",
                                key=key_display,
                                sql=insert_sql,
                                params=converted,
                                message="Строка отсутствует в приемнике - вставлена",
                            )
                        )
                continue

            if not set_names:
                # в карте только ключевые колонки: обновлять нечего
                stats.unchanged += 1
                if not ctx.dry_run:
                    ctx.detail(
                        level="info",
                        row_key=key_display,
                        action="skip",
                        message="Обновлять нечего: карта содержит только ключевые колонки",
                    )
                continue

            if mode == "upsert":
                if exists_now:
                    if ctx.dry_run:
                        stats.to_update += 1
                        _dry_sample(ctx, key_display, "would_update")
                    else:
                        ops.append(
                            _Op(
                                action="update",
                                key=key_display,
                                sql=update_sql,
                                params=_update_params(mapping, converted, set_names),
                                message="Строка существует в приемнике - обновлена по ключу",
                            )
                        )
                else:
                    if ctx.dry_run:
                        stats.to_insert += 1
                        _dry_sample(ctx, key_display, "would_insert")
                    else:
                        ops.append(
                            _Op(
                                action="insert",
                                key=key_display,
                                sql=insert_sql,
                                params=converted,
                                message="Строка отсутствует в приемнике - вставлена",
                            )
                        )
                continue

            # track_changes: поиск измененных строк (P6.7)
            if not exists_now:
                if ctx.dry_run:
                    stats.to_insert += 1
                    _dry_sample(ctx, key_display, "would_insert")
                else:
                    ops.append(
                        _Op(
                            action="insert",
                            key=key_display,
                            sql=insert_sql,
                            params=converted,
                            message="Новая строка - вставлена",
                        )
                    )
                continue

            if scan_mode == "checksum":
                changed = (
                    row_checksum([converted[i] for i in checksum_source_indexes])
                    != target_index[key]
                )
            elif scan_mode == "mod_column" and mod_source_index is not None:
                changed = mod_value_changed(row[mod_source_index], target_index[key])
            else:
                changed = False

            if changed:
                if ctx.dry_run:
                    stats.to_update += 1
                    _dry_sample(ctx, key_display, "would_update")
                else:
                    message = "Строка изменена - обновлена"
                    changed_cols = _changed_columns(mapping, converted, dst)
                    if changed_cols:
                        message = (
                            f"Строка изменена (колонки: {', '.join(changed_cols)}) - обновлена"
                        )
                    ops.append(
                        _Op(
                            action="update",
                            key=key_display,
                            sql=update_sql,
                            params=_update_params(mapping, converted, set_names),
                            message=message,
                        )
                    )
            else:
                stats.unchanged += 1
                if not ctx.dry_run:
                    ctx.detail(
                        level="info",
                        row_key=key_display,
                        action="skip",
                        message="Строка не изменилась",
                    )

        if not ctx.dry_run:
            _apply_ops(ctx, dst, ops)
            ops = []
        ctx.flush_details()
        ctx.publish_progress("writing")
        ctx.log(
            f"Обработано {stats.processed} из {ctx.total_rows} строк (пакет {batch_size}):"
            f" вставлено {stats.inserted}, обновлено {stats.updated}, ошибок {stats.failed}",
            phase="writing",
        )

    # Строки приемника, которых нет в источнике: журнал изменений (P6.7)
    if mode == "track_changes":
        for key in target_index:
            if key not in seen_keys:
                stats.target_only += 1
                ctx.detail(
                    level="warning",
                    row_key=_key_display(list(key)),
                    action="target_only",
                    message="Строка есть в приемнике, но отсутствует в источнике",
                )
        if stats.target_only:
            ctx.flush_details()


# ---------- Запуск прогона ----------


def run_sync(
    task: SyncTaskRecord,
    pool_manager: Any,
    *,
    db_path: Any = None,
    run_id: int | None = None,
    dry_run: bool = False,
    user: str = "sync",
    stop_event: Any = None,
    stop_on_error: bool | None = None,
) -> dict[str, Any]:
    """Выполняет один прогон задачи синхронизации и возвращает статистику.

    run_id - уже созданная запись прогона (ручной запуск из API); без нее
    прогон регистрируется здесь. Ошибка прогона записывается в sync_runs
    и error_log, исключение пробрасывается вызывающему коду.

    Остановка в процессе (Этап 12): прогон регистрируется в реестре активных
    прогонов (sync_control), REST-эндпоинт ставит событие остановки, движок
    корректно завершает прогон со статусом stopped между пакетами.
    Опция stop_on_error (Этап 12) прерывает прогон на первой ошибке строки:
    параметр запуска сильнее опции задачи options.stop_on_error.
    """
    if task.mode not in SYNC_MODES:
        raise AppError(
            code="invalid_sync_mode",
            message=f"Неизвестный режим синхронизации: {task.mode!r}",
            http_status=400,
        )

    if run_id is None:
        run_id = try_start_sync_run(task.id, mode=task.mode, dry_run=dry_run, db_path=db_path)
        if run_id is None:
            raise AppError(
                code="sync_task_already_running",
                message=f"Задача синхронизации '{task.name}' уже выполняется",
                http_status=409,
            )

    started = monotonic()
    stats = RunStats()
    # Реестр активных прогонов: дает REST-эндпоинту кнопку «Остановить».
    # Явно переданное событие (тесты, вызовы внутри приложения) имеет
    # приоритет над реестром, чтобы поданный сигнал не терялся.
    stop_event = stop_event or SYNC_RUN_REGISTRY.register(
        run_id=run_id,
        sync_task_id=task.id,
        task_name=task.name,
        dry_run=dry_run,
        user=user,
    )
    # «Остановка при ошибке»: параметр запуска сильнее опции задачи
    effective_stop_on_error = (
        bool(task.options.get("stop_on_error", False))
        if stop_on_error is None
        else bool(stop_on_error)
    )
    ctx = _RunContext(
        task,
        run_id,
        dry_run,
        db_path,
        stats,
        stop_event=stop_event,
        stop_on_error=effective_stop_on_error,
    )
    dst_conn_id = int(task.target["connection_id"])
    src_conn_id = int(task.source["connection_id"])

    run_kind = "пробный" if dry_run else "боевой"
    ctx.log(
        f"Прогон #{run_id} задачи «{task.name}» запущен"
        f" (режим {task.mode}, {run_kind}, пользователь {user})",
        phase="start",
        status="running",
    )

    publish_event(
        {
            "type": "sync_started",
            "sync_task_id": task.id,
            "task_name": task.name,
            "sync_run_id": run_id,
            "mode": task.mode,
            "dry_run": dry_run,
        },
        db_path,
    )

    try:
        src_config = get_connection_config(src_conn_id, db_path=db_path)
        dst_config = get_connection_config(dst_conn_id, db_path=db_path)
        with (
            pool_manager.checkout(src_conn_id, src_config) as src_adapter,
            pool_manager.checkout(dst_conn_id, dst_config) as dst_adapter,
        ):
            src_stored = get_connection(src_conn_id, db_path=db_path)
            dst_stored = get_connection(dst_conn_id, db_path=db_path)
            if not dry_run and dst_stored.read_only:
                raise ReadOnlyViolationError(
                    "Подключение приемника открыто в режиме только для чтения"
                )
            src = _resolve_endpoint(
                task.source, src_adapter, src_stored.kind, src_stored.name, src_stored.read_only
            )
            dst, created_table = _resolve_target_endpoint(
                task,
                src,
                dst_adapter,
                dst_stored.kind,
                dst_stored.name,
                dst_stored.read_only,
                dry_run=dry_run,
            )
            if created_table:
                # Этап 24: таблицы приемника не было - создали по структуре источника
                ctx.detail(
                    level="info",
                    row_key=None,
                    action="create_table",
                    message=(
                        f"Таблицы приемника не было: создана '{dst.table}' "
                        f"по структуре источника ({len(dst.columns)} колонок)"
                    ),
                )
                ctx.log(
                    f"Таблицы приемника не было: создана '{dst.table}' по структуре "
                    f"источника ({len(dst.columns)} колонок)",
                    level="warning",
                    phase="schema",
                )
                ctx.flush_details()
            elif dst.would_create:
                ctx.detail(
                    level="info",
                    row_key=None,
                    action="would_create_table",
                    message=(
                        f"Пробный прогон: таблицы приемника '{dst.table}' нет - "
                        f"она будет создана ({len(dst.columns)} колонок)"
                    ),
                )
                ctx.log(
                    f"Пробный прогон: таблицы приемника '{dst.table}' нет - "
                    f"она будет создана ({len(dst.columns)} колонок)",
                    level="warning",
                    phase="schema",
                )
                ctx.flush_details()
            ctx.log(
                f"Источник: {src.connection_name}.{src.table} ({src.kind});"
                f" приемник: {dst.connection_name}.{dst.table} ({dst.kind})",
                phase="prepare",
            )

            mapping = build_mapping(task, src, dst)
            if mapping.issues:
                raise AppError(
                    code="sync_mapping_invalid",
                    message="Карта синхронизации некорректна: " + "; ".join(mapping.issues),
                    http_status=400,
                )
            ctx.log(
                f"Карта колонок: {len(mapping.pairs)} колонок; ключ: "
                f"{', '.join(mapping.target_key_names) or 'нет'};"
                f" отсутствуют в приемнике: {len(mapping.missing_target)}",
                phase="prepare",
            )

            ctx.total_rows = _count_rows(src)
            ctx.log(
                f"Строк в источнике: {ctx.total_rows} (пакет {int(task.options.get('batch_size', DEFAULT_BATCH_SIZE))})",
                phase="prepare",
            )
            added_columns: list[str] = []
            would_add_columns: list[str] = []
            if mapping.missing_target and task.auto_add_columns:
                if dry_run:
                    would_add_columns = [
                        task.column_map.get(column.name, column.name)
                        for column in mapping.missing_target
                    ]
                    ctx.detail(
                        level="info",
                        row_key=None,
                        action="would_add_columns",
                        message=f"Пробный прогон: будут созданы колонки приемника: "
                        f"{', '.join(would_add_columns)}",
                    )
                    ctx.log(
                        "Пробный прогон: будут созданы колонки приемника: "
                        + ", ".join(would_add_columns),
                        level="warning",
                        phase="schema",
                    )
                    ctx.flush_details()
                else:
                    added_columns = auto_add_missing_columns(dst, mapping)
                    ctx.detail(
                        level="info",
                        row_key=None,
                        action="add_columns",
                        message=f"Созданы колонки приемника: {', '.join(added_columns)}",
                    )
                    ctx.log(
                        "Созданы колонки приемника: " + ", ".join(added_columns),
                        level="warning",
                        phase="schema",
                    )
                    ctx.flush_details()

            # Этап 26: автокоррекция типов колонок приемника при первичной
            # проверке. Двоичные данные источника (rowversion/varbinary) не
            # помещаются в текстовые/временные колонки приемника - тип
            # меняется на VARBINARY/BLOB до начала переноса данных
            fixed_columns: list[str] = []
            would_fix_columns: list[dict[str, str]] = []
            if bool(task.options.get("auto_fix_types", True)) and not dst.would_create:
                type_fixes = column_type_fixes(dst, mapping)
                if type_fixes:
                    if dry_run:
                        would_fix_columns = type_fixes
                        ctx.detail(
                            level="info",
                            row_key=None,
                            action="would_fix_columns",
                            message="Пробный прогон: будут изменены типы колонок "
                            "приемника: "
                            + ", ".join(
                                f"{fix['column']}: {fix['target_type']} -> {fix['new_type']}"
                                for fix in type_fixes
                            ),
                        )
                        ctx.log(
                            "Пробный прогон: будут изменены типы колонок приемника: "
                            + ", ".join(
                                f"{fix['column']} ({fix['target_type']} -> {fix['new_type']})"
                                for fix in type_fixes
                            ),
                            level="warning",
                            phase="schema",
                        )
                        ctx.flush_details()
                    else:
                        fixed_columns = apply_column_type_fixes(dst, mapping, type_fixes)
                        for fix in type_fixes:
                            ctx.detail(
                                level="warning",
                                row_key=None,
                                action="fix_column",
                                message=(
                                    f"Колонка приемника '{fix['column']}': тип изменен "
                                    f"{fix['target_type']} -> {fix['new_type']} "
                                    f"(источник {fix['source_type']}: двоичные данные)"
                                ),
                            )
                        ctx.log(
                            "Автокоррекция типов колонок приемника: "
                            + ", ".join(
                                f"{fix['column']} ({fix['target_type']} -> {fix['new_type']})"
                                for fix in type_fixes
                            ),
                            level="warning",
                            phase="schema",
                        )
                        ctx.flush_details()

            if task.mode == "replace":
                _run_replace(ctx, task, src, dst, mapping)
            else:
                _run_keyed_mode(ctx, task, src, dst, mapping)

        duration_ms = int((monotonic() - started) * 1000)
        # строки, не поддающиеся записи/преобразованию, - это ошибка прогона:
        # иначе в журнале «успех», хотя данные перенесены не полностью
        run_status = "dry_run" if dry_run else ("error" if stats.failed else "ok")
        ctx.log(
            f"Прогон #{run_id} завершен за {duration_ms} мс: {_result_message(task.mode, stats, dry_run)}",
            level="info" if run_status != "error" else "error",
            phase="finish",
            status=run_status,
        )
        result_stats: dict[str, Any] = {
            "kind": "sync",
            "status": run_status,
            "run_id": run_id,
            "sync_task_id": task.id,
            "mode": task.mode,
            "dry_run": dry_run,
            "batch_size": int(task.options.get("batch_size", DEFAULT_BATCH_SIZE)),
            "added_columns": added_columns,
            "would_add_columns": would_add_columns,
            "fixed_columns": fixed_columns,
            "would_fix_columns": would_fix_columns,
            "created_table": dst.table if created_table else None,
            "would_create_table": bool(dst.would_create),
            "total_rows": ctx.total_rows,
            "duration_ms": duration_ms,
            **stats.as_dict(),
        }
        finish_sync_run(
            run_id,
            status=run_status,
            message=_result_message(task.mode, stats, dry_run),
            stats=result_stats,
            db_path=db_path,
        )
        log_operation(
            user=user,
            connection_id=dst_conn_id,
            action="sync_run",
            object_name=f"{src.connection_name}.{src.table} -> "
            f"{dst.connection_name}.{dst.table}",
            details={
                "sync_task_id": task.id,
                "sync_run_id": run_id,
                "mode": task.mode,
                "dry_run": dry_run,
            },
            rows_affected=stats.inserted + stats.updated + stats.deleted,
            duration_ms=duration_ms,
            db_path=db_path,
        )
        publish_event(
            {
                "type": "sync_finished",
                "sync_task_id": task.id,
                "task_name": task.name,
                "sync_run_id": run_id,
                "mode": task.mode,
                "dry_run": dry_run,
                "status": run_status,
                "message": _result_message(task.mode, stats, dry_run),
                "duration_ms": duration_ms,
                "inserted": stats.to_insert if dry_run else stats.inserted,
                "updated": stats.to_update if dry_run else stats.updated,
                "deleted": stats.to_delete if dry_run else stats.deleted,
                "failed": stats.failed,
            },
            db_path,
        )
        return result_stats
    except (SyncCancelledError, SyncStopOnError) as exc:
        # Корректная остановка (Этап 12): по кнопке «Остановить» или по
        # опции «остановка при ошибке». Прогон завершается статусом
        # stopped/error, перенесенные до остановки транзакции остаются.
        duration_ms = int((monotonic() - started) * 1000)
        cancelled = isinstance(exc, SyncCancelledError)
        run_status = "stopped" if cancelled else "error"
        stop_stats: dict[str, Any] = {
            "kind": "sync",
            "status": run_status,
            "run_id": run_id,
            "sync_task_id": task.id,
            "mode": task.mode,
            "dry_run": dry_run,
            "total_rows": ctx.total_rows,
            "duration_ms": duration_ms,
            "stop_on_error": ctx.stop_on_error,
            **stats.as_dict(),
        }
        message = (
            f"Остановлено пользователем: обработано {stats.processed} строк, "
            f"вставлено {stats.inserted}, обновлено {stats.updated}"
            if cancelled
            else str(exc)
        )
        ctx.log(
            f"Прогон #{run_id} остановлен за {duration_ms} мс: {message}",
            level="warning" if cancelled else "error",
            phase="stopped" if cancelled else "error",
            status=run_status,
        )
        try:
            finish_sync_run(
                run_id,
                status=run_status,
                message=message,
                stats=stop_stats,
                db_path=db_path,
            )
        except Exception:
            logger.exception("Не удалось зафиксировать остановку прогона id=%s", run_id)
        if not cancelled:
            log_error(
                user=user,
                connection_id=dst_conn_id,
                source="sync.run",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"sync_task_id": task.id, "sync_run_id": run_id, "mode": task.mode},
                db_path=db_path,
            )
        else:
            log_operation(
                user=user,
                connection_id=dst_conn_id,
                action="sync_run_stopped",
                object_name=task.name,
                details={"sync_task_id": task.id, "sync_run_id": run_id},
                rows_affected=stats.inserted + stats.updated + stats.deleted,
                duration_ms=duration_ms,
                db_path=db_path,
            )
        publish_event(
            {
                "type": "sync_finished",
                "sync_task_id": task.id,
                "task_name": task.name,
                "sync_run_id": run_id,
                "mode": task.mode,
                "dry_run": dry_run,
                "status": run_status,
                "message": message,
                "duration_ms": duration_ms,
            },
            db_path,
        )
        return stop_stats
    except Exception as exc:
        duration_ms = int((monotonic() - started) * 1000)
        ctx.log(
            f"Прогон #{run_id} аварийно завершен за {duration_ms} мс:"
            f" {type(exc).__name__}: {exc}",
            level="error",
            phase="error",
            status="error",
        )
        try:
            finish_sync_run(
                run_id,
                status="error",
                message=str(exc),
                stats={
                    "kind": "sync",
                    "status": "error",
                    "mode": task.mode,
                    "dry_run": dry_run,
                    "duration_ms": duration_ms,
                    **stats.as_dict(),
                },
                db_path=db_path,
            )
        except Exception:
            # ошибка фиксации не должна затирать исходную причину сбоя прогона
            logger.exception("Не удалось пометить прогон синхронизации id=%s ошибкой", run_id)
        logger.exception(
            "Прогон синхронизации id=%s (задача '%s') завершился ошибкой", run_id, task.name
        )
        log_error(
            user=user,
            connection_id=dst_conn_id,
            source="sync.run",
            message=str(exc),
            error_code=getattr(exc, "code", None),
            exc=exc,
            context={"sync_task_id": task.id, "sync_run_id": run_id, "mode": task.mode},
            db_path=db_path,
        )
        publish_event(
            {
                "type": "sync_finished",
                "sync_task_id": task.id,
                "task_name": task.name,
                "sync_run_id": run_id,
                "mode": task.mode,
                "dry_run": dry_run,
                "status": "error",
                "message": str(exc),
                "duration_ms": duration_ms,
            },
            db_path,
        )
        raise
    finally:
        # Прогон снят с учета в любом исходе: кнопка «Остановить» для
        # завершенных прогонов отвечает 404 (sync_control)
        SYNC_RUN_REGISTRY.unregister(run_id)


def _result_message(mode: str, stats: RunStats, dry_run: bool) -> str:
    if dry_run:
        return (
            f"Пробный прогон ({mode}): вставить {stats.to_insert}, обновить {stats.to_update}, "
            f"удалить {stats.to_delete}, без изменений {stats.unchanged}, ошибок {stats.failed}"
        )
    if mode == "replace":
        return (
            f"Полная замена: удалено {stats.deleted}, вставлено {stats.inserted}, "
            f"ошибок {stats.failed}"
        )
    return (
        f"Синхронизация ({mode}): вставлено {stats.inserted}, обновлено {stats.updated}, "
        f"без изменений {stats.unchanged}, ошибок {stats.failed}"
    )


def run_sync_by_task_id(
    sync_task_id: int,
    pool_manager: Any,
    *,
    db_path: Any = None,
    user: str = "scheduler",
) -> dict[str, Any]:
    """Запускает синхронизацию по идентификатору задачи (задания планировщика)."""
    task = get_sync_task(sync_task_id, db_path=db_path)
    if not task.enabled:
        return {
            "kind": "sync",
            "status": "ok",
            "skipped": True,
            "message": f"Задача синхронизации '{task.name}' выключена",
        }
    return run_sync(task, pool_manager, db_path=db_path, dry_run=False, user=user)


def compare_sync_task(
    task: SyncTaskRecord,
    pool_manager: Any,
    *,
    db_path: Any = None,
) -> dict[str, Any]:
    """Сравнивает структуры таблиц задачи синхронизации (P6.2)."""
    src_conn_id = int(task.source["connection_id"])
    dst_conn_id = int(task.target["connection_id"])
    src_config = get_connection_config(src_conn_id, db_path=db_path)
    dst_config = get_connection_config(dst_conn_id, db_path=db_path)
    with (
        pool_manager.checkout(src_conn_id, src_config) as src_adapter,
        pool_manager.checkout(dst_conn_id, dst_config) as dst_adapter,
    ):
        src_stored = get_connection(src_conn_id, db_path=db_path)
        dst_stored = get_connection(dst_conn_id, db_path=db_path)
        src = _resolve_endpoint(
            task.source, src_adapter, src_stored.kind, src_stored.name, src_stored.read_only
        )
        # Сравнение структур никогда не создает таблицу: при включенной опции
        # сравнение идет с предложенными колонками и пометкой would_create
        dst, _ = _resolve_target_endpoint(
            task,
            src,
            dst_adapter,
            dst_stored.kind,
            dst_stored.name,
            dst_stored.read_only,
            dry_run=True,
        )
        return compare_endpoint_structures(task, src, dst)
