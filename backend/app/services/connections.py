"""Репозиторий подключений к источникам данных в служебной БД (P1.9).

С Этапа 8 у подключений есть min_role (P8.6): минимальная роль пользователя,
при которой подключение видно и доступно (viewer < editor < admin).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.auth import ROLE_RANK
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import decrypt_secret, encrypt_secret
from app.db.adapters.base import ConnectionConfig
from app.db.adapters.dbf_adapter import DBF_FILE_EXTENSIONS, normalize_dbf_encoding
from app.db.adapters.sqlite import SQLITE_FOLDER_EXTENSIONS as SQLITE_FILE_EXTENSIONS
from app.db.service_db import service_db_session

ALLOWED_KINDS = ("mysql", "mssql", "sqlite", "db2", "mdb", "dbf")


def unique_connection_name(base: str, *, db_path: Path | None = None) -> str:
    """Возвращает свободное имя подключения: base, base (2), base (3), ...

    При совпадении с существующим именем (сравнение без учета регистра)
    добавляется числовой индекс в первом свободном номере, как в проводнике.
    Используется для файловых подключений (.dbf/.mdt/.mdb), имя которых
    генерируется по имени файла (Этап 15).
    """
    clean = base.strip() or "Подключение"
    existing = {c.name.strip().casefold() for c in list_connections(db_path=db_path)}
    if clean.casefold() not in existing:
        return clean
    index = 2
    while f"{clean} ({index})".casefold() in existing:
        index += 1
    return f"{clean} ({index})"


@dataclass(slots=True)
class StoredConnection:
    """Публичное представление сохраненного подключения без открытого пароля."""

    id: int
    name: str
    kind: str
    params: dict[str, Any]
    has_password: bool
    read_only: bool
    min_role: str
    created_at: str
    updated_at: str


def _row_to_stored(row: sqlite3.Row) -> StoredConnection:
    params_raw = row["params"] or "{}"
    try:
        params = json.loads(params_raw)
    except json.JSONDecodeError:
        params = {}
    keys = row.keys() if hasattr(row, "keys") else []
    min_role = str(row["min_role"]) if "min_role" in keys else "viewer"
    return StoredConnection(
        id=int(row["id"]),
        name=str(row["name"]),
        kind=str(row["kind"]),
        params=params,
        has_password=bool(row["encrypted_password"]),
        read_only=bool(row["read_only"]),
        min_role=min_role if min_role in ROLE_RANK else "viewer",
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _validate_min_role(min_role: str) -> str:
    normalized = min_role.strip().lower()
    if normalized not in ROLE_RANK:
        raise AppError(
            code="invalid_role",
            message=f"Минимальная роль подключения должна быть одной из: {', '.join(ROLE_RANK)}",
            http_status=400,
        )
    return normalized


def connection_visible_for(stored: StoredConnection, role: str) -> bool:
    """Подключение видно ролям не ниже его min_role (P8.6)."""
    return ROLE_RANK.get(role, -1) >= ROLE_RANK.get(stored.min_role, 0)


def ensure_connection_access(stored: StoredConnection, role: str) -> None:
    """Скрывает подключение от ролей ниже min_role; ошибка 404 не раскрывает факт."""
    if not connection_visible_for(stored, role):
        raise AppError(
            code="connection_not_found",
            message=f"Подключение id={stored.id} не найдено",
            http_status=404,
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
    """Преобразует параметры из БД или запроса в ConnectionConfig адаптера.

    SQLite (P11.1) и MDB (P11.3) принимают и файл, и папку: folder_path
    остается в params, file_path передается как путь (файл или каталог).
    """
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


def _dbf_auto_name_from_path(params: dict[str, Any]) -> str:
    """Имя подключения dbf по пути: файл - stem, папка - последний сегмент.

    Для файла 010211-1a4.MDT имя станет "010211-1a4", для папки
    /data/measure - "measure" (Этап 15).
    """
    raw = str(params.get("folder_path") or params.get("file_path") or "").strip().rstrip("/\\")
    if not raw:
        return ""
    candidate = Path(raw).name
    if candidate.lower().endswith(DBF_FILE_EXTENSIONS) and "." in candidate:
        candidate = candidate[: candidate.rfind(".")]
    return candidate


def _ensure_not_service_db(target: str) -> None:
    """Запрещает пользовательское подключение к служебной БД сервера.

    Служебная БД (пользователи, подключения, задания, журналы) не должна
    открываться как обычный источник данных: запись в нее через грид или
    SQL-запросы ломает состояние сервера (Этап 20).
    """
    try:
        candidate = Path(target).resolve()
        service_db = Path(get_settings().database_path).resolve()
    except OSError:
        return
    if candidate == service_db:
        raise AppError(
            code="sqlite_service_db_forbidden",
            message=(
                "Файл служебной БД сервера не может использоваться "
                "как пользовательское подключение"
            ),
            http_status=400,
        )


def _sqlite_target_is_folder_error(target: str) -> AppError:
    """Ошибка «выбрана папка вместо файла БД» с подсказкой, что делать.

    Возникает при создании новой БД в режиме одного файла, когда путь
    указывает на существующий каталог (например, папку выбрали в обозревателе
    на странице настроек). Режим «Папка» + имя нового файла БД - штатный
    способ создать БД внутри существующей папки (Этап 24).
    """
    return AppError(
        code="sqlite_target_is_folder",
        message=(
            f"Путь указывает на существующую папку, а не на файл БД: {target}. "
            "Чтобы создать новую БД внутри нее, включите режим «Папка», отметьте "
            "«Создать новую БД в этой папке» и укажите имя файла, либо впишите "
            "полный путь к будущему файлу (например /папка/новая.db)"
        ),
        http_status=400,
    )


def _create_sqlite_database(file_path: str) -> None:
    """Создает новый файл БД SQLite по указанному пути (Этап 20, Этап 22).

    Недостающие каталоги в пути создаются автоматически (parents=True), чтобы
    новую БД можно было создать прямо в указанной папке, еще не существующей
    на сервере. Файл создается пустым (нулевая версия схемы); таблицы
    добавляются дальше штатными средствами - вкладками «Таблицы» или
    «SQL-запросы».
    """
    candidate = Path(file_path)
    if candidate.exists():
        if candidate.is_dir():
            # Выбрана папка вместо файла: раньше это выдавало вводящее в
            # заблуждение «Файл БД уже существует» (дефект Этапа 24)
            raise _sqlite_target_is_folder_error(file_path)
        raise AppError(
            code="sqlite_file_exists",
            message=f"Файл БД уже существует: {file_path}",
            http_status=400,
        )
    # допустимые расширения файла БД: .db / .sqlite / .sqlite3 / .db3;
    # имя без расширения получает .db, чтобы файл распознавался в режиме папки
    suffix = candidate.suffix.lower()
    if suffix not in SQLITE_FILE_EXTENSIONS:
        candidate = candidate.with_suffix(candidate.suffix + ".db")
    try:
        candidate.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AppError(
            code="sqlite_create_failed",
            message=f"Не удалось создать каталог для новой БД: {exc}",
            http_status=400,
        ) from exc
    try:
        conn = sqlite3.connect(str(candidate))
        try:
            conn.execute("PRAGMA user_version = 1")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise AppError(
            code="sqlite_create_failed",
            message=f"Не удалось создать файл БД SQLite: {exc}",
            http_status=400,
        ) from exc


def create_connection(
    name: str,
    kind: str,
    params: dict[str, Any] | None = None,
    password: str = "",
    read_only: bool = False,
    min_role: str = "viewer",
    db_path: Path | None = None,
) -> StoredConnection:
    normalized_kind = _validate_kind(kind)
    normalized_min_role = _validate_min_role(min_role)
    clean_name = name.strip()
    if normalized_kind == "dbf" and not clean_name:
        # Имя dbf-подключения генерируется по имени файла/папки (Этап 15)
        clean_name = _dbf_auto_name_from_path(dict(params or {}))
    if not clean_name:
        raise AppError(
            code="invalid_connection_name",
            message="Имя подключения не может быть пустым",
            http_status=400,
        )
    if normalized_kind == "dbf":
        # Дубликат имени dbf-подключения не ошибка: добавляем числовой индекс
        clean_name = unique_connection_name(clean_name, db_path=db_path)
    normalized_params = dict(params or {})
    if normalized_kind == "dbf":
        # DBF: файл .dbf или папка с файлами (P11.2)
        path = str(
            normalized_params.get("folder_path") or normalized_params.get("file_path") or ""
        ).strip()
        if not path:
            raise AppError(
                code="invalid_dbf_folder",
                message="Для подключения DBF укажите файл .dbf или папку с файлами .dbf",
                http_status=400,
            )
        normalized_params["folder_path"] = path
        normalized_params["encoding"] = normalize_dbf_encoding(
            str(normalized_params.get("encoding") or "cp866")
        )
    elif normalized_kind == "sqlite":
        # SQLite: файл БД или папка с файлами БД (P11.1); создание нового
        # файла БД - по флагу create_new (Этап 20, Этап 22)
        target = str(
            normalized_params.get("file_path")
            or normalized_params.get("folder_path")
            or normalized_params.get("database")
            or ""
        ).strip()
        if not target:
            raise AppError(
                code="invalid_sqlite_target",
                message="Для подключения SQLite укажите файл БД или папку с файлами БД",
                http_status=400,
            )
        _ensure_not_service_db(target)
        create_new = bool(normalized_params.pop("create_new", False))
        if create_new:
            new_db_name = str(normalized_params.pop("new_db_name", "") or "").strip()
            if normalized_params.get("folder_path") and not normalized_params.get("file_path"):
                # Создание новой БД в выбранной папке (Этап 22): подключение
                # работает с папкой, новый файл БД создается в ней и
                # подхватывается как отдельная база в дереве метаданных
                if not new_db_name:
                    raise AppError(
                        code="invalid_sqlite_target",
                        message="Укажите имя нового файла БД для создания в папке",
                        http_status=400,
                    )
                if Path(new_db_name).name != new_db_name or not new_db_name.strip():
                    raise AppError(
                        code="sqlite_invalid_db_name",
                        message="Имя нового файла БД не может содержать путь",
                        http_status=400,
                    )
                new_file = Path(target) / new_db_name
                _ensure_not_service_db(str(new_file))
                _create_sqlite_database(str(new_file))
            else:
                if not normalized_params.get("file_path"):
                    raise AppError(
                        code="invalid_sqlite_target",
                        message="Создание новой БД доступно только в режиме одного файла",
                        http_status=400,
                    )
                _create_sqlite_database(target)
    elif normalized_kind == "mdb":
        # MDB: файл .mdb/.accdb или папка с файлами (P11.3)
        target = str(
            normalized_params.get("file_path")
            or normalized_params.get("folder_path")
            or normalized_params.get("database")
            or ""
        ).strip()
        if not target:
            raise AppError(
                code="invalid_mdb_target",
                message="Для подключения Access укажите файл .mdb/.accdb или папку с файлами",
                http_status=400,
            )
    encrypted = encrypt_secret(password) if password else None
    params_json = json.dumps(normalized_params, ensure_ascii=False)
    insert_sql = (
        "INSERT INTO connections (name, kind, params, encrypted_password, read_only, min_role) "
        "VALUES (?, ?, ?, ?, ?, ?)"
    )
    insert_values = (
        clean_name,
        normalized_kind,
        params_json,
        encrypted,
        int(read_only),
        normalized_min_role,
    )
    row: sqlite3.Row | None = None
    # До 5 попыток: для dbf при гонке с параллельным созданием пересчитываем
    # числовой индекс и повторяем вставку; остальным видам - прежняя ошибка 409.
    for attempt in range(5):
        try:
            with service_db_session(db_path) as conn:
                cur = conn.execute(insert_sql, insert_values)
                conn_id = cur.lastrowid
                row = conn.execute("SELECT * FROM connections WHERE id = ?", (conn_id,)).fetchone()
            break
        except sqlite3.IntegrityError as exc:
            if normalized_kind != "dbf" or attempt == 4:
                raise AppError(
                    code="duplicate_connection",
                    message=f"Подключение с именем '{clean_name}' уже существует",
                    http_status=409,
                ) from exc
            clean_name = unique_connection_name(clean_name, db_path=db_path)
            insert_values = (
                clean_name,
                normalized_kind,
                params_json,
                encrypted,
                int(read_only),
                normalized_min_role,
            )
    assert row is not None
    return _row_to_stored(row)


def list_connections(
    db_path: Path | None = None,
    *,
    role: str | None = None,
) -> list[StoredConnection]:
    """Список подключений; с ролью - только видимые ей (P8.6)."""
    with service_db_session(db_path) as conn:
        rows = conn.execute("SELECT * FROM connections ORDER BY id").fetchall()
    items = [_row_to_stored(row) for row in rows]
    if role is None:
        return items
    return [item for item in items if connection_visible_for(item, role)]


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
    min_role: str | None = None,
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
        existing_keys = existing.keys()
        current_min_role = str(existing["min_role"]) if "min_role" in existing_keys else "viewer"
        new_min_role = _validate_min_role(min_role) if min_role is not None else current_min_role

        try:
            conn.execute(
                "UPDATE connections "
                "SET name = ?, kind = ?, params = ?, encrypted_password = ?, "
                "read_only = ?, min_role = ?, updated_at = datetime('now') "
                "WHERE id = ?",
                (
                    new_name,
                    new_kind,
                    new_params,
                    new_encrypted,
                    new_read_only,
                    new_min_role,
                    connection_id,
                ),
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


def _uploaded_connection_file(stored: StoredConnection, db_path: Path | None = None) -> Path | None:
    """Путь к файлу, загруженному на сервер или скачанному с HTTP-сервера, или None.

    Маркер загрузки - params.original_filename: его ставят загрузки .mdb/.dbf
    с клиента (/api/files, upload_dir) и скачивания zip-архивов с серверов
    приложений (задача 17, downloads_dir). Файлы вне этих каталогов (пути,
    выбранные на сервере) и staging-файлы принадлежат пользователю/планировщику
    и не удаляются. Если на тот же файл ссылается другое подключение, он
    тоже не трогается.
    """
    if "original_filename" not in stored.params:
        return None
    raw = str(stored.params.get("file_path") or stored.params.get("folder_path") or "").strip()
    if not raw:
        return None
    try:
        candidate = Path(raw).resolve()
        roots = [get_settings().upload_dir.resolve(), get_settings().downloads_dir.resolve()]
        if not any(_is_relative_to(candidate, root) for root in roots):
            return None
    except (OSError, ValueError):
        return None
    if not candidate.is_file():
        return None
    for other in list_connections(db_path=db_path):
        if other.id == stored.id:
            continue
        other_raw = str(
            other.params.get("file_path") or other.params.get("folder_path") or ""
        ).strip()
        if not other_raw:
            continue
        try:
            if Path(other_raw).resolve() == candidate:
                return None
        except OSError:
            continue
    return candidate


def _is_relative_to(candidate: Path, root: Path) -> bool:
    """candidate лежит внутри root (Python 3.9-совместимо)."""
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def delete_connection(connection_id: int, db_path: Path | None = None) -> dict[str, Any]:
    """Удаляет подключение, а вместе с ним - загруженный на сервер файл (Этап 17).

    Ручное удаление файлового подключения (.mdb/.dbf, загруженного с клиента)
    раньше оставляло файл в upload_dir навсегда: его убирала только плановая
    очистка staging по расписанию. Теперь файл, принадлежащий только этому
    подключению, удаляется вместе с записью. Возвращает id/name/kind и итог
    удаления файла; сбой удаления файла не откатывает удаление записи.
    """
    with service_db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM connections WHERE id = ?", (connection_id,)).fetchone()
        if row is None:
            raise AppError(
                code="connection_not_found",
                message=f"Подключение id={connection_id} не найдено",
                http_status=404,
            )
        stored = _row_to_stored(row)
        cur = conn.execute("DELETE FROM connections WHERE id = ?", (connection_id,))
        if cur.rowcount == 0:
            raise AppError(
                code="connection_not_found",
                message=f"Подключение id={connection_id} не найдено",
                http_status=404,
            )

    result: dict[str, Any] = {
        "id": stored.id,
        "name": stored.name,
        "kind": stored.kind,
        "file_path": None,
        "file_deleted": False,
        "freed_bytes": 0,
    }
    uploaded = _uploaded_connection_file(stored, db_path=db_path)
    if uploaded is not None:
        result["file_path"] = str(uploaded)
        try:
            result["freed_bytes"] = uploaded.stat().st_size
            uploaded.unlink()
            result["file_deleted"] = True
        except OSError:
            result["freed_bytes"] = 0
    return result
