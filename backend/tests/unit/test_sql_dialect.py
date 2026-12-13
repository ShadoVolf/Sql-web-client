"""Тесты построения диалект-специфичного SQL: экранирование, фильтры, страницы (P9.1).

Слой маппинга диалектов (P6.8) отвечает за безопасные имена и параметризацию
фильтров; здесь проверяются все ветки построения для MySQL, MSSQL, Db2,
SQLite и mdb (MS Access через ODBC).
"""

from __future__ import annotations

import pytest

from app.services.sql_dialect import (
    RawOrder,
    build_count_sql,
    build_filter_clause,
    build_limit,
    build_order_by,
    escape_like,
    like_escape_clause,
    numeric_order_expr,
    placeholder,
    qualify_table,
    quote_ident,
    text_expr,
)

# ---------- экранирование идентификаторов ----------


@pytest.mark.parametrize(
    ("kind", "raw", "expected"),
    [
        ("mysql", "ta`ble", "`ta``ble`"),
        ("mssql", "ta]ble", "[ta]]ble]"),
        ("mdb", "ta]ble", "[ta]]ble]"),
        ("sqlite", 'ta"ble', '"ta""ble"'),
        ("db2", 'ta"ble', '"ta""ble"'),
    ],
)
def test_quote_ident_escapes_delimiters_per_dialect(kind: str, raw: str, expected: str) -> None:
    assert quote_ident(kind, raw) == expected


def test_placeholder_mysql_uses_percent_s_others_use_question_mark() -> None:
    assert placeholder("mysql") == "%s"
    for kind in ("sqlite", "mssql", "db2", "mdb", "dbf"):
        assert placeholder(kind) == "?"


# ---------- LIKE ----------


def test_escape_like_masks_backslash_percent_underscore() -> None:
    # каждый спецсимвол экранируется ровно один раз (P9.6: прежняя цепочка
    # replace повторно экранировала вставленные бэкслеши)
    assert escape_like("100%_a") == r"100\%\_a"
    # входной бэкслеш сам экранируется, добавленные не удваиваются
    assert escape_like(r"100%\_a") == r"100\%\\\_a"
    assert escape_like("a\\b") == "a\\\\b"
    assert escape_like("%_%") == r"\%\_\%"


# ---------- квалификация имени таблицы ----------


def test_qualify_table_mysql_with_database() -> None:
    assert qualify_table("mysql", "parts", database="shop") == "`shop`.`parts`"
    assert qualify_table("mysql", "parts") == "`parts`"


def test_qualify_table_mssql_default_schema_dbo() -> None:
    assert qualify_table("mssql", "parts") == "[dbo].[parts]"
    assert qualify_table("mssql", "parts", database="erp") == "[erp].[dbo].[parts]"
    assert qualify_table("mssql", "parts", schema="sales") == "[sales].[parts]"


def test_qualify_table_sqlite_uses_schema_or_main() -> None:
    assert qualify_table("sqlite", "parts") == '"main"."parts"'
    assert qualify_table("sqlite", "parts", database="archive") == '"archive"."parts"'


def test_qualify_table_db2_with_schema() -> None:
    assert qualify_table("db2", "parts", schema="APP") == '"APP"."parts"'
    assert qualify_table("db2", "parts") == '"parts"'


def test_qualify_table_dbf_ignores_pseudo_database() -> None:
    # Этап 15: "dbf" из list_databases - псевдобаза дерева, в SQL зеркала
    # ее быть не должно, иначе «no such table: dbf.<имя>» (010211-1a4.MDT)
    assert qualify_table("dbf", "parts") == '"parts"'
    assert qualify_table("dbf", "010211-1a4", database="dbf") == '"010211-1a4"'
    assert qualify_table("dbf", "010211-1a4", database="dbf", schema="dbf") == '"010211-1a4"'
    assert qualify_table("dbf", 'ta"ble', database="dbf") == '"ta""ble"'


@pytest.mark.parametrize("ext", [".mdb", ".accdb", ".qcc", ".run"])
def test_qualify_table_mdb_single_file_ignores_pseudo_database(ext: str) -> None:
    # Этап 17: у одиночного файла .mdb list_databases возвращает псевдобазу
    # "mdb" для дерева; в SQL зеркала без схем ее быть не должно, иначе
    # «no such table: mdb.<имя>» при чтении таблицы (дефект Этапа 16)
    assert qualify_table("mdb", "ClarotyTable") == "[ClarotyTable]"
    assert qualify_table("mdb", "ClarotyTable", database="mdb") == "[ClarotyTable]"
    assert qualify_table("mdb", "ClarotyTable", database="mdb", schema="mdb") == "[ClarotyTable]"
    # Режим папки: схема - имя файла Access, префикс обязателен (зеркало ATTACH)
    assert (
        qualify_table("mdb", "ClarotyTable", database=f"base{ext}", schema=f"base{ext}")
        == f"[base{ext}].[ClarotyTable]"
    )
    assert qualify_table("mdb", 'ta"ble', database="mdb") == '[ta"ble]'


# ---------- приведение к тексту ----------


@pytest.mark.parametrize(
    ("kind", "fragment"),
    [
        ("mssql", "AS NVARCHAR(MAX)"),
        ("mysql", "AS CHAR"),
        ("db2", "AS VARCHAR(4000)"),
        ("sqlite", "AS TEXT"),
        ("dbf", "AS TEXT"),
    ],
)
def test_text_expr_casts_per_dialect(kind: str, fragment: str) -> None:
    assert text_expr(kind, '"name"') == f'LOWER(CAST("name" {fragment}))'


# ---------- фильтры ----------


def test_filter_clause_null_ops_have_no_params() -> None:
    clause, params = build_filter_clause("sqlite", '"age"', "isnull", None)
    assert clause == '"age" IS NULL' and params == []
    clause, params = build_filter_clause("sqlite", '"age"', "notnull", None)
    assert clause == '"age" IS NOT NULL' and params == []


@pytest.mark.parametrize(
    ("op", "sql_op"),
    [("eq", "="), ("neq", "<>"), ("gt", ">"), ("gte", ">="), ("lt", "<"), ("lte", "<=")],
)
def test_filter_clause_comparison_binds_value_as_parameter(op: str, sql_op: str) -> None:
    clause, params = build_filter_clause("sqlite", '"price"', op, 10)
    assert clause == f'"price" {sql_op} ?'
    assert params == [10]


def test_filter_clause_contains_lowercases_and_escapes_like() -> None:
    clause, params = build_filter_clause("mysql", "`title`", "contains", "РК%50")
    # MySQL: в строковом литерале бэкслеш экранирует следующий символ,
    # поэтому escape-символ записывается двумя бэкслешами (like_escape_clause).
    assert clause == "LOWER(CAST(`title` AS CHAR)) LIKE %s ESCAPE '\\\\'"
    assert params == ["%рк\\%50%"]


def test_filter_clause_starts_anchors_prefix() -> None:
    clause, params = build_filter_clause("dbf", '"NAME"', "starts", "Резонатор")
    assert clause == "LOWER(CAST(\"NAME\" AS TEXT)) LIKE ? ESCAPE '\\'"
    assert params == ["резонатор%"]


def test_like_escape_clause_mysql_doubles_backslash_others_single() -> None:
    # Регрессия: одинарный '\' в MySQL экранировал кавычку, строковый литерал
    # не закрывался и СУБД возвращала синтаксическую ошибку 1064 на всех
    # LIKE-фильтрах «содержит»/«начинается с» и полнотекстовом поиске.
    assert like_escape_clause("mysql") == "ESCAPE '\\\\'"
    for kind in ("sqlite", "mssql", "db2", "mdb", "dbf"):
        assert like_escape_clause(kind) == "ESCAPE '\\'"


@pytest.mark.parametrize(
    ("kind", "expected_tail"),
    [
        ("sqlite", "LIKE ? ESCAPE '\\'"),
        ("dbf", "LIKE ? ESCAPE '\\'"),
        ("mssql", "LIKE ? ESCAPE '\\'"),
        ("db2", "LIKE ? ESCAPE '\\'"),
        ("mysql", "LIKE %s ESCAPE '\\\\'"),
    ],
)
def test_filter_clause_like_escape_literal_is_closed(kind: str, expected_tail: str) -> None:
    """Литерал ESCAPE обязан быть корректно закрыт для своего диалекта.

    Для MySQL это два бэкслеша (бэкслеш экранирует сам себя), для остальных -
    один; иначе строковый литерал не закрывается и СУБД отдает ошибку SQL.
    """
    clause, _ = build_filter_clause(kind, quote_ident(kind, "name"), "contains", "ив")
    assert clause.endswith(expected_tail)


def test_filter_clause_unknown_operator_raises() -> None:
    with pytest.raises(ValueError, match="Неизвестный оператор"):
        build_filter_clause("sqlite", '"price"', "between", 1)


# ---------- сортировка и страница ----------


def test_build_order_by_multi_column_with_direction() -> None:
    sql = build_order_by("sqlite", [("id", "desc"), ("name", "asc")])
    assert sql == ' ORDER BY "id" DESC, "name" ASC'
    assert build_order_by("sqlite", []) == ""


# ---------- числовая сортировка строковой колонки (задача 7.1) ----------


def test_numeric_order_expr_per_dialect() -> None:
    """Приведение строковой колонки к числу для ORDER BY по диалекту."""
    assert numeric_order_expr("sqlite", '"File_ID"') == 'CAST("File_ID" AS INTEGER)'
    assert numeric_order_expr("mysql", "`File_ID`") == "CAST(`File_ID` AS SIGNED)"
    assert numeric_order_expr("mssql", "[File_ID]") == "TRY_CAST([File_ID] AS BIGINT)"
    # неподдерживаемые диалекты остаются на сортировке по колонке
    for kind in ("db2", "dbf", "mdb"):
        assert numeric_order_expr(kind, '"File_ID"') is None


def test_build_order_by_accepts_raw_order_expression() -> None:
    """RawOrder вставляется как готовое выражение, колонки экранируются."""
    sql = build_order_by(
        "sqlite",
        [(RawOrder('CAST("File_ID" AS INTEGER)'), "desc"), ("File_ID", "desc")],
    )
    assert sql == ' ORDER BY CAST("File_ID" AS INTEGER) DESC, "File_ID" DESC'


def test_build_limit_sqlite_mysql_uses_limit_offset() -> None:
    sql, params = build_limit("sqlite", limit=50, offset=100)
    assert sql == " LIMIT ? OFFSET ?" and params == [50, 100]


def test_build_limit_mssql_db2_use_offset_fetch() -> None:
    for kind in ("mssql", "db2"):
        sql, params = build_limit(kind, limit=50, offset=100)
        assert sql == " OFFSET ? ROWS FETCH NEXT ? ROWS ONLY"
        assert params == [100, 50]


def test_build_count_sql_keeps_filters_and_params() -> None:
    where = ['"price" > ?', '"title" LIKE ?']
    stmt = build_count_sql("sqlite", '"main"."parts"', where, [10, "%рк%"])
    assert (
        stmt.sql
        == 'SELECT COUNT(*) AS total FROM "main"."parts" WHERE "price" > ? AND "title" LIKE ?'
    )
    assert stmt.params == [10, "%рк%"]
