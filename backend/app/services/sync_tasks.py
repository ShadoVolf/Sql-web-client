"""Сервис управления задачами синхронизации: CRUD и валидация (P6.1)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.errors import AppError
from app.db.service_db import service_db_session
from app.models.sync import KEYED_SYNC_MODES, SYNC_MODES, SyncEndpoint

DEFAULT_OPTIONS: dict[str, Any] = {
    "batch_size": 500,
    "change_detection": "checksum",
    "mod_column": None,
    # Создавать отсутствующую таблицу приемника по структуре источника (Этап 24)
    "create_target_table": False,
    # Автокоррекция типов несовместимых колонок приемника (Этап 26):
    # двоичные данные источника переводят колонку приемника в VARBINARY/BLOB
    "auto_fix_types": True,
}


@dataclass(slots=True)
class SyncTaskRecord:
    """Запись задачи синхронизации из таблицы sync_tasks с разобранными JSON-полями."""

    id: int
    name: str
    source: dict[str, Any]
    target: dict[str, Any]
    mode: str
    key_columns: list[str]
    column_map: dict[str, str]
    auto_add_columns: bool
    options: dict[str, Any]
    enabled: bool
    created_at: str | None


def _task_error(code: str, message: str, http_status: int = 400) -> AppError:
    return AppError(code=code, message=message, http_status=http_status)


def parse_endpoint(raw: Any, *, what: str) -> dict[str, Any]:
    """Разбирает JSON точки синхронизации (source/target) и проверяет поля."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise _task_error(
                f"invalid_{what}",
                f"{what}: некорректный JSON",
            ) from exc
    if not isinstance(raw, dict):
        raise _task_error(f"invalid_{what}", f"{what}: ожидается JSON-объект")
    try:
        endpoint = SyncEndpoint(
            connection_id=raw.get("connection_id"),
            database=raw.get("database"),
            table=str(raw.get("table") or ""),
        )
    except Exception as exc:
        raise _task_error(f"invalid_{what}", f"{what}: {exc}") from exc
    return endpoint.model_dump()


def _clean_column_list(raw: Any, *, field: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _task_error(f"invalid_{field}", f"{field}: ожидается список имен колонок")
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise _task_error(f"invalid_{field}", f"{field}: имена колонок должны быть непустыми")
        name = item.strip()
        if name not in cleaned:
            cleaned.append(name)
    return cleaned


def _clean_column_map(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _task_error("invalid_column_map", "column_map: ожидается объект источник -> приемник")
    cleaned: dict[str, str] = {}
    for src_name, dst_name in raw.items():
        if not isinstance(src_name, str) or not src_name.strip():
            raise _task_error(
                "invalid_column_map", "column_map: имена колонок источника должны быть непустыми"
            )
        if not isinstance(dst_name, str) or not dst_name.strip():
            raise _task_error(
                "invalid_column_map",
                f"column_map: колонка приемника для {src_name!r} не указана",
            )
        cleaned[src_name.strip()] = dst_name.strip()
    return cleaned


def _clean_options(raw: Any) -> dict[str, Any]:
    if raw is None:
        return dict(DEFAULT_OPTIONS)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise _task_error("invalid_sync_options", "options: некорректный JSON") from exc
    if not isinstance(raw, dict):
        raise _task_error("invalid_sync_options", "options: ожидается JSON-объект")
    options = dict(DEFAULT_OPTIONS)
    options.update(raw)
    batch_size = options.get("batch_size")
    if (
        isinstance(batch_size, bool)
        or not isinstance(batch_size, int)
        or not 1 <= batch_size <= 5000
    ):
        raise _task_error("invalid_sync_options", "options.batch_size: целое число от 1 до 5000")
    change_detection = options.get("change_detection", "checksum")
    if change_detection not in ("checksum", "mod_column"):
        raise _task_error(
            "invalid_sync_options",
            "options.change_detection: допустимо checksum или mod_column",
        )
    options["change_detection"] = change_detection
    mod_column = options.get("mod_column")
    if mod_column is not None:
        if not isinstance(mod_column, str) or not mod_column.strip():
            raise _task_error(
                "invalid_sync_options",
                "options.mod_column: укажите имя колонки модификации",
            )
        options["mod_column"] = mod_column.strip()
    if change_detection == "mod_column" and not options.get("mod_column"):
        raise _task_error(
            "invalid_sync_options",
            "options.mod_column: колонка модификации обязательна для change_detection=mod_column",
        )
    create_target_table = options.get("create_target_table", False)
    if not isinstance(create_target_table, bool):
        raise _task_error(
            "invalid_sync_options",
            "options.create_target_table: ожидается логическое значение (true/false)",
        )
    options["create_target_table"] = create_target_table
    auto_fix_types = options.get("auto_fix_types", True)
    if not isinstance(auto_fix_types, bool):
        raise _task_error(
            "invalid_sync_options",
            "options.auto_fix_types: ожидается логическое значение (true/false)",
        )
    options["auto_fix_types"] = auto_fix_types
    return options


def _validate_task_fields(
    *,
    mode: str,
    key_columns: list[str],
) -> None:
    if mode not in SYNC_MODES:
        raise _task_error(
            "invalid_sync_mode",
            f"Неизвестный режим синхронизации: {mode!r} " f"(допустимо: {', '.join(SYNC_MODES)})",
        )
    if mode in KEYED_SYNC_MODES and not key_columns:
        raise _task_error(
            "sync_keys_required",
            f"Для режима {mode} укажите ключевые колонки (key_columns)",
        )


def resolve_sync_mode(
    requested_mode: str,
    primary_key: list[str],
    keys_in_target: bool = True,
) -> tuple[str, list[str], str | None, bool]:
    """Итоговый режим, ключи и замечание по таблице источника.

    Ключевым режимам (upsert, insert_missing, track_changes) нужны ключевые
    колонки: если у таблицы источника нет первичного ключа, задача создается
    в режиме replace (замечание, не блокирует). Если ключевые колонки не
    переносятся в существующую таблицу приемника, таблица помечается проблемой
    и задача не создается (блокирует).

    Возвращает (mode, key_columns, note, blocked). Используется пакетным
    созданием задач и синхронизацией баз целиком.
    """
    if requested_mode not in KEYED_SYNC_MODES:
        return requested_mode, [], None, False
    if not primary_key:
        return (
            "replace",
            [],
            f"в источнике нет первичного ключа - режим {requested_mode} заменен на replace",
            False,
        )
    if not keys_in_target:
        return (
            requested_mode,
            list(primary_key),
            "ключевые колонки источника отсутствуют в таблице приемника - задача не создана",
            True,
        )
    return requested_mode, list(primary_key), None, False


def _validate_endpoint_connections(
    source: dict[str, Any],
    target: dict[str, Any],
    db_path: Path | None,
) -> None:
    """Точки синхронизации должны ссылаться на существующие подключения."""
    from app.services.connections import get_connection

    get_connection(int(source["connection_id"]), db_path=db_path)  # 404, если нет
    get_connection(int(target["connection_id"]), db_path=db_path)


def _row_to_record(row: sqlite3.Row) -> SyncTaskRecord:
    try:
        source = json.loads(row["source"]) if row["source"] else {}
    except (TypeError, ValueError):
        source = {}
    try:
        target = json.loads(row["target"]) if row["target"] else {}
    except (TypeError, ValueError):
        target = {}
    try:
        key_columns = json.loads(row["key_columns"]) if row["key_columns"] else []
    except (TypeError, ValueError):
        key_columns = []
    if not isinstance(key_columns, list):
        key_columns = []
    try:
        column_map = json.loads(row["column_map"]) if row["column_map"] else {}
    except (TypeError, ValueError):
        column_map = {}
    if not isinstance(column_map, dict):
        column_map = {}
    try:
        options = json.loads(row["options"]) if row["options"] else {}
    except (TypeError, ValueError):
        options = {}
    if not isinstance(options, dict):
        options = {}
    return SyncTaskRecord(
        id=int(row["id"]),
        name=str(row["name"]),
        source=source,
        target=target,
        mode=str(row["mode"]),
        key_columns=[str(name) for name in key_columns],
        column_map={str(key): str(value) for key, value in column_map.items()},
        auto_add_columns=bool(row["auto_add_columns"]),
        options={**DEFAULT_OPTIONS, **options},
        enabled=bool(row["enabled"]),
        created_at=row["created_at"],
    )


def _fetch_task(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sync_tasks WHERE id = ?", (task_id,)).fetchone()


def create_sync_task(
    *,
    name: str,
    source: Any,
    target: Any,
    mode: str,
    key_columns: list[str] | None = None,
    column_map: dict[str, str] | None = None,
    auto_add_columns: bool = True,
    options: dict[str, Any] | None = None,
    enabled: bool = True,
    db_path: Path | None = None,
) -> SyncTaskRecord:
    """Создает задачу синхронизации после проверки режима, ключей и подключений."""
    clean_name = (name or "").strip()
    if not clean_name:
        raise _task_error("invalid_sync_name", "Имя задачи синхронизации не может быть пустым")
    clean_mode = (mode or "").strip()
    clean_keys = _clean_column_list(key_columns, field="key_columns")
    clean_map = _clean_column_map(column_map)
    clean_options = _clean_options(options)
    _validate_task_fields(mode=clean_mode, key_columns=clean_keys)

    src = parse_endpoint(source, what="source")
    dst = parse_endpoint(target, what="target")
    if src["connection_id"] == dst["connection_id"] and src["table"] == dst["table"]:
        if not (src["database"] or dst["database"]) or src["database"] == dst["database"]:
            raise _task_error(
                "invalid_sync_endpoints",
                "Источник и приемник совпадают: укажите разные таблицы",
            )
    _validate_endpoint_connections(src, dst, db_path)

    try:
        with service_db_session(db_path) as conn:
            cur = conn.execute(
                "INSERT INTO sync_tasks (name, source, target, mode, key_columns, "
                "column_map, auto_add_columns, options, enabled) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    clean_name,
                    json.dumps(src, ensure_ascii=False),
                    json.dumps(dst, ensure_ascii=False),
                    clean_mode,
                    json.dumps(clean_keys, ensure_ascii=False),
                    json.dumps(clean_map, ensure_ascii=False),
                    1 if auto_add_columns else 0,
                    json.dumps(clean_options, ensure_ascii=False),
                    1 if enabled else 0,
                ),
            )
            row = _fetch_task(conn, int(cur.lastrowid))
    except sqlite3.IntegrityError as exc:
        raise _task_error(
            "sync_task_already_exists",
            f"Задача синхронизации с именем {clean_name!r} уже существует",
            http_status=409,
        ) from exc
    assert row is not None
    return _row_to_record(row)


def list_sync_tasks(db_path: Path | None = None) -> list[SyncTaskRecord]:
    """Возвращает все задачи синхронизации в порядке создания."""
    with service_db_session(db_path) as conn:
        rows = conn.execute("SELECT * FROM sync_tasks ORDER BY id").fetchall()
    return [_row_to_record(row) for row in rows]


def get_sync_task(task_id: int, db_path: Path | None = None) -> SyncTaskRecord:
    """Возвращает задачу синхронизации по идентификатору."""
    with service_db_session(db_path) as conn:
        row = _fetch_task(conn, task_id)
    if row is None:
        raise _task_error(
            "sync_task_not_found",
            f"Задача синхронизации id={task_id} не найдена",
            http_status=404,
        )
    return _row_to_record(row)


def connection_names(
    task: SyncTaskRecord, db_path: Path | None = None
) -> tuple[str | None, str | None]:
    """Имена подключений источника и приемника (для ответа API)."""
    from app.services.connections import get_connection

    names: list[str | None] = []
    for endpoint in (task.source, task.target):
        try:
            stored = get_connection(int(endpoint["connection_id"]), db_path=db_path)
            names.append(stored.name)
        except AppError:
            names.append(None)
    return names[0], names[1]


def update_sync_task(
    task_id: int,
    *,
    name: str | None = None,
    source: Any = None,
    target: Any = None,
    mode: str | None = None,
    key_columns: list[str] | None = None,
    column_map: dict[str, str] | None = None,
    auto_add_columns: bool | None = None,
    options: dict[str, Any] | None = None,
    enabled: bool | None = None,
    db_path: Path | None = None,
) -> SyncTaskRecord:
    """Частично обновляет задачу синхронизации с повторной валидацией."""
    with service_db_session(db_path) as conn:
        row = _fetch_task(conn, task_id)
        if row is None:
            raise _task_error(
                "sync_task_not_found",
                f"Задача синхронизации id={task_id} не найдена",
                http_status=404,
            )
        current = _row_to_record(row)

        new_name = name.strip() if name is not None else current.name
        if not new_name:
            raise _task_error("invalid_sync_name", "Имя задачи синхронизации не может быть пустым")
        new_source = parse_endpoint(source, what="source") if source is not None else current.source
        new_target = parse_endpoint(target, what="target") if target is not None else current.target
        new_mode = (mode or "").strip() if mode is not None else current.mode
        new_keys = (
            _clean_column_list(key_columns, field="key_columns")
            if key_columns is not None
            else current.key_columns
        )
        new_map = _clean_column_map(column_map) if column_map is not None else current.column_map
        new_options = _clean_options(options) if options is not None else current.options
        new_auto = current.auto_add_columns if auto_add_columns is None else bool(auto_add_columns)
        new_enabled = current.enabled if enabled is None else bool(enabled)

    _validate_task_fields(mode=new_mode, key_columns=new_keys)
    _validate_endpoint_connections(new_source, new_target, db_path)

    try:
        with service_db_session(db_path) as conn:
            conn.execute(
                "UPDATE sync_tasks SET name = ?, source = ?, target = ?, mode = ?, "
                "key_columns = ?, column_map = ?, auto_add_columns = ?, options = ?, "
                "enabled = ? WHERE id = ?",
                (
                    new_name,
                    json.dumps(new_source, ensure_ascii=False),
                    json.dumps(new_target, ensure_ascii=False),
                    new_mode,
                    json.dumps(new_keys, ensure_ascii=False),
                    json.dumps(new_map, ensure_ascii=False),
                    1 if new_auto else 0,
                    json.dumps(new_options, ensure_ascii=False),
                    1 if new_enabled else 0,
                    task_id,
                ),
            )
    except sqlite3.IntegrityError as exc:
        raise _task_error(
            "sync_task_already_exists",
            f"Задача синхронизации с именем {new_name!r} уже существует",
            http_status=409,
        ) from exc
    return get_sync_task(task_id, db_path=db_path)


def set_sync_task_enabled(
    task_id: int, enabled: bool, db_path: Path | None = None
) -> SyncTaskRecord:
    """Включает или выключает задачу без изменения остальных полей."""
    return update_sync_task(task_id, enabled=enabled, db_path=db_path)


def delete_sync_task(task_id: int, db_path: Path | None = None) -> None:
    """Удаляет задачу (прогоны и детали удаляются каскадом)."""
    with service_db_session(db_path) as conn:
        cur = conn.execute("DELETE FROM sync_tasks WHERE id = ?", (task_id,))
        if cur.rowcount == 0:
            raise _task_error(
                "sync_task_not_found",
                f"Задача синхронизации id={task_id} не найдена",
                http_status=404,
            )
