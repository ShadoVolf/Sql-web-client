"""Синхронизация баз данных целиком: сравнение списков таблиц и структурная
синхронизация - создание недостающих таблиц в приемнике (P6.15).

Работает поверх табличной синхронизации (P6.1-P6.13):
- plan:  сравнивает списки таблиц источника и приемника, для каждой таблицы
         показывает статус (нет в приемнике / есть), колонки с типами,
         отображенными в СУБД приемника, DDL CREATE TABLE и план задачи;
- apply: создает недостающие таблицы в приемнике, по желанию создает задачи
         синхронизации по каждой таблице и сразу запускает их. Данные переносит
         обычный run_sync, поэтому журнал прогонов, детали по строкам и события
         WebSocket работают без изменений.

Имена таблиц сопоставляются без учета регистра: SQLite, MySQL и MSSQL хранят
идентификаторы в разном регистре. Представления не переносятся. Файловый
формат DBF не поддерживает CREATE TABLE - структурная синхронизация для него
запрещена с понятной ошибкой.
"""

from __future__ import annotations

import logging
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import ColumnInfo, ReadOnlyViolationError
from app.services.audit import log_error, log_operation
from app.services.connections import get_connection, get_connection_config
from app.services.events import publish_event
from app.services.sql_dialect import qualify_table, quote_ident
from app.services.sync_convert import map_type_for_create
from app.services.sync_engine import run_sync
from app.services.sync_tasks import (
    KEYED_SYNC_MODES,
    create_sync_task,
    get_sync_task,
    list_sync_tasks,
)

logger = logging.getLogger(__name__)

# Форматы, не поддерживающие CREATE TABLE: структурная синхронизация невозможна
NO_DDL_KINDS: frozenset[str] = frozenset({"dbf"})

# Префикс имен автосоздаваемых задач синхронизации
TASK_NAME_PREFIX = "БД"

MAX_TASK_NAME_LENGTH = 200


def build_create_table_sql(
    kind: str,
    qualified: str,
    columns: list[ColumnInfo],
    primary_key: list[str],
) -> str:
    """CREATE TABLE приемника по метаданным источника (P6.15).

    Типы колонок отображаются через map_type_for_create, первичный ключ
    переносится табличным ограничением PRIMARY KEY.
    """
    if kind in NO_DDL_KINDS:
        raise AppError(
            code="sync_structure_unsupported",
            message=f"Формат {kind} не поддерживает создание таблиц: "
            "структурная синхронизация невозможна",
            http_status=400,
        )
    pk_folds = {name.casefold() for name in primary_key}
    lines: list[str] = []
    for column in columns:
        ddl_type = map_type_for_create(column, kind)
        forced_not_null = column.name.casefold() in pk_folds or not column.nullable
        null_sql = "NOT NULL" if forced_not_null else "NULL"
        lines.append(f"    {quote_ident(kind, column.name)} {ddl_type} {null_sql}")
    if primary_key:
        pk_sql = ", ".join(quote_ident(kind, name) for name in primary_key)
        lines.append(f"    PRIMARY KEY ({pk_sql})")
    return f"CREATE TABLE {qualified} (\n" + ",\n".join(lines) + "\n)"


def _resolve_sync_mode(
    requested_mode: str,
    primary_key: list[str],
    keys_in_target: bool = True,
) -> tuple[str, list[str], str | None, bool]:
    """Итоговый режим, ключи и замечание по таблице источника (P6.15).

    Ключевым режимам (upsert, insert_missing, track_changes) нужны ключевые
    колонки: если у таблицы источника нет первичного ключа, задача создается
    в режиме replace (замечание, не блокирует). Если ключевые колонки не
    переносятся в существующую таблицу приемника, задача помечается проблемой
    и не создается (блокирует).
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


def _list_base_tables(adapter: Any, database: str | None) -> list[Any]:
    """Только таблицы, без представлений: представления не переносятся."""
    tables = adapter.list_tables(database=database)
    return [item for item in tables if (item.table_type or "table") == "table"]


def _plan_tables(
    src_adapter: Any,
    dst_adapter: Any,
    *,
    source_database: str | None,
    target_database: str | None,
    target_kind: str,
    mode: str,
) -> list[dict[str, Any]]:
    """Сравнивает таблицы источника и приемника и готовит план (P6.15)."""
    dst_index = {
        item.name.casefold(): item.name
        for item in _list_base_tables(dst_adapter, target_database)
    }
    entries: list[dict[str, Any]] = []
    for src_table in sorted(_list_base_tables(src_adapter, source_database), key=lambda t: t.name):
        entry: dict[str, Any] = {
            "table": src_table.name,
            "schema": src_table.schema,
            "status": "skipped",
            "target_table": None,
            "primary_key": [],
            "mode": mode,
            "key_columns": [],
            "columns": [],
            "missing_in_target": [],
            "ddl": None,
            "issues": [],
            "notes": [],
        }
        entries.append(entry)
        try:
            columns = src_adapter.list_columns(src_table.name, database=source_database)
        except Exception as exc:
            entry["issues"].append(f"не удалось прочитать колонки источника: {exc}")
            continue
        if not columns:
            entry["issues"].append("таблица источника не содержит колонок")
            continue
        primary_key = [column.name for column in columns if column.primary_key]
        entry["primary_key"] = primary_key

        target_name = dst_index.get(src_table.name.casefold())
        if target_name is None:
            resolved_mode, key_columns, note, blocked = _resolve_sync_mode(mode, primary_key)
            entry.update(status="missing", mode=resolved_mode, key_columns=key_columns)
            if note:
                (entry["issues"] if blocked else entry["notes"]).append(note)
            entry["columns"] = [
                {
                    "name": column.name,
                    "source_type": column.data_type or "TEXT",
                    "target_type": map_type_for_create(column, target_kind),
                }
                for column in columns
            ]
            try:
                qualified = qualify_table(target_kind, src_table.name, database=target_database)
                entry["ddl"] = build_create_table_sql(target_kind, qualified, columns, primary_key)
            except AppError as exc:
                entry["issues"].append(exc.message)
            continue

        entry["status"] = "exists"
        entry["target_table"] = target_name
        try:
            target_columns = dst_adapter.list_columns(target_name, database=target_database)
        except Exception as exc:
            entry["issues"].append(f"не удалось прочитать колонки приемника: {exc}")
            continue
        target_folds = {column.name.casefold() for column in target_columns}
        missing = [column for column in columns if column.name.casefold() not in target_folds]
        entry["missing_in_target"] = [column.name for column in missing]
        entry["columns"] = [
            {
                "name": column.name,
                "source_type": column.data_type or "TEXT",
                "target_type": next(
                    (
                        target_column.data_type or "TEXT"
                        for target_column in target_columns
                        if target_column.name.casefold() == column.name.casefold()
                    ),
                    map_type_for_create(column, target_kind),
                ),
            }
            for column in columns
        ]
        common = [column for column in columns if column.name.casefold() in target_folds]
        if not common:
            entry["issues"].append("нет общих колонок источник -> приемник")
            continue
        keys_in_target = all(name.casefold() in target_folds for name in primary_key)
        resolved_mode, key_columns, note, blocked = _resolve_sync_mode(
            mode,
            primary_key,
            keys_in_target,
        )
        entry["mode"] = resolved_mode
        entry["key_columns"] = key_columns
        if note:
            (entry["issues"] if blocked else entry["notes"]).append(note)
    return entries


def _endpoint_view(connection_id: int, stored: Any, spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "connection_id": connection_id,
        "name": stored.name,
        "kind": stored.kind,
        "database": spec.get("database") or None,
        "read_only": bool(stored.read_only),
    }


def _summary(tables: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "tables": len(tables),
        "missing": sum(1 for entry in tables if entry["status"] == "missing"),
        "existing": sum(1 for entry in tables if entry["status"] == "exists"),
        "skipped": sum(1 for entry in tables if entry["status"] == "skipped"),
        "with_issues": sum(1 for entry in tables if entry["issues"]),
    }


def plan_database_sync(
    source: dict[str, Any],
    target: dict[str, Any],
    pool_manager: Any,
    *,
    mode: str = "upsert",
    auto_add_columns: bool = True,
    db_path: Any = None,
) -> dict[str, Any]:
    """План синхронизации баз: сравнение списков таблиц без изменений (P6.15)."""
    if mode not in KEYED_SYNC_MODES and mode != "replace":
        raise AppError(
            code="invalid_sync_mode",
            message=f"Неизвестный режим синхронизации: {mode!r}",
            http_status=400,
        )
    src_id = int(source["connection_id"])
    dst_id = int(target["connection_id"])
    src_config = get_connection_config(src_id, db_path=db_path)
    dst_config = get_connection_config(dst_id, db_path=db_path)
    src_stored = get_connection(src_id, db_path=db_path)
    dst_stored = get_connection(dst_id, db_path=db_path)
    with (
        pool_manager.checkout(src_id, src_config) as src_adapter,
        pool_manager.checkout(dst_id, dst_config) as dst_adapter,
    ):
        tables = _plan_tables(
            src_adapter,
            dst_adapter,
            source_database=source.get("database") or None,
            target_database=target.get("database") or None,
            target_kind=dst_stored.kind,
            mode=mode,
        )
    return {
        "kind": "database_sync_plan",
        "source": _endpoint_view(src_id, src_stored, source),
        "target": _endpoint_view(dst_id, dst_stored, target),
        "mode": mode,
        "auto_add_columns": auto_add_columns,
        "summary": _summary(tables),
        "tables": tables,
    }


def apply_database_sync(
    source: dict[str, Any],
    target: dict[str, Any],
    pool_manager: Any,
    *,
    mode: str = "upsert",
    auto_add_columns: bool = True,
    create_tasks: bool = True,
    run: bool = False,
    dry_run: bool = False,
    db_path: Any = None,
    user: str = "sync",
) -> dict[str, Any]:
    """Применяет синхронизацию баз: таблицы, задачи, прогоны (P6.15).

    Пробный прогон (dry_run) выполняет весь план и возвращает DDL и имена
    задач, не записывая ничего ни в приемник, ни в служебную БД.
    """
    started = monotonic()
    src_id = int(source["connection_id"])
    dst_id = int(target["connection_id"])
    src_config = get_connection_config(src_id, db_path=db_path)
    dst_config = get_connection_config(dst_id, db_path=db_path)
    src_stored = get_connection(src_id, db_path=db_path)
    dst_stored = get_connection(dst_id, db_path=db_path)
    if dst_stored.kind in NO_DDL_KINDS:
        raise AppError(
            code="sync_structure_unsupported",
            message=f"Формат {dst_stored.kind} не поддерживает создание таблиц: "
            "структурная синхронизация невозможна",
            http_status=400,
        )
    if not dry_run and dst_stored.read_only:
        raise ReadOnlyViolationError("Подключение приемника открыто в режиме только для чтения")

    publish_event(
        {
            "type": "database_sync_started",
            "source": src_stored.name,
            "target": dst_stored.name,
            "dry_run": dry_run,
        },
        db_path,
    )

    created: list[str] = []
    would_create: list[dict[str, str]] = []
    try:
        with (
            pool_manager.checkout(src_id, src_config) as src_adapter,
            pool_manager.checkout(dst_id, dst_config) as dst_adapter,
        ):
            tables = _plan_tables(
                src_adapter,
                dst_adapter,
                source_database=source.get("database") or None,
                target_database=target.get("database") or None,
                target_kind=dst_stored.kind,
                mode=mode,
            )
            if dry_run:
                would_create = [
                    {"table": entry["table"], "ddl": entry["ddl"]}
                    for entry in tables
                    if entry["status"] == "missing" and entry["ddl"]
                ]
            else:
                for entry in tables:
                    if entry["status"] != "missing" or not entry["ddl"]:
                        continue
                    dst_adapter.execute(entry["ddl"])
                    created.append(entry["table"])
                    log_operation(
                        user=user,
                        connection_id=dst_id,
                        action="sync_database_create_table",
                        object_name=entry["table"],
                        details={"ddl": entry["ddl"]},
                        db_path=db_path,
                    )
    except AppError:
        raise
    except Exception as exc:
        log_error(
            user=user,
            connection_id=dst_id,
            source="sync.database_apply",
            message=str(exc),
            exc=exc,
            db_path=db_path,
        )
        raise

    tasks_created: list[dict[str, Any]] = []
    tasks_reused: list[dict[str, Any]] = []
    tasks_skipped: list[dict[str, Any]] = []
    would_create_tasks: list[str] = []
    if create_tasks:
        existing = {task.name: task for task in list_sync_tasks(db_path=db_path)}
        for entry in tables:
            if entry["issues"]:
                tasks_skipped.append({"table": entry["table"], "issues": list(entry["issues"])})
                continue
            task_name = (
                f"{TASK_NAME_PREFIX}: {src_stored.name} -> {dst_stored.name}: {entry['table']}"
            )
            if len(task_name) > MAX_TASK_NAME_LENGTH:
                task_name = task_name[:MAX_TASK_NAME_LENGTH]
            existing_task = existing.get(task_name)
            if existing_task is not None:
                tasks_reused.append(
                    {
                        "table": entry["table"],
                        "task_id": existing_task.id,
                        "task_name": existing_task.name,
                    }
                )
                continue
            if dry_run:
                would_create_tasks.append(task_name)
                continue
            task = create_sync_task(
                name=task_name,
                source={
                    "connection_id": src_id,
                    "database": source.get("database") or None,
                    "table": entry["table"],
                },
                target={
                    "connection_id": dst_id,
                    "database": target.get("database") or None,
                    "table": entry["target_table"] or entry["table"],
                },
                mode=entry["mode"],
                key_columns=list(entry["key_columns"]),
                auto_add_columns=auto_add_columns,
                db_path=db_path,
            )
            tasks_created.append(
                {"table": entry["table"], "task_id": task.id, "task_name": task.name},
            )

    runs: list[dict[str, Any]] = []
    if run and not dry_run:
        for item in [*tasks_created, *tasks_reused]:
            row: dict[str, Any] = {"table": item["table"], "task_id": item["task_id"]}
            try:
                task = get_sync_task(item["task_id"], db_path=db_path)
                stats = run_sync(task, pool_manager, db_path=db_path, user=user)
                row.update(
                    status=str(stats.get("status") or "ok"),
                    inserted=stats.get("inserted"),
                    updated=stats.get("updated"),
                    deleted=stats.get("deleted"),
                    failed=stats.get("failed"),
                )
            except Exception as exc:
                row["status"] = "error"
                row["error"] = str(exc)
                log_error(
                    user=user,
                    connection_id=dst_id,
                    source="sync.database_apply.run",
                    message=str(exc),
                    exc=exc,
                    context={"table": item["table"], "task_id": item["task_id"]},
                    db_path=db_path,
                )
            runs.append(row)

    duration_ms = int((monotonic() - started) * 1000)
    report = {
        "kind": "database_sync",
        "dry_run": dry_run,
        "source": _endpoint_view(src_id, src_stored, source),
        "target": _endpoint_view(dst_id, dst_stored, target),
        "summary": _summary(tables),
        "created_tables": created,
        "would_create_tables": would_create,
        "tasks_created": tasks_created,
        "tasks_reused": tasks_reused,
        "tasks_skipped": tasks_skipped,
        "would_create_tasks": would_create_tasks,
        "runs": runs,
        "duration_ms": duration_ms,
    }
    publish_event(
        {
            "type": "database_sync_finished",
            "source": src_stored.name,
            "target": dst_stored.name,
            "dry_run": dry_run,
            "created_tables": created,
            "tasks_created": len(tasks_created),
            "runs_total": len(runs),
            "duration_ms": duration_ms,
        },
        db_path,
    )
    return report
