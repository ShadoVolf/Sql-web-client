"""Пакетное создание задач синхронизации по нескольким выбранным таблицам.

Мастер синхронизации позволяет отметить сразу несколько таблиц источника -
для каждой пары источник -> приемник создается отдельная задача:

- автовыбор приемника: если таблица приемника не указана, она подбирается
  автоматически - таблица с тем же именем (без учета регистра) в базе
  приемника с тем же именем, что и база источника, иначе - в указанной базе;
  представления не подходят;
- ключевые колонки берутся из первичного ключа таблицы источника; таблицам без
  первичного ключа в ключевых режимах назначается режим replace (замечание);
  если ключи отсутствуют в приемнике, пара пропускается с причиной;
- карта колонок автоматическая (по совпадающим именам), недостающие колонки
  приемника создаются при auto_add_columns=True (см. sync_engine.build_mapping);
- имя задачи: "{prefix}: {таблица}", при конфликте добавляется суффикс " #2",
  " #3" и т.д.; параметр run запускает созданные задачи немедленно (как
  синхронизация баз целиком, P6.15).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.services.audit import log_error
from app.services.connections import get_connection, get_connection_config
from app.services.events import publish_event
from app.services.sync_engine import run_sync
from app.services.sync_tasks import (
    SYNC_MODES,
    create_sync_task,
    get_sync_task,
    list_sync_tasks,
    resolve_sync_mode,
)
from app.services.tables import resolve_table

logger = logging.getLogger(__name__)

MAX_TASK_NAME_LENGTH = 200
NAME_SUFFIX_ATTEMPTS = 20


@dataclass(slots=True)
class _PairPlan:
    """Разобранная пара пакетного создания: источники, приемник, режим."""

    source: dict[str, Any]
    target: dict[str, Any]
    auto_matched: bool
    mode: str
    key_columns: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def match_target_database(adapter: Any, source_database: str | None) -> str | None:
    """База приемника с тем же именем, что и база источника (автовыбор).

    Сравнение без учета регистра: SQLite, MySQL и MSSQL хранят идентификаторы
    в разном регистре. Возвращает None, если совпадающей базы нет.
    """
    if not source_database:
        return None
    try:
        databases = adapter.list_databases()
    except Exception:
        return None
    folded = source_database.casefold()
    for name in databases:
        if str(name).casefold() == folded:
            return name
    return None


def match_target_table(
    adapter: Any,
    target_database: str | None,
    source_table: str,
) -> str | None:
    """Таблица приемника с тем же именем (без учета регистра).

    Представления не подходят: синхронизация работает с таблицами.
    """
    try:
        tables = adapter.list_tables(database=target_database)
    except Exception:
        return None
    folded = source_table.casefold()
    for item in tables:
        if (getattr(item, "table_type", None) or "table") != "table":
            continue
        if str(item.name).casefold() == folded:
            return str(item.name)
    return None


def _plan_pair(
    pair: Any,
    *,
    src_adapter: Any,
    dst_adapter: Any,
    mode: str,
    create_target_table: bool = False,
) -> _PairPlan:
    """Разбирает одну пару: источник, приемник (в том числе автовыбор), режим.

    Этап 24: при create_target_table=True отсутствующая таблица приемника не
    ошибка - задача создается с именем таблицы источника, а сама таблица
    будет создана движком при первом прогоне.
    """
    source = {
        "connection_id": int(pair.source.connection_id),
        "database": pair.source.database or None,
        "table": pair.source.table,
    }
    target = {
        "connection_id": int(pair.target.connection_id),
        "database": pair.target.database or None,
        "table": (pair.target.table or "").strip() or None,
    }

    # Источник: каноническое имя и первичный ключ
    canonical, _ = resolve_table(src_adapter, source["table"], source["database"])
    source["table"] = canonical
    columns = src_adapter.list_columns(canonical, database=source["database"])
    if not columns:
        raise AppError(
            code="table_not_found",
            message=f"Таблица источника '{canonical}' не содержит колонок",
            http_status=404,
        )
    primary_key = [column.name for column in columns if column.primary_key]

    # Приемник: явная таблица или автовыбор по совпадению имени базы и таблицы
    auto_matched = False
    create_note = "таблица приемника не существует - будет создана при первом прогоне"
    if target["table"] is None:
        if target["database"] is None:
            target["database"] = match_target_database(dst_adapter, source["database"])
        found = match_target_table(dst_adapter, target["database"], canonical)
        if found is None:
            if not create_target_table:
                raise AppError(
                    code="sync_target_not_matched",
                    message=(
                        f"Для таблицы '{canonical}' в приемнике не найдена таблица с тем же "
                        "именем: укажите таблицу приемника вручную или включите создание "
                        "отсутствующих таблиц"
                    ),
                    http_status=400,
                )
            # Этап 24: таблицы приемника нет - задача создается с именем
            # источника, таблица появится при первом прогоне
            target["table"] = canonical
            notes = [create_note]
            resolved_mode, key_columns, note, blocked = resolve_sync_mode(
                mode, primary_key, keys_in_target=True
            )
            if note:
                notes.append(note)
            return _PairPlan(
                source=source,
                target=target,
                auto_matched=auto_matched,
                mode=resolved_mode,
                key_columns=key_columns,
                notes=notes,
            )
        target["table"] = found
        auto_matched = True

    try:
        target_canonical, _ = resolve_table(dst_adapter, target["table"], target["database"])
        target_columns = dst_adapter.list_columns(target_canonical, database=target["database"])
    except AppError as exc:
        if exc.code != "table_not_found" or not create_target_table:
            raise
        # Этап 24: явно указанной таблицы приемника нет - создадим при прогоне
        resolved_mode, key_columns, note, blocked = resolve_sync_mode(
            mode, primary_key, keys_in_target=True
        )
        notes = [create_note]
        if note:
            notes.append(note)
        return _PairPlan(
            source=source,
            target=target,
            auto_matched=auto_matched,
            mode=resolved_mode,
            key_columns=key_columns,
            notes=notes,
        )
    target["table"] = target_canonical
    if not target_columns:
        if create_target_table:
            resolved_mode, key_columns, note, blocked = resolve_sync_mode(
                mode, primary_key, keys_in_target=True
            )
            notes = [create_note]
            if note:
                notes.append(note)
            return _PairPlan(
                source=source,
                target=target,
                auto_matched=auto_matched,
                mode=resolved_mode,
                key_columns=key_columns,
                notes=notes,
            )
        raise AppError(
            code="table_not_found",
            message=f"Таблица приемника '{target_canonical}' не содержит колонок",
            http_status=404,
        )

    resolved_mode, key_columns, note, blocked = resolve_sync_mode(
        mode,
        primary_key,
        keys_in_target=all(
            name.casefold() in {column.name.casefold() for column in target_columns}
            for name in primary_key
        ),
    )
    notes = [note] if note else []
    if blocked:
        raise AppError(code="sync_keys_missing_in_target", message=note, http_status=400)

    return _PairPlan(
        source=source,
        target=target,
        auto_matched=auto_matched,
        mode=resolved_mode,
        key_columns=key_columns,
        notes=notes,
    )


def _unique_task_name(base: str, existing_names: set[str]) -> str | None:
    """Свободное имя задачи: база или база с суффиксом " #2", " #3"..."""
    base = base.strip()[:MAX_TASK_NAME_LENGTH]
    if base not in existing_names:
        return base
    for attempt in range(2, NAME_SUFFIX_ATTEMPTS + 1):
        suffix = f" #{attempt}"
        candidate = base[: MAX_TASK_NAME_LENGTH - len(suffix)] + suffix
        if candidate not in existing_names:
            return candidate
    return None


def create_sync_tasks_batch(
    payload: Any,
    pool_manager: Any,
    *,
    db_path: Any = None,
    user: str = "sync",
) -> dict[str, Any]:
    """Создает задачи синхронизации по нескольким парам таблиц.

    Возвращает отчет: созданные задачи (с режимом и ключами каждой), пропущенные
    пары с причинами и, при run=True, статистику прогонов. Прогон выполняет
    обычный run_sync, поэтому журнал прогонов, детали по строкам и события
    WebSocket работают без изменений.
    """
    started = monotonic()
    mode = payload.mode
    if mode not in SYNC_MODES:
        raise AppError(
            code="invalid_sync_mode",
            message=f"Неизвестный режим синхронизации: {mode!r}",
            http_status=400,
        )

    plans: list[_PairPlan] = []
    skipped: list[dict[str, str]] = []
    seen: set[tuple[int, int, str, str, str]] = set()
    for pair in payload.pairs:
        src_id = int(pair.source.connection_id)
        dst_id = int(pair.target.connection_id)
        dedup_key = (
            src_id,
            dst_id,
            str(pair.source.database or ""),
            pair.source.table.casefold(),
            str(pair.target.database or ""),
        )
        if dedup_key in seen:
            continue  # дубликат пары - тихо пропускаем
        seen.add(dedup_key)
        try:
            src_config = get_connection_config(src_id, db_path=db_path)
            dst_config = get_connection_config(dst_id, db_path=db_path)
            with (
                pool_manager.checkout(src_id, src_config) as src_adapter,
                pool_manager.checkout(dst_id, dst_config) as dst_adapter,
            ):
                plans.append(
                    _plan_pair(
                        pair,
                        src_adapter=src_adapter,
                        dst_adapter=dst_adapter,
                        mode=mode,
                        create_target_table=bool(payload.options.create_target_table),
                    )
                )
        except AppError as exc:
            skipped.append({"table": pair.source.table, "reason": exc.message})
        except Exception as exc:  # недоступное подключение и подобные
            logger.warning("Пакетная пара %s пропущена: %s", pair.source.table, exc)
            skipped.append({"table": pair.source.table, "reason": str(exc)})

    created: list[dict[str, Any]] = []
    if plans:
        existing_names = {task.name for task in list_sync_tasks(db_path=db_path)}
        for plan in plans:
            base = f"{payload.name_prefix}: {plan.source['table']}"
            task_name = _unique_task_name(base, existing_names)
            if task_name is None:
                skipped.append(
                    {
                        "table": plan.source["table"],
                        "reason": "не удалось подобрать уникальное имя задачи",
                    }
                )
                continue
            try:
                task = create_sync_task(
                    name=task_name,
                    source=plan.source,
                    target=plan.target,
                    mode=plan.mode,
                    key_columns=plan.key_columns,
                    column_map={},
                    auto_add_columns=payload.auto_add_columns,
                    options=payload.options.model_dump(),
                    enabled=payload.enabled,
                    db_path=db_path,
                )
            except AppError as exc:
                skipped.append({"table": plan.source["table"], "reason": exc.message})
                continue
            existing_names.add(task.name)
            created.append(
                {
                    "table": plan.source["table"],
                    "target_table": plan.target["table"],
                    "target_connection_id": plan.target["connection_id"],
                    "task_id": task.id,
                    "task_name": task.name,
                    "mode": task.mode,
                    "key_columns": task.key_columns,
                    "auto_matched": plan.auto_matched,
                    "notes": plan.notes,
                }
            )

    runs: list[dict[str, Any]] = []
    if payload.run and created:
        for item in created:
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
                    connection_id=int(item.get("target_connection_id") or 0),
                    source="sync.batch_create.run",
                    message=str(exc),
                    exc=exc,
                    context={"table": item["table"], "task_id": item["task_id"]},
                    db_path=db_path,
                )
            runs.append(row)

    duration_ms = int((monotonic() - started) * 1000)
    src_view = _connection_view(payload.pairs[0].source.connection_id, db_path)
    dst_view = _connection_view(payload.pairs[0].target.connection_id, db_path)
    report = {
        "kind": "sync_tasks_batch",
        "prefix": payload.name_prefix,
        "mode": mode,
        "source": src_view,
        "target": dst_view,
        "created": created,
        "skipped": skipped,
        "runs": runs,
        "duration_ms": duration_ms,
    }
    publish_event(
        {
            "type": "sync_batch_finished",
            "prefix": payload.name_prefix,
            "tasks_created": len(created),
            "tasks_skipped": len(skipped),
            "runs_total": len(runs),
            "duration_ms": duration_ms,
        },
        db_path,
    )
    return report


def _connection_view(connection_id: int, db_path: Any) -> dict[str, Any] | None:
    """Краткое представление подключения для отчета (None, если удалено)."""
    try:
        stored = get_connection(connection_id, db_path=db_path)
    except AppError:
        return None
    return {
        "id": stored.id,
        "name": stored.name,
        "kind": stored.kind,
        "read_only": bool(stored.read_only),
    }
