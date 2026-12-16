"""Сервис управления заданиями планировщика: CRUD и валидация параметров запуска (P5.1)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.service_db import service_db_session
from app.services.schedules import (
    compute_next_run,
    ensure_once_in_future,
    format_next_run,
    validate_schedule_value,
)

JOB_TYPES: tuple[str, ...] = ("query", "script", "sync", "cross_sync", "file_archive")
SCHEDULE_TYPES: tuple[str, ...] = ("once", "cron", "interval")

MAX_SQL_LENGTH = 200_000
_MAX_TABLES = 1000

# Ограничения параметров архивации файлов (совпадают с services/file_archive)
_MAX_OLDER_THAN_MONTHS = 1200
_MAX_KEEP_LAST = 1_000_000

# Ключи payload перекрестной синхронизации (Этап 14): совпадают с телом
# POST /api/cross-sync/run, чтобы задание планировщика запускало тот же
# сценарий, что и ручной запуск со вкладки «MSSQL <-> MySQL»
CROSS_SYNC_PAYLOAD_KEYS: tuple[str, ...] = (
    "source",
    "target",
    "tables",
    "mode",
    "stop_on_error",
    "batch_size",
    "column_map",
    "lot_rk_options",
)

# Ключи payload архивации файлов установок (вкладка «Архив файлов»):
# старше N месяцев, оставить N свежих файлов, фильтры установки, таблицы,
# auto_create и stop_on_error. Подключение берется из connection_id задания
# (в payload не дублируется), database - база в подключении (опционально)
FILE_ARCHIVE_PAYLOAD_KEYS: tuple[str, ...] = (
    "database",
    "older_than_months",
    "keep_last",
    "machine_name",
    "machine_type",
    "tables",
    "auto_create",
    "stop_on_error",
)

_ALLOWED_PAYLOAD_KEYS: dict[str, tuple[str, ...]] = {
    "query": ("sql", "limit", "timeout_ms"),
    "script": ("script", "timeout_ms"),
    "sync": ("sync_task_id",),
    "cross_sync": CROSS_SYNC_PAYLOAD_KEYS,
    "file_archive": FILE_ARCHIVE_PAYLOAD_KEYS,
}


@dataclass(slots=True)
class JobRecord:
    """Запись задания из таблицы jobs с разобранным payload."""

    id: int
    name: str
    enabled: bool
    type: str
    connection_id: int | None
    payload: dict[str, Any]
    schedule_type: str
    schedule_value: str
    next_run: str | None
    created_at: str | None


def _payload_error(message: str) -> AppError:
    return AppError(code="invalid_job_payload", message=message, http_status=400)


def _require_text(payload: dict[str, Any], key: str, what: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _payload_error(f"payload.{key}: требуется непустой текст {what}")
    if len(value) > MAX_SQL_LENGTH:
        raise _payload_error(f"payload.{key}: текст {what} длиннее {MAX_SQL_LENGTH} символов")
    return value.strip()


def _optional_positive_int(
    payload: dict[str, Any],
    key: str,
    *,
    max_value: int | None = None,
) -> int | None:
    value = payload.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _payload_error(f"payload.{key}: требуется целое число больше нуля")
    if max_value is not None and value > max_value:
        raise _payload_error(f"payload.{key}: значение не может превышать {max_value}")
    return value


def _validate_cross_sync_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Проверяет payload задания перекрестной синхронизации (Этап 14).

    Структура повторяет тело POST /api/cross-sync/run: source/target -
    {connection_id, database?}, tables - список имен или пар {source, target},
    mode - addrows | full | upsert | lot_rk. lot_rk допустим только для пары
    LotRK <-> ИзвещенияЗаказыНомераИзделий (проверяется и в прогоне).
    """
    from app.services.cross_sync import CROSS_SYNC_MODES, parse_cross_table_entry

    normalized: dict[str, Any] = {}
    for key in ("source", "target"):
        spec = payload.get(key)
        if not isinstance(spec, dict) or "connection_id" not in spec:
            raise _payload_error(
                f"payload.{key}: требуется объект с connection_id перекрестной синхронизации"
            )
        connection_id = spec["connection_id"]
        if (
            isinstance(connection_id, bool)
            or not isinstance(connection_id, int)
            or connection_id <= 0
        ):
            raise _payload_error(
                f"payload.{key}.connection_id: требуется положительный идентификатор"
            )
        entry: dict[str, Any] = {"connection_id": connection_id}
        database = spec.get("database")
        if database is not None:
            if not isinstance(database, str) or not database.strip():
                raise _payload_error(f"payload.{key}.database: пустое значение недопустимо")
            entry["database"] = database.strip()
        normalized[key] = entry

    mode = str(payload.get("mode") or "addrows")
    if mode not in CROSS_SYNC_MODES:
        raise _payload_error(
            f"payload.mode: неизвестный режим {mode!r} (допустимо: {', '.join(CROSS_SYNC_MODES)})"
        )
    normalized["mode"] = mode

    tables_raw = payload.get("tables")
    if not isinstance(tables_raw, list) or not tables_raw:
        raise _payload_error("payload.tables: требуется непустой список таблиц")
    if len(tables_raw) > _MAX_TABLES:
        raise _payload_error(f"payload.tables: не более {_MAX_TABLES} таблиц")
    pairs = [parse_cross_table_entry(entry) for entry in tables_raw]
    pairs = [(s, t) for s, t in pairs if s and t]
    if not pairs:
        raise _payload_error("payload.tables: не удалось разобрать имена таблиц")
    if mode == "lot_rk":
        names = {s.casefold() for s, _ in pairs} | {t.casefold() for _, t in pairs}
        options = payload.get("lot_rk_options") or {}
        mysql_table = (
            str(options.get("mysql_table") or "").strip() if isinstance(options, dict) else ""
        )
        if mysql_table:
            names = {mysql_table.casefold()}
        if "lotrk" not in names:
            raise _payload_error(
                "payload.tables: режим lot_rk доступен только для пары LotRK <-> "
                "ИзвещенияЗаказыНомераИзделий; для остальных таблиц используются "
                "режимы addrows/full/upsert"
            )
    normalized["tables"] = tables_raw

    batch_size = _optional_positive_int(payload, "batch_size", max_value=20000)
    if batch_size is not None:
        normalized["batch_size"] = batch_size
    normalized["stop_on_error"] = bool(payload.get("stop_on_error", False))
    column_map = payload.get("column_map")
    if column_map is not None:
        if not isinstance(column_map, dict):
            raise _payload_error(
                "payload.column_map: требуется объект {колонка источника: колонка приемника}"
            )
        normalized["column_map"] = {str(k): str(v) for k, v in column_map.items() if k and v}
    lot_rk_options = payload.get("lot_rk_options")
    if lot_rk_options is not None:
        if not isinstance(lot_rk_options, dict):
            raise _payload_error("payload.lot_rk_options: требуется объект с настройками lot_rk")
        normalized["lot_rk_options"] = lot_rk_options
    return normalized


def _validate_file_archive_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Проверяет payload задания архивации файлов установок (вкладка «Архив файлов»).

    Параметры отбора повторяют POST /api/file-archive/{id}/archive: старше
    N месяцев (older_than_months), оставить N свежих файлов установки
    (keep_last), фильтры установки, переопределение таблиц. Отбор без
    ограничений запрещен: задание без older_than_months и keep_last
    заархивировало бы все файлы установки.
    """

    normalized: dict[str, Any] = {}
    database = payload.get("database")
    if database is not None:
        if not isinstance(database, str) or not database.strip():
            raise _payload_error("payload.database: пустое значение недопустимо")
        normalized["database"] = database.strip()
    for key, maximum in (
        ("older_than_months", _MAX_OLDER_THAN_MONTHS),
        ("keep_last", _MAX_KEEP_LAST),
    ):
        value = _optional_positive_int(payload, key, max_value=maximum)
        if value is not None:
            normalized[key] = value
    if not normalized.get("older_than_months") and not normalized.get("keep_last"):
        raise _payload_error(
            "payload: задайте older_than_months или keep_last - иначе задание "
            "архивирует все файлы установки"
        )
    for key in ("machine_name", "machine_type"):
        value = payload.get(key)
        if value is not None:
            if not isinstance(value, str):
                raise _payload_error(f"payload.{key}: требуется строка")
            if value.strip():
                normalized[key] = value.strip()
    tables = payload.get("tables")
    if tables is not None:
        if not isinstance(tables, dict) or len(tables) > _MAX_TABLES:
            raise _payload_error(
                "payload.tables: требуется объект {machines|file_log|file_meta: имя}"
            )
        clean_tables = {str(k).strip(): str(v).strip() for k, v in tables.items() if k and v}
        if not clean_tables:
            raise _payload_error("payload.tables: пустое переопределение недопустимо")
        allowed_keys = {"machines", "file_log", "file_meta", "saunders", "files"}
        unknown = sorted(set(clean_tables) - allowed_keys)
        if unknown:
            raise _payload_error(
                "payload.tables: неизвестные ключи "
                + ", ".join(unknown)
                + " (допустимо: machines, file_log, file_meta)"
            )
        normalized["tables"] = clean_tables
    normalized["auto_create"] = bool(payload.get("auto_create", False))
    normalized["stop_on_error"] = bool(payload.get("stop_on_error", False))
    return normalized


def validate_job_payload(job_type: str, payload: Any) -> dict[str, Any]:
    """Проверяет и нормализует параметры запуска по типу задания."""
    if job_type not in JOB_TYPES:
        raise AppError(
            code="invalid_job_type",
            message=f"Неизвестный тип задания: {job_type!r} (допустимо: {', '.join(JOB_TYPES)})",
            http_status=400,
        )
    if not isinstance(payload, dict):
        raise _payload_error("payload должен быть JSON-объектом")

    allowed = _ALLOWED_PAYLOAD_KEYS[job_type]
    unknown = sorted(set(payload) - set(allowed))
    if unknown:
        raise _payload_error(
            f"payload: неизвестные ключи {', '.join(unknown)} "
            f"(допустимо для типа {job_type}: {', '.join(allowed)})"
        )

    settings = get_settings()
    if job_type == "query":
        normalized: dict[str, Any] = {"sql": _require_text(payload, "sql", "SQL-запроса")}
        limit = _optional_positive_int(payload, "limit", max_value=settings.query_max_rows)
        timeout_ms = _optional_positive_int(
            payload, "timeout_ms", max_value=settings.query_max_timeout_ms
        )
        if limit is not None:
            normalized["limit"] = limit
        if timeout_ms is not None:
            normalized["timeout_ms"] = timeout_ms
        return normalized

    if job_type == "script":
        normalized = {"script": _require_text(payload, "script", "SQL-сценария")}
        timeout_ms = _optional_positive_int(
            payload, "timeout_ms", max_value=settings.query_max_timeout_ms
        )
        if timeout_ms is not None:
            normalized["timeout_ms"] = timeout_ms
        return normalized

    # cross_sync: перекрестная синхронизация MSSQL <-> MySQL (Этап 14)
    if job_type == "cross_sync":
        return _validate_cross_sync_payload(payload)

    # file_archive: архивация файлов установок по расписанию (вкладка
    # «Архив файлов» - старше N месяцев / оставить N свежих)
    if job_type == "file_archive":
        return _validate_file_archive_payload(payload)

    # sync: выполняется движком синхронизации Этапа 6, параметры проверяются здесь
    task_id = payload.get("sync_task_id")
    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
        raise _payload_error(
            "payload.sync_task_id: требуется положительный идентификатор задачи синхронизации"
        )
    return {"sync_task_id": task_id}


def _validate_cross_sync_connection(connection_id: int | None, db_path: Path | None) -> None:
    """Для перекрестной синхронизации подключение задается в payload (Этап 14).

    connection_id задания не используется; корректность source/target
    (существование подключений и их типы) проверяет прогон при запуске.
    """
    del connection_id, db_path


def _prepare_schedule(
    schedule_type: str,
    schedule_value: str,
    *,
    enabled: bool,
    strict_future: bool,
) -> tuple[str, str | None]:
    """Проверяет расписание и вычисляет next_run (P5.2).

    Возвращает (нормализованное значение, next_run или None для выключенных заданий).
    strict_future запрещает прошедшее время однократного запуска.
    """
    normalized = validate_schedule_value(schedule_type, schedule_value)
    if not enabled:
        return normalized, None
    if strict_future and schedule_type == "once":
        ensure_once_in_future(normalized)
    moment = compute_next_run(schedule_type, normalized)
    return normalized, format_next_run(moment)


def _validate_connection(job_type: str, connection_id: int | None, db_path: Path | None) -> None:
    """Для запросов и сценариев подключение обязательно и должно существовать."""
    from app.services.connections import get_connection
    from app.services.measure_files import MEASURE_FILE_KINDS

    if job_type in ("query", "script", "file_archive") and connection_id is None:
        raise AppError(
            code="connection_required",
            message=f"Для задания типа {job_type} укажите connection_id",
            http_status=400,
        )
    if job_type == "file_archive":
        stored = get_connection(connection_id, db_path=db_path)  # 404, если не найдено
        if stored.kind not in MEASURE_FILE_KINDS:
            raise AppError(
                code="invalid_job_connection",
                message=(
                    "Архивация файлов поддерживает типы "
                    f"{', '.join(MEASURE_FILE_KINDS)}; подключение '{stored.name}' - {stored.kind}"
                ),
                http_status=400,
            )
        return
    if job_type == "cross_sync":
        _validate_cross_sync_connection(connection_id, db_path)
        return
    if connection_id is not None:
        get_connection(connection_id, db_path=db_path)  # поднимает 404, если не найдено


def _row_to_record(row: sqlite3.Row) -> JobRecord:
    try:
        payload = json.loads(row["payload"]) if row["payload"] else {}
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return JobRecord(
        id=int(row["id"]),
        name=str(row["name"]),
        enabled=bool(row["enabled"]),
        type=str(row["type"]),
        connection_id=row["connection_id"],
        payload=payload,
        schedule_type=str(row["schedule_type"]),
        schedule_value=str(row["schedule_value"]),
        next_run=row["next_run"],
        created_at=row["created_at"],
    )


def _fetch_job(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def create_job(
    *,
    name: str,
    type: str,
    connection_id: int | None,
    payload: Any,
    schedule_type: str,
    schedule_value: str,
    enabled: bool = True,
    db_path: Path | None = None,
) -> JobRecord:
    """Создает задание после проверки типа, параметров и расписания."""
    clean_name = (name or "").strip()
    if not clean_name:
        raise AppError(
            code="invalid_job_name", message="Имя задания не может быть пустым", http_status=400
        )
    validated_payload = validate_job_payload(type, payload)
    normalized_value, next_run = _prepare_schedule(
        schedule_type, schedule_value, enabled=enabled, strict_future=enabled
    )
    _validate_connection(type, connection_id, db_path)

    try:
        with service_db_session(db_path) as conn:
            cur = conn.execute(
                "INSERT INTO jobs (name, enabled, type, connection_id, payload, "
                "schedule_type, schedule_value, next_run) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    clean_name,
                    1 if enabled else 0,
                    type,
                    connection_id,
                    json.dumps(validated_payload, ensure_ascii=False),
                    schedule_type,
                    normalized_value,
                    next_run,
                ),
            )
            row = _fetch_job(conn, int(cur.lastrowid))
    except sqlite3.IntegrityError as exc:
        raise AppError(
            code="job_already_exists",
            message=f"Задание с именем {clean_name!r} уже существует",
            http_status=409,
        ) from exc
    assert row is not None
    return _row_to_record(row)


def list_jobs(db_path: Path | None = None) -> list[JobRecord]:
    """Возвращает все задания в порядке создания."""
    with service_db_session(db_path) as conn:
        rows = conn.execute("SELECT * FROM jobs ORDER BY id").fetchall()
    return [_row_to_record(row) for row in rows]


def get_job(job_id: int, db_path: Path | None = None) -> JobRecord:
    """Возвращает задание по идентификатору."""
    with service_db_session(db_path) as conn:
        row = _fetch_job(conn, job_id)
    if row is None:
        raise AppError(
            code="job_not_found",
            message=f"Задание id={job_id} не найдено",
            http_status=404,
        )
    return _row_to_record(row)


def connection_name_map(job: JobRecord, db_path: Path | None = None) -> str | None:
    """Имя подключения задания (для ответа API)."""
    if job.connection_id is None:
        return None
    from app.services.connections import get_connection

    try:
        return get_connection(job.connection_id, db_path=db_path).name
    except AppError:
        return None


def update_job(
    job_id: int,
    *,
    name: str | None = None,
    type: str | None = None,
    connection_id: int | None = None,
    payload: Any = None,
    schedule_type: str | None = None,
    schedule_value: str | None = None,
    enabled: bool | None = None,
    db_path: Path | None = None,
) -> JobRecord:
    """Частично обновляет задание с повторной валидацией измененных полей."""
    with service_db_session(db_path) as conn:
        row = _fetch_job(conn, job_id)
        if row is None:
            raise AppError(
                code="job_not_found",
                message=f"Задание id={job_id} не найдено",
                http_status=404,
            )
        current = _row_to_record(row)

        new_name = name.strip() if name is not None else current.name
        new_type = type if type is not None else current.type
        new_payload = payload if payload is not None else current.payload
        new_schedule_type = schedule_type if schedule_type is not None else current.schedule_type
        new_schedule_value = (
            schedule_value.strip() if schedule_value is not None else current.schedule_value
        )
        new_connection_id = connection_id if connection_id is not None else current.connection_id
        new_enabled = current.enabled if enabled is None else bool(enabled)
        schedule_changed = (
            schedule_type is not None and schedule_type != current.schedule_type
        ) or (schedule_value is not None and new_schedule_value != current.schedule_value)
        enabled_turned_on = new_enabled and not current.enabled

    validated_payload = validate_job_payload(new_type, new_payload)
    normalized_value, next_run = _prepare_schedule(
        new_schedule_type,
        new_schedule_value,
        enabled=new_enabled,
        strict_future=schedule_changed or enabled_turned_on,
    )
    _validate_connection(new_type, new_connection_id, db_path)

    try:
        with service_db_session(db_path) as conn:
            conn.execute(
                "UPDATE jobs SET name = ?, enabled = ?, type = ?, connection_id = ?, "
                "payload = ?, schedule_type = ?, schedule_value = ?, next_run = ? WHERE id = ?",
                (
                    new_name,
                    1 if new_enabled else 0,
                    new_type,
                    new_connection_id,
                    json.dumps(validated_payload, ensure_ascii=False),
                    new_schedule_type,
                    normalized_value,
                    next_run,
                    job_id,
                ),
            )
    except sqlite3.IntegrityError as exc:
        raise AppError(
            code="job_already_exists",
            message=f"Задание с именем {new_name!r} уже существует",
            http_status=409,
        ) from exc
    return get_job(job_id, db_path=db_path)


def set_job_enabled(job_id: int, enabled: bool, db_path: Path | None = None) -> JobRecord:
    """Включает или выключает задание без изменения остальных полей."""
    return update_job(job_id, enabled=enabled, db_path=db_path)


def delete_job(job_id: int, db_path: Path | None = None) -> None:
    """Удаляет задание (запуски удаляются каскадом)."""
    with service_db_session(db_path) as conn:
        cur = conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        if cur.rowcount == 0:
            raise AppError(
                code="job_not_found",
                message=f"Задание id={job_id} не найдено",
                http_status=404,
            )


def list_upcoming_runs(
    *,
    limit: int = 20,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Ближайшие запуски по всем включенным заданиям, по времени (P5.8)."""
    items: list[dict[str, Any]] = []
    now = datetime.now(UTC)
    for job in list_jobs(db_path):
        if not job.enabled:
            continue
        try:
            moment = compute_next_run(job.schedule_type, job.schedule_value, from_time=now)
        except AppError:
            continue  # расписание хранится некорректным - задание не попадает в список
        items.append(
            {
                "job_id": job.id,
                "job_name": job.name,
                "type": job.type,
                "schedule_type": job.schedule_type,
                "schedule_value": job.schedule_value,
                "next_run": format_next_run(moment),
            }
        )
    items.sort(key=lambda item: item["next_run"])
    return items[: max(1, min(limit, 100))]
