"""Адаптер IBM Db2 на базе ibm_db и ibm_db_dbi (P1.5)."""

from __future__ import annotations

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


def _import_ibm_db() -> tuple[Any, Any]:
    try:
        import ibm_db
        import ibm_db_dbi
    except ImportError as exc:
        raise UnsupportedDriverError(
            "Драйвер ibm_db не установлен. Установите ibm_db и клиентские библиотеки Db2."
        ) from exc
    return ibm_db, ibm_db_dbi


def _split_schema_table(table: str) -> tuple[str | None, str]:
    if "." in table:
        schema, name = table.split(".", 1)
        return schema.strip('" ').upper(), name.strip('" ').upper()
    return None, table.strip('" ').upper()


class Db2Adapter(ConnectionAdapter):
    """Адаптер для IBM Db2 через ibm_db / ibm_db_dbi."""

    kind = "db2"

    def __init__(self, config: ConnectionConfig) -> None:
        super().__init__(config)
        self._raw_conn: Any = None
        self._conn: Any = None

    @property
    def is_connected(self) -> bool:
        return self._conn is not None

    def _build_dsn(self) -> str:
        params = self.config.params or {}
        host = self.config.host or "127.0.0.1"
        port = int(self.config.port or 50000)
        protocol = params.get("protocol", "TCPIP")
        parts = [
            f"DATABASE={self.config.database}",
            f"HOSTNAME={host}",
            f"PORT={port}",
            f"PROTOCOL={protocol}",
            f"CONNECTTIMEOUT={int(max(1, self.config.connect_timeout))}",
        ]
        if self.config.username:
            parts.append(f"UID={self.config.username}")
        if self.config.password:
            parts.append(f"PWD={self.config.password}")
        if params.get("security"):
            parts.append(f"SECURITY={params['security']}")
        return ";".join(parts) + ";"

    def _require_conn(self) -> Any:
        if self._conn is None:
            self.connect()
        return self._conn

    def connect(self) -> None:
        if self._conn is not None:
            return
        ibm_db, ibm_db_dbi = _import_ibm_db()
        try:
            raw_conn = ibm_db.connect(self._build_dsn(), "", "")
            ibm_db.autocommit(raw_conn, ibm_db.SQL_AUTOCOMMIT_ON)
            self._raw_conn = raw_conn
            self._conn = ibm_db_dbi.Connection(raw_conn)
            self._in_transaction = False
        except Exception as exc:
            raise ConnectionFailedError(f"Ошибка подключения к IBM Db2: {exc}") from exc

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            finally:
                self._conn = None
                self._raw_conn = None
                self._in_transaction = False

    def ping(self) -> bool:
        if self._conn is None:
            return False
        try:
            cur = self._conn.cursor()
            try:
                cur.execute("SELECT 1 FROM SYSIBM.SYSDUMMY1")
                cur.fetchone()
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
                cur.execute("SELECT SERVICE_LEVEL FROM TABLE(SYSPROC.ENV_GET_INST_INFO()) AS T")
                row = cur.fetchone()
            finally:
                cur.close()
            latency_ms = int((monotonic() - started) * 1000)
            return TestConnectionResult(
                ok=True,
                latency_ms=latency_ms,
                server_version=str(row[0]).strip() if row and row[0] else "IBM Db2",
            )
        except Exception as exc:
            latency_ms = int((monotonic() - started) * 1000)
            return TestConnectionResult(ok=False, latency_ms=latency_ms, error=str(exc))
        finally:
            if not was_connected:
                self.close()

    def list_databases(self) -> list[str]:
        self._require_conn()
        if self.config.database:
            return [self.config.database]
        return []

    def list_tables(self, database: str | None = None) -> list[TableInfo]:
        conn = self._require_conn()
        sql = (
            "SELECT TABNAME, TABSCHEMA, TYPE "
            "FROM SYSCAT.TABLES "
            "WHERE TYPE IN ('T', 'V') AND TABSCHEMA NOT LIKE 'SYS%' "
        )
        params: tuple[Any, ...] = ()
        if database and database != self.config.database:
            sql += "AND TABSCHEMA = ? "
            params = (database.upper(),)
        sql += "ORDER BY TABSCHEMA, TABNAME"
        try:
            cur = conn.cursor()
            try:
                if params:
                    cur.execute(sql, params)
                else:
                    cur.execute(sql)
                rows = cur.fetchall()
            finally:
                cur.close()
            return [
                TableInfo(
                    name=str(row[0]).strip(),
                    schema=str(row[1]).strip(),
                    table_type="view" if str(row[2]).strip().upper() == "V" else "table",
                )
                for row in rows
            ]
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка получения списка таблиц IBM Db2: {exc}") from exc

    def list_columns(self, table: str, database: str | None = None) -> list[ColumnInfo]:
        conn = self._require_conn()
        schema, table_name = _split_schema_table(table)
        target_schema = schema or (
            database.upper() if database and database != self.config.database else None
        )
        schema_clause = "AND TABSCHEMA = ? " if target_schema else ""
        sql = (
            "SELECT COLNAME, TYPENAME, NULLS, KEYSEQ, DEFAULT, LENGTH "
            "FROM SYSCAT.COLUMNS "
            f"WHERE TABNAME = ? {schema_clause}"
            "ORDER BY COLNO"
        )
        params: tuple[Any, ...] = (table_name, target_schema) if target_schema else (table_name,)
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql, params)
                rows = cur.fetchall()
            finally:
                cur.close()
            return [
                ColumnInfo(
                    name=str(row[0]).strip(),
                    data_type=str(row[1]).strip(),
                    nullable=str(row[2]).strip().upper() == "Y",
                    primary_key=row[3] is not None and int(row[3]) > 0,
                    default=str(row[4]).strip() if row[4] is not None else None,
                    max_length=int(row[5]) if row[5] is not None else None,
                )
                for row in rows
            ]
        except Exception as exc:
            raise QueryExecutionError(
                f"Ошибка получения колонок таблицы {table} в IBM Db2: {exc}"
            ) from exc

    def get_indexes(self, table: str, database: str | None = None) -> list[IndexInfo]:
        conn = self._require_conn()
        schema, table_name = _split_schema_table(table)
        target_schema = schema or (
            database.upper() if database and database != self.config.database else None
        )
        schema_clause = "AND i.TABSCHEMA = ? " if target_schema else ""
        sql = (
            "SELECT i.INDNAME, ic.COLNAME, i.UNIQUERULE "
            "FROM SYSCAT.INDEXES i "
            "INNER JOIN SYSCAT.INDEXCOLUSE ic "
            "ON ic.INDSCHEMA = i.INDSCHEMA AND ic.INDNAME = i.INDNAME "
            f"WHERE i.TABNAME = ? {schema_clause}"
            "ORDER BY i.INDNAME, ic.COLSEQ"
        )
        params: tuple[Any, ...] = (table_name, target_schema) if target_schema else (table_name,)
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql, params)
                rows = cur.fetchall()
            finally:
                cur.close()
            grouped: dict[str, dict[str, Any]] = {}
            for idx_name, col_name, unique_rule in rows:
                rule = str(unique_rule).strip().upper()
                key = str(idx_name).strip()
                entry = grouped.setdefault(
                    key,
                    {
                        "columns": [],
                        "unique": rule in {"U", "P"},
                        "primary": rule == "P",
                    },
                )
                entry["columns"].append(str(col_name).strip())
            return [
                IndexInfo(
                    name=name,
                    columns=info["columns"],
                    unique=info["unique"],
                    primary=info["primary"],
                )
                for name, info in grouped.items()
            ]
        except Exception as exc:
            raise QueryExecutionError(
                f"Ошибка получения индексов таблицы {table} в IBM Db2: {exc}"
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
        try:
            cur = conn.cursor()
            try:
                if params:
                    cur.execute(sql, tuple(params))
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
            raise QueryExecutionError(f"Ошибка выполнения SELECT в IBM Db2: {exc}") from exc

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
            cur = conn.cursor()
            try:
                if params:
                    cur.execute(sql, tuple(params))
                else:
                    cur.execute(sql)
                row_count = cur.rowcount if cur.rowcount and cur.rowcount >= 0 else 0
            finally:
                cur.close()
            duration_ms = int((monotonic() - started) * 1000)
            return ExecuteResult(row_count=row_count, duration_ms=duration_ms)
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка выполнения SQL в IBM Db2: {exc}") from exc

    def execute_script(
        self,
        script: str,
        timeout_ms: int | None = None,
    ) -> list[ExecuteResult]:
        self._ensure_writable()
        statements = _split_sql_statements(script)
        return [self.execute(stmt, timeout_ms=timeout_ms) for stmt in statements]

    def begin(self) -> None:
        self._require_conn()
        ibm_db, _ = _import_ibm_db()
        try:
            ibm_db.autocommit(self._raw_conn, ibm_db.SQL_AUTOCOMMIT_OFF)
            self._in_transaction = True
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка начала транзакции IBM Db2: {exc}") from exc

    def commit(self) -> None:
        conn = self._require_conn()
        ibm_db, _ = _import_ibm_db()
        try:
            conn.commit()
            ibm_db.autocommit(self._raw_conn, ibm_db.SQL_AUTOCOMMIT_ON)
            self._in_transaction = False
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка фиксации транзакции IBM Db2: {exc}") from exc

    def rollback(self) -> None:
        conn = self._require_conn()
        ibm_db, _ = _import_ibm_db()
        try:
            conn.rollback()
            ibm_db.autocommit(self._raw_conn, ibm_db.SQL_AUTOCOMMIT_ON)
            self._in_transaction = False
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка отката транзакции IBM Db2: {exc}") from exc


register_adapter("db2", Db2Adapter)
