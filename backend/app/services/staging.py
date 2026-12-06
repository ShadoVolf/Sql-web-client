"""Импорт файловых источников (.dbf, .mdb) в staging SQLite и управление staging (Этап 4)."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from time import monotonic
from typing import Any

import dbf

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.adapters.base import create_adapter
from app.db.adapters.dbf_adapter import (
    DbfAdapter,
    _dbf_type_to_sqlite,
    _normalize_dbf_cell_for_read,
)
from app.services.connections import (
    StoredConnection,
    create_connection,
    get_connection,
    get_connection_config,
)


def ensure_staging_dir() -> Path:
    """Создает и возвращает каталог для staging SQLite файлов."""
    staging_dir = get_settings().staging_dir
    staging_dir.mkdir(parents=True, exist_ok=True)
    return staging_dir


def _quote_sqlite_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _unique_staging_name(base_name: str, db_path: Path | None = None) -> str:
    from app.services.connections import list_connections

    existing = {c.name for c in list_connections(db_path=db_path)}
    if base_name not in existing:
        return base_name
    suffix = uuid.uuid4().hex[:6]
    return f"{base_name} #{suffix}"


def _create_staging_connection(
    *,
    name: str,
    staging_file: Path,
    source_kind: str,
    source_connection_id: int | None,
    extra_params: dict[str, Any] | None = None,
    db_path: Path | None = None,
) -> StoredConnection:
    params: dict[str, Any] = {
        "file_path": str(staging_file),
        "staging": True,
        "source_kind": source_kind,
        "created_at": datetime.now(UTC).isoformat(),
    }
    if source_connection_id is not None:
        params["source_connection_id"] = source_connection_id
    if extra_params:
        params.update(extra_params)

    unique_name = _unique_staging_name(name, db_path=db_path)
    return create_connection(
        name=unique_name,
        kind="sqlite",
        params=params,
        read_only=True,
        db_path=db_path,
    )


def import_dbf_to_staging(
    connection_id: int,
    *,
    tables: list[str] | None = None,
    staging_name: str | None = None,
    batch_size: int = 1000,
) -> dict[str, Any]:
    """Импортирует все или выбранные .dbf файлы подключения в staging SQLite БД."""
    started = monotonic()
    source_conn = get_connection(connection_id)
    if source_conn.kind != "dbf":
        raise AppError(
            code="invalid_source_kind",
            message=f"Подключение id={connection_id} имеет тип '{source_conn.kind}', ожидается 'dbf'",
            http_status=400,
        )

    config = get_connection_config(connection_id)
    adapter = DbfAdapter(config)
    adapter.connect()
    staging_dir = ensure_staging_dir()
    staging_file = staging_dir / f"dbf_{connection_id}_{uuid.uuid4().hex[:8]}.db"

    imported_tables: list[dict[str, Any]] = []
    total_rows = 0

    try:
        available = adapter.list_tables()
        if tables:
            wanted = {t.strip().casefold() for t in tables if t.strip()}
            selected = [t for t in available if t.name.casefold() in wanted]
            if not selected:
                raise AppError(
                    code="table_not_found",
                    message="Ни одна из указанных DBF-таблиц не найдена для импорта",
                    http_status=404,
                )
        else:
            selected = available

        sqlite_conn = sqlite3.connect(staging_file)
        try:
            sqlite_conn.execute("PRAGMA journal_mode = WAL")
            sqlite_conn.execute("PRAGMA synchronous = NORMAL")

            for tbl_info in selected:
                dbf_path = adapter._resolve_dbf_file(tbl_info.name)
                tbl = dbf.Table(str(dbf_path), codepage=adapter.encoding)
                tbl.open(mode=dbf.READ_ONLY)
                table_rows = 0
                try:
                    fields = [str(fn) for fn in tbl.field_names]
                    infos = {fn: tbl.field_info(fn) for fn in fields}
                    quoted_tbl = _quote_sqlite_ident(tbl_info.name)
                    sqlite_conn.execute(f"DROP TABLE IF EXISTS {quoted_tbl}")

                    if fields:
                        col_defs = [
                            f"{_quote_sqlite_ident(fn)} {_dbf_type_to_sqlite(infos[fn])}"
                            for fn in fields
                        ]
                        sqlite_conn.execute(f"CREATE TABLE {quoted_tbl} ({', '.join(col_defs)})")
                        placeholders = ", ".join("?" for _ in fields)
                        cols_sql = ", ".join(_quote_sqlite_ident(fn) for fn in fields)
                        insert_sql = (
                            f"INSERT INTO {quoted_tbl} ({cols_sql}) VALUES ({placeholders})"
                        )
                        batch: list[tuple[Any, ...]] = []
                        for rec in tbl:
                            if dbf.is_deleted(rec):
                                continue
                            batch.append(
                                tuple(
                                    _normalize_dbf_cell_for_read(rec[fn], infos[fn])
                                    for fn in fields
                                )
                            )
                            if len(batch) >= batch_size:
                                sqlite_conn.executemany(insert_sql, batch)
                                table_rows += len(batch)
                                batch.clear()
                        if batch:
                            sqlite_conn.executemany(insert_sql, batch)
                            table_rows += len(batch)
                    sqlite_conn.commit()
                finally:
                    tbl.close()

                imported_tables.append({"table": tbl_info.name, "rows": table_rows})
                total_rows += table_rows
        finally:
            sqlite_conn.close()

        default_name = staging_name or f"{source_conn.name} [staging DBF]"
        staging_conn = _create_staging_connection(
            name=default_name,
            staging_file=staging_file,
            source_kind="dbf",
            source_connection_id=connection_id,
            extra_params={"encoding": adapter.encoding},
        )
    except Exception:
        if staging_file.exists():
            staging_file.unlink(missing_ok=True)
        raise
    finally:
        adapter.close()

    duration_ms = int((monotonic() - started) * 1000)
    return {
        "staging_connection_id": staging_conn.id,
        "staging_connection_name": staging_conn.name,
        "file_path": str(staging_file),
        "tables": imported_tables,
        "total_rows": total_rows,
        "duration_ms": duration_ms,
    }


def convert_mdb_type_to_sqlite(data_type: str) -> str:
    """Конвертирует тип колонки MS Access / mdbtools в тип SQLite."""
    upper = data_type.strip().upper()
    if any(tok in upper for tok in ("INT", "COUNTER", "LONG", "BYTE", "BOOL", "BIT", "YESNO")):
        return "INTEGER"
    if any(
        tok in upper
        for tok in ("REAL", "FLOAT", "DOUBLE", "SINGLE", "NUMERIC", "DECIMAL", "CURRENCY", "MONEY")
    ):
        return "REAL"
    if any(tok in upper for tok in ("BLOB", "OLE", "BINARY")):
        return "BLOB"
    return "TEXT"


def _coerce_value_for_sqlite(value: Any, sqlite_type: str) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, memoryview):
        return bytes(value)
    if sqlite_type == "INTEGER":
        if isinstance(value, str):
            txt = value.strip()
            if not txt:
                return None
            low = txt.lower()
            if low in {"true", "yes", "t", "y"}:
                return 1
            if low in {"false", "no", "f", "n"}:
                return 0
            try:
                return int(float(txt))
            except ValueError:
                return txt
        if isinstance(value, float):
            return int(value)
    if sqlite_type == "REAL":
        if isinstance(value, str):
            txt = value.strip()
            if not txt:
                return None
            try:
                return float(txt)
            except ValueError:
                return txt
    return value


def import_mdb_to_staging(
    connection_id: int,
    *,
    tables: list[str] | None = None,
    staging_name: str | None = None,
    batch_size: int = 1000,
) -> dict[str, Any]:
    """Импортирует структуру и данные .mdb в staging SQLite с конвертацией типов (P4.6)."""
    started = monotonic()
    source_conn = get_connection(connection_id)
    if source_conn.kind != "mdb":
        raise AppError(
            code="invalid_source_kind",
            message=f"Подключение id={connection_id} имеет тип '{source_conn.kind}', ожидается 'mdb'",
            http_status=400,
        )

    config = get_connection_config(connection_id)
    adapter = create_adapter(config)
    adapter.connect()
    staging_dir = ensure_staging_dir()
    staging_file = staging_dir / f"mdb_{connection_id}_{uuid.uuid4().hex[:8]}.db"

    imported_tables: list[dict[str, Any]] = []
    total_rows = 0

    try:
        available = adapter.list_tables()
        if tables:
            wanted = {t.strip().casefold() for t in tables if t.strip()}
            selected = [t for t in available if t.name.casefold() in wanted]
            if not selected:
                raise AppError(
                    code="table_not_found",
                    message="Ни одна из указанных MDB-таблиц не найдена для импорта",
                    http_status=404,
                )
        else:
            selected = available

        sqlite_conn = sqlite3.connect(staging_file)
        try:
            sqlite_conn.execute("PRAGMA journal_mode = WAL")
            sqlite_conn.execute("PRAGMA synchronous = NORMAL")

            for tbl_info in selected:
                cols_meta = adapter.list_columns(tbl_info.name)
                if hasattr(adapter, "read_table_data"):
                    headers, raw_rows = adapter.read_table_data(tbl_info.name)
                else:
                    qres = adapter.select(f"SELECT * FROM {_quote_sqlite_ident(tbl_info.name)}")
                    headers, raw_rows = qres.columns, qres.rows

                col_names = headers or [c.name for c in cols_meta]
                meta_by_name = {c.name.casefold(): c for c in cols_meta}
                quoted_tbl = _quote_sqlite_ident(tbl_info.name)
                sqlite_conn.execute(f"DROP TABLE IF EXISTS {quoted_tbl}")

                if col_names:
                    col_defs: list[str] = []
                    sqlite_types: list[str] = []
                    pk_cols: list[str] = []
                    for col_name in col_names:
                        meta = meta_by_name.get(col_name.casefold())
                        sq_type = convert_mdb_type_to_sqlite(meta.data_type if meta else "TEXT")
                        sqlite_types.append(sq_type)
                        null_sql = " NOT NULL" if (meta and not meta.nullable) else ""
                        if meta and meta.primary_key:
                            pk_cols.append(col_name)
                        col_defs.append(f"{_quote_sqlite_ident(col_name)} {sq_type}{null_sql}")

                    if pk_cols:
                        pk_list = ", ".join(_quote_sqlite_ident(c) for c in pk_cols)
                        col_defs.append(f"PRIMARY KEY ({pk_list})")

                    sqlite_conn.execute(f"CREATE TABLE {quoted_tbl} ({', '.join(col_defs)})")

                    placeholders = ", ".join("?" for _ in col_names)
                    cols_sql = ", ".join(_quote_sqlite_ident(c) for c in col_names)
                    insert_sql = f"INSERT INTO {quoted_tbl} ({cols_sql}) VALUES ({placeholders})"

                    table_rows = 0
                    batch: list[tuple[Any, ...]] = []
                    for row in raw_rows:
                        batch.append(
                            tuple(
                                _coerce_value_for_sqlite(row[idx], sqlite_types[idx])
                                for idx in range(len(col_names))
                            )
                        )
                        if len(batch) >= batch_size:
                            sqlite_conn.executemany(insert_sql, batch)
                            table_rows += len(batch)
                            batch.clear()
                    if batch:
                        sqlite_conn.executemany(insert_sql, batch)
                        table_rows += len(batch)
                    sqlite_conn.commit()
                else:
                    table_rows = 0

                imported_tables.append({"table": tbl_info.name, "rows": table_rows})
                total_rows += table_rows
        finally:
            sqlite_conn.close()

        default_name = staging_name or f"{source_conn.name} [staging MDB]"
        staging_conn = _create_staging_connection(
            name=default_name,
            staging_file=staging_file,
            source_kind="mdb",
            source_connection_id=connection_id,
        )
    except Exception:
        if staging_file.exists():
            staging_file.unlink(missing_ok=True)
        raise
    finally:
        adapter.close()

    duration_ms = int((monotonic() - started) * 1000)
    return {
        "staging_connection_id": staging_conn.id,
        "staging_connection_name": staging_conn.name,
        "file_path": str(staging_file),
        "tables": imported_tables,
        "total_rows": total_rows,
        "duration_ms": duration_ms,
    }
