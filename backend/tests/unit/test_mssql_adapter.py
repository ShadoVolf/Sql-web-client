"""Юнит-тесты адаптера MSSQL: pymssql (по умолчанию, без ODBC) и pyodbc (P1.4, Этап 22).

Бэкенд pymssql проверяется через подстановку qmark-параметров литералами
(имитация клиента FreeTDS без реального сервера) и мок pymssql.connect;
бэкенд pyodbc - через мок, как раньше. Проверяются конвертация плейсхолдеров,
транзакции (autocommit-метод pymssql), таймауты и ошибки драйверов.
"""

import datetime as dt
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.db.adapters import (
    ConnectionConfig,
    ReadOnlyViolationError,
    UnsupportedDriverError,
    create_adapter,
)
from app.db.adapters.mssql import (
    MSSQLAdapter,
    _explain_mssql_connect_error,
    _quote_mssql_value,
    _split_mssql_batches,
    _substitute_qmark_params,
)


def test_split_mssql_batches_handles_go_and_semicolon() -> None:
    script = """
    CREATE TABLE a (id INT);
    INSERT INTO a VALUES (1);
    GO
    SELECT * FROM a
    go
    """
    assert _split_mssql_batches(script) == [
        "CREATE TABLE a (id INT)",
        "INSERT INTO a VALUES (1)",
        "SELECT * FROM a",
    ]


# ------------------------- Подстановка qmark-параметров -------------------------


def test_substitute_qmark_params_basic_and_literals() -> None:
    # обычная подстановка + литеральный % в тексте запроса не ломается
    sql = "SELECT a FROM t WHERE x = ? AND y = ?"
    assert _substitute_qmark_params(sql, (1, "text")) == (
        "SELECT a FROM t WHERE x = 1 AND y = N'text'"
    )
    # % внутри LIKE: подстановка не зависит от процентов в запросе
    sql_like = "SELECT a FROM t WHERE name LIKE ? AND rate > 50%"
    assert _substitute_qmark_params(sql_like, ("Иван%",)) == (
        "SELECT a FROM t WHERE name LIKE N'Иван%' AND rate > 50%"
    )


def test_substitute_qmark_params_ignores_strings_and_comments() -> None:
    # ? внутри строки и комментария не считается плейсхолдером
    sql = "SELECT 'что?' -- комментарий с ?\nFROM t WHERE x = ?"
    assert _substitute_qmark_params(sql, (7,)) == (
        "SELECT 'что?' -- комментарий с ?\nFROM t WHERE x = 7"
    )
    # блочный комментарий
    sql2 = "SELECT /* ? */ a FROM t WHERE x = ?"
    assert _substitute_qmark_params(sql2, (5,)) == "SELECT /* ? */ a FROM t WHERE x = 5"


def test_substitute_qmark_params_quotes_values() -> None:
    sql = "INSERT INTO t (a, b) VALUES (?, ?)"
    assert _substitute_qmark_params(sql, ("O'Brien", None)) == (
        "INSERT INTO t (a, b) VALUES (N'O''Brien', NULL)"
    )
    # экранированная кавычка внутри строки SQL не распознается как закрывающая
    sql_esc = "SELECT 'it''s ?' AS c, x FROM t WHERE x = ?"
    assert _substitute_qmark_params(sql_esc, (3,)) == (
        "SELECT 'it''s ?' AS c, x FROM t WHERE x = 3"
    )


def test_substitute_qmark_params_value_types() -> None:
    sql = "INSERT INTO t (a, b, c, d, e) VALUES (?, ?, ?, ?, ?)"
    params = (True, False, 3.5, Decimal("12.340"), dt.date(2025, 3, 1))
    result = _substitute_qmark_params(sql, params)
    assert "N'" not in result.split("VALUES")[1].split(",")[0]  # bool -> 1/0
    assert "1, 0, 3.5, 12.340" in result
    assert "'2025-03-01'" in result
    # datetime с миллисекундами (формат TDS datetime)
    sql2 = "INSERT INTO t (ts) VALUES (?)"
    result2 = _substitute_qmark_params(sql2, (dt.datetime(2025, 3, 1, 12, 30, 5, 123000),))
    assert "'2025-03-01 12:30:05.123'" in result2


def test_substitute_qmark_params_count_mismatch() -> None:
    with pytest.raises(ValueError):
        _substitute_qmark_params("SELECT a FROM t WHERE x = ? AND y = ?", (1,))
    with pytest.raises(ValueError):
        _substitute_qmark_params("SELECT a FROM t WHERE x = ?", (1, 2))


def test_quote_mssql_value_special_cases() -> None:
    assert _quote_mssql_value(None) == "NULL"
    assert _quote_mssql_value(True) == "1"
    assert _quote_mssql_value(False) == "0"
    assert _quote_mssql_value(42) == "42"
    # кавычка внутри значения удваивается: привет + '' + закрывающая '
    assert _quote_mssql_value("привет'") == "N'привет'''"


# ------------------------------ Выбор бэкенда ------------------------------


def test_mssql_default_backend_is_pymssql() -> None:
    adapter = create_adapter(ConnectionConfig(kind="mssql", host="localhost"))
    assert isinstance(adapter, MSSQLAdapter)
    assert adapter.backend == "pymssql"


def test_mssql_unknown_backend_rejected() -> None:
    with pytest.raises(UnsupportedDriverError):
        create_adapter(
            ConnectionConfig(
                kind="mssql",
                host="localhost",
                params={"driver_backend": "adonkis"},
            )
        )


def test_mssql_pymssql_connect_args() -> None:
    adapter = MSSQLAdapter(
        ConnectionConfig(
            kind="mssql",
            host="192.168.1.10",
            port=1434,
            database="sqlweb_test",
            username="sa",
            password="Secret!",
            connect_timeout=7.0,
            query_timeout=25.0,
        )
    )
    args = adapter._pymssql_connect_args()
    assert args["server"] == "192.168.1.10"
    assert args["port"] == "1434"
    assert args["user"] == "sa"
    assert args["password"] == "Secret!"
    assert args["database"] == "sqlweb_test"
    assert args["login_timeout"] == 7
    assert args["timeout"] == 25
    assert args["autocommit"] is True
    # шифрование обязательно по умолчанию, как у ODBC Driver 18
    assert args["encryption"] == "require"


def test_mssql_pymssql_connect_args_encryption_off() -> None:
    adapter = MSSQLAdapter(
        ConnectionConfig(
            kind="mssql",
            host="old-server",
            params={"encryption": "off", "tds_version": "7.0"},
        )
    )
    args = adapter._pymssql_connect_args()
    assert args["encryption"] == "off"
    assert args["tds_version"] == "7.0"


def test_mssql_missing_pymssql_raises_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise():
        raise UnsupportedDriverError("missing pymssql")

    monkeypatch.setattr("app.db.adapters.mssql._import_pymssql", _raise)
    adapter = create_adapter(ConnectionConfig(kind="mssql", host="localhost"))
    with pytest.raises(UnsupportedDriverError):
        adapter.connect()


def test_mssql_missing_pyodbc_raises_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise():
        raise UnsupportedDriverError("missing pyodbc")

    monkeypatch.setattr("app.db.adapters.mssql._import_pyodbc", _raise)
    adapter = create_adapter(
        ConnectionConfig(
            kind="mssql",
            host="localhost",
            params={"driver_backend": "pyodbc"},
        )
    )
    with pytest.raises(UnsupportedDriverError):
        adapter.connect()


# ------------------------------ Мок pymssql ------------------------------


def _fake_pymssql_conn() -> MagicMock:
    """Соединение pymssql: cursor(), autocommit(status) - метод, _conn.cancel().

    Курсор возвращает заготовленные наборы строк по тексту запроса, чтобы
    порядок вызовов метаданных (test_connection, list_databases, list_tables,
    ...) не влиял на результат.
    """
    datasets: dict[str, Any] = {
        "SELECT @@VERSION": [("Microsoft SQL Server 2022",)],
        "SELECT 1": [(1,)],
        # list_databases: только ONLINE-базы с HAS_DBACCESS = 1
        "HAS_DBACCESS": [("sqlweb_test",)],
        "INFORMATION_SCHEMA.TABLES": [("orders", "dbo", "BASE TABLE")],
        "INFORMATION_SCHEMA.COLUMNS": [
            ("id", "int", "NO", 1, None, None),
            ("title", "nvarchar", "YES", 0, None, 200),
            # Этап 26: MSSQL TIMESTAMP (rowversion) - двоичный счетчик, а не дата
            ("rv", "timestamp", "NO", 0, None, 8),
        ],
        "sys.indexes": [("PK_orders", "id", 1, 1)],
        "FROM orders": [[10, "Order A"], [11, "Order B"]],
    }

    cur = MagicMock()
    cur.description = [("id",), ("title",)]
    cur.rowcount = 1
    # у pymssql cursor.execute() возвращает None
    cur.execute.return_value = None

    def _execute(sql, params=None):
        for key, rows in datasets.items():
            if key in sql:
                cur.description = [(f"c{i}",) for i in range(len(rows[0]))]
                cur._rows = rows
                return None
        cur._rows = []
        cur.description = None
        return None

    cur.execute.side_effect = _execute
    cur.fetchone.side_effect = lambda: (cur._rows[0] if getattr(cur, "_rows", None) else None)
    cur.fetchall.side_effect = lambda: list(getattr(cur, "_rows", []) or [])
    cur.fetchmany.side_effect = lambda n=None: list(getattr(cur, "_rows", []) or [])[: n or 1]

    conn = MagicMock()
    conn.cursor.return_value = cur
    conn.autocommit = MagicMock(return_value=None)
    conn.commit = MagicMock(return_value=None)
    conn.rollback = MagicMock(return_value=None)
    # внутреннее _mssql-соединение: query_timeout и attention-cancel
    inner = MagicMock()
    conn._conn = inner
    return conn


def test_mssql_pymssql_metadata_queries_and_transactions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _fake_pymssql_conn()
    fake_pymssql = SimpleNamespace(connect=MagicMock(return_value=conn))
    monkeypatch.setattr("app.db.adapters.mssql._import_pymssql", lambda: fake_pymssql)

    adapter = create_adapter(
        ConnectionConfig(
            kind="mssql",
            host="localhost",
            port=1433,
            database="sqlweb_test",
            username="sa",
            password="Secret!",
        )
    )
    assert isinstance(adapter, MSSQLAdapter)
    assert adapter.backend == "pymssql"

    t_res = adapter.test_connection()
    assert t_res.ok is True
    assert "Microsoft SQL Server 2022" in (t_res.server_version or "")

    with adapter as db:
        assert db.ping() is True
        assert db.list_databases() == ["sqlweb_test"]
        assert db.list_tables()[0].name == "orders"
        cols = db.list_columns("dbo.orders")
        assert cols[0].name == "id"
        assert cols[0].primary_key is True
        assert cols[1].max_length == 200
        # MSSQL TIMESTAMP помечается как rowversion (бинарное семейство, Этап 26)
        assert cols[2].data_type == "rowversion"
        assert cols[2].max_length == 8
        indexes = db.get_indexes("dbo.orders")
        assert indexes[0].primary is True

        # подстановка qmark-параметров: execute получает готовый SQL
        q = db.select("SELECT id, title FROM orders WHERE id > ?", params=(0,), limit=1)
        executed_sql = conn.cursor.return_value.execute.call_args.args[0]
        assert "?" not in executed_sql
        assert "id > 0" in executed_sql
        assert q.rows == [[10, "Order A"]]
        assert q.truncated is True

        db.begin()
        db.execute("INSERT INTO orders VALUES (12, 'New')")
        db.commit()
        db.begin()
        db.rollback()

    # транзакции pymssql: autocommit(False) -> commit/rollback -> autocommit(True)
    autocommit_calls = [call.args[0] for call in conn.autocommit.call_args_list]
    assert autocommit_calls == [False, True, False, True]
    conn.commit.assert_called_once()
    conn.rollback.assert_called_once()

    ro = create_adapter(ConnectionConfig(kind="mssql", host="localhost", read_only=True))
    with pytest.raises(ReadOnlyViolationError):
        ro.execute("DROP TABLE orders")


def test_mssql_pymssql_cancel_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _fake_pymssql_conn()
    fake_pymssql = SimpleNamespace(connect=MagicMock(return_value=conn))
    monkeypatch.setattr("app.db.adapters.mssql._import_pymssql", lambda: fake_pymssql)

    adapter = create_adapter(ConnectionConfig(kind="mssql", host="localhost"))
    # отменять нечего - False
    assert adapter.cancel() is False
    with adapter as db:
        db._active_cursor = MagicMock()
        assert db.cancel() is True
        conn._conn.cancel.assert_called_once()
        # таймаут запроса уходит на внутреннее соединение
        db.select("SELECT 1", timeout_ms=5000)
        assert conn._conn.query_timeout == 5


# ------------------------------ Мок pyodbc (как раньше) ------------------------------


def test_mssql_pyodbc_backend_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    rows_iter = iter(
        [
            ("Microsoft SQL Server 2022",),  # test_connection: SELECT @@VERSION
            ("Microsoft SQL Server 2022",),  # ping: SELECT 1
            [("sqlweb_test",)],  # list_databases (ONLINE + HAS_DBACCESS)
            [("sqlweb_test",)],  # select WHERE name = ?
            ("sqlweb_test",),  # fetchmany после select
        ]
    )

    cur = MagicMock()
    cur.description = [("name",)]
    cur.rowcount = 1
    cur.fetchone.side_effect = lambda: next(rows_iter)
    cur.fetchall.side_effect = lambda: next(rows_iter)

    conn = MagicMock()
    conn.cursor.return_value = cur
    conn.timeout = 0

    fake_pyodbc = SimpleNamespace(connect=MagicMock(return_value=conn))
    monkeypatch.setattr("app.db.adapters.mssql._import_pyodbc", lambda: fake_pyodbc)

    adapter = create_adapter(
        ConnectionConfig(
            kind="mssql",
            host="localhost",
            port=1433,
            database="sqlweb_test",
            username="sa",
            password="Secret!",
            params={"driver_backend": "pyodbc"},
        )
    )
    assert adapter.backend == "pyodbc"

    t_res = adapter.test_connection()
    assert t_res.ok is True
    with adapter as db:
        assert db.ping() is True
        assert db.list_databases() == ["sqlweb_test"]

        # qmark-параметры передаются pyodbc как есть
        db.select("SELECT name FROM sys.databases WHERE name = ?", params=("master",))
        passed_sql, passed_params = conn.cursor.return_value.execute.call_args.args
        assert passed_sql == "SELECT name FROM sys.databases WHERE name = ?"
        assert passed_params == ("master",)

        db.begin()
        db.execute("INSERT INTO t VALUES (1)")
        db.commit()

    # транзакции pyodbc: свойство autocommit, а не метод
    conn.autocommit = False
    conn.autocommit = True
    conn.commit.assert_called_once()


# --------------------- Расшифровка ошибок подключения (Этап 22.1) ---------------------


def test_explain_connect_error_18456_with_database() -> None:
    # типичная ошибка из вопроса: пара 20018 (sev 11 + 14) + 20002; pymssql
    # не показывает текст сервера, поэтому ориентируемся на номер 18456
    exc = Exception(
        18456,
        b"DB-Lib error message 20018, severity 14:\nGeneral SQL Server error",
    )
    message = _explain_mssql_connect_error(exc, server="SQL4", database="alv_db")
    assert "SQL4" in message
    assert "alv_db" in message
    assert "18456" in message
    # подсказка: доступ к базе, а не неверный пароль
    assert "db_datareader" in message
    assert "Подробности" in message


def test_explain_connect_error_18456_without_database() -> None:
    # 18456 без указанной базы: неверный логин/пароль либо отключенный логин
    exc = Exception(18456, b"Login failed for user 'sa'.")
    message = _explain_mssql_connect_error(exc, server="SQL4", database="")
    assert "18456" in message
    assert "имя пользователя и пароль" in message
    # подсказка про доступ к выбранной базе не показывается (база не задана)
    assert "db_datareader" not in message
    # зато упомянута база по умолчанию логина
    assert "база данных по умолчанию" in message


def test_explain_connect_error_4060_cannot_open_database() -> None:
    exc = Exception(4060, b'Cannot open database "alv_db" requested by the login')
    message = _explain_mssql_connect_error(exc, server="SQL4", database="alv_db")
    assert "4060" in message
    assert "не может открыть" in message
    assert "db_datareader" in message


def test_explain_connect_error_tds_unreachable() -> None:
    # 20002: сервер не отвечает по TDS - сеть/порт/именованный экземпляр
    exc = Exception(20002, b"DB-Lib error message 20002, severity 9:\nTDS server connection failed")
    message = _explain_mssql_connect_error(exc, server="SQL4", database="")
    assert "20002" in message
    assert "1433" in message
    assert "tds_version" in message


def test_explain_connect_error_text_only_without_number() -> None:
    # ошибка без номера: исходный текст сохраняется
    exc = Exception("connection refused")
    message = _explain_mssql_connect_error(exc, server="SQL4", database="alv_db")
    assert "SQL4" in message
    assert "alv_db" in message
    assert "connection refused" in message


def test_mssql_list_databases_filters_inaccessible(monkeypatch: pytest.MonkeyPatch) -> None:
    """list_databases возвращает только ONLINE-базы с HAS_DBACCESS = 1.

    Раньше список брался из sys.databases целиком: дерево автоматически
    выбирало первую попавшуюся базу (например, недоступную логину), и запросы
    падали с 18456 - тест проходит, а выполнение не работает.
    """
    executed: dict[str, Any] = {}

    cur = MagicMock()
    cur.description = [("name",)]
    cur.execute.side_effect = lambda sql, params=None: executed.update(sql=sql) or None
    cur.fetchall.side_effect = lambda: [("sqlweb_test",)]

    conn = MagicMock()
    conn.cursor.return_value = cur
    fake_pymssql = SimpleNamespace(connect=MagicMock(return_value=conn))
    monkeypatch.setattr("app.db.adapters.mssql._import_pymssql", lambda: fake_pymssql)

    adapter = create_adapter(ConnectionConfig(kind="mssql", host="localhost"))
    with adapter as db:
        assert db.list_databases() == ["sqlweb_test"]
        sql = executed["sql"]
        assert "HAS_DBACCESS" in sql
        assert "state = 0" in sql
        assert "ORDER BY d.name" in sql
