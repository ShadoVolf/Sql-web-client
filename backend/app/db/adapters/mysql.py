"""Адаптер MySQL на базе PyMySQL (P1.3)."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from time import monotonic
from typing import Any

import pymysql

from app.db.adapters.base import (
    ColumnInfo,
    ConnectionAdapter,
    ConnectionConfig,
    ConnectionFailedError,
    ExecuteResult,
    IndexInfo,
    QueryExecutionError,
    QueryResult,
    TableInfo,
    TestConnectionResult,
    register_adapter,
)
from app.db.adapters.sqlite import _split_sql_statements

logger = logging.getLogger(__name__)

# SELECT (опционально с ведущими пробелами) для подстановки подсказки оптимизатора
_SELECT_HINT_RE = re.compile(r"^\s*SELECT\b", re.IGNORECASE)

# PyMySQL подставляет параметры сам: cur.execute() выполняет query % args, и
# одиночный % вне плейсхолдера рвет подстановку с ValueError «stray %» /
# «unsupported format character». В текст запроса % попадает из имен объектов
# БД: колонка «Доля %» в SELECT-списке страницы строк (POST /api/connections/
# {id}/rows) падала в mogrify, хотя COUNT(*) с теми же фильтрами проходил -
# в count-запросе имен колонок нет. Литеральные % удваиваются (после
# подстановки %% снова дает %), плейсхолдеры не трогаются: %s для
# последовательностей и %(имя)s для словарей.
_STRAY_PERCENT_SEQ_RE = re.compile(r"%(?![s%])")
_STRAY_PERCENT_DICT_RE = re.compile(r"%(?![s%(])")


def _pyformat_safe_sql(sql: str, params: Sequence[Any] | dict[str, Any] | None) -> str:
    """Экранирует литеральные % в SQL перед подстановкой параметров PyMySQL.

    Вызывается только для запросов с параметрами: при params=None PyMySQL
    текст запроса не форматирует (SQL-консоль передает % как есть), и
    удвоение сломало бы такие запросы. Плейсхолдеры защищены негативным
    просмотром: после подстановки параметров литеральный % восстанавливается.
    """
    if params is None:
        return sql
    pattern = _STRAY_PERCENT_DICT_RE if isinstance(params, dict) else _STRAY_PERCENT_SEQ_RE
    return pattern.sub("%%", sql)


class MySQLAdapter(ConnectionAdapter):
    """Адаптер для серверов MySQL / MariaDB через PyMySQL."""

    kind = "mysql"

    def __init__(self, config: ConnectionConfig) -> None:
        super().__init__(config)
        self._conn: pymysql.connections.Connection | None = None
        self._thread_id: int | None = None
        # None = еще не проверяли; True/False после первой проверки подключения
        self._max_exec_supported: bool | None = None

    @property
    def is_connected(self) -> bool:
        return self._conn is not None and bool(getattr(self._conn, "open", True))

    def _connect_kwargs(self) -> dict[str, Any]:
        params = self.config.params or {}
        query_timeout = max(1, int(self.config.query_timeout))
        kwargs: dict[str, Any] = {
            "host": self.config.host or "127.0.0.1",
            "port": int(self.config.port or 3306),
            "user": self.config.username or "",
            "password": self.config.password or "",
            "charset": params.get("charset", "utf8mb4"),
            "connect_timeout": int(max(1, self.config.connect_timeout)),
            "read_timeout": int(params.get("read_timeout", query_timeout)),
            "write_timeout": int(params.get("write_timeout", query_timeout)),
            "autocommit": True,
        }
        if self.config.database:
            kwargs["database"] = self.config.database
        if params.get("ssl"):
            kwargs["ssl"] = params["ssl"]
        return kwargs

    def _require_conn(self) -> pymysql.connections.Connection:
        if not self.is_connected:
            self.connect()
        assert self._conn is not None
        return self._conn

    def _detect_max_execution_time(self) -> bool:
        """Проверяет, знает ли сервер системную переменную max_execution_time.

        Переменная появилась только в MySQL 5.7.8; MariaDB ее не имеет вовсе
        (там есть max_statement_time с другой семантикой). Попытка SET SESSION
        MAX_EXECUTION_TIME на таких серверах дает ошибку 1193
        "Unknown system variable 'MAX_EXECUTION_TIME'", ломая каждый SELECT.
        Результат кешируется на время жизни подключения.
        """
        if self._max_exec_supported is not None:
            return self._max_exec_supported
        conn = self._require_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT @@session.max_execution_time")
                cur.fetchone()
            self._max_exec_supported = True
        except pymysql.MySQLError:
            self._max_exec_supported = False
            logger.debug(
                "MySQL: сервер не поддерживает max_execution_time "
                "(MariaDB или MySQL < 5.7.8) - лимит времени запроса не устанавливается"
            )
        return self._max_exec_supported

    def _prepare_select_sql(self, sql: str, timeout_ms: int | None) -> str:
        """Возвращает SQL SELECT с по-запросным лимитом времени без ошибок 1193.

        Если сервер поддерживает max_execution_time, к SELECT добавляется
        подсказка оптимизатора /*+ MAX_EXECUTION_TIME(ms) */: она действует
        только на этот запрос и не изменяет сессию (пул подключений).
        Если не поддерживает (MariaDB, старые MySQL) или запрос не начинается
        с SELECT (WITH/SHOW и т.п.), SQL возвращается без изменений: сервер
        ограничит время по собственным настройкам, клиент не падает.
        """
        if not timeout_ms or timeout_ms <= 0:
            return sql
        if not self._detect_max_execution_time():
            return sql
        match = _SELECT_HINT_RE.match(sql)
        if not match:
            return sql
        pos = match.end()
        return f"{sql[:pos]} /*+ MAX_EXECUTION_TIME({int(timeout_ms)}) */{sql[pos:]}"

    def connect(self) -> None:
        if self.is_connected:
            return
        try:
            conn = pymysql.connect(**self._connect_kwargs())
            self._conn = conn
            self._thread_id = conn.thread_id() if hasattr(conn, "thread_id") else None
            self._in_transaction = False
        except pymysql.MySQLError as exc:
            raise ConnectionFailedError(f"Ошибка подключения к MySQL: {exc}") from exc

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except pymysql.MySQLError:
                pass
            finally:
                self._conn = None
                self._thread_id = None
                self._in_transaction = False

    def ping(self) -> bool:
        if not self.is_connected:
            return False
        assert self._conn is not None
        try:
            self._conn.ping(reconnect=False)
            return True
        except pymysql.MySQLError:
            return False

    def test_connection(self) -> TestConnectionResult:
        started = monotonic()
        was_connected = self.is_connected
        try:
            conn = self._require_conn()
            with conn.cursor() as cur:
                cur.execute("SELECT VERSION()")
                row = cur.fetchone()
            latency_ms = int((monotonic() - started) * 1000)
            return TestConnectionResult(
                ok=True,
                latency_ms=latency_ms,
                server_version=f"MySQL {row[0]}" if row else "MySQL",
            )
        except Exception as exc:
            latency_ms = int((monotonic() - started) * 1000)
            return TestConnectionResult(ok=False, latency_ms=latency_ms, error=str(exc))
        finally:
            if not was_connected:
                self.close()

    def list_databases(self) -> list[str]:
        conn = self._require_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA ORDER BY SCHEMA_NAME"
                )
                return [row[0] for row in cur.fetchall()]
        except pymysql.MySQLError as exc:
            raise QueryExecutionError(f"Ошибка получения списка баз MySQL: {exc}") from exc

    def list_tables(self, database: str | None = None) -> list[TableInfo]:
        conn = self._require_conn()
        target_db = database or self.config.database
        try:
            with conn.cursor() as cur:
                if target_db:
                    cur.execute(
                        "SELECT TABLE_NAME, TABLE_SCHEMA, TABLE_TYPE "
                        "FROM information_schema.TABLES "
                        "WHERE TABLE_SCHEMA = %s ORDER BY TABLE_NAME",
                        (target_db,),
                    )
                else:
                    cur.execute(
                        "SELECT TABLE_NAME, TABLE_SCHEMA, TABLE_TYPE "
                        "FROM information_schema.TABLES "
                        "WHERE TABLE_SCHEMA = DATABASE() ORDER BY TABLE_NAME"
                    )
                rows = cur.fetchall()
            return [
                TableInfo(
                    name=row[0],
                    schema=row[1],
                    table_type="view" if "VIEW" in str(row[2]).upper() else "table",
                )
                for row in rows
            ]
        except pymysql.MySQLError as exc:
            raise QueryExecutionError(f"Ошибка получения списка таблиц MySQL: {exc}") from exc

    def list_columns(self, table: str, database: str | None = None) -> list[ColumnInfo]:
        conn = self._require_conn()
        target_db = database or self.config.database
        try:
            with conn.cursor() as cur:
                if target_db:
                    cur.execute(
                        "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY, "
                        "COLUMN_DEFAULT, CHARACTER_MAXIMUM_LENGTH "
                        "FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
                        "ORDER BY ORDINAL_POSITION",
                        (target_db, table),
                    )
                else:
                    cur.execute(
                        "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY, "
                        "COLUMN_DEFAULT, CHARACTER_MAXIMUM_LENGTH "
                        "FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
                        "ORDER BY ORDINAL_POSITION",
                        (table,),
                    )
                rows = cur.fetchall()
            return [
                ColumnInfo(
                    name=row[0],
                    data_type=str(row[1]),
                    nullable=str(row[2]).upper() == "YES",
                    primary_key=str(row[3]).upper() == "PRI",
                    default=str(row[4]) if row[4] is not None else None,
                    max_length=int(row[5]) if row[5] is not None else None,
                )
                for row in rows
            ]
        except pymysql.MySQLError as exc:
            raise QueryExecutionError(f"Ошибка получения колонок таблицы {table}: {exc}") from exc

    def get_indexes(self, table: str, database: str | None = None) -> list[IndexInfo]:
        conn = self._require_conn()
        target_db = database or self.config.database
        try:
            with conn.cursor() as cur:
                if target_db:
                    cur.execute(
                        "SELECT INDEX_NAME, COLUMN_NAME, NON_UNIQUE "
                        "FROM information_schema.STATISTICS "
                        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
                        "ORDER BY INDEX_NAME, SEQ_IN_INDEX",
                        (target_db, table),
                    )
                else:
                    cur.execute(
                        "SELECT INDEX_NAME, COLUMN_NAME, NON_UNIQUE "
                        "FROM information_schema.STATISTICS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
                        "ORDER BY INDEX_NAME, SEQ_IN_INDEX",
                        (table,),
                    )
                rows = cur.fetchall()

            grouped: dict[str, dict[str, Any]] = {}
            for idx_name, col_name, non_unique in rows:
                entry = grouped.setdefault(
                    idx_name,
                    {
                        "columns": [],
                        "unique": not bool(non_unique),
                        "primary": idx_name == "PRIMARY",
                    },
                )
                if col_name:
                    entry["columns"].append(col_name)

            return [
                IndexInfo(
                    name=idx_name,
                    columns=info["columns"],
                    unique=info["unique"],
                    primary=info["primary"],
                )
                for idx_name, info in grouped.items()
            ]
        except pymysql.MySQLError as exc:
            raise QueryExecutionError(f"Ошибка получения индексов таблицы {table}: {exc}") from exc

    def select(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        limit: int | None = None,
        timeout_ms: int | None = None,
    ) -> QueryResult:
        conn = self._require_conn()
        started = monotonic()
        try:
            with conn.cursor() as cur:
                exec_sql = self._prepare_select_sql(sql, timeout_ms)
                cur.execute(_pyformat_safe_sql(exec_sql, params), params)
                columns = [desc[0] for desc in (cur.description or ())]
                truncated = False
                if limit is not None and limit >= 0:
                    fetched = list(cur.fetchmany(limit + 1))
                    if len(fetched) > limit:
                        truncated = True
                        fetched = fetched[:limit]
                else:
                    fetched = list(cur.fetchall())
                rows = [list(row) for row in fetched]
            duration_ms = int((monotonic() - started) * 1000)
            return QueryResult(
                columns=columns,
                rows=rows,
                row_count=len(rows),
                duration_ms=duration_ms,
                truncated=truncated,
            )
        except pymysql.MySQLError as exc:
            raise QueryExecutionError(f"Ошибка выполнения SELECT в MySQL: {exc}") from exc

    def execute(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        timeout_ms: int | None = None,
    ) -> ExecuteResult:
        self._ensure_writable()
        conn = self._require_conn()
        started = monotonic()
        try:
            with conn.cursor() as cur:
                # Лимит max_execution_time в MySQL действует только на SELECT,
                # поэтому для DML он не устанавливается: SET SESSION на серверах
                # без переменной (MariaDB, MySQL < 5.7.8) давал ошибку 1193,
                # а на поддерживающих серверах неограниченно "залипал" бы в
                # соединении пула.
                affected = cur.execute(_pyformat_safe_sql(sql, params), params)
            duration_ms = int((monotonic() - started) * 1000)
            return ExecuteResult(row_count=max(0, int(affected or 0)), duration_ms=duration_ms)
        except pymysql.MySQLError as exc:
            raise QueryExecutionError(f"Ошибка выполнения SQL в MySQL: {exc}") from exc

    def execute_script(
        self,
        script: str,
        timeout_ms: int | None = None,
    ) -> list[ExecuteResult]:
        self._ensure_writable()
        statements = _split_sql_statements(script)
        return [self.execute(stmt, timeout_ms=timeout_ms) for stmt in statements]

    def begin(self) -> None:
        conn = self._require_conn()
        try:
            conn.autocommit(False)
            conn.begin()
            self._in_transaction = True
        except pymysql.MySQLError as exc:
            raise QueryExecutionError(f"Ошибка начала транзакции MySQL: {exc}") from exc

    def commit(self) -> None:
        conn = self._require_conn()
        try:
            conn.commit()
            conn.autocommit(True)
            self._in_transaction = False
        except pymysql.MySQLError as exc:
            raise QueryExecutionError(f"Ошибка фиксации транзакции MySQL: {exc}") from exc

    def rollback(self) -> None:
        conn = self._require_conn()
        try:
            conn.rollback()
            conn.autocommit(True)
            self._in_transaction = False
        except pymysql.MySQLError as exc:
            raise QueryExecutionError(f"Ошибка отката транзакции MySQL: {exc}") from exc

    def cancel(self) -> bool:
        if not self._thread_id:
            return False
        try:
            ctrl = pymysql.connect(**self._connect_kwargs())
            try:
                with ctrl.cursor() as cur:
                    cur.execute(f"KILL QUERY {int(self._thread_id)}")
                return True
            finally:
                ctrl.close()
        except pymysql.MySQLError:
            return False


register_adapter("mysql", MySQLAdapter)
