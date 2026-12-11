"""Перекрестная синхронизация таблиц между MSSQL и MySQL (Этап 12).

Переносит на Python проверенную логику Java-проекта Main
(src/java/Admin/DB/Sync: DB_Sync, DB_SYNC_SERVER, SyncLots):

- статус синхронизации таблицы по числу строк источника и приемника,
  как SyncLots.getTablesSyncOptions: status = target/source * 100;
  < 100 - дозалить новые строки (AddRows), > 100.2 - полная перезагрузка
  (FULL), пустой источник и непустой приемник - 200 (лишние данные);
- AddRows (AddRowIndex): дозаливка только новых строк - читается максимум
  ключа приемника и берутся строки источника с ключом больше него,
  пакетами по batch_size, insert блоками;
- FULL: truncate приемника и перезаливка всех данных пакетами
  (как db.makeFullSync из Java);
- UPSET (upsert по ключу): обновление существующих и вставка отсутствующих
  строк - обобщенный режим для таблиц, меняющихся в обе стороны;
- сопоставление колонок: по именам без учета регистра либо по явной карте
  (TableFields из Java: имя колонки источника -> имя колонки приемника);
- статус синхронизации и результаты пишутся в журнал прогонов
  cross_sync_runs служебной БД; строки процесса - в живой лог
  (отдельный буфер CROSS_LOG_STORE) и в WebSocket-события cross_log.

Управление как у обычной синхронизации (Этап 12): остановка в процессе
через реестр прогонов CROSS_RUN_REGISTRY, опция «остановка при ошибке»,
уведомления об ошибках в Rocket.Chat (категория cross_sync).

Реализация универсальна: работает для любой пары подключений с записываемым
приемником, но вкладка «MSSQL ↔ MySQL» ограничивает выбор этими типами
(как в исходном Java-коде: Source="MSSql", Target="mySql").
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import ColumnInfo
from app.services.alerts import ALERT_CLIENT
from app.services.audit import log_error, log_operation
from app.services.connections import get_connection, get_connection_config
from app.services.events import publish_event
from app.services.sql_dialect import build_insert_sql, build_limit, placeholder, quote_ident
from app.services.sync_control import SyncCancelledError, SyncStopOnError, SyncRunRegistry
from app.services.sync_convert import convert_value
from app.services.sync_database import build_create_table_sql
from app.services.sync_live_log import SyncLiveLogStore
from app.db.service_db import open_service_db, service_db_session

logger = logging.getLogger(__name__)

# Режимы синхронизации (аналоги SyncType из Java DB_SYNC_SERVER)
CROSS_SYNC_MODES: tuple[str, ...] = ("addrows", "full", "upsert")
DEFAULT_BATCH_SIZE = 2000  # как в Java SyncLots: страницы по 2000 строк
INSERT_BLOCK = 50  # размер блока транзакции вставки (как insertByBlockPR)

# Группа типов серверных СУБД, между которыми выполняется перекрестная
# синхронизация; файловые форматы (dbf/mdb) приемником запрещены
CROSS_SYNC_KINDS: tuple[str, ...] = ("mssql", "mysql", "sqlite")

VALID_CROSS_RUN_STATUSES = ("running", "ok", "error", "stopped")


class CrossSyncLiveLogStore(SyncLiveLogStore):
    """Живой лог перекрестной синхронизации: тот же формат, свой буфер."""


CROSS_LOG_STORE = CrossSyncLiveLogStore()

# Отдельный реестр активных прогонов: не смешивается с задачами обычной
# синхронизации (sync_task_id=0 у cross-прогонов)
CROSS_RUN_REGISTRY = SyncRunRegistry()


# ---------- Служебные структуры ----------


class _CrossRun:
    """Состояние прогона перекрестной синхронизации."""

    def __init__(
        self,
        run_id: int,
        source: dict[str, Any],
        target: dict[str, Any],
        mode: str,
        dry_run: bool,
        user: str,
        *,
        stop_event: threading.Event | None = None,
        stop_on_error: bool = False,
        batch_size: int = DEFAULT_BATCH_SIZE,
        column_map: dict[str, str] | None = None,
    ) -> None:
        self.run_id = run_id
        self.source = source
        self.target = target
        self.mode = mode
        self.dry_run = dry_run
        self.user = user
        self.stop_event = stop_event
        self.stop_on_error = bool(stop_on_error)
        self.batch_size = max(1, int(batch_size))
        self.stats: dict[str, int] = {
            "processed": 0,
            "inserted": 0,
            "updated": 0,
            "failed": 0,
            "batches": 0,
        }
        self.details: list[dict[str, Any]] = []
        # Карта колонок (имя источника -> имя приемника); None - по именам
        self.column_map: dict[str, str] | None = dict(column_map) if column_map else None

    def check_stop(self) -> None:
        if self.stop_event is not None and self.stop_event.is_set():
            raise SyncCancelledError(f"Перекрестная синхронизация #{self.run_id} остановлена пользователем")

    def check_error_stop(self) -> None:
        if self.stop_on_error and self.stats["failed"] > 0:
            raise SyncStopOnError(
                f"Перекрестная синхронизация #{self.run_id} остановлена по опции "
                f"«остановка при ошибке»: ошибок строк: {self.stats['failed']}"
            )

    def log(self, message: str, *, level: str = "info", phase: str | None = None, status: str | None = None) -> None:
        entry = CROSS_LOG_STORE.append(
            run_id=self.run_id,
            task_id=0,
            task_name=f"{self.source.get('name')} -> {self.target.get('name')}",
            dry_run=self.dry_run,
            level=level,
            message=message,
            phase=phase,
            status=status,
            stats=dict(self.stats),
        )
        publish_event(
            {
                "type": "cross_log",
                "cross_run_id": self.run_id,
                "mode": self.mode,
                "dry_run": self.dry_run,
                "phase": phase,
                "status": status,
                "entry": entry,
            },
        )

    def detail(self, *, level: str, row_key: str | None, action: str, message: str) -> None:
        """Деталь прогона пишется в живой лог (sync_details привязан FK к
        sync_runs и для перекрестных прогонов не используется)."""
        self.log(
            message,
            level=level if level in ("info", "warning", "error") else "info",
            phase=action,
        )

    def flush_details(self, db_path: Any = None) -> None:
        """Совместимость с движком обычной синхронизации: детали уже в логе."""
        self.details = []


# ---------- Журнал прогонов в служебной БД ----------


def try_start_cross_run(
    *,
    mode: str,
    source_connection_id: int,
    target_connection_id: int,
    source_table: str,
    target_table: str,
    user: str,
    db_path: Any = None,
) -> int:
    """Регистрирует прогон перекрестной синхронизации и возвращает его id.

    Параллельный прогон одной пары таблиц запрещен (как try_start_sync_run).
    """
    conn = open_service_db(db_path)
    try:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT id FROM cross_sync_runs WHERE status = 'running' AND "
                "source_connection_id = ? AND target_connection_id = ? AND source_table = ?",
                (source_connection_id, target_connection_id, source_table),
            ).fetchone()
            if row is not None:
                conn.execute("ROLLBACK")
                raise AppError(
                    code="cross_sync_already_running",
                    message=f"Перекрестная синхронизация {source_table} уже выполняется",
                    http_status=409,
                )
            cur = conn.execute(
                "INSERT INTO cross_sync_runs (mode, source_connection_id, target_connection_id, "
                "source_table, target_table, user) VALUES (?, ?, ?, ?, ?, ?)",
                (mode, source_connection_id, target_connection_id, source_table, target_table, user),
            )
            run_id = int(cur.lastrowid)
            conn.execute("COMMIT")
            return run_id
        except AppError:
            raise
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def finish_cross_run(
    run_id: int,
    *,
    status: str,
    message: str | None = None,
    stats: dict[str, Any] | None = None,
    db_path: Any = None,
) -> None:
    """Завершает запись cross_sync_runs."""
    if status not in VALID_CROSS_RUN_STATUSES:
        status = "error"
    stats_text = json.dumps(stats, ensure_ascii=False) if stats else None
    with service_db_session(db_path) as conn:
        conn.execute(
            "UPDATE cross_sync_runs SET finished_at = datetime('now'), status = ?, "
            "message = ?, stats = ? WHERE id = ?",
            (status, message, stats_text, run_id),
        )


def list_cross_runs(
    *,
    limit: int = 50,
    db_path: Any = None,
) -> list[dict[str, Any]]:
    """Журнал прогонов перекрестной синхронизации (новые первыми)."""
    safe_limit = max(1, min(limit, 500))
    with service_db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT r.*, sc.name AS source_name, tc.name AS target_name "
            "FROM cross_sync_runs r "
            "LEFT JOIN connections sc ON sc.id = r.source_connection_id "
            "LEFT JOIN connections tc ON tc.id = r.target_connection_id "
            "ORDER BY r.id DESC LIMIT ?",
            (safe_limit,),
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        raw = item.get("stats")
        if raw:
            try:
                item["stats"] = json.loads(raw)
            except (TypeError, ValueError):
                item["stats"] = {}
        else:
            item["stats"] = {}
        items.append(item)
    return items


def clear_cross_runs(*, keep_running: bool = True, db_path: Any = None) -> dict[str, int]:
    """Очищает журнал прогонов перекрестной синхронизации (Этап 12)."""
    where_sql = " WHERE status != 'running'" if keep_running else ""
    with service_db_session(db_path) as conn:
        cur = conn.execute(f"DELETE FROM cross_sync_runs{where_sql}")
        return {"runs": int(cur.rowcount)}


# ---------- Сравнение статусов (как getTablesSyncOptions из Java) ----------


def _table_exists(adapter: Any, table: str, database: str | None) -> bool:
    folded = table.casefold()
    for item in adapter.list_tables(database=database):
        if (item.table_type or "table") == "table" and item.name.casefold() == folded:
            return True
    return False


def _resolve_table_name(adapter: Any, table: str, database: str | None) -> str:
    """Фактическое имя таблицы с учетом регистра (как в Java: toLowerCase)."""
    for item in adapter.list_tables(database=database):
        if (item.table_type or "table") == "table" and item.name.casefold() == table.casefold():
            return item.name
    return table


def _count_rows(adapter: Any, qualified: str) -> int:
    result = adapter.select(f"SELECT COUNT(*) FROM {qualified}")
    return int(result.rows[0][0]) if result.rows else 0


def cross_status(
    source: dict[str, Any],
    target: dict[str, Any],
    pool_manager: Any,
    *,
    tables: list[str],
    db_path: Any = None,
) -> dict[str, Any]:
    """Статус синхронизации таблиц: числа строк и процент (как в Java).

    Для каждой таблицы: число строк в источнике и приемнике, процент
    (target/source * 100), требуемый режим: full / addrows / ok / missing.
    """
    src_id = int(source["connection_id"])
    dst_id = int(target["connection_id"])
    src_config = get_connection_config(src_id, db_path=db_path)
    dst_config = get_connection_config(dst_id, db_path=db_path)
    src_stored = get_connection(src_id, db_path=db_path)
    dst_stored = get_connection(dst_id, db_path=db_path)
    entries: list[dict[str, Any]] = []
    with (
        pool_manager.checkout(src_id, src_config) as src_adapter,
        pool_manager.checkout(dst_id, dst_config) as dst_adapter,
    ):
        for raw_name in tables:
            table = str(raw_name).strip()
            if not table:
                continue
            entry: dict[str, Any] = {
                "table": table,
                "source_table": None,
                "target_table": None,
                "source_rows": None,
                "target_rows": None,
                "sync_percent": None,
                "recommended_mode": None,
                "primary_key": [],
                "issues": [],
            }
            entries.append(entry)
            try:
                if not _table_exists(src_adapter, table, source.get("database")):
                    entry["issues"].append("таблица отсутствует в источнике")
                    continue
                source_table = _resolve_table_name(src_adapter, table, source.get("database"))
                entry["source_table"] = source_table
                src_columns = src_adapter.list_columns(source_table, database=source.get("database"))
                entry["primary_key"] = [c.name for c in src_columns if c.primary_key]
                entry["source_rows"] = _count_rows(
                    src_adapter,
                    _qualified(src_stored.kind, source_table, source.get("database")),
                )
                if not _table_exists(dst_adapter, table, target.get("database")):
                    entry["target_rows"] = 0
                    entry["sync_percent"] = 0
                    entry["recommended_mode"] = "full"
                    entry["issues"].append("таблицы нет в приемнике: будет создана полная перезаливка")
                    continue
                target_table = _resolve_table_name(dst_adapter, table, target.get("database"))
                entry["target_table"] = target_table
                entry["target_rows"] = _count_rows(
                    dst_adapter,
                    _qualified(dst_stored.kind, target_table, target.get("database")),
                )
                entry["sync_percent"] = _sync_percent(entry["source_rows"], entry["target_rows"])
                entry["recommended_mode"] = _recommend_mode(
                    entry["source_rows"], entry["target_rows"], entry["sync_percent"]
                )
            except AppError:
                raise
            except Exception as exc:
                entry["issues"].append(f"ошибка проверки: {exc}")
    return {
        "kind": "cross_sync_status",
        "source": _endpoint_view(src_id, src_stored, source),
        "target": _endpoint_view(dst_id, dst_stored, target),
        "tables": entries,
    }


def _sync_percent(source_rows: int, target_rows: int) -> float:
    """Процент синхронизации как в Java SyncLots.getTablesSyncOptions."""
    if source_rows == 0:
        # в Java: пустой источник и непустой приемник -> 200 (перелив данных)
        return 200.0 if target_rows > 0 else 100.0
    percent = (target_rows / source_rows) * 100.0
    return round(percent, 5)


def _recommend_mode(source_rows: int, target_rows: int, percent: float | None) -> str:
    if percent is None or percent < 100:
        return "addrows" if target_rows > 0 else "full"
    if percent > 100.2 or percent == 200.0:
        return "full"
    return "ok"


def _endpoint_view(connection_id: int, stored: Any, spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "connection_id": connection_id,
        "name": stored.name,
        "kind": stored.kind,
        "database": spec.get("database") or None,
        "read_only": bool(stored.read_only),
    }


def _qualified(kind: str, table: str, database: str | None) -> str:
    from app.services.sql_dialect import qualify_table

    return qualify_table(kind, table, database=database)


# ---------- Прогон перекрестной синхронизации ----------


def _column_map(entries: list[ColumnInfo], explicit: dict[str, str] | None) -> list[tuple[str, str]]:
    """Пары (колонка источника -> колонка приемника).

    Явная карта имеет приоритет; остальное сопоставляется по именам
    без учета регистра (как TableFields/getTableFields в Java).
    """
    mapping: list[tuple[str, str]] = []
    used_targets: set[str] = set()
    explicit_folded = {
        str(k).casefold(): str(v) for k, v in (explicit or {}).items() if k and v
    }
    for column in entries:
        target_name = explicit_folded.get(column.name.casefold())
        if target_name is None:
            target_name = column.name
        folded = target_name.casefold()
        if folded in used_targets:
            continue
        used_targets.add(folded)
        mapping.append((column.name, target_name))
    return mapping


def _max_key_value(
    dst_adapter: Any,
    dst_kind: str,
    qualified: str,
    key_column: str,
) -> Any:
    """Максимальное значение ключа приемника (как PrimaryIndex из Java)."""
    limit_sql, limit_params = build_limit(dst_kind, limit=1, offset=0)
    sql = (
        f"SELECT {quote_ident(dst_kind, key_column)} FROM {qualified} "
        f"ORDER BY {quote_ident(dst_kind, key_column)} DESC{limit_sql}"
    )
    result = dst_adapter.select(sql, list(limit_params))
    return result.rows[0][0] if result.rows else None


def run_cross_sync(
    source: dict[str, Any],
    target: dict[str, Any],
    pool_manager: Any,
    *,
    table: str,
    mode: str,
    run_id: int,
    user: str = "sync",
    dry_run: bool = False,
    stop_on_error: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
    column_map: dict[str, str] | None = None,
    db_path: Any = None,
) -> dict[str, Any]:
    """Выполняет прогон перекрестной синхронизации одной таблицы.

    Реализует сценарии Java DB_SYNC_SERVER: проверка статуса таблицы,
    дозаливка новых строк (AddRows) или полная перезаливка (FULL); журнал
    процесса - в живой лог и WebSocket. Пробный прогон (dry_run) только
    фиксирует статус без записи в приемник.
    """
    if mode not in CROSS_SYNC_MODES:
        raise AppError(
            code="invalid_cross_sync_mode",
            message=f"Неизвестный режим перекрестной синхронизации: {mode!r}",
            http_status=400,
        )
    src_id = int(source["connection_id"])
    dst_id = int(target["connection_id"])
    src_stored = get_connection(src_id, db_path=db_path)
    dst_stored = get_connection(dst_id, db_path=db_path)
    if dry_run:
        dry_stats = {
            "kind": "cross_sync",
            "status": "dry_run",
            "run_id": run_id,
            "dry_run": True,
            "table": table,
            "mode": mode,
        }
        finish_cross_run(run_id, status="dry_run", message="Пробный прогон", stats=dry_stats, db_path=db_path)
        return dry_stats

    stop_event = CROSS_RUN_REGISTRY.register(
        run_id=run_id,
        sync_task_id=0,
        task_name=f"{src_stored.name} -> {dst_stored.name}: {table}",
        dry_run=dry_run,
        user=user,
    )
    run = _CrossRun(
        run_id,
        _endpoint_view(src_id, src_stored, source),
        _endpoint_view(dst_id, dst_stored, target),
        mode,
        dry_run,
        user,
        stop_event=stop_event,
        stop_on_error=stop_on_error,
        batch_size=batch_size,
        column_map=column_map,
    )
    started = monotonic()
    run.log(
        f"Перекрестная синхронизация #{run_id} запущена: {src_stored.name} ({src_stored.kind})"
        f" -> {dst_stored.name} ({dst_stored.kind}), таблица {table}, режим {mode}",
        phase="start",
        status="running",
    )
    publish_event(
        {
            "type": "cross_started",
            "cross_run_id": run_id,
            "source": run.source.get("name"),
            "target": run.target.get("name"),
            "table": table,
            "mode": mode,
        },
    )
    try:
        src_config = get_connection_config(src_id, db_path=db_path)
        dst_config = get_connection_config(dst_id, db_path=db_path)
        if dst_stored.read_only:
            raise AppError(
                code="read_only_target",
                message="Подключение приемника открыто в режиме только для чтения",
                http_status=400,
            )
        with (
            pool_manager.checkout(src_id, src_config) as src_adapter,
            pool_manager.checkout(dst_id, dst_config) as dst_adapter,
        ):
            _run_table(run, src_adapter, src_stored, dst_adapter, dst_stored, source, target, table, db_path)
        duration_ms = int((monotonic() - started) * 1000)
        run_status = "error" if run.stats["failed"] else "ok"
        run.log(
            f"Прогон #{run_id} завершен за {duration_ms} мс: обработано "
            f"{run.stats['processed']}, вставлено {run.stats['inserted']}, "
            f"обновлено {run.stats['updated']}, ошибок {run.stats['failed']}",
            level="info" if run_status == "ok" else "error",
            phase="finish",
            status=run_status,
        )
        result = {
            "kind": "cross_sync",
            "status": run_status,
            "run_id": run_id,
            "table": table,
            "mode": mode,
            "duration_ms": duration_ms,
            **run.stats,
        }
        finish_cross_run(
            run_id,
            status=run_status,
            message=(
                f"Перекрестная синхронизация ({mode}): обработано {run.stats['processed']}, "
                f"вставлено {run.stats['inserted']}, обновлено {run.stats['updated']}, "
                f"ошибок {run.stats['failed']}"
            ),
            stats=result,
            db_path=db_path,
        )
        log_operation(
            user=user,
            connection_id=dst_id,
            action="cross_sync_run",
            object_name=f"{src_stored.name}.{table} -> {dst_stored.name}.{table}",
            details={"cross_run_id": run_id, "mode": mode, **run.stats},
            rows_affected=run.stats["inserted"] + run.stats["updated"],
            duration_ms=duration_ms,
            db_path=db_path,
        )
        publish_event(
            {
                "type": "cross_finished",
                "cross_run_id": run_id,
                "table": table,
                "mode": mode,
                "status": run_status,
                "duration_ms": duration_ms,
                **run.stats,
            },
        )
        return result
    except (SyncCancelledError, SyncStopOnError) as exc:
        duration_ms = int((monotonic() - started) * 1000)
        cancelled = isinstance(exc, SyncCancelledError)
        run_status = "stopped" if cancelled else "error"
        message = str(exc)
        run.log(
            f"Прогон #{run_id} остановлен за {duration_ms} мс: {message}",
            level="warning" if cancelled else "error",
            phase="stopped" if cancelled else "error",
            status=run_status,
        )
        finish_cross_run(
            run_id,
            status=run_status,
            message=message,
            stats={"kind": "cross_sync", "status": run_status, "run_id": run_id, "duration_ms": duration_ms, **run.stats},
            db_path=db_path,
        )
        if cancelled:
            log_operation(
                user=user,
                connection_id=dst_id,
                action="cross_sync_stopped",
                object_name=table,
                details={"cross_run_id": run_id},
                db_path=db_path,
            )
        else:
            log_error(
                user=user,
                connection_id=dst_id,
                source="cross_sync.run",
                message=str(exc),
                exc=exc,
                context={"cross_run_id": run_id, "table": table, "mode": mode},
                db_path=db_path,
            )
        publish_event(
            {"type": "cross_finished", "cross_run_id": run_id, "table": table, "status": run_status, "message": message},
        )
        return {"kind": "cross_sync", "status": run_status, "run_id": run_id, **run.stats}
    except Exception as exc:
        duration_ms = int((monotonic() - started) * 1000)
        run.log(
            f"Прогон #{run_id} аварийно завершен за {duration_ms} мс: {type(exc).__name__}: {exc}",
            level="error",
            phase="error",
            status="error",
        )
        finish_cross_run(
            run_id,
            status="error",
            message=f"{type(exc).__name__}: {exc}",
            stats={"kind": "cross_sync", "status": "error", "run_id": run_id, "duration_ms": duration_ms, **run.stats},
            db_path=db_path,
        )
        log_error(
            user=user,
            connection_id=dst_id,
            source="cross_sync.run",
            message=str(exc),
            exc=exc,
            context={"cross_run_id": run_id, "table": table, "mode": mode},
            db_path=db_path,
        )
        publish_event(
            {"type": "cross_finished", "cross_run_id": run_id, "table": table, "status": "error", "message": str(exc)},
        )
        raise
    finally:
        CROSS_RUN_REGISTRY.unregister(run_id)


def _run_table(
    run: _CrossRun,
    src_adapter: Any,
    src_stored: Any,
    dst_adapter: Any,
    dst_stored: Any,
    source: dict[str, Any],
    target: dict[str, Any],
    table: str,
    db_path: Any,
) -> None:
    """Сценарий одной таблицы: подготовка, статус, вызов режима (как Java)."""
    src_kind = src_stored.kind
    dst_kind = dst_stored.kind
    source_table = _resolve_table_name(src_adapter, table, source.get("database"))
    if not _table_exists(src_adapter, source_table, source.get("database")):
        raise AppError(
            code="cross_sync_table_missing",
            message=f"Таблица {table} отсутствует в источнике {src_stored.name}",
            http_status=404,
        )
    src_columns = src_adapter.list_columns(source_table, database=source.get("database"))
    src_qualified = _qualified(src_kind, source_table, source.get("database"))

    target_exists = _table_exists(dst_adapter, table, target.get("database"))
    target_table = _resolve_table_name(dst_adapter, table, target.get("database")) if target_exists else table
    dst_qualified = _qualified(dst_kind, target_table, target.get("database"))

    # Таблицы нет в приемнике - создаем по структуре источника, как
    # CreateTableIfNotExist в Java DB_Sync (Этап 12)
    if not target_exists and not run.dry_run:
        primary_key = [c.name for c in src_columns if c.primary_key]
        ddl = build_create_table_sql(dst_kind, dst_qualified, src_columns, primary_key)
        dst_adapter.execute(ddl)
        run.log(
            f"Таблицы нет в приемнике: создана по структуре источника ({len(src_columns)} колонок)",
            level="warning",
            phase="schema",
        )
        target_exists = True

    mapping = _column_map(src_columns, run.column_map)
    if not mapping:
        raise AppError(
            code="cross_sync_no_columns",
            message=f"Таблица {table} не содержит колонок",
            http_status=400,
        )
    run.log(
        f"Карта колонок: {len(mapping)}; ключей: "
        f"{', '.join(c.name for c in src_columns if c.primary_key) or 'нет'}",
        phase="prepare",
    )

    src_rows = _count_rows(src_adapter, src_qualified)
    # Колонки приемника перечитываются после возможного создания таблицы
    dst_columns: list[ColumnInfo] = (
        dst_adapter.list_columns(target_table, database=target.get("database")) if target_exists else []
    )
    dst_folds = {c.name.casefold() for c in dst_columns}
    common_pairs = [(s, t) for s, t in mapping if t.casefold() in dst_folds] if target_exists else mapping
    dst_rows = _count_rows(dst_adapter, dst_qualified) if target_exists else 0
    percent = _sync_percent(src_rows, dst_rows)
    recommended = _recommend_mode(src_rows, dst_rows, percent)
    run.log(
        f"Строк в источнике: {src_rows}, в приемнике: {dst_rows}, "
        f"статус синхронизации {percent}%, рекомендованный режим: {recommended}",
        phase="prepare",
    )
    run.detail(
        level="info",
        row_key=None,
        action="status",
        message=f"Источник {src_rows} строк, приемник {dst_rows} строк, статус {percent}%",
    )
    run.flush_details(db_path)

    effective_mode = run.mode
    if run.mode == "addrows" and not target_exists:
        run.log("Таблицы нет в приемнике: режим addrows заменен на full", level="warning", phase="prepare")
        effective_mode = "full"

    primary_keys = [c.name for c in src_columns if c.primary_key]
    key_source = primary_keys[0] if primary_keys else (mapping[0][0] if mapping else None)
    key_target = next((t for s, t in common_pairs if s == key_source), key_source)

    if effective_mode == "full":
        _run_full(run, src_adapter, src_kind, src_qualified, dst_adapter, dst_kind, dst_qualified, common_pairs)
    elif effective_mode == "addrows":
        if not key_source or (target_exists and key_target.casefold() not in dst_folds):
            run.log(
                "Ключевой колонки нет в приемнике: режим addrows заменен на full",
                level="warning",
                phase="prepare",
            )
            _run_full(run, src_adapter, src_kind, src_qualified, dst_adapter, dst_kind, dst_qualified, common_pairs)
        else:
            _run_addrows(
                run,
                src_adapter,
                src_kind,
                src_qualified,
                dst_adapter,
                dst_kind,
                dst_qualified,
                common_pairs,
                key_source,
                key_target,
            )
    else:  # upsert
        if not key_source:
            raise AppError(
                code="cross_sync_key_missing",
                message="Режим upsert требует ключевую колонку (первичный ключ) источника",
                http_status=400,
            )
        _run_upsert(
            run,
            src_adapter,
            src_kind,
            src_qualified,
            dst_adapter,
            dst_kind,
            dst_qualified,
            common_pairs,
            key_source,
            key_target,
        )


def _insert_page(
    run: _CrossRun,
    dst_adapter: Any,
    dst_kind: str,
    dst_qualified: str,
    pairs: list[tuple[str, str]],
    rows: list[list[Any]],
    src_columns: list[str],
    dst_columns: dict[str, ColumnInfo],
) -> None:
    """Вставка блока строк в приемнике в транзакции (как insertByBlockPR).

    При сбое блока транзакция откатывается и строки повторяются по одной:
    сбой изолируется в конкретной строке и попадает в журнал (P6.10).
    """
    if not rows:
        return
    insert_sql = build_insert_sql(dst_kind, dst_qualified, [t for _, t in pairs])
    block = INSERT_BLOCK
    index_of = {s: i for i, s in enumerate(src_columns)}

    def _row_values(row: list[Any]) -> list[Any]:
        values: list[Any] = []
        for s, t in pairs:
            raw = row[index_of[s]] if s in index_of else None
            column = dst_columns.get(t.casefold())
            if column is not None:
                try:
                    values.append(convert_value(raw, column, dst_kind))
                except (ValueError, TypeError, OverflowError, ArithmeticError):
                    values.append(raw)
            else:
                values.append(raw)
        return values

    for start in range(0, len(rows), block):
        run.check_stop()
        chunk = rows[start : start + block]
        dst_adapter.begin()
        try:
            for row in chunk:
                run.check_stop()
                dst_adapter.execute(insert_sql, _row_values(row))
                run.stats["inserted"] += 1
            dst_adapter.commit()
            run.stats["batches"] += 1
        except Exception:
            with contextlib.suppress(Exception):
                dst_adapter.rollback()
            # Повтор по одной строке: сбой изолируется в конкретной строке (P6.10)
            for row in chunk:
                run.check_stop()
                key_display = str(row[index_of[pairs[0][0]]]) if pairs else None
                try:
                    dst_adapter.begin()
                    dst_adapter.execute(insert_sql, _row_values(row))
                    dst_adapter.commit()
                    run.stats["inserted"] += 1
                except Exception as row_exc:
                    with contextlib.suppress(Exception):
                        dst_adapter.rollback()
                    run.stats["failed"] += 1
                    run.detail(
                        level="error",
                        row_key=key_display,
                        action="insert",
                        message=f"Ошибка вставки строки: {row_exc}",
                    )
                    run.log(
                        f"Строка {key_display}: ошибка вставки: {row_exc}",
                        level="error",
                        phase="writing",
                    )
                    run.check_error_stop()


def _run_full(
    run: _CrossRun,
    src_adapter: Any,
    src_kind: str,
    src_qualified: str,
    dst_adapter: Any,
    dst_kind: str,
    dst_qualified: str,
    pairs: list[tuple[str, str]],
) -> None:
    """Полная перезаливка: truncate приемника, пакетное чтение и вставка."""
    src_columns = [s for s, _ in pairs]
    dst_columns = _dst_columns(dst_adapter, dst_qualified, dst_kind, pairs)
    run.log("Полная перезаливка: очищаю приемник", phase="writing")
    if not run.dry_run:
        dst_adapter.execute(f"DELETE FROM {dst_qualified}")
    order = src_columns
    offset = 0
    limit_sql, limit_params = build_limit(src_kind, limit=run.batch_size, offset=0)
    while True:
        run.check_stop()
        select_list = ", ".join(quote_ident(src_kind, name) for name in src_columns)
        order_sql = ", ".join(quote_ident(src_kind, name) for name in order)
        limit_sql, limit_params = build_limit(src_kind, limit=run.batch_size, offset=offset)
        page = src_adapter.select(
            f"SELECT {select_list} FROM {src_qualified} ORDER BY {order_sql}{limit_sql}",
            list(limit_params),
        )
        rows = page.rows
        if not rows:
            break
        run.stats["processed"] += len(rows)
        if not run.dry_run:
            _insert_page(run, dst_adapter, dst_kind, dst_qualified, pairs, rows, src_columns, dst_columns)
        run.log(
            f"Прочитано {run.stats['processed']} строк источника, вставлено {run.stats['inserted']}",
            phase="writing",
        )
        if len(rows) < run.batch_size:
            break
        offset += run.batch_size


def _run_addrows(
    run: _CrossRun,
    src_adapter: Any,
    src_kind: str,
    src_qualified: str,
    dst_adapter: Any,
    dst_kind: str,
    dst_qualified: str,
    pairs: list[tuple[str, str]],
    key_source: str,
    key_target: str,
) -> None:
    """Дозаливка новых строк: ключ источника > максимума приемника (AddRowIndex)."""
    src_columns = [s for s, _ in pairs]
    dst_columns = _dst_columns(dst_adapter, dst_qualified, dst_kind, pairs)
    max_key = _max_key_value(dst_adapter, dst_kind, dst_qualified, key_target)
    run.log(
        f"Дозаливка новых строк: максимум ключа приемника {key_target} = {max_key!r}",
        phase="writing",
    )
    order = [key_source] + [c for c in src_columns if c != key_source]
    ph = placeholder(src_kind)
    select_list = ", ".join(quote_ident(src_kind, name) for name in src_columns)
    order_sql = ", ".join(quote_ident(src_kind, name) for name in order)
    offset = 0
    while True:
        run.check_stop()
        limit_sql, limit_params = build_limit(src_kind, limit=run.batch_size, offset=offset)
        where_sql = f" WHERE {quote_ident(src_kind, key_source)} > {ph}" if max_key is not None else ""
        params: list[Any] = ([max_key] if max_key is not None else []) + list(limit_params)
        page = src_adapter.select(
            f"SELECT {select_list} FROM {src_qualified}{where_sql} ORDER BY {order_sql}{limit_sql}",
            params,
        )
        rows = page.rows
        if not rows:
            break
        run.stats["processed"] += len(rows)
        if not run.dry_run:
            _insert_page(run, dst_adapter, dst_kind, dst_qualified, pairs, rows, src_columns, dst_columns)
        run.log(
            f"Прочитано {run.stats['processed']} новых строк, вставлено {run.stats['inserted']}",
            phase="writing",
        )
        if len(rows) < run.batch_size:
            break
        offset += run.batch_size


def _run_upsert(
    run: _CrossRun,
    src_adapter: Any,
    src_kind: str,
    src_qualified: str,
    dst_adapter: Any,
    dst_kind: str,
    dst_qualified: str,
    pairs: list[tuple[str, str]],
    key_source: str,
    key_target: str,
) -> None:
    """Upsert по ключу: обновление существующих, вставка отсутствующих."""
    src_columns = [s for s, _ in pairs]
    dst_columns = _dst_columns(dst_adapter, dst_qualified, dst_kind, pairs)
    set_names = [t for s, t in pairs if t.casefold() != key_target.casefold()]
    ph = placeholder(dst_kind)
    where_sql = f"{quote_ident(dst_kind, key_target)} = {ph}"
    from app.services.sql_dialect import build_update_sql

    update_sql = build_update_sql(dst_kind, dst_qualified, set_names, where_sql) if set_names else None
    insert_sql = build_insert_sql(dst_kind, dst_qualified, [t for _, t in pairs])
    order = [key_source] + [c for c in src_columns if c != key_source]
    select_list = ", ".join(quote_ident(src_kind, name) for name in src_columns)
    order_sql = ", ".join(quote_ident(src_kind, name) for name in order)
    offset = 0
    while True:
        run.check_stop()
        limit_sql, limit_params = build_limit(src_kind, limit=run.batch_size, offset=offset)
        page = src_adapter.select(
            f"SELECT {select_list} FROM {src_qualified} ORDER BY {order_sql}{limit_sql}",
            list(limit_params),
        )
        rows = page.rows
        if not rows:
            break
        run.stats["processed"] += len(rows)
        if run.dry_run:
            offset += run.batch_size
            continue
        index_of = {s: i for i, s in enumerate(src_columns)}
        for row in rows:
            run.check_stop()
            converted: dict[str, Any] = {}
            for s, t in pairs:
                raw = row[index_of[s]] if s in index_of else None
                column = dst_columns.get(t.casefold())
                if column is not None:
                    try:
                        converted[t] = convert_value(raw, column, dst_kind)
                    except (ValueError, TypeError, OverflowError, ArithmeticError):
                        converted[t] = raw
                else:
                    converted[t] = raw
            key_value = converted.get(key_target)
            try:
                dst_adapter.begin()
                updated = False
                if update_sql is not None and key_value is not None:
                    probe = dst_adapter.select(
                        f"SELECT 1 FROM {dst_qualified} WHERE {where_sql}",
                        [key_value],
                    )
                    updated = bool(probe.rows)
                if updated:
                    params = [converted[name] for name in set_names] + [key_value]
                    dst_adapter.execute(update_sql, params)
                    run.stats["updated"] += 1
                else:
                    dst_adapter.execute(insert_sql, [converted[t] for _, t in pairs])
                    run.stats["inserted"] += 1
                dst_adapter.commit()
            except Exception as exc:
                with contextlib.suppress(Exception):
                    dst_adapter.rollback()
                run.stats["failed"] += 1
                run.detail(
                    level="error",
                    row_key=str(key_value),
                    action="upsert",
                    message=f"Ошибка записи строки: {exc}",
                )
                run.log(
                    f"Ключ {key_value!r}: ошибка записи (upsert): {exc}",
                    level="error",
                    phase="writing",
                )
                run.check_error_stop()
        run.log(
            f"Обработано {run.stats['processed']} строк: вставлено {run.stats['inserted']}, "
            f"обновлено {run.stats['updated']}, ошибок {run.stats['failed']}",
            phase="writing",
        )
        if len(rows) < run.batch_size:
            break
        offset += run.batch_size


def _dst_columns(
    dst_adapter: Any,
    dst_qualified: str,
    dst_kind: str,
    pairs: list[tuple[str, str]],
) -> dict[str, ColumnInfo]:
    """Колонки приемника по фактическим именам; отсутствие таблицы - пусто."""
    result: dict[str, ColumnInfo] = {}
    with contextlib.suppress(Exception):
        table_name = dst_qualified.split(".")[-1].strip('"[]` ')
        columns = dst_adapter.list_columns(table_name)
        for column in columns:
            result[column.name.casefold()] = column
    return result


# ---------- Уведомления (Rocket.Chat, Этап 12) ----------


def notify_cross_error(message: str, *, context: dict[str, Any] | None = None) -> None:
    """Ошибка перекрестной синхронизации -> Rocket.Chat (категория cross_sync)."""
    try:
        ALERT_CLIENT.notify_error("cross_sync", message, level="error", context=context)
    except Exception:  # noqa: BLE001
        logger.debug("Не удалось отправить cross_sync alert", exc_info=True)
