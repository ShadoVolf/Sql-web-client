"""Адаптер SQLite на базе стандартной библиотеки sqlite3 (P1.2)."""

from __future__ import annotations

import datetime as _dt
import sqlite3
import threading
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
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
    register_adapter,
)

# Режим папки (P11.1): подключение указывает папку, каждый файл БД SQLite
# в ней ATTACH-ится как отдельная база с именем файла (например "base.db").
# Новые файлы, появившиеся в папке, подхватываются при list_databases().
SQLITE_FOLDER_EXTENSIONS = {".db", ".sqlite", ".sqlite3", ".db3"}


def scan_sqlite_folder(folder: Path) -> list[Path]:
    """Отсортированный список файлов БД SQLite в папке (P11.1)."""
    items = [
        entry
        for entry in folder.iterdir()
        if entry.is_file() and entry.suffix.lower() in SQLITE_FOLDER_EXTENSIONS
    ]
    items.sort(key=lambda p: p.name.lower())
    return items


# P9.6: параметры типа Decimal/date/datetime приходят из адаптеров других СУБД
# (NUMERIC -> Decimal, DATETIME/DATE -> datetime/date) при синхронизации и
# пакетной записи; стандартная привязка sqlite3 их не принимает (в Python 3.12
# встроенные адаптеры даты удалены). Приводим к аффинности NUMERIC/TEXT сами.
sqlite3.register_adapter(Decimal, float)
sqlite3.register_adapter(_dt.date, lambda value: value.isoformat())
sqlite3.register_adapter(_dt.datetime, lambda value: value.isoformat(sep=" "))


def _unicode_lower(value: Any) -> str | None:
    if value is None:
        return None
    return str(value).lower()


def _unicode_upper(value: Any) -> str | None:
    if value is None:
        return None
    return str(value).upper()


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _split_sql_statements(script: str) -> list[str]:
    """Разбивает SQL-сценарий на отдельные операторы с учетом строк и комментариев."""
    statements: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False
    i = 0
    length = len(script)

    while i < length:
        ch = script[i]
        nxt = script[i + 1] if i + 1 < length else ""

        if in_line_comment:
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if in_block_comment:
            buf.append(ch)
            if ch == "*" and nxt == "/":
                buf.append(nxt)
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue

        if in_single:
            buf.append(ch)
            if ch == "'" and nxt == "'":
                buf.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue

        if in_double:
            buf.append(ch)
            if ch == '"' and nxt == '"':
                buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue

        if ch == "-" and nxt == "-":
            buf.append(ch)
            buf.append(nxt)
            in_line_comment = True
            i += 2
            continue

        if ch == "/" and nxt == "*":
            buf.append(ch)
            buf.append(nxt)
            in_block_comment = True
            i += 2
            continue

        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue

        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue

        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf.clear()
            i += 1
            continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


class SQLiteAdapter(ConnectionAdapter):
    """Адаптер для локальных файлов SQLite, ":memory:" и папок с файлами БД (P11.1).

    Режим папки: в params передается folder_path (или file_path указывает на
    каталог). Каждый файл .db/.sqlite/.sqlite3/.db3 из папки ATTACH-ится как
    отдельная база с именем файла, поэтому дерево метаданных показывает файлы
    как базы данных, а синхронизация и SQL-запросы работают с квалифицированными
    именами "файл"."таблица" без изменений в остальном коде.
    """

    kind = "sqlite"

    def __init__(self, config: ConnectionConfig) -> None:
        super().__init__(config)
        self._conn: sqlite3.Connection | None = None
        self._cancel_event = threading.Event()
        self._folder: Path | None = None
        folder_raw = str(config.params.get("folder_path") or "").strip()
        if folder_raw:
            self._folder = Path(folder_raw)
        else:
            target = (config.file_path or config.database or "").strip()
            if target and target != ":memory:" and not target.startswith("file:"):
                candidate = Path(target)
                if candidate.is_dir():
                    self._folder = candidate

    @property
    def is_folder_mode(self) -> bool:
        """True, если подключение работает с папкой файлов SQLite (P11.1)."""
        return self._folder is not None

    @property
    def is_connected(self) -> bool:
        return self._conn is not None

    def _resolve_target(self) -> str:
        target = (self.config.file_path or self.config.database or "").strip()
        if not target:
            raise ConnectionFailedError(
                "Не указан путь к файлу или папке SQLite (params.file_path / params.folder_path)"
            )
        return target

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.connect()
        assert self._conn is not None
        return self._conn

    def connect(self) -> None:
        if self._conn is not None:
            return
        if self.is_folder_mode:
            self._connect_folder()
            return
        target = self._resolve_target()
        try:
            if target != ":memory:" and not target.startswith("file:"):
                path = Path(target)
                if self.config.read_only:
                    if not path.is_file():
                        raise ConnectionFailedError(f"Файл SQLite не найден: {target}")
                    uri = f"file:{path.resolve().as_posix()}?mode=ro"
                    conn = sqlite3.connect(
                        uri,
                        uri=True,
                        timeout=self.config.connect_timeout,
                        isolation_level=None,
                        check_same_thread=False,
                    )
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    conn = sqlite3.connect(
                        str(path),
                        timeout=self.config.connect_timeout,
                        isolation_level=None,
                        check_same_thread=False,
                    )
            else:
                conn = sqlite3.connect(
                    target,
                    uri=target.startswith("file:"),
                    timeout=self.config.connect_timeout,
                    isolation_level=None,
                    check_same_thread=False,
                )
            conn.execute("PRAGMA foreign_keys = ON")
            conn.create_function("LOWER", 1, _unicode_lower)
            conn.create_function("UPPER", 1, _unicode_upper)
            self._conn = conn
            self._in_transaction = False
        except ConnectionFailedError:
            raise
        except sqlite3.Error as exc:
            raise ConnectionFailedError(f"Ошибка подключения к SQLite: {exc}") from exc

    def _connect_folder(self) -> None:
        """Режим папки: main = :memory:, файлы папки ATTACH-ятся отдельными базами (P11.1)."""
        folder = self._folder
        assert folder is not None
        if not folder.is_dir():
            raise ConnectionFailedError(f"Папка SQLite не найдена: {folder}")
        try:
            conn = sqlite3.connect(
                ":memory:",
                uri=True,
                timeout=self.config.connect_timeout,
                isolation_level=None,
                check_same_thread=False,
            )
            self._conn = conn
            self._in_transaction = False
            conn.execute("PRAGMA foreign_keys = ON")
            conn.create_function("LOWER", 1, _unicode_lower)
            conn.create_function("UPPER", 1, _unicode_upper)
            self._attach_folder_files(conn)
        except sqlite3.Error as exc:
            self._conn = None
            raise ConnectionFailedError(f"Ошибка подключения к папке SQLite: {exc}") from exc

    def _attach_folder_files(self, conn: sqlite3.Connection) -> list[Path]:
        """ATTACH файлов БД из папки; новые файлы подхватываются повторным вызовом (P11.1)."""
        folder = self._folder
        assert folder is not None
        attached_names = {str(row[1]) for row in conn.execute("PRAGMA database_list")}
        files = scan_sqlite_folder(folder)
        for db_file in files:
            if db_file.name in attached_names:
                continue
            if self.config.read_only:
                target: str = f"file:{db_file.resolve().as_posix()}?mode=ro"
            else:
                target = str(db_file)
            quoted_name = '"' + db_file.name.replace('"', '""') + '"'
            try:
                conn.execute(f"ATTACH DATABASE ? AS {quoted_name}", (target,))
            except sqlite3.OperationalError as exc:
                # Файл может быть занят или поврежден: остальные файлы остаются доступны
                if "already attached" in str(exc):
                    continue
                raise QueryExecutionError(
                    f"Не удалось подключить файл SQLite {db_file.name}: {exc}"
                ) from exc
            attached_names.add(db_file.name)
        return files

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None
                self._in_transaction = False

    def ping(self) -> bool:
        if self._conn is None:
            return False
        try:
            self._conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    def test_connection(self) -> TestConnectionResult:
        started = monotonic()
        was_connected = self.is_connected
        try:
            conn = self._require_conn()
            row = conn.execute("SELECT sqlite_version()").fetchone()
            version = f"SQLite {row[0]}" if row else "SQLite"
            if self.is_folder_mode:
                files = self._attach_folder_files(conn)
                version = f"{version} (папка, файлов: {len(files)})"
            latency_ms = int((monotonic() - started) * 1000)
            return TestConnectionResult(
                ok=True,
                latency_ms=latency_ms,
                server_version=version,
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
            if self.is_folder_mode:
                # Подхватываем файлы, появившиеся в папке после подключения (P11.1);
                # удаленные из папки файлы, наоборот, скрываем из списка баз
                self._attach_folder_files(conn)
                attached = {str(row[1]) for row in conn.execute("PRAGMA database_list")}
                return [f.name for f in scan_sqlite_folder(self._folder) if f.name in attached]
            rows = conn.execute("PRAGMA database_list").fetchall()
            return [str(row[1]) for row in rows]
        except sqlite3.Error as exc:
            raise QueryExecutionError(f"Ошибка получения списка баз SQLite: {exc}") from exc

    def list_tables(self, database: str | None = None) -> list[TableInfo]:
        conn = self._require_conn()
        schema = database or "main"
        sql = (
            f"SELECT name, type FROM {_quote_ident(schema)}.sqlite_master "
            "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        )
        try:
            rows = conn.execute(sql).fetchall()
            return [TableInfo(name=row[0], schema=schema, table_type=row[1]) for row in rows]
        except sqlite3.Error as exc:
            raise QueryExecutionError(f"Ошибка получения списка таблиц: {exc}") from exc

    def list_columns(self, table: str, database: str | None = None) -> list[ColumnInfo]:
        conn = self._require_conn()
        schema = database or "main"
        sql = f"PRAGMA {_quote_ident(schema)}.table_info({_quote_ident(table)})"
        try:
            rows = conn.execute(sql).fetchall()
        except sqlite3.Error as exc:
            raise QueryExecutionError(f"Ошибка получения колонок таблицы {table}: {exc}") from exc
        return [
            ColumnInfo(
                name=row[1],
                data_type=row[2] or "TEXT",
                nullable=not bool(row[3]),
                default=str(row[4]) if row[4] is not None else None,
                primary_key=bool(row[5]),
            )
            for row in rows
        ]

    def get_indexes(self, table: str, database: str | None = None) -> list[IndexInfo]:
        conn = self._require_conn()
        schema = database or "main"
        try:
            idx_rows = conn.execute(
                f"PRAGMA {_quote_ident(schema)}.index_list({_quote_ident(table)})"
            ).fetchall()
            indexes: list[IndexInfo] = []
            for idx_row in idx_rows:
                idx_name = idx_row[1]
                is_unique = bool(idx_row[2])
                origin = idx_row[3] if len(idx_row) > 3 else ""
                cols_rows = conn.execute(
                    f"PRAGMA {_quote_ident(schema)}.index_info({_quote_ident(idx_name)})"
                ).fetchall()
                cols = [col_row[2] for col_row in cols_rows if col_row[2] is not None]
                indexes.append(
                    IndexInfo(
                        name=idx_name,
                        columns=cols,
                        unique=is_unique,
                        primary=(origin == "pk"),
                    )
                )
            return indexes
        except sqlite3.Error as exc:
            raise QueryExecutionError(f"Ошибка получения индексов таблицы {table}: {exc}") from exc

    def _run_with_timeout(self, conn: sqlite3.Connection, timeout_ms: int | None, fn: Any) -> Any:
        effective_ms = (
            timeout_ms if timeout_ms is not None else int(self.config.query_timeout * 1000)
        )
        self._cancel_event.clear()
        deadline = monotonic() + (effective_ms / 1000.0) if effective_ms > 0 else None

        def _progress() -> int:
            if self._cancel_event.is_set():
                return 1
            if deadline is not None and monotonic() > deadline:
                return 1
            return 0

        conn.set_progress_handler(_progress, 1000)
        try:
            return fn()
        finally:
            conn.set_progress_handler(None, 0)

    def select(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        limit: int | None = None,
        timeout_ms: int | None = None,
    ) -> QueryResult:
        conn = self._require_conn()
        started = monotonic()

        def _exec() -> QueryResult:
            cursor = conn.execute(sql, params or ())
            columns = [desc[0] for desc in (cursor.description or ())]
            truncated = False
            if limit is not None and limit >= 0:
                fetched = cursor.fetchmany(limit + 1)
                if len(fetched) > limit:
                    truncated = True
                    fetched = fetched[:limit]
            else:
                fetched = cursor.fetchall()
            rows = [list(row) for row in fetched]
            duration_ms = int((monotonic() - started) * 1000)
            return QueryResult(
                columns=columns,
                rows=rows,
                row_count=len(rows),
                duration_ms=duration_ms,
                truncated=truncated,
            )

        try:
            return self._run_with_timeout(conn, timeout_ms, _exec)
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc).lower():
                raise QueryExecutionError(
                    "Выполнение запроса прервано по таймауту или отмене"
                ) from exc
            raise QueryExecutionError(f"Ошибка выполнения SELECT: {exc}") from exc
        except sqlite3.Error as exc:
            raise QueryExecutionError(f"Ошибка выполнения SELECT: {exc}") from exc

    def execute(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        timeout_ms: int | None = None,
    ) -> ExecuteResult:
        self._ensure_writable()
        conn = self._require_conn()
        started = monotonic()

        def _exec() -> ExecuteResult:
            cursor = conn.execute(sql, params or ())
            row_count = cursor.rowcount if cursor.rowcount >= 0 else 0
            duration_ms = int((monotonic() - started) * 1000)
            return ExecuteResult(row_count=row_count, duration_ms=duration_ms)

        try:
            return self._run_with_timeout(conn, timeout_ms, _exec)
        except sqlite3.Error as exc:
            raise QueryExecutionError(f"Ошибка выполнения SQL: {exc}") from exc

    def execute_script(
        self,
        script: str,
        timeout_ms: int | None = None,
    ) -> list[ExecuteResult]:
        self._ensure_writable()
        statements = _split_sql_statements(script)
        results: list[ExecuteResult] = []
        for stmt in statements:
            results.append(self.execute(stmt, timeout_ms=timeout_ms))
        return results

    def begin(self) -> None:
        conn = self._require_conn()
        try:
            if not self._in_transaction:
                conn.execute("BEGIN")
                self._in_transaction = True
        except sqlite3.Error as exc:
            raise QueryExecutionError(f"Ошибка начала транзакции: {exc}") from exc

    def commit(self) -> None:
        conn = self._require_conn()
        try:
            if self._in_transaction:
                conn.execute("COMMIT")
                self._in_transaction = False
        except sqlite3.Error as exc:
            raise QueryExecutionError(f"Ошибка фиксации транзакции: {exc}") from exc

    def rollback(self) -> None:
        conn = self._require_conn()
        try:
            if self._in_transaction:
                conn.execute("ROLLBACK")
                self._in_transaction = False
        except sqlite3.Error as exc:
            raise QueryExecutionError(f"Ошибка отката транзакции: {exc}") from exc

    def cancel(self) -> bool:
        self._cancel_event.set()
        if self._conn is not None:
            self._conn.interrupt()
            return True
        return False


register_adapter("sqlite", SQLiteAdapter)
