"""Тесты преобразования значений, маппинга типов и контрольных сумм (P6.8, P6.3, P6.7)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from app.db.adapters.base import ColumnInfo
from app.services.sql_dialect import qualify_table
from app.services.sync_convert import (
    convert_value,
    map_type_for_create,
    mod_value_changed,
    row_checksum,
)
from app.services.sync_engine import build_add_column_sql, build_modify_column_sql
from app.services.values import family_of


def _col(data_type: str, name: str = "c") -> ColumnInfo:
    return ColumnInfo(name=name, data_type=data_type)


# ---------- convert_value (P6.8) ----------


def test_convert_none_is_null() -> None:
    assert convert_value(None, _col("INTEGER"), "sqlite") is None


def test_convert_bool_to_bool_and_int() -> None:
    assert convert_value(True, _col("BOOLEAN"), "mysql") is True
    assert convert_value(1, _col("BOOLEAN"), "mysql") is True
    assert convert_value("да", _col("BOOLEAN"), "sqlite") is True
    assert convert_value("no", _col("BOOLEAN"), "sqlite") is False
    assert convert_value(True, _col("INTEGER"), "sqlite") == 1


def test_convert_mysql_bit_bytes_to_bool() -> None:
    # PyMySQL возвращает BIT как bytes: b'\x01' / b'\x00'
    assert convert_value(b"\x01", _col("BIT(1)"), "mysql") is True
    assert convert_value(b"\x00", _col("BIT(1)"), "mysql") is False
    assert convert_value(memoryview(b"\x01"), _col("bit(1)"), "mysql") is True
    # BIT(8) хранит байт: ненулевое значение - истина
    assert convert_value(b"\xff", _col("BIT(8)"), "mysql") is True
    assert convert_value(b"\x00\x01", _col("BIT(16)"), "mysql") is True
    with pytest.raises(ValueError):
        convert_value("нечто", _col("BIT(1)"), "mysql")


def test_convert_bool_to_text_and_binary() -> None:
    assert convert_value(True, _col("TEXT"), "sqlite") == "1"
    assert convert_value(False, _col("TEXT"), "sqlite") == "0"
    assert convert_value(True, _col("BLOB"), "sqlite") == b"\x01"


def test_convert_decimal_sqlite_becomes_float() -> None:
    value = convert_value(Decimal("12.5"), _col("NUMERIC"), "sqlite")
    assert isinstance(value, float)
    assert value == 12.5


def test_convert_decimal_kept_for_server_dbms() -> None:
    assert convert_value(Decimal("12.5"), _col("DECIMAL(10,2)"), "mysql") == Decimal("12.5")


def test_convert_datetime_passthrough_and_text() -> None:
    moment = datetime(2025, 3, 1, 12, 30)
    assert convert_value(moment, _col("DATETIME"), "mysql") is moment
    assert convert_value(moment, _col("TEXT"), "sqlite") == "2025-03-01T12:30:00"


def test_convert_iso_string_to_datetime_column() -> None:
    assert convert_value("2025-03-01 12:30:00", _col("DATETIME"), "mysql") == datetime(
        2025, 3, 1, 12, 30
    )
    assert convert_value("2025-03-01", _col("DATE"), "mssql") == date(2025, 3, 1)
    assert convert_value("  ", _col("DATE"), "mssql") is None


def test_convert_bytes_blob_and_text() -> None:
    assert convert_value(b"\x01\x02", _col("BLOB"), "sqlite") == b"\x01\x02"
    assert convert_value(b"hi", _col("TEXT"), "sqlite") == "hi"
    assert convert_value(memoryview(b"\x01"), _col("TEXT"), "sqlite") == "\x01"


def test_convert_bytes_text_invalid_utf8_becomes_hex() -> None:
    # rowversion MSSQL: 0x00000000036922C3 - байты вне UTF-8.
    # Раньше декодирование с errors="replace" давало символы-заменители
    # U+FFFD (\xEF\xBF\xBD), которые MySQL отклонял ошибкой 1366
    # Incorrect string value; теперь некодируемые байты уходят hex-строкой
    raw = bytes.fromhex("00000000036922c3")
    converted = convert_value(raw, _col("VARCHAR(100)"), "mysql")
    assert converted == "00000000036922c3"
    # корректный UTF-8 остается текстом без изменений
    assert convert_value("текст".encode(), _col("VARCHAR(100)"), "mysql") == "текст"


def test_convert_rowversion_bytes_pass_to_varbinary() -> None:
    raw = bytes.fromhex("0000000002285a89")
    assert convert_value(raw, _col("VARBINARY(8)"), "mysql") == raw
    assert family_of("rowversion") == "binary"
    assert family_of("timestamp") == "datetime"  # MySQL TIMESTAMP остается датой


def test_convert_text_to_binary_and_numbers() -> None:
    assert convert_value("hi", _col("BLOB"), "sqlite") == b"hi"
    assert convert_value("42", _col("INTEGER"), "sqlite") == 42
    assert convert_value("2.5", _col("REAL"), "sqlite") == 2.5
    # нечисловой текст остается как есть: пусть решает приемник
    assert convert_value("abc", _col("INTEGER"), "sqlite") == "abc"


def test_convert_int_to_text() -> None:
    assert convert_value(7, _col("TEXT"), "sqlite") == "7"
    assert convert_value(2.5, _col("TEXT"), "sqlite") == "2.5"


def test_convert_invalid_bool_raises() -> None:
    with pytest.raises(ValueError):
        convert_value("maybe", _col("BOOLEAN"), "sqlite")


# ---------- row_checksum (P6.7) ----------


def test_checksum_stable_regardless_of_storage() -> None:
    assert row_checksum([1, "a", None]) == row_checksum([1, "a", None])


def test_checksum_aligns_bool_int_float_decimal() -> None:
    assert row_checksum([True]) == row_checksum([1])
    assert row_checksum([1]) == row_checksum([1.0])
    assert row_checksum([1.0]) == row_checksum([Decimal(1)])


def test_checksum_aligns_datetime_and_iso_text() -> None:
    assert row_checksum([datetime(2025, 1, 2, 3, 4, 5)]) == row_checksum(["2025-01-02 03:04:05"])


def test_checksum_detects_changes() -> None:
    assert row_checksum([1, "a"]) != row_checksum([1, "b"])
    assert row_checksum([1]) != row_checksum([None])


# ---------- mod_value_changed (P6.7) ----------


def test_mod_value_changed_datetime_and_numbers() -> None:
    assert mod_value_changed(datetime(2025, 2, 1), datetime(2025, 1, 1)) is True
    assert mod_value_changed(datetime(2025, 1, 1), datetime(2025, 1, 1)) is False
    assert mod_value_changed(None, None) is False
    assert mod_value_changed(5, 3) is True
    assert mod_value_changed("v2", "v1") is True
    assert mod_value_changed("same", "same") is False


def test_mod_value_changed_null_target_is_change() -> None:
    assert mod_value_changed(datetime(2025, 1, 1), None) is True


# ---------- map_type_for_create и ALTER (P6.3) ----------


@pytest.mark.parametrize(
    ("src_type", "dst_kind", "expected"),
    [
        ("BIGINT", "sqlite", "INTEGER"),
        ("INT", "mysql", "BIGINT"),
        ("SMALLINT", "mssql", "BIGINT"),
        ("INTEGER", "db2", "BIGINT"),
        ("BOOLEAN", "sqlite", "INTEGER"),
        ("BOOLEAN", "mssql", "BIT"),
        ("BOOL", "mysql", "TINYINT(1)"),
        ("DECIMAL(10,2)", "mysql", "DECIMAL(10,2)"),
        ("DOUBLE", "sqlite", "REAL"),
        ("DATETIME", "sqlite", "TEXT"),
        ("DATETIME", "db2", "TIMESTAMP"),
        ("BLOB", "mssql", "VARBINARY(MAX)"),
    ],
)
def test_map_type_for_create(src_type: str, dst_kind: str, expected: str) -> None:
    assert map_type_for_create(_col(src_type), dst_kind) == expected


def test_map_type_for_create_varchar_length() -> None:
    column = ColumnInfo(name="name", data_type="VARCHAR", max_length=80)
    assert map_type_for_create(column, "mysql") == "VARCHAR(80)"
    assert map_type_for_create(column, "sqlite") == "TEXT(80)"


def test_map_type_for_create_rowversion_and_varbinary_length() -> None:
    # Этап 26: MSSQL rowversion (8 байт) и varbinary(n) с известной длиной
    # дают точный VARBINARY(n) вместо BLOB
    rv = ColumnInfo(name="upsize_ts", data_type="rowversion", max_length=8)
    assert map_type_for_create(rv, "mysql") == "VARBINARY(8)"
    assert map_type_for_create(rv, "mssql") == "VARBINARY(8)"
    assert map_type_for_create(rv, "sqlite") == "BLOB"
    vb = ColumnInfo(name="data", data_type="varbinary", max_length=64)
    assert map_type_for_create(vb, "mysql") == "VARBINARY(64)"
    # без длины или длиннее 8000 - BLOB / VARBINARY(MAX)
    big = ColumnInfo(name="blob", data_type="varbinary", max_length=9000)
    assert map_type_for_create(big, "mysql") == "BLOB"
    assert map_type_for_create(big, "mssql") == "VARBINARY(MAX)"
    nolen = ColumnInfo(name="blob2", data_type="image")
    assert map_type_for_create(nolen, "mysql") == "BLOB"


def test_build_add_column_sql_dialects() -> None:
    assert (
        build_add_column_sql("mssql", "[dbo].[t]", "score", "BIGINT")
        == "ALTER TABLE [dbo].[t] ADD [score] BIGINT"
    )
    assert (
        build_add_column_sql("sqlite", '"main"."t"', "score", "INTEGER")
        == 'ALTER TABLE "main"."t" ADD COLUMN "score" INTEGER'
    )


def test_build_modify_column_sql_dialects() -> None:
    # Этап 26: смена типа колонки приемника под диалект СУБД
    assert (
        build_modify_column_sql(
            "mysql",
            qualify_table("mysql", "msk_rk", database="coordinator"),
            "upsize_ts",
            "VARBINARY(8)",
        )
        == "ALTER TABLE `coordinator`.`msk_rk` MODIFY COLUMN `upsize_ts` VARBINARY(8) NULL"
    )
    assert (
        build_modify_column_sql("mysql", "`t`", "c", "VARBINARY(8)", not_null=True)
        == "ALTER TABLE `t` MODIFY COLUMN `c` VARBINARY(8) NOT NULL"
    )
    assert (
        build_modify_column_sql("mssql", "[dbo].[t]", "c", "VARBINARY(8)", not_null=True)
        == "ALTER TABLE [dbo].[t] ALTER COLUMN [c] VARBINARY(8) NOT NULL"
    )
    assert (
        build_modify_column_sql("db2", '"DB"."T"', "C", "BLOB")
        == 'ALTER TABLE "DB"."T" ALTER COLUMN "C" SET DATA TYPE BLOB'
    )
    # SQLite не умеет менять тип - ALTER недоступен, смена не нужна
    assert build_modify_column_sql("sqlite", '"main"."t"', "c", "BLOB") is None
