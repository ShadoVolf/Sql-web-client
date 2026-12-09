"""Адаптер Microsoft Access (.mdb / .accdb): mdbtools (Linux) и pyodbc (Windows) (P4.5, P4.7)."""

from __future__ import annotations

import csv
import io
import platform
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from typing import Any, Literal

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

MdbBackend = Literal["mdbtools", "pyodbc"]

# Расширения файлов Microsoft Access для режима папки (P11.3)
MDB_FILE_EXTENSIONS = {".mdb", ".accdb"}


def scan_mdb_folder(folder: Path) -> list[Path]:
    """Отсортированный список файлов .mdb/.accdb в папке (P11.3)."""
    items = [
        entry
        for entry in folder.iterdir()
        if entry.is_file() and entry.suffix.lower() in MDB_FILE_EXTENSIONS
    ]
    items.sort(key=lambda p: p.name.lower())
    return items


_CREATE_TABLE_RE = re.compile(
    r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([`"\[]?[^`"\[\]()\s]+[`"\]]?)\s*\((.*?)\)\s*;',
    flags=re.IGNORECASE | re.DOTALL,
)


def detect_mdb_backend(preferred: str | None = None) -> MdbBackend:
    """Автоматически определяет бэкенд Access по ОС: Windows -> pyodbc, иначе -> mdbtools."""
    pref = (preferred or "auto").strip().lower()
    if pref in {"pyodbc", "windows", "odbc"}:
        return "pyodbc"
    if pref in {"mdbtools", "linux"}:
        return "mdbtools"
    if platform.system().lower() == "windows":
        return "pyodbc"
    return "mdbtools"


def _import_pyodbc() -> Any:
    try:
        import pyodbc
    except ImportError as exc:
        raise UnsupportedDriverError(
            "Драйвер pyodbc не установлен. Установите pyodbc и Microsoft Access Database Engine."
        ) from exc
    return pyodbc


def find_access_odbc_driver(pyodbc_mod: Any, preferred: str | None = None) -> str:
    """Подбирает установленный ODBC-драйвер Microsoft Access."""
    if preferred and preferred.strip():
        return preferred.strip()
    available = [str(d) for d in pyodbc_mod.drivers()]
    for candidate in available:
        low = candidate.lower()
        if "microsoft access driver" in low and ".accdb" in low:
            return candidate
    for candidate in available:
        if "microsoft access driver" in candidate.lower():
            return candidate
    raise UnsupportedDriverError(
        "ODBC-драйвер Microsoft Access не найден. "
        "Установите Microsoft Access Database Engine (x64/x86)."
    )


def get_mdb_capabilities() -> dict[str, Any]:
    """Возвращает информацию о платформе и доступном способе работы с .mdb."""
    sys_name = platform.system()
    backend = detect_mdb_backend("auto")
    if backend == "pyodbc":
        available = False
        driver_name: str | None = None
        detail = ""
        try:
            pyodbc_mod = _import_pyodbc()
            driver_name = find_access_odbc_driver(pyodbc_mod)
            available = True
        except UnsupportedDriverError as exc:
            detail = exc.message
        return {
            "platform": sys_name,
            "backend": "pyodbc",
            "read_write_supported": True,
            "available": available,
            "driver": driver_name,
            "detail": detail,
        }

    available = False
    detail = ""
    try:
        check_mdbtools_installed()
        available = True
    except UnsupportedDriverError as exc:
        detail = exc.message
    return {
        "platform": sys_name,
        "backend": "mdbtools",
        "read_write_supported": False,
        "available": available,
        "driver": "mdbtools",
        "detail": detail,
    }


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


def _quotes_to_brackets(sql: str) -> str:
    """Переводит двойные кавычки идентификаторов в [...] для Access Jet/ACE SQL."""
    out: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if in_single:
            out.append(ch)
            if ch == "'" and nxt == "'":
                out.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            j = i + 1
            buf: list[str] = []
            while j < n:
                if sql[j] == '"' and (j + 1 < n and sql[j + 1] == '"'):
                    buf.append('"')
                    j += 2
                    continue
                if sql[j] == '"':
                    break
                buf.append(sql[j])
                j += 1
            out.append("[" + "".join(buf) + "]")
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _prepare_access_select(
    sql: str,
    params: Sequence[Any] | dict[str, Any] | None,
) -> tuple[str, list[Any], int | None, int]:
    """Адаптирует SQL с LIMIT/OFFSET и выражениями диалекта для Access ODBC."""
    param_list = (
        list(params)
        if isinstance(params, Sequence) and not isinstance(params, (str, bytes))
        else []
    )
    adapted = _quotes_to_brackets(sql.strip())
    adapted = re.sub(
        r"LOWER\s*\(\s*CAST\s*\((.+?)\s+AS\s+TEXT\s*\)\s*\)",
        r"LCASE(CStr(\1))",
        adapted,
        flags=re.IGNORECASE,
    )
    adapted = re.sub(r"\s+ESCAPE\s+'\\'", "", adapted, flags=re.IGNORECASE)

    limit_val: int | None = None
    offset_val = 0

    m_ph = re.search(r"\s+LIMIT\s+\?\s+OFFSET\s+\?\s*;?$", adapted, flags=re.IGNORECASE)
    if m_ph and len(param_list) >= 2:
        limit_val = int(param_list[-2])
        offset_val = int(param_list[-1])
        param_list = param_list[:-2]
        adapted = adapted[: m_ph.start()]
    else:
        m_lit = re.search(
            r"\s+LIMIT\s+(\d+)(?:\s+OFFSET\s+(\d+))?\s*;?$",
            adapted,
            flags=re.IGNORECASE,
        )
        if m_lit:
            limit_val = int(m_lit.group(1))
            offset_val = int(m_lit.group(2) or 0)
            adapted = adapted[: m_lit.start()]

    return adapted, param_list, limit_val, offset_val


class MdbAdapter(ConnectionAdapter):
    """Адаптер файлов .mdb/.accdb: автовыбор mdbtools (Linux) или pyodbc+Access (Windows)."""

    kind = "mdb"

    def __init__(self, config: ConnectionConfig) -> None:
        super().__init__(config)
        path_raw = str(
            config.file_path or config.params.get("file_path") or config.database or ""
        ).strip()
        self._folder: Path | None = None
        folder_raw = str(config.params.get("folder_path") or "").strip()
        if folder_raw:
            # Режим папки: params.folder_path указывает каталог с файлами .mdb (P11.3)
            self._folder = Path(folder_raw)
            self._file_path = None
        elif path_raw:
            candidate = Path(path_raw)
            if candidate.is_dir():
                # Режим папки: file_path указывает каталог с файлами .mdb (P11.3)
                self._folder = candidate
                self._file_path = None
            else:
                self._file_path = candidate
        else:
            self._file_path = None
        self._backend: MdbBackend = detect_mdb_backend(
            str(config.params.get("mdb_backend") or "auto")
        )
        self._connected = False
        self._schema_cache: dict[str, tuple[list[ColumnInfo], list[IndexInfo]]] | None = None
        # Кэш структур и зеркала по файлам в режиме папки (P11.3)
        self._schema_cache_by_file: dict[
            str, dict[str, tuple[list[ColumnInfo], list[IndexInfo]]]
        ] = {}
        self._loaded_mirror_files: set[str] = set()
        self._mirror: sqlite3.Connection | None = None
        self._loaded_tables: set[str] = set()
        # Поля режима Windows pyodbc
        self._odbc_conn: Any = None
        self._odbc_driver: str = ""
        self._active_cursor: Any = None

    @property
    def backend(self) -> MdbBackend:
        return self._backend

    @property
    def is_folder_mode(self) -> bool:
        """True, если подключение работает с папкой файлов .mdb (P11.3)."""
        return self._folder is not None

    @property
    def folder_path(self) -> Path:
        """Каталог файлов .mdb в режиме папки (P11.3)."""
        if self._folder is None:
            raise ConnectionFailedError("Адаптер работает с отдельным файлом .mdb, а не с папкой")
        return self._folder

    @property
    def file_path(self) -> Path:
        if self._file_path is None:
            raise ConnectionFailedError(
                "Не указан путь к файлу .mdb (params.file_path) или папке (params.folder_path)"
            )
        return self._file_path

    @property
    def is_connected(self) -> bool:
        if self.is_folder_mode:
            return self._connected and self._folder is not None and self._folder.is_dir()
        if self._backend == "pyodbc":
            return self._odbc_conn is not None
        return self._connected and self._file_path is not None and self._file_path.is_file()

    def _build_access_conn_str(self, pyodbc_mod: Any, file: Path) -> tuple[str, str]:
        preferred = self.config.params.get("driver")
        driver = find_access_odbc_driver(
            pyodbc_mod, preferred=str(preferred) if preferred else None
        )
        parts = [
            f"DRIVER={{{driver}}}",
            f"DBQ={file}",
        ]
        if self.config.read_only:
            parts.append("ReadOnly=1")
        if self.config.password:
            parts.append(f"PWD={self.config.password}")
        return ";".join(parts) + ";", driver

    @contextmanager
    def _odbc_file_conn(self, file: Path):
        """Временное pyodbc-соединение к одному файлу .mdb (режим папки, P11.3)."""
        pyodbc_mod = _import_pyodbc()
        conn_str, driver = self._build_access_conn_str(pyodbc_mod, file)
        conn = None
        try:
            conn = pyodbc_mod.connect(
                conn_str,
                timeout=int(max(1, self.config.connect_timeout)),
                autocommit=True,
            )
            yield conn
        except UnsupportedDriverError:
            raise
        except Exception as exc:
            raise ConnectionFailedError(
                f"Ошибка подключения к Access через ODBC ({driver}, файл {file.name}): {exc}"
            ) from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def connect(self) -> None:
        if self.is_folder_mode:
            folder = self._folder
            assert folder is not None
            if not folder.is_dir():
                raise ConnectionFailedError(f"Папка .mdb не найдена: {folder}")
            if self._backend == "mdbtools":
                check_mdbtools_installed()
            self._connected = True
            self._in_transaction = False
            return

        path = self.file_path
        if not path.exists() or not path.is_file():
            raise ConnectionFailedError(f"Файл .mdb не найден: {path}")

        if self._backend == "pyodbc":
            pyodbc_mod = _import_pyodbc()
            conn_str, driver = self._build_access_conn_str(pyodbc_mod, path)
            try:
                self._odbc_conn = pyodbc_mod.connect(
                    conn_str,
                    timeout=int(max(1, self.config.connect_timeout)),
                    autocommit=True,
                )
                self._odbc_driver = driver
                self._connected = True
                self._in_transaction = False
            except UnsupportedDriverError:
                raise
            except Exception as exc:
                self._odbc_conn = None
                raise ConnectionFailedError(
                    f"Ошибка подключения к Access через ODBC ({driver}): {exc}"
                ) from exc
            return

        check_mdbtools_installed()
        self._connected = True

    def close(self) -> None:
        if self._odbc_conn is not None:
            try:
                self._odbc_conn.close()
            except Exception:
                pass
            self._odbc_conn = None
        if self._mirror is not None:
            try:
                self._mirror.close()
            except Exception:
                pass
            self._mirror = None
        self._active_cursor = None
        self._loaded_tables.clear()
        self._schema_cache = None
        self._schema_cache_by_file.clear()
        self._loaded_mirror_files.clear()
        self._connected = False
        self._in_transaction = False

    def ping(self) -> bool:
        if self.is_folder_mode:
            return self._folder is not None and self._folder.is_dir()
        if self._backend == "pyodbc":
            if self._odbc_conn is None:
                return False
            try:
                cur = self._odbc_conn.cursor()
                cur.execute("SELECT 1").fetchone()
                cur.close()
                return True
            except Exception:
                return False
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
            if self.is_folder_mode:
                files = scan_mdb_folder(self._folder)
                latency_ms = int((monotonic() - started) * 1000)
                return TestConnectionResult(
                    ok=True,
                    latency_ms=latency_ms,
                    server_version=f"MS Access (папка, {self._backend}, файлов: {len(files)})",
                )
            tables = self.list_tables()
            latency_ms = int((monotonic() - started) * 1000)
            if self._backend == "pyodbc":
                ver = f"MS Access (pyodbc: {self._odbc_driver}, таблиц: {len(tables)})"
            else:
                ver = f"MS Access (mdbtools, таблиц: {len(tables)})"
            return TestConnectionResult(ok=True, latency_ms=latency_ms, server_version=ver)
        except Exception as exc:
            latency_ms = int((monotonic() - started) * 1000)
            return TestConnectionResult(ok=False, latency_ms=latency_ms, error=str(exc))

    def list_databases(self) -> list[str]:
        if not self.is_connected:
            self.connect()
        if self.is_folder_mode:
            # Режим папки: каждый файл .mdb/.accdb - отдельная база (P11.3)
            return [f.name for f in scan_mdb_folder(self._folder)]
        return ["mdb"]

    def _resolve_folder_ref(self, table: str, database: str | None) -> tuple[Path, str]:
        """Разбирает ссылку на таблицу в режиме папки: возвращает (файл, имя таблицы).

        Поддерживаются варианты: database="base.mdb" + table="Customers" и
        table="base.mdb.Customers" без database (полный список list_tables(None),
        используется импортом в staging).
        """
        folder = self._folder
        assert folder is not None
        clean = _unquote(table.strip())
        file: Path | None = None
        if database:
            candidate = folder / database
            if not candidate.is_file():
                for ext in (".mdb", ".accdb"):
                    alt = folder / f"{database}{ext}"
                    if alt.is_file():
                        candidate = alt
                        break
            if not candidate.is_file():
                raise QueryExecutionError(
                    f"Файл .mdb '{database}' не найден в папке {folder}"
                )
            file = candidate
            # Имя таблицы может прийти с префиксом файла: "alpha.mdb"."Customers"
            prefix = candidate.name.casefold() + "."
            if clean.casefold().startswith(prefix):
                clean = _unquote(clean[len(prefix) :].strip())
        else:
            # Имя вида "файл.mdb.таблица" (полный список list_tables(None)):
            # ищем префикс, совпадающий с именем файла из папки
            names = {f.name.casefold(): f for f in scan_mdb_folder(folder)}
            matched_file: Path | None = None
            matched_table = ""
            pos = clean.find(".")
            while pos != -1 and matched_file is None:
                head = clean[:pos]
                if head.casefold() in names:
                    matched_file = names[head.casefold()]
                    matched_table = _unquote(clean[pos + 1 :].strip())
                pos = clean.find(".", pos + 1)
            if matched_file is None:
                raise QueryExecutionError(
                    "Подключение работает с папкой .mdb: выберите базу данных (файл) "
                    "или укажите таблицу с префиксом файла"
                )
            file = matched_file
            clean = matched_table
        assert file is not None
        return file, clean

    def _list_tables_for_file(self, file: Path) -> list[TableInfo]:
        """Список таблиц одного файла .mdb для любого бэкенда (P11.3)."""
        if self._backend == "pyodbc":
            with self._odbc_file_conn(file) as odbc_conn:
                cur = odbc_conn.cursor()
                try:
                    tables: list[TableInfo] = []
                    for row in cur.tables():
                        t_type = str(getattr(row, "table_type", "") or "").upper()
                        t_name = str(getattr(row, "table_name", "") or "")
                        if not t_name or t_name.startswith("MSys") or t_name.startswith("~"):
                            continue
                        if t_type and "SYSTEM" in t_type:
                            continue
                        if t_type and t_type not in {"TABLE", "VIEW"}:
                            continue
                        tables.append(
                            TableInfo(
                                name=t_name,
                                schema=None,
                                table_type="view" if t_type == "VIEW" else "table",
                            )
                        )
                    return tables
                finally:
                    cur.close()

        stdout = self._run_tool(["mdb-tables", "-1", str(file)])
        return [
            TableInfo(name=name, schema=None, table_type="table")
            for name in parse_mdb_tables_output(stdout)
        ]

    def list_tables(self, database: str | None = None) -> list[TableInfo]:
        if not self.is_connected:
            self.connect()
        if self.is_folder_mode:
            folder = self._folder
            assert folder is not None
            if database:
                file, _ = self._resolve_folder_ref(database, database)
                return [
                    TableInfo(name=t.name, schema=file.name, table_type=t.table_type)
                    for t in self._list_tables_for_file(file)
                ]
            # Полный список по всем файлам: имена с префиксом файла (P11.3)
            merged: list[TableInfo] = []
            for f in scan_mdb_folder(folder):
                for t in self._list_tables_for_file(f):
                    merged.append(
                        TableInfo(
                            name=f"{f.name}.{t.name}",
                            schema=f.name,
                            table_type=t.table_type,
                        )
                    )
            return merged
        if self._backend == "pyodbc":
            assert self._odbc_conn is not None
            cur = self._odbc_conn.cursor()
            try:
                tables: list[TableInfo] = []
                for row in cur.tables():
                    t_type = str(getattr(row, "table_type", "") or "").upper()
                    t_name = str(getattr(row, "table_name", "") or "")
                    if not t_name or t_name.startswith("MSys") or t_name.startswith("~"):
                        continue
                    if t_type and "SYSTEM" in t_type:
                        continue
                    if t_type and t_type not in {"TABLE", "VIEW"}:
                        continue
                    tables.append(
                        TableInfo(
                            name=t_name,
                            schema=None,
                            table_type="view" if t_type == "VIEW" else "table",
                        )
                    )
                return tables
            finally:
                cur.close()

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
        clean = _unquote(table.strip())
        if "." in clean:
            _, clean = clean.split(".", 1)
            clean = _unquote(clean.strip())
        folded = clean.casefold()
        for t in self.list_tables():
            if t.name.casefold() == folded:
                return t.name
        raise QueryExecutionError(f"Таблица '{table}' не найдена в {self.file_path.name}")

    def _canonical_table_name_in_file(self, file: Path, table: str) -> str:
        """Каноническое имя таблицы внутри конкретного файла (режим папки, P11.3)."""
        folded = table.casefold()
        for t in self._list_tables_for_file(file):
            if t.name.casefold() == folded:
                return t.name
        raise QueryExecutionError(f"Таблица '{table}' не найдена в {file.name}")

    def _schema_cache_for_file(
        self, file: Path
    ) -> dict[str, tuple[list[ColumnInfo], list[IndexInfo]]]:
        key = file.name.casefold()
        cache = self._schema_cache_by_file.get(key)
        if cache is None:
            ddl = self._run_tool(["mdb-schema", str(file), "sqlite"])
            cache = parse_mdb_schema_ddl(ddl)
            self._schema_cache_by_file[key] = cache
        return cache

    def _odbc_primary_keys(self, cur: Any, table_name: str) -> list[str]:
        pks: list[str] = []
        try:
            for row in cur.primaryKeys(table=table_name):
                col = getattr(row, "column_name", None)
                if col:
                    pks.append(str(col))
            if pks:
                return pks
        except Exception:
            pass
        try:
            for row in cur.statistics(table=table_name, unique=True):
                idx_name = str(getattr(row, "index_name", "") or "")
                col = getattr(row, "column_name", None)
                if col and "primary" in idx_name.lower():
                    pks.append(str(col))
        except Exception:
            pass
        return pks

    def list_columns(self, table: str, database: str | None = None) -> list[ColumnInfo]:
        if not self.is_connected:
            self.connect()
        if self.is_folder_mode:
            return self._list_columns_for_file(self._resolve_folder_ref(table, database)[0], table)
        canonical = self._canonical_table_name(table)
        if self._backend == "pyodbc":
            assert self._odbc_conn is not None
            cur = self._odbc_conn.cursor()
            try:
                pk_set = {name.casefold() for name in self._odbc_primary_keys(cur, canonical)}
                cols: list[ColumnInfo] = []
                for row in cur.columns(table=canonical):
                    col_name = str(row.column_name)
                    type_name = str(getattr(row, "type_name", "TEXT") or "TEXT")
                    col_size = getattr(row, "column_size", None)
                    norm_type, max_len = _normalize_mdb_type(
                        f"{type_name}({col_size})" if col_size else type_name
                    )
                    nullable = bool(getattr(row, "nullable", 1))
                    is_pk = col_name.casefold() in pk_set
                    cols.append(
                        ColumnInfo(
                            name=col_name,
                            data_type=norm_type,
                            nullable=False if is_pk else nullable,
                            primary_key=is_pk,
                            max_length=max_len,
                        )
                    )
                return cols
            finally:
                cur.close()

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

    def _list_columns_for_file(self, file: Path, table: str) -> list[ColumnInfo]:
        """Колонки таблицы одного файла .mdb (режим папки, P11.3)."""
        canonical = self._canonical_table_name_in_file(
            file, self._resolve_folder_ref(table, file.name)[1]
        )
        if self._backend == "pyodbc":
            with self._odbc_file_conn(file) as odbc_conn:
                cur = odbc_conn.cursor()
                try:
                    pk_set = {name.casefold() for name in self._odbc_primary_keys(cur, canonical)}
                    cols: list[ColumnInfo] = []
                    for row in cur.columns(table=canonical):
                        col_name = str(row.column_name)
                        type_name = str(getattr(row, "type_name", "TEXT") or "TEXT")
                        col_size = getattr(row, "column_size", None)
                        norm_type, max_len = _normalize_mdb_type(
                            f"{type_name}({col_size})" if col_size else type_name
                        )
                        nullable = bool(getattr(row, "nullable", 1))
                        is_pk = col_name.casefold() in pk_set
                        cols.append(
                            ColumnInfo(
                                name=col_name,
                                data_type=norm_type,
                                nullable=False if is_pk else nullable,
                                primary_key=is_pk,
                                max_length=max_len,
                            )
                        )
                    return cols
                finally:
                    cur.close()

        schema = self._schema_cache_for_file(file)
        entry = schema.get(canonical.casefold())
        if entry is None:
            ddl = self._run_tool(["mdb-schema", "-T", canonical, str(file), "sqlite"])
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
        if self.is_folder_mode:
            file, clean_table = self._resolve_folder_ref(table, database)
            canonical = self._canonical_table_name_in_file(file, clean_table)
            schema = self._schema_cache_for_file(file)
            entry = schema.get(canonical.casefold())
            return list(entry[1]) if entry else []
        canonical = self._canonical_table_name(table)
        if self._backend == "pyodbc":
            assert self._odbc_conn is not None
            cur = self._odbc_conn.cursor()
            try:
                pks = self._odbc_primary_keys(cur, canonical)
                grouped: dict[str, dict[str, Any]] = {}
                try:
                    for row in cur.statistics(table=canonical):
                        idx_name = getattr(row, "index_name", None)
                        col_name = getattr(row, "column_name", None)
                        if not idx_name or not col_name:
                            continue
                        non_unique = bool(getattr(row, "non_unique", True))
                        bucket = grouped.setdefault(
                            str(idx_name),
                            {
                                "columns": [],
                                "unique": not non_unique,
                                "primary": "primary" in str(idx_name).lower(),
                            },
                        )
                        bucket["columns"].append(str(col_name))
                except Exception:
                    pass
                indexes = [
                    IndexInfo(
                        name=name,
                        columns=info["columns"],
                        unique=bool(info["unique"]),
                        primary=bool(info["primary"]),
                    )
                    for name, info in grouped.items()
                ]
                if pks and not any(idx.primary for idx in indexes):
                    indexes.insert(
                        0,
                        IndexInfo(name=f"pk_{canonical}", columns=pks, unique=True, primary=True),
                    )
                return indexes
            finally:
                cur.close()

        schema = self._ensure_schema_cache()
        entry = schema.get(canonical.casefold())
        return list(entry[1]) if entry else []

    def read_table_data(
        self, table: str, *, timeout_ms: int | None = None, database: str | None = None
    ) -> tuple[list[str], list[list[Any]]]:
        """Читает все строки таблицы .mdb (через pyodbc или mdb-export).

        В режиме папки database задает файл .mdb, либо файл разбирается из
        префикса имени таблицы "файл.mdb.таблица" (P11.3).
        """
        if not self.is_connected:
            self.connect()
        if self.is_folder_mode:
            file, clean_table = self._resolve_folder_ref(table, database)
            return self._read_file_table(file, clean_table, timeout_ms=timeout_ms)
        canonical = self._canonical_table_name(table)
        if self._backend == "pyodbc":
            qres = self.select(f"SELECT * FROM [{canonical}]", timeout_ms=timeout_ms)
            return qres.columns, qres.rows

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

    def _read_file_table(
        self, file: Path, table: str, *, timeout_ms: int | None = None
    ) -> tuple[list[str], list[list[Any]]]:
        """Читает все строки таблицы конкретного файла .mdb (режим папки, P11.3)."""
        canonical = self._canonical_table_name_in_file(file, table)
        if self._backend == "pyodbc":
            with self._odbc_file_conn(file) as odbc_conn:
                cur = odbc_conn.cursor()
                try:
                    cur.execute(f"SELECT * FROM [{canonical}]")
                    headers = [str(desc[0]) for desc in (cur.description or ())]
                    rows = [list(row) for row in cur.fetchall()]
                    return headers, rows
                finally:
                    cur.close()

        cols_meta = self._list_columns_for_file(file, canonical)
        timeout_s = max(1.0, timeout_ms / 1000.0) if timeout_ms else None
        csv_text = self._run_tool(
            ["mdb-export", "-D", "%Y-%m-%d %H:%M:%S", str(file), canonical],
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

        if self.is_folder_mode:
            # Режим папки: каждый файл - отдельная прикрепленная база зеркала (P11.3),
            # SQL приходит с квалифицированными именами "файл.mdb"."таблица"
            folder = self._folder
            assert folder is not None
            for f in scan_mdb_folder(folder):
                key = f.name.casefold()
                if key in self._loaded_mirror_files:
                    continue
                schema_name = '"' + f.name.replace('"', '""') + '"'
                self._mirror.execute(f"ATTACH DATABASE ':memory:' AS {schema_name}")
                for tbl in self._list_tables_for_file(f):
                    cols_meta = self._list_columns_for_file(f, tbl.name)
                    headers, rows = self._read_file_table(f, tbl.name, timeout_ms=timeout_ms)
                    col_names = headers or [c.name for c in cols_meta]
                    type_map = {
                        c.name.casefold(): self._sqlite_col_type(c.data_type) for c in cols_meta
                    }
                    quoted_tbl = '"' + tbl.name.replace('"', '""') + '"'
                    self._mirror.execute(f"DROP TABLE IF EXISTS {schema_name}.{quoted_tbl}")
                    if col_names:
                        defs = ", ".join(
                            f'"{c.replace(chr(34), chr(34) * 2)}" '
                            f"{type_map.get(c.casefold(), 'TEXT')}"
                            for c in col_names
                        )
                        self._mirror.execute(
                            f"CREATE TABLE {schema_name}.{quoted_tbl} ({defs})"
                        )
                        if rows:
                            placeholders = ", ".join("?" for _ in col_names)
                            cols_sql = ", ".join(
                                f'"{c.replace(chr(34), chr(34) * 2)}"' for c in col_names
                            )
                            self._mirror.executemany(
                                f"INSERT INTO {schema_name}.{quoted_tbl} ({cols_sql}) "
                                f"VALUES ({placeholders})",
                                rows,
                            )
                self._mirror.commit()
                self._loaded_mirror_files.add(key)
            return self._mirror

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
        if self.is_folder_mode:
            # Папка читается через зеркало в памяти по любому бэкенду (P11.3):
            # SQL содержит квалифицированные имена "файл"."таблица"
            mirror = self._ensure_mirror(timeout_ms=timeout_ms)
            return self._mirror_select(mirror, sql, params, limit)
        if self._backend == "pyodbc":
            if not self.is_connected:
                self.connect()
            assert self._odbc_conn is not None
            started = monotonic()
            adapted_sql, param_list, sql_limit, sql_offset = _prepare_access_select(sql, params)
            effective_limit = sql_limit if sql_limit is not None else limit
            cur = self._odbc_conn.cursor()
            self._active_cursor = cur
            try:
                if param_list:
                    cur.execute(adapted_sql, *param_list)
                else:
                    cur.execute(adapted_sql)
                columns = [str(desc[0]) for desc in (cur.description or ())]
                all_rows = [list(row) for row in cur.fetchall()]
                if sql_offset > 0:
                    all_rows = all_rows[sql_offset:]
                truncated = False
                if (
                    effective_limit is not None
                    and effective_limit >= 0
                    and len(all_rows) > effective_limit
                ):
                    truncated = True
                    all_rows = all_rows[:effective_limit]
                return QueryResult(
                    columns=columns,
                    rows=all_rows,
                    row_count=len(all_rows),
                    duration_ms=int((monotonic() - started) * 1000),
                    truncated=truncated,
                )
            except Exception as exc:
                raise QueryExecutionError(
                    f"Ошибка выполнения SELECT в Access (pyodbc): {exc}"
                ) from exc
            finally:
                self._active_cursor = None
                try:
                    cur.close()
                except Exception:
                    pass

        mirror = self._ensure_mirror(timeout_ms=timeout_ms)
        return self._mirror_select(mirror, sql, params, limit)

    @staticmethod
    def _mirror_select(
        mirror: sqlite3.Connection,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None,
        limit: int | None,
    ) -> QueryResult:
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
        self._ensure_writable()
        if self.is_folder_mode:
            raise ReadOnlyViolationError(
                "Подключение к папке .mdb работает только на чтение; "
                "для изменения данных создайте подключение к отдельному файлу .mdb"
            )
        if self._backend != "pyodbc":
            raise ReadOnlyViolationError(
                "Через mdbtools на Linux доступен только режим чтения .mdb; "
                "запись поддерживается на Windows через pyodbc и драйвер Access"
            )
        if not self.is_connected:
            self.connect()
        assert self._odbc_conn is not None
        started = monotonic()
        adapted_sql = _quotes_to_brackets(sql.strip())
        param_list = (
            list(params)
            if isinstance(params, Sequence) and not isinstance(params, (str, bytes))
            else []
        )
        cur = self._odbc_conn.cursor()
        self._active_cursor = cur
        try:
            if param_list:
                cur.execute(adapted_sql, *param_list)
            else:
                cur.execute(adapted_sql)
            row_count = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
            return ExecuteResult(
                row_count=row_count,
                duration_ms=int((monotonic() - started) * 1000),
            )
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка изменения данных Access (pyodbc): {exc}") from exc
        finally:
            self._active_cursor = None
            try:
                cur.close()
            except Exception:
                pass

    def execute_script(
        self,
        script: str,
        timeout_ms: int | None = None,
    ) -> list[ExecuteResult]:
        self._ensure_writable()
        if self._backend != "pyodbc":
            raise ReadOnlyViolationError(
                "Через mdbtools на Linux доступен только режим чтения .mdb"
            )
        from app.db.adapters.sqlite import _split_sql_statements

        return [self.execute(stmt, timeout_ms=timeout_ms) for stmt in _split_sql_statements(script)]

    def begin(self) -> None:
        if self._backend == "pyodbc" and self._odbc_conn is not None:
            self._odbc_conn.autocommit = False
        self._in_transaction = True

    def commit(self) -> None:
        if self._backend == "pyodbc" and self._odbc_conn is not None and self._in_transaction:
            try:
                self._odbc_conn.commit()
            finally:
                self._odbc_conn.autocommit = True
        self._in_transaction = False

    def rollback(self) -> None:
        if self._backend == "pyodbc" and self._odbc_conn is not None and self._in_transaction:
            try:
                self._odbc_conn.rollback()
            finally:
                self._odbc_conn.autocommit = True
        self._in_transaction = False

    def cancel(self) -> bool:
        if self._active_cursor is not None:
            try:
                self._active_cursor.cancel()
                return True
            except Exception:
                return False
        return False


register_adapter("mdb", MdbAdapter)
