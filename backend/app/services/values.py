"""Проверка значений по типам колонок и понятный текст ошибок ограничений (P2.3)."""

from __future__ import annotations

import re
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import ColumnInfo, QueryExecutionError

_INT_TYPES = {
    "int",
    "integer",
    "bigint",
    "smallint",
    "tinyint",
    "mediumint",
    "serial",
    "bigserial",
    "int2",
    "int4",
    "int8",
}
_DECIMAL_TYPES = {"decimal", "numeric", "number", "money", "dec", "smallmoney"}
_FLOAT_TYPES = {"real", "float", "double", "double precision", "decfloat"}
_BOOL_TYPES = {"bool", "boolean", "bit", "logical"}
_DATE_TYPES = {"date"}
_TIME_TYPES = {"time"}
_DATETIME_TYPES = {
    "datetime",
    "datetime2",
    "smalldatetime",
    "timestamp",
    "datetimeoffset",
    "timestamptz",
}
# Семейство binary. Точные имена из СУБД проекта: SQLite/DB2/MSSQL "blob",
# MySQL - blob, tinyblob, mediumblob, longblob (COLUMN_TYPE приходит как есть,
# MySQL longblob не содержит слово "blob" отдельным токеном - поэтому все
# четыре имени явно в наборе; без них LONGBLOB определялся как text,
# содержимое читалось страницей строк и кнопки «Открыть» не было);
# MSSQL varbinary/binary/image (+ timestamp, ремапнут в rowversion);
# PostgreSQL bytea, Oracle raw/long raw - задел на будущее.
_BINARY_TYPES = {
    "blob",
    "tinyblob",
    "mediumblob",
    "longblob",
    "binary",
    "varbinary",
    "image",
    "bytea",
    "raw",
    "rowversion",
}

_LEN_RE = re.compile(r"\((\d+)")


def _base_type(data_type: str) -> str:
    text = (data_type or "text").strip().lower()
    text = text.replace("unsigned", " ").replace("identity", " ")
    match = re.match(r"([a-z][a-z0-9 ]*)", text)
    name = match.group(1).strip() if match else "text"
    if name.startswith("double"):
        return "double precision" if "precision" in name else "double"
    return name.split()[0] if name not in _FLOAT_TYPES else name


def _family(data_type: str) -> str:
    name = _base_type(data_type)
    if name in _INT_TYPES:
        return "integer"
    if name in _DECIMAL_TYPES:
        return "decimal"
    if name in _FLOAT_TYPES or name.startswith("float") or name.startswith("double"):
        return "float"
    if name in _BOOL_TYPES:
        return "bool"
    if name in _DATE_TYPES:
        return "date"
    if name in _TIME_TYPES:
        return "time"
    if name in _DATETIME_TYPES:
        return "datetime"
    raw = (data_type or "").lower()
    if name in _BINARY_TYPES or "blob" in raw:
        # "blob" в исходном имени типа - защитная сеть для произвольных
        # объявленных типов SQLite ("long blob", "mediumblob"...) и будущих
        # СУБД: текстовых типов со словом "blob" не существует.
        return "binary"
    return "text"


def family_of(data_type: str) -> str:
    """Семейство типов колонки (integer, decimal, float, bool, date, time, datetime, binary, text)."""
    return _family(data_type)


def _char_limit(column: ColumnInfo) -> int | None:
    if column.max_length and column.max_length > 0:
        return column.max_length
    match = _LEN_RE.search(column.data_type or "")
    if match and _family(column.data_type) == "text":
        return int(match.group(1))
    return None


def _blank_to_none(value: Any, family: str) -> Any:
    if family != "text" and isinstance(value, str) and value.strip() == "":
        return None
    return value


def _reject(column: ColumnInfo, expected: str) -> AppError:
    return AppError(
        code="value_validation",
        message=f"Некорректное значение колонки '{column.name}': ожидается {expected}",
        http_status=400,
    )


def _parse_int(column: ColumnInfo, value: Any) -> int:
    if isinstance(value, bool) or isinstance(value, float) and not value.is_integer():
        raise _reject(column, "целое число")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"[+-]?\d+", text):
            return int(text)
    raise _reject(column, "целое число")


def _parse_bool(column: ColumnInfo, value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int) and value in {0, 1}:
        return value
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in {"1", "true", "yes", "y", "да"}:
            return 1
        if text in {"0", "false", "no", "n", "нет"}:
            return 0
    raise _reject(column, "логическое значение (да/нет)")


def _parse_decimal(column: ColumnInfo, value: Any) -> str:
    if isinstance(value, bool):
        raise _reject(column, "число")
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise _reject(column, "число") from exc
    if not parsed.is_finite():
        raise _reject(column, "число")
    return format(parsed, "f")


def _parse_float(column: ColumnInfo, value: Any) -> float:
    if isinstance(value, bool):
        raise _reject(column, "число")
    try:
        parsed = float(str(value).strip())
    except ValueError as exc:
        raise _reject(column, "число") from exc
    if parsed != parsed or parsed in {float("inf"), float("-inf")}:
        raise _reject(column, "число")
    return parsed


def _parse_date(column: ColumnInfo, value: Any) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        text = value.strip()
        head = text.replace("T", " ").split(" ", 1)[0]
        try:
            return date.fromisoformat(head).isoformat()
        except ValueError as exc:
            raise _reject(column, "дату в формате ГГГГ-ММ-ДД") from exc
    raise _reject(column, "дату в формате ГГГГ-ММ-ДД")


def _parse_time(column: ColumnInfo, value: Any) -> str:
    if isinstance(value, datetime):
        return value.time().isoformat(timespec="seconds")
    if isinstance(value, time):
        return value.isoformat(timespec="seconds")
    if isinstance(value, str):
        text = value.strip()
        try:
            return time.fromisoformat(text).isoformat(timespec="seconds")
        except ValueError as exc:
            raise _reject(column, "время в формате ЧЧ:ММ:СС") from exc
    raise _reject(column, "время в формате ЧЧ:ММ:СС")


def _parse_datetime(column: ColumnInfo, value: Any) -> str:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date) and not isinstance(value, datetime):
        return datetime.combine(value, time.min).isoformat(sep=" ", timespec="seconds")
    if isinstance(value, str):
        text = value.strip().replace("T", " ").replace("Z", "")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise _reject(column, "дату и время в формате ГГГГ-ММ-ДД ЧЧ:ММ:СС") from exc
        return parsed.replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")
    raise _reject(column, "дату и время в формате ГГГГ-ММ-ДД ЧЧ:ММ:СС")


def coerce_value(
    column: ColumnInfo,
    value: Any,
    *,
    for_insert: bool = False,
    allow_null: bool = False,
) -> Any:
    """Приводит значение к типу колонки или поднимает value_validation."""
    family = _family(column.data_type)
    value = _blank_to_none(value, family)
    if value is None:
        if allow_null or column.nullable or (for_insert and column.primary_key):
            return None
        raise AppError(
            code="value_validation",
            message=f"Колонка '{column.name}' не допускает пустое значение",
            http_status=400,
        )
    if family == "integer":
        return _parse_int(column, value)
    if family == "bool":
        return _parse_bool(column, value)
    if family == "decimal":
        return _parse_decimal(column, value)
    if family == "float":
        return _parse_float(column, value)
    if family == "date":
        return _parse_date(column, value)
    if family == "time":
        return _parse_time(column, value)
    if family == "datetime":
        return _parse_datetime(column, value)
    if family == "binary":
        if isinstance(value, bytes | bytearray):
            return bytes(value)
        if isinstance(value, str):
            return value
        raise _reject(column, "строку или двоичные данные")
    if not isinstance(value, str):
        if isinstance(value, int | float | Decimal) and not isinstance(value, bool):
            value = str(value)
        else:
            raise _reject(column, "текст")
    limit = _char_limit(column)
    if limit is not None and len(value) > limit:
        raise AppError(
            code="value_validation",
            message=f"Значение колонки '{column.name}' длиннее допустимых {limit} символов",
            http_status=400,
        )
    return value


def _target(raw: str) -> str:
    match = re.search(
        r"(?:constraint failed: |key '|constraint '|column '|column )([A-Za-z0-9_.\"`\[\]]+)",
        raw,
        flags=re.IGNORECASE,
    )
    if not match:
        return ""
    token = match.group(1).strip(" .\"'`[]")
    if "." in token:
        token = token.split(".")[-1]
    return token


def humanize_query_error(exc: QueryExecutionError) -> AppError:
    """Переводит типичные ошибки ограничений СУБД на понятный русский текст."""
    raw = str(exc)
    low = raw.lower()
    target = _target(raw)
    suffix = f" ({target})" if target else ""

    unique = any(
        token in low
        for token in (
            "unique",
            "duplicate",
            "sql0803",
            " 2627",
            " 2601",
            "(2627)",
            "(2601)",
        )
    )
    if unique:
        return AppError(
            code="constraint_violation",
            message=f"Нарушено ограничение уникальности: такая запись уже есть{suffix}",
            http_status=409,
        )
    if any(token in low for token in ("foreign key", "sql0530", "references constraint")):
        return AppError(
            code="constraint_violation",
            message="Нарушено ограничение внешнего ключа: связанная запись не найдена "
            "или на эту строку есть ссылки" + suffix,
            http_status=409,
        )
    if (
        "not null" in low
        or "cannot be null" in low
        or "may not be null" in low
        or "null value" in low
    ):
        column = f" '{target}'" if target else ""
        return AppError(
            code="constraint_violation",
            message=f"Колонка{column} не допускает пустое значение",
            http_status=400,
        )
    if "check constraint" in low or "check" in low and "constraint" in low:
        return AppError(
            code="constraint_violation",
            message=f"Нарушено проверочное ограничение (CHECK){suffix}",
            http_status=400,
        )
    return exc
