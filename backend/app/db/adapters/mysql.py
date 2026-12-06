"""Адаптер MySQL на базе PyMySQL (P1.3)."""

from __future__ import annotations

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


class MySQLAdapter(ConnectionAdapter):
    """Адаптер для серверов MySQL / MariaDB через PyMySQL."""

    kind = "mysql"

    def __init__(self, config: ConnectionConfig) -> None:
        super().__init__(config)
        self._conn: pymysql.connections.Connection | None = None
        self._thread_id: int | None = None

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
                if timeout_ms and timeout_ms > 0:
                    cur.execute(f"SET SESSION MAX_EXECUTION_TIME = {int(timeout_ms)}")
                cur.execute(sql, params)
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
                if timeout_ms and timeout_ms > 0:
                    cur.execute(f"SET SESSION MAX_EXECUTION_TIME = {int(timeout_ms)}")
                affected = cur.execute(sql, params)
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
