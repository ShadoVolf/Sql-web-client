"""Адаптер Microsoft Access (.mdb / .accdb) через mdbtools на Linux (P4.5)."""

from __future__ import annotations

import csv
import io
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Sequence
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
    ReadOnlyViolationError,
    TableInfo,
    TestConnectionResult,
    UnsupportedDriverError,
    register_adapter,
)

_CREATE_TABLE_RE = re.compile(
    r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([`"\[]?[^`"\[\]()\s]+[`"\]]?)\s*\((.*?)\)\s*;',
    flags=re.IGNORECASE | re.DOTALL,
)


def _unquote(ident: str) -> str:
    clean = ident.strip()
    if len(clean) >= 2 and (
        (clean[0] == '"' and clean[-1] == '"')
        or (clean[0] == "`" and clean[-1] == "`")
        or (clean[0] == "[" and clean[-1] == "]")
    ):
        return clean[1:-1]
    return clean


def _split_ddl_items(body: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    depth = 0
    in_quote: str | None = None
    for ch in body:
        if in_quote:
            cur.append(ch)
            if ch == in_quote:
                in_quote = None
            continue
        if ch in {"'", '"', "`"}:
            in_quote = ch
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            part = "".join(cur).strip()
            if part:
                items.append(part)
            cur = []
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _normalize_mdb_type(raw_type: str) -> tuple[str, int | None]:
    upper = " ".join(raw_type.strip().upper().split())
    len_match = re.search(r"\((\d+)", upper)
    max_len = int(len_match.group(1)) if len_match else None
    if any(tok in upper for tok in ("INT", "COUNTER", "AUTOINCREMENT", "LONG", "BYTE")):
        return "INTEGER", None
    if any(tok in upper for tok in ("BOOL", "BIT", "YESNO")):
        return "BOOLEAN", 1
    if any(tok in upper for tok in ("REAL", "FLOAT", "DOUBLE", "SINGLE")):
        return "REAL", None
    if any(tok in upper for tok in ("NUMERIC", "DECIMAL", "CURRENCY", "MONEY")):
        return "NUMERIC", None
    if "DATETIME" in upper or "TIMESTAMP" in upper:
        return "DATETIME", None
    if "DATE" in upper:
        return "DATE", None
    if "BLOB" in upper or "OLE" in upper or "BINARY" in upper:
        return "BLOB", max_len
    if "VARCHAR" in upper or "CHAR" in upper or "TEXT" in upper:
        return f"VARCHAR({max_len})" if max_len else "TEXT", max_len
    return upper or "TEXT", max_len


def parse_mdb_tables_output(stdout: str) -> list[str]:
    """Разбирает вывод `mdb-tables -1` в список пользовательских таблиц."""
    tables: list[str] = []
    for line in stdout.splitlines():
        name = line.strip()
        if not name or name.startswith("MSys"):
            continue
        tables.append(name)
    return tables


def parse_mdb_schema_ddl(ddl: str) -> dict[str, tuple[list[ColumnInfo], list[IndexInfo]]]:
    """Разбирает DDL из `mdb-schema <file> sqlite` по таблицам."""
    parsed: dict[str, tuple[list[ColumnInfo], list[IndexInfo]]] = {}
    for match in _CREATE_TABLE_RE.finditer(ddl):
        table_name = _unquote(match.group(1))
        body = match.group(2)
        cols: list[ColumnInfo] = []
        pk_cols: set[str] = set()
        for item in _split_ddl_items(body):
            upper_item = item.upper()
            pk_tbl_match = re.match(
                r"^(?:CONSTRAINT\s+\S+\s+)?PRIMARY\s+KEY\s*\(([^)]+)\)",
                item,
                flags=re.IGNORECASE,
            )
            if pk_tbl_match:
                for col_tok in pk_tbl_match.group(1).split(","):
                    pk_cols.add(_unquote(col_tok).casefold())
                continue
            if re.match(r"^(?:CONSTRAINT|UNIQUE|FOREIGN|CHECK|KEY|INDEX)\b", upper_item):
                continue

            col_match = re.match(
                r'^([`"\[][^`"\[\]]+[`"\]]|[A-Za-z_][A-Za-z0-9_$]*)\s+(.+)$',
                item,
                flags=re.DOTALL,
            )
            if not col_match:
                continue
            col_name = _unquote(col_match.group(1))
            rest = col_match.group(2).strip()
            nullable = not bool(re.search(r"\bNOT\s+NULL\b", rest, flags=re.IGNORECASE))
            inline_pk = bool(re.search(r"\bPRIMARY\s+KEY\b", rest, flags=re.IGNORECASE))
            type_part = re.split(
                r"\b(?:NOT\s+NULL|NULL|PRIMARY\s+KEY|DEFAULT|UNIQUE|CHECK|REFERENCES)\b",
                rest,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0].strip()
            norm_type, max_len = _normalize_mdb_type(type_part)
            cols.append(
                ColumnInfo(
                    name=col_name,
                    data_type=norm_type,
                    nullable=nullable and not inline_pk,
                    primary_key=inline_pk,
                    max_length=max_len,
                )
            )
        indexes: list[IndexInfo] = []
        if pk_cols:
            pk_names: list[str] = []
            for col in cols:
                if col.name.casefold() in pk_cols:
                    col.primary_key = True
                    col.nullable = False
                    pk_names.append(col.name)
            if pk_names:
                indexes.append(
                    IndexInfo(name=f"pk_{table_name}", columns=pk_names, unique=True, primary=True)
                )
        else:
            inline_pks = [col.name for col in cols if col.primary_key]
            if inline_pks:
                indexes.append(
                    IndexInfo(
                        name=f"pk_{table_name}", columns=inline_pks, unique=True, primary=True
                    )
                )
        parsed[table_name.casefold()] = (cols, indexes)
    return parsed


def _coerce_mdb_csv_cell(raw: str, data_type: str) -> Any:
    upper = data_type.upper()
    if raw == "":
        if any(
            t in upper
            for t in ("INT", "REAL", "FLOAT", "DOUBLE", "NUMERIC", "DECIMAL", "BOOL", "DATE")
        ):
            return None
        return ""
    if "INT" in upper:
        try:
            return int(float(raw))
        except ValueError:
            return raw
    if any(t in upper for t in ("REAL", "FLOAT", "DOUBLE", "NUMERIC", "DECIMAL")):
        try:
            return float(raw)
        except ValueError:
            return raw
    if "BOOL" in upper:
        low = raw.strip().lower()
        if low in {"1", "true", "yes", "t", "y"}:
            return 1
        if low in {"0", "false", "no", "f", "n"}:
            return 0
    return raw


def parse_mdb_export_csv(
    csv_text: str,
    columns_meta: Sequence[ColumnInfo] | None = None,
) -> tuple[list[str], list[list[Any]]]:
    """Разбирает CSV-вывод `mdb-export` с учетом типов колонок из схемы."""
    reader = csv.reader(io.StringIO(csv_text))
    try:
        headers = next(reader)
    except StopIteration:
        return [], []
    type_by_col = {c.name.casefold(): c.data_type for c in (columns_meta or [])}
    col_types = [type_by_col.get(h.casefold(), "TEXT") for h in headers]
    rows: list[list[Any]] = []
    for raw_row in reader:
        if not raw_row and not headers:
            continue
        padded = list(raw_row) + [""] * max(0, len(headers) - len(raw_row))
        rows.append(
            [_coerce_mdb_csv_cell(padded[idx], col_types[idx]) for idx in range(len(headers))]
        )
    return headers, rows


def check_mdbtools_installed() -> dict[str, str]:
    """Проверяет наличие CLI-утилит mdbtools в PATH."""
    bins: dict[str, str] = {}
    missing: list[str] = []
    for tool in ("mdb-tables", "mdb-schema", "mdb-export"):
        found = shutil.which(tool)
        if not found:
            missing.append(tool)
        else:
            bins[tool] = found
    if missing:
        raise UnsupportedDriverError(
            f"Для чтения .mdb в Linux требуются утилиты mdbtools (не найдены: {', '.join(missing)})"
        )
    return bins


class MdbAdapter(ConnectionAdapter):
    """Адаптер для чтения файлов .mdb / .accdb через mdbtools (на Linux)."""

    kind = "mdb"

    def __init__(self, config: ConnectionConfig) -> None:
        super().__init__(config)
        path_raw = str(
            config.file_path or config.params.get("file_path") or config.database or ""
        ).strip()
        self._file_path = Path(path_raw) if path_raw else None
        self._connected = False
        self._schema_cache: dict[str, tuple[list[ColumnInfo], list[IndexInfo]]] | None = None
        self._mirror: sqlite3.Connection | None = None
        self._loaded_tables: set[str] = set()

    @property
    def file_path(self) -> Path:
        if self._file_path is None:
            raise ConnectionFailedError("Не указан путь к файлу .mdb")
        return self._file_path

    @property
    def is_connected(self) -> bool:
        return self._connected and self._file_path is not None and self._file_path.is_file()

    def connect(self) -> None:
        path = self.file_path
        if not path.exists() or not path.is_file():
            raise ConnectionFailedError(f"Файл .mdb не найден: {path}")
        check_mdbtools_installed()
        self._connected = True

    def close(self) -> None:
        if self._mirror is not None:
            try:
                self._mirror.close()
            except Exception:
                pass
            self._mirror = None
        self._loaded_tables.clear()
        self._schema_cache = None
        self._connected = False
        self._in_transaction = False

    def ping(self) -> bool:
        return self._file_path is not None and self._file_path.is_file()

    def _run_tool(self, args: list[str], *, timeout: float | None = None) -> str:
        effective_timeout = timeout or max(1.0, self.config.query_timeout)
        try:
            proc = subprocess.run(
                args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=effective_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise QueryExecutionError(
                f"Превышен таймаут выполнения команды {args[0]} ({effective_timeout} с)"
            ) from exc
        except FileNotFoundError as exc:
            raise UnsupportedDriverError(f"Утилита {args[0]} не найдена в системе") from exc
        if proc.returncode != 0:
            err = proc.stderr.strip() or proc.stdout.strip() or f"код возврата {proc.returncode}"
            raise QueryExecutionError(f"Ошибка {args[0]}: {err}")
        return proc.stdout

    def test_connection(self) -> TestConnectionResult:
        started = monotonic()
        try:
            self.connect()
            tables = self.list_tables()
            latency_ms = int((monotonic() - started) * 1000)
            return TestConnectionResult(
                ok=True,
                latency_ms=latency_ms,
                server_version=f"MS Access (mdbtools, таблиц: {len(tables)})",
            )
        except Exception as exc:
            latency_ms = int((monotonic() - started) * 1000)
            return TestConnectionResult(ok=False, latency_ms=latency_ms, error=str(exc))

    def list_databases(self) -> list[str]:
        if not self.is_connected:
            self.connect()
        return ["mdb"]

    def list_tables(self, database: str | None = None) -> list[TableInfo]:
        if not self.is_connected:
            self.connect()
        stdout = self._run_tool(["mdb-tables", "-1", str(self.file_path)])
        return [
            TableInfo(name=name, schema=None, table_type="table")
            for name in parse_mdb_tables_output(stdout)
        ]

    def _ensure_schema_cache(self) -> dict[str, tuple[list[ColumnInfo], list[IndexInfo]]]:
        if self._schema_cache is None:
            ddl = self._run_tool(["mdb-schema", str(self.file_path), "sqlite"])
            self._schema_cache = parse_mdb_schema_ddl(ddl)
        return self._schema_cache

    def _canonical_table_name(self, table: str) -> str:
        clean = table.strip().strip('"').strip("`").strip("[]")
        if "." in clean:
            _, clean = clean.split(".", 1)
        folded = clean.casefold()
        for t in self.list_tables():
            if t.name.casefold() == folded:
                return t.name
        raise QueryExecutionError(f"Таблица '{table}' не найдена в {self.file_path.name}")

    def list_columns(self, table: str, database: str | None = None) -> list[ColumnInfo]:
        if not self.is_connected:
            self.connect()
        canonical = self._canonical_table_name(table)
        schema = self._ensure_schema_cache()
        entry = schema.get(canonical.casefold())
        if entry is None:
            ddl = self._run_tool(["mdb-schema", "-T", canonical, str(self.file_path), "sqlite"])
            parsed = parse_mdb_schema_ddl(ddl)
            entry = parsed.get(canonical.casefold())
            if entry is not None:
                schema[canonical.casefold()] = entry
        if entry is None:
            return []
        return list(entry[0])

    def get_indexes(self, table: str, database: str | None = None) -> list[IndexInfo]:
        if not self.is_connected:
            self.connect()
        canonical = self._canonical_table_name(table)
        schema = self._ensure_schema_cache()
        entry = schema.get(canonical.casefold())
        return list(entry[1]) if entry else []

    def read_table_data(
        self, table: str, *, timeout_ms: int | None = None
    ) -> tuple[list[str], list[list[Any]]]:
        """Читает все строки таблицы .mdb через `mdb-export`."""
        if not self.is_connected:
            self.connect()
        canonical = self._canonical_table_name(table)
        cols_meta = self.list_columns(canonical)
        timeout_s = max(1.0, timeout_ms / 1000.0) if timeout_ms else None
        csv_text = self._run_tool(
            ["mdb-export", "-D", "%Y-%m-%d %H:%M:%S", str(self.file_path), canonical],
            timeout=timeout_s,
        )
        headers, rows = parse_mdb_export_csv(csv_text, cols_meta)
        if not headers and cols_meta:
            headers = [c.name for c in cols_meta]
        return headers, rows

    @staticmethod
    def _sqlite_col_type(data_type: str) -> str:
        upper = data_type.upper()
        if "INT" in upper or "BOOL" in upper:
            return "INTEGER"
        if any(t in upper for t in ("REAL", "FLOAT", "DOUBLE", "NUMERIC", "DECIMAL")):
            return "REAL"
        if "BLOB" in upper:
            return "BLOB"
        return "TEXT"

    def _ensure_mirror(self, timeout_ms: int | None = None) -> sqlite3.Connection:
        if not self.is_connected:
            self.connect()
        if self._mirror is None:
            conn = sqlite3.connect(":memory:", check_same_thread=False)
            conn.create_function("LOWER", 1, lambda s: None if s is None else str(s).lower())
            conn.create_function("UPPER", 1, lambda s: None if s is None else str(s).upper())
            self._mirror = conn

        for tbl_info in self.list_tables():
            key = tbl_info.name.casefold()
            if key in self._loaded_tables:
                continue
            cols_meta = self.list_columns(tbl_info.name)
            headers, rows = self.read_table_data(tbl_info.name, timeout_ms=timeout_ms)
            col_names = headers or [c.name for c in cols_meta]
            type_map = {c.name.casefold(): self._sqlite_col_type(c.data_type) for c in cols_meta}
            quoted_tbl = '"' + tbl_info.name.replace('"', '""') + '"'
            self._mirror.execute(f"DROP TABLE IF EXISTS {quoted_tbl}")
            if col_names:
                defs = ", ".join(
                    f'"{c.replace(chr(34), chr(34) * 2)}" {type_map.get(c.casefold(), "TEXT")}'
                    for c in col_names
                )
                self._mirror.execute(f"CREATE TABLE {quoted_tbl} ({defs})")
                if rows:
                    placeholders = ", ".join("?" for _ in col_names)
                    cols_sql = ", ".join(f'"{c.replace(chr(34), chr(34) * 2)}"' for c in col_names)
                    self._mirror.executemany(
                        f"INSERT INTO {quoted_tbl} ({cols_sql}) VALUES ({placeholders})",
                        rows,
                    )
            self._mirror.commit()
            self._loaded_tables.add(key)
        return self._mirror

    def select(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        limit: int | None = None,
        timeout_ms: int | None = None,
    ) -> QueryResult:
        mirror = self._ensure_mirror(timeout_ms=timeout_ms)
        started = monotonic()
        try:
            cursor = mirror.execute(sql, params or ())
            columns = [desc[0] for desc in (cursor.description or ())]
            truncated = False
            if limit is not None and limit >= 0:
                fetched = cursor.fetchmany(limit + 1)
                if len(fetched) > limit:
                    truncated = True
                    fetched = fetched[:limit]
            else:
                fetched = cursor.fetchall()
            return QueryResult(
                columns=columns,
                rows=[list(row) for row in fetched],
                row_count=len(fetched),
                duration_ms=int((monotonic() - started) * 1000),
                truncated=truncated,
            )
        except sqlite3.Error as exc:
            raise QueryExecutionError(f"Ошибка чтения MDB: {exc}") from exc

    def execute(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        timeout_ms: int | None = None,
    ) -> ExecuteResult:
        raise ReadOnlyViolationError("Через mdbtools на Linux доступен только режим чтения .mdb")

    def execute_script(
        self,
        script: str,
        timeout_ms: int | None = None,
    ) -> list[ExecuteResult]:
        raise ReadOnlyViolationError("Через mdbtools на Linux доступен только режим чтения .mdb")

    def begin(self) -> None:
        self._in_transaction = True

    def commit(self) -> None:
        self._in_transaction = False

    def rollback(self) -> None:
        self._in_transaction = False


register_adapter("mdb", MdbAdapter)
