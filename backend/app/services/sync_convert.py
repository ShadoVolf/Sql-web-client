"""Преобразование данных и маппинг типов между СУБД (P6.8, P6.3, P6.7).

Здесь собраны три независимых от конкретных СУБД механизма:
- convert_value: приведение значения к семейству типов колонки приемника
  (NULL, даты и время, логические значения, числа, кодировки, BLOB);
- map_type_for_create: тип колонки для ALTER TABLE приемника по типу источника;
- row_checksum: контрольная сумма строки для отслеживания изменений (P6.7).

Кодировки: адаптер DBF декодирует cp866/cp1251 в Python-строки при чтении,
поэтому между источниками значения ходят как str; bytes появляются только
для BLOB-колонок и конвертируются в hex-текст при записи в текст.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from app.db.adapters.base import ColumnInfo
from app.services.values import family_of

_PRECISION_RE = re.compile(r"\(\s*(\d+)\s*(?:,\s*(\d+))?\s*\)")


def column_families(columns: list[ColumnInfo]) -> dict[str, str]:
    """Карта имя колонки (в нижнем регистре) -> семейство типов."""
    return {column.name.casefold(): family_of(column.data_type) for column in columns}


def _parse_temporal(value: str) -> date | datetime | time | None:
    """Разбирает текстовое значение ISO 8601 в объект даты или времени."""
    text = value.strip()
    if not text:
        return None
    # date раньше datetime: строка без времени дает date, а не полночь
    for parser in (date.fromisoformat, datetime.fromisoformat, time.fromisoformat):
        try:
            return parser(text)
        except ValueError:
            continue
    return None


def _to_bool(value: Any, column_name: str) -> bool:
    if isinstance(value, bool):
        return value
    # MySQL BIT возвращается драйверами как bytes: b'\x00' = ложь, b'\x01' = истина
    if isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
        if len(data) == 1:
            return data != b"\x00"
        return int.from_bytes(data, "big") != 0
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, float) and value in (0.0, 1.0):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in {"1", "true", "yes", "y", "да", "t", "on"}:
            return True
        if text in {"0", "false", "no", "n", "нет", "f", "off"}:
            return False
    raise ValueError(f"Не удалось привести значение колонки {column_name!r} к логическому")


def _parse_number(value: str, dst_family: str) -> Any:
    text = value.strip()
    if not text:
        return None
    try:
        if dst_family == "integer":
            return int(text)
        if dst_family == "float":
            return float(text)
        if dst_family == "decimal":
            return Decimal(text)
        return float(text)
    except (ValueError, ArithmeticError):
        return value  # оставляем как есть: СУБД приемника решит, принимать или нет


def convert_value(value: Any, dst_column: ColumnInfo, dst_kind: str = "sqlite") -> Any:
    """Приводит значение источника к семейству типов колонки приемника.

    None передается без изменений (NULL остается NULL). Значения, которые
    драйвер приемника принимает напрямую (datetime, date, bytes), проходят
    без копирования. Decimal конвертируется для SQLite и числовых приемников.
    Ошибка приведения бросается ValueError.
    """
    if value is None:
        return None

    column_name = dst_column.name
    family = family_of(dst_column.data_type)

    if family == "bool":
        return _to_bool(value, column_name)

    if isinstance(value, bool):
        # логическое значение источника в не-логический приемник
        if family == "integer":
            return int(value)
        if family in ("float", "decimal"):
            return float(value)
        if family == "text":
            return "1" if value else "0"
        if family == "binary":
            return b"\x01" if value else b"\x00"
        return value

    if isinstance(value, Decimal):
        if family == "integer":
            return int(value)
        if family == "text":
            return format(value.normalize(), "f")
        if dst_kind == "sqlite":
            return float(value)  # sqlite3 не принимает Decimal
        if family == "decimal":
            return value
        return float(value)

    if isinstance(value, (datetime, date, time)):
        if family == "text":
            return value.isoformat()
        return value  # драйверы PyMySQL, pyodbc, sqlite3, ibm_db принимают объекты даты

    if isinstance(value, (bytes, memoryview)):
        data = bytes(value)
        if family == "binary":
            return data
        if family == "text":
            # Двоичные данные в текстовую колонку: корректный UTF-8 остается
            # текстом; байты вне UTF-8 уходят hex-строкой - без потерь и без
            # символов-заменителей U+FFFD, которые MySQL отклоняет ошибкой
            # 1366 Incorrect string value в колонках с чужой кодировкой
            # (rowversion MSSQL вида 0x00000000036922C3 и т.п.)
            try:
                return data.decode("utf-8")
            except UnicodeDecodeError:
                return data.hex()
        return data.hex()

    if isinstance(value, str):
        if family in ("date", "time", "datetime"):
            parsed = _parse_temporal(value)
            if parsed is None and value.strip() == "":
                return None
            return parsed if parsed is not None else value
        if family in ("integer", "float", "decimal"):
            return _parse_number(value, family)
        if family == "binary":
            return value.encode("utf-8")
        return value

    if isinstance(value, int):
        if family == "text":
            return str(value)
        return value

    if isinstance(value, float):
        if family == "text":
            return repr(value)
        if family == "decimal":
            return Decimal(repr(value)) if dst_kind != "sqlite" else value
        return value

    if family == "text":
        return str(value)
    return value


def _canonical_checksum_part(value: Any) -> str:
    """Каноническое представление значения для контрольной суммы.

    Представление не зависит от того, как значение хранит конкретная СУБД:
    True и 1 дают одну и ту же строку, 1.0 и Decimal('1') совпадают с 1,
    текстовые даты в форматах ISO с T и с пробелом эквивалентны объектам дат.
    """
    if value is None:
        return "\x00null"
    if isinstance(value, bool):
        return f"n:{int(value)}"
    if isinstance(value, int):
        return f"n:{value}"
    if isinstance(value, (float, Decimal)):
        try:
            if value == int(value):
                return f"n:{int(value)}"
        except (ValueError, OverflowError, ArithmeticError):
            pass  # inf и nan переходят в текстовое представление
        if isinstance(value, float):
            return f"n:{repr(value)}"
        return f"n:{format(value.normalize(), 'f')}"
    if isinstance(value, (datetime, date, time)):
        return f"d:{value.isoformat()}"
    if isinstance(value, (bytes, memoryview)):
        return f"x:{bytes(value).hex()}"
    if isinstance(value, str):
        parsed = _parse_temporal(value)
        if parsed is not None:
            return f"d:{parsed.isoformat()}"
        return f"s:{value}"
    return f"s:{value}"


def row_checksum(values: list[Any]) -> str:
    """Стабильная контрольная сумма строки: md5 по каноническим значениям (P6.7)."""
    payload = "\x1f".join(_canonical_checksum_part(value) for value in values)
    return hashlib.md5(payload.encode("utf-8", errors="replace")).hexdigest()  # noqa: S324


def mod_value_changed(source_value: Any, target_value: Any) -> bool:
    """Сравнение значений колонки модификации: источник новее приемника?

    Для дат и времени - прямое сравнение, для чисел - больше, для строк -
    неравенство (с попыткой разобрать ISO-дату). NULL в приемнике считается
    изменением.
    """
    if source_value is None and target_value is None:
        return False
    if target_value is None:
        return True
    if isinstance(source_value, bool) or isinstance(target_value, bool):
        return source_value != target_value
    if isinstance(source_value, datetime) or isinstance(target_value, datetime):
        src = (
            source_value
            if isinstance(source_value, datetime)
            else _parse_temporal(str(source_value))
        )
        dst = (
            target_value
            if isinstance(target_value, datetime)
            else _parse_temporal(str(target_value))
        )
        if isinstance(src, datetime) and isinstance(dst, datetime):
            return src > dst
        return source_value != target_value
    if isinstance(source_value, (int, float, Decimal)) and isinstance(
        target_value, (int, float, Decimal)
    ):
        return source_value > target_value
    return source_value != target_value


def _split_precision(data_type: str) -> tuple[int | None, int | None]:
    match = _PRECISION_RE.search(data_type or "")
    if not match:
        return None, None
    precision = int(match.group(1))
    scale = int(match.group(2)) if match.group(2) is not None else 0
    return precision, scale


def map_type_for_create(src_column: ColumnInfo, dst_kind: str) -> str:
    """Тип колонки для ALTER TABLE приемника по типу источника (P6.3).

    dst_kind - идентификатор СУБД приемника (sqlite, mysql, mssql, db2);
    для файловых приемников (dbf) маппинг не определен - там автосоздание
    колонок не поддерживается форматом файла.
    """
    family = family_of(src_column.data_type)
    precision, scale = _split_precision(src_column.data_type)
    max_length = src_column.max_length or 0

    if family == "integer":
        return {
            "sqlite": "INTEGER",
            "mysql": "BIGINT",
            "mssql": "BIGINT",
            "db2": "BIGINT",
        }.get(dst_kind, "BIGINT")
    if family == "float":
        return {
            "sqlite": "REAL",
            "mysql": "DOUBLE",
            "mssql": "FLOAT",
            "db2": "DOUBLE",
        }.get(dst_kind, "DOUBLE")
    if family == "decimal":
        if precision is not None:
            return f"DECIMAL({precision},{max(scale, 0)})"
        return {
            "sqlite": "NUMERIC",
            "mysql": "DECIMAL(20,6)",
            "mssql": "DECIMAL(20,6)",
            "db2": "DECIMAL(20,6)",
        }.get(dst_kind, "DECIMAL(20,6)")
    if family == "bool":
        return {
            "sqlite": "INTEGER",
            "mysql": "TINYINT(1)",
            "mssql": "BIT",
            "db2": "SMALLINT",
        }.get(dst_kind, "SMALLINT")
    if family == "date":
        return {
            "sqlite": "TEXT",
            "mysql": "DATE",
            "mssql": "DATE",
            "db2": "DATE",
        }.get(dst_kind, "DATE")
    if family == "time":
        return {
            "sqlite": "TEXT",
            "mysql": "TIME",
            "mssql": "TIME",
            "db2": "TIME",
        }.get(dst_kind, "TIME")
    if family == "datetime":
        return {
            "sqlite": "TEXT",
            "mysql": "DATETIME",
            "mssql": "DATETIME2",
            "db2": "TIMESTAMP",
        }.get(dst_kind, "TIMESTAMP")
    if family == "binary":
        # Известная длина (rowversion = 8 байт, varbinary(n), MySQL
        # CHARACTER_MAXIMUM_LENGTH) дает точный VARBINARY(n) вместо BLOB;
        # SQLite хранит BLOB без длин, Db2 - BLOB
        binary_length = max_length or 0
        if 0 < binary_length <= 8000:
            return {
                "sqlite": "BLOB",
                "mysql": f"VARBINARY({binary_length})",
                "mssql": f"VARBINARY({binary_length})",
            }.get(dst_kind, "BLOB")
        return {
            "sqlite": "BLOB",
            "mysql": "BLOB",
            "mssql": "VARBINARY(MAX)",
            "db2": "BLOB",
        }.get(dst_kind, "BLOB")
    # text
    length = max_length or 0
    if length and 0 < length <= 4000:
        return {
            "sqlite": f"TEXT({length})",
            "mysql": f"VARCHAR({length})",
            "mssql": f"NVARCHAR({length})",
            "db2": f"VARCHAR({length})",
        }.get(dst_kind, f"VARCHAR({length})")
    return {
        "sqlite": "TEXT",
        "mysql": "TEXT",
        "mssql": "NVARCHAR(MAX)",
        "db2": "CLOB",
    }.get(dst_kind, "TEXT")


# Форматы, не поддерживающие CREATE TABLE: структурная синхронизация и
# создание отсутствующих таблиц приемника для них невозможны (P6.15, Этап 24)
NO_DDL_KINDS: frozenset[str] = frozenset({"dbf"})


def build_create_table_sql(
    kind: str,
    qualified: str,
    columns: list[ColumnInfo],
    primary_key: list[str],
) -> str:
    """CREATE TABLE приемника по метаданным источника (P6.15, Этап 24).

    Типы колонок отображаются через map_type_for_create, первичный ключ
    переносится табличным ограничением PRIMARY KEY. Живет в sync_convert, а не
    в sync_database/sync_engine, чтобы и движок синхронизации (создание
    отсутствующей таблицы приемника, Этап 24), и синхронизация баз целиком
    (P6.15), и межбазовая синхронизация (cross_sync) пользовались одной
    реализацией без циклических импортов.
    """
    from app.core.errors import AppError
    from app.services.sql_dialect import quote_ident

    if kind in NO_DDL_KINDS:
        raise AppError(
            code="sync_structure_unsupported",
            message=f"Формат {kind} не поддерживает создание таблиц: "
            "структурная синхронизация невозможна",
            http_status=400,
        )
    pk_folds = {name.casefold() for name in primary_key}
    lines: list[str] = []
    for column in columns:
        ddl_type = map_type_for_create(column, kind)
        forced_not_null = column.name.casefold() in pk_folds or not column.nullable
        null_sql = "NOT NULL" if forced_not_null else "NULL"
        lines.append(f"    {quote_ident(kind, column.name)} {ddl_type} {null_sql}")
    if primary_key:
        pk_sql = ", ".join(quote_ident(kind, name) for name in primary_key)
        lines.append(f"    PRIMARY KEY ({pk_sql})")
    return f"CREATE TABLE {qualified} (\n" + ",\n".join(lines) + "\n)"
