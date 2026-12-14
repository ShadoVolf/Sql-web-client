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
from app.db.adapters.mysql import MySQLAdapter, _pyformat_safe_sql
from app.services.sql_dialect import (
    build_count_sql,
    build_filter_clause,
    build_select_sql,
    quote_ident,
)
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


# ---------- регрессия ValueError mogrify: % в имени колонки (трейсбек POST /api/connections/{id}/rows) ----------


def test_mysql_page_select_with_percent_in_column_name_wire_sql() -> None:
    """Страница строк с колонкой «Доля %»: SQL выживает после mogrify PyMySQL.

    Воспроизводит трейсбек POST /api/connections/1/rows: COUNT(*) с теми же
    фильтрами проходил, а SELECT страницы падал в pymysql cursors._mogrify
    («stray % ... unexpected format character '`'») - подстановка query % args
    воспринимала литеральный % в имени колонки как начало формата. Читающий
    путь должен удвоить литеральные % до cur.execute(), чтобы после
    подстановки имя колонки восстановилось.
    """
    columns = [
        ColumnInfo(name="id", data_type="int", nullable=False, primary_key=True),
        ColumnInfo(name="name", data_type="varchar(100)"),
        ColumnInfo(name="Доля %", data_type="decimal(10,2)"),
    ]
    select_stmt = build_select_sql(
        "mysql",
        "`shop`.`parts`",
        [column.name for column in columns],
        [],
        [],
        [("id", "asc")],
        limit=50,
        offset=0,
    )

    conn = pymysql.Connection(user="u", password="p", host="127.0.0.1", defer_connect=True)
    conn.server_status = 0
    try:
        with conn.cursor() as cur:
            # До фикса: подстановка рвалась именно на SELECT страницы,
            # хотя COUNT(*) (без имен колонок) проходил.
            with pytest.raises(ValueError):
                cur.mogrify(select_stmt.sql, select_stmt.params)

            safe_sql = _pyformat_safe_sql(select_stmt.sql, select_stmt.params)
            wire_sql = cur.mogrify(safe_sql, select_stmt.params)
    finally:
        conn.close()
    assert "`Доля %`" in wire_sql
    assert "LIMIT 50 OFFSET 0" in wire_sql
    # Литеральный % в SQL остался ровно один - внутри имени колонки.
    assert wire_sql.count("%") == 1


def test_mysql_search_wire_sql_with_percent_in_column_name() -> None:
    """Поиск по таблице с колонкой «Доля %»: живы и плейсхолдеры, и имя колонки.

    С поисковым шаблоном параметров становится больше (LIKE %s на каждую
    колонку), подстановка идет по тому же query % args: имя колонки с %
    не должно ломать ни параметры, ни литерал ESCAPE.
    """
    columns = [
        ColumnInfo(name="id", data_type="int", nullable=False, primary_key=True),
        ColumnInfo(name="name", data_type="varchar(100)"),
        ColumnInfo(name="Доля %", data_type="decimal(10,2)"),
    ]
    where_parts, where_params = _compile_where("mysql", columns, [], "акция 50%")
    select_stmt = build_select_sql(
        "mysql",
        "`shop`.`parts`",
        [column.name for column in columns],
        where_parts,
        where_params,
        [("id", "asc")],
        limit=50,
        offset=0,
    )
    safe_sql = _pyformat_safe_sql(select_stmt.sql, select_stmt.params)
    wire_sql = _wire_sql(safe_sql, select_stmt.params)

    assert "`Доля %`" in wire_sql
    # Спецсимволы поиска ушли параметрами с драйверным экранированием,
    # литерал ESCAPE остался закрытым (регрессия 1064 из issue #15).
    assert "ESCAPE '\\\\'" in wire_sql
    assert "ESCAPE '\\'" not in wire_sql
    assert wire_sql.count("'") % 2 == 0


def test_mysql_adapter_escapes_stray_percent_only_with_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Адаптер удваивает % в SELECT и DML только когда есть параметры.

    params=None (SQL-консоль) PyMySQL не форматирует: там запрос с '100%'
    должен уйти как есть. С параметрами - %s и %(имя)s не трогаются,
    литеральные % удваиваются.
    """
    conn, cursor = _make_mock_conn(
        rows_sequence=[
            [[1, "10.50"]],
            [[7, "99%"]],
            [["100%"]],
        ],
        description=[("id",), ("Доля %",)],
    )
    monkeypatch.setattr("app.db.adapters.mysql.pymysql.connect", lambda **kwargs: conn)

    adapter = create_adapter(ConnectionConfig(kind="mysql", host="localhost", database="db"))
    with adapter as db:
        # SELECT страницы с параметрами LIMIT/OFFSET
        res = db.select("SELECT `id`, `Доля %` FROM parts LIMIT %s OFFSET %s", [50, 0])
        assert res.rows == [[1, "10.50"]]
        sql_sent, params_sent = cursor.execute.call_args[0]
        assert sql_sent == "SELECT `id`, `Доля %%` FROM parts LIMIT %s OFFSET %s"
        assert params_sent == [50, 0]

        # UPDATE: то же имя колонки в SET не рвет запись строки
        db.execute("UPDATE parts SET `Доля %` = %s WHERE id = %s", [10.5, 1])
        sql_sent, params_sent = cursor.execute.call_args[0]
        assert sql_sent == "UPDATE parts SET `Доля %%` = %s WHERE id = %s"
        assert params_sent == [10.5, 1]

        # Именованные параметры словаря: %(имя)s сохраняется, % в колонке - нет
        res = db.select("SELECT `Доля %` FROM parts LIMIT %(lim)s", {"lim": 5})
        assert res.rows == [[7, "99%"]]
        sql_sent, params_sent = cursor.execute.call_args[0]
        assert sql_sent == "SELECT `Доля %%` FROM parts LIMIT %(lim)s"
        assert params_sent == {"lim": 5}

        # SQL-консоль: без параметров текст не меняется
        res = db.select("SELECT '100%' FROM parts")
        assert res.rows == [["100%"]]
        sql_sent, params_sent = cursor.execute.call_args[0]
        assert sql_sent == "SELECT '100%' FROM parts"
        assert params_sent is None


def test_mysql_pyformat_safe_sql_placeholder_kinds() -> None:
    """Плейсхолдеры обоих видов сохраняются, литеральный % - экранируется.

    Для последовательностей pyformat - только %s, поэтому %( в тексте -
    литерал и удваивается. Для словарей %(имя)s - настоящий плейсхолдер
    и не трогается.
    """
    seq_sql = "SELECT `Доля %` FROM t WHERE x = %s OR note = '%(draft)s'"
    assert _pyformat_safe_sql(seq_sql, [1]) == (
        "SELECT `Доля %%` FROM t WHERE x = %s OR note = '%%(draft)s'"
    )
    dict_sql = "SELECT `Доля %` FROM t WHERE x = %(code)s"
    assert _pyformat_safe_sql(dict_sql, {"code": "a1"}) == (
        "SELECT `Доля %%` FROM t WHERE x = %(code)s"
    )
