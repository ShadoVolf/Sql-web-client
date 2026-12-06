"""Репозиторий подключений к источникам данных в служебной БД (P1.9)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.errors import AppError
from app.core.security import decrypt_secret, encrypt_secret
from app.db.adapters.base import ConnectionConfig
from app.db.adapters.dbf_adapter import normalize_dbf_encoding
from app.db.service_db import service_db_session

ALLOWED_KINDS = ("mysql", "mssql", "sqlite", "db2", "mdb", "dbf")


@dataclass(slots=True)
class StoredConnection:
    """Публичное представление сохраненного подключения без открытого пароля."""

    id: int
    name: str
    kind: str
    params: dict[str, Any]
    has_password: bool
    read_only: bool
    created_at: str
    updated_at: str


def _row_to_stored(row: sqlite3.Row) -> StoredConnection:
    params_raw = row["params"] or "{}"
    try:
        params = json.loads(params_raw)
    except json.JSONDecodeError:
        params = {}
    return StoredConnection(
        id=int(row["id"]),
        name=str(row["name"]),
        kind=str(row["kind"]),
        params=params,
        has_password=bool(row["encrypted_password"]),
        read_only=bool(row["read_only"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _validate_kind(kind: str) -> str:
    normalized = kind.strip().lower()
    if normalized not in ALLOWED_KINDS:
        raise AppError(
            code="invalid_connection_kind",
            message=f"Неподдерживаемый тип подключения: {kind}",
            http_status=400,
        )
    return normalized


def build_connection_config(
    kind: str,
    params: dict[str, Any],
    password: str = "",
    read_only: bool = False,
) -> ConnectionConfig:
    """Преобразует параметры из БД или запроса в ConnectionConfig адаптера."""
    normalized_kind = _validate_kind(kind)
    extra = dict(params)
    host = str(extra.pop("host", "") or "")
    port_raw = extra.pop("port", None)
    port = int(port_raw) if port_raw not in (None, "") else None
    database = str(extra.pop("database", "") or "")
    username = str(extra.pop("username", "") or "")
    file_path = str(extra.pop("file_path", "") or "")
    if normalized_kind == "dbf":
        folder = str(extra.get("folder_path") or file_path or "").strip()
        if folder:
            extra["folder_path"] = folder
            if not file_path:
                file_path = folder
        extra["encoding"] = normalize_dbf_encoding(str(extra.get("encoding") or "cp866"))
    connect_timeout = float(extra.pop("connect_timeout", 10.0))
    query_timeout = float(extra.pop("query_timeout", 30.0))
    return ConnectionConfig(
        kind=normalized_kind,
        host=host,
        port=port,
        database=database,
        username=username,
        password=password,
        file_path=file_path,
        params=extra,
        read_only=read_only,
        connect_timeout=connect_timeout,
        query_timeout=query_timeout,
    )


def create_connection(
    name: str,
    kind: str,
    params: dict[str, Any] | None = None,
    password: str = "",
    read_only: bool = False,
    db_path: Path | None = None,
) -> StoredConnection:
    normalized_kind = _validate_kind(kind)
    clean_name = name.strip()
    if not clean_name:
        raise AppError(
            code="invalid_connection_name",
            message="Имя подключения не может быть пустым",
            http_status=400,
        )
    normalized_params = dict(params or {})
    if normalized_kind == "dbf":
        folder = str(
            normalized_params.get("folder_path") or normalized_params.get("file_path") or ""
        ).strip()
        if not folder:
            raise AppError(
                code="invalid_dbf_folder",
                message="Для подключения DBF нужно указать папку с файлами .dbf",
                http_status=400,
            )
        normalized_params["folder_path"] = folder
        normalized_params["encoding"] = normalize_dbf_encoding(
            str(normalized_params.get("encoding") or "cp866")
        )
    encrypted = encrypt_secret(password) if password else None
    params_json = json.dumps(normalized_params, ensure_ascii=False)
    try:
        with service_db_session(db_path) as conn:
            cur = conn.execute(
                "INSERT INTO connections (name, kind, params, encrypted_password, read_only) "
                "VALUES (?, ?, ?, ?, ?)",
                (clean_name, normalized_kind, params_json, encrypted, int(read_only)),
            )
            conn_id = cur.lastrowid
            row = conn.execute("SELECT * FROM connections WHERE id = ?", (conn_id,)).fetchone()
    except sqlite3.IntegrityError as exc:
        raise AppError(
            code="duplicate_connection",
            message=f"Подключение с именем '{clean_name}' уже существует",
            http_status=409,
        ) from exc
    assert row is not None
    return _row_to_stored(row)


def list_connections(db_path: Path | None = None) -> list[StoredConnection]:
    with service_db_session(db_path) as conn:
        rows = conn.execute("SELECT * FROM connections ORDER BY id").fetchall()
    return [_row_to_stored(row) for row in rows]


def get_connection(connection_id: int, db_path: Path | None = None) -> StoredConnection:
    with service_db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM connections WHERE id = ?", (connection_id,)).fetchone()
    if row is None:
        raise AppError(
            code="connection_not_found",
            message=f"Подключение id={connection_id} не найдено",
            http_status=404,
        )
    return _row_to_stored(row)


def get_connection_config(connection_id: int, db_path: Path | None = None) -> ConnectionConfig:
    with service_db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM connections WHERE id = ?", (connection_id,)).fetchone()
    if row is None:
        raise AppError(
            code="connection_not_found",
            message=f"Подключение id={connection_id} не найдено",
            http_status=404,
        )
    stored = _row_to_stored(row)
    encrypted = row["encrypted_password"] or ""
    password = decrypt_secret(encrypted) if encrypted else ""
    return build_connection_config(
        kind=stored.kind,
        params=stored.params,
        password=password,
        read_only=stored.read_only,
    )


def update_connection(
    connection_id: int,
    *,
    name: str | None = None,
    kind: str | None = None,
    params: dict[str, Any] | None = None,
    password: str | None = None,
    read_only: bool | None = None,
    db_path: Path | None = None,
) -> StoredConnection:
    with service_db_session(db_path) as conn:
        existing = conn.execute(
            "SELECT * FROM connections WHERE id = ?", (connection_id,)
        ).fetchone()
        if existing is None:
            raise AppError(
                code="connection_not_found",
                message=f"Подключение id={connection_id} не найдено",
                http_status=404,
            )

        new_name = name.strip() if name is not None else str(existing["name"])
        if not new_name:
            raise AppError(
                code="invalid_connection_name",
                message="Имя подключения не может быть пустым",
                http_status=400,
            )
        new_kind = _validate_kind(kind) if kind is not None else str(existing["kind"])
        new_params = (
            json.dumps(params, ensure_ascii=False)
            if params is not None
            else str(existing["params"])
        )
        if password is not None:
            new_encrypted = encrypt_secret(password) if password else None
        else:
            new_encrypted = existing["encrypted_password"]
        new_read_only = int(read_only) if read_only is not None else int(existing["read_only"])

        try:
            conn.execute(
                "UPDATE connections "
                "SET name = ?, kind = ?, params = ?, encrypted_password = ?, "
                "read_only = ?, updated_at = datetime('now') "
                "WHERE id = ?",
                (new_name, new_kind, new_params, new_encrypted, new_read_only, connection_id),
            )
        except sqlite3.IntegrityError as exc:
            raise AppError(
                code="duplicate_connection",
                message=f"Подключение с именем '{new_name}' уже существует",
                http_status=409,
            ) from exc
        row = conn.execute("SELECT * FROM connections WHERE id = ?", (connection_id,)).fetchone()
    assert row is not None
    return _row_to_stored(row)


def delete_connection(connection_id: int, db_path: Path | None = None) -> None:
    with service_db_session(db_path) as conn:
        cur = conn.execute("DELETE FROM connections WHERE id = ?", (connection_id,))
        if cur.rowcount == 0:
            raise AppError(
                code="connection_not_found",
                message=f"Подключение id={connection_id} не найдено",
                http_status=404,
            )
