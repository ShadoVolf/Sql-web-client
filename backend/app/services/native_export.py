"""Экспорт данных файла измерений в формате его установки (Этап 25).

Обратная операция драйверной записи (Этап 19): строки из таблиц БД
собираются в файл того формата, в котором файл пришел с установки:

- KH7700 (тип установки kh7700)    -> .dbf (обратно DBFWrite/CopyDBF);
- TTS100 / CNA-300 (тип transat)    -> .mdt (MDT - аналог dBase IV);
- W2200 / Saunders (тип saunders)   -> .mdb (6 таблиц Saunders, как в
  исходном файле Access: Crystal Data, Configuration, Post Process Data,
  Setup Data, Setup File Headers, Temperature Table).

Поля, добавленные при записи в БД (addFilesData драйверов), в экспорт не
попадают (Этап 19 записал их сам - здесь обратное преобразование):

- KH7700/TTS100: FileName, FileSize, File_ID, File_MD5, M_Type, Machine
  и суррогатный автоинкрементный ID;
- Saunders/W2200: Name, Size, Machine, MD5, M_Type, File_ID.

DBF/MDT пишутся библиотекой dbf (кодировка cp1251 - как в драйверах
Main). Файл .mdb собирает Jackcess (Java) - единственная зрелая
библиотека, создающая настоящие базы Access в Linux без Access Database
Engine и Windows. Каталог tools/mdb-writer/lib содержит jar-файлы jackcess,
commons-lang3 и commons-logging (Apache License 2.0); MdbWriter.class
собран из MdbWriter.java:

    javac -encoding UTF-8 -cp "lib/*" -d . MdbWriter.java
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import date, datetime
from datetime import time as dt_time
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.core.errors import AppError

# ---------------------------------------------------------------- Форматы

# Нативный формат по каноническому типу установки (_fold_type из
# measure_files): kh7700 / transat (tts100, cna-300) / saunders (w2200) /
# тчх2200 (tch2200, tchx2200 - единый файл SQLite, задача 6.4).
NATIVE_FORMATS: dict[str, dict[str, str]] = {
    "kh7700": {
        "format": "dbf",
        "extension": ".dbf",
        "label": "KH7700 (.dbf, Kolinker)",
        "media_type": "application/x-dbf",
    },
    "transat": {
        "format": "mdt",
        "extension": ".mdt",
        "label": "TTS100 (CNA-300, .mdt)",
        "media_type": "application/x-dbf",
    },
    "saunders": {
        "format": "mdb",
        "extension": ".mdb",
        "label": "W2200 / Saunders (.mdb, Access)",
        "media_type": "application/x-msaccess",
    },
    "тчх2200": {
        "format": "sqlite",
        "extension": ".db",
        "label": "ТЧХ2200 (.db, SQLite)",
        "media_type": "application/x-sqlite3",
    },
}

# Колонки, которые драйверы Main добавили к строкам при записи в БД
# (addFilesData); в нативный экспорт они не попадают. Регистр игнорируется.
DBF_SERVICE_COLUMNS: frozenset[str] = frozenset(
    {"filename", "filesize", "file_id", "file_md5", "m_type", "machine", "id"}
)
SAUNDERS_SERVICE_COLUMNS: frozenset[str] = frozenset(
    {"name", "size", "machine", "md5", "m_type", "file_id"}
)

# ТЧХ2200: колонки, добавленные при переносе SQLite -> MySQL (To_msql.py,
# TCH2200): суррогатный ID, привязка файла и серийный номер/партия/МСК.
TCH2200_SERVICE_COLUMNS: frozenset[str] = frozenset(
    {"id", "file_id", "serial", "msk_name", "batch_id", "msk_id"}
)
# Колонки tch2200_measurement_data, взятые из ItemRun (Position,
# ThermalProfileId, ...): в файле установки они живут в ItemRun, поэтому
# при сборке SQLite возвращаются туда, а из Measurement исключаются.
TCH2200_ITEMRUN_COLUMNS: frozenset[str] = frozenset(
    {
        "position",
        "thermalprofileid",
        "thermalprofilename",
        "palletname",
        "filename",
        "referencefrequency",
    }
)

# Максимум символов в C(n) DBF без учета байта-признака конца
DBF_TEXT_LIMIT = 254


# ---------------------------------------------------------------- DBF / MDT


def _dbf_field_name(name: str, used: set[str]) -> str:
    """Имя поля DBF: до 10 символов, уникально в таблице (A..Z, 0-9, _)."""
    clean = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in str(name))
    base = (clean or "F").upper()[:10]
    candidate = base
    suffix = 1
    while candidate in used:
        tail = str(suffix)
        candidate = base[: 10 - len(tail)] + tail
        suffix += 1
    used.add(candidate)
    return candidate


def dbf_field_defs(
    columns: list[Any],
    *,
    field_names: dict[str, str] | None = None,
    text_sizes: dict[str, int] | None = None,
) -> list[str]:
    """Описания полей DBF по колонкам БД: C(n) / N(18,s) / D / L.

    columns - список ColumnInfo адаптера. field_names заполняется
    соответствием имя колонки -> имя поля DBF (для записи значений),
    text_sizes - готовые размеры C(n) по данным (иначе max_length).
    """
    from app.services.values import family_of

    defs: list[str] = []
    used: set[str] = set()
    mapping = field_names if field_names is not None else {}
    sizes = text_sizes or {}
    for column in columns:
        name = _dbf_field_name(column.name, used)
        mapping[column.name] = name
        family = family_of(column.data_type)
        length = sizes.get(column.name) or column.max_length or 0
        if family == "integer":
            defs.append(f"{name} N(18,0)")
        elif family in ("float", "decimal"):
            defs.append(f"{name} N(18,4)")
        elif family == "bool":
            defs.append(f"{name} L")
        elif family in ("date", "datetime"):
            defs.append(f"{name} D")
        elif family == "binary":
            defs.append(f"{name} C({DBF_TEXT_LIMIT})")
        else:
            size = max(1, min(length or 50, DBF_TEXT_LIMIT))
            defs.append(f"{name} C({size})")
    if not defs:
        raise AppError(
            code="native_export_no_columns",
            message="Для экспорта в DBF/MDT не осталось колонок",
            http_status=400,
        )
    return defs


def _dbf_value(value: Any, family: str, field_length: int) -> Any:
    """Значение БД к типу поля DBF (зеркало _mysql_to_dbf_value моста)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(round(value, 4)))
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()[:DBF_TEXT_LIMIT]
    if isinstance(value, str):
        return value[: max(1, field_length)]
    if isinstance(value, int):
        return value
    return str(value)[:DBF_TEXT_LIMIT]


def _text_field_sizes(columns: list[Any], rows: list[list[Any]]) -> dict[str, int]:
    """Размеры C(n) текстовых полей: максимум по данным, не меньше
    объявленного max_length; двоичные данные идут hex-строкой фиксированного
    размера."""
    from app.services.values import family_of

    positions = {column.name: idx for idx, column in enumerate(columns)}
    sizes: dict[str, int] = {}
    for column in columns:
        family = family_of(column.data_type)
        if family == "binary":
            sizes[column.name] = DBF_TEXT_LIMIT
            continue
        if family != "text":
            continue
        data_len = 0
        idx = positions[column.name]
        for row in rows:
            value = row[idx] if idx < len(row) else None
            if isinstance(value, str):
                data_len = max(data_len, len(value))
        declared = column.max_length or 0
        sizes[column.name] = min(DBF_TEXT_LIMIT, max(10, declared, data_len + 2))
    return sizes


def write_dbf_file(
    path: Path,
    columns: list[Any],
    rows: list[list[Any]],
) -> int:
    """Пишет одну таблицу в файл .dbf/.mdt (dBase, cp1251 - как драйверы).

    columns - ColumnInfo экспортируемых колонок, rows - значения в том же
    порядке. Возвращает число записанных строк.
    """
    import dbf as dbf_lib

    from app.services.values import family_of

    families = {column.name: family_of(column.data_type) for column in columns}
    text_sizes = _text_field_sizes(columns, rows)

    field_names: dict[str, str] = {}
    defs = dbf_field_defs(columns, field_names=field_names, text_sizes=text_sizes)
    table = dbf_lib.Table(str(path), "; ".join(defs), codepage="cp1251")
    table.open(mode=dbf_lib.READ_WRITE)
    try:
        for row in rows:
            record: dict[str, Any] = {}
            for column, value in zip(columns, row, strict=False):
                family = families[column.name]
                size = DBF_TEXT_LIMIT if family == "binary" else text_sizes.get(column.name, 50)
                record[field_names[column.name]] = _dbf_value(value, family, size)
            table.append(record)
    finally:
        table.close()
    return len(rows)


def export_table_to_dbf_bytes(
    columns: list[Any],
    rows: list[list[Any]],
    *,
    suffix: str = ".dbf",
) -> bytes:
    """Собирает .dbf/.mdt во временном каталоге и возвращает содержимое."""
    work_dir = Path(tempfile.mkdtemp(prefix="native_export_"))
    path = work_dir / f"table{suffix}"
    try:
        write_dbf_file(path, columns, rows)
        return path.read_bytes()
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# ------------------------------------------------------------ SQLite (ТЧХ2200)


def _sqlite_column_type(data_type: str) -> str:
    """Тип колонки SQLite INTEGER/REAL/TEXT/BLOB по семейству типа БД."""
    from app.services.values import family_of

    family = family_of(data_type)
    if family == "integer":
        return "INTEGER"
    if family in ("float", "decimal"):
        return "REAL"
    if family == "bool":
        return "INTEGER"
    if family == "binary":
        return "BLOB"
    return "TEXT"


def _sqlite_value(value: Any) -> Any:
    """Значение БД к типу, который принимает sqlite3."""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return sqlite3.Binary(bytes(value))
    if isinstance(value, (datetime, date, dt_time)):
        return str(value)
    return value


def export_tables_to_sqlite_bytes(tables: list[dict[str, Any]]) -> bytes:
    """Собирает единый файл SQLite .db из таблиц файла установки (6.4).

    tables - [{"name": str, "columns": list[ColumnInfo], "rows": [values]}]
    в структуре файла установки ТЧХ2200 (Item / ItemRun / Measurement /
    Batch). Колонка с primary_key=True становится ключевой: единственная
    - инлайн PRIMARY KEY (для INTEGER это rowid-алиас), несколько - ключ
    выносится в табличное ограничение PRIMARY KEY ("a", "b"), потому что
    SQLite не допускает больше одного PRIMARY KEY на уровне колонок
    (фикс ошибки «table "..." has more than one primary key», Этап 27).
    """
    if not tables:
        raise AppError(
            code="native_export_no_columns",
            message="Для экспорта в SQLite не передано ни одной таблицы",
            http_status=400,
        )
    work_dir = Path(tempfile.mkdtemp(prefix="native_export_sqlite_"))
    path = work_dir / "export.db"
    conn = sqlite3.connect(str(path))
    try:
        for table in tables:
            name = str(table["name"])
            if not table["columns"]:
                continue
            pk_names = [
                str(column.name)
                for column in table["columns"]
                if getattr(column, "primary_key", False)
            ]
            col_defs: list[str] = []
            for column in table["columns"]:
                col_type = _sqlite_column_type(column.data_type)
                if len(pk_names) == 1 and str(column.name) == pk_names[0]:
                    col_defs.append(f'"{column.name}" {col_type} PRIMARY KEY')
                else:
                    col_defs.append(f'"{column.name}" {col_type}')
            if len(pk_names) > 1:
                col_defs.append(
                    "PRIMARY KEY ("
                    + ", ".join(f'"{pk_name}"' for pk_name in pk_names)
                    + ")"
                )
            conn.execute(f'CREATE TABLE "{name}" ({", ".join(col_defs)})')
            names = [column.name for column in table["columns"]]
            placeholders = ", ".join("?" for _ in names)
            insert_sql = (
                f'INSERT INTO "{name}" ({", ".join(chr(34) + n + chr(34) for n in names)}) '
                f"VALUES ({placeholders})"
            )
            for row in table["rows"]:
                conn.execute(
                    insert_sql,
                    [
                        _sqlite_value(row[idx] if idx < len(row) else None)
                        for idx in range(len(names))
                    ],
                )
        conn.commit()
    finally:
        conn.close()
    try:
        return path.read_bytes()
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# ------------------------------------------------------- MDB (Jackcess, Java)

# Каталог инструмента: backend/tools/mdb-writer при запуске из репозитория,
# tools/mdb-writer рядом с exe в сборке PyInstaller (FROZEN, как BASE_DIR
# в core/config.py)
if getattr(sys, "frozen", False):
    MDB_WRITER_DIR = Path(sys.executable).resolve().parent / "tools" / "mdb-writer"
else:
    MDB_WRITER_DIR = Path(__file__).resolve().parents[2] / "tools" / "mdb-writer"
MDB_WRITER_LIB_DIR = MDB_WRITER_DIR / "lib"

# jar-файлы Jackcess и зависимостей (Apache License 2.0, лежат в lib/)
MDB_WRITER_JARS = (
    "jackcess-4.0.5.jar",
    "commons-lang3-3.14.0.jar",
    "commons-logging-1.3.1.jar",
)

MDB_CLASSFILE = MDB_WRITER_DIR / "MdbWriter.class"


def find_java(java_path: str | None = None) -> str | None:
    """Путь к java (переопределение из настроек или поиск в PATH)."""
    if java_path:
        return java_path if Path(java_path).exists() else None
    return shutil.which("java")


def mdb_writer_state(java_path: str | None = None) -> dict[str, Any]:
    """Готовность инструмента MDB: java, jar-файлы и класс писателя."""
    missing: list[str] = []
    java = find_java(java_path)
    if java is None:
        missing.append("java (JRE 11+ не найден в PATH)")
    if not MDB_CLASSFILE.exists():
        missing.append(str(MDB_CLASSFILE))
    for jar in MDB_WRITER_JARS:
        if not (MDB_WRITER_LIB_DIR / jar).exists():
            missing.append(str(MDB_WRITER_LIB_DIR / jar))
    return {"available": not missing, "java": java, "missing": missing}


def create_mdb_file(spec: dict[str, Any]) -> dict[str, Any]:
    """Собирает .mdb через MdbWriter (Jackcess) и возвращает его ответ.

    spec - словарь {output, version, tables: [{name, columns, rows}]}.
    Ответ: {"ok": true, "rows": N, "tables": M, "written": [...]}.
    """
    state = mdb_writer_state()
    if not state["available"]:
        raise AppError(
            code="mdb_writer_unavailable",
            message=(
                "Экспорт в .mdb недоступен: не хватает "
                + ", ".join(state["missing"])
                + ". Установите JRE (apt install default-jre-headless) "
                "и убедитесь, что tools/mdb-writer на месте"
            ),
            http_status=503,
        )
    spec_file = tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", prefix="mdb_spec_", delete=False, encoding="utf-8"
    )
    try:
        json.dump(spec, spec_file, ensure_ascii=False)
        spec_file.flush()
        spec_file.close()
        classpath = os.pathsep.join([str(MDB_WRITER_DIR), str(MDB_WRITER_LIB_DIR / "*")])
        completed = subprocess.run(
            [state["java"], "-cp", classpath, "MdbWriter", spec_file.name],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=900,
        )
    except subprocess.TimeoutExpired as exc:
        raise AppError(
            code="mdb_writer_timeout",
            message="Превышено время сборки файла .mdb (15 минут)",
            http_status=504,
        ) from exc
    except OSError as exc:
        raise AppError(
            code="mdb_writer_failed",
            message=f"Не удалось запустить java: {exc}",
            http_status=500,
        ) from exc
    finally:
        try:
            os.unlink(spec_file.name)
        except OSError:
            pass

    stdout = (completed.stdout or "").strip()
    try:
        result = json.loads(stdout) if stdout else {}
    except ValueError:
        result = {}
    if completed.returncode != 0 or not result.get("ok"):
        message = result.get("error") or (completed.stderr or stdout or "нет вывода").strip()
        raise AppError(
            code="mdb_writer_failed",
            message=f"MdbWriter не смог собрать файл .mdb: {message}",
            http_status=500,
        )
    return result


# ------------------------------------------------------- Спецификация MDB


def _mdb_column_type(column: Any) -> tuple[str, int]:
    """(тип Jackcess, длина TEXT) по семейству типа колонки БД.

    LONG - 4-байтовое целое (Integer/INT MySQL), BIGINT - 8 байт,
    SHORT - 2 байта (tinyint/smallint), DOUBLE - вещественное,
    BOOLEAN, DATE (короткая дата Jet), TEXT/MEMO - по длине, OLE - байты.
    """
    from app.services.values import family_of

    data_type = (column.data_type or "").lower()
    family = family_of(column.data_type)
    if family == "integer":
        if "bigint" in data_type:
            return ("BIGINT", 0)
        if "tinyint" in data_type or "smallint" in data_type or "int2" in data_type:
            return ("SHORT", 0)
        return ("LONG", 0)
    if family in ("float", "decimal"):
        return ("DOUBLE", 0)
    if family == "bool":
        return ("BOOLEAN", 0)
    if family in ("date", "datetime", "time"):
        return ("DATE", 0)
    if family == "binary":
        return ("OLE", 0)
    return ("TEXT", 0)


def _json_safe_value(value: Any, mdb_type: str) -> Any:
    """Значение БД к типу JSON для MdbWriter (даты ISO, OLE base64)."""
    if value is None:
        return None
    if mdb_type == "OLE":
        if isinstance(value, (bytes, bytearray, memoryview)):
            return base64.b64encode(bytes(value)).decode("ascii")
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, dt_time):
        # Access хранит только дату-время; чистое время - на дате-эпохе
        return f"1899-12-30 {value.strftime('%H:%M:%S')}"
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return value


def build_mdb_table_spec(
    table_name: str,
    columns: list[Any],
    rows: list[list[Any]],
) -> dict[str, Any]:
    """Спецификация таблицы для MdbWriter: типы по колонкам, длина TEXT по данным."""
    column_types: dict[str, tuple[str, int]] = {
        column.name: _mdb_column_type(column) for column in columns
    }

    # длина TEXT: максимум по данным (сверху 255, длиннее - MEMO)
    positions = {column.name: idx for idx, column in enumerate(columns)}
    for column in columns:
        mdb_type, _ = column_types[column.name]
        if mdb_type != "TEXT":
            continue
        data_len = 0
        idx = positions[column.name]
        for row in rows:
            value = row[idx] if idx < len(row) else None
            if isinstance(value, str):
                data_len = max(data_len, len(value))
        declared = column.max_length or 0
        length = max(10, declared, data_len + 2)
        if length > 255:
            column_types[column.name] = ("MEMO", 0)
        else:
            column_types[column.name] = ("TEXT", length)

    return {
        "name": table_name,
        "columns": [
            {
                "name": column.name,
                "type": column_types[column.name][0],
                "length": column_types[column.name][1],
            }
            for column in columns
        ],
        "rows": [
            [
                _json_safe_value(value, column_types[column.name][0])
                for column, value in zip(columns, row, strict=False)
            ]
            for row in rows
        ],
    }
