"""Адаптер Microsoft SQL Server на базе pyodbc + ODBC Driver 18 (P1.4)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from time import monotonic
from typing import Any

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
    UnsupportedDriverError,
    register_adapter,
)
from app.db.adapters.sqlite import _split_sql_statements


def _import_pyodbc() -> Any:
    try:
        import pyodbc
    except ImportError as exc:
        raise UnsupportedDriverError(
            "Драйвер pyodbc не установлен. Установите pyodbc и Microsoft ODBC Driver 18."
        ) from exc
    return pyodbc


def _quote_bracket(ident: str) -> str:
    return "[" + ident.replace("]", "]]") + "]"


def _split_schema_table(table: str) -> tuple[str | None, str]:
    if "." in table:
        schema, name = table.split(".", 1)
        return schema.strip("[] "), name.strip("[] ")
    return None, table.strip("[] ")


def _split_mssql_batches(script: str) -> list[str]:
    """Разбивает T-SQL сценарий по разделителю пакетов GO и точкам с запятой."""
    batches = re.split(r"^\s*GO\s*$", script, flags=re.IGNORECASE | re.MULTILINE)
    statements: list[str] = []
    for batch in batches:
        for stmt in _split_sql_statements(batch):
            if stmt.strip():
                statements.append(stmt)
    return statements


class MSSQLAdapter(ConnectionAdapter):
    """Адаптер для Microsoft SQL Server через pyodbc."""

    kind = "mssql"

    def __init__(self, config: ConnectionConfig) -> None:
        super().__init__(config)
        self._conn: Any = None
        self._active_cursor: Any = None

    @property
    def is_connected(self) -> bool:
        return self._conn is not None

    def _build_conn_str(self) -> str:
        params = self.config.params or {}
        driver = params.get("driver", "ODBC Driver 18 for SQL Server")
        host = self.config.host or "127.0.0.1"
        port = int(self.config.port or 1433)
        server = f"{host},{port}"
        encrypt = params.get("encrypt", "yes")
        trust_cert = params.get("trust_server_certificate", "yes")
        parts = [
            f"DRIVER={{{driver}}}",
            f"SERVER={server}",
            f"Encrypt={encrypt}",
            f"TrustServerCertificate={trust_cert}",
        ]
        if self.config.database:
            parts.append(f"DATABASE={self.config.database}")
        if self.config.username:
            parts.append(f"UID={self.config.username}")
        if self.config.password:
            parts.append(f"PWD={self.config.password}")
        if params.get("trusted_connection"):
            parts.append("Trusted_Connection=yes")
        return ";".join(parts)

    def _require_conn(self) -> Any:
        if self._conn is None:
            self.connect()
        return self._conn

    def connect(self) -> None:
        if self._conn is not None:
            return
        pyodbc = _import_pyodbc()
        try:
            conn = pyodbc.connect(
                self._build_conn_str(),
                timeout=int(max(1, self.config.connect_timeout)),
                autocommit=True,
            )
            conn.timeout = int(max(0, self.config.query_timeout))
            self._conn = conn
            self._in_transaction = False
        except Exception as exc:
            raise ConnectionFailedError(f"Ошибка подключения к MSSQL: {exc}") from exc

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            finally:
                self._conn = None
                self._active_cursor = None
                self._in_transaction = False

    def ping(self) -> bool:
        if self._conn is None:
            return False
        try:
            cur = self._conn.cursor()
            try:
                cur.execute("SELECT 1").fetchone()
            finally:
                cur.close()
            return True
        except Exception:
            return False

    def test_connection(self) -> TestConnectionResult:
        started = monotonic()
        was_connected = self.is_connected
        try:
            conn = self._require_conn()
            cur = conn.cursor()
            try:
                cur.execute("SELECT @@VERSION")
                row = cur.fetchone()
            finally:
                cur.close()
            latency_ms = int((monotonic() - started) * 1000)
            version_line = str(row[0]).splitlines()[0].strip() if row and row[0] else "MSSQL"
            return TestConnectionResult(ok=True, latency_ms=latency_ms, server_version=version_line)
        except Exception as exc:
            latency_ms = int((monotonic() - started) * 1000)
            return TestConnectionResult(ok=False, latency_ms=latency_ms, error=str(exc))
        finally:
            if not was_connected:
                self.close()

    def list_databases(self) -> list[str]:
        conn = self._require_conn()
        try:
            cur = conn.cursor()
            try:
                cur.execute("SELECT name FROM sys.databases ORDER BY name")
                return [row[0] for row in cur.fetchall()]
            finally:
                cur.close()
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка получения списка баз MSSQL: {exc}") from exc

    def list_tables(self, database: str | None = None) -> list[TableInfo]:
        conn = self._require_conn()
        prefix = f"{_quote_bracket(database)}." if database else ""
        sql = (
            f"SELECT TABLE_NAME, TABLE_SCHEMA, TABLE_TYPE "
            f"FROM {prefix}INFORMATION_SCHEMA.TABLES "
            "ORDER BY TABLE_SCHEMA, TABLE_NAME"
        )
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql)
                rows = cur.fetchall()
            finally:
                cur.close()
            return [
                TableInfo(
                    name=row[0],
                    schema=row[1],
                    table_type="view" if "VIEW" in str(row[2]).upper() else "table",
                )
                for row in rows
            ]
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка получения списка таблиц MSSQL: {exc}") from exc

    def list_columns(self, table: str, database: str | None = None) -> list[ColumnInfo]:
        conn = self._require_conn()
        schema, table_name = _split_schema_table(table)
        prefix = f"{_quote_bracket(database)}." if database else ""
        schema_filter = "AND c.TABLE_SCHEMA = ? " if schema else ""
        sql = (
            "SELECT c.COLUMN_NAME, c.DATA_TYPE, c.IS_NULLABLE, "
            "CASE WHEN kcu.COLUMN_NAME IS NOT NULL THEN 1 ELSE 0 END AS is_pk, "
            "c.COLUMN_DEFAULT, c.CHARACTER_MAXIMUM_LENGTH "
            f"FROM {prefix}INFORMATION_SCHEMA.COLUMNS c "
            f"LEFT JOIN {prefix}INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc "
            "ON tc.TABLE_SCHEMA = c.TABLE_SCHEMA AND tc.TABLE_NAME = c.TABLE_NAME "
            "AND tc.CONSTRAINT_TYPE = 'PRIMARY KEY' "
            f"LEFT JOIN {prefix}INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu "
            "ON kcu.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
            "AND kcu.TABLE_SCHEMA = tc.TABLE_SCHEMA "
            "AND kcu.COLUMN_NAME = c.COLUMN_NAME "
            f"WHERE c.TABLE_NAME = ? {schema_filter}"
            "ORDER BY c.ORDINAL_POSITION"
        )
        params: tuple[Any, ...] = (table_name, schema) if schema else (table_name,)
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql, params)
                rows = cur.fetchall()
            finally:
                cur.close()
            return [
                ColumnInfo(
                    name=row[0],
                    data_type=str(row[1]),
                    nullable=str(row[2]).upper() == "YES",
                    primary_key=bool(row[3]),
                    default=str(row[4]) if row[4] is not None else None,
                    max_length=int(row[5]) if row[5] is not None else None,
                )
                for row in rows
            ]
        except Exception as exc:
            raise QueryExecutionError(
                f"Ошибка получения колонок таблицы {table} в MSSQL: {exc}"
            ) from exc

    def get_indexes(self, table: str, database: str | None = None) -> list[IndexInfo]:
        conn = self._require_conn()
        schema, table_name = _split_schema_table(table)
        prefix = f"{_quote_bracket(database)}." if database else ""
        schema_filter = "AND s.name = ? " if schema else ""
        sql = (
            "SELECT i.name, c.name, i.is_unique, i.is_primary_key "
            f"FROM {prefix}sys.indexes i "
            f"INNER JOIN {prefix}sys.tables t ON t.object_id = i.object_id "
            f"INNER JOIN {prefix}sys.schemas s ON s.schema_id = t.schema_id "
            f"INNER JOIN {prefix}sys.index_columns ic "
            "ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
            f"INNER JOIN {prefix}sys.columns c "
            "ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
            f"WHERE t.name = ? AND i.name IS NOT NULL {schema_filter}"
            "ORDER BY i.name, ic.key_ordinal"
        )
        params: tuple[Any, ...] = (table_name, schema) if schema else (table_name,)
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql, params)
                rows = cur.fetchall()
            finally:
                cur.close()
            grouped: dict[str, dict[str, Any]] = {}
            for idx_name, col_name, is_unique, is_pk in rows:
                entry = grouped.setdefault(
                    idx_name,
                    {"columns": [], "unique": bool(is_unique), "primary": bool(is_pk)},
                )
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
        except Exception as exc:
            raise QueryExecutionError(
                f"Ошибка получения индексов таблицы {table} в MSSQL: {exc}"
            ) from exc

    def select(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        limit: int | None = None,
        timeout_ms: int | None = None,
    ) -> QueryResult:
        conn = self._require_conn()
        started = monotonic()
        old_timeout = getattr(conn, "timeout", 0)
        if timeout_ms and timeout_ms > 0:
            conn.timeout = max(1, int(timeout_ms / 1000))
        try:
            cur = conn.cursor()
            self._active_cursor = cur
            try:
                if params:
                    cur.execute(sql, params)
                else:
                    cur.execute(sql)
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
            finally:
                self._active_cursor = None
                cur.close()
            duration_ms = int((monotonic() - started) * 1000)
            return QueryResult(
                columns=columns,
                rows=rows,
                row_count=len(rows),
                duration_ms=duration_ms,
                truncated=truncated,
            )
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка выполнения SELECT в MSSQL: {exc}") from exc
        finally:
            conn.timeout = old_timeout

    def execute(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        timeout_ms: int | None = None,
    ) -> ExecuteResult:
        self._ensure_writable()
        conn = self._require_conn()
        started = monotonic()
        old_timeout = getattr(conn, "timeout", 0)
        if timeout_ms and timeout_ms > 0:
            conn.timeout = max(1, int(timeout_ms / 1000))
        try:
            cur = conn.cursor()
            self._active_cursor = cur
            try:
                if params:
                    cur.execute(sql, params)
                else:
                    cur.execute(sql)
                row_count = cur.rowcount if cur.rowcount and cur.rowcount >= 0 else 0
            finally:
                self._active_cursor = None
                cur.close()
            duration_ms = int((monotonic() - started) * 1000)
            return ExecuteResult(row_count=row_count, duration_ms=duration_ms)
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка выполнения SQL в MSSQL: {exc}") from exc
        finally:
            conn.timeout = old_timeout

    def execute_script(
        self,
        script: str,
        timeout_ms: int | None = None,
    ) -> list[ExecuteResult]:
        self._ensure_writable()
        statements = _split_mssql_batches(script)
        return [self.execute(stmt, timeout_ms=timeout_ms) for stmt in statements]

    def begin(self) -> None:
        conn = self._require_conn()
        try:
            conn.autocommit = False
            self._in_transaction = True
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка начала транзакции MSSQL: {exc}") from exc

    def commit(self) -> None:
        conn = self._require_conn()
        try:
            conn.commit()
            conn.autocommit = True
            self._in_transaction = False
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка фиксации транзакции MSSQL: {exc}") from exc

    def rollback(self) -> None:
        conn = self._require_conn()
        try:
            conn.rollback()
            conn.autocommit = True
            self._in_transaction = False
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка отката транзакции MSSQL: {exc}") from exc

    def cancel(self) -> bool:
        if self._active_cursor is not None:
            try:
                self._active_cursor.cancel()
                return True
            except Exception:
                return False
        return False


register_adapter("mssql", MSSQLAdapter)
