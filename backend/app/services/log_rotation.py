"""Ротация и архивация журналов служебной БД по месяцам, лимит размера (P7.6).

Записи журналов старше logs_retention_months месяцев переносятся из основных
таблиц в архивные таблицы <table>_YYYYMM (по месяцу записи). Архивы старше
logs_archive_retention_months месяцев удаляются целиком. Если файл служебной
БД превышает logs_max_db_size_mb, сначала удаляются самые старые архивы,
затем - самые старые месяцы самих журналов.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.db.service_db import open_service_db, service_db_session

logger = logging.getLogger(__name__)

# Журналы, подлежащие ротации. sync_details не входит: удаляется вместе с
# прогонами синхронизаций каскадом и ротируется отдельно от служебных журналов.
LOG_TABLES: tuple[str, ...] = (
    "operation_log",
    "error_log",
    "query_history",
    "ws_events",
    "access_metrics",
    "server_status",
)

# Колонка времени для каждой таблицы: у server_status она называется checked_at
TABLE_TS_COLUMNS: dict[str, str] = {table: "ts" for table in LOG_TABLES}
TABLE_TS_COLUMNS["server_status"] = "checked_at"

_ARCHIVE_NAME_RE = re.compile(r"^(" + "|".join(LOG_TABLES) + r")_(\d{6})$")


def _cutoff_ts(retention_months: int) -> str:
    """Начало месяца, наступающего после периода хранения: 'YYYY-MM-DD 00:00:00'."""
    now = datetime.now()
    month_index = now.year * 12 + now.month - retention_months
    year, month = divmod(month_index, 12)
    return f"{year:04d}-{month + 1:02d}-01 00:00:00"


def _archive_cutoff_month(archive_retention_months: int) -> str:
    """Самый старый сохраняемый месяц архива в формате 'YYYYMM'."""
    now = datetime.now()
    month_index = now.year * 12 + now.month - archive_retention_months
    year, month = divmod(month_index, 12)
    return f"{year:04d}{month + 1:02d}"


def _archive_table_name(table: str, month: str) -> str:
    """Имя архивной таблицы: operation_log + 2025-11 -> operation_log_202511.

    Месяц проверяется формату YYYY-MM (P8.4): имя таблицы строится из него
    интерполяцией, поэтому произвольные значения исключаются до подстановки.
    """
    if not re.match(r"^\d{4}-\d{2}$", month):
        raise ValueError(f"Недопустимый месяц архивной таблицы: {month!r}")
    return f"{table}_{month.replace('-', '')}"


def _create_archive_table(conn: Any, table: str, archive: str) -> None:
    """Создает архивную таблицу с той же структурой, что у исходной."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    if row is None or row["sql"] is None:
        return  # таблицы еще нет - архивировать нечего
    ddl = row["sql"].replace(f"CREATE TABLE {table}", f"CREATE TABLE IF NOT EXISTS {archive}", 1)
    conn.execute(ddl)
    ts_col = TABLE_TS_COLUMNS.get(table, "ts")
    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{archive}_ts ON {archive} ({ts_col})")


def _drop_old_archives(conn: Any, archive_retention_months: int) -> list[str]:
    """Удаляет архивные таблицы старше срока хранения; возвращает имена."""
    cutoff = _archive_cutoff_month(archive_retention_months)
    dropped: list[str] = []
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    for row in rows:
        name = str(row["name"])
        match = _ARCHIVE_NAME_RE.match(name)
        if match is None:
            continue
        if int(match.group(2)) < int(cutoff):
            conn.execute(f'DROP TABLE "{name}"')
            dropped.append(name)
    return dropped


def rotate_logs(
    *,
    db_path: Path | None = None,
    retention_months: int | None = None,
    archive_retention_months: int | None = None,
    max_db_size_mb: int | None = None,
) -> dict[str, Any]:
    """Архивирует старые записи журналов по месяцам и удаляет старые архивы.

    Возвращает сводку: сколько записей перенесено (по таблицам и месяцам),
    какие архивы удалены, размер служебной БД после enforcing лимита.
    """
    settings = get_settings()
    keep_months = (
        retention_months if retention_months is not None else settings.logs_retention_months
    )
    archive_months = (
        archive_retention_months
        if archive_retention_months is not None
        else settings.logs_archive_retention_months
    )
    size_limit_mb = max_db_size_mb if max_db_size_mb is not None else settings.logs_max_db_size_mb
    keep_months = max(1, keep_months)
    archive_months = max(1, archive_months)
    cutoff = _cutoff_ts(keep_months)

    archived: dict[str, dict[str, int]] = {}
    with service_db_session(db_path) as conn:
        for table in LOG_TABLES:
            ts_col = TABLE_TS_COLUMNS[table]
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone()
            if exists is None:
                continue
            months = conn.execute(
                f"SELECT DISTINCT substr({ts_col}, 1, 7) AS m FROM {table} "
                f"WHERE {ts_col} < ? ORDER BY m",
                (cutoff,),
            ).fetchall()
            for month_row in months:
                month = str(month_row["m"])
                archive = _archive_table_name(table, month)
                month_start = f"{month}-01 00:00:00"
                month_end = _next_month_prefix(month)
                moved = conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM {table} " f"WHERE {ts_col} >= ? AND {ts_col} < ?",
                    (month_start, month_end),
                ).fetchone()
                assert moved is not None
                count = int(moved["cnt"])
                if count == 0:
                    continue
                _create_archive_table(conn, table, archive)
                conn.execute(
                    f"INSERT INTO {archive} SELECT * FROM {table} "
                    f"WHERE {ts_col} >= ? AND {ts_col} < ?",
                    (month_start, month_end),
                )
                conn.execute(
                    f"DELETE FROM {table} WHERE {ts_col} >= ? AND {ts_col} < ?",
                    (month_start, month_end),
                )
                archived.setdefault(table, {})[month] = count
        dropped = _drop_old_archives(conn, archive_months)

    size_stats = enforce_db_size_limit(db_path=db_path, max_db_size_mb=size_limit_mb)
    if archived or dropped:
        logger.info(
            "Ротация журналов: архивировано %s, удалено архивов %s",
            {k: sum(v.values()) for k, v in archived.items()},
            len(dropped),
        )
    return {
        "archived": archived,
        "archived_total": sum(sum(m.values()) for m in archived.values()),
        "dropped_archives": dropped,
        "db_size_mb": size_stats["db_size_mb"],
        "over_limit": size_stats["over_limit"],
    }


def _next_month_prefix(month: str) -> str:
    """Эксклюзивная верхняя граница месяца: '2025-11' -> '2025-12-01 00:00:00'."""
    year, mon = int(month[:4]), int(month[5:7])
    total = year * 12 + mon  # следующий месяц
    year, mon = divmod(total, 12)
    return f"{year:04d}-{mon + 1:02d}-01 00:00:00"


def _used_bytes(conn: Any) -> int:
    """Занятый данными объем служебной БД в байтах.

    page_count не уменьшается после DELETE/DROP внутри транзакции (страницы
    переходят во freelist), поэтому из общего счетчика страниц вычитаются
    свободные: так прогресс удалений виден сразу, до VACUUM.
    """
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return (int(page_count) - int(freelist)) * int(page_size)


def _delete_oldest_month(conn: Any) -> int:
    """Удаляет самый старый месяц записей из всех журналов; возвращает число строк."""
    deleted = 0
    for table in LOG_TABLES + ("sync_details",):
        ts_col = TABLE_TS_COLUMNS.get(table, "ts")
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
        if exists is None:
            continue
        row = conn.execute(f"SELECT MIN(substr({ts_col}, 1, 7)) AS m FROM {table}").fetchone()
        if row is None or row["m"] is None:
            continue
        month = str(row["m"])
        cur = conn.execute(
            f"DELETE FROM {table} WHERE {ts_col} >= ? AND {ts_col} < ?",
            (f"{month}-01 00:00:00", _next_month_prefix(month)),
        )
        deleted += max(0, cur.rowcount)
    return deleted


def enforce_db_size_limit(
    *,
    db_path: Path | None = None,
    max_db_size_mb: int | None = None,
) -> dict[str, Any]:
    """Держит размер служебной БД в пределах лимита (P7.6).

    Порядок освобождения: сначала удаляются самые старые архивные таблицы,
    затем - самые старые месяцы самих журналов. После удалений выполняется
    VACUUM, чтобы файл действительно уменьшился.
    """
    settings = get_settings()
    limit_mb = max_db_size_mb if max_db_size_mb is not None else settings.logs_max_db_size_mb
    limit_bytes = max(0, limit_mb) * 1024 * 1024

    dropped_archives: list[str] = []
    deleted_rows = 0
    with service_db_session(db_path) as conn:
        size_before = _used_bytes(conn)
        if limit_bytes <= 0 or size_before <= limit_bytes:
            return {
                "db_size_mb": round(size_before / 1024 / 1024, 2),
                "over_limit": False,
                "dropped_archives": [],
                "deleted_rows": 0,
                "vacuumed": False,
            }
        # 1) старые архивы целиком (месяц по возрастанию)
        while _used_bytes(conn) > limit_bytes:
            months: list[tuple[str, str]] = []
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall():
                match = _ARCHIVE_NAME_RE.match(str(row["name"]))
                if match is not None:
                    months.append((match.group(2), str(row["name"])))
            if not months:
                break
            _, oldest = min(months)
            conn.execute(f'DROP TABLE "{oldest}"')
            dropped_archives.append(oldest)
        # 2) старые месяцы самих журналов; защита от вечного цикла - 600 итераций
        iterations = 0
        while _used_bytes(conn) > limit_bytes and iterations < 600:
            deleted = _delete_oldest_month(conn)
            if deleted == 0:
                break
            deleted_rows += deleted
            iterations += 1
        needs_vacuum = bool(dropped_archives) or deleted_rows > 0
        size_after_commit = _used_bytes(conn)
    if not needs_vacuum:
        return {
            "db_size_mb": round(size_after_commit / 1024 / 1024, 2),
            "over_limit": True,
            "dropped_archives": dropped_archives,
            "deleted_rows": deleted_rows,
            "vacuumed": False,
        }
    # VACUUM не работает внутри транзакции - отдельное соединение в autocommit
    with open_service_db(db_path) as conn:
        conn.execute("VACUUM")
        size_after = _used_bytes(conn)
    logger.info(
        "Ограничение размера служебной БД: удалено архивов=%s, строк=%s, размер=%s МБ",
        len(dropped_archives),
        deleted_rows,
        round(size_after / 1024 / 1024, 2),
    )
    return {
        "db_size_mb": round(size_after / 1024 / 1024, 2),
        "over_limit": size_after > limit_bytes,
        "dropped_archives": dropped_archives,
        "deleted_rows": deleted_rows,
        "vacuumed": True,
    }


class LogRotationService:
    """Фоновая периодическая ротация журналов служебной БД (P7.6)."""

    def __init__(
        self,
        *,
        interval_seconds: int = 3600,
        db_path: Path | None = None,
    ) -> None:
        self.interval_seconds = max(10, interval_seconds)
        self.db_path = db_path
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def run_once(self) -> dict[str, Any]:
        return await asyncio.to_thread(rotate_logs, db_path=self.db_path)

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                result = await self.run_once()
                if result["archived_total"] or result["dropped_archives"]:
                    logger.info(
                        "Плановая ротация журналов: архивировано=%s, архивов удалено=%s",
                        result["archived_total"],
                        len(result["dropped_archives"]),
                    )
            except Exception:
                logger.exception("Ошибка плановой ротации журналов")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.interval_seconds,
                )
            except TimeoutError:
                continue

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop_event.set()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None
