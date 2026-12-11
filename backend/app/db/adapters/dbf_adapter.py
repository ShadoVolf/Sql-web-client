"""Адаптер для папок с файлами dBase/FoxPro (.dbf, .mdt) (P4.1, P4.2).

Расширение .mdt (аналог dBase IV, используется системами контроля/измерений)
поддерживается наравне с .dbf: структура заголовка совпадает, отличия только
в расширении файла. Каждый файл = одна таблица с именем файла без расширения.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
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

# Файловые расширения dBase-совместимых таблиц: .dbf (dBase III/IV, FoxPro)
# и .mdt (аналог DBF/dBase IV)
DBF_FILE_EXTENSIONS: tuple[str, ...] = (".dbf", ".mdt")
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


def _field_type_char(field_info: Any) -> str:
    raw_type = field_info.field_type
    return (chr(raw_type) if isinstance(raw_type, int) else str(raw_type)).upper()


def _dbf_type_to_sql(field_info: Any) -> tuple[str, int | None]:
    code = _field_type_char(field_info)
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


def _dbf_type_to_sqlite(field_info: Any) -> str:
    code = _field_type_char(field_info)
    decimals = int(field_info.decimal)
    if code in {"I", "+"} or (code == "N" and decimals == 0):
        return "INTEGER"
    if code in {"N", "F", "B", "O", "Y"}:
        return "REAL"
    return "TEXT"


def _normalize_dbf_cell_for_read(value: Any, field_info: Any) -> Any:
    if value is None:
        return None
    code = _field_type_char(field_info)
    if isinstance(value, str):
        return value.rstrip()
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if code == "L" and isinstance(value, bool):
        return int(value)
    return value


def _coerce_value_for_dbf(value: Any, field_info: Any) -> Any:
    code = _field_type_char(field_info)
    length = int(field_info.length)
    decimals = int(field_info.decimal)

    if value is None:
        if code in {"C", "V", "M"}:
            return ""
        return None

    if code in {"C", "V"}:
        return str(value)[:length]
    if code == "M":
        return str(value)
    if code in {"I", "+"} or (code == "N" and decimals == 0):
        if isinstance(value, str) and not value.strip():
            return None
        return int(float(value))
    if code in {"N", "F", "B", "O", "Y"}:
        if isinstance(value, str) and not value.strip():
            return None
        return float(value)
    if code == "L":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value).strip().lower()
        if text in {"1", "true", "t", "y", "yes", "да"}:
            return True
        if text in {"0", "false", "f", "n", "no", "нет"}:
            return False
        if not text:
            return None
        raise QueryExecutionError(f"Некорректное логическое значение для DBF: '{value}'")
    if code == "D":
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        text = str(value).strip()
        if not text:
            return None
        return date.fromisoformat(text[:10])
    if code == "T":
        if isinstance(value, datetime):
            return value
        if isinstance(value, date):
            return datetime(value.year, value.month, value.day)
        text = str(value).strip()
        if not text:
            return None
        return datetime.fromisoformat(text)
    return value


def _split_top_level_csv(text: str) -> list[str]:
    """Разбивает список аргументов по запятой вне скобок и строковых литералов."""
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_single:
            cur.append(ch)
            if ch == "'" and nxt == "'":
                cur.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            cur.append(ch)
            if ch == '"' and nxt == '"':
                cur.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            cur.append(ch)
        elif ch == '"':
            in_double = True
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _count_placeholders(expr: str) -> int:
    count = 0
    in_single = False
    in_double = False
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        nxt = expr[i + 1] if i + 1 < n else ""
        if in_single:
            if ch == "'" and nxt == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
        elif in_double:
            if ch == '"' and nxt == '"':
                i += 2
                continue
            if ch == '"':
                in_double = False
        elif ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "?":
            count += 1
        i += 1
    return count


def _unquote_ident(token: str) -> str:
    clean = token.strip()
    if len(clean) >= 2 and clean[0] == '"' and clean[-1] == '"':
        return clean[1:-1].replace('""', '"')
    if len(clean) >= 2 and clean[0] == "[" and clean[-1] == "]":
        return clean[1:-1].replace("]]", "]")
    if len(clean) >= 2 and clean[0] == "`" and clean[-1] == "`":
        return clean[1:-1].replace("``", "`")
    return clean


def _strip_outer_parens(text: str) -> str:
    s = text.strip()
    if s.startswith("(") and s.endswith(")"):
        return s[1:-1].strip()
    return s


# Ссылка вида dbf.<таблица> ("dbf"."x", dbf."x", "dbf".x, dbf.x) - псевдобаза
# "dbf" из list_databases перед именем таблицы. Экранированное имя таблицы
# может быть любым; голое - обычный идентификатор, возможно точечный, если
# запись выглядит как имя файла (dbf.measure.mdt). Имена вроде "010211-1a4"
# требуют кавычек и без префикса, голыми не пишутся.
_DBF_PSEUDO_SCHEMA_REF = re.compile(
    r"(?:\"dbf\"|\[dbf\]|`dbf`|dbf)\s*\.\s*"
    r"(\"(?:[^\"]|\"\")*\"|\[[^\]]*\]|`[^`]*`|"
    r"[A-Za-z_\u00A0-\uFFFF][A-Za-z0-9_$\u00A0-\uFFFF]*(?:\.[A-Za-z0-9_$\u00A0-\uFFFF]+)*)",
    re.IGNORECASE,
)
# Символы, после которых ссылка dbf.<имя> не может начинаться (иначе dbf -
# часть более длинного идентификатора, например mydbf.col).
_WORDISH = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$""]`')


def strip_dbf_pseudo_schema(sql: str) -> str:
    """Убирает псевдо-схему "dbf." из ссылок на таблицы в SQL DBF-адаптера.

    Дерево источников показывает единственную базу "dbf" (list_databases),
    поэтому оператор может написать FROM "dbf"."table" или FROM dbf."table".
    Таблицы зеркала лежат без схемы, и без перезаписи SQLite отвечал
    «no such table: dbf.<имя>». Правила:

    - одинарные строковые литералы не затрагиваются;
    - имя после точки экранировано - переносится как есть (кавычки SQLite);
    - запись вида dbf.<имя>.mdt/.dbf считается файловой, как в
      _resolve_dbf_file: "dbf.mdt" -> таблица "dbf" (файл dbf.mdt),
      "dbf.measure.mdt" -> таблица "measure" (файл measure.mdt);
    - голая точечная запись не файлового вида (dbf.a.x) не переписывается.
    """
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            # строковый литерал: копируем как есть, '' - экранированная кавычка
            out.append(ch)
            j = i + 1
            while j < n:
                out.append(sql[j])
                if sql[j] != "'":
                    j += 1
                    continue
                if j + 1 < n and sql[j + 1] == "'":
                    out.append(sql[j + 1])
                    j += 2
                    continue
                break  # закрывающая кавычка уже скопирована
            i = j + 1
            continue
        if ch.lower() != "d" and ch not in '"[`':
            out.append(ch)
            i += 1
            continue
        candidate = sql[i:]
        match = _DBF_PSEUDO_SCHEMA_REF.match(candidate)
        if match is None or (i > 0 and sql[i - 1] in _WORDISH and match.group(0)[0] in "dD"):
            out.append(ch)
            i += 1
            continue
        table_token = match.group(1)
        if table_token.startswith('"'):
            name = table_token[1:-1].replace('""', '"')
            quoted = True
        elif table_token.startswith("["):
            name = table_token[1:-1].replace("]]", "]")
            quoted = True
        elif table_token.startswith("`"):
            name = table_token[1:-1].replace("``", "`")
            quoted = True
        else:
            name = table_token
            quoted = False
        full = f"dbf.{name}"
        if full.lower().endswith(DBF_FILE_EXTENSIONS):
            # файловая запись: dbf.mdt -> "dbf", dbf.measure.mdt -> "measure"
            stem = full[: full.rfind(".")]
            name = stem.split(".", 1)[1] if "." in stem else stem
        elif not quoted and "." in name:
            # dbf.a.x - не файл и не простое имя, SQL не трогаем
            out.append(ch)
            i += 1
            continue
        out.append('"' + name.replace('"', '""') + '"')
        i += match.end()
    return "".join(out)


class DbfAdapter(ConnectionAdapter):
    """Адаптер папки с .dbf/.mdt файлами или отдельного файла (каждый файл = таблица).

    Режим файла (P11.2): подключение указывает путь к отдельному .dbf- или
    .mdt-файлу, и в списке таблиц оказывается ровно одна таблица с именем
    файла без расширения. Остальная логика (зеркало в памяти, запись,
    транзакции) не отличается от режима папки.
    """

    kind = "dbf"

    def __init__(self, config: ConnectionConfig) -> None:
        super().__init__(config)
        raw = str(
            config.params.get("folder_path") or config.file_path or config.database or ""
        ).strip()
        self._single_file: Path | None = None
        self._folder: Path | None = Path(raw) if raw else None
        if self._folder is not None and self._folder.suffix.lower() in DBF_FILE_EXTENSIONS:
            # Указан отдельный файл .dbf/.mdt, а не папка (P11.2)
            self._single_file = self._folder
            self._folder = self._folder.parent
        self._encoding = normalize_dbf_encoding(str(config.params.get("encoding") or "cp866"))
        self._connected = False
        self._mirror: sqlite3.Connection | None = None
        self._loaded_tables: set[str] = set()
        self._tx_backups: dict[Path, bytes] = {}

    @property
    def folder_path(self) -> Path:
        if self._folder is None:
            raise ConnectionFailedError(
                "Не указан файл или папка .dbf (params.file_path / params.folder_path)"
            )
        return self._folder

    @property
    def single_file(self) -> Path | None:
        """Путь к отдельному .dbf/.mdt файлу в режиме одного файла (P11.2)."""
        return self._single_file

    @property
    def encoding(self) -> str:
        return self._encoding

    @property
    def is_connected(self) -> bool:
        if self._single_file is not None:
            return self._connected and self._single_file.is_file()
        return self._connected and self._folder is not None and self._folder.is_dir()

    def connect(self) -> None:
        if self._single_file is not None:
            if not self._single_file.is_file():
                raise ConnectionFailedError(f"DBF-файл не найден: {self._single_file}")
        else:
            folder = self.folder_path
            if not folder.exists() or not folder.is_dir():
                raise ConnectionFailedError(f"Папка DBF не найдена: {folder}")
        self._connected = True
        self._reset_mirror()

    def list_source_files(self) -> list[Path]:
        """Список исходных файлов .dbf/.mdt источника (для UI и API)."""
        return self._scan_dbf_files()

    def close(self) -> None:
        self._close_mirror()
        self._tx_backups.clear()
        self._connected = False
        self._in_transaction = False

    def ping(self) -> bool:
        if self._single_file is not None:
            return self._single_file.is_file()
        return self._folder is not None and self._folder.is_dir()

    def test_connection(self) -> TestConnectionResult:
        started = monotonic()
        try:
            self.connect()
            files = self._scan_dbf_files()
            latency_ms = int((monotonic() - started) * 1000)
            if self._single_file is not None:
                ver = f"DBF-файл {self._single_file.name} ({self._encoding})"
            else:
                ver = f"DBF ({self._encoding}, файлов: {len(files)})"
            return TestConnectionResult(
                ok=True,
                latency_ms=latency_ms,
                server_version=ver,
            )
        except Exception as exc:
            latency_ms = int((monotonic() - started) * 1000)
            return TestConnectionResult(ok=False, latency_ms=latency_ms, error=str(exc))

    def _close_mirror(self) -> None:
        if self._mirror is not None:
            try:
                self._mirror.close()
            except Exception:
                pass
            self._mirror = None
        self._loaded_tables.clear()

    def _reset_mirror(self) -> None:
        self._close_mirror()
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.create_function("LOWER", 1, lambda s: None if s is None else str(s).lower())
        conn.create_function("UPPER", 1, lambda s: None if s is None else str(s).upper())
        self._mirror = conn

    def _ensure_mirror(self) -> sqlite3.Connection:
        if not self.is_connected:
            self.connect()
        if self._mirror is None:
            self._reset_mirror()
        assert self._mirror is not None
        for dbf_path in self._scan_dbf_files():
            key = dbf_path.stem.casefold()
            if key not in self._loaded_tables:
                self._load_table_into_mirror(dbf_path)
                self._loaded_tables.add(key)
        return self._mirror

    def _load_table_into_mirror(self, dbf_path: Path) -> None:
        assert self._mirror is not None
        table_name = dbf_path.stem
        quoted_tbl = '"' + table_name.replace('"', '""') + '"'
        self._mirror.execute(f"DROP TABLE IF EXISTS {quoted_tbl}")
        tbl = dbf.Table(str(dbf_path), codepage=self._encoding)
        tbl.open(mode=dbf.READ_ONLY)
        try:
            fields = list(tbl.field_names)
            infos = {fn: tbl.field_info(fn) for fn in fields}
            col_defs = [
                f'"{fn.replace(chr(34), chr(34) * 2)}" {_dbf_type_to_sqlite(infos[fn])}'
                for fn in fields
            ]
            self._mirror.execute(f"CREATE TABLE {quoted_tbl} ({', '.join(col_defs)})")
            if fields:
                placeholders = ", ".join("?" for _ in fields)
                col_list = ", ".join(f'"{fn.replace(chr(34), chr(34) * 2)}"' for fn in fields)
                insert_sql = (
                    f"INSERT INTO {quoted_tbl} (rowid, {col_list}) VALUES (?, {placeholders})"
                )
                batch: list[tuple[Any, ...]] = []
                for rec in tbl:
                    if dbf.is_deleted(rec):
                        continue
                    recno = int(dbf.recno(rec))
                    vals = [_normalize_dbf_cell_for_read(rec[fn], infos[fn]) for fn in fields]
                    batch.append((recno + 1, *vals))
                if batch:
                    self._mirror.executemany(insert_sql, batch)
            self._mirror.commit()
        finally:
            tbl.close()

    def _invalidate_table(self, table_name: str) -> None:
        self._loaded_tables.discard(table_name.casefold())

    def _scan_dbf_files(self) -> list[Path]:
        if self._single_file is not None:
            # Режим одного файла: в списке таблиц только он (P11.2)
            if not self._single_file.is_file():
                raise ConnectionFailedError(f"DBF-файл не найден: {self._single_file}")
            return [self._single_file]
        folder = self.folder_path
        if not folder.is_dir():
            raise ConnectionFailedError(f"Папка DBF не найдена: {folder}")
        items = [
            entry
            for entry in folder.iterdir()
            if entry.is_file() and entry.suffix.lower() in DBF_FILE_EXTENSIONS
        ]
        items.sort(key=lambda p: p.stem.lower())
        return items

    def _resolve_dbf_file(self, table: str) -> Path:
        clean = _unquote_ident(table.strip())
        # сначала срезаем dBase-расширение (.dbf/.mdt), иначе сплит
        # "schema.table" превратит "measure.mdt" в "mdt"
        if clean.lower().endswith(DBF_FILE_EXTENSIONS):
            clean = clean[: clean.rfind(".")]
        if "." in clean:
            _, clean = clean.split(".", 1)
            clean = _unquote_ident(clean.strip())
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

    def read_records(
        self,
        table: str,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> QueryResult:
        """Прямое чтение записей из .dbf файла через библиотеку dbf."""
        if not self.is_connected:
            self.connect()
        started = monotonic()
        dbf_path = self._resolve_dbf_file(table)
        tbl = dbf.Table(str(dbf_path), codepage=self._encoding)
        tbl.open(mode=dbf.READ_ONLY)
        try:
            fields = [str(fn) for fn in tbl.field_names]
            infos = {fn: tbl.field_info(fn) for fn in fields}
            rows: list[list[Any]] = []
            truncated = False
            idx = 0
            for rec in tbl:
                if dbf.is_deleted(rec):
                    continue
                if idx < offset:
                    idx += 1
                    continue
                if limit is not None and len(rows) >= limit:
                    truncated = True
                    break
                rows.append([_normalize_dbf_cell_for_read(rec[fn], infos[fn]) for fn in fields])
                idx += 1
            return QueryResult(
                columns=fields,
                rows=rows,
                row_count=len(rows),
                duration_ms=int((monotonic() - started) * 1000),
                truncated=truncated,
            )
        finally:
            tbl.close()

    def _backup_for_tx(self, dbf_path: Path) -> None:
        if not self._in_transaction:
            return
        if dbf_path not in self._tx_backups:
            self._tx_backups[dbf_path] = dbf_path.read_bytes()
        for ext in (".fpt", ".dbt", ".FPT", ".DBT"):
            memo = dbf_path.with_suffix(ext)
            if memo.exists() and memo not in self._tx_backups:
                self._tx_backups[memo] = memo.read_bytes()

    @staticmethod
    def _canonical_field_map(tbl: dbf.Table) -> dict[str, str]:
        return {str(fn).casefold(): str(fn) for fn in tbl.field_names}

    def insert_record(self, table: str, values: dict[str, Any]) -> int:
        """Добавляет новую запись напрямую в .dbf файл."""
        self._ensure_writable()
        if not self.is_connected:
            self.connect()
        dbf_path = self._resolve_dbf_file(table)
        self._backup_for_tx(dbf_path)
        tbl = dbf.Table(str(dbf_path), codepage=self._encoding)
        tbl.open(mode=dbf.READ_WRITE)
        try:
            fmap = self._canonical_field_map(tbl)
            record_data: dict[str, Any] = {}
            for key, raw_val in values.items():
                canonical = fmap.get(key.casefold())
                if canonical is None:
                    raise QueryExecutionError(f"Поле '{key}' не найдено в DBF '{dbf_path.name}'")
                info = tbl.field_info(canonical)
                record_data[canonical] = _coerce_value_for_dbf(raw_val, info)
            tbl.append(record_data)
            self._invalidate_table(dbf_path.stem)
            return 1
        except QueryExecutionError:
            raise
        except Exception as exc:
            raise QueryExecutionError(
                f"Ошибка добавления записи в DBF '{dbf_path.name}': {exc}"
            ) from exc
        finally:
            tbl.close()

    def _eval_sql_expr(self, expr: str, expr_params: Sequence[Any]) -> Any:
        mirror = self._ensure_mirror()
        try:
            row = mirror.execute(f"SELECT {expr}", tuple(expr_params)).fetchone()
            return row[0] if row else None
        except sqlite3.Error as exc:
            raise QueryExecutionError(f"Некорректное SQL-выражение '{expr}': {exc}") from exc

    def _matching_recnos(
        self, table: str, where_sql: str | None, params: Sequence[Any]
    ) -> list[int]:
        mirror = self._ensure_mirror()
        quoted_tbl = '"' + table.replace('"', '""') + '"'
        sql = f"SELECT rowid FROM {quoted_tbl}"
        if where_sql:
            sql += f" WHERE {where_sql}"
        try:
            rows = mirror.execute(sql, tuple(params)).fetchall()
        except sqlite3.Error as exc:
            raise QueryExecutionError(f"Ошибка условия WHERE для DBF '{table}': {exc}") from exc
        return [int(r[0]) - 1 for r in rows]

    def select(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        limit: int | None = None,
        timeout_ms: int | None = None,
    ) -> QueryResult:
        mirror = self._ensure_mirror()
        started = monotonic()
        try:
            # Псевдо-схема "dbf." (имя базы из list_databases) допустима в SQL
            # оператора и убирается до передачи в зеркало SQLite.
            cursor = mirror.execute(strip_dbf_pseudo_schema(sql), params or ())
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
            return QueryResult(
                columns=columns,
                rows=rows,
                row_count=len(rows),
                duration_ms=int((monotonic() - started) * 1000),
                truncated=truncated,
            )
        except sqlite3.Error as exc:
            raise QueryExecutionError(f"Ошибка чтения DBF: {exc}") from exc

    def execute(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        timeout_ms: int | None = None,
    ) -> ExecuteResult:
        self._ensure_writable()
        if not self.is_connected:
            self.connect()
        started = monotonic()
        param_list = (
            list(params)
            if isinstance(params, Sequence) and not isinstance(params, (str, bytes))
            else []
        )
        clean_sql = sql.strip().rstrip(";")

        ins_match = re.match(
            r"^INSERT\s+INTO\s+([^(]+?)\s*(?:\(([^)]*)\)\s*)?(?:VALUES\s*(\(.+\))|DEFAULT\s+VALUES)$",
            clean_sql,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if ins_match:
            dbf_path = self._resolve_dbf_file(ins_match.group(1))
            cols_raw = ins_match.group(2)
            vals_raw = ins_match.group(3)
            if vals_raw is None:
                affected = self.insert_record(dbf_path.stem, {})
                return ExecuteResult(
                    row_count=affected, duration_ms=int((monotonic() - started) * 1000)
                )
            cols_meta = self.list_columns(dbf_path.stem)
            col_names = (
                [_unquote_ident(c) for c in _split_top_level_csv(cols_raw)]
                if cols_raw
                else [c.name for c in cols_meta]
            )
            val_exprs = _split_top_level_csv(_strip_outer_parens(vals_raw))
            if len(col_names) != len(val_exprs):
                raise QueryExecutionError("Количество колонок и значений в INSERT не совпадает")
            offset = 0
            values_map: dict[str, Any] = {}
            for col, expr in zip(col_names, val_exprs, strict=True):
                n_ph = _count_placeholders(expr)
                expr_params = param_list[offset : offset + n_ph]
                offset += n_ph
                values_map[col] = self._eval_sql_expr(expr, expr_params)
            affected = self.insert_record(dbf_path.stem, values_map)
            return ExecuteResult(
                row_count=affected, duration_ms=int((monotonic() - started) * 1000)
            )

        upd_match = re.match(
            r"^UPDATE\s+([^\s]+)\s+SET\s+(.+?)(?:\s+WHERE\s+(.+))?$",
            clean_sql,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if upd_match:
            dbf_path = self._resolve_dbf_file(upd_match.group(1))
            set_raw = upd_match.group(2)
            where_raw = upd_match.group(3)
            assignments = _split_top_level_csv(set_raw)
            offset = 0
            updates: dict[str, Any] = {}
            for item in assignments:
                if "=" not in item:
                    raise QueryExecutionError(f"Некорректное присваивание SET: {item}")
                col_part, expr = item.split("=", 1)
                col_name = _unquote_ident(col_part)
                n_ph = _count_placeholders(expr)
                expr_params = param_list[offset : offset + n_ph]
                offset += n_ph
                updates[col_name] = self._eval_sql_expr(expr.strip(), expr_params)
            where_params = param_list[offset:]
            recnos = self._matching_recnos(dbf_path.stem, where_raw, where_params)
            if not recnos:
                return ExecuteResult(row_count=0, duration_ms=int((monotonic() - started) * 1000))
            self._backup_for_tx(dbf_path)
            tbl = dbf.Table(str(dbf_path), codepage=self._encoding)
            tbl.open(mode=dbf.READ_WRITE)
            try:
                fmap = self._canonical_field_map(tbl)
                coerced_updates: dict[str, Any] = {}
                for key, raw_val in updates.items():
                    canonical = fmap.get(key.casefold())
                    if canonical is None:
                        raise QueryExecutionError(
                            f"Поле '{key}' не найдено в DBF '{dbf_path.name}'"
                        )
                    coerced_updates[canonical] = _coerce_value_for_dbf(
                        raw_val, tbl.field_info(canonical)
                    )
                for recno in recnos:
                    with tbl[recno] as rec:
                        for canonical, val in coerced_updates.items():
                            rec[canonical] = val
                self._invalidate_table(dbf_path.stem)
                return ExecuteResult(
                    row_count=len(recnos),
                    duration_ms=int((monotonic() - started) * 1000),
                )
            except QueryExecutionError:
                raise
            except Exception as exc:
                raise QueryExecutionError(
                    f"Ошибка обновления DBF '{dbf_path.name}': {exc}"
                ) from exc
            finally:
                tbl.close()

        del_match = re.match(
            r"^DELETE\s+FROM\s+([^\s]+)(?:\s+WHERE\s+(.+))?$",
            clean_sql,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if del_match:
            dbf_path = self._resolve_dbf_file(del_match.group(1))
            where_raw = del_match.group(2)
            recnos = self._matching_recnos(dbf_path.stem, where_raw, param_list)
            if not recnos:
                return ExecuteResult(row_count=0, duration_ms=int((monotonic() - started) * 1000))
            self._backup_for_tx(dbf_path)
            tbl = dbf.Table(str(dbf_path), codepage=self._encoding)
            tbl.open(mode=dbf.READ_WRITE)
            try:
                for recno in sorted(recnos, reverse=True):
                    dbf.delete(tbl[recno])
                tbl.pack()
                self._invalidate_table(dbf_path.stem)
                return ExecuteResult(
                    row_count=len(recnos),
                    duration_ms=int((monotonic() - started) * 1000),
                )
            except Exception as exc:
                raise QueryExecutionError(
                    f"Ошибка удаления записей в DBF '{dbf_path.name}': {exc}"
                ) from exc
            finally:
                tbl.close()

        raise QueryExecutionError(
            "Для DBF поддерживаются только операции SELECT, INSERT, UPDATE и DELETE"
        )

    def execute_script(
        self,
        script: str,
        timeout_ms: int | None = None,
    ) -> list[ExecuteResult]:
        self._ensure_writable()
        from app.db.adapters.sqlite import _split_sql_statements

        return [self.execute(stmt, timeout_ms=timeout_ms) for stmt in _split_sql_statements(script)]

    def begin(self) -> None:
        self._in_transaction = True
        self._tx_backups.clear()

    def commit(self) -> None:
        self._tx_backups.clear()
        self._in_transaction = False

    def rollback(self) -> None:
        try:
            for path, raw_bytes in self._tx_backups.items():
                path.write_bytes(raw_bytes)
        finally:
            self._tx_backups.clear()
            self._in_transaction = False
            self._reset_mirror()


register_adapter("dbf", DbfAdapter)
