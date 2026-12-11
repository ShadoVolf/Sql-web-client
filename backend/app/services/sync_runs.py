"""Журнал прогонов синхронизации: sync_runs и sync_details (P6.10).

Защита от параллельного прогона одной задачи устроена как в job_runner:
регистрация прогона выполняется атомарной транзакцией BEGIN IMMEDIATE,
поэтому работает и между воркерами gunicorn.
"""

from __future__ import annotations

import contextlib
import json
import logging
from datetime import datetime
from typing import Any

from app.core.errors import AppError
from app.db.service_db import open_service_db, service_db_session

logger = logging.getLogger(__name__)

VALID_SYNC_RUN_STATUSES = ("running", "ok", "error", "dry_run", "stopped")


def try_start_sync_run(
    sync_task_id: int,
    *,
    mode: str,
    dry_run: bool = False,
    db_path: Any = None,
) -> int | None:
    """Атомарно регистрирует прогон задачи синхронизации.

    Возвращает идентификатор sync_runs или None, если задача уже выполняется.
    """
    conn = open_service_db(db_path)
    try:
        conn.isolation_level = None  # явное управление транзакцией
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT id FROM sync_runs WHERE sync_task_id = ? AND status = 'running'",
                (sync_task_id,),
            ).fetchone()
            if row is not None:
                conn.execute("ROLLBACK")
                return None
            cur = conn.execute(
                "INSERT INTO sync_runs (sync_task_id, mode) VALUES (?, ?)",
                (sync_task_id, mode),
            )
            run_id = int(cur.lastrowid)
            conn.execute("COMMIT")
            return run_id
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def finish_sync_run(
    run_id: int,
    *,
    status: str,
    message: str | None = None,
    stats: dict[str, Any] | None = None,
    db_path: Any = None,
) -> None:
    """Завершает запись sync_runs: конец, статус, сообщение, статистика."""
    if status not in VALID_SYNC_RUN_STATUSES:
        status = "error"
    stats_text = json.dumps(stats, ensure_ascii=False) if stats else None
    with service_db_session(db_path) as conn:
        conn.execute(
            "UPDATE sync_runs SET finished_at = datetime('now'), status = ?, "
            "message = ?, stats = ? WHERE id = ?",
            (status, message, stats_text, run_id),
        )


def fail_stale_sync_runs(db_path: Any = None) -> int:
    """Помечает зависшие прогоны running как ошибки (перезапуск сервера)."""
    with service_db_session(db_path) as conn:
        cur = conn.execute(
            "UPDATE sync_runs SET finished_at = datetime('now'), status = 'error', "
            "message = 'Прервано: сервер перезапущен во время прогона' "
            "WHERE status = 'running'"
        )
        return int(cur.rowcount)


def fail_sync_run_if_running(
    run_id: int,
    *,
    message: str,
    db_path: Any = None,
) -> bool:
    """Помечает прогон ошибкой, если он еще числится running.

    Страховка фонового запуска: если поток прогона умер, не завершив запись
    (например, исключение до finish_sync_run), прогон не должен навсегда
    остаться running и блокировать задачу (409 «уже выполняется»).
    Возвращает True, если прогон был помечен.
    """
    with service_db_session(db_path) as conn:
        cur = conn.execute(
            "UPDATE sync_runs SET finished_at = datetime('now'), status = 'error', "
            "message = ? WHERE id = ? AND status = 'running'",
            (message, run_id),
        )
        return int(cur.rowcount) > 0


def sync_run_is_dry(run: dict[str, Any]) -> bool:
    """Прогон пробный, если он завершен со статусом dry_run."""
    return run.get("status") == "dry_run"


def add_sync_details(
    run_id: int,
    entries: list[dict[str, Any]],
    *,
    db_path: Any = None,
) -> int:
    """Пакетно записывает строки детального журнала sync_details (P6.10).

    Каждая запись: level (info | warning | error), row_key, action, message.
    """
    if not entries:
        return 0
    rows = [
        (
            run_id,
            str(entry.get("level") or "info"),
            str(entry["row_key"]) if entry.get("row_key") is not None else None,
            str(entry.get("action") or "") or None,
            str(entry.get("message") or "") or None,
        )
        for entry in entries
    ]
    try:
        with service_db_session(db_path) as conn:
            conn.executemany(
                "INSERT INTO sync_details (sync_run_id, level, row_key, action, message) "
                "VALUES (?, ?, ?, ?, ?)",
                rows,
            )
    except Exception:
        logger.warning(
            "Не удалось записать %s строк в sync_details (run_id=%s)",
            len(rows),
            run_id,
            exc_info=True,
        )
    return len(rows)


def _parse_stats(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _parse_sqlite_ts(text: Any) -> datetime | None:
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S+00:00", "%Y-%m-%dT%H:%M:%S"):
        with contextlib.suppress(ValueError):
            return datetime.strptime(str(text), fmt)
    return None


def _run_row_to_dict(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["stats"] = _parse_stats(item.get("stats"))
    started = _parse_sqlite_ts(item.get("started_at"))
    finished = _parse_sqlite_ts(item.get("finished_at"))
    item["duration_ms"] = (
        int((finished - started).total_seconds() * 1000)
        if started is not None and finished is not None
        else None
    )
    item["dry_run"] = sync_run_is_dry(item)
    return item


_RUN_SELECT = (
    "SELECT r.id, r.sync_task_id, t.name AS task_name, r.started_at, r.finished_at, "
    "r.mode, r.status, r.message, r.stats "
    "FROM sync_runs r INNER JOIN sync_tasks t ON t.id = r.sync_task_id"
)


def list_sync_runs(
    *,
    sync_task_id: int | None = None,
    limit: int = 50,
    db_path: Any = None,
) -> list[dict[str, Any]]:
    """Последние прогоны синхронизаций (новые первыми), с именем задачи."""
    safe_limit = max(1, min(limit, 500))
    with service_db_session(db_path) as conn:
        if sync_task_id is not None:
            rows = conn.execute(
                f"{_RUN_SELECT} WHERE r.sync_task_id = ? ORDER BY r.id DESC LIMIT ?",
                (sync_task_id, safe_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                f"{_RUN_SELECT} ORDER BY r.id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
    return [_run_row_to_dict(row) for row in rows]


def get_sync_run(run_id: int, db_path: Any = None) -> dict[str, Any]:
    """Один прогон синхронизации; 404, если не найден."""
    with service_db_session(db_path) as conn:
        row = conn.execute(f"{_RUN_SELECT} WHERE r.id = ?", (run_id,)).fetchone()
    if row is None:
        raise AppError(
            code="sync_run_not_found",
            message=f"Прогон синхронизации id={run_id} не найден",
            http_status=404,
        )
    return _run_row_to_dict(row)


def list_sync_details(
    run_id: int,
    *,
    level: str | None = None,
    action: str | None = None,
    limit: int = 200,
    offset: int = 0,
    db_path: Any = None,
) -> list[dict[str, Any]]:
    """Строки детального журнала прогона с фильтром по уровню и действию."""
    safe_limit = max(1, min(limit, 1000))
    clauses = ["sync_run_id = ?"]
    params: list[Any] = [run_id]
    if level:
        clauses.append("level = ?")
        params.append(level)
    if action:
        clauses.append("action = ?")
        params.append(action)
    where_sql = " AND ".join(clauses)
    params.extend([safe_limit, max(0, offset)])
    with service_db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT id, sync_run_id, ts, level, row_key, action, message "
            f"FROM sync_details WHERE {where_sql} ORDER BY id LIMIT ? OFFSET ?",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def count_sync_details(
    run_id: int,
    *,
    level: str | None = None,
    action: str | None = None,
    db_path: Any = None,
) -> int:
    """Число строк детального журнала прогона с учетом фильтра."""
    clauses = ["sync_run_id = ?"]
    params: list[Any] = [run_id]
    if level:
        clauses.append("level = ?")
        params.append(level)
    if action:
        clauses.append("action = ?")
        params.append(action)
    with service_db_session(db_path) as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS total FROM sync_details WHERE {' AND '.join(clauses)}",
            params,
        ).fetchone()
    return int(row["total"]) if row is not None else 0


def is_task_running(sync_task_id: int, db_path: Any = None) -> bool:
    """Выполняется ли сейчас прогон задачи (для поля running в списке задач)."""
    with service_db_session(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM sync_runs WHERE sync_task_id = ? AND status = 'running' LIMIT 1",
            (sync_task_id,),
        ).fetchone()
    return row is not None


# ---------- Очистка журнала прогонов (Этап 12) ----------


def delete_sync_run(run_id: int, *, db_path: Any = None) -> bool:
    """Удаляет прогон из журнала вместе со строками sync_details.

    Выполняющийся прогон удалить нельзя - он еще пишет строки.
    """
    with service_db_session(db_path) as conn:
        row = conn.execute(
            "SELECT status FROM sync_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            return False
        if str(row["status"]) == "running":
            raise AppError(
                code="sync_run_running",
                message=f"Прогон id={run_id} выполняется: сначала остановите его",
                http_status=409,
            )
        conn.execute("DELETE FROM sync_details WHERE sync_run_id = ?", (run_id,))
        conn.execute("DELETE FROM sync_runs WHERE id = ?", (run_id,))
        return True


def clear_sync_runs(
    *,
    sync_task_id: int | None = None,
    keep_running: bool = True,
    db_path: Any = None,
) -> dict[str, int]:
    """Очищает журнал прогонов (sync_runs + sync_details).

    По умолчанию выполняющиеся прогоны сохраняются (keep_running=True):
    их остановка и удаление - отдельное действие. Возвращает счетчики
    удаленных прогонов и строк деталей.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if sync_task_id is not None:
        clauses.append("sync_task_id = ?")
        params.append(int(sync_task_id))
    if keep_running:
        clauses.append("status != 'running'")
    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with service_db_session(db_path) as conn:
        select_sql = f"SELECT id FROM sync_runs{where_sql}"
        ids = [int(row["id"]) for row in conn.execute(select_sql, params).fetchall()]
        if not ids:
            return {"runs": 0, "details": 0}
        placeholders = ",".join("?" for _ in ids)
        cur_details = conn.execute(
            f"DELETE FROM sync_details WHERE sync_run_id IN ({placeholders})", ids
        )
        cur_runs = conn.execute(f"DELETE FROM sync_runs WHERE id IN ({placeholders})", ids)
        return {"runs": int(cur_runs.rowcount), "details": int(cur_details.rowcount)}
