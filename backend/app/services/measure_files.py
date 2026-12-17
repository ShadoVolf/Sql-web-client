"""Просмотр файлов измерений с установок по паттерну Temperature_Measure (Этап 20).

Переносит в веб-клиент способ получения данных десктопного проекта
DashBoard_New/Temperature_Measure (ветка Main_current_work):

- справочник установок: ``SELECT ... FROM machines`` (File_Select.py) -
  фильтр Function='Measure', сортировка по Name;
- журнал файлов установок: ``SELECT File_ID, FileName, Date FROM saunders
  [WHERE Machine=<IP>] ORDER BY File_ID DESC`` - фильтр по установке
  через machines.Name -> machines.IP; направление переключается
  sort_order (задача 7), а для строковой колонки File_ID сортировка
  идет по приведению к числу - иначе порядок лексикографический
  (задача 7.1);
- карточка файла: files (Name, Machine_Type, Archive, Size) + machines
  (Serial_N, Type, PoverKa, Call_Date) + saunders.Archive
  (Analyze_Data.load_measure_file_data);
- строки данных файла: ``SELECT * FROM <таблица типа> WHERE File_ID=...``
  с переключением на архивную таблицу при Archive<>0
  (Make_Measure.table_config: kh7700/transat/crystal data/tch2200...).

Имена таблиц задаются по умолчанию как в драйверах и настраиваются
запросом (tables), как table_overrides в «Записи файлов». Все фильтры
уходят параметрами, идентификаторы экранируются по диалекту источника.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import ColumnInfo, ConnectionAdapter, ReadOnlyViolationError
from app.services.export import (
    export_rows_to_csv,
    export_rows_to_xlsx,
    export_tables_to_csv,
    export_tables_to_json,
    export_tables_to_xlsx,
)
from app.services.native_export import (
    DBF_SERVICE_COLUMNS,
    NATIVE_FORMATS,
    SAUNDERS_SERVICE_COLUMNS,
    TCH2200_ITEMRUN_COLUMNS,
    TCH2200_SERVICE_COLUMNS,
    build_mdb_table_spec,
    create_mdb_file,
    export_table_to_dbf_bytes,
    export_tables_to_sqlite_bytes,
)
from app.services.sql_dialect import (
    RawOrder,
    build_count_sql,
    build_select_sql,
    escape_like,
    like_escape_clause,
    numeric_order_expr,
    placeholder,
    qualify_table,
    quote_ident,
    text_expr,
)
from app.services.tables import json_safe
from app.services.values import family_of

# Типы подключений, в которых могут лежать таблицы измерений
MEASURE_FILE_KINDS: tuple[str, ...] = ("mysql", "mssql", "sqlite")

# Таблицы по умолчанию (как в Temperature_Measure); переопределяются
# запросом tables={"machines": ..., "file_log": ..., "file_meta": ...}
DEFAULT_MACHINES_TABLE = "machines"
DEFAULT_FILE_LOG_TABLE = "saunders"
DEFAULT_FILE_META_TABLE = "files"

# Таблицы данных по типу установки - как table_config в
# Temperature_Measure/Make_Measure.py (main_table/archive/order).
TYPE_DATA_TABLES: dict[str, dict[str, str]] = {
    "kh7700": {"table": "KH7700", "archive": "KH7700_archive", "order": "ID"},
    "transat": {"table": "transat", "archive": "tts100_archive", "order": "ID"},
    "tts100": {"table": "transat", "archive": "tts100_archive", "order": "ID"},
    "cna-300": {"table": "transat", "archive": "tts100_archive", "order": "ID"},
    "saunders": {
        "table": "crystal data",
        "archive": "crystal data_archive",
        "order": "strCrystalID",
    },
    "w2200": {
        "table": "crystal data",
        "archive": "crystal data_archive",
        "order": "strCrystalID",
    },
    "тчх2200": {
        "table": "tch2200_measurement_data",
        "archive": "tch2200_measurement_data",
        "order": "ID",
    },
}

# Псевдонимы типов установок в сложенном виде (без регистра, пробелов,
# дефисов и подчеркиваний - см. _fold_type): сворачиваем к каноническому
# ключу TYPE_DATA_TABLES. В psidata Saunders пишется как W2200, Transat -
# как CNA-300 или TTS-100; латинское TCH2200/TCHX2200 - это ТЧХ2200.
TYPE_ALIASES: dict[str, str] = {
    "w2200": "saunders",
    "saunders": "saunders",
    "cna300": "transat",
    "tts100": "transat",
    "transat": "transat",
    "tchx2200": "тчх2200",
    "tch2200": "тчх2200",
}

# Альтернативные таблицы данных драйверов записи (Этап 19): у TTS100
# (MDTWrite_1) данные пишутся в TTS100/TTS100_archive, а не в классическую
# transat; если в базе только таблица драйвера, строки читаются из нее.
TYPE_DRIVER_TABLES: dict[str, tuple[str, ...]] = {
    "transat": ("TTS100_archive", "TTS100"),
}

# ТЧХ2200 ищет данные по имени файла "msk_name_RunId.db" (Analyze_Data.py)
_TCH_FILENAME_RE = re.compile(r"^(?P<msk>.+)_(?P<run>\d+)$")

MAX_MACHINE_IN_FILTER = 5000


def _fold_type(value: str | None) -> str:
    """Ключ типа установки: без регистра, пробелов, дефисов и подчеркиваний."""
    folded = (value or "").strip().casefold()
    folded = re.sub(r"[\s\-_]+", "", folded)
    return TYPE_ALIASES.get(folded, folded)


@dataclass(slots=True)
class MeasureTableConfig:
    """Имена таблиц измерений; None - таблица не переопределена."""

    machines: str = DEFAULT_MACHINES_TABLE
    file_log: str = DEFAULT_FILE_LOG_TABLE
    file_meta: str = DEFAULT_FILE_META_TABLE


def _table_config(tables: dict[str, str] | None) -> MeasureTableConfig:
    overrides = {str(k).strip().casefold(): str(v).strip() for k, v in (tables or {}).items()}
    cfg = MeasureTableConfig()
    if overrides.get("machines"):
        cfg.machines = overrides["machines"]
    if overrides.get("file_log") or overrides.get("saunders"):
        cfg.file_log = overrides.get("file_log") or overrides.get("saunders")
    if overrides.get("file_meta") or overrides.get("files"):
        cfg.file_meta = overrides.get("file_meta") or overrides.get("files")
    return cfg


def ensure_measure_kind(kind: str) -> None:
    """Проверяет, что подключение поддерживает таблицы измерений."""
    if kind not in MEASURE_FILE_KINDS:
        raise AppError(
            code="measure_files_kind_unsupported",
            message=(
                "Просмотр файлов измерений поддерживают типы "
                f"{', '.join(MEASURE_FILE_KINDS)}; получен {kind}"
            ),
            http_status=400,
        )


def _resolve_table(
    adapter: ConnectionAdapter,
    table: str,
    database: str | None,
) -> str | None:
    """Каноническое имя таблицы (без учета регистра) или None."""
    wanted = (table or "").strip()
    if not wanted:
        return None
    try:
        listed = adapter.list_tables(database=database)
    except Exception:  # noqa: BLE001 - у файловых источников своя ошибка
        return None
    folded = wanted.casefold()
    for item in listed:
        if item.name.casefold() == folded and (item.table_type or "table") == "table":
            return item.name
    return None


def _require_table(
    adapter: ConnectionAdapter,
    table: str,
    database: str | None,
    *,
    role: str,
) -> str:
    resolved = _resolve_table(adapter, table, database)
    if resolved is None:
        raise AppError(
            code="measure_files_table_missing",
            message=f"Таблица {role} '{table}' не найдена в базе",
            http_status=404,
        )
    return resolved


def _columns_map(
    adapter: ConnectionAdapter,
    table: str,
    database: str | None,
) -> dict[str, str]:
    """Словарь fold(имя) -> каноническое имя колонок таблицы."""
    return {c.name.casefold(): c.name for c in adapter.list_columns(table, database=database)}


def _column_families(
    adapter: ConnectionAdapter,
    table: str,
    database: str | None,
) -> dict[str, str]:
    """Словарь fold(имя) -> семейство типа колонки (integer/text/...).

    Нужно, чтобы отличать числовые колонки от строковых: ORDER BY по
    строковой колонке с числами сортирует лексикографически (задача 7.1).
    """
    return {
        c.name.casefold(): family_of(c.data_type)
        for c in adapter.list_columns(table, database=database)
    }


def _file_id_sorts(
    kind: str,
    file_id_col: str | None,
    family: str | None,
    direction: str,
    tie_columns: tuple[str | None, ...] = (),
) -> list[tuple[RawOrder | str, str]]:
    """Ключи ORDER BY по File_ID с числовым порядком для строковой колонки.

    Задача 7.1: если File_ID в БД строковый (TEXT/VARCHAR/NVARCHAR), сортировка
    по колонке лексикографическая - при убывании в начале списка оказываются
    короткие номера из начала БД (27/37/40), а новые файлы (112225/112226)
    уходят ниже - «строки-артефакты» в журнале. Для строковой колонки первым
    ключом становится приведение к числу (CAST/TRY_CAST по диалекту), сама
    колонка остается вторым ключом - детерминированная пагинация при
    нечисловых или равных значениях.

    Задача 7.2: журнал saunders объединяет файлы всех установок, и File_ID
    повторяется - у каждой установки свой счетчик. Двух ключей (приведение +
    сама колонка) при равных значениях недостаточно: OFFSET-пагинация по
    недетерминированному порядку равных строк повторяет их на соседних
    страницах (или пропускает) - «артефактных строк становится больше при
    каждом следующем листании/переключении сортировки». Дополнительные ключи
    tie_columns (имя файла, дата, установка, архив) делают порядок строк
    полностью детерминированным: страницы не пересекаются и не теряют строки
    при любом направлении сортировки.
    """
    if not file_id_col:
        return []
    sorts: list[tuple[RawOrder | str, str]] = []
    # Семейство None (не удалось определить) трактуется как строковое -
    # числовой порядок важнее экономии одного CAST на странице журнала
    if family in (None, "text"):
        expr = numeric_order_expr(kind, quote_ident(kind, file_id_col))
        if expr:
            sorts.append((RawOrder(expr), direction))
    sorts.append((file_id_col, direction))
    for col in tie_columns:
        if col and col.casefold() != file_id_col.casefold():
            sorts.append((col, "asc"))
    return sorts


def _pick(columns: dict[str, str], *wanted: str) -> str | None:
    for name in wanted:
        canonical = columns.get(name.casefold())
        if canonical:
            return canonical
    return None


def _require(columns: dict[str, str], wanted: str, table: str) -> str:
    canonical = columns.get(wanted.casefold())
    if not canonical:
        raise AppError(
            code="measure_files_column_missing",
            message=f"В таблице '{table}' нет колонки '{wanted}'",
            http_status=400,
        )
    return canonical


@dataclass(slots=True)
class _Machine:
    id: Any = None
    name: str = ""
    function: str | None = None
    ip: str | None = None
    type: str | None = None
    serial_n: str | None = None
    m_type: str | None = None
    poverka: Any = None
    call_date: Any = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "function": self.function,
            "ip": self.ip,
            "type": self.type,
            "serial_n": self.serial_n,
            "m_type": self.m_type,
            "poverka": self.poverka,
            "call_date": self.call_date,
        }


def _load_machines(
    adapter: ConnectionAdapter,
    kind: str,
    database: str | None,
    cfg: MeasureTableConfig,
    *,
    only_measure: bool,
) -> list[_Machine]:
    """Список установок: как Select Name from machines (File_Select.py).

    only_measure - фильтр Function='Measure' (список выбора файла);
    для фильтров выгрузки нужны все установки.
    """
    table = _require_table(adapter, cfg.machines, database, role="установок")
    columns = _columns_map(adapter, table, database)
    id_col = _pick(columns, "ID")
    name_col = _require(columns, "Name", table)
    function_col = _pick(columns, "Function")
    ip_col = _pick(columns, "IP")
    type_col = _pick(columns, "Type")
    serial_col = _pick(columns, "Serial_N", "Serial")
    m_type_col = _pick(columns, "M_Type")
    poverka_col = _pick(columns, "PoverKa", "Poverka")
    call_date_col = _pick(columns, "Call_Date")
    select_cols = [
        col
        for col in (
            id_col,
            name_col,
            function_col,
            ip_col,
            type_col,
            serial_col,
            m_type_col,
            poverka_col,
            call_date_col,
        )
        if col
    ]
    qualified = qualify_table(kind, table, database=database)
    where_parts: list[str] = []
    where_params: list[Any] = []
    if only_measure and function_col:
        where_parts.append(f"{quote_ident(kind, function_col)} = {placeholder(kind)}")
        where_params.append("Measure")
    sql = (
        f"SELECT {', '.join(quote_ident(kind, col) for col in select_cols)} "
        f"FROM {qualified}" + (f" WHERE {' AND '.join(where_parts)}" if where_parts else "")
    )
    result = adapter.select(sql, where_params if where_params else None)
    names = result.columns or select_cols
    index = {name.casefold(): i for i, name in enumerate(names)}

    def cell(row: tuple, wanted: str) -> Any:
        pos = index.get(wanted.casefold())
        return row[pos] if pos is not None and pos < len(row) else None

    machines: list[_Machine] = []
    for row in result.rows:
        machines.append(
            _Machine(
                id=cell(row, id_col or ""),
                name=str(cell(row, name_col) or ""),
                function=str(cell(row, function_col) or "") if function_col else None,
                ip=str(cell(row, ip_col) or "") if ip_col else None,
                type=str(cell(row, type_col) or "") if type_col else None,
                serial_n=str(cell(row, serial_col) or "") if serial_col else None,
                m_type=str(cell(row, m_type_col) or "") if m_type_col else None,
                poverka=cell(row, poverka_col) if poverka_col else None,
                call_date=cell(row, call_date_col) if call_date_col else None,
            )
        )
    machines.sort(key=lambda m: m.name)
    return machines


def list_machines(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    tables: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Установки для выбора файла: Function='Measure' (как combobox установки)."""
    ensure_measure_kind(kind)
    cfg = _table_config(tables)
    machines = _load_machines(adapter, kind, database, cfg, only_measure=True)
    return [m.as_dict() for m in machines]


def machine_types(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    tables: dict[str, str] | None = None,
) -> list[str]:
    """Уникальные типы установок (все, не только Measure) для фильтра типа."""
    cfg = _table_config(tables)
    machines = _load_machines(adapter, kind, database, cfg, only_measure=False)
    seen: list[str] = []
    for machine in machines:
        if machine.type and machine.type not in seen:
            seen.append(machine.type)
    return seen


@dataclass(slots=True)
class MeasureFileFilters:
    """Фильтры выборки файлов: filename / file_id / machine_name / machine_type."""

    filename: str = ""
    file_id: Any = None
    machine_name: str = ""
    machine_type: str = ""


def _normalize_file_id(value: Any) -> Any:
    if value is None or value == "":
        return None
    text = str(value).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    return text


def _file_log_where(
    kind: str,
    columns: dict[str, str],
    table: str,
    machines: list[_Machine],
    filters: MeasureFileFilters,
) -> tuple[list[str], list[Any]]:
    """WHERE журнала файлов по фильтрам (все значения - параметрами)."""
    parts: list[str] = []
    params: list[Any] = []
    ph = placeholder(kind)

    machine_col = _pick(columns, "Machine")
    if filters.machine_name:
        if not machine_col:
            raise AppError(
                code="measure_files_column_missing",
                message=f"В таблице '{table}' нет колонки 'Machine' для фильтра по установке",
                http_status=400,
            )
        machine = next((m for m in machines if m.name == filters.machine_name), None)
        if machine is None:
            # Установка не найдена: файлов быть не может, как в десктопе
            return ["1 = 0"], []
        parts.append(f"{quote_ident(kind, machine_col)} = {ph}")
        params.append(machine.ip)

    if filters.machine_type:
        if not machine_col:
            raise AppError(
                code="measure_files_column_missing",
                message=f"В таблице '{table}' нет колонки 'Machine' для фильтра по типу установки",
                http_status=400,
            )
        wanted = _fold_type(filters.machine_type)
        ips = [m.ip for m in machines if _fold_type(m.type) == wanted and m.ip]
        if not ips:
            return ["1 = 0"], []
        if len(ips) > MAX_MACHINE_IN_FILTER:
            raise AppError(
                code="measure_files_too_many_machines",
                message=(
                    f"Типу '{filters.machine_type}' соответствует слишком много установок "
                    f"({len(ips)}); уточните фильтр"
                ),
                http_status=400,
            )
        in_sql = ", ".join(ph for _ in ips)
        parts.append(f"{quote_ident(kind, machine_col)} IN ({in_sql})")
        params.extend(ips)

    file_id = _normalize_file_id(filters.file_id)
    if file_id is not None:
        file_id_col = _require(columns, "File_ID", table)
        parts.append(f"{quote_ident(kind, file_id_col)} = {ph}")
        params.append(file_id)

    needle = filters.filename.strip()
    if needle:
        name_col = _require(columns, "FileName", table)
        pattern = f"%{escape_like(needle.lower())}%"
        parts.append(
            f"{text_expr(kind, quote_ident(kind, name_col))} LIKE {ph} {like_escape_clause(kind)}"
        )
        params.append(pattern)
    return parts, params


def list_files(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    filters: MeasureFileFilters | None = None,
    page: int = 1,
    page_size: int = 50,
    tables: dict[str, str] | None = None,
    sort_order: str = "desc",
) -> dict[str, Any]:
    """Журнал файлов установок (saunders) с фильтрами Temperature_Measure.

    Как Select File_ID, FileName, Date from saunders [where Machine=<IP>]
    order by File_ID DESC: новые файлы первыми, фильтр установки через
    machines.Name -> machines.IP. sort_order (задача 7): 'desc' - по
    убыванию (по умолчанию, как в File_Select.py), 'asc' - по возрастанию.
    """
    ensure_measure_kind(kind)
    cfg = _table_config(tables)
    filters = filters or MeasureFileFilters()
    machines = _load_machines(adapter, kind, database, cfg, only_measure=False)
    by_ip = {m.ip: m for m in machines if m.ip}

    table = _require_table(adapter, cfg.file_log, database, role="журнала файлов")
    columns = _columns_map(adapter, table, database)
    file_id_col = _require(columns, "File_ID", table)
    name_col = _require(columns, "FileName", table)
    date_col = _pick(columns, "Date")
    machine_col = _pick(columns, "Machine")
    archive_col = _pick(columns, "Archive")
    select_cols = [
        col for col in (file_id_col, name_col, date_col, machine_col, archive_col) if col
    ]
    # Семейство типа File_ID: строковая колонка сортируется с приведением
    # к числу, иначе порядок лексикографический (задача 7.1)
    file_id_family = _column_families(adapter, table, database).get(file_id_col.casefold())

    where_parts, where_params = _file_log_where(kind, columns, table, machines, filters)
    qualified = qualify_table(kind, table, database=database)
    count_stmt = build_count_sql(kind, qualified, where_parts, where_params)
    count_result = adapter.select(count_stmt.sql, count_stmt.params)
    total = int(count_result.rows[0][0]) if count_result.rows else 0

    # Задача 7: направление сортировки журнала по File_ID - прямое (asc)
    # или обратное (desc, по умолчанию - новые файлы первыми).
    # Задача 7.1: для строковой колонки File_ID первым ключом идет числовое
    # приведение - без него при убывании в журнале первыми оказываются
    # короткие номера из начала БД (27/37/40), а не новые файлы.
    # Задача 7.2: File_ID в журнале нескольких установок повторяется, поэтому
    # за ключами File_ID идут дополнительные (FileName, Date, Machine,
    # Archive) - детерминированная пагинация без дублей/пропусков страниц.
    order = "asc" if str(sort_order).strip().lower() == "asc" else "desc"
    select_stmt = build_select_sql(
        kind,
        qualified,
        select_cols,
        where_parts,
        where_params,
        _file_id_sorts(
            kind,
            file_id_col,
            file_id_family,
            order,
            (name_col, date_col, machine_col, archive_col),
        ),
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    result = adapter.select(select_stmt.sql, select_stmt.params)
    names = result.columns or select_cols
    index = {name.casefold(): i for i, name in enumerate(names)}

    def cell(row: tuple, col: str | None) -> Any:
        if not col:
            return None
        pos = index.get(col.casefold())
        return row[pos] if pos is not None and pos < len(row) else None

    items: list[dict[str, Any]] = []
    for row in result.rows:
        machine = by_ip.get(str(cell(row, machine_col) or "")) if machine_col else None
        items.append(
            {
                "file_id": cell(row, file_id_col),
                "filename": str(cell(row, name_col) or ""),
                "date": json_safe(cell(row, date_col)) if date_col else None,
                "archive": cell(row, archive_col) if archive_col else None,
                "machine_name": machine.name if machine else None,
                "machine_type": machine.type if machine else None,
                "machine_serial": machine.serial_n if machine else None,
                "machine_ip": machine.ip if machine else None,
                "machine_id": machine.id if machine else None,
                "size": None,
            }
        )
    # Типы установок для фильтра - из уже загруженного справочника
    type_list: list[str] = []
    for machine in machines:
        if machine.type and machine.type not in type_list:
            type_list.append(machine.type)
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "machine_types": type_list,
    }


def _resolve_data_table(
    adapter: ConnectionAdapter,
    kind: str,
    database: str | None,
    machine_type: str | None,
    archive_flag: Any,
    *,
    data_table_override: str | None,
) -> tuple[str, str | None]:
    """Таблица данных по типу установки: основная либо _archive (Archive<>0)."""
    if data_table_override:
        resolved = _require_table(adapter, data_table_override, database, role="данных файла")
        return resolved, None
    type_key = _fold_type(machine_type)
    spec = TYPE_DATA_TABLES.get(type_key)
    if spec is None:
        raise AppError(
            code="measure_files_type_unknown",
            message=(
                f"Тип установки '{machine_type}' не входит в известные "
                f"({', '.join(sorted(set(TYPE_DATA_TABLES)))}); укажите таблицу данных вручную"
            ),
            http_status=400,
        )
    wanted = spec["table"]
    try:
        flag = int(archive_flag or 0)
    except (TypeError, ValueError):
        flag = 1 if archive_flag else 0
    if flag:
        archive_table = _resolve_table(adapter, spec["archive"], database)
        if archive_table:
            return archive_table, spec["order"]
    resolved = _resolve_table(adapter, wanted, database)
    if resolved is None:
        # Таблица драйвера записи вместо классической (задача 6.3): у
        # TTS-100 данные MDTWrite_1 лежат в TTS100/TTS100_archive, а
        # таблицы transat в такой базе может не быть вовсе.
        for candidate in TYPE_DRIVER_TABLES.get(type_key, ()):
            alt = _resolve_table(adapter, candidate, database)
            if alt is not None:
                return alt, spec["order"]
    resolved = _require_table(adapter, wanted, database, role="данных файла")
    return resolved, spec["order"]


def get_file_detail(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    file_id: Any,
    tables: dict[str, str] | None = None,
    data_table: str | None = None,
) -> dict[str, Any]:
    """Карточка файла: files + machines + saunders.Archive (load_measure_file_data)."""
    ensure_measure_kind(kind)
    cfg = _table_config(tables)
    machines = _load_machines(adapter, kind, database, cfg, only_measure=False)
    by_ip = {m.ip: m for m in machines if m.ip}
    by_id: dict[str, _Machine] = {}
    for machine in machines:
        if machine.id is not None:
            by_id[str(machine.id)] = machine

    log_table = _require_table(adapter, cfg.file_log, database, role="журнала файлов")
    log_columns = _columns_map(adapter, log_table, database)
    log_id_col = _require(log_columns, "File_ID", log_table)
    log_name_col = _require(log_columns, "FileName", log_table)
    log_date_col = _pick(log_columns, "Date")
    log_machine_col = _pick(log_columns, "Machine")
    log_archive_col = _pick(log_columns, "Archive")
    qualified = qualify_table(kind, log_table, database=database)
    ph = placeholder(kind)
    sql = (
        f"SELECT {', '.join(quote_ident(kind, c) for c in log_columns.values())} "
        f"FROM {qualified} WHERE {quote_ident(kind, log_id_col)} = {ph}"
    )
    log_result = adapter.select(sql, [_normalize_file_id(file_id)])
    if not log_result.rows:
        raise AppError(
            code="measure_files_file_not_found",
            message=f"Файл id={file_id} не найден в журнале",
            http_status=404,
        )
    names = [str(n).casefold() for n in (log_result.columns or log_columns.values())]
    row = log_result.rows[0]

    def cell(wanted: str) -> Any:
        pos = names.index(wanted.casefold()) if wanted.casefold() in names else None
        return row[pos] if pos is not None and pos < len(row) else None

    machine_ip = str(cell(log_machine_col) or "") if log_machine_col else ""
    machine = by_ip.get(machine_ip)

    # Метаданные файла: files.Name, Machine_Type, Archive, Size
    size: Any = None
    meta_type_id: Any = None
    meta_table_resolved = _resolve_table(adapter, cfg.file_meta, database)
    if meta_table_resolved:
        meta_columns = _columns_map(adapter, meta_table_resolved, database)
        meta_id = _require(meta_columns, "ID", meta_table_resolved)
        meta_name = _pick(meta_columns, "Name")
        meta_size = _pick(meta_columns, "Size")
        meta_type = _pick(meta_columns, "Machine_Type")
        meta_archive = _pick(meta_columns, "Archive")
        meta_select = [col for col in (meta_name, meta_size, meta_type, meta_archive) if col]
        meta_qualified = qualify_table(kind, meta_table_resolved, database=database)
        meta_sql = (
            f"SELECT {', '.join(quote_ident(kind, c) for c in meta_select)} "
            f"FROM {meta_qualified} WHERE {quote_ident(kind, meta_id)} = {ph}"
        )
        meta_result = adapter.select(meta_sql, [_normalize_file_id(file_id)])
        if meta_result.rows:
            meta_names = [str(n).casefold() for n in (meta_result.columns or meta_select)]
            meta_row = meta_result.rows[0]

            def meta_cell(wanted: str | None) -> Any:
                if not wanted:
                    return None
                pos = (
                    meta_names.index(wanted.casefold()) if wanted.casefold() in meta_names else None
                )
                return meta_row[pos] if pos is not None and pos < len(meta_row) else None

            size = meta_cell(meta_size)
            meta_type_id = meta_cell(meta_type)

    machine_type = machine.type if machine else None
    if meta_type_id is not None and machine_type is None:
        machine_type = by_id.get(str(meta_type_id)).type if by_id.get(str(meta_type_id)) else None

    archive_flag = cell(log_archive_col) if log_archive_col else None
    data_table_name: str | None = None
    rows_total = 0
    try:
        data_table_name, _order = _resolve_data_table(
            adapter,
            kind,
            database,
            machine_type,
            archive_flag,
            data_table_override=data_table,
        )
    except AppError:
        # Таблица данных может отсутствовать в тестовой базе: карточка
        # остается доступной, строки покажут отдельную ошибку
        data_table_name = None
    if data_table_name:
        data_columns = _columns_map(adapter, data_table_name, database)
        data_file_id = _pick(data_columns, "File_ID")
        if data_file_id:
            count_stmt = build_count_sql(
                kind,
                qualify_table(kind, data_table_name, database=database),
                [f"{quote_ident(kind, data_file_id)} = {ph}"],
                [_normalize_file_id(file_id)],
            )
            count_result = adapter.select(count_stmt.sql, count_stmt.params)
            rows_total = int(count_result.rows[0][0]) if count_result.rows else 0

    return {
        "file_id": cell(log_id_col),
        "filename": str(cell(log_name_col) or ""),
        "date": json_safe(cell(log_date_col)) if log_date_col else None,
        "archive": archive_flag,
        "size": size,
        "machine": machine.as_dict() if machine else {},
        "machine_type": machine_type,
        "data_table": data_table_name,
        "data_rows_total": rows_total,
    }


def _tch_filename_params(filename: str) -> tuple[str, str] | None:
    """Пара (msk_name, RunId) из имени файла 'msk_name_RunId.db' (ТЧХ2200)."""
    stem = filename
    if "." in stem:
        stem = stem[: stem.rfind(".")]
    match = _TCH_FILENAME_RE.match(stem)
    if not match:
        return None
    return match.group("msk"), match.group("run")


def list_file_rows(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    file_id: Any,
    page: int = 1,
    page_size: int = 100,
    tables: dict[str, str] | None = None,
    data_table: str | None = None,
) -> dict[str, Any]:
    """Страница строк данных файла: SELECT * FROM <таблица типа> WHERE File_ID.

    ТЧХ2200 - исключение из паттерна: данные выбираются по имени файла
    msk_name_RunId.db (Analyze_Data.get_file_inf_TCH2200), поэтому при
    пустой выборке по File_ID выполняется второй запрос. У TTS-100 строки
    могут лежать в таблице драйвера MDTWrite_1 (TTS100), а не в классической
    transat - пустая выборка в основной таблице переключает на нее (6.3).
    """
    ensure_measure_kind(kind)
    detail = get_file_detail(adapter, kind=kind, database=database, file_id=file_id, tables=tables)
    machine_type = detail["machine_type"]
    if data_table is None and detail["data_table"] is None:
        # Ошибка _resolve_data_table была погашена в карточке; повторяем ее здесь
        _resolve_data_table(
            adapter, kind, database, machine_type, detail["archive"], data_table_override=None
        )
    table_name, order = _resolve_data_table(
        adapter,
        kind,
        database,
        machine_type,
        detail["archive"],
        data_table_override=data_table or detail["data_table"],
    )
    type_key = _fold_type(machine_type)

    # Кандидаты: основная таблица типа + таблицы драйверов записи (6.3),
    # того же вида (основная/архивная), что и разрешенная таблица.
    candidates = [table_name]
    if not data_table:
        for candidate in TYPE_DRIVER_TABLES.get(type_key, ()):
            alt = _resolve_table(adapter, candidate, database)
            if (
                alt
                and alt not in candidates
                and _is_archive_table(alt) == _is_archive_table(table_name)
            ):
                candidates.append(alt)

    ph = placeholder(kind)
    names: list[str] = []
    rows: list[tuple] = []
    total = 0

    for candidate_table in candidates:
        columns = _columns_map(adapter, candidate_table, database)
        file_id_col = _pick(columns, "File_ID")
        file_id_families = _column_families(adapter, candidate_table, database)
        qualified = qualify_table(kind, candidate_table, database=database)

        file_id_family = file_id_families.get(file_id_col.casefold()) if file_id_col else None

        def page_result(
            where_parts: list[str],
            where_params: list[Any],
            *,
            columns=columns,
            file_id_col=file_id_col,
            file_id_family=file_id_family,
            qualified=qualified,
        ) -> tuple[list[str], list[tuple], int]:
            count_stmt = build_count_sql(kind, qualified, where_parts, where_params)
            count_res = adapter.select(count_stmt.sql, count_stmt.params)
            total_local = int(count_res.rows[0][0]) if count_res.rows else 0
            if order and order.casefold() in columns:
                sorts: list[tuple[RawOrder | str, str]] = [(order, "asc")]
            else:
                # Числовой порядок File_ID и для строковой колонки (задача 7.1)
                sorts = _file_id_sorts(kind, file_id_col, file_id_family, "asc")
            select_stmt = build_select_sql(
                kind,
                qualified,
                [],
                where_parts,
                where_params,
                sorts,
                limit=page_size,
                offset=(page - 1) * page_size,
            )
            res = adapter.select(select_stmt.sql, select_stmt.params)
            return (
                [str(n) for n in (res.columns or list(columns.values()))],
                list(res.rows),
                total_local,
            )

        where_parts: list[str] = []
        where_params: list[Any] = []
        if file_id_col:
            where_parts = [f"{quote_ident(kind, file_id_col)} = {ph}"]
            where_params = [_normalize_file_id(file_id)]
        names, rows, total = page_result(where_parts, where_params)

        # ТЧХ2200: данные по msk_name + RunId из имени файла
        if total == 0 and type_key == "тчх2200":
            msk_run = _tch_filename_params(str(detail["filename"] or ""))
            msk_col = _pick(columns, "msk_name")
            run_col = _pick(columns, "RunId")
            if msk_run and msk_col and run_col:
                where_parts = [
                    f"{quote_ident(kind, msk_col)} = {ph}",
                    f"{quote_ident(kind, run_col)} = {ph}",
                ]
                where_params = [msk_run[0], int(msk_run[1])]
                names, rows, total = page_result(where_parts, where_params)

        if total > 0:
            table_name = candidate_table
            break

    safe_rows = [{names[i]: json_safe(value) for i, value in enumerate(row)} for row in rows]
    return {
        "file_id": detail["file_id"],
        "filename": detail["filename"],
        "table": table_name,
        "table_kind": "archive" if _is_archive_table(table_name) else "main",
        "columns": names,
        "rows": safe_rows,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def _is_archive_table(table_name: str) -> bool:
    return table_name.casefold().endswith("_archive")


@dataclass(slots=True)
class MeasureExportResult:
    """Итог формирования файла по данным БД."""

    filename: str
    content: bytes
    media_type: str
    row_count: int
    files_count: int
    duration_ms: int


def export_measure_data(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    filters: MeasureFileFilters | None = None,
    include_rows: bool = True,
    fmt: str = "csv",
    max_rows: int = 50000,
    max_files: int = 500,
    tables: dict[str, str] | None = None,
) -> MeasureExportResult:
    """Формирует файл (CSV/XLSX) по данным БД с выборкой по фильтрам.

    Данные выбираются по filename / file_id / machine_name / machine_type
    (журнал файлов + справочник установок), затем по каждому файлу
    выгружаются строки его таблицы данных - как открытие файла в
    Temperature_Measure, но сразу для отфильтрованного набора файлов.
    """
    ensure_measure_kind(kind)
    started = monotonic()
    filters = filters or MeasureFileFilters()
    listing = list_files(
        adapter,
        kind=kind,
        database=database,
        filters=filters,
        page=1,
        page_size=max_files,
        tables=tables,
    )
    file_items = listing["items"]
    if not file_items:
        raise AppError(
            code="measure_files_empty",
            message="По заданным фильтрам (filename/file_id/machine_name/machine_type) файлы не найдены",
            http_status=404,
        )

    if include_rows:
        base_columns = ["File_ID", "FileName", "Machine_Name", "Machine_Type"]
        all_columns = list(base_columns)
        out_rows: list[list[Any]] = []
        remaining = max_rows
        for item in file_items:
            if remaining <= 0:
                break
            rows_result = list_file_rows(
                adapter,
                kind=kind,
                database=database,
                file_id=item["file_id"],
                page=1,
                page_size=remaining,
                tables=tables,
            )
            data_columns = [c for c in rows_result["columns"] if c not in base_columns]
            for column in data_columns:
                if column not in all_columns:
                    all_columns.append(column)
            prefix = [
                item["file_id"],
                item["filename"],
                item["machine_name"],
                item["machine_type"],
            ]
            for row in rows_result["rows"]:
                values = prefix + [row.get(column) for column in data_columns]
                out_rows.append(values)
                remaining -= 1
                if remaining <= 0:
                    break
        columns = all_columns
        rows_count = len(out_rows)
    else:
        columns = [
            "File_ID",
            "FileName",
            "Date",
            "Machine_Name",
            "Machine_Type",
            "Machine_Serial",
            "Archive",
        ]
        out_rows = [
            [
                item["file_id"],
                item["filename"],
                item["date"],
                item["machine_name"],
                item["machine_type"],
                item["machine_serial"],
                item["archive"],
            ]
            for item in file_items
        ]
        rows_count = len(out_rows)

    if fmt == "xlsx":
        content = export_rows_to_xlsx(columns, out_rows, sheet_name="measurements")
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        extension = "xlsx"
    else:
        content = export_rows_to_csv(columns, out_rows)
        media_type = "text/csv; charset=utf-8"
        extension = "csv"

    parts = ["measure_data"]
    if filters.machine_name:
        parts.append(re.sub(r"[^A-Za-z0-9_.-]+", "_", filters.machine_name))
    if filters.machine_type:
        parts.append(re.sub(r"[^A-Za-z0-9_.-]+", "_", filters.machine_type))
    if filters.filename:
        parts.append(re.sub(r"[^A-Za-z0-9_.-]+", "_", filters.filename)[:40])
    if filters.file_id is not None:
        parts.append(str(filters.file_id))
    safe_name = "_".join(part for part in parts if part) or "measure_data"
    return MeasureExportResult(
        filename=f"{safe_name}.{extension}",
        content=content,
        media_type=media_type,
        row_count=rows_count,
        files_count=len(file_items),
        duration_ms=int((monotonic() - started) * 1000),
    )


# ----------------------------------------------------------------Этап 25

# Таблицы Saunders, из которых собирается файл .mdb W2200/Saunders:
# имя таблицы в БД -> имя таблицы в исходном файле Access (MdbWrite).
SAUNDERS_NATIVE_TABLES: tuple[tuple[str, str], ...] = (
    ("crystal data", "Crystal Data"),
    ("configuration", "Configuration"),
    ("post process data", "Post Process Data"),
    ("setup data", "Setup Data"),
    ("setup file headers", "Setup File Headers"),
    ("temperature table", "Temperature Table"),
)

# Предохранитель выгрузки строк одной таблицы (как max_rows в фильтрах)
NATIVE_EXPORT_MAX_ROWS = 200_000

# Явные форматы выгрузки файла из БД (Этап 28): файл ЛЮБОЙ установки
# (включая ТЧХ2200) сохраняется в желаемом формате - не только в формате
# своей установки. "native" оставляет файлу формат его установки
# (NATIVE_FORMATS): KH7700 -> .dbf, TTS-100/CNA-300 -> .mdt,
# W2200/Saunders -> .mdb, ТЧХ2200 -> .db (SQLite).
EXPORT_FILE_FORMATS: dict[str, dict[str, str]] = {
    "dbf": {"extension": ".dbf", "media_type": "application/x-dbf", "label": "DBF (dBase III/IV)"},
    "mdt": {
        "extension": ".mdt",
        "media_type": "application/x-dbf",
        "label": "MDT (аналог dBase IV)",
    },
    "mdb": {"extension": ".mdb", "media_type": "application/x-msaccess", "label": "Access .mdb"},
    "sqlite": {"extension": ".db", "media_type": "application/x-sqlite3", "label": "SQLite .db"},
    "csv": {"extension": ".csv", "media_type": "text/csv; charset=utf-8", "label": "CSV (UTF-8)"},
    "xlsx": {
        "extension": ".xlsx",
        "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "label": "XLSX (Excel)",
    },
    "json": {
        "extension": ".json",
        "media_type": "application/json; charset=utf-8",
        "label": "JSON",
    },
}

# Полный список форматов выгрузки export_file_native: "native" + явные
SUPPORTED_EXPORT_FORMATS: tuple[str, ...] = ("native", *EXPORT_FILE_FORMATS)


def native_format(machine_type: str | None) -> dict[str, str] | None:
    """Нативный формат файла установки: dbf (KH7700), mdt (TTS100), mdb (W2200)."""
    return NATIVE_FORMATS.get(_fold_type(machine_type))


def _native_export_filename(journal_name: str, extension: str) -> str:
    """Имя экспортируемого файла: основная часть имени журнала + расширение
    формата установки (A100.db -> A100.dbf)."""
    stem = Path(str(journal_name or "file")).stem or "file"
    stem = re.sub(r"[\\/:*?\"<>|]+", "_", stem).strip(" .") or "file"
    if stem.lower().endswith(extension.lower()):
        return stem
    return stem + extension


def _native_order_column(
    columns_map: dict[str, str],
    order_hint: str | None,
) -> str | None:
    """Колонка исходного порядка строк: автоинкрементный ID, иначе порядок
    типа установки (strCrystalID у Saunders), иначе без сортировки."""
    id_col = _pick(columns_map, "ID")
    if id_col:
        return id_col
    if order_hint:
        return _pick(columns_map, order_hint)
    return None


@dataclass(slots=True)
class _NativeTableChunk:
    """Таблица с данными файла, подготовленная к сборке файла установки."""

    table: str
    native_name: str
    columns: list[Any] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)


@dataclass(slots=True)
class NativeExportResult:
    """Итог экспорта файла измерений в формат его установки."""

    filename: str
    content: bytes
    media_type: str
    fmt: str
    machine_type: str | None
    file_id: Any
    tables: list[str] = field(default_factory=list)
    row_count: int = 0
    excluded_columns: list[str] = field(default_factory=list)
    duration_ms: int = 0


def _collect_file_chunk(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None,
    resolved: str,
    native_name: str,
    service_columns: frozenset[str],
    order_hint: str | None,
    file_id_value: Any,
) -> _NativeTableChunk | None:
    """Строки одной таблицы данных по File_ID без служебных колонок.

    Возвращает None, если таблица не подходит: нет колонки File_ID, не
    осталось колонок после отбрасывания служебных или строк файла в ней
    нет (кандидат-таблица драйвера может быть пустой, 6.3).
    """
    ph = placeholder(kind)
    columns_map = _columns_map(adapter, resolved, database)
    file_id_col = _pick(columns_map, "File_ID")
    if not file_id_col:
        return None
    keep_columns = [name for name in columns_map.values() if name.casefold() not in service_columns]
    if not keep_columns:
        return None
    qualified = qualify_table(kind, resolved, database=database)
    order_col = _native_order_column(columns_map, order_hint)
    sorts = [(order_col, "asc")] if order_col else []
    select_stmt = build_select_sql(
        kind,
        qualified,
        keep_columns,
        [f"{quote_ident(kind, file_id_col)} = {ph}"],
        [file_id_value],
        sorts,
        limit=NATIVE_EXPORT_MAX_ROWS,
        offset=0,
    )
    result = adapter.select(select_stmt.sql, select_stmt.params)
    rows = [list(row) for row in result.rows]
    if not rows:
        return None
    column_infos = [
        column
        for column in adapter.list_columns(resolved, database=database)
        if column.name in keep_columns
    ]
    # порядок колонок как в таблице БД, а не как в keep_columns
    column_infos.sort(key=lambda col: keep_columns.index(col.name))
    return _NativeTableChunk(
        table=resolved,
        native_name=native_name,
        columns=column_infos,
        rows=rows,
    )


# Колонки ItemRun файла ТЧХ2200 и их типы по умолчанию (если таблица
# tch2200_item_run в базе нет и заголовок запуска собирается из строк
# измерений): как в установке TCH2200 (To_msql.py, TCH2200).
_TCH_ITEMRUN_DEFAULT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("StartDate", "TEXT"),
    ("StopDate", "TEXT"),
    ("Duration", "INTEGER"),
    ("State", "TEXT"),
    ("ToleranceId", "INTEGER"),
    ("Tolerance", "REAL"),
    ("FileName", "TEXT"),
    ("ReferenceFrequency", "REAL"),
    ("Mode", "TEXT"),
    ("ReferenceCL", "REAL"),
    ("Power", "REAL"),
    ("Resistance", "REAL"),
    ("ActiveNetwork", "TEXT"),
    ("PL", "TEXT"),
    ("Position", "INTEGER"),
    ("ThermalProfileId", "TEXT"),
    ("ThermalProfileName", "TEXT"),
    ("PalletName", "TEXT"),
)


def _column_info_map(
    adapter: ConnectionAdapter,
    table: str,
    database: str | None,
) -> dict[str, Any]:
    """Словарь fold(имя колонки) -> ColumnInfo таблицы БД."""
    return {c.name.casefold(): c for c in adapter.list_columns(table, database=database)}


def _strip_pk(column: Any) -> Any:
    """ColumnInfo без флага primary_key (копия).

    В файле установки ТЧХ2200 ключ таблицы - суррогатный Id, который чанк
    добавляет сам; флаги PK колонок БД (например составного ключа MySQL
    tch2200_measurement_data) переносить нельзя - иначе в файле SQLite
    оказывается несколько PRIMARY KEY (фикс Этапа 27).
    """
    if column is None or not getattr(column, "primary_key", False):
        return column
    return replace(column, primary_key=False)


def _tch2200_native_chunks(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None,
    detail: dict[str, Any],
    data_table: str | None = None,
) -> tuple[list[_NativeTableChunk], list[str]]:
    """Таблицы файла ТЧХ2200 в структуре файла установки (задача 6.4).

    Обратное преобразование переноса To_msql.py (репозиторий TCH2200):
    строки tch2200_measurement_data раскладываются обратно по таблицам
    файла установки - Measurement (данные измерений), ItemRun (заголовок
    запуска: из tch2200_item_run, а при ее отсутствии - из полей строк),
    Item (Serial) и Batch (из tch2200_msk_id). Колонки, добавленные при
    переносе в MySQL (serial, msk_name, batch_id, msk_id, File_ID,
    суррогатный ID), отбрасываются; поля, взятые из ItemRun (Position,
    ThermalProfileId, ...), возвращаются в ItemRun.
    """
    ph = placeholder(kind)
    machine_type = detail["machine_type"]

    # Таблица измерений: сначала по File_ID, затем по msk_name + RunId
    # из имени файла (как при просмотре строк, Analyze_Data.py).
    resolved, order_hint = _resolve_data_table(
        adapter,
        kind,
        database,
        machine_type,
        detail["archive"],
        data_table_override=data_table or detail.get("data_table"),
    )
    columns_map = _columns_map(adapter, resolved, database)
    col_infos = _column_info_map(adapter, resolved, database)
    file_id_col = _pick(columns_map, "File_ID")
    msk_col = _pick(columns_map, "msk_name")
    run_col = _pick(columns_map, "RunId")
    msk_run = _tch_filename_params(str(detail["filename"] or ""))

    qualified = qualify_table(kind, resolved, database=database)

    def select_rows(
        where_parts: list[str], where_params: list[Any], *, limit: int
    ) -> tuple[list[str], list[tuple]]:
        order_col = _native_order_column(columns_map, order_hint)
        sorts = [(order_col, "asc")] if order_col else []
        stmt = build_select_sql(
            kind, qualified, [], where_parts, where_params, sorts, limit=limit, offset=0
        )
        res = adapter.select(stmt.sql, stmt.params)
        return [str(n) for n in (res.columns or list(columns_map.values()))], list(res.rows)

    names: list[str] = []
    raw_rows: list[tuple] = []
    if file_id_col:
        names, raw_rows = select_rows(
            [f"{quote_ident(kind, file_id_col)} = {ph}"],
            [_normalize_file_id(detail["file_id"])],
            limit=NATIVE_EXPORT_MAX_ROWS,
        )
    if not raw_rows and msk_run and msk_col and run_col:
        names, raw_rows = select_rows(
            [
                f"{quote_ident(kind, msk_col)} = {ph}",
                f"{quote_ident(kind, run_col)} = {ph}",
            ],
            [msk_run[0], int(msk_run[1])],
            limit=NATIVE_EXPORT_MAX_ROWS,
        )
    if not raw_rows:
        raise AppError(
            code="native_export_no_data",
            message=(
                f"Данные файла File_ID={detail['file_id']} не найдены в таблице "
                f"'{resolved}' ни по File_ID, ни по msk_name/RunId из имени файла"
            ),
            http_status=404,
        )
    dict_rows = [{names[i]: value for i, value in enumerate(row)} for row in raw_rows]

    excluded = [name for name in columns_map.values() if name.casefold() in TCH2200_SERVICE_COLUMNS]

    # Ключи запуска: из имени файла, иначе из первых строк данных
    first = dict_rows[0]
    msk_value = msk_run[0] if msk_run else first.get(msk_col or "")
    run_value: Any = None
    if msk_run:
        run_value = int(msk_run[1])
    elif run_col:
        run_value = first.get(run_col)
    batch_col = _pick(columns_map, "batch_id")
    batch_value = first.get(batch_col) if batch_col else None

    # 1. Measurement: колонки измерений без служебных и ItemRun-полей,
    #    порядок как в таблице БД; Id нумеруется заново (в MySQL его нет).
    meas_keep = [
        name
        for name in columns_map.values()
        if name.casefold() not in TCH2200_SERVICE_COLUMNS
        and name.casefold() not in TCH2200_ITEMRUN_COLUMNS
    ]
    meas_columns = [
        _strip_pk(col_infos[name.casefold()]) for name in meas_keep if name.casefold() in col_infos
    ]
    measurement_chunk = _NativeTableChunk(
        table=resolved,
        native_name="Measurement",
        columns=[
            ColumnInfo(name="Id", data_type="INTEGER", primary_key=True),
            *meas_columns,
        ],
        rows=[
            [index + 1] + [row.get(name) for name in meas_keep]
            for index, row in enumerate(dict_rows)
        ],
    )
    chunks: list[_NativeTableChunk] = [measurement_chunk]

    # 2. ItemRun: заголовок запуска из tch2200_item_run (если есть) либо
    #    из полей строк измерений; колонки ItemRun-полей - как в файле
    #    установки. BatchUid в MySQL не хранится - заполняется batch_id.
    first_fold = {str(key).casefold(): value for key, value in first.items()}
    run_row: dict[str, Any] = {}
    run_row_fold: dict[str, Any] = {}
    run_infos: dict[str, Any] = {}
    run_table_resolved = _resolve_table(adapter, "tch2200_item_run", database)
    if run_table_resolved and msk_value is not None and run_value is not None:
        run_columns_map = _columns_map(adapter, run_table_resolved, database)
        run_msk_col = _pick(run_columns_map, "msk_name")
        run_run_col = _pick(run_columns_map, "RunId")
        if run_msk_col and run_run_col:
            run_infos = _column_info_map(adapter, run_table_resolved, database)
            run_qualified = qualify_table(kind, run_table_resolved, database=database)
            run_stmt = build_select_sql(
                kind,
                run_qualified,
                [],
                [
                    f"{quote_ident(kind, run_msk_col)} = {ph}",
                    f"{quote_ident(kind, run_run_col)} = {ph}",
                ],
                [msk_value, run_value],
                [],
                limit=1,
                offset=0,
            )
            run_result = adapter.select(run_stmt.sql, run_stmt.params)
            if run_result.rows:
                run_names = [str(n) for n in (run_result.columns or list(run_columns_map.values()))]
                run_row = {run_names[i]: value for i, value in enumerate(run_result.rows[0])}
                run_row_fold = {str(k).casefold(): v for k, v in run_row.items()}

    # колонки ItemRun: Id, BatchUid, затем натуральные колонки
    # tch2200_item_run (без привязок переноса), затем недостающие поля
    # файла установки (типы - из БД, иначе по умолчанию).
    itemrun_columns: list[Any] = [
        ColumnInfo(name="Id", data_type="INTEGER", primary_key=True),
        ColumnInfo(name="BatchUid", data_type="INTEGER"),
    ]
    for folded, info in run_infos.items():
        if folded in {"id", "msk_name", "batch_id", "msk_id"}:
            continue
        itemrun_columns.append(_strip_pk(info))
    used_folds = {column.name.casefold() for column in itemrun_columns}
    for name, default_type in _TCH_ITEMRUN_DEFAULT_COLUMNS:
        folded = name.casefold()
        if folded in used_folds:
            continue
        info = run_infos.get(folded) or col_infos.get(folded)
        itemrun_columns.append(
            _strip_pk(info) if info else ColumnInfo(name=name, data_type=default_type)
        )
        used_folds.add(folded)

    def itemrun_value(column: Any) -> Any:
        folded = column.name.casefold()
        if folded == "id":
            return run_value
        if folded == "batchuid":
            return batch_value
        if folded in run_row_fold:
            return run_row_fold[folded]
        return first_fold.get(folded)

    chunks.append(
        _NativeTableChunk(
            table=run_table_resolved or "ItemRun",
            native_name="ItemRun",
            columns=itemrun_columns,
            rows=[[itemrun_value(column) for column in itemrun_columns]],
        )
    )

    # 3. Item: Serial из строк измерений (в установке - по строке на файл item)
    serial_col = _pick(columns_map, "serial")
    if serial_col:
        serials: list[Any] = []
        for row in dict_rows:
            value = row.get(serial_col)
            if value is not None and value not in serials:
                serials.append(value)
        if serials:
            chunks.append(
                _NativeTableChunk(
                    table=resolved,
                    native_name="Item",
                    columns=[
                        _strip_pk(col_infos[serial_col.casefold()])
                        or ColumnInfo(name="Serial", data_type="TEXT")
                    ],
                    rows=[[value] for value in serials],
                )
            )

    # 4. Batch: сводка МСК из tch2200_msk_id (Uid в MySQL не хранится -
    #    заполняется Batch_ID; FileName <- SPC_NAME, Resistance <- POWER_R)
    msk_table_resolved = _resolve_table(adapter, "tch2200_msk_id", database)
    if msk_table_resolved:
        msk_columns_map = _columns_map(adapter, msk_table_resolved, database)
        msk_name_col = _pick(msk_columns_map, "MSK_NAME")
        if msk_name_col:
            msk_infos = _column_info_map(adapter, msk_table_resolved, database)
            msk_qualified = qualify_table(kind, msk_table_resolved, database=database)
            where_parts = [f"{quote_ident(kind, msk_name_col)} = {ph}"]
            where_params: list[Any] = [msk_value]
            batch_id_col = _pick(msk_columns_map, "Batch_ID")
            if batch_id_col and batch_value is not None:
                where_parts.append(f"{quote_ident(kind, batch_id_col)} = {ph}")
                where_params.append(batch_value)
            msk_stmt = build_select_sql(
                kind, msk_qualified, [], where_parts, where_params, [], limit=1, offset=0
            )
            msk_result = adapter.select(msk_stmt.sql, msk_stmt.params)
            if msk_result.rows:
                msk_names = [str(n) for n in (msk_result.columns or list(msk_columns_map.values()))]
                msk_row = {msk_names[i]: v for i, v in enumerate(msk_result.rows[0])}

                def msk_cell(*wanted: str) -> tuple[str, Any]:
                    for name in wanted:
                        canonical = msk_columns_map.get(name.casefold())
                        if canonical and canonical in msk_row:
                            return canonical, msk_row.get(canonical)
                    return "", None

                batch_map = (
                    ("Uid", msk_cell("Batch_ID")),
                    ("FileName", msk_cell("SPC_NAME")),
                    ("ReferenceFrequency", msk_cell("REF_F")),
                    ("Power", msk_cell("POWER")),
                    ("ReferenceCL", msk_cell("REF_CL")),
                    ("Resistance", msk_cell("POWER_R")),
                )
                batch_columns: list[Any] = []
                batch_row: list[Any] = []
                for name, (source, _value) in batch_map:
                    if not source:
                        continue
                    info = msk_infos.get(source.casefold())
                    batch_columns.append(
                        ColumnInfo(
                            name=name,
                            data_type=info.data_type if info else "TEXT",
                        )
                    )
                    batch_row.append(msk_row.get(source))
                chunks.append(
                    _NativeTableChunk(
                        table=msk_table_resolved,
                        native_name="Batch",
                        columns=batch_columns,
                        rows=[batch_row],
                    )
                )

    return chunks, excluded


def export_file_native(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    file_id: Any,
    tables: dict[str, str] | None = None,
    data_table: str | None = None,
    output_format: str = "native",
) -> NativeExportResult:
    """Собирает файл в желаемом формате по данным БД для одного файла.

    Строки выбираются жестко по File_ID выбранного файла из таблиц его
    типа установки (kh7700 -> KH7700, tts100/cna-300 -> transat либо
    TTS100, w2200 -> 6 таблиц Saunders, тчх2200 -> tch2200_measurement_data
    по File_ID или msk_name/RunId); поля, добавленные при записи в БД,
    отбрасываются.

    output_format (Этап 28 - файл любой установки сохраняется в желаемом
    формате):
    - "native" - файл формата установки (.dbf/.mdt/.mdb/.db по типу);
    - "dbf"/"mdt" - однофайловый (однотабличный) формат: записывается
      основная (первая) таблица данных файла;
    - "mdb"/"sqlite" - все таблицы файла (Access - через Jackcess);
    - "csv"/"xlsx"/"json" - все таблицы файла (CSV у нескольких таблиц -
      с колонкой Table, XLSX - по листу на таблицу, JSON - формат
      конвертера файлов services/file_convert.py).
    """
    ensure_measure_kind(kind)
    started = monotonic()
    if output_format not in SUPPORTED_EXPORT_FORMATS:
        raise AppError(
            code="native_export_bad_format",
            message=(
                f"Неизвестный формат выгрузки '{output_format}'; поддерживаются "
                f"{', '.join(SUPPORTED_EXPORT_FORMATS)}"
            ),
            http_status=400,
        )
    detail = get_file_detail(adapter, kind=kind, database=database, file_id=file_id, tables=tables)
    machine_type = detail["machine_type"]
    type_key = _fold_type(machine_type)
    fmt = NATIVE_FORMATS.get(type_key)
    # Нативный формат обязателен только для output_format="native" (Этап 28):
    # явный формат выгрузки (dbf/mdt/mdb/sqlite/csv/xlsx/json) доступен
    # файлу любой установки, даже если у ее типа нет "родного" формата.
    if fmt is None and output_format == "native":
        supported = ", ".join(
            f"{key} ({spec['extension']})" for key, spec in NATIVE_FORMATS.items()
        )
        raise AppError(
            code="native_export_unsupported_type",
            message=(
                f"Тип установки '{machine_type}' не имеет нативного формата экспорта. "
                f"Поддерживаются: {supported}"
            ),
            http_status=400,
        )

    if type_key == "saunders":
        service_columns: frozenset[str] = SAUNDERS_SERVICE_COLUMNS
    elif type_key == "тчх2200":
        service_columns = TCH2200_SERVICE_COLUMNS
    else:
        service_columns = DBF_SERVICE_COLUMNS
    archive_flag = detail["archive"]
    file_id_value = _normalize_file_id(detail["file_id"])

    # Таблицы-источники: одна таблица данных (kh7700/transat) либо все
    # таблицы Saunders (w2200) - только отвечающие за установку.
    # Для архивного файла (Archive<>0) данные лежат в <таблица>_archive.
    try:
        archived = int(archive_flag or 0) != 0
    except (TypeError, ValueError):
        archived = bool(archive_flag)
    chunks: list[_NativeTableChunk] = []
    excluded: list[str] = []
    if type_key == "тчх2200":
        # ТЧХ2200: единый файл SQLite в структуре файла установки (6.4)
        chunks, excluded = _tch2200_native_chunks(
            adapter, kind=kind, database=database, detail=detail, data_table=data_table
        )
    elif type_key == "saunders":
        order_hint: str | None = None
        for db_name, file_name in SAUNDERS_NATIVE_TABLES:
            chosen = _resolve_table(adapter, f"{db_name}_archive", database) if archived else None
            chosen = chosen or _resolve_table(adapter, db_name, database)
            if not chosen:
                continue
            chunk = _collect_file_chunk(
                adapter,
                kind=kind,
                database=database,
                resolved=chosen,
                native_name=file_name,
                service_columns=service_columns,
                order_hint=order_hint,
                file_id_value=file_id_value,
            )
            if chunk is None:
                continue
            for column in _columns_map(adapter, chosen, database).values():
                if column.casefold() in service_columns and column not in excluded:
                    excluded.append(column)
            chunks.append(chunk)
    else:
        main_table, order_hint = _resolve_data_table(
            adapter,
            kind,
            database,
            machine_type,
            archive_flag,
            data_table_override=data_table,
        )
        # Основная таблица типа + таблицы драйвера записи (6.3): у TTS-100
        # строки могли быть записаны MDTWrite_1 в TTS100/TTS100_archive.
        candidates = [main_table]
        for candidate in TYPE_DRIVER_TABLES.get(type_key, ()):
            alt = _resolve_table(adapter, candidate, database)
            if (
                alt
                and alt not in candidates
                and _is_archive_table(alt) == _is_archive_table(main_table)
            ):
                candidates.append(alt)
        for candidate_table in candidates:
            chunk = _collect_file_chunk(
                adapter,
                kind=kind,
                database=database,
                resolved=candidate_table,
                native_name=candidate_table,
                service_columns=service_columns,
                order_hint=order_hint,
                file_id_value=file_id_value,
            )
            if chunk is None:
                continue
            for column in _columns_map(adapter, candidate_table, database).values():
                if column.casefold() in service_columns and column not in excluded:
                    excluded.append(column)
            chunks.append(chunk)
            break

    if not chunks:
        raise AppError(
            code="native_export_no_data",
            message=(
                f"Данные файла File_ID={file_id} не найдены в таблицах "
                f"типа '{machine_type}' (или не осталось колонок после "
                "отбрасывания служебных)"
            ),
            http_status=404,
        )

    # Запись в файл (Этап 28): "native" - формат установки по ее типу
    # (KH7700 -> dbf, TTS-100/CNA-300 -> mdt, W2200/Saunders -> mdb,
    # ТЧХ2200 -> sqlite); явный формат выгрузки доступен файлу ЛЮБОЙ
    # установки - данные файла сохраняются в желаемом формате.
    if output_format == "native":
        assert fmt is not None  # проверено выше для "native"
        target = fmt["format"]
        out_format = fmt["format"]
        extension = fmt["extension"]
        media_type = fmt["media_type"]
    else:
        spec = EXPORT_FILE_FORMATS[output_format]
        target = output_format
        out_format = output_format
        extension = spec["extension"]
        media_type = spec["media_type"]

    if target in ("dbf", "mdt"):
        # DBF/MDT - однофайловый (однотабличный) формат: записывается
        # основная (первая) таблица данных файла (у Saunders это Crystal
        # Data, у ТЧХ2200 - Measurement).
        content = export_table_to_dbf_bytes(
            chunks[0].columns,
            chunks[0].rows,
            suffix=extension,
        )
    elif target == "sqlite":
        # ТЧХ2200 native (6.4) и явный sqlite: все таблицы файла - единый файл
        content = export_tables_to_sqlite_bytes(
            [
                {
                    "name": chunk.native_name or chunk.table,
                    "columns": chunk.columns,
                    "rows": chunk.rows,
                }
                for chunk in chunks
            ]
        )
    elif target == "mdb":
        # .mdb: временный файл собирает Jackcess (Java), затем читаем байты
        work_dir = Path(tempfile.mkdtemp(prefix="native_export_mdb_"))
        out_path = work_dir / "export.mdb"
        try:
            spec = {
                "output": str(out_path),
                "version": "V2000",
                "tables": [
                    build_mdb_table_spec(
                        chunk.native_name or chunk.table, chunk.columns, chunk.rows
                    )
                    for chunk in chunks
                ],
            }
            create_mdb_file(spec)
            content = out_path.read_bytes()
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
    elif target == "xlsx":
        content = export_tables_to_xlsx(
            [
                (chunk.native_name or chunk.table, [col.name for col in chunk.columns], chunk.rows)
                for chunk in chunks
            ]
        )
    elif target == "csv":
        content = export_tables_to_csv(
            [
                (chunk.native_name or chunk.table, [col.name for col in chunk.columns], chunk.rows)
                for chunk in chunks
            ]
        )
    else:
        # json: формат конвертера файлов (services/file_convert.py) -
        # файл читается конвертером и страницей «Конвертер файлов» обратно
        content = export_tables_to_json(
            [
                (chunk.native_name or chunk.table, [col.name for col in chunk.columns], chunk.rows)
                for chunk in chunks
            ]
        )

    return NativeExportResult(
        filename=_native_export_filename(detail["filename"], extension),
        content=content,
        media_type=media_type,
        fmt=out_format,
        machine_type=machine_type,
        file_id=detail["file_id"],
        tables=[chunk.table for chunk in chunks],
        row_count=sum(len(chunk.rows) for chunk in chunks),
        excluded_columns=excluded,
        duration_ms=int((monotonic() - started) * 1000),
    )


# -------------------------------------------------------Удаление данных файла


def _deletion_data_tables(type_key: str) -> list[str]:
    """Таблицы данных, где могут лежать строки файла типа установки:
    основная и архивная таблицы (а для transat - еще и таблицы драйвера
    TTS100, имя которых отличается от классического)."""
    spec = TYPE_DATA_TABLES.get(type_key)
    names: list[str] = []
    if spec:
        names.extend([spec["table"], spec["archive"]])
    if type_key == "transat":
        names.extend(["TTS100", "TTS100_archive"])
    # у Saunders очищаем все таблицы установки, не только crystal data
    if type_key == "saunders":
        for db_name, _ in SAUNDERS_NATIVE_TABLES:
            for candidate in (db_name, f"{db_name}_archive"):
                if candidate not in names:
                    names.append(candidate)
    unique: list[str] = []
    for name in names:
        if name not in unique:
            unique.append(name)
    return unique


@dataclass(slots=True)
class MeasureFileDeleteResult:
    """Итог удаления всех данных файла из БД (строго по File_ID)."""

    file_id: Any
    filename: str
    machine_type: str | None
    data_tables: list[dict[str, Any]] = field(default_factory=list)
    ms_files_deleted: int = 0
    files_deleted: int = 0
    saunders_deleted: int = 0
    total_deleted: int = 0
    duration_ms: int = 0


def delete_file_data(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    file_id: Any,
    tables: dict[str, str] | None = None,
) -> MeasureFileDeleteResult:
    """Удаляет все данные выбранного файла из БД - жестко по File_ID.

    Порядок как в приеме файлов: строки таблиц данных типа установки
    (основные и архивные, включая все таблицы Saunders для W2200), копия
    в MS_Files, строка метаданных files (ID = File_ID) и строка журнала
    saunders (File_ID). Имя файла нигде не участвует: совпадающие имена
    не влияют на выбор - только File_ID.
    """
    ensure_measure_kind(kind)
    started = monotonic()
    if getattr(adapter.config, "read_only", False):
        raise ReadOnlyViolationError()

    # Карточка проверяет существование файла в журнале по File_ID
    detail = get_file_detail(adapter, kind=kind, database=database, file_id=file_id, tables=tables)
    file_id_value = _normalize_file_id(detail["file_id"])
    machine_type = detail["machine_type"]
    type_key = _fold_type(machine_type)
    ph = placeholder(kind)

    def _delete_by_file_id(table_name: str, column: str = "File_ID") -> int:
        resolved = _resolve_table(adapter, table_name, database)
        if resolved is None:
            return 0
        columns_map = _columns_map(adapter, resolved, database)
        key_col = _pick(columns_map, column)
        if not key_col:
            return 0
        result = adapter.execute(
            f"DELETE FROM {qualify_table(kind, resolved, database=database)} "
            f"WHERE {quote_ident(kind, key_col)} = {ph}",
            [file_id_value],
        )
        return max(0, result.row_count)

    # 1. Строки таблиц данных типа установки (основные и архивные)
    data_tables: list[dict[str, Any]] = []
    for table_name in _deletion_data_tables(type_key):
        deleted = _delete_by_file_id(table_name)
        if deleted:
            data_tables.append({"table": table_name, "deleted": deleted})

    # ТЧХ2200 хранит данные также по msk_name/RunId из имени файла
    if type_key == "тчх2200":
        msk_run = _tch_filename_params(str(detail["filename"] or ""))
        if msk_run:
            resolved = _resolve_table(adapter, "tch2200_measurement_data", database)
            if resolved:
                columns_map = _columns_map(adapter, resolved, database)
                msk_col = _pick(columns_map, "msk_name")
                run_col = _pick(columns_map, "RunId")
                if msk_col and run_col:
                    result = adapter.execute(
                        f"DELETE FROM {qualify_table(kind, resolved, database=database)} "
                        f"WHERE {quote_ident(kind, msk_col)} = {ph} "
                        f"AND {quote_ident(kind, run_col)} = {ph}",
                        [msk_run[0], msk_run[1]],
                    )
                    deleted = max(0, result.row_count)
                    if deleted:
                        data_tables.append({"table": resolved, "deleted": deleted})

    # 2. Копия данных файла (WriteToMSFiles драйверов KH7700/TTS100)
    ms_files_deleted = _delete_by_file_id("MS_Files")

    # 3. Метаданные файла: files.ID = File_ID
    cfg = _table_config(tables)
    files_deleted = 0
    files_resolved = _resolve_table(adapter, cfg.file_meta, database)
    if files_resolved:
        files_deleted = _delete_by_file_id(files_resolved, column="ID")

    # 4. Строка журнала (якорь файла) - последней
    saunders_deleted = _delete_by_file_id(cfg.file_log)

    data_rows = sum(item["deleted"] for item in data_tables)
    return MeasureFileDeleteResult(
        file_id=detail["file_id"],
        filename=detail["filename"],
        machine_type=machine_type,
        data_tables=data_tables,
        ms_files_deleted=ms_files_deleted,
        files_deleted=files_deleted,
        saunders_deleted=saunders_deleted,
        total_deleted=data_rows + ms_files_deleted + files_deleted + saunders_deleted,
        duration_ms=int((monotonic() - started) * 1000),
    )
