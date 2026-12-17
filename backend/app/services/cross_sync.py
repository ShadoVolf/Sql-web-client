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
from datetime import datetime
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import ColumnInfo
from app.db.service_db import open_service_db, service_db_session
from app.services.alerts import ALERT_CLIENT
from app.services.audit import log_error, log_operation
from app.services.connections import get_connection, get_connection_config
from app.services.cross_field_map import resolve_column_map
from app.services.events import publish_event
from app.services.sql_dialect import (
    build_insert_sql,
    build_limit,
    build_update_sql,
    placeholder,
    quote_ident,
)
from app.services.sync_control import SyncCancelledError, SyncRunRegistry, SyncStopOnError
from app.services.sync_convert import convert_value
from app.services.sync_database import build_create_table_sql
from app.services.sync_live_log import SyncLiveLogStore

logger = logging.getLogger(__name__)

# Режимы синхронизации (аналоги SyncType из Java DB_SYNC_SERVER);
# lot_rk - двустороннее слияние из LotsRKSyncRun.java (Admin/DB/Sync/MSSQL)
CROSS_SYNC_MODES: tuple[str, ...] = ("addrows", "full", "upsert", "lot_rk")
DEFAULT_BATCH_SIZE = 2000  # как в Java SyncLots: страницы по 2000 строк
INSERT_BLOCK = 50  # размер блока транзакции вставки (как insertByBlockPR)

# ---------- Режим lot_rk: LotsRKSyncRun.java ----------
# Перенос логики LotsRKSyncRun.run() + SyncLots.JoinData(): таблица mySQL
# LotRK и таблица MSSQL ИзвещенияЗаказыНомераИзделий сливаются по ключу
# ID <-> Код: новые строки переносятся в ОБЕ стороны, а расхождение полей
# Извещение <-> КодПартииИзвещенияRQ обновляется на стороне mySQL.

# Таблицы по умолчанию (как setTables() в Java: LotRK -> ИзвещенияЗаказыНомераИзделий)
LOT_RK_MYSQL_TABLE = "LotRK"
LOT_RK_MSSQL_TABLE = "ИзвещенияЗаказыНомераИзделий"
LOT_RK_KEY_MYSQL = "ID"  # ключ на стороне mySQL (Java: ArrayList_To_HashMap(Sql_data, "ID"))
LOT_RK_KEY_MSSQL = "Код"  # ключ на стороне MSSQL (Java: ArrayList_To_HashMap(RQ_Data, "Код"))

# Пары колонок (mySQL -> MSSQL), аналог LotsFields() из Java:
# LotCode->КодПартииЗаказаRQ, ID->Код, Use->Включить, Count->Количество,
# Извещение->КодПартииИзвещенияRQ
LOT_RK_COLUMNS: tuple[tuple[str, str], ...] = (
    ("ID", "Код"),
    ("LotCode", "КодПартииЗаказаRQ"),
    ("Numbers", "НомераИзделий"),
    ("Count", "Количество"),
    ("Извещение", "КодПартииИзвещенияRQ"),
    ("Use", "Включить"),
)
LOT_RK_COMPARE_MYSQL = "Извещение"  # поле сравнения на стороне mySQL
LOT_RK_COMPARE_MSSQL = "КодПартииИзвещенияRQ"  # поле сравнения на стороне MSSQL
LOT_RK_USE_MYSQL = "Use"  # признак «включено», переносится вместе с сравнением
LOT_RK_USE_MSSQL = "Включить"

# Таблица обогащения новых строк mySQL (как в Java JoinData): по LotCode ->
# Code из таблицы Извещение берутся Name -> Lot, Customer -> Customer,
# Spc -> Nomeklature; отсутствующие поля -> пустые значения
LOT_RK_LOOKUP_TABLE = "Извещение"
LOT_RK_LOOKUP_KEY = "Code"
LOT_RK_LOOKUP_FIELDS: dict[str, str] = {
    "Lot": "Name",
    "Customer": "Customer",
    "Nomeklature": "Spc",
}
# Значения по умолчанию новой строки mySQL (как в Java JoinData)
LOT_RK_DEFAULTS: dict[str, str] = {
    "Use": "0",
    "Notice": "",
    "Извещение": "0",
    "Protokol_ID": "0",
}

# Контрольная таблица статусов синхронизации (Java: synctablesrq, куда после
# прогона пишутся Duration/Sync_Status=100/LastSync/Work=false); если таблицы
# нет на mySQL-сервере - обновление пропускается без ошибки
LOT_RK_CONTROL_TABLE = "synctablesrq"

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
        limit_rows: int | None = None,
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
        # Лимит строк для копирования «части данных» (тестовые прогоны, Этап 20)
        self.limit_rows = max(0, int(limit_rows)) if limit_rows else None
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
            raise SyncCancelledError(
                f"Перекрестная синхронизация #{self.run_id} остановлена пользователем"
            )

    def check_error_stop(self) -> None:
        if self.stop_on_error and self.stats["failed"] > 0:
            raise SyncStopOnError(
                f"Перекрестная синхронизация #{self.run_id} остановлена по опции "
                f"«остановка при ошибке»: ошибок строк: {self.stats['failed']}"
            )

    def log(
        self,
        message: str,
        *,
        level: str = "info",
        phase: str | None = None,
        status: str | None = None,
    ) -> None:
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
                (
                    mode,
                    source_connection_id,
                    target_connection_id,
                    source_table,
                    target_table,
                    user,
                ),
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
                src_columns = src_adapter.list_columns(
                    source_table, database=source.get("database")
                )
                entry["primary_key"] = [c.name for c in src_columns if c.primary_key]
                entry["source_rows"] = _count_rows(
                    src_adapter,
                    _qualified(src_stored.kind, source_table, source.get("database")),
                )
                if not _table_exists(dst_adapter, table, target.get("database")):
                    entry["target_rows"] = 0
                    entry["sync_percent"] = 0
                    entry["recommended_mode"] = "full"
                    entry["issues"].append(
                        "таблицы нет в приемнике: будет создана полная перезаливка"
                    )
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


def _column_map(
    entries: list[ColumnInfo], explicit: dict[str, str] | None
) -> list[tuple[str, str]]:
    """Пары (колонка источника -> колонка приемника).

    Явная карта имеет приоритет; остальное сопоставляется по именам
    без учета регистра (как TableFields/getTableFields в Java).
    """
    mapping: list[tuple[str, str]] = []
    used_targets: set[str] = set()
    explicit_folded = {str(k).casefold(): str(v) for k, v in (explicit or {}).items() if k and v}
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
    target_table: str | None = None,
    lot_rk_options: dict[str, Any] | None = None,
    limit_rows: int | None = None,
    db_path: Any = None,
) -> dict[str, Any]:
    """Выполняет прогон перекрестной синхронизации одной таблицы.

    Реализует сценарии Java DB_SYNC_SERVER: проверка статуса таблицы,
    дозаливка новых строк (AddRows) или полная перезаливка (FULL); журнал
    процесса - в живой лог и WebSocket. Пробный прогон (dry_run) только
    фиксирует статус без записи в приемник.

    Для режима lot_rk (LotsRKSyncRun) имена таблиц на сторонах могут
    различаться: table - на стороне источника, target_table - на стороне
    приемника; настройки слияния передаются в lot_rk_options.

    limit_rows - копировать не больше N строк (часть данных, например для
    тестовой таблицы; Этап 20); None/0 - без ограничения.
    """
    if mode not in CROSS_SYNC_MODES:
        raise AppError(
            code="invalid_cross_sync_mode",
            message=f"Неизвестный режим перекрестной синхронизации: {mode!r}",
            http_status=400,
        )
    target_table = (target_table or table).strip() or table
    if mode == "lot_rk":
        # Этап 14: lot_rk - только для таблицы LotRK; остальным таблицам -
        # стандартные режимы (addrows/full/upsert)
        _ensure_lot_rk_table(table, target_table, lot_rk_options or {})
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
        finish_cross_run(
            run_id, status="dry_run", message="Пробный прогон", stats=dry_stats, db_path=db_path
        )
        return dry_stats

    stop_event = CROSS_RUN_REGISTRY.register(
        run_id=run_id,
        sync_task_id=0,
        task_name=f"{src_stored.name} ({table}) -> {dst_stored.name} ({target_table})",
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
        limit_rows=limit_rows,
    )
    started = monotonic()
    limit_note = f", лимит {run.limit_rows} строк" if run.limit_rows else ""
    run.log(
        f"Перекрестная синхронизация #{run_id} запущена: {src_stored.name} ({src_stored.kind})"
        f" -> {dst_stored.name} ({dst_stored.kind}), таблицы {table} -> {target_table},"
        f" режим {mode}{limit_note}",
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
            "target_table": target_table,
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
            if mode == "lot_rk":
                _run_lot_rk(
                    run,
                    src_adapter,
                    src_stored,
                    dst_adapter,
                    dst_stored,
                    source,
                    target,
                    table,
                    target_table,
                    lot_rk_options or {},
                    db_path,
                )
            else:
                _run_table(
                    run,
                    src_adapter,
                    src_stored,
                    dst_adapter,
                    dst_stored,
                    source,
                    target,
                    table,
                    db_path,
                )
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
            stats={
                "kind": "cross_sync",
                "status": run_status,
                "run_id": run_id,
                "duration_ms": duration_ms,
                **run.stats,
            },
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
            {
                "type": "cross_finished",
                "cross_run_id": run_id,
                "table": table,
                "status": run_status,
                "message": message,
            },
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
            stats={
                "kind": "cross_sync",
                "status": "error",
                "run_id": run_id,
                "duration_ms": duration_ms,
                **run.stats,
            },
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
            {
                "type": "cross_finished",
                "cross_run_id": run_id,
                "table": table,
                "status": "error",
                "message": str(exc),
            },
        )
        raise
    finally:
        CROSS_RUN_REGISTRY.unregister(run_id)


# ---------- Прогон по заданию планировщика (Этап 14) ----------


def parse_cross_table_entry(entry: Any) -> tuple[str, str]:
    """Разбирает элемент списка tables: строка либо пара {source, target}."""
    if isinstance(entry, dict):
        source_name = str(entry.get("source") or "").strip()
        target_name = str(entry.get("target") or "").strip() or source_name
        return source_name, target_name
    name = str(entry).strip()
    return name, name


def run_cross_sync_job(
    payload: dict[str, Any],
    pool_manager: Any,
    *,
    db_path: Any = None,
    user: str = "scheduler",
) -> dict[str, Any]:
    """Перекрестная синхронизация по заданию планировщика (Этап 14).

    payload совпадает с телом POST /api/cross-sync/run: source/target
    (connection_id, database), tables (строки либо пары {source, target}),
    mode (addrows | full | upsert | lot_rk), stop_on_error, batch_size,
    column_map, lot_rk_options, limit_rows (часть данных, Этап 20). Прогон
    каждой таблицы пишет отдельную запись cross_sync_runs и отдельный
    живой лог; таблица, которая уже синхронизируется, пропускается (как в
    ручном запуске из API). Возвращает сводку для job_runs задания.
    """
    source = payload.get("source") or {}
    target = payload.get("target") or {}
    if "connection_id" not in source or "connection_id" not in target:
        raise AppError(
            code="invalid_cross_sync_request",
            message="payload.source.connection_id и payload.target.connection_id обязательны",
            http_status=400,
        )
    mode = str(payload.get("mode") or "addrows")
    if mode not in CROSS_SYNC_MODES:
        raise AppError(
            code="invalid_cross_sync_mode",
            message=f"Неизвестный режим перекрестной синхронизации: {mode!r}",
            http_status=400,
        )
    stop_on_error = bool(payload.get("stop_on_error", False))
    try:
        batch_size = int(payload.get("batch_size") or DEFAULT_BATCH_SIZE)
    except (TypeError, ValueError):
        batch_size = DEFAULT_BATCH_SIZE
    batch_size = max(1, batch_size)
    column_map = payload.get("column_map") or None
    if not isinstance(column_map, dict):
        column_map = None
    limit_rows = _parse_limit_rows(payload)
    lot_rk_options = payload.get("lot_rk_options") or None
    if not isinstance(lot_rk_options, dict):
        lot_rk_options = None

    table_pairs = [parse_cross_table_entry(entry) for entry in (payload.get("tables") or [])]
    table_pairs = [(s, t) for s, t in table_pairs if s and t]
    if not table_pairs:
        raise AppError(
            code="invalid_cross_sync_request",
            message="Список tables пуст: укажите хотя бы одну таблицу",
            http_status=400,
        )

    src_stored = get_connection(int(source["connection_id"]), db_path=db_path)
    dst_stored = get_connection(int(target["connection_id"]), db_path=db_path)
    for kind in (src_stored.kind, dst_stored.kind):
        if kind not in CROSS_SYNC_KINDS:
            raise AppError(
                code="cross_sync_kind_unsupported",
                message=(
                    "Перекрестная синхронизация поддерживает типы "
                    f"{', '.join(CROSS_SYNC_KINDS)}; получен {kind}"
                ),
                http_status=400,
            )

    results: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for source_table, target_table in table_pairs:
        try:
            run_id = try_start_cross_run(
                mode=mode,
                source_connection_id=int(source["connection_id"]),
                target_connection_id=int(target["connection_id"]),
                source_table=source_table,
                target_table=target_table,
                user=user,
                db_path=db_path,
            )
        except AppError as exc:
            if exc.code == "cross_sync_already_running":
                skipped.append({"table": source_table, "reason": exc.message})
                continue
            results.append(
                {
                    "table": source_table,
                    "target_table": target_table,
                    "run_id": None,
                    "status": "error",
                    "message": exc.message,
                }
            )
            continue
        try:
            outcome = run_cross_sync(
                source,
                target,
                pool_manager,
                table=source_table,
                mode=mode,
                run_id=run_id,
                user=user,
                stop_on_error=stop_on_error,
                batch_size=batch_size,
                column_map=column_map,
                target_table=target_table,
                lot_rk_options=lot_rk_options,
                limit_rows=limit_rows,
                db_path=db_path,
            )
            results.append(
                {
                    "table": source_table,
                    "target_table": target_table,
                    "run_id": run_id,
                    "status": outcome.get("status", "error"),
                    "message": outcome.get("message", ""),
                    "inserted": outcome.get("inserted", 0),
                    "updated": outcome.get("updated", 0),
                    "failed": outcome.get("failed", 0),
                }
            )
        except Exception as exc:  # noqa: BLE001 - остальные таблицы продолжают
            logger.error(
                "Перекрестная синхронизация таблицы %s (run %s) упала: %s",
                source_table,
                run_id,
                exc,
                exc_info=True,
            )
            results.append(
                {
                    "table": source_table,
                    "target_table": target_table,
                    "run_id": run_id,
                    "status": "error",
                    "message": f"{type(exc).__name__}: {exc}",
                }
            )

    ok_count = sum(1 for item in results if item.get("status") == "ok")
    error_count = sum(1 for item in results if item.get("status") == "error")
    stopped_count = sum(1 for item in results if item.get("status") == "stopped")
    summary_status = (
        "ok" if error_count == 0 and ok_count > 0 else ("error" if error_count else "ok")
    )
    message = (
        f"Таблиц {len(results)}: ok {ok_count}, ошибок {error_count}, "
        f"остановлено {stopped_count}, пропущено {len(skipped)}"
    )
    return {
        "kind": "cross_sync_job",
        "status": summary_status,
        "mode": mode,
        "message": message,
        "tables_ok": ok_count,
        "tables_error": error_count,
        "tables_stopped": stopped_count,
        "skipped": len(skipped),
        "results": results,
        "skipped_details": skipped,
    }


def _ensure_lot_rk_table(
    table: str,
    target_table: str,
    options: dict[str, Any],
    *,
    src_kind: str | None = None,
    dst_kind: str | None = None,
) -> None:
    """Режим lot_rk допустим только для пары LotRK <-> ИзвещенияЗаказыНомераИзделий.

    Требование Этапа 14: перекрестная синхронизация lot_rk - только для
    таблицы lotrk; остальным таблицам MSSQL - стандартные режимы addrows/
    full/upsert. mySQL-имя берется из опций либо определяется по паре
    (одно из двух имен обязано быть LotRK без учета регистра).
    """
    mysql_table = str(options.get("mysql_table") or "").strip()
    if mysql_table:
        candidates = {mysql_table.casefold()}
    else:
        candidates = {table.casefold(), target_table.casefold()}
    if "lotrk" not in candidates:
        raise AppError(
            code="cross_sync_lot_rk_table_only",
            message=(
                "Режим lot_rk доступен только для пары LotRK (mySQL) <-> "
                "ИзвещенияЗаказыНомераИзделий (MSSQL); для остальных таблиц "
                "используются стандартные режимы addrows/full/upsert"
            ),
            http_status=400,
        )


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
    target_table = (
        _resolve_table_name(dst_adapter, table, target.get("database")) if target_exists else table
    )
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

    src_rows = _count_rows(src_adapter, src_qualified)
    # Колонки приемника перечитываются после возможного создания таблицы
    dst_columns: list[ColumnInfo] = (
        dst_adapter.list_columns(target_table, database=target.get("database"))
        if target_exists
        else []
    )

    # Сопоставление полей (Этап 14, логика SyncLots.java): явная карта ->
    # map-таблица с полями в одной из баз -> LotsFields для LotRK ->
    # позиционное слияние по колонкам -> по именам без учета регистра
    resolved_map, map_strategy, map_info = resolve_column_map(
        explicit=run.column_map,
        source_columns=[c.name for c in src_columns],
        target_columns=[c.name for c in dst_columns],
        source_table=source_table,
        target_table=target_table,
        source_kind=src_kind,
        target_kind=dst_kind,
        source_adapter=src_adapter,
        target_adapter=dst_adapter,
        source_database=source.get("database"),
        target_database=target.get("database"),
        db_path=db_path,
    )
    mapping = _column_map(src_columns, resolved_map)
    if not mapping:
        raise AppError(
            code="cross_sync_no_columns",
            message=f"Таблица {table} не содержит колонок",
            http_status=400,
        )
    strategy_note = (
        f", map-таблица {map_info['table']} ({map_info['side']})"
        if map_strategy == "map_table"
        else ""
    )
    mismatch_note = (
        f"; {map_info['reason']} - сопоставление по именам" if map_info.get("reason") else ""
    )
    run.log(
        f"Карта колонок ({len(mapping)}): стратегия {map_strategy}{strategy_note}; "
        f"ключей: {', '.join(c.name for c in src_columns if c.primary_key) or 'нет'}"
        f"{mismatch_note}",
        phase="prepare",
    )
    dst_folds = {c.name.casefold() for c in dst_columns}
    common_pairs = (
        [(s, t) for s, t in mapping if t.casefold() in dst_folds] if target_exists else mapping
    )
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
        run.log(
            "Таблицы нет в приемнике: режим addrows заменен на full",
            level="warning",
            phase="prepare",
        )
        effective_mode = "full"

    primary_keys = [c.name for c in src_columns if c.primary_key]
    key_source = primary_keys[0] if primary_keys else (mapping[0][0] if mapping else None)
    key_target = next((t for s, t in common_pairs if s == key_source), key_source)

    if effective_mode == "full":
        _run_full(
            run,
            src_adapter,
            src_kind,
            src_qualified,
            dst_adapter,
            dst_kind,
            dst_qualified,
            common_pairs,
        )
    elif effective_mode == "addrows":
        if not key_source or (target_exists and key_target.casefold() not in dst_folds):
            run.log(
                "Ключевой колонки нет в приемнике: режим addrows заменен на full",
                level="warning",
                phase="prepare",
            )
            _run_full(
                run,
                src_adapter,
                src_kind,
                src_qualified,
                dst_adapter,
                dst_kind,
                dst_qualified,
                common_pairs,
            )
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


# ---------- Режим lot_rk: перенос LotsRKSyncRun.java ----------


def _run_lot_rk(
    run: _CrossRun,
    src_adapter: Any,
    src_stored: Any,
    dst_adapter: Any,
    dst_stored: Any,
    source: dict[str, Any],
    target: dict[str, Any],
    table: str,
    target_table: str,
    options: dict[str, Any],
    db_path: Any,
) -> None:
    """Двустороннее слияние mySQL <-> MSSQL (LotsRKSyncRun.run + SyncLots.JoinData).

    Стороны определяются по типу подключений: mySQL - сторона LotRK, MSSQL -
    сторона ИзвещенияЗаказыНомераИзделий (как в Java: Source="mySql",
    Target="MSSql"). Если оба подключения одного типа (unit-тесты на sqlite),
    источник считается mySQL-стороной, приемник - MSSQL-стороной.

    Алгоритм JoinData из Java:
    1. читаются все строки обеих таблиц (getDataSQL/getDataRQ);
    2. строки mySQL с ключом ID, которого нет среди Код MSSQL, добавляются
       в MSSQL (Код, КодПартииЗаказаRQ, НомераИзделий, Количество);
    3. строки MSSQL с ключом Код, которого нет среди ID mySQL, добавляются
       в mySQL с обогащением из таблицы Извещение (по LotCode -> Code:
       Name->Lot, Customer->Customer, Spc->Nomeklature) и значениями по
       умолчанию (_Date=текущая, Use='0', Notice='', Извещение='0',
       Protokol_ID='0');
    4. строки, совпавшие по ключу, сравниваются по Извещение <->
       КодПартииИзвещенияRQ; расхождение обновляется в mySQL вместе с
       Use <- Включить;
    5. после записи в контрольной таблице synctablesrq проставляются
       Sync_Status=100, Duration, LastSync, Work=false (если она есть).
    """
    started = monotonic()
    run.log(f"Начата синхронизация таблицы {table} (LotsRKSyncRun)", phase="start")

    # Стороны по типам подключений (как в Java: mySql <-> MSSql)
    if src_stored.kind == "mysql" and dst_stored.kind == "mssql":
        sql_adapter, sql_stored, sql_spec = src_adapter, src_stored, source
        rq_adapter, rq_stored, rq_spec = dst_adapter, dst_stored, target
    elif src_stored.kind == "mssql" and dst_stored.kind == "mysql":
        sql_adapter, sql_stored, sql_spec = dst_adapter, dst_stored, target
        rq_adapter, rq_stored, rq_spec = src_adapter, src_stored, source
    else:
        # Универсальный запасной вариант (unit-тесты на sqlite): источник -
        # mySQL-сторона, приемник - MSSQL-сторона
        sql_adapter, sql_stored, sql_spec = src_adapter, src_stored, source
        rq_adapter, rq_stored, rq_spec = dst_adapter, dst_stored, target
    sql_kind, rq_kind = sql_stored.kind, rq_stored.kind

    # Имена таблиц по сторонам; опции mysql_table/mssql_table приоритетны
    # (аналог TableNames в Java: LotRK -> ИзвещенияЗаказыНомераИзделий)
    mysql_table = str(options.get("mysql_table") or "").strip()
    mssql_table = str(options.get("mssql_table") or "").strip()
    if src_stored.kind == "mssql":  # источник - сторона MSSQL
        mssql_table = mssql_table or table
        mysql_table = mysql_table or target_table
    else:
        mysql_table = mysql_table or table
        mssql_table = mssql_table or target_table

    key_mysql = str(options.get("key_mysql") or LOT_RK_KEY_MYSQL)
    key_mssql = str(options.get("key_mssql") or LOT_RK_KEY_MSSQL)
    compare_mysql = str(options.get("compare_mysql") or LOT_RK_COMPARE_MYSQL)
    compare_mssql = str(options.get("compare_mssql") or LOT_RK_COMPARE_MSSQL)
    use_mysql = str(options.get("use_mysql") or LOT_RK_USE_MYSQL)
    use_mssql = str(options.get("use_mssql") or LOT_RK_USE_MSSQL)
    lookup_enabled = bool(options.get("lookup", True))

    sql_qualified = _qualified(sql_kind, mysql_table, sql_spec.get("database"))
    rq_qualified = _qualified(rq_kind, mssql_table, rq_spec.get("database"))
    if not _table_exists(sql_adapter, mysql_table, sql_spec.get("database")):
        raise AppError(
            code="cross_sync_table_missing",
            message=f"Таблица {mysql_table} отсутствует на mySQL-стороне ({sql_stored.name})",
            http_status=404,
        )
    if not _table_exists(rq_adapter, mssql_table, rq_spec.get("database")):
        raise AppError(
            code="cross_sync_table_missing",
            message=f"Таблица {mssql_table} отсутствует на MSSQL-стороне ({rq_stored.name})",
            http_status=404,
        )

    # Фактические имена колонок обеих таблиц (без учета регистра)
    sql_columns = {
        c.name.casefold(): c.name
        for c in sql_adapter.list_columns(mysql_table, database=sql_spec.get("database"))
    }
    rq_columns = {
        c.name.casefold(): c.name
        for c in rq_adapter.list_columns(mssql_table, database=rq_spec.get("database"))
    }

    def _sql_actual(name: str) -> str | None:
        return sql_columns.get(str(name).casefold())

    def _rq_actual(name: str) -> str | None:
        return rq_columns.get(str(name).casefold())

    # Обязательные колонки: ключ и поле сравнения (как ID/Извещение и
    # Код/КодПартииИзвещенияRQ в Java)
    sql_key = _sql_actual(key_mysql)
    sql_compare = _sql_actual(compare_mysql)
    rq_key = _rq_actual(key_mssql)
    rq_compare = _rq_actual(compare_mssql)
    if sql_key is None or sql_compare is None:
        raise AppError(
            code="cross_sync_column_missing",
            message=(
                f"В таблице {mysql_table} нет колонок {key_mysql}/{compare_mysql} (режим lot_rk)"
            ),
            http_status=400,
        )
    if rq_key is None or rq_compare is None:
        raise AppError(
            code="cross_sync_column_missing",
            message=(
                f"В таблице {mssql_table} нет колонок {key_mssql}/{compare_mssql} (режим lot_rk)"
            ),
            http_status=400,
        )
    sql_use = _sql_actual(use_mysql)
    rq_use = _rq_actual(use_mssql)

    # Пары данных (LotCode/Numbers/Count <-> КодПартииЗаказаRQ/НомераИзделий/
    # Количество): ключ и поля сравнения обрабатываются отдельно
    special_sql = {key_mysql.casefold(), compare_mysql.casefold(), use_mysql.casefold()}
    payload_pairs = [
        (sql_actual, rq_actual)
        for sql_name, rq_name in LOT_RK_COLUMNS
        if sql_name.casefold() not in special_sql
        and (sql_actual := _sql_actual(sql_name)) is not None
        and (rq_actual := _rq_actual(rq_name)) is not None
    ]

    # Колонки чтения: ключ, сравнение, Use и все пары данных
    sql_cols = [sql_key, sql_compare] + [p[0] for p in payload_pairs]
    if sql_use and sql_use not in sql_cols:
        sql_cols.append(sql_use)
    rq_cols = [rq_key, rq_compare] + [p[1] for p in payload_pairs]
    if rq_use and rq_use not in rq_cols:
        rq_cols.append(rq_use)

    run.log(
        f"Проверка состояния синхронизации: mySQL {sql_stored.name}.{mysql_table} <-> "
        f"MSSQL {rq_stored.name}.{mssql_table}; колонок mySQL {len(sql_cols)}, "
        f"MSSQL {len(rq_cols)}; ключ {sql_key} <-> {rq_key}",
        phase="prepare",
    )

    # 1. Чтение обеих таблиц (getDataSQL/getDataRQ из Java)
    run.log("Получение данных таблиц и их объединение", phase="read")
    sql_rows = _lot_rk_read_all(
        sql_adapter, sql_kind, sql_qualified, sql_cols, sql_key, run.batch_size
    )
    rq_rows = _lot_rk_read_all(rq_adapter, rq_kind, rq_qualified, rq_cols, rq_key, run.batch_size)
    run.stats["processed"] += len(sql_rows) + len(rq_rows)
    run.log(f"Строк в mySQL {len(sql_rows)}, в MSSQL {len(rq_rows)}", phase="read")

    # Индексы по ключам (ArrayList_To_HashMap(Sql_data, "ID") /
    # ArrayList_To_HashMap(RQ_Data, "Код") в Java)
    rq_by_key: dict[str, dict[str, Any]] = {}
    for row in rq_rows:
        key = _lot_rk_text(row.get(rq_key))
        if key is not None:
            rq_by_key[key] = row
    sql_by_key: dict[str, dict[str, Any]] = {}
    for row in sql_rows:
        key = _lot_rk_text(row.get(sql_key))
        if key is not None:
            sql_by_key[key] = row

    # 2. Объединение (JoinData): расхождения mySQL и новые строки MSSQL
    update_sql_rows: list[dict[str, Any]] = []
    new_rq_rows: list[dict[str, Any]] = []
    for row in sql_rows:
        run.check_stop()
        key = _lot_rk_text(row.get(sql_key))
        if key is None:
            run.log(
                f"Пропущена строка mySQL с пустым ключом {sql_key}",
                level="warning",
                phase="merge",
            )
            continue
        rq_row = rq_by_key.get(key)
        if rq_row is None:
            # Кода нет в MSSQL - новая строка MSSQL (как в Java: Код=ID,
            # КодПартииЗаказаRQ=LotCode, НомераИзделий=Numbers, Количество=Count)
            new_rq_rows.append(
                {
                    rq_key: row.get(sql_key),
                    **{rq_c: row.get(sql_c) for sql_c, rq_c in payload_pairs},
                }
            )
            continue
        rq_value = rq_row.get(rq_compare)
        if rq_value is None or str(rq_value) == "":
            continue
        cur_value = row.get(sql_compare)
        if cur_value is not None and str(cur_value) == str(rq_value):
            continue
        # Расхождение: Извещение <- КодПартииИзвещенияRQ, Use <- Включить
        update_sql_rows.append(
            {
                "key": row.get(sql_key),
                sql_compare: str(rq_value),
                **({"use": str(rq_row.get(rq_use))} if rq_use is not None else {}),
            }
        )

    # Обогащение новых строк mySQL из таблицы Извещение: Java ищет по
    # КодПартииЗаказаRQ (LotCode) -> Code
    lookup_table = str(options.get("lookup_table") or LOT_RK_LOOKUP_TABLE).strip()
    lookup_key_name = str(options.get("lookup_key") or LOT_RK_LOOKUP_KEY)
    lookup_source_name = str(options.get("lookup_source_field") or "LotCode")
    lookup_fields = dict(options.get("lookup_fields") or LOT_RK_LOOKUP_FIELDS)
    sql_lookup_source = _sql_actual(lookup_source_name)
    rq_lookup_source = (
        next(
            (rq_c for sql_c, rq_c in payload_pairs if sql_c == sql_lookup_source),
            None,
        )
        if sql_lookup_source is not None
        else None
    )
    lookup_cache: dict[str, dict[str, Any]] = {}
    if lookup_enabled and lookup_table:
        lookup_exists = _table_exists(sql_adapter, lookup_table, sql_spec.get("database"))
        lookup_columns: dict[str, str] = {}
        if lookup_exists:
            lookup_columns = {
                c.name.casefold(): c.name
                for c in sql_adapter.list_columns(lookup_table, database=sql_spec.get("database"))
            }
        lookup_key_actual = lookup_columns.get(lookup_key_name.casefold())
        if not lookup_exists or lookup_key_actual is None:
            run.log(
                f"Таблица обогащения {lookup_table} недоступна или без колонки "
                f"{lookup_key_name}: новые строки mySQL создаются без Lot/Customer/Nomeklature",
                level="warning",
                phase="prepare",
            )
        elif rq_lookup_source is None:
            run.log(
                f"В таблице {mssql_table} нет колонки {lookup_source_name}: "
                "обогащение новых строк mySQL пропущено",
                level="warning",
                phase="prepare",
            )
        else:
            lookup_value_actuals = {
                field: actual
                for field, value in lookup_fields.items()
                if (actual := lookup_columns.get(value.casefold())) is not None
            }
            lookup_cols = [lookup_key_actual] + list(lookup_value_actuals.values())
            lot_codes = sorted(
                {
                    code
                    for row in rq_rows
                    if _lot_rk_text(row.get(rq_key)) not in sql_by_key
                    and (code := _lot_rk_text(row.get(rq_lookup_source))) is not None
                }
            )
            ph = placeholder(sql_kind)
            lookup_qualified = _qualified(sql_kind, lookup_table, sql_spec.get("database"))
            select_list = ", ".join(quote_ident(sql_kind, name) for name in lookup_cols)
            for start in range(0, len(lot_codes), run.batch_size):
                run.check_stop()
                chunk = lot_codes[start : start + run.batch_size]
                in_sql = ", ".join(ph for _ in chunk)
                page = sql_adapter.select(
                    f"SELECT {select_list} FROM {lookup_qualified} "
                    f"WHERE {quote_ident(sql_kind, lookup_key_actual)} IN ({in_sql})",
                    list(chunk),
                )
                for values in page.rows:
                    record = dict(zip(lookup_cols, values, strict=False))
                    cache_key = _lot_rk_text(record.get(lookup_key_actual))
                    if cache_key is not None:
                        lookup_cache[cache_key] = record

    # Новые строки mySQL (как в Java JoinData): данные MSSQL + обогащение +
    # значения по умолчанию
    new_sql_rows: list[dict[str, Any]] = []
    defaults = {
        actual: value
        for name, value in LOT_RK_DEFAULTS.items()
        if (actual := _sql_actual(name)) is not None
    }
    for rq_row in rq_rows:
        run.check_stop()
        key = _lot_rk_text(rq_row.get(rq_key))
        if key is None or key in sql_by_key:
            continue
        record: dict[str, Any] = {sql_key: rq_row.get(rq_key)}
        record.update({sql_c: rq_row.get(rq_c) for sql_c, rq_c in payload_pairs})
        lot_code = (
            _lot_rk_text(rq_row.get(rq_lookup_source)) if rq_lookup_source is not None else None
        )
        lookup_row = lookup_cache.get(lot_code) if lot_code is not None else None
        # Обогащение из таблицы Извещение: Lot=Name, Customer=Customer,
        # Nomeklature=Spc; значения нет -> пустая строка (как в Java)
        for mysql_field, lookup_field in lookup_fields.items():
            actual = _sql_actual(mysql_field)
            if actual is None or actual in record:
                continue
            value = lookup_row.get(lookup_field) if lookup_row is not None else None
            record[actual] = value if value is not None else ""
        if sql_compare not in record:
            record[sql_compare] = "0"  # как в Java: Извещение="0" у новой строки
        for name, value in defaults.items():
            if name not in record:
                record[name] = value
        if sql_use is not None and sql_use not in record:
            record[sql_use] = "0"
        new_sql_rows.append(record)
        run.log(f"Добавлена запись {key}", phase="merge")

    run.log(
        f"Объединение таблиц: новых строк для mySQL {len(new_sql_rows)}, "
        f"обновлено строк mySQL {len(update_sql_rows)}, "
        f"новых строк для MSSQL {len(new_rq_rows)}",
        phase="merge",
    )

    # 3. Запись новых строк в mySQL (writeSql из Java)
    if new_sql_rows:
        run.log(f"Добавление строк в таблицу mySQL строк {len(new_sql_rows)}", phase="writing")
        pairs = [(name, name) for name in sorted({n for row in new_sql_rows for n in row})]
        src_columns = [s for s, _ in pairs]
        dst_columns = _dst_columns(sql_adapter, sql_qualified, sql_kind, pairs)
        rows_values = [[row.get(name) for name in src_columns] for row in new_sql_rows]
        if not run.dry_run:
            _insert_page(
                run,
                sql_adapter,
                sql_kind,
                sql_qualified,
                pairs,
                rows_values,
                src_columns,
                dst_columns,
            )

    # 4. Обновление расхождений в mySQL (UpdateSql из Java: WHERE ID=...)
    if update_sql_rows:
        run.log(f"Обновление таблицы mySQL строк {len(update_sql_rows)}", phase="writing")
        set_names = [sql_compare] + ([sql_use] if sql_use else [])
        update_sql = build_update_sql(
            sql_kind,
            sql_qualified,
            set_names,
            f"{quote_ident(sql_kind, sql_key)} = {placeholder(sql_kind)}",
        )
        for item in update_sql_rows:
            run.check_stop()
            params = [item.get(sql_compare)]
            if sql_use is not None:
                params.append(item.get("use"))
            params.append(item.get("key"))
            try:
                if not run.dry_run:
                    sql_adapter.begin()
                    sql_adapter.execute(update_sql, params)
                    sql_adapter.commit()
                run.stats["updated"] += 1
            except Exception as exc:
                with contextlib.suppress(Exception):
                    sql_adapter.rollback()
                run.stats["failed"] += 1
                run.detail(
                    level="error",
                    row_key=_lot_rk_text(item.get("key")),
                    action="update",
                    message=f"Ошибка обновления строки: {exc}",
                )
                run.log(
                    f"Строка {_lot_rk_text(item.get('key'))}: ошибка обновления: {exc}",
                    level="error",
                    phase="writing",
                )
                run.check_error_stop()

    # 5. Запись новых строк в MSSQL (writeMSSQL из Java)
    if new_rq_rows:
        run.log(f"Добавление строк в таблицу MSSQL строк {len(new_rq_rows)}", phase="writing")
        rq_pairs = [(name, name) for name in sorted({n for row in new_rq_rows for n in row})]
        rq_src_columns = [s for s, _ in rq_pairs]
        rq_dst_columns = _dst_columns(rq_adapter, rq_qualified, rq_kind, rq_pairs)
        rq_values = [[row.get(name) for name in rq_src_columns] for row in new_rq_rows]
        if not run.dry_run:
            _insert_page(
                run,
                rq_adapter,
                rq_kind,
                rq_qualified,
                rq_pairs,
                rq_values,
                rq_src_columns,
                rq_dst_columns,
            )

    run.log("Освобождение таблицы", phase="finish")

    # 6. Контрольная таблица synctablesrq (как в LotsRKSyncRun.run: Duration,
    #    Sync_Status=100, LastSync, Work=false); таблицы нет - пропуск
    control_table = str(options.get("control_table") or LOT_RK_CONTROL_TABLE).strip()
    duration_ms = int((monotonic() - started) * 1000)
    if control_table and _table_exists(sql_adapter, control_table, sql_spec.get("database")):
        try:
            control_columns = {
                c.name.casefold()
                for c in sql_adapter.list_columns(control_table, database=sql_spec.get("database"))
            }
            set_names: list[str] = []
            params: list[Any] = []
            if "sync_status" in control_columns:
                set_names.append("Sync_Status")
                params.append("100")
            if "duration" in control_columns:
                set_names.append("Duration")
                params.append(str(duration_ms))
            if "lastsync" in control_columns:
                set_names.append("LastSync")
                params.append(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            if "work" in control_columns:
                set_names.append("Work")
                params.append("false")
            if set_names and "name" in control_columns:
                control_qualified = _qualified(sql_kind, control_table, sql_spec.get("database"))
                update_sql = build_update_sql(
                    sql_kind,
                    control_qualified,
                    set_names,
                    f"{quote_ident(sql_kind, 'Name')} = {placeholder(sql_kind)}",
                )
                if not run.dry_run:
                    sql_adapter.begin()
                    sql_adapter.execute(update_sql, params + [mysql_table])
                    sql_adapter.commit()
                run.log(
                    f"Контрольная таблица {control_table}: Sync_Status=100, Work=false (строка {mysql_table})",
                    phase="finish",
                )
        except Exception as exc:
            with contextlib.suppress(Exception):
                sql_adapter.rollback()
            run.log(
                f"Не удалось обновить контрольную таблицу {control_table}: {exc}",
                level="warning",
                phase="finish",
            )
    elif control_table:
        run.log(
            f"Контрольная таблица {control_table} не найдена на mySQL-сервере - статус не обновлялся",
            level="debug",
            phase="finish",
        )

    run.log(
        f"Завершена синхронизация {mysql_table}. Время выполнения {duration_ms} мс",
        phase="finish",
    )
    run.stats["lot_rk"] = {
        "mysql_table": mysql_table,
        "mssql_table": mssql_table,
        "mysql_new": len(new_sql_rows),
        "mysql_updated": len(update_sql_rows),
        "mssql_new": len(new_rq_rows),
    }


def _lot_rk_text(value: Any) -> str | None:
    """Ключ в виде строки (Java: toString()); None/пустое значение -> None."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _lot_rk_read_all(
    adapter: Any,
    kind: str,
    qualified: str,
    columns: list[str],
    order_column: str,
    batch_size: int,
) -> list[dict[str, Any]]:
    """Читает все строки таблицы постранично (getDataSQL/getDataRQ из Java).

    Возвращает список словарей по запрошенным именам колонок; порядок
    значений совпадает с порядком SELECT, как в остальном движке.
    """
    rows: list[dict[str, Any]] = []
    select_list = ", ".join(quote_ident(kind, name) for name in columns)
    order_sql = quote_ident(kind, order_column)
    offset = 0
    while True:
        limit_sql, limit_params = build_limit(kind, limit=batch_size, offset=offset)
        page = adapter.select(
            f"SELECT {select_list} FROM {qualified} ORDER BY {order_sql}{limit_sql}",
            list(limit_params),
        )
        for values in page.rows:
            rows.append(dict(zip(columns, values, strict=False)))
        if len(page.rows) < batch_size:
            break
        offset += batch_size
    return rows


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


def _parse_limit_rows(payload: dict[str, Any]) -> int | None:
    """Читает limit_rows из payload запуска: None/0 - без ограничения."""
    raw = payload.get("limit_rows")
    if raw in (None, "", 0, "0"):
        return None
    if isinstance(raw, bool) or not isinstance(raw, int | str):
        # дробные и нечисловые значения не молча обрезаются, а отклоняются
        raise AppError(
            code="invalid_cross_sync_limit",
            message=f"limit_rows должен быть целым числом больше нуля: {raw!r}",
            http_status=400,
        )
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise AppError(
            code="invalid_cross_sync_limit",
            message=f"limit_rows должен быть целым числом больше нуля: {raw!r}",
            http_status=400,
        ) from None
    if value <= 0:
        raise AppError(
            code="invalid_cross_sync_limit",
            message=f"limit_rows должен быть целым числом больше нуля: {raw!r}",
            http_status=400,
        )
    return value


def _apply_row_limit(run: _CrossRun, rows: list) -> list:
    """Обрезает страницу строк до остатка лимита limit_rows (Этап 20).

    Копирование «части данных» для тестов: прогон переносит только первые
    limit_rows строк источника и останавливается.
    """
    if run.limit_rows:
        remaining = run.limit_rows - run.stats["processed"]
        if remaining <= 0:
            return []
        if len(rows) > remaining:
            return rows[:remaining]
    return rows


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
        rows = _apply_row_limit(run, rows)
        if not rows:
            break
        run.stats["processed"] += len(rows)
        if not run.dry_run:
            _insert_page(
                run, dst_adapter, dst_kind, dst_qualified, pairs, rows, src_columns, dst_columns
            )
        run.log(
            f"Прочитано {run.stats['processed']} строк источника, вставлено {run.stats['inserted']}",
            phase="writing",
        )
        if run.limit_rows and run.stats["processed"] >= run.limit_rows:
            run.log(f"Достигнут лимит строк: {run.limit_rows}", phase="writing")
            break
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
        where_sql = (
            f" WHERE {quote_ident(src_kind, key_source)} > {ph}" if max_key is not None else ""
        )
        params: list[Any] = ([max_key] if max_key is not None else []) + list(limit_params)
        page = src_adapter.select(
            f"SELECT {select_list} FROM {src_qualified}{where_sql} ORDER BY {order_sql}{limit_sql}",
            params,
        )
        rows = page.rows
        if not rows:
            break
        rows = _apply_row_limit(run, rows)
        if not rows:
            break
        run.stats["processed"] += len(rows)
        if not run.dry_run:
            _insert_page(
                run, dst_adapter, dst_kind, dst_qualified, pairs, rows, src_columns, dst_columns
            )
        run.log(
            f"Прочитано {run.stats['processed']} новых строк, вставлено {run.stats['inserted']}",
            phase="writing",
        )
        if run.limit_rows and run.stats["processed"] >= run.limit_rows:
            run.log(f"Достигнут лимит строк: {run.limit_rows}", phase="writing")
            break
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

    update_sql = (
        build_update_sql(dst_kind, dst_qualified, set_names, where_sql) if set_names else None
    )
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
        rows = _apply_row_limit(run, rows)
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
