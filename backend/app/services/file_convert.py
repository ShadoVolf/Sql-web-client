"""Универсальная конвертация форматов файлов (Этап 28).

Опыт Temperature_Measure (DashBoard_New): данные файла любой установки
при обработке приводятся к единому представлению (DataFrame с колонками
Position/Temp/Fs/Fl/R/...), после чего сохраняются в нужном формате
(XLSX с оформлением, PDF, CSV). Здесь то же преобразование делается на
сервере между самими файлами, без десктопного приложения:

1. Конвертер файлов - открыт один файл, получен файл другого формата
   (страница «Конвертер файлов», POST /api/file-convert).
2. Экспорт из БД - файл любой установки (KH7700, TTS-100/CNA-300,
   W2200/Saunders, ТЧХ2200) сохраняется в желаемом формате
   (export_file_native в measure_files, format=<желаемый формат>).

Входные форматы (по расширению файла):

- .dbf / .mdt            - dBase III/IV (KH7700, TTS-100/CNA-300);
                           библиотека dbf, кодировка cp866/cp1251;
- .mdb / .accdb/.qcc/.run - Microsoft Access (W2200/Saunders);
                           access-parser (чистый Python, Этап 16);
- .db / .sqlite          - файл SQLite (ТЧХ2200), sqlite3;
- .csv                   - CSV, UTF-8 (BOM) либо cp1251, разделитель
                           определяется автоматически (,/;/\t/|);
- .xlsx                  - книга Excel, лист = таблица;
- .json                  - формат конвертера {"tables": [...]} или
                           список записей [{колонка: значение, ...}].

Выходные форматы: csv, xlsx, json, sqlite (.db), dbf, mdt, mdb.
Запись повторяет нативный экспорт (native_export.py): DBF/MDT - cp1251,
MDB - Jackcess (Java, tools/mdb-writer), SQLite - sqlite3.

Промежуточное представление всех таблиц - ConvertTable
(имя, колонки, строки): один источник может содержать несколько таблиц
(XLSX - листы, Access - таблицы, SQLite - таблицы, JSON - ключи).
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime
from datetime import time as dt_time
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.core.errors import AppError
from app.services.export import export_tables_to_csv, export_tables_to_xlsx
from app.services.native_export import (
    build_mdb_table_spec,
    create_mdb_file,
    export_table_to_dbf_bytes,
    export_tables_to_sqlite_bytes,
    mdb_writer_state,
)

# ------------------------------------------------------------- Каталог форматов

#: Входные форматы: ключ -> (расширения, подпись, media_type приемника нет)
INPUT_EXTENSIONS: dict[str, str] = {
    ".dbf": "dbf",
    ".mdt": "mdt",
    ".mdb": "mdb",
    ".accdb": "mdb",
    ".qcc": "mdb",
    ".run": "mdb",
    ".db": "sqlite",
    ".sqlite": "sqlite",
    ".csv": "csv",
    ".xlsx": "xlsx",
    ".json": "json",
}

#: Выходные форматы: ключ -> спецификация (расширение, media_type, подпись)
OUTPUT_FORMATS: dict[str, dict[str, str]] = {
    "csv": {
        "extension": ".csv",
        "media_type": "text/csv; charset=utf-8",
        "label": "CSV (UTF-8)",
        "tables": "multi",
    },
    "xlsx": {
        "extension": ".xlsx",
        "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "label": "XLSX (Excel)",
        "tables": "multi",
    },
    "json": {
        "extension": ".json",
        "media_type": "application/json; charset=utf-8",
        "label": "JSON",
        "tables": "multi",
    },
    "sqlite": {
        "extension": ".db",
        "media_type": "application/x-sqlite3",
        "label": "SQLite (.db)",
        "tables": "multi",
    },
    "mdb": {
        "extension": ".mdb",
        "media_type": "application/x-msaccess",
        "label": "Access (.mdb)",
        "tables": "multi",
    },
    "dbf": {
        "extension": ".dbf",
        "media_type": "application/x-dbf",
        "label": "DBF (dBase III/IV)",
        "tables": "single",
    },
    "mdt": {
        "extension": ".mdt",
        "media_type": "application/x-dbf",
        "label": "MDT (аналог dBase IV)",
        "tables": "single",
    },
}

#: Кодировки DBF/MDT - как в адаптере dbf (ALLOWED_DBF_ENCODINGS)
DBF_ENCODINGS = ("cp866", "cp1251")

#: Системные таблицы Access, которые не считаются данными пользователя
_ACCESS_SYSTEM_PREFIXES = ("MSys", "~")


class ConvertColumn:
    """Легкая колонка для писателей: совместима с ColumnInfo адаптеров
    (name/data_type/max_length/primary_key)."""

    __slots__ = ("name", "data_type", "max_length", "primary_key")

    def __init__(self, name: str, data_type: str, max_length: int = 0) -> None:
        self.name = str(name)
        self.data_type = data_type
        self.max_length = int(max_length or 0)
        self.primary_key = False

    def __repr__(self) -> str:  # pragma: no cover - отладочное
        return f"ConvertColumn({self.name!r}, {self.data_type!r})"


@dataclass(slots=True)
class ConvertTable:
    """Таблица промежуточного представления: имя, колонки, строки значений."""

    name: str
    columns: list[str]
    rows: list[list[Any]] = field(default_factory=list)

    @property
    def row_count(self) -> int:
        return len(self.rows)


@dataclass(slots=True)
class ConvertResult:
    """Итог конвертации: содержимое файла-приемника и метаданные."""

    filename: str
    content: bytes
    media_type: str
    target_format: str
    source_format: str
    tables: list[str]
    row_count: int
    column_count: int


# ------------------------------------------------------------- Определение формата


def detect_input_format(filename: str) -> str:
    """Входной формат по расширению имени файла (dbf/mdt/mdb/sqlite/csv/xlsx/json)."""
    ext = Path(filename or "").suffix.lower()
    fmt = INPUT_EXTENSIONS.get(ext)
    if fmt is None:
        supported = ", ".join(sorted(INPUT_EXTENSIONS))
        raise AppError(
            code="convert_unsupported_input",
            message=(
                f"Неизвестный тип файла '{ext or 'без расширения'}'. Поддерживаются: {supported}"
            ),
            http_status=400,
        )
    return fmt


def _fold_table_name(name: str, used: set[str]) -> str:
    """Уникальное имя таблицы без запрещенных символов (листы Excel и т.п.)."""
    clean = "".join(ch if (ch.isalnum() or ch in "_ -") else "_" for ch in str(name or "")).strip()
    clean = clean[:100] or "Table"
    candidate = clean
    suffix = 2
    while candidate.casefold() in used:
        candidate = f"{clean}_{suffix}"
        suffix += 1
    used.add(candidate.casefold())
    return candidate


# ------------------------------------------------------------- Читатели


def _read_dbf_table(path: Path, encoding: str) -> ConvertTable:
    """Читает файл .dbf/.mdt (одна таблица) библиотекой dbf.

    Логика чтения - как в адаптере dbf_adapter.read_records: только
    неудаленные записи, текст без хвостовых пробелов, даты в ISO.
    """
    import dbf as dbf_lib

    if encoding not in DBF_ENCODINGS:
        raise AppError(
            code="convert_bad_encoding",
            message=(
                f"Неподдерживаемая кодировка DBF/MDT '{encoding}'. Доступны: {', '.join(DBF_ENCODINGS)}"
            ),
            http_status=400,
        )
    tbl = dbf_lib.Table(str(path), codepage=encoding)
    tbl.open(mode=dbf_lib.READ_ONLY)
    try:
        fields = [str(fn) for fn in tbl.field_names]
        infos = {fn: tbl.field_info(fn) for fn in fields}
        rows: list[list[Any]] = []
        for rec in tbl:
            if dbf_lib.is_deleted(rec):
                continue
            rows.append([_dbf_cell(rec[fn], infos[fn]) for fn in fields])
        return ConvertTable(_fold_table_name(path.stem, set()), fields, rows)
    finally:
        tbl.close()


def _dbf_cell(value: Any, field_info: Any) -> Any:
    """Значение DBF к нейтральному виду (зеркало адаптера dbf_adapter)."""
    if value is None:
        return None
    if isinstance(value, str):
        return value.rstrip()
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, bool):
        return int(value)
    return value


def _read_sqlite_tables(path: Path) -> list[ConvertTable]:
    """Читает пользовательские таблицы файла SQLite (ТЧХ2200 - .db)."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        names = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        tables: list[ConvertTable] = []
        used: set[str] = set()
        for name in names:
            cur = conn.execute(f'SELECT * FROM "{name}"')
            columns = [str(d[0]) for d in cur.description]
            rows = [list(row) for row in cur.fetchall()]
            tables.append(ConvertTable(_fold_table_name(name, used), columns, rows))
        return tables
    finally:
        conn.close()


def _read_access_tables(path: Path) -> list[ConvertTable]:
    """Читает таблицы файла Access через access-parser (как Этап 16).

    parse_table возвращает {колонка: [значения по строкам]} - собираем
    строки по максимуму длины колонок.
    """
    from access_parser import AccessParser

    try:
        parser = AccessParser(str(path))
        names = [str(name) for name in parser.catalog]
    except Exception as exc:
        raise AppError(
            code="convert_read_failed",
            message=f"Не удалось разобрать файл Access '{path.name}': {exc}",
            http_status=400,
        ) from exc
    tables: list[ConvertTable] = []
    used: set[str] = set()
    for name in names:
        if name.startswith(_ACCESS_SYSTEM_PREFIXES):
            continue
        try:
            data = parser.parse_table(name)
        except Exception:
            continue  # системная/битая таблица - пропускаем, остальные читаем
        if not isinstance(data, dict):
            continue
        columns = [str(col) for col in data.keys()]
        column_values = [
            list(data[col]) if isinstance(data[col], (list, tuple)) else [] for col in columns
        ]
        row_count = max((len(values) for values in column_values), default=0)
        rows = [
            [_jsonable(values[i]) if i < len(values) else None for values in column_values]
            for i in range(row_count)
        ]
        tables.append(ConvertTable(_fold_table_name(name, used), columns, rows))
    if not tables:
        raise AppError(
            code="convert_no_tables",
            message=f"В файле Access '{path.name}' не найдено пользовательских таблиц",
            http_status=400,
        )
    return tables


def _read_csv_table(path: Path) -> ConvertTable:
    """Читает CSV: UTF-8 (BOM) либо cp1251, разделитель - автоматически."""
    raw = path.read_bytes()
    text = None
    for codec in ("utf-8-sig", "cp1251"):
        try:
            text = raw.decode(codec)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw.decode("utf-8", errors="replace")
    sample = text[:65536]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    materialized = list(reader)
    if not materialized:
        raise AppError(
            code="convert_no_tables",
            message=f"Файл '{path.name}' пуст",
            http_status=400,
        )
    header = [str(col).strip() for col in materialized[0]]
    rows = [
        row[: len(header)] if len(row) > len(header) else row + [""] * (len(header) - len(row))
        for row in materialized[1:]
    ]
    rows = [[_csv_cell(value) for value in row] for row in rows]
    return ConvertTable(_fold_table_name(path.stem, set()), header, rows)


def _csv_cell(value: str) -> Any:
    """Значение CSV к нейтральному виду: число/пустая строка -> число/None."""
    text = value.strip()
    if text == "":
        return None
    lowered = text.lower()
    if lowered in ("true", "да"):
        return 1
    if lowered in ("false", "нет"):
        return 0
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text.replace(",", "."))
    except ValueError:
        pass
    return text


def _read_xlsx_tables(path: Path) -> list[ConvertTable]:
    """Читает книгу Excel: каждый непустой лист = таблица."""
    from openpyxl import load_workbook

    wb = load_workbook(str(path), read_only=True, data_only=True)
    try:
        tables: list[ConvertTable] = []
        used: set[str] = set()
        for ws in wb.worksheets:
            materialized = [list(row) for row in ws.iter_rows(values_only=True)]
            while materialized and all(value is None for value in materialized[-1]):
                materialized.pop()
            if len(materialized) < 1:
                continue
            header = [_xlsx_header_cell(value, idx) for idx, value in enumerate(materialized[0])]
            while header and header[-1] is None:
                header.pop()
            if not header:
                continue
            width = len(header)
            rows = [
                [_jsonable(value) for value in row[:width]] + [None] * max(0, width - len(row))
                for row in materialized[1:]
            ]
            names = [str(name) for name in header]
            tables.append(ConvertTable(_fold_table_name(ws.title, used), names, rows))
        return tables
    finally:
        wb.close()


def _xlsx_header_cell(value: Any, index: int) -> Any:
    """Заголовок листа: пустая ячейка получает имя ColumnN."""
    if value is None or str(value).strip() == "":
        return f"Column{index + 1}"
    return _jsonable(value)


def _read_json_tables(path: Path) -> list[ConvertTable]:
    """Читает JSON: формат конвертера {"tables": [...]} или список записей.

    Формат конвертера: {"tables": [{"name": ..., "columns": [...],
    "rows": [[...], ...]}, ...]}. Список записей [{колонка: значение}]
    становится одной таблицей (имя - имя файла).
    """
    try:
        payload = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise AppError(
            code="convert_read_failed",
            message=f"Файл '{path.name}' не является корректным JSON: {exc}",
            http_status=400,
        ) from exc

    if isinstance(payload, dict) and isinstance(payload.get("tables"), list):
        tables: list[ConvertTable] = []
        used: set[str] = set()
        for item in payload["tables"]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or f"Table{len(tables) + 1}")
            columns = [str(col) for col in item.get("columns") or []]
            raw_rows = item.get("rows") or []
            rows: list[list[Any]] = []
            for row in raw_rows:
                if isinstance(row, list):
                    rows.append([_jsonable(value) for value in row])
                elif isinstance(row, dict):
                    rows.append([_jsonable(row.get(col)) for col in columns])
            if not columns and rows:
                columns = [f"Column{idx + 1}" for idx in range(len(rows[0]))]
            tables.append(ConvertTable(_fold_table_name(name, used), columns, rows))
        if tables:
            return tables

    if isinstance(payload, list):
        records = [item for item in payload if isinstance(item, dict)]
        columns: list[str] = []
        for record in records:
            for key in record:
                if key not in columns:
                    columns.append(str(key))
        rows = [[_jsonable(record.get(col)) for col in columns] for record in records]
        if columns:
            return [ConvertTable(_fold_table_name(path.stem, set()), columns, rows)]

    raise AppError(
        code="convert_read_failed",
        message=(
            f"Файл '{path.name}': ожидается {{\"tables\": [...]}} или список записей [{{...}}]"
        ),
        http_status=400,
    )


def _jsonable(value: Any) -> Any:
    """Значение к виду, пригодному для любого писателя (строки/JSON/DBF)."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, dt_time):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def read_tables_from_file(path: Path, filename: str, encoding: str = "cp866") -> list[ConvertTable]:
    """Читает файл источника в промежуточное представление.

    Список таблиц: DBF/MDT/CSV - одна таблица; XLSX (листы),
    Access (таблицы), SQLite (таблицы), JSON (ключи tables) - все
    таблицы файла.
    """
    fmt = detect_input_format(filename)
    if fmt in ("dbf", "mdt"):
        return [_read_dbf_table(path, encoding)]
    if fmt == "sqlite":
        return _read_sqlite_tables(path)
    if fmt == "mdb":
        return _read_access_tables(path)
    if fmt == "csv":
        return [_read_csv_table(path)]
    if fmt == "xlsx":
        return _read_xlsx_tables(path)
    return _read_json_tables(path)


# ------------------------------------------------------------- Типы колонок


def infer_columns(table: ConvertTable) -> list[ConvertColumn]:
    """Типы колонок по данным (integer/float/bool/date/datetime/text).

    Колонка получает самый «узкий» тип, который подходит всем значениям:
    все целые -> INTEGER, появились вещественные -> FLOAT, True/False ->
    BOOLEAN, даты -> DATE/DATETIME, иначе текст. None не мешает выводу.
    """
    widths = len(table.columns)
    kinds: list[set[str]] = [set() for _ in range(widths)]
    for row in table.rows:
        for idx in range(min(widths, len(row))):
            value = row[idx]
            if value is None:
                continue
            kinds[idx].add(_value_kind(value))
    columns: list[ConvertColumn] = []
    for idx, name in enumerate(table.columns):
        present = kinds[idx] if idx < len(kinds) else set()
        columns.append(ConvertColumn(name, _column_type(present, table, idx)))
    return columns


def _value_kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, (float, Decimal)):
        return "float"
    if isinstance(value, datetime):
        return "datetime"
    if isinstance(value, date):
        return "date"
    if isinstance(value, dt_time):
        return "time"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "binary"
    return "text"


def _column_type(kinds: set[str], table: ConvertTable, idx: int) -> str:
    if not kinds:
        return "TEXT"
    if kinds == {"bool"}:
        return "BOOLEAN"
    if kinds == {"integer"}:
        return "INTEGER"
    if kinds <= {"integer", "float"}:
        return "FLOAT"
    if kinds <= {"date", "datetime"}:
        return "DATETIME" if "datetime" in kinds else "DATE"
    if kinds <= {"date", "time"}:
        return "DATETIME"
    max_len = 0
    for row in table.rows:
        if idx < len(row) and isinstance(row[idx], str):
            max_len = max(max_len, len(row[idx]))
    return "TEXT" if max_len <= 255 else "MEMO"


def _cell_for_type(value: Any, data_type: str) -> Any:
    """Значение к типу колонки приемника (bool/int/float/text)."""
    if value is None:
        return None
    family = data_type.upper()
    if family == "BOOLEAN":
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float)) and value in (0, 1):
            return int(value)
        text = str(value).strip().lower()
        if text in ("true", "да", "1", "t", "y"):
            return 1
        if text in ("false", "нет", "0", "f", "n"):
            return 0
        return int(bool(text))
    if family in ("INTEGER", "FLOAT"):
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float, Decimal)):
            return value
        text = str(value).strip().replace(",", ".")
        try:
            return int(text) if family == "INTEGER" else float(text)
        except ValueError:
            return None if text == "" else value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return value


# ------------------------------------------------------------- Писатели


def _normalize_table(table: ConvertTable) -> tuple[list[ConvertColumn], list[list[Any]]]:
    """Колонки с выведенными типами + строки, приведенные к этим типам."""
    columns = infer_columns(table)
    {column.name: idx for idx, column in enumerate(columns)}
    rows: list[list[Any]] = []
    for row in table.rows:
        normalized = [None] * len(columns)
        for idx, column in enumerate(columns):
            if idx < len(row):
                normalized[idx] = _cell_for_type(row[idx], column.data_type)
        rows.append(normalized)
    return columns, rows


def _write_dbf_bytes(tables: list[ConvertTable], suffix: str) -> bytes:
    """DBF/MDT - однофайловый (однотабличный) формат: пишется первая
    (основная) таблица источника."""
    if not tables:
        raise AppError(
            code="convert_no_tables",
            message="В источнике нет таблиц для записи в DBF/MDT",
            http_status=400,
        )
    table = tables[0]
    columns, rows = _normalize_table(table)
    return export_table_to_dbf_bytes(columns, rows, suffix=suffix)


def _write_sqlite_bytes(tables: list[ConvertTable]) -> bytes:
    """SQLite .db: все таблицы источника."""
    specs: list[dict[str, Any]] = []
    for table in tables:
        columns, rows = _normalize_table(table)
        if not columns:
            continue
        specs.append({"name": table.name, "columns": columns, "rows": rows})
    if not specs:
        raise AppError(
            code="convert_no_tables",
            message="В источнике нет таблиц с колонками для записи в SQLite",
            http_status=400,
        )
    return export_tables_to_sqlite_bytes(specs)


def _write_mdb_bytes(tables: list[ConvertTable]) -> bytes:
    """Access .mdb через Jackcess (Java) - все таблицы источника."""
    state = mdb_writer_state()
    if not state["available"]:
        raise AppError(
            code="mdb_writer_unavailable",
            message=(
                "Запись .mdb недоступна: не хватает "
                + ", ".join(state["missing"])
                + ". Установите JRE (apt install default-jre-headless)"
            ),
            http_status=503,
        )
    specs: list[dict[str, Any]] = []
    for table in tables:
        columns, rows = _normalize_table(table)
        if not columns:
            continue
        specs.append(build_mdb_table_spec(table.name, columns, rows))
    if not specs:
        raise AppError(
            code="convert_no_tables",
            message="В источнике нет таблиц с колонками для записи в .mdb",
            http_status=400,
        )
    work_dir = Path(tempfile.mkdtemp(prefix="file_convert_mdb_"))
    out_path = work_dir / "convert.mdb"
    try:
        create_mdb_file({"output": str(out_path), "version": "V2000", "tables": specs})
        return out_path.read_bytes()
    finally:
        import shutil

        shutil.rmtree(work_dir, ignore_errors=True)


def _write_csv_bytes(tables: list[ConvertTable]) -> bytes:
    """CSV: одна таблица - обычный CSV, несколько - с колонкой Table."""
    specs = []
    for table in tables:
        columns, rows = _normalize_table(table)
        specs.append((table.name, [column.name for column in columns], rows))
    return export_tables_to_csv(specs)


def _write_xlsx_bytes(tables: list[ConvertTable]) -> bytes:
    """XLSX: лист на таблицу источника."""
    specs = []
    for table in tables:
        columns, rows = _normalize_table(table)
        specs.append((table.name, [column.name for column in columns], rows))
    return export_tables_to_xlsx(specs)


def _write_json_bytes(tables: list[ConvertTable]) -> bytes:
    """JSON формата конвертера: {"tables": [...]} - обратим в вход."""
    payload: dict[str, Any] = {"table_count": len(tables)}
    payload["tables"] = [
        {"name": table.name, "columns": table.columns, "rows": table.rows} for table in tables
    ]
    return json.dumps(payload, ensure_ascii=False, default=_json_default).encode("utf-8")


def _json_default(value: Any) -> Any:
    """Сериализация дат/Decimal/байтов для JSON-писателя."""
    return _jsonable(value)


def write_tables_to_bytes(
    tables: list[ConvertTable], target_format: str
) -> tuple[bytes, dict[str, str]]:
    """Пишет таблицы в файл приемника: (содержимое, спецификация формата)."""
    spec = OUTPUT_FORMATS.get(target_format)
    if spec is None:
        supported = ", ".join(OUTPUT_FORMATS)
        raise AppError(
            code="convert_unsupported_output",
            message=f"Неизвестный целевой формат '{target_format}'. Поддерживаются: {supported}",
            http_status=400,
        )
    if target_format in ("dbf", "mdt"):
        content = _write_dbf_bytes(tables, suffix=spec["extension"])
    elif target_format == "sqlite":
        content = _write_sqlite_bytes(tables)
    elif target_format == "mdb":
        content = _write_mdb_bytes(tables)
    elif target_format == "csv":
        content = _write_csv_bytes(tables)
    elif target_format == "xlsx":
        content = _write_xlsx_bytes(tables)
    else:
        content = _write_json_bytes(tables)
    return content, spec


# ------------------------------------------------------------- Главная функция


def convert_file(
    path: Path,
    filename: str,
    *,
    target_format: str,
    encoding: str = "cp866",
    base_name: str | None = None,
) -> ConvertResult:
    """Конвертирует файл источника в целевой формат.

    path - временный файл с содержимым загрузки, filename - исходное
    имя (по нему определяется входной формат и имя результата),
    encoding - кодировка чтения DBF/MDT (cp866/cp1251). Имя результата -
    имя источника с новым расширением (base_name переопределяет базу).
    """
    source_format = detect_input_format(filename)
    tables = read_tables_from_file(path, filename, encoding=encoding)
    tables = [table for table in tables if table.columns]
    if not tables:
        raise AppError(
            code="convert_no_tables",
            message=f"В файле '{filename}' не найдено таблиц с данными",
            http_status=400,
        )
    content, spec = write_tables_to_bytes(tables, target_format)
    stem = Path(base_name or filename).stem or "converted"
    result_name = f"{stem}{spec['extension']}"
    return ConvertResult(
        filename=result_name,
        content=content,
        media_type=spec["media_type"],
        target_format=target_format,
        source_format=source_format,
        tables=[table.name for table in tables],
        row_count=sum(table.row_count for table in tables),
        column_count=sum(len(table.columns) for table in tables),
    )


def formats_report() -> dict[str, Any]:
    """Каталог форматов для GET /api/file-convert/formats (UI конвертера)."""
    return {
        "input_formats": [
            {"key": key.lstrip("."), "extension": key, "label": label}
            for key, label in _INPUT_LABELS
        ],
        "output_formats": [
            {"key": key, "extension": spec["extension"], "label": spec["label"]}
            for key, spec in OUTPUT_FORMATS.items()
        ],
        "dbf_encodings": list(DBF_ENCODINGS),
        "mdb_writer_available": mdb_writer_state()["available"],
        "mdb_writer_missing": mdb_writer_state()["missing"],
        "notes": [
            "DBF и MDT - однофайловые (однотабличные) форматы: записывается "
            "первая таблица источника (основная таблица данных).",
            "Многостраничные источники (XLSX-листы, Access, SQLite, JSON) "
            "полностью переносятся в XLSX/JSON/SQLite/.mdb.",
            "CSV у нескольких таблиц добавляет служебную колонку Table "
            "с именем таблицы каждой строки.",
        ],
    }


_INPUT_LABELS: list[tuple[str, str]] = [
    (".dbf", "DBF - dBase III/IV/FoxPro (KH7700)"),
    (".mdt", "MDT - аналог dBase IV (TTS-100/CNA-300)"),
    (".mdb", "Access .mdb (W2200/Saunders)"),
    (".accdb", "Access .accdb"),
    (".qcc", "Access .qcc"),
    (".run", "Access .run"),
    (".db", "SQLite .db (ТЧХ2200)"),
    (".sqlite", "SQLite .sqlite"),
    (".csv", "CSV"),
    (".xlsx", "Excel .xlsx"),
    (".json", "JSON"),
]
