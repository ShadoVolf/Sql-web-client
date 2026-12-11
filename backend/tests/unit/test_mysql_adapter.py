"""Юнит-тесты адаптера MySQL с мок-соединением PyMySQL (P1.3)."""

from unittest.mock import MagicMock

import pymysql
import pytest

from app.db.adapters import (
    ConnectionConfig,
    ConnectionFailedError,
    ReadOnlyViolationError,
    create_adapter,
)
from app.db.adapters.base import ColumnInfo
from app.db.adapters.mysql import MySQLAdapter
from app.services.sql_dialect import build_count_sql, build_filter_clause, quote_ident
from app.services.tables import _compile_where


def _make_mock_conn(rows_sequence=None, description=None, rowcount=1):
    conn = MagicMock()
    conn.open = True
    conn.thread_id.return_value = 42

    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    cursor.__exit__.return_value = None
    cursor.description = description
    cursor.execute.return_value = rowcount
    if rows_sequence is not None:
        it = iter(rows_sequence)
        cursor.fetchall.side_effect = lambda: next(it)
        cursor.fetchmany.side_effect = lambda n=None: next(it)
        cursor.fetchone.side_effect = lambda: next(it)
    conn.cursor.return_value = cursor
    return conn, cursor


def test_mysql_metadata_and_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, cursor = _make_mock_conn(
        rows_sequence=[
            ("8.4.0",),
            [("information_schema",), ("sqlweb_test",)],
            [("users", "sqlweb_test", "BASE TABLE"), ("v_users", "sqlweb_test", "VIEW")],
            [
                ("id", "int", "NO", "PRI", None, None),
                ("name", "varchar(100)", "YES", "", None, 100),
            ],
            [("PRIMARY", "id", 0), ("idx_name", "name", 1)],
            [[1, "Alice"], [2, "Bob"]],
        ],
        description=[("id",), ("name",)],
    )
    monkeypatch.setattr("app.db.adapters.mysql.pymysql.connect", lambda **kwargs: conn)

    adapter = create_adapter(
        ConnectionConfig(
            kind="mysql",
            host="localhost",
            port=3306,
            database="sqlweb_test",
            username="sqlweb",
            password="secret",
        )
    )
    assert isinstance(adapter, MySQLAdapter)

    res = adapter.test_connection()
    assert res.ok is True
    assert res.server_version == "MySQL 8.4.0"

    with adapter as db:
        assert db.ping() is True
        assert db.list_databases() == ["information_schema", "sqlweb_test"]
        tables = db.list_tables()
        assert [(t.name, t.table_type) for t in tables] == [("users", "table"), ("v_users", "view")]

        cols = db.list_columns("users")
        assert cols[0].primary_key is True
        assert cols[1].max_length == 100

        indexes = db.get_indexes("users")
        assert indexes[0].primary is True
        assert indexes[1].unique is False

        qres = db.select("SELECT id, name FROM users", limit=1)
        assert qres.columns == ["id", "name"]
        assert qres.rows == [[1, "Alice"]]
        assert qres.truncated is True


def test_mysql_transactions_and_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, cursor = _make_mock_conn()
    monkeypatch.setattr("app.db.adapters.mysql.pymysql.connect", lambda **kwargs: conn)

    adapter = create_adapter(ConnectionConfig(kind="mysql", host="localhost", database="db"))
    with adapter as db:
        db.begin()
        db.execute("INSERT INTO t VALUES (1)")
        db.commit()
        db.begin()
        db.rollback()
        assert db.cancel() is True

    assert conn.begin.call_count == 2
    conn.commit.assert_called_once()
    conn.rollback.assert_called_once()

    ro = create_adapter(ConnectionConfig(kind="mysql", host="localhost", read_only=True))
    with pytest.raises(ReadOnlyViolationError):
        ro.execute("DELETE FROM t")


def test_mysql_connect_error_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(**kwargs):
        raise pymysql.OperationalError(2003, "Can't connect")

    monkeypatch.setattr("app.db.adapters.mysql.pymysql.connect", _fail)
    adapter = create_adapter(ConnectionConfig(kind="mysql", host="bad-host"))
    with pytest.raises(ConnectionFailedError):
        adapter.connect()


# ---------- регрессия 1064 «near '\'»: SQL «на проводе» для LIKE/ESCAPE (issue #15) ----------


def _wire_sql(sql: str, params: list) -> str:
    """Финальный SQL, который PyMySQL реально отправит на сервер.

    mogrify() выполняет ту же подстановку %s-параметров и экранирование
    значений, что и execute(), но без подключения: defer_connect, сервер
    не нужен. Проверяется именно тот слой, где возникала ошибка 1064 из
    трейсбека: юнит-тесты на SQLite её не ловили, а проверки шаблона
    строкой не видели результат интерполяции драйвера.
    """
    conn = pymysql.Connection(user="u", password="p", host="127.0.0.1", defer_connect=True)
    # server_status=0 - как у MySQL/MariaDB по умолчанию (без
    # NO_BACKSLASH_ESCAPES): драйвер выбирает стратегию экранирования
    # строк по флагам статуса сервера.
    conn.server_status = 0
    try:
        with conn.cursor() as cur:
            return cur.mogrify(sql, params)
    finally:
        conn.close()


def test_mysql_table_search_wire_sql_keeps_escape_literal_closed() -> None:
    """Поиск по таблице: финальный SQL count-запроса валиден на проводе.

    Воспроизводит путь из трейсбека api/tables.py -> read_table() ->
    build_count_sql() -> adapter.select(). Литерал ESCAPE обязан остаться
    закрытым после подстановки параметров драйвером: '\\' (два бэкслеша)
    для MySQL. Одиночный '\' экранировал кавычку, литерал не закрывался и
    MariaDB отдавала 1064 «near '\'».
    """
    columns = [
        ColumnInfo(name="id", data_type="int", nullable=False, primary_key=True),
        ColumnInfo(name="title", data_type="varchar(100)"),
        ColumnInfo(name="bio", data_type="text"),
    ]
    where_parts, where_params = _compile_where("mysql", columns, [], "100% GDP")
    count_stmt = build_count_sql("mysql", "`shop`.`parts`", where_parts, where_params)
    final_sql = _wire_sql(count_stmt.sql, count_stmt.params)

    # Каждая колонка ищется отдельным LIKE: у всех литерал ESCAPE на проводе -
    # '\\' (SQL-текст, два бэкслеша = один символ escape в MySQL).
    assert final_sql.count("ESCAPE '\\\\'") == len(columns)
    assert "ESCAPE '\\'" not in final_sql
    # Спецсимволы поиска (% -> \% при escape_like) ушли внутрь параметра
    # экранированными драйвером (\\ на проводе), а не в шаблон запроса.
    assert "LIKE '%100\\\\% gdp%'" in final_sql
    # Кавычки сбалансированы - незакрытых строковых литералов нет.
    assert final_sql.count("'") % 2 == 0


def test_mysql_column_filter_wire_sql_escapes_like_specials() -> None:
    """Фильтр «содержит» со спецсимволами: значение - параметром, шаблон валиден."""
    for fragment in ("иван", "РК%50", "a_b", "C:\\path", "50\\% скидка"):
        clause, params = build_filter_clause(
            "mysql", quote_ident("mysql", "title"), "contains", fragment
        )
        final_sql = _wire_sql(f"SELECT COUNT(*) FROM `shop`.`parts` WHERE {clause}", params)
        assert "ESCAPE '\\\\'" in final_sql, final_sql
        assert "ESCAPE '\\'" not in final_sql
        assert final_sql.count("'") % 2 == 0


def test_mysql_wire_sql_detects_reverted_escape_literal() -> None:
    """Старый баг ловится тестом: одинарный '\\' в шаблоне дает незакрытый литерал.

    Защита от регрессии вида «кто-то вернул ESCAPE '\' в like_escape_clause»:
    mogrify() старого шаблона воспроизводит хвост запроса из ошибки 1064.
    """
    conn = pymysql.Connection(user="u", password="p", host="127.0.0.1", defer_connect=True)
    conn.server_status = 0
    try:
        with conn.cursor() as cur:
            buggy = cur.mogrify("SELECT 1 WHERE `t` LIKE %s ESCAPE '\\'", ["%иван%"])
    finally:
        conn.close()
    # Хвост ровно как в ошибке сервера: ... ESCAPE '\' - литерал не закрыт.
    assert buggy.endswith("ESCAPE '\\'"), buggy
