"""Адаптер для папок с файлами dBase/FoxPro (.dbf) (P4.1, P4.2)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from time import monotonic
from typing import Any

import dbf

from app.db.adapters.base import (
    AdapterError,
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

ALLOWED_DBF_ENCODINGS = ("cp866", "cp1251")
_ENCODING_ALIASES = {
    "cp866": "cp866",
    "866": "cp866",
    "dos": "cp866",
    "ibm866": "cp866",
    "cp1251": "cp1251",
    "1251": "cp1251",
    "win1251": "cp1251",
    "windows-1251": "cp1251",
    "windows1251": "cp1251",
}


def normalize_dbf_encoding(raw: str | None) -> str:
    """Нормализует и проверяет кодировку DBF (cp866 или cp1251)."""
    val = (raw or "cp866").strip().lower()
    normalized = _ENCODING_ALIASES.get(val)
    if normalized is None:
        raise AdapterError(
            f"Неподдерживаемая кодировка DBF: '{raw}'. Доступны: {', '.join(ALLOWED_DBF_ENCODINGS)}",
            code="invalid_dbf_encoding",
            http_status=400,
        )
    return normalized


def _dbf_type_to_sql(field_info: Any) -> tuple[str, int | None]:
    raw_type = field_info.field_type
    code = chr(raw_type) if isinstance(raw_type, int) else str(raw_type).upper()
    length = int(field_info.length)
    decimals = int(field_info.decimal)

    if code in {"C", "V"}:
        return f"VARCHAR({length})", length
    if code == "M":
        return "TEXT", None
    if code == "N":
        if decimals == 0:
            return "INTEGER", length
        return f"NUMERIC({length},{decimals})", length
    if code in {"F", "B", "O"}:
        return "REAL", length
    if code in {"I", "+"}:
        return "INTEGER", None
    if code == "Y":
        return f"NUMERIC({length},{decimals})", length
    if code == "D":
        return "DATE", None
    if code == "T":
        return "DATETIME", None
    if code == "L":
        return "BOOLEAN", 1
    return "TEXT", length or None


class DbfAdapter(ConnectionAdapter):
    """Адаптер папки с .dbf файлами (каждый файл = таблица)."""

    kind = "dbf"

    def __init__(self, config: ConnectionConfig) -> None:
        super().__init__(config)
        folder_raw = str(
            config.params.get("folder_path") or config.file_path or config.database or ""
        ).strip()
        self._folder = Path(folder_raw) if folder_raw else None
        self._encoding = normalize_dbf_encoding(str(config.params.get("encoding") or "cp866"))
        self._connected = False

    @property
    def folder_path(self) -> Path:
        if self._folder is None:
            raise ConnectionFailedError("Не указана папка с файлами .dbf")
        return self._folder

    @property
    def encoding(self) -> str:
        return self._encoding

    @property
    def is_connected(self) -> bool:
        return self._connected and self._folder is not None and self._folder.is_dir()

    def connect(self) -> None:
        folder = self.folder_path
        if not folder.exists() or not folder.is_dir():
            raise ConnectionFailedError(f"Папка DBF не найдена: {folder}")
        self._connected = True

    def close(self) -> None:
        self._connected = False
        self._in_transaction = False

    def ping(self) -> bool:
        return self._folder is not None and self._folder.is_dir()

    def test_connection(self) -> TestConnectionResult:
        started = monotonic()
        try:
            self.connect()
            files = self._scan_dbf_files()
            latency_ms = int((monotonic() - started) * 1000)
            return TestConnectionResult(
                ok=True,
                latency_ms=latency_ms,
                server_version=f"DBF ({self._encoding}, файлов: {len(files)})",
            )
        except Exception as exc:
            latency_ms = int((monotonic() - started) * 1000)
            return TestConnectionResult(ok=False, latency_ms=latency_ms, error=str(exc))

    def _scan_dbf_files(self) -> list[Path]:
        folder = self.folder_path
        if not folder.is_dir():
            raise ConnectionFailedError(f"Папка DBF не найдена: {folder}")
        items = [
            entry
            for entry in folder.iterdir()
            if entry.is_file() and entry.suffix.lower() == ".dbf"
        ]
        items.sort(key=lambda p: p.stem.lower())
        return items

    def _resolve_dbf_file(self, table: str) -> Path:
        clean = table.strip()
        if "." in clean:
            _, clean = clean.split(".", 1)
        if clean.lower().endswith(".dbf"):
            clean = clean[:-4]
        target = clean.casefold()
        for entry in self._scan_dbf_files():
            if entry.stem.casefold() == target:
                return entry
        raise QueryExecutionError(f"DBF-файл таблицы '{table}' не найден в {self.folder_path}")

    def list_databases(self) -> list[str]:
        if not self.is_connected:
            self.connect()
        return ["dbf"]

    def list_tables(self, database: str | None = None) -> list[TableInfo]:
        if not self.is_connected:
            self.connect()
        return [
            TableInfo(name=entry.stem, schema=None, table_type="table")
            for entry in self._scan_dbf_files()
        ]

    def list_columns(self, table: str, database: str | None = None) -> list[ColumnInfo]:
        if not self.is_connected:
            self.connect()
        dbf_path = self._resolve_dbf_file(table)
        try:
            tbl = dbf.Table(str(dbf_path), codepage=self._encoding)
            tbl.open(mode=dbf.READ_ONLY)
            try:
                cols: list[ColumnInfo] = []
                for field_name in tbl.field_names:
                    info = tbl.field_info(field_name)
                    sql_type, max_len = _dbf_type_to_sql(info)
                    cols.append(
                        ColumnInfo(
                            name=str(field_name),
                            data_type=sql_type,
                            nullable=True,
                            primary_key=False,
                            max_length=max_len,
                        )
                    )
                return cols
            finally:
                tbl.close()
        except Exception as exc:
            raise QueryExecutionError(
                f"Ошибка чтения структуры DBF '{dbf_path.name}': {exc}"
            ) from exc

    def get_indexes(self, table: str, database: str | None = None) -> list[IndexInfo]:
        if not self.is_connected:
            self.connect()
        self._resolve_dbf_file(table)
        return []

    def select(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        limit: int | None = None,
        timeout_ms: int | None = None,
    ) -> QueryResult:
        raise QueryExecutionError("Чтение данных DBF будет подключено в P4.2")

    def execute(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        timeout_ms: int | None = None,
    ) -> ExecuteResult:
        self._ensure_writable()
        raise QueryExecutionError("Запись в DBF будет подключена в P4.2")

    def execute_script(
        self,
        script: str,
        timeout_ms: int | None = None,
    ) -> list[ExecuteResult]:
        self._ensure_writable()
        raise QueryExecutionError("Сценарии для DBF не поддерживаются")

    def begin(self) -> None:
        self._in_transaction = True

    def commit(self) -> None:
        self._in_transaction = False

    def rollback(self) -> None:
        self._in_transaction = False


register_adapter("dbf", DbfAdapter)
