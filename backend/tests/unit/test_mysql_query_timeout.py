"""Тесты лимита времени SELECT в MySQL: исправление ошибки 1193
(Unknown system variable 'MAX_EXECUTION_TIME') на MariaDB и MySQL < 5.7.8.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pymysql
import pytest

from app.db.adapters import ConnectionConfig, create_adapter
from app.db.adapters.mysql import MySQLAdapter


def _make_mock_conn(rows_by_sql=None, error_on=None):
    """Мок-соединение: rows_by_sql - словарь 'префикс SQL' -> строки.

    error_on - функция (sql, params) -> исключение или None.
    """
    conn = MagicMock()
    conn.open = True
    conn.thread_id.return_value = 42

    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    cursor.__exit__.return_value = None
    executed: list[tuple[str, object]] = []

    def _execute(sql, params=None):
        executed.append((sql, params))
        if error_on is not None:
            exc = error_on(sql, params)
            if exc is not None:
                raise exc
        if rows_by_sql:
            for prefix, rows in rows_by_sql.items():
                if sql.strip().upper().startswith(prefix.upper()):
                    it = iter(rows)
                    cursor.description = rows[0][1] if isinstance(rows[0], tuple) else None
                    cursor.fetchall.side_effect = lambda it=it: next(it)
                    return 1
        cursor.description = None
        return 1

    cursor.execute.side_effect = _execute
    cursor.executed = executed
    conn.cursor.return_value = cursor
    conn.executed = executed
    return conn, cursor


def _adapter(monkeypatch: pytest.MonkeyPatch, conn) -> MySQLAdapter:
    monkeypatch.setattr("app.db.adapters.mysql.pymysql.connect", lambda **kwargs: conn)
    adapter = create_adapter(
        ConnectionConfig(
            kind="mysql",
            host="localhost",
            port=3306,
            database="db",
            username="u",
            password="p",
        )
    )
    adapter.connect()
    return adapter


def test_select_timeout_hint_on_supported_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """MySQL >= 5.7.8: SELECT получает подсказку /*+ MAX_EXECUTION_TIME */, без SET SESSION."""
    conn, cursor = _make_mock_conn()
    adapter = _adapter(monkeypatch, conn)

    result = adapter.select("SELECT id FROM users", limit=10, timeout_ms=5000)
    assert result.rows == []
    sqls = [sql for sql, _ in cursor.executed]
    assert any("SELECT @@session.max_execution_time" in s for s in sqls)
    hinted = [s for s in sqls if "MAX_EXECUTION_TIME(5000)" in s]
    assert len(hinted) == 1
    assert hinted[0].startswith("SELECT /*+ MAX_EXECUTION_TIME(5000) */ id FROM users")
    assert not any("SET SESSION" in s.upper() for s in sqls)


def test_select_on_mariadb_without_variable_no_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Воспроизведение бага пользователя: MariaDB без max_execution_time.

    Раньше SELECT падал с ошибкой (1193, "Unknown system variable
    'MAX_EXECUTION_TIME'"); теперь запрос выполняется без лимита.
    """

    def _error(sql, params):
        if "max_execution_time" in sql.lower():
            return pymysql.err.OperationalError(
                1193, "Unknown system variable 'MAX_EXECUTION_TIME'"
            )
        return None

    conn, cursor = _make_mock_conn(error_on=_error)
    # обычный SELECT должен вернуть строки
    cursor.description = [("id",)]
    cursor.fetchall.side_effect = lambda: [(1,), (2,)]
    adapter = _adapter(monkeypatch, conn)

    result = adapter.select("SELECT id FROM users", timeout_ms=30000)
    assert [row[0] for row in result.rows] == [1, 2]
    sqls = [sql for sql, _ in cursor.executed]
    # детекция выполнена, повторов нет, SET SESSION не выполнялся
    assert sqls.count("SELECT @@session.max_execution_time") == 1
    assert not any("SET SESSION" in s.upper() for s in sqls)
    assert not any("/*+" in s for s in sqls if "users" in s)


def test_detection_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, cursor = _make_mock_conn()
    adapter = _adapter(monkeypatch, conn)

    adapter.select("SELECT 1", timeout_ms=1000)
    adapter.select("SELECT 2", timeout_ms=1000)
    sqls = [sql for sql, _ in cursor.executed]
    assert sqls.count("SELECT @@session.max_execution_time") == 1


def test_non_select_statement_gets_no_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    """WITH/SHOW и прочие не-SELECT запросы не получают подсказку и не падают."""
    conn, cursor = _make_mock_conn()
    adapter = _adapter(monkeypatch, conn)

    adapter.select("WITH t AS (SELECT 1 AS x) SELECT * FROM t", timeout_ms=2000)
    sqls = [sql for sql, _ in cursor.executed]
    assert "WITH t AS (SELECT 1 AS x) SELECT * FROM t" in sqls
    assert not any("/*+" in s for s in sqls if s.startswith("WITH"))


def test_execute_never_sets_session_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """DML: SET SESSION MAX_EXECUTION_TIME больше не выполняется (источник ошибки 1193)."""
    conn, cursor = _make_mock_conn()
    adapter = _adapter(monkeypatch, conn)

    adapter.execute("UPDATE users SET name = 'x' WHERE id = 1", timeout_ms=5000)
    sqls = [sql for sql, _ in cursor.executed]
    assert sqls == ["UPDATE users SET name = 'x' WHERE id = 1"]
    assert not any("MAX_EXECUTION_TIME" in s.upper() for s in sqls)
