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
from app.db.adapters.base import ReadOnlyViolationError
from app.models.sync import DATABASE_SYNC_TABLE_MODES
from app.services.audit import log_error, log_operation
from app.services.connections import get_connection, get_connection_config
from app.services.events import publish_event
from app.services.sql_dialect import qualify_table
from app.services.sync_convert import (
    NO_DDL_KINDS,
    build_create_table_sql,
    map_type_for_create,
)
from app.services.sync_engine import run_sync
from app.services.sync_tasks import (
    KEYED_SYNC_MODES,
    create_sync_task,
    get_sync_task,
    list_sync_tasks,
    resolve_sync_mode,
)

logger = logging.getLogger(__name__)

# Префикс имен автосоздаваемых задач синхронизации
TASK_NAME_PREFIX = "БД"

MAX_TASK_NAME_LENGTH = 200

# build_create_table_sql и NO_DDL_KINDS переехали в sync_convert (Этап 24):
# теперь тем же DDL-генератором пользуется и движок синхронизации при
# создании отсутствующей таблицы приемника.
__all__ = [
    "build_create_table_sql",
    "plan_database_sync",
    "apply_database_sync",
    "filter_plan_tables",
]


def _resolve_sync_mode(
    requested_mode: str,
    primary_key: list[str],
    keys_in_target: bool = True,
) -> tuple[str, list[str], str | None, bool]:
    """Итоговый режим и ключи таблицы источника - общая логика (sync_tasks)."""
    return resolve_sync_mode(requested_mode, primary_key, keys_in_target)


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
        item.name.casefold(): item.name for item in _list_base_tables(dst_adapter, target_database)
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


def filter_plan_tables(
    tables: list[dict[str, Any]],
    selection: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """Отбирает таблицы плана по выбору пользователя (задача 21).

    Режимы выбора:
    - all            - все таблицы источника (поведение P6.15);
    - selected       - только таблицы из списка selection["tables"]
      (имена сопоставляются без учета регистра, порядок берется из плана);
    - except_blocked - все таблицы, кроме заблокированных: таблица считается
      заблокированной, если у нее есть замечания issues (нет общих колонок,
      не удалось прочитать структуру, нет колонок и т.п.) - такие таблицы
      все равно пропускаются при создании задач, поэтому их можно исключить
      заранее одним переключателем.

    Возвращает кортеж: отфильтрованные записи плана, нормализованный выбор
    (mode + фактические имена выбранных таблиц) и список исключенных таблиц.
    """
    mode = (selection or {}).get("mode") or "all"
    if mode not in DATABASE_SYNC_TABLE_MODES:
        raise AppError(
            code="invalid_table_selection_mode",
            message=f"Неизвестный режим выбора таблиц: {mode!r} "
            f"(допустимо: {', '.join(DATABASE_SYNC_TABLE_MODES)})",
            http_status=400,
        )
    requested = [str(name) for name in ((selection or {}).get("tables") or []) if str(name).strip()]
    if mode == "all":
        return tables, {"mode": "all", "tables": []}, []
    if mode == "selected":
        if not requested:
            raise AppError(
                code="table_selection_empty",
                message="Режим «выбранные таблицы»: отметьте хотя бы одну таблицу "
                "в плане синхронизации",
                http_status=400,
            )
        index = {entry["table"].casefold(): entry for entry in tables}
        unknown = sorted(
            {name for name in requested if name.casefold() not in index}
        )
        if unknown:
            raise AppError(
                code="table_selection_unknown_tables",
                message="Таблицы отсутствуют в источнике (или это представления): "
                + ", ".join(unknown),
                http_status=400,
            )
        seen: set[str] = set()
        picked: list[dict[str, Any]] = []
        for name in requested:
            key = name.casefold()
            if key in seen:
                continue
            seen.add(key)
            picked.append(index[key])
        return (
            picked,
            {"mode": "selected", "tables": [entry["table"] for entry in picked]},
            [entry["table"] for entry in tables if entry["table"].casefold() not in seen],
        )
    # except_blocked: заблокированные - таблицы с замечаниями issues
    picked = [entry for entry in tables if not entry["issues"]]
    blocked = [entry["table"] for entry in tables if entry["issues"]]
    return (
        picked,
        {"mode": "except_blocked", "tables": []},
        blocked,
    )


def filter_plan_tables(
    tables: list[dict[str, Any]],
    selection: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """Отбирает таблицы плана по выбору пользователя (задача 21).

    Режимы выбора:
    - all            - все таблицы источника (поведение P6.15);
    - selected       - только таблицы из списка selection["tables"]:
      имена сопоставляются без учета регистра, порядок берется из плана;
    - except_blocked - все таблицы, кроме заблокированных. Заблокированной
      считается таблица с замечаниями issues (нет общих колонок, не удалось
      прочитать структуру, нет колонок и т.п.): такие таблицы и так
      пропускаются при создании задач, поэтому их можно исключить заранее
      одним переключателем.

    Возвращает кортеж: отфильтрованные записи плана, нормализованный выбор
    (mode + фактические имена выбранных таблиц) и список исключенных таблиц.
    """
    mode = (selection or {}).get("mode") or "all"
    if mode not in DATABASE_SYNC_TABLE_MODES:
        raise AppError(
            code="invalid_table_selection_mode",
            message=f"Неизвестный режим выбора таблиц: {mode!r} "
            f"(допустимо: {', '.join(DATABASE_SYNC_TABLE_MODES)})",
            http_status=400,
        )
    requested = [
        str(name) for name in ((selection or {}).get("tables") or []) if str(name).strip()
    ]
    if mode == "all":
        return tables, {"mode": "all", "tables": []}, []
    if mode == "selected":
        if not requested:
            raise AppError(
                code="table_selection_empty",
                message="Режим «выбранные таблицы»: отметьте хотя бы одну таблицу "
                "в плане синхронизации",
                http_status=400,
            )
        index = {entry["table"].casefold(): entry for entry in tables}
        unknown = sorted({name for name in requested if name.casefold() not in index})
        if unknown:
            raise AppError(
                code="table_selection_unknown_tables",
                message="Таблицы отсутствуют в источнике (или это представления): "
                + ", ".join(unknown),
                http_status=400,
            )
        seen: set[str] = set()
        picked: list[dict[str, Any]] = []
        for name in requested:
            key = name.casefold()
            if key in seen:
                continue
            seen.add(key)
            picked.append(index[key])
        return (
            picked,
            {"mode": "selected", "tables": [entry["table"] for entry in picked]},
            [
                entry["table"]
                for entry in tables
                if entry["table"].casefold() not in seen
            ],
        )
    # except_blocked: заблокированные - таблицы с замечаниями issues
    picked = [entry for entry in tables if not entry["issues"]]
    blocked = [entry["table"] for entry in tables if entry["issues"]]
    return picked, {"mode": "except_blocked", "tables": []}, blocked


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
    table_selection: dict[str, Any] | None = None,
    db_path: Any = None,
) -> dict[str, Any]:
    """План синхронизации баз: сравнение списков таблиц без изменений (P6.15).

    table_selection ограничивает план (задача 21): режимы all | selected |
    except_blocked; сводка (summary) считается только по вошедшим в план
    таблицам, исключенные перечисляются в excluded_tables.
    """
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
        all_tables = _plan_tables(
            src_adapter,
            dst_adapter,
            source_database=source.get("database") or None,
            target_database=target.get("database") or None,
            target_kind=dst_stored.kind,
            mode=mode,
        )
    tables, selection_view, excluded = filter_plan_tables(all_tables, table_selection)
    return {
        "kind": "database_sync_plan",
        "source": _endpoint_view(src_id, src_stored, source),
        "target": _endpoint_view(dst_id, dst_stored, target),
        "mode": mode,
        "auto_add_columns": auto_add_columns,
        "table_selection": selection_view,
        "excluded_tables": excluded,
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
    table_selection: dict[str, Any] | None = None,
    create_tasks: bool = True,
    run: bool = False,
    dry_run: bool = False,
    db_path: Any = None,
    user: str = "sync",
) -> dict[str, Any]:
    """Применяет синхронизацию баз: таблицы, задачи, прогоны (P6.15).

    Пробный прогон (dry_run) выполняет весь план и возвращает DDL и имена
    задач, не записывая ничего ни в приемник, ни в служебную БД.
    table_selection ограничивает обработку выбранными таблицами (задача 21):
    режимы all | selected | except_blocked - таблицы вне выбора не создаются,
    по ним не создаются задачи и не выполняются прогоны.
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
            tables, selection_view, excluded = filter_plan_tables(
                _plan_tables(
                    src_adapter,
                    dst_adapter,
                    source_database=source.get("database") or None,
                    target_database=target.get("database") or None,
                    target_kind=dst_stored.kind,
                    mode=mode,
                ),
                table_selection,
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
        "table_selection": selection_view,
        "excluded_tables": excluded,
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
